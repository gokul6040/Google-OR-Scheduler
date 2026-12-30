"""Preview and release tomorrow's saved initial WhatsApp offers for one centre."""
from datetime import datetime
import hashlib
import json

from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, AuditLog, Location, Patient, Therapist, TreatmentRequirement
from flow_test.models import FlowJob, FlowOffer, FlowOfferAppointment, FlowSetting
from flow_test.reliability import PAUSE_KEY
from flow_test.zoho_import import require_reconciled_source
from services.school_messaging import is_school_name, school_messaging_on
from services.therapy_schedule_template import (
    DAILY_SEND_HOLD, daily_send_key, manual_daily_send, needs_daily_release, source_contacts,
)


def daily_send(flow, body: dict, *, release: bool, actor: str = "scheduler") -> dict:
    """A preview is read-only. The release rechecks that the reviewed offers still match."""
    if not isinstance(body, dict) or type(body.get("locationId")) is not int:
        raise ValueError("Choose one centre before sending WhatsApp.")
    target = flow.next_offer_date()
    if body.get("date") != target.isoformat() or target.weekday() == 6:
        raise ValueError("Choose tomorrow's working day in Daily Schedule.")
    if not manual_daily_send(flow):
        raise ValueError("Manual daily sending requires the timed WhatsApp therapy template.")
    if flow.live and not getattr(flow, "messaging_enabled", True):
        raise ValueError("WhatsApp sending is currently off.")
    location_id = body["locationId"]
    with flow.lock, flow.sessions.begin() as session:
        if target != flow.next_offer_date():
            raise ValueError("The date changed. Open tomorrow's schedule again.")
        centre = session.get(Location, location_id)
        if centre is None or not centre.active:
            raise ValueError("Choose an active centre before sending WhatsApp.")
        if session.get(FlowSetting, PAUSE_KEY):
            raise ValueError("WhatsApp sending is paused. Review Operations before sending.")
        from services.holidays import closed_centres
        if location_id in closed_centres(session, target):
            raise ValueError("This centre is closed tomorrow.")
        require_reconciled_source(session)
        candidates = _pending(flow, session, target, location_id)
        version = hashlib.sha256(json.dumps([
            (job.id, offer.token, offer.recipient, offer.snapshot) for job, offer, _ in candidates
        ]).encode()).hexdigest()
        families = len({offer.patient_code for _, offer, _ in candidates})
        result = {"centre": centre.name, "date": target.isoformat(), "families": families,
                  "messages": len(candidates), "version": version, "queued": 0}
        if not release:
            return result
        if body.get("version") != version:
            raise ValueError("Tomorrow's offers changed. Review the latest list before sending.")
        if not candidates:
            return result
        from services.therapy_names import names
        labels = names(session)
        for job, offer, items in candidates:
            payload = json.loads(job.payload)
            payload["fields"] = flow._offer_fields(session, session.get(Patient, items[0].patient_id),
                                                   items, offer.token, target, labels)
            payload["daily_released"] = True
            payload.pop("not_before", None)
            job.payload = json.dumps(payload, ensure_ascii=False)
            job.status, job.next_attempt_at, job.error = "QUEUED", None, None
        key = daily_send_key(target, location_id)
        marker = session.get(FlowSetting, key)
        if marker is None:
            session.add(FlowSetting(key=key, value="yes"))
        session.add(AuditLog(action="daily_whatsapp_released", entity=key, user=actor[:80],
                             new_value=json.dumps({"families": families, "messages": len(candidates)})))
        result["queued"] = len(candidates)
        return result


def _pending(flow, session, target, location_id):
    centre_tokens = select(FlowOfferAppointment.token).join(
        Appointment, Appointment.id == FlowOfferAppointment.appointment_id).where(
        Appointment.location_id == location_id, Appointment.date == target)
    offers = {hashlib.sha256(f"offer:{offer.token}".encode()).hexdigest(): offer
              for offer in session.scalars(select(FlowOffer).where(
                  FlowOffer.visit_date == target, FlowOffer.state == "PENDING", FlowOffer.token.in_(centre_tokens)))}
    if not offers:
        return []
    unsubscribed = flow.unsubscribed_numbers(session)
    contacts = source_contacts(session)
    quarantine = session.get(FlowSetting, "zoho_quarantined_patients")
    quarantined = set(json.loads(quarantine.value)) if quarantine else set()
    school = school_messaging_on(session)
    candidates = []
    for job in session.scalars(select(FlowJob).where(
        FlowJob.event_key.in_(offers), FlowJob.kind == "OFFER",
        FlowJob.status.in_((DAILY_SEND_HOLD, "QUEUED", "RETRY_WAIT")), FlowJob.attempts == 0,
        FlowJob.send_started_at.is_(None), FlowJob.message_id.is_(None), FlowJob.accepted_at.is_(None),
    ).order_by(FlowJob.id)):
        offer = offers[job.event_key]
        if (offer.recipient in unsubscribed or offer.patient_code in quarantined
                or (contacts is not None and contacts.get(offer.patient_code) != offer.recipient)
                or not needs_daily_release(flow, json.loads(job.payload))
                or (job.deadline_at is not None and job.deadline_at <= datetime.utcnow())):
            continue
        try:
            items = flow._offer_items(session, offer)
        except ValueError:
            continue
        if not items or any(a.location_id != location_id or a.date != target
                            or a.status != AppointmentStatus.PENDING_CONFIRMATION for a in items):
            continue
        patient = session.get(Patient, items[0].patient_id)
        if patient is None or not patient.active or (not school and is_school_name(patient.name)):
            continue
        if any(not getattr(session.get(Therapist, a.therapist_id), "active", False)
               or not getattr(session.get(TreatmentRequirement, a.treatment_requirement_id), "active", False)
               for a in items):
            continue
        candidates.append((job, offer, items))
    return candidates
