"""
SQL Query Builder for DuckDB.
Safely translates domain QuerySpec models into high-performance,
vectorized SQL expressions with type safety and escaping.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any

from src.core.models import (
    AggregationFunc,
    BooleanOperator,
    ColumnMeta,
    DataType,
    FilterOperator,
    FilterRule,
    QuerySpec,
)

_RE2_UNSUPPORTED_PATTERN = re.compile(r"(?<!\\)\(\?[=!<]|(?<!\\)\\[1-9]")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$")


class QueryBuilder:
    """Compiles domain QuerySpec objects into DuckDB SQL."""

    @staticmethod
    def quote_ident(ident: str) -> str:
        """Escape and quote an SQL column identifier."""
        clean = str(ident).replace('"', '""')
        return f'"{clean}"'

    @staticmethod
    def escape_str_literal(val: str) -> str:
        """Escape a string literal for SQL."""
        return str(val).replace("'", "''")

    @staticmethod
    def _normalize_boolean_op(op: BooleanOperator | str) -> str:
        """Strictly validate and normalize boolean operator to 'AND' or 'OR'."""
        if isinstance(op, BooleanOperator):
            return op.value
        norm = str(op).strip().upper()
        if norm in ("AND", "OR"):
            return norm
        raise ValueError(f"Operatore booleano non valido: {op!r}")

    @classmethod
    def _build_like_expr(
        cls,
        base_sql: str,
        prefix: str,
        raw_term: str,
        suffix: str,
        negated: bool = False,
    ) -> str:
        """Build a LIKE / NOT LIKE predicate escaping SQL LIKE wildcards (%, _, \\) when present."""
        op_kw = "NOT LIKE" if negated else "LIKE"
        if any(ch in raw_term for ch in ("%", "_", "\\")):
            escaped_wild = raw_term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            esc_sql = cls.escape_str_literal(escaped_wild)
            return f"{base_sql} {op_kw} '{prefix}{esc_sql}{suffix}' ESCAPE '\\'"
        esc_sql = cls.escape_str_literal(raw_term)
        return f"{base_sql} {op_kw} '{prefix}{esc_sql}{suffix}'"

    @staticmethod
    def _format_numeric_literal(raw: Any) -> str | None:
        """Parse finite numeric input preserving 64-bit integer and decimal precision."""
        if isinstance(raw, bool):
            return None
        s = str(raw).strip()
        if not s:
            return None
        # Support European comma decimal when unambiguous (no dot also present)
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        try:
            dec = Decimal(s)
        except InvalidOperation:
            return None
        if not dec.is_finite():
            return None

        # Preserve exact representation for large integers (> 2^53) or exact decimals that float rounds
        if dec == dec.to_integral_value() and abs(dec) > Decimal(2**53):
            return format(dec.to_integral_value(), "f")
        try:
            flt = float(dec)
            if not (flt == flt and abs(flt) != float("inf")):
                return None
            # Check if float round-trips cleanly to the same Decimal value
            if Decimal(str(flt)) == dec.normalize():
                return str(flt)
        except (OverflowError, ValueError, InvalidOperation):
            pass
        norm = format(dec.normalize(), "f")
        return norm

    @staticmethod
    def _parse_date_or_ts_literal(raw: Any) -> tuple[str, str] | None:
        """Parse date/datetime object or ISO date/timestamp string."""
        if isinstance(raw, datetime.datetime):
            return ("TIMESTAMP", raw.isoformat(sep=" ", timespec="seconds"))
        if isinstance(raw, datetime.date):
            return ("DATE", raw.isoformat())
        s = str(raw).strip()
        if _ISO_DATE_RE.match(s):
            try:
                datetime.date.fromisoformat(s)
                return ("DATE", s)
            except ValueError:
                return None
        if _ISO_TIMESTAMP_RE.match(s):
            iso_norm = s.replace("T", " ").rstrip("Z")
            try:
                datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
                return ("TIMESTAMP", iso_norm)
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_bool_literal(raw: Any) -> bool | None:
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("true", "1", "si", "sì", "yes", "vero"):
            return True
        if s in ("false", "0", "no", "falso"):
            return False
        return None

    @staticmethod
    def is_valid_duckdb_regex(pattern: str) -> bool:
        """Validate regex against both Python syntax and DuckDB RE2 unsupported extensions."""
        if not pattern or _RE2_UNSUPPORTED_PATTERN.search(pattern):
            return False
        try:
            re.compile(pattern)
            return True
        except re.error:
            return False

    @staticmethod
    def parse_search_tokens(text: str) -> list[str]:
        """
        Extract search tokens from raw input text.
        If the text contains commas, splits by comma (allowing multi-word phrases as single tokens).
        Otherwise, splits by whitespace.
        Strips straight quotes ("" and '') and smart/curly quotes (“”‘’«»`) and whitespace from each token.
        """
        if not text:
            return []
        raw = str(text).strip()
        if not raw:
            return []

        quote_chars = '"\'“”‘’«»`'
        stripped_raw = raw.strip(quote_chars).strip()
        if not stripped_raw:
            return []

        parts = stripped_raw.split(",") if "," in stripped_raw else stripped_raw.split()
        tokens: list[str] = []
        for p in parts:
            token = p.strip().strip(quote_chars).strip()
            if token:
                tokens.append(token)
        return tokens

    @classmethod
    def build_where_clause(
        cls,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Compile filters and global search into a single WHERE clause."""
        global_search_pred: str | None = None

        # 1. Global Search
        if spec.global_search and spec.global_search.strip():
            tokens = cls.parse_search_tokens(spec.global_search)
            if tokens:
                search_cols = spec.global_search_columns
                if not search_cols and schema_columns:
                    # Default to all text/categorical columns, falling back to all columns if none exist
                    search_cols = [
                        c.name for c in schema_columns
                        if c.data_type in (DataType.TEXT, DataType.CATEGORICAL, DataType.UNKNOWN)
                    ]
                    if not search_cols:
                        search_cols = [c.name for c in schema_columns]

                if search_cols:
                    term_logic_op = cls._normalize_boolean_op(spec.global_search_logic)
                    if len(tokens) > 1 and term_logic_op == "AND":
                        # All tokens must match across at least one of the searched columns
                        token_preds = []
                        for t in tokens:
                            t_low = t.lower()
                            per_col = [
                                cls._build_like_expr(f"LOWER(CAST({cls.quote_ident(c)} AS VARCHAR))", "%", t_low, "%")
                                for c in search_cols
                            ]
                            token_preds.append(f"({' OR '.join(per_col)})")
                        global_search_pred = f"({' AND '.join(token_preds)})"
                    elif len(tokens) > 1:
                        join_op = f" {term_logic_op} "
                        col_predicates = []
                        for c in search_cols:
                            c_sql = cls.quote_ident(c)
                            c_words = [
                                cls._build_like_expr(f"LOWER(CAST({c_sql} AS VARCHAR))", "%", t.lower(), "%")
                                for t in tokens
                            ]
                            col_predicates.append(f"({join_op.join(c_words)})")
                        global_search_pred = f"({' OR '.join(col_predicates)})"
                    else:
                        term_low = tokens[0].lower()
                        col_predicates = [
                            cls._build_like_expr(
                                f"LOWER(CAST({cls.quote_ident(c)} AS VARCHAR))", "%", term_low, "%"
                            )
                            for c in search_cols
                        ]
                        global_search_pred = f"({' OR '.join(col_predicates)})"

        # 2. Dynamic Column Filters / Filter Groups
        col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}
        filters_combined: str | None = None

        if spec.filter_groups and any(g.rules for g in spec.filter_groups):
            compiled_groups: list[str] = []
            for grp in spec.filter_groups:
                grp_preds: list[str] = []
                for f in grp.rules:
                    col_sql = cls.quote_ident(f.column)
                    meta = col_type_map.get(f.column)
                    is_num = meta.is_numeric() if meta else False
                    has_native_num = meta.has_native_numeric_type() if meta else False
                    pred = cls._build_filter_predicate(
                        f, col_sql, is_numeric=is_num, has_native_numeric=has_native_num, col_meta=meta
                    )
                    if pred:
                        grp_preds.append(pred)
                if grp_preds:
                    grp_logic_op = cls._normalize_boolean_op(grp.logic)
                    if len(grp_preds) == 1:
                        compiled_groups.append(grp_preds[0])
                    else:
                        join_grp = f" {grp_logic_op} "
                        compiled_groups.append(f"({join_grp.join(grp_preds)})")

            if compiled_groups:
                fg_logic_op = cls._normalize_boolean_op(spec.filter_group_logic)
                if len(compiled_groups) == 1:
                    filters_combined = compiled_groups[0]
                else:
                    join_fg = f" {fg_logic_op} "
                    filters_combined = f"({join_fg.join(compiled_groups)})"

        elif spec.filters:
            filter_preds: list[str] = []
            for f in spec.filters:
                col_sql = cls.quote_ident(f.column)
                meta = col_type_map.get(f.column)
                is_num = meta.is_numeric() if meta else False
                has_native_num = meta.has_native_numeric_type() if meta else False
                pred = cls._build_filter_predicate(
                    f, col_sql, is_numeric=is_num, has_native_numeric=has_native_num, col_meta=meta
                )
                if pred:
                    filter_preds.append(pred)

            filter_logic_op = cls._normalize_boolean_op(spec.filter_logic)
            if filter_preds:
                if len(filter_preds) == 1:
                    filters_combined = filter_preds[0]
                elif filter_logic_op == "OR":
                    filters_combined = f"({' OR '.join(filter_preds)})"
                else:
                    filters_combined = " AND ".join(filter_preds)

        if global_search_pred and filters_combined:
            return f"WHERE {global_search_pred} AND {filters_combined}"
        elif global_search_pred:
            return f"WHERE {global_search_pred}"
        elif filters_combined:
            return f"WHERE {filters_combined}"
        else:
            return ""

    @classmethod
    def build_human_readable_filter_summary(cls, spec: QuerySpec) -> str | None:
        """Generate a clear, human-readable Italian natural language explanation of active filters."""
        parts: list[str] = []

        if spec.global_search and spec.global_search.strip():
            gs_tokens = cls.parse_search_tokens(spec.global_search.strip())
            gs_logic = "E" if spec.global_search_logic == BooleanOperator.AND else "O"
            if len(gs_tokens) > 1:
                quoted_gs = [f'"{t}"' for t in gs_tokens]
                joined_gs = f" {gs_logic} ".join(quoted_gs)
                gs_summary = f"Ricerca rapida [{joined_gs}]"
            else:
                clean_gs = spec.global_search.strip()
                gs_summary = f'Ricerca rapida "{clean_gs}"'
            parts.append(gs_summary)

        def _is_active_rule(r: FilterRule) -> bool:
            if r.operator in (FilterOperator.IS_NULL, FilterOperator.IS_NOT_NULL):
                return True
            if r.value is None:
                return False
            if isinstance(r.value, (list, tuple, set)):
                return len(r.value) > 0
            return bool(str(r.value).strip())

        def rule_to_str(f: FilterRule) -> str:
            col = f.column
            val = str(f.value).strip() if f.value is not None else ""
            if f.operator == FilterOperator.EQUALS:
                return f'{col} = "{val}"'
            if f.operator == FilterOperator.NOT_EQUALS:
                return f'{col} ≠ "{val}"'
            if f.operator == FilterOperator.CONTAINS:
                tokens = cls.parse_search_tokens(val)
                term_op = "O" if f.term_logic == BooleanOperator.OR else "E"
                if len(tokens) > 1:
                    quoted_t = [f'"{t}"' for t in tokens]
                    joined_t = f" {term_op} ".join(quoted_t)
                    return f"{col} contiene ({joined_t})"
                return f'{col} contiene "{val}"'
            if f.operator == FilterOperator.NOT_CONTAINS:
                tokens = cls.parse_search_tokens(val)
                term_op = "O" if f.term_logic == BooleanOperator.OR else "E"
                if len(tokens) > 1:
                    quoted_t = [f'"{t}"' for t in tokens]
                    joined_t = f" {term_op} ".join(quoted_t)
                    return f"{col} non contiene ({joined_t})"
                return f'{col} non contiene "{val}"'
            if f.operator == FilterOperator.STARTS_WITH:
                return f'{col} inizia con "{val}"'
            if f.operator == FilterOperator.ENDS_WITH:
                return f'{col} finisce con "{val}"'
            if f.operator == FilterOperator.BETWEEN:
                return f"{col} tra {val} e {f.value_to}"
            if f.operator == FilterOperator.GT:
                return f"{col} > {val}"
            if f.operator == FilterOperator.GTE:
                return f"{col} ≥ {val}"
            if f.operator == FilterOperator.LT:
                return f"{col} < {val}"
            if f.operator == FilterOperator.LTE:
                return f"{col} ≤ {val}"
            if f.operator == FilterOperator.IN_LIST:
                items = list(f.value) if isinstance(f.value, (list, tuple, set)) else [val]
                joined_items = ", ".join(str(x) for x in items)
                return f"{col} in [{joined_items}]"
            if f.operator == FilterOperator.NOT_IN_LIST:
                items = list(f.value) if isinstance(f.value, (list, tuple, set)) else [val]
                joined_items = ", ".join(str(x) for x in items)
                return f"{col} non in [{joined_items}]"
            if f.operator == FilterOperator.IS_NULL:
                return f"{col} è vuoto"
            if f.operator == FilterOperator.IS_NOT_NULL:
                return f"{col} non è vuoto"
            if f.operator == FilterOperator.REGEX:
                return f"{col} corrisponde a regex /{val}/"
            op_val = f.operator.value if hasattr(f.operator, "value") else str(f.operator)
            return f"{col} {op_val} {val}"

        filters_summary: str | None = None
        if spec.filter_groups and any(g.rules for g in spec.filter_groups):
            group_summaries: list[str] = []
            for grp in spec.filter_groups:
                rule_summaries = [rule_to_str(r) for r in grp.rules if _is_active_rule(r)]
                if rule_summaries:
                    grp_op = " E " if grp.logic == BooleanOperator.AND else " O "
                    group_summaries.append(
                        rule_summaries[0] if len(rule_summaries) == 1 else f"({grp_op.join(rule_summaries)})"
                    )
            if group_summaries:
                fg_op = " E " if spec.filter_group_logic == BooleanOperator.AND else " OPPURE "
                filters_summary = (
                    group_summaries[0] if len(group_summaries) == 1 else fg_op.join(group_summaries)
                )
        elif spec.filters:
            rule_summaries = [rule_to_str(r) for r in spec.filters if _is_active_rule(r)]
            if rule_summaries:
                f_op = " E " if spec.filter_logic == BooleanOperator.AND else " O "
                filters_summary = (
                    rule_summaries[0] if len(rule_summaries) == 1 else f"({f_op.join(rule_summaries)})"
                )

        if filters_summary:
            parts.append(filters_summary)

        if not parts:
            return None
        return " E ".join(parts)

    @classmethod
    def _build_filter_predicate(
        cls,
        f: FilterRule,
        col_sql: str,
        is_numeric: bool = False,
        has_native_numeric: bool = False,
        col_meta: ColumnMeta | None = None,
    ) -> str | None:
        """Translate a single FilterRule into an SQL condition."""
        op = f.operator
        op_val = op.value if hasattr(op, "value") else str(op)
        val = f.value
        dtype = col_meta.data_type if col_meta is not None else (DataType.NUMERIC if is_numeric else DataType.TEXT)
        native_type = (col_meta.native_type or "").upper() if col_meta is not None else ""

        # Nullability checks
        if op == FilterOperator.IS_NULL:
            if dtype in (DataType.NUMERIC, DataType.DATE, DataType.BOOLEAN) or is_numeric:
                return f"{col_sql} IS NULL"
            return f"({col_sql} IS NULL OR TRIM(CAST({col_sql} AS VARCHAR)) = '')"
        if op == FilterOperator.IS_NOT_NULL:
            if dtype in (DataType.NUMERIC, DataType.DATE, DataType.BOOLEAN) or is_numeric:
                return f"{col_sql} IS NOT NULL"
            return f"({col_sql} IS NOT NULL AND TRIM(CAST({col_sql} AS VARCHAR)) != '')"

        if val is None or (isinstance(val, str) and not val.strip()):
            return None

        # Categorical / Multi-value IN_LIST and NOT_IN_LIST (handled before string stripping)
        if op in (FilterOperator.IN_LIST, FilterOperator.NOT_IN_LIST):
            if not isinstance(val, (list, tuple, set)) or len(val) == 0:
                return None
            has_none = any(item is None for item in val)
            non_null_items = [item for item in val if item is not None]

            if dtype == DataType.BOOLEAN:
                bool_strs = []
                for item in non_null_items:
                    parsed_b = cls._parse_bool_literal(item)
                    if parsed_b is not None:
                        bool_strs.append("'true'" if parsed_b else "'false'")
                if not bool_strs and not has_none:
                    return None
                if op == FilterOperator.IN_LIST:
                    parts: list[str] = []
                    if bool_strs:
                        parts.append(f"LOWER(CAST({col_sql} AS VARCHAR)) IN ({', '.join(bool_strs)})")
                    if has_none:
                        parts.append(f"{col_sql} IS NULL")
                    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
                if not bool_strs:
                    return f"{col_sql} IS NOT NULL"
                if has_none:
                    return f"({col_sql} IS NOT NULL AND LOWER(CAST({col_sql} AS VARCHAR)) NOT IN ({', '.join(bool_strs)}))"
                return f"({col_sql} IS NULL OR LOWER(CAST({col_sql} AS VARCHAR)) NOT IN ({', '.join(bool_strs)}))"

            esc_items = [f"'{cls.escape_str_literal(str(item))}'" for item in non_null_items]
            if not esc_items and not has_none:
                return None
            if op == FilterOperator.IN_LIST:
                parts = []
                if esc_items:
                    parts.append(f"CAST({col_sql} AS VARCHAR) IN ({', '.join(esc_items)})")
                if has_none:
                    parts.append(f"{col_sql} IS NULL")
                return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
            if not esc_items:
                return f"{col_sql} IS NOT NULL"
            if has_none:
                return f"({col_sql} IS NOT NULL AND CAST({col_sql} AS VARCHAR) NOT IN ({', '.join(esc_items)}))"
            return f"({col_sql} IS NULL OR CAST({col_sql} AS VARCHAR) NOT IN ({', '.join(esc_items)}))"

        # REGEX (preserve literal quotes inside pattern)
        if op == FilterOperator.REGEX:
            raw_regex = str(val).strip()
            if not cls.is_valid_duckdb_regex(raw_regex):
                return None
            esc = cls.escape_str_literal(raw_regex)
            if f.case_sensitive:
                return f"regexp_matches(CAST({col_sql} AS VARCHAR), '{esc}')"
            return f"regexp_matches(CAST({col_sql} AS VARCHAR), '{esc}', 'i')"

        # Boolean scalar EQUALS / NOT_EQUALS
        if dtype == DataType.BOOLEAN and op in (FilterOperator.EQUALS, FilterOperator.NOT_EQUALS):
            bool_v = cls._parse_bool_literal(val)
            if bool_v is None:
                return None
            bool_sql = "TRUE" if bool_v else "FALSE"
            lhs = col_sql if "BOOL" in native_type else f"TRY_CAST({col_sql} AS BOOLEAN)"
            if op == FilterOperator.EQUALS:
                return f"{lhs} = {bool_sql}"
            return f"{lhs} IS DISTINCT FROM {bool_sql}"

        # Date / Timestamp comparisons & equality
        if dtype == DataType.DATE and op in (
            FilterOperator.EQUALS,
            FilterOperator.NOT_EQUALS,
            FilterOperator.GT,
            FilterOperator.GTE,
            FilterOperator.LT,
            FilterOperator.LTE,
            FilterOperator.BETWEEN,
        ):
            def _date_lhs(kind: str) -> str:
                if kind == "DATE" and "DATE" in native_type and "TIME" not in native_type:
                    return col_sql
                if kind == "TIMESTAMP" and "TIMESTAMP" in native_type:
                    return col_sql
                return f"TRY_CAST({col_sql} AS {kind})"

            if op == FilterOperator.BETWEEN:
                if f.value_to is not None:
                    raw_min, raw_max = val, f.value_to
                elif isinstance(val, (tuple, list)) and len(val) == 2:
                    raw_min, raw_max = val[0], val[1]
                else:
                    return None
                p_min = cls._parse_date_or_ts_literal(raw_min)
                p_max = cls._parse_date_or_ts_literal(raw_max)
                if p_min is None or p_max is None:
                    return None
                kind = "TIMESTAMP" if "TIMESTAMP" in (p_min[0], p_max[0]) else "DATE"
                iso_min, iso_max = p_min[1], p_max[1]
                if iso_min > iso_max:
                    iso_min, iso_max = iso_max, iso_min
                lhs = _date_lhs(kind)
                return f"{lhs} BETWEEN {kind} '{cls.escape_str_literal(iso_min)}' AND {kind} '{cls.escape_str_literal(iso_max)}'"

            parsed_dt = cls._parse_date_or_ts_literal(val)
            if parsed_dt is not None:
                kind, iso_val = parsed_dt
                lhs = _date_lhs(kind)
                lit = f"{kind} '{cls.escape_str_literal(iso_val)}'"
                if op == FilterOperator.EQUALS:
                    return f"{lhs} = {lit}"
                if op == FilterOperator.NOT_EQUALS:
                    return f"{lhs} IS DISTINCT FROM {lit}"
                return f"{lhs} {op_val} {lit}"
            if op in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE):
                return None

        # Strip outer quotes and whitespace for text operations (keep literal single/double quote searches if stripping empties it)
        raw_str = str(val).strip()
        stripped_val = raw_str.strip('"\'“”‘’«»`').strip()
        clean_val = stripped_val if stripped_val else raw_str

        # Text matching
        if op == FilterOperator.CONTAINS:
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            tokens = cls.parse_search_tokens(raw_str)
            if not tokens:
                return None
            term_op = cls._normalize_boolean_op(f.term_logic)
            join_op = f" {term_op} "
            word_preds = [
                cls._build_like_expr(base, "%", t if f.case_sensitive else t.lower(), "%", negated=False)
                for t in tokens
            ]
            if len(word_preds) > 1:
                return f"({join_op.join(word_preds)})"
            return word_preds[0]

        if op == FilterOperator.NOT_CONTAINS:
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            tokens = cls.parse_search_tokens(raw_str)
            if not tokens:
                return None
            term_op = cls._normalize_boolean_op(f.term_logic)
            # De Morgan's Law: NOT(A OR B) == (NOT A AND NOT B); NOT(A AND B) == (NOT A OR NOT B)
            demorgan_op = "AND" if term_op == "OR" else "OR"
            preds = [
                cls._build_like_expr(base, "%", t if f.case_sensitive else t.lower(), "%", negated=True)
                for t in tokens
            ]
            if len(preds) > 1:
                return f"({col_sql} IS NULL OR ({f' {demorgan_op} '.join(preds)}))"
            return f"({col_sql} IS NULL OR {preds[0]})"

        if op == FilterOperator.STARTS_WITH:
            term = clean_val if f.case_sensitive else clean_val.lower()
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return cls._build_like_expr(base, "", term, "%", negated=False)

        if op == FilterOperator.ENDS_WITH:
            term = clean_val if f.case_sensitive else clean_val.lower()
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return cls._build_like_expr(base, "%", term, "", negated=False)

        if op == FilterOperator.EQUALS:
            if is_numeric:
                num_lit = cls._format_numeric_literal(val)
                if num_lit is None:
                    return None
                if has_native_numeric:
                    return f"{col_sql} = {num_lit}"
                return f"TRY_CAST({col_sql} AS DOUBLE) = {num_lit}"
            esc = cls.escape_str_literal(clean_val.lower() if not f.case_sensitive else clean_val)
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return f"{base} = '{esc}'"

        if op == FilterOperator.NOT_EQUALS:
            if is_numeric:
                num_lit = cls._format_numeric_literal(val)
                if num_lit is None:
                    return None
                if has_native_numeric:
                    return f"{col_sql} IS DISTINCT FROM {num_lit}"
                return f"TRY_CAST({col_sql} AS DOUBLE) IS DISTINCT FROM {num_lit}"
            esc = cls.escape_str_literal(clean_val.lower() if not f.case_sensitive else clean_val)
            base = f"CAST({col_sql} AS VARCHAR)" if f.case_sensitive else f"LOWER(CAST({col_sql} AS VARCHAR))"
            return f"({col_sql} IS NULL OR {base} != '{esc}')"

        # Numeric comparisons
        if op in (FilterOperator.GT, FilterOperator.GTE, FilterOperator.LT, FilterOperator.LTE):
            num_lit = cls._format_numeric_literal(val)
            if num_lit is None:
                return None
            if has_native_numeric:
                return f"{col_sql} {op_val} {num_lit}"
            return f"TRY_CAST({col_sql} AS DOUBLE) {op_val} {num_lit}"

        if op == FilterOperator.BETWEEN:
            if f.value_to is not None:
                raw_min, raw_max = val, f.value_to
            elif isinstance(val, (tuple, list)) and len(val) == 2:
                raw_min, raw_max = val[0], val[1]
            else:
                return None
            min_lit = cls._format_numeric_literal(raw_min)
            max_lit = cls._format_numeric_literal(raw_max)
            if min_lit is None or max_lit is None:
                return None
            if Decimal(min_lit) > Decimal(max_lit):
                min_lit, max_lit = max_lit, min_lit
            if has_native_numeric:
                return f"{col_sql} BETWEEN {min_lit} AND {max_lit}"
            return f"TRY_CAST({col_sql} AS DOUBLE) BETWEEN {min_lit} AND {max_lit}"

        return None

    @classmethod
    def build_select_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Compile a full SELECT query with filtering, grouping, sorting, and pagination."""
        where_clause = cls.build_where_clause(spec, schema_columns)

        # Check if query is an aggregation / group by
        if spec.group_by_columns or spec.aggregations:
            return cls._build_aggregated_query(
                table_ref, spec, where_clause, schema_columns=schema_columns
            )

        # Standard projection query
        select_cols = (
            ", ".join(cls.quote_ident(c) for c in spec.selected_columns)
            if spec.selected_columns
            else "*"
        )

        query = f"SELECT {select_cols} FROM {table_ref} {where_clause}".strip()

        # Ordering
        if spec.order_by:
            order_items = []
            for col, asc in spec.order_by:
                direction = "ASC" if asc else "DESC"
                order_items.append(f"{cls.quote_ident(col)} {direction}")
            query += " ORDER BY " + ", ".join(order_items)

        # Pagination
        if spec.limit is not None:
            query += f" LIMIT {max(0, int(spec.limit))}"
        if spec.offset is not None:
            query += f" OFFSET {max(0, int(spec.offset))}"

        return query

    @classmethod
    def _build_aggregated_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        where_clause: str,
        include_order_by: bool = True,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Build GROUP BY with aggregations."""
        select_parts: list[str] = []
        group_by_parts: list[str] = []
        col_type_map = {c.name: c for c in schema_columns} if schema_columns else {}

        if spec.group_by_columns:
            for col in spec.group_by_columns:
                quoted = cls.quote_ident(col)
                select_parts.append(quoted)
                group_by_parts.append(quoted)

        if spec.aggregations:
            for agg in spec.aggregations:
                alias_quoted = cls.quote_ident(agg.display_alias)
                col_meta = col_type_map.get(agg.column)
                expr = cls._build_agg_expr(agg.func, agg.column, col_meta=col_meta)
                select_parts.append(f"{expr} AS {alias_quoted}")

        if not select_parts:
            select_parts.append("COUNT(*) AS total_count")

        select_clause = ", ".join(select_parts)
        query = f"SELECT {select_clause} FROM {table_ref} {where_clause}".strip()

        if group_by_parts:
            query += " GROUP BY " + ", ".join(group_by_parts)

        if include_order_by:
            if spec.order_by:
                order_items = []
                for col, asc in spec.order_by:
                    direction = "ASC" if asc else "DESC"
                    order_items.append(f"{cls.quote_ident(col)} {direction}")
                query += " ORDER BY " + ", ".join(order_items)
            elif spec.aggregations:
                # Default order by first aggregation DESC
                first_agg_alias = cls.quote_ident(spec.aggregations[0].display_alias)
                query += f" ORDER BY {first_agg_alias} DESC"

        if spec.limit is not None:
            query += f" LIMIT {max(0, int(spec.limit))}"
        if spec.offset is not None:
            query += f" OFFSET {max(0, int(spec.offset))}"

        return query

    @classmethod
    def _build_agg_expr(
        cls,
        func: AggregationFunc | str,
        col: str,
        col_meta: ColumnMeta | None = None,
    ) -> str:
        func_enum = (
            func
            if isinstance(func, AggregationFunc)
            else AggregationFunc(str(func).strip().lower())
        )
        if func_enum == AggregationFunc.COUNT and col == "*":
            return "COUNT(*)"
        col_quoted = cls.quote_ident(col)
        if func_enum == AggregationFunc.COUNT:
            return f"COUNT({col_quoted})"
        if func_enum == AggregationFunc.COUNT_DISTINCT:
            return f"COUNT(DISTINCT {col_quoted})"
        is_native_num = col_meta is not None and col_meta.has_native_numeric_type()
        if func_enum == AggregationFunc.SUM:
            return f"SUM({col_quoted})" if is_native_num else f"SUM(TRY_CAST({col_quoted} AS DOUBLE))"
        if func_enum == AggregationFunc.AVG:
            return f"AVG({col_quoted})" if is_native_num else f"AVG(TRY_CAST({col_quoted} AS DOUBLE))"
        if func_enum == AggregationFunc.MIN:
            return f"MIN({col_quoted})"
        if func_enum == AggregationFunc.MAX:
            return f"MAX({col_quoted})"
        raise ValueError(f"Funzione di aggregazione non supportata: {func!r}")

    @classmethod
    def build_count_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """Build query to count matching rows without fetching them."""
        where_clause = cls.build_where_clause(spec, schema_columns)
        if spec.group_by_columns:
            group_sql = ", ".join(cls.quote_ident(c) for c in spec.group_by_columns)
            sub = f"SELECT 1 FROM {table_ref} {where_clause} GROUP BY {group_sql}".strip()
            return f"SELECT COUNT(*) FROM ({sub}) AS subquery"
        if spec.aggregations:
            count_spec = replace(spec, limit=None, offset=None, order_by=None)
            sub = cls._build_aggregated_query(
                table_ref, count_spec, where_clause, include_order_by=False, schema_columns=schema_columns
            )
            return f"SELECT COUNT(*) FROM ({sub}) AS subquery"
        return f"SELECT COUNT(*) FROM {table_ref} {where_clause}".strip()

    @classmethod
    def build_export_query(
        cls,
        table_ref: str,
        spec: QuerySpec,
        output_path: str,
        export_format: str = "csv",
        schema_columns: list[ColumnMeta] | None = None,
    ) -> str:
        """
        Build an out-of-core COPY query for direct streaming export to disk.
        Does not load the result into Python memory.
        """
        fmt = export_format.lower().strip()
        if fmt not in ("csv", "parquet", "json"):
            raise ValueError(f"Formato di esportazione non supportato: {export_format!r}")

        export_spec = replace(spec, limit=None, offset=None)
        inner_select = cls.build_select_query(table_ref, export_spec, schema_columns)
        clean_out = cls.escape_str_literal(output_path)

        if fmt == "parquet":
            return f"COPY ({inner_select}) TO '{clean_out}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        elif fmt == "json":
            return f"COPY ({inner_select}) TO '{clean_out}' (FORMAT JSON, ARRAY true)"
        else:
            return f"COPY ({inner_select}) TO '{clean_out}' WITH (FORMAT CSV, HEADER true, DELIMITER ',')"
