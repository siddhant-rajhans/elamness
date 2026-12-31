// Tests for the web screen's pure logic. Run by tests/test_web.py with `node --test`,
// next to a copy of src/elamness/web/logic.js.

import assert from "node:assert/strict";
import test from "node:test";

import {
  EventStreamSplitter,
  checkWords,
  classifyDiff,
  costWords,
  durationWords,
  outOf,
  planningLine,
  scoreAgentCells,
  scoreJudgeCells,
  eventFromMessage,
  eventLine,
  inboxActions,
  landingLine,
  query,
  runBody,
  healthWarnings,
  short,
  taskActions,
  taskCells,
  taskStatus,
  tokenFromHash,
  visible,
} from "./logic.js";
import * as logic from "./logic.js";

test("a permission mode that lets calls through unasked says so", () => {
  assert.equal(logic.modeWords("default"), "permission mode default");
  assert.equal(logic.modeWords("dontAsk"), "permission mode dontAsk");
  assert.equal(logic.modeWords("bypassPermissions"), "permission mode bypassPermissions: may let calls through without asking, so they skip the inbox");
  assert.equal(logic.modeWords("acceptEdits"), "permission mode acceptEdits: accepts edits in its folder without asking");
});

test("a refused call whose rule hides characters can be approved once, never for the folder", () => {
  assert.deepEqual(logic.hiddenIn("echo hi\u202e\u200d\tx\u202e"), ["<U+202E>", "<U+200D>", "^I"]);
  assert.deepEqual(logic.hiddenIn("make test"), []);
  const item = (rule) => ({ id: "inb_1", kind: "permission", status: "open", data: { denials: [{ tool_name: "Bash", rule }], can_continue: true } });
  const labels = (rule) => logic.inboxActions(item(rule)).map((action) => action.label);
  assert.deepEqual(labels("Bash(make test)"), ["Approve", "Approve for this folder", "Deny", "Dismiss"]);
  assert.deepEqual(labels("Bash(echo hi\u202e)"), ["Approve", "Deny", "Dismiss"]);
  assert.deepEqual(logic.hiddenInRules(item("Bash(echo hi\u202e)").data), ["<U+202E>"]);
});

test("a review's facts say the lines, the check, the judge and what else it did, in words", () => {
  const facts = logic.reviewFacts({
    files: 2, added: 12, deleted: 3, round: 1, effects_total: 1, refused_total: 2,
    check: { result: "pass" }, verdicts: [{ verdict: "revise" }],
  });
  assert.deepEqual(
    facts.map((fact) => [fact.text, fact.tone || null]),
    [
      ["in 2 files", null],
      ["check passed", "pass"],
      ["judge wants changes", "wait"],
      ["sent back 1 time", null],
      ["1 command outside the diff", null],
      ["2 refused calls, not approved", "wait"],
    ],
  );
  assert.deepEqual([facts[0].added, facts[0].deleted], [12, 3]);
  // What the check had found, when it alone sent the work back.
  const back = (round, check) => logic.reviewFacts({ files: 1, round, check: { result: "pass", ...check } })[2].text;
  const broke = { result: "fail", exit_code: 1, tests: { passed: 2, failed: 1, skipped: 0 } };
  assert.equal(back(1, { send_backs: 1, sent_back: broke }), "sent back 1 time: check failed (2 passed, 1 failed)");
  assert.equal(back(2, { send_backs: 2, sent_back: { result: "timeout" } }), "sent back 2 times, last: check timed out");
  assert.equal(back(2, { send_backs: 1, sent_back: broke }), "sent back 2 times", "the judge or the person did, too");
  assert.equal(back(1, { send_backs: 1 }), "sent back 1 time", "a review from before this was recorded");
  assert.deepEqual(logic.reviewFacts({ files: 0 }).map((fact) => fact.text), ["no diff"]);
  assert.deepEqual(logic.reviewFacts({ files: 1 }).map((fact) => fact.text), ["1 changed file"]);
  assert.equal(logic.reviewFacts({ files: 1, check: { result: "tampered" } })[1].tone, "fail");
  const tests = logic.reviewFacts({ files: 1, weakened_tests: ["skips 1 test in a"], edited_tests: ["changes 1 value in b", "x", "y"] });
  assert.deepEqual(tests.slice(1), [
    { kind: "tests", tone: "wait", text: "weakens tests: skips 1 test in a" },
    { kind: "tests", tone: "wait", text: "edits tests: changes 1 value in b; x; ..." },
  ]);
  const told = logic.reviewFacts({ files: 2, instructions: ["AGENTS.md", "pkg/CLAUDE.md"] });
  assert.deepEqual([told[1].text, told[1].tone], ["edits agent instructions: AGENTS.md, pkg/CLAUDE.md", "wait"]);
  const unshown = logic.reviewFacts({ files: 6, tree: "abc", unshown: ["a", "b", "c", "d"] });
  assert.deepEqual([unshown[1].text, unshown[1].tone], ["not in the diff: a, b, c, ...", "wait"]);
  assert.equal(logic.reviewFacts({ files: 1, unshown: ["a"] }).length, 1, "with no diff at all it goes without saying");
});

test("a review says which changes its diff does not show, and what it compared", () => {
  assert.deepEqual(logic.reviewNotes({}), []);
  assert.deepEqual(logic.reviewNotes(null), []);
  const why = "(too large, not readable, or a file that usually holds secrets)";
  assert.deepEqual(logic.reviewNotes({ unshown: ["big.bin"], skipped: ["big.bin", "old.bin"], compared: true, tree: "abc" }), [
    `changed, but not in the diff: big.bin ${why}`,
    "left out, too large: old.bin",
  ]);
  const many = Array.from({ length: 12 }, (_, n) => `${n}.bin`);
  assert.ok(logic.reviewNotes({ unshown: many })[0].includes("8.bin, 9.bin and 2 more (too large"));
  const [plain] = logic.reviewNotes({ plain: true });
  assert.ok(plain.startsWith("note: this folder is not in git, so Elamness compares it with a copy of its own"));
  const [unknown, ...rest] = logic.reviewNotes({ compared: false, plain: true });
  assert.ok(unknown.startsWith("note: Elamness did not compare this folder") && rest.length === 0);
  // Without git, for a review item and for a run; a run that goes on has nothing to say yet.
  for (const data of [{ tree: null }, { tree_after: null }]) {
    const [none, ...more] = logic.reviewNotes({ ...data, compared: true, plain: true, unshown: ["a"] });
    assert.ok(none.startsWith("note: git is missing here, or took too long") && more.length === 0);
  }
  assert.equal(logic.reviewNotes({ tree_after: "abc", compared: true, plain: true, unshown: ["a"] }).length, 2);
  assert.deepEqual(logic.reviewNotes({ tree_after: null, compared: null }), []);
});

test("a diff whose copies were deleted says when, and a later start says which run it starts at", () => {
  const noon = "2027-01-12T12:00:00.000Z";
  for (const none of [{ tree: null }, { tree_after: null }]) {
    const about = { compared: true, plain: true, skipped: ["big.bin"], drift: ["a"], shared_with: ["b"], starts_at_run: 3 };
    assert.deepEqual(logic.reviewNotes({ ...none, ...about, copies_deleted_at: noon }), [
      "note: Elamness deleted its copies of this folder on Jan 12, 2027, so this diff can no longer be shown",
    ]);
  }
  assert.deepEqual(logic.reviewNotes({ tree: "abc", compared: true, starts_at_run: 3 }), [
    "note: this diff starts at run 3 of the conversation: there is no copy of the folder from before it, " +
      "so what changed earlier is not shown",
  ]);
});

test("room on the disk is said the short way, as elam copies says it", () => {
  const sizes = [0, 4096, 99_999, 100_000, 9_940_000, 10_000_000, 999_000_000, 1_000_000_000];
  const said = ["0 MB", "under 0.1 MB", "under 0.1 MB", "0.1 MB", "9.9 MB", "10 MB", "999 MB", "1.0 GB"];
  assert.deepEqual(sizes.map(logic.diskWords), said);
});

test("a folder's copies say what they take, who still needs them and when the next go", () => {
  const waiting = { why: "waiting for you" };
  const running = { why: "still running" };
  const row = { bytes: 1.2e9, conversations: 12, needed: [running, waiting, waiting], next_deletion: "2027-02-01T12:00:00.000Z" };
  assert.equal(
    logic.copiesRowWords(row),
    "1.2 GB, 12 conversations; still needed: 2 waiting for you, 1 still running; the next go on Feb 1, 2027",
  );
  assert.equal(logic.copiesRowWords({ bytes: 5e6, conversations: 1, needed: [], next_deletion: null }), "5.0 MB, 1 conversation");
});

test("deleting copies says first what would go, then what went", () => {
  const found = (deleted, freed, kept = [], unfinished = []) => ({
    deleted: Array(deleted).fill({}),
    freed_bytes: freed,
    kept: kept.map((why) => ({ why })),
    unfinished,
  });
  assert.equal(logic.copiesAskWords(found(0, 0)), "Nothing to delete.");
  assert.equal(logic.copiesAskWords(found(0, 0, ["too recent"])), "Nothing to delete. Kept: 1 too recent.");
  assert.equal(
    logic.copiesAskWords(found(1, 96e6, ["waiting for you"])),
    "Deletes the copies of 1 conversation and frees 96 MB. Their diffs can no longer be shown after that. Kept: 1 waiting for you.",
  );
  assert.equal(logic.copiesAskWords(found(0, 40e6)), "Deletes 40 MB of no conversation any more.");
  assert.equal(logic.copiesDoneWords(found(2, 96e6)), "Deleted the copies of 2 conversations, which freed 96 MB.");
  assert.equal(
    logic.copiesDoneWords(found(0, 40e6, [], ["/work/a", "/work/b"])),
    "Deleted 40 MB of no conversation any more. Not finished in /work/a, /work/b; Elamness goes on with it by itself.",
  );
});

test("a judge's list of what was asked leads with what is open, and is counted in words", () => {
  const requirements = [
    { state: "met", what: "a title", why: "line 1" },
    { state: "unclear", what: "it is fast", why: "" },
    { state: "not_met", what: "a date", why: "nowhere in the diff" },
    { state: "someday", what: "a state this page does not know" },
    null,
  ];
  assert.deepEqual(logic.requirementRows({ requirements }).map((row) => [row.word, row.tone, row.what]), [
    ["Not met", "fail", "a date"],
    ["Cannot tell", "wait", "it is fast"],
    ["Met", "pass", "a title"],
  ]);
  assert.equal(logic.requirementWords(requirements), "1 of 3 requirements met, 1 not met, 1 it cannot tell");
  assert.equal(logic.requirementWords(requirements.slice(0, 1)), "1 of 1 requirement met");
  for (const none of [undefined, null, [], "x"]) {
    assert.equal(logic.requirementWords(none), "");
    assert.deepEqual(logic.requirementRows({ requirements: none }), []);
  }
  assert.deepEqual(logic.requirementRows(null), []);
  const entry = { verdict: "pass", round: 0, next: "review", requirements: requirements.slice(0, 2) };
  assert.equal(logic.verdictWords(entry), "round 1: pass, 1 of 2 requirements met, 1 it cannot tell; over to you");
  const judge = (last) => logic.reviewFacts({ files: 1, verdicts: [last] }).find((fact) => fact.kind === "judge");
  assert.deepEqual(judge(entry), { kind: "judge", tone: "wait", text: "judge cannot tell: it is fast" });
  assert.deepEqual(judge({ verdict: "revise", requirements }), { kind: "judge", tone: "wait", text: "judge wants changes: a date, and 1 more" });
  assert.deepEqual(judge({ verdict: "pass", requirements: requirements.slice(0, 1) }), { kind: "judge", tone: "pass", text: "judge passed it: 1 of 1 requirement met" });
  assert.equal(judge({ verdict: "pass" }).text, "judge passed it");
});

test("a verdict's notes do not say again what its list shows", () => {
  const notes = "Not met: a date (nowhere)\nCannot tell: it is fast\n\nAdd the date.";
  const requirements = [{ state: "not_met", what: "a date" }];
  assert.equal(logic.verdictNotes({ notes, requirements }), "Add the date.");
  assert.equal(logic.verdictNotes({ notes }), notes, "without a list the notes are all there is");
  assert.equal(logic.verdictNotes({}), "");
});

// ------------------------------------------------------------------ the token

test("the token is read from the fragment", () => {
  assert.equal(tokenFromHash("#token=abc_DEF-123"), "abc_DEF-123");
  assert.equal(tokenFromHash("token=abc"), "abc");
  assert.equal(tokenFromHash("#token=a%2Fb"), "a/b");
  assert.equal(tokenFromHash("#view=inbox&token=xyz"), "xyz");
});

test("no token means an empty string", () => {
  for (const hash of ["", "#", "#token=", "#tok=abc", "#other=1", undefined, null]) {
    assert.equal(tokenFromHash(hash), "", String(hash));
  }
});

// ---------------------------------------------------------------- the stream

function sse(seq, type, data) {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, type, data })}\n\n`;
}

test("a stream in one piece gives each event, and skips comments", () => {
  const splitter = new EventStreamSplitter();
  const got = splitter.push(": connected\n\n" + sse(1, "session.message", { text: "hi" }) + ": keepalive\n\n");
  assert.equal(got.length, 1);
  assert.equal(got[0].id, "1");
  assert.equal(got[0].event, "session.message");
  assert.equal(eventFromMessage(got[0]).data.text, "hi");
});

test("events cut at every possible place come out whole and in order", () => {
  const whole = sse(1, "a.b", { text: "one" }) + sse(2, "a.b", { text: "two\nlines" }) + sse(3, "c.d", {});
  for (let cut = 0; cut <= whole.length; cut += 1) {
    const splitter = new EventStreamSplitter();
    const got = [...splitter.push(whole.slice(0, cut)), ...splitter.push(whole.slice(cut))];
    assert.deepEqual(
      got.map((message) => eventFromMessage(message).seq),
      [1, 2, 3],
      `cut at ${cut}`,
    );
    assert.equal(eventFromMessage(got[1]).data.text, "two\nlines");
  }
});

test("bytes cut inside a character and a CRLF cut in two still decode", () => {
  const bytes = new TextEncoder().encode('data: {"seq":1,"type":"x","data":{"text":"naïve ✓"}}\r\n\r\n');
  for (let cut = 1; cut < bytes.length; cut += 1) {
    const splitter = new EventStreamSplitter();
    const got = [...splitter.push(bytes.slice(0, cut)), ...splitter.push(bytes.slice(cut))];
    assert.equal(got.length, 1, `cut at ${cut}`);
    assert.equal(eventFromMessage(got[0]).data.text, "naïve ✓");
  }
});

test("several data lines join with a newline, and a bad payload is no event", () => {
  const splitter = new EventStreamSplitter();
  const [message] = splitter.push("data: a\ndata: b\n\n");
  assert.equal(message.data, "a\nb");
  assert.equal(eventFromMessage(message), null);
  assert.equal(eventFromMessage({ data: '{"no":"type"}' }), null);
});

test("a CRLF cut between its two halves does not end an event early", () => {
  const whole = "data: a\r\ndata: b\r\n\r\n";
  for (let cut = 0; cut <= whole.length; cut += 1) {
    const splitter = new EventStreamSplitter();
    const got = [...splitter.push(whole.slice(0, cut)), ...splitter.push(whole.slice(cut))];
    assert.deepEqual(
      got.map((message) => message.data),
      ["a\nb"],
      `cut at ${cut}`,
    );
  }
});

// ---------------------------------------------------------------------- diffs

const PATCH = [
  "diff --git a/x.txt b/x.txt",
  "index 1111111..2222222 100644",
  "--- a/x.txt",
  "+++ b/x.txt",
  "@@ -1,4 +1,4 @@",
  " keep",
  "--- old dashes",
  "+++ new pluses",
  " also kept",
  "-gone",
  "+new",
  "\\ No newline at end of file",
  "diff --git a/y.txt b/y.txt",
  "new file mode 100644",
  "--- /dev/null",
  "+++ b/y.txt",
  "@@ -0,0 +1 @@",
  "+hello",
  "",
].join("\n");

test("diff lines are classed added, removed, context, header, hunk and note", () => {
  const kinds = classifyDiff(PATCH).map((line) => line.kind);
  assert.deepEqual(kinds, [
    "header",
    "header",
    "header",
    "header",
    "hunk",
    "context",
    "removed",
    "added",
    "context",
    "removed",
    "added",
    "note",
    "header",
    "header",
    "header",
    "header",
    "hunk",
    "added",
  ]);
});

test("a +++ or --- line inside a hunk is a change, and outside one a header", () => {
  const lines = classifyDiff(PATCH);
  const byText = (text) => lines.filter((line) => line.text === text).map((line) => line.kind);
  assert.deepEqual(byText("--- old dashes"), ["removed"]);
  assert.deepEqual(byText("+++ new pluses"), ["added"]);
  assert.deepEqual(byText("--- a/x.txt"), ["header"]);
  assert.deepEqual(byText("+++ b/y.txt"), ["header"]);
  assert.deepEqual(byText("--- /dev/null"), ["header"]);
});

test("an empty or missing patch has no lines, and text is kept as it is", () => {
  assert.deepEqual(classifyDiff(""), []);
  assert.deepEqual(classifyDiff(null), []);
  const [line] = classifyDiff("+<script>alert(1)</script>");
  assert.equal(line.text, "+<script>alert(1)</script>");
});

// ---------------------------------------------------------------------- inbox

const names = (item) => inboxActions(item).map((button) => button.label);

test("a refusal with a rule can be approved, also for the folder", () => {
  const item = {
    kind: "permission",
    status: "open",
    data: { denials: [{ tool_name: "Bash", rule: "Bash(make)" }], can_continue: true },
  };
  assert.deepEqual(names(item), ["Approve", "Approve for this folder", "Deny", "Dismiss"]);
  const always = inboxActions(item).find((button) => button.always);
  assert.equal(always.decision, "approve");
});

test("a refusal with no rule, or an agent that cannot resume, cannot be approved", () => {
  const ruleless = { kind: "permission", status: "open", data: { denials: [{ rule: null, why_not: "protected" }] } };
  assert.deepEqual(names(ruleless), ["Deny", "Dismiss"]);
  const noResume = {
    kind: "permission",
    status: "open",
    data: { denials: [{ rule: "Bash(x)" }], can_continue: false },
  };
  assert.deepEqual(names(noResume), ["Deny", "Dismiss"]);
});

test("a review gets the diff, accept and send back with a note", () => {
  const item = { kind: "review", status: "open", data: { tree: "abc" } };
  assert.deepEqual(names(item), ["View diff", "Accept", "Send back"]);
  assert.equal(inboxActions(item)[2].note, "required");
  assert.equal(inboxActions(item)[1].decision, "approve");
  assert.deepEqual(names({ kind: "review", status: "open", data: {} }), ["Accept", "Send back"]);
});

test("a plan starts the worker only when there is a plan to start from", () => {
  assert.deepEqual(names({ kind: "plan", status: "open", data: { can_start: true } }), [
    "Start the worker",
    "Send back",
    "Deny",
  ]);
  assert.deepEqual(names({ kind: "plan", status: "open", data: { can_start: false } }), ["Send back", "Deny"]);
});

test("a question is answered with A or dismissed with X", () => {
  const item = { kind: "question", status: "open", data: { asks: "Which one?", said: "Two ways. Which one?" } };
  assert.deepEqual(names(item), ["Answer", "Dismiss"]);
  assert.deepEqual(inboxActions(item).map((button) => [button.decision, button.note]), [["send_back", "required"], ["dismiss", undefined]]);
  assert.deepEqual(logic.actionKeys(item), ["A", "X"]);
  assert.equal(logic.kindWord(item), "Question");
  assert.equal(logic.queueMark(item), "wait");
  // An agent that cannot be resumed cannot hear an answer.
  assert.deepEqual(names({ ...item, data: { asks: "Which one?", can_continue: false } }), ["Dismiss"]);
  assert.equal(logic.waitKindCells({ kind: "question", decided: 1, median_seconds: 60, seconds: 60 })[0], "Questions");
  // A run that changed files as well says so on its review.
  const [, chip] = logic.reviewFacts({ files: 1, asks: "Which one?" });
  assert.deepEqual([chip.text, chip.tone], ["asks you: Which one?", "wait"]);
});

test("a quiet run is stopped with D or left to go on with X", () => {
  const item = { kind: "quiet", status: "open", data: { harness: "claude", open_calls: [] } };
  assert.deepEqual(names(item), ["Stop the run", "Keep waiting"]);
  assert.deepEqual(
    inboxActions(item).map((button) => button.decision),
    ["deny", "dismiss"],
  );
  assert.deepEqual(logic.actionKeys(item), ["D", "X"]);
  assert.equal(logic.kindWord(item), "Quiet");
  assert.equal(logic.queueMark(item), "wait");
});

test("failed and interrupted items get what the API offers, and resolved items nothing", () => {
  assert.deepEqual(names({ kind: "failed", status: "open", data: {} }), ["Deny", "Dismiss"]);
  assert.deepEqual(names({ kind: "interrupted", status: "open", data: {} }), ["Resume", "Deny", "Dismiss"]);
  assert.deepEqual(names({ kind: "review", status: "resolved", data: { tree: "x" } }), []);
});

// ------------------------------------------------------------------ the rest

test("events become lines of a fixed kind", () => {
  assert.deepEqual(eventLine({ type: "session.tool_call", data: { name: "Read", input: {} } }), {
    kind: "tool",
    text: "> Read  {}",
  });
  assert.equal(eventLine({ type: "session.permission_denied", data: { tool_name: "Bash", input: {}, rule: "Bash(x)" } }).kind, "refused");
  assert.equal(eventLine({ type: "session.tool_result", data: { is_error: false } }), null);
  assert.equal(eventLine({ type: "something.new", data: {} }), null);
  // A model call (session.usage) is not a line on the page.
  assert.equal(eventLine({ type: "session.usage", data: { call: 1, model: "m", cost_usd: 0.1 } }), null);
});

test("the page warns only about limits that are not plain allowed, until their window resets", () => {
  const now = Date.parse("2026-01-06T22:00:00Z");
  const claude = { harness: "claude", status: "allowed_warning", utilization: 0.9, window: "five_hour", resets_at: "2026-01-06T23:00:00Z" };
  const when = logic.clockTime(new Date("2026-01-06T23:00:00Z"));
  const line = `Claude's plan: 90% of the 5-hour window used, resets ${when}`;
  assert.deepEqual(healthWarnings({ limits: { claude, codex: { status: "allowed" } } }, now), [{ text: line, limit: true }]);
  assert.deepEqual(healthWarnings({ limits: { claude } }, now + 3600000), []);
  // In a run's own history the line stays, whatever the time is now.
  assert.equal(eventLine({ type: "harness.limits", data: claude }).text, line);
  assert.equal(logic.limitsLine({ ...claude, status: "rejected", window: "seven_day" }), `Claude's plan: the weekly window is used up, resets ${when}`);
  assert.equal(logic.limitsLine({ harness: "new", status: "allowed_warning" }, now), "new's plan: the current window is nearly used up");
  assert.equal(logic.limitsLine({ harness: "new", status: "odd", window: "month" }, now), "new's plan: odd (month window)");
});

test("a log that cannot be written leads the warnings and says what follows", () => {
  const limits = { claude: { harness: "claude", status: "rejected" } };
  const said = "Elamness could not write its log: database or disk is full (/x)";
  const [first, second] = healthWarnings({ log_error: said, limits });
  assert.equal(first.text, said + ". Nothing new starts until it can, and what runs is stopped.");
  assert.ok(!first.limit && second.limit);
  assert.deepEqual(healthWarnings({ log_error: null, limits: {} }), []);
});

test("a new run posts what elam run posts", () => {
  const body = runBody({
    harness: "claude",
    model: "",
    place: "folder",
    cwd: "/home/me/code/x",
    prompt: "do it",
    allow: "Bash(npm test)\n\n Edit(src/**) \n",
    grants: ["ssh"],
    judge: { harness: "codex", model: "m", sendBacks: "1" },
    plan: { on: true, planner: {}, judge: {} },
  });
  assert.deepEqual(body, {
    harness: "claude",
    prompt: "do it",
    model: null,
    allow_tools: ["Bash(npm test)", "Edit(src/**)"],
    env: ["SSH_AUTH_SOCK"],
    default_rules: true,
    judge: { harness: "codex", model: "m", send_backs: 1 },
    plan: {
      planner: { harness: "codex", model: "m" },
      judge: { harness: "claude", model: null },
      start: "auto",
    },
    cwd: "/home/me/code/x",
  });
});

test("a new run refuses what elam run refuses", () => {
  const base = { harness: "mock", prompt: "p", place: "folder", cwd: "/w" };
  assert.throws(() => runBody({ ...base, cwd: "relative/path" }), /full path/);
  assert.throws(() => runBody({ ...base, plan: { on: true } }), /planner/);
  assert.throws(() => runBody({ ...base, judge: { sendBacks: "2" } }), /need a judge/);
  assert.throws(() => runBody({ ...base, prompt: "  " }), /prompt/);
  assert.throws(() => runBody({ ...base, place: "workspace" }), /workspace/);
  const inWorkspace = runBody({ ...base, place: "workspace", workspaceId: "ws_1", defaultRules: false });
  assert.equal(inWorkspace.workspace_id, "ws_1");
  assert.equal(inWorkspace.default_rules, false);
  assert.equal("cwd" in inWorkspace, false);
});

test("a query string leaves out empty values and encodes the rest", () => {
  assert.equal(query({ after: 0, session_id: "ses_1", types: "" }), "?after=0&session_id=ses_1");
  assert.equal(query({ scope: "a b&c" }), "?scope=a%20b%26c");
  assert.equal(query({}), "");
});

// ------------------------------------------------------------- visible text

test("new lines and tabs stay, carriage returns become new lines", () => {
  assert.equal(visible("a\tb\nc"), "a\tb\nc");
  assert.equal(visible("one\r\ntwo\rthree\r"), "one\ntwo\nthree\n");
});

test("C0 controls and DEL are shown in caret notation", () => {
  assert.equal(visible("\x1b[2J\x07\x7f\0"), "^[[2J^G^?^@");
  for (let code = 0; code < 0x20; code += 1) {
    if (code === 9 || code === 10 || code === 13) continue;
    assert.equal(visible(String.fromCharCode(code)), "^" + String.fromCharCode(code + 0x40), String(code));
  }
});

test("C1 controls, line separators and format characters are shown by code point", () => {
  for (let code = 0x80; code < 0xa0; code += 1) {
    assert.equal(visible(String.fromCharCode(code)), "<U+00" + code.toString(16).toUpperCase() + ">");
  }
  assert.equal(visible("a\u2028b\u2029c"), "a<U+2028>b<U+2029>c");
  const cases = {
    "\u202E": "<U+202E>",
    "\u202A": "<U+202A>",
    "\u2066": "<U+2066>",
    "\u2069": "<U+2069>",
    "\u200E": "<U+200E>",
    "\u200B": "<U+200B>",
    "\uFEFF": "<U+FEFF>",
    "\u{E0001}": "<U+E0001>",
    "\u{E0041}": "<U+E0041>",
    "\u{E007F}": "<U+E007F>",
  };
  for (const [char, shown] of Object.entries(cases)) assert.equal(visible("x" + char + "y"), "x" + shown + "y");
});

test("the joiners, ordinary text in any language and emoji pass unchanged", () => {
  const text = [
    "plain ASCII ~!@#$%^&*()_+{}|:<>?",
    "caf\u00E9 \u00FCber \u0141\u00F3d\u017A",
    "\u4E16\u754C \u3053\u3093\u306B\u3061\u306F \uD55C\uAD6D\uC5B4",
    "\u0645\u0631\u062D\u0628\u0627 \u05E9\u05DC\u05D5\u05DD",
    "\u041F\u0440\u0438\u0432\u0435\u0442 \u0915\u094D\u200C\u0937",
    "\u{1F600} \u{1F44D}\u{1F3FD} \u{1F1FA}\u{1F1F8} 1\uFE0F\u20E3",
    "\u{1F468}\u200D\u{1F469}\u200D\u{1F467} \u{1F3F3}\uFE0F\u200D\u{1F308}",
  ].join("\n");
  assert.equal(visible(text), text);
});

test("a lone surrogate is shown, and a pair is one character", () => {
  assert.equal(visible("a\uD800b\uDFFFc"), "a<U+D800>b<U+DFFF>c");
  assert.equal(visible("\u{E0041}"), "<U+E0041>", "a tag character is one code point");
});

test("showing twice changes nothing, and anything becomes a string", () => {
  const once = visible("\x1b[1m\x9b\u202E\u{E0041}\x7f\uD800\r\n\u4E16\u200D");
  assert.equal(visible(once), once);
  assert.equal(visible(42), "42");
  assert.equal(visible(null), "null");
});

test("short shows what a split would fold into a space", () => {
  assert.equal(short("a\u2028b\uFEFFc\x0Cd"), "a<U+2028>b<U+FEFF>c^Ld");
});

// ------------------------------------------------------------------- checks

test("a check's end reads as elam says it, and its output stays text", () => {
  assert.equal(checkWords({ result: "pass", seconds: 1.25, next: "review" }), "passed (exit 0, 1.3 s); over to you");
  assert.equal(
    checkWords({ result: "fail", exit_code: 3, number: 0.5, unsandboxed: true, next: "sent_back" }),
    "failed (exit 3, number 0.5) (no sandbox); sent back to the worker",
  );
  assert.equal(checkWords({ result: "tampered", appeared: [".envrc"] }), "a protected path appeared: .envrc");
  assert.equal(checkWords({ result: null }), "running");
  assert.equal(
    checkWords({ result: "fail", exit_code: 1, next: "permission" }),
    "failed (exit 1); over to you, with the refused calls",
  );
  const bad = "\x1b]0;owned\x07 \u202erev \u{e0041}";
  const found = eventLine({ type: "check.finished", data: { result: "fail", exit_code: 1, output: bad + "\n" } });
  assert.equal(found.kind, "verdict");
  assert.ok(found.text.endsWith(bad), "the page shows it through visible, as a text node");
  const started = eventLine({ type: "check.started", data: { command: "pytest -q", round: 0, unsandboxed: true } });
  assert.equal(started.text, "check  pytest -q  (round 1, no sandbox, as asked)");
});

// ------------------------------------------------------------------ scorecard

test("the scorecard counts out of a total and says - when there is nothing", () => {
  assert.equal(outOf(3, 4), "3 of 4");
  assert.equal(outOf(0, 4), "0 of 4");
  assert.equal(outOf(0, 0), "-");
  assert.equal(costWords({ cost_usd: null, cost_runs: 0 }, 2), "-");
  assert.equal(costWords({ cost_usd: 0.1, cost_runs: 2 }, 2), "$0.1000");
  assert.equal(costWords({ cost_usd: 0.1, cost_runs: 1 }, 2), "$0.1000 (1 of 2 runs)");
  assert.equal(durationWords(0, 0), "-");
  assert.equal(durationWords(7.4, 1), "7s");
  assert.equal(durationWords(95, 2), "1m 35s");
  assert.equal(durationWords(3725, 2), "1h 02m");
  assert.equal(planningLine(null), null);
  assert.equal(planningLine({ sessions: 1, cost_usd: null, cost_runs: 0 }), null);
  const none = {
    harness: "mock", model: null, conversations: 1, runs: 1, open: 1, closed: 0, accepted: 0,
    accepted_first_time: 0, sent_back: 0, checked: 0, check_passed_first: 0, check_passed_later: 0,
    check_not_passed: 0, refused: 0, cost_usd: null, cost_runs: 0, seconds: 0, timed_runs: 0,
  };
  assert.deepEqual(scoreAgentCells(none), ["mock", "1", "1", "1", "0", "-", "-", "0", "-", "-", "-", "0", "-", "-"]);
  const judge = { harness: "mock", model: "j", verdicts: 2, unread: 1, shown: 0, decided: 0, agreed: 0, sessions: 3, cost_usd: 0.02, cost_runs: 3 };
  assert.deepEqual(scoreJudgeCells(judge), ["mock/j", "2 (+1 unreadable)", "0", "-", "$0.0200"]);
});

// --------------------------------------------------------------------- tasks

const ROW = {
  number: 2,
  harness: "mock",
  model: "m \u202E",
  state: "to review",
  check: { result: "pass", number: 0.5 },
  judge: "pass",
  send_backs: 1,
  files: 3,
  added: 10,
  deleted: 2,
  refused: 1,
  cost_usd: 0.25,
  seconds: 75,
  item: { id: "inb_r", kind: "review" },
};

test("an attempt's row says what elam task show says", () => {
  assert.deepEqual(taskCells(ROW), [
    "2",
    "mock/m \u202E",
    "to review",
    "pass (0.5)",
    "pass",
    "1",
    "3 +10 -2",
    "1",
    "$0.2500",
    "1m 15s",
    "review inb_r",
  ]);
  assert.equal(taskCells({ ...ROW, requirements: { total: 5, met: 4, not_met: 0, unclear: 1 } })[4], "pass (4 of 5 met)");
  const nothing = taskCells({ number: 1, harness: "mock", model: null, state: "working" });
  assert.deepEqual(nothing, ["1", "mock", "working", "-", "-", "0", "-", "0", "-", "-", "-"]);
});

test("a task item is settled only through its task: one accept per attempt with a review", () => {
  const failed = { number: 1, item: { id: "inb_f", kind: "failed" } };
  const item = { kind: "task", status: "open", data: { task_id: "tsk_1", attempts: [failed, ROW] } };
  assert.deepEqual(
    inboxActions(item).map((b) => [b.action, b.verb, b.attempt, b.label]),
    [
      ["task", "accept", 2, "Accept attempt 2"],
      ["task", "cancel", undefined, "Choose none"],
    ],
  );
  assert.ok(inboxActions(item).every((b) => b.decision === undefined), "never a resolve");
  assert.deepEqual(taskActions("tsk_1", [ROW], "closed"), []);
  assert.deepEqual(inboxActions({ ...item, status: "resolved" }), []);
});

test("a task's status in words", () => {
  assert.equal(taskStatus({ status: "running", settled: false }), "working");
  assert.equal(taskStatus({ status: "settled", settled: true }), "settled");
  assert.equal(taskStatus({ status: "closed", outcome: "accepted", chosen: 2 }), "closed: attempt 2 accepted");
  assert.equal(taskStatus({ status: "closed", outcome: "cancelled" }), "closed: cancelled");
});

// ------------------------------------------------------------------- landings

test("a landing item can only be dismissed", () => {
  const item = { kind: "landing", status: "open", data: { landing_id: "lnd_1", can_continue: true, tree: "abc" } };
  assert.deepEqual(names(item), ["Dismiss"]);
  assert.equal(inboxActions(item)[0].decision, "dismiss");
  assert.deepEqual(names({ ...item, status: "resolved" }), []);
});

test("a conversation's latest landing is one line", () => {
  assert.equal(landingLine(null), "");
  assert.equal(
    landingLine({ id: "lnd_1", status: "landed", onto: "main", merged: false, tip_after: "0123456789abcdef" }),
    "Latest landing lnd_1: landed, onto main (a fast-forward to 0123456789ab)",
  );
  assert.equal(
    landingLine({ id: "lnd_2", status: "landed", onto: "main", merged: true, tip_after: "fedcba" }),
    "Latest landing lnd_2: landed, onto main (a merge to fedcba)",
  );
  assert.equal(landingLine({ id: "lnd_3", status: "queued", onto: "dev", why: null }), "Latest landing lnd_3: queued, onto dev");
  assert.equal(
    landingLine({ id: "lnd_4", status: "conflict", onto: "main", why: "merging into main conflicts in 1 path" }),
    "Latest landing lnd_4: conflict, onto main: merging into main conflicts in 1 path",
  );
});

test("usage rows carry a level, the percent and how old the reading is", () => {
  const now = Date.parse("2026-11-22T17:30:00Z");
  const rows = logic.usageRows(
    [
      {
        harness: "codex",
        read_at: "2026-11-22T17:15:00Z",
        windows: [
          { name: "5-hour", used: 0.07, resets_at: "2026-11-22T22:10:00Z" },
          { name: "Weekly", used: 0.93 },
        ],
      },
      { harness: "<b>odd</b>", windows: [{ name: "x", used: 7 }] },
    ],
    now,
  );
  assert.deepEqual(
    rows.map((row) => [row.agent, row.name, row.percent, row.level, row.readAgo]),
    [
      ["Codex", "5-hour", 7, "ok", "15m"],
      ["Codex", "Weekly", 93, "critical", "15m"],
      ["<b>odd</b>", "x", 100, "critical", "?"],
    ],
  );
  assert.equal(rows[0].resets, "resets in 4h 40m");
  assert.equal(rows[1].resets, "");
  assert.deepEqual(logic.usageRows(null), []);
});

test("a judge joins the lane of the run it judged, and an open item marks the lane", () => {
  const sessions = [
    { id: "w1", root_id: "w1", role: "worker", status: "finished", harness: "codex", prompt: "do it",
      created_at: "2026-11-22T17:10:00Z", finished_at: "2026-11-22T17:12:00Z" },
    { id: "j1", root_id: "j1", role: "judge", judges: "w1", status: "finished", harness: "claude",
      created_at: "2026-11-22T17:12:00Z", finished_at: "2026-11-22T17:13:00Z" },
    { id: "w2", root_id: "w1", role: "worker", status: "finished", sent_back_by: "judge",
      created_at: "2026-11-22T17:13:00Z", finished_at: "2026-11-22T17:20:00Z" },
    { id: "r1", root_id: "r1", role: "worker", status: "running", harness: "claude",
      created_at: "2026-11-22T17:25:00Z" },
  ];
  const now = Date.parse("2026-11-22T17:30:00Z");
  const review = {
    id: "inb_1",
    kind: "review",
    status: "open",
    session_id: "w2",
    opened_at: "2026-11-22T17:20:00Z",
    data: { check: { result: "pass" }, verdicts: [{ verdict: "pass" }, { verdict: "revise" }] },
  };
  const [running, judged] = logic.lanes(sessions, [review], now);
  assert.deepEqual(
    judged.segments.map((part) => [part.kind, part.state, part.grow]),
    [["agent", "done", 3], ["judge", "done", 3], ["agent", "done", 4]],
  );
  assert.equal(judged.outcome, "needs-you");
  assert.equal(logic.laneWords(judged), "Needs you, round 2");
  assert.equal(judged.detail, "check passed, judge wants changes");
  const [, accepted] = logic.lanes(sessions, [{ ...review, status: "resolved", decision: "approve" }], now);
  assert.equal(accepted.outcome, "accepted");
  assert.equal(logic.laneWords(accepted), "Accepted");
  const [, plain] = logic.lanes(sessions, [], now);
  assert.equal(logic.laneWords(plain), "Finished");
  assert.equal(plain.detail, "");
  assert.equal(running.outcome, "running");
  assert.deepEqual(running.segments.map((part) => part.state), ["active"]);
  assert.equal(logic.isToday("2026-11-22T17:10:00Z", now), true);
  assert.equal(logic.isToday("2026-11-20T17:10:00Z", now), false);
});

test("a run can carry a check, as elam run --check sends it", () => {
  const form = { harness: "codex", prompt: "do it", cwd: "/work/repo", allow: "workspace-write" };
  assert.equal("check" in logic.runBody(form), false);
  assert.deepEqual(logic.runBody({ ...form, check: { command: " make test ", sendBacks: "1" } }).check, {
    command: "make test",
    send_backs: 1,
  });
  assert.deepEqual(logic.runBody({ ...form, check: { command: "make test", sendBacks: "" } }).check, { command: "make test" });
  assert.throws(() => logic.runBody({ ...form, check: { command: "", sendBacks: "2" } }), /need its command/);
});

test("a review whose judge asked for changes can go back with the judge's notes", () => {
  const item = (verdicts) => ({ kind: "review", status: "open", data: { tree: "t", verdicts } });
  const last = (found) => found[found.length - 1];
  const asked = logic.inboxActions(item([{ verdict: "pass", notes: "fine" }, { verdict: "revise", notes: " fix the tie wording " }]));
  assert.equal(last(asked).label, "Send back with the judge's notes");
  assert.equal(last(asked).decision, "send_back");
  assert.equal(last(asked).judgeNotes, "fix the tie wording");
  for (const verdicts of [[], [{ verdict: "pass", notes: "fine" }], [{ verdict: "none", notes: "x" }], [{ verdict: "revise", notes: "" }]]) {
    assert.equal(last(logic.inboxActions(item(verdicts))).label, "Send back");
  }
  assert.equal(logic.judgeNotes(null), "");
});

test("usage rows carry what a ring needs: a short name, a title and whether the reading is old", () => {
  const now = Date.parse("2026-11-22T17:30:00Z");
  const [fresh, old] = logic.usageRows(
    [
      { harness: "codex", read_at: "2026-11-22T17:15:00Z", windows: [{ name: "5-hour", used: 0.14, resets_at: "2026-11-22T22:10:00Z" }] },
      { harness: "claude", read_at: "2026-11-22T12:00:00Z", windows: [{ name: "Weekly", used: 0.78 }] },
    ],
    now,
  );
  assert.deepEqual([fresh.short, fresh.percent, fresh.stale], ["5h", 14, false]);
  assert.equal(fresh.title, "Codex, 5-hour: 14% used, resets in 4h 40m, read 15m ago");
  assert.deepEqual([old.short, old.level, old.stale], ["week", "warn", true]);
});

test("run cost accounts for every query including unknown and cached-input usage", () => {
  const codex = { id: "w", harness: "codex", model: "m", status: "finished",
    usage: {input_tokens: 1000, cached_input_tokens: 400, output_tokens: 50, reasoning_output_tokens: 20} };
  const rates = new Map([["model:m", {input: 2, cached: 1, output: 10}]]);
  assert.equal(logic.agentQueryCost(codex, rates).usd, 0.0021);
  assert.match(logic.agentRunCost([codex, {cost_run_usd: 0.01}, {}], rates), /0\.0121 estimated, 2 of 3 queries priced/);
  assert.equal(logic.agentQueryCost({cost_run_usd: 0}).source, "reported");
  // After a resume the agent's total covers the earlier queries too, so it is never this
  // query's cost: only `cost_run_usd` is.
  const resumed = { harness: "claude", status: "finished", cost_usd: 0.5, cost_run_usd: null };
  assert.equal(logic.agentQueryCost(resumed).source, "unreported");
  assert.equal(logic.agentQueryCost({ ...resumed, cost_run_usd: 0.2 }).usd, 0.2);
  assert.equal(logic.agentQueryCost({...codex, model: "other"}, rates).usd, null);
  // Elamness's own estimate of each call comes first; typed rates are for a run it could
  // not price, such as one with a call whose model is on no list.
  const listed = { ...codex, calls: 2, calls_unpriced: 0, cost_estimate_usd: 0.0056 };
  assert.deepEqual(logic.agentQueryCost(listed, rates), { usd: 0.0056, source: "estimated", listed: true });
  assert.equal(logic.agentQueryCost({ ...listed, calls_unpriced: 1, cost_estimate_usd: null }, rates).usd, 0.0021);
});

test("benchmark receipts distinguish reuse, unpriced retries, free calls and simulation", () => {
  const base = {model: "m", dataset: "math", item_id: "a", mode: "live", cached: false, prompt_tokens: 1000, completion_tokens: 10};
  const parse = (...rows) => logic.parseBenchmarkRecords(rows.map(row => JSON.stringify({...base, ...row})).join("\n"));
  const result = logic.benchmarkCosts(parse({cached:true}, {item_id:"b",cost_usd:0}, {item_id:"c",attempts:2}), {m:{input:2,output:10}});
  assert.equal(result.totalUsd, 0.0042);
  assert.equal(result.incrementalUsd, 0.0021);
  assert.equal(result.complete, false);
  assert.equal(result.incrementalComplete, false);
  assert.equal(result.rows[0].source, "estimated");
  const free = logic.benchmarkCosts(parse({cost_usd:0}));
  assert.equal(free.complete,true);
  assert.equal(free.totalUsd,0);
  assert.equal(logic.benchmarkCosts(parse({})).totalUsd,null);
  assert.equal(logic.benchmarkCosts(parse({mode:"offline",cost_usd:1})).incrementalUsd,0);
  assert.throws(() => parse({},{}), /duplicate/);
  assert.throws(() => parse({},{mode:"offline",item_id:"b"}), /one run/);
});

test("footer keeps both providers visible when a reading is missing, and preserves a true zero", () => {
  assert.deepEqual(logic.usageGroups(null), [{name: "Codex", rows: [], blocked: ""}, {name: "Claude", rows: [], blocked: ""}]);
  const [codex, claude] = logic.usageGroups([
    {harness:"claude",windows:[{name:"Weekly",used:null},{name:"5-hour",used:0}]},
  ]);
  assert.equal(codex.rows.length, 0);
  assert.deepEqual(claude.rows.map(row => [row.short, row.percent]), [["5h", 0]]);
});

// ------------------------------------------------------- evals and insights

test("an agent's lead row says what you accepted and what an accepted change cost", async () => {
  const { evalAgent, notPassedWords, percent } = logic;
  const row = { harness: "codex", model: "g", accepted: 3, closed: 4, accepted_first_time: 2, check_passed_first: 1, checked: 4, sent_back: 2, cost_usd: 1.5, cost_runs: 5, runs: 6, seconds: 600, timed_runs: 6, open: 1, not_started: 2, conversations: 5 };
  const found = evalAgent(row);
  assert.deepEqual(found.accepted, { words: "3 of 4", percent: 75 });
  assert.deepEqual(found.firstTime, { words: "2 of 3", percent: 67 });
  assert.equal(found.costEach, "at least $0.50", "one run reported no cost");
  assert.equal(found.timeEach, "3m 20s");
  assert.equal(found.notStarted, 2);
  const none = evalAgent({ harness: "mock", accepted: 0, closed: 0, accepted_first_time: 0, check_passed_first: 0, checked: 0, sent_back: 0, cost_usd: null, runs: 1, seconds: 0, timed_runs: 0, open: 1, conversations: 1 });
  assert.deepEqual([none.accepted.percent, none.costEach, none.timeEach], [null, "-", "-"]);
  assert.equal(percent(5, 3), 100);
  assert.equal(notPassedWords({ check_not_passed: 3, checked: 4, check_no_result: 1, check_pending: 1 }), "3 of 4 (1 no result, 1 running)");
  assert.equal(notPassedWords({ check_not_passed: 1, checked: 4 }), "1 of 4");
});

test("tasks become a grid with one column per agent, and pairs a row of counts", async () => {
  const { taskGrid, pairCells, taskAgentCells, gradedTaskAgents } = logic;
  const tasks = [
    { id: "t1", prompt: "first", attempts: [{ harness: "b", model: "y", outcome: "failed" }] },
    { id: "t2", prompt: "", attempts: [
      { harness: "a", model: "x", outcome: "solved", first_try: false, chosen: true },
      { harness: "a", model: "x", outcome: "failed" },
      { harness: "b", model: "y", outcome: "not_started" },
    ] },
  ];
  const grid = taskGrid(tasks, 1);
  assert.deepEqual(grid.agents, ["a/x", "b/y"]);
  assert.equal(grid.more, 1);
  assert.deepEqual(grid.rows, [{ id: "t2", prompt: "t2", cells: [{ words: "solved after a send-back, kept", kind: "solved" }, { words: "not started", kind: "not_started" }] }]);
  assert.deepEqual(taskGrid(tasks).rows[1].cells, [null, { words: "failed", kind: "failed" }]);
  const pair = { a: { harness: "a", model: "x" }, b: { harness: "b" }, tasks: 5, both: 2, a_only: 1, b_only: 0, neither: 0, no_result: 1, pending: 1, chose_a: 0, chose_b: 2 };
  assert.deepEqual(pairCells(pair), ["a/x", "b", "5", "2", "1", "0", "0", "2", "A 0, B 2"]);
  assert.equal(pairCells({ ...pair, both: 0 })[8], "-");
  const agent = { harness: "a", model: "x", scheduled: 4, solved: 2, solved_first_try: 1, failed: 1, no_result: 0, not_started: 1, pending: 0, ungraded: 0 };
  assert.deepEqual(taskAgentCells(agent), ["a/x", "4", "2 of 4", "1 of 2", "1", "0", "0", "1", "0"]);
  assert.deepEqual(gradedTaskAgents([agent, { ...agent, scheduled: 2, ungraded: 2 }]), [agent]);
});

test("insights say how long work waited, how checks failed and what was spent", async () => {
  const { waitingParts, waitKindCells, checkFailureWords, spendCells, spendTotal } = logic;
  const waiting = waitingParts({ decided: 2, seconds: 300, agent_seconds: 900, agent_runs: 3, median_seconds: 150, longest_seconds: 200, open: 1, oldest_open_seconds: 3700 });
  assert.deepEqual(waiting, { waited: "5m 00s", worked: "15m 00s", percent: 25, median: "2m 30s", longest: "3m 20s", open: 1, oldest: "1h 01m" });
  assert.equal(waitingParts({ decided: 0, seconds: 0, agent_seconds: 0, agent_runs: 0, median_seconds: null, longest_seconds: null, open: 0, oldest_open_seconds: null }).percent, null);
  assert.deepEqual(waitKindCells({ kind: "review", decided: 2, median_seconds: 150, seconds: 300 }), ["Reviews", "2", "2m 30s", "5m 00s"]);
  assert.equal(checkFailureWords({ results: { timeout: 1, fail: 2 } }), "2 failed, 1 timed out");
  assert.equal(checkFailureWords({ results: {} }), "every run passed");
  const rows = [
    { role: "judge", harness: "claude", model: "o", runs: 2, cost_usd: 1, cost_runs: 2, seconds: 60, timed_runs: 2 },
    { role: "worker", harness: "codex", model: null, runs: 3, cost_usd: null, cost_runs: 0, seconds: 30, timed_runs: 3 },
  ];
  assert.deepEqual(spendCells(rows[0]), ["claude/o (judge)", "2", "$1.0000", "1m 00s"]);
  assert.deepEqual(spendCells(rows[1]), ["codex", "3", "-", "30s"]);
  assert.equal(spendTotal(rows), "$1.0000 (2 of 5 runs)");
  assert.equal(spendTotal([rows[1]]), null);
});

test("a running lane says what the agent waits on, how long it has been quiet, and what it repeats", () => {
  const now = Date.parse("2026-12-16T05:30:00Z");
  const run = (extra) => ({
    id: "r1", root_id: "r1", role: "worker", status: "running", harness: "claude",
    created_at: "2026-12-16T05:00:00Z", last_output_at: "2026-12-16T05:29:30Z", open_calls: [], ...extra,
  });
  assert.equal(logic.liveWords(run({}), now), null, "fresh output says nothing");
  assert.equal(logic.liveWords(run({ last_output_at: "2026-12-16T05:22:00Z" }), now), "No output for 8m");
  const calls = [{ id: "c1", name: "Bash", since: "2026-12-16T05:26:00Z" }, { id: "c2", name: "Read", since: "2026-12-16T05:29:00Z" }];
  assert.equal(logic.liveWords(run({ open_calls: calls }), now), "Running Bash and 1 more for 4m");
  assert.equal(logic.liveWords(run({ open_calls: [{ id: "c", name: "Bash", since: "2026-12-16T05:29:40Z" }] }), now), null);
  const flag = { name: "Bash", failed: true, count: 4, input: { command: "npm test" }, first_at: "a", latest_at: "b" };
  assert.equal(logic.repeatWords(flag), "Bash failed 4 times the same way");
  assert.equal(logic.repeatWords({ ...flag, failed: false, count: 10, name: "Read" }), "Read gave the same result 10 times");
  const [lane] = logic.lanes([run({ repeating: [flag], last_output_at: "2026-12-16T05:20:00Z" })], [], now);
  assert.equal(lane.repeating, flag);
  assert.equal(lane.live, "No output for 10m");
  const [done] = logic.lanes([run({ status: "finished", finished_at: "2026-12-16T05:25:00Z", repeating: [flag] })], [], now);
  assert.equal(done.live, null);
  assert.equal(done.repeating, null, "a finished lane keeps its flags on its page, not on Today");
});

test("the run form's evidence is counts of closed work, with a mark only on a clear lead", () => {
  const row = (harness, model, accepted, closed) => ({ harness, model, accepted, closed });
  const card = (...agents) => ({ folders: [{ folder: "/w", agents }] });
  const names = { claude: "Claude", codex: "Codex" };
  assert.equal(logic.agentEvidence(null), "");
  assert.equal(logic.agentEvidence(card(row("claude", "o", 0, 0))), "", "nothing closed, nothing said");
  assert.equal(
    logic.agentEvidence(card(row("codex", "g", 1, 3), row("claude", "o", 3, 4)), names),
    "In this folder: Claude (o) 3 of 4 accepted; Codex (g) 1 of 3 accepted. Most accepted here: Claude (o).",
  );
  assert.equal(
    logic.agentEvidence(card(row("codex", "g", 2, 3), row("claude", "o", 2, 2)), names),
    "In this folder: Codex (g) 2 of 3 accepted; Claude (o) 2 of 2 accepted.",
    "a tie marks no one",
  );
  const many = card(...["a", "b", "c", "d", "e"].map((name, at) => row(name, null, at, 5)));
  assert.equal(
    logic.agentEvidence(many),
    "In this folder: e 4 of 5 accepted; d 3 of 5 accepted; c 2 of 5 accepted; b 1 of 5 accepted, and 1 more. Most accepted here: e.",
  );
});

test("a ring says when its window reset after the reading, how use compares with the clock, and when a spent agent is back", () => {
  const now = Date.parse("2026-12-16T06:00:00Z");
  const reading = (windows, readAt = "2026-12-16T05:50:00Z") => [{ harness: "codex", read_at: readAt, windows }];
  const [reset] = logic.usageRows(reading([{ name: "5-hour", used: 0.95, resets_at: "2026-12-16T04:00:00Z" }], "2026-12-16T03:00:00Z"), now);
  assert.deepEqual([reset.reset, reset.shown, reset.percent, reset.level, reset.stale], [true, "reset", 0, "ok", true]);
  assert.match(reset.title, /reset 2h ago; the 95% reading is from before it/);
  const [ahead] = logic.usageRows(reading([
    { name: "5-hour", used: 0.5, resets_at: "2026-12-16T09:00:00Z", pace: { verdict: "ahead", empty_at: "2026-12-16T07:10:00Z" } },
  ]), now);
  assert.equal(ahead.paced, "ahead of pace, used up in 1h 10m");
  assert.equal(ahead.level, "warn", "ahead of pace warns before 75%");
  assert.match(ahead.title, /50% used, ahead of pace, used up in 1h 10m, resets in 3h 0m/);
  assert.equal(logic.paceWords({ verdict: "on_pace" }), "on pace");
  assert.equal(logic.paceWords({ verdict: "ahead", empty_at: "2026-12-16T05:00:00Z" }, now), "ahead of pace, may be used up already");
  assert.equal(logic.paceWords(null), "");
  const [codex] = logic.usageGroups(reading([
    { name: "5-hour", used: 1, resets_at: "2026-12-16T07:00:00Z", pace: { verdict: "spent" } },
    { name: "Weekly", used: 1, resets_at: "2026-12-18T09:00:00Z", pace: { verdict: "spent" } },
  ]), now);
  assert.equal(codex.blocked, "used up until Weekly resets in 2d 3h", "the later reset of the two");
  const [single] = logic.usageGroups(reading([{ name: "5-hour", used: 1, resets_at: "2026-12-16T07:00:00Z" }]), now);
  assert.equal(single.blocked, "used up, resets in 1h 0m");
});

test("a run its provider stopped can be retried, and says when it retries by itself", () => {
  const now = Date.parse("2026-12-16T20:00:00Z");
  const failure = { class: "limit", code: "rate_limit", status: 429, resets_at: "2026-12-16T21:00:00Z" };
  const held = { status: "open", kind: "failed", data: { failure, harness: "claude", retry: true, retry_at: "2026-12-16T21:01:00Z", retry_when_back: true } };
  assert.deepEqual(names(held), ["Retry now", "Dismiss"]);
  assert.deepEqual(logic.heldNotes("failed", held.data, now), ["Next try in 1h 1m."]);
  assert.deepEqual(logic.heldNotes("failed", held.data, Date.parse("2026-12-16T21:01:30Z")), ["Next try now."]);
  // Its detail already says it goes on once the harness works again: no countdown.
  const back = { ...held.data, failure: { class: "signed_out" }, retry_at: null };
  assert.deepEqual(logic.heldNotes("failed", back, now), []);
  // An ordinary failure, or one that is the run's own, is only recorded.
  assert.deepEqual(names({ status: "open", kind: "failed", data: {} }), ["Deny", "Dismiss"]);
  const full = { status: "open", kind: "failed", data: { failure: { class: "context_full" }, retry: false } };
  assert.deepEqual(names(full), ["Deny", "Dismiss"]);
  assert.deepEqual(logic.heldNotes("failed", full.data, now), []);
});

test("a failed run's line names what stopped it", () => {
  const line = (data) => logic.eventLine({ type: "session.finished", data }).text;
  assert.equal(line({ ok: true, changed_files: null }), "finished  changed files not known");
  assert.equal(line({ ok: true, changed_files: 0 }), "finished  0 changed files");
  assert.equal(line({ ok: false, error: "Not logged in", failure: { class: "no_login" } }), "stopped by the provider: not signed in (Not logged in)");
  assert.equal(line({ ok: false, error: "too long", failure: { class: "context_full" } }), "failed: context full (too long)");
  assert.equal(line({ ok: false, error: "broken" }), "failed: broken");
});

test("evals count what the provider stopped apart, and out of solved", () => {
  const row = { harness: "claude", model: null, scheduled: 4, solved: 2, solved_first_try: 1, failed: 0, no_result: 0, provider: 2, not_started: 0, pending: 0 };
  assert.deepEqual(logic.taskAgentCells(row).slice(1, 7), ["4", "2 of 2", "1 of 2", "0", "0", "2"]);
  assert.equal(logic.TASK_AGENT_HEADERS[6], "Stopped");
  const agent = { harness: "claude", model: null, conversations: 3, runs: 3, open: 0, provider: 1, accepted: 1, closed: 2, accepted_first_time: 1, sent_back: 0, check_passed_first: 0, check_passed_later: 0, checked: 0, check_not_passed: 0, refused: 0, cost_usd: null, cost_runs: 0, seconds: 0, timed_runs: 0 };
  assert.deepEqual(logic.scoreAgentCells(agent).slice(3, 6), ["0", "1", "1 of 2"]);
  assert.equal(logic.SCORE_AGENT_HEADERS[4], "Stopped");
  assert.equal(logic.evalAgent(agent).stopped, 1);
});

test("a held run's card leads with what to do, then when it is tried again", () => {
  const now = Date.parse("2026-12-16T20:00:00Z");
  const base = { failure: { class: "limit" }, harness: "claude", retry: true };
  assert.equal(logic.heldFact({ ...base, retry_at: "2026-12-16T21:01:00Z", retry_when_back: false }, now), "Next try in 1h 1m, a minute after the reset.");
  assert.equal(logic.heldFact({ ...base, retry_at: "2026-12-16T19:59:30Z", retry_when_back: true }, now), "Next try now.");
  assert.equal(
    logic.heldFact({ ...base, failure: { class: "unavailable" }, retry_at: "2026-12-16T20:05:00Z", retry_when_back: true }, now),
    "Next try in 5m, or once a run on claude works again.",
  );
  assert.equal(logic.heldFact({ ...base, failure: { class: "signed_out" }, retry_at: null, retry_when_back: true }, now), "Retries by itself once a run on claude works again.");
  assert.equal(logic.heldFact({ ...base, retry_at: null, retry_when_back: false }, now), "It stopped 3 times in a row: retry it yourself.");
  assert.equal(logic.heldFact({ ...base, failure: { class: "no_model" }, retry: false }, now), null);
  assert.equal(logic.heldFact({ failure: { class: "context_full" }, retry: false }, now), null);
  // A provider's whole error folds away; one short line is shown as it is.
  assert.equal(logic.saidShape("Not logged in · Please run /login"), "line");
  assert.equal(logic.saidShape("unexpected status 401 Unauthorized: " + "x".repeat(120)), "fold");
  assert.equal(logic.saidShape("first\nsecond"), "fold");
  assert.equal(logic.saidShape("  "), null);
});

test("the strip names a sign-in or credits problem only while its item waits", () => {
  const item = (harness, cls, status = "open", opened_at = "2026-12-16T08:00:00Z") => ({
    kind: "failed", status, opened_at, title: `${harness} stopped`,
    data: { harness, failure: { class: cls }, todo: `Sign in to ${harness} again, then retry.` },
  });
  assert.deepEqual(logic.signInProblems([item("claude", "no_login"), item("codex", "limit"), item("codex", "signed_out", "resolved")]), {
    claude: { words: "not signed in", todo: "Sign in to claude again, then retry." },
  });
  const newer = item("claude", "no_credits", "open", "2026-12-16T09:00:00Z");
  assert.equal(logic.signInProblems([newer, item("claude", "signed_out")]).claude.words, "out of credits");
  assert.deepEqual(logic.signInProblems([{ kind: "review", status: "open", data: {} }]), {});
});

test("a run's state is one word and one dot, and a stopped run is not a failed one", () => {
  const state = (status, failure) => logic.runState({ status, failure });
  assert.deepEqual(state("running"), { word: "running", dot: "running" });
  assert.deepEqual(state("failed", { class: "signed_out" }), { word: "stopped", dot: "stopped" });
  assert.deepEqual(state("failed", { class: "context_full" }), { word: "failed", dot: "failed" });
  assert.deepEqual(state("failed", null), { word: "failed", dot: "failed" });
  assert.deepEqual(state("finished"), { word: "finished", dot: "finished" });
  assert.deepEqual(state("cancelled"), { word: "cancelled", dot: "idle" });
});

test("a run Elamness started shows why it ran and what the conversation is about", () => {
  const first = { id: "ses_1", root_id: "ses_1", reason: "start", prompt: "fix the flaky test", failure: { class: "no_login" } };
  const run = (reason, extra = {}) => ({ id: "ses_2", root_id: "ses_1", parent_id: "ses_1", reason, prompt: "The run stopped because...", ...extra });
  const all = [first];
  assert.equal(logic.promptWords(first, all), "fix the flaky test");
  assert.equal(logic.promptWords(run("retried"), all), "retried after not signed in: fix the flaky test");
  assert.equal(logic.promptWords(run("approved"), all), "approved: fix the flaky test");
  assert.equal(logic.promptWords(run("resumed"), all), "resumed: fix the flaky test");
  assert.equal(logic.promptWords(run("sent_back", { sent_back_by: "judge" }), all), "sent back by the judge: fix the flaky test");
  assert.equal(logic.promptWords(run("follow_up", { prompt: "and the docs" }), all), "and the docs");
  // Its conversation's first run is not in the list: why it ran is still said.
  assert.equal(logic.promptWords(run("retried", { parent_id: "ses_9", root_id: "ses_9" }), all), "retried");
});

test("an age's exact local time is a whole date and time", () => {
  const words = logic.exactTime("2026-12-16T12:00:05Z");
  assert.match(words, /Dec/);
  assert.match(words, /16/);
  assert.match(words, /\d{1,2}:\d{2}:\d{2}/);
  assert.equal(logic.exactTime(null), "");
  assert.equal(logic.exactTime("not a time"), "");
});

test("each decision has one key, and none takes a key the page answers to", () => {
  const keys = (item) => logic.actionKeys({ status: "open", ...item });
  const permission = { kind: "permission", data: { denials: [{ tool_name: "Bash", rule: "Bash(make)" }] } };
  assert.deepEqual(keys(permission), ["A", "Shift+A", "D", "X"]);
  // Nothing approvable: no yes, so no A.
  assert.deepEqual(keys({ kind: "permission", data: { denials: [{ tool_name: "Bash" }] } }), ["D", "X"]);
  const review = { kind: "review", data: { tree: "abc", verdicts: [{ verdict: "send_back", text: "add a test" }] } };
  const reviewKeys = keys(review);
  assert.deepEqual(reviewKeys.slice(0, 3), ["V", "A", "B"]);
  assert.equal(reviewKeys.length, logic.inboxActions({ status: "open", ...review }).length);
  assert.deepEqual(keys({ kind: "plan", data: {} }), ["A", "B", "D"]);
  // A stopped run retries with R; a failed one is only recorded.
  assert.deepEqual(keys({ kind: "failed", data: { retry: true, failure: { class: "signed_out" } } }), ["R", "X"]);
  assert.deepEqual(keys({ kind: "failed", data: {} }), ["D", "X"]);
  // A task's attempts are chosen from the comparison, not with a key.
  const task = { kind: "task", data: { task_id: "tsk_1", attempts: [{ number: 1, item: { kind: "review" } }] } };
  assert.deepEqual(keys(task), [null, null]);
  for (const item of [permission, review, task, { kind: "plan", data: {} }]) {
    const found = keys(item).filter(Boolean);
    assert.equal(new Set(found).size, found.length, "no key twice on one item");
    for (const key of found) assert.ok(!logic.PAGE_KEYS.has(key), key);
  }
  // An item already decided has no buttons, so no keys.
  assert.deepEqual(logic.actionKeys({ ...permission, status: "resolved" }), []);
});

test("a key press is spelled the way the buttons spell their keys", () => {
  assert.equal(logic.keyName({ key: "a" }), "A");
  assert.equal(logic.keyName({ key: "A", shiftKey: true }), "Shift+A");
  // Caps lock gives a capital without Shift: still the plain key.
  assert.equal(logic.keyName({ key: "A" }), "A");
  assert.equal(logic.keyName({ key: "?", shiftKey: true }), "?");
  assert.equal(logic.keyName({ key: "1" }), "1");
  assert.equal(logic.keyName({ key: "Escape" }), "Escape");
  assert.equal(logic.keyName(null), "");
  assert.equal(logic.keyLabel("Shift+A"), "⇧A");
  assert.equal(logic.keyLabel("Escape"), "Esc");
  assert.equal(logic.keyLabel("Z"), "Z");
  for (const apple of ["MacIntel", "iPhone", "iPad"]) assert.equal(logic.shortcut("K", apple), "⌘K");
  for (const other of ["Win32", "Linux x86_64", "", undefined]) assert.equal(logic.shortcut("K", other), "Ctrl+K");
});

test("the queue names each item in a word, marks it, and knows where it opens", () => {
  const stopped = { kind: "failed", session_id: "ses_1", data: { failure: { class: "limit" } } };
  assert.equal(logic.kindWord(stopped), "Stopped");
  assert.equal(logic.queueMark(stopped), "stopped");
  assert.equal(logic.kindWord({ kind: "failed", data: { failure: { class: "context_full" } } }), "Failed");
  assert.equal(logic.queueMark({ kind: "failed", data: {} }), "failed");
  assert.equal(logic.kindWord({ kind: "permission" }), "Permission");
  assert.equal(logic.queueMark({ kind: "review" }), "wait");
  assert.equal(logic.kindWord({ kind: "something new" }), "Item");
  assert.deepEqual(logic.itemPage(stopped), { name: "session", id: "ses_1" });
  assert.deepEqual(logic.itemPage({ kind: "plan", session_id: "ses_2", data: { plan_id: "pln_1" } }), { name: "plan", id: "pln_1" });
  assert.deepEqual(logic.itemPage({ kind: "task", data: { task_id: "tsk_1" } }), { name: "task", id: "tsk_1" });
  assert.equal(logic.itemPage({ kind: "landing", data: {} }), null);
});

test("the command list keeps the commands holding every word typed", () => {
  const commands = [{ label: "Go to Sessions" }, { label: "Approve" }, { label: "Approve for this folder" }, { label: "Go to New run" }];
  assert.deepEqual(logic.matchCommands(commands, "").map((c) => c.label), commands.map((c) => c.label));
  assert.deepEqual(logic.matchCommands(commands, "appr fold").map((c) => c.label), ["Approve for this folder"]);
  assert.deepEqual(logic.matchCommands(commands, "  GO  ").map((c) => c.label), ["Go to Sessions", "Go to New run"]);
  assert.deepEqual(logic.matchCommands(commands, "nothing"), []);
});

test("a count says its word once, in the singular or the plural", () => {
  assert.equal(logic.plural(1, "file"), "1 file");
  assert.equal(logic.plural(0, "file"), "0 files");
  assert.equal(logic.plural(3, "send-back"), "3 send-backs");
  assert.equal(logic.plural(2, "query", "queries"), "2 queries");
});

test("a lane marks a run its provider stopped as stopped, and one the agent failed as failed", () => {
  const at = "2026-12-17T09:00:00Z";
  const run = (id, failure) => ({ id, root_id: id, role: "worker", status: "failed", failure, created_at: at, finished_at: at, harness: "mock" });
  const [stopped, failed] = logic.lanes([run("ses_a", { class: "signed_out" }), run("ses_b", { class: "context_full" })], [], Date.parse(at));
  const states = Object.fromEntries([stopped, failed].map((lane) => [lane.root, lane.segments.map((part) => part.state)]));
  assert.deepEqual(states, { ses_a: ["stopped"], ses_b: ["failed"] });
});

test("the check on the untouched base is put in words, and named only when it is sure", () => {
  assert.equal(logic.baseWords(null), null);
  assert.equal(logic.baseWords({ result: null }), null);
  assert.equal(logic.baseWords({ result: "pass", lacked: [] }), "Before this conversation it passed, on a clean copy of the folder as it was.");
  assert.equal(logic.baseWords({ result: "fail", exit_code: 1, lacked: [] }), "Before this conversation it did not pass either (fail, exit 1).");
  assert.equal(
    logic.baseWords({ result: "fail", exit_code: 2, lacked: ["a/", "b/", "c/", "d/", "e/", "f/"], lacked_total: 7 }),
    "Before this conversation it did not pass either (fail, exit 2). That copy lacked what git ignores and this folder has: a/, b/, c/, d/, e/ and 2 more.",
  );
  assert.match(logic.baseWords({ result: "timeout", lacked: null }), /could not be told/);
  const fact = (base) => logic.reviewFacts({ files: 1, check: { result: "fail", base } }).find((f) => f.kind === "check").text;
  assert.equal(fact({ result: "pass", lacked: [".venv/"] }), "check failed, passed before");
  assert.equal(fact({ result: "fail", lacked: [] }), "check failed, as before");
  assert.equal(fact({ result: "fail", lacked: [".venv/"] }), "check failed");
  assert.equal(fact(null), "check failed");
});

test("a check's test counts are shown with its result, and an empty check is never green", () => {
  assert.equal(logic.testWords({ passed: 12, failed: 0, skipped: 1 }), "12 passed, 1 skipped");
  assert.equal(logic.testWords({ passed: 0, failed: 0, skipped: 0 }), "no test ran");
  assert.equal(logic.testWords({ passed: 0, failed: 2, skipped: 0 }), "0 passed, 2 failed");
  assert.equal(logic.checkWords({ result: "empty", seconds: 1.25 }), "exit 0 but no test passed, 1.3 s");
  assert.equal(logic.checkWords({ result: "pass", exit_code: 0, tests: { passed: 3, failed: 0, skipped: 0 } }), "passed (exit 0); tests: 3 passed");
  const fact = (check) => logic.reviewFacts({ files: 1, check }).find((f) => f.kind === "check");
  assert.deepEqual(fact({ result: "pass", tests: { passed: 12, failed: 0, skipped: 1 } }), { kind: "check", tone: "pass", text: "check passed (12 passed, 1 skipped)" });
  assert.deepEqual(fact({ result: "empty", tests: { passed: 0, failed: 0, skipped: 4 } }), { kind: "check", tone: "fail", text: "no test passed (0 passed, 4 skipped)" });
  assert.equal(logic.checkFailureWords({ results: { empty: 2 } }), "2 passed no test");
});

test("a judged conversation pairs each worker run with its check and the judge that read it", () => {
  const found = {
    sessions: [
      { id: "ses_2", created_seq: 20, reason: "sent_back", sent_back_by: "judge", status: "running", role: "worker" },
      { id: "ses_1", created_seq: 10, reason: "start", status: "finished", role: "worker", judge: { harness: "codex" } },
    ],
    judges: [{ id: "ses_j1", created_seq: 15, judges: "ses_1", status: "finished" }],
    verdicts: [{ seq: 16, worker_session_id: "ses_1", verdict: "revise", notes: "add a test", round: 0, next: "sent_back" }],
    checks: [
      { seq: 12, session_id: "ses_1", result: "fail" },
      { seq: 13, session_id: "ses_1", result: "pass" },
    ],
  };
  const [one, two] = logic.pairRounds(found);
  assert.equal(one.number, 1);
  assert.equal(one.worker.id, "ses_1");
  assert.equal(one.check.result, "pass", "the newest check on the run");
  assert.equal(one.judge.id, "ses_j1");
  assert.equal(one.verdict.notes, "add a test");
  assert.equal(logic.judgeWaitWords(one), null);
  assert.equal(two.worker.id, "ses_2");
  assert.equal(logic.runWhy(two.worker), "sent back by the judge");
  assert.equal(logic.runWhy(one.worker), "the first run");
  assert.equal(logic.judgeWaitWords(two), "waits for the worker to finish");
  const finished = { status: "finished" };
  assert.equal(logic.judgeWaitWords({ worker: finished, check: { result: "fail" } }), "not asked: the check did not pass");
  assert.equal(logic.judgeWaitWords({ worker: finished, check: { result: null } }), "waits for the check");
  assert.equal(logic.judgeWaitWords({ worker: finished, judge: { status: "running" } }), "judging now");
  assert.equal(logic.judgeWaitWords({ worker: finished, judge: { status: "failed" } }), "the judge failed with no verdict");
  assert.equal(logic.judgeWaitWords({ worker: { status: "failed" } }), "not asked: the run failed");
});

test("a session's connection, calls and budget read as elam calls and elam budget say them", () => {
  assert.equal(logic.connectedWords("claude", { harness_version: "2.1.352", billing: "api_key", billing_source: "ANTHROPIC_API_KEY" }),
    "claude 2.1.352, on an API key (ANTHROPIC_API_KEY)");
  assert.equal(logic.connectedWords("codex", { billing: "subscription" }), "codex, on a ChatGPT plan");
  assert.equal(logic.connectedWords("claude", { billing: "subscription" }), "claude, on your own sign-in (no API key)");
  assert.equal(logic.connectedWords("mock", {}), "mock, billing not reported");
  assert.deepEqual(logic.callCells({ call: 2, model: "claude-haiku-4-5", input_tokens: 10, cache_read_input_tokens: 0, final: false, cost_usd: null }),
    ["2", "claude-haiku-4-5", "10", "0", "-", "- (not final)", "-"]);
  assert.equal(logic.callCells({ call: 1, final: true, output_tokens: 4, cost_usd: 0.0123 })[6], "$0.0123");
  const found = {
    totals: { calls: 2, calls_not_final: 0, calls_unpriced: 0, tokens: { input: 10, output: 4, cache_read: 5 }, cost_estimate_usd: 0.0002 },
    prices_as_of: "2026-11-03", billing: "api_key", reported: { cost_usd: 0.0003 }, reported_covers: "run",
  };
  assert.deepEqual(logic.callsSummary(found), [
    "total: 2 model calls, 15 tokens in (5 read from cache, 0 written to cache), 4 tokens out",
    "estimate: $0.000200 estimated at Anthropic's list prices of 2026-11-03; reported by the agent for this run: $0.000300",
    "reported: $0.000300 at API prices, as reported by the agent",
  ]);
  const unpriced = { ...found, totals: { ...found.totals, calls_unpriced: 1, cost_estimate_usd: null }, reported: {} };
  assert.equal(logic.callsSummary(unpriced)[1], "estimate: no estimate: 1 of 2 calls has no price at Anthropic's list prices of 2026-11-03");
  assert.equal(logic.callsSummary(unpriced)[2], "reported: the agent reported no cost");
  assert.equal(logic.callsSummary({ totals: {}, reported: {} }).length, 1);
  // A Codex run's calls are priced at OpenAI's list, and it reports no cost of its own.
  assert.equal(logic.callsSummary({ ...found, harness: "codex", reported: {} })[1], "estimate: $0.000200 estimated at OpenAI's list prices of 2026-11-03");
  assert.equal(logic.usdWords(5), "$5.00");
  // Words an older version stored are said as they are now, in the event list too.
  assert.equal(logic.mendWords("check passed; 1 changed file(s) and 2 command(s) to review"),
    "check passed; 1 changed file and 2 commands to review");
  assert.equal(logic.mendWords("keeps point(s) 2, 3"), "keeps points 2, 3");
  assert.equal(logic.mendWords("protected path(s) appeared during the check: .envrc; claude was refused 1 tool call(s): Bash"),
    "a protected path appeared during the check: .envrc; claude was refused 1 tool call: Bash");
  assert.equal(logic.eventLine({ type: "inbox.opened", data: { kind: "review", title: "2 changed file(s) to review", item_id: "inb_1" } }).text,
    "inbox  [review] 2 changed files to review  (inb_1)");
  assert.equal(logic.usdWords(1234.5), "$1,234.50");
  assert.equal(logic.usdWords(0.0031), "$0.0031");
  assert.equal(logic.usdWords(6.015), "$6.01", "rounded as the daemon rounds it");
  assert.equal(logic.usdWords(1234567.891), "$1,234,567.89");
  assert.equal(logic.budgetWords({ usd: 5, spent_usd: 1.2 }), "$1.20 of $5.00 spent ($3.80 left)");
  assert.equal(logic.budgetWords({ usd: 5, spent_usd: 6, unpriced: 2 }), "$6.00 of $5.00 spent (used up); 2 calls with no estimate not counted");
  const stopped = logic.eventLine({ type: "session.cancelled", data: { by: "budget", usd: 5, spent_usd: 6 } });
  assert.equal(stopped.text, "stopped: its model call used up the folder's budget ($6.00 of $5.00 spent (used up))");
  assert.equal(logic.eventLine({ type: "session.cancelled", data: {} }).text, "cancelled");
  const item = { kind: "budget", id: "inb_1", status: "open", data: {} };
  assert.equal(logic.kindWord(item), "Budget");
  assert.equal(logic.queueMark(item), "stopped");
  assert.deepEqual(logic.inboxActions(item).map((action) => action.decision), ["approve", "dismiss"]);
});

test("a run's peak memory reads as elam show says it, and unmeasured is nothing", () => {
  assert.equal(logic.memoryWords(null), null);
  assert.equal(logic.memoryWords(0), null);
  assert.equal(logic.memoryWords(300 * 1024 ** 2), "about 300 MB");
  assert.equal(logic.memoryWords(1536 * 1024 ** 2), "about 1.5 GB");
});

test("what a first run still needs is said one step at a time", () => {
  const ready = {
    git: { version: "2.56.1", can_install: false },
    harnesses: [{ name: "claude", installed: true, signed_in: true }, { name: "codex", installed: false }, { name: "mock", installed: true }],
    sandbox: { usable: true },
    claude_install: "install claude",
  };
  assert.deepEqual(logic.setupSteps(ready).map((step) => step.done), [true, true, true]);
  assert.match(logic.setupSteps(ready)[1].words, /^Claude Code, on the login/);

  const bare = { ...ready, git: { version: null, can_install: true }, harnesses: [{ name: "claude", installed: false }, { name: "mock", installed: true }], sandbox: { usable: false, why: "too old", hint: "update" } };
  const [git, agent, box] = logic.setupSteps(bare);
  assert.deepEqual([git.done, git.install, agent.done, agent.command], [false, true, false, "install claude"], "the demo agent is not an agent");
  assert.deepEqual([box.done, box.needed, box.words], [false, false, "too old. update"]);

  const words = (box) => logic.setupSteps({ ...ready, sandbox: { usable: true, ...box } })[2].words;
  assert.deepEqual([words({ reaches_here: false }), words({ reaches_here: null })], ["Ready", "Ready"]);
  assert.match(words({ reaches_here: true }), /^Ready, but a check can connect to programs that listen on this computer/);

  assert.match(logic.demoWords({ demo_checked: true }), /costs nothing.*Its first try breaks a test/);
  assert.match(logic.demoWords(ready), /costs nothing.*It changes one line, for you to accept or send back\./);

  const elsewhere = logic.setupSteps({ ...bare, git: { version: null, can_install: false } })[0];
  assert.equal(elsewhere.install, false, "Git is offered only where Elamness can install it");
  const signedOut = logic.setupSteps({ ...ready, harnesses: [{ name: "claude", installed: true, signed_in: false }] })[1];
  assert.deepEqual([signedOut.done, signedOut.command], [false, "claude"]);
  // Installed and signed in, but its runs cannot start here: its own words say what to do.
  const held = { name: "codex", installed: true, signed_in: true, blocked: "Its sandbox is not set up. Start it once." };
  const [, only] = logic.setupSteps({ ...ready, harnesses: [{ name: "claude", installed: true, signed_in: false }, held] });
  assert.deepEqual([only.done, only.needed, only.words, only.command], [false, true, held.blocked, "codex"]);
  const [, other, extra] = logic.setupSteps({ ...ready, harnesses: [ready.harnesses[0], held] });
  assert.match(other.words, /^Claude Code, on the login/, "what is held back is not among the ready ones");
  assert.deepEqual([extra.title, extra.done, extra.needed, extra.words, extra.command], ["Codex", false, false, held.blocked, "codex"]);
  assert.equal(logic.setupSteps({}).length, 3);
});

test("a decision is told in words: what was done, and on what", () => {
  const item = { status: "open", title: "1 changed file to review", data: { tree: "t", findings: ["x"] } };
  const kinds = ["permission", "review", "question", "plan", "interrupted", "landing", "budget", "quiet", "failed"];
  const items = kinds.map((kind) => ({ ...item, kind, data: { ...item.data, denials: [{ rule: "Bash(ls)" }] } }));
  items.push({ ...item, kind: "failed", data: { retry: true } });
  const labels = items.flatMap((one) => logic.inboxActions(one)).filter((one) => one.action === "resolve").map((one) => one.label);
  assert.ok(labels.length > 15);
  for (const label of [...labels, "Send back with the judge's notes"]) assert.notEqual(logic.doneWords(label), label, label);
  assert.equal(logic.itemWords({ ...item, about: { task: "Fix the total" } }), "Fix the total");
  assert.equal(logic.itemWords({ ...item, about: { task: "Fix " + "x".repeat(200) } }).length, 90);
  assert.deepEqual([logic.itemWords(item), logic.itemWords({ ...item, about: {} })], [item.title, item.title]);
});

test("the activity corner tells what happened, newest first", () => {
  const sessions = [
    { id: "ses_1", role: "worker", prompt: "Fix the total\nand more", status: "finished", created_at: "2026-12-24T10:00:00Z", finished_at: "2026-12-24T10:02:00Z" },
    { id: "ses_j", role: "judge", prompt: "judge", status: "finished", created_at: "2026-12-24T10:03:00Z", finished_at: "2026-12-24T10:03:30Z" },
  ];
  const items = [{ id: "inb_1", kind: "review", session_id: "ses_1", title: "1 changed file", status: "resolved", opened_at: "2026-12-24T10:04:00Z", resolved_at: "2026-12-24T10:05:00Z", decision: "send_back" }];
  const found = logic.activity(sessions, items);
  assert.deepEqual(found.map((entry) => entry.what), ["You sent back", "Review", "Finished", "Started"], "a judge's run is part of the one it judges");
  assert.ok(found.every((entry) => entry.words === "Fix the total" && entry.page.id === "ses_1"));
  assert.equal(logic.activity(sessions, items, 2).length, 2);
  assert.deepEqual(logic.activity(null, null), []);
  assert.deepEqual([logic.roomWords(0, 0), logic.roomWords(1, 2)], [["Nothing needs you"], ["1 needs you", "2 working"]]);
});

test("a call approved once goes through once, and only approving for the folder saves its rule", () => {
  const once = { tool_name: "mcp__mail__send", rule: "mcp__mail__send", digest: "ab", message: "needs approval" };
  assert.equal(
    logic.denialLine(once),
    "mcp__mail__send: needs approval (approving lets this exact call through once; approving for the folder, every call of mcp__mail__send)",
  );
  assert.equal(
    logic.denialLine({ tool_name: "Bash", rule: "Bash(ls)", message: "needs approval" }),
    "Bash: needs approval (approving allows: Bash(ls))",
  );
  const line = eventLine({ type: "session.permission_denied", data: { tool_name: "mcp__mail__send", input: {}, rule: "mcp__mail__send", digest: "ab" } });
  assert.match(line.text, /approving lets this exact call through once; approving for the folder, every call of mcp__mail__send/);
  // A repeat of a call let through once says so, and can still be approved.
  const again = { ...once, note: "approved once already in this run" };
  assert.match(logic.denialLine(again), /every call of mcp__mail__send; approved once already in this run\)$/);
  assert.match(eventLine({ type: "session.permission_denied", data: { ...again, input: {} } }).text, /\n  approved once already in this run$/);
});
