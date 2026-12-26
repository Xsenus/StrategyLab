"use strict";
(() => {
  const el = id => document.getElementById(id);
  const {summary, columns, rows} = JSON.parse(el("data").textContent);
  const rules = {cash: "Только USDT", hold: "Удержание", sma20: "SMA 20"};
  const actions = {BUY: "Покупка", SELL: "Продажа", BLOCKED: "Нулевой объём", NONE: "Без сделки", MARK: "Оценка"};
  const modes = {equity: "Капитал, USDT", drawdown_pct: "Просадка, %", cost: "Расходы за день, USDT"};
  const formatter = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const num = value => formatter.format(Number(value));
  const put = (id, value) => { el(id).textContent = value; };
  function tag(name, text, style) {
    const node = document.createElement(name);
    node.textContent = text;
    if (style) node.className = style;
    return node;
  }
  function display(id, values) {
    const dl = document.createElement("dl");
    for (const [name, value] of values) dl.append(tag("dt", name), tag("dd", value));
    el(id).replaceChildren(dl);
  }
  function block(title, value, sub) {
    const card = tag("div", "", "step");
    card.append(tag("h3", title), tag("strong", value), tag("small", sub));
    return card;
  }
  function pressed(id, test) {
    for (const button of el(id).querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(test(button)));
    }
  }
  let account, records, cut, chartLeft, chartWidth;
  let metric = "equity", day = 365;
  const chart = el("chart");
  const checkpoint = () => account.checkpoint.last_day;
  for (const pair of new Set(summary.accounts.map(item => item.symbol))) {
    const button = tag("button", pair);
    button.onclick = () => choosePair(pair, account.rule);
    el("pairs").append(button);
  }
  for (const button of el("series").children) {
    button.onclick = () => {
      metric = button.dataset.mode;
      pressed("series", b => b === button);
      draw();
    };
  }

  function choosePair(pair, rule) {
    pressed("pairs", button => button.textContent === pair);
    el("accounts").replaceChildren();
    for (const item of summary.accounts.filter(a => a.symbol === pair)) {
      const button = tag("button", "", "step");
      button.dataset.rule = item.rule;
      button.append(tag("b", rules[item.rule]), tag("strong", num(item.finalEquity)),
        tag("small", "Исполнено — " + item.fills + " · Пропуски — " + item.blocked),
        tag("small", "Расходы " + num(item.costs) + " · Просадка " + num(item.maxDrawdownPct) + " %"));
      button.onclick = () => select(item);
      el("accounts").append(button);
    }
    select(summary.accounts.find(item => item.symbol === pair && item.rule === rule));
  }
  function select(item) {
    account = item;
    pressed("accounts", b => b.dataset.rule === item.rule);
    records = rows[item.stream].map(values => Object.fromEntries(columns.map((key, i) => [key, values[i]])));
    cut = item.checkpoint.days - 1;
    display("evidence", [
      ["Решение", summary.decision + " · доступ к закрытому периоду не выдавался"],
      ["Паспорт", summary.packet], ["Квитанция", summary.receipt], ["Снимок", summary.dataset],
      ["Опись репетиции", summary.rehearsalSha256], ["Манифест M1", summary.report],
      ["SHA-256 trace.csv", summary.traceSha256], ["Сравнение LEAN", summary.comparison],
      ["Опись счетов", summary.controlsSha256], ["Счёт", item.stream],
      ["Журнал на " + checkpoint(), item.checkpoint.head], ["Сверка на " + checkpoint(), item.checkpoint.digest],
      ["Полный журнал", item.head], ["Итоговая сверка", item.digest]
    ]);
    selectDay(day);
  }

  function draw() {
    if (!records || !chart.clientWidth) return;
    const width = chart.clientWidth, height = chart.clientHeight;
    chart.replaceChildren();
    function svg(tag, attrs, label) {
      const s = document.createElementNS(chart.namespaceURI, tag);
      for (const [key, value] of Object.entries(attrs)) s.setAttribute(key, value);
      if (label) s.textContent = label;
      chart.append(s);
    }
    const values = records.map(r => Number(r[metric]));
    const low = Math.min(...values), high = Math.max(...values);
    const padding = Math.max(metric === "equity" ? 10 : 0.1, (high - low) * 0.06);
    const min = Math.max(low - padding, 0), max = high + padding;
    const format = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: max - min < 1 ? 3 : 1});
    chartLeft = Math.max(52, format.format(max).length * 8 + 16);
    chartWidth = width - chartLeft - 12;
    chart.parentNode.style.setProperty("--left", (chartLeft - 8) + "px");
    const x = i => chartLeft + chartWidth * i / (values.length - 1);
    const y = v => 12 + (max - v) * (height - 24) / (max - min);
    const finish = values.length - 1;
    for (let i = 0; i <= 4; i++) {
      const v = min + i * (max - min) / 4;
      svg("line", {x1: x(0), x2: x(finish), y1: y(v), y2: y(v), stroke: "#e3e8f1"});
      svg("text", {x: chartLeft - 8, y: y(v) + 4, fill: "#52637e", "text-anchor": "end", "font-size": 12}, format.format(v));
    }
    const points = values.map((v, i) => x(i).toFixed(2) + "," + y(v).toFixed(2));
    for (const [from, to, stroke] of [[0, cut + 1, "#2a50ce"], [cut, points.length, "#057963"]]) {
      svg("polyline", {points: points.slice(from, to).join(" "), stroke, fill: "none", "stroke-width": 2.4});
    }
    svg("line", {x1: x(cut), x2: x(cut), y1: 4, y2: height - 5, stroke: "#52637e", "stroke-dasharray": "4 4"});
    svg("line", {x1: x(day), x2: x(day), y1: 4, y2: height - 5, stroke: "#192b50"});
    svg("circle", {cx: x(day), cy: y(values[day]), r: 5, fill: "#192b50", stroke: "white", "stroke-width": 2});
    put("subtitle", modes[metric]);
    chart.setAttribute("aria-label", [account.symbol, rules[account.rule], modes[metric], records[day].day, num(values[day])].join(" · "));
  }

  function selectDay(i) {
    if (!Number.isInteger(i) || i < 0 || i >= records.length) return;
    day = i;
    const row = records[i];
    el("day").value = row.day;
    el("cursor").value = day;
    el("cursor").setAttribute("aria-valuetext", row.day + " UTC");
    el("previous").disabled = i === 0;
    el("next").disabled = i === records.length - 1;
    put("date", row.day + " · " + (day <= cut ? "Из копии" : "После восстановления"));
    const delta = Math.abs(Number(row.equity) - Number(row.m1_equity));
    el("numbers").replaceChildren(
      block("Виртуальный счёт", num(row.equity) + " USDT", account.symbol + " · " + rules[account.rule]),
      block("Исходный M1", num(row.m1_equity) + " USDT", "trace.csv · строка " + row.line),
      block("Разница по модулю", delta ? delta.toExponential(3) : "0", "USDT · в пределах допуска"));
    display("details", [
      ["Сигнал от " + row.signal_day, row.target ? "Держать " + account.symbol.slice(0, 3) : "Держать USDT"],
      ["Действие", actions[row.action] + " · цена закрытия " + row.close + " USDT"],
      ["Количество", row.quantity], ["Денежный остаток", row.cash + " USDT"],
      ["Расходы за день", row.cost + " USDT"], ["Просадка за день", num(row.drawdown_pct) + " %"],
      ["Капитал в журнале", row.equity + " USDT"], ["Капитал в M1", row.m1_equity + " USDT"]
    ]);
    put("line", "День " + (day + 1) + " из " + records.length + " · UTC");
    draw();
  }
  el("cursor").oninput = event => selectDay(event.target.valueAsNumber);
  el("previous").onclick = () => selectDay(day - 1);
  el("next").onclick = () => selectDay(day + 1);
  el("cut").onclick = () => selectDay(cut);
  el("restart").onclick = () => selectDay(cut + 1);
  el("end").onclick = () => selectDay(records.length - 1);
  el("day").onchange = event => {
    const index = records.findIndex(r => r.day === event.target.value);
    selectDay(index < 0 ? day : index);
  };
  chart.onclick = event => {
    const proportion = (event.clientX - chart.getBoundingClientRect().left - chartLeft) / chartWidth;
    selectDay(Math.round(Math.min(1, Math.max(0, proportion)) * (records.length - 1)));
  };
  el("download").onclick = () => {
    const blob = new Blob([JSON.stringify(summary, null, 2) + "\n"], {type: "application/json"});
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "StrategyLab-DEMO-controls-" + summary.controlsSha256.slice(0, 10) + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  };
  put("matched", "Сверено с M1 · " + summary.verifiedRows.toLocaleString("ru-RU") + " записей");
  choosePair(summary.accounts[0].symbol, "sma20");
  new ResizeObserver(draw).observe(chart);
})();
