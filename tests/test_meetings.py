from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select

from config import SolverSettings
from database.models import Appointment, AppointmentStatus, CentreMeeting, Department, Location, Patient, Therapist, TreatmentRequirement
from database.repository import limit_new_bookings_to_day, load_daily_scheduling_problem, save_proposed_schedule
from scheduling.cp_sat_scheduler import generate_weekly_schedule
from scheduling.rules import placement_rejection_reason
from scheduling.slot_config import encode_slot
from scheduling.types import BundleItem, TherapyBundle, meeting_blocks_slot
from services.admin_reservation_service import EmptySlot, preview_empty_slot
from services.meeting_service import change_meeting, load_meeting_slots, meetings_overview
from services.shift_service import assign_shift, save_shift
from services.visit_move import DayPlan


MONDAY = date(2027, 1, 4)
MEETING_SLOT = 5  # 13:15–13:55 in the Regular Shift.


@pytest.fixture
def roster(db_session):
    session = db_session
    centres = [Location(name=name, capacity=6) for name in ("Centre A", "Centre B")]
    department = Department(name="OT")
    session.add_all([*centres, department])
    session.flush()
    requirements = []
    for index, centre in enumerate((centres[0], centres[0], centres[1])):
        doctor = Therapist(therapist_code=f"D{index}", name=f"Doctor {index}",
                           department_id=department.id, location_id=centre.id)
        patient = Patient(patient_code=f"P{index}", name=f"Child {index}")
        session.add_all([doctor, patient])
        session.flush()
        requirements.append(TreatmentRequirement(
            patient_id=patient.id, department_id=department.id, assigned_therapist_id=doctor.id,
            location_id=centre.id, sessions_per_week=1, sequence_order=0,
        ))
    session.add_all(requirements)
    session.commit()
    return session, centres, requirements


def set_meeting(session, centre, *, slot=MEETING_SLOT, weekday=0, remove=False):
    change_meeting(session, centre.id, weekday, slot, remove=remove, actor="test")
    session.commit()


def generate_for_slot(session, day):
    problem = load_daily_scheduling_problem(session, day)
    limit_new_bookings_to_day(problem, day)
    problem.patient_availability = {key for key in problem.patient_availability if key[2] == MEETING_SLOT}
    return generate_weekly_schedule(problem, settings=SolverSettings(max_time_seconds=5))


def test_weekly_meeting_blocks_all_shifts_at_one_centre_only(roster):
    session, (centre, other), requirements = roster
    shift = save_shift(session, location_id=centre.id, name="Afternoon", actor="test", activate=True,
                       items=[{"kind": "session", "start": "13:15", "end": "13:55"},
                              {"kind": "session", "start": "13:55", "end": "14:35"}])
    assign_shift(session, [requirements[1].assigned_therapist_id], shift["shift"]["id"], "test")
    set_meeting(session, centre)

    for day in (MONDAY, MONDAY + timedelta(days=7)):
        result = generate_for_slot(session, day)
        assert [(item.location_id, item.slot_index) for item in result.appointments] == [(other.id, MEETING_SLOT)]
        assert all("CENTRE_MEETING" in (item.reason, *item.secondary_reasons) for item in result.unmet)
    assert len(generate_for_slot(session, MONDAY + timedelta(days=1)).appointments) == 3
    set_meeting(session, centre, remove=True)
    assert len(generate_for_slot(session, MONDAY).appointments) == 3


def test_meeting_requires_a_real_slot_and_supports_safe_retries(roster):
    session, (centre, _), _ = roster
    invalid = encode_slot(time(12, 35), time(13, 15))  # Lunch on the only shift.
    with pytest.raises(ValueError, match="current shifts"):
        set_meeting(session, centre, slot=invalid)
    with pytest.raises(ValueError, match="Monday to Saturday"):
        set_meeting(session, centre, weekday=6)
    assert not load_meeting_slots(session)
    set_meeting(session, centre, weekday=5, slot=0)
    set_meeting(session, centre, weekday=5, slot=0)
    set_meeting(session, centre, weekday=5, slot=1)
    overview = meetings_overview(session, centre.id)
    assert [(item["weekday"], item["slot"]) for item in overview["meetings"]] == [(5, 0), (5, 1)]
    assert meeting_blocks_slot(load_meeting_slots(session), centre.id, 5, encode_slot(time(9, 30), time(9, 50)))
    assert not meeting_blocks_slot(load_meeting_slots(session), centre.id, 5, 2)


def test_meeting_preserves_saved_visits_and_rejects_stale_previews_and_new_bookings(roster):
    session, (centre, _), (requirement, _, _) = roster
    stale = generate_for_slot(session, MONDAY)
    existing = Appointment(patient_id=requirement.patient_id, treatment_requirement_id=requirement.id,
                           therapist_id=requirement.assigned_therapist_id, department_id=requirement.department_id,
                           location_id=centre.id, date=MONDAY, slot_index=MEETING_SLOT,
                           status=AppointmentStatus.CONFIRMED, source="test")
    session.add(existing)
    session.commit()
    set_meeting(session, centre)

    overview = meetings_overview(session, centre.id, today=MONDAY)
    assert overview["meetings"][0]["conflictCount"] == 1
    assert overview["meetings"][0]["firstConflictDate"] == MONDAY.isoformat()
    result = generate_for_slot(session, MONDAY)
    assert not any(result.validation.values())
    assert any(item.location_id == centre.id and item.status == "CONFIRMED" for item in result.appointments)
    with pytest.raises(ValueError, match="fresh preview"):
        save_proposed_schedule(session, stale, MONDAY, 1)
    assert list(session.scalars(select(Appointment))) == [existing]

    opening = EmptySlot(MONDAY, MEETING_SLOT, requirement.assigned_therapist_id, requirement.department_id, centre.id)
    with pytest.raises(ValueError, match="centre meeting"):
        preview_empty_slot(session, opening, requirement.patient_id)
    set_meeting(session, centre, slot=0)
    plan = DayPlan(session, MONDAY, now=datetime.combine(MONDAY, time(1), timezone.utc))
    assert plan.check({existing.id: (0, None)}) == ["that slot is reserved for a centre meeting"]


def test_existing_store_creates_the_meeting_table_on_first_save(roster):
    session, (centre, _), _ = roster
    CentreMeeting.__table__.drop(session.connection())
    session.commit()
    assert meetings_overview(session, centre.id)["meetings"] == []
    set_meeting(session, centre)
    assert load_meeting_slots(session) == {(centre.id, 0): frozenset({MEETING_SLOT})}


def test_second_therapy_in_a_visit_cannot_run_during_a_meeting(roster):
    session, (centre, _), (first, second, _) = roster
    set_meeting(session, centre, slot=6)
    problem = load_daily_scheduling_problem(session, MONDAY)
    bundle = TherapyBundle("multi-therapy", first.patient_id, 0, tuple(
        BundleItem(item.id, item.department_id, item.assigned_therapist_id, centre.id)
        for item in (first, second)
    ))
    assert placement_rejection_reason(problem, bundle, 0, MEETING_SLOT) == "CENTRE_MEETING"
