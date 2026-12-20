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
