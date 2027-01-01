"""What one bank may see of a case that involves several banks.

- An officer sees a case only if it involves their bank: a customer wrote to it, the stolen money reached or left
  it, or we froze money there. The database query decides this.
- Everyone involved sees the whole path of the money with its amounts, the decisions and the reasons.
- Accounts and customers of OTHER banks are never identified: "NEON account 1" and "a customer of NEON" stand there.
- A step that another bank was asked for shows that it happened and how it ended, without its reasons and evidence,
  because those describe that bank's customer. Ordinary payments seen on another bank's account are left out.
- What a caller wrote, and our message to them, are only for the bank they wrote to.
- The admin sees everything.
"""
import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.orm import Session

from app.config import ACCOUNT_PREFIXES, BANKS
from app.models import ApiCall, Case, Freeze, Message, RunInstance
from app.portal.security import Viewer

_ACCOUNT = re.compile(rf"\b(?:{'|'.join(ACCOUNT_PREFIXES)})-\d{{3,}}\b")
_MIN_NAME_PART = 4


def may_see(viewer: Viewer) -> Any:
    """The SQL condition on Case."""
    if viewer.bank_id is None:
        return Case.id.is_not(None)
    bank = viewer.bank_id
    return or_(
        select(Message.id).where(Message.case_id == Case.id, Message.bank_id == bank).exists(),
        select(Freeze.id).where(Freeze.case_id == Case.id, Freeze.bank_id == bank).exists(),
        cast(Case.banks, String).contains(f'"{bank}"', autoescape=True),
        cast(Case.money_trail, String).contains(f'"{bank}"', autoescape=True),
    )


def account_bank(account_id: str) -> str | None:
    return ACCOUNT_PREFIXES.get(account_id.partition("-")[0])


def customers(session: Session, instance_ids: Iterable[int]) -> dict[int, dict[str, set[str]]]:
    """The names of each bank's customers that came up in these runs: {run instance: {bank: names}}."""
    found: dict[int, dict[str, set[str]]] = {i: {} for i in instance_ids}
    if not found:
        return found
    writers = select(Message.run_instance_id, Message.bank_id, Message.customer).where(Message.run_instance_id.in_(found))
    for instance_id, bank, customer in session.execute(writers):
        found[instance_id].setdefault(bank, set()).add(customer["name"])
    newest = (
        select(func.max(ApiCall.id))
        .join(RunInstance, RunInstance.id == ApiCall.run_instance_id)
        .where(
            ApiCall.run_instance_id.in_(found), ApiCall.status == 200, ApiCall.path.contains("/accounts/"),
            and_(ApiCall.method == "GET", ~ApiCall.path.contains("/transfers")),
        )
        .group_by(ApiCall.run_instance_id, ApiCall.path)
    )  # fmt: skip
    for instance_id, answer in session.execute(
        select(ApiCall.run_instance_id, ApiCall.response).where(ApiCall.id.in_(newest))
    ):
        if isinstance(answer, dict) and answer.get("owner") and answer.get("bank"):
            found[instance_id].setdefault(answer["bank"], set()).add(answer["owner"])
    return found


class Mask:
    """Hides the accounts and customers of other banks in one case. `victims_bank` is where the money left."""

    def __init__(self, viewer: Viewer, names: dict[str, set[str]], victims_bank: str | None = None):
        self._bank = viewer.bank_id
        self._labels: dict[str, str] = {}
        self._names: list[tuple[re.Pattern[str], str]] = []
        if self._bank is None:
            return
        own = {part.lower() for name in names.get(self._bank, ()) for part in [name, *name.split()]}
        full: dict[str, str] = {}
        parts: dict[str, str] = {}
        # Someone with accounts at two banks is named after the one that this case is about.
        for bank, people in sorted(names.items(), key=lambda item: item[0] == victims_bank):
            for name in people:
                if bank == self._bank or name.lower() in own:
                    continue
                full[name] = f"a customer of {bank}"
                parts |= {p: "[name]" for p in name.split() if len(p) >= _MIN_NAME_PART and p.lower() not in own}
        for words in (full, parts):
            self._names += [
                (re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE), words[word]) for word in sorted(words, key=len, reverse=True)
            ]

    def account(self, account_id: str) -> str:
        bank = account_bank(account_id)
        if self._bank is None or bank is None or bank == self._bank:
            return account_id
        if account_id not in self._labels:
            number = sum(label.startswith(f"{bank} ") for label in self._labels.values()) + 1
            self._labels[account_id] = f"{bank} account {number}"
        return self._labels[account_id]

    def text(self, text: str | None) -> str | None:
        if not text or self._bank is None:
            return text
        text = _ACCOUNT.sub(lambda match: self.account(match.group()), text)
        for pattern, replacement in self._names:
            text = pattern.sub(replacement, text)
        return text[:1].upper() + text[1:]

    def concerns_only_others(self, text: str) -> bool:
        banks = {account_bank(a) for a in _ACCOUNT.findall(text)}
        return self._bank is not None and bool(banks) and self._bank not in banks


def for_others(bank_id: str) -> str:
    return f"Only {BANKS.get(bank_id, bank_id)} can see the details of this step, because they are about its customer."
