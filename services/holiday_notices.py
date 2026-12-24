"""One day-before cancellation notice per affected WhatsApp number."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import Appointment, AuditLog, CentreHoliday, FixedScheduleEntry, Patient
from flow_test.models import FlowInbox, FlowJob, FlowSetting
from flow_test.zoho_import import reconciliation_required
from services.fixed_copy import copied_centres, fixed_centres
from services.fixed_schedule import table_present
from services.holidays import BOOKED, holidays_on
from services.school_messaging import is_school_name, school_messaging_on
from services.therapy_schedule_template import IST, OFFER_SEND_TIME, pending_inbound, scheduled_template_enabled


def _enabled(flow):
    return (flow.live and not flow.is_test and scheduled_template_enabled(flow)
            and getattr(flow, "messaging_enabled", True) and not getattr(flow, "remote_worker", False)
            and os.getenv("MAIN_WORKFLOW_FIXED_WHATSAPP_ENABLED", "false").strip().lower() == "true")


def _now():
    return datetime.now(IST)


def _audience(flow, session, day, *, warn=False):
    holidays = holidays_on(session, day)
    if not holidays or reconciliation_required(session):
        return {}
    flow._sync_source(session)
    affected = defaultdict(set)
    # Match the exact holiday instance, even if SQLite reused a deleted row ID.
    versions = {(h.id, h.created_at.isoformat()) for h in holidays}
    for value in session.scalars(select(AuditLog.new_value).where(
            AuditLog.action == "holiday_added", AuditLog.entity == f"date:{day}")):
        record = json.loads(value)
        ident = record.get("holidayId")
        if (ident, record.get("createdAt")) in versions:
            for patient in record.get("patientIds", []):
                affected[patient].add(ident)

    # The template says ALL sessions are cancelled. Check other centres and siblings too.
    remaining = set(session.scalars(select(Appointment.patient_id).where(
        Appointment.date == day, Appointment.status.in_(BOOKED))))
    centres = fixed_centres(session, day)
    if centres and table_present(session):
        copied = copied_centres(session, day)
        entry = FixedScheduleEntry
        for patient, centre in session.execute(select(entry.patient_id, entry.location_id).where(
                entry.location_id.in_(centres), entry.weekday == day.weekday(), entry.start_date <= day,
                entry.end_date.is_(None) | (entry.end_date >= day))):
            closed = {h.id for h in holidays if h.location_id in (None, centre)}
            if closed:
                affected[patient].update(closed)
            elif centre not in copied:
                remaining.add(patient)

    people = {p.id: p for p in session.scalars(select(Patient).where(
        Patient.active.is_(True), Patient.id.in_(remaining.union(affected))))}
    still_booked = {flow.recipients.get(people[i].patient_code) for i in remaining if i in people}
    blocked = flow.unsubscribed_numbers(session)
    quarantine = session.get(FlowSetting, "zoho_quarantined_patients")
    held = set(json.loads(quarantine.value)) if quarantine else set()
    schools = school_messaging_on(session)
    audience = {}
    for ident, ids in affected.items():
        patient = people.get(ident)
        if not patient or (not schools and is_school_name(patient.name)):
            continue
        code = patient.patient_code
        phone = flow.recipients.get(code)
        if not phone or phone in blocked or code in held or phone in still_booked:
            if warn:
                key = f"holiday-contact:{day}:{ident}"
                if not session.scalar(select(FlowInbox.id).where(FlowInbox.event_key == key)):
                    reason = ("Another session may still be scheduled for this family"
                              if phone and phone in still_booked else "WhatsApp contact unavailable or restricted")
                    flow._job_warning(session, key, "Holiday notice held",
                                      f"{day} · {reason}. Check the schedule and contact the family directly.", code)
            continue
        family = audience.setdefault(phone, {"holidayIds": set(), "patientCodes": set()})
        family["holidayIds"].update(ids)
        family["patientCodes"].add(code)
    return {phone: {key: sorted(values) for key, values in family.items()}
            for phone, family in audience.items()}


def _jobs(session, day):
    for job in session.scalars(select(FlowJob).where(
            FlowJob.kind == "HOLIDAY", FlowJob.deadline_at == _deadline(day))):
        yield job, json.loads(job.payload)


def _deadline(day):
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def queue_notices(flow: Any) -> int:
    """Sweep repeatedly so late closures use the same queue as the morning run."""
    now = _now()
    if not _enabled(flow) or now.time() < OFFER_SEND_TIME:
        return 0
    day = now.date() + timedelta(days=1)
    count = 0
    with flow.lock, flow.sessions.begin() as session:
        audience = _audience(flow, session, day, warn=True)
        if not audience:
            return 0
        existing = {payload["recipient"]: job for job, payload in _jobs(session, day)}
        for phone, family in audience.items():
            job = existing.get(phone)
            payload = {"recipient": phone, "date": day.isoformat(), **family}
            if job is None:
                job = flow._job(session, f"holiday:{day}:{phone}", "HOLIDAY", payload)
                job.deadline_at = _deadline(day)
                count += 1
            elif job.status == "OBSOLETE" and not job.send_started_at:
                job.status, job.error, job.payload = "QUEUED", None, json.dumps(payload)
                count += 1
    return count


def prepare_notice(flow: Any, session: Session, job: FlowJob, payload: dict) -> bool:
    """Recheck contact, closure and date after claiming and before reserving capacity."""
    day = date.fromisoformat(payload["date"])
    now = _now()
    phone = payload["recipient"]
    if day != now.date() + timedelta(days=1):
        job.status, job.error = "OBSOLETE", "Holiday notice is no longer for tomorrow."
    elif (not _enabled(flow) or now.time() < OFFER_SEND_TIME or pending_inbound(session, phone)
          or reconciliation_required(session)):
        job.status = "QUEUED"
        job.attempts -= 1
    else:
        family = _audience(flow, session, day).get(phone)
        if family:
            payload.update(family)
            job.payload = json.dumps(payload)
            return True
        job.status, job.error = "OBSOLETE", "Closure or eligible family contact changed."
    job.locked_by, job.locked_until = None, None
    return False


def review_removal(flow: Any, session: Session, holiday: CentreHoliday) -> None:
    """Stop unsent jobs and flag any notices that may already have reached parents."""
    for job, payload in _jobs(session, holiday.date):
        if holiday.id not in payload["holidayIds"]:
            continue
        if job.status in ("SENT", "UNKNOWN", "PROCESSING") or job.send_started_at:
            codes = payload["patientCodes"]
            flow._job_warning(session, f"holiday-removed:{job.event_key}", "Holiday removed after notice",
                              f"Check {', '.join(codes)} for {holiday.date}. A cancellation notice may have gone out. "
                              "Contact the family directly before rescheduling.", codes[0])
        elif job.status == "QUEUED":
            job.status, job.error = "OBSOLETE", "Holiday removed."
