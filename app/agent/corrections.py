"""Officer corrections: what officers said about earlier decisions, shown to the LLM in similar cases."""
from typing import Any

from app.agent import store
from app.agent.context import CaseContext
from app.agent.store import db


async def past_corrections(ctx: CaseContext, case_kind: str, banks: list[str]) -> list[dict[str, Any]]:
    found = await db(store.corrections_for, case_kind, banks)
    return [
        {"id": c.id, "bank": c.bank_id, "situation": c.situation, "decision": c.decision, "officer_says": c.correction}
        for c in found
    ]


async def record_use(ctx: CaseContext, used: list[int], offered: list[dict[str, Any]]) -> None:
    """Shows in the case which corrections influenced it."""
    for correction in offered:
        if correction["id"] in used:
            await ctx.step(
                "CORRECTION_USED", f"Officer correction {correction['id']} was applied",
                reason=correction["officer_says"], result=correction,
            )  # fmt: skip
