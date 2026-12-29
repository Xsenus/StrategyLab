// Exercise the application's SQL, without an external connection or an operator credential.
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {PGlite} from "@electric-sql/pglite";

const web = new URL("../../apps/StrategyLab.Web/", import.meta.url);
const read = file => readFileSync(new URL(file, web), "utf8");
const queue = read("Registry.cs"), copy = read("RegistryCopy.cs"), evidence = read("RegistryEvidence.cs");

// A missing or ambiguous production statement must fail this rehearsal.
function literal(source, prefix) {
  const matches = [...source.matchAll(/"""(.*?)"""/gs)].map(m => m[1].trim()).filter(s => s.startsWith(prefix));
  assert.equal(matches.length, 1, "Expected one SQL statement starting with " + prefix);
  return matches[0];
}

const guard = literal(queue, "where id=$1 and lease=$2");
const statement = prefix => literal(queue, prefix).replace("{ActiveLease}", guard);
const enqueue = statement("insert into search_job");
const recover = statement("update search_job set state=case");
const assign = statement("update search_job set state='running'");
const pulse = statement("update search_job set progress=");
const fail = statement("update search_job set state='failed'");
const cancel = statement("update search_job set state='cancelled'");
const insert = statement("insert into search_result");
const finish = statement("update search_job set state='completed'");

function snapshot(temporary, canonical = false) {
  assert.match(copy, /var prefix = drill \? "pg_temp" : "public";/);
  assert.match(copy, /var resultOrder = drill \|\| canonical \? "fingerprint COLLATE \\"C\\"" : "fingerprint";/);
  return literal(copy, "SELECT jsonb_build_object")
    .replaceAll("{prefix}", temporary ? "pg_temp" : "public")
    .replace("{resultOrder}", temporary || canonical ? 'fingerprint COLLATE "C"' : "fingerprint");
}

const verifyTables = read("registry-schema.sql"), schema = read("schema.sql");
const clone = literal(copy, "CREATE TEMP TABLE search_result");
const restore = literal(copy, "INSERT INTO pg_temp.{table}");
const inventory = literal(evidence, "WITH state(doc)").replace(
  "{RegistryCopy.Snapshot(false, canonical: true)}", snapshot(false, true));
const identity = literal(evidence, "SELECT json_build_array(current_setting");
const id = n => "00000000-0000-4000-8000-" + String(n).padStart(12, "0");
const dataset = "d".repeat(64), first = ["a".repeat(64), "b".repeat(64), 1];
const second = ["c".repeat(64), "e".repeat(64), 1];

async function scalar(db, sql, params = []) {
  const {rows, fields} = await db.query(sql, params);
  assert.equal(rows.length, 1);
  assert.equal(fields.length, 1);
  return rows[0][fields[0].name];
}

async function checkSchema(db) {
  await db.exec(schema);
  assert.equal(await scalar(db, verifyTables), "REGISTRY_OK");
  // The peer database and role exist in the embedded catalog, so the joins
  // return rows. The actual identity guard must still reject this engine.
  const access = await scalar(db, read("registry-access.sql"),
    ["strategylab_dev", "strategylab_dev_app", "template1", "pg_monitor", true, false]);
  assert.equal(access, "REGISTRY_IDENTITY");
  const [version, ...oids] = JSON.parse(await scalar(db, identity));
  assert.equal(version, 170005);
  assert.deepEqual(oids, [null, null, null, null]);
  const detected = [];
  for (const [ddl, error] of [
    ["ALTER TABLE public.search_job ADD COLUMN unwanted text", "REGISTRY_COLUMNS"],
    ["DROP INDEX public.search_one_active; CREATE INDEX search_one_active ON public.search_job(state)",
      "REGISTRY_UNIQUENESS"],
  ]) {
    await db.transaction(async tx => {
      await tx.exec(ddl);
      assert.equal(await scalar(tx, verifyTables), error);
      await tx.rollback();
    });
    assert.equal(await scalar(db, verifyTables), "REGISTRY_OK");
    detected.push(error);
  }
  return {serverVersionNum: version, access, detected};
}

const exportRows = db => scalar(db, snapshot(false) + "::text");
const spec = period => JSON.stringify({mode: "explore", symbol: "BTC", family: "sma",
  min: period, max: period, step: 1});

async function claim(db, lease, expected) {
  await db.transaction(async tx => {
    await tx.query(recover);
    const {rows} = await tx.query(assign, [lease]);
    assert.deepEqual(rows.map(r => r.id), expected ? [expected] : []);
  });
}

async function complete(db, job, lease, result) {
  return db.transaction(async tx => {
    await tx.query(insert, result);
    const {affectedRows} = await tx.query(finish, [job, lease, ...result]);
    if (affectedRows === 1) return true;
    assert.equal(affectedRows, 0);
    await tx.rollback(); // Registry.Complete discards the pending insert when the lease check fails.
    return false;
  });
}

// Age the synthetic row, never the SQL clock or its predicates.
async function expire(db, job) {
  const aged = await db.query("UPDATE search_job SET updated_at=clock_timestamp()-interval '1 minute' WHERE id=$1", [job]);
  assert.equal(aged.affectedRows, 1);
}

async function stale(db, job, lease) {
  const before = await exportRows(db);
  assert.equal((await db.query(pulse, [job, lease, 88])).affectedRows, 0);
  assert.equal((await db.query(fail, [job, lease, "ERROR"])).affectedRows, 0);
  assert.equal(await complete(db, job, lease, second), false);
  assert.equal(await exportRows(db), before);
}

async function exerciseQueue(db) {
  const submit = async (job, period) => (await db.query(enqueue, [job, spec(period), dataset])).rows.length;
  assert.equal(await submit(id(1), 20), 1);
  assert.equal(await submit(id(1), 20), 0);
  assert.equal(await submit(id(2), 30), 0); // Only one active job.
  await claim(db, id(11), id(1));
  await claim(db, id(12), null);
  assert.equal((await db.query(pulse, [id(1), id(11), 40])).affectedRows, 1);
  await expire(db, id(1));
  await stale(db, id(1), id(11));
  await claim(db, id(12), id(1));
  await stale(db, id(1), id(11));
  assert.equal(await complete(db, id(1), id(12), first), true);
  assert.equal(await complete(db, id(1), id(12), first), false);
  await stale(db, id(1), id(12));
  assert.equal((await db.query(cancel, [id(1)])).affectedRows, 0);

  assert.equal(await submit(id(2), 30), 1);
  await claim(db, id(21), id(2));
  // A duplicate fingerprint, digest or variant-count conflict cannot complete the second job.
  const before = await exportRows(db);
  for (const conflict of [[first[0], second[1], 1], [second[0], first[1], 1], [first[0], first[1], 2]]) {
    assert.equal(await complete(db, id(2), id(21), conflict), false);
    assert.equal(await exportRows(db), before);
  }
  assert.equal(await complete(db, id(2), id(21), second), true);
  assert.equal(await submit(id(3), 40), 1);
  for (const lease of [31, 32, 33]) {
    await claim(db, id(lease), id(3));
    await expire(db, id(3));
  }
  await claim(db, id(34), null);
  assert.equal(await submit(id(4), 50), 1);
  assert.equal((await db.query(cancel, [id(4)])).affectedRows, 1);
  const archive = JSON.parse(await exportRows(db));
  assert.deepEqual(archive.jobs.map(j => [j.id, j.state, j.attempts, j.lease, j.fingerprint, j.error]), [
    [id(1), "completed", 2, null, first[0], null],
    [id(2), "completed", 1, null, second[0], null],
    [id(3), "failed", 3, null, null, "INTERRUPTED"],
    [id(4), "cancelled", 0, null, null, null],
  ]);
  assert.deepEqual(archive.results.map(r => [r.fingerprint, r.digest, r.variants]), [first, second]);
}

async function readPermanent(db) {
  return db.transaction(async tx => {
    await tx.exec("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY");
    await tx.exec("SET LOCAL TIME ZONE 'UTC'; SET LOCAL row_security = off");
    const original = await exportRows(tx);
    const canonical = await scalar(tx, snapshot(false, true) + "::text");
    const fingerprint = JSON.parse(await scalar(tx, inventory));
    assert.deepEqual(fingerprint, {
      jobs: 4, results: 2, sha256: createHash("sha256").update(canonical).digest("hex"),
    });
    await tx.rollback();
    return {original, fingerprint};
  });
}

async function drill(db, archive) {
  await db.transaction(async tx => {
    await tx.exec("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; SET LOCAL TIME ZONE 'UTC'");
    // Unlike the two ON COMMIT DROP tables, this marker would survive a commit.
    await tx.exec("CREATE TEMP TABLE rollback_marker (n integer)");
    await tx.exec(clone);
    for (const [table, key] of [["search_result", "results"], ["search_job", "jobs"]]) {
      const sql = restore.replaceAll("{table}", table).replace("{key}", key);
      assert.equal((await tx.query(sql, [JSON.stringify(archive)])).affectedRows, archive[key].length);
    }
    const matches = expected => scalar(tx, snapshot(true) + " = $1::jsonb", [JSON.stringify(expected)]);
    assert.equal(await matches(archive), true);
    const changed = structuredClone(archive);
    changed.jobs[0].attempts++;
    assert.equal(await matches(changed), false);
    await tx.rollback();
  });
}

async function checkQueueSnapshot(db, fingerprint) {
  const sql = readFileSync(new URL("../queue_snapshot.sql", import.meta.url), "utf8");
  // The embedded engine has no test login or TCP listener. The full query must
  // return no rows. Exercise the JSON projection separately on synthetic rows.
  const response = await db.exec(sql);
  const selects = response.filter(command => command.fields?.length);
  assert.equal(selects.length, 1);
  assert.deepEqual(selects[0].rows, []);
  const projection = sql.match(/SELECT jsonb_build_object\([\s\S]*?\nFROM pg_database/g);
  assert.equal(projection?.length, 1);
  const row = await scalar(db, projection[0] + " WHERE datname = current_database()");
  assert.equal(typeof row.registry, "string");
  assert.equal(createHash("sha256").update(row.registry, "utf8").digest("hex"), fingerprint.sha256);
}

async function run(db) {
  await db.exec("SET search_path=pg_catalog,public; SET TIME ZONE 'UTC'");
  const metadata = await checkSchema(db);
  await exerciseQueue(db);
  const {original, fingerprint} = await readPermanent(db);
  await checkQueueSnapshot(db, fingerprint);
  const archive = JSON.parse(original);
  await db.exec(schema); // Reapply on populated tables.
  assert.equal(await scalar(db, verifyTables), "REGISTRY_OK");
  assert.deepEqual(await readPermanent(db), {original, fingerprint});
  const orphan = structuredClone(archive);
  orphan.jobs[0].fingerprint = "f".repeat(64);
  await assert.rejects(drill(db, orphan), {code: "23503"});
  await drill(db, archive);
  for (const table of ["search_result", "search_job", "rollback_marker"])
    assert.equal(await scalar(db, "SELECT to_regclass($1) IS NULL", ["pg_temp." + table]), true);
  assert.deepEqual(await readPermanent(db), {original, fingerprint});
  return {status: "PG17_REHEARSAL_VERIFIED", engine: "PGlite", accepted: false, ...metadata,
    schemaApplications: 2, queueSnapshotMatched: true, jobs: fingerprint.jobs, results: fingerprint.results, staleLeaseRejected: true,
    conflictingResultsRejected: true, foreignKeyViolation: "23503", rollbackVerified: true, rowDigestMatched: true};
}

// PGlite has one database. Exercise each database's schema and role grants in isolation.
// The real psql prompts, cluster-level ACLs and logins still need a PostgreSQL 17 stand.
async function checkStandRoles(stage) {
  const script = readFileSync(new URL("../../stand/New-Databases.sql", import.meta.url), "utf8");
  const db = new PGlite("memory://");
  try {
    const guard = script.match(/DO \$guard\$.*?\$guard\$;/s)[0];
    await assert.rejects(db.exec(guard), /Wrong server/);
    await db.exec(script.match(/CREATE ROLE [^;]+;/g).join("\n"));
    const body = script.split("\\connect strategylab_" + stage)[1].split(/\\connect|-- Do not put/)[0];
    await db.exec(body.replace("\\ir Lab/apps/StrategyLab.Web/schema.sql", read("schema.sql")));
    const app = "strategylab_" + stage + "_app";
    const peer = stage === "test" ? "strategylab_dev_app" : "strategylab_test_app";
    const result = await db.query(`SELECT
      has_schema_privilege($1, 'public', 'CREATE') AS ddl,
      has_table_privilege($1, 'public.search_result', 'UPDATE') AS edit,
      has_table_privilege($1, 'public.search_job', 'DELETE') AS remove,
      has_table_privilege($2, 'public.search_job', 'SELECT') AS peer,
      has_table_privilege($1, 'public.search_job', 'UPDATE') AS job,
      has_table_privilege($1, 'public.search_result', 'INSERT') AS publish`, [app, peer]);
    assert.deepEqual(result.rows[0], {ddl: false, edit: false, remove: false, peer: false, job: true, publish: true});
  } finally {
    await db.close();
  }
}

async function rehearse() {
  for (const stage of ["test", "dev"]) await checkStandRoles(stage);
  const db = new PGlite("memory://");
  try {
    return await run(db);
  } finally {
    await db.close();
  }
}

try {
  console.log(JSON.stringify(await rehearse()));
} catch (error) {
  console.error(JSON.stringify({status: "PG17_REHEARSAL_FAILED", accepted: false,
    code: error.code, message: error.message.slice(0, 400)}));
  process.exitCode = 1;
}
