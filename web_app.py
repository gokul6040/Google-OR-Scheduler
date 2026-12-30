"""Local web application for the EIC therapy scheduler.

This module deliberately uses the Python standard library for HTTP serving so the
existing scheduling project can offer a modern browser UI without adding a second
application framework. Business rules remain in ``scheduling`` and ``services``.
"""

from __future__ import annotations

from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
from threading import Lock
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import String, cast, func, select

from config import SCHEDULING_WEEK_DAYS, SOLVER_SEARCH_TIME_OPTIONS, SOLVER_SETTINGS
from database.db import SessionLocal as ProductionSessionLocal
from database.db import init_admin_booking_tables, init_db
from database.models import (
    Appointment,
    AppointmentStatus,
    AuditLog,
    Department,
    ImportWarning,
    Location,
    Patient,
    PatientAbsence,
    PatientAvailability,
    Therapist,
    TherapistAbsence,
    TherapistAvailability,
    TreatmentRequirement,
    ZohoAppointmentSync,
    ZohoPlanDetailRecord,
)
from database.repository import (
    limit_new_bookings_to_day, load_daily_scheduling_problem, load_scheduling_problem, save_proposed_schedule,
)
from importers.initialize_source import initialize_source_database
from scheduling.cp_sat_scheduler import generate_weekly_schedule
from scheduling.slot_config import CONSECUTIVE_TO_NEXT, SLOTS, catalog_slots, known_slot, slot_def, slot_label
from scheduling.types import ScheduleResult, SolverMode, meeting_blocks_slot
from services.absence_service import mark_patient_absent, mark_therapist_absent
from services.appointment_service import move_appointment
from services.admin_reservation_service import (
    EmptySlot, RELEASED_STATUSES, is_reserved_source, preview_admin_reservation,
    preview_empty_slot, reserve_admin_slot, reserved_source_ids,
)
from services.cancellation_service import cancel_patient_appointment
from services.course_progress import CANCELLATION_STREAK_WARNING, cancellation_streaks, course_progress
from services.meeting_service import change_meeting, load_meeting_slots, meetings_overview
from services.patient_status_service import change_patient_status, lock_patient
from services.replacement_service import find_pull_forward_candidates, find_replacement_candidates
from services.whatsapp_button_service import record_button_clicks
from services.whatsapp_help_service import queue_help_replies, start_help_reply_worker
from services.whatsapp_service import (
    MAX_WEBHOOK_BODY_BYTES,
    valid_webhook_signature,
    webhook_event_summary,
    webhook_settings_from_environment,
)
from services.zoho_creator_service import (
    authorization_url,
    create_appointment_schedule,
    create_appointment_schedules,
    get_report_records,
    exchange_authorization_code,
    refresh_access_token,
    save_refresh_token,
    settings_from_environment,
)


BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
# The workflow already serializes these writes across workers. This also
# serializes booking and timetable writes in the standalone threaded app.
MEETING_WRITE_LOCK = Lock()
ACTIVE_STATUSES = (
    AppointmentStatus.PROPOSED,
    AppointmentStatus.PENDING_CONFIRMATION,
    AppointmentStatus.CONFIRMED,
    AppointmentStatus.COMPLETED,
)


def sanitized_request_line(request_line: str) -> str:
    """Remove query parameters from access logs to avoid logging credentials."""
    parts = request_line.split(" ", 2)
    if len(parts) != 3 or "?" not in parts[1]:
        return request_line
    return f"{parts[0]} {urlparse(parts[1]).path} {parts[2]}"


PREFERENCE_DAY_LABELS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
PREFERRED_AVAILABILITY_SCORE = 100
PREFERENCE_PERIODS = {
    "morning": range(0, 5),
    "afternoon": range(5, len(SLOTS)),
}
PREFERENCE_PERIOD_LABELS = {
    "morning": "Morning",
    "afternoon": "Afternoon",
}
# An exact preferred time is the visit's START time ("09:40"); later therapies follow on.
PREFERENCE_START_TIMES = {slot.start_time.strftime("%H:%M"): slot.slot_index for slot in SLOTS}
# Each slot away from the chosen start time scores this much less, so the nearest time wins.
PREFERENCE_DISTANCE_STEP = 20
# Every slot of a picked day gets this on top of its time score, so picked days outweigh
# even spacing (cadence penalty) while still ranking below meeting the weekly plan.
PREFERRED_DAY_BONUS = 300
PREFERENCE_ANY_TIME = "Any time"


PREFERENCE_SLOTS_PREFIX = "slots:"  # patients.preferred_time, e.g. "slots:5,6,7"
MORNING_ENDS = "12:30"  # A session starting before this counts as "Morning".
DEFAULT_SESSION_ORDER = [slot.slot_index for slot in SLOTS]


def start_hhmm(slot: int) -> str:
    return slot_def(slot).start_time.strftime("%H:%M")


def patient_session_choices(session, patient_id: int) -> tuple[list[int], list[int]]:
    """(centre session order, sessions the child's own clinicians work) in clock order.

    Preferred times follow the child's clinicians' shifts; a centre without shifts
    uses the original 10 sessions.
    """
    from services.shift_service import load_shift_context

    context = load_shift_context(session)
    doctors = list(session.execute(
        select(Therapist.id, Therapist.location_id).join(
            TreatmentRequirement, TreatmentRequirement.assigned_therapist_id == Therapist.id)
        .where(TreatmentRequirement.patient_id == patient_id, TreatmentRequirement.active.is_(True))).all())
    location_id = doctors[0][1] if doctors else None
    if location_id is None or location_id not in context.configured_locations():
        return DEFAULT_SESSION_ORDER, DEFAULT_SESSION_ORDER
    order = list(context.timetable(location_id).order)
    worked = {slot for doctor, location in doctors if location == location_id
              for slot in context.therapist_sessions(doctor, location_id)}
    return order, [slot for slot in order if slot in worked] or order


def preference_slot_scores(slots: set[int], order: list[int] | None = None) -> dict[int, int]:
    """Score each session for a set of chosen start sessions: 100 on a chosen one, 20 less per
    session away (in the centre's clock order) from the nearest chosen one, so the nearest free
    time wins when all chosen times are taken."""
    order = order or DEFAULT_SESSION_ORDER
    if not slots:
        return {}
    chosen = [order.index(slot) for slot in slots if slot in order]
    if not chosen:
        return {}
    return {slot: max(0, PREFERRED_AVAILABILITY_SCORE - PREFERENCE_DISTANCE_STEP
                      * min(abs(position - other) for other in chosen))
            for position, slot in enumerate(order)}


def preferred_slots_from_request(times: Any, period: Any, order: list[int] | None = None) -> set[int]:
    """Read start times ("HH:MM" list); older clients send one "period" (band or "HH:MM")."""
    order = order or DEFAULT_SESSION_ORDER
    if times is None:
        times = [] if period in (None, "") else [period]
    if not isinstance(times, list):
        raise ApiError(HTTPStatus.BAD_REQUEST, "Choose valid preferred times")
    starts = {start_hhmm(slot): slot for slot in order}
    slots: set[int] = set()
    for value in times:
        if value == "morning":
            slots.update(slot for slot in order if start_hhmm(slot) < MORNING_ENDS)
        elif value == "afternoon":
            slots.update(slot for slot in order if start_hhmm(slot) >= MORNING_ENDS)
        elif value in starts:
            slots.add(starts[value])
        else:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a valid preferred time")
    return slots


def stored_preferred_slots(patient: Patient, rows: list[PatientAvailability]) -> set[int]:
    """Chosen start slots from patients.preferred_time (current and older formats)."""
    stored = (patient.preferred_time or "").strip()
    if stored.startswith(PREFERENCE_SLOTS_PREFIX):
        return {int(item) for item in stored[len(PREFERENCE_SLOTS_PREFIX):].split(",") if item.isdigit()}
    if stored in PREFERENCE_START_TIMES:
        return {PREFERENCE_START_TIMES[stored]}
    if stored.lower() in PREFERENCE_PERIODS:
        return set(PREFERENCE_PERIODS[stored.lower()])
    if stored == PREFERENCE_ANY_TIME or not rows:
        return set()
    # Oldest saves stored nothing: take the stronger morning/afternoon band from the scores.
    band_scores = {band: sum(item.preference_score for item in rows if item.slot_index in slots)
                   for band, slots in PREFERENCE_PERIODS.items()}
    return set(PREFERENCE_PERIODS[max(band_scores, key=band_scores.get)])


def summarize_preference(patient: Patient, rows: list[PatientAvailability]) -> tuple[list[int], list[str]]:
    """Return (picked days, [] meaning every day or none; chosen start times "HH:MM") from saved scores."""
    if not rows:
        return [], []
    if max(item.preference_score for item in rows) > PREFERRED_AVAILABILITY_SCORE:
        days = sorted({item.day_of_week for item in rows if item.preference_score > PREFERRED_AVAILABILITY_SCORE})
    else:
        # No day bonus: times on every day, or an older single-day preference.
        days = sorted({item.day_of_week for item in rows})
        if len(days) == len(PREFERENCE_DAY_LABELS):
            days = []
    chosen = [slot for slot in stored_preferred_slots(patient, rows) if known_slot(slot)]
    return days, [start_hhmm(slot) for slot in sorted(chosen, key=lambda slot: slot_def(slot).start_time)]


def preference_labels(days: list[int], times: list[str]) -> tuple[str, str]:
    """Short table labels: ("Mon, Wed, Fri" | "Every day" | "Not set", "Morning" | "Starts 9:40 AM" | ...)."""
    if days:
        day_label = ", ".join(PREFERENCE_DAY_LABELS[day][:3] for day in days)
    else:
        day_label = "Every day" if times else "Not set"
    original = {start_hhmm(slot) for slot in DEFAULT_SESSION_ORDER}
    bands = {"Morning": {time for time in original if time < MORNING_ENDS},
             "Afternoon": {time for time in original if time >= MORNING_ENDS}}
    band = next((label for label, members in bands.items() if set(times) == members), None)
    if not times:
        time_label = PREFERENCE_ANY_TIME if days else "Not set"
    elif set(times) == original:
        time_label = PREFERENCE_ANY_TIME
    elif band:
        time_label = band
    else:
        short = [datetime.strptime(time, "%H:%M").strftime("%I:%M %p").lstrip("0") for time in times]
        time_label = "Starts " + (", ".join(short) if len(short) <= 3 else f"{short[0]} +{len(short) - 1} more")
    return day_label, time_label


def visits_per_week(session, patient_id: int) -> int:
    """A child comes in as often as their most frequent active therapy (others join those visits).

    Therapies with a school-going clinician are not planned here, so they do not add visits.
    """
    from services.school_going_doctors import school_going_ids
    from services.school_children_schedule import not_in_schedule_ids
    if patient_id in not_in_schedule_ids(session):
        return 0  # School child with "Add in schedule" unticked: not planned.
    excluded = school_going_ids(session)
    query = select(func.max(TreatmentRequirement.sessions_per_week)).where(
        TreatmentRequirement.patient_id == patient_id, TreatmentRequirement.active.is_(True))
    if excluded:
        query = query.where(TreatmentRequirement.assigned_therapist_id.notin_(excluded))
    return int(session.scalar(query) or 0)
PREVIEWS: dict[str, dict[str, Any]] = {}
WORKSPACE_CONTEXT: ContextVar[dict | None] = ContextVar("workspace_context", default=None)


def SessionLocal(*args, **kwargs):
    """Use this request's workspace, defaulting to the production session."""
    context = WORKSPACE_CONTEXT.get()
    factory = context["sessions"] if context is not None else ProductionSessionLocal
    return factory(*args, **kwargs)


def workspace_previews() -> dict:
    """Keep test previews separate even when appointment IDs overlap."""
    context = WORKSPACE_CONTEXT.get()
    return context["previews"] if context is not None else PREVIEWS


ZOHO_OAUTH_STATES: dict[str, datetime] = {}
# OAuth responses are deliberately memory-only until deployment secrets are
# configured in Azure Key Vault. Never log or return these token values.
ZOHO_CREATOR_CONNECTION: dict[str, Any] = {}
ASSISTANT_SESSIONS: dict[str, dict[str, Any]] = {}
ASSISTANT_SESSION_LOCK = Lock()
ASSISTANT_SESSION_TTL = timedelta(minutes=30)
ASSISTANT_NAME_LIST_LIMIT = 10
UNMET_REASON_LABELS = {
    "NO_VALID_ASSIGNED_THERAPIST": "No active assigned or qualified substitute therapist",
    "PLAN_NOT_STARTED": "Therapy plan has not started",
    "PLAN_ENDED": "Therapy plan duration has ended",
    "THERAPIST_ABSENCE": "All suitable therapists are absent",
    "PATIENT_ABSENCE": "Child is marked absent",
    "PATIENT_AVAILABILITY": "Child is unavailable during all suitable openings",
    "LOCATION_TRANSITION_IMPOSSIBLE": "Therapies require incompatible locations",
    "CONSECUTIVE_BLOCK_UNAVAILABLE": "No continuous block is long enough",
    "LOCATION_CAPACITY": "Location is full",
    "CENTRE_MEETING": "The centre has a meeting in this therapy slot",
    "THERAPIST_CAPACITY": "Suitable therapist times are already occupied",
    "PATIENT_DAILY_VISIT_LIMIT": "Child already has another visit that day",
    "PAST_PLANNING_DATE": "No remaining working day is available in this week",
    "SOLVER_SEARCH_LIMIT": "A valid opening remained when the search time ended",
    "STRICT_INFEASIBLE": "Not every request can fit without breaking a rule",
    "THERAPIST_SCHOOL_GOING": "Doctor is school-going",
    "SCHOOL_CHILD_NOT_IN_SCHEDULE": "School child not in schedule",
}


class ApiError(Exception):
    """A request error that should be returned as JSON."""

    def __init__(self, status: HTTPStatus, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details or {}


def whatsapp_webhook_challenge(query: dict[str, list[str]]) -> str:
    """Validate Meta's initial webhook request and return its raw challenge."""
    settings = webhook_settings_from_environment()
    if settings is None:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "WhatsApp webhook is not configured")
    if query.get("hub.mode", [""])[0] != "subscribe":
        raise ApiError(HTTPStatus.BAD_REQUEST, "Unsupported WhatsApp webhook mode")
    if query.get("hub.verify_token", [""])[0] != settings.verify_token:
        raise ApiError(HTTPStatus.FORBIDDEN, "WhatsApp webhook verification failed")
    challenge = query.get("hub.challenge", [""])[0]
    if not challenge:
        raise ApiError(HTTPStatus.BAD_REQUEST, "WhatsApp webhook challenge is required")
    return challenge


AZURE_CHAT_ACTION_SCHEMA = {
    "name": "therapy_scheduler_action",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "cancel_appointment", "day_summary", "centre_summary",
                    "therapist_summary", "therapy_summary", "patient_summary", "needs_attention",
                    "absence_summary", "empty_slots", "list_summary_names",
                    "last_patient_details", "mark_absent", "unsupported", "clarify",
                ],
            },
            "patient_query": {"type": "string"},
            "entity_query": {"type": "string"},
            "absence_kind": {"type": "string", "enum": ["patient", "therapist", "unknown"]},
            "date": {"type": "string"},
            "reply": {"type": "string"},
        },
        "required": ["action", "patient_query", "entity_query", "absence_kind", "date", "reply"],
    },
}


def azure_openai_settings() -> dict[str, str] | None:
    """Read the Azure OpenAI connection without exposing its secret."""
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
    api_key = os.getenv("AZURE_OPENAI_API_KEY", "")
    deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "")
    if not all((endpoint, api_key, deployment)):
        return None
    return {
        "endpoint": endpoint,
        "api_key": api_key,
        "deployment": deployment,
        "api_version": os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21"),
        "responses_url": os.getenv("AZURE_OPENAI_RESPONSES_URL", "").strip(),
        # gpt-5.4-mini rejects "minimal" (accepts none/low/medium/high); "low" works across gpt-5 models.
        "reasoning_effort": os.getenv("AZURE_OPENAI_REASONING_EFFORT", "low").strip() or "low",
    }


def assistant_read_only() -> bool:
    """Thanal runs the assistant for questions only; changes go through the app's own screens."""
    return bool((WORKSPACE_CONTEXT.get() or {}).get("assistant_read_only"))


ASSISTANT_READ_ONLY_REPLY = {
    "message": "I can answer scheduling questions only. To cancel a session, open it on the calendar; "
               "to record an absence, use Record an absence.",
    "outcome": "not_executed",
}


def relative_date_from_message(message: str, reference_date: date) -> date | None:
    """Resolve one unambiguous operator-relative date without relying on the LLM."""
    normalized = message.casefold()
    if re.search(r"\bday\s+after\s+(?:tomorrow|tmrw)\b", normalized):
        return reference_date + timedelta(days=2)
    if re.search(r"\b(?:tomorrow|tmrw)\b", normalized):
        return reference_date + timedelta(days=1)
    if re.search(r"\byesterday\b", normalized):
        return reference_date - timedelta(days=1)
    if re.search(r"\btoday\b", normalized):
        return reference_date
    return None


def local_assistant_action(message: str, reference_date: date) -> dict[str, str] | None:
    """Handle common read-only requests when the model response is unavailable."""
    normalized = message.casefold().strip()
    action_date = relative_date_from_message(message, reference_date)
    if action_date is None:
        date_match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", message)
        try:
            action_date = date.fromisoformat(date_match.group()) if date_match else reference_date
        except ValueError:
            action_date = reference_date
    common = {
        "patient_query": "",
        "absence_kind": "unknown",
        "date": action_date.isoformat(),
        "reply": "",
    }
    patient_summary = re.search(r"\bsummary\b.*\bpatient\s+(.+?)(?:\s+on\s+\d{4}-\d{2}-\d{2})?[?!.]*$", message, re.IGNORECASE)
    if patient_summary:
        return {
            "action": "patient_summary",
            "entity_query": patient_summary.group(1).strip(),
            **common,
        }
    available_slots = re.search(
        r"\b(?:available|free|open)\s+(?:therapist\s+)?(?:slots?|availability)\s+(?:of|for)\s+(.+?)[?!.]*$",
        message, re.IGNORECASE,
    )
    if available_slots:
        return {
            "action": "empty_slots",
            "entity_query": available_slots.group(1).strip(),
            **common,
        }
    if re.fullmatch(r"(?:hi|hello|hey)[!?. ]*", normalized):
        return {
            "action": "unsupported",
            "entity_query": "",
            "reply": "Hello. I can help with patient summaries, therapist availability, absences, and scheduling updates.",
            **{key: value for key, value in common.items() if key != "reply"},
        }
    return None


def professional_assistant_text(value: str) -> str:
    """Keep model fallback copy suitable for a clinical operations workspace."""
    without_symbols = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", value)
    return re.sub(r"\s+", " ", without_symbols).strip()


def assistant_session_id(value: Any) -> str | None:
    """Accept a browser-local assistant session identifier, never an account ID."""
    candidate = str(value or "").strip()
    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", candidate) else None


def assistant_memory(session_id: str | None) -> dict[str, Any]:
    """Return a short-lived in-memory context for one browser tab."""
    if session_id is None:
        return {}
    now = datetime.utcnow()
    with ASSISTANT_SESSION_LOCK:
        expired = [key for key, value in ASSISTANT_SESSIONS.items()
                   if value.get("expires_at", now) <= now]
        for key in expired:
            ASSISTANT_SESSIONS.pop(key, None)
        context = ASSISTANT_SESSIONS.setdefault(session_id, {})
        context["expires_at"] = now + ASSISTANT_SESSION_TTL
        return context


def clear_assistant_memory(session_id: str | None) -> None:
    """Discard only the temporary context associated with one browser tab."""
    if session_id is None:
        return
    with ASSISTANT_SESSION_LOCK:
        ASSISTANT_SESSIONS.pop(session_id, None)


def restore_assistant_summary_memory(context: dict[str, Any], value: Any) -> None:
    """Restore only read-only browser-session context after an app restart."""
    if context.get("summary") or not isinstance(value, dict):
        return
    summary = value.get("summary")
    if not isinstance(summary, dict):
        return
    action = str(summary.get("action", ""))
    summary_date = str(summary.get("date", ""))
    entity_query = str(summary.get("entity_query", "")).strip()
    if action not in {
        "day_summary", "centre_summary", "therapist_summary", "therapy_summary", "patient_summary",
    }:
        return
    try:
        date.fromisoformat(summary_date)
    except ValueError:
        return
    context["summary"] = {
        "action": action, "date": summary_date, "entity_query": entity_query,
    }
    patient_ids = value.get("lastPatientIds")
    if isinstance(patient_ids, list):
        context["last_patient_ids"] = [
            item for item in patient_ids[:ASSISTANT_NAME_LIST_LIMIT]
            if isinstance(item, int) and item > 0
        ]


def assistant_memory_snapshot(context: dict[str, Any]) -> dict[str, Any]:
    """Return only non-mutating context that the browser may retain for this tab."""
    snapshot: dict[str, Any] = {}
    if context.get("summary"):
        snapshot["summary"] = context["summary"]
    if context.get("last_patient_ids"):
        snapshot["lastPatientIds"] = context["last_patient_ids"]
    return snapshot


def is_name_list_request(message: str) -> bool:
    """Recognise an ordinary follow-up asking for names after a summary."""
    return bool(re.search(
        r"\b(?:give|show|list)\s+(?:me\s+)?(?:the\s+)?(?:names|patients|people|children)\b"
        r"|\bnames\s+please\b|\b(?:name|identify)\s+(?:that|the)?\s*(?:person|patient|people)\b",
        message.casefold(),
    ))


def is_memory_patient_question(message: str) -> bool:
    """Recognise a follow-up about a patient shown in the prior name list."""
    normalized = message.casefold()
    return bool(re.search(
        r"\b(?:his|her|their|that patient(?:'s)?|the patient(?:'s)?)\b.*\b"
        r"(?:therapist|doctor|clinician|therapy|centre|center|location|schedule|appointment|details)\b"
        r"|\bwho\s+(?:is|treats)\s+(?:him|her|them)\b",
        normalized,
    ))


def is_explicit_patient_summary_request(message: str) -> bool:
    """Keep a named patient-summary request out of the prior-name-list shortcut."""
    normalized = message.casefold()
    return "summary" in normalized and bool(re.search(r"\bpatient\b|\bp-[a-z0-9_-]+\b", normalized))


def normalized_summary_entity(value: str) -> str:
    """Normalise display labels while allowing an optional therapy 'Session' suffix."""
    normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
    return re.sub(r"\bsession$", "", normalized).strip()


def summary_entity_matches(actual: str | None, requested: str) -> bool:
    """Match a summary selection without silently broadening it to a partial name."""
    actual_value = (actual or "").casefold().strip()
    requested_value = requested.casefold().strip()
    return actual_value == requested_value or (
        normalized_summary_entity(actual_value) == normalized_summary_entity(requested_value)
    )


def therapist_display_name(value: str) -> str:
    """Remove a trailing therapist identifier from a source-system display name."""
    return re.sub(r"\s+(?:T-[A-Za-z0-9_-]+|THER[_-][A-Za-z0-9_-]+)$", "", value).strip()


def matching_therapists(session, entity_query: str) -> list[Therapist]:
    """Resolve an exact therapist code/display label, then a uniquely safe base name."""
    requested = entity_query.casefold().strip()
    therapists = list(session.scalars(select(Therapist).where(Therapist.active.is_(True))))
    exact = [item for item in therapists if requested in {
        item.therapist_code.casefold(), item.name.casefold(),
    }]
    if exact:
        return exact
    # The browser commonly displays a therapist as ``Name · Code``. Treat that
    # paired label as the same exact selection rather than widening the lookup.
    requested_parts = {
        part.strip() for part in re.split(r"\s*[·|]\s*", requested) if part.strip()
    }
    paired = [item for item in therapists if {
        item.therapist_code.casefold(), item.name.casefold(),
    }.issubset(requested_parts)]
    if paired:
        return paired
    return [item for item in therapists if therapist_display_name(item.name).casefold() == requested]


def assistant_person_scope(session, action: dict[str, Any]) -> dict[str, Any]:
    """Treat a name the model read as a patient as a therapist when only a therapist matches.

    "Show <doctor>'s sessions" is often interpreted as a patient question; a patient match
    always wins, so this never redirects a real patient query.
    """
    if action.get("action") != "patient_summary":
        return action
    query = str(action.get("entity_query", "")).strip()
    if not query or matching_patients(session, query):
        return action
    for candidate in (query, re.sub(r"^(?:dr\.?|doctor)\s+", "", query, flags=re.IGNORECASE).strip()):
        if candidate and matching_therapists(session, candidate):
            return {**action, "action": "therapist_summary", "entity_query": candidate}
    return action


def matching_patients(session, entity_query: str) -> list[Patient]:
    """Resolve an exact patient code or displayed patient name without partial matching."""
    requested = entity_query.casefold().strip()
    patients = list(session.scalars(select(Patient)))
    exact = [item for item in patients if requested in {
        item.patient_code.casefold(), (item.name or "").casefold(),
        f"{item.name or ''} {item.patient_code}".casefold().strip(),
    }]
    if exact:
        return exact
    requested_parts = {
        part.strip() for part in re.split(r"\s*[·|]\s*", requested) if part.strip()
    }
    paired = [item for item in patients if {
        item.patient_code.casefold(), (item.name or "").casefold(),
    }.issubset(requested_parts)]
    if paired:
        return paired
    return [item for item in patients if (item.name or "").casefold() == requested]


def interpret_chat_action(message: str, today: date | None = None) -> dict[str, str]:
    """Ask Azure OpenAI to translate one operator message into a limited action."""
    settings = azure_openai_settings()
    if settings is None:
        raise ApiError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Scheduling assistant is not configured. Add the Azure OpenAI endpoint, key, and deployment.",
        )
    # "Today" is the clinic's day (India), not the server's UTC date.
    reference_date = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    relative_date = relative_date_from_message(message, reference_date)
    instructions = (
        "You translate one therapy-scheduler operator message into JSON. "
        "Today is " + reference_date.isoformat() + ". "
        "For a cancellation, return cancel_appointment only when the operator explicitly asks to cancel a "
        "patient's therapy appointment; use the patient's stated name or code as patient_query. "
        "For a general daily summary return day_summary. For a named centre, therapist, therapy, or patient summary, "
        "return centre_summary, therapist_summary, therapy_summary, or patient_summary and put the stated name or code "
        "in entity_query. A request to summarize a named patient must use patient_summary, not another summary action. "
        "Use needs_attention for disrupted or rescheduling work, absence_summary for absences, empty_slots "
        "for available-slot requests, and preserve a named therapist or therapist code in entity_query for a "
        "therapist-specific available-slot request; otherwise leave entity_query empty. A therapist-specific "
        "available-slot request must return only that therapist's openings. Use list_summary_names when the operator asks for names from the most recent "
        "summary, and last_patient_details when the operator asks about a patient previously shown in that name list. "
        "Use mark_absent when explicitly asked to mark a patient or therapist unavailable or absent. "
        "For mark_absent, put the person's name or code in entity_query and patient, therapist, or unknown in "
        "absence_kind. For every summary or absence action, use the requested date or today when no date is "
        "specified. Interpret today, yesterday, tomorrow/tmrw, and day after tomorrow/day after tmrw relative "
        "to today's supplied date. Normalize every date to YYYY-MM-DD. For every other request use unsupported or clarify. "
        "Do not invent patient names, centre names, therapist names, therapy names, dates, "
        "appointment IDs, availability, replacements, or scheduling decisions. "
        "The reply must be a short, formal plain-language explanation with no emojis, icons, or casual language, "
        "and must not claim anything was changed."
    )
    request_body = {
        "model": settings["deployment"],
        "input": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": message},
        ],
        # GPT-5 models use part of the response budget for reasoning. Leave
        # enough room for both that and the small structured action payload.
        "max_output_tokens": 700,
        "reasoning": {"effort": settings.get("reasoning_effort", "low")},
        "text": {"format": {"type": "json_schema", **AZURE_CHAT_ACTION_SCHEMA}},
    }
    url = settings["responses_url"] or (
        f"{settings['endpoint']}/openai/responses?api-version={settings['api_version']}"
    )
    request = Request(
        url,
        data=json.dumps(request_body).encode("utf-8"),
        headers={"Content-Type": "application/json", "api-key": settings["api_key"]},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        content = payload.get("output_text")
        if not content:
            content = next(
                item["text"]
                for output in payload.get("output", [])
                for item in output.get("content", [])
                if item.get("type") == "output_text"
            )
        action = json.loads(content)
    except HTTPError as exc:
        fallback = local_assistant_action(message, reference_date)
        if fallback is not None:
            return fallback
        raise ApiError(HTTPStatus.BAD_GATEWAY, "Azure OpenAI could not interpret that request") from exc
    except (URLError, TimeoutError, KeyError, IndexError, StopIteration, TypeError, json.JSONDecodeError) as exc:
        fallback = local_assistant_action(message, reference_date)
        if fallback is not None:
            return fallback
        raise ApiError(HTTPStatus.BAD_GATEWAY, "Scheduling assistant could not interpret that request") from exc
    if not isinstance(action, dict):
        raise ApiError(HTTPStatus.BAD_GATEWAY, "Scheduling assistant returned an invalid action")
    return {
        "action": str(action.get("action", "unsupported")),
        "patient_query": str(action.get("patient_query", "")).strip(),
        "entity_query": str(action.get("entity_query", "")).strip(),
        "absence_kind": str(action.get("absence_kind", "unknown")).strip(),
        # The model sometimes omits the date; the instructions say "today when no date is specified".
        "date": (relative_date.isoformat() if relative_date
                 else str(action.get("date", "")).strip() or reference_date.isoformat()),
        "reply": professional_assistant_text(
            str(action.get("reply", "I could not understand that request."))
        ),
    }


def matching_active_appointments(session, patient_query: str, appointment_date: date) -> list[Any]:
    """Find active appointments using a case-insensitive patient name or code match."""
    normalized = patient_query.casefold()
    return list(session.execute(appointment_query(appointment_date, appointment_date).where(
        Appointment.status.in_(ACTIVE_STATUSES),
        (func.lower(Patient.name) == normalized) | (func.lower(Patient.patient_code) == normalized),
    )))


def cancellation_payload(session, appointment: Appointment) -> dict[str, Any]:
    """Cancel one validated appointment and calculate advisory replacement options."""
    vacancy_date = appointment.date
    cancel_patient_appointment(session, appointment)
    replacements = find_replacement_candidates(session, appointment, monday(vacancy_date))
    replacement_groups = [replacement_group(session, appointment, replacements)]
    pull_forward = find_pull_forward_candidates(
        session, appointment, vacancy_date + timedelta(days=SCHEDULING_WEEK_DAYS - 1)
    )
    return {
        "message": "Cancellation recorded",
        "replacements": replacements,
        "replacementGroups": replacement_groups,
        "pullForward": pull_forward,
    }


def assistant_summary_payload(
    session,
    action: str,
    summary_date: date,
    entity_query: str = "",
) -> dict[str, Any]:
    """Build read-only, locally calculated operational answers for the chat."""
    if action == "therapist_summary":
        therapist_matches = matching_therapists(session, entity_query)
        if len(therapist_matches) > 1:
            return {
                "outcome": "needs_clarification",
                "message": "I found more than one therapist with that name. Which therapist do you mean?",
                "itemsLabel": "Matching therapists",
                "items": [
                    {"name": item.name, "detail": item.therapist_code}
                    for item in therapist_matches
                ],
                "choices": [
                    {
                        "number": index + 1,
                        "label": f"{item.name} · {item.therapist_code}",
                    }
                    for index, item in enumerate(therapist_matches)
                ],
            }
    if action == "patient_summary":
        patient_matches = matching_patients(session, entity_query)
        if not patient_matches:
            return {
                "outcome": "not_found",
                "message": f"I could not find a patient matching {entity_query}.",
            }
        if len(patient_matches) > 1:
            return {
                "outcome": "needs_clarification",
                "message": "I found more than one patient with that name. Which patient do you mean?",
                "itemsLabel": "Matching patients",
                "items": [
                    {"name": item.name or item.patient_code, "detail": item.patient_code}
                    for item in patient_matches
                ],
                "choices": [
                    {
                        "number": index + 1,
                        "label": f"{item.name or item.patient_code} · {item.patient_code}",
                    }
                    for index, item in enumerate(patient_matches)
                ],
            }
    rows = summary_rows(session, action, summary_date, entity_query)
    scope_labels = {
        "day_summary": "Overall schedule",
        "centre_summary": "Centre",
        "therapist_summary": "Therapist",
        "therapy_summary": "Therapy",
        "patient_summary": "Patient",
    }
    if action in ("centre_summary", "therapist_summary", "therapy_summary", "patient_summary") and not rows:
        return {
            "outcome": "not_found",
            "message": f"I could not find scheduled appointments for {entity_query or 'that selection'} on {summary_date.isoformat()}.",
        }

    active_rows = [row for row in rows if row[0].status in ACTIVE_STATUSES]
    status_counts: dict[str, int] = {}
    therapy_counts: dict[str, int] = {}
    for row in rows:
        status = row[0].status.value
        status_counts[status] = status_counts.get(status, 0) + 1
    for row in active_rows:
        therapy = row.department_name
        therapy_counts[therapy] = therapy_counts.get(therapy, 0) + 1
    scope = scope_labels.get(action, "Schedule")
    if entity_query:
        scope = f"{scope}: {entity_query}"
    return {
        "outcome": "summary",
        "message": f"{scope} summary for {summary_date.isoformat()}.",
        "summary": {
            "date": summary_date.isoformat(),
            "scope": scope,
            "scheduled": len(active_rows),
            "completed": status_counts.get(AppointmentStatus.COMPLETED.value, 0),
            "cancelled": (
                status_counts.get(AppointmentStatus.CANCELLED_PATIENT.value, 0)
                + status_counts.get(AppointmentStatus.CANCELLED_OTHER.value, 0)
            ),
            "needsRescheduling": status_counts.get(AppointmentStatus.NEEDS_RESCHEDULING.value, 0),
            "therapists": len({row[0].therapist_id for row in active_rows}),
            "patients": len({row[0].patient_id for row in active_rows}),
            "byTherapy": [
                {"name": name, "count": count}
                for name, count in sorted(therapy_counts.items(), key=lambda item: (-item[1], item[0]))
            ],
        },
    }


def summary_rows(session, action: str, summary_date: date, entity_query: str = "") -> list[Any]:
    """Return the locally filtered rows used by a summary and its name follow-up."""
    rows = list(session.execute(appointment_query(summary_date, summary_date)))
    if action == "centre_summary":
        rows = [row for row in rows if summary_entity_matches(row.location_name, entity_query)]
    elif action == "therapist_summary":
        therapist_matches = matching_therapists(session, entity_query)
        rows = [row for row in rows if row[0].therapist_id in {
            item.id for item in therapist_matches
        }]
    elif action == "therapy_summary":
        rows = [row for row in rows if summary_entity_matches(row.department_name, entity_query)]
    elif action == "patient_summary":
        patient_matches = matching_patients(session, entity_query)
        rows = [row for row in rows if row[0].patient_id in {
            item.id for item in patient_matches
        }]
    return rows


def assistant_summary_names_payload(session, context: dict[str, Any]) -> dict[str, Any]:
    """List no more than ten distinct patients from the remembered summary scope."""
    summary = context.get("summary")
    if not summary:
        return {
            "outcome": "needs_clarification",
            "message": "Please request a daily, centre, therapist, therapy, or patient summary before asking for names.",
        }
    summary_date = date.fromisoformat(summary["date"])
    rows = summary_rows(session, summary["action"], summary_date, summary.get("entity_query", ""))
    active_rows = [row for row in rows if row[0].status in ACTIVE_STATUSES]
    people: dict[int, dict[str, Any]] = {}
    for row in active_rows:
        people.setdefault(row[0].patient_id, {
            "patientId": row[0].patient_id,
            "name": row.patient_name or row.patient_code,
            "detail": f"{row.patient_code} · {row.department_name} · {row.location_name}",
        })
    ordered = sorted(people.values(), key=lambda item: item["name"].casefold())
    shown = ordered[:ASSISTANT_NAME_LIST_LIMIT]
    return {
        "outcome": "list",
        "message": (
            f"Showing {len(shown)} of {len(ordered)} patients from the most recent summary."
            if len(ordered) > ASSISTANT_NAME_LIST_LIMIT
            else f"Patients from the most recent summary: {len(ordered)}."
        ),
        "itemsLabel": "Patients",
        "items": [{key: value for key, value in item.items() if key != "patientId"} for item in shown],
        "patientIds": [item["patientId"] for item in shown],
    }


def assistant_memory_patient_payload(
    session, context: dict[str, Any], message: str,
) -> dict[str, Any]:
    """Answer a safe follow-up about a patient retained from the prior name list."""
    patient_ids = context.get("last_patient_ids", [])
    if not patient_ids:
        return {
            "outcome": "needs_clarification",
            "message": "Please ask for names from a summary before referring to a patient in that list.",
        }
    patients = [session.get(Patient, patient_id) for patient_id in patient_ids]
    patients = [patient for patient in patients if patient is not None]
    normalized = message.casefold()
    selected = [patient for patient in patients if (
        patient.patient_code.casefold() in normalized
        or (patient.name and patient.name.casefold() in normalized)
    )]
    if not selected and len(patients) == 1:
        selected = patients
    if len(selected) != 1:
        return {
            "outcome": "needs_clarification",
            "message": "The last name list has more than one patient. Please provide the patient's full name or code.",
        }
    patient = selected[0]
    summary = context.get("summary", {})
    summary_date = date.fromisoformat(summary.get("date", date.today().isoformat()))
    rows = [row for row in session.execute(appointment_query(summary_date, summary_date))
            if row[0].patient_id == patient.id]
    if not rows:
        return {
            "outcome": "not_found",
            "message": f"I could not find a scheduled appointment for {patient.name or patient.patient_code} on {summary_date.isoformat()}.",
        }
    therapists = sorted({row.therapist_name for row in rows})
    therapies = sorted({row.department_name for row in rows})
    centres = sorted({row.location_name for row in rows})
    if re.search(r"\b(?:therapist|doctor|clinician|treats)\b", normalized):
        detail = ", ".join(therapists)
        return {
            "outcome": "patient_detail",
            "message": f"{patient.name or patient.patient_code}'s therapist for {summary_date.isoformat()} is {detail}.",
        }
    if re.search(r"\b(?:centre|center|location)\b", normalized):
        return {
            "outcome": "patient_detail",
            "message": f"{patient.name or patient.patient_code}'s appointment location for {summary_date.isoformat()} is {', '.join(centres)}.",
        }
    if re.search(r"\btherapy\b", normalized):
        return {
            "outcome": "patient_detail",
            "message": f"{patient.name or patient.patient_code}'s therapy for {summary_date.isoformat()} is {', '.join(therapies)}.",
        }
    return {
        "outcome": "patient_detail",
        "message": (
            f"{patient.name or patient.patient_code}: {', '.join(therapies)} with {', '.join(therapists)} "
            f"at {', '.join(centres)} on {summary_date.isoformat()}."
        ),
    }


def absence_entity_candidates(
    session, entity_query: str, requested_kind: str,
) -> list[dict[str, Any]]:
    """Find exact active patient or therapist matches for an absence request."""
    normalized = entity_query.casefold()
    candidates: list[dict[str, Any]] = []
    if requested_kind in ("patient", "unknown"):
        for patient in session.scalars(select(Patient).where(Patient.active.is_(True))):
            if normalized in {(patient.name or "").casefold(), patient.patient_code.casefold()}:
                candidates.append({
                    "kind": "patient", "id": patient.id,
                    "name": patient.name or patient.patient_code, "code": patient.patient_code,
                })
    if requested_kind in ("therapist", "unknown"):
        for therapist in session.scalars(select(Therapist).where(Therapist.active.is_(True))):
            if normalized in {therapist.name.casefold(), therapist.therapist_code.casefold()}:
                candidates.append({
                    "kind": "therapist", "id": therapist.id,
                    "name": therapist.name, "code": therapist.therapist_code,
                })
    return sorted(candidates, key=lambda item: (item["kind"], item["name"].casefold(), item["code"]))


def absence_affected_items(session, affected: list[Appointment]) -> list[dict[str, str]]:
    """Describe the appointments released by one absence without listing more than needed."""
    items = []
    for appointment in sorted(affected, key=lambda item: (item.date, item.slot_index, item.id)):
        patient = session.get(Patient, appointment.patient_id)
        therapist = session.get(Therapist, appointment.therapist_id)
        department = session.get(Department, appointment.department_id)
        location = session.get(Location, appointment.location_id)
        items.append({
            "name": patient.name if patient and patient.name else (patient.patient_code if patient else "Patient"),
            "detail": " · ".join(filter(None, [
                department.name if department else None,
                therapist.name if therapist else None,
                location.name if location else None,
                appointment.date.isoformat(),
                slot_label(appointment.slot_index),
            ])),
        })
    return items


def record_assistant_absence(
    session, candidate: dict[str, Any], absence_date: date,
) -> dict[str, Any]:
    """Use the existing absence services and return their operational consequences."""
    if candidate["kind"] == "therapist":
        affected = mark_therapist_absent(session, candidate["id"], absence_date, "Recorded by scheduling assistant")
        return {
            "outcome": "absence_recorded",
            "message": (
                f"{candidate['name']} has been marked unavailable on {absence_date.isoformat()}. "
                f"{len(affected)} appointment(s) now need rescheduling."
            ),
            "itemsLabel": "Appointments released for rescheduling",
            "items": absence_affected_items(session, affected),
            "affected": len(affected),
        }

    affected = mark_patient_absent(session, candidate["id"], absence_date, "Recorded by scheduling assistant")
    groups = [
        replacement_group(session, appointment, find_replacement_candidates(
            session, appointment, monday(absence_date)
        ))
        for appointment in affected
    ]
    replacements = [
        person for group in groups for person in group["candidates"]
    ][:ASSISTANT_NAME_LIST_LIMIT]
    return {
        "outcome": "absence_recorded",
        "message": (
            f"{candidate['name']} has been marked absent on {absence_date.isoformat()}. "
            f"{len(affected)} appointment(s) now need rescheduling."
        ),
        "itemsLabel": "Appointments released for rescheduling",
        "items": absence_affected_items(session, affected),
        "replacementGroups": groups,
        "replacements": replacements,
        "affected": len(affected),
    }


def assistant_absence_choice(context: dict[str, Any], message: str) -> dict[str, Any] | None:
    """Resolve a numbered, code, or role-specific response to an absence choice."""
    pending = context.get("pending_absence")
    if not pending:
        return None
    normalized = message.casefold().strip()
    candidates = pending["candidates"]
    number = re.fullmatch(r"(?:option\s+)?(\d+)", normalized)
    if number:
        index = int(number.group(1)) - 1
        if index in range(len(candidates)):
            return candidates[index]
    matches = [item for item in candidates if normalized == item["code"].casefold()]
    if len(matches) == 1:
        return matches[0]
    role_matches = [item for item in candidates if normalized in {item["kind"], f"the {item['kind']}"}]
    return role_matches[0] if len(role_matches) == 1 else None


def assistant_therapist_summary_choice(
    context: dict[str, Any], message: str,
) -> dict[str, str] | None:
    """Resolve a follow-up to an ambiguous therapist-summary request."""
    pending = context.get("pending_therapist_summary")
    if not pending:
        return None
    normalized = message.casefold().strip()
    choices = pending["choices"]
    positions = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4}
    if normalized in positions and positions[normalized] < len(choices):
        return choices[positions[normalized]]
    number = re.fullmatch(r"(?:option\s+)?(\d+)", normalized)
    if number:
        index = int(number.group(1)) - 1
        if index in range(len(choices)):
            return choices[index]
    matches = [item for item in choices if normalized in {
        item["code"].casefold(), item["name"].casefold(),
    }]
    return matches[0] if len(matches) == 1 else None


def assistant_patient_summary_choice(
    context: dict[str, Any], message: str,
) -> dict[str, str] | None:
    """Resolve a follow-up to an ambiguous patient-summary request."""
    pending = context.get("pending_patient_summary")
    if not pending:
        return None
    normalized = message.casefold().strip()
    choices = pending["choices"]
    number = re.fullmatch(r"(?:option\s+)?(\d+)", normalized)
    if number:
        index = int(number.group(1)) - 1
        if index in range(len(choices)):
            return choices[index]
    matches = [item for item in choices if normalized in {
        item["code"].casefold(), item["name"].casefold(),
    }]
    return matches[0] if len(matches) == 1 else None


def assistant_available_slots_choice(
    context: dict[str, Any], message: str,
) -> dict[str, str] | None:
    """Resolve a therapist choice requested for an ambiguous availability lookup."""
    pending = context.get("pending_available_slots")
    if not pending:
        return None
    normalized = message.casefold().strip()
    choices = pending["choices"]
    number = re.fullmatch(r"(?:option\s+)?(\d+)", normalized)
    if number:
        index = int(number.group(1)) - 1
        if index in range(len(choices)):
            return choices[index]
    matches = [item for item in choices if normalized in {
        item["code"].casefold(), item["name"].casefold(),
    }]
    return matches[0] if len(matches) == 1 else None


def assistant_attention_payload(
    session, summary_date: date, action: str, entity_query: str = "",
) -> dict[str, Any]:
    """Return disrupted appointments or recorded absences without changing data."""
    if action == "absence_summary":
        therapist_absences = list(session.scalars(select(TherapistAbsence).where(
            TherapistAbsence.date == summary_date
        )))
        patient_absences = list(session.scalars(select(PatientAbsence).where(
            PatientAbsence.date == summary_date
        )))
        items = [
            {"kind": "Therapist", "name": (session.get(Therapist, item.therapist_id).name), "reason": item.reason or "No reason recorded"}
            for item in therapist_absences
        ] + [
            {"kind": "Patient", "name": (session.get(Patient, item.patient_id).name or session.get(Patient, item.patient_id).patient_code), "reason": item.reason or "No reason recorded"}
            for item in patient_absences
        ]
        return {"outcome": "list", "message": f"Absences for {summary_date.isoformat()}.", "items": items}

    if action == "needs_attention":
        rows = list(session.execute(appointment_query(summary_date, summary_date).where(
            Appointment.status == AppointmentStatus.NEEDS_RESCHEDULING
        )))
        items = [{
            "name": row.patient_name or row.patient_code,
            "detail": f"{row.department_name} · {row.therapist_name} · {slot_label(row[0].slot_index)}",
        } for row in rows]
        return {"outcome": "list", "message": f"Appointments needing rescheduling on {summary_date.isoformat()}.", "items": items}

    rows = list(session.execute(appointment_query(summary_date, summary_date).where(
        Appointment.status.in_(ACTIVE_STATUSES)
    )))
    occupied = {(row[0].therapist_id, row[0].slot_index) for row in rows}
    absent_therapists = set(session.scalars(select(TherapistAbsence.therapist_id).where(
        TherapistAbsence.date == summary_date
    )))
    available_slots: dict[int, set[int]] = {}
    for item in session.scalars(select(TherapistAvailability).where(
        TherapistAvailability.day_of_week == summary_date.weekday(),
        TherapistAvailability.available.is_(True),
    )):
        available_slots.setdefault(item.therapist_id, set()).add(item.slot_index)
    therapists = list(session.scalars(
        select(Therapist).where(Therapist.active.is_(True)).order_by(Therapist.name)
    ))
    if entity_query:
        matched_therapists = matching_therapists(session, entity_query)
        if not matched_therapists:
            return {
                "outcome": "not_found",
                "message": (
                    f"I could not find an active therapist matching {entity_query} "
                    f"on {summary_date.isoformat()}."
                ),
            }
        if len(matched_therapists) > 1:
            return {
                "outcome": "needs_clarification",
                "message": "I found more than one therapist with that name. Which therapist do you mean?",
                "itemsLabel": "Matching therapists",
                "items": [
                    {"name": item.name, "detail": item.therapist_code}
                    for item in matched_therapists
                ],
                "choices": [
                    {
                        "number": index + 1,
                        "label": f"{item.name} · {item.therapist_code}",
                    }
                    for index, item in enumerate(matched_therapists)
                ],
            }
        therapists = matched_therapists
    items = []
    meetings = load_meeting_slots(session)
    for therapist in therapists:
        if therapist.id in absent_therapists:
            continue
        for slot in range(len(SLOTS)):
            if therapist.id in available_slots and slot not in available_slots[therapist.id]:
                continue
            if meeting_blocks_slot(meetings, therapist.location_id, summary_date.weekday(), slot):
                continue
            if (therapist.id, slot) not in occupied:
                items.append({"name": therapist.name, "detail": f"{therapist.location.name} · {slot_label(slot)}"})
                if len(items) == 20:
                    break
        if len(items) == 20:
            break
    if entity_query:
        therapist = therapists[0]
        return {
            "outcome": "list",
            "message": (
                f"Available slots for {therapist.name} on {summary_date.isoformat()}: "
                f"{len(items)}."
            ),
            "itemsLabel": "Available slots",
            "items": items,
        }
    return {
        "outcome": "list",
        "message": f"First available therapist slots on {summary_date.isoformat()}.",
        "itemsLabel": "Available slots",
        "items": items,
    }


def monday(value: date) -> date:
    """Return the Monday containing ``value``."""
    return value - timedelta(days=value.weekday())


def parse_date(value: str | None, field: str = "date") -> date:
    """Parse an ISO date for an API request."""
    if not value:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{field} is required")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{field} must use YYYY-MM-DD") from exc


def parse_search_seconds(value: Any) -> float:
    """Accept only the manager-facing solver time limits."""
    if value is None:
        return SOLVER_SETTINGS.max_time_seconds
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Search time must be a supported number of seconds") from exc
    if seconds not in SOLVER_SEARCH_TIME_OPTIONS:
        choices = ", ".join(str(int(option)) for option in SOLVER_SEARCH_TIME_OPTIONS)
        raise ApiError(HTTPStatus.BAD_REQUEST, f"Search time must be one of: {choices} seconds")
    return seconds


def zoho_creator_status() -> dict[str, Any]:
    """Return non-secret status for the Creator appointment-sync connection."""
    settings = settings_from_environment()
    return {
        "configured": settings.configured,
        "connected": bool(ZOHO_CREATOR_CONNECTION.get("access_token")),
        "automaticReconnectConfigured": bool(settings.refresh_token),
        "target": {
            "accountOwner": settings.account_owner,
            "appLinkName": settings.app_link_name,
            "formLinkName": settings.form_link_name,
            "reportLinkName": settings.report_link_name or None,
            "planDetailReportLinkName": settings.plan_detail_report_link_name or None,
        },
        "requiredScopes": list(settings.scopes),
    }


def appointment_query(start: date, end: date):
    """Build the common joined appointment query."""
    return (
        select(
            Appointment,
            Patient.patient_code,
            Patient.name.label("patient_name"),
            Therapist.therapist_code,
            Therapist.name.label("therapist_name"),
            Department.name.label("department_name"),
            Location.name.label("location_name"),
        )
        .join(Patient, Patient.id == Appointment.patient_id)
        .join(Therapist, Therapist.id == Appointment.therapist_id)
        .join(Department, Department.id == Appointment.department_id)
        .join(Location, Location.id == Appointment.location_id)
        .where(Appointment.date >= start, Appointment.date <= end)
        .order_by(Appointment.date, Appointment.slot_index, Therapist.therapist_code)
    )


def serialize_appointment(row) -> dict[str, Any]:
    """Convert a joined appointment row into browser-ready data."""
    appointment = row[0]
    return {
        "id": appointment.id,
        "date": appointment.date.isoformat(),
        "slot": appointment.slot_index,
        "time": slot_label(appointment.slot_index),
        "patientId": appointment.patient_id,
        "patientCode": row.patient_code,
        "patientName": row.patient_name or row.patient_code,
        "therapistId": appointment.therapist_id,
        "therapistCode": row.therapist_code,
        "therapistName": row.therapist_name,
        "departmentId": appointment.department_id,
        "therapy": row.department_name,
        "locationId": appointment.location_id,
        "location": row.location_name,
        "status": appointment.status.value,
        "bundle": appointment.bundle_id,
        "source": appointment.source,
    }


def creator_status(appointment_status: AppointmentStatus) -> str:
    """Map internal states to the existing Creator pick-list values."""
    return {
        AppointmentStatus.PROPOSED: "Scheduled",
        AppointmentStatus.PENDING_CONFIRMATION: "Scheduled",
        AppointmentStatus.CONFIRMED: "Scheduled",
        AppointmentStatus.COMPLETED: "Completed",
        AppointmentStatus.CANCELLED_PATIENT: "Cancelled",
        AppointmentStatus.CANCELLED_OTHER: "Cancelled",
        AppointmentStatus.NEEDS_RESCHEDULING: "Rescheduled",
        AppointmentStatus.NO_SHOW: "Other",
    }[appointment_status]


def creator_appointment_fields(row) -> dict[str, Any]:
    """Build the flat fields required by Creator's therapy-scheduler form."""
    appointment = row[0]
    slot = slot_def(appointment.slot_index)
    patient_code = row.patient_code
    therapy_plan = f"{patient_code} - {row.department_name} - Plan {appointment.treatment_requirement_id}"
    return {
        "Appointment_ID": appointment.id,
        "Patient": row.patient_name or patient_code,
        "Therapist": row.therapist_name,
        "Therapy_Type": row.department_name,
        "Branch": row.location_name,
        "Therapy_Plan": therapy_plan,
        "Appointment_Date": appointment.date.strftime("%d-%b-%Y"),
        "Start": slot.start_time.strftime("%H:%M:%S"),
        "End_Time": slot.end_time.strftime("%H:%M:%S"),
        "Duration_Minutes": 40,
        "Status": creator_status(appointment.status),
        "Notes": f"Generated by Therapy Scheduler. Local appointment #{appointment.id}.",
    }


def creator_plan_detail_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Normalize the Plan_Detail report's field-link names into DB columns."""
    normalized = {
        re.sub(r"[^a-z0-9]", "", str(key).casefold()): value
        for key, value in record.items()
    }

    def value(name: str) -> str | None:
        item = normalized.get(re.sub(r"[^a-z0-9]", "", name.casefold()))
        if item is None:
            return None
        return str(item).strip() or None

    def parsed_date(item: str | None) -> date | None:
        if not item:
            return None
        for pattern in ("%d-%b-%Y", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(item, pattern).date()
            except ValueError:
                continue
        raise ValueError(f"Plan Detail Start Date has an invalid value: {item}")

    def parsed_datetime(item: str | None) -> datetime | None:
        if not item:
            return None
        for pattern in (
            "%d-%b-%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
        ):
            try:
                return datetime.strptime(item, pattern)
            except ValueError:
                continue
        raise ValueError(f"Plan Detail Plan Added Time has an invalid value: {item}")

    creator_record_id = value("ID")
    if not creator_record_id:
        raise ValueError("Zoho Plan Detail row is missing its Creator record ID")
    return {
        "creator_record_id": creator_record_id,
        "registration_id": value("Registration Id"),
        "name": value("Name"),
        "branch": value("Branch"),
        "therapy_type": value("Therapy Type"),
        "specialty": value("Specialty"),
        "weekly_frequency": value("Weekly Frequency"),
        "duration_months": value("Duration Months"),
        "therapist": value("Therapist"),
        "start_date": parsed_date(value("Start Date")),
        "plan_added_time": parsed_datetime(value("Plan Added Time")),
        "status": value("Status"),
    }


def replacement_group(session, appointment: Appointment, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Serialize a vacancy and its advisory same-branch candidate list."""
    department = session.get(Department, appointment.department_id)
    location = session.get(Location, appointment.location_id)
    return {
        "appointmentId": appointment.id,
        "date": appointment.date.isoformat(),
        "time": slot_label(appointment.slot_index),
        "therapy": department.name if department else str(appointment.department_id),
        "branch": location.name if location else str(appointment.location_id),
        "candidates": candidates,
    }


def serialize_preview(
    result: ScheduleResult,
    start: date,
    end: date | None = None,
) -> dict[str, Any]:
    """Serialize a solver result and enrich its references with display names."""
    with SessionLocal() as session:
        patients = {
            item.id: (item.patient_code, item.name or item.patient_code)
            for item in session.scalars(select(Patient))
        }
        therapists = {
            item.id: (item.therapist_code, item.name)
            for item in session.scalars(select(Therapist))
        }
        departments = {item.id: item.name for item in session.scalars(select(Department))}
        locations = {item.id: item.name for item in session.scalars(select(Location))}
        # Therapies left out on purpose (school-going clinicians): listed with their reason,
        # never counted as unplaced demand.
        from services.school_going_doctors import school_going_ids
        school_going_ids_now = school_going_ids(session)
        left_out = list(session.execute(
            select(TreatmentRequirement.patient_id, TreatmentRequirement.department_id,
                   TreatmentRequirement.assigned_therapist_id, TreatmentRequirement.sessions_per_week)
            .join(Patient, Patient.id == TreatmentRequirement.patient_id)
            .where(TreatmentRequirement.active.is_(True), Patient.active.is_(True),
                   TreatmentRequirement.assigned_therapist_id.in_(school_going_ids_now))
            .order_by(TreatmentRequirement.patient_id, TreatmentRequirement.sequence_order)
        )) if school_going_ids_now else []
        # School children staff unticked ("Add in schedule"): every therapy is left out on purpose.
        from services.school_children_schedule import not_in_schedule_ids
        unticked_children = not_in_schedule_ids(session)
        unticked_rows = list(session.execute(
            select(TreatmentRequirement.patient_id, TreatmentRequirement.department_id,
                   TreatmentRequirement.assigned_therapist_id, TreatmentRequirement.sessions_per_week)
            .join(Patient, Patient.id == TreatmentRequirement.patient_id)
            .where(TreatmentRequirement.active.is_(True), Patient.active.is_(True),
                   TreatmentRequirement.patient_id.in_(unticked_children))
            .order_by(TreatmentRequirement.patient_id, TreatmentRequirement.sequence_order)
        )) if unticked_children else []
    school_going = [{
        "patientCode": patients.get(patient_id, (str(patient_id), ""))[0],
        "therapy": departments.get(department_id, str(department_id)),
        "therapist": therapists.get(therapist_id, ("", str(therapist_id)))[1],
        "sessionsPerWeek": weekly,
        "reason": reason,
        "reasonLabel": UNMET_REASON_LABELS[reason],
    } for reason, rows in (("SCHOOL_CHILD_NOT_IN_SCHEDULE", unticked_rows), ("THERAPIST_SCHOOL_GOING", [
        row for row in left_out if row[0] not in unticked_children]))
        for patient_id, department_id, therapist_id, weekly in rows]
    appointments = []
    for item in result.appointments:
        patient_code, patient_name = patients.get(item.patient_id, (str(item.patient_id), str(item.patient_id)))
        therapist_code, therapist_name = therapists.get(
            item.therapist_id, (str(item.therapist_id), str(item.therapist_id))
        )
        appointments.append({
            "id": None,
            "date": item.date.isoformat(),
            "slot": item.slot_index,
            "time": slot_label(item.slot_index),
            "patientId": item.patient_id,
            "patientCode": patient_code,
            "patientName": patient_name,
            "therapistId": item.therapist_id,
            "therapistCode": therapist_code,
            "therapistName": therapist_name,
            "departmentId": item.department_id,
            "therapy": departments.get(item.department_id, str(item.department_id)),
            "locationId": item.location_id,
            "location": locations.get(item.location_id, str(item.location_id)),
            "status": item.status,
            "bundle": item.bundle_id,
            "source": "solver-preview",
        })
    unmet = []
    for item in result.unmet:
        record = asdict(item)
        record["patientCode"] = patients.get(item.patient_id, (str(item.patient_id), ""))[0]
        record["therapy"] = departments.get(item.department_id, str(item.department_id))
        record["reasonLabel"] = UNMET_REASON_LABELS.get(
            item.reason, item.reason.replace("_", " ").title()
        )
        record["secondaryReasonLabels"] = [
            UNMET_REASON_LABELS.get(reason, reason.replace("_", " ").title())
            for reason in item.secondary_reasons
        ]
        unmet.append(record)
    return {
        "start": start.isoformat(),
        "end": (end or start + timedelta(days=SCHEDULING_WEEK_DAYS - 1)).isoformat(),
        "status": result.status,
        "requested": result.requested_sessions,
        "scheduled": result.scheduled_sessions,
        "unscheduled": sum(item.missing_sessions for item in result.unmet),
        "validation": result.validation,
        "statistics": result.statistics,
        "appointments": appointments,
        "unmet": unmet,
        "schoolGoing": school_going,
        "canSave": result.status in ("OPTIMAL", "FEASIBLE") and not any(result.validation.values()),
    }


def next_planning_date() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)


def _pending_rescheduling():
    """Hide archived queue items only until the appointment changes again."""
    archived = select(AuditLog.id).where(
        AuditLog.entity == "appointment:" + cast(Appointment.id, String),
        AuditLog.action == "rescheduling_archived",
        AuditLog.timestamp >= Appointment.updated_at,
        AuditLog.old_value == cast(Appointment.status, String),
    ).exists()
    return (
        Appointment.status.in_((AppointmentStatus.NEEDS_RESCHEDULING, AppointmentStatus.CANCELLED_PATIENT))
        & Appointment.id.notin_(reserved_source_ids())
        & ~archived
    )


def overview_payload(today: date | None = None) -> dict[str, Any]:
    """Return the counts and operational health shown in the shell."""
    today = today or date.today()
    week_start = monday(today)
    week_end = week_start + timedelta(days=5)
    with SessionLocal() as session:
        patient_count = session.scalar(select(func.count(Patient.id)).where(Patient.active.is_(True))) or 0
        therapist_count = session.scalar(
            select(func.count(Therapist.id)).where(Therapist.active.is_(True))
        ) or 0
        week_count = session.scalar(select(func.count(Appointment.id)).where(
            Appointment.date >= week_start,
            Appointment.date <= week_end,
            Appointment.status.in_(ACTIVE_STATUSES),
        )) or 0
        today_count = session.scalar(select(func.count(Appointment.id)).where(
            Appointment.date == today,
            Appointment.status.in_(ACTIVE_STATUSES),
        )) or 0
        attention_count = session.scalar(select(func.count(Appointment.id)).where(
            _pending_rescheduling(),
        )) or 0
        # The isolated fixture has no import staging tables or import workflow.
        warning_count = 0 if WORKSPACE_CONTEXT.get() is not None else (
            session.scalar(select(func.count(ImportWarning.id))) or 0
        )
        active_requirements = session.scalar(select(func.count(TreatmentRequirement.id)).where(
            TreatmentRequirement.active.is_(True)
        )) or 0
    return {
        "today": today.isoformat(),
        "nextPlanningDate": next_planning_date().isoformat(),
        "weekStart": week_start.isoformat(),
        "patients": patient_count,
        "therapists": therapist_count,
        "appointmentsThisWeek": week_count,
        "appointmentsToday": today_count,
        "needsAttention": attention_count,
        "activeRequirements": active_requirements,
        "importWarnings": warning_count,
        "slotLabels": [slot_label(index) for index in range(len(SLOTS))],
        "schedulingWeekDays": SCHEDULING_WEEK_DAYS,
    }


def calendar_department_names(session: Any) -> dict[int, str]:
    """Zoho department names for the calendar; empty when no Thanal bindings exist."""
    try:
        from main_workflow.thanal_export import department_names
        return department_names(session)
    except Exception:  # noqa: BLE001 - a display label must never break the calendar
        session.rollback()
        return {}


def daily_overview_payload(location: str = "", today: date | None = None) -> dict[str, Any]:
    """Today's saved sessions and shift capacity for exactly one active centre."""
    from services.clinical_workload import daily_capacity
    from services.holidays import closed_centres

    today = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    with SessionLocal() as session:
        centres = [{"id": row.id, "name": row.name} for row in session.scalars(
            select(Location).where(Location.active.is_(True)).order_by(Location.name, Location.id)
        )]
        result = {"today": today.isoformat(), "centres": centres}
        if not centres:
            return result
        centre = next((c for c in centres if str(c["id"]) == location), None) if location else centres[0]
        if not centre:
            raise ApiError(400, "Choose an active centre.")
        centre_id = centre["id"]
        holiday = closed_centres(session, today).get(centre_id)
        rows = session.execute(appointment_query(today, today).where(Appointment.location_id == centre_id))
        sessions, released, occupied = [], set(), set()
        for row in rows:
            visit = row[0]
            key = (visit.therapist_id, visit.slot_index)
            if visit.status in (AppointmentStatus.CANCELLED_PATIENT, AppointmentStatus.CANCELLED_OTHER):
                released.add(key)
            elif visit.status in ACTIVE_STATUSES or visit.status == AppointmentStatus.NO_SHOW:
                sessions.append(serialize_appointment(row))
                occupied.add(key)
        sessions.sort(key=lambda item: slot_def(item["slot"]).start_time)
        return {
            **result, "centre": centre, "holiday": holiday, "appointments": sessions,
            "cancelledSlots": len(released), "refilledSlots": len(released & occupied),
            **daily_capacity(session, today, centre_id, occupied, bool(holiday)),
        }


def schedule_payload(start: date, days: int) -> dict[str, Any]:
    """Return appointments and filter data for a date range."""
    end = start + timedelta(days=days - 1)
    with SessionLocal() as session:
        rows = list(session.execute(appointment_query(start, end).where(
            Appointment.status.in_(ACTIVE_STATUSES) | (
                (Appointment.status.in_((AppointmentStatus.NEEDS_RESCHEDULING,
                                        AppointmentStatus.CANCELLED_PATIENT, AppointmentStatus.CANCELLED_OTHER)))
                & Appointment.id.notin_(reserved_source_ids())
            )
        )))
        zoho_departments = calendar_department_names(session)
        from services.shift_service import calendar_shift_data
        therapist_rows = list(session.scalars(select(Therapist).order_by(Therapist.name)))
        # Sessions of the bookings shown always get a row, even after a shift stops using that time.
        shift_data = calendar_shift_data(session, therapist_rows, {row[0].slot_index for row in rows})
        meeting_slots = load_meeting_slots(session)
        from services.holidays import holidays_on
        holidays = [{"date": day.isoformat(), "locationId": row.location_id, "name": row.name}
                    for day in (start + timedelta(days=offset) for offset in range(days))
                    for row in holidays_on(session, day)]
        therapists = [{
            "id": item.id,
            "code": item.therapist_code,
            "name": item.name,
            "department": item.department.name,
            "departmentId": item.department_id,
            # Zoho's real Department (for example "Physiotherapy"), not the consultation.
            "zohoDepartment": zoho_departments.get(item.department_id),
            "location": item.location.name,
            "locationId": item.location_id,
            "active": item.active,
            **shift_data["therapistShifts"][item.id],
        } for item in therapist_rows]
        departments = [{"id": item.id, "name": item.name} for item in session.scalars(
            select(Department).where(Department.active.is_(True)).order_by(Department.name)
        )]
        locations = [{"id": item.id, "name": item.name, "capacity": item.capacity} for item in session.scalars(
            select(Location).where(Location.active.is_(True)).order_by(Location.name)
        )]
        patients = [{
            "id": item.id,
            "code": item.patient_code,
            "name": item.name or item.patient_code,
        } for item in session.scalars(
            select(Patient).where(Patient.active.is_(True)).order_by(Patient.patient_code)
        )]
        patient_plans: dict[str, list[dict[str, Any]]] = {}
        for patient_id, therapy, frequency in session.execute(
            select(TreatmentRequirement.patient_id, Department.name, TreatmentRequirement.sessions_per_week)
            .join(Department, Department.id == TreatmentRequirement.department_id)
            .where(TreatmentRequirement.active.is_(True))
            .order_by(TreatmentRequirement.patient_id, TreatmentRequirement.sequence_order, TreatmentRequirement.id)
        ):
            patient_plans.setdefault(str(patient_id), []).append({
                "therapy": therapy, "sessionsPerWeek": frequency,
            })
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": days,
        "appointments": [serialize_appointment(row) for row in rows],
        "patientPlans": patient_plans,
        "staffCancellationEnabled": True,
        "therapists": therapists,
        "patients": patients,
        "departments": departments,
        "locations": locations,
        # Every session in clock order (shift times included), each clinician's shift
        # (above), and the shift names for the calendar filter.
        "sessions": shift_data["sessions"],
        "slotLabels": shift_data["slotLabels"],
        "centreSessions": shift_data["centreSessions"],
        "defaultSessions": shift_data["defaultSessions"],
        "shiftOptions": shift_data["shiftOptions"],
        "holidays": holidays,
        "meetingSlots": [
            {"locationId": centre, "weekday": weekday, "start": slot_def(slot).start_time.strftime("%H:%M"),
             "end": slot_def(slot).end_time.strftime("%H:%M")}
            for (centre, weekday), slots in meeting_slots.items() for slot in sorted(slots)
        ],
    }


def patients_payload(query: str = "") -> dict[str, Any]:
    """Return patient directory rows with treatment-plan summaries."""
    query = " ".join(query.lower().split())  # Any run of spaces counts as one (Zoho names may hold two).
    with SessionLocal() as session:
        requirement_counts = dict(session.execute(
            select(TreatmentRequirement.patient_id, func.count(TreatmentRequirement.id))
            .where(TreatmentRequirement.active.is_(True))
            .group_by(TreatmentRequirement.patient_id)
        ).all())
        patients = list(session.scalars(select(Patient).order_by(Patient.patient_code)))
        # Each child's centre(s), for the Centre filter: from active plans, else any earlier plan.
        active_centres: dict[int, set[str]] = {}
        any_centres: dict[int, set[str]] = {}
        for patient_id, active, centre in session.execute(
            select(TreatmentRequirement.patient_id, TreatmentRequirement.active, Location.name)
            .join(Location, Location.id == TreatmentRequirement.location_id)
        ):
            any_centres.setdefault(patient_id, set()).add(centre)
            if active:
                active_centres.setdefault(patient_id, set()).add(centre)
        from services.shift_service import load_catalog
        load_catalog(session)  # Shift session times (e.g. 12:35) for the preference labels.
        preference_rows: dict[int, list[PatientAvailability]] = {}
        for item in session.scalars(select(PatientAvailability).where(
            PatientAvailability.available.is_(True),
            PatientAvailability.preference_score > 0,
        )):
            preference_rows.setdefault(item.patient_id, []).append(item)
        streaks = cancellation_streaks(session, datetime.now(ZoneInfo("Asia/Kolkata")).date())
    rows = []
    for patient in patients:
        searchable = " ".join(f"{patient.patient_code} {patient.name or ''}".lower().split())
        if query and query not in searchable:
            continue
        day_label, time_label = preference_labels(*summarize_preference(patient, preference_rows.get(patient.id, [])))
        rows.append({
            "id": patient.id,
            "code": patient.patient_code,
            "name": patient.name or "Name not provided",
            "schoolGoing": patient.school_going,
            "preferenceDay": day_label,
            "preferencePeriod": time_label,
            "active": patient.active,
            "therapies": requirement_counts.get(patient.id, 0),
            "cancelStreak": streaks.get(patient.id, 0),
            "centres": sorted(active_centres.get(patient.id) or any_centres.get(patient.id) or []),
        })
    return {"patients": rows, "total": len(rows),
            "cancelStreakWarning": CANCELLATION_STREAK_WARNING}


def serialize_patient_preferences(session, patient: Patient) -> dict[str, Any]:
    """Return one patient's preferences and current prescribed therapy plan."""
    _, choices = patient_session_choices(session, patient.id)  # Also loads shift session times.
    availability = list(session.scalars(select(PatientAvailability).where(
        PatientAvailability.patient_id == patient.id,
        PatientAvailability.available.is_(True),
        PatientAvailability.preference_score > 0,
    )))
    preferred_days, preferred_times = summarize_preference(patient, availability)
    progress = {item["requirementId"]: item for item in course_progress(session, [patient.id]).get(patient.id, [])}
    from services.school_going_doctors import school_going_ids
    from services.school_children_schedule import schedule_state
    school_going = school_going_ids(session)
    plan = [{
        "therapy": therapy,
        "clinician": clinician,
        "sessionsPerWeek": frequency,
        "durationMonths": duration,
        "sessions": progress.get(requirement_id, {}).get("sessions", 0),
        "target": progress.get(requirement_id, {}).get("target"),
        "complete": progress.get(requirement_id, {}).get("complete", False),
        # The planner leaves school-going clinicians out; the plan shows why instead of a count.
        "schoolGoing": clinician_id in school_going,
    } for requirement_id, therapy, clinician, frequency, duration, clinician_id in session.execute(
        select(TreatmentRequirement.id, Department.name, Therapist.name, TreatmentRequirement.sessions_per_week,
               TreatmentRequirement.duration_months, Therapist.id)
        .join(TreatmentRequirement, TreatmentRequirement.department_id == Department.id)
        .outerjoin(Therapist, Therapist.id == TreatmentRequirement.assigned_therapist_id)
        .where(TreatmentRequirement.patient_id == patient.id, TreatmentRequirement.active.is_(True))
        .order_by(TreatmentRequirement.sequence_order, TreatmentRequirement.id)
    )]
    return {
        "patient": {
            "id": patient.id,
            "code": patient.patient_code,
            "name": patient.name or patient.patient_code,
            "active": patient.active,
        },
        "preference": {
            "days": preferred_days,
            "times": preferred_times,
        },
        # The child's own clinicians' session start times (their shifts), in clock order.
        "startTimes": [start_hhmm(slot) for slot in choices],
        # For reference beside the day picker: the child comes this many times a week.
        "visitsPerWeek": visits_per_week(session, patient.id),
        "plan": plan,
        # "(S)"/"School" children only: the "Add in schedule" tick (ticked unless staff unticked it).
        "school": schedule_state(session, patient),
        "cancelStreak": cancellation_streaks(
            session, datetime.now(ZoneInfo("Asia/Kolkata")).date(), [patient.id]).get(patient.id, 0),
        "cancelStreakWarning": CANCELLATION_STREAK_WARNING,
    }


def patient_preferences_payload(patient_id: int) -> dict[str, Any]:
    """Fetch the recurring availability and preference table for one patient."""
    with SessionLocal() as session:
        patient = session.get(Patient, patient_id)
        if patient is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "Patient not found")
        return serialize_patient_preferences(session, patient)


def therapists_payload(start: date) -> dict[str, Any]:
    """Return therapist directory rows and selected-week workload."""
    from services.clinical_workload import weekly_workload

    with SessionLocal() as session:
        therapists = list(session.scalars(select(Therapist).order_by(Therapist.name)))
        from services.shift_service import calendar_shift_data, centre_shift_options
        shifts = calendar_shift_data(session, therapists)["therapistShifts"]
        centre_shifts = centre_shift_options(session, [item.location_id for item in therapists])
        from services.school_going_doctors import school_going_ids
        from services.therapist_work_days import days_for, work_days_map
        school_going = school_going_ids(session)
        work_days = work_days_map(session)
        workload = weekly_workload(session, start, therapists, shifts, work_days)
        rows = [{
            "id": item.id,
            "code": item.therapist_code,
            "name": item.name,
            "department": item.department.name,
            "location": item.location.name,
            "locationId": item.location_id,
            **workload[item.id],
            "active": item.active,
            "shiftId": shifts[item.id]["shiftId"],
            "shiftName": shifts[item.id]["shiftName"],
            "shiftNeedsCheck": shifts[item.id]["shiftNeedsCheck"],
            # The centre has no active shift: not scheduled until assigned to a new one.
            "noShift": shifts[item.id]["shiftId"] is None and not shifts[item.id]["shiftDefault"],
            # School-going clinicians are left out of planning (staff can still add visits by hand).
            "schoolGoing": item.id in school_going,
            # Weekdays they are planned on (Monday = 0 ... Saturday = 5); all six unless staff unticked days.
            "workDays": sorted(days_for(work_days, item.id)),
        } for item in therapists]
    return {"therapists": rows, "weekStart": start.isoformat(), "centreShifts": centre_shifts}


def _rescheduling_version(appointments) -> str:
    """Identify the exact shared list reviewed by the person clearing it."""
    values = sorted((a.id, a.status.value, a.updated_at.isoformat()) for a in appointments)
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def clear_rescheduling(version: str) -> dict[str, int]:
    """Archive a reviewed list without modifying the underlying appointments."""
    actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
    with SessionLocal() as session, session.begin():
        items = list(session.scalars(select(Appointment).where(_pending_rescheduling())
                                    .order_by(Appointment.id).with_for_update()))
        if version != _rescheduling_version(items):
            raise ApiError(HTTPStatus.CONFLICT, "The list changed. Review it before clearing again.")
        for item in items:
            session.add(AuditLog(action="rescheduling_archived", entity=f"appointment:{item.id}",
                                 old_value=item.status.value, user=actor))
        return {"cleared": len(items)}


def operations_payload(today: date | None = None) -> dict[str, Any]:
    """Return absence history and appointments awaiting rescheduling."""
    with SessionLocal() as session:
        therapist_absences = list(session.execute(
            select(TherapistAbsence, Therapist.therapist_code, Therapist.name)
            .join(Therapist, Therapist.id == TherapistAbsence.therapist_id)
            .order_by(TherapistAbsence.date.desc(), TherapistAbsence.id.desc())
            .limit(20)
        ))
        patient_absences = list(session.execute(
            select(PatientAbsence, Patient.patient_code, Patient.name)
            .join(Patient, Patient.id == PatientAbsence.patient_id)
            .order_by(PatientAbsence.date.desc(), PatientAbsence.id.desc())
            .limit(20)
        ))
        # Show the same all-date list counted by the Operations badge.
        attention_rows = list(session.execute(
            appointment_query(date.min, date.max).where(_pending_rescheduling())
        ))
    absences = [{
        "kind": "Therapist",
        "code": row.therapist_code,
        "name": row.name,
        "date": row[0].date.isoformat(),
        "fullDay": row[0].full_day,
        "reason": row[0].reason or "No reason provided",
    } for row in therapist_absences] + [{
        "kind": "Patient",
        "code": row.patient_code,
        "name": row.name or row.patient_code,
        "date": row[0].date.isoformat(),
        "fullDay": row[0].full_day,
        "reason": row[0].reason or "No reason provided",
    } for row in patient_absences]
    absences.sort(key=lambda item: item["date"], reverse=True)
    return {
        "absences": absences[:20],
        "reschedulingVersion": _rescheduling_version(row[0] for row in attention_rows),
        "needsRescheduling": [serialize_appointment(row) for row in attention_rows],
    }


MOVE_OPTION_TTL = timedelta(minutes=15)
MOVE_PREVIEW_LOCK = Lock()


def _move_context() -> tuple[Any, str]:
    context = WORKSPACE_CONTEXT.get() or {}
    return context.get("flow"), context.get("admin_user", "scheduler_manager")


def move_options_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Drag-to-move: the planner's checked options plus (when configured) the AI's ideas and reasons."""
    from services import move_ai
    from services.visit_move import DayPlan, move_request

    dragged = datetime.now(timezone.utc)  # Before the AI thinks: the late-child grace is judged at this moment.
    try:
        appointment_id, slot = int(body.get("appointmentId")), int(body.get("slot"))
    except (TypeError, ValueError) as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a visit and a new start time") from exc
    with SessionLocal() as session:
        appointment = session.get(Appointment, appointment_id)
        if appointment is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "This visit is no longer on the calendar")
        plan = DayPlan(session, appointment.date)
        try:
            request = move_request(plan, appointment_id, slot)
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        context = WORKSPACE_CONTEXT.get() or {}
        # The day is loaded: give the database connection back before the AI thinks (up to a
        # minute or more), so several drags at once never starve the app's connection pool.
        session.close()
        # The AI plans from the whole day; every plan it gives is checked against every rule.
        # The AI is the only planner (decided 25 Nov 2026); without a valid AI plan nothing is offered.
        use_ai = body.get("ai", True) is not False and move_ai.enabled()
        ai = move_ai.suggest(plan, request, sessions=context.get("sessions")) if use_ai else {
            "status": "off", "note": "AI planning is not set up yet (no API key), so visits cannot be moved by dragging."}
        result = move_ai.as_result(request, ai) if ai.get("status") == "ok" else {**request, "planner": "ai", "ai": ai}
    previews = workspace_previews()
    now = datetime.now(timezone.utc)
    token = str(uuid4())
    with MOVE_PREVIEW_LOCK:  # Drags are planned in parallel; never change the dict while another reads it.
        for key in [k for k, v in list(previews.items()) if isinstance(v, dict) and v.get("kind") == "move"
                    and now - v["created"] >= MOVE_OPTION_TTL]:
            previews.pop(key, None)
        previews[token] = {"kind": "move", "created": now, "dragged": dragged, "result": result}
    return {**result, "token": token, "autoOffer": staff_addition_auto_offer_for(appointment.date, appointment.location_id)}


def fixed_move_payload(body: dict, *, save: bool) -> dict:
    """Only a reviewed, unexpired weekly option may be applied."""
    from services import fixed_move

    previews = workspace_previews()
    context = WORKSPACE_CONTEXT.get() or {}
    try:
        if not save:
            request = {key: body.get(key) for key in ("locationId", "startDate", "entryId", "slot")}
            with SessionLocal() as session:
                result = fixed_move.preview(session, request, sessions=context.get("sessions"))
            token = str(uuid4())
            if result["options"]:
                previews[token] = {"kind": "weekly_move", "created": datetime.now(timezone.utc),
                                   "request": request, "result": result}
            return {**result, "token": token}
        token = str(body.get("token", ""))
        item = previews.get(token)
        if (not item or item.get("kind") != "weekly_move"
                or datetime.now(timezone.utc) - item["created"] >= MOVE_OPTION_TTL):
            raise ValueError("This preview expired. Please drag the visit again.")
        with MEETING_WRITE_LOCK, SessionLocal() as session, session.begin():
            count = fixed_move.apply(session, item["request"], item["result"], body.get("option"),
                                     actor=context.get("admin_user", "scheduler_manager"))
        return {"moved": count}
    except ValueError as exc:
        raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc


def fixed_suggestions_payload(body: dict[str, Any], *, plan: bool) -> dict[str, Any]:
    """Fixed Schedule: free slots at once, or (``plan``) back to back by moving other children."""
    from services.fixed_suggestions import back_to_back, suggestions

    with SessionLocal() as session:
        try:
            if plan:
                return back_to_back(session, body, sessions=(WORKSPACE_CONTEXT.get() or {}).get("sessions"))
            return suggestions(session, body)
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc


def convert_therapy_names() -> dict[str, Any]:
    """Ask the AI once for the missing Malayalam therapy names; they are used straight away."""
    from services.therapy_names import convert_missing, overview

    sessions = (WORKSPACE_CONTEXT.get() or {}).get("sessions")
    if sessions is None:
        raise ApiError(HTTPStatus.CONFLICT, "Malayalam names are available in daily operations only")
    result = convert_missing(sessions)
    with SessionLocal() as session:
        return {**overview(session), **result}


def move_apply_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Apply the option staff picked (checked again against the current calendar)."""
    from services.visit_move import apply_option

    stored = workspace_previews().get(str(body.get("token", "")))
    if (not isinstance(stored, dict) or stored.get("kind") != "move"
            or datetime.now(timezone.utc) - stored["created"] >= MOVE_OPTION_TTL):
        raise ApiError(HTTPStatus.CONFLICT, "These options expired. Drag the visit again.")
    option = next((o for o in stored["result"]["options"] if o["id"] == body.get("optionId")), None)
    if option is None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Choose one of the options")
    flow, actor = _move_context()
    option = {**option, "date": stored["result"]["date"], "package": stored["result"]["package"]}
    with MEETING_WRITE_LOCK, SessionLocal() as session:
        try:
            result = apply_option(session, flow, option, actor=actor, messaging=body.get("messaging", "confirm"),
                                  dragged_at=stored.get("dragged"), shown_at=stored["created"])
        except ValueError as exc:
            session.rollback()
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        session.commit()
    with MOVE_PREVIEW_LOCK:
        workspace_previews().pop(str(body.get("token")), None)
    return result


def _history_target(session, day: date, body: dict[str, Any]) -> tuple[int | None, str]:
    from services.visit_move import plan_target

    action = body.get("action", "restore")
    try:
        if action == "undo":  # One exact change: the one given, or the latest not yet undone.
            return (int(body["versionId"]) if body.get("versionId") else None), "undo"
        if action == "reset":
            baseline = plan_target(session, day)
            if body.get("versionId") is not None and int(body["versionId"]) != baseline:
                raise ValueError("The initial plan differs from this preview. Review Reset again.")
            return baseline, "reset"
        return int(body.get("versionId")), "restore"
    except (TypeError, ValueError) as exc:
        raise ApiError(HTTPStatus.CONFLICT, str(exc) if isinstance(exc, ValueError) and str(exc) else
                       "Choose a version") from exc


def history_preview_payload(body: dict[str, Any]) -> dict[str, Any]:
    """What Undo, Reset or Restore would change, before staff confirm."""
    from services.visit_move import restore_preview, undo_preview

    day = parse_date(body.get("date"))
    with SessionLocal() as session:
        version_id, action = _history_target(session, day, body)
        try:
            preview = (undo_preview(session, day, version_id) if action == "undo"
                       else restore_preview(session, day, version_id))
            return {**preview, "action": action, "autoOffer": staff_addition_auto_offer_for(day)}
        except LookupError as exc:
            raise ApiError(HTTPStatus.NOT_FOUND, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc


def history_apply_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Undo one exact change, reset to the scheduler's plan, or restore an earlier version."""
    from services.visit_move import restore, undo

    day = parse_date(body.get("date"))
    flow, actor = _move_context()
    with MEETING_WRITE_LOCK, SessionLocal() as session:
        version_id, action = _history_target(session, day, body)
        try:
            result = (undo(session, flow, day, version_id, actor=actor, messaging=body.get("messaging", "confirm"))
                      if action == "undo" else
                      restore(session, flow, day, version_id, kind=action, actor=actor,
                              messaging=body.get("messaging", "confirm")))
        except LookupError as exc:
            session.rollback()
            raise ApiError(HTTPStatus.NOT_FOUND, str(exc)) from exc
        except ValueError as exc:
            session.rollback()
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        session.commit()
    return result


def staff_addition_auto_offer_for(target: date | None, location_id: int | None = None) -> bool:
    """True when a staff addition will join the initial daily WhatsApp offers."""
    flow = (WORKSPACE_CONTEXT.get() or {}).get("flow")
    if flow is None or target is None:
        return False
    from services.therapy_schedule_template import staff_addition_auto_offer

    return staff_addition_auto_offer(flow, target, location_id)


class TherapySchedulerHandler(SimpleHTTPRequestHandler):
    """Serve the SPA and a compact JSON API."""

    server_version = "EICTherapyScheduler/1.0"
    # Azure Container Instances forwards the public endpoint through an HTTP/1.1
    # proxy.  Match that protocol so compact JSON API responses are flushed and
    # forwarded consistently alongside static assets.
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def handle_one_request(self) -> None:
        # A handler may serve several HTTP/1.1 requests. Never reuse an identity.
        self.portal_checked = False
        self.portal_user = None
        self.portal_machine = False
        self.portal_cookie = None
        super().handle_one_request()

    def log_message(self, format_string: str, *args) -> None:
        safe_args = list(args)
        if safe_args and isinstance(safe_args[0], str):
            safe_args[0] = sanitized_request_line(safe_args[0])
        print(f"[{self.log_date_time_string()}] {format_string % tuple(safe_args)}")

    def end_headers(self) -> None:
        cookie = getattr(self, "portal_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
            self.portal_cookie = None
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        from services.portal_auth import enabled
        if enabled():
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().do_HEAD()

    def send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        # Authorization may reject a POST before its body has been read. Never
        # interpret that leftover body as the next request on a reused socket.
        rejected_post = self.command == "POST" and status >= 400
        if rejected_post:
            self.close_connection = True
        identity = getattr(self, "portal_user", None)
        if identity and self.command == "POST" and 200 <= status < 300:
            from services.portal_access import accounts
            accounts().audit(identity["email"], "POST " + urlparse(self.path).path[:190])
        encoded = json.dumps(payload, default=self.json_default).encode("utf-8")
        self.send_response(status)
        if rejected_post:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def send_html(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        identity = getattr(self, "portal_user", None)
        if identity and identity["role"] == "admin" and 'id="sidebar"' in body and 'src="/portal.js"' not in body:
            body = body.replace("</head>", '<link rel="stylesheet" href="/portal.css"><script src="/portal.js" defer></script></head>')
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def send_text(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        """Send a compact plain-text response required by Meta verification."""
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    @staticmethod
    def json_default(value: Any):
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if hasattr(value, "value"):
            return value.value
        raise TypeError(f"Cannot serialize {type(value).__name__}")

    def read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid content length") from exc
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON") from exc

    def read_raw_body(self, maximum_bytes: int = MAX_WEBHOOK_BODY_BYTES) -> bytes:
        """Read a bounded raw request body before signature verification."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid content length") from exc
        if length < 1:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Request body is required")
        if length > maximum_bytes:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large")
        return self.rfile.read(length)

    def handle_whatsapp_webhook(self) -> None:
        """Authenticate and acknowledge Meta events without scheduling side effects."""
        settings = webhook_settings_from_environment()
        if settings is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "WhatsApp webhook is not configured")
        raw_body = self.read_raw_body()
        if not valid_webhook_signature(
            raw_body, self.headers.get("X-Hub-Signature-256"), settings.app_secret
        ):
            raise ApiError(HTTPStatus.UNAUTHORIZED, "Invalid WhatsApp webhook signature")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "WhatsApp webhook body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "WhatsApp webhook body must be an object")
        from main_workflow.config import enabled as main_workflow_enabled

        if main_workflow_enabled():
            from main_workflow.mount import route_webhook as route_main_webhook

            try:
                payload = route_main_webhook(payload)
            except Exception:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Could not save operations webhook event") from None
        if os.getenv("FLOW_TEST_LIVE", "false").lower() == "true":
            from flow_test.mount import route_webhook

            try:
                payload = route_webhook(payload)
            except Exception:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Could not save test webhook event") from None
        summary = webhook_event_summary(payload)
        print(
            "Received authenticated WhatsApp webhook "
            f"object={summary['object']} entries={summary['entryCount']} "
            f"statusCounts={summary.get('statusCounts', {})} "
            f"failureCodes={summary.get('failureCodes', {})}"
        )
        if main_workflow_enabled():
            # The full app owns its selected workflow store. Never fall through
            # to the old main database/help queue while using test records.
            self.send_json({"ok": True})
            return
        phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
        if phone_number_id:
            try:
                with SessionLocal() as session:
                    recorded = record_button_clicks(session, payload, phone_number_id)
                    queued = queue_help_replies(session, payload, phone_number_id)
            except Exception as exc:
                print(f"WhatsApp webhook storage error type={type(exc).__name__}")
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Could not save webhook event") from None
            if recorded:
                print(f"WhatsApp button clicks recorded={recorded}")
            if queued:
                print(f"WhatsApp Help auto-replies queued={queued}")
        self.send_json({"ok": True})

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        try:
            from services.portal_access import dispatch as portal_dispatch
            if portal_dispatch(self):
                return
            if WORKSPACE_CONTEXT.get() is None:
                from main_workflow.mount import dispatch_root

                if dispatch_root(self):
                    return
            if parsed.path == "/api/workflow/status":
                from main_workflow.config import enabled

                self.send_json({"enabled": enabled(), "path": "/" if enabled() else None})
                return
            if parsed.path == "/workflow" or parsed.path.startswith("/workflow/"):
                from main_workflow.mount import dispatch

                dispatch(self)
                return
            if parsed.path == "/test" or parsed.path.startswith("/test/"):
                from flow_test.mount import dispatch

                dispatch(self)
                return
            if parsed.path == "/webhooks/whatsapp":
                self.send_text(whatsapp_webhook_challenge(parse_qs(parsed.query)))
                return
            if parsed.path == "/oauth/zoho/start":
                self.start_zoho_oauth()
                return
            if parsed.path == "/oauth/zoho/callback":
                self.complete_zoho_oauth(parse_qs(parsed.query))
                return
            if parsed.path == "/api/zoho/status":
                self.send_json(zoho_creator_status())
                return
            if parsed.path == "/api/daily-overview":
                self.send_json(daily_overview_payload(parse_qs(parsed.query).get("centre", [""])[0]))
                return
            if parsed.path == "/api/overview":
                self.send_json(overview_payload())
                return
            if parsed.path == "/api/schedule":
                params = parse_qs(parsed.query)
                start = parse_date(params.get("start", [monday(date.today()).isoformat()])[0], "start")
                days = min(14, max(1, int(params.get("days", ["6"])[0])))
                self.send_json(schedule_payload(start, days))
                return
            if parsed.path == "/api/schedule/history":
                from services.schedule_history import history_payload

                day = parse_date(parse_qs(parsed.query).get("date", [None])[0])
                with SessionLocal() as session:
                    self.send_json(history_payload(session, day))
                return
            if parsed.path == "/api/patients":
                params = parse_qs(parsed.query)
                self.send_json(patients_payload(params.get("q", [""])[0]))
                return
            match = re.fullmatch(r"/api/patients/(\d+)/activation", parsed.path)
            if match:
                from services.patient_activation_service import activation_review
                with SessionLocal() as session:
                    patient = session.get(Patient, int(match.group(1)))
                    if patient is None:
                        raise ApiError(HTTPStatus.NOT_FOUND, "Patient not found")
                    self.send_json(activation_review(session, patient))
                return
            match = re.fullmatch(r"/api/patients/(\d+)/preferences", parsed.path)
            if match:
                self.send_json(patient_preferences_payload(int(match.group(1))))
                return
            if parsed.path == "/api/shifts":
                self.send_json(self.shifts_view(parse_qs(parsed.query)))
                return
            if parsed.path == "/api/meetings":
                raw = parse_qs(parsed.query).get("location", [""])[0]
                with SessionLocal() as session:
                    self.send_json(meetings_overview(session, int(raw) if raw else None))
                return
            if parsed.path == "/api/therapy-names":
                from services.therapy_names import overview as therapy_names_overview

                with SessionLocal() as session:
                    self.send_json(therapy_names_overview(session))
                return
            if parsed.path == "/api/holidays":
                from services.holidays import overview as holidays_overview

                with SessionLocal() as session:
                    self.send_json(holidays_overview(session))
                return
            if parsed.path == "/api/fixed-schedule":
                from services.fixed_schedule import overview as fixed_schedule_overview

                params = parse_qs(parsed.query)
                raw = params.get("location", [""])[0]
                with SessionLocal() as session:
                    self.send_json(fixed_schedule_overview(
                        session, int(raw) if raw else None, params.get("start", [None])[0]))
                return
            if parsed.path == "/api/therapists":
                params = parse_qs(parsed.query)
                start = monday(parse_date(
                    params.get("start", [date.today().isoformat()])[0], "start"
                ))
                self.send_json(therapists_payload(start))
                return
            if parsed.path == "/api/operations":
                self.send_json(operations_payload())
                return
            if parsed.path == "/api/assistant/status":
                self.send_json({"configured": azure_openai_settings() is not None})
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/replacement-candidates", parsed.path)
            if match:
                self.replacement_candidates(int(match.group(1)))
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/reservation-context", parsed.path)
            if match:
                self.reservation_context(int(match.group(1)))
                return
            if parsed.path == "/api/health":
                self.send_json({"ok": True})
                return
            if parsed.path.startswith("/api/"):
                raise ApiError(HTTPStatus.NOT_FOUND, "API route not found")
            if parsed.path in ("/", "/index.html"):
                if getattr(self, "portal_user", None):
                    self.send_html((WEB_DIR / "index.html").read_text(encoding="utf-8"))
                    return
                self.path = "/index.html"
            elif not (WEB_DIR / parsed.path.lstrip("/")).is_file():
                self.path = "/index.html"
                # SPA fallback pages need the selected workflow's configuration
                # and login UI just like /. Do not serve the legacy shell while
                # /api belongs to the authenticated workflow runtime.
                if WORKSPACE_CONTEXT.get() is None and dispatch_root(self):
                    return
            super().do_GET()
        except ApiError as exc:
            self.send_json({"error": exc.message, **exc.details}, exc.status)
        except (ValueError, TypeError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # pragma: no cover - final HTTP safety net
            print(f"Unhandled GET error: {exc!r}")
            self.send_json({"error": "The scheduler could not complete that request."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        try:
            from services.portal_access import dispatch as portal_dispatch
            if portal_dispatch(self):
                return
            if WORKSPACE_CONTEXT.get() is None:
                from main_workflow.mount import dispatch_root

                if dispatch_root(self):
                    return
            if parsed.path == "/workflow" or parsed.path.startswith("/workflow/"):
                from main_workflow.mount import dispatch

                dispatch(self)
                return
            if parsed.path == "/test" or parsed.path.startswith("/test/"):
                from flow_test.mount import dispatch

                dispatch(self)
                return
            if parsed.path == "/webhooks/whatsapp":
                self.handle_whatsapp_webhook()
                return
            body = self.read_json()
            if parsed.path == "/api/source/initialize":
                with SessionLocal() as session:
                    report = initialize_source_database(session)
                self.send_json(report)
                return
            if parsed.path == "/api/operations/rescheduling/clear":
                self.send_json(clear_rescheduling(body.get("version")))
                return
            if parsed.path == "/api/absences":
                self.record_absence(body)
                return
            if parsed.path == "/api/assistant/messages":
                self.handle_assistant_message(body)
                return
            if parsed.path == "/api/assistant/memory/clear":
                self.clear_assistant_memory(body)
                return
            if parsed.path == "/api/patients/export":
                self.export_patients(body)
                return
            if parsed.path == "/api/schedule/export":
                self.export_schedule(body)
                return
            match = re.fullmatch(r"/api/patients/(\d+)/status", parsed.path)
            if match:
                self.save_patient_status(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/patients/(\d+)/schedule", parsed.path)
            if match:
                self.save_school_child_schedule(int(match.group(1)), body)
                return
            if parsed.path == "/api/schedule/move/options":
                self.send_json(move_options_payload(body))
                return
            if parsed.path == "/api/schedule/move/apply":
                self.send_json(move_apply_payload(body))
                return
            if parsed.path == "/api/schedule/history/preview":
                self.send_json(history_preview_payload(body))
                return
            if parsed.path == "/api/schedule/history/apply":
                self.send_json(history_apply_payload(body))
                return
            match = re.fullmatch(r"/api/therapists/(\d+)/school-going", parsed.path)
            if match:
                self.save_therapist_school_going(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/therapists/(\d+)/work-days", parsed.path)
            if match:
                self.save_therapist_work_days(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/therapists/(\d+)/status", parsed.path)
            if match:
                self.save_therapist_status(int(match.group(1)), body)
                return
            if parsed.path == "/api/shifts":
                self.save_shift(body)
                return
            if parsed.path in ("/api/meetings", "/api/meetings/remove"):
                self.save_meeting(body, remove=parsed.path.endswith("/remove"))
                return
            if parsed.path == "/api/therapy-names":
                self.save_therapy_name(body)
                return
            if parsed.path in ("/api/holidays", "/api/holidays/remove"):
                self.save_holiday(body, remove=parsed.path.endswith("/remove"))
                return
            if parsed.path in ("/api/fixed-schedule/check", "/api/fixed-schedule/change"):
                self.fixed_schedule_change(body, save=parsed.path.endswith("/change"))
                return
            if parsed.path in ("/api/fixed-schedule/suggestions", "/api/fixed-schedule/together"):
                self.send_json(fixed_suggestions_payload(body, plan=parsed.path.endswith("/together")))
                return
            if parsed.path in ("/api/fixed-schedule/rearrange", "/api/fixed-schedule/apply-move"):
                self.send_json(fixed_move_payload(body, save=parsed.path.endswith("/apply-move")))
                return
            if parsed.path == "/api/fixed-schedule/switch":
                self.switch_fixed_schedule(body)
                return
            if parsed.path == "/api/fixed-schedule/accept":
                self.accept_fixed_suggestion(body)
                return
            match = re.fullmatch(r"/api/shifts/(\d+)/archive", parsed.path)
            if match:
                self.archive_shift(int(match.group(1)), body)
                return
            if parsed.path == "/api/shifts/default/archive":
                self.archive_shift(None, body)
                return
            match = re.fullmatch(r"/api/shifts/(\d+)/reactivate", parsed.path)
            if match:
                self.reactivate_shift(int(match.group(1)), body)
                return
            if parsed.path == "/api/therapists/shift":
                self.assign_therapist_shift(body)
                return
            match = re.fullmatch(r"/api/patients/(\d+)/preferences", parsed.path)
            if match:
                self.save_patient_preferences(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/cancel", parsed.path)
            if match:
                self.cancel_appointment(int(match.group(1)))
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/staff-cancel", parsed.path)
            if match:
                self.staff_cancel_appointment(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/move", parsed.path)
            if match:
                self.move_appointment(int(match.group(1)), body)
                return
            match = re.fullmatch(r"/api/appointments/(\d+)/(reservation-preview|reserve)", parsed.path)
            if match:
                self.admin_reservation(int(match.group(1)), body, match.group(2) == "reserve")
                return
            match = re.fullmatch(r"/api/zoho/appointments/(\d+)/push", parsed.path)
            if match:
                self.push_appointment_to_zoho(int(match.group(1)))
                return
            if parsed.path == "/api/zoho/appointments/push-batch":
                self.push_appointment_batch_to_zoho(body)
                return
            if parsed.path == "/api/zoho/plan-details/pull":
                self.pull_plan_details_from_zoho()
                return
            if parsed.path == "/api/schedules/generate":
                self.generate_schedule(body)
                return
            if parsed.path in ("/api/calendar/reservation-preview", "/api/calendar/reserve"):
                self.empty_slot_reservation(body, parsed.path.endswith("/reserve"))
                return
            match = re.fullmatch(r"/api/schedules/([0-9a-f-]+)/save", parsed.path)
            if match:
                self.save_schedule(match.group(1))
                return
            raise ApiError(HTTPStatus.NOT_FOUND, "API route not found")
        except ApiError as exc:
            self.send_json({"error": exc.message, **exc.details}, exc.status)
        except Exception as exc:  # pragma: no cover - final HTTP safety net
            print(f"Unhandled POST error: {exc!r}")
            self.send_json({"error": "The scheduler could not complete that request."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def record_absence(self, body: dict[str, Any]) -> None:
        kind = body.get("kind")
        entity_id = int(body.get("entityId", 0))
        absence_date = parse_date(body.get("date"))
        reason = str(body.get("reason", "")).strip()
        if kind not in ("therapist", "patient") or entity_id < 1:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a therapist or patient")
        with SessionLocal() as session:
            if kind == "therapist":
                if session.get(Therapist, entity_id) is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "Therapist not found")
                affected = mark_therapist_absent(session, entity_id, absence_date, reason)
            else:
                if session.get(Patient, entity_id) is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "Patient not found")
                affected = mark_patient_absent(session, entity_id, absence_date, reason)
            replacement_groups = [
                replacement_group(session, appointment, find_replacement_candidates(
                    session, appointment, monday(absence_date)
                ))
                for appointment in affected
            ] if kind == "patient" else []
        self.send_json({
            "message": "Absence recorded",
            "affected": len(affected),
            "replacementGroups": replacement_groups,
        }, HTTPStatus.CREATED)

    def clear_assistant_memory(self, body: dict[str, Any]) -> None:
        """Clear only short-lived chat context; the visible transcript remains in the browser."""
        clear_assistant_memory(assistant_session_id(body.get("sessionId")))
        self.send_json({"message": "Temporary assistant memory cleared"})

    def export_patients(self, body: dict[str, Any]) -> None:
        """Send the patients staff filtered on screen as an Excel download (nothing stored)."""
        from database.models import AuditLog
        from services.patient_export import MAX_ROWS, build_patient_workbook, export_filename

        ids = body.get("ids")
        if (not isinstance(ids, list) or not ids or len(ids) > MAX_ROWS
                or any(type(item) is not int for item in ids)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "There are no patients to export. Change the filters and try again.")
        wanted = set(ids)
        rows = [row for row in patients_payload()["patients"] if row["id"] in wanted]
        if not rows:
            raise ApiError(HTTPStatus.NOT_FOUND, "These patients are no longer listed. Refresh the page and try again.")
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        label = str(body.get("label") or "list")
        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with SessionLocal() as session:
            content = build_patient_workbook(session, rows, today)
            # Who exported and how many; never the names.
            session.add(AuditLog(action="patients_export", entity="patients", user=actor,
                                 new_value=json.dumps({"rows": len(rows), "label": label[:60]})))
            session.commit()
        identity = getattr(self, "portal_user", None)
        if identity:
            from services.portal_access import accounts
            accounts().audit(identity["email"], "POST /api/patients/export")
        filename = export_filename(label, today)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def export_schedule(self, body: dict[str, Any]) -> None:
        """Send the Schedule tab's day (today or tomorrow) as an Excel download (nothing stored)."""
        from database.models import AuditLog
        from services.schedule_export import build_schedule_workbook, schedule_filename

        try:
            day = date.fromisoformat(str(body.get("date") or ""))
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose Today or Tomorrow, then export again.") from None
        schedule = schedule_payload(day, 1)
        count = sum(item["date"] == day.isoformat() for item in schedule["appointments"])
        if not count:
            raise ApiError(HTTPStatus.NOT_FOUND, "There are no appointments on this day to export.")
        content = build_schedule_workbook(schedule, day)
        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with SessionLocal() as session:
            # Who exported which day and how many rows; never the names.
            session.add(AuditLog(action="schedule_export", entity=f"date:{day.isoformat()}", user=actor,
                                 new_value=json.dumps({"rows": count})))
            session.commit()
        identity = getattr(self, "portal_user", None)
        if identity:
            from services.portal_access import accounts
            accounts().audit(identity["email"], "POST /api/schedule/export")
        filename = schedule_filename(day)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def save_patient_status(self, patient_id: int, body: dict[str, Any]) -> None:
        """Update internal scheduling eligibility and retain the reason."""
        from zoneinfo import ZoneInfo

        active = body.get("active")
        if type(active) is not bool:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose Active or Inactive")
        reason = body.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not active and not 1 <= len(reason) <= 1000:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Enter a reason of 1 to 1,000 characters")
        context = WORKSPACE_CONTEXT.get() or {}
        flow = context.get("flow")
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        with SessionLocal() as session:
            patient = lock_patient(session, patient_id)
            if patient is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Patient not found")
            if active and not patient.active:
                from services.patient_activation_service import activation_review
                review = activation_review(session, patient)
                if not review["canActivate"]:
                    self.send_json({"error": "Cannot mark this patient active. " + " ".join(review["issues"]),
                                    "activation": review}, HTTPStatus.CONFLICT)
                    return
            if patient.active and not active and flow is not None:
                flow.review_inactive_patient_offers(session, patient, today)
            change_patient_status(
                session, patient, active, reason, today, context.get("admin_user", "scheduler_manager"),
            )
            session.commit()
        self.send_json({"active": active})

    def shifts_view(self, params: dict[str, list[str]]) -> dict[str, Any]:
        """Centres and their shifts for the Shifts screen."""
        from services.shift_service import shifts_overview

        raw = params.get("location", [""])[0]
        try:
            location_id = int(raw) if raw else None
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a valid centre") from exc
        with SessionLocal() as session:
            return shifts_overview(session, location_id)

    def save_meeting(self, body: dict[str, Any], *, remove: bool) -> None:
        location_id = body.get("locationId")
        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                change_meeting(session, location_id, body.get("weekday"), body.get("slot"),
                               remove=remove, actor=actor)
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            result = meetings_overview(session, location_id)
            session.commit()
        self.send_json(result)

    def save_therapy_name(self, body: dict[str, Any]) -> None:
        """Staff correct one Malayalam therapy name."""
        from services.therapy_names import overview, save_name

        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with SessionLocal() as session:
            try:
                save_name(session, body.get("name"), body.get("malayalam"), actor=actor)
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            result = overview(session)
            session.commit()
        self.send_json(result)

    def save_holiday(self, body: dict[str, Any], *, remove: bool) -> None:
        """Close a centre (or all) for a day, or open it again; the refreshed list comes back."""
        from services.holidays import add_holiday, overview, remove_holiday

        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                if remove:
                    remove_holiday(session, body.get("id"), actor=actor,
                                   flow=(WORKSPACE_CONTEXT.get() or {}).get("flow"))
                else:
                    preview = add_holiday(session, body, actor=actor,
                                          flow=(WORKSPACE_CONTEXT.get() or {}).get("flow"))
                    if preview:
                        session.rollback()
                        self.send_json(preview)
                        return
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            result = overview(session)
            session.commit()
        self.send_json(result)

    def fixed_schedule_change(self, body: dict[str, Any], *, save: bool) -> None:
        """Check a weekly timetable change, or save it when nothing blocks it."""
        from services.fixed_schedule import check_change, save_change

        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with (MEETING_WRITE_LOCK if save else nullcontext()), SessionLocal() as session:
            try:
                result = save_change(session, body, actor=actor) if save else check_change(session, body)
            except ValueError as exc:
                raise ApiError(HTTPStatus.CONFLICT if save else HTTPStatus.BAD_REQUEST, str(exc)) from exc
            if save:
                session.commit()
        self.send_json(result)

    def switch_fixed_schedule(self, body: dict[str, Any]) -> None:
        """Turn one centre's Fixed Schedule on or off for the 2 AM job."""
        from services.fixed_copy import switch_centre

        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                switch_centre(session, body.get("locationId"), body.get("on"), actor=actor)
            except ValueError as exc:
                raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
            session.commit()
        self.send_json({"on": body["on"]})

    def accept_fixed_suggestion(self, body: dict[str, Any]) -> None:
        """Save the suggested slots and the moves that go with them, or nothing."""
        from services.fixed_suggestions import accept

        actor = (WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                result = accept(session, body, actor=actor)
            except ValueError as exc:
                raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
            session.commit()
        self.send_json(result)

    def _shift_action(self, action) -> Any:
        """Run one shift change in a transaction; warnings/affected bookings go back to the screen."""
        from services.shift_service import ShiftActionError

        context = WORKSPACE_CONTEXT.get() or {}
        actor = context.get("admin_user", "scheduler_manager")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                result = action(session, actor)
            except ShiftActionError as exc:
                session.rollback()
                details = {}
                if exc.warnings:
                    details["warnings"] = exc.warnings
                if exc.affected:
                    details["affected"] = exc.affected[:50]
                    details["affectedCount"] = len(exc.affected)
                    details["needsAcknowledgement"] = True
                if exc.confirm:
                    details["needsAcknowledgement"] = True
                    details["title"] = exc.title
                    details["confirmLabel"] = exc.confirm_label
                raise ApiError(HTTPStatus.CONFLICT if details else HTTPStatus.BAD_REQUEST, str(exc), details) from exc
            session.commit()
            return result

    def save_shift(self, body: dict[str, Any]) -> None:
        from services.shift_service import save_shift

        try:
            location_id = int(body.get("locationId"))
            shift_id = None if body.get("id") in (None, "") else int(body.get("id"))
        except (TypeError, ValueError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a centre") from exc
        result = self._shift_action(lambda session, actor: save_shift(
            session, location_id=location_id, name=str(body.get("name") or ""), items=body.get("items"),
            actor=actor, shift_id=shift_id, activate=body.get("activate") is True,
            acknowledge_affected=body.get("acknowledgeAffected") is True,
            edit_default=body.get("isDefault") is True))
        self.send_json({"message": "Shift saved", **result})

    def archive_shift(self, shift_id: int | None, body: dict[str, Any]) -> None:
        """Deactivate a shift; ``shift_id`` None is the centre's default (body: locationId)."""
        from services.shift_service import archive_shift

        location_id = None
        if shift_id is None:
            try:
                location_id = int(body.get("locationId"))
            except (TypeError, ValueError) as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a centre") from exc
        result = self._shift_action(lambda session, actor: archive_shift(
            session, shift_id, actor, location_id=location_id,
            acknowledge_affected=body.get("acknowledgeAffected") is True))
        self.send_json({"message": "Shift deactivated" if result.get("kept") else "Shift deleted", **result})

    def reactivate_shift(self, shift_id: int, body: dict[str, Any]) -> None:
        from services.shift_service import reactivate_shift

        result = self._shift_action(lambda session, actor: reactivate_shift(
            session, shift_id, actor, acknowledge_affected=body.get("acknowledgeAffected") is True))
        self.send_json({"message": "Shift reactivated", **result})

    def assign_therapist_shift(self, body: dict[str, Any]) -> None:
        from services.shift_service import assign_shift

        raw = body.get("shiftId")
        try:
            shift_id = None if raw in (None, "") else int(raw)
        except (TypeError, ValueError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a shift") from exc
        result = self._shift_action(lambda session, actor: assign_shift(
            session, body.get("therapistIds"), shift_id, actor,
            acknowledge_affected=body.get("acknowledgeAffected") is True))
        self.send_json({"message": "Shift assigned", **result})

    def save_school_child_schedule(self, patient_id: int, body: dict[str, Any]) -> None:
        """Staff tick or untick "Add in schedule" for a school child; applies from the next plan."""
        from services.school_children_schedule import set_in_schedule

        in_schedule = body.get("inSchedule")
        if type(in_schedule) is not bool:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose whether to add this child to the schedule")
        context = WORKSPACE_CONTEXT.get() or {}
        with SessionLocal() as session:
            try:
                result = set_in_schedule(session, patient_id, in_schedule,
                                         context.get("admin_user", "scheduler_manager"))
            except LookupError as exc:
                raise ApiError(HTTPStatus.NOT_FOUND, str(exc)) from exc
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            session.commit()
        self.send_json(result)

    def save_therapist_school_going(self, therapist_id: int, body: dict[str, Any]) -> None:
        """Staff tick or untick "School going"; the planner leaves ticked clinicians out."""
        from services.school_going_doctors import set_school_going

        school_going = body.get("schoolGoing")
        if type(school_going) is not bool:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose school going or not")
        context = WORKSPACE_CONTEXT.get() or {}
        with SessionLocal() as session:
            try:
                result = set_school_going(session, therapist_id, school_going,
                                          context.get("admin_user", "scheduler_manager"))
            except LookupError as exc:
                raise ApiError(HTTPStatus.NOT_FOUND, str(exc)) from exc
            session.commit()
        self.send_json(result)

    def save_therapist_work_days(self, therapist_id: int, body: dict[str, Any]) -> None:
        """Staff tick the weekdays a clinician works; new plans book them only on those days."""
        from services.therapist_work_days import set_work_days

        context = WORKSPACE_CONTEXT.get() or {}
        with SessionLocal() as session:
            try:
                result = set_work_days(session, therapist_id, body.get("days"),
                                       context.get("admin_user", "scheduler_manager"))
            except LookupError as exc:
                raise ApiError(HTTPStatus.NOT_FOUND, str(exc)) from exc
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
            session.commit()
        self.send_json(result)

    def save_therapist_status(self, therapist_id: int, body: dict[str, Any]) -> None:
        """Staff set a clinician Active (gets new bookings) or Inactive (gets none)."""
        from zoneinfo import ZoneInfo
        from services.therapist_status_service import (change_therapist_status, lock_therapist,
                                                        upcoming_bookings)

        active = body.get("active")
        if type(active) is not bool:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose Active or Inactive")
        reason = body.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not active and not 1 <= len(reason) <= 1000:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Enter a reason of 1 to 1,000 characters")
        context = WORKSPACE_CONTEXT.get() or {}
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        with SessionLocal() as session:
            therapist = lock_therapist(session, therapist_id)
            if therapist is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Clinician not found")
            change_therapist_status(session, therapist, active, reason,
                                    context.get("admin_user", "scheduler_manager"))
            upcoming = upcoming_bookings(session, therapist.id, today)
            session.commit()
        self.send_json({"active": active, "upcomingBookings": upcoming})

    def save_patient_preferences(self, patient_id: int, body: dict[str, Any]) -> None:
        """Store any number of picked days and any number of preferred start times.

        Days without times mean any time on those days; times without days apply every day.
        """
        raw_days = body.get("days")
        if raw_days is None:  # Older clients send one "day".
            raw_days = [] if body.get("day") in (None, "") else [body.get("day")]
        if not isinstance(raw_days, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose valid preferred days")
        try:
            picked_days = sorted({int(day) for day in raw_days})
        except (TypeError, ValueError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose valid preferred days") from exc
        if any(day not in range(len(PREFERENCE_DAY_LABELS)) for day in picked_days):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose valid preferred days")
        with SessionLocal() as session:
            patient = session.get(Patient, patient_id)
            if patient is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Patient not found")
            # Times follow the centre's sessions (its clinicians' shifts), in clock order.
            order, _ = patient_session_choices(session, patient.id)
            preferred_slots = preferred_slots_from_request(body.get("times"), body.get("period"), order)
            existing = {
                (item.day_of_week, item.slot_index): item
                for item in session.scalars(select(PatientAvailability).where(
                    PatientAvailability.patient_id == patient.id
                ))
            }
            slot_scores = preference_slot_scores(preferred_slots, order)
            if picked_days:
                # Picked days: every slot gets the day bonus, plus the time score when times are set.
                slot_scores = {slot: PREFERRED_DAY_BONUS + slot_scores.get(slot, 0) for slot in order}
                preferred_days = set(picked_days)
            else:
                preferred_days = set(range(len(PREFERENCE_DAY_LABELS))) if preferred_slots else set()
            for (_, slot), stale in existing.items():
                if slot not in order:
                    stale.preference_score = 0  # A session the centre no longer runs.
            for day_index in range(len(PREFERENCE_DAY_LABELS)):
                for slot in order:
                    availability = existing.get((day_index, slot))
                    if availability is None:
                        availability = PatientAvailability(
                            patient_id=patient.id,
                            day_of_week=day_index,
                            slot_index=slot,
                            available=True,
                        )
                        session.add(availability)
                    availability.preference_score = (
                        slot_scores.get(slot, 0) if availability.available and day_index in preferred_days else 0
                    )
            if preferred_slots:
                patient.preferred_time = PREFERENCE_SLOTS_PREFIX + ",".join(map(str, sorted(preferred_slots)))
            else:
                patient.preferred_time = PREFERENCE_ANY_TIME if picked_days else None
            session.commit()
            payload = serialize_patient_preferences(session, patient)
        self.send_json({"message": "Patient availability preferences saved", **payload})

    def replacement_candidates(self, appointment_id: int) -> None:
        """Return the current eligible children for one released appointment."""
        scope = parse_qs(urlparse(getattr(self, "path", "")).query).get("wholeVisit", ["true"])[0]
        if scope not in {"true", "false"}:
            raise ApiError(HTTPStatus.BAD_REQUEST, "wholeVisit must be true or false")
        with SessionLocal() as session:
            appointment = session.get(Appointment, appointment_id)
            if appointment is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Appointment not found")
            if appointment.status not in RELEASED_STATUSES:
                raise ApiError(HTTPStatus.CONFLICT, "Appointment is not waiting for rescheduling")
            group = replacement_group(
                session,
                appointment,
                find_replacement_candidates(session, appointment, monday(appointment.date), whole_visit=scope == "true"),
            )
        self.send_json(group, HTTPStatus.OK)

    def reservation_context(self, appointment_id: int) -> None:
        """Return the existing replacement context and continuous-visit extent."""
        with SessionLocal() as session:
            source = session.get(Appointment, appointment_id)
            if source is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Appointment not found")
            if source.status not in RELEASED_STATUSES or is_reserved_source(session, source.id):
                raise ApiError(HTTPStatus.CONFLICT, "This opening is already reserved or is not released")
            slots = [source]
            if source.bundle_id:
                slots = list(session.scalars(select(Appointment).where(
                    Appointment.patient_id == source.patient_id,
                    Appointment.date == source.date,
                    Appointment.bundle_id == source.bundle_id,
                    Appointment.status.in_(RELEASED_STATUSES),
                    Appointment.id.notin_(reserved_source_ids()),
                ).order_by(Appointment.slot_index)))
            group = replacement_group(session, source, find_replacement_candidates(session, source, monday(source.date)))
            group["visitSessions"] = len(slots)
        self.send_json(group)

    def admin_reservation(self, appointment_id: int, body: dict[str, Any], save: bool) -> None:
        """Preview warnings or explicitly reserve the chosen replacement locally."""
        patient_id = body.get("patientId")
        if type(patient_id) is not int or patient_id <= 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a patient from the patient list")
        for name in ("wholeVisit", "overrideWarnings"):
            if name in body and type(body[name]) is not bool:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be true or false")
        try:
            with (MEETING_WRITE_LOCK if save else nullcontext()), SessionLocal() as session:
                if not save:
                    result = preview_admin_reservation(session, appointment_id, patient_id, body.get("wholeVisit", True))
                    result["autoOffer"] = staff_addition_auto_offer_for(
                        date.fromisoformat(result["slots"][0]["date"]) if result.get("slots") else None,
                        session.get(Appointment, appointment_id).location_id)
                else:
                    result = reserve_admin_slot(
                        session, source_id=appointment_id, patient_id=patient_id,
                        whole_visit=body.get("wholeVisit", True),
                        request_id=body.get("requestId"), preview_token=body.get("previewToken"),
                        override_warnings=body.get("overrideWarnings", False),
                        mode=body.get("mode", "without_messaging"),
                        admin_user=(WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager"),
                    )
                    session.commit()
                    result["message"] = "Reservation confirmed without messaging"
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        self.send_json(result)

    def empty_slot_reservation(self, body: dict[str, Any], save: bool) -> None:
        """Preview or save a manual appointment from an empty calendar cell."""
        for name, label in (
            ("patientId", "patient"), ("therapistId", "doctor"),
            ("departmentId", "therapy"), ("locationId", "branch"), ("slot", "session time"),
        ):
            if type(body.get(name)) is not int or body[name] < (0 if name == "slot" else 1):
                raise ApiError(HTTPStatus.BAD_REQUEST, f"Choose a valid {label}")
        if "overrideWarnings" in body and type(body["overrideWarnings"]) is not bool:
            raise ApiError(HTTPStatus.BAD_REQUEST, "overrideWarnings must be true or false")
        if not isinstance(body.get("date"), str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a valid appointment date")
        opening = EmptySlot(
            date=parse_date(body.get("date")), slot_index=body["slot"],
            therapist_id=body["therapistId"], department_id=body["departmentId"],
            location_id=body["locationId"],
        )
        try:
            with (MEETING_WRITE_LOCK if save else nullcontext()), SessionLocal() as session:
                if save:
                    result = reserve_admin_slot(
                        session, source_id=None, opening=opening, whole_visit=False,
                        patient_id=body["patientId"], request_id=body.get("requestId"),
                        preview_token=body.get("previewToken"),
                        override_warnings=body.get("overrideWarnings", False),
                        mode=body.get("mode", "without_messaging"),
                        admin_user=(WORKSPACE_CONTEXT.get() or {}).get("admin_user", "scheduler_manager"),
                    )
                    session.commit()
                    result["message"] = "Appointment confirmed without messaging"
                else:
                    result = preview_empty_slot(session, opening, body["patientId"])
                    result["autoOffer"] = staff_addition_auto_offer_for(opening.date, opening.location_id)
        except ValueError as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        self.send_json(result)

    def cancel_appointment(self, appointment_id: int) -> None:
        with SessionLocal() as session:
            appointment = session.get(Appointment, appointment_id)
            if appointment is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Appointment not found")
            if appointment.status not in ACTIVE_STATUSES:
                raise ApiError(HTTPStatus.CONFLICT, "Only an active appointment can be cancelled")
            payload = cancellation_payload(session, appointment)
        self.send_json(payload)

    def staff_cancel_appointment(self, appointment_id: int, body: dict) -> None:
        """Atomically release staff-selected sessions without automatic replacement."""
        from services.cancellation_service import cancel_saved_visit
        from services.admin_reservation_service import is_reserved_source

        context = WORKSPACE_CONTEXT.get() or {}
        with SessionLocal() as session:
            if session.get(Appointment, appointment_id) is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Appointment not found")
            try:
                result = cancel_saved_visit(session, appointment_id, scope=body.get("scope"),
                    reason=body.get("reason"), actor=context.get("admin_user", "scheduler_manager"),
                    flow=context.get("flow"))
                groups = [replacement_group(session, item, []) for item in result.pop("appointments")
                          if not is_reserved_source(session, item.id)]
                session.commit()
            except ValueError as exc:
                session.rollback()
                raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        self.send_json({**result, "replacementGroups": groups,
                        "message": "Already cancelled" if result["alreadyCancelled"] else "Cancellation recorded"})

    def handle_assistant_message(self, body: dict[str, Any]) -> None:
        """Execute a constrained assistant request using short-lived browser context."""
        message = str(body.get("message", "")).strip()
        if not message:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Enter a scheduling request")
        if len(message) > 1_000:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Keep the scheduling request under 1,000 characters")
        context = assistant_memory(assistant_session_id(body.get("sessionId")))
        restore_assistant_summary_memory(context, body.get("memory"))
        chosen_therapist = assistant_therapist_summary_choice(context, message)
        if chosen_therapist is not None:
            try:
                summary_date = parse_date(
                    context["pending_therapist_summary"]["date"], "summary date"
                )
            except ApiError:
                context.pop("pending_therapist_summary", None)
                self.send_json({
                    "message": "The pending therapist choice expired. Please request the summary again.",
                    "outcome": "needs_clarification",
                })
                return
            context.pop("pending_therapist_summary", None)
            with SessionLocal() as session:
                payload = assistant_summary_payload(
                    session, "therapist_summary", summary_date, chosen_therapist["name"]
                )
            if payload["outcome"] == "summary":
                context["summary"] = {
                    "action": "therapist_summary", "date": summary_date.isoformat(),
                    "entity_query": chosen_therapist["name"],
                }
                context.pop("last_patient_ids", None)
            payload["memoryContext"] = assistant_memory_snapshot(context)
            self.send_json(payload)
            return
        chosen_patient = assistant_patient_summary_choice(context, message)
        if chosen_patient is not None:
            try:
                summary_date = parse_date(
                    context["pending_patient_summary"]["date"], "summary date"
                )
            except ApiError:
                context.pop("pending_patient_summary", None)
                self.send_json({
                    "message": "The pending patient choice expired. Please request the summary again.",
                    "outcome": "needs_clarification",
                })
                return
            context.pop("pending_patient_summary", None)
            with SessionLocal() as session:
                payload = assistant_summary_payload(
                    session, "patient_summary", summary_date, chosen_patient["code"]
                )
            if payload["outcome"] == "summary":
                context["summary"] = {
                    "action": "patient_summary", "date": summary_date.isoformat(),
                    "entity_query": chosen_patient["code"],
                }
                context.pop("last_patient_ids", None)
            payload["memoryContext"] = assistant_memory_snapshot(context)
            self.send_json(payload)
            return
        chosen_available_therapist = assistant_available_slots_choice(context, message)
        if chosen_available_therapist is not None:
            try:
                summary_date = parse_date(
                    context["pending_available_slots"]["date"], "summary date"
                )
            except ApiError:
                context.pop("pending_available_slots", None)
                self.send_json({
                    "message": "The pending therapist choice expired. Please request availability again.",
                    "outcome": "needs_clarification",
                })
                return
            context.pop("pending_available_slots", None)
            with SessionLocal() as session:
                payload = assistant_attention_payload(
                    session, summary_date, "empty_slots", chosen_available_therapist["code"]
                )
            self.send_json(payload)
            return
        chosen_absence = assistant_absence_choice(context, message)
        if chosen_absence is not None and assistant_read_only():
            context.pop("pending_absence", None)
            self.send_json(dict(ASSISTANT_READ_ONLY_REPLY))
            return
        if chosen_absence is not None:
            try:
                absence_date = parse_date(context["pending_absence"]["date"], "absence date")
            except ApiError:
                context.pop("pending_absence", None)
                self.send_json({
                    "message": "The pending absence choice expired. Please make the absence request again.",
                    "outcome": "needs_clarification",
                })
                return
            context.pop("pending_absence", None)
            with SessionLocal() as session:
                self.send_json(record_assistant_absence(session, chosen_absence, absence_date))
            return

        if is_name_list_request(message):
            with SessionLocal() as session:
                payload = assistant_summary_names_payload(session, context)
            context["last_patient_ids"] = payload.pop("patientIds", [])
            payload["memoryContext"] = assistant_memory_snapshot(context)
            self.send_json(payload)
            return

        if is_memory_patient_question(message) and not is_explicit_patient_summary_request(message):
            with SessionLocal() as session:
                self.send_json(assistant_memory_patient_payload(session, context, message))
            return

        action = interpret_chat_action(message)
        if action["action"] in {"mark_absent", "cancel_appointment"} and assistant_read_only():
            self.send_json(dict(ASSISTANT_READ_ONLY_REPLY))
            return
        summary_actions = {
            "day_summary", "centre_summary", "therapist_summary", "therapy_summary",
            "patient_summary",
        }
        if action["action"] in summary_actions | {"needs_attention", "absence_summary", "empty_slots"}:
            try:
                summary_date = parse_date(action["date"], "summary date")
            except ApiError:
                self.send_json({
                    "message": "Which date should I use? Please give a calendar date.",
                    "outcome": "needs_clarification",
                })
                return
            with SessionLocal() as session:
                if action["action"] in summary_actions:
                    action = assistant_person_scope(session, action)
                    payload = assistant_summary_payload(
                        session, action["action"], summary_date, action["entity_query"]
                    )
                    if action["action"] == "therapist_summary" and payload["outcome"] == "needs_clarification":
                        matches = matching_therapists(session, action["entity_query"])
                        if len(matches) > 1:
                            context["pending_therapist_summary"] = {
                                "date": summary_date.isoformat(),
                                "choices": [
                                    {"name": item.name, "code": item.therapist_code}
                                    for item in matches
                                ],
                            }
                    if action["action"] == "patient_summary" and payload["outcome"] == "needs_clarification":
                        matches = matching_patients(session, action["entity_query"])
                        if len(matches) > 1:
                            context["pending_patient_summary"] = {
                                "date": summary_date.isoformat(),
                                "choices": [
                                    {"name": item.name or item.patient_code, "code": item.patient_code}
                                    for item in matches
                                ],
                            }
                    if payload["outcome"] == "summary":
                        context["summary"] = {
                            "action": action["action"],
                            "date": summary_date.isoformat(),
                            "entity_query": action["entity_query"],
                        }
                        context.pop("last_patient_ids", None)
                        context.pop("pending_therapist_summary", None)
                        context.pop("pending_patient_summary", None)
                else:
                    payload = assistant_attention_payload(
                        session, summary_date, action["action"], action["entity_query"]
                    )
                    if action["action"] == "empty_slots" and payload["outcome"] == "needs_clarification":
                        matches = matching_therapists(session, action["entity_query"])
                        if len(matches) > 1:
                            context["pending_available_slots"] = {
                                "date": summary_date.isoformat(),
                                "choices": [
                                    {"name": item.name, "code": item.therapist_code}
                                    for item in matches
                                ],
                            }
            if payload["outcome"] == "summary":
                payload["memoryContext"] = assistant_memory_snapshot(context)
            self.send_json(payload)
            return
        if action["action"] == "list_summary_names":
            with SessionLocal() as session:
                payload = assistant_summary_names_payload(session, context)
            context["last_patient_ids"] = payload.pop("patientIds", [])
            payload["memoryContext"] = assistant_memory_snapshot(context)
            self.send_json(payload)
            return
        if action["action"] == "last_patient_details":
            with SessionLocal() as session:
                self.send_json(assistant_memory_patient_payload(session, context, message))
            return
        if action["action"] == "mark_absent":
            if not action["entity_query"]:
                self.send_json({
                    "message": "Which patient or therapist should I mark absent?",
                    "outcome": "needs_clarification",
                })
                return
            try:
                absence_date = parse_date(action["date"], "absence date")
            except ApiError:
                self.send_json({
                    "message": "Which date should I use for the absence? Please give a calendar date.",
                    "outcome": "needs_clarification",
                })
                return
            requested_kind = action.get("absence_kind", "unknown")
            if requested_kind not in {"patient", "therapist", "unknown"}:
                requested_kind = "unknown"
            with SessionLocal() as session:
                candidates = absence_entity_candidates(
                    session, action["entity_query"], requested_kind
                )
                if not candidates:
                    self.send_json({
                        "message": (
                            f"I could not find an active {requested_kind if requested_kind != 'unknown' else 'patient or therapist'} "
                            f"named {action['entity_query']}. Nothing was changed."
                        ),
                        "outcome": "not_found",
                    })
                    return
                if len(candidates) == 1:
                    context.pop("pending_absence", None)
                    self.send_json(record_assistant_absence(session, candidates[0], absence_date))
                    return
            context["pending_absence"] = {
                "date": absence_date.isoformat(), "candidates": candidates,
            }
            self.send_json({
                "message": "I found more than one active match. Please choose the person to mark absent.",
                "outcome": "needs_clarification",
                "choices": [
                    {
                        "number": index + 1,
                        "label": f"{item['name']} · {item['code']} · {item['kind'].title()}",
                    }
                    for index, item in enumerate(candidates)
                ],
            })
            return
        if action["action"] != "cancel_appointment":
            self.send_json({
                "message": action.get("reply") or "I can help with summaries, names from the last summary, absences, available slots, and one dated cancellation.",
                "outcome": "not_executed",
            })
            return
        if not action["patient_query"]:
            self.send_json({
                "message": "Which patient's appointment should I cancel?",
                "outcome": "needs_clarification",
            })
            return
        try:
            appointment_date = parse_date(action["date"], "appointment date")
        except ApiError:
            self.send_json({
                "message": "Which appointment date should I use? Please give it as a calendar date.",
                "outcome": "needs_clarification",
            })
            return
        with SessionLocal() as session:
            matches = matching_active_appointments(session, action["patient_query"], appointment_date)
            if not matches:
                self.send_json({
                    "message": (
                        f"I could not find an active appointment for {action['patient_query']} "
                        f"on {appointment_date.isoformat()}. Nothing was changed."
                    ),
                    "outcome": "not_found",
                })
                return
            if len(matches) > 1:
                self.send_json({
                    "message": "I found more than one active appointment. Please use the appointment controls to choose one.",
                    "outcome": "needs_clarification",
                    "appointments": [serialize_appointment(item) for item in matches],
                })
                return
            appointment = matches[0][0]
            payload = cancellation_payload(session, appointment)
            cancelled = serialize_appointment(matches[0])
        candidates = len(payload["replacements"])
        payload.update({
            "outcome": "cancelled",
            "appointment": cancelled,
            "message": (
                f"{cancelled['patientName']}'s {cancelled['therapy']} session on "
                f"{cancelled['date']} at {cancelled['time']} has been cancelled. "
                + (
                    f"I found {candidates} possible replacement {('child' if candidates == 1 else 'children')}."
                    if candidates else "There are no eligible replacement children right now."
                )
            ),
        })
        self.send_json(payload)

    def move_appointment(self, appointment_id: int, body: dict[str, Any]) -> None:
        new_date = parse_date(body.get("date"))
        try:
            new_slot = int(body.get("slot"))
        except (TypeError, ValueError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a valid starting time") from exc
        if not known_slot(new_slot):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a valid starting time")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            appointment = session.get(Appointment, appointment_id)
            if appointment is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Appointment not found")
            problem = load_scheduling_problem(
                session, monday(date.today()), preserve_confirmed=True, horizon_days=SCHEDULING_WEEK_DAYS
            )
            moved, messages = move_appointment(
                session, problem, problem.pinned, appointment, new_date, new_slot
            )
        if not moved:
            raise ApiError(HTTPStatus.CONFLICT, " ".join(messages))
        self.send_json({"message": "Appointment moved safely"})

    def generate_schedule(self, body: dict[str, Any]) -> None:
        target = parse_date(body.get("start"), "start")
        if body.get("planningMode", "day") != "day":
            raise ApiError(HTTPStatus.BAD_REQUEST, "The generator plans one day at a time")
        if target != next_planning_date():
            raise ApiError(HTTPStatus.BAD_REQUEST, "Refresh the page and generate tomorrow's schedule")
        if target.weekday() == 6:
            raise ApiError(HTTPStatus.BAD_REQUEST, "The centre does not schedule sessions on Sundays")
        settings = replace(SOLVER_SETTINGS, max_time_seconds=parse_search_seconds(body.get("searchSeconds")))
        with SessionLocal() as session:
            problem = load_daily_scheduling_problem(session, target)
            limit_new_bookings_to_day(problem, target)
            result = generate_weekly_schedule(problem, mode=SolverMode.BEST_EFFORT, settings=settings)
        day_result = replace(result, appointments=[item for item in result.appointments if item.date == target])
        preview_id = str(uuid4())
        workspace_previews()[preview_id] = {
            "result": day_result,
            "start": target,
            "horizon_days": 1,
            "created": datetime.utcnow(),
        }
        payload = serialize_preview(day_result, target, target)
        payload.update({
            "previewId": preview_id,
            "planningStart": target.isoformat(),
            "planningMode": "day",
            "planningDays": 1,
            "newSessions": sum(item not in problem.pinned for item in day_result.appointments),
            "scheduledOnSelectedDay": len(day_result.appointments),
        })
        self.send_json(payload, HTTPStatus.CREATED)

    def save_schedule(self, preview_id: str) -> None:
        preview = workspace_previews().get(preview_id)
        if preview is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "This preview has expired. Generate it again.")
        if preview["start"] != next_planning_date():
            raise ApiError(HTTPStatus.CONFLICT, "The planning date changed. Generate tomorrow's preview again")
        result = preview["result"]
        if result.status not in ("OPTIMAL", "FEASIBLE") or any(result.validation.values()):
            raise ApiError(HTTPStatus.CONFLICT, "This preview did not pass validation")
        with MEETING_WRITE_LOCK, SessionLocal() as session:
            try:
                added = save_proposed_schedule(
                    session, result, preview["start"], preview["horizon_days"]
                )
            except ValueError as exc:
                raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        workspace_previews().pop(preview_id, None)
        self.send_json({"message": f"Saved {added} new proposed appointments", "added": added})

    def push_appointment_to_zoho(self, appointment_id: int) -> None:
        """Push exactly one saved appointment to Creator, once."""
        settings = settings_from_environment()
        access_token = ZOHO_CREATOR_CONNECTION.get("access_token")
        if not settings.configured:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Zoho Creator is not configured")
        if not access_token:
            try:
                access_token = refresh_access_token(settings)["access_token"]
            except ValueError as exc:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
            ZOHO_CREATOR_CONNECTION["access_token"] = access_token
        with SessionLocal() as session:
            existing = session.scalar(select(ZohoAppointmentSync).where(
                ZohoAppointmentSync.appointment_id == appointment_id
            ))
            if existing:
                self.send_json({
                    "message": "This appointment was already pushed to Zoho Creator",
                    "appointmentId": appointment_id,
                    "creatorRecordId": existing.creator_record_id,
                })
                return
            row = session.execute(
                appointment_query(date.min, date.max).where(Appointment.id == appointment_id)
            ).first()
            if row is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "Saved appointment not found")
            fields = creator_appointment_fields(row)
            try:
                response = create_appointment_schedule(settings, access_token, fields)
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc
            data = response.get("data") or {}
            creator_record_id = str(data.get("ID") or data.get("id") or "") or None
            session.add(ZohoAppointmentSync(
                appointment_id=appointment_id,
                creator_record_id=creator_record_id,
            ))
            session.commit()
        self.send_json({
            "message": "One appointment was pushed to Zoho Creator",
            "appointmentId": appointment_id,
            "creatorRecordId": creator_record_id,
        }, HTTPStatus.CREATED)

    def push_appointment_batch_to_zoho(self, body: dict[str, Any]) -> None:
        """Push up to 200 unsynced saved appointments in one Creator request."""
        limit = int(body.get("limit", 200))
        if not 1 <= limit <= 200:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Batch size must be between 1 and 200")
        settings = settings_from_environment()
        if not settings.configured:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Zoho Creator is not configured")
        access_token = ZOHO_CREATOR_CONNECTION.get("access_token")
        if not access_token:
            try:
                access_token = refresh_access_token(settings)["access_token"]
            except ValueError as exc:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
            ZOHO_CREATOR_CONNECTION["access_token"] = access_token

        with SessionLocal() as session:
            rows = session.execute(
                appointment_query(date.min, date.max)
                .outerjoin(
                    ZohoAppointmentSync,
                    ZohoAppointmentSync.appointment_id == Appointment.id,
                )
                .where(
                    ZohoAppointmentSync.id.is_(None),
                    Appointment.status.in_(ACTIVE_STATUSES),
                )
                .limit(limit)
            ).all()
            if not rows:
                self.send_json({
                    "message": "No unsynced active appointments are available",
                    "requested": 0,
                    "pushed": 0,
                    "failed": [],
                })
                return

            fields_by_appointment_id = {
                row[0].id: creator_appointment_fields(row) for row in rows
            }
            try:
                response = create_appointment_schedules(
                    settings,
                    access_token,
                    list(fields_by_appointment_id.values()),
                )
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc

            results = response.get("result")
            if not isinstance(results, list):
                raise ApiError(
                    HTTPStatus.BAD_GATEWAY,
                    "Zoho Creator did not return per-appointment batch results",
                )
            pushed = []
            failed = []
            for item in results:
                data = item.get("data") if isinstance(item, dict) else None
                appointment_value = data.get("Appointment_ID") if isinstance(data, dict) else None
                try:
                    appointment_id = int(appointment_value)
                except (TypeError, ValueError):
                    continue
                if appointment_id not in fields_by_appointment_id:
                    continue
                if item.get("code") == 3000:
                    creator_record_id = str(data.get("ID") or data.get("id") or "") or None
                    session.add(ZohoAppointmentSync(
                        appointment_id=appointment_id,
                        creator_record_id=creator_record_id,
                    ))
                    pushed.append(appointment_id)
                else:
                    failed.append({
                        "appointmentId": appointment_id,
                        "message": item.get("message") or "Zoho rejected this appointment",
                    })
            returned_ids = set(pushed) | {item["appointmentId"] for item in failed}
            for appointment_id in fields_by_appointment_id:
                if appointment_id not in returned_ids:
                    failed.append({
                        "appointmentId": appointment_id,
                        "message": "Zoho did not return a result for this appointment",
                    })
            session.commit()

        self.send_json({
            "message": f"Pushed {len(pushed)} of {len(rows)} appointments to Zoho Creator",
            "requested": len(rows),
            "pushed": len(pushed),
            "failed": failed,
        }, HTTPStatus.CREATED)

    def pull_plan_details_from_zoho(self) -> None:
        """Pull the Creator Plan Detail report into PostgreSQL staging rows."""
        settings = settings_from_environment()
        if not settings.configured or not settings.plan_detail_report_link_name:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Zoho Plan Detail is not configured")
        access_token = ZOHO_CREATOR_CONNECTION.get("access_token")
        if not access_token:
            try:
                access_token = refresh_access_token(settings)["access_token"]
            except ValueError as exc:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
            ZOHO_CREATOR_CONNECTION["access_token"] = access_token
        try:
            records = get_report_records(
                settings, access_token, settings.plan_detail_report_link_name
            )
            values = [creator_plan_detail_fields(record) for record in records]
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc

        created = 0
        updated = 0
        with SessionLocal() as session:
            for item in values:
                existing = session.get(ZohoPlanDetailRecord, item["creator_record_id"])
                if existing is None:
                    session.add(ZohoPlanDetailRecord(**item))
                    created += 1
                else:
                    for key, value in item.items():
                        setattr(existing, key, value)
                    existing.pulled_at = datetime.utcnow()
                    updated += 1
            session.commit()
        self.send_json({
            "message": "Plan Detail report pulled into PostgreSQL staging",
            "read": len(values),
            "created": created,
            "updated": updated,
            "table": "zoho_plan_detail_records",
        }, HTTPStatus.CREATED)

    def start_zoho_oauth(self) -> None:
        """Redirect an administrator to Zoho Creator's consent screen."""
        settings = settings_from_environment()
        if not settings.configured:
            raise ApiError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Zoho Creator is not configured. Set the client ID and client secret outside the app first.",
            )
        state = str(uuid4())
        ZOHO_OAUTH_STATES[state] = datetime.utcnow()
        self.redirect(authorization_url(settings, state))

    def complete_zoho_oauth(self, query: dict[str, list[str]]) -> None:
        """Validate one-time OAuth consent and store its refresh token locally."""
        error = query.get("error", [""])[0]
        if error:
            self.send_html(
                "<h1>Zoho connection was not approved</h1>"
                "<p>You can close this tab and try Connect Zoho again.</p>",
                HTTPStatus.BAD_REQUEST,
            )
            return
        state = query.get("state", [""])[0]
        started = ZOHO_OAUTH_STATES.pop(state, None)
        if started is None or datetime.utcnow() - started > timedelta(minutes=10):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Zoho connection request expired. Start again from the scheduler.")
        code = query.get("code", [""])[0]
        if not code:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Zoho did not return an authorization code.")
        try:
            ZOHO_CREATOR_CONNECTION.clear()
            token_response = exchange_authorization_code(settings_from_environment(), code)
            save_refresh_token(str(token_response.get("refresh_token") or ""))
            ZOHO_CREATOR_CONNECTION.update(token_response)
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc
        self.send_html(
            "<h1>Zoho Creator connected</h1>"
            "<p>The scheduler can now reconnect automatically. You may close this tab.</p>"
        )


class ParentResponseDemoHandler(SimpleHTTPRequestHandler):
    """Serve only the isolated fictional-response workspace on a loopback server."""

    def log_message(self, format_string: str, *args) -> None:
        pass

    def _send_demo_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _demo_booking_payload(self, needs_patient: bool = True) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("A small booking JSON request is required")
            payload = json.loads(self.rfile.read(length))
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid booking JSON request") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("run_id"), str):
            raise ValueError("A demo run ID is required")
        for key in ("source_id", "patient_id") if needs_patient else ("source_id",):
            if type(payload.get(key)) is not int or payload[key] <= 0:
                raise ValueError(f"A valid {key} is required")
        for key in ("whole_visit", "override_warnings"):
            if key in payload and type(payload[key]) is not bool:
                raise ValueError(f"{key} must be true or false")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/demo/state":
            self._send_demo_json(self.server.demo_workspace.state())
            return
        assets = {
            "/": ("response_demo.html", "text/html; charset=utf-8"),
            "/response_demo.css": ("response_demo.css", "text/css; charset=utf-8"),
            "/response_demo.js": ("response_demo.js", "text/javascript; charset=utf-8"),
        }
        if path not in assets:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        filename, content_type = assets[path]
        body = (WEB_DIR / filename).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        # A local demo may only be changed by its own page or a trusted local CLI.
        origin = self.headers.get("Origin")
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        if origin and origin != expected_origin:
            self._send_demo_json({"error": "Use the local demo page"}, 403)
            return
        try:
            if self.path == "/api/demo/run":
                self.server.demo_workspace.start()
                self._send_demo_json(self.server.demo_workspace.state(), 202)
            elif self.path == "/api/demo/reset":
                self.server.demo_workspace.reset()
                self._send_demo_json(self.server.demo_workspace.state())
            elif self.path == "/api/demo/slot":
                payload = self._demo_booking_payload(needs_patient=False)
                self._send_demo_json(self.server.demo_workspace.slot_details(
                    payload["run_id"], payload["source_id"],
                ))
            elif self.path == "/api/demo/booking-preview":
                self._send_demo_json(self.server.demo_workspace.preview_booking(
                    self._demo_booking_payload(),
                ))
            elif self.path == "/api/demo/reserve":
                payload = self._demo_booking_payload()
                if not isinstance(payload.get("preview_token"), str) or not isinstance(payload.get("request_id"), str):
                    raise ValueError("Review a booking preview before reserving")
                result = self.server.demo_workspace.reserve_booking(payload)
                self._send_demo_json({
                    "reservation": result, "state": self.server.demo_workspace.state(),
                })
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_demo_json({"error": str(exc)}, 409)


def run_response_demo(port: int = 8766) -> None:
    """Launch the fictional-data screen without initializing the live database."""
    from services.parent_response_demo_workspace import ResponseDemoWorkspace

    server = ThreadingHTTPServer(("127.0.0.1", port), ParentResponseDemoHandler)
    server.demo_workspace = ResponseDemoWorkspace(BASE_DIR / "outputs" / "response_demo_live")
    print(f"Parent response demo is ready at http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def run(host: str = "127.0.0.1", port: int = 8765, *, local_ui_only: bool = False) -> None:
    """Start the local therapy scheduler web application."""
    from main_workflow.config import enabled as main_workflow_enabled, local_no_auth

    from services.portal_auth import enabled as portal_enabled
    if portal_enabled():
        import ipaddress
        if os.getenv("PORTAL_LOCAL_HTTP", "false").lower() == "true" and not ipaddress.ip_address(host).is_loopback:
            raise ValueError("PORTAL_LOCAL_HTTP requires a loopback-only server")
        from services.portal_access import accounts
        from services.portal_auth import Control, User
        with accounts().sessions() as account_session:
            if account_session.get(Control, 1) is None or account_session.scalar(
                    select(User.id).where(User.role == "admin", User.active.is_(True))) is None:
                raise ValueError("Prepare portal storage and create the first admin before enabling login")

    if local_no_auth():
        import ipaddress

        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("Password-free test mode requires a loopback-only host")

    workflow_mode = main_workflow_enabled()
    if workflow_mode:
        from main_workflow.mount import runtime as main_workflow_runtime

        main_workflow_runtime()  # Bind the chosen existing database; no legacy imports.
    elif local_ui_only:
        # Use the configured original records without workbook imports, unrelated
        # migrations, or automatic WhatsApp sends during local UI review.
        init_admin_booking_tables()
    else:
        init_db()
        with SessionLocal() as session:
            initialize_source_database(session)
    server = ThreadingHTTPServer((host, port), TherapySchedulerHandler)
    help_worker_stop, help_worker = (None, None)
    from services.whatsapp_worker import embedded_worker_enabled
    if not local_ui_only and not workflow_mode and embedded_worker_enabled():
        help_worker_stop, help_worker = start_help_reply_worker(SessionLocal)
    print(f"EIC Therapy Scheduler is ready at http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Imported lazily so test-only models never enter the main startup path.
        import sys

        if "flow_test.mount" in sys.modules:
            sys.modules["flow_test.mount"].close()
        if "main_workflow.mount" in sys.modules:
            sys.modules["main_workflow.mount"].close()
        if help_worker_stop is not None:
            help_worker_stop.set()
            help_worker.join(timeout=2)
        server.server_close()


if __name__ == "__main__":
    run()
