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
    os.environ.update(DATABASE_URL=TEST_DB, SLACK_WEBHOOK="http://127.0.0.1:9/unused", OPENAI_API_KEY="sk-test")
    os.environ.pop("CORS_ORIGINS", None)
    with psycopg2.connect(TEST_DB) as _c, _c.cursor() as _cur:
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS employee (id SERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
                department TEXT, joining_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS error_logs (id SERIAL PRIMARY KEY, error_code TEXT, error_message TEXT NOT NULL,
                source TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, severity TEXT);""")
    import db_app


class SyncExecutor:
    def submit(self, fn, *args):
        from concurrent.futures import Future
        f = Future(); f.set_result(fn(*args)); return f


@pytest.fixture
def client(monkeypatch):
    alerts = []
    monkeypatch.setattr(db_app, "_analyze_and_alert", lambda *a: alerts.append(a))
    monkeypatch.setattr(db_app, "_alert_executor", SyncExecutor())   # run alerts inline so tests are deterministic
    db_app._alert_state.clear()
    with psycopg2.connect(TEST_DB) as c, c.cursor() as cur:
        cur.execute("TRUNCATE employee, error_logs RESTART IDENTITY")
    c = db_app.app.test_client()
    c.alerts = alerts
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
        assert 4 < time.time() - t0 < 12                         # the 5s lock_timeout, not a hang
        r = client.get("/api/employees")                         # reads are reported and alerted too
        assert r.status_code == 503
    finally:
        holder.rollback(); holder.close()
    assert [a[0] for a in client.alerts] == ["LOCK_CONTENTION", "LOCK_CONTENTION"]
    assert client.get("/api/employees").status_code == 200       # and the app recovers


def post_query(client, q):
    return client.post("/api/db-query", json={"query": q})


def test_db_query_allows_normal_selects(client):
    add(client, name="Ann", email="ann@x.com")
    r = post_query(client, "SELECT created_at FROM error_logs")
    assert r.status_code == 200
    r = post_query(client, "SELECT name FROM employee WHERE name LIKE '%nn%'")
    assert r.get_json()["result"] == [{"name": "Ann"}]


@pytest.mark.parametrize("q", ["SELECT pg_read_file('/etc/passwd')", "SELECT pg_sleep(8)", "SELECT 1; DROP TABLE employee"])
def test_db_query_blocks_dangerous_selects(client, q):
    assert post_query(client, q).status_code == 400


def test_database_itself_refuses_writes_even_if_the_validator_is_fooled(client, monkeypatch):
    monkeypatch.setattr(db_app, "validate_readonly_query", lambda q: (True, None))
    r = post_query(client, "INSERT INTO employee (name, email) VALUES ('h', 'h@x.com')")
    assert r.status_code == 400 and "read-only" in r.get_json()["error"]
    assert client.get("/api/employees").get_json() == []


def test_slow_query_is_cancelled_and_does_not_freeze_the_app(client, monkeypatch):
    monkeypatch.setattr(db_app, "validate_readonly_query", lambda q: (True, None))
    t0 = time.time()
    r = post_query(client, "SELECT pg_sleep(30)")
    assert r.status_code == 400 and time.time() - t0 < 10


def test_no_cors_headers_for_foreign_origins(client):
    r = client.post("/api/db-query", json={"query": "SELECT 1"}, headers={"Origin": "https://evil.example"})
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
    assert client.alerts[1][-1] == 2                                   # held_back: the 2 repeats between the alerts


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


def test_slack_payload_is_sent_as_blocks(monkeypatch):
    posted = {}
    class R: ok = True; status_code = 200; text = "ok"
    monkeypatch.setattr(db_app.requests, "post", lambda url, json, timeout: posted.update(json=json) or R())
    assert db_app.send_slack_message({"text": "hi", "attachments": []}) is True
    assert posted["json"] == {"text": "hi", "attachments": []}
    db_app.send_slack_message("plain")
    assert posted["json"] == {"text": "plain"}


def test_chat_about_a_missing_error_says_so_without_calling_the_llm(client, monkeypatch):
    monkeypatch.setattr(db_app, "generate_answer", lambda *a: pytest.fail("LLM should not be called"))
    r = client.post("/api/chat", json={"question": "Explain error #99", "error_id": 99})
    assert r.status_code == 200 and "can't find error #99" in r.get_json()["answer"]


def test_errors_endpoint_limit(client):
    add(client, name="Ann", email="ann@x.com")
    for _ in range(5):
        add(client, name="Dup", email="ann@x.com")
    assert len(client.get("/api/errors").get_json()["errors"]) == 5
    assert len(client.get("/api/errors?limit=2").get_json()["errors"]) == 2
    assert len(client.get("/api/errors?limit=999999").get_json()["errors"]) == 5   # capped, not an error
    assert client.get("/api/errors?limit=abc").status_code == 200                  # bad value falls back to the default


def test_chat_reports_what_the_answer_was_based_on(client, monkeypatch):
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: ["similar one"])
    monkeypatch.setattr(db_app, "generate_answer", lambda question, context: f"ctx={context}")
    add(client, name="Ann", email="ann@x.com"); add(client, name="Dup", email="ann@x.com")
    body = client.post("/api/chat", json={"question": "hi", "error_id": 1}).get_json()
    assert body["answer"] == "ctx=similar one"
    assert body["used"] == {"employees": 1, "errors": 1, "focus": 1, "similar": 1}
    body = client.post("/api/chat", json={"question": "hi", "include_recent": False}).get_json()
    assert body["used"]["errors"] == 0 and body["used"]["focus"] is None


def test_chat_prompt_includes_the_real_schema(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(db_app, "retrieve_docs", lambda q, k=4: [])
    monkeypatch.setattr(db_app, "generate_answer", lambda question, context: seen.update(q=question) or "ok")
    db_app._schema_summary = None
    client.post("/api/chat", json={"question": "how many per department?"})
    assert "employee(id integer, name text, email text" in seen["q"] and "error_logs(" in seen["q"]
