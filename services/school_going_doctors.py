"""School-going clinicians (decided 24 Nov 2026).

Staff tick "School going" for a clinician who works at the school. The planner
then leaves that clinician's therapies out of every new plan; the child's other
therapies are planned normally. Staff may still add a visit with them by hand,
after a warning. The tick is our own setting: the Zoho sync never changes it.

Stored as one workflow setting (a list of clinician IDs), so no database column
is added. Databases without workflow settings (the legacy demo app) simply
have no school-going clinicians.
"""

from __future__ import annotations

import json

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from database.models import AuditLog, Therapist

SETTING_KEY = "school_going_therapists"


def read_workflow_setting(session: Session, key: str) -> str | None:
    """One workflow setting's raw value; None when unset or when the setting store is absent."""
    from flow_test.models import FlowSetting

    connection = session.connection()
    schema = (connection.get_execution_options().get("schema_translate_map") or {}).get(None)
    if not inspect(connection).has_table(FlowSetting.__tablename__, schema=schema):
        return None
    item = session.get(FlowSetting, key)
    return item.value if item is not None else None


def school_going_ids(session: Session) -> frozenset[int]:
    """IDs of clinicians marked school-going; empty when the setting store is absent."""
    raw = read_workflow_setting(session, SETTING_KEY)
    if not raw:
        return frozenset()
    try:
        return frozenset(int(value) for value in json.loads(raw))
    except (TypeError, ValueError):
        return frozenset()


def set_school_going(session: Session, therapist_id: int, on: bool, actor: str) -> dict:
    """Tick or untick one clinician; takes effect from the next saved plan."""
    from flow_test.models import FlowSetting

    if not isinstance(on, bool):
        raise ValueError("Choose school going or not")
    therapist = session.get(Therapist, therapist_id)
    if therapist is None:
        raise LookupError("Clinician not found")
    current = set(school_going_ids(session))
    before = therapist_id in current
    if on:
        current.add(therapist_id)
    else:
        current.discard(therapist_id)
    value = json.dumps(sorted(current))
    item = session.get(FlowSetting, SETTING_KEY)
    if item is None:
        session.add(FlowSetting(key=SETTING_KEY, value=value))
    else:
        item.value = value
    if before != on:
        session.add(AuditLog(action="therapist_school_going_on" if on else "therapist_school_going_off",
                             entity=f"therapist:{therapist_id}", user=actor or "staff",
                             old_value=json.dumps({"schoolGoing": before}),
                             new_value=json.dumps({"schoolGoing": on})))
    session.flush()
    return {"id": therapist_id, "schoolGoing": on}
