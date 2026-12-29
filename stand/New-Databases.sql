-- Optional. Only for an administrator on a new, dedicated PostgreSQL 17 setup.
-- Run from psql with -X -h 127.0.0.1 -p 5433 -d postgres -f New-Databases.sql
-- Ensure that no other administrators are provisioning these names concurrently.
-- Never use -1. CREATE DATABASE cannot run inside a transaction.
\set ON_ERROR_STOP on
SET search_path = pg_catalog;
DO $guard$
BEGIN
    IF current_database() <> 'postgres' OR
       host(inet_server_addr()) IS DISTINCT FROM '127.0.0.1' OR
       inet_server_port() IS DISTINCT FROM 5433 OR
       current_setting('server_version_num')::integer NOT BETWEEN 170000 AND 179999 THEN
        RAISE EXCEPTION 'Wrong server, port, database or major version';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_database WHERE datname IN ('strategylab_dev','strategylab_test'))
       OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('strategylab_dev_app','strategylab_test_app')) THEN
        RAISE EXCEPTION 'Existing database or role. Stop and consult the administrator.';
    END IF;
END
$guard$;

-- No application login can connect during setup. Keep the owner distinct.
BEGIN;
CREATE ROLE strategylab_test_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE strategylab_dev_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
COMMIT;
CREATE DATABASE strategylab_test TEMPLATE template0 ENCODING 'UTF8' ALLOW_CONNECTIONS false;
REVOKE ALL ON DATABASE strategylab_test FROM PUBLIC;
GRANT CONNECT, TEMP ON DATABASE strategylab_test TO strategylab_test_app;
ALTER DATABASE strategylab_test ALLOW_CONNECTIONS true;

CREATE DATABASE strategylab_dev TEMPLATE template0 ENCODING 'UTF8' ALLOW_CONNECTIONS false;
REVOKE ALL ON DATABASE strategylab_dev FROM PUBLIC;
GRANT CONNECT ON DATABASE strategylab_dev TO strategylab_dev_app;
ALTER DATABASE strategylab_dev ALLOW_CONNECTIONS true;

\connect strategylab_test
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
\ir Lab/apps/StrategyLab.Web/schema.sql
GRANT USAGE ON SCHEMA public TO strategylab_test_app;
GRANT SELECT, INSERT, UPDATE ON public.search_job TO strategylab_test_app;
GRANT SELECT, INSERT ON public.search_result TO strategylab_test_app;
\connect strategylab_dev
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
\ir Lab/apps/StrategyLab.Web/schema.sql
GRANT USAGE ON SCHEMA public TO strategylab_dev_app;
GRANT SELECT, INSERT, UPDATE ON public.search_job TO strategylab_dev_app;
GRANT SELECT, INSERT ON public.search_result TO strategylab_dev_app;

-- Do not put passwords into this file, the shell history or the connection string.
SET password_encryption = 'scram-sha-256';
\password strategylab_test_app
\password strategylab_dev_app
BEGIN;
ALTER ROLE strategylab_test_app LOGIN;
ALTER ROLE strategylab_dev_app LOGIN;
COMMIT;
\echo SCHEMA_CREATED_CHECK_BOTH_LOGINS
