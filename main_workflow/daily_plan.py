"""Unattended night step: plan tomorrow, check it and save it. Never sends a message.

Centres switched to the Fixed Schedule are copied from it (services.fixed_copy) and never
planned; the solver plans the others. A holiday leaves its centre without new visits.

Run as ``python -m main_workflow.daily_plan`` from the 02:00 IST job. Saving queues
tomorrow's offers exactly like the staff Save button. Staff release them from
Daily Schedule. Live messaging still requires the timed-template configuration.
Sunday is closed, so the Saturday-night run (planning Sunday) does nothing.
A run that already saved tomorrow does nothing; a failed check saves nothing and
leaves a staff alert.
"""

import argparse
from dataclasses import replace
from datetime import date, datetime, timezone
import json
from typing import Any

MARKER = "auto_daily_plan"
# Days whose schedule staff supplied themselves (user, 17 Dec 2026: "make sure the scheduler won't run
# on those days ... only whatever we give it will come there"). A JSON list of ISO dates; the night
# plan never plans these days, however many there are.
STAFF_DAYS = "staff_timetable_days"


def _alert_key(target: date) -> str:
    return f"auto-plan:{target.isoformat()}"


def already_saved(flow: Any, target: date) -> dict | None:
    from flow_test.models import FlowSetting

    with flow.sessions() as session:
        marker = session.get(FlowSetting, MARKER)
        value = json.loads(marker.value) if marker else {}
        staff = session.get(FlowSetting, STAFF_DAYS)
        staff_days = set(json.loads(staff.value)) if staff else set()
    if value.get("date") == target.isoformat():
        return value
    if target.isoformat() in staff_days:
        return {"date": target.isoformat(), "approvedStaffTimetable": True,
                "reason": "Staff timetable supplied for this day; the night plan does not plan it"}
    return None


class PartlySaved(ValueError):
    """The Fixed Schedule was copied, but planning the remaining centres failed."""


def _copy_fixed(flow: Any, target: date) -> tuple[dict | None, bool]:
    """Copy the switched-on centres; also whether the solver still has a centre to plan."""
    from services.fixed_copy import copied_centres, copy_day, not_planned, planner_needed

    with flow.sessions() as session:
        if not not_planned(session, target):
            return None, True  # No centre uses the Fixed Schedule or is closed: plan as before.
        planner = planner_needed(session, target)
        earlier = bool(copied_centres(session, target))
    copied = copy_day(flow, target, record=not planner)
    if copied is None and earlier:  # A run that stopped after the copy: nothing is copied twice.
        copied = {"added": 0, "offers": 0, "centres": []}
    elif copied is not None and all(centre["holiday"] for centre in copied["centres"]) and not earlier:
        copied = None
    return copied, planner


def _name_new_therapies(flow: Any) -> None:
    """Convert, once, the name of each therapy the Malayalam messages have not used before."""
    from services.therapy_names import convert_missing
    from services.therapy_schedule_template import DAILY_PROFILE

    if getattr(getattr(flow, "transport", None), "profile", None) == DAILY_PROFILE:
        convert_missing(flow.sessions)


def _save_marker(flow: Any, record: dict, warning: str | None = None) -> None:
    from flow_test.models import FlowSetting

    with flow.lock, flow.sessions.begin() as session:
        marker = session.get(FlowSetting, MARKER)
        if marker is None:
            session.add(FlowSetting(key=MARKER, value=json.dumps(record)))
        else:
            marker.value = json.dumps(record)
        if warning:
            flow._job_warning(session, _alert_key(date.fromisoformat(record["date"])),
                              "Night plan saved — needs review", warning)


def plan_and_save(flow: Any, target: date, *, settings=None, attempts: int = 2) -> dict:
    """Copy or plan one day and save it like the staff Save button; safe to run again."""
    from services.therapy_schedule_template import scheduled_template_enabled

    if target.weekday() == 6:
        return {"status": "SKIPPED", "date": target.isoformat(), "reason": "Sunday is closed"}
    if target != flow.next_offer_date():
        raise ValueError("The night plan only saves tomorrow (Asia/Kolkata)")
    if flow.live and not scheduled_template_enabled(flow):
        raise ValueError("Live messaging is on without timed templates; saving now would send "
                         "offers immediately instead of holding them for staff. Nothing was saved.")
    previous = already_saved(flow, target)
    if previous:
        return {"status": "ALREADY_SAVED", **previous}
    _name_new_therapies(flow)
    copied, planner = _copy_fixed(flow, target)
    if not planner:
        if copied is None:
            return {"status": "SKIPPED", "date": target.isoformat(), "reason": "Every centre is closed for a holiday"}
        record = {"date": target.isoformat(), "savedAtUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "added": copied["added"], "offers": copied["offers"], "complete": True, "fixedSchedule": copied["centres"]}
        _save_marker(flow, record)
        return {"status": "SAVED", **record,
                "message": f"Copied {copied['added']} visits from the Fixed Schedule. "
                           f"Queued {copied['offers']} WhatsApp visit offer(s) for tomorrow."}
    try:
        return _plan_others(flow, target, settings, attempts, copied)
    except ValueError as exc:
        if copied is None:
            raise
        from services.fixed_copy import record_copy

        if copied["added"]:
            with flow.lock, flow.sessions.begin() as session:
                record_copy(session, target, copied["added"])
        raise PartlySaved(f"{copied['added']} visits were copied from the Fixed Schedule, "
                          f"but the other centres were not planned: {exc}") from exc


def _plan_others(flow: Any, target: date, settings, attempts: int, copied: dict | None) -> dict:
    """Plan and save with the solver every centre that is not on the Fixed Schedule."""
    reason = "The plan did not pass its checks"
    for _ in range(attempts):
        result, _pinned = flow.preview_daily(target, None, settings=settings or flow.solver_settings)
        day = replace(result, appointments=[item for item in result.appointments if item.date == target])
        try:
            saved = flow.save_calendar(day, target, expected_offer_on_save=True, night_plan=True)
        except ValueError as exc:
            # Usually a parent reply or import changed the inputs mid-search: plan again once.
            reason = str(exc)
            continue
        record = {"date": target.isoformat(), "savedAtUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "added": saved["added"], "offers": saved["offers"], "complete": saved["complete"]}
        if copied is not None:
            record["fixedSchedule"] = copied["centres"]
        _save_marker(flow, record, None if saved["complete"] else saved["message"])
        return {"status": "SAVED", **record, "message": saved["message"]}
    raise ValueError(reason)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Plan tomorrow and report, without saving")
    args = parser.parse_args()
    from database.db import engine
    from main_workflow.config import WorkflowConfig
    from main_workflow.service import MainWorkflow

    flow = MainWorkflow(engine, WorkflowConfig.from_environment())

    def refuse(*_args, **_kwargs):
        raise RuntimeError("The night plan never sends messages")

    flow.send = refuse  # The night plan only prepares offers for staff release.
    target = flow.next_offer_date()
    try:
        if args.check:
            from services.fixed_copy import check_day

            copied = check_day(flow, target)
            result, _ = flow.preview_daily(target, None)
            visits = [item for item in result.appointments if item.date == target]
            print(json.dumps({"mode": "CHECK ONLY", "date": target.isoformat(), "status": result.status,
                              "visits": len(visits), "children": len({item.patient_id for item in visits}),
                              "passedChecks": not any(result.validation.values()), "fixedSchedule": copied}))
            return
        print(json.dumps(plan_and_save(flow, target)))
    except ValueError as exc:
        with flow.lock, flow.sessions.begin() as session:
            flow._job_warning(session, _alert_key(target), "Night plan incomplete — some centres not planned"
                              if isinstance(exc, PartlySaved) else "Night plan failed — nothing saved",
                              f"{target.isoformat()}: {exc} Generate and save tomorrow's plan before sending WhatsApp.")
        print(f"Night plan stopped for {target.isoformat()}: {exc}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
