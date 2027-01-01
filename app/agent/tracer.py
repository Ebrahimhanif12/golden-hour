"""Follows stolen money from account to account, by bookkeeping and not by guessing.

An account mixes stolen money with its owner's own. Every larger sum that comes in is kept as a separate lot.
A payment out is taken from the lot it fits, or else from the newest one. Small everyday payments come out of
the owner's own money first. So each account ends up with the exact stolen amount it still holds.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from app.agent.clock import parse
from app.city_client import CityClient, CityError, RunRef

LOOK_BACK = timedelta(hours=6)  # earlier sums of the same evening can explain later payments
SMALL_SHARE = 0.10  # a payment below this share of a lot is an everyday payment
FITS_FROM = 0.85  # criminals often leave a small commission behind
MAX_STEPS = 80
CASH = "CASH"


@dataclass(frozen=True)
class Edge:
    """A part of the stolen money that moved in one transfer."""

    tx: str
    at: str
    from_account: str
    from_bank: str
    to_account: str
    to_bank: str
    amount: int


@dataclass
class Trail:
    edges: list[Edge] = field(default_factory=list)
    holdings: dict[str, int] = field(default_factory=dict)  # stolen money still on an account
    banks: dict[str, str] = field(default_factory=dict)
    cashed: int = 0
    spent: dict[str, int] = field(default_factory=dict)  # paid to honest receivers
    returned: int = 0  # back with the victim

    def arrivals(self, account_id: str) -> list[str]:
        return [edge.tx for edge in self.edges if edge.to_account == account_id]

    def receivers(self) -> list[str]:
        return list(dict.fromkeys(e.to_account for e in self.edges if e.to_account != CASH))


@dataclass
class _Lot:
    size: int
    left: int
    stolen: int


class Tracer:
    def __init__(self, city: CityClient, run: RunRef):
        self._city = city
        self._run = run
        self._transfers: dict[str, dict[str, Any]] = {}  # a transfer never changes

    async def transfer(self, ref: str) -> dict[str, Any] | None:
        """One transfer, or None if the city doesn't know it."""
        if ref not in self._transfers:
            try:
                self._transfers[ref] = await self._city.get_transfer(self._run, ref)
            except CityError as error:
                if error.status == 404:
                    return None
                raise
        return self._transfers[ref]

    async def trace(
        self, stolen: list[dict[str, Any]], victims: set[str], honest: set[str],
        frozen: dict[str, tuple[int, str]] | None = None,
    ) -> Trail:  # fmt: skip
        """Where the money of these transfers is now. `frozen` is what can't leave an account, and since when."""
        seeds = [
            Edge(t["ref"], t["at"], t["from_account"], t["from_bank"], t["to_account"], t["to_bank"], t["amount"])
            for t in stolen
        ]
        onward: dict[str, list[Edge]] = {}
        seen: dict[str, dict[str, int]] = {}
        for _ in range(MAX_STEPS):
            inflows = _inflows(seeds, onward)
            account = next(
                (a for a in inflows if a != CASH and a not in victims | honest and inflows[a] != seen.get(a)), None
            )
            if account is None:
                break
            seen[account] = inflows[account]
            onward[account] = await self._payments_out(account, inflows[account], (frozen or {}).get(account))
        return _summarise(seeds, onward, victims, honest)

    async def _payments_out(
        self, account_id: str, stolen_in: dict[str, int], frozen: tuple[int, str] | None
    ) -> list[Edge]:
        first = min([parse(self._transfers[ref]["at"]) for ref in stolen_in])
        account = await self._city.get_account(self._run, account_id)
        newest_first = await self._city.get_account_transfers(self._run, account_id)
        history = [t for t in reversed(newest_first) if parse(t["at"]) >= first - LOOK_BACK]
        own_money = float("inf")  # a bank that isn't connected doesn't show a balance
        if account["view"] == "FULL":
            net = sum(t["amount"] if t["dir"] == "IN" else -t["amount"] for t in history)
            own_money = account["balance"] - net
            if frozen and account["balance"] < frozen[0]:
                frozen = None  # the money slipped out just before the freeze, whatever its status says

        edges: list[Edge] = []
        for ref, amount in allocate(history, stolen_in, own_money, frozen):
            transfer = await self.transfer(ref)
            if transfer is not None:
                edges.append(
                    Edge(ref, transfer["at"], account_id, account["bank"], transfer["to_account"],
                         transfer["to_bank"], amount)
                )  # fmt: skip
        return edges


def allocate(
    history: list[dict[str, Any]], stolen_in: dict[str, int], own_money: float, frozen: tuple[int, str] | None = None
) -> list[tuple[str, int]]:
    """How much stolen money each payment out carried. `history` is oldest first."""
    biggest = max(stolen_in.values())
    lots: list[_Lot] = []
    result: list[tuple[str, int]] = []
    for t in history:
        amount = t["amount"]
        if t["dir"] == "IN":
            if t["ref"] in stolen_in:
                lots.append(_Lot(amount, amount, stolen_in[t["ref"]]))
            elif amount >= SMALL_SHARE * biggest:
                lots.append(_Lot(amount, amount, 0))
            else:
                own_money += amount
            continue
        live = [lot for lot in lots if lot.left > 0]
        if not live or (amount < SMALL_SHARE * max(lot.size for lot in live) and own_money >= amount):
            own_money -= amount
            continue
        fitting = [lot for lot in live if FITS_FROM * lot.left <= amount <= lot.left]
        order = ([fitting[-1]] if fitting else []) + [lot for lot in reversed(live) if not fitting or lot is not fitting[-1]]
        carried = 0
        can_leave = sum(lot.stolen for lot in live)
        if frozen and parse(t["at"]) >= parse(frozen[1]):
            can_leave = max(0, can_leave - frozen[0])
        for lot in order:
            taken = min(amount, lot.left - lot.stolen + min(lot.stolen, can_leave - carried))
            stolen = min(taken, lot.stolen, can_leave - carried)
            lot.left -= taken
            lot.stolen -= stolen
            carried += stolen
            amount -= taken
            if amount == 0:
                break
        own_money -= amount
        if carried:
            result.append((t["ref"], carried))
    return result


def _inflows(seeds: list[Edge], onward: dict[str, list[Edge]]) -> dict[str, dict[str, int]]:
    inflows: dict[str, dict[str, int]] = {}
    for edge in [*seeds, *(edge for edges in onward.values() for edge in edges)]:
        inflows.setdefault(edge.to_account, {})[edge.tx] = edge.amount
    return inflows


def _summarise(seeds: list[Edge], onward: dict[str, list[Edge]], victims: set[str], honest: set[str]) -> Trail:
    trail = Trail(edges=sorted([*seeds, *(e for edges in onward.values() for e in edges)], key=lambda e: e.at))
    for edge in trail.edges:
        trail.banks[edge.from_account] = edge.from_bank
        trail.banks[edge.to_account] = edge.to_bank
    for account, arrived in _inflows(seeds, onward).items():
        total = sum(arrived.values())
        if account == CASH:
            trail.cashed += total
        elif account in victims:
            trail.returned += total
        elif account in honest:
            trail.spent[account] = total
        else:
            trail.holdings[account] = total - sum(edge.amount for edge in onward.get(account, []))
    return trail
