from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import os
import shutil
import tempfile
from typing import Any
import httpx
from loguru import logger

from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from belzakupki_db.models import DetailTask, SearchProfile, Tender, TenderMatch, TenderSource, TenderResult
from belzakupki_db.enums import MatchStatus
from belzakupki_db.integration_scope import isolated_market_profile_ids
from worker.scoring import score_text
from worker.market_terms import market_keywords, market_search_profiles, market_text, market_scoring_keywords
from worker.source_guard import SourceBlocked, guard_for
from worker.sources.proxy import source_client_options
from worker.collection_metrics import count
from worker import detail_queue, document_cache, vitebsk_pilot
from worker.load_control import has_capacity
from worker.resource_limits import positive_int_env
from worker.sources.base import parse_deadline_string
from worker.sources.region_codes import GOSZAKUPKI_REGION_MAP
from worker.sources.canonical import preserve_canonical_reference
from worker.sources.originals import retain_details, preserve_files, document_id, original_url, verified_files, registry_files
from worker.sources.goszakupki_by import (
    BASE_URL,
    fetch_hvac_vitebsk_tenders,
    fetch_tenders,
)


SOURCE_CODE = "goszakupki_by"
SOURCE_NAME = "goszakupki.by"
AI_ANALYSIS_BATCH_SIZE = positive_int_env("WORKER_AI_BATCH_SIZE", 10)
RESULTS_CHECK_BATCH_SIZE = positive_int_env("WORKER_RESULTS_BATCH_SIZE", 50)
AI_DOCUMENT_TEXT_LIMIT = positive_int_env("WORKER_AI_DOCUMENT_CHARS", 120_000)
ATTACHMENTS_PER_TENDER_LIMIT = positive_int_env("WORKER_MAX_ATTACHMENTS", 10)


@dataclass(frozen=True)
class IngestStats:
    fetched: int
    created: int
    updated: int
    matches: int


@dataclass(frozen=True)
class AIAnalysisBatch:
    selected_count: int
    last_selected_id: int | None


@dataclass(frozen=True)
class ResultsCheckBatch:
    selected_count: int
    last_selected_id: int | None


def content_hash(value: dict[str, Any]) -> str:
    """Вычисляет SHA-256 хеш содержимого словаря тендера для отслеживания изменений."""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return sha256(payload.encode("utf-8")).hexdigest()


def get_or_create_source(session: Session, code: str, name: str, base_url: str) -> TenderSource:
    """Возвращает существующий TenderSource из БД или создает его, если он отсутствует.

    Использует savepoint (begin_nested) для безопасной обработки race condition в многопоточной среде.
    """
    source = session.execute(
        select(TenderSource).where(TenderSource.code == code)
    ).scalar_one_or_none()

    if source is not None:
        if source.name != name:
            source.name = name
            session.add(source)
            session.flush()
        return source

    source = TenderSource(
        code=code,
        name=name,
        base_url=base_url,
        is_active=True,
    )
    session.add(source)

    try:
        with session.begin_nested():  # savepoint — откатит только этот INSERT
            session.flush()
    except IntegrityError:
        # Другой воркер уже создал источник — просто читаем его
        source = session.execute(
            select(TenderSource).where(TenderSource.code == code)
        ).scalar_one()

    return source


def make_json_serializable(d: Any) -> Any:
    """Helper to convert datetimes to ISO format strings for JSON serialization."""
    if isinstance(d, dict):
        return {k: make_json_serializable(v) for k, v in d.items()}
    elif isinstance(d, list):
        return [make_json_serializable(x) for x in d]
    elif isinstance(d, datetime):
        return d.isoformat()
    return d


def upsert_tender(
    session: Session,
    source: TenderSource,
    item: dict[str, Any],
    *, regional_scan: bool = False,
) -> tuple[Tender | None, bool]:
    """Вставляет новый или обновляет существующий тендер в базе данных.

    Сравнивает хеши контента. Возвращает кортеж (Tender, is_created).
    """
    external_id = str(item["external_id"])
    # An actual pilot search can justify checking lots, never a keyword match.
    pilot_hit = (regional_scan and source.code in detail_queue.SOURCES and item.get("search_regions") == ["2"]
                 and item.get("search_text") in vitebsk_pilot.TERMS)
    if pilot_hit:
        item = {**item, "search_vitebsk_pilot": True}
    # Search context is evidence of location, not a new notice revision.
    item_hash = content_hash({k: v for k, v in item.items() if not k.startswith("search")}
                             if source.code in detail_queue.SOURCES else item)
    
    deadline_dt = item.get("deadline_at")
    if not deadline_dt:
        deadline_dt = parse_deadline_string(item.get("deadline"))
        
    published_dt = item.get("published_at")

    # Filter out expired tenders: if deadline is in the past, skip
    if deadline_dt:
        now = datetime.now(timezone.utc)
        dl_aware = deadline_dt
        if dl_aware.tzinfo is None:
            dl_aware = dl_aware.replace(tzinfo=timezone.utc)
        if dl_aware < now:
            logger.info(f"Skipping expired tender '{item.get('title')}' with deadline {dl_aware}")
            return None, False

    tender = session.execute(
        select(Tender).where(
            Tender.source_id == source.id,
            Tender.external_id == external_id,
        )
    ).scalar_one_or_none()

    checked_gias = source.code == "gias_by" and item.get("gias_detail_complete") is True
    if checked_gias:
        item = {**item, "gias_detail_checked_at": datetime.now(timezone.utc).isoformat()}
    if tender is None:
        stored_item = preserve_canonical_reference(source.code, item)
        if source.code == SOURCE_CODE:
            # Distinguish an unchanged initial listing from pre-tracking rows.
            stored_item = {**stored_item, "listing_changed_at": None}
        tender = Tender(
            source_id=source.id,
            external_id=external_id,
            title=item["title"],
            customer_name=item.get("customer_name"),
            url=item["url"],
            status=item.get("status", "posted"),
            raw_data=make_json_serializable(stored_item),
            content_hash=item_hash,
            deadline_at=deadline_dt,
            published_at=published_dt,
        )
        session.add(tender)
        session.flush()

        return tender, True

    if tender.content_hash == item_hash:
        if checked_gias:
            tender.raw_data = {**(tender.raw_data or {}), "gias_detail_checked_at": item["gias_detail_checked_at"]}
        if source.code in detail_queue.SOURCES and len(item.get("search_regions") or []) == 1:
            previous = tender.raw_data or {}
            # Reconsider previously routed listings once, without changing their
            # revision, requeuing every scan or disturbing existing retry timers.
            new_pilot = pilot_hit and (not previous.get("search_vitebsk_pilot")
                                        or previous.get("search_text") not in vitebsk_pilot.TERMS)
            if new_pilot or previous.get("search_regions") != item["search_regions"]:
                tender.is_matched_checked = False
                tender.raw_data = {**previous, "search_regions": item["search_regions"],
                                   "search_text": item.get("search_text"), "search_vitebsk_pilot": pilot_hit}
        return tender, False

    if source.code in detail_queue.SOURCES or vitebsk_pilot.enabled():
        tender.is_matched_checked = False
    if source.code in detail_queue.SOURCES:
        item = {**item, "listing_changed_at": datetime.now(timezone.utc).isoformat()}

    tender.title = item["title"]
    tender.customer_name = item.get("customer_name") or (tender.customer_name if source.code == "gias_by" else None)
    tender.url = item["url"]
    tender.status = item.get("status") or tender.status
    tender.raw_data = make_json_serializable(
        retain_details(source.code, preserve_canonical_reference(source.code, item, tender.raw_data), tender.raw_data)
    )
    tender.content_hash = item_hash
    if source.code == "gias_by" and not item.get("gias_detail_complete"):
        deadline_dt = deadline_dt or tender.deadline_at
        published_dt = published_dt or tender.published_at
    tender.deadline_at = deadline_dt
    tender.published_at = published_dt

    return tender, False


def extract_tender_region(tender: Tender) -> str | None:
    """Определяет канонический код региона для тендера.
    
    Сначала проверяет поле region в raw_data, затем единственный канонический
    регион ограниченного поиска и название заказчика/закупки.
    """
    if tender.raw_data and isinstance(tender.raw_data, dict):
        reg = tender.raw_data.get("region")
        if reg:
            return str(reg)
        search_regions = tender.raw_data.get("search_regions")
        if isinstance(search_regions, list) and len(search_regions) == 1:
            search_region = search_regions[0]
            if isinstance(search_region, str) and search_region in GOSZAKUPKI_REGION_MAP:
                return search_region
            
    text = " ".join(
        val
        for val in (tender.customer_name, tender.title, tender.description)
        if val
    ).lower()
    
    if not text:
        return None
        
    if "брест" in text:
        return "1"
    if "витеб" in text:
        return "2"
    if "гоме" in text:
        return "3"
    if "гродн" in text:
        return "4"
    if "могил" in text or "могилев" in text or "могилёв" in text:
        return "7"
    if "минс" in text or "белфармация" in text or "белмедтехника" in text or "белжелдорснаб" in text:
        if "област" in text or "областн" in text or "район" in text:
            return "6"
        return "5"
        
    return None


def matching_profiles(tender: Tender, profiles: list[SearchProfile], *, market_scan: bool):
    """Use the same eligibility and thresholds for live ingestion and offline review."""
    text = " ".join(
        value
        for value in (
            tender.title,
            tender.description,
            tender.customer_name,
        )
        if value
    )
    native_lots = (tender.raw_data or {}).get("lots")
    lot_names = []
    if isinstance(native_lots, list):
        lot_names = [row["name"] for row in native_lots[:100]
                     if isinstance(row, dict) and isinstance(row.get("name"), str)]
    with_lots = " ".join([text, *lot_names])

    tender_region = extract_tender_region(tender)
    market_ids = isolated_market_profile_ids()

    for profile in profiles:
        # Если в профиле заданы регионы, проверяем совпадение
        if profile.regions:
            if not tender_region or tender_region not in profile.regions:
                continue

        if profile.id in market_ids:
            if vitebsk_pilot.enabled() and tender_region != "2":
                continue
            result = score_text(
                market_text(with_lots),
                market_scoring_keywords(profile),
                market_keywords(profile.negative_keywords),
            )
        elif (profile.regions == ["2"] and vitebsk_pilot.shared_profile(profile.id)
              and "кондиционер" in profile.keywords):
            # Include inflected maintenance terms for the regional HVAC inbox.
            keywords = market_keywords([*profile.keywords, "кондиционирование"])
            result = score_text(market_text(text), keywords, market_keywords(profile.negative_keywords))
        else:
            result = score_text(with_lots if market_scan else text, profile.keywords, profile.negative_keywords)

        min_score = profile.min_score or 0.0
        if result.score <= 0 or result.score < min_score:
            continue

        yield profile, result


def score_tender(session: Session, tender: Tender, *, profiles: list[SearchProfile] | None = None) -> int:
    """Проводит морфологический скоринг текста тендера по всем активным профилям поиска.

    При совпадении ключевых слов создает или обновляет TenderMatch.
    Возвращает количество созданных/обновленных совпадений.
    При явном рыночном профиле учитывает названия связанных лотов.
    """
    market_scan = profiles is not None
    if profiles is None:
        profiles = list(session.execute(
            select(SearchProfile).where(SearchProfile.is_active.is_(True))
        ).scalars())

    matches_count = 0
    for profile, result in matching_profiles(tender, profiles, market_scan=market_scan):
        match = session.execute(
            select(TenderMatch).where(
                TenderMatch.tender_id == tender.id,
                TenderMatch.profile_id == profile.id,
            )
        ).scalar_one_or_none()

        if match is None:
            match = TenderMatch(
                tender_id=tender.id,
                profile_id=profile.id,
                score=result.score,
                matched_keywords=result.matched_keywords,
                reason=result.reason,
                status=MatchStatus.NEW,
            )
            session.add(match)
        else:
            match.score = result.score
            match.matched_keywords = result.matched_keywords
            match.reason = result.reason

        matches_count += 1

    return matches_count


def enrich_tender_if_needed(
    session: Session,
    tender: Tender,
    was_created: bool,
    matches_count: int,
    source_code: str,
    *, strict: bool = False,
) -> None:
    """Запускает глубокий парсинг страницы тендера при его создании или совпадении с профилем.

    Сливает полученные контакты, условия поставки и лоты в Tender.raw_data.
    """
    if was_created or matches_count > 0:
        try:
            if source_code == "goszakupki_by":
                from worker.sources.goszakupki_by import fetch_tender_details
            elif source_code == "icetrade_by":
                from worker.sources.icetrade_by import fetch_tender_details
            elif source_code == "butb_by":
                from worker.sources.butb_by import fetch_tender_details
            else:
                return

            logger.info(f"Enriching tender details for tender {tender.id} ({tender.url})...")
            details = fetch_tender_details(tender.url)
            
            if strict and not any(details.get(field) for field in (
                "lots", "attachments", "unp", "legal_address", "delivery_terms", "payment_terms",
                "original_inventory_complete", "canonical_url",
            )) and not any((details.get("contacts") or {}).values()):
                raise ValueError("No verifiable detail fields")
            raw_data = dict(tender.raw_data or {})
            if source_code == SOURCE_CODE:
                # A partially rendered page must not destroy the last complete snapshot.
                confirmed_empty = details.get("original_inventory_complete") is True and details.get("attachments") == []
                details = retain_details(source_code, {**details, "url": tender.url}, raw_data)
                if confirmed_empty:
                    # An earlier file index conflicts with the empty page.
                    # Keep those links but do not claim a complete inventory.
                    details["original_inventory_complete"] = not details.get("attachments")
            raw_data.update(details)
            tender.raw_data = preserve_canonical_reference(source_code, raw_data, tender.raw_data)
            session.add(tender)
            session.flush()
        except Exception as e:
            if strict:
                raise
            logger.warning(f"Failed to enrich tender {tender.id} details: {e}")


def _route_source_notice(
    session: Session, tender: Tender, was_created: bool, source_code: str,
    market_profiles: list[SearchProfile] | None,
) -> int:
    if source_code in detail_queue.SOURCES and session.info.get("queue_details"):
        matches = score_tender(session, tender, profiles=market_profiles)
        detail_queue.schedule(session, tender, source_code, matches, targeted=True)
        return matches
    if market_profiles is None:
        matches_count = score_tender(session, tender)
        enrich_tender_if_needed(session, tender, was_created, matches_count, source_code)
        return matches_count
    saved = tender.raw_data or {}
    if source_code == SOURCE_CODE:
        complete = (saved.get("lot_inventory_complete") is True
                    and saved.get("original_inventory_complete") is not False
                    and isinstance(saved.get("attachments"), list))
    else:
        complete = isinstance(saved.get("attachments"), list)
    if not complete:
        enrich_tender_if_needed(session, tender, True, 0, source_code)
    return score_tender(session, tender, profiles=market_profiles)


def ingest_goszakupki_tenders(
    session: Session,
    *,
    profiles: list[SearchProfile] | None = None,
    limit: int | None = None,
    search_preset: str | None = None,
    commit: bool = True,
    market_only: bool = False,
    scan=None,
) -> IngestStats:
    """Сбор тендеров с goszakupki.by.

    Поддерживает динамический сбор по ключевым словам профилей (profiles),
    предопределенные поиски (search_preset='hvac-vitebsk') или общий список.
    """
    source = get_or_create_source(session, SOURCE_CODE, SOURCE_NAME, BASE_URL)

    scan_options = {"scan": scan} if scan is not None else {}
    if isinstance(scan, vitebsk_pilot.RegionalScan):
        from worker.sources.goszakupki_by import fetch_dynamic_tenders
        items = fetch_dynamic_tenders(scan.profiles(), limit=limit, balanced=True, scan=scan)
    elif profiles is not None:
        from worker.sources.goszakupki_by import fetch_dynamic_tenders
        searches = market_search_profiles(profiles, targeted=True) if market_only else profiles
        items = fetch_dynamic_tenders(searches, limit=limit, balanced=market_only, **scan_options)
    elif search_preset == "hvac-vitebsk":
        items = fetch_hvac_vitebsk_tenders(limit=limit)
    elif search_preset is None:
        if scan is not None:
            scan.seed_feed(lambda: session.execute(
                select(Tender.external_id, Tender.raw_data)
                .where(Tender.source_id == source.id,
                       Tender.created_at >= datetime.now(timezone.utc) - timedelta(days=1))
                .order_by(Tender.id.desc()).limit(120)
            ))
        items = fetch_tenders(limit=limit, **scan_options)
    else:
        raise ValueError(f"Unknown goszakupki search preset: {search_preset}")

    created = 0
    updated = 0
    matches = 0

    for item in items:
        tender, was_created = upsert_tender(
            session, source, item, regional_scan=isinstance(scan, vitebsk_pilot.RegionalScan),
        )
        if tender is None:
            continue

        if was_created:
            created += 1
        else:
            updated += 1

        if profiles is not None:
            matches += _route_source_notice(session, tender, was_created, SOURCE_CODE, profiles if market_only else None)

    if profiles is not None and not market_only and not session.info.get("queue_details"):
        run_ai_analysis_for_new_matches(session, SOURCE_CODE)

    if commit:
        session.commit()

    return IngestStats(
        fetched=len(items),
        created=created,
        updated=updated,
        matches=matches,
    )


def ingest_icetrade_tenders(
    session: Session,
    *,
    profiles: list[SearchProfile] | None = None,
    limit: int | None = None,
    search_preset: str | None = None,
    commit: bool = True,
    market_only: bool = False,
    scan=None,
) -> IngestStats:
    """Сбор тендеров с icetrade.by.

    Поддерживает динамический сбор по ключевым словам профилей (profiles),
    предопределенные поиски (search_preset='hvac-vitebsk') или общий список.
    """
    from worker.sources.icetrade_by import (
        BASE_URL as ICETRADE_BASE_URL,
        fetch_hvac_vitebsk_tenders as fetch_icetrade_hvac,
        fetch_tenders as fetch_icetrade,
        fetch_dynamic_tenders as fetch_icetrade_dynamic,
    )

    source = get_or_create_source(
        session,
        "icetrade_by",
        "icetrade.by",
        ICETRADE_BASE_URL,
    )

    if isinstance(scan, vitebsk_pilot.RegionalScan):
        items = fetch_icetrade_dynamic(scan.profiles(), limit=limit, balanced=True, scan=scan)
    elif profiles is not None:
        searches = market_search_profiles(profiles, targeted=True) if market_only else profiles
        items = fetch_icetrade_dynamic(searches, limit=limit, balanced=market_only,
                                       **({"scan": scan} if scan is not None else {}))
    elif search_preset == "hvac-vitebsk":
        items = fetch_icetrade_hvac(limit=limit)
    elif search_preset is None:
        items = fetch_icetrade(limit=limit)
    else:
        raise ValueError(f"Unknown icetrade search preset: {search_preset}")

    created = 0
    updated = 0
    matches = 0

    for item in items:
        tender, was_created = upsert_tender(
            session, source, item, regional_scan=isinstance(scan, vitebsk_pilot.RegionalScan),
        )
        if tender is None:
            continue

        if was_created:
            created += 1
        else:
            updated += 1

        if profiles is not None:
            matches += _route_source_notice(session, tender, was_created, "icetrade_by", profiles if market_only else None)

    if profiles is not None and not market_only and not session.info.get("queue_details"):
        run_ai_analysis_for_new_matches(session, "icetrade_by")

    if commit:
        session.commit()

    return IngestStats(
        fetched=len(items),
        created=created,
        updated=updated,
        matches=matches,
    )


def ingest_butb_tenders(
    session: Session,
    *,
    profiles: list[SearchProfile] | None = None,
    limit: int | None = None,
    commit: bool = True,
    market_only: bool = False,
    scan=None,
) -> IngestStats:
    """Сбор тендеров с БУТБ (zakupki.butb.by)."""
    from worker.sources.butb_by import (
        BASE_URL as BUTB_BASE_URL,
        fetch_market_tenders as fetch_butb_market,
        fetch_tenders as fetch_butb,
        fetch_tenders_for_profiles as fetch_butb_dynamic,
    )

    source = get_or_create_source(
        session,
        "butb_by",
        "butb.by",
        BUTB_BASE_URL,
    )

    if isinstance(scan, vitebsk_pilot.RegionalScan):
        items = fetch_butb_market(scan.profiles(), limit=limit, vitebsk_pilot=True)
    elif market_only and profiles is not None:
        items = fetch_butb_market(market_search_profiles(profiles), limit=limit)
    elif profiles is not None:
        items = fetch_butb_dynamic(profiles, limit=limit)
    else:
        items = fetch_butb(limit=limit)

    created = 0
    updated = 0
    matches = 0

    for item in items:
        tender, was_created = upsert_tender(session, source, item)
        if tender is None:
            continue

        if was_created:
            created += 1
        else:
            updated += 1

        if profiles is not None:
            matches += _route_source_notice(session, tender, was_created, "butb_by", profiles if market_only else None)

    if profiles is not None and not market_only:
        run_ai_analysis_for_new_matches(session, "butb_by")

    if commit:
        session.commit()

    return IngestStats(
        fetched=len(items),
        created=created,
        updated=updated,
        matches=matches,
    )


def ingest_gias_tenders(
    session: Session,
    *,
    profiles: list[SearchProfile] | None = None,
    limit: int | None = None,
    commit: bool = True,
    market_only: bool = False,
    scan=None,
) -> IngestStats:
    """Сбор тендеров с ГИАС (gias.by)."""
    from worker.sources.gias_by import (
        BASE_URL as GIAS_BASE_URL,
        fetch_market_tenders as fetch_gias_market,
        fetch_tenders as fetch_gias,
        fetch_tenders_for_profiles as fetch_gias_dynamic,
    )

    source = get_or_create_source(
        session,
        "gias_by",
        "gias.by",
        GIAS_BASE_URL,
    )

    if isinstance(scan, vitebsk_pilot.RegionalScan):
        items = fetch_gias_market(scan.profiles(), limit=limit, vitebsk_pilot=True)
    elif market_only and profiles is not None:
        items = fetch_gias_market(market_search_profiles(profiles), limit=limit)
    elif profiles is not None:
        items = fetch_gias_dynamic(profiles, limit=limit)
    else:
        items = fetch_gias(limit=limit, scan=scan) if scan else fetch_gias(limit=limit)

    created = 0
    updated = 0
    matches = 0

    for item in items:
        tender, was_created = upsert_tender(session, source, item)
        if tender is None:
            continue

        if was_created:
            created += 1
        else:
            updated += 1

        if profiles is not None:
            if market_only:
                matches += score_tender(session, tender, profiles=profiles)
            else:
                matches += score_tender(session, tender)

    if profiles is not None and not market_only:
        run_ai_analysis_for_new_matches(session, "gias_by")

    if commit:
        session.commit()

    return IngestStats(
        fetched=len(items),
        created=created,
        updated=updated,
        matches=matches,
    )


def get_pending_ai_analysis_max_id(session: Session, source_code: str) -> int | None:
    """Return the upper ID boundary for one stable pending-analysis snapshot."""
    stmt = (
        select(func.max(TenderMatch.id))
        .join(TenderMatch.tender)
        .join(Tender.source)
        .where(
            TenderSource.code == source_code,
            TenderMatch.status == "new",
            TenderMatch.ai_relevance.is_(None),
            TenderMatch.profile_id.not_in(isolated_market_profile_ids()),
        )
    )
    return session.execute(stmt).scalar_one_or_none()


def resolve_profile_niche(profile: SearchProfile) -> str:
    """Use the profile's own niche; never assume an unrelated HVAC preset."""
    from belzakupki_db.presets import PRESETS

    explicit = (profile.niche_description or "").strip()
    if explicit:
        return explicit
    preset = PRESETS.get((profile.preset_code or "").strip(), {})
    description = (preset.get("description") or "").strip()
    if description:
        return description
    keywords = [word.strip() for word in (profile.keywords or []) if word.strip()]
    if keywords:
        return "Поиск тендеров по ключевым словам: " + ", ".join(keywords)
    return "Общий поиск тендеров без заданной отраслевой специализации"


def _original_for_analysis(canonical, name, url, path, *, cache_only=False):
    """Reuse only an exact public file. Redirects and partial downloads fail closed."""
    from contextlib import closing
    from worker.document_transport import download_document

    ident = document_id(name, url)
    cached = document_cache.cached_chunks(canonical, ident)
    if cached is None and cache_only:
        raise ValueError("Verified original is not cached")
    stream = cached if cached is not None else download_document(SOURCE_CODE, url, BASE_URL, timeout=20)
    with closing(stream), open(path, "wb") as target:
        for chunk in stream:
            target.write(chunk)
            if target.tell() > 15 * 1024 * 1024:
                raise ValueError("File exceeds AI download limit")
    if cached is not None:
        count(SOURCE_CODE, "document_cached")
    elif document_cache.cache_ready():
        try:
            with open(path, "rb") as downloaded:
                document_cache.store_document(canonical, ident, iter(lambda: downloaded.read(65536), b""))
        except OSError:
            logger.warning("Cannot cache verified original")


def run_ai_analysis_for_new_matches(
    session: Session,
    source_code: str,
    *,
    after_id: int = 0,
    through_id: int | None = None,
) -> AIAnalysisBatch:
    """Запускает двухэтапную ИИ-проверку релевантности тендеров через настроенного ИИ-провайдера.

    Этап 1: Экспресс-анализ метаданных (название, описание, заказчик). Если не подходит -> отклонение.
    Этап 2: Скачивание вложений (.pdf, .docx, .xlsx), извлечение текста и глубокий анализ требований/бюджета.
    """
    # Find matches that are 'new' and don't have AI relevance set yet
    stmt = (
        select(TenderMatch)
        .join(TenderMatch.tender)
        .join(Tender.source)
        .where(
            TenderSource.code == source_code,
            TenderMatch.status == "new",
            TenderMatch.ai_relevance.is_(None),
            TenderMatch.id > after_id,
            TenderMatch.profile_id.not_in(isolated_market_profile_ids()),
        )
        .order_by(TenderMatch.id.asc())
        .limit(AI_ANALYSIS_BATCH_SIZE)
        .with_for_update(of=TenderMatch, skip_locked=True)
    )
    if through_id is not None:
        stmt = stmt.where(TenderMatch.id <= through_id)
    matches = list(session.execute(stmt).scalars())
    if not matches:
        return AIAnalysisBatch(selected_count=0, last_selected_id=None)

    last_selected_id = matches[-1].id

    from worker.analyzer.deepseek_client import is_ai_provider_configured

    analysis_matches = []
    for match in matches:
        if source_code in detail_queue.SOURCES and session.info.get("queue_details"):
            task = session.get(DetailTask, match.tender_id)
            if task and not task.completed_at and task.attempts == 0 and (
                detail_queue.recently_queued(task) and not detail_queue.imminent(match.tender)
            ):
                continue
        if is_ai_provider_configured(match.profile.tenant_id):
            analysis_matches.append(match)
            continue
        match.ai_relevance = True
        match.ai_analysis = {
            "relevant": True,
            "bypassed": True,
            "reason": "ai_not_configured",
            "explanation": (
                "ИИ-анализ отключён: использован результат морфологического скоринга"
            ),
        }
        session.add(match)
    if len(analysis_matches) < len(matches):
        session.flush()
    if not analysis_matches:
        return AIAnalysisBatch(
            selected_count=len(matches),
            last_selected_id=last_selected_id,
        )

    logger.info(f"Running AI analysis for {len(analysis_matches)} new matches from source '{source_code}'...")

    _custom_temp_dir = os.getenv("WORKER_TEMP_DIR")
    temp_dir = _custom_temp_dir or tempfile.mkdtemp(prefix="belzakupki_docs_")
    _temp_dir_managed = not _custom_temp_dir  # True = мы создали, мы и удалим
    if _custom_temp_dir:
        os.makedirs(temp_dir, exist_ok=True)

    from worker.analyzer.text_extractor import extract_text_from_file
    from worker.analyzer.deepseek_client import (
        analyze_relevance_by_metadata,
        analyze_tender_relevance,
    )

    if source_code == "goszakupki_by":
        from worker.sources.goszakupki_by import fetch_tender_attachments
    elif source_code == "icetrade_by":
        from worker.sources.icetrade_by import fetch_tender_attachments
    elif source_code == "butb_by":
        from worker.sources.butb_by import fetch_tender_attachments
    elif source_code != "gias_by":
        logger.error(f"Unknown source code: {source_code}")
        if _temp_dir_managed:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return AIAnalysisBatch(selected_count=0, last_selected_id=None)

    from belzakupki_db.billing import reserve_ai_credit

    for match in analysis_matches:
        tender = match.tender
        logger.info(f"AI Analyzing match {match.id} (Tender: {tender.title})")

        profile = match.profile
        niche_description = resolve_profile_niche(profile)
        keywords = profile.keywords or []
        negative_keywords = profile.negative_keywords or []

        tenant_id = profile.tenant_id
        try:
            with reserve_ai_credit(session, tenant_id) as credit:
                if not credit.available:
                    logger.info(f"AI credits exhausted or subscription expired for tenant {tenant_id}. Bypassing AI analysis for match {match.id}.")
                    match.ai_relevance = True
                    match.ai_analysis = {
                        "relevant": True,
                        "explanation": "Анализ пропущен по лимиту тарифа (морфологический скоринг сохранен)",
                        "bypassed": True,
                        "limit_exceeded": True
                    }
                    session.add(match)
                    session.flush()
                    continue

                guard = guard_for(source_code)
                if guard:
                    guard.ensure_available()
                    if not has_capacity(source_code):
                        count(source_code, "ai_deferred")
                        break
                # Stage 1: Metadata-based relevance check
                metadata_analysis = analyze_relevance_by_metadata(
                    title=tender.title,
                    customer=tender.customer_name or "Не указан",
                    niche_description=niche_description,
                    keywords=keywords,
                    negative_keywords=negative_keywords,
                    description=tender.description,
                    tenant_id=tenant_id,
                )

                if metadata_analysis is None:
                    logger.warning(f"AI metadata analysis returned None for match {match.id}. Skipping for now.")
                    continue

                is_relevant = metadata_analysis.get("relevant", False)
                if not is_relevant:
                    logger.info(f"Tender {tender.id} rejected by AI Stage 1 (metadata). Explanation: {metadata_analysis.get('explanation')}")
                    match.ai_relevance = False
                    match.ai_analysis = {
                        "relevant": False,
                        "explanation": metadata_analysis.get("explanation", "Отклонено на этапе проверки метаданных"),
                        "stage": 1,
                        "provider": metadata_analysis.get("provider"),
                        "model": metadata_analysis.get("model"),
                    }
                    match.status = MatchStatus.REJECTED_BY_AI
                    session.add(match)
                    session.flush()
                    credit.consumed = True
                    continue

                # Stage 2: Deep check with documents
                # 1. Fetch attachments
                attachments = None
                if source_code in detail_queue.SOURCES:
                    receipt = session.get(DetailTask, tender.id)
                    if detail_queue.fresh(receipt, tender, datetime.now(timezone.utc)):
                        stored = (tender.raw_data or {}).get("attachments")
                        incomplete = (source_code == SOURCE_CODE and
                                      (tender.raw_data or {}).get("original_inventory_complete") is False)
                        if isinstance(stored, list) and not incomplete:
                            attachments = stored
                if source_code == "gias_by":
                    # Discovery and downloads belong to recovery. The paid CRM
                    # pipeline can read verified public bytes even during a pause.
                    raw = tender.raw_data or {}
                    key = original_url(source_code, tender.url, tender.external_id, raw)
                    attachments = [f for f in registry_files(tender.url, tender.external_id, raw)
                                   if document_cache.has_document(tender.url, document_id(f["name"], f["url"]))]
                    if key:
                        files = verified_files(key, raw.get("attachments"), raw["raw_data"].get("links"))
                        attachments.extend(f for f in files if document_cache.has_document(
                            key, document_id(f["name"], f["url"])))
                elif attachments is None:
                    attachments = fetch_tender_attachments(tender.url)
                logger.info(f"Found {len(attachments)} attachments for tender {tender.id}")

                raw_data = dict(tender.raw_data or {})
                if source_code != "gias_by" and (attachments or not raw_data.get("attachments")):
                    if source_code == SOURCE_CODE:
                        raw_data = preserve_files(tender.url, {**raw_data, "attachments": attachments}, raw_data)
                    else:
                        raw_data["attachments"] = attachments
                tender.raw_data = raw_data
                session.add(tender)

                text_content = ""
                if not attachments:
                    logger.info(f"No attachments found for tender {tender.id}. Analyzing description/title.")
                    text_content = tender.description or tender.title
                else:
                    text_parts = []
                    attachments_to_process = attachments[:ATTACHMENTS_PER_TENDER_LIMIT]
                    if len(attachments) > len(attachments_to_process):
                        logger.warning(
                            "Tender {} has {} attachments; processing is capped at {}",
                            tender.id,
                            len(attachments),
                            ATTACHMENTS_PER_TENDER_LIMIT,
                        )
                    accumulated_text_chars = 0
                    for idx, att in enumerate(attachments_to_process):
                        file_name = att["name"]
                        file_url = att["url"]

                        clean_name = "".join(c for c in file_name if c.isalnum() or c in (".", "_", "-")).strip()
                        if not clean_name:
                            clean_name = f"doc_{idx}"

                        local_path = os.path.join(temp_dir, f"{tender.id}_{idx}_{clean_name}")

                        # Download
                        try:
                            canonical = original_url(source_code, tender.url, tender.external_id, raw_data)
                            if source_code == "gias_by" and att in registry_files(tender.url, tender.external_id, raw_data):
                                _original_for_analysis(tender.url, file_name, file_url, local_path, cache_only=True)
                            elif canonical and verified_files(canonical, [att]):
                                _original_for_analysis(canonical, file_name, file_url, local_path,
                                                       cache_only=source_code == "gias_by")
                            elif source_code == "gias_by":
                                raise ValueError("Unverified GIAS file")
                            else:
                                if source_code == "goszakupki_by":
                                    from worker.sources.goszakupki_by import build_headers, should_verify_ssl
                                    verify = should_verify_ssl()
                                    headers = build_headers()
                                elif source_code == "butb_by":
                                    from worker.sources.butb_by import should_verify_ssl, USER_AGENT
                                    verify = should_verify_ssl()
                                    headers = {"User-Agent": USER_AGENT}
                                else:
                                    from worker.sources.icetrade_by import build_headers, should_verify_ssl
                                    verify = should_verify_ssl()
                                    headers = build_headers()

                                with httpx.Client(
                                    follow_redirects=True, headers=headers, verify=verify, timeout=20,
                                    **source_client_options(source_code, "document"),
                                ) as client:
                                    if guard:
                                        guard.ensure_available()
                                    if source_code == "goszakupki_by":
                                        warmup = client.get("https://goszakupki.by")
                                        guard.check_response(warmup)
                                        guard.ensure_available()
                                    elif source_code == "butb_by":
                                        client.get("https://zakupki.butb.by/")

                                    MAX_SIZE_LIMIT = 15 * 1024 * 1024
                                    with client.stream("GET", file_url) as r:
                                        if guard:
                                            guard.check_response(r)
                                        r.raise_for_status()
                                        content_length = r.headers.get("Content-Length")
                                        if content_length and int(content_length) > MAX_SIZE_LIMIT:
                                            raise ValueError(f"File size exceeds limit: {content_length} bytes")

                                        total_bytes = 0
                                        with open(local_path, "wb") as f:
                                            for chunk in r.iter_bytes(chunk_size=8192):
                                                if guard and not total_bytes:
                                                    guard.check_response(r, prefix=chunk)
                                                total_bytes += len(chunk)
                                                if total_bytes > MAX_SIZE_LIMIT:
                                                    raise ValueError("File size exceeded limit of 15 MB during download")
                                                f.write(chunk)

                            file_text = extract_text_from_file(local_path)
                            if file_text:
                                heading = f"--- File: {file_name} ---\n"
                                remaining_chars = max(
                                    AI_DOCUMENT_TEXT_LIMIT
                                    - accumulated_text_chars
                                    - len(heading),
                                    0,
                                )
                                if remaining_chars:
                                    bounded_file_text = file_text[:remaining_chars]
                                    text_parts.append(f"{heading}{bounded_file_text}")
                                    accumulated_text_chars += len(heading) + len(
                                        bounded_file_text
                                    )
                            
                                from belzakupki_db.models import TenderDocument
                                # Save to TenderDocument, update if already exists
                                doc = session.query(TenderDocument).filter(
                                    TenderDocument.tender_id == tender.id,
                                    TenderDocument.file_name == file_name
                                ).first()
                                if doc:
                                    doc.content = file_text
                                else:
                                    doc = TenderDocument(
                                        tender_id=tender.id,
                                        file_name=file_name,
                                        content=file_text
                                    )
                                    session.add(doc)
                                session.flush()
                        except SourceBlocked:
                            raise
                        except Exception as e:
                            logger.warning(f"Failed to download/extract file {file_name}: {e}")
                        finally:
                            if os.path.exists(local_path):
                                os.remove(local_path)

                    text_content = "\n\n".join(text_parts)[:AI_DOCUMENT_TEXT_LIMIT]

                if source_code == "gias_by":
                    lots = (tender.raw_data or {}).get("lots") or []
                    names = [str(lot["name"]) for lot in lots[:100] if isinstance(lot, dict) and lot.get("name")]
                    context = "\n".join([tender.description or tender.title, *names])[:AI_DOCUMENT_TEXT_LIMIT // 3]
                    text_content = (context + ("\n" + text_content if attachments and text_parts else ""))[:AI_DOCUMENT_TEXT_LIMIT]

                # Analyze
                analysis = analyze_tender_relevance(
                    tenant_id=tenant_id,
                    title=tender.title,
                    customer=tender.customer_name or "Не указан",
                    documents_text=text_content or tender.title,
                    niche_description=niche_description,
                    keywords=keywords,
                    negative_keywords=negative_keywords,
                )

                if analysis is not None:
                    match.ai_relevance = analysis.get("relevant", False)
                    match.ai_analysis = analysis
                    if not match.ai_relevance:
                        logger.info(f"Tender {tender.id} rejected by AI. Setting status to 'rejected_by_ai'.")
                        match.status = MatchStatus.REJECTED_BY_AI
                    else:
                        logger.info(f"Tender {tender.id} approved by AI. Keeping status 'new'.")
                    credit.consumed = True
                else:
                    logger.warning(f"AI analysis returned None for match {match.id}")

                session.add(match)
                session.flush()

        except SourceBlocked:
            # The credit savepoint rolls back. Retry unresolved matches after
            # recovery without paying for the same metadata on every poll.
            logger.info("Deferring AI analysis for paused source {}", source_code)
            break
        except Exception as e:
            logger.error(f"Error during AI analysis of match {match.id}: {e}")

    if _temp_dir_managed:
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass

    return AIAnalysisBatch(
        selected_count=len(matches),
        last_selected_id=last_selected_id,
    )


def _pending_results(now: datetime):
    """Use one eligibility predicate for both the snapshot and every chunk."""
    completed_statuses = (
        "closed", "canceled", "manque", "завершен", "отменен",
        "не состоялся", "признан несостоявшимся", "отменена",
    )
    # A decision to participate outlives the discovery window. Never infer
    # participation solely from a broad market match or the age of a listing.
    tracked = or_(
        TenderMatch.status.in_((MatchStatus.ACCEPTED, MatchStatus.IN_WORK, MatchStatus.PROPOSAL_SENT)),
        func.trim(TenderMatch.crm_deal_id) != "",
    )
    recent = and_(
        SearchProfile.is_active.is_(True),
        TenderMatch.profile_id.not_in(isolated_market_profile_ids()),
        TenderMatch.ai_relevance.is_not(False),
        TenderMatch.status.in_((MatchStatus.NEW, MatchStatus.PROCESSED, MatchStatus.EXPIRED)),
    )
    matches = (
        select(TenderMatch.tender_id).join(SearchProfile)
        .where(TenderMatch.status.not_in((MatchStatus.WON, MatchStatus.LOST)))
    )
    return (
        select(Tender).join(TenderSource).outerjoin(TenderResult)
        .where(TenderSource.code.in_(("goszakupki_by", "icetrade_by")),
               TenderSource.is_active.is_(True),
               TenderResult.id.is_(None),
               Tender.deadline_at < now,
               Tender.status.notin_(completed_statuses),
               or_(Tender.id.in_(matches.where(tracked)),
                   and_(Tender.deadline_at >= now - timedelta(days=14),
                        Tender.id.in_(matches.where(recent)))))
    )


def get_pending_results_max_id(session: Session) -> int | None:
    """Return the upper ID boundary for one pending results snapshot."""
    stmt = _pending_results(datetime.now(timezone.utc)).with_only_columns(func.max(Tender.id))
    return session.execute(stmt).scalar_one_or_none()


def check_results_for_active_tenders(
    session: Session,
    *,
    after_id: int = 0,
    through_id: int | None = None,
    limit: int | None = None,
) -> ResultsCheckBatch:
    """Проверяет результаты прошедших тендеров, у которых наступил дедлайн, и обновляет их статусы."""
    from datetime import datetime, timezone
    import worker.sources.goszakupki_by as gk
    import worker.sources.icetrade_by as it

    batch_limit = RESULTS_CHECK_BATCH_SIZE if limit is None else limit
    if batch_limit < 1:
        raise ValueError("Results batch limit must be positive")
    now = datetime.now(timezone.utc)
    
    # Ищем тендеры с прошедшим дедлайном, которые не находятся в конечном статусе
    stmt = (
        _pending_results(now)
        .where(Tender.id > after_id)
        .order_by(Tender.id.asc())
        .limit(batch_limit)
    )
    if through_id is not None:
        stmt = stmt.where(Tender.id <= through_id)
    
    active_tenders = session.scalars(stmt).all()
    logger.info(f"Found {len(active_tenders)} active expired tenders to check for results.")
    if not active_tenders:
        return ResultsCheckBatch(selected_count=0, last_selected_id=None)

    last_selected_id = active_tenders[-1].id
    
    for tender in active_tenders:
        code = tender.source.code
        redis = session.info.get("results_redis")
        retry = f"belzakupki:results:missing:{tender.id}"
        if redis is not None and (redis.get(retry) or guard_for(code).requires_probe(redis)
                                  or not has_capacity(code, maintenance=True)):
            count(code, "result_skipped")
            continue
        logger.info(f"Checking results for tender {tender.id} ({tender.url})...")
        try:
            result_data = None
            if "goszakupki.by" in tender.url:
                result_data = gk.fetch_tender_result(tender.url)
            elif "icetrade.by" in tender.url:
                result_data = it.fetch_tender_result(tender.url)
                
            if result_data:
                # A malformed protocol must not poison the session for the rest
                # of this bounded batch.  The savepoint also rolls back the
                # tender status if its result cannot be stored.
                with session.begin_nested():
                    tender_status = result_data.get("status", "Состоялась")
                    tender.status = tender_status

                    # Convert Decimal to float for JSON compatibility in raw_result_data
                    from decimal import Decimal
                    raw_result_data = dict(result_data)
                    if isinstance(raw_result_data.get("contract_price"), Decimal):
                        raw_result_data["contract_price"] = float(raw_result_data["contract_price"])

                    # Сохраняем или обновляем результат закупки
                    res_stmt = select(TenderResult).where(TenderResult.tender_id == tender.id)
                    db_result = session.scalars(res_stmt).first()

                    if not db_result:
                        db_result = TenderResult(
                            tender_id=tender.id,
                            status=tender_status,
                            winner_name=result_data.get("winner_name"),
                            winner_unp=result_data.get("winner_unp"),
                            contract_price=result_data.get("contract_price"),
                            currency=result_data.get("currency"),
                            raw_result_data=raw_result_data
                        )
                        session.add(db_result)
                    else:
                        db_result.status = tender_status
                        db_result.winner_name = result_data.get("winner_name")
                        db_result.winner_unp = result_data.get("winner_unp")
                        db_result.contract_price = result_data.get("contract_price")
                        db_result.currency = result_data.get("currency")
                        db_result.raw_result_data = raw_result_data

                    session.flush()
                    logger.info(f"Successfully saved result for tender {tender.id}: status={tender_status}, winner={db_result.winner_name}, price={db_result.contract_price}")
            else:
                if redis is not None:
                    redis.set(retry, "1", ex=6 * 3600)
                logger.info(f"No result protocol found yet for tender {tender.id} ({tender.url})")
        except SourceBlocked:
            # Leave results unresolved for the next scan after recovery.
            continue
        except Exception as e:
            logger.error(f"Failed to check results for tender {tender.id}: {e}")
            
    session.commit()
    return ResultsCheckBatch(
        selected_count=len(active_tenders),
        last_selected_id=last_selected_id,
    )
