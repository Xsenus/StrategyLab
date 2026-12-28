"use strict";

const strategies = {
  genetic: "Эволюция",
  unfiltered: "Без фильтра",
  random: "Случайный поиск",
  hold: "Удержание",
};
const gates = {
  all: "Все режимы",
  calm: "Без всплесков волатильности",
  up: "Только рост",
  range: "Только боковик",
  no_down: "Рост и боковик",
};
const monthName = (value, short = false) => {
  const label = new Date(value + "-01T00:00:00Z").toLocaleString("ru-RU", {
    month: short ? "short" : "long",
    timeZone: "UTC",
  });
  return label[0].toUpperCase() + label.slice(1).replace(".", "");
};
function updatePeriods(query) {
  const field = el("through");
  const desired = query || field.value;
  const daily = frame() === "1d";
  field.replaceChildren();
  function add(year, month) {
    const value = year + "-" + String(month).padStart(2, "0");
    field.add(new Option(monthName(value, true) + " " + year, value));
  }
  for (let m = 11; m >= (daily ? 11 : 6); m--) add(2026, m);
  if (["BTC", "ETH", "BNB", "XRP", "ADA", "LTC", "TRX"].includes(asset())) {
    for (let m = 12; m >= 1; m--) add(2020, m);
    for (let m = 12; m >= (daily ? 5 : 1); m--) add(2019, m);
    if (!daily) add(2018, 12);
  }
  if ([...field.options].some((o) => o.value === desired))
    field.value = desired;
  el("window").textContent =
    "Walk-forward · " +
    (daily ? "8 месяцев" : "3 месяца") +
    " обучения перед каждым месяцем проверки";
}

function dataRow(parent, values, cls = "", columns = 3) {
  const item = node(
    parent,
    "div",
    undefined,
    "values cols" + columns + " " + cls,
  );
  for (const value of values) node(item, "span", value);
  return item;
}

function drawRegimes(fold) {
  const rows = el("distribution"),
    plot = el("daily");
  rows.replaceChildren();
  plot.replaceChildren();
  const breakdown = el("breakdown");
  breakdown.replaceChildren();
  const states = report.timelineKeys;
  const days = new Date(fold.month + "-01T00:00:00Z");
  days.setUTCMonth(days.getUTCMonth() + 1, 0);
  const count = days.getUTCDate(),
    perDay = fold.testBars / count;
  const axis = node(plot, "div", undefined, "axis");
  ["100%", "50%", "0%"].forEach((mark) => node(axis, "span", mark));
  for (let d = 0; d < count; d++) {
    const section = fold.timeline.slice(d * perDay, (d + 1) * perDay);
    const column = node(plot, "div", undefined, "day");
    const values = states.map(() => 0);
    for (const c of section) values[Number(c)]++;
    const hover = [String(d + 1) + " · " + fold.month];
    values.forEach((n, k) => {
      if (!n) return;
      const state = states[k],
        share = (100 * n) / perDay;
      hover.push(
        report.regimes[state] +
          " " +
          share.toLocaleString("ru-RU", { maximumFractionDigits: 1 }) +
          "%",
      );
      const bar = node(column, "div", undefined, state);
      bar.style.height = share + "%";
    });
    column.title = hover.join("\n");
    node(breakdown, "li", hover.slice(1).join(", "));
    if (d === 0 || ((d + 1) % 5 === 0 && d < count - 3) || d === count - 1)
      node(column, "span", d + 1);
  }
  dataRow(rows, ["Режим", "Доля свечей", "Вклад, п.п."], "head");
  for (const state of states) {
    const item = fold.results.genetic.byRegime[state];
    const row = dataRow(rows, [
      report.regimes[state],
      (item.bars / fold.testBars).toLocaleString("ru-RU", {
        style: "percent",
        maximumFractionDigits: 1,
      }),
      number(item.contributionPp),
    ]);
    row.firstChild.className = "swatch " + state;
  }
  el("state").textContent =
    "Конец месяца · " +
    report.regimes[fold.lastState].toLowerCase() +
    " · Смен режима " +
    fold.switches;
}

function choose(i) {
  selected = i;
  const f = report.folds[i],
    s = f.selection,
    w = f.results.genetic;
  for (const [index, btn] of [...el("months").children].entries())
    btn.setAttribute("aria-pressed", index === i);
  el("month").textContent = monthName(f.month) + " " + f.month.slice(0, 4);
  el("edge").textContent = pct(w.netPct);
  el("edge").className =
    w.netPct < 0 ? "negative" : w.netPct > 0 ? "positive" : "";
  const pick = el("selection");
  pick.replaceChildren();
  const leader = node(pick, "div", undefined, "winner");
  node(leader, "small", "Обучение с " + f.trainStart + " до начала " + f.month);
  node(leader, "strong", familyTitle(s.winner[0]));
  node(leader, "p", gates[s.winner[2]] + " · Свечей в окне " + s.winner[1]);
  const table = el("comparison");
  table.replaceChildren();
  dataRow(table, ["Доходность", "10 б.п.", "20 б.п."], "head");
  for (const [arm, title] of Object.entries(strategies)) {
    const result = f.results[arm];
    dataRow(
      table,
      [title, pct(result.netPct), pct(result.stressPct)],
      arm === "genetic" ? "bold" : "",
    );
  }
  el("effect").textContent =
    s.winner[2] === "all"
      ? "Отбор выбрал торговлю без фильтра режима."
      : "Разница с тем же правилом без фильтра при комиссии 0,10% составила " +
        number(w.netPct - f.results.unfiltered.netPct) +
        " п.п.";
  el("quality").textContent =
    "Эволюция · Макс. просадка " +
    w.ddPct.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) +
    "% · Сделок " +
    w.fills +
    " · Полных циклов " +
    w.cycles +
    ". Из " +
    f.testBars +
    " свечей заблокировано " +
    f.blockedBars +
    ".";
  const list = el("generations");
  list.replaceChildren();
  node(
    list,
    "p",
    "Эволюция и случайный поиск проверили по " +
      s.evaluated +
      " вариантов. Лидер случайного поиска — " +
      titleOf(s.randomWinner) +
      " · " +
      gates[s.randomWinner[2]] +
      ".",
    "muted",
  );
  for (const g of s.history) {
    const line = node(list, "div", undefined, "leader");
    node(line, "span", g.generation);
    const text = node(line, "div", titleOf(g.best) + " · " + gates[g.best[2]]);
    node(
      text,
      "small",
      "На фронте Парето " +
        g.paretoSize +
        " · Миграций " +
        g.migrations.length +
        " · Мутации " +
        g.mutationRates.map((rate) => Math.round(100 * rate) + "%").join(" / "),
    );
    node(line, "b", number(g.bestScore));
  }
  node(
    list,
    "p",
    "Справа показана оценка на обучении с учётом комиссий, просадки и числа циклов.",
    "muted",
  );
  drawRegimes(f);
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
    btn.setAttribute(
      "aria-label",
      monthName(f.month) + " " + f.month.slice(0, 4),
    );
    btn.onclick = () => choose(i);
  });
  dataRow(
    recap,
    [
      "Стратегия",
      ...report.folds.map((f) => monthName(f.month, true)),
      "Среднее",
    ],
    "head",
    5,
  );
  for (const [arm, label] of Object.entries(strategies)) {
    dataRow(
      recap,
      [
        label,
        ...report.folds.map((f) => pct(f.results[arm].netPct)),
        pct(report.summary[arm].meanPct),
      ],
      arm === "genetic" ? "bold" : "",
      5,
    );
  }
  const p = report.plan,
    summary = report.summary.genetic,
    cal = report.calendar;
  el("conclusion").textContent =
    "Эволюция опередила удержание в " +
    summary.winsVsHold +
    " из 3 месяцев. При удвоенной комиссии её средняя доходность за месяц составила " +
    pct(summary.stressMeanPct) +
    ".";
  el("source").textContent =
    p.symbol +
    " · " +
    p.frame +
    " · " +
    p.start +
    " — " +
    p.through +
    " · Свечей " +
    cal.bars.toLocaleString("ru-RU") +
    ", заблокировано " +
    cal.blockedBars +
    ". Комиссия за каждую сделку 0,10%, в стресс-тесте 0,20%.";
  el("snapshot").textContent = "Снимок " + p.snapshot;
  el("digest").textContent = "Отчёт " + digest;
  choose(selected);
}
