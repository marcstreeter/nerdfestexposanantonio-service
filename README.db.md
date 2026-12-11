# Supabase schema

Use the [initialization guide](README.initialized.md) to select a Supabase project and save its URL and server key to the service’s `.env`. The setup tasks leave schema changes to the steps below.

## Apply migrations

In the project’s SQL Editor, apply the relevant files in order before deploying
the Lambda. Open your project from the [Supabase dashboard](https://supabase.com/dashboard/projects).

| File | When to apply |
| --- | --- |
| [rsvp.sql](sql/rsvp.sql) | Start here for a new database. |
| [rsvp_privacy.sql](sql/rsvp_privacy.sql) | Apply to older databases so `whoami` can contain only a browser UUID or be empty. |
| [volunteer_notifications.sql](sql/volunteer_notifications.sql) | Enable retry deduplication for volunteer submissions. |
| [volunteer_accounts.sql](sql/volunteer_accounts.sql) | Enable account-linked volunteer profiles and registrations. |
| [volunteer_signup_details.sql](sql/volunteer_signup_details.sql) | Add shared contact details and enable editing the latest account signup. |
| [volunteer_admin.sql](sql/volunteer_admin.sql) | Add the private volunteer review queue and admin notes. Apply after the account and notification scripts. |
| [admin_user_notes.sql](sql/admin_user_notes.sql) | Enable internal pseudonyms and notes for the Admin Users directory. |
| [volunteer_email_log.sql](sql/volunteer_email_log.sql) | Record SES-accepted organizer notices and volunteer confirmations. Apply after the notification script. |
| [volunteer_account_deletion.sql](sql/volunteer_account_deletion.sql) | Enable permanent deletion of account-linked volunteer records. Apply after the admin notes, volunteer review, and volunteer email log tables. |
| [account_deletion_requests.sql](sql/account_deletion_requests.sql) | Store public deletion requests and their admin-only resolution history. |
| [account_deletion_confirmation.sql](sql/account_deletion_confirmation.sql) | Record deletion request confirmation emails in the same private email log. Apply after the deletion request and email log scripts. |
| [event_alerts.sql](sql/event_alerts.sql) | Apply before enabling event alert opt-ins. |

_Still finding a good place for documenting this_

Much of the work that this service provides is database entries into remote database (supabase in this case).


## Considerations - Supabase
Given supabase's free tier the problem that remains is that data stored and not used is only allowed to live for limited time. After a period it will be disabled/erased.  Calls to it will come back in error and you'll need to log back in and re-enable.


## Initial Setup

The database is currently being set up like so:


```
# SUPABASE INSERT QUERY
# CREATE TABLE public.rsvp (
#     id serial PRIMARY KEY,
#     created_at timestamp DEFAULT NOW() NOT NULL,  -- Automatically adds the current timestamp
#     uuid uuid DEFAULT gen_random_uuid() NOT NULL, -- Unique public identifier for each RSVP, generated automatically
#     name varchar(100) NOT NULL,  -- Small string (100 characters), required, main person making the reservation
#     contact jsonb NOT NULL CHECK (
#         jsonb_typeof(contact) = 'object' AND (
#             (contact ? 'email' AND contact->>'email' IS NOT NULL AND contact->>'email' <> '') OR
#             (contact ? 'phone' AND contact->>'phone' IS NOT NULL AND contact->>'phone' <> '') OR
#             (contact ? 'discord' AND contact->>'discord' IS NOT NULL AND contact->>'discord' <> '') OR
#             (contact ? 'facebook' AND contact->>'facebook' IS NOT NULL AND contact->>'facebook' <> '') OR
#             (contact ? 'instagram' AND contact->>'instagram' IS NOT NULL AND contact->>'instagram' <> '') OR
#             (contact ? 'linkedin' AND contact->>'linkedin' IS NOT NULL AND contact->>'linkedin' <> '') OR
#             (contact ? 'whatsapp' AND contact->>'whatsapp' IS NOT NULL AND contact->>'whatsapp' <> '') OR
#             (contact ? 'x' AND contact->>'x' IS NOT NULL AND contact->>'x' <> '')
#         )
#     ),  -- JSON object, required, must include at least one of the contact types
#     total smallint NOT NULL CHECK (total >= 1 AND total <= 5),  -- Small integer, required, limits attendees to a max of 5
#     interests jsonb,  -- JSON object, optional, stores interests in events
#     network jsonb,    -- JSON object, optional, records who/what told the person about the event
#     whoami jsonb NOT NULL CHECK (jsonb_typeof(whoami) = 'object')
# );
#
# Environment Variables:
#   AWS_LAMBDA_FUNCTION_VERSION = '$LATEST'
#   AWS_EXECUTION_ENV = 'AWS_Lambda_python3.12'
#   AWS_DEFAULT_REGION = 'us-west-2'
#   AWS_LAMBDA_LOG_STREAM_NAME = <...>
#   AWS_REGION = 'us-west-2'
#   PWD = '/var/task'
#   _HANDLER = 'main.lambda_handler'
#   SUPABASE_URL = <...>
#   TZ = ':UTC'
#   LAMBDA_TASK_ROOT = '/var/task'
#   LANG = 'en_US.UTF-8'
#   AWS_SECRET_ACCESS_KEY = <...>
#   AWS_LAMBDA_LOG_GROUP_NAME = '/aws/lambda/nerdfestexpo-sanantonio-rsvp'
#   AWS_LAMBDA_RUNTIME_API = '169.254.100.1:9001'
#   AWS_LAMBDA_FUNCTION_MEMORY_SIZE = '128'
#   LAMBDA_RUNTIME_DIR = '/var/runtime'
#   _AWS_XRAY_DAEMON_ADDRESS = '169.254.100.1'
#   AWS_XRAY_DAEMON_ADDRESS = '169.254.100.1:2000'
#   SHLVL = '0'
#   AWS_ACCESS_KEY_ID = <...>
#   SUPABASE_KEY = <...>
#   LD_LIBRARY_PATH = '/var/lang/lib:/lib64:/usr/lib64:/var/runtime:/var/runtime/lib:/var/task:/var/task/lib:/opt/lib'
#   AWS_LAMBDA_FUNCTION_NAME = 'nerdfestexpo-sanantonio-rsvp'
#   PATH = '/var/lang/bin:/usr/local/bin:/usr/bin/:/bin:/opt/bin'
#   AWS_LAMBDA_INITIALIZATION_TYPE = 'on-demand'
#   AWS_SESSION_TOKEN = <...>
#   AWS_XRAY_CONTEXT_MISSING = 'LOG_ERROR'
#   _AWS_XRAY_DAEMON_PORT = '2000'
#   LC_CTYPE = 'C.UTF-8'
#   PYTHONPATH = '/var/runtime'
#   _X_AMZN_TRACE_ID = <...>
#
# Function Logs:
# {
#   'event': {'rsvp_name': 'poo', 'rsvp_last': 'bar', 'rsvp_interest': 'bam'},
#   'context': LambdaContext(
#     [
#       aws_request_id=<...>,
#       log_group_name=<...>,
#       log_stream_name=<...>,
#       function_name=<...>,
#       memory_limit_in_mb=128,
#       function_version=$LATEST,
#       invoked_function_arn=arn:aws:lambda:us-west-2:145172005480:function:<...>,
#       client_context=None,
#       identity=CognitoIdentity([cognito_identity_id=None,cognito_identity_pool_id=None])]
#   )
# }
```
## Event update requests

On an existing database, apply [rsvp_privacy.sql](sql/rsvp_privacy.sql) before
deploying the Lambda that drops IP and device metadata from new signup records.
The updated Lambda stores only the browser UUID in `whoami` when available,
and stores an empty object otherwise.

Apply [event_alerts.sql](sql/event_alerts.sql) in Supabase before deploying the
updated RSVP Lambda. The Lambda needs a server-side service role key. Event
requests reuse the contact on an RSVP matched by its browser UUID. They also
accept a new email or phone number when no saved contact exists for the
requested channel. One row per browser, event, and channel keeps retries
idempotent. Responses never return a saved contact or echo the request.

The endpoint stores opt-ins. Email and SMS delivery are a separate integration.
The site can point `PUBLIC_EVENT_ALERTS_ENDPOINT` at either this Lambda's API
Gateway route or a development endpoint.

## Reservation checks and volunteer signups

Apply [volunteer_notifications.sql](sql/volunteer_notifications.sql) before
deploying the Lambda. The service uses its `volunteer_submission_id` column to
deduplicate retried volunteer signups. Filter for non-null submission IDs to
find volunteer signups.

On an existing database, apply the updated
[volunteer_signup_details.sql](sql/volunteer_signup_details.sql), then apply
[volunteer_email_log.sql](sql/volunteer_email_log.sql) and reapply
[volunteer_account_deletion.sql](sql/volunteer_account_deletion.sql) before
deploying the Lambda.

Use **Table Editor → volunteer_email_log** to view email purpose, recipient,
UTC send time, Cognito subject (empty for guests), and the SES message ID.
Rows are recorded when SES accepts a message. The log starts at deployment
and access is restricted to server credentials and database administrators.
Account deletion removes the email history tied to the deleted Cognito subject.
Deletion request receipts are linked to the request ID. The public form accepts
an email address without identifying a Cognito account, so these receipts have
no Cognito subject and follow the deletion request's administrative history.
Existing requests are not sent a retroactive confirmation.

A message is claimed as `sending` before calling SES. Recording the message
and marking it `sent` share one database transaction. A definite rejection
returns the message to `pending` for a retry with the same submission ID.
An uncertain outcome stays in `sending` so a retry cannot send a duplicate.
Use the submission ID to check CloudWatch and SES before reconciling it. If
SES accepted it and CloudWatch contains its message ID, use the
`record_volunteer_email` RPC with the original recipient. Confirmation
failures leave the signup registered.

The `reservation-exists` action accepts an opaque `reservation_id` and a
`kind` of `attendee` or `volunteer`. The browser keeps the ID after signup.
The action replies with a JSON boolean and queries only the row ID.

Delete event signup and alert rows manually after the event. Review the
database backup retention separately when planning removal.

## Volunteer signup details

Apply [volunteer_signup_details.sql](sql/volunteer_signup_details.sql) after the account and notification migrations and before deploying the updated service.
