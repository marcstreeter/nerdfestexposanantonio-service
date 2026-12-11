-- Apply after account_deletion_requests.sql and volunteer_email_log.sql.
begin;

alter table public.account_deletion_requests
    add column if not exists confirmation_state text
        check (confirmation_state in ('pending', 'sending', 'sent'));

alter table public.volunteer_email_log
    drop constraint if exists volunteer_email_log_pkey,
    drop constraint if exists volunteer_email_log_purpose_check,
    drop constraint if exists volunteer_email_log_source_check,
    add column if not exists id bigint generated always as identity,
    add column if not exists account_deletion_request_id bigint,
    alter column volunteer_submission_id drop not null,
    add primary key (id),
    add constraint volunteer_email_log_source_check check (
        (purpose in ('organizer_signup_notice', 'volunteer_signup_confirmation')
            and volunteer_submission_id is not null and account_deletion_request_id is null)
        or (purpose = 'account_deletion_request_confirmation'
            and account_deletion_request_id is not null and volunteer_submission_id is null)
    );

create unique index if not exists volunteer_email_log_submission_purpose_idx
    on public.volunteer_email_log (volunteer_submission_id, purpose);
create unique index if not exists volunteer_email_log_deletion_request_idx
    on public.volunteer_email_log (account_deletion_request_id)
    where account_deletion_request_id is not null;

create or replace function public.request_account_deletion_with_confirmation(request_email text)
returns bigint
language sql security definer
set search_path = ''
as $$
    insert into public.account_deletion_requests as requests (email, confirmation_state)
    values (lower(btrim(request_email)), 'sending')
    on conflict (email) where status = 'pending' do update
        set confirmation_state = 'sending'
        where requests.confirmation_state = 'pending'
    returning id;
$$;

create or replace function public.finish_account_deletion_confirmation(request_id bigint, message_id text)
returns void
language plpgsql security definer
set search_path = ''
as $$
declare
    recipient text;
begin
    update public.account_deletion_requests
    set confirmation_state = case when message_id is null then 'pending' else 'sent' end
    where id = request_id and confirmation_state = 'sending'
    returning email into recipient;

    if not found then
        if exists (
            select from public.volunteer_email_log
            where account_deletion_request_id = request_id and ses_message_id = message_id
        ) then
            return;
        end if;
        raise exception 'Account deletion confirmation has no matching send in progress';
    end if;

    if message_id is not null then
        insert into public.volunteer_email_log (
            account_deletion_request_id, purpose, recipient_email, ses_message_id
        ) values (request_id, 'account_deletion_request_confirmation', recipient, message_id);
    end if;
end;
$$;

revoke all on function public.request_account_deletion_with_confirmation(text)
    from public, anon, authenticated;
revoke all on function public.finish_account_deletion_confirmation(bigint, text)
    from public, anon, authenticated;
grant execute on function public.request_account_deletion_with_confirmation(text) to service_role;
grant execute on function public.finish_account_deletion_confirmation(bigint, text) to service_role;

commit;
