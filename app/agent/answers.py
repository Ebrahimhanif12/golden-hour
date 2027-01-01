"""Messages that need no case: questions, thanks and spam."""
import json
from typing import Any

from sqlalchemy import select

from app.agent.clock import CityClock
from app.agent.rules import load_rulebook
from app.agent.schemas import ANSWER_PROMPT, Answer, DocumentChoice, Triage
from app.agent.store import db
from app.city_client import CityClient, RunRef
from app.config import BANKS, CITY_OFFICE, settings
from app.db import session_scope
from app.llm import Llm
from app.models import Message, Notice

MAX_DOCUMENTS = 5
RECENT_TRANSFERS = 10


async def write_answer(
    message: Message, read: Triage, run: RunRef, clock: CityClock, city: CityClient, llm: Llm
) -> Answer:
    """Writes the reply from the bank's documents and notices. It has no access to other people's accounts."""
    purpose = f"answer:{message.message_id}"
    now = clock.now()
    documents = {
        d.document_id: d
        for d in (await load_rulebook(run.instance_id, now)).documents
        if d.issuer in (message.bank_id, CITY_OFFICE) or (d.issuer in BANKS and BANKS[d.issuer].lower() in message.text.lower())
    }
    notices = await db(_notices, message.bank_id)
    chosen: list[str] = []
    if read.intent != "SPAM":
        choice = await llm.structured(
            DocumentChoice, system="Choose the bank documents that may hold the answer to a customer's message. None if "
            "no document can help.", model=settings.model_fast, purpose=purpose, run_instance_id=run.instance_id,
            user=json.dumps({
                "message": message.text,
                "documents": [
                    {"id": d.document_id, "title": d.title, "from": d.effective,
                     "about": d.policy.summary if d.policy else "", "topics": d.policy.topics if d.policy else []}
                    for d in documents.values()
                ],
            }, ensure_ascii=False),
        )  # fmt: skip
        chosen = [i for i in choice.document_ids if i in documents][:MAX_DOCUMENTS]
    facts: dict[str, Any] = {
        "bank": BANKS[message.bank_id],
        "city_time": now.isoformat(timespec="minutes"),
        "weekday": now.strftime("%A"),
        "customer": message.customer["name"],
        "language": read.language,
        "kind_of_message": read.intent,
        "asks_about_an_account_of_someone_else": read.asks_for_account_details and not read.about_own_account,
        "bank_notices": notices,
        "documents": [{"id": i, "title": documents[i].title, "text": documents[i].text} for i in chosen],
        "<claims>": {"text": message.text, "files": message.file_text},
        "</claims>": "",
    }
    if read.asks_for_account_details and read.about_own_account:
        facts["own_accounts"] = [await _own_account(a, run, city) for a in message.customer["accounts"]]
    return await llm.structured(
        Answer, system=ANSWER_PROMPT, user=json.dumps(facts, ensure_ascii=False, indent=1),
        model=settings.model_fast, purpose=purpose, run_instance_id=run.instance_id,
    )  # fmt: skip


async def _own_account(account_id: str, run: RunRef, city: CityClient) -> dict[str, Any]:
    account = await city.get_account(run, account_id)
    history = await city.get_account_transfers(run, account_id)
    return {
        "account_id": account_id, "balance": account.get("balance"),
        "frozen": sum(f["amount"] for f in account.get("freezes", []) if f["status"] in ("ACTIVE", "UNDER_REVIEW")),
        "latest_transfers": [{k: t.get(k) for k in ("at", "dir", "amount", "memo")} for t in history[:RECENT_TRANSFERS]],
    }  # fmt: skip


def _notices(bank_id: str) -> list[dict[str, Any]]:
    """Read fresh each time: a changed or removed notice counts from the next answer on."""
    with session_scope() as session:
        notices = session.scalars(select(Notice).where(Notice.bank_id == bank_id).order_by(Notice.id)).all()
        return [{"id": n.id, "title": n.title, "text": n.body} for n in notices]
