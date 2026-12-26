"use strict";

// Read-only handoff. No filesystem paths or Git revisions guessed from the browser.
function validationCommand(dataset, digest, rule, revision) {
  const hash = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
  if (!hash(dataset) || !hash(digest) || typeof rule !== "string" ||
      !/^(BTC|ETH)-(sma|momentum)-[1-9][0-9]{0,2}$/.test(rule) ||
      (revision !== undefined && !(typeof revision === "string" && /^[a-f0-9]{40}$/.test(revision)))) {
    return null;
  }
  const lines = [
    "$folder = Read-Host 'Папка с каталогами search и validation'",
    revision ? "$revision = '" + revision + "'" : "$revision = Read-Host 'Полный SHA коммита расчёта'",
    "$page = Read-Host 'Новый файл HTML вне папки данных'",
    "python -B src/validation_view.py --root $folder --dataset " + dataset +
      " --sha256 " + digest + " --commit $revision --rule " + rule + " --output $page",
    "if ($LASTEXITCODE -ne 0) { throw 'Проверка исходных материалов не пройдена' }",
  ];
  return "& {\n  " + lines.join("\n  ") + "\n}";
}

function offerValidationReplay(anchor, mode, dataset, digest, rule, revision) {
  document.getElementById("validationReplay")?.remove();
  if (mode !== "validation") return;
  const command = validationCommand(dataset, digest, rule, revision);
  if (!command) return;
  const box = document.createElement("details");
  box.id = "validationReplay";
  const heading = document.createElement("summary");
  heading.textContent = "Пересчитать сделки при задержке и двойных расходах";
  const instructions = document.createElement("p");
  instructions.textContent = "Ниже показаны сделки базового режима. Для посуточного сравнения всех трёх режимов " +
    "выполните команду в PowerShell из корня проекта с активным окружением Python. " +
    (revision ? "Версия расчётного кода сверена при создании отчёта." :
      "Возьмите версию кода из записи исходного запуска. Требуется полный SHA коммита.");
  const code = document.createElement("textarea");
  code.setAttribute("aria-label", "Команда PowerShell для " + rule);
  code.readOnly = true;
  code.spellcheck = false;
  code.rows = 9;
  code.style.cssText = "display:block;width:100%;box-sizing:border-box;resize:vertical;" +
    "font:13px/1.5 monospace;overflow-wrap:anywhere;padding:10px;margin:10px 0";
  code.value = command;
  const select = document.createElement("button");
  select.type = "button";
  select.textContent = "Выделить команду";
  select.onclick = () => { code.focus(); code.select(); };
  box.append(heading, instructions, code, select);
  anchor.after(box);
}
