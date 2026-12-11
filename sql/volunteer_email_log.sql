-- Apply after volunteer_notifications.sql.
begin;

create table if not exists public.volunteer_email_log (
    volunteer_submission_id uuid not null,
    purpose text not null check (purpose in ('organizer_signup_notice', 'volunteer_signup_confirmation')),
    recipient_email text not null,
    cognito_subject uuid,
    sent_at timestamptz not null default now(),
    ses_message_id text not null unique,
    primary key (volunteer_submission_id, purpose)
);

create index if not exists volunteer_email_log_account_idx
    on public.volunteer_email_log (cognito_subject, sent_at desc);

alter table public.volunteer_email_log enable row level security;
revoke all on public.volunteer_email_log from public, anon, authenticated, service_role;
grant select, insert on public.volunteer_email_log to service_role;

create or replace function public.record_volunteer_email(
    submission_id uuid, email_purpose text, recipient text, message_id text
) returns void
language plpgsql
set search_path = ''
as $$
declare
    account_subject uuid;
begin
    if email_purpose = 'organizer_signup_notice' then
        update public.rsvp set volunteer_notification = 'sent'
        where volunteer_submission_id = submission_id and volunteer_notification = 'sending'
        returning volunteer_account_sub into account_subject;
    elsif email_purpose = 'volunteer_signup_confirmation' then
        update public.rsvp set volunteer_confirmation = 'sent'
        where volunteer_submission_id = submission_id and volunteer_confirmation = 'sending'
        returning volunteer_account_sub into account_subject;
    else
        raise exception 'Unknown volunteer email purpose';
    end if;

    if not found then
        if exists (
            select from public.volunteer_email_log
            where volunteer_submission_id = submission_id and purpose = email_purpose
                and ses_message_id = message_id
        ) then
            return;
        end if;
        raise exception 'Volunteer email has no matching send in progress';
    end if;

    insert into public.volunteer_email_log (
        volunteer_submission_id, purpose, recipient_email, cognito_subject, ses_message_id
    ) values (submission_id, email_purpose, recipient, account_subject, message_id);
end;
$$;

revoke all on function public.record_volunteer_email(uuid, text, text, text)
    from public, anon, authenticated;
grant execute on function public.record_volunteer_email(uuid, text, text, text) to service_role;

commit;
