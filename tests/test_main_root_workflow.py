"""The full main / app uses retained test records without touching main storage."""

from copy import deepcopy
from datetime import date, datetime
import json
from urllib.parse import quote
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select

from config import SOLVER_SETTINGS
from database.models import Appointment, AuditLog, Patient
from flow_test.models import FlowJob, FlowOffer, FlowSetting
from flow_test.service import FlowTest
from flow_test.zoho_import import apply_reports
from main_workflow import mount
from main_workflow.retained_data import ExistingTestWorkflow, TestDataRuntime as RootTestRuntime
from tests.test_flow_test_mount import request


DAY = date(2026, 10, 23)
KEY = "dummy-root-main-access-key-at-least-32-characters"


@pytest.fixture
def root_store(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOW_TEST_RECIPIENTS_B64", "e30=")
    monkeypatch.setenv("MAIN_WORKFLOW_LIVE", "false")
    path = tmp_path / "existing-test.sqlite"
    original = FlowTest("sqlite:///" + path.as_posix())
    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    apply_reports(original, reports)
    original.generate(DAY, ["TEST-H"])
    original.engine.dispose()
    monkeypatch.setenv("MAIN_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", "true")
    monkeypatch.setenv("MAIN_WORKFLOW_DATA_SOURCE", "test")
    monkeypatch.setenv("MAIN_WORKFLOW_ADMIN_TOKEN", KEY)
    monkeypatch.setenv("MAIN_WORKFLOW_TEST_DATABASE_URL", "sqlite:///" + path.as_posix())
    monkeypatch.delenv("MAIN_WORKFLOW_TEST_DATABASE_SCHEMA", raising=False)
    yield path


@pytest.fixture
def root_main(root_store, monkeypatch):
    instance = RootTestRuntime()
    instance.flow.next_offer_date = lambda: DAY
    monkeypatch.setattr(mount, "_runtime", instance)
    yield instance
    instance.close()


def payload(path, body=None, token=KEY):
    status, raw = request(path, body, token=token)
    return status, json.loads(raw)


def test_manual_daily_whatsapp_releases_only_the_reviewed_centre(root_main, monkeypatch, workflow_clock):
    from datetime import timedelta
    from database.models import AppointmentStatus, Location, Therapist, TreatmentRequirement
    from flow_test import service as flow_service
    from services import therapy_schedule_template as template

    workflow_clock(DAY - timedelta(days=1), 10, 35)
    clock = flow_service.datetime
    monkeypatch.setattr(template, "datetime", clock)
    flow = root_main.flow
    flow.transport.mode = "template"
    flow.transport.profile = template.PROFILE
    flow.transport.timed_schedule = True
    calls = []
    monkeypatch.setattr(flow, "send", lambda kind, message: calls.append((kind, message)) or "simulated")
    with flow.lock, flow.sessions.begin() as session:
        appointment = session.scalars(select(Appointment).where(Appointment.date == DAY)).first()
        centre_a = appointment.location_id
        patient_a = session.get(Patient, appointment.patient_id).patient_code
        centre = Location(name="Second test centre", capacity=4)
        session.add(centre)
        session.flush()
        doctor = Therapist(name="Second centre therapist", therapist_code="SECOND-CENTRE",
                           department_id=appointment.department_id, location_id=centre.id)
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-A"))
        session.add(doctor)
        session.flush()
        course = TreatmentRequirement(patient_id=patient.id, department_id=appointment.department_id,
                                      assigned_therapist_id=doctor.id, location_id=centre.id,
                                      sessions_per_week=1, sequence_order=0)
        session.add(course)
        session.flush()
        session.add(Appointment(patient_id=patient.id, therapist_id=doctor.id, location_id=centre.id,
                                department_id=appointment.department_id, treatment_requirement_id=course.id,
                                date=DAY, slot_index=0, status=AppointmentStatus.PROPOSED))
        session.flush()
        assert flow._publish(session, DAY) == 2
        centre_b = centre.id
        assert all(job.status == template.DAILY_SEND_HOLD for job in session.scalars(select(FlowJob)))
        # Reproduce a legacy timed offer which was already queued before deployment.
        other = session.scalar(select(FlowOffer).where(FlowOffer.patient_code == "TEST-A"))
        for job in session.scalars(select(FlowJob)):
            params = json.loads(job.payload)
            if params["token"] == other.token:
                params.pop("daily_hold")
                params["not_before"] = clock.now().timestamp()
                job.payload, job.status = json.dumps(params), "QUEUED"
    assert flow.drain() >= 1 and calls == []  # the sender holds even the old timed job
    request_body = {"date": DAY.isoformat(), "locationId": centre_a}
    preview = "/api/daily-whatsapp/preview"
    send = "/api/daily-whatsapp/send"
    assert payload(preview, request_body, token="wrong")[0] == 401
    assert payload(preview, {"date": DAY.isoformat()})[0] == 409
    assert payload(preview, dict(request_body, date=(DAY - timedelta(days=1)).isoformat()))[0] == 409
    status, review = payload(preview, request_body)
    assert status == 200 and review["families"] == review["messages"] == 1
    assert calls == []
    # Save a changed time and update the held offer before the second review.
    with flow.lock, flow.sessions.begin() as session:
        offer = session.scalar(select(FlowOffer).where(FlowOffer.patient_code == patient_a))
        items = flow._offer_items(session, offer)
        items[0].slot_index = 3
        offer.snapshot = flow._snapshot(items)
    assert payload(send, dict(request_body, version=review["version"]))[0] == 409
    revised = payload(preview, request_body)[1]
    status, result = payload(send, dict(request_body, version=revised["version"]))
    assert status == 200 and result["queued"] == 1
    assert calls == []
    assert payload(send, dict(request_body, version=revised["version"]))[0] == 409
    assert flow.drain() == 1
    assert len(calls) == 1 and calls[0][1]["fields"]["patient_code"] == patient_a
    assert "11:15" in calls[0][1]["fields"]["schedule"]
    assert payload(preview, request_body)[1]["messages"] == 0
    assert payload(preview, dict(request_body, locationId=centre_b))[1]["messages"] == 1


def test_main_root_serves_full_app_and_existing_test_database(root_main, monkeypatch):
    import web_app

    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    status, html = request("/")
    assert status == 200 and b'/main-workflow-config.js' in html
    assert b'src="/app.js?v=' in html and b'/test/shared.js' not in html
    status, config = request("/main-workflow-config.js")
    assert status == 200 and b'"apiPrefix": ""' in config and b'"dataSource": "test"' in config
    assert payload("/api/overview")[1]["planningMode"] == "day"
    patients = payload("/api/patients")[1]["patients"]
    assert {p["code"] for p in patients} == {f"TEST-{c}" for c in "ABCDEFGH"}
    state = payload(f"/api/state?date={DAY}")[1]
    assert state["appointments"][0]["patient"] == "TEST-H"
    assert state["test_data"] and state["allow_simulation"]
    assert root_main.flow.solver_settings == SOLVER_SETTINGS
    assert payload(f"/test/api/state?date={DAY}")[1] == state


def test_main_calendar_staff_cancel_uses_its_bound_store(root_main, monkeypatch):
    import web_app
    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Unselected main storage was opened"))
    with root_main.flow.sessions() as session:
        identifier = session.scalar(select(Appointment.id).where(Appointment.date == DAY))
    status, result = payload(f"/api/appointments/{identifier}/staff-cancel",
                             {"scope": "session", "reason": "Staff received a cancellation"})
    assert status == 200 and result["cancelledIds"] == [identifier]
    status, calendar = payload(f"/api/schedule?start={DAY}&days=1")
    assert status == 200 and calendar["staffCancellationEnabled"]
    assert next(a for a in calendar["appointments"] if a["id"] == identifier)["status"] == "CANCELLED_PATIENT"


def test_main_meeting_settings_use_the_workflow_store_and_invalidate_a_daily_preview(root_main):
    generate = {"start": str(DAY), "patients": ["TEST-A"], "searchSeconds": 20}
    status, draft = payload("/api/schedules/generate", generate)
    assert status == 201 and draft["newSessions"] > 0
    appointment = next(item for item in draft["appointments"] if item["patientCode"] == "TEST-A")
    meeting = {"locationId": appointment["locationId"], "weekday": DAY.weekday(), "slot": appointment["slot"]}
    assert payload("/api/meetings", meeting, token="wrong")[0] == 401
    status, result = payload("/api/meetings", meeting)
    assert status == 200 and result["meetings"][0]["slot"] == meeting["slot"]
    status, calendar = payload(f"/api/schedule?start={DAY}&days=1")
    assert status == 200 and calendar["meetingSlots"][0]["weekday"] == DAY.weekday()
    assert payload(f"/api/schedules/{draft['previewId']}/save", {})[0] == 409
    assert payload("/api/meetings/remove", meeting)[1]["meetings"] == []


def test_patient_status_requires_reason_and_survives_sync(root_main):
    patient = payload("/api/patients?q=TEST-A")[1]["patients"][0]
    path = f"/api/patients/{patient['id']}/status"
    assert payload(path, {"active": False, "reason": "   "})[0] == 400
    assert payload(path, {"active": "false", "reason": "Paused"})[0] == 400
    assert payload(path, {"active": False, "reason": "Paused"}, token="wrong")[0] == 401

    generate = {"start": str(DAY), "patients": ["TEST-A"], "searchSeconds": 20}
    status, draft = payload("/api/schedules/generate", generate)
    assert status == 201 and draft["newSessions"] > 0
    inactive = {"active": False, "reason": "  Paused by family  "}
    assert payload(path, inactive) == (200, {"active": False})
    assert payload(path, inactive) == (200, {"active": False})
    assert payload(f"/api/schedules/{draft['previewId']}/save", {})[0] == 409
    assert payload("/api/schedules/generate", generate)[1]["newSessions"] == 0

    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    apply_reports(root_main.flow, reports)
    assert not payload("/api/patients?q=TEST-A")[1]["patients"][0]["active"]
    assert payload(path, {"active": True}) == (200, {"active": True})
    assert payload("/api/schedules/generate", generate)[1]["newSessions"] > 0
    with root_main.flow.sessions() as session:
        history = list(session.scalars(select(AuditLog).where(
            AuditLog.entity == f"patient:{patient['id']}", AuditLog.action == "patient_status_changed",
        ).order_by(AuditLog.id)))
        assert [json.loads(item.new_value) for item in history] == [
            {"active": False, "reason": "Paused by family"}, {"active": True, "reason": None},
        ]
        assert all(item.timestamp and item.user == root_main.flow.admin_id for item in history)


def test_activation_http_rejects_bad_source_even_when_posted_directly(root_main):
    from services.patient_activation_service import store_activation_review
    patient = payload("/api/patients?q=TEST-A")[1]["patients"][0]
    path = f"/api/patients/{patient['id']}"
    assert payload(path + "/status", {"active": False, "reason": "Paused"})[0] == 200
    review = {"source": "thanal/eic", "checkedAt": "2026-11-10T08:00:00Z", "planCodes": ["TEST-A"],
              "issues": {"TEST-A": ["The phone number is invalid. Correct it in Zoho.",
                                      "Speech therapy: no consultant is selected. Choose a consultant in Zoho."]}}
    with root_main.flow.sessions.begin() as session:
        store_activation_review(session, review)
    assert payload(path + "/activation", token="wrong")[0] == 401
    assert payload("/api/patients/999999/activation")[0] == 404
    status, check = payload(path + "/activation")
    assert status == 200 and not check["canActivate"] and len(check["issues"]) == 2
    status, rejected = payload(path + "/status", {"active": True})
    assert status == 409 and rejected["activation"] == check
    assert not payload("/api/patients?q=TEST-A")[1]["patients"][0]["active"]
    review["issues"] = {}
    with root_main.flow.sessions.begin() as session:
        store_activation_review(session, review)
    assert payload(path + "/activation")[1]["canActivate"]
    assert payload(path + "/status", {"active": True}) == (200, {"active": True})


def test_activation_explains_missing_plan_and_blocks_unreviewed_baseline(root_main):
    from services.patient_activation_service import store_activation_review
    patient = payload("/api/patients?q=TEST-A")[1]["patients"][0]
    path = f"/api/patients/{patient['id']}"
    with root_main.flow.sessions.begin() as session:
        session.add(AuditLog(action="patient_roster_baseline", entity="roster:fictional", user="tester"))
    assert not payload(path + "/activation")[1]["canActivate"]
    with root_main.flow.sessions.begin() as session:
        store_activation_review(session, {"source": "thanal/eic", "checkedAt": "2026-11-10T08:00:00Z",
                                          "planCodes": [], "issues": {}})
    check = payload(path + "/activation")[1]
    assert not check["canActivate"] and "Calicut report" in check["issues"][0]


@pytest.mark.parametrize("sent", [False, True])
def test_deactivation_withdraws_unsent_offers_and_flags_sent_ones(root_main, monkeypatch, sent):
    import web_app

    class ClinicClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(DAY.year, DAY.month, DAY.day, tzinfo=tz)

    monkeypatch.setattr(web_app, "datetime", ClinicClock)
    _, draft = payload("/api/schedules/generate", {
        "start": str(DAY), "patients": ["TEST-A"], "searchSeconds": 20,
    })
    assert payload(f"/api/schedules/{draft['previewId']}/save", {})[0] == 200
    if sent:
        assert payload("/api/process", {})[0] == 200
        before = payload("/api/zoho/export/preview", {"date": str(DAY)})[1]["wouldAssumeAcceptedVisits"]
    patient = payload("/api/patients?q=TEST-A")[1]["patients"][0]
    assert payload(f"/api/patients/{patient['id']}/status", {
        "active": False, "reason": "Paused by family",
    })[0] == 200

    state = payload(f"/api/state?date={DAY}")[1]
    offer = next(item for item in state["offers"] if item["patient"] == "TEST-A")
    bookings = {item["status"] for item in state["appointments"] if item["id"] in offer["appointment_ids"]}
    if sent:
        assert offer["send_status"] == "SIMULATED"
        assert bookings == {"PENDING_CONFIRMATION"}
        assert any(item["reason"] == "Inactive patient — review existing offer" for item in state["inbox"])
        preview = payload("/api/zoho/export/preview", {"date": str(DAY)})[1]
        assert preview["wouldAssumeAcceptedVisits"] == before - 1
        assert set(offer["appointment_ids"]) <= set(preview["awaitingFinalisation"])
        assert payload("/api/simulate", {"token": offer["token"], "action": "YES"})[0] == 200
        assert payload("/api/process", {})[0] == 200
        reviewed = payload(f"/api/state?date={DAY}")[1]
        assert {
            item["status"] for item in reviewed["appointments"] if item["id"] in offer["appointment_ids"]
        } == {"PENDING_CONFIRMATION"}
        assert any(item["reason"] == "Inactive patient accepted an offer — staff review"
                   for item in reviewed["inbox"])
        with root_main.flow.sessions() as session:
            assert session.get(FlowOffer, offer["token"]).state == "PENDING"
            assert session.scalar(select(AuditLog.id).where(
                AuditLog.action == "flow_reply_yes", AuditLog.entity == f"offer:{offer['token']}",
            )) is None
    else:
        assert (offer["send_status"], offer["state"]) == ("OBSOLETE", "CLOSED")
        assert bookings == {"CANCELLED_OTHER"}
    assert next(item for item in state["appointments"] if item["patient"] == "TEST-H")["status"] in {
        "PROPOSED", "PENDING_CONFIRMATION",
    }


@pytest.mark.parametrize("path", ["/webhooks", "/webhooks/", "/calendar/next", "/missing-page?view=schedule"])
def test_main_fallback_pages_include_workflow_login_and_test_database_config(root_main, monkeypatch, path):
    import web_app

    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    status, html = request(path, token="wrong")
    assert status == 200
    assert b'/main-workflow-config.js' in html
    assert b'/main-workspace.js' in html
    assert payload("/api/overview", token="wrong")[0] == 401


def test_main_fallback_keeps_whatsapp_verification_endpoint(root_main, monkeypatch):
    import web_app
    from services.whatsapp_service import WhatsAppWebhookSettings

    monkeypatch.setattr(web_app, "webhook_settings_from_environment",
                        lambda: WhatsAppWebhookSettings("verify-token", "app-secret"))
    status, body = request("/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=verify-token&hub.challenge=challenge-value")
    assert status == 200 and body == b"challenge-value"
    assert request("/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=challenge-value")[0] == 403


def test_hosted_main_needs_no_key_while_test_and_workflow_remain_keyed(root_main, monkeypatch):
    import web_app

    monkeypatch.setenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", "false")
    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    # Hosted access must not accidentally retain the loopback-only restriction.
    monkeypatch.setattr(mount, "local_request_allowed", lambda _request: False)
    assert payload("/api/overview", token="")[0] == 200
    status, patients = payload("/api/patients", token="")
    assert status == 200 and {p["code"] for p in patients["patients"]} == {f"TEST-{c}" for c in "ABCDEFGH"}
    assert payload(f"/api/state?date={DAY}", token="")[0] == 200
    assert payload("/api/schedules/generate", {"start": str(DAY), "patients": ["TEST-A"], "searchSeconds": 20}, token="")[0] == 201
    assert payload("/test/api/state", token="")[0] == 401
    assert payload("/workflow/api/patients", token="")[0] == 401
    assert payload("/api/reset", {}, token="")[0] == 404
    status, config = request("/main-workflow-config.js", token="")
    assert status == 200 and b'"requiresAccessKey": false' in config
    assert b'"dataSource": "test"' in config


@pytest.mark.parametrize("headers", [
    {"Host": "scheduler.example", "Origin": "https://elsewhere.example"},
    {"Host": "scheduler.example", "Sec-Fetch-Site": "cross-site"},
])
def test_hosted_main_rejects_cross_origin_mutations(root_main, monkeypatch, headers):
    monkeypatch.setenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", "false")
    responses = []
    handler = SimpleNamespace(command="POST", path="/api/schedules/generate", headers=headers,
                              close_connection=False, send_json=lambda body, status: responses.append((status, body)))
    mount.dispatch(handler, prefix="")
    assert responses[0][0] == 403


def test_root_api_auth_and_unknown_actions_never_fall_through(root_main, monkeypatch):
    import web_app

    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    assert payload("/api/patients", token="wrong")[0] == 401
    assert payload("/api/source/initialize", {}, token="wrong")[0] == 401
    for path in ("source/initialize", "reset", "generate", "assistant/messages", "zoho/sync"):
        assert payload("/api/" + path, {})[0] == 404
    assert payload("/api/zoho/status")[1]["source"] == "nidhin.kumar_turnb/test-gokul"
    assert len(payload("/api/patients")[1]["patients"]) == 8


def test_local_test_app_needs_no_key_but_rejects_cross_origin_and_nonlocal_hosts(root_main, monkeypatch):
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from web_app import TherapySchedulerHandler

    monkeypatch.setenv("MAIN_WORKFLOW_LOCAL_NO_AUTH", "true")
    server = ThreadingHTTPServer(("127.0.0.1", 0), TherapySchedulerHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{server.server_port}"

    def fetch(path, *, headers=None, body=None):
        request = Request(base + path, headers=headers or {}, data=body)
        try:
            with opener.open(request, timeout=20) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    try:
        assert fetch("/api/overview")[0] == 200
        assert fetch("/api/patients")[0] == 200
        assert fetch(f"/api/state?date={DAY}")[0] == 200
        assert fetch("/api/reset", body=b"{}", headers={"Content-Type": "application/json"})[0] == 404
        assert fetch("/api/patients", headers={"Origin": "https://example.com"})[0] == 403
        assert fetch("/api/patients", headers={"Host": f"example.com:{server.server_port}"})[0] == 403
        assert fetch("/api/patients", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert fetch("/workflow/api/patients")[0] == 401
        assert b'"localNoAuth": true' in fetch("/main-workflow-config.js")[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_local_password_free_mode_refuses_non_loopback_binding(monkeypatch):
    import web_app

    monkeypatch.setenv("MAIN_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("MAIN_WORKFLOW_DATA_SOURCE", "test")
    monkeypatch.setenv("MAIN_WORKFLOW_LOCAL_NO_AUTH", "true")
    with pytest.raises(ValueError, match="loopback"):
        web_app.run(host="0.0.0.0", port=0)


def test_root_main_review_save_offer_replies_and_attendance(root_main):
    status, draft = payload("/api/schedules/generate", {"start": str(DAY), "patients": ["TEST-A"], "searchSeconds": 20})
    assert status == 201 and draft["appointments"]
    assert draft["autoOfferOnSave"] and not draft["liveMessaging"]
    path = f"/api/schedules/{draft['previewId']}/save"
    status, saved = payload(path, {})
    assert status == 200 and saved["offers"] >= 1
    assert payload(path, {})[1] == saved
    assert payload("/api/process", {})[0] == 200
    state = payload(f"/api/state?date={DAY}")[1]
    offer = next(item for item in state["offers"] if item["patient"] == "TEST-A")
    assert offer["send_status"] == "SIMULATED"
    assert payload("/api/simulate", {"token": offer["token"], "action": "HELP"})[0] == 200
    payload("/api/process", {})
    assert payload(f"/api/state?date={DAY}")[1]["inbox"]
    payload("/api/simulate", {"token": offer["token"], "action": "YES"})
    payload("/api/process", {})
    confirmed = next(a for a in payload(f"/api/state?date={DAY}")[1]["appointments"] if a["patient"] == "TEST-A")
    assert confirmed["status"] == "CONFIRMED"
    assert payload("/api/attendance", {"id": confirmed["id"], "status": "COMPLETED"})[0] == 200
    assert next(a for a in payload(f"/api/state?date={DAY}")[1]["appointments"] if a["id"] == confirmed["id"])["status"] == "COMPLETED"


def test_main_workflow_rejects_multiweek_planning_without_writes(root_main):
    with root_main.flow.sessions() as session:
        before = session.scalar(select(func.count()).select_from(Appointment))
    for mode in ("rolling", "week", None):
        status, result = payload("/api/schedules/generate", {
            "start": str(DAY), "planningMode": mode, "searchSeconds": 20,
        })
        assert status == 400 and "one selected day" in result["error"]
    assert root_main.previews == {}
    with root_main.flow.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Appointment)) == before
        assert session.scalar(select(func.count()).select_from(FlowJob)) == 0


def test_main_workflow_does_not_expose_pull_forward_chain(root_main):
    for body in (None, {"previewToken": "obsolete", "requestId": "obsolete"}):
        assert payload("/api/appointments/1/replacement-chain", body)[0] == 404
    with root_main.flow.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Appointment)) == 1
        assert session.scalar(select(func.count()).select_from(FlowJob)) == 0


def test_suggestion_api_uses_selected_visit_scope(root_main, monkeypatch):
    import web_app
    from database.models import AppointmentStatus

    with root_main.flow.sessions.begin() as session:
        row = session.scalar(select(Appointment))
        row.status = AppointmentStatus.CANCELLED_PATIENT
        identifier = row.id
    scopes = []
    monkeypatch.setattr(web_app, "find_replacement_candidates",
                        lambda *_args, **kwargs: scopes.append(kwargs.get("whole_visit")) or [])
    path = f"/api/appointments/{identifier}/replacement-candidates"
    assert payload(path)[0] == 200
    assert payload(path + "?wholeVisit=false")[0] == 200
    assert scopes == [True, False]
    assert payload(path + "?wholeVisit=invalid")[0] == 400


def test_retained_schema_suggestions_do_not_require_main_waitlist_table(root_main):
    from database.models import AppointmentStatus
    from sqlalchemy import inspect

    with root_main.flow.sessions.begin() as session:
        assert not inspect(session.connection()).has_table("waitlist_entries")
        row = session.scalar(select(Appointment))
        row.status = AppointmentStatus.CANCELLED_PATIENT
        identifier = row.id
    status, result = payload(f"/api/appointments/{identifier}/replacement-candidates?wholeVisit=false")
    assert status == 200 and result["candidates"]
    with root_main.flow.sessions() as session:
        assert not inspect(session.connection()).has_table("waitlist_entries")


def test_existing_store_startup_has_no_seed_ddl_or_mutations(root_store):
    from sqlalchemy.engine import Engine

    statements = []

    def record(_connection, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        flow = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
        assert len(flow.state(DAY)["appointments"]) == 1
        with flow.sessions() as session:
            assert session.scalar(select(func.count(Patient.id))) == 8
        flow.engine.dispose()
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert statements == []


def test_paused_live_test_store_never_consumes_outbound_jobs(root_store):
    flow = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    flow.next_offer_date = lambda: DAY
    flow.publish(DAY)
    with flow.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
        job = session.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
        job.status = "QUEUED"
        before = job.id, job.status, job.attempts, job.payload
    flow.engine.dispose()
    calls = []
    paused = ExistingTestWorkflow("sqlite:///" + root_store.as_posix(), send=lambda *args: calls.append(args))
    assert paused.live and not paused.messaging_enabled
    assert paused.process_batch() == 0 and not paused.process_one() and paused.drain() == 0
    with paused.sessions() as session:
        job = session.get(FlowJob, before[0])
        assert (job.id, job.status, job.attempts, job.payload) == before
    assert paused.state(DAY)["messaging_paused"] and not paused.state(DAY)["allow_simulation"]
    with pytest.raises(ValueError, match="preview database"):
        paused.simulate("dummy", "YES")
    assert calls == []
    paused.engine.dispose()


def test_remote_sender_keeps_local_worker_idle_and_refreshes_new_source(root_store, monkeypatch):
    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    initial = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    with initial.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
    initial.engine.dispose()
    monkeypatch.setenv("MAIN_WORKFLOW_REMOTE_SENDER", "true")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456789")
    sent = []
    local = ExistingTestWorkflow("sqlite:///" + root_store.as_posix(), send=lambda *args: sent.append(args))
    remote = ExistingTestWorkflow("sqlite:///" + root_store.as_posix(), send=lambda *_args: "dummy")
    try:
        assert local.remote_worker and local.messaging_enabled
        assert local.publish(DAY) == 1
        assert local.process_one() is False and local.process_batch() == 0 and local.drain() == 0
        with local.sessions() as session:
            job = session.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
            assert job.status == "WAITING_FOR_CONTACT" and job.attempts == 0
        changed = deepcopy(reports)
        row = next(item for item in changed["Plan_Report"] if item["RegistrationID"] == "TEST-H")
        row["PatientName"] = "Updated fictional child"
        row["Modified_Time"] = "24-Oct-2026 04:50:00"
        apply_reports(remote, changed)
        assert next(p for p in local.scenario["patients"] if p["code"] == "TEST-H")["name"] != row["PatientName"]
        local.refresh_source()
        assert next(p for p in local.scenario["patients"] if p["code"] == "TEST-H")["name"] == row["PatientName"]
        assert sent == []
    finally:
        local.engine.dispose()
        remote.engine.dispose()


def test_remote_source_import_is_forwarded_to_the_existing_sender(root_store, monkeypatch):
    import flow_test.zoho_daily
    from flow_test.reset_live import BASE_URL

    initial = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    with initial.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
    initial.engine.dispose()
    monkeypatch.setenv("MAIN_WORKFLOW_REMOTE_SENDER", "true")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456789")
    flow = ExistingTestWorkflow("sqlite:///" + root_store.as_posix(), send=lambda *_args: "dummy")
    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    calls = []

    def remote_api(base, token, path, body):
        calls.append((base, token, path))
        assert body["source"] == flow.source_name
        apply_reports(flow, body["reports"])
        return {"patients": 8, "messages_sent": 0}

    monkeypatch.setattr(flow_test.zoho_daily, "test_api", remote_api)
    instance = SimpleNamespace(flow=flow, token="test-key", previews={"old": {}})
    output = []
    request = SimpleNamespace(read_json=lambda: {"source": flow.source_name, "reports": reports},
                              send_json=output.append)
    try:
        RootTestRuntime.zoho_dispatch(request, instance, "/api/zoho/import")
        assert calls == [(BASE_URL, "test-key", "import")]
        assert output == [{"patients": 8, "messages_sent": 0}]
        assert instance.previews == {}
    finally:
        flow.engine.dispose()


def test_main_startup_with_test_data_skips_legacy_initialization(root_main, monkeypatch):
    import web_app

    called = []

    class Server:
        def __init__(self, *_args):
            pass

        def serve_forever(self):
            called.append("served")

        def server_close(self):
            called.append("closed")

    def forbidden(*_args):
        pytest.fail("Main startup touched legacy initialization or sender")

    for name in ("init_db", "initialize_source_database", "init_admin_booking_tables", "start_help_reply_worker"):
        monkeypatch.setattr(web_app, name, forbidden)
    monkeypatch.setattr(web_app, "ThreadingHTTPServer", Server)
    monkeypatch.setattr(mount, "close", lambda: None)
    web_app.run()
    assert called == ["served", "closed"]


def test_missing_test_file_is_not_created(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(ValueError, match="does not exist"):
        ExistingTestWorkflow("sqlite:///" + missing.as_posix())
    assert not missing.exists()


def test_root_webhook_never_opens_legacy_main_storage(root_main, monkeypatch):
    import hashlib
    import hmac
    import web_app

    raw = json.dumps({"object": "whatsapp_business_account", "entry": []}).encode()
    secret = "dummy-root-webhook-secret"
    monkeypatch.setenv("FLOW_TEST_LIVE", "false")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "dummy-business")
    monkeypatch.setattr(web_app, "webhook_settings_from_environment", lambda: SimpleNamespace(app_secret=secret))

    def forbidden(*_args):
        pytest.fail("Workflow webhook touched the legacy main queue")

    monkeypatch.setattr(web_app, "ProductionSessionLocal", forbidden)
    monkeypatch.setattr(web_app, "record_button_clicks", forbidden)
    monkeypatch.setattr(web_app, "queue_help_replies", forbidden)
    handler = web_app.TherapySchedulerHandler.__new__(web_app.TherapySchedulerHandler)
    handler.read_raw_body = lambda: raw
    handler.headers = {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()}
    responses = []
    handler.send_json = responses.append
    handler.handle_whatsapp_webhook()
    assert responses == [{"ok": True}]


def test_paused_main_processes_received_receipts_without_touching_sends(root_store, monkeypatch):
    initial = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    with initial.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
        outgoing = initial._job(session, "retained-outbound", "TEXT", {"recipient": "919999999999", "text": "Retained"})
        outbound_id = outgoing.id
        initial._job(session, "received-status", "STATUS", {"id": "dummy-provider-id", "recipient_id": "919999999999", "status": "delivered"})
    initial.engine.dispose()
    instance = RootTestRuntime()
    monkeypatch.setattr(mount, "_runtime", instance)
    try:
        code, result = payload("/api/process", {})
        assert code == 200 and result == {"processed": 1, "outboundMessaging": "OFF"}
        with instance.flow.sessions() as session:
            outgoing = session.get(FlowJob, outbound_id)
            assert outgoing.status == "QUEUED" and outgoing.attempts == 0
    finally:
        instance.close()


def test_main_using_test_data_rejects_another_zoho_source(root_main):
    code, _result = payload("/api/zoho/import", {"source": "another-owner/another-app", "reports": {}})
    assert code == 409
    assert len(payload("/api/patients")[1]["patients"]) == 8


def test_new_paused_main_offers_are_not_visible_to_a_running_test_sender(root_store):
    initial = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    with initial.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
    initial.engine.dispose()
    paused = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    try:
        assert paused.publish(DAY) == 1
        with paused.sessions.begin() as session:
            offer = session.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
            assert offer.status == "WAITING_FOR_ENABLE" and offer.attempts == 0
            acknowledgement = paused._job(session, "new-paused-ack", "TEXT", {"recipient": "919999999999", "text": "Ack"})
            assert acknowledgement.status == "WAITING_FOR_ENABLE"
            # Both old and new senders claim only QUEUED jobs.
            assert not list(session.scalars(select(FlowJob).where(FlowJob.status == "QUEUED")))
        assert paused.drain() == 0
    finally:
        paused.engine.dispose()


def test_paused_offer_uses_updated_contact_and_stays_held_during_import(root_store, monkeypatch, workflow_clock):
    workflow_clock(DAY)
    initial = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    with initial.sessions.begin() as session:
        session.get(FlowSetting, "mode").value = "live"
    initial.engine.dispose()
    paused = ExistingTestWorkflow("sqlite:///" + root_store.as_posix())
    assert paused.publish(DAY) == 1
    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    row = next(row for row in reports["Plan_Report"] if row["RegistrationID"] == "TEST-H")
    row["Parent_No"] = "919999999901"
    row["Modified_Time"] = "24-Oct-2026 04:50:00"
    apply_reports(paused, reports)
    with paused.sessions() as session:
        job = session.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
        assert job.status == "WAITING_FOR_ENABLE" and job.attempts == 0
        assert json.loads(job.payload)["recipient"] == "919999999901"
    paused.engine.dispose()
    # No network sender: verify explicit later activation rechecks current binding.
    monkeypatch.setenv("MAIN_WORKFLOW_LIVE", "true")
    enabled = ExistingTestWorkflow("sqlite:///" + root_store.as_posix(), send=lambda *_args: "dummy-only")
    try:
        with enabled.sessions() as session:
            job = session.scalar(select(FlowJob).where(FlowJob.kind == "OFFER"))
            assert job.status == "QUEUED" and job.attempts == 0
            assert json.loads(job.payload)["recipient"] == "919999999901"
    finally:
        enabled.engine.dispose()


def test_patients_export_downloads_the_listed_patients_as_excel(root_main, monkeypatch):
    """Patients page "Export to Excel" (20 Nov 2026): exactly the filtered rows, no phone numbers, audited."""
    from io import BytesIO

    from openpyxl import load_workbook

    import web_app

    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    patients = payload("/api/patients")[1]["patients"]
    chosen = [item for item in patients if item["code"] in {"TEST-A", "TEST-H"}]
    status, content = request("/api/patients/export", {"ids": [item["id"] for item in chosen], "label": "active"}, token=KEY)
    assert status == 200 and content[:2] == b"PK"  # An .xlsx file, sent straight back (nothing stored).
    sheet = load_workbook(BytesIO(content)).active
    header, *rows = list(sheet.iter_rows(values_only=True))
    assert header[:4] == ("Patient ID", "Name", "Centre", "Status")
    assert not any("phone" in str(title).lower() for title in header)
    assert sorted(row[0] for row in rows) == ["TEST-A", "TEST-H"]
    assert all(row[4] for row in rows)  # Each child's therapies with their doctor.
    with root_main.flow.sessions() as session:
        audit = session.scalars(select(AuditLog).where(AuditLog.action == "patients_export")).one()
    assert json.loads(audit.new_value) == {"rows": 2, "label": "active"}
    assert request("/api/patients/export", {"ids": [], "label": "active"}, token=KEY)[0] == 400
    assert request("/api/patients/export", {"ids": ["1"], "label": "x"}, token=KEY)[0] == 400
    assert request("/api/patients/export", {"ids": [chosen[0]["id"]]}, token="wrong")[0] == 401


def test_schedule_export_downloads_the_day_shown_as_excel(root_main, monkeypatch):
    """Schedule tab "Export to Excel" (16 Dec 2026): the selected day as the calendar shows it, audited."""
    from io import BytesIO

    from openpyxl import load_workbook

    import web_app

    monkeypatch.setattr(web_app, "ProductionSessionLocal", lambda: pytest.fail("Main storage was opened"))
    shown = [item for item in payload(f"/api/schedule?start={DAY}&days=1")[1]["appointments"]
             if item["date"] == str(DAY)]
    assert shown
    status, content = request("/api/schedule/export", {"date": str(DAY)}, token=KEY)
    assert status == 200 and content[:2] == b"PK"
    book = load_workbook(BytesIO(content))
    assert book.sheetnames == ["Schedule", "Calendar grid"]
    sheet = book["Schedule"]
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0][0] == f"Schedule for {DAY:%A %d %B %Y}"
    assert rows[3][:6] == ("Start", "End", "Therapist", "Department", "Child", "Patient ID")
    listed = [row for row in rows[4:] if row[0]]
    assert len(listed) == len(shown)
    assert sorted(row[5] for row in listed) == sorted(item["patientCode"] for item in shown)
    assert not any("phone" in str(title).lower() for title in rows[3])
    grid = list(book["Calendar grid"].iter_rows(values_only=True))
    assert grid[0][0] == "Time" and len(grid) > 2
    assert all(any(item["patientCode"] in str(cell) for row in grid for cell in row) for item in shown
               if item["status"] not in {"NEEDS_RESCHEDULING", "CANCELLED_PATIENT", "CANCELLED_OTHER"})
    with root_main.flow.sessions() as session:
        audit = session.scalars(select(AuditLog).where(AuditLog.action == "schedule_export")).one()
    assert audit.entity == f"date:{DAY}" and json.loads(audit.new_value) == {"rows": len(shown)}
    assert request("/api/schedule/export", {"date": "2026-10-25"}, token=KEY)[0] == 404  # Sunday: nothing booked
    assert request("/api/schedule/export", {"date": "not-a-date"}, token=KEY)[0] == 400
    assert request("/api/schedule/export", {"date": str(DAY)}, token="wrong")[0] == 401


def test_patient_search_ignores_extra_spaces_in_zoho_names(root_main):
    """16 Dec 2026: Zoho stores "MUHAMMED AL  AMEEN K" (two spaces); typing one space must still find it."""
    with root_main.flow.sessions.begin() as session:
        child = session.scalars(select(Patient).where(Patient.patient_code == "TEST-A")).one()
        child.name = "MUHAMMED AL  AMEEN K"
    for typed in ("MUHAMMED AL AMEEN", "muhammed  al   ameen k", "AL AMEEN K"):
        found = payload(f"/api/patients?q={quote(typed)}")[1]["patients"]
        assert [item["code"] for item in found] == ["TEST-A"], typed
    assert payload(f"/api/patients?q={quote('AL AMEEN Z')}")[1]["patients"] == []


def test_schedule_export_file_name():
    from services.schedule_export import schedule_filename

    assert schedule_filename(date(2026, 12, 16)) == "schedule_2026-12-16_Wed.xlsx"


def test_patients_export_file_name_is_safe():
    from services.patient_export import export_filename

    assert export_filename("active", date(2026, 11, 20)) == "patients_active_2026-11-20.xlsx"
    assert export_filename('all-filtered"/../x', date(2026, 11, 20)) == "patients_all-filtered-x_2026-11-20.xlsx"
    assert export_filename("", date(2026, 11, 20)) == "patients_list_2026-11-20.xlsx"


def test_fixed_schedule_routes_use_the_workflow_store_and_never_make_visits(root_main):
    from datetime import timedelta
    from services.fixed_schedule import next_monday, today_ist

    status, view = payload("/api/fixed-schedule")
    assert status == 200 and view["startDate"] == next_monday(today_ist()).isoformat()
    assert payload("/api/fixed-schedule", token="wrong")[0] == 401
    doctor, child = view["therapists"][0], view["patients"][0]
    change = {"action": "add", "locationId": view["locationId"], "startDate": view["startDate"], "weekday": 0,
              "slot": doctor["sessions"][0], "therapistId": doctor["id"], "patientId": child["id"]}
    with root_main.flow.sessions() as session:
        visits = session.scalar(select(func.count(Appointment.id)))
    assert payload("/api/fixed-schedule/check", change)[0] == 200
    assert payload("/api/fixed-schedule")[1]["entries"] == []
    assert payload("/api/fixed-schedule/change", change, token="wrong")[0] == 401
    assert payload("/api/fixed-schedule/change", change)[0] == 200
    status, repeated = payload("/api/fixed-schedule/change", change)
    assert status == 409 and "already" in repeated["error"]
    past = {**change, "startDate": (today_ist() - timedelta(days=1)).isoformat()}
    assert payload("/api/fixed-schedule/check", past)[0] == 400
    assert [e["patientId"] for e in payload("/api/fixed-schedule")[1]["entries"]] == [child["id"]]
    with root_main.flow.sessions() as session:
        assert session.scalar(select(func.count(Appointment.id))) == visits
    status, script = request("/fixed_schedule.js")
    assert status == 200 and b"fixedSchedule" in script


def test_fixed_removal_requires_current_review_across_requests(root_main):
    view = payload("/api/fixed-schedule")[1]
    doctor = view["therapists"][0]
    base = {"locationId": view["locationId"], "startDate": view["startDate"]}
    add = dict(base, action="add", weekday=0, therapistId=doctor["id"], patientId=view["patients"][0]["id"])
    save = "/api/fixed-schedule/change"
    check = "/api/fixed-schedule/check"
    first = payload(save, dict(add, slot=doctor["sessions"][0]))[1]["entryId"]
    remove = dict(base, action="remove", entryId=first)
    review = payload(check, remove)[1]
    assert payload(save, remove)[0] == 409
    assert payload(save, dict(add, slot=doctor["sessions"][1]))[0] == 200
    assert payload(save, dict(remove, removalVersion=review["removalVersion"]))[0] == 409
    assert len(payload("/api/fixed-schedule")[1]["entries"]) == 2
    current = payload(check, remove)[1]
    confirm = dict(remove, removeScope="day", reviewedIds=[i["id"] for i in current["daySessions"]],
                   removalVersion=current["removalVersion"])
    assert payload(save, confirm)[0] == 200
    assert not payload("/api/fixed-schedule")[1]["entries"]
    version = payload("/api/fixed-schedule")[1]["undo"]["id"]
    undo = dict(base, action="undo", versionId=version)
    status, preview = payload(check, undo)
    assert status == 200 and len(preview["restored"]) == 2
    assert not payload("/api/fixed-schedule")[1]["entries"]
    assert payload(save, undo)[0] == 200
    assert len(payload("/api/fixed-schedule")[1]["entries"]) == 2
    assert payload(save, undo)[0] == 409


def test_fixed_schedule_suggestions_use_the_workflow_store_and_save_once(root_main, monkeypatch):
    from services import move_ai

    monkeypatch.setattr(move_ai, "enabled", lambda *_: False)
    monkeypatch.delenv("MOVE_AI_API_KEY", raising=False)
    view = payload("/api/fixed-schedule")[1]
    base = {"locationId": view["locationId"], "startDate": view["startDate"]}
    found = None
    for child in view["patients"]:
        for doctor in view["therapists"]:
            status, saved = payload("/api/fixed-schedule/change", {
                **base, "action": "add", "weekday": 0, "slot": doctor["sessions"][0], "therapistId": doctor["id"],
                "patientId": child["id"]})
            if status == 200:
                found = payload("/api/fixed-schedule/suggestions", {**base, "entryId": saved["entryId"]})[1]
                if any(need["slots"] for need in found["needs"]):
                    break
                found = None
        if found:
            break
    slot = next(need["slots"][0] for need in found["needs"] if need["slots"])
    body = {**base, "entryId": saved["entryId"], "moves": [],
            "adds": [{key: slot[key] for key in ("departmentId", "therapistId", "weekday", "slot")}]}
    assert payload("/api/fixed-schedule/accept", body, token="wrong")[0] == 401
    assert payload("/api/fixed-schedule/together", {**base, "entryId": saved["entryId"]})[0] == 200
    assert payload("/api/fixed-schedule/accept", body)[0] == 200
    assert payload("/api/fixed-schedule/accept", body)[0] == 409
    assert payload("/api/fixed-schedule/suggestions", {**base, "entryId": 99999})[0] == 409


def test_holiday_requires_confirmation_before_cancelling_saved_sessions(root_main, monkeypatch):
    from datetime import timedelta
    from services import holidays
    from database.models import AppointmentStatus

    monkeypatch.setattr(holidays, "today_ist", lambda: DAY - timedelta(days=1))
    body = {"date": DAY.isoformat(), "name": "Closure", "locationId": None}
    status, preview = payload("/api/holidays", body)
    assert status == 200 and preview["confirmationRequired"] and preview["sessions"] > 0
    assert payload("/api/holidays")[1]["holidays"] == []
    assert payload("/api/holidays", dict(body, confirmCancellation="stale"))[0] == 400
    assert payload("/api/holidays")[1]["holidays"] == []
    status, saved = payload("/api/holidays", dict(body, confirmCancellation=preview["key"]))
    assert status == 200 and saved["holidays"][0]["visits"] == 0
    with root_main.flow.sessions() as session:
        assert session.scalar(select(func.count(Appointment.id)).where(
            Appointment.date == DAY, Appointment.status == AppointmentStatus.CANCELLED_OTHER
        )) == preview["sessions"]


def test_holiday_routes_use_the_workflow_store_and_show_on_the_calendar(root_main):
    from datetime import timedelta
    from services.holidays import today_ist

    day = today_ist() + timedelta(days=3)
    day += timedelta(days=day.weekday() == 6)
    body = {"date": day.isoformat(), "name": "Holiday", "locationId": None}
    assert payload("/api/holidays", body, token="wrong")[0] == 401
    status, saved = payload("/api/holidays", body)
    assert status == 200 and saved["holidays"][0]["centre"] == "All centres"
    assert payload("/api/holidays", body)[0] == 400
    calendar = payload(f"/api/schedule?start={day}&days=1")[1]
    assert calendar["holidays"] == [{"date": day.isoformat(), "locationId": None, "name": "Holiday"}]
    assert payload("/api/holidays/remove", {"id": saved["holidays"][0]["id"]})[1]["holidays"] == []


def test_fixed_schedule_switch_route_is_protected_and_shown(root_main):
    view = payload("/api/fixed-schedule")[1]
    centre = {"locationId": view["locationId"], "on": True}
    assert not view["inUse"] and len(view["nextDays"]) == 6
    assert payload("/api/fixed-schedule/switch", centre, token="wrong")[0] == 401
    status, refused = payload("/api/fixed-schedule/switch", centre)
    assert status == 409 and "no slots" in refused["error"]
    doctor, child = view["therapists"][0], view["patients"][0]
    for day in range(6):
        assert payload("/api/fixed-schedule/change", {
            "action": "add", "locationId": view["locationId"], "startDate": view["startDate"], "weekday": day,
            "slot": doctor["sessions"][0], "therapistId": doctor["id"], "patientId": child["id"]})[0] == 200
    assert payload("/api/fixed-schedule/switch", centre) == (200, {"on": True})
    assert payload("/api/fixed-schedule")[1]["inUse"]
    assert payload("/api/fixed-schedule/switch", {**centre, "on": False})[0] == 200
    assert not payload("/api/fixed-schedule")[1]["inUse"]
