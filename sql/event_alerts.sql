-- Apply once before enabling the event update endpoint.
create table if not exists public.event_alerts (
    browser_uuid uuid not null,
    event_id text not null check (
        length(event_id) <= 100 and event_id ~ '^[0-9]{4}-[a-z0-9]+(-[a-z0-9]+)*$'
    ),
    channel text not null check (channel in ('email', 'sms')),
    destination text not null check (length(destination) between 1 and 254),
    created_at timestamptz not null default now(),
    primary key (browser_uuid, event_id, channel)
);

alter table public.event_alerts enable row level security;
revoke all on public.event_alerts from anon, authenticated;
grant select, insert, update on public.event_alerts to service_role;

create index if not exists event_alerts_browser_channel_created_idx
    on public.event_alerts (browser_uuid, channel, created_at desc);
create index if not exists rsvp_browser_uuid_idx on public.rsvp ((whoami->>'uuid'));
