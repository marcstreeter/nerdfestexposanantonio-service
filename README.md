# nerdfestexposanantonio-service

## dev set up

The following environment is expected:

- Docker (with kubernetes enabled)
- Tilt
- VSCode (for debugging)
- `.env` file is populated with required supabase details

## prod set up

The following environment is expected:

- AWS Account with:
  - Lambda function created (name used in Github Repository secrets)
- Supabase account with:
  - schema created as is shown in [README.db.md](README.db.md)
- Github:
  - Actions Permissions must be enabled (e.g "Allow all actions and reusable workflows")
  - Repository secrets set on the following:
    - AWS_ACCESS_KEY_ID
    - AWS_SECRET_ACCESS_KEY
    - AWS_LAMBDA_FUNCTION_NAME // ex: nerdfestexpo-sanantonio-rsvp, should match the name of the lambda created earlier
    - AWS_LAMBDA_REGION // ex: us-west-2
    - SUPABASE_KEY // ex: eySuperL0ngKeY4U.Ev2nL0Ng3rSTuFF.Ok_that1z@ll
    - SUPABASE_URL // ex: https://yxeboogwqtadffzmiozm.supabase.co

## Signup storage

For a new Supabase project, apply the [RSVP schema](sql/rsvp.sql) first.
Apply the [volunteer submission migration](sql/volunteer_notifications.sql) and
use the server-side Supabase service role key for the Lambda. Deploy the Lambda
before the site. The site defaults to the existing API Gateway endpoint.
Set `PUBLIC_RSVP_ENDPOINT` at build time to use a different endpoint.

Review attendee and volunteer signups in Supabase. Remove both RSVP and event
alert rows manually after the event.

## Volunteer signup emails

Every volunteer signup emails the organizer (`VOLUNTEER_EMAIL_ADDRESS` in
`src/main.py`) through Amazon SES. A signup whose email isn't sent answers 503
so the site can retry it. `VolunteerEmailsAreRequiredTests` in
`src/main_test.py` guards this, and the deploy waits for the tests.

1. Verify `marc.alan.streeter@gmail.com` in Amazon SES in the Lambda's region.
   It is both the sender and the recipient.
2. Grant the Lambda execution role `ses:SendEmail` scoped to that sender and
   recipient (the role's `VolunteerSignupEmail` inline policy). Keep the Lambda
   timeout at 20 seconds to allow for the Supabase requests and the email call.

Confirmation emails to volunteers are optional. Set `VOLUNTEER_CONFIRMATION_FROM`
on the Lambda to a verified SES address, grant `ses:SendEmail` for that sender to
any recipient, and request
[SES production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html)
to reach unverified addresses. The deploy workflow currently sets the Lambda's
environment to the Supabase variables only, so add it there too.

The organizer email includes a formatted summary, the signup reference, and
links to the CloudWatch log stream and log group.

The signup dialog reads its rotating messages from `SIGNUP_PROGRESS_MESSAGES`
in `src/main.py`. Update the list and deploy the Lambda to change the phrases.

## Testing

Call the lambda service with commandline locally:

```commandline
curl "http://localhost:18080/2015-03-31/functions/function/invocations" -d '{"rsvp_name":"SomeName","rsvp_total":4}'
```

Call the lambda service with commandline in production:

```commandline
curl "https://bivqb6ix45.execute-api.us-west-2.amazonaws.com/nerdfest-satx-rsvp" -d '{"rsvp_name":"SomeName","rsvp_total":4}'
```

Call the lambda service from the `requests.rest` from within PyCharm

## Volunteer accounts

1. Run `mise run cognito:setup` or `mise run general:setup`. Register the site's shared callback URL for sign-in and sign-out. Use `https://nerdfestexpo.com/callback` in production and `http://localhost:3000/callback` for local development. Include the site's base path if it is deployed under one.
2. Apply any remaining [Supabase migrations](README.db.md).
3. Add the printed `PUBLIC_COGNITO_ISSUER` and `PUBLIC_COGNITO_CLIENT_ID` as GitHub Actions variables in the [service](https://github.com/marcstreeter/nerdfestexposanantonio-service/settings/variables/actions) and [site](https://github.com/marcstreeter/nerdfestexposanantonio/settings/variables/actions) repos. For a local Astro build, set them in the site's `.env`. Keep the issuer stable because profiles and signups are keyed by the Cognito subject.
4. In [API Gateway](https://console.aws.amazon.com/apigateway/main/apis), confirm CORS allows the site origin, `POST`, and the `Authorization` and `Content-Type` headers. Deploy the [Lambda](.github/workflows/deploy.yml) before the [site](https://github.com/marcstreeter/nerdfestexposanantonio/actions).
5. Create a test account, submit the volunteer form, and verify the registration appears under **My Volunteer Signups** after signing out and back in.

Cognito email verification is available for native signups. If a social provider omits email, the site collects it before accepting a volunteer registration. See the [social sign-in guide](README.initialized.md) to add Google or Facebook.

## Setup tasks

Start with the [three-step setup guide](README.initialized.md). Run these from the service repo. Setup previews configured values with only their first three characters. Press Enter to skip or type `u` to update.

| Task | What it configures |
| --- | --- |
| `mise run general:login` | Offer AWS, Google Cloud, and Supabase CLI sign-in |
| `mise run general:setup` | Cognito with optional Supabase, Google, Facebook, and deployment |
| `mise run general:teardown` | Archive the Supabase schema and remove volunteer sign-in resources |
| `mise run supabase:setup` | Select or create a project and save its Lambda connection settings |
| `mise run cognito:setup` | Create the Cognito Essentials pool, managed login domain, and public app client |
| `mise run google:setup` | Guide Google OAuth setup and enable it in Cognito |
| `mise run facebook:setup` | Walk through Meta app setup and enable Facebook in Cognito |

Selected steps check their CLI login. If a check fails, sign in from another terminal, then choose **Retry**, **Skip**, or **Quit**. Skipped steps make no login checks.

- AWS uses `mise run aws:login -- --region <region>`.
- Supabase uses `mise run supabase:login`.
- Google Cloud uses `mise run google:login`.

New pools use managed login with the Review B skyline in both color modes.
Existing pool tiers, active login versions, and custom background images are preserved.

### Tear down volunteer sign-in

Run `mise run general:teardown` from the service repo with AWS, Supabase, and
GitHub CLI access. Review the targets and enter the Supabase project ref to
confirm. Use this only for a dedicated event database because the task archives
the entire `public` schema. It adds a UTC RFC 3339 timestamp with whole-second
precision, for example `"public_archived_2026-12-05T22:15:30Z"`. Quote the schema
name in SQL. The task blocks writes to archived tables and creates an empty
`public` schema for the next setup. A retry can reuse the existing archive.
If the timestamped name already exists, the rename fails and preserves both
schemas.

The task permanently deletes the Cognito pool and its user accounts, app clients,
hosted domain, and provider registrations. It removes matching Cognito variables
from both GitHub repos and clears the pool and client IDs in `.env`. The Supabase
project and credentials, Google and Meta apps, and deployed site and Lambda are
retained. Redeploy the site and service after provisioning a replacement pool.

## Volunteer administration

Apply [the volunteer admin migration](sql/volunteer_admin.sql) in Supabase after
the account and notification migrations. Deploy the Lambda and site with their
existing Cognito configuration.

From this service repository, use the configured `COGNITO_USER_POOL_ID` and
AWS CLI credentials to grant access:

```sh
mise run cognito:grant
```

Choose **Admin** or **Volunteer**, then select one or more accounts by number.
The task lists enabled users with verified emails from the configured Cognito
pool. Each person must first sign in through their chosen provider. The task
rechecks the selected accounts before adding them to the chosen group. Users sign out and back in to pick up the group in
their tokens. The navigation shows **Volunteer Admin** for members of the
Admin group. Removing membership in
Cognito takes effect as new tokens are issued or existing access tokens expire.

Use the email and phone links in the queue to contact each volunteer directly.
Verification, contact, admission, and notes are saved per signup and visible
to organizers with admin access.

### Admin user directory

The Users page reads confirmed and federated accounts from the Cognito pool
configured by `COGNITO_ISSUER`. It shows the effective group label and whether
the user has an account-linked volunteer signup. An Attendee has neither the
`admin` nor the `volunteer` group. The directory preserves other Cognito groups
when changing a role, and the current administrator's role is read-only.

Before deploying the directory, grant the Lambda execution role the following
actions scoped to the volunteer user pool ARN. See the
[Cognito service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_cognito-idp.html).

- `cognito-idp:ListUsers`, `cognito-idp:AdminListGroupsForUser`, and `cognito-idp:AdminGetUser`
- `cognito-idp:AdminAddUserToGroup`, `cognito-idp:AdminRemoveUserFromGroup`, and `cognito-idp:CreateGroup`
- `cognito-idp:AdminDisableUser` and `cognito-idp:AdminDeleteUser` for account deletion

Role changes appear in newly issued access tokens. Users can sign out and back
in to refresh their permissions.

### Facebook data deletion callback

After applying the Facebook deletion migration and deploying both repositories,
set the service repository's `FACEBOOK_APP_SECRET` Actions secret to the app
secret from Meta App Settings → Basic. Deploy the Lambda after setting it.

In Meta App Settings → Basic → User data deletion, select **Data deletion
callback URL** and use the RSVP API endpoint with
`?callback=facebook-data-deletion` appended. Nerd Fest Expo's endpoint is
`https://bivqb6ix45.execute-api.us-west-2.amazonaws.com/nerdfest-satx-rsvp?callback=facebook-data-deletion`.

Valid signed requests enter Admin → Deletion requests with the app-scoped
Facebook ID. Match that ID to the Facebook identity in Cognito before deleting
the account through Admin → Users, then record the outcome. Meta gets a
confirmation code and a status link that shows the outcome and any refusal
reason. Keep personal information and internal notes out of refusal reasons.
