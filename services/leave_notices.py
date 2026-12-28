"""Tomorrow's therapist-leave notices. No network access or appointment writes."""
from collections import defaultdict
from datetime import date, timedelta
import json
from typing import Any

from sqlalchemy import delete, inspect, select
from sqlalchemy.orm import Session

from database.models import (
    Appointment, AuditLog, Department, Patient, PatientAbsence, TherapistAbsence,
)
from flow_test.models import FlowJob, FlowOffer, FlowOfferAppointment, FlowSetting
from flow_test.zoho_import import reconciliation_required
from scheduling.slot_config import slot_def
from services import holiday_notices as notices
from services.fixed_copy import _absent, _away
from services.holidays import BOOKED, closed_centres
from services.school_messaging import is_school_name, school_messaging_on
from services.therapy_names import names
from services.therapy_schedule_template import OFFER_SEND_TIME, pending_inbound

ACTION = "therapist_leave_sessions"


def record_leave(session: Session, day: date, rows: list) -> None:
    """Capture only actual disruptions, including slots skipped during the 2 AM copy."""
    if rows:
        session.add(AuditLog(action=ACTION, entity=f"date:{day}", new_value=json.dumps([
            [r.patient_id, r.location_id, r.department_id, r.slot_index, r.therapist_id] for r in rows
        ])))


def trim_offers(session: Session, day: date, rows: list) -> None:
    """Keep existing reply tokens valid only for the unaffected part of the visit."""
    if not rows:
        return
    conn = session.connection()
    schema = (conn.get_execution_options().get("schema_translate_map") or {}).get(None)
    if not inspect(conn).has_table(FlowOffer.__tablename__, schema=schema):
        return
    removed = {row.id for row in rows}
    for offer in session.scalars(select(FlowOffer).where(
            FlowOffer.visit_date == day, FlowOffer.state == "PENDING").with_for_update()):
        ids = json.loads(offer.appointment_ids)
        if removed.isdisjoint(ids):
            continue
        remaining = [i for i in ids if i not in removed]
        if not remaining:
            offer.state = "CLOSED"
            continue
        from flow_test.service import json_text
        offer.appointment_ids = json_text(remaining)
        offer.snapshot = json_text([r for r in json.loads(offer.snapshot) if r[0] in remaining])
        session.execute(delete(FlowOfferAppointment).where(
            FlowOfferAppointment.token == offer.token, FlowOfferAppointment.appointment_id.in_(removed)))
        session.add(AuditLog(action="offer_trimmed_for_leave", entity=f"offer:{offer.token}"))


def _audience(flow, session, day, patient_id=None):
    records = session.scalars(select(AuditLog.new_value).where(
        AuditLog.entity == f"date:{day}", AuditLog.action == ACTION)).all()
    if not records or reconciliation_required(session):
        return {}
    flow._sync_source(session)
    closed = closed_centres(session, day)
    away = _absent(session.scalars(select(TherapistAbsence).where(
        TherapistAbsence.date == day)), "therapist_id")
    absent = _absent(session.scalars(select(PatientAbsence).where(
        PatientAbsence.date == day)), "patient_id")
    booked = defaultdict(set)
    for child, centre, dept, slot in session.execute(select(
            Appointment.patient_id, Appointment.location_id, Appointment.department_id,
            Appointment.slot_index).where(Appointment.date == day, Appointment.status.in_(BOOKED))):
        booked[child].add((centre, dept, slot))
    lost = defaultdict(set)
    for value in records:
        for child, centre, dept, slot, doctor in json.loads(value):
            if patient_id is not None and patient_id != child:
                continue
            key = (centre, dept, slot)
            if (centre not in closed and key not in booked[child] and _away(away[doctor], slot)
                    and not _away(absent[child], slot)):
                lost[child].add(key)
    if not lost:
        return {}
    people = {p.id: p for p in session.scalars(select(Patient).where(
        Patient.active.is_(True), Patient.id.in_(set(booked) | set(lost))))}
    busy = {flow.recipients.get(p.patient_code) for i, p in people.items() if booked[i]}
    blocked = flow.unsubscribed_numbers(session)
    quarantine = session.get(FlowSetting, "zoho_quarantined_patients")
    held = set(json.loads(quarantine.value)) if quarantine else set()
    schools = school_messaging_on(session)
    audience = {}
    for child, slots in lost.items():
        p = people.get(child)
        if not p or p.patient_code in held or (not schools and is_school_name(p.name)):
            continue
        phone = flow.recipients.get(p.patient_code)
        full = not booked[child]
        if not phone or phone in blocked or (full and phone in busy):
            continue
        audience[child] = dict(recipient=phone, date=day.isoformat(), patientCodes=[p.patient_code],
                               child=child, full=full, slots=sorted(slots))
    return audience


def _pending(session, day, audience, exclude=None):
    # Later leave should mention only newly cancelled sessions. Never repeat a full notice.
    for job in session.scalars(select(FlowJob).where(
            FlowJob.kind == "LEAVE", FlowJob.deadline_at == notices._deadline(day))):
        if job.id == exclude or (job.status == "OBSOLETE" and not job.send_started_at):
            continue
        old = json.loads(job.payload)
        child = old["child"]
        if child not in audience:
            continue
        current = audience[child]
        if old["full"] or job.status in ("QUEUED", "PROCESSING"):
            del audience[child]
            continue
        sent = {tuple(slot) for slot in old["slots"]}
        current["slots"] = [slot for slot in current["slots"] if slot not in sent]
        if not current["slots"]:
            del audience[child]
    return audience


def queue_notices(flow: Any) -> int:
    """Pick up late changes on the worker's regular 30-second sweep."""
    now = notices._now()
    if not notices._enabled(flow) or now.time() < OFFER_SEND_TIME:
        return 0
    day = now.date() + timedelta(days=1)
    with flow.lock, flow.sessions.begin() as session:
        pending = _pending(session, day, _audience(flow, session, day))
        for child, payload in pending.items():
            key = f"leave:{day}:{child}:{payload['slots']}"
            job = flow._job(session, key, "LEAVE", payload)
            if job.status == "OBSOLETE" and not job.send_started_at:
                job.status, job.error, job.payload = "QUEUED", None, json.dumps(payload)
            job.deadline_at = notices._deadline(day)
        return len(pending)


def _parameters(session, slots):
    translations = names(session)
    english, malayalam = [], []
    for _, dept, slot in sorted(slots, key=lambda row: slot_def(row[2]).start_time):
        period = slot_def(slot)
        start, end = (t.strftime("%I:%M %p").lstrip("0") for t in (period.start_time, period.end_time))
        name = " ".join(session.get(Department, dept).name.split())
        ml = translations.get(name, translations.get(name + " Session", name))
        english.append(f"🟪 {name.removesuffix(' Session')}: {start} – {end}")
        malayalam.append(f"🟪 {ml.removesuffix(' സെഷൻ').removesuffix(' Session')}: {start} – {end}")
    return [" ".join(english), " ".join(malayalam)]


def prepare_notice(flow: Any, session: Session, job: FlowJob, payload: dict) -> bool:
    """Recheck the live roster, replacements, phone and date before dispatch."""
    day = date.fromisoformat(payload["date"])
    now = notices._now()
    if day != now.date() + timedelta(days=1):
        job.status, job.error = "OBSOLETE", "Leave notice is no longer for tomorrow."
    elif (not notices._enabled(flow) or now.time() < OFFER_SEND_TIME
          or pending_inbound(session, payload["recipient"]) or reconciliation_required(session)):
        job.status = "QUEUED"
        job.attempts = max(0, job.attempts - 1)
    else:
        child = payload["child"]
        current = _pending(session, day, _audience(flow, session, day, child), job.id).get(child)
        if current and current["recipient"] == payload["recipient"]:
            payload.update(current)
            payload["parameters"] = [] if current["full"] else _parameters(session, current["slots"])
            job.payload = json.dumps(payload)
            return True
        job.status, job.error = "OBSOLETE", "Leave, eligible contact or booking changed."
    job.locked_by, job.locked_until = None, None
    return False
