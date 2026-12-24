"""
Training in the Django admin.

  * Categories, equipment, goals: editable lists (order, is_active).
  * Library exercises: editable, with media uploads to R2 through
    ExerciseMediaService. A player's custom exercise is read-only.
  * Official routines: editable with their items. A player's routine is
    read-only.
  * Programs: editable, weeks inline on the program's page, each week's days
    on the week's own page (its "Change" link). Enrollments are read-only.
  * Sessions, personal bests, settings: read-only, for support.

The cross-row rules (``apps/training/sports.py``, and
``apps/training/program_rules.py`` for programs) are checked in the forms,
because M2M rows are set after the model's save and ``clean()`` can't see
them.
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.urls import reverse
from django.utils.html import format_html

from apps.training import program_rules
from apps.training import sports as sport_rules
from apps.training.models import (
    Exercise,
    ExerciseMedia,
    PersonalBest,
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    ProgramWeek,
    RoutineItem,
    SessionExercise,
    SessionSet,
    TrainingCategory,
    TrainingEquipment,
    TrainingGoal,
    TrainingProgram,
    TrainingRoutine,
    TrainingSession,
    TrainingSettings,
)
from apps.training.services.media_service import FILE, POSTER, ExerciseMediaService


def _link(url):
    return format_html('<a href="{0}" target="_blank" rel="noopener">{0}</a>', url) if url else "—"


# ---------------------------------------------------------------------------
# catalogs
# ---------------------------------------------------------------------------

@admin.register(TrainingCategory)
class TrainingCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "icon", "order", "is_active")
    list_editable = ("order", "is_active")
    list_filter = ("is_active", "sports")
    search_fields = ("name", "key")
    filter_horizontal = ("sports",)


@admin.register(TrainingEquipment)
class TrainingEquipmentAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "icon", "order", "is_active")
    list_editable = ("order", "is_active")
    list_filter = ("is_active", "sports")
    search_fields = ("name", "key")
    filter_horizontal = ("sports",)


@admin.register(TrainingGoal)
class TrainingGoalAdmin(admin.ModelAdmin):
    list_display = ("name", "key", "order", "is_active")
    list_editable = ("order", "is_active")
    list_filter = ("is_active", "sports")
    search_fields = ("name", "key")
    filter_horizontal = ("sports",)


# ---------------------------------------------------------------------------
# exercises
# ---------------------------------------------------------------------------

class ExerciseAdminForm(forms.ModelForm):
    class Meta:
        model = Exercise
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        category = cleaned.get("category")
        exercise_sports = {sport.id for sport in cleaned.get("sports") or []}

        if category is not None and not sport_rules.covers_all(
            sport_rules.sport_ids_of(category), exercise_sports
        ):
            raise ValidationError(sport_rules.CATEGORY_MESSAGE)

        positions = cleaned.get("positions") or []
        if exercise_sports and any(
            position.sport_id not in exercise_sports for position in positions
        ):
            raise ValidationError(sport_rules.POSITION_MESSAGE)
        return cleaned


class ExerciseMediaForm(forms.ModelForm):
    """
    Two non-model file fields. Saving uploads them through
    ExerciseMediaService; the stored URLs show as clickable values.
    """

    upload_file = forms.FileField(
        label="Upload file", required=False,
        help_text="Video: MP4 ≤ 40 MB. Image: JPEG / PNG / WebP ≤ 5 MB.",
    )
    upload_poster = forms.FileField(
        label="Upload poster", required=False,
        help_text="Video or 3D animation: JPEG / PNG / WebP ≤ 2 MB.",
    )

    class Meta:
        model = ExerciseMedia
        exclude = ("file_key", "file_url", "poster_key", "poster_url", "size_bytes")

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get("kind") or self.instance.kind
        pending = set()
        for name, role in (("upload_file", FILE), ("upload_poster", POSTER)):
            uploaded = cleaned.get(name)
            if uploaded:
                try:
                    ExerciseMediaService.validate(kind, uploaded, role=role)
                except ValidationError as exc:
                    self.add_error(name, exc)
                    continue
                pending.add(role)
        # The model's clean() reads this, so a new video row validates before
        # its file exists: the upload happens during save().
        self.instance._pending_upload = pending
        return cleaned

    def save(self, commit=True):
        media = super().save(commit=False)
        for name, role in (("upload_file", FILE), ("upload_poster", POSTER)):
            uploaded = self.cleaned_data.get(name)
            if uploaded:
                ExerciseMediaService.attach_file(media, uploaded, role=role, save=False)
        if commit:
            media.save()
        return media


class ExerciseMediaInline(admin.StackedInline):
    model = ExerciseMedia
    form = ExerciseMediaForm
    extra = 0
    readonly_fields = ("file_link", "poster_link", "size_bytes")
    fields = (
        "kind", "label", "order", "is_active",
        "upload_file", "file_link", "upload_poster", "poster_link",
        "duration_seconds", "width", "height", "size_bytes",
        "animation",
        "youtube_id", "start_seconds", "end_seconds", "credit", "source_url",
    )

    @admin.display(description="File")
    def file_link(self, obj):
        return _link(obj.file_url)

    @admin.display(description="Poster")
    def poster_link(self, obj):
        return _link(obj.poster_url)


class LibraryFilter(admin.SimpleListFilter):
    title = "library"
    parameter_name = "library"

    def lookups(self, request, model_admin):
        return (("library", "Goatza library"), ("custom", "Custom (players)"))

    def queryset(self, request, queryset):
        if self.value() == "library":
            return queryset.filter(owner__isnull=True)
        if self.value() == "custom":
            return queryset.filter(owner__isnull=False)
        return queryset


@admin.register(Exercise)
class ExerciseAdmin(admin.ModelAdmin):
    form = ExerciseAdminForm
    inlines = (ExerciseMediaInline,)
    list_display = (
        "name", "category", "measure", "level", "access", "is_published",
        "media_count", "owner_label",
    )
    list_filter = (
        LibraryFilter, "sports", "category", "measure", "level", "access",
        "is_published",
    )
    search_fields = ("name", "slug", "owner__username")
    filter_horizontal = ("sports", "equipment", "positions")
    raw_id_fields = ("easier", "harder")
    readonly_fields = ("owner", "created_at", "updated_at")

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related("category", "owner")
            .annotate(media_total=Count("media"))
        )

    @admin.display(description="Media", ordering="media_total")
    def media_count(self, obj):
        return obj.media_total

    @admin.display(description="Owner")
    def owner_label(self, obj):
        return obj.owner.username if obj.owner_id else "Goatza"

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_custom:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_custom:
            return False
        return super().has_delete_permission(request, obj)


# ---------------------------------------------------------------------------
# routines
# ---------------------------------------------------------------------------

class RoutineItemFormSet(forms.models.BaseInlineFormSet):
    """
    THE OFFICIAL ROUTINE RULE: every item's exercise covers all the routine's
    sports. The routine's NEW sports come from its own form, stashed on the
    instance by RoutineAdmin.save_form (formsets are validated after it).
    """

    def clean(self):
        super().clean()
        routine = self.instance
        if routine is None or routine.owner_id is not None:
            return
        routine_sports = getattr(routine, "_pending_sport_ids", None)
        if routine_sports is None:
            routine_sports = sport_rules.sport_ids_of(routine) if routine.pk else set()
        for form in self.forms:
            if not getattr(form, "cleaned_data", None) or form.cleaned_data.get("DELETE"):
                continue
            exercise = form.cleaned_data.get("exercise")
            if exercise is None:
                continue
            if exercise.is_custom:
                raise ValidationError("An official routine can only use library exercises.")
            if not sport_rules.covers_all(sport_rules.sport_ids_of(exercise), routine_sports):
                raise ValidationError(
                    sport_rules.ROUTINE_ITEM_MESSAGE.format(name=exercise.name)
                )


class RoutineItemInline(admin.TabularInline):
    model = RoutineItem
    formset = RoutineItemFormSet
    extra = 0
    autocomplete_fields = ("exercise",)
    fields = (
        "order", "exercise", "group", "sets", "reps", "seconds", "count",
        "distance_m", "attempts", "weight_kg", "rest_seconds", "notes",
    )


class OfficialFilter(admin.SimpleListFilter):
    title = "kind"
    parameter_name = "kind"

    def lookups(self, request, model_admin):
        return (("official", "Goatza (official)"), ("player", "Players' own"))

    def queryset(self, request, queryset):
        if self.value() == "official":
            return queryset.filter(owner__isnull=True)
        if self.value() == "player":
            return queryset.filter(owner__isnull=False)
        return queryset


@admin.register(TrainingRoutine)
class TrainingRoutineAdmin(admin.ModelAdmin):
    inlines = (RoutineItemInline,)
    list_display = ("name", "level", "access", "is_published", "order", "owner_label")
    list_filter = (OfficialFilter, "sports", "level", "access", "is_published")
    search_fields = ("name", "slug", "owner__username")
    filter_horizontal = ("sports", "goals")
    readonly_fields = ("owner", "copied_from", "last_used_at", "created_at", "updated_at")

    @admin.display(description="Owner")
    def owner_label(self, obj):
        return obj.owner.username if obj.owner_id else "Goatza"

    def save_form(self, request, form, change):
        routine = super().save_form(request, form, change)
        routine._pending_sport_ids = {
            sport.id for sport in form.cleaned_data.get("sports") or []
        }
        return routine

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.owner_id is not None:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.owner_id is not None:
            return False
        return super().has_delete_permission(request, obj)


# ---------------------------------------------------------------------------
# programs
# ---------------------------------------------------------------------------

def _textarea(rows):
    return forms.Textarea(attrs={"rows": rows, "cols": 60})


def _sport_ids(program):
    """The program's sports: the form's pending ones when saving, else stored."""
    pending = getattr(program, "_pending_sport_ids", None)
    if pending is not None:
        return pending
    return sport_rules.sport_ids_of(program) if program.pk else set()


def _protected(day):
    reason = program_rules.protection_reason(day)
    if reason is None:
        return None
    return program_rules.protected_message(f"Week {day.week.number} · Day {day.order}", reason)


class TrainingProgramAdminForm(forms.ModelForm):
    """
    A change of access or sports is checked against every stored day: a Free
    program uses no Pro routine, and each routine covers all its sports.
    """

    class Meta:
        model = TrainingProgram
        fields = "__all__"
        widgets = {"summary": _textarea(2), "description": _textarea(8)}

    def clean(self):
        cleaned = super().clean()
        program = self.instance
        if program.pk is None:
            return cleaned
        access = cleaned.get("access") or program.access
        sport_ids = {sport.id for sport in cleaned.get("sports") or []}
        problems = []
        days = (
            ProgramDay.objects.filter(week__program=program)
            .select_related("routine").prefetch_related("routine__sports")
        )
        for day in days:
            problems += program_rules.routine_problems(
                day.routine, program_access=access, program_sport_ids=sport_ids, setting=False,
            )
        if problems:
            raise ValidationError(sorted(set(problems)))
        return cleaned


class ProgramWeekFormSet(forms.models.BaseInlineFormSet):
    """
    The program's shape after this save: weeks 1..n with no gap, each week's
    stored days 1..n (≤ 7), and once PUBLISHED a day in every week. A week
    with a protected day (completions, or someone's current day) can't be
    removed. The program's new values are on the instance (``is_published``)
    or stashed by ``save_form`` (sports), since formsets are validated after
    the program's form.
    """

    def clean(self):
        super().clean()
        program = self.instance
        orders_by_week = {}
        if program.pk:
            for week_id, order in ProgramDay.objects.filter(
                week__program=program
            ).values_list("week_id", "order"):
                orders_by_week.setdefault(week_id, []).append(order)

        weeks = {}
        problems = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data:
                continue
            week = form.instance
            if data.get("DELETE"):
                if week.pk:
                    for day in week.days.select_related("week"):
                        message = _protected(day)
                        if message:
                            problems.append(message)
                continue
            number = data.get("number")
            if number is None:
                continue
            if number in weeks:
                problems.append(f"Week {number} is listed twice.")
                continue
            weeks[number] = orders_by_week.get(week.pk, []) if week.pk else []

        problems += program_rules.shape_problems(weeks, published=program.is_published)
        if problems:
            raise ValidationError(problems)


class ProgramWeekInline(admin.StackedInline):
    model = ProgramWeek
    formset = ProgramWeekFormSet
    extra = 0
    show_change_link = True
    fields = ("number", "title", "notes", "days_summary")
    readonly_fields = ("days_summary",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "notes":
            kwargs["widget"] = _textarea(3)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description="Days")
    def days_summary(self, obj):
        if obj is None or obj.pk is None:
            return "Save the week, then add its days with “Change”."
        days = list(obj.days.select_related("routine"))
        if not days:
            return "No days yet: add them with “Change”."
        return " · ".join(f"{day.order}. {day.display_title}" for day in days)


class EnrolledFilter(admin.SimpleListFilter):
    title = "enrollments"
    parameter_name = "enrolled"

    def lookups(self, request, model_admin):
        return (("active", "Someone following it"),)

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.filter(active_total__gt=0)
        return queryset


@admin.register(TrainingProgram)
class TrainingProgramAdmin(admin.ModelAdmin):
    form = TrainingProgramAdminForm
    inlines = (ProgramWeekInline,)
    list_display = (
        "name", "level", "access", "is_published", "weeks_days", "active_enrollments", "order",
    )
    list_filter = ("is_published", "access", "level", "sports", EnrolledFilter)
    search_fields = ("name", "slug")
    filter_horizontal = ("sports", "goals")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("created_at", "updated_at")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            weeks_total=Count("weeks", distinct=True),
            days_total=Count("weeks__days", distinct=True),
            active_total=Count(
                "enrollments", filter=Q(enrollments__status=ProgramEnrollment.Status.ACTIVE),
                distinct=True,
            ),
        )

    @admin.display(description="Weeks / days")
    def weeks_days(self, obj):
        return f"{obj.weeks_total} / {obj.days_total}"

    @admin.display(description="Active enrollments", ordering="active_total")
    def active_enrollments(self, obj):
        return obj.active_total

    def save_form(self, request, form, change):
        program = super().save_form(request, form, change)
        program._pending_sport_ids = {
            sport.id for sport in form.cleaned_data.get("sports") or []
        }
        return program

    def get_deleted_objects(self, objs, request):
        deleted, counts, perms, protected = super().get_deleted_objects(objs, request)
        if protected:
            messages.warning(
                request, "Players have followed this program, so it can't be deleted. "
                "Unpublish it instead.",
            )
        return deleted, counts, perms, protected


class ProgramWeekAdminForm(forms.ModelForm):
    class Meta:
        model = ProgramWeek
        fields = ("number", "title", "notes")
        widgets = {"notes": _textarea(4)}

    def clean_number(self):
        number = self.cleaned_data.get("number")
        week = self.instance
        if number is None or not week.program_id:
            return number
        numbers = list(
            ProgramWeek.objects.filter(program_id=week.program_id)
            .exclude(pk=week.pk).values_list("number", flat=True)
        )
        if number in numbers:
            raise ValidationError(f"The program already has a Week {number}.")
        problem = program_rules.numbering_problem(numbers + [number], program_rules.WEEK_GAP)
        if problem:
            raise ValidationError(problem)
        return number


class ProgramDayFormSet(forms.models.BaseInlineFormSet):
    """
    One week's days: 1..n with no gap, at most 7, and at least one while the
    program is published. Each day's routine: official, and covering the
    program's sports and access; "published" when the routine is being set
    (a new day or a changed routine). A protected day (completions, or
    someone's current day) can't be removed.
    """

    def clean(self):
        super().clean()
        week = self.instance
        program = week.program
        sport_ids = sport_rules.sport_ids_of(program)
        orders = []
        problems = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data:
                continue
            if data.get("DELETE"):
                if form.instance.pk:
                    message = _protected(form.instance)
                    if message:
                        problems.append(message)
                continue
            order = data.get("order")
            if order is not None:
                orders.append(order)
            routine = data.get("routine")
            if routine is None:
                continue
            setting = form.instance.pk is None or "routine" in form.changed_data
            problems += program_rules.routine_problems(
                routine, program_access=program.access, program_sport_ids=sport_ids,
                setting=setting,
            )

        if len(orders) != len(set(orders)):
            problems.append("Two days have the same order.")
        elif len(orders) > program_rules.MAX_DAYS_PER_WEEK:
            problems.append(program_rules.TOO_MANY_DAYS.format(week=week.number))
        elif orders:
            problem = program_rules.numbering_problem(
                orders, program_rules.DAY_GAP.format(week=week.number)
            )
            if problem:
                problems.append(problem)
        elif program.is_published:
            problems.append(program_rules.EMPTY_WEEK.format(week=week.number))
        if problems:
            raise ValidationError(problems)


class ProgramDayInline(admin.TabularInline):
    model = ProgramDay
    formset = ProgramDayFormSet
    extra = 0
    autocomplete_fields = ("routine",)
    fields = ("order", "routine", "title", "notes")

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "notes":
            kwargs["widget"] = _textarea(2)
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(ProgramWeek)
class ProgramWeekAdmin(admin.ModelAdmin):
    """
    A week's own page, where its days are edited. Weeks are added and
    removed on the program's page (where the numbering is checked), so this
    page neither adds nor deletes one.
    """

    form = ProgramWeekAdminForm
    inlines = (ProgramDayInline,)
    list_display = ("__str__", "program", "day_count")
    list_filter = ("program",)
    search_fields = ("program__name", "title")
    readonly_fields = ("program_link",)
    fields = ("program_link", "number", "title", "notes")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("program").annotate(
            days_total=Count("days")
        )

    @admin.display(description="Days", ordering="days_total")
    def day_count(self, obj):
        return obj.days_total

    @admin.display(description="Program")
    def program_link(self, obj):
        if obj is None or not obj.program_id:
            return "—"
        url = reverse("admin:training_trainingprogram_change", args=[obj.program_id])
        return format_html('<a href="{}">{}</a>', url, obj.program.name)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ---------------------------------------------------------------------------
# read-only (support)
# ---------------------------------------------------------------------------

class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class SessionExerciseInline(ReadOnlyInline):
    model = SessionExercise
    fields = ("order", "name", "measure", "per_side", "group", "notes")
    readonly_fields = fields


class SessionSetInline(ReadOnlyInline):
    model = SessionSet
    fields = (
        "order", "side", "reps", "weight_kg", "seconds", "count",
        "distance_m", "made", "attempts", "rounds", "pb_metrics",
    )
    readonly_fields = fields


@admin.register(TrainingSession)
class TrainingSessionAdmin(ReadOnlyAdmin):
    inlines = (SessionExerciseInline,)
    list_display = ("name", "user", "local_date", "duration_seconds", "pb_count", "source", "is_deleted")
    list_filter = ("source", "is_deleted")
    search_fields = ("user__username", "name")
    date_hierarchy = "local_date"


@admin.register(SessionExercise)
class SessionExerciseAdmin(ReadOnlyAdmin):
    inlines = (SessionSetInline,)
    list_display = ("name", "session", "measure", "order")
    search_fields = ("session__user__username", "name")


@admin.register(PersonalBest)
class PersonalBestAdmin(ReadOnlyAdmin):
    list_display = ("user", "exercise", "metric", "bucket", "side", "value", "achieved_on")
    search_fields = ("user__username", "exercise__name")
    list_filter = ("metric",)


@admin.register(TrainingSettings)
class TrainingSettingsAdmin(ReadOnlyAdmin):
    list_display = ("user", "weekly_goal", "reminders_enabled", "timezone", "show_on_profile", "next_reminder_at")
    search_fields = ("user__username",)
    list_filter = ("reminders_enabled", "show_on_profile")


class ProgramDayCompletionInline(ReadOnlyInline):
    model = ProgramDayCompletion
    fields = ("day", "kind", "session", "completed_at")
    readonly_fields = fields
    show_change_link = False


@admin.register(ProgramEnrollment)
class ProgramEnrollmentAdmin(ReadOnlyAdmin):
    """Who follows what, and where they are: for support. Written only by ProgramService."""

    inlines = (ProgramDayCompletionInline,)
    list_display = ("user", "program", "status", "current_day", "started_at", "completed_at", "left_at")
    list_filter = ("status", "program")
    search_fields = ("user__username", "program__name")
    list_select_related = ("user", "program", "current_day__week")
    date_hierarchy = "started_at"
