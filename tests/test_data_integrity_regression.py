"""
Regression tests for data-integrity bugs in CSV ingestion and filtering:

- rows silently dropped by DuckDB `ignore_errors=true` when a value does not match the sniffed type
- leading zeros lost in identifier columns (P.IVA, CAP...) when zero-padded values appear late in the file
- Italian-formatted numbers ('1.234,56', '1.000.000') rejected or misparsed in filters
- invalid filter values silently ignored
- MIN/MAX on numbers stored as text compared alphabetically
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from src.adapters.type_utils import extract_csv_conversion_error_column, is_code_like_column
from src.core.models import (
    AggregationFunc,
    AggregationRule,
    ColumnMeta,
    DataType,
    FilterOperator,
    FilterRule,
    QuerySpec,
)
from src.engine.duckdb_engine import DuckDBEngine
from src.engine.query_builder import QueryBuilder

N_ROWS = 150_000
HIDDEN_N_ROWS = 300_000
HIDDEN_ROW = 123_457
HIDDEN_CODE = "01234567890"


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRABBER_CACHE_DIR", str(tmp_path / "cache"))


@pytest.fixture
def engine(tmp_path: Path):
    eng = DuckDBEngine(temp_dir=str(tmp_path / "spill"))
    yield eng
    eng.close()


def _write_csv(path: Path, header: list[str], rows) -> Path:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path


@pytest.fixture
def late_bad_values_csv(tmp_path: Path) -> Path:
    """'importo' looks numeric for the first 145k rows, then contains 'N/D' markers."""

    def rows():
        for i in range(N_ROWS):
            importo = "N/D" if i >= N_ROWS - 5_000 and i % 2 == 0 else f"{i}.5"
            yield [f"{i:011d}", importo, 2020]

    return _write_csv(tmp_path / "aiuti.csv", ["piva", "importo", "anno"], rows())


@pytest.fixture
def late_leading_zero_csv(tmp_path: Path) -> Path:
    """Zero-padded codes appear only far beyond DuckDB's sniffing sample."""

    def rows():
        for i in range(N_ROWS):
            code = f"{i % 1_000:05d}" if i >= N_ROWS - 1_000 else str(10_000 + i)
            yield [code, i]

    return _write_csv(tmp_path / "codes.csv", ["codice_x", "valore"], rows())


def test_no_rows_dropped_on_late_type_mismatch(engine: DuckDBEngine, late_bad_values_csv: Path, tmp_path: Path):
    engine.connect_dataset(str(late_bad_values_csv))

    assert engine.count_matching_rows(QuerySpec()) == N_ROWS
    page = engine.execute_query(QuerySpec(limit=10, offset=N_ROWS - 10))
    assert page.total_matching_rows == N_ROWS
    assert page.row_count == 10

    out = tmp_path / "export.csv"
    assert engine.export_query(QuerySpec(), str(out), "csv") == N_ROWS
    assert "importo" in engine.widened_columns

    # Numeric semantics preserved on the widened column: 'N/D' values are ignored, not fatal
    n_gt = engine.count_matching_rows(
        QuerySpec(filters=[FilterRule("importo", FilterOperator.GT, str(N_ROWS - 5_000))])
    )
    assert n_gt == 2_500
    agg = engine.execute_query(QuerySpec(aggregations=[AggregationRule("importo", AggregationFunc.MAX)]))
    assert agg.rows[0][0] == pytest.approx(N_ROWS - 1 + 0.5)


def test_parquet_index_keeps_all_rows(engine: DuckDBEngine, late_bad_values_csv: Path):
    engine.connect_dataset(str(late_bad_values_csv))
    engine.index_csv_dataset()
    assert engine._using_parquet_cache
    assert engine.count_matching_rows(QuerySpec()) == N_ROWS
    assert engine.count_matching_rows(QuerySpec(filters=[FilterRule("anno", FilterOperator.EQUALS, "2020")])) == N_ROWS


def test_identifier_leading_zeros_preserved(engine: DuckDBEngine, late_bad_values_csv: Path):
    schema = engine.connect_dataset(str(late_bad_values_csv))
    assert schema.get_column("piva").native_type == "VARCHAR"
    res = engine.execute_query(QuerySpec(filters=[FilterRule("piva", FilterOperator.EQUALS, "00000000042")]))
    assert res.total_matching_rows == 1


@pytest.fixture
def hidden_leading_zero_csv(tmp_path: Path) -> Path:
    """One zero-padded code, far from the file head and from every spread-sampling point.

    The column name is generic (not code-like), so only a check over *all* values can keep it text.
    """

    def rows():
        for i in range(HIDDEN_N_ROWS):
            code = HIDDEN_CODE if i == HIDDEN_ROW else str(10_000_000_000 + i)
            yield [code, f"Ditta {i}", i]

    return _write_csv(tmp_path / "fornitori.csv", ["id_fornitore", "denominazione", "valore"], rows())


def test_late_leading_zeros_detected_by_spread_sampling(engine: DuckDBEngine, late_leading_zero_csv: Path):
    schema = engine.connect_dataset(str(late_leading_zero_csv))
    assert schema.get_column("codice_x").native_type == "VARCHAR"
    res = engine.execute_query(QuerySpec(filters=[FilterRule("codice_x", FilterOperator.EQUALS, "00042")]))
    assert res.total_matching_rows == 1
    assert res.table.column("codice_x").to_pylist() == ["00042"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("PARTITA_IVA", True),
        ("piva", True),
        ("Codice Fiscale", True),
        ("COD_ATECO", True),
        ("cap", True),
        ("CODICE_ISTAT_COMUNE", True),
        ("importo", False),
        ("capitale_sociale", False),
        ("anno", False),
    ],
)
def test_is_code_like_column(name: str, expected: bool):
    assert is_code_like_column(name) is expected


def test_extract_conversion_error_column():
    msg = (
        'Conversion Error: CSV Error on Line: 145002\nOriginal Line: x,N/D\n'
        'Error when converting column "importo ""lordo""". Could not convert string "N/D" to \'DOUBLE\''
    )
    assert extract_csv_conversion_error_column(msg) == 'importo "lordo"'
    assert extract_csv_conversion_error_column("Binder Error: whatever") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1234.5", "1234.5"),
        ("1234,5", "1234.5"),
        ("1.234,56", "1234.56"),
        ("1,234.56", "1234.56"),
        ("1.000.000", "1000000"),
        ("1,000,000", "1000000"),
        ("€ 1.500,00", "1500.00"),
        ("abc", None),
        ("", None),
    ],
)
def test_normalize_numeric_text(raw: str, expected: str | None):
    assert QueryBuilder.normalize_numeric_text(raw) == expected


def test_italian_thousands_filter_is_applied():
    cols = [ColumnMeta("IMPORTO", DataType.NUMERIC, native_type="DOUBLE")]
    spec = QuerySpec(filters=[FilterRule("IMPORTO", FilterOperator.GTE, "1.000.000")])
    assert QueryBuilder.build_where_clause(spec, cols) == 'WHERE "IMPORTO" >= 1000000.0'
    assert QueryBuilder.collect_ignored_filters(spec, cols) == []


def test_invalid_filter_is_reported():
    cols = [ColumnMeta("IMPORTO", DataType.NUMERIC, native_type="DOUBLE")]
    spec = QuerySpec(filters=[FilterRule("IMPORTO", FilterOperator.GT, "abc")])
    assert QueryBuilder.build_where_clause(spec, cols) == ""
    ignored = QueryBuilder.collect_ignored_filters(spec, cols)
    assert len(ignored) == 1 and "IMPORTO" in ignored[0]


def test_min_max_numeric_text_compares_numerically():
    import duckdb

    cols = [ColumnMeta("v", DataType.NUMERIC, native_type="VARCHAR")]
    spec = QuerySpec(aggregations=[AggregationRule("v", AggregationFunc.MAX, "mx")], limit=10)
    sql = QueryBuilder.build_select_query("(SELECT * FROM (VALUES ('999'), ('1.500.000'), ('N/D')) t(v))", spec, cols)
    assert duckdb.sql(sql).fetchall()[0][0] == 1_500_000.0


def test_hidden_leading_zero_code_preserved_in_raw_csv(
    engine: DuckDBEngine, hidden_leading_zero_csv: Path, tmp_path: Path
):
    schema = engine.connect_dataset(str(hidden_leading_zero_csv))
    col = schema.get_column("id_fornitore")
    assert col.native_type == "VARCHAR"
    assert col.data_type != DataType.NUMERIC

    res = engine.execute_query(QuerySpec(filters=[FilterRule("id_fornitore", FilterOperator.EQUALS, HIDDEN_CODE)]))
    assert res.total_matching_rows == 1
    assert res.table.column("id_fornitore").to_pylist() == [HIDDEN_CODE]

    out = tmp_path / "export.csv"
    engine.export_query(QuerySpec(), str(out), "csv")
    assert f"{HIDDEN_CODE}," in out.read_text(encoding="utf-8")
    # Codes are not "non-numeric values": they must not appear in the N/D widening notice
    assert "id_fornitore" not in engine.widened_columns


def test_hidden_leading_zero_code_preserved_in_parquet_index(engine: DuckDBEngine, hidden_leading_zero_csv: Path):
    engine.connect_dataset(str(hidden_leading_zero_csv))
    engine.index_csv_dataset()
    assert engine._using_parquet_cache
    col = engine.current_schema.get_column("id_fornitore")
    assert col.native_type == "VARCHAR"
    assert col.data_type != DataType.NUMERIC
    res = engine.execute_query(QuerySpec(filters=[FilterRule("id_fornitore", FilterOperator.EQUALS, HIDDEN_CODE)]))
    assert res.table.column("id_fornitore").to_pylist() == [HIDDEN_CODE]


def test_parquet_text_code_with_late_leading_zero_is_not_numeric(engine: DuckDBEngine, tmp_path: Path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    codes = [str(10_000 + i) for i in range(5_000)]
    codes[4_000] = "00042"  # beyond the 1000-row classification sample
    path = tmp_path / "codes.parquet"
    pq.write_table(pa.table({"riferimento": codes, "valore": list(range(5_000))}), path)

    schema = engine.connect_dataset(str(path))
    assert schema.get_column("riferimento").data_type != DataType.NUMERIC
    assert schema.get_column("valore").data_type == DataType.NUMERIC


def test_real_numbers_and_dates_keep_their_type(engine: DuckDBEngine, tmp_path: Path):
    def rows():
        for i in range(2_000):
            yield ["0" if i % 3 == 0 else f"0.{i % 10}5", f"{(i % 28) + 1:02d}/0{(i % 9) + 1}/2020", i]

    path = _write_csv(tmp_path / "misure.csv", ["misura", "data_evento", "n"], rows())
    schema = engine.connect_dataset(str(path))
    assert schema.get_column("misura").data_type == DataType.NUMERIC
    assert schema.get_column("misura").native_type != "VARCHAR"
    assert schema.get_column("data_evento").data_type == DataType.DATE
    assert schema.get_column("n").data_type == DataType.NUMERIC


def test_italian_single_dot_thousands_and_currency_numeric_expr(engine: DuckDBEngine, tmp_path: Path):
    """'1.000' in Italian semicolon CSV must be 1000.0 (not 1.0), and US/currency/NBSP must parse cleanly."""
    import duckdb

    csv_path = tmp_path / "it_amounts.csv"
    lines = ["id;importo"] + [f"{i};1.000" for i in range(10)] + [
        "10;1.000,00",
        "11;1.000.000",
        "12;500,50",
        "13;999",
        "14;20",
    ]
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    schema = engine.connect_dataset(str(csv_path))
    col = schema.get_column("importo")
    assert col is not None and col.data_type == DataType.NUMERIC
    assert col.numeric_locale == "eu"

    agg = engine.execute_query(
        QuerySpec(
            aggregations=[
                AggregationRule("importo", AggregationFunc.SUM, "s"),
                AggregationRule("importo", AggregationFunc.AVG, "a"),
                AggregationRule("importo", AggregationFunc.MIN, "m"),
            ]
        ),
        use_cache=False,
    )
    s_val, a_val, m_val = agg.rows[0]
    assert s_val == pytest.approx(1_012_519.5)
    assert a_val == pytest.approx(67_501.3)
    assert m_val == pytest.approx(20.0)
    assert engine.count_matching_rows(QuerySpec(filters=[FilterRule("importo", FilterOperator.GT, "100")])) == 14

    ordered = engine.execute_query(QuerySpec(order_by=[("importo", True)], limit=20), use_cache=False)
    assert ordered.rows[0][1] == "20"
    assert ordered.rows[-1][1] == "1.000.000"

    # Direct numeric_text_expr checks for US, currency, NBSP, nan/inf/overflow
    expr = QueryBuilder.numeric_text_expr("v")
    got = duckdb.sql(
        f"SELECT v, {expr} FROM (VALUES ('1,234.56'), ('1,000,000'), ('€ 1.500,00'), "
        f"('-€ 1.500,00'), ('1\u00a0500,00'), ('nan'), ('inf'), ('1e500')) t(v)"
    ).fetchall()
    assert got == [
        ("1,234.56", 1234.56),
        ("1,000,000", 1000000.0),
        ("€ 1.500,00", 1500.0),
        ("-€ 1.500,00", -1500.0),
        ("1\u00a0500,00", 1500.0),
        ("nan", None),
        ("inf", None),
        ("1e500", None),
    ]

    assert QueryBuilder.normalize_numeric_text("192.168.1.1") is None
    assert QueryBuilder.normalize_numeric_text("01.02.2024") is None
    assert QueryBuilder.normalize_numeric_text("-€ 1.500,00") == "-1500.00"
    assert QueryBuilder._format_numeric_literal("1e400") is None


def test_late_floats_not_rounded_to_bigint(engine: DuckDBEngine, tmp_path: Path):
    """Fractional floats appearing past sample_size=100k must never be rounded to BIGINT."""
    def rows():
        for i in range(105_000):
            if i == 102_000:
                yield [i, "100.49", "0.49"]
            elif i == 102_001:
                yield [i, "100.51", "1.51"]
            else:
                yield [i, str(i), str(i % 10)]

    path = _write_csv(tmp_path / "late_float.csv", ["id", "amount", "rate"], rows())
    schema = engine.connect_dataset(str(path))
    assert "INT" not in schema.get_column("amount").native_type
    res = engine.execute_query(
        QuerySpec(filters=[FilterRule("id", FilterOperator.BETWEEN, "102000", "102001")], order_by=[("id", True)]),
        use_cache=False,
    )
    assert res.rows == [[102000, 100.49, 0.49], [102001, 100.51, 1.51]]


def test_long_numeric_ids_preserve_precision_and_distinctness(engine: DuckDBEngine, tmp_path: Path):
    """16-40 digit IDs must never collapse via IEEE-754 DOUBLE in CSV ingestion or VARCHAR filters."""
    big_csv = tmp_path / "big_ids.csv"
    big_csv.write_text(
        "id20,id18_nd\n"
        + "\n".join(
            f"1234567890123456789{i},{'N/D' if i == 0 else f'900719925474099{i}'}" for i in range(10)
        )
        + "\n",
        encoding="utf-8",
    )
    schema = engine.connect_dataset(str(big_csv))
    assert schema.get_column("id20").native_type == "VARCHAR"
    assert schema.get_column("id20").data_type != DataType.NUMERIC
    assert schema.get_column("id18_nd").data_type != DataType.NUMERIC

    # Even if a column IS numeric VARCHAR (small ints + one >2^53), exact equals must not collide
    cols = [ColumnMeta("big_v", DataType.NUMERIC, native_type="VARCHAR")]
    import duckdb

    sql = QueryBuilder.build_select_query(
        "(SELECT * FROM (VALUES ('9007199254740992'), ('9007199254740993'), ('N/D')) t(big_v))",
        QuerySpec(filters=[FilterRule("big_v", FilterOperator.EQUALS, "9007199254740993")]),
        cols,
    )
    assert duckdb.sql(sql).fetchall() == [("9007199254740993",)]


def test_header_cache_invalidation_bom_quoted_and_embedded_quote_widening(engine: DuckDBEngine, tmp_path: Path):
    """Overwriting CSV with new code column invalidates header cache; BOM quoted headers & a\"b headers work."""
    import os

    csv_p = tmp_path / "reload.csv"
    csv_p.write_text("cod_a,amount\n001,100\n002,200\n", encoding="utf-8")
    engine.connect_dataset(str(csv_p))

    def rows():
        for i in range(105_000):
            yield ["001", str(i), "00123456789" if i == 102_000 else str(10_000_000_000 + i)]

    _write_csv(csv_p, ["cod_a", "amount", "piva"], rows())
    st = csv_p.stat()
    os.utime(csv_p, ns=(st.st_atime_ns + 5_000_000, st.st_mtime_ns + 5_000_000))
    schema2 = engine.connect_dataset(str(csv_p))
    assert schema2.get_column("piva").native_type == "VARCHAR"
    res = engine.execute_query(QuerySpec(filters=[FilterRule("piva", FilterOperator.EQUALS, "00123456789")]))
    assert res.total_matching_rows == 1

    # Quoted UTF-8 BOM header protects code column
    bom_csv = tmp_path / "bom_quoted.csv"
    bom_csv.write_bytes(b'\xef\xbb\xbf"piva","importo"\n12345678901,100\n98765432109,200\n')
    bom_schema = engine.connect_dataset(str(bom_csv))
    assert bom_schema.get_column("piva").native_type == "VARCHAR"

    # Embedded double quote in header widens cleanly without truncating column name
    q_csv = tmp_path / "quoted_col.csv"
    with open(q_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", 'a"b'])
        for i in range(116_000):
            w.writerow([i, "N/D" if i == 115_000 else i])
    engine.connect_dataset(str(q_csv))
    assert engine.count_matching_rows(QuerySpec(filters=[FilterRule('a"b', FilterOperator.GT, "115990")])) == 9
    assert 'a"b' in engine.widened_columns

    assert is_code_like_column("P_IVA") is True
    assert is_code_like_column("P. IVA") is True
    assert is_code_like_column("ID_CODICE") is True


def test_italian_dates_on_widened_csv_and_xml_and_no_text_fallthrough(engine: DuckDBEngine, tmp_path: Path):
    """dd/mm/yyyy dates on widened CSV and indexed XML filter accurately; invalid dates do not match TEXT."""
    def rows():
        for i in range(105_000):
            yield [i, "N/D" if i == 104_000 else f"{(i % 28) + 1:02d}/01/2020"]

    path = _write_csv(tmp_path / "dates_it.csv", ["id", "data_evento"], rows())
    engine.connect_dataset(str(path))
    assert engine.count_matching_rows(
        QuerySpec(filters=[FilterRule("data_evento", FilterOperator.GTE, "2020-01-01")])
    ) == 104_999
    assert engine.count_matching_rows(
        QuerySpec(filters=[FilterRule("data_evento", FilterOperator.EQUALS, "2020-01-01")])
    ) > 0

    # Invalid date on TIMESTAMP must return None (empty WHERE), not TEXT fallback
    ts_cols = [ColumnMeta("ts", DataType.DATE, native_type="TIMESTAMP")]
    assert QueryBuilder.build_where_clause(
        QuerySpec(filters=[FilterRule("ts", FilterOperator.NOT_EQUALS, "15/01/2024")]), ts_cols
    ) == ""

    # Mixed DATE/TIMESTAMP BETWEEN includes 23:59:59 on end date
    import duckdb

    sql_mix = QueryBuilder.build_select_query(
        "(SELECT * FROM (VALUES (TIMESTAMP '2024-01-10 12:00:00'), (TIMESTAMP '2024-01-31 23:59:59')) t(ts))",
        QuerySpec(filters=[FilterRule("ts", FilterOperator.BETWEEN, "2024-01-01 00:00:00", "2024-01-31")]),
        ts_cols,
    )
    assert len(duckdb.sql(sql_mix).fetchall()) == 2


def test_deterministic_large_unfiltered_sort_pagination(engine: DuckDBEngine, tmp_path: Path):
    """Paginating >250k rows with non-unique ORDER BY must return 0 duplicates and 0 skipped rows."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq_dir = tmp_path / "big_pq"
    pq_dir.mkdir()
    for part in range(3):
        start = part * 100_000
        ids = list(range(start, start + 100_000))
        anni = [2020 + (i % 3) for i in ids]
        pq.write_table(pa.table({"id": ids, "anno": anni}), pq_dir / f"p{part}.parquet")

    engine.connect_dataset(str(pq_dir))
    seen_ids: list[int] = []
    for offset in range(0, 300_000, 50_000):
        res = engine.execute_query(QuerySpec(order_by=[("anno", True)], limit=50_000, offset=offset))
        seen_ids.extend(res.table.column("id").to_pylist())
    assert len(seen_ids) == 300_000
    assert len(set(seen_ids)) == 300_000


def test_xml_partial_cache_guard_and_flattening_fixes(engine: DuckDBEngine, tmp_path: Path):
    """Partial XML crashes clean up chunks; RNA 1.234,56 sums properly; codes never become NUMERIC."""
    xml_dir = tmp_path / "xml_ds"
    xml_dir.mkdir()
    (xml_dir / "f1.xml").write_text(
        "<ROOT>"
        "<AIUTO id='a1'>"
        "<PIVA>12345678901</PIVA>"
        "<CODICE_ATECO>10.10</CODICE_ATECO>"
        "<DATA_CONCESSIONE>15/01/2024</DATA_CONCESSIONE>"
        "<COMMENTED>123<!-- c -->456</COMMENTED>"
        "<MIXED>Hello <b>world</b>!</MIXED>"
        "<BENEFICIARIO><NOME>Acme</NOME><CAP>00100</CAP></BENEFICIARIO>"
        "<TAG>first</TAG><TAG>second</TAG>"
        "<COMPONENTI_AIUTO><COMPONENTE_AIUTO><STRUMENTI_AIUTO><STRUMENTO_AIUTO>"
        "<IMPORTO_NOMINALE>1.234,56</IMPORTO_NOMINALE>"
        "</STRUMENTO_AIUTO><STRUMENTO_AIUTO>"
        "<IMPORTO_NOMINALE>100,00</IMPORTO_NOMINALE>"
        "</STRUMENTO_AIUTO></STRUMENTI_AIUTO></COMPONENTE_AIUTO></COMPONENTI_AIUTO>"
        "<FILE_SOURCE>orig.csv</FILE_SOURCE>"
        "</AIUTO>"
        "</ROOT>",
        encoding="utf-8",
    )
    (xml_dir / "f2_bad.xml").write_text("<ROOT><AIUTO><PIVA>unclosed", encoding="utf-8")

    engine.connect_dataset(str(xml_dir))
    with pytest.raises((ValueError, Exception)):
        engine.index_xml_dataset()

    # Partial chunks must be cleaned up and reconnect must NOT load partial Parquet cache
    engine.connect_dataset(str(xml_dir))
    assert engine._using_parquet_cache is False

    # Fix bad file -> verify complete indexing + flattening + code/date typing
    (xml_dir / "f2_bad.xml").write_text(
        "<ROOT>"
        + "".join(
            f"<AIUTO><PIVA>999999999{i:02d}</PIVA><CODICE_ATECO>{'01.11' if i == 0 else '20.10'}</CODICE_ATECO>"
            f"<DATA_CONCESSIONE>16/01/2024</DATA_CONCESSIONE></AIUTO>"
            for i in range(15)
        )
        + "</ROOT>",
        encoding="utf-8",
    )
    engine.connect_dataset(str(xml_dir))
    engine.index_xml_dataset()
    assert engine._using_parquet_cache is True
    assert engine.current_schema.get_column("PIVA").data_type != DataType.NUMERIC
    assert engine.current_schema.get_column("CODICE_ATECO").data_type != DataType.NUMERIC
    assert engine.current_schema.get_column("DATA_CONCESSIONE").data_type == DataType.DATE

    all_rows = engine.execute_query(QuerySpec(), use_cache=False)
    assert all_rows.total_matching_rows == 16
    row0 = [r for r in all_rows.df.to_dict("records") if r.get("PIVA") == "12345678901"][0]
    assert row0["IMPORTO_NOMINALE_TOTALE"] == pytest.approx(1334.56)
    assert row0["COMMENTED"] == "123456"
    assert row0["MIXED"] == "Hello world!"
    assert row0["BENEFICIARIO_CAP"] == "00100"
    assert row0["TAG"] == "first | second"
    assert row0["@id"] == "a1"
    assert row0["FILE_SOURCE"] == "orig.csv"
    assert engine.count_matching_rows(
        QuerySpec(filters=[FilterRule("DATA_CONCESSIONE", FilterOperator.BETWEEN, "2024-01-01", "2024-01-31")])
    ) == 16


def test_stata_csv_export_json_nan_and_quoted_contains(engine: DuckDBEngine, tmp_path: Path):
    """Export quotes text codes for Stata, strips NaN/Inf in JSON, and CONTAINS respects exact phrases."""
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    pq_file = tmp_path / "export_src.parquet"
    pq.write_table(
        pa.table({
            "piva": ["01234567890", "00100"],
            "nome": ["Mario Rossi", "Rossi, Mario"],
            "val": [float("nan"), 12.5],
        }),
        pq_file,
    )
    engine.connect_dataset(str(pq_file))

    out_csv = tmp_path / "stata.csv"
    engine.export_query(QuerySpec(), str(out_csv), export_format="csv", force_quote_text=True)
    csv_txt = out_csv.read_text(encoding="utf-8")
    assert '"01234567890"' in csv_txt
    assert '"00100"' in csv_txt

    out_json = tmp_path / "strict.json"
    engine.export_query(QuerySpec(), str(out_json), export_format="json")
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(parsed) == 2 and any(r["val"] is None for r in parsed)

    # Exact quoted phrase in CONTAINS
    exact = engine.execute_query(
        QuerySpec(filters=[FilterRule("nome", FilterOperator.CONTAINS, '"Mario Rossi"')]), use_cache=False
    )
    assert exact.table.column("nome").to_pylist() == ["Mario Rossi"]
    assert QueryBuilder.parse_search_tokens('"Rossi, Mario", "Verdi, Luca"') == ["Rossi, Mario", "Verdi, Luca"]
    assert QueryBuilder.is_valid_duckdb_regex("a++") is False
    assert QueryBuilder.is_valid_duckdb_regex("(?>abc)") is False


def test_ui_export_blocked_with_ignored_filters_and_agg_truncation_warning(tmp_path: Path):
    """UI must block Export when ignored filters exist and warn when Group By truncates results."""
    from streamlit.testing.v1 import AppTest

    csv_path = tmp_path / "ui_test.csv"
    lines = ["regione,importo"] + [f"Reg_{i:03d},{i * 10}" for i in range(120)]
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _app_ignored_export(p: str):
        import streamlit as st

        from src.engine.duckdb_engine import DuckDBEngine
        from src.ui.components.export_panel import render_export_panel
        from src.ui.components.filter_battery import render_filter_battery

        if "eng" not in st.session_state:
            eng = DuckDBEngine()
            st.session_state["eng"] = eng
            st.session_state["schema"] = eng.connect_dataset(p)
            st.session_state["filter_groups_state"] = [
                {
                    "id": "grp_1",
                    "logic": "AND",
                    "entries": [
                        {
                            "id": "e1",
                            "column": "importo",
                            "operator": "between",
                            "value": "5000",
                            "value_to": "",
                        }
                    ],
                }
            ]
        eng = st.session_state["eng"]
        schema = st.session_state["schema"]
        f_args = render_filter_battery(schema, eng)
        render_export_panel(schema, eng, f_args[0], f_args[1], f_args[2], f_args[3], f_args[4], f_args[5], f_args[6])

    at = AppTest.from_function(_app_ignored_export, kwargs={"p": str(csv_path)})
    at.run()
    assert not at.exception
    assert any("Esportazione bloccata" in e.value for e in at.error)
    exp_btns = [b for b in at.button if "Avvia Esportazione" in b.label]
    assert exp_btns and exp_btns[0].disabled is True

    def _app_agg_trunc(p: str):
        import streamlit as st

        from src.engine.duckdb_engine import DuckDBEngine
        from src.ui.components.aggregations import render_aggregations

        if "eng" not in st.session_state:
            eng = DuckDBEngine()
            st.session_state["eng"] = eng
            st.session_state["schema"] = eng.connect_dataset(p)
        render_aggregations(st.session_state["schema"], st.session_state["eng"], [], None, None)

    at_agg = AppTest.from_function(_app_agg_trunc, kwargs={"p": str(csv_path)})
    at_agg.run()
    agg_btn = [b for b in at_agg.button if "Esegui Raggruppamento" in b.label][0]
    agg_btn.click().run()
    assert not at_agg.exception
    assert any("Risultato troncato" in w.value for w in at_agg.warning)
    assert any("Esporta TUTTI i 120" in b.label for b in at_agg.button)


def test_c1_c2_eu_locale_and_3dec_english_floats_and_manifest_persistence(tmp_path: Path):
    """C1/C2: 3-decimal English floats in ';' CSV are never x1000; EU locale & long IDs survive Parquet indexing."""
    # 1. English 3-decimal rates in ';' CSV must NOT trigger eu_numeric
    rates_csv = tmp_path / "rates_en.csv"
    lines_en = ["ccy;rate;elasticity"] + [f"EUR;{1.200 + i * 0.001:.3f};{-1.100 - i * 0.001:.3f}" for i in range(10)]
    rates_csv.write_text("\n".join(lines_en) + "\n", encoding="utf-8")

    with DuckDBEngine(temp_dir=str(tmp_path / "sp1")) as eng:
        s_raw = eng.connect_dataset(str(rates_csv))
        assert s_raw.get_column("rate").numeric_locale is None
        res_raw = eng.execute_query(
            QuerySpec(aggregations=[AggregationRule("rate", AggregationFunc.SUM, "s"), AggregationRule("elasticity", AggregationFunc.AVG, "a")]),
            use_cache=False,
        )
        assert res_raw.rows[0][0] == pytest.approx(12.045)
        assert res_raw.rows[0][1] == pytest.approx(-1.1045)

        eng.index_csv_dataset()
        assert eng.current_schema.get_column("rate").numeric_locale is None
        res_idx = eng.execute_query(
            QuerySpec(aggregations=[AggregationRule("rate", AggregationFunc.SUM, "s")]),
            use_cache=False,
        )
        assert res_idx.rows[0][0] == pytest.approx(12.045)

    # 2. Genuine EU CSV with '1.000', '2.500', '1.000,50', '0.123' AND late 20-digit ID + >10% late N/D
    eu_csv = tmp_path / "eu_persist.csv"
    rows_eu = ["id;importo;cod20;sparse_nd"]
    for i in range(1_100):
        if i == 0:
            imp = "1.000,50"
        elif i == 1:
            imp = "0.123"
        elif i == 2:
            imp = "2.500"
        else:
            imp = "1.000"
        cod20 = "12345678901234567890" if i == 1050 else str(10_000_000_000 + i)
        snd = "N/D" if i >= 900 else str(i)
        rows_eu.append(f"{i};{imp};{cod20};{snd}")
    eu_csv.write_text("\n".join(rows_eu) + "\n", encoding="utf-8")

    with DuckDBEngine(temp_dir=str(tmp_path / "sp2")) as eng1:
        s1 = eng1.connect_dataset(str(eu_csv))
        assert s1.get_column("importo").numeric_locale == "eu"
        assert s1.get_column("cod20").data_type != DataType.NUMERIC
        assert s1.get_column("sparse_nd").data_type != DataType.NUMERIC
        sum1 = eng1.execute_query(QuerySpec(aggregations=[AggregationRule("importo", AggregationFunc.SUM, "s")]), use_cache=False).rows[0][0]
        # 1000.50 + 0.123 + 2500.0 + 1097*1000 = 1100500.623
        assert sum1 == pytest.approx(1_100_500.623)
        eng1.index_csv_dataset()

    # Brand new engine connecting from Parquet cache manifest.json must yield identical locale, types, and SUM
    with DuckDBEngine(temp_dir=str(tmp_path / "sp3")) as eng2:
        s2 = eng2.connect_dataset(str(eu_csv))
        assert eng2._using_parquet_cache is True
        assert s2.get_column("importo").numeric_locale == "eu"
        assert s2.get_column("cod20").data_type != DataType.NUMERIC
        assert s2.get_column("sparse_nd").data_type != DataType.NUMERIC
        sum2 = eng2.execute_query(QuerySpec(aggregations=[AggregationRule("importo", AggregationFunc.SUM, "s")]), use_cache=False).rows[0][0]
        assert sum2 == pytest.approx(1_100_500.623)
        assert eng2.count_matching_rows(QuerySpec(filters=[FilterRule("importo", FilterOperator.EQUALS, "1.000")])) == 1097


def test_c3_late_scientific_and_partial_dot_floats_not_rounded(engine: DuckDBEngine, tmp_path: Path):
    """C3: Scientific notation and partial-dot floats beyond 100k rows must be DOUBLE, never rounded to BIGINT."""
    csv_p = tmp_path / "sci_late.csv"
    with open(csv_p, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "sci", "pdot", "tdot"])
        for i in range(105_000):
            if i == 102_000:
                w.writerow([i, "1e-4", ".5", "1."])
            else:
                w.writerow([i, str(i % 10), str(i % 10), str(i % 10)])
    schema = engine.connect_dataset(str(csv_p))
    for col_n in ("sci", "pdot", "tdot"):
        assert "INT" not in schema.get_column(col_n).native_type
    res = engine.execute_query(QuerySpec(filters=[FilterRule("id", FilterOperator.EQUALS, "102000")]), use_cache=False)
    assert res.rows == [[102000, pytest.approx(0.0001), pytest.approx(0.5), pytest.approx(1.0)]]


def test_c4_c5_h9_h10_xml_rna_completeness_wrappers_and_types(engine: DuckDBEngine, tmp_path: Path):
    """C4/C5/H9/H10: RNA subtrees keep all nested fields/multi-values; record tag handles headers/wrappers; post-index types stay safe."""
    from src.adapters.xml_adapter import XmlAdapter

    adapter = XmlAdapter(cache_dir=tmp_path / "xc")

    # 1. detect_record_tag across wrapper/header/single-record-with-sublists/root-homonym
    h_xml = tmp_path / "header_first.xml"
    h_xml.write_text(
        "<ROOT><HEADER><FONTE>RNA</FONTE><DATA>2024</DATA><V>1</V><E>MISE</E></HEADER>"
        "<AIUTO><PIVA>123</PIVA><IMPORTO>10</IMPORTO></AIUTO></ROOT>",
        encoding="utf-8",
    )
    assert adapter.detect_record_tag(str(h_xml)) == "AIUTO"

    w_xml = tmp_path / "dati_wrap.xml"
    w_xml.write_text(
        "<ROOT><DATI><FONTE>RNA</FONTE><ANNO>2024</ANNO><ENTE>MISE</ENTE>"
        "<AIUTO><PIVA>1</PIVA></AIUTO><AIUTO><PIVA>2</PIVA></AIUTO></DATI></ROOT>",
        encoding="utf-8",
    )
    assert adapter.detect_record_tag(str(w_xml)) == "AIUTO"

    ds_xml = tmp_path / "dataset_wrap.xml"
    ds_xml.write_text(
        "<ROOT><DATASET><HEADER><A>1</A></HEADER><RECORDS>"
        "<RECORD><ID>1</ID></RECORD><RECORD><ID>2</ID></RECORD>"
        "</RECORDS><FOOTER><N>2</N></FOOTER></DATASET></ROOT>",
        encoding="utf-8",
    )
    assert adapter.detect_record_tag(str(ds_xml)) == "RECORD"

    deep_single = tmp_path / "deep_single.xml"
    comps = "".join(f"<COMPONENTE><COD>{i}</COD><VAL>1</VAL><X>2</X><Y>3</Y><Z>4</Z><W>5</W></COMPONENTE>" for i in range(150))
    deep_single.write_text(f"<ROOT><AIUTO><PIVA>1</PIVA><NOME>A</NOME><ANNO>2024</ANNO>{comps}</AIUTO></ROOT>", encoding="utf-8")
    assert adapter.detect_record_tag(str(deep_single)) == "AIUTO"

    hom_xml = tmp_path / "homonym.xml"
    hom_xml.write_text("<AIUTO><AIUTO><PIVA>1</PIVA></AIUTO><AIUTO><PIVA>2</PIVA></AIUTO></AIUTO>", encoding="utf-8")
    assert len(list(adapter.iter_records(str(hom_xml), target_tag=adapter.detect_record_tag(str(hom_xml))))) == 2

    # 2. RNA subtree keeps non-hardcoded fields, multi-component sectors/instruments, exact Decimal sum, and None on malformed
    rna_xml = tmp_path / "rna_full.xml"
    rna_xml.write_text(
        "<ROOT>"
        "<AIUTO>"
        "<DATA_SOURCE>MISE</DATA_SOURCE>"
        "<M1><b>Hello</b><!-- c --> world</M1>"
        "<COMPONENTI_AIUTO>"
        "<COMPONENTE_AIUTO><ID_COMPONENTE_AIUTO>C99</ID_COMPONENTE_AIUTO><COD_PROCEDIMENTO>DE_MINIMIS</COD_PROCEDIMENTO>"
        "<SETTORE_ATTIVITA>62.01</SETTORE_ATTIVITA>"
        "<STRUMENTI_AIUTO><STRUMENTO_AIUTO><COD_STRUMENTO>S1</COD_STRUMENTO><DES_STRUMENTO>Sovv</DES_STRUMENTO>"
        "<IMPORTO_NOMINALE>0,0001</IMPORTO_NOMINALE></STRUMENTO_AIUTO></STRUMENTI_AIUTO></COMPONENTE_AIUTO>"
        "<COMPONENTE_AIUTO><SETTORE_ATTIVITA>70.22</SETTORE_ATTIVITA>"
        "<STRUMENTI_AIUTO><STRUMENTO_AIUTO><COD_STRUMENTO>S2</COD_STRUMENTO>"
        "<IMPORTO_NOMINALE>0,0002</IMPORTO_NOMINALE></STRUMENTO_AIUTO></STRUMENTI_AIUTO></COMPONENTE_AIUTO>"
        "</COMPONENTI_AIUTO>"
        "</AIUTO>"
        "<AIUTO><COMPONENTI_AIUTO><COMPONENTE_AIUTO><STRUMENTI_AIUTO>"
        "<STRUMENTO_AIUTO><IMPORTO_NOMINALE>1000</IMPORTO_NOMINALE></STRUMENTO_AIUTO>"
        "<STRUMENTO_AIUTO><IMPORTO_NOMINALE>N/D</IMPORTO_NOMINALE></STRUMENTO_AIUTO>"
        "</STRUMENTI_AIUTO></COMPONENTE_AIUTO></COMPONENTI_AIUTO></AIUTO>"
        "</ROOT>",
        encoding="utf-8",
    )
    recs = list(adapter.iter_records(str(rna_xml), target_tag="AIUTO"))
    assert recs[0]["SETTORE_ATTIVITA"] == "62.01 | 70.22"
    assert recs[0]["COD_STRUMENTO"] == "S1 | S2"
    assert recs[0]["COMPONENTI_AIUTO_COMPONENTE_AIUTO_ID_COMPONENTE_AIUTO"] == "C99"
    assert recs[0]["COMPONENTI_AIUTO_COMPONENTE_AIUTO_COD_PROCEDIMENTO"] == "DE_MINIMIS"
    assert recs[0]["COMPONENTI_AIUTO_COMPONENTE_AIUTO_STRUMENTI_AIUTO_STRUMENTO_AIUTO_DES_STRUMENTO"] == "Sovv"
    assert recs[0]["IMPORTO_NOMINALE_TOTALE"] == pytest.approx(0.0003)
    assert recs[0]["M1"] == "Hello world"
    assert recs[1]["IMPORTO_NOMINALE_TOTALE"] is None

    # 3. Post-index XML type guards (DATA_SOURCE=MISE, late 16-digit ID, >10% N/D, CODICE_ATECO)
    xml_types_dir = tmp_path / "xml_types"
    xml_types_dir.mkdir()
    items = []
    for i in range(1010):
        prot = "9007199254740993" if i == 1005 else ("9007199254740992" if i == 1004 else str(1000 + i))
        imp = "N/D" if 5 <= i < 250 else str(i)
        ateco = f"0{(i % 5) + 1}.11"
        items.append(
            f"<AIUTO><DATA_SOURCE>MISE</DATA_SOURCE><PROTOCOLLO>{prot}</PROTOCOLLO>"
            f"<IMPORTO>{imp}</IMPORTO><CODICE_ATECO>{ateco}</CODICE_ATECO></AIUTO>"
        )
    (xml_types_dir / "data.xml").write_text("<ROOT>" + "".join(items) + "</ROOT>", encoding="utf-8")
    engine.connect_dataset(str(xml_types_dir))
    engine.index_xml_dataset()
    assert engine.current_schema.get_column("DATA_SOURCE").data_type == DataType.TEXT
    assert engine.current_schema.get_column("PROTOCOLLO").data_type == DataType.TEXT
    assert engine.current_schema.get_column("IMPORTO").data_type == DataType.TEXT
    assert engine.current_schema.get_column("CODICE_ATECO").data_type == DataType.TEXT
    assert engine.count_matching_rows(QuerySpec(filters=[FilterRule("DATA_SOURCE", FilterOperator.EQUALS, "MISE")])) == 1010
    assert engine.count_matching_rows(QuerySpec(filters=[FilterRule("CODICE_ATECO", FilterOperator.STARTS_WITH, "01.")])) == 202


def test_c6_h1_h2_h3_query_builder_precision_regex_time_and_dates(tmp_path: Path):
    """C6/H1/H2/H3: HUGEINT/DECIMAL(38,6)/2^53 boundary, DuckDB RE2 probe, TIME validation, and VARCHAR date sort/min/max."""
    import duckdb

    from src.core.models import BooleanOperator, FilterGroup

    # HUGEINT & UHUGEINT & DECIMAL(38,6)
    huge_val = "170141183460469231731687303715884105727"
    uhuge_val = "170141183460469231731687303715884105728"
    sql_h = QueryBuilder.build_select_query(
        f"(SELECT {huge_val}::HUGEINT AS h)",
        QuerySpec(filters=[FilterRule("h", FilterOperator.EQUALS, "100")]),
        [ColumnMeta("h", DataType.NUMERIC, native_type="HUGEINT")],
    )
    assert duckdb.sql(sql_h).fetchall() == []
    assert QueryBuilder._format_numeric_literal(uhuge_val, native_type="HUGEINT") is None
    assert QueryBuilder._format_numeric_literal(uhuge_val, native_type="UHUGEINT") == uhuge_val

    dec_cols = [ColumnMeta("d", DataType.NUMERIC, native_type="DECIMAL(38,6)")]
    sql_dec = QueryBuilder.build_select_query(
        "(SELECT 12345678901234567890123456789012.123456::DECIMAL(38,6) AS d "
        "UNION ALL SELECT 12345678901234567890123456789012.123457::DECIMAL(38,6))",
        QuerySpec(filters=[FilterRule("d", FilterOperator.IN_LIST, ["12345678901234567890123456789012.123456", "1e-7"])]),
        dec_cols,
    )
    assert len(duckdb.sql(sql_dec).fetchall()) == 1
    sql_dec_gt = QueryBuilder.build_select_query(
        "(SELECT 12345678901234567890123456789012.123456::DECIMAL(38,6) AS d "
        "UNION ALL SELECT 12345678901234567890123456789012.123457::DECIMAL(38,6))",
        QuerySpec(filters=[FilterRule("d", FilterOperator.GT, "12345678901234567890123456789012.1234561")]),
        dec_cols,
    )
    rows_dec_gt = duckdb.sql(sql_dec_gt).fetchall()
    assert len(rows_dec_gt) == 1
    assert str(rows_dec_gt[0][0]) == "12345678901234567890123456789012.123457"

    # VARCHAR 2^53 boundary + .5 non-rounding + mixed IN_LIST
    v_cols = [ColumnMeta("v", DataType.NUMERIC, native_type="VARCHAR")]
    v_tbl = "(SELECT * FROM (VALUES ('9007199254740992'), ('9007199254740993'), ('9007199254740992.5'), ('1.5'), ('1.234,56')) t(v))"
    assert duckdb.sql(QueryBuilder.build_select_query(v_tbl, QuerySpec(filters=[FilterRule("v", FilterOperator.EQUALS, "9007199254740992")]), v_cols)).fetchall() == [("9007199254740992",)]
    lt_res = duckdb.sql(QueryBuilder.build_select_query(v_tbl, QuerySpec(filters=[FilterRule("v", FilterOperator.LT, "9007199254740993")]), v_cols)).fetchall()
    assert {r[0] for r in lt_res} == {"9007199254740992", "9007199254740992.5", "1.5", "1.234,56"}
    in_res = duckdb.sql(QueryBuilder.build_select_query(v_tbl, QuerySpec(filters=[FilterRule("v", FilterOperator.IN_LIST, ["9007199254740993", "1.5"])]), v_cols)).fetchall()
    assert {r[0] for r in in_res} == {"9007199254740993", "1.5"}

    # RE2 probe + invalid TIME + VARCHAR DATE MIN/MAX/ORDER BY + O'Malley + summary parens
    assert QueryBuilder.is_valid_duckdb_regex("a{1001}") is False
    assert QueryBuilder.is_valid_duckdb_regex("a{1,2}+") is False
    assert QueryBuilder.is_valid_duckdb_regex("(?#c)a") is False
    assert QueryBuilder.is_valid_duckdb_regex("[a++]") is True
    assert QueryBuilder.is_valid_duckdb_regex(r"\p{L}+") is True
    assert QueryBuilder.build_where_clause(
        QuerySpec(filters=[FilterRule("t", FilterOperator.EQUALS, "25:00:00")]),
        [ColumnMeta("t", DataType.DATE, native_type="TIME")],
    ) == ""

    d_cols = [ColumnMeta("dt", DataType.DATE, native_type="VARCHAR")]
    d_tbl = "(SELECT * FROM (VALUES ('15/03/2024 14:30:00'), ('15/03/2024 09:00:00'), ('31/12/2023 10:00:00'), ('N/D')) t(dt))"
    ord_rows = duckdb.sql(QueryBuilder.build_select_query(d_tbl, QuerySpec(order_by=[("dt", True)]), d_cols)).fetchall()
    assert [r[0] for r in ord_rows] == ["31/12/2023 10:00:00", "15/03/2024 09:00:00", "15/03/2024 14:30:00", "N/D"]
    agg_dt = duckdb.sql(
        QueryBuilder.build_select_query(
            d_tbl,
            QuerySpec(aggregations=[AggregationRule("dt", AggregationFunc.MIN, "mn"), AggregationRule("dt", AggregationFunc.MAX, "mx")]),
            d_cols,
        )
    ).fetchall()
    assert str(agg_dt[0][0]) == "2023-12-31 10:00:00"
    assert str(agg_dt[0][1]) == "2024-03-15 14:30:00"

    assert QueryBuilder.parse_search_tokens("'O'Malley'") == ["O'Malley"]
    summary = QueryBuilder.build_human_readable_filter_summary(
        QuerySpec(
            global_search="Reg",
            filter_groups=[
                FilterGroup(id="g1", rules=[FilterRule("a", FilterOperator.EQUALS, "1")]),
                FilterGroup(id="g2", rules=[FilterRule("b", FilterOperator.EQUALS, "2")]),
            ],
            filter_group_logic=BooleanOperator.OR,
        )
    )
    assert summary == 'Ricerca rapida "Reg" E (a = "1" OPPURE b = "2")'


def test_h4_h5_h6_h7_h8_h11_csv_multifile_escape_cp1252_and_export(engine: DuckDBEngine, tmp_path: Path):
    """H4-H8/H11/M5: code false-positives, multi-file CSV delim/encoding, backslash quote, cp1252 reindex, HUGEINT export, file additions."""
    import json

    import pyarrow.parquet as pq

    from src.adapters.detector import DatasetDetector

    # H4: economics variables vs real codes
    for col in ("market_cap", "cap_rate", "free_cf", "car_window", "vat_amount"):
        assert is_code_like_column(col) is False
    for col in ("ateco2007", "piva1", "c_f"):
        assert is_code_like_column(col) is True

    # H6 & H7: multi-file CSV with mixed delims and trailing \" escape
    mf_dir = tmp_path / "mf"
    mf_dir.mkdir()
    (mf_dir / "a.csv").write_text('id,val\n1,"say \\"hi\\""\n2,200\n', encoding="utf-8")
    (mf_dir / "b.csv").write_text("id;val\n3;300\n4;400\n", encoding="utf-8")
    s_mf = engine.connect_dataset(str(mf_dir))
    assert s_mf.column_names == ["id", "val"]
    res_mf = engine.execute_query(QuerySpec(selected_columns=s_mf.column_names), use_cache=False)
    assert res_mf.total_matching_rows == 4
    assert any('say "hi"' in str(r[1]) for r in res_mf.rows)

    # M5: adding a 3rd file on disk invalidates open view automatically
    (mf_dir / "c.csv").write_text("id,val\n5,500\n", encoding="utf-8")
    assert engine.count_matching_rows(QuerySpec()) == 5

    # H8: late cp1252 CSV re-indexing with clean_cache=True across sessions
    cp_csv = tmp_path / "late_cp1252.csv"
    with open(cp_csv, "wb") as f:
        f.write(b"id,nome\n")
        for i in range(105_000):
            txt = b"societ\xe0" if i == 104_000 else b"azienda"
            f.write(f"{i},".encode("ascii") + txt + b"\n")
    with DuckDBEngine(temp_dir=str(tmp_path / "sp_cp1")) as e1:
        e1.connect_dataset(str(cp_csv))
        e1.index_csv_dataset()
    with DuckDBEngine(temp_dir=str(tmp_path / "sp_cp2")) as e2:
        e2.connect_dataset(str(cp_csv))
        assert e2._using_parquet_cache is True
        e2.index_csv_dataset(clean_cache=True)
        assert e2.count_matching_rows(QuerySpec()) == 105_000

    # H11: SUM(BIGINT) stays numeric in JSON/CSV; 39-digit HUGEINT in Parquet is preserved as string instead of NULL
    agg_csv = tmp_path / "agg_huge.csv"
    agg_csv.write_text("piva,num_int\n09999,1\n09999,3\n", encoding="utf-8")
    engine.connect_dataset(str(agg_csv))
    agg_spec = QuerySpec(group_by_columns=["piva"], aggregations=[AggregationRule("num_int", AggregationFunc.SUM, "tot")])
    j_out = tmp_path / "agg.json"
    c_out = tmp_path / "agg.csv"
    engine.export_query(agg_spec, str(j_out), "json")
    engine.export_query(agg_spec, str(c_out), "csv", force_quote_text=True)
    assert json.loads(j_out.read_text(encoding="utf-8")) == [{"piva": "09999", "tot": 4}]
    assert c_out.read_text(encoding="utf-8").splitlines()[1] == '"09999",4'

    # Large SUM(BIGINT) > 2^53 stays exact across Parquet (DECIMAL(38,0)) and JSON (string);
    # 39-digit HUGEINT (> 10^38 - 1) in Parquet falls back to VARCHAR instead of NULL/DOUBLE.
    big_sum_csv = tmp_path / "big_sum.csv"
    big_sum_csv.write_text("g,v\na,900000000000000001\na,900000000000000000\n", encoding="utf-8")
    engine.connect_dataset(str(big_sum_csv))
    bs_spec = QuerySpec(group_by_columns=["g"], aggregations=[AggregationRule("v", AggregationFunc.SUM, "tot")])
    bs_pq = tmp_path / "big_sum.parquet"
    bs_json = tmp_path / "big_sum.json"
    engine.export_query(bs_spec, str(bs_pq), "parquet")
    engine.export_query(bs_spec, str(bs_json), "json")
    assert pq.read_table(bs_pq).column("tot").to_pylist()[0] == 1_800_000_000_000_000_001
    assert json.loads(bs_json.read_text(encoding="utf-8")) == [{"g": "a", "tot": "1800000000000000001"}]

    engine.conn.execute(
        f"CREATE OR REPLACE VIEW {engine.current_view_name} AS "
        "SELECT 100000000000000000000000000000000000000::HUGEINT AS big39"
    )
    engine.current_schema.columns = [ColumnMeta("big39", DataType.NUMERIC, native_type="HUGEINT")]
    pq_out = tmp_path / "huge39_out.parquet"
    engine.export_query(QuerySpec(), str(pq_out), "parquet")
    assert pq.read_table(pq_out).column("big39").to_pylist() == ["100000000000000000000000000000000000000"]

    # Detector glob with .. and .hidden ancestor
    hid = tmp_path / ".hidden_parent" / "sub"
    hid.mkdir(parents=True)
    (hid / "d.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert DatasetDetector.analyze_path(str(tmp_path / ".hidden_parent" / "sub" / "*.csv"))["file_count"] == 1


def test_h12_h13_ui_stata_command_and_aggregations_blocking(tmp_path: Path):
    """H12/H13/M6: Stata command path/ext/quotes/maxquotedrows/stringcols & lazy rerun, and aggregations invalid-filter blocking."""
    from streamlit.testing.v1 import AppTest

    pq_file = tmp_path / 'out "v1".parquet'
    import pyarrow as pa
    import pyarrow.parquet as pq
    pq.write_table(
        pa.table({
            "id17": [9007199254740993, 10],
            "piva": ["01234567890", "00100"],
            "val": [1.5, 2.5],
        }),
        pq_file,
    )

    def _app_stata(p: str):
        import streamlit as st

        from src.engine.duckdb_engine import DuckDBEngine
        from src.ui.components.export_panel import render_export_panel
        from src.ui.components.filter_battery import render_filter_battery

        if "eng" not in st.session_state:
            eng = DuckDBEngine()
            st.session_state["eng"] = eng
            st.session_state["schema"] = eng.connect_dataset(p)
        eng = st.session_state["eng"]
        schema = st.session_state["schema"]
        f_args = render_filter_battery(schema, eng)
        render_export_panel(schema, eng, f_args[0], f_args[1], f_args[2], f_args[3], f_args[4], f_args[5], f_args[6])

    at = AppTest.from_function(_app_stata, kwargs={"p": str(pq_file)})
    at.run()
    assert not at.exception
    stata_blocks = [c.value for c in at.code if "import delimited" in c.value]
    assert stata_blocks
    cmd = stata_blocks[0]
    assert "maxquotedrows(unlimited)" in cmd
    assert "stringcols(1 2)" in cmd  # id17 (>2^53) AND piva included
    assert '`"' in cmd  # compound quotes because filename has "
    assert '.csv"' in cmd or ".csv`'" in cmd or ".csv'" in cmd

    # Switch CSV -> Parquet -> CSV keeps Stata extension synced
    fmt_box = [s for s in at.selectbox if s.key == "export_fmt_select"][0]
    fmt_box.set_value("Parquet").run()
    fmt_box = [s for s in at.selectbox if s.key == "export_fmt_select"][0]
    fmt_box.set_value("CSV").run()
    stata_blocks2 = [c.value for c in at.code if "import delimited" in c.value]
    assert ".parquet" not in stata_blocks2[0] and ".csv" in stata_blocks2[0]

    # Aggregations blocked when an invalid filter is present even after a previous run
    csv_agg = tmp_path / "agg_block.csv"
    lines = ["cod,importo"] + [f"{i:04d},{i * 10}" for i in range(60)]
    csv_agg.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _app_agg_block(p: str):
        import streamlit as st

        from src.engine.duckdb_engine import DuckDBEngine
        from src.ui.components.aggregations import render_aggregations
        from src.ui.components.filter_battery import render_filter_battery

        if "eng" not in st.session_state:
            eng = DuckDBEngine()
            st.session_state["eng"] = eng
            st.session_state["schema"] = eng.connect_dataset(p)
        eng = st.session_state["eng"]
        schema = st.session_state["schema"]
        f_args = render_filter_battery(schema, eng)
        render_aggregations(schema, eng, f_args[0], f_args[1], f_args[2], f_args[3], f_args[4], f_args[5], f_args[6])

    at_a = AppTest.from_function(_app_agg_block, kwargs={"p": str(csv_agg)})
    at_a.run()
    [b for b in at_a.button if "Esegui Raggruppamento" in b.label][0].click().run()
    assert not at_a.exception
    assert any("Esporta TUTTI" in b.label and not b.disabled for b in at_a.button)

    # Inject an invalid filter (partial BETWEEN) and verify execution + full export buttons are blocked
    at_a.session_state["filter_groups_state"] = [
        {
            "id": "grp_1",
            "logic": "AND",
            "entries": [{"id": "e1", "column": "importo", "operator": "between", "value": "100", "value_to": ""}],
        }
    ]
    at_a.run()
    assert any("Aggregazioni ed esportazione bloccate" in e.value for e in at_a.error)
    assert all(b.disabled for b in at_a.button if "Esegui Raggruppamento" in b.label or "Esporta TUTTI" in b.label)

