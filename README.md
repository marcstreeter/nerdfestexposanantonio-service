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
    - AWS_LAMBDA_REGION // ex: us-west-2
    - SUPABASE_KEY // ex: eySuperL0ngKeY4U.Ev2nL0Ng3rSTuFF.Ok_that1z@ll
    - SUPABASE_URL // ex: https://yxeboogwqtadffzmiozm.supabase.co
  - Repository variables set on the following:
    - AWS_LAMBDA_FUNCTION_NAME // ex: nerdfestexpo-sanantonio-rsvp; `mise run aws:setup` creates the Lambda if it doesn't exist
    - VOLUNTEER_ACCOUNT_CONFIRMATION_FROM // the verified SES address that sends volunteer confirmations
    - VOLUNTEER_EMAIL_ADDRESS // the organizer address that receives signup notices
    - SES_IDENTITIES, IAM_ROLES // see [AWS cost tags](#aws-cost-tags)
  - `mise run aws:settings` shows and edits these variables. Setup asks for any that are missing.

## Signup storage

For a new Supabase project, apply the [RSVP schema](sql/rsvp.sql) first.
Apply the [volunteer submission migration](sql/volunteer_notifications.sql) and
use the server-side Supabase service role key for the Lambda. Deploy the Lambda
before the site. The site defaults to the existing API Gateway endpoint.
Set `PUBLIC_RSVP_ENDPOINT` at build time to use a different endpoint.

Review attendee and volunteer signups in Supabase. Remove both RSVP and event
alert rows manually after the event.

## Volunteer signup emails

Every volunteer signup emails the organizer (the `VOLUNTEER_EMAIL_ADDRESS`
GitHub Actions variable, passed to the Lambda at deploy) through Amazon SES. A signup whose email isn't sent answers 503
so the site can retry it. `VolunteerEmailsAreRequiredTests` in
`src/main_test.py` guards this, and the deploy waits for the tests.

1. Verify the organizer address in Amazon SES in the Lambda's region. It sends
   and receives the organizer notice. `mise run aws:setup` creates every
   identity in `SES_IDENTITIES`, and SES emails each one a verification link.
2. `mise run aws:setup` grants the Lambda execution role `ses:SendEmail` for both
   senders: the organizer notice only to the organizer, and the confirmation to
   any volunteer.
3. Apply the email history and volunteer signup SQL in [README.db.md](README.db.md)
   before deploying.
4. Set the GitHub Actions repository variable `VOLUNTEER_ACCOUNT_CONFIRMATION_FROM`
   to the verified SES address. The deploy workflow passes it to Lambda.
   Enable [SES production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html)
   in the Lambda region to reach unverified addresses.

Confirmations thank volunteers for their request, give a 72-hour response
estimate, and link to the saved volunteer signup. The public site uses account-linked signups. Phone-only signups still notify
the organizer. The legacy guest API has a separate sender setting
(`VOLUNTEER_CONFIRMATION_FROM`), which production leaves unset.

After a signed-in user deletes their account from Settings, Lambda uses the same
sender to confirm the completed deletion by email. Delivery errors are logged in
CloudWatch, and the site still signs the user out after the account is deleted.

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
| `mise run general:nuke` | Delete every Nerd Fest resource, including the Supabase project (see [Nuke](#nuke-everything)) |
| `mise run aws:setup` | Create the missing AWS resources: Lambda role and policies, log group, Lambda, HTTP API, SES identities |
| `mise run aws:settings` | View and edit the AWS settings kept as GitHub Actions variables |
| `mise run deploy` | Deploy the Lambda, then the site, from `main` and wait for both |
| `mise run supabase:setup` | Select or create a project and save its Lambda connection settings |
| `mise run cognito:setup` | Create the Cognito Essentials pool, managed login domain, and public app client |
| `mise run google:setup` | Guide Google OAuth setup and enable it in Cognito |
| `mise run facebook:setup` | Walk through Meta app setup and enable Facebook in Cognito |
| `mise run ses:setup` | Create the tagged SES configuration set, point the Lambda at it, and offer a deploy |
| `mise run aws:tags:apply` | Tag Nerd Fest's AWS resources with `project=nerdfest` where missing |
| `mise run aws:tags:check` | List Nerd Fest's AWS resources and fail if any lacks `project=nerdfest` (read-only) |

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
hosted domain, and provider registrations. It also deletes the `nerdfest` SES
configuration set and the Lambda role's `NerdfestSesConfigurationSet` policy, so
Lambda email fails until setup recreates them. It removes matching Cognito and
`SES_CONFIGURATION_SET` variables from the GitHub repos and clears the pool and
client IDs in `.env`. The Supabase
project and credentials, Google and Meta apps, and deployed site and Lambda are
retained. Redeploy the site and service after provisioning a replacement pool.

### Nuke everything

Teardown resets one event and keeps the project. `mise run general:nuke` removes
the whole project so nothing keeps running or costing money:

- every AWS resource that setup knows about and that carries `project=nerdfest`:
  the Cognito pool, HTTP API, Lambda, its log group, the Lambda and leftover IAM
  roles with their customer-managed policies, the SES configuration set, and
  every identity in `SES_IDENTITIES`
- the Supabase project, with all signups and profiles
- the Nerd Fest GitHub Actions variables in both repos and the Supabase secrets
- the Supabase and Cognito IDs in `.env`

It lists everything first and deletes nothing until you type `nuke nerdfest`.
The tag is the safety check: anything without `project=nerdfest` is listed as
kept, never deleted, so run `mise run aws:tags:apply` first if you want it gone.
It also lists any other resource tagged `project=nerdfest` in any region that it
can't delete itself. The CI's AWS keys, the Google OAuth client and the Meta app
are kept.

To rebuild afterwards, run `mise run general:setup` and then `mise run deploy`.
Setup asks again for the settings nuke removed, creates the AWS resources, and
saves the new API address as `PUBLIC_RSVP_ENDPOINT` in the site repo. SES emails
each address identity a verification link, and a domain identity needs the DKIM
records setup prints.

## AWS cost tags

Nerd Fest shares its AWS account with other projects. Every Nerd Fest resource
carries the cost-allocation tag `project=nerdfest`, with exactly that lowercase
key and value. The `nerdfest` AWS budget filters on it.

The budget lives in the HOMELAB repo, not here. `mise run aws_spend_guard`
manages it, and `BUDGET_NERDFEST_USD` in HOMELAB's `.env` sets its monthly cap.
At 0, the default, any tagged spend sends an alert. Don't create or change AWS
Budgets from this repo.

### What setup tags

`mise run aws:setup`, which `general:setup` also runs, creates any missing
resource with the tag already on it. Existing resources are left as they are,
apart from the Lambda role's inline policies, which are rewritten when they
differ from what the service needs. It shows what it will create and asks first.

`mise run general:setup` runs the tagging after Cognito, and every rerun tags
anything new or untagged. `mise run aws:tags:apply` does the same on its own.
`mise run cognito:setup` creates new pools with the tag and adds it to an
existing pool. Tagging only adds `project`, so other tags such as
`volunteer-setup-domain` are kept.

The resources are found from GitHub Actions variables in this repo, so every
machine sees the same list. Nothing for tagging lives in `.env`.

- `AWS_LAMBDA_FUNCTION_NAME` names the service Lambda. From it, the task finds
  the execution role and its customer-managed policies, the log group, and
  every HTTP API and stage that routes to the function. The deploy workflow
  also uses this variable.
- `PUBLIC_COGNITO_ISSUER` gives the region and the volunteer pool. While Cognito
  setup is running, the new pool in `.env` is used instead.
- `SES_IDENTITIES` lists every SES identity Nerd Fest owns in that region,
  separated by spaces.
- `IAM_ROLES` optionally lists other Nerd Fest IAM roles, such as roles left
  behind by earlier Lambda functions. They're free, but every Nerd Fest resource
  is tagged anyway. Set it with `gh variable set IAM_ROLES`.
- The `nerdfest` SES configuration set is included once `mise run ses:setup`
  creates it.

The tasks read the variables with the GitHub CLI, so run `gh auth login` first.
Setup asks for a missing Lambda name or SES identities and saves them as variables. Run `mise run aws:tags:check`
after setup. It makes no changes. It exits non-zero if any resource is
missing, untagged, or tagged with another value.

New AWS tags take up to 24 hours to show in Billing. HOMELAB has already
activated `project` as a cost-allocation tag. Spend from before a resource was
tagged stays untagged.

### SES

SES charges for each message sent, and AWS doesn't document whether identity
tags carry those charges. Setup tags the identities and also sends through a
configuration set tagged `project=nerdfest`:

1. Run `mise run ses:setup` or choose it in `general:setup`. It creates the
   `nerdfest` configuration set with the tag and adds the inline policy
   `NerdfestSesConfigurationSet` to the Lambda role. That policy allows
   `ses:SendEmail` on the set. The existing identity policies still limit the
   sender and recipients.
2. Set the GitHub Actions variable `SES_CONFIGURATION_SET=nerdfest` in this repo
   (setup offers to), then redeploy. The Lambda sends through the set only when
   that variable is deployed, so the role policy must come first.

Check Cost Explorer a day after the first sends: filter by tag
`project=nerdfest`, then group by service. If SES spend still shows as untagged,
it is visible only in the account-wide budget.

### What the budget can and can't see

| Service | Tagged resource | Seen by the `nerdfest` budget |
| --- | --- | --- |
| Lambda | Function | Yes: requests and duration |
| API Gateway (HTTP API) | API and `$default` stage | Yes. API Gateway allocates cost by stage tags. |
| Cognito | User pool | Yes: monthly active users above the free tier |
| CloudWatch Logs | Lambda log group | Yes: ingestion and storage |
| SES | Identities and the `nerdfest` configuration set | Unconfirmed (see above) |
| IAM | Lambda execution role | IAM has no charges. The tag is for inventory only. |
| Data transfer, tax, support, and other account-level charges | none | No. These show only in the account-wide budget. |

The site deploys to GitHub Pages and has no AWS resources.

CI deploys the Lambda with the IAM user named by the `AWS_ACCESS_KEY_ID`
secret. HOMELAB decides whether that user is blocked at Nerd Fest's cap, so
this repo doesn't tag or change it.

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
