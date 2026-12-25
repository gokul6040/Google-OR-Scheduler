"""The bilingual WhatsApp template: Yes, No and Help, and saved Malayalam therapy names. Nothing is sent."""

from datetime import date, datetime, time, timezone
import hashlib
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from database.models import Appointment, AppointmentStatus, AuditLog, Department
from flow_test.models import FlowInbox, FlowJob, FlowOffer
from flow_test.service import FlowTest, TestTransport as Transport
from services import move_ai, therapy_names as names, therapy_schedule_template as template

DAY = date(2026, 10, 19)
SPEECH = ("Speech Therapy Session", time(14, 35), time(15, 15))
PHYSIO = ("Physiotherapy Session", time(15, 30), time(16, 10))


@pytest.fixture
def flow(tmp_path, legacy_flow_scenario, workflow_clock):
    flow = FlowTest(f"sqlite:///{(tmp_path / 'daily.sqlite').as_posix()}", scenario=legacy_flow_scenario)
    flow.next_offer_date = lambda: DAY
    workflow_clock(date(2026, 10, 18), 9)
    flow.transport = SimpleNamespace(mode="template", profile=template.DAILY_PROFILE, timed_schedule=False)
    yield flow
    flow.engine.dispose()


def test_the_five_values_are_in_both_languages_with_purple_squares():
    fields = template.daily_fields([SPEECH, PHYSIO], names.KNOWN)
    assert fields == {
        "message_note": ".", "session_count": "2",
        "sessions_en": "🟪Speech Therapy Session: 2:35 pm to 3:15 pm 🟪Physiotherapy Session: 3:30 pm to 4:10 pm",
        "sessions_ml": "🟪സ്പീച്ച് തെറാപ്പി സെഷൻ: 2:35 pm to 3:15 pm 🟪ഫിസിയോതെറാപ്പി സെഷൻ: 3:30 pm to 4:10 pm"}
    # A therapy nobody has checked yet stays in English, so the message still goes.
    assert template.daily_fields([("Music Therapy", time(9), time(9, 40))], names.KNOWN)["sessions_ml"].startswith("🟪Music Therapy:")
    with pytest.raises(ValueError):
        template.daily_fields([], {})


def test_a_long_day_still_fits_metas_limit():
    longest = [("Occupational Therapy Session", time(9), time(9, 40))] * 4
    fields = template.daily_fields(longest, names.KNOWN)
    assert "Session" not in fields["sessions_en"] and "സെഷൻ" not in fields["sessions_ml"]
    assert len(template.DAILY_BODY.format_map({**fields, "message_note": template.DAILY_REMINDER})) <= template.BODY_LIMIT


def transport(monkeypatch, profile):
    for key, value in {"MESSAGE_MODE": "template", "TEMPLATE_PROFILE": profile, "TEMPLATE_NAME": "eic_daily_therapy",
                       "TEMPLATE_LANGUAGE": "en", "TIMED_TEMPLATE_ENABLED": "true"}.items():
        monkeypatch.setenv(f"MAIN_WORKFLOW_{key}", value)
    made = Transport(False, {"X": "919999999999"}, env_prefix="MAIN_WORKFLOW")
    made.live, made.sender, calls = True, object(), []
    monkeypatch.setattr("flow_test.service.send_template_message",
                        lambda *args: calls.append(args) or {"messages": [{"id": "m"}]})
    return made, calls


def test_the_first_message_and_the_reminder_fill_the_approved_template(monkeypatch):
    made, calls = transport(monkeypatch, template.DAILY_PROFILE)
    payload = {"recipient": "919999999999", "token": "t", "button_prefix": "mw", "template_profile": template.DAILY_PROFILE,
               "fields": template.daily_fields([SPEECH], names.KNOWN)}
    made.send("OFFER", payload)
    payload["fields"]["message_note"] = template.DAILY_REMINDER
    made.send("OFFER", payload)
    assert calls[0][2:4] == ("eic_daily_therapy", "en")
    assert calls[0][4] == (".", "1", "🟪Speech Therapy Session: 2:35 pm to 3:15 pm", "1", "🟪സ്പീച്ച് തെറാപ്പി സെഷൻ: 2:35 pm to 3:15 pm")
    assert calls[1][4][0].startswith("⚠️ You haven't replied yet") and calls[1][4][1:] == calls[0][4][1:]
    assert calls[0][5] == calls[1][5] == ("mw:t:YES", "mw:t:NO", "mw:t:HELP")
    assert not any("\n" in value or "\t" in value or "    " in value for value in calls[1][4])  # Meta refuses these.


def test_an_offer_made_for_the_other_template_is_never_sent(monkeypatch):
    from services.whatsapp_service import WhatsAppConfigurationError
    made, calls = transport(monkeypatch, template.DAILY_PROFILE)
    with pytest.raises(WhatsAppConfigurationError):
        made.send("OFFER", {"recipient": "919999999999", "token": "t", "template_profile": template.PROFILE, "fields": {}})
    job = SimpleNamespace(attempts=0)
    with pytest.raises(WhatsAppConfigurationError):
        template.prepare_template_job(SimpleNamespace(transport=made), None, job, {"template_profile": template.PROFILE})
    assert calls == []


def published(flow):
    flow.generate(DAY)
    flow.publish(DAY)
    with flow.sessions() as s:
        offer = s.scalar(select(FlowOffer).order_by(FlowOffer.token))
        job = s.scalar(select(FlowJob).where(FlowJob.event_key == hashlib.sha256(f"offer:{offer.token}".encode()).hexdigest()))
        return offer, json.loads(job.payload)


def press(flow, offer, answer, key, **message):
    with flow.sessions.begin() as s:
        flow._job(s, f"in:{key}", "INBOUND", {
            "from": offer.recipient, "timestamp": str(int(datetime(2026, 10, 18, 9, 1, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())),
            **(message or {"button": {"payload": f"{flow.button_prefix}:{offer.token}:{answer}", "text": f"{answer} / x"}})})
    flow.process_events()


def test_a_saved_offer_carries_the_new_format_and_staff_see_the_real_text(flow):
    offer, payload = published(flow)
    assert payload["template_profile"] == template.DAILY_PROFILE and payload["fields"]["message_note"] == "."
    shown = next(o for o in flow.state(DAY)["offers"] if o["token"] == offer.token)["message_preview"]
    assert "Tomorrow's Therapy Sessions" in shown and "നാളത്തെ തെറാപ്പി സെഷനുകൾ" in shown and "🟪" in shown and "{" not in shown


def test_accepted_template_copy_survives_template_edits(flow, monkeypatch):
    offer, payload = published(flow)
    original = template.message_preview(payload)
    with flow.sessions() as session:
        key = hashlib.sha256(f"offer:{offer.token}".encode()).hexdigest()
        job_id = session.scalar(select(FlowJob.id).where(FlowJob.event_key == key))
    # Exercise acceptance with a fictional provider ID, without calling a sender.
    monkeypatch.setattr(flow, "live", True)
    monkeypatch.setattr(flow, "message_mode", "template")
    flow._sent(job_id, "OFFER", payload, "fake-provider-id")
    monkeypatch.setattr(template, "DAILY_BODY", "Edited template")
    saved = next(o for o in flow.state(DAY)["offers"] if o["token"] == offer.token)
    assert saved["accepted_body"] == original
    assert saved["accepted_format"] == "template"
    assert saved["accepted_at"]


def test_help_leaves_the_visit_unanswered_and_lists_it_once_for_staff(flow):
    offer, _ = published(flow)
    press(flow, offer, "HELP", 1)
    press(flow, offer, "HELP", 2)
    with flow.sessions() as s:
        assert s.get(FlowOffer, offer.token).state == "PENDING"
        assert {s.get(Appointment, i).status for i in json.loads(offer.appointment_ids)} == {AppointmentStatus.PENDING_CONFIRMATION}
        (item,) = s.scalars(select(FlowInbox).where(FlowInbox.reason == "Parent requested help"))
        assert item.patient_code == offer.patient_code and "Mon 19 Oct 2026" in item.text
    row = next(o for o in flow.state(DAY)["offers"] if o["token"] == offer.token)
    assert row["last_reply"] == "HELP" and row["state"] == "PENDING"
    press(flow, offer, "YES", 3)  # The parent may still answer afterwards.
    row = next(o for o in flow.state(DAY)["offers"] if o["token"] == offer.token)
    assert row["last_reply"] == "YES" and row["state"] == "CONFIRMED"


@pytest.mark.parametrize("typed, reply", [("വരും", "YES"), ("വരില്ല", "NO"), ("സഹായം", "HELP")])
def test_malayalam_words_typed_as_a_reply_are_understood(flow, typed, reply):
    offer, _ = published(flow)
    with flow.sessions.begin() as s:
        key = hashlib.sha256(f"offer:{offer.token}".encode()).hexdigest()
        s.scalar(select(FlowJob).where(FlowJob.event_key == key)).message_id = "wamid.1"
    press(flow, offer, reply, 1, text={"body": typed}, context={"id": "wamid.1"})
    assert next(o for o in flow.state(DAY)["offers"] if o["token"] == offer.token)["last_reply"] == reply


@pytest.mark.parametrize("asked_help", [False, True])
def test_the_reminder_uses_the_new_line_and_skips_parents_who_asked_for_help(flow, monkeypatch, asked_help):
    ist = ZoneInfo("Asia/Kolkata")
    offer, _ = published(flow)
    if asked_help:
        press(flow, offer, "HELP", 1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 18, 14, 5, tzinfo=ist).astimezone(tz)
    with flow.sessions.begin() as s:
        for other in s.scalars(select(FlowOffer).where(FlowOffer.token != offer.token)):
            other.state = "CLOSED"
        s.get(FlowOffer, offer.token).expires_at = datetime(2026, 10, 19, 0, 0)
        job = s.scalar(select(FlowJob).where(FlowJob.event_key == hashlib.sha256(f"offer:{offer.token}".encode()).hexdigest()))
        job.status, job.message_id, job.accepted_at = "SENT", "m", datetime(2026, 10, 18, 5, 30)
    monkeypatch.setattr(template, "datetime", Clock)
    flow.transport.timed_schedule, flow.live = True, True
    assert template.queue_daily_reminders(flow) == (0 if asked_help else 1)
    if not asked_help:
        with flow.sessions() as s:
            payload = json.loads(s.scalar(select(FlowJob.payload).order_by(FlowJob.id.desc()).limit(1)))
        assert payload["reminder"] and payload["fields"]["message_note"] == template.DAILY_REMINDER


# ---------------------------------------------------------------------- Malayalam names
def ai(names_given, calls):
    def reply(messages, _timeout):
        calls.append(messages)
        return {"choices": [{"message": {"content": json.dumps({"names": names_given}, ensure_ascii=False)}}]}
    return reply


def test_a_new_therapy_is_converted_once_and_used_straight_away(flow):
    with flow.sessions() as s:
        wanted = names.missing(s)
    assert wanted  # The sample therapies are not in the starting list.
    calls, first = [], wanted[0]
    settings = {**move_ai.config(), "key": "test"}
    given = {name: "സംഗീത തെറാപ്പി" for name in wanted}
    assert names.convert_missing(flow.sessions, transport=ai(given, calls), settings=settings)["converted"] == sorted(wanted)
    assert json.loads(calls[0][1]["content"]) == wanted  # Only therapy names are sent.
    with flow.sessions() as s:
        assert names.names(s)[first] == "സംഗീത തെറാപ്പി"  # No approval step.
    assert names.convert_missing(flow.sessions, transport=ai(given, calls), settings=settings) == {"converted": [], "missing": []}
    assert len(calls) == 1  # Saved, so the AI is not asked again.
    with flow.sessions.begin() as s:
        names.save_name(s, first, "  പാട്ട്   തെറാപ്പി ", actor="staff")
    with flow.sessions() as s:
        assert names.names(s)[first] == "പാട്ട് തെറാപ്പി" and not any(r["missing"] for r in names.overview(s)["therapies"])
        assert s.scalar(select(AuditLog.user).where(AuditLog.action == "therapy_name_changed")) == "staff"


def test_bad_or_failing_ai_answers_are_not_kept(flow):
    settings = {**move_ai.config(), "key": "test"}
    with flow.sessions() as s:
        wanted = names.missing(s)
    for bad in ("Music", "സംഗീതം\nhttps://x", "*സംഗീതം*", "ക" * 90, None):
        assert names.convert_missing(flow.sessions, transport=ai({n: bad for n in wanted}, []), settings=settings)["converted"] == [] \
            or bad == "സംഗീതം\nhttps://x" and pytest.fail("A link was accepted")

    def broken(*_):
        raise OSError("down")
    assert names.convert_missing(flow.sessions, transport=broken, settings=settings)["missing"] == wanted
    assert names.convert_missing(flow.sessions, settings={**settings, "key": ""})["missing"] == wanted
    with flow.sessions() as s:
        for name, text, words in ((wanted[0], "Music", "Malayalam letters"), ("Unknown", "സംഗീതം", "from the list")):
            with pytest.raises(ValueError, match=words):
                names.save_name(s, name, text, actor="t")


def test_the_night_job_converts_names_before_making_messages_without_an_alert(flow, monkeypatch):
    from main_workflow import daily_plan

    given = {}
    real = names.convert_missing

    def convert(sessions):
        with sessions() as s:
            given.update({name: "സംഗീത തെറാപ്പി" for name in names.missing(s)})
        return real(sessions, transport=ai(given, []), settings={**move_ai.config(), "key": "test"})
    monkeypatch.setattr(names, "convert_missing", convert)
    assert daily_plan.plan_and_save(flow, DAY)["status"] == "SAVED"
    with flow.sessions() as s:
        payloads = [json.loads(p) for p in s.scalars(select(FlowJob.payload).where(FlowJob.kind == "OFFER"))]
        assert s.scalar(select(func.count(FlowInbox.id)).where(FlowInbox.event_key == "therapy-names")) == 0
    assert payloads and all("സംഗീത തെറാപ്പി" in p["fields"]["sessions_ml"] for p in payloads)


# ---------------------------------------------------------------------- answers after a button
@pytest.mark.parametrize("button, english, malayalam", [
    ("YES", "Kindly arrive 15 minutes before your scheduled therapy session.", "15 മിനിറ്റ് മുമ്പ് എത്തിച്ചേരുക."),
    ("NO", "Your therapy sessions for tomorrow have been cancelled.", "നാളത്തെ തെറാപ്പി സെഷനുകൾ റദ്ദാക്കിയിരിക്കുന്നു."),
    ("HELP", "A member of our team will contact you shortly", "ഞങ്ങളുടെ സ്റ്റാഫ് ഉടൻ തന്നെ"),
])
def test_each_button_gets_its_own_answer_once(flow, button, english, malayalam):
    offer, _ = published(flow)
    press(flow, offer, button, 1)
    if button == "HELP":
        press(flow, offer, button, 2)  # A second tap is not answered again.
    with flow.sessions() as s:
        (answer,) = [json.loads(p)["text"] for p in s.scalars(select(FlowJob.payload).where(FlowJob.kind == "TEXT"))]
    assert answer.startswith("TEST ONLY: Thank you for your response.") and english in answer and malayalam in answer
    assert "മറുപടിക്ക് നന്ദി." in answer and len(answer) < 4096


def test_a_same_day_message_uses_the_same_button_names(monkeypatch):
    import time as clock
    made, _ = transport(monkeypatch, template.DAILY_PROFILE)
    sent = []
    monkeypatch.setattr("flow_test.service.send_reply_buttons", lambda *args: sent.append(args) or {"messages": [{"id": "m"}]})
    monkeypatch.setattr("flow_test.service.format_offer_message", lambda fields: "text")
    made.send("OFFER", {"recipient": "919999999999", "token": "t", "button_prefix": "mw", "template_profile": template.DAILY_PROFILE,
                        "session_override": True, "session_expires_at": clock.time() + 60, "fields": {}})
    assert [title for _, title in sent[0][3]] == ["Yes / വരും", "No / വരില്ല", "Help / സഹായം"]
    assert all(len(title) <= 20 for _, title in sent[0][3])
