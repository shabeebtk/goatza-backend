"""
A person's own profile-view switch: private browsing. No row means the
defaults, so reading never writes; the first change creates the row.
"""

from apps.profileviews.models import ProfileViewSettings


def get_settings(user) -> dict:
    row = ProfileViewSettings.objects.filter(user=user).first()
    return {"private_browsing": bool(row and row.private_browsing)}


def set_private_browsing(user, value: bool) -> dict:
    """Turn private browsing on or off. It applies to views from now on;
    a view already recorded keeps what it was."""
    ProfileViewSettings.objects.update_or_create(
        user=user, defaults={"private_browsing": bool(value)}
    )
    return {"private_browsing": bool(value)}
