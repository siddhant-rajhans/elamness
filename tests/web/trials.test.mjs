// Trials of a skill on the web screen: the list on Evals, the form, a trial's page and its item
// in the inbox. On the stand-in browser in fakepage.mjs, with a daemon that knows only these.

import assert from "node:assert/strict";
import test from "node:test";

import { byLabel, eventStream, installPage, press, reply, settle } from "./fakepage.mjs";
import { pastTaskWords } from "./logic.js";

const { ids, later } = installPage("#token=t0k3n-0123456789-abcdefghijklmnopqrstuvwxyz");
const { main } = { main: ids.main };
const stream = eventStream();
const SCRIPT = "<script>document.querySelector('button').click()</script>";

const run = (task, side, number, outcome, more = {}) => ({
  task, side, number, outcome, session_id: `ses_${task}${side[0]}${number}`, status: outcome ? "finished" : "running",
  opened: side === "with", why: null, seconds: outcome ? 60 : null, cost_usd: outcome ? 0.4 : null, cost_reported: true, denials: 0, ...more,
});
const none = { runs: 0, passed: 0 };
const base = {
  id: "trl_1", folder: "/work/shop", installed: false, harness: "claude", model: "opus", wanted: 1, times: 2, allow_tools: ["Bash(npm test)"],
  setup: "npm ci", minutes: null, result: null, started_at: null, created_at: "2026-12-31T10:00:00Z", planned: 4, counted: 0,
  skill: { name: "tidy", description: "Says " + SCRIPT, source: "/shelf/tidy", left_out: ["allowed-tools"], commands: [] },
  tasks: [
    { number: 1, session_id: "ses_p1", prompt: "fix the cart " + SCRIPT, fits: true, why: "" },
    { number: 2, session_id: "ses_p2", prompt: "an easy one", fits: false, why: "its check passes before any work" },
  ],
  sides: { with: none, without: none },
};
const states = {
  ready: { status: "ready", title: "try the skill tidy: 4 runs of 1 past task", notes: ["About $1.60 at API prices."], runs: [] },
  running: {
    status: "running", started_at: "2026-12-31T10:01:00Z", counted: 2, title: "trying the skill tidy: 2 of 4 runs done", notes: [],
    runs: [run(1, "with", 1, "passed"), run(1, "without", 1, "failed", { why: "it ran out of time" }), run(1, "with", 2, null)],
    sides: { with: { runs: 1, passed: 1 }, without: { runs: 1, passed: 0 } },
  },
  finished: {
    status: "finished", started_at: "2026-12-31T10:01:00Z", counted: 4, title: "the skill tidy helped: 2 of 2 runs passed with it, 0 of 2 without it",
    notes: ["Luck alone would give a difference this large about 1 time in 6."], result: { word: "helped" },
    runs: [run(1, "without", 1, "failed"), run(1, "with", 2, "passed", { opened: false, denials: 2 }), run(1, "with", 1, "passed"), run(1, "without", 2, "failed")],
    sides: { with: { runs: 2, passed: 2 }, without: { runs: 2, passed: 0 } },
  },
};
let trial = { ...base, ...states.finished };
let listed = [trial];
let items = [];
let refusal = null;
const past = {
  folder: "/work/shop",
  tasks: [
    { session_id: "ses_p1", prompt: "fix the cart " + SCRIPT, harness: "claude", tries: 2, solved: true, created_at: "2026-12-30T10:00:00Z" },
    { session_id: "ses_p3", prompt: "never worked", harness: "codex", tries: 3, solved: false, created_at: "2026-12-29T10:00:00Z" },
  ],
  others: { "there was no check": 2 },
  skills: [
    { harness: "claude", name: "tidy", description: "Keeps it tidy " + SCRIPT },
    { harness: "claude", name: "tdd", description: "" },
    { harness: "codex", name: "plain", description: "For the other agent" },
  ],
};
const session = (id, more) => ({ id, harness: "claude", status: "finished", role: "worker", prompt: "x", created_at: "2026-12-30T10:00:00Z", ...more });
const sessions = [
  session("ses_p1", { cwd: "/state/workspaces/ws_1", folder: "/work/shop", workspace_id: "ws_1", check: { command: "npm test" } }),
  session("ses_p2", { cwd: "/work/notes", folder: "/work/notes", created_at: "2026-12-31T09:00:00Z" }),
];
const requests = [];
globalThis.fetch = async (url, init = {}) => {
  requests.push({ url, method: init.method || "GET", body: init.body ? JSON.parse(init.body) : null });
  const [path] = url.split("?");
  if (path === "/v1/events/stream") return stream.response;
  if (path === "/v1/health") return reply(200, { version: "1", last_seq: 1, open_inbox: items.length, limits: {}, at_work: {}, allowed_roots: [] });
  if (path === "/v1/inbox" && init.method !== "POST") return reply(200, { items });
  if (path.startsWith("/v1/inbox/")) return reply(200, { item_id: "inb_1", decision: "approve", continued_session_id: null, continued_trial_id: "trl_1" });
  if (path === "/v1/limits") return reply(200, { limits: {} });
  if (path === "/v1/sessions") return reply(200, { sessions, total: sessions.length });
  if (path === "/v1/harnesses") return reply(200, { harnesses: [{ name: "claude", installed: true }, { name: "codex", installed: true }] });
  if (path === "/v1/scorecard") return reply(200, { folders: [] });
  if (path === "/v1/past-tasks") return url.includes("nowhere") ? reply(400, { error: { message: "not a directory: /nowhere" } }) : reply(200, past);
  if (path === "/v1/trials" && init.method === "POST") return refusal ? reply(400, { error: { message: refusal } }) : reply(201, { trial });
  if (path === "/v1/trials") return reply(200, { trials: url.includes("at_work") ? listed.filter((one) => one.status === "running") : listed });
  if (path === "/v1/trials/trl_1/start") return reply(200, { trial: (trial = { ...base, ...states.running }) });
  if (path === "/v1/trials/trl_1") return reply(200, { trial, inbox: [] });
  return reply(404, { error: { message: "no route " + path } });
};
const posts = () => requests.filter(({ method }) => method === "POST");
async function sendHeld() {
  for (const entry of later.filter((waiting) => waiting.ms === 5000)) {
    later.splice(later.indexOf(entry), 1);
    entry.fn();
  }
  await settle();
}
const field = (name) => main.all().find((node) => node.attributes.id === name);
const chips = () => main.querySelectorAll(".run-chip").map((node) => [node.textContent, node.attributes.title]);

await import("./app.js");
await settle();

test("Evals lists the trials, and one opens its page with a mark for every run", async () => {
  await ids["tab-score"].fire("click");
  await settle();
  const [row] = main.querySelectorAll(".trial-row");
  assert.match(row.textContent, /^helpedtidy2 of 2 passed with it, 0 of 2 without itshop/);
  await row.fire("click");
  await settle();
  assert.equal(main.querySelector("h1").textContent, "Trial of the skill tidy");
  assert.match(main.textContent, /With the skill2 of 2 passedWithout it0 of 2 passed/);
  assert.deepEqual(main.querySelectorAll(".trial-bar").map((bar) => [...bar.firstChild.classes]), [["p-100"], ["p-0"]]);
  assert.deepEqual(chips(), [
    ["✓", "run 1 with the skill: passed; 1m 00s; $0.40 reported"],
    ["✓", "run 2 with the skill: passed; 1m 00s; $0.40 reported; never opened the skill; 2 refused calls"],
    ["✕", "run 1 without the skill: failed; 1m 00s; $0.40 reported"],
    ["✕", "run 2 without the skill: failed; 1m 00s; $0.40 reported"],
  ]);
  assert.match(main.textContent, /Looked at and not used2\. an easy oneits check passes before any work/);
  assert.equal(byLabel(main, "Stop the trial").length, 0, "it is over: nothing is left to do");
  // What an agent or a skill wrote is on the page as text.
  assert.ok(main.textContent.includes("fix the cart " + SCRIPT) && main.textContent.includes("Says " + SCRIPT));
  assert.equal(main.querySelectorAll("script").length, 0);
});

test("a trial that is ready starts from its page, once the few seconds to take it back are over", async () => {
  trial = { ...base, ...states.ready };
  listed = [trial];
  await ids["tab-score"].fire("click");
  await settle();
  assert.match(main.querySelector(".trial-row").textContent, /^waits for your yestidy4 runsshop/);
  await main.querySelector(".trial-row").fire("click");
  await settle();
  assert.match(main.textContent, /About \$1\.60 at API prices\./);
  assert.deepEqual(chips(), Array.from({ length: 4 }, () => ["", "still to come"]));
  await byLabel(main, "Start the trial")[0].fire("click");
  await settle();
  assert.deepEqual(posts(), []);
  assert.match(main.textContent, /Start the trial: sending in 5 seconds\./);
  await sendHeld();
  assert.deepEqual(posts().map(({ url }) => url), ["/v1/trials/trl_1/start"]);
  assert.match(ids.flash.textContent, /^Started the trial: the skill tidy/);
  assert.deepEqual(chips().map(([mark]) => mark), ["✓", "", "✕", ""], "a run that goes on has no mark yet");
  assert.match(chips()[2][1], /failed, it ran out of time/);
  assert.deepEqual(byLabel(main, "Stop the trial").length, 1);
});

test("its page follows its events, and the corner says that it is going", async () => {
  listed = [trial];
  trial = { ...base, ...states.finished };
  stream.send('id: 2\ndata: {"seq": 2, "type": "trial.run_counted", "data": {"trial_id": "trl_other"}}\n\n');
  await settle();
  assert.match(ids["strip-needs"].textContent, /Nothing needs you1 working/);
  assert.match(ids["strip-runs"].textContent, /^Trial of tidy2 of 4 runs$/);
  assert.match(main.textContent, /trying the skill tidy/, "another trial's news draws nothing here");
  stream.send('id: 3\ndata: {"seq": 3, "type": "trial.finished", "data": {"trial_id": "trl_1"}}\n\n');
  await settle();
  assert.match(main.textContent, /the skill tidy helped/);
});

test("the form finds the past tasks and the skills there, and posts what elam trial run posts", async () => {
  await ids["tab-score"].fire("click");
  await settle();
  await byLabel(main, "Try a skill")[0].fire("click");
  await settle();
  assert.equal(field("trial-cwd").value, "/work/shop", "the project of the newest run with a check is offered");
  assert.match(field("trial-found").textContent, /^2 past tasks here can be run again\.2 other conversations cannot be: there was no check\.$/);
  const options = () => field("trial-skill").childNodes.map((option) => option.textContent);
  assert.deepEqual(options(), ["tidy: Keeps it tidy " + SCRIPT, "tdd", "Another one, from its folder"]);
  field("trial-harness").value = "codex";
  await field("trial-harness").fire("change");
  assert.deepEqual(options(), ["plain: For the other agent", "Another one, from its folder"]);
  field("trial-harness").value = "";
  await field("trial-harness").fire("change");
  assert.equal(field("trial-folder").parentNode.parentNode.parentNode.hidden, true);

  field("trial-task-1").checked = true;
  await field("trial-task-1").fire("change");
  field("trial-times").value = "4";
  field("trial-setup").value = " npm ci ";
  field("trial-allow").value = "Bash(npm test)\n\n";
  refusal = "claude may change nothing in a copy of the folder";
  await byLabel(main, "Get it ready")[0].fire("click");
  await settle();
  assert.match(main.textContent, /claude may change nothing/);
  refusal = null;
  await byLabel(main, "Get it ready")[0].fire("click");
  await settle();
  assert.deepEqual(posts().at(-1).body, {
    cwd: "/work/shop", skill: "tidy", sessions: ["ses_p3"], tasks: null, times: 4, harness: null, model: null,
    allow_tools: ["Bash(npm test)"], setup: "npm ci", minutes: null,
  });
  assert.equal(main.querySelector("h1").textContent, "Trial of the skill tidy");
});

test("one that is over can be tried again, with all it was asked for in the form", async () => {
  trial = { ...base, status: "impossible", title: "the skill tidy could not be tried", notes: ["A copy lacks node_modules/"], runs: [], tasks: [], wanted: 3, minutes: 30, setup: null };
  listed = [trial];
  await ids["tab-score"].fire("click");
  await settle();
  await main.querySelectorAll(".trial-row")[0].fire("click");
  await settle();
  assert.deepEqual(main.querySelectorAll(".buttons")[0].querySelectorAll("button").map((one) => one.textContent), ["Try it again"]);
  await byLabel(main, "Try it again")[0].fire("click");
  await settle();
  assert.equal(main.querySelector("h1").textContent, "Try a skill");
  assert.equal(field("trial-skill").value, "", "it goes by its folder, though one of that name is listed");
  assert.equal(field("trial-folder").value, "/shelf/tidy");
  assert.equal(main.querySelectorAll("details").at(-1).open, true, "what is to change is in sight");
  field("trial-setup").value = "npm ci";
  await byLabel(main, "Get it ready")[0].fire("click");
  await settle();
  assert.deepEqual(posts().at(-1).body, {
    cwd: "/work/shop", skill: "/shelf/tidy", sessions: [], tasks: 3, times: 2, harness: "claude", model: "opus",
    allow_tools: ["Bash(npm test)"], setup: "npm ci", minutes: 30,
  });
  trial = { ...base, ...states.finished };
  listed = [trial];
});

test("a folder with nothing to run again says what can be", () => {
  assert.deepEqual(pastTaskWords({ tasks: [], others: { "there was no check": 1 } }), [
    "No past task here can be run again.",
    "1 other conversation cannot be: there was no check.",
    "A run you start with a test command, under its advanced options, can be used here later.",
  ]);
});

test("a skill from a folder needs its full path, and a folder that cannot be read says so", async () => {
  await ids["tab-score"].fire("click");
  await settle();
  await byLabel(main, "Try a skill")[0].fire("click");
  await settle();
  field("trial-skill").value = "";
  await field("trial-skill").fire("change");
  const before = posts().length;
  field("trial-folder").value = "tidy";
  await byLabel(main, "Get it ready")[0].fire("click");
  await settle();
  assert.match(main.textContent, /give the skill's folder as a full path/);
  assert.equal(posts().length, before);
  field("trial-folder").value = "/shelf/tidy";
  await byLabel(main, "Get it ready")[0].fire("click");
  await settle();
  assert.equal(posts().at(-1).body.skill, "/shelf/tidy");

  await ids["tab-score"].fire("click");
  await settle();
  await byLabel(main, "Try a skill")[0].fire("click");
  await settle();
  field("trial-cwd").value = "/nowhere";
  await field("trial-cwd").fire("change");
  await settle();
  assert.equal(field("trial-found").textContent, "not a directory: /nowhere");
  assert.deepEqual(field("trial-skill").childNodes.map((option) => option.textContent), ["From its folder"]);
});

test("in the inbox a trial says what it takes; A starts it, and its page is a key away", async () => {
  items = [{
    id: "inb_1", kind: "trial", status: "open", title: states.ready.title, detail: "About $1.60 at API prices.\ntask 1: fix the cart " + SCRIPT, session_id: null,
    opened_at: "2026-12-31T10:00:30Z", about: { folder: "shop" }, data: { trial_id: "trl_1", status: "ready", skill: "tidy", folder: "/work/shop" },
  }];
  await ids["tab-inbox"].fire("click");
  await settle();
  const [card] = main.querySelectorAll("article");
  assert.match(card.textContent, /^Trialtry the skill tidy: 4 runs of 1 past task/);
  assert.match(card.textContent, /trl_1, in shop/);
  assert.deepEqual(card.querySelectorAll(".trial-line").map((line) => line.textContent), ["About $1.60 at API prices.", "task 1: fix the cart " + SCRIPT]);
  assert.deepEqual(card.querySelectorAll(".buttons")[0].querySelectorAll("button").map((one) => one.textContent), ["Start the trial", "Drop it"]);
  await press("a");
  await sendHeld();
  assert.deepEqual(posts().at(-1), { url: "/v1/inbox/inb_1/resolve", method: "POST", body: { decision: "approve", note: null, always: false } });
  assert.match(ids.flash.textContent, /^Started the trial, trl_1: /);
  items = [];
  await press("O", { shiftKey: true });
  assert.equal(main.querySelector("h1").textContent, "Trial of the skill tidy");
});
