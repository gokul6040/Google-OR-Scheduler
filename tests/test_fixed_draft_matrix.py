"""Synthetic fixed-schedule exercises. Opt into Azure via run_real_ai.ps1 -Matrix."""
from collections import Counter
import json
import os
from time import monotonic

import pytest
from sqlalchemy import select

from database.models import CentreMeeting, FixedScheduleEntry, TreatmentRequirement
from scheduling.slot_config import valid_consecutive_block
from services import fixed_suggestions as planner, move_ai
from services.fixed_schedule import overview
from tests.test_fixed_suggestions import clinic, draft, TODAY, START, OFF  # noqa: F401

# Name, requested slot, weekday, occupied F and G times, expected new sessions, best family count
CASES = [
    ("open", 0, 0, [], [], 3, 0),
    ("last-before-lunch", 4, 1, [], [], 3, 0),
    ("last-on-saturday", 9, 5, [], [], 3, 0),
    ("two-complete", 3, 2, [], [], 1, 0),
    ("one-complete", 0, 0, [1], [], 2, 0),
    ("one-blocker", 0, 0, [1, 2], [], 3, 0),
    ("lunch-edge", 4, 1, [], [2, 3], 3, 0),
    ("afternoon", 5, 3, [6, 7], [], 3, 0),
    ("closing-time", 9, 5, [7, 8], [7, 8], 3, 1),
    ("middle-choice", 2, 2, [0, 1, 3, 4], [1, 3], 3, 1),
    ("two-blockers", 0, 0, [1, 2], [1, 2], 3, 1),
    ("paired-visit", 0, 0, [2], [1], 3, 1),
    ("tight-pair", 0, 0, [0, 2, 3, 4, 5, 6, 8, 9], [0, 1, 3, 4, 5, 6, 7, 9], 3, 1),
    ("last-gaps", 0, 0, [0, 1, 2, 3, 4, 5, 6, 8, 9], [0, 1, 2, 3, 4, 5, 6, 7, 9], 3, 2),
    ("meeting", 0, 4, [1, 2], [1, 2], 3, 2),
    ("future-hold", 0, 0, [1, 2], [1, 2], 3, 2),
    ("saturated-monday", 0, 0, range(10), [], 3, 0),
    ("saturday-only", 0, 0, range(10), [], 3, 0),
    ("all-week-full", 0, 0, range(10), [], 2, 0),
    ("only-anchor", 0, 0, range(10), range(10), 1, 0),
]


def snapshot(session):
    return sorted((r.id, r.patient_id, r.therapist_id, r.department_id, r.weekday, r.slot_index,
                   r.start_date, r.end_date) for r in session.scalars(select(FixedScheduleEntry)))


@pytest.mark.parametrize("name,slot,day,f,g,count,minimum", CASES, ids=[case[0] for case in CASES])
def test_matrix(clinic, name, slot, day, f, g, count, minimum):
    s = clinic.session
    body = dict(draft(clinic), slot=slot, weekday=day)
    if name in ("one-complete", "two-complete"):
        clinic.add("N", "G", 5, weekday=4)
        if name == "two-complete":
            clinic.add("N", "F", 6, weekday=4)
    if name in ("paired-visit", "tight-pair"):
        clinic.add("Q", "F", 1)
        clinic.add("Q", "G", 2)
    if name == "meeting":
        s.add(CentreMeeting(location_id=body["locationId"], weekday=day, slot_index=3))
        s.commit()
    if name == "future-hold":
        clinic.add("M", "F", 3, start="2027-01-11")
        clinic.add("P", "G", 3, start="2027-01-11")
    days = (range(6) if name in ("all-week-full", "only-anchor") else
            range(5) if name == "saturday-only" else [day])
    clinic.fill("F", f, weekdays=days)
    clinic.fill("G", g, weekdays=days)
    before = snapshot(s)
    needs = planner.suggestions(s, body, today=TODAY)["needs"]
    assert len(needs) == (count if "complete" in name else 3)
    live = os.getenv("REAL_FIXED_MATRIX") == "1"
    calls, replies, leaks = [], [], []
    settings = move_ai.config() if live else OFF

    def transport(messages, timeout):
        payload = json.dumps(move_ai._input_items(messages))
        if any(term in payload for term in ("Child N", "Child M", "Child Q", "Child P", "Extra F", "Extra G", "EIC/")):
            leaks.append(True)
            raise AssertionError("Fictional identity leaked")
        calls.append(1)
        result = move_ai._call(settings, messages, timeout, planner.TOOLS)
        replies.append(1)
        return result

    began = monotonic()
    result = planner.back_to_back(s, body, today=TODAY, settings=settings, transport=transport if live else None)
    elapsed = round(monotonic() - began, 2)
    assert snapshot(s) == before
    options = result["options"]
    keys = [(len(o["families"]), o["shiftMinutes"], o["waitMinutes"]) for o in options]
    assert keys == sorted(keys)
    assert len({tuple(sorted((a["weekday"], a["slot"], a["therapistId"], a["departmentId"])
                             for a in o["adds"])) for o in options}) == len(options)
    for option in options:
        slots = sorted(a["slot"] for a in option["adds"])
        assert len(slots) == count
        assert slots[-1]-slots[0] <= count and valid_consecutive_block(slots[0], slots[-1]-slots[0]+1)
        assert bool(option["gapTime"]) == (slots[-1]-slots[0] == count)
        with s.begin_nested() as trial:
            planner.accept(s, {**body, **option}, actor="trial", today=TODAY)
            assert not [i for i in overview(s, body["locationId"], START, today=TODAY)["issues"]
                        if i["level"] == "block"]
            trial.rollback()
    s.rollback()
    best = options[0]
    fallback = planner.back_to_back(s, body, today=TODAY, settings=OFF)["options"][0] if live else best
    print("MATRIX " + json.dumps(dict(case=name, options=len(options), gap=best["gapTime"], seconds=elapsed, calls=len(calls), replies=len(replies),
          source=best["planner"], day=best["day"], times=[v["time"] for v in best["visit"]],
          left=best["leftOut"], families=len(best["families"]), minutes=best["shiftMinutes"],
          backup=fallback["planner"], backup_families=len(fallback["families"]),
          backup_minutes=fallback["shiftMinutes"], note=result["note"])), flush=True)
    assert (len(best["families"]), best["shiftMinutes"], best["waitMinutes"]) <= (
        len(fallback["families"]), fallback["shiftMinutes"], fallback["waitMinutes"])
    assert not leaks
    if live:
        assert calls and len(calls) == len(replies)
    assert len(fallback["adds"]) == count and len(fallback["families"]) == minimum
    assert len(best["adds"]) == count
    target = 5 if name == "saturday-only" else 1 if name == "saturated-monday" else day
    assert all(a["weekday"] == target for a in best["adds"])
    times = sorted(a["slot"] for a in best["adds"])
    span = times[-1] - times[0] + 1
    assert span <= count+1 and valid_consecutive_block(times[0], span)
    assert bool(best["gapTime"]) == (span > count)
    if day == target:
        assert any(a["slot"] == slot and a["therapistId"] == body["therapistId"] for a in best["adds"])
    assert len(best["leftOut"]) == len(needs) - count
    saved = planner.accept(s, {**body, **best}, actor="matrix", today=TODAY)
    s.commit()
    s.expire_all()
    after = snapshot(s)
    assert saved["added"] == count and len(after) == len(before)+count
    assert Counter(r[1:5] for r in after if r[1] != body["patientId"]) == Counter(
        r[1:5] for r in before if r[1] != body["patientId"])
    assert all(r in after for r in before if r[1] == body["patientId"])
    for start in (START, "2027-01-11"):
        report = overview(s, body["locationId"], start, today=TODAY)
        assert not [i for i in report["issues"] if i["level"] == "block"]
    if "pair" in name:
        q = clinic.times("Q")
        assert q[1][1] == q[0][1]+1 and valid_consecutive_block(q[0][1], 2)
    assert len(best["families"]) == minimum



@pytest.mark.parametrize("weekday", range(6))
@pytest.mark.parametrize("scope", ["single", "day"])
@pytest.mark.parametrize("start", [START, "2027-01-11"])
def test_removal_matrix(clinic, weekday, scope, start):
    from database.models import AuditLog
    from services.fixed_schedule import check_change, save_change

    s = clinic.session
    entries = [clinic.add("N", code, slot, weekday) for code, slot in zip("BFG", (0, 1, 8))]
    clinic.add("N", "B", 0, (weekday+1) % 6)
    clinic.add("M", "F", 0, weekday)
    clinic.add("N", "F", 4, weekday, start="2027-02-01")
    before = snapshot(s)
    body = clinic.body(entries[1], action="remove", startDate=start)
    preview = check_change(s, body, today=TODAY)
    assert [i["id"] for i in preview["daySessions"]] == entries
    assert snapshot(s) == before
    result = save_change(s, dict(body, removeScope=scope, reviewedIds=entries, removalVersion=preview["removalVersion"]), actor="matrix", today=TODAY)
    s.commit()
    s.expire_all()
    removed = entries if scope == "day" else [entries[1]]
    assert result["removed"] == len(removed)
    rows = list(s.scalars(select(AuditLog).filter_by(action="fixed_schedule_remove")))
    assert sorted(json.loads(row.old_value)["id"] for row in rows) == removed
    after = snapshot(s)
    assert [r for r in after if r[0] not in removed] == [r for r in before if r[0] not in removed]
    if start == START:
        assert len(after) == len(before)-len(removed)
    else:
        assert len(after) == len(before)
        assert all(r[-1].isoformat() == f"2027-01-{4+weekday:02}" for r in after if r[0] in removed)


@pytest.mark.parametrize("seed", range(60))
def test_independent_minimum(clinic, seed):
    """Enumerate every valid three-slot window, both orders and nearest spare times."""
    from random import Random
    from itertools import permutations
    from scheduling.slot_config import slot_window

    rng = Random(9321+seed)
    day, slot = seed // 10, seed % 10
    body = dict(draft(clinic), weekday=day, slot=slot)
    busy = {doctor: set(rng.sample(range(10), rng.randrange(1, 10))) for doctor in "FG"}
    for doctor, occupied in busy.items():
        clinic.fill(doctor, sorted(occupied), weekdays=[day])
    costs = []
    from itertools import combinations
    for candidate in combinations(range(10), 3):
        window = set(candidate)
        if slot not in window or max(window)-min(window) > 3 or min(window)//5 != max(window)//5:
            continue
        for f, g in permutations(window-{slot}):
            shifts = [min(abs(slot_window(t)[0]-slot_window(old)[0]) for t in set(range(10))-busy[doctor])
                      for doctor, old in (("F", f), ("G", g)) if old in busy[doctor]]
            costs.append((len(shifts), sum(shifts)))
    best = planner.back_to_back(clinic.session, body, today=TODAY, settings=OFF)["options"][0]
    assert (len(best["families"]), best["shiftMinutes"]) == min(costs)
    assert len(best["adds"]) == 3 and all(a["weekday"] == day for a in best["adds"])


@pytest.mark.parametrize("event", ["meeting", "inactive", "plan", "taken", "replay", "future"])
def test_changed_after_review(clinic, event):
    s = clinic.session
    body = draft(clinic)
    option = planner.back_to_back(s, body, today=TODAY, settings=OFF)["options"][0]
    change = {**body, **option}
    f = next(a for a in option["adds"] if a["therapistId"] == clinic.doctors["F"].id)
    if event == "meeting":
        s.add(CentreMeeting(location_id=body["locationId"], weekday=0, slot_index=f["slot"]))
    elif event == "inactive":
        s.get(type(clinic.doctors["F"]), f["therapistId"]).active = False
    elif event == "plan":
        s.delete(s.scalar(select(TreatmentRequirement).filter_by(patient_id=body["patientId"],
                                                                  department_id=f["departmentId"])))
    elif event == "replay":
        planner.accept(s, change, actor="first", today=TODAY)
    else:
        clinic.add("M", "F", f["slot"], start="2027-02-01" if event == "future" else START)
    s.commit()
    before = snapshot(s)
    with pytest.raises(ValueError):
        planner.accept(s, change, actor="second", today=TODAY)
    s.commit()
    assert snapshot(s) == before



@pytest.mark.parametrize("length", [4, 5, 6])
def test_long_visit(clinic, length):
    """Force every extra therapy to displace a different family, up to the four-family limit."""
    from database.models import Department, Therapist

    s = clinic.session
    body = draft(clinic)
    for index in range(3, length):
        code = f"T{index}"
        dept = Department(name=code)
        s.add(dept)
        s.flush()
        doctor = Therapist(therapist_code=f"D{code}", name=f"Doctor {code}",
                           department_id=dept.id, location_id=body["locationId"])
        s.add(doctor)
        s.flush()
        s.add(TreatmentRequirement(patient_id=body["patientId"], department_id=dept.id,
                                   location_id=body["locationId"], assigned_therapist_id=doctor.id,
                                   sessions_per_week=1, sequence_order=index))
        clinic.doctors[code], clinic.therapies[code] = doctor, dept
    s.commit()
    for code in list(clinic.doctors)[1:]:
        clinic.fill(code, range(1, min(length, 5)), weekdays=[0])
    before = snapshot(s)
    live = os.getenv("REAL_FIXED_LONG") == "1"
    settings = move_ai.config() if live else OFF
    calls = []

    def transport(messages, timeout):
        payload = json.dumps(move_ai._input_items(messages))
        if any(term in payload for term in ("Extra ", "Child N", "EIC/")):
            raise AssertionError("Unexpected child label")
        reply = move_ai._call(settings, messages, timeout, planner.TOOLS)
        calls.append(1)
        return reply

    started = monotonic()
    found = planner.back_to_back(s, body, today=TODAY, settings=settings, transport=transport if live else None)
    elapsed = round(monotonic()-started, 2)
    best = found["options"][0]
    backup = planner.back_to_back(s, body, today=TODAY, settings=OFF)["options"][0] if live else best
    print("LONG " + json.dumps(dict(length=length, seconds=elapsed, replies=len(calls), source=best["planner"],
          day=best["day"], families=len(best["families"]), minutes=best["shiftMinutes"],
          backup_minutes=backup["shiftMinutes"], backup_families=len(backup["families"]),
          left=best["leftOut"], times=[v["time"] for v in best["visit"]])), flush=True)
    assert snapshot(s) == before
    if live and length <= 5:
        assert calls
    assert len(best["adds"]) == min(5, length)
    assert len(best["families"]) == len(backup["families"]) == ({4: 2, 5: 4, 6: 0}[length])
    assert len(best["leftOut"]) == max(0, length-5)
    planner.accept(s, {**body, **best}, actor="matrix", today=TODAY)
    s.commit()
    assert len(clinic.times("N")) == min(5, length)
    assert not [i for i in overview(s, body["locationId"], START, today=TODAY)["issues"] if i["level"] == "block"]



@pytest.mark.parametrize("scope", ["single", "day"])
@pytest.mark.parametrize("replace_selected", [False, True])
def test_replaced_session_is_not_removed_by_an_old_confirmation(clinic, scope, replace_selected):
    from services.fixed_schedule import check_change, save_change

    s = clinic.session
    first = clinic.add("N", "B", 0)
    second = clinic.add("N", "F", 1)
    body = clinic.body(second if replace_selected else first, action="remove")
    review = check_change(s, body, today=TODAY)
    other = clinic.body(second, action="remove")
    other["removalVersion"] = check_change(s, other, today=TODAY)["removalVersion"]
    save_change(s, other, actor="other", today=TODAY)
    s.commit()
    replacement = clinic.add("N", "G", 8)
    assert replacement != second
    # Simulate an older SQLite database that already reused an ID.
    s.get(FixedScheduleEntry, replacement).id = second
    s.commit()
    before = snapshot(s)
    body.update(removeScope=scope, reviewedIds=[first, second], removalVersion=review["removalVersion"])
    with pytest.raises(ValueError, match="review again"):
        save_change(s, body, actor="first", today=TODAY)
    s.rollback()
    assert snapshot(s) == before
    body["removalVersion"] = check_change(s, body, today=TODAY)["removalVersion"]
    save_change(s, body, actor="first", today=TODAY)
    s.commit()
    assert len(snapshot(s)) == (1 if scope == "single" else 0)


def test_single_removal_requires_review_but_ignores_unrelated_changes(clinic):
    from services.fixed_schedule import check_change, save_change

    s = clinic.session
    body = clinic.body(clinic.add("N", "B", 0), action="remove")
    with pytest.raises(ValueError, match="review again"):
        save_change(s, body, actor="first", today=TODAY)
    s.rollback()
    body["removalVersion"] = check_change(s, body, today=TODAY)["removalVersion"]
    clinic.add("M", "F", 1)
    clinic.add("N", "G", 2, weekday=1)
    save_change(s, body, actor="first", today=TODAY)
    s.commit()
    assert clinic.times("N") == [(1, 2, "G")]
    assert clinic.times("M") == [(0, 1, "F")]


@pytest.mark.parametrize("fault", ["timeout", "offline", "invalid", "empty"])
def test_draft_recovers_from_ai_failure(clinic, fault):
    from urllib.error import URLError

    clinic.fill("F", [1, 2], weekdays=[0])
    clinic.fill("G", [1, 2], weekdays=[0])
    body = draft(clinic)
    before = snapshot(clinic.session)
    attempts = []

    def transport(messages, timeout):
        attempts.append(1)
        if fault == "timeout":
            raise TimeoutError("synthetic")
        if fault == "offline":
            raise URLError("synthetic")
        reply = "invalid" if fault == "invalid" else '{"plans":[]}'
        return {"choices": [{"message": {"role": "assistant", "content": reply}}]}

    result = planner.back_to_back(clinic.session, body, today=TODAY, settings=OFF, transport=transport)
    assert attempts and snapshot(clinic.session) == before
    option = result["options"][0]
    assert option["planner"] == "solver" and len(option["families"]) == 1
    planner.accept(clinic.session, {**body, **option}, actor="test", today=TODAY)
    clinic.session.commit()
    assert len(clinic.times("N")) == 3
