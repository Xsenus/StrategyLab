-- PostgreSQL 17, search_path=pg_catalog,public. Compare catalog entries only.
-- Keep these definitions in step with schema.sql. Constraint names are immaterial.
WITH tables AS (
    SELECT oid, relname FROM pg_catalog.pg_class
    WHERE oid IN (to_regclass('public.search_job'), to_regclass('public.search_result'))
      AND relkind = 'r' AND relpersistence = 'p'
), required_fields(relation, field, kind, mandatory, initial) AS (
    VALUES
        ('search_job', 'id', 'uuid', true, ''),
        ('search_job', 'spec', 'jsonb', true, ''),
        ('search_job', 'dataset', 'text', true, ''),
        ('search_job', 'state', 'text', true, '''queued''::text'),
        ('search_job', 'progress', 'integer', true, '0'),
        ('search_job', 'attempts', 'integer', true, '0'),
        ('search_job', 'created_at', 'timestamp with time zone', true, 'now()'),
        ('search_job', 'updated_at', 'timestamp with time zone', true, 'now()'),
        ('search_job', 'lease', 'uuid', false, ''),
        ('search_job', 'error', 'text', false, ''),
        ('search_job', 'fingerprint', 'text', false, ''),
        ('search_result', 'fingerprint', 'text', true, ''),
        ('search_result', 'digest', 'text', true, ''),
        ('search_result', 'variants', 'integer', true, ''),
        ('search_result', 'created_at', 'timestamp with time zone', true, 'now()')
), fields AS (
    SELECT t.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
           coalesce(pg_get_expr(d.adbin, d.adrelid), '')
    FROM tables t
    JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid
    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
    WHERE a.attnum > 0 AND NOT a.attisdropped
), required_rules(relation, definition) AS (
    VALUES
        ('search_job', 'PRIMARY KEY (id)'),
        ('search_job', 'FOREIGN KEY (fingerprint) REFERENCES search_result(fingerprint)'),
        ('search_job', 'CHECK ((length(dataset) = 64))'),
        ('search_job', 'CHECK (((progress >= 0) AND (progress <= 100)))'),
        ('search_job', 'CHECK (((state = ''completed''::text) = (fingerprint IS NOT NULL)))'),
        ('search_job', 'CHECK ((state = ANY (ARRAY[''queued''::text, ''running''::text, ''completed''::text, ''cancelled''::text, ''failed''::text])))'),
        ('search_result', 'PRIMARY KEY (fingerprint)'),
        ('search_result', 'UNIQUE (digest)'),
        ('search_result', 'CHECK ((length(digest) = 64))'),
        ('search_result', 'CHECK ((length(fingerprint) = 64))'),
        ('search_result', 'CHECK (((variants >= 1) AND (variants <= 160)))')
), rules AS (
    SELECT t.relname, CASE WHEN c.convalidated AND NOT c.condeferrable
        AND (c.contype <> 'f' OR c.confrelid = to_regclass('public.search_result'))
        THEN pg_get_constraintdef(c.oid) END
    FROM tables t JOIN pg_catalog.pg_constraint c ON c.conrelid = t.oid
), unique_indexes AS (
    SELECT i.* FROM tables t JOIN pg_catalog.pg_index i ON i.indrelid = t.oid
    WHERE i.indisunique
)
SELECT CASE
    WHEN (SELECT count(*) FROM tables) <> 2 THEN 'REGISTRY_TABLES'
    WHEN (SELECT count(*) FROM fields) <> (SELECT count(*) FROM required_fields)
        OR EXISTS (SELECT * FROM required_fields EXCEPT SELECT * FROM fields)
        THEN 'REGISTRY_COLUMNS'
    WHEN (SELECT count(*) FROM rules) <> (SELECT count(*) FROM required_rules)
        OR EXISTS (SELECT * FROM required_rules EXCEPT SELECT * FROM rules)
        THEN 'REGISTRY_CONSTRAINTS'
    -- Two primary keys, the digest and the single active slot. Extra unique
    -- indexes can reject otherwise valid jobs. Ordinary lookup indexes may vary.
    WHEN (SELECT count(*) FROM unique_indexes) <> 4
        OR EXISTS (SELECT 1 FROM unique_indexes
                   WHERE NOT (indisvalid AND indisready AND indislive AND indimmediate))
        OR NOT EXISTS (
            SELECT 1 FROM unique_indexes
            WHERE indrelid = to_regclass('public.search_job') AND indnkeyatts = 1
              AND pg_get_expr(indexprs, indrelid) = '1'
              AND pg_get_expr(indpred, indrelid) = '(state = ANY (ARRAY[''running''::text, ''queued''::text]))'
        ) THEN 'REGISTRY_UNIQUENESS'
    ELSE 'REGISTRY_OK'
END
