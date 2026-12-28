"""The 2 AM copy: tomorrow's visits come from the Fixed Schedule (decided December 2026).

For a centre that uses the Fixed Schedule, the night job copies that weekday's slots into the
calendar instead of planning with the solver. A slot is left out, and listed for staff, when the
centre is closed, the child or clinician is inactive or absent, or that time is already taken by
something staff put on the calendar for that day. Each centre's day is copied once, so later
staff changes to the day are never overwritten.

Centres use the planner until staff switch them on (``SETTING_KEY``) on the Fixed Schedule page.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
import os
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from database.models import (
    AdminBookingDecision, AdminSlotReservation, Appointment, AppointmentStatus, AuditLog, Location, Patient,
    PatientAbsence, PatientAvailability, Therapist, TherapistAbsence, TherapistAvailability, TreatmentRequirement,
)
from database.repository import ACTIVE_SCHEDULE_STATUSES, absence_sessions
from scheduling.slot_config import slots_overlap
from scheduling.types import meeting_blocks_slot
from services.fixed_schedule import _clock, table_present
from services.holidays import closed_centres
from services.meeting_service import load_meeting_slots
from services.school_going_doctors import read_workflow_setting
from services.shift_service import centre_timetable, clock_key
from services.therapist_work_days import DAY_NAMES

SETTING_KEY = "fixed_schedule_centres"
COPIED_KEY = "fixed_schedule_copied"
SOURCE = "fixed_schedule"
RUN_HOUR = 2  # The night job runs at 02:00 IST and makes the following day.
ACTOR = "fixed_schedule"
PLACEHOLDER = "ADMIN_RESERVATION_ONLY"


def activation_date(session: Session, location_id: int) -> date | None:
    """First visit date covered by a staged activation, if one was specified."""
    value = read_workflow_setting(session, f"fixed_start_{location_id}")
    return date.fromisoformat(json.loads(value)) if value and value != "null" else None


def fixed_centres(session: Session, target: date | None = None) -> set[int]:
    """Centres whose daily visits come from the Fixed Schedule; empty until one is switched on."""
    try:
        centres = {int(value) for value in json.loads(read_workflow_setting(session, SETTING_KEY) or "[]")}
    except (TypeError, ValueError):
        return set()
    if target is None:
        return centres
    return {centre for centre in centres if (activation_date(session, centre) or date.min) <= target}


def next_days(session: Session, location_id: int, now: datetime | None = None) -> list[dict]:
    """The next six working days the 2 AM job has yet to make, with this centre's slots on each."""
    from database.models import FixedScheduleEntry

    now = (now or datetime.now(ZoneInfo("Asia/Kolkata"))).astimezone(ZoneInfo("Asia/Kolkata"))
    # A run makes the following day; today's run has happened once it is past 2 AM.
    day = now.date() + timedelta(days=2 if now.hour >= RUN_HOUR else 1)
    rows = [] if not table_present(session) else list(session.scalars(select(FixedScheduleEntry).where(
        FixedScheduleEntry.location_id == location_id)))
    closed, found = {}, []
    while len(found) < 6:
        if day.weekday() < 6:
            closed = closed_centres(session, day)
            found.append({"date": day.isoformat(), "slots": sum(
                row.weekday == day.weekday() and row.start_date <= day and (row.end_date is None or row.end_date >= day)
                for row in rows), "holiday": closed.get(location_id)})
        day += timedelta(days=1)
    return found


def switch_centre(session: Session, location_id: object, on: object, *, actor: str, now: datetime | None = None,
                  start_on: date | None = None) -> None:
    """Choose what makes a centre's daily visits from the next 2 AM run: its Fixed Schedule or the planner."""
    from flow_test.models import FlowSetting

    if type(on) is not bool:
        raise ValueError("Choose on or off.")
    centre = session.get(Location, location_id) if type(location_id) is int else None
    if centre is None or not centre.active:
        raise ValueError("Choose an active centre.")
    connection = session.connection()
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    if not inspect(connection).has_table(FlowSetting.__tablename__, schema=schema):
        raise ValueError("Daily operations are not set up here, so this cannot be switched on.")
    if on and not any(day["slots"] for day in next_days(session, centre.id, now)):
        raise ValueError("This timetable has no slots in the coming week. Fill it in before switching it on.")
    session.get(FlowSetting, SETTING_KEY, with_for_update=True)
    before = fixed_centres(session)
    after = before | {centre.id} if on else before - {centre.id}
    if after == before:
        return
    _setting(session, SETTING_KEY, sorted(after))
    if start_on or activation_date(session, centre.id):
        _setting(session, f"fixed_start_{centre.id}", start_on.isoformat() if on and start_on else None)
    session.add(AuditLog(action="fixed_schedule_switched", entity=f"location:{centre.id}", user=(actor or "staff")[:80],
                         old_value=json.dumps({"on": centre.id in before}),
                         new_value=json.dumps({"on": on, "from": start_on.isoformat() if on and start_on else None})))
    session.flush()


def not_planned(session: Session, target: date) -> set[int]:
    """Centres the solver must leave alone on this day: on the Fixed Schedule, or closed."""
    return fixed_centres(session, target) | set(closed_centres(session, target))


def planner_needed(session: Session, target: date) -> bool:
    """Whether any child still depends on the solver for this day."""
    skip = not_planned(session, target)
    return any((location or home) not in skip for location, home in session.execute(
        select(TreatmentRequirement.location_id, Therapist.location_id)
        .join(Therapist, Therapist.id == TreatmentRequirement.assigned_therapist_id)
        .join(Patient, Patient.id == TreatmentRequirement.patient_id)
        .where(TreatmentRequirement.active.is_(True), Patient.active.is_(True)).distinct()))


def _setting(session: Session, key: str, value: object) -> None:
    from flow_test.models import FlowSetting

    row = session.get(FlowSetting, key)
    if row is None:
        session.add(FlowSetting(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)


def copied_centres(session: Session, target: date) -> set[int]:
    stored = json.loads(read_workflow_setting(session, COPIED_KEY) or "{}")
    return set(stored.get(target.isoformat(), []))


def _mark_copied(session: Session, target: date, centres: set[int]) -> None:
    stored = json.loads(read_workflow_setting(session, COPIED_KEY) or "{}")
    oldest = (target - timedelta(days=14)).isoformat()
    stored = {day: ids for day, ids in stored.items() if day >= oldest}
    stored[target.isoformat()] = sorted(set(stored.get(target.isoformat(), [])) | centres)
    _setting(session, COPIED_KEY, stored)


@dataclass
class Copied:
    """What the copy did for one centre."""

    centre: str
    added: int = 0
    already: int = 0
    holiday: str | None = None
    skipped: list[str] = field(default_factory=list)


def _absent(rows, person: str) -> dict[int, list]:
    found = defaultdict(list)
    for row in rows:
        found[getattr(row, person)].append(row)
    return found


def _away(rows: list, slot: int) -> bool:
    return any(row.full_day or slot in absence_sessions(row.start_slot, row.end_slot) for row in rows)


def copy_centre(session: Session, target: date, centre: Location, *, schedule_directly: bool = False) -> Copied:
    """Create one centre's visits for one day from its timetable, inside the caller's transaction."""
    from database.models import FixedScheduleEntry

    report = Copied(centre.name)
    held = (set(json.loads(read_workflow_setting(session, "zoho_quarantined_patients") or "[]"))
            if schedule_directly else set())
    weekday = target.weekday()
    rows = [] if not table_present(session) else list(session.scalars(select(FixedScheduleEntry).where(
        FixedScheduleEntry.location_id == centre.id, FixedScheduleEntry.weekday == weekday,
        FixedScheduleEntry.start_date <= target)))
    rows = [row for row in rows if row.end_date is None or row.end_date >= target]
    if not rows:
        report.skipped.append(f"The Fixed Schedule has no slots on {DAY_NAMES[weekday]}s.")
        return report

    timetable = centre_timetable(session, centre.id)
    meetings = load_meeting_slots(session, centre.id)
    children = {row.id: row for row in session.scalars(select(Patient).where(
        Patient.id.in_({row.patient_id for row in rows})).with_for_update())}
    doctors = {row.id: row for row in session.scalars(select(Therapist).where(
        Therapist.id.in_({row.therapist_id for row in rows})))}
    child_away = _absent(session.scalars(select(PatientAbsence).where(PatientAbsence.date == target)), "patient_id")
    doctor_away = _absent(session.scalars(select(TherapistAbsence).where(TherapistAbsence.date == target)), "therapist_id")
    booked = list(session.scalars(select(Appointment).where(
        Appointment.date == target, Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES))))
    closed_child = {tuple(row) for row in session.execute(select(PatientAvailability.patient_id, PatientAvailability.slot_index).where(
        PatientAvailability.day_of_week == weekday, PatientAvailability.available.is_(False)))}
    closed_doctor = {tuple(row) for row in session.execute(select(TherapistAvailability.therapist_id, TherapistAvailability.slot_index).where(
        TherapistAvailability.day_of_week == weekday, TherapistAvailability.available.is_(False)))}
    plans = defaultdict(list)
    for row in session.scalars(select(TreatmentRequirement).where(
            TreatmentRequirement.patient_id.in_(children)).order_by(TreatmentRequirement.id)):
        plans[row.patient_id, row.department_id].append(row)

    visits: dict[int, list[Appointment]] = defaultdict(list)
    for row in sorted(rows, key=lambda row: (clock_key(row.slot_index), row.id)):
        child, doctor = children.get(row.patient_id), doctors.get(row.therapist_id)
        name = (child.name or child.patient_code) if child else "A child no longer in the app"
        where = f"{_clock(row.slot_index)}, {doctor.name if doctor else 'a clinician no longer in the app'}"
        reason = None
        if any(item.patient_id == row.patient_id and item.therapist_id == row.therapist_id
               and item.slot_index == row.slot_index for item in booked):
            report.already += 1
            continue
        if child is None or not child.active:
            reason = "the child is inactive"
        elif child.patient_code in held:
            reason = "the Zoho registration needs staff review"
        elif doctor is None or not doctor.active or doctor.location_id != centre.id:
            reason = "the clinician is inactive or at another centre"
        elif _away(doctor_away[row.therapist_id], row.slot_index):
            from services.leave_notices import record_leave
            record_leave(session, target, [row])
            reason = "the clinician is absent"
        elif _away(child_away[row.patient_id], row.slot_index):
            reason = "the child is absent"
        elif meeting_blocks_slot(meetings, centre.id, weekday, row.slot_index):
            reason = "there is a centre meeting"
        elif row.slot_index not in timetable.order:
            reason = "this time is no longer one of the centre's sessions"
        elif any(item.therapist_id == row.therapist_id and slots_overlap(item.slot_index, row.slot_index)
                 for item in booked):
            reason = "the clinician already has another visit then"
        elif any(item.patient_id == row.patient_id and slots_overlap(item.slot_index, row.slot_index)
                 for item in booked):
            reason = "the child already has another visit then"
        elif any(item.patient_id == row.patient_id and item.location_id != centre.id for item in booked):
            reason = "the child has a visit at another centre that day"
        if reason:
            report.skipped.append(f"{name}, {where}: {reason}.")
            continue
        new = Appointment(patient_id=row.patient_id, therapist_id=row.therapist_id, department_id=row.department_id,
                          location_id=centre.id, date=target, slot_index=row.slot_index,
                          status=AppointmentStatus.CONFIRMED if schedule_directly else AppointmentStatus.PROPOSED,
                          source=SOURCE)
        booked.append(new)  # Later slots are checked against this one too.
        visits[row.patient_id].append(new)

    for patient_id, items in visits.items():
        items.sort(key=lambda item: timetable.order.index(item.slot_index))
        runs = [[items[0]]]
        for item in items[1:]:
            if (runs[-1][-1].slot_index, item.slot_index) in timetable.links:
                runs[-1].append(item)
            else:
                runs.append([item])
        for run in runs:
            _save_visit(session, run, plans, closed_child, closed_doctor)
            if schedule_directly:
                session.add_all(AuditLog(action="fixed_scheduled_without_message", entity=f"appointment:{item.id}",
                                         user=ACTOR, new_value=target.isoformat()) for item in run)
            report.added += len(run)
    session.flush()
    return report


def _save_visit(session: Session, run: list[Appointment], plans: dict, closed_child: set, closed_doctor: set) -> None:
    """Save one back-to-back visit, recording where the timetable differs from the plan.

    The timetable is a staff decision, so a difference is stored as an accepted warning the way a
    staff booking stores it; the booking checks then treat the visit as intended.
    """
    accepted, counted = set(), {}
    bundle = f"FIXED-{uuid4().hex}"
    for item in run:
        options = plans[item.patient_id, item.department_id]
        active = [row for row in options if row.active and row.source_status != PLACEHOLDER]
        plan = min(active, key=lambda row: (row.assigned_therapist_id != item.therapist_id,
                                            row.location_id not in (None, item.location_id), row.id), default=None)
        if plan is not None and plan.assigned_therapist_id != item.therapist_id:
            accepted.add("THERAPIST_MISMATCH")
        counted[item.slot_index] = plan is not None
        if plan is None:
            # Not in the child's plan: the same placeholder a staff booking uses, kept for next week.
            plan = next((row for row in options if row.source_status == PLACEHOLDER
                         and row.assigned_therapist_id == item.therapist_id), None)
            if plan is None:
                plan = TreatmentRequirement(
                    patient_id=item.patient_id, department_id=item.department_id,
                    assigned_therapist_id=item.therapist_id, location_id=item.location_id, sessions_per_week=0,
                    sequence_order=0, active=False, source_status=PLACEHOLDER)
                session.add(plan)
                session.flush()
                options.append(plan)
        if (item.patient_id, item.slot_index) in closed_child:
            accepted.add("PATIENT_UNAVAILABLE")
        if (item.therapist_id, item.slot_index) in closed_doctor:
            accepted.add("THERAPIST_UNAVAILABLE")
        item.treatment_requirement_id, item.bundle_id = plan.id, bundle
    session.add_all(run)
    session.flush()
    request_id = f"fixed-{run[0].date}-{uuid4().hex[:16]}"
    session.add(AdminBookingDecision(
        request_id=request_id, fingerprint=request_id, appointment_ids=json.dumps([item.id for item in run]),
        warnings=json.dumps([{"code": code, "message": "Accepted in the Fixed Schedule."} for code in sorted(accepted)]),
        admin_user=ACTOR))
    session.flush()
    session.add_all(AdminSlotReservation(source_appointment_id=item.id, appointment_id=item.id, decision_id=request_id,
                                         counts_toward_requirement=counted[item.slot_index]) for item in run)


class _Checked(Exception):
    """Carries a rehearsal's result out of the transaction, so everything is rolled back."""


def check_day(flow: Any, target: date) -> dict | None:
    """What the copy would do for this day. Saves nothing."""
    try:
        return copy_day(flow, target, rehearse=True)
    except _Checked as checked:
        return checked.args[0]


def copy_day(flow: Any, target: date, *, record: bool = True, rehearse: bool = False) -> dict | None:
    """Copy each enabled centre once, queue offers when enabled, and report skipped sessions.

    Returns None when no centre is waiting to be copied. All centres are saved together or not at all.
    """
    with flow.lock, flow.sessions.begin() as session:
        done = copied_centres(session, target)
        centres = [row for row in session.scalars(select(Location).where(
            Location.id.in_(fixed_centres(session, target)), Location.active.is_(True)).order_by(Location.id))
            if row.id not in done]
        if not centres:
            return None
        closed = closed_centres(session, target)
        # An external sender can be stopped while the populated workflow stays in live mode.
        # Only newly created Thanal copies bypass offers during the messaging pause.
        from main_workflow.thanal_export import enabled as is_thanal

        direct = is_thanal(flow) and (
            not flow.live or os.getenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED", "false").strip().lower() != "true"
        )
        if direct:
            # Normally enforced by _publish, which has no offers to create during the pause.
            from flow_test.zoho_import import require_reconciled_source

            require_reconciled_source(session)
        reports = {}
        for centre in centres:
            reports[centre.id] = (Copied(centre.name, holiday=closed[centre.id]) if centre.id in closed
                                  else copy_centre(session, target, centre, schedule_directly=direct))
        added = sum(report.added for report in reports.values())
        offers = flow._publish(session, target) if added and not direct else 0
        # A closed centre is not marked as copied: nothing was copied for it.
        _mark_copied(session, target, set(reports) - set(closed))
        for location_id, report in reports.items():
            if report.skipped:
                flow._job_warning(session, f"fixed-copy:{target}:{location_id}",
                                  "Fixed Schedule copied — some slots left out",
                                  f"{report.centre}, {target:%a} {target.day} {target:%b}: {report.added} visits copied, "
                                  f"{len(report.skipped)} left out. " + " ".join(report.skipped))
        session.add(AuditLog(action="fixed_schedule_copied", entity=f"date:{target}", user=ACTOR, new_value=json.dumps(
            {str(key): {"added": report.added, "already": report.already, "leftOut": len(report.skipped),
                        "holiday": report.holiday} for key, report in reports.items()})))
        if record and added:
            record_copy(session, target, added)
        result = {"added": added, "offers": offers, "centres": [
            {"centre": report.centre, "added": report.added, "alreadyThere": report.already,
             "leftOut": len(report.skipped), "holiday": report.holiday} for report in reports.values()]}
        if rehearse:
            raise _Checked(result)
        return result


def record_copy(session: Session, target: date, added: int) -> None:
    """The day's initial plan in History, so "Reset to initial plan" returns to the copy."""
    from database.repository import record_daily_planning_start
    from services.schedule_history import record_version

    record_daily_planning_start(session, target)
    record_version(session, target, "night_plan", f"Copied from the Fixed Schedule ({added} visits)", ACTOR)
