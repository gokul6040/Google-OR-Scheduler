"""Drag-to-move with the smallest change, AI suggestions and History (decided 25 Nov 2026)."""

from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, Patient, PatientAvailability, Therapist, \
    TherapistAvailability
from flow_test import mount
from flow_test.models import FlowOffer
from main_workflow.daily_plan import plan_and_save
from services import move_ai, schedule_history, visit_move
from services import therapy_schedule_template as template
from services.schedule_history import history_payload, versions_for
from services.therapist_work_days import set_work_days
from services.visit_move import DayPlan, apply_option, find_options, hhmm, undo, undo_preview
from tests.test_flow_test_mount import mounted, request  # noqa: F401

MONDAY = date(2026, 10, 19)
IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def day(mounted, monkeypatch):  # noqa: F811
    """Monday planned; every doctor and child open all day; the clock on Sunday 09:00 (all visits ahead)."""
    with mounted.sessions.begin() as session:
        for model, owner, ids in ((TherapistAvailability, "therapist_id", session.scalars(select(Therapist.id))),
                                  (PatientAvailability, "patient_id", session.scalars(select(Patient.id)))):
            for ident in list(ids):
                rows = list(session.scalars(select(model).where(getattr(model, owner) == ident,
                                                                model.day_of_week == 0)))
                for row in rows:
                    row.available = True
                have = {row.slot_index for row in rows}
                for slot in range(10):
                    if slot not in have:
                        session.add(model(**{owner: ident}, day_of_week=0, slot_index=slot, available=True))
        # Pin the starting layout (A 09:00-10:20, B 09:40, C 09:00): every time is equally good in this
        # tiny day, so without a preferred start the best plan may pick any of them.
        session.flush()
        starts = {"TEST-A": 0, "TEST-B": 1, "TEST-C": 0}
        for code, slot in starts.items():
            patient_id = session.scalar(select(Patient.id).where(Patient.patient_code == code))
            row = session.scalar(select(PatientAvailability).where(
                PatientAvailability.patient_id == patient_id, PatientAvailability.day_of_week == 0,
                PatientAvailability.slot_index == slot))
            row.preference_score = 100
    mounted.generate(MONDAY)
    monkeypatch.setattr(mounted, "next_offer_date", lambda: MONDAY)
    set_clock(monkeypatch, datetime(2026, 10, 18, 9, tzinfo=IST))
    return mounted


def set_clock(monkeypatch, instant):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(visit_move, "datetime", Clock)
    monkeypatch.setattr(template, "datetime", Clock)
    monkeypatch.setattr(schedule_history, "datetime", Clock)  # History keeps 30 days from "today".


def visit_of(flow, code):
    with flow.sessions() as session:
        return sorted(session.scalars(select(Appointment).join(Patient).where(
            Patient.patient_code == code, Appointment.date == MONDAY)), key=lambda a: hhmm(a.slot_index))


def times(flow, code):
    return [hhmm(a.slot_index) for a in visit_of(flow, code)]


def slot_at(text):
    return next(s for s in range(10) if hhmm(s) == text)


def options(flow, code, to):
    with flow.sessions() as session:
        plan = DayPlan(session, MONDAY)
        return plan, find_options(plan, visit_of(flow, code)[0].id, slot_at(to))


def apply(flow, result, option, messaging="confirm"):
    with flow.sessions.begin() as session:
        return apply_option(session, flow, {**option, "date": result["date"], "package": result["package"]},
                            actor="staff@example.test", messaging=messaging)


def no_double_booking(flow):
    with flow.sessions() as session:
        rows = [a for a in session.scalars(select(Appointment).where(Appointment.date == MONDAY))
                if a.status in visit_move.MOVABLE]
    doctors = [(a.therapist_id, a.slot_index) for a in rows]
    children = [(a.patient_id, a.slot_index) for a in rows]
    return len(doctors) == len(set(doctors)) and len(children) == len(set(children))


def test_free_time_moves_the_whole_package_and_nobody_else(day):
    assert times(day, "TEST-A") == ["09:00", "09:40"]
    _, result = options(day, "TEST-A", "13:15")
    best = result["options"][0]
    assert best["kind"] == "direct" and best["cost"]["families"] == 0 and best["atRequestedTime"]
    assert [c["patientCode"] for c in best["changes"]] == ["TEST-A"]
    apply(day, result, best)
    assert times(day, "TEST-A") == ["13:15", "13:55"]  # Back to back, same doctors, same order.
    assert times(day, "TEST-B") == ["09:40"] and times(day, "TEST-C") == ["09:00"]
    assert no_double_booking(day)


def test_busy_time_moves_the_fewest_families_and_every_option_keeps_every_rule(day):
    # 09:40 needs Speech-doctor time that child B holds: the smallest change moves B a little.
    plan, result = options(day, "TEST-A", "09:40")
    assert result["options"], result
    for option in result["options"]:
        moves = {int(k): (v[0], v[1]) for k, v in option["moves"].items()}
        assert plan.check(moves) == [], option["title"]
    shifted = [o for o in result["options"] if o["atRequestedTime"] and o["cost"]["families"] == 1]
    assert shifted, [o["title"] for o in result["options"]]
    assert [o for o in result["options"] if o["kind"] == "nearest" and o["cost"]["families"] == 0]
    apply(day, result, shifted[0])
    assert times(day, "TEST-A")[0] == "09:40"
    assert times(day, "TEST-B") != ["09:40"]
    assert no_double_booking(day)


def test_family_who_said_yes_can_move_only_with_a_call_warning(day):
    with day.sessions.begin() as session:
        for row in session.scalars(select(Appointment).join(Patient).where(Patient.patient_code == "TEST-B")):
            row.status = AppointmentStatus.CONFIRMED
    _, result = options(day, "TEST-A", "09:40")
    moved_b = [o for o in result["options"] if any(c["patientCode"] == "TEST-B" for c in o["changes"][1:])]
    assert moved_b and all(o["cost"]["saidYes"] == 1 for o in moved_b)
    assert all(any("call the family" in w for w in o["warnings"]) for o in moved_b)


def test_doctors_working_days_and_started_visits_are_respected(day, monkeypatch):
    with day.sessions.begin() as session:
        speech = session.scalar(select(Therapist).where(Therapist.therapist_code == "TEST-ANU"))
        set_work_days(session, speech.id, [1, 2, 3, 4, 5], "staff")  # Not on Mondays.
    _, result = options(day, "TEST-A", "13:15")
    assert not [o for o in result["options"] if o["kind"] != "split"]
    set_clock(monkeypatch, datetime(2026, 10, 19, 10, 0, tzinfo=IST))  # Monday 10:00: A's 09:00 already started.
    with pytest.raises(ValueError, match="already started"):
        options(day, "TEST-A", "13:15")


def day_offers(flow, code):
    with flow.sessions() as session:
        return list(session.scalars(select(FlowOffer).where(FlowOffer.patient_code == code)))


def test_before_eleven_the_11am_message_carries_the_new_time(day):
    assert day.publish(MONDAY) >= 1
    old = {o.token for o in day_offers(day, "TEST-A")}
    _, result = options(day, "TEST-A", "13:15")
    done = apply(day, result, result["options"][0])
    family = done["families"][0]
    assert "11 AM" in family["whatsapp"] and family["callFamily"] is False  # What really happens.
    offers = day_offers(day, "TEST-A")
    assert {o.state for o in offers if o.token in old} == {"CLOSED"}
    fresh = [o for o in offers if o.token not in old]
    assert len(fresh) == 1 and fresh[0].state == "PENDING"
    assert {a.status for a in visit_of(day, "TEST-A")} == {AppointmentStatus.PENDING_CONFIRMATION}


def test_after_eleven_staff_choose_confirm_without_messaging(day, monkeypatch):
    assert day.publish(MONDAY) >= 1
    set_clock(monkeypatch, datetime(2026, 10, 18, 15, 0, tzinfo=IST))
    _, result = options(day, "TEST-A", "13:15")
    done = apply(day, result, result["options"][0], messaging="confirm")
    assert done["families"][0]["callFamily"] is True
    assert "Confirmed without a message" in done["families"][0]["whatsapp"]
    assert {o.state for o in day_offers(day, "TEST-A")} == {"CLOSED"}
    assert {a.status for a in visit_of(day, "TEST-A")} == {AppointmentStatus.CONFIRMED}


def test_after_eleven_send_offer_says_it_is_being_sent(day, monkeypatch):
    assert day.publish(MONDAY) >= 1
    set_clock(monkeypatch, datetime(2026, 10, 18, 15, 0, tzinfo=IST))
    _, result = options(day, "TEST-A", "13:15")
    done = apply(day, result, result["options"][0], messaging="send_offer")
    assert "being sent now" in done["families"][0]["whatsapp"] and done["families"][0]["callFamily"] is False


def test_undo_reverses_exactly_one_change_and_never_another_staff_change(day):
    _, result = options(day, "TEST-A", "13:15")
    first = apply(day, result, result["options"][0])["version"]["id"]
    _, result = options(day, "TEST-C", "14:35")
    apply(day, result, result["options"][0])  # Another staff member's change afterwards.
    with day.sessions.begin() as session:
        undo(session, day, MONDAY, first, actor="staff", messaging="confirm")  # Undo A's move only.
    assert times(day, "TEST-A") == ["09:00", "09:40"]
    assert times(day, "TEST-C") == ["14:35"]  # C's change is untouched.
    with day.sessions() as session, pytest.raises(ValueError, match="already undone"):
        undo_preview(session, MONDAY, first)
    with day.sessions() as session:
        history = history_payload(session, MONDAY)
    assert history["canUndo"] and "Child C" in history["undoLabel"]  # Next Undo goes further back (shown by name).


def test_undo_is_refused_when_a_visit_was_moved_again(day):
    _, result = options(day, "TEST-A", "13:15")
    first = apply(day, result, result["options"][0])["version"]["id"]
    _, result = options(day, "TEST-A", "14:35")
    apply(day, result, result["options"][0])
    with day.sessions() as session:
        preview = undo_preview(session, MONDAY, first)
    assert not preview["possible"] and any("moved again" in p for p in preview["problems"])
    with day.sessions.begin() as session, pytest.raises(ValueError, match="moved again"):
        undo(session, day, MONDAY, first, actor="staff", messaging="confirm")


def test_reset_uses_original_night_plan_after_staff_save(day, monkeypatch):
    from dataclasses import replace

    set_clock(monkeypatch, datetime(2026, 10, 18, 2, tzinfo=IST))
    assert plan_and_save(day, MONDAY)["status"] == "SAVED"
    _, result = options(day, "TEST-A", "13:15")
    apply(day, result, result["options"][0])
    set_clock(monkeypatch, datetime(2026, 10, 18, 10, tzinfo=IST))
    staff_plan, _ = day.preview_daily(MONDAY)
    day.save_calendar(replace(staff_plan, appointments=[a for a in staff_plan.appointments if a.date == MONDAY]),
                      MONDAY, expected_offer_on_save=True)
    _, result = options(day, "TEST-C", "14:35")
    apply(day, result, result["options"][0])
    with day.sessions() as session:
        move, manual, _, night = versions_for(session, MONDAY)
        plan_id = history_payload(session, MONDAY)["planVersionId"]
    assert move["kind"] == "move" and manual["kind"] == "plan"
    assert night["kind"] == "night_plan" and plan_id == night["id"]
    body = {"date": MONDAY.isoformat(), "action": "reset"}
    status, raw = request("/test/api/schedule/history/preview", body)
    preview = json.loads(raw)
    assert status == 200 and preview["versionId"] == plan_id and preview["possible"]
    assert request("/test/api/schedule/history/apply", {**body, "versionId": manual["id"]})[0] == 409
    assert request("/test/api/schedule/history/apply", {**body, "versionId": preview["versionId"]})[0] == 200
    assert times(day, "TEST-A") == ["09:00", "09:40"] and times(day, "TEST-C") == ["09:00"]
    assert no_double_booking(day)


def test_stale_options_are_refused_after_the_calendar_changes(day):
    _, first = options(day, "TEST-A", "13:15")
    _, second = options(day, "TEST-A", "14:35")
    apply(day, first, first["options"][0])
    with pytest.raises(ValueError, match="calendar changed"):
        apply(day, second, second["options"][0])


def scripted_ai(monkeypatch, plans):
    """Switch the AI on with a scripted model (no network) that returns these plans."""
    def call(_settings, messages, _timeout):
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps({
            "proposals": [{"moves": moves, "reason": "Scripted plan."} for moves in plans],
            "recommended": "ai-1", "summary": "Scripted summary."})}}]}
    monkeypatch.setenv("MOVE_AI_API_KEY", "test-key")
    monkeypatch.setattr(move_ai, "_call", call)


def test_without_the_ai_no_options_are_offered(day, monkeypatch):
    monkeypatch.delenv("MOVE_AI_API_KEY", raising=False)
    a = visit_of(day, "TEST-A")[0]
    status, raw = request("/test/api/schedule/move/options", {"appointmentId": a.id, "slot": slot_at("13:15")})
    found = json.loads(raw)
    assert status == 200 and found["options"] == [] and found["ai"]["status"] == "off"
    assert "not set up" in found["ai"]["note"]
    assert times(day, "TEST-A") == ["09:00", "09:40"]


def test_routes_plan_with_the_ai_apply_and_undo(day, monkeypatch):
    scripted_ai(monkeypatch, [[{"child": "C1", "start": "13:15"}]])
    a = visit_of(day, "TEST-A")[0]
    status, raw = request("/test/api/schedule/move/options", {"appointmentId": a.id, "slot": slot_at("13:15")})
    assert status == 200, raw
    found = json.loads(raw)
    assert found["planner"] == "ai" and found["options"] and found["token"] and found["ai"]["status"] == "ok"
    assert found["options"][0]["recommended"] and found["options"][0]["reason"] == "Scripted plan."
    status, raw = request("/test/api/schedule/move/apply", {"token": found["token"], "optionId": found["options"][0]["id"],
                                                            "messaging": "confirm"})
    assert status == 200, raw
    assert times(day, "TEST-A") == ["13:15", "13:55"]
    status, raw = request(f"/test/api/schedule/history?date={MONDAY.isoformat()}")
    assert status == 200 and json.loads(raw)["canUndo"]
    status, raw = request("/test/api/schedule/history/preview", {"date": MONDAY.isoformat(), "action": "undo"})
    assert status == 200 and json.loads(raw)["possible"], raw
    status, raw = request("/test/api/schedule/history/apply", {"date": MONDAY.isoformat(), "action": "undo",
                                                               "messaging": "confirm"})
    assert status == 200, raw
    assert times(day, "TEST-A") == ["09:00", "09:40"]
    assert request("/test/api/schedule/move/apply", {"token": found["token"], "optionId": "opt-1"})[0] == 409


@pytest.mark.parametrize(("age", "expected_status"), [(14, 200), (15, 409), (16, 409)])
def test_route_expires_move_at_fifteen_minutes(day, monkeypatch, age, expected_status):
    scripted_ai(monkeypatch, [[{"child": "C1", "start": "13:15"}]])
    appointment = visit_of(day, "TEST-A")[0]
    status, raw = request("/test/api/schedule/move/options",
                          {"appointmentId": appointment.id, "slot": slot_at("13:15")})
    found = json.loads(raw)
    assert status == 200 and found["options"]
    mount.runtime().previews[found["token"]]["created"] -= timedelta(minutes=age)
    status, raw = request("/test/api/schedule/move/apply",
                          {"token": found["token"], "optionId": found["options"][0]["id"]})
    assert status == expected_status
    if status == 409:
        assert "expired" in json.loads(raw)["error"]
        assert times(day, "TEST-A") == ["09:00", "09:40"]
    else:
        assert times(day, "TEST-A") == ["13:15", "13:55"]


def test_saving_a_plan_keeps_it_as_the_scheduler_version(mounted, monkeypatch):  # noqa: F811
    from dataclasses import replace

    target = date(2026, 10, 22)  # The fixture's "tomorrow".
    set_clock(monkeypatch, datetime(2026, 10, 21, 2, tzinfo=IST))
    preview, _ = mounted.preview_daily(target)
    preview = replace(preview, appointments=[a for a in preview.appointments if a.date == target])
    saved = mounted.save_calendar(preview, target, expected_offer_on_save=True)
    with mounted.sessions() as session:
        versions = versions_for(session, target)
        # No 2 AM plan that day: the first saved version is the initial plan Reset goes back to.
        assert history_payload(session, target)["planVersionId"] == versions[0]["id"]
    assert [v["kind"] for v in versions] == ["plan"] and len(versions[0]["items"]) == saved["added"] > 0


def test_reset_to_initial_plan_works_on_a_day_without_a_night_plan(day):
    # Decided 27 Nov 2026: "Reset to 2 AM plan should work -> Reset to Initial Plan".
    start = {code: times(day, code) for code in ("TEST-A", "TEST-B", "TEST-C")}
    for code, to in (("TEST-A", "13:15"), ("TEST-C", "14:35")):
        _, result = options(day, code, to)
        apply(day, result, result["options"][0])
    with day.sessions() as session:
        versions = versions_for(session, MONDAY)
        shown = history_payload(session, MONDAY)
    assert not [v for v in versions if v["kind"] == "night_plan"]
    assert shown["planVersionId"] == versions[-1]["id"]          # The calendar before the first change.
    body = {"date": MONDAY.isoformat(), "action": "reset"}
    status, raw = request("/test/api/schedule/history/preview", body)
    preview = json.loads(raw)
    assert status == 200 and preview["possible"] and preview["versionId"] == shown["planVersionId"]
    assert request("/test/api/schedule/history/apply", {**body, "versionId": preview["versionId"]})[0] == 200
    assert {code: times(day, code) for code in start} == start and no_double_booking(day)


def test_history_shows_the_childs_real_name_but_stores_only_the_code(day):
    # Decided 27 Nov 2026: "instead of EIC/CLT/, use real name always".
    _, result = options(day, "TEST-A", "13:15")
    apply(day, result, result["options"][0])
    with day.sessions() as session:
        name = session.scalar(select(Patient.name).where(Patient.patient_code == "TEST-A"))
        stored = versions_for(session, MONDAY)[0]["label"]
        shown = history_payload(session, MONDAY)
        undo_shown = undo_preview(session, MONDAY)["label"]
    assert stored.startswith("Moved TEST-A ")                      # Versions keep the code, never names.
    assert shown["undoLabel"].startswith(f"Moved {name} ") and "TEST-A" not in shown["undoLabel"]
    assert shown["versions"][0]["label"] == shown["undoLabel"] and undo_shown == shown["undoLabel"]


def test_ai_split_is_last_resort_warned_and_rechecked_on_apply(day, monkeypatch):
    a = visit_of(day, "TEST-A")
    other = {code: times(day, code) for code in ("TEST-B", "TEST-C")}
    split_starts = ["13:15", "15:30"]
    allowed = {item.slot_index for item in a} | {slot_at(value) for value in split_starts}

    def set_availability(slots):
        with day.sessions.begin() as session:
            for row in session.scalars(select(PatientAvailability).where(
                    PatientAvailability.patient_id == a[0].patient_id, PatientAvailability.day_of_week == 0)):
                row.available = row.slot_index in slots

    set_availability(allowed)
    sent = []

    def model(_settings, messages, _timeout):
        sent.append(messages[-1]["content"])
        proposals = []
        if "last-resort split for C1" in sent[-1]:
            proposals = [{"moves": [{"child": "C1", "sessionStarts": split_starts}]}]
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps({"proposals": proposals})}}]}

    monkeypatch.setenv("MOVE_AI_API_KEY", "test-key")
    monkeypatch.setattr(move_ai, "_call", model)
    status, raw = request("/test/api/schedule/move/options",
                          {"appointmentId": a[0].id, "slot": slot_at("13:15")})
    found = json.loads(raw)
    assert status == 200 and len(sent) == 2
    assert found["options"][0]["split"] and "gap between therapies" in found["options"][0]["warnings"][0]
    body = {"token": found["token"], "optionId": found["options"][0]["id"]}
    set_availability(allowed | {slot_at("13:55")})
    status, raw = request("/test/api/schedule/move/apply", body)
    assert status == 409 and "stay together" in json.loads(raw)["error"]
    assert times(day, "TEST-A") == ["09:00", "09:40"]
    set_availability(allowed)
    status, raw = request("/test/api/schedule/move/apply", body)
    moved = visit_of(day, "TEST-A")
    assert status == 200 and times(day, "TEST-A") == split_starts
    assert [row.therapist_id for row in moved] == [row.therapist_id for row in a]
    assert len({row.bundle_id for row in moved}) == 2
    assert {code: times(day, code) for code in other} == other
    version_id = json.loads(raw)["version"]["id"]
    assert request("/test/api/schedule/history/apply", {
        "date": MONDAY.isoformat(), "action": "undo", "versionId": version_id})[0] == 200
    assert times(day, "TEST-A") == ["09:00", "09:40"]
    assert [row.bundle_id for row in visit_of(day, "TEST-A")] == [row.bundle_id for row in a]


def test_ai_cannot_split_when_a_reordered_visit_fits(day):
    a = visit_of(day, "TEST-A")
    with day.sessions.begin() as session:
        allowed = {row.slot_index for row in a} | {slot_at("13:15"), slot_at("13:55")}
        for row in session.scalars(select(PatientAvailability).where(
                PatientAvailability.patient_id == a[0].patient_id, PatientAvailability.day_of_week == 0)):
            row.available = row.slot_index in allowed
        # In the afternoon the child's second clinician must go first.
        for therapist_id, time in zip((row.therapist_id for row in a), ("13:15", "13:55")):
            availability = session.scalar(select(TherapistAvailability).where(
                TherapistAvailability.therapist_id == therapist_id, TherapistAvailability.day_of_week == 0,
                TherapistAvailability.slot_index == slot_at(time)))
            availability.available = False
    sent = []

    def model(messages, _timeout):
        sent.append(messages[-1]["content"])
        proposals = [] if len(sent) == 1 else [{"moves": [{"child": "C1", "sessionStarts": ["13:15", "15:30"]}]}]
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps({"proposals": proposals})}}]}

    with day.sessions() as session:
        plan = DayPlan(session, MONDAY)
        request_data = visit_move.move_request(plan, a[0].id, slot_at("13:15"))
        assert plan.direct_start(request_data["package"], slot_at("13:15")) == slot_at("13:15")
        ai = move_ai.suggest(plan, request_data, transport=model, settings={**move_ai.config(), "key": "test"})
    assert ai["status"] == "no_valid_plan"
    assert any("can stay together" in message for message in sent)
    assert all("You may now propose" not in message for message in sent)


def fake_ai(answer_moves, reason="C2 moves to a free time."):
    """A scripted model: first checks a plan with the tool, then answers."""
    sent = []

    def transport(messages, _timeout):
        sent.append(json.dumps(messages))
        if len(sent) == 1:
            return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{
                "id": "t1", "type": "function", "function": {"name": "check_plan",
                                                             "arguments": json.dumps({"moves": answer_moves})}}]}}]}
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps({
            "proposals": [{"moves": answer_moves, "reason": reason}], "explanations": {"opt-1": "Nobody else moves."},
            "recommended": "ai-1", "summary": "Moving C2 by one session fits C1 at the time asked."})}}]}
    return transport, sent


def test_ai_idea_is_checked_and_explained_with_labels_only(day):
    plan, result = options(day, "TEST-A", "09:40")
    view = move_ai.View(plan, result)
    b_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-B")
    idea = [{"child": "C1", "start": "09:40"}, {"child": b_label, "start": "09:00"}]
    transport, sent = fake_ai(idea)
    ai = move_ai.suggest(plan, result, transport=transport, settings={**move_ai.config(), "key": "test"})
    assert ai["status"] == "ok" and ai["summary"]
    merged = move_ai.merge(result, ai)
    chosen = [o for o in merged["options"] if o.get("recommended")]
    assert chosen and chosen[0]["atRequestedTime"]
    assert plan.check({int(k): tuple(v) for k, v in chosen[0]["moves"].items()}) == []
    assert "Fictional" not in "".join(sent) and "TEST-" not in "".join(sent)  # Children only as labels.


def test_ai_plan_that_breaks_a_rule_is_never_shown_and_the_ai_is_asked_again(day):
    plan, result = options(day, "TEST-A", "09:40")
    transport, sent = fake_ai([{"child": "C1", "start": "09:40"}])  # Would double-book the Speech doctor.
    ai = move_ai.suggest(plan, result, transport=transport, settings={**move_ai.config(), "key": "test", "timeout": 5})
    assert ai["status"] == "no_valid_plan" and "keeps every rule" in ai["note"]
    assert any("None of those plans keep every rule" in message for message in sent)  # It was told why.


def test_ai_plan_that_leaves_the_child_where_it_is_is_rejected(day):
    plan, result = options(day, "TEST-A", "13:15")
    view = move_ai.View(plan, result)
    c_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-C")
    concrete, _, error = view.moves_from([{"child": "C1", "start": "09:00"}, {"child": c_label, "start": "14:35"}])
    assert error and "C1 must move" in error


def ai_answer(plan, result, *proposals):
    def call(messages, _timeout):
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps({
            "proposals": [{"moves": moves, "reason": "Plan."} for moves in proposals],
            "recommended": "ai-2", "summary": "Ways."})}}]}
    ai = move_ai.suggest(plan, result, transport=call, settings={**move_ai.config(), "key": "test"})
    return move_ai.as_result(move_ai_request(plan, result), ai)


def test_requested_time_comes_first_and_nearby_times_are_other_suggestions_below(day):
    # Decided 27 Nov 2026: "our exact timing should be shown first … 11.40 at bottom".
    plan, result = options(day, "TEST-A", "09:40")
    view = move_ai.View(plan, result)
    b_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-B")
    one_family = [{"child": "C1", "start": "09:40"}, {"child": b_label, "start": "09:00"}]
    nobody_nearby = [{"child": "C1", "start": "10:35"}]   # 55 minutes after 09:40: nearby.
    nobody_far = [{"child": "C1", "start": "13:15"}]      # 3.5 hours away: not "nearby".
    shown = ai_answer(plan, result, nobody_far, nobody_nearby, one_family, nobody_nearby)
    ranked = shown["options"]
    assert shown["requestedPossible"]
    assert ranked[0]["atRequestedTime"] and ranked[0]["recommended"] and ranked[0]["group"] == "requested"
    assert ranked[0]["cost"]["families"] == 1 and ranked[0]["aiPick"] is False   # Main choice, moves one family.
    assert len(ranked) == 2                                                    # Duplicate and far times dropped.
    assert ranked[1]["group"] == "other" and ranked[1]["cost"]["families"] == 0 and not ranked[1]["recommended"]
    assert ranked[1]["title"].split(" at ")[1].startswith("10:35")


def test_a_nearby_time_is_only_suggested_when_it_moves_fewer_families(day):
    plan, result = options(day, "TEST-A", "13:15")
    exact_free = [{"child": "C1", "start": "13:15"}]
    nearby_free = [{"child": "C1", "start": "14:35"}]
    ranked = ai_answer(plan, result, nearby_free, exact_free)["options"]
    assert [o["group"] for o in ranked] == ["requested"]   # Nobody moves at 13:15: no other suggestions.


def test_when_the_requested_time_is_impossible_the_nearest_times_are_shown(day):
    plan, result = options(day, "TEST-A", "13:15")
    shown = ai_answer(plan, result, [{"child": "C1", "start": "14:35"}])
    assert not shown["requestedPossible"]
    assert shown["options"][0]["group"] == "other" and shown["options"][0]["recommended"]


def move_ai_request(plan, result):
    from services.visit_move import move_request
    return move_request(plan, result["appointmentId"], result["requestedSlot"])


def test_whole_day_view_labels_every_child_at_the_centre(day):
    plan, result = options(day, "TEST-A", "13:15")
    start = move_ai.View(plan, result).start()
    assert len(start["children"]) == len({a.patient_id for a in plan.rows.values()})
    assert start["C1"].startswith("C1:") and all("FREE" in line or "C" in line for line in start["doctors"])


def test_ai_off_or_failing_gives_a_plain_message_and_no_plan(day):
    plan, result = options(day, "TEST-A", "13:15")
    assert move_ai.suggest(plan, result, settings={**move_ai.config(), "key": ""})["status"] == "off"

    def slow(_messages, _timeout):
        raise TimeoutError("slow")
    late = move_ai.suggest(plan, result, transport=slow, settings={**move_ai.config(), "key": "test"})
    assert late["status"] == "timeout" and "in time" in late["note"] and "proposals" not in late

    def broken(_messages, _timeout):
        raise ConnectionResetError("down")
    failed = move_ai.suggest(plan, result, transport=broken, settings={**move_ai.config(), "key": "test"})
    assert failed["status"] == "error" and "Try again" in failed["note"] and "proposals" not in failed


def test_ai_daily_limit_per_centre(day):
    plan, result = options(day, "TEST-A", "13:15")
    settings = {**move_ai.config(), "key": "test", "daily_limit": 1}
    transport, _ = fake_ai([{"child": "C1", "start": "13:15"}])
    assert move_ai.suggest(plan, result, sessions=day.sessions, transport=transport, settings=settings)["status"] == "ok"
    transport, _ = fake_ai([{"child": "C1", "start": "13:15"}])
    assert move_ai.suggest(plan, result, sessions=day.sessions, transport=transport, settings=settings)["status"] == "limit"


# ---------------------------------------------------------------- review fixes (27 Nov 2026)
def test_ai_never_sees_or_moves_another_centres_children(day):
    from types import SimpleNamespace
    plan, result = options(day, "TEST-A", "09:40")
    b_rows = [r for r in plan.rows.values() if plan.patients[r.patient_id].patient_code == "TEST-B"]
    for row in b_rows:  # Child B is at another centre now (same doctors' names are irrelevant).
        row.location_id = -1
    plan.therapists[-5] = SimpleNamespace(id=-5, name="Other Centre Doctor", active=True, location_id=-1,
                                          department_id=b_rows[0].department_id)
    view = move_ai.View(plan, result)
    assert view.doctor_day("Other Centre Doctor") == {"error": "Unknown doctor at this centre"}
    for name in list(view.doctors):
        view.doctor_day(name)
    assert b_rows[0].patient_id not in view.labels  # Never labelled, so never shown to the AI.
    b_label = view.label(b_rows[0].patient_id)      # Even a forced label cannot move B.
    _, _, error = view.moves_from([{"child": "C1", "start": "09:40"}, {"child": b_label, "start": "09:00"}])
    assert error and "at this centre" in error


def test_odd_ai_replies_are_asked_again_never_a_crash(day):
    plan, result = options(day, "TEST-A", "09:40")
    view = move_ai.View(plan, result)
    b_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-B")
    good = {"proposals": [{"moves": [{"child": "C1", "start": "09:40"}, {"child": b_label, "start": "09:00"}],
                           "reason": "Swap."}], "explanations": ["not", "a", "dict"], "recommended": "ai-1"}
    replies = iter([
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {
            "name": "check_plan", "arguments": "[1, 2]"}}]},              # Tool arguments that are not an object.
        {"role": "assistant", "content": '{"proposals": [ }'},            # Broken JSON.
        {"role": "assistant", "content": '{"proposals": "C1 to 09:40"}'},  # Wrong shape.
        {"role": "assistant", "content": json.dumps(good)},               # Then a good plan.
    ])
    sent = []

    def model(messages, _timeout):
        sent.append(messages[-1]["content"])
        return {"choices": [{"message": next(replies)}]}
    ai = move_ai.suggest(plan, result, transport=model, settings={**move_ai.config(), "key": "test"})
    assert ai["status"] == "ok" and ai["proposals"] and ai["explanations"] == {}
    assert "bad tool call" in sent[1] and any("not the JSON asked for" in m for m in sent)


def test_unexpected_failure_is_a_plain_error_not_a_500(day):
    plan, result = options(day, "TEST-A", "09:40")

    def weird(_messages, _timeout):
        raise RuntimeError("something nobody expected")
    for transport in (weird, lambda _m, _t: {"unexpected": "shape"}):
        ai = move_ai.suggest(plan, result, transport=transport, settings={**move_ai.config(), "key": "test"})
        assert ai["status"] == "error" and "Try again" in ai["note"]


def test_a_typo_in_an_ai_setting_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("MOVE_AI_TIMEOUT_SECONDS", "ninety")
    monkeypatch.setenv("MOVE_AI_DAILY_LIMIT_PER_CENTRE", "")
    settings = move_ai.config()
    assert settings["timeout"] == 90 and settings["daily_limit"] == 300


def test_a_drag_into_a_time_already_past_is_refused_before_asking_the_ai(day, monkeypatch):
    _, result = options(day, "TEST-A", "13:15")
    apply(day, result, result["options"][0])
    set_clock(monkeypatch, datetime(2026, 10, 19, 10, 30, tzinfo=IST))  # 09:00 is over.
    with day.sessions() as session:
        plan = DayPlan(session, MONDAY)
        with pytest.raises(ValueError, match="already passed"):
            visit_move.move_request(plan, visit_of(day, "TEST-A")[0].id, slot_at("09:00"))


def test_undo_and_restore_can_clear_a_package_id():
    assert visit_move._target_bundle(visit_move.NO_BUNDLE, "split-visit:1") is None
    assert visit_move._target_bundle(None, "bundle-1") == "bundle-1"
    assert visit_move._target_bundle("bundle-2", "bundle-1") == "bundle-2"


def test_ai_uses_the_responses_api_and_an_old_chat_address_still_works():
    old = ("https://example.cognitiveservices.azure.com/openai/deployments/gpt-6.1-terra/chat/completions"
           "?api-version=2025-01-01-preview")
    assert move_ai._endpoint({"url": old, "model": "ignored"}) == (
        "https://example.cognitiveservices.azure.com/openai/v1/responses", "gpt-6.1-terra")
    new = "https://example.cognitiveservices.azure.com/openai/v1/responses"
    assert move_ai._endpoint({"url": new, "model": "gpt-6.2-sol"}) == (new, "gpt-6.2-sol")


def test_ai_tool_rounds_go_through_the_responses_api_with_a_retry_when_busy(monkeypatch):
    import io
    from urllib.error import HTTPError

    sent, replies = [], [
        HTTPError("u", 429, "busy", {"retry-after": "0"}, io.BytesIO(b"{}")),
        {"output": [{"type": "reasoning", "id": "r1", "encrypted_content": "x"},
                    {"type": "function_call", "call_id": "c1", "name": "check_plan", "arguments": '{"moves": []}'}]},
        {"output": [{"type": "message", "content": [{"type": "output_text", "text": '{"proposals": []}'}]}]},
    ]

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Opener:
        def open(self, request, timeout):
            sent.append(json.loads(request.data))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return Response(json.dumps(reply).encode())

    monkeypatch.setattr(move_ai, "_OPENER", Opener())
    settings = {**move_ai.config(), "key": "test", "reasoning_effort": "medium",
                "url": "https://example.test/openai/v1/responses", "model": "gpt-6.2-sol"}
    messages = [{"role": "system", "content": "plan"}, {"role": "user", "content": "C1 to 09:40"}]
    first = move_ai._call(settings, messages, 30)["choices"][0]["message"]
    assert len(sent) == 2 and sent[1]["model"] == "gpt-6.2-sol" and sent[1]["reasoning"] == {"effort": "medium"}
    assert all(tool["type"] == "function" and "name" in tool for tool in sent[1]["tools"])
    assert first["tool_calls"][0]["id"] == "c1" and first["content"] is None
    messages += [{k: v for k, v in first.items()},
                 {"role": "tool", "tool_call_id": "c1", "content": '{"valid": true}'}]
    second = move_ai._call(settings, messages, 30)["choices"][0]["message"]
    replayed = sent[2]["input"]
    assert {"type": "function_call_output", "call_id": "c1", "output": '{"valid": true}'} in replayed
    assert any(item.get("type") == "reasoning" for item in replayed)  # The model's own items go back.
    assert second["content"] == '{"proposals": []}' and not second["tool_calls"]


def test_a_drag_that_can_never_work_is_refused_at_once_with_the_reason(day):
    from types import SimpleNamespace
    a = visit_of(day, "TEST-A")
    with day.sessions.begin() as session:
        row = session.scalar(select(PatientAvailability).where(
            PatientAvailability.patient_id == a[0].patient_id, PatientAvailability.day_of_week == 0,
            PatientAvailability.slot_index == slot_at("13:15")))
        row.available = False
    with day.sessions() as session:
        plan = DayPlan(session, MONDAY)
        with pytest.raises(ValueError, match="isn't available at 13:15"):
            visit_move.move_request(plan, a[0].id, slot_at("13:15"))
        plan.shift = SimpleNamespace(therapist_sessions=lambda _t, _l: tuple(s for s in range(10) if s != slot_at("14:35")))
        with pytest.raises(ValueError, match="doctors work at 14:35"):
            visit_move.move_request(plan, a[0].id, slot_at("14:35"))


def test_a_family_who_said_yes_is_tagged_once_without_a_second_warning_line(day):
    # Decided 27 Nov 2026: the card already says "Said Yes · call the family"; no repeated warning line.
    with day.sessions.begin() as session:
        for row in session.scalars(select(Appointment).join(Patient).where(Patient.patient_code == "TEST-B")):
            row.status = AppointmentStatus.CONFIRMED
    plan, result = options(day, "TEST-A", "09:40")
    view = move_ai.View(plan, result)
    b_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-B")
    shown = ai_answer(plan, result, [{"child": "C1", "start": "09:40"}, {"child": b_label, "start": "09:00"}])
    option = shown["options"][0]
    assert [c["saidYes"] for c in option["changes"] if not c["requester"]] == [True]   # The card's tag.
    assert option["cost"]["saidYes"] == 1 and option["warnings"] == []


# Decided 30 Nov 2026: "extend it to like 10 mins more" — a child who has not come yet can still be pushed.
def test_a_late_child_can_still_be_pushed_in_the_first_ten_minutes_of_the_session(day, monkeypatch):
    set_clock(monkeypatch, datetime(2026, 10, 19, 9, 8, tzinfo=IST))   # A's 09:00 began 8 minutes ago.
    _, result = options(day, "TEST-A", "13:15")
    apply(day, result, result["options"][0])
    assert times(day, "TEST-A") == ["13:15", "13:55"]
    assert no_double_booking(day)


def test_after_the_ten_minutes_the_session_is_locked_again(day, monkeypatch):
    set_clock(monkeypatch, datetime(2026, 10, 19, 9, 10, tzinfo=IST))
    with pytest.raises(ValueError, match="already started"):
        options(day, "TEST-A", "13:15")


def test_a_visit_can_be_dropped_on_a_session_that_began_less_than_ten_minutes_ago(day, monkeypatch):
    _, result = options(day, "TEST-A", "13:15")
    apply(day, result, result["options"][0])
    for minute, allowed in ((45, True), (50, False)):   # The 09:40 session, at 09:45 and at 09:50.
        set_clock(monkeypatch, datetime(2026, 10, 19, 9, minute, tzinfo=IST))
        with day.sessions() as session:
            plan = DayPlan(session, MONDAY)
            ident = visit_of(day, "TEST-A")[0].id
            if allowed:
                assert visit_move.move_request(plan, ident, slot_at("09:40"))["requested"] == "09:40"
            else:
                with pytest.raises(ValueError, match="already passed"):
                    visit_move.move_request(plan, ident, slot_at("09:40"))


def test_other_children_never_get_the_grace_so_nobody_in_the_room_is_moved(day, monkeypatch):
    set_clock(monkeypatch, datetime(2026, 10, 19, 9, 5, tzinfo=IST))
    with day.sessions() as session:
        plan = DayPlan(session, MONDAY)
        visit_move.move_request(plan, visit_of(day, "TEST-A")[0].id, slot_at("13:15"))
        other = visit_of(day, "TEST-C")[0].id                     # C's 09:00 also began 5 minutes ago.
        assert not plan.movable([other])
        assert any("already started" in reason for reason in plan.check({other: (slot_at("14:35"), None)}))


@pytest.mark.parametrize("value, minutes", [("15", 15), ("0", 0), ("ten", 10), ("", 10)])
def test_the_grace_minutes_setting_falls_back_to_ten_on_a_typo(monkeypatch, value, minutes):
    monkeypatch.setenv("MOVE_GRACE_MINUTES", value)
    assert visit_move.grace_minutes() == minutes


def test_the_ai_is_told_the_late_child_can_still_move_but_others_cannot(day, monkeypatch):
    set_clock(monkeypatch, datetime(2026, 10, 19, 9, 5, tzinfo=IST))
    with day.sessions() as session:
        plan = DayPlan(session, MONDAY)
        result = visit_move.move_request(plan, visit_of(day, "TEST-A")[0].id, slot_at("13:15"))
        view = move_ai.View(plan, result)
        text = json.dumps(view.start())
        c_label = next(label for pid, label in view.labels.items() if plan.patients[pid].patient_code == "TEST-C")
        assert "09:00 C1 (started)" not in text and f"09:00 {c_label} (started)" in text
        assert "cannot move" not in view.start()["C1"]


@pytest.mark.parametrize("shown_minute, ok", [(9, True), (5, False), (None, False)])
def test_apply_after_minute_ten_works_when_the_drag_was_within_the_grace(day, monkeypatch, shown_minute, ok):
    # Decided 30 Nov 2026: the AI's thinking time must not eat into the 10 minutes.
    dragged = datetime(2026, 10, 19, 9, 4, tzinfo=IST)
    set_clock(monkeypatch, dragged)
    _, result = options(day, "TEST-A", "13:15")
    set_clock(monkeypatch, datetime(2026, 10, 19, 9, 11, tzinfo=IST))    # Apply after the 10 minutes.
    shown = dragged.replace(minute=shown_minute) if shown_minute else None
    option = {**result["options"][0], "date": result["date"], "package": result["package"]}
    with day.sessions.begin() as session:
        if ok:   # Options shown at 9:09, Apply at 9:11: within 5 minutes, so the 9:04 drag counts.
            apply_option(session, day, option, actor="staff@example.test", messaging="confirm",
                         dragged_at=dragged, shown_at=shown)
        else:    # Shown too long ago (9:05), or no drag time: judged now, and 9:11 is past the grace.
            with pytest.raises(ValueError, match="no longer possible"):
                apply_option(session, day, option, actor="staff@example.test", messaging="confirm",
                             dragged_at=dragged if shown else None, shown_at=shown)
    assert (times(day, "TEST-A") == ["13:15", "13:55"]) is ok
