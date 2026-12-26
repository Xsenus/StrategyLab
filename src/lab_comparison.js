"use strict";

// These controls operate only on verified validation series embedded in the file.
function section(id) {
  for (const button of $("sections").children) {
    const key = button.getAttribute("aria-controls");
    button.setAttribute("aria-pressed", String(key === id));
    $(key).hidden = key !== id;
  }
}

function jumpToRule(item) {
  section("overview");
  $("series").value = item.pack.digest;
  $("pair").value = $("status").value = "";
  filter();
  current = item;
  page = Math.floor(filtered.indexOf(item) / size);
  render();
  $("name").focus();
}

function ruleLink(item, caption) {
  const button = el("button", caption);
  button.onclick = () => jumpToRule(item);
  return button;
}

function comparisonRow(label, a, b) {
  const row = document.createElement("div");
  row.append(el("span", label), el("b", a), el("b", b));
  return row;
}

function renderComparison(first, second) {
  const a = first.r, b = second.r;
  $("foldLegend").replaceChildren(el("span", first.rule), el("span", second.rule));
  const max = Math.max(...[...a.windows, ...b.windows].map(Math.abs)) || 1;
  const signed = value => (value > 0 ? "+" : "") + fmt.format(value);
  $("periods").replaceChildren(...first.run.windows.map(([, start, end], i) => {
    const line = document.createElement("div");
    const period = el("span", start.slice(0, 4) + " · " + (i % 2 + 1) + " пол.");
    period.title = date(start) + " — " + date(end);
    line.append(period);
    for (const [index, row] of [a, b].entries()) {
      const value = row.windows[i];
      const graph = document.createElement("div");
      graph.className = "diverging";
      const bar = document.createElement("i");
      const percent = value / max * 50;
      bar.style.left = (50 + Math.min(0, percent)) + "%";
      bar.style.width = Math.abs(percent) + "%";
      graph.append(bar);
      const label = el("b", signed(value));
      label.setAttribute("aria-label", [first, second][index].rule + " " + signed(value) + " б.п. в день");
      line.append(graph, label);
    }
    return line;
  }));
  $("foldInfo").textContent = date(first.run.first) + " — " + date(first.run.last) +
    " · " + first.run.days + " дней, UTC. Ноль в центре каждого графика.";
  const p = row => ["7", "14", "28"].map(k => row.p[k].toFixed(4).replace(".", ",")).join(" / ");
  const measures = [
    ["Правило", x => x.rule],
    ["Итог после затрат", x => pct(x.r.net)],
    ["Удержание", x => pct(x.r.hold)],
    ["К удержанию, б.п./день", x => signed(x.r.edge)],
    ["При затратах 20 б.п., б.п./день", x => signed(x.r.stress)],
    ["При лаге 2 дня, б.п./день", x => signed(x.r.late)],
    ["Макс. просадка", x => pct(-x.r.dd || 0)],
    ["Положительные полугодия", x => x.r.wins + " из 6"],
    ["Полные циклы", x => x.r.cycles],
    ["p при блоках 7 / 14 / 28 дней", x => p(x.r)],
    ["Статус", x => x.verdict],
  ];
  $("compareMetrics").replaceChildren(...measures.map(([label, fn]) =>
    comparisonRow(label, fn(first), fn(second))));
  $("compareActions").replaceChildren(...[first, second].map(x => ruleLink(x, "Открыть " + x.rule)));
}

function chooseComparison() {
  const group = items.filter(x => x.pack.digest === $("compareSeries").value);
  const main = group.filter(x => x.r.core);
  $("compareRule").replaceChildren(...main.map(x => new Option(x.r.symbol + " · " + x.rule, x.r.id)));
  function choosePeer() {
    const first = main.find(x => x.r.id === $("compareRule").value);
    // Only compare the same instrument on the same dates. Put ±25% neighbours first.
    const peers = group.filter(x => x !== first && x.r.symbol === first.r.symbol);
    const neighbour = x => x.r.family === first.r.family && [75, 125].some(
      m => Math.floor((first.r.period * m + 50) / 100) === x.r.period);
    peers.sort((x, y) => Number(neighbour(y)) - Number(neighbour(x)) ||
      x.r.family.localeCompare(y.r.family) || x.r.period - y.r.period);
    $("compareTo").replaceChildren(...peers.map(x =>
      new Option(x.rule + (neighbour(x) ? " · сосед" : ""), x.r.id)));
    $("compareTo").onchange = () =>
      renderComparison(first, peers.find(x => x.r.id === $("compareTo").value));
    $("compareTo").onchange();
  }
  $("compareRule").onchange = choosePeer;
  choosePeer();
}

function renderDecision(info) {
  const entry = JSON.parse(info.entry);
  const titles = {NO_CANDIDATE: "Кандидатов нет", REJECT: "Рецензент отклонил правило",
    INSUFFICIENT: "Для решения мало данных", RECOMMEND: "Рецензент рекомендует правило"};
  const group = items.filter(x => x.pack.digest === entry.search);
  const selected = group.find(x => x.r.id === entry.candidate);
  const automatic = entry.decision === "NO_CANDIDATE";
  $("decisionDate").textContent = date(entry.recorded_utc) + " · Сверенная запись · " + entry.search.slice(0, 8);
  $("decisionTitle").textContent = titles[entry.decision];
  $("decisionReason").textContent = automatic
    ? "Ни одно из " + entry.rejected.length + " основных правил не прошло все критерии протокола."
    : selected.r.symbol + " · " + selected.rule + ". " + entry.reason;
  fields("decisionMetrics", [
    [automatic ? "Автоматический отбор" : "Рецензент", automatic ? entry.authority.split(":")[1] : entry.reviewer],
    ["Сверка с LEAN", info.scenarios + " из " + info.scenarios],
    ["Чтение закрытых данных этим решением", "Нет"],
  ]);
  $("decisionNext").textContent = entry.decision === "RECOMMEND"
    ? "Передайте заключение владельцу исследования. Для просмотра закрытых данных требуется отдельный допуск."
    : "Сохраните запись. Для новой проверки заранее зарегистрируйте протокол и проведите независимую рецензию.";
  $("reconciliation").textContent = "Сверены " + info.bars.toLocaleString("ru-RU") +
    " строк. Расхождений нет. Допуск по суммам " + fmt.format(info.tolerance) + " USDT.";
  fields("decisionPins", [["Запись", info.receipt], ["Паспорт", entry.packet], ["Серия", entry.search],
    ["Снимок", entry.dataset], ["Расчёт LEAN", entry.lean], ["Сверка", entry.comparison], ["Протокол", entry.protocol]]);
  $("saveReceipt").onclick = () => download((entry.scope === "demo" ? "DEMO-" : "") +
    "decision-" + info.receipt.slice(0, 8), info.entry);
  $("evidenceTitle").textContent = automatic ? "Причины по каждому правилу" : "Заключение по проверкам";
  const notes = $("observations");
  if (automatic) {
    for (const refusal of entry.rejected) {
      const item = group.find(x => x.r.id === refusal.id);
      const line = document.createElement("div");
      line.append(ruleLink(item, item.r.symbol + " · " + item.rule), el("span", item.verdict),
        el("p", refusal.reasons.join(". ")));
      notes.append(line);
    }
  } else {
    const checks = {delay: "Задержка", neighbours: "Соседние окна", concentration: "Концентрация",
      price_realism: "Цены исполнения", lean: "Сверка с LEAN"};
    const results = {PASS: "Пройдено", FAIL: "Не пройдено", UNCERTAIN: "Неясно"};
    for (const [key, name] of Object.entries(checks)) {
      const note = entry.checks[key];
      const line = document.createElement("div");
      line.append(el("b", name), el("span", results[note.result]), el("p", note.comment));
      notes.append(line);
    }
    notes.append(ruleLink(selected, "Открыть рассмотренное правило"));
  }
}

function initSections({decision, morning}) {
  const series = new Map();
  for (const x of items) if (x.run.spec.mode === "validation") series.set(x.pack.digest, x.stage);
  const ideas = items.filter(x => x.run.research);
  const enabled = {overview: items.length, morning, ideas: ideas.length, comparison: series.size, decision};
  for (const button of $("sections").children) {
    const key = button.getAttribute("aria-controls");
    button.hidden = !enabled[key];
    button.onclick = () => section(key);
  }
  $("sections").hidden = Object.values(enabled).filter(Boolean).length < 2;
  if (morning) renderMorning(morning);
  if (ideas.length) initIdeas(ideas);
  if (decision) renderDecision(decision);
  section(morning ? "morning" : "overview");
  if (!series.size) return;
  for (const [id, name] of series) $("compareSeries").add(new Option(name, id));
  $("compareSeries").onchange = chooseComparison;
  chooseComparison();
}
