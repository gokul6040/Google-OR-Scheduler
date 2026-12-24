"""Centre holidays: days on which nothing new is planned or copied (decided December 2026).

A holiday closes one centre or every centre for one date. Visits already saved for that day
are cancelled only after staff confirm the current set of bookings.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session

from database.models import Appointment, AppointmentStatus, AuditLog, CentreHoliday, Location

BOOKED = (AppointmentStatus.PROPOSED, AppointmentStatus.PENDING_CONFIRMATION, AppointmentStatus.CONFIRMED)
MAX_DAYS_AHEAD = 5 * 366


def today_ist() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def table_present(session: Session) -> bool:
    connection = session.connection()
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    return inspect(connection).has_table(CentreHoliday.__tablename__, schema=schema)


def holidays_on(session: Session, day: date) -> list[CentreHoliday]:
    if not table_present(session):
        return []
    return list(session.scalars(select(CentreHoliday).where(CentreHoliday.date == day).order_by(CentreHoliday.id)))


def closed_centres(session: Session, day: date) -> dict[int, str]:
    """Active centres closed on this day, with the holiday's name."""
    rows = holidays_on(session, day)
    if not rows:
        return {}
    centres = list(session.scalars(select(Location.id).where(Location.active.is_(True))))
    closed = {}
    for row in rows:
        for location_id in centres if row.location_id is None else [row.location_id]:
            closed.setdefault(location_id, row.name)
    return closed


def overview(session: Session, *, today: date | None = None) -> dict:
    """Every holiday, past ones included, and the visits already saved on them."""
    today = today or today_ist()
    locations = list(session.scalars(select(Location).where(Location.active.is_(True)).order_by(Location.name)))
    names = {row.id: row.name for row in session.scalars(select(Location))}
    payload = {"today": today.isoformat(), "locations": [{"id": row.id, "name": row.name} for row in locations],
               "holidays": []}
    if not table_present(session):
        return payload
    rows = list(session.scalars(select(CentreHoliday).order_by(CentreHoliday.date, CentreHoliday.id)))
    booked = {(day, centre): count for day, centre, count in session.execute(
        select(Appointment.date, Appointment.location_id, func.count(Appointment.id)).where(
            Appointment.date.in_({row.date for row in rows}), Appointment.status.in_(BOOKED),
        ).group_by(Appointment.date, Appointment.location_id))} if rows else {}
    payload["holidays"] = [{
        "id": row.id, "date": row.date.isoformat(), "name": row.name, "locationId": row.location_id,
        "past": row.date <= today, "centre": "All centres" if row.location_id is None else names.get(row.location_id, ""),
        "visits": sum(count for (day, centre), count in booked.items()
                      if day == row.date and row.location_id in (None, centre)),
    } for row in rows]
    return payload


def add_holiday(session: Session, body: dict, *, actor: str, today: date | None = None,
                flow: Any = None) -> dict | None:
    """Close one centre (``locationId``) or all centres (``locationId`` null) for a day."""
    today = today or today_ist()
    try:
        day = date.fromisoformat(body.get("date"))
    except (TypeError, ValueError):
        raise ValueError("Choose the holiday's date.") from None
    if day <= today:
        raise ValueError("Choose a date after today.")
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        raise ValueError("Choose a date within the next 5 years.")
    if day.weekday() == 6:
        raise ValueError("Sundays are already closed.")
    name = " ".join(str(body.get("name") or "").split())
    if not name or len(name) > 80:
        raise ValueError("Enter the holiday's name (up to 80 characters).")
    if "locationId" not in body:
        raise ValueError("Choose a centre or all centres.")
    location_id = body["locationId"]
    connection = session.connection()
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x484F4C49})
    if location_id is not None:
        centre = session.get(Location, location_id) if type(location_id) is int else None
        if centre is None or not centre.active:
            raise ValueError("Choose an active centre.")
    if not table_present(session):
        CentreHoliday.__table__.create(connection, checkfirst=True)
    for row in holidays_on(session, day):
        if row.location_id is None:
            raise ValueError(f"All centres are already closed on this day ({row.name}).")
        if row.location_id == location_id:
            raise ValueError(f"This centre is already closed on this day ({row.name}).")
    query = select(Appointment).where(Appointment.date == day, Appointment.status.in_(BOOKED))
    if location_id is not None:
        query = query.where(Appointment.location_id == location_id)
    items = list(session.scalars(query.order_by(Appointment.id).with_for_update()
                                 .execution_options(populate_existing=True)))
    if items or "confirmCancellation" in body:
        snapshot = [(v.id, v.patient_id, v.therapist_id, v.location_id, v.slot_index,
                     v.department_id, v.status.value) for v in items]
        key = hashlib.sha256(json.dumps([day.isoformat(), location_id, name, snapshot]).encode()).hexdigest()
        if "confirmCancellation" not in body:
            return {"confirmationRequired": True, "sessions": len(items), "key": key}
        if body["confirmCancellation"] != key or not items:
            raise ValueError("Bookings changed. Save again to review the current sessions.")
        from services.cancellation_service import close_cancelled_offers

        for item in items:
            old = item.status.value
            item.status = AppointmentStatus.CANCELLED_OTHER
            session.add(AuditLog(action="holiday_cancelled_session", entity=f"appointment:{item.id}",
                                 user=(actor or "staff")[:80], old_value=old,
                                 new_value=json.dumps({"status": item.status.value, "holiday": name})))
        close_cancelled_offers(session, items, flow)
    holiday = CentreHoliday(date=day, location_id=location_id, name=name, created_by=(actor or "staff")[:120])
    session.add(holiday)
    session.flush()
    session.add(AuditLog(action="holiday_added", entity=f"date:{day}", user=(actor or "staff")[:80],
                         new_value=json.dumps({"locationId": location_id, "name": name,
                                               "holidayId": holiday.id, "createdAt": holiday.created_at.isoformat(),
                                               "patientIds": sorted({item.patient_id for item in items})})))
    session.flush()


def remove_holiday(session: Session, holiday_id: object, *, actor: str, flow=None) -> None:
    row = session.get(CentreHoliday, holiday_id) if type(holiday_id) is int and table_present(session) else None
    if row is None:
        raise ValueError("This holiday was already removed. Refresh the page.")
    session.add(AuditLog(action="holiday_removed", entity=f"date:{row.date}", user=(actor or "staff")[:80],
                         old_value=json.dumps({"locationId": row.location_id, "name": row.name})))
    if flow is not None:
        from services.holiday_notices import review_removal
        review_removal(flow, session, row)
    session.delete(row)
    session.flush()
