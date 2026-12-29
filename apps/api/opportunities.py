"""Versioned, tenant-scoped current-state feed for independent consumers."""
import hashlib
import hmac
import os
import re
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from apps.api.auth import signing_secret
from apps.api.goszakupki_document_inventory import (
    MAX_DOCUMENT_NAME, MAX_DOCUMENT_URL, MAX_DOCUMENTS, MAX_LOTS, PublicInventory, refresh_inventory,
)
from belzakupki_db.integration_scope import isolated_market_profile_ids
from belzakupki_db.models import SearchProfile, Tender, TenderDocument, TenderMatch, Tenant, TenderSource
from belzakupki_db.session import get_session
from worker.gias_evidence import find_mirrors, from_mirror
from worker.sources.canonical import tender_canonical_url
from worker.source_guard import SourceBlocked, guard_for
from worker.document_cache import cached_chunks
from worker.document_transport import DocumentError, download_document, _provider_download_settings, _safe_source_url
from worker.sources.originals import BASE, GOS, GIAS, document_id as _document_id, original_url, verified_files
from redis.exceptions import RedisError

router = APIRouter(prefix="/api/v1", tags=["Integration API v1"])
security = HTTPBearer(auto_error=False)


class ProfileSummary(BaseModel):
    id: int
    name: str


class NativeTenderLot(BaseModel):
    number: str
    name: str
    quantity: str | None = None
    estimated_value: str | None = None
    status: str | None = None
    okrb: str | None = None
    delivery_place: str | None = None
    delivery_period: str | None = None


class TenderSummary(BaseModel):
    id: int
    source: str
    external_id: str
    title: str
    customer_name: str | None
    url: str
    canonical_url: str | None = None
    deadline_at: datetime | None
    published_at: datetime | None
    estimated_value: str | float | None
    contacts: Any = None
    lots: list[NativeTenderLot] = Field(default_factory=list)
    lot_inventory_complete: bool = False
    document_count: int | None = None
    document_inventory_complete: bool = False


class Opportunity(BaseModel):
    id: int
    updated_at: datetime
    profile: ProfileSummary
    score: float
    relevance_status: Literal["confirmed", "rules_only", "pending", "rejected"]
    eligible: bool
    tender: TenderSummary
    reason: str
    ai_analysis: dict[str, Any] | None


class OpportunityPage(BaseModel):
    items: list[Opportunity]
    next_cursor: str | None
    has_more: bool


class CustomerContact(BaseModel):
    name: str | None = None
    phone: str | None = None
    email: str | None = None


class TenderCustomer(BaseModel):
    name: str | None = None
    unp: str | None = None
    legal_address: str | None = None
    postal_address: str | None = None
    contacts: CustomerContact | None = None


class TenderDocumentLink(BaseModel):
    id: str
    name: str
    source_url: str
    extracted_text: str | None = None
    extracted_text_truncated: bool = False


class TenderDetail(BaseModel):
    source: str
    external_id: str
    source_url: str
    title: str
    description: str | None = None
    source_number: str | None = None
    procedure_type: str | None = None
    status: str | None = None
    published_at: datetime | None = None
    deadline_at: datetime | None = None
    estimated_value: str | float | None = None
    currency: str | None = None
    customer: TenderCustomer
    delivery_terms: str | None = None
    payment_terms: str | None = None
    lots: list[dict[str, Any]]
    lot_inventory_complete: bool | None = None
    objects: list[dict[str, Any]]
    documents: list[TenderDocumentLink]
    document_inventory_complete: bool
    documents_source_url: str | None = None


def integration_tenant(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: Session = Depends(get_session),
) -> int:
    expected = os.getenv("INTEGRATION_API_KEY", "")
    tenant_id = os.getenv("INTEGRATION_TENANT_ID", "")
    if len(expected) < 32 or not tenant_id.isdecimal() or int(tenant_id) <= 0:
        raise HTTPException(503, "Integration API is not configured")
    supplied = credentials.credentials if credentials else ""
    if not hmac.compare_digest(hashlib.sha256(supplied.encode()).digest(), hashlib.sha256(expected.encode()).digest()):
        raise HTTPException(401, "Invalid integration credentials", headers={"WWW-Authenticate": "Bearer"})
    tenant = session.get(Tenant, int(tenant_id))
    if tenant is None or not tenant.is_active:
        raise HTTPException(403, "Integration tenant is unavailable")
    return tenant.id


def integration_profile_ids() -> list[int]:
    allowed_profiles = os.getenv("INTEGRATION_PROFILE_IDS", "").strip()
    if not allowed_profiles:
        return []
    try:
        profile_ids = [int(value.strip()) for value in allowed_profiles.split(",")]
        if any(value <= 0 for value in profile_ids):
            raise ValueError()
        return profile_ids
    except ValueError:
        raise HTTPException(503, "Invalid integration profile configuration") from None


def cursor_after(cursor: str | None, tenant_id: int, *, audience: str = "opportunities-v1") -> int:
    return cursor_claims(cursor, tenant_id, audience=audience)["after_id"]


def cursor_claims(cursor: str | None, tenant_id: int, *, audience: str) -> dict:
    if not cursor:
        return {"after_id": 0}
    try:
        data = jwt.decode(cursor, signing_secret(), algorithms=["HS256"], audience=audience)
        if data["tenant_id"] != tenant_id or type(data["after_id"]) is not int or data["after_id"] < 0:
            raise ValueError("Invalid cursor scope")
        return data
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        raise HTTPException(400, "Invalid cursor") from None


def relevance_status(match: TenderMatch) -> str:
    if match.ai_relevance is False or match.status in {"rejected", "rejected_by_ai"}:
        return "rejected"
    if (match.ai_analysis or {}).get("bypassed"):
        return "rules_only"
    if match.ai_relevance is True:
        return "confirmed"
    return "pending"


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _nonempty_text(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _mapping_value(mapping: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = _nonempty_text(mapping.get(key))
        if value:
            return value
    return None


def _customer_details(tender: Tender) -> TenderCustomer:
    raw = tender.raw_data or {}
    provider_raw = raw.get("raw_data") if isinstance(raw.get("raw_data"), dict) else {}
    organization = next(
        (
            value for value in (
                provider_raw.get("organizator"), provider_raw.get("organizer"),
                raw.get("organizator"), raw.get("organizer"), raw.get("customer"),
            ) if isinstance(value, dict)
        ),
        {},
    )
    contact_data = raw.get("contacts")
    if not isinstance(contact_data, dict):
        contact_data = provider_raw.get("contactOrganizer")
    if not isinstance(contact_data, dict):
        contact_data = organization

    contacts = CustomerContact(
        name=_mapping_value(contact_data, "name", "fullName", "contact_name"),
        phone=_mapping_value(contact_data, "phone", "telephone", "contact_phone"),
        email=_mapping_value(contact_data, "email", "eMail", "contact_email"),
    )
    if not any((contacts.name, contacts.phone, contacts.email)):
        contacts = None

    address = _mapping_value(raw, "legal_address", "address", "location") or _mapping_value(
        organization, "legalAddress", "legal_address", "address", "location"
    )
    return TenderCustomer(
        name=tender.customer_name or _mapping_value(raw, "customer_name") or _mapping_value(organization, "name", "fullName"),
        unp=_mapping_value(raw, "unp", "UNP") or _mapping_value(
            organization, "unp", "UNP", "taxpayerNumber", "taxNumber"
        ),
        legal_address=address,
        postal_address=_mapping_value(raw, "postal_address", "mailing_address") or _mapping_value(
            organization, "postalAddress", "postal_address", "mailingAddress"
        ),
        contacts=contacts,
    )


EXTRACTED_DOCUMENT_TEXT_LIMIT = 120_000
_FEED_LOT_LIMIT = 20
_FEED_LOT_FIELD_LIMITS = {
    "number": 60, "name": 1000, "quantity": 100, "estimated_value": 100,
    "status": 80, "okrb": 40, "delivery_place": 700, "delivery_period": 100,
}


def _attachment_links(attachments, base_url: str) -> tuple[dict[str, tuple[str, str]], bool]:
    links: dict[str, tuple[str, str]] = {}
    complete = isinstance(attachments, (list, tuple)) and bool(attachments)
    if not complete:
        return links, False
    for attachment in attachments:
        if not isinstance(attachment, dict):
            complete = False
            continue
        source_url = _safe_source_url(attachment.get("url"), base_url)
        name = _mapping_value(attachment, "name", "file_name", "filename")
        if not source_url or not name:
            complete = False
            continue
        key = _document_id(name, source_url)
        if key in links:
            continue
        if len(name) > MAX_DOCUMENT_NAME or len(source_url) > MAX_DOCUMENT_URL:
            complete = False
            continue
        if len(links) == MAX_DOCUMENTS:
            complete = False
            break
        links[key] = (name, source_url)
    return links, complete


def _gos_files(key: str, attachments, complete: bool):
    """Check the exact procedure kind and id, including any related-page links."""
    links, valid = _attachment_links(attachments, BASE)
    path = key.replace("/view/", "/get-file/")
    for ident, (_, url) in list(links.items()):
        # Older publications serve unnumbered /get-file/<filename> links.
        if url.split("?", 1)[0] != path and not re.fullmatch(
            re.escape(BASE) + r"/get-file/[^/?#]+(?:\?[^#]*)?", url
        ):
            del links[ident]
            valid = False
    return links, complete and (valid or attachments in ([], ()))


def _gos_enabled(session: Session) -> bool:
    return session.scalar(select(TenderSource.is_active).where(TenderSource.code == GOS)) is not False


def _saved_documents(tender: Tender, gos_enabled: bool):
    """No page reads, document downloads or extracted text in the feed."""
    raw = tender.raw_data or {}
    attachments = raw.get("attachments")
    code = tender.source.code
    if code == GOS:
        key = original_url(GOS, tender.url, tender.external_id, raw)
        if not key:
            return {}, False, None
        # An empty array also occurs on search-only rows and failed page reads.
        checked = raw.get("original_inventory_complete", bool(attachments)) is True
        links, complete = _gos_files(key, attachments, checked)
        return links, complete, None

    links, complete = _attachment_links(attachments, tender.source.base_url)
    if code != GIAS or links or not gos_enabled:
        return links, complete, None
    key = original_url(GIAS, tender.url, tender.external_id, raw)
    if not key:
        return {}, False, None
    files = verified_files(key, attachments, raw["raw_data"].get("links"))
    links, valid = _attachment_links(files, BASE)
    return links, valid and raw.get("original_inventory_complete") is True, key


def _extend_inventory(saved, incoming, complete):
    # Keep existing name+URL identifiers stable when GIAS and the original
    # describe a file differently. A partial lookup must not erase old links.
    known = {url for _, url in saved.values()}
    current = {url for _, url in incoming.values()}
    for ident, pair in incoming.items():
        if pair[1] not in known:
            if len(saved) == MAX_DOCUMENTS:
                return False
            saved[ident] = pair
            known.add(pair[1])
    return complete and known == current


def _gias_evidence(tender: Tender, session: Session) -> tuple[dict[str, tuple[str, str]], list]:
    """Read only public file references from one current, unambiguous counterpart."""
    if tender.source.code != GOS or not tender.source.is_active or not tender.deadline_at:
        return {}, []
    key = original_url(GOS, tender.url, tender.external_id, tender.raw_data or {})
    if not key:
        return {}, []
    mirror_id = find_mirrors(session, [tender.id]).get(tender.id)
    mirror = session.get(Tender, mirror_id) if mirror_id else None
    if not mirror or not isinstance(mirror.raw_data, dict):
        return {}, []
    try:
        # The second value certifies lots only, never the document inventory.
        evidence, complete_lots = from_mirror(tender, mirror)
    except (AttributeError, TypeError, ValueError):
        # Malformed legacy JSON cannot supply evidence for another card.
        return {}, []
    if evidence is None:
        return {}, []
    raw = mirror.raw_data
    files = verified_files(key, raw.get("attachments"), raw["raw_data"].get("links"))
    return _attachment_links(files, BASE)[0], evidence["lots"] if complete_lots else []


def _document_links(
    tender: Tender, session: Session, *, include_text: bool = True, requested_id: str | None = None,
    mirror_links: dict[str, tuple[str, str]] | None = None,
) -> tuple[list[TenderDocumentLink], bool, str | None]:
    code = tender.source.code
    links, complete, origin = _saved_documents(tender, code != GIAS or _gos_enabled(session))
    stored = set(links) if include_text and not origin else set()
    key = origin
    if code == GOS and tender.source.is_active:
        key = original_url(GOS, tender.url, tender.external_id, tender.raw_data or {})
        if key and not complete and requested_id not in links:
            if mirror_links is None:
                mirror_links, _ = _gias_evidence(tender, session)
            _extend_inventory(links, mirror_links, False)
    if origin and not complete and requested_id not in links:
        # Only public file metadata crosses profiles. Never expose the mirror's
        # extracted text, identity as an authorized tender or customer details.
        mirror = session.scalar(select(Tender).join(TenderSource).where(
            TenderSource.code == GOS, TenderSource.is_active.is_(True),
            Tender.external_id == origin.rsplit("/", 1)[-1],
        ))
        if mirror and original_url(GOS, mirror.url, mirror.external_id, mirror.raw_data or {}) == origin:
            native, checked, _ = _saved_documents(mirror, True)
            complete = _extend_inventory(links, native, checked)
    provider = (tender.raw_data or {}).get("raw_data") or {}
    listed = mirror_links or (origin and verified_files(origin, provider.get("links")))
    if key and not complete and requested_id not in links and (requested_id is not None or not listed):
        live = refresh_inventory(key)
        if live is not None:
            current, checked = _gos_files(key, live.attachments, live.complete)
            complete = _extend_inventory(links, current, checked)
    extracted_by_name = {}
    if stored:
        extracted_by_name = {
            document.file_name: document.content
            for document in session.scalars(select(TenderDocument).where(TenderDocument.tender_id == tender.id))
        }
    documents = []
    for ident, (name, source_url) in links.items():
        extracted_text = extracted_by_name.get(name) if ident in stored else None
        documents.append(TenderDocumentLink(
            id=ident, name=name, source_url=source_url,
            extracted_text=extracted_text[:EXTRACTED_DOCUMENT_TEXT_LIMIT] if extracted_text else None,
            extracted_text_truncated=bool(extracted_text and len(extracted_text) > EXTRACTED_DOCUMENT_TEXT_LIMIT),
        ))
    # A pointer alone does not delegate any files. Older GIAS orders may
    # lack a verified canonical URL and must still open when the lookup fails.
    if origin and not documents:
        return [], False, None
    return documents, complete, origin


def _goszakupki_inventory(tender: Tender) -> PublicInventory | None:
    canonical = original_url(GOS, tender.url, tender.external_id, tender.raw_data or {})
    if canonical and tender.source.is_active:
        return refresh_inventory(canonical)
    return None


def _tender_lots(tender: Tender, *, allow_refresh: bool = True) -> tuple[list[dict[str, Any]], bool | None]:
    data = tender.raw_data or {}
    raw = data.get("lots")
    rows = [lot for lot in raw if isinstance(lot, dict)] if isinstance(raw, list) else []
    if tender.source.code != "goszakupki_by":
        return rows, None
    verified = [lot for lot in rows if _identified_lot(lot)]
    if data.get("lot_inventory_complete") is True and verified and len(verified) == len(raw):
        return verified[:MAX_LOTS], len(verified) <= MAX_LOTS
    live = _goszakupki_inventory(tender) if allow_refresh else None
    if live and live.lots:
        return list(live.lots), live.lots_complete
    return verified[:MAX_LOTS], False


def _identified_lot(lot: dict) -> bool:
    return bool(lot.get("name") and re.fullmatch(r"(?:Лот\s+)?[1-9]\d*", str(lot.get("number") or ""), re.I))


def _saved_lots_summary(tender: Tender, raw: dict) -> tuple[list[NativeTenderLot], bool]:
    rows = raw.get("lots")
    if (
        tender.source.code not in {"goszakupki_by", "gias_by"}
        or raw.get("lot_inventory_complete") is not True
        or not isinstance(rows, list)
    ):
        return [], False
    lots = []
    numbers = set()
    complete = len(rows) <= _FEED_LOT_LIMIT
    for row in rows[:_FEED_LOT_LIMIT]:
        if not isinstance(row, dict) or not _identified_lot(row) or not isinstance(row["name"], str):
            complete = False
            continue
        fields = {key: str(row[key]) for key in _FEED_LOT_FIELD_LIMITS if row.get(key)}
        if fields["number"] in numbers:
            complete = False
            continue
        numbers.add(fields["number"])
        complete = complete and all(len(value) <= _FEED_LOT_FIELD_LIMITS[key] for key, value in fields.items())
        lots.append(NativeTenderLot(**{key: value[:_FEED_LOT_FIELD_LIMITS[key]] for key, value in fields.items()}))
    return lots, bool(lots) and complete


def _download_document(source_code: str, source_url: str, source_base_url: str):
    try:
        yield from download_document(source_code, source_url, source_base_url,
                                     settings=_provider_download_settings(source_code))
    except DocumentError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def _scoped_tender(
    source_code: str,
    external_id: str,
    tenant_id: int,
    session: Session,
    *,
    profile_ids: list[int] | tuple[int, ...] | None = None,
) -> Tender:
    match_scope = select(TenderMatch.id).join(TenderMatch.profile).where(
        TenderMatch.tender_id == Tender.id,
        SearchProfile.tenant_id == tenant_id,
    ).correlate(Tender)
    if profile_ids is None:
        profile_ids = integration_profile_ids()
        match_scope = match_scope.where(TenderMatch.profile_id.not_in(isolated_market_profile_ids()))
    if profile_ids:
        match_scope = match_scope.where(TenderMatch.profile_id.in_(profile_ids))
    tender = session.scalar(
        select(Tender)
        .where(Tender.source.has(code=source_code), Tender.external_id == external_id, match_scope.exists())
        .options(joinedload(Tender.source))
    )
    if tender is None:
        raise HTTPException(404, "Tender is unavailable in this integration scope")
    return tender


@router.get(
    "/tenders/{source_code}/{external_id}",
    response_model=TenderDetail,
    operation_id="get_integration_tender_detail",
)
def tender_detail(
    source_code: str,
    external_id: str,
    tenant_id: int = Depends(integration_tenant),
    session: Session = Depends(get_session),
) -> TenderDetail:
    """Return collector-enriched fields for one tender visible to this consumer.

    Original document bytes remain on their public procurement source. Their
    safe HTTPS links and the collector's bounded extracted text are returned
    here; consumers can request each original through the scoped proxy below.
    """
    tender = _scoped_tender(source_code, external_id, tenant_id, session)
    return _tender_detail_response(tender, session)


def _tender_detail_response(tender: Tender, session: Session, *, include_customer: bool = True) -> TenderDetail:
    raw = tender.raw_data or {}
    mirror_links, mirror_lots = {}, []
    if tender.source.code == GOS and not _saved_documents(tender, True)[1]:
        mirror_links, mirror_lots = _gias_evidence(tender, session)
    documents, document_inventory_complete, origin = _document_links(
        tender, session, include_text=include_customer, mirror_links=mirror_links,
    )
    # A separate lot lookup must not reopen the page just avoided for files.
    if mirror_lots:
        lots, lot_inventory_complete = mirror_lots[:MAX_LOTS], len(mirror_lots) <= MAX_LOTS
    else:
        lots, lot_inventory_complete = _tender_lots(tender, allow_refresh=not mirror_links)
    return TenderDetail(
        source=tender.source.code,
        external_id=tender.external_id or "",
        source_url=tender.url,
        title=tender.title,
        description=tender.description,
        source_number=_mapping_value(raw, "source_number"),
        procedure_type=_mapping_value(raw, "procedure_type"),
        status=tender.status,
        published_at=utc(tender.published_at) if tender.published_at else None,
        deadline_at=utc(tender.deadline_at) if tender.deadline_at else None,
        estimated_value=raw.get("estimated_value"),
        currency=_mapping_value(raw, "currency"),
        customer=_customer_details(tender) if include_customer else TenderCustomer(),
        delivery_terms=_mapping_value(raw, "delivery_terms"),
        payment_terms=_mapping_value(raw, "payment_terms"),
        lots=lots, lot_inventory_complete=lot_inventory_complete,
        objects=raw.get("objects") if include_customer and isinstance(raw.get("objects"), list) else lots,
        documents=documents, documents_source_url=origin,
        document_inventory_complete=document_inventory_complete,
    )


@router.get(
    "/tenders/{source_code}/{external_id}/documents/{document_id}",
    operation_id="download_integration_tender_document",
)
def tender_document(
    source_code: str,
    external_id: str,
    document_id: str,
    tenant_id: int = Depends(integration_tenant),
    session: Session = Depends(get_session),
) -> StreamingResponse:
    """Proxy one original attachment without exposing arbitrary outbound URLs."""
    tender = _scoped_tender(source_code, external_id, tenant_id, session)
    return _tender_document_response(tender, document_id, session)


def _tender_document_response(tender: Tender, document_id: str, session: Session) -> StreamingResponse:
    documents, _, key = _document_links(tender, session, include_text=False, requested_id=document_id)
    source, base = tender.source.code, tender.source.base_url
    if key:
        source, base = GOS, BASE
    elif source == GIAS:
        key = tender.url
    elif source == GOS and getattr(tender, "url", None):
        key = original_url(GOS, tender.url, tender.external_id, tender.raw_data or {})
    document = next((item for item in documents if item.id == document_id), None)
    if document is None:
        raise HTTPException(404, "Tender document is unavailable in this integration scope")
    return _stream_document(source, base, key, document_id, document.name, document.source_url)


def _stream_document(source: str, base: str, key: str | None, document_id: str, name: str, url: str) -> StreamingResponse:
    """Only call after checking membership in the caller's authorized inventory."""
    safe_name = name.replace('"', "'").replace("\n", " ").replace("\r", " ")
    disposition = f'filename="{safe_name}"' if safe_name.isascii() else f"filename*=UTF-8''{quote(safe_name, safe='')}"
    # Check before response headers are sent so a challenge never becomes
    # a successful document download. At most one bounded chunk is buffered.
    stream = cached_chunks(key, document_id) if key else None
    if stream is None:
        stream = _download_document(source, url, base)
    try:
        first = next(stream, b"")
    except (SourceBlocked, RedisError):
        raise HTTPException(503, "Document source is temporarily unavailable") from None
    except httpx.HTTPError:
        raise HTTPException(502, "Document source did not respond") from None

    def chunks():
        yield first
        yield from stream

    return StreamingResponse(
        chunks(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; {disposition}"},
    )


@router.get("/opportunities", response_model=OpportunityPage, operation_id="list_integration_opportunities")
def opportunities(
    cursor: str | None = Query(None, max_length=2048),
    limit: int = Query(100, ge=1, le=100),
    tenant_id: int = Depends(integration_tenant),
    session: Session = Depends(get_session),
) -> OpportunityPage:
    """Reconcile current matches in ID order; after the terminal page restart at null.

    This is a current-state feed, not an append-only event log. Repeated scans
    deliberately include unchanged rows and capture updates to older tenders.
    Consumers retain native identity and may additionally deduplicate validated
    canonical references within their destination tenant.
    """
    after_id = cursor_after(cursor, tenant_id)
    allowed_profiles = os.getenv("INTEGRATION_PROFILE_IDS", "").strip()
    profile_ids = []
    if allowed_profiles:
        try:
            profile_ids = [int(value.strip()) for value in allowed_profiles.split(",")]
            if any(value <= 0 for value in profile_ids):
                raise ValueError()
        except ValueError:
            raise HTTPException(503, "Invalid integration profile configuration") from None
    stmt = select(TenderMatch).join(TenderMatch.profile)
    if profile_ids:
        stmt = stmt.where(TenderMatch.profile_id.in_(profile_ids))
    stmt = stmt.where(TenderMatch.profile_id.not_in(isolated_market_profile_ids()))
    rows = list(session.scalars(
        stmt
        .where(SearchProfile.tenant_id == tenant_id, TenderMatch.id > after_id)
        .options(joinedload(TenderMatch.profile), joinedload(TenderMatch.tender).joinedload(Tender.source))
        .order_by(TenderMatch.id).limit(limit + 1)
    ))
    more = len(rows) > limit
    rows = rows[:limit]
    now = datetime.now(timezone.utc)
    items = []
    gos_enabled = not any(m.tender.source.code == GIAS for m in rows) or _gos_enabled(session)
    for match in rows:
        tender = match.tender
        raw = tender.raw_data or {}
        status = relevance_status(match)
        lots, lot_inventory_complete = _saved_lots_summary(tender, raw)
        links, docs_complete, _ = _saved_documents(tender, gos_enabled)
        items.append(Opportunity(
            id=match.id, updated_at=max(utc(match.updated_at), utc(tender.updated_at), utc(match.profile.updated_at)),
            profile=ProfileSummary(id=match.profile.id, name=match.profile.name),
            score=float(match.score), relevance_status=status,
            eligible=bool(match.profile.is_active and tender.source.is_active and tender.external_id
                and status in {"confirmed", "rules_only"}
                and match.status not in {"expired", "lost", "won"}
                and tender.status in {"posted", "active", "open", "Подача предложений", "Подача документов/сведений", "Подача предложений / документов"}
                and (tender.deadline_at is None or utc(tender.deadline_at) > now)),
            tender=TenderSummary(
                id=tender.id, source=tender.source.code, external_id=tender.external_id or "",
                title=tender.title, customer_name=tender.customer_name, url=tender.url,
                canonical_url=tender_canonical_url(tender.source.code, tender.url, raw),
                deadline_at=utc(tender.deadline_at) if tender.deadline_at else None,
                published_at=utc(tender.published_at) if tender.published_at else None,
                estimated_value=raw.get("estimated_value"), contacts=raw.get("contacts"),
                lots=lots, lot_inventory_complete=lot_inventory_complete,
                document_count=len(links) if links or docs_complete else None,
                document_inventory_complete=docs_complete,
            ), reason=match.reason or "", ai_analysis=match.ai_analysis,
        ))
    next_cursor = jwt.encode(
        {"aud": "opportunities-v1", "tenant_id": tenant_id, "after_id": rows[-1].id},
        signing_secret(), algorithm="HS256",
    ) if more else None
    return OpportunityPage(items=items, next_cursor=next_cursor, has_more=more)
