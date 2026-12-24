from __future__ import annotations

from collections import Counter
from calendar import monthrange
from dataclasses import replace
from datetime import date, timedelta
import json

from sqlalchemy import Select, and_, or_, select

from database.models import (
    AdminSlotReservation,
    AdminBookingDecision,
    Appointment,
    AppointmentStatus,
    AuditLog,
    Location,
    Patient,
    PatientAbsence,
    PatientAvailability,
    Therapist,
    TherapistAbsence,
    TherapistAvailability,
    TreatmentRequirement,
)
from scheduling.types import RequirementInput, ScheduledAppointment, SchedulingProblem, meeting_blocks_slot
from scheduling.slot_config import SLOTS, catalog_slots, known_slot, slot_def, timetable_for
from services.meeting_service import load_meeting_slots


ACTIVE_SCHEDULE_STATUSES = (
    AppointmentStatus.PROPOSED,
    AppointmentStatus.PENDING_CONFIRMATION,
    AppointmentStatus.CONFIRMED,
    AppointmentStatus.COMPLETED,
)


def off_plan_appointment_ids() -> Select[tuple[int]]:
    """Select manual reservations that occupy time without satisfying a plan."""
    return select(AdminSlotReservation.appointment_id).where(
        AdminSlotReservation.counts_toward_requirement.is_(False),
    )


WEEKS_PER_MONTH = 4  # User decision (12 Nov 2026): 1 month = 4 Monday–Saturday weeks.


def course_target(sessions_per_week: int | None, duration_months: int | None) -> int | None:
    """Total sessions a prescription needs; None keeps legacy weekly-only behaviour."""
    if not sessions_per_week or not duration_months or sessions_per_week < 0 or duration_months < 0:
        return None
    return sessions_per_week * duration_months * WEEKS_PER_MONTH


def course_session_counts(session, requirement_ids, *, exclude: tuple[date, date] | None = None) -> Counter:
    """Count saved sessions toward each course: booked or done, never cancelled/declined/no-show.

    A saved session counts as attended unless it is later cancelled, declined or
    marked no-show, which drops it from this count again (user decision).
    """
    ids = list(requirement_ids)
    if not ids:
        return Counter()
    query = select(Appointment.treatment_requirement_id).where(
        Appointment.treatment_requirement_id.in_(ids),
        Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
        Appointment.id.notin_(off_plan_appointment_ids()),
    )
    if exclude is not None:
        query = query.where(or_(Appointment.date < exclude[0], Appointment.date > exclude[1]))
    return Counter(session.scalars(query))


def _plan_end_date(start_date: date | None, duration_months: int | None) -> date | None:
    """Return the final active date for a calendar-month therapy plan."""
    if start_date is None or duration_months is None:
        return None
    month_number = start_date.month - 1 + duration_months
    year = start_date.year + month_number // 12
    month = month_number % 12 + 1
    end_exclusive = date(year, month, min(start_date.day, monthrange(year, month)[1]))
    return end_exclusive - timedelta(days=1)


def absence_sessions(start_slot: int | None, end_slot: int | None) -> list[int]:
    """Every session overlapping a part-day absence, judged by clock time (not by number)."""
    first = start_slot or 0
    last = end_slot if end_slot is not None else first
    if not (known_slot(first) and known_slot(last)):
        return []
    window_start, window_end = slot_def(first).start_time, slot_def(last).end_time
    return [slot.slot_index for slot in catalog_slots()
            if slot.start_time < window_end and slot.end_time > window_start]


def load_scheduling_problem(
    session,
    week_start: date,
    preserve_confirmed: bool = True,
    horizon_days: int = 6,
    planning_start_date: date | None = None,
    carryover_by_requirement: dict[int, int] | None = None,
    priority_requirement_ids: set[int] | None = None,
    planned_elsewhere: dict[int, int] | None = None,
):
    """Load one planning window.

    A prescription with a duration is a fixed course of ``course_target``
    sessions: each week asks for at most the weekly frequency, but never more
    than the course still needs once sessions saved outside this window (and
    ``planned_elsewhere``, unsaved sessions from earlier preview weeks) are
    counted. The calendar end date no longer stops a course; reaching the
    target does. Missed sessions are made up by finishing later, not by
    raising the weekly frequency.
    """
    week_end = week_start + timedelta(days=horizon_days - 1)
    retained_ids = select(Appointment.treatment_requirement_id).where(
        Appointment.date >= week_start, Appointment.date <= week_end,
        Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
    )
    # Retired courses supply no new demand, but their saved bookings still
    # occupy capacity and need their original assignment for validation.
    active_demand = and_(TreatmentRequirement.active.is_(True), Patient.active.is_(True))
    requirements = list(session.execute(
        select(TreatmentRequirement, active_demand.label("active_demand")).join(
            Patient, Patient.id == TreatmentRequirement.patient_id,
        ).where(or_(
            active_demand, TreatmentRequirement.id.in_(retained_ids) if preserve_confirmed else False,
        ))
    ))
    carryover_by_requirement = carryover_by_requirement or {}
    planned_elsewhere = planned_elsewhere or {}
    therapists = {item.id: item for item in session.scalars(select(Therapist))}
    targets = {item.id: course_target(item.sessions_per_week, item.duration_months)
               for item, eligible in requirements if eligible}
    counted_outside = course_session_counts(
        session, [identifier for identifier, target in targets.items() if target is not None],
        exclude=(week_start, week_end))
    # School-going clinicians (24 Nov 2026) are never planned: their therapy asks for no
    # sessions, so the child's other therapies are planned on their own. Saved visits stay.
    from services.school_going_doctors import school_going_ids
    # School children staff unticked ("Add in schedule", 24 Nov 2026) are left out the same way.
    from services.school_children_schedule import not_in_schedule_ids

    school_going = school_going_ids(session)
    unticked_children = not_in_schedule_ids(session)

    def weekly_demand(item, eligible: bool) -> int:
        if not eligible or item.assigned_therapist_id in school_going or item.patient_id in unticked_children:
            return 0
        target = targets.get(item.id)
        if target is None:
            return item.sessions_per_week + carryover_by_requirement.get(item.id, 0)
        outstanding = target - counted_outside[item.id] - planned_elsewhere.get(item.id, 0)
        return max(0, min(item.sessions_per_week, outstanding))

    inputs = [
        RequirementInput(
            id=item.id,
            patient_id=item.patient_id,
            department_id=item.department_id,
            therapist_id=item.assigned_therapist_id,
            location_id=item.location_id or therapists[item.assigned_therapist_id].location_id,
            sessions_per_week=weekly_demand(item, eligible),
            sequence_order=item.sequence_order,
            plan_start_date=item.plan_start_date,
            plan_end_date=(None if targets.get(item.id) is not None
                           else _plan_end_date(item.plan_start_date, item.duration_months)),
            course_target=targets.get(item.id),
        )
        for item, eligible in requirements
    ]
    # R-13 defines all active staff and patients as available during configured
    # operating hours by default.  Persisted availability rows therefore act as
    # exceptions/preferences.  Loading every generated default row from a
    # hosted database (over 160k patient rows in the live source) delays every
    # weekly preview without adding planning information.
    # Each clinician works only the sessions of their shift (their centre's default
    # shift unless assigned another; the original 10 sessions when no shifts exist).
    from services.shift_service import load_shift_context

    shift_context = load_shift_context(session)
    all_sessions = [slot.slot_index for slot in catalog_slots()]
    # Staff-set working days (24 Nov 2026): a part-week clinician gets no new visits on other
    # weekdays. Saved visits on those days stay valid (re-opened for them below).
    from services.therapist_work_days import days_for, work_days_map

    work_days = work_days_map(session)
    therapist_availability = {
        (therapist_id, weekday, slot)
        for therapist_id, therapist in therapists.items()
        for weekday in sorted(days_for(work_days, therapist_id))
        for slot in shift_context.therapist_sessions(therapist_id, therapist.location_id)
    }
    therapist_unavailable = session.scalars(select(TherapistAvailability).where(
        TherapistAvailability.available.is_(False)
    ))
    marked_unavailable = set()
    for item in therapist_unavailable:
        marked_unavailable.add((item.therapist_id, item.day_of_week, item.slot_index))
        therapist_availability.discard((item.therapist_id, item.day_of_week, item.slot_index))

    patient_ids = {item.patient_id for item in inputs}
    patient_availability = {
        (patient_id, weekday, slot)
        for patient_id in patient_ids
        for weekday in range(6)
        for slot in all_sessions
    }
    patient_preferences = {}
    patient_overrides = session.scalars(select(PatientAvailability).where(or_(
        PatientAvailability.available.is_(False),
        PatientAvailability.preference_score != 0,
    )))
    for item in patient_overrides:
        key = (item.patient_id, item.day_of_week, item.slot_index)
        if not item.available:
            patient_availability.discard(key)
        if item.preference_score:
            patient_preferences[key] = item.preference_score
    week_end = week_start + timedelta(days=horizon_days - 1)
    absences = set()
    for item in session.scalars(select(TherapistAbsence).where(
        TherapistAbsence.date >= week_start, TherapistAbsence.date <= week_end
    )):
        slots = all_sessions if item.full_day else absence_sessions(item.start_slot, item.end_slot)
        absences.update((item.therapist_id, item.date, slot) for slot in slots)
    patient_absences = set()
    for item in session.scalars(select(PatientAbsence).where(
        PatientAbsence.date >= week_start, PatientAbsence.date <= week_end
    )):
        slots = all_sessions if item.full_day else absence_sessions(item.start_slot, item.end_slot)
        patient_absences.update((item.patient_id, item.date, slot) for slot in slots)
    locations = {item.id: item.capacity for item in session.scalars(select(Location).where(Location.active.is_(True)))}
    active_therapists = {item.id for item in therapists.values() if item.active}
    # Therapist continuity is a hard clinical rule. Qualification and branch
    # mappings are still imported for reporting, but they never permit a
    # different clinician to take over a patient's treatment requirement.
    eligible_therapists = {
        item.id: (item.assigned_therapist_id,)
        for item, _ in requirements
    }
    pinned = []
    overrides = {identifier: tuple(warning["code"] for warning in json.loads(warnings))
                 for identifier, warnings in session.execute(select(
                     AdminSlotReservation.appointment_id, AdminBookingDecision.warnings).join(
                     AdminBookingDecision, AdminBookingDecision.request_id == AdminSlotReservation.decision_id).join(
                     Appointment, Appointment.id == AdminSlotReservation.appointment_id).where(
                     Appointment.date.between(week_start, week_end)))}
    released_bundle_slots = set()
    if preserve_confirmed:
        for item, counts_toward_requirement in session.execute(select(
            Appointment, Appointment.id.notin_(off_plan_appointment_ids()),
        ).where(
            Appointment.date >= week_start,
            Appointment.date <= week_end,
            or_(Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES), Appointment.bundle_id.is_not(None)),
        )):
            if item.status not in ACTIVE_SCHEDULE_STATUSES:
                released_bundle_slots.add((item.patient_id, item.date, item.location_id, item.bundle_id, item.slot_index))
                continue
            pinned.append(ScheduledAppointment(
                patient_id=item.patient_id,
                requirement_id=item.treatment_requirement_id,
                therapist_id=item.therapist_id,
                department_id=item.department_id,
                location_id=item.location_id,
                date=item.date,
                slot_index=item.slot_index,
                bundle_id=item.bundle_id or f"PIN-{item.id}",
                status=item.status.value,
                counts_toward_requirement=counts_toward_requirement,
                assignment_override="THERAPIST_MISMATCH" in overrides.get(item.id, ()),
                overridden_warnings=overrides.get(item.id, ()),
            ))
    # A saved booking stays valid if its clinician's shift changed later: keep that one
    # session open for them on that weekday (the week has one date per weekday, which
    # the booking itself occupies) and keep its session in the centre's order.
    pinned_sessions: dict[int, set[int]] = {}
    configured = shift_context.configured_locations()
    for item in pinned:
        key = (item.therapist_id, item.date.weekday(), item.slot_index)
        off_day = item.date.weekday() not in days_for(work_days, item.therapist_id)
        if (item.location_id in configured or off_day) and key not in marked_unavailable:
            therapist_availability.add(key)
        pinned_sessions.setdefault(item.location_id, set()).add(item.slot_index)
    timetables = {
        location_id: shift_context.timetable(location_id, pinned_sessions.get(location_id, ()))
        for location_id in configured
    }
    return SchedulingProblem(
        timetables=timetables,
        meeting_slots=load_meeting_slots(session),
        week_start=week_start,
        requirements=inputs,
        therapist_availability=therapist_availability,
        patient_availability=patient_availability,
        patient_preferences=patient_preferences,
        absences=absences,
        location_capacities=locations,
        active_therapists=active_therapists,
        pinned=pinned,
        horizon_days=horizon_days,
        eligible_therapists=eligible_therapists,
        patient_absences=patient_absences,
        planning_start_date=planning_start_date,
        priority_requirement_ids=priority_requirement_ids or set(),
        released_bundle_slots=released_bundle_slots,
    )


def load_daily_scheduling_problem(session, target: date) -> SchedulingProblem:
    """Apply daily priorities using saved visits and the current plan targets."""
    week_start = target - timedelta(days=target.weekday())
    problem = load_scheduling_problem(session, week_start, planning_start_date=target)
    problem.isolate_saved_failures = True
    previous_start = week_start - timedelta(days=7)
    previous_end = week_start - timedelta(days=2)
    # Never invent missed therapy before this installation began saving visits.
    # A partially observed first week cannot establish a full-week shortfall.
    baseline = session.scalar(select(AuditLog).where(
        AuditLog.action == "daily_planning_started").order_by(AuditLog.id).limit(1))
    first_run = date.fromisoformat(baseline.entity) if baseline else target
    observed_previous_week = first_run <= previous_start
    previous_bookings = Counter(session.scalars(select(Appointment.treatment_requirement_id).where(
        Appointment.date.between(previous_start, previous_end),
        Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
        Appointment.id.notin_(off_plan_appointment_ids()),
    )))
    released_requirements = set(session.scalars(select(Appointment.treatment_requirement_id).where(
        Appointment.date.between(week_start, target),
        Appointment.status == AppointmentStatus.NEEDS_RESCHEDULING,
        Appointment.id.notin_(off_plan_appointment_ids()),
    )))
    for index, requirement in enumerate(problem.requirements):
        if requirement.sessions_per_week <= 0:
            continue
        if requirement.id in released_requirements:
            problem.priority_requirement_ids.add(requirement.id)
        if (
            not observed_previous_week
            or
            (requirement.plan_start_date and requirement.plan_start_date > previous_end)
            or (requirement.plan_end_date and requirement.plan_end_date < previous_start)
        ):
            continue
        shortfall = requirement.sessions_per_week - previous_bookings[requirement.id]
        if shortfall > 0 and requirement.course_target is not None:
            # A course finishes later instead of doubling up; it only gains priority.
            problem.priority_requirement_ids.add(requirement.id)
        elif shortfall > 0:
            problem.requirements[index] = replace(
                requirement, sessions_per_week=requirement.sessions_per_week + shortfall,
            )
            problem.priority_requirement_ids.add(requirement.id)
    return problem


def record_daily_planning_start(session, target: date) -> None:
    """Persist the baseline only with a successful calendar save."""
    if session.scalar(select(AuditLog.id).where(AuditLog.action == "daily_planning_started").limit(1)) is None:
        session.add(AuditLog(action="daily_planning_started", entity=target.isoformat()))


def limit_new_bookings_to_day(problem: SchedulingProblem, target: date) -> None:
    """Keep weekly accounting and allow new placements only on the target day."""
    hold_for_picked_days(problem, target)
    problem.new_booking_slots = {
        (requirement.therapist_id, requirement.department_id, requirement.location_id, target, slot)
        for requirement in problem.requirements
        for slot in timetable_for(problem, requirement.location_id).order
    }


# Matches web_app.PREFERRED_DAY_BONUS: only staff-picked days score above a plain time preference.
PICKED_DAY_MIN_SCORE = 300


def hold_for_picked_days(problem: SchedulingProblem, target: date) -> set[int]:
    """Do not book a child on a day staff did not pick while their remaining picked days
    this week can still hold every remaining visit. Returns the held patient IDs.

    Visits a week = the child's most frequent therapy; unpicked visits ("up to N" days)
    still go on any day, so a child is never held past what the week can absorb.
    """
    picked: dict[int, set[int]] = {}
    for (patient_id, weekday, _slot), score in getattr(problem, "patient_preferences", {}).items():
        if score >= PICKED_DAY_MIN_SCORE:
            picked.setdefault(patient_id, set()).add(weekday)
    if not picked:
        return set()
    weekday = target.weekday()
    week_start = target - timedelta(days=weekday)
    week_end = week_start + timedelta(days=6)
    visits: Counter[int] = Counter()
    for requirement in problem.requirements:
        visits[requirement.patient_id] = max(visits[requirement.patient_id], requirement.sessions_per_week)
    booked_days: dict[int, set[date]] = {}
    for item in problem.pinned:
        if item.counts_toward_requirement and week_start <= item.date < week_end:
            booked_days.setdefault(item.patient_id, set()).add(item.date)
    held = set()
    for patient_id, days in picked.items():
        if weekday in days:
            continue
        booked = booked_days.get(patient_id, set())
        remaining = visits[patient_id] - len(booked)
        later_picked = sum(1 for day in days if day > weekday and week_start + timedelta(days=day) not in booked)
        if 0 < remaining <= later_picked:
            held.add(patient_id)
    if held:
        pinned_counts = Counter(item.requirement_id for item in problem.pinned if item.counts_toward_requirement
                                and week_start <= item.date < week_end)
        problem.requirements = [
            replace(requirement, sessions_per_week=pinned_counts[requirement.id])
            if requirement.patient_id in held else requirement
            for requirement in problem.requirements
        ]
    return held


def save_proposed_schedule(session, result, week_start: date, horizon_days: int = 6):
    """Add new suggestions without rewriting saved active appointments."""
    week_end = week_start + timedelta(days=horizon_days - 1)
    existing = {
        (
            item.patient_id,
            item.treatment_requirement_id,
            item.therapist_id,
            item.date,
            item.slot_index,
        )
        for item in session.scalars(select(Appointment).where(
            Appointment.date >= week_start,
            Appointment.date <= week_end,
            Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES),
        ))
    }
    new_appointments = [
        item for item in result.appointments
        if (item.patient_id, item.requirement_id, item.therapist_id, item.date, item.slot_index) not in existing
    ]
    new_patient_ids = {item.patient_id for item in new_appointments}
    if new_patient_ids:
        location_ids = {item.location_id for item in new_appointments}
        session.execute(select(Location.id).where(Location.id.in_(location_ids))
                        .order_by(Location.id).with_for_update()).all()
        meetings = load_meeting_slots(session)
        if any(meeting_blocks_slot(meetings, item.location_id, item.date.weekday(), item.slot_index)
               for item in new_appointments):
            raise ValueError("A therapy slot is now reserved for a centre meeting. Generate a fresh preview.")
        active = dict(session.execute(select(Patient.id, Patient.active).where(
            Patient.id.in_(new_patient_ids),
        ).order_by(Patient.id).with_for_update()).all())
        if any(not active.get(patient_id) for patient_id in new_patient_ids):
            raise ValueError("Patient scheduling status changed. Generate a fresh preview.")
    added = 0
    added_appointments: list[ScheduledAppointment] = []
    for item in result.appointments:
        key = (
            item.patient_id,
            item.requirement_id,
            item.therapist_id,
            item.date,
            item.slot_index,
        )
        if key in existing:
            continue
        session.add(Appointment(
            patient_id=item.patient_id,
            treatment_requirement_id=item.requirement_id,
            therapist_id=item.therapist_id,
            department_id=item.department_id,
            location_id=item.location_id,
            date=item.date,
            slot_index=item.slot_index,
            status=AppointmentStatus.PROPOSED,
            bundle_id=item.bundle_id,
            source="cp_sat",
        ))
        existing.add(key)
        added_appointments.append(item)
        added += 1
    resolved = 0
    for released in session.scalars(select(Appointment).where(
        Appointment.date >= week_start,
        Appointment.date <= week_end,
        Appointment.status == AppointmentStatus.NEEDS_RESCHEDULING,
        Appointment.id.notin_(off_plan_appointment_ids()),
    )):
        if any(
            item.requirement_id == released.treatment_requirement_id
            and item.date >= released.date
            for item in added_appointments
        ):
            released.status = AppointmentStatus.CANCELLED_OTHER
            resolved += 1
    session.add(AuditLog(
        action="schedule_generated",
        entity="appointment",
        new_value=(
            f"start={week_start}; horizon_days={horizon_days}; added={added}; resolved={resolved}; "
            f"scheduled={result.scheduled_sessions}; status={result.status}"
        ),
    ))
    if horizon_days == 1:
        record_daily_planning_start(session, week_start)
    session.commit()
    return added
