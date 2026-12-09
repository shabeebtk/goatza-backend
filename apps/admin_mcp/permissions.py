"""
Who may use the admin connector: ONE rule, used everywhere (the OAuth consent,
every token check on /mcp, a refresh, and the inbox endpoints).

Allowed = an active staff account holding ``admin_mcp.use_admin_mcp`` ("Can use
the admin connector"). Superusers hold every permission, so they pass. The
permission is granted in Django admin (Users → the person → permissions, or a
group), which is also how it is taken away: the next token check fails, and a
refresh answers invalid_grant.
"""

PERMISSION = "admin_mcp.use_admin_mcp"


def can_use_admin_mcp(user) -> bool:
    return bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and user.is_active
        and user.is_staff
        and user.has_perm(PERMISSION)
    )
