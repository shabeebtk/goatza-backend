"""
The player's shareable Sports CV — settings only.

The CV itself stores nothing: it is a presentation of the profile, career,
achievements and highlights the player already has. All this app owns is *who
has switched it on and what they chose to show*, which is why there is one
model and it is called Settings.

No soft delete. A CV is switched off, never removed, so the section choices a
player made survive them turning it off and back on again.

ON by default, with ``show_contact`` OFF: a shared CV link that answered
"This CV isn't available" for a player who never opened the settings screen
was the product failing at its one job. What still keeps it private is the
profile: the public CV needs ``UserProfile.is_public_profile`` as well, a minor
never has one (``get_cv_user``), and the phone number is never on it unless the
owner switches it on — a large share of the players on Goatza are minors, and
this is a page anybody holding the link can read.
"""

from django.db import models

from apps.accounts.models import User
from shared.models import BaseUUIDModel


class PlayerCVSettings(BaseUUIDModel):
    """
    One row per player, created lazily the first time they open the CV settings
    screen (GET /user/cv/settings get-or-creates it), so a first-time player
    reads defaults rather than a 404. A MISSING row means these defaults
    everywhere it is read — enabled included (``get_cv_user``).

    The public CV is reachable only when BOTH ``is_enabled`` here and
    ``UserProfile.is_public_profile`` are true — see
    ``cv.selectors.cv_selectors.get_cv_user`` for why the two are coupled.
    """

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="cv_settings"
    )

    # ON by default (cv 0003, which also switched every existing row on). It
    # used to be an explicit opt-in, and a player who never found the settings
    # screen shared a link that said "This CV isn't available". The privacy
    # gate is the public profile, not this switch; turning it off still hides
    # the CV.
    is_enabled = models.BooleanField(default=True)

    # Phone only, never email — see cv.selectors.cv_selectors.cv_payload.
    # OFF by default: safeguarding, not preference.
    show_contact = models.BooleanField(default=False)

    # Section toggles. ON by default — they only take effect once the CV is
    # enabled, and a CV missing its career and achievements is not a CV.
    show_attributes = models.BooleanField(default=True)
    show_career = models.BooleanField(default=True)
    show_achievements = models.BooleanField(default=True)
    show_highlights = models.BooleanField(default=True)

    # The design and the "Made with Goatza" mark (Pro, person.cv_designs).
    # STORED here; what the CV shows is resolved at read time
    # (cv/design.py): without the entitlement it is classic with the mark,
    # and the stored choice comes back with Pro.
    class Design(models.TextChoices):
        CLASSIC = "classic", "Classic"
        PITCH = "pitch", "Pitch"
        MINIMAL = "minimal", "Minimal"

    design = models.CharField(
        max_length=10, choices=Design.choices, default=Design.CLASSIC
    )
    show_branding = models.BooleanField(default=True)

    # Denormalized counter, maintained by CVService.record_view — one count per
    # IP per half hour, so a refresh loop cannot inflate it.
    views_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "player_cv_settings"

    def __str__(self):
        state = "on" if self.is_enabled else "off"
        return f"CV settings ({state}) - {self.user_id}"
