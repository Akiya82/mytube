const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = readFileSync(join(__dirname, "../../orchestrator/static/app.js"), "utf8");

function browser() {
  const timers = new Map();
  const fixtures = new Map();
  const listeners = new Map();
  const requests = [];
  const session = new Map();
  const copied = [];
  let selected = null;
  let canCopy = true;
  let reloads = 0;
  let nextTimer = 0;

  class Element {
    constructor(localName, attributes = {}) {
      this.localName = localName;
      this.attributes = attributes;
      this.dataset = Object.fromEntries(
        Object.entries(attributes).filter(([key]) => key.startsWith("data-")).map(([key, value]) => [
          key.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()), value,
        ])
      );
      this.childNodes = [];
      this.textContent = "";
      this.hidden = false;
      this.style = {};
      this.value = "";
    }

    get isConnected() { return this === document.body || Boolean(this.parent?.isConnected); }
    get className() { return this.getAttribute("class") || ""; }
    getAttribute(key) { return this.attributes[key] ?? null; }
    hasAttribute(key) { return this.getAttribute(key) !== null; }
    setAttribute(key, value) { this.attributes[key] = value; }
    appendChild(child) { child.parent = this; this.childNodes.push(child); return child; }
    focus() { document.activeElement = this; }
    select() { selected = this; this.focus(); }
    contains(el) { return this === el || this.childNodes.some((child) => child.contains(el)); }
    remove() {
      if (!this.parent) return;
      this.parent.childNodes = this.parent.childNodes.filter((child) => child !== this);
      this.parent = null;
    }
    replaceWith(other) {
      const parent = this.parent;
      other.parent = parent;
      parent.childNodes[parent.childNodes.indexOf(this)] = other;
      this.parent = null;
      if (this.contains(document.activeElement)) document.activeElement = document.body;
    }
    matches(selector) {
      return selector.split(",").some((part) => {
        part = part.trim();
        const tag = part.match(/^[a-z-]+/)?.[0];
        const cls = part.match(/\.([\w-]+)/)?.[1];
        const attributes = [...part.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)];
        return (!tag || this.localName === tag) &&
          (!cls || this.className.split(" ").includes(cls)) &&
          attributes.every(([, name, value]) => name === "hidden" ? this.hidden
            : this.hasAttribute(name) && (value === undefined || this.getAttribute(name) === value));
      });
    }
    closest(selector) {
      return this.matches(selector) ? this : this.parent?.closest(selector) || null;
    }
    querySelectorAll(selector) {
      return this.childNodes.flatMap((child) => [
        ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
      ]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  }

  const document = {
    body: new Element("body"),
    addEventListener(name, callback) {
      listeners.set(name, [...(listeners.get(name) || []), callback]);
    },
    querySelectorAll(selector) { return this.body.querySelectorAll(selector); },
    createElement(tag) {
      if (tag !== "template") return new Element(tag);
      return {
        set innerHTML(html) {
          const children = fixtures.get(html) || [];
          this.content = { children, childNodes: children, firstElementChild: children[0] };
        },
      };
    },
    execCommand(command) {
      assert.equal(command, "copy");
      if (canCopy) copied.push(selected.value);
      return canCopy;
    },
  };
  document.activeElement = document.body;
  const navigator = {};
  const fixture = vm.createContext({
    document, navigator, URL,
    window: {
      isSecureContext: false,
      location: {
        origin: "http://local.test", href: "http://local.test/library", reload() { reloads += 1; },
      },
      sessionStorage: {
        getItem: (key) => session.get(key),
        setItem: (key, value) => session.set(key, value),
      },
      prompt() { assert.fail("a report uses the selectable manual field"); },
    },
    setTimeout(callback) { timers.set(++nextTimer, callback); return nextTimer; },
    clearTimeout(id) { timers.delete(id); },
    fetch: () => requests.shift()(),
  });
  const api = vm.runInContext(
    app + "\n({watchLibraryRow, pollLibraryRow, copyFromButton, rememberLibraryRetry, reportIsOpen, setReportOpen})",
    fixture
  );
  const element = (tag, attrs) => new Element(tag, attrs);

  function row(id = "title-a", status = "preparing", attributes = {}) {
    const root = element("li", {
      "data-library-row-id": id, "data-row-url": `/library/${id}/row`,
      "data-error-target": id, "data-row-status": status, ...attributes,
    });
    root.appendChild(element("span", { "data-row-refresh-warning": "", "data-warning-text": "Could not refresh" }));
    return root;
  }

  function report(target, incident, job) {
    const scope = target.dataset.errorTarget;
    const box = target.appendChild(element("div", {
      "data-error-scope": scope, "data-error-incident": incident,
      ...(job && { "data-error-job": job }),
    }));
    const toggle = box.appendChild(element("button", {
      "data-error-toggle": "", "data-control": "error-details", "aria-expanded": "false",
    }));
    const body = box.appendChild(element("pre", { class: "error-report__text" }));
    body.hidden = true;
    const copy = box.appendChild(element("button", {
      "data-control": "copy-report", "data-copy-done-label": "Report copied",
      "data-copy-text": "Details\n<literal report>\nCopied from · Library",
    }));
    const feedback = box.appendChild(element("span", {
      "data-copy-feedback": "", "data-copy-failed-label": "Select and copy the text below.",
    }));
    const manual = box.appendChild(element("textarea", { "data-copy-manual": "" }));
    manual.hidden = true;
    return { box, toggle, body, copy, feedback, manual };
  }

  function response(body, { status = 200, url = "", contentType = "text/html" } = {}) {
    const token = Array.isArray(body) ? String(fixtures.size + 1) : body;
    if (Array.isArray(body)) fixtures.set(token, body);
    return {
      ok: status >= 200 && status < 300, status,
      redirected: Boolean(url), url, headers: { get: () => contentType }, text: async () => token,
    };
  }

  return {
    api, append: (row) => document.body.appendChild(row), copied, document, element,
    fetchWith: (reply) => requests.push(() => Promise.resolve(reply)),
    failFetch: () => requests.push(() => Promise.reject(new Error("network"))),
    timerCount: () => timers.size, reloadCount: () => reloads,
    row, report, response, disableCopy: () => { canCopy = false; },
    nativeCopy: (fn) => { fixture.window.isSecureContext = true; navigator.clipboard = { writeText: fn }; },
  };
}

test("keeps disclosure and focus, warns on the third failure, then resets", async () => {
  const f = browser();
  const original = f.append(f.row());
  const first = f.report(original, "incident-1");
  f.api.setReportOpen(first.box, true);
  first.toggle.focus();
  f.api.watchLibraryRow(original);
  f.api.watchLibraryRow(original);
  assert.equal(f.timerCount(), 1);
  const warning = original.querySelector("[data-row-refresh-warning]");

  f.failFetch();
  await f.api.pollLibraryRow(original);
  assert.equal(warning.textContent, "");
  f.fetchWith(f.response("", { status: 503 }));
  await f.api.pollLibraryRow(original);
  assert.equal(warning.textContent, "");
  f.fetchWith(f.response([f.row("wrong-row")]));
  await f.api.pollLibraryRow(original);
  assert.equal(warning.textContent, "Could not refresh");
  assert.equal(original.isConnected, true);
  assert.equal(first.body.hidden, false);

  const next = f.row();
  const same = f.report(next, "incident-1");
  f.fetchWith(f.response([next]));
  await f.api.pollLibraryRow(original);
  assert.equal(next.isConnected, true);
  assert.equal(same.body.hidden, false);
  assert.equal(f.document.activeElement, same.toggle);
  assert.equal(next.querySelector("[data-row-refresh-warning]").textContent, "");
  f.fetchWith(f.response(""));
  await f.api.pollLibraryRow(next);
  assert.equal(next.isConnected, true);
  assert.equal(next.querySelector("[data-row-refresh-warning]").textContent, "");
  assert.equal(f.timerCount(), 1);
});

test("ignores an older in-flight response and removes only an authoritative missing row", async () => {
  const f = browser();
  const old = f.append(f.row());
  f.api.watchLibraryRow(old);
  let release;
  f.fetchWith(new Promise((resolve) => { release = resolve; }));
  const stale = f.api.pollLibraryRow(old);
  const replacement = f.row();
  old.replaceWith(replacement);
  f.api.watchLibraryRow(replacement);
  release(f.response([f.row("title-a", "active")]));
  await stale;
  assert.equal(replacement.isConnected, true);
  assert.equal(f.timerCount(), 1);
  f.fetchWith(f.response("proxy 404 page", { status: 404 }));
  await f.api.pollLibraryRow(replacement);
  assert.equal(replacement.isConnected, true);
  f.fetchWith(f.response("", { status: 404 }));
  await f.api.pollLibraryRow(replacement);
  assert.equal(replacement.isConnected, false);
  assert.equal(f.timerCount(), 0);
});

test("keeps the row and hands a session redirect to full-page navigation", async () => {
  const f = browser();
  const row = f.append(f.row());
  f.api.watchLibraryRow(row);
  f.fetchWith(f.response("login", { url: "http://local.test/login?next=/library" }));
  await f.api.pollLibraryRow(row);
  assert.equal(f.reloadCount(), 1);
  assert.equal(row.isConnected, true);
  assert.equal(f.timerCount(), 0);
});

test("reopens only the next failure of the explicitly retried episode and job", async () => {
  const f = browser();
  function episode(row, id, job) {
    return row.appendChild(f.element("li", {
      "data-error-target": id, "data-error-edition": `edition-${id}`,
      ...(job && { "data-error-live-job": job }),
    }));
  }
  const prior = f.append(f.row("title-a", "active"));
  const chosen = f.report(episode(prior, "episode-a"), "old-a");
  f.report(episode(prior, "episode-b"), "old-b");
  f.api.setReportOpen(chosen.box, true);
  f.api.rememberLibraryRetry(prior, "episode-a");
  f.api.rememberLibraryRetry(prior, "episode-b");
  const preparing = f.row();
  episode(preparing, "episode-a", "job-a");
  episode(preparing, "episode-b", "job-b");
  prior.replaceWith(preparing);
  f.api.watchLibraryRow(preparing);
  const failed = f.row("title-a", "active");
  const hit = f.report(episode(failed, "episode-a"), "new-a", "job-a");
  const untouched = f.report(episode(failed, "episode-b"), "new-b", "job-b");
  f.fetchWith(f.response([failed]));
  await f.api.pollLibraryRow(preparing);
  assert.equal(hit.body.hidden, false);
  assert.equal(untouched.body.hidden, true);
});

test("a different job or edition cannot redeem an open retry intent", async () => {
  for (const [resultJob, edition] of [["different-job", "edition-a"], ["job-a", "edition-b"]]) {
    const f = browser();
    const prior = f.append(f.row("title-a", "failed", { "data-error-edition": "edition-a" }));
    f.api.setReportOpen(f.report(prior, "first").box, true);
    f.api.rememberLibraryRetry(prior, "title-a");
    const preparing = f.row("title-a", "preparing", {
      "data-error-edition": "edition-a", "data-error-live-job": "job-a",
    });
    prior.replaceWith(preparing);
    f.api.watchLibraryRow(preparing);
    const failed = f.row("title-a", "failed", { "data-error-edition": edition });
    const unrelated = f.report(failed, "new", resultJob);
    f.fetchWith(f.response([failed]));
    await f.api.pollLibraryRow(preparing);
    assert.equal(unrelated.body.hidden, true);
  }
});

test("uses the HTTP copy command and shows inert, selectable text if it fails", async () => {
  const f = browser();
  const row = f.append(f.row("title-a", "failed"));
  const controls = f.report(row, "incident-1");
  const expected = controls.copy.getAttribute("data-copy-text");
  controls.copy.focus();
  await f.api.copyFromButton(controls.copy);
  assert.deepEqual(f.copied, [expected]);
  assert.equal(controls.feedback.textContent, "Report copied");
  assert.equal(controls.body.hidden, true);
  assert.equal(f.document.activeElement, controls.copy);

  f.disableCopy();
  await f.api.copyFromButton(controls.copy);
  assert.equal(controls.feedback.textContent, "Select and copy the text below.");
  assert.equal(controls.manual.hidden, false);
  assert.equal(controls.manual.value, expected);
  assert.equal(f.document.activeElement, controls.manual);
});

test("announces secure clipboard success only after the write succeeds", async () => {
  const f = browser();
  const controls = f.report(f.append(f.row()), "incident-1");
  let release;
  f.nativeCopy((text) => {
    assert.equal(text, controls.copy.getAttribute("data-copy-text"));
    return new Promise((resolve) => { release = resolve; });
  });
  const written = f.api.copyFromButton(controls.copy);
  assert.equal(controls.feedback.textContent, "");
  release();
  await written;
  assert.equal(controls.feedback.textContent, "Report copied");
  assert.deepEqual(f.copied, []);
});
