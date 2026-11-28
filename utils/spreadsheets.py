"""
What every .xlsx download shares: text that can never become a formula, the
content type, and column widths.

Used by the applicants export (apps/recruitments/services/
application_export_service.py) and the enquiries export (apps/enquiries/
services/export_service.py). Both files hold minors' contact details; who may
build one, and the audit line, are each view's job.

FORMULA INJECTION. Names, answers, messages and phone numbers are typed by
people outside the org. A spreadsheet treats a cell that starts with ``=`` (or
``+ - @``) as a formula, and openpyxl turns any such string into one on
assignment — so a player called ``=HYPERLINK("http://…","Click")`` would hand
the org a live link. ``write_text`` pins the cell to the string type and sets
Excel's own quote-prefix flag, so it is stored and shown as the text it is.
"""

from openpyxl.utils import get_column_letter

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

# What a spreadsheet reads as the start of a formula. Tab and CR are on the
# OWASP list too: some importers strip them and then see the "=" behind.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Column widths, in characters. Capped so one long answer does not push the
# rest of the sheet off screen; the full text is still in the cell.
MIN_WIDTH = 8
MAX_WIDTH = 50


def safe_text(value):
    """``value`` as plain text — never None, never a formula."""
    if value is None:
        return ""
    return str(value)


def write_text(cell, value):
    """Write outside text so a spreadsheet can only ever show it, not run it."""
    text = safe_text(value)
    cell.value = text
    # openpyxl has already decided "=..." is a formula; this undoes that.
    cell.data_type = "s"
    if text.startswith(FORMULA_PREFIXES):
        cell.quotePrefix = True


def fit_columns(sheet, widths):
    """Each column as wide as its longest value, within MIN..MAX."""
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = (
            max(MIN_WIDTH, min(width + 2, MAX_WIDTH))
        )
