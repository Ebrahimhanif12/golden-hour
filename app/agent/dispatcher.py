"""Connects events to cases. The run's worker only hands over; all thinking happens in tasks of their own."""
import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable
from typing import Any

from app.agent import store
from app.agent.actions import ActionDesk, RunOver
from app.agent.answers import write_answer
from app.agent.context import CaseContext, read_files
from app.agent.investigate import investigate
from app.agent.release import handle_release
from app.agent.schemas import Triage
from app.agent.store import db
from app.agent.triage import find_open_case, triage
from app.city_client import CityClient, CityError, OutcomeUnknown, RunRef
from app.llm import Llm
from app.models import Case, Message
from app.records import record_step

log = logging.getLogger("agent")

CASE_KINDS = {"THEFT_REPORT": investigate, "RELEASE_REQUEST": handle_release}
RETRY_SECONDS = 3
RECEIVED = {
    "bangla": "আপনার বার্তা পেয়েছি, ধন্যবাদ। বিষয়টি দেখা হচ্ছে। অ্যাকাউন্টের তথ্য আমরা শুধু মালিককেই জানাতে পারি, "
    "তাই তাঁকে নিজের ব্যাংক থেকে লিখতে বলুন। কাউকে PIN বা কোড দেবেন না।",
    "banglish": "Apnar message peyechi, dhonnobad. Bishoy ta dekha hocche. Account er tottho amra shudhu malik kei janate "
    "pari, tai take nijer bank theke likhte bolun. Kauke PIN ba code deben na.",
    "english": "We have received your message, thank you. The matter is being looked into. We can share account details only "
    "with the owner, so please ask them to write from their own bank. Never give anyone a PIN or a code.",
}


class Agent:
    def __init__(self, city: CityClient, llm: Llm):
        self._city = city
        self._llm = llm
        self._desk = ActionDesk()
        self._cases: dict[int, CaseContext] = {}  # cases being worked on
        self._runs: dict[int, set[int]] = defaultdict(set)
        self._opening: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # one message at a time may open a case
        self._messages: set[tuple[int, str]] = set()
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------ events

    def on_message(self, run: RunRef, message_id: str) -> None:
        key = (run.instance_id, message_id)
        if key not in self._messages:
            self._messages.add(key)
            self._spawn(self._handle_message(run, message_id))

    def on_action_result(self, run: RunRef, action_id: str, result: dict[str, Any]) -> None:
        self._desk.deliver(run.instance_id, action_id, result)

    def on_caller_update(self, run: RunRef, event: dict[str, Any]) -> None:
        self._spawn(self._save_update(run, event))

    def on_change(self, run: RunRef) -> None:
        """A transfer was seen, a freeze lapsed or a rule changed: every open case looks again."""
        for case_id in self._runs[run.instance_id]:
            self._cases[case_id].wake()

    async def resume(self, run: RunRef) -> None:
        """After a restart: takes up every open case and every message that was not finished."""
        for case in await db(store.run_cases, run.instance_id, only_open=True):
            if case.id not in self._cases:
                self._spawn(self._work_on(case, run))
        for message_id in await db(store.unhandled_messages, run.instance_id):
            self.on_message(run, message_id)

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ messages

    async def _handle_message(self, run: RunRef, message_id: str) -> None:
        message = await db(store.get_message, run.instance_id, message_id)
        if message.handled:
            return
        if message.attachments and message.file_text is None:
            message.file_text = await read_files(message.attachments, run, self._city, self._llm)
            await db(store.update_message, message.id, file_text=message.file_text)
        read = await self._triage(run, message)
        if read.intent in CASE_KINDS:
            await self._put_in_case(run, message, read)
        else:
            await self._answer(run, message, read)
        await db(store.update_message, message.id, handled=True)

    async def _triage(self, run: RunRef, message: Message) -> Triage:
        if message.triage:
            return Triage.model_validate(message.triage)
        read = await self._insist(lambda: triage(message, run, self._city, self._llm), message)
        message.triage = read.model_dump()
        await db(store.update_message, message.id, triage=message.triage, intent=read.intent)
        await db(
            record_step, message.run_instance_id, "TRIAGE", f"{message.message_id}: {read.intent}. {read.summary}",
            bank_id=message.bank_id, city_at=message.city_at, result=message.triage, uncertainty=read.uncertainty,
        )  # fmt: skip
        return read

    async def _put_in_case(self, run: RunRef, message: Message, read: Triage) -> None:
        async with self._opening[run.instance_id]:
            if read.intent == "THEFT_REPORT":
                found = await self._insist(lambda: find_open_case(message, read, self._llm), message)
                if found:
                    await self._join_case(run, message, read, *found)
                    return
            case = await self._open_case(run, message, read)
        await self._file_triage(run, message, read, case.id, f"Opened case {case.city_case_id}")
        self._spawn(self._work_on(case, run))

    async def _open_case(self, run: RunRef, message: Message, read: Triage) -> Case:
        try:
            city_case_id = await self._city.open_case(run, [message.message_id])
        except CityError as error:
            if error.code != "MESSAGE_IN_CASE":
                raise
            city_case_id = error.body["case_id"]  # opened just before a restart
        case_id = await db(
            store.create_case, run_instance_id=run.instance_id, city_case_id=city_case_id, title=read.summary,
            kind=read.intent, banks=[message.bank_id], language=read.language, urgent=read.intent == "THEFT_REPORT",
            amount_reported=read.claimed_amount,
        )  # fmt: skip
        await db(store.update_message, message.id, case_id=case_id)
        return await db(store.get_case, case_id)

    async def _join_case(self, run: RunRef, message: Message, read: Triage, case: Case, why: str) -> None:
        try:
            await self._city.add_message(run, case.city_case_id, message.message_id)
        except CityError as error:
            if error.code != "MESSAGE_IN_CASE":
                raise
        await db(store.update_message, message.id, case_id=case.id)
        await self._file_triage(run, message, read, case.id, f"Added to case {case.city_case_id}, because {why}")
        if not read.about_own_account:
            # A relative is told only that the report arrived (City Notice 2), so no LLM writes this.
            await self._reply(run, message, RECEIVED[read.language])
        if case.id in self._cases:
            self._cases[case.id].wake()

    async def _file_triage(self, run: RunRef, message: Message, read: Triage, case_id: int, summary: str) -> None:
        await db(store.assign_llm_costs, run.instance_id, message.message_id, case_id)
        await db(
            record_step, run.instance_id, "MESSAGE_FILED", f"{summary}: {read.summary}", case_id=case_id,
            bank_id=message.bank_id, city_at=message.city_at, uncertainty=read.uncertainty,
            result={"message_id": message.message_id, "text": message.text, "files": message.file_text, **read.model_dump()},
        )  # fmt: skip

    async def _answer(self, run: RunRef, message: Message, read: Triage) -> None:
        clock = await db(store.load_clock, run.instance_id)
        answer = await self._insist(
            lambda: write_answer(message, read, run, clock, self._city, self._llm), message
        )
        await self._reply(run, message, answer.message)
        # Our own record only: the city has no case for a question, but an officer can still follow it.
        case_id = await db(
            store.create_case, run_instance_id=run.instance_id, title=read.summary, kind=read.intent,
            banks=[message.bank_id], language=read.language, status="CLOSED", outcome="ANSWERED", unsure=not answer.sure,
            message_to_caller=answer.message,
        )  # fmt: skip
        await db(store.update_message, message.id, case_id=case_id)
        await self._file_triage(run, message, read, case_id, "Answered without a case")
        await db(
            record_step, run.instance_id, "ANSWERED", "Replied to the customer", case_id=case_id, bank_id=message.bank_id,
            city_at=clock.now().isoformat(timespec="seconds"), result={"message": answer.message, "notices": answer.notice_ids},
            documents=answer.document_ids, uncertainty=None if answer.sure else "The documents don't fully answer this",
        )  # fmt: skip

    async def _reply(self, run: RunRef, message: Message, text: str) -> None:
        try:
            await self._city.reply(run, message.message_id, text)
        except OutcomeUnknown:
            log.warning("no answer to the reply to %s; it is not sent twice", message.message_id)
        await db(store.update_message, message.id, reply=text)

    async def _save_update(self, run: RunRef, event: dict[str, Any]) -> None:
        """A caller sent what they had promised."""
        message = await db(store.get_message, run.instance_id, event["message_id"])
        ref = RunRef(run.run_id, run.instance_id, message.case_id)
        file_text = await read_files(event["attachments"], ref, self._city, self._llm)
        answer = {**event, "status": "AVAILABLE"}
        await db(store.save_statement, run.instance_id, event["message_id"], event["info"], answer, file_text)
        if message.case_id in self._cases:
            self._cases[message.case_id].wake()

    # ------------------------------------------------------------ cases

    async def _work_on(self, case: Case, run: RunRef) -> None:
        """Works on a case until it is closed. A problem stops neither the case nor the other cases."""
        clock = await db(store.load_clock, run.instance_id)
        if clock is None or case.id in self._cases:
            return
        ref = RunRef(run.run_id, run.instance_id, case.id)
        ctx = CaseContext(case, ref, clock, self._city, self._llm, self._desk)
        self._cases[case.id] = ctx
        self._runs[run.instance_id].add(case.id)
        try:
            while True:
                try:
                    await CASE_KINDS[case.kind](ctx)
                    return
                except RunOver as over:
                    await ctx.update(status="CLOSED", urgent=False, unsure=True)
                    await ctx.step("RUN_OVER", f"The case could not be closed in time: {over}", ok=False)
                    return
                except Exception as error:
                    log.exception("case %s: a problem, trying again", case.city_case_id)
                    await ctx.step("PROBLEM", f"Something failed and is tried again: {error}", ok=False)
                    if clock.minutes_left() <= 0:
                        await ctx.update(status="CLOSED", urgent=False, unsure=True)
                        return
                    await ctx.cancel_tasks()
                    await asyncio.sleep(RETRY_SECONDS)
                    # Everything that was done is in the database, so a new start continues the work.
                    fresh = await db(store.get_case, case.id)
                    replacement = CaseContext(fresh, ref, clock, self._city, self._llm, self._desk)
                    ctx = self._cases[case.id] = replacement
        finally:
            await ctx.cancel_tasks()
            self._cases.pop(case.id, None)
            self._runs[run.instance_id].discard(case.id)

    # ------------------------------------------------------------ helpers

    async def _insist(self, work, message: Message):
        """Repeats work on a message until it succeeds. A customer must not be lost to one bad minute."""
        while True:
            try:
                return await work()
            except Exception as error:
                log.warning("message %s: %s, trying again", message.message_id, error)
                clock = await db(store.load_clock, message.run_instance_id)
                if clock is not None and clock.minutes_left() <= 0:
                    raise
                await asyncio.sleep(RETRY_SECONDS)

    def _spawn(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("work on a message or case failed", exc_info=task.exception())
