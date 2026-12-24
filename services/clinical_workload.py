"""Read-only weekly workload for Clinical Team."""

from collections import Counter, defaultdict
from datetime import date, timedelta
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from config import SCHEDULING_WEEK_DAYS
from database.models import (
    Appointment, FixedScheduleEntry, Patient, PatientAbsence, Therapist, TherapistAbsence,
)
from database.repository import ACTIVE_SCHEDULE_STATUSES, absence_sessions
from scheduling.slot_config import slots_overlap
from scheduling.types import meeting_blocks_slot
from services.fixed_copy import COPIED_KEY, activation_date, fixed_centres
from services.fixed_schedule import table_present, today_ist
from services.holidays import closed_centres
from services.meeting_service import load_meeting_slots
from services.school_going_doctors import read_workflow_setting
from services.shift_service import centre_timetable
from services.therapist_work_days import days_for


def _leave(session, model, person, start, end):
    full, partial = set(), defaultdict(set)
    for row in session.scalars(select(model).where(model.date.between(start, end))):
        key = (row.date, getattr(row, person))
        if row.full_day:
            full.add(key)
        else:
            partial[key].update(absence_sessions(row.start_slot, row.end_slot))
    return full, partial


def weekly_workload(session: Session, start: date, therapists: list[Therapist],
                    shifts: dict, work_days: dict) -> dict[int, dict]:
    """Count actual sessions plus eligible future slots that have yet to be copied."""
    days = [start + timedelta(days=i) for i in range(SCHEDULING_WEEK_DAYS)]
    end = days[-1]
    today = today_ist()
    starts = {loc: activation_date(session, loc) or date.min for loc in fixed_centres(session)}
    fixed = {loc for loc, first in starts.items() if first <= end}
    doctors = {v.id: v for v in therapists}
    booked, capacity, outside = Counter(), Counter(), Counter()
    records = list(session.execute(select(
        Appointment.date, Appointment.therapist_id, Appointment.patient_id,
        Appointment.location_id, Appointment.slot_index, Appointment.status,
    ).where(Appointment.date.between(start, end))))

    # Other centres keep the existing calendar-only count and six-day capacity.
    for doctor in therapists:
        if doctor.location_id not in fixed:
            capacity[doctor.id] = len(shifts[doctor.id]["sessions"]) * len(days)
    meetings = load_meeting_slots(session) if fixed else {}
    closed = {day: closed_centres(session, day) for day in days} if fixed else {}
    away, partial = _leave(session, TherapistAbsence, "therapist_id", start, end) if fixed else (set(), {})

    def unavailable(day, doctor, slot):
        return (doctor.location_id in closed[day] or (day, doctor.id) in away
                or slot in partial.get((day, doctor.id), ())
                or meeting_blocks_slot(meetings, doctor.location_id, day.weekday(), slot))

    def count_booking(day, doctor, slot):
        booked[doctor.id] += 1
        if doctor.location_id in fixed and (
            day.weekday() not in days_for(work_days, doctor.id) or slot not in shifts[doctor.id]["sessions"]
        ):
            outside[doctor.id] += 1

    for doctor in therapists:
        if doctor.location_id not in fixed or not doctor.active:
            continue
        working = days_for(work_days, doctor.id)
        capacity[doctor.id] = sum(
            not unavailable(day, doctor, slot)
            for day in days if day.weekday() in working
            for slot in shifts[doctor.id]["sessions"]
        )

    occupied, visits = defaultdict(set), defaultdict(set)
    cancelled = set()
    for day, did, pid, loc, slot, status in records:
        if status not in ACTIVE_SCHEDULE_STATUSES:
            cancelled.add((day, did, pid, slot))
            continue
        occupied[day, did].add(slot)
        visits[day, pid].add((loc, slot))
        doctor = doctors.get(did)
        if doctor and (doctor.location_id not in fixed or not unavailable(day, doctor, slot)):
            count_booking(day, doctor, slot)

    copied = json.loads(read_workflow_setting(session, COPIED_KEY) or "{}") if fixed else {}
    future = {(loc, day) for loc in fixed for day in days
              if day > today and day >= starts[loc] and loc not in closed[day]
              and loc not in copied.get(day.isoformat(), ())}
    if future and table_present(session):
        child_away, child_partial = _leave(session, PatientAbsence, "patient_id", start, end)
        held = set(json.loads(read_workflow_setting(session, "zoho_quarantined_patients") or "[]"))
        sessions = {loc: set(centre_timetable(session, loc).order) for loc in fixed}
        entries = select(FixedScheduleEntry, Patient.patient_code).join(
            Patient, Patient.id == FixedScheduleEntry.patient_id
        ).where(FixedScheduleEntry.location_id.in_(fixed), FixedScheduleEntry.start_date <= end,
                (FixedScheduleEntry.end_date.is_(None) | (FixedScheduleEntry.end_date >= start)),
                Patient.active.is_(True))
        for item, code in session.execute(entries):
            day = days[item.weekday]
            loc, did, pid, slot = item.location_id, item.therapist_id, item.patient_id, item.slot_index
            doctor = doctors.get(did)
            if ((loc, day) not in future or item.start_date > day or (item.end_date and item.end_date < day)
                    or not doctor or not doctor.active or doctor.location_id != loc or code in held
                    or slot not in sessions[loc] or unavailable(day, doctor, slot)
                    or (day, pid) in child_away or slot in child_partial.get((day, pid), ())
                    or (day, did, pid, slot) in cancelled):
                continue
            if any(slots_overlap(slot, other) for other in occupied[day, did]):
                continue
            if any(other_loc != loc or slots_overlap(slot, other) for other_loc, other in visits[day, pid]):
                continue
            count_booking(day, doctor, slot)
            occupied[day, did].add(slot)
            visits[day, pid].add((loc, slot))

    return {v.id: {"appointments": booked[v.id], "capacity": capacity[v.id],
                   "outsideWorkHours": outside[v.id]} for v in therapists}
