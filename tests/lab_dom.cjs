// Execute generated lab HTML offline. The stub only models the controls used by the tests.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

module.exports = function openLab(file, prepare = () => {}) {
  const html = fs.readFileSync(file, "utf8");
  const data = JSON.parse(html.split('id="data">')[1].split("</script>")[0]);
  prepare(data);
  const nodes = new Map();
  const get = name => nodes.get(name);
  const document = {getElementById: get, createElement: element, createElementNS: element,
    querySelector: element};
  function element() {
    return {
      children: [], style: {}, value: "",
      append(...children) { this.children.push(...children); },
      after(button) {
        assert.ok(!nodes.has(button.id), "multiple buttons for the selected rule");
        nodes.set(button.id, button);
      },
      remove() { nodes.delete(this.id); },
      add(option) {
        if (!this.children.length) this.value = option.value;
        this.append(option);
      },
      replaceChildren(...children) {
        for (const child of this.children) child.isConnected = false;
        this.children = children;
        for (const child of children) child.isConnected = true;
        this.value = children[0]?.value;
      },
      getAttribute(key) { return this[key]; },
      setAttribute(key, value) { this[key] = value; },
      focus() { document.activeElement = this; },
      click() { this.onclick(); },
      scrollIntoView() {}, showModal() {},
    };
  }
  for (const [, name] of html.matchAll(/ id="(\w+)"/g)) nodes.set(name, {...element(), id: name});
  for (const name of ["series", "pair", "status"]) get(name).add({value: ""});
  for (const [, key] of html.matchAll(/ aria-controls="(\w+)"/g))
    get("sections").append({...element(), "aria-controls": key});
  for (const name of ["hashes", "ideaPins"]) get(name).parentElement = element();
  get("data").textContent = JSON.stringify(data);
  const context = vm.createContext({
    document, matchMedia: () => ({matches: false}),
    Option: class { constructor(label, value) { this.label = label; this.value = value; } },
  });
  for (const [, script] of html.matchAll(/<script>([\s\S]*?)<\/script>/g))
    vm.runInContext(script, context);
  assert.notEqual(get("main").hidden, true);
  const items = vm.runInContext("items", context);
  const tab = name => get("sections").children.find(b => b["aria-controls"] === name).onclick();
  const select = (name, value) => { get(name).value = value; get(name).onchange(); };
  return {data, get, context, document, items, tab, select};
};
