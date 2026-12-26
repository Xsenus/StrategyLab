"""Run the embedded catalog query on synthetic PostgreSQL 17 metadata."""

from pathlib import Path
import sqlite3
import unittest


SQL = (Path(__file__).resolve().parents[1] /
       "apps/StrategyLab.Web/registry-schema.sql").read_text(encoding="utf-8")
TABLES = {"public.search_job": 10, "public.search_result": 20}
STAMP = "timestamp with time zone"
COLUMNS = {
    10: [("id", "uuid"), ("spec", "jsonb"), ("dataset", "text"), ("state", "text"),
         ("progress", "integer"), ("attempts", "integer"), ("created_at", STAMP),
         ("updated_at", STAMP), ("lease", "uuid"), ("error", "text"), ("fingerprint", "text")],
    20: [("fingerprint", "text"), ("digest", "text"), ("variants", "integer"), ("created_at", STAMP)],
}
DEFAULTS = {"state": "'queued'::text", "progress": "0", "attempts": "0",
            "created_at": "now()", "updated_at": "now()"}
RULES = {
    10: ["PRIMARY KEY (id)", "FOREIGN KEY (fingerprint) REFERENCES search_result(fingerprint)",
         "CHECK ((length(dataset) = 64))", "CHECK (((progress >= 0) AND (progress <= 100)))",
         "CHECK (((state = 'completed'::text) = (fingerprint IS NOT NULL)))",
         "CHECK ((state = ANY (ARRAY['queued'::text, 'running'::text, 'completed'::text, "
         "'cancelled'::text, 'failed'::text])))"],
    20: ["PRIMARY KEY (fingerprint)", "UNIQUE (digest)", "CHECK ((length(digest) = 64))",
         "CHECK ((length(fingerprint) = 64))", "CHECK (((variants >= 1) AND (variants <= 160)))"],
}
PREDICATE = "(state = ANY (ARRAY['running'::text, 'queued'::text]))"


class RegistrySchema(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        # Represent type OIDs and parsed expressions by their rendered text.
        db.create_function("to_regclass", 1, TABLES.get)
        db.create_function("format_type", 2, lambda name, typmod: name)
        db.create_function("pg_get_expr", 2, lambda expression, relation: expression)
        db.create_function("pg_get_constraintdef", 1, lambda rule: rule)
        db.executescript("""
            ATTACH ':memory:' AS pg_catalog;
            CREATE TABLE pg_catalog.pg_class(oid, relname, relkind, relpersistence);
            CREATE TABLE pg_catalog.pg_attribute(attrelid, attnum, attname, atttypid,
                                                 atttypmod, attnotnull, attisdropped);
            CREATE TABLE pg_catalog.pg_attrdef(adrelid, adnum, adbin);
            CREATE TABLE pg_catalog.pg_constraint(conrelid, oid, contype, confrelid,
                                                  convalidated, condeferrable);
            CREATE TABLE pg_catalog.pg_index(indrelid, indexprs, indpred, indisunique, indnkeyatts,
                                             indisvalid, indisready, indislive, indimmediate);
        """)
        for table, oid in TABLES.items():
            db.execute("INSERT INTO pg_class VALUES (?, ?, 'r', 'p')", (oid, table.split(".")[1]))
            for i, (name, kind) in enumerate(COLUMNS[oid], 1):
                db.execute("INSERT INTO pg_attribute VALUES (?, ?, ?, ?, -1, ?, 0)",
                           (oid, i, name, kind, oid == 20 or i <= 8))
                if name in DEFAULTS:
                    db.execute("INSERT INTO pg_attrdef VALUES (?, ?, ?)", (oid, i, DEFAULTS[name]))
            for rule in RULES[oid]:
                db.execute("INSERT INTO pg_constraint VALUES (?, ?, ?, ?, 1, 0)",
                           (oid, rule, rule[0].lower(), 20 if rule.startswith("FOREIGN") else 0))
        db.executemany("INSERT INTO pg_index VALUES (?, ?, ?, ?, 1, 1, 1, 1, 1)",
                       [(10, None, None, 1), (20, None, None, 1), (20, None, None, 1),
                        (10, "1", PREDICATE, 1), (10, None, None, 0)])

    def check_changes(self, expected, *changes):
        for change in changes:
            with self.subTest(change=change):
                self.db.execute("SAVEPOINT change")
                try:
                    sql, params = (change, ()) if isinstance(change, str) else change
                    self.assertGreater(self.db.execute(sql, params).rowcount, 0)
                    self.assertEqual(self.db.execute(SQL).fetchall(), [(expected,)])
                finally:
                    self.db.execute("ROLLBACK TO change")
                    self.db.execute("RELEASE change")
                self.assertEqual(self.db.execute(SQL).fetchall(), [("REGISTRY_OK",)])

    def test_existing_tables_and_non_unique_indexes(self):
        self.check_changes("REGISTRY_OK", "DELETE FROM pg_index WHERE NOT indisunique",
                           "INSERT INTO pg_attribute VALUES (10, 0, 'sys', 'oid', -1, 1, 0)",
                           "INSERT INTO pg_attribute VALUES (10, 12, 'old', 'text', -1, 0, 1)")
        self.check_changes("REGISTRY_TABLES", "DELETE FROM pg_class WHERE oid=20",
                           "UPDATE pg_class SET relkind='v' WHERE oid=10",
                           "UPDATE pg_class SET relpersistence='u' WHERE oid=20")

    def test_missing_extra_or_changed_columns_and_defaults(self):
        self.check_changes("REGISTRY_COLUMNS",
                           "DELETE FROM pg_attribute WHERE attname='lease'",
                           "INSERT INTO pg_attribute VALUES (10, 12, 'legacy', 'text', -1, 1, 0)",
                           "UPDATE pg_attribute SET attnotnull=0 WHERE attname='progress'",
                           "UPDATE pg_attribute SET atttypid='json' WHERE attname='spec'",
                           "UPDATE pg_attribute SET attisdropped=1 WHERE attname='id'",
                           "UPDATE pg_attrdef SET adbin='1' WHERE adbin='0'",
                           "DELETE FROM pg_attrdef WHERE adrelid=20")

    def test_foreign_key_and_constraints(self):
        self.check_changes("REGISTRY_CONSTRAINTS",
                           "DELETE FROM pg_constraint WHERE contype='u'",
                           "UPDATE pg_constraint SET convalidated=0 WHERE contype='c'",
                           "UPDATE pg_constraint SET condeferrable=1 WHERE contype='p'",
                           "UPDATE pg_constraint SET confrelid=30 WHERE contype='f'",
                           "UPDATE pg_constraint SET oid='CHECK (true)' WHERE oid LIKE '%progress%'",
                           "INSERT INTO pg_constraint SELECT * FROM pg_constraint WHERE contype='f'")

    def test_equivalent_active_predicates_require_manual_review(self):
        # PostgreSQL 17 renders these differently from the expression in schema.sql.
        # Neither variant means that a second active job was actually admitted.
        update = "UPDATE pg_index SET indpred=? WHERE indpred IS NOT NULL"
        swapped = "(state = ANY (ARRAY['queued'::text, 'running'::text]))"
        expanded = "((state = 'running'::text) OR (state = 'queued'::text))"
        self.check_changes("REGISTRY_UNIQUENESS", (update, (swapped,)), (update, (expanded,)))

    def test_equivalent_state_check_requires_manual_review(self):
        update = "UPDATE pg_constraint SET oid=? WHERE conrelid=10 AND oid LIKE 'CHECK ((state = ANY%'"
        swapped = ("CHECK ((state = ANY (ARRAY['running'::text, 'queued'::text, 'completed'::text, "
                   "'cancelled'::text, 'failed'::text])))")
        self.check_changes("REGISTRY_CONSTRAINTS", (update, (swapped,)))

    def test_reordered_columns_keep_their_contract(self):
        # id and spec have no defaults. Swap only their physical positions.
        self.check_changes("REGISTRY_OK",
                           "UPDATE pg_attribute SET attnum=3-attnum WHERE attrelid=10 AND attnum IN (1,2)")

    def test_active_slot_and_other_unique_indexes(self):
        self.check_changes("REGISTRY_UNIQUENESS",
                           "DELETE FROM pg_index WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indisunique=0 WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indpred=NULL WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indpred='running' WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indexprs='2' WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indnkeyatts=2 WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indrelid=20 WHERE indpred IS NOT NULL",
                           "UPDATE pg_index SET indisunique=1 WHERE NOT indisunique",
                           *(f"UPDATE pg_index SET {flag}=0 WHERE indrelid=20"
                             for flag in ("indisvalid", "indisready", "indislive", "indimmediate")))
