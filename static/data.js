// Data layer for the static build (GitHub Pages): answers the same routes the
// UI used against the FastAPI service, but talks to Supabase directly with the
// signed-in user's session. Authorization is enforced by RLS policies in the
// database (supabase/migrations/20261217010000_direct_client_access.sql).

const ENTRY = "id,user_id,project_id,description,billable,started_at,ended_at,duration_seconds,created_at,updated_at,external_refs(id,time_entry_id,provider,kind,external_id,url,title,created_at)";

export class ApiError extends Error {
  constructor(status, code, message, details) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

// Postgres / PostgREST error → the codes the UI already understands.
function fromSupabase(err) {
  const msg = err?.message || "Error";
  const c = err?.code;
  if (c === "23P01") return new ApiError(409, "time_overlap", msg);
  if (c === "23505") {
    if (/running/.test(msg)) return new ApiError(409, "timer_running", msg);
    if (/member_links_member_id/.test(msg)) return new ApiError(409, "member_taken", "Esa persona ya está vinculada a otra cuenta");
    return new ApiError(409, "conflict", "Eso ya existe");
  }
  if (c === "23514") return new ApiError(422, "invalid_range", "El rango de horas no es válido");
  if (c === "22007") return new ApiError(422, "future", "No se pueden registrar horas en el futuro");
  if (c === "42501" || /row-level security/i.test(msg)) return new ApiError(403, "forbidden", "No tienes permiso para esto (o el proyecto está archivado)");
  if (c === "PGRST116") return new ApiError(404, "not_found", "No encontrado");
  if (c === "PGRST106" || /schema must be one of/i.test(msg)) return new ApiError(500, "schema_not_exposed", "Falta exponer el esquema \"timetrack\" en Supabase (Project Settings → Data API → Exposed schemas)");
  if (c === "PGRST301" || /JWT/i.test(msg)) return new ApiError(401, "token_expired", "Tu sesión expiró. Vuelve a entrar.");
  return new ApiError(400, c || "error", msg);
}

const unwrap = ({ data, error, count }) => {
  if (error) throw fromSupabase(error);
  return count === undefined || count === null ? data : { data, count };
};

const normEntry = (e) => e && ({
  ...e,
  is_running: !e.ended_at,
  external_refs: [...(e.external_refs || [])].sort((a, b) => a.created_at.localeCompare(b.created_at)),
});

const cleanRef = ({ provider, kind, external_id, url, title }) =>
  ({ provider, kind, external_id, url: url || null, title: title || null });

export function createBackend(sb, userId) {
  const db = sb.schema("timetrack");

  // ---------------------------------------------------------------- projects
  async function listProjects(includeArchived) {
    let q = db.from("projects")
      .select("id,owner_id,name,description,color,archived,created_at,updated_at,project_members!inner(role)")
      .eq("project_members.user_id", userId)
      .order("name");
    if (!includeArchived) q = q.eq("archived", false);
    const rows = unwrap(await q);
    const items = rows.map(({ project_members, ...p }) => ({ ...p, role: project_members[0]?.role || "member" }));
    return { items, total: items.length, limit: items.length, offset: 0 };
  }

  async function createProject(body) {
    const p = unwrap(await db.from("projects").insert({ ...body, owner_id: userId }).select().single());
    return { ...p, role: "owner" };
  }

  async function updateProject(id, body) {
    const p = unwrap(await db.from("projects").update(body).eq("id", id).select().single());
    return { ...p, role: "owner" };
  }

  // ---------------------------------------------------------------- entries
  async function getEntry(id) {
    return normEntry(unwrap(await db.from("time_entries").select(ENTRY).eq("id", id).single()));
  }

  async function runningEntry() {
    const row = unwrap(await db.from("time_entries").select(ENTRY).eq("user_id", userId).is("ended_at", null).maybeSingle());
    return normEntry(row);
  }

  async function addRefs(entryId, refs) {
    if (!refs?.length) return;
    unwrap(await db.from("external_refs").insert(refs.map((r) => ({ ...cleanRef(r), time_entry_id: entryId }))));
  }

  async function insertEntry(fields, refs) {
    const row = unwrap(await db.from("time_entries").insert({ ...fields, user_id: userId }).select("id").single());
    try { await addRefs(row.id, refs); }
    catch (err) { await db.from("time_entries").delete().eq("id", row.id); throw err; }
    return getEntry(row.id);
  }

  async function listEntries(params) {
    let q = db.from("time_entries").select(ENTRY, { count: "exact" })
      .eq("user_id", userId)
      .order("started_at", { ascending: false })
      .limit(Math.min(Number(params.get("limit") || 50), 200));
    if (params.get("from")) q = q.gte("started_at", params.get("from"));
    if (params.get("to")) q = q.lt("started_at", params.get("to"));
    if (params.get("project_id")) q = q.eq("project_id", params.get("project_id"));
    const { data, count } = unwrap(await q);
    return { items: data.map(normEntry), total: count ?? data.length, limit: data.length, offset: 0 };
  }

  async function stopTimer(body) {
    const r = await runningEntry();
    if (!r) throw new ApiError(404, "no_timer", "No hay ningún temporizador en marcha");
    const start = new Date(r.started_at).getTime();
    const end = body?.ended_at ? new Date(body.ended_at).getTime() : Math.max(Date.now(), start + 1000);
    unwrap(await db.from("time_entries").update({ ended_at: new Date(end).toISOString() }).eq("id", r.id));
    return getEntry(r.id);
  }

  // ---------------------------------------------------------------- reports
  async function summary(params) {
    const from = params.get("from"), to = params.get("to"), group = params.get("group_by") || "project";
    const team = params.get("all_users") === "true";
    // Local calendar days, inclusive.
    const start = new Date(`${from}T00:00:00`);
    const end = new Date(`${to}T00:00:00`); end.setDate(end.getDate() + 1);
    let q = db.from("time_entries").select(ENTRY).gte("started_at", start.toISOString()).lt("started_at", end.toISOString()).limit(5000);
    if (team) {
      const owned = (await listProjects(true)).items.filter((p) => p.role === "owner").map((p) => p.id);
      if (!owned.length) return empty(from, to, group);
      q = q.in("project_id", owned);
    } else {
      q = q.eq("user_id", userId);
    }
    const entries = unwrap(await q).map(normEntry);
    const projects = new Map((await listProjects(true)).items.map((p) => [p.id, p.name]));
    const now = Date.now();
    const secs = (e) => e.duration_seconds ?? Math.max(0, Math.floor((now - new Date(e.started_at).getTime()) / 1000));
    const groups = new Map();
    const add = (key, label, s, billable) => {
      const g = groups.get(key) || { key, label: null, total_seconds: 0, billable_seconds: 0, entries: 0 };
      g.total_seconds += s; g.billable_seconds += billable ? s : 0; g.entries += 1;
      if (label && !g.label) g.label = label;
      groups.set(key, g);
    };
    let total = 0, bill = 0;
    const localDay = (iso) => { const d = new Date(iso); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; };
    for (const e of entries) {
      const s = secs(e);
      total += s; bill += e.billable ? s : 0;
      if (group === "project") add(e.project_id, projects.get(e.project_id) || "Proyecto", s, e.billable);
      else if (group === "day") add(localDay(e.started_at), null, s, e.billable);
      else if (group === "user") add(e.user_id, null, s, e.billable);
      else if (e.external_refs.length) e.external_refs.forEach((r) => add(`${r.provider}:${r.kind}:${r.external_id}`, r.title, s, e.billable));
      else add("unlinked", null, s, e.billable);
    }
    const rows = [...groups.values()].sort((a, b) => group === "day" ? a.key.localeCompare(b.key) : b.total_seconds - a.total_seconds);
    return { from_date: from, to_date: to, group_by: group, total_seconds: total, billable_seconds: bill, rows };
  }
  const empty = (from, to, group) => ({ from_date: from, to_date: to, group_by: group, total_seconds: 0, billable_seconds: 0, rows: [] });

  async function externalTime(provider, kind, externalId) {
    const refs = unwrap(await db.from("external_refs")
      .select("time_entry_id,time_entries!inner(id,user_id,billable,started_at,ended_at,duration_seconds)")
      .eq("provider", provider).eq("kind", kind).eq("external_id", externalId));
    const seen = new Map();
    for (const r of refs) seen.set(r.time_entry_id, r.time_entries);
    const now = Date.now();
    const byUser = new Map();
    let total = 0, bill = 0, running = 0;
    for (const e of seen.values()) {
      const s = e.duration_seconds ?? Math.max(0, Math.floor((now - new Date(e.started_at).getTime()) / 1000));
      total += s; bill += e.billable ? s : 0; running += e.ended_at ? 0 : 1;
      const u = byUser.get(e.user_id) || { key: e.user_id, label: null, total_seconds: 0, billable_seconds: 0, entries: 0 };
      u.total_seconds += s; u.billable_seconds += e.billable ? s : 0; u.entries += 1;
      byUser.set(e.user_id, u);
    }
    return {
      provider, kind, external_id: externalId, total_seconds: total, billable_seconds: bill,
      entries: seen.size, running_entries: running,
      by_user: [...byUser.values()].sort((a, b) => b.total_seconds - a.total_seconds),
    };
  }


  // ---------------------------------------------------------------- novaFlow
  // novaFlow (SAP Workload Hub) lives in schema public of the same project.
  // Timetrack only reads it.
  const hub = sb; // default schema: public

  async function myLink() {
    return unwrap(await db.from("member_links").select("member_id").eq("user_id", userId).maybeSingle());
  }

  async function hubMe() {
    const link = await myLink();
    if (link) {
      const m = unwrap(await hub.from("members").select("id,name,role,capacity").eq("id", link.member_id).maybeSingle());
      return { linked: !!m, member: m, members: [] };
    }
    const members = unwrap(await hub.from("members").select("id,name,role").eq("active", true).order("name"));
    return { linked: false, member: null, members };
  }

  async function hubWeek(weekStart) {
    const link = await myLink();
    if (!link) return { linked: false, items: [] };
    const member = unwrap(await hub.from("members").select("id,name,capacity").eq("id", link.member_id).maybeSingle());
    const allocs = unwrap(await hub.from("allocations")
      .select("id,hours,integration_id,integrations(id,name,stage,progress,blocked,due_date,technology,project_id,projects(id,name,code,color))")
      .eq("member_id", link.member_id).eq("week_start", weekStart));
    // Hours logged this week per integration (my entries linked to novaFlow).
    const start = new Date(`${weekStart}T00:00:00`);
    const end = new Date(start); end.setDate(end.getDate() + 7);
    const entries = unwrap(await db.from("time_entries")
      .select("id,started_at,ended_at,duration_seconds,external_refs!inner(provider,kind,external_id)")
      .eq("user_id", userId).eq("external_refs.provider", "novaflow").eq("external_refs.kind", "task")
      .gte("started_at", start.toISOString()).lt("started_at", end.toISOString()));
    const now = Date.now();
    const logged = new Map();
    let running = null;
    for (const e of entries) {
      const secs = e.duration_seconds ?? Math.max(0, Math.floor((now - new Date(e.started_at).getTime()) / 1000));
      for (const r of e.external_refs) {
        logged.set(r.external_id, (logged.get(r.external_id) || 0) + secs);
        if (!e.ended_at) running = r.external_id;
      }
    }
    const items = allocs.filter((a) => a.integrations).map((a) => ({
      allocation_id: a.id,
      planned_hours: Number(a.hours),
      logged_seconds: logged.get(a.integration_id) || 0,
      running: running === a.integration_id,
      integration: a.integrations,
      project: a.integrations.projects,
    })).sort((x, y) => (x.project?.name || "").localeCompare(y.project?.name || "") || x.integration.name.localeCompare(y.integration.name));
    return { linked: true, member, week_start: weekStart, items };
  }

  async function hubStart(integrationId, billable) {
    const it = unwrap(await hub.from("integrations").select("id,name,project_id").eq("id", integrationId).single());
    const projectId = unwrap(await db.rpc("hub_project_for", { p_hub_project: it.project_id }));
    const running = await runningEntry();
    if (running) await stopTimer({});
    return insertEntry({ project_id: projectId, description: it.name, billable: !!billable,
      started_at: new Date().toISOString() },
      [{ provider: "novaflow", kind: "task", external_id: it.id, title: it.name }]);
  }

  // ---------------------------------------------------------------- router
  const routes = [
    ["GET", /^\/v1\/projects$/, (m, p) => listProjects(p.get("include_archived") === "true")],
    ["POST", /^\/v1\/projects$/, (m, p, b) => createProject(b)],
    ["PATCH", /^\/v1\/projects\/([\w-]+)$/, (m, p, b) => updateProject(m[1], b)],
    ["DELETE", /^\/v1\/projects\/([\w-]+)$/, async (m) => { unwrap(await db.from("projects").delete().eq("id", m[1])); return null; }],
    ["GET", /^\/v1\/projects\/([\w-]+)\/members$/, async (m) =>
      unwrap(await db.from("project_members").select("*").eq("project_id", m[1]).order("created_at"))],
    ["POST", /^\/v1\/projects\/([\w-]+)\/members$/, async (m, p, b) =>
      unwrap(await db.from("project_members").insert({ project_id: m[1], user_id: b.user_id, role: "member" }).select().single())],
    ["DELETE", /^\/v1\/projects\/([\w-]+)\/members\/([\w-]+)$/, async (m) => {
      unwrap(await db.from("project_members").delete().eq("project_id", m[1]).eq("user_id", m[2])); return null; }],

    ["GET", /^\/v1\/timer$/, () => runningEntry()],
    ["POST", /^\/v1\/timer\/start$/, async (m, p, b) => {
      if (await runningEntry()) throw new ApiError(409, "timer_running", "Ya hay un temporizador en marcha");
      return insertEntry({ project_id: b.project_id, description: b.description ?? null, billable: !!b.billable,
        started_at: b.started_at || new Date().toISOString() }, b.external_refs);
    }],
    ["POST", /^\/v1\/timer\/stop$/, (m, p, b) => stopTimer(b)],

    ["GET", /^\/v1\/time-entries$/, (m, p) => listEntries(p)],
    ["POST", /^\/v1\/time-entries$/, (m, p, b) => insertEntry({ project_id: b.project_id, description: b.description ?? null,
      billable: !!b.billable, started_at: b.started_at, ended_at: b.ended_at }, b.external_refs)],
    ["PATCH", /^\/v1\/time-entries\/([\w-]+)$/, async (m, p, b) => {
      const { external_refs, ...fields } = b;
      unwrap(await db.from("time_entries").update(fields).eq("id", m[1]).eq("user_id", userId).select("id").single());
      return getEntry(m[1]);
    }],
    ["DELETE", /^\/v1\/time-entries\/([\w-]+)$/, async (m) => {
      unwrap(await db.from("time_entries").delete().eq("id", m[1]).eq("user_id", userId)); return null; }],
    ["POST", /^\/v1\/time-entries\/([\w-]+)\/external-refs$/, async (m, p, b) =>
      unwrap(await db.from("external_refs").insert({ ...cleanRef(b), time_entry_id: m[1] }).select().single())],
    ["DELETE", /^\/v1\/time-entries\/([\w-]+)\/external-refs\/([\w-]+)$/, async (m) => {
      unwrap(await db.from("external_refs").delete().eq("id", m[2]).eq("time_entry_id", m[1])); return null; }],

    ["GET", /^\/v1\/hub\/me$/, () => hubMe()],
    ["POST", /^\/v1\/hub\/link$/, async (m, p, b) => {
      unwrap(await db.from("member_links").insert({ user_id: userId, member_id: b.member_id })); return hubMe(); }],
    ["DELETE", /^\/v1\/hub\/link$/, async () => {
      unwrap(await db.from("member_links").delete().eq("user_id", userId)); return null; }],
    ["GET", /^\/v1\/hub\/week$/, (m, p) => hubWeek(p.get("start"))],
    ["POST", /^\/v1\/hub\/start$/, (m, p, b) => hubStart(b.integration_id, b.billable)],

    ["GET", /^\/v1\/reports\/summary$/, (m, p) => summary(p)],
    ["GET", /^\/v1\/external\/([^/]+)\/([^/]+)\/([^/]+)\/time$/, (m) =>
      externalTime(decodeURIComponent(m[1]), m[2], decodeURIComponent(m[3]))],
  ];

  return async function call(method, path, body) {
    const url = new URL(path, "http://local");
    for (const [verb, re, fn] of routes) {
      const m = verb === method && url.pathname.match(re);
      if (m) return fn(m, url.searchParams, body);
    }
    throw new ApiError(404, "not_found", `Ruta no disponible: ${method} ${url.pathname}`);
  };
}
