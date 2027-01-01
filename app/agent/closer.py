"""Closes a case: the outcome is decided by code, the two texts are written by the LLM from the facts."""
import asyncio
import json
from typing import Any, TypeVar

from app.agent import store
from app.agent.actions import stop_if_over
from app.agent.context import CaseContext
from app.agent.schemas import BANK_PROMPT, CALLER_PROMPT, BankText, CallerText
from app.agent.store import db
from app.city_client import CityError
from app.models import Message

T = TypeVar("T", CallerText, BankText)
SECONDS_TO_CLOSE = 4  # what the request itself may need

# Only for when the LLM is too slow: a case that isn't closed before the run ends counts as not handled.
PLAIN_MESSAGE = {
    "english": "We have finished checking your report. Please contact your bank to hear the result and the next steps.",
    "banglish": "Amra apnar report ta check kora shesh korechi. Result ar porer step jante doya kore apnar bank e jogajog korun.",
    "bangla": "আমরা আপনার অভিযোগ যাচাই করা শেষ করেছি। ফলাফল ও পরবর্তী করণীয় জানতে অনুগ্রহ করে আপনার ব্যাংকে যোগাযোগ করুন।",
}

async def close(
    ctx: CaseContext, outcome: str, caller: Message, facts: dict[str, Any], evidence: list[str], *,
    caller_owns_account: bool, uncertainty: str | None = None,
) -> None:  # fmt: skip
    facts = {k: v for k, v in facts.items() if v}
    inside = facts.get("for_the_bank_only", {})
    told = {k: v for k, v in facts.items() if k != "for_the_bank_only"}  # the writer of the caller's text never sees the rest
    language = (caller.triage or {}).get("language", "english")
    claims = {"<claims>": caller.text, "</claims>": ""}
    to_caller, to_bank = await asyncio.gather(
        _write(
            ctx, f"closing_caller:{outcome}", CallerText, CALLER_PROMPT,
            {"outcome": outcome, "language": language, "caller_name": caller.customer["name"],
             "caller_owns_account": caller_owns_account, "facts": told, **claims},
        ),
        _write(
            ctx, f"closing_bank:{outcome}", BankText, BANK_PROMPT,
            {"outcome": outcome, "caller_name": caller.customer["name"], "facts": {**told, **inside},
             "evidence": evidence, "uncertain": uncertainty, **claims},
        ),
    )  # fmt: skip
    texts = {
        "message_to_caller": to_caller.message_to_caller if to_caller else PLAIN_MESSAGE.get(language, PLAIN_MESSAGE["english"]),
        "report_to_bank": to_bank.report_to_bank if to_bank else _plain_report(outcome, {**told, **inside}, evidence, uncertainty),
    }
    body = {"outcome": outcome, **texts, "evidence": evidence}
    try:
        await ctx.city.close_case(ctx.run, ctx.city_case_id, body)
    except CityError as error:
        if error.code != "CASE_CLOSED":  # closed by the same request whose answer was lost
            stop_if_over(error)
            raise
    await db(store.mark_closed, ctx.case_id, outcome=outcome, evidence=evidence, **texts)
    await ctx.step(
        "CASE_CLOSED", f"Closed as {outcome}", result=texts, evidence=evidence, uncertainty=uncertainty,
        reason=_reason(facts),
    )  # fmt: skip


def _reason(facts: dict[str, Any]) -> str:
    reasons = (facts.get("for_the_bank_only") or {}).get("reasons") or facts["what_happened"]
    return " ".join(reasons) if isinstance(reasons, list) else reasons


async def _write(ctx: CaseContext, key: str, schema: type[T], prompt: str, facts: dict[str, Any]) -> T | None:
    """A text by the large model, because a frightened customer reads it. None if there is no time left for it."""
    seconds = ctx.clock.real_seconds(ctx.clock.minutes_left()) - SECONDS_TO_CLOSE
    try:
        return await asyncio.wait_for(ctx.decide(key, schema, prompt, facts, smart=True), max(0.5, seconds))
    except TimeoutError:
        return None


def _plain_report(outcome: str, facts: dict[str, Any], evidence: list[str], uncertainty: str | None) -> str:
    lines = [f"Outcome: {outcome}", *(f"{k}: {json.dumps(v, ensure_ascii=False, default=str)}" for k, v in facts.items())]
    return "\n".join([*lines, f"evidence: {', '.join(evidence)}", f"uncertain: {uncertainty or 'nothing noted'}"])
