"""Clinicians are booked only on their working days (decided 24 Nov 2026)."""

from datetime import date, timedelta
import json

import pytest
from sqlalchemy import select

from database.models import Appointment, AuditLog, Patient, Therapist, TreatmentRequirement
from database.repository import load_scheduling_problem
from services.therapist_work_days import set_work_days, work_days_map
from tests.test_flow_test_mount import mounted, request  # noqa: F401

MONDAY = date(2026, 10, 19)
TUESDAY, WEDNESDAY = MONDAY + timedelta(days=1), MONDAY + timedelta(days=2)


def therapist_id(flow, code):
    with flow.sessions() as session:
        return session.scalar(select(Therapist.id).where(Therapist.therapist_code == code))


def set_days(flow, code, days):
    with flow.sessions.begin() as session:
        return set_work_days(session, therapist_id(flow, code), days, "staff@example.test")


def doctors_on(flow, day):
    with flow.sessions() as session:
        return [code for code in session.scalars(
            select(Therapist.therapist_code).select_from(Appointment)
            .join(Therapist, Therapist.id == Appointment.therapist_id).where(Appointment.date == day))]


def test_everyone_works_monday_to_saturday_until_days_are_unticked(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    with mounted.sessions.begin() as session:
        assert work_days_map(session) == {}
        assert set_work_days(session, ravi, [5, 0, 2], "staff@example.test") == {"id": ravi, "workDays": [0, 2, 5]}
        assert work_days_map(session) == {ravi: frozenset({0, 2, 5})}
        set_work_days(session, ravi, [0, 2, 5], "staff@example.test")  # No second audit row.
        set_work_days(session, ravi, [0, 1, 2, 3, 4, 5], "staff@example.test")  # Full week again.
        assert work_days_map(session) == {}
        for bad in ([], [6], ["1"], None, [0, 9]):
            with pytest.raises(ValueError):
                set_work_days(session, ravi, bad, "staff@example.test")
        with pytest.raises(LookupError):
            set_work_days(session, 999999, [0], "staff@example.test")
    with mounted.sessions() as session:
        audits = [a.action for a in session.scalars(select(AuditLog).where(
            AuditLog.entity == f"therapist:{ravi}").order_by(AuditLog.id))]
    assert audits == ["therapist_work_days_changed", "therapist_work_days_changed"]


def test_planner_never_books_a_doctor_on_an_unticked_day(mounted):  # noqa: F811
    set_days(mounted, "TEST-RAVI", [0, 2, 5])  # Mon, Wed, Sat
    mounted.generate(TUESDAY)
    on_tuesday = doctors_on(mounted, TUESDAY)
    assert on_tuesday and "TEST-RAVI" not in on_tuesday  # Others still planned.
    mounted.generate(WEDNESDAY)
    assert "TEST-RAVI" in doctors_on(mounted, WEDNESDAY)


def test_availability_only_lists_the_working_weekdays(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    anu = therapist_id(mounted, "TEST-ANU")
    set_days(mounted, "TEST-RAVI", [0, 2, 5])
    with mounted.sessions() as session:
        problem = load_scheduling_problem(session, MONDAY)
    assert {day for t, day, _ in problem.therapist_availability if t == ravi} == {0, 2, 5}
    assert {day for t, day, _ in problem.therapist_availability if t == anu} == {0, 1, 2, 3, 4, 5}


def test_visits_already_saved_on_a_new_day_off_stay_and_planning_continues(mounted):  # noqa: F811
    mounted.generate(TUESDAY)
    before = [code for code in doctors_on(mounted, TUESDAY) if code == "TEST-RAVI"]
    assert before
    set_days(mounted, "TEST-RAVI", [0, 2, 5])
    result = mounted.generate(WEDNESDAY)  # The kept Tuesday visit must not block the week.
    assert result["added"] > 0
    assert [code for code in doctors_on(mounted, TUESDAY) if code == "TEST-RAVI"] == before


def test_routes_save_days_and_list_them(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    status, raw = request(f"/test/api/therapists/{ravi}/work-days", {"days": [0, 2, 5]})
    assert status == 200 and json.loads(raw) == {"id": ravi, "workDays": [0, 2, 5]}
    assert request(f"/test/api/therapists/{ravi}/work-days", {"days": []})[0] == 400
    assert request(f"/test/api/therapists/{ravi}/work-days", {"days": [6]})[0] == 400
    assert request("/test/api/therapists/999999/work-days", {"days": [0]})[0] == 404
    status, raw = request(f"/test/api/therapists?start={MONDAY.isoformat()}")
    rows = {row["code"]: row for row in json.loads(raw)["therapists"]}
    assert rows["TEST-RAVI"]["workDays"] == [0, 2, 5]
    assert rows["TEST-ANU"]["workDays"] == [0, 1, 2, 3, 4, 5]


def test_adding_a_visit_by_hand_on_a_day_off_warns_and_needs_reserve_anyway(mounted):  # noqa: F811
    mounted.generate(MONDAY)
    set_days(mounted, "TEST-RAVI", [0, 2, 5])
    with mounted.sessions() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-C"))
        plan = session.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == patient.id))
        body = {"date": TUESDAY.isoformat(), "slot": 8, "therapistId": plan.assigned_therapist_id,
                "departmentId": plan.department_id, "locationId": plan.location_id, "patientId": patient.id}
    status, raw = request("/test/api/calendar/reservation-preview", body)
    assert status == 200, raw
    preview = json.loads(raw)
    warning = next(w for w in preview["warnings"] if w["code"] == "THERAPIST_DAY_OFF")
    assert "Tuesday" in warning["message"]
    reserve = {**body, "mode": "without_messaging", "previewToken": preview["preview_token"]}
    assert request("/test/api/calendar/reserve", {**reserve, "requestId": "day-off-1",
                                                  "overrideWarnings": False})[0] >= 400
    status, raw = request("/test/api/calendar/reserve", {**reserve, "requestId": "day-off-2",
                                                         "overrideWarnings": True})
    assert status == 200, raw
    assert "TEST-RAVI" in doctors_on(mounted, TUESDAY)
    # A working day gives no day-off warning.
    status, raw = request("/test/api/calendar/reservation-preview", {**body, "date": WEDNESDAY.isoformat()})
    assert "THERAPIST_DAY_OFF" not in {w["code"] for w in json.loads(raw)["warnings"]}
