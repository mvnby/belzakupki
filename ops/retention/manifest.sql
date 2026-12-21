-- Only run on the isolated restore. Freeze both IDs and row contents.
COPY (
    SELECT t.id, md5(t::text)
    FROM public.tenders t JOIN unlinked u ON u.id = t.id
    ORDER BY t.id
) TO STDOUT;
