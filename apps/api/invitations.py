"""Opt-in lookup of one public Goszakupki invitation, independent of match feeds."""
import os
import re
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.goszakupki_document_inventory import refresh_inventory
from apps.api.opportunities import _gos_files, _stream_document, integration_tenant, utc
from belzakupki_db.models import Tender, TenderSource
from belzakupki_db.session import get_session
from worker.sources.canonical import GOSZAKUPKI_KINDS, normalize_procurement_url
from worker.sources.originals import BASE, GOS, original_url, verified_files


class InvitationDocument(BaseModel):
    id: str
    name: str
    source_url: str


class InvitationTender(BaseModel):
    source: Literal["goszakupki_by"]
    external_id: str
    source_url: str
    title: str | None
    deadline_at: datetime | None
    documents: list[InvitationDocument]
    document_inventory_complete: bool


def _enabled(request: Request, tenant_id: int = Depends(integration_tenant)) -> None:
    if os.getenv("INTEGRATION_INVITATIONS_ENABLED", "").strip().lower() != "true":
        raise HTTPException(403, "Invitation lookup is disabled")
    if len(request.query_params.getlist("kind")) > 1 or set(request.query_params) - {"kind"}:
        raise HTTPException(422, "Only one optional procedure kind is supported")


router = APIRouter(
    prefix=f"/api/v1/invitations/tenders/{GOS}", tags=["Integration API v1"],
    dependencies=[Depends(_enabled)],
)
ExternalId = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,17}$")]
Kind = Annotated[str | None, Query(pattern=f"^({GOSZAKUPKI_KINDS})$")]


def _indexed_url(tender: Tender, external_id: str) -> str:
    raw = tender.raw_data or {}
    if not isinstance(raw, dict):
        raise HTTPException(409, "Invalid native publication")
    key = original_url(GOS, tender.url, external_id, raw)
    if not key or any(
        raw.get(field) and normalize_procurement_url(raw[field]) != key
        for field in ("canonical_reference_verified", "canonical_url", "url")
    ):
        raise HTTPException(409, "Conflicting native publication reference")
    number = raw.get("source_number")
    if number is not None and str(number).strip():
        match = re.fullmatch(r"(?:auc)?0*([1-9][0-9]{0,17})", str(number).strip(), re.IGNORECASE | re.ASCII)
        if not match or match[1] != external_id:
            raise HTTPException(409, "Conflicting native publication number")
    return key


def _lookup(session: Session, external_id: str, kind: str | None) -> InvitationTender:
    source_id = session.scalar(select(TenderSource.id).where(TenderSource.code == GOS, TenderSource.is_active.is_(True)))
    if source_id is None:
        raise HTTPException(404, "Goszakupki is unavailable")
    # Unique native (source_id, external_id). Never infer a kind from another
    # source, matches, title search, or probes of different procedure routes.
    tender = session.scalar(select(Tender).where(Tender.source_id == source_id, Tender.external_id == external_id))
    requested = f"{BASE}/{kind}/view/{external_id}" if kind else None
    if tender:
        key = _indexed_url(tender, external_id)
        if requested and requested != key:
            raise HTTPException(409, "Conflicting procedure kind")
    elif requested:
        key = requested
    else:
        raise HTTPException(404, "No native publication found. Supply the exact procedure link")

    live = refresh_inventory(key)
    if live is None:
        raise HTTPException(503, "Publication is temporarily unavailable")
    if live.page_matches is False:
        raise HTTPException(409, "Conflicting publication page")
    files = verified_files(key, list(live.attachments))
    links, complete = _gos_files(key, files, live.complete and len(files) == len(live.attachments))
    if not tender and not live.page_matches and not links:
        raise HTTPException(404, "Exact publication could not be verified")
    return InvitationTender(
        source=GOS, external_id=external_id, source_url=key, title=tender.title if tender else live.title,
        deadline_at=utc(tender.deadline_at) if tender and tender.deadline_at else None,
        documents=[InvitationDocument(id=ident, name=name, source_url=url) for ident, (name, url) in links.items()],
        document_inventory_complete=complete,
    )


@router.get("/{external_id}", operation_id="get_goszakupki_invitation")
def invitation(external_id: ExternalId, kind: Kind = None, session: Session = Depends(get_session)) -> InvitationTender:
    return _lookup(session, external_id, kind)


@router.get("/{external_id}/documents/{document_id}", operation_id="download_goszakupki_invitation_document")
def invitation_document(
    external_id: ExternalId,
    document_id: Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")],
    kind: Kind = None,
    session: Session = Depends(get_session),
) -> StreamingResponse:
    detail = _lookup(session, external_id, kind)
    for document in detail.documents:
        if document.id == document_id:
            return _stream_document(GOS, BASE, detail.source_url, document.id, document.name, document.source_url)
    raise HTTPException(404, "Document not found in the current publication")
