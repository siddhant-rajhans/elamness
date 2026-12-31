// A smoke test of the page script on the stand-in browser in fakepage.mjs. It is
// not a browser, but it runs every view once and checks what the page sends and shows.

import assert from "node:assert/strict";
import test from "node:test";

import { byLabel, eventStream, installPage, onComputer, pageListeners, press, reply, settle } from "./fakepage.mjs";

const TOKEN = "t0k3n-0123456789-abcdefghijklmnopqrstuvwxyz";
const { ids, stored, replaced, intervals, later } = installPage("#token=" + TOKEN);

/** Let the decisions held on the page go: what their five seconds would do. */
async function sendHeld() {
  for (const entry of later.filter((waiting) => waiting.ms === 5000)) {
    later.splice(later.indexOf(entry), 1);
    entry.fn();
  }
  await settle();
}
const stream = eventStream();

// ------------------------------------------------------------- a fake daemon

const SCRIPT = "<script>document.querySelector('button').click()</script>";
const PATCH = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-" + SCRIPT + "\n+fine\n";
let sessionsInAll = 1;
const session = {
  id: "ses_1",
  harness: "mock",
  model: "mock-1",
  requested_model: null,
  prompt: "do " + SCRIPT,
  cwd: "/work/repo",
  status: "finished",
  role: "worker",
  reason: "start",
  root_id: "ses_1",
  round: 0,
  created_at: "2026-11-21T10:00:00Z",
  finished_at: "2026-11-21T10:01:00Z",
  result: SCRIPT,
  num_turns: 2,
  denials: 1,
  changed_files: 1,
  changed_paths: ["a.txt"],
  added: 1,
  deleted: 1,
  effects: [{ what: "ssh host 'touch x'", ok: true }],
  repeating: [
    { name: "Bash", failed: true, count: 4, input: { command: SCRIPT }, first_at: "2026-11-21T10:00:10Z", latest_at: "2026-11-21T10:00:40Z" },
  ],
  saved_rules: [],
  env_granted: [],
  skipped: [],
  shared_with: [],
  drift: [],
  judge: null,
  plan_id: null,
  cost_usd: 0.01,
};
const items = [
  {
    id: "inb_p",
    kind: "permission",
    title: "mock was refused 1 tool call: Bash " + SCRIPT,
    session_id: "ses_1",
    status: "open",
    opened_at: "2026-11-21T10:01:00Z",
    detail: "",
    data: {
      denials: [{ tool_name: "Bash", input: { command: SCRIPT }, message: "no", rule: "Bash(make)" }],
      can_continue: true,
      check: { command: "make test", result: "fail", exit_code: 2, output: "boom \u202E\n" },
    },
  },
  {
    id: "inb_r",
    kind: "review",
    title: "1 changed file to review",
    session_id: "ses_1",
    status: "open",
    opened_at: "2026-11-21T10:01:00Z",
    about: { task: "Fix the total " + SCRIPT, folder: "repo", workspace: "cart" },
    data: {
      cwd: "/work/repo",
      paths: ["a.txt"],
      files: 1,
      added: 1,
      deleted: 1,
      tree: "t2",
      tree_base: "t1",
      effects: [{ what: "ssh host 'touch x'", ok: true }],
      effects_total: 1,
      skipped: ["big.bin"],
      shared_with: ["ses_9"],
      drift: ["b.txt"],
      verdicts: [{ verdict: "revise", notes: SCRIPT, round: 0, next: "review", harness: "mock" }],
      check: { command: "pytest -q", result: "fail", exit_code: 1, output: "out " + SCRIPT + " \u202E\x1b[2J\n", send_backs: 3, unsandboxed: true },
      check_paths: ["out.txt"],
      refused: [{ tool_name: "Bash", input: { command: "pytest -q" }, message: "needs approval " + SCRIPT, rule: "Bash(pytest -q)" }],
      refused_total: 1,
      can_continue: true,
    },
  },
  {
    id: "inb_l",
    kind: "plan",
    title: "plan: 1 point still contested",
    session_id: "ses_2",
    status: "open",
    opened_at: "2026-11-21T10:01:00Z",
    data: {
      plan_id: "pln_1",
      task: "task " + SCRIPT,
      text: "plan text",
      done_when: "tests pass",
      points: [{ id: 1, text: "point " + SCRIPT, state: "contested", kept: true, judge_reason: "because" }],
      verdicts: [{ verdict: "revise", round: 0, read_code: true, next: "ask" }],
      can_start: true,
    },
  },
  { id: "inb_f", kind: "failed", title: "mock session failed", session_id: "ses_3", status: "open", opened_at: "", detail: SCRIPT, data: {} },
];
const attempts = [
  { number: 1, harness: "mock", model: "m-1", state: "to review", check: { result: "pass" }, judge: null, send_backs: 0, files: 1, added: 1, deleted: 0, refused: 0, cost_usd: null, seconds: 3, item: { id: "inb_r", kind: "review" }, latest_session_id: "ses_1", workspace: "/state/workspaces/ws_a" },
  { number: 2, harness: "lazy", model: "m " + SCRIPT + " \u202E", state: "failed", check: null, judge: null, send_backs: 0, files: null, refused: 0, cost_usd: null, seconds: null, item: { id: "inb_f", kind: "failed" }, latest_session_id: "ses_3", workspace: "/state/workspaces/ws_b", error: "it could not " + SCRIPT },
];
items.push({
  id: "inb_t",
  kind: "task",
  title: "task settled: 1 of 2 attempts passed their check",
  session_id: null,
  status: "open",
  opened_at: "2026-11-21T10:02:00Z",
  detail: "",
  data: { task_id: "tsk_1", repo: "/work/repo", commit: "abc", dirty: true, check: true, judge: false, passed: 1, attempts },
});
items.push({
  id: "inb_g",
  kind: "landing",
  title: "landing onto main did not land: conflicts in 1 path",
  session_id: "ses_1",
  status: "open",
  opened_at: "2026-11-21T10:03:00Z",
  detail: "merging into main conflicts in 1 path\n  name " + SCRIPT + " \u202E\x1b[2J",
  data: { landing_id: "lnd_1", outcome: "conflict", onto: "main", paths: ["name " + SCRIPT] },
});
const landing = { id: "lnd_1", status: "conflict", onto: "main", why: "merging into main conflicts in 1 path " + SCRIPT, merged: null };
const task = { id: "tsk_1", status: "settled", settled: true, repo: "/work/repo", commit: "abcdef0123456789", dirty: false, prompt: "fix it", attempts };
const requests = [];
const planner = { ...session, id: "ses_2", role: "planner", plan_id: "pln_1", prompt: "plan it" };
// The session a decision continues as, for the test that follows one there.
let continuedAs = null;

// While true, the daemon does not answer at all, as while it restarts.
let down = false;
let healthSays = {};
// What a first run needs, and why the demo cannot start, for the test of the empty screen.
const setup = { git: { version: "2.50.0" }, harnesses: [{ name: "claude", installed: true, signed_in: true }], sandbox: { usable: true }, sessions: 0 };
let noDemo = null;
// Set while Git installs: called when it is done.
let gitInstalled = null;
// What is kept to show diffs, what deleting some of it does, and why it cannot be done now.
let copies = { days: 30, bytes: 0, other_bytes: 0, folders: [] };
let copiesFree = { deleted: [], kept: [], freed_bytes: 0, unfinished: [] };
let copiesBusy = null;
// What is at work, and, for the next time the daemon is asked to stop, what began meanwhile.
let atWork = { runs: 0, checks: 0, landings: 0 };
let beganMeanwhile = null;
let startedAt = "2027-01-02T10:00:00.000Z";

globalThis.fetch = async (url, init = {}) => {
  requests.push({ url, init });
  if (down) throw new TypeError("Failed to fetch");
  const path = url.split("?")[0];
  const method = init.method || "GET";
  if (path === "/v1/events/stream") return stream.response;
  if (path === "/v1/health") {
    return reply(200, { version: "0.0.1", started_at: startedAt, home: "/state", at_work: atWork, active_sessions: 0, open_inbox: items.length, last_seq: 50, limits: {}, allowed_roots: ["/state/workspaces", "/work", "/statements"], ...healthSays });
  }
  if (path === "/v1/stop") {
    if (beganMeanwhile && !JSON.parse(init.body).interrupt) {
      atWork = beganMeanwhile;
      beganMeanwhile = null;
      return reply(409, { error: { code: "conflict", message: "not stopped: 1 agent is at work" } });
    }
    down = true;
    return reply(200, { stopping: true, interrupted: atWork });
  }
  if (path === "/v1/inbox") return reply(200, { items });
  if (path === "/v1/limits") return reply(200, { limits: {} });
  if (path === "/v1/setup") return reply(200, setup);
  if (path === "/v1/setup/git" && method === "POST") {
    await new Promise((resolve) => { gitInstalled = resolve; });
    setup.git = { version: "2.56.1" };
    return reply(200, setup);
  }
  if (path === "/v1/setup/demo" && method === "POST") {
    if (noDemo) return reply(400, { error: { code: "bad_request", message: noDemo } });
    setup.sessions = 1;
    return reply(201, { session: { ...session, id: "ses_demo" } });
  }
  if (path.startsWith("/v1/inbox/") && method === "POST") {
    const id = path.split("/")[3];
    const body = JSON.parse(init.body);
    return reply(200, { item_id: id, decision: body.decision, continued_session_id: continuedAs });
  }
  if (path === "/v1/sessions" && method === "GET") return reply(200, { sessions: [session], total: sessionsInAll });
  if (path === "/v1/sessions" && method === "POST") return reply(201, { session: { ...session, id: "ses_new" } });
  if (path === "/v1/sessions/ses_2") return reply(200, { session: planner, inbox: [] });
  if (/^\/v1\/sessions\/[^/]+$/.test(path)) return reply(200, { session, inbox: [items[0]] });
  if (path.endsWith("/diff")) {
    const files = [
      { path: "a.txt", added: 1, deleted: 1 },
      { path: "big " + SCRIPT, added: null, deleted: null, unshown: true },
      { path: "logo.png", added: null, deleted: null },
      { path: "more.csv", added: 2, deleted: 0, unshown: true },
    ];
    return reply(200, { files, patch: PATCH, truncated: false, skipped: [], unshown: [files[1].path, "more.csv"], plain: true, shared_with: [] });
  }
  if (path.endsWith("/calls")) {
    return reply(200, {
      harness: "mock", billing: "api_key", billing_source: SCRIPT, prices_as_of: "2026-11-03", reported_covers: "run",
      calls: [{ call: 1, model: SCRIPT, input_tokens: 3, output_tokens: 1, final: true, cost_usd: 0.5 }],
      totals: { calls: 1, calls_not_final: 0, calls_unpriced: 0, tokens: { input: 3, output: 1 }, cost_estimate_usd: 0.5 },
      reported: {},
    });
  }
  if (path.startsWith("/v1/budgets")) {
    return reply(200, { budgets: [{ id: "bud_1", folder: "/work/" + SCRIPT, usd: 1, spent_usd: 0.5, unpriced: 0, set_at: "2026-12-23T19:00:00Z" }] });
  }
  if (path.endsWith("/conversation")) {
    return reply(200, { root_id: "ses_1", sessions: [session], judges: [], verdicts: [], inbox: [], landing });
  }
  if (path === "/v1/events" && url.includes("types=")) {
    // Steps of the plan, written by its other sessions, and one of another plan.
    return reply(200, {
      events: [
        { seq: 7, type: "plan.verdict", session_id: "ses_judge", data: { plan_id: "pln_1", round: 0, verdict: "revise", read_code: true, next: "revise", points: [{ id: 1, text: "judge " + SCRIPT, blocking: true }] } },
        { seq: 8, type: "plan.verdict", session_id: "ses_other", data: { plan_id: "pln_9", round: 0, verdict: "agree", next: "start" } },
      ],
      last_seq: 50,
    });
  }
  if (path === "/v1/events" && url.includes("session_id=ses_2")) {
    return reply(200, {
      events: [{ seq: 6, type: "plan.drafted", session_id: "ses_2", data: { plan_id: "pln_1", round: 0, text: "a\nb", done_when: "x" } }],
      last_seq: 50,
    });
  }
  if (path === "/v1/events") {
    return reply(200, {
      events: [
        { seq: 3, type: "session.message", session_id: "ses_1", data: { text: "said " + SCRIPT } },
        { seq: 4, type: "session.tool_call", session_id: "ses_1", data: { name: "Bash", input: { command: SCRIPT } } },
        { seq: 5, type: "session.permission_denied", session_id: "ses_1", data: { tool_name: "Bash", input: {}, rule: null, why_not: "protected" } },
      ],
      last_seq: 50,
    });
  }
  if (path.startsWith("/v1/plans/")) {
    return reply(200, {
      plan: { id: "pln_1", status: "waiting", planner: { harness: "mock" }, judge: { harness: "mock" }, worker: { harness: "mock" }, send_backs: 2, start: "ask", cwd: "/work", task: "t", text: "p", done_when: "", points: [], verdicts: [] },
      sessions: [],
      inbox: [items[2]],
    });
  }
  if (path === "/v1/rules" && method === "POST") return reply(201, { rule: { id: "rul_1" } });
  if (path === "/v1/insights") {
    return reply(200, {
      waiting: { decided: 2, seconds: 300, median_seconds: 150, longest_seconds: 200, kinds: [{ kind: "review", decided: 2, seconds: 300, median_seconds: 150 }], open: 1, oldest_open_seconds: 60, agent_seconds: 900, agent_runs: 3 },
      approvals: [
        { folder: "/work/repo", harness: "claude", rule: "Bash(make " + SCRIPT + ")", approved: 3, saved: false, last_at: null },
        { folder: "/work/repo", harness: "claude", rule: "Edit(//work/repo/**)", approved: 1, saved: true, last_at: null },
      ],
      refused: [{ tool: "Bash", refused: 4, approved: 3, denied: 1 }],
      checks: [
        { folder: "/work/repo", command: "pytest -q", runs: 4, passed: 1, results: { fail: 2, timeout: 1 } },
        { folder: "/work/repo", command: "true", runs: 2, passed: 2, results: {} },
      ],
      spend: [{ role: "judge", harness: "claude", model: "j-1", runs: 2, cost_usd: 1, cost_runs: 2, seconds: 60, timed_runs: 2 }],
      failures: [{ harness: "codex", status: "failed", error: "limit " + SCRIPT, runs: 2, last_session_id: "ses_1" }],
    });
  }
  if (path === "/v1/copies" || path.startsWith("/v1/copies/")) {
    if (copiesBusy) return reply(409, { error: { code: "conflict", message: copiesBusy } });
    if (method === "GET") return reply(200, copies);
    const body = JSON.parse(init.body);
    if (path === "/v1/copies/keep") return reply(200, { days: (copies = { ...copies, ...body }).days });
    if (!body.dry_run) copies = { ...copies, folders: copies.folders.filter((row) => row.folder !== body.folder) };
    return reply(200, { ...copiesFree, dry_run: body.dry_run });
  }
  if (path === "/v1/scorecard") {
    const agent = {
      harness: "mock",
      model: "m " + SCRIPT + " \u202E",
      conversations: 3,
      runs: 5,
      open: 1,
      closed: 2,
      accepted: 1,
      accepted_first_time: 0,
      sent_back: 2,
      checked: 0,
      check_passed_first: 0,
      check_passed_later: 0,
      check_not_passed: 0,
      refused: 1,
      cost_usd: 0.5,
      cost_runs: 4,
      seconds: 95,
      timed_runs: 4,
    };
    const judge = { harness: "claude", model: "j-1", verdicts: 4, unread: 0, shown: 3, decided: 2, agreed: 1, sessions: 4, cost_usd: null, cost_runs: 0 };
    return reply(200, {
      folder: null,
      since: null,
      folders: [{ folder: "/work/repo", agents: [agent], judges: [judge], planning: { sessions: 2, cost_usd: 0.25, cost_runs: 2 } }],
    });
  }
  if (path === "/v1/tasks/tsk_1") return reply(200, { task, inbox: [items[4]] });
  if (path === "/v1/tasks/tsk_1/accept" && method === "POST") {
    return reply(200, { task: { ...task, status: "closed", outcome: "accepted", chosen: JSON.parse(init.body).attempt } });
  }
  if (path === "/v1/harnesses") return reply(200, { harnesses: [{ name: "mock", installed: true }, { name: "claude", installed: true }] });
  if (path === "/v1/workspaces") return reply(200, { workspaces: [{ id: "ws_1", name: "one", branch: "elam/one" }] });
  return reply(404, { error: { code: "not_found", message: "no route " + path } });
};

const main = ids.main;

// ------------------------------------------------------------------ the tests

test("the page loads, takes the token from the fragment and shows the inbox", async () => {
  await import("./app.js");
  await settle();
  stream.send(": connected\n\n");
  assert.equal(location.hash, "");
  assert.deepEqual(replaced, ["/"]);
  assert.equal(stored.get("elamness-token"), TOKEN);
  assert.equal(ids.tabs.hidden, false);
  assert.equal(ids.status.textContent, "", "nothing is wrong, so nothing is said");
  assert.equal(main.querySelectorAll("article").length, items.length);
  // Agent text is on the page as text, exactly as it was written.
  assert.ok(main.textContent.includes(SCRIPT));
  assert.equal(main.querySelectorAll("script").length, 0);
});

test("every request sends the token as a header and never in its URL", () => {
  assert.ok(requests.length > 3);
  for (const { url, init } of requests) {
    assert.equal(init.headers.Authorization, "Bearer " + TOKEN, url);
    assert.ok(!url.includes(TOKEN), url);
    assert.ok(url.startsWith("/v1/"), url);
  }
  assert.ok(requests.some(({ url }) => url === "/v1/events/stream?after=50"));
});

test("each inbox item gets its buttons", () => {
  const [permission, review, plan, failed, taskCard, landingCard] = main.querySelectorAll("article");
  const labels = (card) => card.querySelectorAll(".buttons")[0].querySelectorAll("button").map((b) => b.textContent);
  assert.deepEqual(labels(permission), ["Approve", "Approve for this folder", "Deny", "Dismiss"]);
  assert.deepEqual(labels(review), ["View diff", "Accept", "Send back", "Send back with the judge's notes"]);
  assert.deepEqual(labels(plan), ["Start the worker", "Send back", "Deny"]);
  assert.deepEqual(labels(failed), ["Deny", "Dismiss"]);
  assert.deepEqual(labels(taskCard), ["Accept attempt 1", "Choose none"]);
  // A landing that did not land: its detail is text, its paths' hidden characters named, and
  // it can only be dismissed.
  assert.deepEqual(labels(landingCard), ["Dismiss"]);
  assert.ok(landingCard.textContent.includes("name " + SCRIPT + " <U+202E>^[[2J"));
  assert.ok(!landingCard.textContent.includes("\x1b") && landingCard.querySelectorAll("script").length === 0);
  assert.match(permission.textContent, /approving allows: Bash\(make\)/);
  assert.match(review.textContent, /left out, too large: big\.bin/);
  assert.match(review.textContent, /ran in this folder during the run/);
  assert.match(review.textContent, /b\.txt/);
  assert.match(review.textContent, /ok  ssh host/);
  // The check's output is what the agent's code printed: shown as text, hidden characters named.
  assert.match(review.textContent, /failed \(exit 1\) \(no sandbox\)/);
  assert.match(review.textContent, /sent back 3 times by the check/);
  assert.match(review.textContent, /changed by the check: out\.txt/);
  assert.ok(review.textContent.includes("out " + SCRIPT + " <U+202E>^[[2J"));
  assert.ok(!review.textContent.includes("\u202E") && !review.textContent.includes("\x1b"));
  assert.match(review.textContent, /Refused calls, not approved: 1/);
  assert.ok(review.textContent.includes("Bash: needs approval " + SCRIPT + " (approving allows: Bash(pytest -q))"));
  // A refused run whose check failed: the permission card shows the check too, as text.
  assert.match(permission.textContent, /failed \(exit 2\)/);
  assert.ok(permission.textContent.includes("boom <U+202E>") && !permission.textContent.includes("\u202E"));
  assert.match(plan.textContent, /contested, kept by the judge/);
});

test("approving for the folder posts always, and send back needs a note", async () => {
  let [permission, review] = main.querySelectorAll("article");
  const posts = () => requests.filter(({ init }) => init.method === "POST").length;
  const postsBefore = posts();
  await byLabel(permission, "Approve for this folder")[0].fire("click");
  await settle();
  assert.equal(posts(), postsBefore, "a decision waits before it is sent");
  await sendHeld();
  const posted = requests.filter(({ init }) => init.method === "POST");
  assert.equal(posted.at(-1).url, "/v1/inbox/inb_p/resolve");
  assert.deepEqual(JSON.parse(posted.at(-1).init.body), { decision: "approve", note: null, always: true });

  [permission, review] = main.querySelectorAll("article");
  const before = requests.length;
  await byLabel(review, "Send back")[0].fire("click");
  assert.equal(requests.length, before, "no note, no request");
  review.querySelector("textarea").value = "change it";
  await byLabel(review, "Send back")[0].fire("click");
  await sendHeld();
  const last = requests.filter(({ init }) => init.method === "POST").at(-1);
  assert.equal(last.url, "/v1/inbox/inb_r/resolve");
  assert.deepEqual(JSON.parse(last.init.body), { decision: "send_back", note: "change it", always: false });
});

test("the review's diff tells added and removed lines apart", async () => {
  const review = main.querySelectorAll("article")[1];
  await byLabel(review, "View diff")[0].fire("click");
  await settle();
  const lines = review.querySelectorAll(".line");
  const kinds = lines.map((line) => [...line.classes].filter((name) => name !== "line")[0]);
  assert.deepEqual(kinds, ["header", "header", "header", "hunk", "removed", "added"]);
  assert.equal(lines[4].textContent, "-" + SCRIPT);
  // A changed file whose lines the diff does not hold is named, and not called binary.
  const listed = [...review.querySelectorAll(".files")].at(-1).querySelectorAll("li").map((row) => row.textContent);
  assert.deepEqual(listed, ["+1 -1  a.txt", "not shown  big " + SCRIPT, "binary  logo.png", "+2 -0  more.csv  (not all of it)"]);
  assert.ok(review.textContent.includes("changed, but not in the diff: big " + SCRIPT + ", more.csv (too large"));
  assert.ok(review.textContent.includes("this folder is not in git, so Elamness compares it with a copy of its own"));
  // Closing it takes it off the page, so the inbox can be redrawn again.
  await byLabel(review, "View diff")[0].fire("click");
  assert.equal(review.querySelectorAll(".diff").length, 0);
  assert.equal(main.querySelectorAll(".diff").length, 0);
});

test("the sessions list and one session's view, with events as they arrive", async () => {
  await ids["tab-sessions"].fire("click");
  await settle();
  const rows = main.querySelectorAll(".row");
  assert.equal(rows.length, 1);
  await rows[0].fire("click");
  await settle();
  const events = main.querySelectorAll(".event");
  assert.deepEqual(
    events.map((line) => [...line.classes].filter((name) => name !== "event")[0]),
    ["event-message", "event-tool", "event-refused"],
  );
  assert.ok(main.textContent.includes("said " + SCRIPT));
  // A call it repeated exactly is named, with its input as text, and nothing was stopped.
  const notice = main.querySelectorAll(".notice-repeat");
  assert.equal(notice.length, 1);
  assert.match(notice[0].textContent, /Repeating: Bash failed 4 times the same way/);
  assert.match(notice[0].textContent, /stops nothing/);
  assert.equal(notice[0].querySelectorAll("script").length, 0);
  // An event that lands now is added as it arrives, as text.
  stream.send(
    "id: 60\nevent: session.message\ndata: " +
      JSON.stringify({ seq: 60, type: "session.message", session_id: "ses_1", data: { text: "live " + SCRIPT } }) +
      "\n\n",
  );
  // One for another session is not.
  stream.send(
    "data: " + JSON.stringify({ seq: 61, type: "session.message", session_id: "ses_9", data: { text: "elsewhere" } }) + "\n\n",
  );
  await settle();
  const live = main.querySelectorAll(".event");
  assert.equal(live.length, 4);
  assert.equal(live[3].textContent, "live " + SCRIPT);
  assert.ok(!main.textContent.includes("elsewhere"));
  assert.equal(main.querySelectorAll("script").length, 0);
  assert.match(main.textContent, /Conversation/);
  // The conversation's latest landing, in one line of text.
  assert.ok(main.textContent.includes("Latest landing lnd_1: conflict, onto main: merging into main"));
  assert.ok(main.textContent.includes(SCRIPT) && main.querySelectorAll("script").length === 0);
  assert.ok(!main.textContent.includes("The diff can be read once this run ends."), "said only while it is off");
  await byLabel(main, "View diff")[0].fire("click");
  await settle();
  assert.equal(main.querySelectorAll(".added").length, 1);
  assert.equal(main.querySelectorAll(".removed").length, 1);
});

test("the sessions list asks for the newest, and for older ones on request", async () => {
  await ids["tab-sessions"].fire("click");
  await settle();
  assert.doesNotMatch(main.textContent, /Show older sessions/, "nothing is left out");
  sessionsInAll = 900;
  try {
    await ids["tab-sessions"].fire("click");
    await settle();
    assert.match(main.textContent, /The newest 1 of 900\./);
    await byLabel(main, "Show older sessions")[0].fire("click");
    await settle();
    assert.ok(requests.some(({ url }) => url === "/v1/sessions?newest=200"));
    assert.ok(requests.some(({ url }) => url === "/v1/sessions?newest=1000"));
    assert.ok(!requests.some(({ url, init }) => url === "/v1/sessions" && init.method === "GET"));
  } finally {
    sessionsInAll = 1;
  }
});

test("the run form says how each agent's work in the folder ended, and chooses nothing", async () => {
  await ids["tab-run"].fire("click");
  await settle();
  const field = (id) => main.all().find((node) => node.getAttribute("id") === id);
  const before = field("run-harness").value;
  field("run-cwd").value = "/work/repo";
  await field("run-cwd").fire("change");
  await settle();
  const said = field("run-evidence").textContent;
  assert.match(said, /^In this folder: Demo agent \(offline\) \(m .* <U\+202E>\) 1 of 2 accepted\.$/);
  assert.ok(!said.includes("Most accepted"), "one accepted conversation is not enough to mark");
  assert.ok(!/\d%/.test(said), "counts, never percents");
  assert.equal(field("run-harness").value, before, "the agent stays as it was");
  assert.equal(field("run-harness").getAttribute("aria-describedby"), "run-evidence");
  assert.ok(requests.some(({ url }) => url === "/v1/scorecard?cwd=%2Fwork%2Frepo"));
});

test("a new run posts what elam run posts", async () => {
  await ids["tab-run"].fire("click");
  await settle();
  const field = (id) => main.all().find((node) => node.getAttribute("id") === id);
  field("run-harness").value = "mock";
  field("run-cwd").value = "/work/repo";
  field("run-prompt").value = "hello";
  field("run-allow").value = "Bash(npm test)";
  field("run-ssh").checked = true;
  await byLabel(main, "Start run")[0].fire("click");
  await settle();
  const posted = requests.filter(({ url, init }) => url === "/v1/sessions" && init.method === "POST");
  assert.equal(posted.length, 1);
  assert.deepEqual(JSON.parse(posted[0].init.body), {
    harness: "mock",
    prompt: "hello",
    model: null,
    allow_tools: ["Bash(npm test)"],
    env: ["SSH_AUTH_SOCK"],
    default_rules: true,
    judge: null,
    cwd: "/work/repo",
  });
  assert.match(main.textContent, /Session ses_1/);
});

test("the plan view shows the plan and its item", async () => {
  const card = await (async () => {
    await ids["tab-inbox"].fire("click");
    await settle();
    return main.querySelectorAll("article")[2];
  })();
  await byLabel(card, "pln_1")[0].fire("click");
  await settle();
  assert.match(main.textContent, /Plan pln_1/);
  assert.match(main.textContent, /when you approve/);
});

test("a planner's view merges its plan's steps from other sessions in log order", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const card = main.querySelectorAll("article")[2];
  await byLabel(card, "ses_2")[0].fire("click");
  await settle();
  const events = main.querySelectorAll(".event");
  assert.deepEqual(
    events.map((line) => line.textContent.split("\n")[0].split("  ")[0]),
    ["plan round 1 drafted: 2 lines", "plan verdict"],
  );
  assert.ok(main.textContent.includes("judge " + SCRIPT));
  assert.ok(requests.some(({ url }) => url.includes("types=plan.requested%2Cplan.drafted")));
});

test("every string the page builds has its hidden characters shown", async () => {
  const { append, el, text } = await import("./dom.js");
  const hidden = "a\u202Eb\u{E0041}c\x1b[2J\x07";
  const shown = "a<U+202E>b<U+E0041>c^[[2J^G";
  assert.equal(el("span", { text: hidden }).textContent, shown);
  assert.equal(append(el("div"), hidden, 7).textContent, shown + "7");
  assert.equal(text(hidden).textContent, shown);
  const button = el("button", { attrs: { title: hidden, "aria-label": hidden, value: hidden } });
  assert.equal(button.getAttribute("title"), shown);
  assert.equal(button.getAttribute("aria-label"), shown);
  assert.equal(button.value, hidden, "a value is sent back as it is, so it is left alone");
});

test("the scorecard tab shows each folder's agents and judges as text", async () => {
  await ids["tab-score"].fire("click");
  await settle();
  assert.equal(ids["tab-score"].getAttribute("aria-current"), "page");
  assert.ok(requests.some(({ url }) => url === "/v1/scorecard?all=1"));
  const [, agents, judges] = main.querySelectorAll("table");
  const cells = (table) => table.querySelectorAll("tr").map((row) => row.childNodes.map((cell) => cell.textContent));
  assert.deepEqual(cells(agents)[1], [
    "mock/m " + SCRIPT + " <U+202E>",
    "3",
    "5",
    "1",
    "0",
    "1 of 2",
    "0 of 1",
    "2",
    "-",
    "-",
    "-",
    "1",
    "$0.5000 (4 of 5 runs)",
    "1m 35s",
  ]);
  assert.deepEqual(cells(judges)[1], ["claude/j-1", "4", "3", "1 of 2", "-"]);
  assert.match(main.textContent, /Planners and plan judges: \$0\.2500 over 2 sessions/);
  assert.match(main.textContent, /Agreement counts only the verdicts put before you/);
  assert.ok(!main.textContent.includes("\u202E"));
  assert.equal(main.querySelectorAll("script").length, 0);
  // Choosing a time asks again with it.
  const picker = main.querySelector("select");
  picker.value = "30";
  await picker.fire("change");
  await settle();
  assert.ok(requests.some(({ url }) => url === "/v1/scorecard?all=1&since=30"));
  assert.equal(main.querySelector("select").value, "30");
});

test("the insights tab shows waits, rules, checks and spend, and saves a rule you keep approving", async () => {
  await ids["tab-insights"].fire("click");
  await settle();
  assert.equal(ids["tab-insights"].getAttribute("aria-current"), "page");
  assert.ok(requests.some(({ url }) => url === "/v1/insights?all=1"));
  const words = main.textContent;
  assert.match(words, /5m 00s/);
  assert.ok(!/\d%/.test(words), "Insights says counts and lengths, never a percent");
  const share = main.querySelector(".share");
  assert.match(share.getAttribute("aria-label"), /waiting on you, .* agents working/);
  assert.match(words, /claude in repo, approved 3 times/);
  assert.match(words, /claude in repo, approved 1 time(?!s)/);
  assert.match(words, /repo: 1 of 4 runs passed; 2 failed, 1 timed out/);
  assert.ok(!words.includes("2 of 2 runs passed"), "a check that never failed is not listed");
  assert.match(words, /claude\/j-1 \(judge\)/);
  assert.ok(words.includes("limit " + SCRIPT), "agent text is shown as text");
  assert.equal(main.querySelectorAll("script").length, 0);
  const save = byLabel(main, "Save rule");
  assert.equal(save.length, 1, "a rule already saved has no button");
  await save[0].fire("click");
  await settle();
  const last = requests.filter(({ init }) => init.method === "POST").at(-1);
  assert.equal(last.url, "/v1/rules");
  assert.deepEqual(JSON.parse(last.init.body), { folder: "/work/repo", harness: "claude", rule: "Bash(make " + SCRIPT + ")" });
});

test("the insights tab says what the copies of folders take, and deletes them only once asked twice", async () => {
  const row = { plain: false, needed: [], next_deletion: null, bytes: 96e6, conversations: 3 };
  copies = {
    days: 30,
    bytes: 1.34e9,
    other_bytes: 0,
    folders: [
      { ...row, folder: "/work/" + SCRIPT, bytes: 1.2e9, needed: [{ why: "waiting for you" }], next_deletion: "2027-02-01T12:00:00Z" },
      { ...row, folder: "/work/repo" },
    ],
  };
  const posts = () => requests.filter(({ init }) => init.method === "POST").map(({ url, init }) => [url, JSON.parse(init.body)]);
  const card = () => main.querySelectorAll("section").find((one) => one.querySelector("h2").textContent === "Copies of your folders");
  await ids["tab-insights"].fire("click");
  await settle();
  assert.match(card().textContent, /1\.3 GB.*in all/);
  assert.match(card().textContent, /Deleted 30 days after nothing needs them any more: the conversation has ended/);
  const rows = card().querySelectorAll("li");
  assert.equal(rows.length, 3, "two folders, then all of them");
  assert.ok(rows[0].textContent.includes("/work/" + SCRIPT) && card().querySelectorAll("script").length === 0);
  assert.match(rows[0].textContent, /1\.2 GB, 3 conversations; still needed: 1 waiting for you; the next go on Feb 1, 2027/);

  // Asking only says what would go. The keyboard is then on the button that keeps them.
  copiesFree = { deleted: [{}], kept: [{ why: "waiting for you" }], freed_bytes: 96e6, unfinished: [] };
  const before = posts().length;
  await byLabel(rows[1], "Delete now")[0].fire("click");
  await settle();
  assert.deepEqual(posts().slice(before), [["/v1/copies/delete", { folder: "/work/repo", dry_run: true }]]);
  assert.match(rows[1].textContent, /Deletes the copies of 1 conversation and frees 96 MB\. .* Kept: 1 waiting for you\./);
  const [keep] = byLabel(rows[1], "Keep them");
  assert.equal(document.activeElement, keep);
  await keep.fire("click");
  assert.equal(posts().length, before + 1, "keeping them asks for nothing");
  assert.equal(document.activeElement, byLabel(rows[1], "Delete now")[0]);
  assert.ok(!rows[1].textContent.includes("Deletes the copies"));

  await byLabel(rows[1], "Delete now")[0].fire("click");
  await settle();
  // A run began meanwhile: the answer is shown there, and the button is back.
  copiesBusy = "a run is reading or writing its copies now; try again in a moment";
  await byLabel(rows[1], "Delete 96 MB")[0].fire("click");
  await settle();
  assert.ok(rows[1].textContent.includes(copiesBusy));
  copiesBusy = null;
  await byLabel(rows[1], "Delete now")[0].fire("click");
  await settle();
  await byLabel(rows[1], "Delete 96 MB")[0].fire("click");
  await settle();
  assert.deepEqual(posts().at(-1), ["/v1/copies/delete", { folder: "/work/repo", dry_run: false }]);
  assert.match(ids.flash.textContent, /Deleted the copies of 1 conversation, which freed 96 MB\./);
  assert.equal(card().querySelectorAll("li").length, 1, "one folder is left, so there is no line for all");

  copiesFree = { deleted: [], kept: [{ why: "waiting for you" }], freed_bytes: 0, unfinished: [] };
  await byLabel(card(), "Delete now")[0].fire("click");
  await settle();
  assert.match(card().textContent, /Nothing to delete\. Kept: 1 waiting for you\./);
  assert.equal(byLabel(card(), "Keep them").length, 0);
});

test("the insights tab changes how long copies are kept", async () => {
  const posts = () => requests.filter(({ url }) => url === "/v1/copies/keep").map(({ init }) => JSON.parse(init.body));
  copies = { days: 30, bytes: 0, other_bytes: 0, folders: [] };
  await ids["tab-insights"].fire("click");
  await settle();
  const card = () => main.querySelectorAll("section").find((one) => one.querySelector("h2").textContent === "Copies of your folders");
  assert.match(card().textContent, /No copies are kept now\./);
  const box = () => card().querySelector("input");
  for (const wrong of ["", "0", "-2", "1.5", "soon"]) {
    box().value = wrong;
    await byLabel(card(), "Save days")[0].fire("click");
    assert.match(card().textContent, /Type a whole number of days, 1 or more\./);
  }
  assert.deepEqual(posts(), []);
  box().value = "1";
  await box().fire("keydown", { key: "Enter" });
  await settle();
  assert.match(card().textContent, /Deleted 1 day after nothing needs them any more/);
  await byLabel(card(), "Keep for good")[0].fire("click");
  await settle();
  assert.match(card().textContent, /Kept until you delete them\./);
  assert.equal(byLabel(card(), "Keep for good").length, 0);
  assert.deepEqual(posts(), [{ days: 1 }, { days: null }]);

  // What it takes could not be read: the card says so, and the rest of the page is there.
  copiesBusy = "the disk did not answer";
  await ids["tab-insights"].fire("click");
  await settle();
  assert.ok(card().textContent.includes("the disk did not answer"));
  assert.match(main.textContent, /claude in repo, approved 3 times/);
  copiesBusy = null;
});

const daemonCard = () => main.querySelectorAll("section").find((one) => one.querySelector("h2").textContent === "The daemon");
const STOPPED = "Elamness is stopped. Start it again as you did before: in the app, or with elam daemon in a terminal.";

test("the insights tab says which daemon runs, and stops it only once asked twice", async () => {
  const stops = () => requests.filter(({ url }) => url === "/v1/stop").map(({ init }) => JSON.parse(init.body));
  const click = async (label) => {
    await byLabel(daemonCard(), label)[0].fire("click");
    await settle();
  };
  await ids["tab-insights"].fire("click");
  await settle();
  assert.match(daemonCard().textContent, /Elamness 0\.0\.1by Siddhant Rajhans, runs on this computer since Jan 2, /);
  assert.deepEqual(daemonCard().querySelectorAll("code").map((code) => code.textContent), ["/state", "/work", "/statements"]);

  atWork = { runs: 2, checks: 0, landings: 1 };
  await click("Stop Elamness");
  assert.match(daemonCard().textContent, /This interrupts 2 agents and 1 landing\. What was done so far is kept/);
  // The keyboard is then on the button that changes nothing.
  assert.equal(document.activeElement, byLabel(daemonCard(), "Keep it running")[0]);
  await click("Keep it running");
  assert.equal(document.activeElement, byLabel(daemonCard(), "Stop Elamness")[0]);
  assert.ok(!daemonCard().textContent.includes("This interrupts"));
  assert.deepEqual(stops(), []);

  // Nothing was at work when it was asked, and something began before the answer.
  atWork = { runs: 0, checks: 0, landings: 0 };
  beganMeanwhile = { runs: 1, checks: 0, landings: 0 };
  await click("Stop Elamness");
  assert.match(daemonCard().textContent, /Nothing is at work, and what waits for you stays\./);
  await click("Stop it");
  assert.deepEqual(stops(), [{ interrupt: false }]);
  assert.match(daemonCard().textContent, /not stopped: 1 agent is at work/);
  await click("Stop Elamness");
  assert.match(daemonCard().textContent, /This interrupts 1 agent\./);
  try {
    await click("Stop it");
    assert.deepEqual(stops().slice(1), [{ interrupt: true }]);
    assert.match(daemonCard().textContent, /Stopped\.$/);
    assert.equal(ids.status.textContent, STOPPED);
    // What the same daemon still answers while it ends does not count, and it can no longer decide.
    down = false;
    await intervals[0]();
    assert.equal(ids.status.textContent, STOPPED);
    assert.ok(!ids.flash.textContent.includes("answers again"));
    await ids["tab-inbox"].fire("click");
    await settle();
    await press("a");
    assert.match(ids.flash.textContent, /^Nothing was decided: Elamness is stopped\. What you typed stays here/);
    await ids["tab-insights"].fire("click");
    await settle();
    down = true;
    await intervals[0]();
    assert.equal(ids.status.textContent, STOPPED, "it says so for as long as nothing answers");
  } finally {
    down = false;
    atWork = { runs: 0, checks: 0, landings: 0 };
    startedAt = "2027-01-02T10:01:00.000Z";
  }
  await intervals[0]();
  await settle();
  assert.equal(ids.status.textContent, "");
  assert.equal(ids.flash.textContent, "The daemon answers again; decisions are on.");
  assert.equal(byLabel(daemonCard(), "Stop Elamness").length, 1, "it can be stopped again");
});

test("the command list leads to the question whether to stop, and what was decided goes first", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  for (const _ of items) await press("k");
  const before = requests.length;
  await press("a");
  await press("k", { metaKey: true });
  const input = ids.palette.querySelector("input");
  input.value = "stop";
  await input.fire("input");
  assert.deepEqual(ids.palette.querySelectorAll("li").map((option) => option.textContent), ["Stop Elamness"]);
  await press("Enter", { target: input });
  await settle();
  assert.equal(document.activeElement, byLabel(daemonCard(), "Keep it running")[0]);
  try {
    await byLabel(daemonCard(), "Stop it")[0].fire("click");
    await settle();
    const sent = requests.slice(before).filter(({ init }) => init.method === "POST").map(({ url }) => url);
    assert.deepEqual(sent, [`/v1/inbox/${items[0].id}/resolve`, "/v1/stop"]);
  } finally {
    down = false;
    startedAt = "2027-01-02T10:02:00.000Z";
  }
  assert.match(daemonCard().textContent, /Stopped\.$/);
  await intervals[0]();
  await settle();
  // The same card offers it again, and waits to be asked.
  assert.equal(byLabel(daemonCard(), "Stop Elamness").length, 1);
});

test("a task item compares its attempts as text, and accepting one posts to its task", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const card = main.querySelectorAll("article")[4];
  const [table] = card.querySelectorAll("table");
  const cells = table.querySelectorAll("tr").map((row) => row.childNodes.map((cell) => cell.textContent));
  assert.deepEqual(cells[0], ["#", "Agent", "State", "Check", "Judge", "Send-backs", "Files", "Refused", "Cost", "Time", "Item"]);
  assert.deepEqual(cells[1], ["1", "mock/m-1", "to review", "pass", "-", "0", "1 +1 -0", "0", "-", "3s", "review inb_r"]);
  assert.equal(cells[2][1], "lazy/m " + SCRIPT + " <U+202E>");
  assert.ok(card.textContent.includes("attempt 2: it could not " + SCRIPT));
  assert.match(card.textContent, /has uncommitted changes; no attempt has them/);
  assert.ok(!card.textContent.includes("\u202E"));
  assert.equal(main.querySelectorAll("script").length, 0);

  await byLabel(card, "Accept attempt 1")[0].fire("click");
  await sendHeld();
  const last = requests.filter(({ init }) => init.method === "POST").at(-1);
  assert.equal(last.url, "/v1/tasks/tsk_1/accept");
  assert.deepEqual(JSON.parse(last.init.body), { attempt: 1 });
  assert.match(ids.flash.textContent, /tsk_1: attempt 1 accepted; every workspace stays as it is/);
  // Sent after the person moved on, it does not take them away: the flash links the task.
  assert.doesNotMatch(main.textContent, /Task tsk_1/);
  await byLabel(ids.flash, "Open tsk_1")[0].fire("click");
  await settle();
  assert.match(main.textContent, /Task tsk_1/);
});

test("a run its provider stopped leads with what to do, folds what it said, and the strip says so", async () => {
  const long = "unexpected status 401 Unauthorized: Missing bearer " + SCRIPT + " " + "x".repeat(100);
  const todo = "Sign in again (run `codex login`), then retry.";
  items.push({
    id: "inb_h",
    kind: "failed",
    title: "codex stopped: signed out",
    session_id: "ses_1",
    status: "open",
    opened_at: "2026-11-21T10:05:00Z",
    detail: todo + "\n" + long,
    data: {
      failure: { class: "signed_out", code: "http_connection_failed", status: 401, resets_at: null },
      harness: "codex",
      retry: true,
      retry_at: null,
      retry_when_back: true,
      todo,
      said: long,
    },
  });
  try {
    stream.send(
      "id: 62\nevent: inbox.opened\ndata: " +
        JSON.stringify({ seq: 62, type: "inbox.opened", data: { item_id: "inb_h" } }) +
        "\n\n",
    );
    await ids["tab-inbox"].fire("click");
    await settle();
    const card = main.querySelectorAll("article").at(-1);
    assert.equal(card.querySelector(".badge").textContent, "Stopped");
    assert.equal(card.querySelector(".lead").textContent, todo);
    assert.equal(card.querySelector(".fact").textContent, "Retries by itself once a run on codex works again.");
    const said = card.querySelectorAll("details").at(-1);
    assert.equal(said.querySelector("summary").textContent, "What codex said");
    assert.ok(said.textContent.includes(SCRIPT), "the provider's words are text");
    assert.equal(card.querySelectorAll("script").length, 0);
    const labels = card.querySelector(".buttons").querySelectorAll("button").map((b) => b.textContent);
    assert.deepEqual(labels, ["Retry now", "Dismiss"]);
    // The strip names the sign-in beside Codex's usage, where it would say no reading yet.
    const usage = ids["strip-usage"].textContent;
    assert.match(usage, /CodexSigned out/);
    assert.match(usage, /ClaudeNo reading yet/);
  } finally {
    items.pop();
  }
});

test("a stopped run's next try counts down in place, also while the page is kept as it is", async () => {
  const realNow = Date.now;
  items.push({
    id: "inb_c",
    kind: "failed",
    title: "claude stopped: provider unavailable",
    session_id: "ses_1",
    status: "open",
    opened_at: "2026-11-21T10:06:00Z",
    detail: "",
    data: {
      failure: { class: "unavailable", code: null, status: 529, resets_at: null },
      harness: "claude",
      retry: true,
      retry_at: new Date(realNow() + 5 * 60 * 1000 + 30 * 1000).toISOString(),
      retry_when_back: true,
      todo: "Nothing to do: the provider did not answer.",
      said: "overloaded",
    },
  });
  const fact = () => main.querySelectorAll("article").at(-1).querySelector(".fact").textContent;
  try {
    await ids["tab-inbox"].fire("click");
    await settle();
    const card = main.querySelectorAll("article").at(-1);
    assert.equal(fact(), "Next try in 5m, or once a run on claude works again.");
    assert.equal(intervals.length, 1);
    // The 30-second refresh counts down on the card as it is.
    Date.now = () => realNow() + 3 * 60 * 1000;
    await intervals[0]();
    assert.equal(main.querySelectorAll("article").at(-1), card);
    assert.equal(fact(), "Next try in 2m, or once a run on claude works again.");
    // An open diff keeps the page through an event's quiet refresh, and the count goes on.
    await byLabel(main.querySelectorAll("article")[1], "View diff")[0].fire("click");
    await settle();
    assert.ok(main.querySelector(".diff"));
    stream.send(
      "id: 63\nevent: inbox.opened\ndata: " +
        JSON.stringify({ seq: 63, type: "inbox.opened", data: { item_id: "inb_c" } }) +
        "\n\n",
    );
    await settle();
    assert.equal(main.querySelectorAll("article").at(-1), card);
    Date.now = () => realNow() + 10 * 60 * 1000;
    await intervals[0]();
    assert.equal(fact(), "Next try now.");
  } finally {
    Date.now = realNow;
    items.pop();
  }
});

test("Today keeps one item in hand: J and K move it, a key decides, and Z takes it back before it goes", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const cards = () => main.querySelectorAll("article");
  const rows = () => main.querySelectorAll(".queue-row");
  const posts = () => requests.filter(({ init }) => init.method === "POST");
  const at = () => main.querySelector(".pager-at").textContent;
  // K stops at the top of the stack, so this brings the first item to hand.
  for (const _ of items) await press("k");
  // On the stack only the item in hand is shown in full, the others are slivers behind
  // it, and the pager says where it is.
  assert.equal(rows().length, 0);
  assert.deepEqual(cards().map((card) => card.hidden), items.map((_, index) => index !== 0));
  assert.equal(at(), `1 / ${items.length}`);
  assert.ok(main.querySelector(".hand").classList.contains("behind-2"));
  const keys = cards()[0].querySelector(".buttons").querySelectorAll("button").map((b) => b.getAttribute("aria-keyshortcuts"));
  assert.deepEqual(keys, ["A", "Shift+A", "D", "X"]);
  // J brings the next card up from below and gives it the keyboard; K takes it back.
  await press("j");
  assert.deepEqual([cards()[0].hidden, cards()[1].hidden], [true, false]);
  assert.equal(document.activeElement, cards()[1]);
  assert.ok(cards()[1].classList.contains("enter-next"));
  assert.equal(at(), `2 / ${items.length}`);
  await press("k");
  assert.equal(cards()[0].hidden, false);
  assert.ok(cards()[0].classList.contains("enter-back"));
  // A holds the approval for five seconds and brings the next item forward off the stack.
  const before = posts().length;
  await press("a");
  assert.equal(posts().length, before, "nothing is sent at once");
  assert.match(ids.flash.textContent, /Approve: sending in 5 seconds/);
  assert.deepEqual([cards()[0].hidden, cards()[1].hidden], [true, false]);
  assert.ok(cards()[1].classList.contains("enter-forward"));
  assert.ok(cards()[0].querySelector(".held-note"));
  assert.equal(cards()[0].querySelectorAll(".buttons").length, 0);
  assert.equal(main.querySelector(".sending").textContent, "1 sending");
  // Z takes it back: nothing goes, and the item is in hand again with its buttons.
  await press("z");
  await sendHeld();
  assert.equal(posts().length, before);
  assert.match(ids.flash.textContent, /Approve: not sent/);
  assert.equal(cards()[0].hidden, false);
  assert.ok(cards()[0].querySelector(".buttons"));
  // Let go, it is sent as the button would send it.
  await press("a");
  await sendHeld();
  assert.equal(posts().at(-1).url, "/v1/inbox/inb_p/resolve");
  assert.deepEqual(JSON.parse(posts().at(-1).init.body), { decision: "approve", note: null, always: false });
  // The approval went, and the next item stayed in hand: the review.
  await ids["tab-inbox"].fire("click");
  await settle();
  assert.equal(cards()[1].hidden, false);
  // In a note, letters are typing: no key decides.
  const typed = posts().length;
  const note = cards()[1].querySelector("textarea");
  note.focus();
  await press("a", { target: note });
  await press("j", { target: note });
  assert.equal(posts().length, typed);
  assert.equal(cards()[1].hidden, false);
  // B with no note opens the note; Command-Enter sends it back once it says what to change.
  note.blur();
  await press("b");
  assert.equal(document.activeElement, cards()[1].querySelector("textarea"));
  cards()[1].querySelector("textarea").value = "add a test";
  await press("Enter", { metaKey: true, target: cards()[1].querySelector("textarea") });
  await sendHeld();
  assert.equal(posts().at(-1).url, "/v1/inbox/inb_r/resolve");
  assert.deepEqual(JSON.parse(posts().at(-1).init.body), { decision: "send_back", note: "add a test", always: false });
});

test("a review card says its lines, check and judge at a glance, above the folded details", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const card = main.querySelectorAll("article").find((found) => found.textContent.includes("inb_r"));
  const strip = card.querySelector(".glance");
  assert.ok(strip, "the review has a fact strip");
  const facts = strip.querySelectorAll("li").map((li) => li.textContent);
  assert.deepEqual(facts.slice(0, 3), ["+1-1in 1 file", "check failed", "judge wants changes"]);
  assert.ok(strip.querySelectorAll("li")[1].classList.contains("tone-fail"));
  // And what was asked for and where, so that two reviews with one title can be told apart.
  assert.equal(card.querySelector(".card-asked").textContent, "Fix the total " + SCRIPT);
  assert.match(card.querySelector(".card-meta").textContent, /, in repo, workspace cart$/);
  assert.equal(card.querySelectorAll("script").length, 0);
});

test("a held key acts once: auto-repeat moves with J and K but never decides again", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const cards = () => main.querySelectorAll("article");
  const posts = () => requests.filter(({ init }) => init.method === "POST");
  for (const _ of items) await press("k");
  // The repeats of a held A after its first press: nothing is held, nothing is sent.
  await press("a", { repeat: true });
  assert.doesNotMatch(ids.flash.textContent, /sending in 5 seconds/);
  assert.equal(cards()[0].hidden, false, "the item in hand stays");
  // A held J still pages through the stack.
  await press("j", { repeat: true });
  assert.equal(cards()[1].hidden, false);
  await press("k");
  const before = posts().length;
  await press("x", { repeat: true });
  assert.equal(posts().length, before);
});

test("an item settled elsewhere while in hand holds back the next key once, and says why", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const posts = () => requests.filter(({ init }) => init.method === "POST");
  // A new item, so no decision this page sent earlier is about it.
  items.unshift({ ...items[0], id: "inb_e", title: "mock was refused 1 tool call: Edit" });
  await ids["tab-inbox"].fire("click");
  await settle();
  for (const _ of items) await press("k");
  const gone = items.shift();
  try {
    // Settled from elam: the item in hand stops waiting, and the next one comes to hand.
    stream.send(
      "id: 64\nevent: inbox.resolved\ndata: " +
        JSON.stringify({ seq: 64, type: "inbox.resolved", data: { item_id: gone.id } }) +
        "\n\n",
    );
    await new Promise((resolve) => setTimeout(resolve, 450));
    await settle();
    assert.match(ids.flash.textContent, new RegExp(`${gone.id} stopped waiting: it was settled elsewhere`));
    const card = main.querySelectorAll("article").find((found) => !found.hidden);
    assert.ok(card.textContent.includes(items[0].id), "the next item is in hand");
    // The key meant for the item that went does not land on this one.
    const before = posts().length;
    await press("a");
    assert.match(ids.flash.textContent, new RegExp(`Nothing was decided: ${gone.id} stopped waiting`));
    assert.doesNotMatch(ids.flash.textContent, /sending in 5 seconds/);
    // Pressed again, it decides as usual.
    await press("a");
    assert.match(ids.flash.textContent, /sending in 5 seconds/);
    await press("z");
    assert.equal(posts().length, before, "nothing was sent");
  } finally {
    if (items[0].id === "inb_e") items.shift();
  }
});

test("L lists the waiting items beside the one in hand, J moves through the list, and L stacks them again", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const cards = () => main.querySelectorAll("article");
  const rows = () => main.querySelectorAll(".queue-row");
  for (const _ of items) await press("k");
  await press("l");
  await settle();
  assert.equal(sessionStorage.getItem("elamness.today-layout"), "list");
  assert.equal(main.querySelector(".pager"), null);
  // The queue lists every item; only the one in hand is shown in full.
  assert.equal(rows().length, items.length);
  assert.deepEqual(cards().map((card) => card.hidden), items.map((_, index) => index !== 0));
  assert.equal(rows()[0].querySelector("button").getAttribute("aria-current"), "true");
  assert.deepEqual(rows().map((row) => row.querySelector(".queue-about")?.textContent), items.map((item) => item.about?.task));
  await press("j");
  assert.deepEqual([cards()[0].hidden, cards()[1].hidden], [true, false]);
  assert.equal(document.activeElement, rows()[1].querySelector("button"));
  const pressed = () => main.querySelector(".switch").querySelectorAll("button").map((b) => b.getAttribute("aria-pressed"));
  assert.deepEqual(pressed(), ["false", "true"]);
  // The switch stacks them again, with the same item in hand.
  await main.querySelector(".switch").querySelectorAll("button")[0].fire("click");
  await settle();
  assert.equal(sessionStorage.getItem("elamness.today-layout"), "stack");
  assert.equal(rows().length, 0);
  assert.equal(cards()[1].hidden, false);
  assert.deepEqual(pressed(), ["true", "false"]);
});

test("Command-K opens the command list: typing narrows it, Enter runs the choice, Escape closes it", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  for (const _ of items) await press("k");
  await press("k", { metaKey: true });
  assert.equal(ids.palette.hidden, false);
  const input = ids.palette.querySelector("input");
  assert.equal(document.activeElement, input);
  const labels = () => ids.palette.querySelectorAll("li").map((option) => option.textContent);
  // The item in hand's decisions with their keys, the other waiting items, and the views.
  assert.ok(labels().includes("ApproveA"));
  assert.ok(labels().includes("Open ses_1O"));
  assert.ok(labels().some((label) => label.startsWith("Review: ")));
  assert.ok(labels().includes("Go to Sessions2"));
  input.value = "go sess";
  await input.fire("input");
  assert.deepEqual(labels(), ["Go to Sessions2"]);
  await press("Enter", { target: input });
  assert.equal(ids.palette.hidden, true);
  assert.equal(ids["tab-sessions"].getAttribute("aria-current"), "page");
  // Escape closes it and runs nothing.
  await press("k", { ctrlKey: true });
  assert.equal(ids.palette.hidden, false);
  await press("Escape", { target: ids.palette.querySelector("input") });
  assert.equal(ids.palette.hidden, true);
  assert.equal(ids["tab-sessions"].getAttribute("aria-current"), "page");
});

test("a decision made with the diff open, or from a note, shows as held, and the note survives moving away and Undo", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const cards = () => main.querySelectorAll("article");
  for (const _ of items) await press("k");
  await press("j"); // the review
  const posts = () => requests.filter(({ init }) => init.method === "POST").length;
  const before = posts();
  // V opens the diff, and A still holds the decision in view and hands on the next item.
  await press("v");
  assert.ok(cards()[1].querySelector(".diff"));
  await press("a");
  assert.ok(cards()[1].querySelector(".held-note"));
  assert.deepEqual([cards()[1].hidden, cards()[2].hidden], [true, false]);
  await press("z");
  assert.equal(cards()[1].hidden, false);
  // A note typed and left with Escape is there when its item comes back to hand.
  const note = () => cards()[1].querySelector("textarea");
  note().focus();
  note().value = "rename the helper";
  await note().fire("input");
  await press("Escape", { target: note() });
  await press("j");
  await press("k");
  assert.equal(note().value, "rename the helper");
  // Sent back from the note, the card shows it held; Undo brings the note back as typed.
  await press("Enter", { metaKey: true, target: note() });
  assert.ok(cards()[1].querySelector(".held-note"));
  assert.equal(cards()[1].hidden, true);
  await press("z");
  assert.equal(note().value, "rename the helper");
  assert.equal(posts(), before, "nothing was sent");
});

test("a decision held when the page closes is sent on the way out, kept alive past the page", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  for (const _ of items) await press("k");
  await press("x"); // dismiss the permission
  const before = requests.length;
  for (const listener of pageListeners.pagehide || []) listener({});
  const sent = requests.slice(before);
  assert.equal(sent.length, 1, "it starts at once, before the page goes");
  assert.equal(sent[0].url, "/v1/inbox/inb_p/resolve");
  assert.equal(sent[0].init.keepalive, true);
  await settle();
});

test("a decision on the plan page shows as held there, and the page is drawn again once it goes", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  await byLabel(main.querySelectorAll("article")[2], "pln_1")[0].fire("click");
  await settle();
  assert.match(main.textContent, /Plan pln_1/);
  const before = requests.length;
  await byLabel(main.querySelector("article"), "Start the worker")[0].fire("click");
  await settle();
  assert.ok(main.querySelector(".held-note"), "the card says the decision is about to go");
  assert.equal(byLabel(main, "Start the worker").length, 0, "no second decision while it waits");
  await sendHeld();
  const sent = requests.slice(before);
  assert.ok(sent.some(({ url, init }) => init.method === "POST" && url === "/v1/inbox/inb_l/resolve"));
  assert.ok(sent.some(({ url, init }) => init.method !== "POST" && url.startsWith("/v1/plans/pln_1")), "the plan is fetched again");
  assert.match(main.textContent, /Plan pln_1/, "and the page stays the plan");
});

test("a decision's message waits while it is pointed at, in focus or out of sight, and Shift+O opens where it led", async () => {
  continuedAs = "ses_9";
  try {
    await ids["tab-inbox"].fire("click");
    await settle();
    for (const _ of items) await press("k");
    await press("a"); // approve the permission
    await sendHeld();
    assert.match(ids.flash.textContent, /^Approved, continued as ses_9: \S/, "in words, not by the item's id");
    assert.doesNotMatch(ids.flash.textContent, /inb_/);
    const link = byLabel(ids.flash, "ses_9")[0];
    assert.equal(link.getAttribute("aria-keyshortcuts"), "Shift+O", "the link prints its key");
    const fades = () => later.filter((waiting) => waiting.ms === 8000).length;
    assert.equal(fades(), 1, "left alone, it goes after a while");
    // With the keyboard on its link it waits, and goes a while after the keyboard left.
    link.focus();
    await ids.flash.fire("focusin");
    assert.equal(fades(), 0);
    link.blur();
    await ids.flash.fire("focusout", { relatedTarget: null });
    assert.equal(fades(), 1);
    // The same while the window is behind another one.
    for (const listener of pageListeners.blur || []) listener({});
    assert.equal(fades(), 0);
    for (const listener of pageListeners.focus || []) listener({});
    assert.equal(fades(), 1);
    // Pointed at, it waits, and so does the next message shown under the pointer.
    await ids.flash.fire("pointerenter");
    assert.equal(fades(), 0);
    await press("a");
    await press("z");
    assert.match(ids.flash.textContent, /not sent/);
    assert.equal(fades(), 0);
    await ids.flash.fire("pointerleave");
    assert.equal(fades(), 1);
    // A box hidden under the pointer is never told it left, so the next message still goes.
    await ids.flash.fire("pointerenter");
    await press("1");
    assert.equal(ids.flash.hidden, true);
    await press("a");
    await press("z");
    assert.equal(fades(), 1);
    const fade = later.find((waiting) => waiting.ms === 8000);
    later.splice(later.indexOf(fade), 1);
    fade.fn();
    assert.equal(ids.flash.hidden, true);
    // Gone, it is still a key away: Shift+O opens the session the decision continued as.
    await press("O", { shiftKey: true });
    assert.ok(requests.some(({ url }) => url === "/v1/sessions/ses_9"));
    assert.equal(ids["tab-inbox"].getAttribute("aria-current"), null);
    // The command list has it with its key, and an earlier decision's task as well.
    await press("k", { metaKey: true });
    const labels = ids.palette.querySelectorAll("li").map((option) => option.textContent);
    assert.ok(labels.includes("Open ses_9, continued from inb_p\u21e7O"), labels.join(" | "));
    assert.ok(labels.includes("Open tsk_1, attempt 1 accepted"), labels.join(" | "));
    await press("Escape", { target: ids.palette.querySelector("input") });
    assert.equal(ids.palette.hidden, true);
  } finally {
    continuedAs = null;
  }
});

test("a session's events follow the newest line only while the reader is at the bottom", async () => {
  await ids["tab-sessions"].fire("click");
  await settle();
  await main.querySelectorAll(".row")[0].fire("click");
  await settle();
  const box = main.querySelectorAll(".events")[0];
  const below = main.querySelectorAll(".new-below")[0];
  assert.equal(below.hidden, true);
  const line = (seq, text) =>
    stream.send(`id: ${seq}\nevent: session.message\ndata: ` +
      JSON.stringify({ seq, type: "session.message", session_id: "ses_1", data: { text } }) + "\n\n");
  // The reader has scrolled up to read: a new line is counted, and nothing moves.
  Object.assign(box, { scrollHeight: 1000, clientHeight: 300, scrollTop: 100 });
  line(65, "first while reading");
  line(66, "second while reading");
  await settle();
  assert.equal(box.scrollTop, 100);
  assert.equal(below.hidden, false);
  assert.equal(below.textContent, "2 new lines below");
  // The button takes the reader down, and the box takes the keyboard.
  await below.fire("click");
  assert.equal(box.scrollTop, 1000);
  assert.equal(below.hidden, true);
  assert.equal(document.activeElement, box);
  // At the bottom, the next line is followed.
  Object.assign(box, { scrollHeight: 1200, scrollTop: 900 });
  line(67, "at the bottom");
  await settle();
  assert.equal(box.scrollTop, 1200);
  assert.equal(below.hidden, true);
  // Scrolling down by hand to the end puts the count away too.
  Object.assign(box, { scrollTop: 0 });
  line(68, "up again");
  await settle();
  assert.equal(below.hidden, false);
  Object.assign(box, { scrollTop: 1200 - 300 });
  await box.fire("scroll");
  assert.equal(below.hidden, true);
});

test("in the run form, Enter adds a line and only ⌘Enter starts the run, once", async () => {
  await ids["tab-run"].fire("click");
  await settle();
  const field = (id) => main.all().find((node) => node.getAttribute("id") === id);
  field("run-prompt").value = "fix it\n```\ncode";
  field("run-cwd").value = "/work/repo";
  field("run-harness").value = "mock";
  const starts = () => requests.filter(({ url, init }) => url === "/v1/sessions" && init.method === "POST").length;
  const before = starts();
  const key = (extra) => field("run-prompt").fire("keydown", { key: "Enter", preventDefault() {}, ...extra });
  await key({});
  await key({ shiftKey: true });
  await key({ metaKey: true, isComposing: true });
  await key({ ctrlKey: true, keyCode: 229 });
  await settle();
  assert.equal(starts(), before, "no plain, shifted or composing Enter starts a run");
  assert.ok(main.textContent.includes("Enter adds a line; ⌘Enter starts the run."));
  await key({ metaKey: true });
  await key({ metaKey: true, repeat: true });
  await settle();
  assert.equal(starts(), before + 1, "⌘Enter starts it once, held or not");
});

test("on Windows and Linux the hints name Ctrl, which their keyboards have", async () => {
  onComputer("Win32");
  try {
    await ids["tab-run"].fire("click");
    await settle();
    assert.ok(main.textContent.includes("Enter adds a line; Ctrl+Enter starts the run."));
    assert.ok(!main.textContent.includes("⌘"));
  } finally {
    onComputer("MacIntel");
  }
});

test("a page left open across an update says so and reloads only when asked", async () => {
  healthSays = { version: "0.0.2" };
  try {
    await intervals[0]();
    assert.match(ids.status.textContent, /^Elamness 0\.0\.2 is running now, and this page is still from 0\.0\.1\./);
    const [reload] = byLabel(ids.status, "Reload");
    await intervals[0]();
    assert.equal(byLabel(ids.status, "Reload")[0], reload, "not drawn again while it says the same");
    assert.equal(location.reloads, 0);
    await reload.fire("click");
    assert.equal(location.reloads, 1);
  } finally {
    healthSays = {};
  }
  await intervals[0]();
  assert.equal(ids.status.textContent, "");
});

test("while the daemon does not answer, a decision is refused at once and nothing waits to be sent", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  const posts = () => requests.filter(({ init }) => init.method === "POST").length;
  const held = () => later.filter((waiting) => waiting.ms === 5000).length;
  const heldBefore = held();
  down = true;
  try {
    await intervals[0]();
    assert.match(ids.status.textContent, /^Decisions are off: the daemon has not answered since .+\.$/);
    const before = posts();
    await press("a");
    assert.match(ids.flash.textContent, /^Nothing was decided: the daemon has not answered since .+\. What you typed stays here/);
    assert.equal(held(), heldBefore, "nothing is held to be sent later");
    assert.equal(posts(), before);
  } finally {
    down = false;
  }
  await intervals[0]();
  assert.equal(ids.flash.textContent, "The daemon answers again; decisions are on.");
  assert.ok(!ids.status.textContent.includes("not answered"));
  await press("a");
  assert.match(ids.flash.textContent, /sending in 5 seconds/);
  await press("z");
});

test("a session page says why its diff cannot be read during a run", async () => {
  const was = session.status;
  session.status = "running";
  try {
    await ids["tab-sessions"].fire("click");
    await settle();
    await main.querySelectorAll(".row")[0].fire("click");
    await settle();
    assert.equal(byLabel(main, "View diff")[0].disabled, true);
    assert.ok(main.textContent.includes("The diff can be read once this run ends."));
  } finally {
    session.status = was;
  }
});

test("a session page says when the copies its diff was read from were deleted", async () => {
  session.copies_deleted_at = "2027-01-12T12:00:00.000Z";
  try {
    await ids["tab-sessions"].fire("click");
    await settle();
    await main.querySelectorAll(".row")[0].fire("click");
    await settle();
    assert.equal(byLabel(main, "View diff")[0].disabled, true);
    assert.ok(main.textContent.includes("Elamness deleted its copies of this folder on Jan 12, 2027."));
  } finally {
    delete session.copies_deleted_at;
  }
});

test("a held arrow or Space still scrolls, and a held Enter does not press a button again", async () => {
  await ids["tab-inbox"].fire("click");
  await settle();
  for (const name of ["ArrowDown", "PageDown", " "]) {
    const held = await press(name, { repeat: true });
    assert.ok(!held.defaultPrevented, `${name} keeps scrolling`);
  }
  const enter = await press("Enter", { repeat: true, target: { tagName: "BUTTON" } });
  assert.equal(enter.defaultPrevented, true);
});

test("a task is written and started from the foot of the room, once, and a form takes it over", async () => {
  await ids["tab-sessions"].fire("click");
  await settle();
  await press("/");
  await settle();
  assert.equal(ids["tab-inbox"].getAttribute("aria-current"), "page", "the composer is on Today");
  const box = ids.composer.querySelector("textarea");
  assert.equal(document.activeElement, box);
  const folder = ids.composer.querySelector("input");
  const started = () => requests.filter((request) => request.url === "/v1/sessions" && request.init.method === "POST").length;
  const before = started();
  box.value = "  ";
  await byLabel(ids.composer, "Start")[0].fire("click");
  assert.match(ids.composer.textContent, /Describe what you want the agent to do/);
  box.value = "add a test";
  folder.value = "";
  await box.fire("keydown", { key: "Enter", metaKey: true, preventDefault() {} });
  assert.match(ids.composer.textContent, /Choose a project folder/);
  await box.fire("keydown", { key: "Enter", preventDefault() {} });
  assert.equal(started(), before, "Enter alone adds a line");
  folder.value = "/work/repo";
  folder.focus();
  await box.fire("keydown", { key: "Enter", metaKey: true, preventDefault() {} });
  await settle();
  assert.notEqual(document.activeElement, folder, "a box still in use would cover what started");
  assert.equal(started(), before + 1);
  const sent = JSON.parse(requests.filter((request) => request.url === "/v1/sessions" && request.init.method === "POST").at(-1).init.body);
  assert.deepEqual([sent.prompt, sent.cwd], ["add a test", "/work/repo"]);
  assert.equal(box.value, "");
  assert.match(ids.flash.textContent, /Started ses_new/);

  box.value = "something bigger";
  await byLabel(ids.composer, "More options")[0].fire("click");
  await settle();
  const form = main.all().find((node) => node.getAttribute("id") === "run-prompt");
  assert.equal(form.value, "something bigger");
  assert.equal(main.classList.contains("panel"), true);
  await press("Escape");
  await settle();
  assert.equal(main.classList.contains("panel"), false, "Escape goes back to the room");
});

test("Git that installs while another view is open is shown as done on coming back", async () => {
  const waiting = items.splice(0);
  const today = async () => {
    await ids["tab-sessions"].fire("click");
    await settle();
    await ids["tab-inbox"].fire("click");
    await settle();
  };
  try {
    setup.git = { version: null, can_install: true };
    await today();
    assert.equal(byLabel(main, "Try a free demo run").length, 0, "the demo needs Git too");
    const pressed = byLabel(main, "Install Git")[0].fire("click");
    await today();
    assert.equal(byLabel(main, "Installing Git, a minute or two")[0].disabled, true);
    gitInstalled();
    await pressed;
    await settle();
    assert.match(main.textContent, /Version 2\.56\.1/);
    assert.equal(byLabel(main, "Installing Git, a minute or two").length, 0);
    assert.equal(byLabel(main, "Try a free demo run")[0].disabled, false);
  } finally {
    items.push(...waiting);
  }
});

test("the demo starts on one click, asks for no folder, and says why when it cannot", async () => {
  const waiting = items.splice(0);
  const asked = () => requests.filter((request) => request.url === "/v1/setup/demo");
  const written = ids.composer.querySelector("textarea").value;
  const folder = ids.composer.querySelector("input");
  folder.value = "";
  try {
    await ids["tab-sessions"].fire("click");
    await settle();
    await ids["tab-inbox"].fire("click");
    await settle();
    assert.match(main.textContent, /Ready for your first run/);
    assert.match(main.textContent, /needs no agent and costs nothing/);
    const demo = () => byLabel(main, "Try a free demo run")[0];
    noDemo = "the practice project could not be made: no space " + SCRIPT;
    await demo().fire("click");
    await settle();
    assert.ok(main.textContent.includes(noDemo));
    assert.equal(demo().disabled, false, "it can be tried again");

    noDemo = null;
    const started = demo().fire("click");
    assert.equal(byLabel(main, "Starting the demo")[0].disabled, true, "a second click does nothing");
    await started;
    await settle();
    assert.equal(asked().length, 2);
    assert.deepEqual([asked()[1].init.method, asked()[1].init.body], ["POST", "{}"]);
    assert.match(ids.flash.textContent, /Started the demo/);
    assert.ok(!main.textContent.includes("Try a free demo run"), "there is a run now");
    assert.equal(ids.composer.querySelector("textarea").value, written, "the box for a real task is left alone");
    assert.equal(folder.value, "", "a real task does not belong in the practice project");

    // Once an agent of theirs has worked somewhere, that folder is offered.
    session.harness = "claude";
    stream.send("id: 90\nevent: session.finished\ndata: " + JSON.stringify({ seq: 90, type: "session.finished", session_id: "ses_1", data: {} }) + "\n\n");
    await new Promise((resolve) => setTimeout(resolve, 450));
    await settle();
    assert.equal(folder.value, "/work/repo");
  } finally {
    session.harness = "mock";
    items.push(...waiting);
  }
});
