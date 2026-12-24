"""Schedule tab "Export to Excel": the day shown (today or tomorrow), built in memory.

The workbook uses the same saved appointments the calendar shows (``schedule_payload``),
so the file matches the screen. Nothing is stored on the server and phone numbers are never
included. Sheet 1 lists every session in clock order; sheet 2 is the calendar grid
(times down, therapists across) ready to print.
"""

from datetime import date
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from scheduling.slot_config import slot_def

HEADERS = ("Start", "End", "Therapist", "Department", "Child", "Patient ID", "Therapy", "Status", "Centre")
STATUS_LABELS = {
    "PROPOSED": "Proposed",
    "PENDING_CONFIRMATION": "Pending confirmation",
    "CONFIRMED": "Confirmed",
    "COMPLETED": "Completed",
    "NEEDS_RESCHEDULING": "Needs rescheduling",
    "CANCELLED_PATIENT": "Cancelled (parent)",
    "CANCELLED_OTHER": "Cancelled",
    "NO_SHOW": "No show",
}
# Released visits stay in the list (with their status) but are left off the printable grid.
NOT_ON_GRID = {"NEEDS_RESCHEDULING", "CANCELLED_PATIENT", "CANCELLED_OTHER"}
HEADER_FILL = PatternFill("solid", fgColor="DCE6F1")


def schedule_filename(day: date) -> str:
    """schedule_2026-12-16_Wed.xlsx"""
    return f"schedule_{day.isoformat()}_{day:%a}.xlsx"


def _clock(value) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


def build_schedule_workbook(schedule: dict[str, Any], day: date) -> bytes:
    """Build the two-sheet workbook from a one-day ``schedule_payload``."""
    departments = {item["id"]: item.get("zohoDepartment") or item.get("department") or ""
                   for item in schedule.get("therapists", [])}
    rows = []
    for item in schedule.get("appointments", []):
        if item.get("date") != day.isoformat():
            continue
        slot = slot_def(item["slot"])
        rows.append((slot.start_time, slot.end_time, item))
    rows.sort(key=lambda row: (row[0], row[2]["therapistName"] or "", row[2]["patientCode"] or ""))

    book = Workbook()
    sheet = book.active
    sheet.title = "Schedule"
    sheet.append([f"Schedule for {day:%A %d %B %Y}"])
    sheet["A1"].font = Font(bold=True, size=13)
    sheet.append([f"{len(rows)} sessions · "
                  f"{len({row[2]['patientId'] for row in rows})} children · "
                  f"{len({row[2]['therapistId'] for row in rows})} therapists"])
    sheet.append([])
    sheet.append(HEADERS)
    for cell in sheet[4]:
        cell.font, cell.fill = Font(bold=True), HEADER_FILL
    for start, end, item in rows:
        sheet.append([
            _clock(start), _clock(end), item["therapistName"], departments.get(item["therapistId"], ""),
            " ".join(str(item["patientName"] or "").split()), item["patientCode"], item["therapy"],
            STATUS_LABELS.get(item["status"], item["status"]), item["location"],
        ])
    sheet.freeze_panes = "A5"
    if rows:
        sheet.auto_filter.ref = f"A4:{get_column_letter(len(HEADERS))}{len(rows) + 4}"
    for index, width in enumerate((10, 10, 26, 22, 32, 15, 28, 22, 36), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    grid = book.create_sheet("Calendar grid")
    shown = [row for row in rows if row[2]["status"] not in NOT_ON_GRID]
    therapists = sorted({(item["therapistName"] or "", item["therapistId"]) for _, _, item in shown})
    times = sorted({(start, end) for start, end, _ in shown})
    grid.append(["Time", *[name for name, _ in therapists]])
    grid.append(["", *[departments.get(ident, "") for _, ident in therapists]])
    thin = Side(style="thin", color="B7C3D0")
    for row_cells in grid.iter_rows(min_row=1, max_row=2):
        for cell in row_cells:
            cell.font, cell.fill = Font(bold=True), HEADER_FILL
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cells: dict[tuple, list[str]] = {}
    for start, end, item in shown:
        name = " ".join(str(item["patientName"] or "").split())
        cells.setdefault((start, end, item["therapistId"]), []).append(f"{name}\n{item['patientCode']}")
    for start, end in times:
        grid.append([f"{_clock(start)} – {_clock(end)}",
                     *["\n\n".join(cells.get((start, end, ident), [])) for _, ident in therapists]])
    for row_cells in grid.iter_rows(min_row=3):
        for cell in row_cells:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
    grid.freeze_panes = "B3"
    grid.column_dimensions["A"].width = 20
    for index in range(2, len(therapists) + 2):
        grid.column_dimensions[get_column_letter(index)].width = 24
    grid.page_setup.orientation = "landscape"
    grid.sheet_properties.pageSetUpPr.fitToPage = True
    grid.page_setup.fitToWidth = 1
    grid.page_setup.fitToHeight = 0

    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
