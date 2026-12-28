"""Fictional appointments, clock and Meta transport only."""
from datetime import timedelta
import json

import pytest
from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, Department, Patient
from flow_test.models import FlowJob, FlowOffer, FlowSetting
from main_workflow import daily_plan
from services import holiday_notices, leave_notices, therapy_schedule_template
from services.absence_service import mark_therapist_absent
from tests.test_fixed_copy import MONDAY, entry, flow, plans, switch_on
from tests.test_holiday_notices import enable


def roster(flow):
    first, second = plans(flow)[:2]
    with flow.sessions.begin() as s:
        s.get(Department, first[2]).name = "Speech Therapy Session"
        s.get(Department, second[2]).name = "Occupational Therapy Session"
    entry(flow, *second, 0)
    entry(flow, *first, 1)
    entry(flow, *first, 2)
    switch_on(flow, first[3])
    return first, second


def leave(flow, row, slot=None):
    with flow.sessions() as s:
        mark_therapist_absent(s, row[1], MONDAY, "test", slot, slot)


def test_before_copy_combined_notice_and_one_remaining_confirmation(flow, monkeypatch):
    first, second = roster(flow)
    leave(flow, first, 1)
    leave(flow, second)
    daily_plan.plan_and_save(flow, MONDAY)
    enable(flow, monkeypatch, 10)
    assert leave_notices.queue_notices(flow) == 0
    sent = enable(flow, monkeypatch)
    assert flow.queue_template_reminders() == 1
    assert flow.queue_template_reminders() == 0
    flow._dispatch_batch(1, kinds=("LEAVE",))
    assert len(sent) == 1
    template = sent[0]["template"]
    assert template["name"] == "eic_scheduler_therapist_leave"
    assert template["components"] == [{"type": "body", "parameters": [
        {"type": "text", "text": "🟪 Occupational Therapy: 9:00 AM – 9:40 AM 🟪 Speech Therapy: 9:40 AM – 10:20 AM"},
        {"type": "text", "text": "🟪 ഒക്യുപേഷണൽ തെറാപ്പി: 9:00 AM – 9:40 AM 🟪 സ്പീച്ച് തെറാപ്പി: 9:40 AM – 10:20 AM"},
    ]}]
    assert leave_notices.queue_notices(flow) == 0
    with flow.sessions() as s:
        assert [a.slot_index for a in flow._offer_items(s, s.scalar(select(FlowOffer)))] == [2]


def test_after_copy_preserves_unaffected_reply_and_full_fallback(flow, monkeypatch, workflow_clock):
    first, second = roster(flow)
    workflow_clock(MONDAY - timedelta(days=1), 12)
    from flow_test import service
    monkeypatch.setattr(therapy_schedule_template, "datetime", service.datetime)
    sent = enable(flow, monkeypatch, 12)
    flow.message_mode = "template"
    flow.transport.template = "eic_daily_therapy"
    flow.transport.language = "en"
    flow.transport.parameters = ("{sessions_en}", "{sessions_ml}")
    daily_plan.plan_and_save(flow, MONDAY)
    leave(flow, first)
    with flow.sessions.begin() as s:
        offer = s.scalar(select(FlowOffer))
        assert [a.slot_index for a in flow._offer_items(s, offer)] == [0]
        job = s.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
        payload = json.loads(job.payload)
        assert flow._prepare_send(s, job, payload)
        assert payload["fields"]["session_count"] == "1"
        assert "Speech" not in payload["fields"]["sessions_en"]
    assert leave_notices.queue_notices(flow) == 1
    leave(flow, second)
    flow._dispatch_batch(1, kinds=("LEAVE",))
    assert [p["template"] for p in sent] == [{"name": "therapy_cancellation_template", "language": {"code": "en"}}]


def test_replacement_after_queue_stops_notice(flow, monkeypatch):
    first, second = roster(flow)
    daily_plan.plan_and_save(flow, MONDAY)
    leave(flow, second)
    sent = enable(flow, monkeypatch, 15)
    assert leave_notices.queue_notices(flow) == 1
    with flow.sessions.begin() as s:
        row = s.scalar(select(Appointment).where(Appointment.slot_index == 0))
        row.therapist_id, row.status = first[1], AppointmentStatus.CONFIRMED
    flow._dispatch_batch(1, kinds=("LEAVE",))
    assert not sent
    assert leave_notices.queue_notices(flow) == 0


@pytest.mark.parametrize("restriction", ["school", "unsubscribed", "off", "fixed_off", "expired"])
def test_restrictions(flow, monkeypatch, restriction):
    first, second = roster(flow)
    daily_plan.plan_and_save(flow, MONDAY)
    leave(flow, first)
    sent = enable(flow, monkeypatch)
    if restriction == "expired":
        assert leave_notices.queue_notices(flow) == 1
        tomorrow = holiday_notices._now() + timedelta(days=1)
        monkeypatch.setattr(holiday_notices, "_now", lambda: tomorrow)
        flow._dispatch_batch(1, kinds=("LEAVE",))
    elif restriction == "off":
        flow.messaging_enabled = False
    elif restriction == "fixed_off":
        monkeypatch.delenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED")
    elif restriction == "school":
        with flow.sessions.begin() as s:
            s.get(Patient, first[0]).name = "Test (S)"
    else:
        with flow.sessions.begin() as s:
            s.merge(FlowSetting(key=flow.UNSUBSCRIBED_KEY, value=json.dumps({"919999990001": {}})))
    assert leave_notices.queue_notices(flow) == 0
    assert not sent

def test_yes_on_prior_offer_only_confirms_remaining_slots(flow, workflow_clock):
    workflow_clock(MONDAY - timedelta(days=1), 12)
    first, second = roster(flow)
    daily_plan.plan_and_save(flow, MONDAY)
    flow.send = lambda *_: "simulated"
    flow.drain()
    with flow.sessions() as s:
        token = s.scalar(select(FlowOffer.token))
    leave(flow, second)
    flow.simulate(token, "YES")
    flow.drain()
    with flow.sessions() as s:
        assert list(s.scalars(select(Appointment.status).order_by(Appointment.slot_index))) == [
            AppointmentStatus.NEEDS_RESCHEDULING, AppointmentStatus.CONFIRMED, AppointmentStatus.CONFIRMED]


def test_second_late_leave_only_announces_new_loss(flow, monkeypatch):
    first, second = roster(flow)
    daily_plan.plan_and_save(flow, MONDAY)
    leave(flow, second)
    sent = enable(flow, monkeypatch, 13)
    assert leave_notices.queue_notices(flow) == 1
    flow._dispatch_batch(1, kinds=("LEAVE",))
    assert len(sent) == 1
    leave(flow, first, 1)
    assert leave_notices.queue_notices(flow) == 1
    with flow.sessions.begin() as s:
        job = s.scalar(select(FlowJob).where(FlowJob.kind == "LEAVE", FlowJob.status == "QUEUED"))
        payload = json.loads(job.payload)
        assert leave_notices.prepare_notice(flow, s, job, payload)
        assert payload["parameters"][0] == "🟪 Speech Therapy: 9:40 AM – 10:20 AM"
