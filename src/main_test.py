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
    browser_uuid = "e297ef37-8840-4b9e-9bbb-9be105feca2e"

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
        self.email.get_email_identity.return_value = {"VerifiedForSendingStatus": False}
        self.context = SimpleNamespace(
            aws_request_id="lambda-request",
            log_group_name="/aws/lambda/nerdfest-rsvp",
            log_stream_name="2026/11/29/[$LATEST]test",
        )
        for dependency in (
            patch.object(main, "supabase_client", return_value=client),
            patch.object(main, "volunteer_email_client", return_value=self.email),
            patch.object(main, "volunteer_text_address", return_value="text-gateway@example.test"),
            patch.dict(main.os.environ, {"AWS_REGION": "us-west-2"}),
        ):
            dependency.start()
            self.addCleanup(dependency.stop)

    def respond(self, request):
        self.requests.append(request)
        self.assertEqual(request.url.path, "/rsvp")
        if "whoami->>uuid" in request.url.params:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["select"], "id")
            self.assertEqual(request.url.params["volunteer_notification"], "eq.sent")
            return httpx.Response(200, json=[
                {"id": 1} for row in self.rows.values()
                if row["volunteer_notification"] == "sent"
                and request.url.params["whoami->>uuid"] == f'eq.{row["whoami"]["uuid"]}'
            ])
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
            required_state = request.url.params.get("volunteer_notification")
            if required_state and required_state != f'eq.{entry["volunteer_notification"]}':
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
            "rsvp_whoami": {"uuid": self.browser_uuid},
            "volunteer_submission_id": self.submission_id,
            **changes,
        }
        response = main.lambda_handler(
            {"body": json.dumps(payload), "requestContext": {"http": {"sourceIp": "127.0.0.1"}}},
            self.context,
        )
        return response["statusCode"], json.loads(response["body"])

    def lookup(self, browser_uuid):
        request = {"action": "volunteer-signup-status", "browser_uuid": browser_uuid}
        response = main.lambda_handler({"body": json.dumps(request)}, self.context)
        return response["statusCode"], json.loads(response["body"])

    def test_status_reports_only_whether_this_browser_has_a_confirmed_signup(self):
        self.assertEqual(self.lookup(self.browser_uuid), (200, {"registered": False}))
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.lookup(self.browser_uuid), (200, {"registered": True}))
        another_browser = "379413cd-933e-45c6-85fc-6bf7f56ec04f"
        self.assertEqual(self.lookup(another_browser), (200, {"registered": False}))
        self.assertEqual(self.lookup("invalid"), (400, {"error": "invalid_browser_uuid"}))
        self.email.send_email.assert_called_once()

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

    def test_sends_a_separate_short_alert_to_the_verified_text_gateway(self):
        self.email.get_email_identity.return_value = {"VerifiedForSendingStatus": True}
        self.assertEqual(self.submit()[0], 200)
        self.email.get_email_identity.assert_called_once_with(EmailIdentity="text-gateway@example.test")
        primary, alert = [call.kwargs for call in self.email.send_email.call_args_list]
        self.assertEqual(primary["Destination"], {"ToAddresses": ["marc.alan.streeter@gmail.com"]})
        self.assertEqual(alert["Destination"], {"ToAddresses": ["text-gateway@example.test"]})
        self.assertEqual(set(alert["Content"]["Simple"]["Body"]), {"Text"})
        self.assertNotIn("jo@example.test", alert["Content"]["Simple"]["Body"]["Text"]["Data"])

    def test_gateway_failure_does_not_undo_the_signup_or_repeat_the_primary_email(self):
        self.email.get_email_identity.return_value = {"VerifiedForSendingStatus": True}
        rejected = ClientError(
            {"Error": {"Code": "MessageRejected"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
            "SendEmail",
        )
        self.email.exceptions.TooManyRequestsException = type("TooManyRequestsException", (Exception,), {})
        self.email.send_email.side_effect = [{"MessageId": "ses-message"}, rejected]
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.rows[self.submission_id]["volunteer_notification"], "sent")
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.email.send_email.call_count, 2)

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
