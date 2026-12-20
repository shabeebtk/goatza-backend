"""
THE COUNTER REGISTRY: the only code behind badges and challenges.

A badge (an admin row) names a counter key from here, an optional param, and
its tiers. A player earns a tier when the counter's value for them reaches its
threshold. Adding a badge on an existing counter is an admin row; adding a
COUNTER is one function and one entry in ``COUNTERS`` below.

    | key                  | area       | param            | window | counts                                              |
    |----------------------|------------|------------------|--------|-----------------------------------------------------|
    | training_sessions    | training   | —                | yes    | the player's sessions                               |
    | training_hours       | training   | —                | yes    | whole hours of Σ duration_seconds (floor)           |
    | new_bests            | training   | —                | yes    | Σ pb_count (new personal bests)                     |
    | longest_streak_weeks | training   | —                | no     | ActivityStreak.longest_weeks (matches + training)   |
    | distinct_exercises   | training   | —                | yes    | distinct drills over their session exercises        |
    | category_count       | training   | a category key   | yes    | Σ SessionSet.count over sets of that category       |
    | category_made        | training   | a category key   | yes    | Σ SessionSet.made over sets of that category        |
    | programs_completed   | training   | —                | no     | completed ProgramEnrollments (twice = counts twice) |
    | matches_played       | matches    | —                | yes    | played Match diary entries                          |
    | match_goals          | matches    | —                | yes    | Σ their Goals stat                                  |
    | match_assists        | matches    | —                | yes    | Σ their Assists stat                                |
    | hat_tricks           | matches    | —                | yes    | matches with 3 or more goals                        |
    | clean_sheets         | matches    | —                | yes    | nothing conceded, as a goalkeeper or defender       |
    | player_of_match      | matches    | —                | yes    | matches marked player of the match                  |
    | challenge_completed  | challenges | a challenge slug | no     | 1 when they completed that challenge, else 0        |

Every session counter counts only NOT-deleted sessions (a program day
done by a session deleted later stays done, so programs_completed doesn't
look at sessions). Each is ONE aggregate query, and answers 0 when there is
nothing.

The match counters count only PLAYED, not deleted diary entries, and their
window is the MATCH DATE. What a hat-trick and a clean sheet are is
``apps/matches/rules.py``, shared with the diary itself.

THE WINDOW. A ``windowable`` counter also takes ``start`` / ``end``: bounds
on the session's ``local_date`` (the player's own calendar day), both ends
inclusive, either ignored when None. That is what a challenge counts ("12
sessions from 1 to 31 January"). A window on a counter that isn't windowable
(a streak, a program, a challenge) raises ``ValueError``; no window at all is
all time, exactly as before.

``many`` (optional) answers several params in ONE query: ``many(user,
params) -> {param: value}``. ``batch_values`` uses it, so a page or an
evaluation with a badge per challenge still runs one query for all of them.

Every model is imported INSIDE its function (the ``apps/billing/usage.py``
pattern), so importing this module never imports training or streaks, and
those apps can import badges lazily without a cycle.

``AREAS`` is the label table the client reads (``area`` is the counter's,
never stored on the badge), in the order the badges page shows them.
"""

from collections import namedtuple

from django.db.models import Count, Sum

AREAS = {"training": "Training", "matches": "Matches", "challenges": "Challenges"}

CHALLENGE_COMPLETED = "challenge_completed"

Counter = namedtuple(
    "Counter",
    ["key", "label", "area", "needs_param", "fn", "check_param", "windowable", "many"],
    defaults=(False, None),
)


# What a saved match can move: the diary's own counters and the shared streak.
MATCH_COUNTERS = (
    "longest_streak_weeks", "matches_played", "match_goals", "match_assists",
    "hat_tricks", "clean_sheets", "player_of_match",
)


class UnknownCounter(ValueError):
    """A key that is not in ``COUNTERS`` (or a param-less call to one that needs it)."""


class NotWindowable(ValueError):
    """A window (``start`` / ``end``) on a counter that counts all time only."""


# ---------------------------------------------------------------------------
# the counters: fn(user, param, start=None, end=None) -> int
# ---------------------------------------------------------------------------

def _window(queryset, prefix, start, end):
    """``local_date`` bounds through ``prefix`` (the path to the session), inclusive."""
    if start is not None:
        queryset = queryset.filter(**{f"{prefix}local_date__gte": start})
    if end is not None:
        queryset = queryset.filter(**{f"{prefix}local_date__lte": end})
    return queryset


def _live_sessions(user, start=None, end=None):
    from apps.training.models import TrainingSession

    return _window(
        TrainingSession.objects.filter(user=user, is_deleted=False), "", start, end
    )


def _training_sessions(user, param=None, start=None, end=None) -> int:
    return _live_sessions(user, start, end).count()


def _training_hours(user, param=None, start=None, end=None) -> int:
    total = _live_sessions(user, start, end).aggregate(n=Sum("duration_seconds"))["n"] or 0
    return int(total) // 3600


def _new_bests(user, param=None, start=None, end=None) -> int:
    return int(_live_sessions(user, start, end).aggregate(n=Sum("pb_count"))["n"] or 0)


def _longest_streak_weeks(user, param=None, start=None, end=None) -> int:
    from apps.streaks.models import ActivityStreak

    value = (
        ActivityStreak.objects.filter(user=user)
        .values_list("longest_weeks", flat=True)
        .first()
    )
    return int(value or 0)


def _distinct_exercises(user, param=None, start=None, end=None) -> int:
    from apps.training.models import SessionExercise

    rows = _window(
        SessionExercise.objects.filter(session__user=user, session__is_deleted=False),
        "session__", start, end,
    )
    # aggregate() drops Meta.ordering, so the DISTINCT counts exercises only.
    return int(rows.aggregate(n=Count("exercise_id", distinct=True))["n"] or 0)


def _category_sets(user, category_key, start=None, end=None):
    from apps.training.models import SessionSet

    return _window(
        SessionSet.objects.filter(
            session_exercise__session__user=user,
            session_exercise__session__is_deleted=False,
            session_exercise__exercise__category__key=category_key,
        ),
        "session_exercise__session__", start, end,
    )


def _category_count(user, param=None, start=None, end=None) -> int:
    return int(_category_sets(user, param, start, end).aggregate(n=Sum("count"))["n"] or 0)


def _category_made(user, param=None, start=None, end=None) -> int:
    return int(_category_sets(user, param, start, end).aggregate(n=Sum("made"))["n"] or 0)


def _programs_completed(user, param=None, start=None, end=None) -> int:
    from apps.training.models import ProgramEnrollment

    return ProgramEnrollment.objects.filter(
        user=user, status=ProgramEnrollment.Status.COMPLETED
    ).count()


def _live_matches(user, start=None, end=None):
    from apps.matches.models import MatchEntry

    queryset = MatchEntry.objects.filter(
        user=user, status=MatchEntry.Status.PLAYED, is_deleted=False,
    )
    if start is not None:
        queryset = queryset.filter(date__gte=start)
    if end is not None:
        queryset = queryset.filter(date__lte=end)
    return queryset


def _matches_played(user, param=None, start=None, end=None) -> int:
    return _live_matches(user, start, end).count()


def _match_stat_total(user, name, start, end) -> int:
    rows = _live_matches(user, start, end).filter(
        stats__stat_field__name__iexact=name
    )
    return int(rows.aggregate(n=Sum("stats__value"))["n"] or 0)


def _match_goals(user, param=None, start=None, end=None) -> int:
    from apps.matches.rules import GOALS_STAT

    return _match_stat_total(user, GOALS_STAT, start, end)


def _match_assists(user, param=None, start=None, end=None) -> int:
    from apps.matches.rules import ASSISTS_STAT

    return _match_stat_total(user, ASSISTS_STAT, start, end)


def _hat_tricks(user, param=None, start=None, end=None) -> int:
    from apps.matches.rules import hat_trick_exists

    return _live_matches(user, start, end).filter(hat_trick_exists()).count()


def _clean_sheets(user, param=None, start=None, end=None) -> int:
    from apps.matches.rules import clean_sheet_q

    return _live_matches(user, start, end).filter(clean_sheet_q()).count()


def _player_of_match(user, param=None, start=None, end=None) -> int:
    return _live_matches(user, start, end).filter(is_player_of_match=True).count()


def _challenge_completed(user, param=None, start=None, end=None) -> int:
    from apps.badges.models import ChallengeEntry

    return int(
        ChallengeEntry.objects.filter(
            user=user, challenge__slug=param, completed_at__isnull=False
        ).exists()
    )


def _challenges_completed_many(user, params) -> dict:
    """{slug: 1 or 0} for every slug in ``params``: one query."""
    from apps.badges.models import ChallengeEntry

    done = set(
        ChallengeEntry.objects.filter(
            user=user, challenge__slug__in=list(params), completed_at__isnull=False
        ).values_list("challenge__slug", flat=True)
    )
    return {param: int(param in done) for param in params}


# ---------------------------------------------------------------------------
# param checks: check(param) -> None, or the sentence the admin shows
# ---------------------------------------------------------------------------

def _check_category(param):
    from apps.training.models import TrainingCategory

    if not TrainingCategory.objects.filter(key=param).exists():
        return f"“{param}” isn't a training category key."
    return None


def _check_challenge(param):
    from apps.badges.models import Challenge

    if not Challenge.objects.filter(slug=param).exists():
        return f"“{param}” isn't a challenge."
    return None


# ---------------------------------------------------------------------------
# the registry
# ---------------------------------------------------------------------------

def _counter(key, label, fn, *, area="training", needs_param=False, check_param=None,
             windowable=False, many=None):
    return key, Counter(key, label, area, needs_param, fn, check_param, windowable, many)


COUNTERS = dict([
    _counter("training_sessions", "Training sessions", _training_sessions, windowable=True),
    _counter("training_hours", "Hours trained (whole hours)", _training_hours, windowable=True),
    _counter("new_bests", "New personal bests", _new_bests, windowable=True),
    _counter("longest_streak_weeks", "Longest activity streak (weeks)", _longest_streak_weeks),
    _counter(
        "distinct_exercises", "Different drills logged", _distinct_exercises, windowable=True,
    ),
    _counter(
        "category_count", "Count logged in a category (param: category key)",
        _category_count, needs_param=True, check_param=_check_category, windowable=True,
    ),
    _counter(
        "category_made", "Made logged in a category (param: category key)",
        _category_made, needs_param=True, check_param=_check_category, windowable=True,
    ),
    _counter("programs_completed", "Programs completed", _programs_completed),
    _counter(
        "matches_played", "Matches played", _matches_played, area="matches", windowable=True,
    ),
    _counter(
        "match_goals", "Goals scored in matches", _match_goals, area="matches", windowable=True,
    ),
    _counter(
        "match_assists", "Assists in matches", _match_assists, area="matches", windowable=True,
    ),
    _counter(
        "hat_tricks", "Hat-tricks", _hat_tricks, area="matches", windowable=True,
    ),
    _counter(
        "clean_sheets", "Clean sheets (goalkeepers and defenders)",
        _clean_sheets, area="matches", windowable=True,
    ),
    _counter(
        "player_of_match", "Player of the match awards",
        _player_of_match, area="matches", windowable=True,
    ),
    _counter(
        CHALLENGE_COMPLETED, "Challenge completed (param: challenge slug)",
        _challenge_completed, area="challenges", needs_param=True,
        check_param=_check_challenge, many=_challenges_completed_many,
    ),
])


def get(counter_key) -> Counter:
    counter = COUNTERS.get(counter_key)
    if counter is None:
        raise UnknownCounter(f"Unknown badge counter: {counter_key!r}.")
    return counter


def value(user, counter_key, param="", start=None, end=None) -> int:
    """
    The ONE entry point: the counter's value for ``user``, all time, or over
    the ``local_date`` window ``start``..``end`` (inclusive) for a windowable
    counter. Refuses an unknown key, a counter that needs a param called
    without one, and a window on a counter that isn't windowable.
    """
    counter = get(counter_key)
    if counter.needs_param and not param:
        raise UnknownCounter(f"The counter {counter_key!r} needs a param.")
    if (start is not None or end is not None) and not counter.windowable:
        raise NotWindowable(f"The counter {counter_key!r} counts all time only.")
    return int(counter.fn(user, param or None, start, end))


def batch_values(user, pairs) -> dict:
    """
    ``{(key, param): value}`` (all time) for the pairs whose counter answers
    many params in one query (``many``): one query per such counter. Every
    other pair is left out, for the caller to compute with :func:`value`.
    """
    wanted = {}
    for key, param in pairs:
        counter = COUNTERS.get(key)
        if counter is not None and counter.many is not None and param:
            wanted.setdefault(key, set()).add(param)
    found = {}
    for key, params in wanted.items():
        for param, number in COUNTERS[key].many(user, params).items():
            found[(key, param)] = int(number)
    return found


def choices(*, windowable=None, exclude=()) -> list:
    """
    ``[(key, "Label (key)")]`` for an admin Select: only the windowable
    counters when ``windowable`` is True (a challenge's), without ``exclude``.
    """
    return [
        (key, f"{counter.label} ({key})")
        for key, counter in COUNTERS.items()
        if key not in exclude and (windowable is None or counter.windowable == windowable)
    ]
