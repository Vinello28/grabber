"""
Streaming XML Adapter for out-of-core data access.
Uses lxml iterparse with element clearing to stream large XML datasets.
"""

from __future__ import annotations

import contextlib
import json
import logging
import multiprocessing
import os
from collections.abc import Callable, Generator
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from lxml import etree

from src.adapters.type_utils import (
    classify_duckdb_type,
    compute_files_cache_key,
    escape_duckdb_file_expr,
    extract_sample_values,
    safe_commonpath,
)
from src.core.interfaces import IDatasetAdapter
from src.core.models import ColumnMeta, DatasetSchema, DataType
from src.core.paths import get_parquet_cache_dir

logger = logging.getLogger(__name__)

_XML_ID_COL_HINTS = ("CAP", "PARTITA_IVA", "P_IVA", "CODICE_FISCALE", "CF", "TEL", "TELEFONO", "COD_", "ID_")


def _iterparse_safe(source: Any, events: tuple[str, ...]) -> etree.iterparse:
    """Create a hardened lxml iterparse context blocking external entities and DTD/network access."""
    return etree.iterparse(
        source,
        events=events,
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=True,
    )


def _clear_element_and_preceding(elem: etree._Element) -> None:
    """Clear an element and safely unlink preceding siblings when parent exists."""
    elem.clear()
    parent = elem.getparent()
    if parent is not None:
        while elem.getprevious() is not None:
            del parent[0]


class XmlAdapter(IDatasetAdapter):
    """Streaming XML Adapter with on-the-fly streaming filtering and Parquet conversion."""

    def __init__(self, record_tag: str | None = None, cache_dir: Path | None = None):
        self.record_tag = record_tag
        self._cache_dir = cache_dir or get_parquet_cache_dir()

    def can_handle(self, path: str) -> bool:
        return path.lower().endswith(".xml")

    def get_source_description(self, path: str) -> dict[str, Any]:
        return {"format": "xml"}

    def _strip_ns(self, tag: str) -> str:
        """Strip XML namespace prefix if present."""
        if not isinstance(tag, str):
            return ""
        if "}" in tag:
            return tag.split("}", 1)[1]
        return tag

    def detect_record_tag(self, sample_file: str) -> str:
        """
        Auto-detect the repeating record element in the XML file.
        Supports both direct-child records (<ROOT><ITEM>...) and nested wrapper structures
        (<ROOT><ITEMS><ITEM>...) within a strict event budget to prevent full-file scans.
        """
        if self.record_tag:
            return self.record_tag

        # Key: (depth, tag_name) -> [count, has_element_children]
        stats: dict[tuple[int, str], list[Any]] = {}
        has_child_stack: list[bool] = []
        depth = 0
        max_events = 10000

        try:
            context = _iterparse_safe(sample_file, events=("start", "end"))
            for event_idx, (event, elem) in enumerate(context):
                if event_idx >= max_events:
                    break

                if not isinstance(elem.tag, str):
                    if event == "end":
                        _clear_element_and_preceding(elem)
                    continue

                if event == "start":
                    if has_child_stack:
                        has_child_stack[-1] = True
                    has_child_stack.append(False)
                    depth += 1
                    continue

                # event == "end"
                depth = max(0, depth - 1)
                had_children = has_child_stack.pop() if has_child_stack else False
                if depth >= 1:
                    tag_name = self._strip_ns(elem.tag)
                    key = (depth, tag_name)
                    entry = stats.get(key)
                    if entry is None:
                        stats[key] = [1, had_children]
                    else:
                        entry[0] += 1
                        if had_children:
                            entry[1] = True

                    if had_children and stats[key][0] >= 50:
                        _clear_element_and_preceding(elem)
                        break

                if depth >= 1:
                    _clear_element_and_preceding(elem)
        except Exception as e:
            logger.debug("Rilevamento tag XML interrotto su %s: %s", sample_file, e)

        if stats:
            # 1. Shallowest depth with repeating container elements (count >= 2, has children)
            repeating_containers = [
                (d, t, info[0])
                for (d, t), info in stats.items()
                if d >= 1 and info[1] and info[0] >= 2
            ]
            if repeating_containers:
                min_depth = min(item[0] for item in repeating_containers)
                at_min_depth = [item for item in repeating_containers if item[0] == min_depth]
                return max(at_min_depth, key=lambda item: item[2])[1]

            # 2. Any container element at shallowest depth (e.g. single-record XML)
            containers = [
                (d, t, info[0])
                for (d, t), info in stats.items()
                if d >= 1 and info[1]
            ]
            if containers:
                min_depth = min(item[0] for item in containers)
                at_min_depth = [item for item in containers if item[0] == min_depth]
                return max(at_min_depth, key=lambda item: item[2])[1]

            # 3. Fallback to highest-count element at depth 1
            depth1 = [(t, info[0]) for (d, t), info in stats.items() if d == 1]
            if depth1:
                return max(depth1, key=lambda item: item[1])[0]

        return "AIUTO"

    def iter_records(
        self,
        xml_file: str,
        target_tag: str | None = None,
        max_records: int | None = None,
        source_label: str | None = None,
        _sample_byte_sizes: list[int] | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """Stream parsed records as flat dictionaries while maintaining strict O(1) memory."""
        if target_tag is None:
            target_tag = self.detect_record_tag(xml_file)

        target_tag_upper = target_tag.upper()
        count = 0
        file_label = source_label or os.path.basename(xml_file)
        in_target_depth = 0

        try:
            context = _iterparse_safe(xml_file, events=("start", "end"))
            for event, elem in context:
                if not isinstance(elem.tag, str):
                    if event == "end" and in_target_depth == 0:
                        _clear_element_and_preceding(elem)
                    continue

                tag_name = self._strip_ns(elem.tag)
                is_target = tag_name.upper() == target_tag_upper

                if event == "start":
                    if is_target:
                        in_target_depth += 1
                    continue

                # event == "end"
                if is_target:
                    in_target_depth = max(0, in_target_depth - 1)
                    if in_target_depth == 0:
                        if _sample_byte_sizes is not None:
                            with contextlib.suppress(Exception):
                                _sample_byte_sizes.append(len(etree.tostring(elem, encoding="utf-8")))
                        record = self._flatten_element(elem)
                        record["FILE_SOURCE"] = file_label
                        yield record

                        count += 1
                        _clear_element_and_preceding(elem)

                        if max_records and count >= max_records:
                            break
                elif in_target_depth == 0:
                    _clear_element_and_preceding(elem)
        except etree.XMLSyntaxError as e:
            logger.error("Errore di sintassi XML in %s dopo %d record: %s", xml_file, count, e)
            raise
        except EOFError as e:
            logger.error("Fine inattesa dello stream XML %s dopo %d record: %s", xml_file, count, e)
            raise
        except Exception as e:
            logger.warning("Errore durante la lettura streaming XML %s: %s", xml_file, e)
            raise

    def _flatten_element(self, elem: etree._Element) -> dict[str, Any]:
        """
        Flatten an XML element into key-value pairs.
        Extracts leaf elements, and calculates summary metrics for RNA nested lists.
        """
        row: dict[str, Any] = {}
        nested_components = 0
        nested_instruments = 0
        nominal_import = 0.0
        has_nominal = False
        aid_import = 0.0
        has_aid = False

        for child in elem:
            if not isinstance(child.tag, str):
                continue
            child_tag = self._strip_ns(child.tag)

            # Check for nested sub-lists like COMPONENTI_AIUTO
            if len(child) > 0:
                for sub in child.iter():
                    if not isinstance(sub.tag, str):
                        continue
                    sub_tag = self._strip_ns(sub.tag).upper()
                    if sub_tag == "COMPONENTE_AIUTO":
                        nested_components += 1
                    elif sub_tag == "STRUMENTO_AIUTO":
                        nested_instruments += 1
                    elif sub_tag == "IMPORTO_NOMINALE" and sub.text and sub.text.strip():
                        with contextlib.suppress(ValueError):
                            nominal_import += float(sub.text.strip().replace(",", "."))
                            has_nominal = True
                    elif sub_tag == "ELEMENTO_DI_AIUTO" and sub.text and sub.text.strip():
                        with contextlib.suppress(ValueError):
                            aid_import += float(sub.text.strip().replace(",", "."))
                            has_aid = True
                    elif (
                        sub_tag in ("SETTORE_ATTIVITA", "DES_OBIETTIVO", "COD_STRUMENTO")
                        and sub.text
                        and sub.text.strip()
                        and sub_tag not in row
                    ):
                        row[sub_tag] = sub.text.strip()
            else:
                text_val = child.text.strip() if (child.text and child.text.strip()) else None
                row[child_tag] = text_val

        # Add summaries if found (preserving 0.0 and negative amounts)
        if nested_components > 0:
            row["NUM_COMPONENTI"] = nested_components
        if nested_instruments > 0:
            row["NUM_STRUMENTI"] = nested_instruments
        if has_nominal:
            row["IMPORTO_NOMINALE_TOTALE"] = round(nominal_import, 2)
        if has_aid:
            row["ELEMENTO_DI_AIUTO_TOTALE"] = round(aid_import, 2)

        return row

    def build_sql_source(self, path_or_files: Any) -> str:
        """
        For XML, returns the parquet cache view if available.
        Otherwise raises guidance.
        """
        cache_path = self.get_cache_path(path_or_files)
        if cache_path.exists() and any(cache_path.glob("**/*.parquet")):
            safe_cache = escape_duckdb_file_expr(str(cache_path.resolve()))
            return f"read_parquet('{safe_cache}/**/*.parquet', union_by_name=true)"
        raise RuntimeError("XML dataset must be indexed/cached to Parquet for direct SQL query execution.")

    def get_cache_path(self, path_or_files: Any) -> Path:
        """Derive cache directory for an XML dataset based on paths, file sizes, and mtimes."""
        key = compute_files_cache_key("xml", path_or_files, extra=self.record_tag or "")
        return self._cache_dir / key

    def inspect_schema(self, path_or_files: Any, duckdb_conn: duckdb.DuckDBPyConnection) -> DatasetSchema:
        """Inspect XML schema from Parquet cache if available, or sample records."""
        if isinstance(path_or_files, list):
            if not path_or_files:
                raise ValueError("Nessun file XML fornito per l'ispezione dello schema.")
            file_list = path_or_files
            sample_file = file_list[0]
            file_count = len(file_list)
            total_size = sum(os.path.getsize(f) for f in file_list if os.path.exists(f))
            source_path = safe_commonpath(file_list, sample_file)
        else:
            sample_file = str(path_or_files)
            file_list = [sample_file]
            file_count = 1
            total_size = os.path.getsize(sample_file) if os.path.exists(sample_file) else 0
            source_path = sample_file

        cache_path = self.get_cache_path(path_or_files)
        has_cache = cache_path.exists() and any(cache_path.glob("**/*.parquet"))

        # If already indexed, retrieve rich unified schema directly from Parquet files
        if has_cache:
            safe_cache = escape_duckdb_file_expr(str(cache_path.resolve()))
            sql_source = f"read_parquet('{safe_cache}/**/*.parquet', union_by_name=true)"
            try:
                describe_rows = duckdb_conn.execute(f"DESCRIBE SELECT * FROM {sql_source} LIMIT 10").fetchall()
                sample_table = duckdb_conn.sql(f"SELECT * FROM {sql_source} LIMIT 1000").to_arrow_table()
                count_rows = duckdb_conn.execute(f"SELECT COUNT(*) FROM {sql_source}").fetchall()
                total_rows = count_rows[0][0] if count_rows else None

                columns: list[ColumnMeta] = []
                for row in describe_rows:
                    col_name = str(row[0])
                    native_type = str(row[1]).upper()
                    sample_chunk = sample_table.column(col_name) if col_name in sample_table.column_names else None
                    sample_vals = extract_sample_values(sample_chunk, max_items=5)
                    data_type = classify_duckdb_type(native_type, sample_chunk)
                    # Preserve semantic XML field inference when Parquet stored leaves as VARCHAR
                    if data_type == DataType.TEXT and "VARCHAR" in native_type and sample_vals:
                        data_type = self._infer_field_type(col_name, sample_vals)

                    columns.append(
                        ColumnMeta(
                            name=col_name,
                            data_type=data_type,
                            native_type=native_type,
                            sample_values=sample_vals,
                        )
                    )

                return DatasetSchema(
                    source_path=source_path,
                    source_format="xml",
                    columns=columns,
                    row_count_estimate=total_rows,
                    total_size_bytes=total_size,
                    file_count=file_count,
                    table_identifier=sql_source,
                )
            except Exception as e:
                logger.warning("Cache Parquet XML non valida (%s); fallback a lettura XML.", e)

        # Find first non-empty XML file for record tag & schema sampling
        sample_records: list[dict[str, Any]] = []
        sample_xml_bytes: list[int] = []
        sampled_file_size = 0

        for candidate in file_list:
            if not os.path.isfile(candidate) or os.path.getsize(candidate) == 0:
                continue
            cand_tag = self.detect_record_tag(candidate)
            bytes_acc: list[int] = []
            recs = list(
                self.iter_records(
                    candidate,
                    target_tag=cand_tag,
                    max_records=200,
                    _sample_byte_sizes=bytes_acc,
                )
            )
            if recs:
                sample_records = recs
                sample_xml_bytes = bytes_acc
                sampled_file_size = os.path.getsize(candidate)
                break

        if not sample_records:
            raise ValueError(f"Could not extract records from XML: {sample_file}")

        # Collect all seen field names and sample values
        field_samples: dict[str, list[Any]] = {}
        for rec in sample_records:
            for k, v in rec.items():
                if k not in field_samples:
                    field_samples[k] = []
                if v is not None and len(field_samples[k]) < 5 and v not in field_samples[k]:
                    field_samples[k].append(v)

        parsed_columns: list[ColumnMeta] = []
        for col_name, samples in field_samples.items():
            data_type = self._infer_field_type(col_name, samples)
            native_type = "DOUBLE" if data_type == DataType.NUMERIC else "VARCHAR"

            parsed_columns.append(
                ColumnMeta(
                    name=col_name,
                    data_type=data_type,
                    native_type=native_type,
                    sample_values=samples,
                )
            )

        # Estimate row count accurately from raw XML bytes of sampled elements
        if len(sample_records) < 200 and file_count == 1:
            estimated_rows: int | None = len(sample_records)
        elif sample_xml_bytes:
            avg_record_bytes = max(50.0, sum(sample_xml_bytes) / len(sample_xml_bytes))
            estimated_rows = max(len(sample_records), int(total_size / avg_record_bytes))
        elif sampled_file_size > 0:
            sample_bytes = sum(len(str(r).encode("utf-8")) for r in sample_records)
            avg_record_bytes = max(100.0, sample_bytes / len(sample_records))
            estimated_rows = int(total_size / avg_record_bytes)
        else:
            estimated_rows = None

        return DatasetSchema(
            source_path=source_path,
            source_format="xml",
            columns=parsed_columns,
            row_count_estimate=estimated_rows,
            total_size_bytes=total_size,
            file_count=file_count,
            table_identifier="xml_source",
        )

    def _infer_field_type(self, name: str, samples: list[Any]) -> DataType:
        name_upper = name.upper()
        if any(kw in name_upper for kw in ("DATA_", "_DATA")):
            return DataType.DATE
        if any(kw in name_upper for kw in _XML_ID_COL_HINTS):
            return DataType.CATEGORICAL if any(kw in name_upper for kw in ("COD_",)) else DataType.TEXT
        if any(kw in name_upper for kw in ("REGIONE", "DES_TIPO", "TIPO_")):
            return DataType.CATEGORICAL

        def _is_clean_number(val: Any) -> bool:
            if isinstance(val, bool):
                return False
            if isinstance(val, (int, float)):
                return val == val and abs(val) != float("inf")
            s = str(val).strip()
            if not s:
                return False
            # Reject leading-zero identifiers (CAP '00100', P.IVA '01234567890')
            if len(s) > 1 and s.startswith("0") and not s.startswith(("0.", "0,")):
                return False
            try:
                num = float(s.replace(",", "."))
                return num == num and abs(num) != float("inf")
            except ValueError:
                return False

        if any(kw in name_upper for kw in ("IMPORTO", "NUM_", "TOTALE", "ELEMENTO_DI_AIUTO", "ANNO")):
            if not samples or all(_is_clean_number(s) for s in samples):
                return DataType.NUMERIC
            return DataType.TEXT

        if samples and all(_is_clean_number(s) for s in samples):
            return DataType.NUMERIC

        return DataType.TEXT

    def convert_to_parquet_streaming(
        self,
        files: list[str],
        output_dir: Path | None = None,
        chunk_size: int = 50000,
        progress_callback: Callable[[float, int, int], None] | None = None,
        max_workers: int | None = None,
    ) -> Path:
        """Convert XML files to partitioned Parquet files in streaming batches."""
        if not files:
            raise ValueError("Nessun file XML fornito per l'indicizzazione.")

        if output_dir is None:
            output_dir = self.get_cache_path(files)

        output_dir.mkdir(parents=True, exist_ok=True)
        total_bytes = sum(os.path.getsize(f) for f in files)
        processed_bytes = 0
        total_rows_converted = 0

        # Detect record tag from the first non-empty file
        target_tag = self.record_tag
        if not target_tag:
            for candidate in files:
                if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                    cand_tag = self.detect_record_tag(candidate)
                    # Confirm at least 1 record if possible
                    if any(self.iter_records(candidate, target_tag=cand_tag, max_records=1)):
                        target_tag = cand_tag
                        break
            if not target_tag:
                target_tag = self.detect_record_tag(files[0])

        common_root = safe_commonpath(files, "") if len(files) > 1 else ""
        if common_root and os.path.isfile(common_root):
            common_root = os.path.dirname(common_root)

        def _label_for(fp: str) -> str:
            if common_root and len(files) > 1:
                with contextlib.suppress(ValueError):
                    rel = os.path.relpath(fp, common_root)
                    if os.sep in rel or "/" in rel:
                        return rel.replace("\\", "/")
            return os.path.basename(fp)

        output_dir_str = str(output_dir)

        # Worker count constrained by cores and RAM (~1.5GB per worker)
        if max_workers is None:
            cpu_total = os.cpu_count() or 4
            try:
                import psutil

                avail_ram_gb = psutil.virtual_memory().available / (1024 ** 3)
                ram_workers = max(1, int(avail_ram_gb / 1.5))
                max_workers = min(max(1, cpu_total - 2), ram_workers)
            except Exception:
                max_workers = max(1, cpu_total - 2)

        def _write_manifest(rows_total: int) -> None:
            manifest_tmp = output_dir / "manifest.json.tmp"
            manifest_final = output_dir / "manifest.json"
            payload = {
                "completed": True,
                "total_files": len(files),
                "total_rows": rows_total,
                "record_tag": target_tag,
            }
            manifest_tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(manifest_tmp, manifest_final)

        def _clear_partial_parts() -> None:
            for item in output_dir.glob("*.parquet*"):
                with contextlib.suppress(OSError):
                    item.unlink(missing_ok=True)
            manifest = output_dir / "manifest.json"
            with contextlib.suppress(OSError):
                manifest.unlink(missing_ok=True)

        # Clean stale chunks from interrupted previous runs before starting
        _clear_partial_parts()

        # Sequential path (single file or 1 worker): stream batch progress when len(files) == 1
        if len(files) == 1 or max_workers <= 1:
            for file_idx, fpath in enumerate(files):
                label = _label_for(fpath)
                if len(files) == 1 and progress_callback:
                    file_size = os.path.getsize(fpath)

                    def _on_batch(rows_so_far: int, _fs: int = file_size) -> None:
                        est_frac = min(0.95, 0.05 + (rows_so_far / max(1, rows_so_far + chunk_size)))
                        progress_callback(est_frac, int(_fs * est_frac), rows_so_far)

                    file_size, rows = _convert_single_xml_worker(
                        fpath, file_idx, output_dir_str, target_tag, chunk_size, label, _on_batch
                    )
                else:
                    file_size, rows = _convert_single_xml_worker(
                        fpath, file_idx, output_dir_str, target_tag, chunk_size, label
                    )
                processed_bytes += file_size
                total_rows_converted += rows
                if progress_callback:
                    frac = min(1.0, processed_bytes / total_bytes) if total_bytes > 0 else 1.0
                    progress_callback(frac, processed_bytes, total_rows_converted)
            _write_manifest(total_rows_converted)
            return output_dir

        # Multi-process parallel conversion across workers using 'spawn' for multi-thread safety
        try:
            mp_ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp_ctx) as executor:
                futures = {
                    executor.submit(
                        _convert_single_xml_worker,
                        fpath,
                        file_idx,
                        output_dir_str,
                        target_tag,
                        chunk_size,
                        _label_for(fpath),
                    ): fpath
                    for file_idx, fpath in enumerate(files)
                }

                for future in as_completed(futures):
                    file_size, rows = future.result()
                    processed_bytes += file_size
                    total_rows_converted += rows
                    if progress_callback:
                        frac = min(1.0, processed_bytes / total_bytes) if total_bytes > 0 else 1.0
                        progress_callback(frac, processed_bytes, total_rows_converted)

        except (BrokenProcessPool, OSError, PermissionError, RuntimeError) as e:
            logger.warning("Pool multi-processo XML non disponibile (%s); fallback sequenziale.", e)
            _clear_partial_parts()
            processed_bytes = 0
            total_rows_converted = 0
            for file_idx, fpath in enumerate(files):
                file_size, rows = _convert_single_xml_worker(
                    fpath, file_idx, output_dir_str, target_tag, chunk_size, _label_for(fpath)
                )
                processed_bytes += file_size
                total_rows_converted += rows
                if progress_callback:
                    frac = min(1.0, processed_bytes / total_bytes) if total_bytes > 0 else 1.0
                    progress_callback(frac, processed_bytes, total_rows_converted)

        _write_manifest(total_rows_converted)
        return output_dir

    def _write_parquet_batch(
        self,
        batch: list[dict[str, Any]],
        output_dir: Path,
        file_idx: int,
        part_idx: int,
    ) -> None:
        """Write a batch of dict records atomically as a Parquet file using PyArrow."""
        try:
            table = pa.Table.from_pylist(batch)
        except (pa.ArrowTypeError, pa.ArrowInvalid):
            # Normalize conflicting mixed-type columns to string rather than failing batch
            all_keys = list(dict.fromkeys(k for rec in batch for k in rec))
            normalized_cols: dict[str, list[Any]] = {}
            for k in all_keys:
                vals = [rec.get(k) for rec in batch]
                types_seen = {type(v) for v in vals if v is not None}
                if len(types_seen) > 1 and not types_seen.issubset({int, float}):
                    vals = [None if v is None else str(v) for v in vals]
                normalized_cols[k] = vals
            table = pa.table(normalized_cols)

        # Replace pa.null() fields with pa.string() to avoid schema drift across batches
        target_fields = [
            pa.field(field.name, pa.string()) if pa.types.is_null(field.type) else field
            for field in table.schema
        ]
        if any(pa.types.is_null(f.type) for f in table.schema):
            table = table.cast(pa.schema(target_fields))

        out_file = output_dir / f"part_{file_idx:04d}_{part_idx:04d}.parquet"
        tmp_file = output_dir / f"part_{file_idx:04d}_{part_idx:04d}.parquet.tmp"
        pq.write_table(table, tmp_file, compression="zstd")
        os.replace(tmp_file, out_file)


def _convert_single_xml_worker(
    fpath: str,
    file_idx: int,
    output_dir_str: str,
    target_tag: str,
    chunk_size: int = 50000,
    source_label: str | None = None,
    batch_callback: Callable[[int], None] | None = None,
) -> tuple[int, int]:
    """
    Independent worker function for multi-process XML-to-Parquet conversion.
    Parses a single XML file in streaming fashion and writes Parquet parts atomically.
    Returns: (file_size_bytes, total_rows_converted)
    """
    adapter = XmlAdapter()
    output_dir = Path(output_dir_str)
    file_size = os.path.getsize(fpath)
    total_rows = 0
    part_idx = 0
    batch: list[dict[str, Any]] = []

    for record in adapter.iter_records(fpath, target_tag=target_tag, source_label=source_label):
        batch.append(record)
        if len(batch) >= chunk_size:
            adapter._write_parquet_batch(batch, output_dir, file_idx, part_idx)
            total_rows += len(batch)
            batch = []
            part_idx += 1
            if batch_callback:
                batch_callback(total_rows)

    if batch:
        adapter._write_parquet_batch(batch, output_dir, file_idx, part_idx)
        total_rows += len(batch)
        if batch_callback:
            batch_callback(total_rows)

    return file_size, total_rows
