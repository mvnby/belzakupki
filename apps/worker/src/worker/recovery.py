"""Repair public tender evidence without creating matches or replaying notifications."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from time import monotonic, time

import httpx
from loguru import logger
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from belzakupki_db.models import SearchProfile, Tender, TenderMatch, TenderSource
from worker import document_cache
from worker.load_control import has_capacity
from worker.document_transport import download_document
from worker.ingest import make_json_serializable
from worker.source_guard import SourceBlocked, guard_for
from worker.sources import gias_by, goszakupki_by
from worker.sources.canonical import preserve_canonical_reference
from worker.sources.originals import BASE, GIAS, GOS, document_id, fill_details, original_url, retain_details, verified_files


def _candidates(session, redis, now):
    """Prioritize open notices, with a separate share for the last month's archive."""
    matched = select(TenderMatch.id).join(SearchProfile).where(
        TenderMatch.tender_id == Tender.id, SearchProfile.is_active.is_(True),
    ).exists()
    cutoff = now - timedelta(days=30)
    # Prioritize the historic AI erasure where the provider still has an index.
    lost = and_(TenderSource.code == GIAS, Tender.raw_data["attachments"][0].as_string().is_(None),
                Tender.raw_data["raw_data"]["links"][0]["link"].as_string().is_not(None))
    query = select(Tender.id, Tender.deadline_at >= now, TenderSource.code, lost).join(TenderSource).where(
        TenderSource.code.in_([GIAS, GOS]), TenderSource.is_active.is_(True),
        or_(Tender.created_at >= cutoff, Tender.deadline_at >= cutoff), matched,
    ).order_by(Tender.id.desc())
    rows = list(session.execute(query))
    if not rows:
        return []
    last = redis.mget([_turn(row.id) for row in rows])
    buckets = {True: [], False: []}
    for (ident, active, code, lost_index), stamp in zip(rows, last):
        buckets[active is not False].append((float(stamp or 0), not lost_index, code != GIAS, -ident))
    selected = []
    for active, size in ((True, 48), (False, 64)):
        selected.extend((-neg, active) for _, _, _, neg in sorted(buckets[active])[:size])
    return selected


def _turn(ident):
    return f"belzakupki:recovery:seen:{ident}"


def _original_snapshot(session, key):
    external_id = key.rsplit("/", 1)[-1]
    row = session.scalar(select(Tender).join(TenderSource).where(
        TenderSource.code == GOS, TenderSource.is_active.is_(True), Tender.external_id == external_id,
    ))
    if row and original_url(GOS, row.url, row.external_id, row.raw_data or {}) == key:
        return row.id, row.raw_data or {}
    return None, {}


def _merge_origin(raw, origin):
    """Do not transfer customer details between distinct organizations."""
    org = (raw.get("raw_data") or {}).get("organizator") or {}
    fields = dict(origin)
    if not org.get("unp") or str(org["unp"]) != str(origin.get("unp") or ""):
        for field in ("unp", "legal_address", "contacts"):
            fields.pop(field, None)
    if org.get("location") and not raw.get("legal_address"):
        fields.pop("legal_address", None)
    return fill_details(raw, fields)


def _with_files(raw, key, *sources):
    collected = verified_files(key, *sources)
    if not collected:
        return raw
    attachments = raw.get("attachments") or []
    kept = list(attachments) if isinstance(attachments, list) else []
    urls = {row.get("url") for row in kept if isinstance(row, dict)}
    kept.extend(row for row in collected if row["url"] not in urls)
    return {**raw, "attachments": kept}


def _save(session, ident, before, after):
    if before == after:
        return 0
    row = session.scalar(select(Tender).where(Tender.id == ident).with_for_update()
                         .execution_options(populate_existing=True))
    if row is None or (row.raw_data or {}) != before:
        raise ValueError("Tender changed during recovery")
    row.raw_data = after
    return 1


def _refresh_gias(raw, external_id):
    detail = make_json_serializable(gias_by.fetch_detail(external_id))
    if detail["external_id"] != external_id or not detail["gias_detail_complete"]:
        raise ValueError("Unexpected GIAS identity")
    fresh = preserve_canonical_reference(GIAS, detail, raw)
    return retain_details(GIAS, fresh, raw)


class Recovery:
    """One bounded run on the single queue worker, isolated from the main feed."""

    def __init__(self, redis, *, available):
        self.redis = redis
        self.available = available
        self.stats = Counter()
        self.started = monotonic()
        self.attempted = False
        self.remaining = {"gias": 6, "pages": 8, "files": 12}

    def _take(self, kind, active):
        if kind != "gias" and not has_capacity(GOS, maintenance=True):
            return False
        floor = {"gias": 1, "pages": 2, "files": 2}[kind] if active else 0
        if self.remaining[kind] <= floor or monotonic() - self.started >= (65 if active else 90):
            return False
        self.attempted = True
        self.remaining[kind] -= 1
        self.stats[kind] += 1
        return True

    def _fetch_page(self, key, active):
        retry = f"belzakupki:recovery:page:{key}"
        if not self.available or self.redis.get(retry) or not self._take("pages", active):
            return {}
        try:
            html = goszakupki_by.fetch_tender_html(key, timeout=4, max_page_bytes=2 * 1024**2)
            result = goszakupki_by.details_with_files(html, key)
            self.redis.set(retry, "1", ex=86400 if active else 7 * 86400)
            if result.get("attachments") or result.get("unp") or result.get("lot_inventory_complete"):
                return result
        except SourceBlocked:
            self.available = False
        except (ValueError, httpx.HTTPError):
            self.stats["page_errors"] += 1
            self.redis.set(retry, "1", ex=6 * 3600)
        return {}

    def _cache(self, key, files, active):
        if not self.available or not document_cache.cache_ready():
            return
        for file in files[:100]:
            ident = document_id(file["name"], file["url"])
            retry = f"belzakupki:recovery:file:{ident}"
            if document_cache.has_document(key, ident) or self.redis.get(retry):
                continue
            if not self._take("files", active):
                return
            try:
                with closing(download_document(GOS, file["url"], BASE, timeout=6)) as chunks:
                    if document_cache.store_document(key, ident, chunks):
                        self.stats["saved_files"] += 1
                        continue
            except SourceBlocked:
                self.available = False
                return
            except (ValueError, httpx.HTTPError, OSError):
                pass
            self.stats["file_errors"] += 1
            self.redis.set(retry, "1", ex=6 * 3600)

    def repair(self, session, ident, active, gos_enabled):
        tender = session.get(Tender, ident)
        if not tender or not tender.source.is_active:
            return
        code, external_id, url = tender.source.code, tender.external_id, tender.url
        before = tender.raw_data or {}
        session.rollback()  # No transaction or row lock during HTTP.
        raw = before
        if code == GIAS and not gias_by.detail_paused() and (raw.get("gias_detail_complete") is False
                              or (not raw.get("lots") and not raw.get("gias_detail_complete"))):
            if self._take("gias", active):
                try:
                    raw = _refresh_gias(raw, external_id)
                except (ValueError, TypeError, KeyError, httpx.HTTPError) as exc:
                    self.stats["gias_errors"] += 1
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {403, 429}:
                        self.remaining["gias"] = 0
        key = original_url(code, url, external_id, raw)
        if not key or not gos_enabled:
            self.stats["updated"] += _save(session, ident, before, raw)
            session.commit()
            return

        if code == GIAS:
            native_id, native = _original_snapshot(session, key)
            session.rollback()
            links = raw["raw_data"].get("links")
        else:
            native_id, native, links = ident, raw, []
        origin = native
        page_files = []
        if not native.get("original_inventory_complete") and not raw.get("original_inventory_complete"):
            details = self._fetch_page(key, active)
            if details:
                origin = fill_details(native, details)
                page_files = verified_files(key, details.get("attachments"))
                origin = _with_files(origin, key, page_files)
                if page_files and len(page_files) == len(details["attachments"]):
                    origin["original_inventory_complete"] = True

        files = verified_files(key, raw.get("attachments"), links, origin.get("attachments"))
        previous_urls = {f["url"] for f in verified_files(key, origin.get("attachments"))}
        origin = _with_files(origin, key, files)
        if any(f["url"] not in previous_urls for f in files) or (page_files and len(files) != len(page_files)):
            origin["original_inventory_complete"] = False
        if code == GIAS:
            raw = _with_files(_merge_origin(raw, origin), key, files)
            if "original_inventory_complete" in origin:
                raw["original_inventory_complete"] = origin["original_inventory_complete"]
            if native_id:
                # A GIAS listing may provide structured lots when the direct crawl only saved a title.
                origin = fill_details(origin, {k: raw.get(k) for k in (
                    "lots", "lot_inventory_complete", "delivery_terms", "estimated_value",
                )})
                self.stats["updated"] += _save(session, native_id, native, origin)
        else:
            raw = origin
        self.stats["updated"] += _save(session, ident, before, raw)
        session.commit()
        self._cache(key, files, active)


def recover(session: Session, redis):
    now = datetime.now(timezone.utc)
    gos_enabled = session.scalar(select(TenderSource.is_active).where(TenderSource.code == GOS)) is True
    candidates = _candidates(session, redis, now)
    session.rollback()
    run = Recovery(redis, available=gos_enabled and not guard_for(GOS).requires_probe(redis))
    visited = []
    for ident, active in candidates:
        run.attempted = False
        try:
            run.repair(session, ident, active, gos_enabled)
            run.stats["checked"] += 1
        except Exception as exc:
            session.rollback()
            run.stats["errors"] += 1
            logger.warning("Evidence recovery deferred for tender {} ({})", ident, type(exc).__name__)
        visited.append((run.attempted, ident))
    # Rotate attempted requests behind unserved candidates, even when the
    # entire working set fits in one batch and the first upstream calls fail.
    for _, ident in sorted(visited, key=lambda row: row[0]):
        redis.set(_turn(ident), str(time()), ex=31 * 86400)
    logger.info("Public evidence recovery: gos_available={} {}", run.available, dict(run.stats))
    return run.stats
