"""Warning-based manual reservations for the scheduler's replacement workflow."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
import hashlib
import json
from uuid import uuid4

from sqlalchemy import Select, inspect, select
from sqlalchemy.orm import Session

from database.models import (
    AdminBookingDecision, AdminSlotReservation, Appointment, AppointmentStatus, Department,
    AuditLog, Location, Patient, PatientAbsence, PatientAvailability, Therapist,
    TherapistAbsence, TherapistAvailability, TherapistCapability,
    TherapistLocation, TreatmentRequirement,
)
from database.repository import (
    ACTIVE_SCHEDULE_STATUSES, _plan_end_date, course_session_counts, course_target,
)
from scheduling.slot_config import SLOTS, known_slot, peak_booked, slot_def, valid_consecutive_block
from scheduling.types import meeting_blocks_slot
from services.meeting_service import load_meeting_slots
from services.shift_service import STANDARD_NAME, centre_timetable, load_shift_context
from services.patient_status_service import lock_patient


def _optional_mapping_exists(session: Session, model, *conditions) -> bool:
    """Missing optional mappings grant no extra capability or branch access."""
    connection = session.connection()
    schema = connection.get_execution_options().get("schema_translate_map", {}).get(model.__table__.schema)
    if not inspect(connection).has_table(model.__tablename__, schema=schema):
        return False
    return session.scalar(select(model.id).where(*conditions)) is not None

RELEASED_STATUSES = (
    AppointmentStatus.NEEDS_RESCHEDULING,
    AppointmentStatus.CANCELLED_PATIENT,
    AppointmentStatus.CANCELLED_OTHER,
)


@dataclass(frozen=True)
class EmptySlot:
    """An explicitly chosen calendar position; never persisted as a vacancy."""

    date: date
    slot_index: int
    therapist_id: int
    department_id: int
    location_id: int

def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def reserved_source_ids() -> Select[tuple[int]]:
    """Released sources filled by another booking, excluding new-booking markers."""
    return select(AdminSlotReservation.source_appointment_id).where(
        AdminSlotReservation.source_appointment_id != AdminSlotReservation.appointment_id,
    )


def is_reserved_source(session: Session, appointment_id: int) -> bool:
    reservation = session.get(AdminSlotReservation, appointment_id)
    return reservation is not None and reservation.appointment_id != appointment_id


def _sources(session: Session, source_id: int, whole_visit: bool) -> list[Appointment]:
    source = session.get(Appointment, source_id)
    if source is None or source.status not in RELEASED_STATUSES:
        raise ValueError("Select a released or cancelled appointment")
    if is_reserved_source(session, source_id):
        raise ValueError("This opening is already reserved. Refresh the schedule.")
    items = [source]
    if whole_visit and source.bundle_id:
        items = list(session.scalars(select(Appointment).where(
            Appointment.patient_id == source.patient_id,
            Appointment.date == source.date,
            Appointment.bundle_id == source.bundle_id,
            Appointment.status.in_(RELEASED_STATUSES),
            Appointment.id.notin_(reserved_source_ids()),
        ).order_by(Appointment.slot_index)))
    for item in items:
        if is_reserved_source(session, item.id):
            raise ValueError("This opening is already reserved. Refresh the schedule.")
    return items


def _covers(absence, target: date, slot: int) -> bool:
    from database.repository import absence_sessions

    # Part-day absences are judged by clock time, so shift sessions (e.g. 12:35) count too.
    return absence.date == target and (
        absence.full_day or slot in absence_sessions(absence.start_slot, absence.end_slot)
    )


def preview_admin_reservation(
    session: Session, source_id: int, patient_id: int, whole_visit: bool = True,
) -> dict:
    """Return all warnings; scheduling-policy mismatches do not block selection."""
    sources = _sources(session, source_id, whole_visit)
    return _preview_reservation(session, sources, patient_id, source_id, whole_visit)


def preview_empty_slot(session: Session, opening: EmptySlot, patient_id: int) -> dict:
    """Preview a new appointment without writing a placeholder appointment."""
    if not known_slot(opening.slot_index):
        raise ValueError("Choose a valid session time")
    for model, identifier in (
        (Therapist, opening.therapist_id), (Department, opening.department_id),
        (Location, opening.location_id),
    ):
        if session.get(model, identifier) is None:
            raise ValueError("Choose an existing doctor, therapy, and branch")
    opening = replace(opening, department_id=plan_department(session, opening, patient_id))
    source = Appointment(
        patient_id=patient_id, therapist_id=opening.therapist_id,
        department_id=opening.department_id, location_id=opening.location_id,
        date=opening.date, slot_index=opening.slot_index,
    )
    return _preview_reservation(session, [source], patient_id, None, False, opening)


def plan_department(session: Session, opening: EmptySlot, patient_id: int) -> int:
    """The therapy to book when staff add a child to a doctor's empty slot.

    The calendar offers the doctor's own Zoho department (often "... Assessment"), while the
    child's plan names the therapy given (e.g. "Occupational Therapy Session"). Use the
    child's plan: first a therapy planned with this doctor, then a therapy this doctor gives
    other children; with several, the one the child still needs most this week. If nothing
    in the plan fits, or staff picked a therapy on purpose, keep it (its warnings then apply).
    """
    plans = list(session.scalars(select(TreatmentRequirement).where(
        TreatmentRequirement.patient_id == patient_id, TreatmentRequirement.active.is_(True),
        TreatmentRequirement.sessions_per_week > 0,
    ).order_by(TreatmentRequirement.sequence_order, TreatmentRequirement.id)))
    doctor = session.get(Therapist, opening.therapist_id)
    # Only the calendar's default (the doctor's own label) is swapped; a therapy staff
    # picked on purpose (Filters → Therapy) is kept and warned about as before.
    if (not plans or doctor is None or opening.department_id != doctor.department_id
            or any(item.department_id == opening.department_id for item in plans)):
        return opening.department_id
    with_doctor = [item for item in plans if item.assigned_therapist_id == opening.therapist_id]
    if not with_doctor:
        gives = set(session.scalars(select(TreatmentRequirement.department_id).where(
            TreatmentRequirement.assigned_therapist_id == opening.therapist_id,
            TreatmentRequirement.active.is_(True),
        )))
        with_doctor = [item for item in plans if item.department_id in gives]
    if not with_doctor:
        return opening.department_id
    week_start = opening.date - timedelta(days=opening.date.weekday())
    booked = Counter(session.scalars(select(Appointment.treatment_requirement_id).where(
        Appointment.patient_id == patient_id,
        Appointment.date.between(week_start, week_start + timedelta(days=5)),
        Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
    )))
    best = max(with_doctor, key=lambda item: item.sessions_per_week - booked[item.id])
    return best.department_id


def _preview_reservation(
    session: Session, sources: list[Appointment], patient_id: int,
    source_id: int | None, whole_visit: bool, opening: EmptySlot | None = None,
) -> dict:
    meetings = load_meeting_slots(session)
    if any(meeting_blocks_slot(meetings, item.location_id, item.date.weekday(), item.slot_index)
           for item in sources):
        raise ValueError("This slot is reserved for a centre meeting.")
    patient = session.get(Patient, patient_id)
    if patient is None:
        raise ValueError("Select a patient from the patient list")
    requirements = list(session.scalars(select(TreatmentRequirement).where(
        TreatmentRequirement.patient_id == patient_id,
    ).order_by(TreatmentRequirement.id)))
    appointments = list(session.scalars(select(Appointment).where(
        Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
    ).order_by(Appointment.id)))
    warnings = {}

    def warn(code: str, message: str) -> None:
        warnings.setdefault(code, {"code": code, "message": message})

    if not patient.active:
        raise ValueError("This patient is inactive. Reactivate them before booking a new appointment.")
    # School child with "Add in schedule" unticked: the planner leaves them out; staff may add by hand.
    from services.school_children_schedule import not_in_schedule_ids
    if patient.id in not_in_schedule_ids(session):
        warn("SCHOOL_CHILD_NOT_IN_SCHEDULE",
             'This school child is not in the schedule ("Add in schedule" is unticked). Add anyway?')
    if opening is not None:
        doctor = session.get(Therapist, opening.therapist_id)
        capability = doctor.department_id == opening.department_id or _optional_mapping_exists(session, TherapistCapability,
            TherapistCapability.therapist_id == doctor.id,
            TherapistCapability.department_id == opening.department_id,
        ) or session.scalar(select(TreatmentRequirement.id).where(
            # A therapy this doctor is planned to give children (Zoho plans) is one they give.
            TreatmentRequirement.assigned_therapist_id == doctor.id,
            TreatmentRequirement.department_id == opening.department_id,
            TreatmentRequirement.active.is_(True),
        ).limit(1)) is not None
        if not capability:
            warn("THERAPIST_CAPABILITY", "This therapy is not listed among the doctor's capabilities.")
        branch = doctor.location_id == opening.location_id or _optional_mapping_exists(session, TherapistLocation,
            TherapistLocation.therapist_id == doctor.id,
            TherapistLocation.location_id == opening.location_id,
        )
        if not branch:
            warn("THERAPIST_BRANCH", "This branch is not listed for the doctor.")
        if not session.get(Department, opening.department_id).active:
            warn("INACTIVE_THERAPY", "The selected therapy is inactive.")
        if opening.date.weekday() == 6:
            warn("NON_OPERATIONAL_DAY", "This date is outside the Monday–Saturday scheduling week.")
    from services.holidays import closed_centres
    closed = closed_centres(session, sources[0].date)
    if sources[0].location_id in closed:
        warn("CENTRE_HOLIDAY", f"The centre is closed on this day ({closed[sources[0].location_id]}).")
    partial = sources[0].bundle_id and session.scalar(
        select(Appointment.id).where(
            Appointment.bundle_id == sources[0].bundle_id,
            Appointment.patient_id == sources[0].patient_id,
            Appointment.date == sources[0].date,
            Appointment.id.notin_([item.id for item in sources]),
        ).limit(1)
    )
    if partial:
        warn("PARTIAL_VISIT", "Only this slot will be reserved; it belongs to a continuous visit.")
    # School-going clinicians are left out of planning; staff may still book them by hand.
    from services.school_going_doctors import school_going_ids
    school_going = school_going_ids(session)
    # Staff-set working days: an off-day visit is allowed by hand after a warning.
    from services.therapist_work_days import DAY_NAMES, days_for, work_days_map
    work_days = work_days_map(session)
    slots = []
    superseded = set()
    for source in sources:
        if source.therapist_id in school_going:
            warn("THERAPIST_SCHOOL_GOING", "This doctor is school-going, so the planner does not schedule them. "
                 "Add anyway only if this visit is really needed.")
        if source.date.weekday() < 6 and source.date.weekday() not in days_for(work_days, source.therapist_id):
            warn("THERAPIST_DAY_OFF", f"This doctor does not work on {DAY_NAMES[source.date.weekday()]}s. "
                 "Add anyway only if this visit is really needed.")
        requirement = min(requirements, key=lambda item: (
            item.department_id != source.department_id, not item.active,
            item.assigned_therapist_id != source.therapist_id,
            item.location_id not in (None, source.location_id), item.id,
        )) if requirements else None
        matching_therapy = requirement is not None and requirement.department_id == source.department_id
        if not matching_therapy:
            warn("THERAPY_NOT_IN_PLAN", "This therapy is not in the patient's plan. This reservation will not satisfy a different therapy's weekly target.")
        if requirement is None or not requirement.active or requirement.source_status == "ADMIN_RESERVATION_ONLY":
            warn("NO_ACTIVE_PLAN", "There is no active therapy plan for this reservation.")
        if requirement is not None:
            if requirement.assigned_therapist_id != source.therapist_id:
                warn("THERAPIST_MISMATCH", "The slot's therapist differs from the patient's assigned therapist.")
            assigned = session.get(Therapist, requirement.assigned_therapist_id)
            branch = requirement.location_id or assigned.location_id
            if branch != source.location_id:
                warn("BRANCH_MISMATCH", "The slot is at a different branch from the treatment plan.")
            if requirement.plan_start_date and source.date < requirement.plan_start_date:
                warn("PLAN_NOT_STARTED", "The treatment plan has not started on this date.")
            target = course_target(requirement.sessions_per_week, requirement.duration_months)
            if target is not None:
                # Courses end at their session total, not on a calendar date.
                done = course_session_counts(session, [requirement.id])[requirement.id]
                if done >= target:
                    warn("COURSE_COMPLETE", f"This therapy course already has all {target} sessions booked or done.")
            else:
                end = _plan_end_date(requirement.plan_start_date, requirement.duration_months)
                if end and source.date > end:
                    warn("PLAN_ENDED", "The treatment plan has ended before this date.")
        current = [item for item in appointments if (
            item.date, item.slot_index, item.therapist_id
        ) == (source.date, source.slot_index, source.therapist_id)
            and (opening is not None or item.location_id == source.location_id)]
        proposals = [item for item in current if item.status == AppointmentStatus.PROPOSED]
        if opening is None:
            superseded.update(item.id for item in proposals)
        reusable = next((item for item in proposals if (
            item.patient_id == patient_id and requirement is not None
            and item.treatment_requirement_id == requirement.id
            and item.department_id == source.department_id
        )), None) if opening is None else None
        if current and (opening is not None or any(item.status != AppointmentStatus.PROPOSED for item in current)):
            warn("THERAPIST_CONFLICT", "The therapist already has another saved booking at this time.")
        # A booking at a different session that overlaps in clock time (e.g. 9:00-9:40 vs 9:20-10:00).
        if any(item.date == source.date and item.therapist_id == source.therapist_id
               and item.slot_index != source.slot_index and peak_booked({item.slot_index: 1}, source.slot_index)
               for item in appointments):
            warn("THERAPIST_CONFLICT", "The therapist already has another saved booking at this time.")
        slots.append({
            "source_id": source.id, "date": source.date.isoformat(),
            "slot": source.slot_index, "time": slot_def(source.slot_index).start_time.strftime("%H:%M"),
            "therapist_id": source.therapist_id, "department_id": source.department_id,
            "location_id": source.location_id,
            "requirement_id": requirement.id if requirement else None,
            "reuse_id": reusable.id if reusable else None,
            "counts_toward_requirement": bool(matching_therapy and requirement.active
                                              and requirement.source_status != "ADMIN_RESERVATION_ONLY"),
        })
    remaining = [item for item in appointments if item.id not in superseded]
    same_day = [item for item in remaining if item.patient_id == patient_id and item.date == sources[0].date]
    if same_day:
        # Joining the child's existing visit, directly before or after it, is one
        # continuous visit (user decision); anything else is a second visit.
        taken = [item.slot_index for item in same_day] + [item["slot"] for item in slots]
        joins = (all(item.location_id == sources[0].location_id for item in same_day)
                 and len(set(taken)) == len(taken)
                 and centre_timetable(session, sources[0].location_id).chained(taken))
        if not joins:
            warn("ANOTHER_VISIT", "The patient already has another visit on this date.")
    if any(item.location_id != sources[0].location_id for item in same_day):
        warn("MULTIPLE_BRANCHES", "The patient would attend more than one branch on the same day.")
    shift_context = load_shift_context(session)
    patient_absences = list(session.scalars(select(PatientAbsence).where(PatientAbsence.patient_id == patient_id)))
    therapist_absences = list(session.scalars(select(TherapistAbsence)))
    for slot in slots:
        target = date.fromisoformat(slot["date"])
        therapist = session.get(Therapist, slot["therapist_id"])
        if not therapist.active:
            warn("INACTIVE_THERAPIST", "The slot's therapist is inactive.")
        if slot["slot"] not in shift_context.therapist_sessions(therapist.id, therapist.location_id):
            shift = shift_context.therapist_shift(therapist.id, therapist.location_id)
            warn("THERAPIST_OFF_SHIFT", f"This time is outside the doctor's shift ({shift.name if shift else STANDARD_NAME}).")
        if any(peak_booked({item.slot_index: 1}, slot["slot"]) for item in same_day):
            warn("PATIENT_CONFLICT", "The patient already has a booking at this time.")
        if any(_covers(item, target, slot["slot"]) for item in patient_absences):
            warn("PATIENT_ABSENCE", "The patient is recorded as absent or has declined this date/time.")
        if any(item.therapist_id == slot["therapist_id"] and _covers(item, target, slot["slot"]) for item in therapist_absences):
            warn("THERAPIST_ABSENCE", "The therapist is recorded as absent at this time.")
        for model, field, identifier, code, message in (
            (PatientAvailability, PatientAvailability.patient_id, patient_id,
             "PATIENT_UNAVAILABLE", "The patient is recorded as unavailable at this time."),
            (TherapistAvailability, TherapistAvailability.therapist_id, slot["therapist_id"],
             "THERAPIST_UNAVAILABLE", "The therapist is recorded as unavailable at this time."),
        ):
            if session.scalar(select(model.id).where(
                field == identifier, model.day_of_week == target.weekday(),
                model.slot_index == slot["slot"], model.available.is_(False),
            )) is not None:
                warn(code, message)
        location = session.get(Location, slot["location_id"])
        usage = peak_booked(Counter(item.slot_index for item in remaining
                                    if item.location_id == slot["location_id"] and item.date == target), slot["slot"])
        if not location.active or usage >= location.capacity:
            warn("BRANCH_CAPACITY", "The branch is inactive or its capacity would be exceeded.")
    selected_requirements = {item["requirement_id"] for item in slots}
    if any(item.active and item.location_id in (None, sources[0].location_id)
           and item.id not in selected_requirements for item in requirements):
        warn("CONTINUITY", "Other therapies in this patient's plan are not included in this visit.")
    selected_slots = [item["slot"] for item in slots]
    if len(set(selected_slots)) != len(selected_slots) or not centre_timetable(session, sources[0].location_id).chained(selected_slots):
        warn("CONTINUOUS_BLOCK", "This visit crosses a break or is not a valid continuous block.")
    for item in appointments:
        if item.id in superseded and item.bundle_id:
            if any(other.bundle_id == item.bundle_id and other.id not in superseded for other in appointments):
                warn("SPLIT_SUGGESTION", "This replaces only part of another patient's proposed continuous visit.")
    start = sources[0].date - timedelta(days=sources[0].date.weekday())
    off_plan = set(session.scalars(select(AdminSlotReservation.appointment_id).where(
        AdminSlotReservation.counts_toward_requirement.is_(False),
    )))
    counts = Counter(item.treatment_requirement_id for item in remaining if (
        start <= item.date <= start + timedelta(days=5) and item.id not in off_plan
    ))
    additions = Counter(item["requirement_id"] for item in slots if item["counts_toward_requirement"])
    for requirement in requirements:
        if additions[requirement.id] and counts[requirement.id] + additions[requirement.id] > requirement.sessions_per_week:
            warn("WEEKLY_TARGET", "This reservation exceeds the patient's weekly target for a selected therapy.")
    token = _digest({
        "patient_id": patient_id, "slots": slots, "warnings": list(warnings.values()),
        "superseded": sorted(superseded),
        "bookings": [(item.id, item.status.value, item.patient_id, item.date, item.slot_index,
                      item.therapist_id, item.department_id, item.location_id) for item in appointments],
    })
    return {
        "patient_id": patient_id, "patient": patient.patient_code, "name": patient.name,
        "source_id": source_id, "whole_visit": whole_visit, "slots": slots,
        "superseded_ids": sorted(superseded), "warnings": list(warnings.values()),
        "preview_token": token,
    }


def reserve_admin_slot(
    session: Session, *, source_id: int | None, patient_id: int, request_id: str,
    preview_token: str, whole_visit: bool = True, override_warnings: bool = False,
    mode: str = "without_messaging", admin_user: str = "local_demo_admin",
    opening: EmptySlot | None = None,
    allow_pending_offer: bool = False,
) -> dict:
    """Reserve after preview; explicit admin overrides authorize policy warnings.

    The caller owns the transaction and commits the appointment, reservation link,
    and audit event together. The test flow may opt into a draft that it must
    publish within the same transaction; this service never sends messages.
    """
    pending_offer = mode == "with_messaging" and allow_pending_offer
    if mode != "without_messaging" and not pending_offer:
        raise ValueError("Messaging is a display-only option for admin reservations")
    if not isinstance(request_id, str) or not request_id or len(request_id) > 120:
        raise ValueError("A booking request ID is required")
    fingerprint = _digest((source_id, patient_id, whole_visit, mode, asdict(opening) if opening else None))
    previous = session.get(AdminBookingDecision, request_id)
    if previous:
        if previous.fingerprint != fingerprint:
            raise ValueError("Booking request ID belongs to a different reservation")
        return {"appointment_ids": json.loads(previous.appointment_ids), "warnings": json.loads(previous.warnings)}
    patient = lock_patient(session, patient_id)
    if patient is None or not patient.active:
        raise ValueError("Choose an active patient before booking a new appointment.")
    if opening is not None:
        # Serialize new bookings for this doctor. A second request must see the
        # first booking and obtain a new preview before overriding a conflict.
        session.execute(select(Therapist).where(
            Therapist.id == opening.therapist_id,
        ).with_for_update()).scalar_one_or_none()
        preview = preview_empty_slot(session, opening, patient_id)
    else:
        preview = preview_admin_reservation(session, source_id, patient_id, whole_visit)
    if preview_token != preview["preview_token"]:
        raise ValueError("The booking details changed. Review the refreshed warnings before reserving.")
    if preview["warnings"] and not override_warnings:
        raise ValueError("Review the warnings and use Reserve anyway to override them")
    decision = AdminBookingDecision(
        request_id=request_id, fingerprint=fingerprint, appointment_ids="[]",
        warnings=json.dumps(preview["warnings"]), admin_user=admin_user,
    )
    session.add(decision)
    session.flush()
    reused = {item["reuse_id"] for item in preview["slots"]}
    for identifier in preview["superseded_ids"]:
        if identifier not in reused:
            session.get(Appointment, identifier).status = AppointmentStatus.CANCELLED_OTHER
    bundle = f"ADMIN-{uuid4().hex}"
    appointments = []
    for slot in preview["slots"]:
        requirement_id = slot["requirement_id"]
        if requirement_id is None:
            # This inactive technical row keeps the required FK intact. It is
            # explicitly not a clinical plan and never creates therapy demand.
            requirement = TreatmentRequirement(
                patient_id=patient_id, department_id=slot["department_id"],
                assigned_therapist_id=slot["therapist_id"], location_id=slot["location_id"],
                sessions_per_week=0, sequence_order=0, active=False,
                source_status="ADMIN_RESERVATION_ONLY",
            )
            session.add(requirement)
            session.flush()
            requirement_id = requirement.id
        appointment = session.get(Appointment, slot["reuse_id"]) if slot["reuse_id"] else Appointment(
            patient_id=patient_id, treatment_requirement_id=requirement_id,
            therapist_id=slot["therapist_id"], department_id=slot["department_id"],
            location_id=slot["location_id"], date=date.fromisoformat(slot["date"]),
            slot_index=slot["slot"], bundle_id=bundle,
        )
        appointment.status = AppointmentStatus.PROPOSED if pending_offer else AppointmentStatus.CONFIRMED
        appointment.source = "admin_with_messaging" if pending_offer else "admin_without_messaging"
        if pending_offer:
            # Reused solver suggestions and new rows must share one offer.
            appointment.bundle_id = bundle
        session.add(appointment)
        session.flush()
        appointments.append(appointment.id)
        if slot["source_id"]:
            marker = session.get(AdminSlotReservation, slot["source_id"])
            if marker is not None and marker.appointment_id == marker.source_appointment_id:
                # The new booking was later cancelled. Replace its accounting
                # marker with the actual source-to-replacement relationship.
                session.delete(marker)
                session.flush()
        session.add(AdminSlotReservation(
            # A new calendar booking has no cancelled source; its tracking row
            # points to itself so off-plan weekly accounting remains identical.
            source_appointment_id=slot["source_id"] or appointment.id, appointment_id=appointment.id,
            decision_id=request_id,
            counts_toward_requirement=slot["counts_toward_requirement"],
        ))
    decision.appointment_ids = json.dumps(appointments)
    session.add(AuditLog(
        action="admin_slot_reserved", entity=f"admin_booking:{request_id}", user=admin_user,
        new_value=json.dumps({
            "patient_id": patient_id, "appointment_ids": appointments,
            "source_ids": [item["source_id"] for item in preview["slots"]],
            "warnings_overridden": preview["warnings"], "messaging": pending_offer,
        }),
    ))
    session.flush()
    return {"appointment_ids": appointments, "warnings": preview["warnings"]}
