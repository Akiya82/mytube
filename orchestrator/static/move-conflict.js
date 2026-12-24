document.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-select-number]");
  const conflict = button?.closest("[data-move-conflict]");
  if (!conflict || !button.form) return;

  const input = document.getElementById(conflict.dataset.moveConflict);
  if (input?.form !== button.form || input.readOnly || input.disabled) return;

  input.value = button.dataset.selectNumber;
  input.removeAttribute("aria-invalid");
  input.removeAttribute("aria-describedby");
  input.focus();
  conflict.setAttribute("data-resolved", "");
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
});
