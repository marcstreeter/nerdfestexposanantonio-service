import base64
import json
import os
import re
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
EVENT_ID = re.compile(r"[0-9]{4}-[a-z0-9]+(?:-[a-z0-9]+)*")
EMAIL_ADDRESS = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
CONTACT_KEYS = {"email": "email", "sms": "phone"}
SIGNUP_PROGRESS_MESSAGES = (
    "Revving up to 141.6 km/h…",
    "Charging up 1,210 megawatts…",
    "Dialing the 2400-baud modem…",
    "Transferring to a 3½-inch floppy…",
    "Practicing wax on, wax off…",
    "Taking out the trash…",
)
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

    if payload.get("action") == "signup-progress-messages":
        return {"statusCode": 200, "body": json.dumps({"messages": SIGNUP_PROGRESS_MESSAGES})}

    if payload.get("action") == "reservation-exists":
        try:
            return reservation_status(payload)
        except Exception:
            logger.error("Reservation check failed")
            return {"statusCode": 503, "body": json.dumps(False)}

    if payload.get("action") == "event-alert-subscribe":
        try:
            status, result = register_event_alert(payload, supabase_client)
        except Exception:
            logger.error("Event update registration failed")
            status, result = 503, {"error": "unavailable"}
        return {"statusCode": status, "body": json.dumps(result)}

    try:
        entry = parse_entry(event, payload)
    except Exception:
        logger.error("Failed to parse RSVP request")
        return {
            'statusCode': 400,
            'body': json.dumps({"error": "failed to load event"})
        }

    contact = entry["contact"]
    email = contact.get("email") if isinstance(contact, dict) else None
    if email is not None and not valid_signup_email(email):
        return {"statusCode": 400, "body": json.dumps({"error": "invalid_email"})}

    phone = contact.get("phone") if isinstance(contact, dict) else None
    if phone is not None:
        normalized_phone = normalize_signup_phone(phone)
        if normalized_phone is None:
            return {"statusCode": 400, "body": json.dumps({"error": "invalid_phone"})}
        contact = entry["contact"] = {**contact, "phone": normalized_phone}

    interests = entry["interests"]
    volunteer_form = isinstance(contact, dict) and contact.get("signup_type") == "volunteer"
    volunteer_role = isinstance(interests, list) and any(
        isinstance(interest, str) and interest.startswith("volunteer-") for interest in interests
    )
    if volunteer_form or volunteer_role:
        if not isinstance(payload.get("rsvp_contact"), dict) or not any(
            isinstance(value, str) and value.strip()
            for value in (contact.get("email"), contact.get("phone"))
        ):
            return {"statusCode": 400, "body": json.dumps({"error": "contact_required"})}

        submission_id = payload.get("volunteer_submission_id")
        if submission_id is not None:
            try:
                submission_id = str(uuid.UUID(submission_id))
            except (ValueError, TypeError, AttributeError):
                return {"statusCode": 400, "body": json.dumps({"error": "invalid_submission_id"})}
        else:
            submission_id = str(uuid.uuid4())
        confirmation_from = os.getenv("VOLUNTEER_CONFIRMATION_FROM", "").strip()
        try:
            complete = register_volunteer(
                entry, submission_id, context, confirmation_enabled=bool(confirmation_from)
            )
        except Exception as error:
            logger.error("Volunteer signup failed submission_id=%s error=%s",
                         submission_id, type(error).__name__)
            complete = False
        if not complete:
            return {"statusCode": 503, "body": json.dumps({"error": "notification_unavailable"})}
        if confirmation_from and email and email.strip():
            try:
                send_volunteer_confirmation(submission_id, confirmation_from)
            except Exception as error:
                logger.error(
                    "Volunteer confirmation failed submission_id=%s error=%s",
                    submission_id,
                    type(error).__name__,
                )
        return {"statusCode": 200, "body": json.dumps({"registered": True})}

    try:
        supabase_client().table("rsvp").insert(entry, returning="minimal").execute()
    except Exception:
        logger.error("Signup could not be saved")
        return {"statusCode": 503, "body": json.dumps({"error": "unavailable"})}
    return {"statusCode": 200, "body": json.dumps({"registered": True})}


def reservation_status(payload: dict) -> dict:
    identifier = parse_reservation_id(payload.get("reservation_id"))
    kind = payload.get("kind")
    if identifier is None or kind not in ("attendee", "volunteer"):
        return {"statusCode": 400, "body": json.dumps(False)}

    lookup = (
        supabase_client().table("rsvp").select("id")
        .eq("whoami->>uuid", identifier)
    )
    if kind == "volunteer":
        lookup = lookup.not_.is_("volunteer_submission_id", "null")
    else:
        lookup = lookup.or_("contact->>signup_type.is.null,contact->>signup_type.neq.volunteer")
    return {
        "statusCode": 200,
        "headers": {"Cache-Control": "no-store"},
        "body": json.dumps(bool(lookup.limit(1).execute().data)),
    }


def parse_reservation_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        identifier = uuid.UUID(value)
    except ValueError:
        return None
    return str(identifier) if identifier.version == 4 else None


def valid_signup_email(value: object) -> bool:
    if not isinstance(value, str):
        return False
    email = value.strip()
    if not email:
        return True
    local_part = r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+"
    domain_label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    return re.fullmatch(rf"{local_part}@{domain_label}(?:\.{domain_label})+", email) is not None


def normalize_signup_phone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not value.strip():
        return ""
    phone = re.sub(r"[\s().-]", "", value)
    if re.fullmatch(r"[0-9]{10}", phone):
        return "+1" + phone
    if re.fullmatch(r"1[0-9]{10}", phone):
        return "+" + phone
    return phone if re.fullmatch(r"\+(?:1[0-9]{10}|[2-9][0-9]{7,14})", phone) else None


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

    context = event.get("requestContext") or {}
    client_uuid = str(context.get("timeEpoch", default_uuid))

    if "rsvp_name" not in evt:
        raise Exception('object missing required keys')

    whoami = evt.get("rsvp_whoami")
    identifier = parse_reservation_id(whoami.get("uuid") if isinstance(whoami, dict) else None)

    return {
        'name': evt.get('rsvp_name', 'test name'),
        'uuid': client_uuid,
        'contact': evt.get('rsvp_contact', {'email': 'jane.smith@example.com'}),
        'total': evt.get('rsvp_total', 1),
        'interests': evt.get('rsvp_interests', ['1', '4']),
        'network': evt.get('rsvp_network', {'source': 'friend'}),
        'whoami': {"uuid": identifier} if identifier else {},
    }


def decode_base64(content):
    return base64.b64decode(content).decode('utf-8')


def supabase_client() -> Client:
    supabase_key = os.getenv('SUPABASE_KEY')
    supabase_url = os.getenv('SUPABASE_URL')

    if not all([supabase_url, supabase_key]):
        raise ValueError('Supabase URL and Key must be set as environment variables.')

    return create_client(supabase_url, supabase_key)


def register_volunteer(
    entry: dict, submission_id: str, context, *, confirmation_enabled: bool
) -> bool:
    from botocore.exceptions import ClientError, NoCredentialsError

    table = supabase_client().table("rsvp")
    record = {
        **entry,
        "uuid": str(entry["uuid"]),
        "volunteer_submission_id": submission_id,
        "volunteer_notification": "pending",
    }
    if confirmation_enabled and entry["contact"].get("email", "").strip():
        record["volunteer_confirmation"] = "pending"
    table.upsert(
        record,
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
                "Subject": {"Data": "New NFE26 Signup", "Charset": "UTF-8"},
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
    return True


def send_volunteer_confirmation(submission_id: str, sender: str) -> None:
    from botocore.exceptions import ClientError, NoCredentialsError

    signup = supabase_client().table("rsvp")
    claimed = (
        signup.update({"volunteer_confirmation": "sending"})
        .eq("volunteer_submission_id", submission_id)
        .eq("volunteer_notification", "sent")
        .eq("volunteer_confirmation", "pending")
        .execute()
    ).data
    if not claimed:
        return

    recipient = claimed[0]["contact"]["email"].strip()
    try:
        message = volunteer_email_client().send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [recipient]},
            Content={"Simple": {
                "Subject": {"Data": "Thanks for volunteering at Nerd Fest + Expo!", "Charset": "UTF-8"},
                "Body": {"Text": {
                    "Data": (
                        "Thanks for signing up to volunteer at Nerd Fest + Expo!\n\n"
                        "We’ve received your signup and will be in touch about next steps.\n\n"
                        "If this message landed in your spam or junk folder, please mark it as "
                        "“Not spam” so you’re more likely to see our volunteer updates.\n\n"
                        "Thanks,\nThe Nerd Fest + Expo team"
                    ),
                    "Charset": "UTF-8",
                }},
            }},
        )
    except (ClientError, NoCredentialsError) as error:
        if isinstance(error, NoCredentialsError) or (
            400 <= error.response["ResponseMetadata"]["HTTPStatusCode"] < 500
        ):
            signup.update({"volunteer_confirmation": "pending"}).eq(
                "volunteer_submission_id", submission_id
            ).execute()
        if isinstance(error, ClientError):
            logger.error(
                "Volunteer confirmation rejected submission_id=%s ses_code=%s",
                submission_id,
                error.response["Error"]["Code"],
            )
        raise

    logger.info(
        "Volunteer confirmation accepted submission_id=%s message_id=%s",
        submission_id,
        message["MessageId"],
    )
    signup.update({"volunteer_confirmation": "sent"}).eq(
        "volunteer_submission_id", submission_id
    ).execute()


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


def normalize_contact(value: object, channel: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if channel == "email":
        return value if len(value) <= 254 and EMAIL_ADDRESS.fullmatch(value) else None
    phone = re.sub(r"[\s().-]", "", value)
    if re.fullmatch(r"[0-9]{10}", phone):
        return "+1" + phone
    if re.fullmatch(r"1[0-9]{10}", phone):
        return "+" + phone
    return phone if re.fullmatch(r"\+[1-9][0-9]{7,14}", phone) else None


def register_event_alert(payload: dict, get_client) -> tuple[int, dict]:
    visitor_id = parse_reservation_id(payload.get("browser_uuid"))
    event_id = payload.get("event_id")
    channel = payload.get("channel")
    if (
        visitor_id is None
        or not isinstance(event_id, str)
        or len(event_id) > 100
        or not EVENT_ID.fullmatch(event_id)
        or not isinstance(channel, str)
        or channel not in CONTACT_KEYS
    ):
        return 400, {"error": "invalid_request"}

    supplied = payload.get("destination")
    destination = normalize_contact(supplied, channel)
    if supplied is not None and destination is None:
        return 400, {"error": "invalid_contact"}

    client = get_client()
    if destination is None:
        contact_key = CONTACT_KEYS[channel]
        recent = (
            client.table("rsvp")
            .select("contact")
            .eq("whoami->>uuid", visitor_id)
            .not_.is_(f"contact->>{contact_key}", "null")
            .order("id", desc=True)
            .limit(1)
            .execute()
        )
        if recent.data:
            destination = normalize_contact(
                (recent.data[0]["contact"] or {}).get(contact_key), channel
            )

    if destination is None:
        prior = (
            client.table("event_alerts")
            .select("destination")
            .eq("browser_uuid", visitor_id)
            .eq("channel", channel)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if prior.data:
            destination = prior.data[0]["destination"]

    if destination is None:
        return 409, {"error": "contact_required"}

    (
        client.table("event_alerts")
        .upsert(
            {
                "browser_uuid": visitor_id,
                "event_id": event_id,
                "channel": channel,
                "destination": destination,
            },
            returning="minimal",
        )
        .execute()
    )
    return 200, {"registered": True}
