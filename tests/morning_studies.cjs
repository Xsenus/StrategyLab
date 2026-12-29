// Contract fixtures for each scheduled study. No web server, DB or scheduler.
"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const script = fs.readFileSync(path.resolve(__dirname, "../apps/StrategyLab.Web/wwwroot/morning-studies.js"), "utf8");
const elements = {};
function node() {
  return {
    children: [], append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(k, v) { this[k] = v; },
    addEventListener(k, fn) { this[k] = fn; },
  };
}
const today = "2026-12-29";
const reports = {
  director: {
    plan: {population: 2, generations: 2}, study: {summary: {trials: 16, robust: 1}},
    review: {problem: "Проверить риск", action: "Сравнить окна"},
    paper: {account: {ddPct: 3, feePaid: 1, slipPaid: 2, borrowPaid: 3}},
  },
  allocator: {
    paper: {pending: {BTC: 0.25}, drawdownPct: 1, costs: 4},
    summary: {trials: 48, passed: 3, profitable: 8},
  },
  team: {
    study: {counts: {BTC:{tested: 3072, passed: 1, robust: 4}, ETH:{tested: 3072, passed: 0, robust: 3}},
      decision: {weights: {BTC: 0.5}, drawdownPct: 3},
      leaders: [{test:{fees: 3, slippage: 1}}, {test:{fees: 2, slippage: 4}}]},
  },
  forward: {
    config: {population: 48, generations: 6},
    paper: {drawdownPct: 1, fills: [{capital: 2000, costs: 0.002}], halted: true},
    review: {rows: {BTC: {blocked: ["confidence"], trials: 288}},
      approved: [], decided: "2026-12-28", effective: today},
  },
};
function state(id, day = today) {
  return {today, running: false, failed: false, scheduled: true, enabled: true,
    digest: "a".repeat(64), dates: [day], report: {schema: id + "-v1", day, ...reports[id]}};
}
let calls = 0;
const context = {
  document: {getElementById: id => elements[id] ??= node(), createElement: node},
  AbortController, setTimeout, clearTimeout,
  fetch: async (url, options) => {
    calls++;
    assert.equal(options.cache, "no-store");
    const id = url.split("/")[2];
    return {ok: id !== "allocator", json: async () => state(id)};
  },
};
vm.runInNewContext(script, context);
assert.equal(calls, 0);
const {summarize, brief, refresh} = context;
const all = Object.keys(reports).map(id => summarize(id, state(id)));
assert.match(brief(all), /4 из 4/);
assert.match(all[0].info.measures[3][1], /6,00 USDT/);
assert.match(all[1].info.decision, /25,00%/);
assert.match(all[2].info.measures[3][1], /4,00–6,00 USDT/);
assert.match(all[3].info.measures[3][1], /4,00 USDT/);
assert.match(all[3].info.decision, /остановлен/);
assert.equal(summarize("team", state("team", "2026-12-28")).warning, true);
assert.equal(summarize("team", {...state("team"), failed: true}).status, "Сбой запуска");
assert.equal(summarize("team", {...state("team"), report: null, dates: []}).status, "Нет выпусков");
assert.throws(() => summarize("team", state("forward")));
assert.throws(() => summarize("team", state("team", "2026-02-30")));
assert.match(brief([...all, {today: "2026-12-30"}]), /изменилась/);
(async () => {
  await Promise.all([refresh(), refresh()]);
  assert.equal(calls, 4);
  assert.equal(elements.morningRefresh.disabled, false);
  assert.match(elements.morningBrief.textContent, /Недоступно 1/);
  const cards = elements.morningCards.children;
  assert.equal(cards.length, 4);
  assert.equal(cards[3].children.at(-1).href, "/api/forward?download=true&day=" + today);
})().catch(error => { console.error(error); process.exitCode = 1; });
