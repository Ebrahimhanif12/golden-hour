"""The bank documents: fetch them, read them once, and say which rules are in force.

    python -m app.documents ingest     fetch and read everything that is new
    python -m app.documents rules      show the freeze rules in force
    python -m app.documents show ID    show one document and its record
"""
import asyncio
import hashlib
import io
import json
import logging
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import pymupdf
import pypdf
from sqlalchemy import select

from app.city_client import CityClient, RunRef
from app.config import CITY_OFFICE, OFFICIAL_ISSUERS, settings
from app.db import init_db, session_scope
from app.llm import Llm, LlmUnavailable
from app.models import Document, Policy, RunDocument
from app.policy import SCHEMA_VERSION, SYSTEM_PROMPT, PolicyExtraction, drop_false_limits, find_problems

log = logging.getLogger("documents")

MIN_CHARS_PER_PAGE = 40  # below this, a page is a scan
OCR_DPI = 170
PARALLEL_EXTRACTIONS = 12
TEXT_PENDING = "PENDING"  # a scan that no model has read yet

AnyDocument = Document | RunDocument
_reading: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # one reader for each text


# ---------------------------------------------------------------- reading PDFs


async def read_pdf(
    pdf: bytes, llm: Llm, *, run_instance_id: int | None = None, case_id: int | None = None
) -> tuple[str, str]:
    """The text and where it came from. Only pages without a text layer cost an LLM call."""
    pages = await asyncio.to_thread(_text_layer, pdf)
    scanned = [i for i, text in enumerate(pages) if len(text.strip()) < MIN_CHARS_PER_PAGE]
    for index in scanned:
        png = await asyncio.to_thread(_render_page, pdf, index)
        pages[index] = await llm.read_page(png, run_instance_id=run_instance_id, case_id=case_id)
    return "\n\n".join(pages), "OCR" if scanned else "PDF_TEXT"


def _text_layer(pdf: bytes) -> list[str]:
    return [page.extract_text() or "" for page in pypdf.PdfReader(io.BytesIO(pdf)).pages]


def _render_page(pdf: bytes, index: int) -> bytes:
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        return document[index].get_pixmap(dpi=OCR_DPI).tobytes("png")


# ---------------------------------------------------------------- ingest


async def ingest(city: CityClient, llm: Llm) -> dict[str, Any]:
    """Fetches the library and reads what is new. Running it again costs nothing."""
    listed = await city.list_documents()
    # One at a time: PDFs share the city's limit of 10 requests a second.
    for item in listed:
        try:
            await _save_library_document(item, city, llm)
        except LlmUnavailable:
            log.warning("%s is a scan, and can't be read without a working OPENAI_API_KEY", item["id"])
        except Exception:
            log.exception("could not read %s", item["id"])
    failed = await _extract_missing_policies(llm)
    report = {"documents": len(listed), "unread": await asyncio.to_thread(_unread_count), "failed": failed}
    log.info("ingest finished: %s", report)
    return report


async def _save_library_document(item: dict[str, Any], city: CityClient, llm: Llm) -> None:
    known = await asyncio.to_thread(_get_library_document, item["id"])
    if known and known.text_source != TEXT_PENDING and (item["body"] is None or known.text == item["body"]):
        return
    if item["attachment"]:
        # Saved first as unread, so that a scan that fails is still listed.
        await asyncio.to_thread(_store_document, Document(id=item["id"], **_fields(item, "", TEXT_PENDING)))
    text, source = await _document_text(item, city, llm)
    await asyncio.to_thread(_store_document, Document(id=item["id"], **_fields(item, text, source)))


async def _document_text(
    item: dict[str, Any], city: CityClient, llm: Llm, run: RunRef | None = None
) -> tuple[str, str]:
    if item["body"] is not None:
        return item["body"], "BODY"
    pdf = await city.download(item["attachment"]["url"], run=run)
    return await read_pdf(pdf, llm, run_instance_id=run.instance_id if run else None)


def _fields(item: dict[str, Any], text: str, source: str) -> dict[str, Any]:
    identity = json.dumps([item["id"], item["issuer"], item["title"], text], ensure_ascii=False)
    return {
        "issuer": item["issuer"],
        "title": item["title"],
        "issued": item["issued"],
        "effective": item["effective"],
        "replaces": item["replaces"],
        "text": text,
        "text_source": source,
        "content_hash": hashlib.sha256(identity.encode()).hexdigest(),
    }


def _get_library_document(document_id: str) -> Document | None:
    with session_scope() as session:
        return session.get(Document, document_id)


def _store_document(document: AnyDocument) -> None:
    with session_scope() as session:
        session.merge(document)


def _unread_count() -> int:
    with session_scope() as session:
        hashes = set(session.scalars(select(Document.content_hash)))
        read = set(session.scalars(select(Policy.content_hash).where(Policy.schema_version == SCHEMA_VERSION)))
        return len(hashes - read)


# ---------------------------------------------------------------- extraction


async def _extract_missing_policies(llm: Llm) -> list[str]:
    """Reads every document without a record. Returns the ids that failed."""
    documents = await asyncio.to_thread(_documents_without_policy)
    if not documents:
        return []
    log.info("reading %d documents with %s", len(documents), settings.model_fast)
    slots = asyncio.Semaphore(PARALLEL_EXTRACTIONS)
    failed: list[str] = []
    key_refused = asyncio.Event()

    async def read(document: Document) -> None:
        async with slots:
            if key_refused.is_set():
                return
            try:
                await ensure_policy(document, document.id, llm)
            except LlmUnavailable as error:
                if not key_refused.is_set():
                    log.error("%s: no bank rules can be read until it works", error)
                key_refused.set()
            except Exception:
                log.exception("could not extract the rules of %s", document.id)
                failed.append(document.id)

    await asyncio.gather(*(read(document) for document in documents))
    return sorted(failed)


def _documents_without_policy() -> Sequence[Document]:
    with session_scope() as session:
        read = select(Policy.content_hash).where(Policy.schema_version == SCHEMA_VERSION)
        return session.scalars(
            select(Document).where(Document.text_source != TEXT_PENDING, Document.content_hash.not_in(read))
        ).all()


async def ensure_policy(
    document: AnyDocument, document_id: str, llm: Llm, run_instance_id: int | None = None
) -> PolicyExtraction:
    """The record of a document, from the cache if the same text was read before."""
    async with _reading[document.content_hash]:
        return await _read_policy(document, document_id, llm, run_instance_id)


async def _read_policy(
    document: AnyDocument, document_id: str, llm: Llm, run_instance_id: int | None
) -> PolicyExtraction:
    cached = await asyncio.to_thread(_cached_policy, document.content_hash)
    if cached is not None:
        return cached
    question = (
        f"Document id: {document_id}\nIssuer: {document.issuer}\nTitle: {document.title}\n"
        f"In force from: {document.effective}\nReplaces: {document.replaces or 'nothing listed'}\n\n"
        f"<document>\n{document.text}\n</document>"
    )

    async def read(model: str, text: str) -> PolicyExtraction:
        return await llm.structured(
            PolicyExtraction, system=SYSTEM_PROMPT, user=text, model=model, purpose="policy_extraction",
            run_instance_id=run_instance_id, hurry=False,  # a long answer is normal here
        )  # fmt: skip

    # The cheap model sorts out the many documents that have nothing to do with fraud. A wrong freeze rule
    # costs real money, so the few that matter are read by the better model.
    model = settings.model_fast
    extraction = await read(model, question)
    if extraction.relevance == "FRAUD_RULE" or extraction.freeze_rules or extraction.channel_rule:
        model = settings.model_smart
        extraction = await read(model, question)
        if problems := find_problems(extraction, document.text):
            log.info("%s is read again: %s", document_id, "; ".join(problems))
            hint = "\n\nAn earlier reading had these problems. Read again carefully:\n- " + "\n- ".join(problems)
            extraction = await read(model, question + hint)
    drop_false_limits(extraction)
    warnings = find_problems(extraction, document.text)
    if warnings:
        log.warning("%s: %s", document_id, "; ".join(warnings))
    policy = Policy(
        content_hash=document.content_hash,
        schema_version=SCHEMA_VERSION,
        data=extraction.model_dump(),
        warnings=warnings,
        model=model,
    )
    await asyncio.to_thread(_store_policy, policy)
    log.info("read %s: %s, %d freeze rule(s)", document_id, extraction.relevance, len(extraction.freeze_rules))
    return extraction


def _cached_policy(content_hash: str) -> PolicyExtraction | None:
    with session_scope() as session:
        policy = session.get(Policy, (content_hash, SCHEMA_VERSION))
        return PolicyExtraction.model_validate(policy.data) if policy else None


def _store_policy(policy: Policy) -> None:
    with session_scope() as session:
        session.merge(policy)


# ---------------------------------------------------------------- rule changes


def store_rule_change(event: dict[str, Any], run_instance_id: int) -> None:
    """Withdraws the old document in this run at once, before anyone has read the new one."""
    with session_scope() as session:
        if session.get(RunDocument, (run_instance_id, event["document"]["id"])) is None:
            session.add(_run_document(event, run_instance_id, "", TEXT_PENDING))


async def read_rule_change(event: dict[str, Any], run: RunRef, city: CityClient, llm: Llm) -> None:
    """Reads the new document. Safe to call again, and free if the same text was read before."""
    text, source = await _document_text(event["document"], city, llm, run=run)
    document = _run_document(event, run.instance_id, text, source)
    await asyncio.to_thread(_store_document, document)
    await ensure_policy(document, event["document"]["id"], llm, run.instance_id)


def _run_document(event: dict[str, Any], run_instance_id: int, text: str, source: str) -> RunDocument:
    return RunDocument(
        run_instance_id=run_instance_id,
        document_id=event["document"]["id"],
        withdrawn_document_id=event["withdrawn"],
        freezes_under_review=event["freezes_under_review"],
        city_at=event["at"],
        **_fields(event["document"], text, source),
    )


# ---------------------------------------------------------------- what is in force


@dataclass(frozen=True)
class InForce:
    """A document that counts, with only the parts of it that still count."""

    document_id: str
    issuer: str
    title: str
    effective: str
    text: str
    policy: PolicyExtraction | None  # None: not read yet
    warnings: list[str]
    from_rule_change: bool


def documents_in_force(on: date, run_instance_id: int | None = None) -> list[InForce]:
    """The documents that count on a city date, following City Notice 1. Newest first.

    Left out: issuers without authority, documents not yet effective, replaced ones, and ones that
    this run withdrew. If a later document replaces another one's freeze rules in its text, those
    rules are dropped and the rest of the older document stays.
    """
    with session_scope() as session:
        documents: dict[str, AnyDocument] = {d.id: d for d in session.scalars(select(Document))}
        withdrawn: set[str] = set()
        if run_instance_id is not None:
            changes = session.scalars(
                select(RunDocument).where(RunDocument.run_instance_id == run_instance_id)
            ).all()
            withdrawn = {c.withdrawn_document_id for c in changes if c.withdrawn_document_id}
            documents |= {c.document_id: c for c in changes}
        records = {
            p.content_hash: p for p in session.scalars(select(Policy).where(Policy.schema_version == SCHEMA_VERSION))
        }

    official = {
        document_id: d
        for document_id, d in documents.items()
        if d.issuer in OFFICIAL_ISSUERS
        # A rule change is in force when the city says so, whatever its date.
        and (isinstance(d, RunDocument) or date.fromisoformat(d.effective) <= on)
    }
    # A bank can replace its own documents, never another bank's.
    replaced = {
        d.replaces for d in official.values() if d.replaces in official and official[d.replaces].issuer == d.issuer
    }
    current = {i: d for i, d in official.items() if i not in replaced | withdrawn}

    policies = {
        i: PolicyExtraction.model_validate(records[d.content_hash].data)
        for i, d in current.items()
        if d.content_hash in records
    }
    _apply_amendments(current, policies)
    result = [
        InForce(
            document_id=i,
            issuer=d.issuer,
            title=d.title,
            effective=d.effective,
            text=d.text,
            policy=policies.get(i),
            warnings=records[d.content_hash].warnings if d.content_hash in records else [],
            from_rule_change=isinstance(d, RunDocument),
        )
        for i, d in current.items()
    ]
    return sorted(result, key=lambda d: d.effective, reverse=True)


def _apply_amendments(current: dict[str, AnyDocument], policies: dict[str, PolicyExtraction]) -> None:
    for document_id, policy in policies.items():
        for amendment in policy.amends:
            target = amendment.document_id
            if target not in policies or target == document_id:
                continue
            newer, older = current[document_id], current[target]
            if newer.issuer != older.issuer or newer.effective < older.effective:
                continue
            if amendment.replaces_freeze_rules:
                policies[target].freeze_rules.clear()
                policies[target].allows_freezes = False
            if amendment.replaces_release_rules:
                policies[target].release_rule = None


# ---------------------------------------------------------------- command line


async def _ingest_command() -> int:
    city, llm = CityClient(), Llm()
    try:
        report = await ingest(city, llm)
    finally:
        await city.close()
        await llm.close()
    print(json.dumps(report))
    return 0 if not report["failed"] and not report["unread"] else 1


def _rules_command() -> int:
    for document in documents_in_force(date.today()):
        if document.policy is None:
            print(f"{document.document_id}: NOT READ YET")
            continue
        policy = document.policy
        if document.issuer != CITY_OFFICE and (policy.freeze_rules or policy.release_rule or policy.channel_rule):
            record = policy.model_dump(include={"freeze_rules", "release_rule", "channel_rule", "amends"})
            print(f"\n== {document.document_id} ({document.issuer}, from {document.effective}) {document.title}")
            print(json.dumps(record, ensure_ascii=False, indent=2))
            for warning in document.warnings:
                print("WARNING:", warning)
    return 0


def _show_command(document_id: str) -> int:
    document = _get_library_document(document_id)
    if document is None:
        print(f"no document {document_id}")
        return 1
    policy = _cached_policy(document.content_hash)
    print(f"{document_id} [{document.text_source}] {document.title}\n\n{document.text}\n")
    print(policy.model_dump_json(indent=2) if policy else "NOT READ YET")
    return 0


def main(arguments: list[str]) -> int:
    from app.logs import setup_logging

    setup_logging()
    init_db()
    match arguments:
        case ["ingest"]:
            return asyncio.run(_ingest_command())
        case ["rules"]:
            return _rules_command()
        case ["show", document_id]:
            return _show_command(document_id)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
