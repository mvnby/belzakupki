\set ON_ERROR_STOP on
SET application_name = 'belzakupki_weekly_retention';
SET search_path = pg_catalog, pg_temp;
SET row_security = off;
SET TIME ZONE 'UTC';
SET DateStyle = 'ISO, YMD';
SET statement_timeout = '240s';
SET lock_timeout = '2s';
SET idle_in_transaction_session_timeout = '30s';

-- Keep both sides of a cross-source reference, using the same normalization
-- as the original one-time cleanup.
CREATE FUNCTION pg_temp.ref(val text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT rtrim(regexp_replace(regexp_replace(
        lower(split_part(split_part(btrim(val), '?', 1), '#', 1)),
        '^https?://(www[.])?', ''), ':(80|443)/', '/'), '/')
$$;

CREATE TEMP TABLE saved_refs (id integer, url text);

CREATE PROCEDURE pg_temp.check_schema() LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT count(*) <> 4 OR count(DISTINCT conrelid) FILTER (
            WHERE conrelid IN ('public.tender_matches'::regclass,
                                'public.tender_documents'::regclass,
                                'public.tender_results'::regclass,
                                'public.detail_tasks'::regclass)
              AND convalidated
              AND conkey = ARRAY[(SELECT attnum FROM pg_attribute
                                  WHERE attrelid = c.conrelid AND attname = 'tender_id')]
              AND confkey = ARRAY[(SELECT attnum FROM pg_attribute
                                   WHERE attrelid = c.confrelid AND attname = 'id')]
        ) <> 4
        FROM pg_constraint c
        WHERE confrelid = 'public.tenders'::regclass AND contype = 'f')
    THEN
        RAISE EXCEPTION 'Unexpected foreign keys referencing public.tenders';
    END IF;

END $$;

-- Snapshot versions are local to this connection, never compared across
-- databases. Changed and newly inserted mirrors must be checked again.
CREATE TEMP VIEW mirrors AS
    SELECT t.id, t.xmin AS version, t.url, t.raw_data
    FROM public.tenders t JOIN public.tender_sources s ON s.id = t.source_id
    WHERE s.code IN ('icetrade_by', 'gias_by');
CREATE TEMP TABLE scanned (id integer PRIMARY KEY, version xid);
CREATE PROCEDURE pg_temp.add_refs() LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO saved_refs
    WITH delta AS MATERIALIZED (
        SELECT m.* FROM mirrors m
        WHERE NOT EXISTS (SELECT FROM scanned p WHERE p.id=m.id AND p.version=m.version)
    )
    SELECT DISTINCT t.id, pg_temp.ref(v.url)
    FROM delta t
    CROSS JOIN LATERAL (VALUES (t.raw_data->>'canonical_url'),
                               (t.raw_data#>>'{raw_data,auctionUrl}')) AS v(url)
    WHERE v.url IS NOT NULL AND length(v.url) <= 1500
      AND pg_temp.ref(v.url) IS DISTINCT FROM pg_temp.ref(t.url);
END $$;

-- Collect the expensive URL set before blocking writers. Keep both reads
-- on the same snapshot so no concurrent edit can slip past the delta check.
BEGIN ISOLATION LEVEL REPEATABLE READ;
CALL pg_temp.check_schema();
CALL pg_temp.add_refs();
INSERT INTO scanned SELECT id, version FROM mirrors;
COMMIT;
ANALYZE scanned;
CREATE INDEX ON saved_refs (url);
CREATE INDEX ON saved_refs (id);
ANALYZE saved_refs;

CREATE TEMP VIEW unlinked AS
SELECT t.id FROM public.tenders t
WHERE t.deadline_at IS NOT NULL AND t.created_at IS NOT NULL AND t.updated_at IS NOT NULL
  AND greatest(t.deadline_at, t.created_at, t.updated_at, t.published_at)
      < :'asof'::timestamptz - interval '30 days'
  AND t.is_matched_checked
  AND NOT EXISTS (SELECT FROM public.tender_matches m WHERE m.tender_id = t.id)
  AND NOT EXISTS (SELECT FROM public.tender_documents d WHERE d.tender_id = t.id)
  AND NOT EXISTS (SELECT FROM public.tender_results r WHERE r.tender_id = t.id)
  AND NOT EXISTS (SELECT FROM public.detail_tasks q WHERE q.tender_id = t.id AND q.completed_at IS NULL)
  AND NOT EXISTS (SELECT FROM saved_refs x WHERE x.id = t.id)
  AND NOT EXISTS (SELECT FROM saved_refs x WHERE x.url = pg_temp.ref(t.url));
