"use strict";
const byId = (id) => document.getElementById(id);
const fmt = (number, digits = 2) =>
  number.toLocaleString("ru-RU", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
const signed = (number) => (number > 0 ? "+" : "") + fmt(number);
const tone = (n) => (n > 0 ? "good" : "bad");
const put = (parent, tag, text, style = "") => {
  const el = document.createElement(tag);
  el.textContent = text;
  if (style) el.className = style;
  parent.append(el);
  return el;
};
let studies = [],
  current,
  selected,
  request = 0,
  timer;
function inspect(r) {
  selected = r.id;
  for (const button of byId("list").children)
    button.setAttribute("aria-pressed", button.dataset.id === selected);
  const box = byId("evidence"),
    a = r.audit;
  box.replaceChildren();
  const head = put(box, "div", "", "line");
  put(head, "h2", r.label + " · " + r.period + " дн.");
  const text = {
    PASS: "Фильтры пройдены",
    INSUFFICIENT: "Мало циклов",
    RISK: "Риск переобучения",
  };
  put(
    head,
    "span",
    text[a.verdict],
    "pill " +
      { PASS: "ok", RISK: "REJECT", INSUFFICIENT: "INSUFFICIENT" }[a.verdict],
  );
  put(
    box,
    "small",
    r.symbol +
      " · " +
      r.cycles +
      " полных циклов · " +
      (r.arm === "language"
        ? "Гипотеза языковой модели"
        : "Случайный контроль"),
  );
  put(
    box,
    "p",
    r.why || "Правило выбрано случайно из той же группы до запроса модели.",
    "reason",
  );
  for (const rule of r.rules) put(box, "p", rule);
  const stats = put(box, "div", "", "values");
  for (const [label, value] of [
    ["2019 · б.п./день", signed(a.trainBps)],
    ["2020 · б.п./день", signed(a.testBps)],
    ["Кварталы выше", a.positiveQuarters + " из 4"],
    ["p с поправкой", fmt(a.adjustedP, 4)],
  ]) {
    const cell = put(stats, "div", "");
    put(cell, "small", label);
    put(cell, "b", value);
  }
  put(box, "h3", "Устойчивость в 2020 году");
  const quarters = put(box, "div", "", "quarters");
  a.quartersBps.forEach((v, i) => {
    const cell = put(quarters, "div", "");
    put(cell, "small", i + 1 + " квартал");
    put(cell, "b", signed(v), tone(v));
  });
  put(
    box,
    "small",
    "К удержанию, б.п. в день. Соседние окна — " +
      r.neighbors
        .map((n, i) => n + " дн. (" + signed(a.neighborBps[i]) + ")")
        .join(" и ") +
      ".",
  );
  put(box, "h3", "Сценарий критика");
  put(box, "p", r.risk);
  const stress = r.stresses[r.challenge];
  put(box, "b", "Результат " + signed(stress) + " б.п. в день", tone(stress));
  put(
    box,
    "h3",
    r.review ? "Нужна независимая проверка" : "Что помешало пройти отбор",
  );
  const reasons = put(box, "ul", "");
  if (a.verdict !== "PASS" || r.review)
    for (const line of a.reasons) put(reasons, "li", line);
  if (Object.values(r.stresses).some((x) => x <= 0))
    put(reasons, "li", "Преимущество не сохраняется во всех стресс-сценариях.");
  const detail = put(box, "details", "");
  put(detail, "summary", "Доходность и все стресс-тесты");
  put(
    detail,
    "p",
    "За 2020 год после издержек " +
      signed(r.net) +
      "%, удержание " +
      signed(r.hold) +
      "%, максимальная просадка −" +
      fmt(r.dd) +
      "%.",
  );
  put(
    detail,
    "p",
    "Разница с удержанием в б.п. за день при тройных расходах " +
      signed(r.stresses.fees) +
      ", при исполнении через три дня " +
      signed(r.stresses.lag) +
      ", при двойных расходах и задержке " +
      signed(r.stresses.both) +
      ".",
  );
}
function show(study) {
  current = study;
  byId("studyView").hidden = !study;
  if (!study) return;
  byId("date").value = study.day;
  byId("name").textContent = study.model;
  for (const [id, arm] of [
    ["generated", "language"],
    ["random", "control"],
  ])
    byId(id).textContent =
      study.rows.filter((r) => r.arm === arm && r.audit.testBps > 0).length +
      " из 3";
  byId("screen").textContent =
    study.rows.filter((r) => r.review).length + " из 6";
  const list = byId("list");
  list.replaceChildren();
  for (const r of study.rows) {
    const b = put(list, "button", "");
    b.dataset.id = r.id;
    const col = put(b, "span", r.label + " · " + r.period);
    put(
      col,
      "small",
      r.symbol + " · " + (r.arm === "language" ? "ИИ" : "Контроль"),
    );
    put(b, "strong", signed(r.audit.testBps), tone(r.audit.testBps));
    b.onclick = () => inspect(r);
  }
  inspect(study.rows.find((r) => r.id === selected) || study.rows[0]);
}
function message(text, error = false) {
  byId("message").textContent = text;
  byId("message").classList.toggle("alert", error);
}
async function refresh(start = false) {
  clearTimeout(timer);
  const seq = ++request;
  const launch = byId("launch"),
    update = byId("update");
  launch.disabled = update.disabled = true;
  if (start) message("Запрашиваем исследование…");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12000);
  try {
    if (start) {
      const res = await fetch("/api/language", {
        method: "POST",
        body: "{}",
        headers: { "X-StrategyLab": "1", "Content-Type": "application/json" },
        signal: controller.signal,
      });
      if (!res.ok)
        throw new Error("Проверьте состояние очереди и доступность модели.");
    }
    const res = await fetch("/api/language", { signal: controller.signal });
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (seq !== request) return;
    const newest = studies[0]?.day;
    studies = data.reports;
    const dates = byId("date");
    dates.replaceChildren();
    for (const s of studies)
      put(dates, "option", s.day.split("-").reverse().join(".")).value = s.day;
    dates.hidden = !studies.length;
    const visible =
      newest === studies[0]?.day && studies.find((s) => s.day === current?.day);
    const target = visible || studies[0];
    if (target?.planHash !== current?.planHash) show(target);
    else if (current) dates.value = current.day;
    const done = studies[0]?.day === data.day;
    launch.hidden = done || !data.ready;
    launch.disabled = data.running || !data.ready || done;
    if (data.running) {
      message("Идёт исследование. Отчёт откроется автоматически.");
      timer = setTimeout(() => refresh(), 2500);
    } else if (done)
      message(
        "Исследование за сегодня завершено. Повторный запуск в тот же день исключён.",
      );
    else if (data.failed)
      message(
        "Расчёт прерван. Проверьте файлы модели и состояние очереди.",
        true,
      );
    else if (!data.ready)
      message(
        "Модель не настроена для этой установки. Инструкция доступна в docs/language-lab.md.",
      );
    else
      message(
        "Модель готова. Будут проверены три гипотезы и три случайных варианта.",
      );
  } catch (e) {
    if (seq === request)
      message(
        "Состояние не подтверждено. Нажмите «Обновить» и проверьте очередь.",
        true,
      );
  } finally {
    clearTimeout(timeout);
    if (seq === request) update.disabled = false;
  }
}
byId("date").onchange = (e) =>
  show(studies.find((s) => s.day === e.target.value));
byId("update").onclick = () => refresh();
byId("launch").onclick = () => refresh(true);
byId("download").onclick = () => {
  const a = document.createElement("a");
  a.download = "StrategyLab-language-" + current.day + ".json";
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify(current, null, 2)], { type: "application/json" }),
  );
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};
refresh();
