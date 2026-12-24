"""
Payloads for /training/, built by plain functions (the scouting style).

Numbers are JSON NUMBERS, never strings: weight_kg 62.5, seconds 12.43, a PB
value 48 (``catalog.number``). The frontend does arithmetic on them and
formats them into the player's units with the ``field`` alone. Dates are
"YYYY-MM-DD"; instants are ISO 8601 (DRF's encoder).

Every personal best, in any payload, is
``{metric, label, field, value, bucket, side}`` (+ ``achieved_on`` and
``session_id`` where listed): ``label`` is ``metric_label`` with the bucket
("Most in 30s"), ``field`` is the FIELDS key the value is in, or
``volume_kg`` for best_set.

Functions read prefetched relations where the selectors set them up
(``active_media`` on an exercise, ``sports`` / ``equipment``), so a page costs
a constant number of queries.
"""

from apps.training import catalog

SET_FIELDS = ("reps", "weight_kg", "seconds", "count", "distance_m", "made", "attempts", "rounds")


def _date(value):
    return value.isoformat() if value else None


def _time_hhmm(value):
    return value.strftime("%H:%M") if value else None


# ---------------------------------------------------------------------------
# personal bests
# ---------------------------------------------------------------------------

def pb_payload(measure_key, metric_key, bucket, side, value, *, achieved_on=None,
               session_id=None, with_meta=False):
    metric = catalog.find_metric(measure_key, metric_key)
    if metric is None:
        return None
    payload = {
        "metric": metric_key,
        "label": catalog.metric_label(metric, bucket),
        "field": metric["field"],
        "value": catalog.number(value),
        "bucket": bucket,
        "side": side,
    }
    if with_meta:
        payload["achieved_on"] = _date(achieved_on)
        payload["session_id"] = str(session_id) if session_id else None
    return payload


def personal_best(best, measure_key, with_meta=True):
    """A PersonalBest row (``session_set__session_exercise`` selected)."""
    session_id = None
    if with_meta:
        session_id = best.session_set.session_exercise.session_id
    return pb_payload(
        measure_key, best.metric, best.bucket, best.side, best.value,
        achieved_on=best.achieved_on, session_id=session_id, with_meta=with_meta,
    )


def primary_best(exercise, bests, recent_set):
    """
    The exercise's primary PB: the measure's FIRST metric, in the bucket of
    the player's most recent set, side "" — or for a per-side exercise the
    better of left and right. None when there is nothing.
    """
    metrics = catalog.MEASURES.get(exercise.measure, {}).get("pb_metrics") or ()
    if not metrics or not bests:
        return None
    metric = metrics[0]
    bucket = catalog.bucket_of(metric, recent_set) if recent_set is not None else None

    candidates = [
        best for best in bests
        if best.metric == metric["key"] and (bucket is None or best.bucket == bucket)
    ]
    if exercise.per_side:
        candidates = [best for best in candidates if best.side in ("left", "right")] or candidates
    else:
        candidates = [best for best in candidates if best.side == ""] or candidates
    if not candidates:
        return None

    pick = max if metric["best"] == catalog.MAX else min
    best = pick(candidates, key=lambda row: row.value)
    return pb_payload(exercise.measure, best.metric, best.bucket, best.side, best.value)


# ---------------------------------------------------------------------------
# exercises
# ---------------------------------------------------------------------------

def _active_media(exercise):
    media = getattr(exercise, "active_media", None)
    if media is None:
        media = [row for row in exercise.media.all() if row.is_active]
    return media


def exercise_thumb(exercise):
    """
    The first active video's or animation's poster, else the first image,
    else the first YouTube clip's hqdefault, else None.
    """
    media = _active_media(exercise)
    for row in media:
        if row.kind in ("video", "animation") and row.poster_url:
            return row.poster_url
    for row in media:
        if row.kind == "image" and row.file_url:
            return row.file_url
    for row in media:
        if row.kind == "youtube" and row.youtube_id:
            return f"https://i.ytimg.com/vi/{row.youtube_id}/hqdefault.jpg"
    return None


def exercise_defaults(exercise) -> dict:
    return {
        "sets": exercise.default_sets,
        "reps": exercise.default_reps,
        "seconds": catalog.number(exercise.default_seconds),
        "count": exercise.default_count,
        "distance_m": exercise.default_distance_m,
        "attempts": exercise.default_attempts,
        "weight_kg": catalog.number(exercise.default_weight_kg),
        "rest_seconds": exercise.default_rest_seconds,
    }


def is_locked(exercise, has_pro) -> bool:
    return exercise.access == catalog.PRO and not has_pro


def exercise_item(exercise, *, has_pro, pb=None) -> dict:
    kinds = []
    for row in _active_media(exercise):
        if row.kind not in kinds:
            kinds.append(row.kind)
    category = exercise.category
    return {
        "id": str(exercise.id),
        "slug": exercise.slug,
        "name": exercise.name,
        "sport_ids": sorted(str(sport.id) for sport in exercise.sports.all()),
        "category": {"key": category.key, "name": category.name, "icon": category.icon},
        "level": exercise.level,
        "measure": exercise.measure,
        "per_side": exercise.per_side,
        "spaces": list(exercise.spaces or []),
        "equipment": [item.key for item in exercise.equipment.all()],
        "needs_partner": exercise.needs_partner,
        "access": exercise.access,
        "locked": is_locked(exercise, has_pro),
        "is_custom": exercise.is_custom,
        "thumb_url": exercise_thumb(exercise),
        "media_kinds": kinds,
        "defaults": exercise_defaults(exercise),
        "pb": pb,
    }


def media_payload(row) -> dict:
    url = row.file_url or None
    if row.kind == "youtube":
        url = f"https://www.youtube.com/watch?v={row.youtube_id}"
    return {
        "id": str(row.id),
        "kind": row.kind,
        "label": row.label,
        "url": url,
        "poster_url": row.poster_url or None,
        "youtube_id": row.youtube_id or None,
        "start_seconds": row.start_seconds if row.kind == "youtube" else None,
        "end_seconds": row.end_seconds,
        "credit": row.credit,
        "source_url": row.source_url or None,
        "duration_seconds": catalog.number(row.duration_seconds),
        "width": row.width,
        "height": row.height,
        # Only an animation row reads the column: a list defers it, so touching
        # it for another kind would cost a query per row.
        "animation": row.animation if row.kind == "animation" else None,
        # Switched off: only staff are ever sent one (``visible_exercise``).
        "draft": not row.is_active,
    }


def set_values(row) -> dict:
    """``{order, side, reps … rounds}`` of a SessionSet, numbers as numbers."""
    payload = {"order": row.order, "side": row.side}
    for field in SET_FIELDS:
        payload[field] = catalog.number(getattr(row, field))
    return payload


def exercise_detail(exercise, *, has_pro, pb, pbs, last) -> dict:
    payload = exercise_item(exercise, has_pro=has_pro, pb=pb)
    payload["summary"] = exercise.summary
    if payload["locked"]:
        payload.update({
            "steps": [], "cues": [], "mistakes": [], "focus": [], "positions": [],
            "easier": None, "harder": None, "media": [], "pbs": pbs, "last": last,
        })
        return payload

    def _variant(other):
        if other is None or other.is_deleted or (other.owner_id is None and not other.is_published):
            return None
        return {"id": str(other.id), "name": other.name}

    payload.update({
        "steps": list(exercise.steps or []),
        "cues": list(exercise.cues or []),
        "mistakes": list(exercise.mistakes or []),
        "focus": list(exercise.focus or []),
        "positions": [position.name for position in exercise.positions.all()],
        "easier": _variant(exercise.easier),
        "harder": _variant(exercise.harder),
        "media": [
            media_payload(row)
            for row in [*_active_media(exercise), *getattr(exercise, "draft_media", [])]
        ],
        "pbs": pbs,
        "last": last,
    })
    return payload


# ---------------------------------------------------------------------------
# routines
# ---------------------------------------------------------------------------

DEFAULT_WORK_SECONDS = 40


def estimated_minutes(items) -> int:
    """
    Per item: sets × (work + rest), where work is the seconds target if any,
    else 40 s; plus 10% for changeovers; rounded to the nearest 5 minutes, at
    least 5. ``items`` are RoutineItems (or anything with sets, seconds,
    rest_seconds).
    """
    total = 0.0
    for item in items:
        work = float(item.seconds) if item.seconds else DEFAULT_WORK_SECONDS
        total += item.sets * (work + item.rest_seconds)
    minutes = total * 1.1 / 60
    rounded = int(minutes / 5 + 0.5) * 5
    return max(5, rounded)


def _routine_items(routine):
    items = getattr(routine, "ordered_items", None)
    if items is None:
        items = list(routine.items.all())
    return items


def routine_spaces(items) -> list:
    """
    Where EVERY exercise in it can be done: the intersection of their spaces
    (an exercise with no spaces listed fits anywhere).
    """
    allowed = set(catalog.SPACE_KEYS)
    for item in items:
        spaces = set(item.exercise.spaces or [])
        if spaces:
            allowed &= spaces
    return [key for key, _ in catalog.SPACES if key in allowed]


def routine_equipment(items) -> list:
    """The union of the exercises' equipment, in first-seen order."""
    keys = []
    for item in items:
        for equipment in item.exercise.equipment.all():
            if equipment.key not in keys:
                keys.append(equipment.key)
    return keys


def routine_locked(routine, has_pro) -> bool:
    return routine.is_official and routine.access == catalog.PRO and not has_pro


def routine_item(routine, *, has_pro) -> dict:
    items = _routine_items(routine)
    first = items[0].exercise if items else None
    return {
        "id": str(routine.id),
        "name": routine.name,
        "description": routine.description,
        "sport_ids": sorted(str(sport.id) for sport in routine.sports.all()),
        "focus": routine.focus,
        "level": routine.level,
        "access": routine.access,
        "locked": routine_locked(routine, has_pro),
        "is_official": routine.is_official,
        "folder": routine.folder,
        "exercises_count": len(items),
        "estimated_minutes": estimated_minutes(items),
        "equipment": routine_equipment(items),
        "spaces": routine_spaces(items),
        "last_used_at": routine.last_used_at,
        "updated_at": routine.updated_at,
        "preview": [item.exercise.name for item in items[:4]],
        "thumb_url": exercise_thumb(first) if first is not None else None,
    }


def exercise_available(exercise, user) -> bool:
    if exercise.is_deleted:
        return False
    if exercise.owner_id is None:
        return exercise.is_published
    return exercise.owner_id == user.id


def routine_detail(routine, *, user, has_pro) -> dict:
    payload = routine_item(routine, has_pro=has_pro)
    items = []
    for item in _routine_items(routine):
        exercise = item.exercise
        items.append({
            "id": str(item.id),
            "exercise": {
                "id": str(exercise.id),
                "name": exercise.name,
                "measure": exercise.measure,
                "per_side": exercise.per_side,
                "category_key": exercise.category.key,
                "thumb_url": exercise_thumb(exercise),
                "locked": is_locked(exercise, has_pro),
                "available": exercise_available(exercise, user),
            },
            "order": item.order,
            "group": item.group,
            "sets": item.sets,
            "reps": item.reps,
            "seconds": catalog.number(item.seconds),
            "count": item.count,
            "distance_m": item.distance_m,
            "attempts": item.attempts,
            "weight_kg": catalog.number(item.weight_kg),
            "rest_seconds": item.rest_seconds,
            "notes": item.notes,
        })
    payload["items"] = items
    return payload


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------

def _session_exercises(session):
    rows = getattr(session, "ordered_exercises", None)
    if rows is None:
        rows = list(session.exercises.all())
    return rows


def session_item(session) -> dict:
    rows = _session_exercises(session)
    return {
        "id": str(session.id),
        "name": session.name,
        "local_date": _date(session.local_date),
        "started_at": session.started_at,
        "duration_seconds": session.duration_seconds,
        "stats": session.stats or {},
        "pb_count": session.pb_count,
        "exercises_count": len(rows),
        "preview": [row.name for row in rows[:3]],
        "sport_id": str(session.sport_id) if session.sport_id else None,
        "source": session.source,
        "feel": session.feel,
    }


def session_detail(session, *, user) -> dict:
    payload = session_item(session)
    payload.update({
        "ended_at": session.ended_at,
        "timezone": session.timezone,
        "notes": session.notes,
        "routine_id": str(session.routine_id) if session.routine_id else None,
    })
    exercises = []
    for row in _session_exercises(session):
        exercise = row.exercise
        sets = []
        for set_row in row.sets.all():
            values = set_values(set_row)
            values["id"] = str(set_row.id)
            values["target"] = set_row.target
            values["pb_metrics"] = list(set_row.pb_metrics or [])
            sets.append(values)
        exercises.append({
            "id": str(row.id),
            "exercise": {
                "id": str(exercise.id),
                "name": exercise.name,
                "measure": exercise.measure,
                "per_side": exercise.per_side,
                "category_key": exercise.category.key,
                "thumb_url": exercise_thumb(exercise),
                "is_custom": exercise.is_custom,
                "available": exercise_available(exercise, user),
            },
            "name": row.name,
            "measure": row.measure,
            "per_side": row.per_side,
            "order": row.order,
            "group": row.group,
            "notes": row.notes,
            "sets": sets,
        })
    payload["exercises"] = exercises
    return payload


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def settings_payload(settings) -> dict:
    return {
        "goals": sorted(goal.key for goal in settings.goals.all()),
        "spaces": list(settings.spaces or []),
        "equipment": sorted(item.key for item in settings.equipment.all()),
        "weekly_goal": settings.weekly_goal,
        "session_minutes": settings.session_minutes,
        "season_phase": settings.season_phase,
        "units_weight": settings.units_weight,
        "units_distance": settings.units_distance,
        "rest_default_seconds": settings.rest_default_seconds,
        "sound": settings.sound,
        "vibration": settings.vibration,
        "voice_countdown": settings.voice_countdown,
        "reminders_enabled": settings.reminders_enabled,
        "reminder_days": list(settings.reminder_days or []),
        "reminder_time": _time_hhmm(settings.reminder_time),
        "timezone": settings.timezone,
        "streak_nudge": settings.streak_nudge,
        "show_on_profile": settings.show_on_profile,
        "onboarded": settings.onboarded_at is not None,
        "next_reminder_at": settings.next_reminder_at,
    }
