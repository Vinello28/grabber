"""
CSV Adapter for streaming out-of-core data access using DuckDB.
Handles delimiters, encodings, multi-file globs, quotes, messy characters, and schema sniffing.
"""

from __future__ import annotations

import codecs
import contextlib
import csv
import glob
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

import duckdb

from src.adapters.type_utils import (
    classify_duckdb_type,
    compute_files_cache_key,
    escape_duckdb_file_expr,
    escape_sql_literal,
    extract_sample_values,
    safe_commonpath,
)
from src.core.interfaces import IDatasetAdapter
from src.core.models import ColumnMeta, DatasetSchema, DataType
from src.core.paths import get_parquet_cache_dir

logger = logging.getLogger(__name__)

_LEADING_ZERO_ID_RE = re.compile(r"^0\d+$")
_EU_DECIMAL_RE = re.compile(r"^-?\d+,\d{1,6}$")
_DOT_DECIMAL_RE = re.compile(r"^-?\d+\.\d+$")


class CsvAdapter(IDatasetAdapter):
    """Adapter for CSV datasets."""

    def __init__(
        self,
        delimiter: str | None = None,
        parallel: bool | None = None,
        cache_dir: Path | None = None,
    ):
        self.delimiter = delimiter
        self.parallel = parallel
        self._cache_dir = cache_dir or get_parquet_cache_dir()

    def get_cache_path(self, path_or_files: Any) -> Path:
        """Derive cache directory for a CSV dataset based on paths, file sizes, and mtimes."""
        key = compute_files_cache_key("csv", path_or_files, extra=self.delimiter or "")
        return self._cache_dir / key

    def can_handle(self, path: str) -> bool:
        lower = path.lower()
        return lower.endswith((".csv", ".tsv", ".txt"))

    def _detect_encoding(self, sample_file: str) -> str:
        """Detect UTF-8, UTF-16, or Windows-1252/Latin-1 encoding from file header bytes."""
        try:
            with open(sample_file, "rb") as f:
                raw = f.read(65536)
        except OSError:
            return "utf-8"

        if not raw:
            return "utf-8"
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return "utf-16"
        if raw.startswith(b"\xef\xbb\xbf"):
            return "utf-8"

        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        try:
            decoder.decode(raw, final=False)
            return "utf-8"
        except UnicodeDecodeError:
            return "cp1252"

    def _detect_csv_format_hints(
        self,
        sample_file: str,
        delim: str,
        encoding: str,
    ) -> tuple[bool, bool, dict[str, str]]:
        """Inspect sample rows for backslash-escaped quotes, European comma decimals, and leading-zero IDs."""
        uses_backslash_escape = False
        has_eu_decimal = False
        has_dot_decimal = False
        varchar_types: dict[str, str] = {}

        try:
            with open(sample_file, encoding=encoding, errors="replace", newline="") as f:
                raw_chunk = f.read(32768)
                if '\\"' in raw_chunk and '""' not in raw_chunk:
                    uses_backslash_escape = True
                f.seek(0)
                reader = csv.reader(f, delimiter=delim)
                header = next(reader, None)
                if not header:
                    return uses_backslash_escape, False, varchar_types

                num_cols = len(header)
                col_values: list[list[str]] = [[] for _ in range(num_cols)]
                for idx, row in enumerate(reader):
                    if idx >= 200:
                        break
                    for ci in range(min(num_cols, len(row))):
                        val = row[ci].strip()
                        if val:
                            col_values[ci].append(val)

                for ci, col_name in enumerate(header):
                    vals = col_values[ci]
                    if not vals or not col_name:
                        continue
                    # Preserve leading-zero digit strings (e.g. CAP '00100', P.IVA '01234567890')
                    if all(v.isdigit() for v in vals) and any(_LEADING_ZERO_ID_RE.match(v) for v in vals):
                        varchar_types[col_name] = "VARCHAR"
                    if any(_DOT_DECIMAL_RE.match(v) for v in vals):
                        has_dot_decimal = True
                    elif any(_EU_DECIMAL_RE.match(v) for v in vals):
                        has_eu_decimal = True
        except Exception:
            pass

        use_eu_comma = delim == ";" and has_eu_decimal and not has_dot_decimal
        return uses_backslash_escape, use_eu_comma, varchar_types

    def sniff_delimiter(self, sample_file: str) -> str:
        """Sniff delimiter from first few lines of a sample CSV file (quote-aware)."""
        if self.delimiter:
            return self.delimiter

        delimiters = [",", ";", "\t", "|"]
        encoding = self._detect_encoding(sample_file)

        try:
            with open(sample_file, encoding=encoding, errors="replace", newline="") as f:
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
    ) -> str:
        """Build the DuckDB read_csv SQL expression."""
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

        # Detect encoding across sampled files (pick non-utf-8 if any sampled file requires cp1252/utf-16)
        encoding = "utf-8"
        for fpath in existing_files[:3]:
            detected_enc = self._detect_encoding(fpath)
            if detected_enc != "utf-8":
                encoding = detected_enc
                break

        if delim is None:
            if len(existing_files) > 1:
                sniffed_delims = {self.sniff_delimiter(fp) for fp in existing_files[:3]}
                delim = next(iter(sniffed_delims)) if len(sniffed_delims) == 1 else None
            elif sample_file and os.path.isfile(sample_file):
                delim = self.sniff_delimiter(sample_file)
            else:
                delim = ","

        uses_bs_escape = False
        use_eu_comma = False
        varchar_types: dict[str, str] = {}
        if sample_file and os.path.isfile(sample_file) and delim is not None:
            uses_bs_escape, use_eu_comma, varchar_types = self._detect_csv_format_hints(
                sample_file, delim, encoding
            )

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
        if use_eu_comma:
            options.append("decimal_separator=','")
        if varchar_types:
            types_items = ", ".join(
                f"'{escape_sql_literal(k)}': 'VARCHAR'" for k in varchar_types
            )
            options.append(f"types={{{types_items}}}")
        options.extend([
            "strict_mode=false",
            f"null_padding=true{parallel_clause}",
            "ignore_errors=true",
            "sample_size=100000",
            "auto_detect=true",
            "union_by_name=true",
        ])

        return f"read_csv({files_expr}, {', '.join(options)})"

    def inspect_schema(self, path_or_files: Any, duckdb_conn: duckdb.DuckDBPyConnection) -> DatasetSchema:
        """Inspect schema, column types, and sample data using DuckDB connection."""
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
        has_cache = cache_path.exists() and any(cache_path.glob("**/*.parquet"))

        row_count_est = None
        loaded_from_cache = False
        if has_cache:
            safe_cache = escape_duckdb_file_expr(str(cache_path.resolve()))
            sql_source = f"read_parquet('{safe_cache}/**/*.parquet', union_by_name=true)"
            try:
                describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
                sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()
                count_rows = duckdb_conn.execute(f"SELECT COUNT(*) FROM {sql_source}").fetchall()
                if count_rows:
                    row_count_est = count_rows[0][0]
                loaded_from_cache = True
            except Exception as e:
                logger.warning("Cache Parquet CSV non valida (%s); rimozione e fallback a CSV grezzo.", e)
                shutil.rmtree(cache_path, ignore_errors=True)

        if not loaded_from_cache:
            delim = self.sniff_delimiter(sample_file) if os.path.isfile(sample_file) else None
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

        columns: list[ColumnMeta] = []
        for row in describe_rows:
            col_name = str(row[0])
            native_type = str(row[1]).upper()

            sample_chunk = sample_table.column(col_name) if col_name in sample_table.column_names else None
            data_type = self._classify_type(native_type, sample_chunk)
            sample_vals = extract_sample_values(sample_chunk, max_items=5)

            col_meta = ColumnMeta(
                name=col_name,
                data_type=data_type,
                native_type=native_type,
                sample_values=sample_vals,
            )
            columns.append(col_meta)

        return DatasetSchema(
            source_path=source_path,
            source_format="csv",
            columns=columns,
            row_count_estimate=row_count_est,
            total_size_bytes=total_size,
            file_count=file_count,
            table_identifier="csv_source",
        )

    def _classify_type(self, native_type: str, sample_chunk: Any | None) -> DataType:
        return classify_duckdb_type(native_type, sample_chunk)
