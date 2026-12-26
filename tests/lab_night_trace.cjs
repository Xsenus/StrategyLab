// Check a completed night and a missing job, with or without an earlier result.
const assert = require("node:assert/strict");
const openLab = require("./lab_dom.cjs");

const {data, context, items, document, get, select, tab} = openLab(process.argv[2], data => {
  // A second series has the same day, short prefix, and rule IDs.
  const pack = data.series[0];
  const digest = pack.digest.slice(0, -1) + (pack.digest.endsWith("0") ? "1" : "0");
  const summary = JSON.stringify({...JSON.parse(pack.summary), source: "another synthetic series"});
  data.series.unshift({...pack, digest, summary});
});
const note = JSON.parse(data.morning.receipt);
const last = note.ideas.at(-1);
const target = items.find(x => x.pack.digest === note.job.digest && x.r.id === last.id);
const fields = id => Object.fromEntries(get(id).children.map(pair => pair.children.map(x => x.textContent)));
assert.equal(get("protocol").hidden, true);
let downloaded;
context.download = (name, raw) => { downloaded = raw; };
get("nightSummary").click();
assert.equal(downloaded, target.pack.summary);

// Neither filter allows the requested idea. The direct link must reveal it.
select("ideaArm", "baseline");
select("ideaStatus", "INVESTIGATE");
assert.equal(get("ideaCard").hidden, true);
const row = get("nightRows").children.at(-1);
assert.deepEqual([last.cycles, last.fills], [1, 2]);
assert.match(row.children.at(-2).textContent, /Полные циклы — 1 · Минимум по паспорту — 10/);
row.children.at(-1).click();
assert.equal(document.activeElement.id, "ideaName");
assert.equal(fields("ideaPins")["Серия"], note.job.digest);
assert.equal(fields("ideaPins")["Идентификатор правила"], target.r.proposal.passport.semanticKey);
assert.equal(get("ideaRows").children.at(-1)["aria-pressed"], "true");
get("ideaAction").children[0].click();
get("open").click();
assert.equal(fields("checks")["Полные циклы"], 1);
assert.equal(fields("checks")["Минимум по паспорту"], 10);
assert.equal(fields("hashes")["Протокол проверки 2021–2023"], target.run.protocol);
get("variant").click();
assert.equal(downloaded, target.pack.variants[last.id]);
get("summary").click();
assert.equal(downloaded, target.pack.summary);

// Ordinary tabs remember a manual choice. Only an explicit jump switches it.
select("ideaArm", last.arm);
tab("overview");
tab("ideas");
assert.equal(fields("ideaPins")["Серия"], data.series[0].digest);
tab("overview");
get("selectedIdea").click();
assert.equal(fields("ideaPins")["Серия"], note.job.digest);
assert.equal(get("ideaArm").value, last.arm);

for (const file of process.argv.slice(3)) {
  const {get} = openLab(file);
  assert.equal(get("protocol").hidden, true);
  assert.equal(get("nightSummary"), undefined);
  assert.equal(get("nightResults").hidden, true);
  assert.equal(get("morningTitle").textContent, "Задание не найдено");
}
