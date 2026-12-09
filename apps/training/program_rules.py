"""
THE CROSS-ROW RULES FOR PROGRAMS, in one place. M2M rows (the program's
sports) are set after the save and a program's shape spans many rows, so
``Model.clean()`` can't see them: the admin forms and the import call these.

  1. Every day's routine is an OFFICIAL, PUBLISHED Goatza routine that covers
     ALL the program's sports (``sports.covers_all``: a routine for every
     sport covers anything; a program for every sport needs routines for
     every sport).
  2. A FREE program uses no PRO routine (a Pro program may use either).
  3. Weeks are numbered 1..n, and each week's days ordered 1..n, with no gap;
     a week has at most 7 days.
  4. A program needs at least one day (the import always; the admin once it
     is published, since weeks come before their days there); a PUBLISHED
     one needs at least one day in every week.

"Published" is checked when a day's routine is SET (a new day, or a day
whose routine changes). A routine unpublished LATER is allowed: the day shows
it as removed, and a started program keeps working (logging is never gated).
Rules 1's sports half and 2 are checked against every day whenever the
program's sports or access change.

Every check returns sentences (``[]`` = fine), so the admin and the import
word a refusal the same way.
"""

from apps.training import catalog
from apps.training import sports as sport_rules

MAX_DAYS_PER_WEEK = 7

NOT_OFFICIAL = "“{name}” isn't a Goatza routine: a program day uses an official routine."
NOT_PUBLISHED = "“{name}” isn't published. Publish the routine first."
PRO_IN_FREE = (
    "“{name}” is a Pro routine, and this program is Free. Make the program "
    "Pro, or pick a free routine."
)
SPORTS = (
    "“{name}” doesn't cover every sport of this program. Use routines for those "
    "sports, or change the program's sports."
)
WEEK_GAP = "Weeks must be numbered 1, 2, 3… with no gap."
DAY_GAP = "Week {week}: days must be ordered 1, 2, 3… with no gap."
TOO_MANY_DAYS = f"Week {{week}}: a week has at most {MAX_DAYS_PER_WEEK} days."
NO_DAYS = "A program needs at least one day."
EMPTY_WEEK = "Week {week} has no days. Add one, or remove the week, before publishing."
PROTECTED = (
    "{label} can't be removed: {reason}. Unpublish the program instead, or "
    "add a new day."
)
REASON_COMPLETIONS = "players have completed it"
REASON_CURRENT = "it's a player's current day"


def routine_problems(routine, *, program_access, program_sport_ids, setting=True) -> list:
    """
    What is wrong with ``routine`` as a day of a program with this access and
    these sports. ``setting`` = the routine is being set now (a new day or a
    changed routine), so "published" is checked too.
    """
    problems = []
    name = routine.name
    if not routine.is_official:
        return [NOT_OFFICIAL.format(name=name)]
    if setting and not routine.is_published:
        problems.append(NOT_PUBLISHED.format(name=name))
    if program_access != catalog.PRO and routine.access == catalog.PRO:
        problems.append(PRO_IN_FREE.format(name=name))
    if not sport_rules.covers_all(sport_rules.sport_ids_of(routine), program_sport_ids):
        problems.append(SPORTS.format(name=name))
    return problems


def numbering_problem(numbers, message) -> str | None:
    """``numbers`` must be exactly 1..n (in any order)."""
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        return message
    return None


def shape_problems(weeks, *, published, require_days=None) -> list:
    """
    ``weeks``: ``{week number: [day orders]}``, the program's FINAL shape.
    Weeks 1..n, each week's days 1..n and ≤ 7; a published program has a day
    in every week.

    At least one day: always for the import (a whole program at once); in the
    admin only once published (``require_days`` defaults to ``published``),
    because weeks are saved on the program's page before their days are added
    on the week's own page.
    """
    if require_days is None:
        require_days = published
    problems = []
    problem = numbering_problem(list(weeks), WEEK_GAP)
    if problem:
        problems.append(problem)
    total = 0
    for number in sorted(weeks):
        orders = weeks[number]
        total += len(orders)
        if len(orders) > MAX_DAYS_PER_WEEK:
            problems.append(TOO_MANY_DAYS.format(week=number))
        elif orders:
            problem = numbering_problem(orders, DAY_GAP.format(week=number))
            if problem:
                problems.append(problem)
        elif published:
            problems.append(EMPTY_WEEK.format(week=number))
    if total == 0 and require_days:
        problems.append(NO_DAYS)
    return problems


def protection_reason(day) -> str | None:
    """Why ``day`` (a saved ProgramDay) can't be deleted, or None."""
    if day.pk is None:
        return None
    if day.completions.exists():
        return REASON_COMPLETIONS
    if day.current_enrollments.exists():
        return REASON_CURRENT
    return None


def protected_message(label, reason) -> str:
    return PROTECTED.format(label=label, reason=reason)
