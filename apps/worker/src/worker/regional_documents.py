"""Read-only cross-check and local HVAC screening of verified public originals."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlalchemy import and_, func, or_, select

from belzakupki_db.integration_scope import isolated_market_profile_ids
from belzakupki_db.market_scope import OPEN_STATES
from belzakupki_db.models import SearchProfile, Tender, TenderMatch, TenderSource
from worker import document_cache
from worker.gias_evidence import find_mirrors
from worker.market_terms import market_text
from worker.scoring import find_keywords
from worker.sources.originals import GIAS, GOS, document_id, original_url, verified_files, registry_files


def regional_ids(session, now, after=0):
    matched = select(TenderMatch.id).join(SearchProfile).where(
        TenderMatch.tender_id == Tender.id, SearchProfile.is_active.is_(True),
        TenderMatch.profile_id.in_(isolated_market_profile_ids()),
    ).exists()
    raw = Tender.raw_data
    query = select(Tender.id).join(TenderSource).where(
        Tender.id > after, matched, TenderSource.is_active.is_(True), Tender.deadline_at > now,
        func.lower(func.trim(Tender.status)).in_(OPEN_STATES),
        or_(and_(TenderSource.code == GIAS, raw["region"].as_string() == "2"),
            and_(TenderSource.code == GOS, raw["search_regions"] == ["2"])),
    ).order_by(Tender.id).limit(24)
    return list(session.scalars(query))


def _receipt(key, ident):
    return "belzakupki:regional:screen:v2:" + sha256((key + ident).encode()).hexdigest()


def _extract(path):
    # Bound OCR and its subprocesses without replacing the worker's RQ alarm.
    command = [sys.executable, "-c", "import sys; from worker.analyzer.text_extractor import "
               "extract_text_from_file; sys.stdout.buffer.write(extract_text_from_file(sys.argv[1]).encode())", path]
    # The worker has 0.75 CPU. Tesseract's default OpenMP pool can spend
    # the whole deadline contending for the quota on a single scanned page.
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True, env=env) as child:
        try:
            output, _ = child.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            return ""
        return output.decode() if child.returncode == 0 else ""


def screen(redis, key, file):
    """No network or model calls. Never reject a match on missing text or keywords."""

    ident = document_id(file["name"], file["url"])
    receipt = _receipt(key, ident)
    if redis.get(receipt):
        return None
    chunks = document_cache.cached_chunks(key, ident)
    if chunks is None:
        return None
    suffix = Path(file["name"]).suffix.lower()
    with closing(chunks), NamedTemporaryFile(suffix=suffix if len(suffix) <= 8 else "") as tmp:
        for chunk in chunks:
            tmp.write(chunk)
        tmp.flush()
        text = _extract(tmp.name)
    terms = ["кондиционер", "кондиционирование", "сплит система", "мультисплит",
             "VRF", "VRV", "чиллер", "фанкойл", "вентиляция", "холодильное оборудование"]
    hits = find_keywords(market_text(text), terms) if text else []
    state = "hvac" if hits else "no_keywords" if text else "unreadable"
    redis.set(receipt, json.dumps({"state": state, "terms": hits}), ex=86400 if text else 21600)
    return state


def report(session, redis):
    now, after = datetime.now(timezone.utc), 0
    while ids := regional_ids(session, now, after):
        yield from _batch(session, redis, ids)
        after = ids[-1]


def _batch(session, redis, ids):
    pairs = find_mirrors(session, ids, include_originals=True)
    partners = {**pairs, **{v: k for k, v in pairs.items()}}
    for ident in ids:
        card = session.get(Tender, ident)
        raw = card.raw_data or {}
        code = card.source.code
        key = original_url(code, card.url, card.external_id, raw)
        docs = []
        sources = []
        if code == GIAS:
            sources.append((card.url, registry_files(card.url, card.external_id, raw)))
        if key:
            provider = raw.get("raw_data") or {}
            sources.append((key, verified_files(key, raw.get("attachments"), provider.get("links"))))
        for source, files in sources:
            for file in files:
                fid = document_id(file["name"], file["url"])
                cached = document_cache.has_document(source, fid)
                result = redis.get(_receipt(source, fid)) if cached else None
                docs.append({"file": file["name"], "cached": cached, "source": source,
                             "screen": json.loads(result) if result else None})
        yield dict(id=ident, source=code, origin=key, paired_id=partners.get(ident),
                   deadline=card.deadline_at.isoformat(), files=docs)


if __name__ == "__main__":
    from redis import Redis
    from belzakupki_db.session import SessionLocal

    with SessionLocal() as db:
        for row in report(db, Redis.from_url(os.environ["REDIS_URL"])):
            print(json.dumps(row, ensure_ascii=False))
