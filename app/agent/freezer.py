"""Gets the bank of one account to hold the stolen money there, by that bank's own rule."""
import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from app.agent import store
from app.agent.clock import LAST_CALL_CONFIRMING_SECONDS, parse
from app.agent.context import CaseContext
from app.agent.evidence import Evidence
from app.agent.rules import Learned, Path, confirm_needs, paths_to_freeze, split
from app.agent.store import db
from app.agent.tracer import Trail
from app.city_client import CityError
from app.models import Action, Freeze, Message

log = logging.getLogger("freezer")

MAX_REFUSALS = 6
# A temporary freeze can end earlier than its document says, and a request takes about 6 minutes to be decided.
# Renewing costs nothing, and a freeze that lapses can cost everything, so the renewal starts early.
RENEW_AFTER_SHARE = 1 / 3
SAFE_SHARE = 0.6  # of its documented time, a freeze is taken to last this long for sure
UNSTATED_LIFETIME = 15.0
CONFIRM_MINUTES = 3
LOOK_MINUTES = 1  # between two looks at an account while evidence is on its way
HOLDING = ("STARTING", "ACTIVE", "UNDER_REVIEW")


class Freezer:
    """All freezes of one case. `trail` always gives the newest trace."""

    def __init__(self, ctx: CaseContext, evidence: Evidence, trail: Callable[[], Trail], callers: Callable[[], list[Message]]):
        self._ctx = ctx
        self._evidence = evidence
        self._trail = trail
        self._callers = callers
        self._learned: dict[str, Learned] = {}
        self._securing: dict[str, asyncio.Task] = {}
        self._confirming: dict[str, asyncio.Task] = {}
        self._renewing: dict[str, asyncio.Task] = {}
        self._confirms_sent = 0
        self._settling = asyncio.Lock()
        self._settled: set[int] = set()
        self.given_up: dict[str, str] = {}  # account -> why

    # ------------------------------------------------------------ state

    async def covered(self, account_id: str) -> int:
        return sum(f.amount for f in await self.freezes() if f.account_id == account_id and f.status in HOLDING)

    async def freezes(self) -> list[Freeze]:
        return await db(store.case_freezes, self._ctx.case_id)

    async def frozen(self) -> dict[str, tuple[int, str]]:
        """The frozen amount of each account, and since when. This money can't have left after that."""
        held: dict[str, tuple[int, str]] = {}
        for f in await self.freezes():
            if f.status in HOLDING and f.active_from:
                amount, since = held.get(f.account_id, (0, f.active_from))
                held[f.account_id] = (amount + f.amount, max(since, f.active_from))
        return held

    def busy(self) -> bool:
        return any(not t.done() for t in [*self._securing.values(), *self._confirming.values()])

    def may_still_confirm(self, loose: bool) -> bool:
        """A confirmation is under way, or there is time for one. A closed case would lose it."""
        if self._confirms_sent:
            return not self._ctx.clock.last_call(seconds=LAST_CALL_CONFIRMING_SECONDS)
        return loose and not self._ctx.clock.last_call(CONFIRM_MINUTES)

    async def settled(self) -> bool:
        """All the stolen money still on accounts is frozen for good, so without news from the city nothing moves."""
        permanent: dict[str, int] = {}
        for f in await self.freezes():
            if f.kind == "PERMANENT" and f.status == "ACTIVE":
                permanent[f.account_id] = permanent.get(f.account_id, 0) + f.amount
        covered = all(permanent.get(a, 0) >= held for a, held in self._trail().holdings.items())
        return bool(permanent) and covered and not self.busy()

    async def uncovered(self) -> dict[str, int]:
        """Stolen money that sits on an account and isn't frozen yet."""
        open_amounts = {}
        for account_id, held in self._trail().holdings.items():
            missing = held - await self.covered(account_id)
            if missing > 0 and account_id not in self.given_up:
                open_amounts[account_id] = missing
        return open_amounts

    # ------------------------------------------------------------ starting work

    async def work(self) -> None:
        """Starts whatever has to be done now. Each account and each freeze moves on by itself."""
        await self._learn_lifetimes()
        for account_id in await self.uncovered():
            self._start(self._securing, account_id, self._secure)
        for freeze in await self.freezes():
            temporary = freeze.kind == "TEMPORARY" and freeze.status in ("STARTING", "ACTIVE")
            if temporary or freeze.status == "UNDER_REVIEW":
                self._start(self._confirming, freeze.freeze_id, self._make_permanent)

    def _start(self, running: dict[str, asyncio.Task], key: str, work: Callable[[str], Any]) -> None:
        if key not in running or running[key].done():
            running[key] = self._ctx.spawn(work(key))

    # ------------------------------------------------------------ a new freeze

    async def _secure(self, account_id: str) -> None:
        bank = self._trail().banks[account_id]
        learned = self._learned.setdefault(bank, Learned())
        await self._finish_open_requests(account_id, bank, learned)
        refusals = 0
        while account_id not in self.given_up:
            amount = await self._amount_to_freeze(account_id)
            if amount <= 0:
                return  # covered, or it has moved on: the next trace will show where
            path, ids, approval = await self._ready_path(account_id, bank, amount, learned)
            if path is None:
                return
            # Gathering evidence takes time, and the money may have moved meanwhile.
            self._ctx.wake()
            amount = min(amount, await self._amount_to_freeze(account_id))
            if amount <= 0:
                return
            results = await asyncio.gather(
                *(self._request(account_id, bank, part, path, ids, learned) for part in split(amount, path))
            )
            refused = [r for r in results if r.result["status"] == "REJECTED"]
            for action in refused:
                refusals += 1
                await self._learn(account_id, action, path, learned, approval)
            if not refused and (path.rule.one_request_per_account or path.rule.may_split is False):
                if await self._amount_to_freeze(account_id) > 0:
                    await self._give_up(account_id, "the bank accepts only one freeze request for an account in a case")
            if any(r.result.get("reason") == "INSUFFICIENT_BALANCE" for r in refused):
                return  # trace again first
            if refusals >= MAX_REFUSALS:
                await self._give_up(account_id, f"the bank refused {refusals} requests")

    async def _amount_to_freeze(self, account_id: str) -> int:
        """Never more than the stolen money traced there, and never more than is free there."""
        amount = self._trail().holdings.get(account_id, 0) - await self.covered(account_id)
        account = await self._ctx.city.get_account(self._ctx.run, account_id, fresh=True)
        self._evidence.account_checked(account_id)
        if account["view"] == "FULL":
            held = sum(f["amount"] for f in account["freezes"] if f["status"] in HOLDING)
            amount = min(amount, account["balance"] - held)
        return amount

    async def _ready_path(
        self, account_id: str, bank: str, amount: int, learned: Learned
    ) -> tuple[Path | None, list[str], str | None]:
        """Waits until one way to a freeze has all its evidence. Everything is asked for at the same time."""
        explained = False
        looked_at = self._ctx.clock.now()
        while self._ctx.clock.minutes_left() > 0:
            rulebook = await self._ctx.rulebook()
            paths = paths_to_freeze(rulebook.freeze_rules(bank), amount, learned)
            if not paths:
                await self._give_up(account_id, f"no document in force at {bank} allows this freeze")
                return None, [], None
            waiting: set[str] = set()
            for path in paths:
                approval = await self._approval(account_id, path.amount_per_request)
                ids, missing = await self._evidence.collect(
                    path.needs, account_id, self._trail().arrivals(account_id),
                    approval=approval, about=path.rule.statement_about,
                )  # fmt: skip
                if not missing:
                    return path, ids, approval
                waiting |= missing
                self._gather(missing, account_id, path, ids)
            if not explained:
                explained = True
                await self._ctx.step(
                    "FREEZE_PREPARED", f"To freeze {amount} Tk on {account_id}, {bank} needs {_words(waiting)}",
                    bank_id=bank, documents=[p.rule.cite_as for p in paths],
                    reason="; or ".join(f"{p.rule.cite_as} ({p.rule.kind.lower()}): {_words(p.needs)}" for p in paths),
                )  # fmt: skip
            if await self._hopeless(paths, account_id):
                await self._give_up(account_id, f"the caller can't give what {bank} needs: {_words(waiting)}")
                return None, [], None
            await asyncio.sleep(self._ctx.clock.real_seconds(0.3))
            if self._ctx.clock.minutes_until(looked_at) <= -LOOK_MINUTES:
                looked_at = self._ctx.clock.now()
                if await self._amount_to_freeze(account_id) <= 0:
                    return None, [], None
        return None, [], None

    def _gather(self, missing: set[str], account_id: str, path: Path, ids: list[str]) -> None:
        callers = self._callers()
        if "CALLER_STATEMENT" in missing:
            self._start(self._securing, "ask:statement", lambda _: self._ask_statement(path.rule.statement_about))
        if "POLICE_REPORT" in missing:
            self._start(self._securing, "ask:police", lambda _: self._evidence.ask_for_police_report(callers))
        if "APPROVAL" in missing:
            self._start(
                self._securing, f"approve:{account_id}",
                lambda _: self._escalate(account_id, path.amount_per_request, ids),
            )  # fmt: skip

    async def _ask_statement(self, about: list[str]) -> None:
        for caller in self._callers():
            if await self._evidence.ask_for_statement(caller, about):
                return
        self._no_statement = True

    _no_statement = False

    async def _hopeless(self, paths: list[Path], account_id: str) -> bool:
        no_police = await self._evidence.police_report_impossible(self._callers())
        no_approval = self._ctx.recall(f"approval_refused:{account_id}")

        def blocked(path: Path) -> bool:
            return bool(
                ("POLICE_REPORT" in path.needs and no_police)
                or ("CALLER_STATEMENT" in path.needs and self._no_statement)
                or ("APPROVAL" in path.needs and no_approval)
            )

        return all(blocked(path) for path in paths)

    async def _request(
        self, account_id: str, bank: str, amount: int, path: Path, ids: list[str], learned: Learned
    ) -> Action:
        rulebook = await self._ctx.rulebook()
        channel, channel_document = rulebook.channel(bank, self._ctx.clock.now())
        if learned.flip_channel:
            channel = None if channel else "NIGHT"
        body = {
            "type": "REQUEST_FREEZE", "account_id": account_id, "amount": amount,
            "basis": path.rule.cite_as, "evidence": ids, **({"channel": channel} if channel else {}),
        }  # fmt: skip
        number = self._next_number()
        documents = [path.rule.cite_as, *([channel_document] if channel_document else [])]
        await self._ctx.step(
            "FREEZE_REQUESTED", f"Asked {bank} to freeze {amount} Tk on {account_id}",
            bank_id=bank, request=body, documents=documents, evidence=ids,
            reason=f"The trace shows that {self._trail().holdings.get(account_id, 0)} Tk of the stolen money is there. "
            f"{path.rule.cite_as} allows a {path.rule.kind.lower()} freeze with {_words(path.needs)}"
            + (f", and {channel_document} asks for the channel {channel} at this hour" if channel_document else ""),
        )  # fmt: skip
        action = await self._ctx.actions.perform(f"{self._ctx.case_id}:freeze:{account_id}:{number}", body)
        await self._settle(action, bank, path.rule.duration_minutes)
        return action

    _numbers = 0

    def _next_number(self) -> str:
        self._numbers += 1
        return f"{self._ctx.clock.now():%H%M%S}-{self._numbers}"

    async def _settle(self, action: Action, bank: str, duration: int | None) -> None:
        """Writes the bank's answer into our records, once, even if two tasks waited for it."""
        async with self._settling:
            if action.id not in self._settled:
                await self._write_answer(action, bank, duration)
                self._settled.add(action.id)

    async def _write_answer(self, action: Action, bank: str, duration: int | None) -> None:
        # After a restart we may hear of an answer late, but the freeze runs since the bank decided.
        now = self._ctx.clock.now()
        decided = min(now, parse(action.ready_at)) if action.ready_at else now
        result, body = action.result, action.body
        accepted = result["status"] == "ACCEPTED"
        if accepted:
            expires = None
            if result.get("kind") == "TEMPORARY" and duration:
                expires = (decided + timedelta(minutes=duration)).isoformat()
            kind = result.get("kind")
            if result.get("renewed"):  # it may have been confirmed while the bank decided on the renewal
                kind = (await self._ctx.city.get_freeze(self._ctx.run, result["freeze_id"]))["kind"]
            start = {} if result.get("renewed") else {"active_from": decided.isoformat()}
            await db(
                store.save_freeze, self._ctx.run.instance_id, result["freeze_id"], case_id=self._ctx.case_id,
                bank_id=bank, account_id=body["account_id"], amount=body["amount"], kind=kind,
                basis=body["basis"], status="ACTIVE", expires_at=expires,
                renewed_at=decided.isoformat(), **start,
            )  # fmt: skip
        await db(store.update_action, action.id, settled=True)
        verb = "renewed" if result.get("renewed") else "accepted"
        await self._ctx.step(
            "FREEZE_ACCEPTED" if accepted else "FREEZE_REJECTED",
            f"{bank} {verb} a {(result.get('kind') or '').lower()} freeze of {body['amount']} Tk on {body['account_id']}"
            if accepted else
            f"{bank} refused to freeze {body['amount']} Tk on {body['account_id']}: {result.get('reason')}",
            ok=accepted, bank_id=bank, result=result, documents=[body["basis"]],
        )  # fmt: skip

    async def _finish_open_requests(self, account_id: str, bank: str, learned: Learned) -> None:
        """After a restart: first hear what became of requests that were under way."""
        for action in await db(store.case_actions, self._ctx.case_id, "REQUEST_FREEZE"):
            if not action.settled and action.body["account_id"] == account_id:
                rules = (await self._ctx.rulebook()).freeze_rules(bank)
                duration = next((r.duration_minutes for r in rules if r.cite_as == action.body["basis"]), None)
                done = await self._ctx.actions.perform(action.idempotency_key, action.body)
                await self._settle(done, bank, duration)

    async def _learn(
        self, account_id: str, action: Action, path: Path, learned: Learned, approval: str | None
    ) -> None:
        """Adapts to a refusal, so that the next request is different."""
        reason = action.result.get("reason")
        change = None
        match reason:
            case "BASIS_INVALID":
                learned.bad_bases.add(path.rule.cite_as)
                change = f"{path.rule.cite_as} is not used again at this bank"
            case "EVIDENCE_MISSING":
                extra = {"ACCOUNT_CHECK", "CALLER_STATEMENT"} - set(path.needs) or {"POLICE_REPORT"}
                learned.extra_evidence |= extra
                change = f"the next request also brings {_words(extra)}"
            case "POLICE_REPORT_REQUIRED":
                learned.extra_evidence.add("POLICE_REPORT")
                change = "the next request brings the police report"
            case "OVER_LIMIT":
                if "APPROVAL" in path.needs:
                    learned.limit = max(1, action.body["amount"] // 2)
                    change = f"the next requests stay below {learned.limit} Tk"
                else:
                    learned.extra_evidence.add("APPROVAL")
                    change = "an approval is asked for first"
            case "WRONG_CHANNEL":
                learned.flip_channel = not learned.flip_channel
                change = "the next request uses the other channel"
            case "INSUFFICIENT_BALANCE":
                change = "the money is traced again, because it has probably moved on"
            case "DUPLICATE_REQUEST":
                await self._give_up(account_id, "the bank takes no second request for this account in this case")
                return
        if change:
            await self._ctx.step("ADAPTED", f"After {reason}, {change}", reason="The bank's answer wins over the document")

    async def _give_up(self, account_id: str, why: str) -> None:
        self.given_up[account_id] = why
        await self._ctx.step(
            "FREEZE_NOT_POSSIBLE", f"No further freeze on {account_id}: {why}", ok=False,
            bank_id=self._trail().banks.get(account_id),
        )  # fmt: skip

    # ------------------------------------------------------------ approval

    async def _approval(self, account_id: str, amount: int) -> str | None:
        for action in await db(store.case_actions, self._ctx.case_id, "ESCALATE"):
            result = action.result or {}
            if (
                action.body["account_id"] == account_id
                and result.get("status") == "APPROVED"
                and result.get("amount", 0) >= amount
            ):
                return result["evidence_id"]
        return None

    async def _escalate(self, account_id: str, amount: int, ids: list[str]) -> None:
        asked = [
            a for a in await db(store.case_actions, self._ctx.case_id, "ESCALATE")
            if a.body["account_id"] == account_id and a.body["amount"] >= amount
        ]  # fmt: skip
        refused = [a for a in asked if (a.result or {}).get("status") == "REFUSED"]
        if len(refused) >= 2:
            await self._ctx.remember(f"approval_refused:{account_id}", True)
            return
        if refused:  # the second time with everything we have
            extra, _ = await self._evidence.collect(
                frozenset({"TX_TRACE", "ACCOUNT_CHECK", "CALLER_STATEMENT", "POLICE_REPORT"}),
                account_id, self._trail().arrivals(account_id),
            )  # fmt: skip
            ids = list(dict.fromkeys([*ids, *extra]))
        body = {"type": "ESCALATE", "account_id": account_id, "amount": amount, "evidence": ids}
        action = await self._ctx.actions.perform(f"{self._ctx.case_id}:approve:{account_id}:{amount}:{len(refused)}", body)
        approved = action.result["status"] == "APPROVED"
        await self._ctx.step(
            "APPROVAL", f"The approval to freeze {amount} Tk on {account_id} was "
            + ("given" if approved else f"refused: {action.result.get('reason')}"),
            ok=approved, bank_id=self._trail().banks.get(account_id), request=body, result=action.result,
            evidence=[action.result["evidence_id"]] if action.result.get("evidence_id") else [],
            reason="The amount is above what the bank's desk may freeze by itself",
        )  # fmt: skip

    # ------------------------------------------------------------ keeping a freeze

    async def _make_permanent(self, freeze_id: str) -> None:
        """Confirms a temporary or reviewed freeze, and renews it while the evidence isn't there yet."""
        refusals = 0
        told = checked = False
        bad: set[str] = set()
        while self._ctx.clock.minutes_left() > CONFIRM_MINUTES and refusals < 4:
            freeze = next((f for f in await self.freezes() if f.freeze_id == freeze_id), None)
            if freeze is None or freeze.status not in HOLDING:
                return
            if freeze.kind == "PERMANENT" and freeze.status != "UNDER_REVIEW":
                return
            rules = (await self._ctx.rulebook()).freeze_rules(freeze.bank_id)
            # The same document if it is still in force, or else the one that took its place.
            fitting = [r for r in rules if r.cite_as not in bad and (r.cite_as == freeze.basis or r.kind == freeze.kind)]
            rule = next((r for r in fitting if r.cite_as == freeze.basis), fitting[0] if fitting else None)
            if rule is None:
                rule = next((r for r in rules if r.cite_as not in bad), None)
            if rule is None:
                await self._ctx.step("CONFIRM_NOT_POSSIBLE", f"No rule in force can confirm {freeze_id}", ok=False)
                return
            needs = confirm_needs(rule, freeze.amount) | self._learned.setdefault(freeze.bank_id, Learned()).extra_evidence
            if not checked:
                await self._ctx.city.get_account(self._ctx.run, freeze.account_id)
                self._evidence.account_checked(freeze.account_id)
                checked = True
            ids, missing = await self._evidence.collect(
                frozenset(needs), freeze.account_id, self._trail().arrivals(freeze.account_id),
                approval=await self._approval(freeze.account_id, freeze.amount), about=rule.statement_about,
            )  # fmt: skip
            if not missing:
                if await self._confirm(freeze, rule.cite_as, ids, refusals):
                    return
                refusals += 1
                checked = False
                reason = self._last_reason
                if reason == "BASIS_INVALID":
                    bad.add(rule.cite_as)
                elif reason == "POLICE_REPORT_REQUIRED":
                    self._learned[freeze.bank_id].extra_evidence.add("POLICE_REPORT")
                elif reason == "EVIDENCE_MISSING":
                    self._learned[freeze.bank_id].extra_evidence |= {"ACCOUNT_CHECK", "CALLER_STATEMENT"}
                elif reason == "FREEZE_ENDED":
                    await db(store.save_freeze, self._ctx.run.instance_id, freeze_id, status="LAPSED")
                    return
                continue
            if not told:
                told = True
                await self._ctx.step(
                    "CONFIRM_WAITS", f"To make {freeze_id} permanent, {freeze.bank_id} still needs {_words(missing)}",
                    bank_id=freeze.bank_id, documents=[rule.cite_as],
                    uncertainty="The freeze doesn't count until it is confirmed",
                )  # fmt: skip
            self._gather(missing, freeze.account_id, Path(rule, frozenset(needs), freeze.amount), ids)
            if freeze.kind == "TEMPORARY" and self._time_to_renew(freeze, rule.duration_minutes):
                if rule.renewable is not False:
                    # Beside this loop: the missing evidence can arrive while the bank still decides on the renewal.
                    self._start(self._renewing, freeze_id, partial(self._keep_alive, freeze, rule.cite_as))
            await asyncio.sleep(self._ctx.clock.real_seconds(0.5))

    def _time_to_renew(self, freeze: Freeze, documented: int | None) -> bool:
        real = self._learned.setdefault(freeze.bank_id, Learned()).lifetime
        lifetime = min(filter(None, (documented, real)), default=UNSTATED_LIFETIME)
        age = -self._ctx.clock.minutes_until(parse(freeze.renewed_at))
        lasts_to_the_end = age + self._ctx.clock.minutes_left() < lifetime * SAFE_SHARE
        return age >= lifetime * RENEW_AFTER_SHARE and not lasts_to_the_end

    async def _learn_lifetimes(self) -> None:
        """A freeze that lapsed shows how long this bank really keeps one."""
        for freeze in await self.freezes():
            if freeze.status == "LAPSED" and freeze.lapsed_at and freeze.renewed_at:
                lasted = (parse(freeze.lapsed_at) - parse(freeze.renewed_at)).total_seconds() / 60
                learned = self._learned.setdefault(freeze.bank_id, Learned())
                if learned.lifetime is None or lasted < learned.lifetime:
                    learned.lifetime = lasted
                    await self._ctx.step(
                        "ADAPTED", f"A temporary freeze at {freeze.bank_id} lasted {lasted:.0f} minutes, so renewals follow that",
                        documents=[freeze.basis], reason="What the city does wins over the document",
                    )  # fmt: skip

    _last_reason: str | None = None

    async def _confirm(self, freeze: Freeze, basis: str, ids: list[str], attempt: int) -> bool:
        body = {"type": "CONFIRM_FREEZE", "freeze_id": freeze.freeze_id, "basis": basis, "evidence": ids}
        key = f"{self._ctx.case_id}:confirm:{freeze.freeze_id}:{self._next_number()}"
        self._confirms_sent += 1
        try:
            action = await self._ctx.actions.perform(key, body)
        finally:
            self._confirms_sent -= 1
        accepted = action.result["status"] == "ACCEPTED"
        self._last_reason = action.result.get("reason")
        if accepted:
            await db(
                store.save_freeze, self._ctx.run.instance_id, freeze.freeze_id,
                kind=action.result.get("kind") or "PERMANENT", status="ACTIVE", basis=basis, expires_at=None,
            )  # fmt: skip
        await self._ctx.step(
            "FREEZE_CONFIRMED" if accepted else "CONFIRM_REJECTED",
            f"{freeze.bank_id} made {freeze.freeze_id} permanent ({freeze.amount} Tk)" if accepted
            else f"{freeze.bank_id} refused to confirm {freeze.freeze_id}: {self._last_reason}",
            ok=accepted, bank_id=freeze.bank_id, request=body, result=action.result, documents=[basis], evidence=ids,
            reason="The rule changed, so the freeze must meet the new one" if freeze.status == "UNDER_REVIEW"
            else "A temporary freeze ends by itself if nobody confirms it",
        )  # fmt: skip
        return accepted

    async def _keep_alive(self, freeze: Freeze, basis: str, _: str) -> None:
        renewed = await self._renew(freeze, basis)
        # The confirming loop may still look at the old times for a moment, and would renew twice.
        await asyncio.sleep(self._ctx.clock.real_seconds(1 if renewed else 2))

    async def _renew(self, freeze: Freeze, basis: str) -> bool:
        rule = next(
            (r for r in (await self._ctx.rulebook()).freeze_rules(freeze.bank_id) if r.cite_as == basis), None
        )
        if rule is None:
            return False
        path = Path(rule, frozenset(rule.evidence), freeze.amount)
        ids, missing = await self._evidence.collect(
            path.needs, freeze.account_id, self._trail().arrivals(freeze.account_id), about=rule.statement_about
        )
        if missing:
            return False
        learned = self._learned.setdefault(freeze.bank_id, Learned())
        action = await self._request(freeze.account_id, freeze.bank_id, freeze.amount, path, ids, learned)
        return action.result["status"] == "ACCEPTED"

    # ------------------------------------------------------------ undoing

    async def release_all(self, reason: str) -> None:
        """Lifts our own freezes when it turns out that the money isn't stolen."""
        for freeze in await self.freezes():
            if freeze.status not in HOLDING:
                continue
            found = (await self._ctx.rulebook()).release_rule(freeze.bank_id)
            needs = frozenset(found[1].evidence) if found else frozenset({"ACCOUNT_CHECK", "TX_TRACE"})
            self._evidence.account_checked(freeze.account_id)
            ids, _ = await self._evidence.collect(needs, freeze.account_id, self._trail().arrivals(freeze.account_id))
            await release_freeze(self._ctx, freeze.freeze_id, freeze.bank_id, reason, ids, [found[0]] if found else [])


async def release_freeze(
    ctx: CaseContext, freeze_id: str, bank: str, reason: str, ids: list[str], documents: list[str], attempt: int = 1
) -> dict[str, Any]:
    body = {"type": "RELEASE_FREEZE", "freeze_id": freeze_id, "reason": reason, "evidence": ids}
    try:
        action = await ctx.actions.perform(f"{ctx.case_id}:release:{freeze_id}:{attempt}", body)
        result = action.result
    except CityError as error:
        result = {"status": "REJECTED", "reason": error.code}
    accepted = result["status"] == "ACCEPTED"
    if accepted and any(f.freeze_id == freeze_id for f in await db(store.run_freezes, ctx.run.instance_id)):
        await db(store.save_freeze, ctx.run.instance_id, freeze_id, status="RELEASED")
    await ctx.step(
        "FREEZE_RELEASED" if accepted else "RELEASE_REJECTED",
        f"{bank} lifted {freeze_id}" if accepted else f"{bank} did not lift {freeze_id}: {result.get('reason')}",
        ok=accepted, bank_id=bank, request=body, result=result, documents=documents, evidence=ids, reason=reason,
    )  # fmt: skip
    return result


_KINDS = {
    "TX_TRACE": "a trace", "ACCOUNT_CHECK": "an account check", "CALLER_STATEMENT": "the caller's statement",
    "POLICE_REPORT": "a matching police report", "APPROVAL": "an approval",
}  # fmt: skip


def _words(kinds: set[str] | frozenset[str]) -> str:
    return ", ".join(text for kind, text in _KINDS.items() if kind in kinds) or "nothing more"
