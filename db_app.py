from flask import Flask, request, jsonify, render_template, g
from werkzeug.exceptions import HTTPException, abort
import psycopg2
from psycopg2 import errorcodes, pool
import psycopg2.extras
import psycopg2.errors
import requests
from slack_sdk import WebClient
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from langchain_core.documents import Document
from langchain_community.vectorstores import FAISS
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser
from dotenv import load_dotenv   #Loads OpenAI API Key & Slack Webhook from .env
load_dotenv()   # populates os.environ["OPENAI_API_KEY"] from .env
import os
import re
import threading
from contextlib import contextmanager
import time
from concurrent.futures import ThreadPoolExecutor

from error_utils import (categorize_error, normalize_error, fingerprint,
                         build_slack_payload, build_recovered_payload, history_text, quote_value)

# Port 5000 is taken by AirPlay Receiver on macOS, so default to 5001.
PORT = int(os.getenv("PORT", "5001"))
# Where the dashboard is reached, for the "Open in dashboard" button. CHATBOT_URL is the old name.
APP_URL = (os.getenv("APP_URL") or os.getenv("CHATBOT_URL", "").removesuffix("/chat")
           or f"http://127.0.0.1:{PORT}").rstrip("/")

# Slack: the @SelfHeal bot posts alerts (so people can reply in their threads) and the
# incoming webhook is the backup. At least one of the two must be configured.
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")      # xoxb-...
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN", "")      # xapp-..., for Socket Mode
SLACK_CHANNEL = os.getenv("SLACK_CHANNEL", "")          # channel name or ID the bot posts alerts to
SLACK_WEBHOOK = os.getenv("SLACK_WEBHOOK", "")
if not SLACK_WEBHOOK and not (SLACK_BOT_TOKEN and SLACK_CHANNEL):
    raise RuntimeError("Set SLACK_BOT_TOKEN and SLACK_CHANNEL (the bot), SLACK_WEBHOOK (the backup), or both.")
slack_client = WebClient(token=SLACK_BOT_TOKEN) if SLACK_BOT_TOKEN and SLACK_CHANNEL else None
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
OPENAI_CHAT_MODEL = os.environ.get("OPENAI_CHAT_MODEL", "gpt-4o-mini")

app = Flask(__name__)

# The dashboard is served by this app, so no cross-origin access is
# needed. Open CORS would let any website you visit read the error log API on
# localhost. Set CORS_ORIGINS=https://a.example,https://b.example to allow specific origins.
if os.getenv("CORS_ORIGINS"):
    from flask_cors import CORS
    CORS(app, origins=[o.strip() for o in os.environ["CORS_ORIGINS"].split(",") if o.strip()])

API_PATH_PREFIXES = ("/api/", "/employees", "/add-employee")

# Host names this app answers to. Without the check, a website you visit could point its own
# domain at 127.0.0.1 (DNS rebinding) and read the API as if it were this app's own page.
ALLOWED_HOSTS = {h.strip().lower() for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1,::1").split(",") if h.strip()}

def _host_name(host: str) -> str:
    """"localhost:5001" -> "localhost", "[::1]:5001" -> "::1"."""
    host = host.lower()
    if host.startswith("["):
        return host[1:host.find("]")]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host

@app.before_request
def refuse_unknown_hosts():
    if _host_name(request.host) not in ALLOWED_HOSTS:
        abort(400, description="Unknown host name. Add it to ALLOWED_HOSTS to allow it.")

@app.errorhandler(HTTPException)
def json_errors_for_api(e):
    """Return JSON, not an HTML page, for API paths (bad body, wrong content type, 404...)."""
    if request.path.startswith(API_PATH_PREFIXES):
        return jsonify({"error": e.description or e.name}), e.code
    return e

def send_slack_message(message, webhook_message=None):
    """Post an alert. `message` is plain text or a ready Slack payload (dict with blocks).

    The bot posts it when configured, so replies in its thread reach @SelfHeal; if that fails
    (no token, expired token, Slack API trouble) the webhook posts `webhook_message` instead
    (the same alert without the parts only the bot can handle), so the alert isn't lost.
    Returns {"via": "bot", "channel", "ts"}, {"via": "webhook"}, or None when neither got through."""
    payload = message if isinstance(message, dict) else {"text": message}
    print("📣 Sending to Slack…", payload.get("text", "")[:200].replace("\n", " "))
    if slack_client:
        try:
            r = slack_client.chat_postMessage(channel=SLACK_CHANNEL, text=payload.get("text", ""),
                                              attachments=payload.get("attachments"))
            _alert_channels.add(r["channel"])        # Slack answers with the channel's ID, even for a name
            return {"via": "bot", "channel": r["channel"], "ts": r["ts"]}
        except Exception as e:
            print("Bot could not post the alert; falling back to the webhook:", e)
    fallback = webhook_message if webhook_message is not None else payload
    return {"via": "webhook"} if _post_to_webhook(fallback) else None

def slack_permalink(channel, ts):
    """The https link to a bot message (for the dashboard's "Open in Slack"), or None."""
    try:
        return slack_client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception as e:
        print("Could not get the alert's Slack link:", e)
        return None

def _post_to_webhook(payload) -> bool:
    """Post with a timeout, one retry on a network error or 5xx/429, and a check of the
    response (Slack replies 200 "ok" on success; a bad webhook returns 4xx)."""
    if not SLACK_WEBHOOK:
        return False
    for attempt in (1, 2):
        try:
            r = requests.post(SLACK_WEBHOOK, json=payload, timeout=10)
            if r.ok:
                return True
            print(f"Slack webhook returned {r.status_code}: {r.text[:200]}")
            if r.status_code < 500 and r.status_code != 429:
                return False   # bad webhook or payload; retrying won't help
        except requests.RequestException as e:
            print(f"Slack webhook failed (attempt {attempt}):", e)
    return False

# What each category's analysis should pay attention to. The reply format is the same for all.
CATEGORY_FOCUS = {
    "DUPLICATE_DATA": ("a database expert specializing in data integrity",
                       "why the duplicate happened and how the application should prevent or handle it"),
    "CONNECTION_ISSUE": ("a database administrator with expertise in infrastructure",
                         "network, credentials, server state and connection pooling"),
    "LOCK_CONTENTION": ("a database performance expert",
                        "which transaction holds the lock, how to find it, and how to keep transactions short"),
    "PERMISSION_ERROR": ("a database security expert",
                         "which role lacks which privilege, granted with least privilege"),
    "QUERY_SYNTAX": ("a SQL expert", "the exact mistake in the query and the corrected query"),
    "CONSTRAINT_VIOLATION": ("a database design expert",
                             "which constraint failed, which input broke it, and where to validate"),
    "RESOURCE_EXHAUSTION": ("a database performance and infrastructure expert",
                            "which resource ran out, immediate relief, and what to monitor"),
    "UNKNOWN": ("a general database expert", "the most likely causes and a systematic way to narrow them down"),
}

# The alert reads this format (error_utils.parse_analysis); a reply that ignores it is shown as is.
ALERT_FORMAT = """Reply in exactly this format, plain text, nothing before or after it:
Title: <what went wrong in plain English, at most 60 characters, e.g. "Duplicate email in add_employee">
Cause: <one sentence: why it happened>
Check: <one line, only if something must be diagnosed before fixing; otherwise leave this line out>
Fix:
- <the most useful step>
- <a second step, only if needed>
- <a third step, only if needed>
Code: <only if a short snippet clearly helps; then a fenced code block on the next lines; otherwise leave this out>
Keep it specific to this error and short enough to read in a Slack message."""

def get_category_specific_prompt(category: str, error_msg: str) -> str:
    persona, focus = CATEGORY_FOCUS.get(category, CATEGORY_FOCUS["UNKNOWN"])
    return (f"You are {persona}. A production error just happened in an app backed by PostgreSQL:\n{error_msg}\n\n"
            f"Focus on {focus}.\n\n{ALERT_FORMAT}")


# ---------------------------------------------------------------------------
# Database: a small connection pool, one connection per request.
# A single shared connection made concurrent requests interfere: the rollback
# that ended one request could land between another request's INSERT and its
# COMMIT, silently discarding the row while the API still answered 201.
# ---------------------------------------------------------------------------
POOL_SIZE = 10

def _build_pool():
    # lock_timeout is a per-connection setting, so pass it at connect time. 2s per try, with up to
    # 3 tries (see run_with_retry), keeps the worst case near 7.5s.
    kwargs = {"options": "-c lock_timeout=2000"}
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        # Normalize SQLAlchemy-style URL to psycopg2-compatible
        if db_url.startswith("postgresql+psycopg2://"):
            db_url = db_url.replace("postgresql+psycopg2://", "postgresql://", 1)
        return pool.ThreadedConnectionPool(1, POOL_SIZE, db_url, **kwargs)
    return pool.ThreadedConnectionPool(    # Fallback local development settings
        1, POOL_SIZE, dbname="self_healing_app", user="siddhantamohanty", password="",
        host="localhost", port="5432", **kwargs)

db_pool = _build_pool()
# psycopg2's pool raises when it runs out instead of making callers wait, so a
# burst of requests larger than the pool would fail. This makes them queue.
_pool_slots = threading.BoundedSemaphore(POOL_SIZE)

def init_schema():
    """Add columns the app needs to older databases (safe to run every start)."""
    conn = db_pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS pgcode TEXT;")
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS fingerprint TEXT;")
            cur.execute("CREATE INDEX IF NOT EXISTS error_logs_fingerprint_idx ON error_logs (fingerprint);")
            # Where the bot posted the alert: thread replies are matched back to the error by these
            for col in ("slack_channel", "slack_ts", "slack_permalink"):
                cur.execute(f"ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS {col} TEXT;")
            cur.execute("CREATE INDEX IF NOT EXISTS error_logs_slack_ts_idx ON error_logs (slack_ts);")
            # Automatic retries: how many tries the request took, and whether one of them worked
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1;")
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS recovered BOOLEAN NOT NULL DEFAULT FALSE;")
            # A repeat held back by alert grouping points at the error whose alert covers it
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS alert_id INTEGER;")
            # The alert's title (the AI's, or the rule-based fallback), reused for "Similar" links
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS title TEXT;")
            # The Details popup's AI explanation, written on the first click and reused after
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS explanation TEXT;")
            # The alert's own AI analysis, in full: Details shows the steps the alert left out
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS analysis TEXT;")
            cur.execute("""CREATE TABLE IF NOT EXISTS resolutions (
                               id SERIAL PRIMARY KEY,
                               alert_error_id INTEGER NOT NULL,   -- the error whose alert was resolved
                               fingerprint TEXT,                  -- which kind of error, for "fixed before" lookups
                               resolved_by TEXT,                  -- Slack user id
                               resolved_by_name TEXT,
                               note TEXT NOT NULL DEFAULT '',     -- "What fixed it?"
                               resolved_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP);""")
            cur.execute("CREATE INDEX IF NOT EXISTS resolutions_fingerprint_idx ON resolutions (fingerprint);")
            cur.execute("ALTER TABLE error_logs ADD COLUMN IF NOT EXISTS resolution_id INTEGER REFERENCES resolutions(id);")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️  Could not update error_logs schema:", e)
    finally:
        db_pool.putconn(conn)

init_schema()

@contextmanager
def pooled_conn():
    """A pooled connection outside a Flask request (alert and Slack bot threads).
    Anything not committed is rolled back when the block ends."""
    if not _pool_slots.acquire(timeout=10):
        raise RuntimeError("database pool busy")
    conn = db_pool.getconn()
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        finally:
            db_pool.putconn(conn, close=bool(conn.closed))
            _pool_slots.release()

def db_fetch(sql, params=()):
    """Run one read query outside a request."""
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()

def find_alert_error(channel: str, thread_ts: str):
    """The error whose bot alert started this Slack thread, or None."""
    rows = db_fetch("SELECT id FROM error_logs WHERE slack_channel = %s AND slack_ts = %s ORDER BY id DESC LIMIT 1",
                    (channel, thread_ts))
    return rows[0][0] if rows else None

def link_alert(error_id: int, channel: str, ts: str):
    """Remember where the bot posted an error's alert, so replies in its thread find the error."""
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE error_logs SET slack_channel = %s, slack_ts = %s WHERE id = %s", (channel, ts, error_id))
        conn.commit()
    _alert_channels.add(channel)

_alert_channels = set()             # channels known to have alerts; a channel never stops being one
_not_alert_channels = {}            # channel -> when it was last checked and had none
NOT_ALERT_CHANNEL_SECONDS = 60

def is_alert_channel(channel: str) -> bool:
    """Is this where alerts go? The bot answers only there. True for the configured channel when
    SLACK_CHANNEL is an ID (so a fresh install answers before its first alert), and for any channel
    the bot has posted an alert in. "No" is remembered for a minute, so chatter elsewhere doesn't
    query the database on every message."""
    if channel in _alert_channels or channel == SLACK_CHANNEL:
        return True
    checked = _not_alert_channels.get(channel)
    if checked and time.monotonic() - checked < NOT_ALERT_CHANNEL_SECONDS:
        return False
    if db_fetch("SELECT 1 FROM error_logs WHERE slack_channel = %s LIMIT 1;", (channel,)):
        _alert_channels.add(channel)
        _not_alert_channels.pop(channel, None)
        return True
    if len(_not_alert_channels) > 1000:
        _not_alert_channels.clear()
    _not_alert_channels[channel] = time.monotonic()
    return False

def resolve_alert(error_id: int, user_id: str, user_name: str, note: str) -> bool:
    """Resolve the alert for `error_id`: that error plus the repeats grouped under its alert,
    nothing older. Returns False if it was already resolved (or doesn't exist)."""
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT fingerprint, resolution_id FROM error_logs WHERE id = %s FOR UPDATE;", (error_id,))
        row = cur.fetchone()
        if not row or row[1] is not None:
            return False
        cur.execute("INSERT INTO resolutions (alert_error_id, fingerprint, resolved_by, resolved_by_name, note) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id;", (error_id, row[0], user_id, user_name, note or ""))
        resolution_id = cur.fetchone()[0]
        cur.execute("UPDATE error_logs SET resolution_id = %s WHERE (id = %s OR alert_id = %s) AND resolution_id IS NULL "
                    "AND NOT recovered;", (resolution_id, error_id, error_id))
        # Saved explanations of this error predate the fix: the next Details click rewrites them with it
        if row[0]:
            cur.execute("UPDATE error_logs SET explanation = NULL WHERE fingerprint = %s;", (row[0],))
        conn.commit()
    # A recurrence after this must not hide under the resolved alert: it gets a fresh one
    if row[0]:
        forget_alert_group(row[0])
    return True

def error_status(row) -> str:
    """recovered (a retry fixed it), resolved (someone did), or open."""
    return "recovered" if row['recovered'] else "resolved" if row['resolution_id'] else "open"

_TITLE_TEXT_RE = re.compile(r"^\S+ \*(.*)\* · \w+$")

def save_alert_summary(error_id: int, alert_text: str, analysis: str = None):
    """Keep the alert's title (from "🟠 *Title* · Medium") for "Similar" links and the dashboard,
    and the AI's full analysis for the Details popup."""
    m = _TITLE_TEXT_RE.match(alert_text)
    title = m.group(1).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&") if m else None
    try:
        with pooled_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE error_logs SET title = COALESCE(%s, title), analysis = %s WHERE id = %s;",
                        (title, analysis, error_id))
            conn.commit()
    except Exception as e:
        print("Could not save the alert title:", e)

def error_details(error_id: int):
    """Everything the Details popup shows, or None if the error doesn't exist. Quick: no OpenAI."""
    with pooled_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("SELECT * FROM error_logs WHERE id = %s;", (error_id,))
        row = cur.fetchone()
        if not row:
            return None
        count, recovered, first_seen = 1, 0, row['created_at']
        if row['fingerprint']:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE recovered), min(created_at) "
                        "FROM error_logs WHERE fingerprint = %s;", (row['fingerprint'],))
            count, recovered, first_seen = cur.fetchone()
    category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
    try:
        fixes = past_fixes([row['fingerprint']])
    except Exception as e:                 # the popup still opens, just without past fixes
        print("Could not load past fixes for Details:", e)
        fixes = []
    return {"id": row['id'], "error_message": row['error_message'], "source": row['source'] or "unknown",
            "created_at": f"{row['created_at']:%b %d, %I:%M %p}", "category": category, "severity": severity,
            "error_code": row['error_code'] or "UNEXPECTED_EXCEPTION", "pgcode": row['pgcode'],
            "attempts": row['attempts'], "auto_fixable": auto_fixable, "recovered": row['recovered'],
            "title": row['title'], "explanation": row['explanation'], "analysis": row['analysis'],
            "history": history_text(count, f"{first_seen:%b %d, %I:%M %p}", recovered),
            "fixed_before": [(f"{f['at']:%b %d}", f["by"], f["note"], f["url"]) for f in fixes]}

def save_alert_permalink(error_id: int, permalink: str):
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE error_logs SET slack_permalink = %s WHERE id = %s", (permalink, error_id))
        conn.commit()

def discard_conn():
    """Throw away this request's connection (it may be broken); the next get_conn() opens a fresh one."""
    conn = g.pop("db", None)
    if conn is None:
        return
    try:
        db_pool.putconn(conn, close=True)
    finally:
        _pool_slots.release()

def get_conn():
    if "db" not in g:
        if not _pool_slots.acquire(timeout=10):
            abort(503, description="Database is busy; try again shortly.")
        try:
            g.db = db_pool.getconn()
        except Exception:
            _pool_slots.release()
            raise
    return g.db

@app.teardown_request
def release_connection(exc):
    conn = g.pop("db", None)
    if conn is None:
        return
    try:
        if not conn.closed and conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            conn.rollback()    # a failed statement leaves an aborted transaction; clear it
    finally:
        db_pool.putconn(conn, close=bool(conn.closed))
        _pool_slots.release()

# ---------------------------------------------------------------------------
# Vector index + LLM (created on first use, so the app starts without network access)
# ---------------------------------------------------------------------------
INDEX_DIR = "faiss_index"
_vs_lock = threading.RLock()
_vectorstore = None
_llm = None

def get_vectorstore():
    global _vectorstore
    with _vs_lock:
        if _vectorstore is None:
            embedder = OpenAIEmbeddings(model="text-embedding-3-small", api_key=OPENAI_API_KEY)
            if os.path.exists(f"{INDEX_DIR}/index.faiss"):  #Checks if FAISS file exists
                _vectorstore = FAISS.load_local(INDEX_DIR, embedder, allow_dangerous_deserialization=True)
            else:   # FAISS can't be created empty, so seed it with a placeholder that retrieval ignores
                _vectorstore = FAISS.from_documents([Document(page_content="init", metadata={"seed": True})], embedder)
        return _vectorstore

def get_llm():
    global _llm
    if _llm is None:
        _llm = ChatOpenAI(model=OPENAI_CHAT_MODEL, temperature=0.2, api_key=OPENAI_API_KEY)
    return _llm

# FAISS (IndexFlatL2) reports squared L2 distance. Queries are the bare
# normalized error text, not the long category prompt, whose boilerplate pulled
# every distance toward the middle. Measured with text-embedding-3-small: the
# same error with different values scores 0.0, closely related errors (two
# NOT NULL failures, two lock timeouts) 0.3-0.4, different errors on the same
# table 0.6 and up, unrelated text 1.9+. 0.5 keeps real repeats and drops the rest.
RELEVANCE_DISTANCE_THRESHOLD = 0.5

def retrieve_docs(query: str, k: int = 4) -> list:
    """Past errors similar to `query`: distinct texts, closest first."""
    with _vs_lock:
        results = get_vectorstore().similarity_search_with_score(query, k=k * 2)
    seen, relevant = set(), []
    for doc, distance in results:
        if doc.metadata.get("seed") or doc.page_content == "init":
            continue
        if distance <= RELEVANCE_DISTANCE_THRESHOLD and doc.page_content not in seen:
            seen.add(doc.page_content)   # older indexes hold many copies of one error
            relevant.append(doc.page_content)
    return relevant[:k]

def retrieve_context(query: str, k: int = 4) -> str:
    """The same, as one string for the prompt ("" if none are close enough)."""
    return "\n\n".join(retrieve_docs(query, k))

# The dashboard's detail view looks up similar errors on every click, and each lookup is a paid
# embedding call. Results are reused for a while; new errors in the index show up after that.
SIMILAR_CACHE_SECONDS = 600
_similar_cache = {}                 # normalized error text -> (when, similar texts)
_similar_cache_lock = threading.Lock()

def similar_texts_cached(safe_msg: str) -> list:
    now = time.monotonic()
    with _similar_cache_lock:
        hit = _similar_cache.get(safe_msg)
        if hit and now - hit[0] < SIMILAR_CACHE_SECONDS:
            return hit[1]
    texts = retrieve_docs(safe_msg)
    with _similar_cache_lock:
        if len(_similar_cache) >= 256:
            _similar_cache.clear()
        _similar_cache[safe_msg] = (now, texts)
    return texts

def error_link(error_id, permalink=None) -> str:
    """Where a link to an error should go: its Slack thread when it has one, else the dashboard."""
    return permalink or f"{APP_URL}/?error={error_id}"

def similar_errors(safe_msg: str, similar_texts: list, limit: int = 2) -> list:
    """Up to `limit` earlier errors similar to, but not the same as, this one, most seen first:
    (id, summary, url). The summary is the alert's title when it had one."""
    others = {fingerprint(t): t for t in similar_texts if t != safe_msg}
    if not others:
        return []
    rows = db_fetch(
        "SELECT fingerprint, count(*), "
        # the number shown must be the error whose thread the link opens
        "COALESCE((array_agg(id ORDER BY id DESC) FILTER (WHERE slack_permalink IS NOT NULL))[1], max(id)), "
        "(array_agg(slack_permalink ORDER BY id DESC) FILTER (WHERE slack_permalink IS NOT NULL))[1], "
        "(array_agg(title ORDER BY id DESC) FILTER (WHERE title IS NOT NULL))[1] "
        "FROM error_logs WHERE fingerprint = ANY(%s) GROUP BY fingerprint ORDER BY count(*) DESC LIMIT %s;",
        (list(others), limit))
    return [(latest, title or others[fp].splitlines()[0][:70], error_link(latest, permalink))
            for fp, n, latest, permalink, title in rows]

def index_error(text: str, source: str) -> bool:
    """Add a normalized error to the index unless an identical one is already there."""
    with _vs_lock:
        vs = get_vectorstore()
        if any(d.page_content == text for d in vs.docstore._dict.values()):
            return False
        vs.add_documents([Document(page_content=text, metadata={"source": source})])
        vs.save_local(INDEX_DIR)
    with _similar_cache_lock:
        _similar_cache.clear()          # a new entry can be similar to anything already looked up
    return True

template = """Answer the question using the context below if it's relevant. If the context is empty or not relevant to the question, answer from your own knowledge instead of refusing.

Context: {context}

Question: {question}

Answer:"""
prompt = ChatPromptTemplate.from_template(template)

def generate_answer(question: str, context: str) -> str:
    return (prompt | get_llm() | StrOutputParser()).invoke({"context": context, "question": question})

# ---------------------------------------------------------------------------
# Error handling: classify, then analyse + alert in the background
# ---------------------------------------------------------------------------
# Repeats of the same error (same fingerprint) are logged every time but only
# alerted once per window; the next alert reports how many were held back. State
# is in memory, so a restart starts a fresh window. 0 disables grouping.
ALERT_WINDOW_SECONDS = int(os.getenv("ALERT_WINDOW_SECONDS", "600"))
# Recovered notes and failure alerts are grouped under separate keys, so a stream of
# recoveries can't hold back the first real failure.
_alert_state = {}   # group key -> {"last": monotonic time, "suppressed": count since, "alert_id": error id}
_alert_state_lock = threading.Lock()

def claim_alert_slot(key: str, error_id=None):
    """(send_now, suppressed_since_last_alert, alert_id). When send_now is True, `error_id` becomes
    the error this group's alert belongs to. When False, this repeat was counted and held back,
    and alert_id is the error whose alert covers it."""
    if ALERT_WINDOW_SECONDS <= 0:
        return True, 0, None
    now = time.monotonic()
    with _alert_state_lock:
        state = _alert_state.get(key)
        if state and now - state["last"] < ALERT_WINDOW_SECONDS:
            state["suppressed"] += 1
            return False, 0, state.get("alert_id")
        held_back = state["suppressed"] if state else 0
        _alert_state[key] = {"last": now, "suppressed": 0, "alert_id": error_id}
        if len(_alert_state) > 1000:   # drop expired entries so this can't grow forever
            for k in [k for k, v in _alert_state.items() if now - v["last"] >= ALERT_WINDOW_SECONDS]:
                del _alert_state[k]
        return True, held_back, None

def forget_alert_group(key: str):
    """End grouping for `key`, so its next occurrence is alerted afresh (used once it is resolved)."""
    with _alert_state_lock:
        _alert_state.pop(key, None)

def slack_time(dt):
    """Slack renders this in each viewer's own timezone."""
    return f"<!date^{int(dt.timestamp())}^{{date_short_pretty}} {{time}}|{dt:%b %d %H:%M}>"

# The LLM + Slack steps take seconds, so they run off the request thread.
_alert_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alert")

def past_fixes(fingerprints, limit=3) -> list:
    """Earlier resolutions of these kinds of error, newest first: dicts with at, by, note, fingerprint."""
    fps = [f for f in dict.fromkeys(fingerprints) if f]
    if not fps:
        return []
    rows = db_fetch("SELECT r.resolved_at, r.resolved_by_name, r.note, r.fingerprint, r.alert_error_id, e.slack_permalink "
                    "FROM resolutions r LEFT JOIN error_logs e ON e.id = r.alert_error_id "
                    "WHERE r.fingerprint = ANY(%s) ORDER BY r.resolved_at DESC, r.id DESC LIMIT %s;", (fps, limit))
    return [{"at": at, "by": by or "someone", "note": note or "", "fingerprint": fp,
             "url": error_link(alert_id, permalink)} for at, by, note, fp, alert_id, permalink in rows]

def fixes_context(fp, similar_texts) -> tuple:
    """(fixes for this same error, prompt text describing them and fixes for similar errors).
    Notes are written by people, so they are masked like everything else sent to OpenAI."""
    same = past_fixes([fp]) if fp else []
    by_fp = {fingerprint(t): t for t in similar_texts}
    by_fp.pop(fp, None)
    similar = [f for f in past_fixes(list(by_fp), limit=5) if f["note"]]
    lines = []
    if same:
        lines.append("Fixes that worked when this exact error happened before (start from these):")
        lines += [f"- {f['at']:%Y-%m-%d}: {normalize_error(f['note']) or '(resolved, no note left)'}" for f in same]
    if similar:
        lines.append("Fixes that worked for similar errors:")
        lines += [f"- for \"{by_fp[f['fingerprint']].splitlines()[0][:150]}\": {normalize_error(f['note'])}" for f in similar]
    return same, "\n".join(lines)

# The Details popup's explanation: longer than the alert, written only when someone clicks Details.
DETAILS_FORMAT = """Write a detailed explanation of this error for the engineer fixing it, in Markdown,
under exactly these four headings and nothing before them:
## What happened
## Why it happens
## How to fix it
## How to stop it happening again
Under "How to fix it", give numbered steps, with SQL or code where it helps, written against the schema below.
If past fixes are listed in the context, build on them. Keep it under 350 words."""

_explain_locks = {}                 # error id -> lock, so two clicks at once make one OpenAI call
_explain_locks_guard = threading.Lock()

def explain_error(error_id: int) -> str:
    """The Details popup's explanation as Markdown: saved after the first time, so OpenAI is asked
    once per error (again after a resolve, so it can use the new fix). It builds on the alert's
    own analysis. Like everything sent to OpenAI, the error and past fix notes are masked."""
    with _explain_locks_guard:
        lock = _explain_locks.setdefault(error_id, threading.Lock())
    with lock:
        return _write_explanation(error_id)

def _write_explanation(error_id: int) -> str:
    with pooled_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("SELECT * FROM error_logs WHERE id = %s;", (error_id,))
        row = cur.fetchone()
        if not row:
            raise LookupError(f"error #{error_id} not found")
        if row['explanation']:
            return row['explanation']
        schema = get_schema_summary(cur)
    category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
    persona, focus = CATEGORY_FOCUS.get(category, CATEGORY_FOCUS["UNKNOWN"])
    tried = (f"The app tried {row['attempts']} times, " + ("and a retry worked." if row['recovered'] else "and every try failed.")
             if row['attempts'] > 1 else "It was not retried." if not auto_fixable else "")
    alert = (f"The alert already gave this short analysis; keep its fix steps and expand on them:\n{row['analysis']}\n"
             if row['analysis'] else "")
    prompt = (f"You are {persona}. A production error happened in {row['source'] or 'unknown'}, in an app backed by PostgreSQL "
              f"({category}, severity {severity}):\n{normalize_error(row['error_message'])}\n{tried}\n{alert}"
              f"Values are masked as <email> or '<value>'. Database schema: {schema}\n"
              f"Focus on {focus}.\n\n{DETAILS_FORMAT}")
    try:
        _, fix_text = fixes_context(row['fingerprint'], [])
    except Exception as e:
        print("Could not load past fixes for an explanation:", e)
        fix_text = ""
    explanation = generate_answer(prompt, fix_text)
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE error_logs SET explanation = %s WHERE id = %s;", (explanation, error_id))
        conn.commit()
    return explanation

def _analyze_and_alert(category, severity, auto_fixable, error_code, source, error_msg,
                       error_id=None, fp=None, held_back=0, attempts=1):
    try:
        safe_msg = normalize_error(error_msg)   # no emails / row values sent to OpenAI or stored
        seen, analysis, similar_links, same_fixes = "", None, [], []
        try:
            count, recovered, first_seen = db_fetch(
                "SELECT count(*), count(*) FILTER (WHERE recovered), min(created_at) "
                "FROM error_logs WHERE fingerprint = %s", (fp,))[0]
            seen = history_text(count, slack_time(first_seen) if first_seen else "", recovered, held_back)
        except Exception as e:
            print("Could not load occurrence history:", e)
        try:
            # Look up similar past errors *before* indexing this one, or the
            # error would always be retrieved as its own "similar past error".
            similar = retrieve_docs(safe_msg)
            context = "\n\n".join(similar)
            try:
                similar_links = similar_errors(safe_msg, similar)
            except Exception as e:
                print("Could not describe similar errors:", e)
            try:
                same_fixes, fix_text = fixes_context(fp, similar)
                if fix_text:
                    context = f"{fix_text}\n\n{context}" if context else fix_text
            except Exception as e:
                print("Could not load past fixes:", e)
            index_error(safe_msg, source)
            analysis = generate_answer(get_category_specific_prompt(category, safe_msg), context)
        except Exception as e:
            print("Error analysis failed:", e)

        alert = dict(category=category, severity=severity, error_msg=error_msg, analysis=analysis, source=source,
                     error_id=error_id, error_code=error_code, seen=seen, attempts=attempts,
                     fixed_before=[(f"{f['at']:%b %d}", f["by"], f["note"], f["url"]) for f in same_fixes],
                     similar=similar_links,
                     dashboard_link=f"{APP_URL}/?error={error_id}" if error_id else f"{APP_URL}/")
        payload = build_slack_payload(**alert, interactive=True)
        if error_id:
            save_alert_summary(error_id, payload["text"], analysis)
        post = send_slack_message(payload, build_slack_payload(**alert, interactive=False))
        if post and post["via"] == "bot" and error_id:
            # Link the thread first: a reply can arrive within a second of the alert appearing.
            # The permalink only serves links to it, so it is fetched afterwards.
            link_alert(error_id, post["channel"], post["ts"])
            permalink = slack_permalink(post["channel"], post["ts"])
            if permalink:
                save_alert_permalink(error_id, permalink)
    except Exception as e:   # never let a background failure vanish silently
        print("Alert pipeline failed:", e)

def _post_recovered(category, source, error_code, attempts, waited_seconds, error_msg, held_back=0, error_id=None):
    """The short note for an automatic retry that worked: no LLM call, so it costs nothing."""
    try:
        send_slack_message(build_recovered_payload(category, source, error_code, attempts, waited_seconds,
                                                   error_msg, held_back, max_attempts=MAX_ATTEMPTS, error_id=error_id))
    except Exception as e:
        print("Recovered note failed:", e)

# Short, stable names for the error_logs.error_code column. Anything else is named
# after its SQLSTATE (e.g. NOT_NULL_VIOLATION), or UNEXPECTED_EXCEPTION without one.
ERROR_CODE_OVERRIDES = {
    errorcodes.UNIQUE_VIOLATION: "DUPLICATE_KEY",
    errorcodes.LOCK_NOT_AVAILABLE: "LOCK_NOT_AVAILABLE",
}

# category -> (HTTP status, message returned to the client)
RESPONSE_BY_CATEGORY = {
    "DUPLICATE_DATA": (409, "Duplicate email. Logged in error_logs."),
    "CONSTRAINT_VIOLATION": (422, "A required field is missing or invalid. Logged in error_logs."),
    "LOCK_CONTENTION": (503, "Table is locked by another transaction."),
    "CONNECTION_ISSUE": (503, "Database is unavailable."),
    "RESOURCE_EXHAUSTION": (503, "Database is out of resources."),
    "PERMISSION_ERROR": (500, "Database permission error. Logged in error_logs."),
}

def describe_db_error(e: Exception, action: str):
    """(error_code, error_msg, pgcode) for a database exception. `action` is a phrase such as
    "inserting employee (...)", used to say what was waiting when a lock timed out."""
    pgcode = getattr(e, "pgcode", None)
    error_code = ERROR_CODE_OVERRIDES.get(pgcode)
    if not error_code and pgcode:
        try:
            error_code = errorcodes.lookup(pgcode)
        except KeyError:
            pass
    error_code = error_code or "UNEXPECTED_EXCEPTION"
    if pgcode == errorcodes.LOCK_NOT_AVAILABLE:
        # str(e) includes Postgres's truncated "LINE 1: ..." echo of the statement; use the primary message.
        primary = e.diag.message_primary or str(e).splitlines()[0]
        return error_code, f"Table lock detected while {action}: {primary}", pgcode
    return error_code, str(e), pgcode

def _log_error(error_code, error_msg, source, severity, pgcode, attempts=1, recovered=False):
    """Insert one error_logs row with this request's connection; returns its id, or None if the
    database itself can't take it (the alert still goes out)."""
    try:
        conn = get_conn()
    except Exception as e:
        print("Could not reach the database to log an error:", e)
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO error_logs (error_code, error_message, source, severity, pgcode, fingerprint, "
                "attempts, recovered) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;",
                (error_code, error_msg, source, severity, pgcode, fingerprint(error_msg), attempts, recovered))
            error_id = cur.fetchone()[0]
        conn.commit()
        return error_id
    except Exception as log_err:   # e.g. the database itself is down
        print("Could not write to error_logs:", log_err)
        try:
            conn.rollback()
        except Exception:
            pass
        return None

def _link_to_alert(error_id, alert_id):
    """Point a held-back repeat at the error whose alert covers it, so resolving that alert covers it too."""
    if error_id is None or alert_id is None:
        return
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("UPDATE error_logs SET alert_id = %s WHERE id = %s;", (alert_id, error_id))
        conn.commit()
    except Exception as e:
        print("Could not link a repeat to its alert:", e)

def record_error(error_code, error_msg, pgcode, source, attempts=1):
    """A request failed for good: log it, queue the alert (unless grouped) and build the API response."""
    category, severity, auto_fixable = categorize_error(error_msg, error_code, pgcode)
    fp = fingerprint(error_msg)
    # Log first, then claim with the id, so the group knows its alert's id the moment it exists
    error_id = _log_error(error_code, error_msg, source, severity, pgcode, attempts=attempts)
    send, held_back, group_alert = claim_alert_slot(fp, error_id)
    if not send:
        _link_to_alert(error_id, group_alert)
    else:
        _alert_executor.submit(_analyze_and_alert, category, severity, auto_fixable, error_code,
                               source, error_msg, error_id, fp, held_back, attempts)
    status, message = RESPONSE_BY_CATEGORY.get(category, (500, "Unexpected error. Logged in error_logs."))
    return jsonify({"error": message, "category": category, "severity": severity}), status

def record_recovery(error_code, error_msg, pgcode, source, attempts, waited_seconds):
    """A retry worked: log the error that was overcome and queue the short recovered note."""
    category, severity, _ = categorize_error(error_msg, error_code, pgcode)
    key = fingerprint(error_msg) + ":recovered"
    error_id = _log_error(error_code, error_msg, source, severity, pgcode, attempts=attempts, recovered=True)
    send, held_back, group_alert = claim_alert_slot(key, error_id)
    if not send:
        _link_to_alert(error_id, group_alert)
    else:
        _alert_executor.submit(_post_recovered, category, source, error_code, attempts, waited_seconds,
                               error_msg, held_back, error_id)

def report_db_error(e: Exception, source: str, action: str, attempts: int = 1):
    """Log a database error, queue its alert and build the API response."""
    try:
        get_conn().rollback()
    except Exception:
        discard_conn()   # the connection is broken; logging gets a fresh one
    return record_error(*describe_db_error(e, action), source, attempts=attempts)

# Automatic retry for temporary errors (categorize_error's auto_fixable: lock and connection
# errors). With a 2s lock wait per try, the worst case is 2 + 0.5 + 2 + 1 + 2 ≈ 7.5s.
MAX_ATTEMPTS = 3
RETRY_PAUSES = (0.5, 1.0)

def run_with_retry(operation, source: str, action: str):
    """Run operation(conn, after_lost_connection) for this request, retrying temporary errors.
    Returns (result, None) on success, or (None, error_response) when it failed for good.
    A success after failed tries is logged as recovered and announced with a short note."""
    started, first_failure, lost_connection = time.monotonic(), None, False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        conn = None
        try:
            conn = get_conn()                        # a reconnect can fail too: that's a failed try
            result = operation(conn, lost_connection)
        except psycopg2.Error as e:
            error_code, error_msg, pgcode = describe_db_error(e, action)
            category, _, retryable = categorize_error(error_msg, error_code, pgcode)
            if conn is None or category == "CONNECTION_ISSUE" or conn.closed:
                discard_conn()                       # retry on a fresh connection, not the broken one
                lost_connection = True
            else:
                try:
                    conn.rollback()
                except psycopg2.Error:               # broken in a way the message didn't reveal
                    discard_conn()
                    lost_connection = True
            first_failure = first_failure or (error_code, error_msg, pgcode)
            if retryable and attempt < MAX_ATTEMPTS:
                time.sleep(RETRY_PAUSES[attempt - 1])
                continue
            return None, record_error(error_code, error_msg, pgcode, source, attempts=attempt)
        if attempt > 1:
            record_recovery(*first_failure, source, attempt, time.monotonic() - started)
        return result, None

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route('/')
def root():
    return render_template('index.html')

MAX_HISTORY_TURNS = 6
_schema_summary = None

def get_schema_summary(cur) -> str:
    """"employee(id integer, name text, ...); error_logs(...)": lets the model write SQL against real
    table and column names instead of guessing. Cached, since the schema rarely changes."""
    global _schema_summary
    if _schema_summary is None:
        cur.execute("""SELECT table_name, column_name, data_type FROM information_schema.columns
                       WHERE table_schema = 'public' ORDER BY table_name, ordinal_position;""")
        tables = {}
        for table, column, dtype in cur.fetchall():
            tables.setdefault(table, []).append(f"{column} {dtype}")
        _schema_summary = "; ".join(f"{t}({', '.join(cols)})" for t, cols in tables.items())
    return _schema_summary

BOT_INSTRUCTIONS = """You are @SelfHeal, a Slack bot that helps engineers understand and fix errors in a PostgreSQL-backed app.
Answer in at most 150 words: lead with the cause and the fix, use short bullets, and include a code or SQL snippet only when it helps.
Give a longer, more detailed answer only when the user asks for one (for example "explain more" or "show the full query").
Values in errors are masked as <email> or '<value>'. The engineer sees the real values in the alert, so don't ask for them.
When SQL would help, write it against the schema below."""

def answer_bot_question(question: str, error_id: int = None, history=()) -> str:
    """The answer @SelfHeal posts in Slack, as Markdown.

    `error_id` is the error whose alert thread the question was asked in (None for a general
    question); `history` holds the thread's earlier turns as {"role", "content"} dicts.
    OpenAI only ever sees masked text: error messages go through normalize_error, the
    question and the history too (emails and quoted values masked), and employee rows are not included."""
    with pooled_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        focus, search_for, focus_fp = "", normalize_error(question), None
        if error_id is not None:
            cur.execute("SELECT * FROM error_logs WHERE id = %s;", (error_id,))
            row = cur.fetchone()
            if not row:
                return f"I can't find error #{error_id}. It may have been cleared from the database."
            category, severity, _ = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
            cur.execute("SELECT count(*) FROM error_logs WHERE fingerprint = %s;", (row['fingerprint'],))
            seen = max(cur.fetchone()[0], 1)        # rows from before fingerprints existed match nothing
            search_for, focus_fp = normalize_error(row['error_message']), row['fingerprint']
            focus = (f"The question is about error #{row['id']}: {category}, severity {severity}, code {row['error_code']}, "
                     f"from {row['source']} at {row['created_at']:%Y-%m-%d %H:%M}, seen {seen} time(s).\n"
                     f"Error message: {search_for}\n")

        cur.execute("SELECT count(*) FROM employee;")
        employees = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM error_logs;")
        total_errors = cur.fetchone()[0]
        cur.execute("SELECT id, error_code, error_message, source, created_at FROM error_logs ORDER BY id DESC LIMIT 10;")
        recent = "\n".join(
            f"  - #{r['id']} {r['created_at']:%Y-%m-%d %H:%M} {r['error_code']} from {r['source']}: "
            f"{(normalize_error(r['error_message']).splitlines() or [''])[0][:200]}" for r in cur.fetchall())
        schema = get_schema_summary(cur)

    prompt = (f"{BOT_INSTRUCTIONS}\n\nDatabase:\n- Schema: {schema}\n- Employees: {employees}\n"
              f"- Errors logged: {total_errors}\n- Recent errors:\n{recent or '  (none)'}\n\n{focus}")
    turns = [t for t in history if t.get("role") in ("user", "assistant") and isinstance(t.get("content"), str)]
    if turns:
        prompt += "Conversation so far:\n" + "".join(
            f"{t['role'].capitalize()}: {normalize_error(t['content'])[:1500]}\n" for t in turns[-MAX_HISTORY_TURNS:])
    prompt += f"\nUser question: {normalize_error(question)}"
    # Similar past errors, found by the error itself when there is one (closer than the question's wording)
    similar = retrieve_docs(search_for)
    try:
        _, fix_text = fixes_context(focus_fp, similar)   # what your team did last time, masked
    except Exception as e:
        print("Could not load past fixes for an answer:", e)
        fix_text = ""
    context = "\n\n".join(([fix_text] if fix_text else []) + similar)
    return generate_answer(prompt, context)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

def validate_employee(data):
    """Return (clean_dict, None) or (None, {field: problem})."""
    if not isinstance(data, dict):
        return None, {"body": "a JSON object is required"}
    clean, problems = {}, {}
    for field, required in (("name", True), ("email", True), ("department", False)):
        value = data.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            if required:
                problems[field] = "is required"
            clean[field] = None
            continue
        if not isinstance(value, str):
            problems[field] = "must be text"
            continue
        value = value.strip()
        if len(value) > 200:
            problems[field] = "must be at most 200 characters"
        clean[field] = value
    if "email" not in problems and clean.get("email"):
        if EMAIL_RE.match(clean["email"]):
            clean["email"] = clean["email"].lower()   # so Ann@x.com and ann@x.com can't both be added
        else:
            problems["email"] = "is not a valid email address"
    return (clean, None) if not problems else (None, problems)

def _list_employees(conn, after_lost_connection=False):
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("SELECT * FROM employee ORDER BY id;")
        return [dict(r) for r in cur.fetchall()]

def _insert_employee(conn, data):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO employee (name, email, department) VALUES (%s, %s, %s);",
                    (data["name"], data["email"], data["department"]))
    conn.commit()

@app.route('/employees', methods=['GET'])
def get_employees():    # view records of all employees
    try:
        rows, failure = run_with_retry(_list_employees, "get_employees", "listing employees")
    except Exception as e:   # not a database error (e.g. the pool itself): still logged and alerted
        return report_db_error(e, "get_employees", "listing employees")
    return failure or (jsonify(rows), 200)

@app.route('/add-employee', methods=['POST'])
def add_employee():  # add a new employee to the database
    data, problems = validate_employee(request.get_json(silent=True))
    if problems:   # bad input is the caller's mistake, not a system error: no log, no alert
        detail = "; ".join(p if f == "body" else f"{f} {p}" for f, p in problems.items())
        return jsonify({"error": f"Invalid input: {detail}", "fields": problems}), 400

    def insert(conn, after_lost_connection):
        try:
            _insert_employee(conn, data)
        except psycopg2.errors.UniqueViolation:
            # The connection can drop after the database committed the first try. The retry then
            # collides with that same row: if the row holding this email is exactly what this request
            # sent, it was saved. Otherwise the email belongs to someone else: a real duplicate.
            if not after_lost_connection:
                raise
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("SELECT name, department FROM employee WHERE email = %s;", (data["email"],))
                if cur.fetchone() != (data["name"], data["department"]):
                    raise

    action = (f"inserting employee (name={quote_value(data['name'])}, email={quote_value(data['email'])}, "
              f"department={quote_value(data['department'])})")
    try:
        _, failure = run_with_retry(insert, "add_employee", action)
    except Exception as e:
        return report_db_error(e, "add_employee", action)
    return failure or (jsonify({"message": "Employee added ✅"}), 201)   # Created successfully

# API aliases used by the new frontend (keeps legacy routes too)
@app.route('/api/employees', methods=['GET'])
def api_get_employees():
    return get_employees()

@app.route('/api/employees', methods=['POST'])
def api_add_employee():
    return add_employee()

@app.route('/api/errors', methods=['GET'])
def api_get_errors():
    """Recent error logs enriched with category/severity for the dashboard (?limit=N, default 20, max 200)"""
    limit = min(max(request.args.get('limit', 20, type=int), 1), 200)
    try:
        with get_conn().cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT COUNT(*) as total FROM error_logs;")
            total = cur.fetchone()['total']

            cur.execute("""
                SELECT id, error_code, error_message, source, created_at, pgcode, fingerprint,
                       attempts, recovered, resolution_id
                FROM error_logs
                ORDER BY id DESC
                LIMIT %s;
            """, (limit,))
            rows = cur.fetchall()
            fps = [r['fingerprint'] for r in rows if r['fingerprint']]
            cur.execute("SELECT fingerprint, count(*) AS n FROM error_logs WHERE fingerprint = ANY(%s) GROUP BY fingerprint;", (fps,))
            occurrences = {r['fingerprint']: r['n'] for r in cur.fetchall()}
    except Exception as e:
        print("Could not load errors for the dashboard:", e)       # details stay in the server log
        return jsonify({"error": "Could not load errors right now."}), 500

    errors = []
    high_count = open_count = recovered_count = 0
    for row in rows:
        # Same inputs as at alert time (including the stored SQLSTATE), so the dashboard matches Slack
        category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
        if severity == "HIGH":
            high_count += 1
        status = error_status(row)
        open_count += status == "open"
        recovered_count += status == "recovered"
        errors.append({
            "id": row['id'],
            "error_code": row['error_code'],
            "error_message": row['error_message'],
            "source": row['source'],
            "created_at": row['created_at'].isoformat() if row['created_at'] else None,
            "category": category,
            "severity": severity,
            "auto_fixable": auto_fixable,
            "occurrences": occurrences.get(row['fingerprint'], 1),
            "status": status,
            "attempts": row['attempts'],
        })
    return jsonify({
        "errors": errors,
        "total": total,
        "high_severity_recent": high_count,
        "open_recent": open_count,
        "recovered_recent": recovered_count,
    }), 200

@app.route('/api/errors/<int:error_id>', methods=['GET'])
def api_get_error(error_id):
    """Everything about one error: full text, classification, how often it has happened,
    and similar past errors."""
    try:
        with get_conn().cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT * FROM error_logs WHERE id = %s;", (error_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "No such error"}), 404
            cur.execute("SELECT count(*) AS n, min(created_at) AS first, max(created_at) AS last "
                        "FROM error_logs WHERE fingerprint = %s;", (row['fingerprint'],))
            stats = cur.fetchone() if row['fingerprint'] else None
            # A repeat held back by alert grouping has no alert of its own: link the latest alert for it
            slack_url = row['slack_permalink']
            if not slack_url and row['fingerprint']:
                cur.execute("SELECT slack_permalink FROM error_logs WHERE fingerprint = %s AND slack_permalink IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1;", (row['fingerprint'],))
                found = cur.fetchone()
                slack_url = found['slack_permalink'] if found else None
            resolution = None
            if row['resolution_id']:
                cur.execute("SELECT resolved_by_name, note, resolved_at FROM resolutions WHERE id = %s;", (row['resolution_id'],))
                r = cur.fetchone()
                resolution = {"by": r['resolved_by_name'], "note": r['note'], "at": r['resolved_at'].isoformat()}
    except Exception as e:
        print(f"Could not load error #{error_id} for the dashboard:", e)
        return jsonify({"error": "Could not load this error right now."}), 500

    category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
    similar = []
    try:    # needs an embedding call; the detail view is still useful without it
        safe = normalize_error(row['error_message'])
        texts = [t for t in similar_texts_cached(safe) if t != safe]
        if texts:
            by_fp = {fingerprint(t): t for t in texts}
            with get_conn().cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("SELECT fingerprint, count(*) AS n, max(id) AS latest_id, max(created_at) AS last "
                            "FROM error_logs WHERE fingerprint = ANY(%s) GROUP BY fingerprint ORDER BY n DESC;", (list(by_fp),))
                similar = [{"id": r['latest_id'], "summary": by_fp[r['fingerprint']].splitlines()[0],
                            "occurrences": r['n'], "last_seen": r['last'].isoformat()} for r in cur.fetchall()]
    except Exception as e:
        print("Similar-error lookup failed:", e)

    return jsonify({
        "id": row['id'], "error_code": row['error_code'], "error_message": row['error_message'],
        "source": row['source'], "pgcode": row['pgcode'], "created_at": row['created_at'].isoformat(),
        "category": category, "severity": severity, "auto_fixable": auto_fixable,
        "occurrences": stats['n'] if stats else 1,
        "first_seen": stats['first'].isoformat() if stats else row['created_at'].isoformat(),
        "last_seen": stats['last'].isoformat() if stats else row['created_at'].isoformat(),
        "similar": similar,
        "slack_url": slack_url,                  # the alert's thread; None for webhook-only alerts
        "title": row['title'],
        "status": error_status(row), "attempts": row['attempts'], "resolution": resolution,
    }), 200

def start_slack_bot():
    """Connect @SelfHeal to Slack. Alerts still go out (by bot or webhook) if this fails."""
    if not (SLACK_BOT_TOKEN and SLACK_APP_TOKEN):
        print("ℹ️  SLACK_BOT_TOKEN / SLACK_APP_TOKEN not set: @SelfHeal won't answer replies.")
        return
    try:
        import slack_bot
        slack_bot.start(SLACK_BOT_TOKEN, SLACK_APP_TOKEN, answer_bot_question, find_alert_error, resolve_alert,
                        error_details, explain_error, is_alert_channel)
    except Exception as e:
        print("⚠️  Could not connect @SelfHeal to Slack:", e)

def _flag(value, default: bool) -> bool:
    """An on/off setting read the way Flask reads FLASK_DEBUG: 0, false and no are off."""
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no")

def server_settings(env) -> dict:
    """Auto-reload on code changes is on (FLASK_RELOAD=0 turns it off). Flask's in-browser
    debugger is off unless FLASK_DEBUG=1, because it runs any code for whoever can reach the app.
    Auto-reload runs this file twice, a file watcher and the server it restarts (which has
    WERKZEUG_RUN_MAIN set); only the server connects the bot, or it would answer twice."""
    reload = _flag(env.get("FLASK_RELOAD"), default=True)
    return {"debugger": _flag(env.get("FLASK_DEBUG"), default=False), "reload": reload,
            "start_bot": not reload or env.get("WERKZEUG_RUN_MAIN") == "true"}

if __name__ == '__main__':
    settings = server_settings(os.environ)
    if settings["start_bot"]:
        start_slack_bot()
    app.run(port=PORT, debug=settings["debugger"], use_debugger=settings["debugger"],
            use_reloader=settings["reload"])
