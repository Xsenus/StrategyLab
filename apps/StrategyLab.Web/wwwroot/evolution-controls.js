"use strict";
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
const el = (id) => document.getElementById(id);
const shown = new Intl.NumberFormat("ru-RU", {
  maximumFractionDigits: 2,
  minimumFractionDigits: 2,
  signDisplay: "exceptZero",
});
const number = (v) => shown.format(v).replace("-", "−");
const pct = (v) => number(v) + "%";
const asset = () => el("asset").value.split("/")[0];
const frame = () => el("frame").value;
const advanced = Boolean(el("through"));
const capitalMode = Boolean(el("slip"));
const parts = () => [
  asset(),
  frame(),
  ...(advanced ? [el("through").value] : []),
  ...(capitalMode ? [el("slip").value] : []),
];
const key = () => parts().join("-");
const firstIndex = advanced ? 2 : 0;
let report,
  digest,
  selected = firstIndex,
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
function familyTitle(family) {
  return family
    .split("-and-")
    .map((name) => report.labels[name])
    .join(" + ");
}
function titleOf([family, period]) {
  return familyTitle(family) + " · " + period;
}
function row(parent, name, value) {
  const line = node(parent, "div", undefined, "pair");
  node(line, "span", name);
  node(line, "b", value);
}
function notice(text, error = false) {
  el("notice").textContent = text;
  el("notice").classList.toggle("problem", error);
}
async function refresh(launch = false) {
  clearTimeout(timer);
  const sequence = ++serial;
  const url =
    (capitalMode
      ? "/api/capital/"
      : advanced
        ? "/api/intraday/"
        : "/api/evolution/") + parts().join("/");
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
          (advanced
            ? " · Островов " +
              report.plan.islands +
              " · Стратегий на острове " +
              report.plan.population
            : ", размер популяции " +
              report.plan.population +
              ". Выберите квартал для разбора."),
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
  selected = firstIndex;
  if (advanced) updatePeriods();
  report = null;
  digest = null;
  el("studyView").hidden = el("save").hidden = true;
  notice("Загружаем отчёт…");
  const url = new URL(location.href);
  url.searchParams.set("asset", asset());
  url.searchParams.set("frame", frame());
  if (advanced) url.searchParams.set("through", el("through").value);
  if (capitalMode) url.searchParams.set("slip", el("slip").value);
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
for (const id of capitalMode
  ? ["asset", "frame", "slip"]
  : ["asset", "frame"]) {
  const field = el(id);
  const value = params.get(id) + (id === "asset" ? "/USDT" : "");
  if ([...field.options].some((o) => o.value === value)) field.value = value;
  field.onchange = switchMarket;
}
if (advanced) {
  updatePeriods(params.get("through"));
  el("through").onchange = switchMarket;
}
refresh();
