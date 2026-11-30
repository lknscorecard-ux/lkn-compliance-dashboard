import csv
import datetime as _dt
import os
import re
import uuid

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker
import google.auth

try:
    from tools_compliance import COMPLIANCE_TOOL_SPECS, execute_compliance
    _COMPLIANCE_ENABLED = True
except ImportError:
    COMPLIANCE_TOOL_SPECS = []
    _COMPLIANCE_ENABLED = False
from google.cloud import bigquery

BILLING_PROJECT = os.environ["BQ_BILLING_PROJECT"]
DATASETS = [d.strip() for d in os.environ["BQ_DATASETS"].split(",") if d.strip()]
MAX_BYTES = int(os.getenv("BQ_MAX_BYTES_BILLED", str(5 * 1024**3)))
MAX_ROWS = int(os.getenv("BQ_MAX_ROWS", "60"))
EXPORT_MAX_ROWS = int(os.getenv("BQ_EXPORT_MAX_ROWS", "50000"))
EXPORT_MAX_BYTES = int(os.getenv("BQ_EXPORT_MAX_BYTES_BILLED", str(20 * 1024**3)))
TABLES = [x.strip() for x in os.getenv("BQ_TABLES", "").split(",") if x.strip()]
CHART_DIR = os.getenv("CHART_DIR", "/tmp/charts")
EXPORT_DIR = os.getenv("EXPORT_DIR", "/tmp/exports")

_creds, _ = google.auth.default(scopes=[
    "https://www.googleapis.com/auth/bigquery",
    "https://www.googleapis.com/auth/drive.readonly",
])
bq = bigquery.Client(project=BILLING_PROJECT, credentials=_creds)

TOOL_SPECS = [
    {
        "name": "list_tables",
        "description": "List allowed datasets (project.dataset) and their tables.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_table_schema",
        "description": "Get columns, types, descriptions, row count and partitioning for a table.",
        "input_schema": {
            "type": "object",
            "properties": {"table": {"type": "string", "description": "project.dataset.table"}},
            "required": ["table"],
        },
    },
    {
        "name": "run_query",
        "description": (
            "Run a read-only GoogleSQL SELECT query. Always use backticked fully qualified "
            "`project.dataset.table` names, aggregate in SQL, and filter by date. "
            "A single query cannot mix EU and US datasets. "
            f"Returns at most {MAX_ROWS} rows."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
    },
    {
        "name": "export_data",
        "description": (
            "Run a SELECT query and attach the FULL result to the Slack reply as a CSV or Excel file. "
            "Use this whenever the user asks for an export, a file, a spreadsheet, a download, a full list, "
            "or whenever the answer would otherwise contain more than about 15 rows. "
            "The rows go straight into the file - you never see them and must not try to list them in your "
            "answer. Write one query that produces the exact columns the user asked for, with readable "
            "column aliases. You will get back the column names, the row count and the first 3 rows so you "
            "can sanity-check the result and describe it in one or two lines. "
            f"Up to {EXPORT_MAX_ROWS:,} rows per file."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "The SELECT query whose full result goes into the file."},
                "filename": {"type": "string", "description": "Short descriptive name, no extension, e.g. estate_review_13wk"},
                "format": {"type": "string", "enum": ["csv", "xlsx"], "description": "Default csv. Use xlsx only if the user asked for Excel."},
                "title": {"type": "string", "description": "One-line description shown with the file in Slack."},
            },
            "required": ["sql", "filename"],
        },
    },
    {
        "name": "create_chart",
        "description": "Render a chart image that will be posted to Slack with the answer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "chart_type": {"type": "string", "enum": ["line", "bar", "barh", "pie", "scatter"]},
                "title": {"type": "string"},
                "x_label": {"type": "string"},
                "y_label": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}, "description": "X values / categories"},
                "series": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "values": {"type": "array", "items": {"type": "number"}},
                        },
                        "required": ["name", "values"],
                    },
                },
            },
            "required": ["chart_type", "title", "labels", "series"],
        },
    },
]


# Merge compliance tools if available
if _COMPLIANCE_ENABLED:
    TOOL_SPECS = TOOL_SPECS + COMPLIANCE_TOOL_SPECS

PALETTE = ["#2563eb", "#f59e0b", "#10b981", "#ef4444", "#8b5cf6", "#0891b2", "#db2777", "#65a30d"]


def _allowed(project, dataset):
    return f"{project}.{dataset}" in DATASETS


TABLE_REF_RE = re.compile(r"`?([A-Za-z0-9_-]+)`?\.`?([A-Za-z0-9_]+)`?\.`?([A-Za-z0-9_]+)`?|`([A-Za-z0-9_-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+)`")


def _allowed_table(ref):
    return not TABLES or ref in TABLES


def _tables_in_sql(sql):
    """Fully qualified table names written in the SQL (views are not expanded)."""
    found = set()
    for m in TABLE_REF_RE.finditer(sql):
        ref = m.group(4) or f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
        ref = ref.replace("`", "")
        if "INFORMATION_SCHEMA" in ref.upper():
            continue
        found.add(ref)
    return found


def list_tables(_):
    if TABLES:
        return {"approved_tables": TABLES, "note": "Only these tables may be queried."}
    out = {}
    for ref in DATASETS:
        out[ref] = [f"{t.table_id} ({t.table_type})" for t in bq.list_tables(ref)]
    return out


def get_table_schema(args):
    ref = args["table"].replace("`", "").replace(":", ".")
    parts = ref.split(".")
    if len(parts) != 3 or not _allowed(parts[0], parts[1]):
        return {"error": f"Use project.dataset.table from an allowed dataset: {DATASETS}"}
    if not _allowed_table(ref):
        return {"error": f"Table not approved. Use one of: {TABLES}"}
    t = bq.get_table(ref)

    def fields(schema, prefix=""):
        cols = []
        for f in schema:
            cols.append({"name": prefix + f.name, "type": f.field_type, "description": f.description})
            if f.field_type in ("RECORD", "STRUCT"):
                cols += fields(f.fields, prefix + f.name + ".")
        return cols

    return {
        "table": ref,
        "type": t.table_type,
        "location": t.location,
        "description": t.description,
        "rows": t.num_rows,
        "partitioning": t.time_partitioning.field if t.time_partitioning else None,
        "columns": fields(t.schema),
    }


def _plain(v):
    return v if isinstance(v, (int, float, str, bool, type(None))) else str(v)


def _validate(sql, byte_cap):
    """Shared guardrails. Returns (dry_run_job, None) or (None, error dict)."""
    dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False))
    if dry.statement_type != "SELECT":
        return None, {"error": "Only SELECT queries are allowed."}
    written = _tables_in_sql(sql)
    blocked = {".".join(u.split(".")[:2]) for u in written} - set(DATASETS)
    if blocked:
        return None, {"error": f"Datasets not allowed: {sorted(blocked)}"}
    if TABLES:
        off_list = sorted(u for u in written if u not in TABLES)
        if off_list:
            return None, {"error": f"These tables are not approved: {off_list}. Approved tables: {TABLES}"}
    if dry.total_bytes_processed and dry.total_bytes_processed > byte_cap:
        return None, {"error": f"Query would scan {dry.total_bytes_processed / 1024**3:.1f} GB (limit {byte_cap / 1024**3:.1f} GB). Add filters or aggregate."}
    return dry, None


def run_query(args):
    sql = args["sql"]
    dry, err = _validate(sql, MAX_BYTES)
    if err:
        return err
    job = bq.query(
        sql,
        location=dry.location,
        job_config=bigquery.QueryJobConfig(maximum_bytes_billed=MAX_BYTES, labels={"agent": "performance-agent"}),
    )
    result = job.result(timeout=120)
    rows = []
    for i, row in enumerate(result):
        if i >= MAX_ROWS:
            break
        rows.append({k: _plain(v) for k, v in row.items()})
    return {"total_rows": result.total_rows, "returned_rows": len(rows), "rows": rows}


def _safe_name(name):
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "export").strip())[:60].strip("_")
    return cleaned or "export"


def _cell(v):
    if isinstance(v, (_dt.date, _dt.datetime)):
        return v.isoformat()
    if v is None or isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def export_data(args, files):
    """Run a query and write the whole result to a file for Slack. Rows never enter the model."""
    sql = args["sql"]
    fmt = (args.get("format") or "csv").lower()
    if fmt not in ("csv", "xlsx"):
        fmt = "csv"
    dry, err = _validate(sql, EXPORT_MAX_BYTES)
    if err:
        return err

    job = bq.query(
        sql,
        location=dry.location,
        job_config=bigquery.QueryJobConfig(maximum_bytes_billed=EXPORT_MAX_BYTES, labels={"agent": "performance-agent", "mode": "export"}),
    )
    result = job.result(timeout=300)
    columns = [f.name for f in result.schema]
    if not columns:
        return {"error": "The query returned no columns."}

    os.makedirs(EXPORT_DIR, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d")
    base = f"{_safe_name(args.get('filename'))}_{stamp}.{fmt}"
    path = os.path.join(EXPORT_DIR, f"{uuid.uuid4().hex[:8]}_{base}")

    preview, written = [], 0
    if fmt == "csv":
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow(columns)
            for row in result:
                if written >= EXPORT_MAX_ROWS:
                    break
                values = [_cell(row[c]) for c in columns]
                writer.writerow(values)
                if written < 3:
                    preview.append(dict(zip(columns, values)))
                written += 1
    else:
        from openpyxl import Workbook

        wb = Workbook(write_only=True)
        ws = wb.create_sheet("data")
        ws.append(columns)
        for row in result:
            if written >= EXPORT_MAX_ROWS:
                break
            values = [_cell(row[c]) for c in columns]
            ws.append(values)
            if written < 3:
                preview.append(dict(zip(columns, values)))
            written += 1
        wb.save(path)

    if written == 0:
        os.remove(path)
        return {"error": "The query returned no rows, so no file was created. Check the filters and period."}

    files.append({"path": path, "title": args.get("title") or base, "name": base})
    return {
        "status": "file attached to the reply",
        "file": base,
        "format": fmt,
        "rows_in_file": written,
        "total_rows_matched": result.total_rows,
        "truncated": result.total_rows > written,
        "columns": columns,
        "first_rows": preview,
        "note": "The full data is in the attached file. Do NOT list the rows in your answer - describe the file in one or two lines.",
    }


def create_chart(args, charts):
    os.makedirs(CHART_DIR, exist_ok=True)
    labels = [str(x) for x in args["labels"]]
    series = args["series"]
    kind = args["chart_type"]

    fig, ax = plt.subplots(figsize=(10, 5.5), dpi=150)
    if kind == "pie":
        s = series[0]
        ax.pie(s["values"], labels=labels, autopct="%1.1f%%", colors=PALETTE, startangle=90, wedgeprops={"linewidth": 1, "edgecolor": "white"})
        ax.axis("equal")
    else:
        n = len(series)
        width = 0.8 / max(n, 1)
        idx = list(range(len(labels)))
        for i, s in enumerate(series):
            color = PALETTE[i % len(PALETTE)]
            if kind == "line":
                ax.plot(labels, s["values"], marker="o", markersize=3, linewidth=2, label=s["name"], color=color)
            elif kind == "scatter":
                ax.scatter(labels, s["values"], label=s["name"], color=color)
            elif kind == "bar":
                ax.bar([x + (i - (n - 1) / 2) * width for x in idx], s["values"], width, label=s["name"], color=color)
            elif kind == "barh":
                ax.barh([x + (i - (n - 1) / 2) * width for x in idx], s["values"], width, label=s["name"], color=color)
        if kind == "bar":
            ax.set_xticks(idx, labels)
        if kind == "barh":
            ax.set_yticks(idx, labels)
            ax.invert_yaxis()
        ax.set_xlabel(args.get("x_label", ""))
        ax.set_ylabel(args.get("y_label", ""))
        ax.grid(axis="y" if kind != "barh" else "x", alpha=0.25)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        if n > 1:
            ax.legend(frameon=False)
        if kind != "barh" and len(labels) > 6:
            plt.setp(ax.get_xticklabels(), rotation=45, ha="right")
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}" if abs(v) >= 100 or v == 0 else f"{v:,.2f}"))
    ax.set_title(args["title"], fontsize=13, fontweight="bold", loc="left")
    fig.tight_layout()
    path = os.path.join(CHART_DIR, f"{uuid.uuid4().hex}.png")
    fig.savefig(path)
    plt.close(fig)
    charts.append({"path": path, "title": args["title"]})
    return {"status": "chart created", "title": args["title"]}


def execute(name, args, charts, files=None):
    try:
        if name == "list_tables":
            return list_tables(args)
        if name == "get_table_schema":
            return get_table_schema(args)
        if name == "run_query":
            return run_query(args)
        if name == "export_data":
            return export_data(args, files if files is not None else [])
        if name == "create_chart":
            return create_chart(args, charts)
        if _COMPLIANCE_ENABLED and name in {s["name"] for s in COMPLIANCE_TOOL_SPECS}:
            return execute_compliance(name, args)
        return {"error": f"Unknown tool {name}"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
