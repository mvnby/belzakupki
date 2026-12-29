# Shared-host deployment

Deploy only an explicitly reviewed full commit SHA:

```sh
./deploy.sh FULL_40_CHARACTER_COMMIT_SHA
```

The default SSH alias is `mvn-api-by`; an optional second argument overrides it.
The account must permit passwordless `sudo` for deployment. The script archives
that exact committed source locally, stages it in
`/opt/belzakupki/releases/<SHA>`, and retains old releases. Local uncommitted
changes are excluded. Provision `/opt/belzakupki/.env` before the first rollout;
the script never invents production secrets or copies development defaults.

Compose always uses project `belzakupki` and working directory
`/opt/belzakupki`. A build-context override points builds at the pinned release.
The root-owned mode-0600 lock `/opt/belzakupki/.kitlane-deploy.lock`
coordinates with air-api deployment suspension on this shared host. Its parent
`/opt/belzakupki` must be a real root-owned directory without group/world write
permissions (normally `root:root`, mode `0755`); deployment checks this before
creating or opening the lock. `/var/lock` is unsuitable on hosts where it resolves
to world-writable `/run/lock`.

This is a cold rollout: scheduler, worker and Telegram receive SIGTERM before the
build. The script waits up to 60 seconds for graceful exit; a busy worker aborts
the rollout before the build and is never force-killed. One release-tagged
image (`belzakupki:<SHA>`) is built and shared by all application services, then
migrations run and API, worker, scheduler and Telegram start.
The resolved API secret is validated before services are stopped. Migration
commands explicitly disable stdin attachment; the local deploy also requires
the remote completion marker emitted after all runtime probes, so an early
zero-status shell exit cannot be mistaken for a successful rollout.
If a build or migration fails, previously running containers are restarted when
still present. Missing/replaced containers and restoration failures are reported;
a private `deploy-recovery.*` record remains for operator recovery. After
containers are replaced, no automatic application rollback is attempted.
This is not an automatic database rollback. Following a rollout
failure, inspect the reported error and migration state before retrying; never
assume source rollback reverses a migration. Keep a database backup before
schema changes. CPU and memory headroom for Docker builds must be checked by the
operator; runtime service limits do not bound the Docker builder.

Verification requires database/Redis health, fresh worker/scheduler readiness,
an HTTP 401 for anonymous `/api/auth/me`, and all four processes running. These
checks run inside the API container. Separately verify the public HTTPS endpoint
when routing is intentionally provisioned or changed. This script neither starts
nor recreates Caddy and never changes its routes. It performs no system-wide
Docker cleanup and does not delete other projects' containers or images.

## Dedicated OpenAI provider for MVN

To opt in, set `MVN_OPENAI_TENANT_ID` to the verified active MVN tenant ID
and provision `MVN_OPENAI_API_KEY` in the protected worker environment. Set
`MVN_OPENAI_MODEL` to override the default `gpt-6.2-sol`. Both analysis stages
send the existing text inputs to the OpenAI Responses API. Other tenant IDs
use the configured shared provider order. Dedicated provider failures leave
matches pending for retry. Belzakupki's local AI quota still applies.

Confirm the worker runs in a location supported by OpenAI before provisioning
the key. Deploy the reviewed release, then verify an analyzed MVN match records
`provider=openai` and a match from a different tenant uses a shared provider.
To disable the dedicated route, clear the tenant ID and the key and redeploy.

# Attachment extraction limits

ZIP and RAR entries are validated before extraction, including paths, links,
member count and declared expanded bytes. Selected document entries stream into
generated isolated directories with actual-byte checks. Nested archives are not
expanded. RAR requires a version exposing link metadata; other versions fail
closed. 7z extraction is disabled because supported py7zr versions do not share
a bounded streaming interface. Unsupported or rejected attachments contribute no
text and log a warning; the rest of the tender remains available.

Defaults: `WORKER_ARCHIVE_MAX_MEMBERS=100`,
`WORKER_ARCHIVE_MAX_BYTES=52428800`,
`WORKER_SPREADSHEET_MAX_ROWS=10000`,
`WORKER_SPREADSHEET_MAX_COLUMNS=256`,
`WORKER_EXTRACTED_TEXT_MAX_CHARS=120000`.
DOCX/XLSX ZIP packages also undergo the archive preflight before their parsers
open them. Text collection stops at its budget, rather than collecting the whole
document first; spreadsheet rows have a separate iteration limit. Binary Word
conversion has a 10-second deadline and bounded stdout. Native parsers and a
single PDF page can still allocate before returning text; service memory limits
remain the final containment boundary.

## Redis durability migration

Redis uses an external Docker volume selected by `REDIS_DATA_VOLUME`
(default `belzakupki_redis_data`), with AOF enabled, `appendfsync everysec` and
`maxmemory-policy noeviction`. The volume survives Compose removal. AOF everysec
limits the usual sudden-crash loss window to approximately one second; it is not
a replacement for backups.

For an existing deployment, preserve the **exact current** Docker volume mounted
at Redis `/data`, even when its name is an anonymous hash. Put that name in
`/opt/belzakupki/.env` as `REDIS_DATA_VOLUME`. Do not attach a new empty named
volume. Before recreating Redis, enable AOF on the existing running instance
(`CONFIG SET appendonly yes`) and wait until `INFO persistence` reports
`aof_enabled:1`, `aof_rewrite_in_progress:0`, `aof_rewrite_scheduled:0`,
`aof_last_bgrewrite_status:ok`, and `aof_last_write_status:ok`. Take a backup and
coordinate this migration under the shared-host deployment lock. Starting Redis
with `appendonly yes` before its existing data has been written to AOF can ignore
the old RDB data, so the order is essential.

The deploy script checks the actual mount and AOF readiness before stopping any
service. A mismatched volume, missing mount, stopped Redis or incomplete/failed
AOF rewrite aborts the rollout. For a fresh installation without a Redis
container, it creates the selected external volume under the deployment lock;
Docker retains that volume on subsequent deployments. Moving data to a different
volume is a separate explicit migration, never an automatic deploy action.

## Results maintenance fairness

Scheduled results checks process at most `WORKER_RESULTS_JOB_BATCH_SIZE` tenders
(default 5) per RQ job. Progress (`after_id`, frozen `through_id`, next scan time)
lives in the persistent Redis key `belzakupki:results-check:progress:v2` without
a TTL. The first run starts a new snapshot because the old cursor covered
all expired tenders. Rollback retains the original v1 cursor. The database commits before cursor advancement. A crash between commit
and Redis checkpoint can repeat the last chunk safely; completed result writes
are idempotent, and no-result rows also advance after a committed attempt.

The scheduler queues fresh ingestion and due profiles before results maintenance.
Chunks in an unfinished snapshot are spaced at least five minutes apart
after successful processing. A completed pass starts a one-hour cooldown. The deterministic unique scheduled job ID
prevents concurrent maintenance jobs. Do not enqueue the same callable under
arbitrary IDs while a scheduled maintenance job is active.

This is a row-count bound, not a hard wall-clock guarantee: each source's HTTP
requests and retries can still delay a chunk. Monitor actual chunk duration and
upstream failures; reducing the count reduces the maximum number of slow lookups
in a job. The old complete-snapshot drain helper remains for explicit maintenance
use, but the scheduler no longer calls it.

Only active Goszakupki and IceTrade sources have result adapters. The
scheduled and manual result queries cover the last 14 days after submission
closed for non-rejected matches in active non-market profiles. Accepted,
in-work, proposal-sent and CRM-linked matches known to the collector stay
eligible beyond the window unless already won or lost. Final tenders and
saved outcomes are excluded. A Kitlane lead may have no reverse CRM link.
Selection never deletes history or closes a deal.

## Goszakupki and GIAS coverage and comparison

Each global scan keeps its six-page maximum per run. While catching up, it
checks up to three newest pages before resuming the older interval. Markers
advance only with the committed scan. A burst can still exceed capacity.
A missing previous boundary at the 60-page cap records `last_gap` in the
independent cursor of each feed. Deploy the independent [source monitor](../ops/honor/watch/README.md)
to report this case even if a later search succeeds. The [overlap report](source-overlap.md)
compares saved references without contacting any site.

## Reviewed Goszakupki customer-field refresh

The bounded refresh command is allowlisted to Goszakupki external IDs
`3722135` (`/marketing/view/3722135`) and `3722307`
(`/etrade/view/3722307`). Run it only after the parser release is deployed.
The default invocation is read-only: it checks that exactly those two rows
exist under source `goszakupki_by`, verifies their exact source URLs, fetches
both current pages, and prints only customer fields before and after plus a plan
digest.

Build and review a plan:

```sh
docker compose run --rm api belzakupki-refresh-goszakupki-customer-details
```

Apply only the reviewed digest from that output:

```sh
docker compose run --rm api belzakupki-refresh-goszakupki-customer-details \
  --execute --plan-digest REVIEWED_SHA256_DIGEST
```

Execution fetches both pages again and refuses a changed digest. It then locks
the exact target rows in one short database transaction, rechecks their source,
external IDs, URLs and stored raw data, and writes only non-empty UNP, legal
address, and contact fields. Empty upstream fields never erase saved values;
all other raw data and document rows are preserved. If a row or source value
changed after review, make and inspect a new plan. Never substitute the general
ingest command for this targeted procedure.

## IceTrade 403 investigation

On 2026-11-12 at approximately 14:14 UTC, a diagnostic request using the
collector's existing `_create_client(should_verify_ssl())` and request headers
to `https://icetrade.by/tenders/all/view/1407896` returned HTTP 403,
`Server: HosterGuard`, and «Доступ к странице был заблокирован». The response
reported public IP `193.47.42.213` and transaction
`01a1d01b-aff4-7177-8067-62b156ae7846`. Earlier requests to the homepage,
search and robots endpoints also returned 403. The same tender opened in the
user's anonymous Edge session, while ordinary local curl through different
egress also received 403. These observations establish a request-dependent
upstream block; they establish neither an IP-only rule nor a sitewide outage.
The exact WAF rule remains unknown.

For a fresh incident, retain the request time and URL, HTTP status, response
server/body and transaction identifier. Do not repeatedly retry HTTP 403;
it is not a transient retry status in the collector. Ask the published
IceTrade support contact `oit@icetrade.by` to review the blocking rule and
confirm permitted API/export access and request-rate limits. A successful
browser visit alone does not prove that collector access has recovered.

Keep failures isolated by source and monitor fresh successful collection for
each source independently. GIAS is an available fallback, with no guarantee
that it covers every IceTrade procurement. Exact original/mirror references
are described in the [integration API contract](integration-api.md#get-apiv1opportunities).

## Source interruptions

The [optional DevBot monitor](../ops/honor/watch/README.md#procurement-alerts-on-by)
reports access restrictions, delayed searches and recovery using the existing
collector state. It runs independently of the application deployment.

Goszakupki and IceTrade share the Redis service and use independent keys.
A denial or a verification page sets a one-hour cooldown. After expiry only
a global search can obtain a single probe. IceTrade performs one listing GET.
Goszakupki opens its guest session with one homepage GET, checks the lease
again, then fetches the first unfiltered page once with the same client.
Neither probe follows redirects. A failed step leaves the pause in place.
Only a validated listing reopens that source.
Check the TTL of `belzakupki:<source_code>:cooldown` and presence of
`belzakupki:<source_code>:probe-required`. A missing cooldown with a pending
probe is normal until the next global job. Never clear the keys to retry.
The scheduler defers an otherwise successful profile for its usual interval
without stamping a complete run. The two unaffected sources continue.

1. Keep the existing worker in Belarus. Check authenticated market health and
   the actual GIAS and BUTB results, plus the time of the last completed
   Kitlane sweep. A mirror only supplies records published there.
2. If the denial persists, request an approved API, export, or explicit
   permission for the collector and its rate limits from the operator.
   Record the request ID, URL and time without sharing cookies or keys.
3. If permitted by the operator, a dedicated machine in Vitebsk can run one
   source adapter and submit validated pages over authenticated transport.
   Keep the same single scheduler and cooldowns. Test duplicate replay and
   worker failure before switching ownership. No home VPN or additional worker
   is required for this release.

For Goszakupki look for a coverage warning if the previous page markers
disappeared or the scan reached 60 pages. The bounded scan cannot guarantee
recovery of notices removed from the registry.

## GIAS recovery

Release the Kitlane consumer first. No schema or manual data migration is
needed. The global job runs recovery after notifications every 30 minutes.
Inspect the worker log entry `Public evidence recovery` for checked and
updated records, page requests, saved files, failures and Goszakupki availability.
New deployments should check the existing Redis pause keys, counts of recent
matched GIAS records with provider links but no saved attachments, and free
disk space before rollout. Recheck after the first global job and after the
first successful source probe. An upstream block can leave the file count at
zero even when metadata recovery succeeds. Never reset a pending probe.

The worker scans up to 48 open and 64 recent closed matches per pass, with
priority for missing indexes. It starts at most six GIAS detail requests,
eight original pages and twelve downloads per pass. The archive has a reserved
share. Failed work rotates behind unserved records. Search or detail timeouts
do not cause a second AI evaluation or notification during recovery.

The Compose volume `document_cache` is mounted at `DOCUMENT_CACHE_DIR` with
write access for the worker and read-only access for the API. Files expire
after 31 days. Storage is limited to 512 MiB and 8192 entries, with a 1 GiB
free-space reserve. Cache eviction leaves order attachments untouched.
Rollback by deploying the previous collector SHA before rolling back Kitlane.
The previous version ignores the new JSON fields and volume.

## Selective procurement proxy

The worker reads `GOSZAKUPKI_PROXY` and `ICETRADE_PROXY` independently.
Empty values preserve direct production routing. Connect and test the
[private relay](../ops/honor/README.md) before enabling either setting.
Deploy the relay with separate API and worker permissions before the application.
The API uses the same Goszakupki proxy for inventory lookups and original
downloads on cache misses, including exact public references from GIAS. The
worker retains the only IceTrade route. Do not set a process-wide HTTP proxy.
Keep shared source cooldowns intact. Verify an authorized attachment on an
uncached procedure and check that other containers cannot use the relay.

The opportunities feed exposes `tender.document_count` and
`tender.document_inventory_complete` from the saved inventory only. A null count
means unknown. An incomplete positive count is a lower bound. Only a confirmed
empty inventory is shown as zero. Neither feed listing nor counting downloads
originals. The scoped detail endpoint can refresh a missing or incomplete
inventory. Download IDs belong to that authorized publication.

## Weekly database retention

The [BY retention timer](../ops/retention/README.md) runs independently of
Compose. It shares the deployment lock above. Before changing the PostgreSQL
image, database identity, mirror references or incoming tender foreign keys,
review and rehearse the retention job against the new schema as well.

## Scheduled collection and coverage

Revision `51819a5acdd3` adds a durable detail queue. Save a database backup
before deployment. The retention scripts have a strict incoming FK check.
Install the matching [retention files](../ops/retention/README.md) under the
shared lock after migration. Run the rehearsal without `--apply`. A rollback
to older application code can leave this additive table and these retention
scripts installed. Do not downgrade the schema with queued work.

Scheduled Goszakupki and IceTrade profile searches rotate whole pages, up to
five and three page requests respectively and 60 distinct rows per pass.
The nationwide isolated HVAC market interleaves its original terms with
equipment, service and OKRB searches. Regional profiles keep their regions.
A successful batch does not mean every term was searched. For example, 25
queries with three pages per job require at least nine successful jobs to
visit all terms. A partial profile denial saves validated pages and resumes
from the failing query. The independent global feeds remain enabled.

Listing matches, profile hits and ambiguous headings enter the detail queue.
A stable 1% sample of remaining IDs checks for missed lots. Every three
minutes the single worker can verify up to three cards per site, including
an oldest waiting item. Failed checks wait for retry. A complete unchanged
snapshot can be reused for 24 hours. An absent protocol waits six hours.
New background operations check combined HTTP traffic over the current
and previous five minute buckets. Details and AI yield at eight requests,
recovery and results at twelve. These are admission thresholds, not site
quotas. In-flight work, search and interactive downloads can exceed them.
Source guards and single-probe recovery still apply.

Run on BY without contacting the procurement sites.

```sh
docker exec belzakupki-worker-1 python -m worker.collection_metrics --hours 48
docker exec belzakupki-worker-1 python -m worker.collection_metrics --hours 24 --hourly
```

The report compares completed UTC hours with an equal preceding window.
Use `--until YYYY-MM-DDTHH:00` for repeatable windows. Database cohorts count
newly saved cards and their current market matches. Redis holds 14 days of
counters. Compare HTTP rates only over instrumented hours. Zero observed
hours means unknown traffic. HLL estimates repeated URLs excluding warmups.
A search blocked by the local guard is not a new denial. Inspect
`access_events`, `denied_403`, `denied_429`, `denied_verification`,
`observed_pause_seconds`, `partial_search`, `scan_deferred`, `fresh_gap`,
`lost_overlap`, `queue_now`, `detail_expired`, `lot_only_match`,
`sample_checked` and `sample_matched`. Sample checks include partial retries.
Any sample match warrants reviewing the filter. Counts cannot establish
complete coverage during outages or quantify notices never listed.

### Vitebsk document checks

With VITEBSK_PILOT enabled, compare vitebsk_queue_now (regional direct
matches and pilot keyword hits awaiting lot checks) with queue_now (all
regions, including older work). Regional keywords justify checking a listing,
never automatic publication. Regional recovery rotates through batches of
24 open, matched market cards. Per global feed run it admits one GIAS
detail or first-party file, one Goszakupki page and two Goszakupki files at
most. A required access probe disables all recovery traffic to Goszakupki.
Exact procedure references remain in stored source data. Never replay a
browser session or supply an invented Referer.

Run the following read-only report on BY to inspect original URLs, candidate
pairs, verified file references, cached copies and local screening results.

```sh
docker exec belzakupki-worker-1 python -m worker.regional_documents
```

A missing pair is inconclusive, including when a GIAS snapshot is stale.
A link alone never confirms a complete inventory. At most two cached files
per run receive a local keyword check. Receipts expire after 24 hours (six
hours for unreadable files). Absence of text or keywords never rejects a
notice. Manager retains its separate qualification workflow. Only existing
eligible CRM jobs may send cached text to their configured AI provider.

### Collection coverage and offline review

GIAS runs first. For Goszakupki, a unique current GIAS publication with
the same verified procedure URL and deadline minute can provide complete
lots. Individual file links do not establish completeness. During a pause
the worker rotates through up to 24 extra queued IDs locally. Inspect
`detail_from_gias` for completed checks.

An unrecognised Goszakupki listing or a non-document 303 suspends collection
for the normal one-hour interval. Review `unrecognised_listing`,
`technical_pauses` and `redirect_<status>_<operation>_<target>` separately
from HTTP denials. Targets are coarse categories. No Location is stored.
A legitimate redirect can also cause a pause. Keep the single probe enabled.

Global Goszakupki and GIAS scans use spare capacity within six pages per
run to return to a saved gap. Inspect `repair_pending`, `repair_completed`,
`repair_failed` and `repair_exhausted`. Recovery is limited to page 120,
120 repair reads and three failures per interval. A missing historical
anchor or an exhausted repair leaves coverage uncertain.

To review stored active cards missing a match for the isolated nationwide
HVAC market, use the worker on BY with the configured tenant and profile.

```sh
docker exec belzakupki-worker-1 python -m worker.market_recheck --tenant-id 1 --profile-id 8
```

Check the proposed IDs, deadlines and terms. To insert only those missing
matches, append `--apply-digest` with the reviewed digest. Changes to the
candidate set abort the transaction. Run the report again to verify.
This command uses local data only and leaves existing matches untouched.

### Запрос оператору IceTrade

Перед отправкой проверьте актуальные контакты оператора.

> Добрый день! Мы ведём мониторинг открытых закупок по вентиляции,
> кондиционированию и холодильному оборудованию в Беларуси. При обращении
> к поиску IceTrade получаем HTTP 403 и перенаправления 303. Подскажите,
> пожалуйста, доступен ли официальный API, выгрузка XML/CSV или подписка
> на новые и изменённые закупки с лотами, сроками и ссылками на документы?
> Каковы условия подключения и стоимость? Разрешён ли автоматизированный
> доступ к открытым страницам и какие ограничения по частоте и объёму
> действуют? Какие данные о времени запроса и идентификаторе ошибки нужны
> для проверки отказов? Спасибо!

### Vitebsk discovery pilot

Set `VITEBSK_PILOT=true` in the BY environment and recreate worker and scheduler
together. The existing half-hour job starts with Goszakupki. The configured
CRM and market profiles share discovery and local routing. Their individual
scheduled HTTP jobs are suppressed. Other independently scheduled customers
keep their own settings. The shared feed becomes regional for all consumers.
Existing publications, decisions and result tracking remain intact.

Each site rotates its own terms after commit. Goszakupki and IceTrade send
region 2 on every search, including the first recovery page. Only the normal
single probe may resume a paused source. Up to three pages are read, with
the last slot available for continuation. Check `vitebsk_pages`,
`vitebsk_partial`, `vitebsk_restart`, `vitebsk_depth_limit`, and the
`belzakupki:vitebsk:v1:<site>` cursor. GIAS and BUTB search the first page
per term and check the purchaser region locally before detail collection.
Unknown locations can be missed. These filters cannot establish the exact
work address. Unrelated detail tasks wait and general evidence recovery is
suspended during the pilot. Use the actual search log and market health
timestamps for progress. Separate profile schedules do not run in this mode.
To restore the previous feed, set the flag to false and recreate both services.
Do not reset access guards or delete earlier cursors.

### Ручная проверка на HONOR

Для просмотра сайтов вручную используйте Windows App через Tailscale
и учётную запись mvn на HONOR. Ярлыки BelZakupki открывают окна Edge
с отдельным профилем. RDP даёт доступ ко всему рабочему столу этой учётной
записи. Вход в Edge не меняет сессию HTTPX.

Для отдельного проекта доступа к одной вкладке сначала согласуйте
разрешённый способ работы с площадкой. Поиск должен начинаться в том же
интерактивном браузере, который увидит оператор. При проверке доступа
остановить действия, уведомить владельца через DevBot и дать ему открыть
только нужное окно после авторизации в частной сети. Сам оператор проходит
проверку на сайте. Доступ к окну прекращается по таймауту. Ссылка не должна
давать доступ сама по себе. Не передавать cookies, снимки экрана или данные
проверки через Telegram. Для возобновления требуется валидная выдача с
ожидаемыми фильтрами и соблюдение пауз площадки. Не считать переход по
ссылке подтверждением доступа.
