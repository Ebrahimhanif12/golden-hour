"""What every case needs: its city, clock, memory, the caller, and a way to write down each step."""
import asyncio
import json
import logging
from collections.abc import Awaitable
from typing import Any, TypeVar

from pydantic import BaseModel

from app.agent import store
from app.agent.actions import ActionDesk, CaseActions, RunOver
from app.agent.clock import CityClock
from app.agent.rules import Rulebook, load_rulebook
from app.agent.store import db
from app.city_client import CityClient, RunRef
from app.config import settings
from app.documents import read_pdf
from app.llm import Llm, LlmUnavailable
from app.models import Case, Message, Statement
from app.records import record_step

log = logging.getLogger("agent")
T = TypeVar("T", bound=BaseModel)

LLM_RETRY_SECONDS = 5


async def read_files(
    files: list[dict[str, Any]], run: RunRef, city: CityClient, llm: Llm
) -> str | None:
    """The text of a caller's files, each under its id."""
    if not files:
        return None
    parts = []
    for file in files:
        try:
            text, _ = await read_pdf(
                await city.download(file["url"], run=run), llm,
                run_instance_id=run.instance_id, case_id=run.case_id,
            )  # fmt: skip
        except Exception as error:  # an unreadable file is a fact about the case, not a reason to stop
            log.warning("could not read %s: %s", file["id"], error)
            text = "[this file could not be read]"
        parts.append(f"[{file['id']} {file['name']}]\n{text}")
    return "\n\n".join(parts)


class CaseContext:
    """One open case while it is being worked on."""

    def __init__(
        self, case: Case, run: RunRef, clock: CityClock, city: CityClient, llm: Llm, desk: ActionDesk
    ):
        self.case_id = case.id
        self.city_case_id = case.city_case_id
        self.run = run
        self.clock = clock
        self.city = city
        self.llm = llm
        self.actions = CaseActions(city, desk, run, case.city_case_id, clock)
        self._memory: dict[str, Any] = dict(case.state or {})
        self._changed = asyncio.Event()
        self._asking: dict[tuple[str, str], asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------ waiting and background work

    def wake(self) -> None:
        """Something happened that may matter to this case."""
        self._changed.set()

    async def wait_for_change(self, minutes: float) -> bool:
        """True if something happened, False if only the time went by."""
        try:
            await asyncio.wait_for(self._changed.wait(), max(0.05, self.clock.real_seconds(minutes)))
        except TimeoutError:
            pass
        changed = self._changed.is_set()
        self._changed.clear()
        return changed

    def spawn(self, work: Awaitable[Any]) -> asyncio.Task:
        """Work beside the main line of the case. It wakes the case when it ends."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) and not isinstance(error, RunOver):
            log.error("case %s: background work failed", self.city_case_id, exc_info=error)
        self.wake()

    async def cancel_tasks(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ records

    async def step(self, kind: str, summary: str, **details: Any) -> None:
        log.info("%s %s: %s", self.city_case_id, kind, summary)
        await db(
            record_step, self.run.instance_id, kind, summary,
            case_id=self.case_id, city_at=self.clock.now().isoformat(timespec="seconds"), **details,
        )  # fmt: skip

    async def update(self, **values: Any) -> None:
        await db(store.update_case, self.case_id, **values)

    async def messages(self) -> list[Message]:
        return await db(store.case_messages, self.case_id)

    async def statements(self) -> list[Statement]:
        return await db(store.case_statements, self.case_id)

    async def rulebook(self) -> Rulebook:
        return await load_rulebook(self.run.instance_id, self.clock.now())

    # ------------------------------------------------------------ decisions

    async def decide(self, key: str, schema: type[T], system: str, facts: dict[str, Any], *, smart: bool) -> T:
        """Asks the LLM once. The answer is remembered, so a restart can't change a decision."""
        if key in self._memory:
            return schema.model_validate(self._memory[key])
        while True:
            try:
                answer = await self.llm.structured(
                    schema, system=system, user=json.dumps(facts, ensure_ascii=False, indent=1, default=str),
                    model=settings.model_smart if smart else settings.model_fast,
                    purpose=key.split(":")[0], run_instance_id=self.run.instance_id, case_id=self.case_id,
                )  # fmt: skip
                break
            except LlmUnavailable:
                raise
            except Exception as error:
                log.warning("case %s: no answer from the LLM for %s: %s", self.city_case_id, key, error)
                if self.clock.minutes_left() <= 0:
                    raise RunOver("the LLM didn't answer before the run ended") from error
                await asyncio.sleep(LLM_RETRY_SECONDS)
        await self.remember(key, answer.model_dump())
        return answer

    def recall(self, key: str) -> Any:
        return self._memory.get(key)

    async def remember(self, key: str, value: Any) -> None:
        self._memory[key] = value
        await db(store.remember, self.case_id, key, value)

    async def claims(self) -> dict[str, Any]:
        """Everything that the callers wrote, said and sent, marked as claims."""
        return {
            "<claims>": {
                "messages": [
                    {"id": m.message_id, "writer": m.customer["name"], "at": m.city_at, "text": m.text, "files": m.file_text}
                    for m in await self.messages()
                ],
                "answers_when_asked": [
                    {"info": s.info, "status": s.status, "text": s.text, "files": s.file_text}
                    for s in await self.statements()
                ],
            },
            "</claims>": "",
        }

    # ------------------------------------------------------------ the caller

    async def ask(self, info: str, message_id: str) -> Statement | None:
        """Asks a caller for one thing, once. Later calls share the first answer."""
        key = (info, message_id)
        if key not in self._asking:
            self._asking[key] = self.spawn(self._ask(info, message_id))
        await asyncio.shield(self._asking[key])
        return next(
            (s for s in await self.statements() if s.info == info and s.message_id == message_id), None
        )

    async def _ask(self, info: str, message_id: str) -> None:
        known = any(s.info == info and s.message_id == message_id for s in await self.statements())
        if known:
            return
        body = {"type": "ASK_CALLER", "info": info, "message_id": message_id}
        action = await self.actions.perform(f"{self.case_id}:ask:{info}:{message_id}", body)
        answer = action.result
        file_text = await read_files(answer.get("attachments") or [], self.run, self.city, self.llm)
        await db(store.save_statement, self.run.instance_id, message_id, info, answer, file_text)
        await self.step(
            "ASKED_CALLER",
            {"AVAILABLE": f"The caller answered {info}", "LATER": f"The caller will send {info} later",
             "NONE": f"The caller doesn't have {info}"}[answer["status"]],
            request=body, result={**answer, "file_text": file_text},
            evidence=[answer["evidence_id"]] if answer.get("evidence_id") else [],
        )  # fmt: skip
