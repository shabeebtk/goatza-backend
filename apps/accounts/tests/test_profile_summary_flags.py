"""
`match_summary_visible` / `training_summary_visible` on
GET /user/<username>/details?list_type=full.

The profile screen used to ask /matches/summary/<username> and
/training/summary/<username> on every visit and take a 404 for every player who
keeps them private (in the console, and in Sentry). The two flags say up front
whether each would answer 200 for this viewer. They are asked of the SAME
selectors the two endpoints use, so the load-bearing test here is the agreement
test: for each state, flag == (endpoint answers 200).
"""

from rest_framework import status

from apps.matches.models import MatchDiarySettings
from apps.matches.tests.base import MatchDiaryTestCase
from apps.training.models import TrainingSettings


def details_url(username):
    return f"/user/{username}/details"


class ProfileSummaryFlagTests(MatchDiaryTestCase):

    def setUp(self):
        super().setUp()
        # One played match, so a shown summary has something in it.
        self._played(date=self.monday, result="win", minutes_played=90)

    # ── helpers ──────────────────────────────────────────────

    def _match_showcase(self, on):
        MatchDiarySettings.objects.update_or_create(
            user=self.player, defaults={"showcase_summary": on}
        )

    def _training_shown(self, on):
        TrainingSettings.objects.update_or_create(
            user=self.player, defaults={"show_on_profile": on}
        )

    def _flags(self, viewer, list_type="full"):
        self._auth(viewer)
        resp = self.client.get(
            details_url(self.player.username), {"list_type": list_type}
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        return resp.data["data"]

    def _endpoint_ok(self, path, viewer):
        self._auth(viewer)
        return self.client.get(path).status_code == status.HTTP_200_OK

    # ── tests ────────────────────────────────────────────────

    def test_both_private_is_false_for_another_player(self):
        self._match_showcase(False)
        self._training_shown(False)

        data = self._flags(self.other)

        self.assertIs(data["match_summary_visible"], False)
        self.assertIs(data["training_summary_visible"], False)

    def test_both_shown_is_true_for_another_player(self):
        self._match_showcase(True)
        self._training_shown(True)

        data = self._flags(self.other)

        self.assertIs(data["match_summary_visible"], True)
        self.assertIs(data["training_summary_visible"], True)

    def test_the_owner_always_sees_their_own(self):
        # Previewing your own profile must not need a toggle switched on first.
        self._match_showcase(False)
        self._training_shown(False)

        data = self._flags(self.player)

        self.assertIs(data["match_summary_visible"], True)
        self.assertIs(data["training_summary_visible"], True)

    def test_the_flags_agree_with_the_endpoints(self):
        username = self.player.username
        for match_on in (False, True):
            for training_on in (False, True):
                for viewer in (self.other, self.player, self.coach):
                    with self.subTest(
                        match=match_on, training=training_on, viewer=viewer.username
                    ):
                        self._match_showcase(match_on)
                        self._training_shown(training_on)

                        data = self._flags(viewer)

                        self.assertEqual(
                            data["match_summary_visible"],
                            self._endpoint_ok(f"/matches/summary/{username}", viewer),
                        )
                        self.assertEqual(
                            data["training_summary_visible"],
                            self._endpoint_ok(f"/training/summary/{username}", viewer),
                        )

    def test_a_coach_profile_has_neither(self):
        # Neither summary exists for a non-player, so both flags are False.
        self._auth(self.other)
        resp = self.client.get(details_url(self.coach.username), {"list_type": "full"})

        data = resp.data["data"]
        self.assertIs(data["match_summary_visible"], False)
        self.assertIs(data["training_summary_visible"], False)

    def test_the_mini_payload_does_not_carry_them(self):
        data = self._flags(self.other, list_type="mini")

        self.assertNotIn("match_summary_visible", data)
        self.assertNotIn("training_summary_visible", data)
