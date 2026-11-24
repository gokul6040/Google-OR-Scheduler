"""School children's "Add in schedule" tick (decided 24 Nov 2026).

Only children whose name contains "(S)" or the word "School" have the tick.
It is ticked by default, including school children who arrive in a later Zoho
sync. Staff untick a child to leave them out of every new plan (night plan,
"Generate" and replacement suggestions); visits already booked stay as they are.
Staff may still add a visit by hand after a warning.

Only the UNticked children are stored (one workflow setting: a list of patient
IDs), so new children start ticked and the Zoho sync never changes the choice.
WhatsApp for school children is a separate switch (services/school_messaging.py).
"""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import AuditLog, Patient
from services.school_going_doctors import read_workflow_setting
from services.school_messaging import is_school_name

SETTING_KEY = "school_children_not_in_schedule"


def _stored_ids(session: Session) -> set[int]:
    raw = read_workflow_setting(session, SETTING_KEY)
    if not raw:
        return set()
    try:
        return {int(value) for value in json.loads(raw)}
    except (TypeError, ValueError):
        return set()


def not_in_schedule_ids(session: Session) -> frozenset[int]:
    """Unticked children who are still school children by name; the planner leaves them out."""
    stored = _stored_ids(session)
    if not stored:
        return frozenset()
    names = session.execute(select(Patient.id, Patient.name).where(Patient.id.in_(stored)))
    return frozenset(patient_id for patient_id, name in names if is_school_name(name))


def schedule_state(session: Session, patient: Patient) -> dict:
    """What the child's panel shows: whether the tick applies and whether it is ticked."""
    school = is_school_name(patient.name)
    return {"isSchool": school, "inSchedule": not (school and patient.id in _stored_ids(session))}


def set_in_schedule(session: Session, patient_id: int, on: bool, actor: str) -> dict:
    """Tick or untick one school child; takes effect from the next plan."""
    from flow_test.models import FlowSetting

    if not isinstance(on, bool):
        raise ValueError("Choose whether to add this child to the schedule")
    patient = session.get(Patient, patient_id)
    if patient is None:
        raise LookupError("Patient not found")
    if not is_school_name(patient.name):
        raise ValueError('"Add in schedule" is only for children with "(S)" or "School" in their name')
    current = _stored_ids(session)
    before = patient_id not in current
    if on:
        current.discard(patient_id)
    else:
        current.add(patient_id)
    value = json.dumps(sorted(current))
    item = session.get(FlowSetting, SETTING_KEY)
    if item is None:
        session.add(FlowSetting(key=SETTING_KEY, value=value))
    else:
        item.value = value
    if before != on:
        session.add(AuditLog(action="school_child_schedule_on" if on else "school_child_schedule_off",
                             entity=f"patient:{patient_id}", user=actor or "staff",
                             old_value=json.dumps({"inSchedule": before}),
                             new_value=json.dumps({"inSchedule": on})))
    session.flush()
    return {"id": patient_id, "isSchool": True, "inSchedule": on}
