// Drag-to-move, smart options and History (decided 25 Nov 2026).
// Loaded after app.js; uses its helpers ($, $$, api, toast, escapeHtml, state, loadSchedule, isoDate,
// showReplacementCandidates). Nothing changes until staff press Apply.
(() => {
  const MOVABLE = ["PROPOSED", "PENDING_CONFIRMATION", "CONFIRMED"];
  let dragging = null;

  function dialogShell(title) {
    const dialog = document.createElement("dialog");
    dialog.className = "visit-move-dialog";
    dialog.innerHTML = `<div class="visit-move-head"><h3>${escapeHtml(title)}</h3><button type="button" class="icon-button" data-close aria-label="Close">×</button></div><div class="visit-move-body"></div>`;
    document.body.append(dialog);
    $("[data-close]", dialog).addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
    return { dialog, body: $(".visit-move-body", dialog) };
  }

  function childVisits(item) {
    return state.schedule.appointments
      .filter((a) => !a.preview && a.patientId === item.patientId && a.date === item.date && MOVABLE.includes(a.status)
        && (item.bundle ? a.bundle === item.bundle : a.id === item.id))
      .sort((a, b) => a.time.localeCompare(b.time));
  }

  function sessionLine(s) {
    const moved = s.from !== s.to;
    return `<li>${escapeHtml(s.therapy)} · ${escapeHtml(s.doctor)} · ${moved ? `<s>${escapeHtml(s.from)}</s> → <strong>${escapeHtml(s.to)}</strong>` : escapeHtml(s.to)}</li>`;
  }

  function familyBlock(change, restoring = false) {
    const tags = [restoring ? '<span class="move-tag is-other">Moves back</span>'
      : change.requester ? '<span class="move-tag">Asked to move</span>' : '<span class="move-tag is-other">Also moves</span>',
      change.saidYes && !change.requester ? '<span class="move-tag is-warning">Said Yes · call the family</span>' : ""].join("");
    return `<div class="move-family"><div><strong>${escapeHtml(change.patientName || change.patientCode)}</strong> <small>${escapeHtml(change.patientCode)}</small> ${tags}</div><ul>${change.sessions.map(sessionLine).join("")}</ul></div>`;
  }

  function messagingChoice(autoOffer) {
    // No choice to make (decided 27 Nov 2026: "just click and apply"): Apply confirms the new
    // times; before 11 AM for tomorrow the 11 AM WhatsApp carries them instead.
    return autoOffer
      ? (manualDailyWhatsApp
        ? '<p class="move-note">The new times will be included when staff send tomorrow’s WhatsApp batch.</p>'
        : '<p class="move-note">Before 11 AM for tomorrow: the 11 AM WhatsApp will carry the new times.</p>')
      : "";
  }

  function picked(root) {
    return $('input[name="messaging"]:checked', root)?.value || "confirm";
  }

  async function confirmMove(item, slot) {
    const label = state.schedule.slotLabels?.[slot]?.split("–")[0] || "";
    const visits = childVisits(item);
    const { dialog, body } = dialogShell("Move this visit?");
    body.innerHTML = `<p>Move <strong>${escapeHtml(item.patientName)}</strong> (${visits.map((v) => `${escapeHtml(v.therapy)} ${escapeHtml(v.time.split("–")[0])}`).join(" + ")}) to <strong>${escapeHtml(label)}</strong>?</p>
      <p class="move-note">We’ll look for a time that keeps their therapies together. Nothing changes until you apply an option.</p>
      <div class="move-actions"><button type="button" class="secondary-button" data-no>Cancel</button><button type="button" class="primary-button" data-yes>Yes, find the best way</button></div>`;
    $("[data-no]", body).addEventListener("click", () => dialog.close());
    $("[data-yes]", body).addEventListener("click", () => findOptions(dialog, body, item, slot));
  }

  async function findOptions(dialog, body, item, slot) {
    $(".visit-move-head h3", dialog).textContent = "Finding the best way…";
    body.innerHTML = '<div class="loading-state"><span class="spinner"></span>The AI is planning…</div>';
    let result;
    try {
      result = await api("/api/schedule/move/options", { method: "POST", body: JSON.stringify({ appointmentId: item.id, slot }) });
    } catch (error) {
      $(".visit-move-head h3", dialog).textContent = "Can't move this visit";
      body.innerHTML = `<p class="move-error">${escapeHtml(error.message)}</p><div class="move-actions"><button type="button" class="primary-button" data-close-2>Close</button></div>`;
      $("[data-close-2]", body).addEventListener("click", () => dialog.close());
      return;
    }
    showOptions(dialog, body, result);
  }

  function showOptions(dialog, body, result) {
    $(".visit-move-head h3", dialog).textContent = `Move ${result.child.patientName || result.child.patientCode} to ${result.requested}`;
    const ai = result.ai || {};
    const intro = result.planner === "ai"
      ? `<p class="move-ai-summary"><strong>Planned by AI</strong>${ai.summary ? `: ${escapeHtml(ai.summary)}` : ""}</p>`
      : ai.note ? `<p class="move-note">${escapeHtml(ai.note)}</p>` : "";
    if (!result.options.length) {
      body.innerHTML = `${intro}<p class="move-error">No way was found that keeps every rule${result.blocked.length ? ` (${escapeHtml(result.blocked.join("; "))})` : ""}. Try another time.</p><div class="move-actions"><button type="button" class="primary-button" data-close-2>Close</button></div>`;
      $("[data-close-2]", body).addEventListener("click", () => dialog.close());
      return;
    }
    // Exact requested time first (the main choice); nearby times below as "Other suggestions".
    const impossible = result.requestedPossible === false
      ? `<p class="move-note">No way was found at ${escapeHtml(result.requested)} that keeps every rule. These are the nearest times that work:</p>` : "";
    const heading = (option, index) => option.group === "other" && index > 0
      && result.options[index - 1].group !== "other"
      ? '<p class="move-section-heading">Other suggestions: nearby times that move fewer families</p>' : "";
    body.innerHTML = `${intro}${impossible}<form class="move-options">${result.options.map((option, index) => `
        ${heading(option, index)}
        <label class="move-option${option.recommended ? " is-recommended" : ""}">
          <input type="radio" name="option" value="${escapeHtml(option.id)}" ${index === 0 ? "checked" : ""}>
          <div class="move-option-main">
            <div class="move-option-title">${option.recommended ? '<span class="move-tag is-best">Recommended</span>' : ""}${option.aiPick ? '<span class="move-tag">AI\'s pick</span>' : ""}<strong>${escapeHtml(option.title)}</strong></div>
            <p>${escapeHtml(option.aiReason || option.reason || "")}</p>
            ${option.changes.map((change) => familyBlock(change)).join("")}
            ${(option.warnings || []).map((w) => `<p class="move-warning">⚠ ${escapeHtml(w)}</p>`).join("")}
          </div>
        </label>`).join("")}
        ${messagingChoice(result.autoOffer)}
        <p class="move-error" hidden></p>
        <div class="move-actions"><button type="button" class="secondary-button" data-no>Cancel</button><button type="submit" class="primary-button">Apply</button></div>
      </form>`;
    const form = $("form", body);
    const button = $('button[type="submit"]', form);
    const selectedOption = () => result.options.find((option) =>
      option.id === $('input[name="option"]:checked', form).value);
    const updateApplyLabel = () => {
      button.textContent = selectedOption().split ? "Apply split visit" : "Apply";
    };
    $("[data-no]", form).addEventListener("click", () => dialog.close());
    $$('input[name="option"]', form).forEach((radio) => radio.addEventListener("change", updateApplyLabel));
    updateApplyLabel();
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      button.disabled = true;
      button.textContent = "Applying…";
      try {
        const applied = await api("/api/schedule/move/apply", { method: "POST", body: JSON.stringify({
          token: result.token, optionId: selectedOption().id, messaging: picked(form) }) });
        showDone(dialog, body, applied);
        loadSchedule();
      } catch (error) {
        const note = $(".move-error", form);
        note.textContent = error.message;
        note.hidden = false;
        button.disabled = false;
        updateApplyLabel();
      }
    });
  }

  function showDone(dialog, body, applied) {
    $(".visit-move-head h3", dialog).textContent = "Moved";
    const call = applied.families.filter((f) => !f.requester);
    // Kept short (27 Nov 2026): no tick, no "every rule still holds", no "call the family" lines.
    // A WhatsApp note shows only when a message will actually go (e.g. the 11 AM offer).
    body.innerHTML = `<p>Saved.</p>
      <ul class="move-done">${applied.families.map((f) => `<li><strong>${escapeHtml(f.patientName)}</strong> ${escapeHtml(f.from)} → ${escapeHtml(f.to)}${!f.requester && f.saidYes ? ' <span class="move-tag is-warning">had said Yes</span>' : ""}${!f.callFamily && f.whatsapp ? `<br><small class="move-note">💬 ${escapeHtml(f.whatsapp)}</small>` : ""}</li>`).join("")}</ul>
      ${call.length ? `<p class="move-note">${call.length} other famil${call.length === 1 ? "y" : "ies"} moved.</p>` : ""}
      ${applied.openings?.length ? `<p class="move-note">${applied.openings.length} session${applied.openings.length === 1 ? " is" : "s are"} now free (${applied.openings.map((o) => escapeHtml(o.time)).join(", ")}).</p>` : ""}
      <div class="move-actions"><button type="button" class="secondary-button" data-undo>Undo</button>${applied.openings?.length ? '<button type="button" class="secondary-button" data-fill>Fill a free session</button>' : ""}<button type="button" class="primary-button" data-close-2>Done</button></div>`;
    $("[data-close-2]", body).addEventListener("click", () => dialog.close());
    $("[data-undo]", body).addEventListener("click", () => { dialog.close(); historyAction("undo", applied.version.date, applied.version.id); });
    $("[data-fill]", body)?.addEventListener("click", () => {
      dialog.close();
      const o = applied.openings[0];
      showReplacementCandidates([{ emptySlot: { date: o.date, slot: o.slot, therapistId: o.therapistId, departmentId: o.departmentId, locationId: o.locationId },
        preselectedPatientId: null, date: o.date, time: state.schedule.slotLabels[o.slot], candidates: [] }]);
    });
  }

  // ------------------------------------------------------------------ History, Undo, Reset
  async function openHistory(day) {
    const { dialog, body } = dialogShell("History");
    body.innerHTML = '<div class="loading-state"><span class="spinner"></span>Loading versions…</div>';
    let data;
    try {
      data = await api(`/api/schedule/history?date=${day}`);
    } catch (error) {
      body.innerHTML = `<p class="move-error">${escapeHtml(error.message)}</p>`;
      return;
    }
    const atInitialPlan = data.versions.some((v) => v.id === data.planVersionId && v.isCurrent);
    body.innerHTML = `${data.versions.length ? "" : '<p class="move-note">No saved versions for this day yet. The scheduler\'s plan is saved here when the day is planned.</p>'}
      <div class="move-actions history-top">
        <button type="button" class="secondary-button" data-undo ${data.canUndo ? "" : "disabled"} title="${escapeHtml(data.undoLabel || "")}">Undo last change${data.undoLabel ? `: ${escapeHtml(data.undoLabel)}` : ""}</button>
        <button type="button" class="secondary-button reset-plan-button" data-reset ${data.planVersionId && !atInitialPlan ? "" : "disabled"}>Reset to initial plan</button>
      </div>
      <ol class="history-list">${data.versions.map((v) => `<li><div><strong>${escapeHtml(v.title)}</strong>${v.isCurrent ? ' <span class="move-tag is-best">Now</span>' : ""}<br><small>${escapeHtml(new Date(v.at).toLocaleString("en-IN"))} · ${escapeHtml(v.actor)} · ${v.visits} visits</small><p>${escapeHtml(v.label)}</p></div>${v.isCurrent ? "" : `<button type="button" class="secondary-button" data-restore="${v.id}">Restore</button>`}</li>`).join("")}</ol>`;
    $("[data-undo]", body).addEventListener("click", () => { dialog.close(); historyAction("undo", day, data.undoVersionId); });
    $("[data-reset]", body).addEventListener("click", () => { dialog.close(); historyAction("reset", day); });
    $$("[data-restore]", body).forEach((button) => button.addEventListener("click", () => {
      dialog.close(); historyAction("restore", day, Number(button.dataset.restore));
    }));
  }

  async function historyAction(action, day, versionId = null) {
    const titles = { undo: "Undo last change?", reset: "Reset to the initial plan?", restore: "Restore this version?" };
    const { dialog, body } = dialogShell(titles[action]);
    body.innerHTML = '<div class="loading-state"><span class="spinner"></span>Checking what would change…</div>';
    let preview;
    try {
      preview = await api("/api/schedule/history/preview", { method: "POST", body: JSON.stringify({ date: day, action, versionId }) });
    } catch (error) {
      body.innerHTML = `<p class="move-error">${escapeHtml(error.message)}</p>`;
      return;
    }
    const notes = [preview.kept ? `${preview.kept} visit(s) added since, already started, or with another doctor stay as they are.` : "",
      preview.cancelledSince ? `${preview.cancelledSince} visit(s) cancelled since stay cancelled.` : ""].filter(Boolean);
    const target = action === "undo" ? `their times before “${preview.label}” (only the visits that change moved)`
      : action === "reset" ? "the initial plan" : `the version “${preview.label}”`;
    // Reset asks plainly first (decided 27 Nov 2026: "are you sure you wanna proceed, yes or cancel").
    const warning = action === "reset"
      ? '<p class="move-warning">⚠ This will put the whole day back to the initial plan. Every change made since then will be undone. Are you sure you want to proceed?</p>' : "";
    const yes = action === "reset" ? "Yes, reset" : "Confirm";
    // Reset shows only the question (27 Nov 2026: "no need to show all"); Undo/Restore list the visits.
    const details = action === "reset" ? "" : `<p>${preview.visits} visit(s) go back to <strong>${escapeHtml(target)}</strong>:</p>
        ${preview.families.map((change) => familyBlock(change, true)).join("")}
        ${notes.map((n) => `<p class="move-note">${escapeHtml(n)}</p>`).join("")}`;
    body.innerHTML = preview.possible ? `${warning}${details}
        <form>${action === "reset" ? "" : messagingChoice(preview.autoOffer)}<p class="move-error" hidden></p>
        <div class="move-actions"><button type="button" class="secondary-button" data-no>Cancel</button><button type="submit" class="primary-button">${yes}</button></div></form>`
      : `<p class="move-error">${escapeHtml(preview.problems.length ? `Not possible: ${preview.problems.join("; ")}.` : "The calendar already matches that version.")}</p>${notes.map((n) => `<p class="move-note">${escapeHtml(n)}</p>`).join("")}<div class="move-actions"><button type="button" class="primary-button" data-no>Close</button></div>`;
    $("[data-no]", body).addEventListener("click", () => dialog.close());
    $("form", body)?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const button = $('button[type="submit"]', form);
      button.disabled = true;
      try {
        const done = await api("/api/schedule/history/apply", { method: "POST", body: JSON.stringify({
          date: day, action, versionId: preview.versionId, messaging: picked(form) }) });
        dialog.close();
        toast("Calendar restored", `${done.families.length} famil${done.families.length === 1 ? "y" : "ies"} put back. Let moved families know.`);
        loadSchedule();
      } catch (error) {
        const note = $(".move-error", form);
        note.textContent = error.message;
        note.hidden = false;
        button.disabled = false;
      }
    });
  }

  // ------------------------------------------------------------------ calendar wiring
  function bind(root, day) {
    // Times run across the top: the whole time column lights up while a visit is over it.
    let over = null;
    const highlight = (slot) => {
      if (slot === over) return;
      over = slot;
      $$("[data-col-slot]", root).forEach((cell) => cell.classList.toggle("is-drop-column", cell.dataset.colSlot === slot));
    };
    $$("[data-appointment-id]", root).forEach((card) => {
      const item = state.schedule.appointments.find((a) => String(a.id) === card.dataset.appointmentId);
      if (!item || item.preview || !MOVABLE.includes(item.status)) return;
      card.draggable = true;
      card.title = "Drag to another time to move this visit";
      card.addEventListener("dragstart", (event) => {
        dragging = item;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", String(item.id));
        root.classList.add("is-drag-active");
      });
      card.addEventListener("dragend", () => {
        dragging = null;
        root.classList.remove("is-drag-active");
        highlight(null);
      });
    });
    $$("[data-col-slot]", root).forEach((cell) => {
      cell.addEventListener("dragover", (event) => {
        if (!dragging) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        highlight(cell.dataset.colSlot);
      });
      cell.addEventListener("dragleave", (event) => {
        if (!event.relatedTarget?.closest?.("[data-col-slot]")) highlight(null);
      });
      cell.addEventListener("drop", (event) => {
        event.preventDefault();
        highlight(null);
        const item = dragging;
        dragging = null;
        const slot = Number(cell.dataset.colSlot);
        if (item && slot !== item.slot) confirmMove(item, slot);
      });
    });
    const actions = $(".schedule-heading .heading-actions");
    if (actions && !$("#scheduleHistoryButton", actions)) {
      actions.insertAdjacentHTML("afterbegin", '<button class="secondary-button" id="scheduleHistoryButton" type="button">History</button>');
      $("#scheduleHistoryButton", actions).addEventListener("click", () => openHistory(isoDate(state.currentDate)));
    }
  }

  window.visitMove = { bind, openHistory };
})();
