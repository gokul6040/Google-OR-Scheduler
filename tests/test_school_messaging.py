"""School children's WhatsApp switch (23 Nov 2026): names with "(S)" or "School"."""

import copy
from datetime import date
import json

import pytest
from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, AuditLog, Patient
from flow_test.service import FlowTest
from flow_test.zoho_export import export_rows
from services.school_messaging import is_school_name, school_messaging_on, set_school_messaging
from tests.test_flow_test import http_call

MONDAY = date(2026, 10, 19)


@pytest.fixture
def school_flow(tmp_path, legacy_flow_scenario):
    scenario = copy.deepcopy(legacy_flow_scenario)
    scenario["patients"][0]["name"] = "Fictional Child A (S)"  # TEST-A is a school child.
    app = FlowTest(f"sqlite:///{(tmp_path / 'school.sqlite').as_posix()}", scenario=scenario)
    yield app
    app.engine.dispose()


@pytest.mark.parametrize("name,expected", [
    ("Fictional Child (S)", True), ("Fictional Child (s)", True), ("Fictional Child ( S )", True),
    ("Fictional Child School", True), ("FICTIONAL CHILD SCHOOL", True), ("School Fictional Child", True),
    ("Fictional Schoolar", False), ("Fictional Child S", False), ("Fictional Child", False), ("", False), (None, False),
])
def test_school_names_are_matched_by_s_in_brackets_or_the_word_school(name, expected):
    assert is_school_name(name) is expected


def test_switch_starts_off_and_records_who_changed_it(school_flow):
    with school_flow.sessions.begin() as session:
        assert not school_messaging_on(session)
        assert set_school_messaging(session, True, "staff@example.test") == {"on": True, "children": 1}
        assert set_school_messaging(session, True, "staff@example.test")["on"] is True  # No second audit row.
        assert set_school_messaging(session, False, "staff@example.test") == {"on": False, "children": 1}
        with pytest.raises(ValueError):
            set_school_messaging(session, "yes", "staff@example.test")
    with school_flow.sessions() as session:
        audits = [(a.action, a.user) for a in session.scalars(select(AuditLog).where(AuditLog.entity == "whatsapp:school").order_by(AuditLog.id))]
    assert audits == [("school_messaging_on", "staff@example.test"), ("school_messaging_off", "staff@example.test")]


def test_school_child_gets_no_message_and_goes_to_zoho_as_scheduled_while_off(school_flow):
    school_flow.generate(MONDAY)
    assert school_flow.publish(MONDAY) == 2  # TEST-A is skipped; the other children still get offers.
    school_flow.drain()
    state = school_flow.state(MONDAY)
    assert "TEST-A" not in {offer["patient"] for offer in state["offers"]}
    statuses = {(a["patient"], a["status"]) for a in state["appointments"]}
    assert {status for patient, status in statuses if patient == "TEST-A"} == {"CONFIRMED"}
    assert all(status == "PENDING_CONFIRMATION" for patient, status in statuses if patient != "TEST-A")
    assert state["school_messaging"] == {"on": False, "children": 1}
    with school_flow.sessions() as session:
        school_ids = set(session.scalars(select(Appointment.id).join(Patient).where(Patient.patient_code == "TEST-A")))
        rows, _blocked = export_rows(school_flow, session, MONDAY, "school-check")
    assert school_ids and school_ids <= {row["appointmentId"] for row in rows}


def test_school_child_gets_a_message_when_the_switch_is_on(school_flow):
    with school_flow.sessions.begin() as session:
        set_school_messaging(session, True, "staff")
    school_flow.generate(MONDAY)
    assert school_flow.publish(MONDAY) == 3
    school_flow.drain()
    state = school_flow.state(MONDAY)
    assert "TEST-A" in {offer["patient"] for offer in state["offers"]}
    assert all(a["status"] == "PENDING_CONFIRMATION" for a in state["appointments"])


def test_new_school_children_follow_the_switch_without_extra_setup(school_flow):
    with school_flow.sessions.begin() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-B"))
        patient.name = "Fictional Child B School"  # Arrives (or is renamed) after the switch was set.
    school_flow.generate(MONDAY)
    assert school_flow.publish(MONDAY) == 1
    with school_flow.sessions() as session:
        skipped = {p.patient_code for p in session.scalars(select(Patient).join(Appointment).where(
            Appointment.status == AppointmentStatus.CONFIRMED))}
    assert skipped == {"TEST-A", "TEST-B"}


def test_staff_switch_route_requires_the_admin_key_and_returns_the_state(school_flow):
    body = json.dumps({"on": True}).encode()
    assert http_call(school_flow, "/api/school-messaging", body=body)[0] == 401
    headers = {"Authorization": "Bearer test-admin-token", "Content-Type": "application/json"}
    status, content = http_call(school_flow, "/api/school-messaging", body=body, headers=headers)
    assert status == 200 and json.loads(content) == {"on": True, "children": 1}
    status, _ = http_call(school_flow, "/api/school-messaging", body=json.dumps({"on": "maybe"}).encode(), headers=headers)
    assert status == 400
