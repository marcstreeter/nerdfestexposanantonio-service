alter table public.account_deletion_requests
    alter column email drop not null,
    add column if not exists facebook_user_id text,
    add column if not exists facebook_request_digest text unique,
    add column if not exists facebook_confirmation text unique;

alter table public.account_deletion_requests
    drop constraint if exists account_deletion_request_identity,
    add constraint account_deletion_request_identity check (
        (email is not null and facebook_user_id is null and facebook_request_digest is null and facebook_confirmation is null)
        or
        (email is null and facebook_user_id is not null and facebook_request_digest is not null and facebook_confirmation is not null)
    );

create or replace function public.request_facebook_data_deletion(facebook_id text, request_digest text)
returns text
language sql security definer
set search_path = ''
as $$
    insert into public.account_deletion_requests as requests
        (facebook_user_id, facebook_request_digest, facebook_confirmation)
    values (facebook_id, request_digest, replace(gen_random_uuid()::text, '-', ''))
    on conflict (facebook_request_digest)
    do update set facebook_request_digest = excluded.facebook_request_digest
    returning requests.facebook_confirmation;
$$;

revoke all on function public.request_facebook_data_deletion(text, text) from public, anon, authenticated;
grant execute on function public.request_facebook_data_deletion(text, text) to service_role;
