"""Rank validated Fixed Schedule visits from free slots, AI and OR-Tools.

Only the child being scheduled may have one empty session. Other visits move
as units. Recheck the selected bookings before writing any changes.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from dataclasses import dataclass, replace
from datetime import date
import itertools
import json
import logging
import time
from urllib.error import HTTPError, URLError

from sqlalchemy.orm import Session

from scheduling.slot_config import slot_window, slots_overlap
from scheduling.types import meeting_blocks_slot
from services import move_ai
from services.fixed_schedule import (
    Book, Placement, _clock, _covers, _hhmm, _number, _prepare_write, _read_change, ended, first_day, parse_start,
    save_batch, today_ist,
)
from services.shift_service import centre_timetable, clock_key
from services.therapist_work_days import DAY_NAMES, days_for

LOGGER = logging.getLogger(__name__)
MAX_OPTIONS = 2
DISPLAY_LIMIT = 4
MAX_MOVED = 4  # More families than this is not a small change.
SOLVER_SECONDS = 5.0
NOT_FOR_NEW = {"OUTSIDE_SHIFT", "DAY_OFF", "THERAPIST_SCHOOL_GOING", "TWO_CENTRES"}


@dataclass(frozen=True)
class Need:
    """One therapy the child still needs, and who gives it in the plan."""

    department_id: int
    therapists: tuple[int, ...]
    remaining: int


@dataclass(frozen=True)
class Added:
    department_id: int
    therapist_id: int
    weekday: int
    slot_index: int


class Board:
    """The timetable from the start date, seen from the child who was just added."""

    def __init__(self, session: Session, body: dict, today: date):
        self.start = parse_start(body.get("startDate"), today)
        self.location_id = _number(body, "locationId", "Choose a centre.")
        self.book = Book(session)
        self.size: int | None = None
        self.draft = body.get("action") == "add"
        if self.draft:
            change = _read_change(session, body, today)
            if change.blocked:
                raise ValueError(change.problems[0]["message"])
            self.base = change.new
        else:
            entry_id = _number(body, "entryId", "Choose a slot in the timetable.")
            self.base = next((item for item in self.book.items if item.id == entry_id
                              and item.location_id == self.location_id), None)
            if self.base is None or not _covers(self.base, first_day(self.start, self.base.weekday)):
                raise ValueError("This slot has changed. Refresh the timetable and try again.")
        self.child, self.weekday = self.base.patient_id, self.base.weekday
        self.timetable = centre_timetable(session, self.location_id)
        self.needs = self._needs()
        if self.draft:
            self.requested = Added(self.base.department_id, self.base.therapist_id, self.weekday, self.base.slot_index)
            if self.check([self.requested], {}):
                raise ValueError("This slot is outside the remaining plan. Review the manual booking instead.")

    def _needs(self) -> list[Need]:
        found = []
        plans = [row for row in self.book.plans[self.child] if row.location_id in (None, self.location_id)]
        for department_id in dict.fromkeys(row.department_id for row in plans):
            left = (self.book.weekly_target(self.child, department_id)
                    - self.book.weekly_count(self.child, department_id, self.start))
            if left > 0:
                found.append(Need(department_id, tuple(dict.fromkeys(
                    row.assigned_therapist_id for row in plans if row.department_id == department_id)), left))
        return found

    # ------------------------------------------------------------------ the day
    def on_day(self, weekday: int) -> list[Placement]:
        """This centre's slots that are running on the first such day from the start date."""
        return [item for item in self.book.items if item.weekday == weekday and item.location_id == self.location_id
                and _covers(item, first_day(self.start, weekday))]

    def visits(self, items: list[Placement]) -> list[tuple[Placement, ...]]:
        """One child's slots on a day, split into back-to-back visits in clock order."""
        runs: list[list[Placement]] = []
        for item in sorted(items, key=lambda item: clock_key(item.slot_index)):
            if runs and (runs[-1][-1].slot_index, item.slot_index) in self.timetable.links:
                runs[-1].append(item)
            else:
                runs.append([item])
        return [tuple(run) for run in runs]

    def child_visits(self, patient_id: int) -> list[tuple[Placement, ...]]:
        return self.visits([item for item in self.on_day(self.weekday) if item.patient_id == patient_id])

    def usable(self, therapist_id: int, weekday: int, slot: int) -> bool:
        """Whether this clinician works then and the time is open to therapy, whoever is booked."""
        row = self.book.therapists.get(therapist_id)
        return (row is not None and row.active and row.location_id == self.location_id
                and therapist_id not in self.book.school_doctors
                and weekday in days_for(self.book.work_days, therapist_id)
                and slot in self.book.shifts.therapist_sessions(therapist_id, row.location_id)
                and not meeting_blocks_slot(self.book.meetings, self.location_id, weekday, slot))

    # ------------------------------------------------------------------ checking an idea
    def plan(self, adds: list[Added], moves: dict[int, int]) -> tuple[list[Placement], list[tuple]]:
        """The timetable after an idea, and its (old, new) changes."""
        by_id = {item.id: item for item in self.book.items}
        changes = [(None, Placement(self.location_id, add.weekday, add.slot_index, add.therapist_id, self.child,
                                    add.department_id, first_day(self.start, add.weekday))) for add in adds]
        for entry_id, slot in moves.items():
            old = by_id.get(entry_id)
            if (old is None or old.location_id != self.location_id
                    or not _covers(old, first_day(self.start, old.weekday))):
                raise ValueError("The timetable changed since these suggestions were made. Look again.")
            changes.append((old, replace(old, id=None, slot_index=slot, start_date=first_day(self.start, old.weekday))))
        gone = {old.id for old, _ in changes if old is not None}
        items = [item for item in self.book.items if item.id not in gone]
        items += [left for old, _ in changes if old is not None and (left := ended(old, self.start))]
        return items + [new for _, new in changes], changes

    def check(self, adds: list[Added], moves: dict[int, int], *,
              child_label: Callable[[int], str] | None = None) -> list[str]:
        """Every reason an idea cannot be used; empty when it can."""
        describe_child = child_label or self.book.child
        items, changes = self.plan(adds, moves)
        after = copy.copy(self)
        after.book = copy.copy(self.book)
        after.book.items = items
        problems = []
        for old, new in changes:
            problems += [problem["message"] for problem in after.book.blocks(new, child_label=describe_child)]
            prior = self.book.warnings(old, child_label=describe_child) if old is not None else []
            new_codes = NOT_FOR_NEW - {warning["code"] for warning in prior}
            problems += [w["message"] for w in after.book.warnings(new, child_label=describe_child)
                         if w["code"] in new_codes]
            if new.slot_index not in self.timetable.order:
                problems.append(f"{_clock(new.slot_index)} is not one of this centre's session times.")
        for add in adds:
            need = next((need for need in self.needs if need.department_id == add.department_id), None)
            if need is None or add.therapist_id not in need.therapists:
                problems.append(f"{self.book.therapy(add.department_id)} with {self.book.doctor(add.therapist_id)} "
                                "is not still needed in the child's plan.")
            elif sum(other.department_id == add.department_id for other in adds) > need.remaining:
                problems.append(f"{self.book.therapy(add.department_id)} needs only {need.remaining} more a week.")
            if sum(item.patient_id == self.child and item.department_id == add.department_id
                   for item in after.on_day(add.weekday)) > 1:
                problems.append(f"{self.book.therapy(add.department_id)} would be twice on {DAY_NAMES[add.weekday]}.")
        moved = {(old.patient_id, old.weekday) for old, _ in changes if old is not None}
        for patient_id, weekday in moved:
            def count(board, patient_id=patient_id, weekday=weekday):
                return len(board.visits([i for i in board.on_day(weekday) if i.patient_id == patient_id]))
            if count(after) > count(self):
                problems.append(f"{describe_child(patient_id)}'s visit would no longer be back to back.")
            elif after.waits_longer(self, patient_id, weekday):
                problems.append(f"{describe_child(patient_id)} would wait longer between therapies.")
        return list(dict.fromkeys(problems))

    def waits_longer(self, before: Board, patient_id: int, weekday: int) -> bool:
        """For a child with separate visits that day: whether the day now lasts longer."""
        def length(board: Board) -> int:
            windows = [slot_window(i.slot_index) for i in board.on_day(weekday) if i.patient_id == patient_id]
            return max(end for _, end in windows) - min(start for start, _ in windows)
        separate = len(self.visits([i for i in self.on_day(weekday) if i.patient_id == patient_id])) > 1
        return separate and length(self) > length(before)

    # ------------------------------------------------------------------ free slots
    def free_slots(self) -> list[dict]:
        found = []
        run = (self.base,) if self.draft else next(run for run in self.child_visits(self.child) if self.base in run)
        for need in self.needs:
            slots = []
            has_work_time = has_clinician_gap = False
            for weekday in range(6):
                for slot in self.timetable.order:
                    for therapist_id in need.therapists:
                        if not self.usable(therapist_id, weekday, slot):
                            continue
                        has_work_time = True
                        add = Added(need.department_id, therapist_id, weekday, slot)
                        if any(item.therapist_id == therapist_id and item.weekday == weekday
                               and _covers(item, first_day(self.start, weekday))
                               and slots_overlap(item.slot_index, slot) for item in self.book.items):
                            continue
                        has_clinician_gap = True
                        if self.check([add], {}):
                            continue
                        beside = weekday == self.weekday and (
                            (slot, run[0].slot_index) in self.timetable.links
                            or (run[-1].slot_index, slot) in self.timetable.links)
                        slots.append({**self.described(add), "besideVisit": beside})
            slots.sort(key=lambda item: ((item["weekday"] - self.weekday) % 6, clock_key(item["slot"])))
            away = [self.book.doctor(value) for value in need.therapists
                    if not any(self.usable(value, day, slot) for day in range(6) for slot in self.timetable.order)]
            reason = ""
            if not slots:
                if not has_work_time:
                    reason = "No eligible working times outside meetings at this centre."
                elif not has_clinician_gap:
                    reason = "All eligible clinician times are booked Monday to Saturday."
                else:
                    reason = "No matching time for the child and clinician under the current bookings and rules."
            found.append({"departmentId": need.department_id, "therapy": self.book.therapy(need.department_id),
                          "remaining": need.remaining, "therapists": [self.book.doctor(v) for v in need.therapists],
                          "slots": slots, "unavailable": away, "noSlotReason": reason})
        return found

    def described(self, add: Added) -> dict:
        return {"departmentId": add.department_id, "therapy": self.book.therapy(add.department_id),
                "therapistId": add.therapist_id, "therapist": self.book.doctor(add.therapist_id),
                "weekday": add.weekday, "day": DAY_NAMES[add.weekday], "slot": add.slot_index,
                "time": _hhmm(add.slot_index)}

    # ------------------------------------------------------------------ back to back
    def windows(self, length: int):
        """Yield continuous windows first, then windows with one internal slot omitted."""
        for gap in (0, 1):
            for first in self.timetable.order:
                block = self.timetable.block(first, length + gap)
                if not block:
                    continue
                if not gap:
                    yield block
                    continue
                for i in range(1, length):
                    yield block[:i] + block[i+1:]

    def wait(self, adds: list[Added]) -> tuple[str, int]:
        """Return the skipped slot and actual elapsed minutes between the two therapies."""
        slots = [a.slot_index for a in adds]
        if not self.draft:
            slots.extend(i.slot_index for run in self.child_visits(self.child) if self.base in run for i in run)
        slots.sort(key=clock_key)
        for left, right in zip(slots, slots[1:]):
            if (left, right) not in self.timetable.links:
                block = self.timetable.block(left, 3)
                if block and block[2] == right:
                    return _hhmm(block[1]), slot_window(right)[0] - slot_window(left)[1]
        return "", 0

    def arrangements(self) -> list[list[Added]]:
        """One of each outstanding therapy, with at most one gap across the visit."""
        visits = self.child_visits(self.child)
        run = () if self.draft else next(run for run in visits if self.base in run)
        mine = [item.slot_index for item in run]
        here = {item.department_id for visit in visits for item in visit}
        needs = [need for need in self.needs if need.department_id not in here]
        sizes = [self.size] if self.size is not None else range(len(needs), 0, -1)
        for size in sizes:
            found = []
            for wanted in itertools.combinations(needs, size):
                if self.draft and self.weekday == self.base.weekday and not any(
                        n.department_id == self.base.department_id for n in wanted):
                    continue
                for window in self.windows(len(mine) + size):
                    if not set(mine) <= set(window):
                        continue
                    if self.draft and self.weekday == self.base.weekday and self.base.slot_index not in window:
                        continue
                    empty = [slot for slot in window if slot not in mine]
                    for order in itertools.permutations(wanted):
                        choices = [[Added(need.department_id, value, self.weekday, slot) for value in need.therapists
                                    if self.usable(value, self.weekday, slot)] for need, slot in zip(order, empty)]
                        for option in itertools.product(*choices):
                            if not self.draft or self.weekday != self.base.weekday or self.requested in option:
                                found.append(list(option))
            if found:
                return found
        return []

    def option(self, adds: list[Added], moves: dict[int, int], planner: str, reason: str = "") -> dict:
        """An idea as staff see it."""
        by_id = {item.id: item for item in self.book.items}
        moves = {key: slot for key, slot in moves.items() if by_id[key].slot_index != slot}
        families: dict[int, list[dict]] = {}
        shift = 0
        for entry_id, slot in moves.items():
            item = by_id[entry_id]
            shift += abs(slot_window(slot)[0] - slot_window(item.slot_index)[0])
            families.setdefault(item.patient_id, []).append({
                "therapy": self.book.therapy(item.department_id), "therapist": self.book.doctor(item.therapist_id),
                "from": _hhmm(item.slot_index), "to": _hhmm(slot)})
        kept = [{"therapy": self.book.therapy(item.department_id), "therapist": self.book.doctor(item.therapist_id),
                 "time": _hhmm(item.slot_index), "new": False}
                for item in (() if self.draft else next(run for run in self.child_visits(self.child) if self.base in run))]
        visit = kept + [{"therapy": self.book.therapy(a.department_id), "therapist": self.book.doctor(a.therapist_id),
                         "time": _hhmm(a.slot_index), "new": True} for a in adds]
        here = {item.department_id for run in self.child_visits(self.child) for item in run}
        placed = here | {add.department_id for add in adds}
        gap, wait = self.wait(adds) if adds else ("", 0)
        return {"gapTime": gap, "waitMinutes": wait, "day": DAY_NAMES[self.weekday], "adds": [{"departmentId": a.department_id, "therapistId": a.therapist_id, "weekday": a.weekday,
                          "slot": a.slot_index} for a in adds],
                "moves": [{"entryId": key, "slot": slot} for key, slot in moves.items()],
                "visit": sorted(visit, key=lambda item: item["time"]), "planner": planner, "reason": reason,
                "families": [{"child": self.book.child(key), "code": self.book.patients[key].patient_code,
                              "sessions": sorted(value, key=lambda item: item["to"])}
                             for key, value in families.items()],
                "shiftMinutes": shift,
                "leftOut": [self.book.therapy(n.department_id) for n in self.needs if n.department_id not in placed]}

    def without_moves(self) -> dict | None:
        return next((self.option(adds, {}, "free") for adds in self.arrangements() if not self.check(adds, {})), None)


# ---------------------------------------------------------------------- first answer: free slots
def suggestions(session: Session, body: dict, *, today: date | None = None) -> dict:
    """Free slots for the child's other therapies, and whether back to back needs others to move."""
    board = Board(session, body, today or today_ist())
    if board.draft:
        return {"child": board.book.child(board.child), "day": DAY_NAMES[board.weekday],
                "weekday": board.weekday, "needs": board.free_slots(), "canPlan": True}
    here = {item.department_id for run in board.child_visits(board.child) for item in run}
    others = [need for need in board.needs if need.department_id not in here]
    together = board.without_moves() if others else None
    if together:
        note = ""
    elif not others:
        note = "Every therapy in the plan is already on this day or has all its weekly sessions."
    elif not board.arrangements():
        note = "A visit with at most one gap isn’t possible on this day."
    else:
        note = ""
    return {"child": board.book.child(board.child), "day": DAY_NAMES[board.weekday], "weekday": board.weekday,
            "needs": board.free_slots(), "together": together, "note": note,
            "canPlan": bool(others and not note)}


# ---------------------------------------------------------------------- the solver (backup)
def solve(board: Board, *, seconds: float = SOLVER_SECONDS) -> list[dict]:
    """Find distinct visits, minimizing families, total displacement, then waiting."""
    from ortools.sat.python import cp_model

    arrangements = board.arrangements()
    if not arrangements:
        return []
    day = board.on_day(board.weekday)
    visits = [run for patient_id in sorted({item.patient_id for item in day} - {board.child})
              for run in board.child_visits(patient_id)]
    model = cp_model.CpModel()
    busy: dict[tuple, list] = {}

    def occupy(item: Placement, slot: int, literal) -> None:
        for key in (("doctor", item.therapist_id), ("child", item.patient_id)):
            busy.setdefault(key, []).append((*slot_window(slot), literal))

    in_play = {item.id for run in visits for item in run}
    for item in board.book.items:  # Other centres, this child's own slots and later start dates stay put.
        if item.weekday == board.weekday and item.id not in in_play and (
                item.end_date is None or item.end_date >= first_day(board.start, item.weekday)):
            occupy(item, item.slot_index, None)
    placed = []
    windows: dict[int, list[tuple[int, int]]] = {}
    for item in day:
        windows.setdefault(item.patient_id, []).append(slot_window(item.slot_index))
    for index, run in enumerate(visits):
        old = [slot_window(item.slot_index) for item in run]
        rest = [window for window in windows[run[0].patient_id] if window not in old]
        length = max(end for _, end in old + rest) - min(begin for begin, _ in old + rest)
        choices = []
        for first in {run[0].slot_index, *board.timetable.order}:
            stay = first == run[0].slot_index
            block = tuple(item.slot_index for item in run) if stay else board.timetable.block(first, len(run))
            if block is None or (not stay and any(
                    slot not in board.book.shifts.therapist_sessions(item.therapist_id, board.location_id)
                    or meeting_blocks_slot(board.book.meetings, board.location_id, board.weekday, slot)
                    for item, slot in zip(run, block))):
                continue
            new = [slot_window(slot) for slot in block] + rest
            if rest and not stay and max(end for _, end in new) - min(begin for begin, _ in new) > length:
                continue  # A child with another visit that day must not wait longer.
            literal = model.NewBoolVar(f"v{index}_{first}")
            choices.append((literal, block, stay))
            for item, slot in zip(run, block):
                occupy(item, slot, literal)
        model.AddExactlyOne(literal for literal, _, _ in choices)
        placed.append((run, choices))
    picks = []
    for index, adds in enumerate(arrangements):
        literal = model.NewBoolVar(f"a{index}")
        picks.append((literal, adds))
        for add in adds:
            occupy(replace(board.base, therapist_id=add.therapist_id), add.slot_index, literal)
    model.AddExactlyOne(literal for literal, _ in picks)
    for items in busy.values():
        for moment in {item[0] for item in items}:
            covering = [item for item in items if item[0] <= moment < item[1]]
            literals = [item[2] for item in covering if item[2] is not None]
            if literals:
                model.Add(sum(literals) <= (0 if len(literals) < len(covering) else 1))
    changes = {}
    minutes = []
    for run, choices in placed:
        for literal, block, stay in choices:
            if not stay:
                changes.setdefault(run[0].patient_id, []).append(literal)
                minutes.append(literal * sum(abs(slot_window(slot)[0] - slot_window(item.slot_index)[0])
                                             for item, slot in zip(run, block)))
    families = []
    for patient, literals in changes.items():
        moved = model.NewBoolVar(f"moved_{patient}")
        model.AddMaxEquality(moved, literals)
        families.append(moved)
    model.Add(sum(families) <= MAX_MOVED)
    # A day has fewer than 1440 minutes. Each priority dominates all lower priorities.
    wait = sum(literal * board.wait(adds)[1] for literal, adds in picks)
    model.Minimize((sum(families) * (1440 * len(day) + 1) + sum(minutes)) * 1440 + wait)
    results = []
    solver = cp_model.CpSolver()
    solver.parameters.num_workers, solver.parameters.random_seed = 4, 20260908
    deadline = time.monotonic() + seconds
    for _ in range(DISPLAY_LIMIT + 5):
        solver.parameters.max_time_in_seconds = max(0.1, deadline - time.monotonic())
        if solver.Solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        adds = next(adds for literal, adds in picks if solver.Value(literal))
        moves, chosen = {}, [next(literal for literal, _ in picks if solver.Value(literal))]
        for run, choices in placed:
            literal, block, stay = next(choice for choice in choices if solver.Value(choice[0]))
            chosen.append(literal)
            if not stay:
                moves.update({item.id: slot for item, slot in zip(run, block) if item.slot_index != slot})
        if not board.check(adds, moves):
            results.append(board.option(adds, moves, "solver" if moves else "free"))
            # Find a different therapy placement, not a worse way of freeing the same slots.
            model.Add(chosen[0] == 0)
        else:
            model.AddBoolOr([literal.Not() for literal in chosen])
        if len(results) >= DISPLAY_LIMIT or time.monotonic() >= deadline:
            break
    return results


# ---------------------------------------------------------------------- the AI planner
SYSTEM = """You plan a children's therapy centre's weekly timetable for one weekday. Child C1 was just given one slot.
Keep the requested time.
Find the SMALLEST change that makes this possible while EVERY rule holds:
- A therapist sees one child per session. A child is in one place at a time.
- C1's existing sessions stay where they are. Put each therapy in "place" once, with one of its listed therapists,
  with at most ONE empty session in total between C1's therapies, never across lunch.
- Other children may move only to another time on the same day, with the same therapists. A visit (V1, V2, ...) moves
  as a whole: give its new start time and its sessions follow back to back in the same order.
- A child with two separate visits that day must not end up with a longer day than now.
- Therapists work only in the sessions listed for them. FREE = nobody booked. MEETING and FIXED cannot be used.
- Sessions next to each other in "backToBack" may follow one another; lunch breaks a visit.
Prefer, in this order: move as few children as possible; move them by as little total time as possible; then minimize C1 waiting. Chains are allowed.
Test every plan with check_plan before you give it. Give up to 2 plans that pass, smallest first.
Reply with JSON only:
{"plans":[{"place":[{"therapy":"...","therapist":"...","time":"HH:MM"}],"moves":[{"visit":"V3","start":"HH:MM"}],
"reason":"one short, plain sentence"}]}
If nothing works, reply {"plans":[]}."""

TOOLS = [{"type": "function", "function": {
    "name": "check_plan", "description": "Check a plan against every rule for the whole day.",
    "parameters": {"type": "object", "properties": {
        "place": {"type": "array", "items": {"type": "object", "properties": {
            "therapy": {"type": "string"}, "therapist": {"type": "string"}, "time": {"type": "string"}},
            "required": ["therapy", "therapist", "time"]}},
        "moves": {"type": "array", "items": {"type": "object", "properties": {
            "visit": {"type": "string"}, "start": {"type": "string"}}, "required": ["visit", "start"]}}},
        "required": ["place", "moves"]}}}]


class DayView:
    """The day as the AI sees it: children and visits only as labels, never names or IDs."""

    def __init__(self, board: Board):
        self.board = board
        self.arrangements = board.arrangements()
        order = [board.child, *sorted({item.patient_id for item in board.on_day(board.weekday)} - {board.child})]
        self.labels = {patient_id: f"C{number}" for number, patient_id in enumerate(order, start=1)}
        self.visits = {}
        for patient_id in order[1:]:
            for run in board.child_visits(patient_id):
                self.visits[f"V{len(self.visits) + 1}"] = run
        self.times = {_hhmm(slot): slot for slot in board.timetable.order}
        self.therapies = {need.department_id for adds in self.arrangements for need in adds}

    def start(self) -> dict:
        board, book = self.board, self.board.book
        day = board.on_day(board.weekday)
        inside = {item.id for item in day}
        later = [item for item in book.items if item.weekday == board.weekday and item.id not in inside
                 and (item.end_date is None or item.end_date >= first_day(board.start, item.weekday))]
        lines = []
        for row in sorted(book.therapists.values(), key=lambda row: row.name):
            if row.location_id != board.location_id or not row.active:
                continue
            sessions = []
            for slot in sorted(set(book.shifts.therapist_sessions(row.id, row.location_id))
                               | {i.slot_index for i in day if i.therapist_id == row.id}, key=clock_key):
                here = next((i for i in day if i.therapist_id == row.id and i.slot_index == slot), None)
                if here:
                    text = self.labels[here.patient_id]
                elif meeting_blocks_slot(book.meetings, board.location_id, board.weekday, slot):
                    text = "MEETING"
                elif any(i.therapist_id == row.id and i.slot_index == slot for i in later):
                    text = "FIXED"
                else:
                    text = "FREE"
                sessions.append(f"{_hhmm(slot)} {text}")
            lines.append(f"{row.name}: " + " | ".join(sessions))

        def told(run) -> str:
            return " + ".join(f"{_hhmm(i.slot_index)} {book.therapy(i.department_id)} with {book.doctor(i.therapist_id)}"
                              for i in run)
        needs = [need for need in board.needs if need.department_id in self.therapies]
        return {"day": DAY_NAMES[board.weekday],
                "C1": [told(run) for run in board.child_visits(board.child)],
                "besideThisSession": _hhmm(board.base.slot_index),
                "place": [{"therapy": book.therapy(n.department_id), "therapists": [book.doctor(t) for t in n.therapists]}
                          for n in needs],
                "backToBack": [f"{_hhmm(a)}-{_hhmm(b)}" for a, b in sorted(board.timetable.links, key=lambda x: clock_key(x[0]))],
                "therapists": lines,
                "visits": [f"{label} ({self.labels[run[0].patient_id]}): {told(run)}" for label, run in self.visits.items()]}

    def read(self, plan: object) -> tuple[list[Added], dict[int, int], list[str]]:
        """Turn the AI's plan into a checked idea."""
        if not isinstance(plan, dict):
            return [], {}, ["give place and moves"]
        board, book, adds, moves = self.board, self.board.book, [], {}
        for item in plan.get("place") or []:
            item = item if isinstance(item, dict) else {}
            same = lambda a, b: " ".join(str(a or "").upper().split()) == " ".join(str(b or "").upper().split())  # noqa: E731
            match = next(((need, value) for need in board.needs for value in need.therapists
                          if same(book.therapy(need.department_id), item.get("therapy"))
                          and same(book.doctor(value), item.get("therapist"))), None)
            slot = self.times.get(str(item.get("time", "")).strip())
            if match is None or slot is None:
                return [], {}, [f"{item.get('therapy')} with {item.get('therapist')} at {item.get('time')} is not a choice"]
            adds.append(Added(match[0].department_id, match[1], board.weekday, slot))
        wanted = [sorted((a.department_id, a.therapist_id, a.slot_index) for a in option) for option in self.arrangements]
        if sorted((a.department_id, a.therapist_id, a.slot_index) for a in adds) not in wanted:
            return [], {}, ["C1 may have at most one gap and cannot cross lunch, with each therapy placed once in a session its therapist works"]
        for item in plan.get("moves") or []:
            item = item if isinstance(item, dict) else {}
            run = self.visits.get(str(item.get("visit", "")).strip().upper())
            first = self.times.get(str(item.get("start", "")).strip())
            block = board.timetable.block(first, len(run)) if run and first is not None else None
            if block is None or run[0].id in moves:
                return [], {}, [f"{item.get('visit')} cannot start at {item.get('start')}"]
            moves.update({entry.id: slot for entry, slot in zip(run, block)})
        moves = {key: slot for key, slot in moves.items()
                 if next(i for i in board.book.items if i.id == key).slot_index != slot}
        moved = {i.patient_id for i in board.book.items if i.id in moves}
        if len(moved) > MAX_MOVED:
            return [], {}, [f"at most {MAX_MOVED} other children may move"]
        return adds, moves, board.check(adds, moves, child_label=self.child_label)

    def child_label(self, patient_id: int) -> str:
        """Use a generic label for children outside the preview, including future bookings."""
        return self.labels.get(patient_id, "another child")


def ask_ai(board: Board, *, sessions=None, transport=None, settings: dict | None = None,
           view=None, system=SYSTEM, rank=None) -> list[dict]:
    """The AI's checked ideas, best first; an empty list whenever it cannot help. Never raises."""
    settings = settings or move_ai.config()
    if not settings["key"] and transport is None:
        return []
    centre, total = move_ai._slots(board.location_id, settings)
    if not centre.acquire(timeout=3):
        return []
    if not total.acquire(timeout=3):
        centre.release()
        return []
    began = time.monotonic()
    record = {"for": "fixed_schedule", "status": "error", "rounds": 0, "valid": 0}
    options: list[dict] = []
    try:
        if not move_ai._usage_ok(sessions, board.location_id, settings["daily_limit"]):
            record["status"] = "limit"
            return []
        view = view or DayView(board)
        call = transport or (lambda messages, timeout: move_ai._call(settings, messages, timeout, TOOLS))
        messages = [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(view.start())}]
        deadline = began + settings["timeout"]
        record["status"] = "no_valid_plan"
        for _ in range(move_ai.MAX_ROUNDS):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                record["status"] = "timeout"
                break
            record["rounds"] += 1
            reply = call(messages, remaining)["choices"][0]["message"]
            messages.append({key: value for key, value in reply.items()
                             if key in ("role", "content", "tool_calls", "_items")})
            if reply.get("tool_calls"):
                for tool in reply["tool_calls"]:
                    try:
                        problems = view.read(json.loads(tool["function"].get("arguments") or "{}"))[2]
                    except (ValueError, TypeError, AttributeError):
                        problems = ["the plan could not be read"]
                    messages.append({"role": "tool", "tool_call_id": tool["id"],
                                     "content": json.dumps({"valid": not problems, "problems": problems[:8]})})
                continue
            try:
                answer = move_ai._parse(reply.get("content") or "")
            except ValueError:
                answer = {}
            plans = answer.get("plans") if isinstance(answer, dict) else None
            if plans == []:
                break
            problems = []
            for plan in plans if isinstance(plans, list) else []:
                adds, moves, wrong = view.read(plan)
                if wrong:
                    problems += wrong[:4]
                    continue
                reason = str(plan.get("reason", ""))[:300]
                for patient_id, label in sorted(view.labels.items(), key=lambda item: -len(item[1])):
                    reason = reason.replace(label, board.book.child(patient_id))
                option = board.option(adds, moves, "ai", reason)
                if all((option["adds"], option["moves"]) != (other["adds"], other["moves"]) for other in options):
                    options.append(option)
            if options:
                record["status"] = "ok"
                break
            messages.append({"role": "user", "content": "None of those plans pass: " + "; ".join(
                problems or ["reply with the JSON asked for"]) + ". Try again, or reply {\"plans\":[]}."})
    except (HTTPError, URLError, OSError) as exc:
        record["status"], record["error"] = "timeout" if isinstance(exc, TimeoutError) else "error", type(exc).__name__
        LOGGER.warning("Fixed schedule AI request failed: %s", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - staff still get the solver's answer.
        record["status"], record["error"] = "error", type(exc).__name__
        LOGGER.exception("Fixed schedule AI planning failed")
    finally:
        record["valid"], record["ms"] = len(options), int((time.monotonic() - began) * 1000)
        total.release()
        centre.release()
        move_ai._audit(sessions, board.location_id, record)
    return sorted(options, key=rank or (lambda item: (len(item["families"]), item["shiftMinutes"])))[:MAX_OPTIONS]


def rank_options(options: list[dict]) -> list[dict]:
    """Keep the least disruptive way to deliver each distinct child timetable."""
    grouped = {}
    for option in sorted(options, key=lambda o: (len(o["families"]), o["shiftMinutes"], o["waitMinutes"])):
        key = tuple(sorted((a["weekday"], a["slot"], a["departmentId"], a["therapistId"])
                           for a in option["adds"]))
        grouped.setdefault(key, option)
    return list(grouped.values())[:DISPLAY_LIMIT]


def back_to_back(session: Session, body: dict, *, sessions=None, transport=None, settings: dict | None = None,
                 today: date | None = None) -> dict:
    """Compare both planners for the requested visit. Try other days before smaller groups."""
    board = Board(session, body, today or today_ist())
    session.close()
    requested = board.weekday
    system = SYSTEM
    if board.draft:
        total = len(board.needs)
        system = SYSTEM.replace("Child C1 was just given one slot.", "C1 has no new booking yet.").replace(
            "Keep the requested time.",
            f"Include {board.book.therapy(board.base.department_id)} with "
            f"{board.book.doctor(board.base.therapist_id)} at {_hhmm(board.base.slot_index)} in place.")
    else:
        here = {item.department_id for run in board.child_visits(board.child) for item in run}
        total = sum(n.department_id not in here for n in board.needs)
    for size in range(total, 0, -1):
        board.weekday, board.size = requested, size
        options = []
        if size == total and board.arrangements():
            options = ask_ai(board, system=system, sessions=sessions, transport=transport, settings=settings)
        options.extend(solve(board))
        if board.draft and (not options or size < total):
            alternatives = [day for day in range(6) if day != requested]
            free_by_day = []
            for day in alternatives:
                board.weekday = day
                free = []
                for adds in board.arrangements():
                    if not board.check(adds, {}):
                        free.append(board.option(adds, {}, "free"))
                        if len(free) == DISPLAY_LIMIT:
                            break
                free_by_day.append(free)
            # For equal costs, offer different weekdays before more times on the same day.
            options.extend(group[i] for i in range(DISPLAY_LIMIT) for group in free_by_day if i < len(group))
            if not options:
                for day in alternatives:
                    board.weekday = day
                    options.extend(solve(board, seconds=1.0))
        if options:
            options = rank_options(options)
            note = ""
            if size < total:
                note = f"Found room for {size} of {total} requested therapies. No larger group was found."
            elif options[0]["day"] != DAY_NAMES[requested]:
                note = f"No full visit found at the selected time on {DAY_NAMES[requested]}. Try another day."
            return {"options": options, "note": note}
    return {"options": [], "note": "No suitable visit found with at most one empty session."}


# ---------------------------------------------------------------------- accepting
def accept(session: Session, body: dict, *, actor: str, today: date | None = None) -> dict:
    """Save the slots staff chose and any moves that go with them: all of them, or none."""
    _prepare_write(session)
    board = Board(session, body, today or today_ist())
    adds, moves = [], {}
    chosen, moving = body.get("adds"), body.get("moves", [])
    if not isinstance(chosen, list) or not isinstance(moving, list) or not 1 <= len(chosen) <= 20 or len(moving) > 20:
        raise ValueError("Choose at least one slot.")
    for item in chosen:
        if not isinstance(item, dict):
            raise ValueError("Choose a slot from the suggestions.")
        add = Added(*(_number(item, key, "Choose a slot from the suggestions.")
                      for key in ("departmentId", "therapistId", "weekday", "slot")))
        if add.weekday > 5:
            raise ValueError("Choose a day from Monday to Saturday.")
        adds.append(add)
    for item in moving:
        if not isinstance(item, dict):
            raise ValueError("Choose a slot from the suggestions.")
        moves[_number(item, "entryId", "Choose a slot from the suggestions.")] = _number(
            item, "slot", "Choose a slot from the suggestions.")
    if moves:
        affected = [i for i in board.book.items if i.id in moves]
        days = {a.weekday for a in adds}
        if (len(days) != 1 or len({i.patient_id for i in affected}) > MAX_MOVED
                or any(i.patient_id == board.child or i.weekday not in days for i in affected)):
            raise ValueError("Review the other families' moves again.")
    problems = board.check(adds, moves)
    if problems:
        raise ValueError("This can no longer be saved: " + " ".join(problems))
    _, changes = board.plan(adds, moves)
    save_batch(session, board.start, [("move" if old else "add", old, new) for old, new in changes],
               actor=actor, label="Apply weekly suggestions")
    moved = {old.patient_id for old, _ in changes if old is not None}
    return {"child": board.book.child(board.child), "added": len(adds), "weekday": adds[0].weekday,
            "moved": sorted(board.book.child(value) for value in moved)}
