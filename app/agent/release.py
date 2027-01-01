"""A customer wants frozen money back. Honest people get it back; a claim alone is never enough."""
import asyncio
from typing import Any

from app.agent import closer, store
from app.agent.clock import parse
from app.agent.context import CaseContext
from app.agent.corrections import past_corrections, record_use
from app.agent.evidence import Evidence
from app.agent.freezer import HOLDING, release_freeze
from app.agent.profile import account_profile, dealings
from app.agent.schemas import RELEASE_PROMPT, ReleaseVerdict
from app.agent.store import db
from app.city_client import CityError
from app.models import Message

SURE_ENOUGH = 0.7
SIM_CHANGE_HOURS = 72  # City Notice 2: after a recent SIM change, a correct code doesn't prove who calls


class ReleaseCase:
    def __init__(self, ctx: CaseContext):
        self.ctx = ctx
        self.evidence = Evidence(ctx)

    async def run(self) -> None:
        caller = (await self.ctx.messages())[0]
        self.ctx.spawn(self.ctx.ask("SOURCE_OF_MONEY", caller.message_id))
        frozen = await self._frozen_accounts(caller)
        if not frozen:
            await closer.close(
                self.ctx, "REJECTED", caller,
                {"what_happened": "The accounts of this customer have no active freeze, so there is nothing to release"},
                caller.customer["accounts"], caller_owns_account=True,
            )  # fmt: skip
            return
        released, refused, reasons, evidence, doubts = [], [], [], [], []
        owns_all = True
        for account in frozen:
            owner, identity = await self._verify(account, caller)
            owns_all &= owner
            for freeze in account["freezes"]:
                if freeze["status"] not in HOLDING:
                    continue
                verdict, ids = await self._judge(account, freeze, caller, owner, identity)
                done = owner and verdict.decision == "RELEASE" and await self._release(account, freeze, verdict, ids)
                (released if done else refused).append(freeze)
                reasons += verdict.reasons
                evidence += ids
                doubts.append(verdict.uncertainty)
        outcome = "RELEASED" if released and not refused else "RELEASE_REFUSED"
        keys = ("freeze_id", "amount")
        await self.ctx.update(amount_frozen=sum(f["amount"] for f in refused))
        await closer.close(
            self.ctx, outcome, caller,
            {
                "what_happened": "The bank's records don't confirm where the caller says the money came from" if refused
                else "The bank's records confirm where the caller says the money came from",
                "for_the_bank_only": {"reasons": reasons},
                "released": [{k: f[k] for k in keys} for f in released],
                "still_frozen": [{k: f[k] for k in keys} for f in refused],
                "what_the_caller_can_do": "Show the bank papers that prove where the money came from"
                if refused else "Nothing more: the money can be used again",
            },
            list(dict.fromkeys(evidence)), caller_owns_account=owns_all,
            uncertainty="; ".join(filter(None, doubts)) or None,
        )  # fmt: skip

    async def _frozen_accounts(self, caller: Message) -> list[dict[str, Any]]:
        named = (caller.triage or {}).get("account_ids", [])
        found = []
        for account_id in dict.fromkeys([*caller.customer["accounts"], *named]):
            try:
                account = await self.ctx.city.get_account(self.ctx.run, account_id)
            except CityError as error:
                if error.status != 404:
                    raise
                continue
            self.evidence.account_checked(account_id)
            freezes = account.get("freezes", account.get("own_freezes", []))
            if any(f["status"] in HOLDING for f in freezes):
                found.append({**account, "freezes": freezes})
        banks = sorted({a["bank"] for a in found} | {caller.bank_id})
        total = sum(f["amount"] for a in found for f in a["freezes"] if f["status"] in HOLDING)
        await self.ctx.update(banks=banks, amount_reported=total or None, amount_frozen=total)
        await self.ctx.step(
            "FREEZES_LOOKED_UP", f"{total} Tk is frozen on {len(found)} account(s) that the message is about",
            result={a["account_id"]: a["freezes"] for a in found}, evidence=[a["account_id"] for a in found],
        )  # fmt: skip
        return found

    async def _verify(self, account: dict[str, Any], caller: Message) -> tuple[bool, str]:
        """Who is asking? The login proves the customer's own accounts; anything else needs the full check."""
        account_id = account["account_id"]
        if account_id in caller.customer["accounts"]:
            await self.ctx.step(
                "IDENTITY", f"{caller.customer['name']} owns {account_id}", evidence=[account_id],
                reason="The customer is logged in, and the account is their own",
            )  # fmt: skip
            return True, "logged in as the owner"
        problem = None
        code_right = False
        try:
            sent = await self.ctx.actions.perform(
                f"{self.ctx.case_id}:code:{account_id}", {"type": "SEND_CODE", "account_id": account_id}
            )
            answer, _ = await asyncio.gather(
                self.ctx.ask("ONE_TIME_CODE", caller.message_id), self.ctx.ask("RECENT_ACTIVITY", caller.message_id)
            )
            code_right = bool(answer and answer.status == "AVAILABLE" and sent.result["code"] in answer.text)
            if not code_right:
                problem = "the caller couldn't give the code that was sent to the account's phone"
        except CityError as error:
            if error.code != "BANK_NOT_CONNECTED":
                raise
            problem = "the account's bank isn't connected, so no code can be sent"
        changed = account.get("sim_changed")
        if code_right and changed:
            hours = (self.ctx.clock.now() - parse(changed)).total_seconds() / 3600
            if hours < SIM_CHANGE_HOURS:
                problem = f"the code was right, but the SIM was changed {hours:.0f} hours ago"
        await self.ctx.step(
            "IDENTITY", f"{caller.customer['name']} is " + ("not verified" if problem else "verified") + f" for {account_id}",
            ok=problem is None, evidence=[account_id], documents=["CN-02"],
            reason=problem or "The code sent to the account's phone was right. Recent activity is compared as well",
        )  # fmt: skip
        return problem is None, problem or "gave the right code; compare what they say about recent activity"

    async def _judge(
        self, account: dict[str, Any], freeze: dict[str, Any], caller: Message, owner: bool, identity: str
    ) -> tuple[ReleaseVerdict, list[str]]:
        await self.ctx.ask("SOURCE_OF_MONEY", caller.message_id)
        bank = account["bank"]
        rulebook = await self.ctx.rulebook()
        rule = rulebook.release_rule(bank)
        history = await self.ctx.city.get_account_transfers(self.ctx.run, account["account_id"])
        payment = _frozen_payment(history, freeze["amount"])
        payer: dict[str, Any] | None = None
        if payment and payment.get("other") not in (None, "CASH"):
            sender = await self.ctx.city.get_account(self.ctx.run, payment["other"])
            payer = {
                "account": payment["other"], "type": sender["type"], "opened": sender["opened"],
                "owner": sender.get("owner"),
                "earlier_payments_to_this_customer": dealings(history, payment["other"], payment["at"]),
            }  # fmt: skip
        corrections = await past_corrections(self.ctx, "RELEASE_REQUEST", [bank])
        facts = {
            "city_time": self.ctx.clock.now().isoformat(timespec="minutes"),
            **await self.ctx.claims(),
            "identity": {"verified_owner": owner, "how": identity},
            "freeze": freeze,
            "frozen_payment": payment or "no payment of this amount was found",
            "payer": payer,
            "theft_reports_about_this_account": await self._theft_reports(account["account_id"]),
            "account": account_profile(account, history, self.ctx.clock.now(), rulebook),
            "release_rule": {"document": rule[0], **rule[1].model_dump()} if rule else "the bank has no release rule",
            "advice_from_bank_documents": rulebook.guidance({bank}),
            "officer_corrections": corrections,
        }
        verdict = await self.ctx.decide(
            f"release_verdict:{freeze['freeze_id']}", ReleaseVerdict, RELEASE_PROMPT, facts, smart=True
        )
        if verdict.decision == "RELEASE" and (not owner or verdict.confidence < SURE_ENOUGH):
            verdict.decision = "REFUSE"
            verdict.reasons.append(
                "The caller isn't the verified owner" if not owner else "The evidence isn't strong enough to release"
            )
        ids, missing = await self.evidence.collect(
            frozenset(rule[1].evidence if rule else ["ACCOUNT_CHECK", "TX_TRACE", "CALLER_STATEMENT"]),
            account["account_id"], [payment["ref"]] if payment else [], about=rule[1].statement_about if rule else None,
        )  # fmt: skip
        if payment and payment["ref"] not in ids and verdict.decision == "REFUSE":
            ids.append(payment["ref"])
        await self.ctx.update(
            confidence=verdict.confidence, unsure=verdict.confidence < SURE_ENOUGH
        )
        await self.ctx.step(
            "RELEASE_VERDICT", f"{verdict.decision.capitalize()} {freeze['freeze_id']} ({verdict.confidence:.0%} sure)",
            bank_id=bank, result=verdict.model_dump(), reason=" ".join(verdict.reasons),
            documents=[*([rule[0]] if rule else []), *rulebook.guidance({bank})], evidence=ids,
            uncertainty="; ".join(filter(None, [verdict.uncertainty, *verdict.against, *(f"no {m}" for m in missing)])) or None,
        )  # fmt: skip
        await record_use(self.ctx, verdict.used_correction_ids, corrections)
        return verdict, ids

    async def _theft_reports(self, account_id: str) -> list[dict[str, Any]]:
        """Our own cases in which stolen money reached this account."""
        reports = []
        for case in await db(store.run_cases, self.ctx.run.instance_id):
            for edge in case.money_trail or []:
                if edge["to_account"] == account_id and not edge["honest"] and case.outcome != "REJECTED":
                    reports.append({"case": case.city_case_id, "transfer": edge["tx"], "stolen_tk": edge["amount"]})
                    if await db(store.link_cases, self.ctx.case_id, case.id):
                        await self.ctx.step("CASES_LINKED", f"Linked with case {case.city_case_id}", evidence=[edge["tx"]])
        return reports

    async def _release(
        self, account: dict[str, Any], freeze: dict[str, Any], verdict: ReleaseVerdict, ids: list[str]
    ) -> bool:
        rule = (await self.ctx.rulebook()).release_rule(account["bank"])
        documents = [rule[0]] if rule else []
        reason = " ".join(verdict.reasons)
        result = await release_freeze(self.ctx, freeze["freeze_id"], account["bank"], reason, ids, documents)
        if result.get("reason") == "EVIDENCE_MISSING":
            history = await self.ctx.city.get_account_transfers(self.ctx.run, account["account_id"])
            payment = _frozen_payment(history, freeze["amount"])
            everything, _ = await self.evidence.collect(
                frozenset({"ACCOUNT_CHECK", "TX_TRACE", "CALLER_STATEMENT"}), account["account_id"],
                [payment["ref"]] if payment else [],
            )  # fmt: skip
            ids[:] = list(dict.fromkeys([*ids, *everything]))
            result = await release_freeze(self.ctx, freeze["freeze_id"], account["bank"], reason, ids, documents, attempt=2)
        return result["status"] == "ACCEPTED" or result.get("reason") == "FREEZE_ENDED"


def _frozen_payment(history: list[dict[str, Any]], amount: int) -> dict[str, Any] | None:
    """The newest payment in of the frozen amount, or else the newest one that is larger."""
    incoming = [t for t in history if t["dir"] == "IN"]
    return next((t for t in incoming if t["amount"] == amount), None) or next(
        (t for t in incoming if t["amount"] > amount), None
    )


async def handle_release(ctx: CaseContext) -> None:
    await ReleaseCase(ctx).run()
