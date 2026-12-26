"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const data = JSON.parse($("data").textContent);
  const arms = {researcher: "Модель", planned: "Плановая сетка"};
  const cases = {edge: "Базовый", stress: "Двойные расходы", late: "Задержка +1 день"};
  const actions = {BUY: "Покупка", SELL: "Продажа", MARK: "Переоценка", BLOCKED: "Блокировка", NONE: "Нет сделки"};
  const events = new Set(["BUY", "SELL", "BLOCKED"]);
  const numbers = new Map();
  function fmt(value, digits = 2) {
    if (!numbers.has(digits)) numbers.set(digits, new Intl.NumberFormat("ru", {maximumFractionDigits: digits}));
    return numbers.get(digits).format(value);
  }
  const ms = n => fmt(n / 1e6, 3) + " мс";
  const signed = (n, d = 2) => (n > 0 ? "+" : "") + fmt(n, d);
  function node(name, text, parent) {
    const el = document.createElement(name);
    el.textContent = text;
    parent.append(el);
    return el;
  }
  function list(where, rows) {
    const dl = node("dl", "", where);
    rows.forEach(([label, value]) => {
      node("dt", label, dl);
      node("dd", value, dl);
    });
  }

  $("origin").textContent = data.demo ? "DEMO · искусственные цены" : "Локальная история";
  $("intro").textContent = "Отбор по данным 2019 года. Проверка за 366 дней 2020 года. У каждого метода 12 идей и 36 сценариев. " +
    "Общих правил — " + data.overlap + ", общих последовательностей сигналов — " + data.signalOverlap + ".";
  for (const [arm, label] of Object.entries(arms)) {
    const a = data.arms[arm], card = node("article", "", $("results"));
    node("h2", label, card);
    const row = node("p", "", card);
    node("strong", a.executable + " из " + a.slots, row);
    row.append("исполнимы");
    const meter = node("meter", "", card);
    meter.setAttribute("aria-label", label + " · доля исполнимых идей");
    meter.value = a.executableShare;
    list(card, [
      ["Повторы сигналов", a.repeatedSignals], ["Дубли правил", a.duplicates],
      ["Без покупок", a.noBuys], ["С блокировками", a.blockedIdeas],
      ["Совпали при повторе", a.reproducible + " из " + a.slots],
      ["Проверка одной идеи", ms(data.costs.primary.arms[arm].checksNsPerSlot)]
    ]);
  }
  const budget = data.budget;
  node("p", "Строк калибровки — " + budget.calibrationRows + ". Мест в резерве — " + budget.reserved +
    ". Платных вызовов — " + data.paidCalls + ". Значения seed — " + budget.seeds.join(", ") + ".", $("timings"));
  for (const [pass, name] of [["primary", "Прямой проход"], ["repeat", "Обратный проход"]]) {
    node("h3", name, $("timings"));
    const costs = data.costs[pass];
    for (const [arm, label] of Object.entries(arms)) {
      const c = costs.arms[arm];
      list($("timings"), [[label + " · отбор", ms(c.selectionNs)], [label + " · проверки", ms(c.checksNs)]]);
    }
    list($("timings"), [["Общее удержание", ms(costs.benchmarkNs)]]);
  }
  const audit = data.audit;
  node("p", "Python и .NET · совпали " + fmt(audit.days) + " записей в " + audit.scenarios +
    " сценариях с допуском " + audit.toleranceUsdt + " USDT. Хеш локального модуля относится к моменту сверки.", $("pins"));
  list($("pins"), [["Сводка", data.digest], ["Данные", data.dataset], ["Протокол", data.protocol],
    ["Оба прохода", data.evidence], [".NET", audit.engineSha256], ["Аудит", audit.verifierSha256],
    ["Локальный модуль", audit.localReplaySha256]]);

  let trial, metric = "edge", day = 0;
  const related = item => data.trials.filter(r => item !== r && r.symbol === item.symbol && r.targets === item.targets);
  const duplicate = item => related(item).some(r => r.arm === item.arm && r.slot < item.slot);
  function filter() {
    const kind = $("filter").value, arm = $("arm").value, symbol = $("symbol").value;
    const choices = data.trials.filter(r => r.arm === arm && (!symbol || symbol === r.symbol) &&
      (kind === "all" || (kind === "ok" && r.executable) || (kind === "miss" && !r.executable) ||
        (kind === "repeat" && duplicate(r))));
    $("trial").replaceChildren(...choices.map(r => new Option(r.slot + " · " + r.id, String(r.slot))));
    $("count").textContent = "Найдено " + choices.length + " из " + data.arms[arm].slots;
    $("trial").disabled = !choices.length;
    $("empty").hidden = Boolean(choices.length);
    $("analysis").hidden = !choices.length;
    if (choices.includes(trial)) $("trial").value = String(trial.slot);
    choose();
  }
  function choose() {
    trial = data.trials.find(r => r.arm === $("arm").value && r.slot === Number($("trial").value));
    if (!trial) return;
    const r = trial;
    $("rule").textContent = r.id + " · seed " + r.seed;
    $("verdict").textContent = "Основной сценарий. Покупок — " + r.buys + ", полных циклов — " + r.cycles +
      ", блокировок — " + r.blocked + ". Критик · " + r.critic.verdict + ". " + r.critic.reasons.join(" ");
    const matches = related(r).map(s => arms[s.arm] + " №" + s.slot + " (" + s.id + ")");
    $("equal").textContent = matches.length ? "Такие же сигналы дают " + matches.join(", ") + "." :
      "У других правил этой пары последовательность сигналов отличается.";
    for (const key of Object.keys(cases)) $(key).querySelector("strong").textContent = signed(r[key], 3);
    showDay(day);
  }
  for (const [key, title] of Object.entries(cases)) {
    const b = node("button", title, $("cases"));
    b.id = key;
    node("strong", "", b);
    b.addEventListener("click", () => { metric = key; showDay(day); });
  }
  ["arm", "symbol", "filter"].forEach(id => $(id).addEventListener("change", filter));
  $("reset").addEventListener("click", () => {
    $("symbol").value = ""; $("filter").value = "all"; filter(); $("trial").focus();
  });
  $("trial").addEventListener("change", choose);
  const col = Object.fromEntries(data.columns.map((key, i) => [key, i]));
  function eventIndex(step) {
    const rows = trial.cases[metric].rows;
    for (let i = day + step; i >= 0 && i < rows.length; i += step) {
      if (events.has(rows[i][col.action])) return i;
    }
    return -1;
  }
  function compare(c, origin, index) {
    const table = document.createElement("table");
    const line = table.createTHead().insertRow();
    for (const label of ["Данные за день", "Правило", "Удержание"]) node("th", label, line).scope = "col";
    const body = table.createTBody();
    function pair(label, fn) {
      const tr = body.insertRow();
      node("th", label, tr).scope = "row";
      node("td", fn(c.rows[day], c.lagDays), tr);
      node("td", fn(data.holds[c.holdLedgerSha256][day], c.holdLagDays), tr);
    }
    pair("Дата сигнала", (_, lag) => origin.candles[index - lag][0]);
    pair("Сигнал", row => row[col.signal] ? "В позиции" : "В деньгах");
    pair("Действие", row => actions[row[col.action]] || row[col.action]);
    pair("Затраты, USDT", row => fmt(row[col.cost], 4));
    pair("Количество", row => fmt(row[col.quantity], 6));
    pair("Деньги, USDT", row => fmt(row[col.cash]));
    pair("Капитал, USDT", row => fmt(row[col.equity]));
    pair("За день, %", row => signed(row[col.dailyReturn] * 100, 4));
    $("compare").replaceChildren(table);
  }
  function showDay(value) {
    if (!trial) return;
    const c = trial.cases[metric], origin = data.inputs[trial.symbol];
    day = Math.max(0, Math.min(c.days - 1, value));
    const index = data.firstIndex + day, [date, close, tradable] = origin.candles[index];
    $("day").value = date;
    $("slider").value = day;
    $("slider").setAttribute("aria-valuetext", date);
    $("prev").disabled = eventIndex(-1) < 0;
    $("next").disabled = eventIndex(1) < 0;
    for (const key of Object.keys(cases)) $(key).setAttribute("aria-pressed", String(metric === key));
    $("caption").textContent = date + " UTC · " + trial.symbol + " · закрытие " + close + " USDT" +
      (tradable ? "" : " · нет объёма") + " · разница " + signed(c.excess[day], 4) + " б.п.";
    compare(c, origin, index);
    $("formula").textContent = "Ставка за исполнение — " + c.feeBps + " б.п. " +
      "Лаг правила — " + c.lagDays + " дн., удержания — " + c.holdLagDays +
      " дн. Вклад дня в среднее — " + signed(c.contribution[day], 7) + " б.п.";
    $("source").replaceChildren();
    for (const [title, i] of [["Свеча исполнения", index], ["Сигнал правила", index - c.lagDays],
      ["Сигнал удержания", index - c.holdLagDays]]) {
      const [d, price] = origin.candles[i], archive = origin.archives[d.slice(0, 7)];
      node("h3", title + " · " + d, $("source"));
      list($("source"), [["Закрытие, USDT", price], ["Строка source.csv", i + 2],
        ["Файл и строка архива", archive.member + " · " + Number(d.slice(-2))],
        ["Время получения", archive.ingestedUtc], ["Архив SHA-256", archive.sha256]]);
    }
    list($("source"), [["Исходный файл", origin.file], ["Его SHA-256", origin.sourceSha256],
      ["Автор", origin.author || "Нет сведений"], ["Дата публикации", origin.publicationUtc || "Нет сведений"],
      ["Журнал правила", c.ruleLedgerSha256], ["Журнал удержания", c.holdLedgerSha256]]);
    chart();
  }
  $("slider").addEventListener("input", e => showDay(Number(e.target.value)));
  $("day").addEventListener("change", e => {
    const i = data.inputs[trial.symbol].candles.findIndex(c => c[0] === e.target.value) - data.firstIndex;
    showDay(i < 0 ? day : i);
  });
  for (const [key, step] of [["prev", -1], ["next", 1]]) {
    $(key).addEventListener("click", () => showDay(eventIndex(step)));
  }

  const canvas = $("chart");
  const left = 64, right = 12, top = 16;
  function chart() {
    if (!trial || !canvas.clientWidth) return;
    const c = trial.cases[metric], w = canvas.clientWidth, h = canvas.clientHeight, ratio = devicePixelRatio || 1;
    const ctx = canvas.getContext("2d");
    canvas.width = Math.round(w * ratio);
    canvas.height = Math.round(h * ratio);
    ctx.scale(ratio, ratio);
    ctx.font = "12px Segoe UI, Arial, sans-serif";
    const paths = [c.rows, data.holds[c.holdLedgerSha256]].map(series => series.map(r => r[col.equity]));
    const lo = Math.min(...paths.flat()), hi = Math.max(...paths.flat());
    const min = lo - Math.max(1, (hi - lo) * .06), max = hi + Math.max(1, (hi - lo) * .06);
    const bottom = h - 32, x = i => left + i * (w - left - right) / (c.days - 1);
    const y = n => top + (max - n) * (bottom - top) / (max - min);
    ctx.fillStyle = "#53647d";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const value = min + (max - min) / 4 * i;
      ctx.fillText(fmt(value, 0), left - 7, y(value) + 4, left - 9);
      ctx.fillStyle = "#e3e9f3"; ctx.fillRect(left, y(value), w - left - right, 1);
      ctx.fillStyle = "#53647d";
    }
    const labels = [[0, "Янв"], [91, "Апр"], [182, "Июл"], [274, "Окт"], [365, "Дек"]];
    labels.forEach(([i, name]) => {
      if (w < 380 && (i === 91 || i === 274)) return;
      ctx.textAlign = i === 365 ? "right" : i === 0 ? "left" : "center";
      ctx.fillText(name, x(i), bottom + 22);
    });
    ctx.fillStyle = "#8295b2"; ctx.fillRect(x(day), top, 1, bottom - top);
    paths.forEach((values, k) => {
      ctx.beginPath();
      ctx.strokeStyle = k ? "#067963" : "#224cc4";
      ctx.lineWidth = 2;
      ctx.setLineDash(k ? [6, 3] : []);
      values.forEach((v, i) => i ? ctx.lineTo(x(i), y(v)) : ctx.moveTo(x(i), y(v)));
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = ctx.strokeStyle;
      ctx.beginPath(); ctx.arc(x(day), y(values[day]), 4, 0, 2 * Math.PI); ctx.fill();
      ctx.strokeStyle = "white"; ctx.stroke();
    });
  }
  canvas.addEventListener("click", e => {
    const rect = canvas.getBoundingClientRect();
    showDay(Math.round((e.clientX - rect.left - left) / (rect.width - left - right) * (trial.cases[metric].days - 1)));
  });
  window.addEventListener("resize", chart);
  $("download").addEventListener("click", () => {
    const c = trial.cases[metric], input = data.inputs[trial.symbol];
    const rows = [["scope", "summarySha256", "arm", "slot", "id", "seed", "case", "dayUTC", "close",
      "signalUTC", ...data.columns, "holdSignalUTC", ...data.columns.map(k => "hold_" + k), "excessBps", "contributionBps"]];
    c.rows.forEach((row, i) => {
      const n = data.firstIndex + i;
      const [date, close] = input.candles[n];
      rows.push([data.demo ? "DEMO" : data.scope, data.digest, trial.arm, trial.slot, trial.id, trial.seed,
        metric, date, close, input.candles[n - c.lagDays][0], ...row,
        input.candles[n - c.holdLagDays][0], ...data.holds[c.holdLedgerSha256][i],
        c.excess[i], c.contribution[i]]);
    });
    const body = rows.map(row => row.map(v => '"' + String(v).replaceAll('"', '""') + '"').join(",")).join("\r\n");
    const a = document.createElement("a");
    a.download = [data.demo ? "DEMO" : "L32", trial.arm, trial.slot, trial.id, metric].join("-") + ".csv";
    a.href = URL.createObjectURL(new Blob([body], {type: "text/csv;charset=utf-8"}));
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });
  filter();
})();
