import importlib.util
import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import aws_infra
import aws_tags
from aws_tags import AwsError, Resource, Settings

ACCOUNT = "000000000000"
REGION = "us-west-2"
POOL_ID = f"{REGION}_Example"
SENDER = "volunteer@example.org"
ORGANIZER = "organizer@example.org"


def infra(**overrides):
    values = dict(region=REGION, lambda_name="event-rsvp", pool_id=POOL_ID, confirmation_from=SENDER,
                  organizer_email=ORGANIZER, ses_identities=["example.org", ORGANIZER])
    values.update(overrides)
    return aws_infra.Infra(**values)


def tag_settings(**overrides):
    values = dict(region=REGION, lambda_name="event-rsvp", pool_id=POOL_ID,
                  ses_identities=["example.org", ORGANIZER])
    values.update(overrides)
    return Settings(**values)


def as_dict(tags):
    return aws_tags.tag_list(tags) if isinstance(tags, list) else dict(tags or {})


def as_list(tags):
    return [{"Key": key, "Value": value} for key, value in tags.items()]


class FakeAccount:
    """An in-memory AWS account covering the calls setup, the tag check and nuke make."""

    WRITES = ("create-", "put-", "add-", "delete-", "detach-", "remove-", "tag-")

    def __init__(self):
        self.calls = []
        self.roles = {}
        self.policies = {}
        self.log_groups = {}
        self.functions = {}
        self.apis = {}
        self.identities = {}
        self.configuration_set = None
        self.pools = {POOL_ID: {"Id": POOL_ID, "Name": "event-volunteers",
                                "Arn": f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{POOL_ID}",
                                "UserPoolTags": {"project": "nerdfest"}}}
        self.tagged_index = []
        self.fail_create_function = 0

    def writes(self):
        return [(service, operation) for service, operation, *_ in self.calls if operation.startswith(self.WRITES)]

    def missing(self, operation, code="ResourceNotFoundException"):
        raise AwsError(operation, code)

    def __call__(self, service, operation, *options, region=None, payload=None):
        self.calls.append((service, operation, options, payload))
        option = dict(zip(options[::2], options[1::2]))
        payload = payload or {}
        handler = getattr(self, f"{service}_{operation}".replace("-", "_"), None)
        if handler is None:
            raise AssertionError(f"unexpected call {service} {operation}")
        return handler(option, payload)

    # STS, EC2, tagging index
    def sts_get_caller_identity(self, option, payload):
        return {"Account": ACCOUNT}

    def ec2_describe_regions(self, option, payload):
        return {"Regions": [{"RegionName": REGION}]}

    def resourcegroupstaggingapi_get_resources(self, option, payload):
        return {"ResourceTagMappingList": [{"ResourceARN": arn} for arn in self.tagged_index]}

    # IAM
    def iam_get_role(self, option, payload):
        role = self.roles.get(option["--role-name"]) or self.missing("get-role", "NoSuchEntity")
        return {"Role": {"Arn": role["Arn"], "Tags": as_list(role["Tags"])}}

    def iam_create_role(self, option, payload):
        name = payload["RoleName"]
        self.roles[name] = {"Arn": f"arn:aws:iam::{ACCOUNT}:role{payload['Path']}{name}",
                            "Tags": as_dict(payload["Tags"]), "Inline": {}, "Attached": [],
                            "Trust": json.loads(payload["AssumeRolePolicyDocument"])}
        return {"Role": {"Arn": self.roles[name]["Arn"]}}

    def iam_list_role_tags(self, option, payload):
        role = self.roles.get(option["--role-name"]) or self.missing("list-role-tags", "NoSuchEntity")
        return {"Tags": as_list(role["Tags"])}

    def iam_tag_role(self, option, payload):
        self.roles[payload["RoleName"]]["Tags"].update(as_dict(payload["Tags"]))
        return {}

    def iam_put_role_policy(self, option, payload):
        self.roles[payload["RoleName"]]["Inline"][payload["PolicyName"]] = json.loads(payload["PolicyDocument"])
        return {}

    def iam_get_role_policy(self, option, payload):
        inline = self.roles[option["--role-name"]]["Inline"]
        if option["--policy-name"] not in inline:
            self.missing("get-role-policy", "NoSuchEntity")
        return {"PolicyDocument": inline[option["--policy-name"]]}

    def iam_list_role_policies(self, option, payload):
        return {"PolicyNames": list(self.roles[option["--role-name"]]["Inline"])}

    def iam_delete_role_policy(self, option, payload):
        del self.roles[option["--role-name"]]["Inline"][option["--policy-name"]]
        return {}

    def iam_list_attached_role_policies(self, option, payload):
        attached = self.roles[option["--role-name"]]["Attached"]
        return {"AttachedPolicies": [{"PolicyArn": arn, "PolicyName": arn.rsplit("/", 1)[1]} for arn in attached]}

    def iam_detach_role_policy(self, option, payload):
        self.roles[option["--role-name"]]["Attached"].remove(option["--policy-arn"])
        return {}

    def iam_list_instance_profiles_for_role(self, option, payload):
        return {"InstanceProfiles": []}

    def iam_delete_role(self, option, payload):
        role = self.roles[option["--role-name"]]
        assert not role["Inline"] and not role["Attached"], "IAM refuses to delete a role with policies"
        del self.roles[option["--role-name"]]
        return {}

    def iam_get_policy(self, option, payload):
        return {"Policy": {"Tags": as_list(self.policies[option["--policy-arn"]])}}

    def iam_tag_policy(self, option, payload):
        self.policies[payload["PolicyArn"]].update(as_dict(payload["Tags"]))
        return {}

    def iam_list_entities_for_policy(self, option, payload):
        roles = [{"RoleName": name} for name, role in self.roles.items() if option["--policy-arn"] in role["Attached"]]
        return {"PolicyRoles": roles, "PolicyUsers": [], "PolicyGroups": []}

    def iam_list_policy_versions(self, option, payload):
        return {"Versions": [{"VersionId": "v1", "IsDefaultVersion": True}]}

    def iam_delete_policy(self, option, payload):
        del self.policies[option["--policy-arn"]]
        return {}

    # CloudWatch Logs
    def logs_describe_log_groups(self, option, payload):
        prefix = option["--log-group-name-prefix"]
        return {"logGroups": [{"logGroupName": name} for name in self.log_groups if name.startswith(prefix)]}

    def logs_create_log_group(self, option, payload):
        self.log_groups[payload["logGroupName"]] = dict(payload["tags"])
        return {}

    def logs_list_tags_for_resource(self, option, payload):
        name = option["--resource-arn"].split(":log-group:", 1)[1]
        if name not in self.log_groups:
            self.missing("list-tags-for-resource")
        return {"tags": dict(self.log_groups[name])}

    def logs_tag_resource(self, option, payload):
        self.log_groups[payload["resourceArn"].split(":log-group:", 1)[1]].update(payload["tags"])
        return {}

    def logs_delete_log_group(self, option, payload):
        del self.log_groups[option["--log-group-name"]]
        return {}

    # Lambda
    def lambda_get_function(self, option, payload):
        function = self.functions.get(option["--function-name"]) or self.missing("get-function")
        return {"Configuration": dict(function["Configuration"]), "Tags": dict(function["Tags"])}

    def lambda_create_function(self, option, payload):
        if self.fail_create_function:
            self.fail_create_function -= 1
            raise AwsError("create-function", "InvalidParameterValueException")
        assert payload["Role"] in {role["Arn"] for role in self.roles.values()}
        name = payload["FunctionName"]
        self.functions[name] = {
            "Configuration": {"FunctionArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{name}",
                              "Role": payload["Role"], "LoggingConfig": payload["LoggingConfig"],
                              "State": "Active", "Runtime": payload["Runtime"], "Handler": payload["Handler"]},
            "Tags": dict(payload["Tags"]), "Statements": [], "Code": payload["Code"]["ZipFile"],
        }
        return {}

    def lambda_get_policy(self, option, payload):
        statements = self.functions[option["--function-name"]]["Statements"]
        if not statements:
            self.missing("get-policy")
        return {"Policy": json.dumps({"Statement": statements})}

    def lambda_add_permission(self, option, payload):
        self.functions[payload["FunctionName"]]["Statements"].append({
            "Sid": payload["StatementId"], "Principal": {"Service": payload["Principal"]},
            "Action": payload["Action"], "Condition": {"ArnLike": {"AWS:SourceArn": payload["SourceArn"]}},
        })
        return {}

    def lambda_tag_resource(self, option, payload):
        name = payload["Resource"].rsplit(":", 1)[1]
        self.functions[name]["Tags"].update(payload["Tags"])
        return {}

    def lambda_delete_function(self, option, payload):
        del self.functions[option["--function-name"]]
        return {}

    # API Gateway
    def apigatewayv2_get_apis(self, option, payload):
        return {"Items": [{"ApiId": api_id, "Name": api["Name"], "ApiEndpoint": api["ApiEndpoint"],
                           "Tags": dict(api["Tags"])} for api_id, api in self.apis.items()]}

    def apigatewayv2_create_api(self, option, payload):
        api_id = f"api{len(self.apis) + 1}"
        self.apis[api_id] = {"Name": payload["Name"], "Tags": dict(payload["Tags"]), "Cors": payload["CorsConfiguration"],
                             "ApiEndpoint": f"https://{api_id}.execute-api.{REGION}.amazonaws.com",
                             "Integrations": {}, "Routes": [], "Stages": {}}
        return {"ApiId": api_id, "ApiEndpoint": self.apis[api_id]["ApiEndpoint"]}

    def apigatewayv2_create_integration(self, option, payload):
        api = self.apis[payload["ApiId"]]
        integration_id = f"int{len(api['Integrations']) + 1}"
        api["Integrations"][integration_id] = payload["IntegrationUri"]
        return {"IntegrationId": integration_id}

    def apigatewayv2_get_integrations(self, option, payload):
        uris = self.apis[option["--api-id"]]["Integrations"].values()
        return {"Items": [{"IntegrationUri": uri} for uri in uris]}

    def apigatewayv2_create_route(self, option, payload):
        self.apis[payload["ApiId"]]["Routes"].append({"RouteKey": payload["RouteKey"], "Target": payload["Target"]})
        return {}

    def apigatewayv2_get_routes(self, option, payload):
        return {"Items": list(self.apis[option["--api-id"]]["Routes"])}

    def apigatewayv2_create_stage(self, option, payload):
        self.apis[payload["ApiId"]]["Stages"][payload["StageName"]] = dict(payload["Tags"])
        return {}

    def apigatewayv2_get_stages(self, option, payload):
        stages = self.apis[option["--api-id"]]["Stages"]
        return {"Items": [{"StageName": name, "Tags": dict(tags)} for name, tags in stages.items()]}

    def apigatewayv2_delete_api(self, option, payload):
        del self.apis[option["--api-id"]]
        return {}

    # SES
    def sesv2_get_email_identity(self, option, payload):
        if option["--email-identity"] not in self.identities:
            self.missing("get-email-identity", "NotFoundException")
        return {"Tags": as_list(self.identities[option["--email-identity"]])}

    def sesv2_create_email_identity(self, option, payload):
        self.identities[payload["EmailIdentity"]] = as_dict(payload["Tags"])
        return {"DkimAttributes": {"Tokens": ["tok1"]}}

    def sesv2_delete_email_identity(self, option, payload):
        del self.identities[option["--email-identity"]]
        return {}

    def sesv2_get_configuration_set(self, option, payload):
        if self.configuration_set is None:
            self.missing("get-configuration-set", "NotFoundException")
        return {"Tags": as_list(self.configuration_set)}

    def sesv2_delete_configuration_set(self, option, payload):
        self.configuration_set = None
        return {}

    # Cognito
    def cognito_idp_describe_user_pool(self, option, payload):
        pool = self.pools.get(option["--user-pool-id"]) or self.missing("describe-user-pool")
        return {"UserPool": dict(pool)}


def quiet(*_):
    pass


def no_sleep(_):
    pass


class SetupTests(unittest.TestCase):
    def test_plans_everything_in_an_empty_account_without_writing(self):
        account = FakeAccount()
        actions, endpoint = aws_infra.ensure_infra(account, infra(), apply=False, log=quiet)
        self.assertEqual(account.writes(), [])
        self.assertIsNone(endpoint)
        text = "\n".join(actions)
        for expected in ("Create IAM role event-rsvp-role", "Create log group /aws/lambda/event-rsvp",
                         "Create Lambda function event-rsvp", "Create HTTP API nerdfest",
                         "Allow API Gateway to invoke event-rsvp", "Create SES identity example.org",
                         "Add inline policy VolunteerSignupEmail"):
            self.assertIn(expected, text)

    def test_builds_everything_tagged_and_the_tag_check_passes(self):
        account = FakeAccount()
        _, endpoint = aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        self.assertEqual(endpoint, f"https://api1.execute-api.{REGION}.amazonaws.com/nerdfest-satx-rsvp")

        role = account.roles["event-rsvp-role"]
        self.assertEqual(role["Trust"], aws_infra.TRUST_POLICY)
        self.assertEqual(set(role["Inline"]), {
            "NerdfestLambdaLogs", "VolunteerAccountDirectory", "VolunteerAccountDeletion",
            "VolunteerSignupConfirmationEmail", "VolunteerSignupEmail",
        })
        api = account.apis["api1"]
        self.assertEqual(api["Routes"], [{"RouteKey": "POST /nerdfest-satx-rsvp", "Target": "integrations/int1"}])
        self.assertEqual(api["Cors"]["AllowOrigins"], aws_infra.SITE_ORIGINS)
        source = account.functions["event-rsvp"]["Statements"][0]["Condition"]["ArnLike"]["AWS:SourceArn"]
        self.assertEqual(source, f"arn:aws:execute-api:{REGION}:{ACCOUNT}:api1/*/*/nerdfest-satx-rsvp")

        ok, lines = aws_tags.check_report(aws_tags.discover(account, tag_settings()))
        self.assertTrue(ok, lines)

    def test_a_rerun_changes_nothing(self):
        account = FakeAccount()
        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        account.calls.clear()
        actions, endpoint = aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        self.assertEqual(actions, [])
        self.assertEqual(account.writes(), [])
        self.assertTrue(endpoint.endswith("/nerdfest-satx-rsvp"))

    def test_existing_resources_are_left_alone_but_policies_are_corrected(self):
        account = FakeAccount()
        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        account.roles["event-rsvp-role"]["Inline"]["VolunteerAccountDeletion"]["Statement"][0]["Action"] = ["x:Y"]
        account.calls.clear()
        actions, _ = aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        self.assertEqual(actions, ["Update inline policy VolunteerAccountDeletion on event-rsvp-role"])
        self.assertEqual(account.writes(), [("iam", "put-role-policy")])

    def test_waits_for_a_new_role_before_creating_the_function(self):
        account = FakeAccount()
        account.fail_create_function = 2
        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        self.assertIn("event-rsvp", account.functions)

    def test_policies_name_the_identity_that_verifies_each_address(self):
        self.assertEqual(aws_infra.ses_identity_for("a@example.org", ["example.org"]), "example.org")
        self.assertEqual(aws_infra.ses_identity_for("a@example.org", ["a@example.org", "example.org"]), "a@example.org")
        self.assertEqual(aws_infra.ses_identity_for("a@example.org", []), "a@example.org")


class NukeTests(unittest.TestCase):
    def test_only_tagged_resources_are_deleted_and_the_lambda_goes_last(self):
        resources = [
            Resource("Lambda function", "f", tags={"project": "nerdfest"}),
            Resource("API Gateway API", "api", "arn:aws:apigateway:r::/apis/a", tags={"project": "nerdfest"}),
            Resource("API Gateway stage", "a/$default", tags={"project": "nerdfest"}),
            Resource("IAM role", "untagged"),
            Resource("SES identity", "gone", exists=False),
            Resource("Cognito user pool", "pool", tags={"project": "nerdfest"}),
        ]
        delete, skip = aws_infra.nuke_targets(resources)
        self.assertEqual([r.name for r in delete], ["api", "f"])
        self.assertEqual([r.name for r in skip], ["untagged"])

    def test_refuses_to_delete_an_untagged_resource(self):
        with self.assertRaisesRegex(ValueError, "isn't tagged"):
            aws_infra.delete_resource(FakeAccount(), Resource("IAM role", "someone-elses"), REGION)

    def test_nuke_then_setup_rebuilds_the_project(self):
        account = FakeAccount()
        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        account.configuration_set = {"project": "nerdfest"}
        policy = f"arn:aws:iam::{ACCOUNT}:policy/service-role/old-logs"
        account.policies[policy] = {"project": "nerdfest"}
        account.roles["event-rsvp-role"]["Attached"].append(policy)

        resources = aws_tags.discover(account, tag_settings())
        delete, skip = aws_infra.nuke_targets(resources)
        self.assertEqual(skip, [])
        for resource in delete:
            aws_infra.delete_resource(account, resource, REGION)
        self.assertEqual((account.roles, account.policies, account.functions, account.apis,
                          account.log_groups, account.identities, account.configuration_set),
                         ({}, {}, {}, {}, {}, {}, None))

        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        ok, lines = aws_tags.check_report(aws_tags.discover(account, tag_settings()))
        self.assertTrue(ok, lines)

    def test_a_policy_used_outside_nerdfest_is_kept(self):
        account = FakeAccount()
        policy = f"arn:aws:iam::{ACCOUNT}:policy/shared"
        account.policies[policy] = {"project": "nerdfest"}
        account.roles["other"] = {"Arn": "x", "Tags": {}, "Inline": {}, "Attached": [policy]}
        message = aws_infra.delete_resource(account, Resource("IAM policy", "shared", policy, {"project": "nerdfest"}),
                                            REGION)
        self.assertIn("Kept", message)
        self.assertIn(policy, account.policies)

    def test_reports_tagged_resources_it_cannot_delete_and_drops_stale_pools(self):
        account = FakeAccount()
        known = f"arn:aws:apigateway:{REGION}::/apis/api1"
        account.tagged_index = [
            known, f"{known}/stages/$default",
            f"arn:aws:s3:::nerdfest-bucket",
            f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{REGION}_Deleted",
        ]
        self.assertEqual(aws_infra.tagged_elsewhere(account, {known}), ["arn:aws:s3:::nerdfest-bucket"])


def load_setup_script():
    path = Path(__file__).with_name("configure-social-login.py")
    spec = importlib.util.spec_from_file_location("configure_social_login_nuke", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GeneralNukeTests(unittest.TestCase):
    setup = load_setup_script()

    def run_nuke(self, answer):
        account = FakeAccount()
        aws_infra.ensure_infra(account, infra(), log=quiet, sleep=no_sleep)
        account.calls.clear()
        variables = {"PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}",
                     "AWS_LAMBDA_FUNCTION_NAME": "event-rsvp", "SES_IDENTITIES": f"example.org {ORGANIZER}"}
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            stdout = json.dumps([{"name": "SES_IDENTITIES"}, {"name": "SUPABASE_KEY"}])
            return subprocess.CompletedProcess(command, 0, stdout=stdout)
        module = self.setup
        with patch.object(module.aws_tags, "aws_cli", account), \
                patch.object(module.aws_tags, "github_variables", return_value=variables), \
                patch.object(module, "aws_ready", return_value=True), \
                patch.object(module, "delete_cognito_pool") as delete_pool, \
                patch.object(module, "aws", return_value={"UserPool": {"Id": POOL_ID}}), \
                patch.object(module, "save_setup_values") as save, \
                patch.object(module.subprocess, "run", side_effect=run), \
                patch("builtins.input", return_value=answer), \
                patch.dict(module.os.environ, {"SUPABASE_URL": "https://abcd.supabase.co", "COGNITO_REGION": "",
                                               "COGNITO_USER_POOL_ID": ""}), \
                redirect_stdout(io.StringIO()) as output:
            module.general_nuke()
        return account, commands, delete_pool, save, output.getvalue()

    def test_nothing_is_deleted_without_the_exact_phrase(self):
        account, commands, delete_pool, save, output = self.run_nuke("yes")
        self.assertEqual(account.writes(), [])
        self.assertFalse(any("delete" in command for command in commands))
        delete_pool.assert_not_called()
        save.assert_not_called()
        self.assertIn("Nuke cancelled", output)
        self.assertIn("Supabase project abcd", output)

    def test_the_phrase_deletes_aws_supabase_github_and_dotenv(self):
        account, commands, delete_pool, save, _ = self.run_nuke("nuke nerdfest")
        self.assertEqual((account.functions, account.apis, account.roles, account.identities), ({}, {}, {}, {}))
        delete_pool.assert_called_once()
        self.assertIn([*self.setup.SUPABASE_CLI, "projects", "delete", "abcd", "--yes"], commands)
        self.assertIn(["gh", "variable", "delete", "SES_IDENTITIES", "--repo", aws_tags.SERVICE_REPO], commands)
        self.assertIn(["gh", "secret", "delete", "SUPABASE_KEY", "--repo", aws_tags.SERVICE_REPO], commands)
        self.assertNotIn("AWS_ACCESS_KEY_ID", json.dumps(commands))
        save.assert_called_once_with(dict.fromkeys(self.setup.NUKE_ENV_KEYS, ""))


if __name__ == "__main__":
    unittest.main()
