# belzakupki
Сервис мониторинга закупок Беларуси: сбор тендеров, фильтрация по нишам, скоринг релевантности и уведомления в Telegram/email.

## Integration and production

See [Integration API v1](docs/integration-api.md) for the scoped read API and
[deployment](docs/deployment.md) for reviewed releases and resource-safe rollout.
Set a random `API_SECRET_KEY` of at least 32 characters before starting the API;
anonymous access to management endpoints is never enabled.

## Local backend with Docker

```bash
docker compose build
docker compose up -d db redis
docker compose run --rm api alembic upgrade head
docker compose run --rm api belzakupki-seed
docker compose up -d api worker scheduler telegram
```

Run the first ingest manually:

```bash
docker compose run --rm api belzakupki-ingest-goszakupki --limit 20
```

Run the test HVAC search for Vitebsk region:

```bash
docker compose run --rm api belzakupki-ingest-goszakupki --search-preset hvac-vitebsk --limit 20
```

Show saved tenders and scored matches:

```bash
docker compose run --rm api belzakupki-list-tenders --limit 20
docker compose run --rm api belzakupki-list-matches --limit 20
```

The four sources use verified TLS. Goszakupki and IceTrade omit the
[GlobalSign intermediate](https://secure.globalsign.com/cacert/gsgccr46alphasslca2025.crt)
from their server chains. The packaged certificate has SHA-256 fingerprint
`D2AC9DCC7A255029A5F5180D63F1A9ED60E11412A85C148D4B71F6AE1A36695C`
and expires on 2029-06-23. Verify a replacement against the public root bundle
before packaging. Check both hostnames from the worker on renewal.

The API is available at <http://localhost:8008/healthz> by default. Tender data
can be read from <http://localhost:8008/api/tenders?limit=20> and scored matches
from <http://localhost:8008/api/matches?limit=20>. Set
`API_PORT` to expose it on a different host port. If local Postgres or Redis
ports are already busy, set `POSTGRES_HOST_PORT` or `REDIS_HOST_PORT`.

## Local backend without Docker

```bash
python -m venv .venv
.venv/bin/python -m pip install -e .
export PYTHONPATH=packages/db:apps/worker/src
docker compose up -d db redis
.venv/bin/alembic upgrade head
.venv/bin/belzakupki-seed
.venv/bin/belzakupki-ingest-goszakupki --limit 20
.venv/bin/belzakupki-ingest-goszakupki --search-preset hvac-vitebsk --limit 20
.venv/bin/belzakupki-list-tenders --limit 20
.venv/bin/belzakupki-list-matches --limit 20
```

The parser warms up a session on `goszakupki.by` before requesting posted
tenders. Run the local Redis service for the shared source cooldowns.

## Docker troubleshooting

If Compose reports `dependency failed to start: container belzakupki-db-1 is
unhealthy`, check the database logs:

```bash
docker compose logs --tail=120 db
```

If the log contains `No space left on device`, Docker Desktop has run out of
internal disk space. A safe first cleanup is:

```bash
docker builder prune -f
docker compose restart db
docker compose up -d api worker scheduler telegram
```

If it happens again, remove unused Docker images as well:

```bash
docker image prune -a
```

Do not remove Docker volumes unless you intentionally want to delete local
database data.
