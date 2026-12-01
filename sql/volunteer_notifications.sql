alter table public.rsvp
    add column if not exists volunteer_submission_id uuid,
    add column if not exists volunteer_notification text
        check (volunteer_notification in ('pending', 'sending', 'sent')),
    add column if not exists volunteer_confirmation text
        check (volunteer_confirmation in ('pending', 'sending', 'sent'));

create unique index if not exists rsvp_volunteer_submission_id_idx
    on public.rsvp (volunteer_submission_id);

grant select, insert, update on public.rsvp to service_role;
