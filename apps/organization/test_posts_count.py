"""
An organization's posts count is counted live, with the Posts tab's own rules.

``OrganizationProfile.posts_count`` was never maintained, so every page said "0
posts". The number now comes from ``org_posts_count``; the column is ignored.
"""

from django.test import override_settings
from rest_framework.test import APITestCase

from apps.connections.models import Follow
from apps.organization.models import OrganizationProfile
from apps.posts.models import Post
from apps.organization.test_create import make_org, make_person

# The anonymous bundle is cached; each test must read the moment it is in.
NO_CACHE = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    CACHES=NO_CACHE,
)
class OrgPostsCountTests(APITestCase):
    def setUp(self):
        self.owner = make_person("owner@example.com", "count_owner", "Owner")
        self.visitor = make_person("visitor@example.com", "count_visitor", "Visitor")
        self.org = make_org(self.owner, "countfc", "Count FC")

    def _signed_in_count(self, user=None, **headers):
        self.client.force_authenticate(user=user or self.visitor)
        res = self.client.get(
            "/organizations/details",
            {"organization_id": str(self.org.id), "type": "all"},
            **headers,
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["data"]["posts_count"]

    def _anonymous_count(self):
        self.client.force_authenticate(user=None)
        res = self.client.get("/public/organization/countfc")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["data"]["profile"]["posts_count"]

    def test_it_follows_the_posts(self):
        self.assertEqual(self._signed_in_count(), 0)
        self.assertEqual(self._anonymous_count(), 0)

        first = Post.objects.create(author_org=self.org, content="one")
        Post.objects.create(author_org=self.org, content="two")
        self.assertEqual(self._signed_in_count(), 2)
        self.assertEqual(self._anonymous_count(), 2)

        first.is_deleted = True
        first.save(update_fields=["is_deleted"])
        self.assertEqual(self._signed_in_count(), 1)
        self.assertEqual(self._anonymous_count(), 1)

    def test_a_persons_post_is_not_the_clubs(self):
        Post.objects.create(author_user=self.owner, content="mine")
        self.assertEqual(self._signed_in_count(), 0)
        self.assertEqual(self._anonymous_count(), 0)

    def test_the_stored_column_is_ignored(self):
        OrganizationProfile.objects.filter(organization=self.org).update(posts_count=99)
        self.assertEqual(self._signed_in_count(), 0)

    def test_a_followers_only_post_counts_for_who_can_open_it(self):
        Post.objects.create(
            author_org=self.org, content="for followers",
            visibility=Post.Visibility.FOLLOWERS,
        )
        self.assertEqual(self._signed_in_count(), 0)
        self.assertEqual(self._anonymous_count(), 0)

        Follow.objects.create(
            follower_user=self.visitor, following_org=self.org
        )
        self.assertEqual(self._signed_in_count(), 1)

        # The club itself, acting as the club.
        self.assertEqual(
            self._signed_in_count(
                self.owner,
                HTTP_X_ACTOR_TYPE="organization",
                HTTP_X_ACTOR_ID=str(self.org.id),
            ),
            1,
        )
