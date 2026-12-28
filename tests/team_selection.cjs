// The displayed explanation is derived strictly from recorded training summaries.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(
  path.join(__dirname, "../apps/StrategyLab.Web/wwwroot/team.js"),
  "utf8",
);
const scope = {
  document: { getElementById: () => ({}), querySelectorAll: () => [] },
  location: { hash: "" },
  addEventListener() {},
  ResizeObserver: class {
    observe() {}
  },
  clearTimeout() {},
  fetch: () => new Promise(() => {}),
};
vm.runInNewContext(source, scope);
const sample = {
  counts: { BTC: { passed: 0, robust: 1 }, ETH: { passed: 0, robust: 1 } },
  trials: {
    BTC: [[[], false, 0, 2, 2.1, 0.3]],
    ETH: [
      [[], false, 0, 6, 2.4, 0.5],
      [[], false, 0, 20, 0.2, -0.4],
    ],
  },
};
const explain = () => scope.explainSelection(sample);
assert.match(explain(), /отбора — 6,/u);
sample.trials.ETH[0][3] = 12;
assert.doesNotMatch(explain(), /слишком мало/u);
sample.trials.ETH[0][5] = 0; // A tiny positive value may have been rounded away.
assert.doesNotMatch(explain(), /слишком мало/u);
sample.counts.BTC.passed = 1;
assert.match(explain(), /Распределение/u);
sample.counts = { BTC: { passed: 0, robust: 0 } };
sample.trials = { BTC: [] };
assert.match(explain(), /ни одно правило/u);
