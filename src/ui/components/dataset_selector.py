"""
Dataset selector UI component.
Allows users to load CSV, Parquet, or XML datasets from local paths or presets.
"""

from __future__ import annotations

import os
import shutil
import sys

import streamlit as st

from src.adapters.detector import DatasetDetector
from src.adapters.xml_adapter import XmlAdapter
from src.core.models import DatasetSchema
from src.engine.duckdb_engine import DuckDBEngine
from src.ui.file_picker import pick_system_file, pick_system_folder
from src.ui.state_manager import clear_derived_results_state, reset_dataset_ui_state


def _is_xml_cache_complete(cache_path, total_xml_files: int) -> tuple[bool, int]:
    """Require valid manifest.json alongside Parquet parts; count partial part_<idx> files otherwise."""
    if total_xml_files <= 0 or not cache_path.exists():
        return False, 0

    if XmlAdapter.has_valid_cache(cache_path, expected_files=total_xml_files):
        return True, total_xml_files

    existing_parts: set[int] = set()
    for pf in cache_path.glob("**/*.parquet"):
        try:
            part_num = int(pf.name.split("_")[1])
            existing_parts.add(part_num)
        except (IndexError, ValueError):
            pass
    indexed_count = min(len(existing_parts), max(0, total_xml_files - 1)) if existing_parts else 0
    return False, indexed_count


def render_dataset_selector(engine: DuckDBEngine) -> DatasetSchema | None:
    """Render dataset loader, native file/folder pickers, and handle connection state."""
    st.sidebar.markdown("### 📂 Selezione Dataset")

    # Native OS File & Folder Pickers
    st.sidebar.caption("Seleziona da Esplora Risorse / Finder:")
    picker_col1, picker_col2 = st.sidebar.columns(2)
    with picker_col1:
        if picker_col1.button(
            "📁 Cartella",
            key="btn_pick_folder",
            use_container_width=True,
            help="Apri finestra nativa per selezionare una cartella",
        ):
            selected_folder = pick_system_folder("Seleziona la cartella del dataset")
            if selected_folder:
                st.session_state["dataset_path"] = selected_folder
                st.session_state["dataset_path_input"] = selected_folder
                st.session_state["trigger_load"] = True
                st.rerun()

    with picker_col2:
        if picker_col2.button(
            "📄 File",
            key="btn_pick_file",
            use_container_width=True,
            help="Apri finestra nativa per selezionare un file",
        ):
            selected_file = pick_system_file("Seleziona il file del dataset")
            if selected_file:
                st.session_state["dataset_path"] = selected_file
                st.session_state["dataset_path_input"] = selected_file
                st.session_state["trigger_load"] = True
                st.rerun()

    # Quick test presets (development mode only, excluded in production)
    is_prod = getattr(sys, "frozen", False) or os.getenv("GRABBER_ENV", "").lower() == "production"
    if not is_prod:
        presets = {
            "Test CSV": "data/test1",
            "Test XML": "data/annihilation_test",
        }
        available_presets = {k: v for k, v in presets.items() if os.path.exists(v)}
        if available_presets:
            st.sidebar.caption("Scorciatoie test (Dev):")
            preset_cols = st.sidebar.columns(len(available_presets))
            for i, (name, path) in enumerate(available_presets.items()):
                if preset_cols[i].button(name, key=f"preset_{i}", use_container_width=True):
                    st.session_state["dataset_path"] = path
                    st.session_state["dataset_path_input"] = path
                    st.session_state["trigger_load"] = True

    default_path = "" if is_prod else ("data/test1" if os.path.exists("data/test1") else "")
    committed_path = st.session_state.get("dataset_path", default_path)
    if "dataset_path_input" not in st.session_state:
        st.session_state["dataset_path_input"] = committed_path
    path_input = st.sidebar.text_input(
        "Percorso file o cartella:",
        key="dataset_path_input",
        help="Inserisci il percorso assoluto o relativo di un file (.csv, .parquet, .xml) o cartella.",
    )

    load_clicked = st.sidebar.button("Carica Dataset", type="primary", use_container_width=True)

    if load_clicked or st.session_state.get("trigger_load", False):
        st.session_state["trigger_load"] = False
        st.session_state["dataset_path"] = path_input
        committed_path = path_input

        with st.sidebar.status("Connessione e scansione schema in corso...", expanded=True) as status:
            try:
                loaded_schema = engine.connect_dataset(committed_path)
                reset_dataset_ui_state()
                st.session_state["schema"] = loaded_schema
                st.session_state["active_dataset_path"] = committed_path
                status.update(label="Dataset caricato con successo!", state="complete", expanded=False)
            except Exception as e:
                status.update(label="Errore nel caricamento", state="error", expanded=True)
                st.sidebar.error(f"Errore: {e!s}")
                st.session_state["schema"] = None
                st.session_state["active_dataset_path"] = None
                return None
    elif (
        committed_path
        and os.path.exists(committed_path)
        and (
            engine.current_dataset_path != committed_path
            or (
                not engine.has_active_view()
                and not (
                    engine.current_schema is not None
                    and engine.current_schema.source_format == "xml"
                    and engine.current_sql_source is None
                )
            )
        )
    ):
        try:
            synced_schema = engine.connect_dataset(committed_path)
            if st.session_state.get("active_dataset_path") != committed_path:
                reset_dataset_ui_state()
            st.session_state["schema"] = synced_schema
            st.session_state["active_dataset_path"] = committed_path
        except Exception:
            pass

    active_schema: DatasetSchema | None = st.session_state.get("schema")

    if active_schema:
        try:
            if active_schema.source_format == "xml":
                analysis = DatasetDetector.analyze_path(active_schema.source_path)
                total_xml_files = len(analysis["files"])
                cache_path = engine.xml_adapter.get_cache_path(analysis["files"])
                is_fully_indexed, indexed_count = _is_xml_cache_complete(cache_path, total_xml_files)

                if not is_fully_indexed:
                    if indexed_count > 0:
                        st.sidebar.warning(
                            f"⚠️ **Indicizzazione parziale**: trovati {indexed_count} su {total_xml_files} file convertiti. "
                            "Riavvia per completare l'indicizzazione su tutti i file."
                        )
                        btn_label = f"⚡ Riavvia / Completa Indicizzazione ({indexed_count}/{total_xml_files} file)"
                    else:
                        st.sidebar.warning(
                            "⚠️ **Dataset XML non indicizzato**. Per abilitare query analitiche interattive ad alte prestazioni, "
                            "è richiesta l'indicizzazione streaming in cache Parquet."
                        )
                        btn_label = "⚡ Indicizza XML in Parquet (Multi-Core)"

                    if st.sidebar.button(btn_label, type="primary", use_container_width=True):
                        _run_xml_indexing(engine, active_schema, clean_cache=(indexed_count > 0))
                else:
                    st.sidebar.success(
                        f"⚡ **Cache Parquet attiva**: {total_xml_files}/{total_xml_files} file indicizzati."
                    )
                    with st.sidebar.expander("🔄 Re-indicizza / Aggiorna Cache XML", expanded=False):
                        st.caption("Usa questo pulsante per rigenerare la cache Parquet da zero.")
                        if st.button("Riavvia indicizzazione XML da zero", key="btn_reindex_xml", use_container_width=True):
                            _run_xml_indexing(engine, active_schema, clean_cache=True)

            elif active_schema.source_format == "csv":
                analysis = DatasetDetector.analyze_path(active_schema.source_path)
                cache_path = engine.csv_adapter.get_cache_path(analysis["files"])
                is_indexed = engine.csv_adapter.has_valid_cache(cache_path, expected_files=len(analysis["files"]))

                if not is_indexed:
                    st.sidebar.info(
                        "💡 **Ottimizzazione prestazioni**: indicizza questo CSV in formato Parquet compresso per "
                        "velocizzare i caricamenti e gli ordinamenti fino a 20x."
                    )
                    if st.sidebar.button(
                        "⚡ Indicizza CSV in Parquet (Ultra-Fast)",
                        key="btn_index_csv",
                        use_container_width=True,
                    ):
                        _run_csv_indexing(engine, active_schema)
                else:
                    st.sidebar.success("⚡ **Cache Parquet attiva**: query e filtri ultra-rapidi.")
                    with st.sidebar.expander("🔄 Re-indicizza / Aggiorna Cache CSV", expanded=False):
                        st.caption("Usa questi controlli per rigenerare o eliminare la cache Parquet di questo CSV.")
                        if st.button("Riavvia indicizzazione CSV da zero", key="btn_reindex_csv", use_container_width=True):
                            _run_csv_indexing(engine, active_schema, clean_cache=True)
                        if st.button("🗑️ Rimuovi cache di questo CSV", key="btn_remove_csv_cache", use_container_width=True):
                            shutil.rmtree(cache_path, ignore_errors=True)
                            clear_derived_results_state()
                            st.session_state["current_page"] = 1
                            if "page_num_input" in st.session_state:
                                st.session_state["page_num_input"] = 1
                            new_schema = engine.connect_dataset(active_schema.source_path)
                            st.session_state["schema"] = new_schema
                            st.session_state["_active_files_sig"] = getattr(engine, "_current_files_sig", None)
                            st.session_state["_toast_msg"] = (
                                "Cache rimossa. Il dataset è tornato in lettura diretta da CSV."
                            )
                            st.rerun()
        except Exception as e:
            st.sidebar.error(f"Errore verifica stato cache/file: {e}")

        # Display metadata card
        st.sidebar.markdown("---")
        st.sidebar.markdown(f"**Formato:** `{active_schema.source_format.upper()}`")
        st.sidebar.markdown(f"**File totali:** `{active_schema.file_count}`")
        if active_schema.total_size_bytes is not None:
            size_gb = active_schema.total_size_bytes / (1024 ** 3)
            size_mb = active_schema.total_size_bytes / (1024 ** 2)
            size_str = f"{size_gb:.2f} GB" if size_gb >= 1.0 else f"{size_mb:.1f} MB"
            st.sidebar.markdown(f"**Dimensione su disco:** `{size_str}`")
        if active_schema.row_count_estimate is not None:
            is_est = bool(getattr(active_schema, "row_count_is_estimated", False))
            label = "Righe stimate" if is_est else "Righe totali"
            prefix = "~" if is_est else ""
            st.sidebar.markdown(f"**{label}:** `{prefix}{active_schema.row_count_estimate:,}`")
        st.sidebar.markdown(f"**Colonne:** `{len(active_schema.columns)}`")

    st.sidebar.divider()
    return active_schema


def _run_xml_indexing(engine: DuckDBEngine, schema: DatasetSchema, clean_cache: bool = False) -> None:
    """Run parallel streaming XML conversion with real-time UI progress updates."""
    progress_bar = st.sidebar.progress(0.0)
    status_text = st.sidebar.empty()
    total_mb = (schema.total_size_bytes or 0) / (1024 * 1024)

    def on_progress(frac: float, bytes_done: int, rows_done: int) -> None:
        progress_bar.progress(min(1.0, frac))
        mb_done = bytes_done / (1024 * 1024)
        if total_mb > 0:
            status_text.caption(
                f"Elaborati: {mb_done:.1f} MB di {total_mb:.1f} MB ({frac * 100:.1f}%) | {rows_done:,} record"
            )
        else:
            status_text.caption(f"Elaborati: {mb_done:.1f} MB | {rows_done:,} record")

    try:
        with st.spinner("Conversione streaming multi-core in corso..."):
            engine.index_xml_dataset(progress_callback=on_progress, clean_cache=clean_cache)
        clear_derived_results_state()
        if engine.current_schema is not None:
            st.session_state["schema"] = engine.current_schema
        st.session_state["_toast_msg"] = "Indicizzazione XML completata con successo!"
        st.rerun()
    except Exception as e:
        st.sidebar.error(f"Errore durante l'indicizzazione XML: {e}")


def _run_csv_indexing(engine: DuckDBEngine, schema: DatasetSchema, clean_cache: bool = False) -> None:
    """Run fast native DuckDB CSV-to-Parquet conversion with UI progress updates."""
    progress_bar = st.sidebar.progress(0.0)
    status_text = st.sidebar.empty()

    def on_progress(frac: float) -> None:
        progress_bar.progress(min(1.0, frac))
        if frac < 1.0:
            status_text.caption(f"Conversione in corso... ({int(frac * 100)}%)")
        else:
            status_text.caption("Conversione completata!")

    try:
        with st.spinner("Conversione vettorializzata CSV in Parquet (ZSTD)..."):
            engine.index_csv_dataset(progress_callback=on_progress, clean_cache=clean_cache)
        clear_derived_results_state()
        if engine.current_schema is not None:
            st.session_state["schema"] = engine.current_schema
        st.session_state["_toast_msg"] = "Indicizzazione CSV completata con successo!"
        st.rerun()
    except Exception as e:
        st.sidebar.error(f"Errore durante l'indicizzazione CSV: {e}")
