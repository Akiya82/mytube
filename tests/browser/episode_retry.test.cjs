const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../../orchestrator/static/app.js"), "utf8");

function fixture() {
  const route = "/library/title-a/retry";
  const requests = [];
  const handlers = new Map();
  const document = {
    activeElement: null,
    addEventListener(event, callback) {
      handlers.set(event, [...(handlers.get(event) || []), callback]);
    },
    querySelectorAll: () => [],
    createElement() {
      return {
        set innerHTML(html) {
          assert.equal(html, "current candidates");
          this.content = { firstElementChild: fresh, children: [fresh] };
        },
      };
    },
  };
  let release;
  const context = vm.createContext({
    document, URLSearchParams,
    window: { sessionStorage: { getItem: () => "[]" } },
    FormData: class {
      constructor(form) {
        return [
          ["episode_selection", "true"],
          ...form.checks.filter((check) => check.checked).map((check) => ["episode_choice", check.dataset.retryEpisode]),
        ];
      }
    },
    fetch(path, options) {
      requests.push({ path, options });
      return new Promise((resolve) => { release = resolve; });
    },
  });
  const api = vm.runInContext(
    script + "\n({updateEpisodeRetrySelection, toggleEpisodeRetrySelection, submitEpisodeRetry, retryOpeners})",
    context
  );
  const focusable = () => ({
    focus() { document.activeElement = this; }, isConnected: true,
  });

  function form(episodeIds, selected = []) {
    const checks = episodeIds.map((id) => ({
      ...focusable(), dataset: { retryEpisode: id }, checked: selected.includes(id),
    }));
    const toggle = { dataset: { selectLabel: "Select all", clearLabel: "Clear selection" }, hidden: true };
    const count = { dataset: { countLabel: "Selected — {count}" } };
    const submit = {};
    const attrs = new Map([["action", route]]);
    return {
      localName: "form", dataset: { retryForm: "title-a" },
      checks, toggle, count, submit, isConnected: true,
      getAttribute: (key) => attrs.get(key),
      setAttribute: (key, value) => attrs.set(key, value),
      querySelectorAll: () => checks,
      querySelector: (selector) => ({
        "[data-retry-all]": toggle, "[data-retry-count]": count, "[data-retry-submit]": submit,
      })[selector],
      replaceWith(next) { this.isConnected = false; this.replacement = next; },
    };
  }
  const fresh = form(["episode-1", "episode-3"], ["episode-1"]);
  const dialog = { closest: () => ({}) };
  return {
    api, document, dialog, form, fresh, requests, focusable,
    deliverStale() {
      release({
        status: 409, headers: { get: () => "text/html" }, text: async () => "current candidates",
      });
    },
    close(target) { handlers.get("close").forEach((callback) => callback({ target })); },
  };
}

test("one stable selection action selects and clears with a polite count", () => {
  const f = fixture();
  const form = f.form(["episode-1", "episode-2", "episode-3"]);
  const button = form.toggle;
  f.api.updateEpisodeRetrySelection(form);
  assert.equal(form.submit.disabled, true);
  assert.equal(form.count.textContent, "Selected — 0");
  assert.equal(button.textContent, "Select all");

  f.api.toggleEpisodeRetrySelection(form);
  assert.equal(form.toggle, button);
  assert.ok(form.checks.every((check) => check.checked));
  assert.equal(form.count.textContent, "Selected — 3");
  assert.equal(form.submit.disabled, false);
  assert.equal(button.textContent, "Clear selection");

  f.api.toggleEpisodeRetrySelection(form);
  assert.equal(form.toggle, button);
  assert.ok(form.checks.every((check) => !check.checked));
  assert.equal(form.submit.disabled, true);
  assert.equal(button.textContent, "Select all");
});

test("stale confirmation sends only selected IDs, declines duplicates and restores eligible focus", async () => {
  const f = fixture();
  const original = f.form(["episode-1", "episode-2", "episode-3"], ["episode-1", "episode-2"]);
  original.checks[1].focus();
  const posted = f.api.submitEpisodeRetry(original, f.dialog);
  await f.api.submitEpisodeRetry(original, f.dialog);
  assert.equal(f.requests.length, 1);
  assert.deepEqual(f.requests[0].options.body.getAll("episode_choice"), ["episode-1", "episode-2"]);
  assert.equal(original.submit.disabled, true);
  assert.ok(original.checks.every((check) => check.disabled));

  f.deliverStale();
  await posted;
  assert.equal(original.replacement, f.fresh);
  assert.deepEqual(f.fresh.checks.map((check) => [check.dataset.retryEpisode, check.checked]), [
    ["episode-1", true], ["episode-3", false],
  ]);
  assert.equal(f.fresh.count.textContent, "Selected — 1");
  assert.equal(f.document.activeElement, f.fresh.checks[0]);
  assert.equal(f.fresh.submit.disabled, false);
});

test("the native close event restores focus to the dialog opener", () => {
  const f = fixture();
  const opener = f.focusable();
  f.api.retryOpeners.set(f.dialog, opener);
  f.close(f.dialog);
  assert.equal(f.document.activeElement, opener);
});
