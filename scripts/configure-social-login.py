#!/usr/bin/env python3
"""Configure cloud credentials and volunteer sign-in."""

import argparse
import base64
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from shlex import quote
from urllib.parse import urlencode, urlsplit

import aws_infra
import aws_tags


def aws(region, operation, *options, payload=None):
    command = [
        "aws", "cognito-idp", operation, "--region", region,
        "--no-cli-pager", "--output", "json", *options,
    ]
    if payload is not None:
        with tempfile.TemporaryDirectory(prefix="cognito-login-") as directory:
            path = Path(directory) / "request.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            return run_aws([*command, "--cli-input-json", f"file://{path}"], operation)
    return run_aws(command, operation)


def run_aws(command, operation):
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        match = re.search(r"An error occurred \(([A-Za-z0-9]+)\)", result.stderr)
        code = match.group(1) if match else f"exit {result.returncode}"
        version_error = re.search(r"\b(v[0-9]+\.[0-9]+) is not a valid value for apiVersion\b", result.stderr)
        if code == "InvalidParameterException" and version_error:
            raise ValueError(
                f"Cognito rejected Facebook Graph API version {version_error.group(1)}. "
                "Check the Facebook API version dropdown in Cognito and rerun mise run facebook:setup."
            )
        raise ValueError(f"AWS CLI {operation} failed ({code}). Check AWS access and the pool configuration.")
    return json.loads(result.stdout) if result.stdout.strip() else {}



SETUP_FIELDS = {
    "Supabase": ("SUPABASE_URL", "SUPABASE_KEY"),
    "Cognito": ("COGNITO_REGION", "COGNITO_DOMAIN_PREFIX", "COGNITO_CALLBACK_URLS",
                "COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID"),
    "Google": ("GOOGLE_CLOUD_PROJECT", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"),
    "Facebook": ("FACEBOOK_APP_ID", "FACEBOOK_APP_SECRET", "FACEBOOK_API_VERSION"),
}


def configured_values(label):
    values = {key: os.getenv(key, "").strip() for key in SETUP_FIELDS[label]}
    return {
        key: value for key, value in values.items()
        if value and not value.startswith("<") and "SOME-SPECIAL-UNIQUE-COMBINATION" not in value
    }


def preview(value):
    return f"{value[:3]}…" if len(value) > 3 else "…"


def retain_settings(label, values):
    if not values:
        return False
    print(f"{label} settings found:")
    for key, value in values.items():
        print(f"  {key}={preview(value)}")
    choice = input("Skip or update? [S/u] ").strip().lower()
    if choice in {"", "s", "skip"}:
        print(f"Skipped {label}.")
        return True
    if choice not in {"u", "update"}:
        raise ValueError("Enter s to skip or u to update.")
    return False


def wait_for_cli(label, check, login_command):
    while True:
        try:
            return check()
        except (OSError, ValueError, subprocess.CalledProcessError):
            print(f"{label} CLI is not ready. In another terminal, run:")
            print(f"  {login_command}")
            print("Use the same CLI profile as this setup session.")
        while True:
            choice = input("Retry, skip this step, or quit setup? [r/s/q] ").strip().lower()
            if choice in {"r", "retry"}:
                break
            if choice in {"s", "skip"}:
                print(f"Skipped {label} setup.")
                return None
            if choice in {"q", "quit"}:
                raise SystemExit("Setup stopped. Settings already saved are still in .env.")
            print("Enter r to retry, s to skip, or q to quit.")


def check_cli(*command):
    subprocess.run(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
    )
    return True


def aws_ready(region):
    return wait_for_cli(
        "AWS",
        lambda: check_cli("aws", "sts", "get-caller-identity", "--region", region, "--no-cli-pager"),
        f"mise run aws:login -- --region {region}",
    )


def setup_value(key, label, default="", prompt=False):
    value = os.getenv(key, "").strip()
    if value and not prompt:
        return value
    default = value or default
    show_full_default = key in {
        "COGNITO_REGION", "COGNITO_DOMAIN_PREFIX", "COGNITO_CALLBACK_URLS",
    }
    display_default = default if show_full_default or not value else preview(value)
    hint = f" [{display_default}]" if default else ""
    value = input(f"{label}{hint}: ").strip() or default
    if not value:
        raise ValueError(f"{label} is required. Rerun setup or set {key} in .env.")
    return value


def save_setup_values(values):
    path = Path(".env")
    lines = path.read_text(encoding="utf-8").splitlines()
    for key, value in values.items():
        assignment = f"{key}={json.dumps(value)}"
        pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")
        overrides = [index for index, line in enumerate(lines) if pattern.match(line)]
        if overrides:
            for index in overrides:
                lines[index] = assignment
        else:
            lines.append(assignment)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".env.", delete=False,
    ) as temporary:
        target = Path(temporary.name)
        try:
            temporary.write("\n".join(lines) + "\n")
            temporary.close()
            target.replace(path)
        finally:
            target.unlink(missing_ok=True)


def editable_client(region, client):
    client = dict(client)
    for field in ("CreationDate", "LastModifiedDate", "ClientSecret"):
        client.pop(field, None)
    allowed = aws(region, "update-user-pool-client", "--generate-cli-skeleton", "input")
    unknown = client.keys() - allowed.keys()
    if unknown:
        raise ValueError(f"Cannot preserve client settings: {', '.join(sorted(unknown))}. Update AWS CLI and retry.")

    return client


def bootstrap_cognito():
    values = configured_values("Cognito")
    if {"COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID"} <= values.keys():
        if retain_settings("Cognito", values):
            return
    configured = bool(values)
    region = setup_value(
        "COGNITO_REGION", "AWS Region (e.g. us-west-2, us-east-1, eu-west-1)",
        "us-west-2", prompt=configured,
    )
    prefix = setup_value(
        "COGNITO_DOMAIN_PREFIX", "Unique Cognito domain prefix (e.g. my-event-volunteers)",
        prompt=configured,
    )
    urls = list(dict.fromkeys(setup_value(
        "COGNITO_CALLBACK_URLS",
        "Exact site callback URLs, separated by spaces "
        "(e.g. https://nerdfestexpo.com/callback http://localhost:3000/callback)",
        "http://localhost:3000/callback",
        prompt=configured,
    ).split()))
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region):
        raise ValueError("Use an AWS Region such as us-west-2.")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", prefix):
        raise ValueError("Use a valid Cognito domain prefix in COGNITO_DOMAIN_PREFIX.")
    for url in urls:
        parsed = urlsplit(url)
        if (
            not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or parsed.query
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname == "localhost"))
        ):
            raise ValueError("Callback URLs must use HTTPS or HTTP localhost and contain no query or fragment.")

    if not aws_ready(region):
        return

    pool_name = f"{prefix}-volunteers"
    domain = aws(region, "describe-user-pool-domain", "--domain", prefix).get("DomainDescription") or {}
    pools = aws(region, "list-user-pools", "--max-results", "60")["UserPools"]
    matches = [pool["Id"] for pool in pools if pool["Name"] == pool_name]
    if len(matches) > 1:
        raise ValueError(f"Multiple pools named {pool_name} exist in {region}. Choose a different domain prefix.")
    if domain and (not matches or domain.get("UserPoolId") != matches[0]):
        raise ValueError(f"The Cognito domain prefix {prefix} is already in use. Choose another prefix.")

    if matches:
        pool_id = matches[0]
        pool = aws(region, "describe-user-pool", "--user-pool-id", pool_id)["UserPool"]
        if pool.get("UserPoolTags", {}).get("volunteer-setup-domain") != prefix:
            raise ValueError(f"A pool named {pool_name} already exists outside this setup. Choose another prefix.")
        if pool.get("Domain") and pool["Domain"] != prefix:
            raise ValueError("The existing pool uses a different domain prefix.")
        ensure_pool_project_tag(region, pool)
    else:
        pool = aws(region, "create-user-pool", payload={
            "PoolName": pool_name,
            "UserPoolTier": "ESSENTIALS",
            "UserPoolTags": pool_tags(prefix),
            "DeletionProtection": "ACTIVE",
            "AutoVerifiedAttributes": ["email"],
            "Schema": [{"Name": "email", "AttributeDataType": "String", "Required": True, "Mutable": True}],
            "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": False},
        })["UserPool"]
        pool_id = pool["Id"]

    pool_args = ("--user-pool-id", pool_id)
    clients = aws(region, "list-user-pool-clients", *pool_args, "--max-results", "60")["UserPoolClients"]
    matches = [client["ClientId"] for client in clients if client["ClientName"] == pool_name]
    if len(matches) > 1:
        raise ValueError(f"Multiple app clients named {pool_name} exist in {pool_id}.")
    if matches:
        client = aws(region, "describe-user-pool-client", *pool_args, "--client-id", matches[0])["UserPoolClient"]
        if (
            client.get("ClientSecret") or not client.get("AllowedOAuthFlowsUserPoolClient")
            or client.get("AllowedOAuthFlows") != ["code"]
            or not {"openid", "email"}.issubset(client.get("AllowedOAuthScopes", []))
            or "COGNITO" not in client.get("SupportedIdentityProviders", [])
        ):
            raise ValueError("The existing app client settings differ from .env. Review its OAuth settings in Cognito.")
        if not all(set(urls).issubset(client.get(key, [])) for key in ("CallbackURLs", "LogoutURLs")):
            updated = editable_client(region, client)
            for key in ("CallbackURLs", "LogoutURLs"):
                updated[key] = list(dict.fromkeys([*client.get(key, []), *urls]))
            aws(region, "update-user-pool-client", payload=updated)
    else:
        client = aws(region, "create-user-pool-client", payload={
            "UserPoolId": pool_id, "ClientName": pool_name, "GenerateSecret": False,
            "SupportedIdentityProviders": ["COGNITO"],
            "AllowedOAuthFlowsUserPoolClient": True, "AllowedOAuthFlows": ["code"],
            "AllowedOAuthScopes": ["openid", "email"],
            "CallbackURLs": urls, "LogoutURLs": urls,
            "PreventUserExistenceErrors": "ENABLED",
        })["UserPoolClient"]

    client_id = client["ClientId"]
    login_version = domain.get("ManagedLoginVersion", 1) if domain else (
        1 if pool.get("UserPoolTier") == "LITE" else 2
    )
    if login_version == 2:
        ensure_managed_login_branding(region, pool_id, client_id)
    if not domain:
        aws(region, "create-user-pool-domain", payload={
            "Domain": prefix, "UserPoolId": pool_id, "ManagedLoginVersion": login_version,
        })

    for _ in range(13):
        current = aws(region, "describe-user-pool-domain", "--domain", prefix).get("DomainDescription") or {}
        if current.get("Status") == "ACTIVE":
            break
        time.sleep(5)
    else:
        raise ValueError("Cognito is still provisioning the domain. Rerun this task in a minute.")

    if login_version == 1:
        style = aws(region, "get-ui-customization", *pool_args, "--client-id", client_id)["UICustomization"]
        if not style.get("CSSVersion"):
            aws(region, "set-ui-customization", *pool_args, "--client-id", client_id,
                "--css", ".background-customizable { background-color: #fff; }")

    values = {
        "COGNITO_REGION": region,
        "COGNITO_DOMAIN_PREFIX": prefix,
        "COGNITO_CALLBACK_URLS": " ".join(urls),
        "COGNITO_USER_POOL_ID": pool_id,
        "COGNITO_APP_CLIENT_ID": client_id,
    }
    save_setup_values(values)
    os.environ.update(values)
    print("Saved Cognito setup values to .env.")
    print(f"COGNITO_USER_POOL_ID={pool_id}")
    print(f"COGNITO_APP_CLIENT_ID={client_id}")
    print(f"PUBLIC_COGNITO_ISSUER=https://cognito-idp.{region}.amazonaws.com/{pool_id}")
    print(f"PUBLIC_COGNITO_CLIENT_ID={client_id}")
    print("Site callback URLs saved for sign-in and sign-out:")
    for url in urls:
        print(f"  {url}")
    print(f"Identity provider redirect URI (Google or Facebook → Cognito): "
          f"https://{prefix}.auth.{region}.amazoncognito.com/oauth2/idpresponse")
    return "Configured"


def pool_tags(prefix):
    return {"volunteer-setup-domain": prefix, **aws_tags.PROJECT_TAGS}


def ensure_pool_project_tag(region, pool):
    """Add project=nerdfest to an existing pool so HOMELAB's nerdfest budget sees it."""
    tags = pool.get("UserPoolTags") or {}
    if tags.get(aws_tags.PROJECT_TAG_KEY) != aws_tags.PROJECT_TAG_VALUE:
        aws(region, "tag-resource", payload={"ResourceArn": pool["Arn"], "Tags": aws_tags.PROJECT_TAGS})
        print(f"Tagged Cognito pool {pool['Id']} {aws_tags.PROJECT_TAG_KEY}={aws_tags.PROJECT_TAG_VALUE}.")


def required_input(label):
    value = input(f"{label}: ").strip()
    if not value:
        raise ValueError(f"{label} is required. Rerun setup to enter it.")
    return value


def yes(prompt):
    return input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}


# GitHub Actions variables in the service repo that describe Nerd Fest's AWS resources.
SERVICE_VARIABLES = {
    "AWS_LAMBDA_FUNCTION_NAME": "Service Lambda function name",
    "SES_IDENTITIES": "Nerd Fest's SES identities in the Cognito region (addresses or domains), separated by spaces",
    "VOLUNTEER_ACCOUNT_CONFIRMATION_FROM": "Address that sends volunteer confirmation emails",
    "VOLUNTEER_EMAIL_ADDRESS": "Organizer address that receives signup notices",
    "IAM_ROLES": "Other Nerd Fest IAM roles to tag, separated by spaces (optional)",
}


def ensure_variables(*names):
    """Return the service repo's GitHub variables, asking for and saving any of `names` that are missing."""
    variables = aws_tags.github_variables()
    repo = aws_tags.SERVICE_REPO
    for name in names:
        if (variables.get(name) or "").strip():
            continue
        value = " ".join(required_input(SERVICE_VARIABLES[name]).split())
        aws_tags.set_github_variable(name, value)
        variables[name] = value
        print(f"Saved {name} as a GitHub Actions variable in {repo}.")
    return variables


def tag_settings():
    """Read the tagging settings from GitHub, asking for and saving any that are missing."""
    if not aws_tags.Settings.load(aws_tags.github_variables()).region:
        return None
    return aws_tags.Settings.load(ensure_variables("AWS_LAMBDA_FUNCTION_NAME", "SES_IDENTITIES"))


def edit_settings():
    """Show the service repo's AWS variables and let each be kept, changed or cleared."""
    variables = aws_tags.github_variables()
    repo = aws_tags.SERVICE_REPO
    print(f"GitHub Actions variables in {repo}. Press Enter to keep a value, or type - to clear it.")
    changed = 0
    for name, label in SERVICE_VARIABLES.items():
        current = (variables.get(name) or "").strip()
        print(f"\n{label}\n  {name}={current or '(not set)'}")
        value = " ".join(input("  New value: ").split())
        if not value or value == current:
            continue
        if value == "-":
            if current:
                aws_tags.delete_github_variable(name)
                print(f"  Cleared {name}.")
                changed += 1
            continue
        aws_tags.set_github_variable(name, value)
        print(f"  Saved {name}.")
        changed += 1
    print(f"\n{changed} variable(s) changed.")
    if changed:
        print("Run mise run aws:setup to create anything new, then mise run aws:tags:check.")


def infra_settings():
    if not aws_tags.Settings.load(aws_tags.github_variables()).region:
        return None
    variables = ensure_variables(
        "AWS_LAMBDA_FUNCTION_NAME", "SES_IDENTITIES", "VOLUNTEER_ACCOUNT_CONFIRMATION_FROM", "VOLUNTEER_EMAIL_ADDRESS",
    )
    settings = aws_tags.Settings.load(variables)
    return aws_infra.Infra(
        region=settings.region, lambda_name=settings.lambda_name, pool_id=settings.pool_id,
        confirmation_from=variables["VOLUNTEER_ACCOUNT_CONFIRMATION_FROM"].strip(),
        organizer_email=variables["VOLUNTEER_EMAIL_ADDRESS"].strip(),
        ses_identities=settings.ses_identities,
    )


def setup_aws_infra():
    """Create Nerd Fest's missing AWS resources: role, log group, Lambda, HTTP API and SES identities."""
    infra = infra_settings()
    if infra is None or not infra.pool_id:
        return "Waiting for the Cognito pool"
    if not aws_ready(infra.region):
        return None
    call = aws_tags.aws_cli
    plan, endpoint = aws_infra.ensure_infra(call, infra, apply=False)
    if plan:
        print("Missing or out of date:")
        for action in plan:
            print(f"  {action}")
        if not yes("Create or update these now?"):
            return "Skipped"
        _, endpoint = aws_infra.ensure_infra(call, infra)
        result = "Created"
    else:
        print("Every Nerd Fest AWS resource exists.")
        result = "Up to date"
    if endpoint:
        site = aws_tags.github_variables(aws_tags.SITE_REPO)
        if site.get("PUBLIC_RSVP_ENDPOINT") != endpoint:
            print(f"The site sends RSVPs to {endpoint}")
            if yes(f"Set PUBLIC_RSVP_ENDPOINT in {aws_tags.SITE_REPO} now?"):
                aws_tags.set_github_variable("PUBLIC_RSVP_ENDPOINT", endpoint, repo=aws_tags.SITE_REPO)
            else:
                result += " (set PUBLIC_RSVP_ENDPOINT in the site repo)"
    if plan and any(action.startswith("Create Lambda") for action in plan):
        result += " (deploy to upload the service code)"
    return result


def setup_aws_tags():
    settings = tag_settings()
    if settings is None:
        return "Waiting for the Cognito pool"
    if not aws_ready(settings.region):
        return None
    resources = aws_tags.discover(aws_tags.aws_cli, settings)
    for resource in aws_tags.apply_tags(aws_tags.aws_cli, settings, resources):
        resource.tags[aws_tags.PROJECT_TAG_KEY] = aws_tags.PROJECT_TAG_VALUE
        print(f"Tagged {resource.kind} {resource.name}")
    ok, lines = aws_tags.check_report(resources)
    for line in lines:
        print(f"  {line}")
    return "All tagged" if ok else "Incomplete (see the list above)"


def setup_ses_configuration_set(offer_deploy=False):
    settings = tag_settings()
    if settings is None:
        return "Waiting for the Cognito pool"
    name = aws_tags.SES_CONFIGURATION_SET
    print(f"SES sending is attributed through a configuration set tagged "
          f"{aws_tags.PROJECT_TAG_KEY}={aws_tags.PROJECT_TAG_VALUE}.")
    print(f"This creates or keeps SES configuration set {name} and allows the Lambda role to send through it.")
    if not yes("Configure it now?"):
        return "Skipped"
    if not aws_ready(settings.region):
        return None
    aws_tags.ensure_ses_configuration_set(aws_tags.aws_cli, settings)
    repo = aws_tags.SERVICE_REPO
    if aws_tags.github_variables().get("SES_CONFIGURATION_SET") == name:
        return "Configured"
    if not yes(f"Set GitHub Actions variable SES_CONFIGURATION_SET={name} in {repo} now?"):
        return f"Configured (set SES_CONFIGURATION_SET={name} in {repo} to use it)"
    aws_tags.set_github_variable("SES_CONFIGURATION_SET", name)
    if offer_deploy:
        deployed = deploy_from_github(None, None, verify_variables=False)
        if deployed != "Skipped":
            return "Configured and deployed"
    return "Configured (deploy the Lambda to send through it)"


def ensure_managed_login_branding(region, pool_id, client_id):
    options = ("--user-pool-id", pool_id, "--client-id", client_id)
    try:
        branding = aws(region, "describe-managed-login-branding-by-client", *options)["ManagedLoginBranding"]
    except ValueError as error:
        if "(ResourceNotFoundException)" not in str(error):
            raise
        branding = aws(
            region, "create-managed-login-branding", *options, "--use-cognito-provided-values",
        )["ManagedLoginBranding"]

    assets = branding.get("Assets", [])
    if any(asset["Category"] == "PAGE_BACKGROUND" for asset in assets):
        return
    skyline = Path(__file__).with_name("assets") / "cognito-skyline.jpg"
    encoded = base64.b64encode(skyline.read_bytes()).decode("ascii")
    settings = branding.get("Settings") or {}
    background = settings.setdefault("components", {}).setdefault("pageBackground", {})
    background.setdefault("image", {})["enabled"] = True
    for mode in ("lightMode", "darkMode"):
        background.setdefault(mode, {})["color"] = "0b0920ff"
    aws(region, "update-managed-login-branding", payload={
        "UserPoolId": pool_id,
        "ManagedLoginBrandingId": branding["ManagedLoginBrandingId"],
        "Settings": settings,
        "Assets": [*assets, *(
            {"Category": "PAGE_BACKGROUND", "ColorMode": mode, "Extension": "JPEG", "Bytes": encoded}
            for mode in ("LIGHT", "DARK")
        )],
        "UseCognitoProvidedValues": False,
    })


SUPABASE_CLI = ["npx", "--yes", "supabase@3.5.0"]


def supabase_cli(*options):
    result = subprocess.run(
        [*SUPABASE_CLI, *options, "--output", "json"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise ValueError(
            "Supabase CLI could not read the project settings. Run mise run supabase:login "
            "and check that your account can access the project and its API keys."
        )
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ValueError("Supabase CLI returned an unexpected response.") from None


def setup_supabase():
    current_url = os.getenv("SUPABASE_URL", "").strip()
    if retain_settings("Supabase", configured_values("Supabase")):
        return "Kept saved project settings"

    projects = wait_for_cli(
        "Supabase", lambda: supabase_cli("projects", "list"), "mise run supabase:login",
    )
    if projects is None:
        return
    refs = {project["id"]: project.get("name", project["id"]) for project in projects}
    for ref, name in refs.items():
        print(f"  {ref}  {name}")
    current_ref = (urlsplit(current_url).hostname or "").removesuffix(".supabase.co")
    default = current_ref if current_ref in refs else next(iter(refs)) if len(refs) == 1 else ""
    suffix = f" [{default}]" if default else ""
    ref = input(f"Supabase project ref or 'new' to create one{suffix}: ").strip() or default
    if ref == "new":
        if not sys.stdin.isatty():
            raise ValueError("Run setup in an interactive terminal to create a Supabase project.")
        print("Follow the Supabase prompts and choose an organization with a Free project slot to stay on the Free plan.", flush=True)
        result = subprocess.run([*SUPABASE_CLI, "projects", "create"], check=False)
        if result.returncode:
            raise ValueError("Supabase project creation did not complete. Rerun setup to check your project list.")
        updated = {
            project["id"]: project.get("name", project["id"])
            for project in supabase_cli("projects", "list")
        }
        added = updated.keys() - refs.keys()
        if len(added) == 1:
            ref = added.pop()
            print(f"Using new Supabase project {updated[ref]} ({ref}).")
        else:
            for candidate, name in updated.items():
                print(f"  {candidate}  {name}")
            ref = input("Supabase project ref: ").strip()
        refs = updated
    if ref not in refs or not re.fullmatch(r"[a-z0-9]+", ref):
        raise ValueError("Choose a project ref from the list.")

    keys = supabase_cli("projects", "api-keys", f"--remote={ref}", "--reveal")
    key = next((
        item["api_key"] for item in keys
        if item.get("name") == "service_role"
        and re.fullmatch(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", item.get("api_key") or "")
    ), None) or next((
        item["api_key"] for item in keys
        if re.fullmatch(r"sb_secret_[A-Za-z0-9_-]+", item.get("api_key") or "")
        and len(item["api_key"]) > 20
    ), None)
    if not key:
        raise ValueError("Supabase returned no usable server key. Check your access to the project's API keys.")
    save_setup_values({"SUPABASE_URL": f"https://{ref}.supabase.co", "SUPABASE_KEY": key})
    print("Saved Supabase URL and server key to .env.")
    return "Configured"


def select_google_project():
    default = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    if not default:
        result = subprocess.run(
            ["gcloud", "config", "get-value", "project"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0 and result.stdout.strip() != "(unset)":
            default = result.stdout.strip()

    hint = f" [{default}]" if default else ""
    project = input(f"Google Cloud project ID to use or create{hint}: ").strip() or default
    if not project:
        print("Skipped Google setup.")
        return None

    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ValueError("Enter a Google Cloud project ID such as my-event-2026.")

    result = subprocess.run(
        ["gcloud", "projects", "list", "--filter", f"projectId={project}", "--format", "value(projectId)"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise ValueError("Couldn’t list Google Cloud projects. Run mise run google:login and retry.")
    exists = project in result.stdout.splitlines()
    if exists:
        prompt = f"Use existing Google Cloud project {project}? [y/N] "
    else:
        prompt = f"Google Cloud project {project} isn’t visible to this account. Create it? [y/N] "
    if input(prompt).strip().lower() not in {"y", "yes"}:
        print("Skipped Google setup. Rerun mise run google:setup to choose a different project.")
        return None
    if not exists:
        result = subprocess.run(
            ["gcloud", "projects", "create", project, "--quiet"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or f"Couldn’t create Google Cloud project {project}.")
    return project


def provider_credentials(provider, domain, project, update=False):
    if provider == "Google":
        keys = ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET")
    else:
        keys = ("FACEBOOK_APP_ID", "FACEBOOK_APP_SECRET", "FACEBOOK_API_VERSION")
    missing = [key for key in keys if not os.getenv(key, "").strip()]
    if not missing:
        if update:
            client_id = setup_value(keys[0], f"{provider} app ID", prompt=True)
            secret = hidden_value(f"{provider} app secret (Enter to keep): ")
            return client_id, secret or os.environ[keys[1]].strip()
        return tuple(os.environ[key].strip() for key in keys[:2])

    if provider == "Google":
        console = "https://console.cloud.google.com/auth/overview?" + urlencode({"project": project})
        print(f"\n1. Open Google Auth Platform for {project}: {console}")
        print("   If Google Auth Platform is not configured yet, click Get started.")
        print("   App Information: enter your event name and select a user support email, then click Next.")
        print("   Audience: select External, then click Next.")
        print("   Contact Information: enter an email for Google’s project notices, then click Next.")
        print("   Finish: review Google’s User Data Policy. If you agree, check the box, click Continue, then Create.")
        print("2. In Data Access, use the basic sign-in scopes: openid, email, and profile.")
        print("3. In OAuth Overview, click Create OAuth client. Choose Web application and enter a name.")
        print(f"   Authorized JavaScript origins: https://{domain}")
        print(f"   Authorized redirect URIs: https://{domain}/oauth2/idpresponse")
        print("   Click Create, then copy the Client ID and Client Secret from Google.")
        if input("Enter the Google credentials now? [y/N] ").strip().lower() in {"y", "yes"}:
            client_id = setup_value(keys[0], "Google Client ID")
            secret = os.getenv(keys[1], "").strip() or hidden_value("Google Client Secret (hidden): ")
            return client_id, secret
        save_setup_values({"GOOGLE_CLOUD_PROJECT": project})
        print("Saved the project choice. Run mise run google:setup and choose Update when you have the credentials.")
    else:
        print(f"Fill in .env: {', '.join(missing)}")
        print("Open Meta for Developers: https://developers.facebook.com/apps/")
        print("Create an app with Facebook Login and register the callback URL above.")
        print("Request public_profile and email, and save the app ID, secret, and Graph API version in .env.")
        print("Rerun mise run facebook:setup, then complete Meta’s public access requirements.")
    return None


def hidden_value(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt).strip()


FACEBOOK_PUBLIC_LOGIN_NOTICE = (
    "Public Facebook Login requires Meta approval. If Meta requires business verification, "
    "you’ll need a registered business or organization and documents Meta accepts. "
    "Leave Facebook disabled if you can’t complete verification."
)


FACEBOOK_PUBLISH_STEPS = (
    "Test Facebook sign-in with a Meta app-role account.",
    "In Meta for Developers, open your app and go to Review → App Review → Verification. "
    "Connect an existing Meta business portfolio, or choose Create a business portfolio "
    "and enter the event’s public name, your name, and a contact email you use for the event. "
    "A Meta portfolio is created online and does not register a business with your city. "
    "If Meta asks to verify the organization, follow the requirements shown for the app.",
    "Complete the remaining requirements under Review and Publish. After publishing, "
    "test Facebook sign-in with an account that has no app role.",
    "Meta app dashboard: https://developers.facebook.com/apps/",
)


def guide_facebook(domain, callback_url, update=False):
    print("\nFacebook Login setup\n\n1. Open My Apps")
    print("Open https://developers.facebook.com/apps/. If you’re already on Meta for Developers, click My Apps.")
    print("If you’re signed out, the page may look broken. Click Login in the top-right corner. "
          "Meta will return you to My Apps after you sign in.")
    input("Press Enter when you’re on My Apps… ")
    existing = input("Do you already have a Meta app with Facebook Login? [y/N] ").strip().lower()
    if existing not in {"y", "yes"}:
        steps = [
            ("My Apps", "Open https://developers.facebook.com/apps/ and click Create App."),
            ("App details", "Enter your event’s app name and a contact email you check, then click Next."),
            ("Use cases", "Select Authenticate and request data from users with Facebook Login, then click Next."),
            ("Business", "Choose your business portfolio, or select I don’t want to connect a business portfolio yet "
             "if Meta offers it and you plan to connect one later."),
            ("Requirements", "Review the Business verification and App Review requirements shown for publishing, "
             "then click Next."),
            ("Overview", "Check the app details and Facebook Login use case, review Meta’s terms, "
             "then click Create app. If Meta asks you to re-enter your password, do so in the browser."),
        ]
    else:
        steps = [("My Apps", "Open https://developers.facebook.com/apps/ and select your existing app.")]
    steps.append(
        ("App dashboard → App settings → Basic",
         "From My Apps, open your app’s dashboard: https://developers.facebook.com/apps/\n"
         "In the app’s main sidebar, open App settings (gear icon) → Basic. "
         "You’ll see the App ID, App secret, and App Domains on that page.\n"
         f"App Domains — add this hostname:\n{domain}\n"
         f"Website platform → Site URL — enter this URL:\nhttps://{domain}/login\n"
         "If Website is missing, use Add platform at the bottom of Basic and select Website. "
         "Save changes. Copy the App ID and click Show next to App secret to copy the secret. "
         "The submission banner lists fields to complete before App Review, including the app icon, "
         "privacy policy URL, data deletion instructions, and category.")
    )
    for number, (screen, instructions) in enumerate(steps, 2):
        print(f"\n{number}. {screen}\n{instructions}")
        if number <= len(steps):
            input("Press Enter when ready to continue… ")

    app_id = setup_value("FACEBOOK_APP_ID", "Meta App ID", prompt=update)
    secret = os.getenv("FACEBOOK_APP_SECRET", "").strip()
    if update or not secret:
        hint = " (Enter to keep)" if secret else " (hidden)"
        secret = hidden_value(f"Meta App secret{hint}: ") or secret
    if not secret:
        raise ValueError("The Meta App Secret is required.")
    settings_steps = [
        ("Open Dashboard (Home icon)",
         "Click the Home icon in the app sidebar. Under App customization and requirements, "
         "open Customize for Facebook Login."),
        ("Permissions and features", "Confirm public_profile is Ready for testing. Click Add next to email "
         "if needed, then check that both permissions are Ready for testing."),
        ("Facebook Login → Settings",
         "Add this URL to Valid OAuth Redirect URIs:\n"
         f"{callback_url}\n"
         "Confirm Client OAuth login, Web OAuth login, Enforce HTTPS, and Use Strict Mode for redirect URIs "
         "all show Yes. If they already do, go straight to Save Changes."),
        ("Webhooks", "Skip. The redirect is already set."),
    ]
    for number, (screen, instructions) in enumerate(settings_steps, len(steps) + 2):
        print(f"\n{number}. {screen}\n{instructions}")
        input("Press Enter when ready to continue… ")

    print(f"\n{len(steps) + len(settings_steps) + 2}. Find the Graph API version")
    print("In the AWS Cognito console, open your user pool → Social and external providers → Add an identity provider → Facebook.")
    print("Enter the highest version offered in Cognito’s Facebook graph API version dropdown.")
    version = setup_value("FACEBOOK_API_VERSION", "Graph API version (vX.Y)", prompt=update)
    return app_id, secret, version


def general_login():
    failed = False
    for label, task in (
        ("AWS", "aws:login"),
        ("Google Cloud", "google:login"),
        ("Supabase", "supabase:login"),
    ):
        if input(f"Sign in to {label}? [y/N] ").strip().lower() not in {"y", "yes"}:
            continue
        result = subprocess.run(["mise", "run", task], check=False)
        if result.returncode:
            print(f"{label} sign-in did not complete. To retry, run mise run {task}.")
            failed = True
    return 1 if failed else 0


def print_section(label):
    print(f"[{label}] ".ljust(51, "-"))


def apply_pending_migrations():
    host = urlsplit(os.getenv("SUPABASE_URL", "").strip()).hostname or ""
    project = re.fullmatch(r"([a-z0-9]+)\.supabase\.co", host)
    if project is None:
        print("Set SUPABASE_URL to the hosted project URL or run mise run supabase:setup.")
        return "Waiting for Supabase project"
    ref = project.group(1)
    choice = input(f"Run Supabase migrations for {ref} now or show the guide? [r/G] ").strip().lower()
    if choice in {"", "g", "guide"}:
        return "Guide selected (SQL not run)"
    if choice not in {"r", "run"}:
        raise ValueError("Enter r to run migrations or g for the guide.")

    guide = Path("README.db.md").read_text(encoding="utf-8")
    migration_section = guide.partition("## Apply migrations\n")[2].split("\n## ", 1)[0]
    files = re.findall(r"^\| \[[^\]]+\]\((sql/[a-z0-9_]+\.sql)\) \|", migration_section, re.MULTILINE)
    if not files or any(not Path(filename).is_file() for filename in files):
        raise ValueError("Check the SQL file links under Apply migrations in README.db.md.")

    print("Applying Supabase migrations…", flush=True)
    for filename in files:
        try:
            subprocess.run(
                [
                    *SUPABASE_CLI, "db", "query", f"--remote={ref}",
                    "--file", filename, "--yes",
                ],
                check=True, capture_output=True, text=True,
            )
        except subprocess.CalledProcessError as error:
            for output in (error.stdout, error.stderr):
                if output:
                    print(output.rstrip(), file=sys.stderr)
            raise ValueError(f"Could not apply {filename}.") from None
        except OSError as error:
            raise ValueError(f"Could not start the Supabase CLI for {filename}: {error}") from None
    return "Ran SQL successfully (schema changes not measured)"


DEPLOY_WORKFLOWS = {
    "marcstreeter/nerdfestexposanantonio-service": "deploy.yml",
    "marcstreeter/nerdfestexposanantonio": "merge.yml",
}


def deployment_variables(pool_id, client_id):
    region = pool_id.split("_", 1)[0]
    return {
        "PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{region}.amazonaws.com/{pool_id}",
        "PUBLIC_COGNITO_CLIENT_ID": client_id,
    }


def set_github_actions_variables(pool_id, client_id):
    if not pool_id or not client_id:
        return "Waiting for Cognito settings"

    variables = deployment_variables(pool_id, client_id)
    for key, value in variables.items():
        print(f"  {key}={value}")
    if input("Set these GitHub Actions variables in both Nerd Fest repos now? [y/N] ").strip().lower() not in {"y", "yes"}:
        return "Skipped"

    for repo in DEPLOY_WORKFLOWS:
        for key, value in variables.items():
            try:
                subprocess.run(
                    ["gh", "variable", "set", key, "--repo", repo, "--body", value],
                    check=True,
                )
            except (OSError, subprocess.CalledProcessError):
                raise ValueError(f"Could not set {key} in {repo}. Check GitHub CLI access and rerun setup.") from None
    return "Set in both repos"


def delete_cognito_pool(pool):
    """Delete a Cognito pool, turning off deletion protection and removing its domain first."""
    pool_id = pool["Id"]
    region = pool_id.split("_", 1)[0]
    pool_args = ("--user-pool-id", pool_id)
    if pool.get("DeletionProtection") == "ACTIVE":
        allowed = aws(region, "update-user-pool", "--generate-cli-skeleton", "input")
        settings = {key: value for key, value in pool.items() if key in allowed}
        if pool.get("UserPoolTier") == "LITE":
            # DescribeUserPool can return defaults that Lite rejects when submitted explicitly.
            policies = dict(settings.get("Policies", {}))
            if policies.get("SignInPolicy") == {"AllowedFirstAuthFactors": ["PASSWORD"]}:
                policies.pop("SignInPolicy")
                settings["Policies"] = policies
            for key, default in (
                ("KeyConfiguration", {"KeyType": "AWS_OWNED_KEY"}),
                ("IssuerConfiguration", {"Type": "ORIGINAL"}),
            ):
                if settings.get(key) == default:
                    settings.pop(key)
        aws(region, "update-user-pool", payload={
            **settings, "UserPoolId": pool_id, "DeletionProtection": "INACTIVE",
        })
    if pool.get("Domain"):
        aws(region, "delete-user-pool-domain", *pool_args, "--domain", pool["Domain"])
    aws(region, "delete-user-pool", *pool_args)


def general_teardown():
    host = urlsplit(os.getenv("SUPABASE_URL", "").strip()).hostname or ""
    project = re.fullmatch(r"([a-z0-9]+)\.supabase\.co", host)
    pool_id = os.getenv("COGNITO_USER_POOL_ID", "").strip()
    prefix = os.getenv("COGNITO_DOMAIN_PREFIX", "").strip()
    client_id = os.getenv("COGNITO_APP_CLIENT_ID", "").strip()
    if not project:
        raise ValueError("Set SUPABASE_URL to the hosted project URL in .env.")
    if (pool_id or client_id) and not (
        re.fullmatch(r"[a-z0-9-]+_[A-Za-z0-9]+", pool_id) and prefix and client_id
    ):
        raise ValueError("Set the Cognito pool ID, domain prefix, and app client ID in .env.")

    ref = project.group(1)
    database_args = [*SUPABASE_CLI, "db", "query", f"--remote={ref}"]
    database_state = subprocess.run(
        [*database_args, "--read-only", "--output-format", "json",
         "select to_regclass('public.rsvp') is not null as live_rsvp"],
        capture_output=True, text=True, check=True,
    )
    response = json.loads(database_state.stdout)
    rows = response.get("rows") if isinstance(response, dict) else response
    if (
        not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
        or not isinstance(rows[0].get("live_rsvp"), bool)
    ):
        raise ValueError("Supabase returned an unexpected result while checking for public.rsvp. Teardown stopped.")
    archive_database = rows[0]["live_rsvp"]
    tagging = aws_tags.Settings.load(aws_tags.github_variables())
    tagging.region = tagging.region or (pool_id.split("_", 1)[0] if pool_id else "")
    ses_set = tagging.region and aws_tags.find_configuration_set(aws_tags.aws_cli, tagging.region)

    pool = None
    matching_variables = []
    if pool_id:
        region = pool_id.split("_", 1)[0]
        pool_args = ("--user-pool-id", pool_id)
        try:
            pool = aws(region, "describe-user-pool", *pool_args)["UserPool"]
        except ValueError as error:
            if "(ResourceNotFoundException)" not in str(error):
                raise
            pool = None
        if pool and (
            pool["Name"] != f"{prefix}-volunteers"
            or pool.get("UserPoolTags", {}).get("volunteer-setup-domain") != prefix
            or pool.get("Domain") not in (None, prefix)
            or pool.get("CustomDomain")
        ):
            raise ValueError("The Cognito pool does not match the volunteer setup. Check the IDs in .env.")

    # Look for the SES variable even after the set is gone, so a retried teardown removes it.
    variables = {"SES_CONFIGURATION_SET": aws_tags.SES_CONFIGURATION_SET}
    if pool_id:
        variables.update({
            "PUBLIC_COGNITO_ISSUER": f"https://cognito-idp.{region}.amazonaws.com/{pool_id}",
            "PUBLIC_COGNITO_CLIENT_ID": client_id,
        })
    if variables:
        for repo in ("nerdfestexposanantonio-service", "nerdfestexposanantonio"):
            target = f"marcstreeter/{repo}"
            result = subprocess.run(
                ["gh", "variable", "list", "--repo", target, "--json", "name,value"],
                capture_output=True, text=True, check=True,
            )
            matching_variables.extend(
                (target, item["name"]) for item in json.loads(result.stdout)
                if variables.get(item["name"]) == item["value"]
            )

    if not archive_database and not pool_id and not ses_set and not matching_variables:
        print("No live RSVP tables, configured Cognito pool, SES configuration set or GitHub variables to tear down.")
        return

    print("\nWARNING: This teardown is destructive.")
    if pool:
        print("Confirming permanently deletes Cognito user accounts and interrupts live volunteer sign-in.")
    if archive_database:
        print("The Supabase data is preserved in a read-only archive. The live public schema is replaced.")
    print("No changes have been made yet. Press Enter without typing the ref to cancel.\n")
    if archive_database:
        print(f"Supabase {ref}: archive the entire public schema as public_archived_<UTC timestamp> and freeze archived tables.")
    if pool:
        print(f"Cognito {pool_id}: delete the volunteer pool, including all accounts, clients and sign-in providers.")
    elif not pool_id:
        print("Cognito: no pool or app client IDs configured in .env.")
    if ses_set:
        print(f"SES {aws_tags.SES_CONFIGURATION_SET}: delete the configuration set and the Lambda role's "
              f"{aws_tags.SES_POLICY_NAME} policy. Lambda email fails until setup recreates them.")
    for repo, name in matching_variables:
        print(f"GitHub {repo}: delete {name}.")
    if input(f"Type the Supabase project ref ({ref}) to confirm teardown: ").strip() != ref:
        print("Teardown cancelled.")
        return

    if archive_database:
        subprocess.run([*database_args, "--file", "sql/archive_public.sql", "--yes"], check=True)
    if pool:
        delete_cognito_pool(pool)
    if ses_set:
        for removed in aws_tags.remove_ses_configuration_set(aws_tags.aws_cli, tagging):
            print(f"Deleted {removed}.")
    for repo, name in matching_variables:
        subprocess.run(["gh", "variable", "delete", name, "--repo", repo], check=True)
    save_setup_values({"COGNITO_USER_POOL_ID": "", "COGNITO_APP_CLIENT_ID": ""})
    print("Teardown complete. Run mise run general:setup to provision the next event.")


# What general:nuke removes from GitHub besides AWS and Supabase. The CI's AWS keys stay.
NUKE_VARIABLES = {
    aws_tags.SERVICE_REPO: [*SERVICE_VARIABLES, "SES_CONFIGURATION_SET", "PUBLIC_COGNITO_ISSUER",
                            "PUBLIC_COGNITO_CLIENT_ID"],
    aws_tags.SITE_REPO: ["PUBLIC_COGNITO_ISSUER", "PUBLIC_COGNITO_CLIENT_ID", "PUBLIC_RSVP_ENDPOINT"],
}
NUKE_SECRETS = {aws_tags.SERVICE_REPO: ["SUPABASE_URL", "SUPABASE_KEY"]}
NUKE_ENV_KEYS = ("SUPABASE_URL", "SUPABASE_KEY", "COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID")
NUKE_PHRASE = "nuke nerdfest"


def github_names(kind, repo):
    result = subprocess.run(["gh", kind, "list", "--repo", repo, "--json", "name"],
                            capture_output=True, text=True, check=True)
    return {item["name"] for item in json.loads(result.stdout or "[]")}


def general_nuke():
    """Delete every Nerd Fest resource: AWS resources tagged project=nerdfest, the Supabase project,
    and the GitHub variables and secrets that point at them. Setup can rebuild it all afterwards."""
    call = aws_tags.aws_cli
    settings = aws_tags.Settings.load(aws_tags.github_variables())
    if not settings.region:
        raise ValueError("No region found. Set COGNITO_REGION in .env or PUBLIC_COGNITO_ISSUER in GitHub.")
    if not settings.lambda_name:
        # The Lambda leads to its role, log group and API.
        settings.lambda_name = required_input("Service Lambda function name")
    if not aws_ready(settings.region):
        return
    print("Looking for Nerd Fest resources (read-only)…", flush=True)
    resources = aws_tags.discover(call, settings)
    delete, skip = aws_infra.nuke_targets(resources)
    pool = next((r for r in resources if r.kind == "Cognito user pool" and r.exists), None)
    if pool and not pool.tagged:
        skip.append(pool)
        pool = None
    elsewhere = aws_infra.tagged_elsewhere(call, {r.arn for r in resources if r.arn})

    host = urlsplit(os.getenv("SUPABASE_URL", "").strip()).hostname or ""
    project = re.fullmatch(r"([a-z0-9]+)\.supabase\.co", host)
    ref = project.group(1) if project else ""
    github = []
    for kind, names_by_repo in (("variable", NUKE_VARIABLES), ("secret", NUKE_SECRETS)):
        for repo, names in names_by_repo.items():
            present = github_names(kind, repo)
            github += [(kind, repo, name) for name in names if name in present]

    print("\nWARNING: general:nuke deletes Nerd Fest for good. Setup can rebuild the resources, not the data.")
    print("Nothing has been changed yet.\n")
    if pool:
        print(f"  Cognito user pool {pool.name}, with every volunteer account")
    for resource in delete:
        print(f"  {resource.kind} {resource.name}")
    if ref:
        print(f"  Supabase project {ref}, with every signup and profile")
    for kind, repo, name in github:
        print(f"  GitHub {kind} {name} in {repo}")
    print(f"  .env values {', '.join(NUKE_ENV_KEYS)}")
    if skip:
        print("\nKept because they aren't tagged project=nerdfest (run mise run aws:tags:apply to include them):")
        for resource in skip:
            print(f"  {resource.kind} {resource.name}")
    if elsewhere:
        print("\nAlso tagged project=nerdfest, but nuke doesn't know how to delete these. Remove them by hand:")
        for arn in elsewhere:
            print(f"  {arn}")
    print("\nThe CI's AWS keys, the Google OAuth client and the Meta app are kept.")
    if input(f"\nType '{NUKE_PHRASE}' to delete everything listed above: ").strip() != NUKE_PHRASE:
        print("Nuke cancelled.")
        return

    if pool:
        delete_cognito_pool(aws(pool.arn.split(":")[3], "describe-user-pool",
                                "--user-pool-id", pool.arn.rsplit("/", 1)[1])["UserPool"])
        print(f"Deleted Cognito user pool {pool.name}")
    for resource in delete:
        print(aws_infra.delete_resource(call, resource, settings.region))
    if ref:
        subprocess.run([*SUPABASE_CLI, "projects", "delete", ref, "--yes"], check=True)
        print(f"Deleted Supabase project {ref}")
    # GitHub and .env go last: a nuke that stops early can be rerun and still find what's left.
    for kind, repo, name in github:
        subprocess.run(["gh", kind, "delete", name, "--repo", repo], stdout=subprocess.DEVNULL, check=True)
        print(f"Deleted GitHub {kind} {name} in {repo}")
    save_setup_values(dict.fromkeys(NUKE_ENV_KEYS, ""))
    print("\nNuke complete. Run mise run general:setup to rebuild, then mise run deploy.")


def deploy_from_github(pool_id, client_id, *, verify_variables):
    if input("Deploy main to production now (Lambda first, then the site)? [y/N] ").strip().lower() not in {"y", "yes"}:
        return "Skipped"

    if verify_variables:
        expected = deployment_variables(pool_id, client_id)
        for repo in DEPLOY_WORKFLOWS:
            response = subprocess.run(
                ["gh", "variable", "list", "--repo", repo, "--json", "name,value"],
                capture_output=True, text=True, check=True,
            )
            current = {item["name"]: item["value"] for item in json.loads(response.stdout)}
            mismatches = [name for name, value in expected.items() if current.get(name) != value]
            if mismatches:
                raise ValueError(
                    f"{repo} has missing or different GitHub Actions variables: {', '.join(mismatches)}. "
                    "Rerun general:setup and choose to set the variables before deploying."
                )

    for repo, workflow in DEPLOY_WORKFLOWS.items():
        dispatch = subprocess.run(
            ["gh", "workflow", "run", workflow, "--repo", repo, "--ref", "main"],
            capture_output=True, text=True, check=False,
        )
        output = (dispatch.stdout + "\n" + dispatch.stderr).strip()
        if dispatch.returncode:
            if "does not have 'workflow_dispatch' trigger" in output:
                raise ValueError(
                    f"{repo}/.github/workflows/{workflow} on GitHub's main branch "
                    "does not allow manual deployment. Merge the workflow_dispatch change "
                    "into main before retrying. Local workflow edits are invisible to GitHub Actions."
                )
            raise ValueError(f"Could not dispatch {repo}/{workflow} on main. {output}")
        run = re.search(rf"https://github\.com/{re.escape(repo)}/actions/runs/(\d+)", output)
        if not run:
            raise ValueError(f"GitHub accepted {repo}/{workflow} but returned no run URL. Check Actions for the run.")
        print(f"Watching {run.group(0)}", flush=True)
        subprocess.run(
            ["gh", "run", "watch", run.group(1), "--repo", repo, "--exit-status", "--compact"],
            check=True,
        )
    return "Lambda and site deployed"


def general_setup():
    results = dict.fromkeys(
        ("Supabase", "Cognito", "Google", "Facebook", "AWS infrastructure", "SES configuration set", "AWS tags",
         "SQL migrations", "GitHub Actions variables", "Deployment"),
        "Not run",
    )

    try:
        print_section("Supabase")
        if configured_values("Supabase") or input(
            "Configure Supabase for volunteer storage? [y/N] "
        ).strip().lower() in {"y", "yes"}:
            results["Supabase"] = "Incomplete"
            results["Supabase"] = setup_supabase() or "Skipped"
        else:
            results["Supabase"] = "Skipped"

        print()
        print_section("Cognito")
        results["Cognito"] = "Incomplete"
        results["Cognito"] = bootstrap_cognito() or "Skipped"
        for provider, options in (("Google", []), ("Facebook", ["--facebook-guide"])):
            print()
            print_section(provider)
            if provider == "Facebook":
                print(FACEBOOK_PUBLIC_LOGIN_NOTICE)
            if (provider != "Facebook" and configured_values(provider)) or input(
                f"Set up {provider} sign-in too? [y/N] "
            ).strip().lower() in {"y", "yes"}:
                results[provider] = "Incomplete"
                result = main(["--provider", provider, "--from-env", *options], in_general_setup=True)
                results[provider] = {
                    None: "Skipped", 0: "Enabled in Cognito", 1: "Waiting for provider credentials",
                }[result]
            else:
                results[provider] = "Skipped"

        print()
        print_section("AWS infrastructure")
        results["AWS infrastructure"] = "Incomplete"
        results["AWS infrastructure"] = setup_aws_infra() or "Skipped"

        print()
        print_section("SES configuration set")
        results["SES configuration set"] = "Incomplete"
        results["SES configuration set"] = setup_ses_configuration_set() or "Skipped"

        print()
        print_section("AWS tags")
        results["AWS tags"] = "Incomplete"
        results["AWS tags"] = setup_aws_tags() or "Skipped"

        print()
        print_section("SQL migrations")
        results["SQL migrations"] = "Incomplete"
        results["SQL migrations"] = apply_pending_migrations()

        print()
        print_section("GitHub Actions variables")
        cognito = configured_values("Cognito")
        results["GitHub Actions variables"] = "Incomplete"
        results["GitHub Actions variables"] = set_github_actions_variables(
            cognito.get("COGNITO_USER_POOL_ID"), cognito.get("COGNITO_APP_CLIENT_ID"),
        )
        if cognito.get("COGNITO_USER_POOL_ID") and cognito.get("COGNITO_APP_CLIENT_ID"):
            print()
            print_section("Deployment")
            results["Deployment"] = "Incomplete"
            verify_variables = results["GitHub Actions variables"] == "Skipped"
            results["Deployment"] = deploy_from_github(
                cognito["COGNITO_USER_POOL_ID"], cognito["COGNITO_APP_CLIENT_ID"],
                verify_variables=verify_variables,
            )
            if verify_variables and results["Deployment"] == "Lambda and site deployed":
                results["GitHub Actions variables"] = "Verified in both repos"
    finally:
        skipped_providers = [
            provider for provider in ("Google", "Facebook") if results[provider] == "Skipped"
        ]
        cognito = configured_values("Cognito")
        pool_id = cognito.get("COGNITO_USER_POOL_ID")
        client_id = cognito.get("COGNITO_APP_CLIENT_ID")
        if skipped_providers and pool_id and client_id:
            try:
                client = aws(
                    pool_id.split("_", 1)[0], "describe-user-pool-client",
                    "--user-pool-id", pool_id, "--client-id", client_id,
                )["UserPoolClient"]
            except (OSError, ValueError):
                for provider in skipped_providers:
                    results[provider] = "Skipped (could not verify Cognito status)"
            else:
                enabled = client.get("SupportedIdentityProviders", [])
                for provider in skipped_providers:
                    if provider in enabled:
                        results[provider] = "Already enabled in Cognito (setup skipped)"

        print("\nSetup summary")
        for service, result in results.items():
            print(f"  {service}: {result}")

        next_steps = []
        if not {"COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID"} <= cognito.keys():
            next_steps.append("Cognito setup is incomplete. Resolve the issue above and rerun mise run general:setup.")
        if results["AWS infrastructure"] not in {"Up to date", "Created"}:
            next_steps.append("Create the missing AWS resources: mise run aws:setup.")
        if results["AWS tags"] != "All tagged":
            next_steps.append("Tag the remaining AWS resources: mise run aws:tags:apply, then mise run aws:tags:check.")
        if results["Google"] == "Waiting for provider credentials":
            next_steps.append("Create the Google OAuth client, then run mise run google:setup and choose Update.")
        migrations_step = (
            "Apply remaining Supabase migrations in the order listed in README.db.md.\n"
            "   Dashboard: Open SQL Editor at https://supabase.com/dashboard/projects\n"
            "   CLI: Run mise run general:setup and choose Run at the migration prompt."
        )
        actions_step = (
            "Set PUBLIC_COGNITO_ISSUER and PUBLIC_COGNITO_CLIENT_ID in GitHub Actions for both repos.\n"
            "   Dashboard (service): https://github.com/marcstreeter/nerdfestexposanantonio-service/settings/variables/actions\n"
            "   Dashboard (site): https://github.com/marcstreeter/nerdfestexposanantonio/settings/variables/actions"
        )
        if pool_id and client_id:
            issuer = f"https://cognito-idp.{pool_id.split('_', 1)[0]}.amazonaws.com/{pool_id}"
            actions_step += (
                "\n   CLI: Run with GitHub CLI authenticated.\n"
                "     for repo in nerdfestexposanantonio-service nerdfestexposanantonio; do\n"
                '       gh variable set PUBLIC_COGNITO_ISSUER --repo "marcstreeter/$repo" '
                f'--body {quote(issuer)} &&\n'
                '       gh variable set PUBLIC_COGNITO_CLIENT_ID --repo "marcstreeter/$repo" '
                f'--body {quote(client_id)} || break\n'
                "     done"
            )
        if results["SQL migrations"] != "Ran SQL successfully (schema changes not measured)":
            next_steps.append(migrations_step)
        if results["GitHub Actions variables"] not in {"Set in both repos", "Verified in both repos", "Skipped"}:
            next_steps.append(actions_step)
        if results["Deployment"] in {"Skipped", "Not run"}:
            next_steps.append("Deploy the service Lambda, then deploy the site. See README.md#volunteer-accounts.")
        if results["Deployment"] != "Incomplete":
            next_steps.append(
                "Submit a test signup and verify the complete signup appears in read-only mode after signing out and back in."
            )
        if results["Facebook"].startswith(("Enabled in Cognito", "Already enabled in Cognito")):
            next_steps.extend(FACEBOOK_PUBLISH_STEPS)

        if next_steps:
            print("\nNext steps")
            for number, step in enumerate(next_steps, 1):
                print(f"  {number}. " + step.replace("\n", "\n  "))



def grant_cognito_group(pool_id):
    if not re.fullmatch(r"[a-z0-9-]+_[A-Za-z0-9]+", pool_id):
        raise ValueError("Set COGNITO_USER_POOL_ID in .env to the volunteer user pool ID.")

    print("1. Admin")
    print("2. Volunteer")
    choice = input("Choose a group [1/2] (Enter to cancel): ").strip()
    if not choice:
        return
    groups_by_choice = {
        "1": ("admin", "Review Nerd Fest volunteer signups"),
        "2": ("volunteer", "Identify Nerd Fest volunteers"),
    }
    if choice not in groups_by_choice:
        raise ValueError("Choose 1 for Admin or 2 for Volunteer.")
    group, description = groups_by_choice[choice]
    region = pool_id.split("_", 1)[0]
    pool_args = ("--user-pool-id", pool_id)
    users = aws(region, "list-users", *pool_args)["Users"]
    eligible = []
    for user in users:
        attributes = {item["Name"]: item["Value"] for item in user["Attributes"]}
        email = attributes.get("email")
        if user["Enabled"] and email and attributes.get("email_verified") == "true":
            eligible.append((email, user["Username"]))

    if not eligible:
        print("No enabled Cognito accounts with verified emails are available.")
        return

    eligible.sort(key=lambda account: (account[0].casefold(), account[1]))
    print(f"Available accounts in {pool_id}:")
    for index, (email, username) in enumerate(eligible, start=1):
        print(f"{index}. {email} ({username})")

    selection = input(f"Select accounts for {group} by number (Enter to cancel): ")
    numbers = selection.replace(",", " ").split()
    if not numbers:
        return
    if any(not re.fullmatch(r"[0-9]+", number) or
           len(number) > len(str(len(eligible))) or
           not 1 <= int(number) <= len(eligible) for number in numbers):
        raise ValueError(f"Choose account numbers from 1 to {len(eligible)}.")

    accounts = [eligible[number - 1] for number in dict.fromkeys(map(int, numbers))]
    for email, username in accounts:
        account = aws(region, "admin-get-user", *pool_args, "--username", username)
        attributes = {item["Name"]: item["Value"] for item in account["UserAttributes"]}
        if not account["Enabled"] or attributes.get("email") != email or attributes.get("email_verified") != "true":
            raise ValueError(f"{email} is no longer eligible. Run the task again to refresh the account list.")

    groups = aws(region, "list-groups", *pool_args)["Groups"]
    if not any(item["GroupName"] == group for item in groups):
        aws(region, "create-group", *pool_args, "--group-name", group,
            "--description", description)
    for email, username in accounts:
        aws(region, "admin-add-user-to-group", *pool_args, "--group-name", group, "--username", username)
        print(f"Added {email} to the {group} group.")
    print("Sign out of the site and sign back in to refresh group membership.")


def main(argv=None, *, in_general_setup=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool-id")
    parser.add_argument("--app-client-id")
    parser.add_argument("--from-env", action="store_true", help="Read setup values from the environment.")
    setup = parser.add_mutually_exclusive_group()
    setup.add_argument("--bootstrap", action="store_true", help="Create the Cognito resources from .env.")
    setup.add_argument("--supabase", action="store_true", help="Configure the Supabase project in .env.")
    setup.add_argument("--login", action="store_true", help="Offer sign-in for each cloud CLI.")
    setup.add_argument("--general", action="store_true", help="Configure the event’s cloud services and print deployment next steps.")
    setup.add_argument("--teardown", action="store_true", help="Archive Supabase and remove volunteer sign-in resources.")
    setup.add_argument("--grant-group", action="store_true", help="Prompt for a Cognito group and account selection.")
    setup.add_argument("--aws", action="store_true", help="Create Nerd Fest's missing AWS resources.")
    setup.add_argument("--ses", action="store_true", help="Set up the tagged SES configuration set and offer a deploy.")
    setup.add_argument("--settings", action="store_true", help="View and edit the AWS settings stored in GitHub.")
    setup.add_argument("--deploy", action="store_true", help="Deploy the Lambda, then the site, from main.")
    setup.add_argument("--nuke", action="store_true", help="Delete every Nerd Fest resource, including Supabase.")
    parser.add_argument("--provider", choices=["Google", "Facebook"])
    parser.add_argument("--facebook-api-version", metavar="vX.Y")
    parser.add_argument("--facebook-guide", action="store_true", help="Walk through the Meta dashboard.")
    args = parser.parse_args(argv)
    if args.grant_group:
        pool_id = args.pool_id or os.getenv("COGNITO_USER_POOL_ID", "").strip()
        return grant_cognito_group(pool_id)
    if args.teardown:
        return general_teardown()
    if args.nuke:
        return general_nuke()
    if args.settings:
        return edit_settings()
    if args.aws:
        print(f"AWS infrastructure: {setup_aws_infra() or 'Skipped'}")
        return
    if args.ses:
        print(f"SES configuration set: {setup_ses_configuration_set(offer_deploy=True) or 'Skipped'}")
        return
    if args.deploy:
        cognito = configured_values("Cognito")
        pool_id, client_id = cognito.get("COGNITO_USER_POOL_ID"), cognito.get("COGNITO_APP_CLIENT_ID")
        print(deploy_from_github(pool_id, client_id, verify_variables=bool(pool_id and client_id)))
        return
    if args.login:
        return general_login()
    if args.facebook_guide and (args.provider != "Facebook" or not args.from_env):
        parser.error("--facebook-guide requires --provider Facebook --from-env.")

    if (args.bootstrap or args.supabase or args.general or args.from_env) and not Path(".env").is_file():
        if not (args.bootstrap or args.supabase or args.general) or input("Copy .env.EXAMPLE to .env? [Y/n] ").strip().lower() not in {"", "y", "yes"}:
            raise ValueError("Run cp .env.EXAMPLE .env, edit .env for your event, and rerun this task.")
        with os.fdopen(os.open(".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as env_file:
            env_file.write(Path(".env.EXAMPLE").read_bytes())
    if args.general:
        general_setup()
        return
    if args.supabase:
        setup_supabase()
        return
    if args.bootstrap:
        bootstrap_cognito()
        return

    project = ""
    provider_values = configured_values(args.provider) if args.from_env and args.provider else {}
    if args.provider == "Facebook" and not in_general_setup:
        print_section("Facebook")
        print(FACEBOOK_PUBLIC_LOGIN_NOTICE)
    if args.provider != "Google" and provider_values and retain_settings(args.provider, provider_values):
        return

    version_only = False
    if args.facebook_guide and {"FACEBOOK_APP_ID", "FACEBOOK_APP_SECRET"} <= provider_values.keys():
        print("\n1. Update the Graph API version in AWS Cognito")
        print("2. Set up or change the Meta app and its credentials")
        choice = input("Choose what to update [1/2] (default 1): ").strip()
        if choice not in {"", "1", "2"}:
            raise ValueError("Enter 1 for the Graph API version or 2 for the full walkthrough.")
        version_only = choice != "2"
    if args.from_env:
        args.pool_id = args.pool_id or os.getenv("COGNITO_USER_POOL_ID", "").strip()
        args.app_client_id = args.app_client_id or os.getenv("COGNITO_APP_CLIENT_ID", "").strip()
        args.facebook_api_version = os.getenv("FACEBOOK_API_VERSION", "").strip()
        if not args.pool_id or not args.app_client_id:
            raise ValueError(
                "Create .env from .env.EXAMPLE if needed, then set COGNITO_USER_POOL_ID "
                "and COGNITO_APP_CLIENT_ID from your Cognito pool and public app client, or run mise run cognito:setup."
            )
    elif not args.pool_id or not args.app_client_id:
        parser.error("--pool-id and --app-client-id are required.")
    if not re.fullmatch(r"[a-z0-9-]+_[A-Za-z0-9]+", args.pool_id):
        parser.error("Use a Cognito user pool ID such as us-west-2_Example.")

    region = args.pool_id.split("_", 1)[0]
    if not aws_ready(region):
        return

    pool_args = ("--user-pool-id", args.pool_id)
    pool = aws(region, "describe-user-pool", *pool_args)["UserPool"]
    client = aws(
        region, "describe-user-pool-client", *pool_args, "--client-id", args.app_client_id,
    )["UserPoolClient"]
    reconnect_google = False
    if args.from_env and args.provider == "Google":
        saved_credentials = {"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"} <= provider_values.keys()
        if saved_credentials and "Google" not in client.get("SupportedIdentityProviders", []):
            if input("Reconnect Google sign-in using the saved OAuth credentials? [Y/n] ").strip().lower() not in {"", "y", "yes"}:
                return
            reconnect_google = True
        else:
            if saved_credentials and retain_settings("Google", provider_values):
                return
            if not wait_for_cli(
                "Google Cloud", lambda: check_cli("gcloud", "auth", "print-access-token", "--quiet"),
                "mise run google:login",
            ):
                return
            project = select_google_project()
            if project is None:
                return

    domain = pool.get("CustomDomain")
    if not domain and pool.get("Domain"):
        domain = f"{pool['Domain']}.auth.{region}.amazoncognito.com"
    if not domain:
        raise ValueError("Configure a hosted domain on the user pool first.")
    if client.get("ClientSecret") or not client.get("AllowedOAuthFlowsUserPoolClient"):
        raise ValueError("Use a public Cognito app client with OAuth enabled.")
    if "code" not in client.get("AllowedOAuthFlows", []) or not {"openid", "email"}.issubset(
        client.get("AllowedOAuthScopes", [])
    ):
        raise ValueError("Enable the authorization code grant and the openid and email scopes.")

    issuer = f"https://cognito-idp.{region}.amazonaws.com/{args.pool_id}"
    callback_url = f"https://{domain}/oauth2/idpresponse"
    print(f"Identity provider redirect URI ({args.provider} → Cognito): {callback_url}")
    print(f"PUBLIC_COGNITO_ISSUER={issuer}")
    print(f"PUBLIC_COGNITO_CLIENT_ID={args.app_client_id}")
    if args.provider is None:
        return

    if version_only:
        client_id = provider_values["FACEBOOK_APP_ID"]
        secret = provider_values["FACEBOOK_APP_SECRET"]
        print("\nOpen your user pool in the AWS Cognito console:")
        print(f"https://{region}.console.aws.amazon.com/cognito/v2/idp/user-pools/{args.pool_id}?region={region}")
        print("Open Social and external providers. Select Facebook if it exists, "
              "or choose Add identity provider → Facebook.")
        print("Under Map attributes between Facebook and your user pool, look for "
              "Facebook graph API version.")
        print("Enter the highest version from that dropdown in this terminal. "
              "This setup command saves it in Cognito.")
        args.facebook_api_version = setup_value(
            "FACEBOOK_API_VERSION", "Graph API version (vX.Y)", prompt=True,
        )
    elif args.facebook_guide:
        client_id, secret, args.facebook_api_version = guide_facebook(domain, callback_url, update=bool(provider_values))
    elif args.from_env:
        credentials = provider_credentials(args.provider, domain, project, update=bool(provider_values) and not reconnect_google)
        if credentials is None:
            return 1
        client_id, secret = credentials
    if args.from_env and args.provider == "Facebook" and provider_values and not args.facebook_guide:
        args.facebook_api_version = setup_value("FACEBOOK_API_VERSION", "Supported Graph API version (vX.Y)", prompt=True)
    if args.provider == "Facebook" and not re.fullmatch(
        r"v[0-9]+\.[0-9]+", args.facebook_api_version or ""
    ):
        parser.error("Use a supported Facebook Graph API version in vX.Y format.")

    mapping = {"email": "email"}
    details = {}
    if args.provider == "Google":
        mapping["email_verified"] = "email_verified"
        details["authorize_scopes"] = "openid email profile"
    else:
        details.update(authorize_scopes="public_profile,email", api_version=args.facebook_api_version)

    client = editable_client(region, client)

    providers = aws(region, "list-identity-providers", *pool_args)["Providers"]
    existing = any(provider["ProviderName"] == args.provider for provider in providers)
    if existing:
        name = ("--provider-name", args.provider)
        current = aws(region, "describe-identity-provider", *pool_args, *name)["IdentityProvider"]
        if current["ProviderType"] != args.provider:
            raise ValueError("An identity provider with that name already exists with a different type.")
        mapping = {**current.get("AttributeMapping", {}), **mapping}

    read_attributes = client.get("ReadAttributes")
    if read_attributes is not None:
        client["ReadAttributes"] = sorted(set(read_attributes) | {"email"} | mapping.keys())
    write_attributes = client.get("WriteAttributes")
    if write_attributes is not None:
        client["WriteAttributes"] = sorted(set(write_attributes) | mapping.keys())

    if not args.from_env:
        client_id = input(f"{args.provider} client or app ID: ").strip()
        secret = hidden_value(f"{args.provider} client or app secret: ")
    if not client_id or not secret:
        raise ValueError("Both provider credentials are required.")
    if existing and current["ProviderDetails"].get("client_id") != client_id:
        raise ValueError("The provider already uses a different app ID. Use its existing app ID.")
    if args.from_env and args.provider == "Google":
        save_setup_values({
            "GOOGLE_OAUTH_CLIENT_ID": client_id,
            "GOOGLE_OAUTH_CLIENT_SECRET": secret,
            **({"GOOGLE_CLOUD_PROJECT": project} if project else {}),
        })
        print("Saved the Google project ID and OAuth credentials to .env.")
    if args.from_env and args.provider == "Facebook":
        save_setup_values({
            "FACEBOOK_APP_ID": client_id,
            "FACEBOOK_APP_SECRET": secret,
            "FACEBOOK_API_VERSION": args.facebook_api_version,
        })
        print("Saved Facebook settings to .env.")
    details.update(client_id=client_id, client_secret=secret)
    request = {
        "UserPoolId": args.pool_id,
        "ProviderName": args.provider,
        "ProviderDetails": details,
        "AttributeMapping": mapping,
    }
    if existing:
        if "IdpIdentifiers" in current:
            request["IdpIdentifiers"] = current["IdpIdentifiers"]
        aws(region, "update-identity-provider", payload=request)
    else:
        request["ProviderType"] = args.provider
        aws(region, "create-identity-provider", payload=request)

    client["SupportedIdentityProviders"] = list(
        dict.fromkeys([*client.get("SupportedIdentityProviders", []), "COGNITO", args.provider])
    )
    aws(region, "update-user-pool-client", payload=client)
    print(f"{args.provider} and native Cognito sign-in are enabled on the app client.")
    if args.facebook_guide:
        print("\nNext steps")
        for number, step in enumerate(FACEBOOK_PUBLISH_STEPS, 1):
            print(f"  {number}. {step}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, EOFError, getpass.GetPassWarning, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error) or "Setup canceled. Rerun the task in an interactive terminal.") from None
