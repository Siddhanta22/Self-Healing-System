from flask import Flask, request, jsonify, render_template, g
from werkzeug.exceptions import HTTPException, abort
import psycopg2
from psycopg2 import errorcodes, pool
import psycopg2.extras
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

from error_utils import categorize_error, normalize_error, slack_escape, markdown_to_slack, clip_for_slack, fingerprint, build_slack_payload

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

@app.errorhandler(HTTPException)
def json_errors_for_api(e):
    """Return JSON, not an HTML page, for API paths (bad body, wrong content type, 404...)."""
    if request.path.startswith(API_PATH_PREFIXES):
        return jsonify({"error": e.description or e.name}), e.code
    return e

def send_slack_message(message):
    """Post an alert. `message` is plain text or a ready Slack payload (dict with blocks).

    The bot posts it when configured, so replies in its thread reach @SelfHeal; if that fails
    (no token, expired token, Slack API trouble) the webhook posts it instead, so the alert
    isn't lost. Returns {"via": "bot", "channel", "ts"}, {"via": "webhook"}, or None when
    neither got through."""
    payload = message if isinstance(message, dict) else {"text": message}
    print("📣 Sending to Slack…", payload.get("text", "")[:200].replace("\n", " "))
    if slack_client:
        try:
            r = slack_client.chat_postMessage(channel=SLACK_CHANNEL, text=payload.get("text", ""),
                                              attachments=payload.get("attachments"))
            return {"via": "bot", "channel": r["channel"], "ts": r["ts"]}
        except Exception as e:
            print("Bot could not post the alert; falling back to the webhook:", e)
    return {"via": "webhook"} if _post_to_webhook(_without_reply_hint(payload)) else None

def slack_permalink(channel, ts):
    """The https link to a bot message (for the dashboard's "Open in Slack"), or None."""
    try:
        return slack_client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception as e:
        print("Could not get the alert's Slack link:", e)
        return None

def _without_reply_hint(payload):
    """A webhook post has no bot behind it, so "reply in this thread" would go unanswered."""
    if "attachments" not in payload:
        return payload
    return {**payload, "attachments": [
        {**a, "blocks": [b for b in a.get("blocks", []) if b.get("block_id") != "reply_hint"]}
        for a in payload["attachments"]]}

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

def get_category_specific_prompt(category: str, error_msg: str):
    """Provide tailored prompts for different error types"""
    
    prompts = {
        "DUPLICATE_DATA": f"""
        You are a database expert specializing in data integrity. This is a duplicate data error: {error_msg}
        
        Provide a comprehensive response including:
        1. Clear explanation of why this duplicate key violation occurred
        2. Immediate fix options (check existing data, suggest unique values, handle gracefully)
        3. Prevention strategy (input validation, database constraints, application logic)
        4. Business impact assessment and best practices
        5. Code examples for handling duplicates in the application
        
        Be specific and actionable. Focus on both immediate resolution and long-term prevention.
        """,
        
        "CONNECTION_ISSUE": f"""
        You are a database administrator with expertise in infrastructure. This is a connection error: {error_msg}
        
        Provide a detailed analysis including:
        1. Root cause analysis of the connection failure
        2. Immediate troubleshooting steps (check network, credentials, firewall)
        3. Infrastructure recommendations (connection pooling, retry logic, monitoring)
        4. Monitoring and alerting suggestions
        5. Performance optimization tips for database connections
        
        Focus on both immediate resolution and system reliability improvements.
        """,
        
        "LOCK_CONTENTION": f"""
        You are a database performance expert. This is a locking issue: {error_msg}
        
        Provide expert guidance including:
        1. Why locks are happening (concurrent transactions, long-running queries)
        2. Short-term workarounds (retry logic, timeout adjustments)
        3. Long-term optimization strategies (query optimization, indexing, transaction design)
        4. Query performance tips and best practices
        5. Monitoring queries to identify lock patterns
        
        Emphasize both immediate fixes and performance improvements.
        """,
        
        "PERMISSION_ERROR": f"""
        You are a database security expert. This is a permission error: {error_msg}
        
        Provide security-focused guidance including:
        1. Analysis of the permission/access issue
        2. Immediate resolution steps (check user roles, grant permissions)
        3. Security best practices (principle of least privilege, role-based access)
        4. Audit and monitoring recommendations
        5. Long-term security strategy
        
        Focus on both immediate access restoration and security hardening.
        """,
        
        "QUERY_SYNTAX": f"""
        You are a SQL expert. This is a query syntax error: {error_msg}
        
        Provide technical guidance including:
        1. Analysis of the syntax issue
        2. Corrected query examples
        3. Common SQL pitfalls and how to avoid them
        4. Query optimization tips
        5. Best practices for SQL development
        
        Be technical but clear, with practical examples.
        """,
        
        "CONSTRAINT_VIOLATION": f"""
        You are a database design expert. This is a constraint violation: {error_msg}
        
        Provide comprehensive guidance including:
        1. Analysis of the constraint violation
        2. Immediate resolution options
        3. Database design best practices
        4. Data integrity strategies
        5. Application-level validation recommendations
        
        Focus on both immediate fixes and robust data modeling.
        """,
        
        "RESOURCE_EXHAUSTION": f"""
        You are a database performance and infrastructure expert. This is a resource exhaustion error: {error_msg}
        
        Provide expert analysis including:
        1. Root cause analysis of resource exhaustion
        2. Immediate mitigation strategies
        3. Infrastructure scaling recommendations
        4. Query optimization for resource efficiency
        5. Monitoring and alerting for resource usage
        
        Emphasize both immediate relief and long-term scalability.
        """,
        
        "UNKNOWN": f"""
        You are a general database expert. This is an unknown error: {error_msg}
        
        Provide comprehensive guidance including:
        1. General analysis and possible causes
        2. Systematic debugging approach
        3. When to escalate to senior team members
        4. Documentation and logging recommendations
        5. General troubleshooting best practices
        
        Be thorough and methodical in your approach.
        """
    }
    
    return prompts.get(category, prompts["UNKNOWN"])


# ---------------------------------------------------------------------------
# Database: a small connection pool, one connection per request.
# A single shared connection made concurrent requests interfere: the rollback
# that ended one request could land between another request's INSERT and its
# COMMIT, silently discarding the row while the API still answered 201.
# ---------------------------------------------------------------------------
POOL_SIZE = 10

def _build_pool():
    # lock_timeout is a per-connection setting, so pass it at connect time.
    kwargs = {"options": "-c lock_timeout=5000"}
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

def save_alert_permalink(error_id: int, permalink: str):
    with pooled_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE error_logs SET slack_permalink = %s WHERE id = %s", (permalink, error_id))
        conn.commit()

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

def describe_similar(safe_msg: str, similar_texts: list):
    """The most-seen earlier error that is similar to, but not the same as, this one.
    Returns (first_line, times_seen, last_seen) or None."""
    others = {fingerprint(t): t for t in similar_texts if t != safe_msg}
    if not others:
        return None
    rows = db_fetch("SELECT fingerprint, count(*), max(created_at) FROM error_logs "
                    "WHERE fingerprint = ANY(%s) GROUP BY fingerprint ORDER BY count(*) DESC LIMIT 1", (list(others),))
    if not rows:
        return None
    fp, n, last = rows[0]
    return others[fp].splitlines()[0], n, last

def index_error(text: str, source: str) -> bool:
    """Add a normalized error to the index unless an identical one is already there."""
    with _vs_lock:
        vs = get_vectorstore()
        if any(d.page_content == text for d in vs.docstore._dict.values()):
            return False
        vs.add_documents([Document(page_content=text, metadata={"source": source})])
        vs.save_local(INDEX_DIR)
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
SLACK_BREVITY_NOTE = (
    "\n\nIMPORTANT: this reply goes into a Slack alert and overrides any instruction above to be "
    "comprehensive or to cover several numbered sections. Write at most 100 words: two or three short "
    "bullets on the cause and the fix, no headings, no business-impact section, and a code snippet "
    "only if it is essential."
)

# Repeats of the same error (same fingerprint) are logged every time but only
# alerted once per window; the next alert reports how many were held back. State
# is in memory, so a restart starts a fresh window. 0 disables grouping.
ALERT_WINDOW_SECONDS = int(os.getenv("ALERT_WINDOW_SECONDS", "600"))
_alert_state = {}   # fingerprint -> {"last": monotonic time of last alert, "suppressed": count since}
_alert_state_lock = threading.Lock()

def claim_alert_slot(fp: str):
    """(send_now, suppressed_since_last_alert). A False means this repeat was counted and held back."""
    if ALERT_WINDOW_SECONDS <= 0:
        return True, 0
    now = time.monotonic()
    with _alert_state_lock:
        state = _alert_state.get(fp)
        if state and now - state["last"] < ALERT_WINDOW_SECONDS:
            state["suppressed"] += 1
            return False, 0
        held_back = state["suppressed"] if state else 0
        _alert_state[fp] = {"last": now, "suppressed": 0}
        if len(_alert_state) > 1000:   # drop expired entries so this can't grow forever
            for key in [k for k, v in _alert_state.items() if now - v["last"] >= ALERT_WINDOW_SECONDS]:
                del _alert_state[key]
        return True, held_back

def slack_time(dt):
    """Slack renders this in each viewer's own timezone."""
    return f"<!date^{int(dt.timestamp())}^{{date_short_pretty}} {{time}}|{dt:%b %d %H:%M}>"

# The LLM + Slack steps take seconds, so they run off the request thread.
_alert_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alert")

def _analyze_and_alert(category, severity, auto_fixable, error_code, source, error_msg,
                       error_id=None, fp=None, held_back=0):
    try:
        safe_msg = normalize_error(error_msg)   # no emails / row values sent to OpenAI or stored
        context, history_lines = "", []
        try:
            count, first_seen = db_fetch("SELECT count(*), min(created_at) FROM error_logs WHERE fingerprint = %s", (fp,))[0]
            if count > 1:
                line = f"🔁 *Seen {count}×* since {slack_time(first_seen)}"
                if held_back:
                    line += f" · {held_back} repeat alert{'s' if held_back != 1 else ''} held back"
                history_lines.append(line)
            else:
                history_lines.append("🆕 *First time this error has been seen*")
        except Exception as e:
            print("Could not load occurrence history:", e)
        explanation = "_Automated analysis is unavailable right now; see the server logs._"
        try:
            # Look up similar past errors *before* indexing this one, or the
            # error would always be retrieved as its own "similar past error".
            similar = retrieve_docs(safe_msg)
            context = "\n\n".join(similar)
            try:
                match = describe_similar(safe_msg, similar)
                if match:
                    text, n, last = match
                    history_lines.append(f"🔎 *Similar past error:* `{slack_escape(text[:90])}` (seen {n}×, last {slack_time(last)})")
            except Exception as e:
                print("Could not describe similar errors:", e)
            index_error(safe_msg, source)
            explanation = clip_for_slack(markdown_to_slack(
                generate_answer(get_category_specific_prompt(category, safe_msg) + SLACK_BREVITY_NOTE, context)))
        except Exception as e:
            print("Error analysis failed:", e)

        suffix = f"?error={error_id}" if error_id else ""
        post = send_slack_message(build_slack_payload(
            category, severity, auto_fixable, error_code, source, error_msg, explanation,
            history_lines=history_lines,
            dashboard_link=f"{APP_URL}/{suffix}",
            reply_hint=bool(error_id),          # a reply can only be matched to a logged error
        ))
        if post and post["via"] == "bot" and error_id:
            # Link the thread first: a reply can arrive within a second of the alert appearing.
            # The permalink only serves the dashboard, so it is fetched afterwards.
            link_alert(error_id, post["channel"], post["ts"])
            permalink = slack_permalink(post["channel"], post["ts"])
            if permalink:
                save_alert_permalink(error_id, permalink)
    except Exception as e:   # never let a background failure vanish silently
        print("Alert pipeline failed:", e)

def handle_error_intelligently(error_msg: str, error_code: str, source: str = "unknown", pgcode: str = None,
                               wait: bool = False, error_id: int = None):
    """Classify the error (instant, rule-based) and queue the explanation + Slack alert,
    unless the same error was already alerted within the grouping window.
    Pass wait=True to block until the alert has been sent (used by tests)."""
    category, severity, auto_fixable = categorize_error(error_msg, error_code, pgcode)
    fp = fingerprint(error_msg)
    send, held_back = claim_alert_slot(fp)
    if send:
        future = _alert_executor.submit(_analyze_and_alert, category, severity, auto_fixable, error_code,
                                        source, error_msg, error_id, fp, held_back)
        if wait:
            future.result()
    return category, severity, auto_fixable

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

def report_db_error(e: Exception, source: str, action: str):
    """Log a database error, classify it, queue the Slack alert and build the API response.
    `action` is a phrase such as "inserting employee (...)" used in lock messages."""
    conn = get_conn()
    try:
        conn.rollback()
    except Exception:
        pass   # connection already closed; logging below will fail and be reported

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
        error_msg = f"Table lock detected while {action}: {primary}"
    else:
        error_msg = str(e)

    category, severity, auto_fixable = categorize_error(error_msg, error_code, pgcode)
    error_id = None
    try:
        with conn.cursor() as cur:    # Log the error in the error_logs table
            cur.execute(
                "INSERT INTO error_logs (error_code, error_message, source, severity, pgcode, fingerprint) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id;",
                (error_code, error_msg, source, severity, pgcode, fingerprint(error_msg)))
            error_id = cur.fetchone()[0]
        conn.commit()
    except Exception as log_err:   # e.g. the database itself is down: still alert
        print("Could not write to error_logs:", log_err)
        try:
            conn.rollback()
        except Exception:
            pass

    handle_error_intelligently(error_msg, error_code, source, pgcode=pgcode, error_id=error_id)
    status, message = RESPONSE_BY_CATEGORY.get(category, (500, "Unexpected error. Logged in error_logs."))
    return jsonify({"error": message, "category": category, "severity": severity}), status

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
        focus, search_for = "", normalize_error(question)
        if error_id is not None:
            cur.execute("SELECT * FROM error_logs WHERE id = %s;", (error_id,))
            row = cur.fetchone()
            if not row:
                return f"I can't find error #{error_id}. It may have been cleared from the database."
            category, severity, _ = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
            cur.execute("SELECT count(*) FROM error_logs WHERE fingerprint = %s;", (row['fingerprint'],))
            seen = max(cur.fetchone()[0], 1)        # rows from before fingerprints existed match nothing
            search_for = normalize_error(row['error_message'])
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
    return generate_answer(prompt, "\n\n".join(retrieve_docs(search_for)))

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

@app.route('/employees', methods=['GET'])
def get_employees():    # view records of all employees
    try:
        with get_conn().cursor(cursor_factory=psycopg2.extras.DictCursor) as cur: # use DictCursor to get rows as dictionaries
            cur.execute("SELECT * FROM employee ORDER BY id;")
            rows = cur.fetchall()
            return jsonify([dict(r) for r in rows]), 200   #successfully return the rows as a list of dictionaries
    except Exception as e:
        return report_db_error(e, "get_employees", "listing employees")

@app.route('/add-employee', methods=['POST'])
def add_employee():  # add a new employee to the database
    data, problems = validate_employee(request.get_json(silent=True))
    if problems:   # bad input is the caller's mistake, not a system error: no log, no alert
        detail = "; ".join(p if f == "body" else f"{f} {p}" for f, p in problems.items())
        return jsonify({"error": f"Invalid input: {detail}", "fields": problems}), 400

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO employee (name, email, department) VALUES (%s, %s, %s);",
                (data["name"], data["email"], data["department"])
            )
        conn.commit()
        return jsonify({"message": "Employee added ✅"}), 201   # Created successfully
    except Exception as e:
        return report_db_error(
            e, "add_employee",
            f"inserting employee (name={data['name']!r}, email={data['email']!r}, department={data['department']!r})")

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
                SELECT id, error_code, error_message, source, created_at, pgcode, fingerprint
                FROM error_logs
                ORDER BY id DESC
                LIMIT %s;
            """, (limit,))
            rows = cur.fetchall()
            fps = [r['fingerprint'] for r in rows if r['fingerprint']]
            cur.execute("SELECT fingerprint, count(*) AS n FROM error_logs WHERE fingerprint = ANY(%s) GROUP BY fingerprint;", (fps,))
            occurrences = {r['fingerprint']: r['n'] for r in cur.fetchall()}
    except Exception as e:
        return jsonify({"error": f"Failed to fetch errors: {e}"}), 500

    errors = []
    high_count = 0
    auto_fixable_count = 0
    for row in rows:
        # Same inputs as at alert time (including the stored SQLSTATE), so the dashboard matches Slack
        category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
        if severity == "HIGH":
            high_count += 1
        if auto_fixable:
            auto_fixable_count += 1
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
        })
    return jsonify({
        "errors": errors,
        "total": total,
        "high_severity_recent": high_count,
        "auto_fixable_recent": auto_fixable_count,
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
    except Exception as e:
        return jsonify({"error": f"Failed to fetch error: {e}"}), 500

    category, severity, auto_fixable = categorize_error(row['error_message'], row['error_code'], row['pgcode'])
    similar = []
    try:    # needs an embedding call; the detail view is still useful without it
        safe = normalize_error(row['error_message'])
        texts = [t for t in retrieve_docs(safe) if t != safe]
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
    }), 200

def start_slack_bot():
    """Connect @SelfHeal to Slack. Alerts still go out (by bot or webhook) if this fails."""
    if not (SLACK_BOT_TOKEN and SLACK_APP_TOKEN):
        print("ℹ️  SLACK_BOT_TOKEN / SLACK_APP_TOKEN not set: @SelfHeal won't answer replies.")
        return
    try:
        import slack_bot
        slack_bot.start(SLACK_BOT_TOKEN, SLACK_APP_TOKEN, answer_bot_question, find_alert_error)
    except Exception as e:
        print("⚠️  Could not connect @SelfHeal to Slack:", e)

if __name__ == '__main__':
    # Debug mode runs this file twice: a file watcher, and the server it restarts on changes,
    # which has WERKZEUG_RUN_MAIN set. Only the server connects the bot, or it would answer twice.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_slack_bot()
    app.run(debug=True, port=PORT)
