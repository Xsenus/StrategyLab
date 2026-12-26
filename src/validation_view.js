"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const data = JSON.parse($("data").textContent);
  const {rule, cases, source, producer} = data;
  const modes = {edge: "Базовый", stress: "Двойные расходы", late: "Задержка +1 день"};
  const actions = {BUY: "Покупка", SELL: "Продажа", BLOCKED: "Блокировка", MARK: "Переоценка", NONE: "Без сделки"};
  const verdicts = {NEIGHBOR: "Соседнее окно", INSUFFICIENT: "Мало данных", REJECTED: "Отклонено", REVIEW: "На разбор"};
  const date = iso => iso.split("-").reverse().join(".");
  const decimals = new Map();
  function fmt(n, digits = 2) {
    if (n !== 0 && Math.abs(n) < 10 ** -digits) return n.toExponential(3).replace(".", ",");
    if (!decimals.has(digits)) decimals.set(digits, new Intl.NumberFormat("ru", {maximumFractionDigits: digits}));
    return decimals.get(digits).format(n);
  }
  const sign = (n, digits) => (n > 0 ? "+" : "") + fmt(n, digits);
  const target = n => n ? "Актив" : "Деньги";
  function node(parent, tag, text) {
    const child = document.createElement(tag);
    child.textContent = text;
    parent.append(child);
    return child;
  }
  function list(parent, pairs) {
    const dl = node(parent, "dl", "");
    for (const [label, value] of pairs) {
      node(dl, "dt", label);
      node(dl, "dd", value);
    }
  }
  function table(parent, headings, rows) {
    const grid = document.createElement("table");
    const header = grid.createTHead().insertRow();
    for (const heading of headings) node(header, "th", heading).scope = "col";
    const body = grid.createTBody();
    for (const [key, ...values] of rows) {
      const line = body.insertRow();
      node(line, "th", key).scope = "row";
      for (const value of values) node(line, "td", value);
    }
    parent.replaceChildren(grid);
  }

  function evidence() {
    const pins = $("pins"), checked = data.checked;
    node(pins, "p", "Сверены обе пары, включая прогрев. Архивов — " + checked.archives +
      ", строк — " + fmt(checked.rows) + ", вариантов — " + checked.variants +
      ". Совпадение отпечатка подтверждает совместимость расчётного кода. Один и тот же код возможен в нескольких коммитах.");
    list(pins, [
      ["Сводка", data.summarySha256], ["Вариант", rule.hash], ["Протокол", data.protocol],
      ["Повторные выборки", data.bootstrapSha256], ["Выпуск", data.dataset], ["Снимок", source.snapshot],
      ["Манифест снимка", source.manifestSha256], ["Исходный CSV", source.sourceSha256],
      ["Свечи", source.barsSha256], ["Сводка при повторе", data.replaySha256],
      ["Модуль разбора", data.explainerSha256], ["Коммит по описи", producer.revision],
      ["Отпечаток расчёта", producer.fingerprint], ["Окружение", "Python " + producer.python + " · NumPy " + producer.numpy],
    ]);
    node(pins, "h3", "Последние изменения в Git");
    if (producer.shallow) node(pins, "p", "История неполная. Авторы изменений не определены.");
    for (const [file, info] of Object.entries(producer.files)) {
      const last = info.lastChange;
      const pair = [[file, info.sha256]];
      if (last) pair.push(["Автор и дата", last.author + " · " + last.authoredAt], ["Коммит", last.commit]);
      list(pins, pair);
    }
  }

  function provenance(row) {
    const refs = $("references"), start = row.rule.comparison;
    refs.replaceChildren();
    list(refs, [["Источник", data.credit], ["Снимок", source.file], ["Автор данных", source.author || "Неизвестен"],
      ["Публикация данных", source.publicationUtc || (data.demo ? "Учебная генерация" : "Дата неизвестна")],
      ["Создание выпуска", source.createdUtc]]);
    function reference(label, day, line, ref, available) {
      const archive = source.archives[ref.month];
      node(refs, "h3", label + " · " + date(day));
      const entries = [["Строка source.csv", line], ["Файл внутри ZIP", archive.member],
        ["Строка в архиве", ref.line], ["Архив", archive.file], ["SHA-256", archive.sha256],
        ["Время загрузки", archive.ingestedUtc]];
      if (available) entries.push(["Доступность по модели", available]);
      list(refs, entries);
    }
    reference("Свеча исполнения", row.day, row.sourceLine, row.archive, row.assumedAvailableUtc);
    for (const [label, a] of [["Сигнал правила", row.rule], ["Сигнал удержания", row.hold]]) {
      reference(label, a.signalDay, a.signalLine, a.signalArchive, a.assumedSignalAvailableUtc);
    }
    reference("Начало окна правила", start.first, start.sourceLine, start.archive);
    $("command").textContent = "$root = Read-Host 'Каталог с search и validation'\n" +
      "python -B src/explain_validation.py --root $root --dataset " + data.dataset +
      " --sha256 " + data.summarySha256 + " --commit " + producer.revision +
      " --rule " + rule.id + " --metric " + metric + " --day " + row.day;
  }

  function baseline() {
    $("decision").textContent = "Результат отбора · " + verdicts[rule.status] + ". " +
      (rule.reasons.length ? rule.reasons.join(". ") + ". " : "") +
      "Окна и p рассчитаны при 10 б.п. и лаге в один день. Смена режима их не меняет.";
    table($("windows"), ["Полугодие", "Разница, б.п./день"], data.folds.map(window =>
      [date(window.first) + " – " + date(window.last), sign(window.edgeBps, 4)]));
    table($("adjusted"), ["Блок, дни", "Максимумы", "p"], Object.entries(data.adjusted).map(([length, stats]) =>
      [length, stats.atLeast + " из " + stats.samples, fmt(stats.p, 4)]));
  }

  let metric, index = 0, drawdown = false, lines;
  const canvas = $("chart"), left = 64, right = 10;
  const unit = () => drawdown ? " %" : " USDT";
  function draw() {
    const w = canvas.clientWidth, h = canvas.clientHeight, scale = devicePixelRatio || 1;
    if (!w) return;
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    const ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    const bottom = h - 28, top = 14;
    const values = lines.flat(), min = Math.min(...values), max = Math.max(...values);
    const pad = min === max ? 1 : (max - min) * .03;
    const low = Math.max(drawdown ? -100 : 0, min - pad);
    const high = drawdown ? 0 : max + pad;
    const x = i => left + (w - left - right) * i / (data.days - 1);
    const y = v => top + (high - v) / (high - low) * (bottom - top);
    ctx.font = "12px Segoe UI, Arial, sans-serif";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const v = high - i * (high - low) / 4;
      ctx.fillStyle = "#53647d";
      ctx.fillText(fmt(v, drawdown ? 1 : 0), left - 7, y(v) + 4, left - 10);
      ctx.fillStyle = "#e3e9f3";
      ctx.fillRect(left, y(v), w - left - right, 1);
    }
    ctx.fillStyle = "#53647d";
    ctx.textAlign = "center";
    for (const year of [2021, 2022, 2023]) {
      ctx.fillText(String(year), x((year - 2021) * 365 + 182), bottom + 20);
    }
    ctx.fillStyle = "#8295b2";
    ctx.fillRect(x(index), top, 1, bottom - top);
    lines.forEach((series, i) => {
      ctx.strokeStyle = i ? "#04725e" : "#2853d6";
      ctx.lineWidth = 2;
      ctx.setLineDash(i ? [6, 4] : []);
      ctx.beginPath();
      series.forEach((v, j) => j ? ctx.lineTo(x(j), y(v)) : ctx.moveTo(x(j), y(v)));
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = ctx.strokeStyle;
      ctx.beginPath();
      ctx.arc(x(index), y(series[index]), 4, 0, 2 * Math.PI);
      ctx.fill();
      ctx.strokeStyle = "white";
      ctx.stroke();
    });
  }
  function refreshChart() {
    const labels = ["Правило", "Удержание"].map((label, i) => label + " " + fmt(lines[i][index]) + unit());
    $("ruleLine").textContent = labels[0];
    $("holdLine").textContent = labels[1];
    canvas.setAttribute("aria-label", [$("plotTitle").textContent, $("plotDate").textContent, ...labels,
      "Для выбора дня используйте ползунок или календарь."].join(". "));
    draw();
  }
  function setPlot(dd) {
    drawdown = dd;
    $("equity").setAttribute("aria-pressed", String(!dd));
    $("drawdown").setAttribute("aria-pressed", String(dd));
    $("plotTitle").textContent = (dd ? "Просадка, %" : "Капитал, USDT") + " · " + modes[metric];
    lines = ["rule", "hold"].map(key => {
      let peak = data.initialUsdt;
      return cases[metric].rows.map(row => {
        const v = row[key].equity;
        peak = Math.max(peak, v);
        return dd ? (v / peak - 1) * 100 : v;
      });
    });
    refreshChart();
  }

  function accounts(row) {
    const cells = [
      ["Дата сигнала", a => date(a.signalDay)], ["Цена сигнала", a => a.signalClose],
      ["До исполнения", a => target(a.held)], ["Цель", a => target(a.signal)],
      ["Действие", a => actions[a.action]], ["Сумма сделки", a => fmt(a.notional, 4)],
      ["Комиссия", a => fmt(a.cost, 6)], ["Количество, ед.", a => fmt(a.quantity, 8)],
      ["Деньги", a => fmt(a.cash)], ["Капитал до", a => fmt(a.equityBefore)],
      ["Капитал", a => fmt(a.equity)], ["За день, %", a => sign(100 * a.dailyReturn, 5)],
    ];
    table($("accounts"), ["Счёт, USDT", "Правило", "Удержание"], cells.map(([name, fn]) =>
      [name, fn(row.rule), fn(row.hold)]));
    const delta = row.contributionBps - cases.edge.rows[index].contributionBps;
    $("contribution").textContent = sign(row.contributionBps, 7) + " б.п.";
    $("formula").textContent = "Разница за день " + sign(row.excessBps, 5) + " б.п. делится на " +
      fmt(data.days) + " дней. Расчёт ведётся до округления." +
      (metric === "edge" ? "" : " Изменение вклада к базовому режиму " + sign(delta, 7) + " б.п.");
    const cmp = row.rule.comparison;
    $("condition").textContent = (rule.family === "sma"
      ? "Цена сигнала × " + rule.period + " должна превышать сумму закрытий за окно."
      : "Цена сигнала должна превышать цену " + rule.period + " дн. назад.") +
      " Период с " + date(cmp.first) + " по " + date(row.rule.signalDay) + ".";
    $("comparison").textContent = cmp.left + " > " + cmp.right + " · " + (row.rule.signal ? "да" : "нет");
  }
  function showDay(i, newCase = false) {
    if (!Number.isInteger(i) || i < 0 || i >= data.days) i = index;
    index = i;
    const row = cases[metric].rows[index];
    $("day").value = row.day;
    $("slider").value = index;
    $("slider").setAttribute("aria-valuetext", date(row.day));
    $("events").value = isEvent(row) ? String(index) : "";
    $("plotDate").textContent = date(row.day) + " UTC";
    $("caption").textContent = date(row.day) + " · " + actions[row.rule.action];
    $("price").textContent = "Закрытие " + row.close + " USDT" + (row.tradable ? "" : " · нулевой объём");
    accounts(row);
    provenance(row);
    if (newCase) setPlot(drawdown);
    else refreshChart();
  }

  const isEvent = row => ["BUY", "SELL", "BLOCKED"].includes(row.rule.action);
  function choose(key) {
    metric = key;
    for (const id of Object.keys(cases)) $(id).setAttribute("aria-pressed", String(id === key));
    const options = [];
    let largest = -1, peak = 0;
    cases[key].rows.forEach((row, i) => {
      if (isEvent(row)) options.push(new Option(date(row.day) + " · " + actions[row.rule.action], String(i)));
      const value = key === "edge" ? row.contributionBps : row.contributionBps - cases.edge.rows[i].contributionBps;
      if (Math.abs(value) > largest) {
        largest = Math.abs(value);
        peak = i;
      }
    });
    const menu = $("events");
    menu.replaceChildren(new Option(options.length ? "Выберите событие · " + options.length : "Нет событий", ""), ...options);
    menu.options[0].disabled = true;
    menu.disabled = !options.length;
    const jump = $("peak");
    jump.textContent = key === "edge" ? "Наибольший вклад" : "Наибольшее изменение";
    jump.title = key === "edge" ? "День с максимальным вкладом по модулю" :
      "День с наибольшим отклонением вклада от базового сценария по модулю";
    jump.disabled = largest === 0;
    jump.onclick = () => showDay(peak);
    showDay(index, true);
  }
  function download() {
    const c = cases[metric];
    const keys = ["signalDay", "signalLine", "signalClose", "signal", "held", "action", "notional", "cost",
      "quantity", "cash", "equityBefore", "equity", "dailyReturn"];
    const lines = [["scope", "summarySha256", "dataset", "id", "metric", "feeBps", "lagDays", "holdLagDays",
      "dayUTC", "sourceLine", "close", "tradable", ...keys, ...keys.map(k => "hold_" + k), "excessBps", "contributionBps"]];
    for (const row of c.rows) {
      lines.push([data.demo ? "DEMO" : data.scope, data.summarySha256, data.dataset, rule.id, metric,
        c.feeBps, c.lagDays, c.holdLagDays, row.day, row.sourceLine, row.close, row.tradable,
        ...keys.map(k => row.rule[k]), ...keys.map(k => row.hold[k]), row.excessBps, row.contributionBps]);
    }
    const text = lines.map(arr => arr.map(v => '"' + String(v).replaceAll('"', '""') + '"').join(",")).join("\r\n");
    const link = document.createElement("a");
    link.download = [data.demo ? "DEMO" : "validation", rule.id, metric, data.summarySha256.slice(0, 8)].join("-") + ".csv";
    link.href = URL.createObjectURL(new Blob([text], {type: "text/csv;charset=utf-8"}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  function init() {
    $("scope").textContent = data.demo ? "DEMO · искусственные цены" : "Локальная история";
    $("title").textContent = rule.symbol + " · " + (rule.family === "sma" ? "SMA " : "Импульс ") + rule.period;
    document.title = $("title").textContent + " · " + $("scope").textContent + " · StrategyLab";
    $("verdict").textContent = verdicts[rule.status];
    $("intro").textContent = rule.id + " · " + fmt(data.days) + " дней по UTC. Каждый счёт начинает с " +
      fmt(data.initialUsdt) + " USDT. Выберите режим, затем день на графике.";
    for (const [key, title] of Object.entries(modes)) {
      const c = cases[key], btn = node($("cases"), "button", "");
      btn.id = key;
      node(btn, "b", title);
      node(btn, "strong", sign(c.valueBps, 4));
      node(btn, "small", c.feeBps + " б.п. на сторону · лаг " + c.lagDays + " дн. у правила, " + c.holdLagDays + " у удержания");
      node(btn, "span", "Итог " + sign(c.metrics.net_pct) + " % · удержание " + sign(c.benchmark.net_pct) + " %");
      btn.onclick = () => choose(key);
    }
    $("day").min = data.firstDay;
    $("day").max = data.lastDay;
    $("day").onchange = e => showDay(cases[metric].rows.findIndex(r => r.day === e.target.value));
    $("slider").max = data.days - 1;
    $("slider").oninput = e => showDay(e.target.valueAsNumber);
    $("events").onchange = e => showDay(Number(e.target.value));
    $("equity").onclick = () => setPlot(false);
    $("drawdown").onclick = () => setPlot(true);
    $("download").onclick = download;
    canvas.onclick = e => {
      const rect = canvas.getBoundingClientRect();
      const fraction = (e.clientX - rect.left - left) / (rect.width - left - right);
      showDay(Math.round(Math.max(0, Math.min(1, fraction)) * (data.days - 1)));
    };
    window.addEventListener("resize", draw);
    baseline();
    evidence();
    document.querySelector("main").hidden = false;
    choose("edge");
  }
  try { init(); } catch {
    document.querySelector("main").hidden = true;
    $("error").hidden = false;
  }
})();
