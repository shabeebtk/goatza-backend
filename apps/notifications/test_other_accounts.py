"""
``GET /notifications/unread/count`` also says what is waiting in the accounts
this person is NOT acting as: a manager's personal inbox gets the enquiries,
their club's gets the applications, and neither used to mention the other.
"""

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.notifications.models import Notification
from apps.organization.models import OrganizationMember
from apps.organization.test_create import make_org, make_person

URL = "/notifications/unread/count"


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]
)
class OtherAccountsUnreadTests(APITestCase):
    def setUp(self):
        self.owner = make_person("owner@example.com", "oa_owner", "Priya Nair")
        self.stranger = make_person("stranger@example.com", "oa_stranger", "Stranger")
        self.club = make_org(self.owner, "oa_club", "Kannur FC")
        self.academy = make_org(self.owner, "oa_academy", "Kannur Academy")
        self.someone_elses = make_org(self.stranger, "oa_other", "Other FC")

    def _notify(self, count, *, read=False, **recipient):
        for _ in range(count):
            Notification.objects.create(
                type=Notification.Type.FOLLOW,
                actor_user=self.stranger,
                is_read=read,
                **recipient,
            )

    def _get(self, user, org=None):
        self.client.force_authenticate(user=user)
        headers = (
            {"HTTP_X_ACTOR_TYPE": "organization", "HTTP_X_ACTOR_ID": str(org.id)}
            if org else {}
        )
        res = self.client.get(URL, **headers)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["data"]

    def test_a_person_sees_each_orgs_unread(self):
        self._notify(3, recipient_user=self.owner)
        self._notify(2, recipient_org=self.club)
        self._notify(4, read=True, recipient_org=self.club)

        data = self._get(self.owner)

        # Their own number is theirs alone, as before.
        self.assertEqual(data["count"], 3)
        unread = {row["id"]: row["unread"] for row in data["other_accounts"]}
        # Zero is an answer too: the client decides what to show.
        self.assertEqual(
            unread, {str(self.club.id): 2, str(self.academy.id): 0}
        )

        club = next(
            row for row in data["other_accounts"] if row["id"] == str(self.club.id)
        )
        self.assertEqual(
            club,
            {
                "kind": "organization", "id": str(self.club.id),
                "name": "Kannur FC", "username": "oa_club", "logo": "",
                "unread": 2,
            },
        )

    def test_an_org_sees_the_persons_unread(self):
        self._notify(3, recipient_user=self.owner)
        self._notify(2, recipient_org=self.club)
        self._notify(5, recipient_org=self.academy)

        data = self._get(self.owner, self.club)

        self.assertEqual(data["count"], 2)
        self.assertEqual(
            data["other_accounts"],
            [{
                "kind": "user", "id": str(self.owner.id),
                "name": "Priya Nair", "username": "oa_owner", "unread": 3,
            }],
        )

    def test_an_org_they_are_not_in_never_appears(self):
        self._notify(6, recipient_org=self.someone_elses)
        ids = {row["id"] for row in self._get(self.owner)["other_accounts"]}
        self.assertNotIn(str(self.someone_elses.id), ids)

        # Leaving one takes it off too.
        OrganizationMember.objects.filter(
            organization=self.academy, user=self.owner
        ).update(status=OrganizationMember.Status.LEFT)
        ids = {row["id"] for row in self._get(self.owner)["other_accounts"]}
        self.assertEqual(ids, {str(self.club.id)})

    def test_a_suspended_org_is_left_out(self):
        # Nobody can act as it, so its inbox can't be opened.
        self.club.is_suspended = True
        self.club.save(update_fields=["is_suspended"])
        ids = {row["id"] for row in self._get(self.owner)["other_accounts"]}
        self.assertEqual(ids, {str(self.academy.id)})

    def test_somebody_with_no_org_gets_an_empty_list(self):
        loner = make_person("loner@example.com", "oa_loner", "Loner")
        self.assertEqual(self._get(loner)["other_accounts"], [])

    def test_three_orgs_cost_the_queries_of_one(self):
        one_org = make_person("one@example.com", "oa_one", "One")
        make_org(one_org, "oa_one_club", "One FC")
        three = make_person("three@example.com", "oa_three", "Three")
        for index in range(3):
            make_org(three, f"oa_three_{index}", f"Three FC {index}")

        counts = []
        for user, expected in ((one_org, 1), (three, 3)):
            # Once to warm whatever is cached per account.
            self.assertEqual(len(self._get(user)["other_accounts"]), expected)
            with CaptureQueriesContext(connection) as queries:
                self._get(user)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])
