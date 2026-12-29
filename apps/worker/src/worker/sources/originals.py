"""Public data shared only by exact Goszakupki procedures and their GIAS notices."""
from __future__ import annotations

import hashlib
import re

from worker.sources.canonical import tender_canonical_url

GOS = "goszakupki_by"
GIAS = "gias_by"
BASE = "https://goszakupki.by"


def original_url(code, url, external_id, raw):
    key = tender_canonical_url(code, url, raw)
    if not key or not key.startswith(BASE + "/"):
        return None
    if code == GOS and key == tender_canonical_url(GOS, url, {}) and key.endswith("/" + str(external_id)):
        return key
    if code == GIAS:
        provider = raw.get("raw_data")
        if isinstance(provider, dict) and str(provider.get("purchaseGiasId")) == str(external_id):
            if provider.get("auctionUrl") and tender_canonical_url(GIAS, url, {"raw_data": provider}) == key:
                return key
    return None


def document_id(name: str, url: str) -> str:
    return hashlib.sha256(f"{name}\0{url}".encode()).hexdigest()


def verified_files(key: str, *lists) -> list[dict[str, str]]:
    """Only the public per-procedure file endpoint. No inferred identity from links."""
    path = re.escape(key.replace("/view/", "/get-file/"))
    rule = re.compile(path + r"\?c=detail&f=[0-9]{1,10}&download=1")
    files = {}
    for rows in lists:
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = row.get("url") or row.get("link")
            name = row.get("name") or row.get("description") or "Документ"
            if (isinstance(url, str) and rule.fullmatch(url) and isinstance(name, str)
                    and 0 < len(name.strip()) <= 500 and not re.search(r"[\x00-\x1f\x7f]", name)):
                files.setdefault(url, {"url": url, "name": name.strip()})
    return list(files.values())


def fill_details(raw, details):
    """Fill holes without replacing a complete inventory or staff/provider values."""
    result = dict(raw)
    for field in ("delivery_terms", "payment_terms", "unp", "legal_address", "estimated_value"):
        if result.get(field) in ("", None) and details.get(field) not in ("", None):
            result[field] = details[field]
    contacts = dict(raw["contacts"]) if isinstance(raw.get("contacts"), dict) else {}
    if isinstance(details.get("contacts"), dict):
        for field in ("phone", "email", "name"):
            if not contacts.get(field) and details["contacts"].get(field):
                contacts[field] = details["contacts"][field]
    if contacts:
        result["contacts"] = contacts
    if not result.get("lot_inventory_complete") and details.get("lot_inventory_complete") and details.get("lots"):
        result.update(lots=details["lots"], lot_inventory_complete=True)
    return result


def preserve_files(key, incoming, previous):
    if not incoming.get("attachments") and previous.get("attachments"):
        incoming["attachments"] = previous["attachments"]
    if key:
        saved = verified_files(key, previous.get("attachments"))
        current = verified_files(key, incoming.get("attachments"))
        present = {row["url"] for row in current}
        missing = [row for row in saved if row["url"] not in present]
        if missing:
            incoming["attachments"] = [*incoming.get("attachments", []), *missing]
            incoming["original_inventory_complete"] = False
        elif "original_inventory_complete" in previous and saved == current:
            incoming["original_inventory_complete"] = previous["original_inventory_complete"]
    return incoming


def retain_details(source, incoming, previous):
    """A search row or failed detail load must not erase already verified data."""
    if not previous or source not in {GOS, GIAS} or incoming.get("canonical_reference_conflict"):
        return incoming
    if source == GOS:
        if incoming.get("url") != previous.get("url"):
            return incoming
    elif not incoming.get("gias_detail_complete"):
        old = previous.get("raw_data") or {}
        new = incoming.get("raw_data") or {}
        if str(new.get("purchaseGiasId")) != str(old.get("purchaseGiasId")):
            return incoming
        incoming = {**incoming, "raw_data": {**old, **{k: v for k, v in new.items() if v not in (None, "", [])}}}
    else:
        # Keep separately recovered original data only for an unchanged verified reference.
        old = previous.get("raw_data") or {}
        new = incoming.get("raw_data") or {}
        if not new.get("auctionUrl") or old.get("auctionUrl") != new["auctionUrl"]:
            return incoming
    if source == GIAS:
        old_org = old.get("organizator") or {}
        new_org = (incoming.get("raw_data") or {}).get("organizator") or {}
        old_unp = previous.get("unp") or old_org.get("unp")
        if old_unp and str(old_unp) != str(new_org.get("unp")):
            previous = {k: v for k, v in previous.items() if k not in ("unp", "legal_address", "contacts")}
            if not incoming.get("gias_detail_complete"):
                incoming["raw_data"].pop("contactOrganizer", None)
    result = fill_details(incoming, previous)
    key = tender_canonical_url(source, incoming.get("url"), incoming)
    return preserve_files(key, result, previous)


def registry_files(url, external_id, raw):
    """First-party links from a verified GIAS detail, never a URL inferred from a title."""
    provider = raw.get("raw_data")
    if (not isinstance(provider, dict) or raw.get("gias_detail_complete") is not True
            or not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", str(external_id or ""))
            or url != f"https://gias.by/gias/#/purchase/current/{external_id}"
            or str(provider.get("purchaseGiasId")) != str(external_id)
            or not isinstance(provider.get("links"), list)):
        return []
    files = {}
    for link in provider["links"]:
        if not isinstance(link, dict):
            continue
        target = link.get("link")
        name = link.get("name") or link.get("description") or "Документ"
        if (isinstance(target, str) and len(target) <= 2048
                and re.fullmatch(r"https://gias\.by/[^/\\#\s\x00-\x1f\x7f][^\\#\s\x00-\x1f\x7f]*", target)
                and isinstance(name, str) and 0 < len(name.strip()) <= 500
                and not re.search(r"[\x00-\x1f\x7f]", name)):
            files.setdefault(target, dict(url=target, name=name.strip()))
    return list(files.values())
