begin;

select pg_advisory_xact_lock(hashtext('nerdfest:archive_public'));

do $archive$
declare
    archive_name text;
    archived_table record;
begin
    if to_regclass('public.rsvp') is null then
        archive_name := obj_description(to_regnamespace('public'), 'pg_namespace');
        if archive_name ~ '^public_archived_[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
            and to_regclass(format('%I.rsvp', archive_name)) is not null
            and to_regprocedure(format('%I.reject_archive_write()', archive_name)) is not null
        then
            raise notice 'Reusing existing archive %', archive_name;
            return;
        end if;
        raise exception 'Expected public.rsvp in the selected Supabase project.';
    end if;
    archive_name := 'public_archived_' ||
        to_char(clock_timestamp() at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"');
    if exists (
        select 1 from pg_extension where extnamespace = 'public'::regnamespace
    ) then
        raise exception 'Move extensions out of public before archiving the schema.';
    end if;

    execute format('alter schema public rename to %I', archive_name);
    execute format('revoke all on schema %I from public, anon, authenticated, service_role', archive_name);
    execute format(
        'revoke insert, update, delete, truncate, trigger on all tables in schema %I
         from public, anon, authenticated, service_role', archive_name
    );
    execute format(
        'revoke usage, update on all sequences in schema %I
         from public, anon, authenticated, service_role', archive_name
    );
    execute format(
        'revoke execute on all routines in schema %I from public, anon, authenticated, service_role', archive_name
    );

    execute format($function$
        create function %I.reject_archive_write() returns trigger
        language plpgsql set search_path = pg_catalog as $reject$
        begin
            raise exception 'Archived schema is read-only';
        end;
        $reject$
    $function$, archive_name);
    execute format('revoke execute on function %I.reject_archive_write() from public', archive_name);

    for archived_table in
        select relname from pg_class
        where relnamespace = to_regnamespace(format('%I', archive_name)) and relkind in ('r', 'p', 'f')
    loop
        execute format(
            'create trigger nerdfest_archive_read_only before insert or update or delete or truncate
             on %I.%I for each statement execute function %I.reject_archive_write()',
            archive_name, archived_table.relname, archive_name
        );
        execute format(
            'alter table %I.%I enable always trigger nerdfest_archive_read_only',
            archive_name, archived_table.relname
        );
    end loop;

    create schema public;
    grant usage on schema public to anon, authenticated, service_role;
    -- Record the archive for a retry after a failure in a later teardown step.
    execute format('comment on schema public is %L', archive_name);
    raise notice 'Archived public as %', archive_name;
    notify pgrst, 'reload schema';
end;
$archive$;

commit;
