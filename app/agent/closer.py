"""Closes a case: the outcome is decided by code, the two texts are written by the LLM from the facts."""
from typing import Any

from app.agent import store
from app.agent.actions import stop_if_over
from app.agent.context import CaseContext
from app.agent.schemas import CLOSING_PROMPT, Closing
from app.agent.store import db
from app.city_client import CityError
from app.models import Message


async def close(
    ctx: CaseContext, outcome: str, caller: Message, facts: dict[str, Any], evidence: list[str], *,
    caller_owns_account: bool, uncertainty: str | None = None,
) -> None:  # fmt: skip
    texts = await ctx.decide(
        f"closing:{outcome}", Closing, CLOSING_PROMPT,
        {
            "outcome": outcome, "language": (caller.triage or {}).get("language", "english"),
            "caller_name": caller.customer["name"], "caller_owns_account": caller_owns_account,
            "facts": {k: v for k, v in facts.items() if v}, "evidence": evidence, "uncertain": uncertainty, "<claims>": caller.text, "</claims>": "",
        },
        smart=True,  # a frightened customer reads this, and the small model writes poor Bangla
    )  # fmt: skip
    body = {"outcome": outcome, **texts.model_dump(), "evidence": evidence}
    try:
        await ctx.city.close_case(ctx.run, ctx.city_case_id, body)
    except CityError as error:
        if error.code != "CASE_CLOSED":  # closed by the same request whose answer was lost
            stop_if_over(error)
            raise
    await db(store.mark_closed, ctx.case_id, outcome=outcome, evidence=evidence, **texts.model_dump())
    await ctx.step(
        "CASE_CLOSED", f"Closed as {outcome}", result=texts.model_dump(), evidence=evidence, uncertainty=uncertainty,
        reason=_reason(facts),
    )  # fmt: skip


def _reason(facts: dict[str, Any]) -> str:
    reasons = (facts.get("for_the_bank_only") or {}).get("reasons") or facts["what_happened"]
    return " ".join(reasons) if isinstance(reasons, list) else reasons
