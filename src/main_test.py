import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from botocore.exceptions import ClientError
from postgrest import SyncPostgrestClient

os.environ.setdefault("VOLUNTEER_EMAIL_ADDRESS", "organizer@example.org")
from src import main  # noqa: E402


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
        self.email = Mock()
        email = patch.object(main, "volunteer_email_client", return_value=self.email)
        email.start()
        self.addCleanup(email.stop)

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
        response = main.lambda_handler({
            "rsvp_name": "Example attendee",
            "rsvp_contact": {"email": "visitor@example.test"},
            "rsvp_whoami": {"uuid": self.visitor},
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
        self.assertNotIn("volunteer_submission_id", entry)
        self.email.send_email.assert_not_called()


class VolunteerNotificationTests(unittest.TestCase):
    submission_id = "784e24a7-7977-45a4-aebe-8240704563d5"

    def setUp(self):
        self.rows = {}
        self.sent = []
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
        if request.url.path == "/rpc/record_volunteer_email":
            record = json.loads(request.content)
            column = {
                "organizer_signup_notice": "volunteer_notification",
                "volunteer_signup_confirmation": "volunteer_confirmation",
            }[record["email_purpose"]]
            self.rows[record["submission_id"]][column] = "sent"
            self.sent.append(record)
            return httpx.Response(204)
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
        self.assertEqual(email["FromEmailAddress"], "organizer@example.org")
        self.assertEqual(email["Destination"], {"ToAddresses": ["organizer@example.org"]})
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
        self.email.send_email.side_effect = [
            {"MessageId": "organizer"}, {"MessageId": "confirmation"}, {"MessageId": "phone-organizer"},
        ]
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.submit()[0], 200)
        self.assertEqual(self.rows[self.submission_id]["volunteer_confirmation"], "sent")
        self.assertEqual(self.email.send_email.call_count, 2)
        confirmation = self.email.send_email.call_args.kwargs
        self.assertEqual(confirmation["FromEmailAddress"], "volunteer@example.org")
        self.assertEqual(confirmation["Destination"], {"ToAddresses": ["jo@example.test"]})
        text = confirmation["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn("Thanks for sending a request", text)
        self.assertIn("within 72 hours", text)
        self.assertIn(main.VOLUNTEER_SIGNUP_URL, text)
        self.assertIn("reply to this email", text)
        self.assertEqual(self.sent, [
            {"submission_id": self.submission_id, "email_purpose": "organizer_signup_notice",
             "recipient": main.VOLUNTEER_EMAIL_ADDRESS, "message_id": "organizer"},
            {"submission_id": self.submission_id, "email_purpose": "volunteer_signup_confirmation",
             "recipient": "jo@example.test", "message_id": "confirmation"},
        ])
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


class VolunteerEmailsAreRequiredTests(unittest.TestCase):
    """Organizers learn about volunteers only from these emails (2026-12-02: they were
    removed by accident and signups went unnoticed). Don't delete or loosen these tests
    without replacing the emails with another way organizers are told."""

    def setUp(self):
        self.rows = {}
        client = SyncPostgrestClient("https://supabase.example.test")
        client.session.close()
        client.session = httpx.Client(
            base_url="https://supabase.example.test",
            transport=httpx.MockTransport(self.respond),
        )
        self.addCleanup(client.session.close)
        self.email = Mock()
        self.email.send_email.return_value = {"MessageId": "ses-message"}
        for dependency in (
            patch.object(main, "supabase_client", return_value=client),
            patch.object(main, "volunteer_email_client", return_value=self.email),
        ):
            dependency.start()
            self.addCleanup(dependency.stop)

    def respond(self, request):
        if request.method == "POST":
            entry = json.loads(request.content)
            if "volunteer_submission_id" in entry:
                self.rows.setdefault(entry["volunteer_submission_id"], entry)
            return httpx.Response(201)
        entry = self.rows[request.url.params["volunteer_submission_id"].removeprefix("eq.")]
        if request.method == "PATCH":
            required = request.url.params.get("volunteer_notification")
            if required and required != f"eq.{entry.get('volunteer_notification')}":
                return httpx.Response(200, json=[])
            entry.update(json.loads(request.content))
        return httpx.Response(200, json=[entry])

    def signup(self, contact, interests):
        response = main.lambda_handler({"body": json.dumps({
            "rsvp_name": "Volunteer",
            "rsvp_contact": contact,
            "rsvp_interests": interests,
        })}, SimpleNamespace(aws_request_id="request"))
        return response["statusCode"]

    def test_each_way_to_volunteer_emails_the_organizer(self):
        ways = {
            "volunteer form": ({"signup_type": "volunteer", "phone": "2105550123"}, []),
            "volunteer role on the RSVP form": ({"email": "jo@example.test"}, ["volunteer-setup"]),
        }
        for way, (contact, interests) in ways.items():
            with self.subTest(way=way):
                self.email.send_email.reset_mock()
                self.assertEqual(self.signup(contact, interests), 200)
                self.email.send_email.assert_called_once()
                sent = self.email.send_email.call_args.kwargs
                self.assertEqual(sent["Destination"], {"ToAddresses": [main.VOLUNTEER_EMAIL_ADDRESS]})

    def test_a_signup_is_not_reported_as_done_when_the_organizer_email_fails(self):
        self.email.send_email.side_effect = ClientError(
            {"Error": {"Code": "MessageRejected"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
            "SendEmail",
        )
        self.assertEqual(self.signup({"signup_type": "volunteer", "phone": "2105550123"}, []), 503)

    def test_the_deploy_runs_these_tests_first(self):
        workflow = (Path(__file__).parent.parent / ".github/workflows/deploy.yml").read_text()
        live = [line.split("#", 1)[0] for line in workflow.splitlines()]
        self.assertTrue(any("unittest" in line for line in live), "the tests no longer run in CI")
        self.assertTrue(any("needs: test" in line for line in live), "deploy no longer waits for them")

    def test_the_deploy_passes_the_organizer_address(self):
        workflow = (Path(__file__).parent.parent / ".github/workflows/deploy.yml").read_text()
        self.assertIn("VOLUNTEER_EMAIL_ADDRESS: ${{ vars.VOLUNTEER_EMAIL_ADDRESS }}", workflow)
        self.assertIn("VOLUNTEER_EMAIL_ADDRESS: env.VOLUNTEER_EMAIL_ADDRESS", workflow)


class VolunteerProfileEmailTests(unittest.TestCase):
    def test_saving_an_email_updates_the_signed_in_accounts_profile(self):
        subject = "e297ef37-8840-4b9e-9bbb-9be105feca2e"
        client = Mock()
        table = client.table.return_value
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value = (
            SimpleNamespace(data=[{"email": "old@example.test"}])
        )

        email = main.volunteer_profile_email(
            client,
            subject,
            {"email": " new@example.test "},
            "account-volunteer-profile",
        )

        self.assertEqual(email, "new@example.test")
        table.upsert.assert_called_once_with(
            {"account_sub": subject, "email": "new@example.test"},
            on_conflict="account_sub",
            returning="minimal",
        )


class VolunteerSignupDetailsTests(unittest.TestCase):
    subject = "e297ef37-8840-4b9e-9bbb-9be105feca2e"

    def test_read_restores_signup_and_uses_the_verified_account_type(self):
        client = Mock()
        client.rpc.return_value.execute.return_value.data = {
            "profile": None,
            "signup": {
                "name": '{"first":"Alex","last":"Example"}',
                "interests": ["volunteer-setup"],
                "contact": {"phone": "+15125550123", "comment": "Notes"},
            },
        }
        with (
            patch.object(main, "volunteer_account_claims", return_value={"sub": self.subject}),
            patch.object(main, "supabase_client", return_value=client),
        ):
            response = main.lambda_handler({
                "action": "account-volunteer-details",
                "subject": "different-account",
                "account_type": "admin",
            }, None)
        self.assertEqual(response["statusCode"], 200)
        details = json.loads(response["body"])
        self.assertEqual(details["account_type"], "volunteer")
        self.assertEqual(details["profile"]["first_name"], "Alex")
        self.assertEqual(details["profile"]["phone"], "+15125550123")
        self.assertEqual(details["signup"]["contact"]["comment"], "Notes")
        client.rpc.assert_called_once_with("volunteer_signup_details", {"subject": self.subject})

    def test_new_signed_in_signup_sends_both_emails_without_event_preferences(self):
        client = Mock()
        email = Mock()
        email.send_email.side_effect = [{"MessageId": "organizer-message"}, {"MessageId": "confirmation-message"}]
        submission_id = "4f5e82bb-f458-4676-9a6d-592d98fd8155"
        signup = {
            "name": '{"first":"Alex","last":"Example"}',
            "contact": {"email": "alex@example.test", "signup_type": "volunteer"},
            "interests": [], "network": {}, "volunteer_account_sub": self.subject,
        }
        detail_rpc = Mock()
        audit_rpc = Mock()
        client.rpc.side_effect = lambda name, params: {
            "volunteer_signup_details": detail_rpc,
            "record_volunteer_email": audit_rpc,
        }[name]
        detail_rpc.execute.side_effect = [
            SimpleNamespace(data={"profile": None, "signup": signup, "organizer_notification_id": submission_id,
                                  "confirmation_id": submission_id}),
            SimpleNamespace(data={"profile": None, "signup": signup, "organizer_notification_id": None}),
        ]
        table = client.table.return_value
        pending_claim = table.update.return_value.eq.return_value.eq.return_value
        pending_claim.execute.return_value.data = [signup]
        pending_claim.eq.return_value.execute.return_value.data = [signup]
        request = {
            "action": "account-volunteer-save-signup",
            "profile": {
                "first_name": "Alex", "last_name": "Example", "email": "alex@example.test",
                "phone": "",
            },
            "volunteer_submission_id": self.subject,
            "rsvp_interests": [],
            "rsvp_contact": {"signup_notifications": False},
            "rsvp_network": {},
        }
        with (
            patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "volunteer@example.org"}),
            patch.object(main, "volunteer_account_claims", return_value={"sub": self.subject}),
            patch.object(main, "supabase_client", return_value=client),
            patch.object(main, "volunteer_email_client", return_value=email),
        ):
            for _ in range(2):
                response = main.lambda_handler(request, None)
                self.assertEqual(response["statusCode"], 200)
                details = json.loads(response["body"])
                self.assertNotIn("organizer_notification_id", details)
                self.assertNotIn("confirmation_id", details)
        params = client.rpc.call_args.args[1]
        self.assertIs(params["signup_changes"]["contact"]["signup_notifications"], False)
        self.assertNotIn("event_updates", params["profile_changes"])
        self.assertEqual(email.send_email.call_count, 2)
        organizer, confirmation = email.send_email.call_args_list
        self.assertEqual(organizer.kwargs["Destination"], {"ToAddresses": [main.VOLUNTEER_EMAIL_ADDRESS]})
        self.assertEqual(confirmation.kwargs["Destination"], {"ToAddresses": ["alex@example.test"]})
        text = confirmation.kwargs["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn("View or update your volunteer signup", text)
        self.assertIn("https://www.nerdfestexpo.com/volunteer/\n", text)
        self.assertNotIn("/volunteer/account", text)
        self.assertEqual(audit_rpc.execute.call_count, 2)

    def test_contact_save_validates_channels_and_normalizes_phone(self):
        client = Mock()
        client.rpc.return_value.execute.return_value.data = {"profile": None, "signup": None}
        profile = {
            "first_name": "Alex", "last_name": "Example", "email": "",
            "phone": "512-555-0123", "event_updates": ["email"],
        }
        request = {"action": "account-volunteer-save-profile", "profile": profile}
        with (
            patch.object(main, "volunteer_account_claims", return_value={"sub": self.subject}),
            patch.object(main, "supabase_client", return_value=client),
        ):
            self.assertEqual(main.lambda_handler(request, None)["statusCode"], 400)
            client.rpc.assert_not_called()
            profile["event_updates"] = ["sms"]
            self.assertEqual(main.lambda_handler(request, None)["statusCode"], 200)
            client.rpc.assert_called_once_with("volunteer_signup_details", {
                "subject": self.subject,
                "profile_changes": {**profile, "phone": "+15125550123"},
            })
            profile.pop("event_updates")
            self.assertEqual(main.lambda_handler(request, None)["statusCode"], 200)
            self.assertNotIn("event_updates", client.rpc.call_args.args[1]["profile_changes"])


class SesConfigurationSetTests(unittest.TestCase):
    """Sends go through the tagged configuration set only once SES_CONFIGURATION_SET is deployed."""

    def send(self, env):
        from botocore.stub import Stubber

        main.volunteer_email_client.cache_clear()
        self.addCleanup(main.volunteer_email_client.cache_clear)
        message = {
            "FromEmailAddress": "sender@example.test",
            "Destination": {"ToAddresses": ["volunteer@example.test"]},
            "Content": {"Simple": {"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}}},
        }
        credentials = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-west-2"}
        with patch.dict("os.environ", {**credentials, **env}, clear=True):
            client = main.volunteer_email_client()
            with Stubber(client) as stub:
                expected = dict(message, **({"ConfigurationSetName": env["SES_CONFIGURATION_SET"]} if env else {}))
                stub.add_response("send_email", {"MessageId": "m"}, expected)
                client.send_email(**message)
                stub.assert_no_pending_responses()

    def test_sends_through_the_configured_set(self):
        self.send({"SES_CONFIGURATION_SET": "nerdfest"})

    def test_sends_without_a_set_until_one_is_configured(self):
        self.send({})
