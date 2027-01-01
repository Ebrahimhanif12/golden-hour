"""Turns raw bank records into the few facts that a judgement needs. Plain arithmetic, no LLM."""
from collections import Counter
from datetime import datetime, timedelta
from statistics import mean
from typing import Any

from app.agent.clock import parse
from app.agent.rules import Rulebook

TONIGHT = timedelta(hours=8)
EVERYDAY_AMOUNT = 1000  # first payments below this are everyday noise, not a pattern
MAX_LISTED = 15


def account_profile(
    account: dict[str, Any], history: list[dict[str, Any]], now: datetime, rulebook: Rulebook
) -> dict[str, Any]:
    """`history` is newest first, as the city sends it."""
    tonight = [t for t in history if parse(t["at"]) >= now - TONIGHT]
    earlier = [t for t in history if parse(t["at"]) < now - TONIGHT]
    this_month = now.strftime("%Y-%m")
    past_months = [m for m in account["monthly"] if m["month"] != this_month]
    earlier_payers = Counter(t.get("other") for t in earlier if t["dir"] == "IN")
    new_payers = {
        t.get("other") or t["ref"]
        for t in tonight
        if t["dir"] == "IN" and t["amount"] >= EVERYDAY_AMOUNT and t["other_bank"] != "CASH"
        and not (t["dealt_before"] if "dealt_before" in t else t.get("other") in earlier_payers)
    }  # fmt: skip
    came_in = sum(t["amount"] for t in tonight if t["dir"] == "IN")
    facts = {
        "account_id": account["account_id"],
        "bank": account["bank"],
        "bank_is_connected": account["view"] == "FULL",
        "type": account["type"],
        "age_in_days": (now.date() - datetime.fromisoformat(account["opened"]).date()).days,
        "past_months_average_in": round(mean(m["in"] for m in past_months)) if past_months else None,
        "past_months_average_out": round(mean(m["out"] for m in past_months)) if past_months else None,
        "months_with_totals": [f"{m['month']}: in {m['in']}, out {m['out']}, {m['count']} transfers" for m in past_months],
        "ordinary_activity_guide": rulebook.ordinary_activity(account["bank"], account["type"]),
        "tonight": [_brief(t) for t in tonight[:MAX_LISTED]],
        "tonight_in": came_in,
        "tonight_out": sum(t["amount"] for t in tonight if t["dir"] == "OUT"),
        "tonight_first_time_payers": len(new_payers),
    }
    if account["view"] == "FULL":
        changed = account["sim_changed"]
        facts |= {
            "owner": account["owner"],
            "balance": account["balance"],
            "hours_since_sim_change": round((now - parse(changed)).total_seconds() / 3600, 1) if changed else None,
            "active_freezes": [f for f in account["freezes"] if f["status"] in ("ACTIVE", "UNDER_REVIEW", "STARTING")],
            "largest_earlier_payments_in": [
                _brief(t) for t in sorted((t for t in earlier if t["dir"] == "IN"), key=lambda t: -t["amount"])[:8]
            ],
            "regular_payers": [
                {"account": payer, "payments": count} for payer, count in earlier_payers.most_common(5) if count > 1
            ],
        }
    return facts


def dealings(history: list[dict[str, Any]], other: str, before: str, limit: int = 10) -> list[dict[str, Any]]:
    """Earlier transfers between an account and one other account."""
    return [_brief(t) for t in history if t.get("other") == other and parse(t["at"]) < parse(before)][:limit]


def _brief(t: dict[str, Any]) -> dict[str, Any]:
    brief = {k: t[k] for k in ("ref", "at", "dir", "amount", "other_bank", "other", "dealt_before") if k in t}
    if t.get("memo"):
        brief["memo (a claim)"] = t["memo"]
    return brief
