"""Durable, bounded verification of notices on the single RQ worker."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re

from loguru import logger
from sqlalchemy import case, select

from belzakupki_db.integration_scope import isolated_market_profile_ids
from belzakupki_db.models import DetailTask, SearchProfile, Tender, TenderMatch, TenderSource
from worker.collection_metrics import count
from worker.load_control import has_capacity
from worker.source_guard import SourceBlocked, guard_for

SOURCES = ("goszakupki_by", "icetrade_by")
# Broad headings can hide HVAC in an individual line. These are priorities,
# never exclusions from the listing database or from normal profile scoring.
AMBIGUOUS = re.compile(r"оборудован|инженерн|микроклимат|воздух|охлажд|капитальн.{0,8}ремонт|реконструкц", re.I)


def _utc(stamp):
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def recently_queued(task):
    return _utc(task.queued_at) > datetime.now(timezone.utc) - timedelta(minutes=45)


def imminent(tender):
    return tender.deadline_at and _utc(tender.deadline_at) <= datetime.now(timezone.utc) + timedelta(hours=2)


def fresh(task, tender, now):
    return bool(task and task.completed_at and task.revision == tender.content_hash
                and _utc(task.completed_at) > now - timedelta(days=1))


def schedule(session, tender, source, matches, *, targeted=False):
    priority = 0 if matches else 1 if targeted else 2 if AMBIGUOUS.search(tender.title) else 3
    task = session.get(DetailTask, tender.id)
    if priority == 3 and not task:
        # Stable one-percent control sample. Replays never increase the sample.
        if int(sha256(f"{source}:{tender.external_id}".encode()).hexdigest(), 16) % 100:
            count(source, "listing_only")
            return
    now = datetime.now(timezone.utc)
    if fresh(task, tender, now):
        count(source, "detail_cached")
        return
    if task and task.completed_at is None and task.revision == tender.content_hash:
        task.priority = min(task.priority, priority)
        return
    if not task:
        task = DetailTask(tender_id=tender.id)
        session.add(task)
    else:
        priority = min(task.priority, priority)
    task.revision = tender.content_hash or ""
    task.priority = priority
    task.queued_at = task.ready_at = now
    task.completed_at = None
    task.attempts = 0
    session.flush()
    count(source, "detail_queued")


def _batch(session, source, now):
    due = (select(DetailTask.tender_id).join(Tender).join(TenderSource)
           .where(TenderSource.code == source, TenderSource.is_active.is_(True),
                  DetailTask.completed_at.is_(None), DetailTask.ready_at <= now))
    expired = list(session.scalars(due.where(Tender.deadline_at <= now).limit(100)))
    if expired:
        for ident in expired:
            session.delete(session.get(DetailTask, ident))
        session.commit()
        count(source, "detail_expired", len(expired))
    due = due.where(Tender.deadline_at.is_(None) | (Tender.deadline_at > now))
    # Reserve one slot for old work even under a constant influx of new matches.
    urgent = case((Tender.deadline_at <= now + timedelta(hours=12), 0), else_=1)
    first = list(session.scalars(due.order_by(urgent, DetailTask.priority,
                                 Tender.deadline_at.asc().nulls_last(), DetailTask.ready_at,
                                 DetailTask.tender_id).limit(2)))
    oldest = session.scalar(due.where(DetailTask.tender_id.not_in(first))
                            .order_by(DetailTask.ready_at, DetailTask.tender_id).limit(1))
    return first + ([oldest] if oldest is not None else [])


def _verify(session, ident, source):
    from worker.ingest import score_tender, enrich_tender_if_needed
    task = session.get(DetailTask, ident)
    tender = session.get(Tender, ident)
    if not task or not tender or task.completed_at:
        return
    if tender.content_hash != task.revision:
        task.revision = tender.content_hash or ""
    # Only public market profiles use lot evidence. Never create paid CRM
    # matches for other tenants from a market-only search.
    profiles = list(session.scalars(select(SearchProfile).where(
        SearchProfile.id.in_(isolated_market_profile_ids()), SearchProfile.is_active.is_(True))))
    score_tender(session, tender, profiles=profiles)
    session.flush()
    previous = set(session.scalars(select(TenderMatch.profile_id).where(TenderMatch.tender_id == ident)))
    enrich_tender_if_needed(session, tender, True, 0, source, strict=True)
    score_tender(session, tender, profiles=profiles)
    session.flush()
    added = set(session.scalars(select(TenderMatch.profile_id).where(TenderMatch.tender_id == ident))) - previous
    raw = tender.raw_data or {}
    incomplete = source == "goszakupki_by" and not raw.get("lot_inventory_complete")
    if incomplete:
        # Keep partial evidence and any matching lots. Retry less often for
        # legacy formats where the site never exposes a complete lot table.
        task.attempts += 1
        task.ready_at = datetime.now(timezone.utc) + timedelta(hours=min(24, 2 ** min(task.attempts, 5)))
    else:
        task.completed_at = datetime.now(timezone.utc)
    sampled = task.priority == 3
    session.commit()
    if sampled:
        count(source, "sample_checked")
        if added:
            count(source, "sample_matched")
    count(source, "detail_retry" if incomplete else "detail_done")
    if added:
        count(source, "lot_only_match", len(added))


def drain(session, redis):
    for source in SOURCES:
        ids = _batch(session, source, datetime.now(timezone.utc))
        session.rollback()
        for ident in ids:
            if guard_for(source).requires_probe(redis) or not has_capacity(source):
                break
            try:
                _verify(session, ident, source)
            except SourceBlocked:
                session.rollback()
                count(source, "detail_retry")
                break
            except Exception as exc:
                session.rollback()
                task = session.get(DetailTask, ident)
                if task:
                    task.attempts += 1
                    task.ready_at = datetime.now(timezone.utc) + timedelta(minutes=5 * 2 ** min(task.attempts, 5))
                    session.commit()
                logger.warning("Deferred {} detail {} ({})", source, ident, type(exc).__name__)
                count(source, "detail_retry")
