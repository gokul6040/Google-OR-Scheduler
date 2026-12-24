"""Isolated worker tests with a fictional clock, roster and Meta endpoint."""

from datetime import datetime, timedelta
import json
from types import SimpleNamespace

from sqlalchemy import delete, select

from database.models import Appointment, AppointmentStatus, FixedScheduleEntry, Location, Patient
from flow_test.models import FlowInbox, FlowJob, FlowSetting
from flow_test.service import TestTransport as Transport
from main_workflow import daily_plan
from services import holiday_notices as notices, holidays, whatsapp_service
from services.therapy_schedule_template import DAILY_PROFILE, IST
from tests.test_fixed_copy import MONDAY, entry, flow, holiday, plans, switch_on


def enable(flow, monkeypatch, hour=11):
    monkeypatch.setenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED", "true")
    now = datetime(2026, 10, 18, hour, tzinfo=IST)
    monkeypatch.setattr(notices, "_now", lambda: now)
    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return now.replace(tzinfo=None) - timedelta(hours=5, minutes=30)

    monkeypatch.setattr("flow_test.reliability.datetime", Clock)
    flow.is_test, flow.live = False, True
    with flow.sessions() as session:
        flow.recipients = {p.patient_code: "919999990001" for p in session.scalars(select(Patient))}
    transport = Transport(False, flow.recipients)
    transport.live, transport.mode, transport.profile, transport.timed_schedule = True, "template", DAILY_PROFILE, True
    transport.sender = SimpleNamespace(phone_number_id="fictional")
    flow.transport, flow.send = transport, transport.send
    flow.dispatch_control = SimpleNamespace(reserve_with_reason=lambda *a, **kw: ("test", None),
                                            outcome=lambda *a: None)
    sent = []

    def capture(settings, payload):
        sent.append(payload)
        return {"messages": [{"id": "mock-id"}]}

    monkeypatch.setattr(whatsapp_service, "_send_message", capture)
    return sent


def remove(flow):
    with flow.sessions.begin() as s:
        holidays.remove_holiday(s, holidays.holidays_on(s, MONDAY)[0].id, actor="test", flow=flow)


def test_no_copy_needed_and_one_static_template_per_number(flow, monkeypatch):
    first = plans(flow)[0]
    second = next(row for row in plans(flow) if row[0] != first[0] and row[3] == first[3])
    entry(flow, *first, 1)
    entry(flow, *first, 2)
    entry(flow, *second, 3)
    switch_on(flow, first[3])
    holiday(flow)
    enable(flow, monkeypatch, 10)
    assert notices.queue_notices(flow) == 0
    sent = enable(flow, monkeypatch)
    assert flow.queue_template_reminders() == 1
    assert notices.queue_notices(flow) == 0
    flow._dispatch_batch(2, kinds=("HOLIDAY",))
    assert sent == [{"messaging_product": "whatsapp", "type": "template", "to": "919999990001",
                     "template": {"name": "therapy_cancellation_template", "language": {"code": "en"}}}]
    assert notices.queue_notices(flow) == 0
    remove(flow)
    with flow.sessions() as s:
        warning = s.scalar(select(FlowInbox).where(FlowInbox.reason == "Holiday removed after notice"))
        assert warning.patient_code == s.get(Patient, first[0]).patient_code or warning.patient_code == s.get(Patient, second[0]).patient_code
        assert not s.scalar(select(Appointment))


def test_late_holiday_includes_confirmed_one_off_and_stops_offer(flow, monkeypatch):
    row = plans(flow)[0]
    entry(flow, *row, 1)
    switch_on(flow, row[3])
    daily_plan.plan_and_save(flow, MONDAY)
    with flow.sessions.begin() as s:
        s.execute(delete(FixedScheduleEntry))
        visit = s.scalar(select(Appointment))
        visit.status = AppointmentStatus.CONFIRMED
        s.flush()
        body = {"date": MONDAY.isoformat(), "name": "Closure", "locationId": row[3]}
        opts = dict(actor="staff", today=MONDAY - timedelta(days=1), flow=flow)
        preview = holidays.add_holiday(s, body, **opts)
        holidays.add_holiday(s, dict(body, confirmCancellation=preview["key"]), **opts)
        assert s.scalar(select(FlowJob.status).where(FlowJob.kind == "OFFER")) == "OBSOLETE"
    sent = enable(flow, monkeypatch, 16)
    assert notices.queue_notices(flow) == 1
    flow._dispatch_batch(1)
    assert len(sent) == 1
    with flow.sessions.begin() as s:
        job = s.scalar(select(FlowJob).where(FlowJob.kind == "HOLIDAY"))
        flow._delivery_failure(s, job, {"errors": [{"code": 123}]})
        s.flush()
        warning = s.scalar(select(FlowInbox).where(FlowInbox.event_key == f"delivery:{job.event_key}"))
        assert warning.patient_code == s.get(Patient, row[0]).patient_code
    assert notices.queue_notices(flow) == 0


def test_off_opt_out_removal_and_expiry(flow, monkeypatch):
    row = plans(flow)[0]
    entry(flow, *row, 1)
    switch_on(flow, row[3])
    holiday(flow, row[3])
    sent = enable(flow, monkeypatch)
    flow.messaging_enabled = False
    assert notices.queue_notices(flow) == 0
    flow.messaging_enabled = True
    monkeypatch.delenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED")
    assert notices.queue_notices(flow) == 0
    monkeypatch.setenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED", "true")
    with flow.sessions.begin() as s:
        s.merge(FlowSetting(key=flow.UNSUBSCRIBED_KEY, value=json.dumps({"919999990001": {}})))
    assert notices.queue_notices(flow) == 0
    with flow.sessions.begin() as s:
        s.delete(s.get(FlowSetting, flow.UNSUBSCRIBED_KEY))
    assert notices.queue_notices(flow) == 1
    remove(flow)
    assert flow._dispatch_batch(1) == 0
    holiday(flow)
    assert notices.queue_notices(flow) == 1
    monkeypatch.setattr(notices, "_now", lambda: datetime(2026, 10, 19, 0, tzinfo=IST))
    flow._dispatch_batch(1)
    assert not sent


def test_rechecks_inactive_children_and_other_centres(flow, monkeypatch):
    row = plans(flow)[0]
    with flow.sessions.begin() as s:
        centre = Location(name="Other", capacity=5)
        s.add(centre)
        s.flush()
        other = (*next(r for r in plans(flow) if r[0] != row[0])[:3], centre.id)
    entry(flow, *row, 1)
    entry(flow, *other, 2)
    switch_on(flow, row[3], other[3])
    holiday(flow, row[3])
    sent = enable(flow, monkeypatch)
    assert notices.queue_notices(flow) == 0
    with flow.sessions.begin() as s:
        assert s.scalar(select(FlowInbox).where(FlowInbox.reason == "Holiday notice held"))
        flow.recipients[s.get(Patient, other[0]).patient_code] = "919999990002"
    assert notices.queue_notices(flow) == 1
    with flow.sessions.begin() as s:
        s.get(Patient, row[0]).active = False
    flow._dispatch_batch(2)
    assert not sent
    with flow.sessions() as s:
        assert s.scalar(select(FlowJob.status).where(FlowJob.kind == "HOLIDAY")) == "OBSOLETE"


def test_school_switch_and_last_minute_unsubscribe(flow, monkeypatch):
    row = plans(flow)[0]
    entry(flow, *row, 1)
    switch_on(flow, row[3])
    holiday(flow)
    sent = enable(flow, monkeypatch)
    with flow.sessions.begin() as s:
        s.get(Patient, row[0]).name = "Example (S)"
    assert notices.queue_notices(flow) == 0
    with flow.sessions.begin() as s:
        s.merge(FlowSetting(key="whatsapp_school_messaging", value="on"))
    assert notices.queue_notices(flow) == 1
    with flow.sessions.begin() as s:
        s.merge(FlowSetting(key=flow.UNSUBSCRIBED_KEY, value=json.dumps({"919999990001": {}})))
    flow._dispatch_batch(1)
    assert not sent
