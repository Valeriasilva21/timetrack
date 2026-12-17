-- Direct client access: the web UI (GitHub Pages) talks to Supabase with the
-- user's session, so authorization now lives in the database as RLS policies.
--
-- Rules (same as the FastAPI service):
--   * projects: members see them; anyone signed in can create one (and becomes
--     its owner); only the owner edits or deletes it.
--   * project_members: members see the team; the owner adds members; the owner
--     removes members, and a member may leave. The owner row is never removed.
--   * time_entries: you see your own entries plus every entry in projects you
--     own; you only create/edit/delete your own, in projects you belong to that
--     are not archived. Duration is computed by the database.
--   * external_refs: follow the visibility/ownership of their time entry.
--   * api_keys / webhooks: not exposed to the client (no grants).
--
-- Helper functions are SECURITY DEFINER (they must read membership without
-- recursing through RLS) and live in timetrack_private, a schema that is NOT
-- exposed through the Data API, so they cannot be called as RPC endpoints.
-- Every helper is scoped to auth.uid().

create schema if not exists timetrack_private;
revoke all on schema timetrack_private from public, anon;
grant usage on schema timetrack_private to authenticated;

create or replace function timetrack_private.is_member(p_project uuid)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1 from timetrack.project_members m
        where m.project_id = p_project and m.user_id = (select auth.uid())
    );
$$;

create or replace function timetrack_private.is_owner(p_project uuid)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1 from timetrack.project_members m
        where m.project_id = p_project and m.user_id = (select auth.uid()) and m.role = 'owner'
    );
$$;

create or replace function timetrack_private.is_active_member(p_project uuid)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1
        from timetrack.project_members m
        join timetrack.projects p on p.id = m.project_id
        where m.project_id = p_project and m.user_id = (select auth.uid()) and not p.archived
    );
$$;

create or replace function timetrack_private.can_see_entry(p_entry uuid)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1 from timetrack.time_entries e
        where e.id = p_entry
          and (e.user_id = (select auth.uid()) or timetrack_private.is_owner(e.project_id))
    );
$$;

create or replace function timetrack_private.owns_entry(p_entry uuid)
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1 from timetrack.time_entries e
        where e.id = p_entry and e.user_id = (select auth.uid())
    );
$$;

revoke all on all functions in schema timetrack_private from public, anon;
grant execute on all functions in schema timetrack_private to authenticated;

-- The creator of a project becomes its owner member automatically.
create or replace function timetrack_private.add_owner_membership()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into timetrack.project_members (project_id, user_id, role)
    values (new.id, new.owner_id, 'owner')
    on conflict (project_id, user_id) do nothing;
    return new;
end;
$$;
revoke all on function timetrack_private.add_owner_membership() from public, anon, authenticated;

create trigger projects_add_owner_membership
    after insert on timetrack.projects
    for each row execute function timetrack_private.add_owner_membership();

-- Duration is always derived from the range; timestamps cannot be in the future.
create or replace function timetrack.time_entries_derive()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    if new.started_at > now() + interval '1 minute' then
        raise exception 'started_at cannot be in the future' using errcode = '22007';
    end if;
    if new.ended_at is not null and new.ended_at > now() + interval '1 minute' then
        raise exception 'ended_at cannot be in the future' using errcode = '22007';
    end if;
    new.started_at := date_trunc('second', new.started_at);
    new.ended_at := date_trunc('second', new.ended_at);
    if new.ended_at is null then
        new.duration_seconds := null;
    else
        new.duration_seconds := greatest(1, extract(epoch from (new.ended_at - new.started_at))::int);
    end if;
    return new;
end;
$$;
revoke all on function timetrack.time_entries_derive() from public, anon, authenticated;

create trigger time_entries_derive
    before insert or update on timetrack.time_entries
    for each row execute function timetrack.time_entries_derive();

-- ---------------------------------------------------------------------------
-- Privileges for signed-in users (anon gets nothing).
-- ---------------------------------------------------------------------------
grant usage on schema timetrack to authenticated;
grant select, insert, update, delete on timetrack.projects to authenticated;
grant select, insert, delete on timetrack.project_members to authenticated;
grant select, insert, update, delete on timetrack.time_entries to authenticated;
grant select, insert, delete on timetrack.external_refs to authenticated;

-- ---------------------------------------------------------------------------
-- Policies
-- ---------------------------------------------------------------------------
-- owner_id check lets INSERT ... RETURNING see the row before the membership
-- trigger has run; the owner is always a member anyway.
create policy projects_select on timetrack.projects for select to authenticated
    using (owner_id = (select auth.uid()) or timetrack_private.is_member(id));
create policy projects_insert on timetrack.projects for insert to authenticated
    with check (owner_id = (select auth.uid()));
create policy projects_update on timetrack.projects for update to authenticated
    using (timetrack_private.is_owner(id))
    with check (timetrack_private.is_owner(id) and owner_id = (select auth.uid()));
create policy projects_delete on timetrack.projects for delete to authenticated
    using (timetrack_private.is_owner(id));

create policy members_select on timetrack.project_members for select to authenticated
    using (timetrack_private.is_member(project_id));
create policy members_insert on timetrack.project_members for insert to authenticated
    with check (role = 'member' and timetrack_private.is_owner(project_id));
create policy members_delete on timetrack.project_members for delete to authenticated
    using (role <> 'owner'
           and (timetrack_private.is_owner(project_id) or user_id = (select auth.uid())));

create policy entries_select on timetrack.time_entries for select to authenticated
    using (user_id = (select auth.uid()) or timetrack_private.is_owner(project_id));
create policy entries_insert on timetrack.time_entries for insert to authenticated
    with check (user_id = (select auth.uid()) and timetrack_private.is_active_member(project_id));
create policy entries_update on timetrack.time_entries for update to authenticated
    using (user_id = (select auth.uid()))
    with check (user_id = (select auth.uid()) and timetrack_private.is_active_member(project_id));
create policy entries_delete on timetrack.time_entries for delete to authenticated
    using (user_id = (select auth.uid()));

create policy refs_select on timetrack.external_refs for select to authenticated
    using (timetrack_private.can_see_entry(time_entry_id));
create policy refs_insert on timetrack.external_refs for insert to authenticated
    with check (timetrack_private.owns_entry(time_entry_id));
create policy refs_delete on timetrack.external_refs for delete to authenticated
    using (timetrack_private.owns_entry(time_entry_id));

-- Supporting index for the owner checks used in policies.
create index if not exists project_members_user_role_idx
    on timetrack.project_members (user_id, project_id, role);
