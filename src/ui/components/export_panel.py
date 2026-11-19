"""
Export Panel UI component.
Enables streaming out-of-core export of filtered datasets directly to disk or browser.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import streamlit as st

from src.core.models import (
    BooleanOperator,
    DatasetSchema,
    FilterGroup,
    FilterRule,
    QuerySpec,
)
from src.engine.duckdb_engine import DuckDBEngine


def _default_export_dir() -> Path:
    downloads = Path.home() / "Downloads"
    if downloads.exists():
        return downloads
    return Path.home()


@st.fragment
def render_export_panel(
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
    """Render export modal/section for filtered dataset."""
    st.markdown("#### 💾 Esportazione Dati Filtrati")
    st.caption("L'esportazione avviene in streaming diretto su disco.")

    apply_view_opts = st.checkbox(
        "Applica colonne visibili e ordinamento del Visualizzatore Dati",
        value=False,
        key="export_apply_viewer_opts",
    )

    selected_cols: list[str] | None = None
    order_by: list[tuple[str, bool]] | None = None
    if apply_view_opts:
        saved_cols = st.session_state.get("selected_viewer_cols")
        if saved_cols:
            valid_cols = [c for c in saved_cols if c in schema.column_names]
            if valid_cols:
                selected_cols = valid_cols
        sort_col = st.session_state.get("sort_col_select")
        if sort_col and sort_col != "(Nessun ordinamento)" and sort_col in schema.column_names:
            sort_dir = st.session_state.get("sort_dir_radio", "Crescente (ASC)")
            order_by = [(sort_col, "ASC" in sort_dir)]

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
    )

    with st.spinner("Calcolo righe corrispondenti per l'esportazione..."):
        try:
            total_matching = engine.count_matching_rows(spec)
        except Exception as e:
            if schema.source_format == "xml" and engine.current_sql_source is None:
                st.info(
                    "ℹ️ **Dataset XML non ancora indicizzato**: per esportare i dati filtrati, "
                    "avvia la conversione streaming cliccando su **'⚡ Indicizza XML in Parquet'** nella barra laterale."
                )
            else:
                st.error(f"Errore: {e}")
            return

    st.success(f"🎯 **{total_matching:,} record** selezionati e pronti per l'esportazione.")

    if total_matching == 0:
        st.warning("Nessun record corrisponde ai filtri selezionati. Modifica i filtri per esportare i dati.")
        return

    exp_c1, exp_c2 = st.columns([1, 2])

    with exp_c1:
        if "export_fmt_select" not in st.session_state:
            st.session_state["export_fmt_select"] = "CSV"
        export_fmt = st.selectbox(
            "Formato di esportazione:",
            options=["CSV", "Parquet", "JSON"],
            key="export_fmt_select",
        )

    ext = export_fmt.lower()
    default_filename = f"export_filtrato_{Path(schema.source_path).stem}.{ext}"
    default_path = str(_default_export_dir() / default_filename)

    if "export_path_input" not in st.session_state:
        st.session_state["export_path_input"] = default_path
        st.session_state["_prev_export_fmt"] = export_fmt
    else:
        prev_fmt = st.session_state.get("_prev_export_fmt")
        if prev_fmt != export_fmt:
            st.session_state["_prev_export_fmt"] = export_fmt
            raw_old = str(st.session_state.get("export_path_input", "")).strip()
            if raw_old:
                old_p = Path(raw_old)
                if old_p.name and old_p.name not in (".", ".."):
                    st.session_state["export_path_input"] = str(old_p.with_suffix(f".{ext}"))
                else:
                    st.session_state["export_path_input"] = default_path
            else:
                st.session_state["export_path_input"] = default_path

    with exp_c2:
        export_path = st.text_input(
            "Percorso di salvataggio file:",
            key="export_path_input",
        )

    current_export_fp = f"{spec.get_base_query_fingerprint()}|{ext}"

    if st.button("🚀 Avvia Esportazione Streaming su Disco", type="primary", use_container_width=True):
        raw_out = str(export_path or "").strip()
        if not raw_out:
            st.error("Inserisci un percorso di salvataggio valido.")
        else:
            target_path = Path(raw_out).expanduser()
            if target_path.name in ("", ".", "..") or (target_path.exists() and target_path.is_dir()):
                st.error("Il percorso indicato è una cartella o non contiene un nome file valido.")
            else:
                resolved_target = target_path.resolve()
                active_sources = {Path(p).resolve() for p in getattr(engine, "_current_files", []) if p}
                if schema.source_path:
                    active_sources.add(Path(schema.source_path).resolve())
                if resolved_target in active_sources:
                    st.error("Impossibile sovrascrivere il file sorgente del dataset attivo. Scegli un altro nome file.")
                else:
                    progress_bar = st.progress(0.0)
                    status_msg = st.empty()
                    with st.spinner(f"Esportazione streaming in corso in {export_fmt}..."):
                        try:
                            resolved_target.parent.mkdir(parents=True, exist_ok=True)

                            def _on_export_progress(f: float) -> None:
                                progress_bar.progress(f)

                            rows_done = engine.export_query(
                                spec,
                                str(resolved_target),
                                export_format=ext,
                                progress_callback=_on_export_progress,
                            )
                            file_size_mb = os.path.getsize(resolved_target) / (1024 * 1024)
                            st.session_state["last_export_path"] = str(resolved_target)
                            st.session_state["last_export_rows"] = rows_done
                            st.session_state["last_export_size_mb"] = file_size_mb
                            st.session_state["last_export_fmt"] = ext
                            st.session_state["last_export_fingerprint"] = current_export_fp
                            status_msg.empty()
                        except Exception as e:
                            status_msg.error(f"Errore durante l'esportazione: {e}")

    # Render export result only when matching file exists; flag if filters changed since export
    last_path = st.session_state.get("last_export_path")
    if last_path and os.path.isfile(last_path):
        is_stale = st.session_state.get("last_export_fingerprint") != current_export_fp
        live_size_mb = os.path.getsize(last_path) / (1024 * 1024)
        last_rows = st.session_state.get("last_export_rows", 0)
        last_fmt = st.session_state.get("last_export_fmt", "csv")

        if is_stale:
            st.warning(
                f"⚠️ I filtri o le opzioni sono cambiati rispetto all'ultima esportazione (`{Path(last_path).name}`). "
                "Avvia una nuova esportazione per aggiornare il file."
            )
        else:
            st.success(
                f"✅ Esportazione completata con successo!  \n"
                f"**File:** `{last_path}`  \n"
                f"**Righe:** `{last_rows:,}`  \n"
                f"**Dimensione:** `{live_size_mb:.2f} MB`"
            )
            col_reveal, col_dl = st.columns([1, 1])
            with col_reveal:
                if st.button("📂 Mostra nella cartella", use_container_width=True, key="reveal_export_file_btn"):
                    try:
                        if sys.platform == "darwin":
                            subprocess.run(["open", "-R", "--", last_path], check=False)
                        elif sys.platform == "win32":
                            norm = os.path.normpath(last_path)
                            subprocess.run(["explorer", f"/select,{norm}"], check=False)
                        else:
                            subprocess.run(["xdg-open", str(Path(last_path).parent)], check=False)
                    except Exception as ex:
                        st.warning(f"Impossibile aprire la cartella: {ex}")

            with col_dl:
                if live_size_mb <= 50.0 and st.checkbox(
                    f"📥 Download nel browser ({live_size_mb:.1f} MB)", key="prep_browser_dl"
                ):
                    with open(last_path, "rb") as f:
                        st.download_button(
                            label=f"⬇️ Scarica {Path(last_path).name}",
                            data=f.read(),
                            file_name=Path(last_path).name,
                            mime="text/csv" if last_fmt == "csv" else "application/octet-stream",
                            use_container_width=True,
                            key="persistent_download_btn",
                        )
