"""
DuckDB Analytical Query Engine.
Handles out-of-core streaming SQL, memory boundaries, disk spillover,
and dynamic view registration.
"""

from __future__ import annotations

import atexit
import contextlib
import gc
import json
import logging
import os
import shutil
import sys
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar

import pyarrow as pa

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

import duckdb

from src.adapters.csv_adapter import CsvAdapter
from src.adapters.detector import DatasetDetector
from src.adapters.parquet_adapter import ParquetAdapter
from src.adapters.type_utils import (
    CSV_READER_VERSION,
    compute_files_cache_key,
    escape_duckdb_file_expr,
    extract_csv_conversion_error_column,
    find_eu_numeric_columns,
)
from src.adapters.xml_adapter import XmlAdapter
from src.core.interfaces import IQueryEngine
from src.core.models import (
    DatasetSchema,
    DataType,
    QueryResult,
    QuerySpec,
)
from src.core.paths import get_spill_dir
from src.engine.query_builder import QueryBuilder
from src.engine.resource_monitor import ResourceMonitor

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_ROW_IDX_COL = "__grabber_row_idx_9f3a"
_MAX_MATERIALIZE_ROWS = 250_000


def _cleanup_spill_dir_at_exit(spill_dir: Path, engine_ref: weakref.ref[DuckDBEngine]) -> None:
    eng = engine_ref()
    if eng is not None and getattr(eng, "conn", None) is not None:
        with contextlib.suppress(Exception):
            eng.close()
            return
    with contextlib.suppress(Exception):
        if spill_dir.exists():
            shutil.rmtree(spill_dir, ignore_errors=True)


class DuckDBEngine(IQueryEngine):
    """Execution engine for big data analytics using DuckDB."""

    def __init__(
        self,
        memory_limit: str | None = None,
        threads: int | None = None,
        temp_dir: str | None = None,
    ):
        self._lock = threading.RLock()
        self.temp_dir = Path(temp_dir).resolve() if temp_dir else get_spill_dir()
        self.instance_spill_dir = self.temp_dir / f"session_{os.getpid()}_{id(self)}"
        self.instance_spill_dir.mkdir(parents=True, exist_ok=True)

        self.memory_limit = memory_limit or ResourceMonitor.calculate_safe_memory_limit()
        self.threads = threads or (os.cpu_count() or 4)

        self.conn = duckdb.connect(database=":memory:")
        self._configure_connection()
        atexit.register(_cleanup_spill_dir_at_exit, self.instance_spill_dir, weakref.ref(self))

        self.current_schema: DatasetSchema | None = None
        self.current_view_name = "current_dataset"
        self.current_dataset_path: str | None = None
        self._current_files: list[str] = []
        self._current_files_sig: str | None = None
        self.current_sql_source: str | None = None
        self._using_parquet_cache: bool = False
        self._in_fallback: bool = False
        # Raw-CSV columns widened to VARCHAR because they contained values incompatible with the sniffed type
        self.widened_columns: list[str] = []
        self.dataset_warnings: list[str] = []

        # Caches for query execution and metadata
        self._count_cache: dict[str, int] = {}
        self._distinct_cache: dict[tuple[str, str, int], list[Any]] = {}

        # Materialized temporary query table for instant sub-millisecond pagination
        self._active_query_cache_table = "_active_query_cache"
        self._active_query_is_materialized: bool = False
        self._active_query_fingerprint: str | None = None
        self._active_query_total_count: int | None = None

        # Adapters
        self.csv_adapter = CsvAdapter(
            memory_limit=self.memory_limit,
            threads=self.threads,
            temp_dir=self.instance_spill_dir,
        )
        self.parquet_adapter = ParquetAdapter()
        self.xml_adapter = XmlAdapter()

    def _require_conn(self) -> duckdb.DuckDBPyConnection:
        if self.conn is None:
            raise RuntimeError("Connessione DuckDB chiusa.")
        return self.conn

    def _build_parquet_cache_sql(self, cache_dir: Path) -> str:
        safe_cache = escape_duckdb_file_expr(str(cache_dir.resolve()))
        return f"read_parquet('{safe_cache}/**/*.parquet', union_by_name=true)"

    def _is_parallel_csv_conflict_error(self, e: Exception) -> bool:
        msg = str(e).lower()
        return (
            "parallel scanner does not support null_padding" in msg
            or "disable the parallel csv reader with parallel=false" in msg
        )

    def _is_missing_parquet_cache_error(self, e: Exception) -> bool:
        msg = str(e).lower()
        return ("no files found that match the pattern" in msg and "parquet" in msg) or (
            "io error" in msg and ".parquet" in msg
        )

    def _fallback_csv_to_sequential_if_needed(self, e: Exception) -> bool:
        if not self._is_parallel_csv_conflict_error(e):
            return False
        if not self.current_schema or self.current_schema.source_format != "csv":
            return False
        if getattr(self.csv_adapter, "parallel", None) is False:
            return False
        logger.warning(
            "Conflitto scanner CSV parallelo rilevato con null_padding e newline quotate: "
            "fallback automatico a parallel=false per %s",
            self.current_dataset_path,
        )
        self.csv_adapter.parallel = False
        files = getattr(self, "_current_files", None) or self.current_dataset_path
        self.current_sql_source = self.csv_adapter.build_sql_source(files, parallel=False)
        conn = self._require_conn()
        conn.execute(
            f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {self.current_sql_source}"
        )
        return True

    def _widen_csv_column_if_needed(self, e: Exception) -> bool:
        """Widen a raw-CSV column to VARCHAR when DuckDB cannot convert one of its values.

        Replaces DuckDB's `ignore_errors=true`, which silently dropped every row containing a value
        incompatible with the sniffed type (e.g. 'N/D' in an amount column): the row is kept and the
        column becomes text, so numeric filters/aggregations fall back to TRY_CAST.
        Returns True if the view was rebuilt and the caller should retry.
        """
        if self._using_parquet_cache or not self.current_schema or self.current_schema.source_format != "csv":
            return False
        err_lower = str(e).lower()
        if "invalid unicode" in err_lower and self.csv_adapter.forced_encoding is None:
            logger.warning("Byte non UTF-8 rilevati tardivamente nel CSV: fallback automatico a encoding='cp1252'.")
            self.csv_adapter.forced_encoding = "cp1252"
            files = self._current_files or self.current_dataset_path
            self.current_sql_source = self.csv_adapter.build_sql_source(files)
            conn = self._require_conn()
            conn.execute(
                f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {self.current_sql_source}"
            )
            self.clear_query_cache()
            self._count_cache.clear()
            self._distinct_cache.clear()
            return True
        col = extract_csv_conversion_error_column(str(e))
        if not col or col in self.csv_adapter.forced_varchar_columns:
            return False
        logger.warning(
            "Valori non compatibili con il tipo rilevato nella colonna %r: colonna trattata come testo "
            "(nessuna riga scartata).",
            col,
        )
        self.csv_adapter.forced_varchar_columns.add(col)
        files = self._current_files or self.current_dataset_path
        self.current_sql_source = self.csv_adapter.build_sql_source(files)
        conn = self._require_conn()
        conn.execute(
            f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {self.current_sql_source}"
        )
        meta = self.current_schema.get_column(col)
        if meta is not None:
            meta.native_type = "VARCHAR"
            if meta.data_type == DataType.BOOLEAN:
                meta.data_type = DataType.TEXT
            elif meta.data_type == DataType.NUMERIC:
                with contextlib.suppress(Exception):
                    eu_cols = find_eu_numeric_columns(conn, self.current_view_name, [col])
                    meta.numeric_locale = "eu" if col in eu_cols else None
        self.widened_columns = sorted(self.csv_adapter.forced_varchar_columns)
        self.clear_query_cache()
        self._count_cache.clear()
        self._distinct_cache.clear()
        return True

    def _run_with_type_widening(self, fn: Callable[[], _T]) -> _T:
        """Run an engine operation, retrying after widening CSV columns with unconvertible values."""
        with self._lock:
            attempts = 0
            while True:
                max_attempts = (len(self.current_schema.columns) + 4) if self.current_schema else 10
                try:
                    return fn()
                except Exception as e:
                    attempts += 1
                    if attempts < max_attempts and self._widen_csv_column_if_needed(e):
                        continue
                    raise

    def _fallback_missing_parquet_cache_if_needed(self, e: Exception, sql: str = "") -> bool:
        if not self._using_parquet_cache or self._in_fallback:
            return False
        if sql.lstrip().upper().startswith("COPY "):
            return False
        if not self._is_missing_parquet_cache_error(e):
            return False
        if not self.current_dataset_path:
            return False
        logger.warning(
            "Cache Parquet non più accessibile su disco (%s): fallback automatico a sorgente originale %s",
            e,
            self.current_dataset_path,
        )
        self._in_fallback = True
        try:
            self.clear_query_cache()
            self.connect_dataset(self.current_dataset_path)
            if self.current_sql_source is None and self.current_schema and self.current_schema.source_format == "xml":
                raise RuntimeError(
                    "Il dataset XML non è ancora indicizzato in cache Parquet. "
                    "Fai clic su '⚡ Indicizza XML in Parquet' nella barra laterale per abilitare le interrogazioni."
                ) from e
            return True
        finally:
            self._in_fallback = False

    def _execute_sql(self, sql: str) -> duckdb.DuckDBPyConnection:
        """Execute SQL with transparent fallback to sequential CSV reader or original dataset source."""
        with self._lock:
            conn = self._require_conn()
            try:
                return conn.execute(sql)
            except Exception as e:
                if self._fallback_csv_to_sequential_if_needed(e):
                    return conn.execute(sql)
                if self._fallback_missing_parquet_cache_if_needed(e, sql=sql):
                    try:
                        return conn.execute(sql)
                    except Exception as e2:
                        if self._fallback_csv_to_sequential_if_needed(e2):
                            return conn.execute(sql)
                        raise
                raise

    def _sql_to_arrow(self, sql: str) -> pa.Table:
        """Execute SELECT SQL via DuckDB Relation API for zero-copy Arrow output without DB-API extra copy."""
        with self._lock:
            conn = self._require_conn()
            try:
                return conn.sql(sql).to_arrow_table()
            except Exception as e:
                if self._fallback_csv_to_sequential_if_needed(e):
                    return conn.sql(sql).to_arrow_table()
                if self._fallback_missing_parquet_cache_if_needed(e, sql=sql):
                    try:
                        return conn.sql(sql).to_arrow_table()
                    except Exception as e2:
                        if self._fallback_csv_to_sequential_if_needed(e2):
                            return conn.sql(sql).to_arrow_table()
                        raise
                raise

    def _configure_connection(self) -> None:
        """Apply performance and memory safety pragmas."""
        conn = self._require_conn()
        conn.execute(f"PRAGMA max_memory='{self.memory_limit}'")
        conn.execute(f"PRAGMA threads={int(self.threads)}")
        safe_temp_dir = str(self.instance_spill_dir).replace("'", "''")
        conn.execute(f"PRAGMA temp_directory='{safe_temp_dir}'")
        conn.execute("PRAGMA preserve_insertion_order=true")
        conn.execute("PRAGMA parquet_metadata_cache=true")
        conn.execute("PRAGMA enable_external_file_cache=true")
        conn.execute("PRAGMA allocator_background_threads=true")
        conn.execute("PRAGMA allocator_flush_threshold='128MB'")

    def _fetch_one(self, sql: str, params: list[Any] | None = None) -> tuple[Any, ...] | None:
        """Execute query and fully consume result via fetchall() so DuckDB 2.0 never holds an unfinished cursor."""
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall() if params is not None else self._execute_sql(sql).fetchall()
            return rows[0] if rows else None

    def has_active_view(self) -> bool:
        """Check if current_dataset table/view exists in DuckDB catalog and is actively queryable."""
        with self._lock:
            if self.conn is None:
                return False
            try:
                rows = self.conn.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
                    [self.current_view_name],
                ).fetchall()
                if not rows:
                    return False
                # Probe underlying files to ensure physical existence and consume result
                self.conn.execute(f"SELECT 1 FROM {self.current_view_name} LIMIT 0").fetchall()
                return True
            except Exception:
                return False

    def ensure_view_exists(self) -> None:
        """Ensure current_dataset view exists and is queryable, recreating or falling back if necessary."""
        with self._lock:
            self._require_conn()
            if self.current_sql_source is None:
                if self.current_schema and self.current_schema.source_format == "xml":
                    raise RuntimeError(
                        "Il dataset XML non è ancora indicizzato in cache Parquet. "
                        "Fai clic su '⚡ Indicizza XML in Parquet' nella barra laterale per abilitare le interrogazioni."
                    )
                if self.current_dataset_path:
                    self.connect_dataset(self.current_dataset_path)
                    if self.current_sql_source is None:
                        if self.current_schema and self.current_schema.source_format == "xml":
                            raise RuntimeError(
                                "Il dataset XML non è ancora indicizzato in cache Parquet. "
                                "Fai clic su '⚡ Indicizza XML in Parquet' nella barra laterale per abilitare le interrogazioni."
                            )
                        raise RuntimeError(
                            f"Impossibile creare una vista SQL per il dataset: {self.current_dataset_path}"
                        )
                    return
                raise RuntimeError(
                    "Nessun dataset attivo caricato nel motore. Seleziona e carica un dataset prima di eseguire query."
                )

            if self.has_active_view():
                if self._current_files and self._current_files_sig is not None and self.current_dataset_path:
                    try:
                        live_files = DatasetDetector.analyze_path(self.current_dataset_path, bypass_cache=True)["files"]
                    except Exception:
                        live_files = self._current_files
                    live_sig = compute_files_cache_key("src", live_files)
                    if live_sig != self._current_files_sig:
                        self.clear_query_cache()
                        self._count_cache.clear()
                        self._distinct_cache.clear()
                        self.connect_dataset(self.current_dataset_path)
                        if (
                            self.current_sql_source is None
                            and self.current_schema
                            and self.current_schema.source_format == "xml"
                        ):
                            raise RuntimeError(
                                "Il dataset XML non è ancora indicizzato in cache Parquet. "
                                "Fai clic su '⚡ Indicizza XML in Parquet' nella barra laterale per abilitare le interrogazioni."
                            )
                return

            # If view does not exist or physical files are missing, attempt reconnect to original source
            if self.current_dataset_path:
                self.connect_dataset(self.current_dataset_path)
                if self.current_sql_source is None and self.current_schema and self.current_schema.source_format == "xml":
                    raise RuntimeError(
                        "Il dataset XML non è ancora indicizzato in cache Parquet. "
                        "Fai clic su '⚡ Indicizza XML in Parquet' nella barra laterale per abilitare le interrogazioni."
                    )
                if self.has_active_view():
                    return

            if self.current_sql_source:
                self._require_conn().execute(
                    f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {self.current_sql_source}"
                )
                return

            raise RuntimeError(
                "Nessun dataset attivo caricato nel motore. Seleziona e carica un dataset prima di eseguire query."
            )

    def clear_query_cache(self) -> None:
        """Clear active query materialized table and fingerprint."""
        with self._lock:
            self._active_query_is_materialized = False
            self._active_query_fingerprint = None
            self._active_query_total_count = None
            if hasattr(self, "conn") and self.conn is not None:
                with contextlib.suppress(Exception):
                    self.conn.execute(f"DROP TABLE IF EXISTS {self._active_query_cache_table}")
            gc.collect()

    def _put_count_cache(self, cache_key: str, count: int) -> None:
        if len(self._count_cache) >= 100:
            for k in list(self._count_cache.keys())[:50]:
                self._count_cache.pop(k, None)
        self._count_cache[cache_key] = count

    def _estimate_csv_rows_fast(self, files: list[str], total_size_bytes: int) -> int | None:
        """Estimate total rows in a multi-GB CSV from average line length of the first 1,000 lines."""
        if not files or total_size_bytes <= 0:
            return None
        try:
            with open(files[0], "rb") as f:
                header = f.readline()
                if not header:
                    return None
                sample_bytes = 0
                sample_lines = 0
                for _ in range(1000):
                    line = f.readline()
                    if not line:
                        break
                    sample_bytes += len(line)
                    sample_lines += 1
            if sample_lines == 0 or sample_bytes == 0:
                return 0
            avg_line = sample_bytes / sample_lines
            payload_bytes = max(0, total_size_bytes - len(header) * len(files))
            return max(sample_lines, int(payload_bytes / avg_line))
        except OSError:
            return None

    def connect_dataset(self, path: str) -> DatasetSchema:
        """
        Analyze path, select adapter, inspect schema, and register
        a streaming view without loading full data into RAM.
        """
        with self._lock:
            conn = self._require_conn()
            analysis = DatasetDetector.analyze_path(path, bypass_cache=True)
            fmt = analysis["format"]
            files = analysis["files"]
            file_sig = compute_files_cache_key("src", files)
            prev_parallel = self.csv_adapter.parallel

            sql_source: str | None = None
            using_pq_cache = False
            restored_widened: list[str] = []

            prev_forced = set(self.csv_adapter.forced_varchar_columns)
            prev_enc = self.csv_adapter.forced_encoding
            if path != self.current_dataset_path or file_sig != self._current_files_sig:
                self.csv_adapter.forced_varchar_columns = set()
                self.csv_adapter.forced_encoding = None
            try:
                if fmt == "csv":
                    self.csv_adapter.parallel = None
                    # Retry inspect_schema if a late non-convertible value or late cp1252 byte appears in probe
                    for _attempt in range(64):
                        try:
                            new_schema = self.csv_adapter.inspect_schema(files, conn)
                            break
                        except Exception as e:
                            if "invalid unicode" in str(e).lower() and self.csv_adapter.forced_encoding is None:
                                self.csv_adapter.forced_encoding = "cp1252"
                                continue
                            col = extract_csv_conversion_error_column(str(e))
                            if col and col not in self.csv_adapter.forced_varchar_columns:
                                self.csv_adapter.forced_varchar_columns.add(col)
                                continue
                            raise
                    else:
                        new_schema = self.csv_adapter.inspect_schema(files, conn)

                    cache_path = self.csv_adapter.get_cache_path(files)
                    if self.csv_adapter.has_valid_cache(cache_path, expected_files=len(files)):
                        sql_source = self._build_parquet_cache_sql(cache_path)
                        using_pq_cache = True
                        mdata = self.csv_adapter.read_cache_manifest(cache_path)
                        restored_widened = list(mdata.get("widened_columns", []))
                        self.csv_adapter.forced_varchar_columns.update(restored_widened)
                        if mdata.get("forced_encoding"):
                            self.csv_adapter.forced_encoding = str(mdata["forced_encoding"])
                        if "zero_padded_columns" in mdata:
                            self.csv_adapter.zero_padded_columns = set(mdata["zero_padded_columns"])
                        if "long_int_columns" in mdata:
                            self.csv_adapter.long_int_columns = set(mdata["long_int_columns"])
                        if "eu_numeric_columns" in mdata:
                            self.csv_adapter.eu_numeric_columns = set(mdata["eu_numeric_columns"])
                    else:
                        hdr_sig = compute_files_cache_key("hdr", files)
                        if self.csv_adapter._last_sql_source and self.csv_adapter._last_sql_src_sig == hdr_sig:
                            sql_source = self.csv_adapter._last_sql_source
                        else:
                            delim = (
                                None
                                if len(files) > 1
                                else (self.csv_adapter.sniff_delimiter(files[0]) if os.path.isfile(files[0]) else None)
                            )
                            sql_source = self.csv_adapter.build_sql_source(files, delim=delim)
                elif fmt == "parquet":
                    new_schema = self.parquet_adapter.inspect_schema(files, conn)
                    sql_source = self.parquet_adapter.build_sql_source(files)
                elif fmt == "xml":
                    new_schema = self.xml_adapter.inspect_schema(files, conn)
                    cache_path = self.xml_adapter.get_cache_path(files)
                    if (
                        XmlAdapter.has_valid_cache(cache_path, expected_files=len(files))
                        and new_schema.table_identifier != "xml_source"
                    ):
                        sql_source = self._build_parquet_cache_sql(cache_path)
                        using_pq_cache = True
                    else:
                        sql_source = None
                else:
                    raise ValueError(f"Unsupported format '{fmt}' in path: {path}")
            except Exception:
                self.csv_adapter.parallel = prev_parallel
                self.csv_adapter.forced_varchar_columns = prev_forced
                self.csv_adapter.forced_encoding = prev_enc
                raise

            # Atomic commit of engine dataset state only after inspection succeeds
            self.current_dataset_path = path
            self._current_files = list(files)
            self._current_files_sig = file_sig
            self._using_parquet_cache = using_pq_cache
            self.current_schema = new_schema
            self.current_sql_source = sql_source
            if fmt == "csv":
                self.widened_columns = sorted(self.csv_adapter.forced_varchar_columns | set(restored_widened))
                self.dataset_warnings = list(dict.fromkeys([*analysis.get("warnings", []), *self.csv_adapter.csv_warnings]))
            else:
                self.widened_columns = []
                self.dataset_warnings = list(dict.fromkeys(analysis.get("warnings", [])))
            if fmt == "csv" and not using_pq_cache:
                for meta in new_schema.columns:
                    if meta.name in self.csv_adapter.forced_varchar_columns:
                        meta.native_type = "VARCHAR"

            self.clear_query_cache()
            self._count_cache.clear()
            self._distinct_cache.clear()
            with contextlib.suppress(Exception):
                conn.execute("CHECKPOINT")
            gc.collect()

            self.current_schema.source_path = path
            self.current_schema.file_count = len(files)
            self.current_schema.total_size_bytes = analysis["total_size_bytes"]
            if fmt == "xml" and not using_pq_cache and self.current_schema.row_count_estimate is None:
                self.current_schema.row_count_is_estimated = True

            if sql_source:
                conn.execute(f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {sql_source}")
                self.current_schema.table_identifier = self.current_view_name

                if self.current_schema.row_count_estimate is None:
                    # Fast estimation for large unindexed raw CSV (>100 MB) to avoid multi-second connect freeze
                    if fmt == "csv" and not using_pq_cache and analysis["total_size_bytes"] > 100 * 1024 * 1024:
                        self.current_schema.row_count_estimate = self._estimate_csv_rows_fast(
                            files, analysis["total_size_bytes"]
                        )
                        self.current_schema.row_count_is_estimated = self.current_schema.row_count_estimate is not None
                    else:
                        try:
                            count_res = self._fetch_one(f"SELECT COUNT(*) FROM {self.current_view_name}")
                            if count_res:
                                self.current_schema.row_count_estimate = count_res[0]
                                self.current_schema.row_count_is_estimated = False
                        except Exception:
                            pass
            else:
                conn.execute(f"DROP VIEW IF EXISTS {self.current_view_name}")

            return self.current_schema

    def index_xml_dataset(
        self,
        progress_callback: Callable[[float, int, int], None] | None = None,
        clean_cache: bool = False,
    ) -> None:
        """Convert current XML dataset to cached Parquet files and register view."""
        with self._lock:
            conn = self._require_conn()
            if not self.current_schema or self.current_schema.source_format != "xml":
                raise ValueError("Current dataset is not an XML dataset.")

            dataset_path = self.current_dataset_path or self.current_schema.source_path
            analysis = DatasetDetector.analyze_path(dataset_path, bypass_cache=True)
            files = analysis["files"]

            cache_dir = self.xml_adapter.get_cache_path(files)
            if clean_cache and cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)

            cache_dir = self.xml_adapter.convert_to_parquet_streaming(
                files,
                output_dir=cache_dir,
                progress_callback=progress_callback,
            )

            sql_source = self._build_parquet_cache_sql(cache_dir)
            self.current_sql_source = sql_source
            self._using_parquet_cache = True
            conn.execute(f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {sql_source}")
            self.clear_query_cache()
            self._count_cache.clear()
            self._distinct_cache.clear()

            try:
                refreshed = self.xml_adapter.inspect_schema(files, conn)
                refreshed.source_path = dataset_path
                refreshed.file_count = len(files)
                refreshed.total_size_bytes = analysis["total_size_bytes"]
                refreshed.table_identifier = self.current_view_name
                self.current_schema = refreshed
            except Exception as e:
                logger.warning("Errore durante l'aggiornamento dei metadati dello schema XML: %s", e)
                self.current_schema.table_identifier = self.current_view_name
                count_rows = conn.execute(f"SELECT COUNT(*) FROM {self.current_view_name}").fetchall()
                if count_rows:
                    self.current_schema.row_count_estimate = count_rows[0][0]
                    self.current_schema.row_count_is_estimated = False

    def index_csv_dataset(
        self,
        progress_callback: Callable[[float], None] | None = None,
        clean_cache: bool = False,
    ) -> None:
        """Convert current CSV dataset to cached Parquet files and register high-speed view."""
        with self._lock:
            conn = self._require_conn()
            if not self.current_schema or self.current_schema.source_format != "csv":
                raise ValueError("Il dataset corrente non è un file CSV.")

            dataset_path = self.current_dataset_path or self.current_schema.source_path
            analysis = DatasetDetector.analyze_path(dataset_path, bypass_cache=True)
            files = analysis["files"]

            cache_dir = self.csv_adapter.get_cache_path(files)
            cache_dir.mkdir(parents=True, exist_ok=True)

            if progress_callback:
                progress_callback(0.1)

            target_parquet = cache_dir / "data.parquet"
            tmp_parquet = cache_dir / f"data_{os.getpid()}.parquet.tmp"
            safe_tmp = str(tmp_parquet.resolve()).replace("'", "''")
            is_multi = len(files) > 1
            delim = None if is_multi else (self.csv_adapter.sniff_delimiter(files[0]) if os.path.isfile(files[0]) else None)

            # Retry loop: late cp1252 switches encoding, parallel conflicts switch to sequential reader,
            # and unconvertible values widen their column to VARCHAR. Prior cache stays intact on failure.
            max_attempts = len(self.current_schema.columns) + 4
            for attempt in range(max_attempts):
                csv_source = self.csv_adapter.build_sql_source(files, delim=delim)
                copy_sql = f"COPY (SELECT * FROM {csv_source}) TO '{safe_tmp}' (FORMAT PARQUET, COMPRESSION ZSTD)"
                try:
                    conn.execute(copy_sql)
                    break
                except Exception as e:
                    if tmp_parquet.exists():
                        with contextlib.suppress(OSError):
                            tmp_parquet.unlink()
                    if attempt + 1 >= max_attempts:
                        raise
                    if "invalid unicode" in str(e).lower() and self.csv_adapter.forced_encoding is None:
                        logger.warning("Indicizzazione CSV: byte non UTF-8 tardivi, fallback a encoding='cp1252'.")
                        self.csv_adapter.forced_encoding = "cp1252"
                        continue
                    if self._is_parallel_csv_conflict_error(e) and self.csv_adapter.parallel is not False:
                        self.csv_adapter.parallel = False
                        continue
                    col = extract_csv_conversion_error_column(str(e))
                    if col and col not in self.csv_adapter.forced_varchar_columns:
                        logger.warning("Indicizzazione CSV: colonna %r trattata come testo (valori non numerici).", col)
                        self.csv_adapter.forced_varchar_columns.add(col)
                        col_meta = self.current_schema.get_column(col)
                        if col_meta is not None:
                            col_meta.native_type = "VARCHAR"
                            if col_meta.data_type == DataType.BOOLEAN:
                                col_meta.data_type = DataType.TEXT
                        continue
                    raise
            self.widened_columns = sorted(self.csv_adapter.forced_varchar_columns)

            if clean_cache:
                for old_item in cache_dir.iterdir():
                    if old_item != tmp_parquet:
                        with contextlib.suppress(OSError):
                            if old_item.is_dir():
                                shutil.rmtree(old_item, ignore_errors=True)
                            else:
                                old_item.unlink(missing_ok=True)
            os.replace(tmp_parquet, target_parquet)

            # Update numeric_locale for any newly widened numeric columns against the written Parquet
            pq_source_single = f"read_parquet('{escape_duckdb_file_expr(str(target_parquet.resolve()))}')"
            widened_num_cols = [
                c.name
                for c in self.current_schema.columns
                if c.name in self.widened_columns and c.data_type == DataType.NUMERIC
            ]
            if widened_num_cols:
                with contextlib.suppress(Exception):
                    eu_w = find_eu_numeric_columns(conn, pq_source_single, widened_num_cols)
                    for c_name in widened_num_cols:
                        cm = self.current_schema.get_column(c_name)
                        if cm is not None:
                            cm.numeric_locale = "eu" if c_name in eu_w else None

            col_meta_payload = {
                c.name: {
                    "data_type": c.data_type.value,
                    "numeric_locale": c.numeric_locale,
                    "has_large_int_ids": bool(c.has_large_int_ids),
                }
                for c in self.current_schema.columns
            }
            manifest_tmp = cache_dir / f"manifest_{os.getpid()}.json.tmp"
            manifest_tmp.write_text(
                json.dumps({
                    "completed": True,
                    "reader_version": CSV_READER_VERSION,
                    "file_count": len(files),
                    "widened_columns": self.widened_columns,
                    "zero_padded_columns": sorted(self.csv_adapter.zero_padded_columns),
                    "long_int_columns": sorted(self.csv_adapter.long_int_columns),
                    "eu_numeric_columns": sorted(self.csv_adapter.eu_numeric_columns),
                    "forced_encoding": self.csv_adapter.forced_encoding,
                    "column_metadata": col_meta_payload,
                }),
                encoding="utf-8",
            )
            os.replace(manifest_tmp, cache_dir / "manifest.json")

            if progress_callback:
                progress_callback(0.9)

            sql_source = self._build_parquet_cache_sql(cache_dir)
            self.current_sql_source = sql_source
            self._using_parquet_cache = True
            conn.execute(f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {sql_source}")
            self.clear_query_cache()
            self._count_cache.clear()
            self._distinct_cache.clear()

            try:
                refreshed = self.csv_adapter.inspect_schema(files, conn)
                refreshed.source_path = dataset_path
                refreshed.file_count = len(files)
                refreshed.total_size_bytes = analysis["total_size_bytes"]
                refreshed.table_identifier = self.current_view_name
                self.current_schema = refreshed
            except Exception as e:
                logger.warning("Errore durante l'aggiornamento dei metadati dello schema CSV Parquet: %s", e)
                self.current_schema.table_identifier = self.current_view_name
                count_rows = conn.execute(f"SELECT COUNT(*) FROM {self.current_view_name}").fetchall()
                if count_rows:
                    self.current_schema.row_count_estimate = count_rows[0][0]
                    self.current_schema.row_count_is_estimated = False

            if progress_callback:
                progress_callback(1.0)

    def execute_query(self, spec: QuerySpec, use_cache: bool = True) -> QueryResult:
        """Execute query specification and return tabular results with transparent pagination caching."""
        return self._run_with_type_widening(lambda: self._execute_query_impl(spec, use_cache))

    def _unique_internal_col(self, base: str) -> str:
        existing = set(self.current_schema.column_names) if self.current_schema else set()
        cand = base
        while cand in existing:
            cand += "_x"
        return cand

    def _execute_query_impl(self, spec: QuerySpec, use_cache: bool) -> QueryResult:
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                raise RuntimeError("Nessun dataset caricato.")

            schema_cols = self.current_schema.columns
            table_ref = self.current_view_name
            is_agg = bool(spec.group_by_columns or spec.aggregations)
            row_idx_col = self._unique_internal_col(_ROW_IDX_COL)
            tie_idx_col = self._unique_internal_col("__grabber_tie_idx")

            # Pagination caching path: only when caller wants pagination cache & limit is set
            if use_cache and spec.limit is not None:
                limit_val = max(0, int(spec.limit))
                offset_val = max(0, int(spec.offset or 0))
                base_fp = f"{self.current_dataset_path}:{spec.get_base_query_fingerprint()}"

                # 1. Cache hit ONLY when temp table is genuinely materialized for this fingerprint
                if self._active_query_is_materialized and self._active_query_fingerprint == base_fp:
                    t0 = time.time()
                    page_sql = (
                        f"SELECT * EXCLUDE ({row_idx_col}) FROM {self._active_query_cache_table} "
                        f"WHERE {row_idx_col} > {offset_val} AND {row_idx_col} <= {offset_val + limit_val} "
                        f"ORDER BY {row_idx_col}"
                    )
                    try:
                        table = self._sql_to_arrow(page_sql)
                        elapsed = time.time() - t0
                        return QueryResult(
                            columns=table.column_names,
                            total_matching_rows=self._active_query_total_count or 0,
                            execution_time_seconds=round(elapsed, 4),
                            is_aggregated=is_agg,
                            table=table,
                            from_cache=True,
                        )
                    except Exception as e:
                        logger.warning("Errore lettura cache query temporanea (%s); rigenerazione...", e)
                        self.clear_query_cache()

                # 2. Selective materialization check:
                # If query has no filters/grouping and no order_by (or huge unfiltered sort),
                # slice directly on table_ref using deterministic tie-breaking to avoid duplicating/skipping rows.
                est_rows = self.current_schema.row_count_estimate or 0
                is_large_unfiltered_sort = (
                    not spec.has_filters_or_grouping
                    and bool(spec.order_by)
                    and est_rows > _MAX_MATERIALIZE_ROWS
                )
                if (not spec.has_filters_or_grouping and not spec.order_by) or is_large_unfiltered_sort:
                    if self._active_query_is_materialized:
                        self.clear_query_cache()
                    t0 = time.time()
                    if is_large_unfiltered_sort and spec.order_by:
                        col_type_map = {c.name: c for c in schema_cols}
                        order_sql = QueryBuilder._build_order_by_clause(spec.order_by, col_type_map)
                        proj_sql = (
                            ", ".join(QueryBuilder.quote_ident(c) for c in spec.selected_columns)
                            if spec.selected_columns
                            else f"* EXCLUDE ({tie_idx_col})"
                        )
                        page_sql = (
                            f"SELECT {proj_sql} FROM ("
                            f"SELECT *, ROW_NUMBER() OVER () AS {tie_idx_col} FROM {table_ref}"
                            f"){order_sql}, {tie_idx_col} ASC "
                            f"LIMIT {limit_val} OFFSET {offset_val}"
                        )
                    else:
                        page_sql = QueryBuilder.build_select_query(table_ref, spec, schema_cols)
                    table = self._sql_to_arrow(page_sql)
                    elapsed = time.time() - t0

                    if not spec.has_filters_or_grouping and self.current_schema.row_count_estimate is not None:
                        total_rows = self.current_schema.row_count_estimate
                        is_est = bool(self.current_schema.row_count_is_estimated)
                    else:
                        total_rows = self.count_matching_rows(spec)
                        is_est = False
                    self._active_query_fingerprint = base_fp
                    self._active_query_total_count = total_rows
                    self._active_query_is_materialized = False

                    return QueryResult(
                        columns=table.column_names,
                        total_matching_rows=total_rows,
                        execution_time_seconds=round(elapsed, 4),
                        is_aggregated=is_agg,
                        table=table,
                        from_cache=False,
                        is_estimated_count=is_est,
                    )

                # 3. Cache miss: materialize base query into temporary table with deterministic row index
                base_spec = replace(spec, limit=None, offset=None)
                base_sql = QueryBuilder.build_select_query(table_ref, base_spec, schema_cols)

                t0 = time.time()
                try:
                    self._execute_sql(
                        f"CREATE OR REPLACE TEMP TABLE {self._active_query_cache_table} AS "
                        f"SELECT *, ROW_NUMBER() OVER () AS {row_idx_col} FROM ({base_sql}) AS __grabber_base"
                    )
                    count_res = self._fetch_one(f"SELECT COUNT(*) FROM {self._active_query_cache_table}")
                    total_rows = int(count_res[0]) if count_res and count_res[0] is not None else 0

                    self._active_query_is_materialized = True
                    self._active_query_fingerprint = base_fp
                    self._active_query_total_count = total_rows

                    count_cache_key = f"{self.current_dataset_path}:{spec.get_filter_fingerprint()}"
                    self._put_count_cache(count_cache_key, total_rows)

                    page_sql = (
                        f"SELECT * EXCLUDE ({row_idx_col}) FROM {self._active_query_cache_table} "
                        f"WHERE {row_idx_col} > {offset_val} AND {row_idx_col} <= {offset_val + limit_val} "
                        f"ORDER BY {row_idx_col}"
                    )
                    table = self._sql_to_arrow(page_sql)
                    elapsed = time.time() - t0

                    return QueryResult(
                        columns=table.column_names,
                        total_matching_rows=total_rows,
                        execution_time_seconds=round(elapsed, 4),
                        is_aggregated=is_agg,
                        table=table,
                        from_cache=False,
                    )
                except (duckdb.BinderException, duckdb.ParserException, duckdb.InvalidInputException):
                    self.clear_query_cache()
                    raise
                except Exception as e:
                    self.clear_query_cache()
                    if extract_csv_conversion_error_column(str(e)):
                        raise
                    logger.warning(
                        "Materializzazione cache query temporanea non riuscita (%s); fallback a query diretta", e
                    )

            # Fallback / non-paginated / uncached query path
            sql = QueryBuilder.build_select_query(table_ref, spec, schema_cols)
            t0 = time.time()
            table = self._sql_to_arrow(sql)
            elapsed = time.time() - t0

            columns = table.column_names
            total_rows = (
                table.num_rows
                if (spec.limit is None and not spec.offset)
                else self.count_matching_rows(spec)
            )

            return QueryResult(
                columns=columns,
                total_matching_rows=total_rows,
                execution_time_seconds=round(elapsed, 4),
                is_aggregated=is_agg,
                table=table,
                from_cache=False,
            )

    def count_matching_rows(self, spec: QuerySpec) -> int:
        """Count total matching rows efficiently with fast-path, temp table, and LRU caching."""
        return self._run_with_type_widening(lambda: self._count_matching_rows_impl(spec))

    def _count_matching_rows_impl(self, spec: QuerySpec) -> int:
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                return 0

            # Fast path for unfiltered datasets ONLY when exact count is already known
            if (
                not spec.has_filters_or_grouping
                and self.current_schema.row_count_estimate is not None
                and not self.current_schema.row_count_is_estimated
            ):
                return self.current_schema.row_count_estimate

            # Fast path if base query matches currently active materialized query table
            if (
                self._active_query_is_materialized
                and self._active_query_total_count is not None
                and self._active_query_fingerprint
            ):
                base_fp = f"{self.current_dataset_path}:{spec.get_base_query_fingerprint()}"
                if self._active_query_fingerprint == base_fp:
                    return self._active_query_total_count

            # Check LRU filter-fingerprint count cache
            cache_key = f"{self.current_dataset_path}:{spec.get_filter_fingerprint()}"
            if cache_key in self._count_cache:
                return self._count_cache[cache_key]

            sql = QueryBuilder.build_count_query(
                self.current_view_name,
                spec,
                self.current_schema.columns,
            )
            res = self._fetch_one(sql)
            count = int(res[0]) if res and res[0] is not None else 0

            self._put_count_cache(cache_key, count)
            if not spec.has_filters_or_grouping:
                self.current_schema.row_count_estimate = count
                self.current_schema.row_count_is_estimated = False
            return count

    def get_distinct_values(self, column: str, limit: int = 100) -> list[Any]:
        """Fetch distinct non-null values for a column with caching and type awareness."""
        with self._lock:
            safe_limit = max(1, int(limit))
            try:
                self.ensure_view_exists()
            except Exception as e:
                logger.warning("Impossibile verificare la vista in get_distinct_values: %s", e)
                return []
            if not self.current_schema:
                return []

            cache_key = (str(self.current_dataset_path), column, safe_limit)
            if cache_key in self._distinct_cache:
                return list(self._distinct_cache[cache_key])

            col_sql = QueryBuilder.quote_ident(column)
            meta = self.current_schema.get_column(column)
            is_text = meta is None or meta.is_text()

            if is_text:
                where_clause = f"{col_sql} IS NOT NULL AND TRIM(CAST({col_sql} AS VARCHAR)) != ''"
            else:
                where_clause = f"{col_sql} IS NOT NULL"

            if meta is not None and meta.is_numeric() and not meta.has_native_numeric_type():
                order_expr = f"{QueryBuilder.numeric_text_expr(col_sql, locale=meta.numeric_locale)} ASC NULLS LAST, {col_sql} ASC"
            else:
                order_expr = f"{col_sql} ASC"

            query = (
                f"SELECT DISTINCT {col_sql} "
                f"FROM {self.current_view_name} "
                f"WHERE {where_clause} "
                f"ORDER BY {order_expr} "
                f"LIMIT {safe_limit}"
            )
            try:
                res = self._execute_sql(query).fetchall()
                vals = [r[0] for r in res]
                if len(self._distinct_cache) >= 100:
                    for k in list(self._distinct_cache.keys())[:50]:
                        self._distinct_cache.pop(k, None)
                self._distinct_cache[cache_key] = vals
                return list(vals)
            except Exception as e:
                if self._widen_csv_column_if_needed(e):
                    return self.get_distinct_values(column, limit)
                logger.warning("Errore get_distinct_values per colonna %r: %s", column, e)
                return []

    def get_column_stats(self, column: str) -> dict[str, Any]:
        """Compute basic column statistics."""
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                return {}

            col_sql = QueryBuilder.quote_ident(column)
            meta = self.current_schema.get_column(column)
            is_num = meta.is_numeric() if meta else False
            has_native_num = meta.has_native_numeric_type() if meta else False
            nt_up = (meta.native_type or "").upper() if meta else ""
            is_text_date = (
                meta is not None
                and meta.data_type == DataType.DATE
                and (not nt_up or any(t in nt_up for t in ("VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR")))
            )

            if is_num:
                locale = meta.numeric_locale if meta else None
                val_expr = col_sql if has_native_num else QueryBuilder.numeric_text_expr(col_sql, locale=locale)
                if not has_native_num:
                    with contextlib.suppress(Exception):
                        exact_int_expr = QueryBuilder._varchar_exact_int_expr(col_sql)
                        has_big = self._fetch_one(
                            f"SELECT bool_or(ABS({exact_int_expr}) >= 9007199254740992) FROM {self.current_view_name}"
                        )
                        if has_big and has_big[0]:
                            dec_expr = QueryBuilder.numeric_text_decimal_expr(col_sql, locale=locale)
                            # Compute exact count_non_null, count_distinct, min, max, avg safely for >53-bit VARCHAR ints
                            row_big = self._fetch_one(
                                f"""
                                SELECT
                                    COUNT(COALESCE({exact_int_expr}::VARCHAR, {dec_expr}::VARCHAR)),
                                    COUNT(DISTINCT CASE
                                        WHEN {exact_int_expr} IS NOT NULL THEN 'I:' || {exact_int_expr}::VARCHAR
                                        WHEN {dec_expr} IS NOT NULL THEN 'D:' || {dec_expr}::VARCHAR
                                    END),
                                    MIN(CASE WHEN {exact_int_expr} IS NOT NULL THEN {exact_int_expr}::DECIMAL(38,0) ELSE {dec_expr} END),
                                    MAX(CASE WHEN {exact_int_expr} IS NOT NULL THEN {exact_int_expr}::DECIMAL(38,0) ELSE {dec_expr} END),
                                    AVG({QueryBuilder.numeric_text_expr(col_sql, locale=locale)})
                                FROM {self.current_view_name}
                                """
                            )
                            if row_big:
                                def _norm_stat_num(v: Any) -> Any:
                                    if v is None:
                                        return None
                                    if hasattr(v, "to_integral_value") and v == v.to_integral_value():
                                        return int(v)
                                    return v
                                return {
                                    "count_non_null": row_big[0],
                                    "count_distinct": row_big[1],
                                    "min_val": _norm_stat_num(row_big[2]),
                                    "max_val": _norm_stat_num(row_big[3]),
                                    "avg_val": round(float(row_big[4]), 4) if row_big[4] is not None else None,
                                }
                query = f"""
                    SELECT
                        COUNT({val_expr}) as count_non_null,
                        COUNT(DISTINCT {val_expr}) as count_distinct,
                        MIN({val_expr}) as min_val,
                        MAX({val_expr}) as max_val,
                        AVG({val_expr}) as avg_val
                    FROM {self.current_view_name}
                """
            elif is_text_date:
                date_expr = QueryBuilder.date_text_expr(col_sql, kind="TIMESTAMP")
                query = f"""
                    SELECT
                        COUNT({date_expr}) as count_non_null,
                        COUNT(DISTINCT {date_expr}) as count_distinct,
                        MIN({date_expr}) as min_val,
                        MAX({date_expr}) as max_val,
                        NULL as avg_val
                    FROM {self.current_view_name}
                """
            else:
                query = f"""
                    SELECT
                        COUNT({col_sql}) as count_non_null,
                        COUNT(DISTINCT {col_sql}) as count_distinct,
                        NULL as min_val,
                        NULL as max_val,
                        NULL as avg_val
                    FROM {self.current_view_name}
                """

            try:
                row = self._fetch_one(query)
                if row:
                    return {
                        "count_non_null": row[0],
                        "count_distinct": row[1],
                        "min_val": row[2],
                        "max_val": row[3],
                        "avg_val": round(float(row[4]), 4) if row[4] is not None else None,
                    }
            except Exception as e:
                if self._widen_csv_column_if_needed(e):
                    return self.get_column_stats(column)
                logger.warning("Errore get_column_stats per colonna %r: %s", column, e)
            return {}

    def export_query(
        self,
        spec: QuerySpec,
        output_file: str,
        export_format: str = "csv",
        progress_callback: Callable[[float], None] | None = None,
        force_quote_text: bool = False,
    ) -> int:
        """
        Stream export query results atomically to disk without loading into memory.
        Returns the number of exported rows.
        """
        return self._run_with_type_widening(
            lambda: self._export_query_impl(spec, output_file, export_format, progress_callback, force_quote_text)
        )

    def _export_query_impl(
        self,
        spec: QuerySpec,
        output_file: str,
        export_format: str,
        progress_callback: Callable[[float], None] | None,
        force_quote_text: bool = False,
    ) -> int:
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                raise RuntimeError("Nessun dataset caricato.")

            fmt = export_format.lower().strip()
            if fmt not in ("csv", "parquet", "json"):
                raise ValueError(f"Formato di esportazione non supportato: {export_format!r}")

            out_path = Path(output_file)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")

            export_spec = replace(spec, limit=None, offset=None)
            inner_select = QueryBuilder.build_select_query(
                self.current_view_name, export_spec, self.current_schema.columns
            )
            describe_rows = self._execute_sql(f"DESCRIBE {inner_select}").fetchall()
            hugeint_cols = [
                str(r[0])
                for r in describe_rows
                if str(r[1]).upper().split("(", 1)[0].strip() in ("HUGEINT", "UHUGEINT")
            ]
            hugeint_modes: dict[str, str] = {}
            if hugeint_cols:
                bound_exprs = ", ".join(
                    f"MIN({QueryBuilder.quote_ident(c)}), MAX({QueryBuilder.quote_ident(c)})"
                    for c in hugeint_cols
                )
                bounds_row = self._fetch_one(f"SELECT {bound_exprs} FROM ({inner_select}) AS __grabber_hbounds")
                if bounds_row is not None:
                    for idx, cname in enumerate(hugeint_cols):
                        lo, hi = bounds_row[idx * 2], bounds_row[idx * 2 + 1]
                        if lo is None or hi is None:
                            hugeint_modes[cname] = "bigint" if fmt != "parquet" else "decimal38"
                        elif fmt in ("csv", "json") and -9007199254740992 <= int(lo) <= int(hi) <= 9007199254740992:
                            hugeint_modes[cname] = "bigint"
                        elif fmt == "parquet" and abs(int(lo)) <= 99999999999999999999999999999999999999 and abs(int(hi)) <= 99999999999999999999999999999999999999:
                            hugeint_modes[cname] = "decimal38"
                        else:
                            hugeint_modes[cname] = "varchar"
            sanitized_select, text_cols = QueryBuilder.sanitize_export_select(
                inner_select, describe_rows, fmt, hugeint_modes=hugeint_modes
            )
            clean_tmp = QueryBuilder.escape_str_literal(str(tmp_path))

            if fmt == "parquet":
                sql = f"COPY ({sanitized_select}) TO '{clean_tmp}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            elif fmt == "json":
                sql = f"COPY ({sanitized_select}) TO '{clean_tmp}' (FORMAT JSON, ARRAY true)"
            elif force_quote_text and text_cols:
                quoted_cols = ", ".join(QueryBuilder.quote_ident(c) for c in text_cols)
                sql = (
                    f"COPY ({sanitized_select}) TO '{clean_tmp}' "
                    f"WITH (FORMAT CSV, HEADER true, DELIMITER ',', FORCE_QUOTE ({quoted_cols}))"
                )
            else:
                sql = f"COPY ({sanitized_select}) TO '{clean_tmp}' WITH (FORMAT CSV, HEADER true, DELIMITER ',')"

            try:
                res = self._fetch_one(sql)
                exported_count = int(res[0]) if res and res[0] is not None else 0
                os.replace(tmp_path, out_path)
            except BaseException:
                if tmp_path.exists():
                    with contextlib.suppress(OSError):
                        tmp_path.unlink()
                raise

            if progress_callback:
                progress_callback(1.0)

            return exported_count

    def close(self) -> None:
        """Release DuckDB connection and clean up temporary spill directory."""
        with self._lock:
            self.clear_query_cache()
            try:
                if hasattr(self, "conn") and self.conn is not None:
                    self.conn.close()
                    self.conn = None  # type: ignore[assignment]
            except Exception as e:
                logger.debug("Errore chiusura connessione DuckDB: %s", e)
            try:
                if hasattr(self, "instance_spill_dir") and self.instance_spill_dir.exists():
                    shutil.rmtree(self.instance_spill_dir, ignore_errors=True)
            except Exception as e:
                logger.debug("Errore rimozione instance_spill_dir: %s", e)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
