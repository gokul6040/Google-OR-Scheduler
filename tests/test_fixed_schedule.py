from datetime import date

import pytest
from sqlalchemy import select

from database.models import (
    Appointment, AuditLog, CentreMeeting, Department, FixedScheduleEntry, Location, Patient, Therapist,
    TreatmentRequirement,
)
from scheduling.slot_config import SLOTS
from services.fixed_schedule import check_change, next_monday, overview, save_change


TODAY = date(2026, 12, 23)  # Wednesday
START = "2026-12-28"  # The next Monday.


@pytest.fixture
def clinic(db_session):
    s = db_session
    centre, other = Location(name="Centre A", capacity=6), Location(name="Centre B", capacity=6)
    ot, speech = Department(name="OT"), Department(name="Speech")
    s.add_all([centre, other, ot, speech])
    s.flush()
    doctors = [Therapist(therapist_code=f"D{i}", name=f"Doctor {i}", department_id=d.id, location_id=c.id)
               for i, (d, c) in enumerate(((ot, centre), (speech, centre), (ot, other)))]
    children = [Patient(patient_code=f"P{i}", name=f"Child {i}") for i in range(3)]
    s.add_all([*doctors, *children])
    s.flush()
    for child in children[:2]:
        for department, doctor in ((ot, doctors[0]), (speech, doctors[1])):
            s.add(TreatmentRequirement(patient_id=child.id, department_id=department.id, location_id=centre.id,
                                       assigned_therapist_id=doctor.id, sessions_per_week=1, sequence_order=0))
    s.commit()

    class Clinic:
        session = s

        @staticmethod
        def body(action="add", start=START, **values):
            return {"action": action, "locationId": centre.id, "startDate": start, **values}

        def add(self, child=0, doctor=0, slot=0, weekday=0, start=START, save=True, **values):
            body = self.body(start=start, patientId=children[child].id, therapistId=doctors[doctor].id,
                             slot=slot, weekday=weekday, **values)
            return self.save(body) if save else check_change(s, body, today=TODAY)

        def save(self, body):
            if body["action"] == "remove":
                body["removalVersion"] = check_change(s, body, today=TODAY)["removalVersion"]
            result = save_change(s, body, actor="tester", today=TODAY)
            s.commit()
            return result

        def view(self, start=START, location=None):
            return overview(s, (location or centre).id, start, today=TODAY)

        def last_id(self):
            return s.scalar(select(FixedScheduleEntry.id).order_by(FixedScheduleEntry.id.desc()))

    clinic = Clinic()
    clinic.centre, clinic.other, clinic.doctors, clinic.children = centre, other, doctors, children
    clinic.ot, clinic.speech = ot, speech
    return clinic


def codes(result):
    return {problem["code"] for problem in result["problems"]}


def slots(view):
    return [(e["patientName"], e["weekday"], e["slot"]) for e in view["entries"]]


def test_an_added_child_repeats_every_week_and_creates_no_visits(clinic):
    assert next_monday(TODAY).isoformat() == START
    assert overview(clinic.session, clinic.centre.id, None, today=TODAY)["startDate"] == START
    result = clinic.add(weekday=2)
    assert result["problems"] == [] and result["firstDate"] == "2026-12-30"
    for start in (START, "2027-01-04", "2027-06-07"):
        assert slots(clinic.view(start)) == [("Child 0", 2, 0)]
    clinic.add(child=1, start="2027-01-04")
    assert slots(clinic.view()) == [("Child 0", 2, 0)]
    assert [(e["patientName"], e["startDate"]) for e in clinic.view()["upcoming"]] == [("Child 1", "2027-01-04")]
    assert slots(clinic.view(location=clinic.other)) == []
    assert clinic.session.scalar(select(Appointment.id)) is None
    assert clinic.session.scalar(select(AuditLog.user).where(AuditLog.action == "fixed_schedule_add")) == "tester"


@pytest.mark.parametrize("child, doctor, code, words", [
    (1, 0, "THERAPIST_BOOKED", "Doctor 0 already has Child 0 on Monday at 9:"),
    (0, 1, "CHILD_BOOKED", "Child 0 is already with Doctor 0 on Monday at 9:"),
])
def test_double_booking_is_blocked_before_and_at_save(clinic, child, doctor, code, words):
    clinic.add()
    checked = clinic.add(child=child, doctor=doctor, save=False)
    assert checked["blocked"] and code in codes(checked)
    assert any(p["message"].startswith(words) for p in checked["problems"])
    with pytest.raises(ValueError, match="already"):
        clinic.add(child=child, doctor=doctor)
    assert len(clinic.view()["entries"]) == 1


def test_double_booking_counts_other_centres_and_later_start_dates(clinic):
    clinic.add(start="2027-02-01")
    earlier = clinic.add(child=1, save=False)
    assert earlier["blocked"] and "from 1 Feb 2027" in earlier["problems"][0]["message"]
    body = {"action": "add", "locationId": clinic.other.id, "startDate": "2027-02-01", "weekday": 0, "slot": 0,
            "patientId": clinic.children[0].id, "therapistId": clinic.doctors[2].id}
    assert "CHILD_BOOKED" in codes(check_change(clinic.session, body, today=TODAY))


def test_inactive_and_unknown_people_are_blocked(clinic):
    clinic.children[0].active = False
    clinic.doctors[1].active = False
    clinic.session.commit()
    assert codes(clinic.add(save=False)) >= {"CHILD_INACTIVE"}
    assert codes(clinic.add(child=1, doctor=1, save=False)) >= {"THERAPIST_INACTIVE"}
    assert "THERAPIST_OTHER_CENTRE" in codes(clinic.add(child=1, doctor=2, save=False))
    for missing in ("patientId", "therapistId"):
        body = clinic.body(weekday=0, slot=0, patientId=clinic.children[1].id, therapistId=clinic.doctors[0].id)
        with pytest.raises(ValueError, match="not in the app"):
            check_change(clinic.session, {**body, missing: 99999}, today=TODAY)


def test_centre_meetings_are_blocked(clinic):
    clinic.session.add(CentreMeeting(location_id=clinic.centre.id, weekday=0, slot_index=0))
    clinic.session.commit()
    assert "CENTRE_MEETING" in codes(clinic.add(save=False))
    assert not clinic.add(weekday=1, save=False)["blocked"]


def test_plan_differences_warn_but_still_save(clinic):
    clinic.session.add(TreatmentRequirement(
        patient_id=clinic.children[2].id, department_id=clinic.speech.id, location_id=clinic.other.id,
        assigned_therapist_id=clinic.doctors[2].id, sessions_per_week=1, sequence_order=0))
    clinic.session.commit()
    result = clinic.add(child=2, doctor=1)
    assert not result["blocked"] and codes(result) == {"THERAPIST_MISMATCH", "CENTRE_MISMATCH"}
    entry = clinic.view()["entries"][0]
    assert codes(entry) == {"THERAPIST_MISMATCH", "CENTRE_MISMATCH"}
    assert codes(clinic.add(child=2, doctor=0, slot=1, save=False)) == {"THERAPY_NOT_IN_PLAN"}


def test_session_counts_are_not_issues_but_a_missing_plan_is(clinic):
    clinic.add()
    assert codes(clinic.add(weekday=3)) == set()  # Twice a week; the plan says once.
    assert clinic.view()["issues"] == []
    assert codes(clinic.add(child=2, slot=1)) == {"NO_ACTIVE_PLAN"}
    assert [(i["code"], i["child"]) for i in clinic.view()["issues"]] == [("NO_ACTIVE_PLAN", "Child 2")]


def test_shift_and_working_day_differences_warn(clinic):
    from flow_test.models import FlowSetting
    from services.shift_service import create_shift_tables, save_shift
    from services.therapist_work_days import set_work_days

    connection = clinic.session.connection()
    FlowSetting.__table__.create(connection, checkfirst=True)
    create_shift_tables(connection)
    set_work_days(clinic.session, clinic.doctors[0].id, [1], "tester")
    clinic.session.commit()
    assert codes(clinic.add()) == {"DAY_OFF"}  # Said while adding, not listed afterwards.
    assert clinic.view()["issues"] == [] and clinic.view()["entries"][0]["problems"] == []
    save_shift(clinic.session, location_id=clinic.centre.id, name="Late", actor="tester", activate=True, items=[
        {"kind": "session", "start": f"{SLOTS[-1].start_time:%H:%M}", "end": f"{SLOTS[-1].end_time:%H:%M}"}])
    from services.shift_service import Shift, assign_shift
    late = clinic.session.scalar(select(Shift.id).where(Shift.name == "Late"))
    assign_shift(clinic.session, [clinic.doctors[0].id], late, "tester")
    clinic.session.commit()
    assert codes(clinic.add(weekday=1, save=False)) == {"OUTSIDE_SHIFT"}


def test_a_school_child_left_out_of_daily_planning_is_not_an_issue(clinic):
    from flow_test.models import FlowSetting
    from services.school_children_schedule import not_in_schedule_ids, set_in_schedule

    FlowSetting.__table__.create(clinic.session.connection(), checkfirst=True)
    clinic.children[0].name = "Child 0 SCHOOL"
    clinic.session.flush()
    set_in_schedule(clinic.session, clinic.children[0].id, False, "tester")
    clinic.session.commit()
    assert clinic.children[0].id in not_in_schedule_ids(clinic.session)
    assert clinic.add()["problems"] == [] and clinic.view()["issues"] == []


def test_problems_that_appear_later_are_listed(clinic):
    clinic.add()
    clinic.children[0].active = False
    clinic.session.commit()
    view = clinic.view()
    assert [i["code"] for i in view["issues"]] == ["CHILD_INACTIVE"]
    assert view["issues"][0]["level"] == "block" and view["entries"][0]["problems"]


def test_moving_from_a_later_week_keeps_the_earlier_weeks(clinic):
    clinic.add()
    clinic.save(clinic.body("move", start="2027-01-11", entryId=clinic.last_id(), weekday=4, slot=2,
                            therapistId=clinic.doctors[0].id))
    before, after = clinic.view("2027-01-04"), clinic.view("2027-01-11")
    assert slots(before) == [("Child 0", 0, 0)] and before["entries"][0]["endDate"] == "2027-01-04"
    assert slots(after) == [("Child 0", 4, 2)] and after["entries"][0]["startDate"] == "2027-01-15"
    # The old slot is free again from the move date, but not before it.
    assert not clinic.add(child=1, start="2027-01-11", save=False)["blocked"]
    assert clinic.add(child=1, save=False)["blocked"]


def test_a_change_from_the_first_week_leaves_no_leftover_row(clinic):
    clinic.add()
    clinic.save(clinic.body("move", entryId=clinic.last_id(), weekday=0, slot=1, therapistId=clinic.doctors[0].id))
    assert slots(clinic.view()) == [("Child 0", 0, 1)]
    clinic.save(clinic.body("remove", entryId=clinic.last_id()))
    assert clinic.session.scalar(select(FixedScheduleEntry.id)) is None


def test_a_child_can_move_into_a_session_beside_their_own(clinic):
    clinic.add()
    body = clinic.body("move", entryId=clinic.last_id(), weekday=0, slot=0, therapistId=clinic.doctors[1].id)
    checked = check_change(clinic.session, body, today=TODAY)
    assert not checked["blocked"]
    with pytest.raises(ValueError, match="already has this slot"):
        check_change(clinic.session, {**body, "therapistId": clinic.doctors[0].id}, today=TODAY)


def test_replacing_a_child_uses_the_new_childs_plan(clinic):
    clinic.add()
    result = clinic.save(clinic.body("replace", start="2027-01-04", entryId=clinic.last_id(),
                                     patientId=clinic.children[1].id))
    assert result["problems"] == [] and result["to"]["therapy"] == "OT"
    assert slots(clinic.view()) == [("Child 0", 0, 0)]
    assert slots(clinic.view("2027-01-04")) == [("Child 1", 0, 0)]


def test_stale_and_invalid_requests_are_refused(clinic):
    clinic.add()
    entry = clinic.last_id()
    clinic.save(clinic.body("remove", entryId=entry))
    with pytest.raises(ValueError, match="Refresh"):
        clinic.save(clinic.body("remove", entryId=entry))
    for values, words in (({"start": "2026-12-23"}, "after today"), ({"start": "soon"}, "start date"),
                          ({"start": "2030-01-01"}, "next year"), ({"weekday": 6}, "Monday to Saturday"),
                          ({"slot": 77}, "session times"), ({"departmentId": 999}, "therapy")):
        with pytest.raises(ValueError, match=words):
            clinic.add(**values)


def test_an_older_store_gets_the_table_on_the_first_save(clinic):
    FixedScheduleEntry.__table__.drop(clinic.session.connection())
    clinic.session.commit()
    assert clinic.view()["entries"] == []
    assert not clinic.add(save=False)["blocked"]
    clinic.add()
    assert slots(clinic.view()) == [("Child 0", 0, 0)]
