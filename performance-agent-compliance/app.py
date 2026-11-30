import logging
import os
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, request
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier

import agent
import memory

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("performance-agent")

flask_app = Flask(__name__)
slack = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
verifier = SignatureVerifier(os.environ["SLACK_SIGNING_SECRET"])
ALLOWED_CHANNELS = {c.strip() for c in os.getenv("SLACK_ALLOWED_CHANNELS", "").split(",") if c.strip()}
pool = ThreadPoolExecutor(max_workers=int(os.getenv("WORKERS", "4")))

lock = threading.Lock()
threads = OrderedDict()
seen = OrderedDict()
MAX_THREADS = 500
MAX_SEEN = 2000

BOT_ID = None
CHART_WORDS = ("chart", "graph", "diagram", "plot", "visual", "trend")

BLOCK_LIMIT = 2800
FIRST_MSG_CHARS = int(os.getenv("SLACK_FIRST_MSG_CHARS", "9000"))
MSG_CHARS = int(os.getenv("SLACK_MSG_CHARS", "2500"))
HISTORY_MSGS = int(os.getenv("SLACK_HISTORY_MSGS", "6"))


def bot_id():
    global BOT_ID
    if BOT_ID is None:
        try:
            BOT_ID = slack.auth_test()["user_id"]
        except Exception as e:
            log.warning("auth_test failed: %s", e)
    return BOT_ID


def thread_history(channel, thread_ts, limit=8):
    """Rebuild conversation history from the Slack thread (survives server restarts).

    The opening message of a thread is kept in full: it usually carries the brief that
    every follow-up depends on. Later messages are capped.
    """
    try:
        res = slack.conversations_replies(channel=channel, ts=thread_ts, limit=limit)
    except Exception as e:
        log.warning("conversations_replies failed: %s", e)
        return [], False
    me = bot_id()
    history, bot_present = [], False
    for idx, m in enumerate(res.get("messages", [])[:-1]):
        text = clean(m.get("text"))
        if not text or text.startswith(":hourglass_flowing_sand:"):
            continue
        cap = FIRST_MSG_CHARS if idx == 0 else MSG_CHARS
        if m.get("bot_id") or m.get("user") == me:
            bot_present = True
            history.append({"role": "assistant", "content": text[:MSG_CHARS]})
        else:
            history.append({"role": "user", "content": text[:cap]})
    merged = []
    for msg in history:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"] = f'{merged[-1]["content"]}\n{msg["content"]}'[: FIRST_MSG_CHARS + MSG_CHARS]
        else:
            merged.append(msg)
    if merged and merged[0]["role"] == "assistant":
        merged = merged[1:]
    return merged[-HISTORY_MSGS:], bot_present


STATUS = {
    "list_tables": "Looking up available tables",
    "get_table_schema": "Reading table structure",
    "run_query": "Querying BigQuery",
    "export_data": "Building your file",
    "create_chart": "Building chart",
}

SEP_RE = re.compile(r"^\s*\|?[\s:|-]*-{2,}[\s:|-]*\|?\s*$")


def _split_row(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def tables_to_code(text):
    """Slack cannot render markdown tables. Redraw them aligned inside a code block."""
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        row = lines[i].strip()
        if (
            row.startswith("|")
            and row.endswith("|")
            and i + 1 < len(lines)
            and "|" in lines[i + 1]
            and SEP_RE.match(lines[i + 1])
        ):
            rows, j = [_split_row(lines[i])], i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(_split_row(lines[j]))
                j += 1
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            sizes = [max(len(r[c]) for r in rows) for c in range(width)]
            rendered = ["  ".join(v.ljust(sizes[c]) for c, v in enumerate(r)).rstrip() for r in rows]
            rendered.insert(1, "  ".join("-" * s for s in sizes))
            out.append("```\n" + "\n".join(rendered) + "\n```")
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def to_mrkdwn(text):
    """Convert Markdown the model may emit into Slack mrkdwn. Code blocks pass through untouched."""
    text = tables_to_code(text)
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"*\1*", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.+?)__", r"_\1_", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", text)
    lines, fenced = [], False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced
            lines.append(line.strip())
            continue
        if fenced:
            lines.append(line)
            continue
        stripped = line.strip()
        header = re.match(r"^#{1,6}\s+(.*)$", stripped)
        if header:
            lines.append(f"*{header.group(1).strip().strip('*').rstrip(':')}*")
            continue
        bullet = re.match(r"^\s*([-*+])\s+(.*)$", line)
        if bullet:
            indent = "    " if len(line) - len(line.lstrip()) >= 2 else ""
            lines.append(f"{indent}• {bullet.group(2).strip()}")
            continue
        lines.append(stripped)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _fit(piece, limit=BLOCK_LIMIT):
    """Break one piece of text into parts that each fit inside a Slack section block.

    Splits on line boundaries, hard-slices any single line that is still too long, and
    reopens a code fence when a fenced block has to span more than one part.
    """
    if len(piece) <= limit:
        return [piece] if piece.strip() else []

    room = limit - 10
    lines = []
    for line in piece.split("\n"):
        while len(line) > room:
            lines.append(line[:room])
            line = line[room:]
        lines.append(line)

    parts, current, length, fenced = [], [], 0, False

    def flush():
        nonlocal current, length
        if current:
            body = "\n".join(current)
            if fenced:
                body += "\n```"
            parts.append(body)
        current = ["```"] if fenced else []
        length = 4 if fenced else 0

    for line in lines:
        if current and length + len(line) + 1 > limit:
            flush()
        current.append(line)
        length += len(line) + 1
        if line.strip().startswith("```"):
            fenced = not fenced
    if current:
        parts.append("\n".join(current) + ("\n```" if fenced else ""))
    return [p for p in parts if p.strip()]


def to_blocks(text):
    """Split an answer into Slack blocks: body sections plus a context footer for the source line."""
    body, footer = text, None
    match = re.search(r"\n(_?Source:.*)$", text, re.IGNORECASE | re.DOTALL)
    if match:
        body = text[: match.start()].strip()
        footer = match.group(1).strip().strip("_")

    pieces = []
    for para in body.split("\n\n"):
        pieces.extend(_fit(para))

    blocks, chunk = [], ""
    for piece in pieces:
        if chunk and len(chunk) + len(piece) + 2 > BLOCK_LIMIT:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk.strip()}})
            chunk = ""
        chunk += piece + "\n\n"
    if chunk.strip():
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk.strip()}})
    if footer:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer[:2900]}]})
    return blocks[:48]


def post(channel, ts, text):
    """Replace the status message with the answer. Never let formatting lose the answer."""
    try:
        slack.chat_update(channel=channel, ts=ts, text=text[:2900], blocks=to_blocks(text))
    except Exception as e:
        log.warning("blocks rejected (%s); falling back to plain text", e)
        parts = _fit(text, 2900) or [text[:2900]]
        slack.chat_update(channel=channel, ts=ts, text=parts[0], blocks=[])
        for extra in parts[1:]:
            slack.chat_postMessage(channel=channel, thread_ts=ts, text=extra)


def _remember(store, key, value, cap):
    with lock:
        store[key] = value
        store.move_to_end(key)
        while len(store) > cap:
            store.popitem(last=False)


def _is_duplicate(event_id):
    if not event_id:
        return False
    with lock:
        if event_id in seen:
            return True
    _remember(seen, event_id, True, MAX_SEEN)
    return False


def handle(channel, thread_ts, text, user=None):
    key = f"{channel}:{thread_ts}"
    with lock:
        history = list(threads.get(key, []))
    if not history:
        history, _ = thread_history(channel, thread_ts)
    status = slack.chat_postMessage(channel=channel, thread_ts=thread_ts, text=":hourglass_flowing_sand: Analyzing your question...")

    if not history and not any(w in text.lower() for w in CHART_WORDS):
        cached = memory.cached_answer(text)
        if cached:
            post(channel, status["ts"], to_mrkdwn(cached))
            return

    def progress(name, _):
        try:
            slack.chat_update(channel=channel, ts=status["ts"], text=f":hourglass_flowing_sand: {STATUS.get(name, name)}...")
        except Exception:
            pass

    try:
        examples = memory.examples_for(text) if not history else ""
        answer, charts, files, new_history, info = agent.run(history, text, progress, examples)
        _remember(threads, key, new_history, MAX_THREADS)
        memory.save(text, info.get("sql_used"), answer, {
            "user": user,
            "channel": channel,
            "steps": info.get("steps"),
            "tokens": info.get("tokens"),
            "cost_usd": info.get("cost_usd"),
            "mode": info.get("mode"),
            "model": info.get("model"),
            "files": info.get("files"),
        })
        post(channel, status["ts"], to_mrkdwn(answer) if answer else "No answer produced.")
        for f in files:
            try:
                slack.files_upload_v2(channel=channel, thread_ts=thread_ts,
                                      file=f["path"], filename=f.get("name"), title=f["title"])
            except Exception as e:
                log.warning("file upload failed: %s", e)
                slack.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                       text=f":warning: Couldn't attach `{f.get('name')}`: `{e}`")
            finally:
                try:
                    os.remove(f["path"])
                except OSError:
                    pass
        for c in charts:
            try:
                slack.files_upload_v2(channel=channel, thread_ts=thread_ts, file=c["path"], title=c["title"])
            finally:
                try:
                    os.remove(c["path"])
                except OSError:
                    pass
    except Exception as e:
        log.exception("Agent failed")
        slack.chat_update(channel=channel, ts=status["ts"], text=f":warning: Something went wrong: `{e}`")


def clean(text):
    return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()


def dispatch(event):
    etype = event.get("type")
    if event.get("bot_id") or event.get("subtype"):
        return
    if ALLOWED_CHANNELS and event.get("channel") not in ALLOWED_CHANNELS:
        return
    text = clean(event.get("text"))
    if not text:
        return
    channel = event.get("channel")
    thread_ts = event.get("thread_ts") or event.get("ts")

    user = event.get("user")
    if etype == "app_mention":
        pool.submit(handle, channel, thread_ts, text, user)
        return
    if etype == "message":
        if event.get("channel_type") == "im":
            pool.submit(handle, channel, thread_ts, text, user)
            return
        parent = event.get("thread_ts")
        if not parent or "<@" in (event.get("text") or ""):
            return
        with lock:
            known = f"{channel}:{parent}" in threads
        if not known:
            _, known = thread_history(channel, parent, limit=4)
        if known:
            pool.submit(handle, channel, parent, text, user)


@flask_app.post("/slack/events")
def slack_events():
    body = request.get_data()
    if not verifier.is_valid_request(body, request.headers):
        return "invalid signature", 401
    payload = request.get_json(silent=True) or {}
    if payload.get("type") == "url_verification":
        return payload.get("challenge", ""), 200
    if request.headers.get("X-Slack-Retry-Num"):
        return "", 200
    if not _is_duplicate(payload.get("event_id")):
        event = payload.get("event") or {}
        if event:
            pool.submit(dispatch, event)
    return "", 200


@flask_app.get("/")
def health():
    return "ok", 200


if __name__ == "__main__":
    from waitress import serve

    serve(flask_app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")), threads=8)
