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


# Any characters but spaces and the punctuation that surrounds a value in an error message,
# so addresses in other scripts (ann@例え.テスト), which the signup form accepts, are masked too.
_LOCAL_PART = r"[^\s@()<>\[\]'\",;:=/\\|]+"     # before the @ (not "email=" or a path before it)
_DOMAIN_LABEL = r"[^\s@()<>\[\]'\",;:=/\\|.]+"  # one dot-separated part after it
_EMAIL_RE = re.compile(rf"{_LOCAL_PART}@(?:{_DOMAIN_LABEL}\.)+{_DOMAIN_LABEL}")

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

def quote_value(value) -> str:
    """A value for our own error messages, quoted the way PostgreSQL quotes literals ('O''Brien'),
    so normalize_error masks it whole. Python's repr would switch to double quotes for a value
    with an apostrophe, and the masking would leave part of it showing."""
    if value is None:
        return "None"
    # Control characters written as \n, \t like repr did, so a value can't split the message's first line
    text = re.sub(r"[\x00-\x1f]", lambda m: repr(m.group())[1:-1], str(value))
    return "'" + text.replace("'", "''") + "'"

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
RECOVERED_COLOR = "#8A8F98"
TITLE_MAX = 60

def _context(text, block_id=None):
    block = {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}
    if block_id:
        block["block_id"] = block_id
    return block

def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}

def _label(category: str) -> str:
    """DUPLICATE_DATA -> Duplicate data"""
    return category.replace("_", " ").capitalize()

def fallback_title(category: str, source: str) -> str:
    """The rule-based title, used when the AI's title is missing or unusable."""
    return f"{_label(category)} in {source}" if source else _label(category)


# The analysis the LLM is asked for (see ALERT_FORMAT in db_app.py):
#   Title: …   Cause: …   Check: … (optional)   Fix: - … (1-3)   Code: ```…``` (optional)
# Labels may come bold ("**Fix:**"), and values may carry stray asterisks.
_FIELD_RE = re.compile(r"^\s*\**\s*(title|cause|check|fix|code)\s*\**\s*:\s*\**\s*(.*?)\s*\**\s*$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")

def parse_analysis(text):
    """Read the LLM's fixed-format analysis into {title, cause, check, fix: [...], code}.
    Returns None when the reply doesn't follow the format (no Cause or no Fix step), so the
    caller can show the text as it is instead of losing it.

    Fix steps start at a bullet or number; other lines continue the step before them. The code
    is the first fenced block after "Code:"; anything after its closing fence is ignored."""
    if not text:
        return None
    fields = {"title": "", "cause": "", "check": "", "fix": [], "code": []}
    current, in_fence = None, False
    for line in text.strip().splitlines():
        stripped = line.strip()
        if current == "done":
            break
        if current == "code" and stripped.startswith("```"):
            if in_fence:
                current = "done"                  # the closing fence: the analysis ends here
            in_fence = True
            continue
        if in_fence:
            fields["code"].append(line.rstrip())
            continue
        m = _FIELD_RE.match(line)
        if m:
            current, value = m.group(1).lower(), m.group(2).strip()
            if current == "fix":
                if value:
                    fields["fix"].append(_BULLET_RE.sub("", value))
            elif current == "code":
                if value.startswith("```"):
                    in_fence = True
                elif value:
                    fields["code"].append(value)
                    current = "done"
            else:
                fields[current] = value
            continue
        if not stripped or current is None:
            continue
        if current == "fix":
            if _BULLET_RE.match(line) or not fields["fix"]:
                fields["fix"].append(_BULLET_RE.sub("", line).strip())
            else:
                fields["fix"][-1] += " " + stripped     # a step wrapped onto the next line
        elif current == "code":
            fields["code"].append(line.rstrip())
        else:
            fields[current] = f"{fields[current]} {stripped}".strip()

    fix = [f.strip().strip("*").strip() for f in fields["fix"]]
    fix = [f for f in fix if re.search(r"\w", f)][:3]
    cause = fields["cause"].strip("*").strip()
    if not cause or not fix:
        return None
    title = fields["title"].strip('*"“”\' ')
    code = "\n".join(fields["code"]).strip()
    check = fields["check"].strip("*").strip()
    return {"title": title if 0 < len(title) <= TITLE_MAX else None, "cause": cause,
            "check": check or None, "fix": fix, "code": code or None}


def _code_text(text: str) -> str:
    """Escaped for Slack, with any ``` inside broken up so it can't end the code block early."""
    return slack_escape(text).replace("```", "`​``")

def _escaped_chunks(text: str, size: int):
    """Split text into escaped pieces of at most `size` characters, never inside &lt; and the like."""
    chunks, current = [], ""
    for ch in text:
        piece = _code_text(ch)
        if len(current) + len(piece) > size:
            chunks.append(current)
            current = ""
        current += piece
    return chunks + [current] if current else chunks


def short_error(error_msg: str, limit: int = 300):
    """(text, was_cut): the error's first line plus its DETAIL line, at most `limit` characters.
    The full text is one click away (the Full error popup, or the dashboard)."""
    lines = [l.rstrip() for l in error_msg.strip().splitlines() if l.strip()]
    keep = lines[:1] + [l for l in lines[1:] if l.lstrip().startswith("DETAIL")][:1]
    text, cut = "\n".join(keep), len(keep) < len(lines)
    if len(text) > limit:
        text, cut = text[:limit].rstrip() + "…", True
    return text, cut


ALERT_FIX_STEPS = 2     # more makes Slack fold the alert behind "Show more"; the rest is in Details


def _analysis_texts(analysis, parsed, interactive) -> list:
    """The analysis as section texts: cause (and check), then fix. Separate sections keep each
    one short, so Slack doesn't fold it. With a Details button, only the first steps are shown
    and the rest (and the code) is left to Details; without one, everything is shown."""
    if not parsed:
        if analysis:
            return [clip_for_slack(markdown_to_slack(analysis), limit=1500)]
        return ["_Automated analysis is unavailable right now; see the server logs._"]
    head = f"*Cause*  {markdown_to_slack(parsed['cause'])}"
    if parsed["check"]:
        head += f"\n*Check*  {markdown_to_slack(parsed['check'])}"
    steps, code, hint = parsed["fix"], parsed["code"], ""
    if interactive:
        more, example = len(steps) > ALERT_FIX_STEPS, bool(code)
        hint = ("More steps and an example" if more and example else "More steps" if more
                else "An example" if example else "")
        steps, code = steps[:ALERT_FIX_STEPS], None
    fix = "*Fix*\n" + "\n".join(f"• {markdown_to_slack(f)}" for f in steps)
    if code:
        fix += f"\n```{_code_text(code[:1200])}```"
    if hint:
        fix += f"\n_{hint} in *Details*._"
    return [clip_for_slack(head, limit=2800), clip_for_slack(fix, limit=2800)]   # Slack's limit is 3000 a block


def _fixed_before_line(when, who, note, url) -> str:
    label = f"<{url}|Fixed before>" if url else "Fixed before"
    return (f"✅ {label} by {slack_escape(who)} on {slack_escape(when)}"
            + (f": “{slack_escape(note)}”" if note else ""))


def history_text(count, since, recovered=0, held_back=0):
    """How often this error has happened, for the alert's evidence line. `count` includes `recovered`."""
    if count <= 1:
        return "First time seen"
    text = f"Happened {count} times since {since}"
    if recovered:
        text += (f": {count - recovered} failed, {recovered} "
                 f"{'fixed itself' if recovered == 1 else 'fixed themselves'} on retry")
    if held_back:
        text += f" · {held_back} repeat{'s' if held_back != 1 else ''} since the last alert"
    return text


def build_slack_payload(*, category, severity, error_msg, analysis, source="", error_id=None, error_code="",
                        seen="", attempts=1, fixed_before=(), similar=(), dashboard_link=None,
                        interactive=False) -> dict:
    """The alert as a Slack message.

    The title is shown once, as the message text (it is also the phone notification), and the
    details sit in an attachment so the bar can carry the severity colour. Order: cause and fix,
    the short error, one evidence line, past fixes and similar errors (linked), buttons, footer.

    `analysis` is the LLM's reply (fixed format, or free text as a fallback, or None).
    `fixed_before` holds (when, who, note, url) and `similar` holds (id, summary, url).
    `interactive` is True when the bot posts it: only then can Resolve, Details and
    replies be handled, so the webhook version leaves them out."""
    emoji, color = SEVERITY_STYLE.get(severity, ("⚠️", "#888888"))
    parsed = parse_analysis(analysis)
    title = (parsed and parsed["title"]) or fallback_title(category, source)

    short, cut = short_error(error_msg)
    error_block = f"```{_code_text(short)}```" if short else ""
    if cut:
        error_block += "\n_…cut short. " + ("Click *Details* to see all of it._" if interactive and error_id
                                            else "The full error is in the dashboard._")

    blocks = [_section(t) for t in _analysis_texts(analysis, parsed, interactive and error_id is not None)]
    if error_block:
        blocks.append(_section(error_block))
    evidence = [f"*Still failing* after {attempts} tries"] if attempts > 1 else []
    if seen:
        evidence.append(seen)
    if evidence:
        blocks.append(_context(" · ".join(evidence)))
    for fix in fixed_before:
        blocks.append(_context(_fixed_before_line(*fix)))
    if similar:
        links = [f"<{url}|#{sid} {slack_escape(summary)}>" if url else f"#{sid} {slack_escape(summary)}"
                 for sid, summary, url in similar]
        blocks.append(_context("Similar: " + " · ".join(links)))

    buttons = []
    if interactive and error_id is not None:
        buttons.append({"type": "button", "action_id": "resolve", "value": str(error_id), "style": "primary",
                        "text": {"type": "plain_text", "text": "Resolve"}})
        buttons.append({"type": "button", "action_id": "details", "value": str(error_id),
                        "text": {"type": "plain_text", "text": "Details"}})
    if dashboard_link:
        buttons.append({"type": "button", "action_id": "open_dashboard", "url": dashboard_link,
                        "text": {"type": "plain_text", "text": "Dashboard"}})
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})

    footer = [f"#{error_id}" if error_id is not None else "", _label(category)]
    if interactive and error_id is not None:
        footer.append("Reply in this thread to ask the bot anything")
    blocks.append(_context(" · ".join(f for f in footer if f), "footer"))

    return {"text": f"{emoji} *{slack_escape(title)}* · {severity.title()}",
            "attachments": [{"color": color, "blocks": blocks}]}


def mark_resolved(text: str, attachments, who: str, note: str):
    """(text, attachments) for an alert after it is resolved: the title's severity dot becomes ✅
    and its severity "Resolved", the bar turns green, a "Resolved by" line goes on top, and the
    Resolve button goes. `text` may come back from Slack with the dot as :shortcode:.
    `who` is Slack markup such as <@U123>. Returns copies."""
    text = re.sub(r"^\S+\s", "✅ ", text.strip(), count=1)
    text = re.sub(r" · \w+$", " · Resolved", text)
    line = f"Resolved by {who}" + (f" · “{slack_escape(note)}”" if note else "")
    out = []
    for a in attachments:
        kept = []
        for b in a.get("blocks", []):
            if b.get("block_id") == "resolved":
                continue
            if b.get("type") == "actions":
                b = {**b, "elements": [e for e in b.get("elements", []) if e.get("action_id") != "resolve"]}
                if not b["elements"]:
                    continue
            kept.append(b)
        out.append({**a, "color": RESOLVED_COLOR, "blocks": [_context(line, "resolved")] + kept})
    return text, out


def build_recovered_payload(category, source, error_code, attempts, waited_seconds, error_msg, held_back=0,
                            max_attempts=3, error_id=None) -> dict:
    """The short note posted when an automatic retry worked. No LLM analysis and no buttons:
    nothing failed for the user, but the team should know the database was struggling."""
    short, _ = short_error(error_msg, limit=200)
    blocks = [_section(f"Succeeded on try {attempts} of {max_attempts}, after {waited_seconds:.1f}s. "
                       "Nothing for anyone to do.")]
    if short:
        blocks.append(_section(f"```{_code_text(short)}```"))
    footer = [f"#{error_id}" if error_id is not None else "", _label(category)]
    if held_back:
        footer.append(f"{held_back} more recover{'ies' if held_back != 1 else 'y'} since the last note")
    blocks.append(_context(" · ".join(f for f in footer if f), "footer"))
    return {"text": f"🩹 *{slack_escape(fallback_title(category, source))}* · Recovered",
            "attachments": [{"color": RECOVERED_COLOR, "blocks": blocks}]}


_HEADING_RE = re.compile(r"^\s*#{1,6}\s")

def _explanation_texts(explanation: str) -> list:
    """The AI's Markdown explanation as section texts, one per heading, each under Slack's limit."""
    parts, current, in_fence = [], [], False
    for line in explanation.strip().splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and _HEADING_RE.match(line) and current:
            parts.append(current)
            current = []
        current.append(line)
    if current:
        parts.append(current)
    texts = [markdown_to_slack("\n".join(p)) for p in parts]
    return [clip_for_slack(t, limit=2900) for t in texts if t][:20]


DETAILS_LOADING = "_Writing a detailed explanation… this takes a few seconds._"
DETAILS_FAILED = "_The detailed explanation isn't available right now. Close this and click *Details* again to retry._"


def details_view(d: dict, explanation: str = None, failed: bool = False) -> dict:
    """The Details popup. Only the person who clicked sees it. Top to bottom: the title, the AI's
    detailed explanation (or a note that it is being written or failed, with the alert's own
    analysis in full meanwhile), the error's
    history and past fixes, then the complete, unmasked error and its facts.
    `d` comes from db_app.error_details()."""
    title = d.get("title") or fallback_title(d["category"], d["source"])
    blocks = [_section(f"*{slack_escape(title)}*")]
    if explanation:
        blocks += [_section(t) for t in _explanation_texts(explanation)]
    else:
        blocks.append(_section(DETAILS_FAILED if failed else DETAILS_LOADING))
        # Meanwhile, the alert's own analysis in full: the steps and code the alert left for Details
        parsed = parse_analysis(d.get("analysis"))
        if parsed:
            blocks += [_section(t) for t in _analysis_texts(d["analysis"], parsed, interactive=False)]

    history = [f"*History*\n{d['history']}"] + [_fixed_before_line(*f) for f in d.get("fixed_before", [])]
    blocks += [{"type": "divider"}, _section("\n".join(history)), {"type": "divider"}]

    chunks = _escaped_chunks(d["error_message"].strip() or "(empty message)", 2900)[:20]
    if d["recovered"]:
        tries = f"{d['attempts']} (recovered on try {d['attempts']})"
    elif not d["auto_fixable"]:
        tries = f"{d['attempts']} (not retried: a retry would fail the same way)"
    else:
        tries = f"{d['attempts']}" + (" (still failing after retries)" if d["attempts"] > 1 else "")
    codes = d["error_code"] + (f" · PostgreSQL {d['pgcode']}" if d.get("pgcode") else "")
    facts = [("Where", d["source"]), ("When", d["created_at"]),
             ("Category", f"{_label(d['category'])} · {d['severity'].title()}"), ("Codes", codes), ("Tries", tries)]
    blocks += [_section("*Full error*")] + [_section(f"```{c}```") for c in chunks]
    blocks.append(_section("\n".join(f"*{k}*  {slack_escape(str(v))}" for k, v in facts)))
    blocks.append(_context("Questions? Reply in the alert's thread and the bot will answer."))
    return {"type": "modal", "title": {"type": "plain_text", "text": f"Error #{d['id']}"[:24]},
            "close": {"type": "plain_text", "text": "Close"}, "blocks": blocks}
