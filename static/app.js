// Timetrack web UI. Plain ES modules, no build step. Talks directly to Supabase
// (see data.js); access rules are enforced by RLS in the database.
import { CONFIG } from "./config.js?v=7";
import { ApiError, createBackend } from "./data.js?v=7";

const SUPABASE_JS = "https://esm.sh/@supabase/supabase-js@2.120.1";
const $ = (sel, root = document) => root.querySelector(sel);
const svg = (d, extra = "") => `<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" ${extra}>${d}</svg>`;
const ICON = {
  play: svg('<path d="M7 4.5v15l12-7.5z" fill="currentColor" stroke="none"/>'),
  stop: svg('<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/>'),
  edit: svg('<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M14 6l4 4"/>'),
  plus: svg('<path d="M12 5v14M5 12h14"/>'),
  logout: svg('<path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/><path d="M10 17l-5-5 5-5M5 12h11"/>'),
  ticket: svg('<path d="M3 8a2 2 0 0 0 2-2h14a2 2 0 0 0 2 2v2a2 2 0 0 0 0 4v2a2 2 0 0 0-2 2H5a2 2 0 0 0-2-2v-2a2 2 0 0 0 0-4z"/>', 'width="12" height="12"'),
  task: svg('<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/>', 'width="12" height="12"'),
  link: svg('<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>', 'width="12" height="12"'),
};
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  sb: null,            // Supabase client
  call: null,          // data layer bound to the signed-in user
  me: null,
  projects: [],
  running: null,
  tick: null,
};

// ------------------------------------------------------------------ utils
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pad = (n) => String(n).padStart(2, "0");

// Durations: "< 1 min" for anything under a minute (but not zero), else "2 h 05 min".
// fmtExact goes in title attributes so the exact value is one hover away.
function fmtHM(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  if (sec > 0 && sec < 60) return "< 1 min";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h} h ${pad(m)} min` : `${m} min`;
}
function fmtExact(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return [h && `${h} h`, (h || m) && `${m} min`, `${s} s`].filter(Boolean).join(" ");
}
function fmtClock(sec) {
  sec = Math.max(0, Math.floor(sec));
  return `${Math.floor(sec / 3600)}:${pad(Math.floor((sec % 3600) / 60))}:${pad(sec % 60)}`;
}
const fmtHours = (sec) => (sec / 3600).toLocaleString("es", { maximumFractionDigits: 2 });
const fmtTime = (iso) => new Date(iso).toLocaleTimeString("es", { hour: "2-digit", minute: "2-digit" });
const fmtDateTime = (iso) => new Date(iso).toLocaleString("es", { dateStyle: "medium", timeStyle: "short" });
const dateInput = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const timeInput = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const dayKey = (iso) => dateInput(new Date(iso));
function dayLabel(key) {
  const today = dateInput(new Date());
  const y = new Date(); y.setDate(y.getDate() - 1);
  if (key === today) return "Hoy";
  if (key === dateInput(y)) return "Ayer";
  const [Y, M, D] = key.split("-").map(Number);
  const s = new Date(Y, M - 1, D).toLocaleDateString("es", { weekday: "long", day: "numeric", month: "long" });
  return s[0].toUpperCase() + s.slice(1);
}
function elapsed(entry) {
  if (entry.duration_seconds != null) return entry.duration_seconds;
  return (Date.now() - new Date(entry.started_at).getTime()) / 1000;
}
const projectById = (id) => state.projects.find((p) => p.id === id);
const shortId = (id) => String(id).slice(0, 8);
function userLabel(id) {
  if (state.me && id === state.me.user_id) return "Tú";
  return `Usuario ${shortId(id)}`;
}

function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), kind === "err" ? 6000 : 3000);
}

async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast("Copiado al portapapeles"); }
  catch { toast("No se pudo copiar; selecciónalo manualmente", "err"); }
}

// ------------------------------------------------------------------ API (Supabase)
// Invitation and password-recovery links land here with tokens in the URL hash.
// Read the link type before supabase-js consumes and clears the hash.
const AUTH_LINK_TYPE = new URLSearchParams(location.hash.slice(1)).get("type");

const MESSAGES = {
  time_overlap: "Ese horario se cruza con otro registro tuyo.",
  timer_running: "Ya tienes un temporizador en marcha.",
  no_timer: "No hay ningún temporizador en marcha.",
  token_expired: "Tu sesión expiró. Vuelve a entrar.",
};
function errorText(err) {
  if (err instanceof ApiError && MESSAGES[err.code]) return MESSAGES[err.code];
  return err?.message || "Algo salió mal";
}

async function api(method, path, body) {
  try {
    return await state.call(method, path, body);
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      await logout(false);
      toast(errorText(err), "err");
    }
    throw err;
  }
}

// run an action and report errors
async function attempt(fn, okMsg) {
  try {
    const r = await fn();
    if (okMsg) toast(okMsg);
    return r;
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 401)) toast(errorText(err), "err");
    throw err;
  }
}

// ------------------------------------------------------------------ auth
async function boot() {
  if (!CONFIG?.supabaseUrl || !CONFIG?.supabaseKey) {
    $("#login").hidden = false;
    $("#login-body").innerHTML = `<p class="demo-note">Falta la configuración de Supabase en <code>config.js</code>.</p>`;
    return;
  }
  const { createClient } = await import(SUPABASE_JS);
  state.sb = createClient(CONFIG.supabaseUrl, CONFIG.supabaseKey, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true },
  });
  state.sb.auth.onAuthStateChange((event) => {
    if (event === "SIGNED_OUT") showLogin();
    if (event === "PASSWORD_RECOVERY") showSetPassword("Elige tu nueva contraseña");
  });
  const { data } = await state.sb.auth.getSession();
  if (data.session && (AUTH_LINK_TYPE === "invite" || AUTH_LINK_TYPE === "recovery")) {
    return showSetPassword(AUTH_LINK_TYPE === "invite" ? "Bienvenida/o. Elige tu contraseña para entrar" : "Elige tu nueva contraseña");
  }
  if (data.session) {
    try { return await enterApp(); } catch { /* fall through to login */ }
  }
  showLogin();
}

function showLogin() {
  $("#shell").hidden = true;
  $("#login").hidden = false;
  $("#login-error").hidden = true;
  $("#login-body").innerHTML = `
    <form id="login-form">
      <label class="field">Correo<input type="email" name="email" required autocomplete="username"></label>
      <label class="field">Contraseña<input type="password" name="password" required autocomplete="current-password"></label>
      <button class="btn big" type="submit">Entrar</button>
      <button class="btn ghost sm" type="button" id="forgot">¿Olvidaste tu contraseña?</button>
    </form>`;
  $("#login-form").onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const btn = $("button[type=submit]", e.target);
    btn.disabled = true;
    const { error } = await state.sb.auth.signInWithPassword({ email: f.get("email"), password: f.get("password") });
    btn.disabled = false;
    if (error) return showLoginError(error.message === "Invalid login credentials" ? "Correo o contraseña incorrectos" : error.message);
    try { await enterApp(); } catch (err) { showLoginError(errorText(err)); }
  };
  $("#forgot").onclick = async () => {
    const email = $("#login-form").elements.email.value.trim();
    if (!email) return showLoginError("Escribe tu correo arriba y vuelve a pulsar.");
    const { error } = await state.sb.auth.resetPasswordForEmail(email, { redirectTo: location.origin + location.pathname });
    if (error) return showLoginError(error.message);
    toast("Si el correo existe, te llegará un enlace para cambiar la contraseña.");
  };
}

function showSetPassword(title) {
  $("#shell").hidden = true;
  $("#login").hidden = false;
  $("#login-error").hidden = true;
  $("#login-body").innerHTML = `
    <form id="pw-form">
      <p style="margin:0">${esc(title)}</p>
      <label class="field">Nueva contraseña<input type="password" name="pw" required minlength="8" autocomplete="new-password"></label>
      <label class="field">Repítela<input type="password" name="pw2" required minlength="8" autocomplete="new-password"></label>
      <button class="btn big" type="submit">Guardar y entrar</button>
    </form>`;
  $("#pw-form").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    if (f.pw.value !== f.pw2.value) return showLoginError("Las contraseñas no coinciden");
    const { error } = await state.sb.auth.updateUser({ password: f.pw.value });
    if (error) return showLoginError(error.message);
    history.replaceState(null, "", location.pathname + "#/registro");
    toast("Contraseña guardada");
    try { await enterApp(); } catch (err) { showLoginError(errorText(err)); }
  };
}

function showLoginError(msg) {
  const el = $("#login-error");
  el.textContent = msg;
  el.hidden = false;
}

async function enterApp() {
  const { data, error } = await state.sb.auth.getUser();
  if (error || !data.user) throw new ApiError(401, "token_expired", "Tu sesión expiró. Vuelve a entrar.");
  state.me = { user_id: data.user.id, email: data.user.email, auth_method: "jwt" };
  state.call = createBackend(state.sb, data.user.id);
  $("#login").hidden = true;
  $("#login-error").hidden = true;
  $("#shell").hidden = false;
  const email = state.me.email || shortId(state.me.user_id);
  const name = email.split("@")[0].replace(/[._-]+/g, " ");
  $("#who").textContent = email;
  $("#who").title = email;
  $("#who-name").textContent = name[0].toUpperCase() + name.slice(1);
  $("#avatar").textContent = name[0].toUpperCase();
  if (!/^#\/\w+/.test(location.hash)) history.replaceState(null, "", location.pathname + "#/registro");
  route();
}

async function logout(callServer = true) {
  clearInterval(state.tick);
  if (callServer) await state.sb.auth.signOut();
  state.me = null;
  state.call = null;
  showLogin();
}
$("#logout").onclick = () => logout(true);

// ------------------------------------------------------------------ router
const routes = { registro: viewRegistro, proyectos: viewProyectos, reportes: viewReportes, integraciones: viewIntegraciones };
async function route() {
  if (!state.me) return;
  const name = (location.hash.match(/^#\/(\w+)/) || [])[1] || "registro";
  const view = routes[name] || viewRegistro;
  clearInterval(state.tick);
  $$("nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === name));
  $("#view").innerHTML = `<div class="empty-state">Cargando…</div>`;
  try { await view($("#view")); } catch (err) { if (!(err instanceof ApiError && err.status === 401)) $("#view").innerHTML = `<div class="panel error">${esc(errorText(err))}</div>`; }
}
window.addEventListener("hashchange", route);

async function loadProjects(includeArchived = false) {
  const r = await api("GET", `/v1/projects?limit=200${includeArchived ? "&include_archived=true" : ""}`);
  if (!includeArchived) state.projects = r.items;
  return r.items;
}
const projectOptions = (selected) => state.projects
  .map((p) => `<option value="${p.id}" ${p.id === selected ? "selected" : ""}>${esc(p.name)}</option>`).join("");

// ------------------------------------------------------------------ modal
function openModal(title, bodyHtml, footHtml = "") {
  const m = $("#modal");
  m.innerHTML = `
    <div class="modal-head"><h2 style="margin:0">${esc(title)}</h2><button class="icon-btn" data-close aria-label="Cerrar">✕</button></div>
    <div class="modal-body">${bodyHtml}</div>
    ${footHtml ? `<div class="modal-foot">${footHtml}</div>` : ""}`;
  $("[data-close]", m).onclick = () => m.close();
  if (!m.open) m.showModal();
  return m;
}
const closeModal = () => $("#modal").close();

// ------------------------------------------------------------------ refs widgets
const KIND_LABEL = { task: "Tarea", ticket: "Ticket", other: "Otro" };

// One badge style per kind: ticket = amber, task = indigo, other = grey.
// The ID is always visible; the title is truncated with an ellipsis and the
// full description lives in the tooltip and the accessible name.
function refChip(ref, removable = false) {
  const kind = KIND_LABEL[ref.kind] ? ref.kind : "other";
  const full = `${KIND_LABEL[kind]} ${ref.external_id}${ref.title ? " · " + ref.title : ""} (${ref.provider})`;
  const icon = kind === "ticket" ? ICON.ticket : kind === "task" ? ICON.task : ICON.link;
  const inner = `${icon}<span class="ref-id">${esc(ref.external_id)}</span>${ref.title ? `<span class="ref-title">${esc(ref.title)}</span>` : ""}`;
  const x = removable ? `<button type="button" class="ref-x" data-remove-ref="${ref.id}" aria-label="Quitar ${esc(full)}">✕</button>` : "";
  return ref.url
    ? `<span class="ref ref-${kind}"><a href="${esc(ref.url)}" target="_blank" rel="noopener" title="${esc(full)}" aria-label="${esc(full)}">${inner}</a>${x}</span>`
    : `<span class="ref ref-${kind}" title="${esc(full)}" aria-label="${esc(full)}">${inner}${x}</span>`;
}

// Fields for linking a task/ticket. Every field has a real (visually hidden) label.
let refSeq = 0;
function refFields(prefix = "") {
  const id = `rf${++refSeq}`;
  return `
    <label class="sr-only" for="${id}k">Tipo</label>
    <select id="${id}k" name="${prefix}kind" class="f-kind"><option value="ticket">Ticket</option><option value="task">Tarea</option><option value="other">Otro</option></select>
    <label class="sr-only" for="${id}p">Sistema</label>
    <input id="${id}p" class="f-provider" name="${prefix}provider" placeholder="Sistema (tiquera)" list="providers">
    <label class="sr-only" for="${id}i">ID</label>
    <input id="${id}i" class="f-id" name="${prefix}external_id" placeholder="ID (TCK-42)">
    <label class="sr-only" for="${id}t">Título</label>
    <input id="${id}t" class="f-title" name="${prefix}title" placeholder="Título (opcional)">`;
}
function refInputs(prefix = "") {
  return `<div class="ref-inputs">${refFields(prefix)}</div>`;
}
function readRef(form, prefix = "") {
  const v = (n) => (form.elements[prefix + n]?.value || "").trim();
  if (!v("external_id")) return null;
  const provider = v("provider").toLowerCase().replace(/[^a-z0-9_-]/g, "-") || "general";
  const ref = { provider, kind: v("kind") || "ticket", external_id: v("external_id") };
  if (v("title")) ref.title = v("title");
  return ref;
}

// ================================================================== REGISTRO
const reg = { dayBase: new Map(), todayBase: 0, weekBase: 0, weekStart: null };

async function viewRegistro(root) {
  const since = new Date(); since.setDate(since.getDate() - 13); since.setHours(0, 0, 0, 0);
  const [, running, list] = await Promise.all([
    loadProjects(),
    api("GET", "/v1/timer"),
    api("GET", `/v1/time-entries?from=${encodeURIComponent(since.toISOString())}&limit=200`),
  ]);
  state.running = running;
  const entries = list.items;

  // One source of truth for every total on the page: completed entries are summed
  // once per local day, and the running timer is added live on top. "Hoy" in the
  // cards and the "Hoy" day header therefore always show the same number.
  const now = new Date();
  const todayKey = dateInput(now);
  reg.weekStart = startOfWeek(now);
  const lastWeekStart = new Date(reg.weekStart); lastWeekStart.setDate(lastWeekStart.getDate() - 7);
  reg.dayBase = new Map();
  reg.todayBase = 0; reg.weekBase = 0;
  let weekBill = 0, lastWeek = 0, todayCount = 0;
  for (const e of entries) {
    const k = dayKey(e.started_at);
    const start = new Date(e.started_at);
    if (k === todayKey) todayCount++;
    if (e.is_running) continue;
    const s = e.duration_seconds;
    reg.dayBase.set(k, (reg.dayBase.get(k) || 0) + s);
    if (k === todayKey) reg.todayBase += s;
    if (start >= reg.weekStart) { reg.weekBase += s; if (e.billable) weekBill += s; }
    else if (start >= lastWeekStart) lastWeek += s;
  }
  const runSec = running ? elapsed(running) : 0;
  const runToday = running && dayKey(running.started_at) === todayKey;
  const runWeek = running && new Date(running.started_at) >= reg.weekStart;
  const todaySec = reg.todayBase + (runToday ? runSec : 0);
  const weekSec = reg.weekBase + (runWeek ? runSec : 0);
  const billBase = weekSec || 1;
  if (running?.billable && runWeek) weekBill += runSec;
  const billPct = weekSec ? Math.round((weekBill / billBase) * 100) : 0;

  root.innerHTML = `
    <div class="page-head">
      <h1>Registro de horas</h1>
      <button class="btn secondary" id="add-manual" type="button">${ICON.plus}<span>Registro manual</span></button>
    </div>
    ${state.projects.length ? timerPanel(running) : `
      <div class="panel empty-state">Primero crea un proyecto para empezar a registrar horas.<br><br>
      <a class="btn" href="#/proyectos">Crear proyecto</a></div>`}
    <section class="stats" aria-label="Resumen">
      <div class="stat">
        <div class="label">Hoy</div>
        <div class="value num" id="stat-today" title="${fmtExact(todaySec)}">${fmtHM(todaySec)}</div>
        <div class="sub">${todayCount ? `${todayCount} ${todayCount === 1 ? "registro" : "registros"}` : "Sin registros aún"}</div>
      </div>
      <div class="stat">
        <div class="label">Esta semana</div>
        <div class="value num" id="stat-week" title="${fmtExact(weekSec)}">${fmtHM(weekSec)}</div>
        <div class="sub">Semana pasada: <span class="num">${fmtHM(lastWeek)}</span></div>
      </div>
      <div class="stat">
        <div class="label">Facturable esta semana</div>
        <div class="value num" title="${fmtExact(weekBill)}">${fmtHM(weekBill)}</div>
        <div class="sub"><span class="num">${billPct}%</span> del total semanal</div>
        <div class="meter" role="meter" aria-label="Porcentaje facturable" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${billPct}"><span style="width:${billPct}%"></span></div>
      </div>
    </section>
    <section id="hub" aria-label="Planificado en novaFlow"></section>
    <div id="entries">${entriesHtml(entries)}</div>
    ${list.total > entries.length ? `<p class="muted">Mostrando los ${entries.length} registros más recientes de las últimas 2 semanas.</p>` : ""}`;

  $("#add-manual").onclick = () => state.projects.length ? entryModal(null) : toast("Crea un proyecto primero", "err");
  bindTimer(root);
  bindEntries(root, entries);
  renderHub($("#hub", root)).catch((err) => { const el = $("#hub"); if (el) el.innerHTML = `<div class="panel error">${esc(errorText(err))}</div>`; });
  tickRegistro();
  state.tick = setInterval(tickRegistro, 1000);
}

function tickRegistro() {
  const r = state.running;
  if (!r) { document.title = "Timetrack · Registro de horas"; return; }
  const secs = elapsed(r);
  const k = dayKey(r.started_at);
  const set = (sel, v) => { const el = $(sel); if (el) el.textContent = v; };
  set("#clock", fmtClock(secs));
  set(`[data-live="${r.id}"]`, fmtHM(secs));
  set(`[data-day-total="${k}"]`, fmtHM((reg.dayBase.get(k) || 0) + secs));
  if (k === dateInput(new Date())) set("#stat-today", fmtHM(reg.todayBase + secs));
  if (new Date(r.started_at) >= reg.weekStart) set("#stat-week", fmtHM(reg.weekBase + secs));
  document.title = `${fmtClock(secs)} · Timetrack`;
}


// ------------------------------------------------------------------ novaFlow
const STAGES = { backlog: "Backlog", design: "Diseño", build: "Construcción", test: "Pruebas", deploy: "Despliegue", changes: "Cambios" };

async function renderHub(el, offset = 0) {
  if (!el) return;
  const me = await api("GET", "/v1/hub/me");
  if (!me.linked) {
    el.innerHTML = `
      <form class="panel hub-link" id="hub-link">
        <div>
          <h2>Conecta tu semana de novaFlow</h2>
          <p class="muted">Elige quién eres en novaFlow y aquí verás las horas que tienes planificadas en cada interfaz, con un botón para empezar a registrarlas.</p>
        </div>
        <div class="row">
          <label class="sr-only" for="hub-member">Integrante de novaFlow</label>
          <select id="hub-member" name="member_id" required>
            <option value="">Selecciona tu nombre…</option>
            ${me.members.map((m) => `<option value="${esc(m.id)}">${esc(m.name)}${m.role ? ` · ${esc(m.role)}` : ""}</option>`).join("")}
          </select>
          <button class="btn">Conectar</button>
        </div>
      </form>`;
    $("#hub-link").onsubmit = async (e) => {
      e.preventDefault();
      try { await attempt(() => api("POST", "/v1/hub/link", { member_id: e.target.elements.member_id.value }), "Conectado con novaFlow"); renderHub(el); } catch { /* shown */ }
    };
    return;
  }
  const ws = new Date(reg.weekStart); ws.setDate(ws.getDate() + offset * 7);
  const week = await api("GET", `/v1/hub/week?start=${dateInput(ws)}`);
  const wEnd = new Date(ws); wEnd.setDate(wEnd.getDate() + 6);
  const dm = (d) => d.toLocaleDateString("es", { day: "numeric", month: "short" });
  const title = offset === 0 ? "Planificado esta semana" : offset === -1 ? "Planificado la semana pasada" : `Planificado ${dm(ws)} – ${dm(wEnd)}`;
  const planned = week.items.reduce((a, x) => a + x.planned_hours, 0);
  const logged = week.items.reduce((a, x) => a + x.logged_seconds, 0);
  const cap = Number(week.member?.capacity) || 40;
  const pct = (sec, h) => h ? Math.min(100, Math.round((sec / 3600 / h) * 100)) : 0;
  el.innerHTML = `
    <div class="panel hub">
      <div class="hub-head">
        <div>
          <h2>${title} <span class="muted">· novaFlow</span></h2>
          <p class="muted">${esc(week.member?.name || "")} · <span class="num">${fmtH(planned)}</span> planificadas de <span class="num">${fmtH(cap)}</span> de capacidad · registradas <span class="num">${fmtHM(logged)}</span></p>
        </div>
        <div class="hub-nav">
          <button class="btn ghost sm" type="button" data-hub-week="-1" aria-label="Semana anterior">‹</button>
          <button class="btn ghost sm" type="button" data-hub-week="0" ${offset === 0 ? "disabled" : ""}>Esta semana</button>
          <button class="btn ghost sm" type="button" data-hub-week="1" aria-label="Semana siguiente">›</button>
          <button class="btn ghost sm" type="button" id="hub-unlink">Cambiar persona</button>
        </div>
      </div>
      ${week.items.length ? `<ul class="hub-list">${week.items.map((x) => {
        const p = pct(x.logged_seconds, x.planned_hours);
        const over = x.planned_hours && x.logged_seconds / 3600 > x.planned_hours;
        return `
        <li class="hub-item ${x.running ? "is-running" : ""}">
          <span class="dot" style="background:${esc(hubColor(x.project?.color))}" aria-hidden="true"></span>
          <div class="hub-main">
            <div class="hub-title">${esc(x.integration.name)}${x.integration.blocked ? ` <span class="hub-tag warn">Bloqueada</span>` : ""}</div>
            <div class="muted hub-meta">${esc(x.project?.name || "")} · ${esc(x.integration.technology)} · ${esc(STAGES[x.integration.stage] || x.integration.stage)} · ${x.integration.progress}% avance</div>
            <div class="meter ${over ? "over" : ""}" role="meter" aria-label="Horas registradas sobre planificadas" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}"><span style="width:${p}%"></span></div>
          </div>
          <div class="hub-hours num"><b>${fmtHM(x.logged_seconds)}</b><span class="muted"> / ${fmtH(x.planned_hours)}</span></div>
          ${x.running
            ? `<span class="hub-tag live">En marcha</span>`
            : offset !== 0 ? `<span></span>` : `<button class="btn secondary sm" type="button" data-hub-start="${esc(x.integration.id)}" aria-label="Iniciar temporizador en ${esc(x.integration.name)}">${ICON.play}<span>Iniciar</span></button>`}
        </li>`; }).join("")}</ul>`
      : `<p class="muted" style="margin:0">No tienes horas planificadas en novaFlow para ${offset === 0 ? "esta semana" : "esa semana"}. Se cargan en novaFlow → Mi Semana.</p>`}
    </div>`;
  $$("[data-hub-week]", el).forEach((b) => b.onclick = () => {
    const d = Number(b.dataset.hubWeek);
    renderHub(el, d === 0 ? 0 : offset + d).catch((err) => toast(errorText(err), "err"));
  });
  $("#hub-unlink").onclick = async () => {
    try { await attempt(() => api("DELETE", "/v1/hub/link")); renderHub(el); } catch { /* shown */ }
  };
  $$("[data-hub-start]", el).forEach((b) => b.onclick = async () => {
    b.disabled = true;
    try {
      await attempt(() => api("POST", "/v1/hub/start", { integration_id: b.dataset.hubStart, billable: true }), "Temporizador iniciado");
      route();
    } catch { b.disabled = false; }
  });
}

const fmtH = (h) => `${Number(h).toLocaleString("es", { maximumFractionDigits: 1 })} h`;
const HUB_COLORS = { blue: "#2563eb", teal: "#0d9488", violet: "#7c3aed", amber: "#d97706", rose: "#e11d48", cyan: "#0891b2", indigo: "#4f46e5", orange: "#ea580c", emerald: "#059669", sky: "#0284c7", slate: "#475569", green: "#16a34a", red: "#dc2626", purple: "#9333ea", pink: "#db2777", fuchsia: "#c026d3", lime: "#65a30d", yellow: "#ca8a04" };
const hubColor = (name) => HUB_COLORS[name] || "#475467";

function startOfWeek(d) {
  const x = new Date(d); const day = (x.getDay() + 6) % 7; // Monday = 0
  x.setDate(x.getDate() - day); x.setHours(0, 0, 0, 0); return x;
}

function timerPanel(running) {
  const r = running;
  const projectId = r?.project_id || localStorage.getItem("tt_last_project") || state.projects[0]?.id;
  const color = projectById(projectId)?.color || state.projects[0]?.color || "#98a2b3";
  return `
    <form class="panel timer ${r ? "is-running" : ""}" id="timer-form" autocomplete="off" aria-label="Temporizador">
      <div class="timerbar">
        <label class="sr-only" for="t-desc">Descripción de la tarea</label>
        <input id="t-desc" class="desc" name="description" placeholder="¿En qué estás trabajando?"
               value="${esc(r?.description || "")}" ${r ? "disabled" : ""} maxlength="2000">
        <div class="proj-select">
          <span class="dot" id="t-dot" style="background:${esc(color)}" aria-hidden="true"></span>
          <label class="sr-only" for="t-proj">Proyecto</label>
          <select id="t-proj" name="project_id" ${r ? "disabled" : ""}>${projectOptions(projectId)}</select>
        </div>
        <div class="timer-clock num" id="clock" role="timer" aria-label="Tiempo transcurrido">${fmtClock(r ? elapsed(r) : 0)}</div>
        ${r
          ? `<button class="btn big stop" type="submit">${ICON.stop}<span>Detener</span></button>`
          : `<button class="btn big" type="submit">${ICON.play}<span>Iniciar</span></button>`}
      </div>
      <div class="timer-extra">
        ${r ? `
          <span class="status-dot" aria-hidden="true"></span>
          <span class="muted">En marcha desde las <b class="num">${fmtTime(r.started_at)}</b></span>
          ${r.billable ? `<span class="bill on" title="Facturable">$<span class="sr-only"> facturable</span></span>` : ""}
          ${r.external_refs.map((x) => refChip(x)).join("")}
          <button class="btn ghost sm push-right" type="button" data-edit="${r.id}">${ICON.edit}<span>Editar</span></button>`
        : `
          <label class="switch">
            <input type="checkbox" name="billable" role="switch">
            <span class="track" aria-hidden="true"></span>Facturable
          </label>
          <span class="vsep" aria-hidden="true"></span>
          <fieldset class="link-group">
            <legend>Vincular a</legend>
            ${refFields()}
          </fieldset>`}
      </div>
    </form>`;
}

function bindTimer(root) {
  const form = $("#timer-form", root);
  if (!form) return;
  const sel = form.elements.project_id;
  if (sel) sel.onchange = () => { $("#t-dot").style.background = projectById(sel.value)?.color || "#98a2b3"; };
  $$("[data-edit]", form).forEach((b) => b.onclick = () => entryModal(state.running));
  form.onsubmit = async (e) => {
    e.preventDefault();
    const btn = $("button[type=submit]", form);
    btn.disabled = true;
    try {
      if (state.running) {
        const done = await attempt(() => api("POST", "/v1/timer/stop", {}));
        toast(`Tiempo registrado: ${fmtHM(done.duration_seconds)}`);
      } else {
        const ref = readRef(form);
        const body = {
          project_id: sel.value,
          description: form.elements.description.value.trim() || null,
          billable: form.elements.billable.checked,
          external_refs: ref ? [ref] : [],
        };
        localStorage.setItem("tt_last_project", body.project_id);
        await attempt(() => api("POST", "/v1/timer/start", body), "Temporizador iniciado");
      }
      route();
    } catch { btn.disabled = false; }
  };
}

function entriesHtml(entries) {
  if (!entries.length) return `<div class="panel empty-state">Aún no hay registros en las últimas dos semanas.</div>`;
  const byDay = new Map();
  for (const e of entries) {
    const k = dayKey(e.started_at);
    if (!byDay.has(k)) byDay.set(k, []);
    byDay.get(k).push(e);
  }
  return [...byDay].map(([k, list]) => {
    const total = (reg.dayBase.get(k) || 0) + list.filter((e) => e.is_running).reduce((s, e) => s + elapsed(e), 0);
    return `
    <section class="panel flush day" aria-label="${esc(dayLabel(k))}">
      <header class="day-head"><h3>${esc(dayLabel(k))}</h3><span class="num" data-day-total="${k}">${fmtHM(total)}</span></header>
      <ul class="entries">${list.map(entryRow).join("")}</ul>
    </section>`;
  }).join("");
}

function entryRow(e) {
  const p = projectById(e.project_id);
  const mine = e.user_id === state.me.user_id;
  const secs = elapsed(e);
  return `
    <li class="entry ${e.is_running ? "running" : ""}">
      <div class="entry-main">
        <div class="desc ${e.description ? "" : "empty"}" title="${esc(e.description || "")}">${esc(e.description || "Sin descripción")}</div>
        <div class="meta">
          <span class="proj"><span class="dot" style="background:${esc(p?.color || "#98a2b3")}" aria-hidden="true"></span>${esc(p?.name || "Proyecto archivado")}</span>
          ${e.external_refs.map((r) => refChip(r)).join("")}
          ${e.is_running ? `<span class="chip live">En marcha</span>` : ""}
          ${mine ? "" : `<span class="chip">${esc(userLabel(e.user_id))}</span>`}
        </div>
      </div>
      <span class="bill ${e.billable ? "on" : ""}" ${e.billable ? `title="Facturable"` : `aria-hidden="true"`}>${e.billable ? `$<span class="sr-only"> facturable</span>` : ""}</span>
      <div class="range num">${fmtTime(e.started_at)} – ${e.ended_at ? fmtTime(e.ended_at) : "ahora"}</div>
      <div class="dur num" title="${fmtExact(secs)}" ${e.is_running ? `data-live="${e.id}"` : ""}>${fmtHM(secs)}</div>
      <div class="actions">
        ${mine && !e.is_running && p ? `<button class="icon-btn" type="button" data-continue="${e.id}" aria-label="Continuar: ${esc(e.description || "registro sin descripción")}" title="Continuar esta tarea">${ICON.play}</button>` : ""}
        ${mine ? `<button class="icon-btn" type="button" data-edit="${e.id}" aria-label="Editar registro" title="Editar">${ICON.edit}</button>` : ""}
      </div>
    </li>`;
}

function bindEntries(root, entries) {
  $$("#entries [data-edit]", root).forEach((b) => b.onclick = () => entryModal(entries.find((x) => x.id === b.dataset.edit)));
  $$("#entries [data-continue]", root).forEach((b) => b.onclick = async () => {
    b.disabled = true;
    try { await continueEntry(entries.find((x) => x.id === b.dataset.continue)); route(); }
    catch { b.disabled = false; }
  });
}

// Start a new timer with the same project, description, billable flag and links.
// If another timer is running it is stopped first, so one click is enough.
async function continueEntry(e) {
  const refs = e.external_refs.map(({ provider, kind, external_id, url, title }) =>
    ({ provider, kind, external_id, ...(url ? { url } : {}), ...(title ? { title } : {}) }));
  if (state.running) await attempt(() => api("POST", "/v1/timer/stop", {}));
  await attempt(() => api("POST", "/v1/timer/start", {
    project_id: e.project_id, description: e.description, billable: e.billable, external_refs: refs,
  }));
  localStorage.setItem("tt_last_project", e.project_id);
  toast(`Continuando: ${e.description || "registro sin descripción"}`);
}

// create (entry = null) or edit an entry
function entryModal(entry) {
  const now = new Date();
  const start = entry ? new Date(entry.started_at) : new Date(now.getTime() - 3600e3);
  const end = entry?.ended_at ? new Date(entry.ended_at) : (entry ? null : now);
  const running = entry && entry.is_running;
  const body = `
    <form id="entry-form" class="form-grid" autocomplete="off">
      <label class="field full">Descripción<input name="description" value="${esc(entry?.description || "")}" maxlength="2000" placeholder="¿Qué hiciste?"></label>
      <label class="field full">Proyecto<select name="project_id">${projectOptions(entry?.project_id || localStorage.getItem("tt_last_project"))}</select></label>
      <label class="field">Fecha<input type="date" name="date" value="${dateInput(start)}" required></label>
      <div class="row">
        <label class="field grow">Inicio<input type="time" name="start" value="${timeInput(start)}" required></label>
        <label class="field grow">Fin${running ? " (en marcha)" : ""}<input type="time" name="end" value="${end ? timeInput(end) : ""}" ${running ? "" : "required"}></label>
      </div>
      <label class="check full"><input type="checkbox" name="billable" ${entry?.billable ? "checked" : ""}> Facturable</label>
      <div class="full">
        <div class="field" style="margin-bottom:6px">Tareas y tickets vinculados</div>
        <div id="refs-list" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
          ${entry ? (entry.external_refs.map((r) => refChip(r, true)).join("") || `<span class="muted">Ninguno</span>`) : ""}
        </div>
        ${refInputs("new_")}
      </div>
      <p class="muted full" style="margin:0;font-size:12px">${running ? "Si indicas una hora de fin, el temporizador se detendrá." : "Si la hora de fin es menor que la de inicio, se entiende que terminó al día siguiente."}</p>
    </form>`;
  const foot = `
    <div>${entry ? `<button class="btn danger-text" id="del-entry" type="button">Eliminar</button>` : ""}</div>
    <div class="row"><button class="btn secondary" type="button" data-close-foot>Cancelar</button>
    <button class="btn" type="submit" form="entry-form">${entry ? "Guardar" : "Agregar"}</button></div>`;
  const m = openModal(entry ? "Editar registro" : "Nuevo registro manual", body, foot);
  $("[data-close-foot]", m).onclick = closeModal;

  const form = $("#entry-form", m);
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    const f = form.elements;
    const s = new Date(`${f.date.value}T${f.start.value}`);
    let e = f.end.value ? new Date(`${f.date.value}T${f.end.value}`) : null;
    if (e && e <= s) e = new Date(e.getTime() + 86400e3);
    const ref = readRef(form, "new_");
    try {
      if (!entry) {
        localStorage.setItem("tt_last_project", f.project_id.value);
        await attempt(() => api("POST", "/v1/time-entries", {
          project_id: f.project_id.value, description: f.description.value.trim() || null,
          billable: f.billable.checked, started_at: s.toISOString(), ended_at: e.toISOString(),
          external_refs: ref ? [ref] : [],
        }), "Registro agregado");
      } else {
        const patch = {
          project_id: f.project_id.value, description: f.description.value.trim() || null,
          billable: f.billable.checked, started_at: s.toISOString(),
        };
        if (e) patch.ended_at = e.toISOString();
        await attempt(() => api("PATCH", `/v1/time-entries/${entry.id}`, patch));
        if (ref) await attempt(() => api("POST", `/v1/time-entries/${entry.id}/external-refs`, ref));
        toast("Cambios guardados");
      }
      closeModal();
      route();
    } catch { /* toast already shown */ }
  };

  $$("[data-remove-ref]", m).forEach((x) => x.onclick = async (ev) => {
    ev.preventDefault(); ev.stopPropagation();
    try {
      await attempt(() => api("DELETE", `/v1/time-entries/${entry.id}/external-refs/${x.dataset.removeRef}`), "Vínculo quitado");
      x.closest(".ref").remove();
      entry.external_refs = entry.external_refs.filter((r) => r.id !== x.dataset.removeRef);
    } catch { /* shown */ }
  });

  const del = $("#del-entry", m);
  if (del) del.onclick = async () => {
    if (!confirm("¿Eliminar este registro? No se puede deshacer.")) return;
    try {
      await attempt(() => api("DELETE", `/v1/time-entries/${entry.id}`), "Registro eliminado");
      closeModal(); route();
    } catch { /* shown */ }
  };
}

// ================================================================== PROYECTOS
async function viewProyectos(root) {
  const all = await loadProjects(true);
  state.projects = all.filter((p) => !p.archived);
  const active = all.filter((p) => !p.archived), archived = all.filter((p) => p.archived);
  const row = (p) => `
    <tr>
      <td><span class="proj" style="color:var(--ink);font-size:14px;font-weight:500"><span class="dot" style="background:${esc(p.color || "#98a2b3")}"></span>${esc(p.name)}</span>
        ${p.description ? `<div class="muted" style="font-size:12.5px;margin-top:3px">${esc(p.description)}</div>` : ""}</td>
      <td>${p.role === "owner" ? "Dueño" : "Miembro"}</td>
      <td class="right">
        <button class="btn ghost sm" data-members="${p.id}">Equipo</button>
        ${p.role === "owner" ? `
          <button class="btn ghost sm" data-edit-project="${p.id}">Editar</button>
          <button class="btn ghost sm" data-archive="${p.id}">${p.archived ? "Reactivar" : "Archivar"}</button>` : ""}
      </td>
    </tr>`;
  root.innerHTML = `
    <div class="page-head"><h1>Proyectos</h1></div>
    <form class="panel" id="new-project" autocomplete="off">
      <h2>Nuevo proyecto</h2>
      <div class="row">
        <label class="field grow">Nombre<input name="name" required maxlength="200" placeholder="p. ej. Cliente ACME"></label>
        <label class="field">Color<input type="color" name="color" value="#2f5bea"></label>
        <button class="btn" type="submit">Crear</button>
      </div>
    </form>
    <div class="panel flush">
      <table><thead><tr><th>Proyecto</th><th>Tu rol</th><th></th></tr></thead>
      <tbody>${active.map(row).join("") || `<tr><td colspan="3" class="empty-state">Sin proyectos activos</td></tr>`}</tbody></table>
    </div>
    ${archived.length ? `<h2 class="muted" style="margin-top:24px">Archivados</h2>
      <div class="panel flush"><table><tbody>${archived.map(row).join("")}</tbody></table></div>` : ""}`;

  $("#new-project").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    try {
      await attempt(() => api("POST", "/v1/projects", { name: f.name.value.trim(), color: f.color.value }), "Proyecto creado");
      route();
    } catch { /* shown */ }
  };
  $$("[data-archive]", root).forEach((b) => b.onclick = async () => {
    const p = all.find((x) => x.id === b.dataset.archive);
    try { await attempt(() => api("PATCH", `/v1/projects/${p.id}`, { archived: !p.archived }), p.archived ? "Proyecto reactivado" : "Proyecto archivado"); route(); } catch { /* shown */ }
  });
  $$("[data-edit-project]", root).forEach((b) => b.onclick = () => projectModal(all.find((x) => x.id === b.dataset.editProject)));
  $$("[data-members]", root).forEach((b) => b.onclick = () => membersModal(all.find((x) => x.id === b.dataset.members)));
}

function projectModal(p) {
  const m = openModal("Editar proyecto", `
    <form id="project-form" class="form-grid">
      <label class="field full">Nombre<input name="name" value="${esc(p.name)}" required maxlength="200"></label>
      <label class="field full">Descripción<textarea name="description" rows="3" maxlength="2000">${esc(p.description || "")}</textarea></label>
      <label class="field">Color<input type="color" name="color" value="${esc(p.color || "#2f5bea")}"></label>
    </form>`, `
    <button class="btn danger-text" id="del-project" type="button">Eliminar proyecto</button>
    <div class="row"><button class="btn secondary" type="button" data-close-foot>Cancelar</button><button class="btn" form="project-form">Guardar</button></div>`);
  $("[data-close-foot]", m).onclick = closeModal;
  $("#project-form", m).onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    try {
      await attempt(() => api("PATCH", `/v1/projects/${p.id}`, { name: f.name.value.trim(), description: f.description.value.trim() || null, color: f.color.value }), "Proyecto actualizado");
      closeModal(); route();
    } catch { /* shown */ }
  };
  $("#del-project", m).onclick = async () => {
    if (!confirm(`¿Eliminar "${p.name}" y TODAS sus horas registradas? No se puede deshacer. Si solo quieres ocultarlo, archívalo.`)) return;
    try { await attempt(() => api("DELETE", `/v1/projects/${p.id}`), "Proyecto eliminado"); closeModal(); route(); } catch { /* shown */ }
  };
}

async function membersModal(p) {
  const members = await attempt(() => api("GET", `/v1/projects/${p.id}/members`));
  const owner = p.role === "owner";
  const m = openModal(`Equipo · ${p.name}`, `
    <table><tbody>${members.map((x) => `
      <tr><td>${esc(userLabel(x.user_id))}<div class="mono muted">${esc(x.user_id)}</div></td>
      <td>${x.role === "owner" ? "Dueño" : "Miembro"}</td>
      <td class="right">${x.role !== "owner" && (owner || x.user_id === state.me.user_id)
        ? `<button class="btn danger-text sm" data-remove-member="${x.user_id}">${x.user_id === state.me.user_id ? "Salir" : "Quitar"}</button>` : ""}</td></tr>`).join("")}
    </tbody></table>
    ${owner ? `<form id="add-member" class="row" style="margin-top:14px">
      <label class="field grow">ID de usuario (UUID de Supabase Auth)<input name="user_id" required pattern="[0-9a-fA-F-]{36}" placeholder="00000000-0000-0000-0000-000000000000"></label>
      <button class="btn">Agregar</button></form>` : ""}`);
  const form = $("#add-member", m);
  if (form) form.onsubmit = async (e) => {
    e.preventDefault();
    try { await attempt(() => api("POST", `/v1/projects/${p.id}/members`, { user_id: e.target.elements.user_id.value.trim() }), "Miembro agregado"); membersModal(p); } catch { /* shown */ }
  };
  $$("[data-remove-member]", m).forEach((b) => b.onclick = async () => {
    try { await attempt(() => api("DELETE", `/v1/projects/${p.id}/members/${b.dataset.removeMember}`), "Miembro quitado"); membersModal(p); } catch { /* shown */ }
  });
}

// ================================================================== REPORTES
const reportState = { preset: "week", from: null, to: null, group: "project", team: false };

function presetRange(preset) {
  const now = new Date();
  if (preset === "week") return [startOfWeek(now), now];
  if (preset === "lastweek") { const s = startOfWeek(now); s.setDate(s.getDate() - 7); const e = new Date(s); e.setDate(e.getDate() + 6); return [s, e]; }
  if (preset === "month") return [new Date(now.getFullYear(), now.getMonth(), 1), now];
  if (preset === "lastmonth") return [new Date(now.getFullYear(), now.getMonth() - 1, 1), new Date(now.getFullYear(), now.getMonth(), 0)];
  return null;
}

async function viewReportes(root) {
  await loadProjects();
  const rs = reportState;
  if (rs.preset !== "custom") { const [a, b] = presetRange(rs.preset); rs.from = dateInput(a); rs.to = dateInput(b); }
  const params = new URLSearchParams({ from: rs.from, to: rs.to, group_by: rs.group, all_users: rs.team });
  const r = await api("GET", `/v1/reports/summary?${params}`);
  const max = Math.max(1, ...r.rows.map((x) => x.total_seconds));
  const pct = r.total_seconds ? Math.round((r.billable_seconds / r.total_seconds) * 100) : 0;

  const label = (row) => {
    if (rs.group === "project") { const p = projectById(row.key); return `<span class="proj" style="color:var(--ink);font-size:14px"><span class="dot" style="background:${esc(p?.color || "#98a2b3")}"></span>${esc(row.label || "Proyecto")}</span>`; }
    if (rs.group === "day") return esc(dayLabel(row.key));
    if (rs.group === "user") return esc(userLabel(row.key));
    if (row.key === "unlinked") return `<span class="muted">Sin tarea ni ticket</span>`;
    const [prov, kind, ...id] = row.key.split(":");
    return `${refChip({ provider: prov, kind, external_id: id.join(":"), title: row.label })}`;
  };

  root.innerHTML = `
    <div class="page-head">
      <h1>Reportes</h1>
      <button class="btn secondary" id="csv" ${r.rows.length ? "" : "disabled"}>Exportar CSV</button>
    </div>
    <div class="panel">
      <div class="row" style="justify-content:space-between">
        <div class="tabs" id="presets">
          ${[["week", "Esta semana"], ["lastweek", "Semana pasada"], ["month", "Este mes"], ["lastmonth", "Mes pasado"], ["custom", "Personalizado"]]
            .map(([k, t]) => `<button data-preset="${k}" class="${rs.preset === k ? "on" : ""}">${t}</button>`).join("")}
        </div>
        <div class="row">
          <input type="date" id="r-from" value="${rs.from}" ${rs.preset === "custom" ? "" : "disabled"} aria-label="Desde">
          <span class="muted">a</span>
          <input type="date" id="r-to" value="${rs.to}" ${rs.preset === "custom" ? "" : "disabled"} aria-label="Hasta">
        </div>
      </div>
      <div class="row" style="justify-content:space-between;margin-top:14px">
        <div class="tabs" id="groups">
          ${[["project", "Por proyecto"], ["day", "Por día"], ["external_ref", "Por tarea / ticket"], ["user", "Por persona"]]
            .map(([k, t]) => `<button data-group="${k}" class="${rs.group === k ? "on" : ""}">${t}</button>`).join("")}
        </div>
        <label class="check"><input type="checkbox" id="team" ${rs.team ? "checked" : ""}> Incluir a mi equipo (proyectos donde soy dueño)</label>
      </div>
    </div>
    <div class="stats">
      <div class="stat"><div class="label">Total</div><div class="value num">${fmtHM(r.total_seconds)}</div></div>
      <div class="stat"><div class="label">Facturable</div><div class="value num">${fmtHM(r.billable_seconds)}</div></div>
      <div class="stat"><div class="label">% facturable</div><div class="value num">${pct}%</div></div>
    </div>
    <div class="panel flush">
      ${r.rows.length ? `
        <div class="bar-row" style="background:#fbfbfc;border-radius:var(--radius) var(--radius) 0 0">
          <span class="legend"><span><i style="background:var(--accent)"></i>Facturable</span><span><i style="background:#a9bcf5"></i>No facturable</span></span><span></span><span class="muted right" style="text-align:right">Horas</span>
        </div>
        ${r.rows.map((row) => `
          <div class="bar-row">
            <div style="min-width:0;overflow:hidden">${label(row)}</div>
            <div class="bar-track" title="${fmtHM(row.total_seconds)} · ${row.entries} registros">
              <div class="bar-fill" style="width:${(row.billable_seconds / max) * 100}%"></div>
              <div class="bar-fill nb" style="width:${((row.total_seconds - row.billable_seconds) / max) * 100}%"></div>
            </div>
            <div class="num" style="text-align:right;font-weight:600">${fmtHM(row.total_seconds)}</div>
          </div>`).join("")}`
        : `<div class="empty-state">No hay horas registradas en este periodo.</div>`}
    </div>
    <p class="muted" style="font-size:12px">Los días se cuentan en tu hora local. Un registro vinculado a varias tareas suma en cada una.</p>`;

  $$("[data-preset]", root).forEach((b) => b.onclick = () => { rs.preset = b.dataset.preset; route(); });
  $$("[data-group]", root).forEach((b) => b.onclick = () => { rs.group = b.dataset.group; route(); });
  $("#team").onchange = (e) => { rs.team = e.target.checked; route(); };
  const custom = () => { const a = $("#r-from").value, b = $("#r-to").value; if (a && b) { rs.from = a; rs.to = b; route(); } };
  $("#r-from").onchange = custom; $("#r-to").onchange = custom;
  $("#csv").onclick = () => {
    const lines = [["clave", "etiqueta", "horas", "horas_facturables", "registros"]]
      .concat(r.rows.map((x) => [x.key, x.label || (rs.group === "user" ? userLabel(x.key) : ""), fmtHours(x.total_seconds), fmtHours(x.billable_seconds), x.entries]));
    const csv = lines.map((l) => l.map((v) => `"${String(v).replace(/"/g, '""')}"`).join(";")).join("\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv" }));
    a.download = `reporte_${rs.group}_${rs.from}_${rs.to}.csv`;
    a.click();
  };
}

// ================================================================== INTEGRACIONES
async function viewIntegraciones(root) {
  root.innerHTML = `
    <div class="page-head"><h1>Integraciones</h1></div>
    <p class="muted" style="margin-top:-10px;margin-bottom:20px">Cada registro puede vincularse a una tarea o un ticket de otro sistema. Aquí consultas cuánto tiempo lleva invertido.</p>

    <form class="panel" id="lookup" autocomplete="off">
      <h2>Tiempo invertido en una tarea o ticket</h2>
      <div class="row">${refInputs("l_").replace(/<label class="sr-only" for="\w+t">Título<\/label>\s*<input[^>]*f-title[^>]*>/, "")}<button class="btn">Consultar</button></div>
      <div id="lookup-out" style="margin-top:12px"></div>
    </form>

    <div class="panel">
      <h2>Conexión automática con otros sistemas</h2>
      <p class="muted" style="margin:0">Las API keys y los webhooks para conectar el gestor de tareas y la tiquera necesitan un servidor. Llegarán en una próxima versión con Supabase Edge Functions; la base de datos ya está preparada para ello.</p>
    </div>`;

  $("#lookup").onsubmit = async (e) => {
    e.preventDefault();
    const ref = readRef(e.target, "l_");
    if (!ref) return toast("Escribe el ID de la tarea o ticket", "err");
    try {
      const r = await attempt(() => api("GET", `/v1/external/${encodeURIComponent(ref.provider)}/${ref.kind}/${encodeURIComponent(ref.external_id)}/time`));
      $("#lookup-out").innerHTML = r.entries ? `
        <div class="stats" style="margin:0">
          <div class="stat"><div class="label">Total</div><div class="value num">${fmtHM(r.total_seconds)}</div></div>
          <div class="stat"><div class="label">Facturable</div><div class="value num">${fmtHM(r.billable_seconds)}</div></div>
          <div class="stat"><div class="label">Registros</div><div class="value num">${r.entries}${r.running_entries ? ` <span class="chip live">${r.running_entries} en marcha</span>` : ""}</div></div>
        </div>
        <p class="muted" style="margin-bottom:0">${r.by_user.map((u) => `${esc(userLabel(u.key))}: ${fmtHM(u.total_seconds)}`).join(" · ")}</p>`
        : `<p class="muted">No hay horas registradas para <b>${esc(ref.provider)} · ${esc(ref.external_id)}</b>.</p>`;
    } catch { /* shown */ }
  };
}

boot();
