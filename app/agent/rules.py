"""Which bank document allows a freeze or a release right now, and what it asks for. No LLM here."""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time

from app.agent.store import db
from app.config import CITY_OFFICE
from app.documents import InForce, documents_in_force
from app.policy import FreezeRule, ReleaseRule

log = logging.getLogger("rules")

WAIT_FOR_NEW_RULE_SECONDS = 30


@dataclass(frozen=True)
class Rulebook:
    """The documents in force in one run at one moment."""

    documents: list[InForce]

    def freeze_rules(self, bank: str) -> list[FreezeRule]:
        """Newest first. Only the bank's own documents can allow a freeze of its accounts."""
        return [rule for d in self._of(bank) if d.policy for rule in d.policy.freeze_rules]

    def release_rule(self, bank: str) -> tuple[str, ReleaseRule] | None:
        for d in self._of(bank):
            if d.policy and d.policy.release_rule:
                return d.document_id, d.policy.release_rule
        return None

    def channel(self, bank: str, now: datetime) -> tuple[str | None, str | None]:
        """The channel that a request needs at this time, and the document that says so."""
        for d in self._of(bank):
            rule = d.policy.channel_rule if d.policy else None
            if rule and _within(now.time(), time.fromisoformat(rule.from_time), time.fromisoformat(rule.until_time)):
                return rule.channel, d.document_id
        return None, None

    def guidance(self, banks: set[str]) -> dict[str, list[str]]:
        """What the banks and the city advise about judging accounts, by document."""
        return {
            d.document_id: d.policy.guidance
            for d in self.documents
            if d.policy and d.policy.guidance and d.policy.relevance == "FRAUD_RULE"
            and (d.issuer in banks or d.issuer == CITY_OFFICE)
        }  # fmt: skip

    def ordinary_activity(self, bank: str, account_type: str) -> dict | None:
        for d in self._of(bank):
            for row in d.policy.ordinary_activity if d.policy else []:
                if row.account_type.lower() == account_type.lower():
                    return {**row.model_dump(exclude_none=True), "document": d.document_id}
        return None

    def _of(self, bank: str) -> list[InForce]:
        return [d for d in self.documents if d.issuer == bank]


async def load_rulebook(instance_id: int, now: datetime) -> Rulebook:
    """Waits a moment if a rule change has arrived but has not been read yet."""
    for _ in range(WAIT_FOR_NEW_RULE_SECONDS * 2):
        documents = await db(documents_in_force, now.date(), instance_id)
        if all(d.policy is not None or not d.from_rule_change for d in documents):
            break
        await asyncio.sleep(0.5)
    else:
        log.error("a changed rule could not be read in time")
    return Rulebook(documents)


def _within(now: time, start: time, end: time) -> bool:
    return start <= now < end if start <= end else now >= start or now < end


# ---------------------------------------------------------------- choosing a path to a freeze


@dataclass
class Learned:
    """What a bank's refusals taught us in this case. The API is right when a document differs."""

    bad_bases: set[str] = field(default_factory=set)
    extra_evidence: set[str] = field(default_factory=set)
    limit: int | None = None
    flip_channel: bool = False
    lifetime: float | None = None  # how many minutes a temporary freeze really lasted


@dataclass(frozen=True)
class Path:
    """One way to get a freeze: a rule, and every kind of evidence this amount needs under it."""

    rule: FreezeRule
    needs: frozenset[str]
    amount_per_request: int

    @property
    def permanent(self) -> bool:
        return self.rule.kind == "PERMANENT"


def paths_to_freeze(rules: list[FreezeRule], amount: int, learned: Learned) -> list[Path]:
    """Best first: a permanent freeze, then a temporary one; the newest rule first within each."""
    paths = []
    for rule in rules:
        if rule.cite_as in learned.bad_bases:
            continue
        limits = [limit for limit in (rule.max_amount_per_request, learned.limit) if limit]
        per_request = min([amount, *limits])
        needs = set(rule.evidence) | learned.extra_evidence | {"TX_TRACE"}  # never on a claim alone
        if rule.police_report_above is not None and per_request > rule.police_report_above:
            needs.add("POLICE_REPORT")
        if rule.approval_above is not None and per_request > rule.approval_above:
            needs.add("APPROVAL")
        paths.append(Path(rule, frozenset(needs), per_request))
    return sorted(paths, key=lambda path: not path.permanent)


def split(amount: int, path: Path) -> list[int]:
    """The requests for an amount. Several only if the bank doesn't forbid it."""
    size = path.amount_per_request
    if path.rule.one_request_per_account or path.rule.may_split is False:
        return [size]
    return [min(size, amount - done) for done in range(0, amount, size)]


def confirm_needs(rule: FreezeRule, amount: int) -> frozenset[str]:
    """What makes a freeze permanent. A permanent rule asks for the same as a new request."""
    if rule.confirm is None:
        return paths_to_freeze([rule], amount, Learned())[0].needs
    needs = set(rule.confirm.evidence)
    if rule.confirm.police_report_above is not None and amount > rule.confirm.police_report_above:
        needs.add("POLICE_REPORT")
    return frozenset(needs)
