"""
Data Viewer UI component.
Renders paginated, sortable data table previews with column visibility controls.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from src.core.models import (
    BooleanOperator,
    DatasetSchema,
    FilterGroup,
    FilterRule,
    QuerySpec,
)
from src.engine.duckdb_engine import DuckDBEngine
from src.ui.state_manager import render_data_integrity_notices


def _reset_page_callback() -> None:
    st.session_state["current_page"] = 1
    st.session_state["page_num_input"] = 1


def _prev_page_callback() -> None:
    curr = int(st.session_state.get("current_page", 1) or 1)
    new_p = max(1, curr - 1)
    st.session_state["current_page"] = new_p
    st.session_state["page_num_input"] = new_p


def _next_page_callback(total_pages: int) -> None:
    curr = int(st.session_state.get("current_page", 1) or 1)
    new_p = min(max(1, total_pages), curr + 1)
    st.session_state["current_page"] = new_p
    st.session_state["page_num_input"] = new_p


def _sync_page_input_callback(total_pages: int) -> None:
    val = st.session_state.get("page_num_input")
    if val is not None:
        clamped = max(1, min(max(1, total_pages), int(val)))
        st.session_state["current_page"] = clamped
        st.session_state["page_num_input"] = clamped


@st.fragment
def render_data_viewer(
    schema: DatasetSchema,
    engine: DuckDBEngine,
    filters: list[FilterRule],
    global_search: str | None,
    global_search_cols: list[str] | None,
    filter_logic: BooleanOperator = BooleanOperator.AND,
    global_search_logic: BooleanOperator = BooleanOperator.AND,
    filter_groups: list[FilterGroup] | None = None,
    filter_group_logic: BooleanOperator = BooleanOperator.AND,
):
    """Render interactive data preview table with pagination and sorting."""
    st.markdown("#### 📋 Anteprima Dati")

    all_cols = schema.column_names
    fallback_selected = all_cols[:15] if len(all_cols) > 15 else all_cols

    # Filter cached column selection against current dataset schema without conflicting default= args
    if "viewer_cols_multiselect" in st.session_state:
        st.session_state["viewer_cols_multiselect"] = [
            c for c in st.session_state["viewer_cols_multiselect"] if c in all_cols
        ]
    else:
        saved_cols = st.session_state.get("selected_viewer_cols")
        if saved_cols is not None:
            valid_saved = [c for c in saved_cols if c in all_cols]
            st.session_state["viewer_cols_multiselect"] = valid_saved if valid_saved else list(fallback_selected)
        else:
            st.session_state["viewer_cols_multiselect"] = list(fallback_selected)

    with st.expander("👁️ Personalizza Colonne Visibili", expanded=False):
        selected_cols = st.multiselect(
            "Colonne da mostrare (vuoto = tutte le colonne):",
            options=all_cols,
            key="viewer_cols_multiselect",
        )
        st.session_state["selected_viewer_cols"] = selected_cols

    if not selected_cols:
        selected_cols = all_cols

    # Sorting controls
    sort_options = ["(Nessun ordinamento)"] + all_cols
    if "sort_col_select" not in st.session_state or st.session_state["sort_col_select"] not in sort_options:
        st.session_state["sort_col_select"] = "(Nessun ordinamento)"
    if "sort_dir_radio" not in st.session_state:
        st.session_state["sort_dir_radio"] = "Crescente (ASC)"
    if "page_size_select" not in st.session_state:
        st.session_state["page_size_select"] = 50

    col_sort_field, col_sort_dir, col_page_size = st.columns([3, 2, 2])
    with col_sort_field:
        sort_col = st.selectbox(
            "Ordina per:",
            options=sort_options,
            key="sort_col_select",
            on_change=_reset_page_callback,
        )
    with col_sort_dir:
        sort_asc = st.radio(
            "Direzione:",
            options=["Crescente (ASC)", "Decrescente (DESC)"],
            horizontal=True,
            key="sort_dir_radio",
            on_change=_reset_page_callback,
        )
    with col_page_size:
        page_size = st.selectbox(
            "Righe per pagina:",
            options=[25, 50, 100, 250, 500],
            key="page_size_select",
            on_change=_reset_page_callback,
        )

    if "current_page" not in st.session_state or st.session_state["current_page"] is None:
        st.session_state["current_page"] = 1

    current_page = max(1, int(st.session_state["current_page"]))
    offset = (current_page - 1) * page_size

    order_by = None
    if sort_col != "(Nessun ordinamento)":
        order_by = [(sort_col, "ASC" in sort_asc)]

    spec = QuerySpec(
        filters=filters,
        filter_logic=filter_logic,
        filter_groups=filter_groups,
        filter_group_logic=filter_group_logic,
        global_search=global_search,
        global_search_columns=global_search_cols,
        global_search_logic=global_search_logic,
        selected_columns=selected_cols,
        order_by=order_by,
        limit=page_size,
        offset=offset,
    )

    with st.spinner("Esecuzione query sui dati..."):
        try:
            result = engine.execute_query(spec)
        except Exception as e:
            if schema.source_format == "xml" and engine.current_sql_source is None:
                st.info(
                    "ℹ️ **Dataset XML non ancora indicizzato**: per consultare e filtrare i record, "
                    "avvia la conversione streaming cliccando su **'⚡ Indicizza XML in Parquet'** nella barra laterale."
                )
            else:
                st.error(f"Errore durante l'esecuzione della query: {e}")
            return

    total_rows = result.total_matching_rows
    total_pages = max(1, (total_rows + page_size - 1) // page_size)

    # Offset recovery: if current page exceeds matching rows or rows returned empty while total_rows > 0
    if (current_page > total_pages or result.row_count == 0) and total_rows > 0 and offset > 0:
        current_page = 1
        st.session_state["current_page"] = 1
        st.session_state["page_num_input"] = 1
        spec.offset = 0
        try:
            result = engine.execute_query(spec)
        except Exception as e:
            st.error(f"Errore durante il recupero dei dati: {e}")
            return

    if current_page > total_pages:
        current_page = 1
        st.session_state["current_page"] = 1
        st.session_state["page_num_input"] = 1

    render_data_integrity_notices(engine, schema)

    # Status banner
    cache_badge = " ⚡ *(da cache risultati)*" if getattr(result, "from_cache", False) else ""
    count_prefix = "~" if getattr(result, "is_estimated_count", False) else ""
    count_suffix = " (stimate)" if getattr(result, "is_estimated_count", False) else ""
    st.info(
        f"**Risultati trovati:** `{count_prefix}{total_rows:,}{count_suffix}` righe corrispondenti  |  "
        f"**Tempo esecuzione:** `{result.execution_time_seconds * 1000:.1f} ms`{cache_badge}  |  "
        f"**Pagina:** `{current_page} di {total_pages}`"
    )

    # Render tabular preview with fallback for exotic Arrow types
    if result.row_count > 0:
        if result.table is not None:
            try:
                st.dataframe(result.table, use_container_width=True, height=450)
            except Exception:
                df_fallback = result.df if result.df is not None else pd.DataFrame(result.rows, columns=result.columns)
                st.dataframe(df_fallback.astype(str), use_container_width=True, height=450)
        elif result.df is not None and not result.df.empty:
            st.dataframe(result.df, use_container_width=True, height=450)
        elif result.rows:
            df = pd.DataFrame(result.rows, columns=result.columns)
            st.dataframe(df, use_container_width=True, height=450)
    else:
        st.warning("Nessun record trovato con i filtri correnti.")

    # Synchronize page_num_input safely before widget instantiation
    raw_input = st.session_state.get("page_num_input")
    if raw_input is None or int(raw_input) < 1 or int(raw_input) > total_pages or int(raw_input) != current_page:
        st.session_state["page_num_input"] = min(current_page, total_pages)

    # Pagination navigation bar with callbacks (avoids double query per page flip)
    nav_c1, nav_c2, nav_c3, _ = st.columns([1, 1, 2, 2])
    with nav_c1:
        st.button(
            "⬅️ Precedente",
            disabled=(current_page <= 1),
            use_container_width=True,
            on_click=_prev_page_callback,
        )

    with nav_c2:
        st.button(
            "Successiva ➡️",
            disabled=(current_page >= total_pages),
            use_container_width=True,
            on_click=_next_page_callback,
            args=(total_pages,),
        )

    with nav_c3:
        st.number_input(
            "Vai a pagina:",
            min_value=1,
            max_value=max(1, total_pages),
            step=1,
            key="page_num_input",
            on_change=_sync_page_input_callback,
            args=(total_pages,),
        )
