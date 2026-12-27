-- Run with psql -X -qAt -v ON_ERROR_STOP=1 on the isolated local test installation.
-- Same row format as RegistryCopy.Snapshot, including empty tables. One MVCC snapshot.
-- Preserve the exact JSONB text used by RegistryEvidence for the permanent row digest.
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL row_security = off;
SELECT jsonb_build_object(
    'database', current_database(), 'role', current_user, 'oid', oid::bigint,
    'serverStarted', pg_postmaster_start_time(), 'observed', statement_timestamp(),
    'registry', jsonb_build_object('schema', 1,
        'jobs', coalesce((SELECT jsonb_agg(to_jsonb(j) ORDER BY id)
                          FROM public.search_job j), '[]'::jsonb),
        'results', coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY fingerprint COLLATE "C")
                             FROM public.search_result r), '[]'::jsonb))::text)
FROM pg_database
WHERE datname = current_database() AND datname = 'strategylab_test'
  AND current_user = 'strategylab_test_app' AND session_user = current_user
  AND inet_server_addr() = inet '127.0.0.1' AND inet_server_port() = 5433;
ROLLBACK;
