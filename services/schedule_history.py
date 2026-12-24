"""Saved versions of a day's schedule (decided 25 Nov 2026): History, Undo and Reset.

Every time a day's schedule is saved or changed through a move (night plan, staff
"Generate", drag-to-move, undo, reset) a copy of that day's visits is stored, so staff
can see what changed and put visits back where an earlier version had them.

Versions live in the existing workflow settings store (one row per version, key
``schedule_version:<date>:<number>``), so no database table or column is added.
They are kept for 30 days. A version holds only identifiers, times and statuses,
never names or phone numbers.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import re
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import Appointment
from database.repository import ACTIVE_SCHEDULE_STATUSES

PREFIX = "schedule_version:"
SEQ_KEY = "schedule_version_seq"
RETENTION_DAYS = 30
IST = ZoneInfo("Asia/Kolkata")
KINDS = {"night_plan": "Original night plan", "plan": "Saved plan", "changes": "Staff changes",
         "move": "Moved", "undo": "Undo", "restore": "Restored", "reset": "Reset to initial plan"}


def snapshot_items(session: Session, day: date) -> list[dict]:
    """The day's active visits: who, which doctor and therapy, which session, which status."""
    rows = session.scalars(select(Appointment).where(
        Appointment.date == day, Appointment.status.in_(ACTIVE_SCHEDULE_STATUSES)).order_by(Appointment.id))
    return [{"id": a.id, "patient": a.patient_id, "therapist": a.therapist_id, "department": a.department_id,
             "location": a.location_id, "slot": a.slot_index, "status": a.status.value, "bundle": a.bundle_id}
            for a in rows]


def positions(items: list[dict]) -> dict[int, tuple]:
    """Where each visit sits; two versions with the same positions describe the same calendar."""
    return {item["id"]: (item["slot"], item["therapist"], item["status"], item.get("bundle")) for item in items}


def _settings(session: Session):
    from flow_test.models import FlowSetting
    return FlowSetting


def _next_number(session: Session) -> int:
    setting = _settings(session)
    row = session.get(setting, SEQ_KEY, with_for_update=True)
    number = (int(row.value) if row else 0) + 1
    if row is None:
        session.add(setting(key=SEQ_KEY, value=str(number)))
    else:
        row.value = str(number)
    session.flush()
    return number


def _purge(session: Session, today: date) -> None:
    setting = _settings(session)
    cutoff = (today - timedelta(days=RETENTION_DAYS)).isoformat()
    for row in session.scalars(select(setting).where(setting.key.like(PREFIX + "%"))):
        if row.key[len(PREFIX):len(PREFIX) + 10] < cutoff:
            session.delete(row)


def record_version(session: Session, day: date, kind: str, label: str, actor: str, *,
                   detail: dict | None = None, items: list[dict] | None = None) -> dict:
    """Store the day's current schedule as a new version and return it (without the visit list)."""
    if kind not in KINDS:
        raise ValueError("Unknown version kind")
    number = _next_number(session)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    version = {"id": number, "date": day.isoformat(), "kind": kind, "label": label[:200],
               "actor": (actor or "staff")[:120], "at": now.isoformat(), "detail": detail or {},
               "items": items if items is not None else snapshot_items(session, day)}
    session.add(_settings(session)(key=f"{PREFIX}{day.isoformat()}:{number:08d}", value=json.dumps(version)))
    _purge(session, now.astimezone(IST).date())
    session.flush()
    return {key: value for key, value in version.items() if key != "items"} | {"visits": len(version["items"])}


def versions_for(session: Session, day: date) -> list[dict]:
    """All stored versions of one day, newest first (each with its visit list)."""
    setting = _settings(session)
    rows = session.scalars(select(setting).where(setting.key.like(f"{PREFIX}{day.isoformat()}:%")))
    return sorted((json.loads(row.value) for row in rows), key=lambda item: item["id"], reverse=True)


def get_version(session: Session, number: int) -> dict | None:
    setting = _settings(session)
    row = session.scalar(select(setting).where(setting.key.like(f"{PREFIX}%:{int(number):08d}")))
    return json.loads(row.value) if row else None


def original_night_plan(versions: list[dict]) -> dict | None:
    """Find the first explicitly recorded night plan in a newest-first history."""
    return next((version for version in reversed(versions) if version["kind"] == "night_plan"), None)


def named_label(session: Session, label: str | None) -> str | None:
    """A version label as staff see it: the stored patient code replaced by the child's name.

    Versions keep codes only (no names are stored); "Moved TEST-A 13:15 → 13:55" is shown
    as "Moved <child's name> 13:15 → 13:55" (decided 27 Nov 2026: "use real name always").
    """
    from database.models import Patient

    match = re.match(r"(?:Undo: )?Moved (\S+) ", label or "")
    if not match:
        return label
    patient = session.scalar(select(Patient).where(Patient.patient_code == match.group(1)))
    name = (patient.name or "").strip() if patient else ""
    return label.replace(match.group(1), name, 1) if name else label


def initial_plan(versions: list[dict]) -> dict | None:
    """Where "Reset to initial plan" goes (decided 27 Nov 2026): the 2 AM night plan when one was
    recorded, otherwise the first version saved for the day (the calendar before its first change)."""
    return original_night_plan(versions) or (versions[-1] if versions else None)


UNDOABLE = ("move", "restore", "reset")  # Pressing Undo again goes further back, never "redo".


def undoable_version(versions: list[dict]) -> dict | None:
    """The latest change (newest first list) that recorded its exact visits and was not undone yet."""
    undone = {(v.get("detail") or {}).get("undoes") for v in versions}
    return next((v for v in versions if v["kind"] in UNDOABLE and (v.get("detail") or {}).get("changes")
                 and v["id"] not in undone), None)


def mark_undone(session: Session, day: date, undo_version_id: int, undone_id: int) -> None:
    """Note on the Undo version which change it reversed."""
    setting = _settings(session)
    row = session.get(setting, f"{PREFIX}{day.isoformat()}:{undo_version_id:08d}")
    if row is not None:
        version = json.loads(row.value)
        version["detail"] = {**(version.get("detail") or {}), "undoes": undone_id}
        row.value = json.dumps(version)
        session.flush()


def history_payload(session: Session, day: date) -> dict:
    """What the History panel lists: newest first, marking the version the calendar matches now."""
    versions = versions_for(session, day)
    current = positions(snapshot_items(session, day))
    rows = [{key: value for key, value in item.items() if key != "items"}
            | {"visits": len(item["items"]), "title": KINDS[item["kind"]], "label": named_label(session, item["label"]),
               "isCurrent": positions(item["items"]) == current} for item in versions]
    plan = initial_plan(versions)
    latest = undoable_version(versions)
    return {"date": day.isoformat(), "versions": rows, "planVersionId": plan["id"] if plan else None,
            "canUndo": latest is not None, "undoVersionId": latest["id"] if latest else None,
            "undoLabel": named_label(session, latest["label"]) if latest else None}


def ensure_recorded(session: Session, day: date, actor: str) -> None:
    """Before a move, save the current calendar if it changed since the last version.

    Staff adds and cancels are not versions themselves; this keeps History complete
    without touching those flows. A day planned before History existed gets its
    current calendar recorded as the starting point.
    """
    latest = next(iter(versions_for(session, day)), None)
    items = snapshot_items(session, day)
    if latest is not None and positions(latest["items"]) == positions(items):
        return
    record_version(session, day, "changes" if latest else "plan",
                   "Staff changes since the last saved version" if latest else "Calendar before the first change",
                   actor, items=items)
