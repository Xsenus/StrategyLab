"use strict";
(() => {
  const byId = id => document.getElementById(id);
  const { review, plan, calendar, form } = JSON.parse(byId("data").textContent);
  const { selected, neighbours, windows, bootstrap } = review.evidence;
  const rows = [neighbours[0], selected, neighbours[1]];
  const [fee, doubleFee] = plan.cost_bps;
  const [baseLag, extraLag] = plan.lags;
  const [main, low, high] = plan.bootstrap.block_days;
  const limits = plan.criteria;
  const days = calendar.reduce((total, c) => total + c.days, 0);
  const demo = review.scope === "demo";
  const put = (id, text) => { byId(id).textContent = text; };
  const date = iso => iso.split("-").reverse().join(".");
  const colour = x => x < 0 ? "negative" : x > 0 ? "positive" : "";
  const half = index => ((index % 2) + 1) + "-е полугодие " + windows[index][1].slice(0, 4);
  function node(tag, text, style) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (style) el.className = style;
    return el;
  }
  function num(x, places = 2) {
    if (x !== 0 && Math.abs(x) < 10 ** -places)
      return x.toExponential(2).replace(".", ",");
    return x.toLocaleString("ru-RU", {minimumFractionDigits: places, maximumFractionDigits: places});
  }
  const sign = x => (x > 0 ? "+" : "") + num(x);
  const probability = x => num(x, 4);
  function heading(table, labels) {
    const tr = table.createTHead().insertRow();
    for (const label of labels) {
      const th = node("th", label);
      th.scope = "col";
      tr.append(th);
    }
    return table.createTBody();
  }
  function addRow(body, label, values) {
    const tr = body.insertRow();
    const th = node("th", label);
    th.scope = "row";
    tr.append(th);
    for (const text of values) tr.append(node("td", text));
    return tr;
  }
  function metric(target, label, value, note) {
    const item = node("div");
    item.append(node("span", label), node("strong", sign(value), colour(value)));
    if (note) item.append(node("small", note));
    target.append(item);
  }

  put("origin", demo ? "DEMO · учебный расчёт" : "Исследование · источник не подтверждён");
  const family = selected.family === "sma" ? "SMA" : "Импульс";
  put("candidate", selected.symbol + " · " + family + " " + selected.period);
  put("period", date(windows[0][1]) + " — " + date(windows.at(-1)[2]) + " · UTC ");
  byId("period").append(node("span", review.candidate));
  const cost = value => value + " б.п. за сторону";
  metric(byId("metrics"), "Базовый расчёт", selected.edge, cost(fee) + ", лаг " + baseLag + " день");
  metric(byId("metrics"), "Двойные расходы", selected.stress, cost(doubleFee) + ", лаг " + baseLag + " день");
  metric(byId("metrics"), "Позже на день", selected.late, cost(fee) + ", лаг " + extraLag + " дня");

  const blocks = rows.map(r => r.period + " дн.");
  const folds = heading(byId("windows"), ["Период", ...blocks]);
  const scale = Math.max(...rows.flatMap(r => r.windows.map(Math.abs)));
  function showFold(index) {
    const [train, start, end] = windows[index];
    const point = calendar[index];
    for (const [i, button] of Array.from(folds.querySelectorAll("button")).entries())
      button.setAttribute("aria-pressed", i === index);
    const averages = node("div", null, "trio");
    for (const r of rows) metric(averages, r.period + " дн.", point.without[r.id]);
    byId("detail").replaceChildren(
      node("h3", half(index) + " · " + point.days + " дн."),
      node("p", "Предыстория " + date(train) + " — " + date(point.trainEnd)),
      node("p", "Проверка " + date(start) + " — " + date(end)),
      node("h3", "Без этого полугодия · " + point.remaining + " дн."),
      node("p", "Среднее в б.п. за день"), averages
    );
  }
  windows.forEach(([, start], i) => {
    const tr = addRow(folds, "", rows.map(r => sign(r.windows[i])));
    const button = node("button", (i % 2 ? "II" : "I") + " · " + start.slice(0, 4));
    button.setAttribute("aria-label", "Разобрать " + half(i));
    button.onclick = () => showFold(i);
    tr.cells[0].append(button);
    rows.forEach((r, col) => {
      const x = r.windows[i];
      const track = node("span", null, "track");
      track.setAttribute("aria-hidden", "true");
      const bar = node("span");
      bar.style.width = (scale ? Math.abs(x) / scale * 50 : 0) + "%";
      bar.style[x < 0 ? "right" : "left"] = "50%";
      track.append(bar);
      tr.cells[col + 1].append(track);
    });
  });
  showFold(0);

  put("rule", "Кандидат " + review.candidate + ". Значения до округления доступны в сравнении ниже.");
  const cutoffs = heading(byId("limits"), ["Показатель", "Значение", "Порог"]);
  addRow(cutoffs, "К удержанию", [sign(selected.edge), "> 0"]);
  addRow(cutoffs, "При двойных расходах", [sign(selected.stress), "> 0"]);
  addRow(cutoffs, "Полных циклов", [selected.cycles, "≥ " + limits.min_cycles]);
  addRow(cutoffs, "Полугодий выше нуля", [selected.wins + " из " + plan.folds, "≥ " + limits.min_positive_folds]);
  addRow(cutoffs, "Макс. просадка", [num(selected.dd) + " %", "≤ " + num(selected.holdDD) + " %"]);
  addRow(cutoffs, "Скорр. p · " + main + " дн.", [probability(selected.p[main]), "≤ " + num(limits.max_adjusted_p)]);
  put("bootstrap", "Предел просадки равен просадке удержания. Поправка на перебор учитывает максимум по " +
    plan.universe + " вариантам. Для каждой длины блока проверено " + num(plan.bootstrap.resamples, 0) +
    " повторов. Основной блок — " + main + " дней.");

  put("sensitivity", "Периоды рассчитаны для " + selected.symbol + ". Расходы меняются у правила и удержания, " +
    "дополнительная задержка — только у правила. Средние указаны в б.п. за день.");
  const comparison = byId("comparison");
  function compare(exact) {
    comparison.classList.toggle("exact", exact);
    comparison.replaceChildren();
    const body = heading(comparison, ["Показатель", ...blocks]);
    const line = (name, get, format = String) => {
      const tr = addRow(body, name, rows.map(r => (exact ? String : format)(get(r))));
      if (format === sign) rows.forEach((r, i) => { tr.cells[i + 1].className = colour(get(r)); });
    };
    addRow(body, "Роль", ["Сосед", "Кандидат", "Сосед"]);
    line("К удержанию", r => r.edge, sign);
    line("Двойные расходы", r => r.stress, sign);
    line("Позже на день", r => r.late, sign);
    line("Полугодий выше нуля", r => r.wins);
    line("Просадка правила, %", r => r.dd, num);
    line("Просадка удержания, %", r => r.holdDD, num);
    line("Полных циклов", r => r.cycles);
    line("Исполнений", r => r.fills);
    line("Оборот", r => r.turnover, num);
    for (const b of [main, low, high]) line("Скорр. p · " + b + " дн.", r => r.p[b], probability);
    if (exact) {
      for (const tr of body.rows) blocks.forEach((label, i) => { tr.cells[i + 1].dataset.period = label; });
    }
    byId("precision").setAttribute("aria-pressed", exact);
  }
  compare(false);
  byId("precision").onclick = () => compare(byId("precision").getAttribute("aria-pressed") !== "true");
  put("selection", "Из " + plan.eligible + " основных вариантов к рецензии передаётся один. Среди прошедших пороги " +
    "первым идёт вариант с наибольшим средним преимуществом, затем с меньшим оборотом. Последний критерий — " +
    "порядок идентификаторов. Соседние периоды в отборе не участвуют.");

  put("verification", "Сравнение с LEAN · " + plan.universe + " вариантов × " + num(days, 0) + " дней · " +
    num(plan.universe * days, 0) + " дневных записей без расхождений.");
  for (const [name, value] of [
    ["Кандидат", review.candidate], ["Область", review.scope], ["Паспорт", review.packet],
    ["Протокол", review.protocol], ["Набор данных", review.dataset], ["Сводка серии", review.search],
    ["Максимумы бутстрэпа", bootstrap], ["Расчёт LEAN", review.lean], ["Сравнение с LEAN", review.comparison],
    ...rows.map(r => [r.id + ".json", r.hash])
  ]) byId("sources").append(node("dt", name), node("dd", value));

  const download = byId("download");
  download.onclick = () => {
    const blob = new Blob([JSON.stringify(form, null, 2) + "\n"], {type: "application/json;charset=utf-8"});
    const link = document.createElement("a");
    link.download = (demo ? "DEMO-" : "") + "review-" + review.candidate + "-" + review.packet.slice(0, 12) + ".json";
    link.href = URL.createObjectURL(blob);
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  };
  download.disabled = false;
})();
