"""
Cache management UI component.
Displays disk space occupied by cache files and allows clearing cache safely.
"""

from __future__ import annotations

import contextlib
import gc
from typing import Any

import streamlit as st

from src.core.paths import clear_cache, format_bytes, get_cache_size_bytes
from src.ui.state_manager import clear_derived_results_state, reset_dataset_ui_state


@st.fragment
def render_cache_controls(engine: Any = None):
    """Render cache size indicator and clear cache action in sidebar."""
    size_bytes = get_cache_size_bytes()
    size_str = format_bytes(size_bytes)

    with st.expander("💾 Gestione Cache", expanded=False):
        st.write(f"Spazio su disco: **{size_str}**")
        st.caption("Include file Parquet convertiti e file di spillover.")

        active_schema = st.session_state.get("schema")
        is_active_xml = bool(active_schema and getattr(active_schema, "source_format", "") == "xml")
        if is_active_xml:
            st.caption("⚠️ L'eliminazione rimuoverà la cache Parquet del dataset XML attivo.")

        if st.button("🗑️ Svuota Cache", key="btn_clear_cache", use_container_width=True, disabled=(size_bytes == 0)):
            preserve_dirs = set()
            if engine is not None and getattr(engine, "instance_spill_dir", None) is not None:
                preserve_dirs.add(engine.instance_spill_dir)

            freed = clear_cache(preserve_spill_dirs=preserve_dirs)
            if engine is not None and getattr(engine, "instance_spill_dir", None) is not None:
                with contextlib.suppress(OSError):
                    engine.instance_spill_dir.mkdir(parents=True, exist_ok=True)
            gc.collect()

            active_path = st.session_state.get("active_dataset_path")
            clear_derived_results_state()
            if engine is not None and active_path and st.session_state.get("schema") is not None:
                try:
                    if is_active_xml:
                        reset_dataset_ui_state()
                    else:
                        st.session_state["current_page"] = 1
                        if "page_num_input" in st.session_state:
                            st.session_state["page_num_input"] = 1
                    new_schema = engine.connect_dataset(active_path)
                    st.session_state["schema"] = new_schema
                    st.session_state["active_dataset_path"] = active_path
                    st.session_state["_active_files_sig"] = getattr(engine, "_current_files_sig", None)
                except Exception as e:
                    st.session_state["schema"] = None
                    st.error(f"Errore nel ricaricare il dataset attivo dopo lo svuotamento cache: {e}")
            gc.collect()
            st.session_state["_toast_msg"] = f"Cache svuotata ({format_bytes(freed)} liberati)."
            st.rerun()
