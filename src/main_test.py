import json
import unittest
from unittest.mock import patch

import httpx
from postgrest import SyncPostgrestClient

from src import main


class EventAlertTests(unittest.TestCase):
    visitor = "e297ef37-8840-4b9e-9bbb-9be105feca2e"

    def setUp(self):
        self.requests = []
        self.rsvp_rows = []
        self.alert_rows = []
        self.client = SyncPostgrestClient("https://supabase.example.test")
        self.client.session.close()
        self.client.session = httpx.Client(
            base_url="https://supabase.example.test",
            transport=httpx.MockTransport(self.respond),
        )
        self.addCleanup(self.client.session.close)
        dependency = patch.object(main, "supabase_client", return_value=self.client)
        self.get_client = dependency.start()
        self.addCleanup(dependency.stop)

    def respond(self, request):
        self.requests.append(request)
        if request.method == "GET":
            rows = self.rsvp_rows if request.url.path == "/rsvp" else self.alert_rows
            return httpx.Response(200, json=rows)
        return httpx.Response(201)

    def subscribe(self, **changes):
        request = {
            "action": "event-alert-subscribe",
            "browser_uuid": self.visitor,
            "event_id": "2026-nerd-culture-trivia",
            "channel": "email",
            **changes,
        }
        response = main.lambda_handler({"body": json.dumps(request)}, None)
        return response["statusCode"], json.loads(response["body"])

    def test_reuses_rsvp_contact_without_returning_it_to_the_browser(self):
        self.rsvp_rows = [{"contact": {"email": "visitor@example.test"}}]
        self.assertEqual(self.subscribe(), (200, {"registered": True}))
        lookup, insert = self.requests
        self.assertEqual(lookup.url.params["whoami->>uuid"], f"eq.{self.visitor}")
        self.assertEqual(insert.url.path, "/event_alerts")
        self.assertEqual(json.loads(insert.content)["destination"], "visitor@example.test")
        self.assertIn("resolution=merge-duplicates", insert.headers["prefer"])

    def test_signup_keeps_only_the_browser_id_from_older_clients(self):
        payload = {
            "rsvp_name": "Example attendee",
            "rsvp_contact": {"email": "visitor@example.test"},
            "rsvp_whoami": {
                "uuid": self.visitor,
                "languages": "en-US",
                "resolution": "1920x1080",
                "orientation": "landscape-primary",
                "touch": False,
            },
        }
        event = {
            "requestContext": {"http": {"sourceIp": "192.0.2.1"}},
            "headers": {"x-forwarded-for": "192.0.2.2"},
        }
        self.assertEqual(main.parse_entry(event, payload)["whoami"], {"uuid": self.visitor})

        for value in ({}, None, {"uuid": "invalid"}):
            with self.subTest(value=value):
                payload["rsvp_whoami"] = value
                self.assertEqual(main.parse_entry(event, payload)["whoami"], {})

    def test_requests_contact_when_no_saved_destination_exists(self):
        self.assertEqual(self.subscribe(channel="sms"), (409, {"error": "contact_required"}))
        self.assertTrue(all(request.method == "GET" for request in self.requests))
        self.assertEqual(self.requests[1].url.params["channel"], "eq.sms")

    def test_accepts_a_new_mobile_number_without_a_lookup(self):
        self.assertEqual(
            self.subscribe(channel="sms", destination="(210) 555-0123"),
            (200, {"registered": True}),
        )
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.requests[0].content)["destination"], "+12105550123")

    def test_rejects_invalid_browser_ids_and_destinations_before_contact_lookup(self):
        self.assertEqual(self.subscribe(browser_uuid="bad"), (400, {"error": "invalid_request"}))
        self.assertEqual(self.subscribe(destination="not-an-email"), (400, {"error": "invalid_contact"}))
        self.get_client.assert_not_called()

    def test_reservation_lookup_returns_only_a_boolean(self):
        event = {"action": "reservation-exists", "kind": "attendee", "reservation_id": self.visitor}
        self.assertIs(json.loads(main.lambda_handler(event, None)["body"]), False)
        self.rsvp_rows = [{"id": 3}]
        self.assertIs(json.loads(main.lambda_handler(event, None)["body"]), True)
        lookup = self.requests[-1]
        self.assertEqual(lookup.url.params["select"], "id")
        self.assertEqual(lookup.url.params["whoami->>uuid"], f"eq.{self.visitor}")
        self.assertIn("signup_type.neq.volunteer", lookup.url.params["or"])

        event["kind"] = "volunteer"
        self.assertIs(json.loads(main.lambda_handler(event, None)["body"]), True)
        self.assertEqual(self.requests[-1].url.params["volunteer_submission_id"], "not.is.null")

    def test_invalid_reservation_id_does_not_query_the_database(self):
        response = main.lambda_handler(
            {"action": "reservation-exists", "kind": "attendee", "reservation_id": "invalid"},
            None,
        )
        self.assertEqual(response["statusCode"], 400)
        self.assertIs(json.loads(response["body"]), False)
        self.get_client.assert_not_called()

    def test_signup_saves_details_without_returning_them(self):
        for signup_type in ("attendee", "volunteer"):
            with self.subTest(signup_type=signup_type):
                self.requests.clear()
                response = main.lambda_handler({
                    "rsvp_name": "Example attendee",
                    "rsvp_contact": {"email": "visitor@example.test", "signup_type": signup_type},
                    "rsvp_whoami": {"uuid": self.visitor},
                    "volunteer_submission_id": "784e24a7-7977-45a4-aebe-8240704563d5",
                }, None)
                self.assertEqual(response["statusCode"], 200)
                self.assertEqual(json.loads(response["body"]), {"registered": True})
                (write,) = self.requests
                self.assertEqual(write.url.path, "/rsvp")
                self.assertEqual(write.method, "POST")
                self.assertIn("return=minimal", write.headers["prefer"])
                entry = json.loads(write.content)
                self.assertEqual(entry["contact"]["email"], "visitor@example.test")
                self.assertEqual(entry["whoami"], {"uuid": self.visitor})
                self.assertEqual("volunteer_submission_id" in entry, signup_type == "volunteer")
                if signup_type == "volunteer":
                    self.assertIn("resolution=ignore-duplicates", write.headers["prefer"])
