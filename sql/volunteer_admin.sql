-- Apply after volunteer_accounts.sql and volunteer_notifications.sql.
create table if not exists public.volunteer_reviews (
    signup_id bigint primary key references public.rsvp(id) on delete cascade,
    verified boolean not null default false,
    contacted boolean not null default false,
    admitted boolean not null default false,
    notes text not null default '' check (char_length(notes) <= 4000)
);

alter table public.volunteer_reviews enable row level security;
revoke all on public.volunteer_reviews from public, anon, authenticated;
grant select, insert, update on public.volunteer_reviews to service_role;

create or replace view public.admin_volunteer_signups with (security_invoker = true) as
select r.id, r.created_at, r.name, r.interests,
    jsonb_build_object(
        'email', r.contact->>'email', 'phone', r.contact->>'phone',
        'comment', r.contact->>'comment',
        'other_volunteer_role', r.contact->>'other_volunteer_role'
    ) as contact,
    coalesce(v.verified, false) as verified,
    coalesce(v.contacted, false) as contacted,
    coalesce(v.admitted, false) as admitted,
    coalesce(v.notes, '') as notes
from public.rsvp r
left join public.volunteer_reviews v on v.signup_id = r.id
where r.volunteer_account_sub is not null
    or r.volunteer_submission_id is not null
    or r.contact->>'signup_type' = 'volunteer'
    or jsonb_path_exists(r.interests, '$[*] ? (@ starts with "volunteer-")');

revoke all on public.admin_volunteer_signups from public, anon, authenticated;
grant select on public.admin_volunteer_signups to service_role;

create or replace function public.save_volunteer_review(target_id bigint, changes jsonb)
returns boolean
language sql
set search_path = ''
as $$
    with saved as (
        insert into public.volunteer_reviews as review (signup_id, verified, contacted, admitted, notes)
        select id, coalesce((changes->>'verified')::boolean, false),
            coalesce((changes->>'contacted')::boolean, false),
            coalesce((changes->>'admitted')::boolean, false),
            coalesce(changes->>'notes', '')
        from public.admin_volunteer_signups where id = target_id
        on conflict (signup_id) do update set
            verified = coalesce((changes->>'verified')::boolean, review.verified),
            contacted = coalesce((changes->>'contacted')::boolean, review.contacted),
            admitted = coalesce((changes->>'admitted')::boolean, review.admitted),
            notes = coalesce(changes->>'notes', review.notes)
        returning signup_id
    )
    select exists (select from saved);
$$;

revoke all on function public.save_volunteer_review(bigint, jsonb) from public, anon, authenticated;
grant execute on function public.save_volunteer_review(bigint, jsonb) to service_role;
