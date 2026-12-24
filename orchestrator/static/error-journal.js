(() => {
  const badge = document.querySelector("[data-journal-count]");
  const status = document.querySelector("[data-journal-count-status]");
  if (!badge || !status) return;

  function showUnread(count) {
    if (!Number.isSafeInteger(count) || count < 0) throw new Error("Invalid unread count");
    badge.textContent = String(count);
    badge.hidden = count === 0;
    status.textContent = status.dataset.label.replace("{count}", String(count));
  }

  async function request(url, method = "GET") {
    const response = await fetch(url, {
      method,
      credentials: "same-origin",
      redirect: "error",
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("Journal request failed");
    return response.json();
  }

  const journal = document.querySelector("[data-error-journal]");
  if (!journal) {
    void request("/error-journal/unread").then(({ unread }) => showUnread(unread)).catch(() => {});
    return;
  }
  const newGroup = journal.querySelector('[data-journal-group="new"]');
  const readGroup = journal.querySelector('[data-journal-group="read"]');
  const unreadEntries = newGroup.querySelector("[data-journal-entries]");
  const readEntries = readGroup.querySelector("[data-journal-entries]");
  const pending = new WeakSet();
  let queue = Promise.resolve();

  async function markRead(entry) {
    const action = entry.querySelector("[data-journal-mark-read]");
    const feedback = entry.querySelector("[data-journal-feedback]");
    feedback.textContent = "";
    try {
      const { unread } = await request(
        `/error-journal/${encodeURIComponent(entry.dataset.journalEntry)}/read`, "POST",
      );
      showUnread(unread);
      const active = document.activeElement;
      const focus = active === action ? entry.querySelector("[data-error-toggle]")
        : entry.contains(active) ? active : null;
      action.hidden = true;
      entry.querySelector("[data-journal-new]").hidden = true;
      const before = Array.from(readEntries.children).find(
        (other) => entry.dataset.journalSort > other.dataset.journalSort,
      );
      readEntries.insertBefore(entry, before || null);
      readGroup.hidden = false;
      newGroup.hidden = !unreadEntries.children.length;
      focus?.focus({ preventScroll: true });
    } catch (error) {
      feedback.textContent = feedback.dataset.failedLabel;
    } finally {
      pending.delete(entry);
    }
  }

  // The shared report handler is registered first and updates the
  // disclosure state before this listener checks it.
  document.addEventListener("click", (event) => {
    if (!journal.contains(event.target)) return;
    const action = event.target.closest("[data-journal-mark-read]");
    const toggle = event.target.closest("[data-error-toggle]");
    if (!action && !toggle) return;
    const entry = event.target.closest("[data-journal-entry]");
    if (!entry || !unreadEntries.contains(entry) || pending.has(entry)) return;
    if (toggle && toggle.getAttribute("aria-expanded") !== "true") return;
    pending.add(entry);
    queue = queue.then(() => markRead(entry));
  });
})();
