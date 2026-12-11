-- Retain a digest of the deleted subject to block writes from outstanding tokens.
create table if not exists public.deleted_volunteer_accounts (
    subject_digest bytea primary key
);
alter table public.deleted_volunteer_accounts enable row level security;
revoke all on public.deleted_volunteer_accounts from public, anon, authenticated, service_role;

create or replace function public.guard_deleted_volunteer_account()
returns trigger
language plpgsql security definer
set search_path = ''
as $$
declare
    subject text := to_jsonb(new)->>tg_argv[0];
begin
    if subject is null then
        return new;
    end if;
    perform pg_advisory_xact_lock(hashtextextended(subject, 0));
    if exists (
        select from public.deleted_volunteer_accounts
        where subject_digest = sha256(convert_to(subject, 'UTF8'))
    ) then
        raise exception 'Volunteer account has been deleted';
    end if;
    return new;
end;
$$;

revoke all on function public.guard_deleted_volunteer_account() from public, anon, authenticated;

create or replace trigger guard_deleted_volunteer_rsvp
before insert or update on public.rsvp
for each row execute function public.guard_deleted_volunteer_account('volunteer_account_sub');

create or replace trigger guard_deleted_volunteer_profile
before insert or update on public.volunteer_profiles
for each row execute function public.guard_deleted_volunteer_account('account_sub');

create or replace trigger guard_deleted_volunteer_notes
before insert or update on public.admin_user_notes
for each row execute function public.guard_deleted_volunteer_account('account_subject');

create or replace function public.delete_volunteer_account(target_subject uuid)
returns void
language plpgsql security definer
set search_path = ''
as $$
begin
    perform pg_advisory_xact_lock(hashtextextended(target_subject::text, 0));
    insert into public.deleted_volunteer_accounts
    values (sha256(convert_to(target_subject::text, 'UTF8'))) on conflict do nothing;

    delete from public.volunteer_email_log where cognito_subject = target_subject;
    delete from public.rsvp where volunteer_account_sub = target_subject;
    delete from public.volunteer_profiles where account_sub = target_subject;
    delete from public.admin_user_notes where account_subject = target_subject::text;
end;
$$;

revoke all on function public.delete_volunteer_account(uuid) from public, anon, authenticated;
grant execute on function public.delete_volunteer_account(uuid) to service_role;
