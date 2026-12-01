begin;

-- Older deployments required an IP address or another identifier on each RSVP.
alter table public.rsvp
    drop constraint if exists rsvp_whoami_check,
    add constraint rsvp_whoami_check check (jsonb_typeof(whoami) = 'object');

commit;
