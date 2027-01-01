"""A theft report from start to end: find the payment, judge it, follow the money, freeze it, watch it, close."""
import asyncio
import re
from dataclasses import asdict
from datetime import timedelta
from typing import Any

from app.agent import closer, store
from app.agent.clock import parse
from app.agent.context import CaseContext
from app.agent.corrections import past_corrections, record_use
from app.agent.evidence import Evidence
from app.agent.freezer import HOLDING, Freezer
from app.agent.profile import account_profile, dealings
from app.agent.schemas import (
    ACCOUNT_PROMPT, DETAILS_PROMPT, THEFT_PROMPT, AccountVerdict, ClaimDetails, TheftVerdict,
)  # fmt: skip
from app.agent.store import db
from app.agent.tracer import CASH, Tracer, Trail
from app.city_client import CityError
from app.models import Message

TRANSFER_ID = re.compile(r"\bTX-\d+\b")
THEFT_WINDOW = timedelta(minutes=90)  # thefts that belong together happen close together
SEARCH_BACK = timedelta(hours=48)  # how far back an unnamed payment is looked for
SIDE_PAYMENT_SHARE = 0.10  # smaller payments of the same hour are everyday noise
AMOUNT_TOLERANCE = 0.05
SURE_ENOUGH = 0.7
LOOK_AGAIN_MINUTES = 2
FULL_LOOK_MINUTES = 10  # the same when all the money is frozen for good and the city reports nothing new
WATCH_MINUTES = 30
STORY = "HOW_IT_HAPPENED"


class TheftCase:
    def __init__(self, ctx: CaseContext):
        self.ctx = ctx
        self.tracer = Tracer(ctx.city, ctx.run)
        self.evidence = Evidence(ctx)
        self.trail = Trail()
        self.callers: list[Message] = []
        self.victims: set[str] = set()  # accounts the money was taken from
        self._judged_honest: set[str] = set()
        self.verdict: TheftVerdict | None = None
        self.freezer = Freezer(ctx, self.evidence, lambda: self.trail, lambda: self.callers)
        self._watched: dict[str, asyncio.Task] = {}
        self._last_trail: list[dict[str, Any]] = ctx.recall("trail") or []

    @property
    def honest(self) -> set[str]:
        """Receivers that were simply paid. Their money is never frozen."""
        return self._judged_honest | set(self.verdict.honest_recipients if self.verdict else [])

    async def run(self) -> None:
        self.callers = await self.ctx.messages()
        # Every rule that needs the caller's word accepts this answer, and it takes 5 minutes: ask at once.
        self.ctx.spawn(self.ctx.ask(STORY, self.callers[0].message_id))
        reported = await self._find_reported_payment()
        if not reported:
            await self._close_without_payment()
            return
        if await self._already_covered(reported):
            return
        stolen = await self._judge(reported)
        if stolen:
            await self._protect(reported)
        await self._finish()

    # ------------------------------------------------------------ 1. which payment?

    async def _find_reported_payment(self) -> list[dict[str, Any]]:
        """Looks in the messages first, then in the bank records, and asks the caller only if it has to."""
        asked = False
        while True:
            self.callers = await self.ctx.messages()
            if found := await self._payments_named_or_matching():
                self._order_callers(found)
                return found
            if asked:
                return []
            asked = True
            caller = self.callers[0].message_id
            await self.ctx.step(
                "PAYMENT_UNKNOWN", "The report doesn't show which payment it is about, so the caller is asked",
                uncertainty="Nothing can be traced before the payment is known",
            )  # fmt: skip
            questions = [
                self.ctx.spawn(self.ctx.ask(info, caller)) for info in ("TRANSACTION_ID", "AMOUNT_AND_TIME", "PAYMENT_PROOF")
            ]
            while not all(q.done() for q in questions):
                await self.ctx.wait_for_change(1)
                self.callers = await self.ctx.messages()  # the victim may write meanwhile
                if found := await self._payments_named_or_matching():
                    self._order_callers(found)
                    return found
            await asyncio.gather(*questions)

    async def _payments_named_or_matching(self) -> list[dict[str, Any]]:
        texts = [(m.text, m.file_text) for m in self.callers]
        texts += [(s.text, s.file_text) for s in await self.ctx.statements()]
        named = [m.transfer_ref for m in self.callers if m.transfer_ref]
        named += [ref for pair in texts for text in pair if text for ref in TRANSFER_ID.findall(text)]
        found = []
        for ref in dict.fromkeys(named):
            transfer = await self.tracer.transfer(ref)
            key = f"payment:{ref}"
            if not self.ctx.recall(key):
                await self.ctx.remember(key, True)
                await self.ctx.step(
                    "PAYMENT_LOOKED_UP",
                    f"{ref}: {transfer['amount']} Tk from {transfer['from_account']} to {transfer['to_account']}"
                    if transfer else f"{ref} doesn't exist",
                    result=transfer, evidence=[ref] if transfer else [], ok=transfer is not None,
                )  # fmt: skip
            if transfer and transfer["from_account"] != CASH:
                found.append(transfer)
        return found or await self._match_by_amount(texts)

    async def _match_by_amount(self, texts: list[tuple[str, str | None]]) -> list[dict[str, Any]]:
        """Without an id: the callers' own payments that fit the claimed amount."""
        accounts = [a for m in self.callers for a in m.customer["accounts"]]
        for message in self.callers:
            accounts += (message.triage or {}).get("account_ids", [])
        accounts = list(dict.fromkeys(accounts))
        if not accounts:
            return []
        details = await self.ctx.decide(
            f"details:{len(texts)}", ClaimDetails, DETAILS_PROMPT,
            {"<claims>": [t for pair in texts for t in pair if t], "</claims>": ""}, smart=False,
        )  # fmt: skip
        since = self.ctx.clock.now() - SEARCH_BACK
        for amount in details.amounts:
            matches = []
            for account_id in accounts:
                try:
                    history = await self.ctx.city.get_account_transfers(self.ctx.run, account_id)
                except CityError as error:
                    if error.status != 404:
                        raise
                    continue
                matches += [
                    t["ref"] for t in history
                    if t["dir"] == "OUT" and parse(t["at"]) >= since and abs(t["amount"] - amount) <= AMOUNT_TOLERANCE * amount
                ]  # fmt: skip
            if matches:
                transfer = await self.tracer.transfer(matches[0])  # the newest one
                await self.ctx.step(
                    "PAYMENT_MATCHED",
                    f"{matches[0]} fits the claimed {amount} Tk: {transfer['from_account']} to {transfer['to_account']}",
                    result=transfer, evidence=[matches[0]],
                    reason="The caller named no transfer, so their own payments were searched for the amount",
                    uncertainty=f"{len(matches)} payments fit; the newest was taken" if len(matches) > 1 else None,
                )  # fmt: skip
                return [transfer]
        return []

    def _order_callers(self, reported: list[dict[str, Any]]) -> None:
        """The victim comes first: their word counts more than a relative's."""
        payers = {t["from_account"] for t in reported}
        self.victims |= payers
        self.callers.sort(key=lambda m: not payers & set(m.customer["accounts"]))

    def _caller_is_victim(self) -> bool:
        return any(self.victims & set(m.customer["accounts"]) for m in self.callers)

    async def _close_without_payment(self) -> None:
        await self.ctx.update(unsure=True)
        await closer.close(
            self.ctx, "REJECTED", self.callers[0],
            {"what_happened": "No payment in the bank records fits the report, also after asking the caller",
             "what_the_caller_can_do": "Send the transfer id, or the exact amount and time, in a new message"},
            [], caller_owns_account=True, uncertainty="There may have been a theft that the caller couldn't describe",
        )  # fmt: skip

    async def _already_covered(self, reported: list[dict[str, Any]]) -> bool:
        refs = {t["ref"] for t in reported}
        for other in await db(store.run_cases, self.ctx.run.instance_id):
            trail_refs = {e["tx"] for e in other.money_trail or [] if e["first"]}
            if other.id < self.ctx.case_id and refs <= trail_refs:
                await db(store.link_cases, self.ctx.case_id, other.id)
                await closer.close(
                    self.ctx, "DUPLICATE", self.callers[0],
                    {"what_happened": f"Case {other.city_case_id} already covers this payment"}, sorted(refs),
                    caller_owns_account=self._caller_is_victim(),
                )  # fmt: skip
                return True
        return False

    # ------------------------------------------------------------ 2. was it theft?

    async def _judge(self, reported: list[dict[str, Any]]) -> bool:
        """Judges at once. If the records aren't clear, it waits for the caller's story and judges again."""
        verdict = await self._ask_for_verdict(reported)
        if verdict.verdict == "THEFT" and verdict.confidence >= SURE_ENOUGH:
            return True
        await self.ctx.step(
            "WAITING_FOR_STORY", "Nothing is frozen before the caller has told what happened",
            reason="A wrong freeze harms an innocent person, and the records alone aren't clear enough",
            uncertainty=verdict.uncertainty or None,
        )  # fmt: skip
        await self.ctx.ask(STORY, self.callers[0].message_id)
        verdict = await self._ask_for_verdict(reported)
        return verdict.verdict == "THEFT"

    async def _ask_for_verdict(self, reported: list[dict[str, Any]]) -> TheftVerdict:
        """One verdict for each state of knowledge: new words or new payments lead to a new one."""
        payments = []
        banks: set[str] = set()
        for account_id in sorted(self.victims):
            history = await self.ctx.city.get_account_transfers(self.ctx.run, account_id)
            payments += await self._payments_around(account_id, history, reported)
        said = [s.info for s in await self.ctx.statements() if s.status == "AVAILABLE"]
        key = f"theft_verdict:{len(self.callers)}:{len(said)}:{','.join(sorted(t['ref'] for t, _ in payments))}"
        if self.ctx.recall(key):
            self.verdict = TheftVerdict.model_validate(self.ctx.recall(key))
            return self.verdict

        now = self.ctx.clock.now()
        rulebook = await self.ctx.rulebook()
        candidates: list[dict[str, Any]] = []
        receivers: dict[str, dict[str, Any]] = {}
        for transfer, earlier in payments:
            banks |= {transfer["from_bank"], transfer["to_bank"]} - {CASH}
            candidates.append({
                **{k: transfer[k] for k in ("ref", "at", "amount", "from_account", "to_account", "to_bank")},
                "memo (a claim)": transfer["memo"],
                "named_by_the_caller": any(transfer["ref"] == r["ref"] for r in reported),
                "earlier_dealings_between_the_two": earlier,
                "minutes_before_the_first_report":
                    round((parse(self.callers[0].city_at) - parse(transfer["at"])).total_seconds() / 60),
            })  # fmt: skip
            receiver = transfer["to_account"]
            if receiver != CASH and receiver not in receivers:
                receivers[receiver] = await self._profile(receiver, rulebook)
        corrections = await past_corrections(self.ctx, "THEFT_REPORT", sorted(banks))
        facts = {
            "city_time": now.isoformat(timespec="minutes"),
            **await self.ctx.claims(),
            "writers": [
                {"message": m.message_id, "owns_the_paying_account": bool(self.victims & set(m.customer["accounts"])),
                 "red_flags": (m.triage or {}).get("red_flags", [])}
                for m in self.callers
            ],
            "outgoing_transfers_of_that_time": candidates,
            "paying_accounts": [await self._profile(a, rulebook) for a in sorted(self.victims)],
            "receiving_accounts": list(receivers.values()),
            "phones_shared_between_these_accounts": await self._shared_phones([*self.victims, *receivers]),
            "advice_from_bank_documents": rulebook.guidance(banks),
            "officer_corrections": corrections,
        }  # fmt: skip
        verdict = await self.ctx.decide(key, TheftVerdict, THEFT_PROMPT, facts, smart=True)
        known = {c["ref"] for c in candidates}
        verdict.stolen_transfer_ids = [ref for ref in verdict.stolen_transfer_ids if ref in known]
        if verdict.verdict == "THEFT" and not verdict.stolen_transfer_ids:
            verdict.stolen_transfer_ids = [t["ref"] for t in reported if t["ref"] in known]
        await self.ctx.remember(key, verdict.model_dump())  # as corrected here
        self.verdict = verdict
        await self.ctx.update(
            confidence=verdict.confidence,
            unsure=verdict.verdict == "UNCLEAR" or verdict.confidence < SURE_ENOUGH,
            amount_reported=sum(c["amount"] for c in candidates if c["ref"] in verdict.stolen_transfer_ids) or None,
            banks=sorted(banks),
        )  # fmt: skip
        await self.ctx.step(
            "VERDICT", f"{verdict.verdict.replace('_', ' ').capitalize()} ({verdict.confidence:.0%} sure)",
            result=verdict.model_dump(), reason=" ".join(verdict.reasons),
            evidence=[*known, *receivers], documents=list(rulebook.guidance(banks)),
            uncertainty="; ".join(filter(None, [verdict.uncertainty, *verdict.against])) or None,
        )  # fmt: skip
        await record_use(self.ctx, verdict.used_correction_ids, corrections)
        return verdict

    async def _payments_around(
        self, account_id: str, history: list[dict[str, Any]], reported: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """The reported payments of an account, and other large ones from the same time."""
        ours = [t for t in reported if t["from_account"] == account_id]
        if not ours:
            return []
        start = min(parse(t["at"]) for t in ours) - THEFT_WINDOW
        smallest = SIDE_PAYMENT_SHARE * max(t["amount"] for t in ours)
        refs = {t["ref"] for t in ours}
        refs |= {t["ref"] for t in history if t["dir"] == "OUT" and parse(t["at"]) >= start and t["amount"] >= smallest}
        found = []
        for ref in sorted(refs):
            transfer = await self.tracer.transfer(ref)
            if transfer:
                found.append((transfer, dealings(history, transfer["to_account"], transfer["at"])))
        return sorted(found, key=lambda pair: pair[0]["at"])

    async def _profile(self, account_id: str, rulebook: Any) -> dict[str, Any]:
        account = await self.ctx.city.get_account(self.ctx.run, account_id)
        self.evidence.account_checked(account_id)
        history = await self.ctx.city.get_account_transfers(self.ctx.run, account_id)
        return account_profile(account, history, self.ctx.clock.now(), rulebook)

    async def _shared_phones(self, account_ids: list[str]) -> list[list[str]]:
        by_phone: dict[str, set[str]] = {}
        for account_id in account_ids:
            account = await self.ctx.city.get_account(self.ctx.run, account_id)
            if account.get("phone"):
                by_phone.setdefault(account["phone"], set()).add(account_id)
        return [sorted(accounts) for accounts in by_phone.values() if len(accounts) > 1]

    # ------------------------------------------------------------ 3. follow and freeze

    async def _protect(self, reported: list[dict[str, Any]]) -> None:
        """Runs until nothing can change any more: trace, judge new accounts, freeze, watch, and again."""
        while True:
            await self._trace()
            await self._judge_new_receivers()
            await self._link_other_cases()
            await self.freezer.work()
            uncovered = await self.freezer.uncovered()
            freezes = [f for f in await self.freezer.freezes() if f.status in HOLDING]
            unfinished = bool(uncovered) or self.freezer.busy()
            loose = any(f.kind == "TEMPORARY" or f.status == "UNDER_REVIEW" for f in freezes)
            await self.ctx.update(
                urgent=unfinished or loose, amount_frozen=sum(f.amount for f in freezes), money_trail=await self._money_map()
            )
            if self.ctx.clock.closing_time():
                if not self.freezer.may_still_confirm(loose):
                    return
                await self.ctx.wait_for_change(0.5)
                continue
            if not unfinished and not freezes:
                return  # nothing is left that could be saved
            for account_id in uncovered:
                self._watch(account_id)
            looked_at = self.ctx.clock.now()
            while True:
                news = await self.ctx.wait_for_change(LOOK_AGAIN_MINUTES)
                before = self.verdict
                self.callers = await self.ctx.messages()
                self._order_callers(reported)
                verdict = await self._ask_for_verdict(reported)  # also sees new payments from the victim
                rested = self.ctx.clock.minutes_until(looked_at) > -FULL_LOOK_MINUTES and not self.ctx.clock.closing_time()
                if news or verdict != before or not rested or not await self.freezer.settled():
                    break
            if verdict.verdict == "NOT_THEFT" and verdict is not before:
                await self.freezer.release_all("New information shows that this was not a theft: " + " ".join(verdict.reasons))
                return

    async def _trace(self) -> None:
        stolen = [await self.tracer.transfer(ref) for ref in self.verdict.stolen_transfer_ids]
        frozen = await self.freezer.frozen()
        self.trail = await self.tracer.trace([t for t in stolen if t], self.victims, self.honest, frozen)
        self.evidence.reported_transfers = {t["ref"] for t in stolen}
        amounts = [t["amount"] for t in stolen]
        self.evidence.reported_amounts = {*amounts, sum(amounts)}
        edges = [asdict(edge) for edge in self.trail.edges]
        if edges != self._last_trail:
            new = [e for e in edges if e not in self._last_trail]
            self._last_trail = edges
            await self.ctx.remember("trail", edges)
            holdings = {a: amount for a, amount in self.trail.holdings.items() if amount}
            await self.ctx.update(banks=sorted(set(self.trail.banks.values()) - {CASH}))
            await self.ctx.step(
                "MONEY_TRACED",
                "; ".join(f"{e['amount']} Tk {e['from_account']} → {e['to_account']} at {e['at'][11:16]}" for e in new),
                result={"still_on_accounts": holdings, "taken_as_cash": self.trail.cashed, "trail": edges},
                evidence=[e["tx"] for e in new],
                reason="Each larger sum is followed through the accounts it reached after the theft",
            )  # fmt: skip

    async def _judge_new_receivers(self) -> None:
        """An honest shop or agent further down the trail must not be frozen."""
        first = {t["to_account"] for ref in self.verdict.stolen_transfer_ids if (t := await self.tracer.transfer(ref))}
        new = [
            a for a in self.trail.receivers()
            if a not in first | self.victims | self.honest and not self.ctx.recall(f"account_seen:{a}")
        ]  # fmt: skip
        verdicts = await asyncio.gather(*(self._judge_receiver(a) for a in new))
        for account_id in self.trail.receivers():
            known = self.ctx.recall(f"account_verdict:{account_id}")
            if known and known["role"] == "HONEST_RECEIVER":
                self._judged_honest.add(account_id)
        if any(v.role == "HONEST_RECEIVER" for v in verdicts):
            await self._trace()

    async def _judge_receiver(self, account_id: str) -> AccountVerdict:
        rulebook = await self.ctx.rulebook()
        profile = await self._profile(account_id, rulebook)
        facts = {
            "city_time": self.ctx.clock.now().isoformat(timespec="minutes"),
            "trail_of_the_stolen_money": [asdict(e) for e in self.trail.edges],
            "account_to_judge": profile,
            "phones_shared_between_these_accounts": await self._shared_phones([*self.victims, *self.trail.receivers()]),
            "advice_from_bank_documents": rulebook.guidance({profile["bank"]}),
        }
        verdict = await self.ctx.decide(f"account_verdict:{account_id}", AccountVerdict, ACCOUNT_PROMPT, facts, smart=True)
        await self.ctx.remember(f"account_seen:{account_id}", True)
        if verdict.role == "UNCLEAR":
            await self.ctx.update(unsure=True)
        await self.ctx.step(
            "ACCOUNT_JUDGED", f"{account_id}: {verdict.role.replace('_', ' ').lower()} ({verdict.confidence:.0%} sure)",
            bank_id=profile["bank"], result=verdict.model_dump(), reason=" ".join(verdict.reasons),
            evidence=[account_id, *self.trail.arrivals(account_id)], documents=list(rulebook.guidance({profile["bank"]})),
            uncertainty="; ".join(filter(None, [verdict.uncertainty, *verdict.against])) or None,
        )  # fmt: skip
        return verdict

    async def _link_other_cases(self) -> None:
        """Connects victims whose money went to the same account."""
        ours = set(self.trail.receivers()) - self.honest - self.victims
        for other in await db(store.run_cases, self.ctx.run.instance_id):
            theirs = {e["to_account"] for e in other.money_trail or [] if e["to_account"] != CASH and not e["honest"]}
            shared = ours & theirs
            if other.id != self.ctx.case_id and shared and await db(store.link_cases, self.ctx.case_id, other.id):
                await self.ctx.step(
                    "CASES_LINKED", f"Linked with case {other.city_case_id}", evidence=sorted(shared),
                    reason=f"The stolen money of both cases reached {', '.join(sorted(shared))}",
                )  # fmt: skip

    def _watch(self, account_id: str) -> None:
        if account_id not in self._watched or self._watched[account_id].done():
            self._watched[account_id] = self.ctx.spawn(self._watch_account(account_id))

    async def _watch_account(self, account_id: str) -> None:
        """Hears about the next move at once. Lookups go on as well, also for banks that can't be watched."""
        now = self.ctx.clock.now()
        body = {"type": "WATCH_ACCOUNT", "account_id": account_id, "minutes": WATCH_MINUTES}
        try:
            action = await self.ctx.actions.perform(f"{self.ctx.case_id}:watch:{account_id}:{now:%H%M}", body)
        except CityError as error:
            if error.code != "BANK_NOT_CONNECTED":
                raise
            await self.ctx.clock.sleep(WATCH_MINUTES)
            return
        await self.ctx.step("WATCHING", f"Watching {account_id} until {action.result['ends_at'][11:16]}", request=body)
        await self.ctx.clock.sleep(max(1, self.ctx.clock.minutes_until(parse(action.result["ends_at"]))))

    async def _money_map(self) -> list[dict[str, Any]]:
        """The trail with what was frozen at the end of each transfer."""
        left = {}
        for freeze in await self.freezer.freezes():
            if freeze.status in HOLDING:
                left[freeze.account_id] = left.get(freeze.account_id, 0) + freeze.amount
        left = {a: min(amount, self.trail.holdings.get(a, 0)) for a, amount in left.items()}
        rows = []
        for edge in self.trail.edges:
            frozen = min(edge.amount, left.get(edge.to_account, 0))
            if frozen:
                left[edge.to_account] -= frozen
            rows.append({
                **asdict(edge), "frozen_amount": frozen, "honest": edge.to_account in self.honest,
                "first": edge.tx in self.verdict.stolen_transfer_ids,
            })  # fmt: skip
        return rows

    # ------------------------------------------------------------ 4. close

    async def _finish(self) -> None:
        verdict = self.verdict
        if verdict.verdict != "THEFT":
            await closer.close(
                self.ctx, "REJECTED", self.callers[0],
                {"what_happened": "The records don't show a theft", "reasons": verdict.reasons,
                 "what_the_caller_can_do": "Settle it with the receiver, or send new facts or proof in a new message"},
                sorted({m.transfer_ref for m in self.callers if m.transfer_ref}),
                caller_owns_account=self._caller_is_victim(), uncertainty=verdict.uncertainty,
            )  # fmt: skip
            return
        stolen = sum(edge.amount for edge in self.trail.edges if edge.tx in verdict.stolen_transfer_ids)
        await self._trace()
        freezes: list[dict[str, Any]] = []
        permanent: dict[str, int] = {}
        temporary: dict[str, int] = {}
        for freeze in await self.freezer.freezes():
            shown = await self.ctx.city.get_freeze(self.ctx.run, freeze.freeze_id)
            await db(
                store.save_freeze, self.ctx.run.instance_id, freeze.freeze_id, status=shown["status"], kind=shown["kind"]
            )
            freezes.append({k: shown[k] for k in ("freeze_id", "account_id", "amount", "kind", "basis", "status")})
            if shown["status"] in ("ACTIVE", "STARTING"):
                kind = permanent if shown["kind"] == "PERMANENT" else temporary
                kind[shown["account_id"]] = kind.get(shown["account_id"], 0) + shown["amount"]
        # A freeze saves only the stolen money that was still there when it began.
        there = self.trail.holdings
        secured = sum(min(amount, there.get(a, 0)) for a, amount in permanent.items())
        loose = sum(min(amount, there.get(a, 0) - permanent.get(a, 0)) for a, amount in temporary.items())
        outcome = "RECOVERED" if secured >= stolen else "PARTIAL" if secured else "LOST"
        doubts = [verdict.uncertainty, *(f"{a}: {why}" for a, why in self.freezer.given_up.items())]
        if loose:
            doubts.append(f"{loose} Tk is frozen only for a time, because the bank's conditions to confirm it weren't met")
        statements = [s.evidence_id for s in await self.ctx.statements() if s.status == "AVAILABLE" and s.evidence_id]
        await self.ctx.update(amount_frozen=secured, money_trail=await self._money_map())
        await closer.close(
            self.ctx, outcome, self.callers[0],
            {
                "what_happened": "The bank's records confirm the theft", "stolen_tk": stolen, "frozen_for_good_tk": secured,
                "frozen_only_for_a_time_tk": loose, "taken_out_as_cash_tk": self.trail.cashed,
                "spent_at_honest_receivers_tk": sum(self.trail.spent.values()),
                "for_the_bank_only": {
                    "reasons": verdict.reasons, "trail": [asdict(e) for e in self.trail.edges], "freezes": freezes,
                    "not_possible": self.freezer.given_up,
                },
            },
            list(dict.fromkeys([*(e.tx for e in self.trail.edges), *statements])),
            caller_owns_account=self._caller_is_victim(), uncertainty="; ".join(filter(None, doubts)),
        )  # fmt: skip


async def investigate(ctx: CaseContext) -> None:
    await TheftCase(ctx).run()
