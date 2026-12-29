from __future__ import annotations

import re
from collections.abc import Iterable
from time import monotonic
from typing import Any
from datetime import datetime, timezone
from loguru import logger
import httpx

from worker.sources import vitebsk
from worker.sources.base import select_search_results
from worker.sources.goszakupki_scan import FEED_SCAN_LIMIT, PAGE_SIZE, OffsetScan

BASE_URL = "https://gias.by"
SEARCH_API_URL = f"{BASE_URL}/search/api/v1/search/purchases"
DETAIL_API_URL = f"{BASE_URL}/purchase/api/v1/purchase"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
_HEADERS = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}

GIAS_PROCEDURE_TYPES = {
    1: "открытый конкурс",
    2: "электронный аукцион",
    3: "процедура запроса ценовых предложений",
    4: "процедура закупки из одного источника",
    5: "биржевые торги",
    6: "двухэтапный конкурс",
    7: "конкурс с ограниченным участием",
    8: "процедура закупки из одного источника на ЭТП",
}


def should_verify_ssl() -> bool:
    return True


def extract_region_fallback(item: dict) -> str | None:
    """Extracts canonical region code from customer name/location text as fallback."""
    org = item.get("organizator") or {}
    location = org.get("location") or ""
    name = org.get("name") or ""
    text = (name + " " + location).lower()
    
    if "брест" in text:
        return "1"
    if "витеб" in text:
        return "2"
    if "гоме" in text:
        return "3"
    if "гродн" in text:
        return "4"
    if "могил" in text:
        return "7"
    if "минс" in text or "белфармация" in text or "белмедтехника" in text or "белжелдорснаб" in text:
        if "област" in text or "район" in text:
            return "6"
        return "5"
    return None


def map_gias_tender(item: dict, detail: dict | None = None) -> dict:
    """Maps the raw JSON items from GIAS search/detail to canonical procurement data format."""
    purchase_gias_id = item.get("purchaseGiasId")
    detail_complete = bool(
        detail and purchase_gias_id and str(detail.get("purchaseGiasId")) == str(purchase_gias_id)
    )
    d = detail if detail_complete else item
    external_id = str(purchase_gias_id)
    
    title = d.get("title") or item.get("title")
    org = d.get("organizator") or item.get("organizator") or {}
    customer_name = org.get("name")
    url = f"{BASE_URL}/gias/#/purchase/current/{purchase_gias_id}"
    status = d.get("stateName") or item.get("stateName")
    
    tender_form = d.get("tenderForm")
    procedure_type = GIAS_PROCEDURE_TYPES.get(tender_form, "Не указана")
    
    # 1. Map source_number
    source_number = d.get("publicPurchaseNumber") or item.get("publicPurchaseNumber")
    
    # 2. Map attachments
    attachments = []
    for link in (d.get("links") or []):
        if link and link.get("link"):
            attachments.append({
                "name": link.get("name") or link.get("description") or "Документ",
                "url": link.get("link")
            })
            
    # 3. Map lots
    raw_lots = d.get("lots")
    lot_rows = [lot for lot in raw_lots if isinstance(lot, dict)] if isinstance(raw_lots, list) else []
    lots = []
    for lot in lot_rows:
        unit_name = lot.get("unit", {}).get("name") if lot.get("unit") else ""
        volume = lot.get("volume")
        qty_str = f"{volume} {unit_name}".strip() if volume is not None else unit_name
        
        okrb_list = lot.get("codeOKPB") or []
        okrb_str = ", ".join(str(o) for o in okrb_list)
        
        lots.append({
            "number": str(lot.get("lotNumber") or ""),
            "name": lot.get("titleLot"),
            "quantity": qty_str,
            "estimated_value": lot.get("price"),
            "okrb": okrb_str,
            "delivery_place": _delivery_place(lot),
        })
        
    # 4. Map contacts
    contacts = None
    contact_org = d.get("contactOrganizer")
    if contact_org:
        if isinstance(contact_org, dict):
            contacts = {
                "name": contact_org.get("name") or contact_org.get("fullName") or "",
                "phone": contact_org.get("phone") or contact_org.get("telephone") or "",
                "email": contact_org.get("email") or ""
            }
        else:
            contacts = {"name": str(contact_org), "phone": "", "email": ""}
            
    # 5. Map delivery terms
    deliveries = {lot["delivery_place"] for lot in lots if lot["delivery_place"]}
    delivery_terms = ", ".join(sorted(list(deliveries))) if deliveries else None
    
    # 6. Map payment terms and funding source
    funding_sources = set()
    for lot in lot_rows:
        for fs in (lot.get("financeSource") or []):
            if fs and fs.get("budgetCost", 0) > 0:
                funding_sources.add("Бюджетные средства")
            if fs and (fs.get("fundCost", 0) > 0 or fs.get("innerCost", 0) > 0):
                funding_sources.add("Собственные/Внебюджетные средства")
    funding_source = " + ".join(sorted(list(funding_sources))) if funding_sources else "Не указан"
    
    payment_terms = "см. документацию" if attachments else None
    
    sum_lot_obj = d.get("sumLot") or item.get("sumLot") or {}
    estimated_value = sum_lot_obj.get("sumLot")
    if estimated_value is not None:
        estimated_value = float(estimated_value)
    
    currency = d.get("codeCurrencyToEtp")
    if currency == "933":
        currency = "BYN"
    elif not currency:
        currency = "BYN"
        
    dt_create = d.get("dtCreate") or item.get("dtCreate")
    published_at = None
    if dt_create:
        published_at = datetime.fromtimestamp(dt_create / 1000, tz=timezone.utc)
        
    request_date = d.get("requestDate") or item.get("requestDate")
    deadline_at = None
    if request_date:
        deadline_at = datetime.fromtimestamp(request_date / 1000, tz=timezone.utc)
        
    gias_region = d.get("region")
    region = None
    if gias_region is not None:
        gias_region_str = str(gias_region)
        gias_to_canonical = {
            "1": "1",
            "2": "2",
            "3": "3",
            "4": "4",
            "5": "6",  # Минская обл.
            "6": "7",  # Могилевская обл.
            "7": "5"   # г. Минск
        }
        region = gias_to_canonical.get(gias_region_str)
        
    if not region:
        region = extract_region_fallback(d)
        
    return {
        "external_id": external_id,
        "source_number": source_number,
        "title": title,
        "customer_name": customer_name,
        "url": url,
        "status": status,
        "procedure_type": procedure_type,
        "funding_source": funding_source,
        "estimated_value": estimated_value,
        "currency": currency,
        "published_at": published_at,
        "deadline_at": deadline_at,
        "region": region,
        "attachments": attachments,
        "contacts": contacts,
        "delivery_terms": delivery_terms,
        "payment_terms": payment_terms,
        "lots": lots,
        "gias_detail_complete": detail_complete,
        "lot_inventory_complete": bool(detail_complete and lots and len(lots) == len(raw_lots)),
        "raw_data": d
    }


def _delivery_place(lot: dict) -> str:
    value = lot.get("deliveryLot")
    return value.strip() if isinstance(value, str) else ""


class GiasScan(OffsetScan):
    """The scheduled global list has its own cursor, independent of profile searches."""

    def __init__(self, redis):
        super().__init__(redis, key="belzakupki:gias:scan:v1:feed", label="GIAS")


def _search_page(
    client: httpx.Client, page_size: int, *, title: str | None = None, page: int = 0,
) -> tuple[list[dict], bool]:
    payload = {"page": page, "pageSize": page_size, "sortField": "dtCreate", "sortOrder": "DESC"}
    if title:
        payload["title"] = title
    response = client.post(SEARCH_API_URL, json=payload)
    response.raise_for_status()
    data = response.json()
    items = data["content"]
    if items is None and title:
        return [], False
    if not isinstance(items, list) or data.get("number", page) != page:
        raise ValueError("Invalid GIAS search results")
    if isinstance(data.get("last"), bool):
        more = not data["last"]
    elif isinstance(data.get("totalPages"), int):
        more = page + 1 < data["totalPages"]
    elif isinstance(data.get("totalElements"), int):
        more = (page + 1) * page_size < data["totalElements"]
    else:
        more = len(items) == page_size
    return items, more


def _scan_page(client: httpx.Client, page: int) -> tuple[list[dict], bool]:
    # The shared scan uses one-based offsets, the GIAS API starts at zero.
    items, more = _search_page(client, PAGE_SIZE, page=page - 1)
    if more and len(items) != PAGE_SIZE:
        raise ValueError("Incomplete GIAS page")
    rows = []
    for item in items:
        if not isinstance(item, dict) or not item.get("purchaseGiasId"):
            raise ValueError("GIAS search row has no purchase ID")
        rows.append({"external_id": str(item["purchaseGiasId"]), "item": item})
    return rows, more


def _request_detail(client: httpx.Client, item: dict) -> dict:
    purchase_id = str(item["purchaseGiasId"])
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", purchase_id):
        raise ValueError("Invalid GIAS purchase ID")
    response = client.get(f"{DETAIL_API_URL}/{purchase_id}")
    response.raise_for_status()
    detail = response.json()
    if not isinstance(detail, dict) or str(detail.get("purchaseGiasId")) != purchase_id:
        raise ValueError("GIAS detail does not identify the requested purchase")
    return map_gias_tender(item, detail)


def fetch_detail(external_id: str) -> dict:
    """Refresh one saved identity. Never substitute a search row on failure."""
    if not isinstance(external_id, str) or not re.fullmatch(
        r"[0-9]{1,128}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", external_id, re.I,
    ):
        raise ValueError("Invalid GIAS purchase ID")
    with httpx.Client(follow_redirects=False, headers=_HEADERS, timeout=6, verify=should_verify_ssl()) as client:
        return _request_detail(client, {"purchaseGiasId": external_id})


_detail_paused_until = 0.0


def detail_paused():
    # The global ingest and recovery run in the same RQ work horse.
    return monotonic() < _detail_paused_until


def _read_details(client: httpx.Client, items: Iterable[dict]) -> list[dict]:
    # Use one connection pool and serial GETs. When the detail endpoint is
    # unavailable, retain the listings for a later targeted detail refresh.
    global _detail_paused_until
    results = []
    failures = 0
    for item in items:
        if failures < 3:
            try:
                results.append(_request_detail(client, item))
                failures = 0
                continue
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                failures += 1
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {403, 429}:
                    failures = 3
                    _detail_paused_until = monotonic() + 3600
                logger.warning("GIAS detail unavailable: {}; using search fallback", type(exc).__name__)
        results.append(map_gias_tender(item))
    return results


def fetch_tenders(
    limit: int | None = None,
    *,
    verify_ssl: bool | None = None,
    scan: GiasScan | None = None,
) -> list[dict]:
    """Collect whole pages for the scheduler, retaining the single-page CLI contract."""
    verify = should_verify_ssl() if verify_ssl is None else verify_ssl
    with httpx.Client(follow_redirects=False, headers=_HEADERS, timeout=6, verify=verify) as client:
        if scan is not None:
            rows = scan.collect(
                [None], lambda _, page: _scan_page(client, page),
                limit=FEED_SCAN_LIMIT if limit is None else limit, balanced=False,
            )
            return _read_details(client, (row["item"] for row in rows))
        page_size = limit if limit is not None and limit > 0 else 50
        items, _ = _search_page(client, page_size)
        return _read_details(client, (item for item in items[:limit] if item.get("purchaseGiasId")))


def _eligible_vitebsk(row: dict, titles: list[str], *, confirmed_listing: bool = False) -> bool:
    # Search results often omit the numeric code. Prefer the leading city
    # or oblast over street names such as «Минск, ул. Витебская».
    raw = row["raw_data"]
    if raw.get("region") is None:
        org = raw.get("organizator") or {}
        location = (org.get("location") or "").strip()
        row["region"] = extract_region_fallback({"organizator": {"name": org.get("name")}})
        for segment in location.split(","):
            if re.search(r"\b(?:ул|улица|проспект|пер|переулок|шоссе|пр-т)\b", segment, re.I):
                break
            region = "2" if vitebsk.locality(segment) else extract_region_fallback(
                {"organizator": {"location": segment}})
            if region:
                row["region"] = region
                break
    return vitebsk.eligible(row, titles, confirmed_listing=confirmed_listing)


def fetch_market_tenders(
    profiles: Iterable[Any], limit: int | None = None, *, verify_ssl: bool | None = None,
    vitebsk_pilot: bool = False,
) -> list[dict]:
    """Search HVAC terms at the source and read details only for the selected notices."""
    titles = vitebsk.search_terms(profiles, vitebsk_pilot=vitebsk_pilot)
    limit = 20 if limit is None else limit
    if not titles or limit <= 0:
        return []
    verify = should_verify_ssl() if verify_ssl is None else verify_ssl
    with httpx.Client(follow_redirects=True, headers=_HEADERS, timeout=30, verify=verify) as client:
        pages = (
            [{"external_id": str(item["purchaseGiasId"]), "item": item}
             for item in _search_page(client, limit, title=title)[0] if item.get("purchaseGiasId")
             and (not vitebsk_pilot or _eligible_vitebsk(map_gias_tender(item), titles))]
            for title in titles
        )
        selected = select_search_results(pages, limit, balanced=True)
        rows = _read_details(client, (row["item"] for row in selected))
        if vitebsk_pilot:
            return [row for row in rows if _eligible_vitebsk(row, titles, confirmed_listing=True)]
        return rows


def fetch_tenders_for_profiles(
    profiles: Iterable[Any],
    limit: int | None = None,
    *,
    verify_ssl: bool | None = None,
) -> list[dict]:
    """Fetches tenders from GIAS and filters them locally for profiles."""
    all_tenders = fetch_tenders(verify_ssl=verify_ssl)
    
    matched: list[dict] = []
    seen: set[str] = set()
    
    for profile in profiles:
        keywords = [kw.lower() for kw in (profile.keywords or [])]
        neg_keywords = [kw.lower() for kw in (profile.negative_keywords or [])]
        
        for t in all_tenders:
            ext_id = t["external_id"]
            if ext_id in seen:
                continue
                
            if profile.regions and t["region"] not in profile.regions:
                continue
                
            title_lower = t["title"].lower()
            has_positive = any(kw in title_lower for kw in keywords) if keywords else True
            has_negative = any(kw in title_lower for kw in neg_keywords) if neg_keywords else False
            
            if has_positive and not has_negative:
                seen.add(ext_id)
                matched.append(t)
                
                if limit is not None and len(matched) >= limit:
                    return matched
                    
    return matched
