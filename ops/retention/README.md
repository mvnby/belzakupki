# Weekly Belzakupki cleanup on BY

Every Sunday at 04:15 Europe/Minsk, the systemd timer starts a single job.
A missed run is caught up when the timer restarts. On failure systemd retries
after 15 minutes, up to three starts in three hours. A nonblocking shared
deployment lock prevents overlap with a rollout. No worker restart is needed.

## Retention rules

Only checked tenders with a known submission deadline, creation and update
time qualify. All three times and the publication time when present must be
strictly older than 30 full days at the start of the run (UTC). Matches in
any state, documents, results, and both sides of saved IceTrade/GIAS mirror
links are protected. Links use the same normalized URLs as the initial
cleanup. The rules cover records in Belzakupki. No writes go to Kitlane.

The job checks the Docker Compose database identity and disk reserve, then
streams a full custom-format pg_dump into a private staging directory. It
restores the dump with pg_restore into an isolated PostgreSQL container
using the live image, no network and an anonymous volume. It calculates
a sorted manifest of IDs and signatures, runs the same cleanup there,
and compares all deleted IDs and protected table counts. A rehearsal and
an empty candidate set both discard their temporary dump without writing
to the production database.

Before a live delete the job rechecks the checksum, flushes the files and
publishes the backup directory. It rebuilds mirror references outside the
write lock, then adds any new or changed references under the lock using
versions from the same database. A single transaction checks the expected
foreign keys, applies all criteria again, and skips changed rows. Readers
can continue. Writes to tenders, sources, matches, documents and results
can briefly wait. Lock acquisition times out after two seconds per table
and each statement under lock is limited to 30 seconds.

## Installation and verification

Install only the contents of this folder from a reviewed commit, owned by
root. Requires Python 3.11+, systemd, Docker, the existing deployment lock
and the PostgreSQL 16 Compose service. The space check assumes the backup
and Docker data directories share a filesystem. Allow 5 GiB plus four
times the current database size. On updates stop the timer first, wait
for any active service and hold the shared lock while replacing files.

```sh
install -d -m 0700 /opt/belzakupki/backups /opt/belzakupki-retention
install -m 0600 weekly.py *.sql /opt/belzakupki-retention/
install -m 0644 belzakupki-retention.service belzakupki-retention.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/belzakupki-retention.{service,timer}
systemctl daemon-reload
python3 -I -B /opt/belzakupki-retention/weekly.py
systemctl enable --now belzakupki-retention.timer
systemctl list-timers --all belzakupki-retention.timer
journalctl -u belzakupki-retention.service -n 30
```

Running the Python file without arguments rehearses backup and deletion on
a copy. Starting the service itself **applies** cleanup. To suspend future
runs use `systemctl disable --now belzakupki-retention.timer` and check for
an active service or scheduled retry. Check the journal for a failed run,
resolve the cause and reset the start limit with
`systemctl reset-failed belzakupki-retention.service`.

## Backup and recovery

The last eight completed cleanup backups live under
`/opt/belzakupki/backups/weekly/<UTC timestamp>/`, accessible to root only.
The initial manual backup is separate. A directory without `complete` may
represent an interrupted commit. Such backups are preserved for investigation
and can consume extra disk space. Check the journal and compare the manifest
with current rows before deciding their disposition. A new job cleans up
interrupted staging directories and the dedicated labelled restore container.

From the selected backup directory, run `sha256sum -c backup.sha256`. Restore
`backup.dump` to an isolated empty database using
`pg_restore --exit-on-error --no-owner --no-privileges -d RESTORE_DB backup.dump`.
Compare `deleted.txt` (confirmed IDs) with `candidates.tsv` (preflight IDs and
signatures). Reconcile the selected rows by ID and by source plus external
ID before importing any missing records. Never restore over the running
database. Backups reside on BY and share its disk failure risk.

The four-FK schema requires revision `51819a5acdd3`. Pending detail checks
protect their tender at both selection and final recheck. Completed receipts
are cache metadata and expire with an otherwise eligible tender. The restore
trial verifies that the pending count stays unchanged.
