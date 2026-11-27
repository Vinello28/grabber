"""
Grabber - Analytical Query Engine GUI
Streamlit application for out-of-core big data exploration
with dynamic filter battery, aggregations, and streaming export.

Copyright (c) 2026 Gabriele Vianello <vianello.tech@gmail.com>.
Licensed under Grabber Restrictive Non-Commercial License (RNC-1.0).
"""

import contextlib
import sys
from pathlib import Path

root_dir = str(Path(__file__).resolve().parent.parent.parent)
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import pandas as pd
import streamlit as st

from src.engine.duckdb_engine import DuckDBEngine
from src.ui.components.aggregations import render_aggregations
from src.ui.components.cache_controls import render_cache_controls
from src.ui.components.data_viewer import render_data_viewer
from src.ui.components.dataset_selector import render_dataset_selector
from src.ui.components.export_panel import render_export_panel
from src.ui.components.filter_battery import get_type_icon, render_filter_battery
from src.ui.components.system_stats import render_system_stats
from src.ui.components.update_checker import render_update_checker
from src.ui.state_manager import clear_derived_results_state, render_data_integrity_notices, reset_dataset_ui_state

st.set_page_config(
    page_title="Grabber | Big Data Analytical Engine",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)


def get_engine() -> DuckDBEngine:
    """Return a session-isolated DuckDB analytical engine stored in session_state."""
    eng: DuckDBEngine | None = st.session_state.get("duckdb_engine")
    if eng is None or getattr(eng, "conn", None) is None:
        eng = DuckDBEngine()
        st.session_state["duckdb_engine"] = eng
    return eng


def main():
    engine = get_engine()

    toast_msg = st.session_state.pop("_toast_msg", None)
    if toast_msg:
        st.toast(toast_msg)

    with st.sidebar:
        st.title("Grabber")
        st.caption("Motore Analitico Out-of-Core per Big Data")
        st.divider()

        render_system_stats(memory_limit=engine.memory_limit)
        schema = render_dataset_selector(engine)
        render_cache_controls(engine)
        render_update_checker()

        st.divider()
        st.caption("© 2026 **Gabriele Vianello**  \nLicenza Non Commerciale (RNC-1.0)")

    # Main Area
    if not schema:
        _render_welcome_screen()
        return

    # Ensure UI session state matches the active schema path
    if st.session_state.get("active_dataset_path") != schema.source_path:
        reset_dataset_ui_state()
        st.session_state["active_dataset_path"] = schema.source_path
        st.session_state["_active_files_sig"] = getattr(engine, "_current_files_sig", None)

    # Double check that the database view is ready and sync schema if files changed on disk
    if not (schema.source_format == "xml" and engine.current_sql_source is None):
        try:
            engine.ensure_view_exists()
        except Exception:
            with contextlib.suppress(Exception):
                engine.connect_dataset(schema.source_path)
        live_sig = getattr(engine, "_current_files_sig", None)
        if engine.current_schema is not None and (
            engine.current_schema is not schema or live_sig != st.session_state.get("_active_files_sig")
        ):
            schema = engine.current_schema
            st.session_state["schema"] = schema
            st.session_state["_active_files_sig"] = live_sig
            clear_derived_results_state()

    # Dataset Header Banner
    st.subheader(f"📊 Dataset: `{Path(schema.source_path).name}`")
    badge_cols = st.columns(4)
    with badge_cols[0]:
        st.metric("Formato", schema.source_format.upper())
    with badge_cols[1]:
        st.metric("File Inclusi", f"{schema.file_count}")
    with badge_cols[2]:
        if schema.total_size_bytes is not None:
            gb = schema.total_size_bytes / (1024 ** 3)
            st.metric(
                "Dimensione Totale",
                f"{gb:.2f} GB" if gb >= 1.0 else f"{schema.total_size_bytes / (1024 ** 2):.1f} MB",
            )
        else:
            st.metric("Dimensione", "N/D")
    with badge_cols[3]:
        if schema.row_count_estimate is not None:
            is_est = bool(getattr(schema, "row_count_is_estimated", False))
            rows_str = f"~{schema.row_count_estimate:,} (stim.)" if is_est else f"{schema.row_count_estimate:,}"
        else:
            rows_str = "In calcolo..."
        st.metric("Record Totali", rows_str)

    st.divider()

    # Dynamic Filter Battery & Global Search
    (
        filters,
        global_search,
        search_cols,
        filter_logic,
        global_search_logic,
        filter_groups,
        filter_group_logic,
    ) = render_filter_battery(schema, engine)

    st.divider()

    # Operational Tabs
    tab_viewer, tab_aggs, tab_export, tab_schema = st.tabs([
        "📋 Visualizzatore Dati",
        "📊 Raggruppamenti & Distinct",
        "💾 Esportazione Streaming",
        "ℹ️ Schema & Metadati Colonne",
    ])

    with tab_viewer:
        render_data_viewer(
            schema,
            engine,
            filters,
            global_search,
            search_cols,
            filter_logic,
            global_search_logic,
            filter_groups,
            filter_group_logic,
        )

    with tab_aggs:
        render_aggregations(
            schema,
            engine,
            filters,
            global_search,
            search_cols,
            filter_logic,
            global_search_logic,
            filter_groups,
            filter_group_logic,
        )

    with tab_export:
        render_export_panel(
            schema,
            engine,
            filters,
            global_search,
            search_cols,
            filter_logic,
            global_search_logic,
            filter_groups,
            filter_group_logic,
        )

    with tab_schema:
        _render_schema_tab(schema, engine)


def _render_welcome_screen():
    st.title("Benvenuto in Grabber")
    st.markdown("""
    **Grabber** consente di interrogare, filtrare ed esportare dataset di grandi dimensioni (.csv, .parquet, .xml).

    ### Funzionalità:
    - **Rilevamento automatico**: Individua colonne e tipologie di dati per CSV, Parquet e XML.
    - **Elaborazione Out-of-Core**: Esegue query analitiche vettorializzate con DuckDB e spillover su disco.
    - **Paginazione ultra-rapida e indicizzazione**: Risultati in cache per cambi pagina istantanei (<1ms) e indicizzazione Parquet opzionale per CSV ed XML.
    - **Filtri dinamici**: Filtri adattati al tipo di dato (testo, numeri, date, booleani, categorie).
    - **Aggregazioni**: Raggruppamenti, metriche (`COUNT`, `SUM`, `AVG`, `MIN`, `MAX`, `COUNT DISTINCT`) e calcolo valori distinti.
    - **Esportazione**: Esportazione dei risultati in CSV, Parquet o JSON.

    ---
    👈 Per iniziare, seleziona un file o una cartella nella barra laterale.
    """)


def _render_schema_tab(schema, engine=None):
    st.markdown("#### ℹ️ Colonne e Tipi Rilevati nel Dataset")
    if engine is not None:
        render_data_integrity_notices(engine, schema)
    rows = []
    for c in schema.columns:
        samples_formatted = []
        for s in c.sample_values[:4]:
            txt = str(s)
            samples_formatted.append(txt[:80] + "…" if len(txt) > 80 else txt)
        rows.append({
            "Icona": get_type_icon(c.data_type),
            "Nome Colonna": c.name,
            "Tipo Logico": c.data_type.value.upper(),
            "Tipo Nativo": c.native_type,
            "Esempi di Valore": ", ".join(samples_formatted),
        })
    df_schema = pd.DataFrame(rows)
    st.dataframe(df_schema, use_container_width=True, height=500)


if __name__ == "__main__":
    main()
