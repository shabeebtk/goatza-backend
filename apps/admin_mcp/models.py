"""
The admin connector's tables: OAuth (clients, codes, tokens), the block list,
the audit log, the media inbox and saved reports.

Tokens and codes are 32+ random bytes handed to the client ONCE; only their
SHA-256 hashes are stored, so a database read never yields a usable credential
(the guardian-token rule). Every model saves through ``full_clean``.
"""

import uuid

from django.apps import apps as django_apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from shared.models import BaseUUIDModel


class CleanOnSave(models.Model):
    """``save()`` runs ``full_clean()``, so a shell edit is held to the admin
    form's rules."""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# OAuth 2.1
# ---------------------------------------------------------------------------


class OAuthClient(CleanOnSave, BaseUUIDModel):
    """A connector registered through Dynamic Client Registration (RFC 7591).

    Public clients only (token_endpoint_auth_method "none"): there is no client
    secret, PKCE is what binds a code to the client that asked for it.
    """

    client_id = models.CharField(max_length=64, unique=True)
    client_name = models.CharField(max_length=200, blank=True)
    # The exact redirect URIs the client registered; authorize must name one
    # of them (a loopback one matches on any port).
    redirect_uris = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "OAuth client"
        ordering = ["-created_at"]

    def __str__(self):
        return self.client_name or self.client_id

    def clean(self):
        if not isinstance(self.redirect_uris, list) or not all(
            isinstance(uri, str) and uri for uri in self.redirect_uris
        ):
            raise ValidationError("redirect_uris must be a list of URIs.")


class OAuthAuthCode(CleanOnSave, BaseUUIDModel):
    """An authorization code: 5 minutes, single use, bound to PKCE S256."""

    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="codes")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="admin_mcp_codes",
    )
    redirect_uri = models.TextField()
    code_challenge = models.CharField(max_length=128)
    scope = models.CharField(max_length=100, blank=True)
    resource = models.TextField(blank=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "OAuth code"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["expires_at"])]

    def __str__(self):
        return f"code for {self.user_id} ({self.client})"


class OAuthToken(CleanOnSave, BaseUUIDModel):
    """An access + refresh token pair. A refresh revokes the pair and issues a
    new one (rotation); revoking either token revokes the pair."""

    access_hash = models.CharField(max_length=64, unique=True)
    refresh_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="tokens")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="admin_mcp_tokens",
    )
    scope = models.CharField(max_length=100, blank=True)
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "OAuth token"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["refresh_expires_at"])]

    def __str__(self):
        return f"token for {self.user_id} ({self.client})"


# ---------------------------------------------------------------------------
# The block list
# ---------------------------------------------------------------------------


def resolve_target(target: str):
    """The model classes a BlockRule target names: "app_label.Model" or
    "app_label.*" (every model of the app, auto-created M2M tables included).
    Raises LookupError for a name the app registry does not know."""
    target = (target or "").strip()
    app_label, _, model_name = target.partition(".")
    if not app_label or not model_name:
        raise LookupError("Use app_label.Model or app_label.*")
    if model_name == "*":
        return list(django_apps.get_app_config(app_label).get_models(include_auto_created=True))
    return [django_apps.get_model(app_label, model_name)]


class BlockRule(CleanOnSave, BaseUUIDModel):
    """What the connector may not touch. EMPTY BY DEFAULT: staff add rules in
    Django admin. Enforced on every SQL statement a tool runs (engine/guards.py),
    raw SQL included."""

    class Mode(models.TextChoices):
        READ_ONLY = "read_only", "Read only (no writes)"
        HIDDEN = "hidden", "Hidden (no reads, no writes)"

    target = models.CharField(
        max_length=150, unique=True,
        help_text='"app_label.Model", or "app_label.*" for every model of an app.',
    )
    mode = models.CharField(max_length=20, choices=Mode.choices)
    note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Block rule"
        ordering = ["target"]

    def __str__(self):
        return f"{self.target} — {self.get_mode_display()}"

    def clean(self):
        self.target = (self.target or "").strip()
        try:
            models_ = resolve_target(self.target)
        except (LookupError, ValueError):
            raise ValidationError({"target": f'"{self.target}" is not an installed model or app.'})
        if not models_:
            raise ValidationError({"target": f'"{self.target}" has no models.'})
        app_label, _, model_name = self.target.partition(".")
        if model_name != "*":
            # Store the registry's own spelling, so two rules cannot name one
            # model differently.
            model = models_[0]
            self.target = f"{model._meta.app_label}.{model.__name__}"


# ---------------------------------------------------------------------------
# The audit log
# ---------------------------------------------------------------------------


class Run(CleanOnSave, BaseUUIDModel):
    """One row per tool call, written after the call and outside any script's
    transaction: reads, previews, commits and refusals alike."""

    class Mode(models.TextChoices):
        READ = "read", "Read"
        PREVIEW = "preview", "Preview"
        COMMIT = "commit", "Commit"

    class Status(models.TextChoices):
        OK = "ok", "OK"
        ERROR = "error", "Error"
        BLOCKED = "blocked", "Blocked"
        TIMEOUT = "timeout", "Timeout"

    tool = models.CharField(max_length=60)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="admin_mcp_runs",
    )
    client_name = models.CharField(max_length=200, blank=True)
    env_label = models.CharField(max_length=20, blank=True)
    mode = models.CharField(max_length=10, choices=Mode.choices)
    status = models.CharField(max_length=10, choices=Status.choices)
    # The call's arguments with long strings cut to 2,000 chars; a script's
    # full text is in `code`.
    args = models.JSONField(default=dict, blank=True)
    code = models.TextField(blank=True)
    output = models.TextField(blank=True)  # cut to 50,000 chars
    # Rows written per table, and in a preview what would have gone out
    # (emails, pushes, jobs, storage, payments, on_commit callbacks).
    effects = models.JSONField(default=dict, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Run"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["tool", "-created_at"]),
        ]
        permissions = [("use_admin_mcp", "Can use the admin connector")]

    def __str__(self):
        return f"{self.tool} · {self.mode} · {self.status}"


# ---------------------------------------------------------------------------
# The media inbox
# ---------------------------------------------------------------------------


class InboxItem(CleanOnSave, BaseUUIDModel):
    """A photo or clip staff uploaded from /admin/inbox, waiting for the AI to
    use it (``media.attach_to_recruitment`` / ``attach_to_exercise``, or
    post_trials). Its objects live under ``admin/inbox/<batch>/``; using it
    COPIES them into the trial's or exercise's own folder, then deletes these
    after commit and marks the row used. The daily sweep deletes unused items
    after 7 days and used rows after 30 (``services/inbox_service.sweep``)."""

    class Kind(models.TextChoices):
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"

    class UsedFor(models.TextChoices):
        NONE = "", "—"
        RECRUITMENT = "recruitment", "Recruitment"
        EXERCISE = "exercise", "Exercise"

    # A RANDOM id, not the shared UUIDv7: a v7 id's first 8 hex digits are
    # the top of a millisecond timestamp, the same for everything created in
    # the same ~65 seconds, so a batch of uploads would share one short_id.
    # Nothing here needs time order (``created_at`` orders the list).
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    key = models.CharField(max_length=300, unique=True)
    url = models.URLField(max_length=500)
    thumbnail_key = models.CharField(max_length=300)
    thumbnail_url = models.URLField(max_length=500)
    content_type = models.CharField(max_length=50)
    size_bytes = models.PositiveBigIntegerField()
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    duration = models.PositiveIntegerField(null=True, blank=True)
    original_name = models.CharField(max_length=255, blank=True)
    note = models.CharField(max_length=200, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="admin_inbox_items",
    )
    used_at = models.DateTimeField(null=True, blank=True)
    used_for_type = models.CharField(max_length=20, choices=UsedFor.choices, blank=True)
    used_for_id = models.CharField(max_length=64, blank=True)
    used_for_label = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Inbox item"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["used_at", "created_at"])]

    def __str__(self):
        return f"{self.short_id} · {self.kind} · {self.original_name or self.key}"

    @property
    def short_id(self) -> str:
        """The first 8 hex characters of the id: what a person reads out."""
        return self.pk.hex[:8] if self.pk else ""


# ---------------------------------------------------------------------------
# Saved reports
# ---------------------------------------------------------------------------


class SavedReport(CleanOnSave, BaseUUIDModel):
    """A named read-only SQL query the AI (or staff, in Django admin) saved
    to run again: run_report, export_csv. Parameters are %(name)s."""

    name = models.SlugField(max_length=80, unique=True)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    sql = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="admin_mcp_reports",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Saved report"
        ordering = ["name"]

    def __str__(self):
        return self.title or self.name

    def clean(self):
        # The same rules run_query holds every query to (one SELECT / WITH,
        # no ";"). The guards still apply when it RUNS.
        from apps.admin_mcp.engine.query import QueryError, normalize_sql

        try:
            self.sql = normalize_sql(self.sql)
        except QueryError as e:
            raise ValidationError({"sql": str(e)})
