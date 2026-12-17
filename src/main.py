import base64
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import jwt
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


OWN_VOLUNTEER_SIGNUP = "manage_own_volunteer_signup"
VIEW_VOLUNTEER_SIGNUPS = "view_volunteer_signups"
EDIT_VOLUNTEER_REVIEWS = "edit_volunteer_reviews"
VIEW_USERS = "view_users"
EDIT_USER_ROLES = "edit_user_roles"
EDIT_USER_NOTES = "edit_user_notes"
DELETE_USERS = "delete_users"
VIEW_PAGE_ACTIVITY = "view_page_activity"
PUBLIC_PAGES = ("home", "events", "about", "volunteer")
USER_ROLES = ("admin", "volunteer", "attendee")
GROUP_PERMISSIONS = {
    "admin": frozenset({VIEW_VOLUNTEER_SIGNUPS, EDIT_VOLUNTEER_REVIEWS, VIEW_USERS, EDIT_USER_ROLES, EDIT_USER_NOTES, DELETE_USERS, VIEW_PAGE_ACTIVITY}),
}
VOLUNTEER_ADMIN_ACTIONS = {
    "admin-volunteer-page-activity": VIEW_PAGE_ACTIVITY,
    "admin-volunteer-list": VIEW_VOLUNTEER_SIGNUPS,
    "admin-volunteer-save": EDIT_VOLUNTEER_REVIEWS,
    "admin-volunteer-users": VIEW_USERS,
    "admin-volunteer-user-role": EDIT_USER_ROLES,
    "admin-volunteer-user-notes": EDIT_USER_NOTES,
    "admin-volunteer-user-delete": DELETE_USERS,
    "admin-volunteer-deletion-requests": DELETE_USERS,
    "admin-volunteer-resolve-deletion-request": DELETE_USERS,
}

# The organizer address, set by the VOLUNTEER_EMAIL_ADDRESS GitHub Actions variable at deploy.
VOLUNTEER_EMAIL_ADDRESS = os.getenv("VOLUNTEER_EMAIL_ADDRESS", "").strip()
VOLUNTEER_SIGNUP_URL = "https://www.nerdfestexpo.com/volunteer/"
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

    action = payload.get("action")
    if action == "record-page-view":
        page = payload.get("page")
        if set(payload) != {"action", "page"} or page not in PUBLIC_PAGES:
            return account_response(400, {"error": "invalid_page"})
        try:
            supabase_client().rpc("record_page_view", {"page_key": page}).execute()
        except Exception:
            logger.error("Page view could not be counted")
            return account_response(503, {"error": "unavailable"})
        return {"statusCode": 204}

    if action == "account-deletion-request":
        email = payload.get("email")
        if (
            not isinstance(email, str) or not 1 <= len(email.strip()) <= 254
            or not valid_signup_email(email.strip())
        ):
            return account_response(400, {"error": "invalid_email"})
        return receive_account_deletion_request(email.strip().lower())
    if action == "admin-volunteer-access" or (isinstance(action, str) and action in VOLUNTEER_ADMIN_ACTIONS):
        return admin_volunteer(event, payload, action)

    account_sub = None
    details_actions = ("account-volunteer-details", "account-volunteer-save-profile", "account-volunteer-save-signup")
    if action in ("account-volunteer-submit", "account-volunteer-list", "account-volunteer-profile", "account-delete", *details_actions):
        try:
            claims = volunteer_account_claims(event)
            account_sub = claims["sub"]
        except (jwt.PyJWKClientConnectionError, OSError, ValueError):
            logger.error("Volunteer authentication is unavailable")
            return account_response(503, {"error": "unavailable"})
        except (jwt.InvalidTokenError, jwt.PyJWKClientError):
            return account_response(401, {"error": "unauthorized"})

        if OWN_VOLUNTEER_SIGNUP not in account_permissions(claims):
            return account_response(403, {"error": "forbidden"})

        if action == "account-delete":
            try:
                return delete_own_account(payload, claims)
            except Exception:
                logger.error("Self-service account deletion could not be completed")
                return account_response(503, {"error": "unavailable"})

        if action in details_actions:
            try:
                return account_response(200, volunteer_details(account_sub, payload, action, claims, context))
            except jwt.InvalidTokenError:
                return account_response(401, {"error": "unauthorized"})
            except InvalidVolunteerDetails:
                return account_response(400, {"error": "invalid_details"})
            except Exception:
                logger.error("Volunteer details could not be loaded or saved")
                return account_response(503, {"error": "unavailable"})

        if action in ("account-volunteer-profile", "account-volunteer-submit"):
            try:
                email = volunteer_profile_email(supabase_client(), account_sub, payload, action)
            except jwt.InvalidTokenError:
                return account_response(401, {"error": "unauthorized"})
            except Exception:
                logger.error("Volunteer profile is unavailable")
                return account_response(503, {"error": "unavailable"})
            if action == "account-volunteer-profile":
                if payload.get("email") is not None and not email:
                    return account_response(400, {"error": "invalid_email"})
                return account_response(200, {"email": email})
            if not email:
                return account_response(409, {"error": "profile_email_required"})

        if action == "account-volunteer-list":
            try:
                rows = (
                    supabase_client().table("rsvp")
                    .select("id,created_at,interests")
                    .eq("volunteer_account_sub", account_sub)
                    .order("created_at", desc=True)
                    .order("id", desc=True)
                    .execute().data
                )
                return account_response(200, {"signups": rows})
            except Exception:
                logger.error("Volunteer signups could not be loaded")
                return account_response(503, {"error": "unavailable"})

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

    if account_sub:
        if not isinstance(contact, dict) or not isinstance(payload.get("rsvp_contact"), dict):
            return account_response(400, {"error": "contact_required"})
        submission_id = parse_reservation_id(payload.get("volunteer_submission_id"))
        if not submission_id:
            return account_response(400, {"error": "invalid_submission_id"})
        name = entry["name"]
        interests = payload.get("rsvp_interests")
        if not isinstance(name, str) or not name.strip() or len(name) > 512:
            return account_response(400, {"error": "invalid_name"})
        if not isinstance(interests, list) or len(interests) > 100 or any(
            not isinstance(role, str) or not re.fullmatch(r"volunteer-[a-z0-9-]{1,100}", role)
            for role in interests
        ):
            return account_response(400, {"error": "invalid_volunteer_roles"})
        entry.update(
            contact={**contact, "signup_type": "volunteer"},
            total=1,
            whoami={},
            volunteer_account_sub=account_sub,
            volunteer_account_request_id=submission_id,
        )
        contact = entry["contact"]

    if account_sub:
        if not any(isinstance(value, str) and value.strip()
                   for value in (contact.get("email"), contact.get("phone"))):
            return account_response(400, {"error": "contact_required"})
        entry["volunteer_submission_id"] = str(uuid.uuid4())
        entry["volunteer_notification"] = "pending"
        if valid_signup_email(contact.get("email")):
            entry["volunteer_confirmation"] = "pending"
        try:
            table = supabase_client().table("rsvp")
            table.upsert(
                entry, on_conflict="volunteer_account_sub,volunteer_account_request_id",
                ignore_duplicates=True, returning="minimal",
            ).execute()
            rows = (
                table.select("volunteer_submission_id,volunteer_notification")
                .eq("volunteer_account_sub", account_sub)
                .eq("volunteer_account_request_id", submission_id)
                .execute()
            ).data
            if not rows:
                raise RuntimeError("Saved account signup could not be found")
            saved = rows[0]
            if saved["volunteer_notification"] in ("pending", "sending") and not send_organizer_notification(
                table, saved["volunteer_submission_id"], context
            ):
                return account_response(503, {"error": "notification_unavailable"})
        except Exception:
            logger.error("Account signup could not be saved")
            return account_response(503, {"error": "unavailable"})
        confirm_volunteer_signup(saved["volunteer_submission_id"], account_linked=True)
        return account_response(200, {"registered": True})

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
        confirm_volunteer_signup(submission_id)
        return {"statusCode": 200, "body": json.dumps({"registered": True})}

    try:
        supabase_client().table("rsvp").insert(entry, returning="minimal").execute()
    except Exception:
        logger.error("Signup could not be saved")
        return {"statusCode": 503, "body": json.dumps({"error": "unavailable"})}
    return {"statusCode": 200, "body": json.dumps({"registered": True})}


def account_response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"Cache-Control": "no-store", "Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def account_groups(claims: dict) -> set[str]:
    groups = claims.get("cognito:groups")
    return {group.lower() for group in groups if isinstance(group, str)} if isinstance(groups, list) else set()


def account_permissions(verified_claims: dict) -> set[str]:
    # Signed-in accounts can manage their own signup. Groups add permissions.
    permissions = {OWN_VOLUNTEER_SIGNUP}
    for group in account_groups(verified_claims):
        permissions.update(GROUP_PERMISSIONS.get(group, ()))
    return permissions


def valid_signup_id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def admin_volunteer(event: dict, payload: dict, action: str) -> dict:
    try:
        claims = volunteer_account_claims(event)
    except (jwt.PyJWKClientConnectionError, OSError, ValueError):
        return account_response(503, {"error": "unavailable"})
    except (jwt.InvalidTokenError, jwt.PyJWKClientError):
        return account_response(401, {"error": "unauthorized"})

    permissions = account_permissions(claims)
    if action == "admin-volunteer-access":
        volunteers = VIEW_VOLUNTEER_SIGNUPS in permissions
        users = VIEW_USERS in permissions
        if not (volunteers or users):
            return account_response(403, {"error": "forbidden"})
        return account_response(200, {"allowed": True, "volunteers": volunteers, "users": users, "activity": VIEW_PAGE_ACTIVITY in permissions})
    if VOLUNTEER_ADMIN_ACTIONS[action] not in permissions:
        return account_response(403, {"error": "forbidden"})

    try:
        if action == "admin-volunteer-page-activity":
            today = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
            rows = supabase_client().rpc("daily_page_activity", {"end_day": today}).execute().data
            return account_response(200, {"today": today, "rows": rows})
        if action == "admin-volunteer-users":
            return admin_users(payload, claims)
        if action == "admin-volunteer-user-role":
            return admin_save_user_role(payload, claims)
        if action == "admin-volunteer-user-notes":
            return admin_save_user_notes(payload)
        if action == "admin-volunteer-user-delete":
            return admin_delete_user(payload, claims)
        if action == "admin-volunteer-deletion-requests":
            before = payload.get("before")
            if before is not None and not valid_signup_id(before):
                return account_response(400, {"error": "invalid_cursor"})
            query = supabase_client().table("account_deletion_requests").select(
                "id,email,requested_at,status,resolved_at,resolution_message",
            )
            if before is not None:
                query = query.lt("id", before)
            requests = query.order("id", desc=True).limit(51).execute().data
            return account_response(200, {
                "requests": requests[:50],
                "next": requests[49]["id"] if len(requests) > 50 else None,
            })
        if action == "admin-volunteer-resolve-deletion-request":
            request_id, status, message = payload.get("id"), payload.get("status"), payload.get("message")
            if (
                not valid_signup_id(request_id) or status not in ("completed", "not_completed")
                or not isinstance(message, str) or len(message) > 2000
                or (status == "not_completed" and not message.strip())
            ):
                return account_response(400, {"error": "invalid_resolution"})
            resolved = supabase_client().rpc("resolve_account_deletion_request", {
                "request_id": request_id, "resolution": status, "message": message.strip(),
            }).execute().data
            return account_response(200, {"saved": True}) if resolved else account_response(409, {"error": "already_resolved"})
        if action == "admin-volunteer-list":
            cursor = payload.get("before")
            if cursor is not None and not valid_signup_id(cursor):
                return account_response(400, {"error": "invalid_cursor"})
            page_size = 25
            query = supabase_client().table("admin_volunteer_signups").select("*")
            if cursor is not None:
                query = query.lt("id", cursor)
            rows = query.order("id", desc=True).limit(page_size + 1).execute().data
            return account_response(200, {
                "signups": rows[:page_size],
                "next": rows[page_size - 1]["id"] if len(rows) > page_size else None,
            })

        signup_id = payload.get("id")
        changes = payload.get("changes")
        if not valid_signup_id(signup_id) or not isinstance(changes, dict) or not changes:
            return account_response(400, {"error": "invalid_review"})
        for key, value in changes.items():
            if key in ("verified", "contacted", "admitted") and type(value) is bool:
                continue
            if key == "notes" and isinstance(value, str) and len(value) <= 4000:
                continue
            return account_response(400, {"error": "invalid_review"})

        saved = supabase_client().rpc("save_volunteer_review", {
            "target_id": signup_id, "changes": changes,
        }).execute().data
        if not saved:
            return account_response(404, {"error": "signup_not_found"})
        return account_response(200, {"saved": True})
    except Exception:
        logger.error("Volunteer admin data could not be loaded or saved")
        return account_response(503, {"error": "unavailable"})


@lru_cache(maxsize=1)
def directory_client(region: str):
    import boto3
    from botocore.config import Config

    return boto3.client("cognito-idp", region_name=region, config=Config(
        connect_timeout=2, read_timeout=3, retries={"mode": "standard", "total_max_attempts": 2},
    ))


def user_directory():
    pool = os.environ["COGNITO_ISSUER"].rstrip("/").rsplit("/", 1)[-1]
    region = pool.split("_", 1)[0]
    return directory_client(region), pool


def user_groups(client, pool: str, username: str) -> set[str]:
    groups = client.get_paginator("admin_list_groups_for_user").paginate(UserPoolId=pool, Username=username)
    return {group["GroupName"] for page in groups for group in page.get("Groups", [])}


def admin_users(payload: dict, claims: dict) -> dict:
    cursor = payload.get("before")
    if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 4096):
        return account_response(400, {"error": "invalid_cursor"})

    client, pool = user_directory()
    options = {"PaginationToken": cursor} if cursor else {}
    page = client.list_users(UserPoolId=pool, Limit=12, **options)
    users = []
    for account in page.get("Users", []):
        if account.get("UserStatus") not in ("CONFIRMED", "EXTERNAL_PROVIDER"):
            continue
        attributes = {item["Name"]: item["Value"] for item in account.get("Attributes", [])}
        subject = attributes.get("sub")
        if not subject:
            continue
        # Cognito subjects are opaque identifiers. RSVP stores comparable
        # subjects as PostgreSQL UUIDs, without requiring a UUID version.
        try:
            signup_subject = str(uuid.UUID(subject))
        except ValueError:
            signup_subject = None
        users.append({
            "username": account["Username"],
            "signup_subject": signup_subject,
            "subject": subject,
            "name": attributes.get("name"),
            "email": attributes.get("email"),
            "enabled": account["Enabled"],
            "email_verified": attributes.get("email_verified") == "true",
            "current_user": subject == claims["sub"],
        })

    signup_subjects = [user["signup_subject"] for user in users if user["signup_subject"]]
    volunteered = set()
    if signup_subjects:
        signups = supabase_client().table("rsvp").select("volunteer_account_sub").in_(
            "volunteer_account_sub", signup_subjects,
        ).execute().data
        volunteered = {signup["volunteer_account_sub"] for signup in signups}

    if users:
        note_rows = supabase_client().table("admin_user_notes").select("account_subject,pseudonym,notes").in_(
            "account_subject", [user["subject"] for user in users],
        ).execute().data
        notes_by_subject = {row["account_subject"]: row for row in note_rows}
        with ThreadPoolExecutor(max_workers=4) as executor:
            memberships = executor.map(lambda user: user_groups(client, pool, user["username"]), users)
            for user, groups in zip(users, memberships):
                normalized = {group.lower() for group in groups}
                user["role"] = next(role for role in USER_ROLES if role == "attendee" or role in normalized)
                user["volunteered"] = user.pop("signup_subject") in volunteered
                note = notes_by_subject.get(user["subject"], {})
                user["pseudonym"] = note.get("pseudonym", "")
                user["notes"] = note.get("notes", "")

    return account_response(200, {
        "users": users, "next": page.get("PaginationToken"),
        "can_edit": EDIT_USER_ROLES in account_permissions(claims),
        "can_edit_notes": EDIT_USER_NOTES in account_permissions(claims),
        "can_delete": DELETE_USERS in account_permissions(claims),
    })


def admin_delete_user(payload: dict, claims: dict) -> dict:
    username, subject = payload.get("username"), payload.get("subject")
    if not isinstance(username, str) or not 1 <= len(username) <= 128:
        return account_response(400, {"error": "invalid_username"})
    try:
        if not isinstance(subject, str) or str(uuid.UUID(subject)) != subject:
            return account_response(400, {"error": "invalid_subject"})
    except ValueError:
        return account_response(400, {"error": "invalid_subject"})
    if subject == claims["sub"]:
        return account_response(409, {"error": "own_account"})

    client, pool = user_directory()
    actor = claims.get("username")
    if not isinstance(actor, str) or DELETE_USERS not in account_permissions({
        "cognito:groups": list(user_groups(client, pool, actor)),
    }):
        return account_response(403, {"error": "forbidden"})
    if not client.admin_get_user(UserPoolId=pool, Username=actor)["Enabled"]:
        return account_response(403, {"error": "forbidden"})

    try:
        account = client.admin_get_user(UserPoolId=pool, Username=username)
    except client.exceptions.UserNotFoundException:
        return account_response(404, {"error": "user_not_found"})
    attributes = {item["Name"]: item["Value"] for item in account.get("UserAttributes", [])}
    if attributes.get("sub") != subject:
        return account_response(409, {"error": "account_changed"})

    delete_volunteer_account(client, pool, account["Username"], subject)
    return account_response(200, {"deleted": True})


def delete_own_account(payload: dict, claims: dict) -> dict:
    confirmation = payload.get("confirmation")
    username = claims.get("username")
    if not isinstance(confirmation, str) or not isinstance(username, str):
        return account_response(400, {"error": "invalid_confirmation"})

    client, pool = user_directory()
    try:
        account = client.admin_get_user(UserPoolId=pool, Username=username)
    except client.exceptions.UserNotFoundException:
        return account_response(404, {"error": "user_not_found"})
    attributes = {item["Name"]: item["Value"] for item in account.get("UserAttributes", [])}
    subject = claims["sub"]
    if attributes.get("sub") != subject:
        return account_response(409, {"error": "account_changed"})
    email = attributes.get("email")
    # Accept the old phrase while browsers may still have the previous Settings bundle.
    if confirmation != "Delete my account" and not (
        email and confirmation == f"Delete the account {email}"
    ):
        return account_response(400, {"error": "invalid_confirmation"})

    deleted = delete_volunteer_account(client, pool, account["Username"], subject)
    if deleted and email:
        send_account_deleted_receipt(email)
    return account_response(200, {"deleted": True})


def delete_volunteer_account(client, pool: str, username: str, subject: str) -> bool:
    membership = {"UserPoolId": pool, "Username": username}
    client.admin_disable_user(**membership)
    supabase_client().rpc("delete_volunteer_account", {"target_subject": subject}).execute()
    try:
        client.admin_delete_user(**membership)
    except client.exceptions.UserNotFoundException:
        return False
    return True


def admin_save_user_notes(payload: dict) -> dict:
    username, changes = payload.get("username"), payload.get("changes")
    if not isinstance(username, str) or not 1 <= len(username) <= 128 or not isinstance(changes, dict) or not changes:
        return account_response(400, {"error": "invalid_user_notes"})
    limits = {"pseudonym": 100, "notes": 4000}
    for field, value in changes.items():
        if field not in limits or not isinstance(value, str) or len(value) > limits[field] or "\x00" in value:
            return account_response(400, {"error": "invalid_user_notes"})

    client, pool = user_directory()
    try:
        account = client.admin_get_user(UserPoolId=pool, Username=username)
    except client.exceptions.UserNotFoundException:
        return account_response(404, {"error": "user_not_found"})
    subject = next((entry["Value"] for entry in account.get("UserAttributes", []) if entry["Name"] == "sub"), None)
    if not subject:
        return account_response(404, {"error": "user_not_found"})

    if "pseudonym" in changes:
        changes = {**changes, "pseudonym": changes["pseudonym"].strip()}
    supabase_client().table("admin_user_notes").upsert(
        {"account_subject": subject, **changes}, on_conflict="account_subject", returning="minimal",
    ).execute()
    return account_response(200, {"changes": changes})


def admin_save_user_role(payload: dict, claims: dict) -> dict:
    username, role = payload.get("username"), payload.get("role")
    if not isinstance(username, str) or not 1 <= len(username) <= 128 or role not in USER_ROLES:
        return account_response(400, {"error": "invalid_user_role"})

    client, pool = user_directory()
    actor = claims.get("username")
    if not isinstance(actor, str) or EDIT_USER_ROLES not in account_permissions({
        "cognito:groups": list(user_groups(client, pool, actor)),
    }):
        return account_response(403, {"error": "forbidden"})

    try:
        account = client.admin_get_user(UserPoolId=pool, Username=username)
    except client.exceptions.UserNotFoundException:
        return account_response(404, {"error": "user_not_found"})

    attributes = {item["Name"]: item["Value"] for item in account.get("UserAttributes", [])}
    if attributes.get("sub") == claims["sub"]:
        return account_response(409, {"error": "own_role"})
    if role != "attendee" and (not account["Enabled"] or attributes.get("email_verified") != "true"):
        return account_response(409, {"error": "account_not_eligible"})

    membership = {"UserPoolId": pool, "Username": account["Username"]}
    groups = user_groups(client, pool, account["Username"])
    if role != "attendee" and not any(group.lower() == role for group in groups):
        try:
            client.admin_add_user_to_group(**membership, GroupName=role)
        except client.exceptions.ResourceNotFoundException:
            try:
                client.create_group(UserPoolId=pool, GroupName=role)
            except client.exceptions.GroupExistsException:
                pass
            client.admin_add_user_to_group(**membership, GroupName=role)

    for group in groups:
        if group.lower() in ("admin", "volunteer") and group.lower() != role:
            client.admin_remove_user_from_group(**membership, GroupName=group)

    logger.info("Cognito role set actor=%s subject=%s role=%s", claims["sub"], attributes.get("sub"), role)
    return account_response(200, {"role": role})


@lru_cache(maxsize=1)
def cognito_keys(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=3)


def volunteer_account_claims(event: dict) -> dict:
    headers = event.get("headers") or {}
    authorization = next(
        (value for key, value in headers.items() if key.lower() == "authorization"), ""
    )
    if not isinstance(authorization, str):
        raise jwt.InvalidTokenError("Bearer token required")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        raise jwt.InvalidTokenError("Bearer token required")
    return volunteer_claims(token, "access")


def volunteer_claims(token: object, token_use: str) -> dict:
    issuer = os.getenv("COGNITO_ISSUER")
    client_id = os.getenv("COGNITO_CLIENT_ID")
    if not issuer or not client_id:
        raise ValueError("Cognito account settings are required")
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise jwt.InvalidTokenError("Invalid token")
    if jwt.get_unverified_header(token).get("alg") != "RS256":
        raise jwt.InvalidTokenError("Unexpected signing algorithm")
    key = cognito_keys(issuer).get_signing_key_from_jwt(token)
    id_token = token_use == "id"
    claims = jwt.decode(
        token, key.key, algorithms=["RS256"], issuer=issuer,
        audience=client_id if id_token else None,
        options={"require": ["exp", "iat", "sub"], "verify_aud": id_token},
    )
    if claims.get("token_use") != token_use or (
        not id_token and claims.get("client_id") != client_id
    ):
        raise jwt.InvalidTokenError("Unexpected Cognito token")
    try:
        claims["sub"] = str(uuid.UUID(claims["sub"]))
    except (ValueError, TypeError, AttributeError):
        raise jwt.InvalidTokenError("Invalid Cognito subject") from None
    return claims


class InvalidVolunteerDetails(ValueError):
    pass


def clean_volunteer_profile(profile: object) -> dict:
    if not isinstance(profile, dict):
        raise InvalidVolunteerDetails()
    fields = {}
    for key, limit in (("first_name", 120), ("last_name", 120), ("email", 254), ("phone", 40)):
        value = profile.get(key)
        if not isinstance(value, str) or len(value.strip()) > limit:
            raise InvalidVolunteerDetails()
        fields[key] = value.strip()
    phone = normalize_signup_phone(fields["phone"])
    email = fields["email"]
    if phone is None or not valid_signup_email(email) or not (email or phone):
        raise InvalidVolunteerDetails()
    if "event_updates" not in profile:
        return {**fields, "phone": phone}
    updates = profile.get("event_updates")
    if not isinstance(updates, list) or any(
        not ((channel == "email" and email) or (channel == "sms" and phone))
        for channel in updates
    ):
        raise InvalidVolunteerDetails()
    return {**fields, "phone": phone, "event_updates": list(dict.fromkeys(updates))}


def volunteer_details(subject: str, payload: dict, action: str, access_claims: dict, context) -> dict:
    params = {"subject": subject}
    provider_email = ""
    if action == "account-volunteer-details":
        if payload.get("id_token"):
            claims = volunteer_claims(payload["id_token"], "id")
            if claims["sub"] != subject:
                raise jwt.InvalidTokenError("Unexpected profile subject")
            email = claims.get("email")
            if valid_signup_email(email):
                provider_email = email.strip()
    else:
        profile = clean_volunteer_profile(payload.get("profile"))
        params["profile_changes"] = profile
        if action == "account-volunteer-save-signup":
            if not profile["first_name"] or not profile["last_name"]:
                raise InvalidVolunteerDetails()
            request_id = parse_reservation_id(payload.get("volunteer_submission_id"))
            interests = payload.get("rsvp_interests")
            contact = payload.get("rsvp_contact")
            network = payload.get("rsvp_network")
            if not request_id or not isinstance(contact, dict) or not isinstance(network, dict):
                raise InvalidVolunteerDetails()
            if not isinstance(interests, list) or len(interests) > 100 or any(
                not isinstance(role, str) or not re.fullmatch(r"volunteer-[a-z0-9-]{1,100}", role)
                for role in interests
            ):
                raise InvalidVolunteerDetails()
            signup_notifications = contact.get("signup_notifications")
            if "signup_notifications" in contact and not isinstance(signup_notifications, bool):
                raise InvalidVolunteerDetails()
            params["signup_changes"] = {
                "request_id": request_id,
                "interests": interests,
                "contact": {
                    "signup_type": "volunteer",
                    **({"signup_notifications": signup_notifications} if signup_notifications is not None else {}),
                    **{key: value for key in ("comment", "other_volunteer_role")
                       if isinstance(value := contact.get(key), str)},
                },
                "network": {key: value for key in ("source", "comment")
                            if isinstance(value := network.get(key), str)},
            }

    client = supabase_client()
    details = client.rpc("volunteer_signup_details", params).execute().data
    notification_id = details.pop("organizer_notification_id", None)
    confirmation_id = details.pop("confirmation_id", None)
    if notification_id and not send_organizer_notification(client.table("rsvp"), notification_id, context):
        raise RuntimeError("Organizer notification has not completed")
    if confirmation_id:
        confirm_volunteer_signup(confirmation_id, account_linked=True)
    signup = details["signup"] or {}
    contact = signup.get("contact") or {}
    try:
        name = json.loads(signup.get("name", "null"))
    except (TypeError, ValueError):
        name = {"first": signup.get("name")}
    if not isinstance(name, dict):
        name = {}
    # Keep the account label for display and compatibility with older clients.
    groups = account_groups(access_claims)
    details["account_type"] = (
        "admin" if "admin" in groups else
        "volunteer" if "volunteer" in groups or signup else
        "attendee"
    )
    saved = details["profile"] or {}
    # Older profiles only stored an email. Fill missing fields from their latest signup.
    def field(key, fallback):
        value = saved.get(key)
        return fallback if value is None else value

    migrated = saved.get("event_updates") is not None
    details["profile"] = {
        "first_name": field("first_name", name.get("first") or ""),
        "last_name": field("last_name", name.get("last") or ""),
        "email": (saved.get("email") or "") if migrated else
                 (saved.get("email") or contact.get("email") or provider_email),
        "phone": field("phone", contact.get("phone") or ""),
        "event_updates": saved.get("event_updates") or [],
    }
    return details


def volunteer_profile_email(client: Client, subject: str, payload: dict, action: str) -> str | None:
    table = client.table("volunteer_profiles")
    explicit_email = payload.get("email") if action == "account-volunteer-profile" else None
    if explicit_email is not None:
        if (
            not isinstance(explicit_email, str)
            or len(explicit_email.strip()) > 254
            or not valid_signup_email(explicit_email.strip())
        ):
            return None
        email = explicit_email.strip()
        table.upsert(
            {"account_sub": subject, "email": email},
            on_conflict="account_sub", returning="minimal",
        ).execute()
        return email

    rows = table.select("email").eq("account_sub", subject).limit(1).execute().data
    if rows:
        return rows[0]["email"]
    if action != "account-volunteer-profile":
        return None

    email = None
    if payload.get("id_token"):
        claims = volunteer_claims(payload["id_token"], "id")
        if claims["sub"] != subject:
            raise jwt.InvalidTokenError("Unexpected profile subject")
        email = claims.get("email")
    if not isinstance(email, str) or not email.strip() or len(email) > 254 or not valid_signup_email(email):
        return None

    table.upsert(
        {"account_sub": subject, "email": email.strip()},
        on_conflict="account_sub", ignore_duplicates=True, returning="minimal",
    ).execute()
    rows = table.select("email").eq("account_sub", subject).limit(1).execute().data
    return rows[0]["email"] if rows else None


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
    return send_organizer_notification(table, submission_id, context)


def send_organizer_notification(table, submission_id: str, context) -> bool:
    from botocore.exceptions import ClientError, NoCredentialsError

    request_id = getattr(context, "aws_request_id", "local")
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
    record_volunteer_email(
        submission_id, "organizer_signup_notice", VOLUNTEER_EMAIL_ADDRESS, message["MessageId"]
    )
    return True


def record_volunteer_email(submission_id: str, purpose: str, recipient: str, message_id: str) -> None:
    supabase_client().rpc("record_volunteer_email", {
        "submission_id": submission_id,
        "email_purpose": purpose,
        "recipient": recipient,
        "message_id": message_id,
    }).execute()


def receive_account_deletion_request(recipient: str) -> dict:
    sender = os.getenv("VOLUNTEER_ACCOUNT_CONFIRMATION_FROM", "").strip()
    action = "request_account_deletion_with_confirmation" if sender else "request_account_deletion"
    try:
        client = supabase_client()
        request_id = client.rpc(action, {"request_email": recipient}).execute().data
    except Exception:
        logger.error("Account deletion request could not be saved")
        return account_response(503, {"error": "unavailable"})

    if sender and isinstance(request_id, int):
        try:
            send_account_deletion_confirmation(client, request_id, sender, recipient)
        except Exception as error:
            logger.error("Account deletion confirmation failed request_id=%s error=%s",
                         request_id, type(error).__name__)
    return account_response(202, {"received": True})


def send_account_deleted_receipt(recipient: str) -> None:
    sender = os.getenv("VOLUNTEER_ACCOUNT_CONFIRMATION_FROM", "").strip()
    if not sender:
        logger.warning("Account-deleted email sender is not configured")
        return

    try:
        message = volunteer_email_client().send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [recipient]},
            Content={"Simple": {
                "Subject": {"Data": "Your Nerd Fest Expo account has been deleted", "Charset": "UTF-8"},
                "Body": {"Text": {
                    "Data": (
                        "Your Nerd Fest Expo account has been deleted, along with the account data we store.\n\n"
                        "The Nerd Fest Expo team"
                    ),
                    "Charset": "UTF-8",
                }},
            }},
        )
    except Exception as error:
        logger.error("Account-deleted email failed error=%s", type(error).__name__)
        return

    logger.info("Account-deleted email accepted message_id=%s", message.get("MessageId"))


def send_account_deletion_confirmation(client, request_id: int, sender: str, recipient: str) -> None:
    from botocore.exceptions import ClientError, NoCredentialsError

    try:
        message = volunteer_email_client().send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [recipient]},
            Content={"Simple": {
                "Subject": {"Data": "We received your Nerd Fest Expo account deletion request", "Charset": "UTF-8"},
                "Body": {"Text": {
                    "Data": (
                        "We received a Nerd Fest Expo account deletion request for this email address. "
                        "We’ve started the process of removing the account and the data associated with it. "
                        "We’ll review the request before completing the deletion.\n\n"
                        "If you didn’t submit this request, please reply to this email.\n\n"
                        "The Nerd Fest Expo team"
                    ),
                    "Charset": "UTF-8",
                }},
            }},
        )
    except (ClientError, NoCredentialsError) as error:
        if isinstance(error, NoCredentialsError) or (
            400 <= error.response["ResponseMetadata"]["HTTPStatusCode"] < 500
        ):
            client.rpc("finish_account_deletion_confirmation", {
                "request_id": request_id, "message_id": None,
            }).execute()
        raise

    logger.info("Account deletion confirmation accepted request_id=%s message_id=%s",
                request_id, message["MessageId"])
    client.rpc("finish_account_deletion_confirmation", {
        "request_id": request_id, "message_id": message["MessageId"],
    }).execute()


def confirm_volunteer_signup(submission_id: str, *, account_linked: bool = False) -> None:
    sender_variable = "VOLUNTEER_ACCOUNT_CONFIRMATION_FROM" if account_linked else "VOLUNTEER_CONFIRMATION_FROM"
    sender = os.getenv(sender_variable, "").strip()
    if not sender:
        return
    try:
        send_volunteer_confirmation(submission_id, sender)
    except Exception as error:
        logger.error("Volunteer confirmation failed submission_id=%s error=%s",
                     submission_id, type(error).__name__)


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

    entry = claimed[0]
    email = entry["contact"].get("email")
    if not valid_signup_email(email):
        signup.update({"volunteer_confirmation": "pending"}).eq(
            "volunteer_submission_id", submission_id
        ).execute()
        return
    recipient = email.strip()
    update_instructions = (
        f"View or update your volunteer signup:\n{VOLUNTEER_SIGNUP_URL}"
        if entry.get("volunteer_account_sub")
        else f"You can visit the volunteer page here:\n{VOLUNTEER_SIGNUP_URL}\n"
             "If you signed up without an account, reply to this email to request changes."
    )
    try:
        message = volunteer_email_client().send_email(
            FromEmailAddress=sender,
            Destination={"ToAddresses": [recipient]},
            Content={"Simple": {
                "Subject": {"Data": "We received your Nerd Fest Expo volunteer request", "Charset": "UTF-8"},
                "Body": {"Text": {
                    "Data": (
                        "Thanks for sending a request to volunteer at Nerd Fest Expo!\n\n"
                        "We’ll review your request and expect to get back to you within 72 hours.\n\n"
                        f"{update_instructions}\n\n"
                        "Thanks,\nThe Nerd Fest Expo team"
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
    record_volunteer_email(
        submission_id, "volunteer_signup_confirmation", recipient, message["MessageId"]
    )


def use_ses_configuration_set(params, **_):
    # The set is tagged project=nerdfest so HOMELAB's nerdfest budget sees SES spend.
    name = os.getenv("SES_CONFIGURATION_SET", "").strip()
    if name:
        params.setdefault("ConfigurationSetName", name)


@lru_cache(maxsize=1)
def volunteer_email_client():
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "sesv2",
        config=Config(
            connect_timeout=3,
            read_timeout=5,
            retries={"total_max_attempts": 1},
        ),
    )
    client.meta.events.register("provide-client-params.sesv2.SendEmail", use_ses_configuration_set)
    return client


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
        "Tri-Force Challenge"
        if role in ("volunteer-triforce-challenge", "volunteer-cosplay-challenge")
        else role.removeprefix("volunteer-").replace("-", " ").title()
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
