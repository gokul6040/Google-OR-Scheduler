const state = {
  activeView: "schedule",
  perspective: "therapist",
  currentDate: new Date(),
  overview: null,
  schedule: null,
  filters: { therapist: "", patient: "", department: "", location: "", status: "", search: "" },
  patients: [],
  patientPage: 1,
  patientQuery: "",
  patientStatusFilter: "all",
  patientCentreFilter: "",
  latestPreview: null,
  showPreview: false,
  assistantSessionId: null,
  assistantMemoryContext: null,
  operationsTab: "assistant",
  shiftView: "",
  shiftLocation: "",
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const icon = (name) => `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;

function newRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, (byte, index) => `${[4, 6, 8, 10].includes(index) ? "-" : ""}${byte.toString(16).padStart(2, "0")}`).join("");
}

function assistantMemorySessionId() {
  if (state.assistantSessionId) return state.assistantSessionId;
  try {
    const stored = sessionStorage.getItem("therapySchedulerAssistantSession");
    const identifier = stored || (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);
    sessionStorage.setItem("therapySchedulerAssistantSession", identifier);
    state.assistantSessionId = identifier;
    return identifier;
  } catch (_) {
    state.assistantSessionId = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
    return state.assistantSessionId;
  }
}

function rememberedAssistantSessionId() {
  if (state.assistantSessionId) return state.assistantSessionId;
  try { return sessionStorage.getItem("therapySchedulerAssistantSession"); } catch (_) { return null; }
}

function assistantMemoryContext() {
  if (state.assistantMemoryContext) return state.assistantMemoryContext;
  try {
    const stored = sessionStorage.getItem("therapySchedulerAssistantMemory");
    state.assistantMemoryContext = stored ? JSON.parse(stored) : null;
  } catch (_) { state.assistantMemoryContext = null; }
  return state.assistantMemoryContext;
}

function saveAssistantMemoryContext(context) {
  state.assistantMemoryContext = context || null;
  try {
    if (context) sessionStorage.setItem("therapySchedulerAssistantMemory", JSON.stringify(context));
    else sessionStorage.removeItem("therapySchedulerAssistantMemory");
  } catch (_) { /* Browser storage is optional. */ }
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function parseLocalDate(value) {
  const [year, month, day] = value.split("-").map(Number);
  return new Date(year, month - 1, day, 12, 0, 0);
}

// Search text: lower case with any run of spaces as one, so "AL AMEEN" finds a Zoho name stored as "AL  AMEEN".
function searchKey(value) {
  return String(value ?? "").toLowerCase().replace(/\s+/g, " ").trim();
}

function isoDate(value) {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, "0");
  const day = String(value.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function addDays(value, days) {
  const result = new Date(value);
  result.setDate(result.getDate() + days);
  return result;
}

function startOfWeek(value) {
  const result = new Date(value);
  const weekday = result.getDay();
  result.setDate(result.getDate() - (weekday === 0 ? 6 : weekday - 1));
  return result;
}

function sameDate(a, b) {
  return isoDate(a) === isoDate(b);
}

function formatDate(value, options = {}) {
  return new Intl.DateTimeFormat("en-IN", options).format(value);
}

function formatStatus(status) {
  return String(status || "").toLowerCase().replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function initials(name) {
  return String(name || "EIC").split(/\s+/).filter(Boolean).slice(0, 2).map((word) => word[0]).join("").toUpperCase();
}

function therapyClass(name) {
  let hash = 0;
  for (const char of String(name || "")) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return `therapy-${hash % 5}`;
}

const testWorkspace = /^\/test(?:\/|$)/.test(location.pathname);
const mainWorkflowWorkspace = Boolean(window.therapyWorkspace) || /^\/workflow(?:\/|$)/.test(location.pathname);
const manualDailyWhatsApp = Boolean(window.therapyWorkspace?.manualDailyWhatsApp);
const workflowWorkspace = testWorkspace || mainWorkflowWorkspace;
const workflowPrefix = window.therapyWorkspace?.apiPrefix ?? (mainWorkflowWorkspace ? '/workflow' : '/test');
const savePreviewLabel = result => result.autoOfferOnSave
  ? (result.messagingPaused ? "Save & queue offers (messaging OFF)" : result.liveMessaging ? "Save & send WhatsApp offers" : "Save & queue preview offers")
  : "Save as proposed";

// The raw response (for file downloads); api() below reads it as JSON.
async function apiFetch(path, options = {}) {
  const response = await fetch(workflowWorkspace ? `${workflowPrefix}${path}` : path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
      ...(workflowWorkspace && !window.therapyWorkspace?.localNoAuth && window.therapyWorkspace?.requiresAccessKey !== false ? { Authorization: `Bearer ${sessionStorage.getItem(mainWorkflowWorkspace ? 'mainWorkflowAdminToken' : 'flowAdminToken') || ''}` } : {}),
    },
  });
  if (workflowWorkspace && response.status === 401) {
    document.dispatchEvent(new Event("test-workspace-login"));
  }
  return response;
}

async function api(path, options = {}) {
  const response = await apiFetch(path, options);
  let payload = {};
  try { payload = await response.json(); } catch { /* response guard */ }
  if (!response.ok) {
    const error = new Error(payload.error || "Something went wrong. Please try again.");
    error.status = response.status;
    error.details = payload;
    throw error;
  }
  return payload;
}

function closeSearchableSelect(picker) {
  if (!picker) return;
  const select = $("select", picker);
  const input = $("input", picker);
  const selected = select.options[select.selectedIndex];
  input.value = select.value && selected ? selected.textContent.trim() : "";
  picker.classList.remove("is-open");
  input.setAttribute("aria-expanded", "false");
}

function closeSearchableSelects(except = null) {
  $$(".searchable-select.is-open").forEach((picker) => {
    if (picker !== except) closeSearchableSelect(picker);
  });
}

function makeSearchableSelect(select, placeholder) {
  if (!select) return;
  let picker = select.closest(".searchable-select");
  if (!picker) {
    picker = document.createElement("div");
    picker.className = "searchable-select";
    select.parentNode.insertBefore(picker, select);
    picker.append(select);
    select.classList.add("native-select-hidden");

    const input = document.createElement("input");
    input.type = "search";
    input.className = "searchable-select-input";
    input.autocomplete = "off";
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-controls", `${select.id}-options`);
    input.setAttribute("aria-label", select.getAttribute("aria-label") || placeholder);

    const options = document.createElement("div");
    options.className = "searchable-select-options";
    options.id = `${select.id}-options`;
    options.setAttribute("role", "listbox");
    picker.append(input, options);

    const renderOptions = (query = "") => {
      const normalized = searchKey(query);
      const matching = [...select.options]
        .map((option, index) => ({ option, index, label: option.textContent.trim() }))
        .filter((item) => !normalized || searchKey(item.label).includes(normalized))
        .slice(0, 60);
      options.innerHTML = matching.length
        ? matching.map((item) => `<button type="button" role="option" aria-selected="${item.option.value === select.value}" data-option-index="${item.index}">${escapeHtml(item.label)}</button>`).join("")
        : `<p class="searchable-select-empty">No matches found</p>`;
      $$('[data-option-index]', options).forEach((button) => button.addEventListener("mousedown", (event) => {
        event.preventDefault();
        select.selectedIndex = Number(button.dataset.optionIndex);
        select.dispatchEvent(new Event("change", { bubbles: true }));
        closeSearchableSelect(picker);
      }));
    };

    picker._renderOptions = renderOptions;
    input.addEventListener("focus", () => {
      closeSearchableSelects(picker);
      picker.classList.add("is-open");
      input.setAttribute("aria-expanded", "true");
      input.select();
      renderOptions("");
    });
    input.addEventListener("input", () => renderOptions(input.value));
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        input.blur();
        closeSearchableSelect(picker);
      }
      if (event.key === "Enter") {
        const first = $('[data-option-index]', options);
        if (!first) return;
        event.preventDefault();
        first.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      }
    });
    select.addEventListener("change", () => {
      if (!picker.classList.contains("is-open")) closeSearchableSelect(picker);
    });
  }
  picker.dataset.placeholder = placeholder;
  const input = $("input", picker);
  input.placeholder = placeholder;
  input.setAttribute("aria-label", select.getAttribute("aria-label") || placeholder);
  if (!picker.classList.contains("is-open")) closeSearchableSelect(picker);
  if (picker._renderOptions) picker._renderOptions("");
}

function toast(title, message, type = "success") {
  const item = document.createElement("div");
  item.className = `toast ${type}`;
  item.innerHTML = `
    <span>${icon(type === "error" ? "alert" : "check")}</span>
    <div><strong>${escapeHtml(title)}</strong><p>${escapeHtml(message)}</p></div>
    <button aria-label="Dismiss">${icon("close")}</button>`;
  $("button", item).addEventListener("click", () => item.remove());
  $("#toastRegion").append(item);
  window.setTimeout(() => item.remove(), 5200);
}

function pageHeading(eyebrow, title, action = "") {
  return `<div class="page-heading"><div>${eyebrow ? `<p class="eyebrow">${escapeHtml(eyebrow)}</p>` : ""}<h1>${escapeHtml(title)}</h1></div>${action ? `<div class="heading-actions">${action}</div>` : ""}</div>`;
}

function setView(view, options = {}) {
  if (view === "generator") view = "schedule";
  state.activeView = view;
  if (view === "operations") state.operationsTab = options.operationsTab || "assistant";
  $$(".view").forEach((item) => item.classList.toggle("active", item.id === `view-${view}`));
  $$(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.view === view));
  $("#sidebar").classList.remove("open");
  $("#mainContent").focus({ preventScroll: true });
  if (view === "fixed") window.fixedSchedule?.load();  // fixed_schedule.js
  if (view === "overview") loadOverviewView();
  if (view === "patients") loadPatientsView();
  if (view === "team") loadTeamView();
  if (view === "shifts") loadShiftsView();
  if (view === "meetings") loadMeetingsView();
  if (view === "holidays") loadHolidaysView();
  if (view === "operations") loadOperationsView();
  if (view === "generator") loadGeneratorView();
}

async function initialize() {
  bindShellEvents();
  try {
    state.overview = await api("/api/overview");
    state.currentDate = parseLocalDate(state.overview.today);
    const badge = $("#attentionBadge");
    badge.textContent = state.overview.needsAttention;
    badge.hidden = !state.overview.needsAttention;
    await loadSchedule();
    const requestedView = new URLSearchParams(location.search).get("view");
    if (["fixed", "overview", "patients", "team", "meetings", "holidays", "operations"].includes(requestedView)) {
      const tab = new URLSearchParams(location.search).get("tab");
      setView(requestedView, tab === "whatsapp" ? {operationsTab: tab} : {});
    }
  } catch (error) {
    $("#calendarSurface").innerHTML = errorState(error.message);
  }
}

function bindShellEvents() {
  $$("[data-view]").forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
  $$("[data-view-link]").forEach((button) => button.addEventListener("click", () => {
    setView(button.dataset.viewLink);
  }));
  $("#menuButton").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  $("#filterButton").addEventListener("click", () => openDrawer("filterDrawer"));
  $("#scheduleExport")?.addEventListener("click", (event) => exportSchedule(event.currentTarget));
  $$('[data-close-drawer]').forEach((button) => button.addEventListener("click", closeDrawers));
  $("#drawerBackdrop").addEventListener("click", closeDrawers);
  document.addEventListener("pointerdown", (event) => {
    $$(".searchable-select.is-open").forEach((picker) => {
      if (!picker.contains(event.target)) closeSearchableSelect(picker);
    });
  });
  // The calendar shows exactly one of two days: today (default) or tomorrow.
  $$('[data-calendar-day]').forEach((button) => button.addEventListener("click", async () => {
    state.currentDate = calendarDay(button.dataset.calendarDay);
    await loadSchedule();
  }));
  $("#applyFilters").addEventListener("click", (event) => { event.preventDefault(); readFilters(); closeDrawers(); renderSchedule(); });
  $("#clearFilters").addEventListener("click", (event) => { event.preventDefault(); clearFilters(); closeDrawers(); renderSchedule(); });
  $("#globalSearch").addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const query = event.currentTarget.value.trim();
    if (state.activeView === "schedule") {
      $("#scheduleSearch").value = query;
      readFilters();
      renderSchedule();
    } else {
      state.patientQuery = query;
      setView("patients");
    }
  });
  $("#hidePreview").addEventListener("click", async () => {
    state.showPreview = false;
    await loadSchedule();
  });
  document.addEventListener("keydown", async (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      $("#globalSearch").focus();
      return;
    }
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    if (event.key === "Escape" && !$(".patient-status-dialog[open]")) { closeSearchableSelects(); closeDrawers(); }
    if (state.activeView !== "schedule") return;
    const shortcut = event.key.toLowerCase();
    if (shortcut === "t") {
      state.currentDate = calendarDay("today");
      await loadSchedule();
    }
  });
}

function calendarDay(which) {
  const today = parseLocalDate(state.overview.today);
  return which === "tomorrow" ? addDays(today, 1) : today;
}

async function loadSchedule() {
  // Only today or tomorrow; anything else (e.g. an old preview date) falls back to today.
  if (!["today", "tomorrow"].some((which) => sameDate(calendarDay(which), state.currentDate))) {
    state.currentDate = calendarDay("today");
  }
  const showingTomorrow = sameDate(calendarDay("tomorrow"), state.currentDate);
  const dailyWhatsApp = $("#dailyWhatsApp");
  if (dailyWhatsApp) dailyWhatsApp.hidden = !(manualDailyWhatsApp && showingTomorrow);
  $$('[data-calendar-day]').forEach((button) => {
    const active = (button.dataset.calendarDay === "tomorrow") === showingTomorrow;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  const start = state.currentDate;
  const days = 1;
  $("#calendarSurface").innerHTML = `<div class="loading-state"><span class="spinner"></span>Loading the practice schedule…</div>`;
  try {
    state.schedule = await api(`/api/schedule?start=${isoDate(start)}&days=${days}`);
    if (state.showPreview && state.latestPreview) {
      const end = addDays(start, days - 1);
      const existing = new Set(state.schedule.appointments.map((item) => `${item.patientId}-${item.therapistId}-${item.date}-${item.slot}`));
      const previewAppointments = state.latestPreview.appointments
        .filter((item) => item.date >= isoDate(start) && item.date <= isoDate(end))
        .filter((item) => !existing.has(`${item.patientId}-${item.therapistId}-${item.date}-${item.slot}`))
        .map((item, index) => ({ ...item, id: `preview-${index}`, preview: true }));
      state.schedule.appointments.push(...previewAppointments);
    }
    populateFilterOptions();
    renderSchedule();
    if (workflowWorkspace) window.therapyWhatsapp.mountCalendar({
      root: $(".schedule-heading .heading-actions"), date: isoDate(state.currentDate), api,
      onChanged: refreshAfterWhatsapp,
      onOpen: () => setView("operations", {operationsTab:"whatsapp"}),
    });
  } catch (error) {
    $("#calendarSurface").innerHTML = errorState(error.message);
  }
}

function populateFilterOptions() {
  const selected = state.filters;
  $("#therapistFilter").innerHTML = `<option value="">All clinicians</option>${state.schedule.therapists.filter((item) => item.active).map((item) => `<option value="${item.id}">${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("")}`;
  $("#patientFilter").innerHTML = `<option value="">All patients</option>${state.schedule.patients.map((item) => `<option value="${item.id}">${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("")}`;
  $("#departmentFilter").innerHTML = `<option value="">All therapies</option>${state.schedule.departments.map((item) => `<option value="${item.id}">${escapeHtml(item.name)}</option>`).join("")}`;
  $("#locationFilter").innerHTML = `<option value="">All locations</option>${state.schedule.locations.map((item) => `<option value="${item.id}">${escapeHtml(item.name)}</option>`).join("")}`;
  $("#therapistFilter").value = selected.therapist;
  $("#patientFilter").value = selected.patient;
  $("#departmentFilter").value = selected.department;
  $("#locationFilter").value = selected.location;
  $("#statusFilter").value = selected.status;
  $("#scheduleSearch").value = selected.search;
  makeSearchableSelect($("#therapistFilter"), "Search clinicians");
  makeSearchableSelect($("#patientFilter"), "Search patients");
  makeSearchableSelect($("#departmentFilter"), "Search therapies");
  makeSearchableSelect($("#locationFilter"), "Search branches");
  populateShiftPicker();
}

// Calendar Shift picker: the default shift first, then the others, then All shifts.
// Shown only when some centre has more than one shift. It changes the view only.
function populateShiftPicker() {
  const picker = $("#shiftViewPicker"), select = $("#shiftViewSelect");
  if (!picker || !select) return;
  const options = state.schedule.shiftOptions || [];
  picker.hidden = options.length < 2;
  if (!options.includes(state.shiftView) && state.shiftView !== "all") state.shiftView = options[0] || "";
  select.innerHTML = options.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("")
    + (options.length > 1 ? '<option value="all">All shifts</option>' : "");
  select.value = state.shiftView;
  if (!select.dataset.bound) {
    select.dataset.bound = "1";
    select.addEventListener("change", () => { state.shiftView = select.value; renderSchedule(); });
  }
}

function readFilters() {
  state.filters = {
    therapist: $("#therapistFilter").value,
    patient: $("#patientFilter").value,
    department: $("#departmentFilter").value,
    location: $("#locationFilter").value,
    status: $("#statusFilter").value,
    search: $("#scheduleSearch").value.trim(),
  };
}

function clearFilters() {
  state.filters = { therapist: "", patient: "", department: "", location: "", status: "", search: "" };
  populateFilterOptions();
}

function filteredAppointments() {
  const search = searchKey(state.filters.search);
  return state.schedule.appointments.filter((item) => {
    if (state.filters.therapist && String(item.therapistId) !== state.filters.therapist) return false;
    if (state.filters.patient && String(item.patientId) !== state.filters.patient) return false;
    if (state.filters.department && String(item.departmentId) !== state.filters.department) return false;
    if (state.filters.location && String(item.locationId) !== state.filters.location) return false;
    if (state.filters.status && item.status !== state.filters.status) return false;
    if (search && !searchKey(`${item.patientCode} ${item.patientName} ${item.therapistCode} ${item.therapistName} ${item.therapy}`).includes(search)) return false;
    return true;
  });
}

function renderFilterChips() {
  const labels = [];
  const therapist = state.schedule.therapists.find((item) => String(item.id) === state.filters.therapist);
  const patient = state.schedule.patients.find((item) => String(item.id) === state.filters.patient);
  const department = state.schedule.departments.find((item) => String(item.id) === state.filters.department);
  const location = state.schedule.locations.find((item) => String(item.id) === state.filters.location);
  if (therapist) labels.push(["therapist", therapist.name]);
  if (patient) labels.push(["patient", patient.name]);
  if (department) labels.push(["department", department.name]);
  if (location) labels.push(["location", location.name]);
  if (state.filters.status) labels.push(["status", formatStatus(state.filters.status)]);
  if (state.filters.search) labels.push(["search", `“${state.filters.search}”`]);
  const row = $("#activeFilters");
  const count = $("#filterCount");
  row.hidden = labels.length === 0;
  count.hidden = labels.length === 0;
  count.textContent = labels.length;
  row.innerHTML = labels.map(([key, label]) => `<span class="filter-chip">${escapeHtml(label)}<button data-remove-filter="${key}" aria-label="Remove ${escapeHtml(label)}">${icon("close")}</button></span>`).join("");
  $$('[data-remove-filter]', row).forEach((button) => button.addEventListener("click", () => {
    state.filters[button.dataset.removeFilter] = "";
    populateFilterOptions();
    renderSchedule();
  }));
}

function renderSchedule() {
  if (!state.schedule) return;
  const appointments = filteredAppointments();
  const booked = appointments.filter(item => ["PROPOSED", "PENDING_CONFIRMATION", "CONFIRMED", "COMPLETED"].includes(item.status));
  const visibleDoctors = new Set(booked.map((item) => item.therapistId));
  $("#visibleAppointmentCount").textContent = booked.length.toLocaleString("en-IN");
  $("#visibleTherapistCount").textContent = visibleDoctors.size.toLocaleString("en-IN");
  $("#visibleEntityLabel").textContent = "doctors scheduled";
  $("#previewBanner").hidden = !(state.showPreview && state.latestPreview);
  renderFilterChips();
  updateDateDisplay();
  renderDoctorCalendar(appointments);
}

function updateDateDisplay() {
  $("#dateDisplay").textContent = formatDate(state.currentDate, { weekday: "long", day: "numeric", month: "long", year: "numeric" });
}

async function confirmDailyWhatsApp() {
  if (!manualDailyWhatsApp || !sameDate(calendarDay("tomorrow"), state.currentDate)) return;
  const centre = state.schedule?.locations.find(item => String(item.id) === state.filters.location);
  if (!centre) {
    toast("Choose a centre", "Select one centre in Daily Schedule filters before sending WhatsApp.", "error");
    return;
  }
  if ($("#dailyWhatsAppConfirm")) return;
  const payload = { date: isoDate(state.currentDate), locationId: centre.id };
  const post = (action, extra = {}) => api(`/api/daily-whatsapp/${action}`, {
    method: "POST", body: JSON.stringify({ ...payload, ...extra }),
  });
  const dialog = document.createElement("dialog");
  dialog.id = "dailyWhatsAppConfirm";
  dialog.className = "visit-move-dialog";
  dialog.setAttribute("aria-labelledby", "dailyWhatsAppTitle");
  dialog.innerHTML = `<div class="visit-move-head"><h3 id="dailyWhatsAppTitle">Send tomorrow’s WhatsApp?</h3></div>
    <div class="visit-move-body" data-send-body><p role="status">Checking the saved appointments…</p></div>`;
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  document.body.append(dialog);
  dialog.showModal();
  const body = $("[data-send-body]", dialog);
  const cancel = '<button type="button" class="secondary-button" data-send-cancel>Cancel</button>';
  const bindCancel = () => { $("[data-send-cancel]", body).onclick = () => dialog.close(); };
  let preview;
  try {
    preview = await post("preview");
  } catch (error) {
    if (!dialog.open) return;
    body.innerHTML = `<p class="move-error" role="alert">${escapeHtml(error.message)}</p><div class="move-actions">${cancel}</div>`;
    bindCancel();
    return;
  }
  if (!dialog.open) return;
  body.innerHTML = `<p><strong>${escapeHtml(preview.centre)}</strong> · ${escapeHtml(formatDate(parseLocalDate(preview.date), { weekday: "long", day: "numeric", month: "long", year: "numeric" }))}</p>
    <p>${preview.messages ? `${preview.families} eligible ${preview.families === 1 ? "family" : "families"} · ${preview.messages} unsent ${preview.messages === 1 ? "message" : "messages"}` : "No eligible unsent messages for this centre."}</p>
    ${preview.messages && !window.therapyWorkspace?.live ? '<p class="move-note">Preview mode. Sending is simulated.</p>' : ""}
    <p data-send-error class="move-error" role="alert" hidden></p>
    <div class="move-actions">${cancel}${preview.messages ? '<button type="button" class="primary-button" data-send-yes>Yes, send</button>' : ""}</div>`;
  bindCancel();
  $("[data-send-cancel]", body).focus();
  const yes = $("[data-send-yes]", body);
  if (!yes) return;
  yes.onclick = async () => {
    yes.disabled = true;
    $("[data-send-cancel]", body).disabled = true;
    try {
      const result = await post("send", { version: preview.version });
      dialog.close();
      toast("WhatsApp queued", `${result.queued} queued for ${preview.centre}. Check Operations for delivery status.`);
    } catch (error) {
      const hint = $("[data-send-error]", body);
      hint.textContent = error.message;
      hint.hidden = false;
      $("[data-send-cancel]", body).disabled = false;
    }
  };
}

$("#dailyWhatsApp")?.addEventListener("click", confirmDailyWhatsApp);

// A gap between two shown sessions is a break; it is "Lunch" when a shown doctor lunches then.
function calendarGap(session, next, doctors) {
  if (!next || next.start <= session.end) return null;
  const lunch = doctors.some((doctor) => (doctor.breaks || []).some((item) => item.kind === "lunch" && item.start < next.start && item.end > session.end));
  return { label: lunch ? "Lunch" : "Break", start: session.end, end: next.start };
}

// The calendar grid (Schedule and Fixed Schedule): one row per doctor, times across the top.
// `header(doctor)` gives the doctor's name cell; `cell(doctor, session)` gives one session's cell.
function doctorGrid(doctors, sessions, header, cell) {
  const columns = sessions.flatMap((session, index) => {
    const gap = calendarGap(session, sessions[index + 1], doctors);
    return gap ? [{ session }, { gap }] : [{ session }];
  });
  const widths = columns.map((column) => (column.gap ? "62px" : "160px")).join(" ");
  const times = columns.map(({ session, gap }) => gap
    ? `<div class="break-header" title="${gap.label} ${escapeHtml(gap.start)}–${escapeHtml(gap.end)}"><span>${gap.label}</span><small>${escapeHtml(gap.start)}</small></div>`
    : `<div class="session-header" data-col-slot="${session.id}">${escapeHtml(session.start)}</div>`).join("");
  const rows = doctors.map((doctor) => `<div class="doctor-grid-row">${header(doctor)}${columns.map(({ session, gap }) =>
    gap ? '<div class="break-cell" aria-hidden="true"></div>' : cell(doctor, session)).join("")}</div>`).join("");
  return `<div class="doctor-calendar" style="--session-columns:${widths}"><div class="doctor-grid-header"><div class="time-corner">Doctor</div>${times}</div>${rows}</div>`;
}

// What a doctor is doing in a session they do not work: their lunch, a break, or off shift.
function offShiftLabel(doctor, session) {
  const inBreak = (doctor.breaks || []).find((item) => item.start < session.end && item.end > session.start);
  if (inBreak) return inBreak.kind === "lunch" ? "Lunch" : "Break";
  return "Off shift";
}

function calendarDoctors(appointments) {
  // Columns: every active doctor (busy ones first), plus any doctor holding a visit that day.
  // A doctor filter shows that doctor; patient, therapy, status or search shows only doctors with matches.
  const booked = new Set(appointments.map((item) => item.therapistId));
  const narrowedToVisits = Boolean(state.filters.patient || state.filters.department || state.filters.status || state.filters.search);
  const onShift = (doctor) => !state.shiftView || state.shiftView === "all"
    || (state.schedule.shiftOptions || []).length < 2 || doctor.shiftName === state.shiftView;
  return state.schedule.therapists.filter((doctor) => {
    if (state.filters.therapist) return String(doctor.id) === state.filters.therapist;
    if (!onShift(doctor)) return false;
    if (booked.has(doctor.id)) return true;
    if (narrowedToVisits || !doctor.active) return false;
    return !state.filters.location || String(doctor.locationId) === state.filters.location;
  }).sort((a, b) => (booked.has(b.id) - booked.has(a.id)) || a.name.localeCompare(b.name));
}

function renderDoctorCalendar(appointments) {
  const day = isoDate(state.currentDate);
  const saved = state.schedule.appointments.filter((item) => !item.preview);
  if (state.currentDate.getDay() === 0) {
    $("#calendarSurface").innerHTML = `<div class="empty-state calendar-day-notice"><span class="empty-state-icon">${icon("calendar")}</span><h3>Closed on Sunday</h3><p>There are no therapy sessions on Sundays.</p></div>`;
    return;
  }
  const holidays = (state.schedule.holidays || []).filter((item) => item.date === day);
  const closed = holidays.find((item) => item.locationId === null)
    || (holidays.length && state.schedule.locations.every((item) => holidays.some((holiday) => holiday.locationId === item.id)) && holidays[0]);
  if (closed && !saved.length) {
    $("#calendarSurface").innerHTML = `<div class="empty-state calendar-day-notice"><span class="empty-state-icon">${icon("holidays")}</span><h3>Holiday: ${escapeHtml(closed.name)}</h3><p>Every centre is closed, so no visits are planned for this day.</p></div>`;
    return;
  }
  const isTomorrow = sameDate(calendarDay("tomorrow"), state.currentDate);
  if (isTomorrow && !saved.length && !(state.showPreview && state.latestPreview)) {
    $("#calendarSurface").innerHTML = `<div class="empty-state calendar-day-notice not-scheduled"><span class="empty-state-icon">${icon("calendar")}</span><h3>NOT SCHEDULED YET</h3><p>Tomorrow's schedule appears here after automatic planning saves it.</p></div>`;
    return;
  }
  const doctors = calendarDoctors(appointments);
  if (!doctors.length) {
    $("#calendarSurface").innerHTML = emptySchedule();
    return;
  }
  const holidayOf = (doctor) => holidays.find((item) => item.locationId === null || item.locationId === doctor.locationId);
  const header = (doctor) => `<div class="doctor-header${doctor.active ? "" : " is-inactive"}" title="${escapeHtml(doctor.zohoDepartment ? `${doctor.name} · ${doctor.zohoDepartment}` : doctor.name)}"><span class="doctor-header-name">${escapeHtml(doctor.name)}</span>${doctor.zohoDepartment ? `<span class="doctor-header-department">${escapeHtml(doctor.zohoDepartment)}</span>` : ""}${holidayOf(doctor) ? `<span class="holiday-tag">Holiday: ${escapeHtml(holidayOf(doctor).name)}</span>` : ""}</div>`;
  // Columns: the sessions these doctors work (plus any session holding a booking), in clock order.
  const shown = new Set(doctors.flatMap((doctor) => doctor.sessions || state.schedule.defaultSessions || []));
  appointments.forEach((item) => { if (doctors.some((doctor) => doctor.id === item.therapistId)) shown.add(item.slot); });
  const sessions = (state.schedule.sessions || []).filter((session) => shown.has(session.id));
  const weekday = (state.currentDate.getDay() + 6) % 7;
  const meetings = (state.schedule.meetingSlots || []).filter((item) => item.weekday === weekday);
  const cell = (doctor, session) => {
    const items = appointments.filter((item) => item.slot === session.id && item.therapistId === doctor.id);
    const works = (doctor.sessions || state.schedule.defaultSessions || []).includes(session.id);
    if (!items.length && !works) return `<div class="doctor-cell off-shift" data-col-slot="${session.id}">${escapeHtml(offShiftLabel(doctor, session))}</div>`;
    if (!items.length && meetings.some((meeting) => meeting.locationId === doctor.locationId
        && meeting.start < session.end && session.start < meeting.end)) {
      return `<div class="doctor-cell meeting-slot" data-col-slot="${session.id}">Meeting</div>`;
    }
    return `<div class="doctor-cell" data-col-slot="${session.id}" ${!items.length ? emptySlotAttributes(day, session.id, doctor.id) : ""}>${items.map(appointmentCard).join("")}</div>`;
  };
  $("#calendarSurface").innerHTML = doctorGrid(doctors, sessions, header, cell);
  bindAppointmentCards();
  bindEmptySlots();
  window.visitMove?.bind($("#calendarSurface"), day);  // Drag-to-move and History (visit_move.js).
}

function emptySlotAttributes(date, slot, therapistId = null, patientId = null) {
  return `data-empty-date="${date}" data-empty-slot="${slot}" ${therapistId ? `data-empty-therapist="${therapistId}"` : ""} ${patientId ? `data-empty-patient="${patientId}"` : ""} tabindex="0" role="button" aria-label="Add appointment on ${date} at ${escapeHtml(state.schedule.slotLabels[slot])}" title="Double-click to add an appointment (or press Enter)"`;
}

function bindEmptySlots() {
  $$('[data-empty-slot]', $("#calendarSurface")).forEach(cell => {
    const open = () => {
      const doctor = state.schedule.therapists.find(item => String(item.id) === cell.dataset.emptyTherapist);
      const opening = {
        date: cell.dataset.emptyDate, slot: Number(cell.dataset.emptySlot),
        therapistId: doctor?.id || null,
        departmentId: Number(state.filters.department) || doctor?.departmentId || state.schedule.departments[0]?.id,
        locationId: Number(state.filters.location) || doctor?.locationId || state.schedule.locations[0]?.id,
      };
      showReplacementCandidates([{
        emptySlot: opening, preselectedPatientId: Number(cell.dataset.emptyPatient) || null,
        date: opening.date, time: state.schedule.slotLabels[opening.slot], candidates: [],
      }]);
    };
    cell.addEventListener("dblclick", event => { if(event.target.closest('[data-appointment-id]')) return; open(); });
    cell.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    });
  });
}

function appointmentCard(item) {
  const primary = item.patientName;
  const secondary = item.patientCode;
  return `<button class="appointment-card ${therapyClass(item.therapy)} status-${item.status.toLowerCase()}" data-appointment-id="${item.id}"><strong>${escapeHtml(primary)}</strong><small>${escapeHtml(secondary)} · ${escapeHtml(item.therapy)}</small><span class="card-time">${escapeHtml(item.time.split("–")[0])}</span></button>`;
}

function bindAppointmentCards() {
  $$('[data-appointment-id]').forEach((card) => card.addEventListener("click", () => {
    const item = state.schedule.appointments.find((appointment) => String(appointment.id) === card.dataset.appointmentId);
    if (item) openAppointment(item);
  }));
}

function emptySchedule() {
  const filtersActive = Object.values(state.filters).some(Boolean);
  const perspective = "doctor";
  return `<div class="empty-state"><span class="empty-state-icon">${icon(filtersActive ? "filter" : "calendar")}</span><h3>${filtersActive ? `No ${perspective} schedules match these filters` : "No sessions scheduled"}</h3><p>${filtersActive ? "Clear or adjust the calendar filters to broaden the view." : "Saved sessions appear here after automatic planning."}</p>${filtersActive ? '<button class="secondary-button" id="emptyAction">Clear filters</button>' : ''}</div>`;
}

function errorState(message) {
  return `<div class="empty-state"><span class="empty-state-icon">${icon("alert")}</span><h3>We couldn’t load this view</h3><p>${escapeHtml(message)}</p><button class="secondary-button" onclick="location.reload()">Try again</button></div>`;
}

function bindEmptyAction() {
  const action = $("#emptyAction");
  if (!action) return;
  action.addEventListener("click", () => {
    if (Object.values(state.filters).some(Boolean)) { clearFilters(); renderSchedule(); }
  });
}

const scheduleObserver = new MutationObserver(bindEmptyAction);
scheduleObserver.observe($("#calendarSurface"), { childList: true });

const dailyView = { centre: "", request: 0, timer: null };
function clearDailyFilters() {
  Object.assign(dailyView, { search: "", therapist: "", therapy: "", status: "", page: 1 });
}

async function loadOverviewView(refresh = false) {
  const root = $("#view-overview");
  const request = ++dailyView.request;
  clearTimeout(dailyView.timer);
  if (!refresh) {
    clearDailyFilters();
    dailyView.centre ||= state.filters.location;
    root.innerHTML = '<div class="loading-state"><span class="spinner"></span>Loading today’s overview…</div>';
  }
  const current = () => state.activeView === "overview" && request === dailyView.request;
  try {
    const data = await api(`/api/daily-overview?centre=${encodeURIComponent(dailyView.centre)}`);
    if (!current()) return;
    if (!data.centre) {
      root.innerHTML = '<h1 id="overviewTitle">Daily overview</h1><p>No active centres available.</p>';
      return;
    }
    if (refresh && root.querySelector("dialog[open]")) return;
    const focused = refresh && root.contains(document.activeElement) ? document.activeElement : null;
    const selection = focused?.tagName === "INPUT" ? [focused.selectionStart, focused.selectionEnd] : null;
    dailyView.centre = String(data.centre.id);
    renderDailyOverview(root, data);
    if (focused?.id) {
      const field = document.getElementById(focused.id);
      field?.focus({preventScroll:true});
      if (selection) field?.setSelectionRange(...selection);
    }
  } catch (error) {
    if (!current()) return;
    root.innerHTML = errorState(error.message) + '<button class="secondary-button" data-retry>Reload overview</button>';
    $("[data-retry]", root).onclick = () => { dailyView.centre = ""; loadOverviewView(); };
  } finally {
    if (current()) dailyView.timer = setTimeout(() => {
      if (current()) loadOverviewView(true);
    }, 60000);
  }
}

function renderDailyOverview(root, data) {
  const esc = escapeHtml;
  const { appointments, departments, cancelledSlots, refilledSlots } = data;
  const capacity = departments.reduce((n, d) => n + d.capacity, 0);
  const used = departments.reduce((n, d) => n + d.used, 0);
  const percent = (n, total) => total ? Math.round(n * 100 / total) + "%" : "—";
  const metric = (label, value, note) => `<div><dt><button data-daily-detail="${label}" aria-label="${label}, ${value}">${label}</button></dt><dd>${value}</dd><small>${note}</small></div>`;
  const bar = (value, total) => `<span class="day-track" aria-hidden="true"><span style="width:${total ? value * 100 / total : 0}%"></span></span>`;
  const options = (items, value) => items.map(([id, name]) =>
    `<option value="${esc(String(id))}" ${String(id) === value ? "selected" : ""}>${esc(name)}</option>`).join("");
  const choices = (key, id, label) => {
    const values = new Map(appointments.map(a => [String(a[id]), label(a)]));
    if (!values.has(dailyView[key])) dailyView[key] = "";
    return options([...values].sort((a,b) => a[1].localeCompare(b[1])), dailyView[key]);
  };
  const date = formatDate(parseLocalDate(data.today), {weekday:"long", day:"numeric", month:"long", year:"numeric"});
  const updated = new Date().toLocaleTimeString("en-IN",{hour:"numeric", minute:"2-digit", timeZone:"Asia/Kolkata"});
  root.innerHTML = `<header class="day-head">
    <div><h1 id="overviewTitle">Daily overview</h1><p>${esc(date)} <span>· Updated ${esc(updated)} IST</span></p></div>
    <div><label>Centre<select id="overviewBranchFilter">${options(data.centres.map(c => [c.id,c.name]), dailyView.centre)}</select></label>
    <button class="primary-button" data-overview-schedule>${icon("calendar")}Open calendar</button></div>
  </header>
  ${data.holiday ? `<p class="day-closed"><strong>Closed today</strong> · ${esc(data.holiday)}</p>` : ""}
  <dl class="day-stats">
    ${metric("Scheduled sessions", appointments.length, "Today’s calendar")}
    ${metric("Children booked", new Set(appointments.map(a=>a.patientId)).size, "Counted once per child")}
    ${metric("Therapists working", data.working, "On shift today")}
    ${metric("Unbooked slots", capacity - used, "Across the full day")}
    ${metric("Utilisation", percent(used, capacity), capacity ? `${used} of ${capacity} slots booked` : data.holiday ? "Centre closed" : "No shift capacity")}
  </dl>
  <div class="day-analysis">
    <section class="day-block"><h2>Department utilisation</h2>
      ${capacity ? `<div class="day-bars">${departments.map(d=>`<div><span>${esc(d.name)}</span>${bar(d.used,d.capacity)}<small>${d.used} / ${d.capacity}</small><strong>${percent(d.used,d.capacity)}</strong></div>`).join("")}</div>`
      : `<p class="day-muted">${data.holiday ? "Closed for the day." : "No shifts available today."}</p>`}
    </section>
    <section class="day-block day-recovery"><h2>Cancellation recovery</h2>
      ${cancelledSlots ? `<div class="day-recovered"><strong>${percent(refilledSlots,cancelledSlots)}</strong> of ${cancelledSlots} cancelled slots refilled</div>
        ${bar(refilledSlots,cancelledSlots)}
        <div class="day-split"><span>Refilled <b>${refilledSlots}</b></span><span>Not refilled <b>${cancelledSlots-refilledSlots}</b></span></div>`
        : '<p class="day-muted">No cancelled slots today.</p>'}
    </section>
  </div>
  <section class="day-block day-bookings">
    <h2>Today’s appointments <span id="overviewSessionCount"></span></h2>
    <div class="day-tools">
      <input type="search" id="overviewPatientFilter" aria-label="Search by patient name or ID" placeholder="Search patient name or ID" value="${esc(dailyView.search)}">
      <select id="overviewTherapistFilter" aria-label="Therapist"><option value="">All therapists</option>${choices("therapist","therapistId",a=>a.therapistName)}</select>
      <select id="overviewTherapyFilter" aria-label="Therapy"><option value="">All therapies</option>${choices("therapy","departmentId",a=>a.therapy)}</select>
      <select id="overviewStatusFilter" aria-label="Status"><option value="">All statuses</option>${choices("status","status",a=>formatStatus(a.status))}</select>
      <button id="clearOverviewFilters">Clear filters</button>
    </div><div id="overviewSessionList"></div>
  </section>`;
  $("#overviewBranchFilter",root).onchange = event => {
    dailyView.centre = event.target.value;
    loadOverviewView();
  };
  $("[data-overview-schedule]", root).onclick = () => {
    state.overview.today = data.today;
    state.currentDate = parseLocalDate(data.today);
    state.filters = { therapist:"", patient:"", department:"", location:dailyView.centre, status:"", search:"" };
    setView("schedule");
    loadSchedule();
  };

  $(".day-stats",root).onclick = event => {
    const button = event.target.closest("[data-daily-detail]");
    if (!button) return;
    const label = button.dataset.dailyDetail;
    if (label === "Scheduled sessions") {
      $("#clearOverviewFilters",root).click();
      dailyView.page = 1;
      renderTodaySessions();
      $(".day-bookings",root).scrollIntoView({block:"start"});
      $("#overviewPatientFilter",root).focus({preventScroll:true});
      return;
    }
    const children = label === "Children booked";
    const people = new Map();
    for (const a of appointments) {
      if (!people.has(a.patientId)) people.set(a.patientId,{name:a.patientName,code:a.patientCode,times:[]});
      people.get(a.patientId).times.push(a.time + " · " + a.therapy);
    }
    const rows = children ? [...people.values()].sort((a,b)=>a.name.localeCompare(b.name))
      : data.clinicians.filter(c=>label!=="Unbooked slots" || c.free.length);
    const dialog = document.createElement("dialog");
    dialog.className = "day-detail";
    dialog.setAttribute("aria-labelledby","dailyDetailTitle");
    dialog.innerHTML = `<header><div><h2 id="dailyDetailTitle">${esc(label)}</h2>
      <small>${esc(data.centre.name)} · ${esc(date)}</small></div>
      <button class="secondary-button compact-button" type="button">Close</button></header>
      <ul>${rows.map(r=>`<li><div><strong>${esc(r.name)}</strong><small>${esc(children?r.code:r.department)}</small></div>
        <div>${children ? r.times.map(esc).join("<br>") :
          `<b>${r.capacity-r.free.length} of ${r.capacity} booked</b>
          <small>${r.free.length ? "Unbooked · "+r.free.map(esc).join(", ") : "Fully booked"}</small>`}</div></li>`).join("")}
      ${rows.length?"":"<li>No matching records for today.</li>"}</ul>`;
    root.append(dialog);
    $("button",dialog).onclick = () => dialog.close();
    dialog.onclose = () => { dialog.remove(); button.focus({preventScroll:true}); };
    dialog.showModal();
  };

  function renderTodaySessions() {
    const query = searchKey(dailyView.search);
    const matches = appointments.filter(a =>
      (!query || searchKey(a.patientName + " " + a.patientCode).includes(query)) &&
      (!dailyView.therapist || String(a.therapistId) === dailyView.therapist) &&
      (!dailyView.therapy || String(a.departmentId) === dailyView.therapy) &&
      (!dailyView.status || a.status === dailyView.status));
    const size = 15;
    const pages = Math.max(1,Math.ceil(matches.length / size));
    dailyView.page = Math.min(dailyView.page,pages);
    const start = (dailyView.page - 1) * size;
    const list = $("#overviewSessionList",root);
    $("#overviewSessionCount",root).textContent = matches.length;
    $("#clearOverviewFilters",root).disabled = !(dailyView.search || dailyView.therapist || dailyView.therapy || dailyView.status);
    if (!matches.length) {
      list.innerHTML = `<p class="day-empty">${appointments.length ? "No appointments match these filters." : data.holiday ? "The centre is closed today." : "No appointments scheduled at this centre today."}</p>`;
      return;
    }
    list.innerHTML = `<div class="day-scroll"><table><thead><tr><th>Time</th><th>Patient</th><th>Therapist</th><th>Therapy</th><th>Status</th></tr></thead>
      <tbody>${matches.slice(start,start + size).map(a=>`<tr data-overview-appointment="${a.id}">
        <td>${esc(a.time)}</td><td><button>${esc(a.patientName)}</button><small>${esc(a.patientCode)}</small></td>
        <td>${esc(a.therapistName)}</td><td>${esc(a.therapy)}</td>
        <td><span class="day-status" data-status="${esc(a.status)}">${esc(formatStatus(a.status))}</span></td></tr>`).join("")}</tbody></table></div>
        ${pages>1 ? `<footer>${start+1}–${Math.min(start+size,matches.length)} of ${matches.length}
          <button data-step="-1" ${start===0?"disabled":""}>Previous</button><button data-step="1" ${dailyView.page===pages?"disabled":""}>Next</button></footer>`:""}`;
    list.onclick = event => {
      const step = event.target.closest("[data-step]");
      if (step) {
        dailyView.page += Number(step.dataset.step);
        renderTodaySessions();
        $(".day-bookings",root).scrollIntoView({block:"start"});
        return;
      }
      const row = event.target.closest("[data-overview-appointment]");
      if (row) openAppointment(matches.find(a=>String(a.id) === row.dataset.overviewAppointment));
    };
  }
  for (const [key, field] of [["search","Patient"],["therapist","Therapist"],["therapy","Therapy"],["status","Status"]]) {
    const input = $(`#overview${field}Filter`, root);
    input.addEventListener(key==="search"?"input":"change", () => {
      dailyView[key] = input.value;
      dailyView.page = 1;
      renderTodaySessions();
    });
  }
  $("#clearOverviewFilters",root).onclick = () => {
    clearDailyFilters();
    $$(".day-tools input,.day-tools select",root).forEach(el=>el.value="");
    renderTodaySessions();
  };
  renderTodaySessions();
}

function metricCard(label, value, note, style = "") {
  return `<article class="metric-card ${style}"><span class="metric-label">${escapeHtml(label)}</span><div class="metric-value">${Number(value).toLocaleString("en-IN")}</div><span class="metric-note">${escapeHtml(note)}</span></article>`;
}

let patientDirectoryRequest = 0;
let zohoRefreshTimer = null;
let zohoRefreshStarting = false;

// "Refresh from Zoho" (Patients and Clinical team pages): runs the nightly import now
// (server-side, in the background), then reloads whichever list is open.
// The last-refresh summary sits behind an (i) beside the button: shown on hover, focus or click.
function zohoRefreshControls(scope) {
  return `<span class="zoho-refresh-group"><button type="button" class="primary-button" data-zoho-refresh>${icon("activity")}Refresh from Zoho</button>`
    + `<span class="zoho-info" data-zoho-info hidden><button type="button" class="zoho-info-button" aria-label="Last refresh from Zoho" aria-expanded="false">${icon("info")}</button>`
    + `<span class="zoho-info-tip" role="status" aria-live="polite" data-zoho-refresh-status="${scope}"></span></span></span>`;
}

// Open the popover toward whichever side has room (the toolbar wraps on narrow screens).
function placeZohoInfo(info) {
  const tip = $(".zoho-info-tip", info);
  const room = info.getBoundingClientRect().right - ($("#mainContent")?.getBoundingClientRect().left || 0);
  info.classList.toggle("tip-right", room < tip.offsetWidth + 16);
}
["mouseover", "focusin"].forEach((type) => document.addEventListener(type, (event) => {
  const info = event.target.closest?.("[data-zoho-info]");
  if (info) placeZohoInfo(info);
}));

document.addEventListener("click", (event) => {
  const button = event.target.closest(".zoho-info-button");
  $$("[data-zoho-info].open").forEach((info) => {
    if (!button || info !== button.parentElement) {
      info.classList.remove("open");
      $(".zoho-info-button", info).setAttribute("aria-expanded", "false");
    }
  });
  if (button) {
    placeZohoInfo(button.parentElement);
    const open = button.parentElement.classList.toggle("open");
    button.setAttribute("aria-expanded", String(open));
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  $$("[data-zoho-info].open").forEach((info) => {
    info.classList.remove("open");
    $(".zoho-info-button", info).setAttribute("aria-expanded", "false");
  });
});

function showZohoRefresh(status) {
  const running = status.state === "RUNNING";
  const when = (value) => value ? new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) : "";
  $$("[data-zoho-refresh]").forEach((button) => {
    button.disabled = running || zohoRefreshStarting;
    button.innerHTML = `${icon("activity")}${running ? "Refreshing…" : "Refresh from Zoho"}`;
  });
  $$("[data-zoho-refresh-status]").forEach((line) => {
    if (running) {
      line.textContent = "Refreshing from Zoho… this takes about 1–2 minutes. You can keep working.";
    } else if (status.state === "FAILED") {
      line.textContent = `Last refresh failed (${when(status.finishedAt)}): ${status.error} Nothing was changed.`;
    } else if (status.state === "DONE" && line.dataset.zohoRefreshStatus === "team") {
      line.textContent = `Updated from Zoho ${when(status.finishedAt)} · New clinicians are added with their Zoho status; `
        + "existing clinicians keep the Active/Inactive set here.";
    } else if (status.state === "DONE") {
      const s = status.summary || {};
      line.textContent = `Updated from Zoho ${when(status.finishedAt)} · ${(s.newActive || []).length} new active · `
        + `${(s.newInactive || []).length} new inactive · ${(s.readyToActivate || []).length} inactive ready to activate · `
        + `${s.stillNeedFixing ?? 0} need fixing in Zoho.`;
    } else {
      line.textContent = "";
    }
    const info = line.closest("[data-zoho-info]");
    if (info) {
      info.hidden = !line.textContent;
      info.classList.toggle("failed", status.state === "FAILED");
    }
  });
}

async function pollZohoRefresh(reloadWhenDone = true) {
  window.clearTimeout(zohoRefreshTimer);
  try {
    const status = await api("/api/zoho/refresh");
    showZohoRefresh(status);
    if (status.state === "RUNNING") {
      zohoRefreshTimer = window.setTimeout(() => pollZohoRefresh(true), 3000);
    } else if (reloadWhenDone && status.state === "DONE") {
      const onTeam = state.activeView === "team";
      if ($("#patientSearch")) await loadPatientsView();
      if ($("#teamSearch")) await loadTeamView();
      toast(onTeam ? "Clinicians updated" : "Patients updated", onTeam
        ? "The latest Zoho data is loaded. New clinicians start with their Zoho status."
        : "The latest Zoho data is loaded. Inactive patients still need Mark active.");
    } else if (reloadWhenDone && status.state === "FAILED") {
      toast("Refresh didn’t finish", status.error, "error");
    }
  } catch (_) { /* Status is optional; the list and button keep working. */ }
}

function confirmZohoRefresh(event) {
  const trigger = event.currentTarget;
  if (trigger.disabled || zohoRefreshStarting || $("#zohoRefreshConfirm")) return;
  const dialog = document.createElement("dialog");
  dialog.id = "zohoRefreshConfirm";
  dialog.className = "visit-move-dialog";
  dialog.setAttribute("aria-labelledby", "zohoRefreshTitle");
  dialog.setAttribute("aria-describedby", "zohoRefreshDescription");
  dialog.innerHTML = `<div class="visit-move-head"><h3 id="zohoRefreshTitle">Refresh from Zoho?</h3></div>
    <form method="dialog" class="visit-move-body">
      <p id="zohoRefreshDescription">This will import the latest patient and clinician records from Zoho. Are you sure you want to continue?</p>
      <div class="move-actions">
        <button class="secondary-button" type="submit" value="no" autofocus>No</button>
        <button class="primary-button" type="submit" value="yes">Yes, refresh</button>
      </div>
    </form>`;
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (dialog.returnValue === "yes" && !trigger.disabled) startZohoRefresh();
  }, { once: true });
  document.body.append(dialog);
  dialog.showModal();
}

async function startZohoRefresh() {
  if (zohoRefreshStarting) return;
  zohoRefreshStarting = true;
  $$("[data-zoho-refresh]").forEach((button) => { button.disabled = true; });
  try {
    const status = await api("/api/zoho/refresh", { method: "POST", body: "{}" });
    zohoRefreshStarting = false;
    showZohoRefresh(status);
    window.clearTimeout(zohoRefreshTimer);
    zohoRefreshTimer = window.setTimeout(() => pollZohoRefresh(true), 3000);
  } catch (error) {
    zohoRefreshStarting = false;
    $$("[data-zoho-refresh]").forEach((button) => { button.disabled = false; });
    toast("Couldn’t refresh", error.message, "error");
  }
}

async function loadPatientsView() {
  const root = $("#view-patients");
  const request = ++patientDirectoryRequest;
  if (!$("#patientSearch", root)) {
    root.innerHTML = `<div class="loading-state"><span class="spinner"></span>Loading patient directory…</div>`;
  }
  try {
    const payload = await api("/api/patients");
    if (request !== patientDirectoryRequest) return;
    state.patients = payload.patients;
    if (payload.cancelStreakWarning) state.cancelStreakWarning = payload.cancelStreakWarning;
    renderPatientsView();
  } catch (error) {
    if (request !== patientDirectoryRequest) return;
    if ($("#patientSearch", root)) toast("Couldn’t refresh patients", error.message, "error");
    else root.innerHTML = errorState(error.message);
  }
}

// "6/16 sessions": saved sessions count until cancelled, declined or marked no-show.
function courseLabel(course) {
  if (course.target == null) return `${course.sessions} ${course.sessions === 1 ? "session" : "sessions"}`;
  return `${course.sessions}/${course.target} sessions${course.complete ? " · complete" : ""}`;
}

function cancelStreakBadge(count) {
  return count && count >= (state.cancelStreakWarning || 4) ? `<span class="cancel-streak-warning" title="The last ${count} sessions were cancelled, declined or missed. Please check with the family.">${icon("alert")}${count} cancelled in a row</span>` : "";
}

// Centre filter: every centre a child has a plan at (25+ centres, so it is searchable).
function syncPatientCentreFilter(root) {
  const select = $("#patientCentreFilter", root);
  const centres = [...new Set(state.patients.flatMap((item) => item.centres || []))].sort((a, b) => a.localeCompare(b));
  if (state.patientCentreFilter && !centres.includes(state.patientCentreFilter)) state.patientCentreFilter = "";
  const key = centres.join("|");
  if (select.dataset.centres !== key) {
    select.innerHTML = `<option value="">All centres</option>${centres.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("")}`;
    select.dataset.centres = key;
  }
  select.value = state.patientCentreFilter;
  makeSearchableSelect(select, "Search centres");
}

// The patients the search, Status and Centre filters leave (every page, not just the one shown).
function filteredPatients() {
  const query = searchKey(state.patientQuery);
  return state.patients.filter(item =>
    (!query || searchKey(`${item.name} ${item.code}`).includes(query)) &&
    (state.patientStatusFilter === "all" || item.active === (state.patientStatusFilter === "active")) &&
    (!state.patientCentreFilter || (item.centres || []).includes(state.patientCentreFilter)));
}

// Schedule tab "Export to Excel": the whole day shown (Today or Tomorrow), as saved; nothing stored.
async function exportSchedule(button) {
  const day = isoDate(state.currentDate);
  const which = sameDate(calendarDay("tomorrow"), state.currentDate) ? "tomorrow" : "today";
  button.disabled = true;
  button.innerHTML = `${icon("download")}Exporting…`;
  try {
    const response = await apiFetch("/api/schedule/export", { method: "POST", body: JSON.stringify({ date: day }) });
    if (!response.ok) {
      let payload = {};
      try { payload = await response.json(); } catch { /* response guard */ }
      throw new Error(payload.error || "The export didn’t finish. Please try again.");
    }
    const name = (response.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || `schedule_${day}.xlsx`;
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    toast("Exported", `${which === "tomorrow" ? "Tomorrow" : "Today"}'s schedule saved to ${name}.`);
  } catch (error) {
    toast("Couldn’t export", error.message, "error");
  } finally {
    button.disabled = false;
    button.innerHTML = `${icon("download")}Export to Excel`;
  }
}

// "Export to Excel": the filtered list, built by the server and downloaded straight away (nothing stored).
async function exportPatients(button) {
  const patients = filteredPatients();
  if (!patients.length) {
    toast("Nothing to export", "No patients match your search and filters.", "error");
    return;
  }
  const filtered = Boolean(state.patientQuery.trim() || state.patientCentreFilter);
  const label = `${state.patientStatusFilter}${filtered ? "-filtered" : ""}`;
  button.disabled = true;
  button.innerHTML = `${icon("download")}Exporting…`;
  try {
    const response = await apiFetch("/api/patients/export", {
      method: "POST", body: JSON.stringify({ ids: patients.map((item) => item.id), label }),
    });
    if (!response.ok) {
      let payload = {};
      try { payload = await response.json(); } catch { /* response guard */ }
      throw new Error(payload.error || "The export didn’t finish. Please try again.");
    }
    const name = (response.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || "patients.xlsx";
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    toast("Exported", `${patients.length.toLocaleString("en-IN")} patient${patients.length === 1 ? "" : "s"} saved to ${name}.`);
  } catch (error) {
    toast("Couldn’t export", error.message, "error");
  } finally {
    button.disabled = false;
    button.innerHTML = `${icon("download")}Export to Excel`;
  }
}

function renderPatientsView() {
  const root = $("#view-patients");
  const patients = filteredPatients();
  const pageSize = 25;
  const pages = Math.max(1, Math.ceil(patients.length / pageSize));
  state.patientPage = Math.max(1, Math.min(state.patientPage, pages));
  const start = (state.patientPage - 1) * pageSize;
  const rows = patients.slice(start, start + pageSize);
  if (!$("#patientSearch", root)) {
    root.innerHTML = `${pageHeading("Care directory", "Patients")}
    <div class="directory-toolbar patient-directory-toolbar"><label class="search-field">${icon("search")}<input id="patientSearch" type="search" value="${escapeHtml(state.patientQuery)}" placeholder="Search by patient name or code" aria-label="Search patients"></label><label class="patient-status-filter">Status<select id="patientStatusFilter"><option value="all">All</option><option value="active">Active</option><option value="inactive">Inactive</option></select></label><label class="patient-status-filter patient-centre-filter">Centre<select id="patientCentreFilter" aria-label="Centre"><option value="">All centres</option></select></label><span class="soft-pill" id="patientMatchCount" role="status" aria-live="polite"></span>${mainWorkflowWorkspace ? zohoRefreshControls("patients") : ""}<button type="button" class="secondary-button" id="patientExport" title="Download the patients listed by your search and filters as an Excel file">${icon("download")}Export to Excel</button></div>
    <div class="table-shell patient-directory-table"><table class="data-table"><thead><tr><th>Patient ID</th><th>Patient</th><th>Preference day</th><th>Preferred time</th><th>Status</th><th></th></tr></thead><tbody>
    </tbody></table><div class="table-footer"><span id="patientPageSummary"></span><div><button class="ghost-button" id="patientPrev">Previous</button><button class="ghost-button" id="patientNext">Next</button></div></div></div>`;
    $("#patientSearch", root).addEventListener("input", event => {
      state.patientQuery = event.target.value;
      state.patientPage = 1;
      renderPatientsView();
    });
    $("#patientStatusFilter", root).addEventListener("change", event => {
      state.patientStatusFilter = event.target.value;
      state.patientPage = 1;
      renderPatientsView();
    });
    $("#patientCentreFilter", root).addEventListener("change", event => {
      state.patientCentreFilter = event.target.value;
      state.patientPage = 1;
      renderPatientsView();
    });
    $("#patientExport", root).addEventListener("click", (event) => exportPatients(event.currentTarget));
    $("#patientPrev", root).addEventListener("click", () => { state.patientPage--; renderPatientsView(); });
    $("#patientNext", root).addEventListener("click", () => { state.patientPage++; renderPatientsView(); });
    if ($("[data-zoho-refresh]", root)) {
      $("[data-zoho-refresh]", root).addEventListener("click", confirmZohoRefresh);
      pollZohoRefresh(false);  // Show the last refresh, or resume watching one already running.
    }
  }
  const search = $("#patientSearch", root);
  if (search.value !== state.patientQuery) search.value = state.patientQuery;
  $("#patientStatusFilter", root).value = state.patientStatusFilter;
  syncPatientCentreFilter(root);
  $("#patientMatchCount", root).textContent = `${patients.length.toLocaleString("en-IN")} patients`;
  $("#patientExport", root).disabled = !patients.length;
  $("#patientPageSummary", root).textContent = `Showing ${patients.length ? start + 1 : 0}–${Math.min(start + pageSize, patients.length)} of ${patients.length.toLocaleString("en-IN")}`;
  $("#patientPrev", root).disabled = state.patientPage === 1;
  $("#patientNext", root).disabled = state.patientPage === pages;
  $("tbody", root).innerHTML = rows.length ? rows.map((item) => `<tr data-open-patient="${item.id}"><td><strong>${escapeHtml(item.code)}</strong></td><td><button type="button" class="patient-open-button person-cell" data-patient-preferences="${item.id}" aria-label="View plan and preferences for ${escapeHtml(item.name)}"><span class="avatar">${escapeHtml(initials(item.name === "Name not provided" ? item.code : item.name))}</span><span><strong>${escapeHtml(item.name)}</strong><small>${item.therapies} active therap${item.therapies === 1 ? "y" : "ies"}</small>${cancelStreakBadge(item.cancelStreak)}</span></button></td><td>${escapeHtml(item.preferenceDay)}</td><td>${escapeHtml(item.preferencePeriod)}</td><td><button class="status-pill patient-status-button ${item.active ? "status-confirmed" : "status-needs_rescheduling"}" type="button" data-patient-status="${item.id}" aria-haspopup="dialog" aria-label="${item.active ? "Active" : "Inactive"} — change scheduling status for ${escapeHtml(item.code)}">${item.active ? "Active" : "Inactive"} ${icon("chevron-right")}</button></td><td><button class="ghost-button" type="button" data-patient-preferences="${item.id}">Edit</button></td></tr>`).join("") : '<tr><td colspan="6">No patients match your search and filters.</td></tr>';
  $$("[data-open-patient]", root).forEach(row => row.addEventListener("click", event => {
    if (event.target.closest("button, a, input, select, textarea")) return;
    const patient = rows.find(item => String(item.id) === row.dataset.openPatient);
    if (patient) openPatientPreferences(patient);
  }));
  $$("[data-patient-status]", root).forEach(button => button.addEventListener("click", () => {
    const patient = rows.find(item => String(item.id) === button.dataset.patientStatus);
    openPatientStatusDialog(patient, () => {
      renderPatientsView();
      ($(`[data-patient-status="${patient.id}"]`, root) || $("#patientStatusFilter", root)).focus();
    });
  }));
  $$('[data-patient-preferences]', root).forEach((button) => button.addEventListener("click", () => {
    const patient = state.patients.find((item) => String(item.id) === button.dataset.patientPreferences);
    if (patient) openPatientPreferences(patient);
  }));
}

function pickedPreferenceDays(root) {
  return $$("#patientPreferenceDays input:checked", root).map((input) => Number(input.value));
}

function pickedPreferenceTimes(root) {
  return $$("#patientPreferenceTimes input:checked", root).map((input) => input.value);
}

// Morning / Afternoon / Clear quickly tick or untick a group of start times.
function wirePreferenceTimeShortcuts(root) {
  $$("[data-time-shortcut]", root).forEach((button) => button.addEventListener("click", () => {
    const boxes = $$("#patientPreferenceTimes input", root);
    const group = button.dataset.timeShortcut === "clear" ? [] : boxes.filter((box) => (box.value < "12:30") === (button.dataset.timeShortcut === "morning"));
    if (button.dataset.timeShortcut === "clear") boxes.forEach((box) => { box.checked = false; });
    else { const on = !group.every((box) => box.checked); group.forEach((box) => { box.checked = on; }); }
  }));
}

// "09:40" -> "9:40 AM"
function preferenceTimeLabel(time) {
  const [hours, minutes] = time.split(":").map(Number);
  return `${hours % 12 || 12}:${String(minutes).padStart(2, "0")} ${hours < 12 ? "AM" : "PM"}`;
}

function ensurePatientPreferencesDrawer() {
  let drawer = $("#patientPreferencesDrawer");
  if (drawer) return drawer;
  drawer = document.createElement("aside");
  drawer.id = "patientPreferencesDrawer";
  drawer.className = "drawer";
  drawer.setAttribute("aria-hidden", "true");
  drawer.setAttribute("aria-labelledby", "patientPreferencesTitle");
  document.body.append(drawer);
  return drawer;
}

async function openPatientPreferences(patient) {
  const drawer = ensurePatientPreferencesDrawer();
  drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Patient preferences</p><h2 id="patientPreferencesTitle">Loading availability…</h2></div><button class="icon-button" data-close-patient-preferences aria-label="Close">${icon("close")}</button></div><div class="drawer-body"><div class="loading-state"><span class="spinner"></span>Loading preference table…</div></div>`;
  $('[data-close-patient-preferences]', drawer).addEventListener("click", closeDrawers);
  openDrawer("patientPreferencesDrawer");
  try {
    const payload = await api(`/api/patients/${patient.id}/preferences`);
    drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Patient preferences</p><h2 id="patientPreferencesTitle">${escapeHtml(payload.patient.name)}</h2><p>${escapeHtml(payload.patient.code)}</p></div><button class="icon-button" data-close-patient-preferences aria-label="Close">${icon("close")}</button></div>
      <div class="drawer-body">
      <section class="patient-status-editor" aria-label="Scheduling status">
        <div><h3>Scheduling status</h3><span id="patientCurrentStatus">${payload.patient.active ? "Active" : "Inactive"}</span></div>
        <button class="secondary-button" id="patientStatusAction" type="button">${payload.patient.active ? "Mark inactive" : "Reactivate"}</button>
      </section>
      ${payload.school?.isSchool ? `<section class="school-schedule-editor"><label class="school-going-toggle"><input type="checkbox" id="patientInSchedule" ${payload.school.inSchedule ? "checked" : ""}><span><strong>Add in schedule</strong></span></label></section>` : ""}
      <section class="patient-plan-section" aria-labelledby="patientPlanTitle"><h3 id="patientPlanTitle">Plan</h3>${cancelStreakBadge(payload.cancelStreak)}
        ${payload.plan?.length ? `<ul class="patient-plan-list">${payload.plan.map(therapy => `<li><h4>${escapeHtml(therapy.therapy)}</h4><dl><div><dt>Clinician</dt><dd>${escapeHtml(therapy.clinician || "Not assigned")}</dd></div><div><dt>Frequency</dt><dd>${escapeHtml(therapy.sessionsPerWeek)} ${therapy.sessionsPerWeek === 1 ? "session" : "sessions"}/week</dd></div><div><dt>Duration</dt><dd>${therapy.durationMonths ? `${escapeHtml(therapy.durationMonths)} ${therapy.durationMonths === 1 ? "month" : "months"}` : "Not recorded"}</dd></div><div><dt>Sessions</dt><dd>${payload.school?.isSchool && !payload.school.inSchedule ? '<span class="school-going-note">Not in schedule</span>' : therapy.schoolGoing ? '<span class="school-going-note">School-going doctor (not scheduled here)</span>' : escapeHtml(courseLabel({sessions: therapy.sessions || 0, target: therapy.target, complete: therapy.complete}))}</dd></div></dl></li>`).join("")}</ul>` : '<p class="patient-plan-empty">No active plan recorded.</p>'}
      </section>
      <form class="preference-form" id="patientPreferencesForm">
        <fieldset class="preference-days" id="patientPreferenceDays"><legend>Preferred days</legend>
          <div class="preference-day-options">${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((label, day) => `<label class="preference-day"><input type="checkbox" value="${day}" ${(payload.preference.days || []).includes(day) ? "checked" : ""}><span>${label}</span></label>`).join("")}</div>
        </fieldset>
        <fieldset class="preference-days" id="patientPreferenceTimes"><legend><span>Preferred times</span><span class="preference-time-shortcuts"><button type="button" data-time-shortcut="morning">Morning</button><button type="button" data-time-shortcut="afternoon">Afternoon</button><button type="button" data-time-shortcut="clear">Clear</button></span></legend>
          <div class="preference-day-options preference-time-options">${(payload.startTimes || []).map((time) => `<label class="preference-day"><input type="checkbox" value="${escapeHtml(time)}" ${(payload.preference.times || []).includes(time) ? "checked" : ""}><span>${escapeHtml(preferenceTimeLabel(time))}</span></label>`).join("")}</div>
        </fieldset>
        <button class="primary-button" type="submit">Save preference</button>
      </form>
      </div>`;
    $('[data-close-patient-preferences]', drawer).addEventListener("click", closeDrawers);
    const statusAction = $("#patientStatusAction", drawer);
    statusAction.addEventListener("click", () => openPatientStatusDialog(payload.patient, () => {
      $("#patientCurrentStatus", drawer).textContent = payload.patient.active ? "Active" : "Inactive";
      statusAction.textContent = payload.patient.active ? "Mark inactive" : "Reactivate";
      renderPatientsView();
    }));
    const inSchedule = $("#patientInSchedule", drawer);
    inSchedule?.addEventListener("change", async () => {
      const wanted = inSchedule.checked;
      inSchedule.disabled = true;
      try {
        await api(`/api/patients/${payload.patient.id}/schedule`, { method: "POST", body: JSON.stringify({ inSchedule: wanted }) });
        toast(wanted ? "Added in schedule" : "Not in schedule",
          wanted ? "Scheduled again from the next plan." : "Left out from the next plan. Visits already booked stay.");
        openPatientPreferences(patient);
      } catch (error) {
        inSchedule.checked = !wanted;
        inSchedule.disabled = false;
        toast("Not saved", error.message, "error");
      }
    });
    wirePreferenceTimeShortcuts(drawer);
    $("#patientPreferencesForm", drawer).addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $('button[type="submit"]', event.currentTarget);
      button.disabled = true;
      button.textContent = "Saving…";
      try {
        const days = pickedPreferenceDays(drawer);
        const times = pickedPreferenceTimes(drawer);
        await api(`/api/patients/${patient.id}/preferences`, { method: "POST", body: JSON.stringify({ days, times }) });
        toast("Preference saved", days.length || times.length ? "The next schedules will use the picked days and times first."
          : "Preference cleared: any day, any time.");
        closeDrawers();
        await loadPatientsView();
      } catch (error) {
        toast("Couldn’t save preferences", error.message, "error");
        button.disabled = false;
        button.textContent = "Save preference";
      }
    });
  } catch (error) {
    drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Patient preferences</p><h2 id="patientPreferencesTitle">Availability unavailable</h2></div><button class="icon-button" data-close-patient-preferences aria-label="Close">${icon("close")}</button></div><div class="drawer-body">${errorState(error.message)}</div>`;
    $('[data-close-patient-preferences]', drawer).addEventListener("click", closeDrawers);
  }
}

function openPatientStatusDialog(patient, onSaved) {
  const active = !patient.active;
  let saving = false;
  let canActivate = !active;
  const dialog = document.createElement("dialog");
  dialog.className = "patient-status-dialog";
  dialog.setAttribute("aria-labelledby", "patientStatusTitle");
  dialog.setAttribute("aria-describedby", "patientStatusWarning");
  dialog.innerHTML = `
    <form class="preference-form">
      <h3 id="patientStatusTitle">${active ? "Mark this patient active?" : "Mark this patient as inactive?"}</h3>
      <p id="patientStatusWarning"><strong>${escapeHtml(patient.name)}</strong> ${active
        ? "can be marked active once their details are complete."
        : "will be excluded from new scheduling. Unsent offers will be withdrawn. Review any existing offers and confirmed visits separately."}</p>
      ${active ? "" : '<label>Reason for marking inactive <textarea name="reason" rows="3" maxlength="1000" required></textarea></label>'}
      ${active ? '<section class="patient-activation-check" aria-live="polite" aria-busy="true"><p>Checking patient details…</p></section><button type="button" class="secondary-button" data-recheck-activation hidden>Check again</button>' : ''}
      <p class="patient-status-error" role="alert" hidden></p>
      <div class="patient-status-actions">
        <button type="button" class="secondary-button" data-cancel-status>Cancel</button>
        <button type="submit" class="primary-button" ${active ? 'disabled' : ''}>${active ? "Mark active" : "Mark inactive"}</button>
      </div>
    </form>`;
  const form = $("form", dialog);
  const reason = $("textarea", form);
  const cancel = $("[data-cancel-status]", form);
  const confirm = $('button[type="submit"]', form);
  const errorNote = $(".patient-status-error", form);
  const check = $(".patient-activation-check", form);
  const recheck = $("[data-recheck-activation]", form);
  async function checkActivation() {
    canActivate = false;
    confirm.disabled = true;
    recheck.disabled = true;
    check.setAttribute("aria-busy", "true");
    check.innerHTML = '<p>Checking patient details…</p>';
    try {
      const review = await api(`/api/patients/${patient.id}/activation`);
      if (!dialog.isConnected) return;
      canActivate = review.canActivate;
      check.innerHTML = review.canActivate
        ? '<p>Patient details are complete. You can mark this patient active.</p>'
        : `<strong>Cannot mark active yet</strong><ul>${review.issues.map(issue => `<li>${escapeHtml(issue)}</li>`).join('')}</ul><p>${escapeHtml(review.nextStep || 'Run the Zoho sync, then check again.')}</p>`;
      if (review.checkedAt) check.insertAdjacentHTML('beforeend', `<p class="activation-check-date">Checked from the latest Zoho sync: ${escapeHtml(new Date(review.checkedAt).toLocaleString('en-IN'))}</p>`);
      confirm.disabled = !canActivate;
    } catch (error) {
      check.textContent = 'Patient details could not be checked. Check again before marking active.';
    } finally {
      check.setAttribute("aria-busy", "false");
      recheck.hidden = false;
      recheck.disabled = false;
    }
  }
  recheck?.addEventListener("click", checkActivation);

  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  dialog.addEventListener("cancel", event => {
    if (saving) event.preventDefault();
  });
  reason?.addEventListener("input", () => reason.setCustomValidity(""));
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || (active && !canActivate)) return;
    const explanation = reason?.value.trim() ?? "";
    if (reason && !explanation) {
      reason.setCustomValidity("Enter a reason for marking this patient inactive.");
      reason.reportValidity();
      return;
    }
    confirm.disabled = cancel.disabled = true;
    saving = true;
    errorNote.hidden = true;
    let result;
    try {
      result = await api(`/api/patients/${patient.id}/status`, {
        method: "POST", body: JSON.stringify({ active, reason: explanation }),
      });
    } catch (error) {
      errorNote.textContent = error.message;
      errorNote.hidden = false;
      saving = false;
      cancel.disabled = false;
      if (active) await checkActivation();
      else confirm.disabled = false;
      return;
    }
    patient.active = result.active;
    const listedPatient = state.patients.find(item => item.id === patient.id);
    if (listedPatient) listedPatient.active = result.active;
    dialog.close();
    onSaved();
    toast(result.active ? "Patient reactivated" : "Patient marked inactive", "Scheduling status saved.");
  });

  document.body.append(dialog);
  dialog.showModal();
  (reason || cancel).focus();
  if (active) checkActivation();
}

const teamFilters = { query: "", status: "all", schoolGoing: "all", workDays: "all", department: "", location: "", shift: "" };
const TEAM_PAGE_SIZE = 30;
let teamDirectory = null;
let teamPage = 1;
let teamMatches = [];  // Clinicians the current search and filters show (all pages), for Select all.

// Status, department and location live in one Filters drawer, like the Schedule page.
function teamFilterCount() {
  return (teamFilters.status !== "all") + (teamFilters.schoolGoing !== "all") + (teamFilters.workDays !== "all") + Boolean(teamFilters.department) + Boolean(teamFilters.location) + Boolean(teamFilters.shift);
}

// Shift filter value: "" (all), "none" (no active shift, at any centre the Location filter allows),
// or "centreId:shiftId" (shiftId empty for a centre still on its original timetable).
function teamShiftKey(item) {
  return item.noShift ? "none" : `${item.locationId}:${item.shiftId ?? ""}`;
}

// Active clinicians at the location (every location when empty) with no active shift: not scheduled.
function teamNoShiftCount(location) {
  return teamDirectory.therapists.filter((item) => item.active && item.noShift && (!location || item.location === location)).length;
}

// The Shift filter follows Location, so it stays short with many centres: with no location it offers
// only "No shift (n)"; with one, that centre's shifts. Counts are active clinicians.
function teamShiftFilterOptions(location) {
  const options = [];
  if (location) {
    const ids = [...new Set(teamDirectory.therapists.filter((item) => item.location === location).map((item) => String(item.locationId)))];
    ids.forEach((id) => (teamDirectory.centreShifts?.[id] || []).forEach((option) => {
      const value = `${id}:${option.id ?? ""}`;
      const count = teamDirectory.therapists.filter((item) => item.active && teamShiftKey(item) === value).length;
      options.push({ value, name: `${option.name} (${count})` });
    }));
  }
  options.push({ value: "none", name: `No shift (${teamNoShiftCount(location)})` });
  return options;
}

function teamShiftSelectHtml(location) {
  return `<option value="">All shifts</option>${teamShiftFilterOptions(location).map((shift) => `<option value="${escapeHtml(shift.value)}">${escapeHtml(shift.name)}</option>`).join("")}`;
}

function ensureTeamFilterDrawer(departments, locations) {
  $("#teamFilterDrawer")?.remove();
  const options = (values, all) => `<option value="">${all}</option>${values.map((value) => `<option value="${escapeHtml(value)}">${escapeHtml(value)}</option>`).join("")}`;
  const drawer = document.createElement("aside");
  drawer.id = "teamFilterDrawer";
  drawer.className = "drawer filter-drawer";
  drawer.setAttribute("aria-hidden", "true");
  drawer.setAttribute("aria-labelledby", "teamFilterTitle");
  drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Clinical team</p><h2 id="teamFilterTitle">Filters</h2></div><button class="icon-button" data-close-team-filters aria-label="Close filters">${icon("close")}</button></div>
    <form id="teamFilterForm" class="drawer-body filter-form">
      <label>Status<select id="teamStatusFilter"><option value="all">All</option><option value="active">Active</option><option value="inactive">Inactive</option></select></label>
      <label>School going<select id="teamSchoolGoingFilter"><option value="all">All</option><option value="yes">School going</option><option value="no">Not school going</option></select></label>
      <label>Working days<select id="teamWorkDaysFilter"><option value="all">All</option><option value="part">Part week</option><option value="full">Full week (Mon–Sat)</option></select></label>
      <label>Department<select id="teamDepartmentFilter">${options(departments, "All departments")}</select></label>
      <label>Location<select id="teamLocationFilter">${options(locations, "All locations")}</select></label>
      <label>Shift<select id="teamShiftFilter"></select><span class="filter-hint" id="teamShiftHint">Pick a location to filter by a specific shift.</span></label>
    </form>
    <div class="drawer-footer"><button class="ghost-button" type="button" id="clearTeamFilters">Clear all</button><button class="primary-button" type="button" id="applyTeamFilters">Show clinicians</button></div>`;
  document.body.append(drawer);
  const fields = [["#teamStatusFilter", "status"], ["#teamSchoolGoingFilter", "schoolGoing"], ["#teamWorkDaysFilter", "workDays"],["#teamDepartmentFilter", "department"], ["#teamLocationFilter", "location"], ["#teamShiftFilter", "shift"]];
  // Rebuild the Shift list for a location; a shift from another centre resets to All shifts.
  const refreshShifts = (location, wanted) => {
    const select = $("#teamShiftFilter", drawer);
    select.innerHTML = teamShiftSelectHtml(location);
    select.value = teamShiftFilterOptions(location).some((option) => option.value === wanted) ? wanted : "";
    $("#teamShiftHint", drawer).hidden = Boolean(location);
  };
  const sync = () => {
    fields.forEach(([selector, key]) => { if (key !== "shift") $(selector, drawer).value = teamFilters[key]; });
    refreshShifts(teamFilters.location, teamFilters.shift);
  };
  sync();
  $("#teamLocationFilter", drawer).addEventListener("change", (event) => refreshShifts(event.target.value, $("#teamShiftFilter", drawer).value));
  drawer.syncTeamFilters = sync;
  $("[data-close-team-filters]", drawer).addEventListener("click", closeDrawers);
  $("#teamFilterForm", drawer).addEventListener("submit", (event) => event.preventDefault());
  $("#applyTeamFilters", drawer).addEventListener("click", () => {
    fields.forEach(([selector, key]) => { teamFilters[key] = $(selector, drawer).value; });
    teamPage = 1;
    closeDrawers();
    renderTeamView();
  });
  $("#clearTeamFilters", drawer).addEventListener("click", () => {
    Object.assign(teamFilters, { status: "all", schoolGoing: "all", workDays: "all", department: "", location: "", shift: "" });
    sync();
    teamPage = 1;
    renderTeamView();
  });
  return drawer;
}

async function loadTeamView() {
  const root = $("#view-team");
  root.innerHTML = `<div class="loading-state"><span class="spinner"></span>Loading clinical team…</div>`;
  try {
    const week = isoDate(startOfWeek(state.currentDate));
    teamDirectory = await api(`/api/therapists?start=${week}`);
    const departments = [...new Set(teamDirectory.therapists.map((item) => item.department))].sort((a, b) => a.localeCompare(b));
    const locations = [...new Set(teamDirectory.therapists.map((item) => item.location))].sort((a, b) => a.localeCompare(b));
    if (!departments.includes(teamFilters.department)) teamFilters.department = "";
    if (!locations.includes(teamFilters.location)) teamFilters.location = "";
    if (!teamShiftFilterOptions(teamFilters.location).some((shift) => shift.value === teamFilters.shift)) teamFilters.shift = "";
    const drawer = ensureTeamFilterDrawer(departments, locations);
    // The toolbar is built once; typing and filters only re-render the rows, so focus is never lost.
    root.innerHTML = `${pageHeading("Capacity & coverage", "Clinical team", `<button class="secondary-button" data-team-calendar>${icon("calendar")}View team calendar</button>`)}
      <div class="directory-toolbar patient-directory-toolbar">
        <label class="search-field">${icon("search")}<input id="teamSearch" type="search" placeholder="Search by clinician name or code" aria-label="Search clinicians"></label>
        <button class="secondary-button" type="button" id="teamFilterButton" aria-haspopup="dialog" aria-controls="teamFilterDrawer">${icon("filter")}Filters <span class="filter-count" id="teamFilterCount" hidden>0</span></button>
        <span class="soft-pill" id="teamMatchCount" role="status" aria-live="polite"></span>
        ${mainWorkflowWorkspace ? zohoRefreshControls("team") : ""}
      </div>
      <div class="team-noshift-banner" id="teamNoShiftBanner" role="status" hidden></div>
      <div class="team-bulk-bar" id="teamBulkBar" role="region" aria-label="Selected clinicians" hidden></div>
      <div class="table-shell patient-directory-table"><table class="data-table"><thead><tr><th class="team-pick-cell"><input type="checkbox" id="teamPickAll" aria-label="Select all clinicians shown"></th><th>Clinician</th><th>Department</th><th>Location</th><th>Shift</th><th>Weekly workload</th><th>Status</th></tr></thead><tbody></tbody></table>
      <div class="table-footer"><span id="teamFooter"></span><div><button class="ghost-button" id="teamPrev">Previous</button><button class="ghost-button" id="teamNext">Next</button></div></div></div>`;
    $("#teamSearch", root).value = teamFilters.query;
    $("#teamSearch", root).addEventListener("input", (event) => { teamFilters.query = event.target.value; teamPage = 1; renderTeamView(); });
    $("#teamFilterButton", root).addEventListener("click", () => { drawer.syncTeamFilters(); openDrawer("teamFilterDrawer"); });
    $("#teamPrev", root).addEventListener("click", () => { teamPage--; renderTeamView(); });
    $("#teamNext", root).addEventListener("click", () => { teamPage++; renderTeamView(); });
    // Select all = every clinician the search and filters show, on every page.
    $("#teamPickAll", root).addEventListener("change", (event) => {
      teamMatches.forEach((item) => { if (event.target.checked) teamSelection.add(item.id); else teamSelection.delete(item.id); });
      renderTeamView();
    });
    // "Show them" on the No shift banner: list exactly the active clinicians the banner counts.
    // The search and department filters are cleared so the list never comes up empty; location stays.
    $("#teamNoShiftBanner", root).addEventListener("click", (event) => {
      if (!event.target.closest("[data-show-no-shift]")) return;
      Object.assign(teamFilters, { shift: "none", status: "active", query: "", department: "" });
      $("#teamSearch", root).value = "";
      teamPage = 1;
      renderTeamView();
    });
    $('[data-team-calendar]', root).addEventListener("click", () => setView("schedule"));
    if ($("[data-zoho-refresh]", root)) {
      $("[data-zoho-refresh]", root).addEventListener("click", confirmZohoRefresh);
      pollZohoRefresh(false);  // Show the last refresh, or resume watching one already running.
    }
    renderTeamView();
  } catch (error) { root.innerHTML = errorState(error.message); }
}

function openTherapistStatusDialog(therapist, onSaved) {
  const active = !therapist.active;
  let saving = false;
  const dialog = document.createElement("dialog");
  dialog.className = "patient-status-dialog";
  dialog.setAttribute("aria-labelledby", "therapistStatusTitle");
  dialog.setAttribute("aria-describedby", "therapistStatusWarning");
  dialog.innerHTML = `
    <form class="preference-form">
      <h3 id="therapistStatusTitle">${active ? "Mark this clinician active?" : "Mark this clinician as inactive?"}</h3>
      <p id="therapistStatusWarning"><strong>${escapeHtml(therapist.name)}</strong> ${active
        ? "will be included when new sessions are scheduled."
        : "will get no new sessions. Visits already booked stay on the calendar for you to review."}</p>
      ${active ? "" : '<label>Reason for marking inactive <textarea name="reason" rows="3" maxlength="1000" required></textarea></label>'}
      <p class="patient-status-error" role="alert" hidden></p>
      <div class="patient-status-actions">
        <button type="button" class="secondary-button" data-cancel-status>Cancel</button>
        <button type="submit" class="primary-button">${active ? "Mark active" : "Mark inactive"}</button>
      </div>
    </form>`;
  const form = $("form", dialog);
  const reason = $("textarea", form);
  const cancel = $("[data-cancel-status]", form);
  const confirm = $('button[type="submit"]', form);
  const errorNote = $(".patient-status-error", form);
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  reason?.addEventListener("input", () => reason.setCustomValidity(""));
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving) return;
    const explanation = reason?.value.trim() ?? "";
    if (reason && !explanation) {
      reason.setCustomValidity("Enter a reason for marking this clinician inactive.");
      reason.reportValidity();
      return;
    }
    confirm.disabled = cancel.disabled = true;
    saving = true;
    errorNote.hidden = true;
    let result;
    try {
      result = await api(`/api/therapists/${therapist.id}/status`, {
        method: "POST", body: JSON.stringify({ active, reason: explanation }),
      });
    } catch (error) {
      errorNote.textContent = error.message;
      errorNote.hidden = false;
      saving = false;
      confirm.disabled = cancel.disabled = false;
      return;
    }
    therapist.active = result.active;
    // Keep the calendar's clinician list in step without a reload.
    const scheduled = state.schedule?.therapists?.find(item => item.id === therapist.id);
    if (scheduled) scheduled.active = result.active;
    dialog.close();
    onSaved();
    const kept = result.upcomingBookings || 0;
    toast(result.active ? "Clinician marked active" : "Clinician marked inactive",
      !result.active && kept ? `${kept} upcoming visit${kept === 1 ? " is" : "s are"} still booked. Review ${kept === 1 ? "it" : "them"} in the calendar.` : "Scheduling status saved.");
  });
  document.body.append(dialog);
  dialog.showModal();
  (reason || cancel).focus();
}

function teamWorkload({ appointments, capacity, outsideWorkHours = 0 }) {
  const percent = capacity > 0 ? Math.round(appointments * 100 / capacity) : null;
  const warning = outsideWorkHours
    ? `<small class="team-hours-note">${outsideWorkHours} outside working hours</small>` : "";
  return `<div class="team-workload">
    <div><span>${appointments} / ${capacity ?? "—"}</span><strong>${percent === null ? "—" : percent + "%"}</strong></div>
    <div class="progress-track" aria-hidden="true"><div class="progress-fill" style="width:${Math.min(100, percent ?? 0)}%"></div></div>
    ${warning}</div>`;
}

function renderTeamView() {
  const root = $("#view-team");
  if (!teamDirectory || !$("#teamSearch", root)) return;
  const query = searchKey(teamFilters.query);
  const matches = teamDirectory.therapists.filter((item) =>
    (!query || searchKey(`${item.name} ${item.code}`).includes(query)) &&
    (teamFilters.status === "all" || item.active === (teamFilters.status === "active")) &&
    (teamFilters.schoolGoing === "all" || Boolean(item.schoolGoing) === (teamFilters.schoolGoing === "yes")) &&
    (teamFilters.workDays === "all" || (therapistWorkDays(item).length < 6) === (teamFilters.workDays === "part")) &&
    (!teamFilters.department || item.department === teamFilters.department) &&
    (!teamFilters.location || item.location === teamFilters.location) &&
    (!teamFilters.shift || teamShiftKey(item) === teamFilters.shift));
  teamMatches = matches;
  syncTeamPickAll();
  const pages = Math.max(1, Math.ceil(matches.length / TEAM_PAGE_SIZE));
  teamPage = Math.max(1, Math.min(teamPage, pages));
  const start = (teamPage - 1) * TEAM_PAGE_SIZE;
  const rows = matches.slice(start, start + TEAM_PAGE_SIZE);
  const filters = teamFilterCount();
  $("#teamFilterCount", root).hidden = filters === 0;
  $("#teamFilterCount", root).textContent = filters;
  $("#teamMatchCount", root).textContent = `${matches.length.toLocaleString("en-IN")} clinician${matches.length === 1 ? "" : "s"}`;
  // Banner while active clinicians (at the chosen location) have no shift; hidden at 0 or once they are listed.
  const unassigned = teamNoShiftCount(teamFilters.location);
  const banner = $("#teamNoShiftBanner", root);
  banner.hidden = !unassigned || teamFilters.shift === "none";
  if (!banner.hidden) {
    banner.innerHTML = `<span aria-hidden="true">⚠</span><span><strong>${unassigned} clinician${unassigned === 1 ? "" : "s"}</strong>${teamFilters.location ? ` at ${escapeHtml(teamFilters.location)}` : ""} ${unassigned === 1 ? "has" : "have"} no shift and won't be scheduled.</span><button class="team-noshift-link" type="button" data-show-no-shift>Show them</button>`;
  }
  $("#teamFooter", root).textContent = `Showing ${matches.length ? start + 1 : 0}–${Math.min(start + TEAM_PAGE_SIZE, matches.length)} of ${matches.length.toLocaleString("en-IN")} · week of ${formatDate(parseLocalDate(teamDirectory.weekStart), { day: "numeric", month: "long", year: "numeric" })}`;
  $("#teamPrev", root).disabled = teamPage === 1;
  $("#teamNext", root).disabled = teamPage === pages;
  $("tbody", root).innerHTML = rows.length ? rows.map((item) => { return `<tr data-open-therapist="${item.id}"><td class="team-pick-cell"><input type="checkbox" data-team-pick="${item.id}" ${teamSelection.has(item.id) ? "checked" : ""} aria-label="Select ${escapeHtml(item.name)}"></td><td><button type="button" class="patient-open-button person-cell" data-therapist-details="${item.id}" aria-label="Open details for ${escapeHtml(item.name)}"><span class="avatar">${escapeHtml(initials(item.name))}</span><span><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.code)}</small>${item.schoolGoing ? '<span class="school-going-tag">School going</span>' : ""}${therapistWorkDays(item).length < 6 ? `<span class="work-days-tag">${escapeHtml(workDaysLabel(therapistWorkDays(item)))}</span>` : ""}</span></button></td><td>${escapeHtml(item.department)}</td><td>${escapeHtml(item.location)}</td><td class="team-shift-cell">${teamShiftCell(item)}</td><td>${teamWorkload(item)}</td><td><button class="status-pill patient-status-button ${item.active ? "status-confirmed" : "status-needs_rescheduling"}" type="button" data-therapist-status="${item.id}" aria-haspopup="dialog" aria-label="${item.active ? "Active" : "Inactive"} — change scheduling status for ${escapeHtml(item.name)}">${item.active ? "Active" : "Inactive"} ${icon("chevron-right")}</button></td></tr>`; }).join("")
    : '<tr><td colspan="7">No clinicians match your search and filters.</td></tr>';
  bindTeamShiftControls(root, rows);
  $$("[data-therapist-status]", root).forEach(button => button.addEventListener("click", () => {
    const therapist = rows.find(item => String(item.id) === button.dataset.therapistStatus);
    if (!therapist) return;
    openTherapistStatusDialog(therapist, async () => {
      await loadTeamView();
      ($(`[data-therapist-status="${therapist.id}"]`, root) || $("#teamSearch", root))?.focus();
    });
  }));
  $$("[data-therapist-details]", root).forEach(button => button.addEventListener("click", () => {
    const therapist = rows.find(item => String(item.id) === button.dataset.therapistDetails);
    if (therapist) openTherapistDetails(therapist);
  }));
  $$("[data-open-therapist]", root).forEach(row => row.addEventListener("click", event => {
    if (event.target.closest("button, a, input, select, textarea, label")) return;
    const therapist = rows.find(item => String(item.id) === row.dataset.openTherapist);
    if (therapist) openTherapistDetails(therapist);
  }));
}

// Clinician panel (right side): scheduling status, working days and the "School going" setting.
const WORK_DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

function therapistWorkDays(therapist) {
  return Array.isArray(therapist.workDays) && therapist.workDays.length ? therapist.workDays : [0, 1, 2, 3, 4, 5];
}

function workDaysLabel(days) {
  return days.map((day) => WORK_DAY_LABELS[day]).join(" · ");
}

function ensureTherapistDetailsDrawer() {
  let drawer = $("#therapistDetailsDrawer");
  if (drawer) return drawer;
  drawer = document.createElement("aside");
  drawer.id = "therapistDetailsDrawer";
  drawer.className = "drawer";
  drawer.setAttribute("aria-hidden", "true");
  drawer.setAttribute("aria-labelledby", "therapistDetailsTitle");
  document.body.append(drawer);
  return drawer;
}

function openTherapistDetails(therapist) {
  const drawer = ensureTherapistDetailsDrawer();
  const paint = () => {
    drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Clinician</p><h2 id="therapistDetailsTitle">${escapeHtml(therapist.name)}</h2><p>${escapeHtml(therapist.code)}</p></div><button class="icon-button" data-close-therapist-details aria-label="Close">${icon("close")}</button></div>
      <div class="drawer-body">
        <dl class="therapist-details-facts">
          <div><dt>Department</dt><dd>${escapeHtml(therapist.department)}</dd></div>
          <div><dt>Location</dt><dd>${escapeHtml(therapist.location)}</dd></div>
          <div><dt>Shift</dt><dd>${escapeHtml(therapist.shiftName || "Regular Shift")}</dd></div>
        </dl>
        <section class="patient-status-editor" aria-label="Scheduling status">
          <div><h3>Scheduling status</h3><span id="therapistCurrentStatus">${therapist.active ? "Active" : "Inactive"}</span></div>
          <button class="secondary-button" id="therapistStatusAction" type="button">${therapist.active ? "Mark inactive" : "Mark active"}</button>
        </section>
        <form class="preference-form school-going-form" id="therapistSchoolGoingForm">
          <fieldset class="preference-days" id="therapistWorkDays"><legend>Working days</legend>
            <div class="preference-day-options">${WORK_DAY_LABELS.map((label, day) => `<label class="preference-day"><input type="checkbox" value="${day}" ${therapistWorkDays(therapist).includes(day) ? "checked" : ""}><span>${label}</span></label>`).join("")}</div>
          </fieldset>
          <label class="school-going-toggle"><input type="checkbox" name="schoolGoing" ${therapist.schoolGoing ? "checked" : ""}><span><strong>School going</strong></span></label>
          <p class="patient-status-error" role="alert" hidden></p>
          <button class="primary-button" type="submit">Save</button>
        </form>
      </div>`;
    $("[data-close-therapist-details]", drawer).addEventListener("click", closeDrawers);
    $("#therapistStatusAction", drawer).addEventListener("click", () => openTherapistStatusDialog(therapist, () => {
      renderTeamView();
      paint();
    }));
    const form = $("#therapistSchoolGoingForm", drawer);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $('button[type="submit"]', form);
      const errorNote = $(".patient-status-error", form);
      const schoolGoing = form.elements.schoolGoing.checked;
      const days = $$("#therapistWorkDays input:checked", form).map((input) => Number(input.value));
      if (!days.length) {
        errorNote.textContent = "Tick at least one working day.";
        errorNote.hidden = false;
        return;
      }
      const daysChanged = days.join(",") !== therapistWorkDays(therapist).join(",");
      const schoolChanged = schoolGoing !== Boolean(therapist.schoolGoing);
      if (!daysChanged && !schoolChanged) { closeDrawers(); return; }
      button.disabled = true;
      button.textContent = "Saving…";
      errorNote.hidden = true;
      try {
        if (daysChanged) {
          const saved = await api(`/api/therapists/${therapist.id}/work-days`, {
            method: "POST", body: JSON.stringify({ days }),
          });
          therapist.workDays = saved.workDays;
        }
        if (schoolChanged) {
          const result = await api(`/api/therapists/${therapist.id}/school-going`, {
            method: "POST", body: JSON.stringify({ schoolGoing }),
          });
          therapist.schoolGoing = result.schoolGoing;
        }
        if (daysChanged) await loadTeamView();
        else renderTeamView();
        toast("Clinician saved", [
          daysChanged ? `Working days: ${workDaysLabel(therapist.workDays)}. New plans book them only on these days.` : "",
          schoolChanged ? (therapist.schoolGoing ? "Marked school going: not scheduled from the next plan." : "No longer school going: scheduled again from the next plan.") : "",
        ].filter(Boolean).join(" "));
        closeDrawers();
      } catch (error) {
        errorNote.textContent = error.message;
        errorNote.hidden = false;
        button.disabled = false;
        button.textContent = "Save";
      }
    });
  };
  paint();
  openDrawer("therapistDetailsDrawer");
}

// ---------------------------------------------------------------------------
// Shifts: centre timetables, assigning clinicians, and the shared confirmations.
// ---------------------------------------------------------------------------

// The start times a visit at this centre can use (its shifts' sessions), in clock order.
function centreSessionChoices(locationId) {
  const ids = state.schedule?.centreSessions?.[String(locationId)] || state.schedule?.defaultSessions || [];
  const byId = new Map((state.schedule?.sessions || []).map((session) => [session.id, session]));
  return ids.map((id) => byId.get(id)).filter(Boolean);
}

function formatClock(value) {
  const [hours, minutes] = String(value).split(":").map(Number);
  return `${hours % 12 || 12}:${String(minutes).padStart(2, "0")} ${hours < 12 ? "AM" : "PM"}`;
}

// Ask before saving a change that leaves upcoming bookings outside a clinician's shift.
function confirmAffectedBookings(error) {
  const details = error.details || {};
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    dialog.className = "patient-status-dialog shift-affected-dialog";
    const listed = (details.affected || []).slice(0, 8);
    const rows = listed.map((item) => `<li><strong>${escapeHtml(formatDate(parseLocalDate(item.date), { day: "numeric", month: "short" }))} · ${escapeHtml(item.time)}</strong> ${escapeHtml(item.clinician)} · ${escapeHtml(item.patientCode)}${item.clashesWith?.length ? `<span class="shift-clash">Overlaps new ${escapeHtml(item.clashesWith.join(", "))}: not booked then that day</span>` : ""}${item.splitVisit ? `<span class="shift-clash">Back-to-back visit would be split by a lunch break or gap</span>` : ""}</li>`).join("");
    const more = (details.affectedCount || 0) - listed.length;
    const list = rows || more > 0 ? `<ul class="shift-affected-list">${rows}${more > 0 ? `<li>and ${more} more</li>` : ""}</ul>` : "";
    dialog.innerHTML = `<form method="dialog" class="shift-affected-form"><h3>${escapeHtml(details.title || "Bookings affected by this change")}</h3>${String(error.message).split("\n").map((line) => `<p>${escapeHtml(line)}</p>`).join("")}${list}<div class="dialog-actions"><button class="ghost-button" value="cancel" type="submit">${escapeHtml(details.cancelLabel || "Cancel")}</button><button class="primary-button" value="ok" type="submit">${escapeHtml(details.confirmLabel || "Save anyway")}</button></div></form>`;
    document.body.append(dialog);
    // Settle from the button itself (the dialog's own close event is not fired reliably everywhere).
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      resolve(ok);
      if (dialog.open) dialog.close();
      dialog.remove();
    };
    $$("button[value]", dialog).forEach((button) => button.addEventListener("click", (event) => {
      event.preventDefault();
      finish(button.value === "ok");
    }));
    dialog.addEventListener("cancel", () => finish(false));
    dialog.addEventListener("close", () => finish(dialog.returnValue === "ok"));
    dialog.showModal();
  });
}

// POST a shift change; if bookings are affected, confirm and resend with acknowledgement.
async function postShiftChange(path, body) {
  try {
    return await api(path, { method: "POST", body: JSON.stringify(body) });
  } catch (error) {
    if (error.status === 409 && error.details?.needsAcknowledgement) {
      if (!(await confirmAffectedBookings(error))) return null;
      return api(path, { method: "POST", body: JSON.stringify({ ...body, acknowledgeAffected: true }) });
    }
    throw error;
  }
}

async function assignTherapistShift(therapistIds, shiftId) {
  try {
    const result = await postShiftChange("/api/therapists/shift", { therapistIds, shiftId: shiftId === "" ? null : Number(shiftId) });
    if (!result) return false;
    const kept = result.affected ? ` ${result.affected} existing booking${result.affected === 1 ? "" : "s"} kept as booked.` : "";
    toast("Shift updated", `${result.assigned} clinician${result.assigned === 1 ? "" : "s"} now on ${result.shiftName}.${kept}`);
    return true;
  } catch (error) {
    toast("Couldn’t change the shift", error.message, "error");
    return false;
  }
}

function teamShiftCell(item) {
  const options = teamDirectory.centreShifts?.[String(item.locationId)] || [{ id: null, name: item.shiftName, isDefault: true }];
  if (options.length < 2) return `<span class="shift-name">${escapeHtml(item.shiftName)}</span>`;
  const select = `<select class="shift-select" data-therapist-shift="${item.id}" aria-label="Shift for ${escapeHtml(item.name)}">${options.map((option) => `<option value="${option.id ?? ""}" ${String(option.id ?? "") === String(item.shiftId ?? "") ? "selected" : ""}>${escapeHtml(option.name)}</option>`).join("")}</select>`;
  return select + (item.shiftNeedsCheck ? `<span class="shift-check" title="New clinician on the default shift. Check their shift.">Check shift</span>` : "");
}

const teamSelection = new Set();

// Header box: ticked when every clinician shown is selected, part-ticked when some are.
function syncTeamPickAll() {
  const pickAll = $("#teamPickAll");
  if (!pickAll) return;
  const picked = teamMatches.filter((item) => teamSelection.has(item.id)).length;
  pickAll.checked = Boolean(teamMatches.length) && picked === teamMatches.length;
  pickAll.indeterminate = picked > 0 && picked < teamMatches.length;
  pickAll.disabled = !teamMatches.length;
}

function bindTeamShiftControls(root, rows) {
  $$("[data-therapist-shift]", root).forEach((select) => select.addEventListener("change", async () => {
    const therapist = rows.find((item) => String(item.id) === select.dataset.therapistShift);
    select.disabled = true;
    const done = await assignTherapistShift([therapist.id], select.value);
    if (done) await loadTeamView(); else { select.value = String(therapist.shiftId ?? ""); select.disabled = false; }
  }));
  $$("[data-team-pick]", root).forEach((box) => box.addEventListener("change", () => {
    if (box.checked) teamSelection.add(Number(box.dataset.teamPick)); else teamSelection.delete(Number(box.dataset.teamPick));
    syncTeamPickAll();
    renderTeamBulkBar();
  }));
  renderTeamBulkBar();
}

// Bulk assign: tick clinicians of one centre, pick a shift, apply.
function renderTeamBulkBar() {
  const bar = $("#teamBulkBar");
  if (!bar || !teamDirectory) return;
  const picked = teamDirectory.therapists.filter((item) => teamSelection.has(item.id));
  bar.hidden = !picked.length;
  if (!picked.length) return;
  const centres = [...new Set(picked.map((item) => item.locationId))];
  const options = centres.length === 1 ? (teamDirectory.centreShifts?.[String(centres[0])] || []) : [];
  const assign = centres.length > 1
    ? `<span class="fine-print">Pick clinicians from one centre to assign a shift together.</span>`
    : `<label>Move to<select id="teamBulkShift">${options.map((option) => `<option value="${option.id ?? ""}">${escapeHtml(option.name)}</option>`).join("")}</select></label><button class="primary-button" type="button" id="teamBulkApply">Assign shift</button>`;
  bar.innerHTML = `<span><strong>${picked.length}</strong> selected</span>${assign}<button class="ghost-button" type="button" id="teamBulkClear">Clear</button>`;
  $("#teamBulkClear", bar).addEventListener("click", () => { teamSelection.clear(); renderTeamView(); });
  $("#teamBulkApply", bar)?.addEventListener("click", async () => {
    const button = $("#teamBulkApply", bar);
    button.disabled = true;
    if (await assignTherapistShift([...teamSelection], $("#teamBulkShift", bar).value)) { teamSelection.clear(); await loadTeamView(); }
    else button.disabled = false;
  });
}

// ---- Meetings ------------------------------------------------------------------

const meetingWeekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
let meetingsRequest = 0;

function meetingTime(item) {
  return `${formatClock(item.start)} – ${formatClock(item.end)}`;
}

async function loadMeetingsView() {
  const root = $("#view-meetings");
  const request = ++meetingsRequest;
  root.innerHTML = '<div class="loading-state"><span class="spinner"></span>Loading meetings…</div>';
  try {
    const suffix = state.shiftLocation ? `?location=${encodeURIComponent(state.shiftLocation)}` : "";
    const data = await api(`/api/meetings${suffix}`);
    if (request !== meetingsRequest || state.activeView !== "meetings") return;
    state.shiftLocation = String(data.locationId ?? "");
    renderMeetingsView(data);
  } catch (error) {
    if (request === meetingsRequest) root.innerHTML = errorState(error.message);
  }
}

function renderMeetingsView(data) {
  const root = $("#view-meetings");
  const centrePicker = data.locations.length ? `<div class="shift-centre-picker meetings-centre"><label for="meetingCentre">Centre</label>
    <select id="meetingCentre">${data.locations.map((location) => `<option value="${location.id}" ${location.id === data.locationId ? "selected" : ""}>${escapeHtml(location.name)}</option>`).join("")}</select></div>` : "";
  root.innerHTML = pageHeading("", "Meetings", centrePicker);
  $("h1", root).id = "meetingsTitle";
  if (!data.locations.length) {
    root.insertAdjacentHTML("beforeend", '<p class="panel panel-body">No active centres are available.</p>');
    return;
  }

  const rows = data.meetings.map((item, index) => {
    const day = meetingWeekdays[item.weekday];
    const time = meetingTime(item);
    const next = item.firstConflictDate && formatDate(parseLocalDate(item.firstConflictDate), { day: "numeric", month: "short" });
    const conflict = item.conflictCount ? `<span class="meeting-conflict">${item.conflictCount} already booked · next on ${escapeHtml(next)}</span>` : "";
    return `<li><div><strong>${escapeHtml(day)}</strong><span>${escapeHtml(time)}</span>
      ${item.inCurrentShifts ? "" : '<span>Outside current shifts</span>'}${conflict}</div>
      <button class="secondary-button compact-button" type="button" data-remove-meeting="${index}" aria-label="Remove ${escapeHtml(day)} meeting at ${escapeHtml(time)}">Remove</button></li>`;
  }).join("");
  root.insertAdjacentHTML("beforeend", `<p class="meeting-error" id="meetingError" role="alert" hidden></p>
    <div class="shifts-layout">
      <section class="panel" aria-labelledby="addMeetingTitle">
        <div class="panel-header"><h2 id="addMeetingTitle">Add a weekly meeting</h2></div>
        <form class="panel-body meeting-form" id="meetingForm">
          <p>The scheduler reserves this time for all clinicians at this centre.</p>
          <div class="meeting-field"><label for="meetingWeekday">Day</label><select id="meetingWeekday" required><option value="">Choose a day</option>${meetingWeekdays.map((day, index) => `<option value="${index}">${day}</option>`).join("")}</select></div>
          <div class="meeting-field"><label for="meetingSlot">Therapy slot</label><select id="meetingSlot" required disabled></select></div>
          <button class="primary-button" type="submit" disabled>${icon("plus")}Save meeting</button>
        </form>
      </section>
      <section class="panel" aria-labelledby="weeklyMeetingsTitle">
        <div class="panel-header"><div><h2 id="weeklyMeetingsTitle">Weekly meetings</h2><p>Appointments already booked in these slots stay on the schedule for staff to review.</p></div></div>
        ${rows ? `<ul class="meeting-list">${rows}</ul>` : '<p class="panel-body meeting-empty">No weekly meetings at this centre yet.</p>'}
      </section>
    </div>`);

  const centre = $("#meetingCentre", root);
  const form = $("#meetingForm", root);
  const weekday = $("#meetingWeekday", form);
  const slot = $("#meetingSlot", form);
  const submit = $('button[type="submit"]', form);
  const removeButtons = $$('[data-remove-meeting]', root);
  const errorNote = $("#meetingError", root);
  const updateSlots = () => {
    const booked = new Set(data.meetings.filter((item) => String(item.weekday) === weekday.value).map((item) => item.slot));
    const choices = weekday.value === "" ? [] : data.sessions.filter((session) => !booked.has(session.slot));
    const prompt = !data.sessions.length ? "No active therapy slots" : weekday.value === "" ? "Choose a day first"
      : choices.length ? "Choose a therapy slot" : "All slots reserved for this day";
    slot.innerHTML = `<option value="">${prompt}</option>${choices.map((item) => `<option value="${item.slot}">${escapeHtml(meetingTime(item))}</option>`).join("")}`;
    slot.disabled = !choices.length;
    submit.disabled = true;
  };
  const save = async (remove, day, time) => {
    const controls = [centre, weekday, slot, submit, ...removeButtons];
    const disabled = controls.map((item) => item.disabled);
    controls.forEach((item) => { item.disabled = true; });
    errorNote.hidden = true;
    try {
      const result = await api(remove ? "/api/meetings/remove" : "/api/meetings", {
        method: "POST", body: JSON.stringify({ locationId: data.locationId, weekday: day, slot: time }),
      });
      const label = meetingTime(data.sessions.find((item) => item.slot === time)
        || data.meetings.find((item) => item.slot === time && item.weekday === day));
      toast(remove ? "Meeting removed" : "Meeting saved", `${meetingWeekdays[day]} · ${label}`);
      if (state.activeView === "meetings" && form.isConnected) {
        renderMeetingsView(result);
        $("#meetingWeekday", root).focus();
      }
      if (state.overview) await loadSchedule();
    } catch (error) {
      errorNote.textContent = error.message;
      errorNote.hidden = false;
    } finally {
      controls.forEach((item, index) => { item.disabled = disabled[index]; });
    }
  };

  centre.addEventListener("change", () => {
    state.shiftLocation = centre.value;
    loadMeetingsView();
  });
  weekday.addEventListener("change", updateSlots);
  slot.addEventListener("change", () => { submit.disabled = !slot.value; });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!submit.disabled) save(false, Number(weekday.value), Number(slot.value));
  });
  removeButtons.forEach((button) => button.addEventListener("click", () => {
    const meeting = data.meetings[Number(button.dataset.removeMeeting)];
    save(true, meeting.weekday, meeting.slot);
  }));
  weekday.disabled = !data.sessions.length;
  updateSlots();
}

// ---- Holidays ------------------------------------------------------------------

let holidaysRequest = 0;

async function loadHolidaysView() {
  const root = $("#view-holidays");
  const request = ++holidaysRequest;
  Object.assign(holidayView, { month: "", day: "", tick: null });  // Always open on today's month.
  root.innerHTML = '<div class="loading-state"><span class="spinner"></span>Loading holidays…</div>';
  try {
    const data = await api("/api/holidays");
    if (request === holidaysRequest && state.activeView === "holidays") renderHolidaysView(data);
  } catch (error) {
    if (request === holidaysRequest) root.innerHTML = errorState(error.message);
  }
}

// The month on show ("2027-01"), the date picked in the calendar or the form, and the date check.
const holidayView = { month: "", day: "", tick: null };
const indiaToday = () => new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
// A page left open overnight moves to the new day (and month) by itself.
window.setInterval(() => holidayView.tick?.(), 30000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) holidayView.tick?.(); });

function renderHolidaysView(data) {
  const root = $("#view-holidays");
  const today = parseLocalDate(data.today);
  const longDate = (value) => formatDate(parseLocalDate(value), { weekday: "short", day: "numeric", month: "short", year: "numeric" });
  if (!holidayView.month) holidayView.month = data.today.slice(0, 7);
  root.innerHTML = `${pageHeading("", "Holidays")}
    <p class="meeting-error" id="holidayError" role="alert" hidden></p>
    <div class="shifts-layout">
      <section class="panel" aria-labelledby="addHolidayTitle">
        <div class="panel-header"><h2 id="addHolidayTitle">Add a holiday</h2></div>
        <form class="panel-body meeting-form" id="holidayForm">
          <div class="meeting-field"><label for="holidayDate">Date</label><input type="date" id="holidayDate" min="${isoDate(addDays(today, 1))}" value="${holidayView.day}" required></div>
          <div class="meeting-field"><label for="holidayName">Name</label><input type="text" id="holidayName" maxlength="80" placeholder="For example, Republic Day" required></div>
          <div class="meeting-field"><label for="holidayCentre">Centre</label><select id="holidayCentre"><option value="">All centres</option>${data.locations.map((item) => `<option value="${item.id}">${escapeHtml(item.name)}</option>`).join("")}</select></div>
          <button class="primary-button" type="submit">${icon("plus")}Save holiday</button>
        </form>
      </section>
      <section class="panel holiday-panel" aria-labelledby="holidayMonthTitle">
        <div class="panel-header"><h2 id="holidayMonthTitle" aria-live="polite"></h2>
          <div class="holiday-nav">
            <button type="button" class="secondary-button compact-button" data-today>Today</button>
            <button type="button" class="icon-button" data-month="-1" aria-label="Previous month">${icon("chevron-left")}</button>
            <input type="month" id="holidayMonth" aria-label="Go to month">
            <button type="button" class="icon-button" data-month="1" aria-label="Next month">${icon("chevron-right")}</button>
          </div></div>
        <div id="holidayMonthGrid"></div>
        <div id="holidayDay" class="holiday-day" aria-live="polite"></div>
      </section>
    </div>`;
  $("h1", root).id = "holidaysTitle";
  const form = $("#holidayForm", root);
  const dateInput = $("#holidayDate", form);
  const errorNote = $("#holidayError", root);

  const save = async (path, body, done) => {
    const buttons = $$("button", root);
    const disabled = buttons.map((button) => button.disabled);
    buttons.forEach((button) => { button.disabled = true; });
    errorNote.hidden = true;
    try {
      let result = await api(path, { method: "POST", body: JSON.stringify(body) });
      if (result.confirmationRequired) {
        const count = result.sessions;
        const proceed = await confirmAffectedBookings({
          details: { title: `Cancel ${count} scheduled session${count === 1 ? "" : "s"}?`, cancelLabel: "Go back", confirmLabel: "Cancel all and save holiday" },
          message: `${done[1]} · ${body.name}\nPending offers and reminders will stop. The weekly timetable stays the same. Removing this holiday later will not restore these sessions.\nWith WhatsApp enabled, cancellation notices go out at 11 AM the day before, or shortly after saving if later. If paused, notify families directly.`,
        });
        if (!proceed || !form.isConnected) return;
        result = await api(path, { method: "POST", body: JSON.stringify({ ...body, confirmCancellation: result.key }) });
        done[0] = `Holiday saved · ${count} session${count === 1 ? "" : "s"} cancelled`;
      }
      toast(...done);
      if (state.activeView === "holidays") renderHolidaysView(result);
      if (state.overview) await loadSchedule();
    } catch (error) {
      errorNote.textContent = error.message;
      errorNote.hidden = false;
    } finally {
      buttons.forEach((button, index) => { button.disabled = disabled[index]; });
    }
  };

  const drawDay = () => {
    const day = holidayView.day;
    const items = data.holidays.filter((item) => item.date === day);
    $("#holidayDay", root).innerHTML = !day ? "<p>Click a date to add a holiday or see its details.</p>"
      : `<h3>${escapeHtml(longDate(day))}</h3>${items.length ? `<ul class="meeting-list">${items.map((item) => `<li><div><strong>${escapeHtml(item.name)}</strong><span>${escapeHtml(item.centre)}</span>
          ${item.visits && !item.past ? `<span class="meeting-conflict">${item.visits} visit${item.visits === 1 ? " is" : "s are"} already on the calendar. Cancel ${item.visits === 1 ? "it" : "them"} if the centre is closed.</span>` : ""}</div>
          ${item.past ? "" : `<button class="secondary-button compact-button" type="button" data-remove-holiday="${item.id}" aria-label="Remove ${escapeHtml(item.name)}, ${escapeHtml(item.centre)}">Remove</button>`}</li>`).join("")}</ul>`
        : `<p>${parseLocalDate(day).getDay() === 0 ? "Closed every Sunday." : day > data.today ? "No holiday. Enter a name in the form to add one." : "No holiday."}</p>`}`;
  };

  const drawMonth = () => {
    const [year, month] = holidayView.month.split("-").map(Number);
    const first = new Date(year, month - 1, 1);
    $("#holidayMonthTitle", root).textContent = formatDate(first, { month: "long", year: "numeric" });
    $("#holidayMonth", root).value = holidayView.month;
    const blanks = (first.getDay() + 6) % 7;  // Weeks start on Monday.
    const total = new Date(year, month, 0).getDate();
    const cells = Array.from({ length: total }, (_, index) => {
      const date = new Date(year, month - 1, index + 1);
      const day = isoDate(date);
      const items = data.holidays.filter((item) => item.date === day);
      const everywhere = items.some((item) => item.locationId === null);
      const sunday = date.getDay() === 0;
      const reason = items.map((item) => `<span class="holiday-reason">${escapeHtml(item.name)}</span>${item.locationId === null ? "" : `<span class="holiday-where">${escapeHtml(item.centre)}</span>`}`).join("");
      const spoken = `${longDate(day)}${items.length ? `, holiday: ${items.map((item) => `${item.name}, ${item.centre}`).join("; ")}` : sunday ? ", closed" : ""}`;
      return `<button type="button" data-holiday-day="${day}" class="${[items.length ? "is-holiday" : "", items.length && !everywhere ? "is-one-centre" : "", sunday ? "is-sunday" : "", day === data.today ? "is-today" : "", day < data.today ? "is-past" : ""].filter(Boolean).join(" ")}" ${day === data.today ? 'aria-current="date"' : ""}
        aria-pressed="${day === holidayView.day}" aria-label="${escapeHtml(spoken)}" title="${escapeHtml(spoken)}"><strong>${index + 1}</strong>${reason || (sunday ? '<span class="holiday-where">Closed</span>' : "")}</button>`;
    });
    $("#holidayMonthGrid", root).innerHTML = `<div class="holiday-grid">${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((name) => `<div class="holiday-weekday">${name}</div>`).join("")}${'<div class="holiday-blank"></div>'.repeat(blanks)}${cells.join("")}</div>`;
  };

  $("#holidayMonthGrid", root).addEventListener("click", (event) => {
    const button = event.target.closest("[data-holiday-day]");
    if (!button) return;
    const day = button.dataset.holidayDay;
    holidayView.day = day;
    // The form only takes days that can still become a holiday.
    dateInput.value = day > data.today && parseLocalDate(day).getDay() !== 0 ? day : "";
    drawMonth();
    drawDay();
    $(`[data-holiday-day="${day}"]`, root).focus();
  });
  $$("[data-month]", root).forEach((button) => button.addEventListener("click", () => {
    const [year, month] = holidayView.month.split("-").map(Number);
    holidayView.month = isoDate(new Date(year, month - 1 + Number(button.dataset.month), 1)).slice(0, 7);
    drawMonth();
  }));
  $("[data-today]", root).addEventListener("click", () => {
    holidayView.month = data.today.slice(0, 7);
    drawMonth();
  });
  let clock = indiaToday();
  holidayView.tick = async () => {
    const now = indiaToday();
    if (now === clock || state.activeView !== "holidays" || !form.isConnected) return;
    const before = clock;
    clock = now;
    try {
      const fresh = await api("/api/holidays");
      if (!form.isConnected) return;
      // Follow the date only if the current month was on show; staff looking elsewhere stay there.
      if (holidayView.month === data.today.slice(0, 7)) holidayView.month = fresh.today.slice(0, 7);
      Object.assign(data, fresh);
      dateInput.min = isoDate(addDays(parseLocalDate(data.today), 1));
      drawMonth();
      drawDay();
    } catch {
      clock = before;  // Offline just now: the next check tries again.
    }
  };
  $("#holidayMonth", root).addEventListener("change", (event) => {
    if (/^\d{4}-\d{2}$/.test(event.target.value)) holidayView.month = event.target.value;
    drawMonth();
  });
  dateInput.addEventListener("change", () => {
    if (!dateInput.value) return;
    holidayView.day = dateInput.value;
    holidayView.month = dateInput.value.slice(0, 7);
    drawMonth();
    drawDay();
  });
  $("#holidayDay", root).addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-holiday]");
    const item = button && data.holidays.find((holiday) => String(holiday.id) === button.dataset.removeHoliday);
    if (item) save("/api/holidays/remove", { id: item.id }, ["Holiday removed", `${item.name} · ${longDate(item.date)}`]);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const centre = $("#holidayCentre", form);
    const day = dateInput.value;
    holidayView.day = day;
    holidayView.month = day.slice(0, 7);
    save("/api/holidays", { date: day, name: $("#holidayName", form).value, locationId: centre.value ? Number(centre.value) : null },
      ["Holiday saved", `${longDate(day)} · ${centre.selectedOptions[0].textContent}`]);
  });
  drawMonth();
  drawDay();
}

// ---- Shifts screen --------------------------------------------------------------

let shiftsData = null;
let shiftEditor = null;  // {id, isDefault, locationId, name, status, items:[{kind, breakKind, start, end}], warnings:[]}

function addMinutes(value, minutes) {
  const [hours, mins] = value.split(":").map(Number);
  const total = Math.min(23 * 60 + 59, hours * 60 + mins + minutes);
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

function minutesOf(value) {
  const [hours, mins] = String(value).split(":").map(Number);
  return hours * 60 + mins;
}

// Session length for the shift being edited: the centre's length, or, when the centre has no
// active shift, the length of this shift's first session (it sets the length for all the others).
function editorSessionLength(data, items) {
  if (data.lengthLocked) return data.sessionMinutes;
  const first = items.filter((item) => item.kind === "session").sort((a, b) => minutesOf(a.start) - minutesOf(b.start))[0];
  const length = first ? minutesOf(first.end) - minutesOf(first.start) : data.sessionMinutes;
  return length > 0 ? length : data.sessionMinutes;
}

function isFirstSession(items, index) {
  const sessions = items.map((item, at) => ({ ...item, at })).filter((item) => item.kind === "session")
    .sort((a, b) => minutesOf(a.start) - minutesOf(b.start));
  return sessions.length > 0 && sessions[0].at === index;
}

function shiftSummary(shift) {
  const sessions = shift.items.filter((item) => item.kind === "session");
  if (!sessions.length) return "No sessions";
  return `${formatClock(sessions[0].start)} – ${formatClock(sessions[sessions.length - 1].end)} · ${sessions.length} session${sessions.length === 1 ? "" : "s"}`;
}

async function loadShiftsView() {
  const root = $("#view-shifts");
  root.innerHTML = `<div class="loading-state"><span class="spinner"></span>Loading shifts…</div>`;
  try {
    shiftsData = await api(`/api/shifts${state.shiftLocation ? `?location=${encodeURIComponent(state.shiftLocation)}` : ""}`);
    state.shiftLocation = String(shiftsData.locationId ?? "");
    if (shiftEditor && String(shiftEditor.locationId) !== state.shiftLocation) shiftEditor = null;
    renderShiftsView();
  } catch (error) { root.innerHTML = errorState(error.message); }
}

function isEditing(shift) {
  return shiftEditor && (shift.id !== null ? shiftEditor.id === shift.id : shiftEditor.isDefault && shiftEditor.id === null);
}

function renderShiftsView() {
  const root = $("#view-shifts");
  const data = shiftsData;
  const centrePicker = `<label class="shift-centre-picker">Centre<select id="shiftCentre" aria-label="Centre">${data.locations.map((item) => `<option value="${item.id}" ${String(item.id) === state.shiftLocation ? "selected" : ""}>${escapeHtml(item.name)}</option>`).join("")}</select></label>`;
  const cards = data.shifts.map((shift, index) => `<li><button type="button" class="shift-card${isEditing(shift) ? " is-selected" : ""}" data-shift-index="${index}">
      <span class="shift-card-top"><strong>${escapeHtml(shift.name)}</strong>${shift.isDefault && shift.status !== "inactive" ? `<span class="soft-pill">Default</span>` : ""}${shift.status === "draft" ? `<span class="status-pill status-pending_confirmation">Draft</span>` : ""}${shift.status === "inactive" ? `<span class="status-pill status-needs_rescheduling">Inactive</span>` : ""}</span>
      <span class="shift-card-meta">${escapeHtml(shiftSummary(shift))}</span>
      <span class="shift-card-meta">${shift.doctors} clinician${shift.doctors === 1 ? "" : "s"}</span>
    </button></li>`).join("");
  const empty = `<div class="panel-empty">${icon("clock")}<strong>Choose a shift</strong><span>Pick a shift to view or edit its sessions and breaks, or create a new one.</span></div>`;
  root.innerHTML = `${pageHeading("Timetables", "Shifts", centrePicker)}
    <div class="shifts-layout">
      <section class="panel shift-list-panel" aria-labelledby="shiftListTitle">
        <div class="panel-header"><div><h2 id="shiftListTitle">Shifts</h2><p>${data.lengthLocked ? `${data.sessionMinutes}-minute sessions` : "No active shift · the next shift’s first session sets the session length"} · ${escapeHtml(formatClock(data.dayStart))}–${escapeHtml(formatClock(data.dayEnd))}</p>${data.withoutShift ? `<p class="shift-check-note">${data.withoutShift} clinician${data.withoutShift === 1 ? " is" : "s are"} not scheduled until a shift is in use.</p>` : ""}</div><button class="secondary-button compact-button" type="button" id="newShift">${icon("plus")}New shift</button></div>
        <ul class="shift-card-list">${cards}</ul>
      </section>
      <section class="panel shift-editor-panel" aria-labelledby="shiftEditorTitle">${shiftEditor ? shiftEditorMarkup(data) : empty}</section>
    </div>`;
  $("#shiftCentre", root).addEventListener("change", (event) => { state.shiftLocation = event.target.value; shiftEditor = null; loadShiftsView(); });
  // Type to find a centre (there can be 25+), like the other branch pickers.
  makeSearchableSelect($("#shiftCentre", root), "Search centres");
  $("#newShift", root).addEventListener("click", () => {
    const start = "09:00";
    shiftEditor = { id: null, isDefault: false, locationId: state.shiftLocation, name: "", status: "draft", warnings: [],
      items: [{ kind: "session", breakKind: null, start, end: addMinutes(start, data.sessionMinutes) }] };
    renderShiftsView();
    $("#shiftName")?.focus();
  });
  $$("[data-shift-index]", root).forEach((button) => button.addEventListener("click", () => {
    const shift = data.shifts[Number(button.dataset.shiftIndex)];
    shiftEditor = { id: shift.id, isDefault: shift.isDefault, standard: Boolean(shift.standard), locationId: state.shiftLocation,
      name: shift.name, status: shift.status, warnings: [], items: shift.items.map((item) => ({ ...item })) };
    renderShiftsView();
  }));
  if (shiftEditor) bindShiftEditor(root, data);
}

function shiftEditorMarkup(data) {
  const editor = shiftEditor;
  const rows = editor.items.map((item, index) => `<tr>
      <td><select data-row-kind="${index}" aria-label="Row ${index + 1} type"><option value="session" ${item.kind === "session" ? "selected" : ""}>Session</option><option value="short" ${item.kind === "break" && item.breakKind === "short" ? "selected" : ""}>Short break</option><option value="lunch" ${item.kind === "break" && item.breakKind === "lunch" ? "selected" : ""}>Lunch</option></select></td>
      <td><input type="time" step="300" data-row-start="${index}" value="${escapeHtml(item.start)}" aria-label="Row ${index + 1} start"></td>
      <td><input type="time" step="300" data-row-end="${index}" value="${escapeHtml(item.end)}" aria-label="Row ${index + 1} end" ${item.kind === "session" && (data.lengthLocked || !isFirstSession(editor.items, index)) ? "readonly" : ""}></td>
      <td><button class="icon-button" type="button" data-row-remove="${index}" aria-label="Remove row ${index + 1}">${icon("close")}</button></td>
    </tr>`).join("");
  const warnings = editor.warnings.length ? `<div class="shift-warnings" role="alert">${icon("alert")}<div><strong>Overlapping times</strong><ul>${editor.warnings.map((text) => `<li>${escapeHtml(text)}</li>`).join("")}</ul><span>Saved as a draft. Fix these to use the shift for scheduling.</span></div></div>` : "";
  const inactive = editor.status === "inactive";
  const canDeactivate = !inactive && (editor.id !== null || editor.isDefault);
  const isNew = editor.id === null && !editor.isDefault;
  const length = editorSessionLength(data, editor.items);
  const note = inactive ? "Deactivated · kept here, not used for scheduling. Reactivate it to use it again."
    : !data.lengthLocked ? `The first session sets the session length for this centre: now ${length} minutes.`
    : editor.isDefault ? "Default shift · clinicians without another shift work these hours."
    : editor.status === "draft" ? "Draft · not used for scheduling yet." : "In use for scheduling.";
  // Save sits at the top, beside Deactivate/Delete (user request, 20 Nov 2026); form= ties it to the form below.
  const saveButtons = inactive ? `<button class="primary-button compact-button" type="button" id="reactivateShift">Reactivate</button>`
    : editor.isDefault || editor.status === "active"
    ? `<button class="primary-button compact-button" type="submit" form="shiftEditorForm" data-activate="true">Save</button>`
    : `<button class="secondary-button compact-button" type="submit" form="shiftEditorForm" data-activate="false">Save draft</button><button class="primary-button compact-button" type="submit" form="shiftEditorForm" data-activate="true">Save and use</button>`;
  const archiveButton = canDeactivate ? `<button class="danger-button compact-button" type="button" id="archiveShift">${editor.standard || editor.id === null ? "Deactivate shift" : "Delete shift"}</button>` : "";
  return `<div class="panel-header"><div><h2 id="shiftEditorTitle">${isNew ? "New shift" : escapeHtml(editor.name)}</h2><p>${note}</p></div><div class="shift-editor-actions">${archiveButton}${saveButtons}</div></div>
    <form class="shift-editor" id="shiftEditorForm">
      <p class="replacement-error" id="shiftError" role="alert" hidden></p>
      ${warnings}
      <label class="shift-name-field">Name<input id="shiftName" maxlength="80" value="${escapeHtml(editor.name)}" required></label>
      <div class="table-shell shift-rows"><table class="data-table"><thead><tr><th>Type</th><th>Start</th><th>End</th><th><span class="visually-hidden">Remove</span></th></tr></thead><tbody>${rows}</tbody></table></div>
      <div class="shift-row-actions"><button class="ghost-button" type="button" id="addSession">${icon("plus")}Add session</button><button class="ghost-button" type="button" id="addBreak">${icon("plus")}Add break</button></div>
    </form>`;
}

function readShiftRows(root) {
  shiftEditor.name = $("#shiftName", root)?.value ?? shiftEditor.name;
  const raw = shiftEditor.items.map((item, index) => {
    const kind = $(`[data-row-kind="${index}"]`, root).value;
    const isSession = kind === "session";
    return { kind: isSession ? "session" : "break", breakKind: isSession ? null : kind,
      start: $(`[data-row-start="${index}"]`, root).value || item.start,
      end: $(`[data-row-end="${index}"]`, root).value || item.end };
  });
  // Locked centres keep their length; otherwise the first session's own end sets it.
  const length = editorSessionLength(shiftsData, raw);
  shiftEditor.items = raw.map((item, index) => (item.kind === "session" && (shiftsData.lengthLocked || !isFirstSession(raw, index))
    ? { ...item, end: addMinutes(item.start, length) } : item));
}

function bindShiftEditor(root, data) {
  if (shiftEditor.status === "inactive") {
    // A deactivated default shift is shown as it was; it can only be reactivated.
    $$("#shiftEditorForm input, #shiftEditorForm select, [data-row-remove], #addSession, #addBreak", root)
      .forEach((element) => { element.disabled = true; });
    $("#reactivateShift", root)?.addEventListener("click", async () => {
      try {
        // Warns first: shifts of another session length are deleted, bookings stay as booked.
        const result = await postShiftChange(`/api/shifts/${shiftEditor.id}/reactivate`, {});
        if (!result) return;
        toast("Shift reactivated", result.deleted?.length
          ? `${shiftEditor.name} is in use again. Deleted: ${result.deleted.join(", ")}.`
          : `${shiftEditor.name} is in use again.`);
        shiftEditor = null;
        await loadShiftsView();
      } catch (error) { toast("Couldn’t reactivate the shift", error.message, "error"); }
    });
    return;
  }
  const rerender = () => { readShiftRows(root); renderShiftsView(); };
  $$("[data-row-kind], [data-row-start], [data-row-end]", root).forEach((input) => input.addEventListener("change", rerender));
  $$("[data-row-remove]", root).forEach((button) => button.addEventListener("click", () => {
    readShiftRows(root);
    shiftEditor.items.splice(Number(button.dataset.rowRemove), 1);
    renderShiftsView();
  }));
  const addRow = (kind) => {
    readShiftRows(root);
    const last = shiftEditor.items[shiftEditor.items.length - 1];
    const start = last ? last.end : "09:00";  // A new row starts where the previous one ended.
    shiftEditor.items.push(kind === "session"
      ? { kind: "session", breakKind: null, start, end: addMinutes(start, editorSessionLength(data, shiftEditor.items)) }
      : { kind: "break", breakKind: "short", start, end: addMinutes(start, 15) });
    renderShiftsView();
  };
  $("#addSession", root).addEventListener("click", () => addRow("session"));
  $("#addBreak", root).addEventListener("click", () => addRow("break"));
  $("#archiveShift", root)?.addEventListener("click", async () => {
    try {
      const result = shiftEditor.id === null
        ? await postShiftChange("/api/shifts/default/archive", { locationId: Number(state.shiftLocation) })
        : await postShiftChange(`/api/shifts/${shiftEditor.id}/archive`, {});
      if (!result) return;
      toast(result.kept ? "Shift deactivated" : "Shift deleted",
        result.kept ? `${shiftEditor.name} is kept as Inactive.` : `${shiftEditor.name} was deleted.`);
      shiftEditor = null;
      await loadShiftsView();
    } catch (error) { toast("Couldn’t deactivate the shift", error.message, "error"); }
  });
  $("#shiftEditorForm", root).addEventListener("submit", async (event) => {
    event.preventDefault();
    readShiftRows(root);
    const activate = event.submitter?.dataset.activate === "true";
    $$('#shiftEditorForm button, .shift-editor-actions button', root).forEach((button) => { button.disabled = true; });
    try {
      const result = await postShiftChange("/api/shifts", { id: shiftEditor.id, isDefault: shiftEditor.isDefault,
        locationId: Number(state.shiftLocation), name: shiftEditor.name, items: shiftEditor.items, activate });
      if (!result) { renderShiftsView(); return; }
      shiftEditor = { ...shiftEditor, id: result.shift.id, status: result.shift.status, warnings: result.warnings || [],
        items: result.shift.items.map((item) => ({ ...item })) };
      toast(result.shift.status === "active" ? "Shift saved" : "Draft saved",
        result.warnings?.length ? "Fix the overlapping times before using it." : `${result.shift.name} · ${shiftSummary(result.shift)}`);
      await loadShiftsView();
    } catch (error) {
      if (error.details?.warnings) shiftEditor.warnings = error.details.warnings;
      renderShiftsView();
      const line = $("#shiftError");
      if (line) { line.textContent = error.message; line.hidden = false; }
    }
  });
}

function renderReleasedAppointments(operations) {
  return `<section class="panel" id="operationsRescheduling"><div class="panel-header"><div><h2>Needs rescheduling</h2><p>Appointments released by an absence or disruption.</p></div>
    <div class="heading-actions"><span class="soft-pill">${operations.needsRescheduling.length}</span>
    ${operations.needsRescheduling.length ? '<button type="button" class="secondary-button" data-clear-rescheduling>Clear all</button>' : ""}</div></div>
            ${operations.needsRescheduling.length ? `<div>${operations.needsRescheduling.map((item) => `<button class="agenda-row" data-operation-appointment="${item.id}"><span class="agenda-time">${escapeHtml(item.time.split("–")[0])}</span><span class="agenda-person"><strong>${escapeHtml(item.patientName)}</strong><small>${escapeHtml(item.patientCode)} · ${escapeHtml(item.therapy)}</small></span><span class="agenda-clinician"><strong>${escapeHtml(item.therapistName)}</strong><small>${formatDate(parseLocalDate(item.date), { day: "numeric", month: "short" })}</small></span><span class="soft-pill">${escapeHtml(item.location)}</span><span class="status-pill status-needs_rescheduling">Needs rescheduling</span>${icon("chevron-right")}</button>`).join("")}</div>` : `<div class="panel-empty">${icon("check")}<strong>No appointments need rescheduling</strong></div>`}
          </section>`;
}

function bindReleasedAppointments(root, operations) {
    const clear = $("[data-clear-rescheduling]", root);
    clear?.addEventListener("click", async () => {
      const n = operations.needsRescheduling.length;
      const confirmed = await confirmAffectedBookings({
        details: {title: "Clear " + n + (n === 1 ? " entry?" : " entries?"), confirmLabel: "Clear all"},
        message: "This clears the list for everyone across all centres and dates. Appointments and their history stay unchanged."
      });
      if (!confirmed || !clear.isConnected) return;
      clear.disabled = true;
      try {
        await api("/api/operations/rescheduling/clear", {
          method: "POST", body: JSON.stringify({version: operations.reschedulingVersion})
        });
        toast("Rescheduling list cleared", "Appointments are unchanged.");
      } catch (error) {
        toast("List not cleared", error.message);
      } finally {
        clear.disabled = false;
        try { await refreshRescheduling(); }
        catch (error) { toast("Could not refresh the list", error.message); }
      }
    });
    $$('[data-operation-appointment]', root).forEach((button) => button.addEventListener("click", async () => {
      const item = operations.needsRescheduling.find((appointment) => String(appointment.id) === button.dataset.operationAppointment);
      if (!item) return;
      showReplacementCandidates([{...item, appointmentId: item.id, branch: item.location}]);
    }));
}

function selectOperationsTab(tab, focus = false) {
  const root = $("#view-operations");
  const buttons = $$('[data-operations-tab]', root);
  const selected = buttons.find(button => button.dataset.operationsTab === tab) || buttons[0];
  if (!selected) return;
  state.operationsTab = selected.dataset.operationsTab;
  buttons.forEach(button => {
    const active = button === selected;
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  });
  $$('.operations-tab-panel', root).forEach(panel => {
    panel.hidden = panel.id !== selected.getAttribute("aria-controls");
  });
  if (focus) selected.focus({preventScroll:true});
}

async function loadOperationsView() {
  const root = $("#view-operations");
  root.innerHTML = `<div class="loading-state"><span class="spinner"></span>Loading operations…</div>`;
  try {
    const [operations, patients, assistant] = await Promise.all([
      api("/api/operations"), api("/api/patients"),
      api("/api/assistant/status").catch(() => ({ configured: false, unavailable: true })),
    ]);
    const therapists = state.schedule?.therapists || [];
    const tabs = [
      {id:"assistant", label:"Scheduling assistant", icon:"sparkles"},
      {id:"rescheduling", label:"Needs rescheduling", icon:"operations"},
      {id:"absence", label:"Record an absence", icon:"calendar"},
      ...(workflowWorkspace ? [{id:"whatsapp", label:"WhatsApp replies & follow-ups", icon:"whatsapp"}] : []),
    ];
    root.innerHTML = `${pageHeading("Schedule continuity", "Operations")}
      <div class="operations-tabs" role="tablist" aria-label="Operations sections">
        ${tabs.map(tab => `<button type="button" role="tab" id="operations-tab-${tab.id}" aria-controls="operations-panel-${tab.id}" aria-selected="false" tabindex="-1" data-operations-tab="${tab.id}">${icon(tab.icon)}<span>${tab.label}</span>${tab.id === "rescheduling" ? `<span class="operations-tab-count" data-rescheduling-count>${operations.needsRescheduling.length}</span>` : ""}</button>`).join("")}
      </div>
      <div class="operations-tab-panel" role="tabpanel" id="operations-panel-assistant" aria-labelledby="operations-tab-assistant" tabindex="0" hidden>
      <section class="panel assistant-panel">
        <div class="panel-header"><div><h2 class="assistant-title">Scheduling assistant</h2></div><div class="assistant-header-actions"><button class="secondary-button compact-button" id="assistantClearMemory" type="button">Clear memory</button></div></div>
        <div class="assistant-messages" id="assistantMessages" aria-live="polite"><div class="assistant-message">${assistant.configured ? "Type a request to get started." : (assistant.unavailable ? "The assistant endpoint is not available in this running server. Restart the scheduler; use the absence and rescheduling tabs for those actions." : "Add the Azure OpenAI settings to .env, then restart the scheduler to use this assistant.")}</div></div>
        <form class="assistant-form" id="assistantForm"><textarea id="assistantInput" rows="2" maxlength="1000" placeholder="Give me an overall summary for today" ${assistant.configured ? "" : "disabled"} required></textarea><button class="primary-button" type="submit" ${assistant.configured ? "" : "disabled"}>Send request</button></form>
      </section>
      </div>
      ${workflowWorkspace ? '<div class="operations-tab-panel" role="tabpanel" id="operations-panel-whatsapp" aria-labelledby="operations-tab-whatsapp" tabindex="0" hidden></div>' : ""}
      <div class="operations-tab-panel" role="tabpanel" id="operations-panel-absence" aria-labelledby="operations-tab-absence" tabindex="0" hidden>
        <div class="operations-absence-grid">
        <section class="panel"><div class="panel-header"><div><h2>Record an absence</h2><p>Affected appointments will be released for safe rescheduling.</p></div></div><form class="panel-body form-grid" id="absenceForm">
          <div class="segmented-field"><label><input type="radio" name="absenceKind" value="therapist" checked><span>Therapist</span></label><label><input type="radio" name="absenceKind" value="patient"><span>Patient</span></label></div>
          <label id="absenceEntityLabel">Therapist<select id="absenceEntity" required>${therapists.filter((item) => item.active).map((item) => `<option value="${item.id}">${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("")}</select></label>
          <label>Date<input id="absenceDate" type="date" value="${state.overview.today}" required></label>
          <label>Reason<textarea id="absenceReason" placeholder="Optional operational note"></textarea></label>
          <button class="primary-button" type="submit">Record full-day absence</button>
        </form></section>
          <section class="panel"><div class="panel-header"><div><h2>Recent absences</h2><p>Latest therapist and patient availability changes.</p></div></div>
            ${operations.absences.length ? `<div>${operations.absences.map((item) => `<div class="absence-row"><span class="soft-pill">${escapeHtml(item.kind)}</span><span><strong>${escapeHtml(item.name)}</strong><br>${escapeHtml(item.code)}</span><span>${formatDate(parseLocalDate(item.date), { day: "numeric", month: "short", year: "numeric" })}</span><span>${escapeHtml(item.reason)}</span></div>`).join("")}</div>` : `<div class="panel-empty">${icon("operations")}<strong>No absences recorded</strong><span>Recent changes will appear here.</span></div>`}
          </section>
        </div>
      </div>
      <div class="operations-tab-panel" role="tabpanel" id="operations-panel-rescheduling" aria-labelledby="operations-tab-rescheduling" tabindex="0" hidden>
        ${renderReleasedAppointments(operations)}
      </div>`;
    $$('[data-operations-tab]', root).forEach(button => {
      button.addEventListener("click", () => selectOperationsTab(button.dataset.operationsTab));
      button.addEventListener("keydown", event => {
        const buttons = $$('[data-operations-tab]', root);
        const index = buttons.indexOf(button);
        const next = {ArrowRight:(index+1)%buttons.length, ArrowLeft:(index+buttons.length-1)%buttons.length, Home:0, End:buttons.length-1}[event.key];
        if(next === undefined) return;
        event.preventDefault();
        selectOperationsTab(buttons[next].dataset.operationsTab, true);
      });
    });
    selectOperationsTab(state.operationsTab);
    const entitySelect = $("#absenceEntity");
    const label = $("#absenceEntityLabel");
    makeSearchableSelect(entitySelect, "Search therapists");
    $$('input[name="absenceKind"]').forEach((radio) => radio.addEventListener("change", () => {
      const kind = $('input[name="absenceKind"]:checked').value;
      label.firstChild.textContent = kind === "therapist" ? "Therapist" : "Patient";
      entitySelect.innerHTML = kind === "therapist"
        ? therapists.filter((item) => item.active).map((item) => `<option value="${item.id}">${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("")
        : patients.patients.filter((item) => item.active).map((item) => `<option value="${item.id}">${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("");
      makeSearchableSelect(entitySelect, `Search ${kind === "therapist" ? "therapists" : "patients"}`);
    }));
    $("#absenceForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $('button[type="submit"]', event.currentTarget);
      button.disabled = true; button.textContent = "Recording…";
      try {
        const result = await api("/api/absences", { method: "POST", body: JSON.stringify({ kind: $('input[name="absenceKind"]:checked').value, entityId: Number(entitySelect.value), date: $("#absenceDate").value, reason: $("#absenceReason").value.trim() }) });
        const candidates = (result.replacementGroups || []).reduce((total, group) => total + group.candidates.length, 0);
        toast("Absence recorded", candidates ? `${candidates} continuity-preserving replacement option${candidates === 1 ? "" : "s"} found.` : `${result.affected} appointment${result.affected === 1 ? "" : "s"} now need rescheduling.`);
        state.overview = await api("/api/overview");
        await loadOperationsView();
      } catch (error) { toast("Couldn’t record absence", error.message, "error"); button.disabled = false; button.textContent = "Record full-day absence"; }
    });
    $("#assistantClearMemory").addEventListener("click", async () => {
      const button = $("#assistantClearMemory");
      const sessionId = rememberedAssistantSessionId();
      button.disabled = true;
      try {
        if (sessionId) await api("/api/assistant/memory/clear", { method: "POST", body: JSON.stringify({ sessionId }) });
        try { sessionStorage.removeItem("therapySchedulerAssistantSession"); } catch (_) { /* Browser storage is optional. */ }
        state.assistantSessionId = null;
        saveAssistantMemoryContext(null);
        $("#assistantMessages").innerHTML = "<div class=\"assistant-message\">Type a request to get started.</div>";
      } catch (error) {
        toast("Could not clear assistant memory", error.message, "error");
      } finally {
        button.disabled = false;
      }
    });
    $("#assistantForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("#assistantInput");
      const button = $('button[type="submit"]', event.currentTarget);
      const requestText = input.value.trim();
      if (!requestText) return;
      const messages = $("#assistantMessages");
      messages.insertAdjacentHTML("beforeend", `<div class="assistant-message user-message">${escapeHtml(requestText)}</div>`);
      input.value = "";
      button.disabled = true; button.textContent = "Working…";
      try {
        const result = await api("/api/assistant/messages", { method: "POST", body: JSON.stringify({
          message: requestText,
          sessionId: assistantMemorySessionId(),
          memory: assistantMemoryContext(),
        }) });
        if (result.memoryContext) saveAssistantMemoryContext(result.memoryContext);
        const replacements = (result.replacements || []).slice(0, 5);
        const pullForward = (result.pullForward || []).slice(0, 3);
        const replacementList = replacements.length ? `<div class="assistant-options"><strong>Possible replacements</strong><ul>${replacements.map((item) => `<li>${escapeHtml(item.patient_name)} · ${escapeHtml(item.weekly_progress)} weekly sessions</li>`).join("")}</ul></div>` : "";
        const pullForwardList = pullForward.length ? `<div class="assistant-options"><strong>Possible pull-forwards</strong><ul>${pullForward.map((item) => `<li>${escapeHtml(item.patient_name || item.patient_code)} · currently ${escapeHtml(String(item.days_later))} day(s) later</li>`).join("")}</ul></div>` : "";
        const summary = result.summary;
        const summaryDetails = summary ? `<div class="assistant-summary"><div class="assistant-metrics"><span><strong>${summary.scheduled}</strong>Scheduled</span><span><strong>${summary.patients}</strong>Patients</span><span><strong>${summary.therapists}</strong>Therapists</span><span><strong>${summary.needsRescheduling}</strong>Need repair</span><span><strong>${summary.cancelled}</strong>Cancelled</span></div>${summary.byTherapy?.length ? `<div class="assistant-options"><strong>Sessions by therapy</strong><ul>${summary.byTherapy.map((item) => `<li>${escapeHtml(item.name)} · ${escapeHtml(String(item.count))}</li>`).join("")}</ul></div>` : ""}</div>` : "";
        const itemList = result.items?.length ? `<div class="assistant-options"><strong>${escapeHtml(result.itemsLabel || "Details")}</strong><ul>${result.items.slice(0, 20).map((item) => `<li>${escapeHtml(item.kind ? `${item.kind}: ` : "")}${escapeHtml(item.name)}${item.detail ? ` · ${escapeHtml(item.detail)}` : ""}${item.reason ? ` · ${escapeHtml(item.reason)}` : ""}</li>`).join("")}</ul></div>` : "";
        const choices = result.choices?.length ? `<div class="assistant-options"><strong>Choose one</strong><div class="assistant-choice-list">${result.choices.map((choice) => `<button type="button" data-assistant-choice="${escapeHtml(String(choice.number))}">${escapeHtml(`${choice.number}. ${choice.label}`)}</button>`).join("")}</div></div>` : "";
        messages.insertAdjacentHTML("beforeend", `<div class="assistant-message">${escapeHtml(result.message)}${summaryDetails}${itemList}${replacementList}${pullForwardList}${choices}</div>`);
        $$('[data-assistant-choice]', messages).forEach((choice) => {
          if (choice.dataset.bound) return;
          choice.dataset.bound = "true";
          choice.addEventListener("click", () => {
            input.value = choice.dataset.assistantChoice;
            input.focus();
          });
        });
        if (["cancelled", "absence_recorded"].includes(result.outcome)) {
          state.overview = await api("/api/overview");
          const badge = $("#attentionBadge");
          badge.textContent = state.overview.needsAttention;
          badge.hidden = !state.overview.needsAttention;
        }
      } catch (error) {
        messages.insertAdjacentHTML("beforeend", `<div class="assistant-message error-message">${escapeHtml(error.message)}</div>`);
      } finally {
        messages.scrollTop = messages.scrollHeight;
        button.disabled = false; button.textContent = "Send request";
        input.focus();
      }
    });
    $$('[data-assistant-command]').forEach((command) => command.addEventListener("click", () => {
      const input = $("#assistantInput");
      input.value = command.dataset.assistantCommand;
      input.focus();
    }));
    if (workflowWorkspace) window.therapyWhatsapp.mountOperations({
      root, date: isoDate(state.currentDate), api, onChanged: refreshAfterWhatsapp, patients: patients.patients,
    });
    bindReleasedAppointments(root, operations);
  } catch (error) { root.innerHTML = errorState(error.message); }
}

function loadGeneratorView() {
  const root = $("#view-generator");
  const target = state.overview.nextPlanningDate;
  if (state.latestPreview && state.latestPreview.start !== target) {
    state.latestPreview = null;
    state.showPreview = false;
  }
  root.innerHTML = `${pageHeading("Daily therapy planning", "Schedule generator")}
    <section class="generator-hero">
      <div><p class="eyebrow" style="color:#5ed5cd">Daily planning</p><h2>Build a safe schedule around every child and therapist.</h2><p>Plan tomorrow’s sessions. Saved visits stay fixed and count toward weekly demand.</p><div class="rule-strip"><span>${icon("check")}Patient availability</span><span>${icon("check")}Therapist coverage</span><span>${icon("check")}Saved visits</span><span>${icon("check")}Weekly targets</span></div></div>
      <form class="generator-form" id="generatorForm">
        <label>Planning date<input id="generatorStart" type="date" value="${escapeHtml(target)}" readonly></label>
        <label>Search time per centre<select id="generatorSearchSeconds">${workflowWorkspace ? '<option value="300">Up to 5 minutes per centre</option>' : '<option value="20">Up to 20 seconds per centre</option><option value="60">Up to 1 minute per centre</option><option value="120">Up to 2 minutes per centre</option><option value="300" selected>Up to 5 minutes per centre</option>'}</select></label>
        <button class="primary-button" type="submit">Generate validated preview</button>
        <p class="fine-print">Review tomorrow’s draft before saving. ${workflowWorkspace ? "Saving queues tomorrow’s WhatsApp offers." : ""}</p>
      </form>
    </section>
    <div id="generatorResults">${state.latestPreview ? renderGeneratorResults(state.latestPreview) : `<section class="panel"><div class="panel-empty">${icon("activity")}<strong>No preview generated yet</strong><span>Generate tomorrow’s draft to see proposed sessions and remaining weekly demand.</span></div></section>`}</div>`;
  $("#generatorForm").addEventListener("submit", generateSchedule);
  bindSavePreview();
  if (workflowWorkspace && !state.latestPreview) loadAutomaticTestDraft(root);
}

async function loadAutomaticTestDraft(root) {
  try {
    const response = await api("/api/zoho/draft");
    const draft = response.draft || (response.planning ? await waitForPlanning(response.planning) : null);
    if (!draft || draft.start !== state.overview.nextPlanningDate || !root.isConnected || state.activeView !== "generator" || state.latestPreview) return;
    state.latestPreview = draft;
    state.currentDate = parseLocalDate(draft.start);
    $("#generatorStart").value = draft.start;
    $("#generatorResults").innerHTML = renderGeneratorResults(draft);
    bindSavePreview();
    toast("Daily test draft ready", `Review ${draft.newSessions} proposed sessions for ${draft.start}.`);
  } catch (error) {
    toast("Daily test draft unavailable", error.message, "error");
  }
}

async function waitForPlanning(job) {
  while (job.status === "QUEUED" || job.status === "PROCESSING") {
    await new Promise(resolve => setTimeout(resolve, 1500));
    job = await api(`/api/schedules/jobs/${job.jobId}`);
  }
  if (job.status !== "DONE") throw new Error(job.error || "Planning did not complete. Generate a fresh preview.");
  return job.preview;
}

async function generateSchedule(event) {
  event.preventDefault();
  const button = $('button[type="submit"]', event.currentTarget);
  const start = $("#generatorStart").value;
  const searchSeconds = Number($("#generatorSearchSeconds").value);
  const searchLabel = searchSeconds >= 60 ? `${searchSeconds / 60} minute${searchSeconds === 60 ? "" : "s"}` : `${searchSeconds} seconds`;
  button.disabled = true;
  $("#generatorSearchSeconds").disabled = true;
  button.innerHTML = `<span class="spinner" style="width:16px;height:16px;border-color:rgba(255,255,255,.35);border-top-color:white"></span>Planning tomorrow…`;
  $("#generatorResults").innerHTML = `<section class="panel"><div class="loading-state" role="status" aria-live="polite" style="min-height:260px"><span class="spinner"></span><strong>Planning tomorrow’s sessions, one centre at a time</strong><span>Up to ${searchLabel} per centre or connected group. Each search finishes early when the best result is proven. Review the validated draft before saving.</span></div></section>`;
  try {
    const response = await api("/api/schedules/generate", { method: "POST", body: JSON.stringify({ start, searchSeconds, planningMode: "day", background: workflowWorkspace }) });
    const result = response.jobId ? await waitForPlanning(response) : response;
    state.latestPreview = result;
    $("#generatorResults").innerHTML = renderGeneratorResults(result);
    bindSavePreview();
    toast("Schedule preview ready", `${result.newSessions} new sessions proposed for ${result.start}; ${result.unscheduled} weekly sessions remain unplaced.`);
  } catch (error) {
    $("#generatorResults").innerHTML = errorState(error.message);
    toast("Scheduling didn’t complete", error.message, "error");
  } finally {
    button.disabled = false;
    const search = $("#generatorSearchSeconds");
    if (search) search.disabled = false;
    button.textContent = "Generate validated preview";
  }
}

function renderGeneratorResults(result) {
  const validationTotal = Object.values(result.validation || {}).reduce((sum, value) => sum + Number(value || 0), 0);
  return `<div class="result-banner ${result.canSave ? "" : "error"}"><div><h3>${result.canSave ? "Preview passed every validation check" : "Preview needs review before it can be saved"}</h3><p>${result.status} · ${validationTotal} validation issue${validationTotal === 1 ? "" : "s"} · New visits from ${escapeHtml(result.planningStart || result.start)} to ${escapeHtml(result.end)}</p>${workflowWorkspace ? `<p>${result.autoOfferOnSave ? (result.messagingPaused ? "Saving holds tomorrow’s WhatsApp offers while messaging is off." : result.liveMessaging ? "Saving queues WhatsApp offers for tomorrow’s proposed visits. Existing offers are not resent." : "Saving queues tomorrow’s preview offers. No real messages are sent.") : "Saving this plan queues no WhatsApp offers. Automatic offers apply only to tomorrow in India time."}</p>` : ""}</div><div class="heading-actions"><button class="secondary-button" id="reviewPreview">${icon("calendar")}Review calendar</button>${result.canSave ? `<button class="primary-button" id="savePreview">${savePreviewLabel(result)}</button>` : ""}</div></div>
    <div class="metric-grid">
      ${metricCard("Weekly requested", result.requested, "Whole-week targets for the chosen roster")}
      ${metricCard("Sessions tomorrow", result.scheduledOnSelectedDay, `${result.newSessions} new proposals, including saved visits in the total`)}
      ${metricCard("Remaining this week", result.unscheduled, "Demand still available for later working days", result.unscheduled ? "accent" : "")}
      ${metricCard("Solver status", 0, result.status).replace('<div class="metric-value">0</div>', `<div class="metric-value" style="font-size:1.15rem;margin-top:20px">${escapeHtml(result.status)}</div>`)}
    </div>
    <section class="panel"><div class="panel-header"><div><h2>Unmet demand</h2><p>Clear reasons for every session the planner could not place.</p></div><span class="soft-pill">${result.unmet.length.toLocaleString("en-IN")} requirements</span></div>
      ${result.unmet.length ? `<div class="unmet-list">${result.unmet.map((item) => `<div class="unmet-row"><strong>${escapeHtml(item.patientCode)}</strong><span>${escapeHtml(item.therapy)}</span><span class="unmet-reasons"><strong>Primary: ${escapeHtml(item.reasonLabel)}</strong>${item.secondaryReasonLabels?.length ? `<small>Also affected by: ${item.secondaryReasonLabels.map(escapeHtml).join(" · ")}</small>` : `<small>No additional blocking reason detected</small>`}</span><strong>${item.missing_sessions}</strong></div>`).join("")}</div>` : `<div class="panel-empty">${icon("check")}<strong>All requested sessions were placed</strong><span>No unmet therapy demand remains in this planning window.</span></div>`}
    </section>
    ${result.schoolGoing?.length ? `<section class="panel"><div class="panel-header"><div><h2>Left out on purpose</h2><p>School-going doctors, or school children not added in schedule. The planner does not schedule these.</p></div><span class="soft-pill">${result.schoolGoing.length.toLocaleString("en-IN")} therapies</span></div>
      <div class="unmet-list">${result.schoolGoing.map((item) => `<div class="unmet-row"><strong>${escapeHtml(item.patientCode)}</strong><span>${escapeHtml(item.therapy)} · ${escapeHtml(item.therapist)}</span><span class="unmet-reasons"><strong>${escapeHtml(item.reasonLabel)}</strong><small>Not counted as missed</small></span><strong>${escapeHtml(item.sessionsPerWeek)}/week</strong></div>`).join("")}</div>
    </section>` : ""}`;
}

function bindSavePreview() {
  const reviewButton = $("#reviewPreview");
  if (reviewButton && state.latestPreview) {
    reviewButton.addEventListener("click", async () => {
      state.showPreview = true;
      state.currentDate = parseLocalDate(state.latestPreview.planningStart || state.latestPreview.start);
      setView("schedule");
      await loadSchedule();
    });
  }
  const button = $("#savePreview");
  if (!button || !state.latestPreview) return;
  button.addEventListener("click", async () => {
    button.disabled = true; button.textContent = "Saving…";
    try {
      const result = await api(`/api/schedules/${state.latestPreview.previewId}/save`, { method: "POST", body: "{}" });
      if (workflowWorkspace && result.offers > 0 && !state.latestPreview.liveMessaging && !state.latestPreview.messagingPaused) {
        try { await api("/api/process", {method:"POST", body:"{}"}); }
        catch (error) { toast("Preview queue needs attention", error.message, "error"); }
      }
      toast("Schedule saved", result.message);
      if (state.latestPreview.planningMode === "day") state.currentDate = parseLocalDate(state.latestPreview.start);
      state.latestPreview = null;
      state.showPreview = false;
      await loadSchedule();
      setView("schedule");
    } catch (error) { toast("Couldn’t save preview", error.message, "error"); button.disabled = false; button.textContent = savePreviewLabel(state.latestPreview); }
  });
}

async function refreshRescheduling() {
  state.overview = await api("/api/overview");
  const badge = $("#attentionBadge");
  badge.textContent = state.overview.needsAttention;
  badge.hidden = !state.overview.needsAttention;
  if (state.activeView === "operations" && $("#operationsRescheduling")) {
    const operations = await api("/api/operations");
    $("#operationsRescheduling").outerHTML = renderReleasedAppointments(operations);
    bindReleasedAppointments($("#view-operations"), operations);
    const count = $("[data-rescheduling-count]");
    if(count) count.textContent = operations.needsRescheduling.length;
  }
}

async function refreshAfterWhatsapp(appointmentId = null) {
  await refreshRescheduling();
  await loadSchedule();
  if (appointmentId && $("#appointmentDrawer")?.classList.contains("open")) {
    const updated = state.schedule.appointments.find(a => a.id === appointmentId);
    if (updated && !["NEEDS_RESCHEDULING", "CANCELLED_PATIENT", "CANCELLED_OTHER"].includes(updated.status)) {
      await openAppointment(updated);
    } else closeDrawers();
  }
}

function openDrawer(id) {
  closeDrawers();
  const drawer = document.getElementById(id);
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  $("#drawerBackdrop").hidden = false;
  document.body.style.overflow = "hidden";
}

function closeDrawers() {
  const activeDrawer = document.activeElement?.closest(".drawer.open");
  if (activeDrawer) document.activeElement.blur();
  $$(".drawer.open").forEach((drawer) => { drawer.classList.remove("open"); drawer.setAttribute("aria-hidden", "true"); });
  $("#drawerBackdrop").hidden = true;
  document.body.style.overflow = "";
}

function ensureAppointmentDrawer() {
  let drawer = $("#appointmentDrawer");
  if (drawer) return drawer;
  drawer = document.createElement("aside");
  drawer.id = "appointmentDrawer";
  drawer.className = "drawer";
  drawer.setAttribute("aria-hidden", "true");
  drawer.setAttribute("aria-labelledby", "appointmentDrawerTitle");
  document.body.append(drawer);
  return drawer;
}

async function openAppointment(item) {
  if (!item.preview && ["NEEDS_RESCHEDULING", "CANCELLED_PATIENT", "CANCELLED_OTHER"].includes(item.status)) {
    showReplacementCandidates([{...item, appointmentId: item.id, branch: item.location}]);
    return;
  }
  const drawer = ensureAppointmentDrawer();
  const canChange = !item.preview && ["PROPOSED", "PENDING_CONFIRMATION", "CONFIRMED"].includes(item.status);
  const plan = state.schedule?.patientPlans?.[String(item.patientId)] || [];
  const staffCancellationEnabled = state.schedule.staffCancellationEnabled === true;
  const visit = state.schedule.appointments.filter(other => !other.preview && other.patientId === item.patientId && other.date === item.date && (item.bundle ? other.bundle === item.bundle : other.id === item.id));
  drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">Appointment details</p><h2 id="appointmentDrawerTitle">${formatDate(parseLocalDate(item.date), { weekday: "long", day: "numeric", month: "long" })}</h2></div><button class="icon-button" data-close-appointment aria-label="Close appointment">${icon("close")}</button></div>
    <div class="drawer-body"><div class="appointment-hero"><span class="status-pill status-${item.status.toLowerCase()}">${escapeHtml(formatStatus(item.status))}</span><h3>${escapeHtml(item.patientName)}</h3><p>${escapeHtml(item.patientCode)} · ${escapeHtml(item.therapy)}</p></div>
      <dl class="appointment-facts">
        <div><dt>Time</dt><dd>${escapeHtml(item.time)}</dd></div>
        <div><dt>Clinician</dt><dd>${escapeHtml(item.therapistName)}</dd></div>
        <div><dt>Location</dt><dd>${escapeHtml(item.location)}</dd></div>
        <div><dt>Plan</dt><dd>${plan.length ? `<ul class="appointment-plan">${plan.map(therapy => `<li><span>${escapeHtml(therapy.therapy)}</span><span>${escapeHtml(therapy.sessionsPerWeek)} ${therapy.sessionsPerWeek === 1 ? "session" : "sessions"}/week</span></li>`).join("")}</ul>` : '<span class="appointment-plan-empty">No active plan recorded.</span>'}</dd></div>
      </dl>
      ${canChange ? `<section class="drawer-section"><h3>Cancel appointment</h3><form class="preference-form" id="cancelAppointmentForm"><label>Cancel<select id="cancelAppointmentScope"><option value="session">This session</option><option value="visit">Entire visit (${visit.length} ${visit.length === 1 ? "session" : "sessions"})</option></select></label><ul id="cancelScopeSummary" class="cancel-scope-summary"></ul><label>Reason<textarea id="cancelAppointmentReason" rows="2" maxlength="1000" required></textarea></label><p class="fine-print">The opening will be released for staff to choose a replacement. No replacement is booked automatically.</p><p id="cancelAppointmentError" class="replacement-error" role="alert" hidden></p>${staffCancellationEnabled ? "" : '<p class="fine-print" role="status">This action needs the updated Thanal backend. It is not available in this session yet.</p>'}<button class="danger-button" type="submit" ${staffCancellationEnabled ? "" : "disabled"}>Confirm cancellation</button></form></section><section class="drawer-section"><h3>Move this visit</h3><form class="form-grid" id="moveAppointmentForm"><label>New date<input type="date" id="moveDate" value="${item.date}" required></label><label>New starting time<select id="moveSlot">${centreSessionChoices(item.locationId).map((session) => `<option value="${session.id}" ${session.id === item.slot ? "selected" : ""}>${escapeHtml(session.label)}</option>`).join("")}</select></label><button class="secondary-button" type="submit">Validate and move</button></form></section>` : ""}
    </div>`;
  $('[data-close-appointment]', drawer).addEventListener("click", closeDrawers);
  if (canChange) {
    $("#moveAppointmentForm", drawer).addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = $('button[type="submit"]', event.currentTarget); button.disabled = true; button.textContent = "Validating…";
      try {
        const result = await api(`/api/appointments/${item.id}/move`, { method: "POST", body: JSON.stringify({ date: $("#moveDate").value, slot: Number($("#moveSlot").value) }) });
        toast("Appointment moved", result.message); closeDrawers(); await loadSchedule();
      } catch (error) { toast("Move blocked by scheduling rules", error.message, "error"); button.disabled = false; button.textContent = "Validate and move"; }
    });
    const cancelScope = $("#cancelAppointmentScope", drawer);
    const renderCancellationScope = () => {
      const items = cancelScope.value === "visit" ? visit : [item];
      $("#cancelScopeSummary", drawer).innerHTML = items.map(session => `<li>${escapeHtml(session.time)} · ${escapeHtml(session.therapy)}${session.status === "COMPLETED" ? " (completed — cannot cancel)" : ""}</li>`).join("");
    };
    cancelScope.addEventListener("change", renderCancellationScope);
    renderCancellationScope();
    $("#cancelAppointmentForm", drawer).addEventListener("submit", async event => {
      event.preventDefault();
      const button = $('button[type="submit"]', event.currentTarget);
      const inputs = $$("input, select, textarea, button", drawer);
      const disabled = inputs.map(input => input.disabled);
      inputs.forEach(input => input.disabled = true);
      button.textContent = "Cancelling…";
      const errorNote = $("#cancelAppointmentError", drawer);
      errorNote.hidden = true;
      let result;
      try {
        result = await api(`/api/appointments/${item.id}/staff-cancel`, {method: "POST", body: JSON.stringify({scope: cancelScope.value, reason: $("#cancelAppointmentReason", drawer).value})});
      } catch (error) {
        errorNote.textContent = error.status === 404 ? "Staff cancellation requires the updated Thanal backend. Nothing was changed." : error.message;
        errorNote.hidden = false;
        inputs.forEach((input, index) => input.disabled = disabled[index]);
        button.textContent = "Confirm cancellation";
        return;
      }
      closeDrawers();
      toast(result.message, `${result.cancelledIds.length} session(s) released. Choose a replacement or leave the opening for later.`);
      try { await loadSchedule(); }
      catch (error) { toast("Cancellation saved", "Refresh the calendar to see the updated counts.", "error"); }
      if (result.replacementGroups?.length) showReplacementCandidates(result.replacementGroups);
    });
  }
  openDrawer("appointmentDrawer");
}

function showReplacementCandidates(groups) {
  if (!groups.length) return;
  const drawer = ensureAppointmentDrawer();
  const instance = newRequestId();
  drawer.dataset.reservationInstance = instance;
  let group = groups[0], selectedPatient = null, preview = null, requestId = null;
  const emptyBooking = Boolean(group.emptySlot);
  const bookingUrl = action => emptyBooking ? `/api/calendar/${action}` : `/api/appointments/${group.appointmentId}/${action}`;
  let version = 0, searchTimer = null, suggestionsMode = !emptyBooking, saving = false, submittedMode = null;
  let slotVersion = 0, contextReady = emptyBooking, choosingPatientId = null;
  const canMessage = workflowWorkspace;
  const current = () => drawer.dataset.reservationInstance === instance && drawer.classList.contains("open") && Boolean($("#replacementConfirm",drawer));
  drawer.innerHTML = `<div class="drawer-header"><div><p class="eyebrow">${emptyBooking ? "Calendar appointment" : "Released appointment"}</p><h2 id="appointmentDrawerTitle">${emptyBooking ? "Add appointment" : "Possible replacements"}</h2></div><button class="icon-button" data-close-appointment aria-label="Close">${icon("close")}</button></div>
    <div class="drawer-body"><p class="candidate-intro">Choose a patient to reserve this opening. Scheduling mismatches are warnings; the admin may proceed after reviewing them.</p>
      ${emptyBooking ? `<div class="form-grid empty-slot-fields"><label>Doctor<select id="emptySlotDoctor"><option value="">Choose doctor</option>${state.schedule.therapists.map(item => `<option value="${item.id}" ${item.id === group.emptySlot.therapistId ? "selected" : ""}>${escapeHtml(item.name)} · ${escapeHtml(item.code)}</option>`).join("")}</select></label><label>Therapy<select id="emptySlotTherapy">${state.schedule.departments.map(item => `<option value="${item.id}" ${item.id === group.emptySlot.departmentId ? "selected" : ""}>${escapeHtml(item.name)}</option>`).join("")}</select></label><label>Branch<select id="emptySlotBranch">${state.schedule.locations.map(item => `<option value="${item.id}" ${item.id === group.emptySlot.locationId ? "selected" : ""}>${escapeHtml(item.name)}</option>`).join("")}</select></label></div>` : ""}
      ${groups.length > 1 ? `<label class="replacement-opening-label">Released slot<select id="replacementOpening">${groups.map((item, index) => `<option value="${index}">${escapeHtml(item.time)} · ${escapeHtml(item.therapy)}</option>`).join("")}</select></label>` : ""}
      <div id="replacementSlotSummary" class="replacement-slot-summary"></div>
      <label class="replacement-whole"><input type="checkbox" id="replacementWhole" checked><span id="replacementWholeLabel">Reserve complete visit</span></label>
      <div class="replacement-picker-tabs"><button id="replacementSuggested" class="${emptyBooking ? "" : "active"}" type="button" ${emptyBooking ? "hidden" : ""}>Suggested patients</button><button id="replacementAll" class="${emptyBooking ? "active" : ""}" type="button">Choose patient</button></div>
      <input type="search" id="replacementSearch" placeholder="Search patient name or code" aria-label="Search replacement patients">
      <div id="replacementPatientList" class="replacement-patient-list" aria-live="polite"></div>
      <div id="replacementReview" class="replacement-review"><p class="candidate-intro">Select any patient to see warnings and confirmation options.</p></div>
      <div id="replacementError" class="replacement-error" role="alert" hidden></div>
    </div><div class="drawer-footer replacement-footer"><button class="primary-button" id="replacementConfirm" disabled>Confirm without messaging</button><button class="secondary-button" id="replacementMessage" disabled title="${canMessage ? "Queue a WhatsApp offer and wait for the parent to confirm" : "Messaging is available for released appointments in the test workspace"}">${canMessage ? "Send offer & wait for confirmation" : "Confirm with messaging"}</button><p id="replacementFooterNote">Without messaging confirms immediately.${canMessage ? " Sending an offer holds the slot as pending until the parent replies Yes. In preview mode, no real message is sent." : " No message is sent."}</p></div>`;
  $('[data-close-appointment]', drawer).addEventListener("click", closeDrawers);
  openDrawer("appointmentDrawer");

  async function choosePatient(item) {
    if (saving || !item || !contextReady || choosingPatientId === item.id) return;
    selectedPatient = item; preview = null; requestId = null; submittedMode = null;
    choosingPatientId = item.id;
    $$('[data-replacement-patient]', $("#replacementPatientList",drawer)).forEach(button => button.setAttribute("aria-pressed", String(button.dataset.replacementPatient === String(item.id))));
    const latest = ++version;
    $("#replacementConfirm", drawer).disabled = true;
    $("#replacementMessage", drawer).disabled = true;
    $("#replacementError", drawer).hidden = true;
    $("#replacementReview", drawer).innerHTML = `<h3>${escapeHtml(item.name)}</h3><p>Checking reservation details…</p>`;
    if(emptyBooking && !group.emptySlot.therapistId) {
      choosingPatientId = null;
      $("#replacementReview",drawer).innerHTML='<p class="candidate-intro">Choose a doctor to review this reservation.</p>';
      return;
    }
    try {
      const data = await api(bookingUrl("reservation-preview"), {method:"POST",body:JSON.stringify({...group.emptySlot,patientId:item.id, wholeVisit:$("#replacementWhole",drawer).checked})});
      if (!current() || latest !== version) return;
      preview = data; requestId = newRequestId();
      $("#replacementReview", drawer).innerHTML = `<h3>${escapeHtml(item.name)}</h3><p>${escapeHtml(item.code)} · ${data.slots.length} session(s) · ${data.slots.map(slot => escapeHtml(slot.time)).join(", ")}</p>${data.warnings.length ? `<div class="replacement-warnings" role="status"><strong>${data.warnings.length} warning(s) — admin can override</strong><ul>${data.warnings.map(warning => `<li>${escapeHtml(warning.message)}</li>`).join("")}</ul><p>Reserve anyway confirms your choice and records these warnings.</p></div>` : '<div class="replacement-match">No scheduling mismatches found.</div>'}`;
      const autoOffer = canMessage && data.autoOffer === true;
      $("#replacementConfirm", drawer).textContent = autoOffer
        ? (manualDailyWhatsApp ? (data.warnings.length ? "Reserve anyway & queue WhatsApp" : "Add & queue WhatsApp")
          : (data.warnings.length ? "Reserve anyway & send WhatsApp at 11 AM" : "Add & send WhatsApp at 11 AM"))
        : (data.warnings.length ? "Reserve anyway without messaging" : "Confirm without messaging");
      $("#replacementConfirm", drawer).disabled = false;
      if(canMessage) $("#replacementMessage", drawer).textContent = data.warnings.length ? "Send offer anyway & wait for confirmation" : "Send offer & wait for confirmation";
      $("#replacementMessage", drawer).hidden = autoOffer;
      $("#replacementMessage", drawer).disabled = !canMessage || autoOffer;
      $("#replacementFooterNote", drawer).textContent = autoOffer
        ? (manualDailyWhatsApp ? "This offer waits until staff send tomorrow’s batch for this centre."
          : "Before 11 AM: this child gets the WhatsApp offer with everyone else at 11 AM and stays pending until the parent replies.")
        : `Without messaging confirms immediately.${canMessage ? " Sending an offer holds the slot as pending until the parent replies Yes. In preview mode, no real message is sent." : " No message is sent."}`;
      $("#replacementReview", drawer).scrollIntoView({behavior:"smooth",block:"nearest"});
    } catch (error) {if(current() && latest === version) {$("#replacementError",drawer).hidden=false; $("#replacementError",drawer).textContent=error.message;}}
    finally { if (latest === version) choosingPatientId = null; }
  }

  let listVersion = 0;
  async function loadPatientChoices(cachedCandidates = null) {
    if (!current()) return;
    const useSuggestions = suggestionsMode;
    const appointmentId = group.appointmentId;
    const wholeVisit = $("#replacementWhole",drawer).checked;
    const query = $("#replacementSearch", drawer).value.trim();
    const latest = ++listVersion;
    const root = $("#replacementPatientList", drawer);
    $("#replacementAll",drawer).classList.toggle("active", !suggestionsMode);
    $("#replacementSuggested",drawer).classList.toggle("active", suggestionsMode);
    root.innerHTML = '<p class="candidate-intro" role="status">Loading patients…</p>';
    try {
      const suggestion = useSuggestions ? (cachedCandidates !== null ? {candidates: cachedCandidates} : await api(`/api/appointments/${appointmentId}/replacement-candidates?wholeVisit=${wholeVisit}`)) : null;
      if (!current() || latest !== listVersion) return;
      if (useSuggestions && wholeVisit && !emptyBooking && (group.visitSessions || 1) > 1 && !suggestion.candidates.length) {
        // Nobody can take the whole visit: show who can take this session, best fit first.
        $("#replacementWhole",drawer).checked = false;
        $("#replacementPatientList",drawer).innerHTML = '<p class="candidate-intro" role="status">No child can take the complete visit. Showing children for this session…</p>';
        return loadPatientChoices();
      }
      const fitText = item => item.joins_existing_visit ? "joins their visit today" : item.visit_sessions > 1 ? (item.sessions_covered === item.visit_sessions ? `can take all ${item.visit_sessions} sessions` : `can take ${item.sessions_covered} of ${item.visit_sessions} sessions`) : "";
      const people = useSuggestions ? suggestion.candidates.map(item => ({id:item.patient_id,name:item.patient_name || item.patient_code,code:item.patient_code,active:true,progress:item.weekly_progress,fit:fitText(item)})) : (await api(`/api/patients?q=${encodeURIComponent(query)}`)).patients;
      if (!current() || latest !== listVersion) return;
      const filtered = people.filter(item => item.active && (!query || searchKey(`${item.name} ${item.code}`).includes(searchKey(query))));
      const emptyMessage = useSuggestions ? "No matching suggestions. Choose patient searches all active patients." : "No matching active patients. Try searching by name or patient ID.";
      root.innerHTML = filtered.length ? filtered.slice(0,50).map(item => `<button class="replacement-patient" data-replacement-patient="${item.id}"><span class="avatar">${escapeHtml(initials(item.name))}</span><span><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.code)}${item.progress ? ` · ${escapeHtml(item.progress)} weekly sessions` : ""}${item.fit ? ` · ${escapeHtml(item.fit)}` : ""}</small></span>${icon("chevron-right")}</button>`).join("") + (filtered.length>50 ? '<p class="candidate-intro">Showing 50 matches. Refine your search to find another patient.</p>' : "") : `<p class="candidate-intro">${emptyMessage}</p>`;
      $$('[data-replacement-patient]',root).forEach(button => {
        button.disabled = !contextReady;
        button.setAttribute("aria-pressed", String(String(selectedPatient?.id) === button.dataset.replacementPatient));
        button.addEventListener("click", () => choosePatient(filtered.find(item => String(item.id) === button.dataset.replacementPatient)));
      });
    } catch(error) {if(current() && latest === listVersion) {
      root.innerHTML = `${errorState(error.message)}<button type="button" data-retry-patients>Retry loading patients</button>`;
      $('[data-retry-patients]', root).addEventListener("click", () => loadPatientChoices());
    }}
  }

  async function loadSlot() {
    if (saving) return;
    const latestSlot = ++slotVersion;
    const appointmentId = group.appointmentId;
    clearTimeout(searchTimer); listVersion++; choosingPatientId=null;
    contextReady=emptyBooking;
    version++; preview=null; selectedPatient=null;
    $("#replacementError",drawer).hidden=true;
    $("#replacementPatientList",drawer).innerHTML='<p class="candidate-intro" role="status">Loading suggestions…</p>';
    $("#replacementWhole",drawer).disabled=true;
    $("#replacementConfirm",drawer).disabled=true;
    $("#replacementMessage",drawer).disabled=true;
    $("#replacementReview",drawer).innerHTML='<p class="candidate-intro">Select any patient to review this reservation.</p>';
    $("#replacementSlotSummary",drawer).innerHTML=`<strong>${escapeHtml(group.therapy || "New appointment")}</strong><p>${escapeHtml(group.branch || "")} · ${formatDate(parseLocalDate(group.date), {day:"numeric",month:"short"})} · ${escapeHtml(group.time)}</p>`;
    try {
      if (emptyBooking) {
        $("#replacementWhole",drawer).checked=false;
        $("#replacementWhole",drawer).disabled=true;
        $("#replacementWholeLabel",drawer).textContent="Reserve this session";
        await loadPatientChoices();
        if (group.preselectedPatientId) {
          const patient = state.schedule.patients.find(item => item.id === group.preselectedPatientId);
          if(patient && current()) await choosePatient(patient);
        }
        return;
      }
      const context = await api(`/api/appointments/${appointmentId}/reservation-context`);
      if(!current() || latestSlot !== slotVersion) return;
      group=context;
      contextReady=true;
      $("#replacementWhole",drawer).checked=true;
      $("#replacementWhole",drawer).disabled=context.visitSessions<=1;
      $("#replacementWholeLabel",drawer).textContent=context.visitSessions>1 ? `Reserve complete visit (${context.visitSessions} sessions)` : "Reserve this session";
      await loadPatientChoices(context.candidates);
    } catch(error) {if(current() && latestSlot === slotVersion) {
      $("#replacementPatientList",drawer).innerHTML='<button type="button" data-retry-opening>Retry loading this opening</button>';
      $('[data-retry-opening]',drawer).addEventListener("click",loadSlot);
      $("#replacementError",drawer).hidden=false;$("#replacementError",drawer).textContent=error.message;
    }}
  }
  $("#replacementAll",drawer).addEventListener("click",()=>{suggestionsMode=false;loadPatientChoices();});
  $("#replacementSuggested",drawer).addEventListener("click",()=>{suggestionsMode=true;loadPatientChoices();});
  $("#replacementSearch",drawer).addEventListener("input",()=>{clearTimeout(searchTimer);searchTimer=setTimeout(loadPatientChoices,180);});
  $("#replacementWhole",drawer).addEventListener("change",()=>{choosingPatientId=null;loadPatientChoices();if(selectedPatient) choosePatient(selectedPatient);});
  $("#replacementOpening",drawer)?.addEventListener("change",event=>{group=groups[Number(event.target.value)];loadSlot();});
  if (emptyBooking) {
    ["#emptySlotDoctor", "#emptySlotTherapy", "#emptySlotBranch"].forEach(selector => $(selector,drawer).addEventListener("change", () => {
      if(selector === "#emptySlotDoctor") {
        const doctor = state.schedule.therapists.find(item => item.id === Number($(selector,drawer).value));
        if(doctor) {$("#emptySlotTherapy",drawer).value=doctor.departmentId;$("#emptySlotBranch",drawer).value=doctor.locationId;}
      }
      group.emptySlot={...group.emptySlot,therapistId:Number($("#emptySlotDoctor",drawer).value),departmentId:Number($("#emptySlotTherapy",drawer).value),locationId:Number($("#emptySlotBranch",drawer).value)};
      choosingPatientId=null;
      if(selectedPatient) choosePatient(selectedPatient);
    }));
  }
  async function reserve(mode) {
    if(!preview || !selectedPatient || saving) return;
    if(submittedMode && submittedMode !== mode) {
      $("#replacementError",drawer).hidden=false;
      $("#replacementError",drawer).textContent="Retry the same action to check the previous request, or refresh this opening before changing modes.";
      return;
    }
    const bookingPatient=selectedPatient, bookingPreview=preview, bookingVersion=version;
    let message = mode === "with_messaging";
    submittedMode=mode; saving=true;
    $("#replacementError",drawer).hidden=true;
    const inputs=$$("button, input, select",drawer).filter(input=>!input.hasAttribute("data-close-appointment"));
    const disabled=inputs.map(input=>input.disabled);
    inputs.forEach(input=>input.disabled=true);
    let saved=false;
    try {
      const result=await api(bookingUrl("reserve"),{method:"POST",body:JSON.stringify({...group.emptySlot,patientId:bookingPatient.id,wholeVisit:bookingPreview.whole_visit,previewToken:bookingPreview.preview_token,requestId,overrideWarnings:bookingPreview.warnings.length>0,mode})});
      saved=true;
      message = message || Boolean(result.offer_token);
      if(message && result.mode === "preview") {
        try { await api("/api/process",{method:"POST",body:"{}"}); }
        catch { toast("Offer queued", "Open Operations to check queue processing."); }
      }
      if(current()) closeDrawers();
      toast(message ? "Offer saved" : "Slot reserved", result.message_note
        ? `${bookingPatient.name}: ${result.message_note}`
        : message
        ? `${bookingPatient.name}: ${formatStatus(result.status)}. ${result.autoOffer ? (manualDailyWhatsApp ? "The offer is waiting for tomorrow’s WhatsApp batch." : "The WhatsApp offer goes at 11 AM with everyone else.") : "Track the offer and reply in WhatsApp controls."}`
        : `${bookingPatient.name}: ${result.appointment_ids.length} session(s) confirmed without messaging.`);
      state.overview=await api("/api/overview");await loadSchedule();
      if(state.activeView==="operations") await loadOperationsView();
      if(message) {
        const appointment=state.schedule.appointments.find(item=>item.id===result.appointment_ids[0]);
        if(appointment) await openAppointment(appointment);
      }
    } catch(error) {
      if(saved) toast("Booking saved", "Refresh the calendar to view its current status.", "error");
      else if(current() && version===bookingVersion) {
        $("#replacementError",drawer).hidden=false;
        $("#replacementError",drawer).textContent=error.message;
      }
    } finally {
      saving=false;
      if(current() && version===bookingVersion && !saved) inputs.forEach((input,index)=>input.disabled=disabled[index]);
    }
  }
  $("#replacementConfirm",drawer).addEventListener("click",()=>reserve("without_messaging"));
  $("#replacementMessage",drawer).addEventListener("click",()=>reserve("with_messaging"));
  loadSlot();
}

initialize();

if (!workflowWorkspace) {
  fetch('/api/workflow/status').then(response => response.ok ? response.json() : null).then(status => {
    if (!status?.enabled) return;
    const link = document.createElement('a');
    link.className = 'nav-item';
    link.href = status.path || '/';
    link.innerHTML = `${icon('operations')}<span>Daily operations</span>`;
    document.querySelector('[aria-label="Primary navigation"]').append(link);
  }).catch(() => { /* The original workspace remains usable if operations are unavailable. */ });
}
