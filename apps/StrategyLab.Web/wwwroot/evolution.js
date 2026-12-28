"use strict";
const arms = ["genetic", "random", "hold"];
const labels = ["Эволюция", "Случайный поиск", "Удержание"];
function graph() {
  const plot = el("chart");
  plot.replaceChildren();
  const values = report.folds.flatMap((f) =>
    arms.map((a) => f.result[a].netPct),
  );
  const low = Math.min(0, ...values),
    high = Math.max(0, ...values);
  const minStep = Math.max((high - low) / 4, 0.01);
  const scale = 10 ** Math.floor(Math.log10(minStep));
  const step = scale * [1, 2, 2.5, 5, 10].find((x) => x * scale >= minStep);
  const bottom = Math.floor(low / step),
    top = Math.ceil(high / step) || (bottom ? 0 : 1);
  const y = (value) => (100 * (top - value / step)) / (top - bottom) + "%";
  for (let i = bottom; i <= top; i++) {
    const rule = node(
      plot,
      "div",
      undefined,
      "tick" + (i === 0 ? " zero" : ""),
    );
    rule.style.top = y(i * step);
    node(
      rule,
      "span",
      (i * step).toLocaleString("ru-RU", { maximumFractionDigits: 3 }) + "%",
    );
  }
  report.folds.forEach((f, i) => {
    const group = node(plot, "div", undefined, "cluster");
    group.style.left = i * 25 + "%";
    node(group, "span", f.index + " кв.");
    arms.forEach((a) => {
      const value = f.result[a].netPct;
      const bar = node(group, "i", undefined, a);
      bar.style.top = y(Math.max(value, 0));
      bar.style.height = (100 * Math.abs(value)) / step / (top - bottom) + "%";
      bar.title = pct(value);
    });
  });
}
function choose(index) {
  selected = index;
  const f = report.folds[index];
  const s = f.selection;
  const r = f.result;
  el("results")
    .querySelectorAll("button")
    .forEach((btn, i) => btn.setAttribute("aria-pressed", String(index === i)));
  el("quarter").textContent = f.index + " квартал 2020";
  const delta = r.genetic.netPct - r.hold.netPct;
  el("edge").textContent = number(delta) + " п.п.";
  el("edge").className = delta > 0 ? "positive" : delta < 0 ? "negative" : "";
  const panel = el("selection");
  panel.replaceChildren();
  node(panel, "p", "Разница с удержанием за квартал", "caption");
  const range = node(panel, "div", undefined, "winner");
  node(range, "small", "Лидер эволюции · период в свечах");
  node(range, "strong", titleOf(s.winner));
  node(range, "p", "Случайный поиск — " + titleOf(s.randomWinner));
  row(panel, "Доходность лидера", pct(r.genetic.netPct));
  row(panel, "При двойной комиссии", pct(r.genetic.stressPct));
  row(panel, "Макс. просадка", pct(-r.genetic.ddPct));
  row(panel, "Полных циклов", r.genetic.cycles);
  const month = (d) => d.slice(5, 7) + "." + d.slice(0, 4);
  node(
    panel,
    "p",
    "Обучение с " +
      month(f.trainStart) +
      " до начала " +
      month(f.testStart) +
      ". Каждый метод проверил по " +
      s.evaluated +
      " вариантов.",
    "muted",
  );
  const history = el("generations");
  history.replaceChildren();
  s.history.forEach((g) => {
    const item = node(history, "div", undefined, "leader");
    node(item, "span", g.generation);
    node(item, "div", titleOf(g.best));
    node(item, "b", number(g.bestScore));
  });
}
function show(data) {
  if (data.digest === digest && report) return;
  report = data.report;
  digest = data.digest;
  el("studyView").hidden = !report;
  el("save").hidden = !report;
  if (!report) return;
  const list = el("results");
  list.replaceChildren();
  const heading = node(list, "div", undefined, "period headings");
  ["Квартал", "Эволюция", "Случайный", "Удержание"].forEach((t) =>
    node(heading, "span", t),
  );
  report.folds.forEach((f, i) => {
    const btn = node(list, "button", undefined, "period");
    btn.type = "button";
    node(btn, "span", f.index + " кв.");
    arms.forEach((a, j) => {
      const v = pct(f.result[a].netPct);
      const cell = node(btn, "span", v);
      cell.title = labels[j];
    });
    btn.setAttribute(
      "aria-description",
      f.index +
        " квартал. " +
        arms
          .map((a, j) => labels[j] + " " + pct(f.result[a].netPct))
          .join(". "),
    );
    btn.onclick = () => choose(i);
  });
  const mean = node(list, "div", undefined, "period mean");
  node(mean, "span", "Среднее");
  arms.forEach((a) => node(mean, "span", pct(report.summary[a].meanPct)));
  const s = report.summary.genetic,
    p = report.plan;
  const beats = report.folds.filter(
    (f) => f.result.genetic.netPct > f.result.random.netPct,
  ).length;
  el("conclusion").textContent =
    "Эволюция опередила удержание в " +
    s.wins +
    " из 4 кварталов, случайный поиск — в " +
    beats +
    " из 4.";
  el("source").textContent =
    "В истории " +
    report.calendar.bars.toLocaleString("ru-RU") +
    " свечей. Исполнение заблокировано на " +
    report.calendar.blockedBars +
    " из них из-за пропусков и неполных данных. Комиссия за сделку " +
    p.feeBps +
    " б.п., стресс-тест " +
    p.stressBps +
    " б.п.";
  el("snapshot").textContent = "Снимок " + p.snapshot;
  el("digest").textContent = "Отчёт " + digest;
  graph();
  choose(selected);
}
