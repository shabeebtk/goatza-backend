"""
A person's own profile-view switch: private browsing.

REMOVED ON 16 DEC 2026. The app no longer offers the option and
``record_service`` names every new view whatever the stored value says, so
nobody who switched it on stays hidden for ever. The model field and its rows
are left untouched (no migration), and views already recorded as private stay
private. GET answers ``private_browsing: false`` for everyone, because that is
what now happens; PATCH still stores the value for an old client build but
changes nothing.
"""

from apps.profileviews.models import ProfileViewSettings


def get_settings(user) -> dict:
    # Always false: the stored value no longer decides anything (see above).
    return {"private_browsing": False}


def set_private_browsing(user, value: bool) -> dict:
    """Store the switch. UNUSED since 16 Dec 2026: no view reads it any more
    (see the module docstring). Kept so an old client's PATCH still gets
    its 200."""
    ProfileViewSettings.objects.update_or_create(
        user=user, defaults={"private_browsing": bool(value)}
    )
    return {"private_browsing": bool(value)}
