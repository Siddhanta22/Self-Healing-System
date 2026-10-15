# Self-Heal

**Errors that arrive already explained.**

Self-Heal is an automated debugging system for backend services. The moment an error is caught, it classifies the error, checks it against everything the system has seen before, works out what it means, and posts the cause, a severity label and a suggested fix to Slack. By the time an engineer opens the alert, the first stage of debugging is already done.

This version is built and demonstrated on PostgreSQL errors. The pipeline itself (catch, classify, retrieve similar past errors, explain, alert) is not tied to a database, and the same approach can be pointed at other parts of a backend. See [Scope](#scope).

## What I set out to build

Most of the time spent debugging goes to reading, not fixing: finding the error, working out what it means, and checking whether it has happened before. The goal was to take that work out of the loop, so an engineer starts at "which fix do I apply?" instead of "what is this?".

- **Shorter path from failure to understanding.** The explanation arrives with the alert, not after a search.
- **A system that remembers.** Every error is embedded and stored, so past incidents are searchable by meaning and feed into the next explanation.
- **Trustworthy by design.** Severity and category come from fixed rules, so the same error always gets the same label. The LLM explains and suggests, and a human decides what to apply.

## Debugging today vs. with Self-Heal

| | Traditional debugging | With Self-Heal |
|---|---|---|
| **How you find out** | The error sits in a log file or ticket backlog until someone looks | A Slack alert at the moment it happens |
| **Understanding it** | Copy the stack trace into a search engine or an LLM and read through threads | A plain explanation of the cause comes with the alert |
| **Triage** | The engineer judges how serious it is | A LOW, MEDIUM or HIGH label from fixed rules, the same every time |
| **Past incidents** | Depends on someone remembering or searching old tickets | Similar past errors are found by vector search and used in the explanation |
| **First fix** | Start from scratch | A suggested fix and prevention steps written for that category of error |
| **Follow-up questions** | Open a new tab and re-explain the context | A chatbot link in the alert, which already knows the recent errors and database stats |
| **Knowledge over time** | Stays in people's heads or buried in tickets | Every error is added to the index, so the next one is explained with more context |

Self-Heal doesn't replace the engineer, and it doesn't apply fixes on its own. It gets them to the point of making the decision, faster.

## What it does

- **Catches the error** at the moment it happens and stores it in an `error_logs` table with its code, message and source.
- **Classifies it** into one of seven categories with a severity (LOW, MEDIUM, HIGH). This uses fixed rules, not the LLM, so the label is always the same for the same error.
- **Looks up similar past errors** using vector search, so the explanation can build on what has already been seen.
- **Explains it and suggests a fix** using GPT-3.5, with a prompt written for that category of error.
- **Posts the result to Slack**, with a link to a chatbot for follow-up questions.
- **Gives you a dashboard** with employee records, error counts, severity badges and a read-only SQL box.

The app that triggers the errors is a small employee directory (add and view employees). It exists so the whole pipeline can be run and demoed end to end against a real PostgreSQL database.

## Scope

Self-Heal is a pipeline with a source plugged into the front of it. PostgreSQL is the first source, and it is the only one implemented today.

| Stage | Depends on the error source? |
|---|---|
| Catch the error and log it | Yes: each source needs its own hook (here, the Flask route handlers) |
| Classify and assign severity | Yes: the rules are specific to the source (here, PostgreSQL SQLSTATE codes) |
| Category-specific prompt | Yes: a lock error and an application exception need different advice |
| Embed, search past errors, explain | No |
| Slack alert and chatbot | No |

Adding another source, such as application exceptions or a terminal or log stream, means writing its catch hook, its classification rules and its prompts. The retrieval, explanation and alerting stages are reused as they are. That extension is planned (see [Future scope](#future-scope)), not built.

## What an alert looks like

```
LOCK_CONTENTION Error (Severity: MEDIUM)
Error Code: LOCK_NOT_AVAILABLE
Source: add_employee
Error Details:
  Table lock detected while inserting employee (name=..., email=..., department=...):
  canceling statement due to lock timeout
Auto-fixable: No

Expert Analysis:
  <what the lock is, likely cause, how to find the blocking session,
   how to fix it and how to prevent it>

Need more help? Open the Self-Healing Chatbot
```

## How it works

```mermaid
graph LR
    A[Database error] --> B[Log to Postgres]
    B --> C[Classify by SQLSTATE]
    C --> D[Wrap in category prompt]
    D --> E[Search FAISS for similar past errors]
    E --> F[GPT-3.5 explains and suggests a fix]
    F --> G[Slack alert]
    B --> H[Embed and store in FAISS]
```

1. **Catch and log.** Flask route handlers catch the exception. The error goes into the `error_logs` table.
2. **Classify.** PostgreSQL attaches a standard five-character SQLSTATE code to every error (for example `23505` for a duplicate key, `55P03` for a lock timeout). The code is looked up in a table to get the category and severity. If an error has no code, a fallback matches whole words in the message.
3. **Build the prompt.** Each category has its own prompt, such as "You are a database expert specializing in data integrity", so a lock error and a permissions error get different advice.
4. **Find similar past errors.** The prompt is turned into a 1536-number vector by OpenAI's `text-embedding-3-small` and compared against every stored error in FAISS. Matches are kept only if their squared L2 distance is 1.0 or less. In testing, related errors scored about 0.5 and unrelated text scored about 1.9, so anything above 1.0 is treated as unrelated. If nothing passes, the LLM answers from its own knowledge.
5. **Explain.** The question and any matching past errors go to GPT-3.5, through a LangChain pipeline.
6. **Alert.** The answer is posted to a Slack incoming webhook. Every new error is also embedded and added to FAISS, so the next similar error has more to draw on.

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
| LLM and embeddings | OpenAI GPT-3.5-turbo, `text-embedding-3-small` |
| Orchestration | LangChain |
| Alerts | Slack incoming webhooks |
| Frontend | Flask templates (Jinja2), vanilla JavaScript, plain CSS, no build step |

## Run it locally

### Prerequisites

- Python 3.10 or newer
- A running PostgreSQL instance
- An OpenAI API key
- A Slack incoming webhook URL (required: the app reads `SLACK_WEBHOOK` at startup and won't start without it)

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
  severity TEXT -- reserved; severity is currently computed on the fly, not stored
);
```

### 2. Configure environment variables

Create a `.env` file in the project root. It is gitignored.

```bash
OPENAI_API_KEY=sk-your-key-here
SLACK_WEBHOOK=https://hooks.slack.com/services/xxx/yyy/zzz
DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/self_healing_app
CHATBOT_URL=http://127.0.0.1:5000/chat
```

`CHATBOT_URL` is the link placed in each Slack alert. Change it if you run the app somewhere other than your own machine.

### 3. Install and start

```bash
pip install -r requirements.txt
python3 db_app.py
```

### 4. Open it

- Dashboard: `http://127.0.0.1:5000/`
- Chatbot: `http://127.0.0.1:5000/chat`

On macOS, use `127.0.0.1` rather than `localhost`. The AirPlay Receiver service listens on port 5000 and answers `localhost` requests with a 403.

### 5. Trigger an error

- **Duplicate key:** add an employee, then add another with the same email.
- **Lock timeout:** in `psql`, run `BEGIN; LOCK TABLE employee IN ACCESS EXCLUSIVE MODE;` and leave the transaction open. Then add an employee from the dashboard. After 5 seconds the insert times out and an alert is posted. Run `ROLLBACK;` to release the lock.

## Project layout

| Path | Purpose |
|---|---|
| `db_app.py` | The whole application: routes, error classification, RAG pipeline, Slack alerts |
| `templates/` | Dashboard (`index.html`) and chatbot (`chat.html`) |
| `static/styles.css` | Styling |
| `error_vectordb.py`, `empty_vectordb.py`, `llm.py` | Standalone helper scripts from development (adding one error to the index, rebuilding the index from `error_logs`, and a retrieval test) |
| `faiss_index/` | The vector index on disk, created at runtime and gitignored |

## Known limitations

- Not deployed anywhere. It runs locally and doesn't handle live traffic.
- The app uses one shared database connection and has no connection pool. It is reset between requests, but it would not hold up under concurrent load.
- The chatbot's SQL box accepts SELECT statements only, but this is a keyword check and not a real SQL parser.
- Error messages are sent to OpenAI as written. If they contain personal data such as email addresses, that data leaves the system, and nothing scrubs it first.
- The LLM's answer is not checked before it goes to Slack. A confident but wrong fix is possible, which is why nothing is applied automatically.
- A Slack failure is not retried, and repeated identical errors are not grouped together.
- Only the add-employee path is wired into error handling, and of the seven categories only duplicate-data and lock errors have been tested end to end.
- `auto_fixable` is a label shown in the alert. No code acts on it yet.

## Future scope

**Fixes**
- **Tiered auto-recovery.** Mechanical fixes, such as retrying a transient connection error, would run automatically. Fixes written by the LLM would be opened as a pull request for a human to review. Sensitive categories, such as permissions, would stay notify-only.
- **Check the LLM's output** before posting, for example confirming that suggested SQL parses.

**Coverage**
- **More error sources.** Catch errors from the wider backend, such as application exceptions, terminal output and log streams, not just database calls. Classification and prompts would then depend on the source as well as the error type.
- **More SQLSTATE codes** in the category table, such as a missing table or column.

**Reliability**
- Connection pooling, and moving the LLM and Slack steps to a background task so requests don't wait several seconds.
- Slack retries and de-duplication of repeated alerts.
- Scrubbing personal data from error messages before they reach the LLM.
- A real SQL parser for the chatbot's query box.

**Operations**
- Error trend dashboards, and alerts when error rates spike.
- Docker and docker-compose for one-command setup.
