# Cost Intelligence dashboard v2

Redesign of `streamlitcode` (v1) for Streamlit in Snowflake, container runtime.

| File | What it is |
|---|---|
| `streamlit_app.py` | The app. Single file, read-only. Runs on sample data when no Snowflake connection is available. |
| `.streamlit/config.toml` | Theme (blue accent), turns off Streamlit "magic", minimal toolbar. |
| `requirements.txt` | Pins Streamlit 1.50 (tested). v2 needs 1.45 or later. |
| `cost_analytics_patch.sql` | Fixes four views in `ECOMMERCE_DEV.COST_ANALYTICS` (same names and columns), an optional scheduled forecast, a `FINOPS_VIEWER` role and optional daily snapshot tables. |

## Deploy

1. Run `cost_analytics_patch.sql` once, after `new_ddl`. Part 5 creates a daily task that spends credits; skip it if you do not want a model-based forecast. Part 7 (snapshots) is off until you resume its task.
2. Put `streamlit_app.py`, `requirements.txt` and the `.streamlit` folder in the Streamlit workspace.
3. Open **Data health → Check every source**. Every view should show OK or Snapshot.
4. Optional, for big accounts: resume the snapshot task and set `SCHEMA = "ECOMMERCE_DEV.COST_ANALYTICS_SNAPSHOT"` at the top of the app.

## Pages

Overview · Explorer · Savings · Warehouses · Queries · AI / Cortex · Platform · Budget & forecast · Access · Data health.

## Not yet carried over from v1

Dynamic tables and replication costs, billed vs used, hourly concurrency, per-user efficiency scores, the AI peak-day drill-down, lifetime per-user AI tables and the native ACCOUNT_USAGE fallback for AI attribution.
