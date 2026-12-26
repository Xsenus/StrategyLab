"use strict";
(() => {
  const byId = id => document.getElementById(id);
  const { review, inputs, runs, columns } = JSON.parse(byId("data").textContent);
  const demo = review.scope === "demo";
  const start = review.history.warmupDays;
  const actions = { BUY: "Покупка", SELL: "Продажа", BLOCKED: "Нет объёма", MARK: "Только оценка", NONE: "Без сделки" };
  const formatter = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const num = value => formatter.format(value);
  const signed = value => (value > 0 ? "+" : "") + num(value);
  const ruleId = m => m.rule + "-" + m.lookback;
  const ruleName = m => ({sma: "SMA · " + m.lookback + " дн.", momentum: "Моментум · " + m.lookback + " дн.",
    hold: "Удержание", cash: "Только USDT"})[m.rule];
  const rowAt = (r, i) => Object.fromEntries(columns.map((key, k) => [key, r.rows[i][k]]));
  const dayAt = i => source.candles[start + i][0];
  const put = (id, value) => { byId(id).textContent = value; };
  function element(tag, value, style) {
    const result = document.createElement(tag);
    result.textContent = value;
    if (style) result.className = style;
    return result;
  }
  function facts(items) {
    const list = document.createElement("dl");
    for (const [key, value] of items) list.append(element("dt", key), element("dd", value));
    return list;
  }
  function populate(id, pairs) {
    byId(id).replaceChildren(...Array.from(new Map(pairs), ([v, label]) => new Option(label, v)));
  }

  let run, source, metrics, ledger, hold, day, worst, chartLeft, chartWidth;
  const chart = byId("chart");
  const last = runs[0].rows.length - 1;
  byId("cursor").max = last;
  put("origin", demo ? "DEMO · искусственные данные" : "Происхождение цен не подтверждено");
  if (review.lean.status === "MATCH") {
    put("lean", "Журналы LEAN совпали");
    byId("lean").className = "match";
  } else put("lean", "LEAN не проверялся");
  put("notice", demo ? "Свечи созданы для учебного расчёта StrategyLab. Значения не описывают реальный рынок." :
    "Только для личного исследования. " + (review.rights.status === "DECLARED" ?
      "Binance Vision · " + review.rights.license + " · " + review.rights.terms : "Атрибуция неполна.") +
      " Право хранения и использования данных проверяет владелец.");
  populate("symbol", runs.map(({metrics: m}) => [m.symbol, m.symbol]));
  populate("rule", runs.map(({metrics: m}) => [ruleId(m), ruleName(m)]));
  populate("fee", runs.map(({metrics: m}) => [m.cost_bps, m.cost_bps + " б.п. · " + num(m.cost_bps / 100) + " %"]));

  function metric(title, value, label, target, sign = 0) {
    const button = element("button", "", "metric");
    button.append(element("b", title), element("strong", value, sign > 0 ? "positive" : sign < 0 ? "negative" : ""),
      element("small", label + " →"));
    button.onclick = () => selectDay(target);
    return button;
  }
  function selectRun() {
    const pair = byId("symbol").value, fee = Number(byId("fee").value);
    const matches = m => m.symbol === pair && m.cost_bps === fee;
    run = runs.find(({metrics: m}) => matches(m) && ruleId(m) === byId("rule").value);
    const reference = runs.find(({metrics: m}) => matches(m) && m.rule === "hold");
    source = inputs[pair];
    metrics = run.metrics;
    ledger = run.rows.map((_, i) => rowAt(run, i));
    hold = reference.rows.map((_, i) => rowAt(reference, i).equity);
    worst = ledger.reduce((j, row, i) => ledger[j].drawdown_pct >= row.drawdown_pct ? j : i, 0);
    const events = ledger.flatMap((row, i) => row.action === "NONE" ? [] :
      [[i, dayAt(i) + " · " + actions[row.action]]]);
    populate("event", [["", "Выберите событие"], ...events]);
    put("count", "Исполнено — " + metrics.fills + " · Заблокировано — " + ledger.filter(r => r.action === "BLOCKED").length);
    put("legend", ruleName(metrics));
    byId("metrics").replaceChildren(
      metric("Итог, USDT", num(ledger[last].equity), dayAt(last), last),
      metric("Доходность", signed(metrics.net_pct) + " %", "За весь период", last, metrics.net_pct),
      metric("К удержанию", signed(metrics.vs_hold_pp) + " п.п.", "Сравнить итог", last, metrics.vs_hold_pp),
      metric("Макс. просадка", num(metrics.max_dd_pct) + " %", dayAt(worst), worst)
    );
    selectDay(day ?? events[0][0]);
  }

  function draw() {
    const width = chart.clientWidth, height = chart.clientHeight;
    if (!width || !height) return;
    chart.replaceChildren();
    function svg(tag, attributes, text) {
      const node = document.createElementNS(chart.namespaceURI, tag);
      for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
      if (text !== undefined) node.textContent = text;
      chart.append(node);
    }
    const equity = ledger.map(r => r.equity);
    const lo = Math.min(...equity, ...hold, 10000), hi = Math.max(...equity, ...hold, 10000);
    const pad = Math.max((hi - lo) * 0.05, 1);
    const label = n => n.toLocaleString("ru-RU", {maximumFractionDigits: 0, notation: hi > 999999 ? "compact" : "standard"});
    chartLeft = Math.max(52, label(hi + pad).length * 8 + 9);
    chartWidth = width - chartLeft - 12;
    chart.parentNode.style.setProperty("--left", (chartLeft - 8) + "px");
    const x = i => chartLeft + chartWidth * i / last;
    const y = v => 12 + (hi + pad - v) / (hi - lo + pad * 2) * (height - 24);
    for (let k = 0; k <= 4; k++) {
      const v = lo - pad + k * (hi - lo + 2 * pad) / 4;
      svg("line", {x1: x(0), x2: x(last), y1: y(v), y2: y(v), stroke: "#e3e7f1"});
      svg("text", {x: x(0) - 10, y: y(v) + 4, fill: "#52637e", "text-anchor": "end", "font-size": 12}, label(v));
    }
    for (const [values, stroke, dash] of [[equity, "#2a50ce", "none"], [hold, "#70819c", "6 4"]]) {
      const points = values.map((v, i) => x(i).toFixed(2) + "," + y(v).toFixed(2)).join(" ");
      svg("polyline", {points, fill: "none", stroke, "stroke-width": 2, "stroke-dasharray": dash});
    }
    const captionX = Math.max(x(0) + 47, Math.min(x(last) - 47, x(day)));
    svg("line", {x1: x(day), x2: x(day), y1: 5, y2: height - 3, stroke: "#52637e", "stroke-dasharray": "3 3"});
    const top = Math.min(y(hold[day]), y(equity[day])) > 42 ? 6 : height - 30;
    svg("rect", {x: captionX - 47, y: top, width: 94, height: 23, rx: 6, fill: "#1d3053"});
    svg("text", {x: captionX, y: top + 16, "font-size": 12, "text-anchor": "middle", fill: "#fff"}, dayAt(day));
    for (const [v, color] of [[hold[day], "#70819c"], [equity[day], "#2a50ce"]]) {
      svg("circle", {cx: x(day), cy: y(v), r: 5, stroke: "white", "stroke-width": 2, fill: color});
    }
  }

  // daily-v1 supplies up to twelve decimal places. Do not round a strict
  // comparison to a browser float, particularly near equality with the SMA.
  function scaled(close) {
    const [whole, fraction = ""] = close.split(".");
    return BigInt(whole + fraction.padEnd(12, "0"));
  }
  function decimal(value) {
    const digits = String(value).padStart(13, "0");
    return (digits.slice(0, -12) + "." + digits.slice(-12)).replace(/\.?0+$/, "");
  }
  function explainSignal(i, signal) {
    const n = metrics.lookback, bars = source.candles, close = bars[i][1];
    const decision = signal ? " > " : " ≤ ";
    if (metrics.rule === "sma") {
      const first = i + 1 - n;
      const sum = bars.slice(first, i + 1).reduce((total, b) => total + scaled(b[1]), 0n);
      return close + " × " + n + decision + decimal(sum) + " (сумма закрытий с " + bars[first][0] + " по " + bars[i][0] + ").";
    }
    if (metrics.rule === "momentum") {
      const prior = bars[i - n];
      return close + decision + prior[1] + " (закрытие за " + prior[0] + ").";
    }
    return metrics.rule === "cash" ? "Постоянная цель — хранить USDT." : "Постоянная цель — удерживать актив.";
  }
  function provenance(i) {
    const [date, close, volume] = source.candles[i];
    const archive = source.archives[date.slice(0, 7)];
    return {date, close, volume, archive, archiveLine: Number(date.slice(-2)), sourceLine: i + 2};
  }
  function showProof(name, proof) {
    const {date, close, volume, archive, archiveLine, sourceLine} = proof;
    return [element("h3", name + " · " + date), facts([
      ["Цена и объём", close + " USDT · " + volume + " " + metrics.symbol.slice(0, 3)],
      ["Исходный CSV", archive.member + " · строка " + archiveLine],
      ["Локальный архив", archive.file],
      ...(!demo ? [["Адрес из описи", archive.url]] : []),
      ["SHA-256 архива", archive.sha256],
      ["Получен", archive.ingestedUtc],
      ["Строка снимка", source.file + " · строка " + sourceLine]
    ])];
  }
  function card(title, value, text) {
    const box = element("div", "", "step");
    box.append(element("h3", title), element("strong", value), element("p", text));
    return box;
  }
  function selectDay(i) {
    if (!Number.isInteger(i) || i < 0 || i > last) return;
    day = i;
    const r = ledger[i], index = start + day;
    const signal = provenance(index - 1), execution = provenance(index);
    const m = metrics, end = ledger[last].equity, rate = m.cost_bps / 10000;
    const peak = Math.max(10000, ...ledger.slice(0, i + 1).map(row => row.equity));
    byId("cursor").value = i;
    byId("cursor").setAttribute("aria-valuetext", execution.date + " UTC");
    byId("day").value = execution.date;
    byId("prev").disabled = day === 0;
    byId("next").disabled = day === last;
    byId("event").value = r.action === "NONE" ? "" : String(i);
    const rule = explainSignal(index - 1, r.signal);
    const messages = {
      BUY: "Сумма покупки равна остатку USDT до сделки, делённому на (1 + ставка).",
      SELL: "Продана вся позиция по цене закрытия. Из выручки вычтены расходы.",
      BLOCKED: "Нулевой объём. Сохранилась прежняя позиция.",
      MARK: "Последний день. Позиция оценена по закрытию без сделки.",
      NONE: "Позиция уже совпадала с целью."
    };
    const signalLabel = r.signal ? "Держать " + m.symbol.slice(0, 3) : "Держать USDT";
    byId("detail").replaceChildren(
      card("Сигнал · " + signal.date, signalLabel, rule),
      card("Закрытие · " + execution.date, actions[r.action], messages[r.action] + " Цена " + execution.close + " USDT."),
      card("После закрытия", num(r.equity) + " USDT", "Удержание " + num(hold[i]) + " USDT. Просадка " + num(r.drawdown_pct) + " %.")
    );
    const formulas = [
      ["Параметры", m.symbol + " · " + ruleName(m) + " · прогрев " + start + " дней · задержка 1 день · UTC"],
      ["Расходы за день", num(r.notional) + " × " + String(rate).replace(".", ",") + " ≈ " + num(r.cost) + " USDT"],
      ["Капитал за день", "Остаток + количество × цена = " + num(r.cash) + " + " + r.quantity + " × " + execution.close + " ≈ " + num(r.equity) + " USDT"],
      ["Просадка за день", "(1 − капитал / максимум с учётом старта) × 100 ≈ (1 − " + num(r.equity) + " / " + num(peak) + ") × 100 ≈ " + num(r.drawdown_pct) + " %"],
      ["Макс. просадка", "Максимум дневных просадок за период — " + num(m.max_dd_pct) + " % (" + dayAt(worst) + ")."],
      ["Доходность за период", "(итог / старт − 1) × 100 ≈ (" + num(end) + " / 10 000 − 1) × 100 ≈ " + signed(m.net_pct) + " %"],
      ["К удержанию", "Разница доходностей при одинаковых расходах ≈ (" + num(end) + " − " + num(hold[last]) + ") / 10 000 × 100 ≈ " + signed(m.vs_hold_pp) + " п.п."],
      ["С условным выходом", m.liquidated_pct == null ? "Недоступно из-за нулевого объёма." :
        "При продаже открытой позиции на последнем закрытии с расходами — " + signed(m.liquidated_pct) + " %."],
    ];
    byId("formulas").replaceChildren(facts(formulas));
    byId("sources").replaceChildren(...showProof("Сигнал", signal), ...showProof("Исполнение или оценка", execution),
      element("h3", "Версия расчёта"), facts([
        ["Автор исходных данных", source.author ?? "Не указан в описи"],
        ["Автор изменения", "Не указан в отчёте"],
        ["Публикация данных", demo ? "Учебная генерация" : "Дата публикации поставщиком неизвестна"],
        ["Создание версии", source.createdUtc], ["Версия данных", review.dataset],
        ["SHA-256 source.csv", source.sourceSha256], ["Манифест отчёта", review.history.report],
        ...Object.entries(review.history.files),
        ...(review.lean.status === "MATCH" ? [["Сравнение LEAN", review.lean.comparison]] : [])
      ]));
    const lines = {results: run.resultLine, trace: run.traceLine + day, trades: r.tradeLine};
    put("line", "results.csv · " + lines.results + "   /   trace.csv · " + lines.trace +
      (lines.trades ? "   /   trades.csv · " + lines.trades : "   /   без исполнения"));
    byId("download").onclick = () => {
      const evidence = {schema: "m1-day-v1", review, metrics, lines, signal, rule, execution, account: r,
        source: source.file, sourceSha256: source.sourceSha256, author: source.author,
        publicationUtc: source.publicationUtc, hold: hold[i], peak, formulas};
      const data = new Blob([JSON.stringify(evidence, null, 2) + "\n"], {type: "application/json"});
      const link = document.createElement("a");
      link.href = URL.createObjectURL(data);
      link.download = ["M1", demo ? "DEMO" : "unverified", m.symbol.slice(0, 3), ruleId(m), m.cost_bps, execution.date].join("-") + ".json";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    };
    draw();
  }
  ["symbol", "rule", "fee"].forEach(id => { byId(id).onchange = selectRun; });
  byId("cursor").oninput = e => selectDay(e.target.valueAsNumber);
  byId("prev").onclick = () => selectDay(day - 1);
  byId("next").onclick = () => selectDay(day + 1);
  byId("event").onchange = e => {
    if (e.target.value) selectDay(Number(e.target.value));
  };
  byId("day").onchange = e => {
    const idx = source.candles.findIndex(b => b[0] === e.target.value) - start;
    if (idx >= 0) selectDay(idx);
    else e.target.value = dayAt(day);
  };
  chart.onclick = e => {
    const fraction = (e.clientX - chart.getBoundingClientRect().left - chartLeft) / chartWidth;
    selectDay(Math.min(last, Math.max(0, Math.round(fraction * last))));
  };
  selectRun();
  new ResizeObserver(draw).observe(chart);
})();
