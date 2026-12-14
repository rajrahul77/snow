-- =============================================================================
-- Reconcile the Cost Intelligence dashboard with Snowflake's own cost numbers
-- =============================================================================
-- Run in a Snowsight worksheet, one statement at a time (Ctrl/Cmd+Enter), as a
-- role that can read SNOWFLAKE.ACCOUNT_USAGE (and ORGANIZATION_USAGE for part 3).
-- Read-only: it only runs SELECTs.
--
-- 1. Set the SAME dates you are looking at in Snowsight
--    (Admin -> Cost management). Both dates are inclusive, in UTC.
-- -----------------------------------------------------------------------------
SET start_date = '2026-11-15'::DATE;
SET end_date   = '2026-12-13'::DATE;

-- Which time zone does this session cut days in? (The old views cut days in it.)
SHOW PARAMETERS LIKE 'TIMEZONE' IN SESSION;


-- -----------------------------------------------------------------------------
-- 2. The waterfall: from what the old dashboard added up to what Snowflake bills
--    Each row changes one thing; DELTA shows how much that one thing moves the total.
-- -----------------------------------------------------------------------------
WITH
a AS (  -- A. What VW_COST_BY_SERVICE adds up: hourly metering, days cut in the SESSION time zone,
        --    credits BEFORE the cloud-services rebate.
    SELECT SUM(credits_used) AS credits
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_HISTORY
    WHERE DATE_TRUNC('day', start_time)::DATE BETWEEN $start_date AND $end_date
),
b AS (  -- B. Same credits, days cut in UTC (how Snowflake bills).
    SELECT SUM(credits_used) AS credits
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_HISTORY
    WHERE CONVERT_TIMEZONE('UTC', start_time)::DATE BETWEEN $start_date AND $end_date
),
c AS (  -- C. Snowflake's daily billing table: used, rebate, billed.
    SELECT SUM(credits_used) AS used,
           SUM(credits_adjustment_cloud_services) AS rebate,
           SUM(credits_billed) AS billed
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY
    WHERE usage_date BETWEEN $start_date AND $end_date
)
SELECT step, credits, credits - LAG(credits) OVER (ORDER BY n) AS delta, note
FROM (
    SELECT 1 AS n, 'A. Old dashboard total (session-time days, before rebate)' AS step, a.credits AS credits,
           'What Overview / Explorer showed before v2.5' AS note FROM a
    UNION ALL SELECT 2, 'B. Same, UTC days', b.credits, 'Day-boundary effect only' FROM b
    UNION ALL SELECT 3, 'C1. Daily billing table, credits used', c.used, 'Should equal B (tiny rounding at most)' FROM c
    UNION ALL SELECT 4, 'C2. Credits billed (after cloud-services rebate)', c.billed,
           'Rebate = ' || TO_VARCHAR(ROUND(c.rebate, 2)) || ' credits. This is what you pay for.' FROM c
)
ORDER BY n;


-- -----------------------------------------------------------------------------
-- 3. What Snowflake charged in money, by usage type (needs ORGANIZATION_USAGE:
--    ORGADMIN, or the SNOWFLAKE.ORGANIZATION_BILLING_VIEWER database role).
--    This is the number Snowsight's cost pages show. It includes storage and
--    data transfer, which are not credits.
-- -----------------------------------------------------------------------------
SELECT usage_type,
       currency,
       ROUND(SUM(usage), 2)             AS usage,              -- credits, TB or GB depending on type
       ROUND(SUM(usage_in_currency), 2) AS amount,
       ROUND(DIV0(SUM(usage_in_currency), SUM(usage)), 4) AS price_per_unit
FROM SNOWFLAKE.ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY
WHERE account_locator = CURRENT_ACCOUNT()
  AND usage_date BETWEEN $start_date AND $end_date
GROUP BY 1, 2
ORDER BY amount DESC;

-- Total in money, plus the effective price of one billed credit:
SELECT currency,
       ROUND(SUM(usage_in_currency), 2) AS total_amount,
       ROUND(SUM(IFF(rating_type = 'compute', usage_in_currency, 0)), 2) AS compute_amount,
       ROUND(SUM(IFF(rating_type = 'compute', usage, 0)), 2) AS compute_credits_billed,
       ROUND(DIV0(SUM(IFF(rating_type = 'compute', usage_in_currency, 0)),
                  SUM(IFF(rating_type = 'compute', usage, 0))), 4) AS effective_price_per_credit
FROM SNOWFLAKE.ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY
WHERE account_locator = CURRENT_ACCOUNT()
  AND usage_date BETWEEN $start_date AND $end_date
GROUP BY 1;
-- Compare effective_price_per_credit with the rate the dashboard used (Data health -> Account & pricing).
-- If the dashboard said "list price" ($3 for Enterprise) and this says e.g. 2.60, that alone is a 15% gap.


-- -----------------------------------------------------------------------------
-- 4. Where exactly the credits differ: by service, then by day
-- -----------------------------------------------------------------------------
WITH old AS (
    SELECT service_type, SUM(credits_used) AS old_credits
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_HISTORY
    WHERE DATE_TRUNC('day', start_time)::DATE BETWEEN $start_date AND $end_date
    GROUP BY 1
),
bill AS (
    SELECT service_type, SUM(credits_used) AS used, SUM(credits_billed) AS billed
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY
    WHERE usage_date BETWEEN $start_date AND $end_date
    GROUP BY 1
)
SELECT COALESCE(o.service_type, b.service_type) AS service_type,
       ROUND(o.old_credits, 2) AS old_dashboard, ROUND(b.used, 2) AS used_utc, ROUND(b.billed, 2) AS billed,
       ROUND(COALESCE(o.old_credits, 0) - COALESCE(b.billed, 0), 2) AS old_minus_billed
FROM old o FULL OUTER JOIN bill b ON b.service_type = o.service_type
ORDER BY ABS(old_minus_billed) DESC;

WITH old AS (
    SELECT DATE_TRUNC('day', start_time)::DATE AS d, SUM(credits_used) AS c
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_HISTORY
    WHERE start_time >= DATEADD(day, -2, $start_date) GROUP BY 1
),
bill AS (
    SELECT usage_date AS d, SUM(credits_used) AS used, SUM(credits_billed) AS billed
    FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY
    WHERE usage_date BETWEEN $start_date AND $end_date GROUP BY 1
)
SELECT b.d AS usage_date, ROUND(o.c, 2) AS old_dashboard, ROUND(b.used, 2) AS used_utc, ROUND(b.billed, 2) AS billed,
       ROUND(o.c - b.billed, 2) AS diff
FROM bill b LEFT JOIN old o ON o.d = b.d
ORDER BY 1;


-- -----------------------------------------------------------------------------
-- 5. Checklist when the numbers still differ
-- -----------------------------------------------------------------------------
-- * Same dates? Snowsight ranges are UTC and often end yesterday; the dashboard's "30D" ends today.
-- * Same scope? Snowsight can show the whole organization; the dashboard shows this account.
-- * Credits or money? Snowsight money includes storage and data transfer (part 3); credits do not.
-- * Used or billed? Billed = used + rebate (part 2, step C2). Invoices are billed.
-- * Latency: ACCOUNT_USAGE lags up to 3 hours, ORGANIZATION_USAGE up to 24 hours or more,
--   so the latest day can differ until both have caught up.
