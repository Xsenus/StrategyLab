"use strict";

const byId = (id) => document.getElementById(id);
const report = JSON.parse(byId("report").textContent);
const { spec, rows } = report;
const first = rows[0], last = rows.at(-1);
const money = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const precise = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 10, signDisplay: "negative"});
const calendar = new Intl.DateTimeFormat("ru-RU", {timeZone: "UTC"});
const day = (s) => calendar.format(new Date(s));
const text = (id, value) => { byId(id).textContent = value; };
const action = {BUY: "Покупка", SELL: "Продажа", MARK: "Оценка", BLOCKED: "Пропуск", NONE: "Без сделки"};
const reasons = {action: "действие", calendar: "дата", target: "сигнал", equity: "капитал",
  next_target: "сигнал на следующий день",
  cash: "остаток", cost: "затраты", quantity: "количество", drawdown_pct: "просадка"};
const rule = {cash: "Деньги", hold: "Удержание", sma20: "SMA 20"}[spec.rule];
const source = spec.dataset.startsWith("synthetic-") ? "Искусственные цены" : "История разработки";

function fields(id, pairs) {
  const block = byId(id);
  block.replaceChildren();
  for (const [label, value] of pairs) {
    const term = document.createElement("dt"), detail = document.createElement("dd");
    term.textContent = label;
    detail.textContent = value;
    block.append(term, detail);
  }
}

function overview() {
  text("period", [spec.symbol, rule, source, day(first.day) + " – " + day(last.day) + " UTC"].join(" · "));
  text("balance", money.format(last.equity));
  const pct = (last.equity / spec.initial - 1) * 100;
  text("change", (pct > 0 ? "+" : "") + money.format(pct) + " % за период");
  byId("change").className = pct < 0 ? "negative" : "positive";
  const ok = report.status === "MATCH";
  const scope = "Сверены дни по " + day(report.last_day) + ". Конец периода — " + day(spec.last) + ".";
  text("verdict", !ok ? "Есть расхождения" : report.complete ? "Расчёты совпали" : "Частичная сверка");
  byId("verdict").className = !ok ? "negative" : report.complete ? "positive" : "";
  const result = ok ? (report.complete ? "Сверены все дни по " + day(report.last_day) + "." :
    "На этом участке различий нет.") : "Первое отличие за " + day(report.first_error) +
    ". Выберите фильтр «Расхождения».";
  text("comparison", (report.complete ? "" : scope + " ") + result);
  fields("metrics", [
    ["Дней проверено", report.days + " из " + report.planned_days], ["Расхождения", report.differences],
    ["Условные сделки", report.fills], ["Пропуски исполнения", report.blocked],
    ["Затраты, USDT", money.format(report.costs)], ["Макс. просадка", money.format(report.max_drawdown_pct) + " %"],
  ]);

  const values = rows.map(r => Number(r.equity));
  const min = Math.min(...values), max = Math.max(...values);
  const step = Math.max(1, Math.ceil((max - min) / 8 / 100) * 100);
  const high = Math.ceil(max / step) * step + step;
  const low = Math.max(0, Math.floor(min / step) * step - step);
  const points = values.map((value, i) => (i * 1000 / Math.max(1, rows.length - 1)).toFixed(2)
    + "," + (200 * (high - value) / (high - low)).toFixed(2)).join(" ");
  const line = rows.length > 1 ? points : points + " " + points.replace(/^0\.00,/, "1000,");
  byId("curve").setAttribute("points", line);
  byId("shade").setAttribute("points", "0,200 " + line + " 1000,200");
  text("from", day(first.day));
  if (rows.length > 1) text("to", day(last.day));
  text("high", precise.format(high));
  text("mid", precise.format((high + low) / 2));
  text("low", precise.format(low));
  text("graphTitle", "Капитал в USDT за период. Минимум " + money.format(min) + ", максимум " + money.format(max));
}

const dialog = document.querySelector("dialog");
let opener;
function openDetails(title, pairs, trigger) {
  opener = trigger;
  text("detail", title);
  fields("fields", pairs);
  dialog.showModal();
  dialog.scrollTop = 0;
}
byId("close").onclick = () => dialog.close();
dialog.onclose = () => opener?.focus();
byId("passport").onclick = e => openDetails("Паспорт расчёта", [
  ["Режим", "DEMO · Ускоренный повтор"],
  ["Состояние", report.paused ? "Пауза" : report.complete ? "Завершён" : "Частичный повтор"],
  ["Инструмент", spec.symbol], ["Правило", rule], ["Данные", source],
  ["Окно UTC", day(spec.first) + " – " + day(spec.last)],
  ["Последний день сверки", day(report.last_day)],
  ["Старт, USDT", money.format(spec.initial)], ["Затраты на сторону", spec.bps + " б.п."],
  ["Снимок", spec.dataset], ["Портфель", report.stream], ["Журнал", report.head],
], e.currentTarget);

function openDay(r, trigger) {
  openDetails(day(r.day) + " · UTC", [
    ["Сверка", r.mismatches.length ? r.mismatches.map(k => reasons[k]).join(", ") : "Совпадение"],
    ["Сигнал от", day(r.signal_day)], ["Цель", r.target ? "100 % в активе" : "Деньги"],
    ["Лаг, дней", r.lag_days], ["Закрытие, USDT", precise.format(r.close)],
    ["Исполнение", action[r.action]], ["Ожидалось", action[r.expected_action]],
    ["Объём свечи", r.tradable ? "Положительный" : "Нулевой"],
    ["Количество", precise.format(r.quantity)], ["Остаток, USDT", money.format(r.cash)],
    ["Затраты, USDT", precise.format(r.cost)], ["Ожидалось, USDT", precise.format(r.expected_cost)],
    ["Капитал, USDT", money.format(r.equity)], ["Теневой, USDT", money.format(r.expected_equity)],
    ["Разница, USDT", precise.format(r.delta)], ["Просадка", money.format(r.drawdown_pct) + " %"],
  ], trigger);
}

const filters = {
  all: () => true,
  fills: r => r.action === "BUY" || r.action === "SELL",
  blocked: r => r.action === "BLOCKED",
  errors: r => r.mismatches.length > 0,
};
const pageSize = 10;
const filter = byId("filter");
let page = 0;
function render() {
  const selected = rows.filter(filters[filter.value]).reverse();
  const total = selected.length;
  page = Math.max(0, Math.min(page, Math.ceil(total / pageSize) - 1));
  const start = page * pageSize;
  const body = document.createDocumentFragment();
  for (const r of selected.slice(start, start + pageSize)) {
    const tr = document.createElement("tr"), th = document.createElement("th");
    const button = document.createElement("button");
    button.textContent = day(r.day);
    button.onclick = () => openDay(r, button);
    th.scope = "row";
    th.append(button);
    tr.append(th);
    if (r.mismatches.length) tr.className = "bad";
    for (const value of [
      (r.mismatches.length ? "Расхождение · " : "") + action[r.action],
      money.format(r.equity), money.format(r.expected_equity),
      r.mismatches.length ? precise.format(r.delta) : money.format(0),
      money.format(r.cost), money.format(r.drawdown_pct) + " %", r.lag_days,
    ]) {
      const td = document.createElement("td");
      td.textContent = value;
      tr.append(td);
    }
    body.append(tr);
  }
  byId("rows").replaceChildren(body);
  byId("prev").setAttribute("aria-disabled", String(!page));
  byId("next").setAttribute("aria-disabled", String(start + pageSize >= total));
  byId("empty").hidden = total > 0;
  text("empty", "По этому фильтру событий нет. Выберите «Все дни».");
  text("count", total ? (start + 1) + "–" + Math.min(total, start + pageSize) + " из " + total : "0 событий");
}

function navigate(index) {
  location.hash = filter.value + "/" + (index + 1);
}
function restore() {
  const [name, number] = location.hash.slice(1).split("/");
  filter.value = Object.hasOwn(filters, name) ? name : "all";
  page = Number.isSafeInteger(Number(number)) ? Number(number) - 1 : 0;
  render();
}
filter.onchange = () => navigate(0);
byId("prev").onclick = () => { if (page) navigate(page - 1); };
byId("next").onclick = e => { if (e.currentTarget.getAttribute("aria-disabled") !== "true") navigate(page + 1); };
window.addEventListener("hashchange", restore);

const date = byId("date");
date.min = first.day;
date.max = last.day;
date.value = last.day;
date.oninput = () => {
  text("error", "");
  date.removeAttribute("aria-invalid");
};
document.querySelector("form").onsubmit = e => {
  e.preventDefault();
  const found = rows.find(row => row.day === date.value);
  if (!found) {
    text("error", "Выберите дату с " + day(first.day) + " по " + day(last.day) + ".");
    date.setAttribute("aria-invalid", "true");
    date.focus();
    return;
  }
  openDay(found, e.submitter || date);
};

overview();
restore();
