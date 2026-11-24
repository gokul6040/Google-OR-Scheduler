"""Clinician working days (decided 24 Nov 2026).

Each clinician works Monday to Saturday unless staff untick days in the clinician
panel (for example ANSHIDHA BALKEES: Mon, Wed, Sat). The planner books new visits
only on ticked days; visits already saved on other days stay for staff review, and
staff may still add a visit by hand on an off day after a warning. The setting is
ours: the Zoho sync never changes it.

Stored as one workflow setting holding only part-week clinicians
({"<clinician id>": [weekday, ...]}, Monday = 0 ... Saturday = 5).
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from database.models import AuditLog, Therapist
from services.school_going_doctors import read_workflow_setting

SETTING_KEY = "therapist_work_days"
ALL_DAYS = (0, 1, 2, 3, 4, 5)
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def work_days_map(session: Session) -> dict[int, frozenset[int]]:
    """Part-week clinicians and their working weekdays; everyone else works Mon-Sat."""
    raw = read_workflow_setting(session, SETTING_KEY)
    if not raw:
        return {}
    try:
        stored = json.loads(raw)
        return {int(key): frozenset(int(day) for day in days) for key, days in stored.items()}
    except (AttributeError, TypeError, ValueError):
        return {}


def days_for(days_by_therapist: dict[int, frozenset[int]], therapist_id: int) -> frozenset[int]:
    return days_by_therapist.get(therapist_id, frozenset(ALL_DAYS))


def set_work_days(session: Session, therapist_id: int, days, actor: str) -> dict:
    """Save one clinician's working weekdays (at least one, Monday-Saturday)."""
    from flow_test.models import FlowSetting

    if (not isinstance(days, list) or not days
            or any(type(day) is not int or day not in ALL_DAYS for day in days)):
        raise ValueError("Choose at least one working day from Monday to Saturday")
    if session.get(Therapist, therapist_id) is None:
        raise LookupError("Clinician not found")
    wanted = frozenset(days)
    current = work_days_map(session)
    before = days_for(current, therapist_id)
    if wanted == frozenset(ALL_DAYS):
        current.pop(therapist_id, None)
    else:
        current[therapist_id] = wanted
    value = json.dumps({str(key): sorted(value) for key, value in sorted(current.items())})
    item = session.get(FlowSetting, SETTING_KEY)
    if item is None:
        session.add(FlowSetting(key=SETTING_KEY, value=value))
    else:
        item.value = value
    if before != wanted:
        session.add(AuditLog(action="therapist_work_days_changed", entity=f"therapist:{therapist_id}",
                             user=actor or "staff", old_value=json.dumps({"workDays": sorted(before)}),
                             new_value=json.dumps({"workDays": sorted(wanted)})))
    session.flush()
    return {"id": therapist_id, "workDays": sorted(wanted)}
