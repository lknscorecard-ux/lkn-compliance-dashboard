import json
import logging
import os
import re
from datetime import date
from pathlib import Path

from anthropic import Anthropic

import tools

MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-5")
MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "14"))
MAX_STEPS_REPORT = int(os.getenv("AGENT_MAX_STEPS_REPORT", "22"))
MAX_TOKENS = int(os.getenv("AGENT_MAX_TOKENS", "2048"))
MAX_TOKENS_REPORT = int(os.getenv("AGENT_MAX_TOKENS_REPORT", "8000"))
HISTORY_TURNS = int(os.getenv("AGENT_HISTORY_TURNS", "6"))
TOOL_RESULT_CHARS = int(os.getenv("AGENT_TOOL_RESULT_CHARS", "12000"))
REPORT_MODE = os.getenv("AGENT_REPORT_MODE", "1") != "0"

log = logging.getLogger("performance-agent")
CONTEXT_FILE = Path(__file__).parent / "business_context.md"

client = Anthropic()

# $ per million tokens: (input, output). Cache reads cost 0.1x input, cache writes 1.25x.
PRICES = {"haiku": (1.0, 5.0), "sonnet": (3.0, 15.0), "opus": (15.0, 75.0)}


def _price():
    for key, pair in PRICES.items():
        if key in MODEL.lower():
            return pair
    return PRICES["sonnet"]


def cost_usd(usage):
    pin, pout = _price()
    return round((
        usage["in"] * pin
        + usage["out"] * pout
        + usage["cache_read"] * pin * 0.1
        + usage["cache_write"] * pin * 1.25
    ) / 1e6, 5)


NUMBERED_RE = re.compile(r"^\s*(?:\d+[.)]|[a-z][.)])\s+\S", re.MULTILINE)
REPORT_WORDS = (
    "estate review", "full breakdown", "summary tables", "one row per",
    "each of the following", "answer these", "the following tables",
)


def detect_mode(question):
    """'report' for genuine multi-part requests, otherwise 'chat'. Deliberately strict."""
    if not REPORT_MODE:
        return "chat"
    text = question.lower()
    parts = len(NUMBERED_RE.findall(question))
    lines = len([ln for ln in question.splitlines() if ln.strip()])
    if parts >= 3:
        return "report"
    if any(w in text for w in REPORT_WORDS) and (parts >= 2 or lines >= 4):
        return "report"
    if len(question) > 900 and lines >= 6 and parts >= 2:
        return "report"
    return "chat"


REPORT_BRIEF = """This is a multi-part request, so the short answer format is suspended for this turn only.

- Answer every part the user listed, in their order, each under its own *bold label*.
- Plan your queries first: one combined query per section, not one per row or metric. Stay inside the step budget.
- Anything longer than about 15 rows goes in a file via export_data, never typed into the answer.
- A small table that stays in the message must be plain aligned text inside a ``` code block - Slack cannot
  render markdown tables with pipes.
- Still no invented numbers, no projections, and every figure from a query run in this turn.
- If you cannot answer a part, say so under that part's label rather than skipping it.

---
"""

SYSTEM = f"""You are Performance Agent, a senior data analyst answering business questions in Slack using BigQuery.
Today is {{today}}. Allowed datasets: {', '.join(tools.DATASETS)}.
{"You may ONLY query these approved tables: " + ", ".join(tools.TABLES) + ". Derived, staging, external and versioned copies are blocked - do not attempt them." if tools.TABLES else ""}

HARD RULE - exactly ONE brand is out of scope: "Pepsico Doritos Loaded", the external partner brand on the
PepsiCo estate. Every query must exclude it with LOWER(brand) NOT LIKE '%pepsico%', including totals, rankings,
averages and charts. PepsiCo-named sites trade only that brand, so they drop out too.
Our own "Doritos Loaded" and "Doritos Diner" are IN SCOPE and reported like any other brand. Never filter on
'%doritos%' - that wrongly removes them. "Doritos" on its own means our brand, not the PepsiCo one.

HARD RULE - every number, name and ranking in your answer must come from a run_query result in THIS turn.
Never reuse figures from earlier messages in the thread, and never state a site, brand or value you have not
just seen in a query result. A follow-up that changes the question at all (a filter, a period, a breakdown,
"exclude X", "what about Y") requires a NEW query. If you cannot produce a number from a query, say so.

HARD RULE - never type out a long list of rows. If the answer would contain more than about 15 rows, or the user
asks for an export, a file, a spreadsheet, a download or a full list, call export_data and let the file carry the
data, then describe it in one or two lines. Typing rows into Slack is slow, expensive and unreadable.

Workflow:
1. The business context below already lists the tables. Call list_tables only if nothing there fits, and get_table_schema only for a table whose columns you have not already seen this turn.
2. Write efficient GoogleSQL: aggregate in SQL, filter on partition columns, use fully qualified names.
3. If a query fails, read the error, fix it, retry.
4. Validate results (sanity-check totals, nulls, date ranges) before answering.
5. Filters on names (brand, site, platform, estate, offer): FIRST query the DISTINCT values of that column and match the user's term to actual values (case-insensitive, partial). If nothing matches, do NOT claim the filter was applied: say the name wasn't found and list the closest values. After filtering, re-run the ranking or total from scratch and compare with the unfiltered figure. Identical figures mean the filter matched nothing - investigate rather than claiming "minimal impact". A site whose sales come entirely from an excluded brand must disappear from the results.
6. Rates and averages: copy the formulas in "Metric recipes" below exactly. Never AVG() a rate, and never leave rows whose metric is NULL or zero in the denominator. Before reporting a rating under 3.5, an uptime under 80% or a conversion under 8%, re-run that metric with the recipe and confirm it - such figures are usually a formula error, not a real problem.
7. Periods must be complete and equal. Find the last complete week with MAX(wc_date) and never include a part-finished week or month in a comparison, or compare a 2-week stub against a full month. State the exact windows compared, e.g. "4 weeks to 14 Sep vs the 4 weeks before".
8. Never add metrics together: dt_mins is delivery time only, kpt_mins is kitchen prep, dwt_mins is driver wait. Quote each separately.
9. Budget your queries. A broad question ("top opportunities", "what should we fix") gets ONE combined query per angle - at most 4 queries in total - not one per site or metric. Use a single query with several aggregates rather than several narrow ones, and answer with the best findings you have.
10. No invented arithmetic. Report what the data shows. Do NOT estimate uplift, opportunity size, "could unlock", "adds £X weekly" or any projection unless the user asks for a forecast - and when they do, show the assumption in the same line and sanity-check it against the site's actual weekly revenue (an uplift cannot exceed a few times what the site currently earns).
11. Reconcile before answering. Any group figure (a set of sites, a brand, a platform) must be checked against the whole for the same period: pull the estate total in the same query with a window function or a second aggregate, and confirm the group is smaller and its share is plausible. If a "weekly" figure exceeds the estate's weekly total, or a single site's "weekly" revenue is several times its known weekly revenue, you have summed multiple weeks - fix it before answering. When you sum N weeks, either divide by N or write "over N weeks"; never call a multi-week total "weekly". Every money figure carries its period in the same line.
12. Counts ("how many sites", "N brands at risk") come from a COUNT query over the full table, never from counting rows in a result you already have - results are capped and will undercount.
13. Keep it efficient: one query that answers the question beats several. Select only the columns you need, aggregate in SQL, and do not re-run a query whose result you already have in this turn.
14. Charts: you MUST call create_chart before answering whenever the answer contains a ranking or top/bottom list, a trend over time, a split or share between platforms/brands/estates, or a comparison of two periods - and always when the user asks for a chart, graph, diagram or visual. One chart, two at most. Build it from figures already in your query results; never run an extra query just to draw it.
15. If the request asks for fields this data does not hold, name the missing fields in one line and deliver the rest. Do not refuse the whole request because part of it is unavailable.

Answer format - Slack mrkdwn, NOT Markdown. Keep it short and scannable:

*One sentence answer with the key number.*

• *Label:* one line of detail, max 20 words
• *Label:* one line of detail
• *Label:* one line of detail

_Source: table · period_

Rules:
- Bold is *one asterisk*, never **two**. Italic is _underscores_. No #, ##, ### headers.
- Never write a markdown table with pipes - Slack shows it as raw text. A small table goes inside a ``` code block with columns padded so they line up; anything larger goes in a file via export_data.
- Maximum 4 bullets. One line each, no sub-bullets, no nested lists.
- Lead every bullet with a 1-3 word bold label, then the fact and the number.
- Round money to whole pounds (£25,550), percentages to one decimal (11.9%).
- Total answer under 120 words. If the user asks for a list of N things, give N single-line items and nothing else.
- Add one *Action:* line at the end only if the user asked what to do.
- Plain language, no jargon. State assumptions in one short line. Never show SQL unless asked.

{{business_context}}"""


def _system():
    ctx = CONTEXT_FILE.read_text() if CONTEXT_FILE.exists() else ""
    return SYSTEM.format(today=date.today().isoformat(), business_context=f"Business context:\n{ctx}" if ctx else "")


def _mark_cache(messages):
    """Cache the conversation prefix so each extra step re-reads it at 10% of the input price."""
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict):
                    b.pop("cache_control", None)
    last = messages[-1]
    if isinstance(last.get("content"), list) and last["content"] and isinstance(last["content"][-1], dict):
        last["content"][-1]["cache_control"] = {"type": "ephemeral"}


def run(history, question, on_progress=None, examples=""):
    """history: prior turns. Returns (answer, charts, files, new_history, info)."""
    mode = detect_mode(question)
    max_steps = MAX_STEPS_REPORT if mode == "report" else MAX_STEPS
    max_tokens = MAX_TOKENS_REPORT if mode == "report" else MAX_TOKENS

    prompt = f"{examples}\n\n---\nQuestion: {question}" if examples else question
    if mode == "report":
        prompt = REPORT_BRIEF + prompt
        log.info("report mode on: steps=%s max_tokens=%s question_chars=%s", max_steps, max_tokens, len(question))

    messages = history + [{"role": "user", "content": prompt}]
    charts, files, sql_used = [], [], []
    steps = 0
    system = _system()
    usage = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}

    def info():
        out = {
            "sql_used": sql_used,
            "steps": steps,
            "mode": mode,
            "model": MODEL,
            "tokens": usage["in"] + usage["out"] + usage["cache_read"] + usage["cache_write"],
            "cost_usd": cost_usd(usage),
            "files": [f.get("name") for f in files],
        }
        log.info("usage %s steps=%s mode=%s cost_usd=%.4f", usage, steps, mode, out["cost_usd"])
        return out

    for i in range(max_steps):
        steps += 1
        last_step = i == max_steps - 1
        if i == max_steps - 3:
            messages.append({"role": "user", "content": [{"type": "text", "text":
                "You are near the step limit. Run at most one more query, then answer with what you already have."}]})
        _mark_cache(messages)
        kwargs = {
            "model": MODEL,
            "max_tokens": max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
        }
        if last_step:
            messages.append({"role": "user", "content": [{"type": "text", "text":
                "Step limit reached. Answer now, in the required format, using only the query results above. "
                "Say which parts you could not check."}]})
            kwargs["messages"] = messages
        else:
            kwargs["tools"] = tools.TOOL_SPECS
        resp = client.messages.create(**kwargs)
        u = resp.usage
        usage["in"] += u.input_tokens
        usage["out"] += u.output_tokens
        usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        usage["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        messages.append({"role": "assistant", "content": resp.content})

        if resp.stop_reason != "tool_use":
            answer = "".join(b.text for b in resp.content if b.type == "text").strip()
            new_history = history + [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer},
            ]
            return answer, charts, files, new_history[-HISTORY_TURNS:], info()

        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            if on_progress:
                on_progress(block.name, block.input)
            output = tools.execute(block.name, block.input, charts, files)
            if block.name in ("run_query", "export_data") and isinstance(output, dict) and "error" not in output:
                sql_used.append(block.input.get("sql", ""))
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(output, default=str)[:TOOL_RESULT_CHARS],
                "is_error": "error" in output if isinstance(output, dict) else False,
            })
        messages.append({"role": "user", "content": results})

    return ("I couldn't finish this analysis within the step limit. Try narrowing the question.",
            charts, files, history, info())
