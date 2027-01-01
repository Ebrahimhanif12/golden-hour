from datetime import date

import pytest

from app.db import session_scope
from app.documents import documents_in_force, store_rule_change
from app.events import store_event
from app.models import Document, Policy
from app.policy import SCHEMA_VERSION, Amendment, FreezeRule, PolicyExtraction, drop_false_limits, find_problems
from app.privacy import mask_phones, scrub
from tests.helpers import joined


def rule(cite_as):
    return FreezeRule(
        kind="PERMANENT", cite_as=cite_as, evidence=["TX_TRACE"], statement_about=[], max_amount_per_request=None,
        police_report_above=None, approval_above=None, may_split=None, one_request_per_account=False,
        reported_money_only=True, duration_minutes=None, renewable=None, confirm=None,
    )  # fmt: skip


def extracted(freeze_rules, amends=()):
    return PolicyExtraction(
        summary="", relevance="FRAUD_RULE", languages=["en"], topics=[], allows_freezes=True,
        freeze_rules=freeze_rules, release_rule=None, channel_rule=None, ordinary_activity=[], guidance=[],
        unclear=[], amends=[Amendment(document_id=i, replaces_freeze_rules=True, replaces_release_rules=False, note="")
                            for i in amends],
    )  # fmt: skip


def add_document(document_id, issuer="BCB", effective="2026-01-01", replaces=None, amends=()):
    extraction = extracted([rule(document_id)], amends)
    with session_scope() as session:
        session.add(Document(id=document_id, issuer=issuer, title="", effective=effective, replaces=replaces,
                             text="", text_source="BODY", content_hash=document_id))  # fmt: skip
        session.add(Policy(content_hash=document_id, schema_version=SCHEMA_VERSION, data=extraction.model_dump(),
                           model="test"))  # fmt: skip


def freeze_bases(run_instance_id=None):
    found = documents_in_force(date(2027, 1, 1), run_instance_id)
    return {d.document_id for d in found if d.policy and d.policy.freeze_rules}


def test_only_rules_in_force_count():
    add_document("OLD")
    add_document("NEW", effective="2026-03-01", replaces="OLD")
    add_document("FUTURE", effective="2027-02-01", replaces="NEW")
    add_document("FORGED", issuer="Some Council", effective="2026-12-31", replaces="NEW", amends=["NEW"])
    add_document("OTHER-BANK", issuer="NEON", effective="2026-12-31", replaces="NEW", amends=["NEW"])
    assert freeze_bases() == {"NEW", "OTHER-BANK"}


def test_a_circular_can_replace_only_the_freeze_section_of_a_manual():
    add_document("MANUAL")
    add_document("CIRCULAR", effective="2026-06-01", amends=["MANUAL"])
    assert freeze_bases() == {"CIRCULAR"}
    assert "MANUAL" in {d.document_id for d in documents_in_force(date(2027, 1, 1))}


def test_a_rule_change_counts_in_its_own_run_only():
    add_document("RULE")
    here, _ = store_event(joined(run_id="R-1"))
    elsewhere, _ = store_event(joined(run_id="R-2"))
    document = dict(id="RULE-2", issuer="BCB", title="", issued=None, effective="2027-01-01", replaces="RULE", body="x")
    store_rule_change(dict(document=document, withdrawn="RULE", freezes_under_review=[], at="x"), here)
    assert freeze_bases(here) == set()  # withdrawn at once, although the new one is not read yet
    assert {d.document_id for d in documents_in_force(date(2027, 1, 1), here)} == {"RULE-2"}
    assert freeze_bases(elsewhere) == {"RULE"}




def test_the_reading_of_a_rule_is_checked_against_the_text():
    policy = extracted([rule("X").model_copy(update={"approval_above": 70000, "max_amount_per_request": 70000})])
    drop_false_limits(policy)
    assert policy.freeze_rules[0].max_amount_per_request is None
    assert find_problems(policy, "up to ৭০,০০০ Tk") == []
    assert find_problems(policy, "up to 7,000 Tk") == ["approval_above=70000 is not in the text"]


@pytest.mark.parametrize("phone", ["01712345678", "+8801712345678", "01712-345678", "017 1234 5678", "০১৭১২৩৪৫৬৭৮", "01XXX-130417"])
def test_phones_are_masked(phone):
    assert mask_phones(f"call {phone}, now") == "call [phone hidden], now"


def test_ids_and_amounts_are_not_masked():
    text = "TX-01712345678 moved 85,000 Tk at 2027-01-01T23:10:00+06:00 to DW-0171"
    assert mask_phones(text) == text
    assert scrub({"code": "4821", "token": "t", "balance": 5}) == {"code": "[hidden]", "token": "[hidden]", "balance": 5}
