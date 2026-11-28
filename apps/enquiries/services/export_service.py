"""
The enquiries spreadsheet an org downloads — one .xlsx, at most 5,000 rows.

THIS FILE HOLDS FAMILIES' CONTACT DETAILS, often a child's name and age with a
parent's phone. Who may build one (``enquiries.manage``, then
``org.enquiry_tools``) is the view's job, and the audit line it writes is the
only trail; this module only turns rows the caller already chose into bytes,
and logs nothing.

EVERY CELL goes through ``utils.spreadsheets.write_text`` — the applicants
export's rule: pinned to the string type, with Excel's quote-prefix flag on
anything that starts like a formula, so a parent who typed ``=HYPERLINK(…)``
into the message box hands nobody a live link.

Times are Asia/Kolkata, written the way the applicants file writes them
("12 Oct 2026, 4:05 PM").
"""

import io
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Font

from apps.enquiries.models import Enquiry
from utils.spreadsheets import fit_columns, safe_text, write_text
from utils.transactional_emails import format_date

IST = ZoneInfo("Asia/Kolkata")
SHEET_TITLE = "Enquiries"

_FOR_WHOM = {Enquiry.ForWhom.CHILD: "Child", Enquiry.ForWhom.SELF: "Self"}


def _when(value):
    """ "12 Oct 2026, 4:05 PM" in IST, or blank."""
    if value is None:
        return ""
    local = value.astimezone(IST)
    hour = local.hour % 12 or 12
    meridiem = "AM" if local.hour < 12 else "PM"
    return f"{format_date(local)}, {hour}:{local.minute:02d} {meridiem}"


def _member_name(member):
    if member is None:
        return ""
    profile = getattr(member.user, "profile", None)
    return getattr(profile, "name", "") or member.user.username or ""


def _yes_no(value):
    return "Yes" if value else "No"


# (header, getter) in the order the file shows them.
COLUMNS = (
    ("Received", lambda e: _when(e.created_at)),
    ("Status", lambda e: e.get_status_display()),
    ("For", lambda e: _FOR_WHOM.get(e.for_whom, "")),
    ("Player name", lambda e: e.player_name),
    ("Age", lambda e: e.player_age),
    ("Parent or guardian", lambda e: e.guardian_name),
    ("Phone", lambda e: e.phone),
    ("WhatsApp", lambda e: _yes_no(e.phone_is_whatsapp)),
    ("Email", lambda e: e.email),
    ("Program", lambda e: e.program_name),
    ("Branch", lambda e: e.location_name),
    ("Best time", lambda e: e.get_best_time_display() if e.best_time else ""),
    ("Message", lambda e: e.message),
    ("Team notes", lambda e: e.notes),
    ("Status changed", lambda e: _when(e.status_changed_at)),
    ("Changed by", lambda e: _member_name(e.status_changed_by)),
    ("Follow-up", lambda e: _when(e.follow_up_at)),
)

HEADERS = tuple(header for header, _ in COLUMNS)


def build_enquiries_workbook(enquiries):
    """
    The .xlsx for ``enquiries`` (already filtered, ordered and capped by the
    caller, with ``status_changed_by`` / ``follow_up_by`` → user → profile
    joined). Bytes.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_TITLE

    widths = [len(header) for header in HEADERS]
    for index, header in enumerate(HEADERS, start=1):
        cell = sheet.cell(row=1, column=index)
        write_text(cell, header)
        cell.font = Font(bold=True)

    phone_column = HEADERS.index("Phone") + 1
    for row, enquiry in enumerate(enquiries, start=2):
        for index, (_, getter) in enumerate(COLUMNS, start=1):
            value = getter(enquiry)
            write_text(sheet.cell(row=row, column=index), value)
            widths[index - 1] = max(widths[index - 1], len(safe_text(value)))
        # A phone is an identifier, not a number: formatted as text so Excel
        # leaves a leading + alone.
        sheet.cell(row=row, column=phone_column).number_format = "@"

    fit_columns(sheet, widths)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
