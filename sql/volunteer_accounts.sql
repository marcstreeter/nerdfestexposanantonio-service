alter table public.rsvp
    add column if not exists volunteer_account_sub uuid,
    add column if not exists volunteer_account_request_id uuid;

create unique index if not exists rsvp_volunteer_account_request_idx
    on public.rsvp (volunteer_account_sub, volunteer_account_request_id);

create index if not exists rsvp_volunteer_account_signups_idx
    on public.rsvp (volunteer_account_sub, created_at desc, id desc)
    where volunteer_account_sub is not null;

create table if not exists public.volunteer_profiles (
    account_sub uuid primary key,
    email text not null check (char_length(email) between 1 and 254)
);

alter table public.volunteer_profiles enable row level security;
revoke all on public.volunteer_profiles from anon, authenticated;
grant select, insert on public.volunteer_profiles to service_role;
