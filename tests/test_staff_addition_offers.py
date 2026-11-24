"""Staff additions before the 11:00 send get the WhatsApp offer automatically (24 Nov 2026)."""

from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, Patient, TreatmentRequirement
from flow_test.models import FlowOffer
from services import therapy_schedule_template as template
from tests.test_flow_test_mount import mounted, replacement_offer_request, request  # noqa: F401

TARGET = date(2026, 10, 19)  # The visit day; the 11:00 send is on 18 October.
IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def clock(monkeypatch, mounted):  # noqa: F811
    """Make TARGET "tomorrow" and freeze the clock on the day before."""
    monkeypatch.setattr(mounted, "next_offer_date", lambda: TARGET)

    def at(hour, minute=0):
        instant = datetime(2026, 10, 18, hour, minute, tzinfo=IST)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        monkeypatch.setattr(template, "datetime", Clock)
    return at


def offers_for(flow, patient_code):
    with flow.sessions() as session:
        return list(session.scalars(select(FlowOffer).where(FlowOffer.patient_code == patient_code,
                                                            FlowOffer.visit_date == TARGET)))


def replacement_without_messaging(flow):
    target, path, body = replacement_offer_request(flow)
    assert target == TARGET
    return path, {**body, "mode": "without_messaging", "requestId": "auto-offer-1"}


def empty_slot_body(flow, mode):
    """A free 15:30 session with child D's own doctor, therapy and branch on TARGET."""
    with flow.sessions() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-D"))
        plan = session.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == patient.id))
        body = {"date": TARGET.isoformat(), "slot": 8, "therapistId": plan.assigned_therapist_id,
                "departmentId": plan.department_id, "locationId": plan.location_id, "patientId": patient.id}
    status, raw = request("/test/api/calendar/reservation-preview", body)
    assert status == 200, raw
    preview = json.loads(raw)
    return {**body, "mode": mode, "previewToken": preview["preview_token"], "requestId": f"empty-{mode}",
            "overrideWarnings": bool(preview["warnings"])}, preview


def test_replacement_added_before_eleven_gets_the_offer_without_the_send_button(mounted, clock):  # noqa: F811
    clock(10)
    path, body = replacement_without_messaging(mounted)
    preview = json.loads(request(path.replace("/reserve", "/reservation-preview"),
                                 {"patientId": body["patientId"], "wholeVisit": True})[1])
    assert preview["autoOffer"] is True  # The drawer shows "Add & send WhatsApp at 11 AM".
    before = len(offers_for(mounted, "TEST-D"))
    status, raw = request(path, body)
    assert status == 200, raw
    result = json.loads(raw)
    assert result["autoOffer"] is True and result["offer_token"]
    assert result["status"] == "PENDING_CONFIRMATION"  # Waits for the parent like everyone else.
    assert len(offers_for(mounted, "TEST-D")) == before + 1
    assert request(path, body) == (status, raw)  # A retry never creates a second offer.


def test_replacement_added_after_eleven_keeps_the_staff_choice(mounted, clock):  # noqa: F811
    clock(11, 30)
    path, body = replacement_without_messaging(mounted)
    status, raw = request(path, body)
    assert status == 200, raw
    result = json.loads(raw)
    assert "offer_token" not in result and not offers_for(mounted, "TEST-D")
    with mounted.sessions() as session:
        assert session.get(Appointment, result["appointment_ids"][0]).status == AppointmentStatus.CONFIRMED


def test_empty_slot_booking_before_eleven_gets_the_offer(mounted, clock):  # noqa: F811
    mounted.generate(TARGET)
    clock(9)
    body, preview = empty_slot_body(mounted, "without_messaging")
    assert preview["autoOffer"] is True
    status, raw = request("/test/api/calendar/reserve", body)
    assert status == 200, raw
    result = json.loads(raw)
    assert result["offer_token"] and result["status"] == "PENDING_CONFIRMATION"


def test_send_offer_button_now_works_for_empty_slots_after_eleven(mounted, clock):  # noqa: F811
    mounted.generate(TARGET)
    clock(15)
    body, preview = empty_slot_body(mounted, "with_messaging")
    assert preview["autoOffer"] is False
    status, raw = request("/test/api/calendar/reserve", body)
    assert status == 200, raw
    result = json.loads(raw)
    assert result["offer_token"] and result["status"] == "PENDING_CONFIRMATION"
    assert len(offers_for(mounted, "TEST-D")) == 1


def test_child_without_a_phone_is_confirmed_and_staff_are_told_to_call(mounted, clock, monkeypatch):  # noqa: F811
    clock(10)
    path, body = replacement_without_messaging(mounted)

    def no_phone(*_args, **_kwargs):
        raise ValueError("Add a verified parent phone number for TEST-D before publishing this visit")

    monkeypatch.setattr(mounted, "_publish", no_phone)
    status, raw = request(path, body)
    assert status == 200, raw
    result = json.loads(raw)
    assert result["offer_token"] is None and result["status"] == "CONFIRMED"
    assert "Call the parent" in result["message_note"]


def test_school_child_added_before_eleven_follows_the_school_switch(mounted, clock):  # noqa: F811
    clock(10)
    path, body = replacement_without_messaging(mounted)
    with mounted.sessions.begin() as session:
        session.scalar(select(Patient).where(Patient.patient_code == "TEST-D")).name = "Fictional Child D (S)"
    status, raw = request(path, body)
    assert status == 200, raw
    result = json.loads(raw)
    assert result["offer_token"] is None and result["status"] == "CONFIRMED"
    assert "School child" in result["message_note"]
