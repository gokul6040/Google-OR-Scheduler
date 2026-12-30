"""Run the existing UI handlers against the selected isolated test session."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime
import re
import secrets
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from config import SolverSettings

GET_ROUTES = (
    r"/api/schedules/jobs/\d+",
    r"/api/(overview|daily-overview|schedule|patients|therapists|operations|health|shifts|meetings|holidays|fixed-schedule|therapy-names)",
    r"/api/schedule/history",
    r"/api/zoho/(status|draft)",
    r"/api/patients/\d+/preferences",
    r"/api/patients/\d+/activation",
    r"/api/appointments/\d+/(replacement-candidates|reservation-context)",
)
POST_ROUTES = (
    r"/api/reset",
    r"/api/zoho/import",
    r"/api/zoho/export/(preview|prepare|ack|failures|finish|push)",
    r"/api/absences",
    r"/api/operations/rescheduling/clear",
    r"/api/patients/export",
    r"/api/schedule/export",
    r"/api/patients/\d+/preferences",
    r"/api/patients/\d+/status",
    r"/api/patients/\d+/schedule",
    r"/api/therapists/\d+/status",
    r"/api/therapists/\d+/school-going",
    r"/api/therapists/\d+/work-days",
    r"/api/therapists/shift",
    r"/api/shifts",
    r"/api/shifts/\d+/archive",
    r"/api/shifts/default/archive",
    r"/api/shifts/\d+/reactivate",
    r"/api/meetings(?:/remove)?",
    r"/api/holidays(?:/remove)?",
    r"/api/therapy-names(?:/convert)?",
    r"/api/fixed-schedule/(check|change|suggestions|together|accept|switch|rearrange|apply-move)",
    r"/api/appointments/\d+/(cancel|staff-cancel|move|reservation-preview|reserve)",
    r"/api/calendar/(reservation-preview|reserve)",
    r"/api/schedules/generate",
    r"/api/schedules/[0-9a-f-]+/save",
    r"/api/schedule/(move/options|move/apply|history/preview|history/apply)",
)


def generate_daily_preview(request, instance) -> None:
    """Reuse the daily flow's inputs, with the shared UI's review/save contract."""
    import web_app

    body = request.read_json()
    target = web_app.parse_date(body.get("start"), "start")
    seconds = web_app.parse_search_seconds(body.get("searchSeconds"))
    if body.get("planningMode", "day") != "day":
        raise web_app.ApiError(400, "This workflow plans one selected day at a time")
    if type(body.get("background", False)) is not bool:
        raise web_app.ApiError(400, "background must be true or false")
    # Production always gets the agreed five-minute maximum, even when an old
    # browser sends the former 20-second quick-preview selection.
    settings = replace(instance.flow.solver_settings, max_time_seconds=(
        300.0 if not instance.flow.is_test else seconds))
    if body.get("background") or not instance.flow.is_test:
        from flow_test.planning_tasks import submit_preview
        request.send_json(submit_preview(instance, target, body.get("patients"), settings), 202)
        return
    request.send_json(build_daily_preview(instance, target, body.get("patients"), settings), 201)


def build_daily_preview(instance, target: date, patient_codes: list[str] | None, settings: SolverSettings) -> dict:
    """Generate an unsaved preview; usable by synchronous tests and background jobs."""
    import web_app

    try:
        result, pinned = instance.flow.preview_daily(
            target, patient_codes, settings=settings,
        )
    except ValueError as exc:
        raise web_app.ApiError(400, str(exc)) from exc
    # The solver counts the whole week. Only selected-day rows may be displayed
    # or passed to a one-day save; including other pinned days would duplicate
    # them because the existing saver checks only its requested date range.
    day_result = replace(result, appointments=[a for a in result.appointments if a.date == target])
    new_count = sum(a not in pinned for a in day_result.appointments)
    offer_on_save = target == instance.flow.next_offer_date()
    preview_id = str(uuid4())
    instance.previews[preview_id] = {
        "result": day_result, "start": target, "horizon_days": 1,
        "created": datetime.utcnow(),
        "offer_on_save": offer_on_save,
    }
    context = web_app.WORKSPACE_CONTEXT.set({"sessions": instance.flow.sessions,
        "previews": instance.previews, "flow": instance.flow,
        "admin_user": getattr(instance.flow, "admin_id", "scheduler_manager")})
    try:
        payload = web_app.serialize_preview(day_result, target, target)
    finally:
        web_app.WORKSPACE_CONTEXT.reset(context)
    payload.update({
        "previewId": preview_id, "planningStart": target.isoformat(),
        "planningMode": "day", "planningDays": 1,
        "newSessions": new_count, "scheduledOnSelectedDay": len(day_result.appointments),
        "autoOfferOnSave": offer_on_save, "liveMessaging": getattr(instance.flow, "messaging_enabled", instance.flow.live),
        "heldCentres": result.statistics.get("held_centres", []),
        "childrenNotPlanned": result.statistics.get("held_children", []),
        "messagingPaused": instance.flow.live and not getattr(instance.flow, "messaging_enabled", instance.flow.live),
    })
    # Keep the response alongside the draft, not in a long-lived queue payload.
    preview = instance.previews[preview_id]
    preview["response"] = payload
    instance.previews[preview_id] = preview
    return payload


def save_daily_preview(request, instance, preview_id: str) -> None:
    """Publish tomorrow's calendar as part of its save, preserving safe retries."""
    import web_app

    request.read_json()
    preview = instance.previews.get(preview_id)
    if preview is None:
        raise web_app.ApiError(404, "This preview has expired. Generate it again.")
    if "saved_response" in preview:
        request.send_json(preview["saved_response"])
        return
    try:
        response = instance.flow.save_calendar(
            preview["result"], preview["start"],
            expected_offer_on_save=preview["offer_on_save"],
        )
    except ValueError as exc:
        raise web_app.ApiError(409, str(exc)) from exc
    preview["saved_response"] = response
    # Write back: previews may live in the shared database, where `get` returns a copy.
    instance.previews[preview_id] = preview
    request.send_json(response)


ASSISTANT_ROUTES = {
    ("GET", "/api/assistant/status"),
    ("POST", "/api/assistant/messages"),
    ("POST", "/api/assistant/memory/clear"),
}


def assistant_enabled() -> bool:
    """Opt-in per deployment (Thanal, 13 Nov 2026); other apps keep the assistant off."""
    import os
    return os.getenv("SCHEDULING_ASSISTANT_ENABLED", "false").strip().lower() == "true"


def run_assistant(request, instance, prefix: str) -> None:
    """Answer scheduling questions from this workflow's database, read-only.

    Runs WITHOUT the workflow lock: it only reads, and an AI reply can take
    seconds, which must not hold up offers, imports or other screens. With
    portal sign-in on, only signed-in admins may use it (not the jobs' key).
    """
    import web_app
    from services.portal_auth import enabled as portal_enabled

    user = getattr(request, "portal_user", None)
    if portal_enabled() and not (user and user.get("role") == "admin"):
        request.close_connection = True
        request.send_json({"error": "The scheduling assistant is available to signed-in admins."}, 403)
        return
    if not hasattr(instance, "previews"):
        instance.previews = {}
    context = web_app.WORKSPACE_CONTEXT.set({
        "sessions": instance.flow.sessions, "previews": instance.previews,
        "admin_user": (user or {}).get("email", getattr(instance.flow, "admin_id", "scheduler_manager")),
        "flow": instance.flow, "assistant_read_only": True,
    })
    adapter = web_app.TherapySchedulerHandler.__new__(web_app.TherapySchedulerHandler)
    adapter.__dict__.update(request.__dict__)
    adapter.path = request.path.removeprefix(prefix)
    adapter._headers_buffer = []
    try:
        adapter.do_GET() if request.command == "GET" else adapter.do_POST()
    finally:
        web_app.WORKSPACE_CONTEXT.reset(context)
        request.close_connection = adapter.close_connection


def reserve_with_offer(adapter, instance, source_id: int | None) -> None:
    """Save a staff addition; WhatsApp when asked, or automatically before the 11:00 send.

    Before 11:00 the day before, every child staff add for tomorrow (replacement or empty
    calendar slot) gets the 11:00 offer like the night plan's children (24 Nov 2026).
    """
    import web_app
    from services.admin_reservation_service import EmptySlot
    from services.therapy_schedule_template import staff_addition_auto_offer

    body = adapter.read_json()
    patient_id = body.get("patientId")
    if type(patient_id) is not int or patient_id <= 0:
        raise web_app.ApiError(400, "Choose a patient from the patient list")
    for name in ("wholeVisit", "overrideWarnings"):
        if name in body and type(body[name]) is not bool:
            raise web_app.ApiError(400, f"{name} must be true or false")
    opening = None
    if source_id is None:
        for name, label in (("therapistId", "doctor"), ("departmentId", "therapy"), ("locationId", "branch"),
                            ("slot", "session time")):
            if type(body.get(name)) is not int or body[name] < (0 if name == "slot" else 1):
                raise web_app.ApiError(400, f"Choose a valid {label}")
        if not isinstance(body.get("date"), str):
            raise web_app.ApiError(400, "Choose a valid appointment date")
        opening = EmptySlot(date=web_app.parse_date(body.get("date")), slot_index=body["slot"],
                            therapist_id=body["therapistId"], department_id=body["departmentId"],
                            location_id=body["locationId"])
        target = opening.date
        location_id = opening.location_id
    else:
        with instance.flow.sessions() as session:
            source = session.get(web_app.Appointment, source_id)
            target = source.date if source is not None else None
            location_id = source.location_id if source is not None else None
    auto = target is not None and staff_addition_auto_offer(instance.flow, target, location_id)
    if body.get("mode") != "with_messaging" and not auto:
        if source_id is None:
            adapter.empty_slot_reservation(body, True)
        else:
            adapter.admin_reservation(source_id, body, save=True)
        return
    try:
        result = instance.flow.reserve_with_message(
            source_id, patient_id=patient_id, opening=opening,
            request_id=body.get("requestId"), preview_token=body.get("previewToken"),
            whole_visit=body.get("wholeVisit", True) if source_id is not None else False,
            override_warnings=body.get("overrideWarnings", False),
            fallback_without_message=auto and body.get("mode") != "with_messaging",
            immediate=not auto and body.get("mode") == "with_messaging",
        )
    except ValueError as exc:
        raise web_app.ApiError(409, str(exc)) from exc
    adapter.send_json({**result, "autoOffer": auto})


def dispatch_shared_api(request, instance, *, prefix: str = "/test") -> bool:
    """Allow local UI workflows with a request-scoped session and previews."""
    path = urlsplit(request.path).path.removeprefix(prefix)
    patterns = GET_ROUTES if request.command == "GET" else POST_ROUTES
    local_route = any(re.fullmatch(pattern, path) for pattern in patterns)
    assistant_status = path == "/api/assistant/status" and request.command == "GET"
    assistant_route = assistant_enabled() and (request.command, path) in ASSISTANT_ROUTES
    if not local_route and not assistant_status and not assistant_route:
        return False
    if not secrets.compare_digest(request.headers.get("Authorization", ""), f"Bearer {instance.token}"):
        request.close_connection = True
        request.send_json({"error": "Enter the test admin key to open this workspace."}, 401)
        return True
    if assistant_route:
        run_assistant(request, instance, prefix)
        return True
    if assistant_status:
        request.send_json({"configured": False})
        return True
    if request.command == "POST" and re.fullmatch(r"/api/appointments/\d+/cancel", path):
        request.read_json()
        request.send_json({"error": "Refresh the app and use Cancel appointment with a scope and reason."}, 409)
        return True
    import web_app

    planning_status = re.fullmatch(r"/api/schedules/jobs/(\d+)", path)
    if request.command == "GET" and planning_status:
        from flow_test.planning_tasks import preview_status
        request.send_json(preview_status(instance, int(planning_status[1])))
        return True

    # A background solver takes its own short snapshot lock. Never hold the
    # request's outer workflow lock for the lifetime of a synchronous solve.
    if request.command == "POST" and path == "/api/schedules/generate":
        generate_daily_preview(request, instance)
        return True

    if path == "/api/zoho/import" and getattr(instance.flow, "remote_worker", False):
        from flow_test.zoho_routes import dispatch_zoho

        # The remote worker uses the same database mutex. Holding it while
        # waiting for that worker's HTTP response would deadlock the import.
        # Its import transaction takes the shared lock; local refresh takes its
        # own lock only after the remote request has finished.
        getattr(instance, "zoho_dispatch", dispatch_zoho)(request, instance, path)
        return True

    if path == "/api/zoho/export/push":
        from flow_test.zoho_calendar import dispatch_calendar_push
        # State helpers take their own locks. External HTTP must not block
        # incoming replies or other calendar reads through the workflow lock.
        getattr(instance, "calendar_push", dispatch_calendar_push)(request, instance)
        return True

    if request.command == "POST" and path in (
            "/api/schedule/move/options", "/api/schedule/history/preview",
            "/api/fixed-schedule/suggestions", "/api/fixed-schedule/together", "/api/fixed-schedule/rearrange",
            "/api/therapy-names/convert"):
        # Read-only planning (and the AI's thinking time) must never hold the workflow lock.
        if not hasattr(instance, "previews"):
            instance.previews = {}
        context = web_app.WORKSPACE_CONTEXT.set({
            "sessions": instance.flow.sessions, "previews": instance.previews,
            "admin_user": (getattr(request, "portal_user", None) or {}).get("email", getattr(instance.flow, "admin_id", "scheduler_manager")),
            "flow": instance.flow,
        })
        adapter = web_app.TherapySchedulerHandler.__new__(web_app.TherapySchedulerHandler)
        adapter.__dict__.update(request.__dict__)
        adapter.path = request.path.removeprefix(prefix)
        adapter._headers_buffer = []
        try:
            body = adapter.read_json()
            if path == "/api/therapy-names/convert":
                adapter.send_json(web_app.convert_therapy_names())
            elif path == "/api/fixed-schedule/rearrange":
                adapter.send_json(web_app.fixed_move_payload(body, save=False))
            elif path.startswith("/api/fixed-schedule/"):
                adapter.send_json(web_app.fixed_suggestions_payload(body, plan=path.endswith("together")))
            else:
                adapter.send_json(web_app.move_options_payload(body) if path.endswith("options")
                                  else web_app.history_preview_payload(body))
        except web_app.ApiError as exc:
            adapter.send_json({"error": exc.message}, exc.status)
        finally:
            web_app.WORKSPACE_CONTEXT.reset(context)
        return True

    status_change = request.command == "POST" and (
        re.fullmatch(r"/api/(patients|therapists)/\d+/status", path)
        or re.fullmatch(r"/api/appointments/\d+/staff-cancel", path)
        or path in ("/api/holidays", "/api/holidays/remove", "/api/schedule/move/apply", "/api/schedule/history/apply"))
    # Match the worker's lock order so a send is settled before deciding how to handle its offer.
    with (instance.flow.sender_lock if status_change else nullcontext()), instance.flow.lock:
        if not hasattr(instance, "previews"):
            instance.previews = {}
        context = web_app.WORKSPACE_CONTEXT.set({
            "sessions": instance.flow.sessions, "previews": instance.previews,
            "admin_user": (getattr(request, "portal_user", None) or {}).get("email", getattr(instance.flow, "admin_id", "scheduler_manager")),
            "flow": instance.flow,
        })
        adapter = web_app.TherapySchedulerHandler.__new__(web_app.TherapySchedulerHandler)
        adapter.__dict__.update(request.__dict__)
        adapter.path = request.path.removeprefix(prefix)
        adapter._headers_buffer = []
        try:
            save = re.fullmatch(r"/api/schedules/([0-9a-f-]+)/save", path)
            reservation = re.fullmatch(r"/api/appointments/(\d+)/reserve", path)
            if path.startswith("/api/zoho/export/"):
                from flow_test.zoho_export import dispatch_export
                dispatch_export(adapter, instance, path.rsplit("/", 1)[-1])
            elif path in {"/api/zoho/import", "/api/zoho/status", "/api/zoho/draft"}:
                from flow_test.zoho_routes import dispatch_zoho
                getattr(instance, "zoho_dispatch", dispatch_zoho)(adapter, instance, path)
            elif request.command == "POST" and path == "/api/reset":
                body = adapter.read_json()
                try:
                    result = instance.flow.reset_test_data(body.get("confirmation"))
                except ValueError as exc:
                    raise web_app.ApiError(409, str(exc)) from exc
                instance.previews.clear()
                adapter.send_json(result)
            elif request.command == "POST" and save:
                save_daily_preview(adapter, instance, save[1])
            elif request.command == "POST" and (reservation or path == "/api/calendar/reserve"):
                reserve_with_offer(adapter, instance, int(reservation[1]) if reservation else None)
            elif request.command == "GET" and path == "/api/overview":
                local_today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
                adapter.send_json({**web_app.overview_payload(local_today), "planningMode": "day"})
            elif request.command == "GET":
                adapter.do_GET()
            else:
                adapter.do_POST()
        finally:
            web_app.WORKSPACE_CONTEXT.reset(context)
            request.close_connection = adapter.close_connection
    return True
