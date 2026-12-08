"""Source-layer generator for the AI spend views.

Each source is rendered with the exact same column list (COLS), so the
union in VW_AI_USAGE_ALL can never drift out of alignment. Each source
can have several variants (fallbacks); the deploy block tries them in
order and falls back to an empty placeholder view if none compile.
"""

AU = "SNOWFLAKE.ACCOUNT_USAGE"
CUTOVER = "'2026-01-05'::DATE"   # AI_FUNCTIONS view replaces AISQL / doc-processing views from this date

COLS = [
    ("USAGE_TIME", "TIMESTAMP_LTZ"),
    ("USAGE_DATE", "DATE"),            # UTC day, same as METERING_DAILY_HISTORY
    ("SOURCE_VIEW", "VARCHAR"),
    ("SERVICE_TYPE", "VARCHAR"),
    ("AI_PRODUCT", "VARCHAR"),
    ("COST_CLASS", "VARCHAR"),         # AI_SERVICE | AI_COMPUTE | ML_COMPUTE | USAGE_ONLY
    ("SURFACE", "VARCHAR"),
    ("USER_ID", "VARCHAR"),
    ("USER_NAME", "VARCHAR"),
    ("ROLE_NAME", "VARCHAR"),
    ("WAREHOUSE_ID", "NUMBER(38,0)"),
    ("QUERY_ID", "VARCHAR"),
    ("REQUEST_ID", "VARCHAR"),
    ("PARENT_REQUEST_ID", "VARCHAR"),
    ("OBJECT_TYPE", "VARCHAR"),
    ("OBJECT_ID", "VARCHAR"),
    ("OBJECT_DATABASE", "VARCHAR"),
    ("OBJECT_SCHEMA", "VARCHAR"),
    ("OBJECT_NAME", "VARCHAR"),
    ("FUNCTION_NAME", "VARCHAR"),
    ("MODEL_NAME", "VARCHAR"),
    ("INPUT_TOKENS", "NUMBER(38,0)"),
    ("OUTPUT_TOKENS", "NUMBER(38,0)"),
    ("CACHE_READ_TOKENS", "NUMBER(38,0)"),
    ("CACHE_WRITE_TOKENS", "NUMBER(38,0)"),
    ("TOTAL_TOKENS", "NUMBER(38,0)"),
    ("PAGES", "NUMBER(38,0)"),
    ("DOCUMENTS", "NUMBER(38,0)"),
    ("REQUESTS", "NUMBER(38,0)"),
    ("CREDITS", "NUMBER(38,9)"),
    ("INCLUDE_IN_TOTAL", "BOOLEAN"),
    ("GRANULAR_FORMAT", "VARCHAR"),    # FLAT | ARRAY_BY_CALL | OBJECT_BY_MODEL | GATEWAY_BY_MODEL | NONE
    ("QUERY_TAG", "VARCHAR"),
    ("INFERENCE_REGION", "VARCHAR"),
    ("USER_TAGS", "VARIANT"),
    ("OBJECT_TAGS", "VARIANT"),
    ("TOKENS_GRANULAR", "VARIANT"),
    ("CREDITS_GRANULAR", "VARIANT"),
    ("DETAIL", "VARIANT"),
]
COL_NAMES = [c for c, _ in COLS]


def q(s):
    return "'" + s + "'"


def utc_date(expr):
    return f"TO_DATE(CONVERT_TIMEZONE('UTC', {expr}))"


class Part:
    def __init__(self, label, from_, cols, where=None):
        unknown = set(cols) - set(COL_NAMES)
        assert not unknown, (label, unknown)
        assert "USAGE_TIME" in cols, label
        self.label, self.from_, self.cols, self.where = label, from_, cols, where

    def sql(self):
        lines = []
        for name, typ in COLS:
            if name == "USAGE_DATE":
                expr = utc_date(self.cols["USAGE_TIME"])
            elif name == "SOURCE_VIEW":
                expr = q(self.label)
            else:
                expr = self.cols.get(name, "NULL")
            lines.append(f"    CAST({expr} AS {typ}) AS {name}")
        s = "SELECT\n" + ",\n".join(lines) + f"\nFROM {self.from_}"
        if self.where:
            s += f"\nWHERE {self.where}"
        return s


class Source:
    def __init__(self, target, comment, variants, note=""):
        self.target, self.comment, self.variants, self.note = target, comment, variants, note

    @staticmethod
    def variant_sql(parts):
        return "\nUNION ALL\n".join(p.sql() for p in parts)

    @staticmethod
    def variant_label(parts):
        return " + ".join(p.label for p in parts)

    def block(self):
        out = [f"-- {self.target}: {self.comment}"]
        if self.note:
            out += [f"-- {line}" for line in self.note.strip().splitlines()]
        out.append("EXECUTE IMMEDIATE $$\nDECLARE\n  errs STRING DEFAULT '';\nBEGIN")
        for parts in self.variants:
            label = self.variant_label(parts)
            body = self.variant_sql(parts).replace("\n", "\n    ")
            out.append(
                f"  BEGIN\n"
                f"    CREATE OR REPLACE VIEW {self.target}\n"
                f"      COMMENT = 'AI spend source layer. Source: {label}'\n"
                f"    AS\n    {body};\n"
                f"    INSERT INTO AI_SOURCE_DEPLOY_LOG (TARGET_VIEW, SOURCE_USED, STATUS, MESSAGE)\n"
                f"      VALUES ('{self.target}', '{label}', 'LIVE', NULLIF(:errs, ''));\n"
                f"    RETURN '{self.target}: LIVE from {label}';\n"
                f"  EXCEPTION WHEN OTHER THEN\n"
                f"    errs := errs || '[{label}] ' || SQLERRM || ' ';\n"
                f"  END;"
            )
        out.append(
            f"  CREATE OR REPLACE VIEW {self.target}\n"
            f"    COMMENT = 'AI spend source layer. PLACEHOLDER - source not available in this account'\n"
            f"  AS SELECT * FROM VW_AI__EMPTY_SOURCE;\n"
            f"  INSERT INTO AI_SOURCE_DEPLOY_LOG (TARGET_VIEW, SOURCE_USED, STATUS, MESSAGE)\n"
            f"    VALUES ('{self.target}', NULL, 'PLACEHOLDER', :errs);\n"
            f"  RETURN '{self.target}: PLACEHOLDER (' || errs || ')';\n"
            f"END;\n$$;"
        )
        return "\n".join(out)


def empty_view():
    lines = [f"    CAST(NULL AS {t}) AS {c}" for c, t in COLS]
    return ("CREATE OR REPLACE VIEW VW_AI__EMPTY_SOURCE\n"
            "  COMMENT = 'Typed empty row set used when an ACCOUNT_USAGE AI view is not available'\n"
            "AS\nSELECT\n" + ",\n".join(lines) + "\nFROM (SELECT 1 AS X)\nWHERE 1 = 0;")


# --------------------------------------------------------------------------
# helpers for common expressions
# --------------------------------------------------------------------------

def ai_metric(alias, metric, unit):
    return (f"GET(GET(FILTER({alias}.METRICS, x -> x['key']['metric']::STRING = '{metric}' "
            f"AND x['key']['unit']::STRING = '{unit}'), 0), 'value')")


def models_from_array(expr):
    return f"ARRAY_TO_STRING(ARRAY_DISTINCT(TRANSFORM({expr}, x -> x['model']::STRING)), ',')"


def models_from_object(expr):
    return f"ARRAY_TO_STRING(OBJECT_KEYS({expr}), ',')"


def agent_like_cols(a, service, product, surface_expr, object_extra=None, detail_extra=""):
    cols = {
        "USAGE_TIME": f"{a}.START_TIME",
        "SERVICE_TYPE": q(service),
        "AI_PRODUCT": q(product),
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": surface_expr,
        "USER_ID": f"{a}.USER_ID",
        "USER_NAME": f"{a}.USER_NAME",
        "ROLE_NAME": f"{a}.METADATA['role_name']",
        "REQUEST_ID": f"{a}.REQUEST_ID",
        "PARENT_REQUEST_ID": f"{a}.PARENT_REQUEST_ID",
        "OBJECT_TYPE": "'AGENT'",
        "OBJECT_ID": f"{a}.AGENT_ID",
        "OBJECT_DATABASE": f"{a}.AGENT_DATABASE_NAME",
        "OBJECT_SCHEMA": f"{a}.AGENT_SCHEMA_NAME",
        "OBJECT_NAME": f"{a}.AGENT_NAME",
        "MODEL_NAME": models_from_array(f"{a}.TOKENS_GRANULAR"),
        "TOTAL_TOKENS": f"{a}.TOKENS",
        "REQUESTS": "1",
        "CREDITS": f"{a}.TOKEN_CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'ARRAY_BY_CALL'",
        "INFERENCE_REGION": f"{a}.METADATA['inference_region']",
        "USER_TAGS": f"{a}.USER_TAGS",
        "OBJECT_TAGS": f"{a}.AGENT_TAGS",
        "TOKENS_GRANULAR": f"{a}.TOKENS_GRANULAR",
        "CREDITS_GRANULAR": f"{a}.CREDITS_GRANULAR",
        "DETAIL": f"OBJECT_CONSTRUCT('metadata', {a}.METADATA, 'end_time', {a}.END_TIME{detail_extra})",
    }
    if object_extra:
        cols.update(object_extra)
    return cols


def agent_tool_sql_cols(a, product, surface_expr, with_agent=True):
    cols = {
        "USAGE_TIME": f"{a}.START_TIME",
        "SERVICE_TYPE": "'WAREHOUSE_METERING'",
        "AI_PRODUCT": q(product),
        "COST_CLASS": "'AI_COMPUTE'",
        "SURFACE": surface_expr,
        "USER_ID": f"{a}.USER_ID",
        "USER_NAME": f"{a}.USER_NAME",
        "ROLE_NAME": f"{a}.METADATA['role_name']",
        "REQUEST_ID": f"{a}.REQUEST_ID",
        "PARENT_REQUEST_ID": f"{a}.PARENT_REQUEST_ID",
        "FUNCTION_NAME": "'AGENT_TOOL_SQL'",
        "CREDITS": f"{a}.METADATA['sql_query_credits']",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'NONE'",
        "USER_TAGS": f"{a}.USER_TAGS",
        "DETAIL": f"OBJECT_CONSTRUCT('sql_query_warehouses', {a}.METADATA['sql_query_warehouses'])",
    }
    if with_agent:
        cols.update({
            "OBJECT_TYPE": "'AGENT'",
            "OBJECT_ID": f"{a}.AGENT_ID",
            "OBJECT_DATABASE": f"{a}.AGENT_DATABASE_NAME",
            "OBJECT_SCHEMA": f"{a}.AGENT_SCHEMA_NAME",
            "OBJECT_NAME": f"{a}.AGENT_NAME",
            "OBJECT_TAGS": f"{a}.AGENT_TAGS",
        })
    return cols


TOOL_SQL_WHERE = "COALESCE(TRY_TO_NUMBER(TO_VARCHAR({a}.METADATA['sql_query_credits']), 38, 9), 0) <> 0"


def coco_cols(a, surface_expr):
    return {
        "USAGE_TIME": f"{a}.USAGE_TIME",
        "SERVICE_TYPE": f"'SNOWFLAKE_COCO_' || UPPER(COALESCE({surface_expr}, 'UNKNOWN'))",
        "AI_PRODUCT": "'Cortex Code'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": surface_expr,
        "USER_ID": f"{a}.USER_ID",
        "USER_NAME": f"{a}.USER_NAME",
        "ROLE_NAME": f"{a}.METADATA['role_name']",
        "REQUEST_ID": f"{a}.REQUEST_ID",
        "PARENT_REQUEST_ID": f"{a}.PARENT_REQUEST_ID",
        "MODEL_NAME": models_from_object(f"{a}.TOKENS_GRANULAR"),
        "TOTAL_TOKENS": f"{a}.TOKENS",
        "REQUESTS": "1",
        "CREDITS": f"{a}.TOKEN_CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'OBJECT_BY_MODEL'",
        "INFERENCE_REGION": f"{a}.METADATA['inference_region']",
        "USER_TAGS": f"{a}.USER_TAGS",
        "TOKENS_GRANULAR": f"{a}.TOKENS_GRANULAR",
        "CREDITS_GRANULAR": f"{a}.CREDITS_GRANULAR",
        "DETAIL": f"OBJECT_CONSTRUCT('metadata', {a}.METADATA)",
    }


# --------------------------------------------------------------------------
# source definitions (deploy order matters: dedupe joins reference earlier views)
# --------------------------------------------------------------------------

SOURCES = []

# 1. AI Functions (primary for all AISQL / AI_* functions from 2026-01-05)
h = "h"
pages = f"COALESCE({ai_metric(h, 'total', 'pages')}, {ai_metric(h, 'input', 'pages')})"
SOURCES.append(Source(
    "VW_AI_SRC_AI_FUNCTIONS", "AI_COMPLETE, AI_CLASSIFY, AI_EXTRACT, AI_PARSE_DOCUMENT, EMBED... (per query, function, model)",
    [[Part("CORTEX_AI_FUNCTIONS_USAGE_HISTORY", f"{AU}.CORTEX_AI_FUNCTIONS_USAGE_HISTORY h", {
        "USAGE_TIME": "h.START_TIME",
        "SERVICE_TYPE": "'AI_FUNCTIONS'",
        "AI_PRODUCT": f"CASE WHEN h.FUNCTION_NAME ILIKE '%PARSE_DOCUMENT%' OR COALESCE({pages}, 0) > 0 "
                      f"THEN 'Document Processing' ELSE 'AI Functions' END",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'SQL'",
        "USER_ID": "h.USER_ID",
        "ROLE_NAME": "ARRAY_TO_STRING(h.ROLE_NAMES, ',')",
        "WAREHOUSE_ID": "h.WAREHOUSE_ID",
        "QUERY_ID": "h.QUERY_ID",
        "FUNCTION_NAME": "h.FUNCTION_NAME",
        "MODEL_NAME": "h.MODEL_NAME",
        "INPUT_TOKENS": ai_metric(h, "input", "tokens"),
        "OUTPUT_TOKENS": ai_metric(h, "output", "tokens"),
        "TOTAL_TOKENS": f"COALESCE({ai_metric(h, 'total', 'tokens')}, "
                        f"NULLIF(COALESCE({ai_metric(h, 'input', 'tokens')}, 0) + COALESCE({ai_metric(h, 'output', 'tokens')}, 0), 0))",
        "PAGES": pages,
        "CREDITS": "h.CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'FLAT'",
        "QUERY_TAG": "h.QUERY_TAG",
        "DETAIL": "OBJECT_CONSTRUCT('is_completed', h.IS_COMPLETED, 'end_time', h.END_TIME, "
                  "'role_names', h.ROLE_NAMES, 'metrics', h.METRICS)",
    })]],
    note="Data starts 2026-01-05. USER_ID / QUERY_TAG / ROLE_NAMES are populated from 2026-02-16."))

# 2. Legacy document processing (counted only before cutover and only if the query is not in AI_FUNCTIONS)
SOURCES.append(Source(
    "VW_AI_SRC_DOC_PROCESSING_LEGACY", "AI_PARSE_DOCUMENT / AI_EXTRACT / Document AI before AI_FUNCTIONS existed",
    [[Part("CORTEX_DOCUMENT_PROCESSING_USAGE_HISTORY",
           f"{AU}.CORTEX_DOCUMENT_PROCESSING_USAGE_HISTORY d\n"
           f"LEFT JOIN (SELECT DISTINCT QUERY_ID FROM VW_AI_SRC_AI_FUNCTIONS WHERE QUERY_ID IS NOT NULL) n1\n"
           f"  ON n1.QUERY_ID = d.QUERY_ID", {
               "USAGE_TIME": "d.START_TIME",
               "SERVICE_TYPE": "'AI_FUNCTIONS'",
               "AI_PRODUCT": "'Document Processing'",
               "COST_CLASS": "'AI_SERVICE'",
               "SURFACE": "'SQL'",
               "QUERY_ID": "d.QUERY_ID",
               "FUNCTION_NAME": "d.FUNCTION_NAME",
               "MODEL_NAME": "d.MODEL_NAME",
               "PAGES": "d.PAGE_COUNT",
               "DOCUMENTS": "d.DOCUMENT_COUNT",
               "CREDITS": "d.CREDITS_USED",
               "INCLUDE_IN_TOTAL": f"{utc_date('d.START_TIME')} < {CUTOVER} AND n1.QUERY_ID IS NULL",
               "GRANULAR_FORMAT": "'NONE'",
               "DETAIL": "OBJECT_CONSTRUCT('operation_name', d.OPERATION_NAME, 'feature_count', d.FEATURE_COUNT, 'end_time', d.END_TIME)",
           })]],
    note="Rows from 2026-01-05 onward are kept for analysis but excluded from totals (AI_FUNCTIONS has them)."))

# 3. Legacy Document AI
SOURCES.append(Source(
    "VW_AI_SRC_DOCUMENT_AI_LEGACY", "Document AI (legacy view)",
    [[Part("DOCUMENT_AI_USAGE_HISTORY",
           f"{AU}.DOCUMENT_AI_USAGE_HISTORY d\n"
           f"LEFT JOIN (SELECT DISTINCT QUERY_ID FROM VW_AI_SRC_AI_FUNCTIONS WHERE QUERY_ID IS NOT NULL) n1\n"
           f"  ON n1.QUERY_ID = d.QUERY_ID\n"
           f"LEFT JOIN (SELECT DISTINCT QUERY_ID FROM VW_AI_SRC_DOC_PROCESSING_LEGACY WHERE QUERY_ID IS NOT NULL) n2\n"
           f"  ON n2.QUERY_ID = d.QUERY_ID", {
               "USAGE_TIME": "d.START_TIME",
               "SERVICE_TYPE": "'AI_FUNCTIONS'",
               "AI_PRODUCT": "'Document Processing'",
               "COST_CLASS": "'AI_SERVICE'",
               "SURFACE": "'Document AI'",
               "QUERY_ID": "d.QUERY_ID",
               "FUNCTION_NAME": "'DOCUMENT_AI'",
               "PAGES": "d.PAGE_COUNT",
               "DOCUMENTS": "d.DOCUMENT_COUNT",
               "CREDITS": "d.CREDITS_USED",
               "INCLUDE_IN_TOTAL": f"{utc_date('d.START_TIME')} < {CUTOVER} AND n1.QUERY_ID IS NULL AND n2.QUERY_ID IS NULL",
               "GRANULAR_FORMAT": "'NONE'",
               "DETAIL": "OBJECT_CONSTRUCT('operation_name', d.OPERATION_NAME, 'feature_count', d.FEATURE_COUNT, 'end_time', d.END_TIME)",
           })]],
    note="De-duplicated by QUERY_ID against AI_FUNCTIONS and the document-processing view."))

# 4. Legacy AISQL (deprecated 2027-01-15)
SOURCES.append(Source(
    "VW_AI_SRC_AISQL_LEGACY", "CORTEX_AISQL_USAGE_HISTORY (deprecated, kept for the period before AI_FUNCTIONS)",
    [[Part("CORTEX_AISQL_USAGE_HISTORY",
           f"{AU}.CORTEX_AISQL_USAGE_HISTORY a\n"
           f"LEFT JOIN (SELECT DISTINCT QUERY_ID FROM VW_AI_SRC_AI_FUNCTIONS WHERE QUERY_ID IS NOT NULL) n1\n"
           f"  ON n1.QUERY_ID = a.QUERY_ID", {
               "USAGE_TIME": "a.USAGE_TIME",
               "SERVICE_TYPE": "'AI_FUNCTIONS'",
               "AI_PRODUCT": "'AI Functions'",
               "COST_CLASS": "'AI_SERVICE'",
               "SURFACE": "'SQL'",
               "USER_ID": "a.USER_ID",
               "WAREHOUSE_ID": "TRY_TO_NUMBER(TO_VARCHAR(a.WAREHOUSE_ID))",
               "QUERY_ID": "a.QUERY_ID",
               "FUNCTION_NAME": "a.FUNCTION_NAME",
               "MODEL_NAME": "a.MODEL_NAME",
               "INPUT_TOKENS": "a.TOKENS_GRANULAR['input']",
               "OUTPUT_TOKENS": "a.TOKENS_GRANULAR['output']",
               "TOTAL_TOKENS": "a.TOKENS",
               "CREDITS": "a.TOKEN_CREDITS",
               "INCLUDE_IN_TOTAL": f"{utc_date('a.USAGE_TIME')} < {CUTOVER} AND n1.QUERY_ID IS NULL",
               "GRANULAR_FORMAT": "'FLAT'",
               "QUERY_TAG": "a.QUERY_TAG",
               "TOKENS_GRANULAR": "a.TOKENS_GRANULAR",
               "CREDITS_GRANULAR": "a.TOKEN_CREDITS_GRANULAR",
               "DETAIL": "OBJECT_CONSTRUCT('legacy_view', TRUE)",
           })]],
    note="CORTEX_FUNCTIONS_USAGE_HISTORY is not used: its data ended 2025-11-21, outside the 365-day retention."))

# 5-6. Cortex Agents (LLM credits) + agent tool SQL (warehouse credits)
SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_AGENTS", "Cortex Agents token credits (one row per agent request)",
    [[Part("CORTEX_AGENT_USAGE_HISTORY", f"{AU}.CORTEX_AGENT_USAGE_HISTORY a",
           agent_like_cols("a", "CORTEX_AGENTS", "Cortex Agents",
                           "COALESCE(a.METADATA['interaction_interface']::STRING, 'API')"))]],
    note="METADATA.ai_functions_credits is NOT added (already in AI_FUNCTIONS); kept in DETAIL for reference."))

SOURCES.append(Source(
    "VW_AI_SRC_AGENT_TOOL_SQL", "Warehouse credits of SQL the agents ran as tools",
    [[Part("CORTEX_AGENT_USAGE_HISTORY.METADATA.sql_query_credits", f"{AU}.CORTEX_AGENT_USAGE_HISTORY a",
           agent_tool_sql_cols("a", "Cortex Agents", "COALESCE(a.METADATA['interaction_interface']::STRING, 'API')"),
           where=TOOL_SQL_WHERE.format(a="a"))]],
    note="Warehouse credits, not AI-service credits. Can lag up to 8 hours."))

# 7-8. Snowflake Intelligence / CoWork
def cowork_variant(view, prefix, service, rich=True):
    extra = ""
    if rich:
        extra = (f", 'surface_id', c.{prefix}_ID, 'surface_name', c.{prefix}_NAME, 'surface_tags', c.{prefix}_TAGS")
    cols = agent_like_cols("c", service, "Snowflake Intelligence / CoWork", q("Snowflake Intelligence"),
                           detail_extra=extra)
    return [Part(view, f"{AU}.{view} c", cols)]

SOURCES.append(Source(
    "VW_AI_SRC_COWORK", "Snowflake Intelligence / CoWork token credits",
    [cowork_variant("SNOWFLAKE_COWORK_USAGE_HISTORY", "SNOWFLAKE_COWORK", "SNOWFLAKE_COWORK"),
     cowork_variant("SNOWFLAKE_COWORK_USAGE_HISTORY", "SNOWFLAKE_COWORK", "SNOWFLAKE_COWORK", rich=False),
     cowork_variant("SNOWFLAKE_INTELLIGENCE_USAGE_HISTORY", "SNOWFLAKE_INTELLIGENCE", "SNOWFLAKE_INTELLIGENCE"),
     cowork_variant("SNOWFLAKE_INTELLIGENCE_USAGE_HISTORY", "SNOWFLAKE_INTELLIGENCE", "SNOWFLAKE_INTELLIGENCE", rich=False)],
    note="Tries the CoWork view first, then the older Snowflake Intelligence name. Only one is used, so no double count."))

SOURCES.append(Source(
    "VW_AI_SRC_COWORK_TOOL_SQL", "Warehouse credits of SQL run by Snowflake Intelligence / CoWork",
    [[Part(f"{v}.METADATA.sql_query_credits", f"{AU}.{v} c",
           agent_tool_sql_cols("c", "Snowflake Intelligence / CoWork", q("Snowflake Intelligence"), with_agent=wa),
           where=TOOL_SQL_WHERE.format(a="c"))]
     for v in ("SNOWFLAKE_COWORK_USAGE_HISTORY", "SNOWFLAKE_INTELLIGENCE_USAGE_HISTORY") for wa in (True, False)]))

# 9. Cortex Code
cc_views = [("CORTEX_CODE_SNOWSIGHT_USAGE_HISTORY", "snowsight"),
            ("CORTEX_CODE_CLI_USAGE_HISTORY", "cli"),
            ("CORTEX_CODE_DESKTOP_USAGE_HISTORY", "desktop")]
def cc_part(view, surface):
    return Part(view, f"{AU}.{view} c", coco_cols("c", q(surface)))
SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_CODE", "Cortex Code (CLI, desktop, Snowsight) token credits",
    [[Part("SNOWFLAKE_COCO_USAGE_HISTORY", f"{AU}.SNOWFLAKE_COCO_USAGE_HISTORY c", coco_cols("c", "LOWER(c.INTERFACE)"))],
     [cc_part(*v) for v in cc_views],
     [cc_part(*v) for v in cc_views[:2]],
     [cc_part(*cc_views[1])]],
    note="Uses the combined COCO view when present, otherwise the per-surface views."))

# 10. Cortex Analyst
SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_ANALYST", "Cortex Analyst requests and credits",
    [[Part("CORTEX_ANALYST_USAGE_HISTORY", f"{AU}.CORTEX_ANALYST_USAGE_HISTORY a", {
        "USAGE_TIME": "a.START_TIME",
        "SERVICE_TYPE": "'CORTEX_ANALYST'",
        "AI_PRODUCT": "'Cortex Analyst'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'REST API'",
        "USER_NAME": "a.USERNAME",
        "REQUESTS": "a.REQUEST_COUNT",
        "CREDITS": "a.CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'NONE'",
        "DETAIL": "OBJECT_CONSTRUCT('end_time', a.END_TIME)",
    })]]))

# 11-13. Cortex Search
SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_SEARCH", "Cortex Search daily credits by service and consumption type (billing grain)",
    [[Part("CORTEX_SEARCH_DAILY_USAGE_HISTORY", f"{AU}.CORTEX_SEARCH_DAILY_USAGE_HISTORY s", {
        "USAGE_TIME": "s.USAGE_DATE",
        "SERVICE_TYPE": "'CORTEX_SEARCH'",
        "AI_PRODUCT": "'Cortex Search'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'Search service'",
        "OBJECT_TYPE": "'CORTEX_SEARCH_SERVICE'",
        "OBJECT_ID": "s.SERVICE_ID",
        "OBJECT_DATABASE": "s.DATABASE_NAME",
        "OBJECT_SCHEMA": "s.SCHEMA_NAME",
        "OBJECT_NAME": "s.SERVICE_NAME",
        "FUNCTION_NAME": "s.CONSUMPTION_TYPE",
        "MODEL_NAME": "s.MODEL_NAME",
        "CREDITS": "s.CREDITS",
        "INCLUDE_IN_TOTAL": "COALESCE(s.CONSUMPTION_TYPE, '') <> 'EMBED_TEXT_TOKENS'",
        "GRANULAR_FORMAT": "'NONE'",
    })]],
    note="EMBED_TEXT_TOKENS rows are kept but excluded from totals to avoid double counting."))

SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_SEARCH_SERVING_DETAIL", "Hourly serving credits (detail only, already in the daily view)",
    [[Part("CORTEX_SEARCH_SERVING_USAGE_HISTORY", f"{AU}.CORTEX_SEARCH_SERVING_USAGE_HISTORY s", {
        "USAGE_TIME": "s.START_TIME",
        "SERVICE_TYPE": "'CORTEX_SEARCH'",
        "AI_PRODUCT": "'Cortex Search'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'Search service'",
        "OBJECT_TYPE": "'CORTEX_SEARCH_SERVICE'",
        "OBJECT_DATABASE": "s.DATABASE_NAME",
        "OBJECT_SCHEMA": "s.SCHEMA_NAME",
        "OBJECT_NAME": "s.SERVICE_NAME",
        "FUNCTION_NAME": "'SERVING_HOURLY'",
        "CREDITS": "s.CREDITS",
        "INCLUDE_IN_TOTAL": "FALSE",
        "GRANULAR_FORMAT": "'NONE'",
        "DETAIL": "OBJECT_CONSTRUCT('end_time', s.END_TIME)",
    })]]))

SOURCES.append(Source(
    "VW_AI_SRC_CORTEX_SEARCH_BATCH_DETAIL", "Batch search queries (detail only, already in the daily view)",
    [[Part("CORTEX_SEARCH_BATCH_QUERY_USAGE_HISTORY", f"{AU}.CORTEX_SEARCH_BATCH_QUERY_USAGE_HISTORY s", {
        "USAGE_TIME": "s.START_TIME",
        "SERVICE_TYPE": "'CORTEX_SEARCH'",
        "AI_PRODUCT": "'Cortex Search'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'SQL batch'",
        "QUERY_ID": "s.QUERY_ID",
        "OBJECT_TYPE": "'CORTEX_SEARCH_SERVICE'",
        "OBJECT_ID": "s.SERVICE_ID",
        "OBJECT_DATABASE": "s.DATABASE_NAME",
        "OBJECT_SCHEMA": "s.SCHEMA_NAME",
        "OBJECT_NAME": "s.SERVICE_NAME",
        "FUNCTION_NAME": "s.CONSUMPTION_TYPE",
        "MODEL_NAME": "s.MODEL_NAME",
        "TOTAL_TOKENS": "s.TOKENS",
        "CREDITS": "s.CREDITS_USED",
        "INCLUDE_IN_TOTAL": "FALSE",
        "GRANULAR_FORMAT": "'FLAT'",
        "DETAIL": "OBJECT_CONSTRUCT('billable_indexed_data_bytes', s.BILLABLE_INDEXED_DATA_BYTES, "
                  "'billable_duration_seconds', s.BILLABLE_DURATION_SECONDS, 'end_time', s.END_TIME)",
    })]]))

# 14. Fine-tuning
SOURCES.append(Source(
    "VW_AI_SRC_FINE_TUNING", "Cortex fine-tuning training tokens and credits",
    [[Part("CORTEX_FINE_TUNING_USAGE_HISTORY", f"{AU}.CORTEX_FINE_TUNING_USAGE_HISTORY f", {
        "USAGE_TIME": "f.START_TIME",
        "SERVICE_TYPE": "'CORTEX_FINE_TUNING'",
        "AI_PRODUCT": "'Fine-tuning'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'SQL'",
        "FUNCTION_NAME": "'FINETUNE'",
        "MODEL_NAME": "f.MODEL_NAME",
        "TOTAL_TOKENS": "f.TOKENS",
        "CREDITS": "f.TOKEN_CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'FLAT'",
        "DETAIL": "OBJECT_CONSTRUCT('end_time', f.END_TIME)",
    })]]))

# 15. REST API (tokens only)
SOURCES.append(Source(
    "VW_AI_SRC_REST_API", "Cortex REST API (Complete / inference) tokens - no credits column",
    [[Part("CORTEX_REST_API_USAGE_HISTORY", f"{AU}.CORTEX_REST_API_USAGE_HISTORY r", {
        "USAGE_TIME": "r.START_TIME",
        "SERVICE_TYPE": "'AI_INFERENCE'",
        "AI_PRODUCT": "'Cortex REST API'",
        "COST_CLASS": "'USAGE_ONLY'",
        "SURFACE": "'REST API'",
        "USER_ID": "r.USER_ID",
        "REQUEST_ID": "r.REQUEST_ID",
        "MODEL_NAME": "r.MODEL_NAME",
        "INPUT_TOKENS": "r.TOKENS_GRANULAR['input']",
        "OUTPUT_TOKENS": "r.TOKENS_GRANULAR['output']",
        "TOTAL_TOKENS": "r.TOKENS",
        "REQUESTS": "1",
        "INCLUDE_IN_TOTAL": "FALSE",
        "GRANULAR_FORMAT": "'FLAT'",
        "INFERENCE_REGION": "r.INFERENCE_REGION",
        "TOKENS_GRANULAR": "r.TOKENS_GRANULAR",
        "DETAIL": "OBJECT_CONSTRUCT('end_time', r.END_TIME)",
    })]],
    note="Credits for REST calls show up in metering, not here; see VW_AI_RECONCILIATION_DAILY for the gap."))

# 16. AI Gateway
def gw(time_col):
    return [Part("AI_GATEWAY_USAGE_HISTORY", f"{AU}.AI_GATEWAY_USAGE_HISTORY g", {
        "USAGE_TIME": f"g.{time_col}",
        "SERVICE_TYPE": "COALESCE(g.SERVICE_TYPE, 'AI_INFERENCE')",
        "AI_PRODUCT": "'AI Gateway'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'AI Gateway'",
        "USER_ID": "g.USER_ID",
        "REQUEST_ID": "g.REQUEST_ID",
        "OBJECT_TYPE": "'AI_GATEWAY'",
        "OBJECT_ID": "g.GATEWAY_ID",
        "OBJECT_NAME": "g.GATEWAY_NAME",
        "MODEL_NAME": models_from_object("g.OPERATION_DETAILS"),
        "REQUESTS": "1",
        "CREDITS": "g.CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'GATEWAY_BY_MODEL'",
        "TOKENS_GRANULAR": "g.OPERATION_DETAILS",
        "CREDITS_GRANULAR": "g.CREDITS_GRANULAR",
        "DETAIL": "OBJECT_CONSTRUCT('metadata', g.METADATA)",
    })]
SOURCES.append(Source(
    "VW_AI_SRC_AI_GATEWAY", "AI Gateway inference credits by gateway and model",
    [gw("START_TIME"), gw("USAGE_TIME"), gw("END_TIME")],
    note="The timestamp column name is not documented yet; the first one that compiles is used."))

# 17. Provisioned throughput
SOURCES.append(Source(
    "VW_AI_SRC_PROVISIONED_THROUGHPUT", "Provisioned throughput (PTU) reservations",
    [[Part("CORTEX_PROVISIONED_THROUGHPUT_USAGE_HISTORY", f"{AU}.CORTEX_PROVISIONED_THROUGHPUT_USAGE_HISTORY p", {
        "USAGE_TIME": "p.INTERVAL_START_TIME",
        "SERVICE_TYPE": "'CORTEX_PROVISIONED_THROUGHPUT'",
        "AI_PRODUCT": "'Provisioned Throughput'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "'Reserved capacity'",
        "OBJECT_TYPE": "'PROVISIONED_THROUGHPUT'",
        "OBJECT_ID": "p.PROVISIONED_THROUGHPUT_ID",
        "MODEL_NAME": "p.MODEL_NAME",
        "CREDITS": "p.PTU_CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'NONE'",
        "DETAIL": "OBJECT_CONSTRUCT('ptu_count', p.PTU_COUNT, 'cloud', p.CLOUD_SERVICE_PROVIDER, "
                  "'term_start_date', p.TERM_START_DATE, 'term_end_date', p.TERM_END_DATE, 'interval_end', p.INTERVAL_END_TIME)",
    })]]))

# 18. Guardrails
SOURCES.append(Source(
    "VW_AI_SRC_GUARDRAILS", "Cortex AI Guardrails checks (data from 2026-04-08)",
    [[Part("CORTEX_AI_GUARDRAILS_USAGE_HISTORY", f"{AU}.CORTEX_AI_GUARDRAILS_USAGE_HISTORY g", {
        "USAGE_TIME": "g.USAGE_TIME",
        "SERVICE_TYPE": "'CORTEX_AI_GUARDRAILS'",
        "AI_PRODUCT": "'AI Guardrails'",
        "COST_CLASS": "'AI_SERVICE'",
        "SURFACE": "g.AGENTIC_SOURCE",
        "USER_ID": "g.USER_ID",
        "USER_NAME": "g.USER_NAME",
        "ROLE_NAME": "g.METADATA['role_name']",
        "REQUEST_ID": "g.REQUEST_ID",
        "PARENT_REQUEST_ID": "g.PARENT_REQUEST_ID",
        "FUNCTION_NAME": "'GUARDRAIL_CHECK'",
        "INPUT_TOKENS": "g.TOKENS_GRANULAR['input']",
        "OUTPUT_TOKENS": "g.TOKENS_GRANULAR['output']",
        "CACHE_READ_TOKENS": "g.TOKENS_GRANULAR['cache_read_input']",
        "CACHE_WRITE_TOKENS": "g.TOKENS_GRANULAR['cache_write_input']",
        "TOTAL_TOKENS": "g.TOKENS",
        "REQUESTS": "1",
        "CREDITS": "g.TOKEN_CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'FLAT'",
        "USER_TAGS": "g.USER_TAGS",
        "TOKENS_GRANULAR": "g.TOKENS_GRANULAR",
        "CREDITS_GRANULAR": "g.CREDITS_GRANULAR",
        "DETAIL": "OBJECT_CONSTRUCT('guardrails_signal', g.GUARDRAILS_SIGNAL, 'guardrail_results', g.GUARDRAIL_RESULTS, 'metadata', g.METADATA)",
    })]]))

# 19. Model serving (ML compute)
SOURCES.append(Source(
    "VW_AI_SRC_MODEL_SERVING", "Model Registry inference on SPCS or warehouses (ML compute)",
    [[Part("MODEL_SERVING_USAGE_HISTORY", f"{AU}.MODEL_SERVING_USAGE_HISTORY m", {
        "USAGE_TIME": "m.START_TIME",
        "SERVICE_TYPE": "'MODEL_SERVING_' || COALESCE(m.INVOCATION_TYPE, 'UNKNOWN')",
        "AI_PRODUCT": "'ML Model Serving'",
        "COST_CLASS": "'ML_COMPUTE'",
        "SURFACE": "m.INVOCATION_TYPE",
        "USER_NAME": "m.USER_NAME",
        "WAREHOUSE_ID": "m.WAREHOUSE_ID",
        "QUERY_ID": "m.QUERY_ID",
        "OBJECT_TYPE": "'MODEL'",
        "OBJECT_ID": "m.MODEL_ID",
        "OBJECT_DATABASE": "m.DATABASE_NAME",
        "OBJECT_SCHEMA": "m.SCHEMA_NAME",
        "OBJECT_NAME": "m.MODEL_NAME",
        "FUNCTION_NAME": "m.FUNCTION_NAME",
        "MODEL_NAME": "m.MODEL_NAME || IFF(m.MODEL_VERSION_NAME IS NULL, '', '/' || m.MODEL_VERSION_NAME)",
        "CREDITS": "m.CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'NONE'",
        "QUERY_TAG": "m.QUERY_TAG",
        "DETAIL": "OBJECT_CONSTRUCT('compute_pool', m.COMPUTE_POOL_NAME, 'service', m.SERVICE_NAME, "
                  "'workload_type', m.WORKLOAD_TYPE, 'model_version', m.MODEL_VERSION_NAME, 'end_time', m.END_TIME)",
    })]],
    note="Credits are estimates and can lag up to 8 hours. Classed ML_COMPUTE, reported next to (not inside) AI spend."))

# 20. Notebooks on container runtime (ML compute)
SOURCES.append(Source(
    "VW_AI_SRC_NOTEBOOKS", "Notebooks on container runtime (ML / data science compute)",
    [[Part("NOTEBOOKS_CONTAINER_RUNTIME_HISTORY", f"{AU}.NOTEBOOKS_CONTAINER_RUNTIME_HISTORY n", {
        "USAGE_TIME": "n.START_TIME",
        "SERVICE_TYPE": "'NOTEBOOKS_CONTAINER_RUNTIME'",
        "AI_PRODUCT": "'Notebooks (Container Runtime)'",
        "COST_CLASS": "'ML_COMPUTE'",
        "SURFACE": "'Snowsight Notebook'",
        "USER_ID": "n.USER_ID",
        "USER_NAME": "n.USER_NAME",
        "OBJECT_TYPE": "'NOTEBOOK'",
        "OBJECT_ID": "n.NOTEBOOK_ID",
        "OBJECT_NAME": "n.NOTEBOOK_NAME",
        "CREDITS": "n.CREDITS",
        "INCLUDE_IN_TOTAL": "TRUE",
        "GRANULAR_FORMAT": "'NONE'",
        "DETAIL": "OBJECT_CONSTRUCT('compute_pool', n.COMPUTE_POOL_NAME, 'service', n.SERVICE_NAME, "
                  "'execution_secs', n.NOTEBOOK_EXECUTION_TIME_SECS, 'end_time', n.END_TIME)",
    })]]))

# 21. Warehouse compute of AI SQL queries (total cost of ownership)
ai_query_ids = (
    "(\n  SELECT QUERY_ID, MIN(AI_PRODUCT) AS AI_PRODUCT, MIN(USER_ID) AS USER_ID, MIN(ROLE_NAME) AS ROLE_NAME\n"
    "  FROM (\n"
    "    SELECT QUERY_ID, AI_PRODUCT, USER_ID, ROLE_NAME FROM VW_AI_SRC_AI_FUNCTIONS\n"
    "    UNION ALL SELECT QUERY_ID, AI_PRODUCT, USER_ID, ROLE_NAME FROM VW_AI_SRC_AISQL_LEGACY WHERE INCLUDE_IN_TOTAL\n"
    "    UNION ALL SELECT QUERY_ID, AI_PRODUCT, USER_ID, ROLE_NAME FROM VW_AI_SRC_DOC_PROCESSING_LEGACY WHERE INCLUDE_IN_TOTAL\n"
    "  )\n  WHERE QUERY_ID IS NOT NULL\n  GROUP BY QUERY_ID\n) ai")
SOURCES.append(Source(
    "VW_AI_SRC_AI_QUERY_WAREHOUSE", "Warehouse credits attributed to queries that called AI functions",
    [[Part("QUERY_ATTRIBUTION_HISTORY (AI queries)",
           f"{AU}.QUERY_ATTRIBUTION_HISTORY qa\nJOIN {ai_query_ids}\n  ON ai.QUERY_ID = qa.QUERY_ID", {
               "USAGE_TIME": "qa.START_TIME",
               "SERVICE_TYPE": "'WAREHOUSE_METERING'",
               "AI_PRODUCT": "ai.AI_PRODUCT",
               "COST_CLASS": "'AI_COMPUTE'",
               "SURFACE": "'SQL'",
               "USER_ID": "ai.USER_ID",
               "USER_NAME": "qa.USER_NAME",
               "ROLE_NAME": "ai.ROLE_NAME",
               "WAREHOUSE_ID": "qa.WAREHOUSE_ID",
               "QUERY_ID": "qa.QUERY_ID",
               "FUNCTION_NAME": "'WAREHOUSE_COMPUTE_FOR_AI_QUERY'",
               "CREDITS": "COALESCE(qa.CREDITS_ATTRIBUTED_COMPUTE, 0) + COALESCE(qa.CREDITS_USED_QUERY_ACCELERATION, 0)",
               "INCLUDE_IN_TOTAL": "TRUE",
               "GRANULAR_FORMAT": "'NONE'",
               "QUERY_TAG": "qa.QUERY_TAG",
               "DETAIL": "OBJECT_CONSTRUCT('warehouse_name', qa.WAREHOUSE_NAME, 'root_query_id', qa.ROOT_QUERY_ID, "
                         "'parent_query_id', qa.PARENT_QUERY_ID)",
           })]],
    note="This is the whole query's warehouse cost (the non-AI part of the SQL is included). Idle time is not attributed."))

SOURCE_TARGETS = [s.target for s in SOURCES]
