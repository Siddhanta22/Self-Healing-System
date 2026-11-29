import pytest
from psycopg2 import errorcodes
from error_utils import (build_recovered_payload, mark_resolved, parse_analysis, fallback_title, short_error,
                         details_view, categorize_error, normalize_error, markdown_to_slack, slack_escape, clip_for_slack, build_slack_payload, fingerprint, history_text, quote_value)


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
        blocks = alert()["attachments"][0]["blocks"]
        assert blocks[0]["text"]["text"].startswith("*Cause*") and "*Check*" in blocks[0]["text"]["text"]
        assert blocks[1]["text"]["text"].startswith("*Fix*\n• Keep long-running")

    def test_the_alert_keeps_two_fix_steps_and_leaves_the_rest_to_details(self):
        reply = "Cause: c\nFix:\n- one\n- two\n- three\nCode:\n```\nSELECT 1;\n```"
        text = blocks_text(alert(analysis=reply))
        assert "• one" in text and "• two" in text and "three" not in text and "SELECT 1" not in text
        assert "More steps and an example in *Details*" in text
        assert "Details" not in blocks_text(alert(analysis="Cause: c\nFix:\n- one\n- two")).replace("'Details'", "")

    def test_the_details_hint_names_only_what_was_left_out(self):
        steps3 = blocks_text(alert(analysis="Cause: c\nFix:\n- one\n- two\n- three"))
        code_only = blocks_text(alert(analysis="Cause: c\nFix:\n- one\nCode:\n```\nSELECT 1;\n```"))
        assert "_More steps in *Details*._" in steps3 and "_An example in *Details*._" in code_only

    def test_the_webhook_alert_keeps_everything(self):
        """It has no Details button, so nothing may be moved there."""
        reply = "Cause: c\nFix:\n- one\n- two\n- three\nCode:\n```\nSELECT 1;\n```"
        text = blocks_text(alert(analysis=reply, interactive=False))
        assert "• three" in text and "SELECT 1" in text and "Details" not in text

    def test_unformatted_analysis_is_shown_as_is(self):
        first = alert(analysis="**Something** odd")["attachments"][0]["blocks"][0]["text"]["text"]
        assert first == "*Something* odd"

    def test_short_error_is_escaped_and_says_when_cut(self):
        text = blocks_text(alert(error_msg="bad <thing>\nCONTEXT: long"))
        assert "bad &lt;thing&gt;" in text and "Click *Details* to see all of it" in text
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
            ("resolve", "Resolve"), ("details", "Details"), ("open_dashboard", "Dashboard")]
        assert all(e["value"] == "42" for e in buttons[:2])
        assert blocks[-1]["elements"][0]["text"] == "#42 · Lock contention · Reply in this thread to ask the bot anything"

    def test_webhook_version_has_no_bot_parts(self):
        p = alert(interactive=False)
        text = blocks_text(p)
        assert "resolve" not in text and "'details'" not in text and "Reply in this thread" not in text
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
        assert "*Cause*" in str(blocks) and "'resolve'" not in str(blocks) and "'details'" in str(blocks)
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


# --- The Details popup ----------------------------------------------------------------------------

def details(**kw):
    d = {"id": 57, "error_message": "null value <x>\nDETAIL: Failing row contains (57, null, p@x.com)",
         "source": "add_employee", "created_at": "Nov 28, 2:02 PM", "category": "CONSTRAINT_VIOLATION",
         "severity": "MEDIUM", "error_code": "NOT_NULL_VIOLATION", "pgcode": "23502", "attempts": 1,
         "auto_fixable": False, "recovered": False, "title": "Missing name when adding",
         "history": "Happened 3 times since Nov 28, 01:00 PM", "fixed_before": [], "explanation": None}
    d.update(kw)
    return d


EXPLANATION = """## What happened
The insert sent no name.

## How to fix it
1. Require a name in the form:
```sql
ALTER TABLE employee ALTER COLUMN name SET NOT NULL;
```"""


def section_texts(view):
    return [b["text"]["text"] for b in view["blocks"] if b["type"] == "section"]


def test_details_popup_while_the_explanation_is_being_written():
    view = details_view(details())
    text = str(view)
    assert view["type"] == "modal" and view["title"]["text"] == "Error #57" and view["close"]["text"] == "Close"
    assert section_texts(view)[0] == "*Missing name when adding*"
    assert "Writing a detailed explanation" in text
    assert "p@x.com" in text and "null value &lt;x&gt;" in text                # the real error, escaped
    for part in ("add_employee", "Nov 28, 2:02 PM", "Constraint violation · Medium", "NOT_NULL_VIOLATION · PostgreSQL 23502",
                 "not retried", "Happened 3 times since Nov 28, 01:00 PM"):
        assert part in text


def test_details_popup_with_the_explanation_one_section_per_heading():
    texts = section_texts(details_view(details(), EXPLANATION))
    assert "*What happened*\nThe insert sent no name." in texts
    fix = next(t for t in texts if t.startswith("*How to fix it*"))
    assert "```\nALTER TABLE employee" in fix and fix.count("```") == 2      # the language tag is dropped
    assert "Writing a detailed explanation" not in str(texts)


def test_details_popup_order_explanation_history_then_full_error():
    texts = section_texts(details_view(details(), EXPLANATION))
    order = [next(i for i, t in enumerate(texts) if key in t)
             for key in ("*What happened*", "*History*", "*Full error*", "*Where*")]
    assert order == sorted(order)
    assert "Reply in the alert's thread" in str(details_view(details(), EXPLANATION)["blocks"][-1])


def test_details_popup_when_the_explanation_fails():
    text = str(details_view(details(), failed=True))
    assert "isn't available right now" in text and "Writing" not in text and "p@x.com" in text


def test_details_popup_shows_the_alerts_full_fix_until_the_explanation_arrives():
    """The alert left steps and code out, promising them in Details: they must be there even if the AI fails."""
    for view in (details_view(details(analysis=AI_REPLY)), details_view(details(analysis=AI_REPLY), failed=True)):
        text = str(view)
        assert "Keep long-running transactions short" in text and "Retry the insert after the lock clears" in text
        assert "pg_stat_activity WHERE wait_event_type" in text
    assert "Retry the insert" not in str(details_view(details(analysis=AI_REPLY), EXPLANATION))


def test_details_popup_lists_past_fixes():
    text = str(details_view(details(fixed_before=[("Nov 21", "Ann", "made <name> required", "https://s/p1")])))
    assert "✅ <https://s/p1|Fixed before> by Ann on Nov 21: “made &lt;name&gt; required”" in text


def test_details_popup_without_a_title_uses_the_rules():
    assert section_texts(details_view(details(title=None)))[0] == "*Constraint violation in add_employee*"


def test_details_popup_keeps_every_block_under_slacks_limit():
    long = "## What happened\n" + "w" * 5000 + "\n## How to fix it\n```\n" + "x" * 5000 + "\n```"
    for text in section_texts(details_view(details(error_message="e" * 7000), long)):
        assert len(text) <= 3000 and text.count("```") % 2 == 0


def test_details_popup_splits_a_very_long_error():
    view = details_view(details(error_message="x" * 7000))
    chunks = [t for t in section_texts(view) if t.startswith("```")]
    assert len(chunks) == 3 and all(len(t) <= 3000 for t in chunks)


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
    for interactive in (True, False):
        for b in alert(analysis=reply, interactive=interactive)["attachments"][0]["blocks"]:
            text = b["text"]["text"] if b["type"] == "section" else ""
            assert len(text) <= 3000 and text.count("```") % 2 == 0


def test_any_severity_word_becomes_resolved():
    assert mark_resolved("⚠️ *t* · Critical", [], "<@U1>", "")[0] == "✅ *t* · Resolved"


def test_long_text_is_not_cut_inside_an_escaped_character():
    view = details_view(details(error_message="x" * 2899 + "<" + "y" * 100))
    chunks = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section" and b["text"]["text"].startswith("```")]
    assert "&lt;" in "".join(chunks) and not any(c.rstrip("`").endswith(("&", "&l", "&lt")) for c in chunks)


# --- Masking gaps found by code scanning ----------------------------------------------------------

def test_non_english_email_addresses_are_masked():
    dup = 'duplicate key value violates unique constraint "employee_email_key"\nDETAIL:  Key (email)=(ann@例え.テスト) already exists.'
    assert "ann@" not in normalize_error(dup) and "<email>" in normalize_error(dup)
    assert normalize_error("contact ünïcode.user@bücher.de now") == "contact <email> now"


def test_a_name_with_an_apostrophe_is_masked_whole():
    def action(name):
        return (f"Table lock detected while inserting employee (name={quote_value(name)}, "
                f"email={quote_value('ob@x.com')}, department={quote_value(None)}): lock timeout")
    masked = normalize_error(action("O'Brien Smith"))
    assert masked == ("Table lock detected while inserting employee (name='<value>', email='<value>', "
                      "department='<value>'): lock timeout")
    assert fingerprint(action("O'Brien Smith")) == fingerprint(action("Ann"))     # still the same kind of error


def test_email_masking_keeps_the_field_name_and_path_around_it():
    assert normalize_error("insert failed: email=ann@x.com") == "insert failed: email=<email>"
    assert normalize_error("see ann@x.com/profile") == "see <email>/profile"


def test_a_line_break_in_a_value_stays_on_one_line():
    """Only the first line of an error is shown in places; a name must not split it."""
    assert quote_value("Ann\nSmith\t") == "'Ann\\nSmith\\t'"
    assert "\n" not in normalize_error(f"lock timeout (name={quote_value('Ann' + chr(10) + 'Smith')})")
