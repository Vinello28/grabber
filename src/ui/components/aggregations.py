"""
Aggregations and Group By UI component.
Enables ad-hoc multi-column grouping, distinct counts, and metric summarization.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from pathlib import Path

import pandas as pd
import streamlit as st

from src.core.models import (
    AggregationFunc,
    AggregationRule,
    BooleanOperator,
    DatasetSchema,
    FilterGroup,
    FilterRule,
    QuerySpec,
)
from src.engine.duckdb_engine import DuckDBEngine
from src.ui.state_manager import render_data_integrity_notices


def _unique_alias(base: str, used: set[str]) -> str:
    candidate = base
    idx = 1
    while candidate in used:
        candidate = f"{base}_agg" if idx == 1 else f"{base}_agg{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _df_to_stata_safe_csv(df: pd.DataFrame) -> bytes:
    """Serialize a DataFrame to CSV quoting string values (preserving leading zeros like '0012')."""
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
    writer.writerow([str(c) for c in df.columns])
    for row in df.itertuples(index=False, name=None):
        writer.writerow(["" if pd.isna(v) else v for v in row])
    return buf.getvalue().encode("utf-8")


@st.fragment
def render_aggregations(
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
    """Render interactive Group By, metrics and distinct analysis tab."""
    st.markdown("#### 📊 Raggruppamenti & Analisi Aggregata (Group By / Distinct)")
    st.caption("Le aggregazioni vengono calcolate in streaming considerando i filtri attualmente attivi.")

    ignored_filters = st.session_state.get("ignored_filter_labels") or []
    has_ignored = bool(ignored_filters)
    if has_ignored:
        st.error(
            "🚫 **Aggregazioni ed esportazione bloccate**: sono presenti filtri non validi o incompleti che NON vengono "
            "applicati alla query (" + "; ".join(f"`{lbl}`" for lbl in ignored_filters) + "). "
            "Correggi o rimuovi queste condizioni prima di eseguire o esportare aggregazioni."
        )

    all_cols = schema.column_names
    numeric_cols = [c.name for c in schema.columns if c.is_numeric()]
    current_filter_fp = QuerySpec(
        filters=filters,
        filter_logic=filter_logic,
        filter_groups=filter_groups,
        filter_group_logic=filter_group_logic,
        global_search=global_search,
        global_search_columns=global_search_cols,
        global_search_logic=global_search_logic,
    ).get_filter_fingerprint()
    ds_identity = (
        getattr(engine, "current_dataset_path", None) or schema.source_path,
        bool(getattr(engine, "_using_parquet_cache", False)),
        getattr(engine, "_current_files_sig", None) or "",
    )

    tab_group, tab_distinct = st.tabs(["Raggruppamento Multi-Colonna", "Valori Distinti (Distinct)"])

    # 1. GROUP BY TAB
    with tab_group:
        col_g1, col_g2 = st.columns([1, 1])

        if "agg_group_by_cols" not in st.session_state:
            st.session_state["agg_group_by_cols"] = [all_cols[0]] if all_cols else []
        else:
            st.session_state["agg_group_by_cols"] = [
                c for c in st.session_state["agg_group_by_cols"] if c in all_cols
            ]

        with col_g1:
            group_cols = st.multiselect(
                "Colonne di Raggruppamento (Group By):",
                options=all_cols,
                key="agg_group_by_cols",
            )

        with col_g2:
            if "agg_limit_input" not in st.session_state:
                st.session_state["agg_limit_input"] = 50
            limit_rows = st.number_input(
                "Numero massimo di gruppi:",
                min_value=5,
                max_value=10000,
                step=10,
                key="agg_limit_input",
            )

        st.markdown("##### Metriche da Calcolare")
        metric_c1, metric_c2, metric_c3 = st.columns(3)
        metric_c4, metric_c5, metric_c6 = st.columns(3)

        num_options = ["(Nessuna)"] + numeric_cols
        minmax_options = ["(Nessuna)"] + all_cols
        dist_options = ["(Nessuna)"] + all_cols

        for key, opts in (
            ("agg_sum_col", num_options),
            ("agg_avg_col", num_options),
            ("agg_min_col", minmax_options),
            ("agg_max_col", minmax_options),
            ("agg_distinct_col", dist_options),
        ):
            if key not in st.session_state or st.session_state[key] not in opts:
                st.session_state[key] = "(Nessuna)"

        if "agg_chk_count" not in st.session_state:
            st.session_state["agg_chk_count"] = True

        with metric_c1:
            add_count = st.checkbox("Conteggio record (COUNT)", key="agg_chk_count")
        with metric_c2:
            sum_col = st.selectbox("Somma (SUM):", options=num_options, key="agg_sum_col")
        with metric_c3:
            distinct_col = st.selectbox("Valori unici (COUNT DISTINCT):", options=dist_options, key="agg_distinct_col")
        with metric_c4:
            avg_col = st.selectbox("Media (AVG):", options=num_options, key="agg_avg_col")
        with metric_c5:
            min_col = st.selectbox("Minimo (MIN):", options=minmax_options, key="agg_min_col")
        with metric_c6:
            max_col = st.selectbox("Massimo (MAX):", options=minmax_options, key="agg_max_col")

        current_agg_fp = json.dumps(
            {
                "ds": ds_identity,
                "filter_fp": current_filter_fp,
                "group_cols": list(group_cols),
                "limit": int(limit_rows),
                "count": bool(add_count),
                "sum": sum_col,
                "avg": avg_col,
                "min": min_col,
                "max": max_col,
                "distinct": distinct_col,
            },
            sort_keys=True,
            default=str,
        )

        if st.button("🚀 Esegui Raggruppamento", type="primary", use_container_width=True, disabled=has_ignored):
            if not group_cols:
                st.warning("Seleziona almeno una colonna di raggruppamento.")
            else:
                used_aliases = set(group_cols)
                aggs: list[AggregationRule] = []
                if add_count:
                    aggs.append(
                        AggregationRule(column="*", func=AggregationFunc.COUNT, alias=_unique_alias("conteggio", used_aliases))
                    )
                if sum_col != "(Nessuna)":
                    aggs.append(
                        AggregationRule(column=sum_col, func=AggregationFunc.SUM, alias=_unique_alias(f"somma_{sum_col}", used_aliases))
                    )
                if avg_col != "(Nessuna)":
                    aggs.append(
                        AggregationRule(column=avg_col, func=AggregationFunc.AVG, alias=_unique_alias(f"media_{avg_col}", used_aliases))
                    )
                if min_col != "(Nessuna)":
                    aggs.append(
                        AggregationRule(column=min_col, func=AggregationFunc.MIN, alias=_unique_alias(f"min_{min_col}", used_aliases))
                    )
                if max_col != "(Nessuna)":
                    aggs.append(
                        AggregationRule(column=max_col, func=AggregationFunc.MAX, alias=_unique_alias(f"max_{max_col}", used_aliases))
                    )
                if distinct_col != "(Nessuna)":
                    aggs.append(
                        AggregationRule(column=distinct_col, func=AggregationFunc.COUNT_DISTINCT, alias=_unique_alias(f"unici_{distinct_col}", used_aliases))
                    )

                if not aggs:
                    st.warning("Seleziona almeno una metrica da calcolare (es. COUNT, SUM, AVG, MIN, MAX o COUNT DISTINCT).")
                else:
                    spec = QuerySpec(
                        filters=filters,
                        filter_logic=filter_logic,
                        filter_groups=filter_groups,
                        filter_group_logic=filter_group_logic,
                        global_search=global_search,
                        global_search_columns=global_search_cols,
                        global_search_logic=global_search_logic,
                        group_by_columns=group_cols,
                        aggregations=aggs,
                        limit=int(limit_rows),
                    )

                    with st.spinner("Calcolo aggregazioni out-of-core in corso..."):
                        try:
                            res = engine.execute_query(spec, use_cache=False)
                            if res.row_count > 0:
                                df_agg = res.df if res.df is not None else pd.DataFrame(res.rows, columns=res.columns)
                                st.session_state["last_agg_df"] = df_agg
                                st.session_state["last_agg_cols"] = group_cols
                                st.session_state["last_agg_time"] = res.execution_time_seconds
                                st.session_state["last_agg_fingerprint"] = current_agg_fp
                                st.session_state["last_agg_total_groups"] = res.total_matching_rows
                                st.session_state["last_agg_spec"] = spec
                            else:
                                st.session_state["last_agg_df"] = None
                                st.session_state.pop("last_agg_total_groups", None)
                                st.session_state.pop("last_agg_spec", None)
                                st.info("Nessun dato per i parametri specificati.")
                        except Exception as e:
                            st.session_state["last_agg_df"] = None
                            st.session_state.pop("last_agg_total_groups", None)
                            st.session_state.pop("last_agg_spec", None)
                            if schema.source_format == "xml" and engine.current_sql_source is None:
                                st.info(
                                    "ℹ️ **Dataset XML non ancora indicizzato**: per calcolare raggruppamenti e aggregazioni, "
                                    "avvia la conversione streaming cliccando su **'⚡ Indicizza XML in Parquet'** nella barra laterale."
                                )
                            else:
                                st.error(f"Errore durante l'aggregazione: {e}")

        render_data_integrity_notices(engine, schema)

        # Render persistent aggregation result if available
        last_agg = st.session_state.get("last_agg_df")
        if last_agg is not None and not last_agg.empty:
            is_agg_stale = st.session_state.get("last_agg_fingerprint") != current_agg_fp
            if is_agg_stale:
                st.warning(
                    "⚠️ I filtri, le metriche o il dataset sono cambiati: riesegui il raggruppamento per aggiornare "
                    "ed esportare questi risultati."
                )
                st.dataframe(last_agg, use_container_width=True)
            else:
                exec_time = st.session_state.get("last_agg_time", 0.0)
                total_groups = int(st.session_state.get("last_agg_total_groups") or len(last_agg))
                st.success(f"Calcolo completato in {exec_time:.3f} secondi!")
                if total_groups > len(last_agg):
                    st.warning(
                        f"⚠️ **Risultato troncato dal limite di visualizzazione**: mostrati **{len(last_agg):,}** "
                        f"su **{total_groups:,}** gruppi totali. Aumenta il limite o usa l'esportazione completa."
                    )
                st.dataframe(last_agg, use_container_width=True)

                dl_label = (
                    f"📥 Scarica Anteprima Top {len(last_agg):,} di {total_groups:,} (CSV)"
                    if total_groups > len(last_agg)
                    else "📥 Esporta Aggregazione (CSV)"
                )
                dl_col1, dl_col2 = st.columns([1, 1])
                with dl_col1:
                    st.download_button(
                        label=dl_label,
                        data=_df_to_stata_safe_csv(last_agg),
                        file_name="aggregazione.csv",
                        mime="text/csv",
                        key="dl_agg_csv_btn",
                        disabled=has_ignored,
                    )
                last_agg_spec = st.session_state.get("last_agg_spec")
                if total_groups > len(last_agg) and last_agg_spec is not None:
                    with dl_col2:
                        if st.button(
                            f"💾 Esporta TUTTI i {total_groups:,} gruppi su disco (CSV)",
                            key="btn_export_full_agg",
                            disabled=has_ignored,
                        ):
                            dl_dir = Path.home() / "Downloads"
                            out_dir = dl_dir if dl_dir.exists() else Path.home()
                            out_path = out_dir / f"aggregazione_completa_{Path(schema.source_path).stem}.csv"
                            try:
                                full_spec = replace(last_agg_spec, limit=None, offset=None)
                                n_exp = engine.export_query(
                                    full_spec, str(out_path), export_format="csv", force_quote_text=True
                                )
                                st.success(f"✅ Esportati tutti i {n_exp:,} gruppi in `{out_path}`")
                            except Exception as ex:
                                st.error(f"Errore esportazione completa: {ex}")

                last_cols = st.session_state.get("last_agg_cols", [])
                if len(last_cols) == 1 and len(last_agg.columns) > 1:
                    try:
                        group_col_name = last_agg.columns[0]
                        primary_metric = last_agg.columns[1]
                        chart_src = last_agg[[group_col_name, primary_metric]].head(20).copy()
                        chart_src[group_col_name] = chart_src[group_col_name].fillna("(Vuoto)").astype(str)
                        chart_src[primary_metric] = pd.to_numeric(chart_src[primary_metric], errors="coerce")
                        chart_src = chart_src.dropna(subset=[primary_metric])
                        if not chart_src.empty:
                            chart_df = chart_src.set_index(group_col_name)[[primary_metric]]
                            st.bar_chart(chart_df)
                    except Exception:
                        pass

    # 2. DISTINCT TAB
    with tab_distinct:
        if "distinct_col_sel" in st.session_state and st.session_state["distinct_col_sel"] not in all_cols:
            if all_cols:
                st.session_state["distinct_col_sel"] = all_cols[0]
            else:
                del st.session_state["distinct_col_sel"]

        sel_dist_col = st.selectbox(
            "Seleziona colonna per visualizzare valori distinti:",
            options=all_cols,
            key="distinct_col_sel",
        )
        max_dist_vals = st.slider(
            "Numero massimo di valori da recuperare:",
            min_value=10,
            max_value=500,
            value=100,
        )
        current_dist_fp = json.dumps(
            {
                "ds": ds_identity,
                "filter_fp": current_filter_fp,
                "col": sel_dist_col,
                "limit": int(max_dist_vals),
            },
            sort_keys=True,
            default=str,
        )

        if st.button("🔍 Mostra Valori Distinti", key="btn_fetch_distinct", disabled=has_ignored):
            if not sel_dist_col or not all_cols:
                st.warning("Nessuna colonna disponibile per l'analisi distinta.")
            else:
                freq_alias = _unique_alias("frequenza", {sel_dist_col})
                spec = QuerySpec(
                    filters=filters,
                    filter_logic=filter_logic,
                    filter_groups=filter_groups,
                    filter_group_logic=filter_group_logic,
                    global_search=global_search,
                    global_search_columns=global_search_cols,
                    global_search_logic=global_search_logic,
                    group_by_columns=[sel_dist_col],
                    aggregations=[AggregationRule(column="*", func=AggregationFunc.COUNT, alias=freq_alias)],
                    limit=max_dist_vals,
                )
                with st.spinner("Ricerca valori distinti..."):
                    try:
                        res = engine.execute_query(spec, use_cache=False)
                        if res.row_count > 0:
                            df_dist = res.df if res.df is not None else pd.DataFrame(res.rows, columns=res.columns)
                            st.session_state["last_distinct_df"] = df_dist
                            st.session_state["last_distinct_fingerprint"] = current_dist_fp
                            st.session_state["last_distinct_total_values"] = res.total_matching_rows
                            st.session_state["last_distinct_spec"] = spec
                        else:
                            st.session_state["last_distinct_df"] = None
                            st.session_state.pop("last_distinct_total_values", None)
                            st.session_state.pop("last_distinct_spec", None)
                            st.info("Nessun valore trovato.")
                    except Exception as e:
                        st.session_state["last_distinct_df"] = None
                        st.session_state.pop("last_distinct_total_values", None)
                        st.session_state.pop("last_distinct_spec", None)
                        if schema.source_format == "xml" and engine.current_sql_source is None:
                            st.info(
                                "ℹ️ **Dataset XML non ancora indicizzato**: per visualizzare i valori distinti, "
                                "avvia la conversione streaming cliccando su **'⚡ Indicizza XML in Parquet'** nella barra laterale."
                            )
                        else:
                            st.error(f"Errore: {e}")

        render_data_integrity_notices(engine, schema)

        last_dist = st.session_state.get("last_distinct_df")
        if last_dist is not None and not last_dist.empty:
            is_dist_stale = st.session_state.get("last_distinct_fingerprint") != current_dist_fp
            if is_dist_stale:
                st.warning(
                    "⚠️ I filtri, la colonna o il dataset sono cambiati: riesegui la ricerca per aggiornare "
                    "ed esportare i valori distinti."
                )
                st.dataframe(last_dist, use_container_width=True)
            else:
                total_distinct = int(st.session_state.get("last_distinct_total_values") or len(last_dist))
                if total_distinct > len(last_dist):
                    st.warning(
                        f"⚠️ **Risultato troncato dal limite di visualizzazione**: mostrati **{len(last_dist):,}** "
                        f"su **{total_distinct:,}** valori distinti totali."
                    )
                st.dataframe(last_dist, use_container_width=True)

                dist_dl_label = (
                    f"📥 Scarica Anteprima Top {len(last_dist):,} di {total_distinct:,} (CSV)"
                    if total_distinct > len(last_dist)
                    else "📥 Esporta Valori Distinti (CSV)"
                )
                d_col1, d_col2 = st.columns([1, 1])
                with d_col1:
                    st.download_button(
                        label=dist_dl_label,
                        data=_df_to_stata_safe_csv(last_dist),
                        file_name="valori_distinti.csv",
                        mime="text/csv",
                        key="dl_distinct_csv_btn",
                        disabled=has_ignored,
                    )
                last_dist_spec = st.session_state.get("last_distinct_spec")
                if total_distinct > len(last_dist) and last_dist_spec is not None:
                    with d_col2:
                        if st.button(
                            f"💾 Esporta TUTTI i {total_distinct:,} valori distinti su disco (CSV)",
                            key="btn_export_full_distinct",
                            disabled=has_ignored,
                        ):
                            dl_dir = Path.home() / "Downloads"
                            out_dir = dl_dir if dl_dir.exists() else Path.home()
                            out_path = out_dir / f"valori_distinti_completi_{Path(schema.source_path).stem}.csv"
                            try:
                                full_spec = replace(last_dist_spec, limit=None, offset=None)
                                n_exp = engine.export_query(
                                    full_spec, str(out_path), export_format="csv", force_quote_text=True
                                )
                                st.success(f"✅ Esportati tutti i {n_exp:,} valori distinti in `{out_path}`")
                            except Exception as ex:
                                st.error(f"Errore esportazione completa: {ex}")
