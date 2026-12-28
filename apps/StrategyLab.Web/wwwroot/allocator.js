"use strict";
const $ = (id) => document.getElementById(id),
  set = (id, text) => ($(id).textContent = text);
let state,
  timer,
  busy = false;
const num = (x, d = 2) =>
    x.toLocaleString("ru-RU", {
      maximumFractionDigits: d,
      minimumFractionDigits: d,
    }),
  pct = (x) => num(x) + "%",
  ratio = (x) => pct(x * 100),
  keys = (o) => Object.keys(o),
  total = (o) => Object.values(o).reduce((a, b) => a + b, 0);
function node(tag, text, css) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (css) el.className = css;
  return el;
}
const performanceCell = (x) =>
  node("span", pct(x), x < 0 ? "loss" : x > 0 ? "gain" : "");
function facts(id, items) {
  $(id).replaceChildren(
    ...items.map(([label, value]) => {
      const box = node("div");
      box.append(node("span", label, "muted"), node("strong", value));
      return box;
    }),
  );
}
function table(id, label, head, rows) {
  const host = $(id);
  host.replaceChildren();
  host.setAttribute("aria-label", label);
  host.setAttribute("role", "region");
  host.tabIndex = 0;
  if (!rows.length) {
    host.append(node("p", "Нет подходящих записей.", "muted"));
    return;
  }
  const table = node("table");
  table.setAttribute("aria-label", label);
  const h = table.createTHead().insertRow();
  head.forEach((text) => h.append(node("th", text)));
  const body = table.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    row.forEach((x) => line.insertCell().append(x));
  }
  host.append(table);
}
const cutoff = {
  activity: "мало исполнений или нет изменчивости",
  training: "слабый результат обучения",
  stress: "нет прибыли при двойных издержках",
  drawdown: "просадка выше 20%",
  loss: "риск убытка выше 35%",
  cash: "нет подтверждения против USDT",
  benchmark: "нет подтверждения против корзины",
};
function detail(row) {
  const wrap = node("details");
  wrap.append(
    node("summary", "№ " + row.key.slice(0, 7)),
    node("p", row.name),
    node(
      "p",
      row.failed.length
        ? "Отказ · " + row.failed.map((k) => cutoff[k]).join(", ")
        : "Все критерии выполнены.",
    ),
    node(
      "p",
      "Обучение " +
        pct(row.train.netPct) +
        " · Проверка при двойных издержках " +
        pct(row.stressPct),
    ),
    node(
      "p",
      "Просадка " +
        pct(row.test.ddPct) +
        " · Расходы " +
        num(row.test.costs) +
        " USDT · Исполнений " +
        row.test.fills,
    ),
    node(
      "p",
      "Вероятность просадки от 20% в сценариях " + ratio(row.mc.drawdownProb),
    ),
  );
  return wrap;
}
function trials() {
  const r = state.report;
  const selected = $("filter").value;
  const rows = r.rows.filter(
    (row) =>
      selected === "all" ||
      (selected === "passed" ? row.passed : row.key in r.shadow.weights),
  );
  table(
    "candidates",
    "Проверка правил",
    [
      "Формула",
      "Допуск",
      "Результат",
      "Медиана",
      "Интервал 5–95%",
      "Риск убытка",
      "p · USDT",
      "p · корзина",
    ],
    rows.map((row) => [
      detail(row),
      row.passed ? "Да" : "Нет",
      performanceCell(row.test.netPct),
      pct(row.mc.medianPct),
      pct(row.mc.p05Pct) + " … " + pct(row.mc.p95Pct),
      ratio(row.mc.lossProb),
      num(row.mc.pCashAdj, 4),
      num(row.mc.pExcessAdj, 4),
    ]),
  );
}
function market() {
  const q = $("ticker").value.trim().toUpperCase();
  table(
    "coins",
    "Рынок USDT",
    [
      "Монета",
      "Цена, USDT",
      "За 30 дней",
      "Оборот в день, млн USDT",
      "В списке отбора",
      "Цель · основной",
      "Цель · наблюдение",
    ],
    state.report.roster
      .filter((x) => x.asset.includes(q))
      .map((x) => [
        x.asset,
        x.price.toLocaleString("ru-RU", { maximumSignificantDigits: 7 }),
        performanceCell(x.changePct),
        num(x.volume / 1e6),
        x.liquid ? "Да" : "Нет",
        ratio(state.report.paper.pending[x.asset] || 0),
        ratio(state.report.shadow.pending[x.asset] || 0),
      ]),
  );
}
function account() {
  const r = state.report;
  const shadow = $("account").value === "shadow",
    a = shadow ? r.shadow : r.paper;
  set(
    "policy",
    (shadow
      ? "Пробный счёт для наблюдения за недопущенными правилами. Лимит 25%. "
      : "Только правила, прошедшие все проверки. ") +
      (a.stopped ? "Остановлен после просадки 10%. " : "") +
      (r.manager.style === "risk"
        ? "Вес обратно пропорционален волатильности."
        : "Приоритет у низкой просадки, доли равные.") +
      " Корреляция по модулю ниже 0,75. Отклонено по связи с другими правилами — " +
      a.refused.length +
      ".",
  );
  facts("balance", [
    ["Капитал, USDT", num(a.equity)],
    ["Свободно, USDT", num(a.cash)],
    ["Текущая просадка", pct(a.drawdownPct)],
    ["Издержки, USDT", num(a.costs)],
  ]);
  const palette = [
    "#315ad4",
    "#04796b",
    "#b46520",
    "#7352bf",
    "#aa415f",
    "#2583ae",
    "#956822",
    "#287a9b",
    "#734379",
    "#527f39",
  ];
  $("mix").replaceChildren();
  $("legendMix").replaceChildren();
  const cash = 1 - total(a.pending);
  const parts = [
    ["USDT", cash],
    ...Object.entries(a.pending).sort((x, y) => y[1] - x[1]),
  ];
  parts.forEach(([name, w], i) => {
    const bar = node("span"),
      text = node("span"),
      dot = node("i");
    dot.style.background = bar.style.background = i
      ? palette[(i - 1) % palette.length]
      : "#d4def5";
    bar.style.width = 100 * w + "%";
    text.append(dot, name + " " + ratio(w));
    $("mix").append(bar);
    $("legendMix").append(text);
  });
  set(
    "noPositions",
    keys(a.weights).length
      ? ""
      : "Нет назначений. Цель — держать капитал в USDT.",
  );
  $("rules").hidden = !keys(a.weights).length;
  if (keys(a.weights).length)
    table(
      "rules",
      "Отобранные формулы",
      ["Код", "Выражение", "Проверка", "Доля счёта"],
      r.rows
        .filter((row) => row.key in a.weights)
        .map((row) => [
          row.key.slice(0, 7),
          row.name,
          performanceCell(row.test.netPct),
          ratio(a.weights[row.key]),
        ]),
    );
  table(
    "positions",
    "Фактические позиции и план",
    ["Актив", "Стоимость, USDT", "Сейчас", "Цель", "Изменение, п. п."],
    [...new Set([...keys(a.pending), ...keys(a.holdings), "USDT"])].map((k) => {
      const v = k === "USDT" ? a.cash : a.holdings[k] || 0;
      const w = k === "USDT" ? cash : a.pending[k] || 0;
      return [
        k,
        num(v),
        ratio(v / a.equity),
        ratio(w),
        num(100 * (w - v / a.equity)),
      ];
    }),
  );
  table(
    "events",
    "Исполнения",
    ["Закрытие UTC", "Покупки и продажи, USDT", "Издержки", "Капитал"],
    a.events
      .slice()
      .reverse()
      .map((ev) => [
        ev.day,
        ev.trades.map((t) => t.asset + " " + num(t.amount)).join(" · "),
        num(ev.cost),
        num(ev.equity),
      ]),
  );
}
function view() {
  const buttons = [...document.querySelectorAll("[data-tab]")];
  const current =
    buttons.find((b) => "#" + b.dataset.tab === location.hash) || buttons[0];
  for (const button of buttons) {
    const id = button.dataset.tab;
    $(id).hidden = button !== current;
    button.setAttribute("aria-pressed", button === current);
    button.setAttribute("aria-controls", id);
    button.onclick = () => {
      history.replaceState(null, "", "#" + id);
      view();
    };
  }
}
function render(res) {
  const changed = state?.digest !== res.digest;
  state = res;
  const r = res.report,
    done = res.dates.includes(res.today);
  $("report").hidden = !r;
  $("blank").hidden = !!r || res.running;
  $("loading").classList.toggle("bad", res.failed);
  set(
    "calendar",
    "Binance Spot · Дневные закрытия · " +
      (res.scheduled
        ? "После директора в 07:15 по Новосибирску"
        : "Запуск вручную"),
  );
  set(
    "loading",
    !res.enabled
      ? "Управление отключено в тестовой среде."
      : res.running
        ? "Идёт расчёт. Предыдущий выпуск остаётся доступен."
        : res.failed
          ? "Не удалось завершить расчёт. Проверьте доступ к данным и повторите запуск."
          : r
            ? "Выпуск " +
              r.day +
              " UTC · Последняя свеча " +
              r.paper.last +
              " · Только виртуальные сделки"
            : "",
  );
  $("startDay").disabled = !res.enabled || done || res.running;
  set(
    "startDay",
    res.running
      ? "Выполняется…"
      : done
        ? "Сегодня выполнено"
        : "Запустить за сегодня",
  );
  const selected = $("issue").value;
  $("issue").replaceChildren(
    new Option("Последний", ""),
    ...res.dates.map((d) => new Option(d, d)),
  );
  $("issue").value = selected;
  $("issue").disabled = !res.dates.length;
  if (!r || !changed) return;
  const s = r.summary,
    m = r.memory,
    p = r.paper,
    g = r.regime;
  $("download").href =
    "/api/allocator?download=true&day=" + encodeURIComponent(r.day);
  set("source", r.manager.mode === "model" ? "Qwen 2.5" : "Резервный режим");
  set(
    "intent",
    p.stopped
      ? "Торговля остановлена"
      : keys(p.weights).length
        ? "Целевая доля монет " + ratio(total(p.pending))
        : "Сохранить 100% в USDT",
  );
  set(
    "reason",
    p.stopped
      ? "Сработал порог просадки 10%. Цель — закрыть позиции."
      : !s.passed
        ? "Ни одна из " +
          s.trials +
          " формул не прошла все проверки. Счёт наблюдения учитывается отдельно."
        : "Допущено правил — " +
          s.passed +
          ". Лимит управляющего " +
          ratio(p.budget) +
          ". На монету приходится до 10% капитала.",
  );
  facts("numbers", [
    ["Капитал, USDT", num(p.equity)],
    ["Допущено", s.passed + " из " + s.trials],
    ["Исполнений", String(p.fills)],
  ]);
  set(
    "regime",
    { trend: "Рост", mixed: "Смешанный", defense: "Защитный" }[g.code] +
      " режим",
  );
  set(
    "breadth",
    "Выросли " +
      r.roster.filter((x) => x.changePct > 0).length +
      " из " +
      r.assets.length +
      " монет",
  );
  $("strip").replaceChildren(
    ...r.roster
      .slice()
      .sort((x, y) => y.changePct - x.changePct)
      .map((x) =>
        node("i", null, x.changePct > 0 ? "up" : x.changePct < 0 ? "down" : ""),
      ),
  );
  set(
    "marketNote",
    "За 30 дней медиана " +
      pct(g.medianPct) +
      ". Дневная волатильность корзины " +
      pct(g.volPct) +
      ". Лимит режима " +
      ratio(g.ceiling) +
      ".",
  );
  set(
    "range",
    "Обучение " +
      s.trainFirst +
      " — " +
      s.trainLast +
      " · Проверка " +
      s.first +
      " — " +
      s.last +
      " · Блок " +
      s.block +
      " дней",
  );
  facts("stats", [
    ["Сценариев на правило", num(s.samples, 0)],
    ["В плюсе при расходах ×2", s.profitable + " из " + s.trials],
    ["Корзина за " + s.days + " дней", pct(s.benchmark.netPct)],
  ]);
  set(
    "universe",
    num(r.assets.length * r.bars, 0) +
      " дневных свечей. 50 пар отобраны по обороту за январь 2026 среди доступных пар с полной историей. Каждый день рассматриваются 30 лидеров по обороту за 30 дней.",
  );
  set(
    "generator",
    r.plan.mode === "model" ? "Qwen 2.5" : "Резервная генерация",
  );
  facts("recall", [
    ["Всего проверок", num(m.attempts, 0)],
    ["Исключено повторов", String(r.plan.excluded)],
    ["Унаследовано формул", String(r.plan.parents)],
  ]);
  set(
    "learn",
    "16 формул × 3 поколения. В стартовую группу вошло предложений модели — " +
      r.plan.used +
      ". Оценка при отборе учитывает долю удачных формул с той же главной операцией.",
  );
  $("proposals").replaceChildren(
    ...(r.plan.raw || []).map((t) => node("p", JSON.stringify(t))),
  );
  if (!r.plan.raw)
    set("proposals", "Генерация выполнена локальным алгоритмом.");
  table(
    "sessions",
    "Память поиска",
    ["Дата UTC", "Обучение", "Отсеяно", "Оставлено для развития"],
    m.sessions
      .slice()
      .reverse()
      .map((d) => [
        d.day,
        Object.values(d.groups).reduce((n, v) => n + v[0], 0),
        d.failures.length,
        d.parents.length,
      ]),
  );
  set(
    "proof",
    [
      "Выпуск · " + res.digest,
      "История · " + r.snapshot,
      "Генерация · " + r.plan.promptHash,
      "Управление · " + r.manager.promptHash,
    ].join("\n"),
  );
  account();
  trials();
  market();
  view();
}
async function load(start = false) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  $("issue").disabled = $("reload").disabled = $("startDay").disabled = true;
  let retry = false;
  try {
    if (start) {
      set("loading", "Запрашиваем исследование…");
      const accepted = await fetch("/api/allocator/run", {
        method: "POST",
        headers: { "X-StrategyLab": "1" },
        body: "",
      });
      if (!accepted.ok)
        throw new Error(
          accepted.status === 409
            ? "Расчёт занят или очередь остановлена."
            : "Запуск не подтверждён.",
        );
      $("issue").value = "";
    }
    const date = $("issue").value;
    const res = await fetch(
      "/api/allocator" + (date ? "?day=" + encodeURIComponent(date) : ""),
      { cache: "no-store" },
    );
    if (!res.ok) throw new Error("Не удалось загрузить выпуск.");
    render(await res.json());
  } catch (err) {
    retry = true;
    $("loading").classList.add("bad");
    set(
      "loading",
      err.message +
        " Повторите обновление." +
        (state?.report ? " На экране выпуск " + state.report.day + "." : ""),
    );
    $("issue").disabled = !state?.dates?.length;
    $("issue").value =
      state?.report?.day === state?.dates?.[0] ? "" : state?.report?.day || "";
  } finally {
    busy = false;
    $("reload").disabled = false;
    if (retry || state?.running)
      timer = setTimeout(() => load(), retry ? 15000 : 4000);
  }
}
$("reload").onclick = () => load();
$("issue").onchange = () => load();
$("startDay").onclick = () => load(true);
$("account").onchange = account;
$("filter").onchange = trials;
$("ticker").oninput = market;
addEventListener("hashchange", view);
view();
load();
