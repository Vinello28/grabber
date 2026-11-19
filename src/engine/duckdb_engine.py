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
from typing import Any

import pyarrow as pa

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

import duckdb

from src.adapters.csv_adapter import CsvAdapter
from src.adapters.detector import DatasetDetector
from src.adapters.parquet_adapter import ParquetAdapter
from src.adapters.type_utils import escape_duckdb_file_expr
from src.adapters.xml_adapter import XmlAdapter
from src.core.interfaces import IQueryEngine
from src.core.models import (
    DatasetSchema,
    QueryResult,
    QuerySpec,
)
from src.core.paths import get_spill_dir
from src.engine.query_builder import QueryBuilder
from src.engine.resource_monitor import ResourceMonitor

logger = logging.getLogger(__name__)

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
        self.current_sql_source: str | None = None
        self._using_parquet_cache: bool = False
        self._in_fallback: bool = False

        # Caches for query execution and metadata
        self._count_cache: dict[str, int] = {}
        self._distinct_cache: dict[tuple[str, str, int], list[Any]] = {}

        # Materialized temporary query table for instant sub-millisecond pagination
        self._active_query_cache_table = "_active_query_cache"
        self._active_query_is_materialized: bool = False
        self._active_query_fingerprint: str | None = None
        self._active_query_total_count: int | None = None

        # Adapters
        self.csv_adapter = CsvAdapter()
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
        conn.execute("PRAGMA preserve_insertion_order=false")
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
            prev_parallel = self.csv_adapter.parallel

            sql_source: str | None = None
            using_pq_cache = False

            try:
                if fmt == "csv":
                    self.csv_adapter.parallel = None
                    new_schema = self.csv_adapter.inspect_schema(files, conn)
                    cache_path = self.csv_adapter.get_cache_path(files)
                    if cache_path.exists() and any(cache_path.glob("**/*.parquet")):
                        sql_source = self._build_parquet_cache_sql(cache_path)
                        using_pq_cache = True
                    else:
                        sql_source = self.csv_adapter.build_sql_source(files)
                elif fmt == "parquet":
                    new_schema = self.parquet_adapter.inspect_schema(files, conn)
                    sql_source = self.parquet_adapter.build_sql_source(files)
                elif fmt == "xml":
                    new_schema = self.xml_adapter.inspect_schema(files, conn)
                    cache_path = self.xml_adapter.get_cache_path(files)
                    if (
                        cache_path.exists()
                        and any(cache_path.glob("**/*.parquet"))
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
                raise

            # Atomic commit of engine dataset state only after inspection succeeds
            self.current_dataset_path = path
            self._current_files = list(files)
            self._using_parquet_cache = using_pq_cache
            self.current_schema = new_schema
            self.current_sql_source = sql_source

            self.clear_query_cache()
            self._count_cache.clear()
            self._distinct_cache.clear()
            with contextlib.suppress(Exception):
                conn.execute("CHECKPOINT")
            gc.collect()

            self.current_schema.source_path = path
            self.current_schema.file_count = len(files)
            self.current_schema.total_size_bytes = analysis["total_size_bytes"]

            if sql_source:
                conn.execute(f"CREATE OR REPLACE VIEW {self.current_view_name} AS SELECT * FROM {sql_source}")
                self.current_schema.table_identifier = self.current_view_name

                if self.current_schema.row_count_estimate is None:
                    # Fast estimation for large unindexed raw CSV (>100 MB) to avoid multi-second connect freeze
                    if fmt == "csv" and not using_pq_cache and analysis["total_size_bytes"] > 100 * 1024 * 1024:
                        self.current_schema.row_count_estimate = self._estimate_csv_rows_fast(
                            files, analysis["total_size_bytes"]
                        )
                    else:
                        try:
                            count_res = self._fetch_one(f"SELECT COUNT(*) FROM {self.current_view_name}")
                            if count_res:
                                self.current_schema.row_count_estimate = count_res[0]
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
            if clean_cache and cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
            cache_dir.mkdir(parents=True, exist_ok=True)

            if progress_callback:
                progress_callback(0.1)

            csv_source = self.csv_adapter.build_sql_source(files)
            target_parquet = cache_dir / "data.parquet"
            tmp_parquet = cache_dir / "data.parquet.tmp"
            safe_tmp = str(tmp_parquet.resolve()).replace("'", "''")

            copy_sql = f"COPY (SELECT * FROM {csv_source}) TO '{safe_tmp}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            try:
                conn.execute(copy_sql)
            except Exception as e:
                if tmp_parquet.exists():
                    with contextlib.suppress(OSError):
                        tmp_parquet.unlink()
                if self._is_parallel_csv_conflict_error(e):
                    self.csv_adapter.parallel = False
                    csv_source_seq = self.csv_adapter.build_sql_source(files, parallel=False)
                    copy_sql_seq = (
                        f"COPY (SELECT * FROM {csv_source_seq}) TO '{safe_tmp}' (FORMAT PARQUET, COMPRESSION ZSTD)"
                    )
                    conn.execute(copy_sql_seq)
                else:
                    raise

            os.replace(tmp_parquet, target_parquet)
            manifest_tmp = cache_dir / "manifest.json.tmp"
            manifest_tmp.write_text(json.dumps({"completed": True, "file_count": len(files)}), encoding="utf-8")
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

            if progress_callback:
                progress_callback(1.0)

    def execute_query(self, spec: QuerySpec, use_cache: bool = True) -> QueryResult:
        """Execute query specification and return tabular results with transparent pagination caching."""
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                raise RuntimeError("Nessun dataset caricato.")

            schema_cols = self.current_schema.columns
            table_ref = self.current_view_name
            is_agg = bool(spec.group_by_columns or spec.aggregations)

            # Pagination caching path: only when caller wants pagination cache & limit is set
            if use_cache and spec.limit is not None:
                limit_val = max(0, int(spec.limit))
                offset_val = max(0, int(spec.offset or 0))
                base_fp = f"{self.current_dataset_path}:{spec.get_base_query_fingerprint()}"

                # 1. Cache hit ONLY when temp table is genuinely materialized for this fingerprint
                if self._active_query_is_materialized and self._active_query_fingerprint == base_fp:
                    t0 = time.time()
                    page_sql = (
                        f"SELECT * EXCLUDE ({_ROW_IDX_COL}) FROM {self._active_query_cache_table} "
                        f"WHERE {_ROW_IDX_COL} > {offset_val} AND {_ROW_IDX_COL} <= {offset_val + limit_val} "
                        f"ORDER BY {_ROW_IDX_COL}"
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
                # slice directly on table_ref without copying millions of rows into a temp table.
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
                    page_sql = QueryBuilder.build_select_query(table_ref, spec, schema_cols)
                    table = self._sql_to_arrow(page_sql)
                    elapsed = time.time() - t0

                    total_rows = (
                        self.current_schema.row_count_estimate
                        if self.current_schema.row_count_estimate is not None
                        else self.count_matching_rows(spec)
                    )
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
                    )

                # 3. Cache miss: materialize base query into temporary table with deterministic row index
                base_spec = replace(spec, limit=None, offset=None)
                base_sql = QueryBuilder.build_select_query(table_ref, base_spec, schema_cols)

                t0 = time.time()
                try:
                    self._execute_sql(
                        f"CREATE OR REPLACE TEMP TABLE {self._active_query_cache_table} AS "
                        f"SELECT *, ROW_NUMBER() OVER () AS {_ROW_IDX_COL} FROM ({base_sql}) AS __grabber_base"
                    )
                    count_res = self._fetch_one(f"SELECT COUNT(*) FROM {self._active_query_cache_table}")
                    total_rows = int(count_res[0]) if count_res and count_res[0] is not None else 0

                    self._active_query_is_materialized = True
                    self._active_query_fingerprint = base_fp
                    self._active_query_total_count = total_rows

                    count_cache_key = f"{self.current_dataset_path}:{spec.get_filter_fingerprint()}"
                    self._put_count_cache(count_cache_key, total_rows)

                    page_sql = (
                        f"SELECT * EXCLUDE ({_ROW_IDX_COL}) FROM {self._active_query_cache_table} "
                        f"WHERE {_ROW_IDX_COL} > {offset_val} AND {_ROW_IDX_COL} <= {offset_val + limit_val} "
                        f"ORDER BY {_ROW_IDX_COL}"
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
                    logger.warning(
                        "Materializzazione cache query temporanea non riuscita (%s); fallback a query diretta", e
                    )
                    self.clear_query_cache()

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
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                return 0

            # Fast path for unfiltered datasets
            if not spec.has_filters_or_grouping and self.current_schema.row_count_estimate is not None:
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
            return count

    def get_distinct_values(self, column: str, limit: int = 100) -> list[Any]:
        """Fetch distinct non-null values for a column with caching and type awareness."""
        with self._lock:
            safe_limit = max(1, int(limit))
            try:
                self.ensure_view_exists()
            except Exception:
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

            query = (
                f"SELECT DISTINCT {col_sql} "
                f"FROM {self.current_view_name} "
                f"WHERE {where_clause} "
                f"ORDER BY {col_sql} ASC "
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
            except Exception:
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

            if is_num:
                val_expr = col_sql if has_native_num else f"TRY_CAST({col_sql} AS DOUBLE)"
                query = f"""
                    SELECT
                        COUNT({col_sql}) as count_non_null,
                        COUNT(DISTINCT {col_sql}) as count_distinct,
                        MIN({val_expr}) as min_val,
                        MAX({val_expr}) as max_val,
                        AVG({val_expr}) as avg_val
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
            except Exception:
                pass
            return {}

    def export_query(
        self,
        spec: QuerySpec,
        output_file: str,
        export_format: str = "csv",
        progress_callback: Callable[[float], None] | None = None,
    ) -> int:
        """
        Stream export query results directly to disk without loading into memory.
        Returns the number of exported rows.
        """
        with self._lock:
            self.ensure_view_exists()
            if not self.current_schema:
                raise RuntimeError("Nessun dataset caricato.")

            out_path = Path(output_file)
            out_path.parent.mkdir(parents=True, exist_ok=True)

            sql = QueryBuilder.build_export_query(
                self.current_view_name,
                spec,
                str(out_path),
                export_format=export_format,
                schema_columns=self.current_schema.columns,
            )

            res = self._fetch_one(sql)
            exported_count = int(res[0]) if res and res[0] is not None else 0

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
