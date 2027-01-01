# Golden Hour

One service for the banks of Byte City. It receives events, investigates where stolen money went, asks the right
bank to act, and keeps a record of every step and its reason.

The front end in `frontend/` is served at `/`, and its JSON API is under `/api`.

## Run it

Copy `.env.example` to `.env` and fill it in. Then choose one:

**Python 3.12, with SQLite**

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m app.documents ingest     # once, a few minutes
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

**Docker, with Postgres**

```powershell
docker compose up --build
```

Use one process only, without `--workers`. Check it at <http://localhost:8000/health>. Stop it with Ctrl+C and start it
with the same command: it catches up by itself.

## Connect it to Byte City

Register `http://host.docker.internal:8000/events` on the Test Runner's dashboard, <http://localhost:12027>, and put the
key in `.env` as `CITY_KEY`. For the Evaluator, change `CITY_URL` and `CITY_KEY`, and set `ENV_LABEL=EVAL`.

## Deploy on Render

1. **Postgres**: New > Postgres, region Singapore, version 16. Copy its *Internal* Database URL.
2. **Web service**: New > Web Service, this repository, branch `main`, language Docker, region Singapore, instance type
   Starter, health check path `/health`, one instance. Render sets `PORT`.
3. **Environment**: every variable of `.env.example`. `CITY_URL` must be an address that Render can reach. The Test
   Runner on your own computer (`localhost`) is not, so it needs a public tunnel.
4. Register `https://<service>.onrender.com/events` on the dashboard. `/health` shows when all documents are read.

For the Evaluator, change `CITY_URL`, `CITY_KEY` and `ENV_LABEL=EVAL`. Don't deploy during a run: for a moment the old and
the new process would both work on it.

## The portal

The admin comes from `ADMIN_EMAIL` and `ADMIN_PASSWORD`. Officers sign up on the first page, and the admin approves them.
Suspending a bank or an officer works at the next request, and never stops the agent.

An officer sees a case only if a customer wrote to their bank, the money passed through it, or we froze money there. In a
case with several banks:

| | The bank it is about | Other banks in the case |
|---|---|---|
| Path of the money, amounts, decisions | yes | yes |
| Account ids and customer names | yes | no: "NEON account 1", "a customer of NEON" |
| Reasons and evidence of a step at one bank | yes | no, only that it happened and how it ended |
| The caller's words, and our message to them | the bank they wrote to | no |
| Everyday payments on a watched account | yes | no |

`app/portal/visibility.py` does this on the server. Names are found by exact match, so a name that someone spelled
differently in free text can stay visible.

## Optional tasks, and how to check them

Sign in as the admin to see every case, or as an officer to see what one bank may see. To look at the pages without a
run, open the first page with `?mock=1`: it uses made-up data, offers test logins, and never talks to the server. Hiding
other banks' accounts happens on the server, so check that with a real officer account, not in mock mode.

| Task | Where to check it |
|---|---|
| **Linked cases** | A case page shows "Linked cases" under its header when two cases share an account or payment, with a step "Cases linked". The link works both ways. An officer only sees links to cases of their own bank |
| **Money map** | "Where the money went" on a case page. Green is frozen money. The same transfers are in a table below it |
| **Officer corrections** | As an officer, open a case and press "Mark this decision as wrong" under a step. The note appears at the step and under "Officer corrections". Later cases of the same kind get it as advice, and a step "Correction used" appears when the system applied it |
| **Private logs** | Phone numbers are replaced by `[phone hidden]` before anything is written. Check the steps of a case, Admin > Activity, and the log of the service. The code is `app/privacy.py`, and the tests are in `tests/` |

## Stop and restart the backend

- **On Render**: open the web service, then Manual Deploy > Restart service. To stop it completely, use Settings >
  Suspend, and later Resume.
- **On your own computer**: Ctrl+C, then the same start command. With Docker: `docker compose restart`.

Nothing is lost. Events and actions are saved in the database before they are handled or sent. After a start the service
reads the whole inbox of each active run, adds the events it missed, and continues its open cases. Check `/health`:
`events_pending` goes back to 0. Render may start the new process before it stops the old one, so restart between runs
when you can. To test a stop in the middle of a run, Suspend and Resume never have two processes at work.

## The bank documents

```powershell
.venv\Scripts\python -m app.documents ingest       # read what is new (also runs at every start)
.venv\Scripts\python -m app.documents rules        # the freeze rules in force
.venv\Scripts\python -m app.documents show NB-C14  # one document and its record
```

## How it works

The reasons behind the main choices, and their trade-offs, are in [docs/design-decisions.md](docs/design-decisions.md).
The diagrams are in [docs/architecture.md](docs/architecture.md).

| File | Job |
|---|---|
| `app/events.py` | `POST /events`: check the key, store the event, answer 200. Decides which run an event belongs to |
| `app/worker.py` | One worker for each run handles stored events in order. Catches up after a restart |
| `app/city_client.py` | Every call to the city: key, rate limit, retries, log |
| `app/documents.py`, `app/policy.py` | Reads each document once into a structured rule. Decides which rules are in force |
| `app/llm.py` | The model, and the cost of each call |
| `app/records.py`, `app/privacy.py` | Steps and logs, without phone numbers |
| `app/models.py`, `app/db.py`, `app/config.py` | Tables, sessions, settings |
| `app/portal/` | The front end's API: `security.py` (sign-in), `visibility.py` (what a bank may see), and the endpoints |

### The case agent

| File in `app/agent/` | Job | LLM |
|---|---|---|
| `dispatcher.py` | Hands each event to its case. Every case runs in its own task and never blocks another | |
| `triage.py` | What does the writer want, and does it belong to an open case? | small |
| `investigate.py` | A theft report from start to end | |
| `tracer.py` | Follows the money by bookkeeping, to the exact stolen amount on each account | |
| `profile.py` | Turns bank records into the facts that matter for a judgement | |
| `rules.py` | Which document allows a freeze now, and what it needs for this amount | |
| `evidence.py`, `freezer.py` | Gather that evidence, request, adapt to refusals, renew and confirm | small, for police reports |
| `release.py` | Checks who asks and where the money came from, then releases or refuses | large |
| `answers.py` | Answers questions from the bank's documents and notices | small |
| `closer.py` | Closes a case. Code decides the outcome, the LLM writes the two texts | large |
| `actions.py` | Saves each action before it is sent, so a crash or a timeout can't lose or repeat it | |
| `schemas.py` | Every prompt, and the shape of every answer | |

- **The LLM judges, code acts.** The LLM says whether a payment was theft and whether a receiver is honest. Amounts,
  accounts, documents, limits and deadlines come from code, so a persuasive message can't change them.
- **Never on a claim alone.** Every freeze request carries the transfer that brought the money to that account.
- **The API wins over a document.** A refusal changes the next request, and a freeze that ends early changes the renewals.
- **A case with a freeze stays open** until 4 city minutes before the end, because a closed case can't confirm a freeze
  when a bank changes its rule.
- **Officer corrections** are shown to the LLM in later cases of the same kind, and the case records which one it used.

### The foundation

- **The events table is the queue.** An event is stored before the city gets its 200, so a crash loses nothing.
- **A run is not its `run_id`.** A new Test Runner starts again at R-1. An unknown bank token shows that it is a new run.
- **A timeout is not a failure.** After 504 an action may have worked, so it is never repeated blindly.
- **Code decides which document counts, not the model.** Only the five banks and the City Banking Office can issue rules.

## Tests

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```
