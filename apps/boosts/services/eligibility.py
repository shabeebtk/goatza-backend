"""
Who may boost what, and whether a target may be boosted NOW.

ONE SET OF RULES for three questions: may a boost START (with the actor), may
it KEEP RUNNING (the lifecycle job, no actor), and may it be SHOWN (delivery,
no actor). ``target_ok`` is the target half, ``actor_may_boost`` the
ownership half; ``billing.manage`` for an organization is the service's
(``boost_service.require_manage``), because it answers 403, not 400.

Per type:

  * TRIAL — the owning organization; ``trial_match_service.refusal_reason``
    is None (active, not deleted, club not suspended, deadline ahead, not
    over, applications open, not full) and the trial is PUBLIC:
    followers-only and private trials can't be boosted.
  * POST — its author (the person as themselves, or the organization); not
    deleted, PUBLIC, and its author still on the platform (a person active
    with no deletion requested; an organization active and not suspended):
    the rules ``FeedService.visible_posts_queryset`` applies to a stranger.
  * PAGE — the organization itself; active, not suspended, public profile.
  * PROFILE — the person as themselves; active, no deletion requested,
    public profile.

Nothing here reads a plan: a Free account can boost with credits it bought.
Under-18 accounts can boost like adults.
"""

from dataclasses import dataclass

from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.boosts.models import TargetType
from apps.organization.models import Organization
from apps.posts.models import Post
from apps.recruitments.models import Recruitment
from apps.recruitments.services import trial_match_service as matching
from utils.validations import is_valid_uuid


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""


OK = Verdict(True)

# refusal_reason's codes, as sentences for the person boosting.
TRIAL_REASONS = {
    matching.REFUSED_DELETED: "This trial was deleted.",
    matching.REFUSED_NOT_ACTIVE: "Only a published, open trial can be boosted.",
    matching.REFUSED_CLUB_SUSPENDED: "This club can't boost right now.",
    matching.REFUSED_DEADLINE: "Applications for this trial have closed.",
    matching.REFUSED_TRIAL_OVER: "This trial is over.",
    matching.REFUSED_APPLICATIONS_CLOSED: "Applications for this trial have closed.",
    matching.REFUSED_FULL: "This trial is full.",
    matching.REFUSED_PRIVATE: "Only public trials can be boosted.",
}
TRIAL_NOT_PUBLIC = "Only public trials can be boosted."
POST_DELETED = "This post was deleted."
POST_NOT_PUBLIC = "Only public posts can be boosted."
POST_HIDDEN = "This post isn't visible right now."
PAGE_UNAVAILABLE = "This page isn't available right now."
PAGE_PRIVATE = (
    "Only a public page can be boosted. Turn on the public profile in "
    "Settings first."
)
PROFILE_UNAVAILABLE = "This profile can't be boosted."
PROFILE_PRIVATE = (
    "Only a public profile can be boosted. Turn on your public profile in "
    "Settings first."
)
GONE = "This isn't available any more."

NOT_YOURS = {
    TargetType.TRIAL: "You can boost your club's own trials only.",
    TargetType.POST: "You can boost your own posts only.",
    TargetType.PAGE: "You can boost your own club's page only.",
    TargetType.PROFILE: "You can boost your own profile only.",
}

# What each type is loaded with: everything the checks, the audience and the
# preview read, in one query.
_LOADERS = {
    TargetType.TRIAL: lambda: Recruitment.objects.select_related(
        "organization", "organization__profile", "sport"
    ),
    TargetType.POST: lambda: Post.objects.select_related(
        "author_user", "author_user__profile", "author_org",
        "author_org__profile", "sport",
    ),
    TargetType.PAGE: lambda: Organization.objects.select_related("profile"),
    TargetType.PROFILE: lambda: User.objects.select_related("profile"),
}


def load_target(target_type, target_id):
    """The target row, or None (an unknown type, a bad id, no such row)."""
    loader = _LOADERS.get(target_type)
    if loader is None or not target_id or not is_valid_uuid(str(target_id)):
        return None
    return loader().filter(pk=target_id).first()


# ---------------------------------------------------------------------
# The target half
# ---------------------------------------------------------------------

def _trial_ok(recruitment, now):
    code = matching.refusal_reason(recruitment, now)
    if code is not None:
        return Verdict(False, TRIAL_REASONS.get(code, GONE))
    if recruitment.visibility != Recruitment.Visibility.PUBLIC:
        return Verdict(False, TRIAL_NOT_PUBLIC)
    if not recruitment.organization.is_active:
        return Verdict(False, PAGE_UNAVAILABLE)
    return OK


def _post_ok(post, now):
    if post.is_deleted:
        return Verdict(False, POST_DELETED)
    if post.visibility != Post.Visibility.PUBLIC:
        return Verdict(False, POST_NOT_PUBLIC)
    if post.author_user_id:
        author = post.author_user
        if not author.is_active or author.deletion_requested_at is not None:
            return Verdict(False, POST_HIDDEN)
    elif post.author_org_id:
        org = post.author_org
        if not org.is_active or org.is_suspended:
            return Verdict(False, POST_HIDDEN)
    return OK


def _page_ok(org, now):
    if not org.is_active or org.is_suspended:
        return Verdict(False, PAGE_UNAVAILABLE)
    profile = getattr(org, "profile", None)
    if profile is None or not profile.is_public_profile:
        return Verdict(False, PAGE_PRIVATE)
    return OK


def _profile_ok(user, now):
    if not user.is_active or user.deletion_requested_at is not None:
        return Verdict(False, PROFILE_UNAVAILABLE)
    profile = getattr(user, "profile", None)
    if profile is None or not profile.is_public_profile:
        return Verdict(False, PROFILE_PRIVATE)
    return OK


_CHECKS = {
    TargetType.TRIAL: _trial_ok,
    TargetType.POST: _post_ok,
    TargetType.PAGE: _page_ok,
    TargetType.PROFILE: _profile_ok,
}


def target_ok(target_type, target, now=None) -> Verdict:
    """Whether ``target`` may be boosted (and kept boosted, and shown) now."""
    if target is None or target_type not in _CHECKS:
        return Verdict(False, GONE)
    return _CHECKS[target_type](target, now or timezone.now())


# ---------------------------------------------------------------------
# The ownership half
# ---------------------------------------------------------------------

def owner_of(target_type, target):
    """``(kind, id)`` of the account a target belongs to."""
    if target_type == TargetType.TRIAL:
        return ORGANIZATION, target.organization_id
    if target_type == TargetType.POST:
        if target.author_user_id:
            return PERSON, target.author_user_id
        return ORGANIZATION, target.author_org_id
    if target_type == TargetType.PAGE:
        return ORGANIZATION, target.pk
    return PERSON, target.pk


def acting_key(actor):
    """``(kind, id)`` of the account the actor is acting as."""
    if actor.is_org:
        return ORGANIZATION, actor.organization.id
    return PERSON, actor.user.id


def actor_may_boost(actor, target_type, target) -> Verdict:
    """The target is the acting account's own: a person boosts their own
    posts and profile; an organization its own trials, posts and page."""
    if target is None:
        return Verdict(False, GONE)
    if owner_of(target_type, target) != acting_key(actor):
        return Verdict(False, NOT_YOURS[target_type])
    return OK


def check(actor, target_type, target, now=None) -> Verdict:
    """Both halves: ownership first (its sentence is the more useful)."""
    verdict = actor_may_boost(actor, target_type, target)
    if not verdict.ok:
        return verdict
    return target_ok(target_type, target, now)
