// The selectors and money calculations are the same functions as on the dashboard.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const scope = {
  document: { getElementById: () => ({}), querySelectorAll: () => [] },
  location: { hash: "" },
  addEventListener() {},
  clearTimeout() {},
  fetch: () => new Promise(() => {}),
};
const source = fs.readFileSync(
  path.join(__dirname, "../apps/StrategyLab.Web/wwwroot/forward.js"),
  "utf8",
);
vm.runInNewContext(source, scope);

function row(blocked, costsPct, score, netPct, drawdownPct) {
  return {
    blocked,
    train: { score },
    test: { costsPct, netPct, drawdownPct, stressPct: netPct - costsPct },
  };
}
const records = Object.entries({
  SOL: row(["confidence", "test_stress"], 1.2, 5, 1, 4),
  BTC: row([], 0.8, 50, 8, 2),
  ETH: row(["confidence"], 0.8, 1, 2, 1),
});
const select = (q, filter, reason, sort = "name") =>
  scope.candidates(records, q, filter, reason, sort).map(([a]) => a);
assert.deepEqual(select(" btcUSDT ", "ok", ""), ["BTC"]);
assert.deepEqual(select("", "blocked", "confidence"), ["ETH", "SOL"]);
assert.deepEqual(select("", "stress", "confidence"), ["ETH"]);
assert.deepEqual(select("", "ok", "confidence"), []);
assert.deepEqual(select("", "up", "test_stress"), ["SOL"]);
assert.deepEqual(select("", "all", "", "costsPct"), ["SOL", "BTC", "ETH"]);
assert.deepEqual(select("", "all", "", "drawdownPct"), ["ETH", "BTC", "SOL"]);
assert.deepEqual(select("", "all", "", "score"), ["BTC", "SOL", "ETH"]);
assert.equal(records[0][0], "SOL");
assert.match(scope.decision(records[0][1]), /подтверждения.*стрессе/u);

// Schedule boundaries are UTC even when the browser runs in another timezone.
const midnight = Date.parse("2027-01-02T00:00Z") / 1000;
const days = scope.paperDays({
  daily: [
    { day: "2027-01-01", equity: 10030 },
    { day: "2027-01-02", equity: 10027 },
    { day: "2027-01-03", equity: 10027 },
  ],
  fills: [
    { time: midnight - 43200, capital: 2000, costs: 0.001, pnl: 30 },
    { time: midnight, capital: 2006, costs: 0.002, pnl: -5 },
    { time: midnight, capital: 2006, costs: 0.001, pnl: 2 },
  ],
});
assert.equal(days[0].costs, 2);
assert.equal(days[1].trades, 2);
assert.ok(Math.abs(days[1].costs - 6.018) < 1e-12);
assert.equal(days[1].pnl, -3); // Already net of fees.
assert.equal(days[1].equity, 10027);
assert.equal(days[2].trades, 0);
assert.equal(days[2].costs, 0);
assert.equal(scope.paperDays({ daily: [], fills: [] }).length, 0);

// A carried review has a decision-day report, but no new snapshot for ETH.
scope.document.createElement = (tag) => ({
  tag,
  children: [],
  append(...items) { this.children.push(...items); },
});
scope.URLSearchParams = URLSearchParams;
scope.sample = {
  digest: "d".repeat(64),
  report: {
    day: "2026-12-31",
    review: { decided: "2026-12-28" },
    snapshots: { BTC: "c".repeat(64) },
  },
};
vm.runInNewContext("state = sample", scope);
function links(asset) {
  return scope.sources(asset, { key: "b".repeat(64), training: "a".repeat(64) })
    .children.filter((e) => e.tag === "a")
    .map((e) => e.href);
}
const base = "/api/forward/snapshot?day=2026-12-31&report=" + scope.sample.digest;
const decisionDay = "/api/forward?download=true&day=2026-12-28";
assert.deepEqual(links("ETH"), [base + "&asset=ETH&stage=training", decisionDay]);
assert.deepEqual(links("BTC"), [
  base + "&asset=BTC&stage=training",
  base + "&asset=BTC&stage=issue",
  decisionDay,
]);
