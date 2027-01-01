"""Every table. City times are kept as the ISO text the city sent; real times are UTC."""
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------- runs and events


class RunInstance(Base):
    """One play of a problem. A new Test Runner restarts at R-1, so run_id alone is not unique."""

    __tablename__ = "run_instances"
    __table_args__ = (UniqueConstraint("env_label", "run_id", "seq"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    env_label: Mapped[str] = mapped_column(String(20))
    run_id: Mapped[str] = mapped_column(String(40))
    seq: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="JOINING")  # JOINING RUNNING ENDED ABANDONED
    starts_at: Mapped[str | None] = mapped_column(String(40))
    ends_at: Mapped[str | None] = mapped_column(String(40))
    seconds_per_minute: Mapped[int | None]
    last_n_processed: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _created()


class RunBank(Base):
    """A bank that sent a token in a run."""

    __tablename__ = "run_banks"

    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), primary_key=True)
    bank_id: Mapped[str] = mapped_column(ForeignKey("banks.id"), primary_key=True)
    connected: Mapped[bool] = mapped_column(Boolean, default=False)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Event(Base):
    """The raw event. Also the durable work queue: PENDING rows are what is left to do."""

    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("run_instance_id", "n"),
        Index("ix_events_work", "run_instance_id", "status", "n"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"))
    n: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    city_at: Mapped[str | None] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING DONE FAILED SKIPPED
    error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = _created()
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- bank documents


class DocumentFields:
    """What a library document and a document from a RULE_CHANGE have in common."""

    issuer: Mapped[str] = mapped_column(String(120))
    title: Mapped[str] = mapped_column(Text)
    issued: Mapped[str | None] = mapped_column(String(10))
    effective: Mapped[str] = mapped_column(String(10))
    replaces: Mapped[str | None] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text, default="")
    text_source: Mapped[str] = mapped_column(String(20))  # BODY PDF_TEXT OCR PENDING
    content_hash: Mapped[str] = mapped_column(String(64), index=True)


class Document(DocumentFields, Base):
    """A document of the library, the same in every run."""

    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    fetched_at: Mapped[datetime] = _created()


class RunDocument(DocumentFields, Base):
    """A document that a RULE_CHANGE brought in. It belongs to one run only."""

    __tablename__ = "run_documents"

    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    withdrawn_document_id: Mapped[str | None] = mapped_column(String(40))
    freezes_under_review: Mapped[list[str]] = mapped_column(JSON, default=list)
    city_at: Mapped[str | None] = mapped_column(String(40))


class Policy(Base):
    """What the LLM read out of one text. Keyed by content, so each text is paid for once."""

    __tablename__ = "policies"

    content_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    model: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = _created()


# ---------------------------------------------------------------- case records


class Case(Base):
    __tablename__ = "cases"
    __table_args__ = (UniqueConstraint("run_instance_id", "city_case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    city_case_id: Mapped[str | None] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str | None] = mapped_column(String(30))  # THEFT_REPORT RELEASE_REQUEST ...
    banks: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="OPEN")  # OPEN CLOSED
    outcome: Mapped[str | None] = mapped_column(String(30))
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    unsure: Mapped[bool] = mapped_column(Boolean, default=False)
    amount_reported: Mapped[int | None]
    amount_frozen: Mapped[int] = mapped_column(Integer, default=0)
    message_to_caller: Mapped[str | None] = mapped_column(Text)
    report_to_bank: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list[str]] = mapped_column(JSON, default=list)
    state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # the agent's memory, for restarts
    confidence: Mapped[float | None] = mapped_column(Float)
    language: Mapped[str | None] = mapped_column(String(20))
    money_trail: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=list)
    linked_case_ids: Mapped[list[int] | None] = mapped_column(JSON, default=list)  # same criminal account
    opened_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Step(Base):
    """One thing the system did or learned, and why. Without a case it belongs to the run."""

    __tablename__ = "steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), index=True)
    bank_id: Mapped[str | None] = mapped_column(ForeignKey("banks.id"))
    event_n: Mapped[int | None]
    city_at: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = _created()
    kind: Mapped[str] = mapped_column(String(40))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    summary: Mapped[str] = mapped_column(Text)
    request: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(Text)
    documents: Mapped[list[str]] = mapped_column(JSON, default=list)
    evidence: Mapped[list[str]] = mapped_column(JSON, default=list)
    uncertainty: Mapped[str | None] = mapped_column(Text)
    llm_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("run_instance_id", "message_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    message_id: Mapped[str] = mapped_column(String(40))
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), index=True)
    bank_id: Mapped[str] = mapped_column(ForeignKey("banks.id"))
    customer: Mapped[dict[str, Any]] = mapped_column(JSON)
    text: Mapped[str] = mapped_column(Text)
    transfer_ref: Mapped[str | None] = mapped_column(String(60))
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    intent: Mapped[str | None] = mapped_column(String(30))
    triage: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    file_text: Mapped[str | None] = mapped_column(Text)
    handled: Mapped[bool | None] = mapped_column(Boolean, default=False)  # answered, or in a case
    reply: Mapped[str | None] = mapped_column(Text)
    city_at: Mapped[str | None] = mapped_column(String(40))
    received_at: Mapped[datetime] = _created()


class Action(Base):
    """An action sent to the city. Saved before it is sent, so a crash can't lose or repeat it."""

    __tablename__ = "actions"
    __table_args__ = (UniqueConstraint("run_instance_id", "idempotency_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    type: Mapped[str] = mapped_column(String(30))
    body: Mapped[dict[str, Any]] = mapped_column(JSON)
    action_id: Mapped[str | None] = mapped_column(String(40), index=True)  # None: not known to have started
    ready_at: Mapped[str | None] = mapped_column(String(40))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    settled: Mapped[bool] = mapped_column(Boolean, default=False)  # the agent has acted on the result
    created_at: Mapped[datetime] = _created()


class Statement(Base):
    """What a caller said or sent when asked. A claim, not a fact."""

    __tablename__ = "statements"
    __table_args__ = (UniqueConstraint("run_instance_id", "message_id", "info"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    message_id: Mapped[str] = mapped_column(String(40))
    info: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20))  # AVAILABLE LATER NONE
    evidence_id: Mapped[str | None] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text, default="")
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    file_text: Mapped[str | None] = mapped_column(Text)


class Correction(Base):
    """An officer says that a decision was wrong, and why. Later similar cases are shown it."""

    __tablename__ = "corrections"

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"), index=True)
    bank_id: Mapped[str | None] = mapped_column(ForeignKey("banks.id"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    step_id: Mapped[int | None]  # the decision that was marked as wrong
    case_kind: Mapped[str] = mapped_column(String(30))
    situation: Mapped[str] = mapped_column(Text)  # what the case was about
    decision: Mapped[str] = mapped_column(Text)  # what the system decided
    correction: Mapped[str] = mapped_column(Text)  # what the officer says instead, and why
    created_at: Mapped[datetime] = _created()


class Freeze(Base):
    __tablename__ = "freezes"
    __table_args__ = (UniqueConstraint("run_instance_id", "freeze_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int] = mapped_column(ForeignKey("run_instances.id"), index=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), index=True)
    freeze_id: Mapped[str] = mapped_column(String(40))
    bank_id: Mapped[str] = mapped_column(ForeignKey("banks.id"))
    account_id: Mapped[str] = mapped_column(String(40))
    amount: Mapped[int]
    kind: Mapped[str | None] = mapped_column(String(20))  # TEMPORARY PERMANENT
    basis: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="STARTING")
    active_from: Mapped[str | None] = mapped_column(String(40))  # city time
    renewed_at: Mapped[str | None] = mapped_column(String(40))
    lapsed_at: Mapped[str | None] = mapped_column(String(40))
    expires_at: Mapped[str | None] = mapped_column(String(40))  # by its document; the city may end it earlier
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------- portal


class Bank(Base):
    __tablename__ = "banks"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active suspended


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(200), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))  # admin officer
    bank_id: Mapped[str | None] = mapped_column(ForeignKey("banks.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending approved suspended
    created_at: Mapped[datetime] = _created()


class Notice(Base):
    """A bank's own short notice. It helps to answer questions, and can never allow a freeze."""

    __tablename__ = "notices"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_id: Mapped[str] = mapped_column(ForeignKey("banks.id"), index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------- logs


class ApiCall(Base):
    """One request to Byte City and its answer, with phones, codes and tokens removed."""

    __tablename__ = "api_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int | None] = mapped_column(ForeignKey("run_instances.id"), index=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), index=True)
    method: Mapped[str] = mapped_column(String(10))
    path: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[int | None]  # None: no answer at all
    error: Mapped[str | None] = mapped_column(String(60))
    duration_ms: Mapped[int]
    request: Mapped[Any | None] = mapped_column(JSON)
    response: Mapped[Any | None] = mapped_column(JSON)
    at: Mapped[datetime] = _created()


class LlmCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_instance_id: Mapped[int | None] = mapped_column(ForeignKey("run_instances.id"), index=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(60))
    input_tokens: Mapped[int]
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int]
    cost_usd: Mapped[float] = mapped_column(Float)
    at: Mapped[datetime] = _created()
