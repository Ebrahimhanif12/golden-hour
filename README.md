# Golden Hour

One service for the banks of Byte City. It receives events, investigates where stolen money went, asks the right
bank to act, and keeps a record of every step and its reason.

Phase 1 is the foundation: event intake, runs, bank connections, recovery after a restart, and the bank documents.
The case agent and the portal API come next.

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

## The bank documents

```powershell
.venv\Scripts\python -m app.documents ingest       # read what is new (also runs at every start)
.venv\Scripts\python -m app.documents rules        # the freeze rules in force
.venv\Scripts\python -m app.documents show NB-C14  # one document and its record
```

## How it works

| File | Job |
|---|---|
| `app/events.py` | `POST /events`: check the key, store the event, answer 200. Decides which run an event belongs to |
| `app/worker.py` | One worker for each run handles stored events in order. Catches up after a restart |
| `app/city_client.py` | Every call to the city: key, rate limit, retries, log |
| `app/documents.py`, `app/policy.py` | Reads each document once into a structured rule. Decides which rules are in force |
| `app/llm.py` | The model, and the cost of each call |
| `app/records.py`, `app/privacy.py` | Steps and logs, without phone numbers |
| `app/models.py`, `app/db.py`, `app/config.py` | Tables, sessions, settings |

- **The events table is the queue.** An event is stored before the city gets its 200, so a crash loses nothing.
- **A run is not its `run_id`.** A new Test Runner starts again at R-1. An unknown bank token shows that it is a new run.
- **A timeout is not a failure.** After 504 an action may have worked, so it is never repeated blindly.
- **Code decides which document counts, not the model.** Only the five banks and the City Banking Office can issue rules.

## Tests

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```
