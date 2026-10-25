"""Validation for the chatbot's read-only SQL box.

This is a first line of defence. The real guarantees come from running the
query in a READ ONLY transaction with a statement timeout (see db_app.py), and
ideally from connecting as a database role that only has SELECT privileges.
"""
import re

FORBIDDEN_WORDS = {
    "DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "CREATE", "TRUNCATE", "GRANT",
    "REVOKE", "COPY", "EXEC", "EXECUTE", "CALL", "DO", "INTO", "VACUUM", "REINDEX",
    "COMMENT", "LOCK", "LISTEN", "NOTIFY", "SET", "RESET", "COMMIT", "ROLLBACK", "BEGIN",
}
# Functions that read the server's filesystem, change state, sleep, or reach out
# of the database. Matched as prefixes of the function name.
FORBIDDEN_FUNCTION_PREFIXES = (
    "pg_read", "pg_ls_", "pg_stat_file", "pg_sleep", "pg_terminate", "pg_cancel",
    "pg_reload", "pg_rotate", "pg_switch", "pg_create", "pg_drop", "pg_advisory",
    "lo_", "set_config", "dblink", "query_to_xml", "xpath", "current_setting",
    "pg_logical", "pg_replication", "pg_promote", "nextval", "setval",
)

_STRING_OR_QUOTED_IDENT = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_DOLLAR_QUOTED = re.compile(r"\$(\w*)\$.*?\$\1\$", re.DOTALL)

def validate_readonly_query(query: str):
    """Return (ok, error_message). Words inside string literals, quoted
    identifiers and comments are ignored, so `LIKE '%update%'` is fine but
    `created_at` is no longer mistaken for CREATE."""
    query = (query or "").strip()
    if not query:
        return False, "query is required"

    stripped = _COMMENTS.sub(" ", query)
    stripped = _DOLLAR_QUOTED.sub("''", stripped)
    stripped = _STRING_OR_QUOTED_IDENT.sub("''", stripped)

    body = stripped.rstrip().rstrip(";").rstrip()
    if ";" in body:
        return False, "Only a single statement is allowed"

    words = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", body)
    if not words or words[0].upper() not in ("SELECT", "WITH"):
        return False, "Only SELECT queries are allowed"

    for w in words:
        if w.upper() in FORBIDDEN_WORDS:
            return False, f"Query contains forbidden keyword: {w.upper()}"
    for name in re.findall(r"([A-Za-z_][A-Za-z_0-9]*)\s*\(", body):
        if name.lower().startswith(FORBIDDEN_FUNCTION_PREFIXES):
            return False, f"Query uses a forbidden function: {name.lower()}"
    return True, None
