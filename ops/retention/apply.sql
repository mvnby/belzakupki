-- Load and index the manifest before taking any production write locks.
ALTER TABLE candidates ADD PRIMARY KEY (id);
ANALYZE candidates;
CREATE TEMP TABLE removed (id integer PRIMARY KEY);

BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL statement_timeout = '30s';
-- Readers can continue. Wait at most two seconds per lock. All subsequent
-- eligibility checks see changes committed before these locks were granted.
LOCK TABLE public.tender_sources, public.tenders, public.tender_matches,
           public.tender_documents, public.tender_results, public.detail_tasks IN SHARE ROW EXCLUSIVE MODE;
CALL pg_temp.check_schema();
-- Only add protections, even if an old URL disappeared in the meantime.
CALL pg_temp.add_refs();
WITH gone AS (
    DELETE FROM public.tenders t USING candidates c
    WHERE t.id = c.id AND md5(t::text) = c.signature
      AND t.id IN (SELECT id FROM unlinked)
    RETURNING t.id
)
INSERT INTO removed SELECT id FROM gone;
COMMIT;

COPY (SELECT id FROM removed ORDER BY id) TO STDOUT;
