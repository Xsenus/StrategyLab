// Exercise the scripts in a freshly generated validation HTML without a browser or a server.
const assert = require("node:assert/strict");
const openLab = require("./lab_dom.cjs");

const id = "BTC-momentum-60";
let digest;
const {data, get, context, document, items, tab, select} = openLab(process.argv[2], data => {
  const first = data.series[0];
  // In memory, give two series the same displayed prefix and the same rule IDs.
  // Distinct cycle counts expose stale metrics even if the selected labels look right.
  const run = JSON.parse(first.summary);
  run.rows.find(row => row.id === id).cycles = 987;
  digest = first.digest.slice(0, -1) + (first.digest.endsWith("0") ? "1" : "0");
  data.series.push({...first, digest, summary: JSON.stringify(run)});
  const explore = {...run, spec: {mode: "explore"}, rows: run.rows.slice(0, 1)};
  data.series.push({...first, digest: "a".repeat(64), summary: JSON.stringify(explore)});
});
const first = data.series[0];
const selection = () => ["compareSeries", "compareRule", "compareTo"].map(name => get(name).value);

context.jumpToRule(items.find(x => x.pack.digest === digest && x.r.id === id));
assert.equal(get("compareSelected").textContent, "Сравнить выбранное правило");
get("compareSelected").onclick();
assert.deepEqual(selection(), [digest, id, "BTC-momentum-45"]);
assert.equal(get("comparison").hidden, false);
assert.equal(get("periods").children.length, 6);
assert.equal(get("compareMetrics").children[8].children[1].textContent, 987);
assert.equal(document.activeElement.id, "compareRule");

select("compareTo", "BTC-sma-100");
tab("overview");
get("compareSelected").onclick();
assert.deepEqual(selection(), [digest, id, "BTC-sma-100"]);
select("compareSeries", first.digest);
select("compareRule", "ETH-sma-20");
select("compareTo", "ETH-sma-25");
tab("overview");
tab("comparison");
assert.deepEqual(selection(), [first.digest, "ETH-sma-20", "ETH-sma-25"]);

for (const peer of ["BTC-sma-38", "BTC-sma-63"]) {
  context.jumpToRule(items.find(x => x.pack.digest === digest && x.r.id === peer));
  get("compareSelected").onclick();
  assert.deepEqual(selection(), [digest, "BTC-sma-50", peer]);
  assert.equal(document.activeElement.id, "compareTo");
}
context.jumpToRule(items.find(x => x.run.spec.mode === "explore"));
assert.equal(get("compareSelected"), undefined);
