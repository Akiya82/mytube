// Hand-written browser behaviour -- no HTMX, no client framework.
// Delegated listeners so elements added by a server-rendered fragment swap
// work without re-binding anything.
//
// Copy-to-clipboard: reads the address from data-copy-text on the clicked
// element, writes it to the clipboard, swaps the button label to the
// "copied" text for two seconds.
//
// navigator.clipboard exists only in a secure context, and the interface
// is reached over the operator's own TLS from here on -- but a secure
// context is not guaranteed regardless (a self-signed cert an operator's
// browser has not trusted yet, for one), so the fallback stays: it costs
// nothing, and reading .writeText off an undefined clipboard throws, so
// this screen's headline control would do nothing at all with no message
// if it were removed. Two fallbacks behind it: a hidden
// textarea with the legacy copy command, then a prompt holding the address
// so the operator can at least select it by hand.
function copyTextToClipboard(text) {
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
  if (!copied) window.prompt("", text);
  return copied;
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy-text]");
  if (!button) return;

  const text = button.getAttribute("data-copy-text");
  const doneLabel = button.getAttribute("data-copy-done-label") || button.textContent;
  const originalLabel = button.textContent;

  const written = navigator.clipboard
    ? navigator.clipboard.writeText(text).then(
        () => true,
        () => copyTextToClipboard(text)
      )
    : Promise.resolve(copyTextToClipboard(text));

  written.then((ok) => {
    if (!ok) return;
    button.textContent = doneLabel;
    setTimeout(() => {
      button.textContent = originalLabel;
    }, 2000);
  });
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
  const scope = el.closest("[data-episode-id]");
  const id = scope ? scope.getAttribute("data-episode-id") : "";
  return `${id}::${el.getAttribute("data-control") || el.getAttribute("name") || el.className}`;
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
  for (const el of freshRow.querySelectorAll("[data-episode-id], [data-episode-id] *")) {
    if (_controlKey(el) === key) return el.focus();
  }
}

// Preparing-row poll: every 4 seconds, fetch a row's own fragment
// address and replace only that row's element -- never the page, so
// scroll position and focus elsewhere survive. Stops once the returned
// row is no longer "preparing". The address comes off the row's own
// data-row-url attribute rather than being built from a title id here --
// a video row and a playlist row have two different address shapes, and
// the row itself is the only thing that knows which one it is.
function pollLibraryRow(row) {
  const url = row.getAttribute("data-row-url");
  fetch(url)
    .then((res) => {
      // Fact: a dead session met the gate, fetch followed its 302 to
      // /login, and res.ok is true for a login page, not a row -- reload
      // and stop, touching neither this row nor the poll timer.
      if (res.redirected) return window.location.reload();
      // Fact: a plain 404, or a 200 with an empty body -- the row was
      // dismissed or purged elsewhere.
      if (!res.ok) return row.remove();
      return res.text().then((html) => {
        const template = document.createElement("template");
        template.innerHTML = html.trim();
        const fresh = template.content.firstElementChild;
        if (!fresh) return row.remove();
        const focusKey = _syncEpisodeState(row, fresh);
        row.replaceWith(fresh);
        _restoreFocus(fresh, focusKey);
        if (fresh.getAttribute("data-row-status") === "preparing") {
          setTimeout(() => pollLibraryRow(fresh), 4000);
        }
      });
    })
    // One dropped request must not silently end the poll -- the row would
    // sit on "Working..." until a manual reload.
    .catch(() => setTimeout(() => pollLibraryRow(row), 4000));
}

document
  .querySelectorAll('.library-row[data-row-status="preparing"]')
  .forEach((row) => setTimeout(() => pollLibraryRow(row), 4000));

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

function updateSingleAudioMode(form, trackChanged = false) {
  const group = form.querySelector("[data-audio-mode]");
  const track = form.querySelector('input[name="audio_choice"]:checked');
  if (!group || !track || form.hasAttribute("data-folder-audio")) return;
  const copy = group.querySelector('input[value="copy"]');
  const mode = group.querySelector('input[name="audio_mode"]:checked');
  const reason = track.dataset.validatedValue === undefined || track.dataset.validatedValue === track.value
    ? track.dataset.copyReason ?? track.dataset.unprobedCopyReason ?? ""
    : track.dataset.unprobedCopyReason;
  if (reason && copy.checked) copy.checked = false;
  copy.disabled = Boolean(reason);
  group.querySelector("[data-audio-copy-reason]").textContent = reason || "";
  if (trackChanged && !group.dataset.explicitChoice && mode !== copy) {
    group.querySelector('input[value="aac"]').checked = true;
  }
}

document.addEventListener("change", (event) => {
  const form = event.target.closest("form.add-form");
  if (!form) return;
  if (event.target.name === "audio_mode") {
    event.target.closest("[data-audio-mode]").dataset.explicitChoice = "true";
  } else if (event.target.name === "audio_choice") {
    updateSingleAudioMode(form, true);
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.target.id !== "audio-manual-path") return;
  const form = event.target.form;
  if (!form) return;
  const validate = form.querySelector('button[name="validate_audio"]');
  if (!validate) return;
  event.preventDefault();
  form.requestSubmit(validate);
});

function updateFolderAudioCopy(form) {
  const selected = form.querySelector('input[name="audio_choice"]:checked')?.value || "";
  const reasons = new Set();
  for (const row of form.querySelectorAll("[data-folder-audio-row]")) {
    if (!row.querySelector("[data-row-include]")?.checked) continue;
    const fallback = row.querySelector('input[name^="audio_fallback_"]:checked')?.value;
    const options = [...row.querySelectorAll("[data-folder-copy-choice]")];
    const resolved = fallback
      ? options.find((opt) => opt.dataset.folderCopyChoice === "fallback:" + fallback)
      : options.find((opt) => opt.dataset.folderCopyChoice === selected);
    if (resolved?.dataset.folderCopyReason) reasons.add(resolved.dataset.folderCopyReason);
  }
  const copy = form.querySelector('input[name="audio_mode"][value="copy"]');
  if (reasons.size && copy.checked) copy.checked = false;
  copy.disabled = Boolean(reasons.size);
  form.querySelector("[data-audio-copy-reason]").textContent = [...reasons].join(" ");
}

document.addEventListener("change", (event) => {
  const form = event.target.closest("[data-folder-audio]");
  if (form) updateFolderAudioCopy(form);
});
