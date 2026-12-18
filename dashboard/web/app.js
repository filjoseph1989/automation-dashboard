// Automation dashboard UI (Phase 1: read-only).
//
// Security: every piece of data from the API (ticket summaries, notes, log
// lines, draft sections) is inserted with textContent via h(); this file
// never uses innerHTML. Links are only rendered for http(s) URLs.
//
// Routes (hash-based):
//   #/                    fleet overview
//   #/a/<id>              automation view, Tickets tab
//   #/a/<id>/logs         Logs tab
//   #/a/<id>/config       Config tab
"use strict";

const STATUSES = [
  ["error", "Errors"],
  ["unclear", "Too Unclear"],
  ["drafted", "Draft Ready"],
  ["pushed", "Pushed to Jira"],
  ["filled", "Already Filled"],
  ["queued", "Queued"],
];
const STATUS_LABEL = Object.fromEntries(STATUSES);
const LOG_LINE_OPTIONS = [100, 200, 500, 1000];
const DEFAULT_POLL_SECONDS = 5;

const state = {
  fleet: [],
  pollSeconds: DEFAULT_POLL_SECONDS,
  lastRefresh: null,
  renderToken: 0, // bumped on navigation so stale responses are dropped
  tickets: { status: "all", search: "", onlyCurrent: false },
  logs: { file: null, lines: 200, follow: true },
  notice: null, // { text, error, results, link, key } from the last action; cleared on navigation
  overview: null, // last overview of the open automation (the drawer reads its actions)
  drawer: null, // { automationId, key, revision } while the drawer is open
  live: null, // { automationId, loading, data, error } from the last Refresh from Jira
  confirming: null, // { automationId, action, key, timer } while waiting for the second click
};

const CONFIRM_SECONDS = 5;

// ----- DOM helpers ---------------------------------------------------------

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2).toLowerCase(), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value);
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const $ = (id) => document.getElementById(id);

function safeUrl(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function badge(text, kind) {
  return h("span", { class: `badge ${kind || ""}` }, text);
}

function errorBox(message) {
  return h("div", { class: "panel error-text", role: "alert" }, message);
}

// ----- Formatting ----------------------------------------------------------

function timeAgo(iso) {
  if (!iso) return "never";
  const then = new Date(iso);
  if (Number.isNaN(then.getTime())) return iso;
  const minutes = Math.floor((Date.now() - then.getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 120) return `${minutes} min ago`;
  if (minutes < 2880) return `${Math.floor(minutes / 60)} h ago`;
  return `${Math.floor(minutes / 1440)} days ago`;
}

function timeEl(iso) {
  const exact = iso ? new Date(iso).toLocaleString() : "";
  return h("span", { title: exact }, timeAgo(iso));
}

function money(value) {
  return typeof value === "number" ? `$${value.toFixed(2)}` : "—";
}

function launchdText(launchd) {
  if (!launchd) return "no schedule";
  if (launchd.error) return `launchd error: ${launchd.error}`;
  if (!launchd.loaded) return "not loaded";
  const every = launchd.run_interval_seconds
    ? ` · every ${Math.round(launchd.run_interval_seconds / 60)} min`
    : "";
  return `loaded${every}`;
}

function launchdBadge(launchd) {
  const ok = launchd && launchd.loaded && !launchd.error;
  const title = launchd && launchd.loaded
    ? `state: ${launchd.state ?? "?"} · runs: ${launchd.runs ?? "?"} · last exit: ${launchd.last_exit_code ?? "?"}`
    : "";
  const el = badge(`launchd: ${launchdText(launchd)}`, ok ? "green" : "amber");
  el.title = title;
  return el;
}

function formatValue(value) {
  if (Array.isArray(value)) return value.join("\n");
  if (value !== null && typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}

// ----- API -----------------------------------------------------------------

// GET by default; pass { method: "POST", body } to run an action. The browser
// adds the Origin header the server requires on POST.
async function api(path, { method = "GET", body } = {}) {
  const response = await fetch(path, {
    method,
    headers: body === undefined
      ? { Accept: "application/json" }
      : { Accept: "application/json", "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    // Non-JSON response; handled below.
  }
  if (!response.ok) {
    throw new Error((data && data.error) || `${response.status} ${response.statusText}`);
  }
  return data;
}

// Runs an action, shows its message under the page header, then refreshes.
async function runAction(automationId, action, button, payload = {}) {
  button.disabled = true;
  try {
    const result = await api(
      `/api/automations/${encodeURIComponent(automationId)}/actions/${encodeURIComponent(action)}`,
      { method: "POST", body: payload },
    );
    state.notice = {
      text: result.message || `${action} done.`,
      error: result.ok === false,
      results: result.results,
      link: safeUrl(result.jira_url),
      key: payload.key,
    };
  } catch (err) {
    state.notice = { text: `${action} failed: ${err.message}`, error: true, key: payload.key };
  }
  await refreshFleet();
  await render();
  if (state.drawer) await openDrawer(state.drawer.automationId, state.drawer.key, state.drawer.revision);
  // Row buttons sit far below the header; bring the result into view.
  const notice = document.querySelector("#view [role=status], #view [role=alert]");
  if (notice) notice.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

// The result of the last action: its message, plus per-section results and a
// Jira link when the action returned them (push).
function noticeEl(notice) {
  return h("div", { class: "panel", role: notice.error ? "alert" : "status" },
  h("div", { class: notice.error ? "error-text" : "muted" }, notice.text),
  notice.results && h("table", { class: "kv" }, h("tbody", {},
    Object.entries(notice.results).map(([section, result]) =>
      h("tr", {}, h("th", {}, section),
        h("td", { class: result.startsWith("failed") ? "error-text" : "" }, result))))),
  notice.link && h("a", { href: notice.link, target: "_blank", rel: "noopener noreferrer" }, "Open in Jira ↗"));
}

// ----- Routing -------------------------------------------------------------

function parseRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  if (parts[0] === "a" && parts[1]) {
    const tab = ["logs", "config"].includes(parts[2]) ? parts[2] : "tickets";
    return { view: "automation", id: parts[1], tab };
  }
  return { view: "overview" };
}

function automationHref(id, tab) {
  const base = `#/a/${encodeURIComponent(id)}`;
  return tab && tab !== "tickets" ? `${base}/${tab}` : base;
}

async function render() {
  const token = ++state.renderToken;
  const route = parseRoute();
  renderNav(route);
  try {
    if (route.view === "automation") await renderAutomation(route, token);
    else renderOverview();
  } catch (err) {
    if (token === state.renderToken) $("view").replaceChildren(errorBox(err.message));
  }
}

// ----- Sidebar -------------------------------------------------------------

function renderNav(route) {
  for (const link of document.querySelectorAll("[data-nav]")) {
    link.classList.toggle("active", route.view === link.dataset.nav);
  }
  $("nav-automations").replaceChildren(
    ...state.fleet.map((a) =>
      h("a", {
        class: `nav-link${route.view === "automation" && route.id === a.id ? " active" : ""}`,
        href: automationHref(a.id),
        title: a.run_state,
      }, h("span", { class: `dot ${a.run_state}` }), a.name),
    ),
  );
}

function renderRefreshStatus(error) {
  const el = $("refresh-status");
  el.className = error ? "error-text" : "muted";
  el.textContent = error
    ? `Refresh failed: ${error}`
    : state.lastRefresh ? `Updated ${state.lastRefresh.toLocaleTimeString()}` : "";
}

// ----- Fleet overview ------------------------------------------------------

function renderOverview() {
  const fleet = state.fleet;
  const count = (runState) => fleet.filter((a) => a.run_state === runState).length;
  const attention = fleet.reduce((sum, a) => sum + (a.attention_needed || 0) + (a.error ? 1 : 0), 0);
  const spend = fleet.reduce((sum, a) => sum + (a.today_cost_usd || 0), 0);

  const stat = (value, label, cls = "") =>
    h("div", { class: `stat ${cls}` }, h("div", { class: "stat-value" }, value), h("div", { class: "stat-label" }, label));

  $("view").replaceChildren(
    h("div", { class: "page-header" }, h("h1", {}, "Overview")),
    h("div", { class: "stats" },
      stat(fleet.length, "Automations enabled"),
      stat(count("running"), "Running"),
      stat(count("paused"), "Paused"),
      stat(attention, "Need attention", attention ? "attention" : ""),
      stat(money(spend), "LLM spend today"),
    ),
    fleet.length
      ? h("div", { class: "cards" }, fleet.map(fleetCard))
      : h("div", { class: "panel empty" }, "No enabled automations in automations.toml."),
  );
}

function fleetCard(a) {
  const counts = a.counts || {};
  const countText = STATUSES
    .filter(([key]) => counts[key])
    .map(([key, label]) => `${counts[key]} ${label.toLowerCase()}`)
    .join(" · ") || "no current tickets";

  return h("div", { class: "panel card" },
    h("div", { class: "card-title" },
      h("span", { class: `dot ${a.run_state}` }),
      h("h2", {}, a.name),
    ),
    a.description && h("div", { class: "muted" }, a.description),
    a.error
      ? h("div", { class: "error-text" }, a.error)
      : h("dl", { class: "card-meta" },
          h("dt", {}, "Status"), h("dd", {}, badge(a.run_state, a.run_state), " ", a.mode && badge(a.mode, a.mode)),
          h("dt", {}, "Schedule"), h("dd", {}, launchdText(a.launchd)),
          h("dt", {}, "Last run"), h("dd", {}, timeEl(a.last_run)),
          h("dt", {}, "Tickets"), h("dd", {}, countText),
          h("dt", {}, "Attention"), h("dd", { class: a.attention_needed ? "error-text" : "" }, a.attention_needed ?? 0),
          h("dt", {}, "Spend today"), h("dd", {}, money(a.today_cost_usd)),
        ),
    h("div", { class: "card-actions" }, h("a", { class: "button", href: automationHref(a.id) }, "Open")),
  );
}

// ----- Automation view -----------------------------------------------------

async function renderAutomation(route, token) {
  const overview = await api(`/api/automations/${encodeURIComponent(route.id)}/overview`);
  if (token !== state.renderToken) return;
  state.overview = overview;

  const tabs = h("nav", { class: "tabs" },
    [["tickets", "Tickets"], ["logs", "Logs"], ["config", "Config"]].map(([tab, label]) =>
      h("a", { class: `tab${route.tab === tab ? " active" : ""}`, href: automationHref(route.id, tab) }, label)),
  );

  const content = h("div", {});
  $("view").replaceChildren(automationHeader(overview), tabs, content);

  if (route.tab === "logs") await renderLogsTab(route.id, content, token);
  else if (route.tab === "config") renderConfigTab(overview, content);
  else renderTicketsTab(overview, content);
}

function automationHeader(o) {
  const today = o.today || {};
  const counts = o.counts || {};
  const stat = (value, label, cls = "") =>
    h("div", { class: `stat ${cls}` }, h("div", { class: "stat-value" }, value), h("div", { class: "stat-label" }, label));

  return h("div", {},
    h("div", { class: "page-header" },
      h("h1", {}, o.name),
      o.mode && badge(o.mode, o.mode),
      badge(o.run_state, o.run_state),
      launchdBadge(o.launchd),
      h("span", { class: "muted" }, "Last cycle ", timeEl(o.last_run)),
      h("span", { class: "spacer" }),
      runButton(o),
      pauseButton(o),
    ),
    state.notice && noticeEl(state.notice),
    o.description && h("p", { class: "muted" }, o.description),
    h("div", { class: "stats" },
      STATUSES.map(([key, label]) =>
        stat(counts[key] ?? 0, label, key === "error" && counts[key] ? "attention" : "")),
      stat(money(today.cost_usd), `Spend today · ${today.claude_runs ?? 0} Claude runs · ${today.cycles ?? 0} cycles`),
    ),
  );
}

// "Run Cycle Now" needs two clicks because a cycle can spend money on Claude:
// the first click arms it ("Confirm run?") for CONFIRM_SECONDS, the second
// runs it. A page-blocking confirm() dialog is deliberately avoided.
function runButton(o) {
  if (!(o.actions || []).includes("run")) return null;
  const armed = isArmed(o.id, "run");
  const blockedReason = runBlockedReason(o);

  const button = h("button", {
    type: "button",
    class: "button",
    disabled: Boolean(blockedReason),
    title: blockedReason || (armed
      ? "Click again to start a cycle now"
      : "Start one cycle now (may call Claude and cost money)"),
    onClick: () => {
      if (!armed) {
        armConfirmation(o.id, "run");
        return;
      }
      clearConfirmation();
      runAction(o.id, "run", button);
    },
  }, armed ? "Confirm run?" : "Run Cycle Now");
  return button;
}

// Why a cycle or re-plan can't start right now, or null if it can.
function runBlockedReason(o) {
  if (o.run_state === "paused") return "Resume the automation first";
  if (o.run_state === "running") return "A cycle is already running";
  return null;
}

function isArmed(automationId, action, key = null) {
  const c = state.confirming;
  return Boolean(c && c.automationId === automationId && c.action === action && c.key === key);
}

function armConfirmation(automationId, action, key = null) {
  clearConfirmation();
  const timer = setTimeout(() => { state.confirming = null; render(); }, CONFIRM_SECONDS * 1000);
  state.confirming = { automationId, action, key, timer };
  render();
}

function clearConfirmation() {
  if (state.confirming) clearTimeout(state.confirming.timer);
  state.confirming = null;
}

// Re-plans one ticket (run.sh --ticket KEY --force). Same two-click
// confirmation as Run Cycle Now, armed for one ticket at a time.
function replanButton(o, key) {
  if (!(o.actions || []).includes("plan")) return null;
  const armed = isArmed(o.id, "plan", key);
  const blockedReason = runBlockedReason(o);
  const button = h("button", {
    type: "button",
    class: "button",
    disabled: Boolean(blockedReason),
    title: blockedReason || (armed
      ? `Click again to re-plan ${key}`
      : `Plan ${key} again, even if unchanged (may call Claude and cost money)`),
    onClick: () => {
      if (!armed) {
        armConfirmation(o.id, "plan", key);
        return;
      }
      clearConfirmation();
      runAction(o.id, "plan", button, { key });
    },
  }, armed ? "Confirm re-plan?" : "Re-plan");
  return button;
}

// Pushes the latest draft to Jira (run.sh push KEY); only empty sections are
// filled. Two clicks, like Run and Re-plan. Allowed while paused, as in
// auto-plan. Row buttons keep their armed state in `state` because polling
// re-renders the table; the drawer isn't re-rendered, so its button keeps the
// armed state itself.
function pushButton(o, key, { inDrawer = false } = {}) {
  if (!(o.actions || []).includes("push")) return null;
  const blockedReason = o.run_state === "running" ? "A cycle is running; try again when it finishes" : null;
  let armed = !inDrawer && isArmed(o.id, "push", key);
  let timer = null;

  const label = () => (armed ? "Confirm push?" : "Push to Jira");
  const button = h("button", {
    type: "button",
    class: "button",
    disabled: Boolean(blockedReason),
    title: blockedReason || `Write the latest draft into ${key}'s empty Jira sections`,
    onClick: () => {
      if (!armed) {
        if (!inDrawer) {
          armConfirmation(o.id, "push", key);
          return;
        }
        armed = true;
        button.textContent = label();
        timer = setTimeout(() => { armed = false; button.textContent = label(); }, CONFIRM_SECONDS * 1000);
        return;
      }
      clearTimeout(timer);
      clearConfirmation();
      runAction(o.id, "push", button, { key });
    },
  }, label());
  return button;
}

// Shows "Pause" or "Resume" depending on the current state; hidden when the
// adapter doesn't offer the action.
function pauseButton(o) {
  const action = o.run_state === "paused" ? "resume" : "pause";
  if (!(o.actions || []).includes(action)) return null;
  const button = h("button", {
    type: "button",
    class: "button",
    title: action === "pause"
      ? "Stop new cycles from starting (a running cycle finishes first)"
      : "Let scheduled cycles run again",
    onClick: () => runAction(o.id, action, button),
  }, action === "pause" ? "Pause" : "Resume");
  return button;
}

// ----- Tickets tab ---------------------------------------------------------

function renderTicketsTab(overview, container) {
  const items = overview.items || [];
  const filters = state.tickets;
  const tableHolder = h("div", { class: "table-wrap" });

  const chips = h("div", { class: "toolbar" });
  const search = h("input", {
    type: "search",
    placeholder: "Search key, summary, note…",
    value: filters.search,
    "aria-label": "Search tickets",
    onInput: (e) => { filters.search = e.target.value; update(); },
  });
  const onlyCurrent = h("input", {
    type: "checkbox",
    checked: filters.onlyCurrent,
    onChange: (e) => { filters.onlyCurrent = e.target.checked; update(); },
  });

  function update() {
    const pool = filters.onlyCurrent ? items.filter((i) => i.current) : items;
    chips.replaceChildren(
      ...[["all", "All"], ...STATUSES].map(([key, label]) => {
        const n = key === "all" ? pool.length : pool.filter((i) => i.status === key).length;
        return h("button", {
          type: "button",
          class: `filter-chip${filters.status === key ? " active" : ""}`,
          onClick: () => { filters.status = key; update(); },
        }, `${label} (${n})`);
      }),
    );
    const query = filters.search.trim().toLowerCase();
    const rows = pool.filter((i) =>
      (filters.status === "all" || i.status === filters.status) &&
      (!query || [i.key, i.summary, i.note].some((v) => (v || "").toLowerCase().includes(query))));
    tableHolder.replaceChildren(ticketTable(overview, rows));
  }

  container.replaceChildren(
    livePanel(overview),
    h("div", { class: "panel" },
      h("div", { class: "toolbar" },
        search,
        h("label", {}, onlyCurrent, "Only tickets still matching the JQL"),
        refreshJiraButton(overview),
      ),
      chips,
      tableHolder,
    ),
  );
  update();
}

// ----- Live from Jira -------------------------------------------------------

// Read-only preview of what the next cycle would see (run.sh list). No
// confirmation: it doesn't call Claude or change anything.
function refreshJiraButton(o) {
  if (!(o.actions || []).includes("refresh-jira")) return null;
  const loading = Boolean(state.live && state.live.automationId === o.id && state.live.loading);
  return h("button", {
    type: "button",
    class: "button",
    disabled: loading,
    title: "Ask Jira which tickets match the JQL right now (read-only, no Claude)",
    onClick: () => refreshFromJira(o.id),
  }, loading ? "Checking Jira…" : "Refresh from Jira");
}

async function refreshFromJira(automationId) {
  const previous = state.live && state.live.automationId === automationId ? state.live : {};
  state.live = { ...previous, automationId, loading: true };
  render();
  try {
    const data = await api(
      `/api/automations/${encodeURIComponent(automationId)}/actions/refresh-jira`,
      { method: "POST", body: {} },
    );
    state.live = { automationId, data };
  } catch (err) {
    state.live = { automationId, error: err.message };
  }
  render();
}

// Kept in `state`, so it survives auto-refresh until the next Refresh.
function livePanel(o) {
  const live = state.live && state.live.automationId === o.id ? state.live : null;
  if (!live || (!live.data && !live.error)) return null;
  if (live.error) return errorBox(live.error);

  const { data } = live;
  const jiraServer = o.config && o.config.jira_server;
  const tickets = data.tickets || [];
  return h("div", { class: "panel" },
    h("div", { class: "toolbar" },
      h("h2", {}, "Live from Jira"),
      h("span", { class: "muted" }, data.message, " · checked ", timeEl(data.checked_at)),
    ),
    tickets.length
      ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ["Ticket", "auto-plan status", "To plan", "Summary"].map((t) => h("th", {}, t)))),
          h("tbody", {}, tickets.map((t) => {
            const url = jiraServer ? safeUrl(`${String(jiraServer).replace(/\/+$/, "")}/browse/${t.key}`) : null;
            return h("tr", {},
              h("td", {}, url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, t.key) : t.key),
              h("td", {}, badge(STATUS_LABEL[t.status] || t.status, t.status)),
              h("td", {}, t.to_plan.length ? t.to_plan.join(", ") : h("span", { class: "muted" }, "all filled")),
              h("td", { class: "note" }, t.summary));
          })),
        ))
      : h("div", { class: "empty" }, "No tickets match the JQL right now."),
  );
}

function ticketTable(overview, rows) {
  if (!rows.length) return h("div", { class: "empty" }, "No tickets match.");
  return h("table", {},
    h("thead", {}, h("tr", {},
      ["Ticket", "Status", "Risk", "Note", "Attempts", "Last run", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, rows.map((item) => {
      const url = safeUrl(item.jira_url);
      return h("tr", { class: item.current ? "" : "not-current", title: item.current ? "" : "No longer matches the JQL" },
        h("td", {},
          url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, item.key) : item.key,
          item.summary && h("span", { class: "ticket-summary" }, item.summary)),
        h("td", {}, badge(STATUS_LABEL[item.status] || item.status, item.status)),
        h("td", {}, item.risk || "—"),
        h("td", { class: "note" }, item.note || ""),
        h("td", {}, item.attempts ?? 0),
        h("td", { class: "nowrap" }, timeEl(item.last_run)),
        h("td", {}, h("div", { class: "card-actions" },
          h("button", {
            type: "button",
            class: "button",
            onClick: () => openDrawer(overview.id, item.key),
          }, item.has_draft ? "View draft" : "Details"),
          item.status === "drafted" && item.has_draft && pushButton(overview, item.key),
          replanButton(overview, item.key),
        )),
      );
    })),
  );
}

// ----- Ticket drawer -------------------------------------------------------

async function openDrawer(automationId, key, revision) {
  state.drawer = { automationId, key, revision };
  $("drawer-title").textContent = key;
  $("drawer-body").replaceChildren(h("p", { class: "muted" }, "Loading…"));
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = false;

  const query = revision ? `?revision=${encodeURIComponent(revision)}` : "";
  try {
    const item = await api(
      `/api/automations/${encodeURIComponent(automationId)}/items/${encodeURIComponent(key)}${query}`);
    $("drawer-body").replaceChildren(...drawerContent(automationId, item));
  } catch (err) {
    $("drawer-body").replaceChildren(errorBox(err.message));
  }
}

function closeDrawer() {
  state.drawer = null;
  $("drawer").hidden = true;
  $("drawer-backdrop").hidden = true;
}

function drawerContent(automationId, item) {
  const entry = item.entry || {};
  const draft = item.draft || {};
  const out = draft.out || {};
  const url = safeUrl(item.jira_url);
  const nodes = [];
  if (state.notice && state.notice.key === item.key) nodes.push(noticeEl(state.notice));

  nodes.push(h("p", {},
    url && h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Open in Jira ↗"),
    entry.summary && h("div", {}, entry.summary)));

  const meta = [
    ["Status", entry.status && badge(STATUS_LABEL[entry.status] || entry.status, entry.status)],
    ["Risk", entry.risk_total],
    ["Attempts", entry.attempts],
    ["Last run", entry.last_run && timeEl(entry.last_run)],
    ["Version", out.version && `VCP V${out.version}`],
    ["Sections targeted", Array.isArray(draft.empty) && draft.empty.join(", ")],
    ["Signature", entry.signature && h("code", {}, entry.signature)],
  ].filter(([, value]) => value != null && value !== false && value !== "");
  if (meta.length) {
    nodes.push(h("table", { class: "kv" }, h("tbody", {},
      meta.map(([k, v]) => h("tr", {}, h("th", {}, k), h("td", {}, v))))));
  }

  if (entry.error) nodes.push(h("h3", {}, "Error"), h("pre", { class: "section-text error-text" }, entry.error));
  if (entry.reason || out.reason) nodes.push(h("h3", {}, "Why it is unclear"), h("pre", { class: "section-text" }, entry.reason || out.reason));

  if (entry.push && typeof entry.push === "object") {
    nodes.push(h("h3", {}, "Push results"), h("table", { class: "kv" }, h("tbody", {},
      Object.entries(entry.push).map(([section, result]) =>
        h("tr", {}, h("th", {}, section), h("td", {}, String(result)))))));
  }

  if (!item.revisions || !item.revisions.length) {
    nodes.push(h("p", { class: "muted" }, "No draft saved for this ticket."));
    return nodes;
  }

  nodes.push(h("h3", {}, "Draft revision"), h("select", {
    "aria-label": "Draft revision",
    onChange: (e) => openDrawer(automationId, item.key, e.target.value),
  }, item.revisions.map((name, index) =>
    h("option", { value: name, selected: name === item.revision }, index === 0 ? `${name} (latest)` : name))));

  // auto-plan always pushes the latest draft, so only offer Push while it is shown.
  const overview = state.overview && state.overview.id === automationId ? state.overview : null;
  if (overview && entry.status === "drafted") {
    nodes.push(item.revision === item.revisions[0]
      ? h("p", {}, pushButton(overview, item.key, { inDrawer: true }))
      : h("p", { class: "muted" }, "Push always sends the latest draft. Select it to push."));
  }

  if (out.root_cause) nodes.push(h("h3", {}, "Root cause"), h("pre", { class: "section-text" }, out.root_cause));

  if (Array.isArray(out.files) && out.files.length) {
    nodes.push(h("h3", {}, "Target files"), h("ul", { class: "file-list" }, out.files.map((f) => h("li", {}, f))));
  }

  if (out.risk && typeof out.risk === "object") {
    nodes.push(h("h3", {}, "Risk breakdown"), h("table", { class: "kv" }, h("tbody", {},
      ["novelty", "impact", "dependency", "testing", "deployment", "total"]
        .filter((k) => out.risk[k])
        .map((k) => h("tr", {}, h("th", {}, k[0].toUpperCase() + k.slice(1)), h("td", {}, out.risk[k]))))));
  }

  for (const [title, text] of Object.entries(draft.sections || {})) {
    nodes.push(h("h3", {}, title), h("pre", { class: "section-text" }, text));
  }
  return nodes;
}

// ----- Logs tab ------------------------------------------------------------

async function renderLogsTab(automationId, container, token) {
  const logs = state.logs;
  const params = new URLSearchParams({ lines: String(logs.lines) });
  if (logs.file) params.set("file", logs.file);

  let data;
  try {
    data = await api(`/api/automations/${encodeURIComponent(automationId)}/logs?${params}`);
  } catch (err) {
    // The remembered file may belong to another automation or have been deleted.
    if (!logs.file) throw err;
    logs.file = null;
    return renderLogsTab(automationId, container, token);
  }
  if (token !== state.renderToken) return;
  logs.file = data.file;

  const previous = container.querySelector(".log");
  const wasAtBottom = !previous || previous.scrollTop + previous.clientHeight >= previous.scrollHeight - 4;
  const previousScroll = previous ? previous.scrollTop : 0;

  const pre = h("pre", { class: "log" }, data.lines.length ? data.lines.join("\n") : "(empty)");
  container.replaceChildren(h("div", { class: "panel" },
    h("div", { class: "toolbar" },
      h("label", {}, "File",
        h("select", { onChange: (e) => { logs.file = e.target.value; render(); } },
          data.files.map((f) => h("option", { value: f, selected: f === data.file }, f)))),
      h("label", {}, "Lines",
        h("select", { onChange: (e) => { logs.lines = Number(e.target.value); render(); } },
          LOG_LINE_OPTIONS.map((n) => h("option", { value: n, selected: n === logs.lines }, n)))),
      h("label", {},
        h("input", { type: "checkbox", checked: logs.follow, onChange: (e) => { logs.follow = e.target.checked; } }),
        "Auto-refresh"),
    ),
    data.files.length ? pre : h("div", { class: "empty" }, "No log files yet."),
  ));
  pre.scrollTop = wasAtBottom ? pre.scrollHeight : previousScroll;
}

// ----- Config tab ----------------------------------------------------------

function renderConfigTab(overview, container) {
  const entries = Object.entries(overview.config || {});
  container.replaceChildren(h("div", { class: "panel" },
    h("p", { class: "muted" }, "Read-only, non-secret settings from config.toml."),
    entries.length
      ? h("table", { class: "kv" }, h("tbody", {},
          entries.map(([k, v]) => h("tr", {}, h("th", {}, k), h("td", { class: "pre" }, formatValue(v))))))
      : h("div", { class: "empty" }, "No config found."),
  ));
}

// ----- Polling -------------------------------------------------------------

async function refreshFleet() {
  try {
    const data = await api("/api/automations");
    state.fleet = data.automations || [];
    state.pollSeconds = data.poll_interval_seconds || DEFAULT_POLL_SECONDS;
    state.lastRefresh = new Date();
    renderRefreshStatus();
  } catch (err) {
    renderRefreshStatus(err.message);
  }
}

// Refreshes the sidebar and the current view in place, keeping the search
// box focused and leaving the drawer open.
async function poll() {
  if (!document.hidden) {
    await refreshFleet();
    const route = parseRoute();
    const typing = document.activeElement && document.activeElement.matches('input[type="search"]');
    const pausedLogs = route.view === "automation" && route.tab === "logs" && !state.logs.follow;
    if (!typing && !pausedLogs) await render();
    else renderNav(route);
  }
  setTimeout(poll, state.pollSeconds * 1000);
}

// ----- Start ---------------------------------------------------------------

$("drawer-close").addEventListener("click", closeDrawer);
$("drawer-backdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
window.addEventListener("hashchange", () => {
  state.notice = null;
  clearConfirmation();
  closeDrawer();
  render();
});

(async () => {
  await refreshFleet();
  await render();
  setTimeout(poll, state.pollSeconds * 1000);
})();
