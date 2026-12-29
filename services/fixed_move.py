"""Recurring whole-visit moves, planned against the weekly board, never the daily calendar."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
import hashlib
import json

from sqlalchemy.orm import Session

from scheduling.slot_config import slot_window, slots_overlap
from services.fixed_schedule import _hhmm, _number, _prepare_write, first_day, save_batch, today_ist
from services.fixed_suggestions import Board, ask_ai
from services.therapist_work_days import DAY_NAMES


SYSTEM = """Rearrange one recurring weekday at a therapy centre. Move V1 as a whole to the requested
START time. Every visit lists its child and consecutive therapist codes in order. A visit occupies
one slot per therapist starting at its start in the ordered times. Keep the same order, therapists,
weekday and session counts. Only use that visit's allowed start times. Never overlap a therapist or a
child. Chains and swaps are allowed. Change as few other children as possible, then minimise minutes
shifted. If the requested time cannot work, try the nearest feasible start other than the original.
Do not change unrelated visits. Check each solution with check_plan using place: [] and moves including
V1 and ONLY changed visits. Return JSON only, up to two valid options:
{"plans":[{"place":[],"moves":[{"visit":"V1","start":"11:15"},{"visit":"V3","start":"09:00"}]}]}.
If none pass return {"plans":[]}."""


class WeeklyMove:
    """Only coded visit, child and therapist labels leave the app."""

    def __init__(self, board: Board, requested: int):
        self.board = board
        self.requested = requested
        self.times = {_hhmm(s): s for s in board.timetable.order}
        if requested not in self.times.values():
            raise ValueError("Choose a session time at this centre.")
        grouped = defaultdict(list)
        for row in board.on_day(board.weekday):
            grouped[row.patient_id].append(row)
        runs = [run for rows in grouped.values() for run in board.visits(rows)]
        runs.sort(key=lambda run: (board.base not in run, run[0].id))
        self.visits = {f"V{i}": run for i, run in enumerate(runs, 1)}
        self.labels = {child: f"C{i}" for i, child in enumerate(dict.fromkeys(r[0].patient_id for r in runs), 1)}
        self.original = runs[0][0].slot_index
        if requested == self.original:
            raise ValueError("The visit already starts then. Choose a different start time.")
        self.allowed = {}
        for label, run in self.visits.items():
            starts = {}
            for slot in board.timetable.order:
                block = board.timetable.block(slot, len(run))
                if slot == run[0].slot_index or not block:
                    continue
                if label != "V1" and run[0].patient_id == board.child:
                    continue
                if all(board.usable(item.therapist_id, board.weekday, dest) for item, dest in zip(run, block)):
                    starts[slot] = block
            self.allowed[label] = starts

    def start(self) -> dict:
        doctors = {}
        visits = []
        for label, run in self.visits.items():
            sequence = [doctors.setdefault(r.therapist_id, f"T{len(doctors) + 1}") for r in run]
            visits.append([label, self.labels[run[0].patient_id], _hhmm(run[0].slot_index), sequence,
                           [_hhmm(slot) for slot in self.allowed[label]]])
        return {"requested": _hhmm(self.requested), "times": list(self.times),
                "columns": ["visit", "child", "start", "therapists", "allowedStarts"], "visits": visits}

    def read(self, plan):
        """Expand visit starts locally. Never take session IDs or arbitrary edits from the model."""
        def fail(reason):
            return [], {}, [reason]

        entries = plan.get("moves") if isinstance(plan, dict) else None
        if not isinstance(entries, list) or not entries or plan.get("place"):
            return fail("Provide only moves for existing visits, including V1.")
        changes = {}
        for entry in entries:
            if not isinstance(entry, dict):
                return fail("Invalid visit.")
            label = str(entry.get("visit"))
            slot = self.times.get(str(entry.get("start")))
            if label in changes or slot not in self.allowed.get(label, {}):
                return fail("Choose a different allowed start for each changed visit.")
            changes[label] = slot
        if "V1" not in changes:
            return fail("V1 must move.")
        moves = {}
        occupied = []
        for label, run in self.visits.items():
            block = self.allowed[label][changes[label]] if label in changes else [r.slot_index for r in run]
            for item, dest in zip(run, block):
                if label in changes:
                    moves[item.id] = dest
                occupied.append((label, item, dest))
        for label, item, dest in occupied:
            if label not in changes:
                continue
            for other, row, target in occupied:
                if row.id == item.id:
                    continue
                if (item.therapist_id == row.therapist_id or item.patient_id == row.patient_id) and slots_overlap(dest, target):
                    return fail(f"{label} conflicts with {other} at {_hhmm(dest)}.")
        # Reject unrelated moves, including a separate cycle that has no bearing on V1.
        needed = {"V1"}
        while True:
            before = len(needed)
            for label, item, dest in occupied:
                if label not in needed:
                    continue
                for other in changes.keys() - needed:
                    if any((item.therapist_id == row.therapist_id or item.patient_id == row.patient_id)
                           and slots_overlap(dest, row.slot_index) for row in self.visits[other]):
                        needed.add(other)
            if len(needed) == before:
                break
        if changes.keys() - needed:
            return fail("Only move visits blocking V1 or its chain of moves.")
        if self.board.check([], moves):
            return fail("A recurring booking or waiting-time rule blocks this plan. Try another time.")
        return [], moves, []


def _version(board: Board) -> str:
    rows = [vars(row) for row in board.book.items if row.weekday == board.weekday
            and row.location_id == board.location_id]
    return hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()


def _rank(view, option):
    first = view.visits["V1"][0].id
    slot = next(m["slot"] for m in option["moves"] if m["entryId"] == first)
    distance = abs(slot_window(slot)[0] - slot_window(view.requested)[0])
    return distance, len(option["families"]), option["shiftMinutes"]


def preview(session: Session, body: dict, *, sessions=None, today: date | None = None,
            settings=None, transport=None) -> dict:
    """Plan without writing bookings. Keep the original request and reviewed options server-side."""
    board = Board(session, body, today or today_ist())
    view = WeeklyMove(board, _number(body, "slot", "Choose a new start time."))
    session.close()
    options = ask_ai(board, sessions=sessions, transport=transport, settings=settings, view=view,
                     system=SYSTEM, rank=lambda option: _rank(view, option))
    # Also check simple alternatives without displacing another child, even if AI is unavailable.
    for slot in view.allowed["V1"]:
        _, moves, errors = view.read({"moves": [{"visit": "V1", "start": _hhmm(slot)}]})
        if not errors:
            options.append(board.option([], moves, "free"))
    selected = {}
    first = view.visits["V1"][0].id
    for option in sorted(options, key=lambda o: _rank(view, o)):
        slot = next(m["slot"] for m in option["moves"] if m["entryId"] == first)
        start = _hhmm(slot)
        if start in selected:
            continue
        selected[start] = {"start": start, "exact": slot == view.requested, "planner": option["planner"],
                           "families": option["families"], "moves": option["moves"]}
        if slot == view.requested or len(selected) == 2:
            break
    return {"version": _version(board), "weekday": DAY_NAMES[board.weekday],
            "effective": first_day(board.start, board.weekday).isoformat(),
            "original": _hhmm(view.original), "requested": _hhmm(view.requested),
            "options": list(selected.values())}


def apply(session: Session, request: dict, result: dict, index: int, *, actor: str,
          today: date | None = None) -> int:
    """Revalidate the entire selected rearrangement before saving it in one transaction."""
    _prepare_write(session)
    board = Board(session, request, today or today_ist())
    if _version(board) != result["version"]:
        raise ValueError("The weekly timetable changed. Please drag the visit again.")
    if type(index) is not int or not 0 <= index < len(result["options"]):
        raise ValueError("Choose a previewed option.")
    view = WeeklyMove(board, request["slot"])
    moves = {m["entryId"]: m["slot"] for m in result["options"][index]["moves"]}
    proposed = [{"visit": label, "start": _hhmm(moves[run[0].id])}
                for label, run in view.visits.items() if run[0].id in moves]
    _, checked, errors = view.read({"moves": proposed})
    if errors or checked != moves:
        raise ValueError("This option no longer fits. Please drag the visit again.")
    _, changes = board.plan([], moves)
    save_batch(session, board.start, [("move", old, new) for old, new in changes],
               actor=actor, label="Move weekly visit")
    return len(changes)
