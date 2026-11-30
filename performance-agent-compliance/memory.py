"""Question memory: reuse past SQL for similar questions and cache repeats.

Stores every answered question in one BigQuery table in your own project.
Disabled unless MEMORY_TABLE is set (project.dataset.table).
"""

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import tools

log = logging.getLogger("performance-agent")

MEMORY_TABLE = os.getenv("MEMORY_TABLE", "").strip()
CACHE_HOURS = float(os.getenv("MEMORY_CACHE_HOURS", "6"))
EXAMPLES = int(os.getenv("MEMORY_EXAMPLES", "3"))
RECENT_LIMIT = int(os.getenv("MEMORY_RECENT_LIMIT", "300"))
REFRESH_SECONDS = 600
MIN_SCORE = float(os.getenv("MEMORY_MIN_SCORE", "0.3"))

STOPWORDS = {
    "the", "a", "an", "of", "for", "and", "or", "to", "in", "on", "by", "is", "are", "was", "were",
    "me", "my", "our", "us", "we", "you", "what", "which", "who", "how", "show", "give", "tell",
    "please", "can", "could", "with", "from", "that", "this", "it", "its", "be", "do", "does",
}

_lock = threading.Lock()
_rows = []
_loaded_at = 0.0


def enabled():
    return bool(MEMORY_TABLE)


def _words(text):
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in STOPWORDS and len(w) > 1}


def _score(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _load(force=False):
    global _rows, _loaded_at
    with _lock:
        if not force and _rows and time.time() - _loaded_at < REFRESH_SECONDS:
            return _rows
    try:
        sql = f"""
        SELECT question, sql_used, answer, created_at
        FROM `{MEMORY_TABLE}`
        WHERE created_at > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 90 DAY)
        ORDER BY created_at DESC LIMIT {RECENT_LIMIT}
        """
        rows = [
            {"question": r["question"], "sql_used": list(r["sql_used"] or []), "answer": r["answer"], "created_at": r["created_at"]}
            for r in tools.bq.query(sql).result(timeout=60)
        ]
    except Exception as e:
        log.warning("memory load failed: %s", e)
        rows = []
    with _lock:
        _rows, _loaded_at = rows, time.time()
    return rows


def cached_answer(question):
    """Identical question answered recently -> reuse the answer, no model call."""
    if not enabled() or CACHE_HOURS <= 0:
        return None
    key = _words(question)
    now = datetime.now(timezone.utc)
    for row in _load():
        age_hours = (now - row["created_at"]).total_seconds() / 3600
        if age_hours <= CACHE_HOURS and _words(row["question"]) == key and row["answer"]:
            log.info("memory cache hit (%.1fh old)", age_hours)
            return row["answer"]
    return None


def examples_for(question):
    """Up to EXAMPLES past questions with the SQL that answered them."""
    if not enabled():
        return ""
    key = _words(question)
    scored = []
    for row in _load():
        if not row["sql_used"]:
            continue
        s = _score(key, _words(row["question"]))
        if s >= MIN_SCORE:
            scored.append((s, row))
    scored.sort(key=lambda x: (-x[0], x[1]["created_at"]))
    picked, seen = [], set()
    for _, row in scored:
        q = row["question"].strip().lower()
        if q in seen:
            continue
        seen.add(q)
        picked.append(row)
        if len(picked) >= EXAMPLES:
            break
    if not picked:
        return ""
    blocks = []
    for row in picked:
        sqls = "\n".join(row["sql_used"][:2])
        blocks.append(f'Question: {row["question"]}\nSQL that answered it:\n{sqls}')
    return (
        "Previously answered similar questions and the SQL used. Reuse the table choices, joins and "
        "date logic where they fit; adapt filters to the current question. Do not copy their numbers.\n\n"
        + "\n\n".join(blocks)
    )


def save(question, sql_used, answer, meta=None):
    if not enabled() or not answer:
        return
    meta = meta or {}
    row = {
        "question": question[:2000],
        "sql_used": [s[:4000] for s in (sql_used or [])][:5],
        "answer": answer[:4000],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "slack_user": meta.get("user"),
        "slack_channel": meta.get("channel"),
        "steps": meta.get("steps"),
        "tokens": meta.get("tokens"),
        "cost_usd": meta.get("cost_usd"),
        "mode": meta.get("mode"),
        "model": meta.get("model"),
        "files": [f for f in (meta.get("files") or []) if f][:5],
    }
    try:
        errors = tools.bq.insert_rows_json(MEMORY_TABLE, [row])
        if errors:
            log.warning("memory insert errors: %s", errors)
            # Older table without the new columns: retry with the original shape.
            if any("no such field" in str(e).lower() for e in errors):
                for key in ("cost_usd", "mode", "model", "files"):
                    row.pop(key, None)
                errors = tools.bq.insert_rows_json(MEMORY_TABLE, [row])
        else:
            with _lock:
                _rows.insert(0, {"question": row["question"], "sql_used": row["sql_used"],
                                 "answer": row["answer"], "created_at": datetime.now(timezone.utc)})
    except Exception as e:
        log.warning("memory save failed: %s", e)
