"""Builds ai_spend_views.sql (deploy script for the AI spend view layer)."""
import sys
from gen_sources import SOURCES, SOURCE_TARGETS, COL_NAMES, empty_view

SCHEMA = "ECOMMERCE_DEV.COST_ANALYTICS"
WAREHOUSE = "SNOWFLAKE_LEARNING_WH"

OUT = []
def emit(s=""):
    OUT.append(s)

def section(title, body=""):
    bar = "-- " + "=" * 74
    emit(bar)
    emit(f"-- {title}")
    for line in body.strip("\n").splitlines():
        emit(f"-- {line}" if line else "--")
    emit(bar)

# ---------------------------------------------------------------------------
emit(f"""-- ============================================================================
-- AI SPEND VIEW LAYER  -  every AI cost in the Snowflake account, in one model
-- Target schema : {SCHEMA}      (change the USE statements below to move it)
-- Run as        : ACCOUNTADMIN, or a role with IMPORTED PRIVILEGES on SNOWFLAKE
-- How to run    : open in a Snowsight worksheet and use "Run All". Safe to re-run.
--                 The last step loads a year of data once (a few minutes); after that a task keeps it fresh.
-- ============================================================================
--
-- LAYERS
--   0  Config tables   AI_COST_CONFIG, AI_CREDIT_PRICE, AI_USE_CASE_MAP, AI_SOURCE_DEPLOY_LOG
--   1  Source views    VW_AI_SRC_*   one per ACCOUNT_USAGE AI view, all with the same 39 columns.
--                      Each is created inside a guarded block: if the source view is not
--                      available in this account/edition/region, an empty typed placeholder
--                      is created instead and the reason is written to AI_SOURCE_DEPLOY_LOG.
--   2  Unified fact    VW_AI_USAGE_ALL  (UNION ALL of layer 1)
--                      VW_AI_USAGE_FACT (+ users, user tags, department, price, use case)
--   3  Model grain     VW_AI_MODEL_TOKENS  (agent / Cortex Code / gateway token arrays flattened per model)
--   4  Analysis        daily, monthly, user, department, use case, model economics, agents,
--                      Cortex Code adoption, search, analyst, AI functions, query TCO,
--                      top spend items, anomalies, new/rising users, MTD forecast,
--                      provisioned throughput, guardrails, executive summary
--   5  Reconciliation  vs METERING_DAILY_HISTORY and USER_AI_USAGE_HISTORY, source health
--   6  Fast path       REFRESH_AI_SPEND() + a task every 3 hours materialize the fact and every
--                      view the dashboard reads into tables. Dashboards never touch ACCOUNT_USAGE.
--                      The fact table keeps history beyond the 365-day retention.
--
-- COST CLASSES (column COST_CLASS)
--   AI_SERVICE  Cortex / AI service credits billed as AI services          -> counted as AI spend
--   AI_COMPUTE  warehouse credits spent running AI work (AI SQL queries,    -> counted as AI spend
--               SQL tools called by agents)
--   ML_COMPUTE  model serving and container-runtime notebooks              -> reported separately
--   USAGE_ONLY  tokens without a credit column (Cortex REST API)            -> tokens only
--
-- DOUBLE-COUNT RULES (column INCLUDE_IN_TOTAL)
--   * AI_FUNCTIONS is the primary source from 2026-01-05. Legacy AISQL / document views count
--     only before that date and only for QUERY_IDs that AI_FUNCTIONS does not have.
--   * Agent / CoWork METADATA.ai_functions_credits is not added (those calls are in AI_FUNCTIONS).
--   * Cortex Search: daily view is billing grain; hourly serving and batch views are detail only;
--     EMBED_TEXT_TOKENS consumption is excluded.
--   * Always total with  SUM(AI_SPEND_CREDITS)  or  WHERE IS_AI_SPEND.
--
-- LATENCY: ACCOUNT_USAGE is 45 min - 3 h behind; agent tool SQL and model serving up to 8 h.
-- RETENTION: ACCOUNT_USAGE keeps 365 days. AI_USAGE_FACT_HISTORY keeps everything it has loaded.
-- ============================================================================

USE ROLE ACCOUNTADMIN;
USE WAREHOUSE {WAREHOUSE};
USE SCHEMA {SCHEMA};
""")

section("PRE-CHECK (optional): which AI usage views exist in this account", """
Run this on its own to see what the source layer will find.""")
emit("""SELECT TABLE_NAME
FROM SNOWFLAKE.INFORMATION_SCHEMA.VIEWS
WHERE TABLE_SCHEMA = 'ACCOUNT_USAGE'
  AND (TABLE_NAME ILIKE '%CORTEX%' OR TABLE_NAME ILIKE 'AI_%' OR TABLE_NAME ILIKE '%DOCUMENT_AI%'
       OR TABLE_NAME ILIKE 'SNOWFLAKE_%USAGE%' OR TABLE_NAME ILIKE '%MODEL_SERVING%'
       OR TABLE_NAME ILIKE '%NOTEBOOKS%' OR TABLE_NAME = 'USER_AI_USAGE_HISTORY')
ORDER BY TABLE_NAME;
""")

# ---------------------------------------------------------------------------
section("LAYER 0 - CONFIG TABLES", """
AI_COST_CONFIG     key/value settings (which user tag is the department, etc.)
AI_CREDIT_PRICE    USD per credit with effective dates (seeded with 3.00 - change it)
AI_USE_CASE_MAP    your mapping rules: query tag / agent / role / user / ... -> use case
AI_SOURCE_DEPLOY_LOG  which source views were LIVE or PLACEHOLDER at deploy time""")
emit("""CREATE TABLE IF NOT EXISTS AI_COST_CONFIG (
    CONFIG_KEY   VARCHAR NOT NULL,
    CONFIG_VALUE VARCHAR,
    NOTE         VARCHAR
);
MERGE INTO AI_COST_CONFIG t
USING (
    SELECT 'DEPARTMENT_TAG' AS CONFIG_KEY, 'COST_CENTER' AS CONFIG_VALUE,
           'Name of the user-level tag that holds the department / cost center' AS NOTE
    UNION ALL SELECT 'TEAM_TAG', 'TEAM', 'Name of the user-level tag that holds the team'
    UNION ALL SELECT 'SPIKE_MIN_CREDITS', '1', 'Minimum daily credits before a spike is flagged'
) s ON t.CONFIG_KEY = s.CONFIG_KEY
WHEN NOT MATCHED THEN INSERT (CONFIG_KEY, CONFIG_VALUE, NOTE) VALUES (s.CONFIG_KEY, s.CONFIG_VALUE, s.NOTE);

CREATE TABLE IF NOT EXISTS AI_CREDIT_PRICE (
    EFFECTIVE_FROM DATE          NOT NULL,
    USD_PER_CREDIT NUMBER(12,4)  NOT NULL,
    NOTE           VARCHAR
);
INSERT INTO AI_CREDIT_PRICE (EFFECTIVE_FROM, USD_PER_CREDIT, NOTE)
SELECT '2020-01-01'::DATE, 3.00, 'Default list price - replace with your contract rate'
WHERE NOT EXISTS (SELECT 1 FROM AI_CREDIT_PRICE);
-- Contract rate, if you have ORGANIZATION_USAGE access:
--   SELECT DATE, USAGE_TYPE, CURRENCY, EFFECTIVE_RATE
--   FROM SNOWFLAKE.ORGANIZATION_USAGE.RATE_SHEET_DAILY
--   WHERE ACCOUNT_NAME = CURRENT_ACCOUNT_NAME() ORDER BY DATE DESC;

CREATE TABLE IF NOT EXISTS AI_USE_CASE_MAP (
    PRIORITY      NUMBER(5,0) DEFAULT 100,  -- lower wins when several rules match
    MATCH_FIELD   VARCHAR NOT NULL,         -- QUERY_TAG | OBJECT_NAME | ROLE_NAME | USER_NAME | DEPARTMENT
                                            -- | AI_PRODUCT | FUNCTION_NAME | MODEL_NAME | WAREHOUSE_NAME
    PATTERN       VARCHAR NOT NULL,         -- ILIKE pattern, e.g. '%churn%'
    USE_CASE      VARCHAR NOT NULL,
    BUSINESS_UNIT VARCHAR,
    OWNER         VARCHAR,
    NOTES         VARCHAR,
    IS_ACTIVE     BOOLEAN DEFAULT TRUE
);
-- Examples (edit and run):
-- INSERT INTO AI_USE_CASE_MAP (PRIORITY, MATCH_FIELD, PATTERN, USE_CASE, BUSINESS_UNIT, OWNER) VALUES
--   (10, 'OBJECT_NAME', 'SALES_ASSISTANT%',      'Sales copilot agent',          'Sales',     'sales-data@company.com'),
--   (20, 'QUERY_TAG',   '%review_sentiment%',    'Product review sentiment',     'Ecommerce', 'catalog-team'),
--   (30, 'ROLE_NAME',   'DBT_%',                 'AI enrichment in dbt models',  'Data Eng',  'data-platform'),
--   (90, 'AI_PRODUCT',  'Cortex Code',           'Developer productivity',       'Engineering', NULL);

CREATE TABLE IF NOT EXISTS AI_SOURCE_DEPLOY_LOG (
    TARGET_VIEW VARCHAR,
    SOURCE_USED VARCHAR,
    STATUS      VARCHAR,
    MESSAGE     VARCHAR,
    DEPLOYED_AT TIMESTAMP_LTZ DEFAULT CURRENT_TIMESTAMP(),
    DEPLOYED_BY VARCHAR       DEFAULT CURRENT_USER()
);

CREATE OR REPLACE VIEW VW_AI_CREDIT_PRICE AS
SELECT
    EFFECTIVE_FROM,
    COALESCE(LEAD(EFFECTIVE_FROM) OVER (ORDER BY EFFECTIVE_FROM), '9999-12-31'::DATE) AS EFFECTIVE_TO,
    USD_PER_CREDIT
FROM AI_CREDIT_PRICE;
""")

# ---------------------------------------------------------------------------
section("LAYER 1 - SOURCE VIEWS (one per ACCOUNT_USAGE AI view, identical columns)", f"""
Common columns: {', '.join(COL_NAMES[:14])},
  {', '.join(COL_NAMES[14:28])},
  {', '.join(COL_NAMES[28:])}
Every block below returns a line such as  'VW_AI_SRC_X: LIVE from ...'  or  'PLACEHOLDER (...)'.""")
emit(empty_view())
emit()
for s in SOURCES:
    emit(s.block())
    emit()

emit("""-- VW_AI_SRC_USER_AI_USAGE: Snowflake's own per-user AI attribution (hourly, data from 2026-03-01).
-- Used for reconciliation and as an official per-user cross-check; not part of the UNION (it overlaps).
EXECUTE IMMEDIATE $$
BEGIN
  CREATE OR REPLACE VIEW VW_AI_SRC_USER_AI_USAGE
    COMMENT = 'Official per-user AI credits (USER_AI_USAGE_HISTORY). USER_ID 0 = unattributed'
  AS
  SELECT
      CAST(u.USAGE_HOUR AS TIMESTAMP_LTZ)                    AS USAGE_HOUR,
      TO_DATE(CONVERT_TIMEZONE('UTC', u.USAGE_HOUR))         AS USAGE_DATE,
      CAST(u.USER_ID AS VARCHAR)                             AS USER_ID,
      CAST(u.USER_NAME AS VARCHAR)                           AS USER_NAME,
      CAST(u.SERVICE_TYPE AS VARCHAR)                        AS SERVICE_TYPE,
      CAST(u.ENTITY_TYPE AS VARCHAR)                         AS ENTITY_TYPE,
      CAST(u.ENTITY_ID AS VARCHAR)                           AS ENTITY_ID,
      CAST(u.ENTITY_NAME AS VARCHAR)                         AS ENTITY_NAME,
      CAST(u.CREDITS AS NUMBER(38,9))                        AS CREDITS
  FROM SNOWFLAKE.ACCOUNT_USAGE.USER_AI_USAGE_HISTORY u;
  INSERT INTO AI_SOURCE_DEPLOY_LOG (TARGET_VIEW, SOURCE_USED, STATUS, MESSAGE)
    VALUES ('VW_AI_SRC_USER_AI_USAGE', 'USER_AI_USAGE_HISTORY', 'LIVE', NULL);
  RETURN 'VW_AI_SRC_USER_AI_USAGE: LIVE';
EXCEPTION WHEN OTHER THEN
  LET msg STRING := SQLERRM;
  CREATE OR REPLACE VIEW VW_AI_SRC_USER_AI_USAGE
    COMMENT = 'PLACEHOLDER - USER_AI_USAGE_HISTORY not available'
  AS
  SELECT CAST(NULL AS TIMESTAMP_LTZ) AS USAGE_HOUR, CAST(NULL AS DATE) AS USAGE_DATE,
         CAST(NULL AS VARCHAR) AS USER_ID, CAST(NULL AS VARCHAR) AS USER_NAME,
         CAST(NULL AS VARCHAR) AS SERVICE_TYPE, CAST(NULL AS VARCHAR) AS ENTITY_TYPE,
         CAST(NULL AS VARCHAR) AS ENTITY_ID, CAST(NULL AS VARCHAR) AS ENTITY_NAME,
         CAST(NULL AS NUMBER(38,9)) AS CREDITS
  FROM (SELECT 1 AS X) WHERE 1 = 0;
  INSERT INTO AI_SOURCE_DEPLOY_LOG (TARGET_VIEW, SOURCE_USED, STATUS, MESSAGE)
    VALUES ('VW_AI_SRC_USER_AI_USAGE', NULL, 'PLACEHOLDER', :msg);
  RETURN 'VW_AI_SRC_USER_AI_USAGE: PLACEHOLDER (' || msg || ')';
END;
$$;
""")

# ---------------------------------------------------------------------------
section("LAYER 2 - UNIFIED FACT")
emit("CREATE OR REPLACE VIEW VW_AI_USAGE_ALL\n  COMMENT = 'All AI usage rows from every source view, one shape'\nAS\n"
     + "\nUNION ALL\n".join(f"SELECT * FROM {t}" for t in SOURCE_TARGETS) + ";\n")

emit("""CREATE OR REPLACE VIEW VW_AI_USER_DIM
  COMMENT = 'Users with tags, department and team (from user-level object tags)'
AS
WITH cfg AS (
    SELECT
        UPPER(MAX(IFF(CONFIG_KEY = 'DEPARTMENT_TAG', CONFIG_VALUE, NULL))) AS DEPT_TAG,
        UPPER(MAX(IFF(CONFIG_KEY = 'TEAM_TAG', CONFIG_VALUE, NULL)))       AS TEAM_TAG
    FROM AI_COST_CONFIG
),
tag_rows AS (
    SELECT OBJECT_NAME, UPPER(TAG_NAME) AS TAG_NAME, TAG_VALUE
    FROM SNOWFLAKE.ACCOUNT_USAGE.TAG_REFERENCES
    WHERE DOMAIN = 'USER' AND OBJECT_DELETED IS NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY OBJECT_NAME, UPPER(TAG_NAME) ORDER BY TAG_DATABASE, TAG_SCHEMA) = 1
),
tags AS (
    SELECT OBJECT_NAME AS USER_NAME, OBJECT_AGG(TAG_NAME, TO_VARIANT(TAG_VALUE)) AS TAGS
    FROM tag_rows
    GROUP BY OBJECT_NAME
)
SELECT
    TO_VARCHAR(u.USER_ID)              AS USER_ID,
    u.NAME                             AS USER_NAME,
    u.LOGIN_NAME,
    u.DISPLAY_NAME,
    u.EMAIL,
    SPLIT_PART(u.EMAIL, '@', 2)        AS EMAIL_DOMAIN,
    u.TYPE                             AS USER_TYPE,
    u.DEFAULT_ROLE,
    u.DEFAULT_WAREHOUSE,
    u.CREATED_ON,
    u.DELETED_ON,
    u.LAST_SUCCESS_LOGIN,
    t.TAGS                             AS USER_TAG_VALUES,
    COALESCE(GET(t.TAGS, cfg.DEPT_TAG)::STRING, t.TAGS['DEPARTMENT']::STRING, t.TAGS['COST_CENTER']::STRING,
             t.TAGS['BUSINESS_UNIT']::STRING, 'Untagged') AS DEPARTMENT,
    COALESCE(GET(t.TAGS, cfg.TEAM_TAG)::STRING, t.TAGS['TEAM']::STRING) AS TEAM
FROM SNOWFLAKE.ACCOUNT_USAGE.USERS u
LEFT JOIN tags t ON t.USER_NAME = u.NAME
CROSS JOIN cfg;
""")

passthrough = [c for c in COL_NAMES if c not in ("USER_ID", "USER_NAME")]
pt_sql = ",\n".join(f"        a.{c}" for c in passthrough)
emit(f"""CREATE OR REPLACE VIEW VW_AI__USAGE_ENRICHED
  COMMENT = 'Internal: AI usage + resolved user + price + use-case key'
AS
WITH by_name AS (
    SELECT *
    FROM VW_AI_USER_DIM
    QUALIFY ROW_NUMBER() OVER (PARTITION BY UPPER(USER_NAME) ORDER BY IFF(DELETED_ON IS NULL, 0, 1), CREATED_ON DESC) = 1
),
base AS (
    SELECT
{pt_sql},
        a.USER_ID                                    AS SOURCE_USER_ID,
        a.USER_NAME                                  AS SOURCE_USER_NAME,
        COALESCE(ui.USER_ID, un.USER_ID, a.USER_ID)  AS USER_ID,
        COALESCE(ui.USER_NAME, un.USER_NAME, a.USER_NAME,
                 IFF(a.USER_ID IS NULL, '(no user)', '(unknown user ' || a.USER_ID || ')')) AS USER_NAME,
        COALESCE(ui.EMAIL, un.EMAIL)                 AS USER_EMAIL,
        COALESCE(ui.USER_TYPE, un.USER_TYPE)         AS USER_TYPE,
        COALESCE(ui.DEFAULT_ROLE, un.DEFAULT_ROLE)   AS USER_DEFAULT_ROLE,
        COALESCE(ui.DEPARTMENT, un.DEPARTMENT,
                 IFF(a.USER_ID IS NULL AND a.USER_NAME IS NULL, 'Not user-attributed', 'Untagged')) AS DEPARTMENT,
        COALESCE(ui.TEAM, un.TEAM)                   AS TEAM,
        COALESCE(ui.USER_TAG_VALUES, un.USER_TAG_VALUES) AS USER_TAG_VALUES,
        COALESCE(a.DETAIL['warehouse_name']::STRING, w.WAREHOUSE_NAME) AS WAREHOUSE_NAME,
        p.USD_PER_CREDIT,
        a.CREDITS * p.USD_PER_CREDIT                 AS COST_USD,
        IFF(LEFT(TRIM(a.QUERY_TAG), 1) = '{{', TRY_PARSE_JSON(a.QUERY_TAG), NULL) AS QUERY_TAG_JSON
    FROM VW_AI_USAGE_ALL a
    LEFT JOIN VW_AI_USER_DIM ui
           ON ui.USER_ID = a.USER_ID
    LEFT JOIN by_name un
           ON ui.USER_ID IS NULL AND UPPER(un.USER_NAME) = UPPER(a.USER_NAME)
    LEFT JOIN (SELECT DISTINCT WAREHOUSE_ID, WAREHOUSE_NAME FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
               QUALIFY ROW_NUMBER() OVER (PARTITION BY WAREHOUSE_ID ORDER BY WAREHOUSE_NAME) = 1) w
           ON w.WAREHOUSE_ID = a.WAREHOUSE_ID
    LEFT JOIN VW_AI_CREDIT_PRICE p
           ON a.USAGE_DATE >= p.EFFECTIVE_FROM AND a.USAGE_DATE < p.EFFECTIVE_TO
)
SELECT
    base.*,
    HASH(QUERY_TAG, OBJECT_NAME, ROLE_NAME, USER_NAME, DEPARTMENT, AI_PRODUCT, FUNCTION_NAME, MODEL_NAME, WAREHOUSE_NAME) AS UC_KEY
FROM base;
""")

def fact_select(src, extra=""):
    """The fact SELECT over an enriched relation. Used by the live view and by REFRESH_AI_SPEND (on a staged copy)."""
    return f"""WITH k AS (
    SELECT UC_KEY,
           ANY_VALUE(QUERY_TAG) AS QUERY_TAG, ANY_VALUE(OBJECT_NAME) AS OBJECT_NAME,
           ANY_VALUE(ROLE_NAME) AS ROLE_NAME, ANY_VALUE(USER_NAME) AS USER_NAME,
           ANY_VALUE(DEPARTMENT) AS DEPARTMENT, ANY_VALUE(AI_PRODUCT) AS AI_PRODUCT,
           ANY_VALUE(FUNCTION_NAME) AS FUNCTION_NAME, ANY_VALUE(MODEL_NAME) AS MODEL_NAME,
           ANY_VALUE(WAREHOUSE_NAME) AS WAREHOUSE_NAME
    FROM {src}
    GROUP BY UC_KEY
),
uc AS (
    SELECT k.UC_KEY, m.USE_CASE, m.BUSINESS_UNIT, m.OWNER
    FROM k
    JOIN AI_USE_CASE_MAP m
      ON COALESCE(m.IS_ACTIVE, TRUE)
     AND (CASE UPPER(m.MATCH_FIELD)
            WHEN 'QUERY_TAG'      THEN k.QUERY_TAG
            WHEN 'OBJECT_NAME'    THEN k.OBJECT_NAME
            WHEN 'ROLE_NAME'      THEN k.ROLE_NAME
            WHEN 'USER_NAME'      THEN k.USER_NAME
            WHEN 'DEPARTMENT'     THEN k.DEPARTMENT
            WHEN 'AI_PRODUCT'     THEN k.AI_PRODUCT
            WHEN 'FUNCTION_NAME'  THEN k.FUNCTION_NAME
            WHEN 'MODEL_NAME'     THEN k.MODEL_NAME
            WHEN 'WAREHOUSE_NAME' THEN k.WAREHOUSE_NAME
          END) ILIKE m.PATTERN
    QUALIFY ROW_NUMBER() OVER (PARTITION BY k.UC_KEY ORDER BY m.PRIORITY, m.USE_CASE) = 1
)
SELECT
    e.*,
    COALESCE(
        uc.USE_CASE,
        e.QUERY_TAG_JSON['use_case']::STRING, e.QUERY_TAG_JSON['usecase']::STRING,
        e.QUERY_TAG_JSON['app']::STRING, e.QUERY_TAG_JSON['application']::STRING,
        e.QUERY_TAG_JSON['project']::STRING,
        IFF(e.QUERY_TAG_JSON IS NULL, NULLIF(TRIM(LEFT(e.QUERY_TAG, 120)), ''), NULL),
        IFF(e.OBJECT_NAME IS NOT NULL, INITCAP(REPLACE(e.OBJECT_TYPE, '_', ' ')) || ': ' || e.OBJECT_NAME, NULL),
        e.AI_PRODUCT || ' - ' || e.DEPARTMENT
    ) AS USE_CASE,
    CASE
        WHEN uc.USE_CASE IS NOT NULL THEN 'MAPPING_TABLE'
        WHEN COALESCE(e.QUERY_TAG_JSON['use_case'], e.QUERY_TAG_JSON['usecase'], e.QUERY_TAG_JSON['app'],
                      e.QUERY_TAG_JSON['application'], e.QUERY_TAG_JSON['project']) IS NOT NULL THEN 'QUERY_TAG_JSON'
        WHEN e.QUERY_TAG_JSON IS NULL AND NULLIF(TRIM(e.QUERY_TAG), '') IS NOT NULL THEN 'QUERY_TAG'
        WHEN e.OBJECT_NAME IS NOT NULL THEN 'OBJECT'
        ELSE 'FALLBACK_PRODUCT_DEPARTMENT'
    END AS USE_CASE_SOURCE,
    COALESCE(uc.BUSINESS_UNIT, e.QUERY_TAG_JSON['business_unit']::STRING, e.QUERY_TAG_JSON['team']::STRING, e.DEPARTMENT) AS BUSINESS_UNIT,
    COALESCE(uc.OWNER, e.QUERY_TAG_JSON['owner']::STRING) AS USE_CASE_OWNER,
    (e.INCLUDE_IN_TOTAL AND e.COST_CLASS IN ('AI_SERVICE', 'AI_COMPUTE'))                    AS IS_AI_SPEND,
    IFF(e.INCLUDE_IN_TOTAL AND e.COST_CLASS IN ('AI_SERVICE', 'AI_COMPUTE'), e.CREDITS, 0)  AS AI_SPEND_CREDITS,
    IFF(e.INCLUDE_IN_TOTAL AND e.COST_CLASS IN ('AI_SERVICE', 'AI_COMPUTE'), e.COST_USD, 0) AS AI_SPEND_USD,
    IFF(e.INCLUDE_IN_TOTAL AND e.COST_CLASS = 'ML_COMPUTE', e.CREDITS, 0)                    AS ML_COMPUTE_CREDITS,
    IFF(e.INCLUDE_IN_TOTAL OR e.COST_CLASS = 'USAGE_ONLY', e.TOTAL_TOKENS, 0)                AS COUNTED_TOKENS{extra}
FROM {src} e
LEFT JOIN uc
       ON uc.UC_KEY = e.UC_KEY"""


emit("""DROP VIEW IF EXISTS VW_AI__USE_CASE_MATCH;  -- folded into the fact query below

CREATE OR REPLACE VIEW VW_AI_USAGE_FACT_LIVE
  COMMENT = 'The AI fact computed live from ACCOUNT_USAGE. Slow: read only by REFRESH_AI_SPEND, never by dashboards'
AS
""" + fact_select("VW_AI__USAGE_ENRICHED") + """;

-- The materialized fact. Kept forever, so history survives ACCOUNT_USAGE's 365-day retention.
CREATE TABLE IF NOT EXISTS AI_USAGE_FACT_HISTORY AS
SELECT *, CURRENT_TIMESTAMP() AS LOADED_AT FROM VW_AI_USAGE_FACT_LIVE WHERE 1 = 0;

CREATE OR REPLACE VIEW VW_AI_USAGE_FACT
  COMMENT = 'THE AI spend fact (materialized, refreshed by REFRESH_AI_SPEND). Total with SUM(AI_SPEND_CREDITS)'
AS
SELECT * EXCLUDE (LOADED_AT) FROM AI_USAGE_FACT_HISTORY;
""")

# ---------------------------------------------------------------------------
section("LAYER 3 - MODEL GRAIN (token arrays flattened to one row per model call)", """
Agents / CoWork: TOKENS_GRANULAR is an array of calls (model, service_type, input, cache, output);
                 credits come from the same position in CREDITS_GRANULAR.
Cortex Code:     objects keyed by model.   AI Gateway: OPERATION_DETAILS keyed by model.
Everything else: the row's own MODEL_NAME and token columns.
Requests without a granular breakdown keep their row credits under model '(unspecified)'.""")
common_cols = """f.USAGE_TIME, f.USAGE_DATE, f.SOURCE_VIEW, f.AI_PRODUCT, f.COST_CLASS, f.INCLUDE_IN_TOTAL,
    f.USER_NAME, f.DEPARTMENT, f.USE_CASE, f.BUSINESS_UNIT, f.OBJECT_TYPE, f.OBJECT_NAME,
    f.QUERY_ID, f.REQUEST_ID, f.SURFACE, f.USD_PER_CREDIT"""
def cred(base, key):
    return f"COALESCE(TRY_TO_NUMBER(TO_VARCHAR(GET({base}, '{key}')), 38, 9), 0)"
cg_arr = "GET(f.CREDITS_GRANULAR, t.index)"
cg_obj = "GET(f.CREDITS_GRANULAR, t.key)"
emit(f"""CREATE OR REPLACE VIEW VW_AI_MODEL_TOKENS
  COMMENT = 'One row per (usage row, model): tokens and credits at model grain'
AS
SELECT
    {common_cols},
    COALESCE(f.FUNCTION_NAME, f.SERVICE_TYPE)      AS CALL_TYPE,
    COALESCE(f.MODEL_NAME, '(unspecified)')        AS MODEL_NAME,
    f.INPUT_TOKENS, f.CACHE_READ_TOKENS, f.CACHE_WRITE_TOKENS, f.OUTPUT_TOKENS, f.TOTAL_TOKENS,
    f.PAGES,
    f.CREDITS
FROM VW_AI_USAGE_FACT f
WHERE f.GRANULAR_FORMAT NOT IN ('ARRAY_BY_CALL', 'OBJECT_BY_MODEL', 'GATEWAY_BY_MODEL')
  AND f.COST_CLASS IN ('AI_SERVICE', 'USAGE_ONLY')

UNION ALL
SELECT
    {common_cols},
    COALESCE(t.value['service_type']::STRING, f.SERVICE_TYPE),
    COALESCE(t.value['model']::STRING, '(unspecified)'),
    t.value['input']::NUMBER(38,0),
    t.value['cache_read_input']::NUMBER(38,0),
    t.value['cache_write_input']::NUMBER(38,0),
    t.value['output']::NUMBER(38,0),
    IFF(t.index IS NULL, f.TOTAL_TOKENS,
        COALESCE(t.value['input']::NUMBER(38,0), 0) + COALESCE(t.value['cache_read_input']::NUMBER(38,0), 0)
      + COALESCE(t.value['cache_write_input']::NUMBER(38,0), 0) + COALESCE(t.value['output']::NUMBER(38,0), 0)),
    NULL,
    IFF(t.index IS NULL, f.CREDITS,
        {cred(cg_arr, 'input')} + {cred(cg_arr, 'cache_read_input')}
      + {cred(cg_arr, 'cache_write_input')} + {cred(cg_arr, 'output')})
FROM VW_AI_USAGE_FACT f,
     LATERAL FLATTEN(INPUT => f.TOKENS_GRANULAR, OUTER => TRUE) t
WHERE f.GRANULAR_FORMAT = 'ARRAY_BY_CALL'

UNION ALL
SELECT
    {common_cols},
    f.SURFACE,
    COALESCE(t.key, '(unspecified)'),
    t.value['input']::NUMBER(38,0),
    t.value['cache_read_input']::NUMBER(38,0),
    t.value['cache_write_input']::NUMBER(38,0),
    t.value['output']::NUMBER(38,0),
    IFF(t.key IS NULL, f.TOTAL_TOKENS,
        COALESCE(t.value['input']::NUMBER(38,0), 0) + COALESCE(t.value['cache_read_input']::NUMBER(38,0), 0)
      + COALESCE(t.value['cache_write_input']::NUMBER(38,0), 0) + COALESCE(t.value['output']::NUMBER(38,0), 0)),
    NULL,
    IFF(t.key IS NULL, f.CREDITS,
        {cred(cg_obj, 'input')} + {cred(cg_obj, 'cache_read_input')}
      + {cred(cg_obj, 'cache_write_input')} + {cred(cg_obj, 'output')})
FROM VW_AI_USAGE_FACT f,
     LATERAL FLATTEN(INPUT => f.TOKENS_GRANULAR, OUTER => TRUE) t
WHERE f.GRANULAR_FORMAT = 'OBJECT_BY_MODEL'

UNION ALL
SELECT
    {common_cols},
    'INFERENCE',
    COALESCE(t.key, '(unspecified)'),
    t.value['input_tokens']::NUMBER(38,0),
    NULL,
    NULL,
    t.value['output_tokens']::NUMBER(38,0),
    COALESCE(t.value['input_tokens']::NUMBER(38,0), 0) + COALESCE(t.value['output_tokens']::NUMBER(38,0), 0),
    NULL,
    IFF(t.key IS NULL, f.CREDITS, COALESCE(TRY_TO_NUMBER(TO_VARCHAR({cg_obj}), 38, 9), 0))
FROM VW_AI_USAGE_FACT f,
     LATERAL FLATTEN(INPUT => f.TOKENS_GRANULAR, OUTER => TRUE) t
WHERE f.GRANULAR_FORMAT = 'GATEWAY_BY_MODEL';
""")

TCO_BODY = """WITH ai AS (
    SELECT
        QUERY_ID,
        MIN(USAGE_TIME)                                          AS FIRST_SEEN,
        ANY_VALUE(USER_NAME)                                     AS USER_NAME,
        ANY_VALUE(DEPARTMENT)                                    AS DEPARTMENT,
        ANY_VALUE(USE_CASE)                                      AS USE_CASE,
        ARRAY_AGG(DISTINCT FUNCTION_NAME)                        AS FUNCTIONS,
        ARRAY_AGG(DISTINCT MODEL_NAME)                           AS MODELS,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0)) AS AI_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS WAREHOUSE_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', TOTAL_TOKENS, 0))     AS TOKENS,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', PAGES, 0))            AS PAGES,
        MAX(USD_PER_CREDIT)                                      AS USD_PER_CREDIT
    FROM VW_AI_USAGE_FACT
    WHERE QUERY_ID IS NOT NULL AND IS_AI_SPEND AND {ai_where}
    GROUP BY QUERY_ID
),
qh AS (
    SELECT QUERY_ID, WAREHOUSE_NAME, WAREHOUSE_SIZE, DATABASE_NAME, SCHEMA_NAME, ROLE_NAME, QUERY_TYPE,
           EXECUTION_STATUS, TOTAL_ELAPSED_TIME, ROWS_PRODUCED, QUERY_TAG, LEFT(QUERY_TEXT, 500) AS QUERY_TEXT_PREVIEW
    FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
    WHERE {qh_where}
      AND QUERY_ID IN (SELECT QUERY_ID FROM ai)
)
SELECT
    ai.*,
    ai.AI_CREDITS + ai.WAREHOUSE_CREDITS                              AS TOTAL_CREDITS,
    (ai.AI_CREDITS + ai.WAREHOUSE_CREDITS) * ai.USD_PER_CREDIT        AS TOTAL_USD,
    ROUND(ai.WAREHOUSE_CREDITS / NULLIF(ai.AI_CREDITS + ai.WAREHOUSE_CREDITS, 0), 4) AS WAREHOUSE_SHARE,
    qh.WAREHOUSE_NAME, qh.WAREHOUSE_SIZE, qh.DATABASE_NAME, qh.SCHEMA_NAME, qh.ROLE_NAME, qh.QUERY_TYPE,
    qh.EXECUTION_STATUS, ROUND(qh.TOTAL_ELAPSED_TIME / 1000, 1)       AS ELAPSED_SECONDS,
    qh.ROWS_PRODUCED,
    ROUND(ai.AI_CREDITS / NULLIF(qh.ROWS_PRODUCED, 0) * 1000, 6)      AS AI_CREDITS_PER_1K_ROWS,
    qh.QUERY_TAG, qh.QUERY_TEXT_PREVIEW
FROM ai
LEFT JOIN qh ON qh.QUERY_ID = ai.QUERY_ID"""


def tco_select(ai_where="TRUE", qh_where="START_TIME >= (SELECT DATEADD(day, -1, MIN(FIRST_SEEN)) FROM ai)"):
    return TCO_BODY.replace("{ai_where}", ai_where).replace("{qh_where}", qh_where)


# ---------------------------------------------------------------------------
section("LAYER 4 - ANALYSIS VIEWS", """
All amounts use AI_SPEND_CREDITS / AI_SPEND_USD, which already apply the double-count rules.""")

emit("""CREATE OR REPLACE VIEW VW_AI_DAILY_SPEND
  COMMENT = 'AI spend per UTC day, product, service type and cost class'
AS
SELECT
    USAGE_DATE,
    AI_PRODUCT,
    SERVICE_TYPE,
    COST_CLASS,
    SUM(AI_SPEND_CREDITS)                                    AS AI_CREDITS,
    SUM(AI_SPEND_USD)                                        AS AI_USD,
    SUM(ML_COMPUTE_CREDITS)                                  AS ML_COMPUTE_CREDITS,
    SUM(IFF(INCLUDE_IN_TOTAL, 0, CREDITS))                   AS DETAIL_ONLY_CREDITS,
    SUM(COUNTED_TOKENS)                                      AS TOKENS,
    SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', PAGES, 0))    AS PAGES,
    SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', REQUESTS, 0)) AS REQUESTS,
    COUNT(DISTINCT QUERY_ID)                                 AS QUERIES,
    COUNT(DISTINCT IFF(SOURCE_USER_ID IS NULL AND SOURCE_USER_NAME IS NULL, NULL, USER_NAME)) AS ACTIVE_USERS
FROM VW_AI_USAGE_FACT
GROUP BY USAGE_DATE, AI_PRODUCT, SERVICE_TYPE, COST_CLASS;

CREATE OR REPLACE VIEW VW_AI_MONTHLY_SPEND
  COMMENT = 'AI spend per month and product with month-over-month change and share'
AS
WITH m AS (
    SELECT
        DATE_TRUNC('month', USAGE_DATE)                       AS MONTH,
        AI_PRODUCT,
        SUM(AI_SPEND_CREDITS)                                 AS AI_CREDITS,
        SUM(AI_SPEND_USD)                                     AS AI_USD,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0)) AS AI_SERVICE_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS AI_COMPUTE_CREDITS,
        SUM(ML_COMPUTE_CREDITS)                               AS ML_COMPUTE_CREDITS,
        SUM(COUNTED_TOKENS)                                   AS TOKENS,
        COUNT(DISTINCT IFF(SOURCE_USER_ID IS NULL AND SOURCE_USER_NAME IS NULL, NULL, USER_NAME)) AS ACTIVE_USERS,
        COUNT(DISTINCT USE_CASE)                              AS USE_CASES
    FROM VW_AI_USAGE_FACT
    GROUP BY 1, 2
)
SELECT
    m.*,
    LAG(AI_CREDITS) OVER (PARTITION BY AI_PRODUCT ORDER BY MONTH)                                  AS PREV_MONTH_CREDITS,
    ROUND(100 * (AI_CREDITS / NULLIF(LAG(AI_CREDITS) OVER (PARTITION BY AI_PRODUCT ORDER BY MONTH), 0) - 1), 1) AS MOM_CHANGE_PCT,
    ROUND(100 * RATIO_TO_REPORT(AI_CREDITS) OVER (PARTITION BY MONTH), 2)                          AS SHARE_OF_MONTH_PCT,
    (MONTH = DATE_TRUNC('month', CURRENT_DATE()))                                                  AS IS_PARTIAL_MONTH
FROM m;

CREATE OR REPLACE VIEW VW_AI_USER_MONTHLY
  COMMENT = 'AI spend per user per month: products, models, use cases, rank'
AS
WITH u AS (
    SELECT
        DATE_TRUNC('month', USAGE_DATE)                          AS MONTH,
        USER_NAME,
        ANY_VALUE(USER_EMAIL)                                    AS USER_EMAIL,
        ANY_VALUE(USER_TYPE)                                     AS USER_TYPE,
        ANY_VALUE(DEPARTMENT)                                    AS DEPARTMENT,
        ANY_VALUE(TEAM)                                          AS TEAM,
        SUM(AI_SPEND_CREDITS)                                    AS AI_CREDITS,
        SUM(AI_SPEND_USD)                                        AS AI_USD,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0)) AS AI_SERVICE_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS AI_COMPUTE_CREDITS,
        SUM(ML_COMPUTE_CREDITS)                                  AS ML_COMPUTE_CREDITS,
        SUM(COUNTED_TOKENS)                                      AS TOKENS,
        SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', REQUESTS, 0)) AS REQUESTS,
        COUNT(DISTINCT QUERY_ID)                                 AS QUERIES,
        COUNT(DISTINCT USAGE_DATE)                               AS ACTIVE_DAYS,
        ARRAY_AGG(DISTINCT AI_PRODUCT)                           AS PRODUCTS_USED,
        ARRAY_AGG(DISTINCT MODEL_NAME)                           AS MODELS_USED,
        ARRAY_AGG(DISTINCT USE_CASE)                             AS USE_CASES,
        MIN(USAGE_TIME)                                          AS FIRST_USE,
        MAX(USAGE_TIME)                                          AS LAST_USE
    FROM VW_AI_USAGE_FACT
    GROUP BY 1, 2
)
SELECT
    u.*,
    RANK() OVER (PARTITION BY MONTH ORDER BY AI_CREDITS DESC) AS RANK_IN_MONTH,
    ROUND(100 * RATIO_TO_REPORT(AI_CREDITS) OVER (PARTITION BY MONTH), 2) AS SHARE_OF_MONTH_PCT
FROM u;

CREATE OR REPLACE VIEW VW_AI_DEPARTMENT_MONTHLY
  COMMENT = 'AI spend per department (user tag) per month - chargeback'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE)                          AS MONTH,
    DEPARTMENT,
    SUM(AI_SPEND_CREDITS)                                    AS AI_CREDITS,
    SUM(AI_SPEND_USD)                                        AS AI_USD,
    SUM(ML_COMPUTE_CREDITS)                                  AS ML_COMPUTE_CREDITS,
    SUM(COUNTED_TOKENS)                                      AS TOKENS,
    COUNT(DISTINCT USER_NAME)                                AS USERS,
    COUNT(DISTINCT USE_CASE)                                 AS USE_CASES,
    ARRAY_AGG(DISTINCT AI_PRODUCT)                           AS PRODUCTS_USED,
    ROUND(100 * RATIO_TO_REPORT(SUM(AI_SPEND_CREDITS)) OVER (PARTITION BY DATE_TRUNC('month', USAGE_DATE)), 2) AS SHARE_OF_MONTH_PCT
FROM VW_AI_USAGE_FACT
GROUP BY 1, 2;

CREATE OR REPLACE VIEW VW_AI_USE_CASE_MONTHLY
  COMMENT = 'AI spend per use case per month (mapping table, query tag, agent/service name, fallback)'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE)                          AS MONTH,
    USE_CASE,
    USE_CASE_SOURCE,
    BUSINESS_UNIT,
    ANY_VALUE(USE_CASE_OWNER)                                AS USE_CASE_OWNER,
    ARRAY_AGG(DISTINCT AI_PRODUCT)                           AS PRODUCTS,
    ARRAY_AGG(DISTINCT MODEL_NAME)                           AS MODELS,
    COUNT(DISTINCT USER_NAME)                                AS USERS,
    SUM(AI_SPEND_CREDITS)                                    AS AI_CREDITS,
    SUM(AI_SPEND_USD)                                        AS AI_USD,
    SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS AI_COMPUTE_CREDITS,
    SUM(COUNTED_TOKENS)                                      AS TOKENS,
    SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', REQUESTS, 0)) AS REQUESTS,
    COUNT(DISTINCT QUERY_ID)                                 AS QUERIES,
    ROUND(100 * RATIO_TO_REPORT(SUM(AI_SPEND_CREDITS)) OVER (PARTITION BY DATE_TRUNC('month', USAGE_DATE)), 2) AS SHARE_OF_MONTH_PCT
FROM VW_AI_USAGE_FACT
GROUP BY 1, 2, 3, 4;

CREATE OR REPLACE VIEW VW_AI_MODEL_ECONOMICS
  COMMENT = 'Per month, product and model: tokens, credits, cost per 1M tokens, cache hit ratio'
AS
WITH m AS (
    SELECT
        DATE_TRUNC('month', USAGE_DATE)                      AS MONTH,
        AI_PRODUCT,
        MODEL_NAME,
        SUM(IFF(INCLUDE_IN_TOTAL, CREDITS, 0))               AS SUM_CREDITS,
        SUM(IFF(INCLUDE_IN_TOTAL, CREDITS * USD_PER_CREDIT, 0)) AS SUM_USD,
        SUM(INPUT_TOKENS)                                    AS SUM_INPUT,
        SUM(CACHE_READ_TOKENS)                               AS SUM_CACHE_READ,
        SUM(CACHE_WRITE_TOKENS)                              AS SUM_CACHE_WRITE,
        SUM(OUTPUT_TOKENS)                                   AS SUM_OUTPUT,
        SUM(TOTAL_TOKENS)                                    AS SUM_TOKENS,
        SUM(PAGES)                                           AS SUM_PAGES,
        COUNT(DISTINCT COALESCE(QUERY_ID, REQUEST_ID))       AS CALLS,
        COUNT(DISTINCT USER_NAME)                            AS USERS
    FROM VW_AI_MODEL_TOKENS
    WHERE INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY'
    GROUP BY 1, 2, 3
)
SELECT
    MONTH, AI_PRODUCT, MODEL_NAME,
    SUM_CREDITS                                              AS CREDITS,
    SUM_USD                                                  AS USD,
    SUM_INPUT AS INPUT_TOKENS, SUM_CACHE_READ AS CACHE_READ_TOKENS, SUM_CACHE_WRITE AS CACHE_WRITE_TOKENS,
    SUM_OUTPUT AS OUTPUT_TOKENS, SUM_TOKENS AS TOTAL_TOKENS, SUM_PAGES AS PAGES,
    CALLS, USERS,
    ROUND(SUM_CREDITS / NULLIF(SUM_TOKENS, 0) * 1e6, 4)       AS CREDITS_PER_1M_TOKENS,
    ROUND(SUM_USD / NULLIF(SUM_TOKENS, 0) * 1e6, 4)           AS USD_PER_1M_TOKENS,
    ROUND(SUM_CREDITS / NULLIF(CALLS, 0), 6)                  AS CREDITS_PER_CALL,
    ROUND(SUM_CACHE_READ / NULLIF(COALESCE(SUM_INPUT, 0) + COALESCE(SUM_CACHE_READ, 0), 0), 4) AS CACHE_HIT_RATIO,
    ROUND(SUM_OUTPUT / NULLIF(SUM_INPUT, 0), 3)               AS OUTPUT_TO_INPUT_RATIO,
    ROUND(SUM_CREDITS / NULLIF(SUM_PAGES, 0) * 1000, 4)       AS CREDITS_PER_1K_PAGES
FROM m;

CREATE OR REPLACE VIEW VW_AI_AGENT_SCORECARD
  COMMENT = 'Per agent per month: LLM credits, tool SQL warehouse credits, requests, users, unit cost'
AS
WITH a AS (
    SELECT
        DATE_TRUNC('month', USAGE_DATE)                      AS MONTH,
        AI_PRODUCT,
        OBJECT_DATABASE                                      AS AGENT_DATABASE,
        OBJECT_SCHEMA                                        AS AGENT_SCHEMA,
        COALESCE(OBJECT_NAME, '(no agent object)')           AS AGENT_NAME,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0))  AS LLM_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0))  AS TOOL_SQL_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_SERVICE',
                COALESCE(TRY_TO_NUMBER(TO_VARCHAR(DETAIL['metadata']['ai_functions_credits']), 38, 9), 0), 0)) AS AI_FUNCTION_CREDITS_INFO,
        SUM(AI_SPEND_USD)                                    AS AI_USD,
        COUNT(DISTINCT IFF(COST_CLASS = 'AI_SERVICE', REQUEST_ID, NULL))                               AS REQUESTS,
        COUNT(DISTINCT IFF(COST_CLASS = 'AI_SERVICE', COALESCE(PARENT_REQUEST_ID, REQUEST_ID), NULL))  AS THREADS_APPROX,
        COUNT(DISTINCT USER_NAME)                            AS USERS,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', TOTAL_TOKENS, 0)) AS TOKENS,
        ARRAY_AGG(DISTINCT SURFACE)                          AS SURFACES,
        ARRAY_AGG(DISTINCT DEPARTMENT)                       AS DEPARTMENTS,
        MAX(USAGE_TIME)                                      AS LAST_USED
    FROM VW_AI_USAGE_FACT
    WHERE AI_PRODUCT IN ('Cortex Agents', 'Snowflake Intelligence / CoWork')
    GROUP BY 1, 2, 3, 4, 5
)
SELECT
    a.*,
    LLM_CREDITS + TOOL_SQL_CREDITS                                       AS TOTAL_CREDITS,
    ROUND((LLM_CREDITS + TOOL_SQL_CREDITS) / NULLIF(REQUESTS, 0), 6)     AS CREDITS_PER_REQUEST,
    ROUND((LLM_CREDITS + TOOL_SQL_CREDITS) / NULLIF(USERS, 0), 4)        AS CREDITS_PER_USER,
    ROUND(TOOL_SQL_CREDITS / NULLIF(LLM_CREDITS + TOOL_SQL_CREDITS, 0), 4) AS TOOL_SQL_SHARE
FROM a;

CREATE OR REPLACE VIEW VW_AI_AGENT_MODEL_MIX
  COMMENT = 'Per agent: which models and internal services (planning, tools, analyst, search) the credits went to'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE) AS MONTH,
    AI_PRODUCT,
    COALESCE(OBJECT_NAME, '(no agent object)') AS AGENT_NAME,
    CALL_TYPE,
    MODEL_NAME,
    SUM(IFF(INCLUDE_IN_TOTAL, CREDITS, 0)) AS CREDITS,
    SUM(TOTAL_TOKENS)                      AS TOKENS,
    SUM(CACHE_READ_TOKENS)                 AS CACHE_READ_TOKENS,
    COUNT(DISTINCT REQUEST_ID)             AS REQUESTS
FROM VW_AI_MODEL_TOKENS
WHERE AI_PRODUCT IN ('Cortex Agents', 'Snowflake Intelligence / CoWork')
GROUP BY 1, 2, 3, 4, 5;

CREATE OR REPLACE VIEW VW_AI_CORTEX_CODE_ADOPTION
  COMMENT = 'Cortex Code per month and surface (cli / desktop / snowsight) plus an ALL row'
AS
WITH c AS (
    SELECT DATE_TRUNC('month', USAGE_DATE) AS MONTH, SURFACE, USER_NAME, REQUESTS, TOTAL_TOKENS, AI_SPEND_CREDITS, AI_SPEND_USD
    FROM VW_AI_USAGE_FACT
    WHERE AI_PRODUCT = 'Cortex Code'
)
SELECT
    MONTH,
    IFF(GROUPING(SURFACE) = 1, 'ALL SURFACES', COALESCE(SURFACE, '(unknown)')) AS SURFACE,
    COUNT(DISTINCT USER_NAME)                                 AS ACTIVE_USERS,
    SUM(REQUESTS)                                             AS REQUESTS,
    SUM(TOTAL_TOKENS)                                         AS TOKENS,
    SUM(AI_SPEND_CREDITS)                                     AS CREDITS,
    SUM(AI_SPEND_USD)                                         AS USD,
    ROUND(SUM(AI_SPEND_CREDITS) / NULLIF(COUNT(DISTINCT USER_NAME), 0), 4) AS CREDITS_PER_USER,
    ROUND(SUM(AI_SPEND_CREDITS) / NULLIF(SUM(REQUESTS), 0), 6)             AS CREDITS_PER_REQUEST
FROM c
GROUP BY GROUPING SETS ((MONTH, SURFACE), (MONTH));

CREATE OR REPLACE VIEW VW_AI__CORTEX_CODE_USERS_CALC
  COMMENT = 'Cortex Code per user: first/last use, active days, surfaces, spend last 30 days and total'
AS
SELECT
    USER_NAME,
    ANY_VALUE(DEPARTMENT)                                    AS DEPARTMENT,
    MIN(USAGE_TIME)                                          AS FIRST_USE,
    MAX(USAGE_TIME)                                          AS LAST_USE,
    COUNT(DISTINCT USAGE_DATE)                               AS ACTIVE_DAYS,
    COUNT(DISTINCT IFF(USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()), USAGE_DATE, NULL)) AS ACTIVE_DAYS_30D,
    ARRAY_AGG(DISTINCT SURFACE)                              AS SURFACES,
    SUM(REQUESTS)                                            AS REQUESTS,
    SUM(AI_SPEND_CREDITS)                                    AS CREDITS_TOTAL,
    SUM(IFF(USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()), AI_SPEND_CREDITS, 0)) AS CREDITS_30D,
    SUM(IFF(USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()), AI_SPEND_USD, 0))     AS USD_30D
FROM VW_AI_USAGE_FACT
WHERE AI_PRODUCT = 'Cortex Code'
GROUP BY USER_NAME;

CREATE OR REPLACE VIEW VW_AI_SEARCH_SERVICES
  COMMENT = 'Cortex Search per service per month: serving, batch, embedding (excluded) credits'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE)                                       AS MONTH,
    OBJECT_DATABASE                                                       AS DATABASE_NAME,
    OBJECT_SCHEMA                                                         AS SCHEMA_NAME,
    OBJECT_NAME                                                           AS SERVICE_NAME,
    ARRAY_AGG(DISTINCT MODEL_NAME)                                        AS MODELS,
    SUM(IFF(FUNCTION_NAME = 'SERVING', CREDITS, 0))                       AS SERVING_CREDITS,
    SUM(IFF(FUNCTION_NAME = 'BATCH', CREDITS, 0))                         AS BATCH_CREDITS,
    SUM(IFF(FUNCTION_NAME = 'EMBED_TEXT_TOKENS', CREDITS, 0))             AS EMBED_CREDITS_EXCLUDED,
    SUM(IFF(FUNCTION_NAME NOT IN ('SERVING', 'BATCH', 'EMBED_TEXT_TOKENS'), CREDITS, 0)) AS OTHER_CREDITS,
    SUM(AI_SPEND_CREDITS)                                                 AS AI_CREDITS,
    SUM(AI_SPEND_USD)                                                     AS AI_USD,
    COUNT(DISTINCT USAGE_DATE)                                            AS BILLED_DAYS
FROM VW_AI_USAGE_FACT
WHERE SOURCE_VIEW = 'CORTEX_SEARCH_DAILY_USAGE_HISTORY'
GROUP BY 1, 2, 3, 4;

CREATE OR REPLACE VIEW VW_AI_ANALYST_USAGE
  COMMENT = 'Cortex Analyst per user per month'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE)                          AS MONTH,
    USER_NAME,
    ANY_VALUE(DEPARTMENT)                                    AS DEPARTMENT,
    SUM(REQUESTS)                                            AS REQUESTS,
    SUM(AI_SPEND_CREDITS)                                    AS CREDITS,
    SUM(AI_SPEND_USD)                                        AS USD,
    ROUND(SUM(AI_SPEND_CREDITS) / NULLIF(SUM(REQUESTS), 0), 6) AS CREDITS_PER_REQUEST
FROM VW_AI_USAGE_FACT
WHERE AI_PRODUCT = 'Cortex Analyst'
GROUP BY 1, 2;

CREATE OR REPLACE VIEW VW_AI_FUNCTION_USAGE
  COMMENT = 'AI SQL functions per month, function and model: calls, tokens, pages, unit cost, failures'
AS
SELECT
    DATE_TRUNC('month', USAGE_DATE)                          AS MONTH,
    AI_PRODUCT,
    FUNCTION_NAME,
    MODEL_NAME,
    COUNT(DISTINCT QUERY_ID)                                 AS QUERIES,
    COUNT(DISTINCT USER_NAME)                                AS USERS,
    COUNT(DISTINCT WAREHOUSE_NAME)                           AS WAREHOUSES,
    SUM(INPUT_TOKENS)                                        AS INPUT_TOKENS,
    SUM(OUTPUT_TOKENS)                                       AS OUTPUT_TOKENS,
    SUM(TOTAL_TOKENS)                                        AS TOTAL_TOKENS,
    SUM(PAGES)                                               AS PAGES,
    SUM(CREDITS)                                             AS CREDITS,
    SUM(COST_USD)                                            AS USD,
    COUNT_IF(DETAIL['is_completed']::BOOLEAN = FALSE)        AS INCOMPLETE_ROWS,
    ROUND(SUM(CREDITS) / NULLIF(COUNT(DISTINCT QUERY_ID), 0), 6) AS CREDITS_PER_QUERY,
    ROUND(SUM(CREDITS) / NULLIF(SUM(TOTAL_TOKENS), 0) * 1e6, 4)  AS CREDITS_PER_1M_TOKENS,
    ROUND(SUM(CREDITS) / NULLIF(SUM(PAGES), 0) * 1000, 4)        AS CREDITS_PER_1K_PAGES
FROM VW_AI_USAGE_FACT
WHERE SERVICE_TYPE = 'AI_FUNCTIONS' AND COST_CLASS = 'AI_SERVICE' AND INCLUDE_IN_TOTAL
GROUP BY 1, 2, 3, 4;

""")
emit("""CREATE OR REPLACE VIEW VW_AI__QUERY_TCO_CALC
  COMMENT = 'Per AI SQL query: AI credits + warehouse credits + query context. Filter on FIRST_SEEN.'
AS
""" + tco_select() + """;
""")
emit("""
CREATE OR REPLACE VIEW VW_AI_TOP_SPEND_ITEMS_30D
  COMMENT = 'Top 500 most expensive AI items in the last 30 days (query, agent thread, or object-day)'
AS
WITH items AS (
    SELECT
        CASE WHEN QUERY_ID IS NOT NULL THEN 'QUERY'
             WHEN REQUEST_ID IS NOT NULL THEN 'REQUEST_THREAD'
             WHEN OBJECT_NAME IS NOT NULL THEN 'OBJECT_DAY'
             ELSE 'PRODUCT_DAY' END                                   AS ITEM_TYPE,
        COALESCE(QUERY_ID, COALESCE(PARENT_REQUEST_ID, REQUEST_ID),
                 OBJECT_TYPE || ':' || OBJECT_NAME || '@' || TO_VARCHAR(USAGE_DATE),
                 SOURCE_VIEW || '@' || TO_VARCHAR(USAGE_DATE))         AS ITEM_ID,
        AI_PRODUCT, USER_NAME, DEPARTMENT, USE_CASE, OBJECT_NAME, MODEL_NAME, FUNCTION_NAME,
        USAGE_TIME, AI_SPEND_CREDITS, AI_SPEND_USD, TOTAL_TOKENS
    FROM VW_AI_USAGE_FACT
    WHERE USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()) AND IS_AI_SPEND
)
SELECT
    ITEM_TYPE, ITEM_ID,
    ANY_VALUE(AI_PRODUCT) AS AI_PRODUCT, ANY_VALUE(USER_NAME) AS USER_NAME, ANY_VALUE(DEPARTMENT) AS DEPARTMENT,
    ANY_VALUE(USE_CASE) AS USE_CASE, ANY_VALUE(OBJECT_NAME) AS OBJECT_NAME,
    ARRAY_AGG(DISTINCT MODEL_NAME) AS MODELS, ARRAY_AGG(DISTINCT FUNCTION_NAME) AS FUNCTIONS,
    MIN(USAGE_TIME) AS STARTED, MAX(USAGE_TIME) AS ENDED,
    SUM(AI_SPEND_CREDITS) AS CREDITS, SUM(AI_SPEND_USD) AS USD, SUM(TOTAL_TOKENS) AS TOKENS
FROM items
GROUP BY ITEM_TYPE, ITEM_ID
QUALIFY ROW_NUMBER() OVER (ORDER BY SUM(AI_SPEND_CREDITS) DESC) <= 500;

CREATE OR REPLACE VIEW VW_AI__DAILY_ANOMALIES_CALC
  COMMENT = 'Daily AI credits per product vs the previous 28 days (zero-filled): z-score, spike and new-spend flags'
AS
WITH cfg AS (
    SELECT COALESCE(TRY_TO_NUMBER(MAX(IFF(CONFIG_KEY = 'SPIKE_MIN_CREDITS', CONFIG_VALUE, NULL)), 38, 4), 1) AS MIN_CREDITS
    FROM AI_COST_CONFIG
),
d AS (
    SELECT USAGE_DATE, AI_PRODUCT, SUM(AI_SPEND_CREDITS) AS CREDITS, SUM(AI_SPEND_USD) AS USD
    FROM VW_AI_USAGE_FACT
    WHERE IS_AI_SPEND
    GROUP BY 1, 2
),
spine AS (
    SELECT DATEADD(day, -(ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1), CURRENT_DATE()) AS USAGE_DATE
    FROM TABLE(GENERATOR(ROWCOUNT => 400))
),
products AS (
    SELECT AI_PRODUCT, MIN(USAGE_DATE) AS FIRST_DATE FROM d GROUP BY AI_PRODUCT
),
grid AS (
    SELECT s.USAGE_DATE, p.AI_PRODUCT, COALESCE(d.CREDITS, 0) AS CREDITS, COALESCE(d.USD, 0) AS USD
    FROM spine s
    JOIN products p ON s.USAGE_DATE >= p.FIRST_DATE
    LEFT JOIN d ON d.USAGE_DATE = s.USAGE_DATE AND d.AI_PRODUCT = p.AI_PRODUCT
),
stats AS (
    SELECT
        grid.*,
        AVG(CREDITS)    OVER (PARTITION BY AI_PRODUCT ORDER BY USAGE_DATE ROWS BETWEEN 28 PRECEDING AND 1 PRECEDING) AS BASELINE_AVG,
        STDDEV(CREDITS) OVER (PARTITION BY AI_PRODUCT ORDER BY USAGE_DATE ROWS BETWEEN 28 PRECEDING AND 1 PRECEDING) AS BASELINE_STDDEV,
        COUNT(*)        OVER (PARTITION BY AI_PRODUCT ORDER BY USAGE_DATE ROWS BETWEEN 28 PRECEDING AND 1 PRECEDING) AS BASELINE_DAYS
    FROM grid
)
SELECT
    stats.USAGE_DATE, stats.AI_PRODUCT, stats.CREDITS, stats.USD,
    ROUND(BASELINE_AVG, 4)                                       AS BASELINE_AVG,
    ROUND(BASELINE_STDDEV, 4)                                    AS BASELINE_STDDEV,
    ROUND(stats.CREDITS - BASELINE_AVG, 4)                       AS EXCESS_CREDITS,
    ROUND((stats.CREDITS - BASELINE_AVG) / NULLIF(BASELINE_STDDEV, 0), 2) AS Z_SCORE,
    (BASELINE_DAYS >= 7 AND stats.CREDITS >= cfg.MIN_CREDITS
        AND stats.CREDITS > BASELINE_AVG + 3 * COALESCE(BASELINE_STDDEV, 0)
        AND stats.CREDITS > 2 * BASELINE_AVG)                    AS IS_SPIKE,
    (COALESCE(BASELINE_AVG, 0) = 0 AND stats.CREDITS >= cfg.MIN_CREDITS) AS IS_NEW_SPEND,
    (BASELINE_DAYS >= 7 AND BASELINE_AVG >= cfg.MIN_CREDITS AND stats.CREDITS = 0) AS IS_DROP_TO_ZERO
FROM stats
CROSS JOIN cfg
WHERE stats.USAGE_DATE < CURRENT_DATE();

CREATE OR REPLACE VIEW VW_AI__NEW_AND_RISING_USERS_CALC
  COMMENT = 'Users whose AI spend started in the last 14 days or grew vs their prior 4-week average'
AS
WITH u AS (
    SELECT
        USER_NAME,
        ANY_VALUE(DEPARTMENT)                                                         AS DEPARTMENT,
        MIN(USAGE_DATE)                                                               AS FIRST_DATE,
        SUM(IFF(USAGE_DATE >= DATEADD(day, -7, CURRENT_DATE()), AI_SPEND_CREDITS, 0)) AS CREDITS_LAST_7D,
        SUM(IFF(USAGE_DATE >= DATEADD(day, -35, CURRENT_DATE())
                AND USAGE_DATE < DATEADD(day, -7, CURRENT_DATE()), AI_SPEND_CREDITS, 0)) / 4 AS PRIOR_WEEKLY_AVG,
        ARRAY_AGG(DISTINCT IFF(USAGE_DATE >= DATEADD(day, -7, CURRENT_DATE()), AI_PRODUCT, NULL)) AS PRODUCTS_LAST_7D
    FROM VW_AI_USAGE_FACT
    WHERE IS_AI_SPEND AND NOT (SOURCE_USER_ID IS NULL AND SOURCE_USER_NAME IS NULL)
    GROUP BY USER_NAME
)
SELECT
    u.*,
    (FIRST_DATE >= DATEADD(day, -14, CURRENT_DATE()))           AS IS_NEW_USER,
    ROUND(CREDITS_LAST_7D / NULLIF(PRIOR_WEEKLY_AVG, 0), 2)     AS GROWTH_X
FROM u
WHERE CREDITS_LAST_7D > 0;

CREATE OR REPLACE VIEW VW_AI__MTD_FORECAST_CALC
  COMMENT = 'Month-to-date AI spend per product and in total, run-rate projection, last month comparison'
AS
WITH p AS (
    SELECT
        DATE_TRUNC('month', CURRENT_DATE())                          AS M0,
        DATEADD(day, -1, CURRENT_DATE())                             AS LAST_FULL,
        DATEADD(month, -1, DATE_TRUNC('month', CURRENT_DATE()))      AS M_PREV,
        LAST_DAY(CURRENT_DATE())                                     AS M_END
),
d AS (
    SELECT USAGE_DATE, AI_PRODUCT, SUM(AI_SPEND_CREDITS) AS CREDITS, SUM(AI_SPEND_USD) AS USD
    FROM VW_AI_USAGE_FACT
    WHERE IS_AI_SPEND
      AND USAGE_DATE >= DATEADD(month, -1, DATE_TRUNC('month', CURRENT_DATE()))
    GROUP BY 1, 2
),
agg AS (
    SELECT
        IFF(GROUPING(d.AI_PRODUCT) = 1, 'ALL AI', d.AI_PRODUCT)                               AS AI_PRODUCT,
        SUM(IFF(d.USAGE_DATE >= p.M0 AND d.USAGE_DATE <= p.LAST_FULL, d.CREDITS, 0))           AS MTD_CREDITS,
        SUM(IFF(d.USAGE_DATE >= p.M0 AND d.USAGE_DATE <= p.LAST_FULL, d.USD, 0))               AS MTD_USD,
        SUM(IFF(d.USAGE_DATE BETWEEN DATEADD(day, -6, p.LAST_FULL) AND p.LAST_FULL, d.CREDITS, 0)) / 7 AS AVG_DAILY_CREDITS_7D,
        SUM(IFF(d.USAGE_DATE BETWEEN DATEADD(day, -6, p.LAST_FULL) AND p.LAST_FULL, d.USD, 0)) / 7     AS AVG_DAILY_USD_7D,
        MAX(DATEDIFF(day, p.LAST_FULL, p.M_END))                                               AS DAYS_REMAINING,
        SUM(IFF(d.USAGE_DATE >= p.M_PREV AND d.USAGE_DATE < p.M0, d.CREDITS, 0))               AS LAST_MONTH_CREDITS,
        SUM(IFF(d.USAGE_DATE >= p.M_PREV AND d.USAGE_DATE <= DATEADD(month, -1, p.LAST_FULL), d.CREDITS, 0)) AS LAST_MONTH_SAME_PERIOD_CREDITS
    FROM d
    CROSS JOIN p
    GROUP BY GROUPING SETS ((d.AI_PRODUCT), ())
)
SELECT
    agg.*,
    MTD_CREDITS + AVG_DAILY_CREDITS_7D * DAYS_REMAINING                                       AS PROJECTED_MONTH_CREDITS,
    MTD_USD + AVG_DAILY_USD_7D * DAYS_REMAINING                                               AS PROJECTED_MONTH_USD,
    ROUND(100 * (MTD_CREDITS / NULLIF(LAST_MONTH_SAME_PERIOD_CREDITS, 0) - 1), 1)             AS MTD_VS_LAST_MONTH_PCT
FROM agg;

CREATE OR REPLACE VIEW VW_AI_PROVISIONED_THROUGHPUT
  COMMENT = 'Provisioned throughput per day and model: PTUs and credits'
AS
SELECT
    USAGE_DATE,
    OBJECT_ID                                             AS PROVISIONED_THROUGHPUT_ID,
    MODEL_NAME,
    MAX(DETAIL['ptu_count']::NUMBER)                      AS PTU_COUNT,
    ANY_VALUE(DETAIL['cloud']::STRING)                    AS CLOUD,
    MIN(DETAIL['term_start_date']::DATE)                  AS TERM_START_DATE,
    MAX(DETAIL['term_end_date']::DATE)                    AS TERM_END_DATE,
    SUM(AI_SPEND_CREDITS)                                 AS CREDITS,
    SUM(AI_SPEND_USD)                                     AS USD
FROM VW_AI_USAGE_FACT
WHERE AI_PRODUCT = 'Provisioned Throughput'
GROUP BY 1, 2, 3;

CREATE OR REPLACE VIEW VW_AI_GUARDRAILS_DAILY
  COMMENT = 'AI Guardrails per day and source: checks, flagged signals, credits'
AS
SELECT
    USAGE_DATE,
    SURFACE                                                            AS AGENTIC_SOURCE,
    COUNT(*)                                                           AS CHECKS,
    COUNT_IF(DETAIL['guardrails_signal']::BOOLEAN)                     AS FLAGGED,
    ROUND(COUNT_IF(DETAIL['guardrails_signal']::BOOLEAN) / NULLIF(COUNT(*), 0), 4) AS FLAG_RATE,
    COUNT(DISTINCT USER_NAME)                                          AS USERS,
    SUM(TOTAL_TOKENS)                                                  AS TOKENS,
    SUM(AI_SPEND_CREDITS)                                              AS CREDITS
FROM VW_AI_USAGE_FACT
WHERE AI_PRODUCT = 'AI Guardrails'
GROUP BY 1, 2;

CREATE OR REPLACE VIEW VW_AI_USER_OFFICIAL_MONTHLY
  COMMENT = 'Snowflake official per-user AI credits (USER_AI_USAGE_HISTORY) per month, service and entity'
AS
SELECT
    DATE_TRUNC('month', u.USAGE_DATE)                     AS MONTH,
    IFF(u.USER_ID = '0', '(unattributed)', COALESCE(d.USER_NAME, u.USER_NAME)) AS USER_NAME,
    d.DEPARTMENT,
    u.SERVICE_TYPE,
    u.ENTITY_TYPE,
    u.ENTITY_NAME,
    SUM(u.CREDITS)                                        AS CREDITS
FROM VW_AI_SRC_USER_AI_USAGE u
LEFT JOIN VW_AI_USER_DIM d ON d.USER_ID = u.USER_ID
GROUP BY 1, 2, 3, 4, 5, 6;
""")

# ---------------------------------------------------------------------------
section("LAYER 4b - APP-FACING VIEWS (read by the Cost Intelligence Streamlit app)", """
Small daily cubes so the dashboard can filter any period without scanning the fact.""")
emit("""CREATE OR REPLACE VIEW VW_AI__APP_DAILY_CALC
  COMMENT = 'Dashboard cube: AI spend per day x product x class x user x use case x object x model'
AS
SELECT
    USAGE_DATE,
    AI_PRODUCT,
    COST_CLASS,
    SERVICE_TYPE,
    SURFACE,
    USER_NAME,
    USER_TYPE,
    DEPARTMENT,
    USE_CASE,
    USE_CASE_SOURCE,
    BUSINESS_UNIT,
    OBJECT_TYPE,
    OBJECT_NAME,
    MODEL_NAME,
    NOT (SOURCE_USER_ID IS NULL AND SOURCE_USER_NAME IS NULL)          AS IS_USER_ATTRIBUTED,
    SUM(AI_SPEND_CREDITS)                                              AS AI_CREDITS,
    SUM(AI_SPEND_USD)                                                  AS AI_USD,
    SUM(ML_COMPUTE_CREDITS)                                            AS ML_COMPUTE_CREDITS,
    SUM(COUNTED_TOKENS)                                                AS TOKENS,
    SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', REQUESTS, 0)) AS REQUESTS,
    SUM(IFF(INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY', PAGES, 0))    AS PAGES,
    COUNT(DISTINCT QUERY_ID)                                           AS QUERIES
FROM VW_AI_USAGE_FACT
WHERE IS_AI_SPEND OR COST_CLASS IN ('ML_COMPUTE', 'USAGE_ONLY')
GROUP BY ALL;

CREATE OR REPLACE VIEW VW_AI__APP_MODEL_DAILY_CALC
  COMMENT = 'Dashboard cube: tokens and credits per day x product x model'
AS
SELECT
    USAGE_DATE,
    AI_PRODUCT,
    MODEL_NAME,
    SUM(IFF(INCLUDE_IN_TOTAL, CREDITS, 0))             AS CREDITS,
    SUM(INPUT_TOKENS)                                  AS INPUT_TOKENS,
    SUM(CACHE_READ_TOKENS)                             AS CACHE_READ_TOKENS,
    SUM(CACHE_WRITE_TOKENS)                            AS CACHE_WRITE_TOKENS,
    SUM(OUTPUT_TOKENS)                                 AS OUTPUT_TOKENS,
    SUM(TOTAL_TOKENS)                                  AS TOTAL_TOKENS,
    SUM(PAGES)                                         AS PAGES,
    COUNT(DISTINCT COALESCE(QUERY_ID, REQUEST_ID))     AS CALLS
FROM VW_AI_MODEL_TOKENS
WHERE INCLUDE_IN_TOTAL OR COST_CLASS = 'USAGE_ONLY'
GROUP BY ALL;
""")

# ---------------------------------------------------------------------------
section("LAYER 5 - RECONCILIATION AND SOURCE HEALTH", """
VW_AI_METERED_DAILY            what Snowflake metered for AI service types (the bill)
VW_AI_RECONCILIATION_DAILY     metered vs this model vs USER_AI_USAGE_HISTORY, with the gap
VW_AI_RECON_BY_SERVICE_MONTHLY this model vs USER_AI_USAGE_HISTORY by service
VW_AI_SOURCE_STATUS            which sources are LIVE / PLACEHOLDER, row counts, freshness""")
emit("""CREATE OR REPLACE VIEW VW_AI_METERED_DAILY
  COMMENT = 'METERING_DAILY_HISTORY rows for AI service types (UTC days)'
AS
SELECT USAGE_DATE, SERVICE_TYPE, SUM(CREDITS_USED) AS CREDITS_USED, SUM(CREDITS_BILLED) AS CREDITS_BILLED
FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY
WHERE SERVICE_TYPE ILIKE ANY ('AI_%', '%CORTEX%', 'SNOWFLAKE_INTELLIGENCE%', 'SNOWFLAKE_COWORK%',
                              'SNOWFLAKE_COCO%', '%COPILOT%', 'DOCUMENT_AI%')
GROUP BY 1, 2;

CREATE OR REPLACE VIEW VW_AI__RECONCILIATION_DAILY_CALC
  COMMENT = 'Metered AI credits vs attributed AI_SERVICE credits vs USER_AI_USAGE_HISTORY, per UTC day'
AS
WITH m AS (
    SELECT USAGE_DATE, SUM(CREDITS_USED) AS METERED_CREDITS_USED, SUM(CREDITS_BILLED) AS METERED_CREDITS_BILLED,
           ARRAY_AGG(DISTINCT SERVICE_TYPE) AS METERED_SERVICE_TYPES
    FROM VW_AI_METERED_DAILY
    GROUP BY 1
),
f AS (
    SELECT USAGE_DATE,
           SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0)) AS ATTRIBUTED_AI_SERVICE_CREDITS,
           SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS ATTRIBUTED_AI_COMPUTE_CREDITS,
           SUM(IFF(COST_CLASS = 'USAGE_ONLY', TOTAL_TOKENS, 0))     AS UNPRICED_TOKENS
    FROM VW_AI_USAGE_FACT
    GROUP BY 1
),
u AS (
    SELECT USAGE_DATE, SUM(CREDITS) AS USER_AI_USAGE_CREDITS, SUM(IFF(USER_ID = '0', CREDITS, 0)) AS USER_AI_UNATTRIBUTED
    FROM VW_AI_SRC_USER_AI_USAGE
    GROUP BY 1
),
days AS (
    SELECT USAGE_DATE FROM m UNION SELECT USAGE_DATE FROM f UNION SELECT USAGE_DATE FROM u
)
SELECT
    days.USAGE_DATE,
    m.METERED_CREDITS_USED,
    m.METERED_CREDITS_BILLED,
    f.ATTRIBUTED_AI_SERVICE_CREDITS,
    f.ATTRIBUTED_AI_COMPUTE_CREDITS,
    u.USER_AI_USAGE_CREDITS,
    u.USER_AI_UNATTRIBUTED,
    f.UNPRICED_TOKENS,
    COALESCE(m.METERED_CREDITS_USED, 0) - COALESCE(f.ATTRIBUTED_AI_SERVICE_CREDITS, 0)      AS GAP_CREDITS,
    ROUND(100 * f.ATTRIBUTED_AI_SERVICE_CREDITS / NULLIF(m.METERED_CREDITS_USED, 0), 1)     AS COVERAGE_PCT,
    m.METERED_SERVICE_TYPES,
    (days.USAGE_DATE >= DATEADD(day, -2, CURRENT_DATE()))                                   AS MAY_BE_INCOMPLETE
FROM days
LEFT JOIN m ON m.USAGE_DATE = days.USAGE_DATE
LEFT JOIN f ON f.USAGE_DATE = days.USAGE_DATE
LEFT JOIN u ON u.USAGE_DATE = days.USAGE_DATE;

CREATE OR REPLACE VIEW VW_AI_RECON_BY_SERVICE_MONTHLY
  COMMENT = 'This model vs USER_AI_USAGE_HISTORY per month and service group (from 2026-03-01)'
AS
WITH f AS (
    SELECT DATE_TRUNC('month', USAGE_DATE) AS MONTH,
           CASE WHEN SERVICE_TYPE LIKE 'SNOWFLAKE_COCO%' OR SERVICE_TYPE LIKE 'CORTEX_CODE%' THEN 'CORTEX_CODE'
                WHEN SERVICE_TYPE IN ('SNOWFLAKE_COWORK', 'SNOWFLAKE_INTELLIGENCE') THEN 'SNOWFLAKE_COWORK'
                ELSE SERVICE_TYPE END AS SERVICE_GROUP,
           SUM(AI_SPEND_CREDITS) AS MODEL_CREDITS
    FROM VW_AI_USAGE_FACT
    WHERE COST_CLASS = 'AI_SERVICE'
    GROUP BY 1, 2
),
u AS (
    SELECT DATE_TRUNC('month', USAGE_DATE) AS MONTH,
           CASE WHEN SERVICE_TYPE LIKE 'SNOWFLAKE_COCO%' OR SERVICE_TYPE LIKE 'CORTEX_CODE%' THEN 'CORTEX_CODE'
                WHEN SERVICE_TYPE IN ('SNOWFLAKE_COWORK', 'SNOWFLAKE_INTELLIGENCE') THEN 'SNOWFLAKE_COWORK'
                ELSE SERVICE_TYPE END AS SERVICE_GROUP,
           SUM(CREDITS) AS USER_AI_USAGE_CREDITS
    FROM VW_AI_SRC_USER_AI_USAGE
    GROUP BY 1, 2
),
k AS (
    SELECT MONTH, SERVICE_GROUP FROM f UNION SELECT MONTH, SERVICE_GROUP FROM u
)
SELECT
    k.MONTH, k.SERVICE_GROUP,
    f.MODEL_CREDITS,
    u.USER_AI_USAGE_CREDITS,
    COALESCE(f.MODEL_CREDITS, 0) - COALESCE(u.USER_AI_USAGE_CREDITS, 0)                 AS DIFF_CREDITS,
    ROUND(100 * (f.MODEL_CREDITS / NULLIF(u.USER_AI_USAGE_CREDITS, 0) - 1), 1)          AS DIFF_PCT
FROM k
LEFT JOIN f ON f.MONTH = k.MONTH AND f.SERVICE_GROUP = k.SERVICE_GROUP
LEFT JOIN u ON u.MONTH = k.MONTH AND u.SERVICE_GROUP = k.SERVICE_GROUP;

CREATE OR REPLACE VIEW VW_AI__SOURCE_STATUS_CALC
  COMMENT = 'Per source view: LIVE / PLACEHOLDER at last deploy, rows, date range, credits, freshness'
AS
WITH log AS (
    SELECT *
    FROM AI_SOURCE_DEPLOY_LOG
    QUALIFY ROW_NUMBER() OVER (PARTITION BY TARGET_VIEW ORDER BY DEPLOYED_AT DESC) = 1
),
s AS (
    SELECT SOURCE_VIEW, COUNT(*) AS ROW_COUNT, MIN(USAGE_TIME) AS FIRST_ROW, MAX(USAGE_TIME) AS LAST_ROW,
           SUM(CREDITS) AS CREDITS, SUM(IFF(INCLUDE_IN_TOTAL, CREDITS, 0)) AS COUNTED_CREDITS
    FROM VW_AI_USAGE_FACT
    GROUP BY SOURCE_VIEW
)
SELECT
    log.TARGET_VIEW, log.STATUS, log.SOURCE_USED, log.MESSAGE, log.DEPLOYED_AT,
    s.ROW_COUNT, s.FIRST_ROW, s.LAST_ROW, s.CREDITS, s.COUNTED_CREDITS,
    ROUND(DATEDIFF(minute, s.LAST_ROW, CURRENT_TIMESTAMP()) / 60, 1) AS HOURS_SINCE_LAST_ROW
FROM log
LEFT JOIN s ON ARRAY_CONTAINS(s.SOURCE_VIEW::VARIANT, SPLIT(log.SOURCE_USED, ' + '));

CREATE OR REPLACE VIEW VW_AI_EXECUTIVE_MONTHLY
  COMMENT = 'One row per month: total AI spend, split, users, top product / use case / user / department'
AS
WITH f AS (
    SELECT DATE_TRUNC('month', USAGE_DATE) AS MONTH, * FROM VW_AI_USAGE_FACT
),
tot AS (
    SELECT
        MONTH,
        SUM(AI_SPEND_CREDITS)                                    AS AI_CREDITS,
        SUM(AI_SPEND_USD)                                        AS AI_USD,
        SUM(IFF(COST_CLASS = 'AI_SERVICE', AI_SPEND_CREDITS, 0)) AS AI_SERVICE_CREDITS,
        SUM(IFF(COST_CLASS = 'AI_COMPUTE', AI_SPEND_CREDITS, 0)) AS AI_COMPUTE_CREDITS,
        SUM(ML_COMPUTE_CREDITS)                                  AS ML_COMPUTE_CREDITS,
        SUM(COUNTED_TOKENS)                                      AS TOKENS,
        COUNT(DISTINCT IFF(IS_AI_SPEND AND NOT (SOURCE_USER_ID IS NULL AND SOURCE_USER_NAME IS NULL), USER_NAME, NULL)) AS ACTIVE_USERS,
        COUNT(DISTINCT IFF(OBJECT_TYPE = 'AGENT', OBJECT_NAME, NULL)) AS ACTIVE_AGENTS,
        COUNT(DISTINCT USE_CASE)                                 AS USE_CASES
    FROM f
    GROUP BY MONTH
),
by_product  AS (SELECT MONTH, AI_PRODUCT, SUM(AI_SPEND_CREDITS) AS C FROM f GROUP BY 1, 2),
by_use_case AS (SELECT MONTH, USE_CASE,   SUM(AI_SPEND_CREDITS) AS C FROM f GROUP BY 1, 2),
by_user     AS (SELECT MONTH, USER_NAME,  SUM(AI_SPEND_CREDITS) AS C FROM f GROUP BY 1, 2),
by_dept     AS (SELECT MONTH, DEPARTMENT, SUM(AI_SPEND_CREDITS) AS C FROM f GROUP BY 1, 2),
tops AS (
    SELECT p.MONTH, p.TOP_PRODUCT, uc.TOP_USE_CASE, us.TOP_USER, d.TOP_DEPARTMENT
    FROM (SELECT MONTH, MAX_BY(AI_PRODUCT, C) AS TOP_PRODUCT  FROM by_product  GROUP BY MONTH) p
    LEFT JOIN (SELECT MONTH, MAX_BY(USE_CASE, C)   AS TOP_USE_CASE   FROM by_use_case GROUP BY MONTH) uc ON uc.MONTH = p.MONTH
    LEFT JOIN (SELECT MONTH, MAX_BY(USER_NAME, C)  AS TOP_USER       FROM by_user     GROUP BY MONTH) us ON us.MONTH = p.MONTH
    LEFT JOIN (SELECT MONTH, MAX_BY(DEPARTMENT, C) AS TOP_DEPARTMENT FROM by_dept     GROUP BY MONTH) d  ON d.MONTH  = p.MONTH
)
SELECT
    tot.*,
    ROUND(tot.AI_CREDITS / NULLIF(tot.ACTIVE_USERS, 0), 4)                             AS CREDITS_PER_ACTIVE_USER,
    tops.TOP_PRODUCT, tops.TOP_USE_CASE, tops.TOP_USER, tops.TOP_DEPARTMENT,
    LAG(tot.AI_CREDITS) OVER (ORDER BY tot.MONTH)                                       AS PREV_MONTH_CREDITS,
    ROUND(100 * (tot.AI_CREDITS / NULLIF(LAG(tot.AI_CREDITS) OVER (ORDER BY tot.MONTH), 0) - 1), 1) AS MOM_CHANGE_PCT
FROM tot
LEFT JOIN tops ON tops.MONTH = tot.MONTH;
""")

# ---------------------------------------------------------------------------
SNAP_TABLES = [  # (public view, calc view, refresh mode)
    ("APP_DAILY", "window"), ("APP_MODEL_DAILY", "window"), ("QUERY_TCO", "tco"),
    ("DAILY_ANOMALIES", "full"), ("NEW_AND_RISING_USERS", "full"), ("MTD_FORECAST", "full"),
    ("CORTEX_CODE_USERS", "full"), ("RECONCILIATION_DAILY", "full"), ("SOURCE_STATUS", "full"),
]
section("LAYER 6 - FAST PATH: MATERIALIZED TABLES + REFRESH TASK (what dashboards read)", """
Views over ACCOUNT_USAGE are recomputed on every read, so a dashboard reading them directly waits
minutes per chart. Instead REFRESH_AI_SPEND() computes everything once and stores it in tables:
  AI_USAGE_FACT_HISTORY   the fact (last DAYS_BACK days re-loaded each run, older rows kept forever)
  AI_SNAP_*               small, pre-aggregated tables behind every view the app reads
The task runs it every 3 hours for the last 3 days. The first load (below) covers the full year.
Every VW_AI_* view keeps its name and columns, so nothing that reads them has to change.""")
emit("""CREATE TABLE IF NOT EXISTS AI_REFRESH_LOG (
    STARTED_AT  TIMESTAMP_LTZ,
    FINISHED_AT TIMESTAMP_LTZ,
    STATUS      VARCHAR,
    DAYS_BACK   NUMBER,
    FACT_ROWS   NUMBER,
    MESSAGE     VARCHAR
);
""")
for x, mode in SNAP_TABLES:
    emit(f"CREATE OR REPLACE TABLE AI_SNAP_{x} AS SELECT * FROM VW_AI__{x}_CALC WHERE 1 = 0;")
emit()
_purpose = {
    "APP_DAILY": "Dashboard cube: AI spend per day x product x class x user x use case x object x model",
    "APP_MODEL_DAILY": "Dashboard cube: tokens and credits per day x product x model",
    "QUERY_TCO": "Per AI SQL query: AI credits + warehouse credits + query context",
    "DAILY_ANOMALIES": "Daily AI credits per product vs the previous 28 days: z-score, spike and new-spend flags",
    "NEW_AND_RISING_USERS": "Users whose AI spend started in the last 14 days or grew vs their prior 4-week average",
    "MTD_FORECAST": "Month-to-date AI spend per product and in total, run-rate projection, last month comparison",
    "CORTEX_CODE_USERS": "Cortex Code per user: first/last use, active days, surfaces, spend last 30 days and total",
    "RECONCILIATION_DAILY": "Metered AI credits vs attributed AI_SERVICE credits vs USER_AI_USAGE_HISTORY, per UTC day",
    "SOURCE_STATUS": "Per source view: LIVE / PLACEHOLDER at last deploy, rows, date range, credits, freshness",
}
for x, mode in SNAP_TABLES:
    emit(f"""CREATE OR REPLACE VIEW VW_AI_{x}
  COMMENT = '{_purpose[x]} (materialized)'
AS
SELECT * FROM AI_SNAP_{x};
""")
emit(open("/tmp/top_q.sql").read().strip() + "\n")
emit("""CREATE OR REPLACE VIEW VW_AI_REFRESH_LOG
  COMMENT = 'Last 50 runs of REFRESH_AI_SPEND: when, how long, rows, errors'
AS
SELECT STARTED_AT, FINISHED_AT, ROUND(DATEDIFF(second, STARTED_AT, FINISHED_AT) / 60, 1) AS MINUTES,
       STATUS, DAYS_BACK, FACT_ROWS, MESSAGE
FROM AI_REFRESH_LOG
QUALIFY ROW_NUMBER() OVER (ORDER BY STARTED_AT DESC) <= 50;
""")
snap_full = "\n".join(f"  INSERT OVERWRITE INTO AI_SNAP_{x} SELECT * FROM VW_AI__{x}_CALC;"
                      for x, mode in SNAP_TABLES if mode == "full")
fact_ins = fact_select("AI__ENRICHED_STAGE", ",\n    CURRENT_TIMESTAMP() AS LOADED_AT").replace("\n", "\n  ")
tco_ins = tco_select("USAGE_DATE >= :tco_date", "START_TIME >= :qh_from").replace("\n", "\n  ")
emit(f"""CREATE OR REPLACE PROCEDURE REFRESH_AI_SPEND(DAYS_BACK NUMBER DEFAULT 3, TCO_DAYS NUMBER DEFAULT 35)
RETURNS STRING
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  today_utc   DATE DEFAULT CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP())::DATE;
  cutoff_date DATE;
  tco_date    DATE;
  scan_from   TIMESTAMP_LTZ;
  qh_from     TIMESTAMP_LTZ;
  started     TIMESTAMP_LTZ DEFAULT CURRENT_TIMESTAMP();
  n_fact      NUMBER DEFAULT 0;
  step        STRING DEFAULT 'start';
BEGIN
  cutoff_date := DATEADD(day, -1 * DAYS_BACK, today_utc);
  tco_date    := DATEADD(day, -1 * LEAST(DAYS_BACK, TCO_DAYS), today_utc);
  scan_from   := DATEADD(day, -1, cutoff_date::TIMESTAMP_LTZ);
  qh_from     := DATEADD(day, -2, tco_date::TIMESTAMP_LTZ);

  -- 1. Read ACCOUNT_USAGE once for the window (the only slow step)
  step := 'stage';
  CREATE OR REPLACE TRANSIENT TABLE AI__ENRICHED_STAGE AS SELECT * FROM VW_AI__USAGE_ENRICHED WHERE 1 = 0;
  INSERT INTO AI__ENRICHED_STAGE
    SELECT * FROM VW_AI__USAGE_ENRICHED WHERE USAGE_TIME >= :scan_from AND USAGE_DATE >= :cutoff_date;

  -- 2. Replace the window in the fact and in the daily cubes
  step := 'fact';
  BEGIN TRANSACTION;
  DELETE FROM AI_USAGE_FACT_HISTORY WHERE USAGE_DATE >= :cutoff_date;
  INSERT INTO AI_USAGE_FACT_HISTORY
  {fact_ins};
  n_fact := SQLROWCOUNT;
  DELETE FROM AI_SNAP_APP_DAILY WHERE USAGE_DATE >= :cutoff_date;
  INSERT INTO AI_SNAP_APP_DAILY SELECT * FROM VW_AI__APP_DAILY_CALC WHERE USAGE_DATE >= :cutoff_date;
  DELETE FROM AI_SNAP_APP_MODEL_DAILY WHERE USAGE_DATE >= :cutoff_date;
  INSERT INTO AI_SNAP_APP_MODEL_DAILY SELECT * FROM VW_AI__APP_MODEL_DAILY_CALC WHERE USAGE_DATE >= :cutoff_date;
  COMMIT;

  -- 3. Per-query cost: QUERY_HISTORY is read only for the TCO window
  step := 'query cost';
  CREATE OR REPLACE TRANSIENT TABLE AI__TCO_STAGE AS SELECT * FROM VW_AI__QUERY_TCO_CALC WHERE 1 = 0;
  INSERT INTO AI__TCO_STAGE
  {tco_ins};
  BEGIN TRANSACTION;
  DELETE FROM AI_SNAP_QUERY_TCO
   WHERE QUERY_ID IN (SELECT QUERY_ID FROM AI__TCO_STAGE)
      OR TO_DATE(CONVERT_TIMEZONE('UTC', FIRST_SEEN)) >= :tco_date;
  INSERT INTO AI_SNAP_QUERY_TCO SELECT * FROM AI__TCO_STAGE;
  COMMIT;

  -- 4. Small snapshots, rebuilt from the fact table in seconds
  step := 'snapshots';
{snap_full}

  DROP TABLE IF EXISTS AI__ENRICHED_STAGE;
  DROP TABLE IF EXISTS AI__TCO_STAGE;
  INSERT INTO AI_REFRESH_LOG (STARTED_AT, FINISHED_AT, STATUS, DAYS_BACK, FACT_ROWS, MESSAGE)
    VALUES (:started, CURRENT_TIMESTAMP(), 'OK', :DAYS_BACK, :n_fact, NULL);
  RETURN 'OK: ' || n_fact || ' fact rows reloaded from ' || cutoff_date;
EXCEPTION WHEN OTHER THEN
  LET msg STRING := step || ': ' || SQLERRM;
  ROLLBACK;
  INSERT INTO AI_REFRESH_LOG (STARTED_AT, FINISHED_AT, STATUS, DAYS_BACK, FACT_ROWS, MESSAGE)
    VALUES (:started, CURRENT_TIMESTAMP(), 'FAILED', :DAYS_BACK, NULL, :msg);
  RAISE;
END;
$$;

-- Replace the older history-only task from v2.1 if it was deployed
DROP TASK IF EXISTS REFRESH_AI_USAGE_HISTORY;
DROP PROCEDURE IF EXISTS REFRESH_AI_USAGE_HISTORY(NUMBER);

CREATE OR REPLACE TASK REFRESH_AI_SPEND
  WAREHOUSE = {WAREHOUSE}
  SCHEDULE = 'USING CRON 7 */3 * * * UTC'
  USER_TASK_TIMEOUT_MS = 3600000
  COMMENT = 'Every 3 hours: re-load the last 3 days of AI usage into the tables the dashboard reads'
AS
  CALL REFRESH_AI_SPEND(3, 35);
ALTER TASK REFRESH_AI_SPEND RESUME;

-- FIRST LOAD: the full year once (query cost for the last 35 days). This is the one slow step,
-- usually a few minutes; a SMALL or MEDIUM warehouse makes it faster. Re-run any time to rebuild.
CALL REFRESH_AI_SPEND(366, 35);
SELECT * FROM VW_AI_REFRESH_LOG;
""")

# ---------------------------------------------------------------------------
section("GRANTS - read access for the dashboard / FinOps role")
emit(f"""CREATE ROLE IF NOT EXISTS FINOPS_VIEWER;
GRANT USAGE ON DATABASE {SCHEMA.split('.')[0]} TO ROLE FINOPS_VIEWER;
GRANT USAGE ON SCHEMA {SCHEMA} TO ROLE FINOPS_VIEWER;
GRANT SELECT ON ALL VIEWS IN SCHEMA {SCHEMA} TO ROLE FINOPS_VIEWER;
GRANT SELECT ON FUTURE VIEWS IN SCHEMA {SCHEMA} TO ROLE FINOPS_VIEWER;
GRANT SELECT ON TABLE AI_USE_CASE_MAP TO ROLE FINOPS_VIEWER;
GRANT SELECT ON TABLE AI_USAGE_FACT_HISTORY TO ROLE FINOPS_VIEWER;
""")

# ---------------------------------------------------------------------------
section("FIRST THINGS TO RUN AFTER DEPLOY", """
SELECT * FROM VW_AI_REFRESH_LOG;                                             -- did the load work, how long
SELECT * FROM VW_AI_SOURCE_STATUS ORDER BY STATUS, TARGET_VIEW;              -- what was found
SELECT COUNT(*) FROM VW_AI_APP_DAILY;                                        -- the dashboard reads this
SELECT * FROM VW_AI_RECONCILIATION_DAILY ORDER BY USAGE_DATE DESC LIMIT 30;  -- does it match the bill?
SELECT * FROM VW_AI_EXECUTIVE_MONTHLY ORDER BY MONTH DESC;                   -- headline numbers
SELECT * FROM VW_AI_USE_CASE_MONTHLY WHERE MONTH = DATE_TRUNC('month', CURRENT_DATE()) ORDER BY AI_CREDITS DESC;
SELECT * FROM VW_AI_MODEL_ECONOMICS WHERE MONTH >= DATEADD(month, -3, CURRENT_DATE()) ORDER BY CREDITS DESC;
SELECT * FROM VW_AI_AGENT_SCORECARD ORDER BY MONTH DESC, TOTAL_CREDITS DESC;
SELECT * FROM VW_AI_DAILY_ANOMALIES WHERE IS_SPIKE OR IS_NEW_SPEND ORDER BY USAGE_DATE DESC;
SELECT * FROM VW_AI_MTD_FORECAST ORDER BY PROJECTED_MONTH_CREDITS DESC;
SELECT * FROM VW_AI_QUERY_TCO WHERE FIRST_SEEN >= DATEADD(day, -7, CURRENT_DATE()) ORDER BY TOTAL_CREDITS DESC LIMIT 50;
-- Use cases still unmapped (candidates for AI_USE_CASE_MAP):
SELECT USE_CASE, USE_CASE_SOURCE, SUM(AI_CREDITS) AS CREDITS FROM VW_AI_USE_CASE_MONTHLY
WHERE USE_CASE_SOURCE <> 'MAPPING_TABLE' GROUP BY 1, 2 ORDER BY CREDITS DESC LIMIT 50;""")

out = sys.argv[1] if len(sys.argv) > 1 else "ai_spend_views.sql"
open(out, "w").write("\n".join(OUT) + "\n")
print(out, len(OUT))
