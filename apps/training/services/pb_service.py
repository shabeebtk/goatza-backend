"""
Personal bests: derived from the completed sets, rewritten by the session
service, never by an endpoint.

THE RULES
  * A best is per (exercise, metric, bucket, side). Buckets keep apples with
    apples: "most touches in 30 s" never competes with "in 60 s", the 20 m
    sprint never with the 40 m one; left and right are separate.
  * The best value over the player's completed sets in NOT-deleted sessions,
    max or min per the metric. TIES: the EARLIEST set keeps it (sessions by
    start, then set order) — matching a best is not beating it.
  * A NEW BEST is a key whose best now comes from THIS session's sets AND had
    a previous best (from another session) that was strictly worse. A
    first-ever value sets a baseline silently: a "new best" on every first
    session would be noise.

Constant queries per call (not per exercise): fine for the data sizes here.
"""

from apps.training import catalog
from apps.training.models import PersonalBest, SessionSet


def _better(metric, value, current) -> bool:
    if current is None:
        return True
    if metric["best"] == catalog.MAX:
        return value > current
    return value < current


class PBService:

    @staticmethod
    def recompute(user, exercise_ids, session=None) -> list:
        """
        Rewrite the bests of ``exercise_ids`` and return the new bests
        ``session`` set (the PB shape plus exercise_id, exercise_name and the
        previous value). Marks ``pb_metrics`` on that session's sets.
        """
        exercise_ids = list({value for value in exercise_ids if value})
        if not exercise_ids:
            return []

        sets = list(
            SessionSet.objects
            .filter(
                session_exercise__session__user=user,
                session_exercise__session__is_deleted=False,
                session_exercise__exercise_id__in=exercise_ids,
            )
            .select_related("session_exercise__session")
            .order_by(
                "session_exercise__session__started_at",
                "session_exercise__session__id",
                "session_exercise__order",
                "order",
                "id",
            )
        )

        best = {}     # key → (value, set)
        others = {}   # key → value, over every session but `session`
        for set_row in sets:
            row = set_row.session_exercise
            spec = catalog.MEASURES.get(row.measure)
            if spec is None:
                continue
            in_session = session is not None and row.session_id == session.id
            for metric in spec["pb_metrics"]:
                value = catalog.pb_value(metric, set_row)
                if value is None:
                    continue
                key = (row.exercise_id, metric["key"], catalog.bucket_of(metric, set_row), set_row.side)
                current = best.get(key)
                if _better(metric, value, current[0] if current else None):
                    best[key] = (value, set_row)
                if not in_session and _better(metric, value, others.get(key)):
                    others[key] = value

        PersonalBest.objects.filter(user=user, exercise_id__in=exercise_ids).delete()
        PersonalBest.objects.bulk_create([
            PersonalBest(
                user=user, exercise_id=key[0], metric=key[1], bucket=key[2],
                side=key[3], value=value, session_set=set_row,
                achieved_on=set_row.session_exercise.session.local_date,
            )
            for key, (value, set_row) in best.items()
        ])

        if session is None:
            return []

        new_bests = []
        marked = {}
        for key, (value, set_row) in best.items():
            row = set_row.session_exercise
            if row.session_id != session.id:
                continue
            previous = others.get(key)
            if previous is None:
                continue  # a first value: a baseline, never a "new best"
            metric = catalog.find_metric(row.measure, key[1])
            if not _better(metric, value, previous):
                continue
            marked.setdefault(set_row.id, (set_row, []))[1].append(key[1])
            new_bests.append({
                "exercise_id": str(row.exercise_id),
                "exercise_name": row.name,
                "metric": key[1],
                "label": catalog.metric_label(metric, key[2]),
                "field": metric["field"],
                "value": catalog.number(value),
                "previous": catalog.number(previous),
                "bucket": key[2],
                "side": key[3],
            })

        if marked:
            rows = []
            for set_row, metrics in marked.values():
                set_row.pb_metrics = sorted(set(metrics))
                rows.append(set_row)
            SessionSet.objects.bulk_update(rows, ["pb_metrics"])
        return new_bests
