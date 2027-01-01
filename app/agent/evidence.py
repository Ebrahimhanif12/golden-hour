"""Gathers the evidence that a bank's rule asks for. Each kind is found, or it is known to be missing."""
from typing import Any

from app.agent.context import CaseContext
from app.agent.schemas import REPORT_PROMPT, PoliceReport
from app.models import Message, Statement

# Any answer of the caller counts as a statement. The story comes first, because it also helps to judge.
STATEMENT_ORDER = ["HOW_IT_HAPPENED", "AMOUNT_AND_TIME", "RECENT_ACTIVITY", "RECIPIENT"]


class Evidence:
    def __init__(self, ctx: CaseContext):
        self._ctx = ctx
        self._checked_accounts: set[str] = set()
        self.reported_amounts: set[int] = set()  # what a police report may name
        self.reported_transfers: set[str] = set()

    def account_checked(self, account_id: str) -> None:
        self._checked_accounts.add(account_id)

    async def statement(self, about: list[str] | None = None) -> str | None:
        """The id of a caller's statement we already have."""
        have = {s.info: s.evidence_id for s in await self._ctx.statements() if s.status == "AVAILABLE" and s.evidence_id}
        for info in about or STATEMENT_ORDER:
            if info in have:
                return have[info]
        return None if about else next((i for k, i in have.items() if k != "ONE_TIME_CODE"), None)

    async def ask_for_statement(self, message: Message, about: list[str] | None = None) -> str | None:
        """Asks until the caller says something usable."""
        for info in about or STATEMENT_ORDER:
            await self._ctx.ask(info, message.message_id)
            if found := await self.statement(about):
                return found
        return None

    async def police_report(self) -> str | None:
        """The file id of a police report that matches the records."""
        for file_id, text in await self._files():
            report = await self._ctx.decide(
                f"police_report:{file_id}", PoliceReport, REPORT_PROMPT, {"<claims>": text, "</claims>": ""}, smart=False
            )
            if not report.is_police_report:
                continue
            problems = []
            if report.amount is not None and report.amount not in self.reported_amounts:
                problems.append(f"it names {report.amount} Tk, but the records show {sorted(self.reported_amounts)}")
            strangers = set(report.transfer_ids) - self.reported_transfers
            if strangers and not set(report.transfer_ids) & self.reported_transfers:
                problems.append(f"it names {sorted(strangers)}, which is not the reported transfer")
            if report.amount is None and not report.transfer_ids:
                problems.append("it names neither an amount nor a transfer")
            if not self._ctx.recall(f"report_checked:{file_id}"):
                await self._ctx.remember(f"report_checked:{file_id}", True)
                await self._ctx.step(
                    "POLICE_REPORT_CHECKED",
                    f"The police report {file_id} " + ("doesn't match our records" if problems else "matches our records"),
                    ok=not problems, result=report.model_dump(), evidence=[file_id],
                    reason="The amount and the transfer on a report must match the bank's records",
                    uncertainty="; ".join(problems + report.problems) or None,
                )  # fmt: skip
            if not problems:
                return file_id
        return None

    async def ask_for_police_report(self, messages: list[Message]) -> Statement | None:
        for message in messages:
            answer = await self._ctx.ask("POLICE_REPORT", message.message_id)
            if answer and answer.status != "NONE":
                return answer
        return None

    async def police_report_impossible(self, messages: list[Message]) -> bool:
        """Every caller said that there is none."""
        said_no = {s.message_id for s in await self._ctx.statements() if s.info == "POLICE_REPORT" and s.status == "NONE"}
        return all(m.message_id in said_no for m in messages)

    async def _files(self) -> list[tuple[str, str]]:
        """Every file of the case with its text."""
        files: list[tuple[str, str]] = []
        sources: list[tuple[list[dict[str, Any]], str | None]] = [
            *((s.attachments, s.file_text) for s in await self._ctx.statements()),
            *((m.attachments, m.file_text) for m in await self._ctx.messages()),
        ]
        for attachments, text in sources:
            sections = (text or "").split("\n\n[F-")
            for index, file in enumerate(attachments or []):
                files.append((file["id"], sections[index] if index < len(sections) else text or ""))
        return files

    async def collect(
        self, needs: frozenset[str], account_id: str, traces: list[str], *, approval: str | None = None,
        about: list[str] | None = None,
    ) -> tuple[list[str], set[str]]:  # fmt: skip
        """The evidence ids for these needs, and the kinds that are still missing."""
        ids: list[str] = []
        missing: set[str] = set()
        found: dict[str, list[str]] = {
            "TX_TRACE": traces,
            "ACCOUNT_CHECK": [account_id] if account_id in self._checked_accounts else [],
            "CALLER_STATEMENT": [],
            "POLICE_REPORT": [],
            "APPROVAL": [approval] if approval else [],
        }
        if "CALLER_STATEMENT" in needs and (statement := await self.statement(about)):
            found["CALLER_STATEMENT"] = [statement]
        if "POLICE_REPORT" in needs and (report := await self.police_report()):
            found["POLICE_REPORT"] = [report]
        for kind in ("TX_TRACE", "ACCOUNT_CHECK", "CALLER_STATEMENT", "POLICE_REPORT", "APPROVAL"):
            if kind in needs:
                ids += found[kind]
                if not found[kind]:
                    missing.add(kind)
        return list(dict.fromkeys(ids)), missing
