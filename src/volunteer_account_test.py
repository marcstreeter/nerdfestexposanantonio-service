import json
import time
import unittest
from unittest.mock import Mock, patch

import httpx
import jwt
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa
from postgrest import SyncPostgrestClient

from src import main


class VolunteerAccountTests(unittest.TestCase):
    visitor = "e297ef37-8840-4b9e-9bbb-9be105feca2e"

    def setUp(self):
        self.requests = []
        self.rsvp_rows = []
        self.note_rows = []
        self.alert_rows = []
        self.profile_rows = {}
        self.deletion_claim = None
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
        if request.url.path in ("/rpc/request_account_deletion", "/rpc/delete_volunteer_account"):
            return httpx.Response(204)
        if request.url.path == "/rpc/request_account_deletion_with_confirmation":
            claim, self.deletion_claim = self.deletion_claim, None
            return httpx.Response(200, json=claim, headers={"Content-Type": "application/json"})
        if request.url.path == "/rpc/finish_account_deletion_confirmation":
            return httpx.Response(204)
        if request.url.path == "/rpc/resolve_account_deletion_request":
            return httpx.Response(200, json=True)
        if request.url.path == "/volunteer_profiles":
            if request.method == "GET":
                key = request.url.params["account_sub"].removeprefix("eq.")
                email = self.profile_rows.get(key)
                return httpx.Response(200, json=[{"email": email}] if email else [])
            profile = json.loads(request.content)
            self.profile_rows.setdefault(profile["account_sub"], profile["email"])
            return httpx.Response(201)
        if request.method == "GET":
            if request.url.path == "/admin_user_notes":
                return httpx.Response(200, json=self.note_rows)
            if request.url.params.get("select") == "volunteer_submission_id,volunteer_notification":
                entry = json.loads(self.requests[-2].content)
                return httpx.Response(200, json=[{
                    "volunteer_submission_id": entry["volunteer_submission_id"],
                    "volunteer_notification": entry["volunteer_notification"],
                }])
            rows = self.rsvp_rows if request.url.path in ("/rsvp", "/admin_volunteer_signups") else self.alert_rows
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

    def test_admin_permissions_include_volunteer_permissions(self):
        volunteer = main.account_permissions({"cognito:groups": ["volunteer"]})
        admin = main.account_permissions({"cognito:groups": ["admin"]})
        self.assertIn(main.OWN_VOLUNTEER_SIGNUP, volunteer)
        self.assertEqual(admin - volunteer, {
            main.VIEW_VOLUNTEER_SIGNUPS,
            main.EDIT_VOLUNTEER_REVIEWS,
            main.VIEW_USERS,
            main.EDIT_USER_ROLES,
            main.EDIT_USER_NOTES,
            main.DELETE_USERS,
            main.VIEW_PAGE_ACTIVITY,
        })
        self.assertTrue(volunteer < admin)

    def test_page_view_sends_only_the_page_key_to_supabase(self):
        response = main.lambda_handler({
            "headers": {"User-Agent": "Example browser"},
            "requestContext": {"http": {"sourceIp": "192.0.2.1"}},
            "body": json.dumps({"action": "record-page-view", "page": "events"}),
        }, None)

        self.assertEqual(response["statusCode"], 204)
        self.assertEqual([request.url.path for request in self.requests], ["/rpc/record_page_view"])
        self.assertEqual(json.loads(self.requests[0].content), {"page_key": "events"})

    def test_page_view_rejects_unknown_pages_and_extra_data(self):
        for fields in ({"page": "admin"}, {"page": "home", "id": "visitor"}):
            with self.subTest(fields=fields):
                response = main.lambda_handler({
                    "body": json.dumps({"action": "record-page-view", **fields}),
                }, None)
                self.assertEqual(response["statusCode"], 400)
        self.assertEqual(self.requests, [])

    def test_self_service_deletion_requires_authentication(self):
        response = main.lambda_handler({
            "body": json.dumps({"action": "account-delete", "confirmation": "Delete my account"}),
        }, None)
        self.assertEqual(response["statusCode"], 401)
        self.assertEqual(self.requests, [])

    @patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "sender@example.test"})
    def test_self_service_deletion_checks_phrase_and_emails_the_deleted_account(self):
        directory = Mock()
        directory.admin_get_user.return_value = {
            "Username": "signed-in-user",
            "UserAttributes": [
                {"Name": "sub", "Value": self.visitor},
                {"Name": "email", "Value": "person@example.test"},
            ],
        }
        claims = {"sub": self.visitor, "username": "signed-in-user"}
        payload = {"action": "account-delete", "username": "another-user"}
        with (
            patch.object(main, "volunteer_account_claims", return_value=claims),
            patch.object(main, "user_directory", return_value=(directory, "pool")),
            patch.object(main, "volunteer_email_client") as email_client,
        ):
            send = email_client.return_value.send_email

            def accept_email(**_):
                directory.admin_delete_user.assert_called_once()
                self.assertEqual(self.requests[-1].url.path, "/rpc/delete_volunteer_account")
                return {"MessageId": "account-deleted"}

            send.side_effect = accept_email
            payload["confirmation"] = "Delete the account someone-else@example.test"
            response = main.lambda_handler({"body": json.dumps(payload)}, None)
            self.assertEqual(response["statusCode"], 400)
            directory.admin_disable_user.assert_not_called()
            directory.admin_delete_user.assert_not_called()
            self.assertEqual(self.requests, [])
            send.assert_not_called()

            payload["confirmation"] = "Delete my account"
            response = main.lambda_handler({"body": json.dumps(payload)}, None)

        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"deleted": True})
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["Destination"], {"ToAddresses": ["person@example.test"]})
        self.assertIn("has been deleted", send.call_args.kwargs["Content"]["Simple"]["Subject"]["Data"])
        directory.admin_get_user.assert_called_with(UserPoolId="pool", Username="signed-in-user")
        directory.admin_disable_user.assert_called_once_with(UserPoolId="pool", Username="signed-in-user")
        directory.admin_delete_user.assert_called_once_with(UserPoolId="pool", Username="signed-in-user")
        self.assertEqual([request.url.path for request in self.requests], ["/rpc/delete_volunteer_account"])
        self.assertEqual(json.loads(self.requests[0].content), {"target_subject": self.visitor})

    @patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "sender@example.test"})
    def test_failed_email_does_not_turn_completed_deletion_into_an_error(self):
        directory = Mock()
        directory.admin_get_user.return_value = {
            "Username": "signed-in-user",
            "UserAttributes": [
                {"Name": "sub", "Value": self.visitor},
                {"Name": "email", "Value": "person@example.test"},
            ],
        }
        with (
            patch.object(main, "user_directory", return_value=(directory, "pool")),
            patch.object(main, "volunteer_email_client") as email_client,
        ):
            email_client.return_value.send_email.side_effect = TimeoutError()
            response = main.delete_own_account(
                {"confirmation": "Delete my account"},
                {"sub": self.visitor, "username": "signed-in-user"},
            )

        directory.admin_delete_user.assert_called_once()
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"deleted": True})

    @patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": ""})
    def test_public_deletion_request_records_only_normalized_email(self):
        response = main.lambda_handler({"body": json.dumps({
            "action": "account-deletion-request", "email": " Person@Example.test ",
        })}, None)
        self.assertEqual(response["statusCode"], 202)
        self.assertEqual(json.loads(response["body"]), {"received": True})
        self.assertEqual([request.url.path for request in self.requests], ["/rpc/request_account_deletion"])
        self.assertEqual(json.loads(self.requests[0].content), {"request_email": "person@example.test"})

    @patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "sender@example.test"})
    def test_deletion_receipt_sends_once_and_records_ses_acceptance(self):
        self.deletion_claim = 42
        event = {"action": "account-deletion-request", "email": " Person@Example.test "}
        with patch.object(main, "volunteer_email_client") as client:
            send = client.return_value.send_email
            send.return_value = {"MessageId": "ses-deletion-receipt"}
            for _ in range(2):
                response = main.lambda_handler(event, None)
                self.assertEqual(response["statusCode"], 202)
                self.assertEqual(json.loads(response["body"]), {"received": True})
            send.assert_called_once()

        message = send.call_args.kwargs
        self.assertEqual(message["Destination"], {"ToAddresses": ["person@example.test"]})
        self.assertIn("We’ve started the process", message["Content"]["Simple"]["Body"]["Text"]["Data"])
        self.assertEqual([request.url.path for request in self.requests], [
            "/rpc/request_account_deletion_with_confirmation",
            "/rpc/finish_account_deletion_confirmation",
            "/rpc/request_account_deletion_with_confirmation",
        ])
        self.assertEqual(json.loads(self.requests[1].content), {
            "request_id": 42, "message_id": "ses-deletion-receipt",
        })

    @patch.dict("os.environ", {"VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "sender@example.test"})
    def test_deletion_request_stays_received_if_email_fails(self):
        event = {"action": "account-deletion-request", "email": "person@example.test"}
        rejection = ClientError(
            {"ResponseMetadata": {"HTTPStatusCode": 429}, "Error": {"Code": "TooManyRequestsException"}},
            "SendEmail",
        )
        for error, releases_claim in ((rejection, True), (TimeoutError(), False)):
            with self.subTest(error=type(error).__name__), patch.object(main, "volunteer_email_client") as client:
                self.requests.clear()
                self.deletion_claim = 42
                client.return_value.send_email.side_effect = error
                response = main.lambda_handler(event, None)
                self.assertEqual(response["statusCode"], 202)
                self.assertEqual(len(self.requests), 2 if releases_claim else 1)
                if releases_claim:
                    self.assertEqual(json.loads(self.requests[1].content), {
                        "request_id": 42, "message_id": None,
                    })

    def test_invalid_deletion_request_is_never_saved(self):
        for email in ("", "invalid", "x" * 250 + "@example.test"):
            response = main.lambda_handler({"body": json.dumps({
                "action": "account-deletion-request", "email": email,
            })}, None)
            self.assertEqual(response["statusCode"], 400)
        self.assertEqual(self.requests, [])

    def test_only_admin_can_record_deletion_outcome_and_rejection_requires_reason(self):
        payload = {"id": 1, "status": "not_completed", "message": ""}
        action = "admin-volunteer-resolve-deletion-request"
        with patch.object(main, "volunteer_account_claims", return_value={"cognito:groups": ["volunteer"]}):
            self.assertEqual(main.admin_volunteer({}, payload, action)["statusCode"], 403)
        with patch.object(main, "volunteer_account_claims", return_value={"cognito:groups": ["admin"]}):
            self.assertEqual(main.admin_volunteer({}, payload, action)["statusCode"], 400)
            self.assertEqual(self.requests, [])
            payload["message"] = "Ownership could not be verified"
            self.assertEqual(main.admin_volunteer({}, payload, action)["statusCode"], 200)
        self.assertEqual(self.requests[0].url.path, "/rpc/resolve_account_deletion_request")

    def test_directory_distinguishes_signup_from_assigned_role(self):
        client = Mock()
        subject = "6f3dd813-8661-70a9-c975-5474d93a12e9"
        attributes = [{"Name": "sub", "Value": subject}, {"Name": "email", "Value": "person@example.test"}]
        client.list_users.return_value = {
            "Users": [
                {"Username": "signed-in", "Enabled": True, "UserStatus": "EXTERNAL_PROVIDER", "Attributes": attributes},
                {"Username": "pending", "Enabled": True, "UserStatus": "UNCONFIRMED", "Attributes": []},
            ],
            "PaginationToken": "next-page",
        }
        self.rsvp_rows = [{"volunteer_account_sub": subject}]
        self.note_rows = [{"account_subject": subject, "pseudonym": "Alias", "notes": "Internal"}]
        with (
            patch.object(main, "user_directory", return_value=(client, "test-pool")),
            patch.object(main, "user_groups", return_value=set()),
        ):
            response = main.admin_users({}, {"sub": subject, "cognito:groups": ["admin"]})
        body = json.loads(response["body"])
        self.assertEqual(len(body["users"]), 1)
        self.assertEqual(body["users"][0]["role"], "attendee")
        self.assertTrue(body["users"][0]["volunteered"])
        self.assertTrue(body["users"][0]["current_user"])
        self.assertEqual(body["next"], "next-page")
        self.assertTrue(body["can_edit"])
        self.assertTrue(body["can_edit_notes"])
        self.assertEqual(body["users"][0]["pseudonym"], "Alias")
        self.assertEqual(body["users"][0]["notes"], "Internal")

    def test_user_notes_save_only_changed_fields_for_cognito_subject(self):
        client = Mock()
        subject = "federated-account-id"
        client.admin_get_user.return_value = {
            "UserAttributes": [{"Name": "sub", "Value": subject}],
        }
        with patch.object(main, "user_directory", return_value=(client, "test-pool")):
            response = main.admin_save_user_notes({
                "username": "provider-user", "changes": {"pseudonym": "  Alias  "},
            })
            self.assertEqual(response["statusCode"], 200)
            self.assertEqual(json.loads(response["body"]), {"changes": {"pseudonym": "Alias"}})
            self.assertEqual(main.admin_save_user_notes({
                "username": "provider-user", "changes": {"role": "admin"},
            })["statusCode"], 400)
        self.assertEqual(len(self.requests), 1)
        write = self.requests[0]
        self.assertEqual(write.url.path, "/admin_user_notes")
        self.assertEqual(json.loads(write.content), {"account_subject": subject, "pseudonym": "Alias"})
        self.assertEqual(write.url.params["on_conflict"], "account_subject")

    def test_change_role_preserves_other_groups_and_blocks_self_demotion(self):
        client = Mock()
        actor = {"sub": self.visitor, "username": "admin-user"}
        subject = "784e24a7-7977-45a4-aebe-8240704563d5"
        client.admin_get_user.return_value = {
            "Username": "provider-user", "Enabled": True,
            "UserAttributes": [{"Name": "sub", "Value": subject}, {"Name": "email_verified", "Value": "true"}],
        }
        with (
            patch.object(main, "user_directory", return_value=(client, "test-pool")),
            patch.object(main, "user_groups", side_effect=[{"admin"}, {"admin", "Google"}]),
        ):
            response = main.admin_save_user_role({"username": "provider-user", "role": "volunteer"}, actor)
        self.assertEqual(response["statusCode"], 200)
        client.admin_add_user_to_group.assert_called_once_with(
            UserPoolId="test-pool", Username="provider-user", GroupName="volunteer",
        )
        client.admin_remove_user_from_group.assert_called_once_with(
            UserPoolId="test-pool", Username="provider-user", GroupName="admin",
        )

        client.reset_mock()
        client.admin_get_user.return_value["UserAttributes"] = [{"Name": "sub", "Value": actor["sub"]}]
        with (
            patch.object(main, "user_directory", return_value=(client, "test-pool")),
            patch.object(main, "user_groups", return_value={"admin"}),
        ):
            response = main.admin_save_user_role({"username": "admin-user", "role": "attendee"}, actor)
        self.assertEqual(response["statusCode"], 409)
        client.admin_remove_user_from_group.assert_not_called()

    def test_admin_review_requires_group_and_only_writes_review_fields(self):
        signup = {"id": 42, "verified": False, "notes": ""}
        changes = {"verified": True, "notes": "Confirmed by phone."}

        def call(action, **fields):
            return main.lambda_handler({"body": json.dumps({
                "action": f"admin-volunteer-{action}", **fields,
            })}, None)

        for action in ("access", "list", "save", "users", "user-role", "user-notes"):
            with self.subTest(action=action):
                self.assertEqual(call(action)["statusCode"], 401)
                with patch.object(main, "volunteer_account_claims", return_value={"cognito:groups": ["volunteer"]}):
                    self.assertEqual(call(action, groups=["admin"])["statusCode"], 403)
        self.get_client.assert_not_called()

        with (
            patch.object(main, "volunteer_account_claims", return_value={"cognito:groups": ["queue-reader"]}),
            patch.dict(main.GROUP_PERMISSIONS, {"queue-reader": {main.VIEW_VOLUNTEER_SIGNUPS}}),
        ):
            self.assertEqual(call("access")["statusCode"], 200)
            self.assertEqual(call("save", id=42, changes=changes)["statusCode"], 403)
        self.get_client.assert_not_called()

        with patch.object(main, "volunteer_account_claims", return_value={"cognito:groups": ["admin"]}):
            self.rsvp_rows = [signup]
            response = call("list", before=43)
            self.assertEqual(response["statusCode"], 200)
            self.assertEqual(response["headers"]["Cache-Control"], "no-store")
            self.assertEqual(json.loads(response["body"]), {"signups": [signup], "next": None})
            request = self.requests[-1]
            self.assertEqual(request.url.path, "/admin_volunteer_signups")
            self.assertEqual(request.url.params["id"], "lt.43")
            self.assertEqual(request.url.params["limit"], "26")

            self.assertEqual(call("save", id=42, changes={"contact": {}})["statusCode"], 400)
            with patch.object(self.client, "rpc") as rpc:
                rpc.return_value.execute.return_value.data = True
                self.assertEqual(call("save", id=42, changes=changes)["statusCode"], 200)
                rpc.assert_called_once_with("save_volunteer_review", {"target_id": 42, "changes": changes})
                rpc.return_value.execute.return_value.data = False
                self.assertEqual(call("save", id=99, changes=changes)["statusCode"], 404)

    def test_account_volunteer_signups_use_only_the_verified_subject(self):
        issuer = "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_test"
        client_id = "volunteer-client"
        self.visitor = "6f3dd813-8661-70a9-9c75-5474d93a12e9"
        other_account = "784e24a7-7977-45a4-aebe-8240704563d5"
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = jwt.PyJWK.from_json(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
        now = int(time.time())
        claims = {
            "iss": issuer,
            "client_id": client_id,
            "sub": self.visitor,
            "token_use": "access",
            "iat": now,
            "exp": now + 60,
        }

        def call(payload, **token_changes):
            token = jwt.encode({**claims, **token_changes}, private_key, algorithm="RS256")
            return main.lambda_handler(
                {"body": json.dumps(payload), "headers": {"Authorization": f"Bearer {token}"}},
                None,
            )

        signup = {
            "action": "account-volunteer-submit",
            "rsvp_name": "Example volunteer",
            "rsvp_contact": {"email": "visitor@example.test"},
            "rsvp_interests": ["volunteer-setup"],
            "rsvp_whoami": {"uuid": other_account},
            "volunteer_account_sub": other_account,
            "volunteer_submission_id": other_account,
        }
        listing = {"action": "account-volunteer-list", "volunteer_account_sub": other_account}
        with (
            patch.dict("os.environ", {"COGNITO_ISSUER": issuer, "COGNITO_CLIENT_ID": client_id}),
            patch.object(main, "cognito_keys") as keys,
            patch.object(main, "send_organizer_notification", return_value=True) as notify,
        ):
            keys.return_value.get_signing_key_from_jwt.return_value = jwk
            for invalid in (
                {"token_use": "id"},
                {"sub": "not-a-uuid"},
                {"client_id": "different-client"},
                {"exp": now - 1},
                {"iss": "https://different-issuer.example"},
            ):
                with self.subTest(invalid=invalid):
                    self.assertEqual(call(listing, **invalid)["statusCode"], 401)
                    self.assertEqual(call(signup, **invalid)["statusCode"], 401)
            self.assertEqual(main.lambda_handler(listing, None)["statusCode"], 401)
            self.get_client.assert_not_called()

            self.assertEqual(call(signup)["statusCode"], 409)
            profile = {"action": "account-volunteer-profile"}
            self.assertEqual(json.loads(call(profile)["body"]), {"email": None})
            provider_token = jwt.encode(
                {**claims, "token_use": "id", "aud": client_id, "email": "social@example.test"},
                private_key, algorithm="RS256",
            )
            with_provider = {**profile, "id_token": provider_token}
            self.assertEqual(call(with_provider, sub=other_account)["statusCode"], 401)
            self.assertEqual(json.loads(call(with_provider)["body"]), {"email": "social@example.test"})
            self.assertEqual(json.loads(call(profile)["body"]), {"email": "social@example.test"})
            self.assertEqual(call({**profile, "email": "invalid"}, sub=other_account)["statusCode"], 400)
            self.assertEqual(
                json.loads(call({**profile, "email": "manual@example.test"}, sub=other_account)["body"]),
                {"email": "manual@example.test"},
            )
            self.assertEqual(call(signup)["statusCode"], 200)
            write = self.requests[-2]
            entry = json.loads(write.content)
            self.assertEqual(entry["volunteer_notification"], "pending")
            self.assertEqual(entry["volunteer_confirmation"], "pending")
            self.assertEqual(notify.call_args.args[1], entry["volunteer_submission_id"])
            self.assertEqual(entry["volunteer_account_sub"], self.visitor)
            self.assertEqual(entry["volunteer_account_request_id"], other_account)
            self.assertEqual(entry["whoami"], {})
            self.assertEqual(entry["contact"]["signup_type"], "volunteer")
            self.assertEqual(
                write.url.params["on_conflict"],
                "volunteer_account_sub,volunteer_account_request_id",
            )
            self.assertIn("resolution=ignore-duplicates", write.headers["prefer"])

            self.rsvp_rows = [{"id": 4, "created_at": "2026-12-03T12:00:00Z", "interests": ["volunteer-setup"]}]
            response = call(listing)
            self.assertEqual(json.loads(response["body"]), {"signups": self.rsvp_rows})
            self.assertEqual(response["headers"]["Cache-Control"], "no-store")
            self.assertEqual(self.requests[-1].url.params["select"], "id,created_at,interests")
            self.assertEqual(self.requests[-1].url.params["volunteer_account_sub"], f"eq.{self.visitor}")
            self.rsvp_rows = []
            self.assertEqual(json.loads(call(listing, sub=other_account)["body"]), {"signups": []})
            self.assertEqual(self.requests[-1].url.params["volunteer_account_sub"], f"eq.{other_account}")
