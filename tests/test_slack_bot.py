"""The bot's message handling, with Slack and the answering function faked. No network, no database."""
import pytest

from slack_bot import HELP_TEXT, PLACEHOLDER, RATE_LIMITED, SelfHealBot

BOT = "UBOT"
CHANNEL = "C1"
ALERT_TS = "100.000"          # the alert message the bot posted; error #7 belongs to it


class FakeClient:
    def __init__(self, replies=()):
        self.posts, self.updates, self.replies = [], [], list(replies)

    def chat_postMessage(self, channel, text, thread_ts=None):
        ts = f"9{len(self.posts)}.000"
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts, "ts": ts})
        return {"ok": True, "channel": channel, "ts": ts}

    def chat_update(self, channel, ts, text, attachments=None):
        self.updates.append({"channel": channel, "ts": ts, "text": text, "attachments": attachments})
        return {"ok": True}

    def views_open(self, trigger_id, view):
        self.views = getattr(self, "views", []) + [{"trigger_id": trigger_id, "view": view}]
        return {"ok": True, "view": {"id": f"V{len(self.views)}"}}

    def views_update(self, view_id, view):
        self.view_updates = getattr(self, "view_updates", []) + [{"view_id": view_id, "view": view}]
        return {"ok": True}

    def conversations_history(self, channel, latest, inclusive, limit):
        return {"messages": [m for m in getattr(self, "history", []) if m["ts"] == latest]}

    def conversations_replies(self, channel, ts, limit=50):
        return {"messages": self.replies}


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)


def make_bot(client=None, answer=None, alerts=None, **kw):
    calls = []
    alerts = {(CHANNEL, ALERT_TS): 7} if alerts is None else alerts

    def answer_fn(question, error_id, history):
        calls.append({"question": question, "error_id": error_id, "history": history})
        return answer(question) if answer else "**Cause:** the email already exists."

    bot = SelfHealBot(client or FakeClient(), BOT, answer_fn, lambda ch, ts: alerts.get((ch, ts)),
                      executor=SyncExecutor(), **kw)
    bot.calls = calls
    return bot


def reply(text, ts="101.000", user="UANN", **extra):
    return {"type": "message", "channel": CHANNEL, "user": user, "text": text, "ts": ts, "thread_ts": ALERT_TS, **extra}


def mention(text, ts="200.000", thread_ts=None, user="UANN"):
    e = {"type": "app_mention", "channel": CHANNEL, "user": user, "text": f"<@{BOT}> {text}", "ts": ts}
    if thread_ts:
        e["thread_ts"] = thread_ts
    return e


def test_reply_under_an_alert_is_answered_about_that_error_in_the_thread():
    bot = make_bot()
    bot.handle_event(reply("why did this happen?"), "Ev1")

    assert bot.calls[0]["question"] == "why did this happen?" and bot.calls[0]["error_id"] == 7
    placeholder = bot.client.posts[0]
    assert placeholder["thread_ts"] == ALERT_TS and "Looking into it" in placeholder["text"]
    assert bot.client.updates == [{"channel": CHANNEL, "ts": placeholder["ts"],
                                   "text": "*Cause:* the email already exists.", "attachments": None}]   # Markdown converted for Slack


def test_mention_in_the_channel_is_a_general_question_answered_in_a_new_thread():
    bot = make_bot()
    bot.handle_event(mention("what broke today?"), "Ev1")
    assert bot.calls[0]["question"] == "what broke today?" and bot.calls[0]["error_id"] is None
    assert bot.client.posts[0]["thread_ts"] == "200.000"


def test_mention_inside_an_alert_thread_is_about_that_error():
    bot = make_bot()
    bot.handle_event(mention("is this serious?", ts="102.000", thread_ts=ALERT_TS), "Ev1")
    assert bot.calls[0]["error_id"] == 7 and bot.client.posts[0]["thread_ts"] == ALERT_TS


def test_the_message_copy_of_a_mention_is_left_to_the_mention_handler():
    """Slack sends a mention twice: as app_mention and as a plain message. Only one may be answered."""
    bot = make_bot()
    bot.handle_event(reply(f"<@{BOT}> is this serious?"), "Ev1")
    assert bot.calls == [] and bot.client.posts == []


@pytest.mark.parametrize("event", [
    reply("my own answer", user=BOT),                              # the bot's own message
    reply("posted by an app", bot_id="B123"),                      # any bot
    reply("edited", subtype="message_changed"),                    # edits, joins, deletions
    {**reply("top-level chatter"), "thread_ts": None},             # not in a thread, no mention
    {**reply("other thread"), "thread_ts": "555.000"},             # a thread that isn't an alert
])
def test_ignored_messages_cost_nothing(event):
    bot = make_bot()
    bot.handle_event(event, "Ev1")
    assert bot.calls == [] and bot.client.posts == []


def test_an_event_slack_resends_is_answered_once():
    bot = make_bot()
    bot.handle_event(reply("why?"), "Ev1")
    bot.handle_event(reply("why?"), "Ev1")
    assert len(bot.calls) == 1


def test_thread_history_is_sent_with_roles_without_the_alert_or_placeholders():
    client = FakeClient(replies=[
        {"ts": ALERT_TS, "bot_id": "B1", "user": BOT, "text": "LOW: Duplicate Data ..."},     # the alert itself
        {"ts": "101.000", "user": "UANN", "text": "why did this happen?"},
        {"ts": "101.500", "bot_id": "B1", "user": BOT, "text": "The email already exists."},
        {"ts": "101.600", "bot_id": "B1", "user": BOT, "text": PLACEHOLDER},                  # a stale placeholder
        {"ts": "102.000", "user": "UANN", "text": "how do I find it?"},                       # the current question
    ])
    bot = make_bot(client)
    bot.handle_event(reply("how do I find it?", ts="102.000"), "Ev1")
    assert bot.calls[0]["history"] == [
        {"role": "user", "content": "why did this happen?"},
        {"role": "assistant", "content": "The email already exists."},
    ]


def test_history_keeps_only_the_most_recent_turns():
    replies = [{"ts": f"10{i}.000", "user": "UANN", "text": f"q{i}"} for i in range(1, 10)]
    bot = make_bot(FakeClient(replies), history_turns=3)
    bot.handle_event(reply("now", ts="999.000"), "Ev1")
    assert [t["content"] for t in bot.calls[0]["history"]] == ["q7", "q8", "q9"]


def test_a_person_asking_too_fast_is_told_to_wait_without_an_llm_call():
    now = [0.0]
    bot = make_bot(max_per_minute=2, clock=lambda: now[0])
    for i in range(3):
        bot.handle_event(reply("again?", ts=f"10{i + 1}.000"), f"Ev{i}")
    assert len(bot.calls) == 2
    assert "minute" in bot.client.posts[-1]["text"]
    now[0] = 61.0                                                    # a minute later they can ask again
    bot.handle_event(reply("again?", ts="110.000"), "Ev9")
    assert len(bot.calls) == 3


def test_rate_limit_is_per_person():
    bot = make_bot(max_per_minute=1, clock=lambda: 0.0)
    bot.handle_event(reply("q", user="UANN"), "Ev1")
    bot.handle_event(reply("q", ts="102.000", user="UBOB"), "Ev2")
    assert len(bot.calls) == 2


def test_when_answering_fails_the_placeholder_says_so():
    def boom(q):
        raise RuntimeError("OpenAI is down")
    bot = make_bot(answer=boom)
    bot.handle_event(reply("why?"), "Ev1")
    assert "couldn't answer" in bot.client.updates[0]["text"]
    assert "Looking into it" not in bot.client.updates[0]["text"]


def test_a_bare_mention_gets_help_without_an_llm_call():
    bot = make_bot()
    bot.handle_event(mention(""), "Ev1")
    assert bot.calls == [] and "Reply under an alert" in bot.client.posts[0]["text"]


def test_a_bare_mention_in_an_alert_thread_explains_the_error():
    bot = make_bot()
    bot.handle_event(mention("", ts="102.000", thread_ts=ALERT_TS), "Ev1")
    assert bot.calls[0]["error_id"] == 7 and bot.calls[0]["question"]


def test_long_answers_are_cut_for_slack():
    bot = make_bot(answer=lambda q: "line\n" * 2000)
    bot.handle_event(reply("everything please"), "Ev1")
    text = bot.client.updates[0]["text"]
    assert len(text) < 4000 and "cut short" in text


@pytest.mark.parametrize("subtype", ["thread_broadcast", "file_share"])
def test_replies_also_sent_to_the_channel_or_with_a_file_are_still_answered(subtype):
    bot = make_bot()
    bot.handle_event(reply("why?", subtype=subtype), "Ev1")
    assert len(bot.calls) == 1


def test_mention_in_a_non_alert_thread_sees_the_message_that_started_it():
    client = FakeClient(replies=[
        {"ts": "300.000", "user": "UANN", "text": "psycopg2.OperationalError: server closed the connection"},
        {"ts": "301.000", "user": "UBOB", "text": f"<@{BOT}> what does this mean?"},
    ])
    bot = make_bot(client)
    bot.handle_event(mention("what does this mean?", ts="301.000", thread_ts="300.000"), "Ev1")
    assert bot.calls[0]["error_id"] is None
    assert bot.calls[0]["history"] == [{"role": "user", "content": "psycopg2.OperationalError: server closed the connection"}]


def test_history_leaves_out_notices_and_other_bots():
    client = FakeClient(replies=[
        {"ts": "101.000", "user": "UANN", "text": "why?"},
        {"ts": "101.100", "bot_id": "B1", "user": BOT, "text": RATE_LIMITED},
        {"ts": "101.200", "bot_id": "B1", "user": BOT, "text": HELP_TEXT},
        {"ts": "101.300", "bot_id": "B9", "user": "UOTHERBOT", "text": "Deploy finished"},
        {"ts": "101.400", "bot_id": "B1", "user": BOT, "text": "Because of a lock."},
    ])
    bot = make_bot(client)
    bot.handle_event(reply("ok, and now?", ts="102.000"), "Ev1")
    assert bot.calls[0]["history"] == [{"role": "user", "content": "why?"},
                                       {"role": "assistant", "content": "Because of a lock."}]


def test_once_the_bot_answered_in_a_thread_follow_ups_need_no_mention():
    bot = make_bot()
    bot.handle_event(mention("how to resolve this?", ts="200.000"), "Ev1")         # starts a thread under 200.000
    bot.handle_event({**reply("why did this happen?", ts="201.000"), "thread_ts": "200.000"}, "Ev2")
    assert [c["question"] for c in bot.calls] == ["how to resolve this?", "why did this happen?"]
    assert bot.calls[1]["error_id"] is None and bot.client.posts[-1]["thread_ts"] == "200.000"


def test_a_thread_the_bot_answered_in_before_a_restart_is_still_followed():
    client = FakeClient(replies=[
        {"ts": "200.000", "user": "UANN", "text": f"<@{BOT}> how to resolve this?"},
        {"ts": "200.500", "bot_id": "B1", "user": BOT, "text": "Check for existing emails first."},
    ])
    bot = make_bot(client)                                     # a fresh bot: nothing remembered in memory
    bot.handle_event({**reply("why did this happen?", ts="201.000"), "thread_ts": "200.000"}, "Ev1")
    assert len(bot.calls) == 1
    assert bot.calls[0]["history"][0] == {"role": "user", "content": "how to resolve this?"}   # the thread's start is kept


def test_a_thread_the_bot_never_joined_stays_quiet():
    client = FakeClient(replies=[{"ts": "300.000", "user": "UANN", "text": "lunch?"},
                                 {"ts": "300.500", "user": "UBOB", "text": "sure"}])
    bot = make_bot(client)
    bot.handle_event({**reply("pizza", ts="301.000"), "thread_ts": "300.000"}, "Ev1")
    assert bot.calls == [] and bot.client.posts == []



# --- The Resolved button -------------------------------------------------------------------

import json
from error_utils import build_slack_payload


def alert_message():
    payload = build_slack_payload(category="DUPLICATE_DATA", severity="LOW", error_msg="dup", analysis="explained",
                                  source="add_employee", error_id=7, dashboard_link="http://x/?error=7", interactive=True)
    return {"ts": ALERT_TS, "text": payload["text"], "attachments": payload["attachments"]}


def make_resolver_bot(result=True):
    client = FakeClient()
    client.history = [alert_message()]
    resolved = []
    bot = SelfHealBot(client, BOT, lambda q, e, h: "", lambda ch, ts: None, executor=SyncExecutor(),
                      resolve_fn=lambda error_id, user_id, user_name, note: resolved.append(
                          (error_id, user_id, user_name, note)) or result)
    bot.resolved = resolved
    return bot


def submitted_view(bot, note):
    bot.open_resolve("trig-1", "7", CHANNEL, ALERT_TS)
    view = bot.client.views[0]["view"]
    return {**view, "state": {"values": {"note": {"note": {"type": "plain_text_input", "value": note}}}}}


def test_clicking_resolved_opens_a_popup_with_an_optional_note():
    bot = make_resolver_bot()
    bot.open_resolve("trig-1", "7", CHANNEL, ALERT_TS)
    opened = bot.client.views[0]
    assert opened["trigger_id"] == "trig-1" and opened["view"]["callback_id"] == "resolve_modal"
    assert json.loads(opened["view"]["private_metadata"]) == {"error_id": 7, "channel": CHANNEL, "ts": ALERT_TS}
    note_input = opened["view"]["blocks"][0]
    assert note_input["optional"] is True and "What fixed it" in note_input["label"]["text"]


def test_submitting_saves_the_fix_updates_the_alert_and_tells_the_thread():
    bot = make_resolver_bot()
    bot.submit_resolve(submitted_view(bot, "added an email check"), {"id": "U1", "name": "sid"})
    assert bot.resolved == [(7, "U1", "sid", "added an email check")]
    update = bot.client.updates[0]
    assert update["ts"] == ALERT_TS and update["attachments"][0]["color"] == "#2EB67D"
    assert update["text"].startswith("✅ ") and update["text"].endswith("· Resolved")      # the dot becomes a tick
    assert "'resolve'" not in str(update["attachments"]) and "added an email check" in str(update["attachments"])
    reply = bot.client.posts[-1]
    assert reply["thread_ts"] == ALERT_TS and "<@U1>" in reply["text"] and "added an email check" in reply["text"]


def test_a_note_is_optional():
    bot = make_resolver_bot()
    bot.submit_resolve(submitted_view(bot, None), {"id": "U1", "name": "sid"})
    assert bot.resolved == [(7, "U1", "sid", "")] and bot.client.updates


def test_an_alert_already_resolved_is_left_alone():
    bot = make_resolver_bot(result=False)
    bot.submit_resolve(submitted_view(bot, "again"), {"id": "U2", "name": "bob"})
    assert bot.client.updates == [] and bot.client.posts == []


def test_resolving_without_a_resolve_function_does_nothing_instead_of_crashing():
    bot = make_resolver_bot()
    bot.resolve_fn = None
    bot.submit_resolve(submitted_view(bot, "x"), {"id": "U1", "name": "sid"})
    assert bot.client.updates == [] and "isn't available" in bot.client.posts[-1]["text"]



# --- The Details button -------------------------------------------------------------------------

ERROR_57 = {"id": 57, "error_message": "null value in column \"name\"\nDETAIL: Failing row contains (57, null, p@x.com)",
            "source": "add_employee", "created_at": "Nov 28, 2:02 PM", "category": "CONSTRAINT_VIOLATION",
            "severity": "MEDIUM", "error_code": "NOT_NULL_VIOLATION", "pgcode": "23502", "attempts": 1,
            "auto_fixable": False, "recovered": False, "title": "Missing name", "history": "First time seen",
            "fixed_before": [], "explanation": None}


def make_details_bot(details, explain=None):
    client = FakeClient()
    bot = SelfHealBot(client, BOT, lambda q, e, h: "", lambda ch, ts: None, executor=SyncExecutor(),
                      details_fn=lambda error_id: details.get(error_id), explain_fn=explain)
    return bot


def test_details_opens_at_once_then_fills_in_the_explanation():
    asked = []
    bot = make_details_bot({57: dict(ERROR_57)}, explain=lambda error_id: asked.append(error_id) or "## What happened\nNo name.")
    bot.open_details("trig-9", "57")
    opened = bot.client.views[0]
    assert opened["trigger_id"] == "trig-9" and "Writing a detailed explanation" in str(opened["view"])
    assert "p@x.com" in str(opened["view"]) and bot.client.posts == []        # only the clicker sees it
    update = bot.client.view_updates[0]
    assert update["view_id"] == "V1" and "*What happened*" in str(update["view"]) and asked == [57]
    assert "Writing" not in str(update["view"])


def test_details_already_explained_opens_complete_without_asking_the_ai():
    asked = []
    bot = make_details_bot({57: dict(ERROR_57, explanation="## What happened\nSaved.")}, explain=lambda e: asked.append(e))
    bot.open_details("trig-9", "57")
    assert "Saved." in str(bot.client.views[0]["view"]) and asked == [] and not hasattr(bot.client, "view_updates")


def test_details_says_so_when_the_explanation_fails():
    def broken(error_id):
        raise RuntimeError("OpenAI is down")
    bot = make_details_bot({57: dict(ERROR_57)}, explain=broken)
    bot.open_details("trig-9", "57")
    view = str(bot.client.view_updates[0]["view"])
    assert "isn't available right now" in view and "p@x.com" in view           # the rest is still there


def test_details_for_a_missing_error_says_so():
    bot = make_details_bot({})
    bot.open_details("trig-9", "99")
    assert "can't find error #99" in str(bot.client.views[0]["view"])


def test_details_when_the_database_is_down_says_so():
    def down(error_id):
        raise RuntimeError("database pool busy")
    bot = SelfHealBot(FakeClient(), BOT, lambda q, e, h: "", lambda ch, ts: None, executor=SyncExecutor(), details_fn=down)
    bot.open_details("trig-9", "5")
    assert "can't load error #5" in str(bot.client.views[0]["view"])


# --- Only in alert channels (code scanning) ------------------------------------------------------

def test_a_mention_outside_the_alert_channels_gets_a_notice_not_an_answer():
    """Answers draw on the schema and recent errors; people outside the alert channel shouldn't get them."""
    bot = make_bot(is_alert_channel=lambda ch: ch == CHANNEL)
    bot.handle_event({**mention("what broke today?"), "channel": "COTHER"}, "Ev1")
    assert bot.calls == []
    assert len(bot.client.posts) == 1 and "only answer in the alerts channel" in bot.client.posts[0]["text"]
    assert bot.client.posts[0]["channel"] == "COTHER"


def test_a_thread_reply_outside_the_alert_channels_is_ignored():
    bot = make_bot(is_alert_channel=lambda ch: False)
    bot.handle_event(reply("why did this happen?"), "Ev1")
    assert bot.calls == [] and bot.client.posts == []


def test_mentions_in_the_alert_channel_are_still_answered():
    bot = make_bot(is_alert_channel=lambda ch: ch == CHANNEL)
    bot.handle_event(mention("what broke today?"), "Ev1")
    assert bot.calls[0]["question"] == "what broke today?"


def test_if_the_alert_channels_cant_be_checked_nothing_is_answered():
    def down(channel):
        raise RuntimeError("database pool busy")
    bot = make_bot(is_alert_channel=down)
    bot.handle_event(mention("what broke today?"), "Ev1")
    assert bot.calls == []


def test_the_notice_outside_alert_channels_is_rate_limited_too():
    bot = make_bot(is_alert_channel=lambda ch: False, max_per_minute=2)
    for i in range(5):
        bot.handle_event({**mention("hi", ts=f"20{i}.000"), "channel": "COTHER"}, f"Ev{i}")
    assert len(bot.client.posts) <= 3                    # two notices, then at most one "slow down"
