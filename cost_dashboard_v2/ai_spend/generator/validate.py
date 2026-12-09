import sys
import re, sqlglot
from sqlglot import exp
from gen_sources import SOURCES, COL_NAMES
errors = 0
# 1) every source variant SELECT parses and has exactly the common columns in order
for s in SOURCES:
    for parts in s.variants:
        sql = s.variant_sql(parts)
        try:
            tree = sqlglot.parse_one(sql, read="snowflake")
        except Exception as e:
            errors += 1; print("PARSE FAIL", s.target, s.variant_label(parts), str(e)[:300]); continue
        selects = list(tree.find_all(exp.Select))
        top = [sel for sel in selects if sel.parent_select is None] if hasattr(selects[0],'parent_select') else selects
        for p in parts:
            pass
        # check aliases of each top-level union branch
        branches = [tree] if isinstance(tree, exp.Select) else list(tree.flatten()) if isinstance(tree, exp.Union) else []
        for b in branches:
            names = [e.alias_or_name for e in b.expressions]
            if names != COL_NAMES:
                errors += 1; print("COLUMN MISMATCH", s.target, names[:5])
print("source variants checked:", sum(len(s.variants) for s in SOURCES))
# 2) everything outside $$ blocks
text = open(sys.argv[1] if len(sys.argv) > 1 else "../ai_spend_views.sql").read()
outside = re.sub(r"\$\$.*?\$\$", "$$BLOCK$$", text, flags=re.S)
outside = "\n".join(l for l in outside.splitlines() if not l.strip().startswith("--"))
stmts = [x.strip() for x in outside.split(";")]
n = 0
for st in stmts:
    body = "\n".join(l for l in st.splitlines() if not l.strip().startswith("--")).strip()
    if not body or "$$BLOCK$$" in body: continue
    if re.match(r"(USE|GRANT|CREATE ROLE|CREATE OR REPLACE TASK|CREATE OR REPLACE PROCEDURE|MERGE|CALL|ALTER TASK|DROP)", body, re.I):
        continue
    n += 1
    try:
        sqlglot.parse_one(body, read="snowflake")
    except Exception as e:
        errors += 1
        print("PARSE FAIL:", body[:120].replace("\n"," "), "\n   ", str(e)[:400])
print("plain statements parsed:", n, "errors:", errors)

# 3) statements inside REFRESH_AI_SPEND, with bind variables replaced by literals
import gen_ai_views as g  # noqa: E402  (re-generates the file; harmless)
for name, sql in {"fact insert": g.fact_select("AI__ENRICHED_STAGE", ", CURRENT_TIMESTAMP() AS LOADED_AT"),
                  "tco window": g.tco_select("USAGE_DATE >= :tco_date", "START_TIME >= :qh_from")}.items():
    sql = sql.replace(":tco_date", "'2026-11-01'::DATE").replace(":qh_from", "'2026-10-30'::TIMESTAMP_LTZ")
    try:
        sqlglot.parse_one(sql, read="snowflake"); print("procedure stmt ok:", name)
    except Exception as e:
        errors += 1; print("PARSE FAIL", name, str(e)[:300])
print("total errors:", errors)
