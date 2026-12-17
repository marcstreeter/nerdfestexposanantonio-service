#!/usr/bin/env python3
"""Tag Nerd Fest's AWS resources with project=nerdfest, and check that they carry it.

HOMELAB's `nerdfest` AWS budget is filtered to the cost-allocation tag
project=nerdfest, so it only sees spend on resources tagged here.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_TAG_KEY = "project"
PROJECT_TAG_VALUE = "nerdfest"
PROJECT_TAGS = {PROJECT_TAG_KEY: PROJECT_TAG_VALUE}

# SES sends through this configuration set once the Lambda's SES_CONFIGURATION_SET is set.
SES_CONFIGURATION_SET = "nerdfest"
SES_POLICY_NAME = "NerdfestSesConfigurationSet"
SERVICE_REPO = "marcstreeter/nerdfestexposanantonio-service"
SITE_REPO = "marcstreeter/nerdfestexposanantonio"


class AwsError(ValueError):
    def __init__(self, operation, code):
        super().__init__(f"AWS CLI {operation} failed ({code}). Check AWS access and the resource.")
        self.code = code


def aws_cli(service, operation, *options, region=None, payload=None):
    """Run one AWS CLI call and return its JSON output."""
    command = ["aws", service, operation, "--no-cli-pager", "--output", "json", *options]
    if region:
        command += ["--region", region]
    with tempfile.TemporaryDirectory(prefix="nerdfest-tags-") as directory:
        if payload is not None:
            path = Path(directory) / "request.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            command += ["--cli-input-json", f"file://{path}"]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        match = re.search(r"An error occurred \(([A-Za-z0-9]+)\)", result.stderr)
        raise AwsError(f"{service} {operation}", match.group(1) if match else f"exit {result.returncode}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


# Tagging settings are GitHub Actions variables in the service repo, so every
# machine and every rerun of setup sees the same list.
TAG_VARIABLES = ("AWS_LAMBDA_FUNCTION_NAME", "SES_IDENTITIES", "IAM_ROLES")
COGNITO_ISSUER = re.compile(r"^https://cognito-idp\.([a-z0-9-]+)\.amazonaws\.com/(\1_[A-Za-z0-9]+)/?$")


def github_variables(repo=SERVICE_REPO, run=subprocess.run):
    """Read the repo's GitHub Actions variables as {name: value}."""
    try:
        result = run(["gh", "variable", "list", "--repo", repo, "--json", "name,value"],
                     capture_output=True, text=True, check=False)
    except OSError:
        result = None
    if result is None or result.returncode:
        raise ValueError(f"Could not read GitHub Actions variables in {repo}. Run gh auth login and retry.")
    return {item["name"]: item["value"] for item in json.loads(result.stdout or "[]")}


def set_github_variable(name, value, repo=SERVICE_REPO, run=subprocess.run):
    try:
        run(["gh", "variable", "set", name, "--repo", repo, "--body", value],
            stdout=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"Could not set GitHub Actions variable {name} in {repo}. "
                         "Check GitHub CLI access and rerun setup.") from None


def delete_github_variable(name, repo=SERVICE_REPO, run=subprocess.run):
    try:
        run(["gh", "variable", "delete", name, "--repo", repo], stdout=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise ValueError(f"Could not delete GitHub Actions variable {name} in {repo}. "
                         "Check GitHub CLI access and retry.") from None


@dataclass
class Settings:
    region: str
    lambda_name: str
    pool_id: str
    ses_identities: list = field(default_factory=list)
    iam_roles: list = field(default_factory=list)

    @classmethod
    def load(cls, variables, env=os.environ):
        """Build settings from the service repo's GitHub Actions variables.

        The region and pool come from .env when Cognito setup saved them there,
        and otherwise from the PUBLIC_COGNITO_ISSUER variable.
        """
        def variable(key):
            return (variables.get(key) or "").strip()

        def local(key):
            return (env.get(key) or "").strip()
        issuer = COGNITO_ISSUER.match(variable("PUBLIC_COGNITO_ISSUER"))
        issuer_region, issuer_pool = issuer.groups() if issuer else ("", "")
        return cls(
            region=local("COGNITO_REGION") or issuer_region or local("AWS_REGION") or local("AWS_DEFAULT_REGION"),
            lambda_name=variable("AWS_LAMBDA_FUNCTION_NAME"),
            pool_id=local("COGNITO_USER_POOL_ID") or issuer_pool,
            ses_identities=variable("SES_IDENTITIES").split(),
            iam_roles=variable("IAM_ROLES").split(),
        )

    def missing(self):
        names = {
            "PUBLIC_COGNITO_ISSUER": self.region,
            "AWS_LAMBDA_FUNCTION_NAME": self.lambda_name,
            "SES_IDENTITIES": self.ses_identities,
        }
        return [name for name, value in names.items() if not value]


@dataclass
class Resource:
    kind: str
    name: str
    arn: str = ""
    tags: dict = field(default_factory=dict)
    exists: bool = True
    unresolved: bool = False

    @property
    def tagged(self):
        return self.exists and self.tags.get(PROJECT_TAG_KEY) == PROJECT_TAG_VALUE


def tag_list(tags):
    """Convert [{'Key': k, 'Value': v}] to {k: v}."""
    return {item["Key"]: item["Value"] for item in tags or []}


LAMBDA_ARN = re.compile(r"arn:aws[a-z-]*:lambda:[a-z0-9-]+:[0-9]{12}:function:[A-Za-z0-9_-]+")


def integration_targets(uri):
    """Unqualified Lambda ARNs in a plain, qualified or invocation-style integration URI."""
    return {match.group(0) for match in LAMBDA_ARN.finditer(uri or "")}


def not_found(error):
    return isinstance(error, AwsError) and error.code in {
        "ResourceNotFoundException", "NotFoundException", "NoSuchEntity", "NoSuchEntityException",
    }


def discover(call, settings):
    """Return every Nerd Fest resource this repo knows about. Read-only."""
    region = settings.region
    resources = []

    function = None
    try:
        function = call("lambda", "get-function", "--function-name", settings.lambda_name, region=region)
    except AwsError as error:
        if not not_found(error):
            raise
        resources.append(Resource("Lambda function", settings.lambda_name, exists=False))
    if function:
        configuration = function["Configuration"]
        function_arn = configuration["FunctionArn"]
        account = function_arn.split(":")[4]
        resources.append(Resource("Lambda function", settings.lambda_name, function_arn, function.get("Tags") or {}))

        log_group = (configuration.get("LoggingConfig") or {}).get("LogGroup") or f"/aws/lambda/{settings.lambda_name}"
        log_arn = f"arn:aws:logs:{region}:{account}:log-group:{log_group}"
        try:
            tags = call("logs", "list-tags-for-resource", "--resource-arn", log_arn, region=region).get("tags", {})
            resources.append(Resource("CloudWatch log group", log_group, log_arn, tags))
        except AwsError as error:
            if not not_found(error):
                raise
            # Lambda creates the group on first invocation; nothing to tag yet.

        role_name = configuration["Role"].rsplit("/", 1)[1]
        try:
            tags = tag_list(call("iam", "list-role-tags", "--role-name", role_name).get("Tags"))
        except AwsError as error:
            if not not_found(error):
                raise
            resources.append(Resource("IAM role (Lambda execution)", role_name, exists=False))
        else:
            resources.append(Resource("IAM role (Lambda execution)", role_name, configuration["Role"], tags))
            resources += customer_policies(call, role_name)

        for api in call("apigatewayv2", "get-apis", region=region).get("Items", []):
            integrations = call("apigatewayv2", "get-integrations", "--api-id", api["ApiId"], region=region)
            uris = [item.get("IntegrationUri") or "" for item in integrations.get("Items", [])]
            api_arn = f"arn:aws:apigateway:{region}::/apis/{api['ApiId']}"
            if any("${stageVariables." in uri for uri in uris):
                # Stage variables can point at the function; fail the check rather than skip it.
                resources.append(Resource("API Gateway API", f"{api['Name']} ({api['ApiId']})", api_arn,
                                          exists=False, unresolved=True))
                continue
            if not any(function_arn in integration_targets(uri) for uri in uris):
                continue
            resources.append(Resource("API Gateway API", f"{api['Name']} ({api['ApiId']})", api_arn, api.get("Tags") or {}))
            for stage in call("apigatewayv2", "get-stages", "--api-id", api["ApiId"], region=region).get("Items", []):
                resources.append(Resource(
                    "API Gateway stage", f"{api['ApiId']}/{stage['StageName']}",
                    f"{api_arn}/stages/{stage['StageName']}", stage.get("Tags") or {},
                ))

    if settings.pool_id:
        pool_region = settings.pool_id.split("_", 1)[0]
        try:
            pool = call("cognito-idp", "describe-user-pool", "--user-pool-id", settings.pool_id, region=pool_region)["UserPool"]
            resources.append(Resource("Cognito user pool", f"{pool['Name']} ({pool['Id']})", pool["Arn"], pool.get("UserPoolTags") or {}))
        except AwsError as error:
            if not not_found(error):
                raise
            resources.append(Resource("Cognito user pool", settings.pool_id, exists=False))

    for role_name in settings.iam_roles:
        try:
            role = call("iam", "get-role", "--role-name", role_name)["Role"]
        except AwsError as error:
            if not not_found(error):
                raise
            resources.append(Resource("IAM role", role_name, exists=False))
            continue
        resources.append(Resource("IAM role", role_name, role["Arn"], tag_list(role.get("Tags"))))
        resources += customer_policies(call, role_name)

    account = None
    for identity in settings.ses_identities:
        try:
            details = call("sesv2", "get-email-identity", "--email-identity", identity, region=region)
        except AwsError as error:
            if not not_found(error):
                raise
            resources.append(Resource("SES identity", identity, exists=False))
            continue
        account = account or call("sts", "get-caller-identity", region=region)["Account"]
        resources.append(Resource(
            "SES identity", identity, f"arn:aws:ses:{region}:{account}:identity/{identity}", tag_list(details.get("Tags")),
        ))

    configuration_set = find_configuration_set(call, region)
    if configuration_set:
        resources.append(configuration_set)
    return resources


def customer_policies(call, role_name):
    """Customer-managed policies attached to a role. AWS managed policies belong to AWS and aren't tagged."""
    found = []
    attached = call("iam", "list-attached-role-policies", "--role-name", role_name).get("AttachedPolicies", [])
    for policy in attached:
        if ":aws:policy/" in policy["PolicyArn"]:
            continue
        details = call("iam", "get-policy", "--policy-arn", policy["PolicyArn"])["Policy"]
        found.append(Resource("IAM policy", policy["PolicyName"], policy["PolicyArn"], tag_list(details.get("Tags"))))
    return found


def find_configuration_set(call, region):
    try:
        details = call("sesv2", "get-configuration-set", "--configuration-set-name", SES_CONFIGURATION_SET, region=region)
    except AwsError as error:
        if not_found(error):
            return None
        raise
    account = call("sts", "get-caller-identity", region=region)["Account"]
    return Resource(
        "SES configuration set", SES_CONFIGURATION_SET,
        configuration_set_arn(region, account), tag_list(details.get("Tags")),
    )


def configuration_set_arn(region, account):
    return f"arn:aws:ses:{region}:{account}:configuration-set/{SES_CONFIGURATION_SET}"


def tag_resource(call, resource, region):
    """Add project=nerdfest to one resource. Tagging leaves other tags in place."""
    if resource.kind == "Lambda function":
        call("lambda", "tag-resource", region=region, payload={"Resource": resource.arn, "Tags": PROJECT_TAGS})
    elif resource.kind == "CloudWatch log group":
        call("logs", "tag-resource", region=region, payload={"resourceArn": resource.arn, "tags": PROJECT_TAGS})
    elif resource.kind.startswith("IAM role"):
        call("iam", "tag-role", payload={
            "RoleName": resource.name, "Tags": [{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
        })
    elif resource.kind == "IAM policy":
        call("iam", "tag-policy", payload={
            "PolicyArn": resource.arn, "Tags": [{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
        })
    elif resource.kind.startswith("API Gateway"):
        call("apigatewayv2", "tag-resource", region=region, payload={"ResourceArn": resource.arn, "Tags": PROJECT_TAGS})
    elif resource.kind == "Cognito user pool":
        call("cognito-idp", "tag-resource", region=resource.arn.split(":")[3],
             payload={"ResourceArn": resource.arn, "Tags": PROJECT_TAGS})
    elif resource.kind.startswith("SES"):
        call("sesv2", "tag-resource", region=region, payload={
            "ResourceArn": resource.arn, "Tags": [{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
        })
    else:
        raise ValueError(f"No tagging rule for {resource.kind}.")


def apply_tags(call, settings, resources=None):
    """Tag every existing resource that lacks project=nerdfest. Safe to rerun."""
    resources = discover(call, settings) if resources is None else resources
    changed = []
    for resource in resources:
        if resource.exists and not resource.tagged:
            tag_resource(call, resource, settings.region)
            changed.append(resource)
    return changed


def check_report(resources):
    """Return (ok, lines) for the resource list."""
    lines = []
    failures = 0
    for resource in resources:
        if resource.unresolved:
            status = "UNRESOLVED"
        elif not resource.exists:
            status = "MISSING"
        elif resource.tagged:
            status = "ok"
        else:
            value = resource.tags.get(PROJECT_TAG_KEY)
            status = "UNTAGGED" if value is None else f"WRONG VALUE ({value!r})"
        failures += status != "ok"
        note = "  (Lambda target set by a stage variable; check it by hand)" if resource.unresolved else ""
        lines.append(f"{status:<10} {resource.kind:<28} {resource.name}{note}")
    if not resources:
        lines.append("No Nerd Fest resources found. Check the GitHub Actions variables with mise run aws:settings.")
        failures += 1
    return failures == 0, lines


def role_policy(region, account):
    return {
        "Version": "2012-10-17",
        "Statement": [{
            # The identity statements still limit the sender and recipients.
            "Effect": "Allow",
            "Action": "ses:SendEmail",
            "Resource": configuration_set_arn(region, account),
        }],
    }


def ensure_ses_configuration_set(call, settings):
    """Create the tagged SES configuration set and let the Lambda send through it."""
    region = settings.region
    function = call("lambda", "get-function", "--function-name", settings.lambda_name, region=region)
    role_name = function["Configuration"]["Role"].rsplit("/", 1)[1]
    account = function["Configuration"]["FunctionArn"].split(":")[4]

    existing = find_configuration_set(call, region)
    if existing is None:
        call("sesv2", "create-configuration-set", region=region, payload={
            "ConfigurationSetName": SES_CONFIGURATION_SET,
            "Tags": [{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
        })
        created = True
    else:
        created = False
        if not existing.tagged:
            tag_resource(call, existing, region)
    call("iam", "put-role-policy", payload={
        "RoleName": role_name, "PolicyName": SES_POLICY_NAME,
        "PolicyDocument": json.dumps(role_policy(region, account)),
    })
    return created


def remove_ses_configuration_set(call, settings):
    """Delete what ensure_ses_configuration_set created. Missing pieces are skipped."""
    region = settings.region
    removed = []
    if settings.lambda_name:
        try:
            function = call("lambda", "get-function", "--function-name", settings.lambda_name, region=region)
        except AwsError as error:
            if not not_found(error):
                raise
        else:
            role_name = function["Configuration"]["Role"].rsplit("/", 1)[1]
            try:
                call("iam", "delete-role-policy", "--role-name", role_name, "--policy-name", SES_POLICY_NAME)
                removed.append(f"IAM policy {role_name}/{SES_POLICY_NAME}")
            except AwsError as error:
                if not not_found(error):
                    raise
    try:
        call("sesv2", "delete-configuration-set", "--configuration-set-name", SES_CONFIGURATION_SET, region=region)
        removed.append(f"SES configuration set {SES_CONFIGURATION_SET}")
    except AwsError as error:
        if not not_found(error):
            raise
    return removed


def main(argv=None, call=aws_cli, env=os.environ, variables=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="List Nerd Fest resources and fail if any lacks the tag.")
    action.add_argument("--apply", action="store_true", help="Add project=nerdfest where it is missing.")
    action.add_argument("--ses", action="store_true", help="Create the tagged SES configuration set and its Lambda permission.")
    args = parser.parse_args(argv)

    settings = Settings.load(github_variables() if variables is None else variables, env)
    missing = settings.missing()
    if missing:
        raise ValueError(f"Set GitHub Actions variable {', '.join(missing)} in {SERVICE_REPO}, "
                         "or run mise run general:setup to be asked for it.")

    if args.ses:
        created = ensure_ses_configuration_set(call, settings)
        print(f"{'Created' if created else 'Kept'} SES configuration set {SES_CONFIGURATION_SET} "
              f"tagged {PROJECT_TAG_KEY}={PROJECT_TAG_VALUE}, and allowed the Lambda role to send through it.")
        print(f"The Lambda uses it once GitHub variable SES_CONFIGURATION_SET={SES_CONFIGURATION_SET} "
              f"is set in {SERVICE_REPO} and the service is redeployed.")
        return 0

    resources = discover(call, settings)
    if args.apply:
        for resource in apply_tags(call, settings, resources):
            resource.tags[PROJECT_TAG_KEY] = PROJECT_TAG_VALUE
            print(f"Tagged {resource.kind} {resource.name}")
    ok, lines = check_report(resources)
    print(f"{PROJECT_TAG_KEY}={PROJECT_TAG_VALUE} on Nerd Fest resources in {settings.region}:")
    for line in lines:
        print(f"  {line}")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error))
