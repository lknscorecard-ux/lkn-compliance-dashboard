"""
dashboard_cloud.py  —  LKN Compliance Dashboard (Cloud Version)
================================================================
Permanently hosted on Streamlit Community Cloud.
Reads live from Google Sheets — no file uploads, no local Python needed.

Deploy: connect your GitHub repo to https://share.streamlit.io
Secrets required: gcp_service_account (JSON object) + RESULTS_SHEET_ID
"""

import os, warnings
warnings.filterwarnings("ignore")

import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from google.oauth2.service_account import Credentials
import gspread

# ── Page config ────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="LKN Compliance Dashboard",
    page_icon="🍗",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown("""
<style>
  [data-testid="stMetricValue"] { font-size: 2rem; font-weight: 700; }
  [data-testid="stMetricLabel"] { font-size: 0.8rem; color: #555; }
  .stDataFrame { border-radius: 8px; }
  div[data-testid="stHorizontalBlock"] > div { gap: 0.5rem; }
</style>
""", unsafe_allow_html=True)

# ── Constants ──────────────────────────────────────────────────────────────────
RESULTS_SHEET_ID = os.environ.get("RESULTS_SHEET_ID", "")
MAPPING_SHEET_ID = "1P94V4FDrx9TFmDhUuPWIP2EGz4Dp2gCmjJfTkoebTUw"
PROJECT_ID = "compliance-501910"
REGION     = "europe-west2"
JOB_NAME   = "lkn-pipeline"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/cloud-platform",
]

# ── Auth ───────────────────────────────────────────────────────────────────────
@st.cache_resource(ttl=3600)
def _get_creds():
    info = dict(st.secrets["gcp_service_account"])
    return Credentials.from_service_account_info(info, scopes=SCOPES)

def _get_gc():
    return gspread.authorize(_get_creds())

def _set_wc_override(wc_date: str):
    """Write the chosen W/C date to the 'Pipeline Config' tab so the pipeline picks it up."""
    sid = (st.secrets.get("RESULTS_SHEET_ID") or os.environ.get("RESULTS_SHEET_ID", RESULTS_SHEET_ID))
    # Create fresh write-scoped credentials — do NOT use the cached readonly client
    _write_scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    from google.oauth2.service_account import Credentials as _Creds
    _info = dict(st.secrets["gcp_service_account"])
    _creds = _Creds.from_service_account_info(_info, scopes=_write_scopes)
    _gc = gspread.authorize(_creds)
    sh  = _gc.open_by_key(sid)
    try:
        ws = sh.worksheet("Pipeline Config")
        ws.clear()
    except Exception:
        ws = sh.add_worksheet("Pipeline Config", rows=5, cols=2)
    ws.update([["key", "value"], ["WC_OVERRIDE", wc_date]])

def _trigger_pipeline(wc_override: str = ""):
    """Write W/C override to sheet, then trigger the Cloud Run job normally."""
    if wc_override:
        _set_wc_override(wc_override)
    import google.auth.transport.requests, requests as _req
    creds = _get_creds()
    creds.refresh(google.auth.transport.requests.Request())
    url  = (f"https://{REGION}-run.googleapis.com/apis/run.googleapis.com/v1"
            f"/namespaces/{PROJECT_ID}/jobs/{JOB_NAME}:run")
    resp = _req.post(url, headers={"Authorization": f"Bearer {creds.token}"})
    if not resp.ok:
        raise RuntimeError(resp.text)

# ── Data loading ───────────────────────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner=False)
def _load_all_sheets() -> dict:
    import time
    out = {}
    sid = (st.secrets.get("RESULTS_SHEET_ID")
           or os.environ.get("RESULTS_SHEET_ID", RESULTS_SHEET_ID))
    if not sid:
        out["_load_errors"] = ["RESULTS_SHEET_ID secret is not set."]
        return out

    # Retry up to 3 times with backoff — handles transient quota / 503 errors
    sh = None
    for _attempt in range(3):
        try:
            gc = _get_gc()
            sh = gc.open_by_key(sid)
            break
        except gspread.exceptions.APIError as _e:
            if _attempt < 2:
                time.sleep(4 ** _attempt)   # 1s, 4s
            else:
                out["_load_errors"] = [f"Google Sheets API error after 3 attempts: {_e}"]
                return out
        except Exception as _e:
            out["_load_errors"] = [f"Failed to open Google Sheet: {_e}"]
            return out

    def _read_tab(ws_name, tail_rows=None):
        """Read a worksheet safely. tail_rows=N reads only the last N data rows (+ header)."""
        try:
            ws  = sh.worksheet(ws_name)
            if tail_rows:
                # Read header + last N rows only — avoids loading huge history sheets
                all_vals = ws.get_all_values()
                if not all_vals or len(all_vals) < 2:
                    return pd.DataFrame()
                header = all_vals[0]
                # Strip trailing blank rows before slicing
                data = [r for r in all_vals[1:] if any(c.strip() for c in r)]
                raw  = [header] + data[-tail_rows:]
            else:
                raw = ws.get_all_values()
            if not raw or len(raw) < 2:
                return pd.DataFrame()
            # Strip trailing blank rows
            data_rows = [r for r in raw[1:] if any(c.strip() for c in r)]
            if not data_rows:
                return pd.DataFrame()
            df = pd.DataFrame(data_rows, columns=raw[0]).fillna("").astype(str)
            df.columns = df.columns.str.strip()
            df = df.loc[:, ~df.columns.duplicated()]
            return df
        except gspread.exceptions.WorksheetNotFound:
            return pd.DataFrame()   # tab not yet created — silent
        except Exception as _e:
            out.setdefault("_load_errors", []).append(f"{ws_name}: {_e}")
            return pd.DataFrame()

    # History tail: 10k rows = ~6 weeks of data (125 sites × 16 SKUs × 6 weeks)
    HISTORY_TAIL = 10000

    def _has_valid_site_keys(df):
        """Return True if at least 50% of Site_Key rows are non-blank."""
        if "Site_Key" not in df.columns or df.empty:
            return True
        n_valid = (df["Site_Key"].astype(str).str.strip() != "").sum()
        return n_valid >= max(1, len(df) * 0.5)

    # Compliance Gap is now cumulative (pipeline upserts by week).
    # Read it directly — it contains all weeks, oldest to newest.
    # Fall back to Compliance History only if Gap is empty or has bad Site_Keys.
    _comp_cur = _read_tab("Compliance Gap")
    time.sleep(1)
    if _comp_cur.empty or not _has_valid_site_keys(_comp_cur):
        _comp_hist = _read_tab("Compliance History", tail_rows=HISTORY_TAIL)
        time.sleep(1)
        out["Compliance Gap"] = _comp_hist if _has_valid_site_keys(_comp_hist) else _comp_cur
    else:
        out["Compliance Gap"] = _comp_cur

    # Site Summary: same
    _ss_cur = _read_tab("Site Summary")
    time.sleep(1)
    if _ss_cur.empty:
        _ss_hist = _read_tab("Site Summary History", tail_rows=HISTORY_TAIL)
        time.sleep(1)
        out["Site Summary"] = _ss_hist
    else:
        out["Site Summary"] = _ss_cur

    for tab in ["Ingredient Requirements", "Run Log"]:
        out[tab] = _read_tab(tab)
        time.sleep(1)
    # Bidfood Stock: prefer history (last 3 weeks) over current tab
    _bf_hist = _read_tab("Bidfood Stock History", tail_rows=HISTORY_TAIL)
    out["Bidfood Stock"] = _bf_hist if not _bf_hist.empty else _read_tab("Bidfood Stock")
    time.sleep(1)
    # Opalion packaging tabs (optional — empty if pipeline hasn't written them yet)
    for tab in ["Packaging Compliance", "Packaging Site Summary"]:
        out[tab] = _read_tab(tab)
        time.sleep(1)
    return out

def _safe(tab: str) -> pd.DataFrame:
    return _load_all_sheets().get(tab, pd.DataFrame())

@st.cache_data(ttl=600, show_spinner=False)
def _load_site_mapping() -> pd.DataFrame:
    """
    Load the Site Mapping sheet and return a normalised DataFrame.
    Columns of interest: Site Key, Required, Account Manager.
    Returns empty DataFrame on failure.
    """
    try:
        mid = MAPPING_SHEET_ID
        if not mid:
            return pd.DataFrame()
        gc  = _get_gc()
        ws  = gc.open_by_key(mid).worksheet("Site Mapping")
        raw = ws.get_all_values()
        if not raw or len(raw) < 2:
            return pd.DataFrame()
        df  = pd.DataFrame(raw[1:], columns=raw[0])
        df.columns = df.columns.str.strip()
        df  = df.loc[:, ~df.columns.duplicated()]
        for c in df.select_dtypes("object").columns:
            df[c] = df[c].str.strip()
        # Normalise Site Key column name (might be "Site Key" or "Site_Key")
        if "Site_Key" in df.columns and "Site Key" not in df.columns:
            df = df.rename(columns={"Site_Key": "Site Key"})
        return df
    except Exception:
        return pd.DataFrame()

def _load_required_sites() -> set:
    """Return set of Site_Keys where Required = YES in the mapping sheet."""
    df = _load_site_mapping()
    if df.empty or "Required" not in df.columns or "Site Key" not in df.columns:
        return set()
    return set(df[df["Required"].str.upper() == "YES"]["Site Key"].tolist())

def _to_csv(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False).encode("utf-8")

# ── Header ─────────────────────────────────────────────────────────────────────
import base64, pathlib
def _logo_b64():
    try:
        p = pathlib.Path(__file__).parent / "lkn_logo.png"
        return base64.b64encode(p.read_bytes()).decode()
    except Exception:
        return ""

_logo = _logo_b64()

h1, h2, h3 = st.columns([3, 1, 1])
with h1:
    if _logo:
        st.markdown(
            f'<div style="display:flex;align-items:center;gap:16px;">'
            f'<img src="data:image/png;base64,{_logo}" style="height:70px;width:auto;border:2px solid black;padding:4px;">'
            f'<span style="font-size:1.8rem;font-weight:700;">LKN Compliance Dashboard</span>'
            f'</div>',
            unsafe_allow_html=True,
        )
    else:
        st.title("LKN Compliance Dashboard")
with h2:
    import datetime as _dt
    # Default to the Monday of last week
    _today    = _dt.date.today()
    _last_mon = _today - _dt.timedelta(days=_today.weekday() + 7)
    _wc_pick  = st.date_input(
        "Week commencing",
        value=_last_mon,
        format="DD/MM/YYYY",
        help="Set the week this Bidfood report covers before running the pipeline.",
        key="pipeline_wc_picker",
    )
    _PIPELINE_PASSWORD = "LKN2024"
    if st.button("▶ Run Pipeline", type="primary", use_container_width=True):
        st.session_state["show_pipeline_pw"] = True
    if st.session_state.get("show_pipeline_pw"):
        _pw = st.text_input("Enter password to run pipeline:", type="password", key="pipeline_pw_input")
        _col_ok, _col_cancel = st.columns(2)
        if _col_ok.button("Confirm", key="pipeline_pw_ok"):
            if _pw == _PIPELINE_PASSWORD:
                st.session_state["show_pipeline_pw"] = False
                with st.spinner("Triggering pipeline …"):
                    try:
                        _trigger_pipeline(wc_override=str(_wc_pick))
                        st.success(f"Pipeline started for W/C {_wc_pick} — results update in ~2 min.")
                    except Exception as e:
                        st.error(f"Failed: {e}")
            else:
                st.error("Incorrect password.")
        if _col_cancel.button("Cancel", key="pipeline_pw_cancel"):
            st.session_state["show_pipeline_pw"] = False
            st.rerun()
with h3:
    if st.button("🔄 Refresh Data", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

# ── Load all data ──────────────────────────────────────────────────────────────
with st.spinner("Loading data from Google Sheets …"):
    _all_data    = _load_all_sheets()
    compliance   = _all_data.get("Compliance Gap",          pd.DataFrame())
    site_summ    = _all_data.get("Site Summary",            pd.DataFrame())
    ingredient_s = _all_data.get("Ingredient Requirements", pd.DataFrame())
    bidfood_s    = _all_data.get("Bidfood Stock",           pd.DataFrame())
    run_log      = _all_data.get("Run Log",                 pd.DataFrame())
    # Show any sheet-read errors for debugging
    for _err in _all_data.get("_load_errors", []):
        st.warning(f"⚠️ Sheet load error: {_err}")

# ── Strip blank rows (Google Sheets trailing empty rows) ──────────────────────
if "Site_Key" in compliance.columns:
    compliance = compliance[compliance["Site_Key"].str.strip() != ""]
if "SKU" in compliance.columns:
    compliance = compliance[compliance["SKU"].str.strip() != ""]
if "Site_Key" in site_summ.columns:
    site_summ = site_summ[site_summ["Site_Key"].str.strip() != ""]

# ── Load mapping sheet (required sites + account managers) ────────────────────
with st.spinner("Checking required sites…"):
    _site_mapping   = _load_site_mapping()
    _required_sites = _load_required_sites()

# Build Site_Key → Account Manager lookup
_site_key_to_manager: dict = {}
if not _site_mapping.empty and "Site Key" in _site_mapping.columns and "Account Manager" in _site_mapping.columns:
    _site_key_to_manager = (
        _site_mapping.set_index("Site Key")["Account Manager"]
        .replace("", pd.NA).dropna()
        .to_dict()
    )

# Build Site_Key → Store Name lookup
_site_key_to_store: dict = {}
if not _site_mapping.empty and "Site Key" in _site_mapping.columns:
    _sn_col = next((c for c in _site_mapping.columns if "store name" in c.lower() or c.lower() == "store"), None)
    if _sn_col:
        _site_key_to_store = (
            _site_mapping.set_index("Site Key")[_sn_col]
            .replace("", pd.NA).dropna().to_dict()
        )

# Build Site_Key → Last Order Date lookup
_site_key_to_last_order: dict = {}
if not _site_mapping.empty and "Site Key" in _site_mapping.columns:
    _lod_col = next((c for c in _site_mapping.columns if "last order" in c.lower()), None)
    if _lod_col:
        _site_key_to_last_order = (
            _site_mapping.set_index("Site Key")[_lod_col]
            .replace("", pd.NA).dropna()
            .to_dict()
        )
# Compute last order date from Bidfood Stock History as fallback for missing/Not Found entries
_lod_from_bf: dict = {}
_bf_hist_raw = _all_data.get("Bidfood Stock", pd.DataFrame())
if not _bf_hist_raw.empty and "Site_Key" in _bf_hist_raw.columns and "Week_Commencing" in _bf_hist_raw.columns:
    _lod_from_bf = (
        _bf_hist_raw[_bf_hist_raw["Week_Commencing"].str.strip().str.len() > 0]
        .groupby("Site_Key")["Week_Commencing"]
        .max()
        .to_dict()
    )
if _required_sites:
    _before = len(compliance)
    if "Site_Key" in compliance.columns:
        compliance = compliance[compliance["Site_Key"].isin(_required_sites)]
    if "Site_Key" in site_summ.columns:
        site_summ  = site_summ[site_summ["Site_Key"].isin(_required_sites)]
    # Safety: filter wiped everything (or data never loaded) → show unfiltered
    if compliance.empty:
        compliance = _safe("Compliance Gap")
        if "Site_Key" in compliance.columns:
            compliance = compliance[compliance["Site_Key"].str.strip() != ""]
        if "SKU" in compliance.columns:
            compliance = compliance[compliance["SKU"].str.strip() != ""]
        if not compliance.empty and _before > 0:
            st.warning("⚠️ Required Sites filter removed all data — showing unfiltered. Check Site Key values in mapping sheet.")

if compliance.empty:
    st.error("No compliance data loaded from Google Sheets.")
    with st.expander("🔍 Debug info — expand to diagnose", expanded=True):
        _tab_info = {
            k: (f"{len(v)} rows, cols: {list(v.columns[:5])}" if isinstance(v, pd.DataFrame) and not v.empty
                else ("empty" if isinstance(v, pd.DataFrame) else str(v)))
            for k, v in _all_data.items() if k != "_load_errors"
        }
        st.json(_tab_info)
        if _all_data.get("_load_errors"):
            st.error("Sheet errors: " + " | ".join(_all_data["_load_errors"]))
        st.write(f"Required sites loaded: {len(_required_sites)}")
        # Show sample keys from each side to diagnose mismatch
        _raw_comp = _all_data.get("Compliance Gap", pd.DataFrame())
        if not _raw_comp.empty and "Site_Key" in _raw_comp.columns:
            st.write("Sample Site_Keys in compliance data:",
                     _raw_comp["Site_Key"].dropna().unique()[:8].tolist())
        if _required_sites:
            st.write("Sample required Site_Keys (mapping sheet):",
                     sorted(list(_required_sites))[:8])
    st.info("Click **🔄 Refresh Data** above. If this persists, run the pipeline first.")
    st.stop()

# ── Numeric coercion ───────────────────────────────────────────────────────────
_num_compliance = ["Required_Qty", "Ordered_Qty", "Gap",
                   "Opening_Stock_g", "Closing_Stock_g",
                   "Portion_Required", "Portion_Ordered", "Portion_Gap",
                   "Carry_Forward_Portions"]
for c in _num_compliance:
    if c in compliance.columns:
        compliance[c] = pd.to_numeric(compliance[c], errors="coerce").fillna(0)

_num_site = ["Compliance_%", "Total_SKUs", "Surplus", "Deficit", "Exact"]
for c in _num_site:
    if c in site_summ.columns:
        site_summ[c] = pd.to_numeric(site_summ[c], errors="coerce").fillna(0)

# Recompute Compliance % from Total_SKUs so existing history data is also correct
if all(c in site_summ.columns for c in ["Surplus", "Exact", "Total_SKUs"]):
    _comp = site_summ["Surplus"] + site_summ["Exact"]
    _tot  = site_summ["Total_SKUs"].replace(0, float("nan"))
    site_summ["Compliance_%"] = (_comp / _tot * 100).round(1).fillna(0)

for c in ["Total_Raw_Qty", "Total_Cost"]:
    if c in ingredient_s.columns:
        ingredient_s[c] = pd.to_numeric(ingredient_s[c], errors="coerce").fillna(0)

# ── Derive Carry_Forward_Portions from existing columns ──────────────────────
# Qty_new (g per portion) derived from Required side, fallback to Ordered side.
# This avoids "None" when Required_Qty = 0 (site ordered but has no recipe req).
if "Closing_Stock_g" in compliance.columns:
    _cls_g = pd.to_numeric(compliance["Closing_Stock_g"], errors="coerce").fillna(0)
    _qty_new = pd.Series(float("nan"), index=compliance.index)
    if all(c in compliance.columns for c in ["Required_Qty", "Portion_Required"]):
        _rq = pd.to_numeric(compliance["Required_Qty"], errors="coerce").fillna(0)
        _pr = pd.to_numeric(compliance["Portion_Required"], errors="coerce").fillna(0)
        _qty_new = (_rq / _pr).where(_pr > 0)
    if all(c in compliance.columns for c in ["Ordered_Qty", "Portion_Ordered"]):
        _oq = pd.to_numeric(compliance["Ordered_Qty"], errors="coerce").fillna(0)
        _po = pd.to_numeric(compliance["Portion_Ordered"], errors="coerce").fillna(0)
        _qty_new = _qty_new.fillna((_oq / _po).where(_po > 0))
    compliance["Carry_Forward_Portions"] = (_cls_g / _qty_new).round(1)

# ── Per-SKU compliance tolerance (applied in dashboard as pipeline fallback) ──
# If Portion_Gap >= -tolerance_portions, reclassify Deficit → Exact (Compliant).
# Carry-forward stock is already included in Portion_Gap.
_TOLERANCE_PORTIONS = {
    "34188": 1, "30110": 1, "6583":  1, "06583": 1,
    "15661": 1, "18363": 1, "25788": 1,
    "26364": 1, "17339": 1,
    "26214": 2,
    "22667": 2, "22668": 2, "26222": 2, "26227": 2,
    "26229": 2, "29053": 2, "30003": 2,
}
if ("Portion_Gap" in compliance.columns
        and "Status" in compliance.columns
        and "SKU" in compliance.columns):
    _tol = compliance["SKU"].astype(str).str.strip().map(_TOLERANCE_PORTIONS).fillna(0)
    _pg  = pd.to_numeric(compliance["Portion_Gap"], errors="coerce").fillna(0)
    # Match both "Deficit" (pipeline raw) and "Non-Compliant" (pipeline pre-remapped)
    _within_tol = (
        compliance["Status"].isin(["Deficit", "Non-Compliant"]) & (_pg >= -_tol)
    )
    compliance.loc[_within_tol, "Status"] = "Compliant"

# ── Compute Cases columns in dashboard (grams ÷ pack_g = cases) ──────────────
# Primary source: Pack_Qty column (g per case from pack-size parser).
# Fallback: Total_Ordered_Qty / Cases_Ordered.
# Strip values BEFORE the join to avoid whitespace mismatches.
if not bidfood_s.empty:
    _bf_pk = bidfood_s.copy()
    # Strip join keys so lookup matches compliance values
    _bf_pk["Site_Key"]     = _bf_pk["Site_Key"].astype(str).str.strip()
    _bf_pk["Product Code"] = _bf_pk["Product Code"].astype(str).str.strip()

    if "Pack_Qty" in _bf_pk.columns:
        _bf_pk["_pack_g"] = pd.to_numeric(_bf_pk["Pack_Qty"], errors="coerce")
    elif "Total_Ordered_Qty" in _bf_pk.columns and "Cases_Ordered" in _bf_pk.columns:
        _cases_ord = pd.to_numeric(_bf_pk["Cases_Ordered"],     errors="coerce")
        _tot_ord   = pd.to_numeric(_bf_pk["Total_Ordered_Qty"], errors="coerce")
        _bf_pk["_pack_g"] = _tot_ord / _cases_ord
    else:
        _bf_pk["_pack_g"] = float("nan")

    # Group by SKU only so ALL sites get a pack size, not just those that ordered
    _pk_map = (
        _bf_pk.dropna(subset=["_pack_g"])
        .query("_pack_g > 0")
        .groupby("Product Code")["_pack_g"]
        .median()
    )
    _pk_vals = compliance["SKU"].astype(str).str.strip().map(_pk_map)
    _valid_pk = _pk_vals.notna() & (_pk_vals > 0)
    for _raw_col, _case_col in [
        ("Required_Qty", "Cases_Required"),
        ("Ordered_Qty",  "Cases_Ordered"),
        ("Gap",          "Cases_Gap"),
    ]:
        if _raw_col in compliance.columns:
            compliance[_case_col] = (
                pd.to_numeric(compliance[_raw_col], errors="coerce") / _pk_vals
            ).round(2).where(_valid_pk)

# ── Remap Status: Surplus/Exact → "Compliant", Deficit → "Non-Compliant" ──────
if "Status" in compliance.columns:
    compliance["Status"] = compliance["Status"].map({
        "Surplus": "Compliant", "Exact": "Compliant", "Deficit": "Non-Compliant"
    }).fillna(compliance["Status"])

# ── Second tolerance pass (catches any Non-Compliant that survived the remap) ──
# Runs after Status remap so it definitively overrides with Compliant.
if ("Portion_Gap" in compliance.columns
        and "Status" in compliance.columns
        and "SKU" in compliance.columns):
    _tol2 = compliance["SKU"].astype(str).str.strip().map(_TOLERANCE_PORTIONS).fillna(0)
    _pg2  = pd.to_numeric(compliance["Portion_Gap"], errors="coerce").fillna(0)
    _has_tol = _tol2 > 0  # only apply to SKUs that have a tolerance
    _within2  = (compliance["Status"] == "Non-Compliant") & _has_tol & (_pg2 >= -_tol2)
    compliance.loc[_within2, "Status"] = "Compliant"

# ── Commission Loss (3% of shortfall value for Non-Compliant rows) ────────────
# Unit Price per case = Total_Spend_GBP / Cases_Ordered (SKU-level median from bidfood_s)
_sku_unit_price = {}
if not bidfood_s.empty and "Product Code" in bidfood_s.columns:
    _bf_up = bidfood_s.copy()
    _bf_up["Product Code"] = _bf_up["Product Code"].astype(str).str.strip()
    if "Unit_Price" in _bf_up.columns:
        # Use actual invoice unit price (passed through from engine_bidfood)
        _bf_grp2 = (
            _bf_up.dropna(subset=["Unit_Price"])
            .groupby("Product Code")["Unit_Price"]
            .median()
        )
        _sku_unit_price = _bf_grp2.to_dict()
    else:
        # Fallback: derive from Total_Spend_GBP / Cases_Ordered
        _bf_up["_cases"] = pd.to_numeric(_bf_up.get("Cases_Ordered",   pd.Series()), errors="coerce").fillna(0)
        _bf_up["_spend"] = pd.to_numeric(_bf_up.get("Total_Spend_GBP", pd.Series()), errors="coerce").fillna(0)
        _bf_grp = _bf_up.groupby("Product Code").agg(_cases=("_cases","sum"), _spend=("_spend","sum")).reset_index()
        _bf_grp["_unit_price"] = (_bf_grp["_spend"] / _bf_grp["_cases"]).where(_bf_grp["_cases"] > 0)
        _sku_unit_price = _bf_grp.set_index("Product Code")["_unit_price"].dropna().to_dict()

if ("Cases_Gap" in compliance.columns and "Status" in compliance.columns
        and "SKU" in compliance.columns):
    _nc_mask  = compliance["Status"] == "Non-Compliant"
    _c_gap    = pd.to_numeric(compliance["Cases_Gap"], errors="coerce").fillna(0)
    _up_vals  = compliance["SKU"].astype(str).str.strip().map(_sku_unit_price).fillna(0)
    compliance["Commission_Loss"] = 0.0
    compliance.loc[_nc_mask, "Commission_Loss"] = (
        _c_gap[_nc_mask].clip(upper=0).abs() * _up_vals[_nc_mask] * 0.03
    ).round(2)
else:
    compliance["Commission_Loss"] = 0.0

# ── Derived flags ──────────────────────────────────────────────────────────────
HAS_PORTIONS = ("Portion_Gap" in compliance.columns
                and pd.to_numeric(compliance["Portion_Gap"], errors="coerce").abs().sum() > 0)

# ── Last run banner ────────────────────────────────────────────────────────────
if not run_log.empty:
    last = run_log.iloc[-1]
    st.markdown(f"**Last run:** {last.get('Timestamp','–')}")

# ── LKN food SKU master list with display names ────────────────────────────────
_SKU_NAME_MAP = {
    "34188": "LKN Miller Buns",
    "30110": "Skin On Fries",
    "6583":  "LKN Crispy Hot Wings",
    "06583": "LKN Crispy Hot Wings",
    "15661": "LKN Hot & Spicy Chicken Bites",
    "18363": "LKN Southern Fried Chicken Strips",
    "25788": "LKN Coated Chicken Burger",
    "26214": "LKN Mince Beef Pucks",
    "22667": "LKN Korean BBQ Sauce",
    "22668": "LKN Deluxe BBQ Sauce",
    "26222": "LKN Elite Burger Sauce",
    "26227": "LKN Honey Buffalo Sauce",
    "26229": "LKN Truffle Mayo",
    "29053": "LKN Miso Mayo",
    "30003": "LKN Ranch Sauce",
    "26364": "LKN Chick'n Burger",
    "17339": "LKN Vegan Beef",
}
_FOOD_SKUS = set(_SKU_NAME_MAP.keys())

# Week commencing selector (shown when multiple weeks available)
_wc_col_exists = "Week_Commencing" in compliance.columns
_all_weeks = []
if _wc_col_exists:
    _all_weeks = sorted(
        [w for w in compliance["Week_Commencing"].dropna().unique() if str(w).strip()],
        reverse=True,
    )

if _wc_col_exists and len(_all_weeks) >= 1:
    sel_week = st.selectbox(
        "Week commencing", _all_weeks,
        help="Filter all views to a specific week. Run the pipeline weekly to build history."
    )
    compliance   = compliance[compliance["Week_Commencing"] == sel_week]
    if "Week_Commencing" in site_summ.columns:
        site_summ = site_summ[site_summ["Week_Commencing"] == sel_week]
    if "Week_Commencing" in bidfood_s.columns:
        bidfood_s = bidfood_s[bidfood_s["Week_Commencing"] == sel_week]

# ── Site ranking — after W/C filter so ranks are 1..N for the selected week ───
if not site_summ.empty and "Compliance_%" in site_summ.columns:
    site_summ = (site_summ
                 .sort_values("Compliance_%", ascending=False)
                 .reset_index(drop=True))
    if "Rank" in site_summ.columns:
        site_summ = site_summ.drop(columns=["Rank"])
    site_summ.insert(0, "Rank", range(1, len(site_summ) + 1))

st.divider()

# ── Tabs ───────────────────────────────────────────────────────────────────────
tab1, tab2, tab3, tab4 = st.tabs(["📊 Food Overview", "🏪 Sitewise Breakdown (Food)", "📦 Packaging Overview", "📦 Sitewise Breakdown (Packaging)"])

# ══════════════════════════════════════════════════════════════════════════════
# TAB 1 — Overview
# ══════════════════════════════════════════════════════════════════════════════
with tab1:

    # ── KPI Row (Overview only) ────────────────────────────────────────────────
    _total_sites     = site_summ.shape[0] if not site_summ.empty else 0
    _compliant_sites = int((site_summ["Compliance_%"] >= 70).sum()) if not site_summ.empty else 0
    _noncomp_sites   = _total_sites - _compliant_sites
    _avg_comp        = round(site_summ["Compliance_%"].mean(), 1) if not site_summ.empty else 0
    _bf_spend_src    = bidfood_s.copy() if not bidfood_s.empty else pd.DataFrame()
    if not _bf_spend_src.empty and _required_sites and "Site_Key" in _bf_spend_src.columns:
        _bf_spend_src = _bf_spend_src[_bf_spend_src["Site_Key"].isin(_required_sites)]
    _bidfood_spend   = (pd.to_numeric(_bf_spend_src["Total_Spend_GBP"], errors="coerce").sum()
                        if not _bf_spend_src.empty and "Total_Spend_GBP" in _bf_spend_src.columns else 0)
    _total_commission_loss = (
        pd.to_numeric(compliance.get("Commission_Loss", pd.Series()), errors="coerce").sum()
        if not compliance.empty else 0
    )
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("Sites Monitored",   _total_sites)
    k2.metric("Avg Compliance",    f"{_avg_comp:.1f}%")
    k3.metric("Compliant Sites",   _compliant_sites,
              delta=f"{_compliant_sites} of {_total_sites}", delta_color="normal")
    k4.metric("Non-Compliant",     _noncomp_sites,
              delta=f"{_noncomp_sites} need attention" if _noncomp_sites else "All clear",
              delta_color="inverse" if _noncomp_sites else "off")
    k5.metric("Bidfood Spend",     f"£{_bidfood_spend:,.0f}")
    k6.metric("Commission Loss",   f"£{_total_commission_loss:,.2f}",
              delta="3% on non-compliant shortfall", delta_color="inverse")
    st.divider()

    # ── Row 1: Donut | Bottom 10 Sites | Top 10 Sites ─────────────────────────
    c_donut, c_top, c_bot = st.columns([1, 1, 1])

    with c_donut:
        st.subheader("Site Compliance")
        if not site_summ.empty:
            n_comp    = int((site_summ["Compliance_%"] >= 70).sum())
            n_noncomp = int((site_summ["Compliance_%"] < 70).sum())
            _fig_donut = go.Figure(go.Pie(
                labels=["Compliant", "Non-Compliant"],
                values=[n_comp, n_noncomp],
                marker_colors=["#538135", "#C00000"],
                hole=0.60,
                textinfo="label+percent",
                hovertemplate="%{label}: %{value} sites<extra></extra>",
            ))
            _fig_donut.update_layout(
                height=380,
                margin=dict(t=10, b=0, l=0, r=0),
                showlegend=True,
                legend=dict(orientation="h", yanchor="bottom", y=-0.15, xanchor="center", x=0.5),
                annotations=[dict(
                    text=f"<b>{_total_sites}</b><br>Sites",
                    x=0.5, y=0.5, font_size=14, showarrow=False
                )],
            )
            st.plotly_chart(_fig_donut, use_container_width=True)
        else:
            st.info("No site data available.")

    if not site_summ.empty and "Compliance_%" in site_summ.columns:
        with c_top:
            st.subheader("🏆 Top 10 Compliant Sites")
            _top10 = (site_summ.nlargest(10, "Compliance_%")
                      .sort_values("Compliance_%", ascending=True).copy())
            _top10["label"] = [f"{x:.1f}%" for x in _top10["Compliance_%"]]
            _fig_top = px.bar(
                _top10, x="Compliance_%", y="Store_Name",
                orientation="h",
                color="Compliance_%",
                color_continuous_scale=[[0, "#92D050"], [1, "#375623"]],
                text="label",
                labels={"Compliance_%": "Compliance %", "Store_Name": ""},
            )
            _fig_top.update_traces(textposition="auto")
            _fig_top.update_layout(
                height=380,
                margin=dict(t=0, b=0, l=0, r=10),
                coloraxis_showscale=False,
                xaxis=dict(range=[0, 105], fixedrange=True),
            )
            st.plotly_chart(_fig_top, use_container_width=True)

        with c_bot:
            st.subheader("⚠️ Top 10 Non-Compliant Sites")
            _bot10 = (site_summ.nsmallest(10, "Compliance_%")
                      .sort_values("Compliance_%", ascending=False).copy())
            _bot10["label"] = [f"{x:.1f}%" for x in _bot10["Compliance_%"]]
            _fig_bot = px.bar(
                _bot10, x="Compliance_%", y="Store_Name",
                orientation="h",
                color_discrete_sequence=["#C00000"],
                text="label",
                labels={"Compliance_%": "Compliance %", "Store_Name": ""},
            )
            _fig_bot.update_traces(textposition="auto")
            _fig_bot.update_layout(
                height=380,
                margin=dict(t=0, b=0, l=0, r=10),
                xaxis=dict(range=[0, 105], fixedrange=True),
            )
            st.plotly_chart(_fig_bot, use_container_width=True)

    st.divider()

    # ── Row 2: SKU-wise compliance ─────────────────────────────────────────────
    if not compliance.empty and "Status" in compliance.columns:
        _food = compliance[compliance["SKU"].astype(str).isin(_FOOD_SKUS)].copy()
        _food["Display_Name"] = (
            _food["SKU"].astype(str).map(_SKU_NAME_MAP).fillna(_food["Ingredient"])
        )

        # Per-SKU per-site status
        _food["_nc"] = (_food["Status"] == "Non-Compliant")
        _nc_flag = (
            _food.groupby(["Display_Name", "Site_Key"])["_nc"]
            .any()
            .reset_index()
        )
        _nc_flag["Site_Status"] = _nc_flag["_nc"].map(
            {True: "Non-Compliant", False: "Compliant"}
        )
        _sku_site = _nc_flag[["Display_Name", "Site_Key", "Site_Status"]]

        def _pct_sites(label):
            _tmp = _sku_site.copy()
            _tmp["_match"] = (_tmp["Site_Status"] == label).astype(int)
            _agg = (
                _tmp.groupby("Display_Name")
                .agg(_sum=("_match", "sum"), _tot=("_match", "count"))
                .reset_index()
            )
            _agg["Pct"] = (_agg["_sum"] / _agg["_tot"] * 100).round(1)
            return _agg[["Display_Name", "Pct"]]

        _nc_grp   = _pct_sites("Non-Compliant")
        _comp_grp = _pct_sites("Compliant")
        _nc5   = _nc_grp.nlargest(5, "Pct").sort_values("Pct", ascending=True)
        _comp5 = _comp_grp.nlargest(5, "Pct").sort_values("Pct", ascending=True)

        _nc_col, _comp_col = st.columns(2)

        # ── Top 5 Non-Compliant SKUs (% of sites) ─────────────────────────────
        with _nc_col:
            st.markdown("**🔴 Top 5 Non-Compliant SKUs (% of sites)**")
            if not _nc5.empty:
                _fig_nc = px.bar(
                    _nc5, x="Pct", y="Display_Name", orientation="h",
                    color_discrete_sequence=["#C00000"],
                    text=[f"{v:.1f}%" for v in _nc5["Pct"]],
                    labels={"Pct": "Sites Non-Compliant %", "Display_Name": ""},
                )
                _fig_nc.update_traces(textposition="outside")
                _fig_nc.update_layout(
                    height=250, margin=dict(t=10, b=0, l=0, r=20),
                    xaxis=dict(range=[0, 135], fixedrange=True),
                )
                st.plotly_chart(_fig_nc, use_container_width=True)
            else:
                st.success("No non-compliant SKUs!")

        # ── Top 5 Compliant SKUs (% of sites) ─────────────────────────────────
        with _comp_col:
            st.markdown("**🟢 Top 5 Compliant SKUs (% of sites)**")
            if not _comp5.empty:
                _fig_comp = px.bar(
                    _comp5, x="Pct", y="Display_Name", orientation="h",
                    color_discrete_sequence=["#538135"],
                    text=[f"{v:.1f}%" for v in _comp5["Pct"]],
                    labels={"Pct": "Sites Compliant %", "Display_Name": ""},
                )
                _fig_comp.update_traces(textposition="outside")
                _fig_comp.update_layout(
                    height=250, margin=dict(t=10, b=0, l=0, r=20),
                    xaxis=dict(range=[0, 135], fixedrange=True),
                )
                st.plotly_chart(_fig_comp, use_container_width=True)
            else:
                st.info("No compliant SKUs found.")

    st.divider()

    # ── Full site ranking table + download ─────────────────────────────────────
    st.subheader("All Sites — Compliance Ranking")
    if not site_summ.empty:
        def _pct_color(val):
            try:
                pct = float(str(val).replace("%", ""))
                if pct >= 80:   return "color: #266F00; font-weight:700"
                elif pct >= 50: return "color: #B8860B; font-weight:700"
                else:           return "color: #C00000; font-weight:700"
            except Exception:
                return ""

        _disp = site_summ.copy()
        # Merge Surplus + Exact → Compliant SKUs
        if "Surplus" in _disp.columns and "Exact" in _disp.columns:
            _disp["Compliant SKUs"] = _disp["Surplus"] + _disp["Exact"]
        elif "Surplus" in _disp.columns:
            _disp["Compliant SKUs"] = _disp["Surplus"]
        # Join Last Order Date: prefer site mapping, fall back to Bidfood history
        if "Site_Key" in _disp.columns:
            _BAD = {"", "not found", "none", "n/a", "na"}
            def _resolve_lod(sk):
                sk = str(sk)
                v = _site_key_to_last_order.get(sk, "")
                if str(v).strip().lower() in _BAD or v is None:
                    return _lod_from_bf.get(sk, "—")
                return v
            _disp["Last Order Date (W/C)"] = _disp["Site_Key"].astype(str).map(_resolve_lod)
        # Select and rename columns for display
        _col_map = {
            "Rank":                  "Rank",
            "Store_Name":            "Store",
            "Compliant SKUs":        "Compliant SKUs",
            "Deficit":               "Non-Compliant SKUs",
            "Total_SKUs":            "Total SKUs",
            "Compliance_%":          "Compliance %",
            "Last Order Date (W/C)": "Last Order Date (W/C)",
        }
        _disp = _disp[[c for c in _col_map if c in _disp.columns]].rename(columns=_col_map)
        _int_cols = [c for c in ["Rank","Compliant SKUs","Non-Compliant SKUs","Total SKUs"] if c in _disp.columns]
        _fmt = {c: "{:.0f}" for c in _int_cols}
        if "Compliance %" in _disp.columns:
            _fmt["Compliance %"] = "{:.1f}%"
        _styled = (
            _disp.style
            .format(_fmt)
            .map(_pct_color, subset=["Compliance %"] if "Compliance %" in _disp.columns else [])
            .hide(axis="index")
        )
        st.dataframe(_styled, use_container_width=True, height=400)

        # Download — original numeric df with Rank
        st.download_button(
            "⬇️ Download Full Site Ranking (CSV)",
            data=_to_csv(site_summ),
            file_name="lkn_site_compliance_ranking.csv",
            mime="text/csv",
        )


# ══════════════════════════════════════════════════════════════════════════════
# TAB 2 — Sites detail
# ══════════════════════════════════════════════════════════════════════════════
with tab2:
    st.subheader("Site-level Compliance Detail")

    if not compliance.empty:
        _sku_col = "SKU" if "SKU" in compliance.columns else compliance.columns[2]

        # Build combined SKU — Ingredient options (one label per unique SKU using first ingredient name)
        _sku_ingr_map = (
            compliance.dropna(subset=[_sku_col, "Ingredient"])
            .astype({_sku_col: str, "Ingredient": str})
            .groupby(_sku_col)["Ingredient"]
            .first()
            .to_dict()
        )
        # Use canonical names from SKU map where available
        _sku_labels = sorted([
            f"{sku} — {_SKU_NAME_MAP.get(sku, _sku_ingr_map.get(sku, sku))}"
            for sku in _sku_ingr_map
        ])
        _label_to_sku = {lbl: lbl.split(" — ")[0] for lbl in _sku_labels}

        # Account Manager filter — built from mapping sheet
        _acct_mgr_col_exists = bool(_site_key_to_manager)
        if _acct_mgr_col_exists:
            # Map Site_Key → Account Manager for every row in compliance
            _compliance_mgr = compliance["Site_Key"].astype(str).map(_site_key_to_manager).fillna("Unassigned")
            _all_managers = sorted(_compliance_mgr.dropna().unique().tolist())
        else:
            _compliance_mgr = pd.Series(["Unassigned"] * len(compliance), index=compliance.index)
            _all_managers = []

        _frow1_cols = st.columns(4) if _acct_mgr_col_exists else st.columns(3)
        with _frow1_cols[0]:
            if _acct_mgr_col_exists:
                _sel_managers = st.multiselect(
                    "Account Manager", _all_managers,
                    placeholder="Filter by account manager…",
                    key="sites_manager_filter",
                )
            else:
                _sel_managers = []

        # Scope Store dropdown to selected manager's sites only
        if _sel_managers:
            _mgr_sites_for_store = {sk for sk, mgr in _site_key_to_manager.items() if mgr in _sel_managers}
            _stores_for_mgr = sorted(
                compliance[compliance["Site_Key"].astype(str).isin(_mgr_sites_for_store)]
                ["Store_Name"].dropna().astype(str).unique().tolist()
            )
        else:
            _stores_for_mgr = sorted(compliance["Store_Name"].dropna().astype(str).unique().tolist())

        with _frow1_cols[1 if _acct_mgr_col_exists else 0]:
            _sel_stores = st.multiselect(
                "Store", _stores_for_mgr,
                placeholder="Type store name…",
                key="sites_store_filter",
            )
        with _frow1_cols[2 if _acct_mgr_col_exists else 1]:
            _sel_status = st.selectbox(
                "Status", ["All", "Compliant", "Non-Compliant"],
                key="sites_status_filter",
            )
        with _frow1_cols[3 if _acct_mgr_col_exists else 2]:
            _sel_sku_ingr = st.multiselect(
                "SKU / Ingredient", _sku_labels,
                placeholder="Search by SKU or ingredient…",
                key="sites_sku_ingredient_filter",
            )

        _disp2 = compliance.copy()
        if _sel_managers:
            _mgr_sites = {sk for sk, mgr in _site_key_to_manager.items() if mgr in _sel_managers}
            _disp2 = _disp2[_disp2["Site_Key"].astype(str).isin(_mgr_sites)]
        if _sel_stores:
            _disp2 = _disp2[_disp2["Store_Name"].astype(str).isin(_sel_stores)]
        if _sel_status != "All":
            _disp2 = _disp2[_disp2["Status"] == _sel_status]
        if _sel_sku_ingr:
            _sel_skus = [_label_to_sku[l] for l in _sel_sku_ingr if l in _label_to_sku]
            _disp2 = _disp2[_disp2[_sku_col].astype(str).isin(_sel_skus)]

        # ── Site-level KPIs — only shown when a filter is active ──────────────
        _is_filtered = bool(_sel_managers or _sel_stores)
        if _is_filtered:
            _filtered_site_keys = _disp2["Site_Key"].astype(str).unique() if "Site_Key" in _disp2.columns else []
            _ss_filtered = (
                site_summ[site_summ["Site_Key"].astype(str).isin(_filtered_site_keys)].copy()
                if not site_summ.empty and len(_filtered_site_keys) > 0
                else pd.DataFrame()
            )
            _f_total   = _ss_filtered.shape[0]
            _f_comp    = int((_ss_filtered["Compliance_%"] >= 70).sum()) if not _ss_filtered.empty else 0
            _f_noncomp = _f_total - _f_comp
            _f_avg     = round(_ss_filtered["Compliance_%"].mean(), 1) if not _ss_filtered.empty else 0
            _f_bf = bidfood_s.copy() if not bidfood_s.empty else pd.DataFrame()
            if not _f_bf.empty and "Site_Key" in _f_bf.columns and len(_filtered_site_keys) > 0:
                _f_bf = _f_bf[_f_bf["Site_Key"].astype(str).isin(_filtered_site_keys)]
            _f_spend = (
                pd.to_numeric(_f_bf["Total_Spend_GBP"], errors="coerce").sum()
                if not _f_bf.empty and "Total_Spend_GBP" in _f_bf.columns else 0
            )
            _panel_label = (
                f"Account Manager: {', '.join(_sel_managers)}" if _sel_managers
                else "Store filter active"
            )
            st.divider()
            st.caption(f"📊 KPIs for: **{_panel_label}**")
            _f_comm_loss = 0.0
            if not compliance.empty and "Commission_Loss" in compliance.columns and len(_filtered_site_keys) > 0:
                _f_comm_df = compliance[compliance["Site_Key"].astype(str).isin(_filtered_site_keys)]
                _f_comm_loss = pd.to_numeric(_f_comm_df["Commission_Loss"], errors="coerce").sum()
            _mk1, _mk2, _mk3, _mk4, _mk5, _mk6 = st.columns(6)
            _mk1.metric("Sites",            _f_total)
            _mk2.metric("Avg Compliance",   f"{_f_avg:.1f}%")
            _mk3.metric("Compliant (≥70%)", _f_comp,
                        delta=f"{_f_comp} of {_f_total}", delta_color="normal")
            _mk4.metric("Non-Compliant",    _f_noncomp,
                        delta=f"{_f_noncomp} need attention" if _f_noncomp else "All clear",
                        delta_color="inverse" if _f_noncomp else "off")
            _mk5.metric("Bidfood Spend",    f"£{_f_spend:,.0f}")
            _mk6.metric("Commission Loss",  f"£{_f_comm_loss:,.2f}",
                        delta="3% on non-compliant shortfall", delta_color="inverse")
            st.divider()

        def _status_bg(val):
            _c = {"Compliant": "#E5F5E0", "Non-Compliant": "#FFE8E8"}
            return f"background-color: {_c.get(val, '')}"

        # ── Column visibility ──────────────────────────────────────────────────
        # _PERM_HIDDEN: never shown, not available in the toggle.
        # _HIDDEN_COLS: hidden by default but user can add them via the toggle.
        _PERM_HIDDEN = {"Site_Key", "Carry_Forward_Portions"}
        _HIDDEN_COLS = {"Required_Qty", "Req_UOM", "Ordered_Qty", "Ord_UOM", "Gap",
                        "Opening_Stock_g", "Closing_Stock_g", "Week_Commencing"}
        _COL_RENAME  = {
            "Portion_Required":       "Portions Used (Units)",
            "Portion_Ordered":        "Portions Ordered (Units)",
            "Portion_Gap":            "Ordered vs Used (Variance) (Units)",
            "Carry_Forward_Portions": "Stock Carried Forward (Units)",
            "Cases_Required":         "Portions Used (Cases)",
            "Cases_Ordered":          "Portions Ordered (Cases)",
            "Cases_Gap":              "Ordered vs Used (Variance) (Cases)",
            "Commission_Loss":        "Commission Loss (£)",
            "Status":                 "Compliance Status",
        }
        _all_possible = [c for c in
                         ["Week_Commencing", "Site_Key", "Store_Name", "SKU", "Ingredient",
                          "Required_Qty", "Req_UOM", "Ordered_Qty", "Ord_UOM",
                          "Opening_Stock_g", "Gap", "Closing_Stock_g",
                          "Portion_Required", "Cases_Required",
                          "Portion_Ordered",  "Cases_Ordered",
                          "Portion_Gap",      "Cases_Gap",
                          "Carry_Forward_Portions", "Commission_Loss", "Status"]
                         if c in _disp2.columns and c not in _PERM_HIDDEN]

        # Display names for the toggle UI (same as _COL_RENAME where applicable)
        _col_display = {c: _COL_RENAME.get(c, c) for c in _all_possible}
        _display_to_raw = {v: k for k, v in _col_display.items()}

        # Default visible = everything except the hidden set; Status (renamed) always last
        _st_display = _col_display.get("Status", "Status")
        _default_visible_display = [
            _col_display[c] for c in _all_possible
            if c not in _HIDDEN_COLS and c != "Status"
        ] + ([_st_display] if "Status" in _all_possible else [])

        # Session-state key: initialise from URL query params (survives page refresh)
        # then sanitize any stale column names after a code deploy.
        _valid_display_names = set(_col_display[c] for c in _all_possible)

        if "sites_col_toggle" not in st.session_state:
            # First render: try to restore from ?cols=... query param
            _qp_raw = st.query_params.get("cols", "")
            _from_qp = [c for c in _qp_raw.split(",") if c in _valid_display_names] if _qp_raw else []
            st.session_state["sites_col_toggle"] = _from_qp if _from_qp else _default_visible_display
        else:
            # Subsequent renders: drop any stale names (column renames between deploys)
            _clean = [d for d in st.session_state["sites_col_toggle"] if d in _valid_display_names]
            st.session_state["sites_col_toggle"] = _clean if _clean else _default_visible_display

        def _save_col_prefs():
            _sel = st.session_state.get("sites_col_toggle", [])
            if _sel:
                st.query_params["cols"] = ",".join(_sel)
            elif "cols" in st.query_params:
                del st.query_params["cols"]

        with st.expander("⚙️ Show / Hide Columns"):
            st.caption("Column choices are saved in your browser URL — they survive a page refresh.")
            _toggled_display = st.multiselect(
                "Visible columns",
                options=[_col_display[c] for c in _all_possible],
                key="sites_col_toggle",
                on_change=_save_col_prefs,
            )

        # Map back to raw column names; only keep valid names; Status always last
        _toggled_display = [d for d in _toggled_display if d in _display_to_raw]
        _show_cols_raw = [_display_to_raw[d] for d in _toggled_display if d != _st_display]
        if "Status" in [_display_to_raw.get(d) for d in _toggled_display]:
            _show_cols_raw.append("Status")
        _show_cols = _show_cols_raw or ["SKU", "Ingredient", "Status"]  # fallback

        # Commission_Loss always visible (insert before Status)
        if "Commission_Loss" in _disp2.columns and "Commission_Loss" not in _show_cols:
            _ins = _show_cols.index("Status") if "Status" in _show_cols else len(_show_cols)
            _show_cols.insert(_ins, "Commission_Loss")

        # Apply display rename
        _disp2_show = _disp2[_show_cols].rename(columns={
            k: v for k, v in _COL_RENAME.items() if k in _show_cols
        })
        _show_renamed = list(_disp2_show.columns)

        _num_cols_1dp = [c for c in
                         ["Required_Qty", "Ordered_Qty", "Gap"] if c in _show_renamed]
        # Units columns → 0 dp; Cases columns → 2 dp
        _unit_cols = [_COL_RENAME.get(c, c) for c in
                      ["Portion_Required", "Portion_Ordered", "Portion_Gap", "Carry_Forward_Portions"]]
        _case_cols = [_COL_RENAME.get(c, c) for c in
                      ["Cases_Required", "Cases_Ordered", "Cases_Gap"]]
        _num_cols_0dp = [c for c in _unit_cols if c in _show_renamed]
        _num_cols_2dp = [c for c in _case_cols if c in _show_renamed]
        _detail_fmt = {c: "{:.1f}" for c in _num_cols_1dp}
        _detail_fmt.update({c: "{:.0f}" for c in _num_cols_0dp})
        _detail_fmt.update({c: "{:.2f}" for c in _num_cols_2dp})
        if "Commission Loss (£)" in _show_renamed:
            _detail_fmt["Commission Loss (£)"] = "{:.2f}"
        _detail_styled = _disp2_show.style.format(_detail_fmt, na_rep="—")
        _status_disp = _COL_RENAME.get("Status", "Status") if "Status" in _show_cols else None
        if _status_disp and _status_disp in _disp2_show.columns:
            _detail_styled = _detail_styled.map(_status_bg, subset=[_status_disp])
        _col_help = {
            "SKU":                                    "Unique product code assigned by Bidfood for this ingredient.",
            "Ingredient":                             "Ingredient/product name as listed in the recipe or menu spec.",
            "Portions Used (Units)":                  "Number of portions consumed at this site based on sales/recipe data.",
            "Portions Ordered (Units)":               "Number of portions ordered from Bidfood for this ingredient.",
            "Ordered vs Used (Variance) (Units)":     "Ordered minus Used in portions. Positive = surplus, Negative = shortfall.",
            "Stock Carried Forward (Units)":          "Portions remaining in stock carried over from the previous period.",
            "Portions Used (Cases)":                  "Portions used expressed as cases (packs) — Units ÷ pack size.",
            "Portions Ordered (Cases)":               "Portions ordered expressed as cases (packs) — Units ÷ pack size.",
            "Ordered vs Used (Variance) (Cases)":     "Variance expressed as cases. Positive = surplus cases, Negative = shortfall cases.",
            "Commission Loss (£)":                    "3% of the shortfall value (cases short × unit price × 3%). Only applies to Non-Compliant rows.",
            "Compliance Status":                      "Compliant = ordering meets or exceeds usage. Non-Compliant = shortfall with no carried-forward stock to cover it.",
        }
        _col_config = {
            col: st.column_config.TextColumn(col, help=tip)
            for col, tip in _col_help.items()
            if col in _disp2_show.columns
        }
        st.dataframe(_detail_styled, use_container_width=True, height=520, column_config=_col_config)
        st.caption(f"{len(_disp2):,} rows shown")

        st.download_button(
            "⬇️ Download Filtered Results (CSV)",
            data=_to_csv(_disp2_show),
            file_name="lkn_compliance_detail.csv",
            mime="text/csv",
            key="sites_download",
        )

        # ── When exactly one SKU is selected, show ingredient + bidfood detail ──
        _sel_skus = [_label_to_sku[l] for l in _sel_sku_ingr if l in _label_to_sku]
        if len(_sel_skus) == 1:
            _sel_sku_single = _sel_skus[0]
            st.divider()
            st.markdown(f"#### SKU {_sel_sku_single} — Detailed Breakdown")
            _ing_sku, _bid_sku = st.columns(2)

            with _ing_sku:
                st.markdown("**Ingredient Requirements (System B)**")
                if not ingredient_s.empty and "SKU" in ingredient_s.columns:
                    _ing_f = ingredient_s[ingredient_s["SKU"].astype(str) == _sel_sku_single]
                    if not _ing_f.empty:
                        if "Total_Raw_Qty" in _ing_f.columns:
                            _ing_f = _ing_f.sort_values("Total_Raw_Qty", ascending=False)
                        st.dataframe(_ing_f, use_container_width=True, height=280)
                        st.caption(f"{len(_ing_f):,} rows")
                    else:
                        st.info("No ingredient rows for this SKU.")
                else:
                    st.info("No ingredient data loaded.")

            with _bid_sku:
                st.markdown("**Bidfood Stock Ordered (System A)**")
                if not bidfood_s.empty and "Product Code" in bidfood_s.columns:
                    _bid_f = bidfood_s[bidfood_s["Product Code"].astype(str) == _sel_sku_single]
                    if not _bid_f.empty:
                        if "Total_Ordered_Qty" in _bid_f.columns:
                            _bid_f = _bid_f.copy()
                            _bid_f["Total_Ordered_Qty"] = pd.to_numeric(
                                _bid_f["Total_Ordered_Qty"], errors="coerce")
                            _bid_f = _bid_f.sort_values("Total_Ordered_Qty", ascending=False)
                        st.dataframe(_bid_f, use_container_width=True, height=280)
                        st.caption(f"{len(_bid_f):,} rows")
                    else:
                        st.info("No Bidfood orders for this SKU.")
                else:
                    st.info("No Bidfood stock data loaded.")

# ══════════════════════════════════════════════════════════════════════════════
# TAB 3 — Packaging (Opalion)
# ══════════════════════════════════════════════════════════════════════════════
with tab3:

    pkg_comp = _safe("Packaging Compliance")
    pkg_summ = _safe("Packaging Site Summary")

    # W/C filter
    if not pkg_comp.empty and "Week_Commencing" in pkg_comp.columns and "sel_week" in dir():
        pkg_comp = pkg_comp[pkg_comp["Week_Commencing"] == sel_week]
    if not pkg_summ.empty and "Week_Commencing" in pkg_summ.columns and "sel_week" in dir():
        pkg_summ = pkg_summ[pkg_summ["Week_Commencing"] == sel_week]

    # ── Normalise old status labels from pre-rename pipeline runs ─────────────
    # Old pipeline wrote "Surplus" / "Deficit" / "Exact"; new writes "Compliant" / "Non-Compliant"
    if not pkg_comp.empty and "Status" in pkg_comp.columns:
        pkg_comp["Status"] = pkg_comp["Status"].replace(
            {"Surplus": "Compliant", "Exact": "Compliant", "Deficit": "Non-Compliant"}
        )

    # Normalise pkg_summ pivot columns (old: Surplus/Deficit/Exact, new: Compliant/Non-Compliant)
    if not pkg_summ.empty:
        if "Surplus" in pkg_summ.columns or "Deficit" in pkg_summ.columns:
            _surplus = pd.to_numeric(pkg_summ.get("Surplus", 0), errors="coerce").fillna(0)
            _exact   = pd.to_numeric(pkg_summ.get("Exact",   0), errors="coerce").fillna(0)
            _deficit = pd.to_numeric(pkg_summ.get("Deficit", 0), errors="coerce").fillna(0)
            pkg_summ["Compliant"]     = _surplus + _exact
            pkg_summ["Non-Compliant"] = _deficit
            pkg_summ = pkg_summ.drop(
                columns=[c for c in ["Surplus", "Deficit", "Exact"] if c in pkg_summ.columns]
            )
            pkg_summ["Total_Items"]  = pkg_summ["Compliant"] + pkg_summ["Non-Compliant"]
            pkg_summ["Compliance_%"] = (
                pkg_summ["Compliant"] / pkg_summ["Total_Items"].replace(0, 1) * 100
            ).round(1)

    # SKU name map (same as food compliance)
    _PKG_SKU_NAME_MAP = _SKU_NAME_MAP

    # Account Manager lookup (Site_Key → AM name)
    _pkg_am_map: dict = {}
    if not _site_mapping.empty and "Site Key" in _site_mapping.columns:
        _am_col = next((c for c in _site_mapping.columns if "account manager" in c.lower()), None)
        if _am_col:
            _pkg_am_map = (
                _site_mapping.set_index("Site Key")[_am_col]
                .replace("", pd.NA).dropna().to_dict()
            )

    if pkg_comp.empty and pkg_summ.empty:
        st.info(
            "No packaging data yet. "
            "Run the pipeline with an Opalion 'Line Item Details' file in your Drive folder "
            "to populate this tab."
        )
    else:
        # ── KPI row ───────────────────────────────────────────────────────────
        _pkg_total  = pkg_summ.shape[0] if not pkg_summ.empty else 0
        _pkg_comp_n = 0
        _pkg_avg    = 0.0
        if not pkg_summ.empty and "Compliance_%" in pkg_summ.columns:
            _pkg_comp_col = pd.to_numeric(pkg_summ["Compliance_%"], errors="coerce")
            _pkg_avg      = round(_pkg_comp_col.mean(), 1)
            _pkg_comp_n   = int((_pkg_comp_col >= 70).sum())
        _pkg_noncomp = _pkg_total - _pkg_comp_n

        pk1, pk2, pk3, pk4 = st.columns(4)
        pk1.metric("Sites Tracked",       _pkg_total)
        pk2.metric("Avg Compliance",      f"{_pkg_avg:.1f}%")
        pk3.metric("Compliant Sites",     _pkg_comp_n)
        pk4.metric("Non-Compliant Sites", _pkg_noncomp,
                   delta=f"{_pkg_noncomp} need attention" if _pkg_noncomp else "All clear",
                   delta_color="inverse" if _pkg_noncomp else "off")
        st.divider()

        # ── Charts row ────────────────────────────────────────────────────────
        ch1, ch2, ch3 = st.columns([1, 1.5, 1.5])

        with ch1:
            st.subheader("Site Compliance")
            if not pkg_summ.empty and "Compliance_%" in pkg_summ.columns:
                _n_c  = int((pd.to_numeric(pkg_summ["Compliance_%"], errors="coerce") >= 70).sum())
                _n_nc = _pkg_total - _n_c
                _fig_pkg_donut = go.Figure(go.Pie(
                    labels=["Compliant", "Non-Compliant"],
                    values=[_n_c, _n_nc],
                    marker_colors=["#538135", "#C00000"],
                    hole=0.60,
                    textinfo="label+percent",
                    hovertemplate="%{label}: %{value} sites<extra></extra>",
                ))
                _fig_pkg_donut.update_layout(
                    height=300, margin=dict(t=10, b=0, l=0, r=0),
                    showlegend=True,
                    legend=dict(orientation="h", yanchor="bottom", y=-0.15, xanchor="center", x=0.5),
                    annotations=[dict(text=f"<b>{_pkg_total}</b><br>Sites",
                                      x=0.5, y=0.5, font_size=14, showarrow=False)],
                )
                st.plotly_chart(_fig_pkg_donut, use_container_width=True)
            else:
                st.info("No site summary data.")

        with ch2:
            st.markdown("<p style='font-size:1.1rem;font-weight:600;white-space:nowrap;'>Top 5 Non-Compliant Packaging Items</p>", unsafe_allow_html=True)
            if not pkg_comp.empty and "Status" in pkg_comp.columns:
                _pkg_nc = pkg_comp[pkg_comp["Status"] == "Non-Compliant"].copy()
                if not _pkg_nc.empty and "Ingredient" in _pkg_nc.columns:
                    _pkg_nc["Gap"] = pd.to_numeric(_pkg_nc.get("Gap", 0), errors="coerce")
                    _pkg_top_nc = (
                        _pkg_nc.groupby("Ingredient")["Gap"]
                        .sum().sort_values().head(5).reset_index()
                    )
                    _fig_pkg_bar = px.bar(
                        _pkg_top_nc, x="Gap", y="Ingredient", orientation="h",
                        color_discrete_sequence=["#C00000"],
                        labels={"Gap": "Ordered vs Used (Variance)", "Ingredient": ""},
                    )
                    _fig_pkg_bar.update_layout(height=300, margin=dict(t=10, b=0, l=0, r=0))
                    st.plotly_chart(_fig_pkg_bar, use_container_width=True)
                else:
                    st.success("No non-compliant packaging items this week.")
            else:
                st.info("No packaging compliance data.")

        with ch3:
            st.markdown("<p style='font-size:1.1rem;font-weight:600;white-space:nowrap;'>Top 5 Compliant Packaging Items</p>", unsafe_allow_html=True)
            if not pkg_comp.empty and "Status" in pkg_comp.columns:
                _pkg_c = pkg_comp[pkg_comp["Status"] == "Compliant"].copy()
                if not _pkg_c.empty and "Ingredient" in _pkg_c.columns:
                    _pkg_c["Gap"] = pd.to_numeric(_pkg_c.get("Gap", 0), errors="coerce")
                    _pkg_top_c = (
                        _pkg_c.groupby("Ingredient")["Gap"]
                        .sum().sort_values(ascending=False).head(5).reset_index()
                    )
                    _fig_pkg_comp = px.bar(
                        _pkg_top_c, x="Gap", y="Ingredient", orientation="h",
                        color_discrete_sequence=["#538135"],
                        labels={"Gap": "Ordered vs Used (Variance)", "Ingredient": ""},
                    )
                    _fig_pkg_comp.update_layout(height=300, margin=dict(t=10, b=0, l=0, r=0))
                    st.plotly_chart(_fig_pkg_comp, use_container_width=True)
                else:
                    st.success("No compliant packaging items this week.")

        # ── Top 10 Compliant / Non-Compliant Sites ────────────────────────────
        if not pkg_summ.empty and "Compliance_%" in pkg_summ.columns:
            _ps = pkg_summ.copy()
            _ps["Compliance_%"] = pd.to_numeric(_ps["Compliance_%"], errors="coerce").fillna(0)
            # Resolve store names using already-available lookups
            _ps_early_store_map = {}
            if not compliance.empty and "Site_Key" in compliance.columns and "Store_Name" in compliance.columns:
                _ps_early_store_map = compliance.groupby("Site_Key")["Store_Name"].first().to_dict()
            if _site_key_to_store:
                _ps_early_store_map.update(_site_key_to_store)
            _ps_sk = next((c for c in ["Site_Key", "Store_Name"] if c in _ps.columns), None)
            if _ps_sk:
                _ps["_store"] = _ps[_ps_sk].astype(str).map(_ps_early_store_map).fillna(_ps[_ps_sk])
            else:
                _ps["_store"] = _ps.index.astype(str)

            _st10c, _st10nc = st.columns(2)
            with _st10c:
                st.subheader("🏆 Top 10 Compliant Sites (Packaging)")
                _top10_pkg = _ps.nlargest(10, "Compliance_%").sort_values("Compliance_%", ascending=True)
                _fig_t10 = px.bar(
                    _top10_pkg, x="Compliance_%", y="_store", orientation="h",
                    color="Compliance_%",
                    color_continuous_scale=[[0, "#92D050"], [1, "#375623"]],
                    text=[f"{v:.1f}%" for v in _top10_pkg["Compliance_%"]],
                    labels={"Compliance_%": "Compliance %", "_store": ""},
                )
                _fig_t10.update_traces(textposition="auto")
                _fig_t10.update_layout(height=380, margin=dict(t=0, b=0, l=0, r=10),
                                       coloraxis_showscale=False,
                                       xaxis=dict(range=[0, 105], fixedrange=True))
                st.plotly_chart(_fig_t10, use_container_width=True)

            with _st10nc:
                st.subheader("⚠️ Top 10 Non-Compliant Sites (Packaging)")
                _bot10_pkg = _ps.nsmallest(10, "Compliance_%").sort_values("Compliance_%", ascending=False)
                _fig_b10 = px.bar(
                    _bot10_pkg, x="Compliance_%", y="_store", orientation="h",
                    color_discrete_sequence=["#C00000"],
                    text=[f"{v:.1f}%" for v in _bot10_pkg["Compliance_%"]],
                    labels={"Compliance_%": "Compliance %", "_store": ""},
                )
                _fig_b10.update_traces(textposition="auto")
                _fig_b10.update_layout(height=380, margin=dict(t=0, b=0, l=0, r=10),
                                       xaxis=dict(range=[0, 105], fixedrange=True))
                st.plotly_chart(_fig_b10, use_container_width=True)

        st.divider()

        # ── Site ranking table ─────────────────────────────────────────────────
        st.subheader("Site Packaging Ranking")
        if not pkg_summ.empty:
            _pkg_disp = pkg_summ.copy()

            # Coerce known numeric columns
            for _nc in ["Compliant", "Non-Compliant", "Total_Items", "Compliance_%"]:
                if _nc in _pkg_disp.columns:
                    _pkg_disp[_nc] = pd.to_numeric(_pkg_disp[_nc], errors="coerce").fillna(0)

            # Sort descending by compliance
            if "Compliance_%" in _pkg_disp.columns:
                _pkg_disp = _pkg_disp.sort_values("Compliance_%", ascending=False).reset_index(drop=True)

            # Build Store Name from Site_Key (pkg_summ or pkg_comp) + mapping sheet
            # Priority: site_mapping lookup → food compliance Store_Name → Site_Key itself
            _combined_store_map = {}
            if not compliance.empty and "Site_Key" in compliance.columns and "Store_Name" in compliance.columns:
                _combined_store_map = compliance.groupby("Site_Key")["Store_Name"].first().to_dict()
            if _site_key_to_store:
                _combined_store_map.update(_site_key_to_store)

            # Find which column has the site identifier
            _sk_col = next((c for c in ["Site_Key", "Store_Name", "Store Name"] if c in _pkg_disp.columns), None)
            if _sk_col:
                _store_vals = _pkg_disp[_sk_col].astype(str)
                _pkg_disp["Store Name"] = _store_vals.map(_combined_store_map).fillna(_store_vals)
            else:
                # Fallback: try to pull store names from pkg_comp by matching row order
                if not pkg_comp.empty and "Site_Key" in pkg_comp.columns:
                    _pk_sites = (pkg_comp.groupby("Site_Key")
                                 .first().reset_index()["Site_Key"].tolist())
                    _pkg_disp["Store Name"] = (pd.Series(_pk_sites[:len(_pkg_disp)])
                                                .map(_combined_store_map)
                                                .fillna(pd.Series(_pk_sites[:len(_pkg_disp)])))

            # Build final display: Rank | Store Name | Compliant SKU | Non-Compliant SKU | Total_Items | Compliance_%
            _disp_cols = []
            for _c in ["Store Name", "Compliant", "Non-Compliant", "Total_Items", "Compliance_%"]:
                if _c in _pkg_disp.columns:
                    _disp_cols.append(_c)
            _pkg_disp = _pkg_disp[_disp_cols].copy()
            _pkg_disp = _pkg_disp.rename(columns={
                "Compliant":     "Compliant SKU",
                "Non-Compliant": "Non-Compliant SKU",
                "Total_Items":   "Total SKU's",
            })
            _pkg_disp.insert(0, "Rank", range(1, len(_pkg_disp) + 1))

            # Round counts to whole numbers
            for _rc in ["Compliant SKU", "Non-Compliant SKU", "Total SKU's"]:
                if _rc in _pkg_disp.columns:
                    _pkg_disp[_rc] = _pkg_disp[_rc].round(0).astype("Int64")

            def _pkg_colour(v):
                try:
                    f = float(v)
                    if f >= 90: return "background-color:#e8f5e9"
                    if f >= 70: return "background-color:#fff9c4"
                    return "background-color:#ffebee"
                except Exception:
                    return ""

            _style_fn = getattr(_pkg_disp.style, "map", getattr(_pkg_disp.style, "applymap", None))
            _pkg_styled = _style_fn(
                _pkg_colour, subset=["Compliance_%"] if "Compliance_%" in _pkg_disp.columns else []
            )
            st.dataframe(
                _pkg_styled,
                use_container_width=True,
                height=400,
                column_config={
                    "Compliance_%": st.column_config.NumberColumn("Compliance_%", format="%.1f%%")
                },
            )
            st.caption(f"{len(_pkg_disp):,} sites")
            st.download_button("⬇ Download Site Packaging Summary",
                               data=_to_csv(_pkg_disp),
                               file_name="packaging_site_summary.csv", mime="text/csv")
        else:
            st.info("No packaging site summary data.")

        # Detail is in the Packaging Detail tab (tab4)

# ══════════════════════════════════════════════════════════════════════════════
# TAB 4 — Packaging Detail (Opalion) — mirrors tab2 Bidfood Sites
# ══════════════════════════════════════════════════════════════════════════════
with tab4:
    st.subheader("Packaging Compliance Detail")

    # Reload pkg_comp for this tab (tab3 may have mutated it)
    _pd_comp = _safe("Packaging Compliance")
    _pd_summ = _safe("Packaging Site Summary")

    if not _pd_comp.empty and "Week_Commencing" in _pd_comp.columns and "sel_week" in dir():
        _pd_comp = _pd_comp[_pd_comp["Week_Commencing"] == sel_week]
    if not _pd_summ.empty and "Week_Commencing" in _pd_summ.columns and "sel_week" in dir():
        _pd_summ = _pd_summ[_pd_summ["Week_Commencing"] == sel_week]

    # Normalise old status labels
    if not _pd_comp.empty and "Status" in _pd_comp.columns:
        _pd_comp["Status"] = _pd_comp["Status"].replace(
            {"Surplus": "Compliant", "Exact": "Compliant", "Deficit": "Non-Compliant"}
        )
    if not _pd_summ.empty:
        if "Surplus" in _pd_summ.columns or "Deficit" in _pd_summ.columns:
            _s = pd.to_numeric(_pd_summ.get("Surplus", 0), errors="coerce").fillna(0)
            _e = pd.to_numeric(_pd_summ.get("Exact",   0), errors="coerce").fillna(0)
            _d = pd.to_numeric(_pd_summ.get("Deficit", 0), errors="coerce").fillna(0)
            _pd_summ["Compliant"]     = _s + _e
            _pd_summ["Non-Compliant"] = _d
            _pd_summ = _pd_summ.drop(
                columns=[c for c in ["Surplus", "Deficit", "Exact"] if c in _pd_summ.columns]
            )
            _pd_summ["Total_Items"]  = _pd_summ["Compliant"] + _pd_summ["Non-Compliant"]
            _pd_summ["Compliance_%"] = (
                _pd_summ["Compliant"] / _pd_summ["Total_Items"].replace(0, 1) * 100
            ).round(1)

    # Account Manager map (Site_Key → AM)
    _pd_am_map: dict = {}
    if not _site_mapping.empty and "Site Key" in _site_mapping.columns:
        _am_col4 = next((c for c in _site_mapping.columns if "account manager" in c.lower()), None)
        if _am_col4:
            _pd_am_map = (
                _site_mapping.set_index("Site Key")[_am_col4]
                .replace("", pd.NA).dropna().to_dict()
            )

    if _pd_comp.empty:
        st.info("No packaging data yet. Run the pipeline to populate this tab.")
    else:
        # Enrich with AM
        if _pd_am_map and "Site_Key" in _pd_comp.columns:
            _pd_comp["_AM"] = _pd_comp["Site_Key"].map(_pd_am_map).fillna("Unassigned")
        else:
            _pd_comp["_AM"] = "Unassigned"

        _all_ams = sorted(_pd_comp["_AM"].dropna().unique().tolist())

        # SKU label map — fall back to Ingredient name from data, then SKU code
        _pd_sku_ingr_map = (
            _pd_comp.dropna(subset=["SKU", "Ingredient"])
            .groupby("SKU")["Ingredient"].first().to_dict()
        ) if "Ingredient" in _pd_comp.columns else {}
        _pd_sku_labels = sorted([
            f"{sku} — {_SKU_NAME_MAP.get(sku, _pd_sku_ingr_map.get(sku, sku))}"
            for sku in _pd_comp["SKU"].dropna().unique()
        ]) if "SKU" in _pd_comp.columns else []
        _pd_label_to_sku = {lbl: lbl.split(" — ")[0] for lbl in _pd_sku_labels}

        # ── Filters ──────────────────────────────────────────────────────────
        _pdc1, _pdc2, _pdc3, _pdc4 = st.columns(4)
        with _pdc1:
            _pd_sel_am = st.multiselect(
                "Account Manager", _all_ams,
                placeholder="Filter by account manager…",
                key="pkg_detail_am_filter",
            )
        # Scope site dropdown to selected AM — show Store Names in dropdown
        if _pd_sel_am:
            _pd_am_sites = {sk for sk, am in _pd_am_map.items() if am in _pd_sel_am}
            _pd_site_keys_scope = (
                _pd_comp[_pd_comp["Site_Key"].isin(_pd_am_sites)]["Site_Key"]
                .dropna().unique().tolist()
            )
        else:
            _pd_site_keys_scope = _pd_comp["Site_Key"].dropna().unique().tolist()

        # Build store-name options and a reverse map store_name → site_key
        _pd_store_opts = sorted([
            _site_key_to_store.get(sk, sk) for sk in _pd_site_keys_scope
        ])
        _pd_store_to_key = {_site_key_to_store.get(sk, sk): sk for sk in _pd_site_keys_scope}

        with _pdc2:
            _pd_sel_stores = st.multiselect(
                "Site", _pd_store_opts,
                placeholder="Type store name…",
                key="pkg_detail_site_filter",
            )
        with _pdc3:
            _pd_sel_status = st.selectbox(
                "Status", ["All", "Non-Compliant", "Compliant"],
                key="pkg_detail_status_filter",
            )
        with _pdc4:
            _pd_sel_skus = st.multiselect(
                "SKU / Item", _pd_sku_labels,
                placeholder="Search by SKU…",
                key="pkg_detail_sku_filter",
            )

        # Apply filters
        _pd_disp = _pd_comp.copy()
        if _pd_sel_am:
            _pd_disp = _pd_disp[_pd_disp["_AM"].isin(_pd_sel_am)]
        if _pd_sel_stores:
            _pd_sel_site_keys = [_pd_store_to_key[s] for s in _pd_sel_stores if s in _pd_store_to_key]
            _pd_disp = _pd_disp[_pd_disp["Site_Key"].isin(_pd_sel_site_keys)]
        if _pd_sel_status != "All":
            _pd_disp = _pd_disp[_pd_disp["Status"] == _pd_sel_status]
        if _pd_sel_skus:
            _pd_skus_sel = [_pd_label_to_sku[l] for l in _pd_sel_skus if l in _pd_label_to_sku]
            _pd_disp = _pd_disp[_pd_disp["SKU"].isin(_pd_skus_sel)]

        # ── AM-level KPI panel (shown when AM filter active) ─────────────────
        if _pd_sel_am:
            _pd_filtered_sites = _pd_disp["Site_Key"].unique()
            _pd_ss_f = (
                _pd_summ[_pd_summ["Site_Key"].astype(str).isin(_pd_filtered_sites)].copy()
                if not _pd_summ.empty else pd.DataFrame()
            )
            _pd_f_total  = _pd_ss_f.shape[0]
            _pd_f_comp   = int(
                (pd.to_numeric(_pd_ss_f.get("Compliance_%", pd.Series()), errors="coerce") >= 70).sum()
            ) if not _pd_ss_f.empty else 0
            _pd_f_nc     = _pd_f_total - _pd_f_comp
            _pd_f_avg    = round(
                pd.to_numeric(_pd_ss_f.get("Compliance_%", pd.Series()), errors="coerce").mean(), 1
            ) if not _pd_ss_f.empty else 0.0

            st.divider()
            st.caption(f"📊 KPIs for: **Account Manager: {', '.join(_pd_sel_am)}**")
            _pk1, _pk2, _pk3, _pk4 = st.columns(4)
            _pk1.metric("Sites",              _pd_f_total)
            _pk2.metric("Avg Compliance",     f"{_pd_f_avg:.1f}%")
            _pk3.metric("Compliant (≥70%)",   _pd_f_comp,
                        delta=f"{_pd_f_comp} of {_pd_f_total}", delta_color="normal")
            _pk4.metric("Non-Compliant",      _pd_f_nc,
                        delta=f"{_pd_f_nc} need attention" if _pd_f_nc else "All clear",
                        delta_color="inverse" if _pd_f_nc else "off")
            st.divider()

        # ── Detail table ──────────────────────────────────────────────────────
        # Add Store Name + SKU Name to display data
        _pd_disp = _pd_disp.copy()
        _pd_disp["Store Name"] = (
            _pd_disp["Site_Key"].map(_site_key_to_store).fillna(_pd_disp["Site_Key"])
            if "Site_Key" in _pd_disp.columns else ""
        )
        _pd_disp["SKU Name"] = (
            _pd_disp["SKU"].map(_pd_sku_ingr_map).fillna(_pd_disp["SKU"])
            if "SKU" in _pd_disp.columns else ""
        )

        _pd_col_rename = {
            "Opening_Units":  "Opening Stock (Carry-forward)",
            "Required_Units": "Stock Consumed (Units)",
            "Ordered_Units":  "Stock Ordered (Units)",
            "Ordered_Cases":  "Ordered Cases (Packaging)",
            "Gap":            "Ordered vs Consumed (Variance)",
            "Gap_Cases":      "Ordered vs Consumed (Variance) Cases",
            "Closing_Units":  "Closing Stock",
        }
        # Show Store Name + SKU Name; exclude Opening_Units, raw Site_Key, AM, Ingredient, Product_Name
        _pd_show_raw = [c for c in [
            "Week_Commencing", "Store Name", "SKU", "SKU Name",
            "Required_Units",
            "Ordered_Units", "Ordered_Cases",
            "Gap", "Gap_Cases",
            "Status",
        ] if c in _pd_disp.columns]

        _pd_disp_show = _pd_disp[_pd_show_raw].rename(columns=_pd_col_rename).copy()

        # Coerce numeric columns to float so the formatter never sees strings
        _pd_num_display_cols = [_pd_col_rename.get(c, c) for c in
                                ["Opening_Units", "Required_Units", "Ordered_Units",
                                 "Ordered_Cases", "Gap", "Gap_Cases", "Closing_Units"]]
        for _c in _pd_num_display_cols:
            if _c in _pd_disp_show.columns:
                _pd_disp_show[_c] = pd.to_numeric(_pd_disp_show[_c], errors="coerce")

        def _pd_status_bg(val):
            return {"Compliant": "background-color:#E5F5E0",
                    "Non-Compliant": "background-color:#FFE8E8"}.get(val, "")

        _pd_styled = _pd_disp_show.style
        if "Status" in _pd_disp_show.columns:
            _pd_styled = _pd_styled.map(_pd_status_bg, subset=["Status"])

        _pd_fmt_cols = [c for c in _pd_num_display_cols if c in _pd_disp_show.columns]
        if _pd_fmt_cols:
            _pd_styled = _pd_styled.format(
                {c: lambda v: "—" if pd.isna(v) else f"{v:.2f}" for c in _pd_fmt_cols}
            )

        st.dataframe(_pd_styled, use_container_width=True, height=520, hide_index=True)
        st.caption(f"{len(_pd_disp_show):,} rows shown")
        st.download_button(
            "⬇ Download Packaging Detail (CSV)",
            data=_to_csv(_pd_disp_show),
            file_name="packaging_compliance_detail.csv",
            mime="text/csv",
            key="pkg_detail_download",
        )
