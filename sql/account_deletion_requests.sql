create table if not exists public.account_deletion_requests (
    id bigint generated always as identity primary key,
    email text not null check (char_length(email) between 1 and 254),
    requested_at timestamptz not null default now(),
    status text not null default 'pending' check (status in ('pending', 'completed', 'not_completed')),
    resolved_at timestamptz,
    resolution_message text not null default '' check (char_length(resolution_message) <= 2000),
    check ((status = 'pending') = (resolved_at is null)),
    check (status <> 'not_completed' or btrim(resolution_message) <> '')
);

create unique index if not exists account_deletion_requests_pending_email_idx
    on public.account_deletion_requests (email) where status = 'pending';

alter table public.account_deletion_requests enable row level security;
revoke all on public.account_deletion_requests from public, anon, authenticated, service_role;
grant select on public.account_deletion_requests to service_role;

create or replace function public.request_account_deletion(request_email text)
returns void
language sql security definer
set search_path = ''
as $$
    insert into public.account_deletion_requests (email)
    values (lower(btrim(request_email)))
    on conflict (email) where status = 'pending' do nothing;
$$;

create or replace function public.resolve_account_deletion_request(request_id bigint, resolution text, message text)
returns boolean
language sql security definer
set search_path = ''
as $$
    with saved as (
        update public.account_deletion_requests
        set status = resolution, resolved_at = now(), resolution_message = message
        where id = request_id and status = 'pending'
        returning id
    )
    select exists (select from saved);
$$;

revoke all on function public.request_account_deletion(text) from public, anon, authenticated;
revoke all on function public.resolve_account_deletion_request(bigint, text, text) from public, anon, authenticated;
grant execute on function public.request_account_deletion(text) to service_role;
grant execute on function public.resolve_account_deletion_request(bigint, text, text) to service_role;
