"""
``actor_for_user`` / ``actor_for_org``: the ``core.actor.Actor`` every service
expects, built for a script. An org actor acts through one of the org's
ACTIVE OWNER members (the earliest to join), so audit FKs such as
``created_by_member`` name a real person, exactly as when that owner uses the
app as the org.
"""

import uuid

from core.actor import Actor


class ActorError(ValueError):
    pass


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _user(value):
    from apps.accounts.models import User

    if isinstance(value, User):
        return value
    if _is_uuid(value):
        user = User.objects.filter(pk=value).first()
    else:
        text = str(value or "").strip().lstrip("@")
        user = (
            User.objects.filter(username__iexact=text).first()
            or User.objects.filter(email__iexact=text).first()
        )
    if user is None:
        raise ActorError(f"No user {value!r}.")
    return user


def _organization(value):
    from apps.organization.models import Organization

    if isinstance(value, Organization):
        return value
    if _is_uuid(value):
        org = Organization.objects.filter(pk=value).first()
    else:
        org = Organization.objects.filter(username__iexact=str(value or "").strip().lstrip("@")).first()
    if org is None:
        raise ActorError(f"No organization {value!r}.")
    return org


def actor_for_user(user) -> Actor:
    """A person acting as themselves. `user`: a User, its id, username or email."""
    return Actor(actor_type="user", user=_user(user))


def actor_for_org(org, member=None) -> Actor:
    """An organization, acting through `member` (an OrganizationMember or a
    user) or else its earliest active owner. `org`: an Organization, its id
    or its handle."""
    from apps.organization.models import OrganizationMember

    organization = _organization(org)
    members = OrganizationMember.objects.filter(
        organization=organization, status=OrganizationMember.Status.ACTIVE,
    ).select_related("user")
    if member is not None:
        if isinstance(member, OrganizationMember):
            chosen = members.filter(pk=member.pk).first()
        else:
            chosen = members.filter(user=_user(member)).first()
        if chosen is None:
            raise ActorError(f"{member!r} is not an active member of @{organization.username}.")
    else:
        chosen = members.filter(role=OrganizationMember.Role.OWNER).order_by("joined_at", "id").first()
        if chosen is None:
            raise ActorError(f"@{organization.username} has no active owner to act through.")
    if organization.is_suspended:
        raise ActorError(f"@{organization.username} is suspended and cannot be used.")
    # The same shape core.actor.resolve_actor builds: no `user` on an org
    # actor; the person is organization_member.user.
    return Actor(
        actor_type="organization",
        organization=organization,
        organization_member=chosen,
    )
