"""The front end's API: who gets in, and what a bank can never see."""
import json

import pytest
from fastapi.testclient import TestClient

from app.agent import store
from app.config import settings
from app.db import session_scope
from app.events import store_event
from app.main import app
from app.models import ApiCall, Case, Correction, Freeze, LlmCall, Message, RunBank, Step
from app.portal import auth, security
from app.portal.security import create_token, read_token
from tests.helpers import joined

AT = "2027-01-01T23:10:00+06:00"
PASSWORD = "a good password"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(security, "PBKDF2_ROUNDS", 1000)
    monkeypatch.setattr(settings, "admin_email", "Boss@city.test")
    monkeypatch.setattr(settings, "admin_password", "admin password")
    auth._failures.clear()
    security.seed_admin()
    return TestClient(app)


def login(client, email, password=PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def bearer(answer):
    return {"Authorization": f"Bearer {answer.json()['token']}"}


@pytest.fixture
def admin(client):
    return bearer(login(client, "boss@city.test", "admin password"))


@pytest.fixture
def officer(client, admin):
    def make(bank):
        email = f"officer@{bank.lower()}.test"
        body = {"name": f"Officer {bank}", "email": email, "password": PASSWORD, "bank_id": bank}
        assert client.post("/api/auth/signup", json=body).json() == {"status": "pending"}
        client.post(f"/api/admin/officers/{officer_id(client, admin, email)}/approve", headers=admin)
        return bearer(login(client, email))

    return make


def officer_id(client, admin, email):
    banks = client.get("/api/admin/banks", headers=admin).json()
    return next(o["id"] for b in banks for o in b["officers"] if o["email"] == email)


def edge(tx, a, bank_a, b, bank_b, amount, frozen=0):
    return dict(tx=tx, at=AT, from_account=a, from_bank=bank_a, to_account=b, to_bank=bank_b, amount=amount,
                frozen_amount=frozen, honest=False, first=False)  # fmt: skip


@pytest.fixture
def world():
    """A theft from a BCB customer, through NEON to DOEL, and a question to OHB."""
    instance, _ = store_event(joined())
    with session_scope() as session:
        theft = Case(
            run_instance_id=instance, city_case_id="K-1", title="Amina Sultana lost 900 Tk from BC-1111", kind="THEFT_REPORT",
            banks=["BCB"], amount_reported=900, message_to_caller="Dear Amina Sultana, 900 Tk is safe",
            report_to_bank="BC-1111 (Amina Sultana) paid NB-2222 (Kamal Uddin); Kamal paid DW-3333 (Lipi Akter).",
            money_trail=[edge("TX-1", "BC-1111", "BCB", "NB-2222", "NEON", 900), edge("TX-2", "NB-2222", "NEON", "DW-3333", "DOEL", 900, 900)],
        )  # fmt: skip
        question = Case(
            run_instance_id=instance, title="Opening hours", kind="QUESTION", banks=["OHB"], status="CLOSED", outcome="ANSWERED"
        )
        session.add_all([theft, question])
        session.flush()
        for account, bank, owner in [("BC-1111", "BCB", "Amina Sultana"), ("NB-2222", "NEON", "Kamal Uddin"), ("DW-3333", "DOEL", "Lipi Akter"), ("OH-5555", "OHB", "Amina Sultana")]:
            session.add(ApiCall(
                run_instance_id=instance, method="GET", path=f"/v1/runs/R-1/accounts/{account}", status=200, duration_ms=1,
                response={"account_id": account, "bank": bank, "owner": owner},
            ))  # fmt: skip
        def step(**values):
            session.add(Step(run_instance_id=instance, case_id=theft.id, city_at=AT, **values))

        step(kind="MESSAGE_FILED", bank_id="BCB", summary="Opened case", result={"message_id": "MSG-1", "text": "amar taka nai"})
        step(kind="ASKED_CALLER", summary="Asked", request={"message_id": "MSG-1"}, result={"status": "AVAILABLE", "text": "my secret story"})
        step(kind="CALLER_UPDATE", summary="The caller of MSG-1 sent POLICE_REPORT", result={"text": "my GD copy"})
        step(kind="CALLER_UPDATE", summary="Nobody knows who wrote this", result={"text": "unclear origin"})
        step(kind="VERDICT", summary="Theft (95% sure)", reason="Kamal Uddin never dealt with Amina", evidence=["NB-2222", "TX-1"])
        step(kind="FREEZE_REJECTED", bank_id="DOEL", summary="Refused on DW-3333", ok=False, reason="Lipi earns 500 a month",
             evidence=["TX-2"], uncertainty="Lipi may be honest", result={"status": "REJECTED", "reason": "EVIDENCE_MISSING"})  # fmt: skip
        step(kind="TRANSFER_SEEN", summary="OUT 41 Tk on DW-3333")
        session.add(Message(run_instance_id=instance, message_id="MSG-1", case_id=theft.id, bank_id="BCB",
                            customer={"name": "Amina Sultana", "accounts": ["BC-1111"]}, text="amar taka nai"))  # fmt: skip
        session.add(Message(run_instance_id=instance, message_id="MSG-2", case_id=question.id, bank_id="OHB",
                            customer={"name": "Rafi", "accounts": ["OH-4444"]}, text="kokhon khola"))  # fmt: skip
        session.add(Freeze(run_instance_id=instance, case_id=theft.id, freeze_id="FZ-1", bank_id="DOEL", account_id="DW-3333",
                           amount=900, kind="TEMPORARY", status="ACTIVE", basis="DW-1"))  # fmt: skip
        session.add(LlmCall(run_instance_id=instance, case_id=theft.id, purpose="x", model="m", input_tokens=1, output_tokens=1, cost_usd=0.25))
        session.add(LlmCall(purpose="document", model="m", input_tokens=1, output_tokens=1, cost_usd=1.0))
        session.merge(RunBank(run_instance_id=instance, bank_id="BCB", connected=True))
        return {"theft": f"K-1.{theft.id}", "question": f"MSG.{question.id}", "theft_row": theft.id}


PRIVATE = [
    ("GET", "/api/cases"), ("GET", "/api/cases/K-1.1"), ("GET", "/api/freezes"), ("GET", "/api/notices"),
    ("POST", "/api/notices"), ("PUT", "/api/notices/1"), ("DELETE", "/api/notices/1"), ("POST", "/api/cases/K-1.1/corrections"),
]  # fmt: skip
ADMIN_ONLY = [
    ("GET", "/api/admin/banks"), ("GET", "/api/admin/activity"), ("GET", "/api/admin/costs"), ("POST", "/api/admin/documents/ingest"),
    ("POST", "/api/admin/officers/1/approve"), ("POST", "/api/admin/banks/BCB/suspend"),
]  # fmt: skip


# ------------------------------------------------------------ who gets in


@pytest.mark.parametrize("method, path", PRIVATE + ADMIN_ONLY)
def test_nothing_without_a_valid_token(client, method, path):
    body = {"text": "t", "step_id": 1, "note": "n"}
    for headers in ({}, {"Authorization": "Bearer a.b.c"}, {"Authorization": f"Bearer {create_token(1, lifetime=-1)}"}):
        assert client.request(method, path, headers=headers, json=body if method != "GET" else None).status_code == 401


def test_a_token_cannot_be_changed():
    token = create_token(7)
    header, payload, signature = token.split(".")
    assert read_token(token) == 7
    assert read_token(f"{header}.{create_token(1).split('.')[1]}.{signature}") is None
    assert read_token(f"{header}.{payload}.") is None


def test_every_route_of_the_api_is_listed_here():
    """So that a new route can't be forgotten in the tests above."""
    import re

    routes = {
        (m, re.sub(r"\{\w+\}", "*", path)) for path, ways in app.openapi()["paths"].items() for m in map(str.upper, ways)
        if path.startswith("/api") and "/auth/" not in path
    }
    tested = {(m, p.replace("K-1.1", "*").replace("notices/1", "notices/*").replace("/1/approve", "/*/*").replace("/BCB/suspend", "/*/*"))
              for m, p in PRIVATE + ADMIN_ONLY}  # fmt: skip
    assert routes == tested


def test_wrong_passwords_are_refused_and_then_slowed_down(client):
    assert login(client, "nobody@city.test").status_code == 401
    assert [login(client, "boss@city.test", "no").status_code for _ in range(11)] == [401] * 10 + [429]


def test_signup_is_checked(client):
    good = {"name": "N", "email": "n@x.test", "password": PASSWORD, "bank_id": "NEON"}
    assert client.post("/api/auth/signup", json={**good, "bank_id": "NOPE"}).status_code == 422
    assert client.post("/api/auth/signup", json={**good, "password": "short"}).status_code == 422
    assert client.post("/api/auth/signup", json={**good, "role": "admin"}).json() == {"status": "pending"}
    assert client.post("/api/auth/signup", json={**good, "email": "N@X.test"}).status_code == 409


def test_a_pending_officer_sees_nothing(client, admin):
    body = {"name": "N", "email": "n@x.test", "password": PASSWORD, "bank_id": "NEON"}
    client.post("/api/auth/signup", json=body)
    assert login(client, "n@x.test").status_code == 403
    token = {"Authorization": f"Bearer {create_token(officer_id(client, admin, 'n@x.test'))}"}
    assert all(client.request(m, p, headers=token, json={"text": "t", "step_id": 1, "note": "n"}).status_code == 403 for m, p in PRIVATE)


@pytest.mark.parametrize("undo", ["officer", "bank"])
def test_a_suspension_works_at_once(client, admin, officer, undo):
    token = officer("NEON")
    assert client.get("/api/cases", headers=token).status_code == 200
    person = f"/api/admin/officers/{officer_id(client, admin, 'officer@neon.test')}"
    off, on = (f"{person}/suspend", f"{person}/approve") if undo == "officer" else ("/api/admin/banks/NEON/suspend", "/api/admin/banks/NEON/activate")
    client.post(off, headers=admin)
    assert all(client.request(m, p, headers=token, json={"text": "t", "step_id": 1, "note": "n"}).status_code == 403 for m, p in PRIVATE)
    assert login(client, "officer@neon.test").status_code == 403
    client.post(on, headers=admin)
    assert client.get("/api/cases", headers=token).status_code == 200


def test_an_officer_is_not_an_admin(client, officer):
    token = officer("BCB")
    assert all(client.request(m, p, headers=token).status_code == 403 for m, p in ADMIN_ONLY)


# ------------------------------------------------------------ what a bank sees


def test_an_officer_sees_only_cases_of_their_bank(client, admin, officer, world):
    def seen(token):
        return {c["case_id"] for c in client.get("/api/cases", headers=token).json()}

    assert seen(admin) == {world["theft"], world["question"]}
    # Written to, on the trail, and with our freeze
    assert [seen(officer(b)) for b in ("BCB", "NEON", "DOEL")] == [{world["theft"]}] * 3
    assert seen(officer("OHB")) == {world["question"]}
    sky = officer("SKY")
    assert seen(sky) == set()
    for token, case in [(sky, world["theft"]), (sky, world["question"]), (admin, "K-1.999"), (admin, "K-2.1"), (admin, "x")]:
        assert client.get(f"/api/cases/{case}", headers=token).status_code == 404
    note = {"step_id": 1, "note": "n"}
    assert client.post(f"/api/cases/{world['theft']}/corrections", headers=sky, json=note).status_code == 404


def test_other_banks_customers_stay_hidden(client, officer, world):
    answer = client.get(f"/api/cases/{world['theft']}", headers=officer("NEON"))
    case = answer.json()
    for secret in ("BC-1111", "DW-3333", "Amina", "Sultana", "Lipi", "Akter", "amar taka", "secret story", "earns", "honest", "41 Tk", "GD copy", "unclear origin"):
        assert secret not in answer.text, secret
    assert "Kamal Uddin" in case["bank_report"]
    assert [(t["from_account"], t["to_account"]) for t in case["money_trail"]] == [("BCB account 1", "NB-2222"), ("NB-2222", "DOEL account 1")]
    assert "Only Byte City Bank" in case["caller_message"]
    steps = {s["kind"]: s for s in case["steps"]}
    assert steps["freeze_rejected"]["result"] == "Rejected: EVIDENCE_MISSING"
    assert steps["verdict"]["evidence"] == ["NB-2222", "TX-1"]
    assert "transfer_seen" not in steps


def test_the_callers_bank_reads_its_customers_words(client, officer, world):
    answer = client.get(f"/api/cases/{world['theft']}", headers=officer("BCB"))
    assert "amar taka nai" in answer.text and "my secret story" in answer.text and "my GD copy" in answer.text and "Dear Amina" in answer.text
    assert "Kamal" not in answer.text and "NB-2222" not in answer.text


def test_the_admin_sees_everything(client, admin, world):
    case = client.get(f"/api/cases/{world['theft']}", headers=admin).json()
    assert case["cost_usd"] == 0.25 and case["banks"] == ["BCB", "DOEL", "NEON"] and len(case["steps"]) == 7
    assert "Lipi Akter" in case["bank_report"]


def test_the_list_hides_names_too(client, officer, world):
    assert [c["title"] for c in client.get("/api/cases", headers=officer("DOEL")).json()] == ["A customer of BCB lost 900 Tk from BCB account 1"]


def test_freezes_belong_to_one_bank(client, admin, officer, world):
    assert [f["freeze_id"] for f in client.get("/api/freezes", headers=admin).json()] == ["FZ-1"]
    assert [f["account_id"] for f in client.get("/api/freezes", headers=officer("DOEL")).json()] == ["DW-3333"]
    assert client.get("/api/freezes", headers=officer("BCB")).json() == []


def test_a_refused_request_is_listed_at_its_bank(client, officer, world):
    for account, key in (("DW-3333", "a"), ("NB-2222", "b")):
        store.create_action(
            run_instance_id=1, case_id=world["theft_row"], idempotency_key=key, type="REQUEST_FREEZE", action_id=f"A-{key}",
            body={"account_id": account, "amount": 5, "basis": "D"}, result={"status": "REJECTED", "reason": "OVER_LIMIT"},
        )  # fmt: skip
    shown = client.get("/api/freezes", headers=officer("NEON")).json()
    assert [(f["account_id"], f["status"], f["case_id"]) for f in shown] == [("NB-2222", "rejected", world["theft"])]


# ------------------------------------------------------------ corrections, notices, admin


def test_a_correction_reaches_the_agent(client, admin, officer, world):
    url = f"/api/cases/{world['theft']}"
    token = officer("NEON")
    step = next(s for s in client.get(url, headers=token).json()["steps"] if s["kind"] == "verdict")
    assert client.post(f"{url}/corrections", headers=token, json={"step_id": step["id"], "note": "Look at BC-1111 first"}).status_code == 201
    assert client.post(f"{url}/corrections", headers=token, json={"step_id": 999, "note": "n"}).status_code == 404
    shown = client.get(url, headers=token).json()["corrections"]
    assert [(c["officer"], c["note"], c["step_id"]) for c in shown] == [("Officer NEON", "Look at BCB account 1 first", step["id"])]
    [found] = store.corrections_for("THEFT_REPORT", ["NEON"])
    assert isinstance(found, Correction) and "Theft (95% sure)" in found.decision and found.bank_id == "NEON"


def test_notices_belong_to_one_bank(client, admin, officer):
    neon, doel = officer("NEON"), officer("DOEL")
    notice = client.post("/api/notices", headers=neon, json={"text": " We close at 2 PM. "}).json()
    assert notice["text"] == "We close at 2 PM." and notice["bank_id"] == "NEON"
    url = f"/api/notices/{notice['id']}"
    assert client.get("/api/notices", headers=doel).json() == []
    assert client.put(url, headers=doel, json={"text": "x"}).status_code == client.delete(url, headers=doel).status_code == 404
    assert client.put(url, headers=neon, json={"text": "We close at 3 PM."}).json()["text"] == "We close at 3 PM."
    assert client.get("/api/notices", headers=admin).status_code == 403
    client.delete(url, headers=neon)
    assert client.get("/api/notices", headers=neon).json() == []


def test_the_admin_panel(client, admin, world):
    banks = {b["bank_id"]: b for b in client.get("/api/admin/banks", headers=admin).json()}
    assert len(banks) == 5 and banks["BCB"]["connected"] and not banks["SKY"]["connected"]
    costs = client.get("/api/admin/costs", headers=admin).json()
    assert costs == {"total_usd": 0.25, "other_usd": 1.0, "cases": [{"case_id": world["theft"], "run_id": "R-1", "cost_usd": 0.25}]}
    with session_scope() as session:
        session.add(ApiCall(run_instance_id=1, method="POST", path="/v1/x", status=504, error="BANK_TIMEOUT", attempt=2, duration_ms=1))
    activity = client.get("/api/admin/activity", headers=admin).json()
    assert activity == sorted(activity, key=lambda a: a["time"], reverse=True)
    failed = [a["detail"] for a in activity if not a["ok"]]
    assert "POST /v1/x: 504 BANK_TIMEOUT, attempt 2" in failed and "Refused on DW-3333" in failed


def test_documents_can_be_read_again(client, admin):
    app.state.start_ingest = lambda: True
    answer = client.post("/api/admin/documents/ingest", headers=admin)
    assert (answer.status_code, answer.json()) == (202, {"status": "started"})


def test_a_bank_stays_in_a_case_once_it_is_involved(world):
    store.update_case(world["theft_row"], banks=["SKY"])
    assert store.get_case(world["theft_row"]).banks == ["BCB", "SKY"]


def test_the_pages_are_served_and_answers_hold_no_passwords(client, admin):
    assert "<title>" in client.get("/").text and client.get("/js/api.js").status_code == 200
    assert "hash" not in json.dumps(client.get("/api/admin/banks", headers=admin).json())
