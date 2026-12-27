"""Publication eligibility shared by the API and offline review."""
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_

from belzakupki_db.models import Tender, TenderSource

PUBLIC_SOURCES = {"goszakupki_by", "gias_by", "icetrade_by", "butb_by"}
OPEN_STATES = {
    "posted", "active", "open", "подача предложений", "подача документов/сведений",
    "подача предложений / документов",
}
_NO_DEADLINE_WINDOW = timedelta(days=30)


def active_market_condition(now: datetime):
    open_state = func.lower(func.trim(Tender.status)).in_(OPEN_STATES)
    fresh = or_(
        Tender.deadline_at > now,
        and_(Tender.deadline_at.is_(None), func.coalesce(Tender.published_at, Tender.created_at) >= now - _NO_DEADLINE_WINDOW),
    )
    return and_(TenderSource.is_active.is_(True), open_state, fresh).label("market_active")
