"""
Fixtures for the profile-view tests: BillingTestBase's academy (owner, coach,
staff, one branch) and three adult players, plus a scout, places to snapshot,
and helpers to record through the endpoint or write rows directly.
"""

from django.test import override_settings

from apps.accounts.models import User, UserProfile
from apps.billing.tests.base import BillingTestBase
from apps.profileviews.days import view_day
from apps.profileviews.models import ProfileView, ViewerKind
from apps.squads.tests.base import child_birthdate, make_user
from shared.models import Location

RECORD_URL = "/profile-views/record"
LIST_URL = "/profile-views"
SUMMARY_URL = "/profile-views/summary"
SETTINGS_URL = "/profile-views/settings"


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class ProfileViewTestBase(BillingTestBase):

    def setUp(self):
        super().setUp()
        self.kerala = Location.objects.create(
            name="Kochi, Kerala", type=Location.Type.CITY, city="Kochi",
            state="Kerala", country="India", country_code="IN",
        )
        self.goa = Location.objects.create(
            name="Panaji, Goa", type=Location.Type.CITY, city="Panaji",
            state="Goa", country="India", country_code="IN",
        )
        self.scout = make_user("scouty", "Scout Sen", role=User.Role.SCOUT)
        UserProfile.objects.filter(user=self.coach).update(location=self.kerala)
        UserProfile.objects.filter(user=self.scout).update(location=self.goa)
        # The academy's branch is in Kerala.
        self.branch.state = "Kerala"
        self.branch.save(update_fields=["state"])

    # ---- requests ----

    def record(self, viewer, username, org=None):
        if org is not None:
            headers = self._org_headers(viewer, org)
        else:
            self.client.force_authenticate(user=viewer)
            headers = {}
        return self.client.post(
            RECORD_URL, {"username": username}, format="json", **headers
        )

    def as_person(self, user):
        self.client.force_authenticate(user=user)

    # ---- rows ----

    def view(self, profile, *, user=None, org=None, kind=ViewerKind.PLAYER,
             place="", day=None, private=False, minor=False):
        """One stored view, written directly (the read side doesn't care
        how it got there)."""
        return ProfileView.objects.create(
            profile=profile,
            viewer_user=user,
            viewer_org=org,
            viewer_key=f"o:{org.pk}" if org is not None else f"u:{user.pk}",
            viewer_kind=kind,
            place=place,
            day=day or view_day(),
            is_private=private,
            viewer_is_minor=minor,
        )

    def make_minor(self, user):
        UserProfile.objects.filter(user=user).update(birthdate=child_birthdate())

    def pro(self, user):
        self.go_live()
        self.grant(user, "player_pro")
