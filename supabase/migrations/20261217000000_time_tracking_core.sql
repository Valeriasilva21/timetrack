-- Time tracking core schema, in its own schema "timetrack" so it can share a
-- Supabase project with other apps without touching their tables.
--
-- Access model: the FastAPI service is the only gateway to these tables. It
-- connects with a privileged database role and enforces authorization itself.
-- The schema is not exposed to the Data API, anon/authenticated get no
-- privileges on it, and RLS is enabled on every table with NO policies as
-- defence in depth.

create extension if not exists btree_gist with schema extensions;

create schema if not exists timetrack;
revoke all on schema timetrack from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- Projects and membership
-- ---------------------------------------------------------------------------
create table timetrack.projects (
    id           uuid primary key default gen_random_uuid(),
    owner_id     uuid not null references auth.users (id) on delete cascade,
    name         text not null check (char_length(name) between 1 and 200),
    description  text check (char_length(description) <= 2000),
    color        text check (color ~ '^#[0-9a-fA-F]{6}$'),
    archived     boolean not null default false,
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);
create index projects_owner_id_idx on timetrack.projects (owner_id);

create table timetrack.project_members (
    project_id  uuid not null references timetrack.projects (id) on delete cascade,
    user_id     uuid not null references auth.users (id) on delete cascade,
    role        text not null check (role in ('owner', 'member')),
    created_at  timestamptz not null default now(),
    primary key (project_id, user_id)
);
create index project_members_user_id_idx on timetrack.project_members (user_id);

-- ---------------------------------------------------------------------------
-- Time entries
-- ended_at IS NULL means the entry is a running timer.
-- duration_seconds is filled in when the entry is closed.
-- ---------------------------------------------------------------------------
create table timetrack.time_entries (
    id                uuid primary key default gen_random_uuid(),
    user_id           uuid not null references auth.users (id) on delete cascade,
    project_id        uuid not null references timetrack.projects (id) on delete cascade,
    description       text check (char_length(description) <= 2000),
    billable          boolean not null default false,
    started_at        timestamptz not null,
    ended_at          timestamptz,
    duration_seconds  integer,
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now(),
    constraint time_entries_end_after_start check (ended_at is null or ended_at > started_at),
    constraint time_entries_duration_matches check (
        (ended_at is null and duration_seconds is null)
        or (ended_at is not null and duration_seconds is not null and duration_seconds > 0)
    ),
    -- A user can never have two overlapping entries (running timers included).
    constraint time_entries_no_overlap exclude using gist (
        user_id with =,
        tstzrange(started_at, coalesce(ended_at, 'infinity'::timestamptz), '[)') with &&
    )
);
-- At most one running timer per user.
create unique index time_entries_one_running_per_user
    on timetrack.time_entries (user_id) where ended_at is null;
create index time_entries_user_started_idx on timetrack.time_entries (user_id, started_at desc);
create index time_entries_project_started_idx on timetrack.time_entries (project_id, started_at desc);

-- ---------------------------------------------------------------------------
-- External references: the integration point for task managers and ticketing
-- systems. A time entry can point at any number of external items.
-- ---------------------------------------------------------------------------
create table timetrack.external_refs (
    id             uuid primary key default gen_random_uuid(),
    time_entry_id  uuid not null references timetrack.time_entries (id) on delete cascade,
    provider       text not null check (provider ~ '^[a-z0-9][a-z0-9_-]{0,49}$'),
    kind           text not null check (kind in ('task', 'ticket', 'other')),
    external_id    text not null check (char_length(external_id) between 1 and 200),
    url            text check (char_length(url) <= 2000),
    title          text check (char_length(title) <= 500),
    created_at     timestamptz not null default now(),
    unique (time_entry_id, provider, kind, external_id)
);
create index external_refs_lookup_idx on timetrack.external_refs (provider, kind, external_id);

-- ---------------------------------------------------------------------------
-- API keys for server-to-server integrations. Only a SHA-256 hash is stored.
-- ---------------------------------------------------------------------------
create table timetrack.api_keys (
    id            uuid primary key default gen_random_uuid(),
    user_id       uuid not null references auth.users (id) on delete cascade,
    name          text not null check (char_length(name) between 1 and 100),
    prefix        text not null,
    key_hash      text not null unique,
    last_used_at  timestamptz,
    revoked_at    timestamptz,
    created_at    timestamptz not null default now()
);
create index api_keys_user_id_idx on timetrack.api_keys (user_id);

-- ---------------------------------------------------------------------------
-- Outgoing webhooks (transactional outbox).
-- ---------------------------------------------------------------------------
create table timetrack.webhook_subscriptions (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid not null references auth.users (id) on delete cascade,
    url         text not null check (char_length(url) <= 2000),
    secret      text not null,
    events      jsonb not null default '[]'::jsonb,
    active      boolean not null default true,
    created_at  timestamptz not null default now()
);
create index webhook_subscriptions_user_id_idx on timetrack.webhook_subscriptions (user_id);

create table timetrack.webhook_deliveries (
    id               uuid primary key default gen_random_uuid(),
    subscription_id  uuid not null references timetrack.webhook_subscriptions (id) on delete cascade,
    event_type       text not null,
    payload          jsonb not null,
    status           text not null default 'pending' check (status in ('pending', 'succeeded', 'failed')),
    attempts         integer not null default 0,
    next_attempt_at  timestamptz not null default now(),
    last_error       text,
    created_at       timestamptz not null default now(),
    delivered_at     timestamptz
);
create index webhook_deliveries_pending_idx
    on timetrack.webhook_deliveries (next_attempt_at) where status = 'pending';
create index webhook_deliveries_subscription_idx on timetrack.webhook_deliveries (subscription_id);

-- ---------------------------------------------------------------------------
-- updated_at maintenance
-- ---------------------------------------------------------------------------
create or replace function timetrack.set_updated_at()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    new.updated_at := now();
    return new;
end;
$$;

create trigger projects_set_updated_at
    before update on timetrack.projects
    for each row execute function timetrack.set_updated_at();
create trigger time_entries_set_updated_at
    before update on timetrack.time_entries
    for each row execute function timetrack.set_updated_at();

revoke execute on function timetrack.set_updated_at() from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- Lock the tables away from the Data API.
-- ---------------------------------------------------------------------------
alter table timetrack.projects              enable row level security;
alter table timetrack.project_members       enable row level security;
alter table timetrack.time_entries          enable row level security;
alter table timetrack.external_refs         enable row level security;
alter table timetrack.api_keys              enable row level security;
alter table timetrack.webhook_subscriptions enable row level security;
alter table timetrack.webhook_deliveries    enable row level security;

revoke all on
    timetrack.projects,
    timetrack.project_members,
    timetrack.time_entries,
    timetrack.external_refs,
    timetrack.api_keys,
    timetrack.webhook_subscriptions,
    timetrack.webhook_deliveries
from anon, authenticated;
