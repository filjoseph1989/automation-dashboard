// Automation dashboard UI.
//
// Security: every piece of data from the API (ticket summaries, notes, log
// lines, draft sections, review comments) is inserted with textContent via
// h(); this file never uses innerHTML. Links are only rendered for http(s) URLs.
//
// Routes (hash-based):
//   #/                    fleet overview
//   #/a/<id>              automation view, items tab (Tickets or PRs)
//   #/a/<id>/logs         Logs tab
//   #/a/<id>/config       Config tab
"use strict";

// Each kind of automation has its own words, statuses, table and drawer.
// Statuses are [key, label, badge colour], in the adapter's order. Tables and
// drawers are function declarations further down (hoisted, so usable here).
const PROFILES = [
  {
    kind: "tickets",
    nouns: "tickets",
    tab: "Tickets",
    searchHint: "Search key, summary, note…",
    table: ticketTable,
    drawer: ticketDrawer,
    statuses: [
      ["error", "Errors", "red"],
      ["unclear", "Too Unclear", "amber"],
      ["drafted", "Draft Ready", "amber"],
      ["pushed", "Pushed to Jira", "green"],
      ["filled", "Already Filled", "grey"],
      ["queued", "Queued", "blue"],
    ],
    attention: ["error"],
    currentLabel: "Only tickets still matching the JQL",
    notCurrentTitle: "No longer matches the JQL",
  },
  {
    kind: "prs",
    nouns: "PRs",
    tab: "PRs",
    searchHint: "Search repo, number, note…",
    table: prTable,
    drawer: prDrawer,
    statuses: [
      ["needs_you", "Needs You", "red"],
      ["error", "Errors", "red"],
      ["approved", "Approved", "green"],
      ["ready", "Ready to Approve", "amber"],
      ["waiting_author", "Waiting on Author", "blue"],
      ["waiting_checks", "Waiting on GitHub", "blue"],
      ["seen", "Seen", "grey"],
      ["closed", "Merged / Closed", "grey"],
    ],
    attention: ["needs_you", "error", "ready"],
    currentLabel: "Only PRs still waiting on me",
    notCurrentTitle: "Merged, closed or no longer waiting on you",
  },
  {
    kind: "watch",
    nouns: "tickets or PRs",
    tab: "Tickets & PRs",
    searchHint: "Search key, title, note…",
    table: watchTable,
    drawer: watchDrawer,
    statuses: [
      ["pr_needs_you", "PR Needs You", "red"],
      ["pr_open", "PR Open", "blue"],
      ["in_progress", "In Progress", "amber"],
      ["to_do", "To Do", "grey"],
      ["done", "Done", "green"],
    ],
    attention: ["pr_needs_you"],
    // Everything in the snapshot is current, so there is no "only current" filter.
    currentLabel: null,
    notCurrentTitle: "",
  },
  {
    kind: "slack_text",
    nouns: "weekly texts",
    tab: "Slack Text", // adapters send their own label as tab_label
    searchHint: "",
    // Its own view (a copy box per week) instead of the filterable table.
    view: focusView,
    table: null,
    drawer: focusDrawer,
    statuses: [
      ["latest", "This Week", "green"],
      ["older", "Earlier Weeks", "grey"],
    ],
    attention: [],
    currentLabel: null,
    notCurrentTitle: "",
  },
];

// Every summary and overview has `counts` keyed by its statuses, so the
// profile is the one that knows all of them; no extra field from the server.
function profileFor(o) {
  const keys = Object.keys((o && o.counts) || {});
  return PROFILES.find((p) => keys.length && keys.every((k) => p.statuses.some(([s]) => s === k)))
    || PROFILES[0];
}

function statusBadge(profile, status) {
  const found = profile.statuses.find(([key]) => key === status);
  return found ? badge(found[1], found[2]) : badge(status);
}

const LOG_LINE_OPTIONS = [100, 200, 500, 1000];
const DEFAULT_POLL_SECONDS = 5;

const state = {
  fleet: [],
  pollSeconds: DEFAULT_POLL_SECONDS,
  lastRefresh: null,
  renderToken: 0, // bumped on navigation so stale responses are dropped
  tickets: { status: "all", search: "", onlyCurrent: false },
  logs: { file: null, lines: 200, follow: true },
  notice: null, // { text, error, results, link, itemId } from the last action; cleared on navigation
  overview: null, // last overview of the open automation (the drawer reads its actions)
  drawer: null, // { automationId, itemId, revision } while the drawer is open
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

// `schedule` is the adapter's own wording, for calendar jobs that have no run interval.
function launchdText(launchd, schedule) {
  if (!launchd) return "no schedule";
  if (launchd.error) return `launchd error: ${launchd.error}`;
  if (!launchd.loaded) return "not loaded";
  const every = launchd.run_interval_seconds
    ? ` · every ${Math.round(launchd.run_interval_seconds / 60)} min`
    : schedule ? ` · ${schedule}` : "";
  return `loaded${every}`;
}

function launchdBadge(launchd, schedule) {
  const ok = launchd && launchd.loaded && !launchd.error;
  const title = launchd && launchd.loaded
    ? `state: ${launchd.state ?? "?"} · runs: ${launchd.runs ?? "?"} · last exit: ${launchd.last_exit_code ?? "?"}`
    : "";
  const el = badge(`launchd: ${launchdText(launchd, schedule)}`, ok ? "green" : "amber");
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
// Ticket actions send { key }, PR actions { id }; either names the item.
async function runAction(automationId, action, button, payload = {}) {
  button.disabled = true;
  const itemId = payload.key ?? payload.id;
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
      itemId,
    };
  } catch (err) {
    state.notice = { text: `${action} failed: ${err.message}`, error: true, itemId };
  }
  await refreshFleet();
  await render();
  if (state.drawer) await openDrawer(state.drawer.automationId, state.drawer.itemId, state.drawer.revision);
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
    ...state.fleet.map((a) => navItem(a, route.view === "automation" && route.id === a.id)),
  );
}

const RUN_STATE_LABEL = { idle: "Idle", running: "Running", paused: "Paused", error: "Error" };

// One menu row: an initials tile with a status dot, the short name with its
// context and state below ("Auto-Review" / "GitHub PRs · Idle"), and a count
// of items needing attention.
function navItem(a, active) {
  // "Auto-Review (GitHub PRs)" → title "Auto-Review", context "GitHub PRs".
  const [, title, context] = /^(.*?)\s*(?:\((.*)\))?$/.exec(a.name);
  const initials = title.split(/[\s-]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("");
  const stateLabel = RUN_STATE_LABEL[a.run_state] || a.run_state;
  const attention = (a.attention_needed || 0) + (a.error ? 1 : 0);
  return h("a", {
    class: `nav-item${active ? " active" : ""}`,
    href: automationHref(a.id),
    title: `${a.name} · ${stateLabel}`,
    "aria-current": active ? "page" : null,
  },
  h("span", { class: "nav-icon", "aria-hidden": "true" }, initials, h("span", { class: `dot ${a.run_state}` })),
  h("span", { class: "nav-text" },
    h("span", { class: "nav-title" }, title),
    h("span", { class: "nav-sub" }, [context, stateLabel].filter(Boolean).join(" · "))),
  attention > 0 && h("span", { class: "nav-count", title: `${attention} need attention` }, attention));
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
  const profile = profileFor(a);
  const counts = a.counts || {};
  const countText = profile.statuses
    .filter(([key]) => counts[key])
    .map(([key, label]) => `${counts[key]} ${label.toLowerCase()}`)
    .join(" · ") || `no current ${profile.nouns}`;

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
          h("dt", {}, "Schedule"), h("dd", {}, launchdText(a.launchd, a.schedule)),
          h("dt", {}, "Last run"), h("dd", {}, timeEl(a.last_run)),
          h("dt", {}, a.tab_label || profile.tab), h("dd", {}, countText),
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
  const profile = profileFor(overview);

  const tabs = h("nav", { class: "tabs" },
    [["tickets", overview.tab_label || profile.tab], ["logs", "Logs"], ["config", "Config"]].map(([tab, label]) =>
      h("a", { class: `tab${route.tab === tab ? " active" : ""}`, href: automationHref(route.id, tab) }, label)),
  );

  const content = h("div", {});
  $("view").replaceChildren(automationHeader(overview), tabs, content);

  if (route.tab === "logs") await renderLogsTab(route.id, content, token);
  else if (route.tab === "config") renderConfigTab(overview, content);
  else if (profile.view) profile.view(overview, profile, content);
  else renderItemsTab(overview, profile, content);
}

function automationHeader(o) {
  const profile = profileFor(o);
  const today = o.today || {};
  const counts = o.counts || {};
  const stat = (value, label, cls = "") =>
    h("div", { class: `stat ${cls}` }, h("div", { class: "stat-value" }, value), h("div", { class: "stat-label" }, label));

  return h("div", {},
    h("div", { class: "page-header" },
      h("h1", {}, o.name),
      o.mode && badge(o.mode, o.mode),
      badge(o.run_state, o.run_state),
      launchdBadge(o.launchd, o.schedule),
      h("span", { class: "muted" }, "Last cycle ", timeEl(o.last_run)),
      h("span", { class: "spacer" }),
      runButton(o),
      pauseButton(o),
    ),
    state.notice && noticeEl(state.notice),
    o.description && h("p", { class: "muted" }, o.description),
    h("div", { class: "stats" },
      profile.statuses.map(([key, label]) =>
        stat(counts[key] ?? 0, label, profile.attention.includes(key) && counts[key] ? "attention" : "")),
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

// Starts a background run for one item, with the same two-click confirmation
// as Run Cycle Now, armed for one item at a time. Used for Re-plan (a ticket)
// and Review now (a PR).
function itemRunButton(o, action, itemId, payload, { label, confirmLabel, title }) {
  if (!(o.actions || []).includes(action)) return null;
  const armed = isArmed(o.id, action, itemId);
  const blockedReason = runBlockedReason(o);
  const button = h("button", {
    type: "button",
    class: "button",
    disabled: Boolean(blockedReason),
    title: blockedReason || (armed ? "Click again to confirm" : title),
    onClick: () => {
      if (!armed) {
        armConfirmation(o.id, action, itemId);
        return;
      }
      clearConfirmation();
      runAction(o.id, action, button, payload);
    },
  }, armed ? confirmLabel : label);
  return button;
}

// run.sh --ticket KEY --force
function replanButton(o, key) {
  return itemRunButton(o, "plan", key, { key }, {
    label: "Re-plan",
    confirmLabel: "Confirm re-plan?",
    title: `Plan ${key} again, even if unchanged (may call Claude and cost money)`,
  });
}

// run.sh --pr OWNER/REPO#N --force
// Hidden for merged or closed PRs: auto-review skips them anyway.
function reviewButton(o, item) {
  if (item.status === "closed") return null;
  return itemRunButton(o, "review", item.id, { id: item.id }, {
    label: "Review now",
    confirmLabel: "Confirm review?",
    title: `Review ${item.key} now, even if unchanged (calls Claude; in live mode it posts to GitHub)`,
  });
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

// ----- Items tab (Tickets or PRs) -------------------------------------------

function renderItemsTab(overview, profile, container) {
  const items = overview.items || [];
  const filters = state.tickets;
  // Filters are shared between automations; drop a status this one doesn't have.
  if (filters.status !== "all" && !profile.statuses.some(([key]) => key === filters.status)) {
    filters.status = "all";
  }
  const tableHolder = h("div", { class: "table-wrap" });

  const chips = h("div", { class: "toolbar" });
  const search = h("input", {
    type: "search",
    placeholder: profile.searchHint,
    value: filters.search,
    "aria-label": `Search ${profile.nouns}`,
    onInput: (e) => { filters.search = e.target.value; update(); },
  });
  const onlyCurrent = h("input", {
    type: "checkbox",
    checked: filters.onlyCurrent,
    onChange: (e) => { filters.onlyCurrent = e.target.checked; update(); },
  });

  function update() {
    const pool = filters.onlyCurrent && profile.currentLabel ? items.filter((i) => i.current) : items;
    chips.replaceChildren(
      ...[["all", "All"], ...profile.statuses].map(([key, label]) => {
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
    tableHolder.replaceChildren(rows.length
      ? profile.table(overview, profile, rows)
      : h("div", { class: "empty" }, `No ${profile.nouns} match.`));
  }

  // replaceChildren() would insert a missing live panel as the text "null".
  container.replaceChildren(...[
    sourceErrors(overview),
    livePanel(overview),
    h("div", { class: "panel" },
      h("div", { class: "toolbar" },
        search,
        profile.currentLabel && h("label", {}, onlyCurrent, profile.currentLabel),
        refreshJiraButton(overview),
      ),
      chips,
      tableHolder,
    ),
  ].filter(Boolean));
  update();
}

// Sources the automation couldn't reach in its last cycle (auto-status keeps
// the previous snapshot then, so the list below may be out of date).
function sourceErrors(o) {
  const entries = Object.entries(o.errors || {});
  if (!entries.length) return null;
  return h("div", { class: "panel", role: "alert" },
    entries.map(([source, message]) => h("div", { class: "error-text" },
      `${source} couldn't be reached in the last cycle; showing the previous snapshot. ${message}`)));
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
              h("td", {}, statusBadge(profileFor(o), t.status)),
              h("td", {}, t.to_plan.length ? t.to_plan.join(", ") : h("span", { class: "muted" }, "all filled")),
              h("td", { class: "note" }, t.summary));
          })),
        ))
      : h("div", { class: "empty" }, "No tickets match the JQL right now."),
  );
}

function ticketTable(overview, profile, rows) {
  return h("table", {},
    h("thead", {}, h("tr", {},
      ["Ticket", "Status", "Risk", "Note", "Attempts", "Last run", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, rows.map((item) => {
      const url = safeUrl(item.jira_url);
      return h("tr", { class: item.current ? "" : "not-current", title: item.current ? "" : profile.notCurrentTitle },
        h("td", {},
          url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, item.key) : item.key,
          item.summary && h("span", { class: "ticket-summary" }, item.summary)),
        h("td", {}, statusBadge(profile, item.status)),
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

function prTable(overview, profile, rows) {
  return h("table", {},
    h("thead", {}, h("tr", {},
      ["Pull request", "Status", "Round", "Note", "Last activity", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, rows.map((item) => {
      const url = safeUrl(item.url);
      return h("tr", { class: item.current ? "" : "not-current", title: item.current ? "" : profile.notCurrentTitle },
        h("td", {}, url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, item.key) : item.key),
        h("td", {}, statusBadge(profile, item.status)),
        h("td", {}, item.round ?? "—"),
        h("td", { class: "note" }, item.note || ""),
        h("td", { class: "nowrap" }, timeEl(item.last_run)),
        h("td", {}, h("div", { class: "card-actions" },
          h("button", {
            type: "button",
            class: "button",
            onClick: () => openDrawer(overview.id, item.id),
          }, item.has_draft ? "View draft" : "Details"),
          reviewButton(overview, item),
        )),
      );
    })),
  );
}

// auto-status: my Jira tickets and my own PRs, from its last snapshot.
function watchTable(overview, profile, rows) {
  return h("table", {},
    h("thead", {}, h("tr", {},
      ["Ticket / PR", "Status", "Note", "Updated", ""].map((t) => h("th", {}, t)))),
    h("tbody", {}, rows.map((item) => {
      const url = safeUrl(item.url);
      return h("tr", {},
        h("td", {},
          url ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, item.key) : item.key,
          item.summary && h("span", { class: "ticket-summary" }, item.summary)),
        h("td", {}, statusBadge(profile, item.status)),
        h("td", { class: "note" }, item.note || ""),
        h("td", { class: "nowrap" }, timeEl(item.last_run)),
        h("td", {}, h("button", {
          type: "button",
          class: "button",
          onClick: () => openDrawer(overview.id, item.id),
        }, "Details")),
      );
    })),
  );
}

// auto-weekly-focus and auto-friday-accomplishment: the Slack text per week, newest first, each with a Copy
// button. Polling re-renders every few seconds, so "Copied" is kept in `state`.
function focusView(overview, profile, container) {
  const items = overview.items || [];
  if (!items.length) {
    container.replaceChildren(...[sourceErrors(overview),
      h("div", { class: "panel empty" }, `Nothing yet. It runs on a schedule (${overview.schedule || "see Config"}), or click Run Cycle Now.`)].filter(Boolean));
    return;
  }
  const [latest, ...older] = items;
  container.replaceChildren(...[
    sourceErrors(overview),
    h("div", { class: "panel" },
      h("div", { class: "toolbar" },
        h("h2", {}, latest.key),
        statusBadge(profile, latest.status),
        h("span", { class: "muted" }, latest.note, " · ", timeEl(latest.last_run)),
        h("span", { class: "spacer" }),
        copyButton(latest),
      ),
      h("pre", { class: "focus-text" }, latest.text || "(no tickets)"),
    ),
    older.length && h("div", { class: "panel" },
      h("h2", {}, "Earlier weeks"),
      older.map((item) => h("details", { class: "focus-week" },
        h("summary", {}, `${item.key} · ${item.note} `, timeEl(item.last_run)),
        h("div", { class: "toolbar" }, h("span", { class: "spacer" }), copyButton(item)),
        h("pre", { class: "focus-text" }, item.text || "(no tickets)"),
      ))),
  ].filter(Boolean));
}

function copyButton(item) {
  const copied = state.copied && state.copied.id === item.id && Date.now() < state.copied.until;
  return h("button", {
    type: "button",
    class: "button",
    title: "Copy for Slack",
    onClick: async (e) => {
      const button = e.currentTarget;
      try {
        await navigator.clipboard.writeText(item.text || "");
        state.copied = { id: item.id, until: Date.now() + 3000 };
        button.textContent = "Copied ✓";
      } catch {
        button.textContent = "Copy failed: select the text";
      }
    },
  }, copied ? "Copied ✓" : "Copy");
}

function focusDrawer(overview, profile, item) {
  return [h("pre", { class: "focus-text" }, item.text || "(no tickets)")];
}

// ----- Item drawer ---------------------------------------------------------

async function openDrawer(automationId, itemId, revision) {
  state.drawer = { automationId, itemId, revision };
  $("drawer-title").textContent = itemId;
  $("drawer-body").replaceChildren(h("p", { class: "muted" }, "Loading…"));
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = false;

  const overview = state.overview && state.overview.id === automationId ? state.overview : null;
  const profile = profileFor(overview);
  const query = revision ? `?revision=${encodeURIComponent(revision)}` : "";
  try {
    const item = await api(
      `/api/automations/${encodeURIComponent(automationId)}/items/${encodeURIComponent(itemId)}${query}`);
    $("drawer-title").textContent = item.key;
    const nodes = profile.drawer(overview, profile, item);
    if (state.notice && state.notice.itemId === itemId) nodes.unshift(noticeEl(state.notice));
    $("drawer-body").replaceChildren(...nodes);
  } catch (err) {
    $("drawer-body").replaceChildren(errorBox(err.message));
  }
}

function closeDrawer() {
  state.drawer = null;
  $("drawer").hidden = true;
  $("drawer-backdrop").hidden = true;
}

// Shared by both drawers: pick another draft revision.
function revisionSelect(item) {
  return h("select", {
    "aria-label": "Draft revision",
    onChange: (e) => openDrawer(state.drawer.automationId, state.drawer.itemId, e.target.value),
  }, item.revisions.map((name, index) =>
    h("option", { value: name, selected: name === item.revision }, index === 0 ? `${name} (latest)` : name)));
}

function kvTable(rows) {
  const shown = rows.filter(([, value]) => value != null && value !== false && value !== "");
  return shown.length
    ? h("table", { class: "kv" }, h("tbody", {}, shown.map(([k, v]) => h("tr", {}, h("th", {}, k), h("td", {}, v)))))
    : null;
}

function ticketDrawer(overview, profile, item) {
  const entry = item.entry || {};
  const draft = item.draft || {};
  const out = draft.out || {};
  const url = safeUrl(item.jira_url);
  const nodes = [];

  nodes.push(h("p", {},
    url && h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Open in Jira ↗"),
    entry.summary && h("div", {}, entry.summary)));

  nodes.push(kvTable([
    ["Status", entry.status && statusBadge(profile, entry.status)],
    ["Risk", entry.risk_total],
    ["Attempts", entry.attempts],
    ["Last run", entry.last_run && timeEl(entry.last_run)],
    ["Version", out.version && `VCP V${out.version}`],
    ["Sections targeted", Array.isArray(draft.empty) && draft.empty.join(", ")],
    ["Signature", entry.signature && h("code", {}, entry.signature)],
  ]));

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

  nodes.push(h("h3", {}, "Draft revision"), revisionSelect(item));

  // auto-plan always pushes the latest draft, so only offer Push while it is shown.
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

const SEVERITY_COLOUR = { "must-fix": "red", "should-fix": "amber" };
const VERDICT_COLOUR = { addressed: "green", pushback_accepted: "green", not_addressed: "amber", needs_human: "red" };

// Review bodies end with a hidden marker (<!-- auto-review sha=… -->); GitHub
// doesn't show it, so neither does the drawer.
const withoutMarkers = (text) => String(text || "").replace(/<!--[\s\S]*?-->/g, "").trim();

function prDrawer(overview, profile, item) {
  const entry = item.entry || {};
  const draft = item.draft || {};
  const url = safeUrl(item.url);
  const row = overview && (overview.items || []).find((i) => i.id === item.id);
  const nodes = [];

  nodes.push(h("p", {}, url && h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Open on GitHub ↗")));
  nodes.push(kvTable([
    ["Status", row && statusBadge(profile, row.status)],
    ["Note", row && row.note],
    ["Round", entry.round],
    ["Last run", entry.last_run && timeEl(entry.last_run)],
    ["Signature", entry.signature && h("code", {}, entry.signature)],
  ]));

  if (!item.revisions || !item.revisions.length) {
    nodes.push(h("p", { class: "muted" }, "No draft saved for this PR."));
    return nodes;
  }

  nodes.push(h("h3", {}, "Draft revision"), revisionSelect(item));
  nodes.push(kvTable([
    ["Pass", draft.action],
    ["Mode", draft.mode && badge(draft.mode, draft.mode)],
  ]));
  if (draft.notes) nodes.push(h("h3", {}, "Notes"), h("pre", { class: "section-text" }, draft.notes));

  const findings = Array.isArray(draft.findings) ? draft.findings : [];
  if (findings.length) {
    nodes.push(h("h3", {}, `Findings (${findings.length})`));
    for (const f of findings) {
      nodes.push(
        h("p", {},
          badge(f.severity || "note", SEVERITY_COLOUR[f.severity] || "grey"), " ",
          h("strong", {}, f.title || ""), " ",
          f.path && h("code", {}, f.line ? `${f.path}:${f.line}` : f.path),
          f.pre_existing && h("span", { class: "muted" }, " (pre-existing)")),
        h("pre", { class: "section-text" }, f.body || ""));
    }
  }

  const verdicts = Array.isArray(draft.verdicts) ? draft.verdicts : [];
  if (verdicts.length) {
    nodes.push(h("h3", {}, "Open threads"), h("table", { class: "kv" }, h("tbody", {},
      verdicts.map((v) => h("tr", {},
        h("th", {}, v.thread || ""),
        h("td", {}, badge((v.verdict || "").replace(/_/g, " "), VERDICT_COLOUR[v.verdict] || "grey"),
          v.reply && h("div", {}, v.reply)))))));
  }

  const replies = Array.isArray(draft.replies) ? draft.replies : [];
  if (replies.length) {
    nodes.push(h("h3", {}, `Thread replies (${replies.length})`),
      ...replies.map((r) => h("pre", { class: "section-text" }, r.body || "")));
  }

  const review = draft.review && typeof draft.review === "object" ? draft.review : null;
  if (review) {
    nodes.push(h("h3", {}, "Review"), h("pre", { class: "section-text" }, withoutMarkers(review.body)));
    for (const c of Array.isArray(review.comments) ? review.comments : []) {
      nodes.push(h("p", {}, h("code", {}, c.line ? `${c.path}:${c.line}` : c.path || "")),
        h("pre", { class: "section-text" }, c.body || ""));
    }
  }

  if (draft.approve && typeof draft.approve === "object") {
    nodes.push(h("h3", {}, "Approval"), h("pre", { class: "section-text" }, withoutMarkers(draft.approve.body)));
  }
  return nodes;
}

function watchDrawer(overview, profile, item) {
  const entry = item.entry || {};
  const url = safeUrl(entry.url);
  const row = overview && (overview.items || []).find((i) => i.id === item.id);
  const nodes = [h("p", {},
    url && h("a", { href: url, target: "_blank", rel: "noopener noreferrer" },
      item.kind === "pr" ? "Open on GitHub ↗" : "Open in Jira ↗"),
    h("div", {}, entry.summary || entry.title || ""))];

  if (item.kind === "pr") {
    nodes.push(kvTable([
      ["Status", row && statusBadge(profile, row.status)],
      ["Flags", row && row.note],
      ["Draft", entry.draft ? "yes" : null],
      ["Review decision", entry.review_decision],
      ["Checks", entry.checks],
      ["Mergeable", entry.mergeable],
      ["Open threads", entry.unresolved],
      ["Jira ticket", entry.jira],
      ["Updated", entry.updated && timeEl(entry.updated)],
    ]));
    const reviews = Array.isArray(entry.reviews) ? entry.reviews : [];
    if (reviews.length) {
      nodes.push(h("h3", {}, `Reviews (${reviews.length})`), h("table", { class: "kv" }, h("tbody", {},
        reviews.map((r) => {
          const link = safeUrl(r.url);
          return h("tr", {},
            h("th", {}, r.author || "someone"),
            h("td", {}, link ? h("a", { href: link, target: "_blank", rel: "noopener noreferrer" }, r.state) : r.state,
              " · ", timeEl(r.at)));
        }))));
    }
    return nodes;
  }

  const comment = entry.last_comment && typeof entry.last_comment === "object" ? entry.last_comment : null;
  nodes.push(kvTable([
    ["Status", row && statusBadge(profile, row.status)],
    ["Jira status", entry.status],
    ["Priority", entry.priority],
    ["Updated", entry.updated && timeEl(entry.updated)],
  ]));
  if (comment) {
    nodes.push(h("h3", {}, "Last comment"),
      h("p", { class: "muted" }, comment.author || "someone", " · ", timeEl(comment.created)),
      h("pre", { class: "section-text" }, comment.text || ""));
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
