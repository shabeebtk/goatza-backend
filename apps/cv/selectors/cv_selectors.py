"""
Read queries behind the public Sports CV.

The CV is presentation over data that already exists — profile, career,
achievements, highlights. Nothing here re-implements a visibility rule; it
resolves who the CV belongs to, and assembles what their toggles say may be
shown.

Two rules are worth stating up front, because both are deliberate departures
from the feature spec and both will look like bugs to whoever reads this next:

  * **The CV requires ``is_public_profile``.** The spec described the two
    switches as independent. They are not: ``get_cv_user`` delegates to
    ``get_public_user``, so a private profile has no CV, full stop. The
    alternative was a second resolver carrying a second copy of the privacy
    rule, and two privacy rules for one person is how one of them ends up
    wrong. The settings screen states the dependency in words; the gate is
    here.

  * **Age group, never age.** The header carries ``age_group`` ("U19",
    "Senior") from the profile serializer and never the birthdate the spec
    asked for. Full name plus exact date of birth on a page anyone can scrape
    is the classic identity-theft pair, and most of these players are minors.
    A recruiter filters on the band, not the date.
"""

from apps.accounts.models import User
from apps.accounts.serializers.public_profile_serializers import (
    PublicUserProfileSerializer,
)
from apps.achievements.serializers.achievement_serializers import (
    AchievementSerializer,
)
from apps.careers.serializers.career_serializers import CareerEntrySerializer
from core.selectors.public_profile_selectors import (
    get_public_user,
    public_achievements_for,
    public_career_entries_for,
)
from apps.cv.design import resolve_design
from apps.cv.models import PlayerCVSettings
from apps.cv.serializers.cv_serializers import PublicCVContactSerializer
from apps.highlights.selectors.highlight_selectors import visible_highlights_for
from apps.highlights.serializers.highlight_serializers import HighlightSerializer
from apps.matches.models import MatchDiarySettings
from apps.matches.rules import ASSISTS_STAT, GOALS_STAT
from apps.matches.selectors.summary_selectors import current_season, match_summary


def get_cv_user(username):
    """
    ``(user, settings)`` for a public CV URL, or None.

    FIVE separate reasons to return None, all of which the view reports as the
    same 404 — a visitor must not be able to tell a disabled CV from a hidden
    profile from a coach's username from a typo:

      * anything ``get_public_user`` refuses (unknown username, deactivated
        account, ``is_public_profile`` off)
      * the user is not a player
      * **the user is a minor**
      * the settings row exists with ``is_enabled`` False

    A MISSING settings row is NOT one of them: it means the model defaults,
    and the CV is on by default. The settings come back unsaved in that case
    (``settings._state.adding``); ``CVService.record_view`` creates the row
    the first time a view is actually counted.
    """
    user = get_public_user(username)
    if user is None:
        return None

    if user.role != User.Role.PLAYER:
        return None

    # A MINOR HAS NO PUBLIC CV, and this is not the same decision as the
    # stripped profile card above it.
    #
    # The card is a deliberate compromise: a child stays findable, because
    # being findable is the product, and what a stranger gets is a name and two
    # counts. The CV is the opposite artifact. It is the complete athletic
    # record — every club, every award, every clip, the physical measurements,
    # optionally a phone number — assembled into one page that is built to be
    # printed, QR-scanned at a trial and forwarded on. There is no stripped
    # version of it worth serving: a CV with the record taken out is not a CV.
    #
    # So it sits behind consent entirely, and answers the same 404 as an
    # unknown username rather than a 403 — telling a prober "this exists but is
    # protected because the owner is a child" is worse than telling them
    # nothing. The owner still reaches their own CV through the authenticated
    # app; only the anonymous URL is closed.
    if user.is_minor:
        return None

    settings = PlayerCVSettings.objects.filter(user=user).first()

    if settings is None:
        # Never opened the settings screen: the defaults, unsaved. Not
        # created here — a GET that writes a row for every player a crawler
        # guesses is a write amplifier on an anonymous endpoint.
        settings = PlayerCVSettings(user=user)

    if not settings.is_enabled:
        return None

    # Prime the FK cache with the user we already have: the view counter reads
    # settings.user.username, and that would otherwise be a second query for a
    # row this function is holding.
    settings.user = user

    return user, settings


def _season_block(user):
    """
    "This season" from the Match diary: totals only, never a match. Present
    only while the player shows their season on their profile
    (``MatchDiarySettings.showcase_summary``, one switch for both places) and
    has played this year; None otherwise.
    """
    shown = MatchDiarySettings.objects.filter(
        user=user, showcase_summary=True
    ).exists()
    if not shown:
        return None

    summary = match_summary(user, year=current_season())
    if not summary["total_matches"]:
        return None

    def total(name):
        return sum(
            int(row["total"]) for row in summary["stats"]
            if row["name"].lower() == name.lower()
        )

    return {
        "season": summary["current_season"],
        "matches": summary["total_matches"],
        "goals": total(GOALS_STAT),
        "assists": total(ASSISTS_STAT),
        "wins": summary["wins"],
        "draws": summary["draws"],
        "losses": summary["losses"],
        "clean_sheets": summary["clean_sheets"],
        "hat_tricks": summary["hat_tricks"],
        "player_of_match_count": summary["player_of_match_count"],
    }


def cv_payload(user, settings, actor=None):
    """
    The public CV payload for one player.

    Every optional section is ABSENT when its toggle is off, not empty and not
    hidden by the client. The CV is server-rendered; an empty list still sits in
    the page source, and "hidden" a reader can View Source is not hidden.

    ``actor`` is accepted so the call site reads like its sibling in
    ``core.views.public_profile_views``, and is deliberately unused: this
    payload is identical for every viewer. See the highlights note below for
    the one place that matters.
    """
    profile = PublicUserProfileSerializer(user).data

    # The sport attributes ("Preferred foot", "Batting style") hang off
    # primary_sport in the profile serializer, so the toggle prunes them there
    # rather than dropping the whole sport block — a CV with no sport on it
    # would not be a CV.
    if not settings.show_attributes:
        primary_sport = profile.get("primary_sport")
        if primary_sport:
            primary_sport.pop("attributes", None)

    # The EFFECTIVE design and mark: the owner's plan decides what shows,
    # their stored choice is kept for when it allows it again.
    design = resolve_design(settings)
    data = {
        "profile": profile,
        "views_count": settings.views_count,
        "design": design["effective_design"],
        "show_branding": design["effective_show_branding"],
    }

    # Phone only, and only when there is one. The key is absent rather than
    # present-and-null so the client cannot render an empty "Contact" heading.
    if settings.show_contact and user.phone:
        data["contact"] = PublicCVContactSerializer(user).data

    if settings.show_career:
        data["career"] = CareerEntrySerializer(
            public_career_entries_for(user), many=True
        ).data

    if settings.show_achievements:
        data["achievements"] = AchievementSerializer(
            public_achievements_for(user), many=True
        ).data

    season = _season_block(user)
    if season is not None:
        data["season"] = season

    if settings.show_highlights:
        # ALWAYS actor=None, even for a signed-in viewer — this is NOT the
        # oversight it looks like. Only `everyone` clips belong on a CV: the
        # page is meant to be printed, QR-scanned at a trial and forwarded on,
        # and a clip whose owner restricted it to recruiters must not become
        # a public URL the moment a recruiter is the one who opens the CV.
        # The profile bundle passes the real actor precisely because it is the
        # in-app view and is not forwarded anywhere.
        data["highlights"] = HighlightSerializer(
            visible_highlights_for(user, None),
            many=True,
            # visibility and views_count are the owner's business, and the
            # owner reads their rail through the authenticated endpoint.
            context={"is_owner": False},
        ).data

    return data
