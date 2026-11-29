# Self-Heal

**Errors that arrive already explained.**

Self-Heal is an automated debugging system for backend services. The moment an error is caught, it classifies the error, checks it against everything the system has seen before, works out what it means, and posts the cause, a severity label and a suggested fix to Slack. By the time an engineer opens the alert, the first stage of debugging is already done. Follow-up questions go in the alert's thread, where the **@SelfHeal** bot answers with the error, its history and similar past errors in hand.

Temporary failures, such as a lock timeout or a dropped connection, are retried automatically and usually never reach a person. When an engineer fixes something else, one click on **Resolve** records what fixed it, and the next time that error (or a similar one) appears, the alert and the bot start from that fix.

This version is built and demonstrated on PostgreSQL errors. The pipeline itself (catch, classify, retrieve similar past errors, explain, alert) is not tied to a database, and the same approach can be pointed at other parts of a backend. See [Scope](#scope).

## What I set out to build

Most of the time spent debugging goes to reading, not fixing: finding the error, working out what it means, and checking whether it has happened before. The goal was to take that work out of the loop, so an engineer starts at "which fix do I apply?" instead of "what is this?".

- **Shorter path from failure to understanding.** The explanation arrives with the alert, not after a search.
- **A system that remembers.** Every error is embedded and stored, so past incidents are searchable by meaning and feed into the next explanation. So are the fixes your team records, so the next explanation starts from what actually worked.
- **Heal what is safe to heal.** Errors that a second try can fix are retried automatically. Everything else goes to a person.
- **Trustworthy by design.** Severity, category and whether to retry come from fixed rules, so the same error is always handled the same way. The LLM explains and suggests, and a human decides what to apply.

## Debugging today vs. with Self-Heal

| | Traditional debugging | With Self-Heal |
|---|---|---|
| **How you find out** | The error sits in a log file or ticket backlog until someone looks | A Slack alert at the moment it happens |
| **Temporary failures** | A lock timeout or dropped connection reaches the user as an error | Retried automatically; the user usually never sees it, and the team gets a short note |
| **Understanding it** | Copy the stack trace into a search engine or an LLM and read through threads | A plain explanation of the cause comes with the alert |
| **Triage** | The engineer judges how serious it is | A LOW, MEDIUM or HIGH label from fixed rules, the same every time |
| **Past incidents** | Depends on someone remembering or searching old tickets | Similar past errors are found by vector search and used in the explanation |
| **First fix** | Start from scratch | A suggested fix and prevention steps written for that category of error, plus "Fixed before" with the note from last time |
| **Follow-up questions** | Open a new tab and re-explain the context | Reply in the alert's Slack thread. @SelfHeal already knows which error it is, how often it has happened and what came before |
| **Knowledge over time** | Stays in people's heads or buried in tickets | Every error is added to the index, and every resolution keeps its "What fixed it?" note, so the next one is explained with more context |

Self-Heal doesn't replace the engineer. Apart from retrying temporary failures, it doesn't change anything on its own: it gets the engineer to the point of making the decision, faster.

## What it does

- **Catches the error** at the moment it happens and stores it in an `error_logs` table with its code, message and source.
- **Classifies it** into one of seven categories with a severity (LOW, MEDIUM, HIGH). This uses fixed rules, not the LLM, so the label is always the same for the same error.
- **Heals temporary failures by itself.** Lock timeouts, deadlocks and dropped connections are retried automatically: up to 3 tries, waiting at most 2 seconds for a lock each time, with 0.5s and 1s pauses (about 7.5s in the worst case). If a retry works, the user never sees an error and Slack gets a short 🩹 "Recovered automatically" note, with no LLM call. If every try fails, the alert says "Still failing after 3 tries". Errors that would fail the same way again, such as a duplicate email, are not retried.
- **Looks up similar past errors** using vector search, so the explanation can build on what has already been seen.
- **Explains it and suggests a fix** using an OpenAI chat model (`gpt-4o-mini` by default), with a prompt written for that category of error.
- **Posts the result to Slack** as the @SelfHeal bot. Repeats of the same error within 10 minutes are counted, not re-alerted.
- **Remembers how errors were fixed.** Each alert has a **Resolve** button. It asks "What fixed it?" (optional), marks the alert's error and the repeats grouped under it as resolved, turns the alert green and says so in its thread. When the same error happens again, the new alert shows "✅ Fixed before (Nov 28, Ann): …", and the LLM is given that fix, and fixes for similar errors, as context for its analysis and its answers.
- **Explains in depth on request.** The alert stays short; its **Details** button opens a fuller explanation, the error's history and the complete error (see [What an alert looks like](#what-an-alert-looks-like)).
- **Answers follow-up questions in Slack.** Reply in an alert's thread and @SelfHeal answers about that error, keeping track of the conversation so far. Mention it in the alerts channel ("@SelfHeal what failed most today?") for a general question. It answers only in channels where it has posted alerts, since its answers draw on the database schema and recent errors; anywhere else it says so and stops. Once it has answered in a thread, follow-ups there need no @mention. Answers are short unless you ask for more.
- **Gives you a dashboard** that refreshes itself every 10 seconds, with employee records, error counts, each error's status (🔴 Open, ✅ Resolved, 🩹 Recovered), filters by severity and category plus "Open only", repeat counts, a detail view for each error (full message, how often it has happened, retries, who resolved it and how, similar past errors), and toast messages for new errors. Each error links to its Slack thread ("Open in Slack"), so the overview and the conversation are one click apart.

The app that triggers the errors is a small employee directory (add and view employees). It exists so the whole pipeline can be run and demoed end to end against a real PostgreSQL database.

## Scope

Self-Heal is a pipeline with a source plugged into the front of it. PostgreSQL is the first source, and it is the only one implemented today.

| Stage | Depends on the error source? |
|---|---|
| Catch the error and log it | Yes: each source needs its own hook (here, the Flask route handlers) |
| Classify and assign severity | Yes: the rules are specific to the source (here, PostgreSQL SQLSTATE codes) |
| Category-specific prompt | Yes: a lock error and an application exception need different advice |
| Embed, search past errors, explain | No |
| Slack alert and @SelfHeal bot | No |

Adding another source, such as application exceptions or a terminal or log stream, means writing its catch hook, its classification rules and its prompts. The retrieval, explanation and alerting stages are reused as they are. That extension is planned (see [Future scope](#future-scope)), not built.

## What an alert looks like

```
🟠 Employee table locked during insert · Medium
┃ Cause  Another transaction held a lock on the employee table.
┃ Check  Find the blocking session: SELECT pid, query FROM pg_stat_activity WHERE …
┃ Fix    • Keep long-running transactions short
┃        • Retry the insert once the lock clears
┃        More steps and an example in Details
┃
┃  Table lock detected while inserting employee (…): canceling statement due to lock timeout
┃
┃ Still failing after 3 tries · Happened 4 times since Nov 28: 3 failed, 1 fixed itself on retry
┃ ✅ Fixed before by Ann on Nov 21: "killed a long-running report query"      ← opens that thread
┃ Similar: #12 Table locked while listing employees                          ← opens #12's thread
┃ [Resolve]  [Details]  [Dashboard]
┃ #42 · Lock contention · Reply in this thread to ask the bot anything

   └ Engineer:  how do I find which session is holding the lock?
   └ Self-Heal: Run SELECT pid, query FROM pg_stat_activity WHERE …
```

- **Title:** written by the LLM (at most 60 characters), with a rule-based fallback such as "Lock contention in add_employee". It is shown once and is also the phone notification. The dot shows severity and turns into ✅ when the alert is resolved.
- **Cause and fix come first,** in a fixed format (Cause, an optional Check, 1–3 Fix steps, an optional code snippet), so every alert reads the same way. The alert shows the first 2 steps, so Slack doesn't fold it behind "Show more"; the rest is in Details. A reply that ignores the format is shown as it is.
- **The error itself** is shortened to its first line and DETAIL line.
- **Details** opens a popup, visible only to whoever clicked. It holds a longer explanation (What happened, Why it happens, How to fix it with every step and code, How to stop it happening again), the error's history and past fixes, and the complete unmasked error with its source, time, codes and tries. The explanation is written by the LLM on the first click (one extra call, from masked text like every other call) and saved, so later clicks open instantly and cost nothing. The popup opens at once and fills in a few seconds later, because Slack allows an app only 3 seconds to open one.
- **Links stay in Slack:** "Fixed before" and "Similar" open the earlier alert's thread, or the dashboard when there isn't one.
- **Recovered notes** (🩹) and resolved alerts (✅) use the same layout. Alerts sent through the backup webhook leave out Resolve, Details and the reply hint, and show every Fix step and the code instead, since no bot is there to handle them.

## How it works

```mermaid
graph LR
    A[Database error] --> R{Temporary?}
    R -- "yes: retry up to 3 tries" --> OK[Recovered: short note]
    R -- "no, or retries failed" --> B[Log to Postgres]
    B --> C[Classify by SQLSTATE]
    C --> D[Wrap in category prompt]
    D --> E[Search FAISS for similar errors and past fixes]
    E --> F[LLM explains and suggests a fix]
    F --> G[Slack alert from @SelfHeal]
    G --> I[Thread replies answered by @SelfHeal]
    G --> J[Resolved: note saved for next time]
    J -.-> E
    B --> H[Embed and store in FAISS]
```

**Retry first.** A lock or connection error is retried in the same request (on a fresh connection for connection errors). Only when every try fails does the error go through the steps below. A success after a failed try is logged as `recovered` and gets the short note instead. If a connection drops after the database had already saved a row, the retry hits that same row as a duplicate; that is treated as a success.

1. **Catch and log.** Flask route handlers catch the exception. The error goes into the `error_logs` table.
2. **Classify.** PostgreSQL attaches a standard five-character SQLSTATE code to every error (for example `23505` for a duplicate key, `55P03` for a lock timeout). The code is looked up in a table to get the category and severity. If an error has no code, a fallback matches whole words in the message.
3. **Build the prompt.** Each category has its own prompt, such as "You are a database expert specializing in data integrity", so a lock error and a permissions error get different advice.
4. **Find similar past errors.** The error text, with email addresses, quoted values and empty (`None`) fields masked, is turned into a 1536-number vector by OpenAI's `text-embedding-3-small` and compared against every stored error in FAISS. This lookup happens *before* the new error is stored, so an error is never matched against itself. Matches are kept only if their squared L2 distance is 0.5 or less. In testing, the same error with different values scored 0.0, closely related errors 0.3 to 0.4, different errors on the same table 0.6 and up, and unrelated text 1.9 and up. If nothing passes, the LLM answers from its own knowledge.
5. **Explain.** The error, any matching past errors and past fixes go to the chat model through a LangChain pipeline. The prompt sets an expert persona and focus for the category and asks for the fixed alert format (title, cause, optional check, fix steps, optional code).
6. **Alert.** The answer is converted from Markdown to Slack formatting and posted by the @SelfHeal bot. Where it was posted is saved on the error's row. If the bot can't post (no token, or a Slack API failure), the incoming webhook posts the alert instead, so it isn't lost; replies to that one aren't answered. Steps 4 to 6 run in a background thread, so the request that hit the error gets its response immediately. The error is then added to FAISS (once per distinct error), so the next similar error has more to draw on.
7. **Answer follow-ups.** The bot keeps a connection open to Slack (Socket Mode, so no public URL is needed). A reply in an alert's thread is matched to its error through the saved message ID. In any other thread the bot answers only if it was mentioned or has already answered there, so a conversation continues without repeating the mention. The bot posts "Looking into it…", builds a prompt from the error, the thread so far, the database schema, recent errors and past fixes, and replaces the placeholder with the answer. It ignores its own messages, edits and other threads, answers an event Slack resends only once, and lets each person ask 5 questions a minute.
8. **Resolve.** The Resolve button opens a popup; on submit the resolution (who, when, the note) is saved in a `resolutions` table and linked to the alert's error and the repeats grouped under it. Older occurrences, which had their own alerts, are not touched. The alert is updated in place and the thread is told. Past resolutions are looked up by the error's fingerprint (same error) and through the similar errors found in step 4, and their notes, masked, go into the LLM's context.
9. **Details.** The Details button opens a popup at once with the alert's full analysis and the error's history, then asks the LLM for a longer explanation in the background and fills it in. The explanation builds on the alert's analysis and any past fixes, is saved on the error's row, and is reused on later clicks. Resolving an error clears its saved explanations, so the next one includes the new fix. Two clicks at the same time make one LLM call.

OpenAI only sees masked text: error messages, questions, thread history and resolution notes have emails and quoted values replaced, and no employee rows are sent. The Slack alert itself shows the original error, so the engineer can see which value conflicted.

### Error categories

| Category | Severity | Example trigger |
|---|---|---|
| DUPLICATE_DATA | LOW | Inserting an email that already exists |
| LOCK_CONTENTION | MEDIUM | Lock timeout or deadlock |
| QUERY_SYNTAX | MEDIUM | Malformed SQL |
| CONSTRAINT_VIOLATION | MEDIUM | Foreign key, not-null or check failure |
| PERMISSION_ERROR | HIGH | Insufficient privilege |
| RESOURCE_EXHAUSTION | HIGH | Out of memory, too many connections, disk full |
| CONNECTION_ISSUE | HIGH | Connection refused or dropped |

Anything that doesn't match is labelled `UNKNOWN` (MEDIUM) and still gets an explanation.

## Tech stack

| Layer | Tools |
|---|---|
| Backend | Python, Flask, psycopg2 |
| Database | PostgreSQL |
| Vector search | FAISS (exact search, `IndexFlatL2`) |
| LLM and embeddings | OpenAI chat model (`OPENAI_CHAT_MODEL`, default `gpt-4o-mini`), `text-embedding-3-small` |
| Orchestration | LangChain |
| Slack | `slack_bolt` bot over Socket Mode; incoming webhook as backup |
| Frontend | Flask templates (Jinja2), vanilla JavaScript, plain CSS, no build step |

## Run it locally

### Prerequisites

- Python 3.10, 3.11 or 3.12 (uv installs one for you if needed)
- [uv](https://docs.astral.sh/uv/), the package manager: `brew install uv` or `curl -LsSf https://astral.sh/uv/install.sh | sh`
- A running PostgreSQL instance
- An OpenAI API key
- A Slack workspace where you can install an app (see [Set up the Slack bot](#set-up-the-slack-bot)). A bare incoming webhook is enough for alerts without the bot

### 1. Create the database

```sql
CREATE DATABASE self_healing_app;
\c self_healing_app;

CREATE TABLE employee (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT UNIQUE NOT NULL,
  department TEXT,
  joining_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE error_logs (
  id SERIAL PRIMARY KEY,
  error_code TEXT,
  error_message TEXT NOT NULL,
  source TEXT,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  severity TEXT,
  pgcode TEXT   -- the SQLSTATE; added automatically on startup if missing
);
```

On startup the app adds the rest itself: the fingerprint, Slack link, retry, alert-grouping, title, analysis and explanation columns on `error_logs`, and the `resolutions` table. Running it against an existing database is safe.

### 2. Configure environment variables

Create a `.env` file in the project root. It is gitignored.

```bash
OPENAI_API_KEY=sk-your-key-here
OPENAI_CHAT_MODEL=gpt-4o-mini   # optional; this is the default
SLACK_BOT_TOKEN=xoxb-...        # the bot: posts alerts and answers questions
SLACK_APP_TOKEN=xapp-...        # Socket Mode connection
SLACK_CHANNEL=#alerts           # where alerts go: name or ID (with the ID, the bot answers there even before the first alert)
SLACK_WEBHOOK=https://hooks.slack.com/services/xxx/yyy/zzz   # backup for alerts
DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/self_healing_app
APP_URL=http://127.0.0.1:5001   # used for the "Open in dashboard" button in alerts
```

The app needs the bot settings, the webhook, or both. With only the webhook, alerts arrive but nobody answers replies.

Optional:
- `CORS_ORIGINS=https://a.example,https://b.example` lets those sites call the API. By default no cross-origin access is allowed, since the dashboard is served by the app itself.
- `ALLOWED_HOSTS=localhost,127.0.0.1,::1` (the default) lists the host names the app answers to. Requests for any other name are refused, so a website can't reach the local API by pointing its own domain at your machine (DNS rebinding). Add a name here if you open the app through one.
- The app reloads itself when you edit the code; `FLASK_RELOAD=0` turns that off. `FLASK_DEBUG=1` also turns on Flask's in-browser debugger, which is off by default because it runs any code for whoever can reach the app.

### Set up the Slack bot

At [api.slack.com/apps](https://api.slack.com/apps), create an app (or open your existing one):

1. **Socket Mode:** turn it on and generate an app-level token with the `connections:write` scope. That's `SLACK_APP_TOKEN`.
2. **OAuth & Permissions → Bot Token Scopes:** add `chat:write`, `app_mentions:read` and `channels:history` (`groups:history` too for a private channel).
3. **Interactivity & Shortcuts:** turn on (no Request URL is needed with Socket Mode). The Resolve and Details buttons and their popups don't work without it.
4. **Event Subscriptions:** turn on, and under *Subscribe to bot events* add `app_mention` and `message.channels` (for a private channel, also `message.groups`).
5. **App Home / Basic Information:** name it Self-Heal, with username `selfheal`.
6. **Install App:** install (or reinstall) to the workspace and copy the Bot User OAuth Token. That's `SLACK_BOT_TOKEN`.
7. In the alerts channel, run `/invite @Self-Heal`.

### 3. Install and start

```bash
uv sync                    # creates .venv and installs exactly the versions in uv.lock
uv run python db_app.py
```

Without uv, `pip install -r requirements.txt` installs the same versions; that file is generated from `uv.lock`.

### 4. Open it

- Dashboard: `http://127.0.0.1:5001/`
- Questions: in Slack, reply under an alert or mention @SelfHeal. The terminal prints "@SelfHeal connected to Slack" when the bot is ready.

The app runs on port 5001 (set `PORT` in `.env` to change it). It avoids 5000 because macOS's AirPlay Receiver listens there and answers with a 403, which looks like the app is broken.

### 5. Trigger an error

- **Duplicate key:** add an employee, then add another with the same email.
- **Lock timeout:** in `psql`, run `BEGIN; LOCK TABLE employee IN ACCESS EXCLUSIVE MODE;` and leave the transaction open. Then add an employee from the dashboard. After about 7.5 seconds (3 tries) the insert gives up and an alert says it was retried. Run `ROLLBACK;` to release the lock.
- **Automatic recovery:** do the same, but run `ROLLBACK;` within 2–3 seconds of clicking Add. A retry succeeds, the employee is added, and Slack gets a 🩹 "Recovered automatically" note.

## Tests

```bash
uv run pytest                          # unit tests only; the integration tests are skipped

createdb self_healing_test             # a throwaway database: its tables are emptied on every test
TEST_DATABASE_URL=postgresql://localhost/self_healing_test uv run pytest
```

The integration tests cover the employee endpoints, duplicate and lock errors, 40 simultaneous requests (a regression test for lost writes), index lookup, posting alerts by bot or webhook, linking alerts to their errors, what the bot sends to OpenAI, automatic retries (a lock that clears mid-retry, one that never does, dropped connections), resolving an alert and its grouped repeats, past fixes reaching new alerts and answers masked, and the Details explanation (written once from masked text, saved, and refreshed after a resolve). The unit tests cover the alert and popup layouts, the bot's message handling (which messages it answers or ignores, thread history, repeated events, rate limits), and the Resolve and Details buttons and popups with a fake Slack client. OpenAI and Slack are never called.

## Dependencies

Managed with [uv](https://docs.astral.sh/uv/). `pyproject.toml` lists the packages the app uses directly, each allowed to move only within its current major version; `uv.lock` pins every package, including the ones pulled in underneath, so every machine installs the same set.

```bash
uv add <package>                        # add one (updates both files)
uv lock --upgrade-package <package>     # upgrade one, within its major version
uv sync                                 # install exactly what uv.lock says
uv export --frozen --no-dev --no-hashes --no-emit-project --no-header --no-annotate -o requirements.txt   # after any change
```

Run the tests after any upgrade before committing it.

## Project layout

| Path | Purpose |
|---|---|
| `db_app.py` | The application: routes, connection pool, RAG pipeline, background alerts, the answers @SelfHeal gives |
| `slack_bot.py` | @SelfHeal: which Slack messages it answers, thread history, rate limits, the Resolve and Details buttons, and the Socket Mode connection |
| `error_utils.py` | Error classification, masking of personal data, the alert and popup layouts (no I/O) |
| `pyproject.toml`, `uv.lock` | Dependencies: the direct ones with their allowed ranges, and every package pinned exactly (see [Dependencies](#dependencies)) |
| `requirements.txt` | Generated from `uv.lock` for plain pip; don't edit by hand |
| `tests/` | Unit tests, plus integration tests that run when `TEST_DATABASE_URL` is set (see [Tests](#tests)) |
| `templates/` | Dashboard (`index.html`) |
| `static/styles.css` | Styling |
| `error_vectordb.py`, `empty_vectordb.py`, `llm.py` | Standalone helper scripts: add one error to the index, rebuild the whole index from `error_logs` (`uv run python empty_vectordb.py`, worth running once after upgrading), and a retrieval test |
| `faiss_index/` | The vector index on disk, created at runtime and gitignored |

## Known limitations

- Not deployed anywhere. It runs locally and doesn't handle live traffic.
- The dashboard and its API have no login. Anyone who can reach the app can read the employees and errors and add employees. By default Flask listens only on your own machine, and requests for host names outside `ALLOWED_HOSTS` are refused; putting it on a network would need authentication first.
- The app uses a pool of 10 database connections, one per request, and runs on Flask's development server. Beyond that many simultaneous requests, further ones wait up to 10 seconds for a free connection.
- The bot runs inside the app's process and is started by `uv run python db_app.py`, so it answers only while the app is running. A production server such as gunicorn would need it started another way.
- Only alerts posted by the bot can be replied to. Alerts sent through the backup webhook, or posted before the bot was set up, have no thread the bot recognises.
- Email addresses and quoted values are masked before an error is sent to OpenAI or stored in the index. Other personal data, such as a name that appears unquoted in an error message, is not detected. The Slack alert shows the original error.
- The LLM's answer is not checked before it goes to Slack. A confident but wrong fix is possible, which is why nothing is applied automatically.
- Alert grouping is kept in memory, so a restart starts a new 10-minute window.
- Only the add-employee and list-employees paths are wired into error handling and automatic retry; other code would need to use `run_with_retry`. Of the seven categories, duplicate-data, lock (both recovered and failed), and not-null constraint errors have been tested end to end.
- The dashboard loads the 100 most recent errors. Its filters and its "High Severity", "Open" and "Recovered" counts cover those, not the whole table.
- The bot reads a thread's last 6 messages as context; anything earlier in a long thread is not used.
- A resolution can't be undone yet. If the fix didn't work, the next alert for that error shows "Fixed before", which makes it visible.
- While the database is locked, a request waits up to about 7.5 seconds before failing, the cost of three tries.
- Resolutions show the resolver's Slack username, not their display name (that needs the `users:read` scope).
- Errors logged before automatic retry existed count as Open until someone resolves them.

## Future scope

**Slack bot**
- **More alert buttons:** Mute for an hour, and Reopen for a resolution made by mistake.
- **Slash commands** such as `/selfheal top` and `/selfheal status`, and a daily digest of errors.

**Fixes**
- **LLM-written fixes as pull requests.** Temporary errors already recover by themselves (see automatic retry). The next tier: fixes written by the LLM would be opened as a pull request for a human to review. Sensitive categories, such as permissions, would stay notify-only.
- **Check the LLM's output** before posting, for example confirming that suggested SQL parses.

**Coverage**
- **More error sources.** Catch errors from the wider backend, such as application exceptions, terminal output and log streams, not just database calls. Classification and prompts would then depend on the source as well as the error type.
- **More SQLSTATE codes** in the category table, such as a missing table or column.

**Reliability**
- A production server (gunicorn) and a durable job queue for alerts, so a restart can't drop one in flight.
- Broader detection of personal data (names, phone numbers) before it reaches the LLM.

**Operations**
- Error trend dashboards, and alerts when error rates spike.
- Docker and docker-compose for one-command setup.
