"use strict";

function armLabel(arm) {
  return arm === "baseline" ? "Контроль" : "Модель";
}

function renderMorning(info) {
  const note = JSON.parse(info.receipt), job = note.job, ideas = note.ideas;
  const titles = {COMPLETE: "Обе группы готовы", CONTROL_ONLY: "Готова только контрольная группа",
    queued: "Задание в очереди", running: "Расчёт продолжается", absent: "Задание не найдено",
    failed: "Расчёт прерван", cancelled: "Задание отменено"};
  const plans = arm => ideas.filter(i => i.arm === arm).length + " из " + note.plannedPerArm;
  $("day").textContent = date(note.day) + " · Новосибирск";
  $("morningTitle").textContent = titles[note.status];
  const group = items.filter(x => x.pack.digest === job?.digest);
  const run = group[0]?.run;
  $("nightRange").textContent = run
    ? "Окно диагностики " + date(run.first) + " — " + date(run.last) + " UTC · повторно используемые данные"
    : "Опубликованных результатов за эту ночь в сохранённом состоянии нет.";
  const localTime = value => new Date(value).toLocaleString("ru-RU", {timeZone: "Asia/Novosibirsk"});
  const stats = [
    ["Модель", plans("researcher")], ["Контроль", plans("baseline")],
    ["Платные вызовы", note.paidCalls ?? "Нет данных"],
  ];
  if (job) stats.push(["Попытки", job.attempts], ["Ход работы", job.progress + " %"],
    ["Код ошибки", job.error || "—"]);
  if (ideas.length) {
    for (const value of ["INVESTIGATE", "REJECT", "INSUFFICIENT"])
      stats.push([verdicts[value], ideas.filter(i => i.verdict === value).length]);
  }
  fields("jobStats", stats);
  const actions = [];
  if (info.message) actions.push(info.message);
  if (note.status === "CONTROL_ONLY") actions.push("Проверьте доступность локальной модели до следующего запуска.");
  if (ideas.some(i => i.verdict === "INVESTIGATE"))
    actions.push("Передайте отмеченные идеи на независимое воспроизведение.");
  if (ideas.some(i => i.verdict === "INSUFFICIENT"))
    actions.push("Для идей с нехваткой данных проверьте число полных циклов.");
  actions.push("Сопоставьте время с журналом планировщика. Сама сводка не подтверждает ночной запуск.");
  $("nightAction").textContent = actions.join(" ");
  const pins = [["Состояние панели", note.stateSha256], ["Квитанция", info.digest]];
  if (job) pins.push(["Задание", job.id], ["Создано, НСК", localTime(job.created)],
    ["Обновлено, НСК", localTime(job.updated)], ["Снимок", job.dataset]);
  if (run) pins.push(["Серия", job.digest]);
  fields("jobPins", pins);
  $("morningReceipt").onclick = () => download((note.demo ? "DEMO-" : "") +
    "morning-" + note.day, info.receipt);
  $("nightResults").hidden = !ideas.length;
  for (const result of ideas) {
    const item = group.find(x => x.r.id === result.id);
    const row = document.createElement("article");
    row.append(ruleLink(item, item.rule + " · " + item.r.symbol), el("strong", item.verdict));
    row.append(el("p", armLabel(result.arm) + " · " + result.fills + " сделок · " +
      fmt.format(Number(result.simulatedFees)) + " USDT комиссий · " + fmt.format(result.edgeBps) + " б.п./день к удержанию"));
    if (result.reasons.length) row.append(el("p", result.reasons.join(". ")));
    $("nightRows").append(row);/* NIGHT_ROW */
  }
}

function initIdeas(ideas) {
  ideas.sort((a, b) => b.run.spec.day.localeCompare(a.run.spec.day));
  const arm = $("ideaArm"), status = $("ideaStatus");
  function refresh() {
    const shown = ideas.filter(x => (!arm.value || x.r.proposal.arm === arm.value) &&
      (!status.value || x.r.status === status.value));
    $("ideaCount").textContent = shown.length ? "Показано " + shown.length + " из " + ideas.length :
      "В этой группе нет идей с выбранным решением.";
    $("ideaCard").hidden = !shown.length;
    $("ideaRows").replaceChildren(...shown.map(item => {
      const button = document.createElement("button");
      button.append(el("b", item.rule + " · " + item.r.symbol),
        el("small", date(item.run.spec.day) + " · " + armLabel(item.r.proposal.arm) + " · " + item.verdict));
      button.onclick = () => {
        for (const row of $("ideaRows").children)
          row.setAttribute("aria-pressed", String(button === row));
        showIdea(item, ideas);
        if (matchMedia("(max-width: 930px)").matches) $("ideaName").focus();
      };
      /* IDEA_TARGET */return button;
    }));
    for (const [i, button] of Array.from($("ideaRows").children).entries())
      button.setAttribute("aria-pressed", String(i === 0));
    if (shown.length) showIdea(shown[0], ideas);
  }
  status.onchange = arm.onchange = refresh;
  refresh();
}

function showIdea(item, ideas) {
  const {run, r, pack} = item, proposal = r.proposal, ticket = proposal.passport;
  const key = ticket?.semanticKey;
  const matches = key ? ideas.filter(x => x !== item && x.r.proposal.passport?.semanticKey === key) : [];
  const past = matches.filter(x => x.run.spec.day < run.spec.day);
  const rejected = past.filter(x => x.r.status === "REJECT");
  $("ideaName").textContent = item.rule + " · " + r.symbol;
  $("ideaMeta").textContent = date(proposal.day) + " · " + armLabel(proposal.arm) + " · " + item.verdict;
  $("ideaMechanism").textContent = [proposal.hypothesis, ticket?.mechanism].filter(Boolean).join(" ");
  $("components").replaceChildren();
  const pins = [["Источник", proposal.source], ["Серия", pack.digest], ["Снимок", run.dataset]];
  if (ticket) {
    pins.push(["Идентификатор правила", key], ["Каталог", ticket.catalogSha256]);
    const modules = new Set();
    for (const family of ticket.components) {
      const info = run.research.catalog.sources[family];
      const detail = document.createElement("details");
      detail.append(el("summary", names[family]), el("p", info.rule), el("p", info.mechanism), el("p", info.limitation));
      $("components").append(detail);
      for (const module of info.modules) modules.add(module);
    }
    for (const module of modules) pins.push([module + ".py", run.research.catalog.implementation[module]]);
  }
  $("ideaRefute").textContent = ticket?.falsifier.criterion || proposal.falsifier;
  $("ideaLimit").textContent = ticket?.falsifier.limitation || "В старом отчёте нет полного паспорта.";
  $("ideaPast").textContent = key
    ? "Совпадений в выбранных сериях — " + matches.length + ". На более ранние даты приходится " +
      past.length + ", из них отклонено " + rejected.length + "."
    : "В старом отчёте отсутствует идентификатор для сопоставления.";
  $("pastRuns").replaceChildren(...rejected.map(x =>
    ruleLink(x, date(x.run.spec.day) + " · " + x.pack.digest.slice(0, 8))));
  $("ideaReasons").textContent = [item.verdict, ...r.reasons].join(". ");
  fields("ideaPins", pins);
  $("ideaPins").parentElement.open = false;
  $("ideaAction").replaceChildren(ruleLink(item, "Открыть расчёт и сделки"));
}
