-- ============================================================================
-- COST & PERFORMANCE INTELLIGENCE — PATCH FOR APP v2.0.0
-- Target schema: ECOMMERCE_DEV.COST_ANALYTICS
--
-- Run top to bottom after new_views_ddl_list.sql. Every statement replaces a
-- view in place with the same columns unless noted, so v1 of the app keeps
-- working too.
--
--   1. VW_CHARGEBACK               credits multiplied by the number of tags
--   2. VW_WASTE_SCORE              cache-miss and utilization measured wrongly
--   3. VW_WAREHOUSE_UTILIZATION    "utilization" was metered hours / 24
--   4. VW_WAREHOUSE_SIZING_BASELINE CREDITS_PER_DAY was cloud services only
--   5. ML_SPEND_FORECAST            filled once from past days; now a real,
--                                   scheduled forecast (optional, v2 does not need it)
--   6. A read-only role for viewers of the app
--   7. Optional: daily snapshot tables, for a faster dashboard on big accounts
-- ============================================================================
USE ROLE ACCOUNTADMIN;          -- or the role that owns COST_ANALYTICS
USE WAREHOUSE SNOWFLAKE_LEARNING_WH;
USE SCHEMA ECOMMERCE_DEV.COST_ANALYTICS;

-- ----------------------------------------------------------------------------
-- 1. VW_CHARGEBACK — pivot the tags to one row per warehouse before joining,
--    so each metering row is counted once.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW VW_CHARGEBACK (
    USAGE_DATE, WAREHOUSE_NAME, COST_CENTER, PROJECT, ENVIRONMENT, CREDITS_USED
) AS
WITH tags AS (
    SELECT
        object_name AS warehouse_name,
        MAX(IFF(UPPER(tag_name) IN ('COST_CENTER', 'DEPARTMENT', 'TEAM'), tag_value, NULL)) AS cost_center,
        MAX(IFF(UPPER(tag_name) = 'PROJECT', tag_value, NULL))                              AS project,
        MAX(IFF(UPPER(tag_name) = 'ENVIRONMENT', tag_value, NULL))                          AS environment
    FROM SNOWFLAKE.ACCOUNT_USAGE.TAG_REFERENCES
    WHERE domain = 'WAREHOUSE'
      AND object_deleted IS NULL
    GROUP BY object_name
)
SELECT
    DATE_TRUNC('day', w.start_time)::DATE         AS usage_date,
    w.warehouse_name,
    COALESCE(t.cost_center, 'UNTAGGED')           AS cost_center,
    COALESCE(t.project, 'UNTAGGED')               AS project,
    COALESCE(t.environment, 'UNTAGGED')           AS environment,
    ROUND(SUM(w.credits_used), 4)                 AS credits_used
FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY w
LEFT JOIN tags t ON t.warehouse_name = w.warehouse_name
WHERE w.start_time >= DATEADD(DAY, -365, CURRENT_TIMESTAMP())
GROUP BY 1, 2, 3, 4, 5;

-- ----------------------------------------------------------------------------
-- 2. VW_WASTE_SCORE — cache miss from PERCENTAGE_SCANNED_FROM_CACHE, and
--    utilization as the share of compute that queries actually used.
--    Same columns and the same score weights.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW VW_WASTE_SCORE (
    WAREHOUSE_NAME, TOTAL_QUERIES, CREDITS_14D, UTILIZATION_PCT, CACHE_MISS_PCT,
    FULL_SCAN_PCT, SPILL_PCT, QUEUE_PCT, EFFICIENCY_SCORE
) AS
WITH q AS (
    SELECT
        warehouse_name,
        COUNT(*) AS total_queries,
        -- Share of scanned bytes NOT served from the warehouse cache, weighted by bytes scanned
        ROUND(100 * (1 - DIV0(SUM(bytes_scanned * percentage_scanned_from_cache), NULLIF(SUM(bytes_scanned), 0))), 1) AS cache_miss_pct,
        ROUND(100 * AVG(IFF(partitions_total > 10 AND partitions_scanned >= partitions_total * 0.9, 1, 0)), 1) AS full_scan_pct,
        ROUND(100 * AVG(IFF(bytes_spilled_to_local_storage > 0 OR bytes_spilled_to_remote_storage > 0, 1, 0)), 1) AS spill_pct,
        ROUND(100 * AVG(IFF(queued_overload_time > 0, 1, 0)), 1) AS queue_pct
    FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
    WHERE start_time >= DATEADD(DAY, -14, CURRENT_DATE())
      AND warehouse_name IS NOT NULL
      AND execution_status = 'SUCCESS'
      AND bytes_scanned > 0
    GROUP BY warehouse_name
),
m AS (
    SELECT
        warehouse_name,
        ROUND(SUM(credits_used), 2) AS credits_14d,
        ROUND(100 * DIV0(SUM(credits_attributed_compute_queries), SUM(credits_used_compute)), 1) AS utilization_pct
    FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
    WHERE start_time >= DATEADD(DAY, -14, CURRENT_DATE())
    GROUP BY warehouse_name
)
SELECT
    m.warehouse_name,
    COALESCE(q.total_queries, 0),
    m.credits_14d,
    m.utilization_pct,
    COALESCE(q.cache_miss_pct, 0),
    COALESCE(q.full_scan_pct, 0),
    COALESCE(q.spill_pct, 0),
    COALESCE(q.queue_pct, 0),
    ROUND(GREATEST(0, 100 - (
        COALESCE(q.full_scan_pct, 0) * 0.30 + COALESCE(q.spill_pct, 0) * 0.25 + COALESCE(q.queue_pct, 0) * 0.20
        + (100 - m.utilization_pct) * 0.15 + COALESCE(q.cache_miss_pct, 0) * 0.10)), 0)
FROM m
LEFT JOIN q ON q.warehouse_name = m.warehouse_name;   -- keeps idle warehouses with no queries

-- ----------------------------------------------------------------------------
-- 3. VW_WAREHOUSE_UTILIZATION — keep active/idle hours, but make
--    UTILIZATION_PCT the share of billed compute that queries used.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW VW_WAREHOUSE_UTILIZATION (
    WAREHOUSE_NAME, USAGE_DATE, ACTIVE_HOURS, IDLE_HOURS, UTILIZATION_PCT, DAILY_CREDITS, AVG_CREDITS_PER_ACTIVE_HOUR
) AS
SELECT
    warehouse_name,
    DATE_TRUNC('day', start_time)::DATE                                                       AS usage_date,
    COUNT(*)                                                                                   AS active_hours,   -- hours with any metering
    24 - COUNT(*)                                                                              AS idle_hours,
    ROUND(100 * DIV0(SUM(credits_attributed_compute_queries), SUM(credits_used_compute)), 1)   AS utilization_pct,
    ROUND(SUM(credits_used), 2)                                                                AS daily_credits,
    ROUND(AVG(credits_used), 4)                                                                AS avg_credits_per_active_hour
FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
WHERE start_time >= DATEADD(DAY, -365, CURRENT_DATE())
GROUP BY 1, 2;

-- ----------------------------------------------------------------------------
-- 4. VW_WAREHOUSE_SIZING_BASELINE — CREDITS_PER_DAY from warehouse metering
--    (compute + cloud services), not from per-query cloud services only.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW VW_WAREHOUSE_SIZING_BASELINE (
    WAREHOUSE_NAME, WAREHOUSE_SIZE, TOTAL_QUERIES, AVG_DURATION_SEC, P50_DURATION_SEC, P95_DURATION_SEC,
    LOCAL_SPILL_GB, REMOTE_SPILL_GB, PCT_QUEUED, CLOUD_CREDITS, ACTIVE_DAYS, CREDITS_PER_DAY
) AS
WITH q AS (
    SELECT
        warehouse_name, warehouse_size,
        COUNT(*)                                                             AS total_queries,
        ROUND(AVG(total_elapsed_time) / 1000, 2)                             AS avg_duration_sec,
        ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY total_elapsed_time) / 1000, 2)  AS p50_duration_sec,
        ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY total_elapsed_time) / 1000, 2) AS p95_duration_sec,
        ROUND(SUM(bytes_spilled_to_local_storage) / POW(1024, 3), 2)         AS local_spill_gb,
        ROUND(SUM(bytes_spilled_to_remote_storage) / POW(1024, 3), 2)        AS remote_spill_gb,
        ROUND(100 * AVG(IFF(queued_overload_time > 0, 1, 0)), 1)             AS pct_queued,
        ROUND(SUM(credits_used_cloud_services), 2)                           AS cloud_credits
    FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
    WHERE start_time >= DATEADD(DAY, -30, CURRENT_DATE())
      AND warehouse_name IS NOT NULL
    GROUP BY 1, 2
),
m AS (
    SELECT warehouse_name,
           COUNT(DISTINCT DATE_TRUNC('day', start_time)) AS active_days,
           SUM(credits_used)                              AS credits
    FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
    WHERE start_time >= DATEADD(DAY, -30, CURRENT_DATE())
    GROUP BY 1
)
SELECT q.warehouse_name, q.warehouse_size, q.total_queries, q.avg_duration_sec, q.p50_duration_sec,
       q.p95_duration_sec, q.local_spill_gb, q.remote_spill_gb, q.pct_queued, q.cloud_credits,
       m.active_days, ROUND(DIV0(m.credits, m.active_days), 4)
FROM q
LEFT JOIN m ON m.warehouse_name = q.warehouse_name;

-- ----------------------------------------------------------------------------
-- 5. ML_SPEND_FORECAST (optional) — the old INSERT copied ANOMALIES_DAILY's
--    expected values for days that already happened. This trains a real
--    forecast on daily account credits and refreshes it every morning.
--    App v2 forecasts from the 7-day pace on its own; use this if you want
--    a model-based line as well.
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW VW_FORECAST_TRAINING (TS, CREDITS) AS
SELECT usage_date::TIMESTAMP_NTZ, SUM(credits_used)
FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY
WHERE usage_date >= DATEADD(DAY, -365, CURRENT_DATE())
  AND usage_date < CURRENT_DATE()          -- today's metering is still open
GROUP BY 1;

CREATE OR REPLACE TASK REFRESH_SPEND_FORECAST
    WAREHOUSE = SNOWFLAKE_LEARNING_WH
    SCHEDULE = 'USING CRON 30 6 * * * UTC'
    TIMEZONE = 'UTC'
AS
EXECUTE IMMEDIATE $$
BEGIN
    CREATE OR REPLACE SNOWFLAKE.ML.FORECAST COST_FORECASTER(
        INPUT_DATA => TABLE(ECOMMERCE_DEV.COST_ANALYTICS.VW_FORECAST_TRAINING),
        TIMESTAMP_COLNAME => 'TS',
        TARGET_COLNAME => 'CREDITS');
    CREATE OR REPLACE TABLE ECOMMERCE_DEV.COST_ANALYTICS.ML_SPEND_FORECAST AS
        SELECT ts::TIMESTAMP_NTZ          AS forecast_date,
               ROUND(forecast, 3)         AS predicted_credits,
               ROUND(GREATEST(0, lower_bound), 3) AS optimistic_spend,
               ROUND(upper_bound, 3)      AS pessimistic_spend
        FROM TABLE(ECOMMERCE_DEV.COST_ANALYTICS.COST_FORECASTER!FORECAST(FORECASTING_PERIODS => 30));
END;
$$;
ALTER TASK REFRESH_SPEND_FORECAST RESUME;
EXECUTE TASK REFRESH_SPEND_FORECAST;      -- first run now

-- ----------------------------------------------------------------------------
-- 6. A viewer role. The app is read-only, so people who only look at it
--    should not need ACCOUNTADMIN. Make this (or a FINOPS role) the owner
--    of the Streamlit object, because the app runs with its owner's rights.
-- ----------------------------------------------------------------------------
CREATE ROLE IF NOT EXISTS FINOPS_VIEWER;
GRANT DATABASE ROLE SNOWFLAKE.USAGE_VIEWER       TO ROLE FINOPS_VIEWER;   -- metering, storage, usage views
GRANT DATABASE ROLE SNOWFLAKE.GOVERNANCE_VIEWER  TO ROLE FINOPS_VIEWER;   -- query, login, access history
GRANT USAGE ON DATABASE ECOMMERCE_DEV                         TO ROLE FINOPS_VIEWER;
GRANT USAGE ON SCHEMA ECOMMERCE_DEV.COST_ANALYTICS            TO ROLE FINOPS_VIEWER;
GRANT SELECT ON ALL VIEWS  IN SCHEMA ECOMMERCE_DEV.COST_ANALYTICS TO ROLE FINOPS_VIEWER;
GRANT SELECT ON ALL TABLES IN SCHEMA ECOMMERCE_DEV.COST_ANALYTICS TO ROLE FINOPS_VIEWER;
GRANT SELECT ON FUTURE VIEWS IN SCHEMA ECOMMERCE_DEV.COST_ANALYTICS TO ROLE FINOPS_VIEWER;
GRANT USAGE ON WAREHOUSE SNOWFLAKE_LEARNING_WH                TO ROLE FINOPS_VIEWER;
GRANT USAGE ON STREAMLIT ECOMMERCE_DEV.COST_ANALYTICS.COST_ANALYTICS_DASHBOARD TO ROLE FINOPS_VIEWER;
-- Account type and price detection (v2.4) read ORGANIZATION_USAGE: edition,
-- contract type (trial / on demand / capacity), the contract rate per credit,
-- remaining capacity and contract end. Run these in an ORGADMIN-enabled account
-- or the organization account. Without them the app infers the edition and
-- uses its list price (Standard 2, Enterprise 3, Business Critical 4 USD).
-- GRANT DATABASE ROLE SNOWFLAKE.ORGANIZATION_BILLING_VIEWER  TO ROLE FINOPS_VIEWER;  -- rates, billed usage, balance, contract
-- GRANT DATABASE ROLE SNOWFLAKE.ORGANIZATION_ACCOUNTS_VIEWER TO ROLE FINOPS_VIEWER;  -- edition

-- ----------------------------------------------------------------------------
-- 7. Optional: snapshot tables for speed on large accounts.
--    ACCOUNT_USAGE views over a year of QUERY_HISTORY can take many seconds.
--    This copies every VW_* view into a table once a day. From v2.4 the app
--    reads a snapshot table automatically whenever it is less than 30 hours
--    old, and falls back to the live view otherwise. No app change needed.
--    Cost: one CTAS per view per run. Check the task's credits on the
--    Platform page after a week before making it more frequent.
-- ----------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT;

CREATE OR REPLACE PROCEDURE REFRESH_COST_SNAPSHOTS()
RETURNS STRING
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
    c CURSOR FOR
        SELECT table_name FROM ECOMMERCE_DEV.INFORMATION_SCHEMA.VIEWS
        WHERE table_schema = 'COST_ANALYTICS' AND STARTSWITH(table_name, 'VW_');
    n INTEGER DEFAULT 0;
BEGIN
    FOR r IN c DO
        LET v STRING := r.table_name;
        EXECUTE IMMEDIATE 'CREATE OR REPLACE TABLE ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT.' || v ||
                          ' AS SELECT * FROM ECOMMERCE_DEV.COST_ANALYTICS.' || v;
        n := n + 1;
    END FOR;
    RETURN n || ' snapshot tables refreshed';
END;
$$;

CREATE OR REPLACE TASK REFRESH_COST_SNAPSHOTS_DAILY
    WAREHOUSE = SNOWFLAKE_LEARNING_WH
    SCHEDULE = 'USING CRON 0 7 * * * UTC'
    TIMEZONE = 'UTC'          -- the views cut days in the session time zone; bill days are UTC
AS CALL ECOMMERCE_DEV.COST_ANALYTICS.REFRESH_COST_SNAPSHOTS();
-- ALTER TASK REFRESH_COST_SNAPSHOTS_DAILY RESUME;   -- uncomment when you want it
-- GRANT USAGE ON SCHEMA ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT TO ROLE FINOPS_VIEWER;
-- GRANT SELECT ON ALL TABLES IN SCHEMA ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT TO ROLE FINOPS_VIEWER;
-- GRANT SELECT ON FUTURE TABLES IN SCHEMA ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT TO ROLE FINOPS_VIEWER;

-- ----------------------------------------------------------------------------
-- 8. ACCURACY (v2.5) - make every figure line up with Snowflake's bill
-- ----------------------------------------------------------------------------
-- Why the old totals ran higher than Snowsight:
--   a) VW_COST_BY_SERVICE summed credits BEFORE the daily cloud-services rebate.
--      The app (v2.5) now shows billed credits from VW_BILLED_VS_USED
--      (METERING_DAILY_HISTORY) by default; "Metered" is still an option.
--   b) 51 views cut days with DATE_TRUNC('day', <timestamp>) in the SESSION time
--      zone; Snowflake bills by UTC day. The app now sets TIMEZONE = 'UTC' on its
--      session, and the two tasks above run in UTC. Anyone querying the views
--      directly should do the same:  ALTER SESSION SET TIMEZONE = 'UTC';
--   c) Money used a list price when the contract rate was unreadable (see part 6).
--
-- VW_COST_BY_SERVICE itself: same columns, days cut in UTC whatever the session,
-- no per-row rounding. It stays on the hourly meter on purpose: the app checks it
-- against the daily billing table, and two independent meters agreeing is the proof.
CREATE OR REPLACE VIEW ECOMMERCE_DEV.COST_ANALYTICS.VW_COST_BY_SERVICE (
    SERVICE_TYPE, USAGE_DATE, TOTAL_CREDITS, PCT_OF_DAILY_TOTAL
) COPY GRANTS AS
SELECT
    service_type,
    TO_DATE(CONVERT_TIMEZONE('UTC', start_time)) AS usage_date,
    SUM(credits_used) AS total_credits,
    ROUND(DIV0(SUM(credits_used),
               SUM(SUM(credits_used)) OVER (PARTITION BY TO_DATE(CONVERT_TIMEZONE('UTC', start_time)))) * 100, 1)
        AS pct_of_daily_total
FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_HISTORY
WHERE start_time >= DATEADD(DAY, -400, CURRENT_DATE())
GROUP BY 1, 2;

-- Optional, account-wide (affects every user's default; agree with your admins first):
-- ALTER ACCOUNT SET TIMEZONE = 'UTC';

-- ----------------------------------------------------------------------------
-- Not changed here, but please review: ATACCAMA_NO_MFA, POWERBI_NO_MFA and
-- POWERBI_NO_MFA_POLICY allow password-only sign-in. They do not belong in the
-- analytics schema; move them to a security schema and plan key-pair or OAuth
-- for Power BI and Ataccama.
-- ============================================================================
