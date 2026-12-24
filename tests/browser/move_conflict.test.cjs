const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../../orchestrator/static/move-conflict.js"), "utf8");

function fixture() {
  const form = {
    submit() { assert.fail("Selecting a number cannot submit the form"); },
    requestSubmit() { assert.fail("Selecting a number cannot submit the form"); },
  };
  const events = [];
  const attributes = new Set(["aria-invalid", "aria-describedby"]);
  const input = {
    form,
    value: "07",
    removeAttribute: (name) => attributes.delete(name),
    focus() { input.focused = true; },
    dispatchEvent: (event) => events.push([event.type, event.bubbles]),
  };
  const otherInput = { form, value: "8" };
  const conflict = {
    dataset: { moveConflict: "folder-number-0" },
    setAttribute(name) { conflict.resolved = name === "data-resolved"; },
  };
  const button = {
    form,
    dataset: { selectNumber: "9" },
    closest(selector) { return selector === "[data-move-conflict]" ? conflict : null; },
  };
  let click;
  const document = {
    addEventListener(type, handler) {
      assert.equal(type, "click");
      click = handler;
    },
    getElementById(id) { return id === "folder-number-0" ? input : otherInput; },
  };
  vm.runInNewContext(source, { Event, document });
  return {
    input, otherInput, button, conflict, events, attributes,
    click: () => click({ target: { closest: () => button } }),
  };
}

test("the button updates and focuses just its own number field", () => {
  const state = fixture();
  state.click();
  assert.equal(state.input.value, "9");
  assert.equal(state.otherInput.value, "8");
  assert.equal(state.input.focused, true);
  assert.equal(state.conflict.resolved, true);
  assert.equal(state.attributes.size, 0);
  assert.deepEqual(state.events, [["input", true], ["change", true]]);
});

test("a suggestion cannot change a different form or a read-only field", () => {
  const wrongForm = fixture();
  wrongForm.input.form = {};
  wrongForm.click();
  assert.equal(wrongForm.input.value, "07");
  assert.deepEqual(wrongForm.events, []);
  const readOnly = fixture();
  readOnly.input.readOnly = true;
  readOnly.click();
  assert.equal(readOnly.input.value, "07");
});
