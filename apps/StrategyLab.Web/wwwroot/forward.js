"use strict";
const model = {
  cat: "CatBoost",
  light: "LightGBM",
  mean: "Среднее моделей",
  off: "Без ML",
};
const why = {
  train_count: "Мало сделок на обучении",
  train_return: "Нет прибыли в обоих сценариях обучения",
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
function rule(asset, r) {
  const g = r.winner,
    t = r.train,
    s = r.test,
    m = r.statistics;
  const n = el("details");
  n.append(
    el("summary", asset),
    el(
      "p",
      r.blocked.length
        ? r.blocked.map((key) => why[key]).join(". ") + "."
        : "Все условия выполнены.",
    ),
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
    el("p", "Код правила · " + r.key.slice(0, 16)),
  );
  return n;
}
function renderRows() {
  if (!state?.report) return;
  const term = $("search").value.trim().toUpperCase().replace(/USDT$/, ""),
    key = $("order").value,
    filter = $("filter").value;
  const all = Object.entries(state.report.review.rows);
  const rows = all.filter(
    ([a, r]) =>
      a.includes(term) &&
      {
        all: true,
        up: r.test.netPct > 0,
        stress: r.test.stressPct > 0,
        ok: !r.blocked.length,
        blocked: !!r.blocked.length,
      }[filter],
  );
  rows.sort(
    ([a, r], [b, q]) =>
      (key === "name"
        ? 0
        : (key === "drawdownPct" ? 1 : -1) * (r.test[key] - q.test[key])) ||
      a.localeCompare(b),
  );
  set(
    "found",
    rows.length
      ? "Показано " +
          rows.length +
          " из " +
          all.length +
          ". Сделки и просадка приведены за период проверки."
      : "Нет подходящих контрактов.",
  );
  $("clear").hidden = !!rows.length;
  $("rows").hidden = !rows.length;
  table(
    "rows",
    [
      "Контракт",
      "Проверка",
      "Позиция",
      "Сделки",
      "При стрессе",
      "Просадка",
      "Обучение",
      "Допуск",
    ],
    rows.map(([a, r]) => [
      rule(a, r),
      colored(r.test.netPct),
      r.winner.side === 1 ? "Лонг" : "Шорт",
      num(r.test.trades),
      colored(r.test.stressPct),
      pct(r.test.drawdownPct),
      colored(r.train.netPct),
      r.blocked.length ? "Нет" : "Да",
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
  $("fills").hidden = !p.fills.length;
  set(
    "noFills",
    p.fills.length ? "" : "За этот выпуск виртуальных сделок нет.",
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
      "Результат, USDT",
    ],
    p.fills.map((f) => [
      f.asset,
      new Date(f.time * 1000).toISOString().slice(0, 16).replace("T", " "),
      String(f.entry),
      String(f.exit),
      num(f.bars),
      exits[f.reason],
      num(f.pnl, 2),
    ]),
  );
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
  renderRows();
}
startDaily(
  "/api/forward",
  "EnableForward",
  "Ежедневно после команды исследований",
);
