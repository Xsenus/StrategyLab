// Runs inside detail(). Only the explicit action changes the comparison.
(function offerComparison(item) {
  $("compareSelected")?.remove();
  if (item.run.spec.mode !== "validation") return;
  const button = el("button", "Сравнить выбранное правило");
  button.id = "compareSelected";
  button.type = "button";
  button.setAttribute("aria-describedby", "name");
  $("open").after(button);

  // Keep the same peer if the operator already selected this primary rule.
  function choose(control, value) {
    if (control.value === value) return;
    control.value = value;
    control.onchange();
  }

  button.onclick = () => {
    const {pack, r} = item;
    // A neighbour is never eligible as the main rule. Use its parent from
    // this exact series, including half-up rounding for periods 38 and 63.
    const primary = r.core ? item : items.find(x =>
      x.pack.digest === pack.digest && x.r.core && x.r.symbol === r.symbol && x.r.family === r.family &&
      [75, 125].some(pct => Math.floor((x.r.period * pct + 50) / 100) === r.period));
    choose($("compareSeries"), pack.digest);
    choose($("compareRule"), primary.r.id);
    if (!r.core) choose($("compareTo"), r.id);
    section("comparison");
    $(r.core ? "compareRule" : "compareTo").focus();
  };
})(current);
