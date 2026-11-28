import pytest
from psycopg2 import errorcodes
from error_utils import (build_recovered_payload, mark_resolved, parse_analysis, fallback_title, short_error,
                         full_error_view, categorize_error, normalize_error, markdown_to_slack, slack_escape, clip_for_slack, build_slack_payload, fingerprint, history_text)


@pytest.mark.parametrize("pgcode,expected", [
    (errorcodes.UNIQUE_VIOLATION, ("DUPLICATE_DATA", "LOW", False)),       # a retry fails the same way
    (errorcodes.LOCK_NOT_AVAILABLE, ("LOCK_CONTENTION", "MEDIUM", True)),   # "auto-fixable" = retried automatically
    (errorcodes.DEADLOCK_DETECTED, ("LOCK_CONTENTION", "MEDIUM", True)),
    (errorcodes.NOT_NULL_VIOLATION, ("CONSTRAINT_VIOLATION", "MEDIUM", False)),
    (errorcodes.INSUFFICIENT_PRIVILEGE, ("PERMISSION_ERROR", "HIGH", False)),
    (errorcodes.TOO_MANY_CONNECTIONS, ("RESOURCE_EXHAUSTION", "HIGH", False)),
    (errorcodes.CONNECTION_FAILURE, ("CONNECTION_ISSUE", "HIGH", True)),
])
def test_sqlstate_wins_over_message_text(pgcode, expected):
    # the message deliberately points somewhere else; the SQLSTATE must decide
    assert categorize_error("something unrelated", "X", pgcode) == expected


def test_lock_timeout_message_is_not_a_connection_issue():
    msg = "Table lock detected while inserting employee: canceling statement due to lock timeout"
    assert categorize_error(msg)[0] == "LOCK_CONTENTION"


def test_lock_keyword_does_not_match_inside_block():
    assert categorize_error("current transaction is aborted, commands ignored until end of transaction block")[0] == "UNKNOWN"


def test_unknown_without_signal():
    assert categorize_error("something odd happened") == ("UNKNOWN", "MEDIUM", False)


def test_normalize_masks_emails_and_values_but_keeps_shape():
    a = normalize_error('duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(ann@x.com) already exists.')
    b = normalize_error('duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(bob@y.org) already exists.')
    assert a == b                       # same error, different people -> one index entry
    assert "@" not in a                 # nothing personal left
    assert "employee_email_key" in a    # identifiers are kept

def test_normalize_masks_quoted_values_and_failing_row():
    lock = normalize_error("while inserting employee (name='Ann', email='ann@x.com', department='Eng'): lock timeout")
    assert "Ann" not in lock and "ann@x.com" not in lock
    row = normalize_error("null value in column \"name\" violates not-null constraint\nDETAIL:  Failing row contains (3, null, a@b.co, Eng).")
    assert "a@b.co" not in row and "(<row>)" in row


class TestMarkdownToSlack:
    def test_headings_and_bold_become_slack_bold(self):
        assert markdown_to_slack("### 1. Cause\nThe **email** clashed") == "*1. Cause*\nThe *email* clashed"

    def test_bullets(self):
        assert markdown_to_slack("- one\n* two\n  - three") == "• one\n• two\n• three"

    def test_links(self):
        assert markdown_to_slack("see [docs](https://pg.org/x)") == "see <https://pg.org/x|docs>"

    def test_language_tag_removed_and_code_untouched(self):
        out = markdown_to_slack("```python\nx = **y**\n- not a bullet\n```")
        assert out == "```\nx = **y**\n- not a bullet\n```"

    def test_escapes_control_characters(self):
        assert markdown_to_slack("a<b & c>d") == "a&lt;b &amp; c&gt;d"
        assert slack_escape("<!channel>") == "&lt;!channel&gt;"

    def test_collapses_blank_lines(self):
        assert markdown_to_slack("a\n\n\n\nb") == "a\n\nb"


class TestClipForSlack:
    def test_short_text_untouched(self):
        assert clip_for_slack("short", 100) == "short"

    def test_cuts_at_a_line_boundary(self):
        out = clip_for_slack("line one\nline two\nline three", 20)
        assert out.startswith("line one\nline two") and "line three" not in out

    def test_closes_an_open_code_block(self):
        out = clip_for_slack("intro\n```\ncode 1\ncode 2\ncode 3\ncode 4", 25)
        assert out.count("```") % 2 == 0


def test_fingerprint_ignores_values_but_not_the_error():
    a = fingerprint('duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(a@x.com) already exists.')
    b = fingerprint('duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(b@y.org) already exists.')
    c = fingerprint('null value in column "name" of relation "employee" violates not-null constraint')
    assert a == b and a != c


# --- Reading the AI's analysis ------------------------------------------------------------------

AI_REPLY = """Title: Employee table locked during insert
Cause: Another transaction held a lock on the employee table.
Check: Find the blocking session in pg_stat_activity.
Fix:
- Keep long-running transactions short
- Retry the insert after the lock clears
Code:
```sql
SELECT pid, query FROM pg_stat_activity WHERE wait_event_type = 'Lock';
```"""


def test_reads_the_fixed_format():
    a = parse_analysis(AI_REPLY)
    assert a["title"] == "Employee table locked during insert"
    assert a["cause"] == "Another transaction held a lock on the employee table."
    assert a["check"] == "Find the blocking session in pg_stat_activity."
    assert a["fix"] == ["Keep long-running transactions short", "Retry the insert after the lock clears"]
    assert "pg_stat_activity" in a["code"] and "```" not in a["code"]


def test_optional_parts_may_be_missing():
    a = parse_analysis("Title: Duplicate email\nCause: The email exists.\nFix:\n- Check first")
    assert a["check"] is None and a["code"] is None and a["fix"] == ["Check first"]


@pytest.mark.parametrize("reply", ["Just some free text about the error.", "Title: x\nFix:\n- y", ""])
def test_a_reply_that_ignores_the_format_is_not_parsed(reply):
    assert parse_analysis(reply) is None        # no Cause or no Fix: the alert shows the text as is


def test_an_overlong_or_quoted_title_is_cleaned_or_dropped():
    assert parse_analysis('Title: "Duplicate email"\nCause: c\nFix:\n- f')["title"] == "Duplicate email"
    assert parse_analysis("Title: " + "x" * 90 + "\nCause: c\nFix:\n- f")["title"] is None


def test_fallback_title_from_the_rules():
    assert fallback_title("LOCK_CONTENTION", "add_employee") == "Lock contention in add_employee"


# --- The short error ------------------------------------------------------------------------------

def test_short_error_keeps_the_first_line_and_detail():
    text, cut = short_error('duplicate key value violates unique constraint "k"\nDETAIL:  Key (email)=(a@x.com) already exists.')
    assert text == 'duplicate key value violates unique constraint "k"\nDETAIL:  Key (email)=(a@x.com) already exists.'
    assert cut is False


def test_short_error_drops_other_lines_and_long_text():
    text, cut = short_error("first\nHINT: something\nDETAIL: " + "x" * 500, limit=100)
    assert text.startswith("first\nDETAIL: ") and len(text) <= 101 and text.endswith("…") and cut is True
    assert short_error("first\nCONTEXT: more")[1] is True                   # a dropped line also counts as cut


# --- The alert ------------------------------------------------------------------------------------

def alert(**kw):
    args = dict(category="LOCK_CONTENTION", severity="MEDIUM", error_msg="lock timeout <x>", source="add_employee",
                analysis=AI_REPLY, error_id=42, error_code="LOCK_NOT_AVAILABLE",
                dashboard_link="http://x/?error=42", interactive=True)
    args.update(kw)
    return build_slack_payload(**args)


def blocks_text(payload):
    return str(payload["attachments"][0]["blocks"])


class TestAlert:
    def test_title_once_with_a_severity_dot(self):
        p = alert()
        assert p["text"] == "🟠 *Employee table locked during insert* · Medium"
        assert "header" not in blocks_text(p) and "Employee table locked" not in blocks_text(p)

    def test_title_falls_back_to_the_rules(self):
        assert alert(analysis="free text only")["text"] == "🟠 *Lock contention in add_employee* · Medium"
        assert alert(analysis=None)["text"] == "🟠 *Lock contention in add_employee* · Medium"       # AI unavailable

    def test_cause_and_fix_come_first(self):
        first = alert()["attachments"][0]["blocks"][0]["text"]["text"]
        assert first.startswith("*Cause*") and "*Check*" in first and "• Keep long-running" in first and "```" in first

    def test_unformatted_analysis_is_shown_as_is(self):
        first = alert(analysis="**Something** odd")["attachments"][0]["blocks"][0]["text"]["text"]
        assert first == "*Something* odd"

    def test_short_error_is_escaped_and_says_when_cut(self):
        text = blocks_text(alert(error_msg="bad <thing>\nCONTEXT: long"))
        assert "bad &lt;thing&gt;" in text and "Full error" in text
        assert "dashboard" in blocks_text(alert(error_msg="a\nCONTEXT: b", interactive=False)).lower()

    def test_evidence_leads_with_still_failing(self):
        p = alert(seen="Happened 4 times since Nov 28", attempts=3)
        assert "*Still failing* after 3 tries · Happened 4 times since Nov 28" in blocks_text(p)
        assert "Still failing" not in blocks_text(alert(seen="First time seen"))

    def test_history_text_in_plain_words(self):
        assert history_text(1, "Nov 28") == "First time seen"
        assert history_text(2, "Nov 28") == "Happened 2 times since Nov 28"
        assert history_text(5, "Nov 28", recovered=1) == "Happened 5 times since Nov 28: 4 failed, 1 fixed itself on retry"
        assert history_text(5, "Nov 28", recovered=2) == "Happened 5 times since Nov 28: 3 failed, 2 fixed themselves on retry"
        assert history_text(5, "Nov 28", held_back=1) == "Happened 5 times since Nov 28 · 1 repeat since the last alert"
        assert history_text(5, "Nov 28", held_back=3).endswith("3 repeats since the last alert")

    def test_fixed_before_and_similar_link_to_threads(self):
        p = alert(fixed_before=[("Nov 21", "Ann", "killed a <long> query", "https://s/p1")],
                  similar=[(12, "Table locked while listing", "https://s/p12")])
        text = blocks_text(p)
        assert "✅ <https://s/p1|Fixed before> by Ann on Nov 21: “killed a &lt;long&gt; query”" in text
        assert "Similar: <https://s/p12|#12 Table locked while listing>" in text

    def test_only_state_emoji(self):
        text = blocks_text(alert(seen="Happened 2 times", attempts=3, similar=[(1, "x", "https://s")]))
        for icon in ("💬", "🔁", "🔎", "🆕", "📊"):
            assert icon not in text

    def test_buttons_and_footer_for_the_bot(self):
        blocks = alert()["attachments"][0]["blocks"]
        buttons = [e for b in blocks if b["type"] == "actions" for e in b["elements"]]
        assert [(e.get("action_id"), e["text"]["text"]) for e in buttons] == [
            ("resolve", "Resolve"), ("full_error", "Full error"), ("open_dashboard", "Dashboard")]
        assert all(e["value"] == "42" for e in buttons[:2])
        assert blocks[-1]["elements"][0]["text"] == "#42 · Lock contention · Reply in this thread to ask the bot anything"

    def test_webhook_version_has_no_bot_parts(self):
        p = alert(interactive=False)
        text = blocks_text(p)
        assert "resolve" not in text and "full_error" not in text and "Reply in this thread" not in text
        assert "open_dashboard" in text and "#42 · Lock contention" in text

    def test_severity_colour_bar(self):
        assert alert()["attachments"][0]["color"] == "#F2711C"


class TestResolvedAndRecovered:
    def test_resolving_turns_the_dot_into_a_tick_and_keeps_the_content(self):
        p = alert()
        text, attachments = mark_resolved(":large_orange_circle: *Employee table locked during insert* · Medium",
                                          p["attachments"], "<@U1>", "killed a <long> query")
        assert text == "✅ *Employee table locked during insert* · Resolved"
        blocks = attachments[0]["blocks"]
        assert attachments[0]["color"] == "#2EB67D"
        assert blocks[0]["elements"][0]["text"] == "Resolved by <@U1> · “killed a &lt;long&gt; query”"
        assert "*Cause*" in str(blocks) and "'resolve'" not in str(blocks) and "full_error" in str(blocks)
        assert p["attachments"][0]["color"] == "#F2711C"                        # input untouched

    def test_resolving_twice_keeps_one_line(self):
        _, once = mark_resolved("🟠 *t* · Medium", alert()["attachments"], "<@U1>", "")
        text, twice = mark_resolved("✅ *t* · Resolved", once, "<@U2>", "")
        assert str(twice).count("Resolved by") == 1 and text == "✅ *t* · Resolved"

    def test_recovered_note_matches_the_style(self):
        p = build_recovered_payload("LOCK_CONTENTION", "add_employee", "LOCK_NOT_AVAILABLE", attempts=2,
                                    waited_seconds=2.5, error_msg="lock <x>", held_back=4, error_id=43)
        assert p["text"] == "🩹 *Lock contention in add_employee* · Recovered"
        text = blocks_text(p)
        assert "Succeeded on try 2 of 3, after 2.5s. Nothing for anyone to do." in text
        assert "lock &lt;x&gt;" in text and "#43 · Lock contention · 4 more recoveries since the last note" in text
        assert "actions" not in text and p["attachments"][0]["color"] == "#8A8F98"


# --- The Full error popup -------------------------------------------------------------------------

def test_full_error_popup_shows_everything():
    view = full_error_view({"id": 57, "error_message": "null value <x>\nDETAIL: Failing row contains (57, null, p@x.com)",
                            "source": "add_employee", "created_at": "Nov 28, 2:02 PM", "category": "CONSTRAINT_VIOLATION",
                            "severity": "MEDIUM", "error_code": "NOT_NULL_VIOLATION", "pgcode": "23502",
                            "attempts": 1, "auto_fixable": False, "recovered": False, "seen": 1})
    text = str(view)
    assert view["type"] == "modal" and view["title"]["text"] == "Error #57" and view["close"]["text"] == "Close"
    assert "p@x.com" in text and "null value &lt;x&gt;" in text                # the real error, escaped
    for part in ("add_employee", "Nov 28, 2:02 PM", "Constraint violation · Medium", "NOT_NULL_VIOLATION · PostgreSQL 23502",
                 "not retried", "first time"):
        assert part in text


def test_full_error_popup_splits_a_very_long_error():
    view = full_error_view({"id": 1, "error_message": "x" * 7000, "source": "s", "created_at": "t", "category": "UNKNOWN",
                            "severity": "MEDIUM", "error_code": "E", "pgcode": None, "attempts": 1,
                            "auto_fixable": False, "recovered": False, "seen": 3})
    chunks = [b for b in view["blocks"] if b["type"] == "section" and b["text"]["text"].startswith("```")]
    assert len(chunks) == 3 and all(len(b["text"]["text"]) <= 3000 for b in chunks)


def test_an_empty_field_doesnt_make_the_same_error_look_different():
    """A lock message prints Python values: a missing department is department=None, not quoted."""
    with_dept = "Table lock detected while inserting employee (name='Ann', email='a@x.com', department='QA'): lock timeout"
    without = "Table lock detected while inserting employee (name='Bob', email='b@x.com', department=None): lock timeout"
    assert fingerprint(with_dept) == fingerprint(without)
    assert "None" not in normalize_error(without)


def test_the_word_none_in_ordinary_text_is_kept():
    assert normalize_error("None of the rows matched") == "None of the rows matched"


# --- Review fixes ---------------------------------------------------------------------------------

def test_bold_labels_are_read_cleanly():
    a = parse_analysis("**Title:** Dup email\n**Cause:** x\n**Fix:**\n- a\n- b")
    assert a["title"] == "Dup email" and a["cause"] == "x" and a["fix"] == ["a", "b"]


def test_text_after_the_code_block_is_left_out():
    a = parse_analysis("Cause: c\nFix:\n- f\nCode:\n```sql\nSELECT 1;\n```\nHope this helps")
    assert a["code"] == "SELECT 1;"


def test_a_wrapped_fix_step_stays_one_step():
    a = parse_analysis("Cause: c\nFix:\n1. Step one\n   continued\n2. Step two\n3. Step three")
    assert a["fix"] == ["Step one continued", "Step two", "Step three"]


def test_a_long_analysis_fits_in_one_slack_block():
    reply = "Cause: " + "c" * 900 + "\nFix:\n" + "".join(f"- {'f' * 900}\n" for _ in range(3)) + "Code:\n```\n" + "x" * 1500 + "\n```"
    first = alert(analysis=reply)["attachments"][0]["blocks"][0]["text"]["text"]
    assert len(first) <= 3000 and first.count("```") % 2 == 0


def test_any_severity_word_becomes_resolved():
    assert mark_resolved("⚠️ *t* · Critical", [], "<@U1>", "")[0] == "✅ *t* · Resolved"


def test_long_text_is_not_cut_inside_an_escaped_character():
    view = full_error_view({"id": 1, "error_message": "x" * 2899 + "<" + "y" * 100, "source": "s", "created_at": "t",
                            "category": "UNKNOWN", "severity": "MEDIUM", "error_code": "E", "pgcode": None,
                            "attempts": 1, "auto_fixable": False, "recovered": False, "seen": 1})
    chunks = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section" and b["text"]["text"].startswith("```")]
    assert "&lt;" in "".join(chunks) and not any(c.rstrip("`").endswith(("&", "&l", "&lt")) for c in chunks)
