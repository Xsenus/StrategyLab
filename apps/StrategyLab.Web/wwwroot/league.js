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
const pct = (x) =>
  x !== 0 && Math.abs(x) < 0.005
    ? (x < 0 ? "−" : "+") + "<0,005%"
    : num(x, 2) + "%";
const dayBefore = (d) =>
  new Date(Date.parse(d) - 86400000).toISOString().slice(0, 10);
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
  head.forEach((name) => line.append(el("th", name)));
  const body = t.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) tr.insertCell().append(value);
  }
  $(id).replaceChildren(t);
}

function startLeague() {
  const endpoint = "/api/league",
    action = "EnableLeague",
    schedule = "Ежедневная проверка · новый сезон раз в месяц";
  function show(res) {
    const selected = $("issue").value,
      changed =
        state?.digest !== res.digest ||
        state?.comparisonDigest !== res.comparisonDigest ||
        state?.comparisonError !== res.comparisonError;
    state = res;
    const unfinished =
      res.report?.day === res.today && !res.comparison && !res.comparisonError;
    const done = res.dates.includes(res.today) && !unfinished;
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
          : unfinished
            ? "Завершить сравнение"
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
              ? schedule
              : res.enabled
                ? "Ручной запуск"
                : "Расчёт отключён"),
    );
    $("blank").hidden = !!res.report || res.running;
    set(
      "hint",
      res.enabled
        ? "Запустите расчёт для загрузки архивов и отбора правил."
        : "Подготовьте окружение из docs/team-ml.md и выполните ./Set-DirectorSchedule.ps1 " +
            action +
            ".",
    );
    $("report").hidden = !res.report;
    if (changed && res.report) renderReport(res.report, res.digest);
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
        const run = await fetch(endpoint + "/run", {
          method: "POST",
          headers: { "X-StrategyLab": "1" },
          body: "",
        });
        if (!run.ok) throw new Error("Запуск не подтверждён.");
        $("issue").value = "";
      }
      const day = $("issue").value;
      const data = await fetch(
        endpoint + (day ? "?day=" + encodeURIComponent(day) : ""),
        { cache: "no-store" },
      );
      if (!data.ok) throw new Error("Не удалось получить выпуск.");
      const next = await data.json();
      if (next.report) {
        next.comparisonUrl =
          endpoint +
          "/comparison?day=" +
          encodeURIComponent(next.report.day) +
          "&digest=" +
          encodeURIComponent(next.digest);
        try {
          const match = await fetch(next.comparisonUrl, { cache: "no-store" });
          if (match.ok) {
            const comparison = await match.json();
            if (
              comparison.slate !== next.report.slate ||
              comparison.day !== next.report.decided
            )
              throw new Error();
            next.comparison = comparison;
            next.comparisonDigest =
              match.headers.get("ETag")?.replaceAll('"', "") ||
              comparison.report;
          } else if (match.status !== 404) throw new Error();
        } catch {
          next.comparisonError = true;
          retry = true;
        }
      }
      show(next);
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
        state?.report?.day === state?.dates?.[0]
          ? ""
          : state?.report?.day || "";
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
  $("filter").onchange = $("order").onchange = renderRows;
  $("clear").onclick = () => {
    $("filter").value = "all";
    $("search").value = "";
    renderRows();
    $("search").focus();
  };
  $("issue").onchange = $("reload").onclick = () => refresh();
  $("launch").onclick = () => refresh(true);
  addEventListener("hashchange", panel);
  panel();
  refresh();
}

const statuses = {
  debut: "Дебют",
  repeat: "То же правило",
  defend: "Защита",
  replace: "Замена",
};
const robust = (row) => row.result.violation === 0 && row.result.stressPct > 0;
function contender(asset, row) {
  const n = el("details"),
    ch = row.champion,
    g = ch.gene,
    rez = row.result;
  n.append(
    el("summary", asset),
    el("p", ch.formula.label),
    el(
      "p",
      (g.direction > 0 ? "По сигналу" : "Против сигнала") +
        " от " +
        num(g.level, 2) +
        " · стоп " +
        g.stop +
        " ATR · цель " +
        g.take +
        " ATR · трейлинг " +
        (g.trail || "выкл.") +
        " · до " +
        g.hold +
        " ч.",
    ),
    el(
      "p",
      "Сделки · лонг " +
        rez.longs +
        ", шорт " +
        (rez.trades - rez.longs) +
        ", прибыльных " +
        rez.wins +
        ". Цель за период — " +
        rez.target +
        ".",
    ),
    el(
      "p",
      "Расходы " +
        pct(rez.costsPct) +
        " · финансирование со знаком " +
        pct(rez.fundingPct) +
        " от начального капитала.",
    ),
    el(
      "p",
      "На обучении чемпион получил " +
        pct(ch.train.netPct) +
        ". В его финальном наборе Парето " +
        ch.frontSize +
        " вариантов.",
    ),
    el(
      "p",
      "Начало истории " +
        row.first +
        " · " +
        num(row.bars) +
        " ч · " +
        num(row.events) +
        " начислений · пропусков " +
        row.gaps +
        ".",
    ),
  );
  if (row.previousResult)
    n.append(
      el(
        "p",
        "Балл претендента " +
          num(row.challengeResult.score, 2) +
          ", действующего чемпиона " +
          num(row.previousResult.score, 2) +
          ". Сезонов подряд — " +
          row.tenure +
          ".",
      ),
    );
  return n;
}
function renderRows() {
  if (!state?.report) return;
  const term = $("search").value.trim().toUpperCase().replace(/USDT$/, ""),
    key = $("order").value,
    filter = $("filter").value;
  const all = Object.entries(state.report.rows);
  const rows = all.filter(
    ([a, r]) =>
      a.includes(term) &&
      {
        all: true,
        up: r.result.netPct > 0,
        stress: r.result.stressPct > 0,
        robust: robust(r),
        swap: r.reason === "replace",
        active: r.result.trades >= r.result.target,
      }[filter],
  );
  rows.sort(([a, r], [b, q]) =>
    key === "name"
      ? a.localeCompare(b)
      : key === "rank"
        ? r.rank - q.rank
        : (key === "drawdownPct" ? 1 : -1) * (r.result[key] - q.result[key]) ||
          r.rank - q.rank,
  );
  set(
    "found",
    rows.length
      ? "Показано " +
          rows.length +
          " из " +
          all.length +
          ". Место учитывает несколько показателей. Нажмите на контракт, чтобы открыть формулу."
      : "Нет подходящих контрактов.",
  );
  $("clear").hidden = !!rows.length;
  $("rows").hidden = !rows.length;
  table(
    "rows",
    [
      "Контракт",
      "Место",
      "Итог",
      "При стрессе",
      "Сделки",
      "Просадка",
      "Финансирование",
      "Сезон",
    ],
    rows.map(([a, r]) => [
      contender(a, r),
      num(r.rank),
      colored(r.result.netPct),
      colored(r.result.stressPct),
      num(r.result.trades),
      pct(r.result.drawdownPct),
      colored(r.result.fundingPct),
      statuses[r.reason],
    ]),
  );
}
function renderComparison(d, comparison) {
  $("comparisonBody").hidden = $("downloadComparison").hidden = !comparison;
  if (!comparison) {
    set(
      "comparisonStatus",
      state.comparisonError
        ? "Не удалось получить сравнение. Обновите страницу. Турнирный отчёт доступен."
        : "Сравнение ещё не опубликовано. Результаты турнира доступны в рейтинге.",
    );
    return;
  }
  const { ai, grid } = comparison.arms;
  const source = {
    model: "Локальная Qwen",
    mixed: "Смешанный режим",
    fallback: "Резервный алгоритм",
  }[ai.mode];
  set(
    "comparisonStatus",
    (comparison.comparisonIsAI
      ? "Оба решения приняла локальная модель. "
      : "Участвовал резервный алгоритм. Результат нельзя целиком приписать ИИ. ") +
      "Проверка каждой группы на " +
      Object.keys(d.rows).length +
      " контрактах за период сезона.",
  );
  const items = [
    ["Идей", (a) => num(a.ideas)],
    ["Дублей формул", (a) => num(a.duplicates)],
    ["Проверок", (a) => num(a.checks)],
    ["Повторов сигнала", (a) => num(a.behavioralDuplicates)],
    [
      "Со сделками",
      (a) => num(a.executable) + " · " + pct(a.executableShare * 100),
    ],
    ["Сделок", (a) => num(a.trades)],
    ["Выполнили ограничения", (a) => num(a.feasible)],
    ["Положительный итог", (a) => num(a.positive)],
    ["Время ЦП на проверку", (a) => num(a.cpuMsPerCheck, 3) + " мс"],
    [
      "Совпали при повторе",
      (a) => num(a.reproducible) + " · " + pct(a.reproducibleShare * 100),
    ],
  ];
  table(
    "comparisonRows",
    ["Показатель", source, "Плановый перебор"],
    items.map(([label, format]) => [label, format(ai), format(grid)]),
  );
  $("downloadComparison").href = state.comparisonUrl;
}
function renderReport(d, digest) {
  const rows = Object.values(d.rows),
    [a, first] = Object.entries(d.rows).find(([, r]) => r.rank === 1);
  const count = (fn) => rows.filter(fn).length,
    sum = (fn) => rows.reduce((acc, r) => acc + fn(r), 0);
  set("round", "Сезон №" + d.round);
  set("result", a + " · " + pct(first.result.netPct));
  set(
    "reason",
    "При двойных торговых расходах " +
      pct(first.result.stressPct) +
      ". Просадка с учётом открытых позиций " +
      pct(first.result.drawdownPct) +
      ". Результат отдельной стратегии.",
  );
  facts("totals", [
    ["Вариантов", num(d.trials)],
    ["Сделок", num(sum((r) => r.result.trades))],
    ["Замен", num(count((r) => r.reason === "replace"))],
  ]);
  set("period", "Проверка " + d.first + " — " + dayBefore(d.until) + " UTC");
  set(
    "scope",
    "По одному чемпиону на каждый из " + rows.length + " контрактов.",
  );
  const metrics = [
    ["Цель по сделкам", count((r) => r.result.trades >= r.result.target)],
    ["В плюсе", count((r) => r.result.netPct > 0)],
    ["В плюсе при стрессе", count((r) => r.result.stressPct > 0)],
    ["Стресс и ограничения", count(robust)],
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
  const [author, critic] = d.ideas.log;
  set(
    "agents",
    [author, critic]
      .map(
        (l) =>
          l.role +
          " — " +
          (l.mode === "model" ? "локальная Qwen" : "резервный алгоритм"),
      )
      .join(" · "),
  );
  table(
    "formulas",
    ["Индикатор", "Критик", "Претенденты"],
    d.ideas.formulas.map((f, i) => [
      f.label,
      { reduce: "Снизить второй вес", replace: "Заменить", keep: "Оставить" }[
        critic.choices[i]
      ] || critic.choices[i],
      num(count((r) => r.challenger.formula.label === f.label)),
    ]),
  );
  set(
    "years",
    "В архиве " +
      num(sum((r) => r.bars)) +
      " часовых свечей с " +
      rows.map((r) => r.first).sort()[0] +
      ", " +
      num(sum((r) => r.events)) +
      " фактических начислений и " +
      num(sum((r) => r.gaps)) +
      " пропусков. Начало ряда зависит от доступности контракта и ставок. Отбор завершён до " +
      d.first +
      " UTC.",
  );
  set(
    "proof",
    "Отбор · " +
      d.slate +
      "\nВыпуск · " +
      digest +
      "\nПредыдущий · " +
      (d.previous || "Первый выпуск") +
      (state.comparisonDigest ? "\nСравнение · " + state.comparisonDigest : ""),
  );
  $("download").href =
    "/api/league?download=true&day=" + encodeURIComponent(d.day);
  renderComparison(d, state.comparison);
  renderRows();
}
startLeague();
