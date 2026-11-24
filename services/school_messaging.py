"""WhatsApp switch for school children (decided 23 Nov 2026).

A child is a "school" child when their name contains "(S)" or the word "School"
(capitals never matter). One switch covers all of them, including children added
later. While it is OFF (the default) their visits get no WhatsApp offer and are
saved as Scheduled straight away, so the nightly push sends them to Zoho.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import AuditLog, Patient
from flow_test.models import FlowSetting

SETTING_KEY = "whatsapp_school_messaging"
_SCHOOL_NAME = re.compile(r"\(\s*s\s*\)|\bschool\b", re.IGNORECASE)


def is_school_name(name: str | None) -> bool:
    """True for names with "(S)" or the separate word "School"."""
    return bool(name and _SCHOOL_NAME.search(name))


def school_messaging_on(session: Session) -> bool:
    """OFF unless staff turned it on."""
    item = session.get(FlowSetting, SETTING_KEY)
    return item is not None and item.value == "on"


def school_summary(session: Session) -> dict:
    """The switch state and how many active children it covers."""
    names = session.scalars(select(Patient.name).where(Patient.active.is_(True)))
    return {"on": school_messaging_on(session), "children": sum(1 for name in names if is_school_name(name))}


def set_school_messaging(session: Session, on: bool, actor: str) -> dict:
    """Turn messaging for school children on or off; takes effect from the next saved plan."""
    if not isinstance(on, bool):
        raise ValueError("Choose on or off")
    before = school_messaging_on(session)
    value = "on" if on else "off"
    item = session.get(FlowSetting, SETTING_KEY)
    if item is None:
        session.add(FlowSetting(key=SETTING_KEY, value=value))
    else:
        item.value = value
    if before != on:
        session.add(AuditLog(action="school_messaging_on" if on else "school_messaging_off", entity="whatsapp:school",
                             old_value="on" if before else "off", new_value=value, user=actor or "staff"))
    session.flush()
    return school_summary(session)
