"""Weekly Belzakupki retention on BY. A live DELETE requires --apply."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

ROOT = Path("/opt/belzakupki")
SQL = Path(__file__).resolve().parent
DB = "belzakupki"
SANDBOX = "belzakupki-weekly-restore"
OWNER = "by.belzakupki.weekly-restore=1"
KEEP = 8
GIB = 1024**3
COUNTS = b"""SELECT (SELECT count(*) FROM tenders), (SELECT count(*) FROM tender_matches),
 (SELECT count(*) FROM tender_documents),(SELECT count(*) FROM tender_results),
 (SELECT count(*) FROM detail_tasks WHERE completed_at IS NULL), (SELECT count(*) FROM notification_logs),(SELECT count(*) FROM tender_chat_history);"""


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def docker(*args, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    return subprocess.run(["docker", *args], check=True, **kwargs).stdout


def sql(container, asof, query):
    return docker("exec", "-i", container, "psql", "-X", "-qAt", "-U", DB, "-d", DB,
                  "-v", "ON_ERROR_STOP=1", "-v", "asof=" + asof, input=query)


def save(path, data):
    with path.open("xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checksum(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest().encode()


def remove_interrupted_trial(parent):
    # A host timeout can leave a detached restore running. The shared lock
    # excludes a second run. Never remove by name alone or touch a live mount.
    stale = docker("ps", "-aq", "--no-trunc", "--filter", "name=^/" + SANDBOX + "$",
                   "--filter", "label=" + OWNER).decode().split()
    for cid in stale:
        fmt = "{{.Name}} {{.HostConfig.NetworkMode}} {{len .HostConfig.Binds}}"
        require(re.fullmatch("[0-9a-f]{64}", cid)
                and docker("inspect", "-f", fmt, cid).decode().strip() == "/" + SANDBOX + " none 0",
                "unexpected sandbox configuration")
        docker("rm", "-f", "-v", cid)
    for path in parent.iterdir():
        if re.fullmatch(r"[.]trial-[a-z0-9_]{8}", path.name) and not path.is_symlink():
            shutil.rmtree(path)


@contextmanager
def sandbox(image):
    # Anonymous PGDATA is removed with this container. No host paths or network.
    cid = docker("run", "-d", "--rm", "--network=none", "--memory=640m", "--cpus=1",
                 "--pids-limit=128", "--name=" + SANDBOX, "--label", OWNER,
                 "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_USER=" + DB,
                 image, "-c", "listen_addresses=").decode().strip()
    require(re.fullmatch("[0-9a-f]{64}", cid), "invalid sandbox id")
    try:
        for _ in range(90):
            # During initdb a temporary postgres can accept connections too.
            if docker("exec", cid, "cat", "/proc/1/comm").strip() == b"postgres":
                ready = subprocess.run(["docker", "exec", cid, "pg_isready", "-q", "-U", DB])
                if ready.returncode == 0:
                    yield cid
                    return
            time.sleep(1)
        raise RuntimeError("restore database did not start")
    finally:
        docker("rm", "-f", "-v", cid)


def dump_database(live, path):
    with path.open("xb") as out:
        docker("exec", live, "pg_dump", "-U", DB, "-d", DB, "-Fc",
               "--lock-wait-timeout=5s", stdout=out)
        os.fsync(out.fileno())
    require(path.stat().st_size > 0, "empty backup")


def trial(image, path, asof):
    with sandbox(image) as trial_db, path.open("rb") as src:
        docker("exec", "-i", trial_db, "pg_restore", "-U", DB, "-d", DB,
               "--exit-on-error", "--no-owner", "--no-privileges", stdin=src)
        sql(trial_db, asof, b"ANALYZE;")
        before = list(map(int, sql(trial_db, asof, COUNTS).split(b"|")))
        prepare = (SQL / "prepare.sql").read_bytes() + b"\n"
        rows = sql(trial_db, asof, prepare + (SQL / "manifest.sql").read_bytes())
        lines = rows.splitlines(keepends=True)
        require(all(re.fullmatch(rb"[1-9][0-9]*\t[0-9a-f]{32}\n", row) for row in lines),
                "malformed manifest")
        ids = [row.split(b"\t")[0] for row in lines]
        query = (prepare + b"CREATE TEMP TABLE candidates (id integer, signature text);\n"
                 b"COPY candidates FROM STDIN;\n" + rows + b"\\.\n" + (SQL / "apply.sql").read_bytes())
        removed = sql(trial_db, asof, query).splitlines()
        require(removed == ids, "trial did not remove the exact candidate set")
        after = list(map(int, sql(trial_db, asof, COUNTS).split(b"|")))
        require(len(before) == 7 and after == [before[0] - len(ids), *before[1:]],
                "trial changed related rows")
        print(f"Restored {before[0]} tenders, verified {len(ids)} candidates", flush=True)
        return rows, query, set(ids)


def rotate(parent):
    # Only complete weekly snapshots produced by this job are eligible.
    completed = sorted(p for p in parent.iterdir()
                       if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", p.name)
                       and not p.is_symlink() and (p / "complete").is_file())
    for old in completed[:-KEEP]:
        shutil.rmtree(old)


def run(live, image, parent, apply):
    asof = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = asof.strftime("%Y%m%dT%H%M%SZ")
    instant = asof.isoformat()
    size = int(sql(live, instant, b"SELECT pg_database_size(current_database()) WHERE NOT pg_is_in_recovery();"))
    require(shutil.disk_usage(parent).free >= 5 * GIB + 4 * size, "insufficient disk reserve")
    print(f"Starting {'weekly cleanup' if apply else 'rehearsal'} as of {instant}", flush=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix=".trial-") as tmp:
        stage = Path(tmp)
        backup = stage / "backup.dump"
        dump_database(live, backup)
        digest = checksum(backup)
        rows, query, ids = trial(image, backup, instant)
        require(checksum(backup) == digest, "backup changed during restore")
        if not apply or not ids:
            print("Live database unchanged")
            return
        save(stage / "candidates.tsv", rows)
        save(stage / "asof", (instant + "\n").encode())
        save(stage / "backup.sha256", digest + b"  backup.dump\n")
        require(shutil.disk_usage(parent).free >= 5 * GIB + size, "insufficient disk after trial")
        sync_directory(stage)
        final = parent / stamp
        require(not final.exists(), "duplicate backup name")
        stage.rename(final)
        sync_directory(parent)
        # From here on even an interrupted or ambiguous commit keeps the backup.
        print(f"Verified backup stored in {final}", flush=True)
        deleted = sql(live, instant, query)
        save(final / "deleted.txt", deleted)
        actual = deleted.splitlines()
        require(len(actual) == len(set(actual)) and ids.issuperset(actual), "unexpected deleted IDs")
        save(final / "complete", f"{len(actual)}\n".encode())
        sync_directory(final)
        print(f"Deleted {len(actual)}, skipped {len(ids) - len(actual)} changed or linked rows", flush=True)
        rotate(parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    for folder in (ROOT, ROOT / "backups"):
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "unsafe retention parent")
    lock_path = ROOT / ".kitlane-deploy.lock"
    with lock_path.open("r+b") as lock:
        info = os.fstat(lock.fileno())
        require(not lock_path.is_symlink() and stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and stat.S_IMODE(info.st_mode) == 0o600, "unsafe deployment lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        parent = ROOT / "backups" / "weekly"
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
                "unsafe weekly directory")
        fmt = ('{{.Id}} {{.Image}} {{index .Config.Labels "com.docker.compose.project"}} '
               '{{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}}')
        live, image, project, service, tag = docker(
            "inspect", "-f", fmt, "belzakupki-db-1").decode().split()
        require((project, service, tag) == (DB, "db", "postgres:16"), "unexpected database target")
        remove_interrupted_trial(parent)
        run(live, image, parent, args.apply)


if __name__ == "__main__":
    main()
