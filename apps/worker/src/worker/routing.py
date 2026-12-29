from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from belzakupki_db.models import Tender
from worker import detail_queue
from worker.ingest import score_tender, enrich_tender_if_needed
from worker.resource_limits import positive_int_env


ROUTING_BATCH_SIZE = positive_int_env("WORKER_ROUTING_BATCH_SIZE", 100)


def get_pending_routing_max_id(session: Session) -> int | None:
    return session.scalar(select(func.max(Tender.id)).where(Tender.is_matched_checked.is_(False)))


def get_pending_routing_min_id(session: Session, *, through_id: int) -> int | None:
    return session.scalar(select(func.min(Tender.id)).where(
        Tender.is_matched_checked.is_(False), Tender.id <= through_id,
    ))


def run_local_profile_routing(session: Session, *, through_id: int | None = None) -> int:
    """
    Проверяет все новые/необработанные тендеры по активным поисковым профилям.
    При совпадении создает TenderMatch.
    В конце помечает тендеры как проверенные (is_matched_checked = True).
    Обогащение деталями (lots, contacts, etc.) выполняется в отдельных транзакциях.
    through_id ограничивает обработку фиксированным снимком очереди.
    """
    stmt = (
        select(Tender)
        .where(Tender.is_matched_checked.is_(False))
        .order_by(Tender.id.asc())
        .limit(ROUTING_BATCH_SIZE)
    )
    if through_id is not None:
        stmt = stmt.where(Tender.id <= through_id)
    unchecked_tenders = list(session.execute(stmt).scalars())
    
    if not unchecked_tenders:
        logger.info("No unchecked tenders for local routing.")
        return 0
        
    logger.info(f"Routing {len(unchecked_tenders)} unchecked tenders...")
    matched_tenders = []
    matched_count = 0
    
    for tender in unchecked_tenders:
        # score_tender проверяет по всем активным профилям и возвращает количество совпадений
        matches_count = score_tender(session, tender)
        
        matched_count += matches_count
        source_code = tender.source.code if tender.source else "goszakupki_by"
        if session.info.get("queue_details") and source_code in detail_queue.SOURCES:
            detail_queue.schedule(session, tender, source_code, matches_count,
                                  targeted=(tender.raw_data or {}).get("search_vitebsk_pilot") is True)
        elif matches_count > 0:
            matched_tenders.append((tender.id, matches_count, source_code))
            
        tender.is_matched_checked = True
        session.add(tender)
        
    # Сначала коммитим проверку и создание совпадений (быстрая операция без сети)
    session.commit()
    
    # Теперь обогащаем деталями совпавшие тендеры в изолированных транзакциях
    if matched_tenders:
        logger.info(f"Enriching details for {len(matched_tenders)} matched tenders...")
        for tender_id, matches_count, source_code in matched_tenders:
            try:
                # Получаем свежий объект в текущей транзакции
                tender = session.get(Tender, tender_id)
                if tender:
                    enrich_tender_if_needed(session, tender, was_created=True, matches_count=matches_count, source_code=source_code)
                    session.commit()
            except Exception as e:
                session.rollback()
                logger.warning(f"Failed to enrich matched tender {tender_id} details: {e}")
        
    logger.info(f"Local routing complete. Matched {matched_count} profiles.")
    return matched_count
