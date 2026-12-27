"""Review missing open HVAC matches from local listings. Default to read-only."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from belzakupki_db.enums import MatchStatus
from belzakupki_db.market_scope import PUBLIC_SOURCES, active_market_condition
from belzakupki_db.models import SearchProfile, Tender, TenderMatch, TenderSource
from belzakupki_db.session import SessionLocal
from worker.ingest import matching_profiles
from worker.market_terms import climate_market


def _missing(profile_id: int):
    existing = select(TenderMatch.id).where(
        TenderMatch.profile_id == profile_id, TenderMatch.tender_id == Tender.id,
    ).exists()
    return select(Tender, TenderSource.code).join(TenderSource).where(
        TenderSource.code.in_(PUBLIC_SOURCES), active_market_condition(datetime.now(timezone.utc)),
        Tender.external_id.is_not(None), Tender.external_id != "", ~existing,
    ).order_by(Tender.id)


def _candidate(tender, source, profile):
    for _, result in matching_profiles(tender, [profile], market_scan=True):
        return dict(id=tender.id, source=source, external_id=tender.external_id, title=tender.title,
                    deadline=tender.deadline_at, updated=tender.updated_at,
                    keywords=result.matched_keywords, score=result.score, reason=result.reason)
    return None


def review(session: Session, tenant_id: int, profile_id: int, apply_digest: str | None = None):
    query = select(SearchProfile).where(
        SearchProfile.id == profile_id, SearchProfile.tenant_id == tenant_id, SearchProfile.is_active.is_(True),
    )
    if apply_digest is not None:
        query = query.with_for_update()
    profile = session.scalar(query)
    if not profile or not climate_market(profile):
        raise ValueError("Expected an active isolated nationwide HVAC profile for this tenant")
    checked = 0
    candidates = []
    for tender, source in session.execute(_missing(profile_id).execution_options(yield_per=100)):
        checked += 1
        candidate = _candidate(tender, source, profile)
        if candidate:
            candidates.append(candidate)
    payload = json.dumps([tenant_id, profile_id, candidates], default=str, sort_keys=True)
    digest = sha256(payload.encode()).hexdigest()
    inserted = 0
    if apply_digest is not None:
        if apply_digest != digest:
            raise ValueError("Candidates changed. Review a new report first.")
        ids = [row["id"] for row in candidates]
        locked = _missing(profile_id).where(Tender.id.in_(ids)).with_for_update().execution_options(
            populate_existing=True)
        if [_candidate(t, code, profile) for t, code in session.execute(locked)] != candidates:
            raise ValueError("Candidates changed during review")
        # A concurrent insert fails the unique constraint and rolls back this entire batch.
        for row in candidates:
            session.add(TenderMatch(tender_id=row["id"], profile_id=profile_id, score=row["score"],
                                    matched_keywords=row["keywords"], reason=row["reason"], status=MatchStatus.NEW))
        session.flush()
        inserted = len(candidates)
    return dict(checked=checked, candidates=candidates, digest=digest, inserted=inserted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--profile-id", type=int, required=True)
    parser.add_argument("--apply-digest")
    args = parser.parse_args()
    with SessionLocal.begin() as session:
        if args.apply_digest is None and session.get_bind().dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        report = review(session, args.tenant_id, args.profile_id, args.apply_digest)
    print(json.dumps(report, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
