import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from botocore.exceptions import ClientError
from postgrest import SyncPostgrestClient

from src import main


class VolunteerNotificationTests(unittest.TestCase):
    submission_id = "784e24a7-7977-45a4-aebe-8240704563d5"

    def setUp(self):
        self.rows = {}
        self.requests = []
        client = SyncPostgrestClient("https://supabase.example.test")
        client.session.close()
        client.session = httpx.Client(
            base_url="https://supabase.example.test",
            transport=httpx.MockTransport(self.respond),
        )
        self.addCleanup(client.session.close)
        self.email = Mock()
        self.email.send_email.return_value = {"MessageId": "ses-message"}
        self.context = SimpleNamespace(
            aws_request_id="lambda-request",
            log_group_name="/aws/lambda/nerdfest-rsvp",
            log_stream_name="2026/11/29/[$LATEST]test",
        )
        for dependency in (
            patch.object(main, "supabase_client", return_value=client),
            patch.object(main, "volunteer_email_client", return_value=self.email),
            patch.dict(main.os.environ, {"AWS_REGION": "us-west-2"}),
        ):
            dependency.start()
            self.addCleanup(dependency.stop)

    def respond(self, request):
        self.requests.append(request)
        self.assertEqual(request.url.path, "/rsvp")
        if request.method == "POST":
            entry = json.loads(request.content)
            if "volunteer_submission_id" not in entry:
                return httpx.Response(201, json=[entry])
            self.assertIn("resolution=ignore-duplicates", request.headers["prefer"])
            self.rows.setdefault(entry["volunteer_submission_id"], {
                **entry, "created_at": "2026-11-29T20:00:00Z",
            })
            return httpx.Response(201)

        submission_id = request.url.params["volunteer_submission_id"].removeprefix("eq.")
        entry = self.rows[submission_id]
        if request.method == "PATCH":
            for column in ("volunteer_notification", "volunteer_confirmation"):
                required_state = request.url.params.get(column)
                if required_state and required_state != f"eq.{entry.get(column)}":
                    return httpx.Response(200, json=[])
            entry.update(json.loads(request.content))
        return httpx.Response(200, json=[entry])

    def submit(self, **changes):
        payload = {
            "rsvp_name": json.dumps({"first": "Jo", "last": "Example"}),
            "rsvp_contact": {
                "signup_type": "volunteer",
                "email": "jo@example.test",
                "phone": "2105550123",
                "comment": "I can bring <b>supplies</b>.",
                "other_volunteer_role": "Photography",
            },
            "rsvp_interests": ["volunteer-setup", "volunteer-other"],
            "rsvp_network": {"source": "other", "comment": "Work"},
            "volunteer_submission_id": self.submission_id,
            **changes,
        }
        response = main.lambda_handler(
            {
                "body": json.dumps(payload),
                "requestContext": {"http": {"sourceIp": "192.0.2.1"}},
                "headers": {"x-forwarded-for": "192.0.2.2"},
            },
            self.context,
        )
        return response["statusCode"], json.loads(response["body"])

    def test_returns_progress_messages_without_a_signup_or_database_request(self):
        response = main.lambda_handler({"body": '{"action":"signup-progress-messages"}'}, None)
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"messages": list(main.SIGNUP_PROGRESS_MESSAGES)})
        self.assertEqual(self.requests, [])
        self.email.send_email.assert_not_called()

    def test_signup_writes_only_an_optional_browser_uuid_to_whoami(self):
        browser_uuid = "e297ef37-8840-4b9e-9bbb-9be105feca2e"
        for metadata, expected in (
            ({"uuid": browser_uuid, "ip": "192.0.2.3", "resolution": "1920x1080"}, {"uuid": browser_uuid}),
            ({"uuid": "192.0.2.4"}, {}),
            (None, {}),
        ):
            with self.subTest(metadata=metadata):
                start = len(self.requests)
                self.assertEqual(
                    self.submit(rsvp_whoami=metadata, volunteer_submission_id=None)[0], 200
                )
                self.assertEqual(json.loads(self.requests[start].content)["whoami"], expected)

    def test_rejects_volunteer_submissions_without_contact_information(self):
        self.assertEqual(
            self.submit(rsvp_contact={"signup_type": "volunteer", "email": "", "phone": "  "}),
            (400, {"error": "contact_required"}),
        )
        self.assertEqual(self.requests, [])
        self.email.send_email.assert_not_called()

    def test_accepts_a_volunteer_signup_with_email_or_phone_alone(self):
        contacts = (
            {"email": "jo@example.test"},
            {"email": "jo+volunteer@events.example.test"},
            {"phone": "2105550123"},
            {"phone": "+1 (210) 555-0123"},
            {"phone": "+44 20 7946 0958"},
        )
        for contact in contacts:
            with self.subTest(contact=contact):
                self.assertEqual(self.submit(
                    rsvp_contact={"signup_type": "volunteer", **contact},
                    volunteer_submission_id=None,
                )[0], 200)
        self.assertEqual(len(self.rows), len(contacts))

    def test_rejects_invalid_phones_before_saving_or_sending(self):
        for phone in ("1", "+1 210 555", "210-ABC-0123", 2105550123):
            with self.subTest(phone=phone):
                self.assertEqual(
                    self.submit(rsvp_contact={"signup_type": "volunteer", "phone": phone}),
                    (400, {"error": "invalid_phone"}),
                )
        self.assertEqual(self.requests, [])
        self.email.send_email.assert_not_called()

    def test_normalizes_phone_before_saving_or_emailing_the_signup(self):
        numbers = (
            ("(210) 555-0123", "+12105550123"),
            ("1.210.555.0123", "+12105550123"),
            ("+1 (210) 555-0123", "+12105550123"),
            ("+44 20 7946 0958", "+442079460958"),
        )
        for supplied, normalized in numbers:
            with self.subTest(supplied=supplied):
                self.assertEqual(self.submit(
                    rsvp_contact={"signup_type": "volunteer", "phone": supplied},
                    volunteer_submission_id=None,
                )[0], 200)
                entry = list(self.rows.values())[-1]
                self.assertEqual(entry["contact"]["phone"], normalized)
                message = self.email.send_email.call_args.kwargs["Content"]["Simple"]["Body"]["Text"]["Data"]
                self.assertIn(f"Phone: {normalized}", message)

    def test_rejects_invalid_email_even_if_a_phone_is_provided(self):
        for email in ("jo", "jo@localhost", "jo@example..test", "jo@-mail.example.test"):
            with self.subTest(email=email):
                self.assertEqual(
                    self.submit(rsvp_contact={
                        "signup_type": "volunteer",
                        "email": email,
                        "phone": "2105550123",
                    }),
                    (400, {"error": "invalid_email"}),
                )
        self.assertEqual(self.requests, [])
        self.email.send_email.assert_not_called()

    def test_saves_and_sends_a_formatted_email_with_cloudwatch_links_once(self):
        self.assertEqual(self.submit(), (200, {"registered": True}))
        self.assertEqual(self.submit(), (200, {"registered": True}))
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(self.rows[self.submission_id]["volunteer_notification"], "sent")
        self.email.send_email.assert_called_once()
        email = self.email.send_email.call_args.kwargs
        self.assertEqual(email["FromEmailAddress"], "marc.alan.streeter@gmail.com")
        self.assertEqual(email["Destination"], {"ToAddresses": ["marc.alan.streeter@gmail.com"]})
        self.assertEqual(email["Content"]["Simple"]["Subject"]["Data"], "New NFE26 Signup")
        body = email["Content"]["Simple"]["Body"]
        self.assertIn("Jo Example", body["Text"]["Data"])
        self.assertIn("Photography", body["Html"]["Data"])
        self.assertIn("I can bring &lt;b&gt;supplies&lt;/b&gt;.", body["Html"]["Data"])
        self.assertIn("/log-events/2026$252F11$252F29$252F", body["Html"]["Data"])
        self.assertIn("All RSVP Lambda logs", body["Html"]["Data"])

    def test_retries_a_rejected_email_without_inserting_another_row(self):
        self.email.send_email.side_effect = ClientError(
            {"Error": {"Code": "MessageRejected"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
            "SendEmail",
        )
        self.assertEqual(self.submit()[0], 503)
        self.assertEqual(self.rows[self.submission_id]["volunteer_notification"], "pending")
        self.email.send_email.side_effect = None
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(len(self.rows), 1)

    @patch.dict(main.os.environ, {"VOLUNTEER_CONFIRMATION_FROM": "volunteer@example.org"})
    def test_confirms_an_email_signup_once_and_skips_phone_only_signups(self):
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.rows[self.submission_id]["volunteer_confirmation"], "sent")
        self.assertEqual(self.email.send_email.call_count, 2)
        confirmation = self.email.send_email.call_args.kwargs
        self.assertEqual(confirmation["FromEmailAddress"], "volunteer@example.org")
        self.assertEqual(confirmation["Destination"], {"ToAddresses": ["jo@example.test"]})
        text = confirmation["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn("Thanks for signing up", text)
        self.assertIn("will be in touch", text)
        self.assertIn("Not spam", text)
        self.assertEqual(self.submit(
            volunteer_submission_id=None,
            rsvp_contact={"signup_type": "volunteer", "phone": "2105550123", "email": ""},
        )[0], 200)
        self.assertEqual(self.email.send_email.call_count, 3)
        self.assertEqual(
            self.email.send_email.call_args.kwargs["Destination"],
            {"ToAddresses": [main.VOLUNTEER_EMAIL_ADDRESS]},
        )

    @patch.dict(main.os.environ, {"VOLUNTEER_CONFIRMATION_FROM": "volunteer@example.org"})
    def test_confirmation_rejection_preserves_signup_and_can_be_retried(self):
        self.email.send_email.side_effect = [
            {"MessageId": "organizer"},
            ClientError(
                {"Error": {"Code": "MessageRejected"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
                "SendEmail",
            ),
            {"MessageId": "confirmation"},
        ]
        self.assertEqual(self.submit(), (200, {"registered": True}))
        entry = self.rows[self.submission_id]
        self.assertEqual(entry["volunteer_notification"], "sent")
        self.assertEqual(entry["volunteer_confirmation"], "pending")
        self.assertEqual(self.submit(
            rsvp_contact={"signup_type": "volunteer", "email": "different@example.test"},
        )[0], 200)
        self.assertEqual(entry["volunteer_confirmation"], "sent")
        self.assertEqual(self.email.send_email.call_count, 3)
        self.assertEqual(
            self.email.send_email.call_args.kwargs["Destination"],
            {"ToAddresses": ["jo@example.test"]},
        )

    @patch.dict(main.os.environ, {"VOLUNTEER_CONFIRMATION_FROM": "volunteer@example.org"})
    def test_confirmation_with_unknown_outcome_is_not_repeated(self):
        self.email.send_email.side_effect = [{"MessageId": "organizer"}, TimeoutError()]
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.rows[self.submission_id]["volunteer_confirmation"], "sending")
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.email.send_email.call_count, 2)

    def test_does_not_repeat_a_send_with_an_unknown_outcome(self):
        self.email.send_email.side_effect = TimeoutError()
        self.assertEqual(self.submit()[0], 503)
        self.assertEqual(self.rows[self.submission_id]["volunteer_notification"], "sending")
        self.assertEqual(self.submit()[0], 503)
        self.email.send_email.assert_called_once()

    def test_rsvp_without_a_volunteer_role_still_uses_the_ordinary_insert(self):
        self.assertEqual(self.submit(
            rsvp_contact={"email": "jo@example.test"},
            rsvp_interests=["rsvp-event-3dprinting"],
        )[0], 200)
        self.assertEqual(self.rows, {})
        self.email.send_email.assert_not_called()

    def test_accepts_a_volunteer_only_form_without_a_selected_role_or_submission_id(self):
        self.assertEqual(self.submit(rsvp_interests=[], volunteer_submission_id=None)[0], 200)
        self.email.send_email.assert_called_once()

    def test_includes_rsvp_details_when_a_volunteer_role_is_selected_on_the_shared_form(self):
        self.assertEqual(self.submit(
            rsvp_contact={"email": "jo@example.test", "other_activity": "Miniature painting"},
            rsvp_total=3,
            rsvp_interests=["volunteer-setup", "rsvp-other"],
        )[0], 200)
        text = self.email.send_email.call_args.kwargs["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn("RSVP party size: 3", text)
        self.assertIn("Other activity interest: Miniature painting", text)
