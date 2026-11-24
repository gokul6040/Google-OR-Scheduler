"""Patients page "Export to Excel": the rows staff filtered on screen, built in memory.

Nothing is stored on the server; the workbook goes straight back to the browser.
Phone numbers are never included.
"""

from collections import defaultdict
from datetime import date
from io import BytesIO
import re

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select

from database.models import Appointment, AppointmentStatus, Department, Therapist, TreatmentRequirement

HEADERS = ("Patient ID", "Name", "Centre", "Status", "Therapies (doctor, sessions per week)",
           "Sessions per week", "Preference day", "Preferred time", "Next visit")
CANCELLED = (AppointmentStatus.CANCELLED_PATIENT, AppointmentStatus.CANCELLED_OTHER)
MAX_ROWS = 20000


def export_filename(label: str, today: date) -> str:
    """patients_active_2026-11-20.xlsx; the label is reduced to safe characters."""
    safe = re.sub(r"[^a-z0-9]+", "-", str(label or "").lower()).strip("-")[:40]
    return f"patients_{safe or 'list'}_{today.isoformat()}.xlsx"


def build_patient_workbook(session, rows: list[dict], today: date) -> bytes:
    """One sheet, one row per patient, in the order given (the Patients page order)."""
    ids = [row["id"] for row in rows]
    therapies: dict[int, list[tuple[str, str, int]]] = defaultdict(list)
    next_visit: dict[int, date] = {}
    if ids:
        for patient_id, therapy, doctor, weekly in session.execute(
            select(TreatmentRequirement.patient_id, Department.name, Therapist.name,
                   TreatmentRequirement.sessions_per_week)
            .join(Department, Department.id == TreatmentRequirement.department_id)
            .join(Therapist, Therapist.id == TreatmentRequirement.assigned_therapist_id)
            .where(TreatmentRequirement.active.is_(True), TreatmentRequirement.patient_id.in_(ids))
            .order_by(TreatmentRequirement.patient_id, TreatmentRequirement.sequence_order)
        ):
            therapies[patient_id].append((therapy, doctor, weekly))
        for patient_id, day in session.execute(
            select(Appointment.patient_id, Appointment.date)
            .where(Appointment.patient_id.in_(ids), Appointment.date >= today,
                   Appointment.status.not_in(CANCELLED))
        ):
            if patient_id not in next_visit or day < next_visit[patient_id]:
                next_visit[patient_id] = day

    book = Workbook()
    sheet = book.active
    sheet.title = "Patients"
    sheet.append(HEADERS)
    for row in rows:
        plan = therapies.get(row["id"], [])
        sheet.append([
            row["code"], row["name"], ", ".join(row.get("centres") or []),
            "Active" if row["active"] else "Inactive",
            "; ".join(f"{therapy} - {doctor} ({weekly}/week)" for therapy, doctor, weekly in plan),
            sum(weekly for _, _, weekly in plan),
            row.get("preferenceDay") or "", row.get("preferencePeriod") or "",
            next_visit.get(row["id"]),
        ])
    fill = PatternFill("solid", fgColor="DCE6F1")
    for cell in sheet[1]:
        cell.font, cell.fill = Font(bold=True), fill
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        longest = max(len(str(cell.value)) if cell.value is not None else 0 for cell in column)
        sheet.column_dimensions[get_column_letter(column[0].column)].width = min(max(12, longest + 2), 70)
    for (cell,) in sheet.iter_rows(min_row=2, min_col=9, max_col=9):
        cell.number_format = "DD-MMM-YYYY"
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
