"""
Parquet Adapter for streaming columnar querying with DuckDB.
Supports single files, lists of files, and partitioned directories.
"""

from __future__ import annotations

import glob
import os
from typing import Any

import duckdb

from src.adapters.type_utils import (
    classify_duckdb_type,
    escape_duckdb_file_expr,
    extract_sample_values,
    safe_commonpath,
)
from src.core.interfaces import IDatasetAdapter
from src.core.models import ColumnMeta, DatasetSchema, DataType


class ParquetAdapter(IDatasetAdapter):
    """Adapter for Parquet datasets."""

    def can_handle(self, path: str) -> bool:
        lower = path.lower()
        return lower.endswith((".parquet", ".pq"))

    def get_source_description(self, path: str) -> dict[str, Any]:
        return {"format": "parquet"}

    def build_sql_source(self, path_or_files: Any) -> str:
        if isinstance(path_or_files, list):
            file_paths = [escape_duckdb_file_expr(p) for p in path_or_files]
            if len(file_paths) == 1:
                files_expr = f"'{file_paths[0]}'"
            else:
                formatted_list = ", ".join(f"'{p}'" for p in file_paths)
                files_expr = f"[{formatted_list}]"
        else:
            escaped_path = escape_duckdb_file_expr(str(path_or_files))
            files_expr = f"'{escaped_path}'"

        return f"read_parquet({files_expr}, union_by_name=true)"

    def inspect_schema(self, path_or_files: Any, duckdb_conn: duckdb.DuckDBPyConnection) -> DatasetSchema:
        if isinstance(path_or_files, list):
            if not path_or_files:
                raise ValueError("Nessun file fornito per l'ispezione dello schema.")
            sample_file = path_or_files[0]
            file_count = len(path_or_files)
            total_size = 0
            for f in path_or_files:
                if os.path.exists(f):
                    total_size += os.path.getsize(f)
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

        sql_source = self.build_sql_source(path_or_files)

        describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
        sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()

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
            source_format="parquet",
            columns=columns,
            total_size_bytes=total_size,
            file_count=file_count,
            table_identifier="parquet_source",
        )

    def _classify_type(self, native_type: str, sample_chunk: Any | None) -> DataType:
        return classify_duckdb_type(native_type, sample_chunk)
