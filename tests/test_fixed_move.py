"""Weekly drag previews use fictional rows and scripted planner replies."""
import pytest
from sqlalchemy import select

from database.models import Appointment, CentreMeeting
from services.fixed_move import apply, preview
from services.fixed_schedule import overview, save_change
from tests.test_fixed_suggestions import OFF, START, TODAY, ai, clinic


def proposed(clinic):
    entry = clinic.add("N", "B", 0)
    clinic.add("N", "F", 1)
    clinic.add("Q", "F", 3)
    clinic.add("Q", "G", 4)
    body = clinic.body(entry, slot=2, startDate="2027-01-04")
    transport, sent = ai({"plans": [{"place": [], "moves": [
        {"visit": "V2", "start": "09:00"}, {"visit": "V1", "start": "10:35"}]}]})
    result = preview(clinic.session, body, today=TODAY, transport=transport)
    assert result["options"][0]["planner"] == "ai"
    assert result["options"][0]["exact"]
    assert "Child N" not in sent[0] and "Doctor B" not in sent[0] and "EIC/" not in sent[0]
    return body, result


def test_weekly_rearrangement_preserves_whole_visits_and_earlier_weeks(clinic):
    body, result = proposed(clinic)
    assert clinic.times("N", body["startDate"]) == [(0, 0, "B"), (0, 1, "F")]
    assert apply(clinic.session, body, result, 0, actor="test", today=TODAY) == 4
    clinic.session.commit()
    assert clinic.times("N", START) == [(0, 0, "B"), (0, 1, "F")]
    assert clinic.times("Q", START) == [(0, 3, "F"), (0, 4, "G")]
    assert clinic.times("N", body["startDate"]) == [(0, 2, "B"), (0, 3, "F")]
    assert clinic.times("Q", body["startDate"]) == [(0, 0, "F"), (0, 1, "G")]
    assert not clinic.session.scalar(select(Appointment))
    with pytest.raises(ValueError, match="changed"):
        apply(clinic.session, body, result, 0, actor="test", today=TODAY)
    clinic.session.rollback()
    view = overview(clinic.session, body["locationId"], body["startDate"], today=TODAY)
    save_change(clinic.session, dict(body, action="undo", versionId=view["undo"]["id"]),
                actor="test", today=TODAY)
    clinic.session.commit()
    assert clinic.times("N", body["startDate"]) == [(0, 0, "B"), (0, 1, "F")]
    assert clinic.times("Q", body["startDate"]) == [(0, 3, "F"), (0, 4, "G")]


def test_recheck_conflict_after_preview(clinic):
    body, result = proposed(clinic)
    clinic.add("M", "F", 6)
    with pytest.raises(ValueError, match="changed"):
        apply(clinic.session, body, result, 0, actor="test", today=TODAY)
    assert clinic.times("Q") == [(0, 3, "F"), (0, 4, "G")]


def test_alternative_for_lunch_and_no_partial_move(clinic):
    clinic.add("N", "B", 0)
    other = clinic.add("N", "F", 1)
    result = preview(clinic.session, clinic.body(other, slot=4), today=TODAY, settings=OFF)
    assert result["options"] and all(not opt["exact"] for opt in result["options"])
    assert all(len(opt["moves"]) == 2 for opt in result["options"])


def test_future_booking_blocks_conflicting_ai_proposal(clinic):
    entry = clinic.add("N", "F", 0)
    clinic.add("M", "F", 2, start="2027-01-04")
    transport, _ = ai({"plans": [{"moves": [{"visit": "V1", "start": "10:35"}]}]}, {"plans": []})
    result = preview(clinic.session, clinic.body(entry, slot=2), today=TODAY, transport=transport)
    assert result["options"] and all(not opt["exact"] for opt in result["options"])


def test_new_meeting_invalidates_move(clinic):
    body, result = proposed(clinic)
    clinic.session.add(CentreMeeting(location_id=body["locationId"], weekday=0, slot_index=2))
    clinic.session.commit()
    with pytest.raises(ValueError, match="no longer"):
        apply(clinic.session, body, result, 0, actor="test", today=TODAY)


def test_unrelated_move_is_rejected(clinic):
    entry = clinic.add("N", "B", 0)
    clinic.add("M", "F", 3)
    transport, _ = ai({"plans": [{"moves": [
        {"visit": "V1", "start": "10:35"}, {"visit": "V2", "start": "09:00"}]}]}, {"plans": []})
    result = preview(clinic.session, clinic.body(entry, slot=2), today=TODAY, transport=transport)
    assert result["options"][0]["exact"]
    assert result["options"][0]["planner"] == "free"
    assert len(result["options"][0]["moves"]) == 1
