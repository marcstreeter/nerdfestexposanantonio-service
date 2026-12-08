begin;

create table if not exists public.page_activity (
  hour_start timestamptz not null,
  page text not null check (page in ('home', 'events', 'about', 'volunteer')),
  views bigint not null check (views > 0),
  primary key (hour_start, page)
);

alter table public.page_activity enable row level security;
revoke all on public.page_activity from public, anon, authenticated;
grant select, insert, update on public.page_activity to service_role;

create or replace function public.record_page_view(page_key text)
returns void
language sql
set search_path = ''
as $$
  insert into public.page_activity (hour_start, page, views)
  values (date_trunc('hour', statement_timestamp(), 'UTC'), page_key, 1)
  on conflict (hour_start, page)
  do update set views = public.page_activity.views + 1;
$$;

create or replace function public.daily_page_activity(end_day date)
returns table (day date, page text, views bigint)
language sql
stable
set search_path = ''
as $$
  select (hour_start at time zone 'America/Chicago')::date, page, sum(views)::bigint
  from public.page_activity
  where hour_start >= (
    (end_day - 29)::timestamp
    at time zone 'America/Chicago'
  )
    and hour_start < ((end_day + 1)::timestamp at time zone 'America/Chicago')
  group by 1, 2
  order by 1, 2;
$$;

revoke all on function public.record_page_view(text) from public, anon, authenticated;
revoke all on function public.daily_page_activity(date) from public, anon, authenticated;
grant execute on function public.record_page_view(text) to service_role;
grant execute on function public.daily_page_activity(date) to service_role;

commit;
