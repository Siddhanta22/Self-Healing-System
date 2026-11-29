"""@SelfHeal, the two-way Slack bot.

It answers three kinds of message, and stays quiet for everything else:
  * a reply in the thread of an alert it posted: a question about that error
  * an @mention of the bot: a general question (or about the alert, when inside its thread)
  * a follow-up in a thread it has already answered in, so a conversation needs no repeated @mention

Slack runs none of this code. With Socket Mode the app opens a connection to Slack,
Slack sends events down it, and the replies go back through the Web API, so no
public URL is needed. `SelfHealBot` holds the rules and is tested with a fake client;
`start()` wires it to the real connection.
"""
import json
import re
import threading
import time
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

from error_utils import clip_for_slack, details_view, markdown_to_slack, mark_resolved, slack_escape

PLACEHOLDER = "🔎 Looking into it…"
HELP_TEXT = ("Reply under an alert to ask about that error, or mention me with a question, "
             "such as _which error happened most today?_")
RATE_LIMITED = "You're asking faster than I can keep up. Try again in a minute."
EXPLAIN_THIS = "Explain this error: what caused it and how do I fix it?"
ALERT_CHANNEL_ONLY = "I only answer in the alerts channel. Ask me there, or reply under an alert."
NOTICES = {PLACEHOLDER, HELP_TEXT, RATE_LIMITED}
# Replies that are still questions: also sent to the channel, or with a file (a screenshot, a log)
ANSWERED_SUBTYPES = {None, "thread_broadcast", "file_share"}


class SelfHealBot:
    def __init__(self, client, bot_user_id, answer_fn, find_error_fn, executor=None,
                 max_per_minute=5, history_turns=6, clock=time.monotonic, resolve_fn=None, details_fn=None,
                 explain_fn=None, is_alert_channel=None):
        """answer_fn(question, error_id, history) -> Markdown answer.
        find_error_fn(channel, thread_ts) -> the error_logs id of the alert that started the thread, or None.
        resolve_fn(error_id, user_id, user_name, note) -> True if it was resolved now, False if it already was.
        details_fn(error_id) -> the error's details for the Details popup, or None if it doesn't exist.
        explain_fn(error_id) -> the AI's detailed explanation as Markdown (slow: it may call OpenAI).
        is_alert_channel(channel) -> True if alerts are posted there. Answers draw on the schema and
        recent errors, so the bot answers only in those channels (None: everywhere, for tests)."""
        self.client, self.bot_user_id = client, bot_user_id
        self.answer_fn, self.find_error_fn = answer_fn, find_error_fn
        self.resolve_fn, self.details_fn, self.explain_fn = resolve_fn, details_fn, explain_fn
        self.is_alert_channel = is_alert_channel
        self.executor = executor or ThreadPoolExecutor(max_workers=4, thread_name_prefix="slackbot")
        # Details explanations take a while; their own pool keeps thread answers from queueing behind them
        self.details_executor = executor or ThreadPoolExecutor(max_workers=2, thread_name_prefix="slackbot-details")
        self.max_per_minute, self.history_turns, self.clock = max_per_minute, history_turns, clock
        self._mention = re.compile(rf"<@{re.escape(bot_user_id)}>\s*")
        self._lock = threading.Lock()
        self._seen_events = OrderedDict()          # event ids already handled (Slack resends slow ones)
        self._asked = defaultdict(deque)            # user -> times of their recent questions
        self._joined = set()                        # (channel, thread_ts) of threads the bot has posted in

    # -- entry point: one Slack event (message or app_mention) ---------------------------
    def handle_event(self, event, event_id=None):
        if self._already_seen(event_id):
            return
        if event.get("bot_id") or event.get("subtype") not in ANSWERED_SUBTYPES \
                or event.get("user") in (None, self.bot_user_id):
            return                                  # bots (including us), edits, deletions, joins: never answered
        channel, ts, thread_ts = event["channel"], event["ts"], event.get("thread_ts")
        text = event.get("text") or ""
        mentioned = bool(self._mention.search(text))

        if event.get("type") == "message":
            if mentioned:
                return                              # the app_mention copy of this message answers it
            if not thread_ts or thread_ts == ts:
                return                              # top-level chatter
        allowed = self._alert_channel(channel)
        if not allowed:
            if allowed is False and event.get("type") == "app_mention" and self._allow(event["user"]):
                self.client.chat_postMessage(channel=channel, thread_ts=thread_ts or ts, text=ALERT_CHANNEL_ONLY)
            return                                  # outside the alert channels: no data goes there

        if event.get("type") == "message":
            error_id = self.find_error_fn(channel, thread_ts)
            if error_id is None and not self._in_thread(channel, thread_ts):
                return                              # neither an alert thread nor a conversation we're in
        else:                                       # app_mention
            error_id = self.find_error_fn(channel, thread_ts) if thread_ts else None

        reply_in = thread_ts or ts
        with self._lock:
            self._joined.add((channel, reply_in))   # anything posted below is ours to follow up on
        question = self._mention.sub("", text).strip()
        if not question:
            if error_id is None:
                self.client.chat_postMessage(channel=channel, thread_ts=reply_in, text=HELP_TEXT)
                return
            question = EXPLAIN_THIS

        if not self._allow(event["user"]):
            self.client.chat_postMessage(channel=channel, thread_ts=reply_in, text=RATE_LIMITED)
            return

        placeholder = self.client.chat_postMessage(channel=channel, thread_ts=reply_in, text=PLACEHOLDER)
        self.executor.submit(self._answer, channel, placeholder["ts"], thread_ts, ts, question, error_id)

    # -- background: build the answer and replace the placeholder -------------------------
    def _answer(self, channel, placeholder_ts, thread_ts, current_ts, question, error_id):
        try:
            history = self._history(channel, thread_ts, current_ts, skip_root=error_id is not None) if thread_ts else []
            answer = self.answer_fn(question, error_id, history)
            text = clip_for_slack(markdown_to_slack(answer), limit=3000)
        except Exception as e:
            print("Slack bot could not answer:", e)
            text = "⚠️ Sorry, I couldn't answer that right now. Try again in a moment."
        try:
            self.client.chat_update(channel=channel, ts=placeholder_ts, text=text)
        except Exception as e:
            print("Slack bot could not post its answer:", e)

    def _history(self, channel, thread_ts, current_ts, skip_root):
        """Earlier turns of the thread, oldest first. Left out: the current question, the bot's
        notices, other bots' posts, and (`skip_root`) an alert that starts the thread, since the
        answer function loads that error from the database. In any other thread the first
        message is what the question is about, so it stays."""
        messages = self.client.conversations_replies(channel=channel, ts=thread_ts, limit=50)["messages"]
        turns = []
        for m in messages:
            if m.get("ts") == current_ts or (skip_root and m.get("ts") == thread_ts):
                continue
            mine = m.get("user") == self.bot_user_id
            if m.get("bot_id") and not mine:
                continue
            content = self._mention.sub("", m.get("text") or "").strip()
            if not content or (mine and content in NOTICES):
                continue
            turns.append({"role": "assistant" if mine else "user", "content": content[:1500]})
        return turns[-self.history_turns:]

    def _alert_channel(self, channel):
        """True or False; None when it can't be checked, which answers nothing (and says nothing)."""
        if self.is_alert_channel is None:
            return True
        try:
            return bool(self.is_alert_channel(channel))
        except Exception as e:
            print("Slack bot could not check the channel:", e)
            return None

    def _in_thread(self, channel, thread_ts):
        """Has the bot posted in this thread? Remembered in memory, and checked against the thread
        itself after a restart. Reading a thread is a free Slack call, not an OpenAI one."""
        with self._lock:
            if (channel, thread_ts) in self._joined:
                return True
        try:
            messages = self.client.conversations_replies(channel=channel, ts=thread_ts, limit=50)["messages"]
        except Exception as e:
            print("Slack bot could not read the thread:", e)
            return False
        if not any(m.get("user") == self.bot_user_id for m in messages):
            return False
        with self._lock:
            self._joined.add((channel, thread_ts))
        return True

    # -- the Resolved button --------------------------------------------------------------
    def open_resolve(self, trigger_id, error_id, channel, message_ts):
        """Clicking ✅ Resolved: open the popup. Slack gives only 3 seconds to use trigger_id."""
        self.client.views_open(trigger_id=trigger_id, view={
            "type": "modal", "callback_id": "resolve_modal",
            "private_metadata": json.dumps({"error_id": int(error_id), "channel": channel, "ts": message_ts}),
            "title": {"type": "plain_text", "text": "Mark as resolved"},
            "submit": {"type": "plain_text", "text": "Resolve"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [{"type": "input", "block_id": "note", "optional": True,
                        "label": {"type": "plain_text", "text": "What fixed it?"},
                        "hint": {"type": "plain_text", "text": "Saved with the error, and used when it or a similar error happens again."},
                        "element": {"type": "plain_text_input", "action_id": "note", "multiline": True,
                                    "placeholder": {"type": "plain_text", "text": "e.g. added an email check before insert"}}}],
        })

    def submit_resolve(self, view, user):
        """The popup was submitted: save the resolution, mark the alert, tell the thread."""
        meta = json.loads(view["private_metadata"])
        note = (view["state"]["values"]["note"]["note"].get("value") or "").strip()
        name = user.get("name") or user.get("username") or user["id"]
        if self.resolve_fn is None:
            self.client.chat_postMessage(channel=meta["channel"], thread_ts=meta["ts"],
                                         text="⚠️ Resolving isn't available right now; nothing was changed.")
            return
        if not self.resolve_fn(meta["error_id"], user["id"], name, note):
            return                                  # someone resolved it first; the alert already says so
        channel, ts = meta["channel"], meta["ts"]
        who = f"<@{user['id']}>"
        try:
            found = self.client.conversations_history(channel=channel, latest=ts, inclusive=True, limit=1)["messages"]
            if found and found[0].get("attachments"):
                text, attachments = mark_resolved(found[0].get("text", ""), found[0]["attachments"], who, note)
                self.client.chat_update(channel=channel, ts=ts, text=text, attachments=attachments)
        except Exception as e:
            print("Could not mark the alert resolved in Slack:", e)
        text = f"✅ Resolved by {who}" + (f": {slack_escape(note)}" if note else "")
        self.client.chat_postMessage(channel=channel, thread_ts=ts, text=text)

    # -- the Details button ---------------------------------------------------------------
    def open_details(self, trigger_id, error_id):
        """A popup with the AI's detailed explanation, the error's history and the complete error.
        Only the clicker sees it; nothing is posted. Slack gives 3 seconds to use trigger_id and
        the AI takes longer, so the popup opens at once and the explanation is filled in after.
        Once written, the explanation is saved, so later clicks open complete."""
        error_id = int(error_id)
        try:
            details = self.details_fn(error_id) if self.details_fn else None
            problem = None if details else f"I can't find error #{error_id}. It may have been cleared from the database."
        except Exception as e:
            print("Could not load an error for the Details popup:", e)
            details, problem = None, f"I can't load error #{error_id} right now. Try again in a moment."
        if not details:
            self.client.views_open(trigger_id=trigger_id, view={
                "type": "modal", "title": {"type": "plain_text", "text": "Details"},
                "close": {"type": "plain_text", "text": "Close"},
                "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": problem}}]})
            return
        if details.get("explanation") or self.explain_fn is None:
            self.client.views_open(trigger_id=trigger_id, view=details_view(
                details, details.get("explanation"), failed=not details.get("explanation")))
            return
        opened = self.client.views_open(trigger_id=trigger_id, view=details_view(details))
        self.details_executor.submit(self._fill_details, opened["view"]["id"], details)

    def _fill_details(self, view_id, details):
        try:
            view = details_view(details, self.explain_fn(details["id"]))
        except Exception as e:
            print("Could not write the detailed explanation:", e)
            view = details_view(details, failed=True)
        try:
            self.client.views_update(view_id=view_id, view=view)
        except Exception as e:                      # e.g. the popup was closed before the answer came
            print("Could not update the Details popup:", e)

    # -- guards ---------------------------------------------------------------------------
    def _already_seen(self, event_id):
        if not event_id:
            return False
        with self._lock:
            if event_id in self._seen_events:
                return True
            self._seen_events[event_id] = True
            while len(self._seen_events) > 500:
                self._seen_events.popitem(last=False)
            return False

    def _allow(self, user):
        now = self.clock()
        with self._lock:
            recent = self._asked[user]
            while recent and now - recent[0] >= 60:
                recent.popleft()
            if len(recent) >= self.max_per_minute:
                return False
            recent.append(now)
            return True


def start(bot_token, app_token, answer_fn, find_error_fn, resolve_fn=None, details_fn=None, explain_fn=None,
          is_alert_channel=None):
    """Connect to Slack over Socket Mode in the background. Returns the handler."""
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    app = App(token=bot_token)
    bot = SelfHealBot(app.client, app.client.auth_test()["user_id"], answer_fn, find_error_fn,
                      resolve_fn=resolve_fn, details_fn=details_fn, explain_fn=explain_fn,
                      is_alert_channel=is_alert_channel)

    @app.event("message")
    def on_message(event, body):
        bot.handle_event(event, body.get("event_id"))

    @app.event("app_mention")
    def on_mention(event, body):
        bot.handle_event(event, body.get("event_id"))

    @app.action("resolve")
    def on_resolve_click(ack, body):
        ack()
        bot.open_resolve(body["trigger_id"], body["actions"][0]["value"], body["channel"]["id"], body["message"]["ts"])

    # "full_error" is the button's old name, still on alerts posted before the rename
    @app.action(re.compile(r"^(details|full_error)$"))
    def on_details_click(ack, body):
        ack()
        bot.open_details(body["trigger_id"], body["actions"][0]["value"])

    @app.action("open_dashboard")
    def on_dashboard_click(ack):
        ack()                                       # a link button; Slack still expects an acknowledgement

    @app.view("resolve_modal")
    def on_resolve_submit(ack, body, view):
        ack()
        bot.submit_resolve(view, body["user"])

    handler = SocketModeHandler(app, app_token)
    handler.connect()       # non-blocking: Flask keeps the main thread
    print("🤖 @SelfHeal connected to Slack (Socket Mode)")
    return handler
