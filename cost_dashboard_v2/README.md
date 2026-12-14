# Cost Intelligence dashboard v2

Redesign of `streamlitcode` (v1) for Streamlit in Snowflake, container runtime.

| File | What it is |
|---|---|
| `streamlit_app.py` | The app. Single file, read-only. Runs on sample data when no Snowflake connection is available. |
| `.streamlit/config.toml` | Theme (steel-blue accent), turns off Streamlit "magic", minimal toolbar. |
| `requirements.txt` | Pins Streamlit 1.50 (tested). v2 needs 1.45 or later. |
| `ai_spend/ai_spend_views.sql` | The AI spend view layer (69 `VW_AI_*` views, materialized tables and a refresh task) that the AI / Cortex page reads. See `ai_spend/README.md`. |
| `reconcile_with_snowsight.sql` | Read-only worksheet script: explains, step by step, any gap between the dashboard and Snowsight's cost pages for the dates you pick. |
| `cost_analytics_patch.sql` | Fixes four views in `ECOMMERCE_DEV.COST_ANALYTICS` (same names and columns), an optional scheduled forecast, a `FINOPS_VIEWER` role and optional daily snapshot tables. |

## Deploy

1. Run `cost_analytics_patch.sql` once, after `new_ddl`. Part 5 creates a daily task that spends credits; skip it if you do not want a model-based forecast. Part 7 (snapshots) is off until you resume its task.
2. Run `ai_spend/ai_spend_views.sql` once (Run All, as ACCOUNTADMIN). It ends with a one-time load of a year of AI data (a few minutes) and starts a task that refreshes it every 3 hours. Until you run it, the AI / Cortex page shows its basic view.
3. Put `streamlit_app.py`, `requirements.txt`, the `.streamlit` folder and the `ai_spend` folder in the Streamlit workspace. The app reads `ai_spend/ai_spend_views.sql` to show each view's definition.
4. Open **Data health → Check every source**. Every view should show OK or Snapshot.
5. Optional, for exact prices: grant the app owner's role `SNOWFLAKE.ORGANIZATION_BILLING_VIEWER` and `SNOWFLAKE.ORGANIZATION_ACCOUNTS_VIEWER` (commented lines in part 6 of the patch). Data health → Account & pricing shows what was detected and from where.
6. Optional, for big accounts: resume the snapshot task (part 7). The app switches to the snapshot tables by itself while they are fresh.

## Accuracy: matching Snowflake's bill

Spend is shown as **billed credits** (after the daily cloud-services rebate, from `METERING_DAILY_HISTORY`), cut into **UTC days** (the app sets `TIMEZONE = 'UTC'` on its session), which is how Snowflake invoices. Period → Spend basis → Metered shows credits before the rebate.

Data health → **Reconcile with Snowflake billing** walks any date range from credits used → rebate → credits billed → × price → + storage and transfer = Snowflake's total, with the gap at each step. **Trust checks** run against Snowflake's own tables: the hourly and daily meters agree, pages show billed credits, money matches `USAGE_IN_CURRENCY_DAILY`, the price is a real contract price, no missing days, no double-counted rows, nothing negative or in the future, warehouses add up, data is current, days are UTC. Overview shows the result as a badge.

## Account type and price per credit

The app works out the edition (Standard / Enterprise / Business Critical / VPS), the contract type (trial, on demand or capacity), region, currency and the real price of a credit, so USD figures need no manual rate. Sources, most exact first: the contract rate sheet, billed usage of the last 30 days, then the edition's list price. Capacity contracts also get a runway (balance left, burn per day, run-out date vs contract end) on Budget & forecast.

## Speed

- Reads snap to fixed 35 / 100 / 400-day windows ending today, so switching 7D, 30D, 90D and comparison is served from one cached read.
- A page's views are read side by side (6 at a time) before the page draws, from a plan learned on earlier visits.
- Plain cursor reads (no second cache layer), 30-minute shared cache (ACCOUNT_USAGE itself lags 45 min – 3 h), snapshot tables used automatically.
- KPI tiles are plain HTML (no chart engine per tile) and chart data is rounded before it is sent to the browser.

With 0.6 s simulated per query: Overview with an empty cache 10.9 s → 4.1 s, period switch 1.5 s → 0.3 s, AI / Cortex 4.0 s → 1.7 s, Platform 6.4 s → 2.4 s.

## Pages

Overview · Explorer · Savings · Warehouses · Queries · AI / Cortex · Platform · Budget & forecast · Access · My account · Data health.

AI / Cortex tabs: Spend · Use cases · Teams & people · Models · Agents · Cortex Code · Queries · Alerts · Bill check · Views & setup.

## Not yet carried over from v1

Dynamic tables and replication costs, billed vs used, hourly concurrency, per-user efficiency scores, the AI peak-day drill-down and lifetime per-user AI tables.

## How spend is turned into money (v2.5.0)

The price of a credit is set from the account type; there is no manual price setting.

| Account type (detected) | Price per credit used |
|---|---|
| Capacity contract | Your contract rate from `ORGANIZATION_USAGE.RATE_SHEET_DAILY`, else invoiced amount per credit |
| On demand | The on-demand rate from the rate sheet or invoices, else the regional list price |
| Trial (30 days, $400 free usage) | On-demand list price of the trial's edition and region, marked "free usage, not billed" |
| Extended trial (student / education / event, still on free usage after 30 days) | Same as trial, with 120 days |

Without `ORGANIZATION_USAGE` access the app uses the regional list price for the edition (Enterprise if unknown) and says so.
Preview other account types on sample data with `DEMO_ACCOUNT_TYPE=trial|extended|ondemand|capacity`.

## My account (v2.6.0)

Reads the account directly from Snowflake, for the selected period:

| Card | Source |
|---|---|
| This account: name, locator, organization, region, cloud, version, edition, account type, trial days left, price per credit, role and warehouse the app runs as | Context functions, `ORGANIZATION_USAGE.ACCOUNTS` / `RATE_SHEET_DAILY` |
| What is in it: databases, active users, warehouses used in 30 days | `ACCOUNT_USAGE.DATABASES`, `USERS`, `WAREHOUSE_METERING_HISTORY` |
| Remaining balance (free trial usage, capacity, rollover, on-demand owed) | `ORGANIZATION_USAGE.REMAINING_BALANCE_DAILY` |
| Credits used, cloud services adjustment and credits billed, per service | `ACCOUNT_USAGE.METERING_DAILY_HISTORY` |
| Spend in money as Snowflake rated it, per service and balance source | `ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY` |
| Storage now (tables, stages, fail-safe, hybrid) | `ACCOUNT_USAGE.STORAGE_USAGE` |
| Warehouses and their settings | `SHOW WAREHOUSES` |

A card the app's role cannot read shows the exact `GRANT` to run. When the app cannot connect, it says why
(on this page and in the sidebar) and retries every minute instead of staying on sample data.
