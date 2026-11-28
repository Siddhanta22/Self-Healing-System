"""Pure helpers with no I/O: error classification, PII masking and Slack formatting."""
import hashlib
import re
from psycopg2 import errorcodes

def markdown_to_slack(text: str) -> str:
    """Convert the LLM's Markdown to Slack mrkdwn, which has no headings, **bold**,
    [text](url) links or language-tagged code fences."""
    # Slack requires these three escaped; do it first so the syntax we add isn't.
    text = slack_escape(text)
    parts = re.split(r"(```.*?```)", text, flags=re.DOTALL)
    for i, part in enumerate(parts):
        if part.startswith("```") and part.endswith("```") and len(part) >= 6:
            # Drop the ```python language tag, which Slack would show as code.
            parts[i] = re.sub(r"^```[A-Za-z0-9_+-]*[ \t]*(?=\n)", "```", part)
            continue
        part = re.sub(r"^[ \t]*[-*+][ \t]+", "• ", part, flags=re.MULTILINE)             # bullets
        part = re.sub(r"^#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", r"*\1*", part, flags=re.MULTILINE)  # headings
        part = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"*{m.group(1) or m.group(2)}*", part)
        part = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", part)     # links
        parts[i] = part
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()

# Maps PostgreSQL's standardized SQLSTATE codes to (category, severity,
# auto_fixable). auto_fixable means "temporary, so the app retries it
# automatically": lock and connection errors. A duplicate or a bad query fails
# the same way every time, so retrying it would only delay the error. SQLSTATE is unambiguous and version/locale-independent,
# unlike matching keywords in the free-text error message — e.g. a lock
# timeout's message contains both "lock" and "timeout", which previously
# caused it to be misclassified as CONNECTION_ISSUE depending on which
# keyword check happened to run first.
SQLSTATE_CATEGORY_MAP = {
    errorcodes.UNIQUE_VIOLATION: ("DUPLICATE_DATA", "LOW", False),
    errorcodes.LOCK_NOT_AVAILABLE: ("LOCK_CONTENTION", "MEDIUM", True),
    errorcodes.DEADLOCK_DETECTED: ("LOCK_CONTENTION", "MEDIUM", True),
    errorcodes.INSUFFICIENT_PRIVILEGE: ("PERMISSION_ERROR", "HIGH", False),
    errorcodes.INVALID_AUTHORIZATION_SPECIFICATION: ("PERMISSION_ERROR", "HIGH", False),
    errorcodes.SYNTAX_ERROR: ("QUERY_SYNTAX", "MEDIUM", False),
    errorcodes.FOREIGN_KEY_VIOLATION: ("CONSTRAINT_VIOLATION", "MEDIUM", False),
    errorcodes.NOT_NULL_VIOLATION: ("CONSTRAINT_VIOLATION", "MEDIUM", False),
    errorcodes.CHECK_VIOLATION: ("CONSTRAINT_VIOLATION", "MEDIUM", False),
    errorcodes.OUT_OF_MEMORY: ("RESOURCE_EXHAUSTION", "HIGH", False),
    errorcodes.TOO_MANY_CONNECTIONS: ("RESOURCE_EXHAUSTION", "HIGH", False),
    errorcodes.DISK_FULL: ("RESOURCE_EXHAUSTION", "HIGH", False),
    errorcodes.CONNECTION_EXCEPTION: ("CONNECTION_ISSUE", "HIGH", True),
    errorcodes.CONNECTION_DOES_NOT_EXIST: ("CONNECTION_ISSUE", "HIGH", True),
    errorcodes.CONNECTION_FAILURE: ("CONNECTION_ISSUE", "HIGH", True),
    errorcodes.SQLCLIENT_UNABLE_TO_ESTABLISH_SQLCONNECTION: ("CONNECTION_ISSUE", "HIGH", True),
}

def categorize_error(error_msg: str, error_code: str = "UNKNOWN", pgcode: str = None):
    """Categorize an error using PostgreSQL's SQLSTATE code when available.
    Falls back to keyword matching only for errors with no SQLSTATE (e.g.
    a non-Postgres Python exception)."""
    if pgcode and pgcode in SQLSTATE_CATEGORY_MAP:
        return SQLSTATE_CATEGORY_MAP[pgcode]

    error_lower = error_msg.lower()

    def has(*terms):
        # Whole-word match (allowing simple suffixes): a bare substring test
        # made "lock" match inside "block" ("...end of transaction block"),
        # misclassifying unrelated errors as lock contention.
        return any(re.search(rf"\b{re.escape(t)}(?:s|ed|ing)?\b", error_lower) for t in terms)

    # Fallback pattern matching — ordered so specific, less ambiguous terms
    # (lock, deadlock) are checked before generic ones (connection).
    if has("duplicate key", "unique constraint"):
        return "DUPLICATE_DATA", "LOW", False
    elif has("lock", "deadlock"):
        return "LOCK_CONTENTION", "MEDIUM", True
    elif has("permission", "access denied", "insufficient privilege"):
        return "PERMISSION_ERROR", "HIGH", False
    elif has("syntax", "malformed"):
        return "QUERY_SYNTAX", "MEDIUM", False
    elif has("foreign key", "constraint"):
        return "CONSTRAINT_VIOLATION", "MEDIUM", False
    elif has("out of memory", "too many connections"):
        return "RESOURCE_EXHAUSTION", "HIGH", False
    elif has("connection", "connection refused"):
        return "CONNECTION_ISSUE", "HIGH", True
    else:
        return "UNKNOWN", "MEDIUM", False


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

def scrub_pii(text: str) -> str:
    """Mask email addresses before text leaves the system (LLM prompts, the
    vector index). Names and other free-text values are not detected."""
    return _EMAIL_RE.sub("<email>", text)

def slack_escape(text: str) -> str:
    """Escape the three characters Slack treats as control characters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

_QUOTED_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_FAILING_ROW_RE = re.compile(r"Failing row contains \(.*\)", re.DOTALL)
_NONE_VALUE_RE = re.compile(r"=None\b")

def normalize_error(text: str) -> str:
    """Strip the data values out of an error message, keeping its shape.

    Used for what is sent to the LLM and stored in the vector index, so that
    (a) personal values such as email addresses don't leave the system and
    (b) the same error caused by different rows becomes one index entry instead
    of many near-duplicates. Postgres quotes literals with ' and identifiers
    with ", so only the former are masked. Names that appear unquoted in free
    text are not detected."""
    text = _FAILING_ROW_RE.sub("Failing row contains (<row>)", text)
    text = _QUOTED_LITERAL_RE.sub("'<value>'", text)
    # Our own messages print fields Python-style, so an empty one is "department=None", not
    # quoted. Mask it the same way, or one error splits into two kinds depending on the data.
    text = _NONE_VALUE_RE.sub("='<value>'", text)
    return scrub_pii(text)


def clip_for_slack(text: str, limit: int = 1200) -> str:
    """Cut long analysis at a line boundary, closing any code block left open."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0].rstrip()
    if cut.count("```") % 2:
        cut += "\n```"
    return cut + "\n_…cut short; reply in the thread to ask for the rest._"


def fingerprint(text: str) -> str:
    """Stable id for "the same error": identical once values are masked, so a
    duplicate-email error is one fingerprint no matter whose email it was."""
    return hashlib.sha1(normalize_error(text).encode()).hexdigest()[:16]


SEVERITY_STYLE = {   # emoji, attachment bar colour
    "LOW": ("🟡", "#E6B800"),
    "MEDIUM": ("🟠", "#F2711C"),
    "HIGH": ("🔴", "#D92D20"),
}

RESOLVED_COLOR = "#2EB67D"

def _context(text, block_id=None):
    block = {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}
    if block_id:
        block["block_id"] = block_id
    return block

def build_slack_payload(category, severity, auto_fixable, error_code, source, error_msg,
                        explanation, history_lines=(), dashboard_link=None, reply_hint=False,
                        attempts=1, fixed_before=(), resolve_error_id=None) -> dict:
    """The alert as a Slack Block Kit message (for the bot or a plain incoming webhook).

    `text` is the fallback shown in notifications and by clients without blocks.
    The coloured bar comes from putting the blocks inside an attachment. `reply_hint`
    adds a line inviting replies; it carries block_id "reply_hint" so a webhook post,
    which no bot answers, can drop it.

    `attempts` > 1 says the automatic retries didn't help. `fixed_before` holds
    (when, who, note) for earlier resolutions of this same error, shown so the reader
    starts from what worked last time. `resolve_error_id` adds the Resolved button."""
    emoji, color = SEVERITY_STYLE.get(severity, ("⚠️", "#888888"))
    title = category.replace("_", " ").title()
    summary = slack_escape(error_msg.strip().splitlines()[0])[:140] if error_msg.strip() else ""

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{emoji} {title} · {severity}", "emoji": True}},
        *([{"type": "context", "block_id": "reply_hint", "elements": [
            {"type": "mrkdwn", "text": "💬 *Reply in this thread* to ask questions about this error"}]}] if reply_hint else []),
        *([_context(f"🔁 *Retried {attempts - 1}× automatically*: still failing")] if attempts > 1 else []),
        *[_context(f"✅ *Fixed before* ({slack_escape(when)}, {slack_escape(who)})"
                   + (f": “{slack_escape(note)}”" if note else "")) for when, who, note in fixed_before],
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Source*\n`{source}`"},
            {"type": "mrkdwn", "text": f"*Error code*\n`{error_code}`"},
            {"type": "mrkdwn", "text": f"*Auto-fixable*\n{'Yes' if auto_fixable else 'No'}"},
            {"type": "mrkdwn", "text": f"*Severity*\n{severity.title()}"},
        ]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*What happened*\n```{slack_escape(error_msg.strip())[:2500]}```"}},
    ]
    if history_lines:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": line} for line in history_lines]})
    blocks.append({"type": "divider"})
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Analysis*\n{explanation[:2800]}"}})

    buttons = []
    if resolve_error_id is not None:
        buttons.append({"type": "button", "action_id": "resolve", "value": str(resolve_error_id), "style": "primary",
                        "text": {"type": "plain_text", "text": "✅ Resolved", "emoji": True}})
    if dashboard_link:
        buttons.append({"type": "button", "action_id": "open_dashboard", "url": dashboard_link,
                        "text": {"type": "plain_text", "text": "📊 Open in dashboard", "emoji": True}})
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})

    return {
        "text": f"{emoji} {severity}: {title}: {summary}",
        "attachments": [{"color": color, "blocks": blocks}],
    }


def mark_resolved(attachments, who: str, note: str) -> list:
    """The alert's attachments after it is resolved: a green bar, a "Resolved by" line under
    the title, and no Resolved button. `who` is Slack markup such as <@U123>. Returns a copy."""
    line = f"✅ *Resolved* by {who}" + (f" · “{slack_escape(note)}”" if note else "")
    out = []
    for a in attachments:
        blocks = [b for b in a.get("blocks", []) if b.get("block_id") != "resolved"]
        kept = []
        for b in blocks:
            if b.get("type") == "actions":
                b = {**b, "elements": [e for e in b.get("elements", []) if e.get("action_id") != "resolve"]}
                if not b["elements"]:
                    continue
            kept.append(b)
        out.append({**a, "color": RESOLVED_COLOR, "blocks": kept[:1] + [_context(line, "resolved")] + kept[1:]})
    return out


def build_recovered_payload(category, source, error_code, attempts, waited_seconds, error_msg, held_back=0,
                            max_attempts=3) -> dict:
    """The short note posted when an automatic retry worked. No LLM analysis and no buttons:
    nothing failed for the user, but the team should know the database was struggling."""
    title = category.replace("_", " ").title()
    first_line = slack_escape((error_msg.strip().splitlines() or [""])[0])[:200]
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
        f"*🩹 Recovered automatically* · {title}\n`{source}` hit `{error_code}` and succeeded on "
        f"try {attempts} of {max_attempts} (after {waited_seconds:.1f}s).\n_{first_line}_"}}]
    if held_back:
        blocks.append(_context(f"…and {held_back} more recover{'ies' if held_back != 1 else 'y'} held back since the last note"))
    return {"text": f"🩹 Recovered automatically · {title} · {source}",
            "attachments": [{"color": "#8A8F98", "blocks": blocks}]}
