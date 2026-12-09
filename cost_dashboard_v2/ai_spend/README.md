# AI spend view layer

`ai_spend_views.sql` builds 69 views in `ECOMMERCE_DEV.COST_ANALYTICS`. Together they cover every AI cost Snowflake records in `ACCOUNT_USAGE`, joined and laid out in one common shape.

**To deploy:** open the file in a Snowsight worksheet, run it as ACCOUNTADMIN, and click **Run All**. You can run it again safely: it creates the config tables only if they are missing, and it replaces the views. The last step loads a year of data once (a few minutes); a task then keeps it fresh every 3 hours.

## How it stays fast

Views over `ACCOUNT_USAGE` are recomputed on every read, so a dashboard that read them directly could wait many minutes. That was the problem with v2.1. Now:

- `REFRESH_AI_SPEND(DAYS_BACK, TCO_DAYS)` reads `ACCOUNT_USAGE` once and writes the results to tables:
  - `AI_USAGE_FACT_HISTORY`: the fact. Each run re-loads the last `DAYS_BACK` days and keeps older rows forever, so it also outlives the 365-day retention.
  - `AI_SNAP_*`: small pre-aggregated tables behind each view the dashboard reads.
- The task `REFRESH_AI_SPEND` runs `CALL REFRESH_AI_SPEND(3, 35)` every 3 hours.
- Public views keep their names and columns (`VW_AI_USAGE_FACT`, `VW_AI_APP_DAILY` and the rest), but now read those tables. The live logic is in `VW_AI_USAGE_FACT_LIVE` and the `VW_AI__*_CALC` views, which only the procedure reads.
- `VW_AI_REFRESH_LOG` records every run: when it ran, how long it took, how many rows, and any error.
- The app caps each query at 90 seconds. A view that times out is skipped for 15 minutes for every viewer.
- The AI page only builds the section you open.

## How it is built

```
ACCOUNT_USAGE AI views (19 sources)
        |   one guarded block per source: LIVE view, or a typed empty PLACEHOLDER if not available
        v
VW_AI_SRC_*  (identical 39 columns)  ------------------------------+
        v                                                          |
VW_AI_USAGE_ALL  (UNION ALL)                                       |
        v   + USERS, user tags (department/team), warehouse name,  |
        |     credit price, use-case mapping                       |
VW_AI_USAGE_FACT  <-- the one table to query                       |
        |                                                          |
        +--> VW_AI_MODEL_TOKENS (agent/Cortex Code/gateway token arrays per model)
        +--> analysis views (daily, monthly, user, department, use case, model,
        |    agents, Cortex Code, search, analyst, AI functions, query TCO,
        |    top items, anomalies, rising users, MTD forecast, PTU, guardrails, executive)
        +--> reconciliation vs METERING_DAILY_HISTORY and USER_AI_USAGE_HISTORY <-+
```

## Sources

| View | ACCOUNT_USAGE source | Counted in AI spend |
|---|---|---|
| VW_AI_SRC_AI_FUNCTIONS | CORTEX_AI_FUNCTIONS_USAGE_HISTORY | yes. Primary source for AI SQL functions from 2026-01-05 |
| VW_AI_SRC_AISQL_LEGACY | CORTEX_AISQL_USAGE_HISTORY | only before 2026-01-05, and only for query IDs that AI_FUNCTIONS doesn't have |
| VW_AI_SRC_DOC_PROCESSING_LEGACY | CORTEX_DOCUMENT_PROCESSING_USAGE_HISTORY | same rule |
| VW_AI_SRC_DOCUMENT_AI_LEGACY | DOCUMENT_AI_USAGE_HISTORY | same rule, also deduplicated against document processing |
| VW_AI_SRC_CORTEX_AGENTS | CORTEX_AGENT_USAGE_HISTORY | yes (token credits) |
| VW_AI_SRC_AGENT_TOOL_SQL | the same view, METADATA.sql_query_credits | yes. Warehouse credits for SQL that agents ran |
| VW_AI_SRC_COWORK (+ _TOOL_SQL) | SNOWFLAKE_COWORK_USAGE_HISTORY, falling back to SNOWFLAKE_INTELLIGENCE_USAGE_HISTORY | yes |
| VW_AI_SRC_CORTEX_CODE | SNOWFLAKE_COCO_USAGE_HISTORY, falling back to the CORTEX_CODE_*_USAGE_HISTORY views | yes |
| VW_AI_SRC_CORTEX_ANALYST | CORTEX_ANALYST_USAGE_HISTORY | yes |
| VW_AI_SRC_CORTEX_SEARCH | CORTEX_SEARCH_DAILY_USAGE_HISTORY | yes, except EMBED_TEXT_TOKENS |
| VW_AI_SRC_CORTEX_SEARCH_SERVING_DETAIL / _BATCH_DETAIL | the hourly serving and batch views | no. These are detail only, already included in the daily view |
| VW_AI_SRC_FINE_TUNING | CORTEX_FINE_TUNING_USAGE_HISTORY | yes |
| VW_AI_SRC_REST_API | CORTEX_REST_API_USAGE_HISTORY | tokens only (the view has no credits column) |
| VW_AI_SRC_AI_GATEWAY | AI_GATEWAY_USAGE_HISTORY | yes |
| VW_AI_SRC_PROVISIONED_THROUGHPUT | CORTEX_PROVISIONED_THROUGHPUT_USAGE_HISTORY | yes |
| VW_AI_SRC_GUARDRAILS | CORTEX_AI_GUARDRAILS_USAGE_HISTORY | yes |
| VW_AI_SRC_AI_QUERY_WAREHOUSE | QUERY_ATTRIBUTION_HISTORY, for queries that called AI functions | yes. Warehouse cost of AI queries |
| VW_AI_SRC_MODEL_SERVING | MODEL_SERVING_USAGE_HISTORY | reported separately as ML_COMPUTE |
| VW_AI_SRC_NOTEBOOKS | NOTEBOOKS_CONTAINER_RUNTIME_HISTORY | reported separately as ML_COMPUTE |
| VW_AI_SRC_USER_AI_USAGE | USER_AI_USAGE_HISTORY | no. Used only for reconciliation |

## Your inputs

- **`AI_CREDIT_PRICE`**: seeded at $3.00 per credit. Replace it with your contract rate.
- **`AI_COST_CONFIG`**: sets which user tag holds the department and which holds the team. The defaults are `COST_CENTER` and `TEAM`.
- **`AI_USE_CASE_MAP`**: rules that assign a use case to rows by query tag, agent or search name, role, user, department, product, function, model or warehouse. Each rule uses an ILIKE pattern, and the rule with the lowest priority number wins.

  When no rule matches, the use case comes from the first of these that is present:
  1. JSON query tag keys: `use_case`, `app`, `application`, `project`
  2. The raw query tag
  3. The agent or service name
  4. Product and department

## After deploying

```sql
SELECT * FROM VW_AI_SOURCE_STATUS;             -- which sources are LIVE vs PLACEHOLDER
SELECT * FROM VW_AI_RECONCILIATION_DAILY ORDER BY USAGE_DATE DESC;  -- coverage of the bill
SELECT * FROM VW_AI_EXECUTIVE_MONTHLY ORDER BY MONTH DESC;
```

## Known limits

- Some sources don't exist in every account. Snowflake hasn't documented the timestamp column of AI_GATEWAY_USAGE_HISTORY, so the script tries several names. COWORK and INTELLIGENCE are two names for the same data; whichever one exists is used. Check VW_AI_SOURCE_STATUS to see what was found.
- REST API rows carry tokens but no credits, so their cost appears only as a gap in the reconciliation.
- AI_QUERY_WAREHOUSE counts the warehouse credits of the whole query, including its non-AI parts.
- When an agent's SQL tool itself calls an AI function, that query's warehouse credits can be counted twice: once in agent tool SQL and once in query attribution.
- The views are not yet tested on a live account. They are checked by parsing only.
- `VW_AI_MODEL_TOKENS` matches each agent's TOKENS_GRANULAR to CREDITS_GRANULAR by array position.
- Data is up to about 3 hours plus ACCOUNT_USAGE latency (45 min to 3 h) behind.
- Per-query cost (QUERY_HISTORY) is loaded for the last 35 days on the first load and builds up from there.

## Regenerating

The source layer is generated, so the columns always line up. To regenerate and check it:

```
cd generator
python3 gen_ai_views.py ../ai_spend_views.sql
python3 validate.py
```
