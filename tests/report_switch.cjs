// Run the real Web scripts with the archived pre-decimal report. No server.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const zlib = require("node:zlib");
const files = JSON.parse(zlib.gunzipSync(fs.readFileSync(
  path.join(__dirname, "fixtures/legacy-research-dd7fdec.json.gz"),
)));
const old = JSON.parse(files["state.json"]).jobs[0];
const folder = "search/" + old.digest + "/";
const summary = JSON.parse(files[folder + "summary.json"]);
const newer = { ...old, id: "8aababba-1111-2222-3333-444444444444", dataset: "b".repeat(64) };
const other = {
  ...summary, source: "DEMO · Синтетические свечи", dataset: newer.dataset,
  spec: Object.fromEntries(Object.entries(old.spec).reverse()),
};
const state = {
  test: true, queueStopped: false, jobs: [old, newer],
  datasets: [{ id: newer.dataset, ready: true, demo: true, mode: "explore", quality: {} }],
};
const elements = new Map(), timers = new Map(), requests = [], downloads = [];
const flush = () => new Promise(resolve => setImmediate(resolve));
const reply = (data, ok = true) => ({ ok, status: ok ? 200 : 503, text: async () => JSON.stringify(data) });
let nextSummary, nextVariant, nextState;
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, dataset: {}, innerHTML: "", clientWidth: 600, clientHeight: 300,
    style: {}, offsetWidth: 120,
    get innerText() { return this.innerHTML.replace(/<[^>]+>/g, " "); },
    remove() { elements.delete(id); },
    addEventListener() {}, focus() { context.document.activeElement = this; },
    getAttribute(k) { return this[k]; }, setAttribute(k, value) { this[k] = value; },
    showModal() { this.open = true; }, close() { this.open = false; },
    querySelector(selector) {
      if (selector.startsWith("a[")) return this.innerHTML.includes('href="/api/jobs/');
      return element(selector);
    },
    querySelectorAll(selector) {
      if (id === "ranges" && selector === "button")
        return [...this.innerHTML.matchAll(/data-year="(\d*)"/g)].map(([, year]) => {
          const button = element("year-" + year);
          button.dataset.year = year;
          return button;
        });
      if (selector !== "[data-open]") return [];
      return [...this.innerHTML.matchAll(/data-open="(\d+)"/g)].map(([, i]) => {
        const button = element("open-" + i);
        button.dataset.open = i;
        return button;
      });
    },
  });
  return elements.get(id);
}
element("form").elements = { family: element("picker") };
const context = vm.createContext({
  document: {
    getElementById: element, querySelectorAll: () => [],
    createElement: () => ({ click() { downloads.push(this.download); } }),
  },
  location: { hash: "" }, window: { addEventListener() {} },
  requestAnimationFrame() {}, ResizeObserver: class { observe() {} },
  AbortController, Blob, URL: { createObjectURL: () => "blob:local", revokeObjectURL() {} },
  setTimeout(fn, ms) { timers.set(fn, ms); return fn; }, clearTimeout(fn) { timers.delete(fn); },
  async fetch(url, { signal }) {
    if (url === "/api/state") {
      const once = nextState;
      nextState = null;
      return once || reply(state);
    }
    const [, , , id, , variant] = url.split("/");
    if (variant) {
      const once = nextVariant;
      nextVariant = null;
      return once || reply(JSON.parse(files[folder + variant + ".json"]));
    }
    requests.push({ id, signal });
    const once = nextSummary;
    nextSummary = null;
    return once || reply(id === old.id ? summary : other);
  },
});
const run = source => vm.runInContext(source, context);
function open(i) {
  context.location.hash = "#runs";
  context.navigate();
  return element("open-" + i).onclick();
}
function cleared() {
  assert.equal(element("empty").hidden, false);
  assert.equal(element("results").hidden, true);
  assert.equal(element("export").hidden, true);
  assert.equal(element("export").disabled, true);
  assert.equal(element("point").textContent, "");
  assert.equal(run("!run && !report && !detail && !selected && !visible.length"), true);
  for (const name of ["plot", "legend", "focus", "rows", "study"])
    assert.equal(element(name).innerHTML, "");
  const before = downloads.length;
  element("export").onclick();
  assert.equal(downloads.length, before);
}

async function checkChartCursor() {
  const plot = element("plot"), point = element("point");
  const right = () => plot.onkeydown({ key: "ArrowRight", preventDefault() {} });
  right();
  assert.match(point.textContent, /02\.01\.2020/);

  // Resizing the same data preserves the point and the next arrow's origin.
  const before = point.textContent, left = element(".tip").style.left;
  plot.clientWidth = 320;
  run("draw()");
  assert.equal(point.textContent, before);
  assert.notEqual(element(".tip").style.left, left);
  right();
  assert.match(point.textContent, /03\.01\.2020/);

  // A new time range, a different row, and an empty filter each invalidate it.
  element("year-2020").onclick();
  assert.equal(point.textContent, "");
  right();
  assert.match(point.textContent, /02\.01\.2020/);
  const pending = run("select(visible[1])");
  assert.equal(point.textContent, "");
  await pending;
  right();
  assert.match(point.textContent, /02\.01\.2020/);
  element("scope").value = "baseline";
  element("status").value = "INSUFFICIENT";
  element("status").onchange();
  assert.equal(element("count").textContent, 0);
  assert.equal(point.textContent, "");
  element("clear").onclick();
  await flush();
  right();
  assert.match(point.textContent, /02\.01\.2020/);
}

async function test() {
  // Execute the deferred scripts in the same order as the actual panel.
  const web = path.join(__dirname, "../apps/StrategyLab.Web/wwwroot");
  const html = fs.readFileSync(path.join(web, "index.html"), "utf8");
  const scripts = Array.from(html.matchAll(/<script defer src="([a-z-]+\.js)"><\/script>/g), m => m[1]);
  assert.deepEqual(scripts, ["study.js", "validation-command.js", "app.js"]);
  for (const file of scripts) run(fs.readFileSync(path.join(web, file), "utf8"));
  const command = context.validationCommand(newer.dataset, old.digest, "BTC-sma-20");
  assert.ok(command.includes("--dataset " + newer.dataset + " --sha256 " + old.digest));
  assert.ok(command.includes("--rule BTC-sma-20 --output $page"));
  assert.equal(context.validationCommand(newer.dataset, old.digest, "BTC-sma-20 --extra"), null);
  await flush();
  assert.equal(run("run.id"), old.id);
  assert.equal(run("detail.id === selected.id"), true);
  assert.equal(element("demoScope").hidden, true);
  assert.match(element("plot").innerHTML, /<svg/);
  element("export").onclick();
  assert.equal(downloads.at(-1), "StrategyLab-" + old.id.slice(0, 8) + ".csv");
  await checkChartCursor();

  // Old chart request is still in flight as a different report fails to open.
  let release;
  nextVariant = new Promise(resolve => { release = resolve; });
  const late = run("select(visible[1])");
  const variant = run("selected.id");
  nextSummary = reply({}, false);
  const loading = open(1);
  cleared();
  assert.equal(context.document.activeElement, element("title"));
  await loading;
  release(reply(JSON.parse(files[folder + variant + ".json"])));
  await late;
  cleared();
  assert.match(element("empty").innerHTML, /Отчёт недоступен.*8aababba/);
  const count = requests.length;
  await context.poll();
  assert.equal(requests.length, count);
  cleared();

  // A retry must keep the chosen run, not the latest run in /api/state.
  nextVariant = reply({ id: "wrong" });
  await element("retryReport").onclick();
  await flush();
  assert.equal(requests.at(-1).id, newer.id);
  assert.equal(element("demoScope").hidden, false);
  assert.match(element("plot").innerHTML, /Повторить/);
  await element("again").onclick();
  assert.equal(run("detail.id === selected.id"), true);
  element("export").onclick();
  assert.equal(downloads.at(-1), "DEMO-StrategyLab-8aababba.csv");
  // A research report must discard any replay controls left by validation.
  element("validationReplay");
  element("details").onclick();
  assert.equal(element("modal").open, true);
  assert.equal(elements.has("validationReplay"), false);

  // An unavailable auto-open after successful completion cannot retain a
  // previous report's trade dialog or its download links.
  state.jobs[0] = { ...old, state: "running", progress: 60 };
  await context.poll();
  state.jobs[0] = old;
  nextSummary = reply({}, false);
  await context.poll();
  await flush();
  assert.equal(element("modal").open, false);
  assert.equal(element("content").innerHTML, "");
  cleared();

  for (const bad of [{ dataset: old.dataset }, { spec: { ...other.spec, day: "2023-01-01" } },
                     { rows: other.rows.slice(1) }]) {
    nextSummary = reply({ ...other, ...bad });
    await open(1);
    cleared();
  }

  // A stalled body times out even after headers. Its eventual success cannot
  // replace another report or change a subsequent navigation.
  nextSummary = { ok: true, text: () => new Promise(resolve => { release = resolve; }) };
  const stalled = open(1);
  await flush();
  const [deadline] = [...timers].find(([, ms]) => ms === 30000);
  deadline();
  await stalled;
  assert.equal(requests.at(-1).signal.aborted, true);
  cleared();
  await open(0);
  release(JSON.stringify(other));
  await flush();
  assert.equal(run("run.id"), old.id);

  nextSummary = new Promise(resolve => { release = resolve; });
  const slow = open(0);
  await open(1);
  await flush();
  context.location.hash = "#data";
  context.navigate();
  release(reply({}, false));
  await slow;
  assert.equal(context.location.hash, "#data");
  assert.equal(run("run.id"), newer.id);
  assert.equal(element("results").hidden, false);

  // A pending state poll predates the explicit history choice.
  state.jobs[0] = { ...old, state: "running", progress: 81 };
  await context.poll();
  state.jobs[0] = old;
  nextState = new Promise(resolve => { release = resolve; });
  const polling = context.poll();
  await open(1);
  release(reply(state));
  await polling;
  await flush();
  assert.equal(run("run.id"), newer.id);
  assert.ok(element("notice").textContent.includes(old.id.slice(0, 8)));
  assert.ok(element("period").innerHTML.includes(newer.id.slice(0, 8)));
}

// The clock is simulated. An unresolved promise alone cannot keep Node alive.
process.exitCode = 1;
test().then(() => { process.exitCode = 0; }, error => console.error(error));
