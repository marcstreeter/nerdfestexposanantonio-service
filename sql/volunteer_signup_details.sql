-- Apply after volunteer_accounts.sql and volunteer_notifications.sql.
alter table public.volunteer_profiles
    alter column email drop not null,
    add column if not exists first_name text,
    add column if not exists last_name text,
    add column if not exists phone text,
    add column if not exists event_updates text[]
        check (event_updates <@ array['email', 'sms']::text[]);

create or replace function public.volunteer_signup_details(
    subject uuid, profile_changes jsonb default null, signup_changes jsonb default null
) returns jsonb
language plpgsql
set search_path = ''
as $$
declare
    signup public.rsvp%rowtype;
    profile public.volunteer_profiles%rowtype;
    request_id uuid := (signup_changes->>'request_id')::uuid;
    contact_changes jsonb;
    signup_name text;
begin
    if profile_changes is not null then
        perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(subject::text, 0));
    end if;

    select * into signup from public.rsvp
    where volunteer_account_sub = subject
    order by created_at desc, id desc limit 1;

    -- A retry of the current submission should leave later contact edits intact.
    if profile_changes is not null and
       (request_id is null or signup.volunteer_account_request_id is distinct from request_id) then
        insert into public.volunteer_profiles (account_sub, email, first_name, last_name, phone, event_updates)
        values (subject, nullif(profile_changes->>'email', ''), profile_changes->>'first_name',
                profile_changes->>'last_name', profile_changes->>'phone',
                array(select jsonb_array_elements_text(profile_changes->'event_updates')))
        on conflict (account_sub) do update set email = excluded.email,
            first_name = excluded.first_name, last_name = excluded.last_name,
            phone = excluded.phone,
            event_updates = case when profile_changes ? 'event_updates'
                then excluded.event_updates else volunteer_profiles.event_updates end;

        signup_name := jsonb_build_object(
            'first', profile_changes->>'first_name', 'last', profile_changes->>'last_name')::text;
        contact_changes := jsonb_build_object(
            'email', profile_changes->>'email', 'phone', profile_changes->>'phone');

        if signup_changes is not null and signup.id is null then
            insert into public.rsvp (
                name, contact, total, interests, network, whoami,
                volunteer_account_sub, volunteer_account_request_id, volunteer_submission_id,
                volunteer_notification, volunteer_confirmation
            ) values (
                signup_name, (signup_changes->'contact') || contact_changes,
                1, signup_changes->'interests', signup_changes->'network', '{}'::jsonb,
                subject, request_id, gen_random_uuid(), 'pending',
                case when nullif(profile_changes->>'email', '') is not null then 'pending' end
            ) returning * into signup;
        elsif signup.id is not null then
            update public.rsvp set name = signup_name,
                contact = case when signup_changes is null then contact else
                    (contact - 'other_volunteer_role') || (signup_changes->'contact') end || contact_changes,
                interests = case when signup_changes is null then interests else signup_changes->'interests' end,
                network = case when signup_changes is null then network else signup_changes->'network' end,
                volunteer_account_request_id = coalesce(request_id, volunteer_account_request_id)
            where id = signup.id and volunteer_account_sub = subject returning * into signup;
        end if;
    end if;

    select * into profile from public.volunteer_profiles where account_sub = subject;
    return jsonb_build_object(
        'organizer_notification_id', case
            when request_id = signup.volunteer_account_request_id
                and signup.volunteer_notification in ('pending', 'sending')
            then signup.volunteer_submission_id end,
        'confirmation_id', case
            when request_id = signup.volunteer_account_request_id
                and signup.volunteer_confirmation = 'pending'
            then signup.volunteer_submission_id end,
        'profile', case when profile.account_sub is null then null else to_jsonb(profile) - 'account_sub' end,
        'signup', case when signup.id is null then null else jsonb_build_object(
            'name', signup.name, 'interests', signup.interests, 'network', signup.network,
            'contact', signup.contact) end
    );
end;
$$;

grant update on public.volunteer_profiles to service_role;
revoke all on function public.volunteer_signup_details(uuid, jsonb, jsonb) from public, anon, authenticated;
grant execute on function public.volunteer_signup_details(uuid, jsonb, jsonb) to service_role;
