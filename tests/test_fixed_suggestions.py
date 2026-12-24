from datetime import date
import json

import pytest
from sqlalchemy import func, select

from database.models import CentreMeeting, Department, FixedScheduleEntry, Location, Patient, Therapist, TreatmentRequirement
from services import move_ai
from services.fixed_schedule import overview, save_change
from services.fixed_suggestions import accept, back_to_back, suggestions

TODAY = date(2026, 12, 23)
START = "2026-12-28"
SETTINGS = {**move_ai.config(), "key": "test"}
OFF = {**move_ai.config(), "key": ""}


@pytest.fixture
def clinic(db_session):
    """Child N needs B, F and G; the other children fill the clinicians as each test asks."""
    s = db_session
    centre, other = Location(name="Centre A", capacity=6), Location(name="Centre B", capacity=6)
    s.add_all([centre, other])
    s.flush()
    therapies = {name: Department(name=name) for name in "BFG"}
    s.add_all(therapies.values())
    s.flush()
    doctors = {name: Therapist(therapist_code=f"D{name}", name=f"Doctor {name}", department_id=d.id, location_id=centre.id)
               for name, d in therapies.items()}
    children = {name: Patient(patient_code=f"EIC/{name}", name=f"Child {name}") for name in "NMPQ"}
    s.add_all([*doctors.values(), *children.values()])
    s.flush()
    for child, needs in {"N": "BFG", "M": "F", "P": "G", "Q": "FG"}.items():
        for order, name in enumerate(needs):
            s.add(TreatmentRequirement(patient_id=children[child].id, department_id=therapies[name].id,
                                       location_id=centre.id, assigned_therapist_id=doctors[name].id,
                                       sessions_per_week=1, sequence_order=order))
    s.commit()

    class Clinic:
        session = s

        def add(self, child, doctor, slot, weekday=0, start=START):
            saved = save_change(s, {"action": "add", "locationId": centre.id, "startDate": start, "weekday": weekday,
                                    "slot": slot, "therapistId": doctors[doctor].id, "patientId": children[child].id},
                                actor="t", today=TODAY)
            s.commit()
            return saved["entryId"]

        def fill(self, doctor, slots, weekdays=range(6)):
            """Book a clinician with extra children so those sessions are not free."""
            for weekday in weekdays:
                for slot in slots:
                    extra = Patient(patient_code=f"X{doctor}{weekday}{slot}", name=f"Extra {doctor}{weekday}{slot}")
                    s.add(extra)
                    s.flush()
                    s.add(FixedScheduleEntry(location_id=centre.id, weekday=weekday, slot_index=slot, created_by="t",
                                             therapist_id=doctors[doctor].id, patient_id=extra.id,
                                             department_id=therapies[doctor].id, start_date=date(2026, 12, 28)))
            s.commit()

        def body(self, entry, **extra):
            return {"locationId": centre.id, "startDate": START, "entryId": entry, **extra}

        def suggest(self, entry):
            return suggestions(s, self.body(entry), today=TODAY)

        def plan(self, entry, **extra):
            return back_to_back(s, self.body(entry), today=TODAY, **{"settings": OFF, **extra})

        def accept(self, entry, option):
            result = accept(s, self.body(entry, adds=option["adds"], moves=option["moves"]), actor="t", today=TODAY)
            s.commit()
            return result

        def times(self, child, start=START):
            view = overview(s, centre.id, start, today=TODAY)
            return sorted((e["weekday"], e["slot"], e["therapist"][-1]) for e in view["entries"]
                          if e["patientName"] == f"Child {child}")

    clinic = Clinic()
    clinic.centre, clinic.other, clinic.doctors, clinic.children, clinic.therapies = (
        centre, other, doctors, children, therapies)
    return clinic


def slots_of(found, therapy):
    return [(slot["weekday"], slot["slot"]) for need in found["needs"] if need["therapy"] == therapy
            for slot in need["slots"]]


def test_free_slots_list_only_what_is_open_for_the_other_therapies(clinic):
    clinic.fill("F", [0, 1, 2, 3, 4, 6, 7, 8, 9], weekdays=[0])
    clinic.fill("F", range(10), weekdays=[1, 2, 3, 4])
    clinic.session.add(CentreMeeting(location_id=clinic.centre.id, weekday=5, slot_index=0))
    clinic.session.commit()
    found = clinic.suggest(clinic.add("N", "B", 0))
    assert [need["therapy"] for need in found["needs"]] == ["F", "G"]
    assert slots_of(found, "F") == [(0, 5), *((5, slot) for slot in range(1, 10))]
    assert (0, 0) not in slots_of(found, "G") and (0, 1) in slots_of(found, "G")  # 9:00 Monday is the child's own.


def test_free_slots_respect_working_days_and_inactive_clinicians(clinic):
    from flow_test.models import FlowSetting
    from services.therapist_work_days import set_work_days

    FlowSetting.__table__.create(clinic.session.connection(), checkfirst=True)
    set_work_days(clinic.session, clinic.doctors["F"].id, [3], "t")
    clinic.doctors["G"].active = False
    clinic.session.commit()
    found = clinic.suggest(clinic.add("N", "B", 0))
    assert {weekday for weekday, _ in slots_of(found, "F")} == {3}
    assert slots_of(found, "G") == [] and found["needs"][1]["unavailable"] == ["Doctor G"]
    assert found["together"] is None and not found["canPlan"] and "isn’t possible" in found["note"]


def test_back_to_back_with_nobody_moving_comes_at_once(clinic):
    entry = clinic.add("N", "B", 0)
    found = clinic.suggest(entry)
    assert not found["canPlan"] and found["together"]["families"] == []
    clinic.accept(entry, found["together"])
    assert [(day, slot) for day, slot, _ in clinic.times("N")] == [(0, 0), (0, 1), (0, 2)]


def test_a_break_that_is_not_lunch_keeps_the_visit_together_but_lunch_does_not(clinic):
    entry = clinic.add("N", "B", 4)  # 11:55, the last session before lunch.
    option = clinic.suggest(entry)["together"]
    assert [slot for _, slot, _ in sorted((a["weekday"], a["slot"], 0) for a in option["adds"])] == [2, 3]


def crowded(clinic):
    """9:40 with F is Child M and 10:35 with G is Child P; F is otherwise free only at 14:35, G at 15:30."""
    clinic.fill("F", [0, 2, 3, 4, 5, 6, 8, 9], weekdays=[0])
    clinic.fill("G", [0, 1, 3, 4, 5, 6, 7, 9], weekdays=[0])
    clinic.add("M", "F", 1)
    clinic.add("P", "G", 2)
    return clinic.add("N", "B", 0)


def test_the_solver_moves_the_fewest_children_and_everything_is_saved_together(clinic):
    entry = crowded(clinic)
    found = clinic.suggest(entry)
    assert found["together"] is None and found["canPlan"]
    (option,) = clinic.plan(entry)["options"]
    assert option["planner"] == "solver" and len(option["families"]) == 2
    result = clinic.accept(entry, option)
    assert result["moved"] == sorted(family["child"] for family in option["families"])
    assert [(day, slot) for day, slot, _ in clinic.times("N")] == [(0, 0), (0, 1), (0, 2)]
    assert {doctor for _, _, doctor in clinic.times("N")} == set("BFG")
    assert all(i["level"] != "block" for i in overview(clinic.session, clinic.centre.id, START, today=TODAY)["issues"])


def test_another_childs_visit_is_never_broken_up(clinic):
    clinic.fill("F", [0, 2, 3, 4, 5, 6, 8, 9], weekdays=[0])
    clinic.fill("G", [0, 1, 3, 4, 5, 6, 7, 9], weekdays=[0])
    clinic.add("Q", "F", 1)
    second = clinic.add("Q", "G", 2)
    entry = clinic.add("N", "B", 0)
    # Q can only go to 14:35 + 15:30, which is across a short break and still one visit.
    (option,) = clinic.plan(entry)["options"]
    assert len(option["families"]) == 1 and len(option["families"][0]["sessions"]) == 2
    split = {"adds": option["adds"], "moves": [m for m in option["moves"] if m["entryId"] != second]}
    with pytest.raises(ValueError, match="can no longer be saved"):
        clinic.accept(entry, split)


def ai(*replies):
    sent = []

    def transport(messages, _timeout):
        sent.append(json.dumps(messages))
        reply = replies[min(len(sent), len(replies)) - 1]
        return {"choices": [{"message": reply if "tool_calls" in reply else
                             {"role": "assistant", "content": json.dumps(reply)}}]}
    return transport, sent


def idea(view_text, m="14:35", p="15:30"):
    """A plan naming the visits by the labels the AI was given."""
    visits = {line.split(" ")[0]: line for line in json.loads(json.loads(view_text)[1]["content"])["visits"]}
    f = next(key for key, line in visits.items() if "): 09:40 F with Doctor F" in line)
    g = next(key for key, line in visits.items() if "): 10:35 G with Doctor G" in line)
    return {"plans": [{"place": [{"therapy": "F", "therapist": "Doctor F", "time": "09:40"},
                                 {"therapy": "G", "therapist": "Doctor G", "time": "10:35"}],
                       "moves": [{"visit": f, "start": m}, {"visit": g, "start": p}], "reason": "C1 gets one visit."}]}


def test_the_ai_plan_is_used_when_it_passes_and_names_are_never_sent(clinic):
    entry = crowded(clinic)
    _, sent = first = ai({"plans": []})
    clinic.plan(entry, transport=first[0], settings=SETTINGS)
    assert "Child M" not in sent[0] and "Child N" not in sent[0] and "EIC/" not in sent[0] and "Extra" not in sent[0]
    good = idea(sent[0])
    transport, seen = ai({"role": "assistant", "content": None, "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": "check_plan", "arguments": json.dumps(good["plans"][0])}}]}, good)
    (option,) = clinic.plan(entry, transport=transport, settings=SETTINGS)["options"]
    assert '\\"valid\\": true' in seen[1]
    assert option["planner"] == "ai" and option["reason"] == "Child N gets one visit."
    clinic.accept(entry, option)
    assert clinic.times("M") == [(0, 7, "F")]


def test_a_bad_or_failing_ai_plan_is_never_shown_and_the_solver_steps_in(clinic):
    entry = crowded(clinic)
    first, sent = ai({"plans": []})
    clinic.plan(entry, transport=first, settings=SETTINGS)
    transport, seen = ai(idea(sent[0], m="10:35"))  # Doctor F already has a child at 10:35.
    (option,) = clinic.plan(entry, transport=transport, settings=SETTINGS)["options"]
    assert option["planner"] == "solver" and "None of those plans pass" in seen[1]
    assert "Child M" not in seen[1] and "Child N" not in seen[1] and "Extra" not in seen[1]

    def broken(_messages, _timeout):
        raise OSError("down")
    assert clinic.plan(entry, transport=broken, settings=SETTINGS)["options"][0]["planner"] == "solver"


def test_nothing_is_saved_when_the_timetable_changed_or_an_idea_is_invalid(clinic):
    entry = crowded(clinic)
    (option,) = clinic.plan(entry)["options"]
    moved = next(m["entryId"] for m in option["moves"])
    save_change(clinic.session, {"action": "remove", "locationId": clinic.centre.id, "startDate": START,
                                 "entryId": moved}, actor="t", today=TODAY)
    clinic.session.commit()
    before = clinic.session.scalar(select(func.count(FixedScheduleEntry.id)))
    with pytest.raises(ValueError, match="changed"):
        clinic.accept(entry, option)
    clinic.session.rollback()
    for adds in ([], [{"departmentId": clinic.therapies["F"].id, "therapistId": clinic.doctors["G"].id, "weekday": 1, "slot": 0}],
                 [{"departmentId": clinic.therapies["F"].id, "therapistId": clinic.doctors["F"].id, "weekday": 1, "slot": s} for s in (0, 1)]):
        with pytest.raises(ValueError):
            clinic.accept(entry, {"adds": adds, "moves": []})
    assert clinic.session.scalar(select(func.count(FixedScheduleEntry.id))) == before


def test_moves_from_a_later_week_keep_the_earlier_weeks(clinic):
    crowded(clinic)
    entry = clinic.session.scalar(select(FixedScheduleEntry.id).where(
        FixedScheduleEntry.patient_id == clinic.children["N"].id))
    later = {"locationId": clinic.centre.id, "startDate": "2027-01-11", "entryId": entry}
    (option,) = back_to_back(clinic.session, later, today=TODAY, settings=OFF)["options"]
    accept(clinic.session, {**later, "adds": option["adds"], "moves": option["moves"]}, actor="t", today=TODAY)
    clinic.session.commit()
    moved = option["families"][0]["child"]
    codes = lambda start: {(e["patientName"], e["slot"]) for e in overview(  # noqa: E731
        clinic.session, clinic.centre.id, start, today=TODAY)["entries"] if e["weekday"] == 0 and e["patientName"] == moved}
    assert codes(START) != codes("2027-01-11") and len(codes(START)) == len(codes("2027-01-11")) == 1
    assert len(clinic.times("N")) == 1 and len(clinic.times("N", "2027-01-11")) == 3


def test_a_therapy_is_not_suggested_twice_on_one_day(clinic):
    for row in clinic.session.scalars(select(TreatmentRequirement).where(
            TreatmentRequirement.patient_id == clinic.children["N"].id)):
        row.sessions_per_week = 2
    clinic.session.commit()
    entry = clinic.add("N", "B", 0)
    found = clinic.suggest(entry)
    assert slots_of(found, "B") and 0 not in {weekday for weekday, _ in slots_of(found, "B")}
    f = {"departmentId": clinic.therapies["F"].id, "therapistId": clinic.doctors["F"].id}
    with pytest.raises(ValueError, match="twice on Tuesday"):
        clinic.accept(entry, {"adds": [{**f, "weekday": 1, "slot": 0}, {**f, "weekday": 1, "slot": 1}], "moves": []})
    clinic.session.rollback()
    clinic.accept(entry, {"adds": [{**f, "weekday": 1, "slot": 0}, {**f, "weekday": 2, "slot": 0}], "moves": []})


def test_a_moved_child_with_two_visits_never_waits_longer(clinic):
    clinic.fill("F", [0, 2, 3, 4, 5, 6, 8], weekdays=[0])  # F is free only at 14:35 and 16:10.
    first = clinic.add("Q", "F", 1)
    clinic.add("Q", "G", 4)  # Q's day runs from 9:40 to 12:35, in two visits.
    entry = clinic.add("N", "B", 0)
    f = [{"departmentId": clinic.therapies["F"].id, "therapistId": clinic.doctors["F"].id, "weekday": 0, "slot": 1}]
    with pytest.raises(ValueError, match="wait longer"):
        clinic.accept(entry, {"adds": f, "moves": [{"entryId": first, "slot": 9}]})
    clinic.session.rollback()
    assert all(first != move["entryId"] or move["slot"] != 9
               for option in clinic.plan(entry)["options"] for move in option["moves"])
