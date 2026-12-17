-- Bridge novaFlow (SAP Workload Hub, tables in schema public) → Timetrack.
--
-- novaFlow plans the week: allocations = hours of a member on an integration
-- for a week. Timetrack records the real hours. Data flows one way: Timetrack
-- reads novaFlow and never writes to it.
--
--   * member_links: each Timetrack user says once who they are in novaFlow.
--   * projects.hub_project_id: a Timetrack project mirrors a novaFlow project.
--   * hub_project_for(): returns (and creates on first use) the Timetrack
--     project for a novaFlow project and makes the caller a member, so anyone
--     linked can log time on the team's planned work.
--   * Time entries point at the integration with an external ref
--     provider 'novaflow', kind 'task', external_id = integrations.id.

-- ---------------------------------------------------------------------------
-- Who am I in novaFlow
-- ---------------------------------------------------------------------------
create table timetrack.member_links (
    user_id    uuid primary key references auth.users (id) on delete cascade,
    member_id  text not null unique references public.members (id) on delete cascade,
    created_at timestamptz not null default now()
);
alter table timetrack.member_links enable row level security;
grant select, insert, delete on timetrack.member_links to authenticated;

create policy member_links_select on timetrack.member_links for select to authenticated
    using (user_id = (select auth.uid()));
create policy member_links_insert on timetrack.member_links for insert to authenticated
    with check (user_id = (select auth.uid()));
create policy member_links_delete on timetrack.member_links for delete to authenticated
    using (user_id = (select auth.uid()));

-- ---------------------------------------------------------------------------
-- Timetrack project ↔ novaFlow project
-- ---------------------------------------------------------------------------
alter table timetrack.projects
    add column hub_project_id text unique references public.projects (id) on delete set null;

-- novaFlow stores color names; Timetrack stores hex.
create or replace function timetrack_private.hub_color(p_name text)
returns text
language sql
immutable
set search_path = ''
as $$
    select case p_name
        when 'blue'   then '#2563eb' when 'teal'   then '#0d9488'
        when 'violet' then '#7c3aed' when 'amber'  then '#d97706'
        when 'rose'   then '#e11d48' when 'cyan'   then '#0891b2'
        when 'indigo' then '#4f46e5' when 'orange' then '#ea580c'
        when 'emerald' then '#059669' when 'sky'    then '#0284c7'
        when 'slate'  then '#475569' when 'green'  then '#16a34a'
        when 'red'    then '#dc2626' when 'purple' then '#9333ea'
        when 'pink'   then '#db2777' when 'fuchsia' then '#c026d3'
        when 'lime'   then '#65a30d' when 'yellow' then '#ca8a04'
        else '#475467' end;
$$;

create or replace function timetrack.hub_project_for(p_hub_project text)
returns uuid
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_uid uuid := (select auth.uid());
    v_project uuid;
    v_hub record;
begin
    if v_uid is null then
        raise exception 'not signed in' using errcode = '42501';
    end if;
    if not exists (select 1 from timetrack.member_links where user_id = v_uid) then
        raise exception 'link your novaFlow member first' using errcode = '42501';
    end if;

    select id into v_project from timetrack.projects where hub_project_id = p_hub_project;
    if v_project is null then
        select id, name, code, color into v_hub from public.projects where id = p_hub_project;
        if not found then
            raise exception 'novaFlow project not found' using errcode = 'P0002';
        end if;
        insert into timetrack.projects (owner_id, name, description, color, hub_project_id)
        values (
            v_uid,
            left(v_hub.name, 200),
            nullif(trim(coalesce(v_hub.code, '')), ''),
            timetrack_private.hub_color(v_hub.color),
            p_hub_project
        )
        on conflict (hub_project_id) do nothing
        returning id into v_project;
        if v_project is null then  -- someone else created it at the same time
            select id into v_project from timetrack.projects where hub_project_id = p_hub_project;
        end if;
    end if;

    insert into timetrack.project_members (project_id, user_id, role)
    values (v_project, v_uid, 'member')
    on conflict (project_id, user_id) do nothing;

    return v_project;
end;
$$;
revoke all on function timetrack.hub_project_for(text) from public, anon;
grant execute on function timetrack.hub_project_for(text) to authenticated;
revoke all on function timetrack_private.hub_color(text) from public, anon;
grant execute on function timetrack_private.hub_color(text) to authenticated;
