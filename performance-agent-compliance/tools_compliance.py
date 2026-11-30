"""
tools_compliance.py — Compliance data tools for the Performance Agent.

Reads the LKN Compliance Google Sheet (the same sheet the Compliance Dashboard uses)
and exposes four tools the agent can call:

  get_compliance_summary    — overall metrics for a given week
  get_non_compliant_sites   — list of sites that are non-compliant
  get_sku_compliance        — SKU-level breakdown
  get_commission_loss       — commission loss breakdown by site or SKU

Environment variables required:
  COMPLIANCE_SHEET_URL        — full Google Sheets URL
  COMPLIANCE_SHEET_TAB        — worksheet name containing results (default: "Compliance_Results")
  GOOGLE_CREDENTIALS_FILE     — path to service-account JSON (same one used by the dashboard)
"""

import io
import logging
import os
import re

import pandas as pd

log = logging.getLogger("performance-agent.compliance")

SHEET_URL  = os.getenv("COMPLIANCE_SHEET_URL", "")
SHEET_TAB  = os.getenv("COMPLIANCE_SHEET_TAB", "Compliance_Results")
CREDS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "google_credentials.json")

_cache: dict = {}          # simple in-process cache keyed by (sheet_url, tab)
_CACHE_TTL = 300           # seconds — refreshed automatically after 5 min

import time as _time


# ── Internal helpers ──────────────────────────────────────────────────────────

def _sheet_id(url: str) -> str:
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    if not m:
        raise ValueError(f"Cannot extract sheet ID from URL: {url!r}")
    return m.group(1)


def _load_sheet(url: str = SHEET_URL, tab: str = SHEET_TAB) -> pd.DataFrame:
    """Load the compliance worksheet; use a short in-process cache."""
    key = (url, tab)
    cached = _cache.get(key)
    if cached and _time.time() - cached["ts"] < _CACHE_TTL:
        return cached["df"]

    df = _fetch(url, tab)
    _cache[key] = {"df": df, "ts": _time.time()}
    return df


def _fetch(url: str, tab: str) -> pd.DataFrame:
    """Try service-account first, then public CSV export."""
    if os.path.exists(CREDS_FILE):
        try:
            import gspread
            from google.oauth2.service_account import Credentials

            scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
            creds  = Credentials.from_service_account_file(CREDS_FILE, scopes=scopes)
            gc     = gspread.authorize(creds)
            sh     = gc.open_by_key(_sheet_id(url))
            ws     = sh.worksheet(tab)
            df     = pd.DataFrame(ws.get_all_records())
            log.info("compliance: loaded %d rows via service account", len(df))
            return df
        except Exception as e:
            log.warning("compliance: service-account fetch failed (%s), trying CSV", e)

    # Public CSV fallback
    try:
        import requests
        sid = _sheet_id(url)
        csv_url = (
            f"https://docs.google.com/spreadsheets/d/{sid}"
            f"/export?format=csv&sheet={tab}"
        )
        resp = requests.get(csv_url, timeout=20)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text), dtype=str)
        log.info("compliance: loaded %d rows via public CSV", len(df))
        return df
    except Exception as e:
        raise RuntimeError(f"Could not load compliance sheet: {e}") from e


def _coerce(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise column types after loading from Sheets."""
    df = df.copy()
    for col in df.select_dtypes(include="object").columns:
        df[col] = df[col].astype(str).str.strip()

    for num_col in ["Cases_Gap", "Unit_Price", "Commission_Loss"]:
        if num_col in df.columns:
            df[num_col] = pd.to_numeric(df[num_col], errors="coerce").fillna(0)

    return df


def _filter(df: pd.DataFrame, week: str | None, brand: str | None, site: str | None) -> pd.DataFrame:
    if week:
        wk = week.strip()
        if "Week_Commencing" in df.columns:
            df = df[df["Week_Commencing"].str.contains(wk, case=False, na=False)]
    if brand:
        br = brand.strip().lower()
        col = next((c for c in ["Brand", "brand"] if c in df.columns), None)
        if col:
            df = df[df[col].str.lower().str.contains(br, na=False)]
    if site:
        si = site.strip().lower()
        col = next((c for c in ["Store_Name", "Store Name", "Site_Key"] if c in df.columns), None)
        if col:
            df = df[df[col].str.lower().str.contains(si, na=False)]
    return df


def _no_data(reason: str) -> dict:
    return {"error": reason, "tip": "Check COMPLIANCE_SHEET_URL and COMPLIANCE_SHEET_TAB env vars."}


# ── Tool implementations ──────────────────────────────────────────────────────

def get_compliance_summary(args: dict) -> dict:
    """
    Returns high-level compliance KPIs for a given week.

    Args:
        week_commencing (str, optional): e.g. "2026-10-13" — filters by this week.
            If omitted, uses the most recent week in the sheet.
        brand (str, optional): filter to a specific brand.
        site (str, optional): filter to a specific site name.
    """
    if not SHEET_URL:
        return _no_data("COMPLIANCE_SHEET_URL not set.")
    try:
        df = _load_sheet()
        df = _coerce(df)
    except Exception as e:
        return {"error": str(e)}

    week  = args.get("week_commencing")
    brand = args.get("brand")
    site  = args.get("site")

    # If no week given, use latest
    if not week and "Week_Commencing" in df.columns:
        week = df["Week_Commencing"].dropna().sort_values().iloc[-1] if not df.empty else None

    df = _filter(df, week, brand, site)
    if df.empty:
        return {"error": "No data found for the given filters.", "week": week, "brand": brand, "site": site}

    total  = len(df)
    status_col = next((c for c in ["Status", "status"] if c in df.columns), None)
    compliant     = int((df[status_col] == "Compliant").sum())     if status_col else None
    non_compliant = int((df[status_col] == "Non-Compliant").sum()) if status_col else None
    compliance_pct = round(compliant / total * 100, 1) if compliant is not None and total else None

    commission_loss = 0.0
    if "Commission_Loss" in df.columns:
        commission_loss = round(float(df["Commission_Loss"].sum()), 2)

    sites_total = df["Store_Name"].nunique() if "Store_Name" in df.columns else None
    nc_sites    = df[df[status_col] == "Non-Compliant"]["Store_Name"].nunique() if status_col and "Store_Name" in df.columns else None

    brands = sorted(df[next((c for c in ["Brand","brand"] if c in df.columns), df.columns[0])].unique().tolist()) if any(c in df.columns for c in ["Brand","brand"]) else []

    return {
        "week_commencing": week,
        "brand_filter": brand,
        "site_filter": site,
        "total_sku_rows": total,
        "compliant_skus": compliant,
        "non_compliant_skus": non_compliant,
        "compliance_pct": compliance_pct,
        "total_sites": sites_total,
        "non_compliant_sites": nc_sites,
        "commission_loss_gbp": commission_loss,
        "brands_in_scope": brands,
    }


def get_non_compliant_sites(args: dict) -> dict:
    """
    Returns a ranked list of non-compliant sites with their compliance % and commission loss.

    Args:
        week_commencing (str, optional)
        brand (str, optional)
        top_n (int, optional): how many sites to return (default 10)
    """
    if not SHEET_URL:
        return _no_data("COMPLIANCE_SHEET_URL not set.")
    try:
        df = _load_sheet()
        df = _coerce(df)
    except Exception as e:
        return {"error": str(e)}

    week  = args.get("week_commencing")
    brand = args.get("brand")
    top_n = int(args.get("top_n", 10))

    if not week and "Week_Commencing" in df.columns:
        week = df["Week_Commencing"].dropna().sort_values().iloc[-1] if not df.empty else None

    df = _filter(df, week, brand, None)
    if df.empty:
        return {"error": "No data found.", "week": week}

    status_col = next((c for c in ["Status", "status"] if c in df.columns), None)
    store_col  = next((c for c in ["Store_Name", "Store Name"] if c in df.columns), None)
    if not status_col or not store_col:
        return {"error": "Status or Store_Name column not found in compliance sheet."}

    grp = df.groupby(store_col).agg(
        total_skus    =(status_col, "count"),
        compliant_skus=(status_col, lambda x: (x == "Compliant").sum()),
        commission_loss=("Commission_Loss", "sum") if "Commission_Loss" in df.columns else (status_col, "count"),
    ).reset_index()

    grp["compliance_pct"] = (grp["compliant_skus"] / grp["total_skus"] * 100).round(1)
    grp["non_compliant_skus"] = grp["total_skus"] - grp["compliant_skus"]
    grp["commission_loss"] = grp["commission_loss"].round(2) if "commission_loss" in grp.columns else 0

    grp = grp.sort_values("compliance_pct").head(top_n)

    rows = grp[[store_col, "total_skus", "compliant_skus", "non_compliant_skus",
                "compliance_pct", "commission_loss"]].rename(columns={
        store_col: "site",
        "commission_loss": "commission_loss_gbp",
    }).to_dict(orient="records")

    return {
        "week_commencing": week,
        "brand_filter": brand,
        "top_non_compliant_sites": rows,
    }


def get_sku_compliance(args: dict) -> dict:
    """
    Returns SKU-level compliance detail.

    Args:
        week_commencing (str, optional)
        brand (str, optional)
        site (str, optional)
        status (str, optional): "Non-Compliant" or "Compliant" — default both
        top_n (int, optional): limit rows returned (default 20)
    """
    if not SHEET_URL:
        return _no_data("COMPLIANCE_SHEET_URL not set.")
    try:
        df = _load_sheet()
        df = _coerce(df)
    except Exception as e:
        return {"error": str(e)}

    week   = args.get("week_commencing")
    brand  = args.get("brand")
    site   = args.get("site")
    status = args.get("status")
    top_n  = int(args.get("top_n", 20))

    if not week and "Week_Commencing" in df.columns:
        week = df["Week_Commencing"].dropna().sort_values().iloc[-1] if not df.empty else None

    df = _filter(df, week, brand, site)

    if status:
        status_col = next((c for c in ["Status", "status"] if c in df.columns), None)
        if status_col:
            df = df[df[status_col].str.lower() == status.lower()]

    if df.empty:
        return {"error": "No SKU data found for the given filters."}

    keep_cols = [c for c in ["Store_Name", "SKU", "SKU Name", "Brand",
                              "Week_Commencing", "Status", "Cases_Gap",
                              "Unit_Price", "Commission_Loss"] if c in df.columns]
    out = df[keep_cols].head(top_n)

    return {
        "week_commencing": week,
        "filters": {"brand": brand, "site": site, "status": status},
        "returned_rows": len(out),
        "rows": out.to_dict(orient="records"),
    }


def get_commission_loss(args: dict) -> dict:
    """
    Returns commission loss aggregated by site or by SKU.

    Args:
        week_commencing (str, optional)
        brand (str, optional)
        group_by (str): "site" (default) or "sku"
        top_n (int, optional): default 10
    """
    if not SHEET_URL:
        return _no_data("COMPLIANCE_SHEET_URL not set.")
    try:
        df = _load_sheet()
        df = _coerce(df)
    except Exception as e:
        return {"error": str(e)}

    week     = args.get("week_commencing")
    brand    = args.get("brand")
    group_by = args.get("group_by", "site").lower()
    top_n    = int(args.get("top_n", 10))

    if not week and "Week_Commencing" in df.columns:
        week = df["Week_Commencing"].dropna().sort_values().iloc[-1] if not df.empty else None

    df = _filter(df, week, brand, None)

    status_col = next((c for c in ["Status", "status"] if c in df.columns), None)
    if status_col:
        df = df[df[status_col] == "Non-Compliant"]

    if "Commission_Loss" not in df.columns or df.empty:
        return {"error": "No commission loss data available.", "week": week}

    if group_by == "sku":
        grp_col = next((c for c in ["SKU Name", "SKU"] if c in df.columns), None)
    else:
        grp_col = next((c for c in ["Store_Name", "Store Name"] if c in df.columns), None)

    if not grp_col:
        return {"error": f"Cannot group by {group_by!r} — column not found."}

    grp = (
        df.groupby(grp_col)["Commission_Loss"]
        .sum()
        .round(2)
        .reset_index()
        .rename(columns={grp_col: group_by, "Commission_Loss": "commission_loss_gbp"})
        .sort_values("commission_loss_gbp", ascending=False)
        .head(top_n)
    )

    total = round(float(df["Commission_Loss"].sum()), 2)

    return {
        "week_commencing": week,
        "brand_filter": brand,
        "group_by": group_by,
        "total_commission_loss_gbp": total,
        "breakdown": grp.to_dict(orient="records"),
    }


# ── Tool specs (Claude tool_use format) ──────────────────────────────────────

COMPLIANCE_TOOL_SPECS = [
    {
        "name": "get_compliance_summary",
        "description": (
            "Get overall compliance KPIs for a given week from the LKN Compliance tracking sheet. "
            "Returns total SKUs, compliant count, non-compliant count, compliance %, "
            "number of non-compliant sites, and total commission loss (£). "
            "Use this when the user asks about overall compliance rate, commission loss totals, "
            "or how the estate is performing on ingredient/packaging ordering."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "week_commencing": {"type": "string", "description": "ISO date e.g. '2026-10-13'. Omit for latest week."},
                "brand": {"type": "string", "description": "Filter to a brand name (partial match). Omit for all brands."},
                "site": {"type": "string", "description": "Filter to a site name (partial match). Omit for all sites."},
            },
        },
    },
    {
        "name": "get_non_compliant_sites",
        "description": (
            "Get a ranked list of non-compliant sites sorted by compliance % (worst first). "
            "Returns compliance %, number of non-compliant SKUs, and commission loss per site. "
            "Use when the user asks which sites are non-compliant, worst performers, or at risk."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "week_commencing": {"type": "string", "description": "ISO date e.g. '2026-10-13'. Omit for latest week."},
                "brand": {"type": "string", "description": "Filter to a brand."},
                "top_n": {"type": "integer", "description": "Number of sites to return (default 10)."},
            },
        },
    },
    {
        "name": "get_sku_compliance",
        "description": (
            "Get SKU-level compliance detail. Returns ingredient/SKU rows with their status "
            "(Compliant / Non-Compliant), cases gap, unit price, and commission loss. "
            "Use when the user asks about specific ingredients, SKUs, or wants to know "
            "which products are causing non-compliance at a site."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "week_commencing": {"type": "string", "description": "ISO date. Omit for latest week."},
                "brand": {"type": "string", "description": "Filter to a brand."},
                "site": {"type": "string", "description": "Filter to a site name (partial match)."},
                "status": {"type": "string", "enum": ["Compliant", "Non-Compliant"], "description": "Filter by status."},
                "top_n": {"type": "integer", "description": "Max rows to return (default 20)."},
            },
        },
    },
    {
        "name": "get_commission_loss",
        "description": (
            "Get commission loss breakdown for non-compliant ordering shortfalls. "
            "Commission loss = |Cases Gap| × Unit Price × 3% for non-compliant SKUs only. "
            "Can be grouped by site or by SKU. Use when the user asks about revenue impact, "
            "financial loss from non-compliance, or which sites/SKUs are costing the most."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "week_commencing": {"type": "string", "description": "ISO date. Omit for latest week."},
                "brand": {"type": "string", "description": "Filter to a brand."},
                "group_by": {"type": "string", "enum": ["site", "sku"], "description": "Aggregate by site (default) or SKU."},
                "top_n": {"type": "integer", "description": "Number of rows to return (default 10)."},
            },
        },
    },
]


def execute_compliance(name: str, args: dict) -> dict:
    """Route compliance tool calls."""
    if name == "get_compliance_summary":
        return get_compliance_summary(args)
    if name == "get_non_compliant_sites":
        return get_non_compliant_sites(args)
    if name == "get_sku_compliance":
        return get_sku_compliance(args)
    if name == "get_commission_loss":
        return get_commission_loss(args)
    return {"error": f"Unknown compliance tool: {name}"}
