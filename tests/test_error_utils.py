import pytest
from psycopg2 import errorcodes
from error_utils import build_recovered_payload, mark_resolved, categorize_error, normalize_error, markdown_to_slack, slack_escape, clip_for_slack, build_slack_payload, fingerprint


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


class TestSlackPayload:
    def build(self, **kw):
        args = dict(category="LOCK_CONTENTION", severity="MEDIUM", auto_fixable=False, error_code="LOCK_NOT_AVAILABLE",
                    source="add_employee", error_msg="canceling statement due to lock timeout <b>",
                    explanation="• check blockers", history_lines=["🔁 *Seen 3×*"],
                    dashboard_link="http://x/?error=7")
        args.update(kw)
        return build_slack_payload(**args)

    def test_shape(self):
        p = self.build()
        assert p["text"].startswith("🟠 MEDIUM: Lock Contention:")        # notification fallback
        att = p["attachments"][0]
        assert att["color"] == "#F2711C"
        kinds = [b["type"] for b in att["blocks"]]
        assert kinds == ["header", "section", "section", "context", "divider", "section", "actions"]
        assert att["blocks"][0]["text"]["text"] == "🟠 Lock Contention · MEDIUM"

    def test_error_text_is_escaped_and_capped(self):
        p = self.build(error_msg="<!channel> " + "x" * 9000)
        text = p["attachments"][0]["blocks"][2]["text"]["text"]
        assert "&lt;!channel&gt;" in text and len(text) < 2700          # Slack rejects sections over 3000 characters

    def test_buttons_and_history_are_optional(self):
        kinds = [b["type"] for b in self.build(history_lines=[], dashboard_link=None)["attachments"][0]["blocks"]]
        assert "context" not in kinds and "actions" not in kinds

    def test_button_links_to_the_error_on_the_dashboard(self):
        actions = self.build()["attachments"][0]["blocks"][-1]["elements"]
        assert [a["url"] for a in actions] == ["http://x/?error=7"]

    def test_reply_hint_sits_under_the_title_where_slack_never_hides_it(self):
        """Slack collapses long alerts behind "Show more"; a hint at the bottom went unseen."""
        assert "reply_hint" not in str(self.build())
        hint = self.build(reply_hint=True)["attachments"][0]["blocks"][1]
        assert hint["block_id"] == "reply_hint" and "Reply in this thread" in hint["elements"][0]["text"]


class TestRetryAndResolveMessages:
    def build(self, **kw):
        args = dict(category="LOCK_CONTENTION", severity="MEDIUM", auto_fixable=True, error_code="LOCK_NOT_AVAILABLE",
                    source="add_employee", error_msg="lock timeout", explanation="x", dashboard_link="http://x/?error=7")
        args.update(kw)
        return build_slack_payload(**args)

    def texts(self, payload):
        return str(payload["attachments"][0]["blocks"])

    def test_a_failed_retry_says_so_near_the_top(self):
        blocks = self.build(attempts=3)["attachments"][0]["blocks"]
        assert "Retried 2× automatically" in str(blocks[1]) and "still failing" in str(blocks[1])
        assert "Retried" not in self.texts(self.build())                     # a single try says nothing

    def test_past_fixes_are_shown(self):
        p = self.build(fixed_before=[("Nov 28", "Siddhanta", "added email check <before> insert"), ("Nov 2", "Ann", "")])
        text = self.texts(p)
        assert "Fixed before" in text and "added email check &lt;before&gt; insert" in text and "Siddhanta" in text
        assert "Ann" in text                                                    # resolved without a note still counts

    def test_resolve_button_carries_the_error_id(self):
        actions = self.build(resolve_error_id=7)["attachments"][0]["blocks"][-1]["elements"]
        resolve = [a for a in actions if a.get("action_id") == "resolve"]
        assert resolve and resolve[0]["value"] == "7"
        assert "resolve" not in self.texts(self.build())                       # no id, no button (e.g. webhook-only)

    def test_marking_resolved_turns_it_green_and_removes_the_button(self):
        original = self.build(resolve_error_id=7)["attachments"]
        done = mark_resolved(original, "<@U1>", "added a <retry>")
        blocks = done[0]["blocks"]
        assert done[0]["color"] == "#2EB67D"
        assert "Resolved" in str(blocks[1]) and "<@U1>" in str(blocks[1]) and "added a &lt;retry&gt;" in str(blocks[1])
        assert "'resolve'" not in str(blocks) and "Open in dashboard" in str(blocks)   # other buttons stay
        assert original[0]["color"] != "#2EB67D"                                         # input untouched

    def test_marking_resolved_twice_shows_one_resolved_line(self):
        once = mark_resolved(self.build(resolve_error_id=7)["attachments"], "<@U1>", "")
        twice = mark_resolved(once, "<@U2>", "")
        assert str(twice[0]["blocks"]).count("block_id': 'resolved'") == 1

    def test_recovered_note_is_short_and_has_no_analysis_or_buttons(self):
        p = build_recovered_payload("LOCK_CONTENTION", "add_employee", "LOCK_NOT_AVAILABLE", attempts=3,
                                    waited_seconds=5.4, error_msg="Table lock detected <x>", held_back=4)
        assert p["text"].startswith("🩹 Recovered automatically") and "Lock Contention" in p["text"]
        text = str(p["attachments"][0]["blocks"])
        assert "try 3 of 3" in text and "5.4s" in text and "&lt;x&gt;" in text and "4 more" in text
        assert "actions" not in text and "Analysis" not in text

    def test_recovered_note_counts_against_the_tries_allowed(self):
        p = build_recovered_payload("CONNECTION_ISSUE", "get_employees", "CONNECTION_FAILURE", attempts=2,
                                    waited_seconds=0.6, error_msg="connection reset", max_attempts=3)
        assert "try 2 of 3" in str(p["attachments"][0]["blocks"])


def test_an_empty_field_doesnt_make_the_same_error_look_different():
    """A lock message prints Python values: a missing department is department=None, not quoted."""
    with_dept = "Table lock detected while inserting employee (name='Ann', email='a@x.com', department='QA'): lock timeout"
    without = "Table lock detected while inserting employee (name='Bob', email='b@x.com', department=None): lock timeout"
    assert fingerprint(with_dept) == fingerprint(without)
    assert "None" not in normalize_error(without)


def test_the_word_none_in_ordinary_text_is_kept():
    assert normalize_error("None of the rows matched") == "None of the rows matched"
