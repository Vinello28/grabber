"""
SQL Query Builder for DuckDB.
Safely translates domain QuerySpec models into high-performance,
vectorized SQL expressions with type safety and escaping.
"""

from __future__ import annotations

import datetime
import functools
import re
import threading
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from typing import Any

import duckdb

from src.adapters.type_utils import normalize_numeric_text as _normalize_numeric_text
from src.core.models import (
    AggregationFunc,
    BooleanOperator,
    ColumnMeta,
    DataType,
    FilterOperator,
    FilterRule,
    QuerySpec,
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")

# SQL regexes for text-stored numeric parsing (used in numeric_text_expr)
_EU_THOUS_ANY_SQL_RE = r"[-+]?(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d+)?"
_EU_STRICT_SQL_RE = r"[-+]?(?:[1-9]\d{0,2}(?:\.\d{3}){2,}|(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+),\d+)"
_US_THOUS_SQL_RE = r"[-+]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?"
_PLAIN_NUM_SQL_RE = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"

# Python numeric literal bounds
_EXACT_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_DOUBLE_OVERFLOW_BOUND = Decimal("1e308")
_MAX_EXACT_DOUBLE_INT = Decimal(2**53)
_HUGEINT_MIN = Decimal("-170141183460469231731687303715884105728")
_HUGEINT_MAX = Decimal("170141183460469231731687303715884105727")
_UHUGEINT_MAX = Decimal("340282366920938463463374607431768211455")
_DECIMAL38_6_MAX = Decimal("99999999999999999999999999999999")
_NATIVE_EXACT_INT_BASES = frozenset({
    "TINYINT", "SMALLINT", "INTEGER", "INT", "INT1", "INT2", "INT4", "INT8",
    "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UINT", "UBIGINT", "UHUGEINT",
})
_FLOAT_BASES = frozenset({"DOUBLE", "FLOAT", "FLOAT4", "FLOAT8", "REAL"})
_DECIMAL_BASES = frozenset({"DECIMAL", "NUMERIC"})
_DECIMAL_TYPE_RE = re.compile(r"^(?:DECIMAL|NUMERIC)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?$")

_REGEX_PROBE_LOCK = threading.Lock()
_REGEX_PROBE_CONN: duckdb.DuckDBPyConnection | None = None


@functools.lru_cache(maxsize=512)
def _probe_duckdb_regex(pattern: str) -> bool:
    """Verify regex syntax directly against DuckDB's RE2 engine."""
    global _REGEX_PROBE_CONN
    with _REGEX_PROBE_LOCK:
        if _REGEX_PROBE_CONN is None:
            _REGEX_PROBE_CONN = duckdb.connect(database=":memory:")
        try:
            _REGEX_PROBE_CONN.execute("SELECT regexp_matches('', ?)", [pattern]).fetchall()
            return True
        except duckdb.Error:
            return False

class QueryBuilder:
    """Compiles domain QuerySpec objects into DuckDB SQL."""

    @staticmethod
    def quote_ident(ident: str) -> str:
        """Escape and quote an SQL column identifier."""
        clean = str(ident).replace('"', '""')
        return f'"{clean}"'

    @staticmethod
    def escape_str_literal(val: str) -> str:
        """Escape a string literal for SQL."""
        return str(val).replace("'", "''")

    @staticmethod
    def _normalize_boolean_op(op: BooleanOperator | str) -> str:
        """Strictly validate and normalize boolean operator to 'AND' or 'OR'."""
        if isinstance(op, BooleanOperator):
            return op.value
        norm = str(op).strip().upper()
        if norm in ("AND", "OR"):
            return norm
        raise ValueError(f"Operatore booleano non valido: {op!r}")

    @classmethod
    def _build_like_expr(
        cls,
        base_sql: str,
        prefix: str,
        raw_term: str,
        suffix: str,
        negated: bool = False,
    ) -> str:
        """Build a LIKE / NOT LIKE predicate escaping SQL LIKE wildcards (%, _, \\) when present."""
        op_kw = "NOT LIKE" if negated else "LIKE"
        if any(ch in raw_term for ch in ("%", "_", "\\")):
            escaped_wild = raw_term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            esc_sql = cls.escape_str_literal(escaped_wild)
            return f"{base_sql} {op_kw} '{prefix}{esc_sql}{suffix}' ESCAPE '\\'"
        esc_sql = cls.escape_str_literal(raw_term)
        return f"{base_sql} {op_kw} '{prefix}{esc_sql}{suffix}'"

    @staticmethod
    def _numeric_text_cast_expr(col_sql: str, locale: str | None, target_type: str) -> str:
        """Build localized text-to-number CASE expression targeting DOUBLE or DECIMAL(38, 6)."""
        cleaned = (
            f"TRIM(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(CAST({col_sql} AS VARCHAR), "
            f"chr(160), ''), ' ', ''), '''', ''), '€', ''), '$', ''), '£', ''))"
        )
        if locale == "eu":
            raw_expr = (
                f"CASE "
                f"WHEN regexp_full_match({cleaned}, '{_EU_THOUS_ANY_SQL_RE}') "
                f"THEN TRY_CAST(REPLACE(REPLACE({cleaned}, '.', ''), ',', '.') AS {target_type}) "
                f"WHEN regexp_full_match({cleaned}, '{_PLAIN_NUM_SQL_RE}') "
                f"THEN TRY_CAST({cleaned} AS {target_type}) "
                f"END"
            )
        else:
            raw_expr = (
                f"CASE "
                f"WHEN regexp_full_match({cleaned}, '{_EU_STRICT_SQL_RE}') "
                f"THEN TRY_CAST(REPLACE(REPLACE({cleaned}, '.', ''), ',', '.') AS {target_type}) "
                f"WHEN regexp_full_match({cleaned}, '{_US_THOUS_SQL_RE}') "
                f"THEN TRY_CAST(REPLACE({cleaned}, ',', '') AS {target_type}) "
                f"WHEN regexp_full_match({cleaned}, '{_PLAIN_NUM_SQL_RE}') "
                f"THEN TRY_CAST({cleaned} AS {target_type}) "
                f"END"
            )
        return raw_expr

    @staticmethod
    def numeric_text_expr(col_sql: str, locale: str | None = None) -> str:
        """Numeric value of a text column, rejecting non-finite strings ('nan', 'inf', '1e500').

        When `locale == 'eu'`, dot-grouped thousands without decimals ('1.000') are read as 1000.0
        before falling back to plain numbers. Otherwise unambiguous EU ('1.000.000', '1.234,56'),
        US ('1,234.56', '1,000,000'), and plain dot numbers are supported. Currency symbols, spaces,
        and non-breaking spaces are stripped; unparseable values ('N/D') yield NULL.
        """
        raw_expr = QueryBuilder._numeric_text_cast_expr(col_sql, locale, "DOUBLE")
        return f"NULLIF(NULLIF({raw_expr}, 'inf'::DOUBLE), '-inf'::DOUBLE)"

    @staticmethod
    def numeric_text_decimal_expr(col_sql: str, locale: str | None = None) -> str:
        """Exact DECIMAL(38, 6) representation of localized text numbers for high-precision comparisons."""
        return QueryBuilder._numeric_text_cast_expr(col_sql, locale, "DECIMAL(38, 6)")

    @staticmethod
    def date_text_expr(col_sql: str, kind: str = "DATE") -> str:
        """Parse date/timestamp values stored as VARCHAR, supporting ISO and Italian dd/mm/yyyy formats."""
        txt = f"TRIM(CAST({col_sql} AS VARCHAR))"
        if kind == "DATE":
            return (
                f"COALESCE(TRY_CAST({txt} AS DATE), "
                f"CAST(TRY_STRPTIME({txt}, ['%d/%m/%Y', '%d-%m-%Y', '%Y/%m/%d', "
                f"'%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']) AS DATE))"
            )
        if kind == "TIMESTAMPTZ":
            return (
                f"COALESCE(TRY_CAST({txt} AS TIMESTAMPTZ), "
                f"CAST(TRY_STRPTIME({txt}, ['%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%d/%m/%Y', "
                f"'%d-%m-%Y %H:%M:%S', '%d-%m-%Y %H:%M', '%d-%m-%Y', '%Y-%m-%d %H:%M']) AS TIMESTAMPTZ))"
            )
        return (
            f"COALESCE(TRY_CAST({txt} AS TIMESTAMP), "
            f"TRY_STRPTIME({txt}, ['%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%d/%m/%Y', "
            f"'%d-%m-%Y %H:%M:%S', '%d-%m-%Y %H:%M', '%d-%m-%Y', '%Y-%m-%d %H:%M']))"
        )

    @staticmethod
    def normalize_numeric_text(raw: Any, locale: str | None = None) -> str | None:
        """Normalize a user-typed number to plain dot-decimal notation."""
        return _normalize_numeric_text(raw, locale=locale)

    @staticmethod
    def _format_numeric_literal(
        raw: Any,
        *,
        native_type: str = "",
        locale: str | None = None,
    ) -> str | None:
        """Parse finite numeric input preserving 64-bit/128-bit integer and decimal precision."""
        if isinstance(raw, bool):
            return None
        normalized = QueryBuilder.normalize_numeric_text(raw, locale=locale)
        if normalized is None:
            return None
        base_nt = (native_type or "").strip().upper().split("(", 1)[0].strip()
        with localcontext() as ctx:
            ctx.prec = 80
            try:
                dec = Decimal(normalized)
            except InvalidOperation:
                return None
            if not dec.is_finite():
                return None

            if dec == dec.to_integral_value():
                is_large = abs(dec) >= _MAX_EXACT_DOUBLE_INT
                if base_nt == "UHUGEINT":
                    if dec < 0 or dec > _UHUGEINT_MAX:
                        return None
                elif base_nt in _FLOAT_BASES:
                    if abs(dec) > _DOUBLE_OVERFLOW_BOUND:
                        return None
                elif dec < _HUGEINT_MIN or dec > _HUGEINT_MAX:
                    return None

                if is_large or base_nt in _NATIVE_EXACT_INT_BASES or base_nt in _DECIMAL_BASES:
                    return format(dec.to_integral_value(), "f")
                try:
                    flt = float(dec)
                    if flt == flt and abs(flt) != float("inf"):
                        return str(flt)
                except (OverflowError, ValueError):
                    pass
                return format(dec.to_integral_value(), "f")

            if abs(dec) > _DOUBLE_OVERFLOW_BOUND:
                return None
            dec_norm = dec.normalize()
            sig_digits = len(dec_norm.as_tuple().digits)
            if base_nt in _DECIMAL_BASES or sig_digits > 15:
                return format(dec_norm, "f")
            try:
                flt = float(dec)
                if not (flt == flt and abs(flt) != float("inf")):
                    return None
                if Decimal(str(flt)) == dec_norm:
                    return str(flt)
            except (OverflowError, ValueError, InvalidOperation):
                pass
            return format(dec_norm, "f")

    @staticmethod
    def _parse_date_or_ts_literal(raw: Any) -> tuple[str, str] | None:
        """Parse date/datetime object or ISO date/timestamp string (preserving timezone offsets)."""
        if isinstance(raw, datetime.datetime):
            kind = "TIMESTAMPTZ" if raw.tzinfo is not None else "TIMESTAMP"
            return (kind, raw.isoformat(sep=" "))
        if isinstance(raw, datetime.date):
            return ("DATE", raw.isoformat())
        s = str(raw).strip()
        if _ISO_DATE_RE.match(s):
            try:
                datetime.date.fromisoformat(s)
                return ("DATE", s)
            except ValueError:
                return None
        if _ISO_TIMESTAMP_RE.match(s):
            try:
                dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
                iso_norm = s.replace("T", " ")
                if dt.tzinfo is not None:
                    return ("TIMESTAMPTZ", iso_norm)
                return ("TIMESTAMP", iso_norm)
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_bool_literal(raw: Any) -> bool | None:
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("true", "1", "si", "sì", "yes", "vero"):
            return True
        if s in ("false", "0", "no", "falso"):
            return False
        return None

    @staticmethod
    def is_valid_duckdb_regex(pattern: str) -> bool:
        """Validate regex directly against DuckDB's RE2 engine."""
        if not pattern:
            return False
        return _probe_duckdb_regex(str(pattern))

    @staticmethod
    def _find_closing_quote(raw: str, open_idx: int, close_ch: str) -> int:
        n = len(raw)
        pos = open_idx + 1
        while True:
            cand = raw.find(close_ch, pos)
            if cand == -1:
                return -1
            if cand + 1 == n or raw[cand + 1].isspace() or raw[cand + 1] == ",":
                return cand
            pos = cand + 1

    @staticmethod
    def parse_search_tokens(text: str) -> list[str]:
        """
        Extract search tokens from raw input text.
        Preserves explicitly quoted phrases ("Mario Rossi", "Rossi, Mario") as single atomic tokens.
        Unquoted segments split by comma if unquoted commas exist, otherwise by whitespace.
        Strips outer quote pairs and whitespace from each token while keeping internal apostrophes (O'Malley).
        """
        if not text:
            return []
        raw = str(text).strip()
        if not raw:
            return []

        quote_pairs: dict[str, str] = {
            '"': '"',
            "'": "'",
            "“": "”",
            "‘": "’",
            "«": "»",
            "`": "`",
        }
        # First detect whether there are any commas outside balanced quoted phrases
        has_unquoted_comma = False
        i = 0
        n = len(raw)
        while i < n:
            ch = raw[i]
            at_boundary = i == 0 or raw[i - 1].isspace() or raw[i - 1] == ","
            if at_boundary and ch in quote_pairs:
                end_idx = QueryBuilder._find_closing_quote(raw, i, quote_pairs[ch])
                if end_idx != -1:
                    i = end_idx + 1
                    continue
            if ch == ",":
                has_unquoted_comma = True
                break
            i += 1

        tokens: list[str] = []
        buf: list[str] = []
        i = 0
        while i < n:
            ch = raw[i]
            if (i == 0 or raw[i - 1].isspace() or raw[i - 1] == ",") and ch in quote_pairs:
                end_idx = QueryBuilder._find_closing_quote(raw, i, quote_pairs[ch])
                if end_idx != -1:
                    if buf:
                        seg = "".join(buf).strip()
                        if seg:
                            tokens.append(seg)
                        buf.clear()
                    quoted = raw[i + 1 : end_idx].strip()
                    if quoted:
                        tokens.append(quoted)
                    i = end_idx + 1
                    continue

            is_sep = (ch == ",") if has_unquoted_comma else ch.isspace()
            if is_sep:
                if buf:
                    seg = "".join(buf).strip()
                    if seg:
                        tokens.append(seg)
                    buf.clear()
            else:
                buf.append(ch)
            i += 1

        if buf:
            seg = "".join(buf).strip()
            if seg:
                tokens.append(seg)
        return tokens

    @classmethod
    def build_where_clause(
        cls,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Compile filters and global search into a single WHERE clause."""
        global_search_pred: str | None = None

        # 1. Global Search
        if spec.global_search and spec.global_search.strip():
            tokens = cls.parse_search_tokens(spec.global_search)
            if tokens:
                search_cols = spec.global_search_columns
                if not search_cols and schema_columns:
                    # Default to all text/categorical columns, falling back to all columns if none exist
                    search_cols = [
                        c.name for c in schema_columns
                        if c.data_type in (DataType.TEXT, DataType.CATEGORICAL, DataType.UNKNOWN)
                    ]
                    if not search_cols:
                        search_cols = [c.name for c in schema_columns]

                if search_cols:
                    term_logic_op = cls._normalize_boolean_op(spec.global_search_logic)
                    if len(tokens) > 1 and term_logic_op == "AND":
                        # All tokens must match across at least one of the searched columns
                        token_preds = []
                        for t in tokens:
                            t_low = t.lower()
                            per_col = [
                                cls._build_like_expr(f"LOWER(CAST({cls.quote_ident(c)} AS VARCHAR))", "%", t_low, "%")
                                for c in search_cols
                            ]
                            token_preds.append(f"({' OR '.join(per_col)})")
                        global_search_pred = f"({' AND '.join(token_preds)})"
                    elif len(tokens) > 1:
                        join_op = f" {term_logic_op} "
                        col_predicates = []
                        for c in search_cols:
                            c_sql = cls.quote_ident(c)
                            c_words = [
                                cls._build_like_expr(f"LOWER(CAST({c_sql} AS VARCHAR))", "%", t.lower(), "%")
                                for t in tokens
                            ]
                            col_predicates.append(f"({join_op.join(c_words)})")
                        global_search_pred = f"({' OR '.join(col_predicates)})"
                    else:
                        term_low = tokens[0].lower()
                        col_predicates = [
                            cls._build_like_expr(
                                f"LOWER(CAST({cls.quote_ident(c)} AS VARCHAR))", "%", term_low, "%"
                            )
                            for c in search_cols
                        ]
                        global_search_pred = f"({' OR '.join(col_predicates)})"

        # 2. Dynamic Column Filters / Filter Groups
        col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}
        filters_combined: str | None = None

        if spec.filter_groups and any(g.rules for g in spec.filter_groups):
            compiled_groups: list[str] = []
            for grp in spec.filter_groups:
                grp_preds: list[str] = []
                for f in grp.rules:
                    col_sql = cls.quote_ident(f.column)
                    meta = col_type_map.get(f.column)
                    is_num = meta.is_numeric() if meta else False
                    has_native_num = meta.has_native_numeric_type() if meta else False
                    pred = cls._build_filter_predicate(
                        f, col_sql, is_numeric=is_num, has_native_numeric=has_native_num, col_meta=meta
                    )
                    if pred:
                        grp_preds.append(pred)
                if grp_preds:
                    grp_logic_op = cls._normalize_boolean_op(grp.logic)
                    if len(grp_preds) == 1:
                        compiled_groups.append(grp_preds[0])
                    else:
                        join_grp = f" {grp_logic_op} "
                        compiled_groups.append(f"({join_grp.join(grp_preds)})")

            if compiled_groups:
                fg_logic_op = cls._normalize_boolean_op(spec.filter_group_logic)
                if len(compiled_groups) == 1:
                    filters_combined = compiled_groups[0]
                else:
                    join_fg = f" {fg_logic_op} "
                    filters_combined = f"({join_fg.join(compiled_groups)})"

        elif spec.filters:
            filter_preds: list[str] = []
            for f in spec.filters:
                col_sql = cls.quote_ident(f.column)
                meta = col_type_map.get(f.column)
                is_num = meta.is_numeric() if meta else False
                has_native_num = meta.has_native_numeric_type() if meta else False
                pred = cls._build_filter_predicate(
                    f, col_sql, is_numeric=is_num, has_native_numeric=has_native_num, col_meta=meta
                )
                if pred:
                    filter_preds.append(pred)

            filter_logic_op = cls._normalize_boolean_op(spec.filter_logic)
            if filter_preds:
                if len(filter_preds) == 1:
                    filters_combined = filter_preds[0]
                elif filter_logic_op == "OR":
                    filters_combined = f"({' OR '.join(filter_preds)})"
                else:
                    filters_combined = " AND ".join(filter_preds)

        if global_search_pred and filters_combined:
            return f"WHERE {global_search_pred} AND {filters_combined}"
        elif global_search_pred:
            return f"WHERE {global_search_pred}"
        elif filters_combined:
            return f"WHERE {filters_combined}"
        else:
            return ""

    @classmethod
    def collect_ignored_filters(
        cls,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> list[str]:
        """Describe filter rules (or punctuation-only global search) that cannot be compiled into SQL."""
        col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}
        if spec.filter_groups and any(g.rules for g in spec.filter_groups):
            rules: list[FilterRule] = [r for g in spec.filter_groups for r in g.rules]
        else:
            rules = list(spec.filters or [])
        ignored: list[str] = []
        if spec.global_search and spec.global_search.strip() and not cls.parse_search_tokens(spec.global_search):
            ignored.append(f"Ricerca rapida {spec.global_search.strip()!r}")
        for f in rules:
            if f.operator in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
                continue
            val = f.value
            val_to = f.value_to
            val_empty = val is None or (isinstance(val, str) and not val.strip()) or (
                isinstance(val, (list, tuple, set)) and len(val) == 0
            )
            to_empty = val_to is None or (isinstance(val_to, str) and not val_to.strip())
            if f.operator == FilterOperator.BETWEEN:
                if isinstance(val, (list, tuple)) and len(val) == 2:
                    pass
                elif val_empty and to_empty:
                    continue
            elif val_empty:
                continue

            meta = col_type_map.get(f.column)
            pred = cls._build_filter_predicate(
                f,
                cls.quote_ident(f.column),
                is_numeric=meta.is_numeric() if meta else False,
                has_native_numeric=meta.has_native_numeric_type() if meta else False,
                col_meta=meta,
            )
            if pred is None:
                op_label = f.operator.value if hasattr(f.operator, "value") else str(f.operator)
                shown = f"{val!r} – {val_to!r}" if (f.operator == FilterOperator.BETWEEN and val_to is not None) else repr(val)
                ignored.append(f"{f.column} {op_label} {shown}")
        return ignored

    @classmethod
    def build_human_readable_filter_summary(cls, spec: QuerySpec) -> str | None:
        """Generate a clear, human-readable Italian natural language explanation of active filters."""
        parts: list[str] = []

        if spec.global_search and spec.global_search.strip():
            gs_tokens = cls.parse_search_tokens(spec.global_search.strip())
            if gs_tokens:
                gs_logic = "E" if spec.global_search_logic == BooleanOperator.AND else "O"
                if len(gs_tokens) > 1:
                    quoted_gs = [f'"{t}"' for t in gs_tokens]
                    joined_gs = f" {gs_logic} ".join(quoted_gs)
                    gs_summary = f"Ricerca rapida [{joined_gs}]"
                else:
                    gs_summary = f'Ricerca rapida "{gs_tokens[0]}"'
                parts.append(gs_summary)

        def _is_active_rule(r: FilterRule) -> bool:
            if r.operator in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
                return True
            if r.value is None:
                return False
            if isinstance(r.value, (list, tuple, set)):
                return len(r.value) > 0
            return bool(str(r.value).strip())

        def rule_to_str(f: FilterRule) -> str:
            col = f.column
            val = str(f.value).strip() if f.value is not None else ""
            if f.operator == FilterOperator.EQUALS:
                return f'{col} = "{val}"'
            if f.operator == FilterOperator.NOT_EQUALS:
                return f'{col} ≠ "{val}"'
            if f.operator == FilterOperator.CONTAINS:
                tokens = cls.parse_search_tokens(val)
                term_op = "O" if f.term_logic == BooleanOperator.OR else "E"
                if len(tokens) > 1:
                    quoted_t = [f'"{t}"' for t in tokens]
                    joined_t = f" {term_op} ".join(quoted_t)
                    return f"{col} contiene ({joined_t})"
                return f'{col} contiene "{tokens[0] if tokens else val}"'
            if f.operator == FilterOperator.NOT_CONTAINS:
                tokens = cls.parse_search_tokens(val)
                term_op = "O" if f.term_logic == BooleanOperator.OR else "E"
                if len(tokens) > 1:
                    quoted_t = [f'"{t}"' for t in tokens]
                    joined_t = f" {term_op} ".join(quoted_t)
                    return f"{col} non contiene ({joined_t})"
                return f'{col} non contiene "{tokens[0] if tokens else val}"'
            if f.operator == FilterOperator.STARTS_WITH:
                return f'{col} inizia con "{val}"'
            if f.operator == FilterOperator.ENDS_WITH:
                return f'{col} finisce con "{val}"'
            if f.operator == FilterOperator.BETWEEN:
                if f.value_to is not None:
                    return f"{col} tra {val} e {f.value_to}"
                if isinstance(f.value, (list, tuple)) and len(f.value) == 2:
                    return f"{col} tra {f.value[0]} e {f.value[1]}"
                return f"{col} tra {val} e {f.value_to}"
            if f.operator == FilterOperator.GT:
                return f"{col} > {val}"
            if f.operator == FilterOperator.GTE:
                return f"{col} ≥ {val}"
            if f.operator == FilterOperator.LT:
                return f"{col} < {val}"
            if f.operator == FilterOperator.LTE:
                return f"{col} ≤ {val}"
            if f.operator == FilterOperator.IN_LIST:
                items = list(f.value) if isinstance(f.value, (list, tuple, set)) else [val]
                joined_items = ", ".join(str(x) for x in items)
                return f"{col} in [{joined_items}]"
            if f.operator == FilterOperator.NOT_IN_LIST:
                items = list(f.value) if isinstance(f.value, (list, tuple, set)) else [val]
                joined_items = ", ".join(str(x) for x in items)
                return f"{col} non in [{joined_items}]"
            if f.operator == FilterOperator.IS_NULL:
                return f"{col} è vuoto"
            if f.operator == FilterOperator.IS_NOT_NULL:
                return f"{col} non è vuoto"
            if f.operator == FilterOperator.REGEX:
                return f"{col} corrisponde a regex /{val}/"
            op_val = f.operator.value if hasattr(f.operator, "value") else str(f.operator)
            return f"{col} {op_val} {val}"

        filters_summary: str | None = None
        if spec.filter_groups and any(g.rules for g in spec.filter_groups):
            group_summaries: list[str] = []
            for grp in spec.filter_groups:
                rule_summaries = [rule_to_str(r) for r in grp.rules if _is_active_rule(r)]
                if rule_summaries:
                    grp_op = " E " if grp.logic == BooleanOperator.AND else " O "
                    group_summaries.append(
                        rule_summaries[0] if len(rule_summaries) == 1 else f"({grp_op.join(rule_summaries)})"
                    )
            if group_summaries:
                fg_op = " E " if spec.filter_group_logic == BooleanOperator.AND else " OPPURE "
                filters_summary = (
                    group_summaries[0] if len(group_summaries) == 1 else f"({fg_op.join(group_summaries)})"
                )
        elif spec.filters:
            rule_summaries = [rule_to_str(r) for r in spec.filters if _is_active_rule(r)]
            if rule_summaries:
                f_op = " E " if spec.filter_logic == BooleanOperator.AND else " O "
                filters_summary = (
                    rule_summaries[0] if len(rule_summaries) == 1 else f"({f_op.join(rule_summaries)})"
                )

        if filters_summary:
            parts.append(filters_summary)

        if not parts:
            return None
        return " E ".join(parts)

    @staticmethod
    def _strip_matching_outer_quotes(raw_str: str) -> str:
        """Strip balanced outer quote pairs without breaking strings with inner quotes like '\"ACME\" Srl'."""
        pairs = {('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("«", "»"), ("`", "`")}
        s = raw_str.strip()
        while len(s) >= 2 and (s[0], s[-1]) in pairs:
            inner = s[1:-1].strip()
            if not inner:
                return raw_str
            s = inner
        return s

    @classmethod
    def _varchar_exact_int_expr(cls, col_sql: str) -> str:
        """Parse ONLY strict integer strings in VARCHAR to HUGEINT (never rounds fractional decimals)."""
        trimmed = f"TRIM(CAST({col_sql} AS VARCHAR))"
        return f"CASE WHEN regexp_full_match({trimmed}, '^[+-]?[0-9]+$') THEN TRY_CAST({trimmed} AS HUGEINT) END"

    @classmethod
    def _has_large_int_literal(cls, *num_lits: str) -> bool:
        with localcontext() as ctx:
            ctx.prec = 80
            return any(
                _EXACT_INT_STR_RE.match(lit) and abs(Decimal(lit)) >= _MAX_EXACT_DOUBLE_INT
                for lit in num_lits
            )

    @classmethod
    def _varchar_numeric_lhs(
        cls,
        col_sql: str,
        has_native_numeric: bool,
        col_meta: ColumnMeta | None,
        *num_lits: str,
    ) -> str:
        """Return SQL numeric expression for predicate LHS, preserving >=53-bit integers on VARCHAR columns."""
        if has_native_numeric:
            return col_sql
        if num_lits and all(_EXACT_INT_STR_RE.match(lit) for lit in num_lits) and cls._has_large_int_literal(*num_lits):
            return cls._varchar_exact_int_expr(col_sql)
        locale = col_meta.numeric_locale if col_meta else None
        return cls.numeric_text_expr(col_sql, locale=locale)

    @staticmethod
    def _parse_decimal_ps(native_type: str) -> tuple[int, int] | None:
        m = _DECIMAL_TYPE_RE.match((native_type or "").strip().upper())
        if not m:
            return None
        if m.group(1) is None:
            return (18, 3)
        p = int(m.group(1))
        s = int(m.group(2)) if m.group(2) is not None else 0
        if not (1 <= p <= 38 and 0 <= s <= p):
            return None
        return (p, s)

    @classmethod
    def _build_decimal_predicate(
        cls,
        col_sql: str,
        op: FilterOperator,
        num_lits: list[str],
        p: int,
        s: int,
        *,
        has_none: bool = False,
    ) -> str:
        """Build scale- and precision-safe predicates on DECIMAL(P, S) without widening DuckDB scale."""
        with localcontext() as ctx:
            ctx.prec = 80
            quantum = Decimal(10) ** (-s)
            max_val = (Decimal(10) ** (p - s)) - quantum
            min_val = -max_val

            def _fmt(d: Decimal) -> str:
                return f"CAST('{format(d.quantize(quantum), 'f')}' AS DECIMAL({p}, {s}))"

            def _is_exact(d: Decimal) -> bool:
                return min_val <= d <= max_val and d == d.quantize(quantum)

            if op == FilterOperator.EQUALS:
                d = Decimal(num_lits[0])
                return f"{col_sql} = {_fmt(d)}" if _is_exact(d) else "FALSE"

            if op == FilterOperator.NOT_EQUALS:
                d = Decimal(num_lits[0])
                return f"{col_sql} IS DISTINCT FROM {_fmt(d)}" if _is_exact(d) else "TRUE"

            if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
                exact_lits = [_fmt(d) for lit in num_lits if _is_exact(d := Decimal(lit))]
                if op == FilterOperator.IN_LIST:
                    parts: list[str] = []
                    if exact_lits:
                        parts.append(f"{col_sql} IN ({', '.join(exact_lits)})")
                    if has_none:
                        parts.append(f"{col_sql} IS NULL")
                    if not parts:
                        return "FALSE"
                    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
                if not exact_lits:
                    return f"{col_sql} IS NOT NULL" if has_none else "TRUE"
                if has_none:
                    return f"({col_sql} IS NOT NULL AND {col_sql} NOT IN ({', '.join(exact_lits)}))"
                return f"({col_sql} IS NULL OR {col_sql} NOT IN ({', '.join(exact_lits)}))"

            if op in (FilterOperator.GT, FilterOperator.GTE):
                d = Decimal(num_lits[0])
                exact = d == d.quantize(quantum)
                d_eff = (d + quantum) if (op == FilterOperator.GT and exact) else d.quantize(quantum, rounding=ROUND_CEILING)
                if d_eff > max_val:
                    return "FALSE"
                if d_eff <= min_val:
                    return f"{col_sql} IS NOT NULL"
                return f"{col_sql} >= {_fmt(d_eff)}"

            if op in (FilterOperator.LT, FilterOperator.LTE):
                d = Decimal(num_lits[0])
                exact = d == d.quantize(quantum)
                d_eff = (d - quantum) if (op == FilterOperator.LT and exact) else d.quantize(quantum, rounding=ROUND_FLOOR)
                if d_eff < min_val:
                    return "FALSE"
                if d_eff >= max_val:
                    return f"{col_sql} IS NOT NULL"
                return f"{col_sql} <= {_fmt(d_eff)}"

            # BETWEEN (caller guarantees lo_d <= hi_d)
            lo = Decimal(num_lits[0]).quantize(quantum, rounding=ROUND_CEILING)
            hi = Decimal(num_lits[1]).quantize(quantum, rounding=ROUND_FLOOR)
            if lo > hi or lo > max_val or hi < min_val:
                return "FALSE"
            lo = max(lo, min_val)
            hi = min(hi, max_val)
            return f"{col_sql} BETWEEN {_fmt(lo)} AND {_fmt(hi)}"

    @classmethod
    def _build_varchar_range_or_cmp(
        cls,
        col_sql: str,
        col_meta: ColumnMeta | None,
        op_sql: str,
        *num_lits: str,
    ) -> str:
        """Build exact range/inequality SQL on VARCHAR numeric columns when >=53-bit integers are involved."""
        locale = col_meta.numeric_locale if col_meta else None
        exact_int = cls._varchar_exact_int_expr(col_sql)
        with localcontext() as ctx:
            ctx.prec = 80
            fits_dec38 = all(abs(Decimal(lit)) <= _DECIMAL38_6_MAX for lit in num_lits)
        non_int_expr = (
            cls.numeric_text_decimal_expr(col_sql, locale=locale)
            if fits_dec38
            else cls.numeric_text_expr(col_sql, locale=locale)
        )
        if op_sql == "BETWEEN":
            int_cmp = f"({exact_int} BETWEEN {num_lits[0]} AND {num_lits[1]})"
            dec_cmp = f"({non_int_expr} BETWEEN {num_lits[0]} AND {num_lits[1]})"
        else:
            int_cmp = f"({exact_int} {op_sql} {num_lits[0]})"
            dec_cmp = f"({non_int_expr} {op_sql} {num_lits[0]})"
        return f"CASE WHEN {exact_int} IS NOT NULL THEN {int_cmp} ELSE {dec_cmp} END"

    @classmethod
    def _build_order_by_clause(
        cls,
        order_by: list[tuple[str, bool]],
        col_type_map: dict[str, ColumnMeta],
        agg_aliases: set[str] | None = None,
    ) -> str:
        """Compile ORDER BY clause using numeric/date parsing for text-stored numeric/date columns."""
        order_items = []
        aliases = agg_aliases or set()
        for col, asc in order_by:
            direction = "ASC" if asc else "DESC"
            quoted = cls.quote_ident(col)
            meta = None if col in aliases else col_type_map.get(col)
            nt_up = (meta.native_type or "").upper() if meta is not None else ""
            if meta is not None and meta.is_numeric() and not meta.has_native_numeric_type():
                expr = cls.numeric_text_expr(quoted, locale=meta.numeric_locale)
                order_items.append(f"{expr} {direction} NULLS LAST")
            elif meta is not None and meta.data_type == DataType.DATE and (
                not nt_up or any(t in nt_up for t in ("VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR"))
            ):
                order_items.append(f"{cls.date_text_expr(quoted, kind='TIMESTAMP')} {direction} NULLS LAST")
            else:
                order_items.append(f"{quoted} {direction}")
        return " ORDER BY " + ", ".join(order_items)

    @classmethod
    def _build_filter_predicate(
        cls,
        f: FilterRule,
        col_sql: str,
        is_numeric: bool = False,
        has_native_numeric: bool = False,
        col_meta: ColumnMeta | None = None,
    ) -> str | None:
        """Translate a single FilterRule into an SQL condition."""
        op = f.operator
        op_val = op.value if hasattr(op, "value") else str(op)
        val = f.value
        dtype = col_meta.data_type if col_meta is not None else (DataType.NUMERIC if is_numeric else DataType.TEXT)
        native_type = (col_meta.native_type or "").upper() if col_meta is not None else ""
        locale = col_meta.numeric_locale if col_meta is not None else None

        # Nullability checks
        if op == FilterOperator.IS_NULL:
            if dtype in (DataType.NUMERIC, DataType.DATE, DataType.BOOLEAN) or is_numeric:
                return f"{col_sql} IS NULL"
            return f"({col_sql} IS NULL OR TRIM(CAST({col_sql} AS VARCHAR)) = '')"
        if op == FilterOperator.IS_NOT_NULL:
            if dtype in (DataType.NUMERIC, DataType.DATE, DataType.BOOLEAN) or is_numeric:
                return f"{col_sql} IS NOT NULL"
            return f"({col_sql} IS NOT NULL AND TRIM(CAST({col_sql} AS VARCHAR)) != '')"

        if (val is None or (isinstance(val, str) and not val.strip())) and not (
            op == FilterOperator.BETWEEN and f.value_to is not None
        ):
            return None
        if isinstance(val, (list, tuple, set)) and op not in (
            FilterOperator.IN_LIST,
            FilterOperator.NOT_IN_LIST,
            FilterOperator.BETWEEN,
        ):
            return None

        def _date_lhs(kind: str) -> str:
            if kind == "TIME" and native_type.startswith("TIME") and "TIMESTAMP" not in native_type:
                return col_sql
            if kind == "DATE" and "DATE" in native_type and "TIME" not in native_type:
                return col_sql
            if kind == "TIMESTAMP" and "TIMESTAMP" in native_type and "TZ" not in native_type and "TIME ZONE" not in native_type:
                return col_sql
            if kind == "TIMESTAMPTZ" and ("TIMESTAMPTZ" in native_type or "TIME ZONE" in native_type):
                return col_sql
            if not native_type or any(t in native_type for t in ("VARCHAR", "TEXT", "CHAR", "STRING")):
                return cls.date_text_expr(col_sql, kind)
            return f"TRY_CAST({col_sql} AS {kind})"

        # Categorical / Multi-value IN_LIST and NOT_IN_LIST (handled before string stripping)
        if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
            if not isinstance(val, (list, tuple, set)) or len(val) == 0:
                return None
            has_none = any(item is None for item in val)
            non_null_items = [item for item in val if item is not None]

            if dtype == DataType.BOOLEAN:
                bool_strs = []
                for item in non_null_items:
                    parsed_b = cls._parse_bool_literal(item)
                    if parsed_b is None:
                        return None
                    bool_strs.append("'true'" if parsed_b else "'false'")
                if not bool_strs and not has_none:
                    return None
                if op == FilterOperator.IN_LIST:
                    parts: list[str] = []
                    if bool_strs:
                        parts.append(f"LOWER(CAST({col_sql} AS VARCHAR)) IN ({', '.join(bool_strs)})")
                    if has_none:
                        parts.append(f"{col_sql} IS NULL")
                    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
                if not bool_strs:
                    return f"{col_sql} IS NOT NULL"
                if has_none:
                    return f"({col_sql} IS NOT NULL AND LOWER(CAST({col_sql} AS VARCHAR)) NOT IN ({', '.join(bool_strs)}))"
                return f"({col_sql} IS NULL OR LOWER(CAST({col_sql} AS VARCHAR)) NOT IN ({', '.join(bool_strs)}))"

            if is_numeric:
                num_lits: list[str] = []
                for item in non_null_items:
                    lit = cls._format_numeric_literal(item, native_type=native_type, locale=locale)
                    if lit is None:
                        return None
                    num_lits.append(lit)
                if not num_lits and not has_none:
                    return None
                if has_native_numeric and (dec_ps := cls._parse_decimal_ps(native_type)) is not None:
                    return cls._build_decimal_predicate(
                        col_sql, op, num_lits, dec_ps[0], dec_ps[1], has_none=has_none
                    )
                if not has_native_numeric and num_lits:
                    with localcontext() as ctx:
                        ctx.prec = 80
                        large_int_lits = [
                            x for x in num_lits if _EXACT_INT_STR_RE.match(x) and abs(Decimal(x)) >= _MAX_EXACT_DOUBLE_INT
                        ]
                    other_lits = [x for x in num_lits if x not in large_int_lits]
                    if large_int_lits and other_lits:
                        int_lhs = cls._varchar_exact_int_expr(col_sql)
                        num_lhs = cls.numeric_text_expr(col_sql, locale=locale)
                        if op == FilterOperator.IN_LIST:
                            parts = [
                                f"{int_lhs} IN ({', '.join(large_int_lits)})",
                                f"{num_lhs} IN ({', '.join(other_lits)})",
                            ]
                            if has_none:
                                parts.append(f"{col_sql} IS NULL")
                            return f"({' OR '.join(parts)})"
                        neg_int = f"({int_lhs} IS NULL OR {int_lhs} NOT IN ({', '.join(large_int_lits)}))"
                        neg_num = f"({num_lhs} IS NULL OR {num_lhs} NOT IN ({', '.join(other_lits)}))"
                        if has_none:
                            return f"({col_sql} IS NOT NULL AND {neg_int} AND {neg_num})"
                        return f"({neg_int} AND {neg_num})"

                lhs = cls._varchar_numeric_lhs(col_sql, has_native_numeric, col_meta, *num_lits)
                if op == FilterOperator.IN_LIST:
                    parts = []
                    if num_lits:
                        parts.append(f"{lhs} IN ({', '.join(num_lits)})")
                    if has_none:
                        parts.append(f"{col_sql} IS NULL")
                    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
                if not num_lits:
                    return f"{col_sql} IS NOT NULL"
                if has_none:
                    if has_native_numeric:
                        return f"({col_sql} IS NOT NULL AND {lhs} NOT IN ({', '.join(num_lits)}))"
                    return f"({col_sql} IS NOT NULL AND ({lhs} IS NULL OR {lhs} NOT IN ({', '.join(num_lits)})))"
                return f"({lhs} IS NULL OR {lhs} NOT IN ({', '.join(num_lits)}))"

            esc_items = [f"'{cls.escape_str_literal(str(item))}'" for item in non_null_items]
            if not esc_items and not has_none:
                return None
            if op == FilterOperator.IN_LIST:
                parts = []
                if esc_items:
                    parts.append(f"CAST({col_sql} AS VARCHAR) IN ({', '.join(esc_items)})")
                if has_none:
                    parts.append(f"{col_sql} IS NULL")
                return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
            if not esc_items:
                return f"{col_sql} IS NOT NULL"
            if has_none:
                return f"({col_sql} IS NOT NULL AND CAST({col_sql} AS VARCHAR) NOT IN ({', '.join(esc_items)}))"
            return f"({col_sql} IS NULL OR CAST({col_sql} AS VARCHAR) NOT IN ({', '.join(esc_items)}))"

        # REGEX (preserve literal quotes inside pattern)
        if op == FilterOperator.REGEX:
            raw_regex = str(val).strip()
            if not cls.is_valid_duckdb_regex(raw_regex):
                return None
            esc = cls.escape_str_literal(raw_regex)
            if f.case_sensitive:
                return f"regexp_matches(CAST({col_sql} AS VARCHAR), '{esc}')"
            return f"regexp_matches(CAST({col_sql} AS VARCHAR), '{esc}', 'i')"

        # Boolean scalar EQUALS / NOT_EQUALS
        if dtype == DataType.BOOLEAN and op in (FilterOperator.EQUALS, FilterOperator.NOT_EQUALS):
            bool_v = cls._parse_bool_literal(val)
            if bool_v is None:
                return None
            bool_sql = "TRUE" if bool_v else "FALSE"
            lhs = col_sql if "BOOL" in native_type else f"TRY_CAST({col_sql} AS BOOLEAN)"
            if op == FilterOperator.EQUALS:
                return f"{lhs} = {bool_sql}"
            return f"{lhs} IS DISTINCT FROM {bool_sql}"

        # Date / Timestamp / Time comparisons & equality
        if dtype == DataType.DATE and op in (
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.GT,
            FilterOperator.GTE,
            FilterOperator.LT,
            FilterOperator.LTE,
            FilterOperator.BETWEEN,
        ):
            is_time_col = native_type.startswith("TIME") and "TIMESTAMP" not in native_type

            def _parse_temporal(raw_t: Any) -> tuple[str, str] | None:
                if is_time_col:
                    s_t = str(raw_t).strip()
                    if _TIME_RE.match(s_t):
                        try:
                            datetime.time.fromisoformat(s_t)
                            return ("TIME", s_t)
                        except ValueError:
                            return None
                    return None
                return cls._parse_date_or_ts_literal(raw_t)

            def _temporal_sort_key(kind: str, iso_s: str) -> Any:
                if kind == "TIME":
                    return datetime.time.fromisoformat(iso_s)
                if kind == "DATE":
                    return datetime.datetime.fromisoformat(iso_s)
                dt = datetime.datetime.fromisoformat(iso_s.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    return dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                return dt

            if op == FilterOperator.BETWEEN:
                if f.value_to is not None:
                    raw_min, raw_max = val, f.value_to
                elif isinstance(val, (tuple, list)) and len(val) == 2:
                    raw_min, raw_max = val[0], val[1]
                else:
                    return None
                p_min = _parse_temporal(raw_min)
                p_max = _parse_temporal(raw_max)
                if p_min is None or p_max is None:
                    return None
                k_min, iso_min = p_min
                k_max, iso_max = p_max
                if _temporal_sort_key(k_min, iso_min) > _temporal_sort_key(k_max, iso_max):
                    k_min, iso_min, k_max, iso_max = k_max, iso_max, k_min, iso_min
                if is_time_col:
                    kind = "TIME"
                elif "TIMESTAMPTZ" in (k_min, k_max):
                    kind = "TIMESTAMPTZ"
                elif "TIMESTAMP" in (k_min, k_max):
                    kind = "TIMESTAMP"
                else:
                    kind = "DATE"
                if kind in ("TIMESTAMP", "TIMESTAMPTZ"):
                    if k_min == "DATE":
                        iso_min = f"{iso_min} 00:00:00"
                    if k_max == "DATE":
                        iso_max = f"{iso_max} 23:59:59.999999"
                lhs = _date_lhs(kind)
                return f"{lhs} BETWEEN {kind} '{cls.escape_str_literal(iso_min)}' AND {kind} '{cls.escape_str_literal(iso_max)}'"

            parsed_dt = _parse_temporal(val)
            if parsed_dt is not None:
                kind, iso_val = parsed_dt
                lhs = _date_lhs(kind)
                lit = f"{kind} '{cls.escape_str_literal(iso_val)}'"
                if op == FilterOperator.EQUALS:
                    return f"{lhs} = {lit}"
                if op == FilterOperator.NOT_EQUALS:
                    return f"{lhs} IS DISTINCT FROM {lit}"
                return f"{lhs} {op_val} {lit}"
            return None

        # Strip only balanced outer quote pairs for text operations
        raw_str = str(val).strip()
        clean_val = cls._strip_matching_outer_quotes(raw_str)

        # Text matching
        if op == FilterOperator.CONTAINS:
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            tokens = cls.parse_search_tokens(raw_str)
            if not tokens:
                return None
            term_op = cls._normalize_boolean_op(f.term_logic)
            join_op = f" {term_op} "
            word_preds = [
                cls._build_like_expr(base, "%", t if f.case_sensitive else t.lower(), "%", negated=False)
                for t in tokens
            ]
            if len(word_preds) > 1:
                return f"({join_op.join(word_preds)})"
            return word_preds[0]

        if op == FilterOperator.NOT_CONTAINS:
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            tokens = cls.parse_search_tokens(raw_str)
            if not tokens:
                return None
            term_op = cls._normalize_boolean_op(f.term_logic)
            # De Morgan's Law: NOT(A OR B) == (NOT A AND NOT B); NOT(A AND B) == (NOT A OR NOT B)
            demorgan_op = "AND" if term_op == "OR" else "OR"
            preds = [
                cls._build_like_expr(base, "%", t if f.case_sensitive else t.lower(), "%", negated=True)
                for t in tokens
            ]
            if len(preds) > 1:
                return f"({col_sql} IS NULL OR ({f' {demorgan_op} '.join(preds)}))"
            return f"({col_sql} IS NULL OR {preds[0]})"

        if op == FilterOperator.STARTS_WITH:
            term = clean_val if f.case_sensitive else clean_val.lower()
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return cls._build_like_expr(base, "", term, "%", negated=False)

        if op == FilterOperator.ENDS_WITH:
            term = clean_val if f.case_sensitive else clean_val.lower()
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return cls._build_like_expr(base, "%", term, "", negated=False)

        if op == FilterOperator.EQUALS:
            if is_numeric:
                num_lit = cls._format_numeric_literal(val, native_type=native_type, locale=locale)
                if num_lit is None:
                    return None
                if has_native_numeric and (dec_ps := cls._parse_decimal_ps(native_type)) is not None:
                    return cls._build_decimal_predicate(col_sql, op, [num_lit], dec_ps[0], dec_ps[1])
                lhs = cls._varchar_numeric_lhs(col_sql, has_native_numeric, col_meta, num_lit)
                return f"{lhs} = {num_lit}"
            esc = cls.escape_str_literal(clean_val.lower() if not f.case_sensitive else clean_val)
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return f"{base} = '{esc}'"

        if op == FilterOperator.NOT_EQUALS:
            if is_numeric:
                num_lit = cls._format_numeric_literal(val, native_type=native_type, locale=locale)
                if num_lit is None:
                    return None
                if has_native_numeric and (dec_ps := cls._parse_decimal_ps(native_type)) is not None:
                    return cls._build_decimal_predicate(col_sql, op, [num_lit], dec_ps[0], dec_ps[1])
                lhs = cls._varchar_numeric_lhs(col_sql, has_native_numeric, col_meta, num_lit)
                return f"{lhs} IS DISTINCT FROM {num_lit}"
            esc = cls.escape_str_literal(clean_val.lower() if not f.case_sensitive else clean_val)
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return f"({col_sql} IS NULL OR {base} != '{esc}')"

        # Numeric comparisons
        if op in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE):
            num_lit = cls._format_numeric_literal(val, native_type=native_type, locale=locale)
            if num_lit is None:
                return None
            if has_native_numeric and (dec_ps := cls._parse_decimal_ps(native_type)) is not None:
                return cls._build_decimal_predicate(col_sql, op, [num_lit], dec_ps[0], dec_ps[1])
            if not has_native_numeric and cls._has_large_int_literal(num_lit):
                return cls._build_varchar_range_or_cmp(col_sql, col_meta, op_val, num_lit)
            lhs = cls._varchar_numeric_lhs(col_sql, has_native_numeric, col_meta, num_lit)
            return f"{lhs} {op_val} {num_lit}"

        if op == FilterOperator.BETWEEN:
            if f.value_to is not None:
                raw_min, raw_max = val, f.value_to
            elif isinstance(val, (tuple, list)) and len(val) == 2:
                raw_min, raw_max = val[0], val[1]
            else:
                return None
            min_lit = cls._format_numeric_literal(raw_min, native_type=native_type, locale=locale)
            max_lit = cls._format_numeric_literal(raw_max, native_type=native_type, locale=locale)
            if min_lit is None or max_lit is None:
                return None
            with localcontext() as ctx:
                ctx.prec = 80
                if Decimal(min_lit) > Decimal(max_lit):
                    min_lit, max_lit = max_lit, min_lit
            if has_native_numeric and (dec_ps := cls._parse_decimal_ps(native_type)) is not None:
                return cls._build_decimal_predicate(col_sql, op, [min_lit, max_lit], dec_ps[0], dec_ps[1])
            if not has_native_numeric and cls._has_large_int_literal(min_lit, max_lit):
                return cls._build_varchar_range_or_cmp(col_sql, col_meta, "BETWEEN", min_lit, max_lit)
            lhs = cls._varchar_numeric_lhs(col_sql, has_native_numeric, col_meta, min_lit, max_lit)
            return f"{lhs} BETWEEN {min_lit} AND {max_lit}"

        _ = locale
        return None

    @classmethod
    def build_select_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Compile a full SELECT query with filtering, grouping, sorting, and pagination."""
        where_clause = cls.build_where_clause(spec, schema_columns)

        # Check if query is an aggregation / group by
        if spec.group_by_columns or spec.aggregations:
            return cls._build_aggregated_query(
                table_ref, spec, where_clause, schema_columns=schema_columns
            )

        # Standard projection query
        select_cols = (
            ", ".join(cls.quote_ident(c) for c in spec.selected_columns)
            if spec.selected_columns
            else "*"
        )

        query = f"SELECT {select_cols} FROM {table_ref} {where_clause}".strip()

        # Ordering
        if spec.order_by:
            col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}
            query += cls._build_order_by_clause(spec.order_by, col_type_map)

        # Pagination
        if spec.limit is not None:
            query += f" LIMIT {max(0, int(spec.limit))}"
        if spec.offset is not None:
            query += f" OFFSET {max(0, int(spec.offset))}"

        return query

    @classmethod
    def _build_aggregated_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        where_clause: str,
        include_order_by: bool = True,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Build GROUP BY with aggregations."""
        select_parts: list[str] = []
        group_by_parts: list[str] = []
        col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}

        if spec.group_by_columns:
            for col in spec.group_by_columns:
                quoted = cls.quote_ident(col)
                select_parts.append(quoted)
                group_by_parts.append(quoted)

        agg_aliases: set[str] = set()
        if spec.aggregations:
            for agg in spec.aggregations:
                agg_aliases.add(agg.display_alias)
                alias_quoted = cls.quote_ident(agg.display_alias)
                col_meta = col_type_map.get(agg.column)
                expr = cls._build_agg_expr(agg.func, agg.column, col_meta=col_meta)
                select_parts.append(f"{expr} AS {alias_quoted}")

        if not select_parts:
            select_parts.append("COUNT(*) AS total_count")

        select_clause = ", ".join(select_parts)
        query = f"SELECT {select_clause} FROM {table_ref} {where_clause}".strip()

        if group_by_parts:
            query += " GROUP BY " + ", ".join(group_by_parts)

        if include_order_by:
            if spec.order_by:
                query += cls._build_order_by_clause(spec.order_by, col_type_map, agg_aliases=agg_aliases)
            elif spec.aggregations:
                # Default order by first aggregation DESC
                first_agg_alias = cls.quote_ident(spec.aggregations[0].display_alias)
                query += f" ORDER BY {first_agg_alias} DESC"

        if spec.limit is not None:
            query += f" LIMIT {max(0, int(spec.limit))}"
        if spec.offset is not None:
            query += f" OFFSET {max(0, int(spec.offset))}"

        return query

    @classmethod
    def _build_agg_expr(
        cls,
        func: AggregationFunc | str,
        col: str,
        col_meta: ColumnMeta | None = None,
    ) -> str:
        func_enum = (
            func
            if isinstance(func, AggregationFunc)
            else AggregationFunc(str(func).strip().lower())
        )
        if func_enum == AggregationFunc.COUNT and col == "*":
            return "COUNT(*)"
        col_quoted = cls.quote_ident(col)
        if func_enum == AggregationFunc.COUNT:
            return f"COUNT({col_quoted})"
        if func_enum == AggregationFunc.COUNT_DISTINCT:
            return f"COUNT(DISTINCT {col_quoted})"
        is_native_num = col_meta is not None and col_meta.has_native_numeric_type()
        locale = col_meta.numeric_locale if col_meta is not None else None
        num_expr = col_quoted if is_native_num else cls.numeric_text_expr(col_quoted, locale=locale)
        if func_enum == AggregationFunc.SUM:
            return f"SUM({num_expr})"
        if func_enum == AggregationFunc.AVG:
            return f"AVG({num_expr})"
        # MIN/MAX on numbers or dates stored as text must compare numerically / chronologically,
        # not alphabetically ("999" > "1500000", "31/12/2023" > "09/02/2024", "N/D").
        nt_up = (col_meta.native_type or "").upper() if col_meta is not None else ""
        is_text_storage = not nt_up or any(t in nt_up for t in ("VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR"))
        if col_meta is not None and col_meta.is_numeric():
            minmax_expr = num_expr
        elif col_meta is not None and col_meta.data_type == DataType.DATE and is_text_storage:
            minmax_expr = cls.date_text_expr(col_quoted, kind="TIMESTAMP")
        else:
            minmax_expr = col_quoted
        if func_enum == AggregationFunc.MIN:
            return f"MIN({minmax_expr})"
        if func_enum == AggregationFunc.MAX:
            return f"MAX({minmax_expr})"
        raise ValueError(f"Funzione di aggregazione non supportata: {func!r}")

    @classmethod
    def build_count_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Build query to count matching rows without fetching them."""
        where_clause = cls.build_where_clause(spec, schema_columns)
        if spec.group_by_columns:
            group_sql = ", ".join(cls.quote_ident(c) for c in spec.group_by_columns)
            sub = f"SELECT 1 FROM {table_ref} {where_clause} GROUP BY {group_sql}".strip()
            return f"SELECT COUNT(*) FROM ({sub}) AS subquery"
        if spec.aggregations:
            count_spec = replace(spec, limit=None, offset=None, order_by=None)
            sub = cls._build_aggregated_query(
                table_ref, count_spec, where_clause, include_order_by=False, schema_columns=schema_columns
            )
            return f"SELECT COUNT(*) FROM ({sub}) AS subquery"
        return f"SELECT COUNT(*) FROM {table_ref} {where_clause}".strip()

    @classmethod
    def sanitize_export_select(
        cls,
        inner_select: str,
        describe_rows: list[tuple[Any, ...]],
        export_format: str,
        hugeint_modes: dict[str, str] | None = None,
    ) -> tuple[str, list[str]]:
        """Wrap an export SELECT to preserve HUGEINT precision, make JSON RFC-8259 valid, and list text cols."""
        fmt = export_format.lower().strip()
        proj_parts: list[str] = []
        text_cols: list[str] = []
        needs_wrap = False
        modes = hugeint_modes or {}

        for row in describe_rows:
            col_name = str(row[0])
            native = str(row[1]).upper()
            q = cls.quote_ident(col_name)
            base = native.split("(", 1)[0].strip()

            if "VARCHAR" in native or base in ("TEXT", "STRING", "CHAR", "BPCHAR"):
                text_cols.append(col_name)

            if base in ("HUGEINT", "UHUGEINT"):
                needs_wrap = True
                mode = modes.get(col_name)
                if mode == "bigint":
                    proj_parts.append(f"CAST({q} AS BIGINT) AS {q}")
                elif fmt == "parquet":
                    if mode == "varchar":
                        proj_parts.append(f"CAST({q} AS VARCHAR) AS {q}")
                    else:
                        proj_parts.append(f"COALESCE(TRY_CAST({q} AS DECIMAL(38, 0)), NULL) AS {q}")
                else:
                    proj_parts.append(f"CAST({q} AS VARCHAR) AS {q}")
                    if fmt == "csv":
                        text_cols.append(col_name)
            elif fmt == "json" and base in ("DOUBLE", "FLOAT", "FLOAT4", "FLOAT8", "REAL"):
                needs_wrap = True
                proj_parts.append(f"CASE WHEN isfinite({q}) THEN {q} ELSE NULL END AS {q}")
            else:
                proj_parts.append(q)

        if needs_wrap and proj_parts:
            wrapped = f"SELECT {', '.join(proj_parts)} FROM ({inner_select}) AS __grabber_export"
            return wrapped, list(dict.fromkeys(text_cols))
        return inner_select, list(dict.fromkeys(text_cols))

    @classmethod
    def build_export_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        output_path: str,
        export_format: str = "csv",
        schema_columns: list[ColumnMeta] | None = None,
        force_quote_text: bool = False,
    ) -> str:
        """
        Build an out-of-core COPY query for direct streaming export to disk.
        Does not load the result into Python memory.
        """
        fmt = export_format.lower().strip()
        if fmt not in ("csv", "parquet", "json"):
            raise ValueError(f"Formato di esportazione non supportato: {export_format!r}")

        export_spec = replace(spec, limit=None, offset=None)
        inner_select = cls.build_select_query(table_ref, export_spec, schema_columns)
        clean_out = cls.escape_str_literal(output_path)

        text_cols: list[str] = []
        if schema_columns and not (spec.group_by_columns or spec.aggregations):
            col_map = {c.name: c for c in schema_columns}
            projected_names = spec.selected_columns or [c.name for c in schema_columns]
            pseudo_describe = [
                (name, col_map[name].native_type if name in col_map else "VARCHAR")
                for name in projected_names
            ]
            inner_select, text_cols = cls.sanitize_export_select(inner_select, pseudo_describe, fmt)
        elif schema_columns and (spec.group_by_columns or spec.aggregations):
            col_map = {c.name: c for c in schema_columns}
            agg_describe: list[tuple[str, str]] = []
            for col in spec.group_by_columns or []:
                meta = col_map.get(col)
                agg_describe.append((col, meta.native_type if meta is not None else "VARCHAR"))
            for agg in spec.aggregations or []:
                fn = agg.func if isinstance(agg.func, AggregationFunc) else AggregationFunc(str(agg.func).strip().lower())
                if fn in (AggregationFunc.COUNT, AggregationFunc.COUNT_DISTINCT):
                    nt = "BIGINT"
                elif fn == AggregationFunc.AVG:
                    nt = "DOUBLE"
                elif fn == AggregationFunc.SUM:
                    meta = col_map.get(agg.column)
                    base = (meta.native_type or "").upper().split("(", 1)[0].strip() if meta else ""
                    nt = "HUGEINT" if base in _NATIVE_EXACT_INT_BASES else "DOUBLE"
                else:
                    meta = col_map.get(agg.column)
                    nt = meta.native_type if (meta and meta.has_native_numeric_type()) else (
                        "DOUBLE" if (meta and meta.is_numeric()) else (meta.native_type if meta else "VARCHAR")
                    )
                agg_describe.append((agg.display_alias, nt))
            if agg_describe:
                inner_select, text_cols = cls.sanitize_export_select(inner_select, agg_describe, fmt)

        if fmt == "parquet":
            return f"COPY ({inner_select}) TO '{clean_out}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        elif fmt == "json":
            return f"COPY ({inner_select}) TO '{clean_out}' (FORMAT JSON, ARRAY true)"
        else:
            if force_quote_text and text_cols:
                quoted_cols = ", ".join(cls.quote_ident(c) for c in text_cols)
                return (
                    f"COPY ({inner_select}) TO '{clean_out}' "
                    f"WITH (FORMAT CSV, HEADER true, DELIMITER ',', FORCE_QUOTE ({quoted_cols}))"
                )
            return f"COPY ({inner_select}) TO '{clean_out}' WITH (FORMAT CSV, HEADER true, DELIMITER ',')"
