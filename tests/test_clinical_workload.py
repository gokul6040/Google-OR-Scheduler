"""Clinical Team combines upcoming weekly slots and the saved calendar without writing visits."""

from datetime import timedelta

from sqlalchemy import select

import web_app
from database.models import (
    Appointment, AppointmentStatus, CentreMeeting, FixedScheduleEntry, Patient,
    PatientAbsence, TherapistAbsence, TreatmentRequirement,
)
from services import clinical_workload, fixed_copy
from services.shift_service import assign_shift, save_shift
from services.therapist_work_days import set_work_days
from tests.test_fixed_copy import MONDAY, entry, flow, holiday, plans, switch_on, visits


def workload(flow, monkeypatch, doctor, start=MONDAY, today=MONDAY - timedelta(days=2)):
    monkeypatch.setattr(web_app, "SessionLocal", flow.sessions)
    monkeypatch.setattr(clinical_workload, "today_ist", lambda: today)
    row = next(v for v in web_app.therapists_payload(start)["therapists"] if v["id"] == doctor)
    return row["appointments"], row["capacity"], row["outsideWorkHours"]


def test_full_week_then_cancel_replace_leave_and_meeting(flow, monkeypatch):
    child, doctor, therapy, centre = plans(flow)[0]
    switch_on(flow, centre)
    with flow.sessions.begin() as s:
        children = [Patient(patient_code=f"EX-{i}", name=f"Example {i}", active=True) for i in range(10)]
        s.add_all(children)
        s.flush()
        for weekday, count in enumerate([9, 8, 9, 8, 9, 9]):
            for slot in range(count):
                s.add(FixedScheduleEntry(patient_id=children[slot].id, therapist_id=doctor,
                    department_id=therapy, location_id=centre, weekday=weekday, slot_index=slot,
                    start_date=MONDAY, created_by="test"))
    assert workload(flow, monkeypatch, doctor) == (52, 60, 0)
    assert visits(flow) == []
    fixed_copy.copy_day(flow, MONDAY)
    assert workload(flow, monkeypatch, doctor) == (52, 60, 0)
    with flow.sessions.begin() as s:
        s.get(Appointment, visits(flow)[0].id).status = AppointmentStatus.CANCELLED_PATIENT
    assert workload(flow, monkeypatch, doctor) == (51, 60, 0)
    with flow.sessions.begin() as s:
        req = s.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == child))
        s.add(Appointment(patient_id=child, therapist_id=doctor, treatment_requirement_id=req.id,
                          department_id=therapy, location_id=centre, date=MONDAY, slot_index=0,
                          status=AppointmentStatus.CONFIRMED, source="replacement"))
    assert workload(flow, monkeypatch, doctor) == (52, 60, 0)
    with flow.sessions.begin() as s:
        s.add(TherapistAbsence(therapist_id=doctor, date=MONDAY + timedelta(days=1), full_day=True))
    assert workload(flow, monkeypatch, doctor) == (44, 50, 0)
    CentreMeeting.__table__.create(flow.engine, checkfirst=True)
    with flow.sessions.begin() as s:
        s.add(CentreMeeting(location_id=centre, weekday=2, slot_index=9))
    assert workload(flow, monkeypatch, doctor) == (44, 49, 0)
    assert workload(flow, monkeypatch, doctor, MONDAY + timedelta(days=7)) == (52, 59, 0)


def test_holidays_workdays_partial_leave_and_daily_overrides(flow, monkeypatch):
    child, doctor, therapy, centre = plans(flow)[0]
    switch_on(flow, centre)
    for day in range(6):
        entry(flow, child, doctor, therapy, centre, 0, weekday=day)
    holiday(flow, centre, MONDAY)
    with flow.sessions.begin() as s:
        set_work_days(s, doctor, [0, 1, 2, 3, 4], "staff")
        s.add(TherapistAbsence(therapist_id=doctor, date=MONDAY + timedelta(days=1),
                               full_day=False, start_slot=0, end_slot=1))
        s.add(PatientAbsence(patient_id=child, date=MONDAY + timedelta(days=2), full_day=True))
    # Thu/Fri plus an approved Saturday booking. Patient leave does not reduce capacity.
    assert workload(flow, monkeypatch, doctor) == (3, 38, 1)
    holiday(flow, None, MONDAY + timedelta(days=1))
    assert workload(flow, monkeypatch, doctor) == (3, 30, 1)


def test_staged_start_prebooked_slot_and_historical_week(flow, monkeypatch):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 0)
    entry(flow, child, doctor, therapy, centre, 1, weekday=1)
    switch_on(flow, centre)
    with flow.sessions.begin() as s:
        fixed_copy._setting(s, f"fixed_start_{centre}", (MONDAY + timedelta(days=1)).isoformat())
        req = s.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == child))
        s.add(Appointment(patient_id=child, therapist_id=doctor, treatment_requirement_id=req.id,
                          department_id=therapy, location_id=centre, date=MONDAY + timedelta(days=1),
                          slot_index=1, status=AppointmentStatus.PENDING_CONFIRMATION))
    assert workload(flow, monkeypatch, doctor) == (1, 60, 0)
    with flow.sessions.begin() as s:
        s.scalar(select(Appointment)).status = AppointmentStatus.CANCELLED_OTHER
    assert workload(flow, monkeypatch, doctor) == (0, 60, 0)
    assert workload(flow, monkeypatch, doctor, today=MONDAY + timedelta(days=30)) == (0, 60, 0)


def test_assigned_short_shift_and_working_days_define_capacity(flow, monkeypatch):
    child, doctor, therapy, centre = plans(flow)[0]
    switch_on(flow, centre)
    with flow.sessions.begin() as s:
        result = save_shift(s, location_id=centre, name="Morning", actor="staff", activate=True,
                            items=[{"kind": "session", "start": "09:00", "end": "09:40"},
                                   {"kind": "session", "start": "09:40", "end": "10:20"}])
        assign_shift(s, [doctor], result["shift"]["id"], "staff")
        set_work_days(s, doctor, [0, 2, 5], "staff")
    entry(flow, child, doctor, therapy, centre, 0)
    assert workload(flow, monkeypatch, doctor) == (1, 6, 0)
