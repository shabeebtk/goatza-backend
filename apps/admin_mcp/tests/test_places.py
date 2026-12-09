"""
find_place and place_location: Google Places through places_service, as the
app's trial form uses it. The Google client's two calls are mocked (and its
one network function refuses to run); places_service itself — validation,
the daily budget, the usage counters — runs for real against the test cache.
"""

import uuid

from django.core.cache import cache
from django.test import override_settings

from apps.admin_mcp.models import Run
from apps.admin_mcp.tests.base import AdminMcpTestCase, ToolCallTestCase, call, caller, make_user
from apps.admin_mcp.tests.test_trials import TrialsTestCase
from apps.admin_mcp.tools.base import REGISTRY, validate_args
from apps.admin_mcp.tools.places import NO_COORDINATES, NOT_FOUND
from apps.places.services import places_service
from apps.places.services.google_places_client import (
    GooglePlacesNotConfigured,
    GooglePlacesNotFound,
    GooglePlacesRateLimited,
    GooglePlacesTimeout,
    GooglePlacesUnavailable,
)
from services.location.location_service import LocationService

CLIENT = "apps.places.services.google_places_client"
PLACES = {
    "GOOGLE_PLACES_API_KEY": "test-key",
    "PLACES_DAILY_CAP_AUTOCOMPLETE": 50,
    "PLACES_DAILY_CAP_DETAILS": 50,
}


def prediction(place_id, name, secondary):
    return {"placePrediction": {
        "placeId": place_id,
        "text": {"text": f"{name}, {secondary}"},
        "structuredFormat": {"mainText": {"text": name}, "secondaryText": {"text": secondary}},
        "types": ["stadium", "point_of_interest"],
    }}


PREDICTIONS = {"suggestions": [
    prediction("ChIJ1", "Ambedkar Stadium", "Kochi, Kerala, India"),
    {"queryPrediction": {"text": {"text": "ambedkar stadium near me"}}},  # nothing to pick
    prediction("ChIJ2", "Ambedkar Stadium Annex", "Kochi, Kerala, India"),
    {"placePrediction": {"text": {"text": "No id"}}},  # no placeId: dropped
    prediction("ChIJ3", "Ambedkar Ground", "Kannur, Kerala, India"),
    prediction("ChIJ4", "Ambedkar Turf", "Thrissur, Kerala, India"),
    prediction("ChIJ5", "Ambedkar Arena", "Kozhikode, Kerala, India"),
    prediction("ChIJ6", "Ambedkar Park", "Palakkad, Kerala, India"),
]}

COMPONENTS = [
    {"longText": "Kochi", "shortText": "Kochi", "types": ["locality", "political"]},
    {"longText": "Ernakulam", "shortText": "EKM", "types": ["administrative_area_level_2", "political"]},
    {"longText": "Kerala", "shortText": "KL", "types": ["administrative_area_level_1", "political"]},
    {"longText": "India", "shortText": "in", "types": ["country", "political"]},
]
VENUE = {
    "location": {"latitude": 9.9707, "longitude": 76.2994},
    "addressComponents": COMPONENTS,
    "types": ["stadium", "point_of_interest", "establishment"],
}
CITY = {
    "location": {"latitude": 9.9312, "longitude": 76.2673},
    "addressComponents": COMPONENTS,
    "types": ["locality", "political"],
}


class GoogleMocked:
    """The client's two Google calls, mocked; its network function refuses."""

    def mock_google(self):
        self.autocomplete = self.patch(f"{CLIENT}.autocomplete", return_value=PREDICTIONS)
        self.details = self.patch(f"{CLIENT}.place_details", return_value=VENUE)
        self.patch(f"{CLIENT}._send", side_effect=AssertionError("the network must never be called"))


@override_settings(**PLACES)
class PlaceToolsTestCase(GoogleMocked, AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        self.mock_google()

    def find(self, **args):
        spec = REGISTRY["find_place"]
        self.assertEqual(validate_args(spec.input_schema, args), [], args)
        return spec.handler(call(self.ops, **args))

    def locate(self, **args):
        spec = REGISTRY["place_location"]
        args = {"place_id": "ChIJ1", "session": str(uuid.uuid4()), "name": "Ambedkar Stadium", **args}
        self.assertEqual(validate_args(spec.input_schema, args), [], args)
        return spec.handler(call(self.ops, **args))


class FindPlaceTests(PlaceToolsTestCase):

    def test_results_are_mapped_and_at_most_five(self):
        outcome = self.find(query="Ambedkar Stadium, Kochi")

        self.assertFalse(outcome.is_error, outcome.text)
        results = outcome.payload["results"]
        self.assertEqual(len(results), 5)
        self.assertEqual(results[0], {
            "place_id": "ChIJ1",
            "name": "Ambedkar Stadium",
            "label": "Ambedkar Stadium, Kochi, Kerala, India",
            "secondary": "Kochi, Kerala, India",
        })
        self.assertEqual([r["place_id"] for r in results], ["ChIJ1", "ChIJ2", "ChIJ3", "ChIJ4", "ChIJ5"])
        self.assertNotIn("note", outcome.payload)

    def test_the_session_is_a_fresh_v4_token_and_is_what_google_got(self):
        first = self.find(query="Ambedkar Stadium").payload["session"]
        second = self.find(query="Ambedkar Stadium").payload["session"]

        self.assertEqual(uuid.UUID(first).version, 4)
        self.assertNotEqual(first, second)
        sent = [c.kwargs["session_token"] for c in self.autocomplete.call_args_list]
        self.assertEqual(sent, [first, second])

    def test_mode_and_near_reach_google_as_the_app_sends_them(self):
        self.find(query="Kochi", mode="city", near={"latitude": 10.0, "longitude": 76.3})
        self.find(query="Ambedkar Stadium")

        city, place = self.autocomplete.call_args_list
        self.assertEqual(city.kwargs["included_primary_types"], places_service.city_primary_types())
        self.assertEqual((city.kwargs["latitude"], city.kwargs["longitude"]), (10.0, 76.3))
        self.assertIsNone(place.kwargs["included_primary_types"])
        self.assertIsNone(place.kwargs["latitude"])

    def test_every_search_is_counted_against_the_budget(self):
        self.find(query="Ambedkar Stadium")
        self.find(query="Ambedkar Stadium, Kochi")

        self.assertEqual(places_service.autocomplete_usage(), 2)

    def test_no_matches_says_what_to_try(self):
        self.autocomplete.return_value = {"suggestions": []}

        outcome = self.find(query="Nowhere at all")

        self.assertEqual(outcome.payload["results"], [])
        self.assertIn("venue with its city", outcome.payload["note"])

    @override_settings(GOOGLE_PLACES_API_KEY=None)
    def test_not_configured_is_a_clear_tool_error(self):
        self.autocomplete.side_effect = GooglePlacesNotConfigured("GOOGLE_PLACES_API_KEY is not set")

        outcome = self.find(query="Ambedkar Stadium")

        self.assertEqual(outcome.status, "error")
        self.assertEqual(
            outcome.text,
            "Error: Place search isn't available right now (it isn't configured on this server). "
            "Ask the person for the exact venue, or try later.",
        )

    def test_a_spent_budget_is_a_clear_tool_error_and_google_is_not_asked(self):
        cache.set(places_service.usage_key(places_service.SKU_AUTOCOMPLETE), 50, 60)

        outcome = self.find(query="Ambedkar Stadium")

        self.assertEqual(outcome.status, "error")
        self.assertIn("(today's search budget is used up)", outcome.text)
        self.assertIn("Ask the person for the exact venue, or try later.", outcome.text)
        self.autocomplete.assert_not_called()

    def test_google_failures_are_clear_tool_errors(self):
        cases = [
            (GooglePlacesUnavailable("502"), "(Google answered with an error)"),
            (GooglePlacesTimeout("slow"), "(Google didn't answer in time)"),
            (GooglePlacesRateLimited("429"), "(Google's quota is used up for now)"),
        ]
        for error, reason in cases:
            with self.subTest(type(error).__name__):
                self.autocomplete.side_effect = error
                outcome = self.find(query="Ambedkar Stadium")
                self.assertEqual(outcome.status, "error")
                self.assertIn(f"Place search isn't available right now {reason}.", outcome.text)

    def test_a_short_query_is_named(self):
        outcome = self.find(query="ab")

        self.assertEqual(outcome.text, "Error: query: Search needs at least 3 characters.")
        self.autocomplete.assert_not_called()

    def test_an_unexpected_failure_still_never_raises(self):
        # Not a Google failure (places_service turns those into its own
        # errors): something inside the service itself.
        self.patch("apps.places.services.places_service.autocomplete", side_effect=RuntimeError("boom"))

        with self.assertLogs("apps.admin_mcp.tools.places", level="ERROR"):
            outcome = self.find(query="Ambedkar Stadium")

        self.assertEqual(outcome.status, "error")
        self.assertIn("Place search isn't available right now", outcome.text)


class PlaceLocationTests(PlaceToolsTestCase):

    def test_details_get_the_same_session(self):
        session = self.find(query="Ambedkar Stadium").payload["session"]

        self.locate(place_id="ChIJ1", session=session)

        self.details.assert_called_once_with(place_id="ChIJ1", session_token=session)
        self.assertEqual(places_service.details_usage(), 1)

    def test_a_venue_is_a_place_in_the_trial_forms_shape(self):
        location = self.locate().payload["location"]

        self.assertEqual(location, {
            "provider": "google",
            "external_id": "ChIJ1",
            "name": "Ambedkar Stadium",
            "type": "place",
            "city": "Kochi",
            "state": "Kerala",
            "country": "India",
            "country_code": "IN",
            "latitude": 9.9707,
            "longitude": 76.2994,
        })
        # Exactly the keys the app's location service reads, unchanged by it.
        self.assertEqual(LocationService.normalize_data(location), location)

    def test_a_city_result_is_a_city(self):
        self.details.return_value = CITY

        location = self.locate(place_id="ChIJkochi", name="Kochi").payload["location"]

        self.assertEqual(location["type"], "city")
        self.assertEqual((location["name"], location["external_id"]), ("Kochi", "ChIJkochi"))

    def test_no_coordinates_is_the_error(self):
        for payload in ({**VENUE, "location": {}}, {k: v for k, v in VENUE.items() if k != "location"}):
            with self.subTest(payload.get("location")):
                self.details.return_value = payload
                outcome = self.locate()
                self.assertEqual(outcome.status, "error")
                self.assertEqual(outcome.text, f"Error: {NO_COORDINATES}")
        self.assertEqual(NO_COORDINATES, "Google has no coordinates for this place; pick another result.")

    def test_a_place_google_no_longer_knows(self):
        self.details.side_effect = GooglePlacesNotFound("404")

        outcome = self.locate()

        self.assertEqual(outcome.text, f"Error: {NOT_FOUND}")

    def test_a_bad_session_is_refused_before_google(self):
        outcome = self.locate(session="not-a-session")

        self.assertEqual(
            outcome.text,
            "Error: session: Invalid search session token. Pass the session find_place returned with this result.",
        )
        self.details.assert_not_called()

    def test_a_spent_details_budget(self):
        cache.set(places_service.usage_key(places_service.SKU_DETAILS), 50, 60)

        outcome = self.locate()

        self.assertIn("(today's search budget is used up)", outcome.text)
        self.details.assert_not_called()

    def test_the_name_is_required(self):
        schema = REGISTRY["place_location"].input_schema

        self.assertTrue(validate_args(schema, {"place_id": "ChIJ1", "session": str(uuid.uuid4())}))


@override_settings(**PLACES)
class PlaceToolRunRowTests(GoogleMocked, ToolCallTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        self.mock_google()

    def locate(self, **args):
        # run_tool's own `name` parameter is the tool's name; place_location
        # takes a `name` argument too.
        from apps.admin_mcp.tools.base import execute_tool_sync

        return execute_tool_sync("place_location", args, caller(self.ops))

    def test_each_call_writes_a_run_row_and_starts_with_the_environment(self):
        outcome, text = self.run_tool(self.ops, "find_place", query="Ambedkar Stadium, Kochi")
        session = outcome.payload["session"]
        located, _ = self.locate(place_id="ChIJ1", session=session, name="Ambedkar Stadium")

        self.assertTrue(text.startswith("[LOCAL]\n"))
        self.assertFalse(located.is_error)
        runs = list(Run.objects.order_by("created_at").values_list("tool", "mode", "status"))
        self.assertEqual(runs, [("find_place", "read", "ok"), ("place_location", "read", "ok")])
        self.assertEqual(Run.objects.get(tool="place_location").args["session"], session)

    def test_a_failure_is_an_error_answer_and_a_run_row_never_an_exception(self):
        cache.set(places_service.usage_key(places_service.SKU_AUTOCOMPLETE), 50, 60)
        self.details.side_effect = GooglePlacesUnavailable("500")

        found, found_text = self.run_tool(self.ops, "find_place", query="Ambedkar Stadium")
        located, located_text = self.locate(place_id="ChIJ1", session=str(uuid.uuid4()), name="Ambedkar Stadium")

        self.assertTrue(found.is_error)
        self.assertIn("today's search budget is used up", found_text)
        self.assertTrue(located.is_error)
        self.assertIn("Google answered with an error", located_text)
        self.assertEqual(
            sorted(Run.objects.values_list("tool", "status")),
            [("find_place", "error"), ("place_location", "error")],
        )


@override_settings(**PLACES)
class PlaceLocationInATrialTests(GoogleMocked, TrialsTestCase):

    def setUp(self):
        super().setUp()
        self.mock_google()

    def test_the_location_passes_the_trial_form_and_a_preview_is_ok(self):
        from apps.recruitments.serializers.recruitment_serializers import RecruitmentLocationInputSerializer

        session = REGISTRY["find_place"].handler(call(self.ops, query="Ambedkar Stadium, Kochi")).payload["session"]
        location = REGISTRY["place_location"].handler(
            call(self.ops, place_id="ChIJ1", session=session, name="Ambedkar Stadium")
        ).payload["location"]
        serializer = RecruitmentLocationInputSerializer(data=location)
        self.assertTrue(serializer.is_valid(), serializer.errors)

        trial = self.trial(location=location)
        trial["sessions"] = [{"date": "2030-06-15", "start_time": "09:00", "venue_name": "Ambedkar Stadium",
                              "location": location}]
        out = self.post([trial])

        report = out["trials"][0]
        self.assertTrue(report["ok"], report)
        self.assertNotIn("hint", report)
        self.assertEqual(report["preview"]["sessions"][0]["city"], "Kochi")
