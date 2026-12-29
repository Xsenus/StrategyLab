"use strict";
const $ = (id) => document.getElementById(id),
  set = (id, x) => {
    $(id).textContent = x;
  };
const num = (x, d = 0) =>
  x.toLocaleString("ru-RU", {
    minimumFractionDigits: d,
    maximumFractionDigits: d,
  });
const pct = (x) => num(x, 2) + "%";
const dayBefore = (d) =>
  new Date(Date.parse(d) - 86400000).toISOString().slice(0, 10);
const model = {
  cat: "CatBoost",
  light: "LightGBM",
  mean: "Среднее моделей",
  off: "Без ML",
};
const why = {
  train_count: "Мало сделок на обучении",
  train_return: "Обучение без прибыли в одном или обоих сценариях",
  train_stability: "Прибыль менее чем в двух третях обучения",
  train_risk: "Просадка на обучении",
  test_count: "Мало сделок на проверке",
  test_return: "Нет прибыли на проверке",
  test_stress: "Нет прибыли при стрессе",
  test_risk: "Превышен лимит просадки",
  confidence: "Нет статистического подтверждения",
  capacity: "Места в портфеле заняты",
};
const exits = { time: "Срок", stop: "Стоп", take: "Цель", trail: "Трейлинг" };
let state,
  timer,
  busy = false;
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
const colored = (v) => el("span", pct(v), v > 0 ? "gain" : v < 0 ? "loss" : "");
function facts(id, rows) {
  $(id).replaceChildren(
    ...rows.map(([label, x]) => {
      const n = el("div");
      n.append(el("span", label, "muted"), el("strong", x));
      return n;
    }),
  );
}
function table(id, head, rows) {
  const t = el("table"),
    line = t.createTHead().insertRow();
  head.forEach((name) => {
    const th = el("th");
    th.scope = "col";
    th.append(name);
    line.append(th);
  });
  const body = t.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    const th = el("th");
    th.scope = "row";
    th.append(row[0]);
    tr.append(th);
    for (const value of row.slice(1)) tr.insertCell().append(value);
  }
  $(id).replaceChildren(t);
}
const picks = new Set();
const maxPicks = 3;
const position = (r) => (r.winner.side === 1 ? "Лонг" : "Шорт");
function decision(r) {
  return r.blocked.length ? r.blocked.map((k) => why[k] ?? k).join(". ") : "Допущено";
}

function snapshotLink(asset, stage, label) {
  const link = el("a", label, "link");
  const params = new URLSearchParams({
    day: state.report.day,
    report: state.digest,
    asset,
    stage,
  });
  link.href = "/api/forward/snapshot?" + params;
  link.download = "";
  return link;
}

function sources(asset, r) {
  const d = state.report;
  const box = el("div", null, "sources");
  box.append(
    el("p", "Правило · " + r.key),
    snapshotLink(asset, "training", "Манифест обучения ↓"),
    el("code", r.training),
  );
  // Only link inputs actually consulted today. A carried review may be older.
  if (d.snapshots[asset]) {
    box.append(
      snapshotLink(asset, "issue", "Манифест выпуска ↓"),
      el("code", d.snapshots[asset]),
    );
  }
  if (d.day !== d.review.decided) {
    const link = el("a", "Решение от " + d.review.decided + " · JSON ↓", "link");
    link.href = "/api/forward?download=true&day=" + encodeURIComponent(d.review.decided);
    link.download = "";
    box.append(link);
  }
  return box;
}

function candidates(all, term, filter, blocker, key) {
  const symbol = term.trim().toUpperCase().replace(/USDT$/, "");
  const rows = all.filter(
    ([a, r]) =>
      a.includes(symbol) &&
      (!blocker || r.blocked.includes(blocker)) &&
      {
        all: true,
        up: r.test.netPct > 0,
        stress: r.test.stressPct > 0,
        ok: !r.blocked.length,
        blocked: !!r.blocked.length,
      }[filter],
  );
  const metric = (r) => (key === "score" ? r.train.score : r.test[key]);
  return rows.sort(
    ([a, r], [b, q]) =>
      (key === "name"
        ? 0
        : (key === "drawdownPct" ? 1 : -1) * (metric(r) - metric(q))) ||
      a.localeCompare(b),
  );
}

function pick(asset) {
  const input = el("input");
  input.type = "checkbox";
  input.value = asset;
  input.setAttribute("aria-label", "Сравнить " + asset);
  input.onchange = () => {
    if (!input.checked) picks.delete(asset);
    else if (picks.size < maxPicks) picks.add(asset);
    renderComparison();
  };
  return input;
}

function updatePicks() {
  for (const input of $("rows").querySelectorAll("input")) {
    input.checked = picks.has(input.value);
    input.disabled = !input.checked && picks.size >= maxPicks;
    input.closest("tr").classList.toggle("chosen", input.checked);
  }
  if ($("picked").textContent !== String(picks.size)) set("picked", picks.size);
}

function heading(asset) {
  const title = el("div", asset);
  const remove = el("button", "×", "link");
  remove.setAttribute("aria-label", "Убрать " + asset + " из сравнения");
  remove.onclick = () => {
    picks.delete(asset);
    renderComparison();
    ($("matrix").querySelector("button") ?? $("compare").querySelector("a")).focus();
  };
  title.append(remove);
  return title;
}

function renderComparison() {
  updatePicks();
  const assets = [...picks];
  $("matrix").hidden = $("sampling").hidden = !assets.length;
  if (!assets.length) {
    $("matrix").replaceChildren();
    set("selection", "Отметьте до трёх контрактов на вкладке «Кандидаты».");
    return;
  }
  const d = state.report;
  const review = d.review;
  set(
    "selection",
    "Проверка " + review.first + " — " + dayBefore(review.until) +
      " UTC. Выбор сохраняется при фильтрации и сбрасывается при смене выпуска.",
  );
  set(
    "sampling",
    "Убыточные сценарии и квантили доходности рассчитаны по " +
      num(d.config.samples) + " блочным выборкам. Для оценки p использовано " +
      num(review.samples ?? d.config.samples) + " выборок. Порог maxT — " +
      num(review.limit, 6) + ". Прочерк означает недостаток вариации.",
  );
  const metrics = [
    ["Допуск", (r) => el("span", decision(r), "verdict")],
    ["Позиция", position],
    ["Фильтр", (r) => model[r.winner.model]],
    ["Балл обучения", (r) => num(r.train.score, 2)],
    ["Обучение", (r) => colored(r.train.netPct)],
    ["Обучение при стрессе", (r) => colored(r.train.stressPct)],
    ["Проверка", (r) => colored(r.test.netPct)],
    ["Проверка при стрессе", (r) => colored(r.test.stressPct)],
    ["Расходы на проверке", (r) => pct(r.test.costsPct)],
    ["Прибыльных / сделок", (r) => num(r.test.wins) + " / " + num(r.test.trades)],
    ["Просадка на проверке", (r) => pct(r.test.drawdownPct)],
    ["Просадка при стрессе", (r) => pct(r.test.stressDrawdownPct)],
    ["Убыточных сценариев", (r) => pct(100 * r.statistics.lossProb)],
    ["Квантиль 5%", (r) => colored(r.statistics.p05Pct)],
    ["Медиана", (r) => colored(r.statistics.medianPct)],
    ["Квантиль 95%", (r) => colored(r.statistics.p95Pct)],
    ["p до поправки", (r) => r.statistics.cashValid ? num(r.statistics.pCash, 6) : "—"],
    ["p с поправкой maxT", (r) => r.statistics.cashValid ? num(r.statistics.pCashAdj, 6) : "—"],
  ];
  table(
    "matrix",
    ["Показатель", ...assets.map(heading)],
    metrics.map(([label, value]) => [
      label,
      ...assets.map((asset) => value(review.rows[asset])),
    ]),
  );
}

function rule(asset, r) {
  const g = r.winner,
    t = r.train,
    s = r.test,
    m = r.statistics;
  const n = el("details");
  n.append(
    el("summary", asset),
    el("p", decision(r) + "."),
    el(
      "p",
      (g.style === "trend" ? "Тренд" : "Отскок") +
        " за " +
        g.lookback +
        " ч · Порог " +
        num(g.threshold, 2) +
        " · " +
        model[g.model] +
        (g.model === "off" ? "" : " от " + pct(g.probability * 100)),
    ),
    el(
      "p",
      "В единицах ATR за 24 ч · стоп " +
        num(g.stop, 1) +
        ", цель " +
        num(g.take, 1) +
        ", трейлинг " +
        (g.trail ? num(g.trail, 1) : "выключен") +
        ". Срок до " +
        g.hold +
        " ч.",
    ),
    el(
      "p",
      "Обучение · " +
        num(t.trades) +
        " сделок · при стрессе " +
        pct(t.stressPct) +
        ". Балл лучшего правила по поколениям — " +
        r.history.map((h) => num(h.score, 2)).join(" → ") +
        ".",
    ),
    el(
      "p",
      "Выходы на проверке · " +
        Object.entries(s.exits)
          .map(([k, v]) => exits[k] + " " + v)
          .join(" · ") +
        ". Расходы " +
        pct(s.costsPct) +
        " от начального капитала.",
    ),
    el(
      "p",
      m.cashValid
        ? "p с поправкой maxT " +
            num(m.pCashAdj, 5) +
            ". Допустимо до " +
            num(state.report.review.limit, 6) +
            "."
        : "Недостаточно вариации для статистической оценки.",
    ),
    sources(asset, r),
  );
  return n;
}
function renderRows() {
  if (!state?.report) return;
  const all = Object.entries(state.report.review.rows);
  const term = $("search").value,
    key = $("order").value,
    blocker = $("blocker").value,
    filter = $("filter").value;
  const rows = candidates(all, term, filter, blocker, key);
  const status = rows.length
    ? "Показано " + rows.length + " из " + all.length +
      ". Сделки и просадка приведены за период проверки."
    : "Нет подходящих контрактов.";
  set("found", (blocker ? why[blocker] + ". " : "") + status);
  $("clear").hidden = !term && !blocker && filter === "all" && key === "name";
  $("rows").hidden = !rows.length;
  table(
    "rows",
    [
      "Контракт",
      "Сравнить",
      "Проверка",
      "Позиция",
      "Сделки",
      "При стрессе",
      "Расходы",
      "Просадка",
      "Обучение",
      "Допуск",
    ],
    rows.map(([a, r]) => [
      rule(a, r),
      pick(a),
      colored(r.test.netPct),
      position(r),
      num(r.test.trades),
      colored(r.test.stressPct),
      pct(r.test.costsPct),
      pct(r.test.drawdownPct),
      colored(r.train.netPct),
      r.blocked.length ? "Нет" : "Да",
    ]),
  );
  updatePicks();
}
function paperDays(paper) {
  const days = new Map(
    paper.daily.map(({ day, equity }) => [
      day,
      { day, equity, trades: 0, costs: 0, pnl: 0 },
    ]),
  );
  for (const f of paper.fills) {
    const row = days.get(new Date(f.time * 1000).toISOString().slice(0, 10));
    if (!row) throw new Error("Нет записи за день сделки.");
    row.trades++;
    row.costs += f.capital * f.costs;
    row.pnl += f.pnl;
  }
  return [...days.values()];
}

function fillDetails(f) {
  const item = el("details");
  item.append(
    el("summary", f.asset),
    el("p", "Правило · " + f.rule),
    el("p", "Капитал правила · " + num(f.capital, 2) + " USDT"),
    snapshotLink(f.asset, "issue", "Манифест выпуска ↓"),
  );
  return item;
}

function renderLedger(p) {
  const days = paperDays(p);
  $("ledgerDays").hidden = !days.length;
  $("fills").hidden = !p.fills.length;
  set(
    "noFills",
    p.fills.length
      ? "Расходы за выпуск — " + num(days.reduce((s, d) => s + d.costs, 0), 4) +
        " USDT. Они уже учтены в результате."
      : "За этот выпуск виртуальных сделок нет.",
  );
  table(
    "fills",
    [
      "Контракт",
      "Вход UTC",
      "Цена входа",
      "Цена выхода",
      "Часы",
      "Выход",
      "Расходы, USDT",
      "Результат, USDT",
    ],
    p.fills.map((f) => [
      fillDetails(f),
      new Date(f.time * 1000).toISOString().slice(0, 16).replace("T", " "),
      String(f.entry),
      String(f.exit),
      num(f.bars),
      exits[f.reason],
      num(f.capital * f.costs, 4),
      num(f.pnl, 2),
    ]),
  );
  table(
    "daily",
    ["День UTC", "Сделки", "Расходы, USDT", "Результат, USDT", "Капитал, USDT"],
    days.map((d) => [
      d.day,
      num(d.trades),
      num(d.costs, 4),
      num(d.pnl, 2),
      num(d.equity, 2),
    ]),
  );
}

function renderReport(d, digest) {
  const p = d.paper,
    v = d.review,
    c = d.config,
    rows = Object.values(v.rows),
    choice = v.approved;
  const count = (fn) => rows.filter(fn).length;
  const tested = rows.reduce((n, r) => n + r.trials, 0),
    trades = rows.reduce((n, r) => n + r.test.trades, 0);
  const qualified = count((r) => r.test.trades >= c.minTest);
  const confirmed = count((r) => !r.blocked.includes("confidence"));
  set("round", "Проверка №" + v.number);
  set(
    "result",
    p.halted
      ? "Счёт остановлен"
      : choice.length
        ? choice.join(" · ")
        : "Сохранить USDT",
  );
  set(
    "reason",
    p.halted
      ? "Сработал лимит просадки виртуального счёта."
      : choice.length
        ? "Правила отобраны для виртуальных сделок с " + v.effective + " UTC."
        : "Минимум " +
          c.minTest +
          " сделок набрали " +
          qualified +
          " из " +
          rows.length +
          ". " +
          (confirmed
            ? "Ни одно правило не прошло все условия допуска."
            : "Убедительного преимущества перед USDT после поправки на число проверок нет."),
  );
  facts("totals", [
    ["Вариантов", num(tested)],
    ["Сделок", num(trades)],
    ["Допущено", num(choice.length)],
  ]);
  set("period", "Проверка " + v.first + " — " + dayBefore(v.until) + " UTC");
  set(
    "scope",
    "По одному правилу на инструмент. Каждый показатель рассчитан отдельно.",
  );
  const metrics = [
    ["Были сделки", count((r) => r.test.trades > 0)],
    ["Получена прибыль", count((r) => r.test.netPct > 0)],
    ["Прибыль при стрессе", count((r) => r.test.stressPct > 0)],
    ["Все условия выполнены", choice.length],
  ];
  $("distribution").replaceChildren(
    ...metrics.map(([label, n]) => {
      const line = el("div", null, "measure"),
        bar = el("div", null, "track"),
        value = el("span");
      value.style.width = (100 * n) / rows.length + "%";
      bar.append(value);
      line.append(el("span", label), bar, el("strong", num(n)));
      return line;
    }),
  );
  set(
    "account",
    "Счёт открыт с " +
      num(c.equity) +
      " USDT. Учёт по архивам закрытых дней до " +
      p.until +
      " UTC, исключая эту дату.",
  );
  facts("balance", [
    ["Капитал, USDT", num(p.equity, 2)],
    ["Сделок за всё время", num(p.count)],
    ["Просадка", pct(p.drawdownPct)],
  ]);
  set(
    "policy",
    "Решение принято " +
      v.decided +
      " и действует с " +
      v.effective +
      " до " +
      v.expires +
      " UTC, не включая дату окончания. На каждое правило отведено " +
      pct(100 / c.maxAssets) +
      " капитала, позиция использует четверть этой доли. Остановка при просадке по закрытым интервалам от " +
      c.circuitDD +
      "%.",
  );
  renderLedger(p);
  $("criteria").replaceChildren(
    ...[
      "На каждом контракте за " +
        c.start +
        " — " +
        dayBefore(c.until) +
        " проверены " +
        c.generations +
        " поколений по " +
        c.population +
        " вариантов. Веса моделей обучаются по мере появления закрытых данных. CatBoost и LightGBM оценивают направление движения за 12 часов.",
      "Параметры победителей зафиксированы до проверки. На обучении нужны минимум " +
        c.minTrain +
        " сделок, прибыль в двух из трёх частей периода и в обоих сценариях расходов. Просадка до " +
        c.trainDD +
        "%.",
      "На новом отрезке нужны минимум " +
        c.minTest +
        " сделок, прибыль при обычных и удвоенных расходах, просадка до " +
        c.testDD +
        "% в обоих случаях. Комиссия 0,10% и проскальзывание 0,05% с каждой стороны. Резерв финансирования 0,03% за каждые начатые восемь часов.",
      "Сравнение с USDT по " +
        num(v.samples ?? c.samples) +
        " повторным выборкам. Длина блока " +
        12 * c.block +
        " ч. Порог p с поправкой maxT на " +
        rows.length +
        " инструментов — " +
        num(v.limit, 6) +
        ". При последующих проверках порог снижается.",
      "Из прошедших правил допускаются до " +
        c.maxAssets +
        " лучших по баллу обучения. Виртуальные сделки учитываются с будущих суток и не влияют на реальные счета.",
    ].map((text) => el("li", text)),
  );
  set(
    "proof",
    "План · " +
      d.plan +
      "\nВыпуск · " +
      digest +
      "\nПредыдущий · " +
      (d.previous || "Первый выпуск"),
  );
  $("download").href =
    "/api/forward?download=true&day=" + encodeURIComponent(d.day);
  const blocker = $("blocker").value;
  $("blocker").replaceChildren(
    new Option("Все причины", ""),
    ...Object.entries(why).map(([key, text]) =>
      new Option(text + " · " + count((r) => r.blocked.includes(key)), key),
    ),
  );
  $("blocker").value = blocker;
  picks.clear();
  renderRows();
  renderComparison();
}
function show(res) {
  const selected = $("issue").value,
    changed = state?.digest !== res.digest;
  state = res;
  const done = res.dates.includes(res.today);
  $("issue").replaceChildren(
    new Option("Последний", ""),
    ...res.dates.map((day) => new Option(day, day)),
  );
  $("issue").value = selected;
  $("issue").disabled = !res.dates.length;
  $("launch").disabled = !res.enabled || res.running || done;
  set(
    "launch",
    done
      ? "Сегодня выполнено"
      : res.running
        ? "Идёт расчёт…"
        : "Запустить за сегодня",
  );
  $("loading").classList.toggle("bad", res.failed);
  set(
    "loading",
    res.running
      ? "Идёт расчёт. Отчёт обновится автоматически."
      : res.failed
        ? "Расчёт не завершён. Проверьте наличие архивов и окружение моделей."
        : (res.report ? "Выпуск " + res.report.day + " UTC · " : "") +
          (res.scheduled
            ? "Ежедневно после команды исследований"
            : res.enabled
              ? "Ручной запуск"
              : "Расчёт отключён"),
  );
  $("blank").hidden = !!res.report || res.running;
  set(
    "hint",
    res.enabled
      ? "Запустите расчёт для загрузки архивов и отбора правил."
      : "Подготовьте окружение из docs/team-ml.md и выполните ./Set-DirectorSchedule.ps1 EnableForward.",
  );
  $("report").hidden = !res.report;
  if (changed && res.report) {
    try {
      renderReport(res.report, res.digest);
    } catch {
      // Never combine a partial new issue with values from the previous one.
      $("report").hidden = true;
      state = { ...res, report: null, digest: null };
      throw new Error("Не удалось прочитать показатели выпуска.");
    }
  }
}
async function refresh(launch = false) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  $("issue").disabled = $("reload").disabled = $("launch").disabled = true;
  let retry = false;
  try {
    if (launch) {
      set("loading", "Отправляем запрос…");
      const run = await fetch("/api/forward/run", {
        method: "POST",
        headers: { "X-StrategyLab": "1" },
        body: "",
      });
      if (!run.ok) throw new Error("Запуск не подтверждён.");
      $("issue").value = "";
    }
    const day = $("issue").value;
    const data = await fetch(
      "/api/forward" + (day ? "?day=" + encodeURIComponent(day) : ""),
      { cache: "no-store" },
    );
    if (!data.ok) throw new Error("Не удалось получить выпуск.");
    show(await data.json());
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
    if (state?.report)
      $("issue").value =
        state.report.day === state.dates[0] ? "" : state.report.day;
  } finally {
    busy = false;
    $("reload").disabled = false;
    if (retry || state?.running)
      timer = setTimeout(() => refresh(), retry ? 15000 : 5000);
  }
}
function panel() {
  const tabs = [...document.querySelectorAll("[data-pane]")];
  const selected =
    tabs.find((t) => location.hash === "#" + t.dataset.pane) || tabs[0];
  for (const tab of tabs) {
    const id = tab.dataset.pane;
    tab.setAttribute("aria-controls", id);
    tab.setAttribute("aria-pressed", tab === selected);
    $(id).hidden = tab !== selected;
    tab.onclick = () => {
      history.replaceState(null, "", "#" + id);
      panel();
    };
  }
}
$("search").oninput = renderRows;
$("filter").onchange = $("order").onchange = $("blocker").onchange = renderRows;
$("clear").onclick = () => {
  $("filter").value = "all";
  $("blocker").value = "";
  $("order").value = "name";
  $("search").value = "";
  renderRows();
  $("search").focus();
};
$("issue").onchange = $("reload").onclick = () => refresh();
$("launch").onclick = () => refresh(true);
addEventListener("hashchange", panel);
panel();
refresh();
