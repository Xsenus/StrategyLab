"use strict";
const $ = (id) => document.getElementById(id),
  set = (id, text) => ($(id).textContent = text);
const percent = (x) =>
  x.toLocaleString("ru-RU", {
    maximumFractionDigits: 2,
    minimumFractionDigits: 2,
  }) + "%";
const num = (x, d = 0) =>
  x.toLocaleString("ru-RU", {
    maximumFractionDigits: d,
    minimumFractionDigits: d,
  });
const pct = (x) =>
  node("span", percent(x), x < 0 ? "loss" : x > 0 ? "gain" : "");
const legs = {
  short: "Шорт",
  hedge: "Частичный хедж",
  neutral: "Нейтральная пара",
};
const sizes = {
  short: "55% шорт",
  hedge: "30% спот и 55% шорт",
  neutral: "45% спот и 45% шорт",
};
const models = {
  rule: "Без прогноза",
  cat: "CatBoost",
  light: "LightGBM",
  mean: "Среднее двух",
};
const theme = {
  trend: "Снижение",
  bounce: "Отскок",
  basis: "Премия контракта",
};
let state,
  timer,
  busy = false;
function node(tag, text, css) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (css) el.className = css;
  return el;
}
function table(id, label, cols, rows) {
  const region = $(id);
  region.setAttribute("role", "region");
  region.tabIndex = 0;
  region.setAttribute("aria-label", label);
  const table = node("table");
  table.setAttribute("aria-label", label);
  const head = table.createTHead().insertRow();
  cols.forEach((x) => head.append(node("th", x)));
  const body = table.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    row.forEach((x) => line.insertCell().append(x));
  }
  region.replaceChildren(table);
}
function chart() {
  if (!state?.report) return;
  const p = state.report.study.decision;
  const box = $("plot");
  const w = Math.max(230, box.clientWidth),
    h = 152;
  const data = [
    [0, ...p.daily],
    [0, ...p.spotDaily],
  ];
  const top = Math.max(...data.flat(), 1),
    bottom = Math.min(...data.flat(), -1);
  function svg(name, attributes, txt) {
    const element = document.createElementNS(
      "http://www.w3.org/2000/svg",
      name,
    );
    for (const [k, v] of Object.entries(attributes)) element.setAttribute(k, v);
    if (txt) element.textContent = txt;
    return element;
  }
  const graph = svg("svg", {
    viewBox: "0 0 " + w + " " + h,
    role: "img",
    "aria-label":
      "Доходность портфеля и спотовой корзины с начала сентября по конец ноября, в процентах",
  });
  const y = (v) => 13 + ((top - v) / (top - bottom)) * (h - 26);
  for (const v of [top, (top + bottom) / 2, bottom]) {
    graph.append(
      svg("line", {
        x1: 54,
        x2: w - 5,
        y1: y(v),
        y2: y(v),
        stroke: "#dfe5ee",
        "stroke-dasharray": "4 3",
      }),
      svg("text", { x: 0, y: y(v) + 4 }, num(v, 1) + "%"),
    );
  }
  data.forEach((series, i) => {
    const coords = series.map((v, j) => [
      54 + (j * (w - 61)) / (series.length - 1),
      y(v),
    ]);
    const color = i ? "#137c77" : "#3861d7";
    graph.append(
      svg("polyline", {
        points: coords.map((p) => p.join(",")).join(" "),
        stroke: color,
        "stroke-linejoin": "round",
        "stroke-width": 2.4,
        fill: "none",
      }),
    );
    const [cx, cy] = coords.at(-1);
    graph.append(svg("circle", { cx, cy, r: 3.5, fill: color }));
  });
  box.replaceChildren(graph);
  $("curves").replaceChildren(
    node("span", "Команда " + percent(p.netPct)),
    node("span", "Спот 50/50 " + percent(p.benchmarkPct)),
  );
}
function formula(r) {
  const [leg, style, windows, bound, model, min] = r.spec;
  const labels = ["5 мин", "15 мин", "1 ч", "4 ч", "1 д"];
  const item = node("details");
  item.append(
    node("summary", r.asset + " · " + legs[leg]),
    node("p", sizes[leg] + " · " + theme[style] + " · Порог " + num(bound, 2)),
    node(
      "p",
      "Число свечей для каждого интервала — " +
        windows.map((n, i) => labels[i] + " × " + n).join(", "),
    ),
    node(
      "p",
      models[model] +
        (model === "rule" ? "" : " · вероятность от " + percent(min * 100)),
    ),
    node(
      "p",
      "На обучении сделок " +
        num(r.train.trades) +
        ", результат при стрессе " +
        percent(r.train.stressPct) +
        ", просадка " +
        percent(r.train.drawdownPct) +
        ", при стрессе " +
        percent(r.train.stressDrawdownPct) +
        ".",
    ),
    node(
      "p",
      "Издержки на проверке в USDT при старте с 10 000. Комиссия " +
        num(r.test.fees, 2) +
        ", проскальзывание " +
        num(r.test.slippage, 2) +
        ", финансирование " +
        num(r.test.funding, 2) +
        ".",
    ),
    node(
      "p",
      "Монте-Карло · вероятность убытка " +
        percent(100 * r.mc.lossProb) +
        ". Центральные 90% сценариев от " +
        percent(r.mc.p05Pct) +
        " до " +
        percent(r.mc.p95Pct) +
        ".",
    ),
    node(
      "p",
      "Скорректированное p против USDT " +
        (r.mc.cashValid ? num(r.mc.pCashAdj, 4) : "нет оценки") +
        " · против спота " +
        (r.mc.excessValid ? num(r.mc.pExcessAdj, 4) : "нет оценки") +
        ".",
    ),
    node("p", "Код правила · " + r.key.slice(0, 12)),
  );
  return item;
}
function leaders() {
  const s = state.report.study,
    a = $("asset").value;
  const rows = s.leaders.filter((r) => !a || a === r.asset);
  table(
    "champions",
    "Результаты лидеров на проверке",
    [
      "Стратегия",
      "Обучение",
      "Допуск",
      "Вес",
      "Сделки",
      "Проверка",
      "Стресс",
      "Просадка",
    ],
    rows.map((r) => [
      formula(r),
      pct(r.train.netPct),
      r.eligible ? "Да" : "Нет",
      percent(r.weight * 100),
      r.test.trades,
      pct(r.test.netPct),
      pct(r.test.stressPct),
      percent(r.test.drawdownPct),
    ]),
  );
}
function quality() {
  const key = $("algorithm").value;
  let better = 0,
    all = 0;
  const rows = [];
  for (const [asset, market] of Object.entries(state.report.study.markets)) {
    for (const [leg, details] of Object.entries(market.forecasts)) {
      const m = details.models[key],
        trained = details.folds.filter((x) => x.mode === "models").length;
      if (trained) {
        all++;
        if (m.brier < m.baseline) better++;
      }
      rows.push([
        asset + " · " + legs[leg],
        m.samples,
        percent(m.actual * 100),
        percent(m.forecast * 100),
        num(m.brier, 6),
        num(m.baseline, 6),
        trained + " / " + details.folds.length,
      ]);
    }
  }
  table(
    "forecasts",
    "Качество прогнозов",
    ["Входы", "Окон входа", "В плюсе", "Прогноз", "Брайер", "База", "Обучено"],
    rows,
  );
  set(
    "quality",
    "Для " +
      better +
      " из " +
      all +
      " рядов с обучением ошибка ниже базовой. Качество вероятностей само по себе не определяет доходность.",
  );
}
function explainSelection(study) {
  const totals = Object.values(study.counts);
  if (totals.some((a) => a.passed))
    return "Распределение зафиксировано до проверки. На один инструмент отведено не более 50% капитала.";
  const robust = totals.reduce((n, a) => n + a.robust, 0);
  if (!robust)
    return "При повышенных издержках ни одно правило не принесло прибыли на обучении.";
  // Compact TRAIN rows have eight decimals. Do not infer exact counts from rounded ties.
  const trades = Object.values(study.trials)
    .flat()
    .filter((row) => row[5] > 0)
    .map((row) => row[3]);
  if (trades.length === robust && Math.max(...trades) < 12)
    return (
      "У всех правил с прибылью при стрессе слишком мало сделок. Максимум за период отбора — " +
      num(Math.max(...trades)) +
      ", для допуска нужно хотя бы 12."
    );
  return "Все правила отсеяны на обучении. Результаты шести лидеров показаны отдельно от решения портфеля.";
}
function show(res) {
  const changed = state?.digest !== res.digest;
  const date = $("issue").value;
  state = res;
  const r = res.report,
    done = res.dates.includes(res.today);
  $("report").hidden = !r;
  $("blank").hidden = !!r || res.running;
  set(
    "hint",
    res.enabled
      ? "Запустите первый расчёт. Для загрузки архивов потребуется доступ к публичным данным Binance."
      : "После установки среды из docs/team-ml.md включите её командой ./Set-DirectorSchedule.ps1 EnableTeam.",
  );
  $("loading").classList.toggle("bad", res.failed);
  set(
    "loading",
    res.running
      ? "Идёт исследование. Завершённый выпуск появится автоматически."
      : res.failed
        ? "Расчёт не завершён. Проверьте окружение моделей и доступность данных."
        : (r ? "Выпуск " + r.day + " UTC · " : "") +
          (res.scheduled
            ? "Ежедневно после директора и управляющего"
            : res.enabled
              ? "Запуск вручную"
              : "Расчёт отключён"),
  );
  $("issue").replaceChildren(
    new Option("Последний", ""),
    ...res.dates.map((d) => new Option(d, d)),
  );
  $("issue").value = date;
  $("issue").disabled = !res.dates.length;
  $("launch").disabled = !res.enabled || res.running || done;
  set(
    "launch",
    res.running
      ? "Выполняется…"
      : done
        ? "Сегодня выполнено"
        : "Запустить за сегодня",
  );
  if (!changed || !r) return;
  const s = r.study,
    plan = r.plan,
    v = s.validation;
  $("download").href =
    "/api/team?download=true&day=" + encodeURIComponent(r.day);
  const count = (k) => Object.values(s.counts).reduce((n, a) => n + a[k], 0);
  const active = r.agents.filter((row) => row.mode === "model").length;
  set("who", active + " из 5 ролей с ИИ");
  set("action", r.agents.at(-1).decision);
  set("reason", explainSelection(s));
  $("counts").replaceChildren(
    ...[
      ["Проверено", "tested"],
      ["В плюсе при стрессе", "robust"],
      ["Допущено", "passed"],
    ].map(([label, k]) => {
      const cell = node("div");
      cell.append(node("span", label, "muted"), node("strong", num(count(k))));
      return cell;
    }),
  );
  set(
    "conditions",
    "Обучение · в плюсе " +
      num(count("profitable")) +
      " правил, меньше 12 сделок у " +
      num(count("inactive")) +
      ". Стресс — расходы ×" +
      plan.stress +
      ".",
  );
  set(
    "period",
    v.first.slice(0, 10) +
      " — " +
      v.last.slice(0, 10) +
      " · " +
      v.observations +
      " интервалов по 4 ч",
  );
  set(
    "gate",
    "Допуск требует от 12 сделок на обучении, прибыли при обычных и повышенных расходах, двух прибыльных третей периода, отсутствия ликвидаций и просадки до " +
      plan.risk +
      "%. Монте-Карло — " +
      num(v.samples) +
      " сценариев по каждому лидеру и портфелю. Поправка maxT учитывает семь сравнений в выпуске.",
  );
  set("modelName", r.model);
  set(
    "memory",
    "Дней исследований — " +
      num(r.memory.days) +
      ". Проверок с начала журнала — " +
      num(r.memory.trials) +
      ".",
  );
  $("voices").replaceChildren(
    ...r.agents.map((x, i) => {
      const line = node("div", null, "role"),
        label = node("strong"),
        note = node("div");
      label.append(node("b", "0" + (i + 1)), x.title);
      note.append(node("p", x.decision), node("p", x.task, "muted"));
      line.append(
        label,
        note,
        node("span", x.mode === "model" ? "Модель" : "Алгоритм", "tag"),
      );
      return line;
    }),
  );
  table(
    "topics",
    "Приоритеты исследований",
    ["Тема", "Выпуски", "Проверки", "Прошли отбор"],
    Object.entries(r.memory.topics).map(([k, row]) => [
      theme[k],
      row.days,
      num(row.trials),
      row.passed,
    ]),
  );
  table(
    "sources",
    "Архивы данных",
    [
      "Пара",
      "Интервалы 5 мин",
      "События финансирования",
      "Начало отбора",
      "Последний сигнал отбора",
    ],
    Object.entries(s.markets).map(([a, m]) => [
      a + "/USDT",
      num(m.slots),
      num(m.payments),
      m.entries.slice(0, 16).replace("T", " "),
      m.endTrain.slice(0, 16).replace("T", " "),
    ]),
  );
  set(
    "timeline",
    "Проверка начинается после фиксации правил. Модели обновляются на прошлых результатах по ходу проверки. Последний выход — " +
      new Date(Date.parse(v.exitBar) + 300000)
        .toISOString()
        .slice(0, 16)
        .replace("T", " ") +
      " UTC.",
  );
  set(
    "proof",
    [
      "Выпуск · " + res.digest,
      ...Object.entries(r.snapshots).flatMap(([a, p]) => [
        a + " спот · " + p[0],
        a + " контракт · " + p[1],
      ]),
    ].join("\n"),
  );
  chart();
  leaders();
  quality();
  switchView();
}
function switchView() {
  const buttons = [...document.querySelectorAll("[data-pane]")];
  const current =
    buttons.find((x) => "#" + x.dataset.pane === location.hash) || buttons[0];
  buttons.forEach((btn) => {
    const id = btn.dataset.pane;
    btn.setAttribute("aria-pressed", btn === current);
    btn.setAttribute("aria-controls", id);
    $(id).hidden = btn !== current;
    btn.onclick = () => {
      history.replaceState(null, "", "#" + id);
      switchView();
    };
  });
}
async function load(run = false) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  let retry = false;
  $("reload").disabled = $("issue").disabled = $("launch").disabled = true;
  try {
    if (run) {
      set("loading", "Запрашиваем расчёт…");
      const post = await fetch("/api/team/run", {
        method: "POST",
        headers: { "X-StrategyLab": "1" },
        body: "",
      });
      if (!post.ok)
        throw new Error(
          post.status === 409
            ? "Запуск недоступен или расчёт уже идёт."
            : "Запуск не подтверждён.",
        );
      $("issue").value = "";
    }
    const date = $("issue").value;
    const response = await fetch(
      "/api/team" + (date ? "?day=" + encodeURIComponent(date) : ""),
      { cache: "no-store" },
    );
    if (!response.ok) throw new Error("Не удалось получить выпуск.");
    show(await response.json());
  } catch (e) {
    retry = true;
    set(
      "loading",
      e.message +
        " Повторите обновление." +
        (state?.report ? " Сохранён выпуск " + state.report.day + "." : ""),
    );
    $("loading").classList.add("bad");
    $("issue").disabled = !state?.dates?.length;
    $("issue").value =
      state?.report?.day === state?.dates?.[0] ? "" : state?.report?.day || "";
  } finally {
    $("reload").disabled = false;
    busy = false;
    if (retry || state?.running)
      timer = setTimeout(() => load(), retry ? 15000 : 4500);
  }
}
$("issue").onchange = () => load();
$("reload").onclick = () => load();
$("launch").onclick = () => load(true);
$("asset").onchange = leaders;
$("algorithm").onchange = quality;
new ResizeObserver(chart).observe($("plot"));
addEventListener("hashchange", switchView);
switchView();
load();
