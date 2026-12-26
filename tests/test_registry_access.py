"""Run the production permission predicates on synthetic grants, without a DB server."""

import os
from pathlib import Path
import sqlite3
import subprocess
import unittest


WEB = Path(__file__).resolve().parents[1] / "apps/StrategyLab.Web"
DLL = WEB / "bin/Release/net10.0/StrategyLab.Web.dll"
# PostgreSQL name expressions have no SQLite equivalent. All policy conditions
# and privilege lists come from the very same SQL file embedded in the host.
SQL = (WEB / "registry-access.sql").read_text(encoding="utf-8").replace(
    "current_user", "effective_name()").replace("session_user", "login_name()")
DB, LOGIN = "strategylab_test", "strategylab_test_app"
PEER, OTHER = "strategylab_dev", "strategylab_dev_app"
JOB, RESULT = "public.search_job", "public.search_result"


class RegistryPermissions(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            ATTACH ':memory:' AS pg_catalog;
            CREATE TABLE pg_catalog.pg_database(oid, datname);
            CREATE TABLE pg_catalog.pg_roles(oid, rolname, rolsuper, rolcreatedb,
                                            rolcreaterole, rolreplication, rolbypassrls);
        """)
        db.execute("INSERT INTO pg_catalog.pg_database VALUES (10, ?)", (PEER,))
        db.executemany("INSERT INTO pg_catalog.pg_roles VALUES (?, ?, 0, 0, 0, 0, 0)",
                       [(1, LOGIN), (2, OTHER), (3, "extra")])
        self.login, self.version, self.server = LOGIN, "170012", "127.0.0.1"
        self.resolved = {"search_job": JOB, "search_result": RESULT}
        self.row_security = {JOB: False, RESULT: False}
        self.switch = set()
        self.grants = {
            (1, DB): {"CONNECT", "TEMP"}, (1, "public"): {"USAGE"},
            (1, JOB): {"SELECT", "INSERT", "UPDATE"}, (1, RESULT): {"SELECT", "INSERT"},
        }
        self.columns = {}
        db.create_function("effective_name", 0, lambda: LOGIN)
        db.create_function("login_name", 0, lambda: self.login)
        db.create_function("current_database", 0, lambda: DB)
        db.create_function("inet_server_addr", 0, lambda: self.server)
        db.create_function("host", 1, lambda addr: addr)
        db.create_function("inet_server_port", 0, lambda: 5433)
        db.create_function("current_setting", 1, lambda _: self.version)
        db.create_function("to_regclass", 1, lambda t: self.resolved.get(t, t))
        db.create_function("row_security_active", 1, self.row_security.get)
        db.create_function("pg_has_role", -1, lambda *args: args in self.switch)
        for obj in ("database", "table", "schema"):
            db.create_function("has_" + obj + "_privilege", -1, self.has)
        db.create_function("has_any_column_privilege", -1,
                           lambda *args: self.has(*args, columns=True))

    def has(self, *args, columns=False):
        role, obj, privileges = args if len(args) == 3 else (1, *args)
        grants = self.grants.get((role, obj), set())
        if columns:
            grants = grants | self.columns.get((role, obj), set())
        return any(item.strip() in grants for item in privileges.split(","))

    def verdict(self, writes=True, temp=True):
        row = self.db.execute(SQL, dict(zip("123456", (DB, LOGIN, PEER, OTHER, writes, temp)))).fetchone()
        return row[0] if row else None

    def test_backup_does_not_need_writes_and_only_drill_needs_temp(self):
        self.assertEqual(self.verdict(), "REGISTRY_OK")
        self.grants[1, DB].remove("TEMP")
        self.assertEqual(self.verdict(), "REGISTRY_DRILL_ACCESS")
        self.assertEqual(self.verdict(temp=False), "REGISTRY_OK")
        self.grants[1, JOB] = self.grants[1, RESULT] = {"SELECT"}
        self.assertEqual(self.verdict(writes=False, temp=False), "REGISTRY_OK")

    def test_select_grants_cannot_certify_complete_visibility_under_row_policies(self):
        for table in (JOB, RESULT):
            for active in (True, None):
                self.row_security[table] = active
                for writes, temp in ((True, False), (False, True), (False, False)):
                    with self.subTest(table=table, active=active, writes=writes, temp=temp):
                        self.assertEqual(self.verdict(writes, temp), "REGISTRY_ROW_VISIBILITY")
            self.row_security[table] = False
        self.assertEqual(self.verdict(), "REGISTRY_OK")

    def test_individual_grants_are_required(self):
        for table, code in ((JOB, "REGISTRY_JOB_ACCESS"), (RESULT, "REGISTRY_RESULT_ACCESS")):
            for grant in sorted(self.grants[1, table]):
                with self.subTest(table=table, grant=grant):
                    self.grants[1, table].remove(grant)
                    self.assertEqual(self.verdict(), code)
                    if grant == "SELECT":
                        self.assertEqual(self.verdict(writes=False), code)
                    self.grants[1, table].add(grant)

    def test_direct_and_switchable_excess_privileges(self):
        self.switch.add((3, "SET"))
        for role in (1, 3):
            for table, code in ((JOB, "REGISTRY_JOB_ACCESS"), (RESULT, "REGISTRY_RESULT_ACCESS")):
                for grant in ("DELETE", "TRUNCATE", "TRIGGER", "MAINTAIN"):
                    self.grants.setdefault((role, table), set()).add(grant)
                    self.assertEqual(self.verdict(), code)
                    self.grants[role, table].remove(grant)
                for grant in ("REFERENCES", "SELECT WITH GRANT OPTION", "INSERT WITH GRANT OPTION",
                              "UPDATE" if table == RESULT else "UPDATE WITH GRANT OPTION"):
                    self.columns[role, table] = {grant}
                    self.assertEqual(self.verdict(), code)
                    self.assertEqual(self.verdict(writes=False), code)
                    self.columns.clear()
        self.assertEqual(self.verdict(), "REGISTRY_OK")

    def test_server_privileges_inherited_without_permission_to_switch(self):
        for name in ("pg_read_server_files", "pg_write_server_files", "pg_execute_server_program"):
            for role in (1, 3):
                with self.subTest(actor=role, inherited=name):
                    self.switch = {(role, name, "USAGE")}
                    if role != 1:
                        self.assertEqual(self.verdict(), "REGISTRY_OK")
                        self.switch.add((role, "SET"))
                    for writes, temp in ((True, False), (False, True), (False, False)):
                        self.assertEqual(self.verdict(writes, temp), "REGISTRY_ROLE")

    def test_isolation_and_admin_membership(self):
        for role, database in ((1, 10), (2, DB)):
            self.grants[role, database] = {"CONNECT"}
            self.assertEqual(self.verdict(), "REGISTRY_ISOLATION")
            del self.grants[role, database]
        for membership in ((2, "SET"), (2, LOGIN, "SET")):
            self.switch = {membership}
            self.assertEqual(self.verdict(), "REGISTRY_ISOLATION")
        self.switch.clear()
        self.db.execute("UPDATE pg_catalog.pg_roles SET rolcreatedb=1 WHERE oid=3")
        self.assertEqual(self.verdict(), "REGISTRY_OK")
        self.switch.add((3, "SET"))
        self.assertEqual(self.verdict(), "REGISTRY_ROLE")
        self.db.execute("DELETE FROM pg_catalog.pg_database")
        self.assertIsNone(self.verdict())

    def test_identity_schema_and_missing_objects(self):
        for field, value in (("login", OTHER), ("version", "180000"), ("server", None)):
            saved = getattr(self, field)
            setattr(self, field, value)
            self.assertEqual(self.verdict(), "REGISTRY_IDENTITY")
            setattr(self, field, saved)
        for obj in (DB, "public"):
            self.grants[1, obj].add("CREATE")
            self.assertEqual(self.verdict(), "REGISTRY_SCHEMA_ACCESS")
            self.grants[1, obj].remove("CREATE")
        for value in (None, "other.search_result"):
            self.resolved["search_result"] = value
            self.assertEqual(self.verdict(), "REGISTRY_SCHEMA_ACCESS")

    def test_host_refuses_incomplete_or_mixed_diagnostic_before_connecting(self):
        for database, password, extra in (("", "test-only", []), ("invalid", "test-only", []),
                                          (DB, "", []), (DB, "test-only", ["--nightly"]),
                                          (DB, "test-only", ["--registry-copy", "drill"])):
            env = dict(os.environ, STRATEGYLAB_DATABASE=database, STRATEGYLAB_PASSWORD=password)
            run = subprocess.run(["dotnet", str(DLL), "--check-registry", *extra],
                                 input=b"", capture_output=True, timeout=10, env=env)
            self.assertEqual((run.returncode, run.stdout, run.stderr.strip()),
                             (2, b"", b"REGISTRY_CHECK_CONFIGURATION"))
