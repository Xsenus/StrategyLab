"use strict";
const $ = (id) => document.getElementById(id);
const node = (tag, text, cls) => {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
const span = (t, cls) => node("span", t, cls);
const put = (id, t) => ($(id).textContent = t);
const fmt = (x, n = 2) =>
  x.toLocaleString("ru-RU", {
    minimumFractionDigits: n,
    maximumFractionDigits: n,
  });
const pct = (x) => fmt(x) + "%";
const delta = (x) =>
  span((x > 0 ? "+" : "") + pct(x), x > 0 ? "gain" : x < 0 ? "loss" : "");
const price = (x) => fmt(x, x < 1 ? 6 : x < 100 ? 4 : 2);
const utc = (ms) =>
  new Date(ms).toISOString().slice(5, 19).replace("T", " ") + " UTC";
const families = { short: "Шорт", rebound: "Отскок", trend: "Тренд" };
const arms = {
  portfolio: "Основной",
  observation: "Наблюдение",
  equal: "Равные доли",
};
const universe = "BTC ETH BNB XRP SOL DOGE ADA LTC LINK AVAX TRX NEAR".split(
  " ",
);
const url = new URL(location.href);
const initial = (
  url.searchParams.get("assets") || "BTC-ETH-BNB-XRP-SOL-DOGE"
).split("-");
let paper = url.hash === "#paper",
  coin = "BTC",
  family,
  arm = "portfolio",
  state,
  snapshot,
  busy = false,
  timer,
  sequence = 0;
const assets = () =>
  [...$("assets").querySelectorAll("input:checked")]
    .map((el) => el.value)
    .sort();
const path = () => "/api/fleet/" + assets().join("-") + "/" + $("frame").value;
const livePath = (hash) => "/api/fleet-live/" + hash;
const pressed = (el, yes) => el.setAttribute("aria-pressed", String(yes));
function choices(id, items, change) {
  for (const [key, label] of Object.entries(items)) {
    const b = node("button", label);
    b.dataset.key = key;
    b.onclick = () => change(key);
    $(id).append(b);
  }
}
function select(id, value) {
  for (const el of $(id).children) pressed(el, el.dataset.key === value);
}
function table(id, labels, rows) {
  const tbl = node("table"),
    h = tbl.createTHead().insertRow(),
    body = tbl.createTBody();
  for (const label of labels) h.append(node("th", label));
  for (const row of rows) {
    const tr = body.insertRow();
    for (const cell of row) tr.insertCell().append(cell);
  }
  const wrap = $(id);
  wrap.replaceChildren(tbl);
  wrap.className = "scroll";
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute(
    "aria-label",
    wrap.parentElement.querySelector("h2").innerText,
  );
}
function pair(label, value) {
  const el = node("div");
  el.append(
    span(label, "muted"),
    typeof value === "object" ? value : node("strong", value),
  );
  return el;
}
function save(data, name) {
  const a = node("a");
  a.download = name + ".json";
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }),
  );
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
function model() {
  return (
    state.report.folds[+$("windowSelect").value]?.model ?? state.report.model
  );
}
function predicate(name, n, up) {
  const op = up ? ">" : "<";
  return (
    {
      break: "Пробой " + (up ? "максимума" : "минимума") + " за ",
      mean: "Цена " + op + " средней за ",
      momentum: "Цена " + op + " цены ",
      recover: "Возврат выше средней за ",
      bounce: "Рост от минимума за ",
      discount: "Рост ниже средней за ",
      turn: "Рост после снижения за ",
    }[name] +
    n +
    " св." +
    (name === "momentum" ? " назад" : "")
  );
}
function describe([f, e, n, x, m, g, size, stop, hold, extra, escape]) {
  return {
    family: state.report.labels[f],
    entry:
      (f === "trend" ? "Рост" : "Снижение") +
      " · " +
      predicate(e, n, f !== "short") +
      { none: "", accelerate: " и ускорение", impulse: " и сильный импульс" }[
        extra
      ],
    exit:
      predicate(x, m, f === "short") +
      {
        none: "",
        step: " или встречный шаг",
        double: " или два встречных шага",
      }[escape],
    risk:
      "Доля " +
      size / 100 +
      "% · стоп " +
      (stop ? pct(stop / 100) : "выкл.") +
      " · до " +
      hold +
      " св. · " +
      (g === "strict" ? "выход при смене режима" : "допустим боковик"),
  };
}
function passed(t) {
  return (
    t.metrics.cycles >= 2 && Math.min(t.metrics.netPct, t.metrics.stressPct) > 0
  );
}
function rule() {
  const m = model(),
    best = m.winners[coin];
  family ??= best.gene[0];
  select("pool", coin);
  select("family", family);
  put("coin", coin);
  const t = m.trials
    .filter((x) => x.asset === coin && x.gene[0] === family)
    .sort((a, b) => passed(b) - passed(a) || b.score - a.score)[0];
  const d = t.id === best.id ? best.rule : describe(t.gene),
    metrics = t.metrics;
  const reason =
    metrics.cycles < 2
      ? "Меньше двух циклов"
      : metrics.netPct <= 0
        ? "Нет прибыли после издержек"
        : metrics.stressPct <= 0
          ? "Нет прибыли при двойных издержках"
          : t.id === best.id
            ? "Прошла отбор"
            : "Уступила лидеру по оценке";
  const summary = node("div", null, "metricsRow");
  summary.append(
    pair("Доход", delta(metrics.netPct)),
    pair("Издержки ×2", delta(metrics.stressPct)),
    pair("Просадка", pct(metrics.ddPct)),
    pair("Циклы", metrics.cycles),
  );
  $("rules").replaceChildren(
    node("h3", d.family),
    pair("Вход", d.entry),
    pair("Выход", d.exit),
    pair("Риск", d.risk),
    summary,
    node(
      "p",
      reason + " · проверок " + m.counts[coin][family],
      passed(t) ? "gain" : "muted",
    ),
    node(
      "p",
      "Вариант №" +
        t.id +
        (t.parents.length
          ? " · родители №" + t.parents.join(" и №")
          : " · случайная генерация"),
      "muted",
    ),
  );
  const leader = m.leaders?.[coin];
  if (leader) {
    const detail = node("details");
    detail.append(
      node(
        "summary",
        "Наблюдение · №" +
          leader.id +
          " · " +
          pct(m.observation.weightsBps[coin] / 100),
      ),
      node(
        "p",
        leader.rule.family +
          " · доход " +
          pct(leader.metrics.netPct) +
          " · издержки ×2 " +
          pct(leader.metrics.stressPct),
      ),
      node("p", "Вход · " + leader.rule.entry),
      node("p", "Выход · " + leader.rule.exit),
      node("p", leader.rule.risk),
    );
    $("rules").append(detail);
  }
}
function allocation() {
  const { plan } = state.report,
    m = model(),
    a = m.allocation;
  put("trainDates", "Обучение · " + m.trainStart + " — " + m.trainEnd);
  put("reserve", "В USDT " + pct(a.cashBps / 100));
  put(
    "allocationText",
    a.cashBps === 10000
      ? "Ни одна стратегия не прошла фильтр. Основной счёт остаётся в USDT."
      : "Доли ограничивают размер позиции. Вход возможен только по сигналу стратегии.",
  );
  if (!plan.assets.includes(coin)) coin = plan.assets[0];
  family = null;
  const total = (key) => Object.values(m.counts[key]).reduce((a, b) => a + b);
  const largest = Math.max(...plan.assets.map(total));
  $("pool").replaceChildren(
    ...plan.assets.map((key) => {
      const b = node("button", null, "pickRow"),
        bar = span(null, "track");
      b.dataset.key = key;
      for (const f of Object.keys(families)) {
        const part = span(null, f);
        part.style.width = (100 * m.counts[key][f]) / largest + "%";
        bar.append(part);
      }
      b.append(
        node("strong", key),
        bar,
        span(total(key)),
        span(pct((a.weightsBps[key] || 0) / 100)),
      );
      b.setAttribute(
        "aria-description",
        Object.entries(families)
          .map(([f, v]) => v + " " + m.counts[key][f])
          .join(", "),
      );
      b.onclick = () => {
        coin = key;
        family = null;
        rule();
      };
      return b;
    }),
  );
  put(
    "trialNote",
    "Проверено вариантов — " +
      m.evaluated +
      ". Из них по первым результатам — " +
      m.adaptive +
      ". Нажмите на монету, чтобы изучить правила.",
  );
  put(
    "groups",
    "Группы активов · " + a.groups.map((g) => g.join(", ")).join("  /  "),
  );
  table(
    "matrix",
    ["Пара", ...plan.assets],
    plan.assets.map((k) => [
      k,
      ...plan.assets.map((j) => {
        const rho = a.correlations[k][j];
        return span(
          rho == null ? "—" : fmt(rho),
          j !== k && Math.abs(rho) >= 0.75 ? "correlated" : "",
        );
      }),
    ]),
  );
  rule();
}
function study() {
  const { folds } = state.report;
  table(
    "months",
    [
      "Проверка",
      "Основной",
      "Просадка",
      "Сделки",
      "Издержки ×2",
      "Наблюдение",
      "Равные доли",
    ],
    folds.map(({ month, results: r }) => [
      month,
      delta(r.portfolio.netPct),
      pct(r.portfolio.ddPct),
      String(r.portfolio.fills),
      delta(r.stress.netPct),
      delta(r.observation.netPct),
      delta(r.equal.netPct),
    ]),
  );
  const n = folds.filter((f) => f.results.portfolio.fills > 0).length;
  put(
    "outcome",
    "Месяцев со сделками на основном счёте — " +
      n +
      " из 3. " +
      (n < 3 ? "Месяцы без сделок дают нулевую доходность. " : "") +
      "Состав для виртуальной торговли обучен заново на сентябре — ноябре и в эту таблицу не входит.",
  );
  allocation();
}
let savedSessions = [];
function listSessions(items) {
  const pinned = url.searchParams.get("study") || "";
  if (
    JSON.stringify(items) !== JSON.stringify(savedSessions) ||
    $("sessions").value !== pinned
  ) {
    savedSessions = items;
    const options = items.map(
      (item) =>
        new Option(
          item.symbols +
            " · " +
            item.frame +
            " · " +
            utc(item.startedMs) +
            " · " +
            item.digest.slice(0, 10),
          item.digest,
        ),
    );
    if (pinned && !items.some((item) => item.digest === pinned))
      options.push(new Option("Сохранённый · " + pinned.slice(0, 10), pinned));
    $("sessions").replaceChildren(
      new Option("Последний расчёт", ""),
      ...options,
    );
    $("sessions").value = pinned;
  }
  $("sessionsLabel").hidden = !items.length && !pinned;
}
function openSession(digest) {
  const item = savedSessions.find((s) => s.digest === digest);
  if (item) {
    for (const checkbox of $("assets").querySelectorAll("input"))
      checkbox.checked = item.symbols.split("-").includes(checkbox.value);
    $("frame").value = item.frame;
    paper = true;
    url.searchParams.set("study", item.digest);
  } else url.searchParams.delete("study");
  navigate(true, true);
}
const needsNewSession = (error) => ["FLEET_LAG", "PAPER_LIMIT"].includes(error);
function monitoring() {
  const watching = state.watching;
  const active = !!watching && watching === state.digest;
  $("active").hidden = !watching || active;
  if (watching && !active)
    put(
      "activeText",
      "Уже работает другой симулятор · " + watching.slice(0, 12),
    );
  $("toggleLive").disabled =
    busy ||
    !state.enabled ||
    !snapshot ||
    (!!watching && !active) ||
    (!active && needsNewSession(snapshot.status?.error)) ||
    (!active && !state.report?.model.leaders);
  $("openOther").hidden = !savedSessions.some((s) => s.digest === watching);
  $("stopOther").disabled = busy;
  $("fresh").disabled = busy;
  $("fresh").hidden =
    !!watching ||
    !state.enabled ||
    !snapshot?.status?.session ||
    !state.report?.model.leaders;
  put(
    "toggleLive",
    active
      ? "Остановить"
      : snapshot?.status?.session
        ? "Возобновить"
        : "Начать наблюдение",
  );
  return active;
}
function ledger() {
  const status = snapshot.status,
    s = status?.session;
  const active = monitoring();
  $("session").hidden = $("logBox").hidden = !s;
  const terminal = needsNewSession(status?.error);
  const stale = status && Date.now() - status.checkedMs > 60000;
  const text = !state.report.model.leaders
    ? "Архив предыдущей версии. Для запуска выберите новый расчёт."
    : terminal
      ? "Превышен лимит сессии или пропущено более 500 интервалов. Нужна новая сессия."
      : status?.error === "FLEET_FUTURE"
        ? "Время биржи отстаёт от последней записи. Возобновите наблюдение, когда время синхронизируется. Счета сохранены."
        : snapshot.failed
          ? "Процесс остановлен с ошибкой. Проверьте журнал."
          : status?.error
            ? "Нет свежей котировки · " +
              status.error +
              (active && status.retryAt
                ? " · повтор после " + utc(status.retryAt)
                : "")
            : active
              ? s
                ? "Наблюдение включено · обновление цен примерно каждые 15 секунд"
                : "Подготовка истории и проверка данных…"
              : s
                ? "Наблюдение остановлено. Показано сохранённое состояние."
                : "При запуске будут загружены 240 закрытых свечей. Первое исполнение возможно на следующем закрытии.";
  put("liveState", text + (stale && active ? " Цены устарели." : ""));
  $("liveState").classList.toggle(
    "loss",
    !!status?.error || snapshot.failed || (!!stale && active),
  );
  if (!s) return;
  select("accounts", arm);
  for (const b of $("accounts").children) {
    const k = b.dataset.key,
      value = status.marks[k] ?? s.accounts[k].equity;
    b.replaceChildren(
      span(arms[k]),
      node("strong", fmt(value) + " USDT"),
      delta((value - 10000) / 100),
    );
  }
  const a = s.accounts[arm],
    m = state.report.model,
    px = status.ticker ?? s.prices;
  const comment =
    arm === "portfolio"
      ? m.allocation.cashBps === 10000
        ? "Все стратегии отклонены на обучении. Капитал остаётся в USDT."
        : "Основной портфель использует только прошедшие отбор стратегии."
      : arm === "observation"
        ? "Экспериментальный счёт лидеров до фильтра прибыльности. Сохраняются лимиты корреляции."
        : "Ориентир покупает равные доли один раз и удерживает активы.";
  put(
    "explain",
    a.insolvent
      ? "Средств недостаточно. Торговля на счёте прекращена."
      : comment,
  );
  $("stats").replaceChildren(
    pair("На закрытии", fmt(a.equity)),
    pair("Свободно", fmt(a.freeCash)),
    pair("Просадка", pct(a.ddPct)),
    pair("Исполнения", a.fills),
    pair("Комиссия", fmt(a.feePaid)),
    pair("Проскальзывание", fmt(a.slipPaid)),
    pair("Заём", fmt(a.borrowPaid)),
    pair("Маржин-коллы", a.marginCalls),
  );
  put(
    "asof",
    (status.ticker ? "Оценка на " : "Цены закрытия · ") +
      utc(status.ticker ? status.checkedMs : s.closeMs),
  );
  $("positions").replaceChildren(
    ...s.assets.map((k) => {
      const line = node("div", null, "position"),
        value = a.positions[k] * px[k];
      line.append(
        node("strong", k),
        span(price(px[k])),
        span(state.report.regimes[s.states[k]]),
        span(fmt(value), value < 0 ? "loss" : ""),
        span(pct(s.pending[arm][k] / 100)),
      );
      return line;
    }),
  );
  put(
    "cursor",
    "Старт · " +
      utc(s.startedMs) +
      " · последнее закрытие " +
      utc(s.closeMs) +
      " · шагов " +
      s.steps +
      ". Минус обозначает шорт. Цель задаётся на следующее закрытие.",
  );
  put("proof", "SHA-256 · " + s.head);
  if ($("events").dataset.head !== s.head || $("events").dataset.arm !== arm) {
    $("events").dataset.head = s.head;
    $("events").dataset.arm = arm;
    const rows = s.events
      .filter((e) => e.arm === arm)
      .reverse()
      .map((e) => [
        utc(e.closeMs),
        e.asset,
        e.action === "BUY" ? "Покупка" : "Продажа",
        fmt(e.quantity, 7),
        price(e.price),
        fmt(e.fee, 4),
        fmt(e.slip, 4),
        e.catchup ? "Восстановлено" : "В потоке",
      ]);
    if (rows.length)
      table(
        "events",
        [
          "Закрытие",
          "Актив",
          "Операция",
          "Количество",
          "Цена",
          "Комиссия",
          "Скольжение",
          "Источник",
        ],
        rows,
      );
    else
      $("events").replaceChildren(
        node(
          "p",
          a.fills
            ? "В последних событиях операций по этому счёту нет."
            : "На этом счёте пока нет исполнений.",
          "muted note",
        ),
      );
  }
}
function quota() {
  const count = assets().length,
    trials = +$("trials").value;
  put(
    "budget",
    count < 2
      ? "Выберите от 2 до 12 монет"
      : $("trials").validity.valid
        ? "Проверок за 4 окна · " + fmt(count * trials * 4, 0)
        : "От 12 до 48 попыток",
  );
  $("launch").disabled =
    busy || !state?.enabled || !!state.running || count < 2;
}
function display() {
  quota();
  if (!state) return;
  const r = state.report;
  $("research").hidden = paper || !r;
  $("live").hidden = !paper || !r;
  $("download").hidden = !r;
  const info = r
    ? "Отчёт · активов " +
      r.plan.assets.length +
      " · " +
      r.plan.frame +
      " · попыток на актив " +
      r.plan.trials +
      " · зерно " +
      r.plan.seed
    : "Для этого состава ещё нет отчёта. Запустите поиск.";
  put(
    "message",
    !state.enabled
      ? "Симулятор отключён в тестовой среде."
      : (state.running
          ? "Идёт поиск · " + state.running + ". "
          : state.failed
            ? "Поиск не завершён. "
            : "") + info,
  );
  put("digest", r ? "SHA-256 отчёта · " + state.digest : "");
  monitoring();
  if (paper && snapshot) ledger();
}
async function request(endpoint, post = false) {
  const response = await fetch(endpoint, {
    cache: "no-store",
    ...(post
      ? { method: "POST", headers: { "X-StrategyLab": "1" }, body: "" }
      : {}),
  });
  if (!response.ok)
    throw new Error(
      response.status === 409
        ? "Операция недоступна. Проверьте занятость и общую остановку."
        : "Ошибка запроса · " + response.status,
    );
  if (!post) return response.json();
}
async function load(force = false) {
  if (busy) return;
  clearTimeout(timer);
  const current = ++sequence;
  quota();
  if (assets().length < 2) {
    put("message", "Для портфеля нужны хотя бы две монеты.");
    return;
  }
  try {
    if (force || !state || state.running || !paper || !state.digest) {
      const pin = url.searchParams.get("study");
      const [data, items] = await Promise.all([
        request(path() + (pin ? "?study=" + encodeURIComponent(pin) : "")),
        request("/api/fleet-sessions"),
      ]);
      if (current !== sequence) return;
      listSessions(items);
      const changed = data.digest !== state?.digest;
      if (changed) {
        snapshot = null;
        $("session").hidden = $("logBox").hidden = true;
      }
      state = data;
      if (changed && state.report) study();
    }
    if (paper && state.digest) {
      const data = await request(livePath(state.digest));
      if (current !== sequence) return;
      if (
        data.status?.session &&
        !savedSessions.some((s) => s.digest === state.digest)
      ) {
        const items = await request("/api/fleet-sessions");
        if (current !== sequence) return;
        listSessions(items);
      }
      snapshot = data;
      state.watching = data.watching;
    }
    display();
  } catch (err) {
    if (current === sequence) {
      put("message", "Не удалось обновить данные. " + err.message);
      put("liveState", "Связь прервана. Данные могут устареть.");
    }
  } finally {
    if (current === sequence)
      timer = setTimeout(
        () => load(false),
        state?.running ? 3000 : paper ? 5000 : 20000,
      );
  }
}
async function command(endpoint) {
  if (busy) return;
  busy = true;
  ++sequence;
  clearTimeout(timer);
  quota();
  monitoring();
  let error;
  try {
    await request(endpoint, true);
    if (endpoint.startsWith("/api/fleet/")) {
      url.searchParams.delete("study");
      history.replaceState(null, "", url);
    }
  } catch (err) {
    error = err.message;
  }
  busy = false;
  quota();
  await load(true);
  if (error) put("message", error);
}
function navigate(changed = false, keepStudy = false) {
  if (changed && !keepStudy) url.searchParams.delete("study");
  url.searchParams.set("assets", assets().join("-"));
  url.searchParams.set("frame", $("frame").value);
  url.hash = paper ? "paper" : "";
  history.replaceState(null, "", url);
  pressed($("researchTab"), !paper);
  pressed($("liveTab"), paper);
  if (changed) {
    state = snapshot = null;
    $("research").hidden =
      $("live").hidden =
      $("active").hidden =
      $("download").hidden =
        true;
    put("message", "Загрузка…");
    put("digest", "");
  } else display();
  load(true);
}
for (const key of universe) {
  const label = node("label"),
    c = node("input");
  c.type = "checkbox";
  c.value = key;
  c.checked = initial.includes(key);
  c.onchange = () => navigate(true);
  label.append(c, span(key));
  $("assets").append(label);
}
if (
  [...$("frame").options].some((o) => o.value === url.searchParams.get("frame"))
)
  $("frame").value = url.searchParams.get("frame");
choices("family", families, (k) => {
  family = k;
  rule();
});
choices("accounts", arms, (k) => {
  arm = k;
  ledger();
});
$("windowSelect").onchange = allocation;
$("sessions").onchange = () => openSession($("sessions").value);
$("openOther").onclick = () => openSession(state.watching);
$("frame").onchange = () => navigate(true);
$("trials").oninput = quota;
$("researchTab").onclick = () => {
  paper = false;
  navigate();
};
$("liveTab").onclick = () => {
  paper = true;
  navigate();
};
$("refresh").onclick = () => load(true);
$("controls").onsubmit = (e) => {
  e.preventDefault();
  if (!$("launch").disabled)
    command(
      path() + "/" + Number($("trials").value) + "/" + Number($("seed").value),
    );
};
$("download").onclick = () => save(state.report, "fleet-" + state.digest);
$("savePaper").onclick = () =>
  save(snapshot.status, "paper-" + snapshot.status.session.head);
$("toggleLive").onclick = () =>
  command(
    livePath(state.digest) +
      (state.watching === state.digest ? "/stop" : "/start"),
  );
$("stopOther").onclick = () => command(livePath(state.watching) + "/stop");
$("fresh").onclick = () => {
  if (
    confirm(
      "Начать с 10 000 USDT на каждом счёте? Предыдущий журнал останется в архиве по его хешу.",
    )
  )
    command(livePath(state.digest) + "/fresh");
};
navigate();
