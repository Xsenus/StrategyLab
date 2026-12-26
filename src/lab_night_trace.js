"use strict";

const validationTitle = "Протокол проверки 2021–2023";
const ideaButtons = new WeakMap();

function nightControls(source) {
  // search-v1 describes validation, not the diagnostic year of a night job.
  $("protocol").hidden = !items.some(x => x.run.spec.mode === "validation");
  $("protocol").textContent = "Скачать протокол проверки 2021–2023";
  if (!source.morning) return;
  const note = JSON.parse(source.morning.receipt);
  if (!note.ideas.length) return;
  const {pack} = items.find(x => x.pack.digest === note.job.digest);
  const button = el("button", "Скачать протокол ночи");
  button.id = "nightSummary";
  button.type = "button";
  button.onclick = () => download((note.demo ? "DEMO-" : "") + "summary-" + pack.digest.slice(0, 8), pack.summary);
  $("morningReceipt").after(button);
}

function addCycleChecks(item, checks) {
  if (!item.run.research) return;
  checks.push(["Полные циклы", item.r.cycles]);
  const minimum = item.r.proposal.passport?.falsifier.minCycles;
  if (Number.isSafeInteger(minimum) && minimum > 0) checks.push(["Минимум по паспорту", minimum]);
}

function bindIdea(item, button) {
  // A rule ID may recur across series. Use the exact item from this pack.
  ideaButtons.set(item, button);
  button.append(el("small", "Серия " + item.pack.digest.slice(0, 8)));
}

function ideaLink(item) {
  const link = el("button", item.r.proposal.passport ? "Открыть паспорт гипотезы" : "Открыть гипотезу");
  link.type = "button";
  link.setAttribute("aria-label", link.textContent + " · " + item.rule + " · " + item.r.symbol);
  link.onclick = () => {
    // Drop only filters that would hide the requested row. Ordinary tab
    // changes should keep the operator's independent selection intact.
    const arm = $("ideaArm"), status = $("ideaStatus");
    if (arm.value && arm.value !== item.r.proposal.arm) arm.value = "";
    if (status.value && status.value !== item.r.status) status.value = "";
    if (!ideaButtons.get(item)?.isConnected) arm.onchange();
    section("ideas");
    const button = ideaButtons.get(item);
    button.scrollIntoView({block: "nearest"});
    button.click();
    $("ideaName").focus();
  };
  return link;
}

function addNightEvidence(row, item) {
  const checks = [];
  addCycleChecks(item, checks);
  row.append(el("p", checks.map(([title, n]) => title + " — " + n).join(" · ")), ideaLink(item));
}

function offerIdea(item) {
  $("selectedIdea")?.remove();
  if (!item.run.research) return;
  const button = ideaLink(item);
  button.id = "selectedIdea";
  $("open").after(button);
}
