"""School-going clinicians are left out of planning (decided 24 Nov 2026)."""

from datetime import date, timedelta
import json

import pytest
from sqlalchemy import select

from database.models import Appointment, AuditLog, Patient, Therapist, TreatmentRequirement
from database.repository import load_scheduling_problem
from scheduling.cp_sat_scheduler import generate_weekly_schedule
from services.school_going_doctors import school_going_ids, set_school_going
from tests.test_flow_test_mount import mounted, request  # noqa: F401

MONDAY = date(2026, 10, 19)


def therapist_id(flow, code):
    with flow.sessions() as session:
        return session.scalar(select(Therapist.id).where(Therapist.therapist_code == code))


def mark(flow, code, on=True):
    with flow.sessions.begin() as session:
        set_school_going(session, therapist_id(flow, code), on, "staff@example.test")


def visits(flow, day):
    """(child, clinician) for every saved visit on that day."""
    with flow.sessions() as session:
        return [(p, t) for p, t in session.execute(
            select(Patient.patient_code, Therapist.therapist_code)
            .select_from(Appointment)
            .join(Patient, Patient.id == Appointment.patient_id)
            .join(Therapist, Therapist.id == Appointment.therapist_id)
            .where(Appointment.date == day))]


def test_setting_starts_empty_is_audited_and_validates(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    with mounted.sessions.begin() as session:
        assert school_going_ids(session) == frozenset()
        assert set_school_going(session, ravi, True, "staff@example.test") == {"id": ravi, "schoolGoing": True}
        set_school_going(session, ravi, True, "staff@example.test")  # No second audit row.
        assert school_going_ids(session) == {ravi}
        set_school_going(session, ravi, False, "staff@example.test")
        assert school_going_ids(session) == frozenset()
        with pytest.raises(ValueError):
            set_school_going(session, ravi, "yes", "staff@example.test")
        with pytest.raises(LookupError):
            set_school_going(session, 999999, True, "staff@example.test")
    with mounted.sessions() as session:
        audits = [(a.action, a.entity, a.user) for a in session.scalars(
            select(AuditLog).where(AuditLog.entity == f"therapist:{ravi}").order_by(AuditLog.id))]
    assert audits == [("therapist_school_going_on", f"therapist:{ravi}", "staff@example.test"),
                      ("therapist_school_going_off", f"therapist:{ravi}", "staff@example.test")]


def test_database_without_workflow_settings_has_no_school_going_clinicians(db_session):
    """The legacy demo database has no workflow settings table; planning still loads."""
    assert school_going_ids(db_session) == frozenset()
    problem = load_scheduling_problem(db_session, MONDAY)
    assert problem.requirements == []


def test_planner_skips_only_the_school_going_doctors_therapy(mounted):  # noqa: F811
    mark(mounted, "TEST-RAVI")
    mounted.generate(MONDAY)
    saved = visits(mounted, MONDAY)
    assert saved, "the other therapies must still be planned"
    assert all(doctor != "TEST-RAVI" for _, doctor in saved)
    # TEST-A has Speech (Anu) and OT (Ravi): Speech is still planned on its own.
    assert ("TEST-A", "TEST-ANU") in saved
    # TEST-C has only OT with Ravi, so gets nothing.
    assert all(child != "TEST-C" for child, _ in saved)


def test_without_the_tick_the_same_day_plans_the_doctor(mounted):  # noqa: F811
    mark(mounted, "TEST-RAVI")
    mark(mounted, "TEST-RAVI", on=False)  # Unticked again: planned as normal.
    mounted.generate(MONDAY)
    assert any(doctor == "TEST-RAVI" for _, doctor in visits(mounted, MONDAY))


def test_visits_already_saved_stay_when_a_doctor_is_ticked(mounted):  # noqa: F811
    mounted.generate(MONDAY)
    before = [v for v in visits(mounted, MONDAY) if v[1] == "TEST-RAVI"]
    assert before
    mark(mounted, "TEST-RAVI")
    tuesday = MONDAY + timedelta(days=1)
    mounted.generate(tuesday)
    assert [v for v in visits(mounted, MONDAY) if v[1] == "TEST-RAVI"] == before
    assert all(doctor != "TEST-RAVI" for _, doctor in visits(mounted, tuesday))


def test_problem_demand_is_zero_only_for_the_school_going_therapy(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    mark(mounted, "TEST-RAVI")
    with mounted.sessions() as session:
        problem = load_scheduling_problem(session, MONDAY)
        weekly = {(r.patient_id, r.therapist_id): r.sessions_per_week for r in problem.requirements}
        plans = {(r.patient_id, r.assigned_therapist_id): r.sessions_per_week
                 for r in session.scalars(select(TreatmentRequirement))}
    for key, planned in plans.items():
        assert weekly[key] == (0 if key[1] == ravi else planned)
    assert ravi in problem.active_therapists  # Saved and hand-added visits stay valid.


def test_routes_list_the_tag_and_the_plan_label(mounted):  # noqa: F811
    ravi = therapist_id(mounted, "TEST-RAVI")
    status, raw = request(f"/test/api/therapists/{ravi}/school-going", {"schoolGoing": True})
    assert status == 200 and json.loads(raw) == {"id": ravi, "schoolGoing": True}
    status, raw = request(f"/test/api/therapists/{ravi}/school-going", {"schoolGoing": "yes"})
    assert status == 400
    status, raw = request("/test/api/therapists/999999/school-going", {"schoolGoing": True})
    assert status == 404
    status, raw = request(f"/test/api/therapists?start={MONDAY.isoformat()}")
    rows = {row["code"]: row for row in json.loads(raw)["therapists"]}
    assert rows["TEST-RAVI"]["schoolGoing"] is True and rows["TEST-ANU"]["schoolGoing"] is False
    with mounted.sessions() as session:
        child = session.scalar(select(Patient.id).where(Patient.patient_code == "TEST-A"))
    status, raw = request(f"/test/api/patients/{child}/preferences")
    payload = json.loads(raw)
    plan = {item["clinician"]: item for item in payload["plan"]}
    assert plan["Test Therapist Ravi"]["schoolGoing"] is True
    assert plan["Test Therapist Anu"]["schoolGoing"] is False
    assert payload["visitsPerWeek"] == 3  # Speech 3/week; the OT 2/week is not planned here.


def test_planner_preview_lists_left_out_therapies_with_their_reason(mounted):  # noqa: F811
    import web_app

    mark(mounted, "TEST-RAVI")
    with mounted.sessions() as session:
        result = generate_weekly_schedule(load_scheduling_problem(session, MONDAY))
    token = web_app.WORKSPACE_CONTEXT.set({"sessions": mounted.sessions, "previews": {}})
    try:
        payload = web_app.serialize_preview(result, MONDAY)
    finally:
        web_app.WORKSPACE_CONTEXT.reset(token)
    assert {(i["patientCode"], i["therapist"], i["reasonLabel"]) for i in payload["schoolGoing"]} == {
        ("TEST-A", "Test Therapist Ravi", "Doctor is school-going"),
        ("TEST-C", "Test Therapist Ravi", "Doctor is school-going")}
    assert all(item["reason"] != "THERAPIST_SCHOOL_GOING" for item in payload["unmet"])


def test_adding_a_visit_by_hand_warns_and_needs_reserve_anyway(mounted):  # noqa: F811
    mounted.generate(MONDAY)
    mark(mounted, "TEST-RAVI")
    day = MONDAY + timedelta(days=1)
    with mounted.sessions() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-C"))
        plan = session.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == patient.id))
        body = {"date": day.isoformat(), "slot": 8, "therapistId": plan.assigned_therapist_id,
                "departmentId": plan.department_id, "locationId": plan.location_id, "patientId": patient.id}
    status, raw = request("/test/api/calendar/reservation-preview", body)
    assert status == 200, raw
    preview = json.loads(raw)
    assert "THERAPIST_SCHOOL_GOING" in {w["code"] for w in preview["warnings"]}
    reserve = {**body, "mode": "without_messaging", "previewToken": preview["preview_token"]}
    status, raw = request("/test/api/calendar/reserve", {**reserve, "requestId": "school-going-1",
                                                         "overrideWarnings": False})
    assert status >= 400, raw
    status, raw = request("/test/api/calendar/reserve", {**reserve, "requestId": "school-going-2",
                                                         "overrideWarnings": True})
    assert status == 200, raw
    assert ("TEST-C", "TEST-RAVI") in visits(mounted, day)
