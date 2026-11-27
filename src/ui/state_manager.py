"""
UI Session State Lifecycle Manager.
Handles cleanup and synchronization of session state when switching datasets.
"""

from __future__ import annotations

import gc
from typing import Any

import streamlit as st

# List of explicit keys that depend on dataset schema or column names
DATASET_DEPENDENT_KEYS = [
    "selected_viewer_cols",
    "viewer_cols_multiselect",
    "sort_col_select",
    "sort_dir_radio",
    "current_page",
    "page_num_input",
    "global_search_val",
    "input_global_search",
    "global_search_cols_val",
    "multiselect_global_search_cols",
    "global_search_logic_val",
    "radio_global_search_logic",
    "filter_entries",
    "filter_groups_state",
    "filter_groups_comb_logic",
    "radio_filter_groups_comb_logic",
    "filter_comb_logic_val",
    "radio_filter_comb_logic",
    "active_filters",
    "_prev_filter_signature",
    "agg_group_by_cols",
    "agg_sum_col",
    "agg_avg_col",
    "agg_min_col",
    "agg_max_col",
    "agg_distinct_col",
    "distinct_col_sel",
    "export_path_input",
    "export_fmt_select",
    "last_export_path",
    "last_export_size_mb",
    "last_export_rows",
    "last_export_fmt",
    "last_export_fingerprint",
    "_prev_export_fmt",
    "page_size_select",
    "agg_limit_input",
    "agg_chk_count",
    "persistent_download_btn",
    "prep_browser_dl",
    "last_agg_df",
    "last_agg_cols",
    "last_agg_time",
    "last_agg_fingerprint",
    "last_agg_total_groups",
    "last_agg_spec",
    "last_distinct_df",
    "last_distinct_fingerprint",
    "last_distinct_total_values",
    "last_distinct_spec",
    "ignored_filter_labels",
    "export_apply_viewer_opts",
]


# Prefixes for dynamically generated filter row and group widget keys
ENTRY_WIDGET_PREFIXES = (
    "col_sel_",
    "op_sel_",
    "val_min_",
    "val_max_",
    "val_multi_",
    "val_single_",
    "val_date_min_",
    "val_date_max_",
    "val_date_single_",
    "val_bool_",
    "term_logic_",
    "del_btn_",
)

GROUP_WIDGET_PREFIXES = (
    "radio_grp_logic_",
    "del_grp_btn_",
    "add_cond_btn_",
)

DYNAMIC_WIDGET_PREFIXES = ENTRY_WIDGET_PREFIXES + GROUP_WIDGET_PREFIXES


def clear_entry_value_widget_keys(entry_id: str) -> None:
    """Clear only value/operator widget state for a filter entry (preserving column selector)."""
    for prefix in (
        "op_sel_",
        "val_min_",
        "val_max_",
        "val_multi_",
        "val_single_",
        "val_date_min_",
        "val_date_max_",
        "val_date_single_",
        "val_bool_",
        "term_logic_",
    ):
        k = f"{prefix}{entry_id}"
        if k in st.session_state:
            del st.session_state[k]


def clear_entry_widget_keys(entry_id: str) -> None:
    """Remove all Streamlit widget state keys associated with a filter entry."""
    for prefix in ENTRY_WIDGET_PREFIXES:
        k = f"{prefix}{entry_id}"
        if k in st.session_state:
            del st.session_state[k]


def clear_group_widget_keys(grp: dict[str, Any]) -> None:
    """Remove all Streamlit widget state keys for a filter group and its entries."""
    grp_id = grp.get("id", "")
    if grp_id:
        for prefix in GROUP_WIDGET_PREFIXES:
            k = f"{prefix}{grp_id}"
            if k in st.session_state:
                del st.session_state[k]
    for entry in grp.get("entries", []):
        eid = entry.get("id")
        if eid:
            clear_entry_widget_keys(eid)


def clear_derived_results_state() -> None:
    """Clear cached aggregation, distinct, and export results (e.g. after cache invalidation/re-indexing)."""
    for key in (
        "last_agg_df",
        "last_agg_cols",
        "last_agg_time",
        "last_agg_fingerprint",
        "last_agg_total_groups",
        "last_agg_spec",
        "last_distinct_df",
        "last_distinct_fingerprint",
        "last_distinct_total_values",
        "last_distinct_spec",
        "last_export_path",
        "last_export_size_mb",
        "last_export_rows",
        "last_export_fmt",
        "last_export_fingerprint",
        "persistent_download_btn",
        "prep_browser_dl",
    ):
        st.session_state.pop(key, None)


def render_data_integrity_notices(engine: Any, schema: Any) -> None:
    """Render shared notices for widened CSV columns and ingestion warnings."""
    widened = getattr(engine, "widened_columns", None) or []
    if widened and getattr(schema, "source_format", None) == "csv":
        st.caption(
            "ℹ️ Colonne con valori non compatibili con il tipo rilevato (es. 'N/D') lette come testo, "
            "senza scartare righe: "
            + ", ".join(f"`{c}`" for c in widened)
            + ". Filtri e aggregazioni numeriche/temporali ignorano i soli valori non convertibili."
        )
    for warn in getattr(engine, "dataset_warnings", None) or []:
        st.warning(f"⚠️ {warn}")


def reset_dataset_ui_state() -> None:
    """
    Purge all dataset-specific session state keys when switching datasets.
    Ensures no stale column names, filter rules, sort settings, or pagination
    persist from the previous dataset.
    """
    for key in list(st.session_state.keys()):
        if not isinstance(key, str):
            continue
        if any(key.startswith(prefix) for prefix in DYNAMIC_WIDGET_PREFIXES) or key in DATASET_DEPENDENT_KEYS:
            del st.session_state[key]

    # Reset default filter entries list
    st.session_state["filter_entries"] = []
    st.session_state["active_filters"] = []
    st.session_state["current_page"] = 1

    # Reclaim deallocated heap memory
    gc.collect()
