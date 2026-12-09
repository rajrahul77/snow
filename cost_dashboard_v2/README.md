# Cost Intelligence dashboard v2

Redesign of `streamlitcode` (v1) for Streamlit in Snowflake, container runtime.

| File | What it is |
|---|---|
| `streamlit_app.py` | The app. Single file, read-only. Runs on sample data when no Snowflake connection is available. |
| `.streamlit/config.toml` | Theme (blue accent), turns off Streamlit "magic", minimal toolbar. |
| `requirements.txt` | Pins Streamlit 1.50 (tested). v2 needs 1.45 or later. |
| `ai_spend/ai_spend_views.sql` | The AI spend view layer (69 `VW_AI_*` views, materialized tables and a refresh task) that the AI / Cortex page reads. See `ai_spend/README.md`. |
| `cost_analytics_patch.sql` | Fixes four views in `ECOMMERCE_DEV.COST_ANALYTICS` (same names and columns), an optional scheduled forecast, a `FINOPS_VIEWER` role and optional daily snapshot tables. |

## Deploy

1. Run `cost_analytics_patch.sql` once, after `new_ddl`. Part 5 creates a daily task that spends credits; skip it if you do not want a model-based forecast. Part 7 (snapshots) is off until you resume its task.
2. Run `ai_spend/ai_spend_views.sql` once (Run All, as ACCOUNTADMIN). It ends with a one-time load of a year of AI data (a few minutes) and starts a task that refreshes it every 3 hours. Until you run it, the AI / Cortex page shows its basic view.
3. Put `streamlit_app.py`, `requirements.txt`, the `.streamlit` folder and the `ai_spend` folder in the Streamlit workspace. The app reads `ai_spend/ai_spend_views.sql` to show each view's definition.
4. Open **Data health → Check every source**. Every view should show OK or Snapshot.
5. Optional, for big accounts: resume the snapshot task and set `SCHEMA = "ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT"` at the top of the app.

## Pages

Overview · Explorer · Savings · Warehouses · Queries · AI / Cortex · Platform · Budget & forecast · Access · Data health.

AI / Cortex tabs: Spend · Use cases · Teams & people · Models · Agents · Cortex Code · Queries · Alerts · Bill check · Views & setup.

## Not yet carried over from v1

Dynamic tables and replication costs, billed vs used, hourly concurrency, per-user efficiency scores, the AI peak-day drill-down and lifetime per-user AI tables.
