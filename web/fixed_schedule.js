// Fixed Schedule: one Monday-Saturday timetable per centre that repeats every week (Dec 2026).
// Loaded after app.js; uses its helpers ($, $$, api, toast, escapeHtml, icon, pageHeading, formatClock,
// formatDate, parseLocalDate, offShiftLabel, doctorGrid, makeSearchableSelect, errorState, state).
// The server checks every change; nothing is saved until staff press Save.
(() => {
  const root = $("#view-fixed");
  if (!root) return;
  const view = { data: null, location: "", start: "", day: 0, tab: "timetable", request: 0, issueType: "", issueTherapist: "", issueDay: "", issueChild: "" };
  // Issue filters, most important first. The codes come from services/fixed_schedule.py.
  const ISSUE_TYPES = [
    ["Inactive child", ["CHILD_INACTIVE", "CHILD_NOT_FOUND"]],
    ["Inactive therapist", ["THERAPIST_INACTIVE", "THERAPIST_NOT_FOUND"]],
    ["Double booking", ["THERAPIST_BOOKED", "CHILD_BOOKED"]],
    ["Therapist at another centre", ["THERAPIST_OTHER_CENTRE"]],
    ["Centre meeting", ["CENTRE_MEETING"]],
    ["No active plan", ["NO_ACTIVE_PLAN"]],
    ["Therapy not in the plan", ["THERAPY_NOT_IN_PLAN"]],
    ["Different therapist from the plan", ["THERAPIST_MISMATCH"]],
    ["Different centre from the plan", ["CENTRE_MISMATCH"]],
    ["Two centres on one day", ["TWO_CENTRES"]],
    ["Outside therapist’s shift", ["OUTSIDE_SHIFT"]],
    ["School-going therapist", ["THERAPIST_SCHOOL_GOING"]],
  ];
  const issueType = (issue) => ISSUE_TYPES.find(([, codes]) => codes.includes(issue.code))?.[0] || "Other";
  let dragging = null;

  const shortDate = (value) => formatDate(parseLocalDate(value), { day: "numeric", month: "short", year: "numeric" });
  const dayName = (weekday) => view.data.days.find((day) => day.weekday === weekday)?.name || "";
  const entryById = (id) => view.data.entries.find((entry) => String(entry.id) === String(id));
  const optionList = (items, selected) => items.map((item) =>
    `<option value="${escapeHtml(item.id)}" ${String(item.id) === String(selected) ? "selected" : ""}>${escapeHtml(item.name)}</option>`).join("");

  async function load() {
    const request = ++view.request;
    if (!view.data) root.innerHTML = '<div class="loading-state"><span class="spinner"></span>Loading the fixed schedule…</div>';
    const query = new URLSearchParams();
    if (view.location) query.set("location", view.location);
    if (view.start) query.set("start", view.start);
    try {
      const data = await api(`/api/fixed-schedule?${query}`);
      if (request !== view.request || state.activeView !== "fixed") return;
      view.data = data;
      view.location = String(data.locationId ?? "");
      view.start = data.startDate;
      render();
    } catch (error) {
      if (request !== view.request) return;
      if (!view.data) { root.innerHTML = errorState(error.message); return; }
      view.start = view.data.startDate;
      render();
      toast("Couldn’t load that timetable", error.message, "error");
    }
  }

  function selectTab(name, focus = false) {
    view.tab = name;
    for (const tab of $$("[data-fixed-tab]", root)) {
      const selected = tab.dataset.fixedTab === name;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      $(`#${tab.getAttribute("aria-controls")}`, root).hidden = !selected;
      if (selected && focus) tab.focus();
    }
  }

  function render() {
    const data = view.data;
    const centre = data.locations.length ? `<div class="shift-centre-picker meetings-centre"><label for="fixedCentre">Centre</label>
      <select id="fixedCentre">${optionList(data.locations, data.locationId)}</select></div>` : "";
    root.innerHTML = pageHeading("", "Fixed Schedule", centre);
    $("h1", root).id = "fixedTitle";
    if (!data.locations.length) {
      root.insertAdjacentHTML("beforeend", '<p class="panel panel-body">No active centres are available.</p>');
      return;
    }
    const issues = data.issues.length;
    root.insertAdjacentHTML("beforeend", `
      <div class="fixed-navigation">
        <div role="tablist" aria-label="Fixed Schedule">
          <button type="button" role="tab" id="fixedTimetableTab" data-fixed-tab="timetable" aria-controls="fixedTimetable">Timetable</button>
          <button type="button" role="tab" id="fixedIssuesTab" data-fixed-tab="issues" aria-controls="fixedIssues">Issues <span>${issues}</span></button>
        </div>
        <label class="fixed-start">Timetable from<input type="date" id="fixedStart" value="${data.startDate}" min="${data.earliestStart}"></label>
      </div>
      <section id="fixedTimetable" role="tabpanel" aria-labelledby="fixedTimetableTab">
      <div class="fixed-note"><div><strong>Daily use: ${data.inUse ? "On" : "Off"}</strong><span>${data.inUse
        ? (data.inUseFrom ? "Effective from " + data.inUseFrom + ". " : "") + "At 2 AM, the next day’s visits are copied from this timetable. For a change to one day only, use the Schedule calendar."
        : "The planner creates daily visits. This timetable won’t create visits or messages until you turn it on."}</span><span>Changes here repeat every week.</span></div>
        <button type="button" class="${data.inUse ? "secondary-button" : "primary-button"}" id="fixedSwitch">Turn ${data.inUse ? "off" : "on"}</button></div>
      <div class="schedule-toolbar">
        <div class="perspective-switcher fixed-days" role="group" aria-label="Choose day">${data.days.map((day) =>
          `<button type="button" data-fixed-day="${day.weekday}" class="${day.weekday === view.day ? "active" : ""}" aria-pressed="${day.weekday === view.day}">${escapeHtml(day.name)}</button>`).join("")}</div>
      </div>
      <div class="calendar-summary" id="fixedSummary"></div>
      <div class="calendar-surface fixed-surface" id="fixedSurface"></div>
      </section>
      ${issuesPanel()}`);
    selectTab(view.tab);
    const tabs = $$("[data-fixed-tab]", root);
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => selectTab(tab.dataset.fixedTab));
      tab.addEventListener("keydown", (event) => {
        const next = { ArrowLeft: (index + tabs.length - 1) % tabs.length,
          ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1 }[event.key];
        if (next === undefined) return;
        event.preventDefault();
        selectTab(tabs[next].dataset.fixedTab, true);
      });
    });
    renderDay();
    $("#fixedCentre", root).addEventListener("change", (event) => { view.location = event.target.value; clearIssueFilters(); load(); });
    $("#fixedStart", root).addEventListener("change", (event) => {
      if (!event.target.value) { event.target.value = view.start; return; }
      view.start = event.target.value;
      load();
    });
    $$("[data-fixed-day]", root).forEach((button) => button.addEventListener("click", () => showDay(Number(button.dataset.fixedDay))));
    $("#fixedSwitch", root).addEventListener("click", openSwitch);
    renderIssues();
    [["issueTherapist", "change"], ["issueDay", "change"], ["issueChild", "input"]].forEach(([name, type]) =>
      $(`#${name}`, root)?.addEventListener(type, (event) => { view[name] = event.target.value; renderIssues(); }));
    $("#fixedIssues", root).addEventListener("click", (event) => {
      if (event.target.closest("[data-clear-issues]")) {
        clearIssueFilters();
        ["issueTherapist", "issueDay", "issueChild"].forEach((name) => { $(`#${name}`, root).value = ""; });
        renderIssues();
        $("#issueTherapist", root).focus();
        return;
      }
      const filter = event.target.closest("[data-issue-type]");
      if (filter) {
        view.issueType = filter.dataset.issueType;
        renderIssues();
        $$("[data-issue-type]", root).find((button) => button.dataset.issueType === view.issueType)?.focus();
        return;
      }
      const button = event.target.closest("[data-issue-entry]");
      if (!button) return;
      const entry = entryById(button.dataset.issueEntry);
      selectTab("timetable");
      showDay(entry.weekday);
      const card = $(`[data-fixed-entry="${entry.id}"]`, root);
      card?.scrollIntoView({ block: "center", inline: "center" });
      card?.focus({ preventScroll: true });
    });
  }

  function showDay(weekday) {
    view.day = weekday;
    $$("[data-fixed-day]", root).forEach((button) => {
      const active = Number(button.dataset.fixedDay) === weekday;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    renderDay();
  }

  function card(entry) {
    const blocked = entry.problems.some((problem) => problem.level === "block");
    const label = blocked ? "Can’t be used" : "Needs review";
    const mark = entry.problems.length ? `<span class="fixed-mark" title="${escapeHtml(entry.problems.map((p) => p.message).join(" "))}">${icon("alert")}<span class="visually-hidden">${label}</span></span>` : "";
    return `<button type="button" draggable="true" class="appointment-card fixed-card${blocked ? " is-blocked" : entry.problems.length ? " has-warning" : ""}" data-fixed-entry="${entry.id}">
      <strong>${escapeHtml(entry.patientName)}</strong><small>${escapeHtml(entry.patientCode)} · ${escapeHtml(entry.therapy)}</small>
      ${entry.endDate ? `<small>Until ${escapeHtml(shortDate(entry.endDate))}</small>` : ""}${mark}</button>`;
  }

  function renderDay() {
    const data = view.data;
    const surface = $("#fixedSurface", root);
    const entries = data.entries.filter((entry) => entry.weekday === view.day);
    const upcoming = data.upcoming.filter((entry) => entry.weekday === view.day);
    const date = data.days.find((day) => day.weekday === view.day)?.date;
    $("#fixedSummary", root).innerHTML = `<span><strong>${entries.length}</strong> session${entries.length === 1 ? "" : "s"} every ${escapeHtml(dayName(view.day))} from ${escapeHtml(shortDate(date))}</span>`;
    if (!data.therapists.length) {
      surface.innerHTML = `<div class="empty-state"><span class="empty-state-icon">${icon("team")}</span><h3>No active clinicians at this centre</h3><p>Add or reactivate clinicians to start this timetable.</p></div>`;
      return;
    }
    const doctors = data.therapists;
    const meetings = data.meetings.filter((item) => item.weekday === view.day);
    const header = (doctor) => `<div class="doctor-header${doctor.active ? "" : " is-inactive"}" title="${escapeHtml(`${doctor.name} · ${doctor.department}`)}"><span class="doctor-header-name">${escapeHtml(doctor.name)}</span><span class="doctor-header-department">${escapeHtml(doctor.active ? doctor.department : "Inactive")}</span></div>`;
    const cell = (doctor, session) => {
      const here = entries.filter((entry) => entry.slot === session.id && entry.therapistId === doctor.id);
      if (here.length) return `<div class="doctor-cell">${here.map(card).join("")}</div>`;
      if (meetings.some((item) => item.start < session.end && session.start < item.end)) return '<div class="doctor-cell meeting-slot">Meeting</div>';
      if (!doctor.active) return '<div class="doctor-cell off-shift">Inactive</div>';
      const later = upcoming.find((entry) => entry.slot === session.id && entry.therapistId === doctor.id);
      const works = doctor.sessions.includes(session.id);
      const dayOff = !doctor.workDays.includes(view.day);
      const text = later ? `${later.patientName} from ${shortDate(later.startDate)}` : !works ? offShiftLabel(doctor, session) : dayOff ? "Day off" : "";
      return `<div class="doctor-cell fixed-empty${works && !dayOff ? "" : " off-shift"}" data-fixed-slot="${session.id}" data-fixed-doctor="${doctor.id}" tabindex="0" role="button"
        aria-label="Add a child with ${escapeHtml(doctor.name)} on ${escapeHtml(dayName(view.day))} at ${escapeHtml(formatClock(session.start))}">${text ? `<span>${escapeHtml(text)}</span>` : ""}</div>`;
    };
    surface.innerHTML = doctorGrid(doctors, data.sessions, header, cell);
    bindDay(surface);
  }

  function bindDay(surface) {
    $$("[data-fixed-entry]", surface).forEach((element) => {
      const entry = entryById(element.dataset.fixedEntry);
      element.addEventListener("click", () => openEntry(entry));
      element.addEventListener("dragstart", (event) => {
        dragging = entry;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", String(entry.id));
      });
      element.addEventListener("dragend", () => {
        dragging = null;
        $$(".is-drop-target", surface).forEach((cell) => cell.classList.remove("is-drop-target"));
      });
    });
    const target = (cell) => ({ weekday: view.day, slot: Number(cell.dataset.fixedSlot), therapistId: Number(cell.dataset.fixedDoctor) });
    $$("[data-fixed-slot]", surface).forEach((cell) => {
      const add = () => openEditor("add", null, target(cell));
      cell.addEventListener("click", add);
      cell.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); add(); }
      });
    });
    // A card can be dropped on any clinician's session; a taken one says who is there.
    $$(".doctor-cell", surface).forEach((cell) => {
      const inner = $("[data-fixed-entry]", cell);
      if (!inner && !cell.dataset.fixedSlot) return;
      cell.addEventListener("dragover", (event) => {
        if (!dragging) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        cell.classList.add("is-drop-target");
      });
      cell.addEventListener("dragleave", () => cell.classList.remove("is-drop-target"));
      cell.addEventListener("drop", (event) => {
        event.preventDefault();
        cell.classList.remove("is-drop-target");
        const entry = dragging;
        dragging = null;
        const there = inner && entryById(inner.dataset.fixedEntry);
        if (!entry || there?.id === entry.id) return;
        openEditor("move", entry, there ? { weekday: view.day, slot: there.slot, therapistId: there.therapistId } : target(cell));
      });
    });
  }

  function clearIssueFilters() {
    Object.assign(view, { issueType: "", issueTherapist: "", issueDay: "", issueChild: "" });
  }

  function issuesPanel() {
    const { issues, days } = view.data;
    const therapists = [...new Set(issues.map((issue) => issue.therapist))].sort((a, b) => a.localeCompare(b));
    const issueDays = new Set(issues.map((issue) => String(issue.weekday)));
    // A choice with no issues left (fixed since) goes back to showing everything.
    if (!therapists.includes(view.issueTherapist)) view.issueTherapist = "";
    if (!issueDays.has(view.issueDay)) view.issueDay = "";
    if (!issues.length) clearIssueFilters();
    const fields = issues.length ? `<div class="fixed-issue-fields">
        <label>Therapist<select id="issueTherapist"><option value="">All therapists</option>${optionList(therapists.map((name) => ({ id: name, name })), view.issueTherapist)}</select></label>
        <label>Day<select id="issueDay"><option value="">All days</option>${optionList(days.filter((day) => issueDays.has(String(day.weekday))).map((day) => ({ id: day.weekday, name: day.name })), view.issueDay)}</select></label>
        <label>Child<input id="issueChild" type="search" placeholder="Name or ID" autocomplete="off" value="${escapeHtml(view.issueChild)}"></label></div>` : "";
    return `<section class="panel fixed-issues" id="fixedIssues" role="tabpanel" aria-labelledby="fixedIssuesTab" tabindex="0">
      <div class="panel-header"><div><h2>Weekly review</h2><p>Monday to Saturday · From ${shortDate(view.data.startDate)}</p></div></div>
      ${fields}<div id="fixedIssueList"></div></section>`;
  }

  function renderIssues() {
    const { issues } = view.data;
    const list = $("#fixedIssueList", root);
    if (!issues.length) {
      list.innerHTML = '<p class="panel-body meeting-empty">No issues found across all six days.</p>';
      return;
    }
    const query = searchKey(view.issueChild);
    const matching = issues.filter((issue) => (!view.issueTherapist || issue.therapist === view.issueTherapist)
      && (!view.issueDay || String(issue.weekday) === view.issueDay)
      && (!query || searchKey(`${issue.child} ${entryById(issue.entryId)?.patientCode || ""}`).includes(query)));
    const existing = new Set(issues.map(issueType));
    if (!existing.has(view.issueType)) view.issueType = "";  // The last issue of that type is resolved.
    // Counts follow the therapist, day and child chosen above them.
    const types = [...ISSUE_TYPES.map(([name]) => name), "Other"].filter((name) => existing.has(name));
    const count = (type) => matching.filter((issue) => issueType(issue) === type).length;
    const filter = (type, label, total) => `<button type="button" data-issue-type="${escapeHtml(type)}" aria-pressed="${view.issueType === type}">${escapeHtml(label)} <span>${total}</span></button>`;
    const shown = matching.filter((issue) => !view.issueType || issueType(issue) === view.issueType);
    const rows = shown.map((issue) => {
      const where = `${dayName(issue.weekday)} · ${formatClock(issue.time)} · ${issue.therapist}`;
      return `<li class="${issue.level === "block" ? "is-blocked" : ""}"><div><strong>${escapeHtml(issue.child)}</strong><span>${escapeHtml(where)}</span><span>${escapeHtml(issue.message)}</span></div>
        <button type="button" class="secondary-button compact-button" data-issue-entry="${issue.entryId}" aria-label="Show ${escapeHtml(issue.child)}, ${escapeHtml(where)}">Show</button></li>`;
    }).join("");
    const filtered = view.issueType || view.issueTherapist || view.issueDay || query;
    list.innerHTML = `<div class="fixed-issue-filters" role="group" aria-label="Filter issues by type">${filter("", "All", matching.length)}${types.map((type) => filter(type, type, count(type))).join("")}</div>
      <p class="fixed-issue-count" role="status">Showing ${shown.length} of ${issues.length}${filtered ? ' <button type="button" data-clear-issues>Clear filters</button>' : ""}</p>
      ${rows ? `<ul class="meeting-list">${rows}</ul>` : '<p class="panel-body meeting-empty">No issues match these filters.</p>'}`;
  }

  // ------------------------------------------------------------------ dialogs
  function dialogShell(title) {
    const dialog = document.createElement("dialog");
    dialog.className = "visit-move-dialog fixed-dialog";
    dialog.setAttribute("aria-label", title);
    dialog.innerHTML = `<div class="visit-move-head"><h3>${escapeHtml(title)}</h3><button type="button" class="icon-button" data-close aria-label="Close">×</button></div><div class="visit-move-body"></div>`;
    document.body.append(dialog);
    $("[data-close]", dialog).addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => dialog.remove());
    dialog.showModal();
    return { dialog, body: $(".visit-move-body", dialog) };
  }

  function openSwitch() {
    const { data } = view;
    const on = !data.inUse;
    const centre = data.locations.find((item) => item.id === data.locationId).name;
    const dayText = (value) => formatDate(parseLocalDate(value), { weekday: "short", day: "numeric", month: "short" });
    const first = dayText(data.nextDays[0].date);
    const empty = data.nextDays.filter((day) => !day.slots && !day.holiday);
    const blocked = on && data.nextDays.every((day) => !day.slots);
    const { dialog, body } = dialogShell(on ? "Turn on the Fixed Schedule?" : "Turn off the Fixed Schedule?");
    body.innerHTML = `<p><strong>${escapeHtml(centre)}</strong></p>
      <p>${on ? `From ${escapeHtml(first)}, daily visits are copied from this timetable instead of being planned.` : `From ${escapeHtml(first)}, the planner makes this centre’s daily visits again. The timetable is kept.`} Visits already on the calendar don’t change.</p>
      ${on ? `<table class="fixed-next-days"><thead><tr><th>Day</th><th>Slots</th></tr></thead><tbody>${data.nextDays.map((day) => `<tr class="${day.slots || day.holiday ? "" : "is-empty"}"><td>${escapeHtml(dayText(day.date))}</td><td>${day.holiday ? `Holiday: ${escapeHtml(day.holiday)}` : day.slots || "None"}</td></tr>`).join("")}</tbody></table>` : ""}
      ${blocked ? '<ul class="fixed-problems"><li class="is-blocked"><span>This timetable has no slots in the coming week. Fill it in before turning it on.</span></li></ul>'
        : on && empty.length ? `<ul class="fixed-problems"><li>${icon("alert")}<span>No visits will be made on ${escapeHtml(empty.map((day) => dayText(day.date)).join(", "))}, because the timetable is empty on ${empty.length === 1 ? "that day" : "those days"}.</span></li></ul>` : ""}
      <p class="move-error" data-error role="alert" hidden></p>
      <div class="move-actions"><button type="button" class="secondary-button" data-no>Cancel</button><button type="button" class="primary-button" data-yes ${blocked ? "disabled" : ""}>Turn ${on ? "on" : "off"}</button></div>`;
    $("[data-no]", body).addEventListener("click", () => dialog.close());
    $("[data-yes]", body).addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        await api("/api/fixed-schedule/switch", { method: "POST", body: JSON.stringify({ locationId: data.locationId, on }) });
        dialog.close();
        toast(on ? "Fixed Schedule is on" : "Fixed Schedule is off", `${centre}, from ${first}`);
        await load();
      } catch (error) {
        const note = $("[data-error]", body);
        note.textContent = error.message;
        note.hidden = false;
        button.disabled = false;
      }
    });
  }

  function problemList(problems) {
    return problems.map((problem) => `<li class="${problem.level === "block" ? "is-blocked" : ""}">${icon("alert")}<span>${escapeHtml(problem.message)}</span></li>`).join("");
  }

  function openEntry(entry) {
    const { dialog, body } = dialogShell(entry.patientName);
    body.innerHTML = `<p>${escapeHtml(entry.therapy)} with <strong>${escapeHtml(entry.therapist)}</strong><br>Every ${escapeHtml(dayName(entry.weekday))} at ${escapeHtml(formatClock(entry.time))}, from ${escapeHtml(shortDate(entry.startDate))}${entry.endDate ? ` until ${escapeHtml(shortDate(entry.endDate))}` : ""}</p>
      ${entry.problems.length ? `<ul class="fixed-problems">${problemList(entry.problems)}</ul>` : ""}
      <button type="button" class="secondary-button fixed-suggest" data-suggest>${icon("sparkles")}Suggest slots for other therapies</button>
      <div class="move-actions"><button type="button" class="secondary-button" data-act="remove">Remove</button><button type="button" class="secondary-button" data-act="replace">Replace child</button><button type="button" class="primary-button" data-act="move">Move</button></div>`;
    $("[data-suggest]", body).addEventListener("click", () => { dialog.close(); openSuggestions(entry.id); });
    $$("[data-act]", body).forEach((button) => button.addEventListener("click", () => {
      dialog.close();
      openEditor(button.dataset.act, entry, entry);
    }));
  }

  function openEditor(action, entry, target) {
    const data = view.data;
    const titles = { add: "Add a child", move: `Move ${entry?.patientName}`, replace: `Replace ${entry?.patientName}`, remove: `Remove ${entry?.patientName}` };
    const { dialog, body } = dialogShell(titles[action]);
    const doctor = data.therapists.find((item) => item.id === target.therapistId);
    const time = data.sessions.find((item) => item.id === target.slot)?.start;
    const place = `${escapeHtml(dayName(target.weekday))} at ${escapeHtml(formatClock(time))} with ${escapeHtml(doctor?.name || "")}`;
    const picksChild = action === "add" || action === "replace";
    const doctors = data.therapists.filter((item) => item.active || item.id === target.therapistId);
    body.innerHTML = `<form class="fixed-form">
      ${action === "move" ? `<div class="fixed-fields">
        <label>Day<select name="weekday">${optionList(data.days.map((day) => ({ id: day.weekday, name: day.name })), target.weekday)}</select></label>
        <label>Time<select name="slot">${optionList(data.sessions.map((item) => ({ id: item.id, name: formatClock(item.start) })), target.slot)}</select></label>
        <label>Clinician<select name="therapistId">${optionList(doctors, target.therapistId)}</select></label></div>`
      : `<p>${place}</p>`}
      ${picksChild ? `<label class="fixed-child">Child<select id="fixedChild" aria-label="Child"><option value=""></option>${optionList(data.patients.map((item) => ({ id: item.id, name: `${item.name} · ${item.code}` })), "")}</select></label>` : ""}
      <label data-therapy hidden>Therapy<select name="departmentId"></select></label>
      <p class="move-note" data-when aria-live="polite"></p>
      <ul class="fixed-problems" data-problems aria-live="polite"></ul>
      <p class="move-error" data-error role="alert" hidden></p>
      <div class="move-actions"><button type="button" class="secondary-button" data-no>Cancel</button><button type="submit" class="primary-button" disabled>Save</button></div>
    </form>`;
    const form = $("form", body);
    const submit = $('button[type="submit"]', form);
    const child = $("#fixedChild", form);
    const therapy = $('[name="departmentId"]', form);
    const errorNote = $("[data-error]", form);
    let turn = 0;
    let chosenTherapy = null;

    const request = () => {
      const change = { action, locationId: data.locationId, startDate: data.startDate };
      if (entry) change.entryId = entry.id;
      if (action === "add") Object.assign(change, { weekday: target.weekday, slot: target.slot, therapistId: target.therapistId });
      if (action === "move") ["weekday", "slot", "therapistId"].forEach((name) => { change[name] = Number($(`[name="${name}"]`, form).value); });
      if (picksChild) change.patientId = Number(child.value);
      if (chosenTherapy) change.departmentId = chosenTherapy;
      return change;
    };
    const showError = (message) => { errorNote.textContent = message; errorNote.hidden = !message; };
    const check = async () => {
      const mine = ++turn;
      submit.disabled = true;
      showError("");
      if (picksChild && !child.value) return;
      try {
        const result = await api("/api/fixed-schedule/check", { method: "POST", body: JSON.stringify(request()) });
        if (mine !== turn) return;
        const day = (result.to || result.from).day;
        $("[data-when]", form).textContent = action === "remove"
          ? `The ${day} ${result.from.time} slot is free from ${shortDate(result.firstDate)}. Earlier weeks stay as they are.`
          : `Every ${day} from ${shortDate(result.firstDate)}.`;
        $("[data-problems]", form).innerHTML = problemList(result.problems);
        $("[data-therapy]", form).hidden = result.therapies.length < 2;
        therapy.innerHTML = optionList(result.therapies, result.therapies.find((item) => item.selected)?.id);
        submit.textContent = action === "remove" ? "Remove" : result.problems.length && !result.blocked ? "Save with warning" : "Save";
        submit.disabled = result.blocked;
      } catch (error) {
        if (mine !== turn) return;
        $("[data-when]", form).textContent = "";
        $("[data-problems]", form).innerHTML = "";
        showError(error.message);
      }
    };
    $("[data-no]", form).addEventListener("click", () => dialog.close());
    child?.addEventListener("change", () => { chosenTherapy = null; check(); });
    therapy.addEventListener("change", () => { chosenTherapy = Number(therapy.value); check(); });
    $$('[name="weekday"], [name="slot"], [name="therapistId"]', form).forEach((select) => select.addEventListener("change", check));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submit.disabled) return;
      submit.disabled = true;
      const change = request();
      try {
        const saved = await api("/api/fixed-schedule/change", { method: "POST", body: JSON.stringify(change) });
        dialog.close();
        const done = { add: "Added", move: "Moved", replace: "Replaced", remove: "Removed" }[action];
        const spot = saved.to || saved.from;
        toast(done, `${spot.child} · ${spot.day} ${spot.time}, from ${shortDate(saved.firstDate)}`);
        if (saved.to) view.day = saved.to.weekday;
        await load();
        // Offer places for the child's other therapies straight away (free slots, back to back).
        if (action === "add" || action === "replace") openSuggestions(saved.entryId, { afterAdd: true });
      } catch (error) {
        showError(error.message);
        submit.disabled = false;
      }
    });
    if (picksChild) {
      makeSearchableSelect(child, "Search by name or code");
      $(".searchable-select-input", form).focus();
    } else {
      check();
    }
  }

  // ------------------------------------------------------------------ suggestions
  async function openSuggestions(entryId, { afterAdd = false } = {}) {
    const change = { locationId: view.data.locationId, startDate: view.data.startDate, entryId };
    const post = (path, extra = {}) => api(`/api/fixed-schedule/${path}`, { method: "POST", body: JSON.stringify({ ...change, ...extra }) });
    const { dialog, body } = dialogShell("Suggested slots");
    dialog.classList.add("fixed-suggestions");
    const close = (text = "Close") => `<div class="move-actions"><button type="button" class="secondary-button" data-no>${text}</button></div>`;
    const bindClose = () => $("[data-no]", body)?.addEventListener("click", () => dialog.close());
    body.innerHTML = '<div class="loading-state"><span class="spinner"></span>Looking for free slots…</div>';
    let found;
    try {
      found = await post("suggestions");
    } catch (error) {
      body.innerHTML = `<p class="move-error" role="alert">${escapeHtml(error.message)}</p>${close()}`;
      bindClose();
      return;
    }
    if (!dialog.open) return;
    if (!found.needs.length) {
      // Nothing left to place: after an add, do not interrupt staff with an empty window.
      if (afterAdd) { dialog.close(); return; }
      body.innerHTML = `<p>${escapeHtml(found.child)} already has all the weekly sessions in the plan.</p>${close()}`;
      bindClose();
      return;
    }
    const names = found.needs.map((need) => need.therapy);
    body.innerHTML = `<p><strong>${escapeHtml(found.child)}</strong> also needs ${escapeHtml(names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names[0])}.</p>
      <section aria-labelledby="fixedTogether"><h4 id="fixedTogether">Back to back on ${escapeHtml(found.day)}</h4><div data-together aria-live="polite"></div></section>
      <section aria-labelledby="fixedFree"><h4 id="fixedFree">Free slots, nobody else moves</h4>${found.needs.some((need) => need.slots.some((slot) => slot.besideVisit)) ? `<p class="move-note">Green times are directly beside the ${escapeHtml(found.day)} visit.</p>` : ""}${found.needs.map(needBlock).join("")}
        <button type="button" class="primary-button" data-save-free disabled>Save chosen slots</button></section>
      <p class="move-error" data-error role="alert" hidden></p>${close(afterAdd ? "Do this later" : "Close")}`;
    bindClose();
    const together = $("[data-together]", body);
    const errorNote = $("[data-error]", body);
    let saving = false;

    const accept = async (adds, moves = []) => {
      if (saving) return;
      saving = true;
      errorNote.hidden = true;
      $$("button", body).forEach((button) => { button.disabled = true; });
      try {
        const saved = await post("accept", { adds, moves });
        dialog.close();
        toast("Saved", `${saved.child}: ${saved.added} more session${saved.added === 1 ? "" : "s"} every week.${saved.moved.length ? ` Tell the famil${saved.moved.length === 1 ? "y" : "ies"} of ${saved.moved.join(", ")} about the new time.` : ""}`);
        await load();
      } catch (error) {
        errorNote.textContent = error.message;
        errorNote.hidden = false;
        $$("button", body).forEach((button) => { button.disabled = false; });
        syncChosen();
      } finally {
        saving = false;
      }
    };
    const showTogether = (options, note) => {
      together.innerHTML = options.length ? options.map(togetherCard).join("") : `<p class="move-note">${escapeHtml(note)}</p>`;
      $$("[data-use]", together).forEach((button) => {
        button.disabled = saving;
        button.addEventListener("click", () => {
          const option = options[Number(button.dataset.use)];
          accept(option.adds, option.moves);
        });
      });
    };
    const chosen = () => $$('[data-pick][aria-pressed="true"]', body);
    const syncChosen = () => {
      $("[data-save-free]", body).disabled = !chosen().length;
      // Once a therapy has all its sessions, its other times wait until one is unpicked.
      $$("[data-need]", body).forEach((block) => {
        const full = $$('[aria-pressed="true"]', block).length >= Number(block.dataset.need);
        const days = $$('[aria-pressed="true"]', block).map((button) => button.dataset.day);
        // One session of a therapy a day, and no more than the plan still needs.
        $$("[data-pick]", block).forEach((button) => {
          button.disabled = button.getAttribute("aria-pressed") !== "true" && (full || days.includes(button.dataset.day));
        });
      });
    };
    $$("[data-pick]", body).forEach((button) => button.addEventListener("click", () => {
      button.setAttribute("aria-pressed", String(button.getAttribute("aria-pressed") !== "true"));
      syncChosen();
    }));
    $("[data-save-free]", body).addEventListener("click", () => accept(chosen().map((button) => {
      const [need, slot] = button.dataset.pick.split(":").map(Number);
      const { departmentId, therapistId, weekday, slot: time } = found.needs[need].slots[slot];
      return { departmentId, therapistId, weekday, slot: time };
    })));

    if (found.together || !found.canPlan) {
      showTogether(found.together ? [found.together] : [], found.note);
      return;
    }
    together.innerHTML = '<div class="fixed-thinking"><span class="spinner"></span>Other children would need to move. Looking for the smallest change… You can use a free slot below without waiting.</div>';
    try {
      const planned = await post("together");
      if (dialog.open) showTogether(planned.options, planned.note);
    } catch (error) {
      if (dialog.open) showTogether([], error.message);
    }
  }

  function needBlock(need, index) {
    const several = need.therapists.length > 1;
    const days = [...new Set(need.slots.map((slot) => slot.day))];
    const rows = days.map((day) => `<div class="fixed-free-day"><span>${escapeHtml(day)}</span><div>${need.slots.map((slot, at) => slot.day !== day ? "" :
      `<button type="button" data-pick="${index}:${at}" data-day="${slot.weekday}" aria-pressed="false" class="${slot.besideVisit ? "is-beside" : ""}" title="${escapeHtml(slot.therapist)}${slot.besideVisit ? " · directly beside this visit" : ""}" aria-label="${escapeHtml(`${need.therapy}, ${day} ${formatClock(slot.time)}, ${slot.therapist}`)}">${escapeHtml(formatClock(slot.time))}${several ? ` · ${escapeHtml(slot.therapist)}` : ""}</button>`).join("")}</div></div>`).join("");
    const away = need.unavailable.length ? `${need.unavailable.join(", ")} has no sessions at this centre.` : "";
    return `<div class="fixed-need" data-need="${need.remaining}"><p><strong>${escapeHtml(need.therapy)}</strong> with ${escapeHtml(need.therapists.join(" or "))} · ${need.remaining} more a week</p>
      ${rows || `<p class="move-note">No free slot. ${escapeHtml(away || "Every session is taken.")}</p>`}</div>`;
  }

  function togetherCard(option, index) {
    const visit = option.visit.map((item) => `<li${item.new ? ' class="is-new"' : ""}><strong>${escapeHtml(formatClock(item.time))}</strong> ${escapeHtml(item.therapy)} · ${escapeHtml(item.therapist)}</li>`).join("");
    const moves = option.families.map((family) => `<div class="move-family"><strong>${escapeHtml(family.child)}</strong> <small>${escapeHtml(family.code)}</small><ul>${family.sessions.map((item) =>
      `<li>${escapeHtml(item.therapy)} · ${escapeHtml(item.therapist)} · <s>${escapeHtml(formatClock(item.from))}</s> → <strong>${escapeHtml(formatClock(item.to))}</strong></li>`).join("")}</ul></div>`).join("");
    const count = option.families.length;
    return `<div class="fixed-option"><p><strong>${count ? `${count} other ${count === 1 ? "child moves" : "children move"}` : "Nobody else moves"}</strong>${option.planner === "ai" ? ' <span class="move-tag">Suggested by AI</span>' : ""}</p>
      <ol>${visit}</ol>${moves}
      ${option.planner === "ai" && option.reason ? `<p class="move-note">${escapeHtml(option.reason)}</p>` : ""}
      ${option.leftOut.length ? `<p class="move-note">Not included on this day: ${escapeHtml(option.leftOut.join(", "))}.</p>` : ""}
      ${count ? `<p class="move-warning">The new time${count === 1 ? "" : "s"} repeat${count === 1 ? "s" : ""} every week. Tell ${count === 1 ? "this family" : "these families"}.</p>` : ""}
      <button type="button" class="primary-button" data-use="${index}">Use this</button></div>`;
  }

  window.fixedSchedule = { load };
})();
