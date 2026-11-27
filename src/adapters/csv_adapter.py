"""
CSV Adapter for streaming out-of-core data access using DuckDB.
Handles delimiters, encodings, multi-file globs, quotes, messy characters, and schema sniffing.
"""

from __future__ import annotations

import contextlib
import csv
import glob
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

import duckdb

from src.adapters.type_utils import (
    CSV_READER_VERSION,
    EU_COMMA_DECIMAL_SQL_REGEX,
    EU_MULTI_DOT_THOUSANDS_SQL_REGEX,
    LONG_INT_ID_16_SQL_REGEX,
    US_THOUSANDS_SQL_REGEX,
    ZERO_PADDED_SQL_REGEX,
    _ambiguous_code_sample_looks_numeric,
    build_column_metas,
    compute_files_cache_key,
    escape_duckdb_file_expr,
    escape_sql_literal,
    is_ambiguous_code_column,
    is_code_like_column,
    safe_commonpath,
)
from src.core.interfaces import IDatasetAdapter
from src.core.models import DatasetSchema
from src.core.paths import get_parquet_cache_dir, get_spill_dir

logger = logging.getLogger(__name__)

_EU_DECIMAL_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d+$")
_DOT_DECIMAL_RE = re.compile(r"^[+-]?(?:0\.\d+|[1-9]\d{3,}\.\d+|\d+\.\d{1,2}|\d+\.\d{4,})$")
_LONG_INT_ID_SQL_REGEX = r"^\s*[-+]?[0-9]{19,}\s*$"
_PLAIN_NUM_WITH_DOT_SQL_REGEX = r"^\s*[-+]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][-+]?\d+)?|\d+[eE][-+]?\d+)\s*$"
_ALL_PLAIN_NUM_SQL_REGEX = r"^\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\s*$"
_HEAD_SAMPLE_ROWS = 2000
_SPREAD_SAMPLE_POINTS = 16
_SPREAD_SAMPLE_BYTES = 65536


class CsvAdapter(IDatasetAdapter):
    """Adapter for CSV datasets."""

    def __init__(
        self,
        delimiter: str | None = None,
        parallel: bool | None = None,
        cache_dir: Path | None = None,
        memory_limit: str | None = None,
        threads: int | None = None,
        temp_dir: Path | None = None,
    ):
        self.delimiter = delimiter
        self.parallel = parallel
        self._cache_dir = cache_dir or get_parquet_cache_dir()
        self._memory_limit = memory_limit
        self._threads = threads
        self._temp_dir = temp_dir
        # Columns widened to VARCHAR after DuckDB reported a type-conversion error on them.
        # Rows are never dropped: an incompatible value widens the column type instead.
        self.forced_varchar_columns: set[str] = set()
        # Columns holding at least one zero-padded digit string (P.IVA, CAP...) in the *whole* source:
        # always read as VARCHAR so DuckDB never casts them to numbers and drops leading zeros.
        self.zero_padded_columns: set[str] = set()
        self.long_int_columns: set[str] = set()
        self.eu_numeric_columns: set[str] = set()
        self.late_float_columns: set[str] = set()
        self.forced_encoding: str | None = None
        self.csv_warnings: list[str] = []
        self._traits_cache: dict[
            tuple[str, tuple[str, ...], str | None],
            tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]],
        ] = {}
        self._header_names_cache: dict[tuple[str, str, tuple[str, ...]], list[str]] = {}
        self._last_sql_source: str | None = None
        self._last_sql_src_sig: str | None = None
        self._last_sql_state_key: Any = None

    @staticmethod
    def read_cache_manifest(cache_path: Path) -> dict[str, Any]:
        """Read manifest.json from a CSV Parquet cache directory, returning {} if absent or invalid."""
        manifest_file = cache_path / "manifest.json"
        if not manifest_file.exists():
            return {}
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def has_valid_cache(cache_path: Path, expected_files: int | None = None) -> bool:
        """Return True only if manifest.json confirms complete indexing AND Parquet parts exist."""
        if not cache_path.exists():
            return False
        data = CsvAdapter.read_cache_manifest(cache_path)
        if data.get("completed") is not True:
            return False
        if expected_files is not None and int(data.get("file_count", -1)) != expected_files:
            return False
        return any(cache_path.glob("**/*.parquet"))

    def _open_helper_conn(self) -> duckdb.DuckDBPyConnection:
        """Open a short-lived DuckDB connection bounded by engine memory, thread, and spill settings."""
        conn = duckdb.connect()
        if self._memory_limit:
            conn.execute(f"PRAGMA max_memory='{escape_sql_literal(self._memory_limit)}'")
        if self._threads:
            conn.execute(f"PRAGMA threads={int(self._threads)}")
        spill = self._temp_dir or get_spill_dir()
        spill.mkdir(parents=True, exist_ok=True)
        conn.execute(f"PRAGMA temp_directory='{escape_sql_literal(str(spill))}'")
        return conn

    def get_cache_path(self, path_or_files: Any) -> Path:
        """Derive cache directory for a CSV dataset based on paths, file sizes, and mtimes."""
        key = compute_files_cache_key("csv", path_or_files, extra=f"{CSV_READER_VERSION}|{self.delimiter or ''}")
        return self._cache_dir / key

    def can_handle(self, path: str) -> bool:
        lower = path.lower()
        return lower.endswith((".csv", ".tsv", ".txt"))

    def _detect_encoding_details(self, sample_file: str) -> tuple[str, bool]:
        """Detect encoding across head and evenly spaced offsets; also report if non-ASCII UTF-8 bytes exist."""
        try:
            file_size = os.path.getsize(sample_file)
            with open(sample_file, "rb") as f:
                raw = f.read(65536)
                if not raw:
                    return "utf-8", False
                if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    return "utf-16", True
                chunks = [raw]
                if file_size > 65536 * 2:
                    for i in range(1, 5):
                        f.seek(int(file_size * i / 5))
                        mid = f.read(16384)
                        # Trim possible partial UTF-8 lead/continuation bytes at seek boundaries
                        trim_start = 0
                        while trim_start < min(4, len(mid)) and 0x80 <= mid[trim_start] < 0xC0:
                            trim_start += 1
                        mid = mid[trim_start:]
                        if len(mid) > 4:
                            chunks.append(mid[:-3])
        except OSError:
            return "utf-8", False

        has_non_ascii = any(any(b >= 0x80 for b in c) for c in chunks)
        for c in chunks:
            try:
                c.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return "cp1252", has_non_ascii
        return "utf-8", has_non_ascii

    def _detect_encoding(self, sample_file: str) -> str:
        """Detect UTF-8, UTF-16, or Windows-1252/Latin-1 encoding across the file."""
        enc, _ = self._detect_encoding_details(sample_file)
        return enc

    @staticmethod
    def _iter_spread_rows(sample_file: str, encoding: str, delim: str, num_cols: int) -> list[list[str]]:
        """Sample well-formed rows from evenly spaced byte offsets across the whole file."""
        rows: list[list[str]] = []
        try:
            file_size = os.path.getsize(sample_file)
            if file_size <= _SPREAD_SAMPLE_BYTES * 4:
                return rows
            with open(sample_file, "rb") as fb:
                for i in range(1, _SPREAD_SAMPLE_POINTS + 1):
                    fb.seek(int(file_size * i / (_SPREAD_SAMPLE_POINTS + 1)))
                    chunk = fb.read(_SPREAD_SAMPLE_BYTES).decode(encoding, errors="replace")
                    lines = chunk.splitlines()
                    # Drop the first (partial) and last (possibly truncated) line of the chunk
                    for row in csv.reader(lines[1:-1], delimiter=delim):
                        if len(row) == num_cols:
                            rows.append(row)
        except (OSError, LookupError, csv.Error):
            return rows
        return rows

    def _detect_csv_format_hints(
        self,
        sample_file: str,
        delim: str,
        encoding: str,
    ) -> tuple[bool, bool, bool, bool, dict[str, str]]:
        """Inspect sample rows for backslash escapes, European/dot decimals, ragged rows, and ID columns."""
        uses_backslash_escape = False
        has_eu_decimal = False
        has_dot_decimal = False
        has_ragged_rows = False
        varchar_types: dict[str, str] = {}
        open_enc = "utf-8-sig" if encoding == "utf-8" else encoding

        try:
            with open(sample_file, encoding=open_enc, errors="replace", newline="") as f:
                raw_chunk = f.read(32768)
                # Avoid mistaking RFC-4180 trailing backslashes ("C:\dir\",100) or \" before closing quote
                if not re.search(r'(?<!\\)""', raw_chunk) and re.search(
                    r'\\"(?!\s*(?:' + re.escape(delim) + r"|\r|\n|$))", raw_chunk
                ):
                    uses_backslash_escape = True
                f.seek(0)
                reader = csv.reader(f, delimiter=delim)
                header = next(reader, None)
                if not header:
                    return uses_backslash_escape, False, False, False, varchar_types

                num_cols = len(header)
                col_values: list[list[str]] = [[] for _ in range(num_cols)]

                def _collect(row: list[str], check_ragged: bool = False) -> None:
                    nonlocal has_ragged_rows
                    if check_ragged and row and len(row) != num_cols:
                        has_ragged_rows = True
                    for ci in range(min(num_cols, len(row))):
                        val = row[ci].strip()
                        if val:
                            col_values[ci].append(val)

                for idx, row in enumerate(reader):
                    if idx >= _HEAD_SAMPLE_ROWS:
                        break
                    _collect(row, check_ragged=True)
                for row in self._iter_spread_rows(sample_file, open_enc, delim, num_cols):
                    _collect(row, check_ragged=False)

                for ci, col_name in enumerate(header):
                    if not col_name:
                        continue
                    clean_name = col_name.strip().lstrip("\ufeff")
                    vals = col_values[ci]
                    if is_code_like_column(clean_name) and not (
                        is_ambiguous_code_column(clean_name) and _ambiguous_code_sample_looks_numeric(vals)
                    ):
                        varchar_types[clean_name] = "VARCHAR"
                    if not vals:
                        continue
                    if any(_EU_DECIMAL_RE.match(v) for v in vals):
                        has_eu_decimal = True
                    elif any(_DOT_DECIMAL_RE.match(v) for v in vals):
                        has_dot_decimal = True
        except Exception:
            pass

        return uses_backslash_escape, has_eu_decimal, has_dot_decimal, has_ragged_rows, varchar_types

    def sniff_delimiter(self, sample_file: str) -> str:
        """Sniff delimiter from first few lines of a sample CSV file (quote-aware)."""
        if self.delimiter:
            return self.delimiter

        delimiters = [",", ";", "\t", "|"]
        encoding = self._detect_encoding(sample_file)
        open_enc = "utf-8-sig" if encoding == "utf-8" else encoding

        try:
            with open(sample_file, encoding=open_enc, errors="replace", newline="") as f:
                sample_text = f.read(16384)
        except Exception:
            return ","

        if not sample_text.strip():
            return ","

        # Try Python's quote-aware csv.Sniffer first when multiple lines exist
        lines = [line for line in sample_text.splitlines() if line.strip()]
        if len(lines) >= 2:
            with contextlib.suppress(csv.Error):
                dialect = csv.Sniffer().sniff("\n".join(lines[:20]), delimiters="".join(delimiters))
                if dialect.delimiter in delimiters:
                    return dialect.delimiter

        # Quote-aware delimiter frequency fallback
        def _count_unquoted(line_str: str, sep: str) -> int:
            cnt = 0
            in_quotes = False
            for ch in line_str:
                if ch == '"':
                    in_quotes = not in_quotes
                elif ch == sep and not in_quotes:
                    cnt += 1
            return cnt

        scores = dict.fromkeys(delimiters, 0)
        header = lines[0]
        for d in delimiters:
            header_count = _count_unquoted(header, d)
            if header_count > 0:
                if len(lines) > 1 and all(_count_unquoted(ln, d) == header_count for ln in lines[1:5]):
                    scores[d] += header_count * 10
                else:
                    scores[d] += header_count

        best_delim = max(scores, key=lambda d: scores[d])
        return best_delim if scores[best_delim] > 0 else ","

    def get_source_description(self, path: str) -> dict[str, Any]:
        return {"format": "csv"}

    def build_sql_source(
        self,
        path_or_files: Any,
        delim: str | None = None,
        parallel: bool | None = None,
        all_varchar: bool = False,
    ) -> str:
        """Build the DuckDB read_csv SQL expression.

        With `all_varchar=True` every column is read as raw text with the same dialect (no type
        inference), which is the source used to verify values exactly.
        """
        if isinstance(path_or_files, list):
            file_paths = [escape_duckdb_file_expr(p) for p in path_or_files]
            if len(file_paths) == 1:
                files_expr = f"'{file_paths[0]}'"
            else:
                formatted_list = ", ".join(f"'{p}'" for p in file_paths)
                files_expr = f"[{formatted_list}]"
            sample_file = path_or_files[0] if path_or_files else ""
            existing_files = [p for p in path_or_files if os.path.isfile(p)]
        else:
            escaped_path = escape_duckdb_file_expr(str(path_or_files))
            files_expr = f"'{escaped_path}'"
            sample_file = str(path_or_files)
            existing_files = [sample_file] if os.path.isfile(sample_file) else []

        # Detect encoding across all sampled files; warn if UTF-8 and cp1252 (or UTF-8 BOM + cp1252) mix
        encoding = self.forced_encoding or "utf-8"
        utf8_non_ascii_seen = False
        utf8_bom_seen = False
        cp1252_seen = False
        per_file_enc: dict[str, str] = {}
        for fpath in existing_files:
            detected_enc, has_non_ascii = self._detect_encoding_details(fpath)
            per_file_enc[fpath] = self.forced_encoding or detected_enc
            if detected_enc == "utf-8":
                with contextlib.suppress(OSError), open(fpath, "rb") as fb:
                    if fb.read(3) == b"\xef\xbb\xbf":
                        utf8_bom_seen = True
                if has_non_ascii:
                    utf8_non_ascii_seen = True
            else:
                if detected_enc == "cp1252":
                    cp1252_seen = True
                if not self.forced_encoding:
                    encoding = detected_enc
        if self.forced_encoding == "cp1252":
            cp1252_seen = True

        self.csv_warnings = []
        if cp1252_seen and (utf8_non_ascii_seen or utf8_bom_seen):
            if utf8_bom_seen:
                self.csv_warnings.append(
                    "Rilevati file CSV con encoding misti (UTF-8 con BOM e Windows-1252): "
                    "il BOM UTF-8 in lettura Windows-1252 può alterare l'intestazione o i caratteri accentati."
                )
            else:
                self.csv_warnings.append(
                    "Rilevati file CSV con encoding misti (UTF-8 e Windows-1252): "
                    "alcuni caratteri accentati potrebbero risultare alterati nei file secondari."
                )

        per_file_delim: dict[str, str] = {}
        if delim is None:
            if len(existing_files) > 1:
                per_file_delim = {fp: self.sniff_delimiter(fp) for fp in existing_files}
                sniffed_delims = set(per_file_delim.values())
                if len(sniffed_delims) == 1:
                    delim = next(iter(sniffed_delims))
                else:
                    delim = None
                    if len(sniffed_delims) > 1:
                        self.csv_warnings.append(
                            "Rilevati file CSV con delimitatori diversi nella stessa cartella "
                            f"({', '.join(sorted(repr(d) for d in sniffed_delims))}): "
                            "verificare allineamento delle colonne."
                        )
            elif sample_file and os.path.isfile(sample_file):
                delim = self.sniff_delimiter(sample_file)
            else:
                delim = ","

        uses_bs_escape = False
        any_eu_decimal = False
        any_dot_decimal = False
        any_ragged_rows = False
        varchar_types: dict[str, str] = {}
        hint_files = existing_files[:100] or ([sample_file] if sample_file and os.path.isfile(sample_file) else [])
        for h_file in hint_files:
            h_delim = delim if delim is not None else (per_file_delim.get(h_file) or self.sniff_delimiter(h_file))
            h_enc = per_file_enc.get(h_file, encoding)
            bs_esc, f_eu, f_dot, f_rag, h_types = self._detect_csv_format_hints(h_file, h_delim, h_enc)
            uses_bs_escape = uses_bs_escape or bs_esc
            any_eu_decimal = any_eu_decimal or f_eu
            any_dot_decimal = any_dot_decimal or f_dot
            any_ragged_rows = any_ragged_rows or f_rag
            varchar_types.update(h_types)
        if any_ragged_rows:
            self.csv_warnings.append(
                "Alcune righe nel CSV hanno un numero di colonne diverso dall'intestazione: "
                "possibili campi troncati o spostati per virgolette/virgole non quotate."
            )
        use_eu_comma = delim in (";", "\t", "|") and any_eu_decimal and not any_dot_decimal
        for forced_col in sorted(self.forced_varchar_columns):
            varchar_types[forced_col] = "VARCHAR"

        use_parallel = self.parallel if parallel is None else parallel
        if use_parallel is False:
            parallel_clause = ", parallel=false"
        elif use_parallel is True:
            parallel_clause = ", parallel=true"
        else:
            parallel_clause = ""

        options: list[str] = []
        if delim is not None:
            options.append(f"delim='{escape_sql_literal(delim)}'")
        options.append("header=true")
        options.append("quote='\"'")
        options.append("escape='\\'" if uses_bs_escape else "escape='\"'")
        if encoding != "utf-8":
            options.append(f"encoding='{encoding}'")
        if all_varchar:
            options.extend([
                "strict_mode=false",
                f"null_padding=true{parallel_clause}",
                "all_varchar=true",
                "auto_detect=true",
                "union_by_name=true",
            ])
            return f"read_csv({files_expr}, {', '.join(options)})"

        zp_cols, long_int_cols, eu_cols, late_float_cols = self._scan_csv_column_traits(
            path_or_files, delim, options
        )
        self.zero_padded_columns = set(zp_cols)
        self.long_int_columns = set(long_int_cols)
        self.eu_numeric_columns = set(eu_cols)
        self.late_float_columns = set(late_float_cols)

        # Re-read use_parallel in case _scan_csv_column_traits triggered parallel=False fallback
        effective_parallel = self.parallel if parallel is None else parallel
        if effective_parallel is False:
            parallel_clause = ", parallel=false"
        elif effective_parallel is True:
            parallel_clause = ", parallel=true"
        else:
            parallel_clause = ""

        for lf_col in self.late_float_columns:
            varchar_types.setdefault(lf_col, "DOUBLE")
        for col in self.zero_padded_columns | self.long_int_columns | self.eu_numeric_columns:
            varchar_types[col] = "VARCHAR"
        for forced_col in self.forced_varchar_columns:
            varchar_types[forced_col] = "VARCHAR"

        if use_eu_comma:
            options.append("decimal_separator=','")
        src_sig = compute_files_cache_key("hdr", path_or_files)
        varchar_types = self._resolve_type_overrides(files_expr, src_sig, options, varchar_types)
        if varchar_types:
            types_items = ", ".join(
                f"'{escape_sql_literal(k)}': '{escape_sql_literal(v)}'" for k, v in varchar_types.items()
            )
            options.append(f"types={{{types_items}}}")
        options.extend([
            "strict_mode=false",
            f"null_padding=true{parallel_clause}",
            # NOTE: never ignore_errors=true -> DuckDB silently drops rows whose values do not
            # match the sniffed type. Conversion errors are handled by widening the column.
            "sample_size=100000",
            "auto_detect=true",
            "union_by_name=true",
        ])

        built_sql = f"read_csv({files_expr}, {', '.join(options)})"
        self._last_sql_source = built_sql
        self._last_sql_src_sig = src_sig
        self._last_sql_state_key = (
            src_sig,
            delim,
            self.parallel if parallel is None else parallel,
            self.forced_encoding,
            tuple(sorted(self.forced_varchar_columns)),
        )
        return built_sql

    def _scan_csv_column_traits(
        self,
        path_or_files: Any,
        delim: str | None,
        dialect: list[str],
    ) -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
        """Verify critical column traits across *all* rows in a single DuckDB all_varchar pass.

        Detects:
        - zero_padded: leading-zero codes ('01234567890', '00100', '01.11') -> forced VARCHAR
        - long_int: >=19-digit integer IDs (> INT64_MAX) -> forced VARCHAR so DuckDB never coerces to DOUBLE
        - eu_numeric: Italian comma decimals / multi-dot thousands ('1.234,56', '1.000.000') -> VARCHAR + locale='eu'
        - late_float: numeric columns containing dot/scientific decimals past 100k sniff sample -> forced DOUBLE
          (or VARCHAR when mixed with non-numeric markers) so late floats are never rounded to BIGINT.
        """
        key = (compute_files_cache_key("zp", path_or_files), tuple(dialect), delim)
        cached = self._traits_cache.get(key)
        if cached is not None:
            return cached

        def _scan(parallel: bool | None) -> tuple[frozenset[str], frozenset[str], frozenset[str], frozenset[str]]:
            source = self.build_sql_source(path_or_files, delim=delim, parallel=parallel, all_varchar=True)
            with self._open_helper_conn() as scan_conn:
                names = [str(r[0]) for r in scan_conn.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()]
                if not names:
                    return frozenset(), frozenset(), frozenset(), frozenset()
                exprs: list[str] = []
                for n in names:
                    q = '"' + n.replace('"', '""') + '"'
                    c = f"CAST({q} AS VARCHAR)"
                    exprs.extend([
                        f"bool_or(regexp_matches({c}, '{ZERO_PADDED_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{_LONG_INT_ID_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{LONG_INT_ID_16_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{EU_COMMA_DECIMAL_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{EU_MULTI_DOT_THOUSANDS_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{US_THOUSANDS_SQL_REGEX}'))",
                        f"bool_and({q} IS NULL OR TRIM({c}) = '' OR regexp_matches({c}, '{_ALL_PLAIN_NUM_SQL_REGEX}'))",
                        f"bool_or(regexp_matches({c}, '{_PLAIN_NUM_WITH_DOT_SQL_REGEX}'))",
                        f"(COUNT(*) FILTER (WHERE regexp_matches({c}, '{_ALL_PLAIN_NUM_SQL_REGEX}')) >= "
                        f"0.9 * GREATEST(1, COUNT(*) FILTER (WHERE {q} IS NOT NULL AND TRIM({c}) != '')))",
                        f"bool_or(regexp_matches({c}, '^\\s*-'))",
                    ])
                row = scan_conn.execute(f"SELECT {', '.join(exprs)} FROM {source}").fetchone()
                if row is None:
                    return frozenset(), frozenset(), frozenset(), frozenset()
                zp: set[str] = set()
                long_ints: set[str] = set()
                eu_nums: set[str] = set()
                late_floats: set[str] = set()
                for idx, n in enumerate(names):
                    base = idx * 10
                    (
                        is_zp,
                        is_long_19,
                        is_long_16,
                        has_eu_comma,
                        has_multi_dot,
                        has_us_thous,
                        all_plain_num,
                        has_dot_num,
                        mostly_plain_num,
                        has_negative,
                    ) = row[base : base + 10]
                    if is_zp:
                        zp.add(n)
                    if is_long_19:
                        long_ints.add(n)
                    # Code-like columns stay text, except ambiguous names (cf/car) holding decimals or negatives
                    is_ambig_numeric = is_ambiguous_code_column(n) and (
                        bool(has_dot_num) or bool(has_eu_comma) or bool(has_multi_dot) or bool(has_us_thous) or bool(has_negative)
                    )
                    if (is_code_like_column(n) and not is_ambig_numeric) or is_zp or is_long_19:
                        continue
                    is_eu_col = (bool(has_eu_comma) or bool(has_multi_dot)) and not bool(has_us_thous)
                    if is_eu_col:
                        eu_nums.add(n)
                    elif has_dot_num:
                        if all_plain_num or mostly_plain_num:
                            # Force DOUBLE so late dot/scientific floats are never rounded to BIGINT;
                            # if rare non-numeric markers ('N/D') exist, DuckDBEngine widens to VARCHAR visibly.
                            late_floats.add(n)
                        elif not is_zp:
                            zp.add(n)
                    elif is_long_16 and not (all_plain_num or mostly_plain_num):
                        # Mixed VARCHAR column with 16-18 digit IDs and 'N/D' must never be parsed as DOUBLE
                        zp.add(n)
                return frozenset(zp), frozenset(long_ints), frozenset(eu_nums), frozenset(late_floats)

        try:
            result = _scan(self.parallel)
        except duckdb.Error as e:
            msg = str(e).lower()
            if "no files found" in msg:
                return frozenset(), frozenset(), frozenset(), frozenset()
            if self.parallel is False or "parallel" not in msg:
                raise
            self.parallel = False
            result = _scan(False)
        self._traits_cache[key] = result
        return result

    @staticmethod
    def _normalize_header(name: str) -> str:
        return str(name).strip().lstrip("\ufeff").strip()

    def _resolve_type_overrides(
        self,
        files_expr: str,
        src_sig: str,
        base_options: list[str],
        overrides: dict[str, str],
    ) -> dict[str, str]:
        """Map type overrides onto the exact column names DuckDB derives from the header.

        A `types={...}` entry naming a column DuckDB does not know makes the whole read fail
        (COLUMN_TYPES binder error), so unmatched hint names are dropped.
        """
        if not overrides:
            return overrides
        cache_key = (src_sig, files_expr, tuple(base_options))
        names = self._header_names_cache.get(cache_key)
        if names is None:
            probe_opts = ", ".join(
                [*base_options, "strict_mode=false", "null_padding=true", "parallel=false", "union_by_name=true"]
            )
            try:
                with self._open_helper_conn() as probe:
                    names = [
                        str(r[0])
                        for r in probe.execute(f"DESCRIBE SELECT * FROM read_csv({files_expr}, {probe_opts})").fetchall()
                    ]
            except Exception as e:
                logger.debug("Impossibile leggere l'header CSV per validare i tipi forzati: %s", e)
                protected = (
                    self.forced_varchar_columns
                    | self.zero_padded_columns
                    | self.long_int_columns
                    | self.eu_numeric_columns
                )
                return {k: v for k, v in overrides.items() if k in protected}
            self._header_names_cache[cache_key] = names
        by_norm: dict[str, str] = {}
        for n in names:
            by_norm.setdefault(self._normalize_header(n), n)
        resolved: dict[str, str] = {}
        for col, typ in overrides.items():
            if col in names:
                resolved[col] = typ
            elif self._normalize_header(col) in by_norm:
                resolved[by_norm[self._normalize_header(col)]] = typ
        return resolved

    def inspect_schema(self, path_or_files: Any, duckdb_conn: duckdb.DuckDBPyConnection) -> DatasetSchema:
        """Inspect schema, column types, and sample data using DuckDB connection."""
        self.csv_warnings = []
        if isinstance(path_or_files, list):
            if not path_or_files:
                raise ValueError("Nessun file fornito per l'ispezione dello schema.")
            sample_file = path_or_files[0]
            file_count = len(path_or_files)
            total_size = sum(os.path.getsize(f) for f in path_or_files if os.path.exists(f))
            source_path = safe_commonpath(path_or_files, sample_file)
        else:
            sample_file = str(path_or_files)
            if os.path.exists(sample_file):
                file_count = 1
                total_size = os.path.getsize(sample_file)
            else:
                matched = [f for f in glob.glob(sample_file, recursive=True) if os.path.isfile(f)]
                file_count = max(1, len(matched))
                total_size = sum(os.path.getsize(f) for f in matched)
            source_path = sample_file

        cache_path = self.get_cache_path(path_or_files)
        has_cache = self.has_valid_cache(cache_path, expected_files=file_count)

        row_count_est = None
        loaded_from_cache = False
        manifest: dict[str, Any] = {}
        if has_cache:
            safe_cache = escape_duckdb_file_expr(str(cache_path.resolve()))
            sql_source = f"read_parquet('{safe_cache}/**/*.parquet', union_by_name=true)"
            try:
                describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
                sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()
                count_rows = duckdb_conn.execute(f"SELECT COUNT(*) FROM {sql_source}").fetchall()
                if count_rows:
                    row_count_est = count_rows[0][0]
                manifest = self.read_cache_manifest(cache_path)
                loaded_from_cache = True
            except Exception as e:
                logger.warning("Cache Parquet CSV non valida (%s); rimozione e fallback a CSV grezzo.", e)
                shutil.rmtree(cache_path, ignore_errors=True)

        if not loaded_from_cache:
            is_multi_list = isinstance(path_or_files, list) and len(path_or_files) > 1
            delim = None if is_multi_list else (self.sniff_delimiter(sample_file) if os.path.isfile(sample_file) else None)
            sql_source = self.build_sql_source(path_or_files, delim=delim)

            # Inspect table structure and sample rows with automatic fallback if parallel scanner fails
            try:
                describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
                sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()
            except Exception as e:
                err_msg = str(e).lower()
                if (
                    "parallel scanner does not support null_padding" in err_msg
                    or "disable the parallel csv reader with parallel=false" in err_msg
                ):
                    self.parallel = False
                    sql_source = self.build_sql_source(path_or_files, delim=delim, parallel=False)
                    describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
                    sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()
                else:
                    raise

        if any(str(r[0]).startswith("column") and str(r[0])[6:].isdigit() for r in describe_rows):
            msg = (
                "Rilevate colonne sintetiche (`columnN`) causate da righe con più campi dell'intestazione: "
                "possibile spostamento di colonne nel CSV."
            )
            if msg not in self.csv_warnings:
                self.csv_warnings.append(msg)

        cache_zp = set(manifest["zero_padded_columns"]) if "zero_padded_columns" in manifest else None
        cache_long = set(manifest["long_int_columns"]) if "long_int_columns" in manifest else None
        cache_eu = set(manifest["eu_numeric_columns"]) if "eu_numeric_columns" in manifest else None
        cache_col_meta = manifest.get("column_metadata") if isinstance(manifest.get("column_metadata"), dict) else None

        columns = build_column_metas(
            duckdb_conn,
            describe_rows,
            sample_table,
            sql_source,
            # Raw CSV: zero-padded, long-int & eu-numeric columns were already checked across all rows
            zero_padded=cache_zp if loaded_from_cache else self.zero_padded_columns,
            long_ints=cache_long if loaded_from_cache else self.long_int_columns,
            eu_numeric=cache_eu if loaded_from_cache else self.eu_numeric_columns,
            column_overrides=cache_col_meta if loaded_from_cache else None,
        )

        return DatasetSchema(
            source_path=source_path,
            source_format="csv",
            columns=columns,
            row_count_estimate=row_count_est,
            total_size_bytes=total_size,
            file_count=file_count,
            table_identifier="csv_source",
        )
