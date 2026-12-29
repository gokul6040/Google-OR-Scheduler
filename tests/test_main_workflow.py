"""Opt-in main operations use existing records, never test storage or test seeds."""

from copy import deepcopy
from datetime import date
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from database.db import Base
from database.models import Appointment, AuditLog, Department, Location, Patient, Therapist, TreatmentRequirement
from flow_test.models import FlowJob, FlowOffer
from flow_test.zoho_import import apply_reports
from main_workflow import mount
from main_workflow.config import WorkflowConfig
from main_workflow.provider import ZohoProvider
from main_workflow.service import MainWorkflow
from main_workflow.storage import prepare_storage
from tests.test_flow_test_mount import request


DAY = date(2026, 10, 23)
KEY = "dummy-main-admin-key-at-least-32-characters"


@pytest.fixture
def main_operations(tmp_path, monkeypatch):
    # These tests verify production routing/state, not five minutes of search.
    # Budget allocation itself is exercised without a test cap in test_centre_planning.
    from scheduling import cp_sat_scheduler as planner
    solve = planner.cp_model.CpSolver.Solve
    def bounded_search(solver, model):
        solver.parameters.max_time_in_seconds = min(1.0, solver.parameters.max_time_in_seconds)
        return solve(solver, model)
    monkeypatch.setattr(planner.cp_model.CpSolver, "Solve", bounded_search)
    engine = create_engine(f"sqlite:///{(tmp_path / 'normal.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine).begin() as session:
        session.add(Patient(patient_code="EXISTING", name="Existing local record", active=True))
    config = WorkflowConfig(KEY, "clinic-operator", "fictional-clinic", "eic-pilot", "Plan_Report",
                            "All_Consultants", "Scheduler", "Scheduler_Report")
    before = set(inspect(engine).get_table_names())
    migration = prepare_storage(engine, config.source_name)
    # Five queue tables, plus export tracking, shared previews and offer links (performance pass).
    assert len(migration["tablesAdded"]) == 8
    assert set(inspect(engine).get_table_names()) == before | set(migration["tablesAdded"])
    calls = []
    flow = MainWorkflow(engine, config, send=lambda kind, payload: calls.append((kind, deepcopy(payload))) or f"dummy-{len(calls)}")
    flow.next_offer_date = lambda: DAY
    instance = SimpleNamespace(flow=flow, config=config, token=KEY, provider=ZohoProvider(config), previews={},
                               zoho_dispatch=mount.MainRuntime.zoho_dispatch, calendar_push=mount.MainRuntime.calendar_push)
    monkeypatch.setenv("MAIN_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("FLOW_TEST_LIVE", "false")
    monkeypatch.setenv("MAIN_WORKFLOW_ADMIN_TOKEN", KEY)
    monkeypatch.setattr(mount, "runtime", lambda: instance)
    reports = json.loads((Path(__file__).parent / "fixtures/zoho_test_reports.json").read_text())
    yield instance, reports, calls
    if hasattr(instance, "planning_runner"):
        instance.planning_runner.thread.join(timeout=10)
        assert not instance.planning_runner.thread.is_alive()
    engine.dispose()


def import_source(instance, reports):
    return request("/workflow/api/zoho/import", {"source": instance.config.source_name,
                   "sourceTimezones": {"Added_Time": "Asia/Kolkata", "Modified_Time": "Asia/Kolkata"},
                   "syncWindow": {"from": None, "to": "2026-10-24T00:00:00Z"}, "reports": reports}, token=KEY)


def generated_preview(instance, code, raw):
    assert code == 202, raw
    ident = json.loads(raw)["jobId"]
    instance.planning_runner.thread.join(timeout=10)
    code, raw = request(f"/workflow/api/schedules/jobs/{ident}", token=KEY)
    result = json.loads(raw)
    assert code == 200 and result["status"] == "DONE", raw
    return result["preview"]


def test_main_workflow_is_off_by_default_and_does_not_open_a_database(monkeypatch):
    monkeypatch.delenv("MAIN_WORKFLOW_ENABLED", raising=False)
    monkeypatch.setattr(mount, "runtime", lambda: pytest.fail("Disabled workflow opened a runtime"))
    assert json.loads(request("/api/workflow/status")[1]) == {"enabled": False, "path": None}
    assert request("/workflow")[0] == 404
    assert request("/workflow/api/zoho/import", {"reports": {}})[0] == 404


def test_explicit_migration_is_idempotent_and_main_startup_never_seeds(main_operations):
    instance, _reports, calls = main_operations
    assert prepare_storage(instance.flow.engine, instance.config.source_name)["tablesAdded"] == []
    with instance.flow.sessions() as session:
        assert list(session.scalars(select(Patient.patient_code))) == ["EXISTING"]
        assert not list(session.scalars(select(Therapist)))
        assert not list(session.scalars(select(Appointment)))
    assert calls == []


def test_main_import_keeps_a_returning_patients_courses_separate(main_operations):
    from database.models import AppointmentStatus
    from services.parent_response_service import weekly_progress

    instance, reports, calls = main_operations
    assert import_source(instance, reports)[0] == 200
    with instance.flow.sessions.begin() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "TEST-B"))
        old = session.scalar(select(TreatmentRequirement).where(
            TreatmentRequirement.patient_id == patient.id, TreatmentRequirement.active.is_(True)))
        old_id, patient_id, old_start = old.id, patient.id, old.plan_start_date
        session.add(Appointment(patient_id=patient.id, treatment_requirement_id=old.id,
                                therapist_id=old.assigned_therapist_id, department_id=old.department_id,
                                location_id=old.location_id, date=DAY, slot_index=0,
                                status=AppointmentStatus.COMPLETED))
    new = deepcopy(next(r for r in reports["Plan_Report"] if r["RegistrationID"] == "TEST-B"))
    new.update(ID="900003", Added_Time="24-Oct-2026 11:30:00", Modified_Time="24-Oct-2026 11:30:00")
    instance.flow.next_offer_date = lambda: date(2026, 10, 24)
    status, raw = request("/workflow/api/zoho/import", {
        "source": instance.config.source_name, "reports": {"Plan_Report": [new], "All_Consultants": []},
        "sourceTimezones": {"Added_Time": "Asia/Kolkata", "Modified_Time": "Asia/Kolkata"},
        "syncWindow": {"from": "2026-10-24T00:00:00Z", "to": "2026-10-25T00:00:00Z"},
    }, token=KEY)
    assert status == 200, raw
    assert json.loads(raw)["messages_sent"] == 0
    with instance.flow.sessions() as session:
        old = session.get(TreatmentRequirement, old_id)
        assert not old.active and old.plan_start_date == old_start
        current = session.scalar(select(TreatmentRequirement).where(
            TreatmentRequirement.patient_id == patient_id, TreatmentRequirement.active.is_(True)))
        assert current.source_plan_id == "900003" and current.id != old_id
        progress = next(p for p in weekly_progress(session, DAY) if p.requirement_id == current.id)
        assert progress.completed == 0 and progress.remaining == current.sessions_per_week
        assert session.scalar(select(Appointment).where(
            Appointment.treatment_requirement_id == old_id)).status == AppointmentStatus.COMPLETED
    assert calls == []


def test_main_auth_and_reset_simulation_boundaries(main_operations):
    instance, _reports, calls = main_operations
    assert request("/workflow/api/state", token="wrong")[0] == 401
    for path in ("reset", "simulate", "generate"):
        assert request("/workflow/api/" + path, {}, token=KEY)[0] == 404
    assert request("/workflow/.env", token=KEY)[0] == 404
    with pytest.raises(ValueError, match="reset"):
        instance.flow.reset_test_data("RESET flow_test")
    assert calls == []


def test_real_main_opens_directly_when_access_screen_is_disabled(main_operations, monkeypatch):
    _instance, _reports, calls = main_operations
    monkeypatch.setenv("MAIN_WORKFLOW_DATA_SOURCE", "main")
    monkeypatch.setenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", "false")

    assert request("/api/patients", token="")[0] == 200
    assert request("/api/patients", token=KEY)[0] == 200
    assert b'"requiresAccessKey": false' in request("/main-workflow-config.js")[1]
    assert request("/workflow", token="")[0] == 302
    assert request("/workflow/api/patients", token="")[0] == 401
    assert calls == []


@pytest.mark.parametrize("action", ["YES", "NO"])
def test_main_import_review_save_template_reply_and_attendance_or_replacement(main_operations, monkeypatch, action):
    import web_app
    from flow_test.service import format_offer_message
    from flow_test.zoho_export import export_preview, finalise_unanswered, prepare_export

    instance, reports, calls = main_operations
    status, raw = import_source(instance, reports)
    assert status == 200, raw
    assert json.loads(raw)["patients"] == 8
    assert "EXISTING" in {patient["code"] for patient in instance.flow.scenario["patients"]}
    with instance.flow.sessions() as session:
        assert session.scalar(select(Patient).where(Patient.patient_code == "EXISTING")).active
        assert not list(session.scalars(select(Appointment)))
    assert calls == []
    code, raw = request("/workflow/api/schedules/generate", {"start": DAY.isoformat(), "patients": ["TEST-H"]}, token=KEY)
    preview = generated_preview(instance, code, raw)
    code, raw = request(f"/workflow/api/schedules/{preview['previewId']}/save", {}, token=KEY)
    assert code == 200, raw
    assert json.loads(raw)["offers"] == 1
    instance.flow.drain()
    assert len(calls) == 1
    assert calls[0][1]["button_prefix"] == "mw"
    assert "TEST ONLY" not in format_offer_message(calls[0][1]["fields"])
    assert "FICTIONAL TEST" not in calls[0][1]["fields"]["centre"]
    assert instance.flow.state(DAY)["offers"][0]["send_status"] == "SIMULATED"
    assert export_preview(instance.flow, DAY)["wouldAssumeAcceptedVisits"] == 0
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == 0
    assert instance.flow.state(DAY)["appointments"][0]["status"] == "PENDING_CONFIRMATION"
    with instance.flow.sessions() as session:
        offer = session.scalar(select(FlowOffer))
        message = {"id": "fictional-template-reply", "from": offer.recipient, "type": "button",
                   "timestamp": str(int(time.time())),
                   "button": {"text": action.title(), "payload": f"mw:{offer.token}:{action}"}}
    original = instance.flow.state(DAY)["appointments"][0]
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "fictional-main-sender"}, "messages": [message],
    }}]}]}).encode()
    secret = "fictional-main-webhook-secret"
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "fictional-main-sender")
    monkeypatch.setattr(web_app, "webhook_settings_from_environment", lambda: SimpleNamespace(app_secret=secret))
    handler = web_app.TherapySchedulerHandler.__new__(web_app.TherapySchedulerHandler)
    handler.read_raw_body = lambda: raw
    handler.headers = {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()}
    replies = []
    handler.send_json = replies.append
    with monkeypatch.context() as live_callback:
        live_callback.setattr(instance.flow, "live", True)
        handler.handle_whatsapp_webhook()
        handler.handle_whatsapp_webhook()
    assert replies == [{"ok": True}, {"ok": True}]
    assert instance.flow.process_events() == 1

    if action == "NO":
        # The visit is released for staff to fill from the ranked list; nothing fills itself.
        assert not instance.flow.process_repairs()
        state = instance.flow.state(DAY)
        released = next(item for item in state["appointments"] if item["id"] == original["id"])
        assert released["status"] == "NEEDS_RESCHEDULING"
        assert not any(item["status"] == "PROPOSED" for item in state["appointments"])
        assert len(state["offers"]) == len(calls) == 1
        return

    instance.flow.drain()
    appointment = instance.flow.state(DAY)["appointments"][0]
    assert appointment["status"] == "CONFIRMED"
    assert "TEST ONLY" not in calls[-1][1]["text"]
    assert request("/workflow/api/attendance", {"id": appointment["id"], "status": "COMPLETED"}, token=KEY)[0] == 200
    batch = prepare_export(instance.flow, DAY)
    assert batch["target"] == instance.config.export_target
    assert batch["changes"][0]["fields"]["Scheduler_Key"].startswith("main-")
    assert batch["changes"][0]["fields"]["Status"] == "COMPLETED"
    with instance.flow.sessions() as session:
        assert {audit.user for audit in session.scalars(select(AuditLog).where(AuditLog.action.like("flow_%")))} == {"clinic-operator"}


def test_main_rejects_an_import_for_the_test_source(main_operations):
    instance, reports, calls = main_operations
    code, _ = request("/workflow/api/zoho/import", {"source": "nidhin.kumar_turnb/test-gokul", "reports": reports}, token=KEY)
    assert code == 409
    with instance.flow.sessions() as session:
        assert list(session.scalars(select(Patient.patient_code))) == ["EXISTING"]
    assert calls == []


def test_main_requires_explicit_configuration_and_never_uses_test_credentials(monkeypatch):
    for key in ("ADMIN_TOKEN", "ADMIN_ID", "ZOHO_OWNER", "ZOHO_APP", "ZOHO_PLAN_REPORT",
                "ZOHO_CONSULTANT_REPORT", "ZOHO_SCHEDULE_FORM", "ZOHO_SCHEDULE_REPORT", "SOURCE_TIMEZONE"):
        monkeypatch.delenv("MAIN_WORKFLOW_" + key, raising=False)
    monkeypatch.setenv("FLOW_TEST_ADMIN_TOKEN", KEY)
    with pytest.raises(ValueError, match="separate main-workflow"):
        WorkflowConfig.from_environment()


def test_main_daily_planning_uses_normal_solver_settings(main_operations, monkeypatch):
    from config import SOLVER_SETTINGS

    instance, reports, _calls = main_operations
    assert import_source(instance, reports)[0] == 200
    seen = []
    if hasattr(instance, "planning_runner"):
        instance.planning_runner.thread.join(timeout=10)
    original = instance.flow._solve_daily_inputs

    def capture(session, target, problem, fingerprint, settings):
        seen.append(settings)
        return original(session, target, problem, fingerprint, settings)

    monkeypatch.setattr(instance.flow, "_solve_daily_inputs", capture)
    result, _pinned = instance.flow.preview_daily(DAY, ["TEST-H"])
    assert seen == [SOLVER_SETTINGS]
    assert result.status in {"FEASIBLE", "OPTIMAL"} and not any(result.validation.values())


def test_explicitly_keyed_admin_shell_remains_available(main_operations, monkeypatch):
    monkeypatch.setenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", "true")
    code, html = request("/workflow")
    assert code == 200 and b"/workflow/workspace.js" in html
    assert b"/test/workspace.js" not in html
    assert b"mainWorkflowAdminToken" in request("/workflow/workspace.js")[1]


def test_normal_app_defaults_to_no_access_screen(main_operations, monkeypatch):
    monkeypatch.delenv("MAIN_WORKFLOW_REQUIRE_ACCESS_KEY", raising=False)
    assert request("/api/patients", token="")[0] == 200
    assert b'"requiresAccessKey": false' in request("/main-workflow-config.js")[1]
    assert request("/workflow", token="")[0] == 302


def test_main_import_blocks_duplicate_existing_consultant_identity_atomically(main_operations):
    instance, reports, _calls = main_operations
    with instance.flow.sessions.begin() as session:
        department = Department(name="Psychology Therapy Session")
        location = Location(name="Malaparamba EIC", capacity=1)
        session.add_all([department, location])
        session.flush()
        session.add(Therapist(therapist_code="LEGACY-DOCTOR", name="TEST CONSULTANT P",
                              department_id=department.id, location_id=location.id, active=True))
    code, raw = import_source(instance, reports)
    assert code == 409 and b"identity mapping" in raw
    with instance.flow.sessions() as session:
        assert list(session.scalars(select(Therapist.therapist_code))) == ["LEGACY-DOCTOR"]
        assert list(session.scalars(select(Patient.patient_code))) == ["EXISTING"]


def test_main_missing_contact_is_held_without_blocking_calendar_save(main_operations):
    instance, reports, calls = main_operations
    assert import_source(instance, reports)[0] == 200
    with instance.flow.sessions.begin() as session:
        patient = session.scalar(select(Patient).where(Patient.patient_code == "EXISTING"))
        doctor = session.scalar(select(Therapist))
        session.add(TreatmentRequirement(patient_id=patient.id, department_id=doctor.department_id,
                    location_id=doctor.location_id, assigned_therapist_id=doctor.id, sessions_per_week=1,
                    sequence_order=0, active=True))
    code, raw = request("/workflow/api/schedules/generate", {"start": DAY.isoformat(), "patients": ["EXISTING"]}, token=KEY)
    preview = generated_preview(instance, code, raw)
    assert preview["appointments"]
    code, raw = request(f"/workflow/api/schedules/{preview['previewId']}/save", {}, token=KEY)
    assert code == 200, raw
    assert instance.flow.state(DAY)["appointments"]
    assert not instance.flow.state(DAY)["offers"]
    assert any("corrected contact" in item["reason"] for item in instance.flow.state(DAY)["inbox"])
    assert calls == []


def test_main_webhook_uses_its_own_button_namespace(main_operations, monkeypatch):
    instance, reports, _calls = main_operations
    assert import_source(instance, reports)[0] == 200
    flow = instance.flow
    flow.generate(DAY, ["TEST-H"])
    flow.publish(DAY)
    flow.drain()
    offer = flow.state(DAY)["offers"][0]
    flow.live = True  # Routing only: the injected sender never calls Meta.
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "dummy-business")

    def event(prefix):
        return {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "dummy-business"},
            "messages": [{"id": f"{prefix}-callback", "from": flow.recipients["TEST-H"],
                          "timestamp": str(int(time.time())),
                          "button": {"payload": f"{prefix}:{offer['token']}:YES"}}]}}]}]}

    rest = mount.route_webhook(event("ft"))
    assert len(rest["entry"][0]["changes"][0]["value"]["messages"]) == 1
    assert flow.state(DAY)["appointments"][0]["status"] == "PENDING_CONFIRMATION"
    rest = mount.route_webhook(event("mw"))
    assert not rest["entry"][0]["changes"][0]["value"]["messages"]
    flow.process_one()
    assert flow.state(DAY)["appointments"][0]["status"] == "CONFIRMED"


def test_main_oauth_token_does_not_replace_legacy_or_test_tokens(tmp_path, monkeypatch):
    from flow_test.zoho_authorize import save_test_refresh_token

    path = tmp_path / "main.env"
    path.write_text("ZOHO_CREATOR_REFRESH_TOKEN=legacy-dummy\nFLOW_TEST_ZOHO_REFRESH_TOKEN=test-dummy\n")
    monkeypatch.setenv("MAIN_WORKFLOW_ZOHO_REFRESH_TOKEN", "old-main-dummy")
    save_test_refresh_token(path, "new-main-dummy", key="MAIN_WORKFLOW_ZOHO_REFRESH_TOKEN")
    assert path.read_text() == ("ZOHO_CREATOR_REFRESH_TOKEN=legacy-dummy\nFLOW_TEST_ZOHO_REFRESH_TOKEN=test-dummy\n"
                                "MAIN_WORKFLOW_ZOHO_REFRESH_TOKEN=new-main-dummy\n")


def test_push_switch_confirms_unsent_visits_only_when_enabled(main_operations, monkeypatch):
    from flow_test.zoho_export import export_preview, finalise_unanswered

    instance, reports, calls = main_operations
    assert import_source(instance, reports)[0] == 200
    code, raw = request("/workflow/api/schedules/generate", {"start": DAY.isoformat(), "patients": ["TEST-H"]}, token=KEY)
    preview = generated_preview(instance, code, raw)
    assert request(f"/workflow/api/schedules/{preview['previewId']}/save", {}, token=KEY)[0] == 200
    # Messaging is off: the offer is queued but never sent.
    assert calls == []
    pending = [a["id"] for a in instance.flow.state(DAY)["appointments"]]
    assert pending

    monkeypatch.delenv("MAIN_WORKFLOW_PUSH_UNSENT_AS_SCHEDULED", raising=False)
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == 0

    monkeypatch.setenv("MAIN_WORKFLOW_PUSH_UNSENT_AS_SCHEDULED", "true")
    assert export_preview(instance.flow, DAY)["wouldAssumeAcceptedVisits"] == len(pending)
    assert {a["status"] for a in instance.flow.state(DAY)["appointments"]} == {"PENDING_CONFIRMATION"}
    with monkeypatch.context() as live:
        live.setattr(instance.flow, "live", True)
        with instance.flow.sessions.begin() as session:
            assert finalise_unanswered(instance.flow, session, DAY, dry_run=True) == 0
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == len(pending)
    assert {a["status"] for a in instance.flow.state(DAY)["appointments"]} == {"CONFIRMED"}
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == 0
    assert calls == []


def test_push_switch_confirms_a_day_that_has_no_offers_at_all(main_operations, monkeypatch):
    """A staff timetable saved by hand has pending visits but no WhatsApp offers."""
    from database.models import Appointment
    from flow_test.models import FlowJob, FlowOffer, FlowOfferAppointment
    from flow_test.zoho_export import finalise_unanswered

    instance, reports, calls = main_operations
    assert import_source(instance, reports)[0] == 200
    code, raw = request("/workflow/api/schedules/generate", {"start": DAY.isoformat(), "patients": ["TEST-H"]}, token=KEY)
    preview = generated_preview(instance, code, raw)
    assert request(f"/workflow/api/schedules/{preview['previewId']}/save", {}, token=KEY)[0] == 200
    with instance.flow.sessions.begin() as session:
        session.query(FlowOfferAppointment).delete()
        session.query(FlowJob).filter(FlowJob.kind != "PLANNING").delete()
        session.query(FlowOffer).delete()
        pending = [a.id for a in session.query(Appointment).filter(Appointment.date == DAY)]
    assert pending
    monkeypatch.delenv("MAIN_WORKFLOW_PUSH_UNSENT_AS_SCHEDULED", raising=False)
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == 0
    monkeypatch.setenv("MAIN_WORKFLOW_PUSH_UNSENT_AS_SCHEDULED", "true")
    with monkeypatch.context() as live:
        live.setattr(instance.flow, "live", True)
        with instance.flow.sessions.begin() as session:
            assert finalise_unanswered(instance.flow, session, DAY, dry_run=True) == 0
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == len(pending)
    assert {a["status"] for a in instance.flow.state(DAY)["appointments"]} == {"CONFIRMED"}
    assert calls == []


def test_push_switch_waits_for_parents_who_were_actually_messaged(main_operations, monkeypatch):
    from flow_test.zoho_export import finalise_unanswered

    instance, reports, calls = main_operations
    assert import_source(instance, reports)[0] == 200
    code, raw = request("/workflow/api/schedules/generate", {"start": DAY.isoformat(), "patients": ["TEST-H"]}, token=KEY)
    preview = generated_preview(instance, code, raw)
    assert request(f"/workflow/api/schedules/{preview['previewId']}/save", {}, token=KEY)[0] == 200
    instance.flow.drain()
    assert len(calls) == 1
    monkeypatch.setenv("MAIN_WORKFLOW_PUSH_UNSENT_AS_SCHEDULED", "true")
    with instance.flow.sessions.begin() as session:
        assert finalise_unanswered(instance.flow, session, DAY) == 0
    assert {a["status"] for a in instance.flow.state(DAY)["appointments"]} == {"PENDING_CONFIRMATION"}


def test_clear_rescheduling_requires_auth_and_current_list(main_operations):
    _, _, calls = main_operations
    path = "/workflow/api/operations/rescheduling/clear"
    code, data = request("/workflow/api/operations", token=KEY)
    assert code == 200
    body = {"version": json.loads(data)["reschedulingVersion"]}
    assert request(path, body, token="wrong")[0] == 401
    assert request(path, {"version": "stale"}, token=KEY)[0] == 409
    code, response = request(path, body, token=KEY)
    assert code == 200 and json.loads(response) == {"cleared": 0}
    assert calls == []
