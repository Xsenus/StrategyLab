"use strict";
const el = (id) => document.getElementById(id);
const arms = ["genetic", "random", "hold"];
const labels = ["Эволюция", "Случайный поиск", "Удержание"];
const shown = new Intl.NumberFormat("ru-RU", {
  maximumFractionDigits: 2,
  minimumFractionDigits: 2,
  signDisplay: "exceptZero",
});
const number = (v) => shown.format(v).replace("-", "−");
const pct = (v) => number(v) + "%";
const asset = () => el("asset").value.split("/")[0];
const frame = () => el("frame").value;
const key = () => asset() + "-" + frame();
let report,
  digest,
  selected = 0,
  serial = 0,
  timer,
  waiting = false;
function node(parent, tag, content, cls) {
  const child = document.createElement(tag);
  if (content !== undefined) child.textContent = content;
  if (cls) child.className = cls;
  parent.append(child);
  return child;
}
function titleOf([family, period]) {
  return (
    family
      .split("-and-")
      .map((name) => report.labels[name])
      .join(" + ") +
    " · " +
    period
  );
}
function row(parent, name, value) {
  const line = node(parent, "div", undefined, "pair");
  node(line, "span", name);
  node(line, "b", value);
}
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
function notice(text, error = false) {
  el("notice").textContent = text;
  el("notice").classList.toggle("problem", error);
}
async function refresh(launch = false) {
  clearTimeout(timer);
  const sequence = ++serial;
  const url = "/api/evolution/" + asset() + "/" + frame();
  const ctrl = new AbortController();
  const timeout = setTimeout(() => ctrl.abort(), 15000);
  el("launch").disabled = true;
  el("refresh").disabled = true;
  if (launch) {
    waiting = true;
    notice("Отправляем параметры отбора…");
  }
  try {
    if (launch) {
      const response = await fetch(url + "/" + el("seed").valueAsNumber, {
        method: "POST",
        body: "",
        headers: { "X-StrategyLab": "1" },
        signal: ctrl.signal,
      });
      if (!response.ok) throw new Error(String(response.status));
    }
    const response = await fetch(url, { signal: ctrl.signal });
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (sequence !== serial) return;
    show(data);
    el("launch").disabled = !data.enabled || Boolean(data.running);
    if (data.running) {
      notice(
        "Выполняется отбор " +
          data.running +
          ". " +
          (report ? "Показан сохранённый отчёт. " : "") +
          "Страница обновится автоматически.",
      );
      timer = setTimeout(() => refresh(), 2200);
    } else if (!data.enabled)
      notice("Запуск доступен только в режиме разработки.");
    else if (data.failed)
      notice(
        "Отбор завершился с ошибкой. Проверьте доступность архивов и очередь. " +
          (report ? "Сохранён предыдущий отчёт." : ""),
        true,
      );
    else if (report)
      notice(
        report.plan.symbol +
          " · " +
          report.plan.frame +
          " · Зерно " +
          report.plan.seed +
          " · Поколений " +
          report.plan.generations +
          ", размер популяции " +
          report.plan.population +
          ". Выберите квартал для разбора.",
      );
    else
      notice(
        "Для этого рынка и интервала пока нет отчёта. При запуске лаборатория загрузит недостающие архивы.",
      );
  } catch (error) {
    if (sequence === serial)
      notice(
        error.message === "409"
          ? "Запуск недоступен. Проверьте очередь и обновите состояние."
          : "Не удалось подтвердить состояние. Нажмите «Обновить» перед повтором.",
        true,
      );
  } finally {
    clearTimeout(timeout);
    if (launch) waiting = false;
    if (sequence === serial) el("refresh").disabled = false;
  }
}
function switchMarket() {
  selected = 0;
  report = null;
  digest = null;
  el("studyView").hidden = el("save").hidden = true;
  notice("Загружаем отчёт…");
  const url = new URL(location.href);
  url.searchParams.set("asset", asset());
  url.searchParams.set("frame", frame());
  history.replaceState(null, "", url);
  refresh();
}
el("controls").onsubmit = (event) => {
  event.preventDefault();
  if (!waiting && !el("launch").disabled) refresh(true);
};
el("refresh").onclick = () => refresh();
el("save").onclick = () => {
  const anchor = document.createElement("a");
  anchor.href = URL.createObjectURL(
    new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }),
  );
  anchor.download = "StrategyLab-" + key() + "-" + report.plan.seed + ".json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
};
const params = new URLSearchParams(location.search);
for (const id of ["asset", "frame"]) {
  const field = el(id);
  const value = params.get(id) + (id === "asset" ? "/USDT" : "");
  if ([...field.options].some((o) => o.value === value)) field.value = value;
  field.onchange = switchMarket;
}
refresh();
