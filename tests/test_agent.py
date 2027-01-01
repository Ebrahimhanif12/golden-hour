import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.agent import closer, store
from app.agent.actions import ActionDesk, CaseActions
from app.agent.clock import CityClock, parse
from app.agent.freezer import Freezer
from app.agent.rules import Learned, Rulebook, confirm_needs, paths_to_freeze, split
from app.agent.schemas import BankText, CallerText
from app.agent.tracer import Tracer, allocate
from app.city_client import OutcomeUnknown, RunRef
from app.documents import documents_in_force
from app.events import store_event
from app.llm import first_answer
from app.models import Freeze
from app.policy import ChannelRule, ConfirmRule
from tests.helpers import joined
from tests.test_documents import add_document, extracted, rule

START = datetime(2027, 1, 1, 23, 0, tzinfo=timezone(timedelta(hours=6)))


def at(minute):
    return (START + timedelta(minutes=minute)).isoformat()


def move(ref, direction, amount, minute=0, other="X"):
    return {"ref": ref, "dir": direction, "amount": amount, "at": at(minute), "other": other}


# ------------------------------------------------------------ when to renew


class StillClock:
    """A clock that stands still, `minute` minutes after START."""

    def __init__(self, minute, ends=65):
        self._now, self._ends = START + timedelta(minutes=minute), START + timedelta(minutes=ends)

    def minutes_until(self, moment):
        return (moment - self._now).total_seconds() / 60

    def minutes_left(self):
        return self.minutes_until(self._ends)


def renews(minute, documented=30, real=None, ends=65):
    freezer = Freezer(SimpleNamespace(clock=StillClock(minute, ends)), None, None, None)
    freezer._learned["B"] = Learned(lifetime=real)
    return freezer._time_to_renew(Freeze(bank_id="B", renewed_at=at(0)), documented)


def test_a_temporary_freeze_is_renewed_early():
    assert [renews(m) for m in (9, 10, 20)] == [False, True, True]


def test_a_bank_that_ends_freezes_early_is_renewed_sooner():
    assert [renews(m, real=18) for m in (5, 6)] == [False, True]


def test_a_freeze_without_a_stated_time_is_renewed_too():
    assert [renews(m, documented=None) for m in (4, 5)] == [False, True]


def test_no_renewal_when_the_freeze_outlasts_the_run():
    assert not renews(12, ends=17)
    assert renews(12, ends=19)


# ------------------------------------------------------------ confirming


def waiting_freezer(perform, clock=None):
    """One temporary freeze whose renewal and confirmation are answered by `perform`."""
    freeze = Freeze(
        freeze_id="FZ", bank_id="B", account_id="A", amount=5, kind="TEMPORARY", status="ACTIVE", basis="DOC", renewed_at=at(0)
    )
    document = SimpleNamespace(cite_as="DOC", kind="TEMPORARY", duration_minutes=30, renewable=True, statement_about=None)

    async def nothing(*args, **kwargs):
        return None

    async def rulebook():
        return SimpleNamespace(freeze_rules=lambda bank: [document])

    ctx = SimpleNamespace(
        case_id=1, run=None, city=SimpleNamespace(get_account=nothing), rulebook=rulebook, step=nothing, spawn=asyncio.ensure_future,
        actions=SimpleNamespace(perform=perform), clock=clock or CityClock(START, START + timedelta(minutes=65), 0.01, time.time() - 0.15),
    )
    freezer = Freezer(ctx, None, lambda: SimpleNamespace(arrivals=lambda a: []), lambda: [])

    async def freezes():
        return [freeze]

    freezer.freezes = freezes
    return freezer


def test_a_report_that_comes_during_a_renewal_confirms_at_once(monkeypatch):
    sent = []

    async def scenario():
        renewing = asyncio.Event()

        async def collect(*args, **kwargs):
            return ["F"], set() if renewing.is_set() else {"POLICE_REPORT"}

        async def renew(freeze, basis):
            renewing.set()
            await asyncio.sleep(30)  # the bank takes its time

        async def confirm(freeze, basis, ids, attempt):
            sent.append(ids)
            return True

        async def approval(*args):
            return None

        freezer = waiting_freezer(None)
        freezer._evidence = SimpleNamespace(collect=collect, account_checked=lambda a: None)
        freezer._renew, freezer._confirm, freezer._approval, freezer._gather = renew, confirm, approval, lambda *a: None
        await asyncio.wait_for(freezer._make_permanent("FZ"), 1)
        freezer._renewing["FZ"].cancel()

    monkeypatch.setattr("app.agent.freezer.confirm_needs", lambda rule, amount: {"POLICE_REPORT"})
    asyncio.run(scenario())
    assert sent == [["F"]]


@pytest.mark.parametrize(
    "minutes_left, sent, loose, waits",
    [(3.5, 1, True, True), (1.5, 1, True, True), (0.8, 1, True, False), (3.5, 0, True, False), (8, 0, True, True), (8, 0, False, False)],
)
def test_a_case_stays_open_while_a_confirmation_can_still_arrive(minutes_left, sent, loose, waits):
    clock = CityClock(START, START + timedelta(minutes=65), 9, time.time() - (65 - minutes_left) * 9)
    freezer = Freezer(SimpleNamespace(clock=clock), None, None, None)
    freezer._confirms_sent = sent
    assert freezer.may_still_confirm(loose) is waits


def test_an_answer_heard_late_counts_from_the_banks_decision(monkeypatch):
    saved, steps = [], []
    monkeypatch.setattr(store, "save_freeze", lambda run, freeze_id, **values: saved.append(values))
    monkeypatch.setattr(store, "update_action", lambda *a, **k: None)
    action = SimpleNamespace(
        id=1, ready_at=at(2), body={"account_id": "A", "amount": 5, "basis": "D"},
        result={"status": "ACCEPTED", "freeze_id": "FZ", "kind": "TEMPORARY"},
    )

    async def scenario():
        freezer = waiting_freezer(None)  # its clock stands at minute 15
        freezer._ctx.run = SimpleNamespace(instance_id=1)

        async def step(kind, *args, **kwargs):
            steps.append(kind)

        freezer._ctx.step = step
        await asyncio.gather(freezer._settle(action, "B", 30), freezer._settle(action, "B", 30))

    asyncio.run(scenario())
    assert [(s["renewed_at"], s["active_from"], s["expires_at"]) for s in saved] == [(at(2), at(2), at(32))]
    assert steps == ["FREEZE_ACCEPTED"]


# ------------------------------------------------------------ closing


@pytest.mark.parametrize("delays, expected", [([0, 0], (0, 1)), ([5, 0], (1, 2)), (["fails", 0], None), ([0.06, "fails"], (0, 2))])
def test_a_slow_answer_gets_a_backup(delays, expected):
    asked = []

    async def ask():
        number = len(asked)
        asked.append(number)
        if delays[number] == "fails":
            raise ValueError
        await asyncio.sleep(delays[number])
        return number

    if expected is None:
        with pytest.raises(ValueError):
            asyncio.run(first_answer(ask, 0.03))
    else:
        assert (asyncio.run(first_answer(ask, 0.03)), len(asked)) == expected


def closing(minutes_left, decide):
    sent, prompts = [], {}

    async def close_case(run, case_id, body):
        sent.append(body)

    async def deciding(key, schema, prompt, facts, smart):
        prompts[schema] = str(facts)
        return await decide(schema)

    async def nothing(*args, **kwargs):
        return None

    ctx = SimpleNamespace(
        clock=CityClock(START, START + timedelta(minutes=65), 1, time.time() - 65 + minutes_left), decide=deciding, step=nothing,
        city=SimpleNamespace(close_case=close_case), run=None, city_case_id="K-1", case_id=-1,
    )
    caller = SimpleNamespace(triage={"language": "bangla"}, customer={"name": "N"}, text="T")
    facts = {"what_happened": "refused", "for_the_bank_only": {"reasons": ["SECRET"]}}
    asyncio.run(closer.close(ctx, "RELEASE_REFUSED", caller, facts, ["TX-1"], caller_owns_account=True, uncertainty="SECRET too"))
    return sent[0], prompts


def test_the_callers_text_is_written_without_the_banks_facts(monkeypatch):
    monkeypatch.setattr(store, "mark_closed", lambda *a, **k: None)

    async def decide(schema):
        return schema(**{next(iter(schema.model_fields)): "text"})

    body, prompts = closing(20, decide)
    assert "SECRET" not in prompts[CallerText] and "SECRET" in prompts[BankText]
    assert body["message_to_caller"] == body["report_to_bank"] == "text"


def test_a_case_closes_even_if_the_llm_is_too_slow(monkeypatch):
    monkeypatch.setattr(store, "mark_closed", lambda *a, **k: None)

    async def decide(schema):
        await asyncio.sleep(60)

    body, _ = closing(4, decide)
    assert body["message_to_caller"] == closer.PLAIN_MESSAGE["bangla"]
    assert "SECRET" in body["report_to_bank"] and "SECRET" not in body["message_to_caller"]


# ------------------------------------------------------------ whose money is it?


def test_everyday_payments_come_out_of_the_owners_own_money():
    history = [move("IN1", "IN", 20000), move("BILL", "OUT", 600), move("ON", "OUT", 18800)]
    assert allocate(history, {"IN1": 20000}, own_money=3000) == [("ON", 18800)]


def test_everyday_payments_take_stolen_money_when_nothing_else_is_left():
    history = [move("IN1", "IN", 20000), move("BILL", "OUT", 600)]
    assert allocate(history, {"IN1": 20000}, own_money=100) == [("BILL", 600)]


def test_an_earlier_sum_explains_its_own_payment_out():
    history = [move("OTHER", "IN", 9500), move("IN1", "IN", 12000), move("CASH", "OUT", 9000)]
    assert allocate(history, {"IN1": 12000}, own_money=0) == []


def test_stolen_money_can_leave_in_parts():
    history = [move("IN1", "IN", 85000), move("A", "OUT", 50000), move("B", "OUT", 35000)]
    assert allocate(history, {"IN1": 85000}, own_money=5000) == [("A", 50000), ("B", 35000)]


def test_two_victims_are_never_counted_twice():
    history = [move("V1", "IN", 25000), move("V2", "IN", 30000), move("OUT", "OUT", 40000)]
    first = sum(amount for _, amount in allocate(history, {"V1": 25000}, own_money=0))
    second = sum(amount for _, amount in allocate(history, {"V2": 30000}, own_money=0))
    assert first + second == 40000


def test_frozen_money_cannot_have_left():
    history = [move("IN1", "IN", 12000), move("CASH", "OUT", 3000, minute=30)]
    assert allocate(history, {"IN1": 12000}, own_money=3500, frozen=(12000, at(10))) == []
    assert allocate(history, {"IN1": 12000}, own_money=3500, frozen=(10000, at(10))) == [("CASH", 2000)]
    assert allocate(history, {"IN1": 12000}, own_money=3500, frozen=(12000, at(40))) == [("CASH", 3000)]


class City:
    """Accounts A -> B -> C and cash, with the owner's own money on each."""

    def __init__(self, transfers, balances):
        self.transfers, self.balances = transfers, balances

    async def get_transfer(self, run, ref):
        return next(t for t in self.transfers if t["ref"] == ref)

    async def get_account(self, run, account):
        return {"view": "FULL", "bank": "BCB", "balance": self.balances[account]}

    async def get_account_transfers(self, run, account):
        found = [{**t, "dir": "IN" if t["to_account"] == account else "OUT"} for t in self.transfers
                 if account in (t["from_account"], t["to_account"])]  # fmt: skip
        return sorted(found, key=lambda t: t["at"], reverse=True)


def transfer(ref, minute, amount, source, target):
    return dict(ref=ref, at=at(minute), amount=amount, from_account=source, from_bank="BCB", to_account=target,
                to_bank="CASH" if target == "CASH" else "BCB", memo="")  # fmt: skip


def trace(transfers, balances, honest=frozenset()):
    tracer = Tracer(City(transfers, balances), None)

    async def scenario():
        return await tracer.trace([await tracer.transfer(transfers[0]["ref"])], {"VICTIM"}, set(honest))

    return asyncio.run(scenario())


CHAIN = [
    transfer("T1", 0, 50000, "VICTIM", "A"),
    transfer("T2", 3, 30000, "A", "B"),
    transfer("T3", 5, 18000, "A", "C"),
    transfer("T4", 8, 10000, "B", "CASH"),
]


def test_money_is_followed_to_where_it_is_now():
    trail = trace(CHAIN, {"A": 2500, "B": 20700, "C": 18000})
    assert trail.holdings == {"A": 2000, "B": 20000, "C": 18000}
    assert trail.cashed == 10000
    assert trail.arrivals("B") == ["T2"]


def test_a_freeze_that_came_too_late_holds_nothing():
    city = City([transfer("T1", 0, 9000, "VICTIM", "A"), transfer("T2", 9, 9000, "A", "CASH")], {"A": 700})
    tracer = Tracer(city, None)

    async def scenario():
        return await tracer.trace([await tracer.transfer("T1")], {"VICTIM"}, set(), {"A": (9000, at(8))})

    trail = asyncio.run(scenario())
    assert trail.holdings == {"A": 0} and trail.cashed == 9000


def test_an_honest_receiver_is_neither_followed_nor_held():
    trail = trace(CHAIN, {"A": 2500, "B": 20700, "C": 18000}, honest={"B"})
    assert trail.spent == {"B": 30000} and trail.cashed == 0
    assert "B" not in trail.holdings


def test_money_that_goes_in_a_circle_ends():
    circle = [transfer("T1", 0, 10000, "VICTIM", "A"), transfer("T2", 1, 10000, "A", "B"), transfer("T3", 2, 10000, "B", "A")]
    trail = trace(circle, {"A": 10000, "B": 0})
    assert sum(trail.holdings.values()) == 10000


# ------------------------------------------------------------ which rule?


TEMPORARY = rule("TEMP").model_copy(update={
    "kind": "TEMPORARY", "evidence": ["TX_TRACE", "CALLER_STATEMENT"], "duration_minutes": 45, "renewable": True,
    "confirm": ConfirmRule(evidence=["TX_TRACE"], police_report_above=10000),
})  # fmt: skip
WITH_POLICE = rule("PERM").model_copy(update={"police_report_above": 10000})


def test_a_police_report_is_needed_only_above_the_amount():
    at_the_limit = paths_to_freeze([TEMPORARY, WITH_POLICE], 10000, Learned())
    assert [p.rule.cite_as for p in at_the_limit] == ["PERM", "TEMP"]
    assert "POLICE_REPORT" not in at_the_limit[0].needs
    assert "POLICE_REPORT" in paths_to_freeze([WITH_POLICE], 10001, Learned())[0].needs
    assert confirm_needs(TEMPORARY, 10000) == {"TX_TRACE"}
    assert confirm_needs(TEMPORARY, 10001) == {"TX_TRACE", "POLICE_REPORT"}


def test_every_path_needs_a_trace_even_if_a_document_forgets_it():
    careless = rule("X").model_copy(update={"evidence": ["CALLER_STATEMENT"]})
    assert "TX_TRACE" in paths_to_freeze([careless], 1, Learned())[0].needs


def test_limits_split_a_request_only_if_the_bank_allows_it():
    limited = rule("X").model_copy(update={"max_amount_per_request": 500, "may_split": True})
    assert split(1200, paths_to_freeze([limited], 1200, Learned())[0]) == [500, 500, 200]
    single = limited.model_copy(update={"one_request_per_account": True})
    assert split(1200, paths_to_freeze([single], 1200, Learned())[0]) == [500]


def test_a_refused_basis_is_not_used_again():
    assert paths_to_freeze([WITH_POLICE], 5, Learned(bad_bases={"PERM"})) == []


def test_the_night_channel_counts_only_in_its_hours():
    add_document("DAY")
    book = Rulebook(documents_in_force(START.date()))
    policy = extracted([]).model_copy(
        update={"channel_rule": ChannelRule(channel="NIGHT", from_time="23:30", until_time="06:00", cite_as="DAY")}
    )
    object.__setattr__(book.documents[0], "policy", policy)
    assert book.channel("BCB", START.replace(hour=23, minute=29))[0] is None
    assert book.channel("BCB", START.replace(hour=23, minute=30)) == ("NIGHT", "DAY")
    assert book.channel("BCB", START.replace(hour=5, minute=59))[0] == "NIGHT"
    assert book.channel("BCB", START.replace(hour=6, minute=0))[0] is None


# ------------------------------------------------------------ no answer from a bank


FREEZE = {"type": "REQUEST_FREEZE", "account_id": "A", "amount": 10, "basis": "D", "evidence": ["T1"]}


class SilentBank:
    """Doesn't answer the first freeze request. `received` says whether it had arrived."""

    def __init__(self, desk, instance, received):
        self.desk, self.instance, self.received, self.sent = desk, instance, received, []

    async def start_action(self, run, case, body, key):
        self.sent.append((body["type"], key))
        if body["type"] == "REQUEST_FREEZE" and len(self.sent) == 1:
            raise OutcomeUnknown(504, "BANK_TIMEOUT")
        listed = [{**FREEZE, "sent_at": "x", "status": "ACCEPTED", "freeze_id": "F1", "kind": "PERMANENT"}]
        result = {"requests": listed if self.received else []}
        if body["type"] == "REQUEST_FREEZE":
            result = {"status": "ACCEPTED", "freeze_id": "F2", "kind": "PERMANENT"}
        action_id = f"A{len(self.sent)}"
        self.desk.deliver(self.instance, action_id, result)
        return {"action_id": action_id, "ready_at": at(0)}


@pytest.mark.parametrize("received, freeze_id, requests", [(True, "F1", 1), (False, "F2", 2)])
def test_after_a_timeout_the_bank_is_asked_before_anything_is_repeated(received, freeze_id, requests):
    instance, _ = store_event(joined())
    case_id = store.create_case(run_instance_id=instance, city_case_id="K-1", title="")

    async def scenario():
        desk = ActionDesk()
        bank = SilentBank(desk, instance, received)
        clock = CityClock(START, START + timedelta(hours=1), 0.05, time.time())
        actions = CaseActions(bank, desk, RunRef("R-1", instance, case_id), "K-1", clock)
        first = await actions.perform("key", FREEZE)
        again = await actions.perform("key", FREEZE)  # as after a restart
        return bank, first, again

    bank, first, again = asyncio.run(scenario())
    assert first.result["freeze_id"] == again.result["freeze_id"] == freeze_id
    kinds = [kind for kind, _ in bank.sent]
    assert kinds.count("REQUEST_FREEZE") == requests and kinds[1] == "LIST_REQUESTS"
    assert len({key for kind, key in bank.sent if kind == "REQUEST_FREEZE"}) == 1


class SlowBank:
    """Every freeze request arrives, but its answer is lost. LIST_REQUESTS shows each as decided after 6 city minutes."""

    def __init__(self, desk, instance, clock):
        self.desk, self.instance, self.clock, self.sent, self.freezes = desk, instance, clock, [], []

    async def start_action(self, run, case, body, key):
        self.sent.append(body["type"])
        now = self.clock.now()
        if body["type"] == "REQUEST_FREEZE":
            self.freezes.append({k: body[k] for k in ("account_id", "amount", "basis")} | {"sent_at": now.isoformat()})
            raise OutcomeUnknown(504, "BANK_TIMEOUT")
        action_id, result = f"A{len(self.sent)}", {"status": "AVAILABLE"}
        if body["type"] == "LIST_REQUESTS":
            ready = now + timedelta(minutes=1)
            result = {"requests": [
                {**f, "status": "ACCEPTED", "freeze_id": f"F{n}", "kind": "PERMANENT"}
                if ready >= parse(f["sent_at"]) + timedelta(minutes=6) else {**f, "status": "PENDING"}
                for n, f in enumerate(self.freezes)
            ]}  # fmt: skip
        self.desk.deliver(self.instance, action_id, result)
        return {"action_id": action_id, "ready_at": now.isoformat()}


def with_slow_bank(scenario):
    instance, _ = store_event(joined())
    case_id = store.create_case(run_instance_id=instance, city_case_id="K-1", title="")

    async def run():
        desk, clock = ActionDesk(), CityClock(START, START + timedelta(hours=1), 0.1, time.time())
        bank = SlowBank(desk, instance, clock)
        return bank, await scenario(CaseActions(bank, desk, RunRef("R-1", instance, case_id), "K-1", clock), clock)

    return asyncio.run(run())


def test_the_case_goes_on_while_a_lost_freeze_is_still_pending():
    async def scenario(actions, clock):
        freeze = asyncio.ensure_future(actions.perform("f", FREEZE))
        await clock.sleep(2)
        await actions.perform("ask", {"type": "ASK_CALLER", "info": "X", "message_id": "M"})
        pending = not freeze.done()
        return pending, await freeze

    bank, (pending, action) = with_slow_bank(scenario)
    assert pending and action.result["freeze_id"] == "F0"
    assert bank.sent.count("REQUEST_FREEZE") == 1
    assert bank.sent.count("LIST_REQUESTS") <= 3  # one look at once, and one when the answer is due


def test_two_equal_lost_freezes_are_not_taken_for_each_other():
    async def scenario(actions, clock):
        return await asyncio.gather(actions.perform("f1", FREEZE), actions.perform("f2", FREEZE))

    bank, both = with_slow_bank(scenario)
    assert {a.result["freeze_id"] for a in both} == {"F0", "F1"} and bank.sent.count("REQUEST_FREEZE") == 2


@pytest.mark.parametrize("kind, status, amount, settled", [
    ("PERMANENT", "ACTIVE", 5, True), ("PERMANENT", "ACTIVE", 4, False),
    ("TEMPORARY", "ACTIVE", 5, False), ("PERMANENT", "UNDER_REVIEW", 5, False),
])  # fmt: skip
def test_a_case_rests_only_when_all_money_is_frozen_for_good(kind, status, amount, settled):
    freezer = Freezer(None, None, lambda: SimpleNamespace(holdings={"A": 5, "B": 0}), lambda: [])

    async def freezes():
        return [Freeze(freeze_id="FZ", account_id="A", amount=amount, kind=kind, status=status)]

    freezer.freezes = freezes
    assert asyncio.run(freezer.settled()) is settled
