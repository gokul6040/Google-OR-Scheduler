"""One real call for each use of the planning AI. Skipped unless it is asked for on purpose.

Run ``tests/run_real_ai.ps1``. Made-up children; the last check reads a private local copy of the
timetable when REAL_AI_COPY names one. As in the app, children are sent only as C1, C2.
Nothing is saved outside memory and nothing is messaged.
"""

import json
import os
import re
import time

import pytest

from services import move_ai, therapy_names
from services.fixed_suggestions import Board, ask_ai, solve
from tests.test_fixed_suggestions import START, TODAY, clinic, crowded  # noqa: F401
from tests.test_visit_move import MONDAY, day, slot_at, visit_of  # noqa: F401
from tests.test_flow_test_mount import mounted  # noqa: F401

KEY = os.getenv("MOVE_AI_API_KEY", "") if os.getenv("REAL_AI_CHECK") == "1" else ""
pytestmark = pytest.mark.skipif(not KEY, reason="Real AI check not asked for")


@pytest.fixture
def real(monkeypatch):
    """The live settings, counting rounds and time; the request text is kept to prove no name is sent."""
    settings, seen = {**move_ai.config(), "key": KEY}, []
    original = move_ai._call

    def counted(config, messages, timeout, tools=None):
        began = time.monotonic()
        reply = original(config, messages, timeout, tools)
        seen.append((time.monotonic() - began, json.dumps(messages, ensure_ascii=False, default=str)))
        return reply
    monkeypatch.setattr(move_ai, "_call", counted)
    return settings, seen


def report(title, seen, text):
    print(f"\nRESULT {title}: {text} | {len(seen)} call(s), {sum(spent for spent, _ in seen):.0f} s")


def test_calendar_drag_rearranging(day, real):  # noqa: F811
    from services import visit_move

    settings, seen = real
    with day.sessions() as session:
        plan = visit_move.DayPlan(session, MONDAY)
        asked = visit_move.move_request(plan, visit_of(day, "TEST-A")[0].id, slot_at("09:40"))
        answer = move_ai.suggest(plan, asked, settings=settings)
    report("1 calendar drag", seen, answer["status"])
    assert answer["status"] == "ok", answer
    assert "TEST-" not in seen[0][1] and "Fictional" not in seen[0][1]


def test_back_to_back_in_the_fixed_schedule(clinic, real):  # noqa: F811
    settings, seen = real
    entry = crowded(clinic)
    board = Board(clinic.session, clinic.body(entry), TODAY)
    options = ask_ai(board, settings=settings)
    report("2 back to back", seen, f"{len(options)} valid option(s)" + (
        f", moves {len(options[0]['families'])} children, reason: {options[0]['reason']}" if options else ""))
    assert options and options[0]["planner"] == "ai" and len(options[0]["families"]) == 2
    assert "Child N" not in seen[0][1] and "EIC/" not in seen[0][1]
    clinic.accept(entry, options[0])
    assert len(clinic.times("N")) == 3


def test_malayalam_names_for_new_therapies(clinic, real):  # noqa: F811
    from sqlalchemy.orm import sessionmaker
    from flow_test.models import FlowSetting
    from database.models import Department

    settings, seen = real
    s = clinic.session
    FlowSetting.__table__.create(s.connection(), checkfirst=True)
    for old, new in zip("BFG", ("Music Therapy Session", "Developmental Therapy Session", "Audiology Assessment")):
        s.query(Department).filter_by(name=old).one().name = new
    s.commit()
    sessions = sessionmaker(s.get_bind(), expire_on_commit=False)
    result = therapy_names.convert_missing(sessions, settings=settings)
    with sessions() as check:
        drafts = {name: row["ml"] for name, row in therapy_names.stored(check).items() if name in result["converted"]}
    report("3 Malayalam names", seen, json.dumps(drafts, ensure_ascii=False))
    assert result["missing"] == [] and len(drafts) == 3
    assert therapy_names.convert_missing(sessions, settings=settings)["converted"] == [] and len(seen) == 1  # Once only.


@pytest.mark.skipif(not os.path.exists(os.getenv("REAL_AI_COPY", "")), reason="No private copy given")
def test_back_to_back_on_a_full_size_day(real):
    import sqlite3
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from services.fixed_schedule import save_change

    settings, seen = real
    memory = sqlite3.connect(":memory:", check_same_thread=False)
    source = sqlite3.connect(os.environ["REAL_AI_COPY"])
    source.backup(memory)
    source.close()
    with sessionmaker(create_engine("sqlite://", creator=lambda: memory, poolclass=StaticPool), expire_on_commit=False)() as s:
        body = {"action": "add", "locationId": 20, "startDate": START, "weekday": 3, "slot": 2, "therapistId": 95, "patientId": 44}
        entry = save_change(s, body, actor="check", today=TODAY)["entryId"]
        board = Board(s, {"locationId": 20, "startDate": START, "entryId": entry}, TODAY)
        best = solve(board)
        options = ask_ai(board, settings=settings)
    moved = len(options[0]["families"]) if options else None
    report("4 full-size day", seen, f"{len(options)} valid option(s), moves {moved} (OR: {len(best['families']) if best else None})")
    assert options, "The AI found no valid plan in time; the app would use OR here"
    assert not re.search(r"(EIC|CDC)/CLT", seen[0][1])
    assert not any(row.name and len(row.name) > 6 and f"{row.name}\"" in seen[0][1] for row in board.book.patients.values())
