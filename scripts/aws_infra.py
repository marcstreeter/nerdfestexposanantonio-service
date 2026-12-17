"""Create Nerd Fest's AWS resources, and delete them all for general:nuke.

Setup creates only what is missing and tags it project=nerdfest on create.
Existing resources are left as they are, apart from the Lambda role's inline
policies, which are rewritten when they differ from what the service needs.
Nuke deletes only resources that carry project=nerdfest.
"""

import base64
import io
import json
import time
import zipfile
from dataclasses import dataclass

import aws_tags
from aws_tags import PROJECT_TAG_KEY, PROJECT_TAG_VALUE, PROJECT_TAGS, AwsError, not_found

API_NAME = "nerdfest"
RSVP_PATH = "/nerdfest-satx-rsvp"
RSVP_ROUTE = f"POST {RSVP_PATH}"
SITE_ORIGINS = ["https://nerdfestexpo.com", "https://www.nerdfestexpo.com", "http://localhost:3000"]
CORS = {
    "AllowCredentials": False,
    "AllowHeaders": ["content-type", "authorization"],
    "AllowMethods": ["POST"],
    "AllowOrigins": SITE_ORIGINS,
    "ExposeHeaders": ["content-length", "content-type", "x-amzn-trace-id"],
    "MaxAge": 86400,
}
LAMBDA = {"Runtime": "python3.12", "Handler": "main.lambda_handler", "MemorySize": 128, "Timeout": 20,
          "Architectures": ["x86_64"]}
LOGS_POLICY_NAME = "NerdfestLambdaLogs"
INVOKE_STATEMENT_ID = "nerdfest-api-invoke"
TAG_LIST = [{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}]
TRUST_POLICY = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
}
# Until the deploy workflow uploads the service, the function answers 503.
PLACEHOLDER_HANDLER = (
    "def lambda_handler(event, context):\n"
    "    return {'statusCode': 503, 'body': 'Not deployed yet. Run mise run deploy.'}\n"
)


@dataclass
class Infra:
    region: str
    lambda_name: str
    pool_id: str
    confirmation_from: str
    organizer_email: str
    ses_identities: list


def placeholder_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.py", PLACEHOLDER_HANDLER)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def ses_identity_for(address, identities):
    """The SES identity that verifies `address`: the address itself, or its domain."""
    domain = address.rsplit("@", 1)[-1]
    return address if address in identities or domain not in identities else domain


def statement(actions, resource, condition=None):
    item = {"Effect": "Allow", "Action": actions, "Resource": resource}
    if condition:
        item["Condition"] = condition
    return {"Version": "2012-10-17", "Statement": [item]}


def role_policies(infra, account):
    """Inline policies the service Lambda needs, by name."""
    region = infra.region
    pool_arn = f"arn:aws:cognito-idp:{region}:{account}:userpool/{infra.pool_id}"

    def identity(address):
        return f"arn:aws:ses:{region}:{account}:identity/{ses_identity_for(address, infra.ses_identities)}"
    policies = {
        "VolunteerAccountDirectory": statement([
            "cognito-idp:ListUsers", "cognito-idp:AdminListGroupsForUser", "cognito-idp:AdminGetUser",
            "cognito-idp:AdminAddUserToGroup", "cognito-idp:AdminRemoveUserFromGroup", "cognito-idp:CreateGroup",
        ], pool_arn),
        "VolunteerAccountDeletion": statement(
            ["cognito-idp:AdminDisableUser", "cognito-idp:AdminDeleteUser"], pool_arn,
        ),
    }
    if infra.confirmation_from:
        policies["VolunteerSignupConfirmationEmail"] = statement(
            "ses:SendEmail", identity(infra.confirmation_from),
            {"StringEquals": {"ses:FromAddress": infra.confirmation_from}},
        )
    if infra.organizer_email:
        # Organizer notices go from the organizer address to itself only.
        policies["VolunteerSignupEmail"] = statement(
            "ses:SendEmail", identity(infra.organizer_email), {
                "StringEquals": {"ses:FromAddress": infra.organizer_email},
                "ForAllValues:StringEquals": {"ses:Recipients": [infra.organizer_email]},
                "Null": {"ses:Recipients": "false"},
            },
        )
    return policies


def logs_policy(region, account, log_group):
    return statement(
        ["logs:CreateLogStream", "logs:PutLogEvents"],
        f"arn:aws:logs:{region}:{account}:log-group:{log_group}:*",
    )


def get_or_none(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except AwsError as error:
        if not_found(error):
            return None
        raise


def find_api(call, region, function_arn):
    """The HTTP API whose integration targets the function, if any."""
    for api in call("apigatewayv2", "get-apis", region=region).get("Items", []):
        integrations = call("apigatewayv2", "get-integrations", "--api-id", api["ApiId"], region=region)
        if any(function_arn in aws_tags.integration_targets(item.get("IntegrationUri"))
               for item in integrations.get("Items", [])):
            return api
    return None


def ensure_infra(call, infra, apply=True, log=print, sleep=time.sleep):
    """Create whatever is missing. With apply=False, only report what would be created.

    Returns (actions, endpoint). The endpoint is None when the API doesn't exist yet.
    """
    region = infra.region
    actions = []

    def act(description):
        actions.append(description)
        if apply:
            log(description)

    account = call("sts", "get-caller-identity", region=region)["Account"]
    function = get_or_none(call, "lambda", "get-function", "--function-name", infra.lambda_name, region=region)
    log_group = f"/aws/lambda/{infra.lambda_name}"

    # Execution role
    role_created = False
    if function:
        role_arn = function["Configuration"]["Role"]
        role_name = role_arn.rsplit("/", 1)[1]
    else:
        role_name = f"{infra.lambda_name}-role"
        role = get_or_none(call, "iam", "get-role", "--role-name", role_name)
        role_arn = role["Role"]["Arn"] if role else f"arn:aws:iam::{account}:role/service-role/{role_name}"
        if not role:
            role_created = True
            act(f"Create IAM role {role_name}")
            if apply:
                call("iam", "create-role", payload={
                    "RoleName": role_name, "Path": "/service-role/", "Tags": TAG_LIST,
                    "AssumeRolePolicyDocument": json.dumps(TRUST_POLICY),
                    "Description": "Nerd Fest RSVP Lambda execution role",
                })
            policies = {LOGS_POLICY_NAME: logs_policy(region, account, log_group)}
            for name, document in policies.items():
                act(f"Add inline policy {name} to {role_name}")
                if apply:
                    call("iam", "put-role-policy", payload={
                        "RoleName": role_name, "PolicyName": name, "PolicyDocument": json.dumps(document),
                    })
    for name, document in role_policies(infra, account).items():
        current = None if role_created else get_or_none(
            call, "iam", "get-role-policy", "--role-name", role_name, "--policy-name", name)
        if current and current.get("PolicyDocument") == document:
            continue
        act(f"{'Update' if current else 'Add'} inline policy {name} on {role_name}")
        if apply:
            call("iam", "put-role-policy", payload={
                "RoleName": role_name, "PolicyName": name, "PolicyDocument": json.dumps(document),
            })

    # Log group
    groups = call("logs", "describe-log-groups", "--log-group-name-prefix", log_group, region=region)
    if not any(group["logGroupName"] == log_group for group in groups.get("logGroups", [])):
        act(f"Create log group {log_group}")
        if apply:
            call("logs", "create-log-group", region=region, payload={"logGroupName": log_group, "tags": PROJECT_TAGS})

    # Lambda function
    function_arn = f"arn:aws:lambda:{region}:{account}:function:{infra.lambda_name}"
    if not function:
        act(f"Create Lambda function {infra.lambda_name} (placeholder code until the first deploy)")
        if apply:
            create_function(call, infra, role_arn, log_group, sleep)

    # HTTP API, integration, route and stage
    api = find_api(call, region, function_arn) if function else None
    if api:
        api_id, endpoint = api["ApiId"], api["ApiEndpoint"]
        routes = call("apigatewayv2", "get-routes", "--api-id", api_id, region=region).get("Items", [])
        if not any(route["RouteKey"] == RSVP_ROUTE for route in routes):
            log(f"WARNING: API {api['Name']} ({api_id}) has no {RSVP_ROUTE} route. Check it in the console.")
    else:
        act(f"Create HTTP API {API_NAME} with route {RSVP_ROUTE} and an auto-deployed $default stage")
        api_id = endpoint = None
        if apply:
            api_id, endpoint = create_api(call, region, function_arn)

    # Permission for API Gateway to invoke the function
    source_arn = f"arn:aws:execute-api:{region}:{account}:{api_id}/*/*{RSVP_PATH}"
    allowed = False
    if function and api_id:
        policy = get_or_none(call, "lambda", "get-policy", "--function-name", infra.lambda_name, region=region)
        statements = json.loads(policy["Policy"])["Statement"] if policy else []
        allowed = any(
            item.get("Principal", {}).get("Service") == "apigateway.amazonaws.com"
            and f":{api_id}/" in json.dumps(item.get("Condition", {}))
            for item in statements
        )
    if not allowed:
        act(f"Allow API Gateway to invoke {infra.lambda_name}")
        if apply:
            call("lambda", "add-permission", region=region, payload={
                "FunctionName": infra.lambda_name, "StatementId": INVOKE_STATEMENT_ID,
                "Action": "lambda:InvokeFunction", "Principal": "apigateway.amazonaws.com", "SourceArn": source_arn,
            })

    actions += ensure_ses_identities(call, region, infra.ses_identities, apply, log)
    return actions, f"{endpoint}{RSVP_PATH}" if endpoint else None


def create_function(call, infra, role_arn, log_group, sleep):
    payload = {
        "FunctionName": infra.lambda_name, "Role": role_arn, "Code": {"ZipFile": placeholder_zip()},
        "LoggingConfig": {"LogFormat": "Text", "LogGroup": log_group}, "Tags": PROJECT_TAGS, **LAMBDA,
    }
    for attempt in range(12):
        try:
            call("lambda", "create-function", region=infra.region, payload=payload)
            break
        except AwsError as error:
            # A new role takes a few seconds before Lambda can assume it.
            if error.code != "InvalidParameterValueException" or attempt == 11:
                raise
            sleep(5)
    for _ in range(60):
        state = call("lambda", "get-function", "--function-name", infra.lambda_name, region=infra.region)
        if state["Configuration"].get("State") == "Active":
            return
        sleep(2)
    raise ValueError(f"Lambda {infra.lambda_name} did not become active. Check it in the console and rerun setup.")


def create_api(call, region, function_arn):
    api = call("apigatewayv2", "create-api", region=region, payload={
        "Name": API_NAME, "ProtocolType": "HTTP", "CorsConfiguration": CORS, "Tags": PROJECT_TAGS,
    })
    api_id = api["ApiId"]
    integration = call("apigatewayv2", "create-integration", region=region, payload={
        "ApiId": api_id, "IntegrationType": "AWS_PROXY", "IntegrationUri": function_arn,
        "IntegrationMethod": "POST", "PayloadFormatVersion": "2.0", "TimeoutInMillis": 30000,
    })
    call("apigatewayv2", "create-route", region=region, payload={
        "ApiId": api_id, "RouteKey": RSVP_ROUTE, "Target": f"integrations/{integration['IntegrationId']}",
    })
    call("apigatewayv2", "create-stage", region=region, payload={
        "ApiId": api_id, "StageName": "$default", "AutoDeploy": True, "Tags": PROJECT_TAGS,
    })
    return api_id, api["ApiEndpoint"]


def ensure_ses_identities(call, region, identities, apply=True, log=print):
    """Create missing SES identities, tagged. SES then emails each address a verification link."""
    actions = []
    for identity in identities:
        if get_or_none(call, "sesv2", "get-email-identity", "--email-identity", identity, region=region):
            continue
        description = f"Create SES identity {identity}"
        actions.append(description)
        if not apply:
            continue
        log(description)
        created = call("sesv2", "create-email-identity", region=region,
                       payload={"EmailIdentity": identity, "Tags": TAG_LIST})
        if "@" in identity:
            log(f"  SES sent a verification email to {identity}. Open its link before the Lambda sends from it.")
        else:
            log(f"  Add these CNAME records to {identity}'s DNS to verify it:")
            for token in (created.get("DkimAttributes") or {}).get("Tokens", []):
                log(f"    {token}._domainkey.{identity}  →  {token}.dkim.amazonses.com")
    return actions


# --- Nuke ---------------------------------------------------------------------------------------

# The Lambda goes last: discovery starts from it, so a nuke that stops early can be rerun.
DELETE_ORDER = (
    "API Gateway API", "SES configuration set", "SES identity", "CloudWatch log group",
    "IAM role (Lambda execution)", "IAM role", "IAM policy", "Lambda function",
)


def nuke_targets(resources):
    """Split resources into (delete, skip). Only existing resources tagged project=nerdfest are deleted.

    API stages go with their API and the Cognito pool is deleted by the caller, so neither is listed.
    """
    delete, skip = [], []
    for resource in resources:
        if resource.kind in {"API Gateway stage", "Cognito user pool"} or not resource.exists:
            continue
        (delete if resource.tagged else skip).append(resource)
    delete.sort(key=lambda resource: DELETE_ORDER.index(resource.kind))
    return delete, skip


def delete_role(call, role_name):
    for name in call("iam", "list-role-policies", "--role-name", role_name).get("PolicyNames", []):
        call("iam", "delete-role-policy", "--role-name", role_name, "--policy-name", name)
    for policy in call("iam", "list-attached-role-policies", "--role-name", role_name).get("AttachedPolicies", []):
        call("iam", "detach-role-policy", "--role-name", role_name, "--policy-arn", policy["PolicyArn"])
    for profile in call("iam", "list-instance-profiles-for-role", "--role-name", role_name).get("InstanceProfiles", []):
        call("iam", "remove-role-from-instance-profile", "--role-name", role_name,
             "--instance-profile-name", profile["InstanceProfileName"])
    call("iam", "delete-role", "--role-name", role_name)


def delete_policy(call, policy_arn):
    """Delete a customer-managed policy once nothing else uses it. Returns False if still attached."""
    entities = call("iam", "list-entities-for-policy", "--policy-arn", policy_arn)
    if any(entities.get(key) for key in ("PolicyRoles", "PolicyUsers", "PolicyGroups")):
        return False
    for version in call("iam", "list-policy-versions", "--policy-arn", policy_arn).get("Versions", []):
        if not version["IsDefaultVersion"]:
            call("iam", "delete-policy-version", "--policy-arn", policy_arn, "--version-id", version["VersionId"])
    call("iam", "delete-policy", "--policy-arn", policy_arn)
    return True


def delete_resource(call, resource, region):
    """Delete one tagged resource. Returns a message, or None when it was kept."""
    if not resource.tagged:
        raise ValueError(f"Refusing to delete {resource.kind} {resource.name}: it isn't tagged "
                         f"{PROJECT_TAG_KEY}={PROJECT_TAG_VALUE}.")
    try:
        if resource.kind == "API Gateway API":
            call("apigatewayv2", "delete-api", "--api-id", resource.arn.rsplit("/", 1)[1], region=region)
        elif resource.kind == "Lambda function":
            call("lambda", "delete-function", "--function-name", resource.name, region=region)
        elif resource.kind == "CloudWatch log group":
            call("logs", "delete-log-group", "--log-group-name", resource.name, region=region)
        elif resource.kind == "SES configuration set":
            call("sesv2", "delete-configuration-set", "--configuration-set-name", resource.name, region=region)
        elif resource.kind == "SES identity":
            call("sesv2", "delete-email-identity", "--email-identity", resource.name, region=region)
        elif resource.kind.startswith("IAM role"):
            delete_role(call, resource.name)
        elif resource.kind == "IAM policy":
            if not delete_policy(call, resource.arn):
                return f"Kept IAM policy {resource.name}: something outside Nerd Fest still uses it."
        else:
            raise ValueError(f"No delete rule for {resource.kind}.")
    except AwsError as error:
        if not not_found(error):
            raise
    return f"Deleted {resource.kind} {resource.name}"


def tagged_elsewhere(call, known_arns):
    """ARNs tagged project=nerdfest in any region that nuke doesn't handle. Read-only.

    The tagging index keeps deleted resources for a while, so Cognito pools that no longer exist are dropped.
    """
    regions = [r["RegionName"] for r in call("ec2", "describe-regions", region="us-east-1").get("Regions", [])]
    found = []
    for region in regions:
        try:
            listed = call("resourcegroupstaggingapi", "get-resources", region=region, payload={
                "TagFilters": [{"Key": PROJECT_TAG_KEY, "Values": [PROJECT_TAG_VALUE]}],
            })
        except AwsError:
            continue
        for item in listed.get("ResourceTagMappingList", []):
            arn = item["ResourceARN"]
            if arn in known_arns or any(arn.startswith(f"{known}/") for known in known_arns):
                continue
            if ":cognito-idp:" in arn and ":userpool/" in arn:
                pool_id = arn.rsplit("/", 1)[1]
                if get_or_none(call, "cognito-idp", "describe-user-pool", "--user-pool-id", pool_id,
                               region=arn.split(":")[3]) is None:
                    continue
            found.append(arn)
    return found
