"""Recurring centre-wide meeting blocks in the therapy timetable."""

from collections import defaultdict
from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from database.models import Appointment, AppointmentStatus, AuditLog, CentreMeeting, Location
from scheduling.slot_config import WORKING_DAYS, slot_def, slots_overlap
from scheduling.types import MeetingSlots
from services.shift_service import centre_timetable, clock_key


def meeting_table_present(session: Session) -> bool:
    connection = session.connection()
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    return inspect(connection).has_table(CentreMeeting.__tablename__, schema=schema)


def load_meeting_slots(session: Session, location_id: int | None = None) -> MeetingSlots:
    """Read recurring blocks, including on older installations before the first save."""
    if not meeting_table_present(session):
        return {}
    query = select(CentreMeeting)
    if location_id is not None:
        query = query.where(CentreMeeting.location_id == location_id)
    meetings = defaultdict(set)
    for row in session.scalars(query):
        meetings[row.location_id, row.weekday].add(row.slot_index)
    return {key: frozenset(slots) for key, slots in meetings.items()}


def _session_payload(slot: int) -> dict:
    item = slot_def(slot)
    return {"slot": slot, "start": item.start_time.strftime("%H:%M"), "end": item.end_time.strftime("%H:%M")}


def meetings_overview(session: Session, location_id: int | None, *, today: date | None = None) -> dict:
    """Show selectable therapy sessions and any saved appointments needing review."""
    locations = [{"id": item.id, "name": item.name} for item in session.scalars(
        select(Location).where(Location.active.is_(True)).order_by(Location.name, Location.id))]
    choices = {item["id"] for item in locations}
    if location_id not in choices:
        location_id = locations[0]["id"] if locations else None
    payload = {"locations": locations, "locationId": location_id, "sessions": [], "meetings": []}
    if location_id is None:
        return payload

    slots = centre_timetable(session, location_id).order
    payload["sessions"] = [_session_payload(slot) for slot in slots]
    meetings = load_meeting_slots(session, location_id)
    if not meetings:
        return payload
    today = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    booked = defaultdict(list)
    for day, slot in session.execute(select(Appointment.date, Appointment.slot_index).where(
        Appointment.location_id == location_id,
        Appointment.date >= today,
        Appointment.status.in_((AppointmentStatus.PROPOSED, AppointmentStatus.PENDING_CONFIRMATION,
                                AppointmentStatus.CONFIRMED)),
    ).order_by(Appointment.date)):
        booked[day.weekday()].append((day, slot))
    for (_, weekday), reserved in sorted(meetings.items()):
        for slot in sorted(reserved, key=clock_key):
            conflicts = [day for day, booked_slot in booked[weekday] if slots_overlap(slot, booked_slot)]
            payload["meetings"].append({**_session_payload(slot), "weekday": weekday,
                                        "inCurrentShifts": slot in slots, "conflictCount": len(conflicts),
                                        "firstConflictDate": conflicts[0].isoformat() if conflicts else None})
    return payload


def change_meeting(session: Session, location_id: int, weekday: int, slot: int, *, remove: bool, actor: str) -> None:
    """Reserve or release an exact therapy session without rewriting saved visits."""
    if type(location_id) is not int or location_id < 1:
        raise ValueError("Choose a valid centre.")
    if type(weekday) is not int or weekday not in WORKING_DAYS:
        raise ValueError("Choose a day from Monday to Saturday.")
    if type(slot) is not int or slot < 0:
        raise ValueError("Choose a therapy slot.")

    if not remove and not meeting_table_present(session):
        connection = session.connection()
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x4D454554})
        CentreMeeting.__table__.create(connection, checkfirst=True)
    location = session.scalar(select(Location).where(Location.id == location_id).with_for_update())
    if location is None or not location.active:
        raise ValueError("Choose an active centre.")
    key = (location_id, weekday, slot)
    current = session.get(CentreMeeting, key) if meeting_table_present(session) else None
    if remove:
        if current is None:
            return
        session.delete(current)
    else:
        if current is not None:
            return
        if slot not in centre_timetable(session, location_id).order:
            raise ValueError("Choose a therapy slot from this centre's current shifts.")
        session.add(CentreMeeting(location_id=location_id, weekday=weekday, slot_index=slot))
    value = json.dumps({"weekday": weekday, "slot": slot})
    session.add(AuditLog(action="centre_meeting_removed" if remove else "centre_meeting_added",
                         entity=f"location:{location_id}", user=actor,
                         old_value=value if remove else None, new_value=None if remove else value))
    session.flush()
