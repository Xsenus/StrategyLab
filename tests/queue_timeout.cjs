// Exercise the real event handlers with a deterministic clock and no network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const app = fs.readFileSync(path.join(__dirname, "../apps/StrategyLab.Web/wwwroot/app.js"), "utf8");

async function test() {
  const elements = new Map(), timers = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      dataset: {}, addEventListener() {},
      getAttribute(k) { return this[k]; },
      setAttribute(k, v) { this[k] = v; },
    });
    return elements.get(id);
  }
  let posts = 0, reads = 0, release, mode = "open";
  const response = (data) => ({ ok: !!data, text: async () => JSON.stringify(data) });
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const env = {
    document: { getElementById: element, querySelectorAll: () => [] },
    location: { hash: "" }, window: { addEventListener() {} },
    requestAnimationFrame() {}, configurePicker() {}, ResizeObserver: class { observe() {} },
    AbortController, setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    async fetch(url) {
      if (url === "/api/state") {
        reads++;
        if (mode === "lost" || mode === "offline") return response(null);
        return response({ queueStopped: mode === "confirmed", test: true, jobs: [], datasets: [] });
      }
      assert.equal(url, "/api/queue/stop");
      posts++;
      if (mode === "lost") return new Promise(resolve => {
        release = () => resolve(response({ queueStopped: true, test: false }));
      });
      return response({ queueStopped: true, test: true });
    },
  };
  let content, filename;
  env.Blob = Blob;
  env.URL = { createObjectURL(blob) { content = blob; return "blob:local"; }, revokeObjectURL() {} };
  env.document.createElement = () => ({ click() { filename = this.download; } });
  vm.runInNewContext(app, env);
  await flush();
  const button = element("queueStop"), start = element("start");
  assert.equal(start.disabled, false);
  mode = "lost";
  const pending = button.onclick();
  await button.onclick();
  assert.equal(posts, 1);
  assert.equal(start.disabled, true);
  const timeout = [...timers].find(([, ms]) => ms === 12000);
  assert.ok(timeout);
  timeout[0]();
  await pending;
  await flush();
  assert.equal(reads, 2);
  assert.equal(button["aria-disabled"], "false");
  assert.equal(start.disabled, true);
  assert.equal(element("queue").dataset.state, "unknown");
  mode = "offline";
  await button.onclick();
  await flush();
  assert.equal(posts, 2);
  assert.equal(element("queue").dataset.state, "unknown");
  assert.equal(element("queueResume").hidden, false);
  assert.equal(element("testFlag").hidden, false);
  mode = "confirmed";
  await button.onclick();
  assert.equal(posts, 2);
  assert.equal(element("queue").dataset.state, "stopped");
  mode = "open";
  await button.onclick();
  release();
  await flush();
  assert.equal(element("queue").dataset.state, "open");
  assert.equal(start.disabled, false);
  assert.equal(element("queueResume").hidden, true);
  assert.equal(timers.size, 1);

  // Both overview and trade downloads must preserve the scope after the dialog opens.
  for (const demo of [true, false]) {
    vm.runInNewContext('csv("BTC-sma-20-trades", [{fee:1.5}], ["fee"], ' + demo + ')', env);
    assert.equal(filename, (demo ? "DEMO-" : "") + "BTC-sma-20-trades.csv");
    assert.equal(await content.text(), demo ? "scope;fee\r\nDEMO;1,5" : "fee\r\n1,5");
    vm.runInNewContext('report={source:"' + (demo ? "DEMO · Test" : "Binance Vision") +
      '"};csv("overview", [], ["symbol"])', env);
    assert.equal(filename, (demo ? "DEMO-" : "") + "overview.csv");
    assert.equal(await content.text(), demo ? "scope;symbol" : "symbol");
  }
}

test().catch(error => { console.error(error); process.exitCode = 1; });
