"use strict";

// Read-only overview. Keep these potentially large requests off the queue poll.
const titles = {
  director: "Директор",
  allocator: "Управляющий",
  team: "Команда",
  forward: "Допуск",
};
const $ = (id) => document.getElementById(id);

function number(value) {
  if (!Number.isFinite(value)) throw new Error("Missing measurement");
  return value;
}

function count(n) {
  if (!Number.isSafeInteger(n) || n < 0) throw new Error("Invalid count");
  return n;
}

const amount = (n) => number(n).toLocaleString("ru-RU", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});
const money = (n) => amount(n) + " USDT";
const pct = (n) => amount(n) + "%";
const sum = (values) => values.reduce((total, n) => total + number(n), 0);
const fraction = (actual, planned) =>
  count(actual).toLocaleString("ru-RU") + " из " + count(planned).toLocaleString("ru-RU");

function director(r) {
  const p = r.paper, a = p.account, s = r.study.summary;
  const plan = count(r.plan.population) * count(r.plan.generations) * 4;
  return {
    decision: p.reason === "insolvent" ? "Счёт остановлен" :
      p.active ? "Правило " + p.active.slice(0, 9) : "Резерв в USDT",
    measures: [
      ["Проверки", fraction(s.trials, plan)],
      ["Прибыль при стрессе", fraction(s.robust, 3) + " окон"],
      ["Макс. просадка", pct(a.ddPct)],
      ["Расходы с начала", money(sum([a.feePaid, a.slipPaid, a.borrowPaid]))],
    ],
    reason: r.review.problem,
    action: r.review.action,
  };
}

function allocator(r) {
  const p = r.paper, s = r.summary;
  const target = sum(Object.values(p.pending));
  return {
    decision: p.stopped ? "Счёт остановлен" :
      target ? "Цель в монетах · " + pct(100 * target) : "Цель · 100% USDT",
    measures: [
      ["Формулы", fraction(s.trials, 16 * 3)],
      ["Допущено", count(s.passed)],
      ["Текущая просадка", pct(p.drawdownPct)],
      ["Расходы с начала", money(p.costs)],
    ],
    reason: p.stopped ? "Сработал лимит просадки" :
      "В плюсе при удвоенных расходах · " + fraction(s.profitable, s.trials),
    action: p.stopped ? "Сверить закрытие позиций" :
      s.passed ? "Сверить цели и ограничения по риску" : "Проверить причины отказов",
  };
}

function team(r) {
  const study = r.study, counts = Object.values(study.counts);
  const portfolio = study.decision;
  const weights = Object.entries(portfolio.weights);
  const total = (k) => sum(counts.map((row) => count(row[k])));
  // Independent leader accounts. Adding them together would invent portfolio fees.
  const costs = study.leaders.map(({ test }) => sum([test.fees, test.slippage]));
  return {
    decision: weights.length
      ? weights.map(([a, w]) => a + " " + pct(100 * number(w))).join(" · ")
      : "На проверке · USDT",
    measures: [
      ["На обучении", fraction(total("tested"), 2 * 3072)],
      ["Допущено", total("passed")],
      ["Просадка на проверке", pct(portfolio.drawdownPct)],
      ["Комиссия и проскальзывание лидеров", amount(Math.min(...costs)) +
        "–" + money(Math.max(...costs))],
    ],
    reason: "Прибыль при стрессе на обучении · " + fraction(total("robust"), total("tested")),
    action: total("passed") ? "Сравнить портфель со спотом и USDT" :
      "Проверить число сделок и устойчивость на обучении",
  };
}

function forward(r) {
  const rows = Object.values(r.review.rows), p = r.paper;
  const plan = count(r.config.population) * count(r.config.generations) * 50;
  const approved = r.review.approved;
  return {
    decision: p.halted ? "Счёт остановлен" :
      approved.length ? "Допуск · " + approved.join(", ") : "Сохранить USDT",
    measures: [
      ["В исходном отборе", fraction(sum(rows.map((v) => count(v.trials))), plan)],
      ["Решение от", r.review.decided],
      ["Макс. просадка", pct(p.drawdownPct)],
      ["Расходы за выпуск", money(sum(p.fills.map((f) => number(f.costs) * number(f.capital))))],
    ],
    reason: p.halted ? "Сработал лимит просадки" :
      "Без статистического подтверждения · " +
        fraction(rows.filter((r) => r.blocked.includes("confidence")).length, rows.length),
    action: p.halted ? "Сверить журнал симулятора" :
      approved.length ? "Сверить назначения с " + r.review.effective :
        "Разобрать причины отказов по контрактам",
  };
}

function day(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 10) === value;
}

function summarize(id, data) {
  const { enabled, scheduled, running, failed, report, today, dates, digest } = data;
  const date = report?.day ?? null;
  if (![enabled, scheduled, running, failed].every((x) => typeof x === "boolean") ||
      !day(today) || !Array.isArray(dates) || date !== (dates[0] ?? null) ||
      (report && (!day(date) || report.schema !== id + "-v1" || !/^[0-9a-f]{64}$/.test(digest))))
    throw new Error("Invalid issue");
  const current = date === today;
  const mode = !enabled ? "Запуск отключён" : scheduled ? "По расписанию" : "Вручную";
  const status = running ? "Идёт расчёт" : failed ? "Сбой запуска" :
    current ? "За сегодня" : date > today ? "Проверьте дату" :
      date ? "Прошлый выпуск" : "Нет выпусков";
  const info = report ? { director, allocator, team, forward }[id](report) : null;
  const action = running ? "Обновить после расчёта" :
    failed ? "Проверить журнал запуска и данные" :
    date > today ? "Сверить часы и дату выпуска" :
    scheduled && !current ? "Уточнить состояние задачи Windows" :
    info?.action ?? (enabled ? "Проверить готовность данных" : "Проверить настройки запуска");
  return { id, date, today, scheduled, current, mode, status, info, action,
    warning: failed || date > today || (scheduled && !current && !running) };
}

async function load(id) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12000);
  try {
    const response = await fetch("/api/" + id, {
      cache: "no-store",
      signal: controller.signal,
    });
    if (!response.ok) throw new Error("Unavailable");
    return summarize(id, await response.json());
  } catch {
    return { id, status: "Недоступно", warning: true, mode: "Нет данных",
      action: "Открыть раздел и проверить доступность выпуска" };
  } finally {
    clearTimeout(timeout);
  }
}

function element(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}

function card(item) {
  const { id, info, date } = item;
  const box = element("article");
  const header = element("h3");
  const link = element("a", titles[id], "link");
  link.href = id + ".html";
  header.append(link, element("span", item.status, item.warning ? "warn" : ""));
  box.append(header, element("p", [item.mode, date].filter(Boolean).join(" · "), "muted"));
  if (info) {
    const metrics = element("dl");
    for (const [label, value] of info.measures) {
      metrics.append(element("dt", label), element("dd", value));
    }
    box.append(element("strong", info.decision), metrics, element("p", info.reason + "."));
  }
  box.append(element("p", item.action + ".", "morningAction"));
  if (info) {
    const source = element("a", "JSON за " + date + " ↓", "link");
    source.href = "/api/" + id + "?download=true&day=" + encodeURIComponent(date);
    source.setAttribute("aria-label", titles[id] + " · скачать JSON за " + date);
    source.download = "";
    box.append(source);
  }
  return box;
}

function brief(items) {
  const days = new Set(items.map((s) => s.today).filter(Boolean));
  if (!days.size) return "Нет связи с исследованиями";
  if (days.size > 1) return "Дата UTC изменилась. Обновите сводку.";
  const planned = items.filter((s) => s.scheduled);
  const missing = items.filter((s) => !s.today).length;
  return [...days][0] + " UTC · " +
    (planned.length ? "По расписанию за сегодня · " +
      fraction(planned.filter((s) => s.current).length, planned.length) :
      "Нет подтверждённых привязок к расписанию") +
    (missing ? " · Недоступно " + missing : "");
}

async function refresh() {
  const button = $("morningRefresh");
  if (button.disabled) return;
  button.disabled = true;
  $("morningStatus").textContent = "Получаем последние выпуски…";
  $("morningCards").setAttribute("aria-busy", "true");
  try {
    const items = await Promise.all(Object.keys(titles).map(load));
    $("morningCards").replaceChildren(...items.map(card));
    $("morningBrief").textContent = brief(items);
    $("morningStatus").textContent = "Последние выпуски · " +
      fraction(items.filter((s) => s.current).length, items.length) + " за сегодня";
  } finally {
    $("morningCards").setAttribute("aria-busy", "false");
    button.disabled = false;
  }
}

const panel = $("morningStudies");
panel.addEventListener("toggle", () => {
  if (panel.open) void refresh();
});
$("morningRefresh").onclick = refresh;
if (panel.open) void refresh();
