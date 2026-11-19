"""Comprehensive regression tests covering audit fixes across Core, Engine, Adapters, UI, and Build."""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from lxml import etree
from streamlit.testing.v1 import AppTest

from build_executable import sync_version_from_git_or_env
from src.adapters.csv_adapter import CsvAdapter
from src.adapters.detector import DatasetDetector
from src.adapters.parquet_adapter import ParquetAdapter
from src.adapters.xml_adapter import XmlAdapter
from src.core.models import (
    AggregationFunc,
    AggregationRule,
    BooleanOperator,
    ColumnMeta,
    DataType,
    FilterOperator,
    FilterRule,
    QuerySpec,
)
from src.core.paths import clear_cache, get_app_cache_dir, get_parquet_cache_dir, get_spill_dir
from src.engine.duckdb_engine import DuckDBEngine
from src.engine.query_builder import QueryBuilder


def test_c1_active_query_cache_materialization_and_pagination(tmp_path: Path):
    """C1: Unfiltered page 2 must NOT reuse stale filtered _active_query_cache, and fresh pagination must succeed."""
    csv_file = tmp_path / "c1_data.csv"
    rows = "\n".join(f"{i},{'Roma' if i % 2 == 0 else 'Milano'},{i * 10}" for i in range(1, 21))
    csv_file.write_text("id,citta,valore\n" + rows + "\n", encoding="utf-8")

    engine = DuckDBEngine(temp_dir=str(tmp_path / "spill"))
    try:
        engine.connect_dataset(str(csv_file))

        # 1. Execute a filtered query (materializes filtered _active_query_cache)
        filtered_spec = QuerySpec(
            filters=[FilterRule(column="citta", operator=FilterOperator.EQUALS, value="Roma")],
            limit=5,
            offset=0,
        )
        filtered_res = engine.execute_query(filtered_spec)
        assert filtered_res.total_matching_rows == 10
        assert all(row[1] == "Roma" for row in filtered_res.rows)

        # 2. Switch to unfiltered page 1 with limit=5 (previously skipped cache rebuild because filter_fp == "empty")
        unfiltered_p1 = QuerySpec(limit=5, offset=0)
        res_p1 = engine.execute_query(unfiltered_p1)
        assert res_p1.total_matching_rows == 20
        assert len(res_p1.rows) == 5

        # 3. Unfiltered page 2 MUST return rows 6..10 including Milano, not filtered Roma rows!
        unfiltered_p2 = QuerySpec(limit=5, offset=5)
        res_p2 = engine.execute_query(unfiltered_p2)
        assert res_p2.total_matching_rows == 20
        assert len(res_p2.rows) == 5
        ids_p1 = {row[0] for row in res_p1.rows}
        ids_p2 = {row[0] for row in res_p2.rows}
        assert ids_p1.isdisjoint(ids_p2)
        assert any(row[1] == "Milano" for row in res_p2.rows)
    finally:
        engine.close()


def test_c1_fresh_unfiltered_pagination_no_stale_error(tmp_path: Path):
    """C1: Starting directly with unfiltered offset > 0 works without requiring prior materialized cache."""
    csv_file = tmp_path / "c1_fresh.csv"
    rows = "\n".join(f"{i},item_{i}" for i in range(1, 16))
    csv_file.write_text("id,nome\n" + rows + "\n", encoding="utf-8")

    engine = DuckDBEngine(temp_dir=str(tmp_path / "spill"))
    try:
        engine.connect_dataset(str(csv_file))
        res_p2 = engine.execute_query(QuerySpec(limit=5, offset=5))
        assert res_p2.total_matching_rows == 15
        assert len(res_p2.rows) == 5
    finally:
        engine.close()


def _apptest_clear_all_filters():
    import streamlit as st

    from src.core.models import ColumnMeta, DatasetSchema, DataType
    from src.ui.components.filter_battery import render_filter_battery

    if "initialized" not in st.session_state:
        st.session_state["initialized"] = True
        st.session_state["input_global_search"] = "Roma"
        st.session_state["global_search_val"] = "Roma"
        st.session_state["filter_groups_state"] = [
            {
                "id": "grp_1",
                "logic": "AND",
                "entries": [
                    {
                        "id": "e1",
                        "column": "citta",
                        "operator": "CONTAINS",
                        "value": "Roma",
                        "value_to": "",
                        "term_logic": "OR",
                    }
                ],
            }
        ]

    schema = DatasetSchema(
        source_path="dummy.csv",
        source_format="csv",
        columns=[
            ColumnMeta(name="citta", data_type=DataType.TEXT, native_type="VARCHAR"),
            ColumnMeta(name="importo", data_type=DataType.NUMERIC, native_type="DOUBLE"),
        ],
    )
    render_filter_battery(schema, None)  # type: ignore[arg-type]


def test_c3_clear_all_filters_button_apptest():
    """C3: Clicking '🧹 Rimuovi Tutti' clears state cleanly via on_click without StreamlitWidgetAlreadyInstantiatedError."""
    at = AppTest.from_function(_apptest_clear_all_filters)
    at.run()
    assert not at.exception
    assert at.text_input(key="input_global_search").value == "Roma"

    clear_btn = [b for b in at.button if "Rimuovi Tutti" in b.label][0]
    clear_btn.click().run()
    assert not at.exception
    assert at.text_input(key="input_global_search").value == ""
    assert len(at.session_state["filter_groups_state"][0]["entries"]) == 0


def test_c4_dataset_selector_switches_and_stays_on_b(tmp_path: Path):
    """C4: Switching dataset A -> B via sidebar text input + 'Carica Dataset' must stay on B."""
    csv_a = tmp_path / "dataset_a.csv"
    csv_b = tmp_path / "dataset_b.csv"
    csv_a.write_text("col_a,val_a\n1,alpha\n2,beta\n", encoding="utf-8")
    csv_b.write_text("col_b,val_b\n10,gamma\n20,delta\n", encoding="utf-8")

    def _app():
        import streamlit as st

        from src.engine.duckdb_engine import DuckDBEngine
        from src.ui.components.dataset_selector import render_dataset_selector

        if "eng" not in st.session_state:
            st.session_state["eng"] = DuckDBEngine()
        render_dataset_selector(st.session_state["eng"])

    at = AppTest.from_function(_app)
    at.run()
    assert not at.exception

    # Load A
    at.sidebar.text_input[0].set_value(str(csv_a))
    load_btn = [b for b in at.sidebar.button if b.label == "Carica Dataset"][0]
    load_btn.click().run()
    assert not at.exception
    assert at.session_state["active_dataset_path"] == str(csv_a)
    assert at.session_state["schema"].column_names == ["col_a", "val_a"]

    # Switch to B and verify it does NOT revert to A
    at.sidebar.text_input[0].set_value(str(csv_b))
    load_btn = [b for b in at.sidebar.button if b.label == "Carica Dataset"][0]
    load_btn.click().run()
    assert not at.exception
    assert at.session_state["active_dataset_path"] == str(csv_b)
    assert at.session_state["schema"].column_names == ["col_b", "val_b"]


def _apptest_distinct_with_filter_groups(csv_path: str):
    from src.core.models import BooleanOperator, FilterGroup, FilterOperator, FilterRule
    from src.engine.duckdb_engine import DuckDBEngine
    from src.ui.components.aggregations import render_aggregations

    eng = DuckDBEngine()
    try:
        schema = eng.connect_dataset(csv_path)
        grp = FilterGroup(
            logic=BooleanOperator.AND,
            rules=[FilterRule(column="conteggio", operator=FilterOperator.EQUALS, value="A")],
        )
        render_aggregations(
            schema=schema,
            engine=eng,
            filters=[],
            global_search=None,
            global_search_cols=None,
            filter_groups=[grp],
        )
    finally:
        eng.close()


def test_c5_aggregations_unique_alias_avg_min_max_and_distinct_filter_groups(tmp_path: Path):
    """C5: Distinct tab preserves filter_groups, _unique_alias avoids collisions, and AVG/MIN/MAX execute cleanly."""
    from src.ui.components.aggregations import _unique_alias

    used = {"conteggio", "frequenza"}
    assert _unique_alias("conteggio", used) == "conteggio_agg"
    assert _unique_alias("conteggio", used) == "conteggio_agg2"
    assert _unique_alias("frequenza", used) == "frequenza_agg"

    csv_file = tmp_path / "agg.csv"
    csv_file.write_text("conteggio,importo\nA,10.0\nA,30.0\nB,50.0\n", encoding="utf-8")

    engine = DuckDBEngine(temp_dir=str(tmp_path / "spill"))
    try:
        engine.connect_dataset(str(csv_file))
        spec = QuerySpec(
            group_by_columns=["conteggio"],
            aggregations=[
                AggregationRule(column="*", func=AggregationFunc.COUNT, alias=_unique_alias("conteggio", {"conteggio"})),
                AggregationRule(column="importo", func=AggregationFunc.AVG, alias="media_importo"),
                AggregationRule(column="importo", func=AggregationFunc.MIN, alias="min_importo"),
                AggregationRule(column="importo", func=AggregationFunc.MAX, alias="max_importo"),
            ],
        )
        res = engine.execute_query(spec, use_cache=False)
        assert res.columns == ["conteggio", "conteggio_agg", "media_importo", "min_importo", "max_importo"]
        by_key = {row[0]: row[1:] for row in res.rows}
        assert by_key["A"] == [2, 20.0, 10.0, 30.0]
        assert by_key["B"] == [1, 50.0, 50.0, 50.0]
    finally:
        engine.close()

    # Verify Distinct tab passes filter_groups through real AppTest + DuckDB query
    at = AppTest.from_function(_apptest_distinct_with_filter_groups, kwargs={"csv_path": str(csv_file)})
    at.run()
    assert not at.exception
    dist_btn = [b for b in at.button if "Mostra Valori Distinti" in b.label][0]
    dist_btn.click().run()
    assert not at.exception
    dist_df = at.session_state["last_distinct_df"]
    assert list(dist_df.columns) == ["conteggio", "frequenza"]
    assert list(dist_df["conteggio"]) == ["A"]
    assert list(dist_df["frequenza"]) == [2]


def test_c7_parquet_nested_types_and_column_meta_numeric_guard(tmp_path: Path):
    """C7: Parquet LIST/STRUCT/MAP inspect without ArrowNotImplementedError and has_native_numeric_type rejects composites."""
    pq_file = tmp_path / "nested.parquet"
    table = pa.table({
        "id": pa.array([1, 2], type=pa.int64()),
        "nome": pa.array(["x", "y"], type=pa.string()),
        "tags": pa.array([["a", "b"], ["c"]], type=pa.list_(pa.string())),
        "meta": pa.array([{"k": 1}, {"k": 2}], type=pa.struct([("k", pa.int64())])),
        "kv": pa.array([[("m", 10)], [("n", 20)]], type=pa.map_(pa.string(), pa.int64())),
    })
    pq.write_table(table, pq_file)

    adapter = ParquetAdapter()
    conn = duckdb.connect(":memory:")
    try:
        schema = adapter.inspect_schema(str(pq_file), conn)
        by_name = {c.name: c for c in schema.columns}
        assert by_name["id"].data_type == DataType.NUMERIC
        assert by_name["tags"].data_type == DataType.TEXT
        assert by_name["meta"].data_type == DataType.TEXT
        assert by_name["kv"].data_type == DataType.TEXT
        assert by_name["tags"].has_native_numeric_type() is False
        assert by_name["meta"].has_native_numeric_type() is False
        assert by_name["kv"].has_native_numeric_type() is False
        assert by_name["id"].has_native_numeric_type() is True
    finally:
        conn.close()

    assert ColumnMeta(name="arr", data_type=DataType.NUMERIC, native_type="INTEGER[]").has_native_numeric_type() is False
    assert ColumnMeta(name="st", data_type=DataType.NUMERIC, native_type="STRUCT(a INT)").has_native_numeric_type() is False
    assert ColumnMeta(name="dec", data_type=DataType.NUMERIC, native_type="DECIMAL(10, 2)").has_native_numeric_type() is True


def test_c8_xml_option_b_hardening_and_resilience(tmp_path: Path):
    """C8 Option B: comments/PIs, XMLSyntaxError propagation, 0/negative totals, comma decimals, wrapper, manifest, FILE_SOURCE, row estimate."""
    xml_comments = tmp_path / "comments.xml"
    xml_comments.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<!-- top comment -->
<?top_pi hello?>
<LISTA_AIUTI>
  <!-- pre-record comment -->
  <WRAPPER>
    <AIUTO>
      <!-- inside record comment -->
      <?inside_pi test?>
      <COR>C1</COR>
      <COMPONENTI_AIUTO>
        <COMPONENTE_AIUTO>
          <STRUMENTI_AIUTO>
            <STRUMENTO_AIUTO>
              <IMPORTO_NOMINALE>0,00</IMPORTO_NOMINALE>
              <ELEMENTO_DI_AIUTO>-500,25</ELEMENTO_DI_AIUTO>
              <SETTORE_ATTIVITA>A.01</SETTORE_ATTIVITA>
            </STRUMENTO_AIUTO>
            <STRUMENTO_AIUTO>
              <SETTORE_ATTIVITA>B.02</SETTORE_ATTIVITA>
            </STRUMENTO_AIUTO>
          </STRUMENTI_AIUTO>
        </COMPONENTE_AIUTO>
      </COMPONENTI_AIUTO>
    </AIUTO>
    <AIUTO>
      <COR>C2</COR>
    </AIUTO>
  </WRAPPER>
</LISTA_AIUTI>
""",
        encoding="utf-8",
    )

    adapter = XmlAdapter(cache_dir=tmp_path / "xml_cache")
    tag = adapter.detect_record_tag(str(xml_comments))
    assert tag == "AIUTO"

    recs = list(adapter.iter_records(str(xml_comments), target_tag=tag))
    assert len(recs) == 2
    assert recs[0]["COR"] == "C1"
    assert recs[0]["IMPORTO_NOMINALE_TOTALE"] == 0.0
    assert recs[0]["ELEMENTO_DI_AIUTO_TOTALE"] == -500.25
    assert recs[0]["SETTORE_ATTIVITA"] == "A.01"  # sub_tag not in row preserves first seen

    # Truncated malformed XML must raise XMLSyntaxError instead of silent truncation
    bad_xml = tmp_path / "bad.xml"
    bad_xml.write_text("<ROOT><AIUTO><COR>1</COR></AIUTO><AIUTO><COR>unclosed", encoding="utf-8")
    with pytest.raises(etree.XMLSyntaxError):
        list(adapter.iter_records(str(bad_xml), target_tag="AIUTO"))

    # Nested directory streaming conversion -> manifest.json + relative FILE_SOURCE
    sub_a = tmp_path / "xml_tree" / "2023"
    sub_b = tmp_path / "xml_tree" / "2024"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    f1 = sub_a / "part.xml"
    f2 = sub_b / "part.xml"
    f1.write_text("<R><ITEM><ID>1</ID></ITEM></R>", encoding="utf-8")
    f2.write_text("<R><ITEM><ID>2</ID></ITEM></R>", encoding="utf-8")

    out_dir = adapter.convert_to_parquet_streaming([str(f1), str(f2)], max_workers=1)
    assert (out_dir / "manifest.json").exists()
    table = pq.read_table([str(p) for p in sorted(out_dir.glob("*.parquet"))])
    assert sorted(table.column("FILE_SOURCE").to_pylist()) == ["2023/part.xml", "2024/part.xml"]

    # Row estimation stays positive and reasonable from byte measurement
    multi_xml = tmp_path / "many.xml"
    items = "".join(f"<ITEM><ID>{i}</ID><NOME>Record_{i}</NOME></ITEM>" for i in range(250))
    multi_xml.write_text(f"<ROOT>{items}</ROOT>", encoding="utf-8")
    conn = duckdb.connect(":memory:")
    try:
        est_schema = XmlAdapter(record_tag="ITEM", cache_dir=tmp_path / "c2").inspect_schema(str(multi_xml), conn)
        assert est_schema.row_count_estimate is not None
        assert 200 <= est_schema.row_count_estimate <= 320
    finally:
        conn.close()


def test_c10_dataset_detector_priority_pruning_symlink_and_mtime(tmp_path: Path):
    """C10: Priority ignores README.txt, prunes .cache/__MACOSX, skips broken symlinks, and refreshes on subdir additions."""
    ds_dir = tmp_path / "ds"
    sub_dir = ds_dir / "nested"
    sub_dir.mkdir(parents=True)
    (ds_dir / "README.txt").write_text("docs only\n", encoding="utf-8")
    (ds_dir / ".cache").mkdir()
    (ds_dir / ".cache" / "ignored.csv").write_text("x\n1\n", encoding="utf-8")
    (ds_dir / "__MACOSX").mkdir()
    (ds_dir / "__MACOSX" / "._garbage.csv").write_text("x\n1\n", encoding="utf-8")

    # Broken symlink must not crash
    broken = ds_dir / "broken.parquet"
    os.symlink("/nonexistent/target/file.parquet", broken)

    pq_file = sub_dir / "data1.parquet"
    pq.write_table(pa.table({"id": [1, 2]}), pq_file)

    DatasetDetector._cache.clear()
    info1 = DatasetDetector.analyze_path(str(ds_dir))
    assert info1["format"] == "parquet"
    assert info1["files"] == [str(pq_file)]

    # Adding another file inside existing subdir must invalidate mtime cache
    pq_file2 = sub_dir / "data2.parquet"
    pq.write_table(pa.table({"id": [3, 4]}), pq_file2)
    info2 = DatasetDetector.analyze_path(str(ds_dir))
    assert info2["file_count"] == 2
    assert set(info2["files"]) == {str(pq_file), str(pq_file2)}


def test_c11_clear_cache_preserves_active_spill_and_server_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """C11: clear_cache preserves active spill dirs and server.log, stays in configured dir, and returns freed bytes."""
    custom_root = tmp_path / "d'amore_cache"
    monkeypatch.setenv("GRABBER_CACHE_DIR", str(custom_root))

    app_dir = get_app_cache_dir()
    assert app_dir == custom_root.resolve()
    pq_dir = get_parquet_cache_dir()
    spill_root = get_spill_dir()

    server_log = app_dir / "server.log"
    server_log.write_text("important log line\n" * 10, encoding="utf-8")
    cached_blob = pq_dir / "old_ds" / "part_0.parquet"
    cached_blob.parent.mkdir(parents=True, exist_ok=True)
    cached_blob.write_bytes(b"X" * 4096)

    active_spill = spill_root / "instance_active"
    active_spill.mkdir(parents=True, exist_ok=True)
    active_file = active_spill / "temp_spill.tmp"
    active_file.write_bytes(b"A" * 512)

    stale_spill = spill_root / "instance_stale"
    stale_spill.mkdir(parents=True, exist_ok=True)
    (stale_spill / "stale.tmp").write_bytes(b"S" * 2048)

    freed = clear_cache(preserve_spill_dirs={active_spill})
    assert freed == 4096 + 2048
    assert server_log.exists()
    assert active_file.exists()
    assert not cached_blob.exists()
    assert not stale_spill.exists()


def test_sql_builder_and_engine_correctness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify DATE, BOOLEAN, 64-bit BIGINT, LIKE escaping, RE2 check, global search AND, IN_LIST summary, apostrophe cache path, index metadata, and stale cache invalidation."""
    # Apostrophe in GRABBER_CACHE_DIR
    apostrophe_cache = tmp_path / "cache_d'impresa"
    monkeypatch.setenv("GRABBER_CACHE_DIR", str(apostrophe_cache))

    # 1. RE2 lookaround & backreference rejection
    assert QueryBuilder.is_valid_duckdb_regex(r"^Roma_\d+$") is True
    assert QueryBuilder.is_valid_duckdb_regex(r"(?=lookahead)foo") is False
    assert QueryBuilder.is_valid_duckdb_regex(r"(foo)\1") is False

    # 2. IN_LIST summary and empty filter_groups fallback + fingerprint None vs "None"
    spec_in = QuerySpec(
        filters=[FilterRule(column="citta", operator=FilterOperator.IN_LIST, value=["Roma", "Milano"])],
        filter_groups=[],
    )
    summary = QueryBuilder.build_human_readable_filter_summary(spec_in)
    assert summary is not None and "Roma, Milano" in summary

    schema_cols = [
        ColumnMeta(name="d", data_type=DataType.DATE, native_type="DATE"),
        ColumnMeta(name="flag", data_type=DataType.BOOLEAN, native_type="BOOLEAN"),
        ColumnMeta(name="big_id", data_type=DataType.NUMERIC, native_type="BIGINT"),
        ColumnMeta(name="citta", data_type=DataType.TEXT, native_type="VARCHAR"),
        ColumnMeta(name="anno", data_type=DataType.NUMERIC, native_type="BIGINT"),
    ]
    where_fallback = QueryBuilder.build_where_clause(spec_in, schema_cols)
    assert '"citta"' in where_fallback
    assert "IN ('Roma', 'Milano')" in where_fallback

    fp_none = QuerySpec(filters=[FilterRule(column="citta", operator=FilterOperator.EQUALS, value=None)]).get_filter_fingerprint()
    fp_str_none = QuerySpec(filters=[FilterRule(column="citta", operator=FilterOperator.EQUALS, value="None")]).get_filter_fingerprint()
    assert fp_none != fp_str_none

    # 3. 64-bit BIGINT precision preserved (no float rounding)
    big_spec = QuerySpec(filters=[FilterRule(column="big_id", operator=FilterOperator.EQUALS, value=9007199254740993)])
    big_where = QueryBuilder.build_where_clause(big_spec, schema_cols)
    assert "9007199254740993" in big_where

    # 4. LIKE metacharacter escaping with ESCAPE '\'
    like_spec = QuerySpec(filters=[FilterRule(column="citta", operator=FilterOperator.CONTAINS, value="100%_ok\\")])
    like_where = QueryBuilder.build_where_clause(like_spec, schema_cols)
    assert "100\\%\\_ok\\\\" in like_where
    assert "ESCAPE '\\'" in like_where

    # 5. Live DuckDB queries for DATE BETWEEN, BOOLEAN IN_LIST/EQUALS, global search AND across numeric+text, CSV index metadata, and source change invalidation
    csv_file = tmp_path / "sql_all.csv"
    lines = ["d,flag,big_id,citta,anno"]
    for idx in range(15):
        city = "Roma" if idx < 8 else "Milano"
        year = 2024 if idx % 2 == 0 else 2023
        flag = "true" if idx % 3 == 0 else "false"
        day = f"2024-01-{idx + 1:02d}"
        big = 9007199254740993 if idx == 0 else 1000 + idx
        lines.append(f"{day},{flag},{big},{city},{year}")
    csv_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    engine = DuckDBEngine(temp_dir=str(tmp_path / "spill"))
    try:
        engine.connect_dataset(str(csv_file))

        # DATE BETWEEN
        date_res = engine.execute_query(
            QuerySpec(
                filters=[
                    FilterRule(column="d", operator=FilterOperator.BETWEEN, value="2024-01-03", value_to="2024-01-05")
                ]
            ),
            use_cache=False,
        )
        assert date_res.total_matching_rows == 3

        # BOOLEAN EQUALS + IN_LIST
        bool_res = engine.execute_query(
            QuerySpec(filters=[FilterRule(column="flag", operator=FilterOperator.EQUALS, value=True)]),
            use_cache=False,
        )
        assert bool_res.total_matching_rows == 5

        bool_in_res = engine.execute_query(
            QuerySpec(filters=[FilterRule(column="flag", operator=FilterOperator.IN_LIST, value=[False])]),
            use_cache=False,
        )
        assert bool_in_res.total_matching_rows == 10

        # Exact 64-bit BIGINT lookup
        big_res = engine.execute_query(
            QuerySpec(filters=[FilterRule(column="big_id", operator=FilterOperator.EQUALS, value="9007199254740993")]),
            use_cache=False,
        )
        assert big_res.total_matching_rows == 1

        # Cross-column global search AND ("Roma, 2024" across text 'citta' and numeric 'anno')
        gs_res = engine.execute_query(
            QuerySpec(
                global_search="Roma, 2024",
                global_search_columns=["citta", "anno"],
                global_search_logic=BooleanOperator.AND,
            ),
            use_cache=False,
        )
        assert gs_res.total_matching_rows == 4  # idx 0, 2, 4, 6

        # Index CSV into Parquet with apostrophe cache dir & verify schema metadata preserved
        engine.index_csv_dataset()
        indexed_schema = engine.current_schema
        assert indexed_schema is not None
        by_col = {c.name: c for c in indexed_schema.columns}
        assert by_col["flag"].data_type == DataType.BOOLEAN
        assert len(by_col["citta"].sample_values) > 0
        assert engine.execute_query(QuerySpec()).total_matching_rows == 15

        # Edit CSV file -> cache key must change so reconnect does NOT serve stale Parquet cache
        lines.append("2024-02-01,true,5555,Napoli,2024")
        csv_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Bump mtime cleanly to avoid 1-second FS granularity issues
        stat = csv_file.stat()
        os.utime(csv_file, ns=(stat.st_atime_ns + 5_000_000, stat.st_mtime_ns + 5_000_000))
        engine.connect_dataset(str(csv_file))
        fresh_res = engine.execute_query(QuerySpec())
        assert fresh_res.total_matching_rows == 16
    finally:
        engine.close()

    # Check CsvAdapter leading-zero numeric preservation
    lz_csv = tmp_path / "leading_zero.csv"
    lz_csv.write_text("cap,val\n00123,10\n00456,20\n", encoding="utf-8")
    lz_conn = duckdb.connect(":memory:")
    try:
        lz_schema = CsvAdapter(cache_dir=tmp_path / "c").inspect_schema(str(lz_csv), lz_conn)
        cap_col = [c for c in lz_schema.columns if c.name == "cap"][0]
        assert cap_col.data_type == DataType.TEXT
    finally:
        lz_conn.close()

    # Check index_xml_dataset refreshes schema & invalidates query cache
    xml_ds = tmp_path / "xml_idx.xml"
    xml_items = "".join(f"<ITEM><COD>A{i}</COD><ANNO>2024</ANNO></ITEM>" for i in range(12))
    xml_ds.write_text(f"<ROOT>{xml_items}</ROOT>", encoding="utf-8")
    xml_eng = DuckDBEngine(temp_dir=str(tmp_path / "spill_xml"))
    try:
        pre_schema = xml_eng.connect_dataset(str(xml_ds))
        assert pre_schema.source_format == "xml"
        xml_eng.index_xml_dataset()
        post_schema = xml_eng.current_schema
        assert post_schema is not None
        assert post_schema.row_count_estimate == 12
        xml_res = xml_eng.execute_query(QuerySpec())
        assert xml_res.total_matching_rows == 12
    finally:
        xml_eng.close()


def test_build_executable_ignores_branch_ref_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """sync_version_from_git_or_env must ignore GITHUB_REF_NAME='main' when building from a branch."""
    ver_dir = tmp_path / "src" / "core"
    ver_dir.mkdir(parents=True)
    ver_file = ver_dir / "version.py"
    ver_file.write_text('__version__ = "1.5.5"\n', encoding="utf-8")

    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")

    sync_version_from_git_or_env(tmp_path)
    assert '__version__ = "1.5.5"' in ver_file.read_text(encoding="utf-8")

    # Valid release tag MUST update version.py
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v2.1.0")
    monkeypatch.setenv("GITHUB_REF_NAME", "v2.1.0")
    sync_version_from_git_or_env(tmp_path)
    assert '__version__ = "2.1.0"' in ver_file.read_text(encoding="utf-8")
