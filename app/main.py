"""The application: starts everything, and serves the event API, /health and the front end.

Run it as ONE process (no --workers): the run workers and the rate limits live in memory.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select

from app import events
from app.city_client import CityClient
from app.config import settings
from app.db import init_db, session_scope
from app.documents import ingest
from app.llm import Llm
from app.logs import setup_logging
from app.models import Document, Event, Policy, RunBank, RunInstance
from app.policy import SCHEMA_VERSION
from app.portal import admin, auth, cases, notices
from app.portal.security import seed_admin
from app.worker import ACTIVE, Workers

log = logging.getLogger("main")
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    init_db()
    seed_admin()
    city, llm = CityClient(), Llm()
    workers = Workers(city, llm)
    app.state.workers = workers
    loop, ingesting = asyncio.get_running_loop(), asyncio.Lock()

    async def read_documents() -> None:
        async with ingesting:
            await ingest(city, llm)

    def start_ingest() -> bool:
        """Called from a request's thread."""
        if ingesting.locked():
            return False
        loop.call_soon_threadsafe(lambda: workers.spawn(read_documents()))
        return True

    app.state.start_ingest = start_ingest
    log.info("started as %s against %s", settings.env_label, settings.city_url)
    # Both go on in the background, so that events are answered from the first second.
    workers.spawn(workers.recover())
    if settings.ingest_on_startup:
        workers.spawn(read_documents())
    yield
    await workers.stop()
    await city.close()
    await llm.close()


app = FastAPI(title="Golden Hour", lifespan=lifespan)
for module in (events, auth, admin, cases, notices):
    app.include_router(module.router)


@app.get("/health")
def health() -> dict[str, Any]:
    with session_scope() as session:
        runs = session.scalars(
            select(RunInstance)
            .where(RunInstance.env_label == settings.env_label, RunInstance.status.in_(ACTIVE))
            .order_by(RunInstance.id)
        ).all()
        connected = session.execute(
            select(RunBank.run_instance_id, RunBank.bank_id).where(RunBank.connected.is_(True))
        ).all()
        return {
            "status": "ok",
            "env": settings.env_label,
            "documents": session.scalar(select(func.count()).select_from(Document)),
            "documents_read": session.scalar(
                select(func.count(Document.id)).join(
                    Policy,
                    (Policy.content_hash == Document.content_hash) & (Policy.schema_version == SCHEMA_VERSION),
                )
            ),
            "events_pending": session.scalar(select(func.count(Event.id)).where(Event.status == "PENDING")),
            "events_failed": session.scalar(select(func.count(Event.id)).where(Event.status == "FAILED")),
            "active_runs": [
                {
                    "run_id": run.run_id,
                    "instance": run.id,
                    "status": run.status,
                    "last_n": run.last_n_processed,
                    "banks": sorted(bank for instance_id, bank in connected if instance_id == run.id),
                }
                for run in runs
            ],
        }


# Last, because a mount at "/" answers everything that no route above took.
if FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
