-- $1 database, $2 login, $3 other database, $4 other login,
-- $5 require writes to the live queue, $6 require temporary tables for a drill.
-- Each required grant is checked separately. Lists in has_*_privilege mean ANY.
-- Required permissions must work at login. Forbidden ones must not be available
-- even after SET ROLE. No SET ROLE or mutation is performed by this query.
WITH checks AS (
SELECT CASE
    WHEN (current_database() = $1 AND current_user = $2 AND session_user = current_user
        AND host(inet_server_addr()) = '127.0.0.1' AND inet_server_port() = 5433
        AND CAST(current_setting('server_version_num') AS integer) BETWEEN 170000 AND 179999)
        IS NOT TRUE THEN 'REGISTRY_IDENTITY'
    -- PostgreSQL can grant INHERIT without SET. Check effective privileges
    -- both at login and after any permitted change of role.
    WHEN actor.rolsuper OR actor.rolcreatedb OR actor.rolcreaterole OR actor.rolreplication
        OR actor.rolbypassrls
        OR pg_has_role(actor.oid, 'pg_read_server_files', 'USAGE') IS NOT FALSE
        OR pg_has_role(actor.oid, 'pg_write_server_files', 'USAGE') IS NOT FALSE
        OR pg_has_role(actor.oid, 'pg_execute_server_program', 'USAGE') IS NOT FALSE
        THEN 'REGISTRY_ROLE'
    WHEN (has_database_privilege(current_database(), 'CONNECT')
        AND NOT has_database_privilege(actor.oid, peer.oid, 'CONNECT')
        AND NOT has_database_privilege(other_login.oid, current_database(), 'CONNECT')
        AND NOT pg_has_role(other_login.oid, 'SET')
        AND NOT pg_has_role(other_login.oid, current_user, 'SET')) IS NOT TRUE
        THEN 'REGISTRY_ISOLATION'
    WHEN (has_schema_privilege('public', 'USAGE')
        AND NOT has_schema_privilege(actor.oid, 'public', 'CREATE, USAGE WITH GRANT OPTION')
        AND NOT has_database_privilege(actor.oid, current_database(), 'CREATE, CONNECT WITH GRANT OPTION')
        AND to_regclass('search_job') = to_regclass('public.search_job')
        AND to_regclass('search_result') = to_regclass('public.search_result')) IS NOT TRUE
        THEN 'REGISTRY_SCHEMA_ACCESS'
    WHEN (has_table_privilege('public.search_job', 'SELECT')
        AND (NOT $5 OR (has_table_privilege('public.search_job', 'INSERT')
            AND has_table_privilege('public.search_job', 'UPDATE')))
        AND NOT has_table_privilege(actor.oid, 'public.search_job', 'DELETE, TRUNCATE, TRIGGER, MAINTAIN')
        AND NOT has_any_column_privilege(actor.oid, 'public.search_job',
            'REFERENCES, SELECT WITH GRANT OPTION, INSERT WITH GRANT OPTION, UPDATE WITH GRANT OPTION')) IS NOT TRUE
        THEN 'REGISTRY_JOB_ACCESS'
    WHEN (has_table_privilege('public.search_result', 'SELECT')
        AND (NOT $5 OR has_table_privilege('public.search_result', 'INSERT'))
        AND NOT has_table_privilege(actor.oid, 'public.search_result', 'DELETE, TRUNCATE, TRIGGER, MAINTAIN')
        AND NOT has_any_column_privilege(actor.oid, 'public.search_result',
            'UPDATE, REFERENCES, SELECT WITH GRANT OPTION, INSERT WITH GRANT OPTION')) IS NOT TRUE
        THEN 'REGISTRY_RESULT_ACCESS'
    -- SELECT alone can silently omit jobs and even entire linked results.
    -- Check the effective login, including the read-only export path.
    WHEN row_security_active(to_regclass('public.search_job')) IS NOT FALSE
        OR row_security_active(to_regclass('public.search_result')) IS NOT FALSE
        THEN 'REGISTRY_ROW_VISIBILITY'
    WHEN $6 AND has_database_privilege(current_database(), 'TEMP') IS NOT TRUE
        THEN 'REGISTRY_DRILL_ACCESS'
    ELSE 'REGISTRY_OK'
END AS status
FROM pg_catalog.pg_database peer
JOIN pg_catalog.pg_roles other_login ON other_login.rolname = $4
JOIN pg_catalog.pg_roles actor ON actor.rolname = current_user OR pg_has_role(actor.oid, 'SET')
WHERE peer.datname = $3
)
SELECT status FROM checks ORDER BY (status = 'REGISTRY_OK'), status LIMIT 1
