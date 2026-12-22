"use strict";
const rules = {
  sma: ["SMA", "Закрытие выше простой скользящей средней."],
  momentum: ["Импульс", "Закрытие выше цены в начале окна."],
  rsi: ["RSI", "Индекс относительной силы Уайлдера превышает 55."],
  macd: [
    "MACD",
    "Разница быстрой и медленной EMA выше сигнальной EMA за 9 дней. Период быстрой средней округляется из 12/26 длины окна.",
  ],
  bollinger: [
    "Боллинджер",
    "Вход выше верхней полосы за предыдущее окно (2σ). Выход на средней или ниже.",
  ],
  atr: [
    "ATR",
    "Вход при росте за день более чем на вчерашний ATR. Выход при падении больше того же порога.",
  ],
  breakout: [
    "Пробой",
    "Вход выше максимума предыдущего окна. Выход на середине прежнего диапазона или ниже.",
  ],
};
const singles = Object.keys(rules);
const combos = singles.flatMap((left, i) =>
  singles.slice(i + 1).map((right) => left + "-and-" + right),
);
const labelRule = (family) =>
  family
    .split("-and-")
    .map((f) => rules[f][0])
    .join(" + ");
const groupName = (arm) =>
  arm === "researcher" ? "ИИ-исследователь" : "Контрольная группа";
function options(families) {
  return families
    .map((f) => `<option value="${f}">${labelRule(f)}</option>`)
    .join("");
}
function configurePicker(form) {
  const field = form.elements.family;
  field.innerHTML = `<optgroup label="Автоматический перебор">
 <option value="all">SMA и импульс</option><option value="single">Все 7 индикаторов</option>
 <option value="combined">Все 21 сочетание</option></optgroup>
 <optgroup label="Один индикатор">${options(singles)}</optgroup>
 <optgroup label="Два условия вместе">${options(combos)}</optgroup>`;
  field.addEventListener("change", () => {
    if (
      field.value === "combined" &&
      form.elements.step.value === "10" &&
      form.elements.min.value === "20" &&
      form.elements.max.value === "120"
    ) {
      form.elements.step.value = 50;
      setup();
    }
  });
}
function explainRule(family, n) {
  const conditions = family.split("-and-");
  return (
    `<p><b>Окно ${n} дн.</b> ${conditions.length === 2 ? "Позиция открыта, только когда активны оба условия. " : ""}Исполнение на следующем закрытии.</p>` +
    conditions
      .map((k) => `<p><b>${rules[k][0]}</b> · ${rules[k][1]}</p>`)
      .join("")
  );
}
function batchMeta(s) {
  return s.mode === "research"
    ? `${day(s.day)} · 56 калибровочных расчётов за 2019 год, до трёх идей на группу, диагностика за 2020 год`
    : s.mode === "validation"
      ? "12 основных гипотез, 24 соседних окна, 6 полугодий"
      : escape(
          [
            s.symbol,
            {
              all: "SMA и импульс",
              single: "Все индикаторы",
              combined: "Все сочетания",
            }[s.family] || labelRule(s.family),
            s.min + "–" + s.max + " дней",
            "шаг " + s.step,
          ].join(" · "),
        );
}
function renderStudy() {
  const study = report.research;
  $("study").hidden = !study;
  const group = $("scope");
  group.hidden = report.spec.mode === "explore";
  group.innerHTML = study
    ? '<option value="all">Обе группы</option><option value="researcher">ИИ-исследователь</option><option value="baseline">Контрольная группа</option>'
    : '<option value="core">Основные</option><option value="near">Соседние окна</option><option value="all">Все варианты</option>';
  group.value = report.spec.mode === "validation" ? "core" : "all";
  $("family").innerHTML =
    '<option value="all">Все правила</option>' +
    options([...new Set(report.rows.map((r) => r.family))]);
  if (!study) return;
  const total = report.rows.filter((r) => r.status === "INVESTIGATE").length;
  const caption = total ? `На разборе · ${total}` : "Нет кандидатов на разбор";
  $("study").innerHTML =
    `<div class="summaryLabel"><span class="moon">${icon("moon")}</span><div>
 <b>Ночной отчёт · ${day(report.spec.day)}</b><small>${caption}</small></div></div>
 ${["researcher", "baseline"]
   .map((key) => {
     const arm = study.arms[key];
     return `<div class="arm"><span>${groupName(key)} · ${arm.count}</span><b class="${tone(arm.meanEdge)}">${arm.count ? sign(arm.meanEdge) + " б.п./день" : "Модель недоступна"}</b></div>`;
   })
   .join("")}
 <button id="morning" class="link">Сводка ${icon("arrow")}</button>`;
  $("morning").onclick = () =>
    modal(
      "Ночной отчёт · " + day(report.spec.day),
      `
 <p>${study.model ? "Модель обучилась на 56 расчётах за 2019 год. Для проверки на 2020 году она выбрала три комбинации. Ещё три выбраны случайно." : "Исследователь недоступен. Выполнен только контрольный расчёт."}</p>
 <div class="scroll" tabindex="0"><table><thead><tr><th>Источник</th><th>Проверено</th><th>Выше удержания</th><th>На разбор</th></tr></thead><tbody>
 ${["researcher", "baseline"].map((k) => `<tr><td>${groupName(k)}</td><td>${study.arms[k].count} / ${study.budget}</td><td>${study.arms[k].positive}</td><td>${study.arms[k].investigate}</td></tr>`).join("")}</tbody></table></div>
 <p>Показатель группы — средняя дневная разница чистой доходности с удержанием по её вариантам. Положительный результат сам по себе недостаточен.</p>
 <h3>Выводы критика</h3>
 ${report.rows.map((r) => `<div class="finding"><b>${rule(r)} · ${r.symbol}</b>${pill(r.status)}<span>${escape(r.critic.nCycles < 10 ? `За год завершено ${r.critic.nCycles} из необходимых 10 циклов.` : r.reasons[0])}</span></div>`).join("")}
 <div class="info">${total ? "Изучите стресс-тесты отмеченных вариантов перед новой независимой проверкой." : "Нет оснований открывать финальный период. Посмотрите причины отклонения в разборе каждого варианта."}</div>
 <p class="muted">Рассмотрено сочетаний — ${num(study.available, 0)}. Ранее проверено — ${study.previous.length}. Платных вызовов — ${study.paidCalls}. Все операции сверены независимым расчётом. Повторные ночи используют тот же 2020 год.</p>
 <a class="link" download="study-${report.spec.day}.json" href="/api/jobs/${run.id}">Скачать отчёт с калибровкой</a>`,
    );
}
function explainDecision(r) {
  if (!r.proposal) return "";
  const p = r.proposal,
    c = r.critic;
  const fmt = (v) => (v == null ? "—" : sign(v) + " б.п.");
  return `<h3>${groupName(p.arm)}</h3><p>${escape(p.hypothesis)}</p>
 <p>${escape(p.rationale)}</p>
 <small>${escape(p.source)}</small><h3>ИИ-критик · 2020</h3><p>${escape(p.falsifier)}</p>
 <div class="stats">${metric("Нижние 5%", fmt(c.lowerBps))}${metric("Тихие месяцы", fmt(c.quietBps))}${metric("Волатильные месяцы", fmt(c.volatileBps))}</div>
 <small>Разница с удержанием в день. Прочерк означает недостаток наблюдений.</small>`;
}
