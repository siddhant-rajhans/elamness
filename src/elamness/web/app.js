// The web screen: the inbox, sessions, one session live, a form for a new run, a task's
// attempts side by side, the scorecard, and trials of a skill.
//
// It only talks to the daemon's API under /v1, with the token as a bearer header.
// The token comes from the URL fragment that `elam open` makes, is kept in this
// tab's sessionStorage, and the fragment is removed from the address bar at once.
// Agent text reaches the page as text only, through dom.js.

import { append, clear, el, fill } from "./dom.js";
import * as logic from "./logic.js";

const main = document.getElementById("main");
const statusLine = document.getElementById("status");
const flashBox = document.getElementById("flash");
const tabs = document.getElementById("tabs");
const TAB_IDS = { inbox: "tab-inbox", sessions: "tab-sessions", run: "tab-run", score: "tab-score", insights: "tab-insights" };
const inboxCount = document.getElementById("count-inbox");
// Around the stage: the pill that says what needs you and the usage at the top, and in the
// dock at the foot the composer between two corners, what happened and what is open.
const strip = document.getElementById("strip");
const activityList = document.getElementById("activity");
const activityNow = document.getElementById("activity-now");
const tasksNow = document.getElementById("tasks-now");
const cornerWaiting = document.getElementById("corner-waiting");
const composerBox = document.getElementById("composer");
const stripNeeds = document.getElementById("strip-needs");
const stripRuns = document.getElementById("strip-runs");
const stripUsage = document.getElementById("strip-usage");

// In the desktop app on a Mac the window's own buttons sit over the page's top corner. On
// Windows and Linux they have a bar of their own, and the app does not ask for the room.
const DESKTOP =
  typeof location !== "undefined" && /(^|[?&])shell=desktop(&|$)/.test(location.search || "");
if (DESKTOP && document.documentElement) document.documentElement.classList.add("desktop");

/** A shortcut in the words of this computer's keyboard. Both ways of pressing it are taken. */
function shortcut(key) {
  return logic.shortcut(key, typeof navigator === "undefined" ? "" : navigator.platform || navigator.userAgent);
}

// How many of the newest runs a view asks for. Those still going always come too, so a long
// history does not make every refresh slower.
const NEWEST = 200;
let sessionsShown = NEWEST;
let token = "";
let lastSeq = 0;
let view = { name: "inbox", id: null };
let streamStarted = false;
const listeners = new Set();
const codingRates = new Map();
let refreshTimer = null;
let renderCount = 0; // a view that is no longer shown must not draw over the next one

// ------------------------------------------------------------------ the token

function loadToken() {
  let found = logic.tokenFromHash(location.hash);
  if (location.hash) {
    // Take the token out of the address bar and the tab's history entry.
    history.replaceState(null, "", location.pathname + (location.search || ""));
  }
  try {
    if (found) sessionStorage.setItem(logic.TOKEN_KEY, found);
    else found = sessionStorage.getItem(logic.TOKEN_KEY) || "";
  } catch {
    // Storage can be switched off; the token then lasts until the page is reloaded.
  }
  return found;
}

function keepToken(value) {
  token = value;
  try {
    sessionStorage.setItem(logic.TOKEN_KEY, value);
  } catch {
    // see loadToken
  }
}

function forgetToken() {
  token = "";
  try {
    sessionStorage.removeItem(logic.TOKEN_KEY);
  } catch {
    // see loadToken
  }
}

class Refused extends Error {}

// ----------------------------------------------------------------- the API

async function api(method, path, body, extra = {}) {
  const headers = { Authorization: "Bearer " + token, Accept: "application/json" };
  const init = { method, headers, cache: "no-store", credentials: "omit", redirect: "error" };
  // A decision sent as the page closes must reach the daemon after the page has gone.
  if (extra.keepalive) init.keepalive = true;
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (!outSince) outSince = new Date();
    throw error;
  }
  answersAgain();
  let payload = {};
  try {
    payload = await response.json();
  } catch {
    payload = {};
  }
  if (response.status === 401) {
    forgetToken();
    showNoToken("The daemon did not accept the token. It changes when the state directory does.");
    throw new Refused("the token was refused");
  }
  if (!response.ok) {
    const message = payload && payload.error && payload.error.message;
    throw new Error(message || `the daemon answered ${response.status}`);
  }
  return payload;
}

/** Follow the event stream for as long as the page is open, reconnecting after a drop. */
async function followEvents() {
  for (;;) {
    try {
      const response = await fetch("/v1/events/stream" + logic.query({ after: lastSeq }), {
        headers: { Authorization: "Bearer " + token, Accept: "text/event-stream" },
        cache: "no-store",
        credentials: "omit",
      });
      if (response.status === 401) {
        forgetToken();
        showNoToken("The daemon did not accept the token.");
        return;
      }
      if (!response.ok || !response.body) throw new Error(`stream answered ${response.status}`);
      setLive(true);
      const reader = response.body.getReader();
      const splitter = new logic.EventStreamSplitter();
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        for (const message of splitter.push(value)) {
          const event = logic.eventFromMessage(message);
          if (event) dispatch(event);
        }
      }
    } catch {
      // The daemon went away or the connection dropped; try again shortly.
    }
    setLive(false);
    await new Promise((resolve) => setTimeout(resolve, 3000));
    if (!token) return;
  }
}

function dispatch(event) {
  if (typeof event.seq === "number" && event.seq <= lastSeq) return;
  if (typeof event.seq === "number") lastSeq = event.seq;
  for (const listener of listeners) {
    try {
      listener(event);
    } catch (error) {
      flash(String(error && error.message ? error.message : error));
    }
  }
  if (/^(inbox\.|session\.(created|finished|failed|cancelled|interrupted)|plan\.|task\.|trial\.|harness\.)/.test(event.type)) {
    scheduleRefresh();
  }
}

function scheduleRefresh() {
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refreshStatus();
    if (view.name === "inbox" || view.name === "sessions") show(view.name, view.id, { quiet: true });
  }, 400);
}

// When the event stream broke off, or null while it runs. It is said after a few tries only.
const LOST_MS = 10000;
let lostSince = null;
function setLive(value) {
  lostSince = value ? null : lostSince || Date.now();
  refreshStatus();
}

// When the daemon stopped answering, or null while it answers. A decision made meanwhile
// is refused at once, never held to be sent later, and what was typed for it stays.
let outSince = null;
// Since when the daemon ran that this page stopped, until another one answers. Its own last
// answers, while it ends, do not count.
let stopped = null;

function answersAgain() {
  if (!outSince || stopped) return;
  outSince = null;
  flash("The daemon answers again; decisions are on.", { fade: true });
  refreshStatus();
}

function notAnswering() {
  if (stopped) return "Elamness is stopped";
  return `the daemon has not answered since ${logic.clockTime(outSince)}`;
}

// -------------------------------------------------------------- page chrome

const FADE_MS = 8000;
let flashTimer = 0;
let flashFades = false;
let pointerOnFlash = false;
// The window is behind another one, so nobody is reading the page.
let windowAway = typeof document.hasFocus === "function" && !document.hasFocus();

/** Say what just happened, over the foot of the page. `fade` lets a decision's word go
 * once it has been left alone a few seconds; anything else stays until the view changes. */
function flash(message, options = {}) {
  flashFades = false;
  clearTimeout(flashTimer);
  flashTimer = 0;
  if (!message) {
    flashBox.hidden = true;
    clear(flashBox);
    // A box hidden under the pointer is never told the pointer left it.
    pointerOnFlash = false;
    return;
  }
  fill(flashBox, message);
  flashBox.hidden = false;
  flashFades = options.fade === true;
  fadeUnattended();
}

/** A message that fades waits while the pointer or the keyboard is on it, or the window is
 * behind another, so its links can still be reached; it goes FADE_MS after they all left.
 * Where the keyboard is is looked up each time: a focused link taken off the page may
 * never say that it lost focus. */
function fadeUnattended(focusInside = flashBox.contains(document.activeElement)) {
  clearTimeout(flashTimer);
  flashTimer = 0;
  if (!flashFades || pointerOnFlash || focusInside || windowAway) return;
  flashTimer = setTimeout(() => flash(""), FADE_MS);
}

flashBox.addEventListener("pointerenter", () => {
  pointerOnFlash = true;
  fadeUnattended();
});
flashBox.addEventListener("pointerleave", () => {
  pointerOnFlash = false;
  fadeUnattended();
});
flashBox.addEventListener("focusin", () => fadeUnattended(true));
// While focus moves, the page has none for a moment: where it goes is the event's to say.
flashBox.addEventListener("focusout", (event) => fadeUnattended(!!event.relatedTarget && flashBox.contains(event.relatedTarget)));
if (typeof addEventListener === "function") {
  addEventListener("blur", () => {
    windowAway = true;
    fadeUnattended();
  });
  addEventListener("focus", () => {
    windowAway = false;
    fadeUnattended();
  });
}

// The pages the latest decisions led to (a continued session, a plan, a task), newest
// first. Shift+O opens the newest and the command list has them all, so each is still a
// key away once its message has gone or the next decision's has taken its place.
const RESULTS_KEPT = 5;
const results = []; // [[{ before, text, name, id, words }]], one list of links per decision

/** A decision's links for its message, each after its words; the first answers to Shift+O.
 * They are kept for the command list. */
function resultParts(links) {
  if (!links.length) return [];
  results.unshift(links);
  results.splice(RESULTS_KEPT);
  return links.flatMap((link, index) => [
    link.before || null,
    button(link.text, () => show(link.name, link.id), { link: true, keys: index === 0 ? "Shift+O" : null }),
  ]);
}

/** Shift+O: open where the latest decision led. */
function openResult() {
  const link = results.length ? results[0][0] : null;
  if (!link) return false;
  show(link.name, link.id);
  return true;
}

// What the line below the top says, so that it is drawn, and read out, only when that changes.
let wrongShown = "[]";
// The version this page came from. After an update a page left open still runs the old code.
let pageVersion = null;

/** Say what is wrong with the daemon, or with this page's link to it. Nothing wrong: nothing. */
function showWrong(warnings) {
  const wrong = JSON.stringify(warnings);
  if (wrong === wrongShown) return;
  wrongShown = wrong;
  fill(statusLine, warnings.map(({ text, limit, reload }) =>
    el("span", { cls: ["warning", limit ? "limit" : null] }, text,
      reload ? button("Reload", () => location.reload(), { link: true }) : null)));
}

async function refreshStatus() {
  if (!token) return;
  refreshHeldFacts();
  try {
    const health = await api("GET", "/v1/health");
    if (stopped) {
      if (health.started_at === stopped) return;
      stopped = null;
      answersAgain();
      // The card that stopped it offers to do so again.
      if (view.name === "insights") show("insights", view.id, { quiet: true });
      return;
    }
    if (!streamStarted) lastSeq = Math.max(lastSeq, Number(health.last_seq) || 0);
    const warnings = logic.healthWarnings(health);
    if (inboxCount) {
      const waiting = Number(health.open_inbox) || 0;
      inboxCount.hidden = waiting === 0;
      fill(inboxCount, waiting ? String(waiting) : "");
    }
    if (lostSince && Date.now() - lostSince > LOST_MS) {
      warnings.push({ text: "This page does not get the daemon's news at the moment; it keeps trying." });
    }
    pageVersion = pageVersion || health.version;
    if (health.version !== pageVersion) {
      const text = `Elamness ${health.version} is running now, and this page is still from ${pageVersion}.`;
      warnings.push({ text, reload: true });
    }
    showWrong(warnings);
    refreshStrip();
  } catch (error) {
    if (!(error instanceof Refused)) {
      const text = outSince ? `Decisions are off: ${notAnswering()}.`
        : "Cannot read how the daemon is: " + error.message;
      showWrong([{ text: stopped ? STOPPED : text }]);
      if (stripUsage) fill(stripUsage, usageRings(null, "Unavailable"));
    }
  }
}

/** Redraw the strip from the daemon: every view shows it, so it is fetched apart from them. */
async function refreshStrip() {
  if (!token) return;
  if (!strip) return;
  let sessions = [];
  let items = [];
  let limits = null;
  let trials = [];
  const orElse = (nothing) => (error) => {
    if (error instanceof Refused) throw error;
    return nothing;
  };
  try {
    [{ sessions }, { items }, limits, { trials }] = await Promise.all([
      api("GET", "/v1/sessions" + logic.query({ newest: NEWEST })),
      api("GET", "/v1/inbox" + logic.query({ status: "all", newest: NEWEST })),
      api("GET", "/v1/limits").catch(orElse(null)),
      api("GET", "/v1/trials" + logic.query({ at_work: 1 })).catch(orElse({ trials: [] })),
    ]);
  } catch {
    if (!token) return;
    fill(stripUsage, usageRings(null, "Unavailable"));
    return;
  }
  const waiting = items.filter((item) => item.status === "open");
  const open = waiting.length;
  const found = logic.lanes(sessions, items);
  refreshLaneFacts(found);
  const running = found.filter((lane) => lane.running);
  const working = running.length + trials.length;
  fill(stripNeeds, logic.roomWords(open, working).map((words, index) =>
    el("span", { cls: ["pill-part", index ? "working" : open ? "waiting" : null], text: words })));
  stripNeeds.classList.toggle("needs", open > 0);
  fill(
    stripRuns,
    trials.map(stripTrial),
    working ? running.slice(0, 5).map(stripLane) : el("p", { cls: "corner-none", text: "No agent is working" }),
    running.length > 5 ? el("p", { cls: "corner-none", text: `and ${running.length - 5} more` }) : null,
  );
  drawCorners(sessions, items, waiting, working);
  suggestFolder(sessions);
  fill(stripUsage, usageRings(limits, undefined, logic.signInProblems(items)));
}

/** The two corners: what happened lately, and what waits for you. */
function drawCorners(sessions, items, waiting, running) {
  const happened = logic.activity(sessions, items);
  fill(activityNow, happened.length ? `${happened[0].what}, ${logic.age(happened[0].at)}` : "quiet");
  fill(activityList, happened.map((entry) =>
    el("li", {}, el(
      "button",
      {
        cls: ["happened", "tone-" + entry.tone],
        attrs: { type: "button", title: entry.words, disabled: !entry.page },
        on: { click: () => show(entry.page.name, entry.page.id) },
      },
      el("span", { cls: "happened-what", text: entry.what }),
      el("span", { cls: "happened-words", text: entry.words }),
      el("span", { cls: ["data", "happened-when"], text: logic.age(entry.at) })))));
  fill(tasksNow, waiting.length || running ? String(waiting.length + running) : "none");
  // What was asked says more than "1 changed file to review" does twice.
  const asked = new Map(sessions.map((session) => [session.id, String(session.prompt || "").trim().split("\n")[0]]));
  const words = (item) => asked.get(item.session_id) || item.title;
  fill(cornerWaiting, waiting.length
    ? waiting.slice(0, 5).map((item) => el("li", {}, el(
        "button",
        { cls: "corner-task", attrs: { type: "button", title: `${logic.kindWord(item)}: ${words(item)}` }, on: { click: () => pickUp(item.id) } },
        el("span", { cls: "ring-dot" }), el("span", { cls: "corner-words", text: words(item) }))))
    : el("li", { cls: "corner-none", text: "Nothing" }),
    waiting.length > 5 ? el("li", { cls: "corner-none", text: `and ${waiting.length - 5} more` }) : null);
}

/** Bring a waiting item to hand, from any page. */
function pickUp(id) {
  if (view.name === "inbox" && todayOrder.includes(id)) {
    take(id);
    return;
  }
  inHand = id;
  show("inbox");
}

function laneBar(lane) {
  return el(
    "span",
    { cls: "lane" },
    lane.segments.map((part) => el("span", { cls: ["seg", "seg-" + part.kind, "seg-" + part.state, "grow-" + part.grow] })),
    lane.needsYou ? el("span", { cls: "lane-dot" }) : null,
  );
}

function stripLane(lane) {
  return el(
    "button",
    {
      cls: ["strip-lane", "outcome-" + lane.outcome],
      attrs: { type: "button", title: lane.prompt },
      on: { click: () => show("session", lane.root) },
    },
    el("span", { cls: "strip-agent", text: agentLabel(lane) }),
    laneBar(lane),
    el("span", { cls: "strip-state", text: [logic.laneWords(lane), lane.detail].filter(Boolean).join(": ") }),
  );
}

function stripTrial(trial) {
  return el(
    "button",
    { cls: "strip-lane", attrs: { type: "button", title: trial.title }, on: { click: () => show("trial", trial.id) } },
    el("span", { cls: "strip-agent", text: `Trial of ${trial.skill.name}` }),
    el("span", { cls: "strip-state", text: logic.trialWords(trial) || logic.trialState(trial).word }),
  );
}

/** Both providers remain visible while a reading is pending or unavailable. */
function usageRings(found, empty = found ? "No reading yet" : "Unavailable", problems = {}) {
  return logic.usageGroups(found?.limits).map(({ name, rows, blocked }) => {
    // A run of this agent stopped on its sign-in or credits: that comes before any reading.
    const problem = problems[name.toLowerCase()];
    const hint = empty === "No reading yet" ? (name === "Claude"
      ? "Claude provides a reading when it reports usage during a run through Elamness."
      : "Codex provides readings in its recent local session history.") : empty;
    return el("span", { cls: "usage-provider", attrs: { role: "group", "aria-label": name + " plan usage" } },
      el("strong", { cls: "usage-agent", text: name }),
      rows.length ? rows.map((row) => el("span",
        { cls: ["usage", "level-" + row.level, row.stale ? "stale" : null], attrs: { title: row.title, role: "img", "aria-label": row.title } },
        el("span", { cls: ["ring", "p-" + row.percent] }),
        el("span", { cls: "usage-text", text: `${row.short} ${row.shown}` }),
      )) : problem ? null : el("span", { cls: "usage-empty", attrs: { title: hint, "aria-label": `${empty}. ${hint}` }, text: empty }),
      problem
        ? el("span", {
            cls: "usage-problem",
            attrs: { title: problem.todo, "aria-label": `${problem.words}. ${problem.todo}` },
            text: problem.words.charAt(0).toUpperCase() + problem.words.slice(1),
          })
        : null,
      blocked ? el("span", { cls: "usage-blocked", text: blocked }) : null,
    );
  });
}

function showNoToken(reason) {
  tabs.hidden = true;
  if (strip) strip.hidden = true;
  showWrong([]);
  for (const node of [stripNeeds, stripUsage]) if (node) clear(node);
  const input = el("input", {
    attrs: { type: "password", id: "token-box", autocomplete: "off", spellcheck: "false" },
  });
  const use = () => {
    const value = input.value.trim();
    if (!value) return;
    keepToken(value);
    start();
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") use();
  });
  fill(
    main,
    el(
      "section",
      { cls: "card" },
      el("h1", { text: "Open this page with elam open" }),
      reason ? el("p", { cls: "error", text: reason }) : null,
      el("p", {
        text:
          "In a terminal on this machine, run: elam open. It opens this page with the " +
          "token it needs. The token never goes in a URL the server sees.",
      }),
      el("p", {
        cls: "muted",
        text:
          "Or paste the token: the part after #token in what elam open --print prints. " +
          "It is kept for this tab only.",
      }),
      el("label", { attrs: { for: "token-box" }, text: "Token" }),
      input,
      el("div", { cls: "buttons" }, el("button", { cls: "primary", attrs: { type: "button" }, on: { click: use }, text: "Use token" })),
    ),
  );
}

// ------------------------------------------- holds: a few seconds to take a decision back

// Once the daemon has a decision nothing takes it back (an approval resumes the agent, an
// accept closes the review), so each decision waits here first, and Z or Undo cancels it.
const HOLD_MS = 5000;
const holds = new Map(); // the item's (or the task page's) id -> { label, title, timer, post, done }
const drafts = new Map(); // a Today item's id -> the note typed for it so far
// Items whose decision this page sent: when one of them stops waiting, that was this page.
const sentHere = new Set();
// Set when the item in hand stopped waiting without a decision from this page (settled
// from elam or another window, or replaced by a newer review). The next item comes to
// hand, and the next decision key is held back once with a word on why, so a key meant
// for the item that went never lands on another.
let endedElsewhere = null; // { id, next }

/** Hold a decision: `post` sends it, `done` takes the daemon's answer. The item's card and
 * queue row say it is about to go, and the next item comes to hand. */
function hold(holder, label, post, done) {
  if (outSince) {
    flash(`Nothing was decided: ${notAnswering()}. What you typed stays here; decide again once it answers.`);
    return;
  }
  const before = holds.get(holder.id);
  if (before) clearTimeout(before.timer);
  const entry = { label, title: holder.title, post, done };
  entry.timer = setTimeout(() => release(holder.id, entry), HOLD_MS);
  holds.set(holder.id, entry);
  flash([`${label}: sending in ${HOLD_MS / 1000} seconds. `, button("Undo", () => undo(holder.id), { keys: "Z" })]);
  if (holder.id === inHand) moveOn(holder.id);
  redrawDecided();
}

/** Send a held decision now: its time is up, or the page is closing. */
async function release(id, entry, extra = {}) {
  if (holds.get(id) !== entry) return;
  clearTimeout(entry.timer);
  holds.delete(id);
  sentHere.add(id);
  try {
    const answer = await entry.post(extra);
    drafts.delete(id);
    entry.done(answer);
  } catch (error) {
    sentHere.delete(id);
    if (outSince) flash(`${entry.label} was not sent: ${notAnswering()}. What you typed stays; decide again once it answers.`);
    else if (!(error instanceof Refused)) flash(`${entry.label} was not sent: ${logic.visible(error.message)}`);
    redrawDecided();
  }
}

/** Z: take back the latest decision not yet sent, and bring its item back to hand. */
function undo(id = null) {
  const ids = [...holds.keys()];
  const which = id || ids[ids.length - 1];
  const entry = which ? holds.get(which) : null;
  if (!entry) return false;
  clearTimeout(entry.timer);
  holds.delete(which);
  if (todayOrder.includes(which)) {
    if (which !== inHand) entering = "back";
    inHand = which;
  }
  flash(`${entry.label}: not sent.`, { fade: true });
  redrawDecided();
  return true;
}

// The views that draw an item's card, and so change with a decision. Others are left as
// they are: a New run form half filled in, or Evals with a benchmark file open.
const DECIDED_VIEWS = new Set(["inbox", "task", "plan", "session", "trial"]);

/** Redraw the view a decision changed: Today, or a task, plan, trial or session page. */
function redrawDecided() {
  if (view.name === "trial" && !view.id) return; // the form that begins one
  if (DECIDED_VIEWS.has(view.name)) show(view.name, view.id, { keepFlash: true });
}

// A page closed while decisions wait sends them on its way out: closing is not undoing.
if (typeof addEventListener === "function") {
  addEventListener("pagehide", () => {
    for (const [id, entry] of [...holds]) release(id, entry, { keepalive: true });
  });
}

// ----------------------------------------------------------------------- keys

// Each Today item's decisions, as the command list and the keys use them:
// item id -> [{ label, key, run, send }], `send` marking the send-back that needs a note.
const itemCommands = new Map();

function onKey(event) {
  if (!token) return;
  if (event.isComposing) return;
  const key = logic.keyName(event);
  // A held key acts once. Auto-repeat still moves through Today (J, K) and types in a
  // field, but never decides, opens or presses a button again: holding A must not
  // approve each item that comes to hand after the first.
  if (event.repeat && key !== "J" && key !== "K") {
    // Only Enter on a button or a link would press it again; every other held key keeps
    // what the browser does with it, such as an arrow or Space scrolling the page.
    const pressed = event.target && /^(BUTTON|A|SUMMARY)$/.test(event.target.tagName || "");
    if (pressed && key === "Enter") event.preventDefault();
    return;
  }
  if ((event.metaKey || event.ctrlKey) && !event.altKey && key === "K") {
    event.preventDefault();
    if (palette) closePalette();
    else openPalette();
    return;
  }
  if (event.metaKey || event.ctrlKey || event.altKey || palette) return;
  const target = event.target;
  if (target && /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName || "")) return;
  const name = KEY_VIEWS[key];
  if (name) {
    event.preventDefault();
    show(name);
    return;
  }
  if (key === "Z") {
    if (undo()) event.preventDefault();
    return;
  }
  if (key === "Shift+O") {
    if (openResult()) event.preventDefault();
    return;
  }
  if (key === "?") {
    event.preventDefault();
    openPalette();
    return;
  }
  if (key === "/") {
    event.preventDefault();
    writeTask();
    return;
  }
  if (key === "Escape" && view.name !== "inbox") {
    event.preventDefault();
    show("inbox");
    return;
  }
  if (view.name !== "inbox" || !inHand) return;
  if (key === "L") {
    if (todayOrder.length > 1) {
      event.preventDefault();
      setLayout(todayLayout === "stack" ? "list" : "stack");
    }
    return;
  }
  if (key === "J" || key === "K") {
    event.preventDefault();
    move(key === "J" ? 1 : -1);
    return;
  }
  if (key === "O") {
    const page = logic.itemPage(todayItems.get(inHand));
    if (page) {
      event.preventDefault();
      show(page.name, page.id);
    }
    return;
  }
  if (holds.has(inHand)) return;
  const command = (itemCommands.get(inHand) || []).find((entry) => entry.key && entry.key === key);
  if (!command) return;
  event.preventDefault();
  if (endedElsewhere && endedElsewhere.next === inHand) {
    const gone = endedElsewhere.id;
    endedElsewhere = null;
    flash(`Nothing was decided: ${gone} stopped waiting before that key, and ${inHand} is in hand now. Press ${key} again for ${command.label} on it.`);
    return;
  }
  command.run();
}

/** True for the one key press that sends a text box: ⌘Enter (Ctrl+Enter), not held down
 * and not while an input method is composing. Plain Enter, and Shift+Enter, add a line. */
function sendKey(event) {
  if (event.isComposing || event.keyCode === 229) return false;
  if (logic.keyName(event) !== "Enter" || !(event.metaKey || event.ctrlKey)) return false;
  event.preventDefault();
  return !event.repeat;
}

/** In a note: ⌘Enter (Ctrl+Enter) sends it back, Escape goes back to the queue. */
function noteKey(event, itemId) {
  if (event.isComposing || event.keyCode === 229) return; // an input method is composing
  const key = logic.keyName(event);
  if (key === "Enter" && (event.metaKey || event.ctrlKey) && event.repeat) {
    event.preventDefault(); // a held ⌘Enter sends the note once
  } else if (key === "Enter" && (event.metaKey || event.ctrlKey)) {
    event.preventDefault();
    const command = (itemCommands.get(itemId) || []).find((entry) => entry.send);
    if (command) command.run();
  } else if (key === "Escape") {
    event.preventDefault();
    // On Today the keyboard goes back to the queue; on any other page the note lets go.
    const nodes = view.name === "inbox" ? todayNodes.get(itemId) : null;
    if (nodes && nodes.pick && nodes.pick.isConnected !== false) nodes.pick.focus();
    else if (event.target && typeof event.target.blur === "function") event.target.blur();
  }
}

// ----------------------------------------------------------- the command list

const paletteHost = document.getElementById("palette");
let palette = null; // while open: { input, list, all, shown, active, back }

/** Everything the command list offers here and now: undo, the item in hand's decisions,
 * where the latest decisions led, the other waiting items, and the views. */
function paletteCommands() {
  const found = [];
  const ids = [...holds.keys()];
  if (ids.length) found.push({ label: `Undo: ${holds.get(ids[ids.length - 1]).label}`, key: "Z", run: () => undo() });
  const onToday = view.name === "inbox";
  if (onToday && inHand && !holds.has(inHand)) {
    for (const command of itemCommands.get(inHand) || []) found.push(command);
  }
  if (onToday && inHand) {
    const page = logic.itemPage(todayItems.get(inHand));
    if (page) found.push({ label: `Open ${page.id}`, key: "O", run: () => show(page.name, page.id) });
  }
  results.forEach((links, age) =>
    links.forEach((link, index) =>
      found.push({ label: `Open ${link.id}, ${link.words}`, key: age === 0 && index === 0 ? "Shift+O" : null, run: () => show(link.name, link.id) }),
    ),
  );
  if (onToday && todayOrder.length > 1) {
    const list = todayLayout === "stack";
    found.push({ label: list ? "List the waiting items" : "Stack the waiting items", key: "L", run: () => setLayout(list ? "list" : "stack") });
  }
  for (const id of todayOrder) {
    const item = todayItems.get(id);
    if (!item || (onToday && id === inHand)) continue;
    found.push({ label: `${logic.kindWord(item)}: ${item.title}`, key: null, run: () => pickUp(id) });
  }
  found.push({ label: "Write a task", key: "/", run: () => writeTask() });
  found.push({ label: "Try a skill on past tasks", key: null, run: () => show("trial") });
  for (const [key, name] of Object.entries(KEY_VIEWS)) {
    found.push({ label: `Go to ${VIEW_WORDS[name]}`, key, run: () => show(name) });
  }
  found.push({ label: "Stop Elamness", key: null, run: () => show("insights", null, { askToStop: true }) });
  return found;
}

function openPalette() {
  if (!token) return;
  if (!paletteHost || palette) return;
  const input = el("input", {
    cls: "palette-input",
    attrs: {
      type: "text",
      role: "combobox",
      "aria-expanded": "true",
      "aria-controls": "palette-list",
      "aria-label": "Command",
      autocomplete: "off",
      spellcheck: "false",
      placeholder: "Type a command or a waiting item",
    },
    on: {
      input: () => {
        palette.active = 0;
        drawPalette();
      },
      keydown: paletteKey,
    },
  });
  const list = el("ul", { cls: "palette-list", attrs: { id: "palette-list", role: "listbox", "aria-label": "Commands" } });
  palette = { input, list, all: paletteCommands(), shown: [], active: 0, back: document.activeElement };
  fill(paletteHost, el("div", { cls: "palette", attrs: { role: "dialog", "aria-modal": "true", "aria-label": "Commands" } }, input, list));
  paletteHost.hidden = false;
  drawPalette();
  input.focus();
}

function drawPalette() {
  const { input, list } = palette;
  palette.shown = logic.matchCommands(palette.all, input.value);
  palette.active = Math.min(palette.active, Math.max(0, palette.shown.length - 1));
  if (!palette.shown.length) {
    fill(list, el("li", { cls: ["palette-empty", "muted"], text: "Nothing here has those words." }));
    input.removeAttribute("aria-activedescendant");
    return;
  }
  fill(
    list,
    palette.shown.map((command, index) =>
      el(
        "li",
        {
          cls: "palette-option",
          attrs: { id: `palette-option-${index}`, role: "option", "aria-selected": "false" },
          on: {
            click: () => runPalette(index),
            mousemove: () => {
              if (palette && palette.active !== index) {
                palette.active = index;
                markActive();
              }
            },
          },
        },
        el("span", { cls: "palette-label", text: command.label }),
        command.key ? el("kbd", { text: logic.keyLabel(command.key) }) : null,
      ),
    ),
  );
  markActive();
}

function markActive() {
  palette.list.childNodes.forEach((option, index) => {
    const here = index === palette.active;
    option.classList.toggle("active", here);
    option.setAttribute("aria-selected", here ? "true" : "false");
    if (here && typeof option.scrollIntoView === "function") option.scrollIntoView({ block: "nearest" });
  });
  palette.input.setAttribute("aria-activedescendant", `palette-option-${palette.active}`);
}

function paletteKey(event) {
  const key = logic.keyName(event);
  if (key === "Escape") {
    event.preventDefault();
    closePalette();
  } else if (key === "ArrowDown" || key === "ArrowUp") {
    event.preventDefault();
    const count = palette.shown.length;
    if (count) palette.active = (palette.active + (key === "ArrowDown" ? 1 : -1) + count) % count;
    markActive();
  } else if (key === "Enter") {
    event.preventDefault();
    if (!event.repeat) runPalette(palette.active); // a held Enter runs one command
  } else if (key === "Tab") {
    event.preventDefault(); // the keyboard stays in the command list while it is open
  }
}

function runPalette(index) {
  const command = palette ? palette.shown[index] : null;
  closePalette(false);
  if (command) command.run();
}

function closePalette(giveBack = true) {
  if (!palette) return;
  const back = palette.back;
  palette = null;
  clear(paletteHost);
  paletteHost.hidden = true;
  if (giveBack && back && back.isConnected !== false && typeof back.focus === "function") back.focus();
}

// ------------------------------------------------------------------- views

function show(name, id = null, options = {}) {
  // Another view starts at its top; a redraw of the same one keeps its place.
  const moved = view.name !== name || view.id !== id;
  if (moved && !options.quiet && typeof scrollTo === "function") scrollTo(0, 0);
  view = { name, id };
  listeners.clear();
  if (!options.quiet && !options.keepFlash) flash("");
  for (const [tab, elementId] of Object.entries(TAB_IDS)) {
    const button = document.getElementById(elementId);
    if (!button) continue;
    if (tab === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  // Today is the room itself; every other view is a panel laid over it.
  main.classList.toggle("panel", name !== "inbox");
  const mine = ++renderCount;
  const current = () => mine === renderCount;
  const draw = { inbox: drawInbox, sessions: drawSessions, run: drawRun, score: drawScore, insights: drawInsights, session: drawSession, plan: drawPlan, task: drawTask, trial: drawTrial }[name];
  draw(id, current, { ...options, moved }).catch((error) => {
    if (error instanceof Refused) return;
    if (current()) fill(main, el("p", { cls: "error", text: error.message || String(error) }));
  });
}

function button(label, onClick, options = {}) {
  return el("button", {
    cls: [options.primary ? "primary" : options.link ? "link" : null, ...[options.cls || null].flat()],
    attrs: {
      type: "button",
      disabled: options.disabled || false,
      title: options.title || null,
      "aria-keyshortcuts": options.keys || null,
      id: options.id || null,
    },
    on: { click: onClick },
    text: label,
  });
}

function sessionLink(sessionId) {
  if (!sessionId) return el("span", { cls: "muted", text: "-" });
  return button(sessionId, () => show("session", sessionId), { link: true, cls: "data" });
}

function textBlock(text, cls = "text") {
  return el("div", { cls: [cls, "block"], text: String(text || "") });
}

function heading(level, text) {
  return el(level, { text });
}

function field(name, value) {
  if (value === null || value === undefined || value === "") return null;
  return [el("dt", { text: name }), el("dd", {}, typeof value === "string" ? value : value)];
}

// ------------------------------------------------------------------- inbox

async function drawInbox(_id, current, options) {
  const { items } = await api("GET", "/v1/inbox");
  if (!current()) return;
  if (options.quiet && document.activeElement && main.contains(document.activeElement)) {
    // Someone is typing a note; redrawing now would throw it away.
    const tag = document.activeElement.tagName;
    if (tag === "TEXTAREA" || tag === "INPUT") return;
  }
  if (options.quiet && main.querySelector(".diff")) return; // a diff is open; keep it there
  const focused = document.activeElement;
  const hadFocus = !!(
    focused &&
    focused.classList &&
    main.contains(focused) &&
    (focused.classList.contains("queue-pick") || focused.classList.contains("in-hand"))
  );
  if (options.moved) {
    // A first look at Today is drawn still; only a change while it is shown moves.
    placed = null;
    wasEmpty = null;
  }
  if (wasEmpty === true && items.length) entering = "arrive";
  wasEmpty = !items.length;
  takeOrder(items);
  for (const id of [...drafts.keys()]) if (!todayItems.has(id)) drafts.delete(id);
  // With more than one item only the one in hand is shown in full: on the stack the rest
  // wait behind it and J and K page through them; as a list, a queue beside it names them all.
  const several = items.length > 1;
  const stacked = several && todayLayout === "stack";
  const queue = several && !stacked ? el("ol", { cls: "queue", attrs: { "aria-label": "Waiting for you" } }) : null;
  const hand = el("div", { cls: "hand" });
  todayNodes.clear();
  itemCommands.clear();
  pager.at = null;
  for (const item of items) {
    const card = inboxCard(item, { compact: true });
    const row = queue ? queueRow(item) : null;
    todayNodes.set(item.id, { card, row, pick: row ? row.firstChild : null });
    hand.appendChild(card);
    if (row) queue.appendChild(row);
  }
  const running = el("section", { cls: "lane-section" });
  const earlier = el("section", { cls: "lane-section" });
  fill(
    main,
    el(
      "div",
      { cls: ["today-page", items.length ? null : "empty"] },
      items.length ? todayHead(items, stacked) : emptyStage(),
      items.length ? el("div", { cls: ["today", stacked ? "stack" : several ? "split" : "single"] }, queue, hand) : null,
      items.length ? keysLine(several) : null,
      el("details", { cls: "today-more" }, el("summary", { text: "Today's runs" }), running, earlier),
    ),
  );
  placeHand(hadFocus);
  drawToday(current, items, running, earlier);
}

// -------------------------------------------------- Today's stage, queue and the item in hand

// The order Today shows its items in, the one in hand, and each item's card and queue row,
// kept by id so a redraw keeps the same item in hand.
let todayOrder = [];
let todayItems = new Map();
let inHand = null;
const todayNodes = new Map();

// How the other waiting items show: "stack" (behind the card in hand) or "list" (a queue
// beside it). L switches; the choice lasts as long as the tab, like the token.
const LAYOUT_KEY = "elamness.today-layout";
let todayLayout = savedLayout();

function savedLayout() {
  try {
    return sessionStorage.getItem(LAYOUT_KEY) === "list" ? "list" : "stack";
  } catch {
    return "stack";
  }
}

function setLayout(next) {
  todayLayout = next === "list" ? "list" : "stack";
  try {
    sessionStorage.setItem(LAYOUT_KEY, todayLayout);
  } catch {
    // A page that may not keep it keeps it for as long as it is open.
  }
  if (view.name === "inbox") show("inbox", null, { keepFlash: true });
}

// The card last shown in hand, to tell a move from a redraw; how the next one comes in
// ("next" from below, "back" from above, "forward" from the stack after a decision, or
// "arrive" on an empty stage); and whether Today was empty when last drawn.
let placed = null;
let entering = null;
let wasEmpty = null;

// The stack's pager: where the item in hand is, and the way to the ones before and after.
const pager = { at: null, prev: null, next: null };

/** Take a redraw's items: keep the item in hand, or when it went (decided here or
 * elsewhere), take the next one after it that is not waiting to be sent. */
function takeOrder(items) {
  const before = todayOrder;
  todayOrder = items.map((item) => item.id);
  todayItems = new Map(items.map((item) => [item.id, item]));
  if (endedElsewhere && !todayOrder.includes(endedElsewhere.next)) endedElsewhere = null;
  if (inHand && todayOrder.includes(inHand)) {
    for (const id of sentHere) if (!todayItems.has(id)) sentHere.delete(id);
    return;
  }
  const at = inHand ? before.indexOf(inHand) : -1;
  const free = (id) => todayOrder.includes(id) && !holds.has(id);
  const next = (at >= 0 && before.slice(at + 1).find(free)) || todayOrder.find(free) || todayOrder[0] || null;
  if (inHand && next && !entering) entering = "forward";
  if (at >= 0 && next && !sentHere.has(inHand)) {
    endedElsewhere = { id: inHand, next };
    flash(`${inHand} stopped waiting: it was settled elsewhere or replaced. ${next} is in hand now.`, { fade: true });
  }
  inHand = next;
  for (const id of sentHere) if (!todayItems.has(id)) sentHere.delete(id);
}

/** Today's head: how many wait and how many are about to be sent, where the item in hand
 * is in the stack, and whether the others show as a stack or a list. */
function todayHead(items, stacked) {
  const sending = items.filter((item) => holds.has(item.id)).length;
  return el(
    "header",
    { cls: ["page-head", "today-head"] },
    heading("h1", `Waiting for you (${items.length})`),
    el(
      "div",
      { cls: "today-tools" },
      sending ? el("span", { cls: ["sending", "data"], text: `${sending} sending` }) : null,
      stacked ? pagerControls() : null,
      items.length > 1 ? layoutSwitch() : null,
    ),
  );
}

function pagerControls() {
  const step = (label, key, glyph, by) =>
    el("button", {
      cls: "pager-step",
      attrs: { type: "button", "aria-label": label, "aria-keyshortcuts": key, title: `${label} (${key})` },
      on: { click: () => move(by) },
      text: glyph,
    });
  pager.prev = step("Previous", "K", "‹", -1);
  pager.next = step("Next", "J", "›", 1);
  pager.at = el("span", { cls: ["pager-at", "data"] });
  return el("div", { cls: "pager", attrs: { role: "group", "aria-label": "The stack" } }, pager.prev, pager.at, pager.next);
}

function layoutSwitch() {
  const choice = (value, label) =>
    el("button", {
      attrs: { type: "button", "aria-pressed": todayLayout === value ? "true" : "false", title: `${label} (L)` },
      on: { click: () => setLayout(value) },
      text: label,
    });
  return el("div", { cls: "switch", attrs: { role: "group", "aria-label": "Show the others as" } }, choice("stack", "Stack"), choice("list", "List"));
}

/** The keys that work on Today, as keycaps under the stage. */
function keysLine(several) {
  const pair = (keys, words) => el("span", { cls: "key-pair" }, keys.map((key) => el("kbd", { text: key })), " " + words);
  return el(
    "p",
    { cls: ["keys-line", "muted"] },
    several ? pair(["J", "K"], "move") : null,
    pair(["O"], "opens its page"),
    pair(["Z"], "takes a decision back"),
    several ? pair(["L"], todayLayout === "stack" ? "lists them all" : "stacks them") : null,
    pair([shortcut("K")], "every command"),
  );
}

/** The mark on the empty stage: the logo's strokes standing in their own light. */
function stageMark() {
  const strokes = ["stem", "top", "middle", "foot", "spark"].map((part) => el("span", { cls: "stage-" + part }));
  return el("div", { cls: "stage-mark" }, strokes);
}

/** Nothing waits: one quiet line in the middle of the room, and the two ways on. */
function emptyStage() {
  return el(
    "section",
    { cls: "empty-stage" },
    stageMark(),
    heading("h1", "Nothing needs you"),
    el("p", { cls: "muted", text: "Describe a task below. What an agent asks for, and the work it brings back, comes up here for you to decide." }),
    el(
      "div",
      { cls: "empty-actions" },
      button("New run", () => show("run"), { keys: "3" }),
      button("Sessions", () => show("sessions"), { keys: "2" }),
    ),
    setupPanel(),
  );
}

// What GET /v1/setup said last, kept so that a redraw of Today does not blink; what was
// pressed there and is not done yet ("git" or "demo"), and why the last press did not work.
let setupFound = null;
let setupBusy = "";
let setupProblem = "";
// Draws the panel that is on the page now: Today may be drawn again while Git installs.
let drawSetup = () => {};

/** What is still missing before a first run. Nothing once there is a session and nothing
 * needed is missing. */
function setupPanel() {
  const panel = el("div", { cls: "setup" });
  drawSetup = () => {
    if (!setupFound) return;
    const steps = logic.setupSteps(setupFound);
    const missing = steps.some((step) => step.needed && !step.done);
    if (setupFound.sessions && !missing) { fill(panel); return; }
    const git = steps[0].done;
    fill(
      panel,
      heading("h2", missing ? "Before your first run" : "Ready for your first run"),
      el("ul", { cls: "setup-steps" }, steps.map(setupRow)),
      setupProblem ? el("p", { cls: "error", attrs: { role: "alert" }, text: setupProblem }) : null,
      el(
        "div",
        { cls: "empty-actions" },
        git ? button(setupBusy === "demo" ? "Starting the demo" : "Try a free demo run", () => pressSetup("demo"), { primary: true, disabled: !!setupBusy }) : null,
        button("Check again", () => lookAtSetup(true)),
      ),
      git ? el("p", { cls: ["muted", "setup-note"], text: logic.DEMO_WORDS }) : null,
    );
  };
  drawSetup();
  lookAtSetup();
  return panel;
}

async function lookAtSetup(refresh = false) {
  try {
    setupFound = await api("GET", "/v1/setup" + (refresh ? "?refresh=1" : ""));
  } catch {
    // What was found last stays; the strip says when the daemon does not answer.
  }
  drawSetup();
}

/** Install Git, or start the demo: the daemon answers once it is done, or says why not. */
async function pressSetup(what) {
  setupBusy = what;
  setupProblem = "";
  drawSetup();
  try {
    await api("POST", "/v1/setup/" + what, {});
    if (what === "demo") {
      flash("Started the demo. What it changes comes up here for you to decide.", { fade: true });
      refreshStatus();
    }
  } catch (error) {
    setupProblem = error.message;
  }
  setupBusy = "";
  await lookAtSetup(what === "git");
}

function setupRow(step) {
  const state = step.done ? "Done" : step.needed ? "Missing" : "Optional";
  return el(
    "li",
    { cls: ["setup-step", step.done ? "done" : step.needed ? null : "optional"] },
    el("span", { cls: "setup-state", text: state }),
    el(
      "div",
      {},
      el("strong", { text: step.title }),
      el("p", { cls: "muted", text: step.words }),
      step.command ? el("code", { text: step.command }) : null,
      step.install
        ? button(setupBusy === "git" ? "Installing Git, a minute or two" : "Install Git", () => pressSetup("git"), { primary: true, disabled: !!setupBusy })
        : null,
    ),
  );
}

// ---------------------------------------------------------------- the composer

const AGENT_NAMES = { claude: "Claude", codex: "Codex", mock: "Demo agent (offline)" };
// What the New run form starts with when it is opened from the composer.
let runStart = null;
let composer = null; // { prompt, harness, cwd, error, submit }

/** The pill at the foot of the room: a task, an agent and a folder, and it starts. Every
 * other choice is in the New run form, which takes over what was typed. */
async function drawComposer() {
  if (!composerBox || composer) return;
  const prompt = el("textarea", { cls: "composer-prompt", attrs: {
    id: "composer-prompt", rows: 1, placeholder: "Describe a task for an agent", "aria-label": "Task", "aria-keyshortcuts": "/" } });
  const harness = el("select", { attrs: { id: "composer-agent", "aria-label": "Agent" } });
  const cwd = el("input", { attrs: { type: "text", id: "composer-folder", placeholder: "Project folder", "aria-label": "Project folder", autocomplete: "off", spellcheck: "false" } });
  const error = el("div", { cls: ["error", "composer-error"], attrs: { role: "alert" } });
  const submit = button("Start", () => startTask(), { primary: true, keys: "Meta+Enter Control+Enter" });
  const more = button("More options", () => {
    runStart = { harness: harness.value, prompt: prompt.value, cwd: cwd.value };
    show("run");
  }, { cls: "quiet" });
  composer = { prompt, harness, cwd, error, submit, touched: false };
  const grow = () => {
    // The page sets no inline style: the box grows by its rows.
    prompt.setAttribute("rows", String(Math.min(8, Math.max(1, prompt.value.split("\n").length, Math.ceil(prompt.value.length / 72)))));
    composerBox.classList.toggle("written", !!prompt.value);
  };
  composer.grow = grow;
  prompt.addEventListener("input", grow);
  prompt.addEventListener("keydown", (event) => {
    if (sendKey(event)) startTask();
    else if (logic.keyName(event) === "Escape" && !event.isComposing) prompt.blur();
  });
  cwd.addEventListener("input", () => { composer.touched = true; });
  // The end of a long path names the project; its start is the same for every one.
  const endOfPath = () => { cwd.scrollLeft = cwd.scrollWidth || 0; };
  composerBox.addEventListener("focusin", (event) => { if (event.target !== cwd) endOfPath(); });
  // A press on a button leaves the keyboard where it is. WebKit gives a pressed button no
  // focus, so the box would fold away under the click.
  composerBox.addEventListener("mousedown", (event) => {
    if (event.target.closest("button")) event.preventDefault();
  });
  fill(composerBox, prompt,
    el("div", { cls: "composer-foot" }, harness, folderPicker(cwd, () => { composer.touched = true; endOfPath(); }, "Browse"), more, submit), error);
  try {
    const { harnesses } = await api("GET", "/v1/harnesses");
    const usable = harnesses.filter((one) => one.installed !== false).map((one) => one.name);
    const wanted = harness.value;
    fill(harness, usable.map((name) => el("option", { attrs: { value: name }, text: AGENT_NAMES[name] || name })));
    if (usable.length) harness.value = usable.includes(wanted) ? wanted : usable[0];
  } catch {
    composer = null; // drawn again at the next start
  }
}

/** Until a folder is chosen here, offer the one the newest run worked in. A run of the demo
 * agent does not count: a real task does not belong in its practice project. */
function suggestFolder(sessions) {
  if (!composer || composer.touched || composer.cwd.value) return;
  const last = logic.newestFolder(sessions);
  if (last) composer.cwd.value = last;
}

/** Bring the keyboard to the composer. */
function writeTask() {
  if (view.name !== "inbox") show("inbox");
  if (composer) composer.prompt.focus();
}

async function startTask() {
  const { prompt, harness, cwd, error, submit } = composer;
  if (submit.disabled) return; // a run is being started already
  clear(error);
  if (!prompt.value.trim()) { fill(error, "Describe what you want the agent to do."); prompt.focus(); return; }
  if (!cwd.value.trim()) { fill(error, "Choose a project folder."); cwd.focus(); return; }
  submit.disabled = true;
  try {
    const body = logic.runBody({ harness: harness.value, place: "folder", cwd: cwd.value, prompt: prompt.value });
    const { session } = await api("POST", "/v1/sessions", body);
    prompt.value = "";
    composer.grow();
    // Wherever the keyboard is in it, the box folds away, clear of the line above it.
    for (const part of [prompt, harness, cwd, submit]) part.blur();
    flash(["Started ", ...resultParts([{ text: session.id, name: "session", id: session.id, words: "the run just started" }])], { fade: true });
    refreshStatus();
  } catch (problem) {
    if (!(problem instanceof Refused)) fill(error, problem.message);
  }
  submit.disabled = false;
}

/** One line of the queue: what kind of decision, its title, and how long it has waited,
 * or that it is about to be sent. */
function queueRow(item) {
  const held = holds.get(item.id);
  const pick = el(
    "button",
    { cls: "queue-pick", attrs: { type: "button", title: item.title }, on: { click: () => take(item.id) } },
    el("span", { cls: ["mark", "mark-" + logic.queueMark(item)] }),
    el("span", { cls: "queue-kind", text: logic.kindWord(item) }),
    el("span", { cls: "queue-title", text: item.title }),
    held
      ? el("span", { cls: "queue-when", text: `${held.label}, sending` })
      : el("span", { cls: "queue-when" }, ageText(item.opened_at)),
    item.about && item.about.task ? el("span", { cls: "queue-about", text: item.about.task }) : null,
  );
  return el("li", { cls: ["queue-row", held ? "held" : null] }, pick);
}

const ENTRANCES = ["enter-next", "enter-back", "enter-forward", "enter-arrive"];

/** Show the item in hand in full and mark its queue row; the rest wait behind it on the
 * stack or in the queue. A card that came to hand by a move comes in the way it moved. */
function placeHand(focus = false) {
  const several = todayNodes.size > 1;
  const order = todayOrder.filter((id) => todayNodes.has(id));
  for (const [id, nodes] of todayNodes) {
    const here = id === inHand;
    nodes.card.hidden = several && !here;
    nodes.card.classList.toggle("in-hand", here);
    for (const name of ENTRANCES) nodes.card.classList.remove(name);
    // The card in hand takes the keyboard on the stack, where it has no queue row.
    if (here && !nodes.row) nodes.card.setAttribute("tabindex", "-1");
    else nodes.card.removeAttribute("tabindex");
    if (!nodes.row) continue;
    nodes.row.classList.toggle("in-hand", here);
    if (here) nodes.pick.setAttribute("aria-current", "true");
    else nodes.pick.removeAttribute("aria-current");
  }
  const nodes = todayNodes.get(inHand);
  if (nodes && nodes.card.parentNode) {
    // One sliver behind the card for each other item, two at most.
    const others = order.length - 1;
    nodes.card.parentNode.classList.toggle("behind-1", others === 1);
    nodes.card.parentNode.classList.toggle("behind-2", others >= 2);
  }
  if (pager.at) {
    const at = order.indexOf(inHand);
    fill(pager.at, `${at + 1} / ${order.length}`);
    pager.prev.disabled = at <= 0;
    pager.next.disabled = at >= order.length - 1;
  }
  if (nodes && entering && placed !== null && inHand !== placed) {
    const name = "enter-" + entering;
    nodes.card.classList.add(name);
    nodes.card.addEventListener("animationend", () => nodes.card.classList.remove(name), { once: true });
  }
  if (nodes && entering === "arrive" && placed === null) nodes.card.classList.add("enter-arrive");
  placed = inHand;
  entering = null;
  if (focus && nodes) {
    const target = nodes.pick || nodes.card;
    target.focus({ preventScroll: true });
    // Its row, then the card, come into view: in a narrow window the card sits above the
    // queue, and the decision is the part that must show.
    if (nodes.row && typeof nodes.row.scrollIntoView === "function") nodes.row.scrollIntoView({ block: "nearest" });
    if (typeof nodes.card.scrollIntoView === "function") nodes.card.scrollIntoView({ block: "nearest" });
  }
}

function take(id) {
  if (!todayNodes.has(id)) return;
  endedElsewhere = null;
  if (id !== inHand) entering = todayOrder.indexOf(id) > todayOrder.indexOf(inHand) ? "next" : "back";
  inHand = id;
  placeHand();
}

/** J and K: the next or the previous item, stopping at either end. */
function move(step) {
  endedElsewhere = null;
  if (todayOrder.length < 2) return;
  const at = Math.max(0, todayOrder.indexOf(inHand));
  const next = todayOrder[Math.min(todayOrder.length - 1, Math.max(0, at + step))];
  if (next !== inHand) entering = step > 0 ? "next" : "back";
  inHand = next;
  placeHand(true);
}

/** After a decision, the next item that is not already waiting to be sent comes to hand,
 * forward off the stack. */
function moveOn(fromId) {
  const at = todayOrder.indexOf(fromId);
  if (at < 0) return;
  const rest = [...todayOrder.slice(at + 1), ...todayOrder.slice(0, at)];
  const next = rest.find((id) => !holds.has(id));
  if (next) {
    inHand = next;
    entering = "forward";
  }
}

/** The rest of Today: what is running and what ran earlier. Usage is in the strip. */
async function drawToday(current, items, runningBox, earlierBox) {
  let sessions = [];
  let all = items;
  try {
    [{ sessions }, { items: all }] = await Promise.all([
      api("GET", "/v1/sessions" + logic.query({ newest: NEWEST })),
      api("GET", "/v1/inbox" + logic.query({ status: "all", newest: NEWEST })),
    ]);
  } catch {
    return; // the inbox above is what matters; the rest comes back on the next refresh
  }
  if (!current()) return;
  const found = logic.lanes(sessions, all, Date.now(), codingRates);
  const running = found.filter((lane) => lane.running);
  const earlier = found.filter((lane) => !lane.running && logic.isToday(lane.startedAt)).slice(0, 12);
  fill(runningBox, running.length ? [heading("h2", `Running (${running.length})`), laneList(running)] : []);
  fill(earlierBox, earlier.length ? [heading("h2", "Earlier today"), laneList(earlier)] : []);
}

function folderName(path) {
  const parts = String(path || "").split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

/** "codex", or "claude, opus-5-5": the model without its agent's name in front. */
function agentLabel(lane) {
  const full = String(lane.model || "");
  const model = lane.harness && full.startsWith(lane.harness + "-") ? full.slice(lane.harness.length + 1) : full;
  return [lane.harness || "agent", model].filter(Boolean).join(", ");
}

// The facts a running lane on Today shows (a repeated call, an open call, quiet time), by
// lane, so the 30-second refresh can update them in place without redrawing the view.
const laneFacts = new Map();

/** Forget the entries whose nodes a redraw or another view took off the page. A quiet
 * refresh that keeps the page as it is, while a note is typed or a diff is open, keeps
 * them, so they go on updating. */
function keepShown(found, nodeOf) {
  for (const [key, value] of found) if (!main.contains(nodeOf(value))) found.delete(key);
}

function repeatText(lane) {
  return lane.repeating ? "Repeating: " + logic.repeatWords(lane.repeating) : "";
}

function laneFactSpans(lane) {
  const repeat = el("span", { cls: ["lane-detail", "lane-warn"], text: repeatText(lane) });
  const live = el("span", { cls: "lane-detail", text: lane.live || "" });
  repeat.hidden = !lane.repeating;
  live.hidden = !lane.live;
  if (lane.running) laneFacts.set(lane.root, { repeat, live });
  return [repeat, live];
}

function refreshLaneFacts(found) {
  keepShown(laneFacts, (facts) => facts.repeat);
  for (const lane of found) {
    const facts = laneFacts.get(lane.root);
    if (!facts) continue;
    fill(facts.repeat, repeatText(lane));
    facts.repeat.hidden = !lane.repeating;
    fill(facts.live, lane.live || "");
    facts.live.hidden = !lane.live;
  }
}

function laneList(found) {
  return el(
    "ul",
    { cls: "lanes" },
    found.map((lane) =>
      el(
        "li",
        {},
        el(
          "button",
          {
            cls: ["lane-row", "outcome-" + lane.outcome],
            attrs: { type: "button", title: lane.prompt },
            on: { click: () => show("session", lane.root) },
          },
          el(
            "span",
            { cls: "lane-agent" },
            el("span", { cls: "agent-name", text: agentLabel(lane) }),
            el("span", { cls: "muted", text: folderName(lane.cwd) }),
          ),
          el("span", { cls: "lane-prompt", text: lane.prompt }),
          el(
            "span",
            { cls: "lane" },
            lane.segments.map((part) => el("span", { cls: ["seg", "seg-" + part.kind, "seg-" + part.state, "grow-" + part.grow] })),
            lane.needsYou ? el("span", { cls: "lane-dot" }) : null,
          ),
          el(
            "span",
            { cls: "lane-state" },
            el("span", { text: logic.laneWords(lane) }),
            ...laneFactSpans(lane),
            lane.detail ? el("span", { cls: "lane-detail", text: lane.detail }) : null,
            el("span", { cls: "lane-detail", text: "Run cost: " + lane.runCost }),
          ),
          el("span", {
            cls: ["lane-time", "muted"],
            text: lane.running ? logic.age(lane.startedAt) : logic.age(lane.endedAt || lane.startedAt) + " ago",
            attrs: { title: logic.exactTime(lane.running ? lane.startedAt : lane.endedAt || lane.startedAt) },
          }),
        ),
      ),
    ),
  );
}

function inboxCard(item, options = {}) {
  const card = el("article", { cls: "card" });
  const body = el("div");
  const message = el("div", { cls: "error" });
  const data = item.data || {};
  const about = item.about || {};
  // A run its provider stopped: its agent did nothing wrong, so its chip says stopped.
  const held = item.kind === "failed" && !!data.failure && logic.PROVIDER_FAILURES.has(data.failure.class);
  append(
    card,
    el(
      "div",
      { cls: "card-head" },
      el("span", { cls: "badge", text: logic.kindWord(item) }),
      el("span", { cls: "card-title", text: item.title }),
    ),
    item.kind === "task" || item.kind === "trial"
      ? el("div", { cls: ["muted", "card-meta"] }, el("span", { cls: "data", text: item.id }), ", ", ageText(item.opened_at, " ago"),
          item.kind === "task" ? [", task ", taskLink(data.task_id)] : [", ", trialLink(data.trial_id), `, in ${folderName(data.folder)}`])
      : el(
          "div",
          { cls: ["muted", "card-meta"] },
          el("span", { cls: "data", text: item.id }),
          ", ",
          ageText(item.opened_at, " ago"),
          ", session ",
          sessionLink(item.session_id),
          data.cwd ? ", in " : "",
          data.cwd ? el("span", { cls: "mono", attrs: { title: String(data.cwd) }, text: logic.placeWords(item) || folderName(data.cwd) || String(data.cwd) }) : null,
        ),
    about.task ? el("p", { cls: "card-asked", attrs: { title: about.task }, text: about.task }) : null,
    factStrip(item),
    // On Today a review's long parts fold away; the buttons stay in view.
    options.compact && item.kind === "review"
      ? el("details", { cls: "card-details" }, el("summary", { text: "Files, the check, the judge's notes and the commands" }), body)
      : body,
  );
  const asked = item.kind === "question" && data.can_continue !== false;
  const note =
    asked || item.kind === "review" || item.kind === "plan"
      ? el("textarea", {
          attrs: asked
            ? { rows: 1, placeholder: `Your answer (${shortcut("Enter")} sends it)`, "aria-label": "Your answer" }
            : { rows: 1, placeholder: `What to change (needed to send it back; ${shortcut("Enter")} sends it)`, "aria-label": "Note" },
          on: {
            keydown: (event) => noteKey(event, item.id),
            input: (event) => drafts.set(item.id, event.target.value),
          },
        })
      : null;
  if (note && drafts.has(item.id)) note.value = drafts.get(item.id);
  const diffBox = el("div");
  if (item.kind === "permission") permissionBody(body, data);
  else if (item.kind === "review") reviewBody(body, item, diffBox);
  else if (item.kind === "plan") planItemBody(body, data);
  else if (item.kind === "task") taskComparison(body, data.attempts || [], data.dirty ? data.repo : null);
  else if (item.kind === "failed" && data.todo !== undefined) failedBody(body, data, item.id);
  else if (item.kind === "question") questionBody(body, data);
  else if (item.kind === "trial") trialLines(body, String(item.detail || "").split("\n"));
  else if (item.detail) body.appendChild(textBlock(item.detail));
  if (data.todo === undefined) {
    for (const line of logic.heldNotes(item.kind, data)) body.appendChild(el("p", { cls: "muted", text: line }));
  }
  // The foot stays in view while a long card scrolls: the note and the decision.
  const foot = el("div", { cls: "card-foot" }, note);
  const buttons = el("div", { cls: "buttons" });
  const keys = logic.actionKeys(item);
  const commands = [];
  logic.inboxActions(item).forEach((action, index) => {
    const key = keys[index] || null;
    let run;
    if (action.action === "diff") {
      run = () => toggleDiff(item, diffBox);
    } else if (action.action === "task") {
      run = taskDecision(action, item, message);
    } else {
      run = () => {
        message.textContent = "";
        const typed = note ? note.value.trim() : "";
        const noteText = action.judgeNotes
          ? [typed, "The judge's notes:\n" + action.judgeNotes].filter(Boolean).join("\n\n")
          : typed;
        if (action.note === "required" && !noteText) {
          message.textContent = asked ? "Write your answer first." : "Write a note that says what to change first.";
          if (note) note.focus();
          return;
        }
        const body = { decision: action.decision, note: action.decision === "send_back" ? noteText : null, always: action.always === true };
        hold(
          item,
          action.label,
          (extra) => api("POST", `/v1/inbox/${encodeURIComponent(item.id)}/resolve`, body, extra),
          (outcome) => sent(item, outcome, action),
        );
      };
    }
    const primary = asked ? action.decision === "send_back" : (action.decision === "approve" && !action.always) || (action.action === "task" && action.verb === "accept");
    buttons.appendChild(button(action.label, run, { primary, keys: key }));
    commands.push({ label: action.label, key, run, send: action.note === "required" });
  });
  itemCommands.set(item.id, commands);
  // A decision about to be sent: what it is, and the way to take it back, in place of the
  // buttons, until it goes.
  const decided = holds.get(item.id);
  if (decided) {
    card.classList.add("held");
    append(
      foot,
      el(
        "div",
        { cls: "held-note", attrs: { role: "status" } },
        el("span", { cls: "held-words", text: `${decided.label}: sending in ${HOLD_MS / 1000} seconds.` }),
        button("Undo", () => undo(item.id), { keys: "Z" }),
      ),
      message,
    );
  } else append(foot, message, buttons);
  append(card, diffBox, foot);
  return card;
}

/** A failed run whose item says what to do: that first, then when Elamness tries again,
 * then what the agent said, folded away when it is long, like a provider's whole error. */
// The retry time on each stopped run's card, by item, so the 30-second refresh counts it
// down in place without redrawing the view.
const heldFacts = new Map();

function refreshHeldFacts() {
  keepShown(heldFacts, (fact) => fact.words);
  for (const { words, data } of heldFacts.values()) fill(words, logic.heldFact(data) || "");
}

function failedBody(body, data, id) {
  if (data.todo) body.appendChild(el("p", { cls: "lead", text: data.todo }));
  const fact = logic.heldFact(data);
  if (fact) {
    const words = el("span", { text: fact });
    if (data.retry_at) heldFacts.set(id, { words, data });
    body.appendChild(el("p", { cls: "fact" }, el("span", { cls: ["dot", "dot-stopped"] }), words));
  }
  const who = data.harness || "the agent";
  const shape = logic.saidShape(data.said);
  if (shape === "line") {
    body.appendChild(el("p", { cls: "said" }, `${who} said `, el("code", { text: data.said })));
  } else if (shape === "fold") {
    body.appendChild(el("details", { cls: "said" }, el("summary", { text: `What ${who} said` }), textBlock(data.said)));
  }
}

/** What a run asked as it ended, then all of its last message, where the choices are named. */
function questionBody(body, data) {
  body.appendChild(el("p", { cls: "lead", text: data.asks }));
  if (data.said && data.said.trim() !== data.asks) append(body, el("p", { cls: "said", text: `All that ${data.harness || "the agent"} said:` }), textBlock(data.said, "prose"));
  if (data.can_continue === false) body.appendChild(el("p", { cls: "muted", text: "This agent cannot be resumed, so it cannot be answered here." }));
}

/** A short age such as "19m", with the exact local time behind it on rest. */
function ageText(timestamp, after = "") {
  return el("time", {
    text: logic.age(timestamp) + after,
    attrs: { title: logic.exactTime(timestamp) },
  });
}

/** A decision the daemon took: say so, with the way to its continued session or plan,
 * and stay where the person is, since a held decision is sent after they moved on. */
function sent(item, outcome, action) {
  const saved = (outcome.saved_rules || []).map((rule) => `\nsaved ${rule.rule} for ${rule.folder}`);
  const links = [];
  const session = outcome.continued_session_id;
  if (session) links.push({ before: ", continued as ", text: session, name: "session", id: session, words: `continued from ${item.id}` });
  const plan = outcome.plan_id;
  if (plan) links.push({ before: ", plan ", text: plan, name: "plan", id: plan, words: `the plan of ${item.id}` });
  const trial = outcome.continued_trial_id;
  if (trial) links.push({ before: ", ", text: trial, name: "trial", id: trial, words: `the trial of ${item.id}` });
  flash([logic.doneWords(action.label), ...resultParts(links), `: ${logic.itemWords(item)}`, ...saved], { fade: !saved.length });
  redrawDecided();
}

function permissionBody(body, data) {
  const denials = data.denials || [];
  const list = el("ul", { cls: "plain" });
  for (const denial of denials) {
    list.appendChild(
      el(
        "li",
        { cls: "block" },
        el("div", { cls: "mono", text: `${denial.tool_name}  ${logic.short(denial.input, 600)}` }),
        el("div", { text: denial.message || "refused" }),
        denial.rule && denial.digest
          ? el(
              "div",
              {},
              "approving lets this exact call through once; approving for the folder, every call of ",
              el("span", { cls: "mono", text: denial.rule }),
            )
          : denial.rule
            ? el("div", {}, "approving allows: ", el("span", { cls: "mono", text: denial.rule }))
            : el("div", { cls: "error", text: denial.why_not || "no exact rule; it cannot be approved as is" }),
        denial.note ? el("div", { cls: "muted", text: denial.note }) : null,
      ),
    );
  }
  append(body, heading("h3", "Refused calls"), list);
  const hidden = logic.hiddenInRules(data);
  if (hidden.length) {
    body.appendChild(
      el("p", {
        cls: "warn-line",
        text: `A rule here holds hidden characters (${hidden.join(", ")}), so it may not do what it reads as. It can be approved once, never for the folder.`,
      }),
    );
  }
  if (data.can_continue === false) body.appendChild(el("p", { cls: "muted", text: "This agent cannot be resumed, so it cannot be approved." }));
  checkBlock(body, data.check, []);
}

/** A review's facts in one row under its title: the words, with a mark beside a state. */
function factStrip(item) {
  if (item.kind !== "review") return null;
  return el(
    "ul",
    { cls: ["plain", "glance"], attrs: { "aria-label": "At a glance" } },
    logic.reviewFacts(item.data).map((fact) =>
      el(
        "li",
        { cls: ["glance-item", fact.tone ? `tone-${fact.tone}` : null] },
        fact.added === undefined
          ? null
          : [
              el("span", { cls: ["count-added", "data"], text: `+${fact.added}` }),
              el("span", { cls: ["count-removed", "data"], text: `-${fact.deleted}` }),
            ],
        el("span", { text: fact.text }),
      ),
    ),
  );
}

function reviewBody(body, item, diffBox) {
  const data = item.data || {};
  const files = el("ul", { cls: ["plain", "files"] });
  for (const path of data.paths || []) files.appendChild(el("li", { text: path }));
  const counts =
    data.added !== null && data.added !== undefined ? `, +${data.added} -${data.deleted}` : "";
  const many = data.compared === false ? "not known" : data.files || 0;
  append(body, heading("h3", `Changed files (${many})${counts}`), files);
  if (data.tree && item.session_id) {
    // The review item has the paths; the per-file line counts come from the diff.
    loadDiff(item.session_id, "review")
      .then((found) => fill(files, fileItems(found.files)))
      .catch(() => {});
  }
  const effects = data.effects || [];
  if (effects.length) {
    const list = el("ul", { cls: ["plain", "files"] });
    for (const effect of effects) list.appendChild(el("li", { text: logic.effectLine(effect) }));
    const more = data.effects_total > effects.length ? ` (showing ${effects.length})` : "";
    append(body, heading("h3", `Ran outside the diff: ${data.effects_total || effects.length}${more}`), list);
  }
  for (const note of logic.reviewNotes(data)) body.appendChild(el("p", { cls: "muted", text: note }));
  checkBlock(body, data.check, data.check_paths || []);
  const refused = data.refused || [];
  if (refused.length) {
    // Refused although the check passed: never approved, and accepting does not allow them.
    const list = el("ul", { cls: ["plain", "files"] });
    for (const denial of refused) list.appendChild(el("li", { text: logic.denialLine(denial) }));
    append(body, heading("h3", `Refused calls, not approved: ${data.refused_total || refused.length}`), list);
  }
  verdictList(body, data.verdicts || []);
  diffBox.hidden = true;
}

function fileItems(files) {
  return (files || []).map((change) => {
    const counted = change.added !== null && change.added !== undefined;
    return el(
      "li",
      {},
      counted
        ? [
            el("span", { cls: "count-added", text: `+${change.added} ` }),
            el("span", { cls: "count-removed", text: `-${change.deleted}  ` }),
          ]
        : el("span", { cls: "muted", text: change.unshown ? "not shown  " : "binary  " }),
      change.path,
      counted && change.unshown ? el("span", { cls: "muted", text: "  (not all of it)" }) : null,
    );
  });
}

/** A check on a review item: the command, how it ended, and the end of its output. */
function checkBlock(body, check, paths) {
  if (!check) return;
  body.appendChild(heading("h3", "The check"));
  const parts = [
    el("div", { cls: "mono", text: check.command }),
    el("div", { text: logic.checkWords(check) }),
  ];
  if (check.send_backs) parts.push(el("div", { cls: "muted", text: `sent back ${logic.plural(check.send_backs, "time")} by the check` }));
  const before = logic.baseWords(check.base);
  if (before) parts.push(el("div", { cls: "muted", text: before }));
  if ((check.appeared || []).length) parts.unshift(el("div", { cls: "error", text: `${check.appeared.length === 1 ? "a protected path" : "protected paths"} appeared during the check: ${check.appeared.join(", ")}` }));
  // The output is text the agent's code printed: a text node, like every agent text here.
  if (check.result !== "pass" && String(check.output || "").trim()) parts.push(textBlock(check.output));
  // The same check's output on the clean copy, for comparing the two by eye.
  if (check.base && check.base.result !== "pass" && String(check.base.output || "").trim()) {
    parts.push(el("details", { cls: "said" }, el("summary", { text: "Its output before this conversation" }), textBlock(check.base.output)));
  }
  if (paths.length) parts.push(el("div", { cls: "muted", text: `changed by the check: ${paths.join(", ")}` }));
  body.appendChild(el("div", { cls: "block" }, parts));
}

function verdictList(body, verdicts) {
  if (!verdicts.length) return;
  body.appendChild(heading("h3", "What the judge said"));
  for (const entry of verdicts) {
    const notes = logic.verdictNotes(entry);
    body.appendChild(
      el(
        "div",
        { cls: "block" },
        el("div", { text: logic.verdictWords(entry) }),
        requirementList(entry),
        notes ? el("div", { cls: "prose", text: notes }) : null,
      ),
    );
  }
}

/** What the task asked for, one line each, with what the judge says shows it. */
function requirementList(entry) {
  const rows = logic.requirementRows(entry);
  if (!rows.length) return null;
  return el(
    "ul",
    { cls: ["plain", "asked"] },
    rows.map((row) =>
      el(
        "li",
        { cls: `tone-${row.tone}` },
        el("span", { cls: "asked-state", text: row.word }),
        el("span", {}, row.what, row.why ? el("span", { cls: "muted", text: ` (${row.why})` }) : null),
      ),
    ),
  );
}

async function toggleDiff(item, diffBox) {
  if (!diffBox.hidden) {
    diffBox.hidden = true;
    clear(diffBox); // a closed diff must not hold back the inbox's redraws
    return;
  }
  diffBox.hidden = false;
  fill(diffBox, el("p", { cls: "muted", text: "Loading the diff." }));
  try {
    const found = await loadDiff(item.session_id, "review");
    fill(diffBox, diffView(found));
  } catch (error) {
    if (!(error instanceof Refused)) fill(diffBox, el("p", { cls: "error", text: error.message }));
  }
}

function loadDiff(sessionId, scope) {
  return api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}/diff` + logic.query({ scope }));
}

function diffView(found) {
  const files = found.files || [];
  const lines = el("div", { cls: "diff" });
  for (const line of logic.classifyDiff(found.patch)) {
    lines.appendChild(el("span", { cls: ["line", line.kind], text: line.text }));
  }
  return el(
    "div",
    {},
    el("div", { text: `${logic.plural(files.length, "file")} changed` }),
    el("ul", { cls: ["plain", "files"] }, fileItems(files)),
    logic.reviewNotes(found).map((note) => el("p", { cls: "muted", text: note })),
    found.patch ? lines : el("p", { cls: "muted", text: "No text changes." }),
    found.truncated ? el("p", { cls: "muted", text: "Cut here: the diff is longer than Elamness shows in one piece." }) : null,
  );
}

function planItemBody(body, data) {
  if (data.why) body.appendChild(el("p", { cls: "muted", text: String(data.why) }));
  planParts(body, {
    task: data.task,
    text: data.text,
    done_when: data.done_when,
    points: data.points,
    verdicts: data.verdicts,
  });
  if (data.read_code === false) body.appendChild(el("p", { cls: "muted", text: "The judge did not read the code." }));
  if (data.plan_id) body.appendChild(el("div", {}, "Whole plan: ", button(data.plan_id, () => show("plan", data.plan_id), { link: true })));
}

function planParts(body, plan) {
  if (plan.task) append(body, heading("h3", "Task"), textBlock(plan.task, "prose"));
  append(body, heading("h3", "Plan"), plan.text ? textBlock(plan.text, "prose") : el("p", { cls: "muted", text: "No plan yet." }));
  const done = String(plan.done_when || "").trim();
  append(body, heading("h3", "Done when"), done ? textBlock(done, "prose") : el("p", { cls: "muted", text: "The plan has no DONE WHEN list." }));
  const points = plan.points || [];
  if (points.length) {
    body.appendChild(heading("h3", "Points"));
    for (const point of points) {
      body.appendChild(
        el(
          "div",
          { cls: "block" },
          el("div", {}, el("strong", { text: `Point ${point.id} (${logic.pointWords(point)}): ` }), String(point.text || "")),
          point.planner_reason ? el("div", { cls: "muted", text: `planner: ${point.planner_reason}` }) : null,
          point.judge_reason ? el("div", { cls: "muted", text: `judge: ${point.judge_reason}` }) : null,
        ),
      );
    }
  }
  const verdicts = plan.verdicts || [];
  if (verdicts.length) {
    body.appendChild(heading("h3", "Verdicts"));
    for (const entry of verdicts) body.appendChild(el("div", { cls: "block", text: logic.planVerdictWords(entry) }));
  }
}

// ---------------------------------------------------------------- sessions

async function drawSessions(_id, current) {
  const { sessions, total } = await api("GET", "/v1/sessions" + logic.query({ newest: sessionsShown }));
  if (!current()) return;
  sessions.reverse(); // newest first
  const rows = el("div", { cls: "rows" });
  for (const session of sessions) {
    rows.appendChild(
      el(
        "button",
        { cls: ["row", "card"], attrs: { type: "button" }, on: { click: () => show("session", session.id) } },
        el("span", { cls: "mono", text: session.id }),
        el("span", { cls: "state" }, el("span", { cls: ["dot", "dot-" + logic.runState(session).dot] }), logic.runState(session).word),
        el("span", { text: session.harness }),
        el("span", { text: session.model || session.requested_model || "-" }),
        el("span", { cls: "muted", text: session.role }),
        el("span", { cls: "muted" }, ageText(session.created_at)),
        el("span", { cls: ["muted", "wide"], text: logic.short(logic.promptWords(session, sessions), 120) }),
      ),
    );
  }
  const hidden = total > sessions.length;
  const more = button("Show older sessions", async () => {
    sessionsShown *= 5;
    await drawSessions(_id, current);
  });
  fill(
    main,
    heading("h1", sessions.length ? "Sessions" : "No sessions yet"),
    rows,
    hidden ? el("p", { cls: "muted", text: `The newest ${sessions.length} of ${total}.` }) : null,
    hidden ? more : null,
  );
}

async function drawSession(sessionId, current) {
  const detail = await api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}`);
  if (!current()) return;
  const header = el("div");
  const items = el("div");
  const conversation = el("div");
  const costs = el("div");
  const calls = el("div");
  const pair = el("div");
  // The newest line of each run in the conversation, from the events that arrive while
  // the page is open, for the worker and judge view.
  const tails = new Map();
  let memberIds = new Set([sessionId]);
  const plan = el("div");
  // The events scroll in a box of their own, which follows the newest line only while the
  // reader is at the bottom: reading earlier output during a run is never pulled away.
  const events = el("div", { cls: "events", attrs: { "aria-live": "polite", "aria-label": "Events", tabindex: "0" } });
  let unseen = 0;
  const below = button("", () => toEnd(true), { cls: "new-below" });
  below.hidden = true;
  const atEnd = () =>
    !(events.scrollHeight > events.clientHeight) || events.scrollHeight - events.scrollTop - events.clientHeight < 24;
  const toEnd = (focus = false) => {
    events.scrollTop = events.scrollHeight;
    unseen = 0;
    below.hidden = true;
    if (focus) events.focus();
  };
  events.addEventListener("scroll", () => {
    if (atEnd()) toEnd();
  });
  const diffBox = el("div");
  const scope = el(
    "select",
    { attrs: { "aria-label": "Diff scope" } },
    el("option", { attrs: { value: "review" }, text: "everything waiting for review" }),
    el("option", { attrs: { value: "round" }, text: "only this run" }),
    el("option", { attrs: { value: "conversation" }, text: "the whole conversation" }),
  );
  // Said beside the button while it is off, so a greyed-out button never goes unexplained.
  const diffWhy = el("span", { cls: "muted", attrs: { role: "status" } });
  const loadButton = button("View diff", async () => {
    fill(diffBox, el("p", { cls: "muted", text: "Loading the diff." }));
    try {
      fill(diffBox, diffView(await loadDiff(sessionId, scope.value)));
    } catch (error) {
      if (!(error instanceof Refused)) fill(diffBox, el("p", { cls: "error", text: error.message }));
    }
  });
  fill(
    main,
    heading("h1", `Session ${detail.session.id}`),
    items,
    pair,
    costs,
    calls,
    header,
    plan,
    heading("h2", "Events"),
    el("div", { cls: "events-wrap" }, events, below),
    heading("h2", "Diff"),
    el("div", { cls: "buttons" }, scope, loadButton, diffWhy),
    diffBox,
    heading("h2", "Conversation"),
    conversation,
  );

  let session = detail.session;
  const drawHeader = (found) => {
    session = found.session;
    fill(header, sessionHeader(session));
    const open = found.inbox.filter((item) => item.status === "open");
    fill(items, open.length ? [heading("h2", "Waiting for you"), open.map((item) => inboxCard(item))] : []);
    const running = session.status === "starting" || session.status === "running";
    const gone = session.copies_deleted_at;
    loadButton.disabled = running || Boolean(gone);
    diffWhy.textContent = running ? "The diff can be read once this run ends." : gone ? `${logic.copiesDeletedWords(gone)}.` : "";
  };
  drawHeader(detail);

  const drawConversation = async () => {
    const found = await api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}/conversation`);
    if (!current()) return;
    fill(conversation, conversationView(found, sessionId));
    const owner = session.role === "judge" && session.judges
      ? await api("GET", `/v1/sessions/${encodeURIComponent(session.judges)}/conversation`) : found;
    if (!current()) return;
    const members = [...owner.sessions, ...owner.judges];
    memberIds = new Set(members.map((member) => member.id));
    fill(pair, pairView(owner, tails, sessionId));
    // Preserve keyboard focus while the user edits token rates.
    if (document.activeElement?.tagName === "INPUT" && costs.contains(document.activeElement)) return;
    fill(costs, codingCostView(members));
  };
  // How the run is connected, its folder's budget and its model calls: read again when
  // a call is recorded or a budget changes, a little later, so a burst is read once.
  const drawCalls = async () => {
    let found, held;
    try {
      [found, held] = await Promise.all([
        api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}/calls`),
        session.folder ? api("GET", "/v1/budgets" + logic.query({ folder: session.folder })) : { budgets: [] },
      ]);
    } catch (error) {
      if (current() && !(error instanceof Refused)) fill(calls, el("p", { cls: "error", text: `The calls could not be read: ${error.message}` }));
      return;
    }
    if (!current()) return;
    // A budget being typed is never wiped by a call arriving.
    if (document.activeElement?.tagName === "INPUT" && calls.contains(document.activeElement)) return;
    fill(calls, callsView(found, session.folder, held.budgets[0] || null, drawCalls));
  };
  let callsTimer = null;
  const callsSoon = () => {
    if (callsTimer) return;
    callsTimer = setTimeout(() => {
      callsTimer = null;
      drawCalls().catch(() => {});
    }, 800);
  };
  const drawPlanPart = async () => {
    if (!session.plan_id) return;
    const found = await api("GET", `/v1/plans/${encodeURIComponent(session.plan_id)}`);
    if (!current()) return;
    const body = el("div", { cls: "card" });
    append(body, el("div", {}, `Plan ${found.plan.id}, ${found.plan.status}: `, button("open the plan", () => show("plan", found.plan.id), { link: true })));
    fill(plan, heading("h2", "Plan"), body);
  };

  // Events: listen first, then read the history, so nothing falls between the two.
  let shown = 0;
  const queued = [];
  let ready = false;
  const add = (event) => {
    if (event.seq <= shown) return;
    shown = event.seq;
    const line = logic.eventLine(event);
    if (!line) return;
    const following = !ready || atEnd();
    events.appendChild(el("div", { cls: ["event", "event-" + line.kind], text: line.text }));
    if (!ready) return; // the history ends at its newest line once it is all drawn
    if (following) {
      toEnd();
      return;
    }
    unseen += 1;
    below.textContent = `${logic.plural(unseen, "new line")} below`;
    below.hidden = false;
  };
  const ours = (event) =>
    event.session_id === sessionId ||
    (session.plan_id && event.type.startsWith("plan.") && (event.data || {}).plan_id === session.plan_id);
  let timer = null;
  listeners.add((event) => {
    if (event.type.startsWith("budget.") || (event.session_id === sessionId && CALL_EVENTS.has(event.type))) callsSoon();
    if (memberIds.has(event.session_id)) {
      const line = logic.eventLine(event);
      if (line) tails.set(event.session_id, line.text);
    }
    if (!ours(event) && !memberIds.has(event.session_id) &&
        !memberIds.has(event.data?.judges) && !memberIds.has(event.data?.parent_id) &&
        !memberIds.has(event.data?.root_id)) return;
    if (ours(event)) {
      if (!ready) queued.push(event);
      else add(event);
    }
    if (!timer) {
      timer = setTimeout(async () => {
        timer = null;
        try {
          const found = await api("GET", `/v1/sessions/${encodeURIComponent(sessionId)}`);
          if (current()) drawHeader(found);
          await drawConversation();
        } catch {
          // shown on the next refresh
        }
      }, 500);
    }
  });
  // The session's own events, and for a session of a plan every step of that plan,
  // which other sessions of the plan wrote. Merged in log order.
  const history = await readEvents({ session_id: sessionId });
  if (session.plan_id) {
    const steps = await readEvents({ types: "plan.requested,plan.drafted,plan.verdict,plan.settled" });
    for (const event of steps) {
      if ((event.data || {}).plan_id === session.plan_id && event.session_id !== sessionId) history.push(event);
    }
  }
  if (!current()) return;
  history.sort((a, b) => a.seq - b.seq);
  for (const event of history) add(event);
  ready = true;
  toEnd();
  for (const event of queued.splice(0)) add(event);
  if (!events.firstChild) events.appendChild(el("div", { cls: ["event", "muted"], text: "No events yet." }));
  await Promise.all([drawConversation(), drawPlanPart(), drawCalls()]);
}

// The events after which a session's calls and budget are read again.
const CALL_EVENTS = new Set(["session.started", "session.usage", "session.finished", "session.cancelled"]);

/** How a session is connected, its folder's budget with a way to set it, and each model
 * call it made with Elamness's estimate, as `elam calls` and `elam budget` say them. */
function callsView(found, folder, budget, redraw) {
  const card = el("section", { cls: ["card", "calls-card"] });
  const rows = (found.calls || []).map(logic.callCells);
  const dated = `Estimate at ${found.prices_as_of || "unknown"} prices`;
  let table = el("p", { cls: "muted", text: "No model calls recorded for this session." });
  if (rows.length) {
    table = el(
      "details",
      { cls: "card-details" },
      el("summary", { text: `Each call (${rows.length})` }),
      scoreTable([...logic.CALL_HEADERS, dated], rows),
    );
    table.open = rows.length <= 12;
  }
  append(
    card,
    heading("h2", "Connection and calls"),
    el("p", {}, el("strong", { text: "Connected: " }), logic.connectedWords(found.harness, found)),
    folder ? budgetRow(folder, budget, redraw) : null,
    table,
    logic.callsSummary(found).map((line) => el("p", { cls: "muted", text: line })),
  );
  return card;
}

/** A folder's budget and the controls that set, change or remove it. */
function budgetRow(folder, budget, redraw) {
  const box = el("input", { attrs: { type: "number", min: "0", placeholder: "USD", "aria-label": `Budget for ${folder}, in US dollars` } });
  box.step = "any";
  const said = el("span", { cls: "muted", attrs: { role: "status" } });
  const send = async (method, path, body) => {
    said.textContent = "";
    try {
      await api(method, path, body);
      box.value = "";
      box.blur();
      await redraw();
    } catch (error) {
      if (!(error instanceof Refused)) said.textContent = error.message;
    }
  };
  const set = button(budget ? "Change budget" : "Set budget", () => {
    const usd = Number(box.value);
    if (!box.value || !(usd > 0)) {
      said.textContent = "Type an amount in US dollars, more than 0.";
      return;
    }
    send("POST", "/v1/budgets", { folder, usd });
  });
  box.addEventListener("keydown", (event) => {
    if (event.key === "Enter") set.click();
  });
  const controls = [box, set];
  if (budget) controls.push(button("Remove budget", () => send("DELETE", `/v1/budgets/${encodeURIComponent(budget.id)}`)));
  const since = budget ? logic.clockTime(new Date(budget.set_at)) : "";
  const words = budget
    ? `${logic.budgetWords(budget)} since ${since}, for runs in ${folder}`
    : `none for runs in ${folder}. Runs on an API key are counted from when it is set; a run does not start once it is used up, and a run is stopped at the call that uses it up.`;
  return el("div", { cls: "budget-row" }, el("p", {}, el("strong", { text: "Budget: " }), words), el("div", { cls: "buttons" }, controls, said));
}

/** Every event that matches, read a page at a time. */
async function readEvents(params) {
  const found = [];
  let after = 0;
  for (;;) {
    const page = await api("GET", "/v1/events" + logic.query({ ...params, after, limit: 500 }));
    found.push(...page.events);
    if (page.events.length < 500) return found;
    after = page.events[page.events.length - 1].seq;
  }
}

/** One flag of repeated calls: what was repeated, how often, and that nothing stopped it. */
function repeatNotice(flag) {
  return el(
    "div",
    { cls: "notice-repeat", attrs: { role: "note" } },
    el("strong", { text: "Repeating: " + logic.repeatWords(flag) }),
    el("div", {}, el("code", { cls: "mono", text: logic.short(JSON.stringify(flag.input ?? {}), 300) })),
    el("div", { cls: "muted", text: `From ${flag.first_at} to ${flag.latest_at}. Elamness stops nothing for this; cancel the run if it is stuck.` }),
  );
}

function sessionHeader(session) {
  const role = session.role !== "worker" ? session.role : null;
  const fields = el(
    "dl",
    { cls: "fields" },
    field("status", logic.runState(session).word === "stopped" ? `stopped by the provider: ${logic.failureWords(session.failure)}` : session.status),
    field("agent", session.harness),
    field("model", session.model || session.requested_model),
    field("role", role),
    field("permission mode", session.permission_mode ? logic.modeWords(session.permission_mode).replace(/^permission mode /, "") : null),
    field("directory", session.cwd),
    field("passes", (session.env_granted || []).join(", ")),
    field("judge", session.judge ? `${[session.judge.harness, session.judge.model].filter(Boolean).join("/")}, up to ${logic.plural(session.judge.send_backs, "send-back")}` : null),
    field("check", session.check ? `${session.check.command}, up to ${logic.plural(session.check.send_backs, "send-back")}${session.check.unsandboxed ? ", no sandbox" : ""}` : null),
    field("task", session.task_id ? el("span", {}, taskLink(session.task_id), session.attempt ? `, attempt ${session.attempt}` : "") : null),
    field("trial", session.trial_id ? el("span", {}, trialLink(session.trial_id), `, ${logic.trialRunName(session.trial)}`) : null),
    field("reads", session.judges ? sessionLink(session.judges) : null),
    field("continues", session.parent_id ? sessionLink(session.parent_id) : null),
    field("why", session.reason !== "start" ? session.reason : null),
    field("sent back", session.round ? logic.plural(session.round, "time") : null),
    field("started", session.created_at),
    field("ended", session.finished_at),
    field("turns", session.num_turns === null || session.num_turns === undefined ? null : String(session.num_turns)),
    field("peak memory", logic.memoryWords(session.peak_memory_bytes)),
    field("refused calls", session.denials ? String(session.denials) : null),
    field("error", session.error),
  );
  const parts = [fields];
  for (const flag of session.repeating || []) parts.push(repeatNotice(flag));
  parts.push(heading("h3", "Prompt"), textBlock(session.prompt));
  if (session.result) parts.push(heading("h3", "Result"), textBlock(session.result));
  if (session.changed_files) {
    const counts = session.added !== null && session.added !== undefined ? `, +${session.added} -${session.deleted}` : "";
    parts.push(
      heading("h3", `Changed files (${session.changed_files})${counts}`),
      el("ul", { cls: ["plain", "files"] }, (session.changed_paths || []).map((path) => el("li", { text: path }))),
    );
  }
  if ((session.saved_rules || []).length) {
    parts.push(heading("h3", "Started with rules saved for its folder"), el("ul", { cls: ["plain", "files"] }, session.saved_rules.map((rule) => el("li", { text: rule }))));
  }
  for (const note of logic.reviewNotes(session)) parts.push(el("p", { cls: "muted", text: note }));
  if ((session.effects || []).length) {
    parts.push(
      heading("h3", `Ran outside the diff (${session.effects.length})`),
      el("ul", { cls: ["plain", "files"] }, session.effects.map((effect) => el("li", { text: logic.effectLine(effect) }))),
    );
  }
  const actions = el("div", { cls: "buttons" });
  if (session.status === "starting" || session.status === "running") {
    actions.appendChild(
      button("Cancel", async () => {
        try {
          await api("POST", `/v1/sessions/${encodeURIComponent(session.id)}/cancel`);
        } catch (error) {
          if (!(error instanceof Refused)) flash(error.message);
        }
      }),
    );
  }
  parts.push(actions);
  return parts;
}

/** Costs of one conversation including each review prompt. */
function codingCostView(members) {
  const card = el("section", { cls: ["card", "coding-cost"] });
  const prices = el("div");
  const update = () => {
    const rows = [...members].sort((a, b) => a.created_seq - b.created_seq).map((s) => [
      logic.short(s.prompt || s.id, 80), s.role || "worker",
      s.model || s.requested_model || s.harness, logic.queryCostWords(logic.agentQueryCost(s, codingRates)),
    ]);
    fill(prices, el("div", { cls: "cost-title" }, heading("h2", "Coding-agent costs"),
      el("strong", { text: "Run total: " + logic.agentRunCost(members, codingRates) })),
      el("p", { cls: "muted", text: "API-equivalent USD for each submitted prompt, including follow-ups and reviews." }),
      scoreTable(["Prompt", "Role", "Model / agent", "Query cost"], rows));
  };
  update();
  append(card, prices);
  const seen = new Set();
  for (const s of members) {
    const price = logic.agentQueryCost(s, codingRates);
    // Typed rates are for a run Elamness could not price from its own lists.
    if (price.listed || (price.source !== "rates needed" && price.source !== "estimated")) continue;
    const key = logic.agentRateKey(s);
    if (seen.has(key)) continue;
    seen.add(key);
    const model = s.model || s.requested_model || `query ${s.id}`;
    const form = el("details", { cls: "card-details" }, el("summary", { text: `Token prices for ${model}` }));
    const row = el("fieldset", { cls: "bench-rates" }, el("legend", { text: "USD per million tokens" }));
    const inputs = {};
    for (const [k, name] of [["input", "Uncached input"], ["cached", "Cached input"], ["output", "Output"]]) {
      const box = el("input", { attrs: { type: "number", min: 0, value: codingRates.get(key)?.[k] ?? "" } });
      box.step = "any";
      inputs[k] = box;
      append(row, el("label", {}, name, box));
    }
    const status = el("span", { attrs: { role: "status" } });
    append(form, row, button("Apply prices", () => {
      const rates = {};
      for (const [k, box] of Object.entries(inputs)) {
        if (!box.value.trim() || box.validity?.badInput || !Number.isFinite(Number(box.value)) || Number(box.value) < 0) {
          fill(status, "Enter all three rates. Use 0 for a free tier.");
          box.focus();
          return;
        }
        rates[k] = Number(box.value);
      }
      codingRates.set(key, rates);
      fill(status, "Prices applied for this window.");
      update();
    }), status);
    append(card, form);
  }
  return card;
}

/**
 * A judged conversation's worker and judge side by side: one row for each worker run,
 * with the check on it, and the judge that read it with its verdict and notes. A run
 * still going shows its newest line.
 */
function pairView(found, tails, currentId) {
  const rows = logic.pairRounds(found);
  const root = rows.length ? rows[0].worker : null;
  if (!root || (root.role && root.role !== "worker") || !(root.judge || (found.judges || []).length)) return [];
  const who = (setup) => [setup && setup.harness, setup && (setup.model || setup.requested_model)].filter(Boolean).join("/");
  const name = (session) => (session.id === currentId ? el("strong", { cls: "mono", text: session.id }) : sessionLink(session.id));
  const going = (session) => ["running", "starting"].includes(logic.runState(session).word) && tails.get(session.id);
  const workerCell = (row) => {
    const s = row.worker;
    const lines = [el("div", {}, name(s), ` ${logic.runState(s).word}`), el("div", { cls: "muted", text: logic.runWhy(s) })];
    if (s.changed_files) {
      const counts = s.added !== null && s.added !== undefined ? `, +${s.added} -${s.deleted}` : "";
      lines.push(el("div", { text: `${logic.plural(s.changed_files, "changed file")}${counts}` }));
    }
    if (row.check) lines.push(el("div", { text: `check ${logic.checkWords(row.check)}` }));
    if (going(s)) lines.push(el("div", { cls: ["mono", "pair-tail"], text: tails.get(s.id) }));
    return el("td", {}, lines);
  };
  const judgeCell = (row) => {
    const lines = [];
    if (row.judge) lines.push(el("div", {}, name(row.judge), ` ${logic.runState(row.judge).word}`));
    if (row.verdict) {
      lines.push(el("div", { text: logic.verdictWords(row.verdict) }));
      lines.push(requirementList(row.verdict));
      const notes = logic.verdictNotes(row.verdict);
      if (notes) lines.push(el("div", { cls: "prose", text: logic.short(notes, 600) }));
    } else lines.push(el("div", { cls: "muted", text: logic.judgeWaitWords(row) }));
    if (row.judge && going(row.judge)) lines.push(el("div", { cls: ["mono", "pair-tail"], text: tails.get(row.judge.id) }));
    return el("td", {}, lines);
  };
  const table = el(
    "table",
    { cls: ["score", "pair"] },
    el("thead", {}, el("tr", {}, el("th", { text: "Run" }), el("th", { text: `Worker, ${who(root) || root.harness}` }), el("th", { text: `Judge, ${who(root.judge) || "none set"}` }))),
    el("tbody", {}, rows.map((row) => el("tr", {}, el("th", { text: String(row.number) }), workerCell(row), judgeCell(row)))),
  );
  return [heading("h2", "Worker and judge"), el("div", { cls: "score-wrap" }, table)];
}

function conversationView(found, currentId) {
  const list = el("ul", { cls: "plain" });
  for (const member of found.sessions) {
    list.appendChild(
      el(
        "li",
        {},
        member.id === currentId ? el("strong", { cls: "mono", text: member.id }) : sessionLink(member.id),
        `  ${member.status}, ${member.reason}${member.round ? `, sent back ${logic.plural(member.round, "time")}` : ""}`,
        `, ${logic.short(member.prompt, 80)}`,
      ),
    );
  }
  const judges = el("ul", { cls: "plain" });
  for (const judge of found.judges) {
    judges.appendChild(
      el(
        "li",
        {},
        judge.id === currentId ? el("strong", { cls: "mono", text: judge.id }) : sessionLink(judge.id),
        `  ${[judge.harness, judge.model || judge.requested_model].filter(Boolean).join("/")}, ${judge.status}, reads `,
        sessionLink(judge.judges),
      ),
    );
  }
  const verdicts = el("div");
  verdictList(verdicts, found.verdicts || []);
  const checks = el("ul", { cls: "plain" });
  for (const entry of found.checks || []) {
    checks.appendChild(el("li", {}, sessionLink(entry.session_id), `  round ${Number(entry.round || 0) + 1}: ${logic.checkWords(entry)}`));
  }
  return [
    el("p", { cls: "muted", text: `Started by ${found.root_id}; ${logic.plural(found.sessions.length, "run")}.` }),
    list,
    found.judges.length ? [heading("h3", "Judges"), judges] : null,
    (found.checks || []).length ? [heading("h3", "Checks"), checks] : null,
    found.landing ? el("p", { cls: "landing", text: logic.landingLine(found.landing) }) : null,
    verdicts,
  ];
}

// -------------------------------------------------------------------- plans

async function drawPlan(planId, current) {
  const draw = async () => {
    const found = await api("GET", `/v1/plans/${encodeURIComponent(planId)}`);
    if (!current()) return;
    const plan = found.plan;
    const who = (setup) => [setup && setup.harness, setup && setup.model].filter(Boolean).join("/");
    const body = el("div");
    append(
      body,
      heading("h1", `Plan ${plan.id}`),
      el(
        "dl",
        { cls: "fields" },
        field("status", plan.status),
        field("planner", who(plan.planner)),
        field("plan judge", who(plan.judge)),
        field("worker", who(plan.worker)),
        field("send-backs", `up to ${plan.send_backs}`),
        field("start", plan.start === "auto" ? "when the two agree" : "when you approve"),
        field("directory", plan.cwd),
        field("worker session", plan.worker_session_id ? sessionLink(plan.worker_session_id) : null),
      ),
    );
    planParts(body, plan);
    const open = found.inbox.filter((item) => item.status === "open");
    if (open.length) append(body, heading("h2", "Waiting for you"), open.map(inboxCard));
    const sessions = el("ul", { cls: "plain" });
    for (const session of found.sessions) {
      sessions.appendChild(el("li", {}, sessionLink(session.id), `  ${session.role}, ${session.harness}, ${session.status}`));
    }
    append(body, heading("h2", "Sessions"), sessions);
    fill(main, body);
  };
  await draw();
  let timer = null;
  listeners.add((event) => {
    const data = event.data || {};
    const nested = data.data || {};
    if (data.plan_id !== planId && nested.plan_id !== planId && !event.type.startsWith("inbox.")) return;
    if (timer) return;
    timer = setTimeout(() => {
      timer = null;
      const active = document.activeElement;
      if (active && main.contains(active) && active.tagName === "TEXTAREA") return;
      draw().catch(() => {});
    }, 500);
  });
}

// -------------------------------------------------------------------- tasks

function trialLink(trialId) {
  return button(trialId, () => show("trial", trialId), { link: true, cls: "data" });
}

function taskLink(taskId) {
  if (!taskId) return el("span", { cls: "muted", text: "-" });
  return button(taskId, () => show("task", taskId), { link: true, cls: "data" });
}

/** The attempts side by side, then where each one is. Every cell is a text node. */
function taskComparison(body, rows, dirtyRepo) {
  if (dirtyRepo) {
    body.appendChild(el("p", { cls: "muted", text: `${dirtyRepo} has uncommitted changes; no attempt has them.` }));
  }
  body.appendChild(scoreTable(logic.TASK_HEADERS, rows.map(logic.taskCells)));
  const where = el("ul", { cls: "plain" });
  for (const row of rows) {
    if (row.latest_session_id) {
      where.appendChild(
        el("li", {}, `attempt ${row.number}: `, sessionLink(row.latest_session_id), row.workspace ? `  in ${row.workspace}` : ""),
      );
    }
    if (row.error) where.appendChild(el("li", { cls: "error", text: `attempt ${row.number}: ${row.error}` }));
  }
  body.appendChild(where);
}

/** Accepting one attempt of a task, or closing the task with none chosen: held, like every
 * decision, before it is sent. `holder` is the item or the task page it is held for. */
function taskDecision(action, holder, message) {
  return () => {
    message.textContent = "";
    const path = `/v1/tasks/${encodeURIComponent(action.task)}/${action.verb}`;
    hold(
      holder,
      action.label,
      (extra) => api("POST", path, action.verb === "accept" ? { attempt: action.attempt } : {}, extra),
      (found) => {
        const chosen = action.verb === "accept" ? `attempt ${action.attempt} accepted` : "closed with none chosen";
        const id = (found && found.task && found.task.id) || action.task;
        const link = { text: `Open ${id}`, name: "task", id, words: chosen };
        flash([`${action.task}: ${chosen}; every workspace stays as it is. `, ...resultParts([link])], { fade: true });
        redrawDecided();
      },
    );
  };
}

/** One task: where its attempts start from, the comparison, and its buttons. */
async function drawTask(taskId, current) {
  const draw = async () => {
    const found = await api("GET", `/v1/tasks/${encodeURIComponent(taskId)}`);
    if (!current()) return;
    const task = found.task;
    const body = el("div");
    const message = el("div", { cls: "error" });
    append(
      body,
      heading("h1", `Task ${task.id}`),
      el(
        "dl",
        { cls: "fields" },
        field("status", logic.taskStatus(task)),
        field("repository", task.repo),
        field("commit", String(task.commit || "").slice(0, 12)),
        field("prompt", task.prompt),
      ),
    );
    taskComparison(body, task.attempts || [], task.dirty ? task.repo : null);
    const buttons = el("div", { cls: "buttons" });
    const holder = { id: "task:" + task.id, title: `Task ${task.id}` };
    const held = holds.get(holder.id);
    for (const action of logic.taskActions(task.id, task.attempts, task.status)) {
      const run = taskDecision(action, holder, message);
      buttons.appendChild(button(action.label, run, { primary: action.verb === "accept", disabled: !!held }));
    }
    append(body, buttons, message);
    if (held) {
      body.appendChild(
        el(
          "div",
          { cls: "held-note", attrs: { role: "status" } },
          el("span", { cls: "held-words", text: `${held.label}: sending in ${HOLD_MS / 1000} seconds.` }),
          button("Undo", () => undo(holder.id), { keys: "Z" }),
        ),
      );
    }
    if (task.status === "closed") {
      body.appendChild(el("p", { cls: "muted", text: "Nothing was merged, committed or pushed. Every workspace stays as it is." }));
    }
    fill(main, body);
  };
  await draw();
  let timer = null;
  listeners.add(() => {
    if (timer) return;
    timer = setTimeout(() => {
      timer = null;
      draw().catch(() => {});
    }, 500);
  });
}

// ------------------------------------------------------------------ new run

/** Browse project directories without exposing files or starting a session. */
function folderPicker(input, chosen = () => {}, words = "Browse folders") {
  const panel = el("div", { cls: "folder-picker", attrs: { hidden: true } });
  let generation = 0;
  const close = () => {
    generation++;
    panel.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    toggle.focus();
  };
  const load = async (path) => {
    const request = ++generation;
    fill(panel, el("span", { cls: "hint", attrs: { role: "status" }, text: "Loading folders…" }));
    try {
      const page = await api("GET", "/v1/folders" + logic.query({ path }));
      if (request !== generation) return;
      const nav = el("div", { cls: "folder-nav" });
      if (page.path) append(nav, button("‹ Back", () => load(page.parent)));
      const cancel = button("Close", close);
      append(nav, el("strong", { text: page.path || "Choose a starting location" }), cancel);
      const entries = el("ul", { cls: "folder-list" }, page.folders.map((entry) =>
        el("li", {}, button(entry.name, () => load(entry.path), { title: entry.path }))));
      const choose = button("Use this folder", () => {
        input.value = page.path;
        close();
        input.focus();
        chosen(page.path);
      }, { primary: true });
      fill(panel, nav, entries,
        !page.folders.length ? el("div", { cls: "hint", text: page.path ? "No subfolders here." : "No folders are available to browse." }) : null,
        page.truncated ? el("div", { cls: "hint", text: "More folders are available. Paste a full path to choose one directly." }) : null,
        page.selectable ? choose : null);
      (page.selectable ? choose : entries.querySelector("button") || cancel).focus();
    } catch (error) {
      if (request !== generation || error instanceof Refused) return;
      const back = button("Show starting locations", () => load(null));
      fill(panel, el("p", { cls: "error", attrs: { role: "alert" }, text: error.message }),
        el("div", { cls: "buttons" }, back, button("Close", close)));
      back.focus();
    }
  };
  const toggle = button(words, () => {
    if (!panel.hidden) { close(); return; }
    panel.hidden = false;
    toggle.setAttribute("aria-expanded", "true");
    load(input.value.trim() || null);
  });
  toggle.setAttribute("aria-expanded", "false");
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); close(); }
  });
  return el("div", {}, el("div", { cls: "folder-input" }, input, toggle), panel);
}

async function drawRun(_id, current) {
  const [{ harnesses }, { workspaces }] = await Promise.all([
    api("GET", "/v1/harnesses"),
    api("GET", "/v1/workspaces"),
  ]);
  if (!current()) return;
  const agentNames = AGENT_NAMES;
  const usable = harnesses.filter((harness) => harness.installed !== false).map((harness) => harness.name);
  const choose = (id, withNone) =>
    el(
      "select",
      { attrs: { id } },
      withNone ? el("option", { attrs: { value: "" }, text: "None" }) : null,
      usable.map((name) => el("option", { attrs: { value: name }, text: agentNames[name] || name })),
    );
  const text = (id, placeholder = "") => el("input", { attrs: { type: "text", id, placeholder, autocomplete: "off", spellcheck: "false" } });
  const number = (id, placeholder = "2") => el("input", { attrs: { type: "number", id, min: 0, max: 5, placeholder } });
  const check = (id, label, checked = false) => {
    const box = el("input", { attrs: { type: "checkbox", id, checked } });
    return { box, row: el("label", { cls: "check", attrs: { for: id } }, box, label) };
  };
  const label = (id, words) => el("label", { attrs: { for: id }, text: words });

  const harness = choose("run-harness", false);
  const model = text("run-model", "Use the agent’s default");
  const placeFolder = el("input", { attrs: { type: "radio", name: "place", id: "place-folder", value: "folder", checked: true } });
  const placeWorkspace = el("input", { attrs: { type: "radio", name: "place", id: "place-workspace", value: "workspace" } });
  const cwd = text("run-cwd", "Choose a folder or paste its full path");
  const workspace = el(
    "select",
    { attrs: { id: "run-workspace" } },
    workspaces.map((ws) => el("option", { attrs: { value: ws.id }, text: `${ws.name || ws.id}  (${ws.branch})` })),
  );
  const prompt = el("textarea", { attrs: { id: "run-prompt", rows: 3, placeholder: "For example, read the README and explain how to run the tests." } });
  const allow = el("textarea", { attrs: { id: "run-allow", rows: 2 } });
  const defaultRules = check("run-default-rules", "Allow the agent to edit files in the saved workspace", true);
  const ssh = check("run-ssh", "Share my SSH agent for authenticated Git commands");
  const judgeHarness = choose("run-judge", true);
  const judgeModel = text("run-judge-model", "model");
  const judgeSendBacks = number("run-judge-send-backs");
  const checkCommand = text("run-check", ".venv/bin/python -m pytest -q");
  const checkSendBacks = number("run-check-send-backs", "3");
  const planOn = check("run-plan", "Have the agents agree on a plan before starting");
  const plannerHarness = choose("run-planner", true);
  const plannerModel = text("run-planner-model", "model");
  const planJudgeHarness = choose("run-plan-judge", true);
  const planJudgeModel = text("run-plan-judge-model", "model");
  const planSendBacks = number("run-plan-send-backs");
  const planAsk = check("run-plan-ask", "Ask me to approve the plan before starting");
  const error = el("div", { cls: "error", attrs: { role: "alert" } });
  const folderField = el("div", {}, label("run-cwd", "Project folder"), folderPicker(cwd, () => showEvidence()));
  const workspaceField = el("div", {}, label("run-workspace", "Saved workspace"), workspace);
  const syncAgent = () => {
    allow.placeholder = harness.value === "codex" ? "workspace-write" :
      harness.value === "claude" ? "Bash(npm test)" : "One rule per line";
  };
  // How each agent's work in the chosen folder ended, from the scorecard. Shown, never chosen.
  const evidence = el("p", { cls: "hint", attrs: { id: "run-evidence", "aria-live": "polite" } });
  harness.setAttribute("aria-describedby", "run-evidence");
  let evidenceFor = null;
  const showEvidence = async () => {
    const chosen = workspaces.find((ws) => ws.id === workspace.value);
    const folder = placeWorkspace.checked ? (chosen && chosen.path) || "" : cwd.value.trim();
    if (folder === evidenceFor) return;
    evidenceFor = folder;
    let card = null;
    if (folder) {
      try {
        card = await api("GET", "/v1/scorecard" + logic.query({ cwd: folder }));
      } catch {
        card = null; // a folder still being typed, or one that cannot be read
      }
    }
    if (evidenceFor !== folder || !current()) return;
    fill(evidence, logic.agentEvidence(card, agentNames));
  };
  if (runStart) {
    harness.value = runStart.harness;
    prompt.value = runStart.prompt;
    cwd.value = runStart.cwd || "";
    runStart = null;
  }
  syncAgent();
  harness.addEventListener("change", syncAgent);
  const syncPlace = () => {
    cwd.disabled = !placeFolder.checked;
    workspace.disabled = !placeWorkspace.checked;
    workspaceField.hidden = !placeWorkspace.checked;
    folderField.hidden = placeWorkspace.checked;
    defaultRules.row.hidden = !placeWorkspace.checked;
  };
  placeFolder.addEventListener("change", syncPlace);
  placeWorkspace.addEventListener("change", syncPlace);
  syncPlace();
  for (const control of [cwd, workspace, placeFolder, placeWorkspace]) control.addEventListener("change", showEvidence);

  const start = async () => {
      if (submit.disabled) return; // a run is being started already
      error.textContent = "";
      if (!prompt.value.trim()) { error.textContent = "Describe what you want the agent to do."; prompt.focus(); return; }
      if (!placeWorkspace.checked && !cwd.value.trim()) { error.textContent = "Choose a project folder or paste its full path."; cwd.focus(); return; }
      let body;
      try {
        body = logic.runBody({
          harness: harness.value,
          model: model.value,
          place: placeWorkspace.checked ? "workspace" : "folder",
          cwd: cwd.value,
          workspaceId: workspace.value,
          prompt: prompt.value,
          allow: allow.value,
          grants: ssh.box.checked ? ["ssh"] : [],
          defaultRules: defaultRules.box.checked,
          judge: { harness: judgeHarness.value, model: judgeModel.value, sendBacks: judgeSendBacks.value },
          check: { command: checkCommand.value, sendBacks: checkSendBacks.value },
          plan: {
            on: planOn.box.checked,
            planner: { harness: plannerHarness.value, model: plannerModel.value },
            judge: { harness: planJudgeHarness.value, model: planJudgeModel.value },
            ask: planAsk.box.checked,
            sendBacks: planSendBacks.value,
          },
        });
      } catch (problem) {
        error.textContent = logic.visible(problem.message);
        return;
      }
      submit.disabled = true;
      try {
        const created = await api("POST", "/v1/sessions", body);
        if (created.plan) show("plan", created.plan.id);
        else show("session", created.session.id);
      } catch (problem) {
        if (!(problem instanceof Refused)) error.textContent = logic.visible(problem.message);
        submit.disabled = false;
      }
  };
  const submit = button("Start run", start, { primary: true, keys: "Meta+Enter Control+Enter" });
  // Enter adds a line, as in any text box, so a prompt with code in it is never sent half
  // written; ⌘Enter (Ctrl+Enter) starts the run, once however long it is held.
  prompt.addEventListener("keydown", (event) => {
    if (sendKey(event)) start();
  });

  const setting = (id, title, control, hint) => el("div", {}, label(id, title), control,
    hint ? el("p", { cls: "hint", text: hint }) : null);
  const advanced = el("details", { cls: "run-options" },
    el("summary", {}, "Advanced options", el("span", { cls: "hint", text: "Model, permissions, checks and review" })),
    el("div", { cls: "run-option-body" },
      setting("run-model", "Model override", model, "Leave blank to use the selected agent’s default model."),
      el("fieldset", {}, el("legend", { text: "Permissions" }),
        setting("run-allow", "Extra permission rules", allow, "Optional. Enter one rule per line for the selected agent."),
        defaultRules.row, ssh.row),
      el("fieldset", {}, el("legend", { text: "Check the result" }),
        setting("run-check", "Test command", checkCommand, "Runs after the agent finishes. A passing test lets the work proceed to review."),
        setting("run-check-send-backs", "Retries after a failed check", checkSendBacks)),
      el("fieldset", {}, el("legend", { text: "Ask another agent to review" }),
        el("div", { cls: "pair" }, setting("run-judge", "Reviewer", judgeHarness), setting("run-judge-model", "Reviewer model", judgeModel)),
        setting("run-judge-send-backs", "Revisions the reviewer can request", judgeSendBacks)),
      el("fieldset", {}, el("legend", { text: "Plan before starting" }), planOn.row,
        el("div", { cls: "pair" }, setting("run-planner", "Planner", plannerHarness, "Defaults to your reviewer."), setting("run-planner-model", "Planner model", plannerModel)),
        el("div", { cls: "pair" }, setting("run-plan-judge", "Plan reviewer", planJudgeHarness, "Defaults to your working agent."), setting("run-plan-judge-model", "Plan reviewer model", planJudgeModel)),
        setting("run-plan-send-backs", "Plan revisions", planSendBacks), planAsk.row)));
  const places = workspaces.length ? el("div", { cls: "run-places" },
    el("label", { cls: "check", attrs: { for: "place-folder" } }, placeFolder, "Use a folder"),
    el("label", { cls: "check", attrs: { for: "place-workspace" } }, placeWorkspace, "Use a workspace")) : null;
  submit.disabled = !usable.length;
  fill(main, el("div", { cls: "new-run" },
    el("header", { cls: "new-run-head" }, heading("h1", "New run"),
      el("p", { cls: "muted", text: "Give an agent a task to work on in your project." })),
    el("div", { cls: ["form", "run-sheet"] },
      setting("run-prompt", "What would you like done?", prompt, `Enter adds a line; ${shortcut("Enter")} starts the run.`),
      el("div", { cls: "run-target" },
        el("div", {}, label("run-harness", "Agent"), harness, evidence),
        el("div", { cls: "run-location" }, places, folderField, workspaceField)),
      !usable.length ? el("p", { cls: "error", text: "Install a supported agent to start a run." }) : null,
      advanced, error, el("div", { cls: "run-actions" }, submit))));
}

// --------------------------------------------------------------- scorecard

const SCORE_SINCE = [
  ["", "all time"],
  ["7", "the last 7 days"],
  ["30", "the last 30 days"],
  ["90", "the last 90 days"],
];

function scoreTable(headers, rows) {
  return el(
    "div",
    { cls: "score-wrap" },
    el(
      "table",
      { cls: "score" },
      el("thead", {}, el("tr", {}, headers.map((name) => el("th", { text: name })))),
      el("tbody", {}, rows.map((cells) => el("tr", {}, cells.map((cell) => el("td", { text: cell }))))),
    ),
  );
}

// One explicitly selected benchmark run, held only in this window. Its costs
// come from the target model records, independently of the coding agents.
let benchmarkRun = null;
let benchmarkSelection = 0;

function benchmarkDollars(value) {
  if (value === null || value === undefined) return "Unavailable";
  if (value > 0 && value < 0.00000001) return "<$0.00000001";
  return value.toLocaleString("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 8,
  });
}

function benchmarkCostPanel() {
  const picker = el("input", { attrs: { type: "file", id: "benchmark-records" } });
  picker.accept = ".jsonl,.ndjson";
  const content = el("div");
  const status = el("div", { cls: "muted", attrs: { role: "status" } });
  const draw = () => {
    clear(content);
    if (!benchmarkRun) return;
    const run = benchmarkRun;
    const result = logic.benchmarkCosts(run.records, run.rates);
    const clearRun = button("Close file", () => {
      benchmarkSelection++;
      benchmarkRun = null;
      picker.value = "";
      fill(status, "");
      draw();
      picker.focus();
    }, { link: true });
    append(content, el("div", { cls: "bench-file" }, el("strong", { text: run.filename }), clearRun));
    const offline = result.mode === "offline";
    const measures = el("dl", { cls: "bench-measures" });
    const measure = (label, value) => el("div", {}, el("dt", { text: label }), el("dd", { text: value }));
    append(measures,
      measure(result.complete || offline ? "Run cost" : "Known run cost", offline ? "Simulated" : benchmarkDollars(result.totalUsd)),
      measure(result.incrementalComplete || offline ? "New spend this run" : "Known new spend", benchmarkDollars(result.incrementalUsd)),
      measure("Queries", String(result.queryCount)),
    );
    append(content, measures);
    if (result.rows.some(row => row.source === "estimated")) append(content, el("p", { cls: "muted", text: "Estimate uses the model prices entered below." }));
    if (offline) {
      append(content, el("p", { cls: "muted", text: "Offline responses used a simulated client." }));
    } else {
      const parts = [`${result.pricedCount} of ${result.queryCount} queries priced. Run cost includes saved responses; new spend excludes responses reused from a previous invocation.`];
      const retries = result.rows.filter(row => row.partial).length;
      if (retries) parts.push(`Retry costs are incomplete for ${retries} ${retries === 1 ? "query" : "queries"}.`);
      if (result.pricedCount < result.queryCount) parts.push("Queries with missing usage or prices are excluded from the dollar subtotal.");
      if (result.rows.some(row => row.cached === null)) parts.push("New spend is unknown for rows without cache status.");
      append(content, el("p", { cls: "muted", text: parts.join(" ") }));
    }
    if (!offline) {
      const models = [...new Set(result.rows.filter((row) => row.source !== "reported").map((row) => row.model))];
      if (models.length) append(content, benchmarkRateForm(run, models, draw, status));
    }
    append(content, benchmarkQueries(result.rows));
  };
  picker.addEventListener("change", async () => {
    const file = picker.files && picker.files[0];
    if (!file) return;
    const selection = ++benchmarkSelection;
    fill(status, "Reading file…");
    try {
      if (file.size > 64 * 1024 * 1024) throw new Error("Choose a file smaller than 64 MiB.");
      const records = logic.parseBenchmarkRecords(await file.text());
      if (selection !== benchmarkSelection) return;
      benchmarkRun = { filename: file.name, records, rates: Object.create(null) };
      fill(status, "");
      draw();
    } catch (error) {
      if (selection !== benchmarkSelection) return;
      picker.value = "";
      fill(status, `Could not open ${file.name}. ${error.message}`);
    }
  });
  draw();
  return el("section", { cls: ["card", "benchmark-cost"] },
    heading("h2", "Benchmark costs"),
    el("label", { attrs: { for: "benchmark-records" }, text: "Open a run’s records.jsonl to see the cost of each query. The file stays in this window." }),
    picker, status, content,
  );
}

function benchmarkRateForm(run, models, redraw, status) {
  const inputs = [];
  const group = el("details", { cls: "card-details" },
    el("summary", { text: "Set model prices" }),
    el("p", { cls: "muted", text: "Enter USD per million tokens for the endpoint used by this run." }),
  );
  for (const model of models) {
    const saved = run.rates[model] || {};
    const row = el("fieldset", { cls: "bench-rates" }, el("legend", { text: model }));
    for (const [key, name] of [["input", "Input"], ["output", "Output"], ["cachedInput", "Cached input"]]) {
      const input = el("input", { attrs: { type: "number", min: 0, value: saved[key] ?? "", "aria-label": `${name} price for ${model}` } });
      input.step = "any";
      inputs.push({ model, key, input });
      append(row, el("label", {}, name, input));
    }
    append(group, row);
  }
  append(group, button("Apply prices", () => {
    const rates = Object.create(null);
    for (const { model, key, input } of inputs) {
      const value = input.value.trim();
      if (input.validity?.badInput || (value && (!Number.isFinite(Number(value)) || Number(value) < 0))) {
        fill(status, `Enter a nonnegative price for ${model}.`);
        input.focus();
        return;
      }
      if (value) (rates[model] ??= {})[key] = Number(value);
    }
    run.rates = rates;
    redraw();
    fill(status, "Prices applied.");
    const summary = main.querySelector(".benchmark-cost")?.querySelector("summary");
    if (summary) summary.focus();
  }));
  return group;
}

function benchmarkQueries(rows) {
  const pageSize = 25;
  let start = 0;
  const body = el("div");
  const range = el("span", { cls: "muted", attrs: { role: "status" } });
  const prev = button("Previous", () => { start -= pageSize; draw(); });
  const next = button("Next", () => { start += pageSize; draw(); });
  const draw = () => {
    const end = Math.min(start + pageSize, rows.length);
    const cells = rows.slice(start, end).map((row) => [
      row.itemId, row.model, row.dataset || "—", row.source === "simulated" ? "Simulated" : benchmarkDollars(row.costUsd),
      [row.source, row.partial ? "partial" : "", row.cached ? "reused response" : ""].filter(Boolean).join(", "),
    ]);
    fill(body, scoreTable(["Query", "Model", "Dataset", "Cost (USD)", "Basis"], cells));
    fill(range, `${start + 1}–${end} of ${rows.length}`);
    prev.disabled = start === 0;
    next.disabled = end >= rows.length;
  };
  draw();
  return el("div", {}, heading("h3", "Query costs"), body,
    rows.length > pageSize ? el("div", { cls: "buttons" }, prev, range, next) : null,
  );
}

/** Every folder's scorecard, read from the log by the daemon. `since` is a number of days. */
function sincePicker(view, since, label) {
  const picker = el(
    "select",
    { attrs: { "aria-label": label }, on: { change: () => show(view, picker.value || null) } },
    SCORE_SINCE.map(([value, text]) => el("option", { attrs: { value }, text })),
  );
  picker.value = since || "";
  return picker;
}

/** A count out of a total with a bar that fills to its share. */
function meterCell(part) {
  if (part.percent === null) return el("td", { cls: "muted", text: "-" });
  return el(
    "td",
    {},
    el("span", { cls: "meter", attrs: { role: "img", "aria-label": part.words } }, el("span", { cls: ["meter-fill", "p-" + part.percent] })),
    el("span", { cls: "meter-words", text: part.words }),
  );
}

/** A folder's agents, led by what you accepted and what an accepted change cost. */
function evalAgents(rows) {
  const body = rows.map(logic.evalAgent).map((row) => {
    const notes = [];
    if (row.open) notes.push(`${row.open} open`);
    if (row.notStarted) notes.push(`${row.notStarted} never started`);
    if (row.stopped) notes.push(`${row.stopped} stopped by the provider`);
    return el(
      "tr",
      {},
      el("th", { attrs: { title: logic.plural(row.conversations, "conversation") } }, el("span", { cls: "evals-agent", text: row.name }), notes.length ? el("span", { cls: "evals-note", text: notes.join(", ") }) : null),
      meterCell(row.accepted),
      meterCell(row.firstTime),
      meterCell(row.checkFirst),
      el("td", { text: row.sentBack }),
      el("td", { text: row.costEach }),
      el("td", { text: row.timeEach }),
    );
  });
  const headers = ["Agent", "Accepted", "No send-back", "Check first time", "Sent back", "Cost / accepted", "Time / accepted"];
  return el(
    "div",
    { cls: "score-wrap" },
    el("table", { cls: ["score", "evals"] }, el("thead", {}, el("tr", {}, headers.map((name) => el("th", { text: name })))), el("tbody", {}, body)),
  );
}

/** Tasks as a grid: one row per task, one column per agent, each cell how it ended. */
function taskGridView(tasks) {
  const grid = logic.taskGrid(tasks);
  if (!grid.rows.length) return null;
  const table = el(
    "table",
    { cls: ["score", "task-grid"] },
    el("thead", {}, el("tr", {}, el("th", { text: "Task" }), grid.agents.map((name) => el("th", { text: name })))),
    el(
      "tbody",
      {},
      grid.rows.map((row) =>
        el(
          "tr",
          {},
          el("td", { cls: "task-prompt" }, button(row.prompt, () => show("task", row.id), { link: true, title: row.id })),
          row.cells.map((cell) => (cell ? el("td", {}, el("span", { cls: ["outcome", "outcome-" + cell.kind], text: cell.words })) : el("td", { cls: "muted", text: "-" }))),
        ),
      ),
    ),
  );
  return [el("div", { cls: "score-wrap" }, table), grid.more ? el("p", { cls: "muted", text: `${logic.plural(grid.more, "older task")} not shown.` }) : null];
}

async function drawScore(since, current) {
  const card = await api("GET", "/v1/scorecard" + logic.query({ all: "1", since: since || null }));
  if (!current()) return;
  const parts = [
    el(
      "header",
      { cls: ["page-head", "page-head-row"] },
      heading("h1", "Evals"),
      el("label", { cls: "since" }, "Conversations started in ", sincePicker("score", since, "conversations started in")),
    ),
  ];
  parts.push(trialsCard(current));
  if (!card.folders.length) {
    parts.push(el("p", { cls: "muted", text: "No conversations yet. Each run you accept or send back is counted here, and a task given to two agents compares them." }));
  }
  for (const found of card.folders) {
    const section = el("section", { cls: "evals-folder" }, el("h2", { attrs: { title: found.folder }, text: folderName(found.folder) }), el("p", { cls: ["muted", "mono", "evals-path"], text: found.folder }));
    if (found.agents.length) {
      append(section, evalAgents(found.agents));
      append(section, el("details", { cls: "card-details" }, el("summary", { text: "Every count" }), scoreTable(logic.SCORE_AGENT_HEADERS, found.agents.map(logic.scoreAgentCells))));
    } else {
      append(section, el("p", { cls: "muted", text: "No worker conversations." }));
    }
    if (found.judges.length) append(section, heading("h3", "Judges"), scoreTable(logic.SCORE_JUDGE_HEADERS, found.judges.map(logic.scoreJudgeCells)));
    const graded = logic.gradedTaskAgents(found.task_agents);
    if (graded.length) {
      append(
        section,
        heading("h3", "Tasks given to several agents"),
        el("p", { cls: "muted", text: "Every attempt a task scheduled, started or not, on tasks with a check or a judge." }),
        scoreTable(logic.TASK_AGENT_HEADERS, graded.map(logic.taskAgentCells)),
      );
    }
    if ((found.pairs || []).length) {
      append(
        section,
        heading("h3", "Head to head"),
        el("p", { cls: "muted", text: "Two agents on the tasks both were given. Which attempt you kept is counted only where both solved it." }),
        scoreTable(logic.PAIR_HEADERS, found.pairs.map(logic.pairCells)),
      );
    }
    if ((found.tasks || []).length) append(section, heading("h3", "Each task"), taskGridView(found.tasks));
    const planning = logic.planningLine(found.planning);
    if (planning) append(section, el("p", { cls: "muted", text: planning }));
    parts.push(section);
  }
  if (card.folders.length) parts.push(el("div", { cls: "notes" }, logic.SCORE_NOTES.map((note) => el("p", { cls: "muted", text: note }))));
  parts.push(benchmarkCostPanel());
  fill(main, ...parts);
}

// ------------------------------------------------------------- skill trials

/** Call `draw` again a moment after an event that `about` says it is about, for as long as
 * this view is shown; a burst of them draws once. */
function drawAfter(about, draw) {
  let timer = null;
  listeners.add((event) => {
    if (timer || !about(event)) return;
    timer = setTimeout(() => {
      timer = null;
      draw().catch(() => {}); // shown at the next event
    }, 500);
  });
}

const TRIALS_SHOWN = 5;

/** On Evals: the newest trials, and the way to a new one. */
function trialsCard(current) {
  const list = el("div");
  let all = false;
  const draw = async () => {
    const { trials } = await api("GET", "/v1/trials");
    if (!current()) return;
    const more = trials.length - TRIALS_SHOWN;
    fill(
      list,
      trials.length ? el("ul", { cls: "trial-list" }, (all ? trials : trials.slice(0, TRIALS_SHOWN)).map(trialRow)) : null,
      more > 0 && !all ? button(`Show ${more} more`, () => { all = true; draw(); }, { link: true }) : null,
    );
  };
  draw().catch((error) => {
    if (current() && !(error instanceof Refused)) fill(list, el("p", { cls: "error", text: error.message }));
  });
  drawAfter((event) => event.type.startsWith("trial."), draw);
  return el(
    "section",
    { cls: ["card", "trials"] },
    el(
      "div",
      { cls: "trials-head" },
      el("div", {}, heading("h2", "Does a skill help?"),
        el("p", { cls: "muted", text: "Past tasks of yours run again, with the skill and without it, and each task's own check says which runs pass." })),
      button("Try a skill", () => show("trial")),
    ),
    list,
  );
}

function trialRow(trial) {
  const state = logic.trialState(trial);
  return el(
    "li",
    {},
    el(
      "button",
      { cls: "trial-row", attrs: { type: "button", title: trial.title }, on: { click: () => show("trial", trial.id) } },
      el("span", { cls: "state" }, el("span", { cls: ["dot", "dot-" + state.dot] }), state.word),
      el("strong", { text: trial.skill.name }),
      el("span", { cls: "trial-words", text: logic.trialWords(trial) }),
      el("span", { cls: "muted", text: folderName(trial.folder) }),
      el("span", { cls: ["muted", "trial-when"] }, ageText(trial.created_at)),
    ),
  );
}

function trialLines(body, lines) {
  for (const line of lines) if (line) body.appendChild(el("p", { cls: "trial-line", text: line }));
}

/** One trial: what it says, how each side did, what can be done, and every run. */
async function drawTrial(trialId, current, options = {}) {
  if (!trialId) return drawTrialForm(current, options.again);
  const path = `/v1/trials/${encodeURIComponent(trialId)}`;
  const top = el("section", { cls: "card" });
  const runs = el("div");
  const { trial } = await api("GET", path);
  if (!current()) return;
  fill(main, heading("h1", `Trial of the skill ${trial.skill.name}`), top, runs, trialFacts(trial));
  const put = (found) => {
    // The keyboard stays on the run it is on.
    const kept = document.activeElement && runs.contains(document.activeElement) ? document.activeElement.id : "";
    fill(top, trialTop(found));
    fill(runs, trialRuns(found));
    if (kept) document.getElementById(kept)?.focus();
  };
  put(trial);
  drawAfter((event) => event.type.startsWith("trial.") && (event.data || {}).trial_id === trialId, async () => {
    const found = await api("GET", path);
    if (current()) put(found.trial);
  });
}

function trialTop(trial) {
  const state = logic.trialState(trial);
  const message = el("div", { cls: "error" });
  const lines = el("div", { cls: "trial-lines" });
  trialLines(lines, trial.notes);
  const holder = { id: "trial:" + trial.id, title: `Trial ${trial.id}` };
  const held = holds.get(holder.id);
  const buttons = logic.trialActions(trial).map((action) =>
    button(action.label, trialDecision(trial.id, action, holder), { primary: action.verb === "start" }));
  if (!buttons.length) buttons.push(button("Try it again", () => show("trial", null, { again: trial }), { title: "Opens the form with all that this one was asked for" }));
  return [
    el("div", { cls: "card-head" },
      el("span", { cls: ["badge", "state"] }, el("span", { cls: ["dot", "dot-" + state.dot] }), state.word),
      el("span", { cls: "card-title", text: trial.title })),
    trial.counted ? trialBarsView(trial) : null,
    lines,
    held
      ? el("div", { cls: "held-note", attrs: { role: "status" } },
          el("span", { cls: "held-words", text: `${held.label}: sending in ${HOLD_MS / 1000} seconds.` }),
          button("Undo", () => undo(holder.id), { keys: "Z" }))
      : buttons.length ? el("div", { cls: "buttons" }, buttons) : null,
    message,
  ];
}

/** Each side of a trial as a bar with its count beside it, so colour is never the only sign. */
function trialBarsView(trial) {
  return el("div", { cls: "trial-bars" }, logic.trialBars(trial).map((bar) => [
    el("span", { text: bar.label }),
    el("span", { cls: "trial-bar" }, el("span", { cls: "p-" + bar.percent })),
    el("strong", { text: bar.words }),
  ]));
}

function trialDecision(trialId, action, holder) {
  return () =>
    hold(
      holder,
      action.label,
      (extra) => api("POST", `/v1/trials/${encodeURIComponent(trialId)}/${action.verb}`, {}, extra),
      ({ trial }) => {
        flash(`${logic.doneWords(action.label)}: the skill ${trial.skill.name}`, { fade: true });
        redrawDecided();
      },
    );
}

function trialRuns(trial) {
  const rows = logic.trialRows(trial);
  const left = logic.trialLeftOut(trial);
  const [WITH, WITHOUT] = ["With the skill", "Without it"];
  const side = (found, name) => el(
    "td",
    {},
    el("span", { cls: ["muted", "trial-side"], text: name }),
    el("div", { cls: "trial-runs" },
      found.runs.map((run) => button(run.mark, () => show("session", run.id), { cls: ["run-chip", "run-" + run.kind], title: run.words, id: "run-" + run.id })),
      Array.from({ length: found.ahead }, () => el("span", { cls: ["run-chip", "run-ahead"], attrs: { title: "still to come" } })),
      found.words ? el("span", { cls: ["muted", "trial-count"], text: found.words }) : null),
  );
  const task = (row, note) => el("td", { cls: "task-prompt" }, button(`${row.number}. ${row.prompt}`, () => show("session", row.id), { link: true, title: "Open the past task" }),
    note ? el("span", { cls: ["muted", "trial-note"], text: note }) : null);
  return [
    rows.length
      ? [heading("h2", "Each run"),
          el("div", { cls: "score-wrap" }, el("table", { cls: ["score", "trial-table"] },
            el("thead", {}, el("tr", {}, ["Past task", WITH, WITHOUT].map((name) => el("th", { text: name })))),
            el("tbody", {}, rows.map((row) => el("tr", {}, task(row, row.note), side(row.with, WITH), side(row.without, WITHOUT))))))]
      : null,
    left.length
      ? [heading("h2", "Looked at and not used"),
          el("div", { cls: "score-wrap" }, el("table", { cls: ["score", "trial-table"] },
            el("tbody", {}, left.map((row) => el("tr", {}, task(row, row.why))))))]
      : null,
  ];
}

/** What a trial was asked for: the same for as long as it is there. */
function trialFacts(trial) {
  const skill = trial.skill;
  return el(
    "details",
    { cls: "card-details" },
    el("summary", { text: "What is tried, where and with what" }),
    el(
      "dl",
      { cls: "fields" },
      field("skill", skill.source + (trial.installed ? " (installed: the runs without it have it switched off)" : "")),
      field("it says", skill.description),
      field("left out", (skill.left_out || []).join(", ")),
      field("opening it runs", (skill.commands || []).join(", ")),
      field("project folder", trial.folder),
      field("agent", [trial.harness, trial.model].filter(Boolean).join("/")),
      field("permission rules", (trial.allow_tools || []).join(", ")),
      field("setup command", trial.setup),
      field("trial", el("span", { cls: "data", text: trial.id })),
      field("begun", logic.exactTime(trial.created_at)),
    ),
  );
}

/** The form that begins a trial. What it takes is shown, and asked about, before any run. With
 * an earlier trial in `again`, it has all that this one was asked for, to be changed. */
async function drawTrialForm(current, again = null) {
  const [{ harnesses }, { sessions }] = await Promise.all([
    api("GET", "/v1/harnesses"),
    api("GET", "/v1/sessions" + logic.query({ newest: NEWEST })),
  ]);
  if (!current()) return;
  const text = (id, placeholder = "") => el("input", { attrs: { type: "text", id, placeholder, autocomplete: "off", spellcheck: "false" } });
  const number = (id, max, placeholder) => el("input", { attrs: { type: "number", id, min: 1, max, placeholder } });
  const label = (id, words) => el("label", { attrs: { for: id }, text: words });
  const setting = (id, title, control, hint) => el("div", {}, label(id, title), control, hint ? el("p", { cls: "hint", text: hint }) : null);

  const cwd = text("trial-cwd", "Choose a folder or paste its full path");
  const skill = el("select", { attrs: { id: "trial-skill" } });
  const folder = text("trial-folder", "/full/path/to/the/skill");
  const folderRow = el("div", {}, label("trial-folder", "The skill's folder"), folderPicker(folder), el("p", { cls: "hint", text: "The one that holds its SKILL.md." }));
  const harness = el(
    "select",
    { attrs: { id: "trial-harness" } },
    el("option", { attrs: { value: "" }, text: "The one that did them last" }),
    harnesses.filter((one) => one.installed !== false).map((one) => el("option", { attrs: { value: one.name }, text: AGENT_NAMES[one.name] || one.name })),
  );
  const model = text("trial-model");
  const tasks = number("trial-tasks", 12, "3");
  const times = number("trial-times", 20, "3");
  const minutes = number("trial-minutes", 1440, "");
  const setup = text("trial-setup", "npm ci");
  const allow = el("textarea", { attrs: { id: "trial-allow", rows: 2 } });
  const said = el("div", { cls: "hint", attrs: { id: "trial-found", "aria-live": "polite" } });
  const picks = el("fieldset", { attrs: { hidden: true } });
  const error = el("div", { cls: "error", attrs: { role: "alert" } });
  const OTHER = ""; // a skill is chosen by its name, and this one by its folder

  let found = null;
  let foundFor = null;
  const chosen = new Set();
  const drawSkills = () => {
    const before = skill.value;
    const choices = found ? logic.skillChoices(found, harness.value) : [];
    fill(skill, choices.map((choice) => el("option", { attrs: { value: choice.name }, text: choice.words })),
      el("option", { attrs: { value: OTHER }, text: choices.length ? "Another one, from its folder" : "From its folder" }));
    const listed = choices.some((choice) => choice.name === before) || (before === OTHER && folder.value);
    skill.value = listed ? before : choices.length ? choices[0].name : OTHER;
    folderRow.hidden = skill.value !== OTHER;
    model.placeholder = harness.value ? "Use the agent’s default" : "The one used then";
  };
  const drawPicks = () => {
    const rows = found ? found.tasks : [];
    picks.hidden = !rows.length;
    fill(picks, el("legend", { text: "Which past tasks" }),
      el("p", { cls: "hint", text: "Tick none to leave it to Elamness: those that took more than one try come first, since an easy task shows nothing." }),
      rows.slice(0, 30).map((task, index) => {
        const box = el("input", { attrs: { type: "checkbox", id: `trial-task-${index}`, checked: chosen.has(task.session_id) } });
        box.addEventListener("change", () => (box.checked ? chosen.add(task.session_id) : chosen.delete(task.session_id)));
        const how = task.solved ? `passed at try ${task.tries}` : "never passed";
        return el("label", { cls: "check", attrs: { for: `trial-task-${index}` } }, box, el("span", {}, logic.short(task.prompt, 110), el("span", { cls: "muted", text: ` (${how})` })));
      }));
  };
  const look = async () => {
    const path = cwd.value.trim();
    if (path === foundFor) return;
    foundFor = path;
    found = null;
    chosen.clear();
    let words = [];
    if (path) {
      fill(said, "Looking for past tasks.");
      try {
        const answer = await api("GET", "/v1/past-tasks" + logic.query({ cwd: path }));
        if (foundFor !== path) return;
        found = answer;
        words = logic.pastTaskWords(answer);
      } catch (problem) {
        if (foundFor !== path || problem instanceof Refused) return;
        words = [problem.message];
      }
    }
    if (!current()) return;
    fill(said, words.map((line) => el("div", { text: line })));
    drawSkills();
    drawPicks();
  };
  skill.addEventListener("change", () => { folderRow.hidden = skill.value !== OTHER; });
  harness.addEventListener("change", drawSkills);
  cwd.addEventListener("change", look);

  const begin = async () => {
    if (submit.disabled) return;
    clear(error);
    try {
      const body = logic.trialBody({
        cwd: cwd.value,
        skill: skill.value,
        folder: skill.value === OTHER ? folder.value : undefined,
        sessions: [...chosen],
        tasks: tasks.value,
        times: times.value,
        harness: harness.value,
        model: model.value,
        allow: allow.value,
        setup: setup.value,
        minutes: minutes.value,
      });
      submit.disabled = true;
      const { trial } = await api("POST", "/v1/trials", body);
      show("trial", trial.id);
    } catch (problem) {
      if (!(problem instanceof Refused)) fill(error, problem.message);
      submit.disabled = false;
    }
  };
  const submit = button("Get it ready", begin, { primary: true });
  const advanced = el("details", { cls: "run-options" },
    el("summary", {}, "Advanced options", el("span", { cls: "hint", text: "Which tasks, how many runs, agent and setup" })),
    el("div", { cls: "run-option-body" },
      picks,
      el("div", { cls: "pair" }, setting("trial-tasks", "How many past tasks", tasks), setting("trial-times", "Runs of each, on each side", times, "Raised where fewer could show nothing.")),
      el("div", { cls: "pair" }, setting("trial-harness", "Agent", harness), setting("trial-model", "Model", model)),
      setting("trial-setup", "Setup command", setup, "Runs first in each fresh copy, with the network, to install what the check needs. A copy holds only what git tracks and new files, no installed packages."),
      setting("trial-minutes", "Minutes a run may take", minutes, "Left blank: three times what the past one took, and 15 at least."),
      setting("trial-allow", "Extra permission rules", allow, "One rule per line. Both sides get them.")));
  drawSkills();
  fill(main, el("div", { cls: "new-run" },
    el("header", { cls: "new-run-head" }, heading("h1", "Try a skill"),
      el("p", { cls: "muted", text: "See whether a skill helps on your own work. Past tasks of yours run again, with the skill and without it, each in a fresh copy of the folder as it was then, and each task's own check says which runs pass." })),
    el("div", { cls: ["form", "run-sheet"] },
      el("div", {}, label("trial-cwd", "Project folder"), folderPicker(cwd, look), said),
      el("div", {}, label("trial-skill", "Skill"), skill),
      folderRow, advanced, error,
      el("div", { cls: "run-actions" }, el("p", { cls: "hint", text: "This part is free. What the runs take is shown before any of them starts." }), submit))));
  if (again) {
    const asked = logic.trialAsked(again);
    for (const [box, key] of [[folder, "folder"], [harness, "harness"], [model, "model"], [tasks, "tasks"], [times, "times"], [setup, "setup"], [minutes, "minutes"], [allow, "allow"]]) box.value = asked[key];
    advanced.open = true;
  }
  const last = again ? again.folder : logic.checkedFolder(sessions);
  if (last) {
    cwd.value = last;
    look();
  }
}

// ----------------------------------------------------------------- insights

function insightCard(title, lead, ...body) {
  return el("section", { cls: ["card", "insight"] }, heading("h2", title), lead ? el("p", { cls: "muted", text: lead }) : null, ...body);
}

function figure(value, label) {
  return el("div", { cls: "figure" }, el("strong", { text: value }), el("span", { cls: "muted", text: label }));
}

/** The copies of folders that diffs are read from: what they take, when they go, and the
 * buttons that delete them now. Read apart from the rest, since adding them up takes a moment. */
function copiesCard(current) {
  const body = el("div", {}, el("p", { cls: "muted", text: "Adding up what they take." }));
  const redraw = async () => {
    try {
      const found = await api("GET", "/v1/copies");
      if (current()) fill(body, copiesBody(found, redraw));
    } catch (error) {
      if (current() && !(error instanceof Refused)) fill(body, el("p", { cls: "error", text: error.message }));
    }
  };
  redraw();
  return insightCard("Copies of your folders", "To show what a run changed, Elamness copies its folder before and after it. The copies stay on this computer.", body);
}

function copiesBody(found, redraw) {
  const rows = found.folders.map((row) =>
    el(
      "li",
      {},
      el("code", { cls: "mono", text: row.folder }),
      el("span", { cls: "muted", text: logic.copiesRowWords(row) }),
      deleteCopies({ folder: row.folder }, redraw),
    ),
  );
  if (rows.length > 1) rows.push(el("li", {}, el("span", { text: "Every folder" }), deleteCopies({ all: true }, redraw)));
  return [
    el("div", { cls: "figures" }, figure(logic.diskWords(found.bytes), "in all")),
    copiesRuleRow(found.days, redraw),
    rows.length ? el("ul", { cls: ["insight-list", "copies-list"] }, rows) : el("p", { cls: "muted", text: "No copies are kept now." }),
    found.other_bytes ? el("p", { cls: "muted", text: `${logic.diskWords(found.other_bytes)} of it is of no conversation any more.` }) : null,
  ];
}

/** When copies are deleted, and the controls that change it. */
function copiesRuleRow(days, redraw) {
  const box = el("input", { attrs: { type: "number", min: "1", max: "3650", value: days ?? "", "aria-label": "Days copies are kept once nothing needs them any more" } });
  const said = el("span", { cls: "muted", attrs: { role: "status" } });
  const keep = async (value) => {
    fill(said);
    try {
      await api("POST", "/v1/copies/keep", { days: value });
      await redraw();
    } catch (error) {
      if (!(error instanceof Refused)) fill(said, error.message);
    }
  };
  const save = () => {
    const value = Number(box.value);
    if (Number.isInteger(value) && value > 0) return keep(value);
    return fill(said, "Type a whole number of days, 1 or more.");
  };
  box.addEventListener("keydown", (event) => {
    if (event.key === "Enter") return save();
  });
  const rule =
    days === null
      ? [el("strong", { text: "Kept" }), " until you delete them."]
      : [
          el("strong", { text: "Deleted" }),
          ` ${logic.plural(days, "day")} after nothing needs them any more: the conversation has ended, you decided on it, and what you accepted in a workspace was landed.`,
        ];
  return el(
    "div",
    { cls: "budget-row" },
    el("p", {}, rule),
    el("div", { cls: "buttons" }, box, button("Save days", save), days === null ? null : button("Keep for good", () => keep(null)), said),
  );
}

/** "Delete now" and, once pressed, what that would do with the button that does it. */
function deleteCopies(what, redraw) {
  const controls = el("span", { cls: "buttons" });
  const said = el("span", { cls: ["muted", "copies-said"], attrs: { role: "status" } });
  const send = async (dry) => {
    try {
      return await api("POST", "/v1/copies/delete", { ...what, dry_run: dry });
    } catch (error) {
      if (!(error instanceof Refused)) fill(said, error.message);
      return null;
    }
  };
  const rest = () => fill(controls, ask);
  const ask = button("Delete now", async () => {
    ask.disabled = true;
    fill(said, "Looking at what can go.");
    const found = await send(true);
    ask.disabled = false;
    if (!found) return;
    fill(said, logic.copiesAskWords(found));
    if (!found.deleted.length && !found.freed_bytes) return;
    const keep = button("Keep them", () => {
      fill(said);
      rest();
      ask.focus();
    });
    const go = button(`Delete ${logic.diskWords(found.freed_bytes)}`, async () => {
      go.disabled = keep.disabled = true;
      fill(said, "Deleting.");
      const done = await send(false);
      if (!done) return rest();
      flash(logic.copiesDoneWords(done), { fade: true });
      await redraw();
    });
    fill(controls, go, keep);
    keep.focus();
  });
  rest();
  return [said, controls];
}

const STOPPED = "Elamness is stopped. Start it again as you did before: in the app, or with elam daemon in a terminal.";

/** Which daemon this page shows, and the button that stops it. */
function daemonCard(current, asked) {
  const body = el("div", {}, el("p", { cls: "muted", text: "Asking it." }));
  api("GET", "/v1/health").then(
    (health) => {
      if (!current()) return;
      const fact = (words, value) => el("li", {}, el("span", { cls: "muted", text: words }), el("code", { cls: "mono", text: value }));
      // Its own workspaces are always allowed, without being named.
      const own = [`${health.home}/workspaces`, `${health.home}\\workspaces`];
      const roots = health.allowed_roots.filter((root) => !own.includes(root));
      fill(
        body,
        el("div", { cls: "figures" }, figure(`Elamness ${health.version}`, `by Siddhant Rajhans, runs on this computer since ${logic.clockTime(new Date(health.started_at))}`)),
        el("ul", { cls: "insight-list" }, fact("Keeps its records in", health.home), roots.map((root) => fact("Agents may run under", root))),
        stopDaemon(asked),
      );
    },
    (error) => {
      if (current() && !(error instanceof Refused)) fill(body, el("p", { cls: "error", text: error.message }));
    },
  );
  return insightCard("The daemon", "It runs apart from this page: closing the page stops neither it nor its agents.", body);
}

/** "Stop Elamness" and, once pressed or when it was ASKED already, what that would interrupt
 * with the button that does it. */
function stopDaemon(asked) {
  const said = el("p", { attrs: { role: "status" } });
  const controls = el("div", { cls: "buttons" });
  const rest = () => fill(controls, ask);
  const failed = (error) => {
    if (!(error instanceof Refused)) fill(said, error.message);
    rest();
  };
  const question = async () => {
    let health;
    try {
      health = await api("GET", "/v1/health");
    } catch (error) {
      return failed(error);
    }
    fill(said, logic.stopAskWords(health.at_work));
    const keep = button("Keep it running", () => {
      fill(said);
      rest();
      ask.focus();
    });
    const go = button("Stop it", async () => {
      go.disabled = keep.disabled = true;
      try {
        // What was decided a moment ago goes first.
        await Promise.all([...holds].map(([id, entry]) => release(id, entry)));
        await api("POST", "/v1/stop", { interrupt: logic.countedWords(health.at_work) !== "" });
      } catch (error) {
        return failed(error);
      }
      stopped = health.started_at;
      outSince = outSince || new Date(); // decisions are off from now on
      fill(said, "Stopped.");
      fill(controls);
      showWrong([{ text: STOPPED }]);
    });
    fill(controls, go, keep);
    keep.focus();
  };
  const ask = button("Stop Elamness", question);
  rest();
  if (asked) question();
  return el("div", { cls: "daemon-stop" }, said, controls);
}

async function drawInsights(since, current, options) {
  const found = await api("GET", "/v1/insights" + logic.query({ all: "1", since: since || null }));
  if (!current()) return;
  const waiting = logic.waitingParts(found.waiting);
  const parts = [
    el(
      "header",
      { cls: ["page-head", "page-head-row"] },
      heading("h1", "Insights"),
      el("label", { cls: "since" }, "Runs started in ", sincePicker("insights", since, "runs started in")),
    ),
  ];

  const wait = insightCard("Waiting on you", "How long finished work sat in the inbox before you decided, next to how long the agents ran.");
  if (found.waiting.decided || found.waiting.agent_runs) {
    append(
      wait,
      el("div", { cls: "figures" }, figure(waiting.waited, "waited on you"), figure(waiting.worked, "agents working"), figure(waiting.median, "typical wait"), figure(waiting.longest, "longest wait")),
      waiting.percent === null
        ? null
        : el("div", { cls: "share", attrs: { role: "img", "aria-label": `${waiting.waited} waiting on you, ${waiting.worked} agents working` } }, el("span", { cls: ["share-fill", "p-" + waiting.percent] })),
    );
    if (waiting.open) append(wait, el("p", {}, button(`${waiting.open} waiting now`, () => show("inbox"), { link: true }), waiting.oldest ? `, the oldest for ${waiting.oldest}.` : "."));
    if (found.waiting.kinds.length) append(wait, scoreTable(["Kind", "Decided", "Typical wait", "Total wait"], found.waiting.kinds.map(logic.waitKindCells)));
  } else {
    append(wait, el("p", { cls: "muted", text: "Nothing has run yet." }));
  }
  parts.push(wait);

  const rules = insightCard("Calls you keep approving", "Each refused call you approved, by the rule that allows it. Saved for its folder, the rule is allowed from the start of every run there. A rule that is only a tool's name allows every call of that tool.");
  if (found.approvals.length) {
    append(
      rules,
      el(
        "ul",
        { cls: "insight-list" },
        found.approvals.map((row) => {
          const status = el("span", { cls: "muted", attrs: { role: "status" } });
          const save = row.saved
            ? el("span", { cls: "badge", text: "Saved" })
            : button("Save rule", async () => {
                save.disabled = true;
                try {
                  await api("POST", "/v1/rules", { folder: row.folder, harness: row.harness, rule: row.rule });
                  if (current()) show("insights", since, { keepFlash: true });
                } catch (error) {
                  save.disabled = false;
                  if (!(error instanceof Refused)) fill(status, error.message || String(error));
                }
              });
          return el(
            "li",
            {},
            el("code", { cls: "mono", text: row.rule }),
            el("span", { cls: "muted", text: `${row.harness} in ${folderName(row.folder)}, approved ${logic.plural(row.approved, "time")}` }),
            save,
            status,
          );
        }),
      ),
    );
  } else {
    append(rules, el("p", { cls: "muted", text: "No approvals yet." }));
  }
  parts.push(rules);

  const checks = insightCard("Checks that fail", "Each check command by how its runs ended, the ones that fail most first.");
  const failing = found.checks.filter((row) => row.passed < row.runs);
  if (failing.length) {
    append(
      checks,
      el(
        "ul",
        { cls: "insight-list" },
        failing.map((row) =>
          el(
            "li",
            {},
            el("code", { cls: "mono", text: row.command }),
            el("span", { cls: "muted", text: `${folderName(row.folder)}: ${logic.outOf(row.passed, row.runs)} runs passed; ${logic.checkFailureWords(row)}` }),
          ),
        ),
      ),
    );
  } else {
    append(checks, el("p", { cls: "muted", text: found.checks.length ? "Every check run passed." : "No check has run yet." }));
  }
  parts.push(checks);

  const spend = insightCard("Spend", "What each agent reported at API prices, apart for workers, judges and planners. A subscription is not billed per run.");
  if (found.spend.length) {
    const total = logic.spendTotal(found.spend);
    if (total) append(spend, el("div", { cls: "figures" }, figure(total, "reported in all")));
    append(spend, scoreTable(logic.SPEND_HEADERS, found.spend.map(logic.spendCells)));
  } else {
    append(spend, el("p", { cls: "muted", text: "Nothing has run yet." }));
  }
  parts.push(spend);

  if (found.refused.length) {
    parts.push(insightCard("Refused calls", "Tool calls an agent was refused, and what you did about them.", scoreTable(["Tool", "Refused", "You approved", "You denied"], found.refused.map((row) => [row.tool, String(row.refused), String(row.approved), String(row.denied)]))));
  }
  if (found.failures.length) {
    parts.push(
      insightCard(
        "Runs that failed",
        "Failed and interrupted runs, grouped by what they said.",
        el(
          "ul",
          { cls: "insight-list" },
          found.failures.map((row) => el("li", {}, el("span", { text: row.error }), el("span", { cls: "muted" }, `${row.harness}, ${logic.plural(row.runs, "run")}, ${row.status}; newest `, sessionLink(row.last_session_id)))),
        ),
      ),
    );
  }
  parts.push(copiesCard(current), daemonCard(current, options.askToStop));
  fill(main, parts[0], el("div", { cls: "insights" }, parts.slice(1)));
}

// -------------------------------------------------------------------- start

function start() {
  token = token || loadToken();
  if (!token) {
    showNoToken("");
    return;
  }
  tabs.hidden = false;
  if (strip) {
    fill(stripUsage, usageRings(null, "Loading…"));
    strip.hidden = false;
    drawComposer();
  }
  refreshStatus().then(() => {
    if (!token) return;
    if (!streamStarted) {
      streamStarted = true;
      followEvents().finally(() => {
        streamStarted = false;
      });
    }
  });
  show("inbox");
}

for (const [name, elementId] of Object.entries(TAB_IDS)) {
  const tab = document.getElementById(elementId);
  if (tab) tab.addEventListener("click", () => show(name));
}
// Keys work while no field has the keyboard: 1 to 5 switch views (1 Today, 2 Sessions,
// 3 New run, 4 Evals, 5 Insights); on Today J and K move through the queue, O opens the item
// in hand, and each decision answers to its key; Z takes back a decision not yet sent; ? and
// ⌘K (Ctrl+K elsewhere) open the command list, ⌘K also while typing.
const KEY_VIEWS = { 1: "inbox", 2: "sessions", 3: "run", 4: "score", 5: "insights" };
const VIEW_WORDS = { inbox: "Today", sessions: "Sessions", run: "New run", score: "Evals", insights: "Insights" };
if (typeof document.addEventListener === "function") document.addEventListener("keydown", onKey);
if (paletteHost) {
  paletteHost.addEventListener("click", (event) => {
    if (event.target === paletteHost) closePalette(); // a click beside the list closes it
  });
}
const commandsButton = document.getElementById("open-commands");
if (commandsButton) {
  commandsButton.addEventListener("click", () => openPalette());
  const legend = commandsButton.querySelector ? commandsButton.querySelector("kbd") : null;
  if (legend) fill(legend, shortcut("K"));
}
if (stripNeeds) stripNeeds.addEventListener("click", () => show("inbox"));
const panelBack = document.getElementById("panel-back");
if (panelBack) panelBack.addEventListener("click", () => show("inbox"));
// The corners start open where they have the room beside the card.
if (typeof innerWidth === "number" && innerWidth >= 1440) {
  for (const id of ["corner-activity", "corner-tasks"]) document.getElementById(id)?.setAttribute("open", "");
}
setInterval(refreshStatus, 30000);
start();
