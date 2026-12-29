"""The fixed weekly timetable: one Monday-Saturday plan per centre that repeats every week.

Decided December 2026. Staff add, move, replace or remove a child in a weekly slot from a
chosen start date. Every change is checked the moment it is made:

- blocked: the slot would double-book a clinician or a child, the child or clinician is
  inactive or not in the app, or the time is not a usable session at this centre;
- warned: anything else that differs from the child's plan or the clinician's shift. The
  child is still added and the slot keeps its warning until the difference is resolved.

This module only stores and checks the timetable. It never creates visits or messages.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import hashlib
import json
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Row
from sqlalchemy.orm import Session

from database.models import (
    AuditLog, Department, FixedScheduleEntry, Location, Patient, Therapist, TreatmentRequirement,
)
from scheduling.slot_config import WORKING_DAYS, known_slot, slot_def, slots_overlap
from scheduling.types import meeting_blocks_slot
from services.meeting_service import load_meeting_slots
from services.shift_service import calendar_shift_data, centre_timetable, clock_key, load_shift_context
from services.therapist_work_days import DAY_NAMES, days_for, work_days_map

ACTIONS = ("add", "move", "replace", "remove")
# Said once while staff make the change, but not marked or listed afterwards (user decision, 23 Dec 2026).
ONLY_WHEN_CHANGING = {"DAY_OFF"}
MAX_WEEKS_AHEAD = 53


def today_ist() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def next_monday(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def first_day(start: date, weekday: int) -> date:
    """The first date on this weekday, on or after ``start``."""
    return start + timedelta(days=(weekday - start.weekday()) % 7)


def table_present(session: Session) -> bool:
    connection = session.connection()
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    return inspect(connection).has_table(FixedScheduleEntry.__tablename__, schema=schema)


def _prepare_write(session: Session) -> None:
    """One timetable change at a time, creating the table on an older installation's first save."""
    connection = session.connection()
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x46495853})
    elif connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    if not table_present(session):
        FixedScheduleEntry.__table__.create(connection, checkfirst=True)


def _hhmm(slot: int) -> str:
    return f"{slot_def(slot).start_time:%H:%M}"


def _clock(slot: int) -> str:
    value = slot_def(slot).start_time
    return f"{value.hour % 12 or 12}:{value.minute:02d} {'AM' if value.hour < 12 else 'PM'}"


def _nice(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


@dataclass(frozen=True)
class Placement:
    """A weekly slot being checked: saved already, or about to be saved."""

    location_id: int
    weekday: int
    slot_index: int
    therapist_id: int
    patient_id: int
    department_id: int
    start_date: date
    end_date: date | None = None
    id: int | None = None


def _placement(row: FixedScheduleEntry) -> Placement:
    return Placement(row.location_id, row.weekday, row.slot_index, row.therapist_id, row.patient_id,
                     row.department_id, row.start_date, row.end_date, row.id)


def _covers(item: Placement, day: date) -> bool:
    return item.start_date <= day and (item.end_date is None or item.end_date >= day)


def _dates_overlap(a: Placement, b: Placement) -> bool:
    return ((a.end_date is None or a.end_date >= b.start_date)
            and (b.end_date is None or b.end_date >= a.start_date))


@dataclass
class Book:
    """Everything needed to check timetable slots, read once per request."""

    session: Session
    items: list[Placement] = field(default_factory=list)

    def __post_init__(self) -> None:
        from services.school_going_doctors import school_going_ids

        session = self.session
        if table_present(session):
            rows = session.scalars(select(FixedScheduleEntry).order_by(FixedScheduleEntry.id))
            self.created_at = {}
            for row in rows:
                self.items.append(_placement(row))
                self.created_at[row.id] = row.created_at
        self.patients = {row.id: row for row in session.scalars(select(Patient))}
        self.therapists = {row.id: row for row in session.scalars(select(Therapist))}
        self.departments = {row.id: row for row in session.scalars(select(Department))}
        self.locations = {row.id: row for row in session.scalars(select(Location))}
        self.plans: dict[int, list[TreatmentRequirement]] = defaultdict(list)
        self.gives: dict[int, set[int]] = defaultdict(set)
        for row in session.scalars(select(TreatmentRequirement).where(
                TreatmentRequirement.active.is_(True), TreatmentRequirement.sessions_per_week > 0,
        ).order_by(TreatmentRequirement.sequence_order, TreatmentRequirement.id)):
            if row.source_status == "ADMIN_RESERVATION_ONLY":
                continue  # A one-off staff booking, not a weekly plan.
            self.plans[row.patient_id].append(row)
            self.gives[row.assigned_therapist_id].add(row.department_id)
        self.shifts = load_shift_context(session)
        self.work_days = work_days_map(session)
        self.meetings = load_meeting_slots(session)
        self.school_doctors = school_going_ids(session)

    # ------------------------------------------------------------------ names
    def child(self, patient_id: int) -> str:
        row = self.patients.get(patient_id)
        return (row.name or row.patient_code) if row else "This child"

    def doctor(self, therapist_id: int) -> str:
        row = self.therapists.get(therapist_id)
        return row.name if row else "This clinician"

    def therapy(self, department_id: int) -> str:
        row = self.departments.get(department_id)
        return row.name if row else "This therapy"

    # ------------------------------------------------------------------ plan
    def weekly_count(self, patient_id: int, department_id: int, start: date) -> int:
        """Slots a child has for one therapy in the week beginning on ``start``."""
        return sum(item.patient_id == patient_id and item.department_id == department_id
                   and _covers(item, first_day(start, item.weekday)) for item in self.items)

    def weekly_target(self, patient_id: int, department_id: int) -> int:
        return sum(row.sessions_per_week for row in self.plans[patient_id] if row.department_id == department_id)

    def therapy_for(self, patient_id: int, therapist_id: int, start: date) -> int:
        """The therapy from the child's plan that this clinician would give in a new slot."""
        plans = self.plans[patient_id]
        fits = ([row for row in plans if row.assigned_therapist_id == therapist_id]
                or [row for row in plans if row.department_id in self.gives[therapist_id]])
        if not fits:
            return self.therapists[therapist_id].department_id
        return max(fits, key=lambda row: self.weekly_target(patient_id, row.department_id)
                   - self.weekly_count(patient_id, row.department_id, start)).department_id

    # ------------------------------------------------------------------ checks
    def blocks(self, item: Placement, *, child_label: Callable[[int], str] | None = None) -> list[dict]:
        """Reasons this slot can never be used as it is."""
        found = []
        describe_child = child_label or self.child

        def block(code: str, message: str) -> None:
            found.append({"code": code, "level": "block", "message": message})

        day = DAY_NAMES[item.weekday]
        child, doctor = self.patients.get(item.patient_id), self.therapists.get(item.therapist_id)
        if child is None:
            block("CHILD_NOT_FOUND", "This child is not in the app.")
        elif not child.active:
            block("CHILD_INACTIVE", f"{describe_child(item.patient_id)} is inactive.")
        if doctor is None:
            block("THERAPIST_NOT_FOUND", "This clinician is not in the app.")
        elif not doctor.active:
            block("THERAPIST_INACTIVE", f"{doctor.name} is inactive.")
        elif doctor.location_id != item.location_id:
            block("THERAPIST_OTHER_CENTRE", f"{doctor.name} works at another centre.")
        if meeting_blocks_slot(self.meetings, item.location_id, item.weekday, item.slot_index):
            block("CENTRE_MEETING", f"{day} {_clock(item.slot_index)} is reserved for a centre meeting.")
        for other in self.items:
            if other is item or (other.id is not None and other.id == item.id) or other.weekday != item.weekday \
                    or not _dates_overlap(item, other) or not slots_overlap(item.slot_index, other.slot_index):
                continue
            when = f"{day} at {_clock(other.slot_index)}"
            if other.start_date > item.start_date:
                when += f" from {_nice(other.start_date)}"
            if other.therapist_id == item.therapist_id:
                block("THERAPIST_BOOKED", f"{self.doctor(item.therapist_id)} already has "
                                          f"{describe_child(other.patient_id)} on {when}.")
            if other.patient_id == item.patient_id:
                block("CHILD_BOOKED", f"{describe_child(item.patient_id)} is already with "
                                      f"{self.doctor(other.therapist_id)} on {when}.")
        return found

    def warnings(self, item: Placement, *, child_label: Callable[[int], str] | None = None) -> list[dict]:
        """Differences from the child's plan or the clinician's shift; staff decide.

        The number of weekly sessions is not one of them (user decision, 23 Dec 2026).
        """
        found = []

        def warn(code: str, message: str) -> None:
            found.append({"code": code, "level": "warning", "message": message})

        child = (child_label or self.child)(item.patient_id)
        doctor = self.doctor(item.therapist_id)
        therapy, day = self.therapy(item.department_id), DAY_NAMES[item.weekday]
        plans = self.plans[item.patient_id]
        matching = [row for row in plans if row.department_id == item.department_id]
        if not plans:
            warn("NO_ACTIVE_PLAN", f"{child} has no active therapy plan.")
        elif not matching:
            warn("THERAPY_NOT_IN_PLAN", f"{therapy} is not in {child}'s plan.")
        else:
            if all(row.assigned_therapist_id != item.therapist_id for row in matching):
                names = ", ".join(sorted({self.doctor(row.assigned_therapist_id) for row in matching}))
                warn("THERAPIST_MISMATCH", f"The plan has {names} for {therapy}, not {doctor}.")
            if all(row.location_id not in (None, item.location_id) for row in matching):
                warn("CENTRE_MISMATCH", f"{child}'s plan for {therapy} is at another centre.")
        row = self.therapists.get(item.therapist_id)
        if row is not None:
            if item.slot_index not in self.shifts.therapist_sessions(row.id, row.location_id):
                warn("OUTSIDE_SHIFT", f"{_clock(item.slot_index)} is outside {doctor}'s shift.")
            if item.weekday not in days_for(self.work_days, row.id):
                warn("DAY_OFF", f"{doctor} does not work on {day}s.")
            if row.id in self.school_doctors:
                warn("THERAPIST_SCHOOL_GOING", f"{doctor} is marked as school-going.")
        elsewhere = {other.location_id for other in self.items if other.patient_id == item.patient_id
                     and other.weekday == item.weekday and _dates_overlap(item, other)} - {item.location_id}
        if elsewhere:
            names = ", ".join(sorted(self.locations[value].name for value in elsewhere))
            warn("TWO_CENTRES", f"{child} also goes to {names} on {day}s.")
        return found


# ---------------------------------------------------------------------- the screen
def parse_start(value: object, today: date, *, default: bool = False) -> date:
    if value in (None, "") and default:
        return next_monday(today)
    try:
        start = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        start = None
    if start is None:
        raise ValueError("Choose a start date.")
    if start <= today:
        raise ValueError("Choose a start date after today. Use the calendar for changes to today.")
    if start > today + timedelta(weeks=MAX_WEEKS_AHEAD):
        raise ValueError("Choose a start date within the next year.")
    return start


def overview(session: Session, location_id: int | None, start_value: object = None, *,
             today: date | None = None) -> dict:
    """One centre's timetable as it stands from the chosen start date, with everything to review."""
    today = today or today_ist()
    start = parse_start(start_value, today, default=True)
    book = Book(session)
    locations = sorted((row for row in book.locations.values() if row.active), key=lambda row: (row.name, row.id))
    if location_id not in {row.id for row in locations}:
        location_id = locations[0].id if locations else None
    payload = {
        "locations": [{"id": row.id, "name": row.name} for row in locations], "locationId": location_id,
        "startDate": start.isoformat(), "earliestStart": (today + timedelta(days=1)).isoformat(),
        "days": [{"weekday": day, "name": DAY_NAMES[day], "date": first_day(start, day).isoformat()}
                 for day in WORKING_DAYS],
        "inUse": False, "nextDays": [], "sessions": [], "therapists": [], "patients": [], "entries": [], "upcoming": [], "meetings": [], "issues": [],
    }
    if location_id is None:
        return payload

    from services.fixed_copy import activation_date, fixed_centres, next_days
    payload["inUse"] = location_id in fixed_centres(session)
    starts = activation_date(session, location_id) if payload["inUse"] else None
    payload["inUseFrom"] = starts.isoformat() if starts else None
    payload["nextDays"] = next_days(session, location_id)
    latest = _latest_change(session, location_id, today)
    payload["undo"] = ({"id": latest.id, "label": json.loads(latest.new_value)["label"]}
                       if latest else None)
    mine = [item for item in book.items if item.location_id == location_id]
    current = [item for item in mine if _covers(item, first_day(start, item.weekday))]
    upcoming = [item for item in mine if item.start_date > first_day(start, item.weekday)]
    listed = {item.therapist_id for item in (*current, *upcoming)}
    doctors = sorted((row for row in book.therapists.values() if row.location_id == location_id
                      and (row.active or row.id in listed) or row.id in listed),
                     key=lambda row: (row.name.lower(), row.id))
    shift_data = calendar_shift_data(session, doctors, {item.slot_index for item in mine})
    payload["therapists"] = [{
        "id": row.id, "name": row.name, "department": book.therapy(row.department_id), "active": row.active,
        "sessions": shift_data["therapistShifts"][row.id]["sessions"],
        "breaks": shift_data["therapistShifts"][row.id]["breaks"],
        "workDays": sorted(days_for(book.work_days, row.id)),
    } for row in doctors]
    rows = {slot for row in payload["therapists"] for slot in row["sessions"]} | {item.slot_index for item in mine}
    rows |= set(centre_timetable(session, location_id).order)
    payload["sessions"] = [{"id": slot, "start": _hhmm(slot), "end": f"{slot_def(slot).end_time:%H:%M}"}
                           for slot in sorted(rows, key=clock_key)]
    payload["patients"] = [{"id": row.id, "code": row.patient_code, "name": row.name or row.patient_code}
                           for row in sorted(book.patients.values(), key=lambda row: row.patient_code) if row.active]
    payload["meetings"] = [{"weekday": day, "start": _hhmm(slot), "end": f"{slot_def(slot).end_time:%H:%M}"}
                           for (centre, day), slots in book.meetings.items() if centre == location_id
                           for slot in sorted(slots, key=clock_key)]

    def shown(item: Placement) -> dict:
        patient = book.patients.get(item.patient_id)
        return {"id": item.id, "weekday": item.weekday, "slot": item.slot_index, "time": _hhmm(item.slot_index),
                "therapistId": item.therapist_id, "therapist": book.doctor(item.therapist_id),
                "patientId": item.patient_id, "patientName": book.child(item.patient_id),
                "patientCode": patient.patient_code if patient else "", "departmentId": item.department_id,
                "therapy": book.therapy(item.department_id), "startDate": item.start_date.isoformat(),
                "endDate": item.end_date.isoformat() if item.end_date else None}

    order = lambda item: (item.weekday, clock_key(item.slot_index), book.doctor(item.therapist_id))  # noqa: E731
    for item in sorted(current, key=order):
        problems = [*book.blocks(item), *(warning for warning in book.warnings(item)
                                          if warning["code"] not in ONLY_WHEN_CHANGING)]
        entry = {**shown(item), "problems": problems}
        payload["entries"].append(entry)
        payload["issues"] += [{**problem, "entryId": item.id, "patientId": item.patient_id,
                               "child": entry["patientName"], "weekday": item.weekday, "slot": item.slot_index,
                               "time": entry["time"], "therapist": entry["therapist"]} for problem in problems]
    payload["issues"].sort(key=lambda issue: issue["level"] != "block")
    payload["upcoming"] = [shown(item) for item in sorted(upcoming, key=lambda item: item.start_date)]
    return payload


# ---------------------------------------------------------------------- changes
def _number(body: dict, key: str, message: str) -> int:
    value = body.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(message)
    return value


@dataclass
class Change:
    action: str
    start: date
    old: Placement | None
    new: Placement | None
    problems: list[dict]
    therapies: list[dict]
    summary: dict
    removals: tuple[Placement, ...] = ()

    @property
    def blocked(self) -> bool:
        return any(problem["level"] == "block" for problem in self.problems)

    def payload(self) -> dict:
        return {"action": self.action, "blocked": self.blocked, "problems": self.problems,
                "therapies": self.therapies, **self.summary}


def _read_change(session: Session, body: dict, today: date) -> Change:
    action = body.get("action")
    if action not in ACTIONS:
        raise ValueError("Choose add, move, replace or remove.")
    start = parse_start(body.get("startDate"), today)
    location_id = _number(body, "locationId", "Choose a centre.")
    book = Book(session)
    centre = book.locations.get(location_id)
    if centre is None or not centre.active:
        raise ValueError("Choose an active centre.")

    old = None
    if action != "add":
        entry_id = _number(body, "entryId", "Choose a slot in the timetable.")
        old = next((item for item in book.items if item.id == entry_id and item.location_id == location_id), None)
        if old is None or not _covers(old, first_day(start, old.weekday)):
            raise ValueError("This slot has changed. Refresh the timetable and try again.")
    if action == "remove":
        when = first_day(start, old.weekday)
        group = sorted((item for item in book.items if item.location_id == location_id
                        and item.patient_id == old.patient_id and item.weekday == old.weekday
                        and _covers(item, when)), key=lambda item: _hhmm(item.slot_index))
        summary = _summary(book, old, None, when)
        summary["daySessions"] = [{"id": item.id, **_summary(book, item, None, when)["from"]} for item in group]
        # Legacy data can have reused IDs. Bind the review to the actual sessions,
        # their creation times, the selected row and the effective date.
        snapshot = [start, old.id, summary["daySessions"],
                    [(vars(item), book.created_at[item.id]) for item in group]]
        summary["removalVersion"] = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, default=str).encode()
        ).hexdigest()
        scope = body.get("removeScope", "single")
        if scope not in ("single", "day"):
            raise ValueError("Choose this session or all sessions on this day.")
        if scope == "day" and body.get("reviewedIds") != [item.id for item in group]:
            raise ValueError("The sessions changed. Reopen Remove to review them again.")
        return Change(action, start, old, None, [], [], summary, tuple(group) if scope == "day" else (old,))

    if action == "replace":
        weekday, slot, therapist_id = old.weekday, old.slot_index, old.therapist_id
    else:
        weekday = _number(body, "weekday", "Choose a day from Monday to Saturday.")
        slot = _number(body, "slot", "Choose a session time.")
        therapist_id = _number(body, "therapistId", "Choose a clinician.")
    patient_id = old.patient_id if action == "move" else _number(body, "patientId", "Choose a child from the list.")
    if weekday not in WORKING_DAYS:
        raise ValueError("Choose a day from Monday to Saturday.")
    doctor = book.therapists.get(therapist_id)
    if patient_id not in book.patients:
        raise ValueError("This child is not in the app.")
    if doctor is None:
        raise ValueError("This clinician is not in the app.")
    if not known_slot(slot) or slot not in {
            *centre_timetable(session, location_id).order,
            *book.shifts.therapist_sessions(therapist_id, doctor.location_id), *([old.slot_index] if old else ())}:
        raise ValueError("Choose one of this centre's session times.")

    # Check against the timetable as it will be: without the slot being given up.
    if old is not None:
        kept = [item for item in book.items if item.id != old.id]
        left = ended(old, start)
        book.items = [*kept, left] if left else kept
    choices = list(dict.fromkeys(row.department_id for row in book.plans[patient_id]))
    department_id = body.get("departmentId")
    if department_id is None:
        department_id = (old.department_id if action == "move"
                         else book.therapy_for(patient_id, therapist_id, start))
    elif type(department_id) is not int or department_id not in {
            *choices, doctor.department_id, *([old.department_id] if action == "move" else ())}:
        raise ValueError("Choose a therapy from the child's plan.")
    if department_id not in choices:
        choices.append(department_id)
    when = first_day(start, weekday)
    # Moving inside a slot that already has an end date keeps that end date.
    end = old.end_date if action == "move" and old.end_date and old.end_date >= when else None
    new = Placement(location_id, weekday, slot, therapist_id, patient_id, department_id, when, end)
    if action == "move" and (new.weekday, new.slot_index, new.therapist_id, new.department_id) == (
            old.weekday, old.slot_index, old.therapist_id, old.department_id):
        raise ValueError("The child already has this slot.")
    if action == "replace" and patient_id == old.patient_id and department_id == old.department_id:
        raise ValueError("The child already has this slot.")
    problems = book.blocks(new)
    book.items = [*book.items, new]
    problems += book.warnings(new)
    therapies = [{"id": value, "name": book.therapy(value), "selected": value == department_id} for value in choices]
    summary = _summary(book, old, new, when)
    if action == "add":
        summary["reviewPlan"] = (
            not problems and slot in centre_timetable(session, location_id).order
            and any(row.department_id == department_id and row.assigned_therapist_id == therapist_id
                    and row.location_id in (None, location_id) for row in book.plans[patient_id])
            and book.weekly_count(patient_id, department_id, start) <= book.weekly_target(patient_id, department_id)
            and sum(i.patient_id == patient_id and i.department_id == department_id and i.weekday == weekday
                    and _covers(i, when) for i in book.items) == 1)
    return Change(action, start, old, new, problems, therapies, summary)


def _summary(book: Book, old: Placement | None, new: Placement | None, when: date) -> dict:
    def described(item: Placement | None) -> dict | None:
        return None if item is None else {
            "child": book.child(item.patient_id), "therapist": book.doctor(item.therapist_id),
            "therapy": book.therapy(item.department_id), "day": DAY_NAMES[item.weekday],
            "weekday": item.weekday, "time": _clock(item.slot_index)}
    return {"from": described(old), "to": described(new), "firstDate": when.isoformat()}


def check_change(session: Session, body: dict, *, today: date | None = None) -> dict:
    """What a change would do, before staff save it. Writes nothing."""
    if body.get("action") == "undo":
        return _undo(session, body, today or today_ist())
    return _read_change(session, body, today or today_ist()).payload()


def ended(item: Placement, start: date) -> Placement | None:
    """What is left of a slot given up from ``start``: its earlier weeks, or nothing."""
    last = first_day(start, item.weekday) - timedelta(days=7)
    return Placement(**{**item.__dict__, "end_date": last}) if last >= item.start_date else None


def store(session: Session, action: str, start: date, old: Placement | None, new: Placement | None,
          actor: str, *, new_id: int | None = None) -> int | None:
    """Write one checked change with its audit row; returns the new slot's id."""
    row = None
    if old is not None:
        saved, left = session.get(FixedScheduleEntry, old.id), ended(old, start)
        if left is None:
            session.delete(saved)  # It never ran before this change, so nothing is left to keep.
        else:
            saved.end_date = left.end_date
    if new is not None:
        row = FixedScheduleEntry(id=new_id, **{key: value for key, value in new.__dict__.items() if key != "id"},
                                 created_by=(actor or "staff")[:120])
        session.add(row)

    def recorded(item: Placement | None) -> str | None:
        return None if item is None else json.dumps(
            {key: value.isoformat() if isinstance(value, date) else value for key, value in item.__dict__.items()})

    session.add(AuditLog(action=f"fixed_schedule_{action}", entity=f"patient:{(new or old).patient_id}",
                         user=(actor or "staff")[:80], old_value=recorded(old), new_value=recorded(new)))
    session.flush()
    return row.id if row is not None else None


def _snapshot(row: FixedScheduleEntry) -> dict:
    return {col.name: value.isoformat() if isinstance(value := getattr(row, col.name), date) else value
            for col in FixedScheduleEntry.__table__.columns}


def _reserve_sqlite_ids(session: Session, count: int) -> range:
    """Reserve IDs under the timetable write lock, including on pre-existing SQLite tables."""
    connection = session.connection()
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS fixed_schedule_sequence "
        "(singleton INTEGER PRIMARY KEY CHECK (singleton = 1), last_id INTEGER NOT NULL)"
    )
    last = connection.exec_driver_sql("SELECT last_id FROM fixed_schedule_sequence").scalar()
    if last is None:
        # A deleted entry may exist only in a previous Undo snapshot.
        last = 0
        for before, after in session.execute(select(AuditLog.old_value, AuditLog.new_value).where(
                AuditLog.action == "fixed_schedule_batch")):
            for row in json.loads(before) + json.loads(after)["rows"]:
                last = max(last, row["id"])
    # Imported rows may be newer than the counter. Capture them even on a removal.
    last = max(last, connection.exec_driver_sql("SELECT max(id) FROM fixed_schedule_entries").scalar() or 0)
    connection.exec_driver_sql(
        "INSERT INTO fixed_schedule_sequence (singleton, last_id) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET last_id = excluded.last_id", (last + count,)
    )
    return range(last + 1, last + count + 1)


def save_batch(session: Session, start: date, changes: list[tuple[str, Placement | None, Placement | None]],
               *, actor: str, label: str) -> list[int | None]:
    """Record exactly one undoable change for one staff confirmation."""
    before = [_snapshot(session.get(FixedScheduleEntry, old.id)) for _, old, _ in changes if old is not None]
    sqlite = session.connection().dialect.name == "sqlite"
    ids = iter(_reserve_sqlite_ids(session, sum(new is not None for _, _, new in changes))) if sqlite else None
    created = [store(session, action, start, old, new, actor,
                     new_id=next(ids) if ids is not None and new is not None else None)
               for action, old, new in changes]
    after = []
    for entry_id in sorted({row["id"] for row in before} | {value for value in created if value is not None}):
        row = session.get(FixedScheduleEntry, entry_id)
        if row is not None:
            after.append(_snapshot(row))
    placement = changes[0][1] or changes[0][2]
    effective = min(first_day(start, item.weekday) for _, old, new in changes for item in (old, new) if item)
    session.add(AuditLog(action="fixed_schedule_batch", entity=f"fixed-centre:{placement.location_id}",
                         user=(actor or "staff")[:80], old_value=json.dumps(before),
                         new_value=json.dumps({"rows": after, "effective": effective.isoformat(), "label": label})))
    return created


def _latest_change(session: Session, location_id: int, today: date) -> Row | None:
    undone = set()
    history = session.execute(select(AuditLog.id, AuditLog.action, AuditLog.old_value, AuditLog.new_value).where(
        AuditLog.entity == f"fixed-centre:{location_id}",
        AuditLog.action.in_(("fixed_schedule_batch", "fixed_schedule_undo")),
    ).order_by(AuditLog.id.desc()))
    for change in history:
        if change.action == "fixed_schedule_undo":
            undone.add(int(change.old_value))
        elif change.id not in undone and _undo_effective(change) > today:
            return change
    return None


def _undo_effective(change: Row) -> date:
    return date.fromisoformat(json.loads(change.new_value)["effective"])


def _undo(session: Session, body: dict, today: date, *, actor: str | None = None) -> dict:
    location_id = _number(body, "locationId", "Choose a centre.")
    version_id = _number(body, "versionId", "Review the latest change first.")
    change = _latest_change(session, location_id, today)
    if change is None or version_id != change.id:
        raise ValueError("The latest change has changed. Refresh the timetable and review again.")
    data = json.loads(change.new_value)
    effective = _undo_effective(change)
    before = {row["id"]: row for row in json.loads(change.old_value)}
    after = {row["id"]: row for row in data["rows"]}
    affected = before.keys() | after.keys()
    current = {}
    for entry_id in sorted(affected):
        row = session.get(FixedScheduleEntry, entry_id, populate_existing=True)
        if row is not None:
            current[entry_id] = row
    if {key: _snapshot(row) for key, row in current.items()} != after:
        raise ValueError("The affected sessions have changed. Refresh the timetable and review again.")

    restored = {}
    for entry_id, values in before.items():
        attributes = dict(values)
        for field_name in ("start_date", "end_date"):
            attributes[field_name] = date.fromisoformat(values[field_name]) if values[field_name] else None
        attributes["created_at"] = datetime.fromisoformat(values["created_at"])
        restored[entry_id] = FixedScheduleEntry(**attributes)
    book = Book(session)
    if location_id not in book.locations or not book.locations[location_id].active:
        raise ValueError("Choose an active centre.")
    book.items = [item for item in book.items if item.id not in affected]
    book.items.extend(_placement(row) for row in restored.values())
    for row in restored.values():
        item = _placement(row)
        future = max(item.start_date, first_day(effective, item.weekday))
        if item.end_date is not None and item.end_date < future:
            continue
        problems = book.blocks(replace(item, start_date=future))
        if problems:
            raise ValueError("Undo would create a conflict. " + problems[0]["message"])

    def described(rows):
        return [_summary(book, None, _placement(row), effective)["to"] for row in rows
                if row.end_date is None or row.end_date >= first_day(effective, row.weekday)]

    if actor is not None:
        for entry_id, row in current.items():
            if entry_id not in restored:
                session.delete(row)
        for entry_id, row in restored.items():
            if entry_id in current:
                for col in FixedScheduleEntry.__table__.columns:
                    setattr(current[entry_id], col.name, getattr(row, col.name))
            else:
                session.add(row)
        session.add(AuditLog(action="fixed_schedule_undo", entity=f"fixed-centre:{location_id}",
                             user=(actor or "staff")[:80], old_value=str(change.id)))
    return {"action": "undo", "label": data["label"], "effective": effective.isoformat(),
            "current": described(current.values()) if actor is None else [],
            "restored": described(restored.values())}


def save_change(session: Session, body: dict, *, actor: str, today: date | None = None) -> dict:
    """Save one checked change; a blocked change is refused."""
    _prepare_write(session)
    if body.get("action") == "undo":
        return _undo(session, body, today or today_ist(), actor=actor)
    change = _read_change(session, body, today or today_ist())
    if change.removals and body.get("removalVersion") != change.summary["removalVersion"]:
        raise ValueError("The sessions changed or the review expired. Refresh the timetable and review again.")
    if change.blocked:
        raise ValueError(" ".join(p["message"] for p in change.problems if p["level"] == "block"))
    if change.removals:
        save_batch(session, change.start, [("remove", item, None) for item in change.removals],
                   actor=actor, label="Remove weekly sessions")
        return {**change.payload(), "entryId": None, "removed": len(change.removals)}
    entry_id, = save_batch(session, change.start, [(change.action, change.old, change.new)],
                           actor=actor, label=f"{change.action.capitalize()} weekly session")
    return {**change.payload(), "entryId": entry_id}
