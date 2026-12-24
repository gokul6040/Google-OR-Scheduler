"""The 2 AM copy from the Fixed Schedule, and holidays. Fictional data; nothing is sent."""

from datetime import date, timedelta
import json

import pytest
from sqlalchemy import func, select

from database.models import (
    Appointment, AppointmentStatus, CentreHoliday, Department, FixedScheduleEntry, Location, Patient, PatientAbsence,
    Therapist, TherapistAbsence, TreatmentRequirement,
)
from database.repository import load_daily_scheduling_problem
from flow_test.models import FlowInbox, FlowJob, FlowOffer, FlowSetting
from flow_test.service import FlowTest
from main_workflow import daily_plan
from scheduling.schedule_validator import validate_schedule
from services import fixed_copy, holidays

MONDAY = date(2026, 10, 19)


@pytest.fixture
def flow(tmp_path, legacy_flow_scenario):
    flow = FlowTest(f"sqlite:///{(tmp_path / 'copy.sqlite').as_posix()}", scenario=legacy_flow_scenario)
    flow.next_offer_date = lambda: MONDAY
    flow.send = lambda *_: pytest.fail("The night job must never send")
    FixedScheduleEntry.__table__.create(flow.engine, checkfirst=True)  # Made by the first save in the app.
    yield flow
    flow.engine.dispose()


def plans(flow):
    """The scenario's (child, clinician, therapy) lines, one clinician per slot."""
    with flow.sessions() as s:
        return [(r.patient_id, r.assigned_therapist_id, r.department_id, r.location_id or s.get(Therapist, r.assigned_therapist_id).location_id)
                for r in s.scalars(select(TreatmentRequirement).where(TreatmentRequirement.active.is_(True))
                                   .order_by(TreatmentRequirement.id))]


def entry(flow, child, doctor, therapy, centre, slot, *, weekday=0, start=date(2026, 10, 1), end=None):
    with flow.sessions.begin() as s:
        s.add(FixedScheduleEntry(location_id=centre, weekday=weekday, slot_index=slot, therapist_id=doctor, patient_id=child,
                                 department_id=therapy, start_date=start, end_date=end, created_by="t"))


def switch_on(flow, *centres):
    with flow.sessions.begin() as s:
        s.merge(FlowSetting(key=fixed_copy.SETTING_KEY, value=json.dumps(list(centres))))


def visits(flow, day=MONDAY):
    with flow.sessions() as s:
        return list(s.scalars(select(Appointment).where(Appointment.date == day).order_by(Appointment.slot_index, Appointment.id)))


def alert(flow, prefix):
    with flow.sessions() as s:
        return s.scalar(select(FlowInbox).where(FlowInbox.event_key.like(f"{prefix}%")))


def holiday(flow, centre=None, day=MONDAY, name="Pooja"):
    with flow.sessions.begin() as s:
        holidays.add_holiday(s, {"date": day.isoformat(), "name": name, "locationId": centre}, actor="t",
                             today=day - timedelta(days=3))


def test_a_centre_not_switched_on_is_planned_as_before(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["status"] == "SAVED" and "fixedSchedule" not in result
    assert {v.source for v in visits(flow)} == {"cp_sat"}


def test_the_copy_replaces_the_planner_once_and_queues_offers(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    entry(flow, child, doctor, therapy, centre, 1, weekday=1)  # Tuesday.
    entry(flow, child, doctor, therapy, centre, 2, start=MONDAY + timedelta(days=7))  # Starts next week.
    entry(flow, child, doctor, therapy, centre, 3, end=MONDAY - timedelta(days=7))  # Ended last week.
    switch_on(flow, centre)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["status"] == "SAVED" and result["added"] == 1 and result["offers"] == 1
    (visit,) = visits(flow)
    assert (visit.slot_index, visit.therapist_id, visit.source, visit.status) == (
        7, doctor, "fixed_schedule", AppointmentStatus.PENDING_CONFIRMATION)
    with flow.sessions() as s:
        assert s.scalar(select(func.count(FlowJob.id)).where(FlowJob.kind == "OFFER")) == 1
    assert daily_plan.plan_and_save(flow, MONDAY)["status"] == "ALREADY_SAVED"
    # Even without the day's marker, a centre's day is copied only once, so staff changes stay.
    with flow.sessions.begin() as s:
        s.delete(s.get(FlowSetting, daily_plan.MARKER))
        s.get(Appointment, visit.id).status = AppointmentStatus.CANCELLED_PATIENT
    again = daily_plan.plan_and_save(flow, MONDAY)
    assert again["status"] == "SAVED" and again["added"] == 0
    assert [v.status for v in visits(flow)] == [AppointmentStatus.CANCELLED_PATIENT]


def test_history_resets_to_the_copied_day(flow):
    from services.fixed_schedule import next_monday, today_ist
    from services.schedule_history import initial_plan, versions_for

    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    switch_on(flow, centre)
    day = next_monday(today_ist())  # History keeps recent days only.
    flow.next_offer_date = lambda: day
    daily_plan.plan_and_save(flow, day)
    with flow.sessions() as s:
        version = initial_plan(versions_for(s, day))
    assert version["kind"] == "night_plan" and "Fixed Schedule" in version["label"] and len(version["items"]) == 1


def test_back_to_back_slots_become_one_visit_and_pass_the_booking_checks(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    for slot in (0, 1, 7):
        entry(flow, child, doctor, therapy, centre, slot)
    switch_on(flow, centre)
    assert daily_plan.plan_and_save(flow, MONDAY)["offers"] == 1  # One message for the child's day.
    saved = visits(flow)
    assert saved[0].bundle_id == saved[1].bundle_id != saved[2].bundle_id
    with flow.sessions() as s:
        problem = load_daily_scheduling_problem(s, MONDAY)
    assert validate_schedule(problem, problem.pinned)[0] == []


def test_a_different_therapist_or_unplanned_therapy_is_copied_as_staff_decided(flow):
    lines = plans(flow)
    child, doctor, therapy, centre = lines[0]
    with flow.sessions.begin() as s:
        stand_in = Therapist(therapist_code="NEW", name="Stand In", department_id=therapy, location_id=centre)
        extra = Department(name="Music")
        s.add_all([stand_in, extra])
        s.flush()
        stand_in_id, extra_id = stand_in.id, extra.id
    entry(flow, child, stand_in_id, therapy, centre, 0)
    entry(flow, child, stand_in_id, extra_id, centre, 1)
    entry(flow, child, stand_in_id, extra_id, centre, 1, weekday=1)
    switch_on(flow, centre)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["added"] == 2 and result["offers"] == 1  # The checks accept both, so the offer is not held.
    flow.next_offer_date = lambda: MONDAY + timedelta(days=1)
    assert daily_plan.plan_and_save(flow, MONDAY + timedelta(days=1))["added"] == 1
    with flow.sessions() as s:  # The placeholder is reused, not repeated every week.
        assert s.scalar(select(func.count(TreatmentRequirement.id)).where(
            TreatmentRequirement.source_status == "ADMIN_RESERVATION_ONLY")) == 1


def test_absent_inactive_and_taken_slots_are_left_out_and_listed(flow):
    lines = plans(flow)
    first = lines[0]
    others = [line for line in lines if line[0] != first[0] and line[1] != first[1]]
    second = others[0]
    centre = first[3]
    with flow.sessions.begin() as s:
        kids = [Patient(patient_code=f"K{i}", name=f"Kid {i}", active=i != 0) for i in range(4)]
        doctors = [Therapist(therapist_code=f"T{i}", name=f"Therapist {i}", department_id=first[2], location_id=centre) for i in range(3)]
        s.add_all([*kids, *doctors])
        s.flush()
        s.add_all([PatientAbsence(patient_id=kids[1].id, date=MONDAY, full_day=True),
                   TherapistAbsence(therapist_id=doctors[1].id, date=MONDAY, full_day=False, start_slot=0, end_slot=2)])
        kid, doc = [k.id for k in kids], [d.id for d in doctors]
    entry(flow, kid[0], doc[0], first[2], centre, 0)   # Inactive child.
    entry(flow, kid[1], doc[0], first[2], centre, 1)   # Child away.
    entry(flow, kid[2], doc[1], first[2], centre, 1)   # Therapist away until 11:15.
    entry(flow, kid[2], doc[1], first[2], centre, 5)   # Therapist is back.
    entry(flow, kid[3], doc[2], first[2], centre, 6)   # Taken by a one-day staff booking.
    with flow.sessions.begin() as s:
        requirement = s.scalar(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == second[0]))
        s.add(Appointment(patient_id=second[0], treatment_requirement_id=requirement.id, therapist_id=doc[2],
                          department_id=first[2], location_id=centre, date=MONDAY, slot_index=6,
                          status=AppointmentStatus.CONFIRMED, source="admin_without_messaging"))
    switch_on(flow, centre)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["fixedSchedule"][0]["added"] == 1 and result["fixedSchedule"][0]["leftOut"] == 4
    assert [(v.patient_id, v.slot_index) for v in visits(flow) if v.source == "fixed_schedule"] == [(kid[2], 5)]
    text = alert(flow, "fixed-copy:").text
    for words in ("Kid 0, 9:00 AM, Therapist 0: the child is inactive", "Kid 1, 9:40 AM, Therapist 0: the child is absent",
                  "Kid 2, 9:40 AM, Therapist 1: the clinician is absent", "Kid 3, 1:55 PM, Therapist 2: the clinician already has"):
        assert words in text


def test_a_switched_on_centre_with_an_empty_day_warns_staff(flow):
    centre = plans(flow)[0][3]
    switch_on(flow, centre)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["added"] == 0 and visits(flow) == []
    assert "no slots on Mondays" in alert(flow, "fixed-copy:").text


def second_centre(flow):
    """Another centre that still depends on the planner."""
    with flow.sessions.begin() as s:
        centre, therapy = Location(name="Planner Centre", capacity=5), s.scalar(select(Department))
        s.add(centre)
        s.flush()
        doctor = Therapist(therapist_code="P1", name="Planned", department_id=therapy.id, location_id=centre.id)
        roster = [item["code"] for item in flow.scenario["patients"] if item["initial_roster"]]
        child = s.scalar(select(Patient).where(Patient.patient_code == roster[-1]))
        s.add(doctor)
        s.flush()
        for row in s.scalars(select(TreatmentRequirement).where(TreatmentRequirement.patient_id == child.id)):
            row.active = False
        s.add(TreatmentRequirement(patient_id=child.id, department_id=therapy.id, assigned_therapist_id=doctor.id,
                                   location_id=centre.id, sessions_per_week=6, sequence_order=0))
        return centre.id, child.id


def test_other_centres_are_still_planned_by_the_solver(flow):
    planner_centre, child = second_centre(flow)
    line = next(line for line in plans(flow) if line[0] != child)
    entry(flow, *line, 7)
    switch_on(flow, line[3])
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["status"] == "SAVED" and result["fixedSchedule"][0]["added"] == 1
    assert {(v.source, v.location_id) for v in visits(flow)} == {("fixed_schedule", line[3]), ("cp_sat", planner_centre)}


def test_a_planner_failure_keeps_the_copy_and_says_so(flow, monkeypatch):
    planner_centre, child = second_centre(flow)
    line = next(line for line in plans(flow) if line[0] != child)
    entry(flow, *line, 7)
    switch_on(flow, line[3])
    monkeypatch.setattr("main_workflow.service.MainWorkflow", lambda *_a, **_k: flow)
    monkeypatch.setattr("main_workflow.config.WorkflowConfig.from_environment", lambda: None)
    monkeypatch.setattr("sys.argv", ["daily_plan"])
    working = flow.preview_daily
    monkeypatch.setattr(flow, "preview_daily", lambda *a, **k: (_ for _ in ()).throw(ValueError("Search failed")))
    with pytest.raises(SystemExit):
        daily_plan.main()
    assert len(visits(flow)) == 1
    assert "incomplete" in alert(flow, "auto-plan:").reason and "1 visits were copied" in alert(flow, "auto-plan:").text
    monkeypatch.setattr(flow, "preview_daily", working)
    assert daily_plan.plan_and_save(flow, MONDAY)["status"] == "SAVED"  # The rerun plans the rest, copies nothing twice.
    assert sorted(v.source for v in visits(flow)) == ["cp_sat", "fixed_schedule"]


def test_a_failed_copy_saves_nothing(flow, monkeypatch):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    switch_on(flow, centre)
    monkeypatch.setattr(flow, "_publish", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("Zoho source needs reconciliation")))
    with pytest.raises(ValueError, match="reconciliation"):
        daily_plan.plan_and_save(flow, MONDAY)
    assert visits(flow) == []
    with flow.sessions() as s:
        assert fixed_copy.copied_centres(s, MONDAY) == set()


def test_a_rehearsal_reports_the_copy_and_saves_nothing(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    switch_on(flow, centre)
    assert fixed_copy.check_day(flow, MONDAY)["added"] == 1
    assert visits(flow) == []
    with flow.sessions() as s:
        assert s.scalar(select(func.count(FlowOffer.token))) == 0
    assert daily_plan.plan_and_save(flow, MONDAY)["added"] == 1


# ---------------------------------------------------------------------- holidays
@pytest.mark.parametrize("everywhere", [True, False])
def test_a_holiday_stops_the_copy_and_removing_it_in_time_allows_a_rerun(flow, everywhere):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    switch_on(flow, centre)
    holiday(flow, None if everywhere else centre)
    result = daily_plan.plan_and_save(flow, MONDAY)
    assert result["status"] == "SKIPPED" and "holiday" in result["reason"] and visits(flow) == []
    with flow.sessions.begin() as s:
        holidays.remove_holiday(s, s.scalar(select(CentreHoliday.id)), actor="t")
    assert daily_plan.plan_and_save(flow, MONDAY)["added"] == 1


def test_a_holiday_also_stops_the_planner_for_that_centre_only(flow):
    planner_centre, child = second_centre(flow)
    home = next(line for line in plans(flow) if line[0] != child)[3]
    holiday(flow, home)
    assert daily_plan.plan_and_save(flow, MONDAY)["status"] == "SAVED"
    assert {v.location_id for v in visits(flow)} == {planner_centre}


def test_a_holiday_added_after_a_preview_makes_the_preview_stale(flow):
    from dataclasses import replace

    result, _ = flow.preview_daily(MONDAY)
    day = replace(result, appointments=[a for a in result.appointments if a.date == MONDAY])
    holiday(flow)
    with pytest.raises(ValueError, match="fresh preview"):
        flow.save_calendar(day, MONDAY, expected_offer_on_save=True)


@pytest.mark.parametrize("all_centres", [False, True])
def test_confirm_holiday_closes_offers_but_preserves_weekly_slots(flow, all_centres):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    switch_on(flow, centre)
    daily_plan.plan_and_save(flow, MONDAY)
    body = {"date": MONDAY.isoformat(), "name": "Closure", "locationId": None if all_centres else centre}
    options = dict(actor="staff", today=MONDAY - timedelta(days=1), flow=flow)
    with flow.sessions.begin() as s:
        preview = holidays.add_holiday(s, body, **options)
        assert preview["sessions"] == 1 and not holidays.holidays_on(s, MONDAY)
        job = s.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
        assert job.status != "OBSOLETE"
        s.add(FlowJob(kind="OFFER", status="SENT", event_key="sent", payload=job.payload))
        s.add(FlowJob(kind="OFFER", status="QUEUED", event_key="reminder", payload=job.payload))
        s.scalar(select(Appointment)).status = AppointmentStatus.CONFIRMED
    with flow.sessions.begin() as s:
        with pytest.raises(ValueError, match="Bookings changed"):
            holidays.add_holiday(s, dict(body, confirmCancellation=preview["key"]), **options)
        assert not holidays.holidays_on(s, MONDAY)
        fresh = holidays.add_holiday(s, body, **options)
        holidays.add_holiday(s, dict(body, confirmCancellation=fresh["key"]), **options)
    with flow.sessions() as s:
        assert s.scalar(select(FlowOffer)).state == "CLOSED"
        assert sorted(s.scalars(select(FlowJob.status).where(FlowJob.kind == "OFFER"))) == [
            "OBSOLETE", "OBSOLETE", "SENT"]
        assert s.scalar(select(FixedScheduleEntry)).slot_index == 7
        assert s.scalar(select(Appointment)).status == AppointmentStatus.CANCELLED_OTHER


def test_holiday_rules_and_visits_already_saved(flow):
    daily_plan.plan_and_save(flow, MONDAY)
    centre = visits(flow)[0].location_id
    today = MONDAY - timedelta(days=3)
    body = {"date": MONDAY.isoformat(), "name": "Closure", "locationId": centre}
    with flow.sessions.begin() as s:
        preview = holidays.add_holiday(s, body, actor="t", today=today)
        assert preview["sessions"] == sum(v.location_id == centre for v in visits(flow))
        holidays.add_holiday(s, dict(body, confirmCancellation=preview["key"]), actor="t", today=today, flow=flow)
    with flow.sessions() as s:
        (row,) = holidays.overview(s, today=today)["holidays"]
        assert row["visits"] == 0 and row["date"] == MONDAY.isoformat()
        assert all((v.status == AppointmentStatus.CANCELLED_OTHER) == (v.location_id == centre) for v in visits(flow))
        good = {"date": "2026-10-26", "name": "Dussehra", "locationId": None}
        for change, words in (({"date": MONDAY.isoformat(), "locationId": centre}, "already closed"), ({"date": today.isoformat()}, "after today"),
                              ({"date": "2026-10-25"}, "Sundays"), ({"name": "  "}, "name"), ({"locationId": 9999}, "active centre"),
                              ({"date": "x"}, "date"), ({"date": "2035-01-01"}, "5 years")):
            with pytest.raises(ValueError, match=words):
                holidays.add_holiday(s, {**good, **change}, actor="t", today=today)
        with pytest.raises(ValueError, match="already removed"):
            holidays.remove_holiday(s, 999, actor="t")


def test_an_older_store_gets_the_holiday_table_on_first_save(flow):
    with flow.sessions() as s:
        assert not holidays.table_present(s)
        assert holidays.overview(s)["holidays"] == [] and holidays.closed_centres(s, MONDAY) == {}
    holiday(flow)
    with flow.sessions() as s:
        assert set(holidays.closed_centres(s, MONDAY).values()) == {"Pooja"}


def test_adding_a_visit_by_hand_on_a_holiday_warns(flow):
    from services.admin_reservation_service import EmptySlot, preview_empty_slot

    child, doctor, therapy, centre = plans(flow)[0]
    holiday(flow, centre)
    with flow.sessions() as s:
        preview = preview_empty_slot(s, EmptySlot(MONDAY, 7, doctor, therapy, centre), child)
    assert "CENTRE_HOLIDAY" in {warning["code"] for warning in preview["warnings"]}


# ---------------------------------------------------------------------- On/Off per centre
def at(day, hour):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime(day.year, day.month, day.day, hour, 30, tzinfo=ZoneInfo("Asia/Kolkata"))


def switch(flow, centre, on, now):
    with flow.sessions.begin() as s:
        fixed_copy.switch_centre(s, centre, on, actor="t", now=now)


def test_staged_activation_keeps_the_previous_saturday_with_the_planner(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7, start=MONDAY)
    saturday = MONDAY - timedelta(days=2)
    now = at(MONDAY - timedelta(days=4), 18)
    with flow.sessions.begin() as s:
        fixed_copy.switch_centre(s, centre, True, actor="test", now=now, start_on=MONDAY)
    with flow.sessions() as s:
        assert centre not in fixed_copy.not_planned(s, saturday)
        assert centre in fixed_copy.not_planned(s, MONDAY)
    assert fixed_copy.copy_day(flow, saturday) is None
    assert fixed_copy.copy_day(flow, MONDAY)["added"] == 1
    switch(flow, centre, False, now)
    with flow.sessions() as s:
        assert fixed_copy.activation_date(s, centre) is None


def test_turning_a_centre_on_and_off_changes_who_makes_the_day(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7)
    now = at(MONDAY - timedelta(days=2), 12)  # Saturday noon: the next run makes Monday.
    switch(flow, centre, True, now)
    switch(flow, centre, True, now)  # Pressing it twice changes nothing more.
    assert daily_plan.plan_and_save(flow, MONDAY)["fixedSchedule"][0]["added"] == 1
    switch(flow, centre, False, now)
    tuesday = MONDAY + timedelta(days=1)
    flow.next_offer_date = lambda: tuesday
    daily_plan.plan_and_save(flow, tuesday)
    assert {v.source for v in visits(flow, tuesday)} == {"cp_sat"} and len(visits(flow)) == 1  # Monday is kept.
    from database.models import AuditLog
    with flow.sessions() as s:
        assert s.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "fixed_schedule_switched")) == 2


def test_the_coming_days_start_with_the_next_run_and_show_empty_days_and_holidays(flow):
    child, doctor, therapy, centre = plans(flow)[0]
    entry(flow, child, doctor, therapy, centre, 7, start=MONDAY)
    entry(flow, child, doctor, therapy, centre, 1, weekday=1, start=MONDAY, end=MONDAY)
    holiday(flow, centre, MONDAY + timedelta(days=2))
    with flow.sessions() as s:
        after_run = fixed_copy.next_days(s, centre, at(MONDAY - timedelta(days=4), 12))  # Thursday noon.
        before_run = fixed_copy.next_days(s, centre, at(MONDAY - timedelta(days=4), 1))
    assert [d["date"] for d in after_run] == ["2026-10-17", "2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23"]
    assert [d["slots"] for d in after_run] == [0, 1, 0, 0, 0, 0] and after_run[3]["holiday"] == "Pooja"
    assert before_run[0]["date"] == "2026-10-16"


def test_an_empty_timetable_or_unknown_centre_cannot_be_turned_on(flow):
    centre, now = plans(flow)[0][3], at(MONDAY - timedelta(days=2), 12)
    for values, words in (((centre, True), "no slots"), ((9999, True), "active centre"), ((centre, "yes"), "on or off")):
        with pytest.raises(ValueError, match=words):
            switch(flow, *values, now)
    switch(flow, centre, False, now)
    with flow.sessions() as s:
        assert fixed_copy.fixed_centres(s) == set()
