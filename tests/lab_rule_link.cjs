// Exercise the scripts in a freshly generated validation HTML without a browser or a server.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const html = fs.readFileSync(process.argv[2], "utf8");
const data = JSON.parse(html.split('id="data">')[1].split("</script>")[0]);
const first = data.series[0];
// In memory, give two series the same displayed prefix and the same rule IDs.
// Distinct cycle counts expose stale metrics even if the selected labels look right.
const run = JSON.parse(first.summary);
const id = "BTC-momentum-60";
run.rows.find(row => row.id === id).cycles = 987;
const digest = first.digest.slice(0, -1) + (first.digest.endsWith("0") ? "1" : "0");
data.series.push({...first, digest, summary: JSON.stringify(run)});
const explore = {...run, spec: {mode: "explore"}, rows: run.rows.slice(0, 1)};
data.series.push({...first, digest: "a".repeat(64), summary: JSON.stringify(explore)});

const nodes = new Map();
const get = name => nodes.get(name);
let focus;
function element() {
  return {
    children: [], style: {}, value: "",
    append(...children) { this.children.push(...children); },
    after(button) {
      assert.ok(!nodes.has(button.id), "multiple buttons for the selected rule");
      nodes.set(button.id, button);
    },
    remove() { nodes.delete(this.id); },
    add(option) {
      if (!this.children.length) this.value = option.value;
      this.append(option);
    },
    replaceChildren(...children) { this.children = children; this.value = children[0]?.value; },
    getAttribute(key) { return this[key]; },
    setAttribute(key, value) { this[key] = value; },
    focus() { focus = this.id; },
  };
}
for (const [, name] of html.matchAll(/ id="(\w+)"/g)) nodes.set(name, {...element(), id: name});
for (const name of ["series", "pair", "status"]) get(name).add({value: ""});
for (const [, key] of html.matchAll(/ aria-controls="(\w+)"/g))
  get("sections").append({...element(), "aria-controls": key});
get("data").textContent = JSON.stringify(data);
const context = vm.createContext({
  document: {getElementById: get, createElement: element, createElementNS: element},
  Option: class { constructor(label, value) { this.label = label; this.value = value; } },
});
for (const [, script] of html.matchAll(/<script>([\s\S]*?)<\/script>/g))
  vm.runInContext(script, context);
assert.notEqual(get("main").hidden, true);
const items = vm.runInContext("items", context);
const tab = name => get("sections").children.find(b => b["aria-controls"] === name).onclick();
const select = (name, value) => { get(name).value = value; get(name).onchange(); };
const selection = () => ["compareSeries", "compareRule", "compareTo"].map(name => get(name).value);

context.jumpToRule(items.find(x => x.pack.digest === digest && x.r.id === id));
assert.equal(get("compareSelected").textContent, "Сравнить выбранное правило");
get("compareSelected").onclick();
assert.deepEqual(selection(), [digest, id, "BTC-momentum-45"]);
assert.equal(get("comparison").hidden, false);
assert.equal(get("periods").children.length, 6);
assert.equal(get("compareMetrics").children[8].children[1].textContent, 987);
assert.equal(focus, "compareRule");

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
  assert.equal(focus, "compareTo");
}
context.jumpToRule(items.find(x => x.run.spec.mode === "explore"));
assert.equal(get("compareSelected"), undefined);
