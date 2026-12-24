// Hand-written browser behaviour -- no HTMX, no client framework.
// Delegated listeners so elements added by a server-rendered fragment swap
// work without re-binding anything.

function copyTextToClipboard(text) {
  const previous = document.activeElement;
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "0";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch (err) {
    copied = false;
  }
  area.remove();
  previous?.focus({ preventScroll: true });
  return copied;
}

const copyAttempts = new WeakMap();

async function copyFromButton(button) {
  const attempt = {};
  const previous = copyAttempts.get(button);
  const original = previous?.original || Array.from(button.childNodes);
  copyAttempts.set(button, { attempt, original });
  const text = button.getAttribute("data-copy-text");
  const doneLabel = button.getAttribute("data-copy-done-label") || button.textContent;
  const report = button.closest("[data-error-scope]");
  const feedback = report?.querySelector("[data-copy-feedback]");
  const manual = report?.querySelector("[data-copy-manual]");
  const current = () => button.isConnected && copyAttempts.get(button)?.attempt === attempt;

  let copied = false;
  if (window.isSecureContext && typeof navigator.clipboard?.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      copied = true;
    } catch (error) {
      if (current()) copied = copyTextToClipboard(text);
    }
  } else {
    // Keep the HTTP copy command inside the original activation.
    copied = copyTextToClipboard(text);
  }
  if (!current()) return;
  if (copied && document.activeElement === document.body) button.focus({ preventScroll: true });

  if (feedback && manual) {
    manual.hidden = copied;
    if (copied) {
      feedback.textContent = doneLabel;
    } else {
      feedback.textContent = feedback.dataset.copyFailedLabel;
      manual.value = text;
      manual.focus({ preventScroll: true });
      manual.select();
    }
  } else if (copied) {
    button.textContent = doneLabel;
    setTimeout(() => {
      if (!current()) return;
      button.replaceChildren(...original);
      copyAttempts.delete(button);
    }, 2000);
  } else {
    button.replaceChildren(...original);
    window.prompt("", text);
  }
}

function setReportOpen(report, open) {
  const button = report.querySelector("[data-error-toggle]");
  const body = report.querySelector(".error-report__text");
  if (!button || !body) return;
  button.setAttribute("aria-expanded", String(open));
  body.hidden = !open;
}

function reportIsOpen(report) {
  return report?.querySelector("[data-error-toggle]")?.getAttribute("aria-expanded") === "true";
}

document.addEventListener("click", (event) => {
  const toggle = event.target.closest("[data-error-toggle]");
  if (toggle) {
    const report = toggle.closest("[data-error-scope]");
    if (report) setReportOpen(report, !reportIsOpen(report));
    return;
  }
  const button = event.target.closest("[data-copy-text]");
  if (button && !button.disabled) void copyFromButton(button);
});

// A disclosure's open state and a focused control's identity both key off
// data-episode-id plus a control name:
// neither the DOM node nor its own identity survive a poll's row
// replacement, but this pair does, since the fresh fragment carries the
// identical attributes for the identical episode. data-control (set on
// each episode row's own actions in partials/episode_row.html)
// disambiguates otherwise-identical controls (the copy button and the
// Check link share a class); anything else falls back to its own name or
// class, which is enough while an episode row offers only those two.
function _controlKey(el) {
  if (!el) return null;
  const report = el.closest("[data-error-scope]");
  const scope = el.closest("[data-edition-id]") || el.closest("[data-episode-id]");
  const id = report?.dataset.errorScope || scope?.dataset.editionId || scope?.dataset.episodeId || "";
  const control = el.getAttribute("data-control") || el.getAttribute("name") ||
    el.closest("form")?.getAttribute("action") || el.getAttribute("href") || el.localName;
  return `${id}::${control}`;
}

// Copies every details[data-episode-id]'s own open state from the row
// about to be discarded onto the matching details in the fresh fragment,
// and returns the focused control's key when focus was inside this row --
// both read before the swap, since the old row is still the one carrying
// the operator's own state at that point.
function _syncEpisodeState(oldRow, freshRow) {
  oldRow.querySelectorAll("details[data-episode-id]").forEach((details) => {
    const id = details.getAttribute("data-episode-id");
    const match = freshRow.querySelector(`details[data-episode-id="${id}"]`);
    if (match) match.open = details.open;
  });
  return oldRow.contains(document.activeElement) ? _controlKey(document.activeElement) : null;
}

// Restores focus onto the element in the fresh fragment sharing the
// captured key, once that fragment is actually in the document --
// .focus() on a still-detached node has no effect, so this always runs
// after row.replaceWith(fresh), never before it.
function _restoreFocus(freshRow, key) {
  if (!key) return;
  for (const el of freshRow.querySelectorAll("button, a[href], input, select, summary, textarea, [tabindex]")) {
    if (_controlKey(el) === key && !el.disabled && !el.closest("[hidden]")) {
      return el.focus({ preventScroll: true });
    }
  }
}

function rowReports(row) {
  return new Map(
    Array.from(row.querySelectorAll("[data-error-scope]"), (report) => [report.dataset.errorScope, report])
  );
}

function syncReportState(oldRow, freshRow) {
  const previous = rowReports(oldRow);
  for (const [scope, report] of rowReports(freshRow)) {
    const old = previous.get(scope);
    if (old?.dataset.errorIncident !== report.dataset.errorIncident) continue;
    setReportOpen(report, reportIsOpen(old));
    const oldManual = old.querySelector("[data-copy-manual]");
    const manual = report.querySelector("[data-copy-manual]");
    if (oldManual && !oldManual.hidden && manual) {
      manual.hidden = false;
      manual.value = report.querySelector('[data-control="copy-report"]').getAttribute("data-copy-text");
    }
    const oldFeedback = old.querySelector("[data-copy-feedback]");
    const feedback = report.querySelector("[data-copy-feedback]");
    if (oldFeedback && feedback) feedback.textContent = oldFeedback.textContent;
  }
}

const retryStorageKey = "mytube.libraryRetry";
const retryLifetime = 24 * 60 * 60 * 1000;

function loadRetryIntents() {
  try {
    const entries = JSON.parse(window.sessionStorage.getItem(retryStorageKey) || "[]");
    return new Map(entries.filter(([, entry]) => Date.now() - entry.started < retryLifetime));
  } catch (error) {
    return new Map();
  }
}

const retryIntents = loadRetryIntents();

function saveRetryIntents() {
  try {
    window.sessionStorage.setItem(retryStorageKey, JSON.stringify(Array.from(retryIntents)));
  } catch (error) {
    // Some browsers disable session storage. Same-page refresh still works.
  }
}

function rememberLibraryRetry(row, scope) {
  if (!row) return;
  const previous = rowReports(row).get(scope);
  const target = previous?.closest("[data-error-target]");
  retryIntents.delete(scope);
  if (target && reportIsOpen(previous)) {
    retryIntents.set(scope, {
      incident: previous.dataset.errorIncident,
      editionId: target.dataset.errorEdition,
      started: Date.now(),
    });
    if (retryIntents.size > 64) retryIntents.delete(retryIntents.keys().next().value);
  }
  saveRetryIntents();
}

function applyRetryIntents(row) {
  if (!retryIntents.size) return;
  const reports = rowReports(row);
  let changed = false;
  for (const target of [row, ...row.querySelectorAll("[data-error-target]")]) {
    const scope = target.dataset.errorTarget;
    const intent = retryIntents.get(scope);
    if (!intent) continue;
    const report = reports.get(scope);
    const sameEdition = intent.editionId === target.dataset.errorEdition;
    const expired = Date.now() - intent.started >= retryLifetime;
    if (expired || !sameEdition || report || (!target.dataset.errorLiveJob && !target.dataset.jobStage)) {
      if (report && !expired && sameEdition &&
          report.dataset.errorIncident !== intent.incident &&
          (!intent.jobId || !report.dataset.errorJob || report.dataset.errorJob === intent.jobId)) {
        setReportOpen(report, true);
      }
      retryIntents.delete(scope);
      changed = true;
    } else if (!intent.jobId && target.dataset.errorLiveJob) {
      intent.jobId = target.dataset.errorLiveJob;
      changed = true;
    }
  }
  if (changed) saveRetryIntents();
}

const libraryPolls = new Map();
const libraryRowStatuses = new Set(["active", "preparing", "failed", "pending_delete"]);

function scheduleLibraryPoll(state) {
  if (state.timer !== null || state.inFlight) return;
  state.timer = setTimeout(() => {
    state.timer = null;
    void pollLibraryRow(state.row);
  }, 4000);
}

function watchLibraryRow(row) {
  applyRetryIntents(row);
  if (row.dataset.rowStatus !== "preparing") return;
  const id = row.dataset.libraryRowId;
  const previous = libraryPolls.get(id);
  if (previous?.row === row) return;
  if (previous) clearTimeout(previous.timer);
  const state = { row, timer: null, inFlight: false, failures: 0 };
  libraryPolls.set(id, state);
  scheduleLibraryPoll(state);
}

function readLibraryFragment(row, html) {
  const template = document.createElement("template");
  template.innerHTML = html.trim();
  const fresh = template.content.firstElementChild;
  const extraText = Array.from(template.content.childNodes)
    .some((node) => node.nodeType === 3 && node.textContent.trim());
  if (extraText || template.content.children.length !== 1 || fresh.localName !== row.localName ||
      fresh.dataset.libraryRowId !== row.dataset.libraryRowId ||
      fresh.dataset.rowUrl !== row.dataset.rowUrl || !libraryRowStatuses.has(fresh.dataset.rowStatus)) return null;
  return fresh;
}

async function pollLibraryRow(row) {
  const id = row.dataset.libraryRowId;
  const state = libraryPolls.get(id);
  const current = () => libraryPolls.get(id) === state && state.row === row && row.isConnected;
  if (!state || state.row !== row || state.inFlight) return;
  if (!current()) {
    libraryPolls.delete(id);
    return;
  }
  clearTimeout(state.timer);
  state.timer = null;
  state.inFlight = true;

  try {
    if (row.querySelector("[data-retry-dialog][open]")) return;
    const res = await fetch(row.dataset.rowUrl);
    if (!current() || row.querySelector("[data-retry-dialog][open]")) return;
    if (res.redirected) {
      const target = new URL(res.url, window.location.href);
      if (target.origin === window.location.origin && ["/login", "/setup"].includes(target.pathname)) {
        libraryPolls.delete(id);
        window.location.reload();
        return;
      }
      throw new Error("Unexpected Library redirect");
    }
    const html = await res.text();
    if (!current() || row.querySelector("[data-retry-dialog][open]")) return;
    if (res.status === 404 && !html.trim()) {
      libraryPolls.delete(id);
      row.remove();
      return;
    }
    const fresh = res.ok && res.headers.get("content-type")?.startsWith("text/html")
      ? readLibraryFragment(row, html) : null;
    if (!fresh) throw new Error("Unexpected Library fragment");

    const focusKey = _syncEpisodeState(row, fresh);
    syncReportState(row, fresh);
    applyRetryIntents(fresh);
    const result = fresh.querySelector("[data-retry-result]");
    if (result) result.textContent = row.querySelector("[data-retry-result]")?.textContent || "";
    row.replaceWith(fresh);
    _restoreFocus(fresh, focusKey);
    state.row = fresh;
    state.failures = 0;
    state.awaitingRefresh = false;
    if (fresh.dataset.rowStatus === "pending_delete") tickCountdown(fresh);
  } catch (error) {
    if (!current()) return;
    state.failures += 1;
    if (state.failures === 3) {
      const warning = row.querySelector("[data-row-refresh-warning]");
      if (warning) warning.textContent = warning.dataset.warningText;
    }
  } finally {
    state.inFlight = false;
    if (libraryPolls.get(id) === state) {
      if (state.row.isConnected && (state.awaitingRefresh || state.row.dataset.rowStatus === "preparing")) {
        scheduleLibraryPoll(state);
      }
      else libraryPolls.delete(id);
    }
  }
}

document.querySelectorAll("[data-library-row-id][data-row-url]").forEach(watchLibraryRow);

const retryOpeners = new WeakMap();
const completedRetryDialogs = new WeakSet();
const retryChecks = (form) => Array.from(form.querySelectorAll("[data-retry-episode]"));

function updateEpisodeRetrySelection(form) {
  const checks = retryChecks(form);
  const count = checks.filter((check) => check.checked).length;
  const busy = form.getAttribute("aria-busy") === "true";
  const toggle = form.querySelector("[data-retry-all]");
  const status = form.querySelector("[data-retry-count]");
  const submit = form.querySelector("[data-retry-submit]");
  checks.forEach((check) => { check.disabled = busy; });
  if (toggle && status && submit) {
    toggle.hidden = false;
    toggle.textContent = count === checks.length ? toggle.dataset.clearLabel : toggle.dataset.selectLabel;
    toggle.disabled = busy;
    status.textContent = status.dataset.countLabel.replace("{count}", count);
    submit.disabled = busy || count === 0;
  }
}

function toggleEpisodeRetrySelection(form) {
  const checks = retryChecks(form);
  const select = checks.some((check) => !check.checked);
  checks.forEach((check) => { check.checked = select; });
  updateEpisodeRetrySelection(form);
}

function focusEpisodeRetryForm(form, episodeId) {
  const checks = retryChecks(form);
  const control = checks.find((check) => check.dataset.retryEpisode === episodeId) ||
    checks.find((check) => check.checked) || checks[0] ||
    form.querySelector("[data-retry-stale]") || form.querySelector("[data-retry-close]");
  control?.focus({ preventScroll: true });
}

function replaceStaleRetryForm(form, html, episodeId) {
  const template = document.createElement("template");
  template.innerHTML = html.trim();
  const fresh = template.content.firstElementChild;
  if (template.content.children.length !== 1 || fresh.localName !== "form" ||
      fresh.dataset.retryForm !== form.dataset.retryForm ||
      fresh.getAttribute("action") !== form.getAttribute("action")) return false;
  form.replaceWith(fresh);
  updateEpisodeRetrySelection(fresh);
  focusEpisodeRetryForm(fresh, episodeId);
  return true;
}

function showEpisodeRetryResult(row, message) {
  const id = row.dataset.libraryRowId;
  if (!row.isConnected) {
    row = Array.from(document.querySelectorAll("[data-library-row-id]"))
      .find((fresh) => fresh.dataset.libraryRowId === id);
    if (!row) return;
  }
  const result = row.querySelector("[data-retry-result]");
  if (result) {
    result.textContent = message;
    result.focus({ preventScroll: true });
  }
  const previous = libraryPolls.get(id);
  if (previous) clearTimeout(previous.timer);
  libraryPolls.set(id, { row, timer: null, inFlight: false, failures: 0, awaitingRefresh: true });
  void pollLibraryRow(row);
}

async function submitEpisodeRetry(form, dialog) {
  if (form.getAttribute("aria-busy") === "true") return;
  const checks = retryChecks(form).filter((check) => check.checked);
  if (!checks.length) return;
  const row = dialog.closest("[data-library-row-id]");
  const activeEpisode = document.activeElement?.dataset.retryEpisode;
  const body = new URLSearchParams(new FormData(form));
  form.setAttribute("aria-busy", "true");
  updateEpisodeRetrySelection(form);
  try {
    const response = await fetch(form.getAttribute("action"), {
      method: "POST", headers: { "X-MyTube-Retry": "fragment" }, body,
    });
    if (response.redirected) {
      const location = new URL(response.url, window.location.href);
      if (location.origin === window.location.origin && ["/login", "/setup"].includes(location.pathname)) {
        return window.location.reload();
      }
      throw new Error("Unexpected retry redirect");
    }
    if (response.status === 409 && response.headers.get("content-type")?.startsWith("text/html") &&
        replaceStaleRetryForm(form, await response.text(), activeEpisode)) return;
    if (!response.ok) throw new Error("Retry was not confirmed");
    const result = await response.json();
    if (result.queued !== checks.length || typeof result.message !== "string") {
      throw new Error("Unexpected retry response");
    }
    for (const check of checks) rememberLibraryRetry(row, `episode-${check.dataset.retryEpisode}`);
    if (dialog.open) {
      completedRetryDialogs.add(dialog);
      dialog.close();
    }
    showEpisodeRetryResult(row, result.message);
  } catch (error) {
    const feedback = form.querySelector("[data-retry-feedback]");
    if (feedback) feedback.textContent = feedback.dataset.failedLabel;
  } finally {
    form.setAttribute("aria-busy", "false");
    if (form.isConnected) updateEpisodeRetrySelection(form);
  }
}

document.addEventListener("click", (event) => {
  const open = event.target.closest("[data-retry-open]");
  if (open) {
    const dialog = document.getElementById(open.getAttribute("aria-controls"));
    if (typeof dialog?.showModal !== "function") return;
    event.preventDefault();
    const form = dialog.querySelector("[data-retry-form]");
    if (dialog.open || form.getAttribute("aria-busy") === "true") return;
    retryOpeners.set(dialog, open);
    retryChecks(form).forEach((check) => { check.checked = false; });
    updateEpisodeRetrySelection(form);
    dialog.showModal();
    focusEpisodeRetryForm(form);
    return;
  }
  const toggle = event.target.closest("[data-retry-all]");
  if (toggle && !toggle.disabled) toggleEpisodeRetrySelection(toggle.form);
  const close = event.target.closest("[data-retry-close]");
  if (close) close.closest("[data-retry-dialog]").close();
});

document.addEventListener("close", (event) => {
  const opener = retryOpeners.get(event.target);
  retryOpeners.delete(event.target);
  if (!completedRetryDialogs.delete(event.target) && opener?.isConnected) {
    opener.focus({ preventScroll: true });
  }
}, true);

document.addEventListener("change", (event) => {
  if (event.target.matches("[data-retry-episode]")) updateEpisodeRetrySelection(event.target.form);
});

document.querySelectorAll("[data-retry-form]").forEach(updateEpisodeRetrySelection);
document.querySelectorAll("[data-retry-focus]").forEach((result) => result.focus({ preventScroll: true }));

// Delete/undo/purge confirmation: a native confirm() dialog, the
// deliberately minimal mechanism -- keyboard- and screen-reader-operable
// for free, no custom modal. A form carrying data-confirm blocks its own
// submit unless the operator accepts the dialog.
//
// data-submit-once (the create-password form): the setup token is
// consumed the instant the first submission succeeds, so a double-click
// sends a second POST carrying a now-spent token -- the browser abandons
// the first navigation and shows the second response, and the operator
// ends up looking at "this link is no longer valid" seconds after their
// account was in fact created. Disabling the button on submit is the fix;
// nothing on the server can tell that second request apart from a
// stranger replaying the token.
document.addEventListener("submit", (event) => {
  const message = event.target.getAttribute("data-confirm");
  if (message && !confirm(message)) return event.preventDefault();
  const dialog = event.target.closest("[data-retry-dialog]");
  if (!event.defaultPrevented && dialog && event.target.hasAttribute("data-retry-form")) {
    event.preventDefault();
    void submitEpisodeRetry(event.target, dialog);
    return;
  }
  if (!event.defaultPrevented && event.target.dataset.errorRetry) {
    rememberLibraryRetry(
      event.target.closest("[data-library-row-id]"), event.target.dataset.errorRetry
    );
  }
  if (event.target.hasAttribute("data-submit-once"))
    event.target.querySelector('[type="submit"]').disabled = true;
  // The folder button's own disable-and-relabel:
  // any submit button carrying data-loading-label swaps to it and
  // disables, so a wait for N probes has feedback from the first
  // millisecond and a second click cannot start a second burst of them.
  const loadingButton = event.target.querySelector("[data-loading-label]");
  if (loadingButton) {
    loadingButton.disabled = true;
    loadingButton.textContent = loadingButton.getAttribute("data-loading-label");
  }
});

// Delete countdown tick: computed every second from the
// server-rendered absolute data-deadline (ms since epoch) on the row --
// never polled from the server, so a reload shows the true remaining time
// instead of restarting the clock.
function tickCountdown(row) {
  const chip = row.querySelector(".chip--deleting");
  if (!chip) return;
  const remaining = Math.max(0, Math.round((Number(row.getAttribute("data-deadline")) - Date.now()) / 1000));
  const mm = String(Math.floor(remaining / 60)).padStart(2, "0");
  const ss = String(remaining % 60).padStart(2, "0");
  chip.textContent = chip.getAttribute("data-countdown-template").replace("{mm}", mm).replace("{ss}", ss);
  if (remaining > 0) setTimeout(() => tickCountdown(row), 1000);
}

document
  .querySelectorAll('.library-row[data-row-status="pending_delete"]')
  .forEach((row) => tickCountdown(row));

// Playlist reorder: drag-and-drop layered on top of the required up/down
// arrows -- hand-written against native drag events, no library.
// A drop fires the same one-step move request an arrow's own form
// submits, repeated once per position crossed: one server-side
// reorder path, not a client-computed order posted wholesale.
let _draggedItemId = null;

document.addEventListener("dragstart", (event) => {
  const row = event.target.closest('.member-row[draggable="true"]');
  if (row) _draggedItemId = row.getAttribute("data-item-id");
});

// A drag the operator abandons (Escape, or a drop outside the list) never
// reaches the drop handler that would otherwise clear this, and a stale id
// left behind would let the next unrelated drop -- a file dragged in from
// the desktop, say -- fire a move for a row nobody touched.
document.addEventListener("dragend", () => {
  _draggedItemId = null;
});

document.addEventListener("dragover", (event) => {
  if (_draggedItemId && event.target.closest(".member-row")) event.preventDefault();
});

document.addEventListener("drop", (event) => {
  const targetRow = event.target.closest(".member-row");
  const list = targetRow && targetRow.closest(".member-list");
  const itemId = _draggedItemId;
  _draggedItemId = null;
  if (!targetRow || !list || !itemId) return;
  event.preventDefault();

  const rows = Array.from(list.querySelectorAll(".member-row"));
  const from = rows.findIndex((row) => row.getAttribute("data-item-id") === itemId);
  const to = rows.indexOf(targetRow);
  if (from === -1 || to === -1 || from === to) return;

  const playlistId = list.getAttribute("data-playlist-id");
  reorderPlaylistMember(playlistId, itemId, to > from ? "down" : "up", Math.abs(to - from)).catch(() => {});
});

// The move POST always redirects (the baseline), success included --
// res.redirected is true either way, so a dead session is told apart by
// WHERE it landed (login) rather than whether it redirected at all. A
// request that fails outright, or lands on login, reloads rather than
// leaving the drag's visual position uncorrected: nothing here ever
// reorders the DOM directly, so there is nothing else to roll back.
async function reorderPlaylistMember(playlistId, itemId, direction, steps) {
  for (let step = 0; step < steps; step++) {
    const res = await fetch(`/playlists/${playlistId}/items/${itemId}/move`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: `direction=${direction}`,
    });
    if (!res.ok || new URL(res.url).pathname === "/login") return window.location.reload();
  }

  // Refetch the member fragment (a GET, safe to re-fetch/reload) and
  // install only its order section -- the fragment route never queries
  // the picker, so swapping in more than that would blank the picker
  // already on the page.
  const res = await fetch(`/playlists/${playlistId}/items`);
  if (!res.ok || new URL(res.url).pathname === "/login") return window.location.reload();
  const template = document.createElement("template");
  template.innerHTML = (await res.text()).trim();
  const fresh = template.content.querySelector(".playlist-order");
  const current = document.querySelector(".playlist-order");
  if (fresh && current) current.replaceWith(fresh);
}

// The on-demand preview: two delegated
// click handlers, same disable-and-swap-the-label mechanism the copy-link
// button already uses above, extended with a second mechanism this screen
// needs -- replacing only the .preview-panel element with the fragment
// the render route answers, never the whole Conversion block or the page.
//
// Neither handler reads the subtitle/layout choice from the panel itself
// -- the panel is swapped out on every render, so anything it carried
// would not survive a second click. Both read straight off the
// surrounding form's own radio groups and text field at click time,
// exactly the values a normal submit of that same form would send.
function _previewFormValues(form) {
  const subtitleChoice = form.querySelector('[name="subtitle_choice"]:checked');
  const layout = form.querySelector('[name="stereo_layout"]:checked');
  const body = new URLSearchParams();
  body.set("subtitle_choice", subtitleChoice ? subtitleChoice.value : "none");
  body.set(
    "subtitle_manual_path",
    (form.querySelector('[name="subtitle_manual_path"]') || {}).value || ""
  );
  body.set("stereo_layout", layout ? layout.value : "2d");
  return body;
}

// The folder screen's own row carries its
// path on an ancestor of the clicked control; the single-file form has no
// such ancestor, so this falls through to the shared panel's own
// attribute unchanged -- the byte-for-byte behaviour that form already
// had.
function _previewPathFor(button, form) {
  const row = button.closest("[data-preview-path]");
  if (row) return row.getAttribute("data-preview-path");
  const panel = form.querySelector("[data-preview-panel]");
  return panel ? panel.getAttribute("data-preview-path") : "";
}

async function _requestPreview(button, form, after) {
  const panel = form.querySelector("[data-preview-panel]");
  if (!panel) return;
  const body = _previewFormValues(form);
  const path = _previewPathFor(button, form);
  body.set("after", after);

  const originalLabel = button.textContent;
  button.disabled = true;
  button.textContent = button.getAttribute("data-preview-loading-label") || originalLabel;

  // Encoded segment by segment, never the whole path at once -- encoding
  // the "/" separators too would stop the route from matching at all. A
  // name containing "#", "?" or "%" would otherwise cut the request path
  // short or be misread as a query string.
  const encodedPath = path.split("/").map(encodeURIComponent).join("/");
  const res = await fetch(`/preview/${encodedPath}`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: body.toString(),
  }).finally(() => {
    button.disabled = false;
    button.textContent = originalLabel;
  });
  if (!res.ok) return;
  const template = document.createElement("template");
  template.innerHTML = (await res.text()).trim();
  const fresh = template.content.firstElementChild;
  if (fresh) panel.replaceWith(fresh);
}

// One delegated listener for both controls -- "Preview subtitles" always
// starts at 0; "Try another frame" reads the currently shown frame's own
// timestamp off its sibling <img>, one panel up from wherever inside it
// the click landed.
document.addEventListener("click", (event) => {
  const renderButton = event.target.closest("[data-preview-render]");
  const anotherButton = event.target.closest("[data-preview-another]");
  const button = renderButton || anotherButton;
  if (!button) return;
  const form = button.closest("form");
  if (!form) return;

  let after = "0";
  if (anotherButton) {
    const panel = button.closest("[data-preview-panel]");
    const frame = panel && panel.querySelector("[data-frame-seconds]");
    after = frame ? frame.getAttribute("data-frame-seconds") : "0";
  }

  _requestPreview(button, form, after);
});

// The preview gate: disabled with a
// visible reason while the subtitle choice is "none", enabled the moment
// a real track is chosen -- embedded, external or manual -- with no page
// reload. Reads the same radio group `_previewFormValues` already reads
// at click time; this just keeps the button's own state in sync as the
// operator changes their mind before ever clicking it.
function _updatePreviewGate(form) {
  const button = form.querySelector("[data-preview-render]");
  if (!button) return;
  const checked = form.querySelector('[name="subtitle_choice"]:checked');
  const hasChoice = Boolean(checked && checked.value && checked.value !== "none");
  button.disabled = !hasChoice;
  button.setAttribute("aria-disabled", String(!hasChoice));
  const reason = form.querySelector("[data-preview-disabled-reason]");
  if (reason) reason.hidden = hasChoice;
}

document.addEventListener("change", (event) => {
  const radio = event.target.closest('[name="subtitle_choice"]');
  if (!radio) return;
  const form = radio.closest("form");
  if (form) _updatePreviewGate(form);
});

document.querySelectorAll(".add-form").forEach((form) => _updatePreviewGate(form));

// The folder screen's already-added row carries two checkboxes -- the
// grid's own include box and the "move into this series" box beside the
// explanation -- and the save only acts when both are ticked. Unticking
// the include box therefore has to visibly take the move box out of play,
// or the operator is left looking at a ticked box that no longer does
// anything. Disabled is also how the browser stops submitting it, so the
// two agree without the server having to guess.
function _updateMoveGate(include) {
  const row = include.closest(".folder-file-row");
  if (!row) return;
  const move = row.querySelector("[data-row-move]");
  if (!move) return;
  move.disabled = !include.checked;
}

document.addEventListener("change", (event) => {
  const include = event.target.closest("[data-row-include]");
  if (!include) return;
  _updateMoveGate(include);
});

document.querySelectorAll("[data-row-include]").forEach(_updateMoveGate);

// The manual audio/subtitle path field: its own hidden radio
// carries no static value in the template at all (grep's own check that
// the manual entry is no longer a track-shaped option) -- this listener
// gives it one only once the operator actually types into the field, so
// leaving it untouched never sends a stray choice.
//
// Subtitle's own manual grammar is unchanged
// (orchestrator.media.add.parse_subtitle_choice still joins
// subtitle_manual_path onto the source's own folder server-side): the
// static `data-manual-static-choice="manual"` attribute on that one field
// is all this listener needs to supply. Audio has no such server-side
// branch (parse_audio_choice's own grammar is embedded/external only), so
// its manual field is joined onto the source's own folder right here,
// the same plain string-concatenation shape the server performs for
// subtitles, before being submitted as an ordinary `external:` choice.
document.addEventListener("input", (event) => {
  const input = event.target.closest("[data-manual-path-input]");
  if (!input) return;
  const radio = document.getElementById(input.getAttribute("data-manual-choice-radio"));
  if (!radio) return;

  if (!input.value) {
    radio.checked = false;
  } else {
    const staticValue = input.getAttribute("data-manual-static-choice");
    if (staticValue) {
      radio.value = staticValue;
    } else {
      const sourceRelPath = input.getAttribute("data-manual-source-path") || "";
      const dir = sourceRelPath.split("/").slice(0, -1).join("/");
      radio.value = `external:${dir ? `${dir}/${input.value}` : input.value}`;
    }
    radio.checked = true;
  }

  const form = input.closest("form");
  if (form) {
      _updatePreviewGate(form);
      updateSingleAudioMode(form, true);
    }
});

// The sidecar/audio picker: opens a server-rendered candidate
// list into the static, initially-empty `.picker-panel` beside the
// manual field it belongs to -- the fragment route reuses the exact
// search the form itself already ran, never a second scan. Picking a row
// fills the manual field (so the operator sees what was chosen) and sets
// the hidden radio directly to the matching `external:` value -- already
// share-relative, since every candidate this route lists came from the
// walker's own containment check, so no further joining is needed here.
document.addEventListener("click", (event) => {
  const openButton = event.target.closest("[data-picker-open]");
  if (openButton) {
    const container = openButton.closest(".manual-path-field");
    const panel = container && container.querySelector("[data-picker-panel]");
    if (!panel) return;
    const kind = openButton.getAttribute("data-picker-kind");
    const source = openButton.getAttribute("data-picker-source") || "";
    const encodedSource = source.split("/").map(encodeURIComponent).join("/");
    fetch(`/sidecar-picker/${encodedSource}?kind=${encodeURIComponent(kind)}`)
      .then((res) => (res.ok ? res.text() : ""))
      .then((html) => {
        panel.innerHTML = html.trim();
      });
    return;
  }

  const chooseButton = event.target.closest("[data-picker-choose]");
  if (chooseButton) {
    const panel = chooseButton.closest("[data-picker-panel]");
    if (!panel) return;
    const input = document.getElementById(panel.getAttribute("data-picker-target-input"));
    const radio = document.getElementById(panel.getAttribute("data-picker-target-radio"));
    const value = chooseButton.getAttribute("data-picker-value");
    if (input) input.value = value;
    if (radio) {
      radio.value = `external:${value}`;
      radio.checked = true;
    }
    panel.innerHTML = "";
    const form = panel.closest("form");
    if (form) {
      _updatePreviewGate(form);
      updateSingleAudioMode(form, true);
    }
  }
});
