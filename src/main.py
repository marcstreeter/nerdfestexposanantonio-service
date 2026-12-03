import base64
import json
import os
import re
import uuid

import logging

from supabase.client import Client, create_client

# set up logger
logging.basicConfig(level=logging.INFO, force=True)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger()
logger.setLevel(logging.INFO)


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
        entry["volunteer_submission_id"] = submission_id

    try:
        table = supabase_client().table("rsvp")
        if volunteer_form or volunteer_role:
            table.upsert(
                entry,
                on_conflict="volunteer_submission_id",
                ignore_duplicates=True,
                returning="minimal",
            ).execute()
        else:
            table.insert(entry, returning="minimal").execute()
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
