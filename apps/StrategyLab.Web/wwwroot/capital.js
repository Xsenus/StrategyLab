"use strict";
const methodNames = {
  portfolio: "Портфель",
  genetic: "Одна стратегия",
  fixed: "Без управления",
  random: "Случайный поиск",
  hold: "Удержание",
};
const plotted = ["portfolio", "genetic", "hold"];
const stateKeys = ["up", "down", "range", "volatile", "unknown"];
const money = (v) =>
  v.toLocaleString("ru-RU", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
const share = (bps) =>
  (bps / 100).toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + "%";
const optionalBps = (bps) => (bps ? share(bps) : "выкл.");
const labelsByState = {
  up: "Рост",
  down: "Снижение",
  range: "Боковик",
  volatile: "Всплеск",
  unknown: "Нет данных",
};

function columns(parent, values, cls = "") {
  const item = node(
    parent,
    "div",
    undefined,
    "values cols" + values.length + " " + cls,
  );
  values.forEach((value) => node(item, "span", value));
}

function chart(results) {
  const plot = el("curve"),
    days = el("days");
  plot.replaceChildren();
  days.replaceChildren();
  const values = plotted.flatMap((name) => results[name].dailyPct);
  const bottom = Math.min(...values),
    top = Math.max(...values);
  const step = Math.max(0.01, Math.ceil((10 * (top - bottom)) / 4) / 10);
  const low = Math.floor(bottom / step),
    high = Math.max(Math.ceil(top / step), low + 1);
  const last = results.portfolio.dailyPct.length - 1;
  const pos = (value) => (high - value / step) / (high - low);
  for (let i = low; i <= high; i++) {
    const tick = node(plot, "div", undefined, i === 0 ? "tick zero" : "tick");
    tick.style.top = 100 * pos(i * step) + "%";
    node(
      tick,
      "span",
      (i * step).toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + "%",
    );
  }
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 640 160");
  svg.setAttribute("preserveAspectRatio", "none");
  plot.append(svg);
  for (const name of [...plotted].reverse()) {
    const line = document.createElementNS(ns, "polyline");
    line.setAttribute(
      "points",
      results[name].dailyPct
        .map((v, i) => (640 * i) / last + "," + 160 * pos(v))
        .join(" "),
    );
    line.setAttribute("class", name);
    svg.append(line);
  }
  for (const day of [0, 7, 14, 21, last]) {
    const label = node(plot, "span", day === 0 ? "Старт" : day, "dayMark");
    label.style.left = (day * 100) / last + "%";
  }
  columns(days, ["День", "Портфель", "Стратегия", "Удержание"], "head");
  for (let day = 1; day <= last; day++)
    columns(days, [
      day,
      ...plotted.map((name) => number(results[name].dailyPct[day])),
    ]);
}

function riskRule(host, gene) {
  node(host, "strong", familyTitle(gene[0]));
  node(host, "p", gates[gene[2]] + " · Свечей в окне " + gene[1]);
  node(
    host,
    "p",
    "Позиция до " +
      share(gene[3]) +
      " · Стоп " +
      optionalBps(gene[4]) +
      " · Лимит волатильности " +
      optionalBps(gene[5]),
  );
}

function viewState(state) {
  const f = report.folds[selected],
    group = f.allocation[state];
  const box = el("selectedMix");
  box.replaceChildren();
  for (const btn of el("regimeList").children)
    btn.setAttribute("aria-pressed", btn.dataset.key === state);
  node(box, "h3", report.regimes[state]);
  const stats = f.results.portfolio.byRegime[state];
  node(
    box,
    "p",
    "Свечей в тесте " +
      stats.bars +
      " · Вклад " +
      number(stats.contributionPp) +
      " п.п.",
    "muted",
  );
  for (const item of group.members) {
    const entry = node(box, "div", undefined, "member");
    node(entry, "b", share(item.weightBps), "weight");
    const desc = node(entry, "div");
    riskRule(desc, item.candidate);
    node(
      desc,
      "p",
      "На обучении при стрессе " +
        pct(item.metrics.stressPct) +
        " · Циклов " +
        item.metrics.cycles,
      "muted",
    );
  }
  if (!group.members.length)
    node(
      box,
      "p",
      state === "unknown"
        ? "При неизвестном режиме портфель ждёт новых данных в USDT."
        : "На обучении нет подходящих стратегий. Весь бюджет режима остаётся в USDT.",
      "empty",
    );
  else row(box, "Резерв в USDT", share(group.cashBps));
  if (state !== "unknown")
    node(
      box,
      "p",
      "Проверено " +
        group.evaluated +
        " · Прошли отбор " +
        group.eligible +
        " · В составе " +
        group.members.length +
        ". Для допуска нужны два завершённых цикла и положительная доходность в обоих сценариях обучения.",
      "muted",
    );
}

function choose(index) {
  selected = index;
  const f = report.folds[index],
    s = f.selection,
    m = f.results.portfolio;
  for (const [i, btn] of [...el("months").children].entries())
    btn.setAttribute("aria-pressed", index === i);
  el("month").textContent =
    monthName(f.month) +
    " " +
    f.month.slice(0, 4) +
    " · Обучение с " +
    f.trainStart +
    " до начала " +
    f.month;
  const cards = el("kpis");
  cards.replaceChildren();
  for (const [label, value] of [
    ["Доходность", pct(m.netPct)],
    ["Макс. просадка", money(m.ddPct) + "%"],
    ["Сделок", m.fills],
    ["В активе в среднем", money(m.exposurePct) + "%"],
  ]) {
    const item = node(cards, "div");
    node(item, "span", label);
    node(item, "strong", value);
  }
  chart(f.results);
  el("monthNote").textContent = f.noAllocation
    ? "Ни одно правило не прошло отбор. Весь месяц портфель оставался в USDT."
    : !m.fills
      ? "Отбор пройден, но в этом месяце не было исполненных сигналов."
      : "Доходность с начала месяца на конец каждого дня UTC. Завершённых циклов " +
        m.cycles +
        ".";
  const table = el("comparison");
  table.replaceChildren();
  columns(table, ["Метод", "Только комиссия", "База", "Стресс"], "head");
  for (const [k, label] of Object.entries(methodNames)) {
    const a = f.results[k];
    columns(
      table,
      [label, pct(a.noSlipPct), pct(a.netPct), pct(a.stressPct)],
      k === "portfolio" ? "bold" : "",
    );
  }
  el("costs").textContent =
    "За месяц портфель заплатил " +
    money(m.feePaid) +
    " USDT комиссии. Потери на проскальзывании составили " +
    money(m.slipPaid) +
    " USDT. Без проскальзывания комиссия сохраняется.";
  const selector = el("regimeList");
  selector.replaceChildren();
  for (const state of stateKeys) {
    const group = f.allocation[state];
    const btn = node(selector, "button");
    btn.type = "button";
    btn.dataset.key = state;
    node(btn, "span", labelsByState[state], "swatch " + state);
    const strip = node(btn, "span", undefined, "budget");
    strip.setAttribute("aria-hidden", "true");
    for (const entry of group.members)
      node(strip, "i").style.width = share(entry.weightBps);
    node(
      btn,
      "span",
      group.members.length ? "Стратегий " + group.members.length : "100% USDT",
    );
    btn.onclick = () => viewState(state);
  }
  const active = stateKeys.filter(
    (k) => f.allocation[k].members.length && m.byRegime[k].bars,
  );
  active.sort((a, b) => m.byRegime[b].bars - m.byRegime[a].bars);
  viewState(active[0] || f.lastState);
  const panel = el("gene"),
    p = report.plan;
  panel.replaceChildren();
  const leader = node(panel, "div", undefined, "winner");
  riskRule(leader, s.winner);
  node(
    panel,
    "p",
    "На обучении штраф за отсутствие сделок получили " +
      s.noFillCount +
      " из " +
      s.evaluated +
      " кандидатов эволюции и " +
      s.randomNoFillCount +
      " из " +
      s.randomEvaluated +
      " случайных. Штраф " +
      p.noFillPenalty +
      " п.п. за бездействие дополняет штраф за активность. Если завершено меньше четырёх циклов, каждый недостающий цикл стоит 5 п.п.",
    "muted",
  );
  node(
    panel,
    "p",
    "Оценка лидера " +
      number(s.score) +
      " · На фронте Парето " +
      s.pareto.length +
      " · Размер пространства поиска " +
      p.searchSpace.toLocaleString("ru-RU") +
      ".",
    "muted",
  );
}

function show(data) {
  if (report && data.digest === digest) return;
  report = data.report;
  digest = data.digest;
  el("studyView").hidden = el("save").hidden = !report;
  if (!report) return;
  const months = el("months"),
    recap = el("monthly");
  months.replaceChildren();
  recap.replaceChildren();
  report.folds.forEach((f, i) => {
    const btn = node(months, "button", monthName(f.month));
    btn.type = "button";
    btn.onclick = () => choose(i);
  });
  columns(
    recap,
    ["Метод", ...report.folds.map((f) => monthName(f.month, true)), "Среднее"],
    "head",
  );
  for (const [k, label] of Object.entries(methodNames))
    columns(
      recap,
      [
        label,
        ...report.folds.map((f) => pct(f.results[k].netPct)),
        pct(report.summary[k].meanPct),
      ],
      k === "portfolio" ? "bold" : "",
    );
  const p = report.plan,
    m = report.summary.portfolio;
  el("conclusion").textContent =
    "Средняя доходность портфеля за месяц " +
    pct(m.meanPct) +
    ", при удвоенных издержках " +
    pct(m.stressMeanPct) +
    ". Месяцев без сделок " +
    m.idleMonths +
    " из 3.";
  el("scenario").textContent =
    p.symbol +
    " · " +
    p.frame +
    " · " +
    p.start +
    " — " +
    p.through +
    " · В базовом сценарии комиссия " +
    share(p.feeBps) +
    " и проскальзывание " +
    share(p.slipBps) +
    " за сделку. При стрессе — " +
    share(p.stressBps) +
    " и " +
    share(p.stressSlipBps) +
    " соответственно. Сигналы в сравнении издержек одинаковые.";
  el("snapshot").textContent = "Снимок " + p.snapshot;
  el("digest").textContent = "Отчёт " + digest;
  choose(selected);
}
