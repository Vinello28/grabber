"""
Shared type classification, sampling, SQL escaping, and cache fingerprinting utilities
for dataset adapters and DuckDB engine.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import os
import re
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from src.core.models import ColumnMeta, DataType

_SCALAR_NUMERIC_BASE_TYPES: frozenset[str] = frozenset({
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "INT",
    "INT1",
    "INT2",
    "INT4",
    "INT8",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UINT",
    "UBIGINT",
    "UHUGEINT",
    "FLOAT",
    "FLOAT4",
    "REAL",
    "DOUBLE",
    "FLOAT8",
    "DECIMAL",
    "NUMERIC",
})

_SCALAR_DATE_BASE_TYPES: frozenset[str] = frozenset({
    "DATE",
    "TIME",
    "TIMETZ",
    "TIME WITH TIME ZONE",
    "TIMESTAMP",
    "TIMESTAMP_S",
    "TIMESTAMP_MS",
    "TIMESTAMP_NS",
    "TIMESTAMP_US",
    "TIMESTAMPTZ",
    "TIMESTAMP WITH TIME ZONE",
    "DATETIME",
})

_SCALAR_BOOL_BASE_TYPES: frozenset[str] = frozenset({
    "BOOL",
    "BOOLEAN",
})


# Bump whenever CSV reading semantics change so stale Parquet caches built with older
# (lossy) reader options are never reused.
CSV_READER_VERSION = "csv-strict-v5"

# Column-name tokens identifying identifiers/codes that must never be parsed as numbers
# (leading zeros would be silently lost: P.IVA '01234567890' -> 1234567890).
_STRICT_CODE_TOKENS: frozenset[str] = frozenset({
    "PIVA", "ATECO", "ISTAT", "TEL", "TELEFONO", "CIG", "CUP", "IBAN", "NACE", "ZIP", "POSTCODE",
})
_STRICT_CODE_PREFIX_RE = re.compile(r"^(?:ATECO|PIVA|NACE|ISTAT|CIG|CUP|IBAN|ZIP|POSTCODE)\d*$")
_AMBIGUOUS_CODE_TOKENS: frozenset[str] = frozenset({"CAP", "CF", "CAR", "COR", "VAT"})
_FINANCE_CONTEXT_TOKENS: frozenset[str] = frozenset({
    "MARKET", "MKT", "FREE", "OPERATING", "OP", "NET", "GROSS", "RATE", "RATIO",
    "AMOUNT", "IMPORTO", "TAX", "TOTAL", "TOT", "SUM", "AVG", "MEAN", "MEDIAN",
    "STD", "VAR", "LOG", "LN", "PCT", "PERCENT", "SHARE", "RETURN", "RET",
    "ABNORMAL", "CUMULATIVE", "CUM", "PRICE", "VALUE", "VAL", "SIZE", "ASSET",
    "ASSETS", "TA", "SALES", "REV", "REVENUE", "DEBT", "EQUITY", "FLOW", "CASH",
    "EXP", "SPEND", "COST", "GAIN", "LOSS", "GROWTH", "DELTA", "DIFF", "CHG",
    "INDEX", "SCORE", "WINDOW",
})
_CODE_PREFIXES: tuple[str, ...] = ("CODICE", "COD", "PARTITA", "CODFISC", "CODFIS")
_CONVERSION_COL_EXACT_RE = re.compile(r'Error when converting column "(.*?)"\. Could not convert')
_CONVERSION_COL_RE = re.compile(r'Error when converting column "((?:[^"]|"")*)"')


def _tokenize_col_name(name: str) -> list[str]:
    upper = str(name or "").strip().upper()
    if not upper:
        return []
    return [t for t in re.split(r"[^A-Z0-9]+", upper) if t]


def _has_strict_code_marker(tokens: list[str]) -> bool:
    compact = "".join(tokens)
    if "PARTITAIVA" in compact or "CODICEFISCALE" in compact:
        return True
    if any(tokens[i] == "P" and tokens[i + 1] == "IVA" for i in range(len(tokens) - 1)):
        return True
    if any(tokens[i] == "C" and tokens[i + 1] == "F" for i in range(len(tokens) - 1)):
        return True
    if any(t in _STRICT_CODE_TOKENS or _STRICT_CODE_PREFIX_RE.match(t) for t in tokens):
        return True
    return any(t.startswith(_CODE_PREFIXES) for t in tokens)


def is_ambiguous_code_column(name: str) -> bool:
    """Return True for short tokens like CAP/CF/CAR/VAT when not paired with financial context words."""
    tokens = _tokenize_col_name(name)
    if not tokens or _has_strict_code_marker(tokens):
        return False
    if any(t in _FINANCE_CONTEXT_TOKENS for t in tokens):
        return False
    return any(t in _AMBIGUOUS_CODE_TOKENS for t in tokens)


def is_code_like_column(name: str) -> bool:
    """Return True if a column name denotes an identifier/code (P.IVA, CF, CAP, ATECO, COD_*...)."""
    tokens = _tokenize_col_name(name)
    if not tokens:
        return False
    if _has_strict_code_marker(tokens):
        return True
    if any(t in _FINANCE_CONTEXT_TOKENS for t in tokens):
        return False
    return any(t in _AMBIGUOUS_CODE_TOKENS for t in tokens)


def extract_csv_conversion_error_column(err_msg: str) -> str | None:
    """Extract the offending column from a DuckDB CSV type-conversion error, if any."""
    text = str(err_msg)
    match = _CONVERSION_COL_EXACT_RE.search(text) or _CONVERSION_COL_RE.search(text)
    if not match:
        return None
    return match.group(1).replace('""', '"')


def is_nested_or_composite_duckdb_type(native_type: str) -> bool:
    """Return True if a DuckDB type string represents an array, list, struct, map, union, or enum."""
    nt = (native_type or "").strip().upper()
    if not nt:
        return False
    if nt.endswith("[]"):
        return True
    if nt.startswith(("STRUCT", "MAP", "LIST", "UNION", "ENUM", "ARRAY")):
        return True
    return "[" in nt or "{" in nt


_NUMERIC_TEXT_RE = re.compile(
    r"^[-+]?(?:(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)(?:[.,]\d+)?|\.\d+)(?:[eE][-+]?\d+)?$"
)
_NUMERIC_TEXT_MIN_RATIO = 0.9
# A zero-padded digit string (CAP '00100', P.IVA '01234567890', ATECO '01.11', '02 100', '+003902') is an
# identifier: casting to a number silently drops leading/trailing structure. '0', '0.5', '01/02/2020' do not match.
ZERO_PADDED_SQL_REGEX = r"^\s*[-+]?0[0-9]+(?:[.\s][0-9]+)*\s*$"
_ZERO_PADDED_PY_RE = re.compile(ZERO_PADDED_SQL_REGEX)
LONG_INT_ID_16_SQL_REGEX = r"^\s*[-+]?[0-9]{16,}\s*$"
_LONG_INT_ID_RE = re.compile(r"^[+-]?\d{16,}$")
_MAX_EXACT_DOUBLE_INT = 2**53
_NATIVE_INT_TYPES: frozenset[str] = frozenset({
    "TINYINT", "SMALLINT", "INTEGER", "INT", "INT1", "INT2", "INT4", "INT8",
    "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UINT", "UBIGINT", "UHUGEINT",
})

# Italian/European text-number traits for VARCHAR columns (distinguishing '1.000' -> 1000.0 from '1.000' -> 1.0)
EU_COMMA_DECIMAL_SQL_REGEX = r"^\s*[-+]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d+\s*$"
EU_MULTI_DOT_THOUSANDS_SQL_REGEX = r"^\s*[-+]?[1-9]\d{0,2}(?:\.\d{3}){2,}(?:,\d+)?\s*$"
US_THOUSANDS_SQL_REGEX = r"^\s*[-+]?[1-9]\d{0,2}(?:,\d{3})+\.\d+\s*$"
NON_THOUSANDS_DOT_SQL_REGEX = r"^\s*[-+]?(?:0\.\d+|[1-9]\d{3,}\.\d+|\d+\.\d{1,2}|\d+\.\d{4,})\s*$"
NUMERIC_TEXT_SQL_REGEX = (
    r"^[+-]?(?:[€$£]+[+-]?)?(?:(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d+)?|[.,]\d+)(?:[eE][-+]?\d+)?[€$£%]*$"
)


_EU_BOTH_SEP_PY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+,\d+$")
_US_BOTH_SEP_PY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:,\d{3})+\.\d+$")
_EU_MULTI_DOT_PY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+$")
_EU_SINGLE_DOT_PY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}\.\d{3}$")
_US_MULTI_COMMA_PY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:,\d{3})+$")


def normalize_numeric_text(raw: Any, locale: str | None = None) -> str | None:
    """Normalize a localized number string ('1.234,56', '1,234.56', '€ 1.500') to plain dot-decimal.

    Rejects dotted non-thousands like IP addresses ('192.168.1.1') and non-finite literals ('NaN', 'Inf').
    When `locale == 'eu'`, a single dot thousands token ('1.000') becomes '1000', while '0.123' remains decimal.
    """
    if isinstance(raw, bool) or raw is None:
        return None
    s = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace("'", "")
    s = re.sub(r"^(?:([+-])[€$£]+|[€$£]+([+-]?))", lambda m: (m.group(1) or m.group(2) or ""), s)
    s = s.rstrip("€$£%").strip()
    if not s:
        return None
    has_dot, has_comma = "." in s, "," in s
    if has_dot and has_comma:
        if s.rfind(",") > s.rfind("."):
            if not _EU_BOTH_SEP_PY_RE.match(s) and not re.match(r"^[+-]?0,\d+$", s):
                return None
            s = s.replace(".", "").replace(",", ".")
        else:
            if not _US_BOTH_SEP_PY_RE.match(s):
                return None
            s = s.replace(",", "")
    elif has_comma:
        if s.count(",") > 1:
            if not _US_MULTI_COMMA_PY_RE.match(s):
                return None
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif has_dot:
        if s.count(".") > 1:
            if not _EU_MULTI_DOT_PY_RE.match(s):
                return None
            s = s.replace(".", "")
        elif locale == "eu" and _EU_SINGLE_DOT_PY_RE.match(s):
            s = s.replace(".", "")
    with localcontext() as ctx:
        ctx.prec = 80
        try:
            dec = Decimal(s)
        except InvalidOperation:
            return None
        if not dec.is_finite():
            return None
    return s


def _looks_like_numeric_text(non_null_values: list[Any]) -> bool:
    """True if (almost) all sampled strings are numbers, none is zero-padded, and none is >=16-digit ID."""
    vals = [str(v).strip() for v in non_null_values if str(v).strip()]
    if len(vals) < 5:
        return False
    numeric = [v for v in vals if _NUMERIC_TEXT_RE.match(v)]
    if len(numeric) / len(vals) < _NUMERIC_TEXT_MIN_RATIO:
        return False
    # Zero-padded codes (CAP, P.IVA, ATECO '01.11') and >=16-digit integer IDs (>2^53) are identifiers, not quantities
    return not any(_ZERO_PADDED_PY_RE.match(v) or _LONG_INT_ID_RE.match(v) for v in numeric)


def _ambiguous_code_sample_looks_numeric(non_null_values: list[Any]) -> bool:
    """True when an ambiguous column (CAP/CF/CAR/COR/VAT) holds decimals or negatives without zero-padded codes."""
    vals = [str(v).strip() for v in non_null_values if str(v).strip()]
    if len(vals) < 5:
        return False
    if any(_ZERO_PADDED_PY_RE.match(v) or _LONG_INT_ID_RE.match(v) for v in vals):
        return False
    if not _looks_like_numeric_text(vals):
        return False
    return any("." in v or "," in v or v.startswith("-") for v in vals)


def classify_duckdb_type(
    native_type: str,
    sample_chunk: Any | None = None,
    column_name: str | None = None,
    zero_padded: bool = False,
) -> DataType:
    """Classify a DuckDB column type into domain DataType, guarding composite and binary types.

    Text columns whose sampled values are (almost) all numbers - e.g. amounts containing a few
    'N/D' markers, or Italian '1.234,56' decimals - are classified NUMERIC so filters and
    aggregations treat them as quantities (via a tolerant TRY_CAST). Code-like columns never are,
    nor are columns known to contain zero-padded digit strings anywhere (`zero_padded=True`).
    """
    nt = (native_type or "").strip().upper()
    if not nt or "INTERVAL" in nt or is_nested_or_composite_duckdb_type(nt):
        return DataType.TEXT

    base = nt.split("(", 1)[0].strip()
    if base in ("BLOB", "BYTEA"):
        return DataType.TEXT

    if base in _SCALAR_NUMERIC_BASE_TYPES and ("(" not in nt or base in ("DECIMAL", "NUMERIC")):
        return DataType.NUMERIC

    if base in _SCALAR_DATE_BASE_TYPES:
        return DataType.DATE

    if base in _SCALAR_BOOL_BASE_TYPES:
        return DataType.BOOLEAN

    if base in ("VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR") and sample_chunk is not None and len(sample_chunk) > 0:
        if hasattr(sample_chunk, "type") and pa.types.is_nested(sample_chunk.type):
            return DataType.TEXT
        try:
            non_null = sample_chunk.drop_null()
            non_null_count = len(non_null)
            if non_null_count > 0:
                vals = non_null.to_pylist()
                code_blocked = bool(column_name and is_code_like_column(column_name))
                if (
                    code_blocked
                    and not zero_padded
                    and column_name
                    and is_ambiguous_code_column(column_name)
                    and _ambiguous_code_sample_looks_numeric(vals)
                ):
                    code_blocked = False
                if not zero_padded and not code_blocked and _looks_like_numeric_text(vals):
                    return DataType.NUMERIC
                if non_null_count >= 10 and not code_blocked:
                    unique_count = len(non_null.unique())
                    if 1 < unique_count <= 30 and (unique_count / non_null_count) < 0.2:
                        return DataType.CATEGORICAL
        except Exception:
            return DataType.TEXT

    return DataType.TEXT


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def find_zero_padded_columns(
    conn: duckdb.DuckDBPyConnection,
    source_sql: str,
    columns: Iterable[str],
) -> set[str]:
    """Return the columns holding at least one zero-padded digit string, checking *every* value.

    A single vectorized DuckDB pass over the whole source (no sampling): one `bool_or` per column.
    """
    names = list(dict.fromkeys(columns))
    if not names:
        return set()
    checks = ", ".join(
        f"bool_or(regexp_matches(CAST({_quote_ident(n)} AS VARCHAR), '{ZERO_PADDED_SQL_REGEX}'))" for n in names
    )
    row = conn.execute(f"SELECT {checks} FROM {source_sql}").fetchone()
    if row is None:
        return set()
    return {n for n, hit in zip(names, row, strict=True) if hit}


def find_long_int_columns(
    conn: duckdb.DuckDBPyConnection,
    source_sql: str,
    columns: Iterable[str],
) -> set[str]:
    """Return VARCHAR columns holding at least one >=16-digit integer ID across the full source."""
    names = list(dict.fromkeys(columns))
    if not names:
        return set()
    checks = ", ".join(
        f"bool_or(regexp_matches(CAST({_quote_ident(n)} AS VARCHAR), '{LONG_INT_ID_16_SQL_REGEX}'))" for n in names
    )
    row = conn.execute(f"SELECT {checks} FROM {source_sql}").fetchone()
    if row is None:
        return set()
    return {n for n, hit in zip(names, row, strict=True) if hit}


def find_large_native_int_columns(
    conn: duckdb.DuckDBPyConnection,
    source_sql: str,
    columns_with_types: Iterable[tuple[str, str]],
) -> set[str]:
    """Return native integer columns containing any value with |v| > 2^53 (unsafe as Stata/JSON float64)."""
    items = [(n, nt) for n, nt in columns_with_types if nt.split("(", 1)[0].strip().upper() in _NATIVE_INT_TYPES]
    if not items:
        return set()
    checks: list[str] = []
    for n, nt in items:
        q = _quote_ident(n)
        base = nt.split("(", 1)[0].strip().upper()
        if base in ("UTINYINT", "USMALLINT", "UINTEGER", "UINT", "UBIGINT", "UHUGEINT"):
            checks.append(f"bool_or({q} > {_MAX_EXACT_DOUBLE_INT})")
        else:
            checks.append(f"bool_or({q} > {_MAX_EXACT_DOUBLE_INT} OR {q} < -{_MAX_EXACT_DOUBLE_INT})")
    with contextlib.suppress(Exception):
        row = conn.execute(f"SELECT {', '.join(checks)} FROM {source_sql}").fetchone()
        if row is not None:
            return {n for (n, _), hit in zip(items, row, strict=True) if hit}
    return set()


def find_eu_numeric_columns(
    conn: duckdb.DuckDBPyConnection,
    source_sql: str,
    columns: Iterable[str],
) -> set[str]:
    """Identify VARCHAR numeric columns using Italian/European formatting (comma decimal / dot thousands)."""
    names = list(dict.fromkeys(columns))
    if not names:
        return set()
    exprs: list[str] = []
    for n in names:
        q = f"CAST({_quote_ident(n)} AS VARCHAR)"
        exprs.extend([
            f"bool_or(regexp_matches({q}, '{EU_COMMA_DECIMAL_SQL_REGEX}'))",
            f"bool_or(regexp_matches({q}, '{EU_MULTI_DOT_THOUSANDS_SQL_REGEX}'))",
            f"bool_or(regexp_matches({q}, '{US_THOUSANDS_SQL_REGEX}'))",
        ])
    row = conn.execute(f"SELECT {', '.join(exprs)} FROM {source_sql}").fetchone()
    if row is None:
        return set()
    eu_cols: set[str] = set()
    for idx, n in enumerate(names):
        base = idx * 3
        has_eu_comma, has_multi_dot, has_us = row[base : base + 3]
        if (has_eu_comma or has_multi_dot) and not has_us:
            eu_cols.add(n)
    return eu_cols


def find_non_numeric_varchar_columns(
    conn: duckdb.DuckDBPyConnection,
    source_sql: str,
    columns: Iterable[str],
) -> set[str]:
    """Return VARCHAR columns whose non-empty cells fall below the 90% numeric threshold globally."""
    names = list(dict.fromkeys(columns))
    if not names:
        return set()
    exprs: list[str] = []
    for n in names:
        q = _quote_ident(n)
        non_empty = f"({q} IS NOT NULL AND TRIM(CAST({q} AS VARCHAR)) != '')"
        cleaned = f"REPLACE(REPLACE(REPLACE(TRIM(CAST({q} AS VARCHAR)), CHR(160), ''), ' ', ''), '''', '')"
        exprs.append(
            f"(COUNT(*) FILTER (WHERE {non_empty}) > 0 AND "
            f"COUNT(*) FILTER (WHERE {non_empty} AND regexp_matches({cleaned}, '{NUMERIC_TEXT_SQL_REGEX}')) * 10 "
            f"< 9 * COUNT(*) FILTER (WHERE {non_empty}))"
        )
    row = conn.execute(f"SELECT {', '.join(exprs)} FROM {source_sql}").fetchone()
    if row is None:
        return set()
    return {n for n, hit in zip(names, row, strict=True) if hit}


def build_column_metas(
    conn: duckdb.DuckDBPyConnection,
    describe_rows: list[tuple[Any, ...]],
    sample_table: pa.Table,
    scan_source: str,
    *,
    zero_padded: set[str] | None = None,
    long_ints: set[str] | None = None,
    eu_numeric: set[str] | None = None,
    refine: Callable[[str, list[Any]], DataType] | None = None,
    column_overrides: dict[str, dict[str, Any]] | None = None,
) -> list[ColumnMeta]:
    """Build column metadata from DESCRIBE rows and a sample, never classifying codes as numbers.

    Classification uses the sample, but the "no zero-padded / >=16-digit ID value" guarantee behind
    a NUMERIC text column is verified on all values of `scan_source`. Callers that already know the
    traits (CSV full scan or manifest cache) pass them to skip extra scans.
    `refine(name, sample_values)` optionally re-infers text/categorical columns (XML field semantics),
    never overriding code-like identifier columns or VARCHAR columns that already failed numeric sampling.
    """
    entries: list[tuple[str, str, Any, list[Any], DataType]] = []
    varchar_chunk_rejected_num: set[str] = set()
    for row in describe_rows:
        name = str(row[0])
        native_type = str(row[1]).upper()
        chunk = sample_table.column(name) if name in sample_table.column_names else None
        sample_vals = extract_sample_values(chunk, max_items=5)
        # If an optional VARCHAR column only appears past the first 1000 rows, sample non-null values directly
        if not sample_vals and "VARCHAR" in native_type:
            with contextlib.suppress(Exception):
                q = _quote_ident(name)
                late_table = conn.sql(
                    f"SELECT {q} FROM {scan_source} WHERE {q} IS NOT NULL LIMIT 100"
                ).to_arrow_table()
                if late_table.num_rows > 0:
                    chunk = late_table.column(name)
                    sample_vals = extract_sample_values(chunk, max_items=5)
        data_type = classify_duckdb_type(native_type, chunk, name)
        if "VARCHAR" in native_type and data_type != DataType.NUMERIC and chunk is not None:
            with contextlib.suppress(Exception):
                non_null = chunk.drop_null()
                if len(non_null) >= 5 and not _looks_like_numeric_text(non_null.to_pylist()):
                    varchar_chunk_rejected_num.add(name)
        if (
            refine is not None
            and not is_code_like_column(name)
            and data_type in (DataType.TEXT, DataType.CATEGORICAL)
            and "VARCHAR" in native_type
        ):
            refined_dt = refine(name, sample_vals)
            if refined_dt == DataType.NUMERIC and name in varchar_chunk_rejected_num:
                refined_dt = data_type
            data_type = refined_dt
        entries.append((name, native_type, chunk, sample_vals, data_type))

    varchar_num_candidates = [e[0] for e in entries if e[4] == DataType.NUMERIC and "VARCHAR" in e[1]]
    if zero_padded is None:
        zero_padded = find_zero_padded_columns(conn, scan_source, varchar_num_candidates)
    if long_ints is None:
        long_ints = find_long_int_columns(conn, scan_source, varchar_num_candidates)

    protected_ids = set(zero_padded) | set(long_ints)
    overrides = column_overrides or {}
    remaining_num_check = [c for c in varchar_num_candidates if c not in protected_ids and c not in overrides]
    non_numeric_varchar = find_non_numeric_varchar_columns(conn, scan_source, remaining_num_check)
    if eu_numeric is None:
        remaining_num = [c for c in varchar_num_candidates if c not in protected_ids and c not in non_numeric_varchar]
        eu_numeric = find_eu_numeric_columns(conn, scan_source, remaining_num)

    native_int_candidates = [
        (name, native_type)
        for name, native_type, _, _, _ in entries
        if native_type.split("(", 1)[0].strip().upper() in _NATIVE_INT_TYPES and name not in overrides
    ]
    large_native_ints = find_large_native_int_columns(conn, scan_source, native_int_candidates)

    demoted_varchar = protected_ids | non_numeric_varchar
    columns: list[ColumnMeta] = []
    for name, native_type, chunk, sample_vals, data_type in entries:
        if name in demoted_varchar and data_type == DataType.NUMERIC and "VARCHAR" in native_type:
            data_type = classify_duckdb_type(native_type, chunk, name, zero_padded=True)
        locale = "eu" if (data_type == DataType.NUMERIC and "VARCHAR" in native_type and name in eu_numeric) else None
        has_large_int = name in large_native_ints or (name in long_ints and "VARCHAR" in native_type)
        ov = overrides.get(name)
        if ov is not None:
            raw_dt = ov.get("data_type")
            if raw_dt:
                with contextlib.suppress(ValueError):
                    data_type = DataType(raw_dt)
            if "numeric_locale" in ov:
                locale = ov.get("numeric_locale")
            if "has_large_int_ids" in ov:
                has_large_int = bool(ov.get("has_large_int_ids"))
        columns.append(
            ColumnMeta(
                name=name,
                data_type=data_type,
                native_type=native_type,
                sample_values=sample_vals,
                numeric_locale=locale,
                has_large_int_ids=has_large_int,
            )
        )
    return columns


def extract_sample_values(sample_chunk: Any | None, max_items: int = 5) -> list[Any]:
    """Safely extract unique sample values from an Arrow ChunkedArray without failing on nested types."""
    if sample_chunk is None or len(sample_chunk) == 0:
        return []
    try:
        non_null = sample_chunk.drop_null()
        if len(non_null) == 0:
            return []
        if hasattr(sample_chunk, "type") and pa.types.is_nested(sample_chunk.type):
            return list(non_null[:max_items].to_pylist())
        return list(non_null.unique()[:max_items].to_pylist())
    except pa.ArrowNotImplementedError:
        with contextlib.suppress(Exception):
            return list(sample_chunk.drop_null()[:max_items].to_pylist())
        return []
    except Exception:
        return []


def escape_sql_literal(val: str) -> str:
    """Escape single quotes for SQL string literals."""
    return str(val).replace("'", "''")


def escape_duckdb_file_expr(path_str: str) -> str:
    """Escape a file path for DuckDB table functions.

    If the path exists on disk (literal file/dir), escapes glob metacharacters ('[', '?', '*')
    so filenames like 'report_[2024].csv' are read literally instead of as globs.
    """
    raw = str(path_str)
    if os.path.exists(raw):
        out: list[str] = []
        for ch in raw:
            if ch in ("[", "?", "*"):
                out.append(f"[{ch}]")
            else:
                out.append(ch)
        raw = "".join(out)
    return escape_sql_literal(raw)


def compute_files_cache_key(prefix: str, path_or_files: Any, extra: str = "") -> str:
    """Compute a deterministic cache directory name sensitive to resolved paths, sizes, and mtimes."""
    items = path_or_files if isinstance(path_or_files, list) else [path_or_files]
    records: list[str] = []
    for p in items:
        raw_str = str(p)
        resolved = Path(raw_str).resolve()
        try:
            st = resolved.stat()
            if resolved.is_dir():
                records.append(f"{resolved}|dir|{st.st_mtime_ns}")
                count = 0
                for cur_root, dirs, files in os.walk(resolved):
                    dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
                    for fn in sorted(files):
                        if fn.startswith((".", "~$")):
                            continue
                        fp = Path(cur_root) / fn
                        with contextlib.suppress(OSError):
                            fst = fp.stat()
                            records.append(f"{fp}|{fst.st_size}|{fst.st_mtime_ns}")
                            count += 1
                    if count >= 100_000:
                        break
            else:
                records.append(f"{resolved}|{st.st_size}|{st.st_mtime_ns}")
        except OSError:
            if glob.has_magic(raw_str):
                matched = sorted(f for f in glob.glob(raw_str, recursive=True) if os.path.isfile(f))
                if matched:
                    for fp_str in matched:
                        fp_res = Path(fp_str).resolve()
                        with contextlib.suppress(OSError):
                            fst = fp_res.stat()
                            records.append(f"{fp_res}|{fst.st_size}|{fst.st_mtime_ns}")
                    continue
            records.append(f"{resolved}|0|0")
    records.sort()
    if extra:
        records.append(f"extra:{extra}")
    payload = "|".join(records)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def safe_commonpath(paths: list[str], fallback: str) -> str:
    """Compute os.path.commonpath safely across cross-drive or mixed relative paths."""
    if not paths:
        return fallback
    if len(paths) == 1:
        return paths[0]
    try:
        return os.path.commonpath(paths)
    except ValueError:
        return fallback
