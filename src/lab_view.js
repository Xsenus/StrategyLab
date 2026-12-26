"use strict";
const $ = id => document.getElementById(id);
const fmt = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const dates = new Intl.DateTimeFormat("ru-RU", {timeZone: "UTC"});
const date = value => dates.format(new Date(value));
const pct = n => fmt.format(n) + " %";
const names = {sma: "SMA", momentum: "Импульс", rsi: "RSI", macd: "MACD",
  bollinger: "Боллинджер", breakout: "Пробой", atr: "ATR"};
const phase = {research: "Исследование", explore: "Подбор", validation: "Проверка"};
const verdicts = {EXPLORE: "Подбор", NEIGHBOR: "Соседнее окно", INSUFFICIENT: "Мало данных",
  REVIEW: "На разбор", INVESTIGATE: "На разбор", REJECTED: "Отклонено", REJECT: "Отклонено"};
const action = {BUY: "Покупка", SELL: "Продажа", BLOCKED: "Пропуск"};
const size = 6;
let items = [], filtered = [], current, page = 0, drawdown = false;

function el(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}
function fields(id, pairs) {
  $(id).replaceChildren(...pairs.map(([label, value]) => {
    const group = document.createElement("div");
    group.append(el("dt", label), el("dd", value));
    return group;
  }));
}
function download(name, raw) {
  const url = URL.createObjectURL(new Blob([raw], {type: "application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = name + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
function init() {
  const source = JSON.parse($("data").textContent);
  $("demo").hidden = !source.demo;
  $("protocol").onclick = () => download("search-v1", source.plan);
  for (const pack of source.series) {
    const run = JSON.parse(pack.summary);
    const stage = phase[run.spec.mode] + " · " + pack.digest.slice(0, 8);
    $("series").add(new Option(stage, pack.digest));
    for (const r of run.rows) {
      const rule = r.family.split("-and-").map(v => names[v]).join(" + ") + " " + r.period;
      items.push({pack, run, stage, r, rule, verdict: verdicts[r.status]});
    }
  }
  for (const title of new Set(items.map(x => x.verdict))) $("status").add(new Option(title, title));
  initSections(source);/* NIGHT_CONTROLS */
  $("scope").textContent = "Серий — " + source.series.length + "   ·   Вариантов — " + items.length +
    "   ·   Дневные свечи UTC";
  if (!items.length) {
    $("title").textContent = "Утренняя сводка";
    $("scope").textContent = "Диагностика задания · время Новосибирска";
    document.querySelector("footer").hidden = true;
    return;
  }
  $("filters").onchange = filter;
  $("filters").onsubmit = e => e.preventDefault();
  $("filters").onreset = event => {
    event.preventDefault();
    for (const id of ["series", "pair", "status"]) $(id).value = "";
    filter();
  };
  $("again").onclick = () => { $("filters").reset(); $("series").focus(); };
  $("prev").onclick = () => turn(-1);
  $("next").onclick = () => turn(1);
  $("open").onclick = openCard;
  $("close").onclick = () => $("card").close();
  $("card").onclose = () => {
    if (document.activeElement === document.body) $("open").focus();
  };
  $("balance").onclick = () => { drawdown = false; chart(); };
  $("dd").onclick = () => { drawdown = true; chart(); };
  filter();
}
function filter() {
  filtered = items.filter(x =>
    (!$("series").value || x.pack.digest === $("series").value) &&
    (!$("pair").value || x.r.symbol === $("pair").value) &&
    (!$("status").value || x.verdict === $("status").value));
  page = 0;
  current = filtered[0];
  $("count").textContent = filtered.length + " из " + items.length;
  $("empty").hidden = !!current;
  $("detail").hidden = !current;
  $("pages").hidden = filtered.length <= size;
  render();
}
function turn(by) {
  page += by;
  current = filtered[page * size];
  render();
  const target = by > 0 ? "next" : "prev";
  ($(target).disabled ? $(by > 0 ? "prev" : "next") : $(target)).focus();
}
function render() {
  const part = filtered.slice(page * size, (page + 1) * size);
  $("rows").replaceChildren(...part.map(x => {
    const btn = document.createElement("button");
    const info = document.createElement("span");
    info.append(el("b", x.rule), el("small", x.r.symbol + " · " + x.stage));
    const value = document.createElement("span");
    value.append(el("b", pct(x.r.net)), el("small", x.verdict));
    btn.append(info, value);
    btn.setAttribute("aria-pressed", String(current === x));
    btn.onclick = () => {
      current = x;
      for (const child of $("rows").children) child.setAttribute("aria-pressed", String(child === btn));
      detail();
      if (matchMedia("(max-width: 930px)").matches) $("name").focus();
    };
    return btn;
  }));
  $("prev").disabled = page === 0;
  $("next").disabled = (page + 1) * size >= filtered.length;
  $("page").textContent = (page + 1) + " из " + Math.ceil(filtered.length / size);
  if (current) detail();
}
function detail() {
  const {run, r, stage, rule, pack, verdict} = current;
  current.data = JSON.parse(pack.variants[r.id]);
  $("stage").textContent = stage;
  $("verdict").textContent = verdict;
  $("name").textContent = rule + " · " + r.symbol;
  $("range").textContent = date(run.first) + " — " + date(run.last) + " · " + run.days + " дн.";
  const costs = current.data.trades.reduce((a, t) => a + t.fee, 0);
  fields("metrics", [
    ["После затрат", pct(r.net)], ["Удержание", pct(r.hold)], ["Разница, п.п.", fmt.format(r.net - r.hold)],
    ["Затраты, USDT", fmt.format(costs)], ["Макс. просадка", pct(-r.dd || 0)], ["Исполнено сделок", r.fills],
  ]);
  chart();/* COMPARISON_LINK *//* NIGHT_LINK */
}
function chart() {
  const {run, data, r} = current;
  $("balance").setAttribute("aria-pressed", String(!drawdown));
  $("dd").setAttribute("aria-pressed", String(drawdown));
  const lines = [data.hold, data.curve].map(line => {
    let peak = run.capital;
    return line.map(v => {
      peak = Math.max(peak, v);
      return drawdown ? 100 * (v / peak - 1) : v;
    });
  });
  const min = Math.min(...lines.flat()), max = Math.max(...lines.flat());
  const low = min === max ? min - 1 : min;
  const unit = drawdown ? "%" : "USDT";
  $("plot").setAttribute("aria-label", drawdown ?
    "Максимальная просадка правила " + pct(r.dd) + ", удержания " + pct(r.holdDD) :
    "Капитал в USDT. Правило " + fmt.format(data.curve.at(-1)) + ", удержание " + fmt.format(data.hold.at(-1)));
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 640 200");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  for (const line of lines) {
    const path = document.createElementNS(svg.namespaceURI, "polyline");
    path.setAttribute("points", line.map((v, i) =>
      (i * 640 / (line.length - 1)).toFixed(2) + "," + (5 + 190 * (max - v) / (max - low)).toFixed(2)).join(" "));
    svg.append(path);
  }
  const axis = document.createElement("div");
  for (const value of [max, (max + low) / 2, low]) axis.append(el("span", fmt.format(value)));
  const time = document.createElement("div");
  time.append(el("span", date(run.first)), el("span", date(run.last)));
  $("plot").replaceChildren(axis, svg, el("small", unit), time);
}
function openCard() {
  const {run, r, pack, data, verdict, stage} = current;
  $("choice").textContent = $("name").textContent;
  $("argument").textContent = stage + " · " + verdict + " · " + $("range").textContent;
  const info = r.proposal ? [r.proposal.hypothesis, r.proposal.falsifier, ...r.reasons] : r.reasons;
  $("reasons").replaceChildren(...info.map(v => el("li", v)));
  const daily = n => fmt.format(n) + " б.п./день";
  const checks = [
    ["К удержанию", daily(r.edge)], ["К удержанию при 20 б.п.", daily(r.stress)],
    ["К удержанию при лаге 2 дня", daily(r.late)], ["Просадка удержания", pct(-r.holdDD || 0)],
  ];
  if (r.windows.length) checks.push(["Полугодий с преимуществом", r.wins + " из " + r.windows.length]);
  if (run.research) checks.push(["Платных вызовов в серии", run.research.paidCalls],
    ["Группа", r.proposal.arm === "baseline" ? "Контроль" : "Исследователь"]);/* NIGHT_CHECKS */
  fields("checks", checks);/* VALIDATION_REPLAY */
  $("tradeNote").textContent = data.trades.length > 10 ?
    "Последние 10 событий из " + data.trades.length + ". Весь журнал доступен в расчёте." :
    data.trades.length ? "Все события в обратном порядке." : "За этот период сделок не было.";
  $("trades").replaceChildren(...data.trades.slice(-10).reverse().map(t => {
    const line = document.createElement("div");
    line.append(el("span", date(t.day)), el("span", action[t.action]), el("span", "Затраты " + fmt.format(t.fee) + " USDT"));
    return line;
  }));
  $("hashes").parentElement.open = false;
  fields("hashes", [["Серия", pack.digest], ["Снимок", run.dataset], ["Параметры и код", run.fingerprint],
    [/* PROTOCOL_SCOPE */"Протокол", run.protocol], ["Расчёт", r.hash], ["Параметры серии", JSON.stringify(run.spec)]]);
  const prefix = $("demo").hidden ? "" : "DEMO-";
  $("variant").onclick = () => download(prefix + r.id + "-" + r.hash.slice(0, 8), pack.variants[r.id]);
  $("summary").onclick = () => download(prefix + "summary-" + pack.digest.slice(0, 8), pack.summary);
  $("card").showModal();
  $("card").scrollTop = 0;
}
try { init(); } catch {
  $("main").hidden = true;
  $("error").hidden = false;
}
