"""Run the same psql scripts as weekly retention against a disposable PostgreSQL DB."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import (
    SearchProfile, Tender, TenderDocument, TenderMatch, TenderResult, TenderSource,
)


SQL = Path(__file__).resolve().parents[1] / "ops" / "retention"
ASOF = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
BOUNDARY = ASOF - timedelta(days=30)
OLD = BOUNDARY - timedelta(seconds=1)


@pytest.fixture
def retention_db():
    raw = os.getenv("TEST_POSTGRES_URL")
    if not raw:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL retention checks")
    url = make_url(raw)
    assert url.database == "belzakupki_test" and "dbname" not in url.query
    # The scripts deliberately check FKs in public, so isolate the whole DB.
    name = "retention_" + uuid4().hex
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    engine = create_engine(url.set(database=name))
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
            try:
                Base.metadata.create_all(engine)
                with Session(engine) as session:
                    for idx, code in enumerate(("goszakupki_by", "icetrade_by", "gias_by"), 1):
                        session.add(TenderSource(id=idx, code=code, name=code, base_url="https://test"))
                    session.add(SearchProfile(id=1, name="Test"))
                    session.commit()
                yield engine
            finally:
                engine.dispose()
                conn.exec_driver_sql(f'DROP DATABASE "{name}"')
    finally:
        admin.dispose()


def _run(db, manifest=None, *, fail=False, after_snapshot=""):
    """Feed COPY data verbatim, including an empty manifest when nothing qualifies."""
    script = (SQL / "prepare.sql").read_text() + "\n"
    if manifest is None:
        script += (SQL / "manifest.sql").read_text()
    else:
        script += after_snapshot + "\n"
        script += ("CREATE TEMP TABLE candidates (id integer, signature text);\n"
                   "COPY candidates FROM STDIN;\n" + manifest + "\\.\n")
        script += (SQL / "apply.sql").read_text()
    dsn = db.url.set(drivername="postgresql")._replace(password=None)
    proc = subprocess.run(
        ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
         "-v", f"asof={ASOF.isoformat()}", "-d", dsn.render_as_string()],
        input=script, capture_output=True, text=True, timeout=30,
        env={**os.environ, "PGPASSWORD": db.url.password or ""},
    )
    if fail:
        assert proc.returncode == 3, proc.stderr  # psql ON_ERROR_STOP
        return proc.stderr
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _tender(idx, **overrides):
    fields = dict(id=idx, source_id=1, external_id=str(idx), title="Test",
                  url=f"https://example.org/{idx}", is_matched_checked=True,
                  created_at=OLD, updated_at=OLD, published_at=OLD, deadline_at=OLD)
    return Tender(**(fields | overrides))


def _ids(db):
    with Session(db) as session:
        return list(session.scalars(select(Tender.id).order_by(Tender.id)))


def test_only_checked_old_unlinked_rows_are_deleted(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add_all([
            _tender(1), _tender(2, published_at=None),
            _tender(3, deadline_at=BOUNDARY), _tender(4, published_at=BOUNDARY),
            _tender(5, created_at=BOUNDARY), _tender(6, updated_at=BOUNDARY),
            _tender(7, deadline_at=None), _tender(8, is_matched_checked=False),
            _tender(9, matches=[TenderMatch(profile_id=1, score=1, status="rejected_by_ai")]),
            _tender(10, documents=[TenderDocument(file_name="test", content="test")]),
            _tender(11, result=TenderResult(status="closed")),
            _tender(12), _tender(13, source_id=2, raw_data={
                "canonical_url": "http://www.EXAMPLE.org:80/12/?mirror=true"}),
            _tender(14), _tender(15, source_id=3, raw_data={
                "raw_data": {"auctionUrl": "https://example.org/14#lot"}}),
        ])
        session.commit()
    manifest = _run(db)
    assert [row.split("\t")[0] for row in manifest.splitlines()] == ["1", "2"]
    assert _run(db, manifest) == "1\n2\n"
    assert _ids(db) == list(range(3, 16))
    assert _run(db, manifest) == ""
    assert _run(db) == ""
    assert _run(db, "") == ""


def test_recheck_links_and_backup_signature_before_delete(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add_all(_tender(i) for i in range(1, 7))
        session.commit()
    manifest = _run(db)
    assert len(manifest.splitlines()) == 6
    with Session(db) as session:
        session.add_all([
            TenderMatch(tender_id=1, profile_id=1, score=1),
            TenderDocument(tender_id=2, file_name="test", content="test"),
            TenderResult(tender_id=3, status="closed"),
            _tender(7, source_id=3, raw_data={"canonical_url": "https://example.org/4"}),
            _tender(8),  # eligible now but absent from the snapshot
        ])
        # Change only a non-date field so the fingerprint alone protects this row.
        session.execute(text("UPDATE tenders SET title='Changed' WHERE id=5"))
        session.commit()
    assert _run(db, manifest) == "6\n"
    assert _ids(db) == [1, 2, 3, 4, 5, 7, 8]


def test_unknown_fk_prevents_cleanup(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add(_tender(1))
        session.commit()
    manifest = _run(db)
    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE new_links (tender_id int REFERENCES tenders ON DELETE CASCADE)")
    assert "Unexpected foreign keys" in _run(db, manifest, fail=True)
    assert _ids(db) == [1]


def test_busy_writer_blocks_cleanup_without_deleting_anything(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add(_tender(1))
        session.commit()
    manifest = _run(db)
    with db.begin() as writer:
        # A concurrent insert of a mirror would not need to touch the original.
        writer.exec_driver_sql("LOCK TABLE tenders IN ROW EXCLUSIVE MODE")
        assert "55P03" in _run(db, manifest, fail=True)  # lock_not_available
    assert _ids(db) == [1]


def test_deferred_failure_rolls_back_deletions(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add_all([_tender(1), _tender(2)])
        session.commit()
    manifest = _run(db)
    with db.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected commit failure'; END $$;
            CREATE CONSTRAINT TRIGGER refuse AFTER DELETE ON tenders
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse();
        """)
    assert "injected commit failure" in _run(db, manifest, fail=True)
    assert _ids(db) == [1, 2]


def test_new_mirror_during_preparation_protects_original(retention_db):
    db = retention_db
    with Session(db) as session:
        session.add_all([_tender(1), _tender(2), _tender(3, source_id=3, deadline_at=None),
                         _tender(4, source_id=1, deadline_at=None)])
        session.commit()
    manifest = _run(db)
    # Execute after the first snapshot commits and before acquiring the locks.
    edits = """
        UPDATE public.tenders SET raw_data='{"canonical_url":"https://example.org/1"}' WHERE id=3;
        UPDATE public.tenders SET source_id=2,
               raw_data='{"canonical_url":"https://example.org/2"}' WHERE id=4;
    """
    assert _run(db, manifest, after_snapshot=edits) == ""
    assert _ids(db) == [1, 2, 3, 4]


def test_pending_work_is_protected_but_completed_receipt_expires_with_tender(retention_db):
    from belzakupki_db.models import DetailTask
    with Session(retention_db) as session:
        session.add_all([_tender(1), _tender(2)])
        session.flush()
        for ident in (1, 2):
            session.add(DetailTask(tender_id=ident, queued_at=OLD, ready_at=OLD, priority=1,
                                   attempts=0, revision="v", completed_at=OLD if ident == 2 else None))
        session.commit()
    manifest = _run(retention_db)
    assert _run(retention_db, manifest) == "2\n"
    assert _ids(retention_db) == [1]
