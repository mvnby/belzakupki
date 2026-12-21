from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, Tenant, Tender, TenderMatch, TenderSource
from worker.source_overlap import main, report, SOURCES

GOS, ICE, GIAS, BUTB = SOURCES
END = datetime(2026, 12, 21, tzinfo=timezone.utc)
START = END - timedelta(days=14)
ORIGINAL = "https://goszakupki.by/request/view/57"
ICE_URL = "https://icetrade.by/tenders/all/view/57"
BUTB_URL = "https://zakupki.butb.by/auctions/viewinvitation.html?auction=AA-1"
GIAS_URL = "https://gias.by/gias/#/purchase/current/42"


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        sources = {code: TenderSource(code=code, name=code, base_url="https://unused.invalid")
                   for code in (*SOURCES, "other_by")}
        a = SearchProfile(id=7, name="first", tenant=Tenant(id=1, name="a"))
        b = SearchProfile(id=8, name="second", tenant=Tenant(id=2, name="b"))
        session.add_all([a, b])

        def add(i, code, url, raw=None, *, created=START, published=None, profiles=()):
            tender = Tender(id=i, source=sources[code], title="Same title", external_id=str(i),
                            url=url, raw_data=raw, created_at=created, published_at=published)
            session.add(tender)
            for profile in profiles:
                session.add(TenderMatch(tender=tender, profile=profile))

        add(1, GOS, ORIGINAL + "?token=hidden", profiles=(a, b))
        add(2, ICE, ICE_URL, {"canonical_url": ORIGINAL}, profiles=(b,))
        add(3, GIAS, GIAS_URL, {"raw_data": {"auctionUrl": ORIGINAL + "#section"}}, profiles=(a,))
        add(4, GIAS, GIAS_URL, {"canonical_url": ORIGINAL}, profiles=(b,))
        add(5, GOS, "https://goszakupki.by/limited/view/57", published=START)
        add(6, BUTB, BUTB_URL + "&private=hidden", profiles=(a,))
        add(7, GIAS, GIAS_URL, {"raw_data": {"auctionUrl": BUTB_URL}})
        add(8, ICE, ICE_URL)
        add(9, ICE, ICE_URL, {"canonical_url": None})
        add(10, GIAS, GIAS_URL, {"raw_data": {"oneSourcePurchase": {"auctionUrl": ORIGINAL}}})
        add(11, GOS, ORIGINAL, {"canonical_reference_conflict": [ORIGINAL, ICE_URL]})
        add(12, GIAS, GIAS_URL, {"canonical_url": ICE_URL, "raw_data": {"auctionUrl": ORIGINAL}})
        add(13, GOS, ORIGINAL, created=START - timedelta(seconds=1), published=START)
        add(14, ICE, ICE_URL, created=END, published=END)
        add(15, "other_by", ORIGINAL)
        session.commit()
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA query_only=ON")
        yield conn
    engine.dispose()


def test_exact_groups_unresolved_and_pairwise_counts(database):
    data = report(database, until=END)
    assert (data["records"], data["unresolved"], data["procedures"], data["shared"]) == (12, 4, 4, 2)
    assert data["by_source"][GIAS] == dict(records=5, unresolved=2, procedures=2, only_here=0,
                                          shared=2, repeat_rows=1)
    assert data["by_source"][ICE]["only_here"] == 1
    assert data["by_source"][GOS]["only_here"] == 1
    assert data["by_source"][BUTB]["shared"] == 1
    assert {tuple(row["sources"]): row["procedures"] for row in data["pairs"]} == {
        (GOS, ICE): 1, (GOS, GIAS): 1, (GOS, BUTB): 0,
        (ICE, GIAS): 1, (ICE, BUTB): 0, (GIAS, BUTB): 1,
    }
    assert sum(e["procedures"] for e in data["exact_groups"]) == data["procedures"]
    assert "Same title" not in json.dumps(data)


def test_scoped_counts_and_examples_are_isolated(database):
    data = report(database, until=END, tenant_id=1, profile_id=7, examples=1)
    assert data["records"] == 3 and data["shared"] == 1
    assert data["by_source"][BUTB]["only_here"] == 1
    assert data["by_source"][ICE]["records"] == 0
    examples = {entry["examples"][0]["canonical_url"]: entry["examples"][0]["records"]
                for entry in data["exact_groups"]}
    assert examples[ORIGINAL][GIAS] == dict(tender_id=3, external_id="3", title="Same title")
    assert set(examples[ORIGINAL]) == {GOS, GIAS}
    assert set(examples[BUTB_URL]) == {BUTB}
    assert "hidden" not in json.dumps(data)
    for tenant, profile in [(1, 8), (2, 7), (1, None), (None, 7), (1, 999)]:
        with pytest.raises(ValueError):
            report(database, until=END, tenant_id=tenant, profile_id=profile)


def test_publication_window_excludes_unknown_and_upper_bound(database):
    data = report(database, until=END, basis="published", examples=1)
    assert data["records"] == 2 and data["by_source"][GOS]["only_here"] == 2
    assert len(data["exact_groups"][0]["examples"]) == 1
    assert data["window"]["field"] == "published_at"
    empty = report(database, until=END, days=1, examples=1)
    assert empty["records"] == 0 and not empty["exact_groups"]


def test_cli_read_only_and_bounded_queries(database, monkeypatch, capsys):
    monkeypatch.setattr("belzakupki_db.session.engine", database.engine)
    statements = []
    event.listen(database.engine, "before_cursor_execute", lambda c, cursor, sql, *args: statements.append(sql))
    main(["--until", "2026-12-21", "--examples", "2"])
    data = json.loads(capsys.readouterr().out)
    assert data["window"]["start"] == START.isoformat()
    assert data["records"] == 12
    assert len(statements) == 2 and all(statement.startswith("SELECT") for statement in statements)


@pytest.mark.parametrize("args", [["--examples", "-1"], ["--days", "0"], ["--profile-id", "7"],
                                  ["--until", "invalid"]])
def test_bad_options_never_expand_scope(database, monkeypatch, capsys, args):
    monkeypatch.setattr("belzakupki_db.session.engine", database.engine)
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2
    assert not capsys.readouterr().out
