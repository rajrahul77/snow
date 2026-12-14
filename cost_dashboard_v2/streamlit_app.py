# =============================================================================
# Snowflake Cost Intelligence — v2
# Single-file Streamlit app for Streamlit in Snowflake (container runtime).
#
#   Requires streamlit >= 1.45 (st.navigation, st.fragment, st.pills,
#   selectable dataframes, sparkline metrics). Pin it in the workspace
#   pyproject/requirements so the UI does not drift between versions.
#
#   Reads the VW_* views in SCHEMA. Date filters are pushed into SQL and
#   results are cached for every viewer for CACHE_TTL seconds.
#   With no Snowflake connection it runs on seeded sample data that always
#   ends yesterday, so every date range has something to show.
# =============================================================================
import math
import os
import threading
import hashlib
import html
import json
import re
import time
from datetime import date, datetime, timedelta, timezone

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st

APP_VERSION = "2.7.0"
SCHEMA = "ECOMMERCE_DEV.COST_ANALYTICS"
CACHE_TTL = 1800           # seconds; shared by every viewer. ACCOUNT_USAGE itself lags 45 min - 3 h,
                           # so re-reading more often only re-downloads the same numbers.
FETCH_WINDOWS = (35, 100, 400)  # days. Reads snap to one of these windows ending today, so switching
                           # 7D -> 30D -> 90D (with or without comparison) is served from one cached read.
PARALLEL_READS = 6         # a page's views are read side by side, not one after another
USE_SNAPSHOTS = "auto"     # "auto": read COST_ANALYTICS_SNAPSHOT tables when they exist and are < 30 h old
FAILURE_TTL = 60           # a failed source is retried after this many seconds
QUERY_TIMEOUT_S = 90       # no single read may hold the app longer than this (Snowflake cancels it)
SLOW_RETRY_S = 900         # a view that timed out is not tried again (by anyone) for this long
STORAGE_USD_PER_TB = 23.0  # on-demand AWS US storage list price, used for storage savings estimates

st.set_page_config(page_title="Cost Intelligence", page_icon=":material/insights:",
                   layout="wide", initial_sidebar_state="auto")

# -----------------------------------------------------------------------------
# Design tokens: one palette, one type scale, one set of chart rules for every page.
# A calm, muted categorical set (steel blue, amber, teal, violet, mustard, brick, moss, mauve):
# validated with the dataviz checker - every adjacent pair clears CVD Delta E 9.0 and
# normal-vision 16.5, all eight sit in the lightness band and above the chroma floor.
# A series keeps its colour wherever it appears. Status colours are separate and always labelled.
# CSS targets stable data-testids and st-key-* classes only, never generated names.
# -----------------------------------------------------------------------------
PAGE_BG = "#f6f7f9"                                         # app canvas; cards sit on it in white
SURFACE = "#ffffff"
INK, INK2, INK3 = "#17202a", "#5b6570", "#8a939c"          # primary, secondary, tertiary text
MUTED = INK2
GRID, BASELINE, LINE = "#eef0f2", "#cdd2d7", "#e5e7eb"     # hairline grid, axis baseline, card border
SERIES = ["#3b6ea8", "#e08a3c", "#2f9e8f", "#8a6fb0", "#d2a637", "#c4544f", "#4f8a3a", "#c46f9a"]
SERIES_PALETTE = SERIES
OTHER = "#c5cad0"                                          # "Other" and de-emphasised marks
ACCENT = SERIES[0]
SEQ_BLUE = ["#e1e9f3", "#c0d1e6", "#98b4d6", "#6d93c2", "#4775ab", "#2f5a8c", "#1f3f66"]
# Status colours are reserved for meaning (never a series) and always ship with a label.
STATUS = {"good": "#2f8a52", "warning": "#d59a1c", "serious": "#d0692f", "critical": "#b93a32"}
GOOD, WARN, BAD = "#1f6b3d", "#8a5a00", "#a8322b"          # the same states as text colours
FONT = '"Source Sans", "Source Sans Pro", -apple-system, "Segoe UI", system-ui, sans-serif'

# Fixed colour per known entity, in slot order (stacks draw in this order, so neighbours stay distinct).
CATEGORY_COLORS = {"Compute": SERIES[0], "Serverless": SERIES[1], "AI / Cortex": SERIES[2],
                   "Containers": SERIES[3], "Cloud services": SERIES[4], "Other": OTHER}
AI_PRODUCT_COLORS = {"AI Functions": SERIES[0], "Cortex Code": SERIES[1], "Cortex Search": SERIES[2],
                     "Cortex Agents": SERIES[3], "Snowflake Intelligence / CoWork": SERIES[4],
                     "Document Processing": SERIES[6], "Cortex Analyst": SERIES[7], "AI Guardrails": SERIES[5],
                     "Other": OTHER}
COST_CLASS_COLORS = {"AI service credits": SERIES[0], "Warehouse compute for AI": SERIES[1]}
KIND_STYLE = {  # recommendation kinds: label colour, background (quiet tints, never loud fills)
    "Savings": ("#1f6b3d", "#eaf4ee"), "Performance": ("#2f5a8c", "#ebf1f8"),
    "Risk": ("#a8322b", "#f9ecea"), "Reliability": ("#5d4a86", "#f1eef7"),
}


def entity_colors(names):
    """Stable colour per open-ended entity (warehouse, user, database...): hashed to a slot,
    so a warehouse keeps its colour when filters change the set. Max 8, then 'Other'."""
    out, used = {}, set()
    for n in sorted(set(map(str, names)), key=lambda x: (x == "Other", x)):
        if n == "Other":
            out[n] = OTHER
            continue
        h = int(hashlib.md5(n.encode()).hexdigest(), 16) % len(SERIES)
        for k in range(len(SERIES)):
            slot = (h + k) % len(SERIES)
            if slot not in used:
                used.add(slot)
                out[n] = SERIES[slot]
                break
        else:
            out[n] = OTHER
    return out


CSS = """
<style>
/* ---------- canvas: a quiet grey page, white surfaces on it, hairlines instead of shadows ---------- */
[data-testid="stAppViewContainer"], [data-testid="stMain"], .stApp{background:#f6f7f9}
[data-testid="stHeader"]{background:transparent}
[data-testid="stSidebar"]{background:#fbfbfc;border-right:1px solid #e5e7eb}
[data-testid="stSidebar"] [data-testid="stSidebarNavLink"]{border-radius:8px}
.block-container{padding-top:2.6rem;padding-bottom:3rem;max-width:1480px}
[data-testid="stHorizontalBlock"]{flex-wrap:wrap;row-gap:.9rem}
[data-testid="stColumn"]{min-width:min(100%,120px)}
hr{border-color:#e5e7eb !important;margin:.6rem 0 1rem !important}
/* ---------- cards: every content block sits in one ---------- */
[class*="st-key-ci-card"]{background:#fff;border:1px solid #e5e7eb !important;border-radius:12px !important;
  box-shadow:none;padding:16px 18px 14px !important}
[class*="st-key-ci-attn"]{background:#fffbf2;border:1px solid #efe3c8 !important;border-left:3px solid #d59a1c !important;
  border-radius:10px !important;padding:10px 16px !important}
/* ---------- KPI tiles (plain HTML: no chart engine per tile, so they paint instantly) ---------- */
.ci-kpi{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:14px 16px 12px;height:100%;min-height:100px;
  display:flex;flex-direction:column;gap:2px;box-sizing:border-box}
.ci-kpi-label{font-size:.8rem;font-weight:600;color:#5b6570;display:flex;align-items:center;gap:5px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ci-kpi-help{display:inline-flex;width:14px;height:14px;border-radius:50%;border:1px solid #c5cad0;color:#8a939c;
  font-size:9px;font-weight:700;align-items:center;justify-content:center;cursor:help;flex:0 0 auto}
.ci-kpi-value{font-size:1.75rem;font-weight:650;letter-spacing:-.02em;color:#17202a;line-height:1.3;
  font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ci-kpi-alt{font-size:.78rem;color:#8a939c;font-variant-numeric:tabular-nums;margin-top:-1px}
.ci-kpi-delta{font-size:.78rem;color:#5b6570;line-height:1.35}
.ci-kpi-delta b{font-weight:650}
.ci-kpi-delta .bad{color:#a8322b}.ci-kpi-delta .good{color:#1f6b3d}.ci-kpi-delta .flat{color:#5b6570}
.ci-kpi svg{margin-top:auto;display:block;width:100%;height:28px}
/* ---------- type scale ---------- */
.ci-title{font-size:1.5rem;font-weight:700;letter-spacing:-.02em;margin:0;line-height:1.2;color:#17202a}
.ci-sub{color:#5b6570;font-size:.92rem;margin:3px 0 2px}
.ci-h{font-size:.98rem;font-weight:650;margin:0 0 1px;color:#17202a;letter-spacing:-.005em}
.ci-cap{color:#5b6570;font-size:.82rem;margin:0 0 10px;line-height:1.4}
.ci-note{color:#5b6570;font-size:.82rem}
.ci-kicker{font-size:.7rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:#8a939c;margin:18px 0 6px}
/* ---------- segmented controls: a grey track with a white thumb ---------- */
[data-testid="stButtonGroup"] [data-baseweb="button-group"]{background:#eceef1;border-radius:9px;padding:2px;gap:2px;
  width:fit-content;max-width:100%;flex-wrap:wrap}
[data-testid="stButtonGroup"] button[kind^="segmented_control"]{border:0 !important;background:transparent;border-radius:7px !important;
  min-height:30px;padding:2px 12px;color:#5b6570;box-shadow:none}
[data-testid="stButtonGroup"] button[kind^="segmented_control"]:hover{color:#17202a;background:rgba(255,255,255,.55)}
[data-testid="stButtonGroup"] button[kind="segmented_controlActive"]{background:#fff !important;color:#17202a !important;
  box-shadow:0 1px 2px rgba(16,24,40,.08),0 0 0 1px rgba(16,24,40,.04) !important}
[data-testid="stButtonGroup"] button[kind^="segmented_control"] p{font-size:.86rem;font-weight:600}
[data-testid="stPopoverButton"], [data-testid="stBaseButton-secondary"]{border-radius:8px}
/* ---------- small components ---------- */
.ci-badge{display:inline-flex;align-items:center;gap:5px;padding:1px 8px 1px 7px;border-radius:999px;font-size:.72rem;
  font-weight:650;margin-right:6px;vertical-align:1px;white-space:nowrap}
.ci-badge::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;opacity:.9}
.ci-chip{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;background:#fff;
  border:1px solid #e5e7eb;font-size:.78rem;color:#5b6570;white-space:nowrap;margin:0 6px 4px 0}
.ci-chip b{color:#17202a;font-weight:650}
.ci-rec-title{font-weight:650;font-size:.97rem;line-height:1.35;color:#17202a}
.ci-rec-why{color:#5b6570;font-size:.86rem;line-height:1.45;margin-top:2px}
.ci-impact{font-weight:700;font-size:1.05rem;text-align:right;color:#17202a;font-variant-numeric:tabular-nums}
.ci-impact small{display:block;font-weight:500;color:#5b6570;font-size:.75rem}
.ci-empty{border:1px dashed #d4d8dd;border-radius:12px;padding:18px;color:#5b6570;font-size:.9rem;background:#fafbfc}
.ci-empty b{color:#17202a;display:block;margin-bottom:2px}
.ci-mover{display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid #f0f1f3;font-size:.9rem}
.ci-mover:last-child{border-bottom:0}
.ci-mover span:last-child{font-variant-numeric:tabular-nums;white-space:nowrap}
.ci-alert{padding:6px 0;font-size:.9rem;line-height:1.5}
.ci-up{color:#a8322b}.ci-down{color:#1f6b3d}
.ci-dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:7px;vertical-align:1px}
.ci-side-note{font-size:.84rem;color:#5b6570;line-height:1.45;padding:2px 2px 6px}
.ci-side-note b{color:#17202a}
.ci-kv{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;font-size:.88rem;margin:2px 0 6px}
.ci-kv span{color:#5b6570}.ci-kv b{color:#17202a;font-weight:600;font-variant-numeric:tabular-nums}
[data-testid="stCode"] pre{border-radius:8px !important;font-size:.8rem !important}
/* ---------- chart tooltip ---------- */
#vg-tooltip-element.vg-tooltip{font-family:"Source Sans",sans-serif;font-size:12.5px;border:1px solid #e5e7eb;border-radius:10px;
  box-shadow:0 8px 24px rgba(16,24,40,.10);padding:8px 10px;color:#17202a;background:#fff}
#vg-tooltip-element.vg-tooltip td.key{color:#5b6570;font-weight:500;padding-right:10px}
#vg-tooltip-element.vg-tooltip td.value{font-weight:650;font-variant-numeric:tabular-nums}
/* ---------- tables ---------- */
[data-testid="stDataFrame"]{border-radius:10px}
/* KPI tiles in one row share one height */
[data-testid="stColumn"]:has(> div > [data-testid="stElementContainer"]:only-child .ci-kpi) > div,
[data-testid="stElementContainer"]:only-child:has(.ci-kpi), [data-testid="stElementContainer"]:only-child:has(.ci-kpi) > div,
[data-testid="stElementContainer"]:only-child:has(.ci-kpi) [data-testid="stMarkdownContainer"],
[data-testid="stElementContainer"]:only-child:has(.ci-kpi) [data-testid="stMarkdownContainer"] > div{height:100%}
/* KPI rows: never squeeze a tile below a readable width - 4 across, then 2x2, then 2-up on phones */
[data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] > div > [data-testid="stElementContainer"] .ci-kpi) > [data-testid="stColumn"]{min-width:min(100%,190px)}
/* ---------- responsive ---------- */
@media (max-width:1100px){.block-container{padding-left:1.4rem;padding-right:1.4rem}.ci-kpi-value{font-size:1.6rem}}
@media (max-width:760px){
  .block-container{padding-top:2.2rem;padding-left:.75rem;padding-right:.75rem}
  .ci-title{font-size:1.3rem}.ci-sub{font-size:.86rem}
  [data-testid="stButtonGroup"] [data-baseweb="button-group"]{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;width:auto}
  [data-testid="stButtonGroup"] [data-baseweb="button-group"]::-webkit-scrollbar{display:none}
  [data-testid="stButtonGroup"] button{flex:0 0 auto}
  [class*="st-key-ci-card"]{padding:12px 12px 10px !important;border-radius:12px !important}
  .ci-kpi{min-height:104px;padding:12px}
  .ci-impact{text-align:left}
}
@media (max-width:640px){
  /* side-by-side panels stack into one column; KPI tiles stay two-up */
  [data-testid="stColumn"]{min-width:100%}
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] > div > [data-testid="stElementContainer"] .ci-kpi) > [data-testid="stColumn"]{min-width:calc(50% - .6rem)}
  .ci-kpi-label{white-space:normal}
  .ci-kpi-value{font-size:1.4rem}
}
</style>
"""
(st.html if hasattr(st, "html") else lambda s: st.markdown(s, unsafe_allow_html=True))(CSS)

# -----------------------------------------------------------------------------
# Service catalogue: one name and one colour per service, everywhere.
# -----------------------------------------------------------------------------
AI_SERVICES = {
    "AI_FUNCTIONS", "AI_SERVICES", "AI_INFERENCE", "AI_GATEWAY", "CORTEX_SEARCH", "CORTEX_AGENTS",
    "CORTEX_ANALYST", "CORTEX_CODE_SNOWSIGHT", "CORTEX_CODE_CLI", "CORTEX_CODE_DESKTOP",
    "CORTEX_REST_API", "CORTEX_FINE_TUNING", "CORTEX_DOCUMENT_PROCESSING", "DOCUMENT_AI",
    "SNOWFLAKE_COCO_SNOWSIGHT", "SNOWFLAKE_COCO", "SNOWFLAKE_COWORK", "SNOWFLAKE_INTELLIGENCE",
}
SERVERLESS = {
    "PIPE", "SNOWPIPE_STREAMING", "AUTO_CLUSTERING", "MATERIALIZED_VIEW", "SEARCH_OPTIMIZATION",
    "SERVERLESS_TASK", "SERVERLESS_TASK_FLEX", "REPLICATION", "DATABASE_REPLICATION",
    "DATA_QUALITY_MONITORING", "SERVERLESS_ALERTS", "HYBRID_TABLE_REQUESTS", "TRUST_CENTER",
    "SENSITIVE_DATA_CLASSIFICATION", "COPY_FILES", "ONLINE_FEATURE_TABLE",
}
SERVICE_LABELS = {
    "WAREHOUSE_METERING": "Warehouses", "WAREHOUSE_METERING_READER": "Reader warehouses",
    "CLOUD_SERVICES": "Cloud services", "PIPE": "Snowpipe", "AUTO_CLUSTERING": "Auto-clustering",
    "MATERIALIZED_VIEW": "Materialized views", "SEARCH_OPTIMIZATION": "Search optimization",
    "SERVERLESS_TASK": "Serverless tasks", "SNOWPARK_CONTAINER_SERVICES": "Containers (SPCS)",
    "QUERY_ACCELERATION": "Query acceleration", "AI_FUNCTIONS": "Cortex AI functions",
    "AI_SERVICES": "AI services", "CORTEX_SEARCH": "Cortex Search", "CORTEX_AGENTS": "Cortex Agents",
    "CORTEX_ANALYST": "Cortex Analyst", "CORTEX_CODE_SNOWSIGHT": "Cortex Code (Snowsight)",
    "CORTEX_CODE_CLI": "Cortex Code CLI", "CORTEX_CODE_DESKTOP": "Cortex Code Desktop",
    "SNOWFLAKE_INTELLIGENCE": "Snowflake Intelligence", "REPLICATION": "Replication",
    "DATA_QUALITY_MONITORING": "Data quality (DMF)",
}

# The big services keep one colour everywhere (largest first, so the dominant series is the calm blue).
SERVICE_COLORS = {"Warehouses": SERIES[0], "Cloud services": SERIES[4], "Containers (SPCS)": SERIES[3],
                  "Cortex AI functions": SERIES[2], "Snowpipe": SERIES[1], "Auto-clustering": SERIES[6],
                  "Cortex Code (Snowsight)": SERIES[7], "Cortex Search": SERIES[5]}


def isna(v):
    """True for None, NaN, NaT and pd.NA, without raising on arrays or odd types."""
    try:
        return v is None or bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def txt(v, default=""):
    return default if isna(v) else str(v)


def numv(v, default=0.0):
    try:
        return default if isna(v) else float(v)
    except (TypeError, ValueError):
        return default


def truthy(v):
    return False if isna(v) else bool(v)


def service_category(svc):
    s = txt(svc).upper()
    if s in ("WAREHOUSE_METERING", "WAREHOUSE_METERING_READER", "QUERY_ACCELERATION"):
        return "Compute"
    if s == "CLOUD_SERVICES":
        return "Cloud services"
    if s == "SNOWPARK_CONTAINER_SERVICES":
        return "Containers"
    if s in AI_SERVICES or re.search(r"CORTEX|^AI_|COCO|INTELLIGENCE|COWORK", s):
        return "AI / Cortex"
    if s in SERVERLESS:
        return "Serverless"
    return "Other"


def service_label(svc):
    s = txt(svc)
    return SERVICE_LABELS.get(s.upper(), s.replace("_", " ").capitalize())


# -----------------------------------------------------------------------------
# Source registry: view -> the date column used to push the range into SQL.
# None means a snapshot or fixed-window advisor view (read whole, it is small).
# -----------------------------------------------------------------------------
VIEWS = {
    "VW_COST_BY_SERVICE": "USAGE_DATE", "VW_WAREHOUSE_DAILY": "USAGE_DATE",
    "VW_IDLE_COMPUTE": "USAGE_DATE", "VW_USER_COSTS": "USAGE_DATE", "VW_CHARGEBACK": "USAGE_DATE",
    "VW_BILLED_VS_USED": "USAGE_DATE", "VW_WAREHOUSE_EVENTS": "USAGE_DATE",
    "VW_QUEUE_TIMES": "QUERY_DATE", "VW_QUERY_PERFORMANCE": "QUERY_DATE",
    "VW_FAILED_QUERIES": "QUERY_DATE", "VW_TOP_EXPENSIVE_QUERIES": "QUERY_DATE",
    "VW_FULL_TABLE_SCANS": "QUERY_DATE", "VW_SPILLING_QUERIES": "QUERY_DATE",
    "VW_QUERY_INSIGHTS": "USAGE_DATE", "VW_CORTEX_AI_USAGE": "USAGE_DATE",
    "VW_CORTEX_MODEL_USAGE": "USAGE_DATE", "VW_AI_USER_ATTRIBUTION": "USAGE_DATE",
    "VW_STORAGE_DAILY": "USAGE_DATE", "VW_SNOWPIPE_COSTS": "USAGE_DATE",
    "VW_CLUSTERING_COSTS": "USAGE_DATE", "VW_MATERIALIZED_VIEW_COSTS": "USAGE_DATE",
    "VW_SEARCH_OPTIMIZATION_COSTS": "USAGE_DATE", "VW_SERVERLESS_TASKS": "USAGE_DATE",
    "VW_HIDDEN_WORKLOAD_COSTS": "USAGE_DATE", "VW_SPCS_SERVICE_COSTS": "USAGE_DATE",
    "VW_DATA_TRANSFER": "TRANSFER_DATE", "VW_LOGIN_HISTORY": "LOGIN_DATE",
    "VW_CLIENT_SESSIONS": "USAGE_DATE", "VW_COST_ANOMALIES": "USAGE_DATE",
    "VW_COST_VELOCITY": "USAGE_DATE", "VW_WAREHOUSE_CONTENTION_ADVISOR": "USAGE_DATE",
    # snapshot / fixed-window views
    "VW_WASTE_SCORE": None, "VW_USER_WASTE_SCORE": None, "VW_WAREHOUSE_SIZING": None,
    "VW_WAREHOUSE_SIZING_BASELINE": None, "VW_ACTIVE_RESOURCES": None, "VW_PEAK_HOURS": None,
    "VW_EXPENSIVE_QUERY_PATTERNS": None, "VW_DUPLICATE_QUERIES": None,
    "VW_PRUNING_AND_OPTIMA_ADVISOR": None, "VW_TABLE_STORAGE": None, "VW_UNUSED_OBJECTS": None,
    "VW_TASK_HEALTH": None, "VW_GOVERNANCE_GUARDRAILS": None, "VW_IDLE_USERS": None,
    "VW_IDENTITY_POSTURE": None,
}
IDENTIFIER_SUFFIXES = ("_ID", "_NAME", "_TYPE", "_STATUS", "_HASH", "_FLAG", "_CODE",
                       "_MESSAGE", "_SNIPPET", "_RECOMMENDATION", "_REASON", "_SIZE")
TEXT_COLUMNS = {"STATE", "STATUS", "SURFACE", "RECOMMENDATION", "COST_CENTER", "PROJECT",
                "ENVIRONMENT", "EVENT_NAME", "INSIGHT_TYPE_ID", "CLIENT_APPLICATION"}


# -----------------------------------------------------------------------------
# Connection
# -----------------------------------------------------------------------------
CONNECT_RETRY_S = 60       # after a failed connection, try again this often instead of staying on sample data


@st.cache_resource(show_spinner=False)
def _open_connection():
    """A live connection. Raises on failure, so a failure is never cached."""
    conn = st.connection("snowflake")
    conn.query("SELECT 1 AS OK", ttl=0)
    _set_statement_timeout(conn)
    return conn


@st.cache_resource(show_spinner=False)
def _connect_state():
    """Shared: when the last connection attempt failed and why."""
    return {}


def _connect():
    """Returns a live connection, or None to run on sample data (the reason is kept for connection_error())."""
    state = _connect_state()
    if os.environ.get("CI_FORCE_DEMO"):
        state.update(error="Sample data forced for testing (CI_FORCE_DEMO).", at=time.time())
        return None
    if state.get("error") and time.time() - state.get("at", 0) < CONNECT_RETRY_S:
        return None
    try:
        conn = _open_connection()
        state.clear()
        return conn
    except Exception as exc:
        state.update(error=f"{type(exc).__name__}: {str(exc).splitlines()[0][:300] if str(exc) else ''}", at=time.time())
        return None


def connection_error():
    """Why the app is on sample data, or None when it is connected."""
    return _connect_state().get("error")


def _set_statement_timeout(conn):
    """Cap every query this app runs. A slow view then fails fast (and is retried later) instead of
    freezing the page; Snowflake cancels the query, so it stops using the warehouse too."""
    # TIMEZONE = UTC: every view that cuts days from a timestamp now cuts them like Snowflake's bill does.
    sql = f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {int(QUERY_TIMEOUT_S)} TIMEZONE = 'UTC'"
    for run in (lambda: conn.cursor().execute(sql),
                lambda: conn.session().sql(sql).collect(),
                lambda: conn.query(sql, ttl=0)):
        try:
            run()
            return True
        except Exception:
            continue
    return False


def is_timeout(view):
    """True when the last read of a view was cancelled for taking too long."""
    err = str(st.session_state.get("_loads", {}).get(view, {}).get("Error", "")).lower()
    return any(w in err for w in ("timeout", "timed out", "canceled", "cancelled"))


def backend():
    return "snowflake" if _connect() is not None else "demo"


def is_demo():
    return backend() == "demo"


def session_context():
    """(user, role). Read once per browser session."""
    if "_ctx" not in st.session_state:
        if is_demo():
            st.session_state["_ctx"] = ("preview.user", "PREVIEW")
        else:
            try:
                row = _connect().query("SELECT CURRENT_USER() AS U, CURRENT_ROLE() AS R", ttl=0).iloc[0]
                user = getattr(st, "user", None)
                viewer = (user.get("user_name") if user is not None and hasattr(user, "get") else None) or row["U"]
                st.session_state["_ctx"] = (str(viewer), str(row["R"]))
            except Exception:
                st.session_state["_ctx"] = ("unknown", "unknown")
    return st.session_state["_ctx"]


def today_utc():
    return datetime.now(timezone.utc).date()


# -----------------------------------------------------------------------------
# Data access
# -----------------------------------------------------------------------------
def _normalize(df):
    """Dates become datetime64, Snowflake NUMBER/Decimal becomes float, ids stay text."""
    if df is None:
        return pd.DataFrame()
    out = df.copy()
    out.columns = [str(c).upper() for c in out.columns]
    for c in out.columns:
        s = out[c]
        # Nullable pandas dtypes carry pd.NA, which raises in "x or y" and bool(x). Use None / NaN.
        if isinstance(s.dtype, pd.StringDtype):
            s = out[c] = s.astype(object).where(s.notna(), None)
        elif pd.api.types.is_extension_array_dtype(s.dtype) and pd.api.types.is_numeric_dtype(s.dtype) \
                and not pd.api.types.is_bool_dtype(s.dtype):
            s = out[c] = s.astype("float64")
        elif str(s.dtype) == "boolean":
            s = out[c] = s.fillna(False).astype(bool)
        if s.dropna().empty:
            continue
        is_date = (c.endswith(("_DATE", "_TIME", "_ON", "_SLOT", "_START", "_SEEN", "_LOGIN", "_USED"))
                   or c in ("DATE", "MONTH", "LAST_SCHEDULED", "LAST_FAILED", "LAST_ACCESSED"))
        if is_date and c != "CREDITS_USED" and not c.startswith(("DAYS_", "HOURS_")):
            if pd.api.types.is_numeric_dtype(s):
                continue
            parsed = pd.to_datetime(s.astype(str).str.strip('"'), errors="coerce", utc=True)
            if parsed.notna().any():
                out[c] = parsed.dt.tz_localize(None)
            continue
        if c.endswith(IDENTIFIER_SUFFIXES) or c in TEXT_COLUMNS:
            # object dtype with real None for missing values: pd.NA breaks "x or default" and bool(x)
            out[c] = s.astype("string").astype(object).where(s.notna(), None)
            continue
        if s.dtype == object:
            num = pd.to_numeric(s, errors="coerce")
            if num.notna().sum() == s.notna().sum():
                out[c] = num.astype(float)
        elif pd.api.types.is_bool_dtype(s):
            continue
        elif pd.api.types.is_numeric_dtype(s):
            out[c] = s.astype(float)
    return out


def _sql(sql):
    """Run one statement on the app connection and return a DataFrame.
    Uses a plain cursor: no second cache layer (st.connection.query would pickle every result into its
    own cache as well) and safe to call from several threads at once. SHOW commands fall back to fetchall."""
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute(sql)
        try:
            df = cur.fetch_pandas_all()
        except Exception:
            rows = cur.fetchall()
            df = pd.DataFrame(rows, columns=[d[0] for d in cur.description])
        df.columns = [str(c).upper() for c in df.columns]
        return df
    finally:
        try:
            cur.close()
        except Exception:
            pass


SNAPSHOT_SCHEMA = SCHEMA + "_SNAPSHOT"


@st.cache_data(ttl=3600, show_spinner=False)
def _fresh_snapshots(role, source):
    """Views that have a snapshot table refreshed in the last 30 hours (read instead of the live view)."""
    if source == "demo" or USE_SNAPSHOTS != "auto":
        return {}
    db, sch = SNAPSHOT_SCHEMA.split(".")
    try:
        df = _sql(f"SELECT TABLE_NAME, LAST_ALTERED FROM {db}.INFORMATION_SCHEMA.TABLES "
                  f"WHERE TABLE_SCHEMA = '{sch}' AND LAST_ALTERED >= DATEADD(hour, -30, CURRENT_TIMESTAMP())")
        return {str(r.TABLE_NAME).upper(): str(r.LAST_ALTERED)[:16] for r in df.itertuples()}
    except Exception:
        return {}


def fetch_window(view, start, end):
    """The window actually read for a request: snapped to a fixed window ending today when it fits."""
    if VIEWS.get(view) is None or start is None:
        return None, None
    t = today_utc()
    for days in FETCH_WINDOWS:
        s = t - timedelta(days=days - 1)
        if start >= s and end <= t:
            return s, t
    return start, end


@st.cache_data(ttl=CACHE_TTL, show_spinner=False, max_entries=500)
def _fetch(view, start, end, role, source):
    """One cached read per (view, window, role). Shared by every viewer."""
    t0 = time.perf_counter()
    col = VIEWS[view]
    served = "Sample data"
    if source == "demo":
        lag = float(os.environ.get("CI_DEMO_LATENCY", "0") or 0)  # lets the test rig mimic warehouse latency
        if lag:
            time.sleep(lag)
        df = demo_catalog(today_utc().isoformat()).get(view, pd.DataFrame()).copy()
        if col and col in df.columns and start is not None:
            d = pd.to_datetime(df[col])
            df = df[(d >= pd.Timestamp(start)) & (d <= pd.Timestamp(end) + pd.Timedelta(hours=23, minutes=59))]
    else:
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*\.[A-Z_][A-Z0-9_]*", SCHEMA.upper()):
            raise ValueError("Invalid schema name")
        snaps = _fresh_snapshots(role, source)
        src, served = (f"{SNAPSHOT_SCHEMA}.{view}", f"Snapshot {snaps[view]}") if view in snaps else (f"{SCHEMA}.{view}", "Live view")
        sql = f"SELECT * FROM {src}"
        if col and start is not None:
            # start/end are datetime.date objects created by the app, never user text.
            sql += f" WHERE {col} >= '{start:%Y-%m-%d}'::DATE AND {col} < '{end + timedelta(days=1):%Y-%m-%d}'::DATE"
        try:
            df = _sql(sql)
        except Exception as exc:
            if "connection" in str(exc).lower() and "closed" in str(exc).lower():
                _connect().reset()
                df = _sql(sql)
            else:
                raise
    df = _normalize(df)
    return df, round(time.perf_counter() - t0, 3), datetime.now(timezone.utc).strftime("%H:%M:%S UTC"), served


@st.cache_resource(show_spinner=False)
def _slow_views():
    """Shared by every session: views that recently hit the statement timeout -> (when, message)."""
    return {}


@st.cache_resource(show_spinner=False)
def _page_plans():
    """Shared by every session: page -> the (view, window days) it read last time. Used to read a page's
    views side by side before the page draws."""
    return {}


def _plan_key(view, start, end):
    s, e = fetch_window(view, start, end)
    if s is None:
        return (view, None)
    return (view, (today_utc() - s).days + 1) if e == today_utc() else (view, (s.isoformat(), e.isoformat()))


def prefetch_page(page):
    """Read every view this page used last time, in parallel, so the page then draws from cache."""
    plan = _page_plans().get(page)
    if not plan or PARALLEL_READS <= 1:
        return 0
    role, source = session_context()[1], backend()
    t = today_utc()
    jobs = []
    for view, w in plan:
        if view not in VIEWS or (_slow_views().get(view) and time.time() - _slow_views()[view][0] < SLOW_RETRY_S):
            continue
        if w is None:
            jobs.append((view, None, None))
        elif isinstance(w, int):
            jobs.append((view, t - timedelta(days=w - 1), t))
        else:
            jobs.append((view, date.fromisoformat(w[0]), date.fromisoformat(w[1])))
    if len(jobs) < 2:
        return 0
    try:
        from concurrent.futures import ThreadPoolExecutor
        from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
        ctx = get_script_run_ctx()
    except Exception:
        return 0

    def one(job):
        add_script_run_ctx(threading.current_thread(), ctx)
        try:
            _fetch(job[0], job[1], job[2], role, source)
        except Exception as exc:
            if any(w in str(exc).lower() for w in ("timeout", "timed out", "canceled", "cancelled")):
                _slow_views()[job[0]] = (time.time(), f"{type(exc).__name__}: {str(exc)[:160]}")

    with ThreadPoolExecutor(max_workers=PARALLEL_READS) as pool:
        list(pool.map(one, jobs))
    return len(jobs)


def _billed_by_service(start, end):
    """VW_COST_BY_SERVICE on the billed basis: credits per service and UTC day after the cloud-services
    rebate, from VW_BILLED_VS_USED (METERING_DAILY_HISTORY, Snowflake's billing table). None if unavailable."""
    b = load("VW_BILLED_VS_USED", start, end)
    if b.empty or not {"CREDITS_BILLED", "SERVICE_TYPE", "USAGE_DATE"} <= set(b.columns):
        return None
    if b["SERVICE_TYPE"].astype(str).str.upper().eq("ALL").all():
        return None  # an all-services view can't be split by service; keep the metered breakdown
    g = (b.groupby(["SERVICE_TYPE", "USAGE_DATE"], as_index=False)
          .agg(TOTAL_CREDITS=("CREDITS_BILLED", "sum"), CREDITS_USED=("CREDITS_USED", "sum"),
               CLOUD_SERVICES_ADJUSTMENT=("CLOUD_SERVICES_ADJUSTMENT", "sum")))
    day = g.groupby("USAGE_DATE")["TOTAL_CREDITS"].transform("sum")
    g["PCT_OF_DAILY_TOTAL"] = (g["TOTAL_CREDITS"] / day.where(day != 0, 1) * 100).round(1)
    return g


def load(view, start=None, end=None, basis=None):
    """Read a view for a date window. Never raises; failures are recorded for Data health.
    The read itself covers a fixed window (fetch_window) and is cached; the requested window is cut from it."""
    if view not in VIEWS:
        raise KeyError(view)
    registry = st.session_state.setdefault("_loads", {})
    failed = st.session_state.setdefault("_failed", {})
    key = (view, start, end)
    if key in failed and time.time() - failed[key][0] < FAILURE_TTL:
        return pd.DataFrame()
    page = st.session_state.get("_page")
    if page and st.session_state.get("_full_run"):  # section switches (fragment reruns) don't widen the plan
        _page_plans().setdefault(page, set()).add(_plan_key(view, start, end))
    slow = _slow_views().get(view)
    if slow and time.time() - slow[0] < SLOW_RETRY_S:
        # Someone waited QUERY_TIMEOUT_S for this view moments ago; don't make this viewer wait again.
        registry[view] = {"Source": view, "Status": "Failed", "Rows": 0,
                          "Window": f"{start} → {end}" if start else "Fixed / snapshot",
                          "Latest data": "", "Query seconds": None, "This view seconds": None,
                          "Served from": "", "Fetched": "", "Error": slow[1]}
        return pd.DataFrame()
    t0 = time.perf_counter()
    try:
        fs, fe = fetch_window(view, start, end)
        memo = st.session_state.setdefault("_run_memo", {})  # one unpickle per read, reused for 2 minutes
        mk = (view, fs, fe)
        if mk not in memo or time.time() - memo[mk][0] > 120:
            memo[mk] = (time.time(), _fetch(view, fs, fe, session_context()[1], backend()))
        full, db_seconds, fetched, served = memo[mk][1]
        col = VIEWS[view]
        df = between(full, col, start, end) if (col and start is not None and (fs, fe) != (start, end)) else full.copy()
        if view == "VW_COST_BY_SERVICE" and (basis or st.session_state.get("f_basis", "Billed")) == "Billed":
            billed = _billed_by_service(start, end)
            if billed is not None:
                df, served = billed, served + " · billed basis (METERING_DAILY_HISTORY)"
        took = time.perf_counter() - t0
        latest = None
        if col and col in df.columns and not df.empty:
            latest = pd.to_datetime(df[col]).max()
        registry[view] = {"Source": view, "Status": "Empty" if df.empty else "OK", "Rows": len(df),
                          "Window": f"{start} → {end}" if start else "Fixed / snapshot",
                          "Latest data": latest.date().isoformat() if latest is not None and pd.notna(latest) else "",
                          "Query seconds": db_seconds, "This view seconds": round(took, 3),
                          "Served from": ("Cache · " if took < 0.05 else "") + served,
                          "Fetched": fetched, "Error": ""}
        failed.pop(key, None)
        _slow_views().pop(view, None)
        return df
    except Exception as exc:
        failed[key] = (time.time(), type(exc).__name__)
        msg = str(exc).split("\n")[0][:160]
        if any(w in str(exc).lower() for w in ("timeout", "timed out", "canceled", "cancelled")):
            _slow_views()[view] = (time.time(), f"{type(exc).__name__}: {msg}")
        registry[view] = {"Source": view, "Status": "Failed", "Rows": 0,
                          "Window": f"{start} → {end}" if start else "Fixed / snapshot",
                          "Latest data": "", "Query seconds": None, "This view seconds": None,
                          "Served from": "", "Fetched": "", "Error": f"{type(exc).__name__}: {msg}"}
        return pd.DataFrame()


def source_failed(view):
    return st.session_state.get("_loads", {}).get(view, {}).get("Status") == "Failed"


def between(df, col, start, end):
    if df is None or df.empty or col not in df.columns:
        return df.iloc[:0] if df is not None else pd.DataFrame()
    d = pd.to_datetime(df[col])
    return df[(d >= pd.Timestamp(start)) & (d < pd.Timestamp(end) + pd.Timedelta(days=1))]


def num(df, col):
    if df is None or df.empty or col not in df.columns:
        return 0.0
    return float(pd.to_numeric(df[col], errors="coerce").fillna(0).sum())


# -----------------------------------------------------------------------------
# Global filters: one period, one comparison, one unit. Kept in the URL.
# -----------------------------------------------------------------------------
PERIODS = ["7D", "30D", "90D", "MTD", "Last month", "QTD", "YTD", "12M", "Custom"]
DEFAULT_PERIOD = "30D"


def _month_start(d):
    return d.replace(day=1)


def _add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    last = (date(y + (m // 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


def period_bounds(label, today, custom=None):
    if label == "7D":
        s, e = today - timedelta(days=6), today
    elif label == "90D":
        s, e = today - timedelta(days=89), today
    elif label == "MTD":
        s, e = _month_start(today), today
    elif label == "Last month":
        e = _month_start(today) - timedelta(days=1)
        s = _month_start(e)
    elif label == "QTD":
        s, e = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1), today
    elif label == "YTD":
        s, e = date(today.year, 1, 1), today
    elif label == "12M":
        s, e = today - timedelta(days=364), today
    elif label == "Custom" and custom and len(custom) == 2 and custom[0] and custom[1]:
        s, e = min(custom), max(custom)
    else:
        s, e = today - timedelta(days=29), today
    # Previous period: calendar-aligned for month/quarter/year presets, equal length otherwise.
    if label in ("MTD", "Last month"):
        ps = _add_months(s, -1)
        pe = min(_add_months(e, -1), _month_start(s) - timedelta(days=1))
    elif label == "QTD":
        ps, pe = _add_months(s, -3), _add_months(e, -3)
    elif label == "YTD":
        ps, pe = date(s.year - 1, 1, 1), e.replace(year=e.year - 1) if not (e.month == 2 and e.day == 29) else date(e.year - 1, 2, 28)
    else:
        n = (e - s).days + 1
        ps, pe = s - timedelta(days=n), s - timedelta(days=1)
    return s, e, ps, pe


class Filters:
    """Current global selection, read by every page."""
    def __init__(self):
        ss = st.session_state
        self.label = ss.get("f_period", DEFAULT_PERIOD) or DEFAULT_PERIOD
        self.compare = bool(ss.get("f_compare", True))
        self.usd = ss.get("f_unit", "Credits") in ("USD", "Money")
        # Spend basis. Billed = after the daily cloud-services rebate, what the invoice charges (default).
        # Metered = credits used before the rebate, what each resource consumed.
        self.basis = ss.get("f_basis", "Billed") or "Billed"
        self.rate, self.rate_from = auto_rate()
        self.rate_known = True
        self.currency = account_profile().get("currency") or "USD"
        self.sym = CURRENCY_SYMBOLS.get(self.currency, self.currency + " ")
        self.today = today_utc()
        self.start, self.end, self.pstart, self.pend = period_bounds(
            self.label, self.today, ss.get("f_custom"))
        self.days = (self.end - self.start).days + 1
        self.fetch_start = self.pstart if self.compare else self.start

    @property
    def range_text(self):
        return f"{self.start:%d %b %Y} – {self.end:%d %b %Y}"

    @property
    def prev_text(self):
        return f"{self.pstart:%d %b} – {self.pend:%d %b %Y}"


# -----------------------------------------------------------------------------
# Formatting
# -----------------------------------------------------------------------------
def _compact(v, digits=1):
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:,.{digits}f}B"
    if a >= 1e6:
        return f"{v / 1e6:,.{digits}f}M"
    if a >= 1e4:
        return f"{v / 1e3:,.{digits}f}K"
    if a >= 100:
        return f"{v:,.0f}"
    if a >= 1:
        return f"{v:,.1f}"
    if a == 0:
        return "0"
    return f"{v:,.3f}".rstrip("0").rstrip(".")


CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "AUD": "A$", "CAD": "C$", "INR": "₹", "CHF": "CHF "}


def money(credits, f=None, compact=True):
    f = f or Filters()
    v = numv(credits)
    if f.usd:
        v *= f.rate
        return f.sym + (_compact(v) if compact else f"{v:,.2f}")
    return (_compact(v) if compact else f"{v:,.2f}") + " cr"


def unit_title(f=None):
    f = f or Filters()
    return f.currency if f.usd else "Credits"


def scale(series_or_value, f=None):
    f = f or Filters()
    return series_or_value * f.rate if f.usd else series_or_value


def pct_change(cur, prev):
    if prev is None or prev == 0 or cur is None:
        return None
    return (cur - prev) / abs(prev) * 100


def delta_text(cur, prev, f):
    if not f.compare:
        return None
    p = pct_change(cur, prev)
    if p is None:
        return "No prior data" if numv(prev) == 0 and numv(cur) > 0 else None
    return f"{p:+.1f}% vs previous {f.label if f.label not in ('Custom',) else 'period'}"


def sql_ident(name):
    """Quote an identifier for generated SQL only when needed."""
    s = str(name)
    return s if re.fullmatch(r"[A-Z_][A-Z0-9_$]*", s) else '"' + s.replace('"', '""') + '"'


# -----------------------------------------------------------------------------
# Account profile: edition, contract type and the real price of a credit
# -----------------------------------------------------------------------------
# Read once (shared by every viewer, refreshed every 6 hours) from the most exact source the
# app's role can see, so nobody has to look up the dollar rate by hand:
#   1. ORGANIZATION_USAGE.RATE_SHEET_DAILY       contract rate per credit, per service, after discounts
#   2. ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY what was actually billed per credit, and from which
#                                                 balance (free usage / capacity / rollover / overage)
#   3. ORGANIZATION_USAGE.ACCOUNTS               edition
#   4. ORGANIZATION_USAGE.REMAINING_BALANCE_DAILY + CONTRACT_ITEMS  capacity left and contract end
#   5. No organization access: edition inferred from account settings, list price for that edition.
PROFILE_TTL = 6 * 3600
LIST_PRICE = {"Standard": 2.0, "Enterprise": 3.0, "Business Critical": 4.0, "Virtual Private Snowflake": 6.0}
# On-demand USD per credit by region (Snowflake pricing guide). Regions not listed fall back to AWS US East
# and are labelled as such; the contract rate sheet, when readable, always wins over this table.
_US = {"Standard": 2.0, "Enterprise": 3.0, "Business Critical": 4.0}
_EU = {"Standard": 2.6, "Enterprise": 3.9, "Business Critical": 5.2}
REGION_LIST_PRICE = {
    "AWS_US_EAST_1": _US, "AWS_US_EAST_2": _US, "AWS_US_WEST_2": _US,
    "AZURE_EASTUS2": _US, "AZURE_WESTUS2": _US, "GCP_US_CENTRAL1": _US,
    "AWS_EU_CENTRAL_1": _EU, "AWS_EU_WEST_1": _EU, "AWS_EU_WEST_3": _EU, "AWS_EU_NORTH_1": _EU,
    "AWS_EU_WEST_2": {"Standard": 2.7, "Enterprise": 4.0, "Business Critical": 5.4},
}
TRIAL_DAYS = 30            # standard trial: $400 free usage for 30 days
EXTENDED_TRIAL_DAYS = 120  # student / education / event trials
EDITION_NAMES = {"STANDARD": "Standard", "ENTERPRISE": "Enterprise", "BUSINESS_CRITICAL": "Business Critical",
                 "BUSINESS CRITICAL": "Business Critical", "VPS": "Virtual Private Snowflake",
                 "VIRTUAL_PRIVATE_SNOWFLAKE": "Virtual Private Snowflake", "ENTERPRISE_PLUS": "Enterprise"}


def _edition_name(v):
    s = str(v or "").strip()
    return EDITION_NAMES.get(s.upper().replace("-", "_"), s.title() if s else None)


def _cloud_of(region):
    r = str(region or "").upper()
    r = r.split(".")[-1]
    return ("AWS" if r.startswith("AWS") else "Azure" if r.startswith("AZURE") else "Google Cloud" if r.startswith("GCP") else None), r


def _demo_profile():
    today = today_utc()
    return {
        "source": "Sample data", "account": "DEMO_ACCOUNT", "locator": "XY12345", "org": "DEMO_ORG",
        "region": "AWS_US_EAST_1", "cloud": "AWS", "edition": "Enterprise", "edition_from": "organization accounts",
        "contract": "Capacity", "contract_note": "Pre-purchased capacity, drawn down daily",
        "currency": "USD", "contract_rate": 2.62, "billed_rate": 2.61, "storage_rate_tb": 23.0,
        "service_rates": {"WAREHOUSE_METERING": 2.62, "AI_SERVICES": 2.62, "SERVERLESS_TASK": 2.62,
                          "SNOWPIPE": 2.62, "AUTO_CLUSTERING": 2.62},
        "balance_mix": {"capacity": 0.97, "overage": 0.03},
        "capacity_left": 184_200.0, "free_left": 0.0, "rollover_left": 0.0, "on_demand_owed": 0.0,
        "contract_end": today + timedelta(days=203), "contract_amount": 420_000.0,
        "daily_burn": 742.0, "trial_days_left": None,
        "checks": [("Organization accounts", True, "Edition read"), ("Rate sheet", True, "Contract rate read"),
                   ("Billed usage", True, "30 days read"), ("Remaining balance", True, "Read"),
                   ("Contract items", True, "Read")],
    }


def _demo_variant(p, kind):
    """Sample-data account of another type, so each pricing path can be previewed (DEMO_ACCOUNT_TYPE)."""
    if kind in ("trial", "extended"):
        age = 12 if kind == "trial" else 75
        p.update(contract_rate=None, billed_rate=None, balance_mix={"free usage": 1.0}, capacity_left=0.0,
                 free_left=262.0, contract_end=None, contract_amount=None, account_age_days=age)
    elif kind == "ondemand":
        p.update(edition="Standard", region="AWS_EU_CENTRAL_1", contract_rate=None, billed_rate=None,
                 balance_mix={"overage": 1.0}, capacity_left=0.0, contract_end=None, contract_amount=None)
    if kind != "capacity":
        p["contract"], p["contract_note"] = "Unknown", ""
        _classify_contract(p)
        if kind == "ondemand" and p["contract"] == "Unknown":
            p["contract"], p["contract_note"] = "On demand", "Pay as you go, invoiced monthly at on-demand prices"
    return p


@st.cache_data(ttl=PROFILE_TTL, show_spinner=False)
def _account_profile(role, source):
    if source == "demo":
        p = _demo_variant(_demo_profile(), os.environ.get("DEMO_ACCOUNT_TYPE", "capacity").lower())
        _price_model(p)
        return p
    from concurrent.futures import ThreadPoolExecutor
    org = "SNOWFLAKE.ORGANIZATION_USAGE"
    queries = {
        "ctx": "SELECT CURRENT_ACCOUNT() AS LOCATOR, CURRENT_ACCOUNT_NAME() AS NAME, "
               "CURRENT_ORGANIZATION_NAME() AS ORG, CURRENT_REGION() AS REGION",
        "acct": f"SELECT EDITION, REGION, CREATED_ON FROM {org}.ACCOUNTS "
                f"WHERE ACCOUNT_NAME = CURRENT_ACCOUNT_NAME() ORDER BY CREATED_ON DESC LIMIT 1",
        "rate": f"SELECT DATE, SERVICE_TYPE, RATING_TYPE, SERVICE_LEVEL, CURRENCY, EFFECTIVE_RATE "
                f"FROM {org}.RATE_SHEET_DAILY WHERE ACCOUNT_LOCATOR = CURRENT_ACCOUNT() "
                f"AND DATE >= DATEADD(day, -14, CURRENT_DATE())",
        "bill": f"SELECT RATING_TYPE, BALANCE_SOURCE, SERVICE_LEVEL, CURRENCY, SUM(USAGE) AS USAGE, "
                f"SUM(USAGE_IN_CURRENCY) AS AMOUNT FROM {org}.USAGE_IN_CURRENCY_DAILY "
                f"WHERE ACCOUNT_LOCATOR = CURRENT_ACCOUNT() AND USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()) "
                f"GROUP BY 1, 2, 3, 4",
        "burn": f"SELECT SUM(USAGE_IN_CURRENCY) AS AMOUNT, COUNT(DISTINCT USAGE_DATE) AS DAYS "
                f"FROM {org}.USAGE_IN_CURRENCY_DAILY WHERE USAGE_DATE >= DATEADD(day, -30, CURRENT_DATE()) "
                f"AND BALANCE_SOURCE IN ('capacity', 'rollover', 'free usage')",
        "bal": f"SELECT DATE, CURRENCY, FREE_USAGE_BALANCE, CAPACITY_BALANCE, ROLLOVER_BALANCE, "
               f"ON_DEMAND_CONSUMPTION_BALANCE FROM {org}.REMAINING_BALANCE_DAILY "
               f"WHERE DATE >= DATEADD(day, -10, CURRENT_DATE()) ORDER BY DATE DESC LIMIT 1",
        "contract": f"SELECT CONTRACT_ITEM, START_DATE, END_DATE, CURRENCY, AMOUNT FROM {org}.CONTRACT_ITEMS "
                    f"WHERE END_DATE IS NULL OR END_DATE >= CURRENT_DATE()",
        "retention": "SHOW PARAMETERS LIKE 'DATA_RETENTION_TIME_IN_DAYS' IN ACCOUNT",
    }

    def run(item):
        k, q = item
        try:
            return k, _sql(q), None
        except Exception as exc:
            return k, None, str(exc).split("\n")[0][:140]

    # The org views answer in a second or two each; asking them side by side keeps the first page fast.
    with ThreadPoolExecutor(max_workers=4) as pool:
        res = {k: (df, err) for k, df, err in pool.map(run, queries.items())}

    def ok(k):
        df = res[k][0]
        return df is not None and not df.empty

    p = {"source": "Snowflake", "checks": [], "service_rates": {}, "balance_mix": {}, "currency": "USD",
         "rate": None, "rate_from": None, "rate_note": "", "billed_rate": None, "list_rate": None, "contract_rate": None,
         "storage_rate_tb": None, "edition": None, "edition_from": None, "contract": "Unknown",
         "contract_note": "", "capacity_left": None, "free_left": None, "rollover_left": None,
         "on_demand_owed": None, "contract_end": None, "contract_amount": None, "daily_burn": None,
         "trial_days_left": None}
    if ok("ctx"):
        r = res["ctx"][0].iloc[0]
        p.update(account=txt(r.get("NAME")), locator=txt(r.get("LOCATOR")), org=txt(r.get("ORG")),
                 region=txt(r.get("REGION")))
    p["cloud"], p["region_code"] = _cloud_of(p.get("region"))

    # Edition
    created = None
    if ok("acct"):
        r = res["acct"][0].iloc[0]
        p["edition"], p["edition_from"] = _edition_name(r.get("EDITION")), "organization accounts"
        created = pd.to_datetime(r.get("CREATED_ON"), errors="coerce", utc=True)
    p["checks"].append(("Organization accounts", ok("acct"), "Edition read" if ok("acct") else res["acct"][1] or "No rows"))

    # Contract rate per credit (after discounts), per service
    if ok("rate"):
        rs = res["rate"][0]
        rs = rs[pd.to_datetime(rs["DATE"]) == pd.to_datetime(rs["DATE"]).max()]
        comp = rs[rs["RATING_TYPE"].astype(str).str.lower().eq("compute")]
        comp = comp[pd.to_numeric(comp["EFFECTIVE_RATE"], errors="coerce") > 0]
        if not comp.empty:
            rates = comp.groupby(comp["SERVICE_TYPE"].astype(str).str.upper())["EFFECTIVE_RATE"].median().astype(float)
            p["service_rates"] = rates.round(4).to_dict()
            p["contract_rate"] = float(rates.get("WAREHOUSE_METERING", rates.median()))
            p["currency"] = txt(comp["CURRENCY"].iloc[0], "USD")
            p["edition"] = p["edition"] or _edition_name(comp["SERVICE_LEVEL"].iloc[0])
            p["edition_from"] = p["edition_from"] or "rate sheet"
        stor = rs[rs["RATING_TYPE"].astype(str).str.lower().eq("storage")]
        if not stor.empty:
            p["storage_rate_tb"] = float(pd.to_numeric(stor["EFFECTIVE_RATE"], errors="coerce").median())
    p["checks"].append(("Rate sheet", ok("rate"), "Contract rate read" if ok("rate") else res["rate"][1] or "No rows"))

    # What was really billed, and from which balance
    if ok("bill"):
        b = res["bill"][0]
        comp = b[b["RATING_TYPE"].astype(str).str.lower().eq("compute")
                 & ~b["BALANCE_SOURCE"].astype(str).str.lower().isin(["free usage", "free_usage"])]
        u, a = float(pd.to_numeric(comp["USAGE"]).sum()), float(pd.to_numeric(comp["AMOUNT"]).sum())
        if u > 0 and a > 0:
            p["billed_rate"] = a / u
        amt = b.groupby(b["BALANCE_SOURCE"].astype(str).str.lower())["AMOUNT"].sum().astype(float)
        tot = amt.clip(lower=0).sum()
        if tot > 0:
            p["balance_mix"] = (amt.clip(lower=0) / tot).round(3).to_dict()
        p["currency"] = txt(b["CURRENCY"].dropna().iloc[0], p["currency"]) if b["CURRENCY"].notna().any() else p["currency"]
        p["edition"] = p["edition"] or _edition_name(b["SERVICE_LEVEL"].dropna().iloc[0]) if b["SERVICE_LEVEL"].notna().any() else p["edition"]
    p["checks"].append(("Billed usage", ok("bill"), "30 days read" if ok("bill") else res["bill"][1] or "No rows"))

    # Balances and contract
    if ok("bal"):
        r = res["bal"][0].iloc[0]
        p.update(free_left=numv(r.get("FREE_USAGE_BALANCE")), capacity_left=numv(r.get("CAPACITY_BALANCE")),
                 rollover_left=numv(r.get("ROLLOVER_BALANCE")), on_demand_owed=abs(numv(r.get("ON_DEMAND_CONSUMPTION_BALANCE"))))
    p["checks"].append(("Remaining balance", ok("bal"), "Read" if ok("bal") else res["bal"][1] or "No rows"))
    if ok("contract"):
        c = res["contract"][0]
        cap = c[c["CONTRACT_ITEM"].astype(str).str.lower().str.contains("capacity")]
        if not cap.empty:
            p["contract_end"] = pd.to_datetime(cap["END_DATE"]).max().date()
            p["contract_amount"] = float(pd.to_numeric(cap["AMOUNT"]).sum())
    p["checks"].append(("Contract items", ok("contract"), "Read" if ok("contract") else res["contract"][1] or "No rows"))
    if ok("burn"):
        r = res["burn"][0].iloc[0]
        days = numv(r.get("DAYS"))
        if days > 0:
            p["daily_burn"] = numv(r.get("AMOUNT")) / days

    # Account type (contract) and edition, then the price of a credit for that type
    if created is not None and pd.notna(created):
        p["account_age_days"] = int((pd.Timestamp(today_utc(), tz="UTC") - created).days)
    _classify_contract(p)
    if not p["edition"] and ok("retention"):
        # No organization access: infer the edition from a setting only Enterprise and above allow.
        try:
            v = res["retention"][0]
            val = numv(v[v.columns[v.columns.str.contains("VALUE")][0]].iloc[0])
            if val > 1:
                p["edition"], p["edition_from"] = "Enterprise", "inferred (time travel over 1 day needs Enterprise or higher)"
        except Exception:
            pass
    _price_model(p)
    return p


def _classify_contract(p):
    """Capacity, On demand, Trial or Extended trial, from the balances Snowflake draws usage from.

    Trial accounts get $400 of free usage for 30 days (docs: Trial accounts). Student, education and event
    trials have the same free balance for longer (commonly 120 days); Snowflake exposes no separate flag for
    them, so an account still on free usage after 30 days is reported as an extended trial."""
    mix = p["balance_mix"]
    age = p.get("account_age_days")
    has_cap = (mix.get("capacity", 0) + mix.get("rollover", 0)) > 0 or numv(p["capacity_left"]) > 0 or p["contract_amount"]
    on_free = mix.get("free usage", 0) > 0.5 or numv(p["free_left"]) > 0
    if has_cap:
        p["contract"] = "Capacity"
        p["contract_note"] = "Pre-purchased capacity, drawn down daily" + (
            "; some usage is billed as overage" if mix.get("overage", 0) > 0.01 else "")
    elif on_free:
        length = TRIAL_DAYS if age is None or age < TRIAL_DAYS else EXTENDED_TRIAL_DAYS
        p["contract"] = "Trial" if length == TRIAL_DAYS else "Extended trial"
        p["contract_note"] = ("Free usage balance ($400 at sign-up); nothing is invoiced" if length == TRIAL_DAYS else
                              "Student / education / event trial on free usage; nothing is invoiced")
        if age is not None:
            p["trial_days_left"] = max(0, length - age)
    elif mix.get("overage", 0) > 0 or p["billed_rate"]:
        p["contract"] = "On demand"
        p["contract_note"] = "Pay as you go, invoiced monthly at on-demand prices"


def list_price(edition, region=None):
    """On-demand price of one credit for an edition in a region (Snowflake pricing guide).
    Returns (price, exact) where exact is False when the region is not in the table and US East is used."""
    ed = edition or "Enterprise"
    code = str(region or "").upper().split(".")[-1]
    prices = REGION_LIST_PRICE.get(code)
    if ed == "Virtual Private Snowflake":
        return LIST_PRICE[ed], False
    if prices and ed in prices:
        return prices[ed], True
    return LIST_PRICE.get(ed, LIST_PRICE["Enterprise"]), False


def _price_model(p):
    """Sets rate, rate_from, rate_note and billed_note: how one credit becomes money for this account type.

    Capacity   contract rate from RATE_SHEET_DAILY (after discounts), else what was invoiced per credit.
    On demand  the on-demand rate (rate sheet or invoices), else the regional list price.
    Trial      credits are drawn from the free balance at the edition's on-demand list price, so spend is
               shown at that price but nothing is billed."""
    p["list_rate"], exact = list_price(p.get("edition"), p.get("region"))
    region = str(p.get("region") or "").split(".")[-1] or "your region"
    where = region if exact else "AWS US East (your region may cost more)"
    ed = p.get("edition") or "Enterprise (assumed)"
    contract = p.get("contract")
    p["billed_note"] = ""
    if contract in ("Trial", "Extended trial"):
        p["rate"], p["rate_from"] = p["list_rate"], "trial, on-demand price"
        p["rate_note"] = (f"Trial usage is drawn from the free balance at the {ed} on-demand price in {where}. "
                          "Amounts show what the usage is worth; nothing is invoiced until the account is upgraded.")
        p["billed_note"] = "Free usage, not billed"
    elif p.get("contract_rate"):
        p["rate"], p["rate_from"] = p["contract_rate"], "contract rate sheet"
        p["rate_note"] = "Effective rate per credit from your rate sheet, after any discounts."
    elif p.get("billed_rate"):
        p["rate"], p["rate_from"] = p["billed_rate"], "billed usage"
        p["rate_note"] = "Invoiced amount per compute credit over the last 30 days."
    else:
        p["rate"], p["rate_from"] = p["list_rate"], "list price"
        p["rate_note"] = (f"On-demand list price for {ed} in {where}. Grant the app role access to "
                          "ORGANIZATION_USAGE so it can read your exact contract rate.")


def account_profile():
    """The account profile for this app, or a minimal one if it cannot be read. Never raises."""
    try:
        return _account_profile(session_context()[1], backend())
    except Exception as exc:
        p = {"source": "unknown", "checks": [("Profile", False, f"{type(exc).__name__}")], "contract": "Unknown",
             "edition": None, "service_rates": {}, "balance_mix": {}, "currency": "USD"}
        _price_model(p)
        return p


def auto_rate():
    """(price of one credit, where it came from) for this account. Always set by the account type."""
    p = account_profile()
    if p.get("rate"):
        return float(p["rate"]), p.get("rate_from") or "detected"
    return LIST_PRICE["Enterprise"], "list price"


def storage_price_tb():
    """Storage price per TB-month: the contract rate when readable, otherwise the AWS US on-demand list price."""
    return float(account_profile().get("storage_rate_tb") or STORAGE_USD_PER_TB)


# =============================================================================
# Sample data. Same columns as the live views, always ending yesterday, and
# seeded so the story is stable: DEV_WH idles, ANALYTICS_WH spikes and queues,
# Cortex grows, two tables sit unused, one task fails, one monitor is notify-only.
# =============================================================================
@st.cache_data(show_spinner=False)
def demo_catalog(today_iso):
    rng = np.random.default_rng(20261208)
    today = date.fromisoformat(today_iso)
    end = today - timedelta(days=1)
    days = pd.date_range(end=pd.Timestamp(end), periods=400, freq="D")
    n = len(days)
    t = np.arange(n)
    weekend = np.asarray(days.weekday >= 5)

    def noise(spread=0.12, size=n):
        return 1 + rng.normal(0, spread, size)

    cat = {}
    wh_spec = {  # size, base credits/day, weekend factor, growth per day, idle share
        "ANALYTICS_WH": ("LARGE", 21.0, 0.45, 0.0011, 0.30),
        "ETL_WH": ("MEDIUM", 14.0, 0.85, 0.0004, 0.12),
        "BI_WH": ("SMALL", 8.0, 0.55, 0.0002, 0.26),
        "DEV_WH": ("X-SMALL", 5.2, 0.97, 0.0, 0.81),
        "ML_WH": ("MEDIUM", 2.6, 0.35, 0.0045, 0.22),
    }
    wh_rows, idle_rows = [], []
    for wh, (size, base, wkd, growth, idle_share) in wh_spec.items():
        v = base * (1 + growth * t) * np.where(weekend, wkd, 1.0) * np.clip(noise(0.11), 0.6, 1.6)
        if wh == "ANALYTICS_WH":
            v[n - 6] *= 2.7
        if wh == "ETL_WH":
            v[n - 23] *= 1.9
        v = np.round(v, 3)
        cloud = np.round(v * 0.06, 3)
        idle = np.round((v - cloud) * np.clip(idle_share * noise(0.15), 0.02, 0.95), 3)
        for i, d in enumerate(days):
            wh_rows.append((wh, d, v[i], v[i] - cloud[i], cloud[i]))
            idle_rows.append((d, wh, v[i] - cloud[i], v[i] - cloud[i] - idle[i], idle[i],
                              round(idle[i] / max(v[i] - cloud[i], 1e-9) * 100, 1), cloud[i]))
    wh = pd.DataFrame(wh_rows, columns=["WAREHOUSE_NAME", "USAGE_DATE", "CREDITS_USED", "CREDITS_COMPUTE", "CREDITS_CLOUD_SERVICES"])
    cat["VW_WAREHOUSE_DAILY"] = wh
    cat["VW_IDLE_COMPUTE"] = pd.DataFrame(idle_rows, columns=["USAGE_DATE", "WAREHOUSE_NAME", "COMPUTE_CREDITS", "QUERY_CREDITS",
                                                              "IDLE_CREDITS", "IDLE_PCT", "CLOUD_SERVICES_CREDITS"])

    wh_total = wh.groupby("USAGE_DATE")["CREDITS_USED"].sum().reindex(days).values
    svc_spec = {  # base/day, growth/day, weekend factor
        "CLOUD_SERVICES": (2.2, 0.0006, 0.6), "PIPE": (2.0, 0.0008, 0.4), "AUTO_CLUSTERING": (1.1, 0.0, 1.0),
        "MATERIALIZED_VIEW": (0.45, 0.0, 1.0), "SEARCH_OPTIMIZATION": (0.25, 0.0, 1.0),
        "SERVERLESS_TASK": (0.65, 0.0003, 1.0), "SNOWPARK_CONTAINER_SERVICES": (4.4, 0.0005, 1.0),
        "AI_FUNCTIONS": (0.6, 0.0085, 0.5), "CORTEX_CODE_SNOWSIGHT": (0.25, 0.010, 0.25),
        "CORTEX_SEARCH": (0.5, 0.002, 1.0), "CORTEX_AGENTS": (0.08, 0.012, 0.4), "QUERY_ACCELERATION": (0.3, 0.0, 0.5),
    }
    svc_rows = [("WAREHOUSE_METERING", d, round(wh_total[i], 3)) for i, d in enumerate(days)]
    svc_series = {}
    for svc, (base, growth, wkd) in svc_spec.items():
        v = base * (1 + growth * t) * np.where(weekend, wkd, 1.0) * np.clip(noise(0.18), 0.4, 2.0)
        if svc == "AI_FUNCTIONS":
            v[n - 3] *= 4.2
        v = np.round(v, 3)
        svc_series[svc] = v
        svc_rows += [(svc, d, v[i]) for i, d in enumerate(days)]
    svc = pd.DataFrame(svc_rows, columns=["SERVICE_TYPE", "USAGE_DATE", "TOTAL_CREDITS"])
    svc["PCT_OF_DAILY_TOTAL"] = (svc["TOTAL_CREDITS"] / svc.groupby("USAGE_DATE")["TOTAL_CREDITS"].transform("sum") * 100).round(1)
    cat["VW_COST_BY_SERVICE"] = svc

    # Billed vs used, per service and day like METERING_DAILY_HISTORY: cloud services are only billed above
    # 10% of the day's compute; the daily rebate is spread over the rows that used cloud services.
    wh_cloud = wh.groupby("USAGE_DATE")["CREDITS_CLOUD_SERVICES"].sum()
    bill = svc[["USAGE_DATE", "SERVICE_TYPE", "TOTAL_CREDITS"]].rename(columns={"TOTAL_CREDITS": "CREDITS_USED"}).copy()
    bill["CLOUD_SERVICES_CREDITS"] = np.where(bill.SERVICE_TYPE == "CLOUD_SERVICES", bill.CREDITS_USED,
                                              np.where(bill.SERVICE_TYPE == "WAREHOUSE_METERING",
                                                       bill.USAGE_DATE.map(wh_cloud).fillna(0), 0.0))
    bill["COMPUTE_CREDITS"] = bill.CREDITS_USED - bill.CLOUD_SERVICES_CREDITS
    day_cloud = bill.groupby("USAGE_DATE")["CLOUD_SERVICES_CREDITS"].transform("sum")
    day_comp = bill.groupby("USAGE_DATE")["COMPUTE_CREDITS"].transform("sum")
    day_rebate = np.minimum(day_cloud, day_comp * 0.10)
    bill["CLOUD_SERVICES_ADJUSTMENT"] = -(day_rebate * bill.CLOUD_SERVICES_CREDITS / day_cloud.where(day_cloud > 0, 1)).round(4)
    bill["CREDITS_BILLED"] = (bill.CREDITS_USED + bill.CLOUD_SERVICES_ADJUSTMENT).round(4)
    bill = bill[["USAGE_DATE", "SERVICE_TYPE", "COMPUTE_CREDITS", "CLOUD_SERVICES_CREDITS", "CREDITS_USED",
                 "CLOUD_SERVICES_ADJUSTMENT", "CREDITS_BILLED"]]
    cat["VW_BILLED_VS_USED"] = bill

    # Query-attributed compute per user: (compute - idle) split by who used each warehouse.
    occupancy = {
        "ANALYTICS_WH": [("PRIYA.NAIR", .38), ("MAYA.R", .30), ("RAHUL.P", .18), ("LOOKER_SVC", .14)],
        "ETL_WH": [("DBT_SVC", .55), ("FIVETRAN_SVC", .27), ("JAMES.CHEN", .18)],
        "BI_WH": [("TABLEAU_SVC", .64), ("SARAH.KIM", .36)],
        "DEV_WH": [("INTERN.ADA", .6), ("JAMES.CHEN", .4)],
        "ML_WH": [("CORTEX_APP", .7), ("PRIYA.NAIR", .3)],
    }
    ic = cat["VW_IDLE_COMPUTE"]
    u_rows = []
    for whn, people in occupancy.items():
        q = ic[ic.WAREHOUSE_NAME == whn]
        for user, share in people:
            cr = (q.QUERY_CREDITS.values * share * np.clip(noise(0.2, len(q)), 0.3, 2)).round(4)
            cnt = np.maximum(1, (cr * rng.uniform(40, 120))).astype(int)
            u_rows += [(user, d, int(cnt[i]), cr[i], round(cr[i] * 0.02, 4), round(cr[i] * 1.02, 4))
                       for i, d in enumerate(q.USAGE_DATE)]
    users = pd.DataFrame(u_rows, columns=["USER_NAME", "USAGE_DATE", "QUERY_COUNT", "COMPUTE_CREDITS", "QAS_CREDITS", "TOTAL_CREDITS"])
    cat["VW_USER_COSTS"] = users.groupby(["USER_NAME", "USAGE_DATE"], as_index=False).sum()

    tags = {"ANALYTICS_WH": ("Analytics", "commerce-kpi", "prod"), "ETL_WH": ("Data platform", "dbt-core", "prod"),
            "BI_WH": ("Finance BI", "exec-dashboards", "prod"), "ML_WH": ("Data science", "ranking", "prod"),
            "DEV_WH": ("UNTAGGED", "UNTAGGED", "dev")}
    cb = wh[["USAGE_DATE", "WAREHOUSE_NAME", "CREDITS_USED"]].copy()
    for i, c in enumerate(["COST_CENTER", "PROJECT", "ENVIRONMENT"]):
        cb[c] = cb.WAREHOUSE_NAME.map(lambda w: tags[w][i])
    cat["VW_CHARGEBACK"] = cb[["USAGE_DATE", "WAREHOUSE_NAME", "COST_CENTER", "PROJECT", "ENVIRONMENT", "CREDITS_USED"]]

    # Efficiency, sizing and load advisors (fixed windows in the live views).
    cat["VW_WASTE_SCORE"] = pd.DataFrame([
        ("ANALYTICS_WH", 52100, 0, 64.0, 21.0, 38.0, 7.5, 13.0), ("ETL_WH", 18400, 0, 82.0, 12.0, 15.0, 2.1, 3.0),
        ("BI_WH", 61200, 0, 55.0, 26.0, 31.0, 0.4, 7.0), ("DEV_WH", 640, 0, 13.0, 44.0, 22.0, 1.1, 0.0),
        ("ML_WH", 4100, 0, 47.0, 23.0, 17.0, 3.4, 2.0)],
        columns=["WAREHOUSE_NAME", "TOTAL_QUERIES", "CREDITS_14D", "UTILIZATION_PCT", "CACHE_MISS_PCT",
                 "FULL_SCAN_PCT", "SPILL_PCT", "QUEUE_PCT"])
    w14 = wh[wh.USAGE_DATE > pd.Timestamp(end) - pd.Timedelta(days=14)].groupby("WAREHOUSE_NAME").CREDITS_USED.sum()
    ws = cat["VW_WASTE_SCORE"]
    ws["CREDITS_14D"] = ws.WAREHOUSE_NAME.map(w14).round(2)
    ws["EFFICIENCY_SCORE"] = (100 - (ws.FULL_SCAN_PCT * .3 + ws.SPILL_PCT * .25 + ws.QUEUE_PCT * .2
                                     + (100 - ws.UTILIZATION_PCT) * .15 + ws.CACHE_MISS_PCT * .1)).clip(0).round(0)
    cat["VW_USER_WASTE_SCORE"] = pd.DataFrame(
        [(u, int(rng.integers(80, 4000)), round(float(rng.uniform(5, 45)), 1), round(float(rng.uniform(0, 8)), 1),
          round(float(rng.uniform(0, 6)), 1), round(float(rng.uniform(2, 60)), 2), 0)
         for u in ["PRIYA.NAIR", "MAYA.R", "RAHUL.P", "DBT_SVC", "TABLEAU_SVC", "SARAH.KIM", "INTERN.ADA", "JAMES.CHEN"]],
        columns=["USER_NAME", "TOTAL_QUERIES", "FULL_SCAN_PCT", "SPILL_PCT", "FAILURE_PCT", "CREDITS_USED", "EFFICIENCY_SCORE"])
    uw = cat["VW_USER_WASTE_SCORE"]
    uw["EFFICIENCY_SCORE"] = (100 - (uw.FULL_SCAN_PCT * .35 + uw.SPILL_PCT * .3 + uw.FAILURE_PCT * .35)).clip(0).round(0)
    cat["VW_WAREHOUSE_SIZING"] = pd.DataFrame([
        ("ANALYTICS_WH", 52100, 6.8, 88.0, 0.12, 13.0, "UPSIZE + MULTI-CLUSTER: Remote spilling & high queueing"),
        ("ETL_WH", 18400, 12.5, 41.0, 0.0, 3.0, "OK"),
        ("BI_WH", 61200, 2.1, 9.0, 0.0, 7.0, "OK"),
        ("DEV_WH", 64, 0.7, 2.4, 0.0, 0.0, "DOWNSIZE / REDUCE AUTO-SUSPEND: Light usage"),
        ("ML_WH", 4100, 9.4, 28.0, 0.0, 2.0, "OK")],
        columns=["WAREHOUSE_NAME", "TOTAL_QUERIES", "AVG_DURATION_SEC", "P95_DURATION_SEC", "REMOTE_SPILL_TB", "PCT_QUEUED", "RECOMMENDATION"])
    cat["VW_WAREHOUSE_SIZING_BASELINE"] = pd.DataFrame(
        [(w, s[0], 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 30, 0.0) for w, s in wh_spec.items()],
        columns=["WAREHOUSE_NAME", "WAREHOUSE_SIZE", "TOTAL_QUERIES", "AVG_DURATION_SEC", "P50_DURATION_SEC", "P95_DURATION_SEC",
                 "LOCAL_SPILL_GB", "REMOTE_SPILL_GB", "PCT_QUEUED", "CLOUD_CREDITS", "ACTIVE_DAYS", "CREDITS_PER_DAY"])
    cat["VW_ACTIVE_RESOURCES"] = pd.DataFrame([
        ("ANALYTICS_WH", "WAREHOUSE", 160.2, 12100, pd.Timestamp(end) + pd.Timedelta(hours=18), pd.Timestamp(end) + pd.Timedelta(hours=17.9), 6, "ACTIVE"),
        ("ETL_WH", "WAREHOUSE", 98.1, 4300, pd.Timestamp(end) + pd.Timedelta(hours=22), pd.Timestamp(end) + pd.Timedelta(hours=21.5), 2, "ACTIVE"),
        ("BI_WH", "WAREHOUSE", 51.4, 14200, pd.Timestamp(end) + pd.Timedelta(hours=19), pd.Timestamp(end) + pd.Timedelta(hours=18.6), 5, "ACTIVE"),
        ("DEV_WH", "WAREHOUSE", 36.2, 0, pd.Timestamp(end) + pd.Timedelta(hours=23), pd.NaT, 1, "UNUSED - Candidate for suspension"),
        ("ML_WH", "WAREHOUSE", 31.0, 950, pd.Timestamp(end) + pd.Timedelta(hours=12), pd.Timestamp(end) + pd.Timedelta(hours=11.8), 12, "ACTIVE")],
        columns=["RESOURCE_NAME", "RESOURCE_TYPE", "CREDITS_7D", "QUERIES_7D", "LAST_USED", "LAST_QUERY_TIME", "HOURS_SINCE_LAST_USE", "STATUS_RECOMMENDATION"])
    peak = []
    for w, (size, base, wkd, growth, idle_share) in wh_spec.items():
        for dow in range(7):
            for h in range(24):
                busy = (1.0 if 8 <= h <= 18 else 0.25) * (wkd if dow in (0, 6) else 1.0)
                if w == "ETL_WH":
                    busy = 1.0 if h in (1, 2, 3, 4, 13) else 0.15
                if w == "DEV_WH":
                    busy = 0.8
                avg = base / 24 * busy * 2.2 * float(rng.uniform(.8, 1.2))
                peak.append((w, h, dow, round(avg, 4), round(avg * 1.8, 4), 4))
    cat["VW_PEAK_HOURS"] = pd.DataFrame(peak, columns=["WAREHOUSE_NAME", "HOUR_OF_DAY", "DAY_OF_WEEK", "AVG_CREDITS", "PEAK_CREDITS", "SAMPLE_COUNT"])
    ev = []
    for d in days[-120:]:
        for w, r in (("DEV_WH", 22), ("ANALYTICS_WH", 9), ("ETL_WH", 5), ("BI_WH", 7), ("ML_WH", 3)):
            c = int(max(0, rng.normal(r, r * .2)))
            ev += [(d, w, "RESUME_WAREHOUSE", "WAREHOUSE_RESUMED", c), (d, w, "SUSPEND_WAREHOUSE", "AUTO_SUSPEND", max(0, c - 1))]
    cat["VW_WAREHOUSE_EVENTS"] = pd.DataFrame(ev, columns=["USAGE_DATE", "WAREHOUSE_NAME", "EVENT_NAME", "EVENT_REASON", "EVENT_COUNT"])
    cont = []
    for d in days[-30:]:
        for w, run, ql, blk in (("ANALYTICS_WH", 2.4, .32, .0), ("ETL_WH", 1.1, .03, .09), ("BI_WH", 1.6, .08, 0),
                                ("DEV_WH", .05, 0, 0), ("ML_WH", .6, .01, 0)):
            r_, q_, b_ = run * float(rng.uniform(.8, 1.2)), ql * float(rng.uniform(.7, 1.3)), blk * float(rng.uniform(.5, 1.5))
            rec = ("DO NOT upsize warehouse — queries are blocked on transaction locks, not compute" if b_ > .05 else
                   "DO scale out (Multi-Cluster) — high concurrency queue" if q_ > .2 else
                   "DO reduce auto-suspend or consolidate workloads — low active concurrency" if r_ < .15 else
                   "OK — balanced concurrency load")
            cont.append((w, d, round(r_, 3), round(q_, 3), 0.0, round(b_, 3), rec))
    cat["VW_WAREHOUSE_CONTENTION_ADVISOR"] = pd.DataFrame(cont, columns=[
        "WAREHOUSE_NAME", "USAGE_DATE", "AVG_RUNNING_QUERIES", "AVG_QUEUED_LOAD", "AVG_QUEUED_PROVISIONING", "AVG_BLOCKED_ON_LOCKS", "ACTION_RECOMMENDATION"])

    # Queries
    qrows, perf = [], []
    vol = {"ANALYTICS_WH": 3700, "ETL_WH": 1300, "BI_WH": 4400, "DEV_WH": 6, "ML_WH": 300}
    for d in days[-365:]:
        wk = d.weekday() >= 5
        for w, v in vol.items():
            tq = int(max(1, v * (0.35 if wk else 1) * rng.uniform(.8, 1.2)))
            qq = int(tq * {"ANALYTICS_WH": .13, "BI_WH": .07}.get(w, .02) * rng.uniform(.6, 1.4))
            qrows.append((d, w, tq, qq, round(qq / tq * 100, 1), round(float(rng.uniform(.1, 2.5)) if qq else 0, 2),
                          round(float(rng.uniform(5, 60)) if qq else 0, 2), round(float(rng.uniform(0, .6)), 2)))
            for u, share in occupancy[w]:
                uq = int(tq * share)
                perf.append((d, w, u, uq, round(float(rng.uniform(1, 14)), 2), round(float(rng.uniform(30, 900)), 1),
                             round(uq * float(rng.uniform(.05, .4)), 2), round(float(rng.uniform(0, 3)) if w == "ANALYTICS_WH" else 0, 2),
                             int(uq * float(rng.uniform(0, .02)))))
    cat["VW_QUEUE_TIMES"] = pd.DataFrame(qrows, columns=["QUERY_DATE", "WAREHOUSE_NAME", "TOTAL_QUERIES", "QUEUED_QUERIES", "QUEUE_PCT",
                                                         "AVG_QUEUE_SEC", "MAX_QUEUE_SEC", "AVG_PROVISIONING_SEC"])
    cat["VW_QUERY_PERFORMANCE"] = pd.DataFrame(perf, columns=["QUERY_DATE", "WAREHOUSE_NAME", "USER_NAME", "TOTAL_QUERIES", "AVG_DURATION_SEC",
                                                              "MAX_DURATION_SEC", "TOTAL_GB_SCANNED", "TOTAL_GB_SPILLED", "FAILED_QUERIES"])
    snippets = [
        ("PRIYA.NAIR", "ANALYTICS_WH", "LARGE", "SELECT * FROM fact_orders o JOIN dim_customer c ON o.cust_id = c.id WHERE o.ds >= '2024-01-01'"),
        ("DBT_SVC", "ETL_WH", "MEDIUM", "INSERT INTO analytics.fct_sessions SELECT * FROM staging.sessions_raw"),
        ("TABLEAU_SVC", "BI_WH", "SMALL", "SELECT date_trunc('day', event_ts), count(*) FROM events GROUP BY 1"),
        ("MAYA.R", "ANALYTICS_WH", "LARGE", "SELECT date_trunc('week', order_ts), sum(gmv) FROM fact_orders GROUP BY 1"),
        ("CORTEX_APP", "ML_WH", "MEDIUM", "SELECT snowflake.cortex.complete('llama3.1-70b', prompt) FROM review_batch"),
        ("JAMES.CHEN", "ANALYTICS_WH", "LARGE", "WITH t AS (SELECT * FROM orders) SELECT * FROM t t1 JOIN t t2 ON t1.id = t2.parent_id"),
        ("RAHUL.P", "ANALYTICS_WH", "LARGE", "SELECT region_id, sum(amount) FROM fact_payments GROUP BY 1 ORDER BY 2 DESC"),
    ]
    top = []
    for k in range(60):
        u, w, size, sql = snippets[k % len(snippets)]
        d = days[-1 - int(rng.integers(0, 120))]
        el = float(rng.gamma(2.0, 90))
        mult = {"X-SMALL": 1, "SMALL": 2, "MEDIUM": 4, "LARGE": 8}[size]
        top.append((d, u, w, size, "SELECT" if sql.startswith(("SELECT", "WITH")) else "INSERT", "SUCCESS", sql,
                    round(el, 2), round(el * float(rng.uniform(.1, .9)), 3), round(el / 3600 * mult, 6), f"01b{k:05d}-0000-demo"))
    cat["VW_TOP_EXPENSIVE_QUERIES"] = pd.DataFrame(top, columns=["QUERY_DATE", "USER_NAME", "WAREHOUSE_NAME", "WAREHOUSE_SIZE", "QUERY_TYPE",
                                                                 "EXECUTION_STATUS", "QUERY_SNIPPET", "ELAPSED_SECONDS", "GB_SCANNED", "ESTIMATED_CREDITS", "QUERY_ID"])
    cat["VW_EXPENSIVE_QUERY_PATTERNS"] = pd.DataFrame([
        ("a91c7e2f", "BI_WH", "TABLEAU_SVC", 5520, 41.2, 0.0075, "01b00001-demo"),
        ("b33f0991", "ETL_WH", "DBT_SVC", 1260, 33.9, 0.0269, "01b00002-demo"),
        ("c17a2b04", "ANALYTICS_WH", "PRIYA.NAIR", 198, 21.4, 0.1081, "01b00003-demo"),
        ("d80b5511", "BI_WH", "SARAH.KIM", 720, 7.6, 0.0106, "01b00004-demo")],
        columns=["QUERY_PARAMETERIZED_HASH", "WAREHOUSE_NAME", "SAMPLE_USER", "EXECUTION_COUNT", "TOTAL_CREDITS", "AVG_CREDITS_PER_EXEC", "EXAMPLE_QUERY_ID"])
    cat["VW_DUPLICATE_QUERIES"] = pd.DataFrame([
        ("a91c7e2f", "BI_WH", 1288, 1, 9.6, 0.0075, pd.Timestamp(end) - pd.Timedelta(days=6), pd.Timestamp(end)),
        ("d80b5511", "BI_WH", 168, 3, 1.8, 0.0107, pd.Timestamp(end) - pd.Timedelta(days=6), pd.Timestamp(end))],
        columns=["QUERY_PARAMETERIZED_HASH", "WAREHOUSE_NAME", "EXECUTION_COUNT", "UNIQUE_USERS", "TOTAL_CREDITS_WASTED",
                 "AVG_CREDITS_PER_EXEC", "FIRST_SEEN", "LAST_SEEN"])
    fails = []
    for d in days[-120:]:
        if rng.random() < .35:
            fails.append((d, "RAHUL.P", "ANALYTICS_WH", "000904", "SQL compilation error: invalid identifier 'REGION_ID'", int(rng.integers(1, 9)), round(float(rng.uniform(2, 40)), 1)))
        if rng.random() < .12:
            fails.append((d, "DBT_SVC", "ETL_WH", "000630", "Statement reached its statement or warehouse timeout of 3,600 second(s)", 1, 3600.0))
    cat["VW_FAILED_QUERIES"] = pd.DataFrame(fails, columns=["QUERY_DATE", "USER_NAME", "WAREHOUSE_NAME", "ERROR_CODE", "ERROR_MESSAGE",
                                                            "FAILURE_COUNT", "WASTED_TIME_SEC"])
    scans = [(days[-1 - int(rng.integers(0, 90))], w, u, f"01c{k:05d}-demo", "SELECT", round(float(rng.uniform(30, 600)), 1),
              round(float(rng.uniform(5, 220)), 2), int(rng.integers(900, 48000)), 0, 0.0)
             for k, (u, w, _, _) in enumerate(snippets * 4)]
    sc = pd.DataFrame(scans, columns=["QUERY_DATE", "WAREHOUSE_NAME", "USER_NAME", "QUERY_ID", "QUERY_TYPE", "DURATION_SEC",
                                      "SCANNED_GB", "PARTITIONS_SCANNED", "PARTITIONS_TOTAL", "PARTITION_SCAN_PCT"])
    sc["PARTITIONS_TOTAL"] = (sc.PARTITIONS_SCANNED / rng.uniform(.9, 1, len(sc))).astype(int)
    sc["PARTITION_SCAN_PCT"] = (sc.PARTITIONS_SCANNED / sc.PARTITIONS_TOTAL * 100).round(1)
    cat["VW_FULL_TABLE_SCANS"] = sc
    sp = sc.head(10).copy()
    sp.insert(6, "LOCAL_SPILL_GB", np.round(rng.uniform(1, 30, len(sp)), 2))
    sp.insert(7, "REMOTE_SPILL_GB", np.round(np.where(sp.WAREHOUSE_NAME == "ANALYTICS_WH", rng.uniform(0.5, 14, len(sp)), 0), 2))
    cat["VW_SPILLING_QUERIES"] = sp
    ins = []
    for d in days[-60:]:
        for w, typ, opp, c in (("ANALYTICS_WH", "QUERY_INSIGHT_NO_FILTER_ON_TOP_OF_TABLE_SCAN", True, 6),
                               ("BI_WH", "QUERY_INSIGHT_UNSELECTIVE_FILTER", True, 4),
                               ("ANALYTICS_WH", "QUERY_INSIGHT_REMOTE_SPILLING", True, 2),
                               ("ETL_WH", "QUERY_INSIGHT_FILTER_WITH_CLUSTERING_KEY", False, 3)):
            k = int(rng.poisson(c))
            if k:
                ins.append((d, w, typ, opp, k, k, round(float(rng.uniform(4, 120)), 1)))
    cat["VW_QUERY_INSIGHTS"] = pd.DataFrame(ins, columns=["USAGE_DATE", "WAREHOUSE_NAME", "INSIGHT_TYPE_ID", "IS_OPPORTUNITY",
                                                          "INSIGHT_COUNT", "QUERIES_FLAGGED", "AVG_ELAPSED_SEC"])
    cat["VW_PRUNING_AND_OPTIMA_ADVISOR"] = pd.DataFrame([
        ("ECOMMERCE_DB", "MART", "FACT_ORDERS", "ORDER_DATE", "FILTER", 4200, 148000, 12000, 0, 7.5, False, False,
         "DO enable Search Optimization or cluster on ORDER_DATE"),
        ("ANALYTICS_DB", "EVENTS", "EVENTS", "EVENT_TS", "FILTER", 2600, 52000, 9100, 0, 14.9, False, False,
         "DO consider clustering key on EVENT_TS or adding filter predicates"),
        ("ECOMMERCE_DB", "MART", "DIM_CUSTOMER", "CUSTOMER_ID", "JOIN", 3100, 400, 5200, 3800, 92.9, True, True,
         "DO NOT manually cluster/index — Snowflake Optima is already optimizing this table")],
        columns=["DATABASE_NAME", "SCHEMA_NAME", "TABLE_NAME", "COLUMN_NAME", "ACCESS_TYPE", "TOTAL_QUERIES", "PARTITIONS_SCANNED",
                 "PARTITIONS_PRUNED", "OPTIMA_PARTITIONS_PRUNED", "PRUNE_EFFICIENCY_PCT", "OPTIMA_INDEXING_APPLIED",
                 "OPTIMA_CLUSTERING_APPLIED", "ACTION_RECOMMENDATION"])

    # Storage and serverless
    st_rows = []
    for i, d in enumerate(days):
        for db, base, g in (("ECOMMERCE_DB", 820, .6), ("ANALYTICS_DB", 410, .4), ("RAW_DB", 260, 1.9), ("ML_DB", 95, .3)):
            act = base + g * i
            fs = act * (.22 if db == "RAW_DB" else .08)
            st_rows.append((db, d, round(act, 1), round(fs, 1), 0.0, round(act + fs, 1)))
    cat["VW_STORAGE_DAILY"] = pd.DataFrame(st_rows, columns=["DATABASE_NAME", "USAGE_DATE", "DATABASE_GB", "FAILSAFE_GB", "HYBRID_TABLE_GB", "TOTAL_GB"])
    cat["VW_TABLE_STORAGE"] = pd.DataFrame([
        ("ECOMMERCE_DB", "MART", "FACT_ORDERS", 420.0, 38.0, 18.4, 6.2, 482.6, False),
        ("ANALYTICS_DB", "EVENTS", "EVENTS", 188.0, 92.0, 41.0, 0.0, 321.0, False),
        ("RAW_DB", "ARCHIVE", "FACT_ARCHIVE_2023", 214.0, 8.0, 96.0, 0.0, 318.0, False),
        ("RAW_DB", "STAGING", "STG_TMP_EXPORT", 46.4, 2.1, 22.0, 0.0, 70.5, False),
        ("ML_DB", "FEATURES", "ML_FEATURES_V1", 11.2, 3.0, 9.4, 14.0, 37.6, False),
        ("ANALYTICS_DB", "LEGACY", "LEGACY_SESSIONS", 64.8, 1.2, 28.0, 0.0, 94.0, False),
        ("ECOMMERCE_DB", "MART", "DIM_CUSTOMER", 12.6, 1.1, 0.8, 0.4, 14.9, False)],
        columns=["DATABASE_NAME", "SCHEMA_NAME", "TABLE_NAME", "ACTIVE_GB", "TIME_TRAVEL_GB", "FAILSAFE_GB", "CLONE_GB", "TOTAL_GB", "IS_DROPPED"])
    cat["VW_UNUSED_OBJECTS"] = pd.DataFrame([
        ("RAW_DB.ARCHIVE.FACT_ARCHIVE_2023", "RAW_DB", 318.0, 96.0, pd.NaT, 0, 0, 311),
        ("ANALYTICS_DB.LEGACY.LEGACY_SESSIONS", "ANALYTICS_DB", 94.0, 28.0, pd.Timestamp(end) - pd.Timedelta(days=191), 0, 0, 191),
        ("RAW_DB.STAGING.STG_TMP_EXPORT", "RAW_DB", 70.5, 22.0, pd.NaT, 0, 0, 140),
        ("ML_DB.FEATURES.ML_FEATURES_V1", "ML_DB", 37.6, 9.4, pd.Timestamp(end) - pd.Timedelta(days=114), 0, 0, 114)],
        columns=["OBJECT_NAME", "DATABASE_NAME", "TOTAL_GB", "FAILSAFE_GB", "LAST_ACCESSED", "QUERIES_90D", "USERS_90D", "DAYS_SINCE_ACCESS"])

    def split(series, names, shares, cols_extra):
        rows = []
        for i, d in enumerate(days):
            for nm, sh in zip(names, shares):
                rows.append((nm, d, round(series[i] * sh, 4), *cols_extra(series[i] * sh)))
        return rows
    p = split(svc_series["PIPE"], ["RAW.EVENTS_PIPE", "RAW.ORDERS_PIPE", "RAW.CLICKSTREAM_PIPE"], [.55, .25, .2],
              lambda c: (round(c * 9.5, 2), int(c * 3200)))
    cat["VW_SNOWPIPE_COSTS"] = pd.DataFrame(p, columns=["PIPE_NAME", "USAGE_DATE", "TOTAL_CREDITS", "GB_INSERTED", "FILES_INSERTED"])
    c = split(svc_series["AUTO_CLUSTERING"], ["FACT_ORDERS", "EVENTS"], [.68, .32], lambda c: (round(c * 40, 2),))
    cdf = pd.DataFrame(c, columns=["TABLE_NAME", "USAGE_DATE", "CLUSTERING_CREDITS", "GB_RECLUSTERED"])
    cdf.insert(0, "SCHEMA_NAME", cdf.TABLE_NAME.map({"FACT_ORDERS": "MART", "EVENTS": "EVENTS"}))
    cdf.insert(0, "DATABASE_NAME", cdf.TABLE_NAME.map({"FACT_ORDERS": "ECOMMERCE_DB", "EVENTS": "ANALYTICS_DB"}))
    cat["VW_CLUSTERING_COSTS"] = cdf
    m = split(svc_series["MATERIALIZED_VIEW"], ["MV_DAILY_REVENUE", "MV_SESSION_ROLLUP"], [.66, .34], lambda c: ())
    mdf = pd.DataFrame(m, columns=["TABLE_NAME", "USAGE_DATE", "MV_CREDITS"])
    mdf.insert(0, "SCHEMA_NAME", "MART")
    mdf.insert(0, "DATABASE_NAME", "ECOMMERCE_DB")
    cat["VW_MATERIALIZED_VIEW_COSTS"] = mdf
    s = split(svc_series["SEARCH_OPTIMIZATION"], ["DIM_CUSTOMER"], [1.0], lambda c: ())
    sdf = pd.DataFrame(s, columns=["TABLE_NAME", "USAGE_DATE", "SEARCH_OPT_CREDITS"])
    sdf.insert(0, "SCHEMA_NAME", "MART")
    sdf.insert(0, "DATABASE_NAME", "ECOMMERCE_DB")
    cat["VW_SEARCH_OPTIMIZATION_COSTS"] = sdf
    tk = split(svc_series["SERVERLESS_TASK"], ["DBT_RUN_DAILY", "MERGE_DIM_CUSTOMER", "SYNC_LEGACY_ORDERS"], [.62, .2, .18], lambda c: ())
    tdf = pd.DataFrame(tk, columns=["TASK_NAME", "USAGE_DATE", "CREDITS_USED"])
    tdf.insert(1, "SCHEMA_NAME", "PIPELINES")
    tdf.insert(1, "DATABASE_NAME", "ECOMMERCE_DB")
    cat["VW_SERVERLESS_TASKS"] = tdf[["USAGE_DATE", "DATABASE_NAME", "SCHEMA_NAME", "TASK_NAME", "CREDITS_USED"]]
    cat["VW_TASK_HEALTH"] = pd.DataFrame([
        ("ECOMMERCE_DB", "PIPELINES", "DBT_RUN_DAILY", "SUCCEEDED", 14, 940.0, pd.Timestamp(end) + pd.Timedelta(hours=6), pd.NaT),
        ("ECOMMERCE_DB", "PIPELINES", "MERGE_DIM_CUSTOMER", "SUCCEEDED", 42, 88.0, pd.Timestamp(end) + pd.Timedelta(hours=8), pd.NaT),
        ("ECOMMERCE_DB", "PIPELINES", "SYNC_LEGACY_ORDERS", "FAILED", 14, 12.0, pd.Timestamp(end) + pd.Timedelta(hours=5), pd.Timestamp(end) + pd.Timedelta(hours=5)),
        ("ECOMMERCE_DB", "PIPELINES", "SYNC_LEGACY_ORDERS", "SUCCEEDED", 0, 12.0, pd.Timestamp(end) + pd.Timedelta(hours=5), pd.NaT)],
        columns=["DATABASE_NAME", "SCHEMA_NAME", "TASK_NAME", "STATE", "RUNS_14D", "AVG_RUNTIME_SEC", "LAST_SCHEDULED", "LAST_FAILED"])
    hid = []
    for i, d in enumerate(days):
        hid += [(d, "DATA_QUALITY_MONITORING", "FACT_ORDERS", round(0.3 * float(rng.uniform(.7, 1.3)), 4)),
                (d, "NATIVE_APP", "COST_OPTIMIZER_APP", round(0.2 * float(rng.uniform(.7, 1.3)), 4)),
                (d, "NOTEBOOK_CONTAINER_RUNTIME", "CHURN_MODEL_NB", round(0.15 * float(rng.uniform(0, 2)), 4))]
    cat["VW_HIDDEN_WORKLOAD_COSTS"] = pd.DataFrame(hid, columns=["USAGE_DATE", "WORKLOAD_CATEGORY", "OBJECT_NAME", "CREDITS_USED"])
    spcs_v = svc_series["SNOWPARK_CONTAINER_SERVICES"]
    sp_rows = []
    for i, d in enumerate(days):
        for pool, wl, sh in (("ML_INFER_POOL", "ranking-svc", .7), ("SYSTEM_COMPUTE_POOL_CPU", "STREAMLIT / NOTEBOOK", .3)):
            cr = round(spcs_v[i] * sh, 4)
            sp_rows.append((pool, wl, d, cr, 24, round(cr / 24, 4)))
    spcs = pd.DataFrame(sp_rows, columns=["COMPUTE_POOL_NAME", "WORKLOAD_NAME", "USAGE_DATE", "DAILY_CREDITS", "ACTIVE_HOURS", "CREDITS_PER_HOUR"])
    g = spcs.groupby(["COMPUTE_POOL_NAME", "WORKLOAD_NAME"])
    spcs["LIFETIME_CREDITS"] = g.DAILY_CREDITS.transform("sum").round(2)
    spcs["LIFETIME_HOURS"] = g.ACTIVE_HOURS.transform("sum")
    spcs["ACTIVE_DAYS"] = g.USAGE_DATE.transform("count")
    spcs["AVG_DAILY_CREDITS"] = (spcs.LIFETIME_CREDITS / spcs.ACTIVE_DAYS).round(3)
    spcs["LAST_ACTIVE_DATE"] = g.USAGE_DATE.transform("max")
    spcs["PROJECTED_MONTHLY_CREDITS"] = (spcs.AVG_DAILY_CREDITS * 30).round(2)
    cat["VW_SPCS_SERVICE_COSTS"] = spcs
    cat["VW_DATA_TRANSFER"] = pd.DataFrame(
        [(d, "AWS", "us-west-2", "AWS", "us-east-1", "REPLICATION", int(rng.integers(1, 5)), round(float(rng.uniform(2, 12)), 2)) for d in days[::3]],
        columns=["TRANSFER_DATE", "SOURCE_CLOUD", "SOURCE_REGION", "TARGET_CLOUD", "TARGET_REGION", "TRANSFER_TYPE", "TRANSFER_COUNT", "GB_TRANSFERRED"])

    # AI / Cortex
    ai_rows = [(d, svc_name, svc_series[svc_name][i], svc_series[svc_name][i], svc_series[svc_name][i], 0.0)
               for svc_name in ("AI_FUNCTIONS", "CORTEX_CODE_SNOWSIGHT", "CORTEX_SEARCH", "CORTEX_AGENTS", "SNOWPARK_CONTAINER_SERVICES")
               for i, d in enumerate(days)]
    cat["VW_CORTEX_AI_USAGE"] = pd.DataFrame(ai_rows, columns=["USAGE_DATE", "SERVICE_TYPE", "CREDITS_USED", "CREDITS_BILLED",
                                                               "COMPUTE_CREDITS", "CLOUD_SERVICES_CREDITS"])
    models = [("COMPLETE", "llama3.1-70b", .42, 1.21), ("COMPLETE", "claude-sonnet-4-5", .24, 3.3), ("EMBED_TEXT_768", "e5-base-v2", .14, .03),
              ("AI_CLASSIFY", "N/A", .1, .5), ("TRANSLATE", "N/A", .06, .33), ("SENTIMENT", "N/A", .04, .08)]
    mrows = []
    fn = svc_series["AI_FUNCTIONS"]
    for i, d in enumerate(days):
        for f_, mdl, sh, cr_per_m in models:
            cr = fn[i] * sh
            tok = cr / cr_per_m * 1e6
            inv = max(1, int(tok / float(rng.uniform(900, 2400))))
            mrows.append((d, f_, mdl, inv, int(tok * .74), int(tok * .26), 0, int(tok), round(cr, 6),
                          round(cr / inv, 8), int(tok / inv)))
    cat["VW_CORTEX_MODEL_USAGE"] = pd.DataFrame(mrows, columns=["USAGE_DATE", "FUNCTION_NAME", "MODEL_NAME", "INVOCATIONS", "TOTAL_INPUT_TOKENS",
                                                                "TOTAL_OUTPUT_TOKENS", "TOTAL_BULK_TOKENS", "TOTAL_TOKENS", "TOTAL_CREDITS",
                                                                "AVG_CREDITS_PER_CALL", "AVG_TOKENS_PER_CALL"])
    owners = [("MAYA.R", "CoCo in Snowsight", "CORTEX_CODE_SNOWSIGHT", .34), ("PRIYA.NAIR", "CoCo in Snowsight", "CORTEX_CODE_SNOWSIGHT", .28),
              ("INTERN.ADA", "CoCo in Snowsight", "CORTEX_CODE_SNOWSIGHT", .22), ("JAMES.CHEN", "CoCo in Snowsight", "CORTEX_CODE_SNOWSIGHT", .16),
              ("CORTEX_APP", "Cortex SQL functions", "AI_FUNCTIONS", .62), ("PRIYA.NAIR", "Cortex SQL functions", "AI_FUNCTIONS", .38),
              ("SARAH.KIM", "Cortex Agents", "CORTEX_AGENTS", .55), ("MAYA.R", "Cortex Agents", "CORTEX_AGENTS", .45)]
    arows = []
    for i, d in enumerate(days):
        for u, surf, src, sh in owners:
            cr = round(svc_series[src][i] * sh * float(rng.uniform(.8, 1.2)), 5)
            arows.append((d, u, surf, max(1, int(cr * float(rng.uniform(30, 80)))), cr, float(int(cr * 410000))))
    cat["VW_AI_USER_ATTRIBUTION"] = pd.DataFrame(arows, columns=["USAGE_DATE", "USER_NAME", "SURFACE", "REQUESTS", "CREDITS", "TOKENS"])

    # Plan: anomalies and velocity, computed the same way as the live views.
    an = []
    for w_name, gdf in wh.groupby("WAREHOUSE_NAME"):
        gdf = gdf.sort_values("USAGE_DATE")
        prior = gdf.CREDITS_USED.shift(1)
        mu = prior.rolling(14, min_periods=7).mean()
        sd = prior.rolling(14, min_periods=7).std()
        z = (gdf.CREDITS_USED - mu) / sd.replace(0, np.nan)
        flag = np.where(z > 2, "SPIKE", np.where(z < -2, "DROP", "NORMAL"))
        an.append(pd.DataFrame({"WAREHOUSE_NAME": w_name, "USAGE_DATE": gdf.USAGE_DATE, "DAILY_CREDITS": gdf.CREDITS_USED,
                                "AVG_14D": mu.round(3), "STDDEV_14D": sd.round(3), "Z_SCORE": z.round(2), "ANOMALY_FLAG": flag}))
    cat["VW_COST_ANOMALIES"] = pd.concat(an, ignore_index=True)
    vel = []
    for s_name, gdf in svc.groupby("SERVICE_TYPE"):
        gdf = gdf.sort_values("USAGE_DATE")
        prior7 = gdf.TOTAL_CREDITS.shift(1).rolling(7).mean()
        prior_wk = gdf.TOTAL_CREDITS.shift(8).rolling(7).mean()
        status = np.where((gdf.TOTAL_CREDITS > prior7 * 2) & (prior7 > 0), "SPIKE",
                          np.where((prior7 > prior_wk * 1.5) & (prior_wk > 0), "ACCELERATING",
                                   np.where((prior7 < prior_wk * .5) & (prior_wk > 0), "DECELERATING", "STABLE")))
        vel.append(pd.DataFrame({"USAGE_DATE": gdf.USAGE_DATE, "SERVICE_TYPE": s_name, "DAILY_CREDITS": gdf.TOTAL_CREDITS,
                                 "ROLLING_AVG_7D": prior7.round(3), "VELOCITY": (gdf.TOTAL_CREDITS - prior7).round(3),
                                 "ACCELERATION": (prior7 - prior_wk).round(3), "DRIFT_STATUS": status}))
    cat["VW_COST_VELOCITY"] = pd.concat(vel, ignore_index=True)
    mtd = float(svc[svc.USAGE_DATE >= pd.Timestamp(end).replace(day=1)].TOTAL_CREDITS.sum())
    cat["VW_GOVERNANCE_GUARDRAILS"] = pd.DataFrame([
        ("BUDGET", "ACCOUNT_ROOT_BUDGET", 2400.0, round(mtd, 2), round(mtd / 2400 * 100, 1), None, "OK — within monthly budget pace"),
        ("RESOURCE_MONITOR", "DEV_WH_MONITOR", 200.0, 61.4, 30.7, None, "DO NOT leave Resource Monitor notify-only — add SUSPEND threshold to stop runaway spend"),
        ("RESOURCE_MONITOR", "ETL_MONITOR", 900.0, 402.0, 44.7, 100.0, "OK — hard suspend configured at 100%")],
        columns=["GUARDRAIL_TYPE", "NAME", "CREDIT_QUOTA", "USED_CREDITS", "PCT_USED", "SUSPEND_AT_PCT", "ACTION_RECOMMENDATION"])

    # Access
    e = pd.Timestamp(end)
    people = [("PRIYA.NAIR", "PERSON", True, 0, "ANALYST", "ANALYTICS_WH", 2100), ("MAYA.R", "PERSON", True, 0, "ANALYST", "ANALYTICS_WH", 1600),
              ("RAHUL.P", "PERSON", True, 1, "ENGINEER", "ANALYTICS_WH", 900), ("JAMES.CHEN", "PERSON", True, 0, "ENGINEER", "ETL_WH", 700),
              ("SARAH.KIM", "PERSON", True, 2, "ANALYST", "BI_WH", 480), ("INTERN.ADA", "PERSON", False, 1, "DEV", "DEV_WH", 60),
              ("CONTRACTOR.LEE", "PERSON", False, 94, "ANALYST", "ANALYTICS_WH", 0), ("OLD.BI.ADMIN", "PERSON", False, 210, "SYSADMIN", "BI_WH", 0),
              ("NEW.HIRE.TOM", "PERSON", False, None, "ANALYST", "ANALYTICS_WH", 0),
              ("DBT_SVC", "SERVICE", False, 0, "TRANSFORMER", "ETL_WH", 9800), ("TABLEAU_SVC", "SERVICE", False, 0, "BI_READER", "BI_WH", 42000),
              ("FIVETRAN_SVC", "SERVICE", False, 0, "LOADER", "ETL_WH", 3100), ("LEGACY_ETL", "SERVICE", False, 320, "LOADER", "ETL_WH", 0)]
    idu, idp = [], []
    for u, typ, mfa, dsl, role, dwh, q in people:
        last = e - pd.Timedelta(days=dsl) if dsl is not None else pd.NaT
        status = ("NEVER_LOGGED_IN" if dsl is None else "DORMANT_90D+" if dsl > 90 else "INACTIVE_30D+" if dsl > 30 else "ACTIVE")
        created = e - pd.Timedelta(days=int(rng.integers(20, 1400)))
        idu.append((u, created, last, dsl, q, status))
        idp.append((u, typ, u == "LEGACY_ETL", mfa, False, created, last, dsl, role, dwh))
    cat["VW_IDLE_USERS"] = pd.DataFrame(idu, columns=["USER_NAME", "CREATED_ON", "LAST_SUCCESS_LOGIN", "DAYS_SINCE_LOGIN", "QUERIES_30D", "STATUS"])
    cat["VW_IDENTITY_POSTURE"] = pd.DataFrame(idp, columns=["USER_NAME", "USER_TYPE", "DISABLED", "HAS_MFA", "SNOWFLAKE_LOCK", "CREATED_ON",
                                                            "LAST_SUCCESS_LOGIN", "DAYS_SINCE_LOGIN", "DEFAULT_ROLE", "DEFAULT_WAREHOUSE"])
    lg, ses = [], []
    for d in days[-120:]:
        for u, typ, *_ in people[:6] + people[9:12]:
            if d.weekday() < 5 or typ == "SERVICE":
                n_ok = int(rng.integers(1, 6)) if typ == "PERSON" else int(rng.integers(20, 60))
                bad = int(rng.random() < .05)
                lg.append((u, d, n_ok + bad, n_ok, bad, int(rng.integers(1, 3))))
        if rng.random() < .3:
            lg.append(("CONTRACTOR.LEE", d, 6, 0, 6, 3))
        for u, app_, k in (("PRIYA.NAIR", "Snowsight", 6), ("MAYA.R", "Snowsight", 8), ("SARAH.KIM", "Snowsight", 4),
                           ("DBT_SVC", "dbt", 14), ("TABLEAU_SVC", "Tableau", 30), ("FIVETRAN_SVC", "Fivetran", 11),
                           ("CORTEX_APP", "Python connector", 5), ("JAMES.CHEN", "SnowSQL", 2)):
            ses.append((d, u, app_, int(max(1, rng.normal(k, k * .3)))))
    cat["VW_LOGIN_HISTORY"] = pd.DataFrame(lg, columns=["USER_NAME", "LOGIN_DATE", "LOGIN_COUNT", "SUCCESSFUL_LOGINS", "FAILED_LOGINS", "UNIQUE_IPS"])
    cat["VW_CLIENT_SESSIONS"] = pd.DataFrame(ses, columns=["USAGE_DATE", "USER_NAME", "CLIENT_APPLICATION", "SESSION_COUNT"])
    cat.update(_ai_layer_demo(rng, days, end, svc_series))
    return {k: _normalize(v) for k, v in cat.items()}


# =============================================================================
# Sample data for the AI spend view layer (VW_AI_APP_* and friends).
# Built from the same Cortex series as the older AI views, so totals agree.
# Story: a support agent loops 4 days ago, invoice extraction started 10 days
# ago, Cortex Code keeps growing, product search runs without a user.
# =============================================================================
AI_SPEND_VIEWS = {  # view -> date column (None = snapshot). Registered in VIEWS below.
    "VW_AI_APP_DAILY": "USAGE_DATE", "VW_AI_APP_MODEL_DAILY": "USAGE_DATE",
    "VW_AI_APP_TOP_QUERIES": "USAGE_DATE", "VW_AI_DAILY_ANOMALIES": "USAGE_DATE",
    "VW_AI_RECONCILIATION_DAILY": "USAGE_DATE", "VW_AI_NEW_AND_RISING_USERS": None,
    "VW_AI_MTD_FORECAST": None, "VW_AI_SOURCE_STATUS": None, "VW_AI_CORTEX_CODE_USERS": None,
    "VW_AI_REFRESH_LOG": None,
}
VIEWS.update(AI_SPEND_VIEWS)

AI_APP_COLS = ["USAGE_DATE", "AI_PRODUCT", "COST_CLASS", "SERVICE_TYPE", "SURFACE", "USER_NAME", "USER_TYPE",
               "DEPARTMENT", "USE_CASE", "USE_CASE_SOURCE", "BUSINESS_UNIT", "OBJECT_TYPE", "OBJECT_NAME",
               "MODEL_NAME", "IS_USER_ATTRIBUTED", "AI_CREDITS", "AI_USD", "ML_COMPUTE_CREDITS", "TOKENS",
               "REQUESTS", "PAGES", "QUERIES"]


def _ai_layer_demo(rng, days, end, svc_series):
    n = len(days)
    fn, code = svc_series["AI_FUNCTIONS"], svc_series["CORTEX_CODE_SNOWSIGHT"]
    search, agents = svc_series["CORTEX_SEARCH"], svc_series["CORTEX_AGENTS"]
    ramp = lambda start: np.clip((np.arange(n) - (n - start)) / 21.0, 0, 1)  # usage starts `start` days ago, ramps over 3 weeks

    # (product, class, service, surface, user, user_type, department, use case, source, object_type, object,
    #  model, series, share, starts_days_ago, tokens_per_credit, requests_per_credit, pages_per_credit)
    spec = [
        ("AI Functions", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "CORTEX_APP", "SERVICE", "Ecommerce", "Product review sentiment", "MAPPING_TABLE",
         None, None, "llama3.1-70b", fn, .30, 400, 826_000, 0, 0),
        ("AI Functions", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "CORTEX_APP", "SERVICE", "Ecommerce", "Catalog enrichment", "QUERY_TAG_JSON",
         None, None, "claude-sonnet-4-5", fn, .22, 400, 303_000, 0, 0),
        ("AI Functions", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "PRIYA.NAIR", "PERSON", "Data Science", "Support ticket triage", "MAPPING_TABLE",
         None, None, "llama3.1-8b", fn, .14, 260, 2_900_000, 0, 0),
        ("AI Functions", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "DBT_SVC", "SERVICE", "Data Engineering", "AI enrichment in dbt models", "MAPPING_TABLE",
         None, None, "snowflake-arctic-embed-l-v2.0", fn, .12, 400, 32_000_000, 0, 0),
        ("AI Functions", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "MAYA.R", "PERSON", "Analytics", "AI Functions - Analytics", "FALLBACK_PRODUCT_DEPARTMENT",
         None, None, "claude-sonnet-4-5", fn, .10, 400, 303_000, 0, 0),
        ("Document Processing", "AI_SERVICE", "AI_FUNCTIONS", "SQL", "AP_AUTOMATION_SVC", "SERVICE", "Finance", "Invoice extraction", "MAPPING_TABLE",
         None, None, "arctic-extract", fn, .45, 10, 0, 0, 95),
        ("Cortex Agents", "AI_SERVICE", "CORTEX_AGENTS", "Agent API", "SARAH.KIM", "PERSON", "Sales", "Sales copilot agent", "MAPPING_TABLE",
         "AGENT", "SALES_ASSISTANT", "claude-sonnet-4-5", agents, .42, 150, 280_000, 22, 0),
        ("Cortex Agents", "AI_SERVICE", "CORTEX_AGENTS", "Agent API", "MAYA.R", "PERSON", "Support", "Agent: SUPPORT_COPILOT", "OBJECT",
         "AGENT", "SUPPORT_COPILOT", "claude-sonnet-4-5", agents, .38, 120, 280_000, 18, 0),
        ("Snowflake Intelligence / CoWork", "AI_SERVICE", "SNOWFLAKE_COWORK", "Snowflake Intelligence", "CFO.OFFICE", "PERSON", "Finance",
         "Revenue Q&A", "MAPPING_TABLE", "AGENT", "REVENUE_ANALYST", "claude-sonnet-4-5", agents, .35, 130, 260_000, 15, 0),
        ("Snowflake Intelligence / CoWork", "AI_SERVICE", "SNOWFLAKE_COWORK", "Snowflake Intelligence", "SARAH.KIM", "PERSON", "Sales",
         "Revenue Q&A", "MAPPING_TABLE", "AGENT", "REVENUE_ANALYST", "claude-sonnet-4-5", agents, .18, 130, 260_000, 15, 0),
        ("Cortex Analyst", "AI_SERVICE", "CORTEX_ANALYST", "REST API", "SALES_APP_SVC", "SERVICE", "Sales", "Sales copilot agent", "MAPPING_TABLE",
         None, None, None, agents, .16, 150, 0, 60, 0),
        ("Cortex Search", "AI_SERVICE", "CORTEX_SEARCH", "Search service", "(no user)", None, "Not user-attributed", "Cortex Search Service: PRODUCT_SEARCH",
         "OBJECT", "CORTEX_SEARCH_SERVICE", "PRODUCT_SEARCH", "snowflake-arctic-embed-m-v1.5", search, .78, 400, 0, 0, 0),
        ("Cortex Search", "AI_SERVICE", "CORTEX_SEARCH", "Search service", "(no user)", None, "Not user-attributed", "Cortex Search Service: KB_SEARCH",
         "OBJECT", "CORTEX_SEARCH_SERVICE", "KB_SEARCH", "snowflake-arctic-embed-m-v1.5", search, .22, 120, 0, 0, 0),
        ("AI Guardrails", "AI_SERVICE", "CORTEX_AI_GUARDRAILS", "CORTEX_AGENT", "MAYA.R", "PERSON", "Support", "AI Guardrails - Support", "FALLBACK_PRODUCT_DEPARTMENT",
         None, None, None, agents, .03, 120, 900_000, 40, 0),
        ("Cortex REST API", "USAGE_ONLY", "AI_INFERENCE", "REST API", "CHATBOT_SVC", "SERVICE", "Support", "Website chatbot", "MAPPING_TABLE",
         None, None, "claude-sonnet-4-5", agents, .20, 90, 300_000, 25, 0),
        ("ML Model Serving", "ML_COMPUTE", "MODEL_SERVING_SPCS", "SPCS", "PRIYA.NAIR", "PERSON", "Data Science", "Churn scoring", "MAPPING_TABLE",
         "MODEL", "CHURN_MODEL", "CHURN_MODEL/V3", fn, .18, 300, 0, 0, 0),
        ("Notebooks (Container Runtime)", "ML_COMPUTE", "NOTEBOOKS_CONTAINER_RUNTIME", "Snowsight Notebook", "PRIYA.NAIR", "PERSON", "Data Science",
         "Notebook: FORECAST_EXPERIMENTS", "OBJECT", "NOTEBOOK", "FORECAST_EXPERIMENTS", None, fn, .12, 300, 0, 0, 0),
    ]
    coders = [("MAYA.R", "Analytics", .27), ("PRIYA.NAIR", "Data Science", .25), ("RAHUL.P", "Engineering", .2),
              ("JAMES.CHEN", "Data Engineering", .16), ("INTERN.ADA", "Engineering", .12)]
    for u, dept, sh in coders:
        for surf, ssh in (("snowsight", .55), ("cli", .3), ("desktop", .15)):
            spec.append(("Cortex Code", "AI_SERVICE", f"SNOWFLAKE_COCO_{surf.upper()}", surf, u, "PERSON", dept, "Developer productivity",
                         "MAPPING_TABLE", None, None, "claude-sonnet-4-5,claude-haiku-4-5", code, sh * ssh, 200 if u != "INTERN.ADA" else 60,
                         330_000, 9, 0))

    rows = []
    for (prod, cls, svc, surf, user, utype, dept, uc, ucs, otype, obj, model, series, share, start, tpc, rpc, ppc) in spec:
        r = ramp(start)
        mult = np.clip(rng.normal(1, .16, n), .45, 1.9) * r * share
        v = series * mult
        if obj == "SUPPORT_COPILOT":
            v[n - 4] *= 6.5  # a loop in the support agent
        for i in np.nonzero(v > 0)[0]:
            cr = round(float(v[i]), 5)
            ai_cr = cr if cls == "AI_SERVICE" else 0.0
            ml_cr = cr if cls == "ML_COMPUTE" else 0.0
            tokens = int(cr * tpc)
            reqs = max(1, int(cr * rpc)) if rpc else 0
            pages = int(cr * ppc) if ppc else 0
            queries = max(1, int(cr * 4)) if svc == "AI_FUNCTIONS" else 0
            if cls == "USAGE_ONLY":
                ai_cr = 0.0
            rows.append((days[i], prod, cls, svc, surf, user, utype, dept, uc, ucs, BU_OF.get(uc, dept), otype, obj, model,
                         user != "(no user)", ai_cr, ai_cr * 3.0, ml_cr, tokens, reqs, pages, queries))
            # warehouse cost of running the AI SQL, and of agents' SQL tools
            if svc == "AI_FUNCTIONS" and cls == "AI_SERVICE":
                w = round(cr * float(rng.uniform(.18, .42)), 5)
                rows.append((days[i], prod, "AI_COMPUTE", "WAREHOUSE_METERING", "SQL", user, utype, dept, uc, ucs, BU_OF.get(uc, dept),
                             None, None, None, True, w, w * 3.0, 0.0, 0, 0, 0, queries))
            if otype == "AGENT":
                w = round(cr * float(rng.uniform(.15, .3)), 5)
                rows.append((days[i], prod, "AI_COMPUTE", "WAREHOUSE_METERING", surf, user, utype, dept, uc, ucs, BU_OF.get(uc, dept),
                             otype, obj, None, True, w, w * 3.0, 0.0, 0, 0, 0, 0))
    daily = pd.DataFrame(rows, columns=AI_APP_COLS)
    out = {"VW_AI_APP_DAILY": daily}

    # Model grain: split agent and Cortex Code tokens over their models
    mrows = []
    for r in daily[daily.COST_CLASS.isin(["AI_SERVICE", "USAGE_ONLY"])].itertuples(index=False):
        models = [m for m in str(r.MODEL_NAME or "(unspecified)").split(",")] if r.MODEL_NAME else ["(unspecified)"]
        weights = [.82, .18] if len(models) == 2 else [1.0]
        for m, wgt in zip(models, weights):
            tok = r.TOKENS * wgt
            cache = .38 if r.AI_PRODUCT in ("Cortex Code", "Cortex Agents", "Snowflake Intelligence / CoWork") else 0.0
            inp = tok * .78 * (1 - cache)
            mrows.append((r.USAGE_DATE, r.AI_PRODUCT, m, r.AI_CREDITS * wgt, inp, tok * .78 * cache, 0.0, tok * .22, tok,
                          r.PAGES * wgt, max(r.QUERIES, r.REQUESTS, 1) * wgt))
    md_ = pd.DataFrame(mrows, columns=["USAGE_DATE", "AI_PRODUCT", "MODEL_NAME", "CREDITS", "INPUT_TOKENS", "CACHE_READ_TOKENS",
                                       "CACHE_WRITE_TOKENS", "OUTPUT_TOKENS", "TOTAL_TOKENS", "PAGES", "CALLS"])
    out["VW_AI_APP_MODEL_DAILY"] = md_.groupby(["USAGE_DATE", "AI_PRODUCT", "MODEL_NAME"], as_index=False).sum()

    # Most expensive AI queries
    texts = {"Product review sentiment": "SELECT review_id, AI_SENTIMENT(review_text) FROM ecommerce.reviews WHERE load_date = CURRENT_DATE",
             "Catalog enrichment": "SELECT sku, AI_COMPLETE('claude-sonnet-4-5', 'Write a product description for ' || title) FROM catalog.products_new",
             "Support ticket triage": "SELECT ticket_id, AI_CLASSIFY(body, ['billing','shipping','returns','other']) FROM support.tickets",
             "AI enrichment in dbt models": "create or replace transient table analytics.dim_product_embeddings as select sku, AI_EMBED(...)",
             "AI Functions - Analytics": "SELECT AI_AGG(comment, 'Summarise the top complaints') FROM survey.responses",
             "Invoice extraction": "SELECT AI_EXTRACT(file => TO_FILE('@finance.invoices', relative_path), responseFormat => {...})"}
    wh_of = {"CORTEX_APP": ("ML_WH", "MEDIUM"), "PRIYA.NAIR": ("ANALYTICS_WH", "LARGE"), "DBT_SVC": ("ETL_WH", "MEDIUM"),
             "MAYA.R": ("ANALYTICS_WH", "LARGE"), "AP_AUTOMATION_SVC": ("ETL_WH", "MEDIUM")}
    fx = daily[daily.SERVICE_TYPE.eq("AI_FUNCTIONS") & daily.COST_CLASS.eq("AI_SERVICE")]
    wx = daily[daily.SERVICE_TYPE.eq("WAREHOUSE_METERING") & daily.OBJECT_TYPE.isna()]
    wmap = wx.groupby(["USAGE_DATE", "USE_CASE"])["AI_CREDITS"].sum()
    q = []
    for r in fx.itertuples(index=False):
        k = int(rng.integers(1, 4))
        for j in range(k):
            share = [.55, .3, .15][j] if k == 3 else [.7, .3][j] if k == 2 else 1.0
            ai_c = r.AI_CREDITS * share * .6
            wh_c = float(wmap.get((r.USAGE_DATE, r.USE_CASE), 0)) * share * .6
            wh, size = wh_of.get(r.USER_NAME, ("ANALYTICS_WH", "LARGE"))
            fn_name = {"Product review sentiment": "AI_SENTIMENT", "Catalog enrichment": "AI_COMPLETE", "Support ticket triage": "AI_CLASSIFY",
                       "AI enrichment in dbt models": "AI_EMBED", "AI Functions - Analytics": "AI_AGG", "Invoice extraction": "AI_EXTRACT"}[r.USE_CASE]
            q.append((r.USAGE_DATE, f"01bf{int(rng.integers(1e9, 9e9)):x}-0000-7c{j}", r.USAGE_DATE + pd.Timedelta(hours=int(rng.integers(1, 22))),
                      r.USER_NAME, r.DEPARTMENT, r.USE_CASE, fn_name, r.MODEL_NAME or "", round(ai_c, 5), round(wh_c, 5), round(ai_c + wh_c, 5),
                      int(r.TOKENS * share * .6), int(r.PAGES * share * .6), wh, size, round(float(rng.uniform(20, 1400)), 1),
                      int(rng.integers(200, 90000)), "SUCCESS", texts[r.USE_CASE]))
    tq = pd.DataFrame(q, columns=["USAGE_DATE", "QUERY_ID", "FIRST_SEEN", "USER_NAME", "DEPARTMENT", "USE_CASE", "FUNCTIONS", "MODELS",
                                  "AI_CREDITS", "WAREHOUSE_CREDITS", "TOTAL_CREDITS", "TOKENS", "PAGES", "WAREHOUSE_NAME", "WAREHOUSE_SIZE",
                                  "ELAPSED_SECONDS", "ROWS_PRODUCED", "EXECUTION_STATUS", "QUERY_TEXT_PREVIEW"])
    out["VW_AI_APP_TOP_QUERIES"] = tq

    # Anomalies: same rule as the SQL view (28-day zero-filled baseline, 3 sigma and 2x, at least 1 credit)
    spend = daily[daily.COST_CLASS.isin(["AI_SERVICE", "AI_COMPUTE"])]
    piv = spend.pivot_table(index="USAGE_DATE", columns="AI_PRODUCT", values="AI_CREDITS", aggfunc="sum").reindex(days).fillna(0)
    an = []
    for prod in piv.columns:
        s_ = piv[prod]
        first = s_.gt(0).idxmax()
        s_ = s_[s_.index >= first]
        base = s_.shift(1).rolling(28, min_periods=1)
        mu, sd, cnt = base.mean(), base.std(), s_.shift(1).rolling(28, min_periods=1).count()
        z = (s_ - mu) / sd.replace(0, np.nan)
        spike = (cnt >= 7) & (s_ >= 1) & (s_ > mu + 3 * sd.fillna(0)) & (s_ > 2 * mu)
        new = (mu.fillna(0).eq(0)) & (s_ >= 1)
        drop = (cnt >= 7) & (mu >= 1) & s_.eq(0)
        an.append(pd.DataFrame({"USAGE_DATE": s_.index, "AI_PRODUCT": prod, "CREDITS": s_.round(4).values, "USD": (s_ * 3).round(2).values,
                                "BASELINE_AVG": mu.round(4).values, "BASELINE_STDDEV": sd.round(4).values,
                                "EXCESS_CREDITS": (s_ - mu).round(4).values, "Z_SCORE": z.round(2).values,
                                "IS_SPIKE": spike.values, "IS_NEW_SPEND": new.values, "IS_DROP_TO_ZERO": drop.values}))
    out["VW_AI_DAILY_ANOMALIES"] = pd.concat(an, ignore_index=True)

    # New and rising users
    e = pd.Timestamp(end) + pd.Timedelta(days=1)  # CURRENT_DATE
    attributed = spend[spend.IS_USER_ATTRIBUTED]
    last7 = attributed[attributed.USAGE_DATE >= e - pd.Timedelta(days=7)]
    prior = attributed[(attributed.USAGE_DATE >= e - pd.Timedelta(days=35)) & (attributed.USAGE_DATE < e - pd.Timedelta(days=7))]
    g = attributed.groupby("USER_NAME")
    nr = pd.DataFrame({
        "DEPARTMENT": g.DEPARTMENT.first(),
        "FIRST_DATE": g.USAGE_DATE.min(),
        "CREDITS_LAST_7D": last7.groupby("USER_NAME").AI_CREDITS.sum(),
        "PRIOR_WEEKLY_AVG": prior.groupby("USER_NAME").AI_CREDITS.sum() / 4,
        "PRODUCTS_LAST_7D": last7.groupby("USER_NAME").AI_PRODUCT.agg(lambda s: ", ".join(sorted(s.unique()))),
    }).reset_index().fillna({"CREDITS_LAST_7D": 0, "PRIOR_WEEKLY_AVG": 0})
    nr["IS_NEW_USER"] = nr.FIRST_DATE >= e - pd.Timedelta(days=14)
    nr["GROWTH_X"] = (nr.CREDITS_LAST_7D / nr.PRIOR_WEEKLY_AVG.replace(0, np.nan)).round(2)
    out["VW_AI_NEW_AND_RISING_USERS"] = nr[nr.CREDITS_LAST_7D > 0]

    # Month-to-date forecast
    last_full = e - pd.Timedelta(days=1)
    m0 = e.replace(day=1)
    m_prev = (m0 - pd.Timedelta(days=1)).replace(day=1)
    m_end = m0 + pd.offsets.MonthEnd(0)
    dd = spend.groupby(["USAGE_DATE", "AI_PRODUCT"], as_index=False)["AI_CREDITS"].sum()
    fc = []
    for prod, x in list(dd.groupby("AI_PRODUCT")) + [("ALL AI", dd)]:
        mtd = x.loc[(x.USAGE_DATE >= m0) & (x.USAGE_DATE <= last_full), "AI_CREDITS"].sum()
        avg7 = x.loc[(x.USAGE_DATE > last_full - pd.Timedelta(days=7)) & (x.USAGE_DATE <= last_full), "AI_CREDITS"].sum() / 7
        rem = (m_end - last_full).days
        lm = x.loc[(x.USAGE_DATE >= m_prev) & (x.USAGE_DATE < m0), "AI_CREDITS"].sum()
        lsp = x.loc[(x.USAGE_DATE >= m_prev) & (x.USAGE_DATE <= last_full - pd.DateOffset(months=1)), "AI_CREDITS"].sum()
        fc.append((prod, mtd, mtd * 3, avg7, avg7 * 3, rem, lm, lsp, mtd + avg7 * rem, (mtd + avg7 * rem) * 3,
                   round((mtd / lsp - 1) * 100, 1) if lsp else None))
    out["VW_AI_MTD_FORECAST"] = pd.DataFrame(fc, columns=["AI_PRODUCT", "MTD_CREDITS", "MTD_USD", "AVG_DAILY_CREDITS_7D", "AVG_DAILY_USD_7D",
                                                          "DAYS_REMAINING", "LAST_MONTH_CREDITS", "LAST_MONTH_SAME_PERIOD_CREDITS",
                                                          "PROJECTED_MONTH_CREDITS", "PROJECTED_MONTH_USD", "MTD_VS_LAST_MONTH_PCT"])

    # Reconciliation with the bill: REST API usage is metered but has no credits in its view
    svc_day = daily[daily.COST_CLASS.eq("AI_SERVICE")].groupby("USAGE_DATE")["AI_CREDITS"].sum().reindex(days).fillna(0)
    comp_day = daily[daily.COST_CLASS.eq("AI_COMPUTE")].groupby("USAGE_DATE")["AI_CREDITS"].sum().reindex(days).fillna(0)
    rest_tok = daily[daily.COST_CLASS.eq("USAGE_ONLY")].groupby("USAGE_DATE")["TOKENS"].sum().reindex(days).fillna(0)
    metered = svc_day + rest_tok / 300_000 * 1.0 + svc_day * np.clip(rng.normal(.01, .006, n), 0, .03)
    ua_start = pd.Timestamp("2026-03-01")
    user_ai = np.where(days >= ua_start, svc_day * .985, np.nan)
    rec = pd.DataFrame({"USAGE_DATE": days, "METERED_CREDITS_USED": metered.round(4).values, "METERED_CREDITS_BILLED": metered.round(4).values,
                        "ATTRIBUTED_AI_SERVICE_CREDITS": svc_day.round(4).values, "ATTRIBUTED_AI_COMPUTE_CREDITS": comp_day.round(4).values,
                        "USER_AI_USAGE_CREDITS": np.round(user_ai, 4), "USER_AI_UNATTRIBUTED": np.round(user_ai * .02, 4),
                        "UNPRICED_TOKENS": rest_tok.values})
    rec["GAP_CREDITS"] = (rec.METERED_CREDITS_USED - rec.ATTRIBUTED_AI_SERVICE_CREDITS).round(4)
    rec["COVERAGE_PCT"] = (rec.ATTRIBUTED_AI_SERVICE_CREDITS / rec.METERED_CREDITS_USED.replace(0, np.nan) * 100).round(1)
    rec["METERED_SERVICE_TYPES"] = '["AI_SERVICES"]'
    rec["MAY_BE_INCOMPLETE"] = rec.USAGE_DATE >= e - pd.Timedelta(days=2)
    out["VW_AI_RECONCILIATION_DAILY"] = rec

    # Source status
    live = {"VW_AI_SRC_AI_FUNCTIONS": ("CORTEX_AI_FUNCTIONS_USAGE_HISTORY", "AI Functions"),
            "VW_AI_SRC_CORTEX_AGENTS": ("CORTEX_AGENT_USAGE_HISTORY", "Cortex Agents"),
            "VW_AI_SRC_COWORK": ("SNOWFLAKE_COWORK_USAGE_HISTORY", "Snowflake Intelligence / CoWork"),
            "VW_AI_SRC_CORTEX_CODE": ("SNOWFLAKE_COCO_USAGE_HISTORY", "Cortex Code"),
            "VW_AI_SRC_CORTEX_ANALYST": ("CORTEX_ANALYST_USAGE_HISTORY", "Cortex Analyst"),
            "VW_AI_SRC_CORTEX_SEARCH": ("CORTEX_SEARCH_DAILY_USAGE_HISTORY", "Cortex Search"),
            "VW_AI_SRC_GUARDRAILS": ("CORTEX_AI_GUARDRAILS_USAGE_HISTORY", "AI Guardrails"),
            "VW_AI_SRC_REST_API": ("CORTEX_REST_API_USAGE_HISTORY", "Cortex REST API"),
            "VW_AI_SRC_MODEL_SERVING": ("MODEL_SERVING_USAGE_HISTORY", "ML Model Serving"),
            "VW_AI_SRC_NOTEBOOKS": ("NOTEBOOKS_CONTAINER_RUNTIME_HISTORY", "Notebooks (Container Runtime)"),
            "VW_AI_SRC_DOC_PROCESSING_LEGACY": ("CORTEX_DOCUMENT_PROCESSING_USAGE_HISTORY", "Document Processing"),
            "VW_AI_SRC_AISQL_LEGACY": ("CORTEX_AISQL_USAGE_HISTORY", None),
            "VW_AI_SRC_AGENT_TOOL_SQL": ("CORTEX_AGENT_USAGE_HISTORY.METADATA.sql_query_credits", None),
            "VW_AI_SRC_COWORK_TOOL_SQL": ("SNOWFLAKE_COWORK_USAGE_HISTORY.METADATA.sql_query_credits", None),
            "VW_AI_SRC_AI_QUERY_WAREHOUSE": ("QUERY_ATTRIBUTION_HISTORY (AI queries)", None),
            "VW_AI_SRC_CORTEX_SEARCH_SERVING_DETAIL": ("CORTEX_SEARCH_SERVING_USAGE_HISTORY", None),
            "VW_AI_SRC_CORTEX_SEARCH_BATCH_DETAIL": ("CORTEX_SEARCH_BATCH_QUERY_USAGE_HISTORY", None),
            "VW_AI_SRC_DOCUMENT_AI_LEGACY": ("DOCUMENT_AI_USAGE_HISTORY", None),
            "VW_AI_SRC_USER_AI_USAGE": ("USER_AI_USAGE_HISTORY", None)}
    missing = {"VW_AI_SRC_AI_GATEWAY": "[AI_GATEWAY_USAGE_HISTORY] SQL compilation error: Object 'SNOWFLAKE.ACCOUNT_USAGE.AI_GATEWAY_USAGE_HISTORY' does not exist or not authorized.",
               "VW_AI_SRC_PROVISIONED_THROUGHPUT": "[CORTEX_PROVISIONED_THROUGHPUT_USAGE_HISTORY] SQL compilation error: Object does not exist or not authorized.",
               "VW_AI_SRC_FINE_TUNING": "[CORTEX_FINE_TUNING_USAGE_HISTORY] SQL compilation error: Object does not exist or not authorized."}
    deployed = pd.Timestamp(end) - pd.Timedelta(days=2) + pd.Timedelta(hours=9, minutes=12)
    st_rows = []
    for tgt, (src, prod) in live.items():
        x = daily[daily.AI_PRODUCT.eq(prod)] if prod else daily.iloc[:0]
        rows_ = int(len(x) * 37) if prod else int(rng.integers(800, 40000))
        first = x.USAGE_DATE.min() if prod and not x.empty else days[0]
        last = pd.Timestamp(end) + pd.Timedelta(hours=float(rng.uniform(18, 22)))
        cr = float(x.AI_CREDITS.sum() + x.ML_COMPUTE_CREDITS.sum()) if prod else float(rng.uniform(5, 400))
        st_rows.append((tgt, "LIVE", src, None, deployed, rows_, first, last, round(cr, 3), round(cr, 3),
                        round((pd.Timestamp(e) + pd.Timedelta(hours=5) - last).total_seconds() / 3600, 1)))
    for tgt, msg in missing.items():
        st_rows.append((tgt, "PLACEHOLDER", None, msg, deployed, None, pd.NaT, pd.NaT, None, None, None))
    out["VW_AI_SOURCE_STATUS"] = pd.DataFrame(st_rows, columns=["TARGET_VIEW", "STATUS", "SOURCE_USED", "MESSAGE", "DEPLOYED_AT", "ROW_COUNT",
                                                                "FIRST_ROW", "LAST_ROW", "CREDITS", "COUNTED_CREDITS", "HOURS_SINCE_LAST_ROW"])

    # Cortex Code users
    cc = daily[daily.AI_PRODUCT.eq("Cortex Code")]
    g = cc.groupby("USER_NAME")
    r30 = cc.USAGE_DATE >= e - pd.Timedelta(days=30)
    out["VW_AI_CORTEX_CODE_USERS"] = pd.DataFrame({
        "DEPARTMENT": g.DEPARTMENT.first(), "FIRST_USE": g.USAGE_DATE.min(), "LAST_USE": g.USAGE_DATE.max(),
        "ACTIVE_DAYS": g.USAGE_DATE.nunique(), "ACTIVE_DAYS_30D": cc[r30].groupby("USER_NAME").USAGE_DATE.nunique(),
        "SURFACES": g.SURFACE.apply(lambda s: ", ".join(sorted(s.unique()))), "REQUESTS": g.REQUESTS.sum(),
        "CREDITS_TOTAL": g.AI_CREDITS.sum(), "CREDITS_30D": cc[r30].groupby("USER_NAME").AI_CREDITS.sum(),
    }).reset_index().fillna({"ACTIVE_DAYS_30D": 0, "CREDITS_30D": 0}).assign(USD_30D=lambda d: d.CREDITS_30D * 3)

    # Refresh history: the first full load, then the 3-hourly task
    now = pd.Timestamp(end) + pd.Timedelta(days=1, hours=13, minutes=7)
    runs = [(now - pd.Timedelta(hours=3 * k), 3, int(rng.integers(900, 2600)), float(rng.uniform(.6, 1.8))) for k in range(16)]
    runs.append((now - pd.Timedelta(hours=3 * 16 + 1), 366, len(daily) * 37, 7.4))
    out["VW_AI_REFRESH_LOG"] = pd.DataFrame(
        [(t, t + pd.Timedelta(minutes=m), round(m, 1), "OK", d, n, None) for t, d, n, m in runs],
        columns=["STARTED_AT", "FINISHED_AT", "MINUTES", "STATUS", "DAYS_BACK", "FACT_ROWS", "MESSAGE"])
    return out


BU_OF = {"Product review sentiment": "Ecommerce", "Catalog enrichment": "Ecommerce", "Sales copilot agent": "Sales",
         "Revenue Q&A": "Finance", "Invoice extraction": "Finance", "Developer productivity": "Engineering",
         "Website chatbot": "Support", "Churn scoring": "Marketing", "Support ticket triage": "Support"}


# =============================================================================
# UI building blocks. Every page is made of the same pieces, in the same order:
#   title + filters  ->  KPI row (4 tiles)  ->  attention strip (optional)
#   ->  section nav (optional)  ->  cards, each with a title, a caption and one chart or table.
# =============================================================================
from contextlib import contextmanager
import json


def md(target, text, **kwargs):
    """Markdown that never turns two dollar amounts into a maths formula."""
    kwargs.setdefault("unsafe_allow_html", True)
    return target.markdown(str(text).replace("$", "&#36;"), **kwargs)


def section(title, caption=None):
    """Card heading: title plus one line saying what is measured and over which period."""
    html = f"<div class='ci-h'>{title}</div>" + (f"<div class='ci-cap'>{caption}</div>" if caption else "<div style='height:8px'></div>")
    md(st, html, unsafe_allow_html=True)


def _seq(prefix):
    n = st.session_state.get("_ui_seq", 0) + 1
    st.session_state["_ui_seq"] = n
    return f"{prefix}-{n}"


def _container(key):
    try:
        return st.container(border=True, key=key)
    except TypeError:  # Streamlit without container keys
        return st.container(border=True)


@contextmanager
def card(title=None, caption=None):
    """The one content block every page uses: a white card with a title and a caption."""
    c = _container(_seq("ci-card"))
    with c:
        if title:
            section(title, caption)
        yield c


def attention(items):
    """'Needs attention' strip: a few one-line findings, each with a status badge."""
    if not items:
        return
    with _container(_seq("ci-attn")):
        md(st, "".join(f"<div class='ci-alert'>{b}{t}</div>" for b, t in items[:4]), unsafe_allow_html=True)


def page_sections(key, sections, default=None):
    """Section switcher used by every page with sub-views. Only the chosen section runs,
    and switching re-runs just this part of the page (a fragment), not the whole app."""
    names = list(sections)
    base = st.session_state.get("_ui_seq", 0)

    @st.fragment
    def _body():
        st.session_state["_ui_seq"] = base  # same card keys on a section switch as on a full run: no remount
        pick = st.segmented_control("Section", names, key=key, default=default or names[0],
                                    label_visibility="collapsed") or (default or names[0])
        with st.container(key=f"sec-{key}-{names.index(pick)}"):  # a new identity per section: nothing is reused
            sections[pick]()

    _body()


def empty(title, detail=""):
    md(st, f"<div class='ci-empty'><b>{title}</b>{detail}</div>", unsafe_allow_html=True)


def empty_for(view, f=None, what="data"):
    """An empty state that says why: failed source, nothing in range, or nothing recorded."""
    if source_failed(view):
        err = st.session_state.get("_loads", {}).get(view, {}).get("Error", "")
        empty(f"{view} could not be loaded",
              f"The app role may lack access, or the view is missing. {err} Data health has the details.")
    elif f is not None and VIEWS.get(view):
        empty(f"No {what} between {f.start:%d %b} and {f.end:%d %b %Y}",
              "Try a longer period. ACCOUNT_USAGE can lag up to 3 hours, so the last day is often partial.")
    else:
        empty(f"No {what} recorded", f"{view} returned no rows for this account.")


_DELTA_RE = re.compile(r"^\s*([+\-\u2212]?)(\$?[\d.,]+\s?(?:%|cr|x|×)?)(.*)$", re.S)


def _spark_svg(values):
    v = np.asarray([x for x in values if x is not None and np.isfinite(x)], dtype=float)
    if len(v) < 2:
        return ""
    lo, hi = float(v.min()), float(v.max())
    span = hi - lo or 1.0
    xs = np.linspace(0, 100, len(v))
    ys = 26 - (v - lo) / span * 23
    pts = " ".join(f"{x:.2f},{y:.2f}" for x, y in zip(xs, ys))
    area = f"0,28 {pts} 100,28"
    return (f"<svg viewBox='0 0 100 28' preserveAspectRatio='none' aria-hidden='true'>"
            f"<polygon points='{area}' fill='#eef2f7'/>"
            f"<polyline points='{pts}' fill='none' stroke='{SERIES[0]}' stroke-width='1.5' "
            f"vector-effect='non-scaling-stroke' stroke-linejoin='round' stroke-linecap='round'/></svg>")


def _delta_html(delta, good_when, tone=None):
    d = str(delta)
    m = _DELTA_RE.match(d)
    if not m:
        return f"<span class='{tone or 'flat'}'>{html.escape(d)}</span>"
    sign, number, rest = m.groups()
    down = sign in ("-", "\u2212")
    if tone:
        pass
    elif good_when == "neutral" or not sign:  # an unsigned figure is context, not a change
        tone = "flat"
    else:
        rising_is_good = good_when == "up"
        tone = "good" if (down != rising_is_good) else "bad"
    arrow = ("▼ " if down else "▲ ") if sign else ""
    return f"<b class='{tone}'>{arrow}{html.escape(number)}</b>{html.escape(rest)}"


def kpi(label, value, delta=None, help=None, spark=None, good_when="down", alt=None, tone=None):
    """A KPI tile in plain HTML: label, value, optional second unit, delta and a sparkline.
    No chart engine per tile, so a row of tiles paints at once."""
    tip = f"<span class='ci-kpi-help' title='{html.escape(str(help), quote=True)}'>?</span>" if help else ""
    parts = [f"<div class='ci-kpi'><div class='ci-kpi-label'><span>{html.escape(str(label))}</span>{tip}</div>",
             f"<div class='ci-kpi-value' title='{html.escape(str(value), quote=True)}'>{html.escape(str(value))}</div>"]
    if alt:
        parts.append(f"<div class='ci-kpi-alt'>{html.escape(str(alt))}</div>")
    if delta:
        parts.append(f"<div class='ci-kpi-delta'>{_delta_html(delta, good_when, tone)}</div>")
    if spark is not None and len(spark) > 1:
        parts.append(_spark_svg(list(np.asarray(spark, dtype=float))))
    parts.append("</div>")
    md(st, "".join(parts), unsafe_allow_html=True)


def alt_money(credits, f=None):
    """The other unit for a spend figure: dollars when showing credits, credits when showing dollars."""
    f = f or Filters()
    v = numv(credits)
    if not v:
        return None
    if f.usd:
        return f"≈ {_compact(v)} cr"
    return f"≈ {f.sym}{_compact(v * f.rate)}" if f.rate_known else None


def badge(text, fg, bg):
    return f"<span class='ci-badge' style='color:{fg};background:{bg}'>{text}</span>"


STATUS_BADGES = {  # label -> (text colour, background): status always travels with a word
    "Spike": ("#a8322b", "#f9ecea"), "New spend": ("#8a5a00", "#fbf3e2"), "New user": ("#2f5a8c", "#ebf1f8"),
    "Rising": ("#8a5a00", "#fbf3e2"), "Cost spike": ("#a8322b", "#f9ecea"), "Failing": ("#a8322b", "#f9ecea"),
}


def status_badge(label):
    fg, bg = STATUS_BADGES.get(label, ("#3d4752", "#eef0f2"))
    return badge(label, fg, bg)


def safe_chart(fn):
    """A chart that fails to build degrades to a caption instead of breaking the page."""
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return exc
    wrapper.__name__ = fn.__name__
    return wrapper


_UNIT_KEYS = ("mark", "encoding", "params", "transform", "projection")


def _inline_spec(chart):
    """Vega-Lite dict with every dataset written inline, per view.

    Streamlit ships named datasets separately and patches them into the live chart view on reruns;
    when a section switch or a window resize races that patch, the chart can come up blank
    ("Unrecognized data set"). Inline values have no patch path: a changed chart is simply redrawn."""
    with alt.theme.enable("none"), alt.data_transformers.enable("default", max_rows=None):
        spec = chart.to_dict()
    ds = spec.pop("datasets", {})

    def fill(node):
        if isinstance(node, dict):
            d = node.get("data")
            if isinstance(d, dict) and d.get("name") in ds:
                # 4 decimals is far below what a chart can show and keeps the page payload small
                node["data"] = {"values": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in row.items()}
                                           for row in ds[d["name"]]]}
            for v in node.values():
                fill(v)
        elif isinstance(node, list):
            for v in node:
                fill(v)
    fill(spec)
    top = spec.pop("data", None)
    if top is None:
        return spec
    if "mark" in spec:  # single view -> one-layer chart so the data sits on the view, not the top level
        unit = {k: spec.pop(k) for k in _UNIT_KEYS if k in spec}
        unit["data"] = top
        spec["layer"] = [unit]
        return spec
    if "layer" in spec:
        tf = spec.pop("transform", [])
        for child in spec["layer"]:
            if "data" not in child:
                child["data"] = top
                if tf:
                    child["transform"] = tf + child.get("transform", [])
            elif tf:
                child["transform"] = tf + child.get("transform", [])
        return spec
    spec["data"] = top  # other shapes are not used here; keep them as they are
    return spec


def show(chart):
    if chart is None:
        return
    if isinstance(chart, Exception):
        st.caption(f"Chart unavailable ({type(chart).__name__}: {str(chart)[:120]}).")
        return
    try:
        spec = _inline_spec(chart)
        key = "ch-" + hashlib.md5(json.dumps(spec, sort_keys=True, default=str).encode()).hexdigest()[:16]
        serial = st.session_state["_chart_serial"] = st.session_state.get("_chart_serial", 0) + 1
        try:
            st.vega_lite_chart(spec, use_container_width=True, theme=None, key=f"{key}-{serial}")
        except TypeError:
            st.vega_lite_chart(spec, use_container_width=True, theme=None)
    except Exception as exc:  # never let one chart take down a page
        st.caption(f"Chart unavailable ({type(exc).__name__}).")


def table(df, column_config=None, height="auto", key=None, select=False, column_order=None):
    kwargs = dict(hide_index=True, column_config=column_config or {}, column_order=column_order)
    obj = [c for c in df.columns if df[c].dtype == object]
    if obj:  # empty text cells read as a dash, never "None"
        df = df.assign(**{c: df[c].where(df[c].notna() & df[c].astype(str).ne(""), "—") for c in obj})
    if height != "auto":
        # never draw a tall empty grid under a short table
        kwargs["height"] = min(int(height), 38 + 35 * max(len(df), 1) + 2) if isinstance(height, (int, float)) else height
    if select:
        kwargs.update(on_select="rerun", selection_mode="single-row", key=key)
    try:
        return st.dataframe(df, width="stretch", **kwargs)
    except TypeError:
        return st.dataframe(df, use_container_width=True, **kwargs)


def money_cfg(f, label=None, digits=2):
    """Number column formatted like every other amount in the app."""
    return st.column_config.NumberColumn(label, format=(f"{f.sym}%.{digits}f" if f.usd else f"%.{digits}f cr"))


def share_cfg(label="Share"):
    return st.column_config.ProgressColumn(label, format="%.0f%%", min_value=0, max_value=100, width=80)


# -----------------------------------------------------------------------------
# Charts. One look everywhere: hairline solid grid, recessive axes, thin marks with
# rounded data ends, 1.5px surface gaps between touching fills, legends under the
# plot (none for a single series), hover on every mark, a crosshair on every line.
# -----------------------------------------------------------------------------
def _num_expr(prefix="", suffix=""):
    """Axis labels: 1,250 / 12.5K / 3.2M, the same style on every chart."""
    v = "datum.value"
    body = (f"abs({v}) >= 1e6 ? format({v} / 1e6, ',.3~g') + 'M' : abs({v}) >= 1e4 ? format({v} / 1e3, ',.3~g') + 'K' "
            f": format({v}, ',.4~g')")
    return f"'{prefix}' + ({body}) + '{suffix}'" if prefix or suffix else body


def _unit(y_title):
    """Prefix/suffix for value labels, from the axis title the page already passes."""
    t = (y_title or "").lower()
    if t.startswith("usd"):
        return "$", ""
    return "", ""


def _fmt(v, prefix="", suffix=""):
    try:
        return f"{prefix}{_compact(float(v))}{suffix}"
    except (TypeError, ValueError):
        return ""


def LEGEND(**kw):
    """Legends sit under the plot so it keeps the full width."""
    return alt.Legend(**{"orient": "bottom", "title": None, "labelColor": INK2, "symbolType": "circle",
                         "symbolSize": 90, "labelLimit": 220, "columns": 4, **kw})


def _axis(title=None, fmt=None, grid=True, prefix=""):
    kw = dict(title=title, grid=grid, labelColor=INK2, titleColor=INK2, domain=False, ticks=False, labelPadding=6,
              gridColor=GRID, tickCount=5)
    if fmt == "~s" or fmt is None:
        kw["labelExpr"] = _num_expr(prefix)
    else:
        kw["format"] = fmt
    return alt.Axis(**kw)


def _style(chart):
    return (chart.configure(font=FONT, padding={"left": 0, "right": 6, "top": 6, "bottom": 0})
            .configure_view(stroke=None)
            .configure_axis(labelColor=INK2, titleColor=INK2, labelFontSize=11, titleFontSize=11, titleFontWeight=500,
                            gridColor=GRID, gridWidth=1, domain=False, ticks=False, labelPadding=6, titlePadding=8)
            .configure_axisX(domain=True, domainColor=BASELINE, domainWidth=1)
            .configure_legend(orient="bottom", title=None, labelColor=INK2, labelFontSize=11.5, symbolSize=90,
                              symbolStrokeWidth=0, columnPadding=16, rowPadding=6, labelLimit=240, offset=12))


def grain_for(days):
    return "Day" if days <= 62 else "Week" if days <= 200 else "Month"


def bucket(dates, grain):
    d = pd.to_datetime(dates)
    if grain == "Week":
        return (d - pd.to_timedelta(d.dt.weekday, unit="D")).dt.normalize()
    if grain == "Month":
        return d.dt.to_period("M").dt.to_timestamp()
    return d.dt.normalize()


def grain_word(grain):
    return {"Day": "Daily", "Week": "Weekly", "Month": "Monthly"}.get(grain, grain)


def time_format(grain):
    return {"Day": "%d %b", "Week": "%d %b", "Month": "%b %Y"}.get(grain, "%d %b")


def _series_setup(data, color, y, colors=None, order=None, max_series=8):
    """Fold the tail into 'Other', give every series its fixed colour, and order the stack by slot
    (so neighbours are always a validated pair). Returns data, domain, colour range."""
    data = data.copy()
    data[color] = data[color].fillna("(none)").astype(str)
    totals = data.groupby(color)[y].sum().sort_values(ascending=False)
    named = [k for k in totals.index if k != "Other"]
    if len(named) > max_series:
        keep = set(named[:max_series - 1])
        data[color] = data[color].where(data[color].isin(keep), "Other")
        totals = data.groupby(color)[y].sum()
    present = list(totals.index)
    cmap = {}
    if colors:
        cmap = {k: colors[k] for k in present if k in colors}
    rest = [k for k in present if k not in cmap]
    if rest:
        free = [c for c in SERIES if c not in cmap.values()]
        auto = entity_colors(rest)
        for k in rest:
            c = auto[k] if auto[k] not in cmap.values() else (free.pop(0) if free else OTHER)
            if c in free:
                free.remove(c)
            cmap[k] = c
    if order:
        domain = [k for k in order if k in cmap] + [k for k in present if k not in order]
    else:
        slot = lambda k: SERIES.index(cmap[k]) if cmap[k] in SERIES else 99
        domain = sorted(present, key=lambda k: (k == "Other", slot(k), k))
    return data, domain, [cmap[k] for k in domain]


@safe_chart
def chart_stacked(df, x, y, color, grain="Day", colors=None, order=None, height=300, kind="bar",
                  prev=None, y_title="Credits", value_fmt=",.2f"):
    """Spend over time, split by one dimension. Bars by default; 'area' and 'line' variants."""
    if df.empty:
        return None
    if kind == "line":
        return chart_lines(df, x, y, color, grain, colors, order, height, y_title, value_fmt)
    prefix, _ = _unit(y_title)
    data, domain, rng_ = _series_setup(df, color, y, colors, order)
    data = data.groupby([x, color], as_index=False)[y].sum()
    data["_TOTAL"] = data.groupby(x)[y].transform("sum")
    data["_SHARE"] = np.where(data["_TOTAL"] > 0, data[y] / data["_TOTAL"], 0)
    data["_RANK"] = data[color].map({c: i for i, c in enumerate(domain)})
    tu = "yearmonth" if grain == "Month" else "yearmonthdate"
    tfmt = "%b %Y" if grain == "Month" else "%a %d %b %Y" if grain == "Day" else "Week of %d %b %Y"
    single = len(domain) == 1
    legend_sel = alt.selection_point(fields=[color], bind="legend")
    hover = alt.selection_point(on="pointerover", clear="pointerout", encodings=["x"])
    opacity = alt.when(~legend_sel).then(alt.value(.15)).when(~hover).then(alt.value(.55)).otherwise(alt.value(1))
    tips = [alt.Tooltip(f"{y}:Q", title=y_title, format=value_fmt),
            alt.Tooltip(f"{color}:N", title=color.replace("_", " ").title()),
            alt.Tooltip(f"{tu}({x}):O" if kind == "bar" else f"{x}:T", title=grain, format=tfmt, formatType="time")]
    if not single:
        tips += [alt.Tooltip("_SHARE:Q", title="Share", format=".0%"),
                 alt.Tooltip("_TOTAL:Q", title=f"{grain} total", format=value_fmt)]
    color_enc = alt.Color(f"{color}:N", scale=alt.Scale(domain=domain, range=rng_), sort=domain,
                          legend=None if single else LEGEND(symbolType="square" if kind == "bar" else "circle",
                                                            columns=min(len(domain), 4)))
    y_enc = alt.Y(f"{y}:Q", stack="zero", axis=_axis(y_title, prefix=prefix))
    if kind == "bar":
        n = data[x].nunique()
        x_enc = alt.X(f"{tu}({x}):O", scale=alt.Scale(paddingInner=.3, paddingOuter=.15),
                      axis=alt.Axis(title=None, format=time_format(grain), formatType="time", labelAngle=0,
                                    labelOverlap="greedy", labelColor=INK2, ticks=False, grid=False, labelPadding=8))
        kw = dict(stroke=SURFACE, strokeWidth=0 if single else 1.5)
        if single:
            kw.update(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        if n <= 14:
            kw["size"] = 22  # never fill a wide slot: thin bars, air between
        layer = alt.Chart(data).mark_bar(**kw).encode(x=x_enc, y=y_enc, color=color_enc, order=alt.Order("_RANK:Q"),
                                                      opacity=opacity, tooltip=tips)
    else:
        x_enc = alt.X(f"{x}:T", axis=alt.Axis(title=None, format=time_format(grain), labelColor=INK2, grid=False,
                                              labelOverlap="greedy", labelPadding=8, tickCount=8))
        layer = alt.Chart(data).mark_area(fillOpacity=.24, interpolate="monotone", line={"strokeWidth": 1.6}).encode(
            x=x_enc, y=y_enc, color=color_enc, order=alt.Order("_RANK:Q"), opacity=opacity, tooltip=tips)
    layers = [layer.add_params(legend_sel, hover)]
    if prev is not None and not prev.empty:
        p = alt.Chart(prev).mark_line(strokeDash=[4, 4], strokeWidth=1.5, color=INK3, interpolate="monotone").encode(
            x=alt.X(f"{tu}({x}):O") if kind == "bar" else alt.X(f"{x}:T"), y=alt.Y(f"{y}:Q"),
            tooltip=[alt.Tooltip(f"{y}:Q", title="Previous period", format=value_fmt),
                     alt.Tooltip("PREV_LABEL:N", title="Day")])
        layers.append(p)
    return _style(alt.layer(*layers).properties(height=height))


@safe_chart
def chart_lines(df, x, y, color=None, grain="Day", colors=None, order=None, height=260, y_title="",
                value_fmt=",.2f", dashed=(), muted=(), before=(), after=()):
    """Lines over time with a crosshair: hover anywhere and one tooltip lists every series."""
    if df.empty:
        return None
    prefix, _ = _unit(y_title)
    data = df.copy()
    if color is None:
        color = "_SERIES"
        data[color] = y_title or "Value"
    data, domain, rng_ = _series_setup(data, color, y, colors, order)
    rng_ = [INK3 if k in muted else c for k, c in zip(domain, rng_)]
    data = data.groupby([x, color], as_index=False)[y].sum()
    data[x] = pd.to_datetime(data[x])
    single = len(domain) == 1
    tfmt = "%b %Y" if grain == "Month" else "%a %d %b %Y"
    x_enc = alt.X(f"{x}:T", axis=alt.Axis(title=None, format=time_format(grain), labelColor=INK2, grid=False,
                                          labelOverlap="greedy", labelPadding=8, tickCount=8))
    color_enc = alt.Color(f"{color}:N", scale=alt.Scale(domain=domain, range=rng_), sort=domain,
                          legend=None if single else LEGEND(symbolType="stroke", symbolStrokeWidth=2.5, columns=min(len(domain), 4)))
    dash_enc = alt.StrokeDash(f"{color}:N", scale=alt.Scale(domain=domain, range=[[5, 4] if k in dashed else [1, 0] for k in domain]),
                              legend=None)
    base = alt.Chart(data).encode(x=x_enc, y=alt.Y(f"{y}:Q", axis=_axis(y_title, prefix=prefix)), color=color_enc)
    lines = base.mark_line(strokeWidth=2, interpolate="monotone", strokeCap="round", strokeJoin="round").encode(strokeDash=dash_enc)
    # Crosshair: a wide table with one column per series, so a single tooltip lists them all.
    keys = {k: f"s{i}" for i, k in enumerate(domain)}
    wide = data.pivot_table(index=x, columns=color, values=y, aggfunc="sum").rename(columns=keys).reset_index()
    nearest = alt.selection_point(nearest=True, on="pointerover", clear="pointerout", fields=[x], empty=False)
    tips = [alt.Tooltip(f"{x}:T", title=grain if grain != "Day" else "Day", format=tfmt)] + \
           [alt.Tooltip(f"{keys[k]}:Q", title=k, format=value_fmt) for k in domain if keys[k] in wide.columns]
    rule = alt.Chart(wide).mark_rule(color=BASELINE, strokeWidth=1).encode(
        x=f"{x}:T", opacity=alt.when(nearest).then(alt.value(1)).otherwise(alt.value(0)), tooltip=tips).add_params(nearest)
    dots = base.mark_point(filled=True, size=64, stroke=SURFACE, strokeWidth=2, opacity=1).encode(
        opacity=alt.when(nearest).then(alt.value(1)).otherwise(alt.value(0))).transform_filter(nearest)
    return _style(alt.layer(*before, lines, *after, rule, dots).properties(height=height))


@safe_chart
def chart_hbar(df, cat, val, color=None, height=None, fmt=",.1f", title=None, color_map=None, max_rows=12,
               prefix="", suffix=""):
    """Ranked bars: thin, rounded at the end, value printed at the tip. Coloured by `color` only when
    that is an identity (a legend then names it); a single series is always one colour."""
    if df.empty:
        return None
    d = df.copy()
    d[cat] = d[cat].fillna("(none)").astype(str)
    totals = d.groupby(cat)[val].sum().sort_values(ascending=False).head(max_rows)
    order = list(totals.index)
    d = d[d[cat].isin(order)]
    if prefix == "" and suffix == "":
        t = (title or "").lower()
        prefix, suffix = ("$", "") if t.startswith("usd") else ("", " cr") if t.startswith("credit") else ("", "")
    lab = pd.DataFrame({cat: order, "_V": totals.values, "_LABEL": [_fmt(v, prefix, suffix) for v in totals.values]})
    hover = alt.selection_point(on="pointerover", clear="pointerout", fields=[cat])
    y_enc = alt.Y(f"{cat}:N", sort=order, axis=alt.Axis(title=None, labelLimit=210, labelColor=INK, labelFontSize=12,
                                                         ticks=False, domain=False, labelPadding=8))
    xmax = float(totals.max()) * 1.2 if len(totals) and totals.max() > 0 else 1
    x_enc = alt.X(f"sum({val}):Q", axis=None, scale=alt.Scale(domain=[0, xmax]))
    tips = [alt.Tooltip(f"{cat}:N", title=cat.replace("_", " ").title()),
            alt.Tooltip(f"sum({val}):Q", title=title or val.replace("_", " ").title(), format=fmt)]
    if color:
        d, domain, rng_ = _series_setup(d, color, val, color_map)
        c = alt.Color(f"{color}:N", scale=alt.Scale(domain=domain, range=rng_), sort=domain,
                      legend=None if len(domain) == 1 else LEGEND(symbolType="square", columns=min(len(domain), 3)))
        tips.insert(1, alt.Tooltip(f"{color}:N", title=color.replace("_", " ").title()))
        bars = alt.Chart(d).mark_bar(size=16, stroke=SURFACE, strokeWidth=1.5).encode(
            y=y_enc, x=x_enc, color=c, order=alt.Order(f"{color}:N"), tooltip=tips)
    else:
        bars = alt.Chart(d).mark_bar(size=16, cornerRadiusEnd=4, color=ACCENT).encode(y=y_enc, x=x_enc, tooltip=tips)
    bars = bars.encode(opacity=alt.when(hover).then(alt.value(1)).otherwise(alt.value(.72))).add_params(hover) \
        if not color else bars
    text = alt.Chart(lab).mark_text(align="left", dx=6, color=INK2, fontSize=11.5, fontWeight=500).encode(
        y=alt.Y(f"{cat}:N", sort=order), x=alt.X("_V:Q", axis=None), text="_LABEL:N")
    h = height or max(110, 30 * len(order) + (44 if color else 12))
    return _style(alt.layer(bars, text).properties(height=h))


@safe_chart
def chart_heatmap(df, x, y, val, x_title=None, y_title=None, y_sort=None, height=230, value_fmt=",.3f"):
    """Magnitude on a grid: one hue, light to dark, 2px surface gaps between cells."""
    if df.empty:
        return None
    ch = alt.Chart(df).mark_rect(cornerRadius=3, stroke=SURFACE, strokeWidth=2).encode(
        x=alt.X(f"{x}:O", axis=alt.Axis(title=x_title, labelColor=INK2, titleColor=INK2, ticks=False, domain=False, labelAngle=0,
                                        labelExpr="datum.value % 3 == 0 ? datum.value : ''")),
        y=alt.Y(f"{y}:O", sort=y_sort, axis=alt.Axis(title=y_title, labelColor=INK2, ticks=False, domain=False, labelOverlap=False)),
        color=alt.Color(f"{val}:Q", scale=alt.Scale(range=[SEQ_BLUE[0], SEQ_BLUE[3], SEQ_BLUE[6]]),
                        legend=alt.Legend(orient="bottom", title=None, gradientLength=160, gradientThickness=8,
                                          labelColor=INK2, direction="horizontal")),
        tooltip=[alt.Tooltip(f"{y}:O", title=y_title or y.title()), alt.Tooltip(f"{x}:O", title=x_title or x.title()),
                 alt.Tooltip(f"{val}:Q", title="Average", format=value_fmt)])
    return _style(ch.properties(height=height)).configure_axisX(domain=False)


@safe_chart
def chart_flagged_bars(df, x, y, flag, baseline=None, height=260, y_title="", value_fmt=",.2f",
                       flags=(("Normal", SEQ_BLUE[1]), ("Spike", STATUS["critical"]), ("New spend", STATUS["warning"]))):
    """Daily bars against a baseline line; flagged days take a status colour and a legend entry."""
    if df.empty:
        return None
    prefix, _ = _unit(y_title)
    dom, rng_ = [f_ for f_, _ in flags], [c for _, c in flags]
    tips = [alt.Tooltip(f"{y}:Q", title=y_title or "Value", format=value_fmt), alt.Tooltip(f"{flag}:N", title="Signal"),
            alt.Tooltip(f"{x}:T", title="Day", format="%a %d %b %Y")]
    if baseline:
        tips.insert(1, alt.Tooltip(f"{baseline}:Q", title="28-day average", format=value_fmt))
    bars = alt.Chart(df).mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3).encode(
        x=alt.X(f"yearmonthdate({x}):O", scale=alt.Scale(paddingInner=.3),
                axis=alt.Axis(title=None, format="%d %b", formatType="time", labelAngle=0, labelOverlap="greedy",
                              labelColor=INK2, grid=False, labelPadding=8)),
        y=alt.Y(f"{y}:Q", axis=_axis(y_title, prefix=prefix)),
        color=alt.Color(f"{flag}:N", scale=alt.Scale(domain=dom, range=rng_), legend=LEGEND(symbolType="square", columns=len(dom))),
        tooltip=tips)
    layers = [bars]
    if baseline:
        layers.append(alt.Chart(df).mark_line(color=INK2, strokeWidth=1.5, interpolate="monotone").encode(
            x=f"yearmonthdate({x}):O", y=f"{baseline}:Q"))
    return _style(alt.layer(*layers).properties(height=height))


def kind_badge(kind):
    fg, bg = KIND_STYLE.get(kind, ("#334155", "#eef1f4"))
    return badge(kind, fg, bg)


# =============================================================================
# Recommendations: one ranked list from every advisor signal (last 30 days).
# =============================================================================
SIZE_ORDER = ["X-SMALL", "SMALL", "MEDIUM", "LARGE", "X-LARGE", "2X-LARGE", "3X-LARGE", "4X-LARGE", "5X-LARGE", "6X-LARGE"]


def _smaller(size):
    s = txt(size).upper().replace("XSMALL", "X-SMALL").replace("XLARGE", "X-LARGE")
    return SIZE_ORDER[SIZE_ORDER.index(s) - 1] if s in SIZE_ORDER and SIZE_ORDER.index(s) > 0 else None


def build_recommendations():
    f = Filters()
    end, start = f.today, f.today - timedelta(days=29)
    recs = []

    def add(kind, area, title, entity, impact_cr, why, fix, confidence="Medium", effort="Low", note="", page=None):
        recs.append(dict(id=f"{kind}:{area}:{entity}:{title}", kind=kind, area=area, title=title, entity=entity,
                         impact=numv(impact_cr), why=why, fix=fix, confidence=confidence, effort=effort,
                         note=note, page=page))

    wh30 = load("VW_WAREHOUSE_DAILY", start, end)
    credits30 = wh30.groupby("WAREHOUSE_NAME")["CREDITS_USED"].sum() if not wh30.empty else pd.Series(dtype=float)
    sizes = load("VW_WAREHOUSE_SIZING_BASELINE")
    size_of = dict(zip(sizes.get("WAREHOUSE_NAME", []), sizes.get("WAREHOUSE_SIZE", []))) if not sizes.empty else {}

    idle = load("VW_IDLE_COMPUTE", start, end)
    if not idle.empty:
        g = idle.groupby("WAREHOUSE_NAME").agg(idle=("IDLE_CREDITS", "sum"), comp=("COMPUTE_CREDITS", "sum"))
        for w, r in g.iterrows():
            share = r.idle / r.comp if r.comp > 0 else 0
            if share >= 0.3 and r.idle >= 3:
                add("Savings", "Warehouses", f"Cut idle time on {w}", w, r.idle * 0.5,
                    f"{share:.0%} of {w}'s compute in the last 30 days ran with no query attributed "
                    f"({money(r.idle)} of {money(r.comp)}).",
                    f"ALTER WAREHOUSE {sql_ident(w)} SET AUTO_SUSPEND = 60;",
                    note="Estimate assumes a 60-second auto-suspend recovers about half of the idle time. "
                         "Keep a longer suspend where users rely on the warehouse cache.", page="Warehouses")
    act = load("VW_ACTIVE_RESOURCES")
    if not act.empty:
        for _, r in act[act["STATUS_RECOMMENDATION"].astype(str).str.upper().str.startswith("UNUSED")].iterrows():
            w = r["RESOURCE_NAME"]
            add("Savings", "Warehouses", f"Suspend {w}: no queries in 7 days", w, float(r.get("CREDITS_7D", 0)) * 30 / 7,
                f"{w} was billed {money(r.get('CREDITS_7D', 0))} in the last 7 days and ran no queries.",
                f"ALTER WAREHOUSE {sql_ident(w)} SUSPEND;\n-- If nothing breaks for two weeks:\n-- DROP WAREHOUSE {sql_ident(w)};",
                confidence="High", page="Warehouses")
    sizing = load("VW_WAREHOUSE_SIZING")
    if not sizing.empty:
        for _, r in sizing.iterrows():
            w, rec = r["WAREHOUSE_NAME"], str(r.get("RECOMMENDATION", "")).upper()
            if rec.startswith("DOWNSIZE"):
                smaller = _smaller(size_of.get(w))
                if smaller:
                    add("Savings", "Warehouses", f"Downsize {w} to {smaller.title()}", w, credits30.get(w, 0) * 0.5,
                        f"Only {int(r.get('TOTAL_QUERIES', 0)):,} queries in 14 days, averaging {r.get('AVG_DURATION_SEC', 0):.1f}s. "
                        "Each size step down halves the credits per hour.",
                        f"ALTER WAREHOUSE {sql_ident(w)} SET WAREHOUSE_SIZE = '{smaller}';",
                        confidence="Low", note="Check P95 runtime for a week after the change.", page="Warehouses")
            elif "SCALE OUT" in rec or "MULTI-CLUSTER" in rec:
                add("Performance", "Warehouses", f"Add clusters to {w}", w, 0,
                    f"{r.get('PCT_QUEUED', 0):.0f}% of queries waited in queue"
                    + (f" and {r.get('REMOTE_SPILL_TB', 0):.2f} TB spilled to remote storage" if r.get("REMOTE_SPILL_TB", 0) else "") + ".",
                    f"ALTER WAREHOUSE {sql_ident(w)} SET MIN_CLUSTER_COUNT = 1 MAX_CLUSTER_COUNT = 3 SCALING_POLICY = 'STANDARD';",
                    effort="Low", page="Warehouses",
                    note=("This account is Standard edition: multi-cluster warehouses need Enterprise. Consider a larger size "
                          "or moving heavy jobs to their own warehouse instead." if account_profile().get("edition") == "Standard"
                          else "Extra clusters only bill while queries queue."))
            elif "UPSIZE" in rec and "SPILL" in rec:
                add("Performance", "Warehouses", f"Upsize {w} to stop remote spilling", w, 0,
                    f"{r.get('REMOTE_SPILL_TB', 0):.2f} TB spilled to remote storage in 14 days.",
                    f"-- One size up doubles credits per hour; check the spilling queries first\nALTER WAREHOUSE {sql_ident(w)} SET WAREHOUSE_SIZE = '<next size>';",
                    confidence="Low", effort="Medium", page="Warehouses")
    cont = load("VW_WAREHOUSE_CONTENTION_ADVISOR", start, end)
    if not cont.empty:
        locks = cont[cont["ACTION_RECOMMENDATION"].astype(str).str.upper().str.startswith("DO NOT UPSIZE")]
        for w, gdf in locks.groupby("WAREHOUSE_NAME"):
            add("Performance", "Warehouses", f"Don't upsize {w}: queries wait on locks", w, 0,
                f"On {len(gdf)} of the last 30 days, queries on {w} were blocked on transaction locks, not compute.",
                "-- Find the blocking statements\nSELECT query_id, user_name, query_text, transaction_blocked_time\n"
                "FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY\n"
                f"WHERE warehouse_name = '{w}' AND transaction_blocked_time > 0\n"
                "  AND start_time >= DATEADD(day, -7, CURRENT_TIMESTAMP())\nORDER BY transaction_blocked_time DESC LIMIT 50;",
                confidence="High", effort="Medium", page="Warehouses")
    unused = load("VW_UNUSED_OBJECTS")
    if not unused.empty:
        for _, r in unused.sort_values("TOTAL_GB", ascending=False).iterrows():
            gb = numv(r.get("TOTAL_GB"))
            usd = gb / 1024 * storage_price_tb()
            if gb < 10:
                continue
            obj = str(r["OBJECT_NAME"])
            add("Savings", "Storage", f"Drop or archive {obj.split('.')[-1]}", obj, usd / max(f.rate, 0.01),
                f"{gb:,.0f} GB with no reads in 90 days (last read {int(numv(r.get('DAYS_SINCE_ACCESS')))} days ago). "
                f"{numv(r.get('FAILSAFE_GB')):,.0f} GB of it is fail-safe, which you pay for but cannot query.",
                f"-- Confirm with the owner first; UNDROP works during time travel\nALTER TABLE {obj} SET DATA_RETENTION_TIME_IN_DAYS = 1;\nDROP TABLE {obj};",
                confidence="Medium", note=f"Storage estimate uses {f.sym}{storage_price_tb():.0f} per TB-month. Fail-safe bytes leave after 7 days.",
                page="Platform")
    dups = load("VW_DUPLICATE_QUERIES")
    if not dups.empty:
        for _, r in dups.sort_values("TOTAL_CREDITS_WASTED", ascending=False).head(3).iterrows():
            h = str(r["QUERY_PARAMETERIZED_HASH"])
            add("Savings", "Queries", f"Cache a query that ran {int(r['EXECUTION_COUNT']):,} times in 7 days", h,
                float(r["TOTAL_CREDITS_WASTED"]) * 30 / 7 * 0.5,
                f"Same query shape on {r['WAREHOUSE_NAME']}, {money(r['TOTAL_CREDITS_WASTED'])} in 7 days. "
                "Usually a dashboard tile refreshing on a timer.",
                "-- See the statement, then cache it in the BI tool or materialize it\n"
                f"SELECT query_text FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY\nWHERE query_parameterized_hash = '{h}' LIMIT 1;",
                note="Assumes half of the repeat runs can be served from a cache.", page="Queries")
    guard = load("VW_GOVERNANCE_GUARDRAILS")
    if not guard.empty:
        for _, r in guard.iterrows():
            rec, name = str(r.get("ACTION_RECOMMENDATION", "")), str(r.get("NAME", ""))
            if str(r.get("GUARDRAIL_TYPE")) == "RESOURCE_MONITOR" and rec.upper().startswith("DO NOT"):
                add("Risk", "Guardrails", f"{name} only notifies", name, 0,
                    f"{name} has no SUSPEND trigger, so a runaway workload can spend past its {r.get('CREDIT_QUOTA', 0):,.0f}-credit quota.",
                    f"ALTER RESOURCE MONITOR {sql_ident(name)} SET\n  TRIGGERS ON 80 PERCENT DO NOTIFY\n           ON 100 PERCENT DO SUSPEND\n           ON 110 PERCENT DO SUSPEND_IMMEDIATE;",
                    confidence="High", page="Budget & forecast")
            if str(r.get("GUARDRAIL_TYPE")) == "BUDGET" and numv(r.get("PCT_USED")) >= 90:
                add("Risk", "Guardrails", f"Budget {name} is {r.get('PCT_USED'):.0f}% used", name, 0,
                    "The monthly budget is nearly spent.", "-- Review the top movers on the Overview page", confidence="High",
                    page="Budget & forecast")
    tasks = load("VW_TASK_HEALTH")
    if not tasks.empty:
        for _, r in tasks[tasks["STATE"].astype(str).str.upper().eq("FAILED")].iterrows():
            t = f"{r['DATABASE_NAME']}.{r['SCHEMA_NAME']}.{r['TASK_NAME']}"
            add("Reliability", "Pipelines", f"Task {r['TASK_NAME']} is failing", t, 0,
                f"{int(r.get('RUNS_14D', 0))} failed runs in 14 days. Failed runs still consume credits.",
                f"SELECT scheduled_time, error_code, error_message\nFROM SNOWFLAKE.ACCOUNT_USAGE.TASK_HISTORY\n"
                f"WHERE database_name = '{r['DATABASE_NAME']}' AND name = '{r['TASK_NAME']}' AND state = 'FAILED'\nORDER BY scheduled_time DESC LIMIT 20;",
                confidence="High", effort="Medium", page="Platform")
    prune = load("VW_PRUNING_AND_OPTIMA_ADVISOR")
    if not prune.empty:
        for _, r in prune[prune["ACTION_RECOMMENDATION"].astype(str).str.match(r"^DO (?!NOT)")].sort_values(
                "PARTITIONS_SCANNED", ascending=False).head(3).iterrows():
            tbl = f"{r['DATABASE_NAME']}.{r['SCHEMA_NAME']}.{r['TABLE_NAME']}"
            add("Performance", "Queries", f"Improve pruning on {r['TABLE_NAME']}.{r['COLUMN_NAME']}", tbl, 0,
                f"Filters on {r['COLUMN_NAME']} pruned only {r['PRUNE_EFFICIENCY_PCT']:.0f}% of partitions across "
                f"{int(r['TOTAL_QUERIES']):,} queries in 30 days.",
                f"ALTER TABLE {tbl} CLUSTER BY ({r['COLUMN_NAME']});\n-- or for point lookups:\n"
                f"-- ALTER TABLE {tbl} ADD SEARCH OPTIMIZATION ON EQUALITY({r['COLUMN_NAME']});",
                confidence="Low", effort="Medium", note="Clustering adds serverless credits. Check that query savings outweigh them.",
                page="Queries")
    ident = load("VW_IDENTITY_POSTURE")
    idle_u = load("VW_IDLE_USERS")
    if not ident.empty:
        people = ident[ident["USER_TYPE"].astype(str).str.upper().isin(["PERSON", "NONE", ""]) | ident["USER_TYPE"].isna()]
        nomfa = people[~people["HAS_MFA"].astype(bool) & ~people["DISABLED"].astype(bool)]
        if len(nomfa):
            add("Risk", "Access", f"{len(nomfa)} people can sign in without MFA", "Users", 0,
                "Interactive users without MFA: " + ", ".join(nomfa["USER_NAME"].astype(str).head(5)) + ("…" if len(nomfa) > 5 else "") + ".",
                "-- Require MFA for people through an authentication policy\nCREATE AUTHENTICATION POLICY IF NOT EXISTS require_mfa\n"
                "  MFA_ENROLLMENT = REQUIRED;\nALTER ACCOUNT SET AUTHENTICATION POLICY require_mfa;",
                confidence="High", effort="Medium", page="Access")
    if not idle_u.empty:
        stale = idle_u[idle_u["STATUS"].astype(str).isin(["DORMANT_90D+", "NEVER_LOGGED_IN"])]
        if len(stale):
            add("Risk", "Access", f"Disable {len(stale)} dormant accounts", "Users", 0,
                "No login in 90+ days or never logged in: " + ", ".join(stale["USER_NAME"].astype(str).head(5)) + ".",
                "\n".join(f"ALTER USER {sql_ident(u)} SET DISABLED = TRUE;" for u in stale["USER_NAME"].astype(str).head(10)),
                confidence="Medium", page="Access")
    df = pd.DataFrame(recs)
    if df.empty:
        return df
    order = {"Savings": 0, "Risk": 1, "Performance": 2, "Reliability": 3}
    df["k"] = df["kind"].map(order)
    return df.sort_values(["impact", "k"], ascending=[False, True]).drop(columns="k").reset_index(drop=True)


# =============================================================================
# Pages
# =============================================================================
PAGES = {}  # title -> st.Page, filled at start-up so pages can link to each other


def link(title, label=None, icon=None):
    page = PAGES.get(title)
    if page is not None:
        st.page_link(page, label=label or f"Open {title}", icon=icon or ":material/arrow_forward:")


def movers_html(cur, prev, key, val, f, limit=5):
    a = cur.groupby(key)[val].sum()
    b = prev.groupby(key)[val].sum()
    d = pd.concat([a.rename("cur"), b.rename("prev")], axis=1).fillna(0)
    d["chg"] = d.cur - d.prev
    d = d[d.chg.abs() > 1e-9]
    if d.empty:
        return "<div class='ci-note'>No comparable change in this period.</div>"
    top = pd.concat([d.sort_values("chg", ascending=False).head(limit), d.sort_values("chg").head(2)])
    top = top[~top.index.duplicated()].sort_values("chg", ascending=False)
    rows = []
    for name, r in top.iterrows():
        cls, arrow = ("ci-up", "▲") if r.chg > 0 else ("ci-down", "▼")
        pct = pct_change(r.cur, r.prev)
        pct_s = f" ({pct:+.0f}%)" if pct is not None else " (new)"
        rows.append(f"<div class='ci-mover'><span>{name}</span>"
                    f"<span class='{cls}'>{arrow} {money(abs(r.chg), f)}{pct_s}</span></div>")
    return "".join(rows)


@st.fragment
def movers_panel(cur, prev, f):
    """Switching between services and warehouses re-runs only this panel."""
    by = st.segmented_control("Changed by", ["Service", "Warehouse"], default="Service",
                              key="ov_movers", label_visibility="collapsed") or "Service"
    if by == "Service":
        md(st, movers_html(cur, prev, "SERVICE", "TOTAL_CREDITS", f), unsafe_allow_html=True)
    else:
        whd = load("VW_WAREHOUSE_DAILY", f.fetch_start, f.end)
        md(st, movers_html(between(whd, "USAGE_DATE", f.start, f.end), between(whd, "USAGE_DATE", f.pstart, f.pend),
                           "WAREHOUSE_NAME", "CREDITS_USED", f), unsafe_allow_html=True)
    link("Explorer", "Break it down in Explorer")


def page_overview():
    f = Filters()
    month_start = f.today.replace(day=1)
    svc = load("VW_COST_BY_SERVICE", min(f.fetch_start, month_start - timedelta(days=15), f.start - timedelta(days=30)), f.end)
    if svc.empty:
        empty_for("VW_COST_BY_SERVICE", f, "metered usage")
        return
    svc = svc.assign(CATEGORY=svc["SERVICE_TYPE"].map(service_category), SERVICE=svc["SERVICE_TYPE"].map(service_label))
    cur = between(svc, "USAGE_DATE", f.start, f.end)
    prev = between(svc, "USAGE_DATE", f.pstart, f.pend)
    total, ptotal = num(cur, "TOTAL_CREDITS"), num(prev, "TOTAL_CREDITS")
    day_totals = svc.groupby("USAGE_DATE")["TOTAL_CREDITS"].sum().sort_index()
    complete = day_totals[day_totals.index < pd.Timestamp(f.today)]
    last7, prior7 = complete.tail(7), complete.iloc[-14:-7] if len(complete) >= 14 else complete.iloc[:0]
    pace = float(last7.mean()) if len(last7) >= 5 else None
    pace_prev = float(prior7.mean()) if len(prior7) >= 5 else None
    days_in_month = (_add_months(month_start, 1) - timedelta(days=1)).day
    mtd_complete = float(complete[complete.index >= pd.Timestamp(month_start)].sum())
    forecast = mtd_complete + pace * (days_in_month - f.today.day + 1) if pace is not None else None
    guard = load("VW_GOVERNANCE_GUARDRAILS")
    budget = None
    if not guard.empty and "GUARDRAIL_TYPE" in guard.columns:
        b = guard[guard["GUARDRAIL_TYPE"].astype(str).eq("BUDGET")]
        budget = float(b["CREDIT_QUOTA"].iloc[0]) if not b.empty and pd.notna(b["CREDIT_QUOTA"].iloc[0]) else None
    budget = st.session_state.get("budget_override") or budget
    recs = build_recommendations()
    savings = recs.loc[recs["kind"].eq("Savings"), "impact"].sum() if not recs.empty else 0.0

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi(f"Spend · {f.label}", money(total, f), delta_text(total, ptotal, f),
            help=(f"Billed credits {f.range_text}, all services, after the daily cloud-services rebate: the figure on your invoice "
                  f"and in Snowsight." if f.basis == "Billed" else
                  f"Metered credits {f.range_text}, all services, before the cloud-services rebate."),
            spark=scale(cur.groupby("USAGE_DATE")["TOTAL_CREDITS"].sum().values, f), alt=alt_money(total, f))
    with c2:
        kpi("Daily run-rate", f"{money(pace, f)}/day" if pace is not None else "—",
            f"{pct_change(pace, pace_prev):+.1f}% vs prior 7 days" if pace and pace_prev else None,
            help="Average of the last 7 complete days. Today is excluded because it is still being metered.",
            spark=scale(complete.tail(30).values, f), alt=alt_money(pace, f) and alt_money(pace, f) + "/day")
    with c3:
        if forecast is None:
            kpi("Month-end forecast", "—", help="Needs at least 5 complete days of recent data.")
        elif budget:
            kpi("Month-end forecast", money(forecast, f), f"{forecast / budget * 100:.0f}% of {money(budget, f)} budget",
                tone="bad" if forecast > budget else "good", alt=alt_money(forecast, f),
                help="Spend so far this month plus the 7-day run-rate for the remaining days. A pace scenario, not a promise.")
        else:
            kpi("Month-end forecast", money(forecast, f), alt=alt_money(forecast, f),
                help="Spend so far this month plus the 7-day run-rate for the remaining days. Set a budget on Budget & forecast.")
    with c4:
        n_sav = int(recs["kind"].eq("Savings").sum()) if not recs.empty else 0
        kpi("Savings found", f"{money(savings, f)}/mo", f"{n_sav} actions ready" if n_sav else None, good_when="up",
            tone="good" if n_sav else None, alt=alt_money(savings, f) and alt_money(savings, f) + "/mo",
            help="Sum of estimated monthly savings on the Savings page. Estimates, not guarantees.")

    anomalies = load("VW_COST_ANOMALIES", f.start, f.end)
    if not anomalies.empty:
        spikes = anomalies[anomalies["ANOMALY_FLAG"].astype(str).eq("SPIKE")].sort_values("Z_SCORE", ascending=False)
        if len(spikes):
            s0 = spikes.iloc[0]
            ratio = s0["DAILY_CREDITS"] / s0["AVG_14D"] if s0.get("AVG_14D") else None
            with _container(_seq("ci-attn")):
                a, b = st.columns([5, 1.3], vertical_alignment="center")
                md(a, f"<div class='ci-alert'>{status_badge('Cost spike')}<b>{len(spikes)} spike{'s' if len(spikes) != 1 else ''} "
                      f"in this period.</b> Largest: <b>{s0['WAREHOUSE_NAME']}</b> on {pd.Timestamp(s0['USAGE_DATE']):%d %b}, "
                      f"{money(s0['DAILY_CREDITS'], f)}" + (f", {ratio:.1f}× its usual day.</div>" if ratio else ".</div>"),
                   unsafe_allow_html=True)
                with b:
                    link("Budget & forecast", "Investigate")

    left, right = st.columns([2.1, 1], gap="medium")
    grain = grain_for(f.days)
    with left, card("Spend by category", f"{grain_word(grain)} totals · {f.range_text}"
                    + (" · dashed line is the previous period" if f.compare and grain == "Day" else "")):
        data = cur.assign(BUCKET=bucket(cur["USAGE_DATE"], grain)).groupby(["BUCKET", "CATEGORY"], as_index=False)["TOTAL_CREDITS"].sum()
        data["VALUE"] = scale(data["TOTAL_CREDITS"], f)
        prev_line = None
        if f.compare and grain == "Day" and not prev.empty:
            offset = pd.Timestamp(f.start) - pd.Timestamp(f.pstart)
            prev_line = prev.groupby("USAGE_DATE", as_index=False)["TOTAL_CREDITS"].sum()
            prev_line["BUCKET"] = prev_line["USAGE_DATE"] + offset
            prev_line = prev_line[prev_line["BUCKET"] <= pd.Timestamp(f.end)]
            prev_line["VALUE"] = scale(prev_line["TOTAL_CREDITS"], f)
            prev_line["PREV_LABEL"] = prev_line["USAGE_DATE"].dt.strftime("%d %b %Y")
        order = [c for c in CATEGORY_COLORS if c in set(data["CATEGORY"])]
        show(chart_stacked(data, "BUCKET", "VALUE", "CATEGORY", grain, CATEGORY_COLORS, order, height=310,
                           prev=prev_line, y_title=unit_title(f)))
    with right, card("What changed", f"Largest movers vs {f.prev_text}" if f.compare else "Turn on Compare under Period to see changes"):
        if f.compare:
            movers_panel(cur, prev, f)

    with card("Top opportunities", "Ranked by estimated monthly savings, last 30 days. The full list is on Savings."):
        if recs.empty:
            st.caption("No recommendations right now. Data health shows whether every advisor view loaded.")
        else:
            for _, r in recs.head(3).iterrows():
                a, b = st.columns([5, 1.2], vertical_alignment="top")
                md(a, f"{kind_badge(r['kind'])}<span class='ci-rec-title'>{r['title']}</span>"
                           f"<div class='ci-rec-why'>{r['why']}</div>", unsafe_allow_html=True)
                alt = alt_money(r["impact"], f) if r["impact"] > 0 else None
                md(b, f"<div class='ci-impact'>{money(r['impact'], f) + '/mo' if r['impact'] > 0 else '—'}"
                           f"<small>{(alt + ' · ') if alt else ''}{r['confidence']} confidence</small></div>", unsafe_allow_html=True)
                with a.popover("SQL fix", icon=":material/content_copy:"):
                    st.code(r["fix"], language="sql")
                    if r["note"]:
                        st.caption(r["note"])
            link("Savings", f"See all {len(recs)} recommendations")


# -----------------------------------------------------------------------------
# Explorer — AWS Cost Explorer pattern: one chart, any dimension, any grain.
# -----------------------------------------------------------------------------
DIMENSIONS = {
    "Service": ("VW_COST_BY_SERVICE", "SERVICE_TYPE", "TOTAL_CREDITS", "Every metered credit, by Snowflake service."),
    "Category": ("VW_COST_BY_SERVICE", "SERVICE_TYPE", "TOTAL_CREDITS", "Services grouped into compute, cloud services, serverless, AI and containers."),
    "Warehouse": ("VW_WAREHOUSE_DAILY", "WAREHOUSE_NAME", "CREDITS_USED", "Warehouse compute plus its cloud services. Serverless and AI are excluded."),
    "User": ("VW_USER_COSTS", "USER_NAME", "TOTAL_CREDITS", "Query-attributed warehouse compute. Idle warehouse time belongs to no user, so the total is lower than warehouse spend."),
    "Cost center": ("VW_CHARGEBACK", "COST_CENTER", "CREDITS_USED", "Warehouse credits by the COST_CENTER, TEAM or DEPARTMENT tag. UNTAGGED cannot be charged back."),
    "Project": ("VW_CHARGEBACK", "PROJECT", "CREDITS_USED", "Warehouse credits by PROJECT tag."),
    "Environment": ("VW_CHARGEBACK", "ENVIRONMENT", "CREDITS_USED", "Warehouse credits by ENVIRONMENT tag."),
    "AI product": ("VW_CORTEX_AI_USAGE", "SERVICE_TYPE", "CREDITS_USED", "Cortex and AI metering only. Containers are excluded."),
}


@st.fragment
def explorer_body():
    st.session_state["_ui_seq"] = 500
    f = Filters()
    dim = st.pills("Group by", list(DIMENSIONS), default="Service", key="ex_dim") or "Service"
    c2, c3, c4 = st.columns([1.6, 1.4, 1], vertical_alignment="bottom")
    with c2:
        grain_pick = st.segmented_control("Granularity", ["Auto", "Day", "Week", "Month"], default="Auto", key="ex_grain") or "Auto"
    with c3:
        kind = st.segmented_control("Chart", ["Bars", "Lines", "Area"], default="Bars", key="ex_kind") or "Bars"
    with c4:
        top_n = st.selectbox("Show", ["Top 5", "Top 10", "All"], index=1, key="ex_top")
    view, key, val, note = DIMENSIONS[dim]
    df = load(view, f.fetch_start, f.end)
    if df.empty or key not in df.columns:
        empty_for(view, f, f"{dim.lower()} spend")
        return
    if dim == "AI product":
        df = df[df[key].map(service_category).eq("AI / Cortex")]
    df = df.assign(ITEM=(df[key].map(service_category) if dim == "Category"
                         else df[key].map(service_label) if dim in ("Service", "AI product")
                         else df[key].fillna("Unknown").astype(str)))
    cur = between(df, "USAGE_DATE", f.start, f.end)
    prev = between(df, "USAGE_DATE", f.pstart, f.pend)
    totals = cur.groupby("ITEM")[val].sum().sort_values(ascending=False)
    if totals.empty:
        empty_for(view, f, f"{dim.lower()} spend")
        return
    limit = {"Top 5": 5, "Top 10": 10}.get(top_n)
    keep = list(totals.index[:limit]) if limit else list(totals.index)
    focus_key = f"ex_focus_{dim}"
    pending = st.session_state.pop("ex_pending_focus", None)
    if pending is not None:
        st.session_state[focus_key] = [pending]
    focus = st.multiselect("Filter", list(totals.index), key=focus_key, placeholder=f"All {dim.lower()}s",
                           label_visibility="collapsed")
    if focus:
        cur, prev, keep = cur[cur["ITEM"].isin(focus)], prev[prev["ITEM"].isin(focus)], focus
    grain = grain_for(f.days) if grain_pick == "Auto" else grain_pick
    plot = cur.assign(SERIES=np.where(cur["ITEM"].isin(keep), cur["ITEM"], "Other"),
                      BUCKET=bucket(cur["USAGE_DATE"], grain))
    plot = plot.groupby(["BUCKET", "SERIES"], as_index=False)[val].sum()
    plot["VALUE"] = scale(plot[val], f)
    order = [k for k in keep if k in set(plot["SERIES"])] + (["Other"] if "Other" in set(plot["SERIES"]) else [])
    colors = dict(CATEGORY_COLORS) if dim == "Category" else dict(SERVICE_COLORS) if dim == "Service" else {}
    colors["Other"] = OTHER
    total, ptotal = num(cur, val), num(prev, val)
    with card():
        a, b = st.columns([3, 1])
        md(a, f"<div class='ci-h' style='font-size:1.35rem'>{money(total, f, compact=False)} <span class='ci-note'>· {dim.lower()} · {f.range_text}</span></div>",
                   unsafe_allow_html=True)
        if f.compare and ptotal:
            p = pct_change(total, ptotal)
            md(b, f"<div style='text-align:right' class='{'ci-up' if p > 0 else 'ci-down'}'>"
                       f"{p:+.1f}% vs previous ({money(ptotal, f)})</div>", unsafe_allow_html=True)
        st.caption(note + (f" The first and last {grain.lower()} can be partial, so they may look low." if grain != "Day" else ""))
        show(chart_stacked(plot, "BUCKET", "VALUE", "SERIES", grain, colors or None, None if dim != "Category" else order,
                           height=330, kind={"Bars": "bar", "Lines": "line", "Area": "area"}[kind], y_title=unit_title(f)))
    # Breakdown table: select a row to focus the chart on it.
    cur_t = cur.groupby("ITEM")[val].sum()
    prev_t = prev.groupby("ITEM")[val].sum()
    trend = cur.assign(B=bucket(cur["USAGE_DATE"], grain)).pivot_table(index="ITEM", columns="B", values=val, aggfunc="sum").fillna(0)
    tbl = pd.DataFrame({dim: cur_t.index, "Spend": scale(cur_t.values, f)})
    tbl["Share"] = tbl["Spend"] / tbl["Spend"].sum() * 100 if tbl["Spend"].sum() else 0
    tbl["Previous"] = scale(tbl[dim].map(prev_t).fillna(0).values, f)
    tbl["Change %"] = np.where(tbl["Previous"] > 0, (tbl["Spend"] - tbl["Previous"]) / tbl["Previous"] * 100, np.nan)
    tbl["Trend"] = tbl[dim].map(lambda k: list(np.round(scale(trend.loc[k].values, f), 3)) if k in trend.index else [])
    tbl = tbl.sort_values("Spend", ascending=False).reset_index(drop=True)
    unit = "$" if f.usd else ""
    cfg = {
        "Spend": st.column_config.NumberColumn(format=f"{unit}%.2f" if f.usd else "%.2f cr"),
        "Share": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
        "Previous": st.column_config.NumberColumn(format=f"{unit}%.2f" if f.usd else "%.2f cr"),
        "Change %": st.column_config.NumberColumn(format="%+.1f%%"),
        "Trend": st.column_config.LineChartColumn(f"Trend ({grain.lower()})", width="medium"),
    }
    if not f.compare:
        tbl = tbl.drop(columns=["Previous", "Change %"])
    with card(f"Breakdown by {dim.lower()}", "Select a row to focus the chart on it. Clear the filter above to see everything again."):
        ev = table(tbl, cfg, key=f"ex_tbl_{dim}", select=True)
    rows = getattr(getattr(ev, "selection", None), "rows", []) if ev is not None else []
    if rows:
        picked = tbl.iloc[rows[0]][dim]
        if focus != [picked]:
            st.session_state["ex_pending_focus"] = picked
            st.rerun(scope="fragment")
    st.download_button("Download CSV", tbl.drop(columns=["Trend"]).to_csv(index=False).encode(),
                       file_name=f"spend_by_{dim.lower().replace(' ', '_')}_{f.start}_{f.end}.csv",
                       mime="text/csv", icon=":material/download:")


def page_explorer():
    explorer_body()


# -----------------------------------------------------------------------------
# Savings — Trusted Advisor / Vantage pattern: one ranked inbox.
# -----------------------------------------------------------------------------
def _dismiss(rec_id):
    st.session_state.setdefault("dismissed", set()).add(rec_id)


def _restore(rec_id):
    st.session_state.setdefault("dismissed", set()).discard(rec_id)


def page_savings():
    f = Filters()
    recs = build_recommendations()
    if recs.empty:
        empty("No recommendations right now",
              "Either the advisors found nothing, or their views did not load. Data health lists every source.")
        return
    dismissed = st.session_state.setdefault("dismissed", set())
    live = recs[~recs["id"].isin(dismissed)]
    sav = live[live["kind"].eq("Savings")]
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Potential savings", f"{money(sav['impact'].sum(), f)}/mo", alt=alt_money(sav['impact'].sum(), f),
            help="Sum of estimated monthly savings across open Savings items, based on the last 30 days.")
    with c2:
        kpi("Yearly equivalent", money(sav["impact"].sum() * 12, f), help="Monthly estimate × 12.",
            alt=alt_money(sav["impact"].sum() * 12, f))
    with c3:
        quick = sav[sav["effort"].eq("Low")]
        kpi("Quick wins", f"{len(quick)}", f"{money(quick['impact'].sum(), f)}/mo" if len(quick) else None, good_when="up",
            help="Savings items that are a one-line change.")
    with c4:
        kpi("Risks to fix", f"{int(live['kind'].isin(['Risk', 'Reliability']).sum())}",
            help="Guardrails, access and failing pipelines. These protect spend rather than cut it.")
    if not live.empty:
        script = ["-- Cost Intelligence: suggested fixes, generated " + f"{today_utc():%Y-%m-%d}",
                  "-- Review every statement before running it. This app never runs them.", ""]
        for _, r in live.iterrows():
            script += [f"-- [{r['kind']}] {r['title']}" + (f"  (~{money(r['impact'], f)}/mo)" if r["impact"] > 0 else ""),
                       f"-- {r['why']}", str(r["fix"]).rstrip(), ""]
        st.download_button("Download all fixes as one SQL script", "\n".join(script), file_name="cost_fixes.sql",
                           mime="text/plain", icon=":material/download:",
                           help="Every open recommendation's statement, with its reason as a comment.")
    a, b = st.columns([4, 1.4], vertical_alignment="bottom")
    with a:
        kinds = st.pills("Show", ["Savings", "Performance", "Risk", "Reliability"], selection_mode="multi",
                         default=["Savings", "Performance", "Risk", "Reliability"], key="sv_kinds")
    with b:
        show_dismissed = st.toggle(f"Show dismissed ({len(dismissed & set(recs['id']))})", key="sv_show_dismissed")
    view = recs if show_dismissed else live
    view = view[view["kind"].isin(kinds or [])]
    if view.empty:
        empty("Nothing to show with these filters")
    for i, r in view.iterrows():
        with _container(_seq("ci-card")):
            c1, c2, c3 = st.columns([6, 1.5, 1.2], vertical_alignment="top")
            md(c1, f"{kind_badge(r['kind'])}{badge(r['area'], '#475569', '#eef1f4')}"
                        f"<div class='ci-rec-title' style='margin-top:6px'>{r['title']}</div>"
                        f"<div class='ci-rec-why'>{r['why']}</div>", unsafe_allow_html=True)
            md(c2, f"<div class='ci-impact'>{money(r['impact'], f) + '/mo' if r['impact'] > 0 else '—'}"
                        f"<small>{r['confidence']} confidence · {r['effort']} effort</small></div>", unsafe_allow_html=True)
            with c3:
                if r["id"] in dismissed:
                    st.button("Restore", key=f"rs_{i}", on_click=_restore, args=(r["id"],), use_container_width=True)
                else:
                    st.button("Dismiss", key=f"ds_{i}", on_click=_dismiss, args=(r["id"],), use_container_width=True,
                              help="Hide this item for the rest of this session.")
            with st.expander("How to fix"):
                st.code(r["fix"], language="sql")
                if r["note"]:
                    st.caption(r["note"])
                if r.get("page"):
                    link(r["page"], f"See the evidence on {r['page']}")
    st.caption("This app is read-only: it never runs these statements. Copy them, review them, and run them yourself "
               "with a role that owns the object. Dismissed items stay hidden until you close the browser tab.")


# -----------------------------------------------------------------------------
# Warehouses — master/detail: scan every warehouse, open one.
# -----------------------------------------------------------------------------
def verdict(rec, idle_pct, unused):
    s = txt(rec).upper()
    if unused:
        return "Unused"
    if s.startswith("UPSIZE + MULTI"):
        return "Upsize + add clusters"
    if "SCALE OUT" in s:
        return "Add clusters"
    if s.startswith("UPSIZE"):
        return "Upsize"
    if s.startswith("DOWNSIZE"):
        return "Downsize"
    if idle_pct is not None and idle_pct >= 40:
        return "Mostly idle"
    return "OK" if s.startswith("OK") or not s else s.title()


DOW = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]  # Snowflake EXTRACT(DOW) is 0 = Sunday


def page_warehouses():
    f = Filters()
    wh = load("VW_WAREHOUSE_DAILY", f.fetch_start, f.end)
    if wh.empty:
        empty_for("VW_WAREHOUSE_DAILY", f, "warehouse metering")
        return
    cur, prev = between(wh, "USAGE_DATE", f.start, f.end), between(wh, "USAGE_DATE", f.pstart, f.pend)
    idle = load("VW_IDLE_COMPUTE", f.start, f.end)
    waste, sizing = load("VW_WASTE_SCORE"), load("VW_WAREHOUSE_SIZING")
    base, act = load("VW_WAREHOUSE_SIZING_BASELINE"), load("VW_ACTIVE_RESOURCES")
    look = lambda df, col, key="WAREHOUSE_NAME": dict(zip(df[key], df[col])) if not df.empty and col in df.columns and key in df.columns else {}
    size_of, eff_of = look(base, "WAREHOUSE_SIZE"), look(waste, "EFFICIENCY_SCORE")
    q_of, p95_of, rec_of = look(sizing, "PCT_QUEUED"), look(sizing, "P95_DURATION_SEC"), look(sizing, "RECOMMENDATION")
    unused = set(act.loc[act["STATUS_RECOMMENDATION"].astype(str).str.upper().str.startswith("UNUSED"), "RESOURCE_NAME"]) if not act.empty else set()
    ig = idle.groupby("WAREHOUSE_NAME")[["IDLE_CREDITS", "COMPUTE_CREDITS"]].sum() if not idle.empty else pd.DataFrame()
    spend, pspend = cur.groupby("WAREHOUSE_NAME")["CREDITS_USED"].sum(), prev.groupby("WAREHOUSE_NAME")["CREDITS_USED"].sum()
    grain = grain_for(f.days)
    trend = cur.assign(B=bucket(cur["USAGE_DATE"], grain)).pivot_table(index="WAREHOUSE_NAME", columns="B", values="CREDITS_USED", aggfunc="sum").fillna(0)
    rows = []
    for w in spend.sort_values(ascending=False).index:
        ip = (ig.loc[w, "IDLE_CREDITS"] / ig.loc[w, "COMPUTE_CREDITS"] * 100) if w in ig.index and ig.loc[w, "COMPUTE_CREDITS"] else None
        rows.append({"Warehouse": w, "Size": str(size_of.get(w, "")).title(), "Spend": scale(spend[w], f),
                     "Change %": pct_change(spend[w], pspend.get(w)) if f.compare else None,
                     "Idle %": ip, "Efficiency": eff_of.get(w), "Queued %": q_of.get(w), "P95 s": p95_of.get(w),
                     "Verdict": verdict(rec_of.get(w), ip, w in unused),
                     "Trend": list(np.round(scale(trend.loc[w].values, f), 3)) if w in trend.index else []})
    tbl = pd.DataFrame(rows)
    idle_total = num(idle, "IDLE_CREDITS")
    comp_total = num(idle, "COMPUTE_CREDITS")
    eff_w = (tbl.dropna(subset=["Efficiency"]).eval("Efficiency * Spend").sum() / tbl.dropna(subset=["Efficiency"])["Spend"].sum()
             if tbl["Efficiency"].notna().any() and tbl.dropna(subset=["Efficiency"])["Spend"].sum() else None)
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Warehouse spend", money(spend.sum(), f), delta_text(spend.sum(), pspend.sum(), f),
            spark=scale(cur.groupby("USAGE_DATE")["CREDITS_USED"].sum().values, f), help="Compute plus cloud services, all warehouses.", alt=alt_money(spend.sum(), f))
    with c2:
        kpi("Idle compute", money(idle_total, f), f"{idle_total / comp_total * 100:.0f}% of compute" if comp_total else None,
            tone="bad" if comp_total and idle_total / comp_total > .2 else None, alt=alt_money(idle_total, f),
            help="Compute billed while no query was attributed: auto-suspend gaps and warm-up time.")
    with c3:
        kpi("Efficiency (spend-weighted)", f"{eff_w:.0f}/100" if eff_w is not None else "—", good_when="up",
            help="VW_WASTE_SCORE, last 14 days, weighted by each warehouse's spend.")
    with c4:
        kpi("Need attention", f"{int((tbl['Verdict'] != 'OK').sum())} of {len(tbl)}",
            help="Warehouses whose sizing verdict is not OK, or that are idle or unused.")
    unit = "$" if f.usd else ""
    cfg = {
        "Spend": st.column_config.NumberColumn(format=f"{unit}%.1f" if f.usd else "%.1f cr"),
        "Change %": st.column_config.NumberColumn(format="%+.0f%%"),
        "Idle %": st.column_config.ProgressColumn(format="%.0f%%", min_value=0, max_value=100),
        "Efficiency": st.column_config.ProgressColumn(format="%.0f", min_value=0, max_value=100),
        "Queued %": st.column_config.NumberColumn(format="%.1f%%"),
        "P95 s": st.column_config.NumberColumn(format="%.1f"),
        "Trend": st.column_config.LineChartColumn(f"Trend ({grain.lower()})"),
    }
    with card("All warehouses", f"Ranked by spend · {f.range_text}. Select a row to open that warehouse below."):
        ev = table(tbl, cfg, key="wh_tbl", select=True)
    sel_rows = getattr(getattr(ev, "selection", None), "rows", []) if ev is not None else []
    w = tbl.iloc[sel_rows[0]]["Warehouse"] if sel_rows else tbl.iloc[0]["Warehouse"]
    r = tbl[tbl["Warehouse"] == w].iloc[0]
    with card(f"{w}", f"{r['Size'] or 'Size unknown'} · verdict: {r['Verdict']} · {f.range_text}"):
        d1, d2 = st.columns([1.6, 1], gap="medium")
        with d1:
            section("Useful vs idle compute", "Query compute is work attributed to queries. Idle is billed time with no query running.")
            wi = idle[idle["WAREHOUSE_NAME"] == w] if not idle.empty else idle
            if wi.empty:
                empty_for("VW_IDLE_COMPUTE", f, "idle-compute rows")
            else:
                m = wi.assign(BUCKET=bucket(wi["USAGE_DATE"], grain)).groupby("BUCKET", as_index=False)[
                    ["QUERY_CREDITS", "IDLE_CREDITS", "CLOUD_SERVICES_CREDITS"]].sum()
                m = m.melt("BUCKET", var_name="PART", value_name="CR")
                m["PART"] = m["PART"].map({"QUERY_CREDITS": "Query compute", "IDLE_CREDITS": "Idle", "CLOUD_SERVICES_CREDITS": "Cloud services"})
                m["VALUE"] = scale(m["CR"], f)
                show(chart_stacked(m, "BUCKET", "VALUE", "PART", grain,
                                   {"Query compute": SERIES[0], "Idle": SERIES[1], "Cloud services": SERIES[2]},
                                   ["Query compute", "Idle", "Cloud services"], height=250, y_title=unit_title(f)))
        with d2:
            section("When it burns credits", "Average credits per hour, last 30 days")
            ph = load("VW_PEAK_HOURS")
            ph = ph[ph["WAREHOUSE_NAME"] == w] if not ph.empty else ph
            if ph.empty:
                empty_for("VW_PEAK_HOURS")
            else:
                ph = ph.dropna(subset=["DAY_OF_WEEK", "HOUR_OF_DAY"])
                ph = ph.assign(DAY=ph["DAY_OF_WEEK"].astype(int).map(lambda d: DOW[d % 7]), HOUR=ph["HOUR_OF_DAY"].astype(int))
                show(chart_heatmap(ph, "HOUR", "DAY", "AVG_CREDITS", "Hour of day (account time zone)", None,
                                   ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], height=210))
        advice = []
        recs = build_recommendations()
        if not recs.empty:
            for _, rr in recs[recs["entity"].eq(w)].iterrows():
                advice.append(f"{kind_badge(rr['kind'])}**{rr['title']}** — {rr['why']}")
        cont = load("VW_WAREHOUSE_CONTENTION_ADVISOR", f.today - timedelta(days=29), f.today)
        if not cont.empty and w in set(cont["WAREHOUSE_NAME"]):
            cw = cont[cont["WAREHOUSE_NAME"] == w]
            top_rec = cw["ACTION_RECOMMENDATION"].mode().iloc[0]
            advice.append(f"{badge('Load', '#334155', '#eef1f4')}Most days (30d): {top_rec}. "
                          f"Avg running {cw['AVG_RUNNING_QUERIES'].mean():.2f}, queued {cw['AVG_QUEUED_LOAD'].mean():.2f}, "
                          f"blocked on locks {cw['AVG_BLOCKED_ON_LOCKS'].mean():.2f}.")
        ev_df = load("VW_WAREHOUSE_EVENTS", f.start, f.end)
        if not ev_df.empty:
            res = ev_df[(ev_df["WAREHOUSE_NAME"] == w) & ev_df["EVENT_NAME"].astype(str).str.contains("RESUME")]
            if len(res):
                per_day = res.groupby("USAGE_DATE")["EVENT_COUNT"].sum().mean()
                tip = " Frequent resumes empty the local cache and each one bills at least 60 seconds." if per_day > 15 else ""
                advice.append(f"{badge('Events', '#334155', '#eef1f4')}Resumes about **{per_day:.0f} times a day**.{tip}")
        md(st, "<div class='ci-kicker'>What to do</div>", unsafe_allow_html=True)
        md(st, "\n\n".join(advice) if advice else "Nothing flagged for this warehouse.", unsafe_allow_html=True)


# -----------------------------------------------------------------------------
# Queries
# -----------------------------------------------------------------------------
def page_queries():
    f = Filters()
    perf = load("VW_QUERY_PERFORMANCE", f.fetch_start, f.end)
    qt = load("VW_QUEUE_TIMES", f.fetch_start, f.end)
    if perf.empty and qt.empty:
        empty_for("VW_QUERY_PERFORMANCE", f, "query history")
        return
    cur, prev = between(perf, "QUERY_DATE", f.start, f.end), between(perf, "QUERY_DATE", f.pstart, f.pend)
    qcur, qprev = between(qt, "QUERY_DATE", f.start, f.end), between(qt, "QUERY_DATE", f.pstart, f.pend)
    tq, ptq = num(cur, "TOTAL_QUERIES"), num(prev, "TOTAL_QUERIES")
    fr = num(cur, "FAILED_QUERIES") / tq * 100 if tq else None
    pfr = num(prev, "FAILED_QUERIES") / ptq * 100 if ptq else None
    avg = (cur["AVG_DURATION_SEC"] * cur["TOTAL_QUERIES"]).sum() / tq if tq else None
    pavg = (prev["AVG_DURATION_SEC"] * prev["TOTAL_QUERIES"]).sum() / ptq if ptq else None
    qpct = num(qcur, "QUEUED_QUERIES") / num(qcur, "TOTAL_QUERIES") * 100 if num(qcur, "TOTAL_QUERIES") else None
    pqpct = num(qprev, "QUEUED_QUERIES") / num(qprev, "TOTAL_QUERIES") * 100 if num(qprev, "TOTAL_QUERIES") else None
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Queries", _compact(tq), delta_text(tq, ptq, f), good_when="up",
            spark=cur.groupby("QUERY_DATE")["TOTAL_QUERIES"].sum().values)
    with c2:
        kpi("Failure rate", f"{fr:.2f}%" if fr is not None else "—",
            f"{fr - pfr:+.2f} pts" if f.compare and fr is not None and pfr is not None else None)
    with c3:
        kpi("Average duration", f"{avg:.1f}s" if avg is not None else "—",
            f"{pct_change(avg, pavg):+.1f}%" if f.compare and avg and pavg else None)
    with c4:
        kpi("Queued", f"{qpct:.1f}%" if qpct is not None else "—",
            f"{qpct - pqpct:+.1f} pts" if f.compare and qpct is not None and pqpct is not None else None,
            help="Share of queries that waited for a free slot on a busy warehouse.")
    grain = grain_for(f.days)
    with card("Query volume by warehouse", f"{grain_word(grain)} query count · {f.range_text}"):
        vol = cur.assign(BUCKET=bucket(cur["QUERY_DATE"], grain)).groupby(["BUCKET", "WAREHOUSE_NAME"], as_index=False)["TOTAL_QUERIES"].sum()
        show(chart_stacked(vol, "BUCKET", "TOTAL_QUERIES", "WAREHOUSE_NAME", grain, height=240, y_title="Queries", value_fmt=",.0f"))

    def _s1():
        top = load("VW_TOP_EXPENSIVE_QUERIES", f.start, f.end)
        if top.empty:
            empty_for("VW_TOP_EXPENSIVE_QUERIES", f, "expensive statements")
        else:
            t = top.sort_values("ESTIMATED_CREDITS", ascending=False).head(100)
            t = t.assign(EST=scale(t["ESTIMATED_CREDITS"], f))
            with card("Most expensive statements", f"Top 100 by estimated cost · {f.range_text}. Cost is runtime × warehouse size, "
                      "an upper bound because concurrent queries share a warehouse."):
                table(t[["QUERY_DATE", "USER_NAME", "WAREHOUSE_NAME", "WAREHOUSE_SIZE", "EST", "ELAPSED_SECONDS", "GB_SCANNED", "QUERY_SNIPPET", "QUERY_ID"]],
                      {"QUERY_DATE": st.column_config.DateColumn("Date", format="D MMM"),
                       "USER_NAME": "User", "WAREHOUSE_NAME": "Warehouse", "WAREHOUSE_SIZE": "Size",
                       "EST": st.column_config.NumberColumn("Est. cost", format="$%.3f" if f.usd else "%.4f cr"),
                       "ELAPSED_SECONDS": st.column_config.NumberColumn("Runtime s", format="%.0f"),
                       "GB_SCANNED": st.column_config.NumberColumn("GB scanned", format="%.1f"),
                       "QUERY_SNIPPET": st.column_config.TextColumn("SQL", width="large"), "QUERY_ID": "Query ID"}, height=420)
    def _s2():
        pat, dup = load("VW_EXPENSIVE_QUERY_PATTERNS"), load("VW_DUPLICATE_QUERIES")
        a, b = st.columns(2)
        with a, card("Costliest query shapes", "Last 30 days, grouped by parameterized hash"):
            if pat.empty:
                empty_for("VW_EXPENSIVE_QUERY_PATTERNS")
            else:
                p = pat.sort_values("TOTAL_CREDITS", ascending=False).head(25)
                table(p[["QUERY_PARAMETERIZED_HASH", "WAREHOUSE_NAME", "SAMPLE_USER", "EXECUTION_COUNT", "TOTAL_CREDITS", "AVG_CREDITS_PER_EXEC"]],
                      {"QUERY_PARAMETERIZED_HASH": "Hash", "WAREHOUSE_NAME": "Warehouse", "SAMPLE_USER": "Example user",
                       "EXECUTION_COUNT": st.column_config.NumberColumn("Runs", format="%d"),
                       "TOTAL_CREDITS": st.column_config.NumberColumn("Credits", format="%.2f"),
                       "AVG_CREDITS_PER_EXEC": st.column_config.NumberColumn("Per run", format="%.4f")})
        with b, card("Repeated many times", "Same shape run 50+ times in 7 days: candidates for caching"):
            if dup.empty:
                empty_for("VW_DUPLICATE_QUERIES")
            else:
                table(dup[["QUERY_PARAMETERIZED_HASH", "WAREHOUSE_NAME", "EXECUTION_COUNT", "UNIQUE_USERS", "TOTAL_CREDITS_WASTED"]],
                      {"QUERY_PARAMETERIZED_HASH": "Hash", "WAREHOUSE_NAME": "Warehouse",
                       "EXECUTION_COUNT": st.column_config.NumberColumn("Runs (7d)", format="%d"), "UNIQUE_USERS": "Users",
                       "TOTAL_CREDITS_WASTED": st.column_config.NumberColumn("Credits (7d)", format="%.2f")})
    def _s3():
        fl = load("VW_FAILED_QUERIES", f.start, f.end)
        if fl.empty:
            empty_for("VW_FAILED_QUERIES", f, "failed queries")
        else:
            g = fl.groupby(["ERROR_MESSAGE"], as_index=False).agg(Failures=("FAILURE_COUNT", "sum"), Wasted=("WASTED_TIME_SEC", "sum"),
                                                                   Users=("USER_NAME", lambda s: ", ".join(sorted(set(map(str, s)))[:4])))
            g = g.sort_values("Failures", ascending=False)
            g["Wasted"] = g["Wasted"] / 3600
            with card("Failures by error", f"Grouped by error message · {f.range_text}. Failed runs still bill warehouse time."):
                table(g, {"ERROR_MESSAGE": st.column_config.TextColumn("Error", width="large"),
                          "Failures": st.column_config.NumberColumn(format="%d"),
                          "Wasted": st.column_config.NumberColumn("Runtime lost (h)", format="%.1f"), "Users": "Users"})
    def _s4():
        a, b = st.columns(2)
        with a, card("Full table scans", "Scanned 90%+ of partitions on tables with 100+ partitions"):
            sc = load("VW_FULL_TABLE_SCANS", f.start, f.end)
            if sc.empty:
                empty_for("VW_FULL_TABLE_SCANS", f, "full scans")
            else:
                table(sc.sort_values("SCANNED_GB", ascending=False).head(50)[["QUERY_DATE", "USER_NAME", "WAREHOUSE_NAME", "SCANNED_GB", "DURATION_SEC", "QUERY_ID"]],
                      {"QUERY_DATE": st.column_config.DateColumn("Date", format="D MMM"), "USER_NAME": "User", "WAREHOUSE_NAME": "Warehouse",
                       "SCANNED_GB": st.column_config.NumberColumn("GB", format="%.1f"),
                       "DURATION_SEC": st.column_config.NumberColumn("Seconds", format="%.0f"), "QUERY_ID": "Query ID"})
        with b, card("Spilling queries", "Remote spill means the warehouse ran out of memory and local disk"):
            sp = load("VW_SPILLING_QUERIES", f.start, f.end)
            if sp.empty:
                empty_for("VW_SPILLING_QUERIES", f, "spilling queries")
            else:
                table(sp.sort_values("REMOTE_SPILL_GB", ascending=False).head(50)[["QUERY_DATE", "USER_NAME", "WAREHOUSE_NAME", "LOCAL_SPILL_GB", "REMOTE_SPILL_GB", "QUERY_ID"]],
                      {"QUERY_DATE": st.column_config.DateColumn("Date", format="D MMM"), "USER_NAME": "User", "WAREHOUSE_NAME": "Warehouse",
                       "LOCAL_SPILL_GB": st.column_config.NumberColumn("Local GB", format="%.1f"),
                       "REMOTE_SPILL_GB": st.column_config.NumberColumn("Remote GB", format="%.1f"), "QUERY_ID": "Query ID"})
    def _s5():
        qi = load("VW_QUERY_INSIGHTS", f.start, f.end)
        a, b = st.columns([1, 1.3])
        with a, card("Snowflake's own flags", "ACCOUNT_USAGE.QUERY_INSIGHTS"):
            if qi.empty:
                empty_for("VW_QUERY_INSIGHTS", f, "query insights")
            else:
                g = qi[qi["IS_OPPORTUNITY"].astype(bool)].groupby("INSIGHT_TYPE_ID", as_index=False)["QUERIES_FLAGGED"].sum()
                g["Insight"] = g["INSIGHT_TYPE_ID"].str.replace("QUERY_INSIGHT_", "").str.replace("_", " ").str.capitalize()
                show(chart_hbar(g, "Insight", "QUERIES_FLAGGED", fmt=",.0f", title="Queries flagged"))
        with b, card("Pruning advisor", "Filter columns that prune poorly, last 30 days"):
            pr = load("VW_PRUNING_AND_OPTIMA_ADVISOR")
            if pr.empty:
                empty_for("VW_PRUNING_AND_OPTIMA_ADVISOR")
            else:
                table(pr.sort_values("PARTITIONS_SCANNED", ascending=False).head(30)[["TABLE_NAME", "COLUMN_NAME", "TOTAL_QUERIES", "PRUNE_EFFICIENCY_PCT", "ACTION_RECOMMENDATION"]],
                      {"TABLE_NAME": "Table", "COLUMN_NAME": "Column", "TOTAL_QUERIES": st.column_config.NumberColumn("Queries", format="%d"),
                       "PRUNE_EFFICIENCY_PCT": st.column_config.ProgressColumn("Pruned", format="%.0f%%", min_value=0, max_value=100),
                       "ACTION_RECOMMENDATION": st.column_config.TextColumn("Advice", width="large")})

    page_sections("q_section", {"Most expensive": _s1, "Repeated": _s2, "Failures": _s3, "Scans & spills": _s4, "Snowflake insights": _s5})


# -----------------------------------------------------------------------------
# AI / Cortex (basic: metering views from the original DDL; used when the AI spend views are not deployed)
# -----------------------------------------------------------------------------
def page_ai_legacy():
    f = Filters()
    ai = load("VW_CORTEX_AI_USAGE", f.fetch_start, f.end)
    if not ai.empty:
        ai = ai[ai["SERVICE_TYPE"].map(service_category).eq("AI / Cortex")].assign(PRODUCT=lambda d: d["SERVICE_TYPE"].map(service_label))
    models = load("VW_CORTEX_MODEL_USAGE", f.start, f.end)
    users = load("VW_AI_USER_ATTRIBUTION", f.start, f.end)
    if ai.empty and models.empty and users.empty:
        empty_for("VW_CORTEX_AI_USAGE", f, "Cortex usage")
        return
    cur, prev = between(ai, "USAGE_DATE", f.start, f.end), between(ai, "USAGE_DATE", f.pstart, f.pend)
    total, ptotal = num(cur, "CREDITS_USED"), num(prev, "CREDITS_USED")
    tokens = num(models, "TOTAL_TOKENS")
    mcred = num(models, "TOTAL_CREDITS")
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("AI spend", money(total, f), delta_text(total, ptotal, f), spark=scale(cur.groupby("USAGE_DATE")["CREDITS_USED"].sum().values, f),
            help="Cortex and AI metering from METERING_DAILY_HISTORY. Containers are excluded.")
    with c2:
        kpi("Tokens processed", _compact(tokens), help="Input plus output tokens for Cortex AI functions.")
    with c3:
        kpi("Cost per 1M tokens", money(mcred / tokens * 1e6, f) if tokens else "—",
            help="AI function credits divided by tokens: the unit cost to watch as usage grows.")
    with c4:
        kpi("People using AI", f"{users['USER_NAME'].nunique() if not users.empty else 0}",
            help="Distinct users across Cortex Code, SQL functions, Analyst, Agents and Intelligence.")

    def _s1():
        if cur.empty:
            empty_for("VW_CORTEX_AI_USAGE", f, "AI product usage")
        else:
            grain = grain_for(f.days)
            d = cur.assign(BUCKET=bucket(cur["USAGE_DATE"], grain)).groupby(["BUCKET", "PRODUCT"], as_index=False)["CREDITS_USED"].sum()
            d["VALUE"] = scale(d["CREDITS_USED"], f)
            with card("AI spend by product", f"{grain_word(grain)} metered AI credits · {f.range_text}"):
                show(chart_stacked(d, "BUCKET", "VALUE", "PRODUCT", grain, height=300, y_title=unit_title(f)))
    def _s2():
        if models.empty:
            empty_for("VW_CORTEX_MODEL_USAGE", f, "model usage")
        else:
            m = models.groupby(["FUNCTION_NAME", "MODEL_NAME"], as_index=False)[["INVOCATIONS", "TOTAL_TOKENS", "TOTAL_CREDITS"]].sum()
            m["Per 1M tokens"] = np.where(m["TOTAL_TOKENS"] > 0, m["TOTAL_CREDITS"] / m["TOTAL_TOKENS"] * 1e6, np.nan)
            m["Share"] = m["TOTAL_CREDITS"] / m["TOTAL_CREDITS"].sum() * 100
            m["Cost"] = scale(m["TOTAL_CREDITS"], f)
            m["Per 1M tokens"] = scale(m["Per 1M tokens"], f)
            m = m.sort_values("Cost", ascending=False)
            with card("Models", f"AI function calls, tokens and unit cost · {f.range_text}"):
                table(m[["FUNCTION_NAME", "MODEL_NAME", "INVOCATIONS", "TOTAL_TOKENS", "Cost", "Per 1M tokens", "Share"]],
                      {"FUNCTION_NAME": "Function", "MODEL_NAME": "Model", "INVOCATIONS": st.column_config.NumberColumn("Calls", format="%d"),
                       "TOTAL_TOKENS": st.column_config.NumberColumn("Tokens", format="%d"),
                       "Cost": st.column_config.NumberColumn(format="$%.2f" if f.usd else "%.2f cr"),
                       "Per 1M tokens": st.column_config.NumberColumn(format="$%.2f" if f.usd else "%.3f cr"),
                       "Share": st.column_config.ProgressColumn(format="%.0f%%", min_value=0, max_value=100)})
            st.caption("Per 1M tokens compares models doing the same job. A cheaper model for classification or summaries is often the biggest AI saving.")
    def _s3():
        if users.empty:
            empty_for("VW_AI_USER_ATTRIBUTION", f, "per-person AI usage")
        else:
            u = users.groupby(["USER_NAME", "SURFACE"], as_index=False)[["CREDITS", "REQUESTS"]].sum()
            u["VALUE"] = scale(u["CREDITS"], f)
            with card("People", f"Top 12 by AI spend, split by surface · {f.range_text}"):
                show(chart_hbar(u, "USER_NAME", "VALUE", color="SURFACE", title=unit_title(f), fmt=",.2f"))
            st.caption("Snowflake Intelligence and REST API rows may show 0 credits where the source does not report them per user.")

    page_sections("ail_section", {"Products": _s1, "Models": _s2, "People": _s3})


# -----------------------------------------------------------------------------
# Platform: storage, serverless, containers, transfer
# -----------------------------------------------------------------------------
def page_platform():
    f = Filters()
    grain = grain_for(f.days)
    sd = load("VW_STORAGE_DAILY", f.fetch_start, f.end)
    sp = load("VW_SPCS_SERVICE_COSTS", f.start, f.end)
    tr = load("VW_DATA_TRANSFER", f.start, f.end)
    parts = []
    for view, feature, name_col, cr_col in (
            ("VW_SNOWPIPE_COSTS", "Snowpipe", "PIPE_NAME", "TOTAL_CREDITS"),
            ("VW_CLUSTERING_COSTS", "Auto-clustering", "TABLE_NAME", "CLUSTERING_CREDITS"),
            ("VW_MATERIALIZED_VIEW_COSTS", "Materialized views", "TABLE_NAME", "MV_CREDITS"),
            ("VW_SEARCH_OPTIMIZATION_COSTS", "Search optimization", "TABLE_NAME", "SEARCH_OPT_CREDITS"),
            ("VW_SERVERLESS_TASKS", "Serverless tasks", "TASK_NAME", "CREDITS_USED"),
            ("VW_HIDDEN_WORKLOAD_COSTS", None, "OBJECT_NAME", "CREDITS_USED")):
        d = load(view, f.start, f.end)
        if d.empty or name_col not in d.columns or cr_col not in d.columns:
            continue
        feat = d["WORKLOAD_CATEGORY"].astype(str).str.replace("_", " ").str.capitalize() if feature is None else feature
        parts.append(pd.DataFrame({"USAGE_DATE": d["USAGE_DATE"], "FEATURE": feat, "OBJECT": d[name_col].astype(str),
                                   "CREDITS": pd.to_numeric(d[cr_col], errors="coerce").fillna(0)}))
    sv = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["USAGE_DATE", "FEATURE", "OBJECT", "CREDITS"])
    cur = between(sd, "USAGE_DATE", f.start, f.end)
    last_day = cur["USAGE_DATE"].max() if not cur.empty else None
    first_day = cur["USAGE_DATE"].min() if not cur.empty else None
    now_gb = num(cur[cur["USAGE_DATE"] == last_day], "TOTAL_GB") if last_day is not None else 0.0
    then_gb = num(cur[cur["USAGE_DATE"] == first_day], "TOTAL_GB") if first_day is not None else 0.0
    fs_gb = num(cur[cur["USAGE_DATE"] == last_day], "FAILSAFE_GB") if last_day is not None else 0.0

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Stored now", f"{now_gb / 1024:,.2f} TB" if now_gb else "—",
            f"{pct_change(now_gb, then_gb):+.1f}% in period" if then_gb else None,
            spark=cur.groupby("USAGE_DATE")["TOTAL_GB"].sum().values / 1024 if not cur.empty else None,
            help=f"Latest daily snapshot. Estimated bill {f.sym}{now_gb / 1024 * storage_price_tb():,.0f}/month at "
                 f"{f.sym}{storage_price_tb():.0f} per TB-month; {fs_gb / max(now_gb, 1e-9) * 100:.0f}% is fail-safe.",
            alt=f"≈ {f.sym}{_compact(now_gb / 1024 * storage_price_tb())}/month")
    with c2:
        kpi("Serverless spend", money(sv["CREDITS"].sum(), f) if not sv.empty else "—",
            spark=scale(sv.groupby("USAGE_DATE")["CREDITS"].sum().sort_index().values, f) if not sv.empty else None,
            help="Snowpipe, clustering, materialized views, search optimization and serverless tasks. "
                 "Billed to Snowflake-managed compute, never to a warehouse or a person.")
    with c3:
        kpi("Container spend", money(num(sp, "DAILY_CREDITS"), f) if not sp.empty else "—",
            spark=scale(sp.groupby("USAGE_DATE")["DAILY_CREDITS"].sum().sort_index().values, f) if not sp.empty else None,
            help="Snowpark Container Services compute pools, including the pool that runs this app.")
    with c4:
        kpi("Data transferred", f"{num(tr, 'GB_TRANSFERRED'):,.1f} GB" if not tr.empty else "—",
            help="Cross-region and cross-cloud egress. Billed per GB in currency, not credits.")

    def _storage():
        if cur.empty:
            empty_for("VW_STORAGE_DAILY", f, "storage history")
            return
        un = load("VW_UNUSED_OBJECTS")
        a, b = st.columns([1.4, 1], gap="medium")
        with a, card("Storage by database", f"Average stored GB per {grain.lower()} · daily snapshots, not a sum"):
            d = cur.assign(BUCKET=bucket(cur["USAGE_DATE"], grain)).groupby(["BUCKET", "DATABASE_NAME"], as_index=False)["TOTAL_GB"].mean()
            show(chart_stacked(d, "BUCKET", "TOTAL_GB", "DATABASE_NAME", grain, kind="area", height=280, y_title="GB", value_fmt=",.1f"))
        with b, card("Largest tables by layer", "Active data vs time travel, fail-safe and clones"):
            ts = load("VW_TABLE_STORAGE")
            if ts.empty:
                empty_for("VW_TABLE_STORAGE")
            else:
                top = ts.sort_values("TOTAL_GB", ascending=False).head(8)
                m = top.melt(id_vars="TABLE_NAME", value_vars=["ACTIVE_GB", "TIME_TRAVEL_GB", "FAILSAFE_GB", "CLONE_GB"], var_name="Layer", value_name="GB")
                m["Layer"] = m["Layer"].map({"ACTIVE_GB": "Active", "TIME_TRAVEL_GB": "Time travel", "FAILSAFE_GB": "Fail-safe", "CLONE_GB": "Clones"})
                show(chart_hbar(m, "TABLE_NAME", "GB", color="Layer", max_rows=8, fmt=",.1f", suffix=" GB",
                                color_map={"Active": SERIES[0], "Time travel": SERIES[1], "Fail-safe": SERIES[2], "Clones": SERIES[3]}))
        if not un.empty:
            with card("Unused tables", f"No reads in ACCESS_HISTORY for 90 days · {num(un, 'TOTAL_GB') / 1024:,.2f} TB in total"):
                un = un.assign(LAST_READ=pd.to_datetime(un["LAST_ACCESSED"]).dt.strftime("%d %b %Y").fillna("Never in 90 days"))
                table(un.sort_values("TOTAL_GB", ascending=False)[["OBJECT_NAME", "TOTAL_GB", "FAILSAFE_GB", "DAYS_SINCE_ACCESS", "LAST_READ"]],
                      {"OBJECT_NAME": "Table", "TOTAL_GB": st.column_config.NumberColumn("GB", format="%.1f"),
                       "FAILSAFE_GB": st.column_config.NumberColumn("Fail-safe GB", format="%.1f"),
                       "DAYS_SINCE_ACCESS": st.column_config.NumberColumn("Days idle", format="%d"),
                       "LAST_READ": "Last read"})

    def _serverless():
        if sv.empty:
            empty("No serverless usage in this period", "Snowpipe, clustering, materialized views, search optimization and serverless tasks all returned no rows.")
        else:
            a, b = st.columns([1.5, 1], gap="medium")
            with a, card("Serverless spend by feature", f"{grain_word(grain)} credits · {f.range_text}"):
                d = sv.assign(BUCKET=bucket(sv["USAGE_DATE"], grain)).groupby(["BUCKET", "FEATURE"], as_index=False)["CREDITS"].sum()
                d["VALUE"] = scale(d["CREDITS"], f)
                show(chart_stacked(d, "BUCKET", "VALUE", "FEATURE", grain, height=280, y_title=unit_title(f)))
            with b, card("Top objects", "The 15 objects that cost the most"):
                o = sv.groupby(["FEATURE", "OBJECT"], as_index=False)["CREDITS"].sum().sort_values("CREDITS", ascending=False).head(15)
                o["Spend"] = scale(o["CREDITS"], f)
                table(o[["OBJECT", "FEATURE", "Spend"]], {"OBJECT": "Object", "FEATURE": "Feature", "Spend": money_cfg(f)}, height=300)
        th = load("VW_TASK_HEALTH")
        if not th.empty:
            with card("Task health", "TASK_HISTORY, last 14 days. Failing tasks first"):
                th = th.assign(Health=np.where(th["STATE"].astype(str).eq("FAILED"), "Failing", "OK"))
                table(th[["Health", "TASK_NAME", "STATE", "RUNS_14D", "AVG_RUNTIME_SEC", "LAST_FAILED"]].sort_values("Health"),
                      {"TASK_NAME": "Task", "STATE": "State", "RUNS_14D": st.column_config.NumberColumn("Runs", format="%d"),
                       "AVG_RUNTIME_SEC": st.column_config.NumberColumn("Avg seconds", format="%.0f"),
                       "LAST_FAILED": st.column_config.DatetimeColumn("Last failure", format="D MMM, HH:mm")})

    def _containers():
        if sp.empty:
            empty_for("VW_SPCS_SERVICE_COSTS", f, "container usage")
            return
        a, b = st.columns([1.5, 1], gap="medium")
        with a, card("Container spend by compute pool", f"{grain_word(grain)} credits · {f.range_text}"):
            d = sp.assign(BUCKET=bucket(sp["USAGE_DATE"], grain)).groupby(["BUCKET", "COMPUTE_POOL_NAME"], as_index=False)["DAILY_CREDITS"].sum()
            d["VALUE"] = scale(d["DAILY_CREDITS"], f)
            show(chart_stacked(d, "BUCKET", "VALUE", "COMPUTE_POOL_NAME", grain, height=260, y_title=unit_title(f)))
        with b, card("Workloads", "Spend, active hours and monthly run-rate"):
            w = sp.groupby(["COMPUTE_POOL_NAME", "WORKLOAD_NAME"], as_index=False).agg(
                Spend=("DAILY_CREDITS", "sum"), Hours=("ACTIVE_HOURS", "sum"), Days=("USAGE_DATE", "nunique"))
            w["Per month"] = w["Spend"] / w["Days"].clip(lower=1) * 30
            w[["Spend", "Per month"]] = scale(w[["Spend", "Per month"]], f)
            table(w.drop(columns=["Days"]), {"COMPUTE_POOL_NAME": "Pool", "WORKLOAD_NAME": "Workload", "Spend": money_cfg(f),
                      "Hours": st.column_config.NumberColumn("Active hours", format="%d"),
                      "Per month": money_cfg(f, "Run-rate / month")})

    def _transfer():
        if tr.empty:
            empty_for("VW_DATA_TRANSFER", f, "cross-region or cross-cloud transfer")
            return
        with card("Data transferred by route", "GB moved across regions or clouds. Egress is billed per GB in currency, "
                  "at rates that depend on the clouds and regions involved."):
            t = tr.assign(ROUTE=tr["SOURCE_REGION"].astype(str) + " → " + tr["TARGET_CLOUD"].astype(str) + " " + tr["TARGET_REGION"].astype(str))
            g = t.groupby(["ROUTE", "TRANSFER_TYPE"], as_index=False)["GB_TRANSFERRED"].sum()
            show(chart_hbar(g, "ROUTE", "GB_TRANSFERRED", color="TRANSFER_TYPE", fmt=",.1f", suffix=" GB"))

    page_sections("pl_section", {"Storage": _storage, "Serverless": _serverless, "Containers": _containers, "Data transfer": _transfer})


# =============================================================================
# AI / Cortex — built on the AI spend view layer (ai_spend_views.sql).
# Reads small daily cubes (VW_AI_APP_*) so any period is one cached query.
# Falls back to the basic page when the layer is not deployed.
# =============================================================================
from pathlib import Path

SPEND_CLASSES = ("AI_SERVICE", "AI_COMPUTE")
AGENT_PRODUCTS = ("Cortex Agents", "Snowflake Intelligence / CoWork")
CLASS_LABELS = {"AI_SERVICE": "AI service credits", "AI_COMPUTE": "Warehouse compute for AI"}
SOURCE_LABELS = {"MAPPING_TABLE": "Mapping table", "QUERY_TAG_JSON": "Query tag (JSON)", "QUERY_TAG": "Query tag",
                 "OBJECT": "Agent / service name", "FALLBACK_PRODUCT_DEPARTMENT": "Not mapped"}


def _cr_cfg(f, label=None, digits=2):
    return st.column_config.NumberColumn(label, format=(f"$%.{digits}f" if f.usd else f"%.{digits}f cr"))


def _pct_cfg(label=None):
    return st.column_config.TextColumn(label, width=64)


def _share_cfg(label="Share"):
    return st.column_config.ProgressColumn(label, format="%.0f%%", min_value=0, max_value=100, width=80)


def _top_other(df, dim, val, k=7):
    d = df.assign(**{dim: df[dim].fillna("(none)")})
    keep = set(d.groupby(dim)[val].sum().sort_values(ascending=False).index[:k])
    return d.assign(**{dim: d[dim].where(d[dim].isin(keep), "Other")})


def _change(cur_s, prev_s):
    """Percent change as text: '+12%', 'New' when there was nothing before."""
    cur_s, prev_s = np.asarray(cur_s, dtype=float), np.asarray(prev_s, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = (cur_s - prev_s) / prev_s * 100
    return [("New" if c > 0 else "") if p <= 0 else f"{v:+.0f}%" for c, p, v in zip(cur_s, prev_s, pct)]


def _attributed(df):
    if "IS_USER_ATTRIBUTED" not in df.columns:
        return df
    return df[df["IS_USER_ATTRIBUTED"].fillna(False).astype(bool)]


# -----------------------------------------------------------------------------
# The view layer itself: bundled script, what is deployed, and each definition
# -----------------------------------------------------------------------------
AI_SCRIPT_NAME = "ai_spend_views.sql"


@st.cache_data(show_spinner=False)
def ai_script():
    here = Path(__file__).resolve().parent
    for p in (here / "ai_spend" / AI_SCRIPT_NAME, here / AI_SCRIPT_NAME):
        try:
            if p.exists():
                return p.read_text(encoding="utf-8")
        except Exception:
            pass
    return ""


MATERIALIZED = {"VW_AI_APP_DAILY", "VW_AI_APP_MODEL_DAILY", "VW_AI_QUERY_TCO", "VW_AI_DAILY_ANOMALIES",
                "VW_AI_NEW_AND_RISING_USERS", "VW_AI_MTD_FORECAST", "VW_AI_CORTEX_CODE_USERS",
                "VW_AI_RECONCILIATION_DAILY", "VW_AI_SOURCE_STATUS", "VW_AI_REFRESH_LOG", "VW_AI_USAGE_FACT"}


def ai_layer(name, logical=False):
    if name.endswith("_CALC") and name.startswith("VW_AI__"):
        return ai_layer("VW_AI_" + name[len("VW_AI__"):-len("_CALC")], logical=True) + " (live calculation)"
    if name in MATERIALIZED and name != "VW_AI_USAGE_FACT" and not logical:
        return "6 · Fast path (table)"
    if name.startswith("VW_AI_SRC_") or name == "VW_AI__EMPTY_SOURCE":
        return "1 · Source"
    if name in ("VW_AI_USAGE_ALL", "VW_AI_USER_DIM", "VW_AI_CREDIT_PRICE", "VW_AI__USAGE_ENRICHED",
                "VW_AI__USE_CASE_MATCH", "VW_AI_USAGE_FACT", "VW_AI_USAGE_FACT_LIVE"):
        return "2 · Fact"
    if name == "VW_AI_MODEL_TOKENS":
        return "3 · Model grain"
    if name.startswith("VW_AI_APP_"):
        return "4b · Dashboard"
    if name in ("VW_AI_METERED_DAILY", "VW_AI_RECONCILIATION_DAILY", "VW_AI_RECON_BY_SERVICE_MONTHLY", "VW_AI_SOURCE_STATUS",
                "VW_AI_REFRESH_LOG"):
        return "5 · Bill check"
    return "4 · Analysis"


@st.cache_data(show_spinner=False)
def ai_script_catalog(text):
    """view name -> (purpose, CREATE statement) from the bundled deploy script."""
    out = {}
    for m in re.finditer(r"(?ms)^-- (VW_AI_SRC_\w+): ([^\n]*)\n(.*?^\$\$;)", text):
        out[m.group(1)] = (m.group(2).strip(), m.group(0).strip())
    rest = re.sub(r"(?ms)^EXECUTE IMMEDIATE \$\$.*?^\$\$;", "", text)
    for m in re.finditer(r"(?ms)^CREATE OR REPLACE VIEW (\w+)\s*(?:\n\s*COMMENT = '([^']*)')?.*?;[ \t]*$", rest):
        out.setdefault(m.group(1), ((m.group(2) or "").strip(), m.group(0).strip()))
    return out


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def ai_view_inventory(source):
    """Views named VW_AI_* that exist in SCHEMA. None on sample data or when the lookup fails."""
    if source == "demo":
        return None
    db, sch = SCHEMA.split(".")
    try:
        df = _connect().query(
            f"SELECT TABLE_NAME, CREATED, LAST_ALTERED, COMMENT FROM {db}.INFORMATION_SCHEMA.VIEWS "
            f"WHERE TABLE_SCHEMA = '{sch}' AND STARTSWITH(TABLE_NAME, 'VW_AI_') ORDER BY TABLE_NAME", ttl=0)
        df.columns = [str(c).upper() for c in df.columns]
        return df
    except Exception:
        return None


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def ai_view_ddl(name, source):
    if source == "demo" or not re.fullmatch(r"VW_AI_[A-Z0-9_]+", name or ""):
        return None
    try:
        return str(_connect().query(f"SELECT GET_DDL('VIEW', '{SCHEMA}.{name}') AS DDL", ttl=0).iloc[0, 0])
    except Exception:
        return None


def _ai_views_tab(f, read_status=True):
    text = ai_script()
    script = ai_script_catalog(text) if text else {}
    inv = ai_view_inventory(backend())
    status = load("VW_AI_SOURCE_STATUS") if read_status else pd.DataFrame()
    deployed = set(inv["TABLE_NAME"]) if inv is not None and not inv.empty else set()
    names = sorted(set(script) | deployed, key=lambda n: (ai_layer(n), n))
    if not names:
        empty("No AI views found", f"{AI_SCRIPT_NAME} is not next to the app and no VW_AI_* views exist in {SCHEMA}. "
                                   f"Upload the script with the app files, or deploy it from a worksheet.")
        return
    st_map = {} if status.empty else dict(zip(status["TARGET_VIEW"], status["STATUS"]))
    rows = []
    for n in names:
        purpose = script.get(n, ("", ""))[0]
        if not purpose and inv is not None and n in deployed:
            purpose = txt(inv.loc[inv["TABLE_NAME"].eq(n), "COMMENT"].iloc[0])
        purpose = re.sub(r"^AI spend source layer\. ", "", purpose)
        state = "Sample data" if is_demo() else ("Deployed" if n in deployed else "Not deployed" if inv is not None else "Unknown")
        src = st_map.get(n, "")
        rows.append({"View": n, "Layer": ai_layer(n), "Purpose": purpose, "In Snowflake": state,
                     "Source": {"LIVE": "Live", "PLACEHOLDER": "Placeholder"}.get(src, src),
                     "In script": n in script})
    cat = pd.DataFrame(rows)
    n_live = int((status["STATUS"] == "LIVE").sum()) if not status.empty else 0
    n_ph = int((status["STATUS"] == "PLACEHOLDER").sum()) if not status.empty else 0
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Views in the layer", f"{len(cat)}", help=f"From {AI_SCRIPT_NAME} plus any VW_AI_* view found in {SCHEMA}.")
    with c2:
        kpi("Deployed", "Sample" if is_demo() else (f"{len(deployed)}" if inv is not None else "—"),
            help="Read from INFORMATION_SCHEMA.VIEWS in the app's schema.")
    with c3:
        kpi("Sources live", f"{n_live}", help="ACCOUNT_USAGE AI views found at the last deploy (VW_AI_SOURCE_STATUS).")
    with c4:
        kpi("Placeholders", f"{n_ph}", help="Sources not available in this account. They return no rows until Snowflake enables them.")
    a, b = st.columns([1.25, 1], gap="medium")
    with a, card("Every view", "Select a row to see its definition."):
        layer_pick = st.pills("Layer", sorted(cat["Layer"].unique()), selection_mode="multi", key="ai_v_layer",
                              label_visibility="collapsed")
        shown = cat[cat["Layer"].isin(layer_pick)] if layer_pick else cat
        ev = table(shown[["View", "Layer", "Purpose", "In Snowflake", "Source"]],
                   {"View": st.column_config.TextColumn(width="medium"), "Purpose": st.column_config.TextColumn(width="large")},
                   height=460, key="ai_v_table", select=True)
        picked = None
        try:
            rows_sel = ev.selection.rows if ev is not None else []
            if rows_sel:
                picked = shown.iloc[rows_sel[0]]["View"]
        except Exception:
            picked = None
    picked = picked or st.session_state.get("ai_v_last") or ("VW_AI_USAGE_FACT" if "VW_AI_USAGE_FACT" in names else names[0])
    st.session_state["ai_v_last"] = picked
    live = ai_view_ddl(picked, backend())
    with b, card(picked, ("Definition deployed in Snowflake (GET_DDL)" if live else f"Definition from {AI_SCRIPT_NAME}")
                 + f" · {ai_layer(picked)}"):
        ddl = live or script.get(picked, ("", ""))[1]
        if ddl:
            try:
                st.code(ddl, language="sql", height=420)
            except TypeError:
                st.code(ddl, language="sql")
        else:
            empty("No definition available", "This view is not in the bundled script and GET_DDL returned nothing.")
        if not status.empty and picked in set(status["TARGET_VIEW"]):
            s = status[status["TARGET_VIEW"].eq(picked)].iloc[0]
            if s["STATUS"] == "PLACEHOLDER":
                st.caption(f"Placeholder since the last deploy: {txt(s.get('MESSAGE'))[:300]}")
            else:
                st.caption(f"Live from {s.get('SOURCE_USED')}.")
    rl = load("VW_AI_REFRESH_LOG") if read_status else pd.DataFrame()
    if not rl.empty:
        with card("Refresh history", "REFRESH_AI_SPEND runs every 3 hours and re-loads the last 3 days"):
            rl = rl.assign(MESSAGE=rl["MESSAGE"].map(lambda v: txt(v)))
            table(rl.sort_values("STARTED_AT", ascending=False).head(12)[["STARTED_AT", "STATUS", "MINUTES", "DAYS_BACK", "FACT_ROWS", "MESSAGE"]],
                  {"STARTED_AT": st.column_config.DatetimeColumn("Started", format="D MMM, HH:mm"), "STATUS": "Status",
                   "MINUTES": st.column_config.NumberColumn("Minutes", format="%.1f"),
                   "DAYS_BACK": st.column_config.NumberColumn("Days re-loaded", format="%d"),
                   "FACT_ROWS": st.column_config.NumberColumn("Rows", format="%d"), "MESSAGE": "Error"}, height=220)
    with card("Deploy or update the views", f"The app is read-only: you run the script, it reads the result from {SCHEMA}"):
        d1, d2 = st.columns([1, 2], gap="medium")
        with d1:
            if text:
                st.download_button(f"Download {AI_SCRIPT_NAME}", text, file_name=AI_SCRIPT_NAME, mime="text/plain",
                                   icon=":material/download:", use_container_width=True)
            st.caption(f"{len(text.splitlines()):,} lines · {len(script)} views" if text else f"{AI_SCRIPT_NAME} is not bundled with the app.")
        with d2:
            md(st, f"1. Open the script in a Snowsight worksheet as ACCOUNTADMIN and choose **Run All**. It is safe to re-run.\n"
                   f"2. The script ends by loading a year of data into tables (a few minutes) and starting a task that "
                   f"refreshes them every 3 hours. The dashboard only reads those tables, so it stays fast.\n"
                   f"3. Set your credit price in `AI_CREDIT_PRICE` and add use-case rules to `AI_USE_CASE_MAP`. They apply "
                   f"from the next refresh, or right away with `CALL REFRESH_AI_SPEND(366, 35);`.\n"
                   f"4. Press **Refresh data** in the sidebar.\n\n"
                   f"The app stays read-only: it never runs DDL. Views are created in `{SCHEMA}`.")


# -----------------------------------------------------------------------------
# Page
# -----------------------------------------------------------------------------
def page_ai():
    f = Filters()
    daily = load("VW_AI_APP_DAILY", f.fetch_start, f.end)
    if source_failed("VW_AI_APP_DAILY") and is_timeout("VW_AI_APP_DAILY"):
        st.warning("The AI views are answering too slowly, so the app stopped waiting after "
                   f"{QUERY_TIMEOUT_S} seconds. This happens with the first version of ai_spend_views.sql, which computed "
                   "everything live. Re-run the latest script once: it stores the results in tables that refresh "
                   "every 3 hours, and this page then loads in seconds.", icon=":material/speed:")
        page_sections("ai_fb_section", {"AI spend (basic)": page_ai_legacy, "Views & setup": lambda: _ai_views_tab(f, read_status=False)})
        return
    if source_failed("VW_AI_APP_DAILY"):
        st.info("The AI spend views are not deployed in this account yet, so this page shows the basic AI view from metering. "
                "Deploy them from the **Views & setup** tab to get use cases, teams, agents, models, query cost and the bill check.",
                icon=":material/info:")
        page_sections("ai_fb_section", {"AI spend (basic)": page_ai_legacy, "Views & setup": lambda: _ai_views_tab(f)})
        return

    if not daily.empty:  # group-by keys must never be missing, or rows silently drop out of totals
        dims = ["AI_PRODUCT", "COST_CLASS", "SERVICE_TYPE", "SURFACE", "USER_NAME", "DEPARTMENT", "USE_CASE",
                "USE_CASE_SOURCE", "BUSINESS_UNIT"]
        daily = daily.fillna({c: "(none)" for c in dims if c in daily.columns})
    _ai_refresh_note()
    cur = between(daily, "USAGE_DATE", f.start, f.end)
    prev = between(daily, "USAGE_DATE", f.pstart, f.pend)
    spend = cur[cur["COST_CLASS"].isin(SPEND_CLASSES)] if not cur.empty else cur
    pspend = prev[prev["COST_CLASS"].isin(SPEND_CLASSES)] if not prev.empty else prev
    total, ptotal = num(spend, "AI_CREDITS"), num(pspend, "AI_CREDITS")
    users = _attributed(spend)["USER_NAME"].nunique() if not spend.empty else 0
    pusers = _attributed(pspend)["USER_NAME"].nunique() if not pspend.empty else 0
    fc = load("VW_AI_MTD_FORECAST")
    rec = load("VW_AI_RECONCILIATION_DAILY", f.start, f.end)

    c1, c2, c3, c5 = st.columns(4)
    with c1:
        sp = spend.groupby("USAGE_DATE")["AI_CREDITS"].sum().sort_index().values if not spend.empty else []
        kpi("AI spend", money(total, f), delta_text(total, ptotal, f), spark=scale(np.asarray(sp), f), alt=alt_money(total, f),
            help="AI service credits plus the warehouse credits spent running AI work (AI SQL queries and agents' SQL tools). "
                 "Double counting between Snowflake's views is removed.")
    with c2:
        if not fc.empty and fc["AI_PRODUCT"].eq("ALL AI").any():
            r = fc[fc["AI_PRODUCT"].eq("ALL AI")].iloc[0]
            chg = pct_change(r["PROJECTED_MONTH_CREDITS"], r["LAST_MONTH_CREDITS"])
            kpi("Month-end forecast", money(r["PROJECTED_MONTH_CREDITS"], f),
                f"{chg:+.0f}% vs last month" if chg is not None else None, alt=alt_money(r["PROJECTED_MONTH_CREDITS"], f),
                help="Month to date plus the last 7 full days' average for the rest of the month.")
        else:
            kpi("Month-end forecast", "—", help="VW_AI_MTD_FORECAST returned nothing.")
    with c3:
        kpi("People using AI", f"{users}", delta_text(users, pusers, f) if f.compare else None, good_when="up",
            help="Distinct named users with AI spend. Search services and other unattributed spend are not counted here.")
    with c5:
        if not rec.empty and num(rec, "METERED_CREDITS_USED") > 0:
            cov = num(rec, "ATTRIBUTED_AI_SERVICE_CREDITS") / num(rec, "METERED_CREDITS_USED") * 100
            kpi("Bill explained", f"{cov:.0f}%", help="AI service credits found in the usage views, divided by what METERING_DAILY_HISTORY "
                                                     "billed for AI. The rest is usage without per-request detail, such as the REST API.")
        else:
            kpi("Bill explained", "—", help="No AI metering rows in this period.")

    _ai_alert_strip(f)

    # Only the chosen section runs: tabs would build all ten (and read all their data) on every click.
    sections = {
        "Spend": lambda: _ai_spend_tab(f, cur, spend, pspend),
        "Use cases": lambda: _ai_use_case_tab(f, spend, pspend),
        "Teams & people": lambda: _ai_people_tab(f, spend, pspend),
        "Models": lambda: _ai_models_tab(f),
        "Agents": lambda: _ai_agents_tab(f, spend, pspend),
        "Cortex Code": lambda: _ai_code_tab(f, spend, pspend),
        "Queries": lambda: _ai_queries_tab(f),
        "Alerts": lambda: _ai_alerts_tab(f),
        "Bill check": lambda: _ai_bill_tab(f, rec),
        "Views & setup": lambda: _ai_views_tab(f),
    }
    page_sections("ai_section", sections)


def _ai_refresh_note():
    """One line on how fresh the materialized AI tables are, or what to run when they are empty."""
    log = load("VW_AI_REFRESH_LOG")
    if log.empty or "STATUS" not in log.columns:
        if not source_failed("VW_AI_REFRESH_LOG"):
            st.info("The AI tables have not been loaded yet. In a worksheet run "
                    "`CALL " + SCHEMA + ".REFRESH_AI_SPEND(366, 35);` once; the task keeps them fresh after that.",
                    icon=":material/hourglass_top:")
        return
    log = log.sort_values("STARTED_AT", ascending=False)
    ok = log[log["STATUS"].eq("OK")]
    last = log.iloc[0]
    if txt(last["STATUS"]) != "OK":
        st.warning(f"The last AI refresh failed at {pd.Timestamp(last['STARTED_AT']):%d %b %H:%M}: "
                   f"{txt(last.get('MESSAGE'))[:220]}. Showing data from the last good run.", icon=":material/sync_problem:")
    if not ok.empty:
        t = pd.Timestamp(ok.iloc[0]["FINISHED_AT"])
        st.caption(f"AI data refreshed {t:%d %b %H:%M} (refreshes every 3 hours; "
                   f"last run took {numv(ok.iloc[0].get('MINUTES')):.1f} min).")


def _ai_alert_strip(f):
    """Up to four things worth a look, from the last 7 days of the period."""
    an = load("VW_AI_DAILY_ANOMALIES", f.end - timedelta(days=6), f.end)
    ru = load("VW_AI_NEW_AND_RISING_USERS")
    items = []
    if not an.empty:
        hit = an[an["IS_SPIKE"].fillna(False).astype(bool) | an["IS_NEW_SPEND"].fillna(False).astype(bool)].sort_values("EXCESS_CREDITS", ascending=False)
        for r in hit.head(2).itertuples(index=False):
            kind = "Spike" if truthy(r.IS_SPIKE) else "New spend"
            x = f"{r.CREDITS / r.BASELINE_AVG:.1f}× its 28-day average" if numv(r.BASELINE_AVG) > 0 else "with no spend before"
            items.append((kind, f"<b>{r.AI_PRODUCT}</b> {kind.lower()} on {pd.Timestamp(r.USAGE_DATE):%d %b}: "
                                  f"{money(r.CREDITS, f)}, {x}."))
    if not ru.empty:
        new = ru[ru["IS_NEW_USER"].fillna(False).astype(bool)].sort_values("CREDITS_LAST_7D", ascending=False)
        for r in new.head(1).itertuples(index=False):
            items.append(("New user", f"New AI user <b>{r.USER_NAME}</b> ({r.DEPARTMENT}) spent {money(r.CREDITS_LAST_7D, f)} "
                                         f"in the last 7 days on {r.PRODUCTS_LAST_7D}."))
        grow = ru[~ru["IS_NEW_USER"].fillna(False).astype(bool) & (ru["GROWTH_X"] >= 2) & (ru["CREDITS_LAST_7D"] >= 1)].sort_values("CREDITS_LAST_7D", ascending=False)
        for r in grow.head(1).itertuples(index=False):
            items.append(("Rising", f"<b>{r.USER_NAME}</b> is at {r.GROWTH_X:.1f}× their usual weekly AI spend "
                                     f"({money(r.CREDITS_LAST_7D, f)} in 7 days)."))
    attention([(status_badge(k), t) for k, t in items])


def _ai_spend_tab(f, cur, spend, pspend):
    if spend.empty:
        empty_for("VW_AI_APP_DAILY", f, "AI spend")
        return
    total_ = num(spend, "AI_CREDITS")
    a, b = st.columns([1.3, 1], gap="medium")
    grain = grain_for(f.days)
    with a, card(f"{grain_word(grain)} AI spend", f"Split by the dimension you pick · {f.range_text}"):
        split = st.segmented_control("Split by", ["Product", "Cost type", "Department", "Business unit", "Surface"],
                                     key="ai_split", default="Product", label_visibility="collapsed")
        dim = {"Product": "AI_PRODUCT", "Cost type": "COST_CLASS", "Department": "DEPARTMENT",
               "Business unit": "BUSINESS_UNIT", "Surface": "SURFACE"}.get(split or "Product", "AI_PRODUCT")
        grain = grain_for(f.days)
        d = _top_other(spend, dim, "AI_CREDITS", 8)
        if dim == "COST_CLASS":
            d[dim] = d[dim].map(CLASS_LABELS).fillna(d[dim])
        d = d.assign(BUCKET=bucket(d["USAGE_DATE"], grain)).groupby(["BUCKET", dim], as_index=False)["AI_CREDITS"].sum()
        d["VALUE"] = scale(d["AI_CREDITS"], f)
        cmap = AI_PRODUCT_COLORS if dim == "AI_PRODUCT" else COST_CLASS_COLORS if dim == "COST_CLASS" else None
        show(chart_stacked(d, "BUCKET", "VALUE", dim, grain, colors=cmap, height=300, y_title=unit_title(f)))
    with b, card("By product", f"Spend, change against {f.prev_text}, and share" if f.compare else "Spend and share"):
        g = spend.groupby("AI_PRODUCT").agg(SPEND=("AI_CREDITS", "sum"))
        pg = pspend.groupby("AI_PRODUCT")["AI_CREDITS"].sum() if not pspend.empty else pd.Series(dtype=float)
        g["PREV"] = pg.reindex(g.index).fillna(0)
        g["CHANGE"] = _change(g["SPEND"], g["PREV"])
        g["SHARE"] = g["SPEND"] / g["SPEND"].sum() * 100
        g = g.sort_values("SPEND", ascending=False).reset_index()
        for c in ("SPEND", "PREV"):
            g[c] = scale(g[c], f)
        table(g[["AI_PRODUCT", "SPEND", "CHANGE", "SHARE"]],
              {"AI_PRODUCT": st.column_config.TextColumn("Product", width=150), "SPEND": _cr_cfg(f, "Spend"), "CHANGE": _pct_cfg("Change"), "SHARE": _share_cfg()})
        comp = num(spend[spend["COST_CLASS"].eq("AI_COMPUTE")], "AI_CREDITS")
        if comp > 0:
            st.caption(f"{money(comp, f)} ({comp / max(total_, 1e-9) * 100:.0f}%) of this is warehouse compute running AI SQL and agent tools.")
        ml = cur[cur["COST_CLASS"].eq("ML_COMPUTE")] if not cur.empty else cur
        rest = cur[cur["COST_CLASS"].eq("USAGE_ONLY")] if not cur.empty else cur
        notes = []
        if num(ml, "ML_COMPUTE_CREDITS") > 0:
            notes.append(f"ML compute reported separately: {money(num(ml, 'ML_COMPUTE_CREDITS'), f)} "
                         f"({', '.join(sorted(ml['AI_PRODUCT'].dropna().astype(str).unique()))}).")
        if num(rest, "TOKENS") > 0:
            notes.append(f"Cortex REST API: {_compact(num(rest, 'TOKENS'))} tokens with no credits in the usage view "
                         f"(they show up in Bill check as the gap).")
        for t in notes:
            st.caption(t)


def _ai_use_case_tab(f, spend, pspend):
    if spend.empty:
        empty_for("VW_AI_APP_DAILY", f, "AI spend")
        return
    g = spend.groupby("USE_CASE").agg(
        SPEND=("AI_CREDITS", "sum"), BU=("BUSINESS_UNIT", "first"), SOURCE=("USE_CASE_SOURCE", "first"),
        PRODUCTS=("AI_PRODUCT", lambda s: ", ".join(sorted(s.dropna().astype(str).unique()))),
        REQUESTS=("REQUESTS", "sum"), QUERIES=("QUERIES", "sum"))
    people = _attributed(spend).groupby("USE_CASE")["USER_NAME"].nunique()
    g["PEOPLE"] = people.reindex(g.index).fillna(0)
    pg = pspend.groupby("USE_CASE")["AI_CREDITS"].sum() if not pspend.empty else pd.Series(dtype=float)
    g["CHANGE"] = _change(g["SPEND"], pg.reindex(g.index).fillna(0))
    g["SHARE"] = g["SPEND"] / g["SPEND"].sum() * 100
    g["SOURCE"] = g["SOURCE"].map(SOURCE_LABELS).fillna(g["SOURCE"])
    g = g.sort_values("SPEND", ascending=False).reset_index()
    g["SPEND"] = scale(g["SPEND"], f)
    total_ = num(spend, "AI_CREDITS")
    mapped = num(spend[spend["USE_CASE_SOURCE"].ne("FALLBACK_PRODUCT_DEPARTMENT")], "AI_CREDITS") / total_ * 100 if total_ else 0
    a, b = st.columns([1, 1.6], gap="medium")
    with a, card("Top use cases", f"{len(g)} use cases · {mapped:.0f}% of spend has a named use case · {f.range_text}"):
        show(chart_hbar(g.assign(V=g["SPEND"].round(2)), "USE_CASE", "V", max_rows=12, title=unit_title(f), fmt=",.2f"))
    with b, card("All use cases", "Spend, change and share. 'New' means nothing was spent in the previous period"):
        table(g[["USE_CASE", "BU", "SPEND", "CHANGE", "SHARE", "PRODUCTS", "PEOPLE", "REQUESTS", "SOURCE"]],
              {"USE_CASE": st.column_config.TextColumn("Use case", width="medium"), "BU": "Business unit",
               "SPEND": _cr_cfg(f, "Spend"), "CHANGE": _pct_cfg("Change"), "SHARE": _share_cfg(),
               "PRODUCTS": "Products", "PEOPLE": st.column_config.NumberColumn("People", format="%d"),
               "REQUESTS": st.column_config.NumberColumn("Requests", format="%d"), "SOURCE": "Identified by"}, height=420)
    unmapped = num(spend[spend["USE_CASE_SOURCE"].eq("FALLBACK_PRODUCT_DEPARTMENT")], "AI_CREDITS")
    with st.expander(f"Name more use cases ({money(unmapped, f)} not mapped yet)", icon=":material/label:"):
        md(st, "Add rules to `AI_USE_CASE_MAP`; the lowest priority number wins. Match on query tag, agent or service name, role, "
               "user, department, product, function, model or warehouse. Or tag queries with JSON such as "
               "`{\"use_case\": \"Invoice extraction\", \"owner\": \"finance-data\"}` and they are picked up automatically.")
        st.code(f"INSERT INTO {SCHEMA}.AI_USE_CASE_MAP (PRIORITY, MATCH_FIELD, PATTERN, USE_CASE, BUSINESS_UNIT, OWNER) VALUES\n"
                "  (10, 'OBJECT_NAME', 'SUPPORT_COPILOT%', 'Support copilot agent', 'Support', 'support-eng'),\n"
                "  (20, 'USER_NAME',   'MAYA.R',           'Analytics ad-hoc AI',   'Analytics', 'maya.r');", language="sql")


def _ai_people_tab(f, spend, pspend):
    if spend.empty:
        empty_for("VW_AI_APP_DAILY", f, "AI spend")
        return
    a, b = st.columns([1, 1.7], gap="medium")
    with a, card("By department", "From user tags (AI_COST_CONFIG sets which tag)"):
        dep = spend.groupby("DEPARTMENT", as_index=False)["AI_CREDITS"].sum()
        dep["V"] = scale(dep["AI_CREDITS"], f).round(2)
        show(chart_hbar(dep, "DEPARTMENT", "V", max_rows=12, title=unit_title(f), fmt=",.2f"))
    with b, card("People", "Named users only"):
        ua = _attributed(spend)
        if ua.empty:
            empty("No user-attributed AI spend", "Spend in this period came from services without a user, such as Cortex Search.")
        else:
            g = ua.groupby("USER_NAME").agg(DEPT=("DEPARTMENT", "first"), TYPE=("USER_TYPE", "first"), SPEND=("AI_CREDITS", "sum"),
                                            PRODUCTS=("AI_PRODUCT", lambda s: ", ".join(sorted(s.dropna().astype(str).unique()))),
                                            REQUESTS=("REQUESTS", "sum"), DAYS=("USAGE_DATE", "nunique"))
            top_uc = ua.groupby(["USER_NAME", "USE_CASE"])["AI_CREDITS"].sum().reset_index().sort_values("AI_CREDITS").groupby("USER_NAME").tail(1)
            g["TOP_UC"] = top_uc.set_index("USER_NAME")["USE_CASE"].reindex(g.index)
            pu = _attributed(pspend).groupby("USER_NAME")["AI_CREDITS"].sum() if not pspend.empty else pd.Series(dtype=float)
            g["CHANGE"] = _change(g["SPEND"], pu.reindex(g.index).fillna(0))
            g = g.sort_values("SPEND", ascending=False).reset_index()
            g["SPEND"] = scale(g["SPEND"], f)
            table(g[["USER_NAME", "DEPT", "TYPE", "SPEND", "CHANGE", "TOP_UC", "PRODUCTS", "REQUESTS", "DAYS"]],
                  {"USER_NAME": "User", "DEPT": "Department", "TYPE": "Type", "SPEND": _cr_cfg(f, "Spend"), "CHANGE": _pct_cfg("Change"),
                   "TOP_UC": "Main use case", "PRODUCTS": "Products", "REQUESTS": st.column_config.NumberColumn("Requests", format="%d"),
                   "DAYS": st.column_config.NumberColumn("Active days", format="%d")}, height=380)
    un = num(spend[~spend["IS_USER_ATTRIBUTED"].fillna(False).astype(bool)], "AI_CREDITS")
    if un > 0:
        st.caption(f"{money(un, f)} ({un / num(spend, 'AI_CREDITS') * 100:.0f}%) has no user, mainly "
                   f"{', '.join(spend[~spend['IS_USER_ATTRIBUTED'].fillna(False).astype(bool)]['AI_PRODUCT'].value_counts().index[:2])}. "
                   f"It is charged to the service, and use cases still name it.")


def _ai_models_tab(f):
    m = load("VW_AI_APP_MODEL_DAILY", f.start, f.end)
    if m.empty:
        empty_for("VW_AI_APP_MODEL_DAILY", f, "model usage")
        return
    g = m.groupby(["AI_PRODUCT", "MODEL_NAME"], as_index=False)[
        ["CREDITS", "INPUT_TOKENS", "CACHE_READ_TOKENS", "OUTPUT_TOKENS", "TOTAL_TOKENS", "PAGES", "CALLS"]].sum()
    g["PER_1M"] = np.where(g["TOTAL_TOKENS"] > 0, g["CREDITS"] / g["TOTAL_TOKENS"] * 1e6, np.nan)
    g["PER_CALL"] = np.where(g["CALLS"] > 0, g["CREDITS"] / g["CALLS"], np.nan)
    g["CACHE"] = np.where(g["INPUT_TOKENS"] + g["CACHE_READ_TOKENS"] > 0,
                          g["CACHE_READ_TOKENS"] / (g["INPUT_TOKENS"] + g["CACHE_READ_TOKENS"]) * 100, np.nan)
    g["OUT_IN"] = np.where(g["INPUT_TOKENS"] > 0, g["OUTPUT_TOKENS"] / g["INPUT_TOKENS"], np.nan)
    g["SHARE"] = g["CREDITS"] / g["CREDITS"].sum() * 100 if g["CREDITS"].sum() else 0
    for c in ("CREDITS", "PER_1M", "PER_CALL"):
        g[c] = scale(g[c], f)
    g = g.sort_values("CREDITS", ascending=False)
    tokens, cr = num(m, "TOTAL_TOKENS"), num(m, "CREDITS")
    c1, c2, c3 = st.columns(3)
    with c1:
        kpi("Tokens processed", _compact(tokens), help="Input, cached and output tokens across every AI product.")
    with c2:
        kpi("Average per 1M tokens", money(cr / tokens * 1e6, f) if tokens else "—",
            help="Blended unit cost. Compare models doing the same job in the table.")
    with c3:
        cache = num(m, "CACHE_READ_TOKENS") / max(num(m, "INPUT_TOKENS") + num(m, "CACHE_READ_TOKENS"), 1) * 100
        kpi("Prompt cache hit", f"{cache:.0f}%", good_when="up",
            help="Share of input tokens served from cache. Agents and Cortex Code reuse long prompts; higher is cheaper.")
    a, b = st.columns([1, 1.8], gap="medium")
    with a, card("Spend by model"):
        bm = g.groupby("MODEL_NAME", as_index=False)["CREDITS"].sum().assign(V=lambda d: d["CREDITS"].round(2))
        show(chart_hbar(bm, "MODEL_NAME", "V", max_rows=10, title=unit_title(f), fmt=",.2f"))
    with b, card("Unit economics"):
        table(g[["MODEL_NAME", "AI_PRODUCT", "CALLS", "TOTAL_TOKENS", "CREDITS", "PER_1M", "PER_CALL", "CACHE", "OUT_IN", "SHARE"]],
              {"MODEL_NAME": "Model", "AI_PRODUCT": "Product", "CALLS": st.column_config.NumberColumn("Calls", format="%d"),
               "TOTAL_TOKENS": st.column_config.NumberColumn("Tokens", format="%d"), "CREDITS": _cr_cfg(f, "Spend"),
               "PER_1M": _cr_cfg(f, "Per 1M tokens", 3), "PER_CALL": _cr_cfg(f, "Per call", 4),
               "CACHE": st.column_config.NumberColumn("Cache hit", format="%.0f%%"),
               "OUT_IN": st.column_config.NumberColumn("Output ÷ input", format="%.2f"), "SHARE": _share_cfg()}, height=380)
    st.caption("A smaller model for classification, extraction or summaries is usually the largest AI saving. "
               "Agent and Cortex Code tokens are split per model from their granular token arrays.")


def _ai_agents_tab(f, spend, pspend):
    a_ = spend[spend["AI_PRODUCT"].isin(AGENT_PRODUCTS)] if not spend.empty else spend
    if a_.empty:
        empty("No agent usage in this period", "Cortex Agents and Snowflake Intelligence / CoWork usage appears here.")
        return
    a_ = a_.assign(AGENT=a_["OBJECT_NAME"].fillna("(no agent object)"))
    llm = a_["COST_CLASS"].eq("AI_SERVICE")
    g = a_.groupby("AGENT").agg(PRODUCT=("AI_PRODUCT", "first"), DEPT=("DEPARTMENT", lambda s: s.value_counts().index[0]),
                                LAST=("USAGE_DATE", "max"))
    g["LLM"] = a_[llm].groupby("AGENT")["AI_CREDITS"].sum()
    g["TOOLS"] = a_[~llm].groupby("AGENT")["AI_CREDITS"].sum()
    g["REQ"] = a_[llm].groupby("AGENT")["REQUESTS"].sum()
    g["PEOPLE"] = _attributed(a_).groupby("AGENT")["USER_NAME"].nunique()
    g = g.fillna({"LLM": 0, "TOOLS": 0, "REQ": 0, "PEOPLE": 0})
    g["TOTAL"] = g["LLM"] + g["TOOLS"]
    pa = pspend[pspend["AI_PRODUCT"].isin(AGENT_PRODUCTS)] if not pspend.empty else pspend
    pg = pa.assign(AGENT=pa["OBJECT_NAME"].fillna("(no agent object)")).groupby("AGENT")["AI_CREDITS"].sum() if not pa.empty else pd.Series(dtype=float)
    g["CHANGE"] = _change(g["TOTAL"], pg.reindex(g.index).fillna(0))
    g["PER_REQ"] = np.where(g["REQ"] > 0, g["TOTAL"] / g["REQ"], np.nan)
    g["TOOL_SHARE"] = np.where(g["TOTAL"] > 0, g["TOOLS"] / g["TOTAL"] * 100, np.nan)
    g = g.sort_values("TOTAL", ascending=False).reset_index()
    c1, c2, c3 = st.columns(3)
    with c1:
        kpi("Agent spend", money(num(g, "TOTAL"), f), help="Model tokens plus the warehouse credits of SQL the agents ran as tools.")
    with c2:
        kpi("Requests", _compact(num(g, "REQ")), help="Agent requests in the period.")
    with c3:
        kpi("Per request", money(num(g, "TOTAL") / num(g, "REQ"), f) if num(g, "REQ") else "—",
            help="Average all-in cost of one agent request.")
    a, b = st.columns([1.4, 1], gap="medium")
    grain = grain_for(f.days)
    with a, card(f"{grain_word(grain)} spend by agent", f"Model tokens plus SQL tools · {f.range_text}"):
        d = _top_other(a_, "AGENT", "AI_CREDITS", 6)
        d = d.assign(BUCKET=bucket(d["USAGE_DATE"], grain)).groupby(["BUCKET", "AGENT"], as_index=False)["AI_CREDITS"].sum()
        d["VALUE"] = scale(d["AI_CREDITS"], f)
        show(chart_stacked(d, "BUCKET", "VALUE", "AGENT", grain, height=280, y_title=unit_title(f)))
    with b, card("Where the money goes", "Model tokens vs SQL tools"):
        mm = g.melt(id_vars="AGENT", value_vars=["LLM", "TOOLS"], var_name="Part", value_name="C")
        mm["Part"] = mm["Part"].map({"LLM": "Model tokens", "TOOLS": "SQL tools (warehouse)"})
        mm["V"] = scale(mm["C"], f)
        show(chart_hbar(mm, "AGENT", "V", color="Part", max_rows=8, title=unit_title(f), fmt=",.2f",
                        color_map={"Model tokens": SERIES[0], "SQL tools (warehouse)": SERIES[1]}))
    for c in ("LLM", "TOOLS", "TOTAL", "PER_REQ"):
        g[c] = scale(g[c], f)
    with card("Agent scorecard", "All-in cost per agent: model tokens, SQL tools, requests and unit cost"):
        table(g[["AGENT", "PRODUCT", "TOTAL", "CHANGE", "LLM", "TOOLS", "TOOL_SHARE", "REQ", "PER_REQ", "PEOPLE", "DEPT", "LAST"]],
              {"AGENT": "Agent", "PRODUCT": "Product", "TOTAL": _cr_cfg(f, "Spend"), "CHANGE": _pct_cfg("Change"),
               "LLM": _cr_cfg(f, "Model"), "TOOLS": _cr_cfg(f, "SQL tools"), "TOOL_SHARE": st.column_config.NumberColumn("Tools %", format="%.0f%%"),
               "REQ": st.column_config.NumberColumn("Requests", format="%d"), "PER_REQ": _cr_cfg(f, "Per request", 4),
               "PEOPLE": st.column_config.NumberColumn("People", format="%d"), "DEPT": "Main department",
               "LAST": st.column_config.DateColumn("Last used", format="D MMM YYYY")})


def _ai_code_tab(f, spend, pspend):
    c_ = spend[spend["AI_PRODUCT"].eq("Cortex Code")] if not spend.empty else spend
    if c_.empty:
        empty("No Cortex Code usage in this period", "Cortex Code in Snowsight, the CLI and the desktop app appears here.")
        return
    pc = pspend[pspend["AI_PRODUCT"].eq("Cortex Code")] if not pspend.empty else pspend
    users_n, pusers_n = c_["USER_NAME"].nunique(), (pc["USER_NAME"].nunique() if not pc.empty else 0)
    tot = num(c_, "AI_CREDITS")
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Developers", f"{users_n}", delta_text(users_n, pusers_n, f) if f.compare else None, good_when="up")
    with c2:
        kpi("Spend", money(tot, f), delta_text(tot, num(pc, "AI_CREDITS"), f))
    with c3:
        kpi("Per developer", money(tot / users_n, f) if users_n else "—", help="Spend divided by developers active in the period.")
    with c4:
        kpi("Requests", _compact(num(c_, "REQUESTS")))
    a, b = st.columns([1.3, 1], gap="medium")
    grain = grain_for(f.days)
    with a, card(f"{grain_word(grain)} spend by surface", f"Snowsight, CLI and desktop · {f.range_text}"):
        d = c_.assign(BUCKET=bucket(c_["USAGE_DATE"], grain)).groupby(["BUCKET", "SURFACE"], as_index=False)["AI_CREDITS"].sum()
        d["VALUE"] = scale(d["AI_CREDITS"], f)
        show(chart_stacked(d, "BUCKET", "VALUE", "SURFACE", grain, height=260, y_title=unit_title(f)))
    with b, card("Developers", "Last 30 days, by spend"):
        cu = load("VW_AI_CORTEX_CODE_USERS")
        if cu.empty:
            empty_for("VW_AI_CORTEX_CODE_USERS")
        else:
            cu = cu.sort_values("CREDITS_30D", ascending=False).assign(V=lambda d: scale(d["CREDITS_30D"], f))
            table(cu[["USER_NAME", "DEPARTMENT", "V", "ACTIVE_DAYS_30D", "SURFACES", "FIRST_USE"]],
                  {"USER_NAME": "User", "DEPARTMENT": "Department", "V": _cr_cfg(f, "30-day spend"),
                   "ACTIVE_DAYS_30D": st.column_config.NumberColumn("Days active", format="%d"), "SURFACES": "Surfaces",
                   "FIRST_USE": st.column_config.DateColumn("Since", format="MMM YYYY")}, height=260)


def _ai_queries_tab(f):
    q = load("VW_AI_APP_TOP_QUERIES", f.start, f.end)
    if q.empty:
        empty_for("VW_AI_APP_TOP_QUERIES", f, "AI SQL queries")
        return
    q = q.sort_values("TOTAL_CREDITS", ascending=False).head(60).reset_index(drop=True)
    q["WH_SHARE"] = np.where(q["TOTAL_CREDITS"] > 0, q["WAREHOUSE_CREDITS"] / q["TOTAL_CREDITS"] * 100, np.nan)
    shown = q.copy()
    for c in ("AI_CREDITS", "WAREHOUSE_CREDITS", "TOTAL_CREDITS"):
        shown[c] = scale(shown[c], f)
    with card("Most expensive AI queries", f"AI credits plus the warehouse credits of the same query · {f.range_text}. "
              "Select a row to see its SQL."):
        ev = table(shown[["FIRST_SEEN", "USER_NAME", "USE_CASE", "FUNCTIONS", "MODELS", "TOTAL_CREDITS", "AI_CREDITS",
                        "WAREHOUSE_CREDITS", "WH_SHARE", "WAREHOUSE_NAME", "ELAPSED_SECONDS"]],
                 {"FIRST_SEEN": st.column_config.DatetimeColumn("When", format="D MMM, HH:mm"), "USER_NAME": "User",
                  "USE_CASE": "Use case", "FUNCTIONS": "Functions", "MODELS": "Model", "TOTAL_CREDITS": _cr_cfg(f, "Total", 3),
                  "AI_CREDITS": _cr_cfg(f, "AI", 3), "WAREHOUSE_CREDITS": _cr_cfg(f, "Warehouse", 3),
                  "WH_SHARE": st.column_config.NumberColumn("Warehouse %", format="%.0f%%"), "WAREHOUSE_NAME": "Warehouse",
                  "ELAPSED_SECONDS": st.column_config.NumberColumn("Seconds", format="%.0f")},
                 height=360, key="ai_q_table", select=True)
    try:
        sel = ev.selection.rows if ev is not None else []
    except Exception:
        sel = []
    if sel:
        r = q.iloc[sel[0]]
        md(st, f"<span class='ci-note'>Query <code>{r['QUERY_ID']}</code> · {r['WAREHOUSE_NAME']} ({txt(r.get('WAREHOUSE_SIZE'))}) · "
               f"{int(numv(r.get('ROWS_PRODUCED'))):,} rows · {txt(r.get('EXECUTION_STATUS'))}</span>")
        st.code(txt(r.get("QUERY_TEXT_PREVIEW")), language="sql")
    else:
        st.caption("When the warehouse share is high, the AI call is cheap but the SQL around it is not: filter rows before calling the model.")


def _ai_alerts_tab(f):
    an = load("VW_AI_DAILY_ANOMALIES", f.start, f.end)
    ru = load("VW_AI_NEW_AND_RISING_USERS")
    a, b = st.columns([1.4, 1], gap="medium")
    with a, card("Daily spend against its 28-day baseline", "Pick a product. Red days are spikes, amber days are new spend; "
                 "the line is the average of the previous 28 days"):
        if an.empty:
            empty_for("VW_AI_DAILY_ANOMALIES", f, "AI spend")
        else:
            flagged = an[an["IS_SPIKE"].fillna(False).astype(bool) | an["IS_NEW_SPEND"].fillna(False).astype(bool)
                         | an["IS_DROP_TO_ZERO"].fillna(False).astype(bool)]
            an = an.assign(AI_PRODUCT=an["AI_PRODUCT"].fillna("(none)"))
            flagged = flagged.assign(AI_PRODUCT=flagged["AI_PRODUCT"].fillna("(none)"))
            prods = list(an.groupby("AI_PRODUCT")["CREDITS"].sum().sort_values(ascending=False).index)
            default = flagged.sort_values("USAGE_DATE")["AI_PRODUCT"].iloc[-1] if not flagged.empty else prods[0]
            default = default if default in prods else prods[0]
            p = st.selectbox("Product", prods, index=prods.index(default), key="ai_an_prod", label_visibility="collapsed")
            x = an[an["AI_PRODUCT"].eq(p)].copy()
            x["V"], x["B"] = scale(x["CREDITS"], f), scale(x["BASELINE_AVG"], f)
            x["FLAG"] = np.where(x["IS_SPIKE"].fillna(False).astype(bool), "Spike",
                                 np.where(x["IS_NEW_SPEND"].fillna(False).astype(bool), "New spend", "Normal"))
            show(chart_flagged_bars(x, "USAGE_DATE", "V", "FLAG", baseline="B", height=260, y_title=unit_title(f)))
            if not flagged.empty:
                fl = flagged.sort_values("USAGE_DATE", ascending=False).assign(
                    KIND=lambda d: np.where(d["IS_SPIKE"].fillna(False).astype(bool), "Spike",
                                            np.where(d["IS_NEW_SPEND"].fillna(False).astype(bool), "New spend", "Dropped to zero")),
                    V=lambda d: scale(d["CREDITS"], f), B=lambda d: scale(d["BASELINE_AVG"], f))
                table(fl[["USAGE_DATE", "AI_PRODUCT", "KIND", "V", "B", "Z_SCORE"]],
                      {"USAGE_DATE": st.column_config.DateColumn("Day", format="D MMM YYYY"), "AI_PRODUCT": "Product", "KIND": "Signal",
                       "V": _cr_cfg(f, "Spend"), "B": _cr_cfg(f, "28-day average"), "Z_SCORE": st.column_config.NumberColumn("z", format="%.1f")})
            else:
                st.caption("No spikes, new spend or drops in this period.")
    with b, card("New and rising users", "Spend in the last 7 days against each person's previous 4-week average"):
        if ru.empty:
            empty_for("VW_AI_NEW_AND_RISING_USERS")
        else:
            is_new = ru["IS_NEW_USER"].fillna(False).astype(bool)
            r = ru.assign(SIGNAL=np.where(is_new, "New", np.where(ru["GROWTH_X"].fillna(0) >= 2, "Rising", "")),
                          GROWTH_X=ru["GROWTH_X"].where(~is_new),
                          V=lambda d: scale(d["CREDITS_LAST_7D"], f)).sort_values("CREDITS_LAST_7D", ascending=False)
            table(r[["USER_NAME", "SIGNAL", "V", "GROWTH_X", "DEPARTMENT", "PRODUCTS_LAST_7D"]],
                  {"USER_NAME": "User", "SIGNAL": "Signal", "V": _cr_cfg(f, "Last 7 days"),
                   "GROWTH_X": st.column_config.NumberColumn("× usual", format="%.1f"), "DEPARTMENT": "Department",
                   "PRODUCTS_LAST_7D": "Products"}, height=330)


def _ai_bill_tab(f, rec):
    if rec.empty:
        empty_for("VW_AI_RECONCILIATION_DAILY", f, "AI metering")
    else:
        met, att = num(rec, "METERED_CREDITS_USED"), num(rec, "ATTRIBUTED_AI_SERVICE_CREDITS")
        ua = num(rec, "USER_AI_USAGE_CREDITS")
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            kpi("Billed for AI", money(met, f), help="METERING_DAILY_HISTORY rows for AI service types.")
        with c2:
            kpi("Found in usage views", money(att, f), help="AI service credits in the fact view, after removing double counting.")
        with c3:
            kpi("Gap", money(met - att, f) + (f" · {(met - att) / met * 100:.1f}%" if met else ""),
                help="Usage Snowflake meters without per-request credits, such as the Cortex REST API, plus latency at the edges.")
        with c4:
            kpi("Snowflake's per-user view", money(ua, f) if ua else "—",
                help="USER_AI_USAGE_HISTORY, available from 1 Mar 2026. A second opinion on the attributed total.")
        x = rec.melt(id_vars="USAGE_DATE", value_vars=["METERED_CREDITS_USED", "ATTRIBUTED_AI_SERVICE_CREDITS", "USER_AI_USAGE_CREDITS"],
                     var_name="Series", value_name="C").dropna()
        x["Series"] = x["Series"].map({"METERED_CREDITS_USED": "Billed (metering)", "ATTRIBUTED_AI_SERVICE_CREDITS": "Found in usage views",
                                       "USER_AI_USAGE_CREDITS": "Snowflake per-user view"})
        x["V"] = scale(x["C"], f)
        with card("Billed vs explained, per day", "Hover for all three numbers on one day. The last 2 days can be incomplete"):
            show(chart_lines(x, "USAGE_DATE", "V", "Series", "Day", height=250, y_title=unit_title(f),
                             colors={"Billed (metering)": INK2, "Found in usage views": SERIES[0], "Snowflake per-user view": SERIES[2]},
                             order=["Billed (metering)", "Found in usage views", "Snowflake per-user view"],
                             dashed=("Snowflake per-user view",)))
    s = load("VW_AI_SOURCE_STATUS")
    if s.empty:
        empty_for("VW_AI_SOURCE_STATUS")
    else:
        with card("Sources", "Which ACCOUNT_USAGE views fed the model at the last refresh, and how far behind each one is"):
            s = s.assign(STATE=s["STATUS"].map({"LIVE": "Live", "PLACEHOLDER": "Placeholder"}).fillna(s["STATUS"]),
                         C=lambda d: scale(d["COUNTED_CREDITS"], f)).sort_values(["STATUS", "TARGET_VIEW"], ascending=[False, True])
            table(s[["TARGET_VIEW", "STATE", "SOURCE_USED", "ROW_COUNT", "FIRST_ROW", "LAST_ROW", "HOURS_SINCE_LAST_ROW", "C", "MESSAGE"]],
                  {"TARGET_VIEW": "View", "STATE": "State", "SOURCE_USED": "ACCOUNT_USAGE source",
                   "ROW_COUNT": st.column_config.NumberColumn("Rows", format="%d"),
                   "FIRST_ROW": st.column_config.DateColumn("From", format="D MMM YYYY"), "LAST_ROW": st.column_config.DatetimeColumn("Latest", format="D MMM, HH:mm"),
                   "HOURS_SINCE_LAST_ROW": st.column_config.NumberColumn("Hours behind", format="%.1f"), "C": _cr_cfg(f, "Counted (all time)"),
                   "MESSAGE": st.column_config.TextColumn("Why it is a placeholder", width="large")}, height=320)


# -----------------------------------------------------------------------------
# Budget & forecast
# -----------------------------------------------------------------------------
def page_budget():
    f = Filters()
    today, ms = f.today, f.today.replace(day=1)
    last_ms = _add_months(ms, -1)
    svc = load("VW_COST_BY_SERVICE", last_ms - timedelta(days=20), today)
    if svc.empty:
        empty_for("VW_COST_BY_SERVICE", f, "metered usage")
        return
    daily = svc.groupby("USAGE_DATE")["TOTAL_CREDITS"].sum().sort_index()
    complete = daily[daily.index < pd.Timestamp(today)]
    this_month = complete[complete.index >= pd.Timestamp(ms)]
    last_month = complete[(complete.index >= pd.Timestamp(last_ms)) & (complete.index < pd.Timestamp(ms))]
    dim = (_add_months(ms, 1) - timedelta(days=1)).day
    mtd = float(this_month.sum())
    same_days_last = float(last_month[last_month.index.day <= max(today.day - 1, 1)].sum())
    pace = float(complete.tail(7).mean()) if len(complete) >= 5 else None
    sd = float(complete.tail(14).std()) if len(complete) >= 8 else 0.0
    remaining = dim - today.day + 1
    forecast = mtd + pace * remaining if pace is not None else None
    spread = 1.28 * sd * math.sqrt(remaining) if pace is not None else 0
    guard = load("VW_GOVERNANCE_GUARDRAILS")
    sf_budget = None
    if not guard.empty:
        b = guard[guard["GUARDRAIL_TYPE"].astype(str).eq("BUDGET")]
        if not b.empty and pd.notna(b["CREDIT_QUOTA"].iloc[0]):
            sf_budget = float(b["CREDIT_QUOTA"].iloc[0])
    a, b = st.columns([3, 1.3], vertical_alignment="bottom")
    bname = guard[guard['GUARDRAIL_TYPE'].astype(str).eq('BUDGET')]['NAME'].iloc[0] if sf_budget else None
    md(a, f"<div class='ci-h' style='font-size:1.15rem'>{ms:%B %Y}</div><div class='ci-note'>Budget "
          + (f"from Snowflake budget <b>{bname}</b>, editable for what-if" if sf_budget else "not set in Snowflake. Enter one to track against it")
          + ".</div>", unsafe_allow_html=True)
    budget = b.number_input("Monthly budget (credits)", min_value=0.0, step=50.0,
                            value=float(st.session_state.get("budget_override") or sf_budget or 0.0), key="budget_input")
    st.session_state["budget_override"] = budget or None
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Month to date", money(mtd, f), f"{pct_change(mtd, same_days_last):+.1f}% vs same days last month" if same_days_last else None,
            spark=scale(this_month.values, f), help="Complete days only. Today is still being metered.", alt=alt_money(mtd, f))
    with c2:
        kpi("Forecast for month end", money(forecast, f) if forecast is not None else "—", alt=alt_money(forecast, f) if forecast else None,
            delta=f"{money(forecast - spread, f)} – {money(forecast + spread, f)}" if forecast is not None and spread else None,
            help="Spend so far plus the last 7 days' average for each remaining day. The range is an 80% band "
                 "assuming daily spend varies like the last 14 days.")
    with c3:
        used = mtd / budget * 100 if budget else None
        kpi("Budget used", f"{used:.0f}%" if used is not None else "—",
            f"{(today.day - 1) / dim * 100:.0f}% of the month gone" if used is not None else None, good_when="down")
    with c4:
        if budget and pace:
            left = budget - mtd
            runway = None if left <= 0 else today + timedelta(days=int(left / pace))
            if left <= 0:
                kpi("Budget runs out", "Already over", f"by {money(-left, f)}")
            elif runway and runway <= ms.replace(day=dim):
                kpi("Budget runs out", f"{runway:%d %b}", f"{(ms.replace(day=dim) - runway).days} days before month end")
            else:
                kpi("Budget runs out", "Not this month", f"{money(budget - forecast, f)} headroom" if forecast else None, good_when="up")
        else:
            kpi("Budget runs out", "—", help="Set a monthly budget to see when it runs out at the current pace.")
    days = pd.date_range(pd.Timestamp(ms), periods=dim, freq="D")
    actual = this_month.reindex(days[days < pd.Timestamp(today)]).fillna(0).cumsum()
    lm_name = f"{last_ms:%B}"
    series = [pd.DataFrame({"DAY": actual.index, "VALUE": scale(actual.values, f), "Series": "This month"})]
    lm = last_month.copy()
    lm.index = [pd.Timestamp(ms) + pd.Timedelta(days=d.day - 1) for d in lm.index]
    lm = lm[lm.index < pd.Timestamp(ms) + pd.Timedelta(days=dim)].cumsum()
    series.append(pd.DataFrame({"DAY": lm.index, "VALUE": scale(lm.values, f), "Series": lm_name}))
    before, after = [], []
    if forecast is not None:
        start_v = float(actual.iloc[-1]) if len(actual) else 0.0
        start_d = actual.index[-1] if len(actual) else pd.Timestamp(ms) - pd.Timedelta(days=1)
        proj_days = pd.date_range(start_d, pd.Timestamp(ms) + pd.Timedelta(days=dim - 1), freq="D")
        k = np.arange(len(proj_days))
        mid = start_v + pace * k
        sp_ = 1.28 * sd * np.sqrt(k)
        series.append(pd.DataFrame({"DAY": proj_days, "VALUE": scale(mid, f), "Series": "Forecast"}))
        if spread:
            band = pd.DataFrame({"DAY": proj_days, "LO": scale(mid - sp_, f), "HI": scale(mid + sp_, f)})
            before.append(alt.Chart(band).mark_area(opacity=.1, color=SERIES[0]).encode(x="DAY:T", y="LO:Q", y2="HI:Q"))
    if budget:
        bdf = pd.DataFrame({"B": [scale(budget, f)], "L": [f"Budget {money(budget, f)}"], "DAY": [pd.Timestamp(ms)]})
        after.append(alt.Chart(bdf).mark_rule(color=STATUS["critical"], strokeWidth=1.5).encode(
            y="B:Q", tooltip=[alt.Tooltip("B:Q", title="Budget", format=",.0f")]))
        after.append(alt.Chart(bdf).mark_text(align="left", dx=4, dy=-7, color=BAD, fontSize=11, fontWeight=600).encode(
            x="DAY:T", y="B:Q", text="L:N"))
    data = pd.concat(series, ignore_index=True)
    with card("Cumulative spend this month", f"Against {lm_name} and the forecast · shaded band is the 80% range"
              + (" · red line is the budget" if budget else "")):
        show(chart_lines(data, "DAY", "VALUE", "Series", "Day", colors={"This month": SERIES[0], lm_name: INK3, "Forecast": SERIES[0]},
                         order=["This month", lm_name, "Forecast"], height=300, y_title=f"Cumulative {unit_title(f).lower()}",
                         value_fmt=",.1f", dashed=("Forecast",), before=before, after=after))
    capacity_card(f)
    a, b = st.columns(2, gap="medium")
    with a:
        with card("Cost spikes", f"Warehouse days more than 2 standard deviations from their 14-day baseline · {f.range_text}"):
            an = load("VW_COST_ANOMALIES", f.start, f.end)
            if an.empty:
                empty_for("VW_COST_ANOMALIES", f, "anomaly scores")
            else:
                flag = an[an["ANOMALY_FLAG"].astype(str).isin(["SPIKE", "DROP"])]
                pts = an.assign(VALUE=scale(an["DAILY_CREDITS"], f))
                pts["USAGE_DATE"] = pd.to_datetime(pts["USAGE_DATE"])
                dots = alt.Chart(pts[pts["ANOMALY_FLAG"].astype(str).isin(["SPIKE", "DROP"])]).mark_point(
                    filled=True, size=110, color=STATUS["critical"], stroke=SURFACE, strokeWidth=2, opacity=1).encode(
                    x="USAGE_DATE:T", y="VALUE:Q", shape=alt.Shape("ANOMALY_FLAG:N", legend=None,
                                                                    scale=alt.Scale(domain=["SPIKE", "DROP"], range=["triangle-up", "triangle-down"])),
                    tooltip=[alt.Tooltip("ANOMALY_FLAG:N", title="Signal"), "WAREHOUSE_NAME",
                             alt.Tooltip("USAGE_DATE:T", format="%a %d %b"), alt.Tooltip("VALUE:Q", format=",.2f"),
                             alt.Tooltip("Z_SCORE:Q", title="σ", format=".1f")])
                show(chart_lines(pts, "USAGE_DATE", "VALUE", "WAREHOUSE_NAME", "Day", height=240, y_title=unit_title(f),
                                 after=[dots]))
                if len(flag):
                    t = flag.sort_values("Z_SCORE", key=lambda s: s.abs(), ascending=False)
                    table(t[["USAGE_DATE", "WAREHOUSE_NAME", "ANOMALY_FLAG", "DAILY_CREDITS", "AVG_14D", "Z_SCORE"]],
                          {"USAGE_DATE": st.column_config.DateColumn("Date", format="D MMM"), "WAREHOUSE_NAME": "Warehouse",
                           "ANOMALY_FLAG": "Type", "DAILY_CREDITS": st.column_config.NumberColumn("Credits", format="%.1f"),
                           "AVG_14D": st.column_config.NumberColumn("Usual day", format="%.1f"),
                           "Z_SCORE": st.column_config.NumberColumn("σ", format="%.1f")}, height=200)
                else:
                    st.caption("No spikes or drops in this period.")
    with b:
        with card("Guardrails", "Snowflake budgets and resource monitors"):
            if guard.empty:
                empty_for("VW_GOVERNANCE_GUARDRAILS")
            else:
                g = guard.assign(OK=~guard["ACTION_RECOMMENDATION"].astype(str).str.upper().str.startswith("DO"))
                g["State"] = np.where(g["OK"], "Protected", "Action needed")
                g["NAME"] = g["NAME"].astype(str) + np.where(g["GUARDRAIL_TYPE"].astype(str).eq("BUDGET"), " (budget)", " (monitor)")
                table(g[["State", "NAME", "CREDIT_QUOTA", "PCT_USED", "SUSPEND_AT_PCT"]],
                      {"NAME": "Name", "CREDIT_QUOTA": st.column_config.NumberColumn("Quota", format="%.0f"),
                       "PCT_USED": st.column_config.ProgressColumn("Used", format="%.0f%%", min_value=0, max_value=100),
                       "SUSPEND_AT_PCT": st.column_config.NumberColumn("Suspends at", format="%.0f%%")}, height=180)
            vel = load("VW_COST_VELOCITY", today - timedelta(days=7), today)
            if not vel.empty:
                latest = vel.sort_values("USAGE_DATE").groupby("SERVICE_TYPE").tail(1)
                hot = latest[~latest["DRIFT_STATUS"].astype(str).isin(["STABLE"])]
                md(st, "<div class='ci-kicker'>Accelerating services · latest day vs its 7-day average</div>", unsafe_allow_html=True)
                if hot.empty:
                    st.caption("Every service is running at its usual pace.")
                else:
                    for _, r in hot.iterrows():
                        md(st, f"<div class='ci-mover'><span>{service_label(r['SERVICE_TYPE'])}</span>"
                                    f"<span class='{'ci-up' if r['DRIFT_STATUS'] in ('SPIKE', 'ACCELERATING') else 'ci-down'}'>"
                                    f"{str(r['DRIFT_STATUS']).title()} · {money(r['DAILY_CREDITS'], f)} vs {money(r['ROLLING_AVG_7D'], f)}/day</span></div>",
                                    unsafe_allow_html=True)


# -----------------------------------------------------------------------------
# Access
# -----------------------------------------------------------------------------
STATUS_LABELS = {"ACTIVE": "Active", "INACTIVE_30D+": "Inactive 30d+", "DORMANT_90D+": "Dormant 90d+",
                 "NEVER_LOGGED_IN": "Never logged in", "INACTIVE": "Inactive 30d+"}


def page_access():
    f = Filters()
    users, posture = load("VW_IDLE_USERS"), load("VW_IDENTITY_POSTURE")
    logins, sess = load("VW_LOGIN_HISTORY", f.start, f.end), load("VW_CLIENT_SESSIONS", f.start, f.end)
    if users.empty and posture.empty:
        empty_for("VW_IDLE_USERS")
        return
    u = users.merge(posture[["USER_NAME", "USER_TYPE", "HAS_MFA", "DISABLED", "DEFAULT_ROLE"]], on="USER_NAME", how="left") \
        if not posture.empty else users.assign(USER_TYPE=None, HAS_MFA=None, DISABLED=False, DEFAULT_ROLE=None)
    u["Status"] = u["STATUS"].astype(str).map(STATUS_LABELS).fillna(u["STATUS"].astype(str))
    u["Type"] = u["USER_TYPE"].fillna("PERSON").astype(str).str.title()
    person = u["Type"].isin(["Person", "None", ""])
    stale = u["Status"].isin(["Dormant 90d+", "Never logged in"])
    nomfa = person & ~u["HAS_MFA"].fillna(False).astype(bool) & ~u["DISABLED"].fillna(False).astype(bool)
    failed = num(logins, "FAILED_LOGINS")
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Accounts", f"{len(u)}", help=f"{int(person.sum())} people, {int((~person).sum())} service accounts.")
    with c2:
        kpi("Dormant or never used", f"{int(stale.sum())}", help="No login in 90+ days, or never logged in. Disable these first.")
    with c3:
        kpi("People without MFA", f"{int(nomfa.sum())}", help="Interactive users with no MFA enrolled. Service accounts should use key-pair auth instead.")
    with c4:
        kpi("Failed logins", f"{int(failed):,}", help=f"LOGIN_HISTORY · {f.range_text}")
    a, b = st.columns([1.5, 1], gap="medium")
    with a, card("Accounts", "Current state, not affected by the date range"):
        pick = st.pills("Status", ["All", "Needs review", "Active"], default="Needs review", key="acc_filter") or "All"
        view = u if pick == "All" else u[stale | nomfa | u["Status"].eq("Inactive 30d+")] if pick == "Needs review" else u[u["Status"].eq("Active")]
        view = view.assign(MFA=np.where(view["Type"].eq("Service"), "n/a", np.where(view["HAS_MFA"].fillna(False).astype(bool), "Yes", "No")))
        table(view.sort_values("DAYS_SINCE_LOGIN", ascending=False, na_position="first")[
                  ["USER_NAME", "Type", "Status", "DAYS_SINCE_LOGIN", "MFA", "DEFAULT_ROLE", "QUERIES_30D"]],
              {"USER_NAME": "User", "DAYS_SINCE_LOGIN": st.column_config.NumberColumn("Days since login", format="%d"),
               "DEFAULT_ROLE": "Default role", "QUERIES_30D": st.column_config.NumberColumn("Queries 30d", format="%d")}, height=360)
    with b:
        with card("Sign-ins", f"Successful vs failed · {f.range_text}"):
            if logins.empty:
                empty_for("VW_LOGIN_HISTORY", f, "logins")
            else:
                grain = grain_for(f.days)
                l = logins.assign(BUCKET=bucket(logins["LOGIN_DATE"], grain)).groupby("BUCKET", as_index=False)[["SUCCESSFUL_LOGINS", "FAILED_LOGINS"]].sum()
                l = l.melt("BUCKET", var_name="Result", value_name="N")
                l["Result"] = l["Result"].map({"SUCCESSFUL_LOGINS": "Succeeded", "FAILED_LOGINS": "Failed"})
                show(chart_stacked(l, "BUCKET", "N", "Result", grain, {"Succeeded": SEQ_BLUE[1], "Failed": STATUS["critical"]},
                                   ["Succeeded", "Failed"], height=190, y_title="Logins", value_fmt=",.0f"))
                top_fail = logins.groupby("USER_NAME")["FAILED_LOGINS"].sum().sort_values(ascending=False)
                top_fail = top_fail[top_fail > 0].head(5)
                if len(top_fail):
                    st.caption("Most failed attempts: " + ", ".join(f"{k} ({int(v)})" for k, v in top_fail.items()))
        if not sess.empty:
            with card("How people connect", f"Sessions by client · {f.range_text}"):
                g = sess.groupby("CLIENT_APPLICATION", as_index=False)["SESSION_COUNT"].sum()
                show(chart_hbar(g, "CLIENT_APPLICATION", "SESSION_COUNT", fmt=",.0f", max_rows=8))


# -----------------------------------------------------------------------------
# Data health
# -----------------------------------------------------------------------------
def account_card(f):
    """Account type, contract and pricing in one place, with where each fact came from."""
    p = account_profile()
    rows = [("Account", p.get("account") or "—"), ("Organization", p.get("org") or "—"),
            ("Region", str(p.get("region") or "—").split(".")[-1]),
            ("Edition", f"{p.get('edition') or 'Unknown'}" + (f" ({p['edition_from']})" if p.get("edition_from") else "")),
            ("Contract", f"{p.get('contract') or 'Unknown'}" + (f" · {p['contract_note']}" if p.get("contract_note") else "")),
            ("Price per credit", f"{f.sym}{f.rate:,.2f} ({f.rate_from})")]
    if p.get("billed_rate") and p.get("rate_from") != "billed usage":
        rows.append(("Billed per credit, 30 days", f"{f.sym}{p['billed_rate']:,.2f}"))
    if p.get("list_rate"):
        exact = list_price(p.get("edition"), p.get("region"))[1]
        where = str(p.get("region") or "").split(".")[-1] if exact else "AWS US East"
        rows.append(("List price for this edition", f"${p['list_rate']:,.2f} ({where}, on demand)"))
    if p.get("billed_note"):
        rows.append(("Billing", p["billed_note"]))
    if p.get("storage_rate_tb"):
        rows.append(("Storage", f"{f.sym}{p['storage_rate_tb']:,.2f} per TB-month"))
    if p.get("currency"):
        rows.append(("Currency", p["currency"]))
    md(st, "<div class='ci-kv'>" + "".join(f"<span>{html.escape(k)}</span><b>{html.escape(str(v))}</b>" for k, v in rows)
       + "</div>", unsafe_allow_html=True)
    if p.get("rate_note"):
        st.caption(p["rate_note"])
    sr = p.get("service_rates") or {}
    if len(set(round(v, 2) for v in sr.values())) > 1:
        st.caption("Rates differ by service: " + ", ".join(f"{k.lower().replace('_', ' ')} {f.sym}{v:,.2f}"
                                                            for k, v in sorted(sr.items(), key=lambda kv: -kv[1])[:6]))


def capacity_card(f):
    """Pre-purchased capacity: what is left, how fast it burns, and whether it lasts to the contract end."""
    p = account_profile()
    left, burn, end = numv(p.get("capacity_left")) + numv(p.get("rollover_left")), numv(p.get("daily_burn")), p.get("contract_end")
    if p.get("contract") in ("Trial", "Extended trial") and numv(p.get("free_left")) > 0:
        with card("Free trial balance", "Free usage credits left on this trial"):
            days = p.get("trial_days_left")
            kpi("Free usage left", f"{f.sym}{numv(p['free_left']):,.0f}",
                f"{days} days left in the trial" if days is not None else None, good_when="up",
                help="From ORGANIZATION_USAGE.REMAINING_BALANCE_DAILY. A trial ends when its days run out (30, or 120 "
                     "for student and event trials) or when this reaches zero.")
        return
    if p.get("contract") != "Capacity" or left <= 0:
        return
    with card("Capacity runway", "Pre-purchased balance left and how long it lasts at the last 30 days' pace"):
        a, b, c = st.columns(3)
        with a:
            kpi("Capacity left", f"{f.sym}{_compact(left)}", help="Capacity plus rollover balance, organization-wide.")
        with b:
            kpi("Burn per day", f"{f.sym}{_compact(burn)}" if burn else "—", help="Average of the last 30 days, all accounts.")
        with c:
            if burn > 0:
                runs_out = today_utc() + timedelta(days=int(left / burn))
                if end:
                    gap = (runs_out - end).days
                    note = (f"{abs(gap)} days before the contract ends" if gap < 0 else
                            f"{gap} days after the contract ends")
                    kpi("Runs out", f"{runs_out:%d %b %Y}", ("-" if gap < 0 else "+") + note, good_when="up",
                        help=f"Contract ends {end:%d %b %Y}. Running out early means overage at on-demand prices; "
                             f"running long means unused capacity (check your rollover terms).")
                else:
                    kpi("Runs out", f"{runs_out:%d %b %Y}")
            else:
                kpi("Runs out", "—")


def page_health():
    user, role = session_context()
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        kpi("Source", "Sample data" if is_demo() else "Snowflake", help="Sample data is used when no Snowflake connection is available.")
    with c2:
        kpi("Role", role, help=f"Signed in as {user}. Streamlit in Snowflake runs queries with the app owner's role.")
    with c3:
        kpi("Cache", f"{CACHE_TTL // 60} min", help="Each view and window is fetched once and shared by every viewer for this long.")
    with c4:
        kpi("Version", APP_VERSION, help=f"Schema {SCHEMA}")
    accuracy_section(Filters())
    a, b = st.columns([1.6, 1], gap="medium")
    with a, card("Sources loaded this session", "Every view this session read, with freshness and timing"):
        b1, b2 = st.columns(2)
        if b1.button("Check every source", icon=":material/fact_check:", use_container_width=True,
                     help="Reads every view for the last 30 days, so you can see access and freshness in one place."):
            t = today_utc()
            with st.spinner("Reading every view…"):
                for v, col in VIEWS.items():
                    _ = load(v, t - timedelta(days=29), t) if col else load(v)
        if b2.button("Clear cache and reload", icon=":material/refresh:", use_container_width=True):
            st.cache_data.clear()
            st.session_state.pop("_failed", None)
            st.session_state.pop("_loads", None)
            st.rerun()
        loads = pd.DataFrame(st.session_state.get("_loads", {}).values())
        if loads.empty:
            st.caption("Nothing loaded yet. Open a page or check every source.")
        else:
            t = pd.Timestamp(today_utc())
            lag = pd.to_datetime(loads["Latest data"], errors="coerce")
            loads["Freshness"] = np.where(loads["Status"].eq("Failed"), "Failed",
                                  np.where(lag.isna(), "Snapshot", np.where((t - lag).dt.days <= 2, "Fresh", "Behind")))
            loads = loads.sort_values(["Status", "Source"], key=lambda s: s.map({"Failed": 0, "Empty": 1, "OK": 2}) if s.name == "Status" else s)
            table(loads[["Source", "Status", "Freshness", "Rows", "Latest data", "Query seconds", "Served from", "Error"]],
                  {"Rows": st.column_config.NumberColumn(format="%d"), "Query seconds": st.column_config.NumberColumn(format="%.2f")}, height=420)
    with b:
        with card("Account & pricing", "Detected automatically; used whenever spend is shown in money"):
            account_card(Filters())
            checks = account_profile().get("checks") or []
            if checks:
                with st.expander("Where this comes from"):
                    table(pd.DataFrame(checks, columns=["Source", "Readable", "Note"]),
                          {"Readable": st.column_config.CheckboxColumn()})
                    st.caption("Exact rates need ORGANIZATION_USAGE. In an ORGADMIN-enabled or organization account, "
                               "grant the app owner's role the database roles SNOWFLAKE.ORGANIZATION_BILLING_VIEWER "
                               "(rates, billed usage, balance, contract) and SNOWFLAKE.ORGANIZATION_ACCOUNTS_VIEWER (edition). "
                               "Without them the app infers the edition and uses its list price.")
        with card("Known limits"):
            md(st, 
                "- ACCOUNT_USAGE lags 45 minutes to 3 hours, so today is always partial and excluded from run-rates.\n"
                "- Credits are metered before the daily cloud-services rebate. Billed credits can be up to 10% of compute lower.\n"
                "- Per-user spend is query-attributed compute; idle warehouse time is not assigned to anyone.\n"
                "- Savings figures are estimates from the last 30 days. Validate them before reporting.\n"
                "- AI spend comes from the AI view layer (ai_spend_views.sql). AI / Cortex → Views & setup lists every view, "
                "whether it is deployed, and its definition.")


# -----------------------------------------------------------------------------
# Accuracy: reconcile with Snowflake's billing, and test every number's source
# -----------------------------------------------------------------------------
# Two independent questions, answered with Snowflake's own billing tables:
#   1. Does the dashboard's total match what Snowflake bills?  (reconcile)
#      credits used -> cloud-services rebate -> credits billed -> x price -> + storage, transfer
#      = ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY, line by line, with what is left unexplained.
#   2. Can each source be trusted?  (trust_checks)
#      two meters agree, no missing days, no double-counted rows, nothing negative or in the future,
#      warehouses add up to warehouse metering, the price is a real contract price, days are UTC.
RECON_TOLERANCE = 0.005   # 0.5%: below this a difference is rounding and metering latency
CHECK_TOLERANCE = 0.01    # 1% for cross-view checks (they are built at different grains)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _currency_by_type(start, end, role, source):
    """Snowflake's charges for this account by usage type, in the contract currency. None if unreadable."""
    if source == "demo":
        cat = demo_catalog(today_utc().isoformat())
        b = cat["VW_BILLED_VS_USED"]
        d = pd.to_datetime(b["USAGE_DATE"])
        b = b[(d >= pd.Timestamp(start)) & (d <= pd.Timestamp(end))]
        days = (end - start).days + 1
        rate = 2.61
        comp, cs = float(b["COMPUTE_CREDITS"].sum()), float(b["CLOUD_SERVICES_CREDITS"].sum())
        adj = float(b["CLOUD_SERVICES_ADJUSTMENT"].sum())
        rows = [("compute", "compute", "USD", comp, comp * rate),
                ("cloud services", "compute", "USD", cs, cs * rate),
                ("adjustment for included cloud services", "compute", "USD", adj, adj * rate),
                ("storage", "storage", "USD", 3.16 * days / 30.4, 3.16 * 23.0 * days / 30.4),
                ("data transfer", "data_transfer", "USD", 0.064 * days / 30, 0.064 * 90.0 * days / 30)]
        return pd.DataFrame(rows, columns=["USAGE_TYPE", "RATING_TYPE", "CURRENCY", "USAGE", "AMOUNT"])
    try:
        return _sql(
            "SELECT USAGE_TYPE, RATING_TYPE, CURRENCY, SUM(USAGE) AS USAGE, SUM(USAGE_IN_CURRENCY) AS AMOUNT "
            "FROM SNOWFLAKE.ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY "
            f"WHERE ACCOUNT_LOCATOR = CURRENT_ACCOUNT() AND USAGE_DATE BETWEEN '{start:%Y-%m-%d}' AND '{end:%Y-%m-%d}' "
            "GROUP BY 1, 2, 3")
    except Exception:
        return None


def currency_by_type(start, end):
    try:
        return _currency_by_type(start, end, session_context()[1], backend())
    except Exception:
        return None


@st.cache_data(ttl=3600, show_spinner=False)
def _session_timezone(role, source):
    if source == "demo":
        return "UTC"
    try:
        df = _sql("SHOW PARAMETERS LIKE 'TIMEZONE' IN SESSION")
        return str(df["VALUE"].iloc[0])
    except Exception:
        return None


def reconcile(f, start, end):
    """The waterfall from Snowflake's credits to Snowflake's bill, and the dashboard's place in it."""
    shown = load("VW_COST_BY_SERVICE", start, end)                      # what the pages show now
    metered = load("VW_COST_BY_SERVICE", start, end, basis="Metered")    # hourly meter, before rebate
    bill = load("VW_BILLED_VS_USED", start, end)                         # Snowflake's daily billing table
    r = {"start": start, "end": end, "basis": f.basis, "rate": f.rate, "rate_from": f.rate_from,
         "shown": num(shown, "TOTAL_CREDITS"), "metered": num(metered, "TOTAL_CREDITS"),
         "used": num(bill, "CREDITS_USED"), "rebate": num(bill, "CLOUD_SERVICES_ADJUSTMENT"),
         "billed": num(bill, "CREDITS_BILLED"), "has_bill": not bill.empty, "currency": None, "lines": None}
    cur = currency_by_type(start, end)
    if cur is not None and not cur.empty:
        cur = cur.assign(USAGE=pd.to_numeric(cur["USAGE"], errors="coerce").fillna(0),
                         AMOUNT=pd.to_numeric(cur["AMOUNT"], errors="coerce").fillna(0))
        r["currency"] = txt(cur["CURRENCY"].dropna().iloc[0], f.currency) if cur["CURRENCY"].notna().any() else f.currency
        comp = cur[cur["RATING_TYPE"].astype(str).str.lower().eq("compute")]
        r["sf_compute_amount"] = float(comp["AMOUNT"].sum())
        r["sf_compute_credits"] = float(comp["USAGE"].sum())
        r["sf_total"] = float(cur["AMOUNT"].sum())
        r["lines"] = (cur.groupby(cur["USAGE_TYPE"].astype(str).str.lower(), as_index=False)[["USAGE", "AMOUNT"]].sum()
                      .sort_values("AMOUNT", ascending=False))
        r["sf_other"] = r["sf_total"] - r["sf_compute_amount"]
    # per day, for finding where a gap sits
    days = pd.DataFrame({"USAGE_DATE": pd.date_range(start, end, freq="D")})
    def per_day(df, col, name):
        if df.empty or col not in df.columns:
            return pd.DataFrame({"USAGE_DATE": [], name: []})
        return df.assign(USAGE_DATE=pd.to_datetime(df["USAGE_DATE"])).groupby("USAGE_DATE", as_index=False)[col].sum().rename(columns={col: name})
    daily = days
    for df, col, name in ((shown, "TOTAL_CREDITS", "Shown"), (metered, "TOTAL_CREDITS", "Metered"),
                          (bill, "CREDITS_USED", "Used"), (bill, "CREDITS_BILLED", "Billed")):
        daily = daily.merge(per_day(df, col, name), on="USAGE_DATE", how="left")
    r["daily"] = daily
    return r


def _pct(a, b):
    return abs(a - b) / abs(b) if b else (0.0 if not a else 1.0)


def trust_checks(f, start, end, r=None):
    """Every check returns (check, status, result, why it matters). Status: Pass / Warn / Fail / Skipped."""
    r = r or reconcile(f, start, end)
    out = []
    # 1. Two independent meters agree on credits used
    if r["has_bill"] and r["metered"]:
        d = _pct(r["metered"], r["used"])
        out.append(("Hourly and daily meters agree", "Pass" if d <= RECON_TOLERANCE else "Warn" if d <= CHECK_TOLERANCE else "Fail",
                    f"{r['metered']:,.2f} vs {r['used']:,.2f} credits ({d * 100:.2f}% apart)",
                    "METERING_HISTORY (hourly) and METERING_DAILY_HISTORY (billing) are separate Snowflake tables. "
                    "If they disagree, days are being cut in a non-UTC time zone or a view filters rows."))
    else:
        out.append(("Hourly and daily meters agree", "Skipped", "VW_BILLED_VS_USED not readable", "Needs the billed-vs-used view."))
    # 2. What the pages show is the billed figure (or clearly labelled metered)
    if r["has_bill"]:
        target = r["billed"] if f.basis == "Billed" else r["used"]
        d = _pct(r["shown"], target)
        out.append((f"Pages show {f.basis.lower()} credits", "Pass" if d <= RECON_TOLERANCE else "Fail",
                    f"{r['shown']:,.2f} shown vs {target:,.2f} {f.basis.lower()} ({d * 100:.2f}% apart)",
                    "Headline spend must equal Snowflake's billing table for the same UTC days."))
    # 3. Money matches Snowflake's own charge for compute
    if r.get("sf_compute_amount") is not None and r["sf_compute_amount"]:
        ours = r["billed"] * f.rate
        d = _pct(ours, r["sf_compute_amount"])
        out.append(("Money matches Snowflake's charge", "Pass" if d <= CHECK_TOLERANCE else "Warn" if d <= .03 else "Fail",
                    f"{f.sym}{ours:,.2f} vs {f.sym}{r['sf_compute_amount']:,.2f} for compute ({d * 100:.2f}% apart)",
                    "Billed credits × the price per credit, against USAGE_IN_CURRENCY_DAILY. "
                    "Services priced differently per credit show up here."))
    else:
        out.append(("Money matches Snowflake's charge", "Skipped", "ORGANIZATION_USAGE not readable",
                    "Grant SNOWFLAKE.ORGANIZATION_BILLING_VIEWER to check money against the bill."))
    # 4. Price per credit is a real contract price
    real = f.rate_from in ("contract rate sheet", "billed usage", "trial, on-demand price")
    out.append(("Price per credit is your real price", "Pass" if real else "Warn",
                f"{f.sym}{f.rate:,.2f} · {f.rate_from}",
                "A list price can differ from your contract by 10–40%. It is the most common reason money totals differ."))
    # 5. No missing days
    shown_days = load("VW_COST_BY_SERVICE", start, end)
    if not shown_days.empty:
        have = set(pd.to_datetime(shown_days["USAGE_DATE"]).dt.normalize())
        expect = set(pd.date_range(start, min(end, today_utc() - timedelta(days=1)), freq="D"))
        missing = sorted(expect - have)
        out.append(("No missing days", "Pass" if not missing else "Fail",
                    "Every day present" if not missing else f"{len(missing)} missing, e.g. {missing[0]:%d %b}",
                    "A missing day silently lowers every total and average."))
        # 6. No double-counted rows
        dup = int(shown_days.duplicated(["USAGE_DATE", "SERVICE_TYPE"]).sum()) if "SERVICE_TYPE" in shown_days else 0
        out.append(("No double-counted rows", "Pass" if dup == 0 else "Fail",
                    "One row per service per day" if dup == 0 else f"{dup} duplicate service-days",
                    "A join that fans out counts the same credits twice."))
        # 7. Nothing negative or in the future
        neg = int((pd.to_numeric(shown_days["TOTAL_CREDITS"], errors="coerce") < -0.01).sum())
        fut = int((pd.to_datetime(shown_days["USAGE_DATE"]) > pd.Timestamp(today_utc())).sum())
        out.append(("No negative or future values", "Pass" if neg == 0 and fut == 0 else "Fail",
                    "None found" if neg == 0 and fut == 0 else f"{neg} negative, {fut} future",
                    "Negative credits only exist as the rebate; future dates mean a time-zone shift."))
    # 8. Warehouses add up to warehouse metering
    wh = load("VW_WAREHOUSE_DAILY", start, end)
    met = load("VW_COST_BY_SERVICE", start, end, basis="Metered")
    if not wh.empty and not met.empty:
        a = num(wh, "CREDITS_USED")
        b = float(pd.to_numeric(met.loc[met["SERVICE_TYPE"].astype(str).str.upper().eq("WAREHOUSE_METERING"), "TOTAL_CREDITS"],
                                errors="coerce").sum())
        if b:
            d = _pct(a, b)
            out.append(("Warehouses add up", "Pass" if d <= CHECK_TOLERANCE else "Warn" if d <= .03 else "Fail",
                        f"{a:,.2f} across warehouses vs {b:,.2f} warehouse metering ({d * 100:.2f}% apart)",
                        "The Warehouses page and the Overview must tell the same story."))
    # 9. Freshness
    if r["has_bill"]:
        last = pd.to_datetime(r["daily"].dropna(subset=["Used"])["USAGE_DATE"]).max() if r["daily"]["Used"].notna().any() else None
        lag = (pd.Timestamp(today_utc()) - last).days if last is not None and pd.notna(last) else None
        out.append(("Data is current", "Pass" if lag is not None and lag <= 1 else "Warn",
                    f"Billing data through {last:%d %b} ({lag} day{'s' if lag != 1 else ''} ago)" if lag is not None else "No billing rows",
                    "ACCOUNT_USAGE lags 45 minutes to 3 hours; more than a day behind means a stuck view or task."))
    # 10. Days are cut in UTC
    tz = _session_timezone(session_context()[1], backend())
    out.append(("Days are cut in UTC", "Pass" if tz and tz.upper() in ("UTC", "ETC/UTC", "GMT") else "Warn" if tz else "Skipped",
                f"Session time zone {tz}" if tz else "Could not read the session time zone",
                "Snowflake bills by UTC day. Any other zone moves credits across day and period edges."))
    return out


def trust_summary(f, start, end):
    """(passed, total, worst status) for a compact badge. Cheap: every read is already cached."""
    try:
        res = [c for c in trust_checks(f, start, end) if c[1] != "Skipped"]
    except Exception:
        return None
    if not res:
        return None
    worst = "Fail" if any(c[1] == "Fail" for c in res) else "Warn" if any(c[1] == "Warn" for c in res) else "Pass"
    return sum(c[1] == "Pass" for c in res), len(res), worst


def trust_chip(f, start, end):
    s = trust_summary(f, start, end)
    if not s:
        return ""
    passed, total, worst = s
    color = {"Pass": STATUS["good"], "Warn": STATUS["warning"], "Fail": STATUS["critical"]}[worst]
    label = {"Pass": "Matches Snowflake billing", "Warn": "Check accuracy notes", "Fail": "Accuracy check failed"}[worst]
    return (f"<span class='ci-chip' title='Data health → Accuracy'><span class='ci-dot' style='background:{color};margin-right:0'></span>"
            f"<b>{label}</b> · {passed}/{total} checks</span>")


STATUS_ICON = {"Pass": "✅", "Warn": "⚠️", "Fail": "❌", "Skipped": "➖"}


def accuracy_section(f):
    """Data health: reconcile any date range with Snowflake's bill, then the trust checks."""
    t = today_utc()
    default = (max(f.start, t - timedelta(days=399)), min(f.end, t - timedelta(days=1)))
    with card("Reconcile with Snowflake billing",
              "Pick the same UTC dates you see in Snowsight (Admin → Cost management). Every step is a Snowflake table."):
        a, b = st.columns([1.3, 2], vertical_alignment="bottom")
        rng = a.date_input("Dates (UTC, inclusive)", value=default, max_value=t, key="recon_range")
        if not isinstance(rng, (tuple, list)) or len(rng) != 2:
            st.caption("Pick a start and an end date.")
            return
        s, e = rng
        b.caption("Snowsight ranges usually end yesterday and can cover the whole organization; this is this account only.")
        r = reconcile(f, s, e)
        if not r["has_bill"]:
            st.warning("VW_BILLED_VS_USED returned nothing, so there is no billing table to reconcile against.")
            return
        sym = f.sym
        rows = [("Credits used (Snowflake daily billing table)", f"{r['used']:,.2f} cr", "", "METERING_DAILY_HISTORY.CREDITS_USED"),
                ("Cloud-services rebate", f"{r['rebate']:,.2f} cr", "", "Cloud services up to 10% of daily compute are free"),
                ("Credits billed", f"{r['billed']:,.2f} cr", "", "What the invoice charges for"),
                (f"× price per credit ({r['rate_from']})", f"{sym}{r['rate']:,.2f}", "", ""),
                ("= Compute in money, as the dashboard shows it", f"{sym}{r['billed'] * r['rate']:,.2f}", "", "")]
        if r.get("lines") is not None:
            diff = r["sf_compute_amount"] - r["billed"] * r["rate"]
            rows += [("Snowflake's charge for compute", f"{sym}{r['sf_compute_amount']:,.2f}",
                      f"{'+' if diff >= 0 else '−'}{sym}{abs(diff):,.2f}", "USAGE_IN_CURRENCY_DAILY, compute lines"),
                     ("+ storage, data transfer and other", f"{sym}{r['sf_other']:,.2f}", "", "Not credits, so never in credit totals"),
                     ("= Snowflake's total for these dates", f"{sym}{r['sf_total']:,.2f}", "", "Should match Snowsight's cost page")]
        else:
            rows += [("Snowflake's own money figures", "Not readable", "",
                      "Grant SNOWFLAKE.ORGANIZATION_BILLING_VIEWER to compare money line by line")]
        table(pd.DataFrame(rows, columns=["Step", "Amount", "Gap", "Source"]), height=420)
        gap = r["shown"] - (r["billed"] if f.basis == "Billed" else r["used"])
        ok = _pct(r["shown"], r["billed"] if f.basis == "Billed" else r["used"]) <= RECON_TOLERANCE
        md(st, f"<div class='ci-note' style='margin-top:6px'><span class='ci-dot' style='background:"
               f"{STATUS['good'] if ok else STATUS['critical']}'></span>The pages show <b>{r['shown']:,.2f} cr</b> "
               f"({f.basis.lower()} basis) for these dates: "
               f"{'equal to Snowflake’s ' + ('billed' if f.basis == 'Billed' else 'used') + ' credits' if ok else f'{gap:+,.2f} cr away from Snowflake’s figure'}. "
               f"Before the rebate (the old basis) it would read {r['metered']:,.2f} cr.</div>", unsafe_allow_html=True)
        with st.expander("Day by day"):
            d = r["daily"].copy()
            d["Gap"] = d["Shown"] - (d["Billed"] if f.basis == "Billed" else d["Used"])
            table(d.sort_values("USAGE_DATE", ascending=False),
                  {"USAGE_DATE": st.column_config.DateColumn("Day (UTC)", format="DD MMM YYYY"),
                   **{c: st.column_config.NumberColumn(c, format="%.2f") for c in ("Shown", "Metered", "Used", "Billed", "Gap")}},
                  height=380)
            st.caption("Shown = what the pages use. Metered = hourly meter before the rebate. "
                       "Used / Billed = Snowflake's daily billing table. The newest day can differ until metering closes.")
    with card("Trust checks", "Run on every load against Snowflake's own tables, for the dates above"):
        checks = trust_checks(f, s, e, r)
        df = pd.DataFrame(checks, columns=["Check", "Status", "Result", "Why it matters"])
        df.insert(0, " ", df["Status"].map(STATUS_ICON))
        table(df, height=460)
        bad = [c for c in checks if c[1] in ("Fail", "Warn")]
        if bad:
            st.caption("Fix what is flagged, then press Clear cache and reload. "
                       "reconcile_with_snowsight.sql runs the same comparison in a worksheet.")


# -----------------------------------------------------------------------------
# My account: exactly what Snowflake reports for this account, read live
# -----------------------------------------------------------------------------
ACCOUNT_SQL = {
    "identity": "SELECT CURRENT_ACCOUNT_NAME() AS ACCOUNT_NAME, CURRENT_ACCOUNT() AS ACCOUNT_LOCATOR, "
                "CURRENT_ORGANIZATION_NAME() AS ORGANIZATION, CURRENT_REGION() AS REGION, CURRENT_VERSION() AS VERSION, "
                "CURRENT_USER() AS APP_USER, CURRENT_ROLE() AS APP_ROLE, CURRENT_WAREHOUSE() AS APP_WAREHOUSE",
    "metering": "SELECT USAGE_DATE, SERVICE_TYPE, SUM(CREDITS_USED_COMPUTE) AS COMPUTE, "
                "SUM(CREDITS_USED_CLOUD_SERVICES) AS CLOUD_SERVICES, SUM(CREDITS_USED) AS USED, "
                "SUM(CREDITS_ADJUSTMENT_CLOUD_SERVICES) AS ADJUSTMENT, SUM(CREDITS_BILLED) AS BILLED "
                "FROM SNOWFLAKE.ACCOUNT_USAGE.METERING_DAILY_HISTORY "
                "WHERE USAGE_DATE BETWEEN '{start}'::DATE AND '{end}'::DATE GROUP BY 1, 2",
    "currency": "SELECT USAGE_DATE, SERVICE_TYPE, RATING_TYPE, BALANCE_SOURCE, CURRENCY, SUM(USAGE) AS USAGE, "
                "SUM(USAGE_IN_CURRENCY) AS AMOUNT FROM SNOWFLAKE.ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY "
                "WHERE ACCOUNT_LOCATOR = CURRENT_ACCOUNT() AND USAGE_DATE BETWEEN '{start}'::DATE AND '{end}'::DATE "
                "GROUP BY 1, 2, 3, 4, 5",
    "balance": "SELECT DATE, CURRENCY, FREE_USAGE_BALANCE, CAPACITY_BALANCE, ROLLOVER_BALANCE, "
               "ON_DEMAND_CONSUMPTION_BALANCE FROM SNOWFLAKE.ORGANIZATION_USAGE.REMAINING_BALANCE_DAILY "
               "WHERE DATE >= DATEADD(day, -90, CURRENT_DATE()) ORDER BY DATE",
    "storage": "SELECT * FROM SNOWFLAKE.ACCOUNT_USAGE.STORAGE_USAGE "
               "WHERE USAGE_DATE >= DATEADD(day, -35, CURRENT_DATE()) ORDER BY USAGE_DATE",
    "objects": "SELECT (SELECT COUNT(*) FROM SNOWFLAKE.ACCOUNT_USAGE.DATABASES WHERE DELETED IS NULL) AS DATABASES, "
               "(SELECT COUNT(*) FROM SNOWFLAKE.ACCOUNT_USAGE.USERS WHERE DELETED_ON IS NULL AND NOT COALESCE(TRY_TO_BOOLEAN(TO_VARCHAR(DISABLED)), FALSE)) AS ACTIVE_USERS, "
               "(SELECT COUNT(DISTINCT WAREHOUSE_NAME) FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY "
               "  WHERE START_TIME >= DATEADD(day, -30, CURRENT_TIMESTAMP())) AS ACTIVE_WAREHOUSES",
    "warehouses": "SHOW WAREHOUSES",
}
ACCOUNT_GRANTS = {
    "metering": "GRANT IMPORTED PRIVILEGES ON DATABASE SNOWFLAKE TO ROLE <app_owner_role>;",
    "storage": "GRANT IMPORTED PRIVILEGES ON DATABASE SNOWFLAKE TO ROLE <app_owner_role>;",
    "objects": "GRANT IMPORTED PRIVILEGES ON DATABASE SNOWFLAKE TO ROLE <app_owner_role>;",
    "currency": "GRANT DATABASE ROLE SNOWFLAKE.ORGANIZATION_BILLING_VIEWER TO ROLE <app_owner_role>;",
    "balance": "GRANT DATABASE ROLE SNOWFLAKE.ORGANIZATION_BILLING_VIEWER TO ROLE <app_owner_role>;",
    "warehouses": "GRANT MONITOR ON WAREHOUSE <name> TO ROLE <app_owner_role>;  -- per warehouse",
}
ACCOUNT_SOURCE_NAMES = {
    "identity": "Session context functions", "metering": "ACCOUNT_USAGE.METERING_DAILY_HISTORY",
    "currency": "ORGANIZATION_USAGE.USAGE_IN_CURRENCY_DAILY", "balance": "ORGANIZATION_USAGE.REMAINING_BALANCE_DAILY",
    "storage": "ACCOUNT_USAGE.STORAGE_USAGE", "objects": "ACCOUNT_USAGE.DATABASES / USERS / WAREHOUSE_METERING_HISTORY",
    "warehouses": "SHOW WAREHOUSES",
}


def _demo_account(name, start, end):
    """Sample frames with the same columns as the live queries."""
    rng = np.random.default_rng(7)
    p = account_profile()
    if name == "identity":
        return pd.DataFrame([{"ACCOUNT_NAME": p.get("account"), "ACCOUNT_LOCATOR": p.get("locator"),
                              "ORGANIZATION": p.get("org"), "REGION": p.get("region"), "VERSION": "9.40.1",
                              "APP_USER": "PREVIEW.USER", "APP_ROLE": "FINOPS_VIEWER", "APP_WAREHOUSE": "FINOPS_WH"}])
    if name in ("metering", "currency"):
        days = pd.date_range(start, end, freq="D")
        svc = {"WAREHOUSE_METERING": 38.0, "AI_SERVICES": 6.5, "SERVERLESS_TASK": 2.2, "AUTO_CLUSTERING": 1.1,
               "PIPE": 0.8, "SNOWPARK_CONTAINER_SERVICES": 1.6}
        rows = []
        for d in days:
            for k, base in svc.items():
                used = max(0.0, base * rng.uniform(0.6, 1.3) * (0.55 if d.weekday() >= 5 else 1))
                cs = used * 0.06 if k == "WAREHOUSE_METERING" else 0.0
                adj = -min(cs, used * 0.1)
                rows.append({"USAGE_DATE": d, "SERVICE_TYPE": k, "COMPUTE": used, "CLOUD_SERVICES": cs,
                             "USED": used + cs, "ADJUSTMENT": adj, "BILLED": used + cs + adj})
        m = pd.DataFrame(rows)
        if name == "metering":
            return m
        trial = p.get("contract") in ("Trial", "Extended trial")
        return m.assign(RATING_TYPE="compute", BALANCE_SOURCE="free usage" if trial else "capacity",
                        CURRENCY="USD", USAGE=m["BILLED"], AMOUNT=m["BILLED"] * float(p.get("rate") or 3.0)
                        )[["USAGE_DATE", "SERVICE_TYPE", "RATING_TYPE", "BALANCE_SOURCE", "CURRENCY", "USAGE", "AMOUNT"]]
    if name == "balance":
        d90 = pd.date_range(today_utc() - timedelta(days=89), today_utc() - timedelta(days=1), freq="D")
        trial = p.get("contract") in ("Trial", "Extended trial")
        n = np.arange(len(d90))
        out = pd.DataFrame({"DATE": d90, "CURRENCY": "USD", "FREE_USAGE_BALANCE": 0.0,
                            "CAPACITY_BALANCE": 0.0 if trial else 250_000 - n * 742.0,
                            "ROLLOVER_BALANCE": 0.0, "ON_DEMAND_CONSUMPTION_BALANCE": 0.0})
        if trial:  # the free balance starts at $400 on the day the account was created
            age = int(p.get("account_age_days") or 30)
            out = out.tail(age).reset_index(drop=True)
            left = numv(p.get("free_left"), 0.0)
            out["FREE_USAGE_BALANCE"] = np.linspace(400.0, left, len(out))
        return out
    if name == "storage":
        d35 = pd.date_range(today_utc() - timedelta(days=34), today_utc() - timedelta(days=1), freq="D")
        g = np.linspace(41, 44, len(d35)) * (1e9 if p.get("contract") in ("Trial", "Extended trial") else 1e12)
        return pd.DataFrame({"USAGE_DATE": d35, "STORAGE_BYTES": g, "STAGE_BYTES": g * 0.04,
                             "FAILSAFE_BYTES": g * 0.11, "HYBRID_TABLE_STORAGE_BYTES": 0.0})
    if name == "objects":
        return pd.DataFrame([{"DATABASES": 14, "ACTIVE_USERS": 63, "ACTIVE_WAREHOUSES": 7}])
    if name == "warehouses":
        return pd.DataFrame([
            ("ANALYTICS_WH", "STARTED", "STANDARD", "Large", 1, 3, 600, "true", "ECONOMY"),
            ("ETL_WH", "SUSPENDED", "STANDARD", "Medium", 1, 1, 60, "true", "STANDARD"),
            ("DEV_WH", "STARTED", "STANDARD", "Small", 1, 1, 3600, "true", "STANDARD"),
            ("BI_WH", "SUSPENDED", "STANDARD", "Small", 1, 2, 300, "true", "STANDARD"),
            ("FINOPS_WH", "SUSPENDED", "STANDARD", "X-Small", 1, 1, 60, "true", "STANDARD"),
        ], columns=["NAME", "STATE", "TYPE", "SIZE", "MIN_CLUSTER_COUNT", "MAX_CLUSTER_COUNT", "AUTO_SUSPEND",
                    "AUTO_RESUME", "SCALING_POLICY"])
    return pd.DataFrame()


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _account_read(name, start, end, role, source):
    """(DataFrame or None, error or None) for one account source. Never raises."""
    if source == "demo":
        return _demo_account(name, start, end), None
    try:
        df = _sql(ACCOUNT_SQL[name].format(start=f"{start:%Y-%m-%d}", end=f"{end:%Y-%m-%d}"))
        df.columns = [str(c).strip('"').upper() for c in df.columns]
        # Snowflake NUMBER arrives as decimal.Decimal; _normalize turns it into float and dates into datetimes
        return _normalize(df), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"


def account_read(name, f):
    df, err = _account_read(name, f.start, f.end, session_context()[1], backend())
    st.session_state.setdefault("_account_reads", {})[name] = err
    return df, err


def _no_access(name, err):
    st.caption(f"Not readable by the app's role: {err}")
    st.code(ACCOUNT_GRANTS.get(name, ""), language="sql")


def _tb(v):
    return numv(v) / 1e12


def page_account():
    f = Filters()
    p = account_profile()
    if is_demo():
        reason = connection_error()
        st.warning("**This page is showing sample data, not your account.** The app could not connect to Snowflake"
                   + (f": `{reason}`" if reason else ".")
                   + " Run it as a Streamlit app inside Snowflake, or add a `[connections.snowflake]` entry to "
                     "`.streamlit/secrets.toml` when running locally. The app retries the connection every minute.",
                   icon=":material/warning:")

    ident, ierr = account_read("identity", f)
    objs, _ = account_read("objects", f)
    r = ident.iloc[0] if ident is not None and not ident.empty else {}
    o = objs.iloc[0] if objs is not None and not objs.empty else {}
    left, right = st.columns([1.15, 1], gap="medium")
    with left, card("This account", "Read live from Snowflake"):
        region = txt(r.get("REGION") if hasattr(r, "get") else None) or p.get("region") or ""
        rows = [("Account", txt(r.get("ACCOUNT_NAME")) if len(r) else p.get("account") or "—"),
                ("Account locator", txt(r.get("ACCOUNT_LOCATOR")) if len(r) else "—"),
                ("Organization", txt(r.get("ORGANIZATION")) if len(r) else p.get("org") or "—"),
                ("Region", str(region).split(".")[-1] or "—"),
                ("Cloud", _cloud_of(region)[0] or "—"),
                ("Snowflake version", txt(r.get("VERSION")) if len(r) else "—"),
                ("Edition", (p.get("edition") or "Unknown") + (f" ({p['edition_from']})" if p.get("edition_from") else "")),
                ("Account type", (p.get("contract") or "Unknown") + (f" · {p['contract_note']}" if p.get("contract_note") else ""))]
        if p.get("trial_days_left") is not None:
            rows.append(("Trial days left", str(p["trial_days_left"])))
        if p.get("account_age_days") is not None:
            rows.append(("Account age", f"{p['account_age_days']} days"))
        rows.append(("Price per credit", f"{f.sym}{f.rate:,.2f} ({f.rate_from})"))
        if len(r):
            rows.append(("App runs as", f"{txt(r.get('APP_ROLE'))} on {txt(r.get('APP_WAREHOUSE')) or 'no warehouse'}"))
        md(st, "<div class='ci-kv'>" + "".join(f"<span>{html.escape(k)}</span><b>{html.escape(str(v))}</b>" for k, v in rows)
           + "</div>", unsafe_allow_html=True)
        if p.get("rate_note"):
            st.caption(p["rate_note"])
        if ierr:
            st.caption(f"Session context unavailable: {ierr}")
    with right, card("What is in it", "Live counts"):
        a, b, c = st.columns(3)
        with a:
            kpi("Databases", f"{int(numv(o.get('DATABASES'))):,}" if len(o) else "—")
        with b:
            kpi("Active users", f"{int(numv(o.get('ACTIVE_USERS'))):,}" if len(o) else "—", help="Not disabled, not dropped.")
        with c:
            kpi("Warehouses used", f"{int(numv(o.get('ACTIVE_WAREHOUSES'))):,}" if len(o) else "—", help="Ran at least once in the last 30 days.")
        bal, berr = account_read("balance", f)
        if bal is not None and not bal.empty:
            last = bal.iloc[-1]
            parts = [("Free usage", "FREE_USAGE_BALANCE"), ("Capacity", "CAPACITY_BALANCE"),
                     ("Rollover", "ROLLOVER_BALANCE"), ("On-demand owed", "ON_DEMAND_CONSUMPTION_BALANCE")]
            cur = txt(last.get("CURRENCY"), "USD")
            sym = CURRENCY_SYMBOLS.get(cur, cur + " ")
            vals = [(k, abs(numv(last.get(c)))) for k, c in parts if c in bal.columns and abs(numv(last.get(c))) > 0]
            st.markdown(f"**Remaining balance** · {pd.to_datetime(last['DATE']):%d %b %Y}")
            md(st, "<div class='ci-kv'>" + "".join(f"<span>{k}</span><b>{sym}{v:,.2f}</b>" for k, v in vals)
               + "</div>" if vals else "<span class='ci-note'>No balance left on any bucket.</span>", unsafe_allow_html=True)
            long = bal.melt("DATE", [c for _, c in parts if c in bal.columns], var_name="BUCKET_NAME", value_name="V")
            long = long[long["V"].abs() > 0]
            if not long.empty:
                long["BUCKET_NAME"] = long["BUCKET_NAME"].map(dict((c, k) for k, c in parts))
                long["V"] = long["V"].abs()
                show(chart_lines(long, "DATE", "V", "BUCKET_NAME", "Day", height=170, y_title=cur))
        elif berr:
            st.markdown("**Remaining balance**")
            _no_access("balance", berr)

    # Credits, exactly as metered and billed
    met, merr = account_read("metering", f)
    with card("Credits used and billed", f"METERING_DAILY_HISTORY · {f.range_text} · data lags up to 3 hours"):
        if met is None:
            _no_access("metering", merr)
        elif met.empty:
            empty("No metered usage in this period")
        else:
            used, comp, cs = num(met, "USED"), num(met, "COMPUTE"), num(met, "CLOUD_SERVICES")
            adj, billed = num(met, "ADJUSTMENT"), num(met, "BILLED")
            k1, k2, k3, k4 = st.columns(4)
            with k1:
                kpi("Credits used", f"{used:,.2f}", help="Compute plus cloud services, before the daily adjustment.")
            with k2:
                kpi("Cloud services", f"{cs:,.2f}", help="Cloud services credits. Only the part above 10% of daily compute is billed.")
            with k3:
                kpi("Cloud services adjustment", f"{adj:,.2f}", help="Credits Snowflake did not bill (the daily 10% allowance).")
            with k4:
                kpi("Credits billed", f"{billed:,.2f}", alt=f"≈ {f.sym}{billed * f.rate:,.2f}",
                    help=f"Credits billed × {f.sym}{f.rate:,.2f} per credit ({f.rate_from}). "
                         + (p.get("billed_note") or ""))
            grain = grain_for(f.days)
            d = met.assign(BUCKET=bucket(met["USAGE_DATE"], grain), SERVICE=met["SERVICE_TYPE"].map(service_label))
            g = d.groupby(["BUCKET", "SERVICE"], as_index=False)["BILLED"].sum()
            g["VALUE"] = scale(g["BILLED"], f)
            show(chart_stacked(g, "BUCKET", "VALUE", "SERVICE", grain, entity_colors(g["SERVICE"].unique()),
                               height=260, y_title=unit_title(f)))
            by = (met.groupby("SERVICE_TYPE", as_index=False)[["COMPUTE", "CLOUD_SERVICES", "ADJUSTMENT", "BILLED"]].sum()
                  .sort_values("BILLED", ascending=False))
            by.insert(1, "Service", by["SERVICE_TYPE"].map(service_label))
            by["Share"] = by["BILLED"] / max(billed, 1e-9)
            by[f"Billed ({f.currency})"] = by["BILLED"] * f.rate
            table(by.drop(columns="SERVICE_TYPE").rename(columns={
                "COMPUTE": "Compute credits", "CLOUD_SERVICES": "Cloud services credits",
                "ADJUSTMENT": "Adjustment", "BILLED": "Credits billed"}),
                {"Compute credits": st.column_config.NumberColumn(format="%.2f"),
                 "Cloud services credits": st.column_config.NumberColumn(format="%.2f"),
                 "Adjustment": st.column_config.NumberColumn(format="%.2f"),
                 "Credits billed": st.column_config.NumberColumn(format="%.2f"),
                 "Share": st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1),
                 f"Billed ({f.currency})": st.column_config.NumberColumn(format=f"{f.sym}%.2f")})

    # Money, exactly as Snowflake rated it
    cur_df, cerr = account_read("currency", f)
    with card("Spend in money, as Snowflake rated it", f"USAGE_IN_CURRENCY_DAILY · {f.range_text}"):
        if cur_df is None:
            st.caption("The exact amount in your currency needs organization billing access. Until then the figures "
                       f"above use {f.sym}{f.rate:,.2f} per credit ({f.rate_from}).")
            _no_access("currency", cerr)
        elif cur_df.empty:
            empty("No rated usage in this period", "Organization usage lags up to 72 hours.")
        else:
            ccy = txt(cur_df["CURRENCY"].dropna().iloc[0], "USD") if cur_df["CURRENCY"].notna().any() else "USD"
            sym = CURRENCY_SYMBOLS.get(ccy, ccy + " ")
            total = num(cur_df, "AMOUNT")
            src = cur_df.groupby(cur_df["BALANCE_SOURCE"].astype(str).str.lower())["AMOUNT"].sum()
            k1, k2, k3 = st.columns(3)
            with k1:
                kpi("Total rated", f"{sym}{total:,.2f}", help="Every rating type (compute, storage, data transfer...) for this account.")
            with k2:
                free = float(src.get("free usage", 0))
                kpi("From free usage", f"{sym}{free:,.2f}", help="Paid by the trial's free balance; not invoiced.")
            with k3:
                kpi("Invoiced or drawn from contract", f"{sym}{total - free:,.2f}", help="Capacity, rollover and overage.")
            by = (cur_df.groupby(["RATING_TYPE", "SERVICE_TYPE", "BALANCE_SOURCE"], as_index=False)[["USAGE", "AMOUNT"]].sum()
                  .sort_values("AMOUNT", ascending=False))
            by["Per unit"] = by["AMOUNT"] / by["USAGE"].where(by["USAGE"] != 0)
            table(by.rename(columns={"RATING_TYPE": "Rating type", "SERVICE_TYPE": "Service", "BALANCE_SOURCE": "Paid from",
                                     "USAGE": "Usage", "AMOUNT": f"Amount ({ccy})"}),
                  {"Usage": st.column_config.NumberColumn(format="%.3f"),
                   f"Amount ({ccy})": st.column_config.NumberColumn(format=f"{sym}%.2f"),
                   "Per unit": st.column_config.NumberColumn(format=f"{sym}%.3f")})

    a, b = st.columns([1, 1.25], gap="medium")
    with a, card("Storage now", "STORAGE_USAGE · latest day, average bytes"):
        stor, serr = account_read("storage", f)
        if stor is None:
            _no_access("storage", serr)
        elif stor.empty:
            empty("No storage history yet")
        else:
            last = stor.iloc[-1]
            parts = [("Tables", "STORAGE_BYTES"), ("Stages", "STAGE_BYTES"), ("Fail-safe", "FAILSAFE_BYTES"),
                     ("Hybrid tables", "HYBRID_TABLE_STORAGE_BYTES")]
            vals = [(k, _tb(last.get(c))) for k, c in parts if c in stor.columns]
            tot = sum(v for _, v in vals)
            price = storage_price_tb()
            kpi("Total storage", f"{tot:,.3f} TB", alt=f"≈ {f.sym}{tot * price:,.2f} per month",
                help=f"At {f.sym}{price:,.2f} per TB-month ({'contract rate' if p.get('storage_rate_tb') else 'on-demand list price'}).")
            md(st, "<div class='ci-kv'>" + "".join(f"<span>{k}</span><b>{v:,.3f} TB</b>" for k, v in vals)
               + "</div>", unsafe_allow_html=True)
    with b, card("Warehouses", "SHOW WAREHOUSES · current settings"):
        wh, werr = account_read("warehouses", f)
        if wh is None:
            _no_access("warehouses", werr)
        elif wh.empty:
            empty("No warehouses visible to the app's role")
        else:
            cols = [c for c in ["NAME", "STATE", "SIZE", "TYPE", "MIN_CLUSTER_COUNT", "MAX_CLUSTER_COUNT", "AUTO_SUSPEND",
                                "AUTO_RESUME", "SCALING_POLICY"] if c in wh.columns]
            w = wh[cols].copy()
            if "SIZE" in w.columns:
                w["Credits per hour"] = w["SIZE"].map(lambda s: WAREHOUSE_CREDITS_PER_HOUR.get(
                    str(s).upper().replace("-", "").replace("_", "").replace(" ", "")))
            table(w.rename(columns=lambda c: c.replace("_", " ").capitalize()),
                  {"Credits per hour": st.column_config.NumberColumn(format="%g", help="Standard warehouse, one cluster.")})

    with st.expander("Where every number on this page comes from"):
        reads = st.session_state.get("_account_reads", {})
        table(pd.DataFrame([{"Source": ACCOUNT_SOURCE_NAMES[k], "Readable": reads.get(k) is None,
                             "Error": reads.get(k) or "", "Grant if missing": ACCOUNT_GRANTS.get(k, "") if reads.get(k) else ""}
                            for k in ACCOUNT_SQL if k in reads]),
              {"Readable": st.column_config.CheckboxColumn()})
        st.caption("Streamlit in Snowflake runs every query with the app owner's role. Grants go to that role.")


WAREHOUSE_CREDITS_PER_HOUR = {"XSMALL": 1, "SMALL": 2, "MEDIUM": 4, "LARGE": 8, "XLARGE": 16, "XXLARGE": 32,
                              "2XLARGE": 32, "XXXLARGE": 64, "3XLARGE": 64, "X4LARGE": 128, "4XLARGE": 128,
                              "5XLARGE": 256, "6XLARGE": 512}


# =============================================================================
# App shell: navigation, one global filter bar, sidebar status.
# =============================================================================
PAGE_META = {  # title: (subtitle, uses the date range)
    "Overview": ("Where your Snowflake credits went and what to do next.", True),
    "Explorer": ("Slice spend by any dimension, at any grain. Select a row to focus.", True),
    "Savings": ("Every recommendation in one list, ranked by estimated monthly savings (last 30 days).", False),
    "Warehouses": ("Every warehouse at a glance. Select one for its detail.", True),
    "Queries": ("Volume, failures, queueing and the statements worth fixing.", True),
    "AI / Cortex": ("Every AI cost by use case, team, model and agent, checked against the bill.", True),
    "Platform": ("Storage, serverless features, containers and data transfer.", True),
    "Budget & forecast": ("This month against budget, with forecast, spikes and guardrails.", False),
    "Access": ("Accounts, MFA and sign-ins.", True),
    "Data health": ("Is the data complete and fresh? Sources, timing and pricing.", False),
    "My account": ("Exactly what Snowflake reports for this account: type, credits, money, balance and storage.", True),
}


def _sync_url():
    """Read the filters from the URL once per session, so links reproduce a view."""
    if st.session_state.get("_url_loaded"):
        return
    st.session_state["_url_loaded"] = True
    try:
        qp = st.query_params
        if qp.get("period") in PERIODS:
            st.session_state["f_period"] = qp.get("period")
        if qp.get("unit") in ("Credits", "USD"):
            st.session_state["f_unit"] = qp.get("unit")
        if qp.get("compare") in ("0", "1"):
            st.session_state["f_compare"] = qp.get("compare") == "1"
    except Exception:
        pass


def _write_url():
    try:
        st.query_params.update({"period": st.session_state.get("f_period") or DEFAULT_PERIOD,
                                "unit": st.session_state.get("f_unit") or "Credits",
                                "compare": "1" if st.session_state.get("f_compare", True) else "0"})
    except Exception:
        pass


def _keep_choice(key, fallback):
    """Clicking the selected segment again clears it; keep the last choice instead."""
    if not st.session_state.get(key):
        st.session_state[key] = st.session_state.get(f"_last_{key}", fallback)
    st.session_state[f"_last_{key}"] = st.session_state[key]


def account_chips(f=None):
    """One quiet line saying what kind of account this is and what a credit costs."""
    f = f or Filters()
    p = account_profile()
    bits = []
    if p.get("edition"):
        bits.append(f"<span class='ci-chip'><b>{html.escape(p['edition'])}</b> edition</span>")
    if p.get("contract") and p["contract"] != "Unknown":
        extra = ""
        if p["contract"] in ("Trial", "Extended trial") and p.get("trial_days_left") is not None:
            extra = f" · {p['trial_days_left']} days left"
        bits.append(f"<span class='ci-chip'><b>{html.escape(p['contract'])}</b>{extra}</span>")
    src = {"contract rate sheet": "contract rate", "billed usage": "billed rate", "list price": "list price",
           "trial, on-demand price": "on-demand price, free usage"}.get(f.rate_from, f.rate_from)
    if f.rate_from != "list price":
        bits.append(f"<span class='ci-chip' title='{html.escape(p.get('rate_note') or '', quote=True)}'>"
                    f"<b>{f.sym}{f.rate:,.2f}</b> per credit · {html.escape(str(src))}</span>")
    else:  # an estimated price is the most common reason money differs from the bill: say so
        bits.append(f"<span class='ci-chip' style='border-color:#efd9a7;background:#fffaf0' title='Your contract price "
                    f"could not be read, so money uses the list price. Grant ORGANIZATION_USAGE access (My account "
                    f"shows the exact GRANT).'><span class='ci-dot' style='background:{STATUS['warning']};margin-right:0'></span>"
                    f"<b>{f.sym}{f.rate:,.2f}</b> per credit · estimated ({html.escape(str(src))})</span>")
    bits.append(f"<span class='ci-chip' title='Billed = after the daily cloud-services rebate (matches the invoice). "
                f"Metered = before it. Change under Period.'><b>{f.basis}</b> credits</span>")
    if p.get("region"):
        bits.append(f"<span class='ci-chip'>{html.escape(str(p['region']).split('.')[-1])}</span>")
    return "".join(bits)


def top_bar(title):
    subtitle, uses_range = PAGE_META.get(title, ("", True))
    _sync_url()
    st.session_state.setdefault("f_period", DEFAULT_PERIOD)
    st.session_state.setdefault("f_compare", True)
    st.session_state.setdefault("f_unit", "Credits")
    for stale in ("f_rate_mode", "f_rate", "_last_f_rate_mode"):
        st.session_state.pop(stale, None)
    st.session_state.setdefault("f_basis", "Billed")
    md(st, f"<div class='ci-title'>{title}</div><div class='ci-sub'>{subtitle}</div>", unsafe_allow_html=True)
    f0 = Filters()
    c1, c2, c3 = st.columns([5.2, 1.25, 1.05], vertical_alignment="center")
    with c1:
        if uses_range:
            st.segmented_control("Period", PERIODS, key="f_period", label_visibility="collapsed", on_change=_keep_choice,
                                 args=("f_period", DEFAULT_PERIOD),
                                 help="Applies to every page. Comparisons use the previous period of the same length.")
    with c2:
        st.segmented_control("Unit", ["Credits", "USD"], key="f_unit", label_visibility="collapsed",
                             format_func=lambda u: f0.currency if u == "USD" else u,
                             on_change=_keep_choice, args=("f_unit", "Credits"))
    with c3:
        with st.popover("Period", icon=":material/tune:", help="Comparison and custom dates", use_container_width=True):
            st.toggle("Compare with previous period", key="f_compare")
            st.session_state.setdefault("f_custom", (today_utc() - timedelta(days=13), today_utc()))
            st.date_input("Custom period", key="f_custom", max_value=today_utc(),
                          on_change=lambda: st.session_state.update(f_period="Custom"),
                          help="Picking dates switches the period to Custom.")
            st.segmented_control("Spend basis", ["Billed", "Metered"], key="f_basis",
                                 on_change=_keep_choice, args=("f_basis", "Billed"),
                                 help="Billed: after the daily cloud-services rebate, as on your invoice and in Snowsight. "
                                      "Metered: credits used before the rebate.")
    f = Filters()
    bits = []
    if uses_range:
        bits.append(f.range_text)
        if f.compare:
            bits.append(f"compared with {f.prev_text}")
    line = " · ".join(bits)
    md(st, f"<div style='display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;margin-top:2px'>"
           f"<span class='ci-note'>{html.escape(line)}</span><span>{account_chips(f)}"
           f"{trust_chip(f, f.start, min(f.end, today_utc() - timedelta(days=1))) if title == 'Overview' else ''}</span></div>",
       unsafe_allow_html=True)
    _write_url()
    st.divider()


def sidebar_status():
    with st.sidebar:
        st.divider()
        if is_demo():
            md(st, "<div class='ci-side-note'><span class='ci-dot' style='background:#d59a1c'></span><b>Sample data</b>"
                   "<br>Not connected to Snowflake. Open My account for the reason.</div>", unsafe_allow_html=True)
        else:
            user, role = session_context()
            md(st, f"<div class='ci-side-note'><span class='ci-dot' style='background:#2f8a52'></span>Connected as "
                   f"<b>{html.escape(role)}</b></div>", unsafe_allow_html=True)
        svc = load("VW_COST_BY_SERVICE", today_utc() - timedelta(days=6), today_utc())
        if not svc.empty:
            latest = pd.to_datetime(svc["USAGE_DATE"]).max()
            st.caption(f"Usage data through {latest:%d %b %Y}")
        if st.button("Refresh data", icon=":material/refresh:", use_container_width=True,
                     help=f"Data is cached for {CACHE_TTL // 60} minutes for everyone. This fetches it again now."):
            st.cache_data.clear()
            st.session_state.pop("_failed", None)
            st.rerun()
        st.caption(f"v{APP_VERSION} · read-only")


def main():
    nav = {
        "": [st.Page(page_overview, title="Overview", icon=":material/space_dashboard:", url_path="overview", default=True),
             st.Page(page_explorer, title="Explorer", icon=":material/query_stats:", url_path="explorer"),
             st.Page(page_savings, title="Savings", icon=":material/savings:", url_path="savings")],
        "Analyze": [st.Page(page_warehouses, title="Warehouses", icon=":material/dns:", url_path="warehouses"),
                    st.Page(page_queries, title="Queries", icon=":material/manage_search:", url_path="queries"),
                    st.Page(page_ai, title="AI / Cortex", icon=":material/auto_awesome:", url_path="ai"),
                    st.Page(page_platform, title="Platform", icon=":material/database:", url_path="platform")],
        "Govern": [st.Page(page_budget, title="Budget & forecast", icon=":material/account_balance_wallet:", url_path="budget"),
                   st.Page(page_access, title="Access", icon=":material/shield_person:", url_path="access"),
                   st.Page(page_account, title="My account", icon=":material/account_circle:", url_path="account"),
                   st.Page(page_health, title="Data health", icon=":material/monitor_heart:", url_path="health")],
    }
    for group in nav.values():
        for p in group:
            PAGES[p.title] = p
    page = st.navigation(nav)
    t0 = time.perf_counter()
    st.session_state["_ui_seq"] = 0
    st.session_state["_page"] = page.title
    st.session_state["_run_memo"] = {}
    st.session_state["_full_run"] = True
    n_pref = prefetch_page(page.title)
    t_pref = time.perf_counter() - t0
    top_bar(page.title)
    sidebar_status()
    try:
        page.run()
    finally:
        st.session_state["_full_run"] = False
        if os.environ.get("CI_PROFILE"):
            print(f"PROFILE page={page.title!r} total={time.perf_counter() - t0:.3f}s prefetch={n_pref} "
                  f"prefetch_s={t_pref:.3f}", flush=True)


main()
