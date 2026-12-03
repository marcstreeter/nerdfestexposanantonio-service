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
