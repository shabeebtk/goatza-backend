"""
Training: a player's own drills, routines and sessions.

  * The LIBRARY is Goatza's exercises (``Exercise.owner`` null) plus the
    player's own CUSTOM exercises (owner set, private to them).
  * A ROUTINE is a saved plan: Goatza's official ones (owner null) or the
    player's own.
  * A SESSION is one workout the phone ran (or the player logged after); the
    server receives it once, finished, and keeps its own snapshot of every
    exercise name and measure.
  * PERSONAL BESTS are derived from the sessions and never written by an
    endpoint.
  * A PROGRAM is Goatza's multi-week plan (weeks of days, a routine each);
    a player follows one at a time (``ProgramEnrollment``), self-paced,
    through ``ProgramService``.

Sports are a list everywhere (``apps/training/sports.py``). The measures, the
set fields and every range live in ``apps/training/catalog.py``.

Every model's ``save()`` runs ``full_clean()`` (``CleanOnSave``), so a shell
edit is held to the admin form's rules. ``clean()`` raises plain sentences:
several fields are read-only in the admin, and Django answers 500 to an error
on a field the form does not have. Rows the services write in bulk (session
exercises, sets, personal bests) are validated by the services through the
catalog before ``bulk_create``.
"""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone as django_timezone

from apps.sports.models import Sport, SportPosition
from apps.training import catalog
from apps.training.animation import validate_animation
from shared.models import BaseUUIDModel

YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

YOUTUBE_ON_PRO_MESSAGE = (
    "YouTube clips can't be on a Pro drill: YouTube's rules don't allow "
    "charging to watch embedded videos. Upload the clip, or make the drill free."
)

LEVEL_CHOICES = list(catalog.LEVELS)
ACCESS_CHOICES = list(catalog.ACCESS)
MEASURE_CHOICES = [(key, row["label"]) for key, row in catalog.MEASURES.items()]


def timezone_loads(name) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return False


def _check_text_list(value, label, maximum, item_max):
    if not isinstance(value, list):
        raise ValidationError(f"{label} must be a list.")
    if len(value) > maximum:
        raise ValidationError(f"{label}: at most {maximum}.")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(f"{label}: every item must be text.")
        if len(item) > item_max:
            raise ValidationError(
                f"{label}: each item can be at most {item_max} characters."
            )


def _check_spaces(value):
    if not isinstance(value, list):
        raise ValidationError("Spaces must be a list.")
    unknown = [item for item in value if item not in catalog.SPACE_KEYS]
    if unknown:
        raise ValidationError(f"Unknown space: {unknown[0]}.")
    if len(set(value)) != len(value):
        raise ValidationError("A space is listed twice.")


def _check_name(name, label="Name"):
    name = (name or "").strip()
    if len(name) < 2 or len(name) > 80:
        raise ValidationError(f"{label} must be 2–80 characters.")


class CleanOnSave(models.Model):
    """
    ``save()`` runs ``full_clean()``. ``CLEAN_UNIQUE = False`` skips the
    unique and constraint checks for a model whose race the DATABASE settles
    (the session's client_id): a check-then-insert would turn the loser's
    IntegrityError into a ValidationError the service can't tell apart.
    """

    CLEAN_UNIQUE = True

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean(
            validate_unique=self.CLEAN_UNIQUE,
            validate_constraints=self.CLEAN_UNIQUE,
        )
        super().save(*args, **kwargs)


# ===========================================================================
# the admin catalogs
# ===========================================================================

class TrainingCategory(CleanOnSave, BaseUUIDModel):
    key = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=60)
    icon = models.CharField(max_length=60, blank=True, help_text="An Iconify name, e.g. mdi:soccer")
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_categories",
        help_text="Empty = every sport.",
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "training_categories"
        ordering = ["order", "name"]
        verbose_name_plural = "training categories"

    def __str__(self):
        return self.name


class TrainingEquipment(CleanOnSave, BaseUUIDModel):
    key = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=60)
    icon = models.CharField(max_length=60, blank=True)
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_equipment",
        help_text="Empty = every sport.",
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "training_equipment"
        ordering = ["order", "name"]
        verbose_name_plural = "training equipment"

    def __str__(self):
        return self.name


class TrainingGoal(CleanOnSave, BaseUUIDModel):
    key = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=60)
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_goals",
        help_text="Empty = every sport.",
    )
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "training_goals"
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


# ===========================================================================
# exercises
# ===========================================================================

class Exercise(CleanOnSave, BaseUUIDModel):
    """
    One drill. ``owner`` null = Goatza's library (published when ready);
    set = a player's custom exercise, private to them, always free, never
    published, soft deleted (sessions keep pointing at it).

    Cross-row rule (the admin form, the import, the custom-exercise service —
    M2M rows can't be checked here): the category must cover every sport the
    exercise has (``sports.covers_all``).
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.CASCADE, related_name="training_exercises",
    )
    slug = models.SlugField(max_length=80, null=True, blank=True)
    name = models.CharField(max_length=80)
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_exercises",
        help_text="Empty = every sport.",
    )
    category = models.ForeignKey(
        TrainingCategory, on_delete=models.PROTECT, related_name="exercises"
    )
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, blank=True)
    measure = models.CharField(max_length=30, choices=MEASURE_CHOICES)
    per_side = models.BooleanField(default=False, help_text="Log left and right separately.")
    spaces = models.JSONField(default=list, blank=True)
    equipment = models.ManyToManyField(
        TrainingEquipment, blank=True, related_name="exercises"
    )
    needs_partner = models.BooleanField(default=False)
    focus = models.JSONField(default=list, blank=True, help_text="Muscles or skills, short words.")
    positions = models.ManyToManyField(
        SportPosition, blank=True, related_name="training_exercises",
        help_text="Empty = every position.",
    )
    summary = models.CharField(max_length=200, blank=True)
    steps = models.JSONField(default=list, blank=True)
    cues = models.JSONField(default=list, blank=True)
    mistakes = models.JSONField(default=list, blank=True)
    easier = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    harder = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    default_sets = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(20)]
    )
    default_reps = models.PositiveIntegerField(null=True, blank=True)
    default_seconds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    default_count = models.PositiveIntegerField(null=True, blank=True)
    default_distance_m = models.PositiveIntegerField(null=True, blank=True)
    default_attempts = models.PositiveIntegerField(null=True, blank=True)
    default_weight_kg = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    default_rest_seconds = models.PositiveSmallIntegerField(
        default=60, validators=[MaxValueValidator(600)]
    )

    access = models.CharField(max_length=10, choices=ACCESS_CHOICES, default=catalog.FREE)
    is_published = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_exercises"
        constraints = [
            models.UniqueConstraint(
                fields=["slug"], condition=Q(owner__isnull=True),
                name="training_exercise_library_slug_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["owner", "is_deleted"]),
            models.Index(fields=["category", "order"]),
        ]

    def __str__(self):
        return self.name if self.owner_id is None else f"{self.name} (custom)"

    @property
    def is_custom(self) -> bool:
        return self.owner_id is not None

    def defaults_dict(self) -> dict:
        return {
            field: getattr(self, f"default_{field}")
            for field in catalog.TARGET_FIELDS
        }

    def clean(self):
        _check_name(self.name)

        if self.measure not in catalog.MEASURES:
            raise ValidationError("Choose a valid measure.")

        if self.is_custom:
            if self.slug:
                raise ValidationError("A custom exercise has no slug.")
            if self.access != catalog.FREE:
                raise ValidationError("A custom exercise is always free.")
            if self.is_published:
                raise ValidationError("A custom exercise is never published.")
        else:
            if not self.slug:
                raise ValidationError("A library exercise needs a slug.")
            if not self.level:
                raise ValidationError("A library exercise needs a level.")

        _check_spaces(self.spaces)
        _check_text_list(self.focus, "Focus", catalog.FOCUS_MAX, 30)
        _check_text_list(self.steps, "Steps", catalog.STEPS_MAX, 200)
        _check_text_list(self.cues, "Cues", catalog.CUES_MAX, 200)
        _check_text_list(self.mistakes, "Mistakes", catalog.MISTAKES_MAX, 200)

        if self.pk and (self.easier_id == self.pk or self.harder_id == self.pk):
            raise ValidationError("An exercise can't be its own easier or harder version.")

        try:
            catalog.validate_targets(self.measure, self.defaults_dict())
        except catalog.CatalogError as exc:
            raise ValidationError(f"Defaults: {exc.message}")

        # The switch to Pro is refused while a YouTube clip is active.
        if (
            not self._state.adding
            and not self.is_custom
            and self.access == catalog.PRO
            and self.media.filter(kind=ExerciseMedia.Kind.YOUTUBE, is_active=True).exists()
        ):
            raise ValidationError(YOUTUBE_ON_PRO_MESSAGE)

        if self.is_custom and not self._state.adding and self.media.exclude(
            kind=ExerciseMedia.Kind.YOUTUBE
        ).exists():
            raise ValidationError("A custom exercise can only have its own YouTube link.")


class ExerciseMedia(CleanOnSave, BaseUUIDModel):
    """
    A clip, a picture, a YouTube segment or a 3D animation for one exercise.
    Uploads go through ``ExerciseMediaService`` (the admin only). Deleting a
    row deletes its objects after commit (``apps/training/signals.py``).

    An animation is movement data in ``animation`` (``apps/training/animation.py``),
    plus an optional poster. Only a detail reads that column: every list defers
    it (``active_media_prefetch``).
    """

    class Kind(models.TextChoices):
        VIDEO = "video", "Video"
        YOUTUBE = "youtube", "YouTube"
        IMAGE = "image", "Image"
        ANIMATION = "animation", "3D animation"

    ANIMATION_LABEL = "3D"

    exercise = models.ForeignKey(Exercise, on_delete=models.CASCADE, related_name="media")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    label = models.CharField(max_length=40, blank=True, help_text="“Front”, “Side”, “How to”…")
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    # video and image
    file_key = models.CharField(max_length=300, blank=True)
    file_url = models.URLField(max_length=500, blank=True)
    # video and animation
    poster_key = models.CharField(max_length=300, blank=True)
    poster_url = models.URLField(max_length=500, blank=True)
    # video
    duration_seconds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    # youtube
    youtube_id = models.CharField(max_length=11, blank=True)
    start_seconds = models.PositiveIntegerField(default=0)
    end_seconds = models.PositiveIntegerField(null=True, blank=True)
    credit = models.CharField(max_length=80, blank=True, help_text="The channel's name.")
    source_url = models.URLField(max_length=500, blank=True)
    # animation
    animation = models.JSONField(
        null=True, blank=True,
        help_text="3D animation only: the drill's movement data (apps/training/animation.py).",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_exercise_media"
        ordering = ["order", "created_at"]
        verbose_name_plural = "exercise media"

    def __str__(self):
        return f"{self.get_kind_display()} · {self.label or self.exercise_id}"

    def _pending(self, role) -> bool:
        # The admin form validates an upload before it happens: the file's
        # key is set by ExerciseMediaService during the save.
        return role in getattr(self, "_pending_upload", ())

    def clean(self):
        kind = self.kind
        has_file = bool(self.file_key) or self._pending("file")
        has_poster = bool(self.poster_key) or self._pending("poster")
        exercise = self.exercise if self.exercise_id else None

        if kind == self.Kind.ANIMATION:
            if exercise is not None and exercise.is_custom:
                raise ValidationError("A custom exercise can only have its own YouTube link.")
            if has_file or self.file_url or self.duration_seconds is not None:
                raise ValidationError("An animation has no uploaded file, only a poster.")
            if self.youtube_id or self.end_seconds is not None or self.start_seconds or self.credit or self.source_url:
                raise ValidationError("YouTube fields are only for a YouTube row.")
            validate_animation(self.animation)
            return
        if self.animation is not None:
            raise ValidationError("Movement data is only for a 3D animation row.")

        if kind == self.Kind.YOUTUBE:
            if not YOUTUBE_ID_RE.match(self.youtube_id or ""):
                raise ValidationError("A YouTube id is exactly 11 letters, digits, - or _.")
            if self.end_seconds is not None:
                if self.end_seconds <= self.start_seconds:
                    raise ValidationError("The end must be after the start.")
                if self.end_seconds - self.start_seconds > catalog.YOUTUBE_SEGMENT_MAX_SECONDS:
                    raise ValidationError(
                        f"A YouTube segment can be at most "
                        f"{catalog.YOUTUBE_SEGMENT_MAX_SECONDS} seconds."
                    )
            if any([
                self.file_key, self.file_url, self.poster_key, self.poster_url,
                self.duration_seconds is not None, self.width, self.height,
                self.size_bytes, has_file and not self.file_key,
            ]):
                raise ValidationError("A YouTube row has no uploaded file.")
            if (
                exercise is not None and self.is_active
                and not exercise.is_custom and exercise.access == catalog.PRO
            ):
                raise ValidationError(YOUTUBE_ON_PRO_MESSAGE)
            return

        if kind not in (self.Kind.VIDEO, self.Kind.IMAGE):
            raise ValidationError("Choose a kind.")

        if exercise is not None and exercise.is_custom:
            raise ValidationError("A custom exercise can only have its own YouTube link.")
        if not has_file:
            raise ValidationError("Upload the file.")
        if self.youtube_id or self.end_seconds is not None or self.start_seconds or self.credit or self.source_url:
            raise ValidationError("YouTube fields are only for a YouTube row.")
        if kind == self.Kind.IMAGE and (
            has_poster or self.duration_seconds is not None
        ):
            raise ValidationError("An image has no poster and no duration.")


# ===========================================================================
# routines
# ===========================================================================

class TrainingRoutine(CleanOnSave, BaseUUIDModel):
    """
    A saved plan. ``owner`` null = an official Goatza routine (published when
    ready); set = the player's own (always free). Hard deleted: sessions keep
    their own snapshot.

    Cross-row rule for an official routine (the admin form and the import):
    every item's exercise covers all the routine's sports. A player's own
    routine may mix anything they may use.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.CASCADE, related_name="training_routines",
    )
    slug = models.SlugField(max_length=80, null=True, blank=True)
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=500, blank=True)
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_routines",
        help_text="Empty = every sport.",
    )
    focus = models.CharField(max_length=60, blank=True)
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, blank=True)
    folder = models.CharField(max_length=40, blank=True)
    access = models.CharField(max_length=10, choices=ACCESS_CHOICES, default=catalog.FREE)
    is_published = models.BooleanField(default=False)
    goals = models.ManyToManyField(TrainingGoal, blank=True, related_name="routines")
    copied_from = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="copies"
    )
    order = models.IntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_routines"
        constraints = [
            models.UniqueConstraint(
                fields=["slug"], condition=Q(owner__isnull=True),
                name="training_routine_official_slug_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["owner", "folder"]),
        ]

    def __str__(self):
        return self.name

    @property
    def is_official(self) -> bool:
        return self.owner_id is None

    def clean(self):
        _check_name(self.name)
        if self.is_official:
            if not self.slug:
                raise ValidationError("An official routine needs a slug.")
        else:
            if self.slug:
                raise ValidationError("A player's routine has no slug.")
            if self.access != catalog.FREE:
                raise ValidationError("A player's routine is always free.")
            if self.is_published:
                raise ValidationError("A player's routine is never published.")


class RoutineItem(CleanOnSave, BaseUUIDModel):
    routine = models.ForeignKey(TrainingRoutine, on_delete=models.CASCADE, related_name="items")
    exercise = models.ForeignKey(Exercise, on_delete=models.PROTECT, related_name="routine_items")
    order = models.PositiveIntegerField(default=0)
    # Items sharing a number run as a circuit.
    group = models.PositiveSmallIntegerField(null=True, blank=True)
    sets = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(20)]
    )
    reps = models.PositiveIntegerField(null=True, blank=True)
    seconds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    count = models.PositiveIntegerField(null=True, blank=True)
    distance_m = models.PositiveIntegerField(null=True, blank=True)
    attempts = models.PositiveIntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    rest_seconds = models.PositiveSmallIntegerField(default=60, validators=[MaxValueValidator(600)])
    notes = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = "training_routine_items"
        ordering = ["order"]

    def __str__(self):
        return f"{self.routine_id} #{self.order}"

    def targets_dict(self) -> dict:
        return {field: getattr(self, field) for field in catalog.TARGET_FIELDS}

    def clean(self):
        if not self.exercise_id or not self.routine_id:
            return
        exercise = self.exercise
        routine = self.routine
        try:
            catalog.validate_targets(exercise.measure, self.targets_dict())
        except catalog.CatalogError as exc:
            raise ValidationError(f"{exercise.name}: {exc.message}")
        if routine.is_official and exercise.is_custom:
            raise ValidationError("An official routine can only use library exercises.")
        if (
            not routine.is_official and exercise.is_custom
            and exercise.owner_id != routine.owner_id
        ):
            raise ValidationError("A routine can only use your own custom exercises.")


# ===========================================================================
# sessions
# ===========================================================================

SIDE_CHOICES = [("", "Both / none"), ("left", "Left"), ("right", "Right")]


class TrainingSession(CleanOnSave, BaseUUIDModel):
    """
    One finished workout. The phone runs it and sends it ONCE when it ends;
    ``client_id`` (unique per user) makes a re-sent finish a no-op. Soft
    deleted. ``stats`` and ``pb_count`` are computed by the session service.
    """

    CLEAN_UNIQUE = False

    class Source(models.TextChoices):
        LIVE = "live", "Live"
        LOGGED = "logged", "Logged"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="training_sessions"
    )
    client_id = models.UUIDField()
    name = models.CharField(max_length=80)
    routine = models.ForeignKey(
        TrainingRoutine, null=True, blank=True, on_delete=models.SET_NULL, related_name="sessions"
    )
    # The ONE sport this session was for (per-sport stats later).
    sport = models.ForeignKey(
        Sport, null=True, blank=True, on_delete=models.SET_NULL, related_name="training_sessions"
    )
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.LIVE)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField()
    duration_seconds = models.PositiveIntegerField(validators=[MaxValueValidator(43200)])
    local_date = models.DateField()
    timezone = models.CharField(max_length=64)
    feel = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    notes = models.CharField(max_length=1000, blank=True)
    stats = models.JSONField(default=dict, blank=True)
    pb_count = models.PositiveIntegerField(default=0)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_sessions"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "client_id"], name="training_session_client_id_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["user", "is_deleted", "local_date"]),
            models.Index(
                fields=["user", "-local_date", "-started_at"],
                name="training_session_recent_idx",
            ),
        ]

    def __str__(self):
        return f"{self.name} · {self.local_date}"

    def clean(self):
        if not timezone_loads(self.timezone):
            raise ValidationError("Unknown timezone.")
        if self.started_at and self.ended_at and self.ended_at < self.started_at:
            raise ValidationError("The end can't be before the start.")


class SessionExercise(CleanOnSave, BaseUUIDModel):
    session = models.ForeignKey(TrainingSession, on_delete=models.CASCADE, related_name="exercises")
    exercise = models.ForeignKey(Exercise, on_delete=models.PROTECT, related_name="session_rows")
    order = models.PositiveIntegerField(default=0)
    group = models.PositiveSmallIntegerField(null=True, blank=True)
    # Snapshots: the session reads the same after the drill is edited.
    name = models.CharField(max_length=80)
    measure = models.CharField(max_length=30, choices=MEASURE_CHOICES)
    per_side = models.BooleanField(default=False)
    notes = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = "training_session_exercises"
        ordering = ["order"]

    def __str__(self):
        return f"{self.name} ({self.session_id})"


class SessionSet(CleanOnSave, BaseUUIDModel):
    """One COMPLETED set (only completed sets are stored)."""

    session_exercise = models.ForeignKey(
        SessionExercise, on_delete=models.CASCADE, related_name="sets"
    )
    order = models.PositiveIntegerField(default=0)
    side = models.CharField(max_length=5, choices=SIDE_CHOICES, blank=True)
    reps = models.PositiveIntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    seconds = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    count = models.PositiveIntegerField(null=True, blank=True)
    distance_m = models.PositiveIntegerField(null=True, blank=True)
    made = models.PositiveIntegerField(null=True, blank=True)
    attempts = models.PositiveIntegerField(null=True, blank=True)
    rounds = models.PositiveIntegerField(null=True, blank=True)
    # The routine's target, as it was (optional).
    target = models.JSONField(null=True, blank=True)
    # The metrics this set set as a NEW best when it was saved.
    pb_metrics = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "training_session_sets"
        ordering = ["order"]

    def __str__(self):
        return f"set {self.order} ({self.session_exercise_id})"


class PersonalBest(CleanOnSave, BaseUUIDModel):
    """Derived from the sets: the session service recomputes it, never an endpoint."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="training_bests"
    )
    exercise = models.ForeignKey(Exercise, on_delete=models.CASCADE, related_name="bests")
    metric = models.CharField(max_length=30)
    bucket = models.IntegerField(default=0)
    side = models.CharField(max_length=5, choices=SIDE_CHOICES, blank=True)
    value = models.DecimalField(max_digits=12, decimal_places=2)
    session_set = models.ForeignKey(SessionSet, on_delete=models.CASCADE, related_name="bests")
    achieved_on = models.DateField()

    class Meta:
        db_table = "training_personal_bests"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "exercise", "metric", "bucket", "side"],
                name="training_personal_best_unique",
            ),
        ]

    def __str__(self):
        return f"{self.metric}={self.value} ({self.exercise_id})"


# ===========================================================================
# programs
# ===========================================================================

class TrainingProgram(CleanOnSave, BaseUUIDModel):
    """
    Goatza's multi-week plan: numbered weeks of ordered days, each day one
    official routine. SELF-PACED: ``days_per_week`` is a suggested pace, never
    a schedule; a player moves on by finishing (or skipping) the day they are
    on.

    Cross-row rules (``apps/training/program_rules.py``, called by the admin
    forms and the import — M2M rows can't be checked here): every day's
    routine is an official, published routine covering all the program's
    sports; a Free program uses no Pro routine; weeks are numbered 1..n and
    each week's days ordered 1..n, with no gap; at least one day.

    Never deleted once someone has enrolled (``ProgramEnrollment.program``
    is PROTECT): unpublish it instead.
    """

    slug = models.SlugField(max_length=80, unique=True)
    name = models.CharField(max_length=80)
    summary = models.CharField(max_length=200, blank=True)
    description = models.CharField(
        max_length=2000, blank=True,
        help_text="The intro. Plain text; a blank line starts a new paragraph.",
    )
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="training_programs",
        help_text="Empty = every sport.",
    )
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES)
    goals = models.ManyToManyField(TrainingGoal, blank=True, related_name="programs")
    access = models.CharField(max_length=10, choices=ACCESS_CHOICES, default=catalog.FREE)
    is_published = models.BooleanField(default=False)
    order = models.IntegerField(default=0)
    days_per_week = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(7)],
        help_text="The suggested pace (self-paced: nothing is scheduled).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_programs"
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        _check_name(self.name)


class ProgramWeek(CleanOnSave, BaseUUIDModel):
    program = models.ForeignKey(TrainingProgram, on_delete=models.CASCADE, related_name="weeks")
    number = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(24)]
    )
    title = models.CharField(max_length=60, blank=True)
    notes = models.CharField(
        max_length=1000, blank=True, help_text="The week's explanation: what to focus on."
    )

    class Meta:
        db_table = "training_program_weeks"
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(
                fields=["program", "number"], name="training_program_week_unique"
            ),
        ]

    def __str__(self):
        label = f"Week {self.number}"
        return f"{label} · {self.title}" if self.title else label


class ProgramDay(CleanOnSave, BaseUUIDModel):
    """
    One day of a week: one OFFICIAL routine (PROTECT: a routine in a program
    can't be deleted). A day that has completions, or is someone's current
    day, can't be deleted either: unpublish the program, or add a new day.

    The program ORDER is (week.number, order); "Week 2 · Day 1" is how a day
    is named everywhere (``label``).
    """

    week = models.ForeignKey(ProgramWeek, on_delete=models.CASCADE, related_name="days")
    order = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(7)]
    )
    routine = models.ForeignKey(
        TrainingRoutine, on_delete=models.PROTECT, related_name="program_days",
        limit_choices_to={"owner__isnull": True},
        help_text="An official, published routine.",
    )
    title = models.CharField(max_length=60, blank=True, help_text="Blank = the routine's name.")
    notes = models.CharField(max_length=500, blank=True, help_text="The day's tip.")

    class Meta:
        db_table = "training_program_days"
        ordering = ["order"]
        constraints = [
            models.UniqueConstraint(fields=["week", "order"], name="training_program_day_unique"),
        ]

    def __str__(self):
        return self.label if self.week_id else f"Day {self.order}"

    @property
    def label(self) -> str:
        return f"Week {self.week.number} · Day {self.order}"

    @property
    def display_title(self) -> str:
        return self.title or self.routine.name

    def clean(self):
        if self.routine_id and not self.routine.is_official:
            raise ValidationError("A program day uses a Goatza (official) routine.")


class ProgramEnrollment(CleanOnSave, BaseUUIDModel):
    """
    A player following a program. ONE active program per player (the
    partial unique index; ``ProgramService.start`` also holds the player's
    lock). Written only by ``ProgramService``.

    ``current_day`` is the day they are on while active; null once completed
    or left (so a day nobody is on any more can be removed). A completed or
    left program can be started again: that is a NEW enrollment.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        COMPLETED = "completed", "Completed"
        LEFT = "left", "Left"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="program_enrollments"
    )
    program = models.ForeignKey(
        TrainingProgram, on_delete=models.PROTECT, related_name="enrollments"
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    current_day = models.ForeignKey(
        ProgramDay, null=True, blank=True, on_delete=models.PROTECT,
        related_name="current_enrollments",
    )
    started_at = models.DateTimeField(default=django_timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_program_enrollments"
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=Q(status="active"),
                name="training_one_active_program",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "status"]),
            models.Index(fields=["program", "status"]),
        ]

    def __str__(self):
        return f"{self.user_id} · {self.program_id} ({self.status})"

    def clean(self):
        if self.status == self.Status.ACTIVE and self.current_day_id is None:
            raise ValidationError("An active program needs the day the player is on.")
        if self.status != self.Status.ACTIVE and self.current_day_id is not None:
            raise ValidationError("Only an active program has a current day.")
        if self.status == self.Status.COMPLETED and self.completed_at is None:
            raise ValidationError("A completed program needs completed_at.")
        if self.status == self.Status.LEFT and self.left_at is None:
            raise ValidationError("A program that was left needs left_at.")
        if (
            self.current_day_id is not None and self.program_id is not None
            and self.current_day.week.program_id != self.program_id
        ):
            raise ValidationError("The current day must be one of the program's days.")


class ProgramDayCompletion(CleanOnSave, BaseUUIDModel):
    """
    A day done (with the session that did it) or skipped. Never undone: a
    deleted session keeps its completion (sessions are soft deleted, and a
    read shows no session for a deleted one; a hard delete sets it null).
    """

    class Kind(models.TextChoices):
        DONE = "done", "Done"
        SKIPPED = "skipped", "Skipped"

    enrollment = models.ForeignKey(
        ProgramEnrollment, on_delete=models.CASCADE, related_name="completions"
    )
    day = models.ForeignKey(ProgramDay, on_delete=models.PROTECT, related_name="completions")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    session = models.ForeignKey(
        TrainingSession, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="program_completions",
    )
    completed_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "training_program_day_completions"
        ordering = ["completed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment", "day"], name="training_program_day_completion_unique"
            ),
        ]

    def __str__(self):
        return f"{self.day_id} {self.kind} ({self.enrollment_id})"

    def clean(self):
        if self.kind == self.Kind.SKIPPED and self.session_id is not None:
            raise ValidationError("A skipped day has no session.")


# ===========================================================================
# settings
# ===========================================================================

def _default_reminder_days():
    return [0, 2, 4]


class TrainingSettings(CleanOnSave, BaseUUIDModel):
    """One row per player, created lazily (GET /training/settings)."""

    class WeightUnit(models.TextChoices):
        KG = "kg", "kg"
        LB = "lb", "lb"

    class DistanceUnit(models.TextChoices):
        METRIC = "metric", "Metric"
        IMPERIAL = "imperial", "Imperial"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="training_settings"
    )
    goals = models.ManyToManyField(TrainingGoal, blank=True, related_name="+")
    spaces = models.JSONField(default=list, blank=True)
    equipment = models.ManyToManyField(TrainingEquipment, blank=True, related_name="+")
    weekly_goal = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(7)]
    )
    session_minutes = models.PositiveSmallIntegerField(
        default=30, choices=[(value, f"{value} min") for value in catalog.SESSION_MINUTES]
    )
    season_phase = models.CharField(max_length=20, blank=True, choices=list(catalog.SEASON_PHASES))
    units_weight = models.CharField(max_length=5, choices=WeightUnit.choices, default=WeightUnit.KG)
    units_distance = models.CharField(
        max_length=10, choices=DistanceUnit.choices, default=DistanceUnit.METRIC
    )
    rest_default_seconds = models.PositiveSmallIntegerField(
        default=60, validators=[MaxValueValidator(600)]
    )
    sound = models.BooleanField(default=True)
    vibration = models.BooleanField(default=True)
    voice_countdown = models.BooleanField(default=False)
    reminders_enabled = models.BooleanField(default=False)
    # Monday = 0.
    reminder_days = models.JSONField(default=_default_reminder_days, blank=True)
    reminder_time = models.TimeField(default=datetime.time(18, 0))
    timezone = models.CharField(max_length=64, default="Asia/Kolkata")
    streak_nudge = models.BooleanField(default=True)
    show_on_profile = models.BooleanField(default=False)
    onboarded_at = models.DateTimeField(null=True, blank=True)
    next_reminder_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "training_settings"
        verbose_name_plural = "training settings"

    def __str__(self):
        return f"Training settings - {self.user_id}"

    def clean(self):
        _check_spaces(self.spaces)
        days = self.reminder_days
        if not isinstance(days, list) or any(
            isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6
            for day in days
        ):
            raise ValidationError("Reminder days are whole numbers 0–6 (Monday = 0).")
        if len(set(days)) != len(days):
            raise ValidationError("A reminder day is listed twice.")
        if not timezone_loads(self.timezone):
            raise ValidationError("Unknown timezone.")
