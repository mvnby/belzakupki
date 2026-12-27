"""Public GIAS evidence for the same, still-open Goszakupki procedure."""
from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import and_, or_, select

from belzakupki_db.market_scope import OPEN_STATES
from belzakupki_db.models import Tender, TenderSource
from worker.sources.canonical import normalize_procurement_url
from worker.sources.originals import GIAS, GOS, fill_details, original_url, verified_files


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _minute(value):
    return _utc(value).replace(second=0, microsecond=0)


def find_mirrors(session, ids, *, include_originals=False):
    """One bounded lookup per batch. Deadlines narrow the indexed search only."""
    if not ids:
        return {}
    now = datetime.now(timezone.utc)
    target = Tender.id.in_(ids)
    if include_originals:
        originals = set()
        for row in session.scalars(select(Tender).join(TenderSource).where(
                target, TenderSource.code == GIAS, TenderSource.is_active.is_(True))):
            key = original_url(GIAS, row.url, row.external_id, row.raw_data or {})
            if key:
                originals.add(key.rsplit("/", 1)[-1])
        target = or_(target, Tender.external_id.in_(originals))
    native = session.scalars(select(Tender).join(TenderSource).where(
        target, TenderSource.code == GOS, TenderSource.is_active.is_(True),
        Tender.deadline_at > now,
    ))
    wanted = {}
    for card in native:
        key = original_url(GOS, card.url, card.external_id, card.raw_data or {})
        if key:
            wanted[key] = (card.id, _minute(card.deadline_at))
    if not wanted:
        return {}
    # GIAS carries seconds, the original listing displays HH:MM. A changed
    # cutoff could mean an amended procedure and requires native verification.
    minutes = {stamp for _, stamp in wanted.values()}
    query = select(Tender).join(TenderSource).where(
        TenderSource.code == GIAS, TenderSource.is_active.is_(True),
        Tender.updated_at >= now - timedelta(days=1),
        or_(*(and_(Tender.deadline_at >= stamp, Tender.deadline_at < stamp + timedelta(minutes=1))
              for stamp in minutes)),
        or_(Tender.raw_data["canonical_url"].as_string().in_(list(wanted)),
            Tender.raw_data["raw_data"]["auctionUrl"].as_string().in_(list(wanted))),
    )
    found = {}
    for mirror in session.scalars(query):
        key = original_url(GIAS, mirror.url, mirror.external_id, mirror.raw_data or {})
        if key not in wanted or _minute(mirror.deadline_at) != wanted[key][1]:
            continue
        ident = wanted[key][0]
        # Multiple live publications for a single key are ambiguous.
        found[ident] = None if ident in found else mirror.id
    return {ident: mirror for ident, mirror in found.items() if mirror is not None}


def _confirmed_lots(raw):
    lots = raw.get("lots")
    provider = raw["raw_data"].get("lots")
    if (raw.get("gias_detail_complete") is not True or raw.get("lot_inventory_complete") is not True
            or not isinstance(lots, list) or not lots or not isinstance(provider, list)
            or len(provider) != len(lots)):
        return False
    seen = set()
    for lot, original in zip(lots, provider, strict=True):
        if not isinstance(lot, dict) or not isinstance(original, dict):
            return False
        number = str(lot.get("number") or "")
        name = lot.get("name")
        if (not re.fullmatch(r"[1-9]\d*", number) or number in seen
                or number != str(original.get("lotNumber"))
                or not isinstance(name, str) or not name.strip() or name != original.get("titleLot")):
            return False
        seen.add(number)
    return True


def with_files(raw, key, *sources):
    collected = verified_files(key, *sources)
    if not collected:
        return raw
    attachments = raw.get("attachments") or []
    kept = list(attachments) if isinstance(attachments, list) else []
    urls = {row.get("url") for row in kept if isinstance(row, dict)}
    kept.extend(row for row in collected if row["url"] not in urls)
    return {**raw, "attachments": kept}


def _current(card, mirror):
    # Storage timestamps also change on file recovery and AI writes. Older
    # records can only prove the provider snapshot is as recent as creation.
    try:
        raw = mirror.raw_data or {}
        checked = _utc(datetime.fromisoformat(raw["gias_detail_checked_at"])
                       if "gias_detail_checked_at" in raw else mirror.created_at)
        native = card.raw_data or {}
        changed = native.get("listing_changed_at")
        if changed is not None:
            if _utc(datetime.fromisoformat(changed)) > checked:
                return False
        elif "listing_changed_at" not in native:
            # Legacy cards lack a listing revision marker. Treat any later
            # write conservatively as a possible amendment.
            if _utc(card.updated_at) > _utc(card.created_at) and _utc(card.updated_at) > checked:
                return False
    except (ValueError, TypeError):
        return False
    now = datetime.now(timezone.utc)
    return now - timedelta(days=1) <= checked <= now and _utc(card.deadline_at) > now and _utc(mirror.deadline_at) > now


def from_mirror(card, mirror):
    """Fill verified public fields only. Return whether this settles the lot check."""
    native, raw = card.raw_data or {}, mirror.raw_data or {}
    key = original_url(GOS, card.url, card.external_id, native)
    if (not key or not card.source.is_active or card.source.code != GOS
            or not mirror.source.is_active or mirror.source.code != GIAS
            or key != original_url(GIAS, mirror.url, mirror.external_id, raw)
            or any((row.status or "").strip().lower() not in OPEN_STATES for row in (card, mirror))
            or not card.deadline_at or not mirror.deadline_at
            or _minute(card.deadline_at) != _minute(mirror.deadline_at)
            or any("canonical_reference_verified" in row
                   and normalize_procurement_url(row["canonical_reference_verified"]) != key
                   for row in (raw, native))
            or not _current(card, mirror)):
        return None, False

    data = with_files(native, key, raw.get("attachments"), raw["raw_data"].get("links"))
    # A provider link proves only that particular file. Keep an existing
    # native receipt only when the mirror did not add any file.
    if data.get("attachments") != native.get("attachments"):
        data = {**data, "original_inventory_complete": False}
    if not _confirmed_lots(raw):
        return data, False
    # Do not silently drop previously saved native lines on a shorter or
    # conflicting response. Fall back to the original page instead.
    lots = {str(row["number"]): row["name"] for row in raw["lots"]}
    if any(not isinstance(row, dict) or lots.get(str(row.get("number"))) != row.get("name")
           for row in native.get("lots") or []):
        return data, False
    if native.get("lot_inventory_complete") and len(native.get("lots") or []) != len(lots):
        return data, False
    fields = {k: raw.get(k) for k in ("lots", "lot_inventory_complete", "delivery_terms", "estimated_value")}
    data = fill_details(data, fields)
    data.setdefault("original_inventory_complete", False)
    return data, True
