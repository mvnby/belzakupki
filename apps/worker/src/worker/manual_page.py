"""Import operator-selected listings into the isolated HVAC market only."""
from datetime import datetime, timezone
import os
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from belzakupki_db.enums import MatchStatus
from belzakupki_db.integration_scope import market_profile_ids
from belzakupki_db.market_scope import OPEN_STATES
from belzakupki_db.models import SearchProfile, Tenant, Tender, TenderMatch, TenderSource
from worker.ingest import content_hash, extract_tender_region, matching_profiles
from worker.market_terms import climate_market
from worker.sources.base import extract_external_id, normalize_html_text, parse_deadline_string
from worker.sources.canonical import tender_canonical_url


_LIMITS = {"url": 1000, "title": 1000, "customer_name": 500, "deadline": 64, "status": 64}


def _scope(session: Session, source: str, preview: bool):
    try:
        tenant_id = int(os.getenv("INTEGRATION_TENANT_ID", ""))
        profile_id, = market_profile_ids()
    except ValueError as exc:
        raise RuntimeError("Expected one isolated market profile and tenant") from exc
    query = select(SearchProfile).join(Tenant).where(
        Tenant.id == tenant_id, Tenant.is_active.is_(True),
        SearchProfile.id == profile_id, SearchProfile.is_active.is_(True),
    )
    profile = session.scalar(query if preview else query.with_for_update(of=SearchProfile))
    origin = session.scalar(select(TenderSource).where(
        TenderSource.code == source, TenderSource.is_active.is_(True),
    ))
    if tenant_id <= 0 or not profile or not climate_market(profile) or not origin:
        raise RuntimeError("Expected an active HVAC market and source")
    return profile, origin


def _listing(origin: TenderSource, row: dict, now: datetime) -> Tender | None:
    if not isinstance(row, dict) or row.keys() != _LIMITS.keys():
        return None
    for key, limit in _LIMITS.items():
        value = row[key]
        if (not isinstance(value, str) or not value.strip() or len(value) > limit
                or re.search(r"[\x00\ud800-\udfff]", value)):
            return None
    url = row["url"]
    if url != tender_canonical_url(origin.code, url, {}) or len(url.rsplit("/", 1)[1]) > 128:
        return None
    data = {key: normalize_html_text(value) for key, value in row.items()}
    if data["status"].casefold() not in OPEN_STATES:
        return None
    if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}(?: \d{2}:\d{2}(?::\d{2})?)?", data["deadline"]):
        return None
    try:
        deadline = parse_deadline_string(data["deadline"])
    except OverflowError:
        return None
    if not deadline or deadline <= now:
        return None
    data.update(external_id=extract_external_id(url), manual_page=True, search_regions=["2"])
    return Tender(source_id=origin.id, external_id=data["external_id"], url=url, title=data["title"],
                  customer_name=data["customer_name"], status=data["status"], deadline_at=deadline,
                  raw_data=data, content_hash=content_hash(data), is_matched_checked=True)


def _saved_listing(saved: Tender, now: datetime) -> Tender | None:
    # Confirmation supplies search context only. Never replace saved fields or
    # let incoming text override a closed, expired or out-of-region listing.
    deadline = saved.deadline_at
    if deadline and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    if (saved.status.strip().casefold() not in OPEN_STATES or not deadline or deadline <= now
            or extract_tender_region(saved) not in (None, "2")):
        return None
    return Tender(title=saved.title, description=saved.description, customer_name=saved.customer_name,
                  raw_data={**(saved.raw_data or {}), "search_regions": ["2"]})


def import_page(session: Session, source: str, rows: list[dict], *, preview: bool) -> dict[str, int]:
    """The caller confirms Vitebsk region and owns the transaction."""
    if source not in ("goszakupki_by", "icetrade_by") or not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("Expected 1–100 listings from one supported source")
    now = datetime.now(timezone.utc)
    added = existing = 0
    with session.no_autoflush:
        profile, origin = _scope(session, source, preview)
        listings = {}
        for row in rows:
            tender = _listing(origin, row, now)
            if tender:
                listings.setdefault(tender.external_id, tender)
        query = select(Tender).where(Tender.source_id == origin.id, Tender.external_id.in_(listings.keys()))
        saved = {t.external_id: t for t in session.scalars(query if preview else query.with_for_update())}
        matched = set(session.scalars(select(TenderMatch.tender_id).where(
            TenderMatch.profile_id == profile.id, TenderMatch.tender_id.in_([t.id for t in saved.values()]),
        )))
        for key, listing in listings.items():
            card = saved.get(key)
            if card and card.url != listing.url:
                continue
            candidate = _saved_listing(card, now) if card else listing
            if candidate is None:
                continue
            if card and card.id in matched:
                existing += 1
                continue
            match = next(matching_profiles(candidate, [profile], market_scan=True), None)
            if not match:
                continue
            added += 1
            if preview:
                continue
            if not card:
                card = listing
                session.add(card)
                session.flush()
            _, result = match
            session.add(TenderMatch(tender_id=card.id, profile_id=profile.id, score=result.score,
                                    matched_keywords=result.matched_keywords, status=MatchStatus.NEW,
                                    reason=f"Ручной импорт, Витебская область подтверждена. {result.reason}"))
        if not preview:
            session.flush()
    return dict(received=len(rows), added=added, existing=existing, skipped=len(rows) - added - existing)
