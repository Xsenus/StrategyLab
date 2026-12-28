"use strict";
const $ = (id) => document.getElementById(id);
function node(tag, content, cls) {
  const n = document.createElement(tag);
  if (content != null) n.textContent = content;
  if (cls) n.className = cls;
  return n;
}
const put = (id, content) => ($(id).textContent = content);
const number = (x, n = 2) =>
  x.toLocaleString("ru-RU", {
    minimumFractionDigits: n,
    maximumFractionDigits: n,
  });
const pct = (x) => (x > 0 ? "+" : "") + number(x) + "%";
const signed = (x) =>
  node("span", pct(x), x < 0 ? "loss" : x > 0 ? "gain" : "");
const short = (k) => (k ? k.slice(0, 9) : "USDT");
const families = {
  strength: "Относительная сила",
  pairs: "Парный трейдинг",
  rotation: "Ротация",
};
const reasons = {
  initial: "Первое назначение",
  lagging: "Отставание от резерва",
  drawdown: "Порог просадки",
  inactive: "Длительное отсутствие сделок",
  cash: "Ожидание в USDT",
  recover: "Назначение из резерва",
  hold: "Без замены",
  insolvent: "Торговля прекращена",
};
let data,
  selected = "",
  timer,
  loading = false;
const activeTab = () =>
  ["front", "paper"].includes(location.hash.slice(1))
    ? location.hash.slice(1)
    : "checks";
function switchTab() {
  for (const b of document.querySelectorAll("[data-tab]")) {
    const yes = b.dataset.tab === activeTab();
    b.setAttribute("aria-pressed", String(yes));
    $(b.dataset.tab).hidden = !yes;
  }
}
for (const b of document.querySelectorAll("[data-tab]"))
  b.onclick = () => {
    history.replaceState(null, "", "#" + b.dataset.tab);
    switchTab();
  };
function facts(id, rows) {
  $(id).replaceChildren(
    ...rows.map(([name, value]) => {
      const cell = node("div");
      cell.append(node("span", name, "muted"), node("strong", value));
      return cell;
    }),
  );
}
function table(id, label, cols, rows, empty) {
  const wrap = $(id);
  wrap.replaceChildren();
  wrap.className = "";
  wrap.removeAttribute("role");
  wrap.removeAttribute("aria-label");
  wrap.removeAttribute("tabindex");
  if (!rows.length) {
    wrap.append(node("p", empty, "muted note"));
    return;
  }
  const t = node("table"),
    head = t.createTHead().insertRow(),
    body = t.createTBody();
  for (const col of cols) {
    const th = node("th", col);
    th.scope = "col";
    head.append(th);
  }
  for (const row of rows) {
    const tr = body.insertRow();
    for (const item of row) tr.insertCell().append(item);
  }
  wrap.className = "scroll";
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", label);
  wrap.tabIndex = 0;
  wrap.append(t);
}
function rule(row, label) {
  if (!row) return "Нет допуска";
  const details = node("details");
  details.append(
    node("summary", label || families[row.gene[0]]),
    node("p", row.name),
  );
  return details;
}
function review(r) {
  const { plan, study, review } = r,
    m = study.summary;
  const source = (d) =>
    d.mode === "model" ? "Qwen 2.5 · локально" : "Резервный алгоритм";
  put("planner", source(plan));
  put("reviewer", source(review));
  put(
    "goal",
    plan.objective === "stability"
      ? "Доходность в худшей четверти периода"
      : plan.goal,
  );
  put(
    "method",
    plan.focus +
      ". " +
      plan.population +
      " правил × " +
      plan.generations +
      " поколений × 4 окна.",
  );
  facts("funnel", [
    ["Проверено", m.trials],
    ["Фронт для счёта", m.front],
    ["Прошли отбор", m.passed],
  ]);
  put("finding", review.problem);
  put("next", "Следующий шаг · " + review.action + ".");
  facts("rejections", [
    ["Мало циклов", m.idle],
    ["Не прошли стресс", m.fragile],
    ["Просадка >30%", m.highRisk],
  ]);
  put("passed", "Прибыль при двойных издержках · " + m.robust + " из 3");
  table(
    "holdouts",
    "Проверочные окна",
    [
      "Период",
      "Правило",
      "Доход",
      "Расходы ×2",
      "Просадка",
      "Исполнения",
      "Равные доли",
    ],
    study.windows
      .filter((w) => w.test)
      .map((w) => {
        const t = w.test,
          s = t.strategy;
        return [
          t.first + " — " + t.last,
          rule(w.winner),
          s ? signed(s.netPct) : "—",
          s ? signed(s.stressPct) : "—",
          s ? number(s.ddPct) + "%" : "—",
          s?.fills ?? 0,
          signed(t.equal.netPct),
        ];
      }),
  );
  put(
    "footnote",
    "Окон со сделками — " +
      m.active +
      " из 3, прибыльных — " +
      m.profitable +
      ". Последнее окно используется только для обучения кандидатов для виртуального счёта.",
  );
  const width = (x) => Math.log1p(Math.abs(x));
  const peak = Math.max(
    1,
    ...study.cycles.flatMap((y) => [
      width(y.trend.netPct),
      width(y.hold.netPct),
    ]),
  );
  $("years").replaceChildren(
    ...study.cycles.map((y) => {
      const row = node("div", null, "year");
      row.append(node("strong", y.year));
      for (const key of ["trend", "hold"]) {
        const n = y[key].netPct,
          track = node("span", null, "axis"),
          bar = node("span", null, key);
        bar.style.width = (50 * width(n)) / peak + "%";
        bar.style[n < 0 ? "right" : "left"] = "50%";
        track.append(bar);
        const value = signed(n);
        value.prepend(
          node("span", key === "trend" ? "Средняя · " : "Удержание · ", "sr"),
        );
        row.append(track, value);
      }
      return row;
    }),
  );
}
function front() {
  const i = Number($("window").value),
    w = data.report.study.windows[i];
  const list = w.result.trials;
  facts(
    "families",
    Object.entries(families).map(([k, label]) => [
      label,
      list.filter((t) => t.gene[0] === k).length,
    ]),
  );
  table(
    "pareto",
    "Результаты финального фронта",
    [
      "Правило",
      "Поколение",
      "Доход",
      "Просадка",
      "Устойчивость",
      "Расходы ×2",
      "Циклы",
      "Отбор",
    ],
    w.front.map((r) => {
      const m = r.metrics;
      return [
        rule(r, "№" + r.id + " · " + families[r.gene[0]]),
        r.generation,
        signed(m.netPct),
        number(m.ddPct) + "%",
        signed(m.stability),
        signed(m.stressPct),
        m.cycles,
        r.id === w.winner?.id
          ? node("strong", w.test ? "Выбрано" : "Первый кандидат", "gain")
          : r.eligible
            ? "Допуск"
            : "Отклонено",
      ];
    }),
    "На финальном фронте нет правил с двумя завершёнными циклами.",
  );
  put(
    "evolutionNote",
    "Для допуска нужны два цикла, положительная доходность при обычных и двойных расходах и просадка не выше 30%. Выбранный вариант финального обучения попадает в резерв. Действующее правило меняется только по результатам виртуальной торговли.",
  );
}
function ledger(p) {
  const a = p.account,
    active = p.pool[p.active];
  put("lastClose", "Свеча за " + p.last + " UTC");
  facts("ledger", [
    ["Капитал, USDT", number(a.equity)],
    ["Равные доли, USDT", number(p.equal.equity)],
    ["Макс. просадка", number(a.ddPct) + "%"],
    ["Исполнения", a.fills],
  ]);
  put(
    "activeRule",
    active
      ? "Правило " + short(p.active) + " · " + families[active.gene[0]]
      : "Резерв в USDT",
  );
  put(
    "activeDescription",
    active?.name ?? "Нет действующего правила. Целевые доли монет равны нулю.",
  );
  put(
    "statusText",
    reasons[p.reason] +
      " · обработано закрытий после прогрева " +
      p.steps +
      ". Суммарные издержки " +
      number(a.slipPaid + a.feePaid + a.borrowPaid) +
      " USDT.",
  );
  table(
    "targets",
    "Позиции и цели",
    ["Монета", "Цена, USDT", "Позиция, USDT", "Цель на следующее закрытие"],
    Object.keys(p.pending).map((k) => {
      const px = Number(p.bars[k].at(-1).close);
      return [
        k,
        number(px, px < 10 ? 5 : 2),
        number(px * a.positions[k]),
        pct(p.pending[k] / 100),
      ];
    }),
  );
  table(
    "pool",
    "Резервные счета",
    ["Наблюдение", "Роль", "С даты", "Исполнения", "Доход за 10 дней"],
    Object.values(p.pool).map((s) => {
      const path = s.equity;
      return [
        rule(s, short(s.key) + " · " + families[s.gene[0]]),
        p.active === s.key
          ? "Параллельный счёт"
          : s.key in p.banned
            ? "Пауза"
            : "Резерв",
        s.since,
        s.account.fills,
        path.length > 10 && path.at(-11)
          ? signed(100 * (path.at(-1) / path.at(-11) - 1))
          : "Сбор данных",
      ];
    }),
    "Пока нет допущенных кандидатов.",
  );
  table(
    "switches",
    "Назначения",
    ["Свеча", "Было", "Стало", "Причина", "Капитал, USDT"],
    [...p.decisions]
      .reverse()
      .map((d) => [
        d.day,
        short(d.old),
        short(d.new),
        reasons[d.reason],
        number(d.equity),
      ]),
    "Назначений ещё нет.",
  );
  table(
    "fills",
    "Исполнения",
    ["Свеча", "Монета", "Операция", "Количество", "Цена", "Комиссия"],
    [...p.events]
      .reverse()
      .map((t) => [
        t.day,
        t.asset,
        t.action === "BUY" ? "Покупка" : "Продажа",
        number(t.quantity, 6),
        number(t.price, 6),
        number(t.fee, 4),
      ]),
    "Исполнений пока нет. Новая цель может исполниться только после следующего дневного закрытия.",
  );
}
function render(res) {
  const changed = res.digest !== data?.digest;
  data = res;
  $("report").hidden = !res.report;
  $("blank").hidden = !!res.report || res.running;
  const done = res.dates.includes(res.today);
  put(
    "calendar",
    (res.scheduled
      ? "По расписанию в 07:15 · Новосибирск"
      : "Расписание не настроено") +
      " · " +
      (res.model ? "Модель доступна" : "Резервный режим"),
  );
  put(
    "loading",
    !res.enabled
      ? "В тестовой среде директор отключён."
      : res.running
        ? "Выполняется исследование. После завершения выпуск появится здесь."
        : res.failed
          ? "Цикл не завершён. Проверьте доступ к котировкам и журнал."
          : res.report
            ? "Выпуск за " +
              res.report.day +
              " UTC" +
              (!done ? " · Сегодняшний отчёт ещё не готов." : "")
            : "",
  );
  $("loading").classList.toggle("bad", res.failed);
  $("startDay").disabled = !res.enabled || done || res.running;
  put(
    "startDay",
    res.running
      ? "Выполняется…"
      : done
        ? "Сегодня выполнено"
        : "Запустить за сегодня",
  );
  $("issue").disabled = !res.dates.length;
  const options = [
    new Option("Последний", ""),
    ...res.dates.map((d) => new Option(d, d)),
  ];
  $("issue").replaceChildren(...options);
  $("issue").value = selected;
  if (!changed || !res.report) return;
  const r = res.report;
  review(r);
  $("window").replaceChildren(
    ...r.study.windows.map((w, i) => new Option(w.first + " — " + w.last, i)),
  );
  $("window").value = String(r.study.windows.length - 1);
  front();
  ledger(r.paper);
  const list = Object.entries(r.study.coverage);
  put(
    "coverage",
    number(
      list.reduce((n, [, s]) => n + s.bars, 0),
      0,
    ) + " дневных наблюдений",
  );
  table(
    "sources",
    "Снимки истории",
    ["Источник", "Начало", "Конец", "Активы", "Дневные строки"],
    list
      .sort((a, b) => a[1].first.localeCompare(b[1].first))
      .map(([k, s]) => [
        k === "cycles" ? "Bitstamp · USD" : "Binance · USDT",
        s.first,
        s.last,
        s.assets.length,
        number(s.bars, 0),
      ]),
  );
  put(
    "proof",
    "SHA-256 выпуска · " +
      res.digest +
      "\nИстория · " +
      r.snapshot +
      "\nПлан · " +
      r.plan.promptHash +
      "\nРазбор · " +
      r.review.promptHash +
      "\nПлатных обращений · " +
      r.plan.paidCalls,
  );
  switchTab();
}
async function load(post = false) {
  if (loading) return;
  loading = true;
  clearTimeout(timer);
  $("reload").disabled = $("issue").disabled = $("startDay").disabled = true;
  let retry = false;
  try {
    if (post) {
      put("loading", "Запускаем исследование…");
      const result = await fetch("/api/director/run", {
        method: "POST",
        headers: { "X-StrategyLab": "1" },
        body: "",
      });
      if (!result.ok)
        throw new Error(
          result.status === 409
            ? "Очередь остановлена или расчёт уже идёт."
            : "Запуск не подтверждён.",
        );
      selected = "";
    }
    const response = await fetch(
      "/api/director" +
        (selected ? "?day=" + encodeURIComponent(selected) : ""),
      { cache: "no-store" },
    );
    if (!response.ok) throw new Error("Не удалось получить выпуск.");
    render(await response.json());
  } catch (e) {
    put(
      "loading",
      e.message +
        " Показаны последние загруженные данные. Можно повторить обновление.",
    );
    $("loading").classList.add("bad");
    $("issue").disabled = !data?.dates?.length;
    $("issue").value =
      data?.report?.day === data?.dates?.[0] ? "" : (data?.report?.day ?? "");
    selected = $("issue").value;
    retry = true;
  } finally {
    $("reload").disabled = false;
    loading = false;
    if (retry || data?.running)
      timer = setTimeout(() => load(), retry ? 15000 : 4000);
  }
}
$("issue").onchange = () => {
  selected = $("issue").value;
  load();
};
$("window").onchange = front;
$("reload").onclick = () => load();
$("startDay").onclick = () => load(true);
$("download").onclick = () => {
  const a = node("a");
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify(data.report, null, 2)], {
      type: "application/json",
    }),
  );
  a.download = "StrategyLab-director-" + data.report.day + ".json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
};
addEventListener("hashchange", switchTab);
load();
