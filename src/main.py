import base64
import json
import os
import time
import uuid
from functools import lru_cache
from html import escape
from urllib.parse import quote

import logging

from supabase.client import Client, create_client

# set up logger
logging.basicConfig(level=logging.INFO, force=True)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger()
logger.setLevel(logging.INFO)


VOLUNTEER_EMAIL_ADDRESS = "marc.alan.streeter@gmail.com"
VOLUNTEER_TEXT_PARAMETER = "/nerdfest/volunteer/text-email"
VOLUNTEER_EMAIL_SUBJECT = "New NFE26 Signup"
REFERRAL_LABELS = {
    "dragon": "Dragon's Lair Alamo Ranch",
    "facebookInterest": "Interest-Based Facebook Group",
    "facebookCommunity": "Local Community Facebook Group",
    "friend": "Friend",
    "other": "Other",
}

def lambda_handler(event, context):
    try:
        payload = request_payload(event)
    except (ValueError, TypeError, AttributeError):
        return {"statusCode": 400, "body": json.dumps({"error": "Invalid request"})}

    if payload.get("action") == "volunteer-signup-status":
        return volunteer_signup_status(payload.get("browser_uuid"))

    try:
        entry = parse_entry(event, payload)
    except Exception:
        logger.error("Failed to parse RSVP request")
        return {
            'statusCode': 400,
            'body': json.dumps({"error": "failed to load event"})
        }

    contact = entry["contact"]
    interests = entry["interests"]
    volunteer_form = isinstance(contact, dict) and contact.get("signup_type") == "volunteer"
    volunteer_role = isinstance(interests, list) and any(
        isinstance(interest, str) and interest.startswith("volunteer-") for interest in interests
    )
    if volunteer_form or volunteer_role:
        submission_id = payload.get("volunteer_submission_id")
        if submission_id is not None:
            try:
                submission_id = str(uuid.UUID(submission_id))
            except (ValueError, TypeError, AttributeError):
                return {"statusCode": 400, "body": json.dumps({"error": "invalid_submission_id"})}
        else:
            submission_id = str(uuid.uuid4())
        try:
            complete = register_volunteer(entry, submission_id, context)
        except Exception as error:
            logger.error("Volunteer signup failed submission_id=%s error=%s",
                         submission_id, type(error).__name__)
            complete = False
        if not complete:
            return {"statusCode": 503, "body": json.dumps({"error": "notification_unavailable"})}
        return {"statusCode": 200, "body": json.dumps({"registered": True})}

    try:
        return {
            'statusCode': 200,
            'body': json.dumps(rsvp(entry=entry))
        }
    except Exception as e:
        return {
            'statusCode': 500,
            'body': json.dumps(str(e))
        }


def request_payload(event: dict) -> dict:
    if event.get("body"):
        raw = event["body"]
        if event.get("isBase64Encoded", False):
            raw = decode_base64(raw)
        payload = json.loads(raw)
    else:
        payload = event
    if not isinstance(payload, dict):
        raise ValueError("A JSON object is required")
    return payload


def parse_entry(event: dict, payload: dict | None = None) -> dict:
    default_uuid = uuid.uuid4()
    evt = request_payload(event) if payload is None else payload

    if event.get("requestContext"):
        context = event["requestContext"]
        client_ip = context.get("http", {}).get("sourceIp")
        client_uuid = str(context.get("timeEpoch", default_uuid))
    else:
        client_ip = "unknown"
        client_uuid = default_uuid
    
    if event.get("headers"):
        forwarded_ip = event.get("headers", {}).get("x-forwarded-for", "").split(",")[0]
    else:
        forwarded_ip = "unknown"
    
    if "rsvp_name" not in evt:
        raise Exception('object missing required keys')

    return {
        'name': evt.get('rsvp_name', 'test name'),
        'uuid': client_uuid,
        'contact': evt.get('rsvp_contact', {'email': 'jane.smith@example.com'}),
        'total': evt.get('rsvp_total', 1),
        'interests': evt.get('rsvp_interests', ['1', '4']),
        'network': evt.get('rsvp_network', {'source': 'friend'}),
        'whoami': {
            **evt.get('rsvp_whoami', {}),
            "ip": client_ip,
            "ip_forwarded": forwarded_ip,
        }
    }


def decode_base64(content):
    return base64.b64decode(content).decode('utf-8')


def supabase_client() -> Client:
    supabase_key = os.getenv('SUPABASE_KEY')
    supabase_url = os.getenv('SUPABASE_URL')

    if not all([supabase_url, supabase_key]):
        raise ValueError('Supabase URL and Key must be set as environment variables.')

    return create_client(supabase_url, supabase_key)


def rsvp(entry: dict) -> dict:
    response = supabase_client().table('rsvp').insert(entry).execute()
    return {'data': response.data}


def volunteer_signup_status(browser_uuid: object) -> dict:
    try:
        visitor = uuid.UUID(browser_uuid) if isinstance(browser_uuid, str) else None
    except ValueError:
        visitor = None
    if visitor is None or visitor.version != 4:
        return {"statusCode": 400, "body": json.dumps({"error": "invalid_browser_uuid"})}

    try:
        rows = (
            supabase_client().table("rsvp")
            .select("id")
            .eq("whoami->>uuid", str(visitor))
            .eq("volunteer_notification", "sent")
            .limit(1)
            .execute()
        ).data
    except Exception as error:
        logger.error("Volunteer signup status failed error=%s", type(error).__name__)
        return {"statusCode": 503, "body": json.dumps({"error": "unavailable"})}
    return {"statusCode": 200, "body": json.dumps({"registered": bool(rows)})}


def register_volunteer(entry: dict, submission_id: str, context) -> bool:
    from botocore.exceptions import ClientError, NoCredentialsError

    table = supabase_client().table("rsvp")
    table.upsert(
        {
            **entry,
            "uuid": str(entry["uuid"]),
            "volunteer_submission_id": submission_id,
            "volunteer_notification": "pending",
        },
        on_conflict="volunteer_submission_id",
        ignore_duplicates=True,
        returning="minimal",
    ).execute()
    request_id = getattr(context, "aws_request_id", "local")
    logger.info("Volunteer signup saved submission_id=%s request_id=%s", submission_id, request_id)

    client = volunteer_email_client()
    claimed = (
        table.update({"volunteer_notification": "sending"})
        .eq("volunteer_submission_id", submission_id)
        .eq("volunteer_notification", "pending")
        .execute()
    ).data
    if not claimed:
        rows = (
            table.select("volunteer_notification")
            .eq("volunteer_submission_id", submission_id)
            .execute()
        ).data
        return bool(rows and rows[0]["volunteer_notification"] == "sent")

    text, html = volunteer_email_body(claimed[0], submission_id, context)
    try:
        message = client.send_email(
            FromEmailAddress=VOLUNTEER_EMAIL_ADDRESS,
            Destination={"ToAddresses": [VOLUNTEER_EMAIL_ADDRESS]},
            Content={"Simple": {
                "Subject": {"Data": VOLUNTEER_EMAIL_SUBJECT, "Charset": "UTF-8"},
                "Body": {
                    "Text": {"Data": text, "Charset": "UTF-8"},
                    "Html": {"Data": html, "Charset": "UTF-8"},
                },
            }},
        )
    except (ClientError, NoCredentialsError) as error:
        # A definite rejection can be retried. An ambiguous outcome needs review.
        if isinstance(error, NoCredentialsError) or (
            400 <= error.response["ResponseMetadata"]["HTTPStatusCode"] < 500
        ):
            table.update({"volunteer_notification": "pending"}).eq(
                "volunteer_submission_id", submission_id
            ).execute()
        if isinstance(error, ClientError):
            logger.error("Volunteer email rejected submission_id=%s ses_code=%s",
                         submission_id, error.response["Error"]["Code"])
        raise

    logger.info("Volunteer email accepted submission_id=%s request_id=%s message_id=%s",
                submission_id, request_id, message["MessageId"])
    table.update({"volunteer_notification": "sent"}).eq(
        "volunteer_submission_id", submission_id
    ).execute()
    send_volunteer_text_alert(client, submission_id)
    return True


def send_volunteer_text_alert(client, submission_id: str) -> None:
    from botocore.exceptions import ClientError

    try:
        address = volunteer_text_address()
        if not address:
            return
        identity = client.get_email_identity(EmailIdentity=address)
        if not identity.get("VerifiedForSendingStatus"):
            return

        email = {
            "FromEmailAddress": VOLUNTEER_EMAIL_ADDRESS,
            "Destination": {"ToAddresses": [address]},
            "Content": {"Simple": {
                "Subject": {"Data": VOLUNTEER_EMAIL_SUBJECT},
                "Body": {"Text": {"Data": "New volunteer signup. Check your organizer email for details."}},
            }},
        }
        try:
            result = client.send_email(**email)
        except client.exceptions.TooManyRequestsException:
            # The SES sandbox allows one send per second.
            time.sleep(1)
            result = client.send_email(**email)
    except Exception as error:
        code = error.response["Error"]["Code"] if isinstance(error, ClientError) else type(error).__name__
        logger.warning("Volunteer text alert failed submission_id=%s error=%s", submission_id, code)
        return

    logger.info("Volunteer text alert accepted submission_id=%s message_id=%s",
                submission_id, result.get("MessageId"))


@lru_cache(maxsize=1)
def volunteer_text_address() -> str | None:
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "ssm",
        config=Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 1}),
    )
    try:
        response = client.get_parameter(Name=VOLUNTEER_TEXT_PARAMETER, WithDecryption=True)
    except client.exceptions.ParameterNotFound:
        return None
    return response["Parameter"]["Value"]


@lru_cache(maxsize=1)
def volunteer_email_client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "sesv2",
        config=Config(
            connect_timeout=3,
            read_timeout=5,
            retries={"total_max_attempts": 1},
        ),
    )


def volunteer_email_body(entry: dict, submission_id: str, context) -> tuple[str, str]:
    contact = entry["contact"] if isinstance(entry["contact"], dict) else {}
    network = entry["network"] if isinstance(entry["network"], dict) else {}
    name = entry["name"]
    try:
        names = json.loads(name)
    except (TypeError, ValueError):
        names = None
    if isinstance(names, dict):
        name = f"{names.get('first', '')} {names.get('last', '')}".strip()

    interests = entry["interests"] if isinstance(entry["interests"], list) else []
    labels = [
        role.removeprefix("volunteer-").replace("-", " ").title()
        for role in interests
        if isinstance(role, str) and role.startswith("volunteer-")
    ]
    source = network.get("source")
    fields = [
        ("Name", name),
        ("Email", contact.get("email")),
        ("Phone", contact.get("phone")),
        ("Volunteer roles", ", ".join(labels) or "None selected"),
        ("Other volunteer role", contact.get("other_volunteer_role")),
        ("Heard about us through", REFERRAL_LABELS.get(str(source), source)),
        ("Referral details", network.get("comment")),
        ("Additional comments", contact.get("comment")),
        ("Received", entry.get("created_at")),
        ("Submission ID", submission_id),
        ("Lambda request ID", getattr(context, "aws_request_id", None)),
    ]
    if contact.get("signup_type") != "volunteer":
        activities = [
            interest.removeprefix("rsvp-").replace("-", " ").title()
            for interest in interests
            if isinstance(interest, str) and interest.startswith("rsvp-") and interest != "rsvp-other"
        ]
        fields[3:3] = [
            ("RSVP party size", entry.get("total")),
            ("RSVP activity interests", ", ".join(activities)),
            ("Other activity interest", contact.get("other_activity")),
        ]
    fields = [(label, str(value)) for label, value in fields if value]
    links = cloudwatch_links(context)
    text = "New volunteer signup\n\n" + "\n".join(f"{label}: {value}" for label, value in fields)
    html = (
        "<h1>New volunteer signup</h1>"
        '<table cellpadding="8" style="border-collapse:collapse; font-family:Arial,sans-serif">'
        + "".join(
            f'<tr><th scope="row" align="left" style="vertical-align:top">{label}</th>'
            f"<td>{escape(value).replace(chr(10), '<br>')}</td></tr>"
            for label, value in fields
        )
        + "</table>"
    )
    for label, url in links:
        text += f"\n\n{label}: {url}"
        html += f'<p><a href="{escape(url)}">{label}</a></p>'
    return text, html


def cloudwatch_links(context) -> list[tuple[str, str]]:
    region = os.getenv("AWS_REGION")
    group = getattr(context, "log_group_name", None)
    stream = getattr(context, "log_stream_name", None)
    if not region or not group:
        return []

    def encode(name):
        # The CloudWatch console route uses double URL encoding with dollar escapes.
        return quote(quote(name, safe=""), safe="").replace("%", "$")

    group_url = (
        f"https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}"
        f"#logsV2:log-groups/log-group/{encode(group)}"
    )
    links = [("All RSVP Lambda logs", group_url)]
    if stream:
        links.insert(0, ("Volunteer signup log stream", f"{group_url}/log-events/{encode(stream)}"))
    return links
