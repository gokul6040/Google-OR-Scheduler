"""Daily overview uses only the selected centre's saved calendar and effective capacity."""

from datetime import timedelta

from sqlalchemy import select

import web_app
from database.models import (
    Appointment, AppointmentStatus, CentreMeeting, Location, TherapistAbsence, TreatmentRequirement,
)
from tests.test_fixed_copy import MONDAY, flow, holiday, plans


def test_daily_overview_scopes_sessions_recovery_and_capacity(flow, monkeypatch):
    monkeypatch.setattr(web_app, "SessionLocal", flow.sessions)
    child, doctor, therapy, centre = plans(flow)[0]
    with flow.sessions.begin() as session:
        other = Location(name="Another centre", capacity=8)
        session.add(other)
        session.flush()
        req = session.scalar(select(TreatmentRequirement.id).where(TreatmentRequirement.patient_id == child))

        def appointment(slot, status, location=centre, day=MONDAY):
            session.add(Appointment(patient_id=child, therapist_id=doctor, department_id=therapy,
                                    location_id=location, treatment_requirement_id=req,
                                    date=day, slot_index=slot, status=status))

        appointment(0, AppointmentStatus.CANCELLED_PATIENT)
        appointment(0, AppointmentStatus.CANCELLED_OTHER)
        appointment(0, AppointmentStatus.CONFIRMED)
        appointment(1, AppointmentStatus.CANCELLED_PATIENT)
        appointment(1, AppointmentStatus.CONFIRMED, other.id)
        appointment(1, AppointmentStatus.CONFIRMED, day=MONDAY + timedelta(days=1))
        appointment(2, AppointmentStatus.PENDING_CONFIRMATION)
        appointment(3, AppointmentStatus.NEEDS_RESCHEDULING)
        session.add(TherapistAbsence(therapist_id=doctor, date=MONDAY, full_day=False, start_slot=4, end_slot=4))
    CentreMeeting.__table__.create(flow.engine, checkfirst=True)
    with flow.sessions.begin() as session:
        session.add(CentreMeeting(location_id=centre, weekday=0, slot_index=5))

    result = web_app.daily_overview_payload(str(centre), MONDAY)
    assert [a["slot"] for a in result["appointments"]] == [0, 2]
    assert result["cancelledSlots"] == 2 and result["refilledSlots"] == 1
    assert sum(d["used"] for d in result["departments"]) == 2
    row = next(c for c in result["clinicians"] if c["id"] == doctor)
    assert row["capacity"] == 7 and len(row["free"]) == 5
    second = web_app.daily_overview_payload(str(other.id), MONDAY)
    assert len(second["appointments"]) == 1 and second["cancelledSlots"] == 0
    assert second["working"] == 0


def test_daily_overview_closure_and_full_day_leave(flow, monkeypatch):
    monkeypatch.setattr(web_app, "SessionLocal", flow.sessions)
    _, doctor, _, centre = plans(flow)[0]
    before = web_app.daily_overview_payload(str(centre), MONDAY)
    with flow.sessions.begin() as session:
        session.add(TherapistAbsence(therapist_id=doctor, date=MONDAY, full_day=True))
    result = web_app.daily_overview_payload(str(centre), MONDAY)
    assert result["working"] == before["working"] - 1
    holiday(flow, centre)
    closed = web_app.daily_overview_payload(str(centre), MONDAY)
    assert closed["holiday"] == "Pooja" and closed["working"] == 0
    assert not any(d["capacity"] for d in closed["departments"])


def test_archiving_releases_preserves_history_and_new_requests(flow, monkeypatch):
    from contextvars import ContextVar

    from database.models import AuditLog

    monkeypatch.setattr(web_app, "WORKSPACE_CONTEXT", ContextVar("workspace", default={"sessions": flow.sessions}))
    child, doctor, therapy, centre = plans(flow)[0]
    with flow.sessions.begin() as session:
        req = session.scalar(select(TreatmentRequirement.id).where(TreatmentRequirement.patient_id == child))
        for slot, status in enumerate((AppointmentStatus.NEEDS_RESCHEDULING, AppointmentStatus.CANCELLED_PATIENT,
                                      AppointmentStatus.NEEDS_RESCHEDULING)):
            visit = Appointment(patient_id=child, therapist_id=doctor, department_id=therapy,
                                location_id=centre, treatment_requirement_id=req,
                                date=MONDAY, slot_index=slot, status=status)
            session.add(visit)
            session.flush()
            if slot < 2:
                session.add(AuditLog(entity=f"appointment:{visit.id}", action="rescheduling_archived",
                                     old_value=status.value))
    assert web_app.overview_payload(MONDAY)["needsAttention"] == 1
    assert [r["slot"] for r in web_app.operations_payload(MONDAY)["needsRescheduling"]] == [2]
    with flow.sessions.begin() as session:
        records = list(session.scalars(select(Appointment).order_by(Appointment.slot_index)))
        assert [r.status.value for r in records] == ["NEEDS_RESCHEDULING", "CANCELLED_PATIENT",
                                                     "NEEDS_RESCHEDULING"]
        records[0].updated_at += timedelta(days=1)
    assert web_app.overview_payload(MONDAY)["needsAttention"] == 2
    assert len(web_app.operations_payload(MONDAY)["needsRescheduling"]) == 2


def test_clear_all_rechecks_list_and_keeps_appointments(flow, monkeypatch):
    from contextvars import ContextVar

    import pytest

    from database.models import AuditLog

    context = {"sessions": flow.sessions, "admin_user": "test_manager"}
    monkeypatch.setattr(web_app, "WORKSPACE_CONTEXT", ContextVar("workspace", default=context))
    child, doctor, therapy, centre = plans(flow)[0]
    with flow.sessions.begin() as session:
        req = session.scalar(select(TreatmentRequirement.id).where(TreatmentRequirement.patient_id == child))
        for slot, status in enumerate((AppointmentStatus.NEEDS_RESCHEDULING, AppointmentStatus.CANCELLED_PATIENT,
                                      AppointmentStatus.CONFIRMED)):
            session.add(Appointment(patient_id=child, therapist_id=doctor, department_id=therapy,
                                    location_id=centre, treatment_requirement_id=req,
                                    date=MONDAY - timedelta(days=slot * 60), slot_index=slot, status=status))
    original = web_app.operations_payload(MONDAY)
    assert len(original["needsRescheduling"]) == 2
    with flow.sessions.begin() as session:
        session.scalar(select(Appointment).where(Appointment.slot_index == 0)).slot_index = 3
    with pytest.raises(web_app.ApiError) as conflict:
        web_app.clear_rescheduling(original["reschedulingVersion"])
    assert conflict.value.status == 409
    assert web_app.overview_payload(MONDAY)["needsAttention"] == 2
    current = web_app.operations_payload(MONDAY)
    assert web_app.clear_rescheduling(current["reschedulingVersion"]) == {"cleared": 2}
    assert web_app.operations_payload(MONDAY)["needsRescheduling"] == []
    assert web_app.overview_payload(MONDAY)["needsAttention"] == 0
    with flow.sessions.begin() as session:
        logs = list(session.scalars(select(AuditLog).where(AuditLog.action == "rescheduling_archived")))
        assert [log.user for log in logs] == ["test_manager", "test_manager"]
        rows = list(session.scalars(select(Appointment).order_by(Appointment.slot_index)))
        assert [a.status.value for a in rows] == ["CANCELLED_PATIENT", "CONFIRMED", "NEEDS_RESCHEDULING"]
        rows[0].updated_at += timedelta(days=1)
    assert [row["id"] for row in web_app.operations_payload(MONDAY)["needsRescheduling"]] == [current["needsRescheduling"][0]["id"]]
