"""
THE COUNTER REGISTRY: the only code behind badges.

A badge (an admin row) names a counter key from here, an optional param, and
its tiers. A player earns a tier when the counter's value for them reaches its
threshold. Adding a badge on an existing counter is an admin row; adding a
COUNTER is one function and one entry in ``COUNTERS`` below.

    | key                  | area     | param             | counts                                              |
    |----------------------|----------|-------------------|-----------------------------------------------------|
    | training_sessions    | training | —                 | the player's sessions                               |
    | training_hours       | training | —                 | whole hours of Σ duration_seconds (floor)           |
    | new_bests            | training | —                 | Σ pb_count (new personal bests)                     |
    | longest_streak_weeks | training | —                 | ActivityStreak.longest_weeks (matches + training)   |
    | distinct_exercises   | training | —                 | distinct drills over their session exercises        |
    | category_count       | training | a category key    | Σ SessionSet.count over sets of that category       |
    | category_made        | training | a category key    | Σ SessionSet.made over sets of that category        |
    | programs_completed   | training | —                 | completed ProgramEnrollments (twice = counts twice) |

Every session counter counts only NOT-deleted sessions (a program day
done by a session deleted later stays done, so programs_completed doesn't
look at sessions). Each is ONE aggregate query, and answers 0 when there is
nothing.

Every model is imported INSIDE its function (the ``apps/billing/usage.py``
pattern), so importing this module never imports training or streaks, and
those apps can import badges lazily without a cycle.

``AREAS`` is the label table the client reads (``area`` is the counter's,
never stored on the badge). Only "training" today; "matches" etc. come with
their first counter.
"""

from collections import namedtuple

from django.db.models import Count, Sum

AREAS = {"training": "Training"}

Counter = namedtuple(
    "Counter", ["key", "label", "area", "needs_param", "fn", "check_param"]
)


class UnknownCounter(ValueError):
    """A key that is not in ``COUNTERS`` (or a param-less call to one that needs it)."""


# ---------------------------------------------------------------------------
# the counters: fn(user, param) -> int
# ---------------------------------------------------------------------------

def _live_sessions(user):
    from apps.training.models import TrainingSession

    return TrainingSession.objects.filter(user=user, is_deleted=False)


def _training_sessions(user, param=None) -> int:
    return _live_sessions(user).count()


def _training_hours(user, param=None) -> int:
    total = _live_sessions(user).aggregate(n=Sum("duration_seconds"))["n"] or 0
    return int(total) // 3600


def _new_bests(user, param=None) -> int:
    return int(_live_sessions(user).aggregate(n=Sum("pb_count"))["n"] or 0)


def _longest_streak_weeks(user, param=None) -> int:
    from apps.streaks.models import ActivityStreak

    value = (
        ActivityStreak.objects.filter(user=user)
        .values_list("longest_weeks", flat=True)
        .first()
    )
    return int(value or 0)


def _distinct_exercises(user, param=None) -> int:
    from apps.training.models import SessionExercise

    # aggregate() drops Meta.ordering, so the DISTINCT counts exercises only.
    return int(
        SessionExercise.objects.filter(
            session__user=user, session__is_deleted=False
        ).aggregate(n=Count("exercise_id", distinct=True))["n"] or 0
    )


def _category_sets(user, category_key):
    from apps.training.models import SessionSet

    return SessionSet.objects.filter(
        session_exercise__session__user=user,
        session_exercise__session__is_deleted=False,
        session_exercise__exercise__category__key=category_key,
    )


def _category_count(user, param=None) -> int:
    return int(_category_sets(user, param).aggregate(n=Sum("count"))["n"] or 0)


def _category_made(user, param=None) -> int:
    return int(_category_sets(user, param).aggregate(n=Sum("made"))["n"] or 0)


def _programs_completed(user, param=None) -> int:
    from apps.training.models import ProgramEnrollment

    return ProgramEnrollment.objects.filter(
        user=user, status=ProgramEnrollment.Status.COMPLETED
    ).count()


# ---------------------------------------------------------------------------
# param checks: check(param) -> None, or the sentence the admin shows
# ---------------------------------------------------------------------------

def _check_category(param):
    from apps.training.models import TrainingCategory

    if not TrainingCategory.objects.filter(key=param).exists():
        return f"“{param}” isn't a training category key."
    return None


# ---------------------------------------------------------------------------
# the registry
# ---------------------------------------------------------------------------

def _counter(key, label, fn, *, area="training", needs_param=False, check_param=None):
    return key, Counter(key, label, area, needs_param, fn, check_param)


COUNTERS = dict([
    _counter("training_sessions", "Training sessions", _training_sessions),
    _counter("training_hours", "Hours trained (whole hours)", _training_hours),
    _counter("new_bests", "New personal bests", _new_bests),
    _counter("longest_streak_weeks", "Longest activity streak (weeks)", _longest_streak_weeks),
    _counter("distinct_exercises", "Different drills logged", _distinct_exercises),
    _counter(
        "category_count", "Count logged in a category (param: category key)",
        _category_count, needs_param=True, check_param=_check_category,
    ),
    _counter(
        "category_made", "Made logged in a category (param: category key)",
        _category_made, needs_param=True, check_param=_check_category,
    ),
    _counter("programs_completed", "Programs completed", _programs_completed),
])


def get(counter_key) -> Counter:
    counter = COUNTERS.get(counter_key)
    if counter is None:
        raise UnknownCounter(f"Unknown badge counter: {counter_key!r}.")
    return counter


def value(user, counter_key, param="") -> int:
    """
    The ONE entry point: the counter's value for ``user``. Refuses an unknown
    key, and a counter that needs a param called without one.
    """
    counter = get(counter_key)
    if counter.needs_param and not param:
        raise UnknownCounter(f"The counter {counter_key!r} needs a param.")
    return int(counter.fn(user, param or None))


def choices() -> list:
    """``[(key, "Label (key)")]`` for the admin's Select."""
    return [(key, f"{counter.label} ({key})") for key, counter in COUNTERS.items()]
