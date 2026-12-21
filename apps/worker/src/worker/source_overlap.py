"""Read-only comparison of exact procurement references in the collector DB."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import combinations
import json

from sqlalchemy import func, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from belzakupki_db.models import SearchProfile, Tender, TenderMatch, TenderSource
from worker.sources.canonical import tender_canonical_url

SOURCES = ("goszakupki_by", "icetrade_by", "gias_by", "butb_by")


def _references(conn: Connection):
    # Project only the fields read by tender_canonical_url. In particular,
    # IceTrade's explicit JSON null suppresses fallback to the native URL.
    raw = Tender.raw_data
    present = (func.json_type(raw, "$.canonical_url").is_not(None)
               if conn.dialect.name == "sqlite" else func.jsonb_exists(raw, "canonical_url"))
    return (present, raw["canonical_url"], raw["canonical_reference_verified"],
            raw["canonical_reference_conflict"], raw[("raw_data", "auctionUrl")])


def report(conn: Connection, *, until: datetime, days: int = 14, basis: str = "seen",
           tenant_id: int | None = None, profile_id: int | None = None, examples: int = 0) -> dict:
    if (tenant_id is None) != (profile_id is None):
        raise ValueError("Supply both --tenant-id and --profile-id.")
    if not until.tzinfo or days <= 0 or basis not in ("seen", "published") or not 0 <= examples <= 20:
        raise ValueError("Invalid report window, basis or sample size.")
    until = until.astimezone(timezone.utc)
    start = until - timedelta(days=days)
    stamp = Tender.created_at if basis == "seen" else Tender.published_at
    query = select(Tender.id, TenderSource.code, Tender.url, *_references(conn)).select_from(
        Tender
    ).join(TenderSource, TenderSource.id == Tender.source_id).where(
        TenderSource.code.in_(SOURCES), stamp >= start, stamp < until,
    )
    if profile_id is not None:
        scope = (SearchProfile.id == profile_id, SearchProfile.tenant_id == tenant_id)
        if profile_id <= 0 or tenant_id <= 0 or conn.scalar(select(SearchProfile.id).where(*scope)) is None:
            raise ValueError("Profile unavailable in the requested tenant.")
        query = query.join(TenderMatch, TenderMatch.tender_id == Tender.id).join(
            SearchProfile, SearchProfile.id == TenderMatch.profile_id
        ).where(*scope)

    # Count rows separately from procedures. Keep just one representative ID per
    # (canonical URL, source), regardless of the size of the original evidence.
    groups: dict[str, dict[str, int]] = {}
    totals, unresolved = Counter(), Counter()
    with conn.execute(query.execution_options(yield_per=256)) as rows:
        for ident, site, url, present, key, verified, conflict, auction in rows:
            totals[site] += 1
            raw = {"canonical_reference_verified": verified, "canonical_reference_conflict": conflict,
                   "raw_data": {"auctionUrl": auction}}
            if present:
                raw["canonical_url"] = key
            canonical = tender_canonical_url(site, url, raw)
            if canonical is None:
                unresolved[site] += 1
                continue
            members = groups.setdefault(canonical, {})
            members[site] = min(ident, members.get(site, ident))

    exact, pairs = Counter(), Counter()
    samples = {}
    for key in sorted(groups) if examples else groups:
        members = groups[key]
        sites = tuple(site for site in SOURCES if site in members)
        exact[sites] += 1
        pairs.update(combinations(sites, 2))
        if examples and len(samples.setdefault(sites, [])) < examples:
            samples[sites].append(key)

    # Only the optional bounded sample needs titles. Reuse the tenant/profile
    # predicates as well as the same database snapshot for this second query.
    details = {}
    if samples:
        ids = [ident for keys in samples.values() for key in keys for ident in groups[key].values()]
        for ident, external_id, title in conn.execute(
            query.with_only_columns(Tender.id, Tender.external_id, Tender.title).where(Tender.id.in_(ids))
        ):
            details[ident] = dict(tender_id=ident, external_id=external_id, title=title)

    combinations_seen = []
    for sites, count in sorted(exact.items()):
        entry = dict(sources=list(sites), procedures=count)
        if examples:
            entry["examples"] = [
                dict(canonical_url=key, records={s: details[groups[key][s]] for s in sites})
                for key in samples[sites]
            ]
        combinations_seen.append(entry)
    by_source = {}
    for site in SOURCES:
        linked = sum(n for sites, n in exact.items() if site in sites)
        by_source[site] = dict(
            records=totals[site], unresolved=unresolved[site], procedures=linked,
            only_here=exact[(site,)], shared=linked - exact[(site,)],
            repeat_rows=totals[site] - unresolved[site] - linked,
        )
    return dict(
        window=dict(field=stamp.key, start=start.isoformat(), until_exclusive=until.isoformat()),
        scope=dict(tenant_id=tenant_id, profile_id=profile_id),
        interpretation="only_here means observed on one source in this selection. "
                       "Unresolved records are excluded from all procedure counts.",
        records=sum(totals.values()), unresolved=sum(unresolved.values()),
        procedures=len(groups), shared=sum(n for sites, n in exact.items() if len(sites) > 1),
        by_source=by_source,
        pairs=[dict(sources=list(pair), procedures=pairs[pair]) for pair in combinations(SOURCES, 2)],
        exact_groups=combinations_seen,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14, help="Look back N days (default 14)")
    parser.add_argument("--until", type=str, help="Exclusive end at midnight UTC, YYYY-MM-DD (default now)")
    parser.add_argument("--basis", choices=("seen", "published"), default="seen")
    parser.add_argument("--tenant-id", type=int)
    parser.add_argument("--profile-id", type=int)
    parser.add_argument("--examples", type=int, default=0, help="Examples per exact source set, 0 to 20")
    args = parser.parse_args(argv)
    try:
        until = (datetime.strptime(args.until, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                 if args.until else datetime.now(timezone.utc))
        # Never pass database exceptions (DSNs, parameters) through to terminal output.
        from belzakupki_db.session import engine

        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = report(conn, until=until, days=args.days, basis=args.basis,
                            tenant_id=args.tenant_id, profile_id=args.profile_id, examples=args.examples)
    except (SQLAlchemyError, OSError):
        parser.exit(1, "Could not read the collector database. Check the connection and permissions.\n")
    except (ValueError, OverflowError):
        parser.error("Check the date, positive day count, sample size (0–20) and tenant/profile pair.")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
