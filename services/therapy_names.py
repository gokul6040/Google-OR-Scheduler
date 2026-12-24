"""Malayalam therapy names for the WhatsApp message (decided 24 December 2026).

Each therapy is converted once and saved; later messages use the saved name. The AI converts a
therapy it has not seen, and that name is used straight away: no staff approval and no alert
(user, 24 December 2026). If the AI cannot help, the Malayalam half of the message shows the
English name, so no message waits. Only the therapy's name is sent to the AI, never anything
about a child.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import AuditLog, Department, Patient, TreatmentRequirement
from services.school_going_doctors import read_workflow_setting

LOGGER = logging.getLogger(__name__)
SETTING_KEY = "therapy_names_malayalam"
MAX_LENGTH = 80
# The therapies in the current timetable.
KNOWN = {
    "Speech Therapy Session": "സ്പീച്ച് തെറാപ്പി സെഷൻ",
    "Occupational Therapy Session": "ഒക്യുപേഷണൽ തെറാപ്പി സെഷൻ",
    "Psychology Therapy Session": "സൈക്കോളജി തെറാപ്പി സെഷൻ",
    "IEP Session": "ഐ.ഇ.പി. സെഷൻ",
    "Physiotherapy Session": "ഫിസിയോതെറാപ്പി സെഷൻ",
    "Hydro Therapy": "ഹൈഡ്രോ തെറാപ്പി",
    "Robotic Gait Therapy": "റോബോട്ടിക് ഗെയ്റ്റ് തെറാപ്പി",
    "Occupational Therapy Assessment": "ഒക്യുപേഷണൽ തെറാപ്പി അസസ്മെന്റ്",
    "Clinical Psychology Assessment": "ക്ലിനിക്കൽ സൈക്കോളജി അസസ്മെന്റ്",
}
PROMPT = """Write these therapy names in Malayalam script for a WhatsApp message to parents in Kerala.
Use the everyday spoken form: write the English therapy term in Malayalam letters, as clinics do.
Examples: "Speech Therapy Session" -> "സ്പീച്ച് തെറാപ്പി സെഷൻ"; "Physiotherapy Session" -> "ഫിസിയോതെറാപ്പി സെഷൻ";
"Clinical Psychology Assessment" -> "ക്ലിനിക്കൽ സൈക്കോളജി അസസ്മെന്റ്". Spell a word the same way as in these examples.
Add nothing and explain nothing. Reply with JSON only: {"names":{"<English name exactly as given>":"<Malayalam>"}}"""


def tidy(value: object) -> str:
    return " ".join(str(value or "").split())


def valid(value: str) -> bool:
    """Malayalam text that is safe inside a template field."""
    return (bool(re.search("[\u0d00-\u0d7f]", value)) and len(value) <= MAX_LENGTH
            and not re.search(r"[*_~`{}<>\[\]@/\\|]|https?:", value))


def stored(session: Session) -> dict[str, dict]:
    try:
        rows = json.loads(read_workflow_setting(session, SETTING_KEY) or "{}")
    except ValueError:
        rows = {}
    return {**{name: {"ml": text} for name, text in KNOWN.items()}, **rows}


def names(session: Session) -> dict[str, str]:
    """Every therapy's saved Malayalam name."""
    return {name: row["ml"] for name, row in stored(session).items()}


def in_use(session: Session) -> list[str]:
    """Therapies parents can be messaged about: in an active plan or the Fixed Schedule."""
    from database.models import FixedScheduleEntry
    from services.fixed_schedule import table_present

    used = set(session.scalars(select(TreatmentRequirement.department_id)
                               .join(Patient, Patient.id == TreatmentRequirement.patient_id)
                               .where(TreatmentRequirement.active.is_(True), Patient.active.is_(True)).distinct()))
    if table_present(session):
        used |= set(session.scalars(select(FixedScheduleEntry.department_id).distinct()))
    return sorted({tidy(name) for name in session.scalars(select(Department.name).where(Department.id.in_(used)))})


def missing(session: Session) -> list[str]:
    saved = stored(session)
    return [name for name in in_use(session) if name not in saved]


def overview(session: Session) -> dict:
    from services import move_ai

    saved, used = stored(session), in_use(session)
    rows = [{"name": name, "malayalam": saved.get(name, {}).get("ml", ""), "missing": name not in saved} for name in used]
    return {"therapies": sorted(rows, key=lambda row: (not row["missing"], row["name"])),
            "aiAvailable": move_ai.enabled()}


def _write(session: Session, changes: dict[str, dict]) -> None:
    from flow_test.models import FlowSetting

    row = session.get(FlowSetting, SETTING_KEY, with_for_update=True)
    value = json.dumps({**(json.loads(row.value) if row else {}), **changes}, ensure_ascii=False)
    if row is None:
        session.add(FlowSetting(key=SETTING_KEY, value=value))
    else:
        row.value = value


def save_name(session: Session, name: object, malayalam: object, *, actor: str) -> None:
    """Staff correct one name if they want to; it is used from the next message on."""
    name, malayalam = tidy(name), tidy(malayalam)
    if name not in {*in_use(session), *stored(session)}:
        raise ValueError("Choose a therapy from the list.")
    if not valid(malayalam):
        raise ValueError("Enter the name in Malayalam letters (up to 80, without symbols such as * or /).")
    before = stored(session).get(name)
    _write(session, {name: {"ml": malayalam}})
    session.add(AuditLog(action="therapy_name_changed", entity=f"therapy:{name}"[:80], user=(actor or "staff")[:80],
                         old_value=json.dumps(before, ensure_ascii=False) if before else None,
                         new_value=json.dumps({"ml": malayalam}, ensure_ascii=False)))
    session.flush()


def convert_missing(sessions: Any, *, transport=None, settings: dict | None = None) -> dict:
    """Ask the AI once for every therapy without a Malayalam name, save the answers and use them.

    Never raises: messages go out with the English name whenever this cannot help.
    """
    from services import move_ai

    settings = settings or move_ai.config()
    with sessions() as session:
        wanted = missing(session)
    if not wanted:
        return {"converted": [], "missing": []}
    if not settings["key"] and transport is None:
        return {"converted": [], "missing": wanted}
    call = transport or (lambda messages, timeout: move_ai._call(settings, messages, timeout, []))
    try:
        reply = call([{"role": "system", "content": PROMPT}, {"role": "user", "content": json.dumps(wanted)}],
                     min(60.0, settings["timeout"]))
        answer = move_ai._parse(reply["choices"][0]["message"].get("content") or "")
        given = answer.get("names") if isinstance(answer, dict) else None
        fresh = {name: tidy(given.get(name)) for name in wanted} if isinstance(given, dict) else {}
        fresh = {name: text for name, text in fresh.items() if valid(text)}
        if fresh:
            with sessions.begin() as session:
                still = set(missing(session))  # Staff may have entered one meanwhile; theirs stays.
                fresh = {name: text for name, text in fresh.items() if name in still}
                _write(session, {name: {"ml": text} for name, text in fresh.items()})
    except Exception as exc:  # noqa: BLE001 - a translation must never stop the night job or a page.
        LOGGER.warning("Malayalam therapy names could not be converted: %s", type(exc).__name__)
        fresh = {}
    return {"converted": sorted(fresh), "missing": [name for name in wanted if name not in fresh]}
