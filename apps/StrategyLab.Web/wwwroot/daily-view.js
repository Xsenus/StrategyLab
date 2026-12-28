"use strict";
const $ = (id) => document.getElementById(id),
  set = (id, x) => {
    $(id).textContent = x;
  };
const num = (x, d = 0) =>
  x.toLocaleString("ru-RU", {
    minimumFractionDigits: d,
    maximumFractionDigits: d,
  });
const pct = (x) => num(x, 2) + "%";
const dayBefore = (d) =>
  new Date(Date.parse(d) - 86400000).toISOString().slice(0, 10);
let state,
  timer,
  busy = false;
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
const colored = (v) => el("span", pct(v), v > 0 ? "gain" : v < 0 ? "loss" : "");
function facts(id, rows) {
  $(id).replaceChildren(
    ...rows.map(([label, x]) => {
      const n = el("div");
      n.append(el("span", label, "muted"), el("strong", x));
      return n;
    }),
  );
}
function table(id, head, rows) {
  const t = el("table"),
    line = t.createTHead().insertRow();
  head.forEach((name) => line.append(el("th", name)));
  const body = t.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) tr.insertCell().append(value);
  }
  $(id).replaceChildren(t);
}

function startDaily(endpoint, action, schedule) {
  function show(res) {
    const selected = $("issue").value,
      changed =
        state?.digest !== res.digest ||
        state?.comparisonDigest !== res.comparisonDigest;
    state = res;
    const unfinished =
      endpoint === "/api/league" &&
      res.report?.day === res.today &&
      !res.comparison;
    const done = res.dates.includes(res.today) && !unfinished;
    $("issue").replaceChildren(
      new Option("Последний", ""),
      ...res.dates.map((day) => new Option(day, day)),
    );
    $("issue").value = selected;
    $("issue").disabled = !res.dates.length;
    $("launch").disabled = !res.enabled || res.running || done;
    set(
      "launch",
      done
        ? "Сегодня выполнено"
        : res.running
          ? "Идёт расчёт…"
          : unfinished
            ? "Завершить сравнение"
            : "Запустить за сегодня",
    );
    $("loading").classList.toggle("bad", res.failed);
    set(
      "loading",
      res.running
        ? "Идёт расчёт. Отчёт обновится автоматически."
        : res.failed
          ? "Расчёт не завершён. Проверьте наличие архивов и окружение моделей."
          : (res.report ? "Выпуск " + res.report.day + " UTC · " : "") +
            (res.scheduled
              ? schedule
              : res.enabled
                ? "Ручной запуск"
                : "Расчёт отключён"),
    );
    $("blank").hidden = !!res.report || res.running;
    set(
      "hint",
      res.enabled
        ? "Запустите расчёт для загрузки архивов и отбора правил."
        : "Подготовьте окружение из docs/team-ml.md и выполните ./Set-DirectorSchedule.ps1 " +
            action +
            ".",
    );
    $("report").hidden = !res.report;
    if (changed && res.report) renderReport(res.report, res.digest);
  }
  async function refresh(launch = false) {
    if (busy) return;
    busy = true;
    clearTimeout(timer);
    $("issue").disabled = $("reload").disabled = $("launch").disabled = true;
    let retry = false;
    try {
      if (launch) {
        set("loading", "Отправляем запрос…");
        const run = await fetch(endpoint + "/run", {
          method: "POST",
          headers: { "X-StrategyLab": "1" },
          body: "",
        });
        if (!run.ok) throw new Error("Запуск не подтверждён.");
        $("issue").value = "";
      }
      const day = $("issue").value;
      const data = await fetch(
        endpoint + (day ? "?day=" + encodeURIComponent(day) : ""),
        { cache: "no-store" },
      );
      if (!data.ok) throw new Error("Не удалось получить выпуск.");
      show(await data.json());
    } catch (e) {
      retry = true;
      set(
        "loading",
        e.message +
          " Повторите обновление." +
          (state?.report ? " Сохранён выпуск " + state.report.day + "." : ""),
      );
      $("loading").classList.add("bad");
      $("issue").disabled = !state?.dates?.length;
      $("issue").value =
        state?.report?.day === state?.dates?.[0]
          ? ""
          : state?.report?.day || "";
    } finally {
      busy = false;
      $("reload").disabled = false;
      if (retry || state?.running)
        timer = setTimeout(() => refresh(), retry ? 15000 : 5000);
    }
  }
  function panel() {
    const tabs = [...document.querySelectorAll("[data-pane]")];
    const selected =
      tabs.find((t) => location.hash === "#" + t.dataset.pane) || tabs[0];
    for (const tab of tabs) {
      const id = tab.dataset.pane;
      tab.setAttribute("aria-controls", id);
      tab.setAttribute("aria-pressed", tab === selected);
      $(id).hidden = tab !== selected;
      tab.onclick = () => {
        history.replaceState(null, "", "#" + id);
        panel();
      };
    }
  }
  $("search").oninput = renderRows;
  $("filter").onchange = $("order").onchange = renderRows;
  $("clear").onclick = () => {
    $("filter").value = "all";
    $("search").value = "";
    renderRows();
    $("search").focus();
  };
  $("issue").onchange = $("reload").onclick = () => refresh();
  $("launch").onclick = () => refresh(true);
  addEventListener("hashchange", panel);
  panel();
  refresh();
}
