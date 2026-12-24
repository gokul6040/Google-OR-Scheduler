"""AI suggestions for drag-to-move (decided 25 Nov 2026).

After staff drag a visit, the planner (``services.visit_move``) finds checked options.
This module then asks Thanal's Azure OpenAI deployment to think like a coordinator:
it looks at a focused view of the day (the child's doctors, their free sessions, the
children near that time and those children's other doctors), can zoom out with tools,
proposes its own smallest change and explains the options in plain words.

Safety: the AI never changes anything. Every plan it proposes is checked by
``DayPlan.check`` against the whole day; only plans that pass are shown, and staff
still choose and apply. If the AI is not configured, busy, over its daily limit, slow
(deadline) or fails, staff are told and nothing changes (the AI is the only planner).

Production: one shared deployment for every centre; each request covers one centre,
one day and a few children. A per-centre queue and an overall limit stop one busy
centre from slowing the others, and a per-centre daily cap controls cost. Children
are sent only as labels (C1, C2, ...), never names or phone numbers.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from database.models import AppointmentStatus, AuditLog

# Responses API (Sol/Terra only allow tools with reasoning there, checked 27 Nov 2026).
DEFAULT_URL = "https://itser-mwvocto4-southindia.cognitiveservices.azure.com/openai/v1/responses"
DEFAULT_MODEL = "gpt-6.2-sol"
USAGE_KEY = "move_ai_usage"
MAX_ROUNDS = 10
NEARBY_MINUTES = 60  # "Other suggestions" start within an hour of the time asked.
LOGGER = logging.getLogger(__name__)
_LOCK = threading.Lock()
_CENTRE_SLOTS: dict[int, threading.BoundedSemaphore] = {}
_TOTAL: threading.BoundedSemaphore | None = None

SYSTEM = """You are the PLANNER for a children's therapy centre. Staff dragged child C1's visit to a new start time.
You are given the WHOLE day for this centre: every doctor's sessions (who is booked when, FREE sessions, OFF times)
and every child's visits. Plan the change yourself, like an experienced coordinator, looking across the whole day.
Find the SMALLEST change that puts C1 at (or as close as possible to) the requested time while EVERY rule still holds:
- A doctor sees one child per session (no double booking). A child is in one place at a time.
- A child's therapies that day form one package: back to back, in order, each with the doctor from the plan (never another doctor).
- A doctor only works in their shift sessions and on their working days; sessions cannot cross the lunch break.
- Visits that already started cannot move.
Prefer, in this order: use FREE sessions so nobody else moves; move as few other families as possible; move them by as
little as possible (ideally one session up or down); avoid moving families who already said Yes (allowed only when
necessary); reordering C1's therapies is fine. First look for an intact visit, including nearby times and chains.
Use one start time per visit unless a later instruction explicitly allows a split. If no intact plan works,
return an empty proposals list so the server can check whether to allow a split.
When another child moves, their WHOLE package moves and all of THEIR doctors must be free too.
Chains are allowed (C2 moves into C1's old time, C3 into C2's old time, ...) when that is the smallest change.
Always test each plan with check_plan before proposing it (it checks the whole day); fix and re-check if it fails.
Give up to 3 valid plans AT the requested time, fewest other families first: these are the main choice.
Then add up to 2 "other suggestions" at NEARBY times (C1 starting within about an hour of the requested time),
but only if they move FEWER other families than your best plan at the requested time (ideally nobody).
If nothing works at the requested time, give up to 3 of the nearest times that work.
Times are session start times like "13:15" taken from the timelines.
Reply with JSON only:
{"proposals":[{"moves":[{"child":"C1","start":"HH:MM","order":["therapy",...]}],"reason":"one or two short sentences"}],
 "recommended":"ai-1","summary":"one short sentence for staff"}
Proposals are numbered ai-1, ai-2 in the order given. Use plain, friendly words; refer to children as C1, C2."""

TOOLS = [
    {"type": "function", "function": {
        "name": "doctor_day", "description": "One doctor's sessions today: who is booked when, and FREE sessions.",
        "parameters": {"type": "object", "properties": {"doctor": {"type": "string"}}, "required": ["doctor"]}}},
    {"type": "function", "function": {
        "name": "child_day", "description": "One child's visits today, whether they already said Yes and can move.",
        "parameters": {"type": "object", "properties": {"child": {"type": "string"}}, "required": ["child"]}}},
    {"type": "function", "function": {
        "name": "check_plan",
        "description": "Check a plan. Use start and optionally order for a whole visit. Use sessionStarts only if the server has allowed a split for C1.",
        "parameters": {"type": "object", "properties": {"moves": {"type": "array", "items": {
            "type": "object", "properties": {"child": {"type": "string"}, "start": {"type": "string"},
                                             "order": {"type": "array", "items": {"type": "string"}},
                                             "sessionStarts": {"type": "array", "items": {"type": "string"}}},
            "required": ["child"]}}}, "required": ["moves"]}}},
]


def _number(name: str, default, kind=int):
    """A setting from the environment; a typo falls back to the default instead of breaking the page."""
    try:
        return kind(os.getenv(name, "").strip() or default)
    except ValueError:
        LOGGER.warning("Ignoring invalid %s; using %s", name, default)
        return kind(default)


def config() -> dict:
    return {"url": os.getenv("MOVE_AI_URL", DEFAULT_URL).strip() or DEFAULT_URL,
            "key": os.getenv("MOVE_AI_API_KEY", "").strip(),
            "model": os.getenv("MOVE_AI_MODEL", "").strip() or DEFAULT_MODEL,
            "timeout": _number("MOVE_AI_TIMEOUT_SECONDS", 90, float),
            "daily_limit": _number("MOVE_AI_DAILY_LIMIT_PER_CENTRE", 300),
            # 0 = no limit on how many drags are planned at the same time (decided 25 Nov 2026).
            "per_centre": _number("MOVE_AI_CONCURRENCY_PER_CENTRE", 0),
            "total": _number("MOVE_AI_CONCURRENCY_TOTAL", 0),
            "reasoning_effort": os.getenv("MOVE_AI_REASONING_EFFORT", "").strip(),
            "max_tokens": _number("MOVE_AI_MAX_COMPLETION_TOKENS", 16000)}


class _NoLimit:
    """Stands in for a queue when no limit is set (0): never waits."""

    def acquire(self, timeout=None) -> bool:
        return True

    def release(self) -> None:
        pass


def _slots(location_id: int, settings: dict):
    global _TOTAL
    with _LOCK:
        if settings["total"] <= 0:
            total = _NoLimit()
        else:
            if _TOTAL is None:
                _TOTAL = threading.BoundedSemaphore(settings["total"])
            total = _TOTAL
        if settings["per_centre"] <= 0:
            return _NoLimit(), total
        if location_id not in _CENTRE_SLOTS:
            _CENTRE_SLOTS[location_id] = threading.BoundedSemaphore(settings["per_centre"])
        return _CENTRE_SLOTS[location_id], total


# ---------------------------------------------------------------------- the focused view
class View:
    """What the AI may see: labels for children, the involved doctors' days, and tools to look wider."""

    def __init__(self, plan, result: dict):
        from services.visit_move import hhmm

        self.plan, self.result, self.hhmm = plan, result, hhmm
        self.allow_split = False
        self.labels: dict[int, str] = {}
        requester = plan.rows[result["package"][0]].patient_id
        self.label(requester)
        self.doctors: dict[str, int] = {}
        # The whole day at this centre: every child (as a label) and every doctor working there.
        self.centre = plan.rows[result["package"][0]].location_id
        rows = sorted((a for a in plan.rows.values() if a.location_id == self.centre),
                      key=lambda a: (hhmm(a.slot_index), a.patient_id))
        for row in rows:
            self.label(row.patient_id)
        working = {a.therapist_id for a in rows} | {
            t.id for t in plan.therapists.values()
            if t.active and t.location_id == self.centre and plan.shift.therapist_sessions(t.id, t.location_id)}
        for tid in sorted(working, key=lambda t: plan.therapists[t].name):
            self.doctors[plan.therapists[tid].name] = tid

    def label(self, patient_id: int) -> str:
        if patient_id not in self.labels:
            self.labels[patient_id] = f"C{len(self.labels) + 1}"
        return self.labels[patient_id]

    def patient_of(self, label: str) -> int | None:
        return next((pid for pid, value in self.labels.items() if value == str(label).strip().upper()), None)

    def doctor_day(self, name: str) -> dict:
        # Only this centre's doctors: another centre's day is never shown or changed.
        wanted = str(name).strip().upper()
        tid = self.doctors.get(name) or next((t for n, t in self.doctors.items() if n.strip().upper() == wanted), None)
        if tid is None:
            return {"error": "Unknown doctor at this centre"}
        doctor = self.plan.therapists[tid]
        booked = {a.slot_index: a for a in self.plan.rows.values()
                  if a.therapist_id == tid and a.location_id == self.centre}
        sessions = sorted(set(self.plan.shift.therapist_sessions(tid, doctor.location_id)) | set(booked),
                          key=self.hhmm)
        return {"doctor": doctor.name, "therapy": self.plan.departments.get(doctor.department_id, ""),
                "sessions": [{"time": self.hhmm(s), "child": self.label(booked[s].patient_id) if s in booked
                              else "MEETING" if self.plan.in_meeting(self.centre, s) else "FREE",
                              # C1 alone gets the late-child grace: its own sessions and FREE ones (only C1
                              # may move into a just-started session) are judged with it, others strictly.
                              "started": self.plan.started(s, booked[s].id if s in booked
                                                           else self.result["package"][0])} for s in sessions]}

    def child_day(self, label: str) -> dict:
        pid = self.patient_of(label)
        if pid is None:
            return {"error": "Unknown child"}
        visits = sorted((a for a in self.plan.rows.values() if a.patient_id == pid and a.location_id == self.centre),
                        key=lambda a: self.hhmm(a.slot_index))
        return {"child": self.labels[pid], "saidYes": any(a.status == AppointmentStatus.CONFIRMED for a in visits),
                "canMove": self.plan.movable([a.id for a in visits]),
                "visits": [{"time": self.hhmm(a.slot_index), "therapy": self.plan.departments.get(a.department_id, ""),
                            "doctor": self.plan.therapists[a.therapist_id].name} for a in visits]}

    def moves_from(self, moves: list) -> tuple[dict, list[tuple[int, ...]], str | None]:
        """Turn the AI's plan into concrete moves, with a split allowed only for C1."""
        plan = self.plan
        concrete: dict[int, tuple[int, str | None]] = {}
        families = []
        seen = set()
        requester = plan.rows[self.result["package"][0]].patient_id
        for move in moves or []:
            if not isinstance(move, dict):
                return {}, [], "each move must identify a child and the proposed time"
            pid = self.patient_of(move.get("child", ""))
            if pid is None:
                return {}, [], f"unknown child {move.get('child')}"
            if pid in seen:
                return {}, [], "list each child only once"
            seen.add(pid)
            ids = self.result["package"] if pid == requester else next(
                (plan.package(i) for i, a in plan.rows.items() if a.patient_id == pid and a.location_id == self.centre),
                None)
            if not ids:
                return {}, [], f"{move.get('child')} has no visit at this centre today"
            times = {self.hhmm(slot): slot for slot in plan.starts(ids[0])}
            if "sessionStarts" in move:
                if pid != requester or not self.allow_split:
                    return {}, [], "only C1 can split once the server allows it"
                starts = move["sessionStarts"]
                if (not isinstance(starts, list)
                        or any(not isinstance(value, str) or value.strip() not in times for value in starts)):
                    return {}, [], "give one valid session start per C1 therapy"
                split = plan.split_placement(ids, [times[value.strip()] for value in starts])
                if split is None:
                    return {}, [], "the split must have one distinct time for each therapy and leave a gap"
                if min(self.hhmm(slot) for slot, _ in split.values()) == self.result["original"]:
                    return {}, [], "the split must change C1's visit start"
                concrete.update(split)
                continue
            start = times.get(str(move.get("start", "")).strip())
            if start is None:
                return {}, [], f"{move.get('start')} is not a session time"
            order = ids
            wanted = [str(t).strip().lower() for t in move.get("order") or []]
            if wanted:
                by_therapy = {plan.departments.get(plan.rows[i].department_id, "").lower(): i for i in ids}
                order = [by_therapy[t] for t in wanted if t in by_therapy]
                if sorted(order) != sorted(ids):
                    return {}, [], "the therapy order must list each of the child's therapies once"
            spot = plan.place(list(ids), start, order)
            if spot is None:
                return {}, [], f"{move.get('child')}'s therapies cannot be back to back from {move.get('start')}"
            concrete.update({i: (s, None) for i, s in spot.items()})
            if pid != requester and any(plan.rows[ident].slot_index != slot for ident, slot in spot.items()):
                families.append(tuple(ids))
        if not any(i in concrete for i in self.result["package"]):
            return {}, [], "the plan must move C1"
        # C1 must really move: a plan that leaves C1 where it is (and only moves others) is pointless.
        if all(concrete[i][0] == plan.rows[i].slot_index for i in self.result["package"] if i in concrete):
            return {}, [], "C1 stays at the old time in this plan; C1 must move to a new time"
        return concrete, families, None

    def check_plan(self, moves: list) -> dict:
        concrete, families, error = self.moves_from(moves)
        if error:
            return {"valid": False, "problems": [error]}
        problems = self.plan.check(concrete, strict=any(bundle for _, bundle in concrete.values()))
        return {"valid": not problems, "problems": problems, "otherFamiliesMoved": len(families)}

    def start(self) -> dict:
        """The whole day for this centre, compact: one line per doctor and one line per child."""
        result, plan = self.result, self.plan
        doctors = []
        for name, tid in self.doctors.items():
            day = self.doctor_day(name)
            doctors.append(f"{name} ({day['therapy']}): " + " | ".join(
                f"{s['time']} {s['child']}{' (started)' if s['started'] else ''}" for s in day["sessions"]))
        children = []
        for pid, label in sorted(self.labels.items(), key=lambda item: int(item[1][1:])):
            info = self.child_day(label)
            visits = " + ".join(f"{v['time']} {v['therapy']} with {v['doctor']}" for v in info["visits"])
            flags = ", ".join(flag for flag, on in (("said Yes", info["saidYes"]), ("cannot move", not info["canMove"]))
                              if on)
            children.append(f"{label}: {visits}" + (f" [{flags}]" if flags else ""))
        package = [plan.describe(ident) for ident in result["package"]]
        return {"date": result["date"], "task": f"Move C1 to start at {result['requested']} (now {result['original']}).",
                "C1": children[0],
                "C1Package": [f"{item['from']} {item['therapy']} with {item['doctor']}" for item in package],
                "sessionTimes": [self.hhmm(s) for s in plan.starts(result["package"][0])],
                "doctors": doctors, "children": children,
                "note": "FREE = no child booked. MEETING = reserved for a centre meeting. Only the listed sessions are in the doctor's shift."}

    def pseudonymize(self, text: str) -> str:
        for pid, label in self.labels.items():
            patient = self.plan.patients.get(pid)
            for value in (patient.name if patient else None, patient.patient_code if patient else None):
                if value:
                    text = text.replace(value, label)
        return text

    def real_names(self, text: str) -> str:
        for pid, label in sorted(self.labels.items(), key=lambda item: -len(item[1])):
            patient = self.plan.patients.get(pid)
            if patient:
                text = text.replace(label, patient.name or patient.patient_code)
        return text


# ---------------------------------------------------------------------- calling Azure
class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirects())


RETRY_STATUSES = {429, 500, 502, 503, 504}


def _endpoint(settings: dict) -> tuple[str, str]:
    """The Responses API address and model name.

    Sol and Terra refuse tools with reasoning on /chat/completions ("use /v1/responses"), so an
    older chat-completions address (…/openai/deployments/<model>/chat/completions?…) is turned
    into the same resource's /openai/v1/responses with that deployment as the model.
    """
    url = settings["url"]
    match = re.search(r"/openai/deployments/([^/?]+)/chat/completions", url)
    if match:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}/openai/v1/responses", match.group(1)
    return url, settings["model"]


def _input_items(messages: list) -> list:
    """The planner's chat-style conversation as Responses API input items."""
    items: list = []
    for message in messages:
        if message["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                          "output": message["content"]})
        elif message["role"] == "assistant":
            # The model's own output items (reasoning, tool calls) go back exactly as received.
            items.extend(message.get("_items") or [{"role": "assistant", "content": message.get("content") or ""}])
        else:
            items.append({"role": message["role"], "content": message["content"]})
    return items


def _call(settings: dict, messages: list, timeout: float, tools: list | None = None) -> dict:
    """One round with the AI (Responses API), returned in the chat shape the planner loop reads."""
    url, model = _endpoint(settings)
    body = {"model": model, "input": _input_items(messages),
            "tools": [{"type": "function", **tool["function"], "strict": False} for tool in (TOOLS if tools is None else tools)],
            "max_output_tokens": settings["max_tokens"], "store": False,
            "include": ["reasoning.encrypted_content"]}
    if settings["reasoning_effort"]:
        body["reasoning"] = {"effort": settings["reasoning_effort"]}
    data = json.dumps(body).encode("utf-8")
    deadline = time.monotonic() + timeout
    for attempt in range(3):
        request = Request(url, data=data, method="POST",
                          headers={"Content-Type": "application/json", "api-key": settings["key"]})
        try:
            with _OPENER.open(request, timeout=max(1.0, deadline - time.monotonic())) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except HTTPError as exc:  # Briefly busy: wait as Azure asks (at most 5 s) and try again.
            try:
                wait = min(5.0, float(exc.headers.get("retry-after") or 2 ** attempt))
            except (TypeError, ValueError):
                wait = 2.0 ** attempt
            if exc.code not in RETRY_STATUSES or attempt == 2 or deadline - time.monotonic() < wait + 3:
                raise
            LOGGER.warning("Move AI busy (HTTP %s); retrying in %.0f s", exc.code, wait)
            time.sleep(wait)
    output = result.get("output") or []
    calls = [{"id": item["call_id"], "type": "function",
              "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"}}
             for item in output if item.get("type") == "function_call"]
    text = "".join(part.get("text", "") for item in output if item.get("type") == "message"
                   for part in item.get("content") or [] if part.get("type") == "output_text")
    return {"choices": [{"message": {"role": "assistant", "content": text or None,
                                     "tool_calls": calls or None, "_items": output}}]}


def _azure_reason(exc: HTTPError) -> str:
    """Azure's short error code and message from a refused request (never the request itself)."""
    try:
        error = json.loads(exc.read().decode("utf-8", "replace") or "{}").get("error") or {}
        return f"{error.get('code') or ''}: {error.get('message') or ''}"[:300]
    except (ValueError, AttributeError, OSError):
        return ""


def _parse(content: str) -> dict:
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1]
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1]) if start >= 0 and end > start else {}


def _usage_ok(sessions, location_id: int, limit: int) -> bool:
    """Count this call against the centre's daily limit (one small transaction)."""
    if sessions is None:
        return True
    from sqlalchemy.exc import IntegrityError

    try:
        return _count_usage(sessions, location_id, limit)
    except IntegrityError:  # Two first-ever calls created the counter together: count again.
        return _count_usage(sessions, location_id, limit)


def _count_usage(sessions, location_id: int, limit: int) -> bool:
    from flow_test.models import FlowSetting

    # The limit resets at midnight in India (not UTC).
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    with sessions.begin() as session:
        row = session.get(FlowSetting, USAGE_KEY, with_for_update=True)
        usage = json.loads(row.value) if row else {}
        if usage.get("date") != today:
            usage = {"date": today, "counts": {}}
        used = usage["counts"].get(str(location_id), 0)
        if used >= limit:
            return False
        usage["counts"][str(location_id)] = used + 1
        if row is None:
            session.add(FlowSetting(key=USAGE_KEY, value=json.dumps(usage)))
        else:
            row.value = json.dumps(usage)
    return True


def _audit(sessions, location_id: int, record: dict) -> None:
    if sessions is None:
        return
    try:
        with sessions.begin() as session:
            session.add(AuditLog(action="move_ai", entity=f"location:{location_id}", user="move_ai",
                                 new_value=json.dumps(record)))
    except Exception:  # noqa: BLE001 - logging must never break the staff action.
        LOGGER.exception("Could not write the move_ai audit row")


def suggest(plan, result: dict, *, sessions=None, transport=None, settings: dict | None = None) -> dict:
    """Ask the AI for its own smallest change and plain explanations; never raises."""
    from services.visit_move import _option, describe_option

    settings = settings or config()
    location_id = plan.rows[result["package"][0]].location_id
    if not settings["key"] and transport is None:
        return {"status": "off", "note": "AI suggestions are switched off (no API key yet)."}
    centre, total = _slots(location_id, settings)
    if not centre.acquire(timeout=3):
        return {"status": "busy", "note": "The AI is planning other moves for this centre. Try again in a few seconds."}
    if not total.acquire(timeout=3):
        centre.release()
        return {"status": "busy", "note": "The AI is busy with other centres. Try again in a few seconds."}
    started = time.monotonic()
    record = {"status": "error", "rounds": 0, "toolCalls": 0, "proposals": 0, "valid": 0}
    try:
        if not _usage_ok(sessions, location_id, settings["daily_limit"]):
            record["status"] = "limit"
            return {"status": "limit", "note": "Today's AI limit for this centre is used up. Moves can be planned again tomorrow."}
        view = View(plan, result)
        call = transport or (lambda messages, timeout: _call(settings, messages, timeout))
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": json.dumps(view.start())}]
        answer, last_answer, proposals = None, None, []
        deadline = started + settings["timeout"]
        for _ in range(MAX_ROUNDS):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                record["status"] = "timeout"
                break
            record["rounds"] += 1
            reply = call(messages, remaining)["choices"][0]["message"]
            messages.append({key: value for key, value in reply.items()
                             if key in ("role", "content", "tool_calls", "_items")})
            if reply.get("tool_calls"):
                for tool in reply["tool_calls"]:
                    record["toolCalls"] += 1
                    name = tool["function"]["name"]
                    try:
                        args = json.loads(tool["function"].get("arguments") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be a JSON object")
                        output = {"doctor_day": lambda: view.doctor_day(args.get("doctor", "")),
                                  "child_day": lambda: view.child_day(args.get("child", "")),
                                  "check_plan": lambda: view.check_plan(args.get("moves", []))}[name]()
                    except (KeyError, ValueError, TypeError, AttributeError) as exc:
                        output = {"error": f"bad tool call: {exc}"}
                    messages.append({"role": "tool", "tool_call_id": tool["id"], "content": json.dumps(output)})
                continue
            try:
                answer = _parse(reply.get("content") or "")
            except ValueError:
                answer = {}
            if not isinstance(answer, dict):
                answer = {}
            proposals, problems = [], []
            submitted = answer.get("proposals")
            if not answer:
                problems.append("the reply was not the JSON asked for")
            elif not isinstance(submitted, list):
                problems.append("proposals must be a list")
                submitted = None
            for number, proposal in enumerate(submitted or [], start=1):
                record["proposals"] += 1
                if not isinstance(proposal, dict):
                    problems.append(f"ai-{number}: each proposal must contain a list of moves")
                    continue
                concrete, families, error = view.moves_from(proposal.get("moves"))
                split = any(bundle for _, bundle in concrete.values())
                broken = [error] if error else plan.check(concrete, strict=split)
                if broken:
                    problems.append(f"ai-{number}: " + "; ".join(broken))
                    continue
                option = _option(plan, "ai", concrete, result["package"], result["requestedSlot"],
                                 families=families, split=split)
                option["id"] = f"ai-{len(proposals) + 1}"
                kind = "split" if split else ("shift" if families else "direct")
                option["title"], _ = describe_option(plan, {**option, "kind": kind},
                                                     result["requestedSlot"], result["blocked"])
                option["reason"] = view.real_names(str(proposal.get("reason", ""))[:400])
                # A family who said Yes is already tagged "Said Yes · call the family" on its own card,
                # so no second line repeats it (27 Nov 2026: "why show this again ... remove this").
                option["warnings"] = []
                if split:
                    option["warnings"].insert(
                        0, "This child will have a gap between therapies. Confirm the separate times with the family.")
                proposals.append(option)
                record["valid"] += 1
            if any(not option["split"] for option in proposals):
                proposals = [option for option in proposals if not option["split"]]
            if proposals or deadline - time.monotonic() < 3:
                break
            if submitted == [] and not view.allow_split and len(result["package"]) > 1:
                intact_start = plan.direct_start(result["package"], result["requestedSlot"])
                if intact_start is None:
                    view.allow_split = True
                    instruction = ("You may now propose a last-resort split for C1 only. Use "
                                   '{"child":"C1","sessionStarts":["HH:MM", "..."]} with exactly one start per '
                                   "therapy in C1Package, in the order listed. Keep each original clinician. Other "
                                   "children's visits must stay together. If you find an intact option, prefer it.")
                else:
                    instruction = (f"C1 can stay together at {view.hhmm(intact_start)} without moving anyone. "
                                   "Check available therapy orders at that time and return an intact plan.")
                messages.append({"role": "user", "content": instruction})
                last_answer, answer = answer, None
                continue
            # Nothing it proposed passed the rule check: tell it why and let it plan again.
            messages.append({"role": "user", "content": "None of those plans keep every rule: " + " | ".join(
                problems or ["no plan was given"]) + ". Plan again, test with check_plan, and reply in the same JSON."})
            last_answer, answer = answer, None
        answer = answer or last_answer
        if not answer:
            if record["status"] != "timeout":
                record["status"] = "no_answer"
            return {"status": record["status"], "note": "The AI could not finish a plan in time. Try again, or try another time."}
        if not proposals:
            record["status"] = "no_valid_plan"
            return {"status": "no_valid_plan", "summary": view.real_names(str(answer.get("summary") or ""))[:300],
                    "note": "The AI could not find a plan that keeps every rule. Try another time, or try again."}
        record["status"] = "ok"
        explanations = answer.get("explanations")
        return {"status": "ok", "proposals": proposals,
                "explanations": {str(key): view.real_names(str(value))[:400]
                                 for key, value in (explanations if isinstance(explanations, dict) else {}).items()},
                "recommended": str(answer.get("recommended") or ""),
                "summary": view.real_names(str(answer.get("summary") or ""))[:300]}
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        record["status"], record["error"] = "error", type(exc).__name__
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            # Still thinking at the deadline (a hard or impossible move), not an outage.
            record["status"] = "timeout"
            LOGGER.warning("Move AI planning reached the %s s deadline", settings["timeout"])
            return {"status": "timeout", "note": "The AI could not find a plan in time. This time may not be "
                                                 "possible; try a nearby time, or try again."}
        if isinstance(exc, HTTPError):  # Azure's own reason (no patient data) so the cause can be fixed.
            record["http"], record["azureError"] = exc.code, _azure_reason(exc)
            LOGGER.warning("Move AI request failed: HTTP %s %s", exc.code, record["azureError"])
        else:
            LOGGER.warning("Move AI request failed: %s", type(exc).__name__)
        return {"status": "error", "note": "The AI is unavailable right now. Try again in a minute."}
    except Exception as exc:  # noqa: BLE001 - never a 500 for staff; the cause goes to the log.
        record["status"], record["error"] = "error", type(exc).__name__
        LOGGER.exception("Move AI planning failed")
        return {"status": "error", "note": "The AI is unavailable right now. Try again in a minute."}
    finally:
        record["ms"] = int((time.monotonic() - started) * 1000)
        total.release()
        centre.release()
        _audit(sessions, location_id, record)


def enabled(settings: dict | None = None) -> bool:
    """The AI plans moves once its API key is configured."""
    return bool((settings or config())["key"])


def as_result(request: dict, ai: dict) -> dict:
    """The AI's checked plans as the options staff choose from (decided 27 Nov 2026).

    The requested time comes first and is the main choice: up to three plans at that exact
    time, fewest families moved first, the best one Recommended. Below them, as "Other
    suggestions", up to two nearby times, shown only when they move fewer families than the
    best exact-time plan. When the requested time is impossible, the nearest times are shown
    (up to three) and ``requestedPossible`` is False. The AI's own pick stays as ``aiPick``.
    """
    from services.visit_move import _rank

    proposals, seen = [], set()
    for option in ai.get("proposals", []):  # The same plan twice is shown once.
        key = json.dumps(sorted(option["moves"].items()))
        if key not in seen:
            seen.add(key)
            proposals.append(option)
    exact = sorted((o for o in proposals if o["atRequestedTime"]), key=_rank)[:3]
    best = exact[0]["cost"]["families"] if exact else None
    # "Nearby" means within about an hour of the time asked (11:00 -> 11:40), unless the time
    # asked is impossible: then the nearest times that work are shown, however far.
    others = sorted((o for o in proposals if not o["atRequestedTime"] and (best is None or (
        o["cost"]["families"] < best and o["cost"]["distance"] <= NEARBY_MINUTES))), key=_rank)[:2 if exact else 3]
    options = exact + others
    for index, option in enumerate(options):
        option["group"] = "requested" if option["atRequestedTime"] else "other"
        option["recommended"] = index == 0
        option["aiPick"] = option["id"] == ai.get("recommended")
    return {**request, "options": options, "planner": "ai", "requestedPossible": bool(exact),
            "ai": {key: value for key, value in ai.items() if key != "proposals"}}


def merge(result: dict, ai: dict) -> dict:
    """Add the AI's checked ideas and explanations to the planner's options (no duplicates)."""
    options = list(result["options"])
    seen = {json.dumps(sorted(o["moves"].items())) for o in options}
    for proposal in ai.get("proposals", []):
        key = json.dumps(sorted(proposal["moves"].items()))
        if key in seen:
            twin = next(o for o in options if json.dumps(sorted(o["moves"].items())) == key)
            twin["aiReason"] = proposal["reason"]
            if ai.get("recommended") == proposal["id"]:
                twin["recommended"] = True
            continue
        seen.add(key)
        options.append(proposal)
    for option in options:
        if option["id"] in ai.get("explanations", {}):
            option["aiReason"] = ai["explanations"][option["id"]]
        if ai.get("recommended") == option["id"]:
            option["recommended"] = True
    if not any(o.get("recommended") for o in options) and options:
        options[0]["recommended"] = True
    from services.visit_move import _rank
    options.sort(key=lambda o: (not o.get("recommended"), _rank(o)))
    return {**result, "options": options[:5], "ai": {key: value for key, value in ai.items() if key != "proposals"}}
