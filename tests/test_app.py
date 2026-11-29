"""Integration tests: need a throwaway Postgres. Skipped unless TEST_DATABASE_URL is set, e.g.

    createdb self_healing_test
    TEST_DATABASE_URL=postgresql://localhost/self_healing_test python3 -m pytest

Never point this at a database you care about: tables are emptied between tests.
OpenAI and Slack are never called (the alert step is replaced with a recorder).
"""
import os
import threading
import time
import psycopg2
import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")

if TEST_DB:
    os.environ.update(DATABASE_URL=TEST_DB, SLACK_WEBHOOK="http://127.0.0.1:9/unused", OPENAI_API_KEY="sk-test",
                      SLACK_BOT_TOKEN="", SLACK_APP_TOKEN="", SLACK_CHANNEL="")   # "" keeps .env values out
    os.environ.pop("CORS_ORIGINS", None)
    with psycopg2.connect(TEST_DB) as _c, _c.cursor() as _cur:
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS employee (id SERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
                department TEXT, joining_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS error_logs (id SERIAL PRIMARY KEY, error_code TEXT, error_message TEXT NOT NULL,
                source TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, severity TEXT);""")
    import db_app
    REAL_ANALYZE_AND_ALERT = db_app._analyze_and_alert


class SyncExecutor:
    def submit(self, fn, *args):
        from concurrent.futures import Future
        f = Future(); f.set_result(fn(*args)); return f


@pytest.fixture
def client(monkeypatch):
    alerts, recoveries = [], []
    monkeypatch.setattr(db_app, "_analyze_and_alert", lambda *a: alerts.append(a))
    monkeypatch.setattr(db_app, "_post_recovered", lambda *a: recoveries.append(a))
    monkeypatch.setattr(db_app, "_alert_executor", SyncExecutor())   # run alerts inline so tests are deterministic
    db_app._alert_state.clear()
    db_app._similar_cache.clear()
    db_app._alert_channels.clear()
    db_app._not_alert_channels.clear()
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("TRUNCATE employee, error_logs, resolutions RESTART IDENTITY")
    c = db_app.app.test_client()
    c.alerts, c.recoveries = alerts, recoveries
    return c


def add(client, **body):
    return client.post("/api/employees", json=body)


def test_add_and_list(client):
    assert add(client, name="Ann", email="Ann@X.com", department="Eng").status_code == 201
    rows = client.get("/api/employees").get_json()
    assert [r["email"] for r in rows] == ["ann@x.com"]          # lower-cased


def test_duplicate_email_is_409_logged_and_alerted(client):
    add(client, name="Ann", email="ann@x.com")
    r = add(client, name="Ann2", email="ann@x.com")
    assert r.status_code == 409 and r.get_json()["category"] == "DUPLICATE_DATA"
    err = client.get("/api/errors").get_json()
    assert err["total"] == 1 and err["errors"][0]["error_code"] == "DUPLICATE_KEY"
    assert len(client.alerts) == 1 and client.alerts[0][0] == "DUPLICATE_DATA"
    assert client.alerts[0][9] == 1                                   # attempts: a duplicate is never retried


@pytest.mark.parametrize("body", [
    {}, {"name": "", "email": "a@b.co"}, {"name": "x", "email": "nope"}, {"name": ["a"], "email": "a@b.co"},
    {"name": "x" * 201, "email": "a@b.co"}, {"name": "x"},
])
def test_invalid_input_is_400_and_not_treated_as_a_system_error(client, body):
    r = add(client, **body)
    assert r.status_code == 400 and "error" in r.get_json()
    assert client.get("/api/errors").get_json()["total"] == 0 and client.alerts == []


def test_non_json_body_gets_json_error(client):
    r = client.post("/api/employees", data="x=1")
    assert r.status_code in (400, 415) and "error" in r.get_json()


def test_database_not_null_violation_is_not_called_a_duplicate(client):
    # bypass validation to reach the database constraint
    with db_app.app.test_request_context():
        try:
            conn = db_app.get_conn()
            with conn.cursor() as cur:
                cur.execute("INSERT INTO employee (name, email) VALUES (NULL, 'z@z.co')")
        except psycopg2.Error as e:
            resp, status = db_app.report_db_error(e, "test", "inserting")
        else:
            pytest.fail("expected NOT NULL violation")
    assert status == 422 and resp.get_json()["category"] == "CONSTRAINT_VIOLATION"
    logged = client.get("/api/errors").get_json()["errors"][0]
    assert logged["error_code"] == "NOT_NULL_VIOLATION" and logged["category"] == "CONSTRAINT_VIOLATION"


def test_concurrent_adds_lose_nothing(client):
    """Regression: with one shared connection, requests rolled each other back and rows vanished."""
    n, statuses = 40, []
    def worker(i):
        statuses.append(db_app.app.test_client().post(
            "/api/employees", json={"name": f"P{i}", "email": f"p{i}@x.com", "department": "Eng"}).status_code)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert statuses == [201] * n
    assert len(client.get("/api/employees").get_json()) == n


def test_lock_timeout_is_503_and_reads_report_too(client):
    holder = psycopg2.connect(TEST_DB)
    try:
        with holder.cursor() as cur:
            cur.execute("LOCK TABLE employee IN ACCESS EXCLUSIVE MODE")
        t0 = time.time()
        r = add(client, name="L", email="l@x.com")
        assert r.status_code == 503 and r.get_json()["category"] == "LOCK_CONTENTION"
        assert 6 < time.time() - t0 < 10                         # 3 tries of 2s plus 0.5s and 1s pauses, not a hang
        r = client.get("/api/employees")                         # reads are reported and alerted too
        assert r.status_code == 503
    finally:
        holder.rollback(); holder.close()
    assert [a[0] for a in client.alerts] == ["LOCK_CONTENTION", "LOCK_CONTENTION"]
    assert [a[9] for a in client.alerts] == [3, 3]                   # the alert says retries didn't help
    assert client.recoveries == []
    assert client.get("/api/employees").status_code == 200       # and the app recovers


def test_chat_page_and_query_box_are_gone(client):
    """Questions are asked in Slack now; the old web chat and its SQL box must not linger."""
    assert client.get("/chat").status_code == 404
    assert client.post("/api/chat", json={"question": "hi"}).status_code == 404
    assert client.post("/api/db-query", json={"query": "SELECT 1"}).status_code == 404


def test_no_cors_headers_for_foreign_origins(client):
    r = client.get("/api/errors", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in r.headers


class FakeDoc:
    def __init__(self, content, **meta):
        self.page_content, self.metadata = content, meta

class FakeStore:
    def __init__(self, docs): self.docs = docs; self.saved = 0
    @property
    def docstore(self):
        class D: pass
        d = D(); d._dict = {i: x for i, x in enumerate(self.docs)}
        return d
    def similarity_search_with_score(self, q, k=4): return self.results
    def add_documents(self, docs): self.docs += docs
    def save_local(self, path): self.saved += 1


def test_retrieval_drops_seed_far_and_duplicate_documents(monkeypatch):
    store = FakeStore([])
    store.results = [(FakeDoc("init"), 0.0), (FakeDoc("seeded", seed=True), 0.0), (FakeDoc("same error"), 0.1),
                     (FakeDoc("same error"), 0.1), (FakeDoc("related"), 0.4), (FakeDoc("different"), 0.9)]
    monkeypatch.setattr(db_app, "get_vectorstore", lambda: store)
    assert db_app.retrieve_context("q") == "same error\n\nrelated"


def test_index_error_skips_exact_duplicates(monkeypatch):
    store = FakeStore([FakeDoc("already here")])
    monkeypatch.setattr(db_app, "get_vectorstore", lambda: store)
    assert db_app.index_error("already here", "t") is False and store.saved == 0
    assert db_app.index_error("new one", "t") is True and store.saved == 1


def test_repeats_are_all_logged_but_alerted_once_per_window(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 600)
    add(client, name="Ann", email="ann@x.com")
    for _ in range(3):
        assert add(client, name="Dup", email="ann@x.com").status_code == 409
    assert client.get("/api/errors").get_json()["total"] == 3          # every one is logged
    assert len(client.alerts) == 1                                     # but only one alert goes out
    assert client.get("/api/errors").get_json()["errors"][0]["occurrences"] == 3


def test_next_alert_reports_how_many_were_held_back(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 600)
    add(client, name="Ann", email="ann@x.com")
    for _ in range(3):
        add(client, name="Dup", email="ann@x.com")
    for state in db_app._alert_state.values():
        state["last"] -= 601                                           # the window passes
    add(client, name="Dup", email="ann@x.com")
    assert len(client.alerts) == 2
    assert client.alerts[1][8] == 2                                    # held_back: the 2 repeats between the alerts


def test_different_errors_are_not_grouped_together(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 600)
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com")
    with db_app.app.test_request_context():       # a different error: NOT NULL
        try:
            with db_app.get_conn().cursor() as cur:
                cur.execute("INSERT INTO employee (name, email) VALUES (NULL, 'q@q.co')")
        except psycopg2.Error as e:
            db_app.report_db_error(e, "test", "inserting")
    assert [a[0] for a in client.alerts] == ["DUPLICATE_DATA", "CONSTRAINT_VIOLATION"]


def test_grouping_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 0)
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    assert len(client.alerts) == 2


def test_alert_carries_the_error_id_for_deep_links(client):
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com")
    args = client.alerts[0]
    assert args[6] == 1 and args[7]                                    # error_id, fingerprint


def test_error_detail_endpoint(client, monkeypatch):
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: [])    # no OpenAI call
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    d = client.get("/api/errors/2").get_json()
    assert d["category"] == "DUPLICATE_DATA" and d["occurrences"] == 2 and d["pgcode"] == "23505"
    assert "ann@x.com" in d["error_message"] and d["similar"] == []
    assert client.get("/api/errors/999").status_code == 404




def test_errors_endpoint_limit(client):
    add(client, name="Ann", email="ann@x.com")
    for _ in range(5):
        add(client, name="Dup", email="ann@x.com")
    assert len(client.get("/api/errors").get_json()["errors"]) == 5
    assert len(client.get("/api/errors?limit=2").get_json()["errors"]) == 2
    assert len(client.get("/api/errors?limit=999999").get_json()["errors"]) == 5   # capped, not an error
    assert client.get("/api/errors?limit=abc").status_code == 200                  # bad value falls back to the default


# --- Posting alerts: the bot first, the webhook as a backup ---------------------------------

class FakeWebClient:
    def __init__(self, fail=False):
        self.fail, self.posted = fail, []

    def chat_postMessage(self, channel, text, attachments=None):
        if self.fail:
            raise RuntimeError("invalid_auth")
        self.posted.append({"channel": channel, "text": text, "attachments": attachments})
        return {"ok": True, "channel": "C1", "ts": "1700000000.000100"}

    def chat_getPermalink(self, channel, message_ts):
        return {"ok": True, "permalink": f"https://slackers.slack.com/archives/{channel}/p{message_ts.replace('.', '')}"}


@pytest.fixture
def webhook(monkeypatch):
    sent = []
    class R: ok = True; status_code = 200; text = "ok"
    monkeypatch.setattr(db_app.requests, "post", lambda url, json, timeout: sent.append(json) or R())
    return sent


def alert_payload(interactive=True):
    return db_app.build_slack_payload(category="DUPLICATE_DATA", severity="LOW", error_msg="duplicate key",
                                      analysis="explained", source="add_employee", error_id=7, interactive=interactive)


def test_bot_posts_the_alert_and_reports_where(monkeypatch, webhook):
    bot = FakeWebClient()
    monkeypatch.setattr(db_app, "slack_client", bot)
    monkeypatch.setattr(db_app, "SLACK_CHANNEL", "#all-slackers")
    post = db_app.send_slack_message(alert_payload())
    assert post == {"via": "bot", "channel": "C1", "ts": "1700000000.000100"}
    assert db_app.slack_permalink("C1", "1700000000.000100") == "https://slackers.slack.com/archives/C1/p1700000000000100"
    assert bot.posted[0]["channel"] == "#all-slackers" and webhook == []
    assert "Reply in this thread" in str(bot.posted[0]["attachments"]), "a bot alert invites replies"


def test_webhook_takes_over_with_its_own_version_when_the_bot_fails(monkeypatch, webhook):
    monkeypatch.setattr(db_app, "slack_client", FakeWebClient(fail=True))
    monkeypatch.setattr(db_app, "SLACK_CHANNEL", "#all-slackers")
    assert db_app.send_slack_message(alert_payload(), alert_payload(interactive=False)) == {"via": "webhook"}
    blocks = str(webhook[0]["attachments"][0]["blocks"])
    assert "Reply in this thread" not in blocks                                      # nobody would answer a reply
    assert "'resolve'" not in blocks and "full_error" not in blocks                   # nor handle a button click


def test_without_a_bot_token_alerts_use_the_webhook(monkeypatch, webhook):
    monkeypatch.setattr(db_app, "slack_client", None)
    assert db_app.send_slack_message("plain") == {"via": "webhook"}
    assert webhook == [{"text": "plain"}]


def test_a_lost_alert_is_reported_as_none(monkeypatch):
    monkeypatch.setattr(db_app, "slack_client", None)
    class R: ok = False; status_code = 404; text = "no_service"
    monkeypatch.setattr(db_app.requests, "post", lambda url, json, timeout: R())
    assert db_app.send_slack_message("plain") is None


# --- Linking the alert to its error (what thread replies and "Open in Slack" rely on) ---------

def run_real_alert(monkeypatch, error_id, post_result, permalink=None):
    monkeypatch.setattr(db_app, "slack_permalink", lambda channel, ts: permalink)
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: [])
    monkeypatch.setattr(db_app, "index_error", lambda text, source: True)
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: "explained")
    monkeypatch.setattr(db_app, "send_slack_message", lambda payload, webhook_payload=None: post_result)
    REAL_ANALYZE_AND_ALERT("DUPLICATE_DATA", "LOW", True, "DUPLICATE_KEY", "add_employee",
                           "duplicate key value violates unique constraint", error_id, "fp")


def test_a_bot_alert_is_linked_to_its_error(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    run_real_alert(monkeypatch, 1, {"via": "bot", "channel": "C1", "ts": "1700000000.000100"},
                   permalink="https://slackers.slack.com/archives/C1/p1700000000000100")
    assert db_app.find_alert_error("C1", "1700000000.000100") == 1             # thread replies find the error
    assert db_app.find_alert_error("C1", "1.0") is None
    detail = client.get("/api/errors/1").get_json()
    assert detail["slack_url"] == "https://slackers.slack.com/archives/C1/p1700000000000100"


def test_a_repeat_held_back_by_grouping_links_to_the_alert_that_was_sent(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com"); add(client, name="Dup", email="bob@x.com")   # bob@x.com is fine
    add(client, name="Dup", email="ann@x.com")                                               # error #2: a repeat
    run_real_alert(monkeypatch, 1, {"via": "bot", "channel": "C1", "ts": "1.0"}, permalink="https://s/p1")
    assert client.get("/api/errors/2").get_json()["slack_url"] == "https://s/p1"


def test_a_webhook_alert_has_no_slack_link(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    run_real_alert(monkeypatch, 1, {"via": "webhook"})
    assert client.get("/api/errors/1").get_json()["slack_url"] is None


# --- The answer builder the bot uses ----------------------------------------------------------

@pytest.fixture
def prompt_seen(monkeypatch):
    seen = {}
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: seen.setdefault("search", q) and ["a similar past error"])
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: seen.update(prompt=q, context=c) or "the answer")
    db_app._schema_summary = None
    return seen


def test_answer_is_about_the_alert_error_and_openai_never_sees_personal_data(client, prompt_seen):
    add(client, name="Annabel Smith", email="annabel@x.com"); add(client, name="Dup", email="annabel@x.com")
    answer = db_app.answer_bot_question("why did annabel@x.com fail?", error_id=1,
                                        history=[{"role": "user", "content": "earlier: mail bob@y.com"},
                                                 {"role": "assistant", "content": "earlier answer"}])
    prompt = prompt_seen["prompt"]
    assert answer == "the answer"
    assert "annabel@x.com" not in prompt and "bob@y.com" not in prompt and "<email>" in prompt
    assert "Annabel Smith" not in prompt                                       # no employee rows
    assert "error #1" in prompt and "DUPLICATE_DATA" in prompt                 # the alert's error is the focus
    assert "employee(id integer, name text, email text" in prompt              # real schema for SQL
    assert "User: earlier: mail <email>" in prompt and "Assistant: earlier answer" in prompt
    assert "150 words" in prompt                                               # short by default
    assert prompt_seen["context"] == "a similar past error"


def test_general_question_includes_recent_errors_masked(client, prompt_seen):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    db_app.answer_bot_question("what broke today?")
    prompt = prompt_seen["prompt"]
    assert "Recent errors" in prompt and "ann@x.com" not in prompt and "specific error" not in prompt


def test_answer_about_a_missing_error_says_so_without_calling_openai(client, monkeypatch):
    monkeypatch.setattr(db_app, "generate_answer", lambda *a: pytest.fail("LLM should not be called"))
    assert "can't find error #99" in db_app.answer_bot_question("why?", error_id=99)


def test_a_reply_is_matched_even_if_the_slack_link_cannot_be_fetched(client, monkeypatch):
    """The thread is linked as soon as the alert is posted; the permalink is only for the dashboard."""
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    run_real_alert(monkeypatch, 1, {"via": "bot", "channel": "C1", "ts": "5.0"}, permalink=None)
    assert db_app.find_alert_error("C1", "5.0") == 1


def test_quoted_values_in_questions_are_masked_and_empty_errors_dont_break_answers(client, prompt_seen):
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("INSERT INTO error_logs (error_code, error_message, source) VALUES ('X', '', 'test')")
    db_app.answer_bot_question("why did '4111-1111-1111-1111' fail?",
                               history=[{"role": "user", "content": "card '4111-1111-1111-1111'"}])
    assert "4111" not in prompt_seen["prompt"]


def test_an_error_from_before_fingerprints_is_not_called_unseen(client, prompt_seen):
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("INSERT INTO error_logs (error_code, error_message, source) VALUES ('X', 'old error', 'test')")
    db_app.answer_bot_question("why?", error_id=1)
    assert "seen 1 time(s)" in prompt_seen["prompt"]



# --- Automatic retry --------------------------------------------------------------------------

def test_a_lock_that_clears_during_the_retries_recovers_without_an_error(client):
    holder = psycopg2.connect(TEST_DB)
    with holder.cursor() as cur:
        cur.execute("LOCK TABLE employee IN ACCESS EXCLUSIVE MODE")
    releaser = threading.Timer(2.3, holder.rollback)          # outlasts try 1 (2s), gone before try 2 (2.5s)
    releaser.start()
    try:
        r = add(client, name="Ann", email="ann@x.com")
    finally:
        releaser.join(); holder.close()
    assert r.status_code == 201 and client.alerts == []
    assert len(client.recoveries) == 1 and client.recoveries[0][3] == 2      # recovered on try 2
    logged = client.get("/api/errors").get_json()
    assert logged["errors"][0]["status"] == "recovered" and logged["errors"][0]["attempts"] == 2
    assert logged["recovered_recent"] == 1 and logged["open_recent"] == 0


def flaky_insert(monkeypatch, *failures):
    """Make the first tries of an insert fail with the given exceptions, then run it for real."""
    real, left = db_app._insert_employee, list(failures)
    def insert(conn, data):
        if left:
            raise left.pop(0)
        return real(conn, data)
    monkeypatch.setattr(db_app, "_insert_employee", insert)
    monkeypatch.setattr(db_app, "RETRY_PAUSES", (0.01, 0.01))


def test_a_dropped_connection_is_retried_on_a_fresh_connection(client, monkeypatch):
    flaky_insert(monkeypatch, psycopg2.OperationalError("server closed the connection unexpectedly"))
    assert add(client, name="Ann", email="ann@x.com").status_code == 201
    assert client.recoveries[0][0] == "CONNECTION_ISSUE" and client.alerts == []


def test_a_duplicate_after_a_dropped_connection_means_the_first_try_was_saved(client, monkeypatch):
    """The connection can drop after the database committed. The retry then hits our own row."""
    add(client, name="Ann", email="ann@x.com")
    flaky_insert(monkeypatch, psycopg2.OperationalError("server closed the connection unexpectedly"))
    assert add(client, name="Ann", email="ann@x.com").status_code == 201
    assert client.alerts == []


def test_recovered_notes_are_grouped_apart_from_failure_alerts(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 600)
    for i in range(2):
        flaky_insert(monkeypatch, psycopg2.OperationalError("server closed the connection unexpectedly"))
        add(client, name="P", email=f"p{i}@x.com")
    assert len(client.recoveries) == 1                                     # the second was counted, not posted


# --- Resolving --------------------------------------------------------------------------------

def three_duplicates_two_alerts(client, monkeypatch):
    """Error #1 gets its own alert; later #2 is alerted and #3 is grouped under it."""
    monkeypatch.setattr(db_app, "ALERT_WINDOW_SECONDS", 600)
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: [])     # the detail view's lookup: no OpenAI
    add(client, name="Ann", email="ann@x.com")
    add(client, name="Dup", email="ann@x.com")
    for state in db_app._alert_state.values():
        state["last"] -= 601
    add(client, name="Dup", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    assert [a[6] for a in client.alerts] == [1, 2]


def statuses(client):
    return {e["id"]: e["status"] for e in client.get("/api/errors").get_json()["errors"]}


def test_resolving_covers_the_alert_and_its_grouped_repeats_but_nothing_older(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    assert db_app.resolve_alert(2, "U1", "sid", "added an email check") is True
    assert statuses(client) == {1: "open", 2: "resolved", 3: "resolved"}
    detail = client.get("/api/errors/3").get_json()
    assert detail["resolution"]["by"] == "sid" and detail["resolution"]["note"] == "added an email check"
    assert client.get("/api/errors").get_json()["open_recent"] == 1


def test_an_alert_is_resolved_only_once(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    assert db_app.resolve_alert(2, "U1", "sid", "first") is True
    assert db_app.resolve_alert(2, "U2", "bob", "second") is False
    assert client.get("/api/errors/2").get_json()["resolution"]["by"] == "sid"


# --- Remembered fixes -------------------------------------------------------------------------

def capture_alert(monkeypatch, similar=()):
    seen = {}
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: list(similar))
    monkeypatch.setattr(db_app, "index_error", lambda text, source: True)
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: seen.update(prompt=q, context=c) or seen.get("reply", "explained"))
    monkeypatch.setattr(db_app, "send_slack_message", lambda payload, webhook_payload=None:
                        seen.update(payload=payload, webhook_payload=webhook_payload) or {"via": "webhook"})
    return seen


def test_a_new_alert_shows_the_last_fix_and_the_ai_sees_it_masked(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    db_app.resolve_alert(2, "U1", "sid", "blocked repeat signups from bob@y.com")
    add(client, name="Dup", email="ann@x.com")                               # error #4, grouped: alert it by hand
    seen = capture_alert(monkeypatch)
    REAL_ANALYZE_AND_ALERT("DUPLICATE_DATA", "LOW", False, "DUPLICATE_KEY", "add_employee",
                           client.get("/api/errors/4").get_json()["error_message"], 4,
                           db_app.fingerprint(client.get("/api/errors/4").get_json()["error_message"]))
    blocks = str(seen["payload"]["attachments"][0]["blocks"])
    assert "Fixed before" in blocks and "sid" in blocks and "blocked repeat signups" in blocks
    assert "blocked repeat signups from <email>" in seen["context"] and "bob@y.com" not in seen["context"]


def test_fixes_for_similar_errors_reach_the_ai_but_not_the_alert(client, monkeypatch):
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        other = 'null value in column "name" violates not-null constraint'
        cur.execute("INSERT INTO error_logs (error_code, error_message, source, fingerprint) VALUES (%s, %s, %s, %s)",
                    ("NOT_NULL_VIOLATION", other, "add_employee", db_app.fingerprint(other)))
    db_app.resolve_alert(1, "U1", "sid", "made name required in the form")
    seen = capture_alert(monkeypatch, similar=[db_app.normalize_error(other)])
    REAL_ANALYZE_AND_ALERT("CONSTRAINT_VIOLATION", "MEDIUM", False, "NOT_NULL_VIOLATION", "add_employee",
                           'null value in column "email" violates not-null constraint', None, "fp-email")
    assert "made name required in the form" in seen["context"] and "similar" in seen["context"].lower()
    assert "Fixed before" not in str(seen["payload"])


def test_the_bot_answers_with_past_fixes_in_mind(client, monkeypatch, prompt_seen):
    three_duplicates_two_alerts(client, monkeypatch)
    db_app.resolve_alert(2, "U1", "sid", "added an email check for ann@x.com")
    db_app.answer_bot_question("how did we fix this last time?", error_id=3)
    sent = prompt_seen["prompt"] + prompt_seen["context"]
    assert "added an email check for <email>" in prompt_seen["context"] and "ann@x.com" not in sent


def test_a_duplicate_after_a_dropped_connection_is_still_a_duplicate_if_the_row_is_someone_elses(client, monkeypatch):
    add(client, name="Alice", email="alice@x.com", department="Eng")
    flaky_insert(monkeypatch, psycopg2.OperationalError("server closed the connection unexpectedly"))
    r = add(client, name="Mallory", email="alice@x.com", department="Sales")
    assert r.status_code == 409 and len(client.alerts) == 1


def test_an_error_after_resolving_gets_a_fresh_alert_not_a_hidden_repeat(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    db_app.resolve_alert(2, "U1", "sid", "fixed")
    add(client, name="Dup", email="ann@x.com")                        # within the 10-minute window
    assert [a[6] for a in client.alerts] == [1, 2, 4]                 # #4 alerted again, not grouped under #2


def test_repeats_grouped_under_an_alert_are_linked_to_it(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("SELECT id, alert_id FROM error_logs ORDER BY id")
        assert cur.fetchall() == [(1, None), (2, None), (3, 2)]


def test_a_failed_reconnect_counts_as_a_failed_try_and_is_still_alerted(client, monkeypatch):
    monkeypatch.setattr(db_app, "RETRY_PAUSES", (0.01, 0.01))
    real_get_conn, calls = db_app.get_conn, {"n": 0}
    def get_conn():
        calls["n"] += 1
        if 2 <= calls["n"] <= 4:                                       # the database is gone while retrying
            raise psycopg2.OperationalError("could not connect to server: Connection refused")
        return real_get_conn()
    monkeypatch.setattr(db_app, "get_conn", get_conn)
    flaky_insert(monkeypatch, psycopg2.OperationalError("server closed the connection unexpectedly"))
    r = add(client, name="Ann", email="ann@x.com")
    assert r.status_code == 503 and client.alerts and client.alerts[0][0] == "CONNECTION_ISSUE"
    assert client.alerts[0][9] == 3


def test_bot_answers_even_if_past_fixes_cannot_be_loaded(client, prompt_seen, monkeypatch):
    def broken(*a):
        raise RuntimeError("relation resolutions does not exist")
    monkeypatch.setattr(db_app, "fixes_context", broken)
    assert db_app.answer_bot_question("what broke today?") == "the answer"



# --- The new alert template ------------------------------------------------------------------

AI_REPLY = """Title: Duplicate email in add_employee
Cause: An employee with this email already exists.
Fix:
- Check for the email before inserting"""


def analyze(monkeypatch, error_id, msg, fp=None, reply=AI_REPLY, similar=()):
    seen = capture_alert(monkeypatch, similar=similar)
    seen["reply"] = reply
    REAL_ANALYZE_AND_ALERT("DUPLICATE_DATA", "LOW", False, "DUPLICATE_KEY", "add_employee", msg, error_id,
                           fp or db_app.fingerprint(msg))
    return seen


DUP = 'duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(ann@x.com) already exists.'


def test_the_alert_uses_the_ai_title_and_stores_it(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: [])
    seen = analyze(monkeypatch, 1, DUP)
    assert seen["payload"]["text"] == "🟡 *Duplicate email in add_employee* · Low"
    assert "*Cause*" in str(seen["payload"]) and "ann@x.com" in str(seen["payload"])        # Slack shows the real value
    assert "Title:" in seen["prompt"] and "Cause:" in seen["prompt"]                          # the AI was asked for the format
    assert "PostgreSQL" in seen["prompt"]                                   # or it suggests MySQL commands
    assert client.get("/api/errors/1").get_json()["title"] == "Duplicate email in add_employee"


def test_without_the_ai_the_title_comes_from_the_rules(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    seen = capture_alert(monkeypatch)
    def down(q, c):
        raise RuntimeError("OpenAI is down")
    monkeypatch.setattr(db_app, "generate_answer", down)
    REAL_ANALYZE_AND_ALERT("DUPLICATE_DATA", "LOW", False, "DUPLICATE_KEY", "add_employee", DUP, 1, db_app.fingerprint(DUP))
    assert seen["payload"]["text"] == "🟡 *Duplicate data in add_employee* · Low"
    assert "unavailable" in str(seen["payload"])


def test_the_bot_and_webhook_versions_differ_only_in_bot_parts(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    seen = analyze(monkeypatch, 1, DUP)
    bot, hook = str(seen["payload"]), str(seen["webhook_payload"])
    assert "'details'" in bot and "'resolve'" in bot and "Reply in this thread" in bot
    assert "'details'" not in hook and "'resolve'" not in hook and "Reply in this thread" not in hook
    assert seen["payload"]["text"] == seen["webhook_payload"]["text"]


def test_fixed_before_links_to_the_resolved_alerts_thread_or_the_dashboard(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    db_app.link_alert(2, "C1", "2.0"); db_app.save_alert_permalink(2, "https://s/p2")
    db_app.resolve_alert(2, "U1", "sid", "added a check")
    real_msg = client.get("/api/errors/3").get_json()["error_message"]       # exactly what PostgreSQL said
    seen = analyze(monkeypatch, 3, real_msg)
    assert "<https://s/p2|Fixed before> by sid" in str(seen["payload"])

    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:                    # an alert that never reached Slack
        cur.execute("UPDATE error_logs SET slack_permalink = NULL")
    seen = analyze(monkeypatch, 3, real_msg)
    assert f"<{db_app.APP_URL}/?error=2|Fixed before>" in str(seen["payload"])


def test_similar_errors_link_to_their_thread_with_their_title(client, monkeypatch):
    other = 'null value in column "name" violates not-null constraint'
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("INSERT INTO error_logs (error_code, error_message, source, fingerprint, title, slack_permalink) "
                    "VALUES ('NOT_NULL_VIOLATION', %s, 'add_employee', %s, 'Missing name when adding', 'https://s/p1')",
                    (other, db_app.fingerprint(other)))
    seen = analyze(monkeypatch, None, DUP, similar=[db_app.normalize_error(other)])
    assert "Similar: <https://s/p1|#1 Missing name when adding>" in str(seen["payload"])


def test_details_for_the_popup(client, monkeypatch):
    three_duplicates_two_alerts(client, monkeypatch)
    db_app.resolve_alert(2, "U1", "sid", "added a check")
    d = db_app.error_details(3)
    assert d["id"] == 3 and "ann@x.com" in d["error_message"] and d["pgcode"] == "23505"
    assert d["category"] == "DUPLICATE_DATA" and d["auto_fixable"] is False and d["attempts"] == 1
    assert d["history"].startswith("Happened 3 times since ") and d["explanation"] is None
    assert [(who, note) for _, who, note, _ in d["fixed_before"]] == [("sid", "added a check")]
    assert db_app.error_details(99) is None


def test_details_still_open_if_past_fixes_cannot_be_loaded(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    def broken(*a, **kw):
        raise RuntimeError("relation resolutions does not exist")
    monkeypatch.setattr(db_app, "past_fixes", broken)
    assert db_app.error_details(1)["fixed_before"] == []


def test_the_alerts_analysis_is_saved_and_the_explanation_builds_on_it(client, monkeypatch, prompt_seen):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    analyze(monkeypatch, 1, DUP, reply=AI_REPLY + "\n- Return a friendly 409 to the caller")
    assert "Return a friendly 409" in db_app.error_details(1)["analysis"]
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: prompt_seen.update(prompt=q, context=c) or "the answer")
    db_app.explain_error(1)
    assert "Return a friendly 409" in prompt_seen["prompt"]


def test_resolving_refreshes_the_explanation_so_it_can_use_the_new_fix(client, monkeypatch, prompt_seen):
    three_duplicates_two_alerts(client, monkeypatch)
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: prompt_seen.update(prompt=q, context=c) or "the answer")
    db_app.explain_error(1)
    db_app.resolve_alert(2, "U1", "sid", "added an email check")
    assert db_app.error_details(1)["explanation"] is None
    db_app.explain_error(1)
    assert "added an email check" in prompt_seen["context"]


def test_details_history_counts_the_ones_that_fixed_themselves(client):
    msg = "Table lock detected while inserting employee: canceling statement due to lock timeout"
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        for recovered in (True, False):
            cur.execute("INSERT INTO error_logs (error_code, error_message, source, fingerprint, recovered, attempts) "
                        "VALUES ('LOCK_NOT_AVAILABLE', %s, 'add_employee', %s, %s, 3)", (msg, db_app.fingerprint(msg), recovered))
    assert db_app.error_details(2)["history"].endswith(": 1 failed, 1 fixed itself on retry")


def test_the_explanation_is_written_once_from_masked_text_and_saved(client, monkeypatch, prompt_seen):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    calls = []
    real = db_app.generate_answer
    monkeypatch.setattr(db_app, "generate_answer", lambda q, c: calls.append(q) or real(q, c))
    assert db_app.explain_error(1) == "the answer"
    sent = prompt_seen["prompt"] + prompt_seen["context"]
    assert "ann@x.com" not in sent and "<email>" in sent                     # OpenAI sees masked text only
    assert "PostgreSQL" in prompt_seen["prompt"]
    for heading in ("What happened", "Why it happens", "How to fix it", "How to stop it happening again"):
        assert heading in prompt_seen["prompt"]
    assert db_app.explain_error(1) == "the answer" and len(calls) == 1                     # saved, not asked again
    assert db_app.error_details(1)["explanation"] == "the answer"


def test_a_similar_link_shows_the_number_of_the_alert_it_opens(client):
    other = 'null value in column "name" violates not-null constraint'
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        for permalink in ("https://s/p1", None):                          # #1 alerted, #2 a grouped repeat
            cur.execute("INSERT INTO error_logs (error_code, error_message, source, fingerprint, slack_permalink) "
                        "VALUES ('X', %s, 's', %s, %s)", (other, db_app.fingerprint(other), permalink))
    [(sid, _, url)] = db_app.similar_errors("something else", [db_app.normalize_error(other)])
    assert (sid, url) == (1, "https://s/p1")


# --- Code scanning fixes ----------------------------------------------------------------------

@pytest.mark.parametrize("host", ["evil.example", "evil.example:5001", "attacker.localhost.example"])
def test_requests_for_another_host_name_are_refused(client, host):
    """A website can point its own domain at 127.0.0.1 (DNS rebinding); its requests carry its name."""
    r = client.get("/api/employees", headers={"Host": host})
    assert r.status_code == 400 and "host" in r.get_json()["error"].lower()


@pytest.mark.parametrize("host", ["localhost", "localhost:5001", "127.0.0.1:5001", "[::1]:5001"])
def test_local_host_names_still_work(client, host):
    assert client.get("/api/employees", headers={"Host": host}).status_code == 200


def test_an_extra_host_can_be_allowed(client, monkeypatch):
    monkeypatch.setattr(db_app, "ALLOWED_HOSTS", {"localhost", "selfheal.internal"})
    assert client.get("/api/employees", headers={"Host": "selfheal.internal:5001"}).status_code == 200


def test_api_failures_dont_return_database_details(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    def broken():
        raise psycopg2.OperationalError('connection to server at "db.internal" (10.0.0.5), port 5432 failed: password=hunter2')
    monkeypatch.setattr(db_app, "get_conn", broken)
    for path in ("/api/errors", "/api/errors/1"):
        r = client.get(path)
        assert r.status_code == 500 and "db.internal" not in r.get_data(as_text=True)
        assert "hunter2" not in r.get_data(as_text=True)


def test_opening_an_error_twice_searches_for_similar_errors_once(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    searches = []
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: searches.append(q) or [])
    client.get("/api/errors/1"); client.get("/api/errors/1")
    assert len(searches) == 1                                            # one paid embedding call, not one per click


WATCHER, SERVER = {}, {"WERKZEUG_RUN_MAIN": "true"}      # auto-reload runs two processes: a file watcher and the server


@pytest.mark.parametrize("env, expected", [
    # Default: reloads on code changes, but no in-browser debugger
    (WATCHER, {"debugger": False, "reload": True, "start_bot": False}),
    (SERVER, {"debugger": False, "reload": True, "start_bot": True}),
    # The debugger only when asked, in Flask's own spellings
    ({**SERVER, "FLASK_DEBUG": "1"}, {"debugger": True, "reload": True, "start_bot": True}),
    ({**SERVER, "FLASK_DEBUG": "true"}, {"debugger": True, "reload": True, "start_bot": True}),
    ({**SERVER, "FLASK_DEBUG": "false"}, {"debugger": False, "reload": True, "start_bot": True}),
    # Without auto-reload there is one process, so the bot starts in it
    ({"FLASK_RELOAD": "0"}, {"debugger": False, "reload": False, "start_bot": True}),
])
def test_reload_is_on_the_debugger_off_and_the_bot_starts_once(env, expected):
    assert db_app.server_settings(env) == expected


def test_a_channel_counts_as_an_alert_channel_once_an_alert_was_posted_there(client):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    assert db_app.is_alert_channel("C1") is False
    db_app.link_alert(1, "C1", "1.0")
    assert db_app.is_alert_channel("C1") is True and db_app.is_alert_channel("C2") is False


def test_the_configured_channel_id_is_an_alert_channel_before_any_alert(client, monkeypatch):
    """A fresh install has no alerts yet; the bot must still answer in its own alerts channel."""
    monkeypatch.setattr(db_app, "SLACK_CHANNEL", "C0ALERTS")
    assert db_app.is_alert_channel("C0ALERTS") is True and db_app.is_alert_channel("COTHER") is False


def test_where_the_bot_posts_an_alert_becomes_an_alert_channel(client, monkeypatch):
    class Posted:
        def chat_postMessage(self, **kw):
            return {"channel": "C0NEW", "ts": "1.0"}
    monkeypatch.setattr(db_app, "slack_client", Posted())
    db_app.send_slack_message({"text": "alert"})
    assert db_app.is_alert_channel("C0NEW") is True


def test_a_newly_indexed_error_shows_up_as_similar_right_away(client, monkeypatch):
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    found = []
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: list(found))
    client.get("/api/errors/1")
    monkeypatch.setattr(db_app, "get_vectorstore", lambda: type("VS", (), {
        "docstore": type("D", (), {"_dict": {}})(), "add_documents": lambda self, d: None, "save_local": lambda self, p: None})())
    db_app.index_error("a related error", "add_employee")
    found.append("a related error")
    assert db_app.similar_texts_cached(db_app.normalize_error(client.get("/api/errors/1").get_json()["error_message"])) == ["a related error"]
