"""School children's "Add in schedule" tick (decided 24 Nov 2026)."""

from datetime import date, timedelta
import json

import pytest
from sqlalchemy import select

from database.models import Appointment, AuditLog, Patient, TreatmentRequirement
from database.repository import load_scheduling_problem
from scheduling.cp_sat_scheduler import generate_weekly_schedule
from services.school_children_schedule import not_in_schedule_ids, schedule_state, set_in_schedule
from tests.test_flow_test_mount import mounted, request  # noqa: F401

MONDAY = date(2026, 10, 19)


def patient_id(flow, code):
    with flow.sessions() as session:
        return session.scalar(select(Patient.id).where(Patient.patient_code == code))


def rename(flow, code, name):
    with flow.sessions.begin() as session:
        session.scalar(select(Patient).where(Patient.patient_code == code)).name = name


def tick(flow, code, on):
    with flow.sessions.begin() as session:
        set_in_schedule(session, patient_id(flow, code), on, "staff@example.test")


def children_on(flow, day):
    with flow.sessions() as session:
        return set(session.scalars(select(Patient.patient_code).join(Appointment).where(Appointment.date == day)))


@pytest.fixture
def school(mounted):  # noqa: F811
    """TEST-B is a school child ("(S)"); everyone else is not."""
    rename(mounted, "TEST-B", "Fictional Child B (S)")
    return mounted


def test_school_children_start_ticked_and_changes_are_audited(school):
    child = patient_id(school, "TEST-B")
    with school.sessions.begin() as session:
        patient = session.get(Patient, child)
        assert schedule_state(session, patient) == {"isSchool": True, "inSchedule": True}
        assert not_in_schedule_ids(session) == frozenset()
        assert set_in_schedule(session, child, False, "staff@example.test")["inSchedule"] is False
        set_in_schedule(session, child, False, "staff@example.test")  # No second audit row.
        assert not_in_schedule_ids(session) == {child}
        assert schedule_state(session, patient) == {"isSchool": True, "inSchedule": False}
        set_in_schedule(session, child, True, "staff@example.test")
        assert not_in_schedule_ids(session) == frozenset()
        with pytest.raises(ValueError):
            set_in_schedule(session, child, "no", "staff@example.test")
        with pytest.raises(ValueError):  # Only "(S)"/"School" children have the tick.
            set_in_schedule(session, patient_id(school, "TEST-A"), False, "staff@example.test")
        with pytest.raises(LookupError):
            set_in_schedule(session, 999999, False, "staff@example.test")
    with school.sessions() as session:
        audits = [(a.action, a.user) for a in session.scalars(
            select(AuditLog).where(AuditLog.entity == f"patient:{child}").order_by(AuditLog.id))]
    assert audits == [("school_child_schedule_off", "staff@example.test"),
                      ("school_child_schedule_on", "staff@example.test")]


def test_database_without_workflow_settings_has_no_unticked_children(db_session):
    assert not_in_schedule_ids(db_session) == frozenset()


def test_ticked_school_child_is_planned_as_normal(school):
    school.generate(MONDAY)
    assert "TEST-B" in children_on(school, MONDAY)


def test_unticked_school_child_is_left_out_and_others_are_planned(school):
    tick(school, "TEST-B", False)
    school.generate(MONDAY)
    planned = children_on(school, MONDAY)
    assert "TEST-B" not in planned
    assert {"TEST-A", "TEST-C"} <= planned
    with school.sessions() as session:
        problem = load_scheduling_problem(session, MONDAY)
        child = patient_id(school, "TEST-B")
        assert {r.sessions_per_week for r in problem.requirements if r.patient_id == child} == {0}
        assert all(r.sessions_per_week > 0 for r in problem.requirements if r.patient_id != child)


def test_new_school_child_from_a_sync_starts_ticked(school):
    rename(school, "TEST-C", "Fictional Child C School")  # Arrives (or is renamed) later.
    with school.sessions() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-C"))
        assert schedule_state(session, patient) == {"isSchool": True, "inSchedule": True}
    school.generate(MONDAY)
    assert "TEST-C" in children_on(school, MONDAY)


def test_untick_stops_applying_if_the_name_is_no_longer_a_school_name(school):
    tick(school, "TEST-B", False)
    rename(school, "TEST-B", "Fictional Child B")
    with school.sessions() as session:
        assert not_in_schedule_ids(session) == frozenset()
    school.generate(MONDAY)
    assert "TEST-B" in children_on(school, MONDAY)


def test_visits_already_booked_stay_when_a_child_is_unticked(school):
    school.generate(MONDAY)
    with school.sessions() as session:
        before = sorted(session.scalars(select(Appointment.id).join(Patient).where(
            Patient.patient_code == "TEST-B", Appointment.date == MONDAY)))
    assert before
    tick(school, "TEST-B", False)
    tuesday = MONDAY + timedelta(days=1)
    school.generate(tuesday)
    with school.sessions() as session:
        after = sorted(session.scalars(select(Appointment.id).join(Patient).where(
            Patient.patient_code == "TEST-B", Appointment.date == MONDAY)))
    assert after == before
    assert "TEST-B" not in children_on(school, tuesday)


def test_routes_and_the_childs_plan_show_not_in_schedule(school):
    child = patient_id(school, "TEST-B")
    payload = json.loads(request(f"/test/api/patients/{child}/preferences")[1])
    assert payload["school"] == {"isSchool": True, "inSchedule": True}
    assert payload["visitsPerWeek"] > 0
    status, raw = request(f"/test/api/patients/{child}/schedule", {"inSchedule": False})
    assert status == 200 and json.loads(raw) == {"id": child, "isSchool": True, "inSchedule": False}
    payload = json.loads(request(f"/test/api/patients/{child}/preferences")[1])
    assert payload["school"] == {"isSchool": True, "inSchedule": False} and payload["visitsPerWeek"] == 0
    assert request(f"/test/api/patients/{child}/schedule", {"inSchedule": "no"})[0] == 400
    assert request(f"/test/api/patients/{patient_id(school, 'TEST-A')}/schedule", {"inSchedule": False})[0] == 400
    assert request("/test/api/patients/999999/schedule", {"inSchedule": False})[0] == 404
    other = json.loads(request(f"/test/api/patients/{patient_id(school, 'TEST-A')}/preferences")[1])
    assert other["school"] == {"isSchool": False, "inSchedule": True}


def test_planner_preview_lists_the_unticked_child_with_its_reason(school):
    import web_app

    tick(school, "TEST-B", False)
    with school.sessions() as session:
        result = generate_weekly_schedule(load_scheduling_problem(session, MONDAY))
    token = web_app.WORKSPACE_CONTEXT.set({"sessions": school.sessions, "previews": {}})
    try:
        payload = web_app.serialize_preview(result, MONDAY)
    finally:
        web_app.WORKSPACE_CONTEXT.reset(token)
    left_out = {(i["patientCode"], i["reasonLabel"]) for i in payload["schoolGoing"]}
    assert left_out == {("TEST-B", "School child not in schedule")}
    assert all(item.get("patientCode") != "TEST-B" for item in payload["unmet"])


def test_adding_an_unticked_child_by_hand_warns_and_needs_reserve_anyway(school):
    school.generate(MONDAY)
    tick(school, "TEST-B", False)
    day = MONDAY + timedelta(days=1)
    with school.sessions() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-B"))
        plan = session.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == patient.id))
        body = {"date": day.isoformat(), "slot": 8, "therapistId": plan.assigned_therapist_id,
                "departmentId": plan.department_id, "locationId": plan.location_id, "patientId": patient.id}
    status, raw = request("/test/api/calendar/reservation-preview", body)
    assert status == 200, raw
    preview = json.loads(raw)
    warning = {w["code"]: w["message"] for w in preview["warnings"]}
    assert warning["SCHOOL_CHILD_NOT_IN_SCHEDULE"] == (
        'This school child is not in the schedule ("Add in schedule" is unticked). Add anyway?')
    reserve = {**body, "mode": "without_messaging", "previewToken": preview["preview_token"]}
    status, raw = request("/test/api/calendar/reserve", {**reserve, "requestId": "school-child-1",
                                                         "overrideWarnings": False})
    assert status >= 400, raw
    status, raw = request("/test/api/calendar/reserve", {**reserve, "requestId": "school-child-2",
                                                         "overrideWarnings": True})
    assert status == 200, raw
    assert "TEST-B" in children_on(school, day)
