"use strict";
const $ = (id) => document.getElementById(id);
const icons = {
  moon: "M20 14A9 9 0 0 1 10 3a9 9 0 1 0 10 11Z M17 4v6m-3-3h6",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  history: "M3 11a9 9 0 1 1 2 7M3 4v7h6m3-4v5l4 2",
  database:
    "M4 6c0-5 16-5 16 0s-16 5-16 0v12c0 5 16 5 16 0V6M4 12c0 5 16 5 16 0",
  help: "M9 9a3 3 0 1 1 4 3c-1 .6-1 1-1 2m0 3h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0",
  plus: "M12 5v14M5 12h14",
  download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  play: "M6 4l13 8-13 8z",
  x: "M6 6l12 12M18 6 6 18",
  arrow: "M4 12h16m-7-7 7 7-7 7",
  calendar: "M4 5h16v16H4zM8 3v5m8-5v5M4 11h16",
};
const icon = (name) =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" aria-hidden="true"><path d="${icons[name]}"/></svg>`;
document
  .querySelectorAll("[data-icon]")
  .forEach((b) => b.insertAdjacentHTML("afterbegin", icon(b.dataset.icon)));
const labels = {
  INSUFFICIENT: "Мало данных",
  REJECT: "Отклонена",
  INVESTIGATE: "На разбор",
  NEIGHBOR: "Соседнее окно",
  REJECTED: "Отклонена",
  REVIEW: "На разбор",
  EXPLORE: "Подбор",
  running: "Расчёт",
  queued: "В очереди",
  completed: "Завершён",
  failed: "Ошибка",
  cancelled: "Остановлен",
};
const pill = (s) => `<span class="pill ${s}">${labels[s]}</span>`;
const num = (v, d = 2) =>
  v == null
    ? "—"
    : v.toLocaleString("ru-RU", {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
      });
const sign = (n, d = 2) => (n > 0 ? "+" : "") + num(n, d);
const pct = (v) => sign(v) + "%";
const tone = (v) => (v > 0 ? "positive" : v < 0 ? "negative" : "");
const metric = (label, v) => `<div><small>${label}</small><b>${v}</b></div>`;
const asset = (s) =>
  `<span class="asset"><span class="coin ${s[0] === "E" ? "eth" : ""}" aria-hidden="true">${s[0] === "B" ? "₿" : "♦"}</span>${s}</span>`;
const rule = (r) => labelRule(r.family) + " " + r.period;
const day = (d) => d.split("-").reverse().join(".");
const time = (t) =>
  new Date(t).toLocaleString("ru-RU", {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
const mode = (m) =>
  m === "research"
    ? "Исследование ИИ"
    : m === "validation"
      ? "Проверка по протоколу"
      : "Подбор параметров";
const span = (m) =>
  m === "research" ? "2020" : m === "validation" ? "2021–2023" : "2019–2020";
const perPage = 10;
let state = { jobs: [], datasets: [] },
  run,
  report,
  detail,
  selected,
  sort = "edge",
  asc = false,
  page = 0,
  year = "",
  seq = 0,
  loadSeq = 0,
  pollSeq = 0,
  timer,
  submitting = false;
let route = "overview",
  observedId = null,
  lastActive = null,
  formId,
  visible = [],
  drawIndex;
const active = () =>
  state.jobs.find((j) => ["queued", "running"].includes(j.state));
const completed = () => state.jobs.find((j) => j.state === "completed");
const escape = (s) =>
  String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
async function api(path, body, signal) {
  const r = await fetch(
    "/api/" + path,
    body === undefined
      ? { signal }
      : {
          signal,
          method: "POST",
          headers: { "Content-Type": "application/json", "X-StrategyLab": "1" },
          body: JSON.stringify(body),
        },
  );
  const data = await r.text();
  if (!r.ok)
    throw Error(
      r.status === 409
        ? "Проверьте наличие данных и активных заданий."
        : r.status === 400
          ? "Проверьте параметры поиска."
          : "Не удалось получить данные. Проверьте службу и целостность файлов.",
    );
  return data ? JSON.parse(data) : null;
}
function error(message) {
  $("error").hidden = !message;
  $("error").textContent = message || "";
}
function note(message) {
  $("notice").hidden = !message;
  $("notice").textContent = message || "";
}
const demoReport = () => report?.source?.startsWith("DEMO") === true;
function scopeLabel() {
  // While opening a historical run, today's snapshots say nothing about
  // the scope of that run. Wait for its own report.
  const demo = route === "overview" && observedId
    ? demoReport()
    : state.datasets.some((d) => d.demo === true);
  $("demoScope").hidden = !demo;
}
function heading() {
  scopeLabel();
  $("title").textContent = {
    overview: "Поиск стратегий",
    runs: "История запусков",
    data: "Источники данных",
  }[route];
  $("period").innerHTML =
    route === "overview"
      ? report
        ? icon("calendar") +
          day(report.first) +
          " — " +
          day(report.last) +
          "  ·  " +
          mode(report.spec.mode) +
          " · запуск " + escape(run.id.slice(0, 8))
        : "Перебор правил на исторических свечах"
      : route === "runs"
        ? "Последние 100 заданий · время на этом компьютере"
        : "Рынок спот · дневные свечи UTC";
  $("export").hidden = route !== "overview" || !report;
}
function navigate() {
  route = ["runs", "data"].includes(location.hash.slice(1))
    ? location.hash.slice(1)
    : "overview";
  for (const id of ["runs", "data", "overview"]) $(id).hidden = route !== id;
  document
    .querySelectorAll("nav a")
    .forEach((a) =>
      a.hash === "#" + route
        ? a.setAttribute("aria-current", "page")
        : a.removeAttribute("aria-current"),
    );
  heading();
  if (route === "data") renderData();
  if (route === "runs") renderRuns();
  if (route === "overview") requestAnimationFrame(draw);
}
window.addEventListener("hashchange", navigate);
let queueBusy = false,
  lastStop = null;

async function timedRequest(path, body, timeout = 12000) {
  const controller = new AbortController();
  let deadline;
  try {
    // A server can commit the stop even if the response never reaches us.
    // Bound the entire read. A late response cannot settle this promise twice.
    return await Promise.race([
      api(path, body, controller.signal),
      new Promise((_, reject) => {
        deadline = setTimeout(() => {
          controller.abort();
          reject(Error("REQUEST_TIMEOUT"));
        }, timeout);
      }),
    ]);
  } finally {
    clearTimeout(deadline);
  }
}
function queueBlock() {
  if (queueBusy) return "Дождитесь подтверждения состояния очереди.";
  if (state.queueStopped === true) return "Очередь остановлена. Запуск новых заданий закрыт.";
  if (state.queueStopped !== false) return "Состояние очереди неизвестно. Дождитесь связи с лабораторией.";
  if (active()) return "Дождитесь завершения активного задания.";
  return "";
}
function renderQueue() {
  const stopped = state.queueStopped === true,
    open = state.queueStopped === false,
    confirmed = lastStop !== null,
    button = $("queueStop");
  $("start").disabled = !!queueBlock() || submitting;
  const phase = stopped ? "stopped" : open ? "open" : "unknown";
  $("testFlag").hidden = !lastStop?.test;
  if ($("queue").dataset.state === phase &&
      button.getAttribute("aria-disabled") === String(queueBusy)) return;
  $("queue").dataset.state = phase;
  if (!open && !completed() && !observedId)
    $("empty").innerHTML = "<h2>Завершённых расчётов пока нет</h2>";
  $("queueStatus").textContent = queueBusy
    ? confirmed ? "Проверяем очередь…" : "Останавливаем очередь…"
    : stopped ? "Очередь остановлена" : open ? "Очередь открыта" : "Состояние очереди неизвестно";
  $("queueHint").textContent = stopped
    ? "Новые задания не запускаются. Возобновить очередь можно из папки проекта в PowerShell."
    : confirmed
      ? "Подтверждена остановка при последней связи. Проверьте текущий статус перед возобновлением в PowerShell."
      : "Остановка запретит новые запуски. Текущий расчёт продолжится.";
  $("queueResume").hidden = !confirmed;
  button.textContent = confirmed ? "Проверить статус" : "Остановить очередь";
  button.setAttribute("aria-disabled", String(queueBusy));
  if (stopped) $("queueError").textContent = "";
  if ($("new").open && !submitting) setup();
}
$("queueStop").onclick = async () => {
  if (queueBusy) return;
  if (lastStop !== null) {
    queueBusy = true;
    renderQueue();
    await poll();
    queueBusy = false;
    renderQueue();
    return;
  }
  // Ignore responses started before this stop, including a slow state refresh.
  ++pollSeq;
  clearTimeout(timer);
  queueBusy = true;
  $("queueError").textContent = "";
  renderQueue();
  try {
    const data = await timedRequest("queue/stop", {});
    if (data?.queueStopped !== true || typeof data.test !== "boolean") throw Error();
    lastStop = { test: data.test };
    state.queueStopped = true;
    state.test = data.test;
    $("test").hidden = !data.test;
  } catch {
    state.queueStopped = undefined;
    $("queueError").textContent = "Нет подтверждения остановки. Повторите запрос или проверьте очередь в PowerShell.";
  } finally {
    ++pollSeq;
    queueBusy = false;
    renderQueue();
    poll();
  }
};
async function poll() {
  const token = ++pollSeq;
  const selection = loadSeq;
  clearTimeout(timer);
  try {
    const data = await timedRequest("state");
    if (token !== pollSeq) return;
    if (typeof data?.queueStopped !== "boolean" || typeof data.test !== "boolean" ||
        !Array.isArray(data.jobs) || !Array.isArray(data.datasets)) throw Error();
    lastStop = data.queueStopped ? { test: data.test } : null;
    const changed = JSON.stringify(data) !== JSON.stringify(state);
    const hadJob = !!active();
    state = data;
    scopeLabel();
    if ($("health").className !== "muted ok") error("");
    $("health").className = "muted ok";
    $("health").textContent = "Подключено";
    $("test").hidden = !data.test;
    const job = active();
    renderQueue();
    if ($("new").open && !submitting && hadJob !== !!job) setup();
    if ((!job || job.id !== $("active").dataset.id) && document.activeElement?.id === "cancel")
      ($("start").disabled ? $("queueStop") : $("start")).focus();
    $("active").hidden = !job;
    if (job) {
      lastActive = job.id;
      if ($("active").dataset.id !== job.id) {
        $("active").dataset.id = job.id;
        $("active").innerHTML =
          `<div class="line"><b id="progress"></b><button id="cancel">Отменить задание</button></div><progress max="100" aria-label="Ход поиска"></progress>`;
        const cancel = $("cancel");
        cancel.onclick = async () => {
          if (cancel.getAttribute("aria-disabled") === "true") return;
          try {
            cancel.setAttribute("aria-disabled", "true");
            cancel.textContent = "Отменяем…";
            await api("jobs/" + job.id + "/cancel", {});
            note("Запрос остановки отправлен.");
          } catch {
            note("Нет подтверждения отмены. Если задание ещё активно, повторите запрос.");
          } finally {
            await poll();
            cancel.removeAttribute("aria-disabled");
            cancel.textContent = "Отменить задание";
          }
        };
      }
      $("progress").textContent =
        mode(job.spec.mode) + " · " + job.progress + "%";
      $("active").querySelector("progress").value = job.progress;
    }
    const finished = state.jobs.find(
      (j) => j.id === lastActive && !["queued", "running"].includes(j.state),
    );
    if (finished) {
      lastActive = null;
      note(
        finished.state === "failed"
          ? "Расчёт прерван. Проверьте данные и журнал запусков."
          : finished.state === "cancelled"
            ? "Поиск остановлен. Предыдущий результат сохранён."
            : "Завершён запуск " + finished.id.slice(0, 8) + ". Проверено вариантов — " +
              finished.variants +
              ".",
      );
      // A completion observed by a slow poll must not supersede a history
      // selection made while that poll was in flight.
      if (finished.state === "completed" && selection === loadSeq) void load(finished);
    } else if (completed() && !observedId) void load(completed());
    else if (!completed() && !observedId) {
      $("empty").innerHTML = state.queueStopped || job
        ? "<h2>Завершённых расчётов пока нет</h2>"
        : `<h2>Запустите первый поиск</h2><p>После расчёта здесь появятся график капитала и таблица стратегий.</p>`;
    }
    if (changed && route === "runs") renderRuns();
    if (changed && route === "data") renderData();
  } catch (e) {
    if (token !== pollSeq) return;
    $("health").className = "muted";
    $("health").textContent = "Нет связи";
    state.queueStopped = undefined;
    renderQueue();
    error(
      "Нет связи с лабораторией. Отображаются последние полученные данные. Повторяем запрос…",
    );
  } finally {
    if (token === pollSeq) timer = setTimeout(poll, active() ? 500 : 4500);
  }
}
function clearReport() {
  // A pending detail may even have the same variant ID as the new report.
  ++seq;
  run = report = selected = detail = null;
  visible = [];
  $("results").hidden = true;
  $("export").disabled = true;
  resetCursor();
  $("count").textContent = "";
  const plot = $("plot");
  plot.onpointermove = plot.onkeydown = plot.onpointerleave = plot.onblur = null;
  for (const id of ["rows", "cols", "paging", "focus", "legend", "ranges", "plot", "study"])
    $(id).innerHTML = "";
  // A completed background job can arrive while the prior report's trade
  // or nightly dialog is open. Don't leave its downloads over the new run.
  if ($("modal").open && $("content").querySelector('a[href^="/api/jobs/"]')) {
    $("modal").close();
    $("content").innerHTML = "";
  }
  heading();
}

function matchesRun(data, job) {
  // PostgreSQL can reorder the flat passport's keys. The server verifies
  // the artifact digest and fingerprint, which are not both in /api/state.
  return job.state === "completed" && typeof job.dataset === "string" &&
    data?.dataset === job.dataset && data.spec && job.spec &&
    Object.keys(data.spec).length === Object.keys(job.spec).length &&
    Object.entries(job.spec).every(([key, value]) => data.spec[key] === value) &&
    Array.isArray(data.rows) && data.rows.length > 0 && data.rows.length === job.variants;
}

async function load(job, manual = false) {
  const token = ++loadSeq;
  observedId = job.id;
  const name = "Запуск " + job.id.slice(0, 8) + " · " + mode(job.spec?.mode);
  const empty = $("empty");
  clearReport();
  empty.hidden = false;
  empty.innerHTML = `<h2>Загружаем отчёт…</h2><p>${escape(name)}</p>`;
  if (manual) {
    // Focus the new page heading immediately. Responses must never move
    // focus or navigate after the user has switched to another section.
    if (route !== "overview") navigate();
    $("title").focus();
  }
  try {
    const data = await timedRequest("jobs/" + job.id, undefined, 30000);
    if (token !== loadSeq) return;
    if (!matchesRun(data, job)) throw Error("REPORT_MISMATCH");
    report = data;
    run = job;
    heading();
    empty.hidden = true;
    $("results").hidden = false;
    $("status").innerHTML =
      '<option value="all">Все статусы</option>' +
      [...new Set(report.rows.map((r) => r.status))]
        .map(
          (v) =>
            `<option value="${v}">${labels[v]} (${report.rows.filter((r) => r.status === v).length})</option>`,
        )
        .join("");
    renderStudy();
    $("pair").value = $("family").value = $("status").value = "all";
    year = "";
    asc = false;
    sort = "edge";
    page = 0;
    renderTable();
  } catch {
    if (token !== loadSeq) return;
    // Keep the attempted ID across polls. A new state read must not
    // silently replace an unavailable selection with the latest run.
    clearReport();
    empty.hidden = false;
    empty.innerHTML = `<h2>Отчёт недоступен</h2><p>${escape(name)}<br>Проверьте связь и целостность файлов.</p>
      <button class="primary" id="retryReport">Повторить загрузку</button>`;
    $("retryReport").onclick = () => {
      if (token === loadSeq) return load(job, true);
    };
  }
}
function renderRuns() {
  $("runs").innerHTML =
    `<article class="box"><div class="scroll"><table><thead><tr><th>Запуск</th><th>Режим</th><th>Период</th><th>Варианты</th><th>Попытки</th><th>Статус</th><th></th></tr></thead><tbody>${state.jobs.map((j, i) => `<tr><td>${time(j.created)}<br><small>${j.id.slice(0, 8)}</small></td><td>${mode(j.spec.mode)}</td><td>${span(j.spec.mode)}</td><td>${j.variants || "—"}</td><td>${j.attempts}</td><td>${pill(j.state)}${j.error ? `<br><small>${escape(j.error)}</small>` : ""}</td><td>${j.state === "completed" ? `<button class="link" data-open="${i}">Открыть</button>` : ""} <button class="icon" data-info="${i}" aria-label="Параметры запуска">${icon("help")}</button></td></tr>`).join("") || '<tr><td colspan="7">Заданий пока нет</td></tr>'}</tbody></table></div></article>`;
  $("runs").querySelectorAll("[data-open]").forEach((b) => {
    const job = state.jobs[b.dataset.open];
    b.onclick = () => {
      note("");
      location.hash = "overview";
      return load(job, true);
    };
  });
  $("runs")
    .querySelectorAll("[data-info]")
    .forEach(
      (b) =>
        (b.onclick = () => {
          const j = state.jobs[b.dataset.info],
            s = j.spec;
          modal(
            "Параметры запуска",
            `<p>${mode(s.mode)} · ${span(s.mode)}</p><p>${batchMeta(s)}</p><h3>Задание</h3><code>${j.id}</code><h3>Снимок</h3><code>${j.dataset}</code><h3>Хеш результата</h3><code>${j.digest || "—"}</code>`,
          );
        }),
    );
}
function renderData() {
  $("data").innerHTML =
    state.datasets
      .map(
        (p) =>
          `<article class="box pad"><div class="line"><h2>${mode(p.mode)}</h2>${pill(
            p.ready ? "completed" : "failed",
          )
            .replace("Завершён", "Доступно")
            .replace("Ошибка", "Нет снимка")}</div>${
            p.ready
              ? (p.demo ? "<p><strong>DEMO · Синтетические свечи StrategyLab</strong></p>"
                  : '<p>Binance Vision · <a class="link" href="https://data.binance.vision/terms-of-use.html" target="_blank" rel="noopener noreferrer">Условия источника</a></p>') +
                Object.entries(p.quality)
                  .map(
                    ([s, v]) =>
                      `<div class="line">${asset(escape(s))}<b>${num(v.rows, 0)} свечей</b></div><small>${day(v.first)} — ${day(v.last)} · пропуски ${v.gaps} · дубли ${v.duplicates}</small>`,
                  )
                  .join("") + `<h3>Версия снимка</h3><code>${p.id}</code>`
              : `<p>Для загрузки из корня проекта выполните</p><code>python -B src/${p.mode === "validation" ? "search.py prepare" : "history.py sync"}</code>`
          }</article>`,
      )
      .join("") +
    `<p class="muted">Включены предыдущие свечи для прогрева. Проверка заканчивается 31 декабря 2023 года. Финальный период 2024–2025 закрыт. Данные хранятся локально.</p>`;
}

function spark(r) {
  const v = r.spark,
    min = Math.min(...v),
    range = Math.max(1, Math.max(...v) - min);
  return `<svg class="spark" width="94" height="28" viewBox="0 0 94 28" aria-hidden="true"><polyline fill="none" stroke="${r.net >= 0 ? "#198769" : "#c45349"}" stroke-width="1.5" points="${v.map((n, i) => (i * 93) / (v.length - 1) + "," + (26 - ((n - min) / range) * 23)).join(" ")}"/></svg>`;
}
const columns = [
  ["id", "Стратегия"],
  ["symbol", "Пара"],
  ["", "Капитал"],
  ["net", "Доходность"],
  ["edge", "К удержанию¹"],
  ["dd", "Просадка"],
  ["cycles", "Циклы"],
  ["sharpe", "Шарп"],
  ["status", "Статус"],
];
function renderTable() {
  if (!report) return;
  const match = (id, v) => $(id).value === "all" || $(id).value === v;
  visible = report.rows.filter(
    (r) =>
      match("scope", r.proposal?.arm ?? (r.core ? "core" : "near")) &&
      match("family", r.family) &&
      match("pair", r.symbol) &&
      match("status", r.status),
  );
  visible.sort((a, b) => {
    const x = a[sort],
      y = b[sort];
    if (x == null || y == null) return x == null ? 1 : -1;
    return (
      (asc ? 1 : -1) *
      (typeof x === "number"
        ? x - y
        : x.localeCompare(y, "ru", { numeric: true }))
    );
  });
  $("count").textContent = visible.length;
  $("cols").innerHTML =
    "<tr>" +
    columns
      .map(
        ([key, title]) =>
          `<th ${sort === key ? 'aria-sort="' + (asc ? "ascending" : "descending") + '"' : ""}>${key ? `<button data-key="${key}">${title} ${sort === key ? (asc ? "↑" : "↓") : ""}</button>` : title}</th>`,
      )
      .join("") +
    "</tr>";
  $("cols")
    .querySelectorAll("button")
    .forEach(
      (b) =>
        (b.onclick = () => {
          const k = b.dataset.key;
          asc =
            sort === k ? !asc : ["id", "symbol", "status", "dd"].includes(k);
          sort = k;
          page = 0;
          renderTable();
          $("cols")
            .querySelector('[data-key="' + k + '"]')
            .focus({ preventScroll: true });
        }),
    );
  const part = visible.slice(page * perPage, (page + 1) * perPage);
  $("rows").innerHTML =
    part
      .map(
        (r) =>
          `<tr data-id="${r.id}"><td><button class="cell" aria-label="${rule(r)} · ${r.symbol}">${rule(r)}</button>${r.proposal ? `<small class="originTag">${groupName(r.proposal.arm)}</small>` : ""}</td><td>${asset(r.symbol)}</td><td>${spark(r)}</td><td class="${tone(r.net)}"><b>${pct(r.net)}</b></td><td class="${tone(r.edge)}">${sign(r.edge)} б.п.</td><td>−${num(r.dd)}%</td><td>${r.cycles}</td><td>${num(r.sharpe)}</td><td>${pill(r.status)}</td></tr>`,
      )
      .join("") ||
    '<tr><td colspan="9">Нет совпадений. <button class="link" id="clear">Сбросить фильтры</button></td></tr>';
  if ($("clear"))
    $("clear").onclick = () => {
      for (const id of ["pair", "family", "status", "scope"])
        $(id).value = "all";
      page = 0;
      renderTable();
      $("pair").focus();
    };
  $("paging").innerHTML =
    `<span>¹ Средняя разница за день, б.п.</span><div class="actions"><button id="prev" ${page === 0 ? "disabled" : ""} aria-label="Предыдущая страница">←</button>${page + 1} / ${Math.max(1, Math.ceil(visible.length / perPage))}<button id="next" ${(page + 1) * perPage >= visible.length ? "disabled" : ""} aria-label="Следующая страница">→</button></div>`;
  for (const id of ["prev", "next"])
    $(id).onclick = () => {
      page += id === "next" ? 1 : -1;
      renderTable();
      ($(id).disabled ? $(id === "next" ? "prev" : "next") : $(id)).focus({
        preventScroll: true,
      });
    };
  $("export").disabled = !visible.length;
  document
    .querySelectorAll("#rows [data-id]")
    .forEach((tr, i) => (tr.onclick = () => select(part[i])));
  if (!part.length) {
    ++seq;
    detail = selected = null;
    resetCursor();
    $("focus").innerHTML = "<p>Измените фильтры, чтобы выбрать стратегию.</p>";
    $("legend").innerHTML = $("ranges").innerHTML = $("plot").innerHTML = "";
    $("plot").onpointermove = $("plot").onkeydown = null;
    return;
  }
  if (!part.includes(selected)) select(part[0]);
  else highlight();
}
for (const id of ["pair", "family", "scope", "status"])
  $(id).onchange = () => {
    page = 0;
    renderTable();
  };
function highlight() {
  $("rows")
    .querySelectorAll("[data-id]")
    .forEach((tr) => {
      const is = tr.dataset.id === selected.id;
      tr.classList.toggle("selected", is);
      tr.querySelector("button").setAttribute("aria-pressed", is);
    });
}
async function select(r) {
  if (!visible.includes(r) || (selected === r && detail)) return;
  const token = ++seq;
  selected = r;
  detail = null;
  resetCursor();
  highlight();
  $("plot").onpointermove = $("plot").onkeydown = null;
  $("focus").innerHTML =
    `<div class="line">${asset(r.symbol)}${pill(r.status)}</div>
 <div><small>Доходность · ${rule(r)}</small><div class="metric"><span class="big ${tone(r.net)}">${pct(r.net)}</span></div></div>
 <div class="stats">${metric("Удержание", pct(r.hold))}${metric("Макс. просадка", "−" + num(r.dd) + "%")}${metric("К удержанию в день", sign(r.edge) + " б.п.")}${metric("Полных циклов", r.cycles)}</div>
 <button id="details" disabled>Разбор стратегии ${icon("arrow")}</button>`;
  $("legend").innerHTML =
    `<span>${rule(r)} · ${r.symbol}</span><span>Удержание</span><small>USDT</small>`;
  $("plot").innerHTML = "Загрузка…";
  try {
    const d = await timedRequest("jobs/" + run.id + "/variants/" + r.id, undefined, 30000);
    if (token !== seq) return;
    if (d?.id !== r.id) throw Error("VARIANT_MISMATCH");
    detail = d;
    draw();
    $("details").disabled = false;
    $("details").onclick = details;
  } catch (e) {
    if (token === seq) {
      detail = null;
      $("plot").innerHTML =
        'Не удалось загрузить график. <button class="link" id="again">Повторить</button>';
      $("again").onclick = () => select(r);
    }
  }
}
function resetCursor() {
  drawIndex = undefined;
  $("point").textContent = "";
}
function draw() {
  const el = $("plot");
  if (!detail || !el.clientWidth) return;
  // Preserve an active point on resize without re-announcing it or reopening
  // a tooltip dismissed with Escape.
  const restoreCursor = drawIndex !== undefined && el.querySelector(".tip")?.hidden === false;
  const W = el.clientWidth,
    H = el.clientHeight,
    left = W < 400 ? 39 : 58,
    right = W - 10,
    top = 14,
    base = H - 27;
  const origin = Date.parse(report.first),
    dayMs = 86400000;
  const dates = detail.curve.map((_, i) =>
    new Date(origin + i * dayMs).toISOString().slice(0, 10),
  );
  const years = [...new Set(dates.map((v) => v.slice(0, 4)))];
  const rangeHTML = ["", ...years]
    .map(
      (y) =>
        `<button data-year="${y}" aria-pressed="${y === year}">${y || "Весь период"}</button>`,
    )
    .join("");
  if ($("ranges").innerHTML !== rangeHTML) {
    $("ranges").innerHTML = rangeHTML;
    $("ranges")
      .querySelectorAll("button")
      .forEach(
        (b) =>
          (b.onclick = () => {
            if (year === b.dataset.year) return;
            year = b.dataset.year;
            resetCursor();
            draw();
            $("ranges")
              .querySelector("[aria-pressed=true]")
              .focus({ preventScroll: true });
          }),
      );
  }
  const start = year ? dates.findIndex((s) => s.startsWith(year)) : 0;
  const end = year
    ? dates.findLastIndex((s) => s.startsWith(year))
    : dates.length - 1;
  const a = detail.curve.slice(start, end + 1),
    b = detail.hold.slice(start, end + 1);
  const max = Math.max(...a, ...b),
    min = Math.min(...a, ...b);
  const raw = Math.max(1, (max - min) / 4),
    scale = 10 ** Math.floor(Math.log10(raw));
  const step =
    [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((v) => v * scale >= raw) * scale;
  const lo = Math.max(0, Math.floor(min / step) * step),
    hi = Math.max(lo + step, Math.ceil(max / step) * step);
  const x = (i) => left + ((right - left) * i) / (end - start),
    y = (v) => base - ((v - lo) / (hi - lo)) * (base - top);
  const path = (arr) =>
    arr
      .map((v, i) => (i ? "L" : "M") + x(i).toFixed(2) + " " + y(v).toFixed(2))
      .join("");
  let axes = "";
  for (let v = lo; v <= hi + 0.001; v += step)
    axes += `<path stroke="#e4e9f2" stroke-dasharray="4 4" d="M${left} ${y(v)}H${right}"/><text text-anchor="end" x="${left - 8}" y="${y(v) + 4}">${W < 400 && v >= 1000 ? v / 1000 + "к" : num(v, 0)}</text>`;
  const ticks = W < 450 ? 3 : W < 680 ? 5 : 7;
  for (let j = 0; j < ticks; j++) {
    const i = Math.round((j * (end - start)) / (ticks - 1)),
      d = dates[start + i];
    axes += `<text text-anchor="${j === 0 ? "start" : j === ticks - 1 ? "end" : "middle"}" x="${x(i)}" y="${H - 3}">${new Date(d).toLocaleDateString("ru-RU", { timeZone: "UTC", month: "short", year: "2-digit" }).replaceAll(".", "").replace(" г", "")}</text>`;
  }
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="fill" x2="0" y2="1"><stop stop-color="#4068ed" stop-opacity=".20"/><stop offset="1" stop-color="#4068ed" stop-opacity=".015"/></linearGradient><clipPath id="bounds"><rect x="${left}" y="0" width="${right - left + 2}" height="${base + 1}"/></clipPath></defs>${axes}<g clip-path="url(#bounds)"><path d="${path(a)}L${right} ${base}H${left}Z" fill="url(#fill)"/><path d="${path(b)}" fill="none" stroke="#97a7c1" stroke-width="1.5"/><path d="${path(a)}" fill="none" stroke="#365ae0" stroke-linejoin="round" stroke-width="1.9"/></g><circle cx="${right}" cy="${y(a.at(-1))}" r="4" fill="#3357db" stroke="white" stroke-width="1.5"/><g id="guide"></g></svg><div class="tip" hidden></div>`;
  const tip = el.querySelector(".tip");
  function cursor(i, announce = true) {
    drawIndex = Math.max(0, Math.min(end - start, i));
    i = drawIndex;
    $("guide").innerHTML =
      `<path d="M${x(i)} ${top}V${base}" stroke="#597196" stroke-dasharray="3 3"/><circle cx="${x(i)}" cy="${y(a[i])}" r="4" fill="#345adf"/><circle cx="${x(i)}" cy="${y(b[i])}" r="4" fill="#93a1bb"/>`;
    tip.innerHTML = `${day(dates[start + i])} · USDT<br>${rule(selected)}  <b>${num(a[i])}</b><br>Удержание  ${num(b[i])}<br>Цена  ${num(detail.prices[start + i])}`;
    tip.hidden = false;
    tip.style.left =
      Math.max(
        0,
        Math.min(
          W - tip.offsetWidth,
          x(i) + (x(i) > W / 2 ? -tip.offsetWidth - 10 : 10),
        ),
      ) + "px";
    if (announce) $("point").textContent = tip.innerText;
  }
  if (restoreCursor) cursor(drawIndex, false);
  el.onpointermove = (e) =>
    cursor(
      Math.round(
        ((e.clientX - el.getBoundingClientRect().left - left) * (end - start)) /
          (right - left),
      ),
    );
  el.onpointerleave = el.onblur = () => {
    tip.hidden = true;
    if ($("guide")) $("guide").innerHTML = "";
  };
  el.onkeydown = (e) => {
    if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      cursor((drawIndex ?? 0) + (e.key === "ArrowLeft" ? -1 : 1));
    }
    if (e.key === "Escape") el.onblur();
  };
}
new ResizeObserver(draw).observe($("plot"));

function modal(title, html) {
  $("modalTitle").textContent = title;
  $("content").innerHTML = html;
  $("modal").showModal();
  $("modal").scrollTop = 0;
}
function details() {
  const r = selected,
    d = detail,
    demo = demoReport(),
    m = d.metrics;
  const cells = (items) => items.map((v) => `<td>${v}</td>`).join("");
  const head = (labels) =>
    "<thead><tr>" +
    labels.map((s) => "<th>" + s + "</th>").join("") +
    "</tr></thead>";
  modal(
    rule(r) + " · " + r.symbol,
    `<p>${pill(r.status)}　${span(report.spec.mode)} · 10 б.п. на сторону</p>
 ${explainRule(r.family, r.period)}
 ${explainDecision(r)}
 ${r.reasons.length ? `<ul>${r.reasons.map((s) => `<li>${escape(s)}</li>`).join("")}</ul>` : ""}
 <div class="stats">${metric("Доходность", pct(r.net))}${metric("К удержанию", sign(r.net - r.hold) + " п.п.")}${metric("Просадка удержания", "−" + num(r.holdDD) + "%")}
 ${metric("При расходах 20 б.п.", sign(r.stress) + " б.п./день")}${metric("Задержка +1 день", sign(r.late) + " б.п./день")}${metric("В позиции", num(m.invested_pct, 1) + "%")}</div>
 ${
   r.p
     ? `<h3>Проверка по полугодиям · ${r.wins} из 6 с преимуществом</h3><div class="scroll"><table>${head(["Предыдущие 24 месяца", "Проверка", "Разница, б.п./день"])}<tbody>${report.windows.map(([start, a, b], i) => `<tr>${cells([day(start) + " — " + day(new Date(Date.parse(a) - 86400000).toISOString().slice(0, 10)), day(a) + " — " + day(b), sign(r.windows[i])])}</tr>`).join("")}</tbody></table></div>
 <p>Скорректированное p при длине блока 14 дней — <b>${num(r.p["14"], 4)}</b>. На 7 днях — ${num(r.p["7"], 4)}, на 28 — ${num(r.p["28"], 4)}. Порог 0,05.</p>`
     : "<p>Это подбор на участке разработки. Независимая проверка не проводилась.</p>"
 }
 <div class="line"><h3>Журнал сделок · ${r.fills}</h3><button id="tradeCsv" class="link">Скачать CSV</button></div>
 <div class="scroll" tabindex="0"><table>${head(["Сигнал", "Дата", "Операция", "Цена", "Расходы", "Капитал"])}<tbody>${d.trades.map((t) => `<tr>${cells([day(t.signal), day(t.day), { BUY: "Покупка", SELL: "Продажа", BLOCKED: "Пропуск" }[t.action], num(t.close), num(t.fee), num(t.equity)])}</tr>`).join("") || '<tr><td colspan="6">Сделок нет</td></tr>'}</tbody></table></div>
 <h3>Данные эксперимента</h3><p>Задание <code>${run.id}</code></p><p>Снимок <code>${report.dataset}</code></p>
 <p>${escape(report.source)}. Время UTC, суммы в USDT. Начальный капитал 10 000 USDT. На последнем закрытии выполнена переоценка.</p>
 <a class="link" download="${demoReport() ? "DEMO-" : ""}${r.id}.json" href="/api/jobs/${run.id}/variants/${r.id}">Скачать дневные цены, капитал и сделки в JSON</a>`,
  );
  offerValidationReplay($("content").querySelector(".stats"), report.spec.mode, report.dataset, run.digest, r.id);
  $("tradeCsv").onclick = () =>
    csv(r.id + "-trades", d.trades, [
      "signal",
      "day",
      "action",
      "close",
      "quantity",
      "fee",
      "cash",
      "equity",
    ], demo);
}
$("help").onclick = () =>
  modal(
    "Методика поиска",
    `<h3>Подбор на 2019–2020 годах</h3><p>Выберите пару, правило и шаг перебора. Каждая комбинация проверяется с 10 и 20 базисными пунктами затрат. Видимый результат использует 10 б.п. на каждую сторону сделки.</p>
<h3>Проверка на 2021–2023 годах</h3><p>В каждом из шести полугодий для прогрева используются предыдущие 24 месяца. Позиция переносится через границу. Сравниваются 12 исходных правил и 24 соседних окна. Основная метрика — средняя дневная разница чистой доходности и удержания в базисных пунктах. 1 б.п. равен 0,01%.</p>
<p>Порог для разбора — от 30 завершённых циклов, положительная разница в целом и в 4 из 6 окон, сохранение преимущества при двойных затратах, просадка не глубже удержания и p ≤ 0,05 после поправки на перебор. Используются 1 999 повторов по блокам дат.</p><p>Данные за 2024–2025 закрыты. Реальные заявки не отправляются. Выберите строку таблицы для просмотра графика и откройте разбор для проверки сделок.</p>`,
  );
function csv(name, rows, keys, demo = demoReport()) {
  if (demo) {
    name = "DEMO-" + name;
    keys = ["scope", ...keys];
    rows = rows.map((row) => ({...row, scope: "DEMO"}));
  }
  const blob = new Blob(
    [
      "\uFEFF" +
        [
          keys.join(";"),
          ...rows.map((r) =>
            keys.map((k) => String(r[k] ?? "").replace(".", ",")).join(";"),
          ),
        ].join("\r\n"),
    ],
    { type: "text/csv;charset=utf-8" },
  );
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name + ".csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
$("export").onclick = () => {
  if (!report || !run || !visible.length) return;
  csv(
    "StrategyLab-" + run.id.slice(0, 8),
    visible.map((r) => ({
      ...r,
      arm: r.proposal?.arm,
      prediction: r.proposal?.prediction,
      lower_bps: r.critic?.lowerBps,
    })),
    [
      ...(report.research ? ["arm", "prediction", "lower_bps"] : []),
      "symbol",
      "family",
      "period",
      "net",
      "hold",
      "edge",
      "dd",
      "cycles",
      "sharpe",
      "stress",
      "late",
      "status",
    ],
  );
};
document
  .querySelectorAll("[data-close]")
  .forEach((b) => (b.onclick = () => b.closest("dialog").close()));
const form = $("form");
configurePicker(form);
function config() {
  const fields = Object.fromEntries(
    [...form.elements]
      .filter((e) => e.name && (e.type !== "radio" || e.checked))
      .map((e) => [e.name, e.value]),
  );
  if (fields.mode === "research") return { mode: "research" };
  return fields.mode === "validation"
    ? {
        mode: "validation",
        symbol: "ALL",
        family: "all",
        min: 20,
        max: 120,
        step: 10,
      }
    : { ...fields, min: +fields.min, max: +fields.max, step: +fields.step };
}
function setup() {
  const s = config(),
    fixed = s.mode === "validation",
    night = s.mode === "research";
  $("nightHelp").hidden = !night;
  $("nightTime").textContent = state.night?.scheduled
    ? "План на 02:00 НСК · запуск требует проверки"
    : "Три идеи ИИ и три контрольных варианта";
  const today = state.jobs.find((j) => j.id === state.night?.id);
  $("submit").lastChild.textContent =
    night && today?.state === "completed"
      ? "Открыть отчёт за сегодня"
      : "Запустить поиск";
  $("custom").hidden = fixed || night;
  $("locked").hidden = !fixed;
  $("custom")
    .querySelectorAll("input,select")
    .forEach((e) => (e.disabled = fixed || night));
  if (night) {
    const err = queueBlock() || (!state.datasets.find((d) => d.mode === "explore")?.ready
      ? "Нет снимка разработки."
      : today && today.state !== "completed"
        ? "Сегодняшний запуск уже зарегистрирован. Откройте историю."
        : "");
    $("formError").textContent = err;
    $("budget").textContent = today
      ? "Запуск за сегодня · " + labels[today.state]
      : "21 сочетание · две пары · окна от 5 до 120 дней";
    $("submit").disabled = !!err || submitting;
    return;
  }
  const count = fixed
    ? 36
    : (Math.floor((s.max - s.min) / s.step) + 1) *
      ({ all: 2, single: 7, combined: 21 }[s.family] || 1) *
      (s.symbol === "ALL" ? 2 : 1);
  const err = queueBlock() || (!state.datasets.find((d) => d.mode === s.mode)?.ready
    ? "Снимок недоступен. Откройте раздел «Данные»."
    : !fixed &&
        (!Number.isInteger(count) ||
          s.min > s.max ||
          s.step < 1 ||
          s.min < 5 ||
          s.max > 120)
      ? "Окна должны быть от 5 до 120 дней. Проверьте границы и шаг."
      : count > 160
        ? "Лимит 160 вариантов. Увеличьте шаг или сузьте диапазон."
        : "");
  $("budget").textContent =
    "Вариантов — " +
    (count > 0 && Number.isFinite(count) ? count : "—") +
    " · расходы 10 и 20 б.п. · задержка 1 и 2 дня";
  $("formError").textContent = err;
  $("submit").disabled = !!err || submitting;
}
$("start").onclick = () => {
  formId = crypto.randomUUID();
  setup();
  $("new").showModal();
};
$("new").addEventListener("close", () => {
  if ($("start").disabled && !submitting) $("queueStop").focus();
});
form.oninput = () => {
  formId = crypto.randomUUID();
  setup();
};
form.onsubmit = async (e) => {
  e.preventDefault();
  if (submitting || $("submit").disabled || queueBlock()) return;
  const spec = config();
  submitting = true;
  $("start").disabled = $("submit").disabled = true;
  try {
    const res =
      spec.mode === "research"
        ? await api("research", {})
        : await api("jobs", { id: formId, spec });
    lastActive = res.id;
    note("");
    $("new").close();
    location.hash = "overview";
    await poll();
  } catch (e) {
    $("formError").textContent = queueBlock() || e.message;
    $("submit").disabled = !!queueBlock();
    poll();
  } finally {
    submitting = false;
    renderQueue();
  }
};
navigate();
poll();
