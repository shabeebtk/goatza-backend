"""
CV designs (Pro, ``person.cv_designs``) — THE read-time rule, in one place.

The owner STORES a design (classic | pitch | minimal) and whether the CV shows
"Made with Goatza". What the CV actually SHOWS is resolved when it is read:

  * effective_design         = the stored design when the owner has
                               person.cv_designs, else "classic";
  * effective_show_branding  = the stored value when entitled, else True.

A downgrade rewrites nothing: the stored choice comes back with Pro. Both the
owner's settings payload and the public CV payload go through
``resolve_design``, so the two can never disagree.

Setting a non-classic design, or turning the branding off, is Pro
(``CVService.update_settings``). Classic and branding on are always allowed.
"Save as PDF" is the browser's print and is never gated.
"""

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.cv.models import PlayerCVSettings

CLASSIC = PlayerCVSettings.Design.CLASSIC


def designs_entitled(user) -> bool:
    return entitlements.is_enabled(
        entitlements.account_for_user(user), FeatureKey.PERSON_CV_DESIGNS
    )


def needs_designs(payload) -> bool:
    """Whether a PATCH asks for something only person.cv_designs allows."""
    return (
        ("design" in payload and payload["design"] != CLASSIC)
        or ("show_branding" in payload and payload["show_branding"] is False)
    )


def resolve_design(settings) -> dict:
    """
    ``{effective_design, effective_show_branding, designs_locked}`` for one
    settings row (``settings.user`` loaded). Memoised on the row, so one
    response asks the entitlement once.
    """
    cached = getattr(settings, "_design_state", None)
    if cached is not None:
        return cached

    entitled = designs_entitled(settings.user)
    state = {
        "effective_design": settings.design if entitled else CLASSIC,
        "effective_show_branding": settings.show_branding if entitled else True,
        "designs_locked": not entitled,
    }
    settings._design_state = state
    return state
