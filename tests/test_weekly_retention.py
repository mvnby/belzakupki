"""Filesystem and failure boundaries for the BY retention service."""
from contextlib import nullcontext
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from ops.retention import weekly


@pytest.fixture
def job(tmp_path, monkeypatch):
    state = SimpleNamespace(queries=[], trial_ids=b"12\n", backup=b"pg_dump data", outcome=b"12\n")
    monkeypatch.setattr(weekly.shutil, "disk_usage", lambda _: SimpleNamespace(free=20 * weekly.GIB))
    monkeypatch.setattr(weekly, "sandbox", lambda _: nullcontext("trial"))

    def docker(*args, **kwargs):
        if "pg_dump" in args:
            kwargs["stdout"].write(state.backup)
        elif "pg_restore" in args:
            assert args[2] == "trial"
            assert kwargs["stdin"].read() == state.backup
            if getattr(state, "corrupt", False):
                Path(kwargs["stdin"].name).write_bytes(b"corrupted")
            if getattr(state, "fail_restore", False):
                raise subprocess.CalledProcessError(1, ["pg_restore"])
        else:
            pytest.fail(str(args))

    def sql(target, asof, query):
        if target == "live":
            if b"pg_database_size" in query:
                return b"300"
            assert b"DELETE FROM public.tenders" in query
            state.queries.append(query)
            folder, = tmp_path.iterdir()
            assert (folder / "backup.dump").read_bytes() == state.backup
            assert (folder / "backup.sha256").read_bytes().startswith(weekly.checksum(folder / "backup.dump"))
            assert (folder / "asof").read_text().strip() == asof
            assert (folder / "candidates.tsv").is_file()
            if isinstance(state.outcome, Exception):
                raise state.outcome
            return state.outcome
        assert target == "trial"
        if query == weekly.COUNTS:
            return b"2|3|4|5|6|7|8" if not hasattr(state, "trial_query") else b"1|3|4|5|6|7|8"
        if b"DELETE FROM public.tenders" in query:
            state.trial_query = query
            return state.trial_ids
        return b"12\t" + b"a" * 32 + b"\n"

    monkeypatch.setattr(weekly, "docker", docker)
    monkeypatch.setattr(weekly, "sql", sql)
    return state


@pytest.mark.parametrize("failure", ["empty", "restore", "checksum", "wrong_id", "disk"])
def test_failed_preflight_keeps_live_database_untouched(job, tmp_path, failure, monkeypatch):
    if failure == "empty":
        job.backup = b""
    elif failure == "restore":
        job.fail_restore = True
    elif failure == "checksum":
        job.corrupt = True
    elif failure == "wrong_id":
        job.trial_ids = b"13\n"
    else:
        monkeypatch.setattr(weekly.shutil, "disk_usage", lambda _: SimpleNamespace(free=weekly.GIB))
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        weekly.run("live", "image", tmp_path, True)
    assert job.queries == []
    assert not list(tmp_path.iterdir())


def test_rehearsal_never_applies_or_rotates(job, tmp_path):
    weekly.run("live", "image", tmp_path, False)
    assert job.trial_query and job.queries == []
    assert not list(tmp_path.iterdir())


def test_ambiguous_live_failure_keeps_backup(job, tmp_path):
    job.outcome = RuntimeError("connection interrupted")
    with pytest.raises(RuntimeError, match="connection interrupted"):
        weekly.run("live", "image", tmp_path, True)
    folder, = tmp_path.iterdir()
    assert (folder / "backup.dump").is_file()
    assert not (folder / "complete").exists()


@pytest.mark.parametrize("result", [b"", b"12\n"])
def test_live_can_skip_newly_protected_candidates(job, tmp_path, result):
    job.outcome = result
    weekly.run("live", "image", tmp_path, True)
    assert job.queries == [job.trial_query]
    folder, = tmp_path.iterdir()
    assert (folder / "deleted.txt").read_bytes() == result
    assert (folder / "complete").is_file()


def test_only_completed_weekly_backups_rotate(tmp_path):
    snapshots = [tmp_path / f"202601{n:02d}T010000Z" for n in range(1, 11)]
    for folder in snapshots:
        folder.mkdir()
        (folder / "complete").touch()
    unfinished = tmp_path / "20251230T010000Z"
    unfinished.mkdir()
    original = tmp_path / "pre-retention-20261221T131319Z.KackJJ"
    original.mkdir()
    (original / "complete").touch()
    (tmp_path / "20251231T010000Z").symlink_to(original)
    weekly.rotate(tmp_path)
    assert all(not path.exists() for path in snapshots[:-8])
    assert all(path.is_dir() for path in [*snapshots[-8:], unfinished, original])


def test_interrupted_sandbox_recovery_checks_identity(monkeypatch, tmp_path):
    cid = "1" * 64
    calls = []

    def docker(*args):
        calls.append(args)
        if args[0] == "ps":
            assert "label=" + weekly.OWNER in args
            return cid.encode()
        if args[0] == "inspect":
            return f"/{weekly.SANDBOX} bridge 0".encode()
        pytest.fail("must not remove a container on an unexpected network")

    monkeypatch.setattr(weekly, "docker", docker)
    with pytest.raises(RuntimeError, match="unexpected sandbox"):
        weekly.remove_interrupted_trial(tmp_path)
    assert len(calls) == 2
