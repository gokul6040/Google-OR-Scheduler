"""Drag-to-move a child's visit with the smallest change that keeps every rule (decided 25 Nov 2026).

Staff drag a visit to a new start time. The whole package (a child's back-to-back
therapies) moves together, each therapy with the doctor from the plan. When that time
is not free, ``find_options`` looks for the smallest change a coordinator would make:
free sessions first, then shifting as few other families as possible by as little as
possible (including swaps and reordering the package), families who already said Yes
only when needed, and splitting the package only as a last resort (with a warning).

Every option is checked against the whole day with the planner's own validator plus
the shift and working-day rules, so nothing shown to staff can double-book a doctor or
a child. Nothing changes until staff apply an option. Applying follows today's
WhatsApp flow (before 11:00 the next day's 11:00 message carries the new time; after
11:00 staff choose "Confirm without messaging" or "Send offer"), and saves a History
version so it can be undone.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
import itertools
import json
import os
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import Appointment, AppointmentStatus, AuditLog, Department, Patient, Therapist
from database.repository import ACTIVE_SCHEDULE_STATUSES, load_scheduling_problem
from scheduling.schedule_validator import validate_schedule
from scheduling.slot_config import slot_def, timetable_for
from scheduling.types import ScheduledAppointment, meeting_blocks_slot
from services.schedule_history import ensure_recorded, get_version, record_version

IST = ZoneInfo("Asia/Kolkata")
MOVABLE = (AppointmentStatus.PROPOSED, AppointmentStatus.PENDING_CONFIRMATION, AppointmentStatus.CONFIRMED)
MAX_OTHER_FAMILIES = 2
POSITIONS_PER_FAMILY = 8
MAX_COMBINATIONS = 160
MAX_OPTIONS = 4
REASONS = {
    "wrong_therapist": "a therapy would no longer be with the doctor from the child's plan",
    "therapist_overlaps": "a doctor would have two children at the same time",
    "patient_overlaps": "a child would be in two places at the same time",
    "absence_conflicts": "a doctor is absent then",
    "patient_absence_conflicts": "the child is marked absent then",
    "location_capacity_violations": "the centre would be over capacity",
    "patient_location_transitions": "a child would attend two centres that day",
    "invalid_slot_durations": "that is not a session time",
    "broken_consecutive_bundles": "a child's therapies would no longer be back to back",
    "therapist_availability_conflicts": "a doctor does not work then (shift or working day)",
    "patient_availability_conflicts": "the family said they are not available then",
}
KEEP_OVERRIDES = ("THERAPIST_MISMATCH", "THERAPY_NOT_IN_PLAN", "NO_ACTIVE_PLAN", "THERAPIST_SCHOOL_GOING",
                  "SCHOOL_CHILD_NOT_IN_SCHEDULE")


NO_BUNDLE = "-"  # A move that clears a visit's package id (Undo or Restore of a split).


def grace_minutes() -> int:
    """Minutes after a session starts during which staff may still push the dragged visit (30 Nov 2026).

    A child who has not turned up by 9:05 can still be moved out of 9:00, and a visit may still be
    dropped onto a session that began less than this long ago. Other children never get this grace.
    """
    try:
        return max(0, int(os.getenv("MOVE_GRACE_MINUTES", "").strip() or 10))
    except ValueError:
        return 10


# After the options appear, staff have this long to press Apply and still use the grace as it was at
# drag time (decided 30 Nov 2026), so the AI's thinking time does not eat into the 10 minutes.
GRACE_APPLY_MINUTES = 5


def _target_bundle(bundle: str | None, current: str | None) -> str | None:
    """The package id a move leaves: unchanged when none is given, cleared by NO_BUNDLE."""
    if bundle == NO_BUNDLE:
        return None
    return bundle or current


def start_minutes(slot: int) -> int:
    value = slot_def(slot).start_time
    return value.hour * 60 + value.minute


def hhmm(slot: int) -> str:
    return f"{slot_def(slot).start_time:%H:%M}"


def _overlap(a: int, b: int) -> bool:
    one, two = slot_def(a), slot_def(b)
    return one.start_time < two.end_time and two.start_time < one.end_time


def _row_key(a: Appointment) -> tuple:
    return (a.patient_id, a.treatment_requirement_id, a.therapist_id, a.department_id, a.location_id, a.date,
            a.slot_index, a.bundle_id or f"PIN-{a.id}", a.status.value)


class DayPlan:
    """One day's saved visits plus everything needed to check a change against every rule."""

    def __init__(self, session: Session, day: date, *, now: datetime | None = None):
        from services.shift_service import load_shift_context
        from services.therapist_work_days import work_days_map

        self.session, self.day = session, day
        self.now = (now or datetime.now(IST)).astimezone(IST)
        self.problem = load_scheduling_problem(session, day - timedelta(days=day.weekday()),
                                               preserve_confirmed=True, horizon_days=6)
        self.rows = {a.id: a for a in session.scalars(select(Appointment).where(
            Appointment.date == day, Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES)).order_by(Appointment.id))}
        pinned: dict[tuple, list[ScheduledAppointment]] = {}
        for item in self.problem.pinned:
            if item.date == day:
                pinned.setdefault((item.patient_id, item.requirement_id, item.therapist_id, item.department_id,
                                   item.location_id, item.date, item.slot_index, item.bundle_id, item.status),
                                  []).append(item)
        self.items: dict[int, ScheduledAppointment] = {}
        for ident, row in self.rows.items():
            match = pinned.get(_row_key(row))
            self.items[ident] = match.pop() if match else ScheduledAppointment(
                row.patient_id, row.treatment_requirement_id, row.therapist_id, row.department_id,
                row.location_id, row.date, row.slot_index, row.bundle_id or f"PIN-{row.id}", row.status.value)
        self.shift = load_shift_context(session)
        self.work_days = work_days_map(session)
        _, self.baseline = validate_schedule(self.problem, list(self.items.values()))
        self.patients = {p.id: p for p in session.scalars(select(Patient).where(
            Patient.id.in_({a.patient_id for a in self.rows.values()})))} if self.rows else {}
        self.therapists = {t.id: t for t in session.scalars(select(Therapist))}
        self.departments = {d.id: d.name for d in session.scalars(select(Department))}
        # The visit staff dragged: it alone may still move during the first minutes of a session.
        self.grace_ids: set[int] = set()
        self.grace_at: datetime | None = None  # On Apply: judge the grace at drag time (see apply_option).

    # ------------------------------------------------------------------ structure
    def package(self, ident: int) -> list[int]:
        """The child's back-to-back visit this session belongs to, in clock order."""
        row = self.rows[ident]
        ids = [i for i, a in self.rows.items() if a.patient_id == row.patient_id
               and (a.bundle_id == row.bundle_id if row.bundle_id else i == ident)]
        return sorted(ids, key=lambda i: (start_minutes(self.rows[i].slot_index), i))

    def started(self, slot: int, ident: int | None = None) -> bool:
        """True once a session's start time has passed (visits then can no longer move).

        For the dragged visit (``ident`` in ``grace_ids``) the lock comes ``grace_minutes()`` later.
        """
        today = self.now.date()
        if self.day != today:
            return self.day < today
        start = datetime.combine(today, slot_def(slot).start_time)
        moment = self.now
        if ident is not None and ident in self.grace_ids:
            start += timedelta(minutes=grace_minutes())
            moment = self.grace_at or self.now
        return start <= moment.astimezone(IST).replace(tzinfo=None)

    def movable(self, ids: list[int]) -> bool:
        return all(self.rows[i].status in MOVABLE and not self.started(self.rows[i].slot_index, i) for i in ids)

    def in_meeting(self, location_id: int, slot: int) -> bool:
        return meeting_blocks_slot(self.problem.meeting_slots, location_id, self.day.weekday(), slot)

    def timetable(self, ident: int):
        return timetable_for(self.problem, self.rows[ident].location_id)

    def place(self, ids: list[int], start: int, order: list[int] | None = None) -> dict[int, int] | None:
        """Sessions for a package starting at ``start`` (back to back, centre's clock order)."""
        block = self.timetable(ids[0]).block(start, len(ids))
        return None if block is None else dict(zip(order or ids, block))

    def starts(self, ident: int) -> tuple[int, ...]:
        return self.timetable(ident).order

    def split_placement(self, ids: list[int], slots: list[int]) -> dict[int, tuple[int, str]] | None:
        """Give each back-to-back part its own bundle, preserving the gap between parts."""
        timetable = self.timetable(ids[0])
        if len(slots) != len(ids) or len(set(slots)) != len(slots) or not set(slots) <= set(timetable.order):
            return None
        ordered = sorted(zip(ids, slots), key=lambda item: start_minutes(item[1]))
        moves = {}
        bundle = f"split-visit:{ordered[0][0]}"
        previous = None
        for ident, slot in ordered:
            if previous is not None and timetable.block(previous, 2) != (previous, slot):
                bundle = f"split-visit:{ident}"
            moves[ident] = (slot, bundle)
            previous = slot
        return moves if len({bundle for _, bundle in moves.values()}) > 1 else None

    def direct_start(self, package: list[int], requested: int) -> int | None:
        """Check whether the package can fit together in any order with everyone else fixed."""
        from services.therapist_work_days import days_for

        timetable = self.timetable(package[0])
        weekday = self.day.weekday()
        busy = {self.rows[ident].therapist_id: [] for ident in package}
        for ident, row in self.rows.items():
            if ident not in package and row.therapist_id in busy:
                busy[row.therapist_id].append(row.slot_index)
        available = {}
        for ident in package:
            row = self.rows[ident]
            doctor = row.therapist_id
            if weekday not in days_for(self.work_days, doctor):
                return None
            available[ident] = {
                slot for slot in self.shift.therapist_sessions(doctor, row.location_id)
                if not self.started(slot, ident)
                and not self.in_meeting(row.location_id, slot)
                and (doctor, weekday, slot) in self.problem.therapist_availability
                and (doctor, self.day, slot) not in self.problem.absences
                and not any(_overlap(slot, taken) for taken in busy[doctor])
            }
        original = self.rows[package[0]].slot_index
        candidates = sorted(timetable.order, key=lambda slot: abs(start_minutes(slot) - start_minutes(requested)))
        for start in candidates:
            block = timetable.block(start, len(package))
            if start == original or block is None:
                continue
            # Match the therapies to the block's slots, trying another slot for a
            # previously matched therapy when two clinicians need the same time.
            matched = {}

            def match(ident: int, seen: set[int]) -> bool:
                for slot in block:
                    if slot in seen or slot not in available[ident]:
                        continue
                    seen.add(slot)
                    if slot not in matched or match(matched[slot], seen):
                        matched[slot] = ident
                        return True
                return False

            if all(match(ident, set()) for ident in package):
                moves = {ident: (slot, None) for slot, ident in matched.items()}
                if not self.check(moves, strict=True):
                    return start
        return None

    # ------------------------------------------------------------------ rule check
    def check(self, moves: dict[int, tuple[int, str | None]], *, strict: bool = False) -> list[str]:
        """Check the whole day, requiring a clean result for a new split."""
        from services.therapist_work_days import days_for

        reasons: list[str] = []
        changed = []
        for ident, (slot, bundle) in moves.items():
            row = self.rows.get(ident)
            if row is None:
                return ["a visit in this change no longer exists"]
            if (slot, _target_bundle(bundle, row.bundle_id)) == (row.slot_index, row.bundle_id):
                continue
            if row.status not in MOVABLE:
                reasons.append("a visit that already happened cannot move")
            if self.started(row.slot_index, ident) or self.started(slot, ident):
                reasons.append("visits that have already started (or times already past) cannot move")
            if slot != row.slot_index and self.in_meeting(row.location_id, slot):
                reasons.append("that slot is reserved for a centre meeting")
            doctor = self.therapists.get(row.therapist_id)
            if slot not in self.shift.therapist_sessions(row.therapist_id, row.location_id):
                reasons.append(f"{doctor.name if doctor else 'the doctor'} does not work at {hhmm(slot)}")
            if self.day.weekday() not in days_for(self.work_days, row.therapist_id):
                reasons.append(f"{doctor.name if doctor else 'the doctor'} does not work on this day")
            item = self.items[ident]
            changed.append((ident, replace(item, slot_index=slot, bundle_id=_target_bundle(bundle, item.bundle_id),
                                           overridden_warnings=tuple(w for w in item.overridden_warnings
                                                                     if w in KEEP_OVERRIDES))))
        if reasons:
            return sorted(set(reasons))
        if not changed:
            return []
        replaced = dict(changed)
        candidate = [replaced.get(ident, item) for ident, item in self.items.items()]
        problem = replace(self.problem, pinned=list(self.problem.pinned) + list(replaced.values()))
        _, report = validate_schedule(problem, candidate)
        baseline = {} if strict else self.baseline
        return sorted({REASONS.get(key, key) for key, count in report.items() if count > baseline.get(key, 0)})

    def blockers(self, placement: dict[int, int], moving: set[int]) -> list[tuple[int, ...]]:
        """Other families whose visits sit where this placement needs to be."""
        families = []
        for ident, slot in placement.items():
            row = self.rows[ident]
            for other_id, other in self.rows.items():
                if other_id in moving:
                    continue
                if (other.therapist_id == row.therapist_id or other.patient_id == row.patient_id) \
                        and _overlap(other.slot_index, slot):
                    family = tuple(self.package(other_id))
                    if family not in families:
                        families.append(family)
        return families

    # ------------------------------------------------------------------ descriptions
    def describe(self, ident: int) -> dict:
        row = self.rows[ident]
        doctor = self.therapists.get(row.therapist_id)
        return {"appointmentId": ident, "therapy": self.departments.get(row.department_id, ""),
                "doctor": doctor.name if doctor else "", "therapistId": row.therapist_id, "from": hhmm(row.slot_index)}

    def family_change(self, ids: list[int], moves: dict, requester: bool) -> dict:
        row = self.rows[ids[0]]
        patient = self.patients.get(row.patient_id)
        sessions = []
        for ident in ids:
            entry = self.describe(ident)
            entry["to"] = hhmm(moves[ident][0]) if ident in moves else entry["from"]
            sessions.append(entry)
        sessions.sort(key=lambda s: s["to"])
        return {"patientId": row.patient_id, "patientCode": patient.patient_code if patient else "",
                "patientName": (patient.name if patient else "") or "", "requester": requester,
                "saidYes": any(self.rows[i].status == AppointmentStatus.CONFIRMED for i in ids),
                "sessions": sessions}

    def state_of(self, ids) -> dict:
        return {str(i): [self.rows[i].slot_index, self.rows[i].status.value, self.rows[i].bundle_id]
                for i in ids if i in self.rows}


# ---------------------------------------------------------------------- finding options
def _option(plan: DayPlan, kind: str, moves: dict, package: list[int], requested: int, *,
            families: list[tuple[int, ...]] = (), split: bool = False) -> dict:
    others = [list(f) for f in families]
    shift = sum(abs(start_minutes(moves[f[0]][0]) - start_minutes(plan.rows[f[0]].slot_index))
                for f in others if f[0] in moves)
    first = min(start_minutes(moves[i][0]) for i in package)
    yes = sum(1 for f in others if any(plan.rows[i].status == AppointmentStatus.CONFIRMED for i in f))
    changes = [plan.family_change(package, moves, True)] + [plan.family_change(f, moves, False) for f in others]
    return {"kind": kind, "moves": {str(k): [v[0], v[1]] for k, v in moves.items()},
            "changes": changes, "split": split, "atRequestedTime": first == start_minutes(requested),
            "cost": {"families": len(others), "split": int(split), "saidYes": yes, "shiftMinutes": shift,
                     "distance": abs(first - start_minutes(requested))},
            "state": plan.state_of(set(moves) | set(package) | {i for f in others for i in f})}


def _rank(option: dict) -> tuple:
    cost = option["cost"]
    return (cost["split"], cost["families"], cost["saidYes"], cost["shiftMinutes"] + cost["distance"],
            cost["distance"], option["kind"] == "reorder")


def _positions(plan: DayPlan, family: tuple[int, ...], avoid: set[int]) -> list[int]:
    current = plan.rows[family[0]].slot_index
    starts = [s for s in plan.starts(family[0]) if s != current and s not in avoid]
    starts.sort(key=lambda s: (abs(start_minutes(s) - start_minutes(current)), start_minutes(s)))
    return starts[:POSITIONS_PER_FAMILY]


def move_request(plan: DayPlan, appointment_id: int, requested: int) -> dict:
    """The drag request itself (checked), before anyone plans it; the AI plans from this."""
    if appointment_id not in plan.rows:
        raise ValueError("This visit is no longer on the calendar. Refresh and try again.")
    package = plan.package(appointment_id)
    plan.grace_ids = set(package)
    if not plan.movable(package):
        raise ValueError("This visit has already started or happened, so it cannot be moved.")
    if requested not in plan.starts(appointment_id):
        raise ValueError("Choose one of the centre's session times.")
    original = plan.rows[package[0]].slot_index
    if requested == original:
        raise ValueError("The visit already starts at that time.")
    if plan.started(requested, package[0]):
        raise ValueError("That time has already passed today. Choose a later time.")
    # Impossible whatever the AI does: say so at once instead of a long wait (27 Nov 2026).
    first = plan.rows[package[0]]
    if (first.patient_id, plan.day.weekday(), requested) not in plan.problem.patient_availability:
        raise ValueError(f"This child isn't available at {hhmm(requested)} on this day. Choose another time.")
    if not any(requested in plan.shift.therapist_sessions(plan.rows[i].therapist_id, first.location_id)
               for i in package):
        raise ValueError(f"None of this child's doctors work at {hhmm(requested)}. Choose one of their shift times.")
    return {"date": plan.day.isoformat(), "appointmentId": appointment_id, "package": package,
            "requested": hhmm(requested), "requestedSlot": requested, "original": hhmm(original),
            "options": [], "blocked": [], "child": plan.family_change(package, {}, True)}


def find_options(plan: DayPlan, appointment_id: int, requested: int) -> dict:
    """The backup planner: the best few ways to move this visit to ``requested``, smallest change first."""
    if appointment_id not in plan.rows:
        raise ValueError("This visit is no longer on the calendar. Refresh and try again.")
    package = plan.package(appointment_id)
    plan.grace_ids = set(package)
    if not plan.movable(package):
        raise ValueError("This visit has already started or happened, so it cannot be moved.")
    if requested not in plan.starts(appointment_id):
        raise ValueError("Choose one of the centre's session times.")
    original = plan.rows[package[0]].slot_index
    if requested == original:
        raise ValueError("The visit already starts at that time.")
    options: list[dict] = []
    seen: set[str] = set()
    tried = 0

    def keep(option):
        key = json.dumps(sorted(option["moves"].items()))
        if key not in seen:
            seen.add(key)
            options.append(option)

    orders = [package] + [list(p) for p in itertools.permutations(package) if list(p) != package][:5]
    blocked_reasons: list[str] = []
    for order in orders:
        placement = plan.place(package, requested, order)
        if placement is None:
            continue
        moves = {i: (s, None) for i, s in placement.items()}
        problems = plan.check(moves)
        if not problems:
            keep(_option(plan, "direct" if order == package else "reorder", moves, package, requested))
            continue
        blocked_reasons.extend(problems)
        families = plan.blockers(placement, set(package))
        if not families or len(families) > MAX_OTHER_FAMILIES or not all(plan.movable(list(f)) for f in families):
            continue
        for combo in itertools.product(*[_positions(plan, f, set()) for f in families]):
            tried += 1
            if tried > MAX_COMBINATIONS:
                break
            trial = dict(moves)
            ok = True
            for family, start in zip(families, combo):
                spot = plan.place(list(family), start)
                if spot is None:
                    ok = False
                    break
                trial.update({i: (s, None) for i, s in spot.items()})
            if ok and not plan.check(trial):
                kind = "swap" if any(trial[f[0]][0] == original for f in families) else (
                    "shift" if order == package else "reorder")
                keep(_option(plan, kind, trial, package, requested, families=families))
    # Busy day: let the solver find the fewest families to move (chains and swaps), each by the least time.
    if not any(o["atRequestedTime"] and o["cost"]["families"] == 0 for o in options):
        for moves, moved in repair_options(plan, package, requested):
            kind = "swap" if any(moves[f[0]][0] == original for f in moved) else "shift"
            keep(_option(plan, kind, moves, package, requested, families=moved))
    # The nearest times where nobody else has to move.
    nearest = 0
    for start in sorted(plan.starts(appointment_id), key=lambda s: (abs(start_minutes(s) - start_minutes(requested)),
                                                                    start_minutes(s))):
        if start in (requested, original) or nearest >= 2:
            continue
        placement = plan.place(package, start)
        if placement is None:
            continue
        moves = {i: (s, None) for i, s in placement.items()}
        if not plan.check(moves):
            keep(_option(plan, "nearest", moves, package, requested))
            nearest += 1
    # Last resort: split the package so each therapy goes where it can, with a warning.
    if len(package) > 1 and not any(o["atRequestedTime"] for o in options):
        placement = plan.place(package, requested) or {}
        moves: dict[int, tuple[int, str | None]] = {}
        bundle = plan.rows[package[0]].bundle_id or f"A-{package[0]}"
        for index, ident in enumerate(package):
            wanted = placement.get(ident, requested)
            choices = sorted(plan.starts(ident), key=lambda s: abs(start_minutes(s) - start_minutes(wanted)))
            for start in choices:
                trial = dict(moves)
                trial[ident] = (start, f"{bundle}-split{index + 1}"[:80])
                if not plan.check(trial):
                    moves = trial
                    break
        # Worth showing only if at least one therapy really lands at the time asked for.
        landed = any(ident in placement and moves.get(ident, (None,))[0] == placement[ident] for ident in package) \
            or any(moves.get(ident, (None,))[0] == requested for ident in package)
        if len(moves) == len(package) and landed:
            keep(_option(plan, "split", moves, package, requested, split=True))
    options.sort(key=_rank)
    best = options[:MAX_OPTIONS]
    calm = next((o for o in options if o["cost"]["families"] == 0 and not o["split"]), None)
    if calm and calm not in best:
        best = best[:MAX_OPTIONS - 1] + [calm]
    for number, option in enumerate(best, start=1):
        option["id"] = f"opt-{number}"
        option["title"], option["reason"] = describe_option(plan, option, requested, blocked_reasons)
        option["warnings"] = (["Therapies will no longer be back to back (package split)."] if option["split"] else []) + \
            [f"{c['patientName'] or c['patientCode']} already said Yes: call the family."
             for c in option["changes"] if c["saidYes"] and not c["requester"]]
    return {"date": plan.day.isoformat(), "appointmentId": appointment_id, "package": package,
            "requested": hhmm(requested), "requestedSlot": requested, "original": hhmm(original),
            "options": best, "blocked": sorted(set(blocked_reasons)),
            "child": plan.family_change(package, {}, True)}


def describe_option(plan: DayPlan, option: dict, requested: int, blocked: list[str]) -> tuple[str, str]:
    """A plain title and reason used when the AI is not available (the AI may add a better one)."""
    child = option["changes"][0]
    name = child["patientName"] or child["patientCode"]
    first = min(s["to"] for s in child["sessions"])
    others = option["changes"][1:]
    moved = "; ".join(f"{c['patientName'] or c['patientCode']} moves {c['sessions'][0]['from']} → {c['sessions'][0]['to']}"
                      for c in others)
    if option["kind"] == "direct":
        return (f"{name} at {first} — no one else moves",
                f"All of {name}'s doctors are free at those times, back to back.")
    if option["kind"] == "reorder":
        order = " then ".join(s["therapy"] for s in child["sessions"])
        return (f"{name} at {first}, therapies reordered — no one else moves",
                f"Fits at {first} if the order is {order}.")
    if option["kind"] in ("shift", "swap"):
        verb = "swap" if option["kind"] == "swap" else ("1 family shifts" if len(others) == 1 else f"{len(others)} families shift")
        return (f"{name} at {first} — {verb}", f"{moved}, so {name} fits at {first}. Every rule still holds.")
    if option["kind"] == "split":
        return (f"Split {name}'s therapies (last resort)",
                "No way keeps the therapies together at that time, so each goes to its nearest free time.")
    why = f" ({blocked[0]})" if blocked else ""
    return (f"{name} at {first} — no one else moves",
            f"{hhmm(requested)} isn't possible without moving others{why}. {first} is the nearest time that works.")


# ---------------------------------------------------------------------- smart rearrange (solver)
REPAIR_SECONDS = 2.0
REPAIR_SOLUTIONS = 3
NEIGHBOURHOOD = 90


def _window(slot: int) -> tuple[int, int]:
    value = slot_def(slot)
    return (value.start_time.hour * 60 + value.start_time.minute, value.end_time.hour * 60 + value.end_time.minute)


def _allowed_starts(plan: DayPlan, family: tuple[int, ...]) -> list[tuple[int, dict[int, int]]]:
    """Start times where this whole package could sit, judged on its own (doctors, family, absences)."""
    from services.therapist_work_days import days_for

    weekday, current = plan.day.weekday(), plan.rows[family[0]].slot_index
    problem = plan.problem
    out = []
    for start in plan.starts(family[0]):
        placement = plan.place(list(family), start)
        if placement is None:
            continue
        if start == current:
            out.append((start, placement))
            continue
        good = True
        for ident, slot in placement.items():
            row = plan.rows[ident]
            if (plan.started(slot) or plan.started(row.slot_index)
                    or (slot != row.slot_index and plan.in_meeting(row.location_id, slot))
                    or slot not in plan.shift.therapist_sessions(row.therapist_id, row.location_id)
                    or weekday not in days_for(plan.work_days, row.therapist_id)
                    or (row.therapist_id, weekday, slot) not in problem.therapist_availability
                    or (row.patient_id, weekday, slot) not in problem.patient_availability
                    or (row.therapist_id, plan.day, slot) in problem.absences
                    or (row.patient_id, plan.day, slot) in problem.patient_absences):
                good = False
                break
        if good:
            out.append((start, placement))
    return out


def _neighbourhood(plan: DayPlan, package: list[int]) -> list[tuple[int, ...]]:
    """The child's package plus the families that share their doctors (two steps out), nearest first."""
    families = []
    for ident in sorted(plan.rows):
        family = tuple(plan.package(ident))
        if family not in families:
            families.append(family)
    chosen = [tuple(package)]
    child = plan.rows[package[0]].patient_id
    doctors = {plan.rows[i].therapist_id for i in package}
    for _ in range(2):
        added = [f for f in families if f not in chosen and (
            any(plan.rows[i].therapist_id in doctors for i in f) or plan.rows[f[0]].patient_id == child)]
        for family in added:
            if len(chosen) >= NEIGHBOURHOOD:
                break
            chosen.append(family)
        doctors |= {plan.rows[i].therapist_id for f in added for i in f}
    return chosen


def repair_options(plan: DayPlan, package: list[int], requested: int, *, seconds: float = REPAIR_SECONDS,
                   limit: int = REPAIR_SOLUTIONS) -> list[tuple[dict, list[tuple[int, ...]]]]:
    """Put the child at ``requested`` moving the fewest other families by the least time (chains and swaps).

    Everything outside the neighbourhood stays fixed. Each solution is then checked against the
    whole day with ``DayPlan.check``; only valid ones are returned (best first).
    """
    from ortools.sat.python import cp_model

    child = tuple(package)
    families = [f for f in _neighbourhood(plan, package) if plan.movable(list(f))]
    if child not in families:
        return []
    starts = {f: _allowed_starts(plan, f) for f in families}
    starts[child] = [(s, p) for s, p in starts[child] if s == requested]
    if not starts[child]:
        return []
    in_play = {i for f in families for i in f}
    model = cp_model.CpModel()
    x = {(f, s): model.NewBoolVar(f"x{index}_{s}") for index, f in enumerate(families) for s, _ in starts[f]}
    for f in families:
        model.AddExactlyOne(x[f, s] for s, _ in starts[f])
    busy: dict[tuple, list] = {}
    for ident, row in plan.rows.items():
        if ident not in in_play:
            for key in (("d", row.therapist_id), ("c", row.patient_id)):
                busy.setdefault(key, []).append((*_window(row.slot_index), None))
    for f in families:
        for start, placement in starts[f]:
            for ident, slot in placement.items():
                row = plan.rows[ident]
                for key in (("d", row.therapist_id), ("c", row.patient_id)):
                    busy.setdefault(key, []).append((*_window(slot), x[f, start]))
    for items in busy.values():
        if all(item[2] is None for item in items):
            continue
        for moment in sorted({item[0] for item in items}):
            covering = [item for item in items if item[0] <= moment < item[1]]
            literals = [item[2] for item in covering if item[2] is not None]
            if not literals:
                continue
            if any(item[2] is None for item in covering):
                model.Add(sum(literals) == 0)
            else:
                model.Add(sum(literals) <= 1)
    cost = []
    for f in families:
        if f == child:
            continue
        current = plan.rows[f[0]].slot_index
        said_yes = any(plan.rows[i].status == AppointmentStatus.CONFIRMED for i in f)
        for start, _ in starts[f]:
            if start != current:
                shift = abs(start_minutes(start) - start_minutes(current))
                cost.append(x[f, start] * (10_000 + (3_000 if said_yes else 0) + shift))
    model.Minimize(sum(cost) if cost else 0)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_workers = 4
    found: list[tuple[dict, list[tuple[int, ...]]]] = []
    for _ in range(limit + 3):
        if len(found) >= limit or solver.Solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        moves, moved, picked = {}, [], []
        for f in families:
            start, placement = next((s, p) for s, p in starts[f] if solver.Value(x[f, s]))
            if f == child or start != plan.rows[f[0]].slot_index:
                picked.append(x[f, start])
                moves.update({i: (slot, None) for i, slot in placement.items()})
                if f != child:
                    moved.append(f)
        if not plan.check(moves):
            found.append((moves, moved))
        # Ask for a different arrangement next time (and never this one again).
        model.AddBoolOr([literal.Not() for literal in picked])
    return found


# ---------------------------------------------------------------------- applying a change
def _close_offers(session: Session, flow, patient: Patient, changed_ids: set[int], *,
                  carry: set[int] | None = None) -> int:
    """Close the family's offers covering moved visits and stop their unsent messages (as staff cancel does)."""
    from flow_test.models import FlowJob, FlowOffer
    from services.therapy_schedule_template import needs_daily_release

    tokens = {}
    for offer in session.scalars(select(FlowOffer).where(
            FlowOffer.patient_code == patient.patient_code,
            FlowOffer.state.in_(("PENDING", "CONFIRMED", "EXPIRED")))):
        if set(json.loads(offer.appointment_ids)) & changed_ids:
            offer.state, offer.expires_at = "CLOSED", None
            tokens[offer.token] = set(json.loads(offer.appointment_ids))
    if tokens:
        for job in session.scalars(select(FlowJob).where(
                FlowJob.kind.in_(("OFFER", "TEXT")), FlowJob.status.notin_(("SENT", "SIMULATED", "DONE", "OBSOLETE")))):
            payload = json.loads(job.payload)
            if payload.get("token") in tokens:
                if (carry is not None and job.kind == "OFFER" and job.attempts == 0
                        and not job.send_started_at and needs_daily_release(flow, payload)):
                    carry.update(tokens[payload["token"]] - changed_ids)
                job.status, job.error = "OBSOLETE", "Staff moved a visit covered by this offer."
                job.next_attempt_at = job.locked_until = job.locked_by = None
    return len(tokens)


def _publish(session: Session, flow, rows: list[Appointment], *, immediate: bool = False) -> str | None:
    """Queue the family's offer for its new times (11:00 hold or straight away, as the flow decides)."""
    note = None
    # One offer per child per day and centre (see FlowTest._publish), even across separate visits.
    for day, location in sorted({(a.date, a.location_id) for a in rows}):
        first = next(a for a in rows if (a.date, a.location_id) == (day, location))
        try:
            with session.begin_nested():
                flow._publish(session, first.date, first.id, immediate=immediate)
                session.flush()
        except ValueError as exc:
            if "phone" not in str(exc):
                raise
            for item in rows:
                if (item.date, item.location_id) == (day, location):
                    item.status = AppointmentStatus.CONFIRMED
            note = "No verified parent phone number, so no WhatsApp will be sent. Call the parent."
    return note


def apply_moves(session: Session, flow, plan: DayPlan, moves: dict[int, tuple[int, str | None]], *, actor: str,
                messaging: str, kind: str, label: str, requester: int | None = None) -> dict:
    """Save a checked change: positions, offers (today's WhatsApp flow), audit and a History version."""
    from services.therapy_schedule_template import staff_addition_auto_offer

    if messaging not in ("confirm", "send_offer"):
        raise ValueError("Choose Confirm without messaging or Send offer")
    problems = plan.check(moves)
    if problems:
        raise ValueError("This change is no longer possible: " + "; ".join(problems) + ".")
    changed = {i: m for i, m in moves.items() if (m[0], _target_bundle(m[1], plan.rows[i].bundle_id))
               != (plan.rows[i].slot_index, plan.rows[i].bundle_id)}
    if not changed:
        raise ValueError("Nothing to change: the visits are already there.")
    ensure_recorded(session, plan.day, actor)
    # Exactly what this change does, so its own Undo can reverse only these visits.
    exact = {str(ident): [plan.rows[ident].slot_index, plan.rows[ident].bundle_id, move[0],
                          _target_bundle(move[1], plan.rows[ident].bundle_id)] for ident, move in changed.items()}
    families: dict[tuple[int, int], list[Appointment]] = {}
    for ident in changed:
        row = plan.rows[ident]
        families.setdefault((row.patient_id, row.location_id), []).append(row)
    summary, notes = [], []
    for (patient_id, location_id), rows in families.items():
        auto = bool(flow) and staff_addition_auto_offer(flow, plan.day, location_id, session=session)
        patient = plan.patients.get(patient_id) or session.get(Patient, patient_id)
        before = {a.id: (hhmm(a.slot_index), a.status.value) for a in rows}
        carry: set[int] = set()
        if flow is not None:
            _close_offers(session, flow, patient, {a.id for a in rows}, carry=carry if auto else None)
        for row in rows:
            slot, bundle = changed[row.id]
            row.slot_index = slot
            row.bundle_id = _target_bundle(bundle, row.bundle_id)
        note, offered = None, []
        if flow is not None:
            if auto:
                offered = [a for a in rows if a.status in (AppointmentStatus.PENDING_CONFIRMATION, AppointmentStatus.PROPOSED)]
                if carry:
                    offered.extend(session.scalars(select(Appointment).where(
                        Appointment.id.in_(carry), Appointment.status == AppointmentStatus.PENDING_CONFIRMATION)))
            elif messaging == "send_offer":
                offered = list(rows)
            for item in offered:
                item.status = AppointmentStatus.PROPOSED
            if offered:
                note = _publish(session, flow, offered, immediate=not auto and messaging == "send_offer")
            if not auto and messaging == "confirm":
                for item in rows:
                    item.status = AppointmentStatus.CONFIRMED
            if note:
                notes.append(f"{patient.patient_code}: {note}")
        session.flush()
        whatsapp, call = _whatsapp_outcome(session, flow, patient, rows, auto=auto, messaging=messaging,
                                           offered=bool(offered), note=note)
        after = {a.id: (hhmm(a.slot_index), a.status.value) for a in rows}
        session.add(AuditLog(action="visit_moved", entity=f"patient:{patient_id}", user=actor or "staff",
                             old_value=json.dumps(before), new_value=json.dumps({
                                 "after": after, "kind": kind, "requester": patient_id == requester,
                                 "whatsapp": whatsapp})))
        summary.append({"patientId": patient_id, "patientCode": patient.patient_code,
                        "patientName": patient.name or patient.patient_code, "requester": patient_id == requester,
                        "saidYes": any(v[1] == "CONFIRMED" for v in before.values()),
                        "from": min(v[0] for v in before.values()), "to": min(v[0] for v in after.values()),
                        "whatsapp": whatsapp, "callFamily": call})
    version = record_version(session, plan.day, kind, label, actor,
                             detail={"families": len(families), "visits": len(changed), "changes": exact})
    return {"version": version, "families": summary, "notes": notes}


def _whatsapp_outcome(session: Session, flow, patient: Patient, rows: list[Appointment], *, auto: bool,
                      messaging: str, offered: bool, note: str | None) -> tuple[str, bool]:
    """What really happens on WhatsApp for this family after the move (and whether staff should call)."""
    from flow_test.models import FlowOffer, FlowOfferAppointment
    from services.school_messaging import is_school_name, school_messaging_on
    from services.therapy_schedule_template import manual_daily_send

    if flow is None:
        return "No WhatsApp change.", True
    queued = session.scalar(select(FlowOffer.token).join(
        FlowOfferAppointment, FlowOfferAppointment.token == FlowOffer.token).where(
        FlowOfferAppointment.appointment_id.in_([a.id for a in rows]), FlowOffer.state == "PENDING").limit(1))
    if queued:
        if auto and manual_daily_send(flow):
            return "The new times will be included when staff send tomorrow’s WhatsApp batch.", False
        return ("WhatsApp offer with the new times will go at 11 AM." if auto
                else "WhatsApp offer with the new times is being sent now."), False
    if note:
        return "No WhatsApp: no verified parent phone. Call the family.", True
    if offered and is_school_name(patient.name) and not school_messaging_on(session):
        return "No WhatsApp: school child (school messaging is off). Call the family.", True
    if auto and not offered:
        return "Already confirmed, so no new message. Call the family.", True
    return "Confirmed without a message. Call the family.", True


def freed_openings(plan: DayPlan, before: dict[int, int], moves: dict) -> list[dict]:
    """Sessions the moved child left behind that are now empty (offer them to waiting children)."""
    openings = []
    for ident, slot in before.items():
        row = plan.rows[ident]
        busy = any(other.therapist_id == row.therapist_id and _overlap(other.slot_index, slot)
                   for other_id, other in plan.rows.items() if other_id != ident)
        if not busy and not plan.in_meeting(row.location_id, slot):
            openings.append({"date": plan.day.isoformat(), "slot": slot, "time": hhmm(slot),
                             "therapistId": row.therapist_id, "departmentId": row.department_id,
                             "locationId": row.location_id})
    return openings


def apply_option(session: Session, flow, option: dict, *, actor: str, messaging: str,
                 now: datetime | None = None, dragged_at: datetime | None = None,
                 shown_at: datetime | None = None) -> dict:
    """Apply one option staff picked, if the calendar has not changed since it was found.

    The dragged visit's grace is judged at ``dragged_at`` when Apply comes within
    ``GRACE_APPLY_MINUTES`` of the options being shown (``shown_at``); otherwise at the current time.
    """
    plan = DayPlan(session, date.fromisoformat(option["date"]), now=now)
    if dragged_at and shown_at and plan.now - shown_at <= timedelta(minutes=GRACE_APPLY_MINUTES):
        plan.grace_at = min(dragged_at, plan.now)
    for ident, state in option["state"].items():
        row = plan.rows.get(int(ident))
        if row is None or [row.slot_index, row.status.value, row.bundle_id] != state:
            raise ValueError("The calendar changed since these options were found. Drag the visit again.")
    moves = {int(k): (v[0], v[1]) for k, v in option["moves"].items()}
    package = option["package"]
    plan.grace_ids = set(package)
    if option.get("split"):
        problems = plan.check(moves, strict=True)
        if problems:
            raise ValueError("This split is no longer possible: " + "; ".join(problems) + ".")
        first = min((moves[ident][0] for ident in package), key=start_minutes)
        if plan.direct_start(package, first) is not None:
            raise ValueError("The visit can now stay together. Drag it again to see the available times.")
    before = {i: plan.rows[i].slot_index for i in package}
    child = option["changes"][0]
    # Stored with the code (versions hold no names); History shows the real name (see named_label).
    # Visit start before → after (sessions are listed by their new time, so take the earliest of each);
    # the same start means only the order of the child's therapies changed.
    start, end = min(s["from"] for s in child["sessions"]), min(s["to"] for s in child["sessions"])
    label = (f"Moved {child['patientCode']} {start} → {end}" if start != end
             else f"Moved {child['patientCode']} {start}: therapy order changed")
    label = (label
             + (f" (+{len(option['changes']) - 1} other famil{'y' if len(option['changes']) == 2 else 'ies'})"
                if len(option["changes"]) > 1 else ""))
    result = apply_moves(session, flow, plan, moves, actor=actor, messaging=messaging, kind="move", label=label,
                         requester=plan.rows[package[0]].patient_id)
    return {**result, "openings": freed_openings(plan, before, moves)}


# ---------------------------------------------------------------------- undo, restore, reset
def restore_plan(session: Session, day: date, version: dict, *, now: datetime | None = None) -> tuple:
    """What putting the day back to ``version`` would change, and whether every rule still holds."""
    plan = DayPlan(session, day, now=now)
    target = {item["id"]: item for item in version["items"]}
    moves, kept = {}, []
    for ident, row in plan.rows.items():
        item = target.get(ident)
        if item is None:
            kept.append({"appointmentId": ident, "why": "added after that version (kept)"})
            continue
        if item["therapist"] != row.therapist_id:
            kept.append({"appointmentId": ident, "why": "now with a different doctor (kept)"})
            continue
        if (item["slot"], item.get("bundle")) != (row.slot_index, row.bundle_id):
            if row.status in MOVABLE and not plan.started(row.slot_index) and not plan.started(item["slot"]):
                moves[ident] = (item["slot"], item.get("bundle") or (NO_BUNDLE if row.bundle_id else None))
            else:
                kept.append({"appointmentId": ident, "why": "already started or past (kept)"})
    cancelled = [ident for ident in target if ident not in plan.rows]
    problems = plan.check(moves) if moves else []
    return plan, moves, problems, kept, cancelled


def restore_preview(session: Session, day: date, version_id: int, *, now: datetime | None = None) -> dict:
    version = get_version(session, version_id)
    if version is None or version["date"] != day.isoformat():
        raise LookupError("That version is not available for this day.")
    plan, moves, problems, kept, cancelled = restore_plan(session, day, version, now=now)
    families = {}
    for ident in moves:
        families.setdefault(plan.rows[ident].patient_id, []).append(ident)
    from services.schedule_history import named_label

    return {"versionId": version_id, "label": named_label(session, version["label"]), "families": [
        plan.family_change(ids, moves, False) for ids in families.values()],
        "visits": len(moves), "problems": problems, "kept": len(kept), "cancelledSince": len(cancelled),
        "possible": bool(moves) and not problems}


def restore(session: Session, flow, day: date, version_id: int, *, kind: str, actor: str, messaging: str,
            now: datetime | None = None) -> dict:
    version = get_version(session, version_id)
    if version is None or version["date"] != day.isoformat():
        raise LookupError("That version is not available for this day.")
    plan, moves, problems, kept, cancelled = restore_plan(session, day, version, now=now)
    if problems:
        raise ValueError("Cannot go back to that version: " + "; ".join(problems) + ".")
    if not moves:
        raise ValueError("The calendar already matches that version.")
    titles = {"undo": "Undo", "reset": "Reset to initial plan", "restore": f"Restored version {version_id}"}
    result = apply_moves(session, flow, plan, moves, actor=actor, messaging=messaging, kind=kind,
                         label=f"{titles[kind]} ({len(moves)} visit{'s' if len(moves) != 1 else ''} put back)")
    return {**result, "kept": len(kept), "cancelledSince": len(cancelled)}


def undo_plan(session: Session, day: date, version_id: int | None = None, *, now: datetime | None = None) -> tuple:
    """Reverse exactly one change (default: the latest one not yet undone) — only the visits it moved.

    Refused, with the reason, if any of those visits was cancelled, moved again or has started
    since, or if putting them back would break a rule. Other staff's changes are never touched.
    """
    from services.schedule_history import undoable_version, versions_for

    versions = versions_for(session, day)
    target = (next((v for v in versions if v["id"] == int(version_id)), None) if version_id
              else undoable_version(versions))
    if target is None or not (target.get("detail") or {}).get("changes"):
        raise ValueError("There is no change to undo on this day.")
    if any((v.get("detail") or {}).get("undoes") == target["id"] for v in versions):
        raise ValueError("That change was already undone.")
    plan = DayPlan(session, day, now=now)
    moves, blockers = {}, []
    for ident, (from_slot, from_bundle, to_slot, to_bundle) in target["detail"]["changes"].items():
        row = plan.rows.get(int(ident))
        if row is None:
            blockers.append("a visit in that change was cancelled since")
        elif (row.slot_index, row.bundle_id) != (to_slot, to_bundle):
            blockers.append("a visit in that change was moved again since")
        elif row.status not in MOVABLE or plan.started(row.slot_index) or plan.started(from_slot):
            blockers.append("a visit in that change has already started")
        else:
            moves[int(ident)] = (from_slot, from_bundle or (NO_BUNDLE if to_bundle else None))
    problems = sorted(set(blockers)) or plan.check(moves)
    return target, plan, moves, problems


def undo_preview(session: Session, day: date, version_id: int | None = None, *, now: datetime | None = None) -> dict:
    target, plan, moves, problems = undo_plan(session, day, version_id, now=now)
    families = {}
    for ident in moves:
        families.setdefault(plan.rows[ident].patient_id, []).append(ident)
    from services.schedule_history import named_label

    return {"versionId": target["id"], "label": named_label(session, target["label"]), "visits": len(moves),
            "families": [plan.family_change(ids, moves, False) for ids in families.values()],
            "problems": problems, "kept": 0, "cancelledSince": 0, "possible": bool(moves) and not problems}


def undo(session: Session, flow, day: date, version_id: int | None = None, *, actor: str, messaging: str,
         now: datetime | None = None) -> dict:
    target, plan, moves, problems = undo_plan(session, day, version_id, now=now)
    if problems:
        raise ValueError("Cannot undo that change: " + "; ".join(problems) + ".")
    result = apply_moves(session, flow, plan, moves, actor=actor, messaging=messaging, kind="undo",
                         label=f"Undo: {target['label']}")
    # Mark which change this undoes (so it is never undone twice).
    from services.schedule_history import mark_undone
    mark_undone(session, day, result["version"]["id"], target["id"])
    return result


def plan_target(session: Session, day: date) -> int:
    """The day's initial plan: the 2 AM night plan, or else the first version saved that day."""
    from services.schedule_history import initial_plan, versions_for

    plan = initial_plan(versions_for(session, day))
    if plan is None:
        raise ValueError("Nothing has changed on this day yet, so it already shows its initial plan.")
    return plan["id"]
