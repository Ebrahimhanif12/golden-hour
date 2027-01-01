"""The first look at a message, and the question whether it belongs to a case that is already open."""
import json
from typing import Any

from app.agent import store
from app.agent.freezer import HOLDING
from app.agent.schemas import LINK_PROMPT, TRIAGE_PROMPT, LinkedCase, Triage
from app.agent.store import db
from app.city_client import CityClient, RunRef
from app.config import settings
from app.llm import Llm
from app.models import Case, Message


async def triage(message: Message, run: RunRef, city: CityClient, llm: Llm) -> Triage:
    accounts = [await city.get_account(run, a) for a in message.customer["accounts"]]
    frozen = [a["account_id"] for a in accounts if any(f["status"] in HOLDING for f in a.get("freezes", []))]
    facts = {
        "written_to_bank": message.bank_id,
        "writer": message.customer["name"],
        "writers_own_accounts": message.customer["accounts"],
        "writers_accounts_with_frozen_money": frozen,
        "transfer_attached_by_the_writer": message.transfer_ref,
        "<claims>": {"text": message.text, "files": message.file_text},
        "</claims>": "",
    }
    return await llm.structured(
        Triage, system=TRIAGE_PROMPT, user=json.dumps(facts, ensure_ascii=False, indent=1),
        model=settings.model_fast, purpose=f"triage:{message.message_id}", run_instance_id=message.run_instance_id,
    )  # fmt: skip


async def find_open_case(message: Message, read: Triage, llm: Llm) -> tuple[Case, str] | None:
    """An open theft case about the same loss, and why. Certain facts first, the LLM only for relatives."""
    cases = [
        c for c in await db(store.run_cases, message.run_instance_id, only_open=True) if c.kind == "THEFT_REPORT"
    ]
    refs = {message.transfer_ref, *read.transfer_ids} - {None}
    own = set(message.customer["accounts"])
    briefs: list[dict[str, Any]] = []
    for case in cases:
        messages = await db(store.case_messages, case.id)
        reported = {m.transfer_ref for m in messages} - {None}
        reported |= {edge["tx"] for edge in case.money_trail or [] if edge["first"]}
        if refs & reported:
            return case, "it names the same transfer"
        same_writer = any(m.customer["id"] == message.customer["id"] for m in messages)
        if same_writer and not refs:
            return case, "the same customer writes again and names no other transfer"
        payers = {edge["from_account"] for edge in case.money_trail or [] if edge["first"]}
        if own & payers and not refs:
            return case, "the money was taken from this customer's account"
        briefs.append({
            "case_number": case.id, "amount": case.amount_reported,
            "messages": [
                {"writer": m.customer["name"], "bank": m.bank_id, "at": m.city_at, "text": m.text,
                 "victim": (m.triage or {}).get("victim_name")}
                for m in messages
            ],
        })  # fmt: skip
    # A relative knows the victim but not the transfer, and the victim may write after the relative.
    speaks_for_other = not read.about_own_account or read.victim_name
    others_spoke = any(m["victim"] for brief in briefs for m in brief["messages"])
    if not briefs or not (speaks_for_other or others_spoke):
        return None
    answer = await llm.structured(
        LinkedCase, system=LINK_PROMPT, model=settings.model_fast, purpose=f"linking:{message.message_id}",
        run_instance_id=message.run_instance_id,
        user=json.dumps(
            {"open_cases": briefs, "<claims>": {
                "writer": message.customer["name"], "bank": message.bank_id, "at": message.city_at,
                "text": message.text, "victim": read.victim_name, "amount": read.claimed_amount,
            }, "</claims>": ""}, ensure_ascii=False, indent=1,
        ),
    )  # fmt: skip
    chosen = next((c for c in cases if c.id == answer.case_number), None)
    return (chosen, answer.reason) if chosen else None
