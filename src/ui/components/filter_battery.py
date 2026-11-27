"""
Dynamic Filter Battery UI component.
Adapts to any dataset schema, generating type-specific filter widgets
(text, numeric, categorical, date, boolean) and a global quick search bar.
Supports Notion / Airtable style nested filter groups.
"""

from __future__ import annotations

import datetime
import re
import uuid
from typing import Any

import streamlit as st

from src.core.models import (
    BooleanOperator,
    ColumnMeta,
    DatasetSchema,
    DataType,
    FilterGroup,
    FilterOperator,
    FilterRule,
    QuerySpec,
)
from src.engine.duckdb_engine import DuckDBEngine
from src.engine.query_builder import QueryBuilder
from src.ui.state_manager import (
    DYNAMIC_WIDGET_PREFIXES,
    clear_entry_value_widget_keys,
    clear_group_widget_keys,
)


def get_type_icon(dtype: DataType) -> str:
    if dtype == DataType.NUMERIC:
        return "🔢"
    if dtype == DataType.CATEGORICAL:
        return "🏷️"
    if dtype == DataType.DATE:
        return "📅"
    if dtype == DataType.BOOLEAN:
        return "☑️"
    return "🔤"


def _default_operator_for_type(dtype: DataType) -> str:
    if dtype in (DataType.NUMERIC, DataType.DATE):
        return FilterOperator.BETWEEN.value
    if dtype == DataType.CATEGORICAL:
        return FilterOperator.IN_LIST.value
    if dtype == DataType.BOOLEAN:
        return FilterOperator.EQUALS.value
    return FilterOperator.CONTAINS.value


def _operator_input_shape(op: FilterOperator) -> str:
    if op in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
        return "null_check"
    if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
        return "multi"
    if op == FilterOperator.BETWEEN:
        return "between"
    return "scalar"


def _clear_all_filters_callback() -> None:
    """Callback invoked before widget instantiation to safely clear all filter/search state."""
    for k in list(st.session_state.keys()):
        if isinstance(k, str) and any(k.startswith(pfx) for pfx in DYNAMIC_WIDGET_PREFIXES):
            del st.session_state[k]

    for state_key in (
        "global_search_val",
        "input_global_search",
        "global_search_cols_val",
        "multiselect_global_search_cols",
        "global_search_logic_val",
        "radio_global_search_logic",
        "filter_groups_comb_logic",
        "radio_filter_groups_comb_logic",
        "_prev_filter_signature",
        "ignored_filter_labels",
    ):
        if state_key in st.session_state:
            del st.session_state[state_key]

    st.session_state["filter_groups_state"] = [
        {
            "id": "grp_1",
            "logic": BooleanOperator.AND.value,
            "entries": [],
        }
    ]
    st.session_state["filter_entries"] = []
    st.session_state["current_page"] = 1
    if "page_num_input" in st.session_state:
        st.session_state["page_num_input"] = 1


def render_filter_battery(
    schema: DatasetSchema,
    engine: DuckDBEngine,
) -> tuple[
    list[FilterRule],
    str | None,
    list[str] | None,
    BooleanOperator,
    BooleanOperator,
    list[FilterGroup],
    BooleanOperator,
]:
    """
    Render global search bar and dynamic typed filter battery with Notion / Airtable style filter groups.
    Returns:
    (
        flat_filter_rules,
        global_search_term,
        global_search_columns,
        filter_logic,
        global_search_logic,
        filter_groups,
        filter_group_logic,
    )
    """
    if not schema or not schema.columns:
        return [], None, None, BooleanOperator.AND, BooleanOperator.AND, [], BooleanOperator.AND

    # Initialize filter groups state if not present
    if "filter_groups_state" not in st.session_state:
        legacy_entries = st.session_state.get("filter_entries", [])
        if legacy_entries:
            st.session_state["filter_groups_state"] = [
                {
                    "id": "grp_1",
                    "logic": st.session_state.get("filter_comb_logic_val", BooleanOperator.AND.value),
                    "entries": legacy_entries,
                }
            ]
        else:
            st.session_state["filter_groups_state"] = [
                {
                    "id": "grp_1",
                    "logic": BooleanOperator.AND.value,
                    "entries": [],
                }
            ]

    # 1. Quick Global Search Bar
    st.markdown("#### 🔍 Ricerca Rapida")
    col_search, col_cols = st.columns([3, 2])

    with col_search:
        if "input_global_search" not in st.session_state:
            st.session_state["input_global_search"] = st.session_state.get("global_search_val", "")
        global_search = st.text_input(
            "Cerca parola chiave o codice (es. Codice Fiscale, Denominazione...):",
            placeholder="Digita termini separati da virgola (es. Roma, Milano)...",
            key="input_global_search",
        )
        st.session_state["global_search_val"] = global_search

        if "radio_global_search_logic" not in st.session_state:
            st.session_state["radio_global_search_logic"] = st.session_state.get(
                "global_search_logic_val", BooleanOperator.AND.value
            )
        selected_gs_logic = st.radio(
            "Corrispondenza termini ricerca rapida:",
            options=[BooleanOperator.AND.value, BooleanOperator.OR.value],
            format_func=lambda x: (
                "Tutti i termini (AND)" if x == BooleanOperator.AND.value else "Almeno un termine (OR)"
            ),
            horizontal=True,
            key="radio_global_search_logic",
        )
        st.session_state["global_search_logic_val"] = selected_gs_logic
        global_search_logic = BooleanOperator(selected_gs_logic)

    text_columns = [
        c.name for c in schema.columns
        if c.data_type in (DataType.TEXT, DataType.CATEGORICAL, DataType.UNKNOWN)
    ]
    searchable_options = text_columns if text_columns else schema.column_names

    if "multiselect_global_search_cols" in st.session_state:
        st.session_state["multiselect_global_search_cols"] = [
            c for c in st.session_state["multiselect_global_search_cols"] if c in searchable_options
        ]
    else:
        saved_search_cols = st.session_state.get("global_search_cols_val", [])
        st.session_state["multiselect_global_search_cols"] = [
            c for c in saved_search_cols if c in searchable_options
        ]

    with col_cols:
        col_label = (
            "Cerca su colonne specifiche (default: tutte testuali):"
            if text_columns
            else "Cerca su colonne specifiche (default: tutte le colonne):"
        )
        search_cols = st.multiselect(
            col_label,
            options=searchable_options,
            key="multiselect_global_search_cols",
        )
        st.session_state["global_search_cols_val"] = search_cols

    # 2. Dynamic Filter Battery & Filter Groups
    st.markdown("#### ⚙️ Batteria Filtri Dinamici")

    first_col = schema.columns[0] if schema.columns else None
    first_col_name = first_col.name if first_col else ""
    default_op = _default_operator_for_type(first_col.data_type) if first_col else FilterOperator.CONTAINS.value

    # Top Toolbar
    col_btn_add_f, col_btn_add_g, col_btn_clear = st.columns([2, 2.5, 3.5])

    with col_btn_add_f:
        if st.button("➕ Aggiungi Filtro", use_container_width=True, help="Aggiunge un criterio al primo gruppo"):
            if not st.session_state["filter_groups_state"]:
                st.session_state["filter_groups_state"] = [
                    {"id": f"grp_{uuid.uuid4().hex[:6]}", "logic": BooleanOperator.AND.value, "entries": []}
                ]
            st.session_state["filter_groups_state"][0]["entries"].append({
                "id": uuid.uuid4().hex[:8],
                "column": first_col_name,
                "operator": default_op,
                "value": "",
                "value_to": "",
                "term_logic": BooleanOperator.OR.value,
            })
            st.rerun()

    with col_btn_add_g:
        if st.button(
            "📁 Aggiungi Gruppo",
            use_container_width=True,
            help="Crea un nuovo gruppo di filtri con logica indipendente",
        ):
            new_grp_id = f"grp_{uuid.uuid4().hex[:6]}"
            st.session_state["filter_groups_state"].append({
                "id": new_grp_id,
                "logic": BooleanOperator.AND.value,
                "entries": [
                    {
                        "id": uuid.uuid4().hex[:8],
                        "column": first_col_name,
                        "operator": default_op,
                        "value": "",
                        "value_to": "",
                        "term_logic": BooleanOperator.OR.value,
                    }
                ],
            })
            st.rerun()

    with col_btn_clear:
        st.button("🧹 Rimuovi Tutti", use_container_width=True, on_click=_clear_all_filters_callback)

    groups_count = len(st.session_state["filter_groups_state"])
    filter_group_logic = BooleanOperator.AND

    if groups_count >= 2:
        if "radio_filter_groups_comb_logic" not in st.session_state:
            st.session_state["radio_filter_groups_comb_logic"] = st.session_state.get(
                "filter_groups_comb_logic", BooleanOperator.AND.value
            )
        st.markdown("---")
        selected_fg_comb = st.radio(
            "Combina i gruppi di filtri tra loro con:",
            options=[BooleanOperator.AND.value, BooleanOperator.OR.value],
            format_func=lambda x: (
                "🔵 TUTTI i gruppi devono essere verificati (E / AND)"
                if x == BooleanOperator.AND.value
                else "🔀 ALMENO UN gruppo deve essere verificato (OPPURE / OR)"
            ),
            horizontal=True,
            key="radio_filter_groups_comb_logic",
        )
        st.session_state["filter_groups_comb_logic"] = selected_fg_comb
        filter_group_logic = BooleanOperator(selected_fg_comb)

    column_map: dict[str, ColumnMeta] = {c.name: c for c in schema.columns}
    # Conditions filled in by the user but not applicable (e.g. 'abc' in a numeric filter):
    # reported explicitly instead of being silently left out of the query.
    ignored_filter_labels: list[str] = []
    col_display_options = [f"{get_type_icon(c.data_type)} {c.name}" for c in schema.columns]
    col_name_by_display = {f"{get_type_icon(c.data_type)} {c.name}": c.name for c in schema.columns}
    col_display_by_name = {c.name: f"{get_type_icon(c.data_type)} {c.name}" for c in schema.columns}

    groups_to_delete: list[str] = []
    entries_to_delete: list[tuple[str, str]] = []  # (group_id, entry_id)

    compiled_filter_groups: list[FilterGroup] = []
    flat_filter_rules: list[FilterRule] = []

    # Render each filter group
    for grp_idx, grp in enumerate(st.session_state["filter_groups_state"]):
        grp_id = grp["id"]
        entries = grp.get("entries", [])

        # Inter-group connector banner
        if grp_idx > 0:
            if filter_group_logic == BooleanOperator.AND:
                st.markdown(
                    "<div style='text-align:center; padding: 6px; margin: 12px 0 8px 0; "
                    "background: rgba(59, 130, 246, 0.08); border: 1px dashed rgba(59, 130, 246, 0.4); "
                    "border-radius: 6px; font-weight: 700; color: #2563eb; font-size: 0.82rem;'>"
                    "🔗 E (AND) TRA I GRUPPI DI FILTRI"
                    "</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    "<div style='text-align:center; padding: 6px; margin: 12px 0 8px 0; "
                    "background: rgba(245, 158, 11, 0.08); border: 1px dashed rgba(245, 158, 11, 0.4); "
                    "border-radius: 6px; font-weight: 700; color: #d97706; font-size: 0.82rem;'>"
                    "🔀 OPPURE (OR) TRA I GRUPPI DI FILTRI"
                    "</div>",
                    unsafe_allow_html=True,
                )

        with st.container(border=True):
            h_col1, h_col2, h_col3 = st.columns([2.2, 5.8, 2.0])
            with h_col1:
                st.markdown(f"##### 📁 Gruppo {grp_idx + 1}")

            with h_col2:
                if len(entries) >= 2:
                    grp_logic_key = f"radio_grp_logic_{grp_id}"
                    if grp_logic_key not in st.session_state:
                        st.session_state[grp_logic_key] = grp.get("logic", BooleanOperator.AND.value)
                    chosen_gl = st.radio(
                        "Condizioni in questo gruppo:",
                        options=[BooleanOperator.AND.value, BooleanOperator.OR.value],
                        format_func=lambda x: (
                            "Tutte le condizioni (E / AND)"
                            if x == BooleanOperator.AND.value
                            else "Almeno una condizione (O / OR)"
                        ),
                        horizontal=True,
                        key=grp_logic_key,
                    )
                    grp["logic"] = chosen_gl
                else:
                    grp["logic"] = grp.get("logic", BooleanOperator.AND.value)

            with h_col3:
                if groups_count > 1 and st.button(
                    "🗑️ Elimina Gruppo", key=f"del_grp_btn_{grp_id}", use_container_width=True
                ):
                    groups_to_delete.append(grp_id)

            group_rules: list[FilterRule] = []

            # Render filter rows in this group
            for e_idx, entry in enumerate(entries):
                if "id" not in entry:
                    entry["id"] = uuid.uuid4().hex[:8]
                entry_id = entry["id"]

                if e_idx > 0:
                    grp_logic_val = grp.get("logic", BooleanOperator.AND.value)
                    conn_text = "— E (AND) —" if grp_logic_val == BooleanOperator.AND.value else "— OPPURE (OR) —"
                    conn_color = "#3b82f6" if grp_logic_val == BooleanOperator.AND.value else "#f59e0b"
                    st.markdown(
                        f"<div style='text-align: center; color: {conn_color}; font-weight: 600; "
                        f"font-size: 0.8rem; margin: 0 0 6px 0;'>"
                        f"{conn_text}"
                        f"</div>",
                        unsafe_allow_html=True,
                    )

                current_col = entry.get("column") or first_col_name
                if current_col not in column_map:
                    current_col = first_col_name
                    entry["column"] = current_col
                    if current_col in column_map:
                        entry["operator"] = _default_operator_for_type(column_map[current_col].data_type)
                    entry["value"] = ""
                    entry["value_to"] = ""
                    clear_entry_value_widget_keys(entry_id)

                if not current_col or current_col not in column_map:
                    continue

                meta = column_map[current_col]
                dtype = meta.data_type

                col_widget_key = f"col_sel_{entry_id}"
                if col_widget_key in st.session_state and st.session_state[col_widget_key] not in col_display_options:
                    del st.session_state[col_widget_key]

                f_cols = st.columns([3, 2.5, 4, 0.8])

                # Select Column
                with f_cols[0]:
                    fallback_display = col_display_options[0] if col_display_options else ""
                    curr_display = col_display_by_name.get(current_col, fallback_display)
                    curr_idx = col_display_options.index(curr_display) if curr_display in col_display_options else 0
                    sel_display = st.selectbox(
                        "Colonna",
                        options=col_display_options,
                        index=curr_idx,
                        key=col_widget_key,
                    )
                    selected_col_name = col_name_by_display[sel_display]
                    if selected_col_name != current_col:
                        entry["column"] = selected_col_name
                        new_meta = column_map[selected_col_name]
                        entry["operator"] = _default_operator_for_type(new_meta.data_type)
                        entry["value"] = ""
                        entry["value_to"] = ""
                        clear_entry_value_widget_keys(entry_id)
                        st.rerun()

                # Select Operator tailored to type
                with f_cols[1]:
                    allowed_ops = _get_allowed_operators(dtype)
                    curr_op_val = entry.get("operator", allowed_ops[0].value)
                    curr_op = (
                        FilterOperator(curr_op_val)
                        if curr_op_val in [o.value for o in allowed_ops]
                        else allowed_ops[0]
                    )

                    sel_op = st.selectbox(
                        "Operatore",
                        options=allowed_ops,
                        format_func=_get_op_label,
                        index=allowed_ops.index(curr_op),
                        key=f"op_sel_{entry_id}",
                    )
                    if sel_op.value != curr_op_val:
                        prev_shape = _operator_input_shape(curr_op)
                        new_shape = _operator_input_shape(sel_op)
                        entry["operator"] = sel_op.value
                        if prev_shape != new_shape or new_shape == "null_check":
                            entry["value"] = ""
                            entry["value_to"] = ""
                            for pfx in (
                                "val_min_",
                                "val_max_",
                                "val_multi_",
                                "val_single_",
                                "val_date_min_",
                                "val_date_max_",
                                "val_date_single_",
                                "val_bool_",
                            ):
                                k = f"{pfx}{entry_id}"
                                if k in st.session_state:
                                    del st.session_state[k]
                            st.rerun()
                    entry["operator"] = sel_op.value

                # Input Values tailored to operator & type
                with f_cols[2]:
                    val, val_to = _render_value_inputs(entry_id, entry, sel_op, meta, engine)
                    entry["value"] = val
                    entry["value_to"] = val_to

                # Delete button
                with f_cols[3]:
                    st.write("")
                    st.write("")
                    if st.button("🗑️", key=f"del_btn_{entry_id}", help="Rimuovi questo filtro"):
                        entries_to_delete.append((grp_id, entry_id))

                # Build FilterRule object if valid
                if _is_filter_valid(sel_op, val, val_to, dtype=dtype, col_meta=meta):
                    term_logic_val = entry.get("term_logic", BooleanOperator.OR.value)
                    term_logic_enum = (
                        BooleanOperator(term_logic_val)
                        if sel_op in (FilterOperator.CONTAINS, FilterOperator.NOT_CONTAINS)
                        else BooleanOperator.AND
                    )
                    rule = FilterRule(
                        column=selected_col_name,
                        operator=sel_op,
                        value=val,
                        value_to=val_to,
                        term_logic=term_logic_enum,
                    )
                    group_rules.append(rule)
                    flat_filter_rules.append(rule)
                elif _has_user_input(val, val_to):
                    shown_val = f"{val} – {val_to}" if val_to not in (None, "") else val
                    ignored_filter_labels.append(f"{selected_col_name} {_get_op_label(sel_op)} «{shown_val}»")

            # Bottom of group: Add condition button
            btn_add_cond_col, _ = st.columns([3.5, 6.5])
            with btn_add_cond_col:
                if st.button(
                    f"➕ Aggiungi condizione a Gruppo {grp_idx + 1}",
                    key=f"add_cond_btn_{grp_id}",
                    use_container_width=True,
                ):
                    grp["entries"].append({
                        "id": uuid.uuid4().hex[:8],
                        "column": first_col_name,
                        "operator": default_op,
                        "value": "",
                        "value_to": "",
                        "term_logic": BooleanOperator.OR.value,
                    })
                    st.rerun()

            grp_logic_enum = BooleanOperator(grp.get("logic", BooleanOperator.AND.value))
            compiled_filter_groups.append(
                FilterGroup(id=grp_id, rules=group_rules, logic=grp_logic_enum)
            )

    # Process deletions
    if groups_to_delete:
        for grp in st.session_state["filter_groups_state"]:
            if grp["id"] in groups_to_delete:
                clear_group_widget_keys(grp)
        st.session_state["filter_groups_state"] = [
            g for g in st.session_state["filter_groups_state"] if g["id"] not in groups_to_delete
        ]
        if not st.session_state["filter_groups_state"]:
            st.session_state["filter_groups_state"] = [
                {"id": "grp_1", "logic": BooleanOperator.AND.value, "entries": []}
            ]
        st.rerun()

    if entries_to_delete:
        for grp_id, entry_id in entries_to_delete:
            for grp in st.session_state["filter_groups_state"]:
                if grp["id"] == grp_id:
                    grp["entries"] = [e for e in grp["entries"] if e.get("id") != entry_id]
            clear_entry_value_widget_keys(entry_id)
            for prefix in ("col_sel_", "del_btn_"):
                k = f"{prefix}{entry_id}"
                if k in st.session_state:
                    del st.session_state[k]
        st.rerun()

    # Synchronize legacy flat entries in session state
    st.session_state["filter_entries"] = [
        e for grp in st.session_state["filter_groups_state"] for e in grp.get("entries", [])
    ]

    overall_filter_logic = (
        compiled_filter_groups[0].logic
        if len(compiled_filter_groups) == 1
        else filter_group_logic
    )

    # Real-Time Human-Readable Preview Banner
    preview_spec = QuerySpec(
        filters=flat_filter_rules,
        filter_groups=compiled_filter_groups,
        filter_group_logic=filter_group_logic,
        global_search=global_search.strip() or None,
        global_search_columns=search_cols or None,
        global_search_logic=global_search_logic,
    )
    human_summary = QueryBuilder.build_human_readable_filter_summary(preview_spec)
    if human_summary:
        st.info(f"🎯 **Criterio applicato**: `{human_summary}`")
    ignored_filter_labels.extend(QueryBuilder.collect_ignored_filters(preview_spec, schema.columns))
    st.session_state["ignored_filter_labels"] = list(ignored_filter_labels)
    if ignored_filter_labels:
        st.warning(
            "⚠️ **Filtri NON applicati** (valore non valido per il tipo di colonna): "
            + "; ".join(f"`{lbl}`" for lbl in ignored_filter_labels)
            + ". I risultati non tengono conto di queste condizioni: correggile o rimuovile."
        )

    # Reset pagination to page 1 when criteria change
    search_sig = (
        str(global_search.strip() if global_search else ""),
        global_search_logic.value,
        tuple(sorted(search_cols or [])),
        overall_filter_logic.value,
        filter_group_logic.value,
        tuple(
            (
                g.id,
                g.logic.value,
                tuple((r.column, r.operator.value, str(r.value), str(r.value_to), r.term_logic.value) for r in g.rules),
            )
            for g in compiled_filter_groups
        ),
    )
    if st.session_state.get("_prev_filter_signature") != search_sig:
        st.session_state["_prev_filter_signature"] = search_sig
        st.session_state["current_page"] = 1
        if "page_num_input" in st.session_state:
            st.session_state["page_num_input"] = 1

    return (
        flat_filter_rules,
        global_search.strip() or None,
        search_cols or None,
        overall_filter_logic,
        global_search_logic,
        compiled_filter_groups,
        filter_group_logic,
    )


def _get_allowed_operators(dtype: DataType) -> list[FilterOperator]:
    if dtype == DataType.NUMERIC:
        return [
            FilterOperator.BETWEEN,
            FilterOperator.GTE,
            FilterOperator.LTE,
            FilterOperator.GT,
            FilterOperator.LT,
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.IS_NULL,
            FilterOperator.IS_NOT_NULL,
        ]
    if dtype == DataType.DATE:
        return [
            FilterOperator.BETWEEN,
            FilterOperator.GTE,
            FilterOperator.LTE,
            FilterOperator.GT,
            FilterOperator.LT,
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.IS_NULL,
            FilterOperator.IS_NOT_NULL,
        ]
    if dtype == DataType.BOOLEAN:
        return [
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.IS_NULL,
            FilterOperator.IS_NOT_NULL,
        ]
    if dtype == DataType.CATEGORICAL:
        return [
            FilterOperator.IN_LIST,
            FilterOperator.NOT_IN_LIST,
            FilterOperator.CONTAINS,
            FilterOperator.NOT_CONTAINS,
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.IS_NULL,
            FilterOperator.IS_NOT_NULL,
        ]
    return [
        FilterOperator.CONTAINS,
        FilterOperator.NOT_CONTAINS,
        FilterOperator.STARTS_WITH,
        FilterOperator.ENDS_WITH,
        FilterOperator.EQUALS,
        FilterOperator.NOT_EQUALS,
        FilterOperator.REGEX,
        FilterOperator.IS_NULL,
        FilterOperator.IS_NOT_NULL,
    ]


def _get_op_label(op: FilterOperator) -> str:
    labels = {
        FilterOperator.CONTAINS: "Contiene",
        FilterOperator.NOT_CONTAINS: "Non contiene",
        FilterOperator.STARTS_WITH: "Inizia con",
        FilterOperator.ENDS_WITH: "Finisce con",
        FilterOperator.EQUALS: "Uguale a",
        FilterOperator.NOT_EQUALS: "Diverso da",
        FilterOperator.REGEX: "Regex",
        FilterOperator.GT: "Maggiore di (>)",
        FilterOperator.GTE: "Maggiore o uguale (>=)",
        FilterOperator.LT: "Minore di (<)",
        FilterOperator.LTE: "Minore o uguale (<=)",
        FilterOperator.BETWEEN: "Intervallo (Tra Min e Max)",
        FilterOperator.IN_LIST: "Incluso tra i selezionati",
        FilterOperator.NOT_IN_LIST: "Escluso dai selezionati",
        FilterOperator.IS_NULL: "È vuoto / nullo",
        FilterOperator.IS_NOT_NULL: "Non è vuoto",
    }
    return labels.get(op, op.value)


def _scalar_str_default(raw: Any) -> str:
    if raw is None or isinstance(raw, (list, tuple, set)):
        return ""
    return str(raw)


def _parse_date_widget_val(raw: Any) -> datetime.date | None:
    if isinstance(raw, datetime.date) and not isinstance(raw, datetime.datetime):
        return raw
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _render_value_inputs(
    entry_id: str,
    entry: dict[str, Any],
    op: FilterOperator,
    meta: ColumnMeta,
    engine: DuckDBEngine,
) -> tuple[Any, Any]:
    if op in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
        st.caption("Nessun parametro richiesto")
        return None, None

    if meta.data_type == DataType.BOOLEAN:
        bool_key = f"val_bool_{entry_id}"
        if bool_key not in st.session_state:
            parsed = QueryBuilder._parse_bool_literal(entry.get("value"))
            st.session_state[bool_key] = True if parsed is None else parsed
        sel_bool = st.selectbox(
            "Valore booleano:",
            options=[True, False],
            format_func=lambda b: "Vero (True)" if b else "Falso (False)",
            key=bool_key,
        )
        return sel_bool, None

    if meta.data_type == DataType.DATE:
        nt_up = (meta.native_type or "").upper()
        is_time_col = nt_up.startswith("TIME") and "TIMESTAMP" not in nt_up
        if is_time_col:
            if op == FilterOperator.BETWEEN:
                t_c1, t_c2 = st.columns(2)
                min_key = f"val_min_{entry_id}"
                max_key = f"val_max_{entry_id}"
                if min_key not in st.session_state:
                    st.session_state[min_key] = _scalar_str_default(entry.get("value"))
                if max_key not in st.session_state:
                    st.session_state[max_key] = _scalar_str_default(entry.get("value_to"))
                with t_c1:
                    t_min = st.text_input("Ora inizio", key=min_key, placeholder="HH:MM:SS")
                with t_c2:
                    t_max = st.text_input("Ora fine", key=max_key, placeholder="HH:MM:SS")
                return t_min, t_max
            single_t_key = f"val_single_{entry_id}"
            if single_t_key not in st.session_state:
                st.session_state[single_t_key] = _scalar_str_default(entry.get("value"))
            t_val = st.text_input("Orario", key=single_t_key, placeholder="HH:MM:SS")
            return t_val, None

        if op == FilterOperator.BETWEEN:
            d_c1, d_c2 = st.columns(2)
            min_key = f"val_date_min_{entry_id}"
            max_key = f"val_date_max_{entry_id}"
            if min_key not in st.session_state:
                st.session_state[min_key] = _parse_date_widget_val(entry.get("value"))
            if max_key not in st.session_state:
                st.session_state[max_key] = _parse_date_widget_val(entry.get("value_to"))
            with d_c1:
                d_min = st.date_input(
                    "Data inizio",
                    min_value=datetime.date(1900, 1, 1),
                    max_value=datetime.date(2100, 12, 31),
                    key=min_key,
                )
            with d_c2:
                d_max = st.date_input(
                    "Data fine",
                    min_value=datetime.date(1900, 1, 1),
                    max_value=datetime.date(2100, 12, 31),
                    key=max_key,
                )
            s_min = d_min.isoformat() if isinstance(d_min, datetime.date) else ""
            s_max = d_max.isoformat() if isinstance(d_max, datetime.date) else ""
            if isinstance(d_min, datetime.date) and isinstance(d_max, datetime.date) and d_min > d_max:
                st.caption("ℹ️ Data inizio successiva a data fine: l'intervallo verrà scambiato automaticamente")
            return s_min, s_max

        single_date_key = f"val_date_single_{entry_id}"
        if single_date_key not in st.session_state:
            st.session_state[single_date_key] = _parse_date_widget_val(entry.get("value"))
        d_val = st.date_input(
            "Data",
            min_value=datetime.date(1900, 1, 1),
            max_value=datetime.date(2100, 12, 31),
            key=single_date_key,
        )
        return (d_val.isoformat() if isinstance(d_val, datetime.date) else ""), None

    if op == FilterOperator.BETWEEN:
        b_c1, b_c2 = st.columns(2)
        min_key = f"val_min_{entry_id}"
        max_key = f"val_max_{entry_id}"
        if min_key not in st.session_state:
            st.session_state[min_key] = _scalar_str_default(entry.get("value"))
        if max_key not in st.session_state:
            st.session_state[max_key] = _scalar_str_default(entry.get("value_to"))
        with b_c1:
            min_v = st.text_input(
                "Minimo",
                key=min_key,
                placeholder="es. 1000",
            )
        with b_c2:
            max_v = st.text_input(
                "Massimo",
                key=max_key,
                placeholder="es. 50000",
            )
        if min_v and max_v:
            l1 = QueryBuilder._format_numeric_literal(min_v, native_type=meta.native_type, locale=meta.numeric_locale)
            l2 = QueryBuilder._format_numeric_literal(max_v, native_type=meta.native_type, locale=meta.numeric_locale)
            if l1 is None or l2 is None:
                st.caption("⚠️ Inserire valori numerici finiti validi")
            else:
                try:
                    f_min = float(l1)
                    f_max = float(l2)
                    if f_min > f_max:
                        st.caption("ℹ️ Minimo superiore al massimo: l'intervallo verrà scambiato automaticamente")
                except ValueError:
                    pass
        return min_v, max_v

    if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
        distinct_vals: list[Any] = []
        try:
            distinct_vals = engine.get_distinct_values(meta.name, limit=50)
        except Exception:
            distinct_vals = []

        if not distinct_vals and meta.sample_values:
            distinct_vals = list(meta.sample_values)

        multi_key = f"val_multi_{entry_id}"
        if multi_key in st.session_state:
            st.session_state[multi_key] = [v for v in st.session_state[multi_key] if v in distinct_vals]
        else:
            curr_selected = entry.get("value", [])
            if not isinstance(curr_selected, list):
                curr_selected = [curr_selected] if curr_selected else []
            st.session_state[multi_key] = [v for v in curr_selected if v in distinct_vals]

        selected = st.multiselect(
            "Seleziona valori:",
            options=distinct_vals,
            key=multi_key,
        )
        if len(distinct_vals) >= 50:
            st.caption("ℹ️ Mostrati i primi 50 valori distinti in ordine alfabetico.")
        return selected, None

    # Standard single or multi-value text input
    is_contains_op = op in (FilterOperator.CONTAINS, FilterOperator.NOT_CONTAINS)
    label = "Valore (separa con virgola per più termini)" if is_contains_op else "Valore"
    placeholder = "es. termine1, termine2..." if is_contains_op else "Inserisci valore..."
    single_key = f"val_single_{entry_id}"
    if single_key not in st.session_state:
        st.session_state[single_key] = _scalar_str_default(entry.get("value"))

    val = st.text_input(
        label,
        key=single_key,
        placeholder=placeholder,
    )

    if is_contains_op:
        t_logic_key = f"term_logic_{entry_id}"
        if t_logic_key not in st.session_state:
            st.session_state[t_logic_key] = entry.get("term_logic", BooleanOperator.OR.value)
        if op == FilterOperator.NOT_CONTAINS:
            or_label = "Escludi se contiene almeno uno (consigliato per elenchi)"
            and_label = "Escludi solo se contiene tutti i termini insieme"
        else:
            or_label = "Almeno uno (OR) — Consigliato per elenchi"
            and_label = "Tutti i termini (AND)"

        term_labels = {
            BooleanOperator.OR.value: or_label,
            BooleanOperator.AND.value: and_label,
        }
        chosen_t_logic = st.radio(
            "Corrispondenza termini:",
            options=[BooleanOperator.OR.value, BooleanOperator.AND.value],
            format_func=lambda x: term_labels.get(x, str(x)),
            horizontal=True,
            key=t_logic_key,
        )
        entry["term_logic"] = chosen_t_logic

    if op == FilterOperator.REGEX and val and not QueryBuilder.is_valid_duckdb_regex(str(val).strip()):
        st.caption("⚠️ Espressione regolare non valida o non supportata da DuckDB RE2 (es. lookaround/backreference)")
    elif (
        (
            op in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE)
            or (meta.data_type == DataType.NUMERIC and op in (FilterOperator.EQUALS, FilterOperator.NOT_EQUALS))
        )
        and val
        and QueryBuilder._format_numeric_literal(val, native_type=meta.native_type, locale=meta.numeric_locale) is None
    ):
        st.caption("⚠️ Inserire un numero finito valido")

    return val, None


def _is_valid_time_text(raw: Any) -> bool:
    if raw is None:
        return False
    s = str(raw).strip()
    if not re.match(r"^\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$", s):
        return False
    try:
        datetime.time.fromisoformat(s)
        return True
    except ValueError:
        return False


def _parse_user_number(raw: Any) -> float:
    """Parse a user-typed number ('1.234,56', '1,5', '1.000.000'); raises ValueError if invalid."""
    normalized = QueryBuilder.normalize_numeric_text(raw)
    if normalized is None:
        raise ValueError(f"Valore numerico non valido: {raw!r}")
    return float(normalized)


def _has_user_input(val: Any, val_to: Any) -> bool:
    """True if the user typed/selected something for a condition (as opposed to an untouched one)."""
    for v in (val, val_to):
        if isinstance(v, (list, tuple, set)):
            if len(v) > 0:
                return True
        elif v is not None and str(v).strip():
            return True
    return False


def _is_filter_valid(
    op: FilterOperator,
    val: Any,
    val_to: Any,
    dtype: DataType = DataType.TEXT,
    col_meta: ColumnMeta | None = None,
) -> bool:
    native_type = (col_meta.native_type or "") if col_meta is not None else ""
    locale = col_meta.numeric_locale if col_meta is not None else None
    if op in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
        return True
    if dtype == DataType.BOOLEAN:
        if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
            if not isinstance(val, (list, tuple, set)) or len(val) == 0:
                return False
            return all(item is None or QueryBuilder._parse_bool_literal(item) is not None for item in val)
        return QueryBuilder._parse_bool_literal(val) is not None
    if dtype == DataType.DATE:
        nt_up = native_type.upper()
        if nt_up.startswith("TIME") and "TIMESTAMP" not in nt_up:
            if op == FilterOperator.BETWEEN:
                return _is_valid_time_text(val) and _is_valid_time_text(val_to)
            return _is_valid_time_text(val)
        if op == FilterOperator.BETWEEN:
            return (
                QueryBuilder._parse_date_or_ts_literal(val) is not None
                and QueryBuilder._parse_date_or_ts_literal(val_to) is not None
            )
        return QueryBuilder._parse_date_or_ts_literal(val) is not None
    if op == FilterOperator.REGEX:
        if not val or not str(val).strip():
            return False
        return QueryBuilder.is_valid_duckdb_regex(str(val).strip())
    if op == FilterOperator.BETWEEN:
        s_val, s_to = str(val).strip(), str(val_to).strip()
        if not (s_val and s_to):
            return False
        return (
            QueryBuilder._format_numeric_literal(s_val, native_type=native_type, locale=locale) is not None
            and QueryBuilder._format_numeric_literal(s_to, native_type=native_type, locale=locale) is not None
        )
    if op in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE):
        if val is None or not str(val).strip():
            return False
        return QueryBuilder._format_numeric_literal(val, native_type=native_type, locale=locale) is not None
    if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
        if not isinstance(val, (list, tuple, set)) or len(val) == 0:
            return False
        if dtype == DataType.NUMERIC:
            return all(
                item is None or QueryBuilder._format_numeric_literal(item, native_type=native_type, locale=locale) is not None
                for item in val
            )
        return True
    if op in (FilterOperator.CONTAINS, FilterOperator.NOT_CONTAINS):
        return bool(val is not None and QueryBuilder.parse_search_tokens(str(val)))
    if dtype == DataType.NUMERIC and op in (FilterOperator.EQUALS, FilterOperator.NOT_EQUALS):
        return QueryBuilder._format_numeric_literal(val, native_type=native_type, locale=locale) is not None
    return bool(val is not None and str(val).strip())
