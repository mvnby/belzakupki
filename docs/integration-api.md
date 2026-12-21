# Integration API v1

BelZakupki remains an independent collector and relevance service. Consumers
use HTTP only; they never share its database. Interactive users authenticate
with their own login; integration credentials cannot access the management API.

## Authentication and scope

All deployments require a randomly generated `API_SECRET_KEY` (32+ characters).
There is no anonymous first-user fallback. Keep existing users/passwords; rotate
any seed password before enabling production. Missing/weak signing secrets stop
startup. Generate secrets directly in protected environment storage, never in
logs, source control or command-line arguments.

The first consumer is configured by `INTEGRATION_API_KEY` (32+ random characters),
`INTEGRATION_TENANT_ID` and optional comma-separated `INTEGRATION_PROFILE_IDS`.
Only this active tenant's matches are returned. Profile IDs further narrow access;
they cannot widen tenant scope. Omit the profile filter only when all profiles in
that tenant belong to the consumer. Use a different key from `API_SECRET_KEY`.
The initial deployment supports one independently revocable consumer key; a
multi-customer key registry, quotas and billing are separate product work.

## GET /api/v1/opportunities

Supply `Authorization: Bearer <integration-key>` over HTTPS. `limit` is 1–100
(default 100). `cursor` is opaque, signed and tenant-bound. OpenAPI is available
at `/openapi.json` and interactive documentation at `/docs`.

Response:

```json
{
  "items": [{
    "id": 42,
    "updated_at": "2026-09-19T10:00:00Z",
    "profile": {"id": 1, "name": "HVAC"},
    "score": 85,
    "relevance_status": "confirmed",
    "eligible": true,
    "tender": {
      "id": 100, "source": "goszakupki_by", "external_id": "12345",
      "title": "Поставка кондиционеров", "customer_name": "Заказчик",
      "url": "https://goszakupki.by/request/view/12345",
      "canonical_url": "https://goszakupki.by/request/view/12345",
      "deadline_at": "2026-10-01T12:00:00Z",
      "published_at": "2026-09-19T09:00:00Z",
      "estimated_value": "15000 BYN", "contacts": null
    },
    "reason": "Совпадение по профилю HVAC",
    "ai_analysis": {"relevant": true}
  }],
  "next_cursor": null,
  "has_more": false
}
```

This is a **current-state reconciliation feed**, not a lossless event log:

1. Start with no cursor; process each page transactionally.
2. Save `next_cursor` only after successfully applying that page.
3. Continue while `has_more=true`; terminal `next_cursor=null` resets the scan.
4. Start another complete scan on the next polling interval. This deliberately
   revisits existing matches and catches updates to older records without a
   timestamp race with long-running collector transactions.
5. Deduplicate by destination tenant + `tender.source` + `tender.external_id`,
   not match ID: multiple profiles can match the same procurement. Use a stored
   fingerprint to skip unchanged rows. Never overwrite staff status/comments.

`relevance_status` is `confirmed` (AI accepted), `rules_only` (AI bypassed,
including exhausted credits), `pending`, or `rejected`. `eligible` additionally
checks active profile/source, an open procurement status, external ID and deadline.
An unknown deadline remains eligible; consumers can apply a stricter policy.
Automated intake should default to `eligible=true` and `confirmed`; accepting
`rules_only` requires an explicit consumer setting. Relevance is a model/rule
assessment, not a promise that the procurement meets every commercial condition.

Repeated pages are safe to replay. Current-state scans do not publish deletion
tombstones; a disappeared record must never cause automatic deletion of a CRM
lead. The feed is intended for modest per-tenant match volumes; an indexed durable
change log can replace full reconciliation if measured scale requires it.

`tender.canonical_url` is optional and nullable. It identifies the exact current
procurement when an authoritative reference is available, allowing a consumer
to group mirrors within the destination tenant. Consumers must independently
validate and normalize it. Native `source`, `external_id` and `url` stay intact
for scoped details and documents; a canonical reference never grants access.
No title, customer, amount or document similarity establishes identity.

Supported canonical URLs use HTTPS without a `www` alias: Goszakupki
`/{marketing,etrade,request,single-source,single-source-reference,limited,auction,other,two-stage-first,two-stage-second}/view/<positive-id>`,
IceTrade `/tenders/all/view/<positive-id>`, and BUTB
`https://zakupki.butb.by/auctions/viewinvitation.html?auction=<identifier>`.
The Goszakupki procedure kind and ID are both identity; BUTB's `auction` query
parameter is identity and must not be removed. Scheme/default-port, host alias,
irrelevant query and fragment differences do not create a second procurement.
Unknown routes, credentials, nondefault ports and lookalike hosts fail closed.
Control characters including DEL are rejected before trimming outer whitespace;
remaining whitespace or backslashes are rejected. Goszakupki and IceTrade accept
one optional trailing path slash; BUTB requires the exact HTML path.

For existing GIAS records, the reference is derived at export from the provider's
top-level `raw_data.auctionUrl`; no backfill is needed. Nested
`oneSourcePurchase.auctionUrl` refers to another procedure and is ignored, as are
`links[*].link` documents. IceTrade extraction accepts only explicitly labelled
current-procurement links in detail tables, including the user-provided real
example `1407896`: the row «Адрес сайта, обеспечивающего доступ на ЭТП» links
to `https://goszakupki.by/limited/view/3836760`. A platform homepage can coexist
in that cell, and document links can appear nearby; neither carries identity.
The regression fixture reproduces that reported structure. Collector-host live
access remains blocked by the upstream 403.
Search requests include the site's current Limited, two-stage and marketing
procedure types alongside the previously enabled types, retaining profile text
and region filters.
Missing listing references or transient detail failures preserve a verified
reference. Two different explicit valid references suppress canonical export,
retain both evidence URLs, and require operator review rather than silently
switching identity. An intervening invalid reference suppresses export while
retaining the prior verified URL for subsequent conflict detection. Release
consumers that accept this field before the collector:
older strict consumers reject unknown fields.

401 means invalid credentials, 403 means disabled/missing tenant, 400 means
invalid cursor, 422 invalid page parameters, 503 unavailable configuration.
Retry transient failures with bounded backoff; never advance the checkpoint on
failure. After key rotation, cursors remain valid unless the signing key changes.

## Operational probes

`/api/health` and `/healthz` return JSON, verify PostgreSQL and Redis, and return
503 on dependency failures. `/api/ready` additionally requires a recent scheduler
heartbeat and a live RQ worker heartbeat. A deliberate deployment pause returns
503 readiness while the read API remains usable. These probes prove process
availability, not successful collection from every upstream source; monitor
latest successful tender ingest separately.

When several profiles match the same procurement, retain their independent
states keyed by `match.id`, then aggregate those states under the procurement's
`tenant + source + external_id` key. A rejected match in one profile must not
replace an eligible confirmed match in another. Recompute aggregate eligibility
from the retained matches using the consumer's configured relevance policy;
do not sequentially overwrite one tender-level relevance field with each match.

## GET /api/v1/tenders/{source}/{external_id}

The same `Authorization: Bearer <integration-key>` returns the details for one
tender only when at least one of its matches belongs to the configured tenant
and profile allowlist. A guessed source and external ID therefore cannot expose
another tenant's tender. The response carries the normalized tender fields and
the collector's available customer data. Missing upstream fields stay `null`;
the collector never invents an UNP, address, or corrected contact value.

```json
{
  "source": "goszakupki_by",
  "external_id": "455",
  "source_url": "https://goszakupki.by/...",
  "title": "Поставка оборудования",
  "deadline_at": "2026-10-01T12:00:00Z",
  "estimated_value": "12000 BYN",
  "customer": {
    "name": "Заказчик", "unp": "123456789",
    "legal_address": "г. Минск, ...", "postal_address": null,
    "contacts": {"name": "Иванов И.И.", "phone": "+375...", "email": "mail@example.by"}
  },
  "objects": [{"number": "1", "name": "Оборудование", "quantity": "8 шт."}],
  "document_inventory_complete": true,
  "documents": [{
    "id": "sha256-hex", "name": "specification.doc",
    "source_url": "https://goszakupki.by/...",
    "extracted_text": "...", "extracted_text_truncated": false
  }]
}
```

`extracted_text` is the collector's saved document extraction, capped at
120,000 characters for each document. It preserves source text as extracted;
the consumer decides whether conflicting contact values need review. The
consumer should impose its own smaller combined prompt budget when assembling
several documents.

For a scoped native Goszakupki record with an empty saved inventory, the API
checks the exact current publication for links. A separate short cache shares
this bounded lookup between detail and download requests. No procurement record
is updated. A missing, unavailable or capped inventory has
`document_inventory_complete: false`. Links recovered this way carry no saved
extraction from a previous version.

`lots` for a native Goszakupki procedure uses the publication's lot row and
its attached conditions. Quantity, budget, status, OKRB code, delivery period
and delivery place are separate. A detail row with conditions does not create
another lot. Older malformed records use the same bounded page lookup as the
document inventory. If that lookup is unavailable or the table is ambiguous,
`lot_inventory_complete` is false and only identifiable saved lots can remain.
Delivery place is the wording in the native lot. Additional sites may be
specified in the original documents.
The opportunities feed includes already stored native lots and their
`lot_inventory_complete` flag. Missing lot snapshots remain available through
the scoped detail endpoint.

## Dedicated tender market feed

`GET /api/v1/tender-market/publications` lists public notices matched by
`INTEGRATION_MARKET_PROFILE_IDS` in the authenticated integration tenant.
Use distinct, active source profiles that belong to that tenant. Missing,
overlapping or unavailable profiles return 503. Market cursors are bound to
the integration tenant and exact market profile set.

A sweep lists accepting notices with an upcoming deadline or a publication
date within 30 days when the deadline is absent. It also includes notices
with lifecycle updates within the last day. Use `history_days=30` on the first
page after an outage to include updates and expired submission deadlines from
the last 30 days. The signed cursor carries the window through the final page.
Both requests include `source_health` for the authorised market profiles.
Records contain the public source code, state (ok, unknown, blocked or failed)
and last successful search timestamp. A blocked source retains its previous
timestamp. Missing progress must not prevent retrieval of saved data.
Consumers retire unseen notices
only after the sweep completes. Each page holds at most 100 entries.
The market projection contains public source facts. The collector skips AI
and notifications for matches in these dedicated profiles.

A scheduled Goszakupki search processes up to 60 notices per profile and
120 for the global feed. It saves page positions in Redis after committing
the records. Resumed global scans reread the head and overlap one page.
The other sources collect up to 20 notices per profile.
ICETRADE and GIAS read the first page of each distinct search
and take turns selecting notices from those pages. This keeps later
equipment queries in the sample when an earlier search fills a page.
BUTB uses the public registry's subject search and reads its first page for
each distinct term. Selection shares the same 20-notice cap across terms.
The registry can publish a deadline as a Minsk calendar date. Such notices
remain eligible through that date while the source accepts submissions. The
market feed returns a timestamp when the registry specifies a time.
The collector evaluates named lots in the market profile and retains the
saved inventory on repeated identical listings. The scheduled market task
ends after collection and matching.

GIAS reads details only for the selected unique publications. The saved lot
place comes from the detail's `deliveryLot`, independently of the
organizer's address. The feed uses the saved source fields.

Market-scoped detail and original routes share the same prefix. A tender
must have a verified source reference in the selected market profiles. These
routes enforce the existing upstream attachment limits and return only the
public source content. Kitlane is responsible for applying its company-specific
filters after reading the shared feed.

For a GIAS publication with an empty attachment list, these routes can
resolve its verified Goszakupki reference using the same bounded inventory
reader. The detail keeps the GIAS identity and carries the actual
`documents_source_url`. The download uses the scoped GIAS identity and
the attachment ID from that detail.

`objects` carries source-provided structured procurement objects. Existing
collectors store these as `lots`, so `objects` mirrors `lots` until a provider
supplies a more specific object model. A document-only site or unit breakdown
is not inferred from prose: it remains in `extracted_text` until a source
parser has an explicit, verified schema for it.

## GET /api/v1/tenders/{source}/{external_id}/documents/{document_id}

The same scoped bearer credential downloads the original document bytes. The
service only proxies an HTTPS attachment whose host is the tender source host
or its subdomain, on the source's configured port and without URL credentials.
It validates every redirect under those same rules, follows at most three,
warms source sessions where needed, and enforces a 25 MiB streaming limit. This
keeps source-specific access in BelZakupki while air-api persists its own
attachment. `document_id` comes from the detail response and is a stable
SHA-256 identifier of the document name and source URL.

### Late market matches

The public market expands “сплит-система” into spaced and hyphenated source
queries and scores both forms as one term, including exclusions. Stored
profiles and CRM scoring stay unchanged. A new match for a notice that expired
within 30 days is included in the daily window even when the publication itself
was last edited earlier. Market profiles are isolated from CRM intake.

When reconciling known missing archived notices, first report the exact source,
external ID, deadline and existing match IDs in a read-only transaction. Check
the deployed release, active integration tenant and isolated market profile.
Run the normal market scorer without a flush and review the proposed matches.
For an approved recovery, lock and recheck those same records. Insert only
missing, qualifying market matches through the scorer. Abort on changed scope,
identity, dates, scores or any other pending writes. Leave CRM matches,
source records, profiles and documents untouched. Verify the next regular
sweep and the company's archive, including distinct IDs for original notices
and their mirrors.

### GIAS recovery and public originals

The global GIAS feed scans up to six 20-row pages with a separate Redis
checkpoint after commit. Targeted searches retain their profile limits.
A failed detail lookup keeps the last verified inventory for the same
procedure. The worker retries incomplete matched records from the past
30 days and open tenders. Only the exact procedure kind and ID can join
public data across sources. Customer fields also require matching taxpayer
numbers. Recovery never creates a match or updates an order.

When there are no native GIAS attachments, both authorized detail routes
can return an optional `documents_source_url` with the exact original
Goszakupki procedure. Links are limited to that procedure's public
`get-file` endpoint. A GIAS list alone does not establish a complete native
inventory. Delegated files carry no extracted text from other records.
The API validates membership and scope again before opening a cached file
or streaming it from the original host. A missing file during a pause
returns 503. A cache entry by itself never grants access.

## Public Goszakupki invitations

Set `INTEGRATION_INVITATIONS_ENABLED=true` on the API only for a trusted integration.
The default is disabled. The same bearer key and active integration tenant are
required. This independent permission allows lookup of one public native
publication outside that tenant's matches. It does not expand the feed, market
or scoped tender endpoints. Keep the Goszakupki source active and configure
the same API proxy and source guard used for on-demand originals.

* `GET /api/v1/invitations/tenders/goszakupki_by/{external_id}`
* `GET /api/v1/invitations/tenders/goszakupki_by/{external_id}/documents/{document_id}`

Both accept one optional `kind` from the exact Goszakupki procedure routes
(`marketing`, `etrade`, `request`, `single-source`, `single-source-reference`,
`limited`, `auction`, `other`, `two-stage-first`, `two-stage-second`).
Normalize the publication number to 1–18 ASCII digits without leading zeros.
For example, `auc0003959649` maps to `3959649`. Without a kind the API returns
the canonical URL from the unique native index entry or fails. There is no
fallback to other sources, title search or probing possible procedure types.
If the number is absent, ask for the exact publication link. For
`https://goszakupki.by/request/view/3959649`, use `3959649?kind=request` and
pass the same kind on the document request. An unindexed link needs a matching
current-page marker or a verified file for that procedure. No tender or match
is created.

The response contains only `source`, `external_id`, canonical `source_url`,
nullable `title` and `deadline_at`, `documents` (each with `id`, `name` and
`source_url`) and `document_inventory_complete`. Treat an incomplete inventory
as partial, even when empty. Use the document endpoint for bytes. Each download
checks membership in the exact current page inventory before consulting the file
cache. Page reads share the bounded on-demand cache (up to ten minutes), guard
and proxy. Legacy unbound links and files from other procedures are excluded.

The API returns 403 when disabled, 404 for a missing publication, inactive
source or unknown file, 409 for conflicting identities, 422 for malformed
arguments and 503 when the page cannot be fetched. Stop on conflicts and
request the original link rather than trying another kind.
