"""
Shared type classification, sampling, SQL escaping, and cache fingerprinting utilities
for dataset adapters and DuckDB engine.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
from typing import Any

import pyarrow as pa

from src.core.models import DataType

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


def classify_duckdb_type(native_type: str, sample_chunk: Any | None = None) -> DataType:
    """Classify a DuckDB column type into domain DataType, guarding composite and binary types."""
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
            if non_null_count >= 10:
                unique_count = len(non_null.unique())
                if 1 < unique_count <= 30 and (unique_count / non_null_count) < 0.2:
                    return DataType.CATEGORICAL
        except Exception:
            return DataType.TEXT

    return DataType.TEXT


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
        resolved = Path(p).resolve()
        try:
            st = resolved.stat()
            if resolved.is_dir():
                records.append(f"{resolved}|dir|{st.st_mtime_ns}")
            else:
                records.append(f"{resolved}|{st.st_size}|{st.st_mtime_ns}")
        except OSError:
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
