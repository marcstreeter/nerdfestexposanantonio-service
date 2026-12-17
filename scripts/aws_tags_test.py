import importlib.util
import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import aws_tags
from aws_tags import AwsError, Resource, Settings

ACCOUNT = "000000000000"
REGION = "us-west-2"
FUNCTION_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:event-rsvp"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/service-role/event-rsvp-role"
POOL_ARN = f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{REGION}_Example"
CUSTOM_POLICY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/service-role/event-logs"


class FakeAws:
    """An in-memory AWS CLI covering the calls aws_tags makes. Tags persist between calls."""

    def __init__(self, configuration_set=False):
        self.calls = []
        self.tags = {
            FUNCTION_ARN: {},
            f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/event-rsvp": {},
            "event-rsvp-role": {},
            f"arn:aws:apigateway:{REGION}::/apis/api1": {},
            f"arn:aws:apigateway:{REGION}::/apis/api1/stages/$default": {},
            f"arn:aws:apigateway:{REGION}::/apis/other": {},
            POOL_ARN: {"volunteer-setup-domain": "event"},
            f"arn:aws:ses:{REGION}:{ACCOUNT}:identity/example.org": {},
        }
        self.configuration_set = configuration_set
        if configuration_set:
            self.tags[aws_tags.configuration_set_arn(REGION, ACCOUNT)] = {}
        self.role_policies = {}
        self.attached = {"event-rsvp-role": [
            (CUSTOM_POLICY_ARN, "event-logs"), ("arn:aws:iam::aws:policy/ReadOnlyAccess", "ReadOnlyAccess"),
        ]}
        self.tags[CUSTOM_POLICY_ARN] = {}

    @staticmethod
    def as_list(tags):
        return [{"Key": key, "Value": value} for key, value in tags.items()]

    def __call__(self, service, operation, *options, region=None, payload=None):
        self.calls.append((service, operation, options, payload))
        option = dict(zip(options[::2], options[1::2]))
        key = (service, operation)
        if key == ("sts", "get-caller-identity"):
            return {"Account": ACCOUNT}
        if key == ("lambda", "get-function"):
            if option["--function-name"] != "event-rsvp":
                raise AwsError(operation, "ResourceNotFoundException")
            return {"Configuration": {"FunctionArn": FUNCTION_ARN, "Role": ROLE_ARN, "LoggingConfig": {}},
                    "Tags": dict(self.tags[FUNCTION_ARN])}
        if key == ("logs", "list-tags-for-resource"):
            return {"tags": dict(self.tags[option["--resource-arn"]])}
        if key == ("iam", "get-role"):
            if option["--role-name"] not in self.tags:
                raise AwsError(operation, "NoSuchEntity")
            return {"Role": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{option['--role-name']}",
                             "Tags": self.as_list(self.tags[option["--role-name"]])}}
        if key == ("iam", "list-attached-role-policies"):
            return {"AttachedPolicies": [
                {"PolicyName": name, "PolicyArn": arn} for arn, name in self.attached.get(option["--role-name"], [])
            ]}
        if key == ("iam", "get-policy"):
            return {"Policy": {"Tags": self.as_list(self.tags[option["--policy-arn"]])}}
        if key == ("iam", "list-role-tags"):
            return {"Tags": self.as_list(self.tags[option["--role-name"]])}
        if key == ("apigatewayv2", "get-apis"):
            return {"Items": [
                {"ApiId": "api1", "Name": "event", "Tags": dict(self.tags[f"arn:aws:apigateway:{REGION}::/apis/api1"])},
                {"ApiId": "other", "Name": "someone-else", "Tags": {}},
            ]}
        if key == ("apigatewayv2", "get-integrations"):
            uri = FUNCTION_ARN if option["--api-id"] == "api1" else "arn:aws:lambda:x:y:function:other"
            return {"Items": [{"IntegrationUri": uri}]}
        if key == ("apigatewayv2", "get-stages"):
            arn = f"arn:aws:apigateway:{REGION}::/apis/{option['--api-id']}/stages/$default"
            return {"Items": [{"StageName": "$default", "Tags": dict(self.tags[arn])}]}
        if key == ("cognito-idp", "describe-user-pool"):
            return {"UserPool": {"Id": option["--user-pool-id"], "Name": "event-volunteers", "Arn": POOL_ARN,
                                 "UserPoolTags": dict(self.tags[POOL_ARN])}}
        if key == ("sesv2", "get-email-identity"):
            arn = f"arn:aws:ses:{REGION}:{ACCOUNT}:identity/{option['--email-identity']}"
            if arn not in self.tags:
                raise AwsError(operation, "NotFoundException")
            return {"Tags": self.as_list(self.tags[arn])}
        if key == ("sesv2", "get-configuration-set"):
            if not self.configuration_set:
                raise AwsError(operation, "NotFoundException")
            return {"Tags": self.as_list(self.tags[aws_tags.configuration_set_arn(REGION, ACCOUNT)])}
        if key == ("sesv2", "create-configuration-set"):
            self.configuration_set = True
            self.tags[aws_tags.configuration_set_arn(REGION, ACCOUNT)] = aws_tags.tag_list(payload["Tags"])
            return {}
        if key == ("iam", "put-role-policy"):
            self.role_policies[payload["PolicyName"]] = json.loads(payload["PolicyDocument"])
            return {}
        if operation in {"tag-resource", "tag-role", "tag-policy"}:
            target = (payload.get("Resource") or payload.get("resourceArn") or payload.get("ResourceArn")
                      or payload.get("PolicyArn") or payload["RoleName"])
            tags = payload.get("Tags", payload.get("tags"))
            self.tags[target].update(aws_tags.tag_list(tags) if isinstance(tags, list) else tags)
            return {}
        raise AssertionError(f"unexpected call {service} {operation}")

    def writes(self):
        return [call for call in self.calls if call[1] in {
            "tag-resource", "tag-role", "tag-policy", "create-configuration-set", "put-role-policy",
        }]


def settings(**overrides):
    values = dict(region=REGION, lambda_name="event-rsvp", pool_id=f"{REGION}_Example",
                  ses_identities=["example.org"])
    values.update(overrides)
    return Settings(**values)


class TagValueTests(unittest.TestCase):
    def test_tag_is_lowercase_project_nerdfest(self):
        # HOMELAB's nerdfest budget filters on exactly this key and value.
        self.assertEqual(aws_tags.PROJECT_TAGS, {"project": "nerdfest"})

    def test_only_the_exact_key_and_value_count(self):
        self.assertTrue(Resource("x", "x", tags={"project": "nerdfest"}).tagged)
        for tags in ({"Project": "nerdfest"}, {"project": "Nerdfest"}, {"project": "homelab"}, {}):
            self.assertFalse(Resource("x", "x", tags=tags).tagged, tags)
        self.assertFalse(Resource("x", "x", tags={"project": "nerdfest"}, exists=False).tagged)

    def test_settings_come_from_github_variables(self):
        variables = {"PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{REGION}.amazonaws.com/{REGION}_Example",
                     "AWS_LAMBDA_FUNCTION_NAME": "event-rsvp", "SES_IDENTITIES": " a.org  b@c.org ",
                     "IAM_ROLES": "old-role"}
        loaded = Settings.load(variables, env={})
        self.assertEqual((loaded.region, loaded.pool_id), (REGION, f"{REGION}_Example"))
        self.assertEqual(loaded.ses_identities, ["a.org", "b@c.org"])
        self.assertEqual(loaded.iam_roles, ["old-role"])
        self.assertEqual(loaded.missing(), [])
        self.assertEqual(Settings.load({}, env={}).missing(),
                         ["PUBLIC_COGNITO_ISSUER", "AWS_LAMBDA_FUNCTION_NAME", "SES_IDENTITIES"])

    def test_tag_lists_are_not_read_from_dotenv(self):
        env = {"AWS_LAMBDA_FUNCTION_NAME": "stale", "SES_IDENTITIES": "stale.org", "IAM_ROLES": "stale"}
        loaded = Settings.load({}, env=env)
        self.assertEqual((loaded.lambda_name, loaded.ses_identities, loaded.iam_roles), ("", [], []))

    def test_cognito_values_saved_by_setup_win_over_the_issuer(self):
        # Cognito setup saves a new pool to .env before the issuer variable is updated.
        variables = {"PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{REGION}.amazonaws.com/{REGION}_Old"}
        loaded = Settings.load(variables, env={"COGNITO_USER_POOL_ID": f"{REGION}_New"})
        self.assertEqual(loaded.pool_id, f"{REGION}_New")

    def test_reads_and_writes_variables_with_gh(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout='[{"name":"SES_IDENTITIES","value":"a.org"}]')
        self.assertEqual(aws_tags.github_variables(run=run), {"SES_IDENTITIES": "a.org"})
        aws_tags.set_github_variable("IAM_ROLES", "old-role", run=run)
        self.assertEqual(calls[0][:3], ["gh", "variable", "list"])
        self.assertEqual(calls[1], ["gh", "variable", "set", "IAM_ROLES", "--repo", aws_tags.SERVICE_REPO,
                                    "--body", "old-role"])

        def fail(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, stdout="")
        with self.assertRaisesRegex(ValueError, "gh auth login"):
            aws_tags.github_variables(run=fail)


class CheckTests(unittest.TestCase):
    def test_passes_only_when_every_resource_is_tagged(self):
        tagged = [Resource("Lambda function", "f", tags={"project": "nerdfest"}),
                  Resource("SES identity", "i", tags={"project": "nerdfest", "other": "x"})]
        ok, lines = aws_tags.check_report(tagged)
        self.assertTrue(ok)
        self.assertTrue(all(line.startswith("ok") for line in lines))

    def test_fails_on_untagged_wrong_value_or_missing_resource(self):
        for resource, status in (
            (Resource("Lambda function", "f"), "UNTAGGED"),
            (Resource("Lambda function", "f", tags={"project": "homelab"}), "WRONG VALUE"),
            (Resource("Lambda function", "f", exists=False), "MISSING"),
        ):
            ok, lines = aws_tags.check_report([Resource("SES identity", "i", tags={"project": "nerdfest"}), resource])
            self.assertFalse(ok)
            self.assertTrue(lines[1].startswith(status), lines)

    def test_fails_when_nothing_is_found(self):
        self.assertFalse(aws_tags.check_report([])[0])

    def test_check_task_is_read_only_and_exits_nonzero_until_tagged(self):
        fake = FakeAws()
        options = dict(call=fake, env={}, variables={
            "PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{REGION}.amazonaws.com/{REGION}_Example",
            "AWS_LAMBDA_FUNCTION_NAME": "event-rsvp", "SES_IDENTITIES": "example.org",
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(aws_tags.main(["--check"], **options), 1)
        self.assertEqual(fake.writes(), [])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(aws_tags.main(["--apply"], **options), 0)
            self.assertEqual(aws_tags.main(["--check"], **options), 0)

    def test_missing_named_resources_fail_the_check(self):
        fake = FakeAws()
        resources = aws_tags.discover(fake, settings(lambda_name="gone", ses_identities=["missing.org"]))
        missing = {(r.kind, r.name) for r in resources if not r.exists}
        self.assertEqual(missing, {("Lambda function", "gone"), ("SES identity", "missing.org")})
        self.assertFalse(aws_tags.check_report(resources)[0])


class ApplyTests(unittest.TestCase):
    def test_discovers_the_lambda_and_what_hangs_off_it(self):
        names = {(r.kind, r.name) for r in aws_tags.discover(FakeAws(), settings())}
        self.assertEqual(names, {
            ("Lambda function", "event-rsvp"),
            ("CloudWatch log group", "/aws/lambda/event-rsvp"),
            ("IAM role (Lambda execution)", "event-rsvp-role"),
            # The customer-managed policy on the role; the AWS managed one isn't ours to tag.
            ("IAM policy", "event-logs"),
            ("API Gateway API", "event (api1)"),
            ("API Gateway stage", "api1/$default"),
            ("Cognito user pool", f"event-volunteers ({REGION}_Example)"),
            ("SES identity", "example.org"),
        })

    def test_tags_everything_then_a_rerun_writes_nothing(self):
        fake = FakeAws(configuration_set=True)
        changed = aws_tags.apply_tags(fake, settings())
        self.assertEqual(len(changed), 9)
        self.assertTrue(all(r.tagged for r in aws_tags.discover(fake, settings())))
        # Existing tags survive; the API that doesn't target the Lambda is left alone.
        self.assertEqual(fake.tags[POOL_ARN], {"volunteer-setup-domain": "event", "project": "nerdfest"})
        self.assertEqual(fake.tags[f"arn:aws:apigateway:{REGION}::/apis/other"], {})

        fake.calls.clear()
        self.assertEqual(aws_tags.apply_tags(fake, settings()), [])
        self.assertEqual(fake.writes(), [])

    def test_does_not_try_to_tag_missing_resources(self):
        fake = FakeAws()
        aws_tags.apply_tags(fake, settings(ses_identities=["missing.org"]))
        targets = [payload for *_, payload in fake.writes()]
        self.assertFalse(any("missing.org" in json.dumps(p) for p in targets))


class IntegrationMatchTests(unittest.TestCase):
    def test_matches_the_whole_function_not_a_prefix(self):
        invoke = f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/{FUNCTION_ARN}:live/invocations"
        for uri in (FUNCTION_ARN, f"{FUNCTION_ARN}:live", invoke):
            self.assertEqual(aws_tags.integration_targets(uri), {FUNCTION_ARN}, uri)
        self.assertNotIn(FUNCTION_ARN, aws_tags.integration_targets(f"{FUNCTION_ARN}-other"))
        self.assertEqual(aws_tags.integration_targets("https://example.org/hook"), set())

    def test_api_routing_to_a_similar_name_is_left_alone(self):
        fake = FakeAws()
        original = fake.__call__

        def call(service, operation, *options, **kwargs):
            if (service, operation) == ("apigatewayv2", "get-integrations") and options[1] == "other":
                return {"Items": [{"IntegrationUri": f"{FUNCTION_ARN}-other"}]}
            return original(service, operation, *options, **kwargs)

        names = {r.name for r in aws_tags.discover(call, settings())}
        self.assertNotIn("someone-else (other)", names)

    def test_stage_variable_targets_fail_the_check_instead_of_being_skipped(self):
        fake = FakeAws()
        original = fake.__call__

        def call(service, operation, *options, **kwargs):
            if (service, operation) == ("apigatewayv2", "get-integrations") and options[1] == "other":
                return {"Items": [{"IntegrationUri": "arn:aws:lambda:x:1:function:${stageVariables.target}"}]}
            return original(service, operation, *options, **kwargs)

        resources = aws_tags.discover(call, settings())
        ok, lines = aws_tags.check_report(resources)
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("UNRESOLVED") and "(other)" in line for line in lines))
        fake.calls.clear()
        aws_tags.apply_tags(call, settings(), resources)
        self.assertFalse(any("/apis/other" in json.dumps(p) for *_, p in fake.writes()))


class ExtraRoleTests(unittest.TestCase):
    def test_listed_roles_are_tagged_and_checked(self):
        fake = FakeAws()
        fake.tags["old-role"] = {"purpose": "kept"}
        listed = settings(iam_roles=["old-role", "deleted-role"])
        resources = aws_tags.discover(fake, listed)
        roles = {r.name: r.exists for r in resources if r.kind == "IAM role"}
        self.assertEqual(roles, {"old-role": True, "deleted-role": False})
        aws_tags.apply_tags(fake, listed, resources)
        self.assertEqual(fake.tags["old-role"], {"purpose": "kept", "project": "nerdfest"})
        # A listed role that no longer exists fails the check.
        self.assertFalse(aws_tags.check_report(aws_tags.discover(fake, listed))[0])
        self.assertTrue(aws_tags.check_report(aws_tags.discover(fake, settings(iam_roles=["old-role"])))[0])


class SesConfigurationSetTests(unittest.TestCase):
    def test_creates_a_tagged_set_and_allows_the_lambda_role_to_use_it(self):
        fake = FakeAws()
        self.assertTrue(aws_tags.ensure_ses_configuration_set(fake, settings()))
        create = next(p for s, op, _, p in fake.calls if op == "create-configuration-set")
        self.assertEqual(create["Tags"], [{"Key": "project", "Value": "nerdfest"}])
        policy = fake.role_policies[aws_tags.SES_POLICY_NAME]
        self.assertEqual(policy["Statement"][0]["Resource"], aws_tags.configuration_set_arn(REGION, ACCOUNT))
        self.assertEqual(policy["Statement"][0]["Action"], "ses:SendEmail")

    def test_rerun_keeps_the_set_and_tags_it_if_needed(self):
        fake = FakeAws(configuration_set=True)
        self.assertFalse(aws_tags.ensure_ses_configuration_set(fake, settings()))
        self.assertNotIn("create-configuration-set", [op for _, op, *_ in fake.calls])
        self.assertEqual(fake.tags[aws_tags.configuration_set_arn(REGION, ACCOUNT)], {"project": "nerdfest"})


def load_setup_script():
    path = Path(__file__).with_name("configure-social-login.py")
    spec = importlib.util.spec_from_file_location("configure_social_login", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CognitoSetupTagTests(unittest.TestCase):
    setup = load_setup_script()

    def test_new_pools_are_created_with_the_project_tag(self):
        self.assertEqual(self.setup.pool_tags("event"),
                         {"volunteer-setup-domain": "event", "project": "nerdfest"})

    def test_existing_pool_is_tagged_once(self):
        pool = {"Id": f"{REGION}_Example", "Arn": POOL_ARN, "UserPoolTags": {"volunteer-setup-domain": "event"}}
        with patch.object(self.setup, "aws") as aws, redirect_stdout(io.StringIO()):
            self.setup.ensure_pool_project_tag(REGION, pool)
            aws.assert_called_once_with(REGION, "tag-resource", payload={
                "ResourceArn": POOL_ARN, "Tags": {"project": "nerdfest"},
            })
            aws.reset_mock()
            pool["UserPoolTags"]["project"] = "nerdfest"
            self.setup.ensure_pool_project_tag(REGION, pool)
            aws.assert_not_called()


if __name__ == "__main__":
    unittest.main()
