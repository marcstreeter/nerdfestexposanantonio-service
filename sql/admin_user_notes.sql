create table if not exists public.admin_user_notes (
    account_subject text primary key check (char_length(account_subject) between 1 and 255),
    pseudonym text not null default '' check (char_length(pseudonym) <= 100),
    notes text not null default '' check (char_length(notes) <= 4000)
);

alter table public.admin_user_notes enable row level security;
revoke all on public.admin_user_notes from public, anon, authenticated;
grant select, insert, update on public.admin_user_notes to service_role;
