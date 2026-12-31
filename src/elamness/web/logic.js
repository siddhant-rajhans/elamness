// The web screen's pure logic: no page, no network, so node can test all of it.
//
// Everything here takes plain values and returns plain values. Text that came
// from an agent is returned as text; the page puts it on screen as text only.

export const TOKEN_KEY = "elamness-token";

// The variables `--grant ssh` passes. A test checks this matches the daemon's list.
export const GRANTS = { ssh: ["SSH_AUTH_SOCK"] };

// ------------------------------------------------------------------ the token

/** The token in the URL fragment `elam open` makes, or "" when there is none. */
export function tokenFromHash(hash) {
  const text = String(hash || "").replace(/^#/, "");
  if (!text) return "";
  const found = new URLSearchParams(text).get("token");
  return found ? found.trim() : "";
}

// ---------------------------------------------------------- text, made visible

// What `visible` replaces: C0 controls but tab and new line, DEL, C1 controls, the
// line and paragraph separators, lone surrogates (with the u flag a pair is one code
// point, so a tag character is not read as two halves), and every format character.
const HIDDEN = /[\0-\x08\x0B-\x1F\x7F-\x9F\u2028\u2029\uD800-\uDFFF]|\p{Cf}/gu;

/**
 * Text an agent controls, with its hidden characters shown: the same rule as the
 * terminal's `render.terminal_text`. Nothing on the page runs, since strings only
 * become text nodes, but a direction override or invisible tag characters in a diff
 * could still make it read differently from what it is. So:
 * a carriage return before a new line is dropped and any other becomes a new line;
 * other C0 controls and DEL are shown as ^[ ^G ^?; C1 controls, U+2028, U+2029,
 * format characters and lone surrogates are shown as <U+XXXX>. The zero width
 * joiner and non-joiner stay, since emoji and several scripts need them.
 */
export function visible(value) {
  return String(value)
    .replace(/\r\n?/g, "\n")
    .replace(HIDDEN, (char) => {
      const code = char.codePointAt(0);
      if (code < 0x20) return "^" + String.fromCharCode(code + 0x40);
      if (code === 0x7f) return "^?";
      if (code === 0x200c || code === 0x200d) return char;
      return "<U+" + code.toString(16).toUpperCase().padStart(4, "0") + ">";
    });
}

// ------------------------------------------------------------- the event stream

/**
 * Splits a server-sent event stream into events, however it is cut into chunks.
 *
 * Feed it strings or bytes as they arrive; each call returns the events that are
 * now complete. A multi-byte character cut between two chunks survives, and so
 * does a line end of "\r\n" cut between them.
 */
export class EventStreamSplitter {
  constructor() {
    this._decoder = new TextDecoder("utf-8");
    this._buffer = "";
    this._event = { id: null, event: "message", data: [] };
  }

  push(chunk) {
    const text = typeof chunk === "string" ? chunk : this._decoder.decode(chunk, { stream: true });
    this._buffer += text;
    const done = [];
    for (;;) {
      const cut = this._buffer.search(/[\r\n]/);
      if (cut < 0) break;
      if (this._buffer[cut] === "\r" && cut === this._buffer.length - 1) break; // "\n" may follow
      const line = this._buffer.slice(0, cut);
      const skip = this._buffer.startsWith("\r\n", cut) ? 2 : 1;
      this._buffer = this._buffer.slice(cut + skip);
      const event = this._line(line);
      if (event) done.push(event);
    }
    return done;
  }

  _line(line) {
    if (line === "") {
      const current = this._event;
      this._event = { id: null, event: "message", data: [] };
      if (current.data.length === 0) return null;
      return { id: current.id, event: current.event, data: current.data.join("\n") };
    }
    if (line.startsWith(":")) return null; // a comment, such as the keepalive
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    let value = colon < 0 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "data") this._event.data.push(value);
    else if (field === "event") this._event.event = value;
    else if (field === "id") this._event.id = value;
    return null;
  }
}

/** The daemon event carried by one server-sent event, or null if it cannot be read. */
export function eventFromMessage(message) {
  try {
    const event = JSON.parse(message.data);
    return event && typeof event === "object" && typeof event.type === "string" ? event : null;
  } catch {
    return null;
  }
}

// ----------------------------------------------------------------------- diffs

const HUNK = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/;

/**
 * Each line of a unified diff with its kind: "header", "hunk", "added", "removed",
 * "context" or "note".
 *
 * Inside a hunk the line counts in its "@@" line say how many lines belong to it,
 * so a removed line whose text starts with "--" is still a removed line, and a
 * "+++" or "---" line after the hunk is a file header again.
 */
export function classifyDiff(patch) {
  const text = String(patch || "");
  const lines = text.endsWith("\n") ? text.slice(0, -1).split("\n") : text.split("\n");
  if (text === "") return [];
  let oldLeft = 0;
  let newLeft = 0;
  return lines.map((line) => {
    if (line.startsWith("\\")) return { kind: "note", text: line };
    if (oldLeft > 0 || newLeft > 0) {
      if (line.startsWith("+")) {
        newLeft -= 1;
        return { kind: "added", text: line };
      }
      if (line.startsWith("-")) {
        oldLeft -= 1;
        return { kind: "removed", text: line };
      }
      if (line.startsWith(" ") || line === "") {
        oldLeft -= 1;
        newLeft -= 1;
        return { kind: "context", text: line };
      }
      oldLeft = 0; // a line that cannot be in a hunk: the hunk was cut short
      newLeft = 0;
    }
    const hunk = HUNK.exec(line);
    if (hunk) {
      oldLeft = hunk[1] === undefined ? 1 : Number(hunk[1]);
      newLeft = hunk[2] === undefined ? 1 : Number(hunk[2]);
      return { kind: "hunk", text: line };
    }
    return { kind: "header", text: line };
  });
}

// ----------------------------------------------------------------------- inbox

/** The newest judge verdict's notes when it asked for changes, else "". */
export function judgeNotes(data) {
  const verdicts = Array.isArray(data && data.verdicts) ? data.verdicts : [];
  const last = verdicts.length ? verdicts[verdicts.length - 1] : null;
  if (!last || last.verdict !== "revise") return "";
  return typeof last.notes === "string" ? last.notes.trim() : "";
}

/**
 * The buttons an open inbox item gets, in order. Each is
 * {action, label, decision?, always?, note?}: action "resolve" posts the decision,
 * "diff" shows the diff, and note "required" means the person must write one.
 */
/** Permission modes in which a call the run's rules do not allow is refused, and so reaches
 * the inbox. Every Claude run starts in the default mode; for a run that still reports
 * another, the screen says plainly what it may not ask (render.mode_words says the same). */
const ASKING_MODES = new Set(["default", "plan", "dontAsk"]);

/** "permission mode default", or the mode with what it may let through unasked. */
export function modeWords(mode) {
  const words = `permission mode ${mode}`;
  if (ASKING_MODES.has(mode)) return words;
  if (mode === "acceptEdits") return `${words}: accepts edits in its folder without asking`;
  return `${words}: may let calls through without asking, so they skip the inbox`;
}

/** The characters in a text that a screen does not show as they are, each named once:
 * ["<U+202E>"]. The zero width joiners count too; in a command they only hide. */
export function hiddenIn(value) {
  const found = String(value).match(/[\0-\x1F\x7F-\x9F\u2028\u2029\uD800-\uDFFF]|\p{Cf}/gu) || [];
  return [...new Set(found)].map((char) => {
    const code = char.codePointAt(0);
    if (code < 0x20) return "^" + String.fromCharCode(code + 0x40);
    if (code === 0x7f) return "^?";
    return "<U+" + code.toString(16).toUpperCase().padStart(4, "0") + ">";
  });
}

/** The hidden characters in the rules a permission item would add, each named once. */
export function hiddenInRules(data) {
  const denials = Array.isArray(data && data.denials) ? data.denials : [];
  return [...new Set(denials.flatMap((denial) => (denial && denial.rule ? hiddenIn(denial.rule) : [])))];
}

export function inboxActions(item) {
  const data = (item && item.data) || {};
  const kind = item && item.kind;
  const resolve = (decision, label, extra = {}) => ({ action: "resolve", decision, label, ...extra });
  if (!item || item.status !== "open") return [];
  if (kind === "permission") {
    const denials = Array.isArray(data.denials) ? data.denials : [];
    const approvable = denials.some((denial) => denial && denial.rule) && data.can_continue !== false;
    const buttons = [];
    if (approvable) {
      buttons.push(resolve("approve", "Approve"));
      // A rule with hidden characters may read as one command and match another, so it is
      // approved once at most and never saved for the folder (the daemon refuses it too).
      if (!hiddenInRules(data).length) buttons.push(resolve("approve", "Approve for this folder", { always: true }));
    }
    buttons.push(resolve("deny", "Deny"), resolve("dismiss", "Dismiss"));
    return buttons;
  }
  if (kind === "review") {
    const buttons = [];
    if (data.tree) buttons.push({ action: "diff", label: "View diff" });
    buttons.push(resolve("approve", "Accept"));
    if (data.can_continue !== false) {
      buttons.push(resolve("send_back", "Send back", { note: "required" }));
      // One click hands the judge's notes to the worker: nothing to copy across.
      const notes = judgeNotes(data);
      if (notes) buttons.push(resolve("send_back", "Send back with the judge's notes", { judgeNotes: notes }));
    }
    return buttons;
  }
  if (kind === "question") {
    // A run that ended by asking something. The answer is its conversation's next message.
    const answer = data.can_continue === false ? [] : [resolve("send_back", "Answer", { note: "required" })];
    return [...answer, resolve("dismiss", "Dismiss")];
  }
  if (kind === "plan") {
    const buttons = [];
    if (data.can_start !== false) buttons.push(resolve("approve", "Start the worker"));
    buttons.push(resolve("send_back", "Send back", { note: "required" }), resolve("deny", "Deny"));
    return buttons;
  }
  if (kind === "interrupted") {
    return [resolve("approve", "Resume"), resolve("deny", "Deny"), resolve("dismiss", "Dismiss")];
  }
  if (kind === "task") {
    // A task item is settled through its task: one accept per attempt waiting for review.
    return taskActions(data.task_id, data.attempts, "open");
  }
  if (kind === "landing") {
    // A landing that did not land. There is nothing to approve: it can only be dismissed.
    return [resolve("dismiss", "Dismiss")];
  }
  if (kind === "budget") {
    // A run stopped when its call used up its folder's budget. Resuming starts only once
    // the budget allows it again.
    return [resolve("approve", "Resume"), resolve("dismiss", "Dismiss")];
  }
  if (kind === "quiet") {
    // A run that has said nothing while its programs did no work. Nothing has stopped it:
    // the person stops it, or lets it go on and is asked again after another quiet spell.
    return [resolve("deny", "Stop the run"), resolve("dismiss", "Keep waiting")];
  }
  if (kind === "trial") {
    // A trial of a skill: the yes to what it takes, or to going on. Once it is over there is
    // nothing left to say to it.
    const said = { start: "approve", cancel: "dismiss" };
    const waits = trialActions(data).map((action) => resolve(said[action.verb], action.label));
    return waits.length ? waits : [resolve("dismiss", "Dismiss")];
  }
  if (kind === "failed" && data.retry) {
    // Its provider stopped it: retrying carries on its own conversation.
    return [resolve("approve", "Retry now"), resolve("dismiss", "Dismiss")];
  }
  // A failed run, or anything else: the decision is only recorded.
  return [resolve("deny", "Deny"), resolve("dismiss", "Dismiss")];
}

const DONE = {
  Accept: "Accepted",
  Answer: "Answered",
  Approve: "Approved",
  "Approve for this folder": "Approved for this folder",
  Deny: "Denied",
  Dismiss: "Dismissed",
  "Drop it": "Dropped it",
  "Go on": "Goes on",
  "Keep waiting": "Left it running",
  Resume: "Resumed",
  "Retry now": "Retried",
  "Send back": "Sent back",
  "Send back with the judge's notes": "Sent back with the judge's notes",
  "Start the trial": "Started the trial",
  "Start the worker": "Started the worker",
  "Stop the run": "Stopped the run",
  "Stop the trial": "Stopped the trial",
};

/** What the button of a decision did, once the daemon took it. */
export function doneWords(label) {
  return DONE[label] || label;
}

/** What an item is about, the way the person put it: the start of what they asked for, or
 * its title where that is not known. */
export function itemWords(item) {
  return short((item.about && item.about.task) || item.title || item.id, 90);
}

// ------------------------------------------------------------------- keys

/** "1 file", "2 files": a count with its word, never "file(s)". */
export function plural(count, word, many = word + "s") {
  return `${count} ${Number(count) === 1 ? word : many}`;
}

/** Which protected paths appeared: "a protected path appeared: .envrc". */
export function protectedWords(paths) {
  return `${paths.length === 1 ? "a protected path" : "protected paths"} appeared: ${paths.join(", ")}`;
}

// Versions before 2026-12-23 stored counts as "3 file(s)" in an item's title and in a
// judge's or a landing's reason. The event list says them as they are now.
const STORED_COUNT = /\b(\d+)((?: [a-z]+){0,2}) ([a-z][a-z-]*)\(s\)/g;
const STORED_LIST = /\b([a-z][a-z-]*)\(s\) (\d+(?:, \d+)*)/g;
const STORED_PROTECTED = /\bprotected path\(s\) appeared([^:\n]*): ([^;\n]*)/g;
const STORED_WORDS = new Set(["inbox.opened", "judge.verdict", "plan.verdict", "landing.finished"]);

/** "3 changed file(s)" as "3 changed files", "point(s) 2" as "point 2". */
export function mendWords(text) {
  if (typeof text !== "string" || !text.includes("(s)")) return text;
  return text
    .replace(STORED_PROTECTED, (_, during, paths) => {
      const head = paths.split(", ").length === 1 ? "a protected path" : "protected paths";
      return `${head} appeared${during}: ${paths}`;
    })
    .replace(STORED_COUNT, (_, count, words, word) => `${count}${words} ${Number(count) === 1 ? word : word + "s"}`)
    .replace(STORED_LIST, (_, word, numbers) => `${numbers.includes(",") ? word + "s" : word} ${numbers}`);
}

function mendStored(type, data) {
  if (!STORED_WORDS.has(type)) return data;
  const out = { ...data };
  for (const key of ["title", "why"]) if (typeof out[key] === "string") out[key] = mendWords(out[key]);
  return out;
}

/** The keys the page itself answers to: J and K move through Today, L shows the waiting
 * items as a stack or a list, O opens the item in hand, Shift+O where the latest decision
 * led, Z takes back a decision not yet sent, Escape leaves, 1 to 5 switch views. No item's
 * button takes one of them. */
export const PAGE_KEYS = new Set(["J", "K", "L", "O", "Shift+O", "Z", "Enter", "Escape", "?", "1", "2", "3", "4", "5"]);

/**
 * The key an inbox item's button answers to, spelled as aria-keyshortcuts spells it, or
 * null. A says yes (approve, accept, start the worker, resume) or answers a question, and
 * Shift+A says yes and saves the rule for the folder; R retries a stopped run; D denies; X dismisses; B sends
 * back (it opens the note, which a send-back needs) and Shift+B sends back with the
 * judge's notes; V shows the diff. Choosing among a task's attempts has no key: it is
 * made reading the comparison.
 */
export function actionKey(action, item) {
  if (!action) return null;
  if (action.action === "diff") return "V";
  if (action.action !== "resolve") return null;
  if (action.decision === "approve") {
    if (item && item.kind === "failed") return "R";
    return action.always ? "Shift+A" : "A";
  }
  if (action.decision === "deny") return "D";
  if (action.decision === "dismiss") return "X";
  if (action.decision === "send_back") return item && item.kind === "question" ? "A" : action.judgeNotes ? "Shift+B" : "B";
  return null;
}

/** The keys of an item's buttons, in their order: a key goes to the first button that
 * asks for it, and none takes one the page answers to. */
export function actionKeys(item) {
  const taken = new Set();
  return inboxActions(item).map((action) => {
    const key = actionKey(action, item);
    if (!key || taken.has(key) || PAGE_KEYS.has(key)) return null;
    taken.add(key);
    return key;
  });
}

/** A key press, spelled as actionKey spells keys: "A", "Shift+A", "Escape", "?", "1". */
export function keyName(event) {
  const key = String((event && event.key) || "");
  if (key.length !== 1) return key;
  const upper = key.toUpperCase();
  return /^[A-Z]$/.test(upper) && event.shiftKey ? "Shift+" + upper : upper;
}

/** A key as a keycap shows it: "⇧A" for Shift+A, "Esc" for Escape. */
export function keyLabel(key) {
  const name = String(key || "");
  if (name === "Escape") return "Esc";
  return name.startsWith("Shift+") ? "⇧" + name.slice(6) : name;
}

/** A shortcut as the keyboard in front of the person has it: "⌘K" on Apple's, "Ctrl+K" on
 * any other. PLATFORM is what the browser calls the computer. */
export function shortcut(key, platform) {
  return (/Mac|iPhone|iPad/.test(String(platform || "")) ? "⌘" : "Ctrl+") + key;
}

/** Where an inbox item's work is, as a person named it: "shop, workspace empty-cart". */
export function placeWords(item) {
  const about = (item && item.about) || {};
  return [about.folder, about.workspace ? `workspace ${about.workspace}` : null].filter(Boolean).join(", ");
}

/** What an inbox item is, in one word for Today's queue. */
export function kindWord(item) {
  const data = (item && item.data) || {};
  if (item && item.kind === "failed" && data.failure && PROVIDER_FAILURES.has(data.failure.class)) return "Stopped";
  const words = {
    permission: "Permission",
    question: "Question",
    review: "Review",
    plan: "Plan",
    task: "Task",
    failed: "Failed",
    interrupted: "Interrupted",
    landing: "Landing",
    quiet: "Quiet",
    budget: "Budget",
    trial: "Trial",
  };
  return words[item && item.kind] || "Item";
}

/** The mark a waiting item gets in the queue: "failed" for a run that failed, "stopped"
 * for one its provider stopped, "wait" for everything else that waits on a person. */
export function queueMark(item) {
  const word = kindWord(item);
  if (word === "Stopped" || word === "Budget") return "stopped";
  return word === "Failed" || word === "Landing" ? "failed" : "wait";
}

/** The page an item opens on: its plan, its task, its trial, or its session. */
export function itemPage(item) {
  const data = (item && item.data) || {};
  if (item && item.kind === "plan" && data.plan_id) return { name: "plan", id: data.plan_id };
  if (item && item.kind === "task" && data.task_id) return { name: "task", id: data.task_id };
  if (item && item.kind === "trial" && data.trial_id) return { name: "trial", id: data.trial_id };
  return item && item.session_id ? { name: "session", id: item.session_id } : null;
}

/** The command list's commands whose labels hold every word typed, in their order. */
export function matchCommands(commands, typed) {
  const words = String(typed || "").toLowerCase().split(/\s+/).filter(Boolean);
  return (commands || []).filter((command) => {
    const label = String(command.label || "").toLowerCase();
    return words.every((word) => label.includes(word));
  });
}

// Why a provider stopped a run, as failures.py names it.
export const FAILURE_WORDS = {
  signed_out: "signed out",
  no_login: "not signed in",
  refused: "sign-in refused",
  no_credits: "out of credits",
  limit: "plan limit reached",
  unavailable: "provider unavailable",
  no_model: "model not served",
  context_full: "context full",
};
export const PROVIDER_FAILURES = new Set(["signed_out", "no_login", "refused", "no_credits", "limit", "unavailable", "no_model"]);

/** "signed out", or "" when the run said nothing typed about why it stopped. */
export function failureWords(failure) {
  return (failure && FAILURE_WORDS[failure.class]) || "";
}

/** Under a held run's item from before its data said what to do, whose detail says why:
 * when its timed retry comes, as a countdown. */
export function heldNotes(kind, data, now = Date.now()) {
  if (kind !== "failed" || !data || !data.retry_at || !data.failure || !PROVIDER_FAILURES.has(data.failure.class)) return [];
  const until = untilWords(data.retry_at, now).replace(/^resets /, "");
  return [until === "now" ? "Next try now." : `Next try ${until}.`];
}

/** A held run's item leads with what to do; this line under it says when Elamness tries
 * again by itself, or that it waits for you. Null for anything else. */
export function heldFact(data, now = Date.now()) {
  if (!data || !data.failure || !PROVIDER_FAILURES.has(data.failure.class)) return null;
  const harness = data.harness || "this agent";
  if (data.retry_at) {
    const until = untilWords(data.retry_at, now).replace(/^resets /, "");
    if (until === "now") return "Next try now.";
    const when = `Next try ${until}`;
    return data.retry_when_back ? `${when}, or once a run on ${harness} works again.` : `${when}, a minute after the reset.`;
  }
  if (data.retry_when_back) return `Retries by itself once a run on ${harness} works again.`;
  if (data.retry) return "It stopped 3 times in a row: retry it yourself.";
  return null;
}

/** What an agent said as it stopped: shown as it is when it is one short line, folded
 * under "What claude said" when it is longer, like a provider's whole error. */
export function saidShape(said) {
  const text = String(said || "").trim();
  if (!text) return null;
  return text.includes("\n") || text.length > 100 ? "fold" : "line";
}

// Failures that only the person can fix, by signing in again or adding credits.
const SIGN_IN_FAILURES = new Set(["signed_out", "no_login", "refused", "no_credits"]);

/** Each harness whose sign-in or credits stopped a run that still waits: the strip says so
 * beside its plan usage, where it would otherwise say "No reading yet". The newest wins. */
export function signInProblems(items = []) {
  const found = {};
  const open = items.filter((item) => item.status === "open" && item.kind === "failed");
  open.sort((a, b) => String(a.opened_at).localeCompare(String(b.opened_at)));
  for (const item of open) {
    const data = item.data || {};
    if (!data.harness || !data.failure || !SIGN_IN_FAILURES.has(data.failure.class)) continue;
    found[data.harness] = { words: failureWords(data.failure), todo: data.todo || item.title || "" };
  }
  return found;
}

/** A run's state in one word and the dot that goes with it. A run its provider stopped is
 * "stopped", never "failed": its agent did nothing wrong. */
export function runState(session) {
  const status = (session && session.status) || "";
  if (status === "starting" || status === "running") return { word: status, dot: "running" };
  if (status === "failed" && session.failure && PROVIDER_FAILURES.has(session.failure.class)) return { word: "stopped", dot: "stopped" };
  if (status === "failed") return { word: "failed", dot: "failed" };
  if (status === "finished") return { word: "finished", dot: "finished" };
  return { word: status || "unknown", dot: "idle" };
}

const SENT_BACK_BY = { user: "you", judge: "the judge", check: "the check" };

/** A run whose prompt Elamness wrote itself (a retry, an approval, a resume, a send-back)
 * shows why it ran and the conversation's first prompt, not the words it was sent. */
export function promptWords(session, sessions = []) {
  let why = "";
  if (session.reason === "retried") {
    const parent = sessions.find((other) => other.id === session.parent_id);
    const stopped = parent ? failureWords(parent.failure) : "";
    why = stopped ? `retried after ${stopped}` : "retried";
  } else if (session.reason === "approved") why = "approved";
  else if (session.reason === "resumed") why = "resumed";
  else if (session.reason === "sent_back") why = `sent back by ${SENT_BACK_BY[session.sent_back_by] || "you"}`;
  if (!why) return session.prompt || "";
  const root = sessions.find((other) => other.id === session.root_id);
  const first = root && root.id !== session.id ? root.prompt : "";
  return first ? `${why}: ${first}` : why;
}

const RUN_WHY = {
  start: "the first run",
  follow_up: "your follow-up",
  approved: "resumed after your approval",
  resumed: "resumed",
  retried: "retried",
};

/** Why a worker run ran, in a few words: "the first run", "sent back by the judge". */
export function runWhy(session) {
  if (session.reason === "sent_back") return `sent back by ${SENT_BACK_BY[session.sent_back_by] || "you"}`;
  return RUN_WHY[session.reason] || String(session.reason || "");
}

/**
 * A judged conversation as rows, oldest first: each worker run beside the check on it
 * and the judge that read it, with the verdict. A judge's own page passes the
 * conversation it reads.
 */
export function pairRounds(found) {
  const bySeq = (list, key) => [...(list || [])].sort((one, other) => Number(one[key] || 0) - Number(other[key] || 0));
  const judges = bySeq(found.judges, "created_seq");
  const verdicts = bySeq(found.verdicts, "seq");
  const checks = bySeq(found.checks, "seq");
  const last = (list, match) => list.filter(match).pop() || null;
  return bySeq(found.sessions, "created_seq").map((worker, index) => ({
    number: index + 1,
    worker,
    check: last(checks, (entry) => entry.session_id === worker.id),
    judge: last(judges, (judge) => judge.judges === worker.id),
    verdict: last(verdicts, (entry) => entry.worker_session_id === worker.id),
  }));
}

/** How a session is connected, as `elam calls` says it: the agent, its version, and how
 * it is billed. A billing the agent did not report is never taken for a sign-in. */
const YOURS = { approve: "You approved", send_back: "You sent back", deny: "You denied", dismiss: "You dismissed" };
const ENDED = { finished: "Finished", failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted" };

/** What happened lately, newest first: runs started and ended, items that came to you and
 * what you decided. From the same two lists the rest of the page is drawn from. */
export function activity(sessions, items, limit = 8) {
  const found = [];
  const about = (text) => String(text || "").trim().split("\n")[0];
  const prompts = new Map((sessions || []).map((session) => [session.id, about(session.prompt)]));
  for (const session of sessions || []) {
    if (session.role && session.role !== "worker") continue;
    const page = { name: "session", id: session.id };
    const words = about(session.prompt) || session.id;
    if (session.created_at) found.push({ at: session.created_at, tone: "run", what: session.parent_id ? "Continued" : "Started", words, page });
    if (session.finished_at && ENDED[session.status]) {
      const tone = session.status === "finished" ? "done" : session.status === "failed" ? "failed" : "run";
      found.push({ at: session.finished_at, tone, what: ENDED[session.status], words, page });
    }
  }
  for (const item of items || []) {
    const page = itemPage(item);
    const words = prompts.get(item.session_id) || about(item.title);
    if (item.opened_at) found.push({ at: item.opened_at, tone: "you", what: kindWord(item), words, page });
    if (item.resolved_at) found.push({ at: item.resolved_at, tone: "mine", what: YOURS[item.decision] || "Settled", words, page });
  }
  const when = (entry) => Date.parse(entry.at) || 0;
  return found.sort((a, b) => when(b) - when(a)).slice(0, limit);
}

/** The pill at the top: how many wait for you, and how many runs are going. */
export function roomWords(open, running) {
  return [
    open === 0 ? "Nothing needs you" : open === 1 ? "1 needs you" : `${open} need you`,
    running ? `${running} working` : null,
  ].filter(Boolean);
}

/** What a first run needs, from GET /v1/setup, one step each: whether it is there, and what
 * to do when it is not. `command` is a line to type in a terminal; `needed` is false for
 * what only some work needs. */
export function setupSteps(found) {
  const steps = [];
  const git = found.git || {};
  steps.push({
    id: "git",
    title: "Git",
    done: Boolean(git.version),
    needed: true,
    words: git.version
      ? `Version ${git.version}`
      : git.can_install
        ? "Elamness and the agents need it. It is downloaded from Git for Windows, checked and installed. If you are an administrator, Windows asks you first."
        : "Elamness and the agents need it. Install it the way this computer installs programs.",
    install: Boolean(!git.version && git.can_install),
  });
  const agents = (found.harnesses || []).filter((one) => one.name !== "mock" && one.installed);
  const names = { claude: "Claude Code", codex: "Codex" };
  const called = (one) => names[one.name] || one.name;
  const signedOut = agents.filter((one) => one.signed_in === false);
  // Signed in, but something else keeps its runs from starting here; it says what to do.
  const blocked = agents.filter((one) => one.signed_in !== false && one.blocked);
  const ready = agents.filter((one) => one.signed_in !== false && !one.blocked);
  if (ready.length) {
    steps.push({ id: "agent", title: "An agent", done: true, needed: true, words: `${ready.map(called).join(" and ")}, on the login you already have` });
    for (const one of blocked) steps.push({ id: one.name, title: called(one), done: false, needed: false, words: one.blocked, command: one.name });
  } else if (blocked.length) {
    steps.push({ id: "agent", title: "An agent", done: false, needed: true, words: blocked[0].blocked, command: blocked[0].name });
  } else if (signedOut.length) {
    const one = signedOut[0];
    steps.push({ id: "agent", title: "An agent", done: false, needed: true, words: `${called(one)} is installed but not signed in. Start it once in a terminal and sign in there.`, command: one.name });
  } else {
    steps.push({ id: "agent", title: "An agent", done: false, needed: true, words: "Install Claude Code from a terminal, then start it once and sign in.", command: found.claude_install || null });
  }
  const box = found.sandbox || {};
  const usable = box.reaches_here
    ? "Ready, but a check can connect to programs that listen on this computer. Windows closes that, unless a firewall program overrules it. Elamness's token stays out of its reach."
    : "Ready";
  steps.push({
    id: "sandbox",
    title: "The sandbox for checks",
    done: Boolean(box.usable),
    needed: false,
    words: box.usable ? usable : [box.why, box.hint].filter(Boolean).join(". ") || "Not available here",
  });
  return steps;
}

/** What pressing the demo's button brings. */
export const DEMO_WORDS =
  "The demo needs no agent and costs nothing: a script plays one, in a practice project of its own. " +
  "Its first try breaks a test and says it is done. See what comes of that.";

export function connectedWords(harness, data) {
  let name = String(harness || "agent");
  if (data.harness_version) name += ` ${data.harness_version}`;
  if (data.billing === "subscription") {
    return harness === "codex" ? `${name}, on a ChatGPT plan` : `${name}, on your own sign-in (no API key)`;
  }
  if (data.billing === "api_key") {
    return harness === "codex" || !data.billing_source ? `${name}, on an API key` : `${name}, on an API key (${data.billing_source})`;
  }
  return `${name}, billing not reported`;
}

/** Dollars for one call: enough places that a small call does not read as nothing. */
function callMoney(value) {
  return Math.abs(value) >= 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(6)}`;
}

export const CALL_HEADERS = ["Call", "Model", "Input", "Cache read", "Cache write", "Output"];

/** One model call as a row, as `elam calls` shows it; "-" where a count or price is not known. */
export function callCells(call) {
  const count = (value) => (value === null || value === undefined ? "-" : String(value));
  let output = count(call.output_tokens);
  if (call.final !== true) output += " (not final)";
  const cost = call.cost_usd;
  return [
    count(call.call), String(call.model || "-"), count(call.input_tokens), count(call.cache_read_input_tokens),
    count(call.cache_creation_input_tokens), output, cost === null || cost === undefined ? "-" : callMoney(cost),
  ];
}

/** Tokens in, with how many came from or went to the cache, and tokens out. */
export function tokensWords(tokens) {
  const read = Number(tokens.cache_read || 0);
  const write = Number(tokens.cache_write || 0);
  const taken = Number(tokens.input || 0) + read + write;
  return `${taken} tokens in (${read} read from cache, ${write} written to cache), ${Number(tokens.output || 0)} tokens out`;
}

/** The agent's own figure for this run alone, or null. */
function runReported(found) {
  const reported = found.reported || {};
  const value = found.reported_covers === "conversation" ? reported.cost_run_usd : reported.cost_usd;
  return typeof value === "number" ? value : null;
}

/** The lines under the calls table, as `elam calls` prints them: the total, Elamness's own
 * estimate with its price date, and what the agent reported. */
export function callsSummary(found) {
  const totals = found.totals || {};
  const calls = Number(totals.calls || 0);
  const lines = [];
  if (calls) {
    lines.push(`total: ${plural(calls, "model call")}, ${tokensWords(totals.tokens || {})}`);
    const maker = found.harness === "codex" ? "OpenAI's" : "Anthropic's";
    const dated = `${maker} list prices of ${found.prices_as_of || "an unknown date"}`;
    const notFinal = Number(totals.calls_not_final || 0);
    const unpriced = Number(totals.calls_unpriced || 0);
    const estimate = totals.cost_estimate_usd;
    let line;
    if (unpriced || typeof estimate !== "number") {
      const why = [];
      if (notFinal) why.push(`${notFinal} of ${plural(calls, "call")} never reported a final count`);
      const others = Math.max(unpriced - notFinal, 0);
      if (others) why.push(`${others} of ${plural(calls, "call")} ${others === 1 ? "has" : "have"} no price at ${dated}`);
      line = "no estimate: " + (why.join("; ") || "not known");
    } else {
      line = `${callMoney(estimate)} estimated at ${dated}`;
      const reported = runReported(found);
      if (reported !== null) line += `; reported by the agent for this run: ${callMoney(reported)}`;
    }
    if (found.provider && found.provider !== "firstParty") {
      line += `; an estimate uses ${maker} own list prices, and ${found.provider} served these calls`;
    }
    if (found.billing === "subscription") line += "; on a sign-in nothing is charged per call";
    lines.push(`estimate: ${line}`);
  }
  const reported = (found.reported || {}).cost_usd;
  if (typeof reported !== "number") lines.push("reported: the agent reported no cost");
  else if (found.reported_covers !== "conversation") lines.push(`reported: ${callMoney(reported)} at API prices, as reported by the agent`);
  else {
    const own = runReported(found);
    const rest = own === null ? "; this run's own cost is not known" : `; this run: ${callMoney(own)}`;
    lines.push(`reported: ${callMoney(reported)} at API prices for the conversation so far, as reported by the agent${rest}`);
  }
  return lines;
}

/** Dollars as a budget is read, as `elam budget` says them: cents, or four places below a dollar. */
export function usdWords(value) {
  const amount = Number(value) || 0;
  if (amount === 0 || Math.abs(amount) >= 1) {
    // toFixed rounds the number as stored, as Python does, so both say the same cents.
    const [whole, cents] = Math.abs(amount).toFixed(2).split(".");
    return `${amount < 0 ? "-" : ""}$${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",")}.${cents}`;
  }
  return `$${amount.toFixed(4)}`;
}

/** "$1.20 of $5.00 spent ($3.80 left)", with the calls a budget could not count. */
export function budgetWords(budget) {
  const spent = Number(budget.spent_usd || 0);
  const usd = Number(budget.usd || 0);
  let words = `${usdWords(spent)} of ${usdWords(usd)} spent`;
  words += spent >= usd ? " (used up)" : ` (${usdWords(Math.max(usd - spent, 0))} left)`;
  const unpriced = Number(budget.unpriced || 0);
  if (unpriced) words += `; ${unpriced} ${unpriced === 1 ? "call" : "calls"} with no estimate not counted`;
  return words;
}

/** What the judge column says for a worker run it has no verdict on. */
export function judgeWaitWords(row) {
  if (row.verdict) return null;
  if (row.judge) {
    const word = runState(row.judge).word;
    return word === "running" || word === "starting" ? "judging now" : `the judge ${word} with no verdict`;
  }
  const word = runState(row.worker).word;
  if (word === "running" || word === "starting") return "waits for the worker to finish";
  if (row.check && (row.check.result === null || row.check.result === undefined)) return "waits for the check";
  if (row.check && row.check.result !== "pass") return "not asked: the check did not pass";
  if (word !== "finished") return `not asked: the run ${word}`;
  return "not asked";
}

/** A time of day for a line such as "not answering since 4:58 AM", with the day when it
 * was not today. */
export function clockTime(moment, now = new Date()) {
  const time = moment.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  if (moment.toDateString() === now.toDateString()) return time;
  return moment.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + ", " + time;
}

/** The exact local time behind a short age such as "19m", for its label. */
export function exactTime(timestamp) {
  const moment = new Date(timestamp);
  if (!timestamp || Number.isNaN(moment.getTime())) return "";
  return moment.toLocaleString(undefined, {
    weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit",
  });
}

/** What approving a refused call lets through. A call named by its digest goes through once,
 *  as it is; only approving for the folder saves its rule, which lets every such call through. */
export function approvalWords(denial) {
  return denial.digest
    ? `approving lets this exact call through once; approving for the folder, every call of ${denial.rule}`
    : `approving allows: ${denial.rule}`;
}

/** What was refused and what approving it would allow, as `elam inbox` says it. */
export function denialLine(denial) {
  let allows = denial.rule
    ? approvalWords(denial)
    : denial.why_not || "no exact rule; cannot be approved as is";
  if (denial.note) allows += `; ${denial.note}`;
  return `${denial.tool_name}: ${denial.message || "refused"} (${allows})`;
}

/** The first of these paths, and how many more there are. */
function named(paths) {
  return paths.slice(0, 10).join(", ") + (paths.length > 10 ? ` and ${paths.length - 10} more` : "");
}

/** What a person should know before trusting a diff as the whole story, as `elam` says it. */
export function reviewNotes(data) {
  if (data && data.copies_deleted_at) {
    return [`note: ${copiesDeletedWords(data.copies_deleted_at)}, so this diff can no longer be shown`];
  }
  const notes = [];
  const unshown = (data && data.unshown) || [];
  // An item and a diff have a tree, a run the one it ended with.
  const tree = data && (data.tree === undefined ? data.tree_after : data.tree);
  const noDiff = Boolean(data) && data.compared === true && !tree;
  if (noDiff) {
    notes.push(
      "note: git is missing here, or took too long with this folder, so there is no diff; " +
        "a changed file is known by its size and time alone",
    );
  } else if (unshown.length) {
    notes.push(
      `changed, but not in the diff: ${named(unshown)} ` +
        "(too large, not readable, or a file that usually holds secrets)",
    );
  }
  const skipped = ((data && data.skipped) || []).filter((path) => !unshown.includes(path));
  if (skipped.length) notes.push(`left out, too large: ${skipped.join(", ")}`);
  if (data && data.compared === false) {
    notes.push(
      "note: Elamness did not compare this folder before and after the run (it may hold too many " +
        "files), so what changed in its files is not known",
    );
  } else if (data && data.plain && !noDiff) {
    notes.push(
      "note: this folder is not in git, so Elamness compares it with a copy of its own; " +
        "installed packages and caches (node_modules, .venv) are left out",
    );
  }
  const others = ((data && data.shared_with) || []).length;
  if (others) {
    notes.push(
      `note: ${plural(others, "other session")} ran in this folder during the run; ` +
        "the diff may include their changes",
    );
  }
  const drift = (data && data.drift) || [];
  if (drift.length) {
    notes.push(
      "note: changed in the folder between this conversation's runs, not by its agent: " + named(drift),
    );
  }
  if (data && data.starts_at_run) {
    notes.push(
      `note: this diff starts at run ${data.starts_at_run}` +
        " of the conversation: there is no copy of the folder from before it, so what changed " +
        "earlier is not shown",
    );
  }
  return notes;
}

// ------------------------------------------------------------- copies of folders
//
// What Elamness keeps to show what runs changed, said as `elam copies` says it.

/** The day of a time in the log, by this computer's calendar: "Jan 12, 2027". */
export function dayWords(when) {
  return new Date(when).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

/** Said where a diff was: when its copies were deleted. */
export function copiesDeletedWords(when) {
  return `Elamness deleted its copies of this folder on ${dayWords(when)}`;
}

/** Room on the disk, as a file manager counts it: "96 MB", "1.3 GB". */
export function diskWords(size) {
  const mb = size / 1e6;
  if (mb >= 1000) return `${(mb / 1000).toFixed(1)} GB`;
  if (mb >= 10 || !mb) return `${mb.toFixed(0)} MB`;
  return mb >= 0.1 ? `${mb.toFixed(1)} MB` : "under 0.1 MB";
}

/** Why conversations still need their copies: "2 waiting for you, 1 still running". */
export function neededWords(rows) {
  const counts = new Map();
  for (const row of rows) counts.set(row.why, (counts.get(row.why) || 0) + 1);
  return [...counts].sort((a, b) => b[1] - a[1]).map(([why, n]) => `${n} ${why}`).join(", ");
}

/** One folder's line: what its copies take, how many still need them, when the next go. */
export function copiesRowWords(row) {
  const words = [`${diskWords(row.bytes)}, ${plural(row.conversations, "conversation")}`];
  if (row.needed.length) words.push(`still needed: ${neededWords(row.needed)}`);
  if (row.next_deletion) words.push(`the next go on ${dayWords(row.next_deletion)}`);
  return words.join("; ");
}

/** Runs, checks and landings: "2 agents, 1 check and 1 landing". Empty when there are none. */
export function countedWords(counts) {
  const found = [["runs", "agent"], ["checks", "check"], ["landings", "landing"], ["trials", "trial"]]
    .filter(([key]) => counts && counts[key])
    .map(([key, word]) => plural(counts[key], word));
  return found.length > 1 ? `${found.slice(0, -1).join(", ")} and ${found.at(-1)}` : found.join("");
}

/** What stopping the daemon would do, before the person says yes. */
export function stopAskWords(counts) {
  const said = countedWords(counts);
  const start = "Elamness runs again only when you start it.";
  if (!said) return `Nothing is at work, and what waits for you stays. ${start}`;
  return `This interrupts ${said}. What was done so far is kept, and can go on from Today afterwards. ${start}`;
}

/** What a deletion would do, from its dry run, before the person says yes. */
export function copiesAskWords(found) {
  const going = found.deleted.length;
  const kept = found.kept.length ? ` Kept: ${neededWords(found.kept)}.` : "";
  if (!going && !found.freed_bytes) return `Nothing to delete.${kept}`;
  if (!going) return `Deletes ${diskWords(found.freed_bytes)} of no conversation any more.${kept}`;
  return `Deletes the copies of ${plural(going, "conversation")} and frees ${diskWords(found.freed_bytes)}. Their diffs can no longer be shown after that.${kept}`;
}

/** What a deletion did. */
export function copiesDoneWords(found) {
  const going = found.deleted.length;
  const freed = diskWords(found.freed_bytes);
  const words = going ? `Deleted the copies of ${plural(going, "conversation")}, which freed ${freed}.` : `Deleted ${freed} of no conversation any more.`;
  if (!found.unfinished.length) return words;
  return `${words} Not finished in ${found.unfinished.join(", ")}; Elamness goes on with it by itself.`;
}

/** A command that ran outside the diff, with whether it worked. */
export function effectLine(effect) {
  const mark = effect.ok === true ? "ok" : effect.ok === false ? "failed" : "?";
  return `${mark}  ${effect.what}`;
}

// ----------------------------------------------------------- plans and verdicts

/** A plan point's state in a few words, as `elam plan show` says it. */
export function pointWords(point) {
  const state = point.state;
  if (state === "contested" && point.ran_out) return "contested, still open when the send-backs ran out";
  if (state === "contested" && point.kept) return "contested, kept by the judge";
  const words = {
    open: "open",
    accepted: "accepted by the planner",
    contested: "contested by the planner",
    withdrawn: "withdrawn by the judge",
    remark: "a remark; it does not block",
  };
  return words[state] || String(state);
}

// What a judge says of one thing the task asked for, and the mark beside it.
const REQUIREMENT_STATES = { met: ["Met", "pass"], not_met: ["Not met", "fail"], unclear: ["Cannot tell", "wait"] };

/** A judge's list of what was asked, those still open first: [{word, tone, what, why}]. */
export function requirementRows(entry) {
  const listed = Array.isArray(entry && entry.requirements) ? entry.requirements : [];
  const order = ["not_met", "unclear", "met"];
  return listed
    .filter((one) => one && REQUIREMENT_STATES[one.state])
    .sort((a, b) => order.indexOf(a.state) - order.indexOf(b.state))
    .map((one) => ({
      word: REQUIREMENT_STATES[one.state][0],
      tone: REQUIREMENT_STATES[one.state][1],
      what: String(one.what || ""),
      why: String(one.why || ""),
    }));
}

/** The same list in a few words, as `elam` says it: "3 of 5 requirements met, 1 not met,
 * 1 it cannot tell"; "" when the judge gave none. */
export function requirementWords(requirements) {
  const rows = requirementRows({ requirements });
  if (!rows.length) return "";
  const count = (tone) => rows.filter((row) => row.tone === tone).length;
  let words = `${count("pass")} of ${plural(rows.length, "requirement")} met`;
  if (count("fail")) words += `, ${count("fail")} not met`;
  if (count("wait")) words += `, ${count("wait")} it cannot tell`;
  return words;
}

/** A verdict's notes without the lines its list already shows. */
export function verdictNotes(entry) {
  const notes = String(entry.notes || "").trim();
  if (!requirementRows(entry).length) return notes;
  return notes.split("\n").filter((line) => !/^(Not met|Cannot tell): /.test(line)).join("\n").trim();
}

const PLAN_NEXT = { revise: "back to the planner", start: "the worker starts", ask: "over to you" };
const JUDGE_NEXT = {
  sent_back: "sent back to the worker",
  review: "over to you",
  done: "nothing left to review",
};

/** One round of a plan's judge, in a line. */
export function planVerdictWords(entry) {
  const round = Number(entry.round || 0) + 1;
  if (entry.verdict === "none") return `round ${round}: no verdict: ${entry.why}`;
  const read = entry.read_code ? "read the code" : "did not read the code";
  const then = PLAN_NEXT[entry.next];
  return `round ${round}: ${entry.verdict}, ${read}` + (then ? `; ${then}` : "");
}

/** One verdict on a worker's result: what the judge said and what happened next. */
export function verdictWords(entry) {
  const said = { pass: "pass", revise: "revise" }[entry.verdict] || "no verdict";
  const round = Number(entry.round || 0) + 1;
  const who = [entry.harness, entry.model].filter(Boolean).join("/");
  let line = `round ${round}${who ? ` (${who})` : ""}: ${said}`;
  if (entry.why) line += ` (${entry.why})`;
  const counted = requirementWords(entry.requirements);
  if (counted) line += `, ${counted}`;
  const then = JUDGE_NEXT[entry.next];
  if (then) line += `; ${then}`;
  return line;
}

const CHECK_NEXT = {
  sent_back: "sent back to the worker",
  judge: "on to the judge",
  review: "over to you",
  done: "nothing left to review",
  permission: "over to you, with the refused calls",
};

/** How one check ended, and what happened next, in a line. As `elam` says it. */
export function checkWords(entry) {
  const data = entry || {};
  const seconds = typeof data.seconds === "number" ? `, ${data.seconds.toFixed(1)} s` : "";
  const number = data.number === null || data.number === undefined ? "" : `, number ${data.number}`;
  const words = {
    pass: `passed (exit 0${number}${seconds})`,
    fail: `failed (exit ${data.exit_code}${number}${seconds})`,
    timeout: `timed out${seconds}`,
    no_number: `exit 0 but no number on its last line${seconds}`,
    empty: `exit 0 but no test passed${seconds}`,
    fixed_changed: `not run: fixed paths changed: ${(data.fixed_paths || []).join(", ")}`,
    tampered: protectedWords(data.appeared || []),
    error: `could not run: ${data.why}`,
    cancelled: "cancelled",
    interrupted: `interrupted: ${data.why}`,
  };
  let line = data.result === null || data.result === undefined ? "running" : words[data.result] || String(data.result);
  if (data.unsandboxed) line += " (no sandbox)";
  if (data.tests) line += `; tests: ${testWords(data.tests)}`;
  const then = CHECK_NEXT[data.next];
  if (then) line += `; ${then}`;
  return line;
}

/** What a check's test summaries said they ran: "12 passed, 1 skipped", or "no test ran". */
export function testWords(tests) {
  const passed = Number(tests.passed || 0);
  const failed = Number(tests.failed || 0);
  const skipped = Number(tests.skipped || 0);
  if (!passed && !failed && !skipped) return "no test ran";
  return [`${passed} passed`, failed ? `${failed} failed` : null, skipped ? `${skipped} skipped` : null].filter(Boolean).join(", ");
}

/**
 * What the check did on a clean copy of the folder as it was before the conversation, or
 * null when it was not run there. A copy that lacked files git ignores (installed
 * packages, say) is named, since a fail there may only mean they were missing.
 */
export function baseWords(base) {
  if (!base || !base.result) return null;
  if (base.result === "pass") return "Before this conversation it passed, on a clean copy of the folder as it was.";
  const exit = base.exit_code === null || base.exit_code === undefined ? "" : `, exit ${base.exit_code}`;
  let line = `Before this conversation it did not pass either (${base.result}${exit}).`;
  const lacked = Array.isArray(base.lacked) ? base.lacked : null;
  if (lacked === null) line += " Whether that copy lacked files git ignores could not be told.";
  else if (lacked.length) {
    const total = Number(base.lacked_total || lacked.length);
    const more = total > 5 ? ` and ${total - 5} more` : "";
    line += ` That copy lacked what git ignores and this folder has: ${lacked.slice(0, 5).join(", ")}${more}.`;
  }
  return line;
}

// ---------------------------------------------------------------------- events

function short(value, limit = 160) {
  const text = typeof value === "string" ? value : JSON.stringify(value === undefined ? {} : value);
  // Shown first, so a separator or byte order mark that counts as a space is named.
  const flat = visible(text).split(/\s+/).filter(Boolean).join(" ");
  return flat.length <= limit ? flat : flat.slice(0, limit - 3) + "...";
}
export { short };

function who(setup) {
  return [setup && setup.harness, setup && setup.model].filter(Boolean).join("/");
}

// A plan's windows as Claude Code names them, in the words of a sentence.
const PLAN_WINDOWS = {
  five_hour: "5-hour window",
  seven_day: "weekly window",
  seven_day_opus: "weekly window for Opus",
  seven_day_sonnet: "weekly window for Sonnet",
};

/** Plan limits as the agent reported them, or null when there is nothing to warn about: also,
 * given `now`, once the window has reset, since what is used of the new one is not known. */
export function limitsLine(data, now = null) {
  const status = data && data.status;
  if (status === undefined || status === null || status === "allowed") return null;
  const resetsAt = Date.parse(data.resets_at);
  if (now !== null && resetsAt <= now) return null;
  const agent = AGENT_NAMES[data.harness] || data.harness || "the agent";
  const window = PLAN_WINDOWS[data.window] || (data.window ? `${data.window} window` : "current window");
  const used = typeof data.utilization === "number" ? `${Math.round(data.utilization * 100)}% of the ${window} used` : null;
  const said = status === "rejected" ? `the ${window} is used up`
    : used || (status === "allowed_warning" ? `the ${window} is nearly used up` : `${status} (${window})`);
  return `${agent}'s plan: ${said}` + (resetsAt ? `, resets ${clockTime(new Date(resetsAt))}` : "");
}

/** What is wrong, each {text, limit}: a log that cannot be written first, since it stops every
 * run, then the plans' limits, which the rings at the top show too. */
export function healthWarnings(health, now = Date.now()) {
  const found = [];
  if (health.log_error) {
    found.push({ text: `${health.log_error}. Nothing new starts until it can, and what runs is stopped.` });
  }
  for (const data of Object.values(health.limits || {})) {
    const text = limitsLine(data, now);
    if (text) found.push({ text, limit: true });
  }
  return found;
}

/** A run's peak memory, in the words `elam show` uses; null when it was not measured. */
export function memoryWords(peak) {
  if (typeof peak !== "number" || !(peak > 0)) return null;
  const mb = peak / 1024 ** 2;
  return mb >= 1000 ? `about ${(mb / 1024).toFixed(1)} GB` : `about ${Math.max(mb, 1).toFixed(0)} MB`;
}

function finishedLine(data) {
  if (!data.ok) {
    const said = short(data.error || data.result || "", 400);
    const name = failureWords(data.failure);
    if (!name) return `failed: ${said}`;
    const lead = PROVIDER_FAILURES.has(data.failure.class) ? "stopped by the provider" : "failed";
    return `${lead}: ${name}${said ? ` (${said})` : ""}`;
  }
  const bits = [];
  if (data.num_turns !== undefined && data.num_turns !== null) bits.push(plural(data.num_turns, "turn"));
  if (data.changed_files === null) bits.push("changed files not known");
  else if (data.changed_files !== undefined) bits.push(plural(data.changed_files, "changed file"));
  if (data.effects_total) bits.push(`${plural(data.effects_total, "command")} outside the diff`);
  if (data.denials) bits.push(plural(data.denials, "refused call"));
  // This run's own cost first (`cost_run_usd`, or `query_cost_usd` in logs from before it),
  // then the agent's total, which after a resume can cover the whole conversation.
  const own = [data.cost_run_usd, data.query_cost_usd].find((value) => typeof value === "number");
  if (own !== undefined) bits.push(`$${own.toFixed(4)} for this query at API prices`);
  else if (typeof data.cost_usd === "number" && data.cost_covers === "conversation") {
    bits.push(`$${data.cost_usd.toFixed(4)} at API prices for the conversation so far (this query not known)`);
  } else if (typeof data.cost_usd === "number") bits.push(`$${data.cost_usd.toFixed(4)} at API prices (provider total)`);
  return "finished" + (bits.length ? "  " + bits.join(", ") : "");
}

/**
 * One event as {kind, text}, or null for events not worth a line. `kind` is one of
 * a fixed set, so the page can turn it into a CSS class without trusting the event.
 */
export function eventLine(event) {
  const type = event.type;
  const data = mendStored(type, event.data || {});
  const line = (kind, text) => ({ kind, text });
  switch (type) {
    case "session.created": {
      if (data.role === "planner") return line("created", `planner ${event.session_id}  ${who(data)}`);
      if (data.role === "judge" && data.plan_id) {
        return line("created", `plan judge ${event.session_id}  ${who(data)}  checks ${data.plan_id}`);
      }
      if (data.role === "judge") {
        return line("created", `judge ${event.session_id}  ${who(data)}  reads ${data.judges}`);
      }
      let text = `session ${event.session_id}  ${who(data)}  in ${data.cwd}`;
      if (data.trial_id) text += `  (for trial ${data.trial_id}: ${trialRunName(data.trial)})`;
      if (data.parent_id) text += `  (continues ${data.parent_id})`;
      for (const rule of data.default_rules || []) text += `\nallowing  ${rule}  (it is a workspace of its own)`;
      for (const rule of data.saved_rules || []) text += `\nallowing  ${rule}  (saved for this folder)`;
      if ((data.env_granted || []).length) text += `\npassing   ${data.env_granted.join(", ")}`;
      return line("created", text);
    }
    case "session.baseline": {
      const others = (data.shared_with || []).length;
      return others
        ? line("note", `note: ${plural(others, "other session")} ${others === 1 ? "is" : "are"} running in this folder`)
        : null;
    }
    case "session.started": {
      const bits = [];
      if (data.model) bits.push(`model ${data.model}`);
      if (data.permission_mode) bits.push(modeWords(data.permission_mode));
      return line("started", "started" + (bits.length ? "  " + bits.join(", ") : ""));
    }
    case "session.message":
      return line("message", String(data.text || ""));
    case "session.tool_call":
      return line("tool", `> ${data.name}  ${short(data.input, 400)}`);
    case "session.tool_result":
      return data.is_error ? line("error", `! tool error  ${short(data.content || "", 400)}`) : null;
    case "session.permission_denied": {
      let text = `x refused  ${data.tool_name}  ${short(data.input, 400)}`;
      text += data.rule ? `\n  ${approvalWords(data)}` : data.why_not ? `\n  ${data.why_not}` : "";
      if (data.note) text += `\n  ${data.note}`;
      return line("refused", text);
    }
    case "session.finished":
      return line(data.ok ? "finished" : "failed", finishedLine(data));
    case "session.failed":
      return line("failed", `failed: ${short(data.error || "", 400)}`);
    case "session.cancelled":
      if (data.by === "budget") return line("failed", `stopped: its model call used up the folder's budget (${budgetWords(data)})`);
      return line("failed", "cancelled");
    case "session.interrupted":
      return line("failed", `interrupted: ${data.error || ""}`);
    case "judge.verdict": {
      let text = `verdict  ${verdictWords(data)}`;
      const notes = String(data.notes || "").trim();
      if (notes) text += "\n" + notes;
      return line("verdict", text);
    }
    case "check.started": {
      const where = data.unsandboxed ? "no sandbox" : `sandbox: ${data.sandbox || "none found"}`;
      return line("note", `check  ${data.command}  (round ${Number(data.round || 0) + 1}, ${where})`);
    }
    case "check.finished": {
      let text = `check  ${checkWords(data)}`;
      const output = String(data.output || "");
      if (data.result !== "pass" && output.trim()) text += "\n" + output.replace(/\n$/, "");
      return line("verdict", text);
    }
    case "plan.requested":
      return line(
        "plan",
        `plan ${data.plan_id}  planner ${who(data.planner)}, judge ${who(data.judge)}, ` +
          `up to ${plural(data.send_backs, "send-back")}` +
          (data.start === "ask" ? "; the worker waits for you" : ""),
      );
    case "plan.drafted": {
      const text = String(data.text || "");
      let out = `plan round ${Number(data.round || 0) + 1} drafted: ${plural(text.split("\n").length, "line")}`;
      if (!String(data.done_when || "").trim()) out += ", no DONE WHEN list";
      for (const said of data.answers || []) {
        out += `\n  point ${said.point} ${said.answer}${said.reason ? `: ${said.reason}` : ""}`;
      }
      return line("plan", out);
    }
    case "plan.verdict": {
      let out = `plan verdict  ${planVerdictWords(data)}`;
      for (const point of data.points || []) {
        out += `\n  point ${point.id}${point.blocking ? "" : " (a remark)"}: ${point.text}`;
      }
      return line("plan", out);
    }
    case "plan.settled":
      return line(
        "plan",
        data.outcome === "started"
          ? `plan ${data.plan_id} settled: the worker ${data.session_id} started`
          : `plan ${data.plan_id} settled: ${data.outcome}; nothing was started`,
      );
    case "inbox.opened":
      return line("inbox", `inbox  [${data.kind}] ${data.title}  (${data.item_id})`);
    case "inbox.resolved":
      return line(
        "inbox",
        `inbox  ${data.item_id} resolved: ${data.decision}` +
          (data.continued_session_id ? `, continued as ${data.continued_session_id}` : ""),
      );
    case "trial.run_counted": {
      const [, word] = RUN_MARKS[data.outcome] || ["", String(data.outcome || "")];
      return line("note", `counted for trial ${data.trial_id}: ${word}${data.why ? `, ${data.why}` : ""}`);
    }
    case "harness.limits": {
      const text = limitsLine(data);
      return text ? line("note", text) : null;
    }
    default:
      return null;
  }
}

// ------------------------------------------------------------------- landings

const LANDING_STATES = {
  queued: "queued",
  running: "running",
  landed: "landed",
  nothing: "nothing to land",
  conflict: "conflict",
  check_failed: "check failed",
  target_moved: "target moved",
  blocked: "git would not fast-forward the checkout",
  error: "error",
  interrupted: "interrupted",
  cancelled: "cancelled",
};

/** One line on a conversation's latest landing: its state, or how it ended and why. */
export function landingLine(landing) {
  if (!landing) return "";
  const state = LANDING_STATES[landing.status] || String(landing.status);
  let line = `Latest landing ${landing.id}: ${state}, onto ${landing.onto}`;
  if (landing.status === "landed") {
    const how = landing.merged ? "a merge" : "a fast-forward";
    line += ` (${how} to ${String(landing.tip_after || "").slice(0, 12)})`;
  } else if (landing.why && landing.status !== "queued" && landing.status !== "running") {
    line += `: ${short(landing.why, 300)}`;
  }
  return line;
}

// ---------------------------------------------------------------------- times

/** How long ago a timestamp was, in one short unit. */
export function age(timestamp, now = Date.now()) {
  const then = Date.parse(timestamp);
  if (Number.isNaN(then)) return "?";
  const seconds = Math.max(0, Math.floor((now - then) / 1000));
  for (const [size, unit] of [
    [86400, "d"],
    [3600, "h"],
    [60, "m"],
  ]) {
    if (seconds >= size) return `${Math.floor(seconds / size)}${unit}`;
  }
  return `${seconds}s`;
}

// --------------------------------------------------------------- a new run

function agent(harness, model) {
  return { harness, model: model ? model : null };
}

function count(value, name) {
  if (value === "" || value === null || value === undefined) return null;
  const number = Number(value);
  if (!Number.isInteger(number) || number < 0) throw new Error(`${name} must be a whole number`);
  return number;
}

/**
 * The body `POST /v1/sessions` wants for the new-run form, built with the same
 * rules as `elam run`. Throws an Error whose message can be shown as it is.
 */
export function runBody(form) {
  const harness = String(form.harness || "").trim();
  if (!harness) throw new Error("choose an agent");
  const prompt = String(form.prompt || "");
  if (!prompt.trim()) throw new Error("write a prompt");
  const model = String(form.model || "").trim();
  const allow = ruleLines(form.allow);
  const env = [];
  for (const grant of form.grants || []) {
    if (!GRANTS[grant]) throw new Error(`unknown grant: ${grant}`);
    for (const name of GRANTS[grant]) if (!env.includes(name)) env.push(name);
  }
  const judgeForm = form.judge || {};
  const judgeHarness = String(judgeForm.harness || "").trim();
  const judgeSendBacks = count(judgeForm.sendBacks, "the judge's send-backs");
  let judge = null;
  if (judgeHarness) {
    judge = agent(judgeHarness, String(judgeForm.model || "").trim());
    if (judgeSendBacks !== null) judge.send_backs = judgeSendBacks;
  } else if (judgeSendBacks !== null) {
    throw new Error("send-backs need a judge");
  }
  // A check: a command that says whether the work is done, as elam run --check sends it.
  const checkForm = form.check || {};
  const checkCommand = String(checkForm.command || "").trim();
  const checkSendBacks = count(checkForm.sendBacks, "the check's send-backs");
  if (!checkCommand && checkSendBacks !== null) throw new Error("send-backs for a check need its command");
  const body = { harness, prompt, model: model || null, allow_tools: allow, env };
  body.default_rules = form.defaultRules !== false;
  body.judge = judge;
  if (checkCommand) {
    body.check = { command: checkCommand };
    if (checkSendBacks !== null) body.check.send_backs = checkSendBacks;
  }
  const planForm = form.plan || {};
  const plannerHarness = String((planForm.planner || {}).harness || "").trim();
  const planJudgeHarness = String((planForm.judge || {}).harness || "").trim();
  if (planForm.on || plannerHarness || planJudgeHarness || planForm.ask) {
    let planner;
    if (plannerHarness) planner = agent(plannerHarness, String(planForm.planner.model || "").trim());
    else if (judge) planner = agent(judge.harness, judge.model);
    else throw new Error("a plan needs a planner: choose one, or a judge, who then plans as well");
    const plan = {
      planner,
      judge: planJudgeHarness
        ? agent(planJudgeHarness, String(planForm.judge.model || "").trim())
        : agent(harness, model),
      start: planForm.ask ? "ask" : "auto",
    };
    const sendBacks = count(planForm.sendBacks, "the plan's send-backs");
    if (sendBacks !== null) plan.send_backs = sendBacks;
    body.plan = plan;
  }
  if (form.place === "workspace") {
    if (!form.workspaceId) throw new Error("choose a workspace");
    body.workspace_id = form.workspaceId;
  } else body.cwd = fullPath(form.cwd, "the folder");
  return body;
}

function fullPath(value, what) {
  const path = String(value || "").trim();
  if (!/^(\/|[A-Za-z]:[\\/])/.test(path)) {
    throw new Error(`give ${what} as a full path, starting with / (or C:\\ on Windows)`);
  }
  return path;
}

function ruleLines(text) {
  return String(text || "").split("\n").map((rule) => rule.trim()).filter(Boolean);
}

function newest(rows) {
  return [...rows].sort((one, other) => (Date.parse(other.created_at) || 0) - (Date.parse(one.created_at) || 0))[0];
}

// A run of the demo agent does not count: a real task does not belong in its practice project.
function realWork(sessions) {
  return (sessions || []).filter((one) => one.cwd && one.harness !== "mock" && (!one.role || one.role === "worker"));
}

/** The folder the newest run worked in, to offer for the next. */
export function newestFolder(sessions) {
  const last = newest(realWork(sessions).filter((one) => !one.workspace_id));
  return last ? last.cwd : "";
}

/** The project of the newest run that had a check, to offer for a trial. */
export function checkedFolder(sessions) {
  const last = newest(realWork(sessions).filter((one) => one.check));
  return last ? last.folder || last.cwd : "";
}

/** A query string from the given values, leaving out empty ones. */
export function query(params) {
  const parts = [];
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === "") continue;
    parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`);
  }
  return parts.length ? "?" + parts.join("&") : "";
}

// --------------------------------------------------------------- skill trials

// Where a trial stands or, once it is over, what it showed, with the dot that goes with it.
const TRIAL_STATES = {
  preparing: ["getting ready", "running"],
  ready: ["waits for your yes", "stopped"],
  running: ["running", "running"],
  paused: ["waits", "stopped"],
  cancelled: ["stopped", "idle"],
  impossible: ["could not be tried", "failed"],
  helped: ["helped", "finished"],
  hurt: ["hurt", "failed"],
  no_difference: ["no difference", "idle"],
};
const TRIAL_OPEN = new Set(["preparing", "ready", "running", "paused"]);

export function trialState(trial) {
  const name = (trial.result && trial.result.word) || trial.status;
  const [word, dot] = TRIAL_STATES[name] || [String(name || "unknown"), "idle"];
  return { word, dot };
}

/** What a person can do about a trial, by where it stands. */
export function trialActions(trial) {
  const yes = (label) => ({ verb: "start", label });
  const no = (label) => ({ verb: "cancel", label });
  if (trial.status === "ready") return [yes("Start the trial"), no("Drop it")];
  if (trial.status === "paused") return [yes("Go on"), no("Stop the trial")];
  if (trial.status === "preparing" || trial.status === "running") return [no("Stop the trial")];
  return [];
}

/** A trial in a list: how its runs went on each side, or how many of them there are. */
export function trialWords(trial) {
  const { with: has = {}, without: lacks = {} } = trial.sides || {};
  if (trial.status === "finished") return `${has.passed} of ${has.runs} passed with it, ${lacks.passed} of ${lacks.runs} without it`;
  if (trial.status === "ready") return plural(trial.planned, "run");
  return trial.planned && trial.started_at ? `${trial.counted} of ${plural(trial.planned, "run")}` : "";
}

/** The two sides of a trial as bars: how many of the runs that had an answer passed. */
export function trialBars(trial) {
  const bar = (name, label) => {
    const side = (trial.sides && trial.sides[name]) || { runs: 0, passed: 0 };
    return { label, percent: side.runs ? percent(side.passed, side.runs) : 0, words: side.runs ? `${side.passed} of ${side.runs} passed` : "none yet" };
  };
  return [bar("with", "With the skill"), bar("without", "Without it")];
}

const RUN_MARKS = { passed: ["✓", "passed"], failed: ["✕", "failed"], no_answer: ["–", "no answer"] };

/** Which run of a trial it is: "task 2 with the skill, run 1". */
export function trialRunName(run) {
  return run ? `task ${run.task} ${run.side} the skill, run ${run.number}` : "";
}

function trialRun(run) {
  const [mark, word] = RUN_MARKS[run.outcome] || ["", String(run.status || "running")];
  const bits = [word + (run.why ? `, ${run.why}` : "")];
  if (typeof run.seconds === "number") bits.push(durationWords(run.seconds, 1));
  if (typeof run.cost_usd === "number") bits.push(`$${run.cost_usd.toFixed(2)} ${run.cost_reported ? "reported" : "estimated"}`);
  if (run.outcome && run.side === "with" && !run.opened) bits.push("never opened the skill");
  if (run.denials) bits.push(plural(run.denials, "refused call"));
  const name = `run ${run.number} ${run.side} the skill`;
  return { id: run.session_id, kind: run.outcome || "running", mark, words: `${name}: ${bits.join("; ")}` };
}

/** A trial's runs task by task, those with the skill beside those without it. While it is
 * open the runs still to come have their places too. */
export function trialRows(trial) {
  const side = (task, name) => {
    const runs = (trial.runs || []).filter((run) => run.task === task.number && run.side === name)
      .sort((one, other) => one.number - other.number);
    const answered = runs.filter((run) => run.outcome === "passed" || run.outcome === "failed").length;
    const passed = runs.filter((run) => run.outcome === "passed").length;
    const going = runs.filter((run) => !run.outcome).length;
    return {
      runs: runs.map(trialRun),
      ahead: TRIAL_OPEN.has(trial.status) ? Math.max(0, trial.times - answered - going) : 0,
      words: answered ? `${passed} of ${answered}` : "",
    };
  };
  return (trial.tasks || []).filter((task) => task.fits).slice(0, trial.wanted).map((task) => ({
    number: task.number,
    id: task.session_id,
    prompt: short(task.prompt, 160),
    note: task.why || "",
    with: side(task, "with"),
    without: side(task, "without"),
  }));
}

/** The past tasks a trial looked at and does not use, each with why. */
export function trialLeftOut(trial) {
  return (trial.tasks || []).filter((task) => task.fits === false)
    .map((task) => ({ number: task.number, id: task.session_id, prompt: short(task.prompt, 160), why: task.why || "" }));
}

/** What was found in a folder for a trial, in words: how many past tasks can be run again, and
 * why the other conversations in it cannot. */
export function pastTaskWords(found) {
  const many = found.tasks.length;
  const lines = [many ? `${plural(many, "past task")} here can be run again.` : "No past task here can be run again."];
  for (const [why, number] of Object.entries(found.others || {})) {
    lines.push(`${plural(number, "other conversation")} cannot be: ${why}.`);
  }
  if (!many) lines.push("A run you start with a test command, under its advanced options, can be used here later.");
  return lines;
}

/** The skills a trial in a folder could be about, for the agent that would do it: the one
 * chosen, or else the one that did the newest of the past tasks. */
export function skillChoices(found, harness = "") {
  const agentName = harness || (newest(found.tasks) || {}).harness;
  return (found.skills || []).filter((skill) => skill.harness === agentName)
    .map((skill) => ({ name: skill.name, words: skill.description ? `${skill.name}: ${short(skill.description, 90)}` : skill.name }));
}

/** What an earlier trial was asked for, as the fields of the form have it. Its skill goes by
 * its folder, which is right wherever the agent finds it. */
export function trialAsked(trial) {
  return {
    folder: trial.skill.source || "",
    harness: trial.harness || "",
    model: trial.model || "",
    tasks: String(trial.wanted || ""),
    times: String(trial.times || ""),
    setup: trial.setup || "",
    minutes: trial.minutes ? String(trial.minutes) : "",
    allow: (trial.allow_tools || []).join("\n"),
  };
}

/** The body `POST /v1/trials` wants for the form that begins a trial. Throws an Error whose
 * message can be shown as it is. */
export function trialBody(form) {
  const cwd = fullPath(form.cwd, "the project folder");
  const skill = form.folder === undefined ? String(form.skill || "").trim() : fullPath(form.folder, "the skill's folder");
  if (!skill) throw new Error("choose a skill");
  const minutes = String(form.minutes || "").trim();
  if (minutes && !(Number(minutes) > 0)) throw new Error("the minutes of a run must be a number above 0");
  return {
    cwd,
    skill,
    sessions: form.sessions || [],
    tasks: count(form.tasks, "the number of past tasks"),
    times: count(form.times, "the number of runs"),
    harness: form.harness || null,
    model: String(form.model || "").trim() || null,
    allow_tools: ruleLines(form.allow),
    setup: String(form.setup || "").trim() || null,
    minutes: minutes ? Number(minutes) : null,
  };
}

// ------------------------------------------------------------------ scorecard
// The same words as `elam score`: counts out of a total, never percentages, and "-"
// where a column has nothing to say.

export const SCORE_AGENT_HEADERS = [
  "Agent",
  "Conversations",
  "Runs",
  "Open",
  "Stopped",
  "Accepted",
  "First time",
  "Sent back",
  "Check: first",
  "Later",
  "Not passed",
  "Refused",
  "Cost",
  "Time",
];
export const SCORE_JUDGE_HEADERS = ["Judge", "Verdicts", "Put to you", "Agreed with you", "Cost"];
export const SCORE_NOTES = [
  "Cost is what each agent reported, at API prices; a subscription is not billed per run.",
  "Agreement counts only the verdicts put before you that you then decided.",
  "Solved means the attempt passed the task's check, its judge, or both when it had both.",
  "Stopped means its provider stopped the newest run (signed out, plan limit, no credits); it is left out of open, accepted and solved.",
];

/** A count out of a total, "3 of 4", or "-" when there is nothing to count. */
export function outOf(count, total) {
  return total ? `${count} of ${total}` : "-";
}

function agentName(row) {
  return [row.harness, row.model].filter(Boolean).join("/") || "-";
}

/** What the runs cost as their agents reported it, saying when some did not. */
export function costWords(row, runs) {
  if (row.cost_usd === null || row.cost_usd === undefined) return "-";
  let words = "$" + Number(row.cost_usd).toFixed(4);
  if ((row.cost_runs || 0) < runs) words += ` (${row.cost_runs || 0} of ${runs} runs)`;
  return words;
}

/** A length of time in its two largest units, or "-" when no run has ended. */
export function durationWords(seconds, timed) {
  if (!timed) return "-";
  const whole = Math.round(Number(seconds) || 0);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const secs = whole % 60;
  const two = (n) => String(n).padStart(2, "0");
  if (hours) return `${hours}h ${two(minutes)}m`;
  if (minutes) return `${minutes}m ${two(secs)}s`;
  return `${secs}s`;
}

/** Conversations whose check never passed, saying how many are not failures of the work. */
export function notPassedWords(row) {
  const words = outOf(row.check_not_passed, row.checked);
  const apart = [];
  if (row.check_no_result) apart.push(`${row.check_no_result} no result`);
  if (row.check_pending) apart.push(`${row.check_pending} running`);
  return apart.length ? `${words} (${apart.join(", ")})` : words;
}

/** A whole percent of a total, 0 to 100, or null when there is nothing to count. */
export function percent(count, total) {
  if (!total) return null;
  return Math.max(0, Math.min(100, Math.round((100 * count) / total)));
}

function money(value) {
  if (value === null || value === undefined) return "-";
  const number = Number(value);
  return "$" + number.toFixed(number >= 10 ? 0 : 2);
}

/**
 * One agent in a folder, as the Evals view leads with it: what share of its closed
 * conversations you accepted, how often its check passed first time, and what an accepted
 * change cost in money and agent time. `partial` says the cost covers only some runs.
 */
export function evalAgent(row) {
  const accepted = Number(row.accepted) || 0;
  const cost = row.cost_usd === null || row.cost_usd === undefined ? null : Number(row.cost_usd);
  const partial = cost !== null && (row.cost_runs || 0) < row.runs;
  return {
    name: agentName(row),
    accepted: { words: outOf(accepted, row.closed), percent: percent(accepted, row.closed) },
    firstTime: { words: outOf(row.accepted_first_time, accepted), percent: percent(row.accepted_first_time, accepted) },
    checkFirst: { words: outOf(row.check_passed_first, row.checked), percent: percent(row.check_passed_first, row.checked) },
    sentBack: String(row.sent_back),
    costEach: accepted && cost !== null ? (partial ? "at least " : "") + money(cost / accepted) : "-",
    timeEach: accepted && row.timed_runs ? durationWords(row.seconds / accepted, 1) : "-",
    open: row.open,
    stopped: row.provider || 0,
    notStarted: row.not_started || 0,
    conversations: row.conversations,
  };
}

export const TASK_AGENT_HEADERS = ["Agent", "Attempts", "Solved", "First try", "Failed", "No result", "Stopped", "Not started", "Running"];
export const PAIR_HEADERS = ["A", "B", "Tasks", "Both", "A only", "B only", "Neither", "No result", "You kept"];

/** One agent over every attempt tasks scheduled for it, started or not, as strings. */
export function taskAgentCells(row) {
  return [
    agentName(row),
    String(row.scheduled),
    outOf(row.solved, row.scheduled - (row.provider || 0)),
    outOf(row.solved_first_try, row.solved),
    String(row.failed),
    String(row.no_result),
    String(row.provider || 0),
    String(row.not_started),
    String(row.pending),
  ];
}

/** Agents with at least one attempt on a task that has a check or a judge. */
export function gradedTaskAgents(rows) {
  return (Array.isArray(rows) ? rows : []).filter((row) => row.scheduled > (row.ungraded || 0));
}

/** Two agents on the tasks both were given, as strings. */
export function pairCells(row) {
  return [
    agentName(row.a),
    agentName(row.b),
    String(row.tasks),
    String(row.both),
    String(row.a_only),
    String(row.b_only),
    String(row.neither),
    String((row.no_result || 0) + (row.pending || 0)),
    row.both ? `A ${row.chose_a}, B ${row.chose_b}` : "-",
  ];
}

const TASK_OUTCOME_WORDS = {
  solved: "solved",
  failed: "failed",
  no_result: "no result",
  provider: "stopped by the provider",
  not_started: "not started",
  pending: "running",
  ungraded: "not graded",
};

/**
 * The tasks of a folder as a grid: one column per agent, one row per task, newest first.
 * Each cell is {words, kind} for that agent's first attempt, or null when the task did
 * not go to that agent. `kind` is the outcome, for the cell's color.
 */
export function taskGrid(tasks, limit = 30) {
  const list = Array.isArray(tasks) ? tasks : [];
  const agents = [];
  for (const task of list) {
    for (const attempt of task.attempts || []) {
      const name = agentName(attempt);
      if (!agents.includes(name)) agents.push(name);
    }
  }
  agents.sort();
  const rows = list
    .slice()
    .reverse()
    .slice(0, limit)
    .map((task) => {
      const cells = agents.map(() => null);
      for (const attempt of task.attempts || []) {
        const at = agents.indexOf(agentName(attempt));
        if (cells[at]) continue;
        let words = TASK_OUTCOME_WORDS[attempt.outcome] || String(attempt.outcome);
        if (attempt.outcome === "solved" && !attempt.first_try) words += " after a send-back";
        if (attempt.chosen) words += ", kept";
        cells[at] = { words, kind: attempt.outcome };
      }
      return { id: task.id, prompt: task.prompt || task.id, cells };
    });
  return { agents, rows, more: Math.max(0, list.length - rows.length) };
}

// ---------------------------------------------------------------- insights

/** The share of the elapsed time that work waited on the person, with both lengths. */
export function waitingParts(waiting) {
  const waited = Number(waiting && waiting.seconds) || 0;
  const worked = Number(waiting && waiting.agent_seconds) || 0;
  return {
    waited: durationWords(waited, waiting && waiting.decided),
    worked: durationWords(worked, waiting && waiting.agent_runs),
    percent: percent(waited, waited + worked),
    median: waiting && waiting.median_seconds !== null && waiting.median_seconds !== undefined ? durationWords(waiting.median_seconds, 1) : "-",
    longest: waiting && waiting.longest_seconds !== null && waiting.longest_seconds !== undefined ? durationWords(waiting.longest_seconds, 1) : "-",
    open: (waiting && waiting.open) || 0,
    oldest: waiting && waiting.oldest_open_seconds !== null && waiting.oldest_open_seconds !== undefined ? durationWords(waiting.oldest_open_seconds, 1) : null,
  };
}

const WAIT_KINDS = { permission: "Permission requests", question: "Questions", review: "Reviews", plan: "Plans", task: "Attempts to compare", failed: "Failed runs", landing: "Landings" };

/** One kind of item: how many you decided and how long they waited. */
export function waitKindCells(row) {
  return [WAIT_KINDS[row.kind] || String(row.kind), String(row.decided), durationWords(row.median_seconds, 1), durationWords(row.seconds, 1)];
}

/** How a check's runs that did not pass ended: "2 failed, 1 timed out". */
export function checkFailureWords(row) {
  const names = { fail: "failed", timeout: "timed out", fixed_changed: "changed fixed paths", no_number: "printed no number", empty: "passed no test", error: "could not run", tampered: "tampered with", cancelled: "cancelled", interrupted: "interrupted" };
  const parts = Object.entries(row.results || {})
    .sort((one, other) => other[1] - one[1])
    .map(([result, count]) => `${count} ${names[result] || result}`);
  return parts.join(", ") || "every run passed";
}

export const SPEND_HEADERS = ["Agent", "Runs", "Cost", "Agent time"];

/** One agent in one role, as strings. A judge or a planner is named as one. */
export function spendCells(row) {
  const name = row.role && row.role !== "worker" ? `${agentName(row)} (${row.role})` : agentName(row);
  return [name, String(row.runs), costWords(row, row.runs), durationWords(row.seconds, row.timed_runs)];
}

/** The total the agents reported, saying when some runs reported none. */
export function spendTotal(rows) {
  const list = Array.isArray(rows) ? rows : [];
  const known = list.filter((row) => row.cost_usd !== null && row.cost_usd !== undefined);
  if (!known.length) return null;
  const runs = list.reduce((sum, row) => sum + row.runs, 0);
  const priced = list.reduce((sum, row) => sum + (row.cost_runs || 0), 0);
  const total = known.reduce((sum, row) => sum + Number(row.cost_usd), 0);
  return costWords({ cost_usd: total, cost_runs: priced }, runs);
}

/** One agent's row in a folder's scorecard, as strings. */
export function scoreAgentCells(row) {
  return [
    agentName(row),
    String(row.conversations),
    String(row.runs),
    String(row.open),
    String(row.provider || 0),
    outOf(row.accepted, row.closed),
    outOf(row.accepted_first_time, row.accepted),
    String(row.sent_back),
    outOf(row.check_passed_first, row.checked),
    outOf(row.check_passed_later, row.checked),
    notPassedWords(row),
    String(row.refused),
    costWords(row, row.runs),
    durationWords(row.seconds, row.timed_runs),
  ];
}

/** One judge's row in a folder's scorecard, as strings. */
export function scoreJudgeCells(row) {
  let verdicts = String(row.verdicts);
  if (row.unread) verdicts += ` (+${row.unread} unreadable)`;
  return [agentName(row), verdicts, String(row.shown), outOf(row.agreed, row.decided), costWords(row, row.sessions)];
}

/** The line on what planners and plan judges cost in a folder, or null when nothing. */
export function planningLine(planning) {
  if (!planning || !planning.cost_usd) return null;
  return `Planners and plan judges: ${costWords(planning, planning.sessions)} over ${plural(planning.sessions, "session")}`;
}

// --------------------------------------------------------------------- tasks

export const TASK_HEADERS = ["#", "Agent", "State", "Check", "Judge", "Send-backs", "Files", "Refused", "Cost", "Time", "Item"];

/**
 * The buttons of a task that is not closed: "Accept attempt N" for each attempt with an
 * open review, then "Choose none". Each is {action: "task", task, verb, attempt?, label}.
 */
export function taskActions(taskId, attempts, status) {
  if (!taskId || status === "closed") return [];
  const buttons = [];
  for (const row of Array.isArray(attempts) ? attempts : []) {
    if (row && row.item && row.item.kind === "review") {
      buttons.push({ action: "task", task: taskId, verb: "accept", attempt: row.number, label: `Accept attempt ${row.number}` });
    }
  }
  buttons.push({ action: "task", task: taskId, verb: "cancel", label: "Choose none" });
  return buttons;
}

/** One attempt's row in a task's comparison, as strings, as `elam task show` has it. */
export function taskCells(row) {
  const check = row.check || null;
  let checkWords = "-";
  if (check) {
    checkWords = String(check.result);
    if (typeof check.number === "number") checkWords += ` (${check.number})`;
  }
  let files = "-";
  if (row.files !== null && row.files !== undefined) {
    files = String(row.files);
    if (row.added !== null && row.added !== undefined) files += ` +${row.added} -${row.deleted}`;
  }
  const timed = row.seconds === null || row.seconds === undefined ? 0 : 1;
  return [
    String(row.number),
    agentName(row),
    String(row.state),
    checkWords,
    (row.judge ? String(row.judge) : "-") + (row.requirements ? ` (${row.requirements.met} of ${row.requirements.total} met)` : ""),
    String(row.send_backs || 0),
    files,
    String(row.refused || 0),
    row.cost_usd === null || row.cost_usd === undefined ? "-" : "$" + Number(row.cost_usd).toFixed(4),
    durationWords(row.seconds, timed),
    row.item ? `${row.item.kind} ${row.item.id}` : "-",
  ];
}

/** Where a task stands, in the words `elam task ls` uses. */
export function taskStatus(task) {
  if (task.status === "closed") {
    return task.outcome === "accepted" ? `closed: attempt ${task.chosen} accepted` : `closed: ${task.outcome}`;
  }
  return task.settled ? "settled" : "working";
}

// ------------------------------------------------------------------- today

/** "resets in 3h 12m" from an ISO time, or "" when there is none. */
export function untilWords(timestamp, now = Date.now()) {
  const then = Date.parse(timestamp);
  if (Number.isNaN(then)) return "";
  const seconds = Math.max(0, Math.floor((then - now) / 1000));
  if (seconds < 60) return "resets now";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days) return `resets in ${days}d ${hours}h`;
  if (hours) return `resets in ${hours}h ${minutes}m`;
  return `resets in ${minutes}m`;
}

const AGENT_NAMES = { codex: "Codex", claude: "Claude", mock: "Mock" };
const SHORT_WINDOWS = { "5-hour": "5h", Weekly: "week" };

/**
 * Usage windows as the page shows them. `level` picks a colour from a fixed set
 * (ok, warn, critical); the percent is always shown as a number too.
 */
export function usageRows(readings, now = Date.now()) {
  const rows = [];
  for (const reading of Array.isArray(readings) ? readings : []) {
    const agentName = AGENT_NAMES[reading.harness] || short(String(reading.harness || "agent"), 24);
    for (const window of Array.isArray(reading.windows) ? reading.windows : []) {
      if (!window || !Number.isFinite(window.used)) continue;
      const used = Math.min(1, Math.max(0, window.used));
      const name = short(String(window.name || ""), 24);
      const percent = Math.round(used * 100);
      const readAt = Date.parse(reading.read_at);
      const readAgo = reading.read_at ? age(reading.read_at, now) : "?";
      const resetAt = Date.parse(window.resets_at);
      // A window that reset after the reading was taken: its use now is not known.
      const reset = !Number.isNaN(resetAt) && resetAt <= now && !(readAt >= resetAt);
      const resets = reset ? `reset ${age(window.resets_at, now)} ago` : window.resets_at ? untilWords(window.resets_at, now) : "";
      const paced = reset ? "" : paceWords(window.pace, now);
      const ahead = !reset && window.pace && window.pace.verdict === "ahead";
      const level = reset ? "ok" : used >= 0.9 ? "critical" : used >= 0.75 || ahead ? "warn" : "ok";
      rows.push({
        agent: agentName,
        name,
        short: SHORT_WINDOWS[name] || name,
        percent: reset ? 0 : percent,
        used: reset ? null : used,
        shown: reset ? "reset" : `${percent}%`,
        level,
        reset,
        resets,
        resetAt,
        paced,
        readAgo,
        // A reading is only as fresh as the agent's last turn; an old one is shown dimmed.
        stale: reset || (!Number.isNaN(readAt) && now - readAt > 3 * 3600 * 1000),
        title: [
          reset ? `${agentName}, ${name}: ${resets}; the ${percent}% reading is from before it` : `${agentName}, ${name}: ${percent}% used`,
          reset ? "" : paced,
          reset ? "" : resets,
          `read ${readAgo} ago`,
        ].filter(Boolean).join(", "),
      });
    }
  }
  return rows;
}

/**
 * A window's pace in words: "on pace", "ahead of pace, used up in 3h 10m", "used up until it
 * resets", or "" when the reading says too little.
 */
export function paceWords(pace, now = Date.now()) {
  if (!pace) return "";
  if (pace.verdict === "on_pace") return "on pace";
  if (pace.verdict === "spent") return "used up until it resets";
  if (pace.verdict !== "ahead") return "";
  const left = untilWords(pace.empty_at, now).replace(/^resets /, "");
  return !left || left === "now" ? "ahead of pace, may be used up already" : `ahead of pace, used up ${left}`;
}

/**
 * Empty rows mean the provider has not supplied a usage measurement. `blocked` says when a
 * spent agent can work again: with two windows used up, the later of their resets.
 */
export function usageGroups(readings, now = Date.now()) {
  const byAgent = new Map([["Codex", []], ["Claude", []]]);
  for (const row of usageRows(readings, now)) {
    if (!byAgent.has(row.agent)) byAgent.set(row.agent, []);
    byAgent.get(row.agent).push(row);
  }
  return Array.from(byAgent, ([name, rows]) => {
    const spent = rows.filter((row) => row.used >= 1 && !row.reset && row.resetAt > now);
    spent.sort((a, b) => a.resetAt - b.resetAt);
    const last = spent[spent.length - 1];
    const blocked = !last ? "" : spent.length > 1
      ? `used up until ${last.name} ${untilWords(new Date(last.resetAt).toISOString(), now)}`
      : `used up, ${last.resets}`;
    return { name, rows, blocked };
  });
}

/** Whether an ISO time falls on the same calendar day as `now`, here. */
export function isToday(timestamp, now = Date.now()) {
  const then = new Date(Date.parse(timestamp));
  const today = new Date(now);
  return (
    then.getFullYear() === today.getFullYear() &&
    then.getMonth() === today.getMonth() &&
    then.getDate() === today.getDate()
  );
}

function growClass(seconds) {
  // 1: under 30 s, 2: under a minute, 3: under 3 min, 4: under 10, 5: under 30, 6: longer
  const index = [30, 60, 180, 600, 1800].findIndex((limit) => seconds < limit);
  return index === -1 ? 6 : index + 1;
}

const ACTIVE = new Set(["starting", "running"]);
const BROKEN = new Set(["failed", "interrupted"]);

const validRate = (value) => Number.isFinite(value) && value >= 0;
const tokenCount = (value) => Number.isSafeInteger(value) && value >= 0;
const agentMoney = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6,
});

/** Rates are keyed by exact Codex model. An unidentified model can only price its own prompt. */
export function agentRateKey(session) {
  const model = session.model || session.requested_model;
  return model ? `model:${model}` : `session:${session.id}`;
}

/** One submitted prompt gets one session. Tool calls are part of that prompt. */
export function agentQueryCost(session, rates) {
  // `cost_usd` is the agent's total, which after a resume covers the earlier runs too.
  if (validRate(session.cost_run_usd)) return { usd: session.cost_run_usd, source: "reported" };
  if (ACTIVE.has(session.status)) return { usd: null, source: "pending" };
  // Elamness's own estimate from each model call at its maker's list prices, when every
  // call had one: what a Codex run, which reports no cost, is priced at.
  if (Number(session.calls) > 0 && validRate(session.cost_estimate_usd)) {
    return { usd: session.cost_estimate_usd, source: "estimated", listed: true };
  }
  const usage = session.usage || {};
  const { input_tokens: input, cached_input_tokens: cached, output_tokens: output } = usage;
  if (session.harness !== "codex" || ![input, cached, output].every(tokenCount) || cached > input) {
    return { usd: null, source: "unreported" };
  }
  const rate = rates?.get(agentRateKey(session));
  if (!rate || ![rate.input, rate.cached, rate.output].every(validRate)) {
    return { usd: null, source: "rates needed" };
  }
  // Codex input includes cached tokens, and output includes reasoning tokens.
  const usd = ((input - cached) * rate.input + cached * rate.cached + output * rate.output) / 1e6;
  return Number.isFinite(usd) ? { usd, source: "estimated" } : { usd: null, source: "unreported" };
}

export function queryCostWords({ usd, source }) {
  if (usd === null) return { pending: "Pending", unreported: "Unavailable", "rates needed": "Add rates" }[source];
  return `${usd > 0 && usd < 0.000001 ? "<$0.000001" : agentMoney.format(usd)} ${source}`;
}

/** Keep every query in the denominator, including unpriced judges and failed prompts. */
export function agentRunCost(sessions, rates) {
  const prices = sessions.map((s) => agentQueryCost(s, rates));
  const known = prices.filter((p) => p.usd !== null);
  if (!known.length) return prices.some((p) => p.source === "pending") ? "Pending" : "Unavailable";
  const partial = known.length < prices.length;
  const source = known.some((p) => p.source === "estimated") ? "estimated" : "reported";
  const amount = queryCostWords({ usd: known.reduce((sum, p) => sum + p.usd, 0), source });
  return partial ? `${amount}, ${known.length} of ${prices.length} queries priced` : amount;
}

/**
 * Runs as lanes: the sessions of one conversation (one root) in time order, each a
 * segment with a kind (agent, judge, plan), a state (active, done, failed, cancelled)
 * and a width class from 1 to 6 by duration. Every value the page turns into a
 * class comes from these fixed sets, never from the daemon's text.
 */
export function lanes(sessions, items = [], now = Date.now(), rates) {
  const known = Array.isArray(items) ? items : [];
  const waiting = new Set(known.filter((item) => item.status === "open").map((item) => item.session_id).filter(Boolean));
  // The newest review of each session tells the check, the judge and your decision.
  const reviews = new Map();
  for (const item of known) {
    if (item.kind !== "review" || !item.session_id) continue;
    const before = reviews.get(item.session_id);
    if (!before || String(item.opened_at) > String(before.opened_at)) reviews.set(item.session_id, item);
  }
  const list = Array.isArray(sessions) ? sessions : [];
  const byId = new Map(list.map((session) => [session.id, session]));
  // A judge runs in a conversation of its own; it belongs to the run it judged.
  const rootOf = (session) => {
    const judged = session.role === "judge" && session.judges ? byId.get(session.judges) : null;
    return (judged && (judged.root_id || judged.id)) || session.root_id || session.id;
  };
  const groups = new Map();
  for (const session of list) {
    const root = rootOf(session);
    if (!groups.has(root)) groups.set(root, []);
    groups.get(root).push(session);
  }
  const found = [];
  for (const [root, group] of groups) {
    group.sort((a, b) => (Date.parse(a.created_at) || 0) - (Date.parse(b.created_at) || 0));
    const workers = group.filter((s) => s.role !== "judge" && s.role !== "planner");
    const lead = workers[0] || group[0];
    const last = group[group.length - 1];
    const running = group.some((s) => ACTIVE.has(s.status));
    const failed = !running && BROKEN.has(last.status);
    const needsYou = group.some((s) => waiting.has(s.id));
    const review = group
      .map((s) => reviews.get(s.id))
      .filter(Boolean)
      .sort((a, b) => String(a.opened_at).localeCompare(String(b.opened_at)))
      .pop();
    const segments = group.map((s) => {
      const start = Date.parse(s.created_at);
      const end = s.finished_at ? Date.parse(s.finished_at) : now;
      const seconds = Number.isNaN(start) || Number.isNaN(end) ? 0 : Math.max(0, (end - start) / 1000);
      return {
        id: s.id,
        kind: s.role === "judge" ? "judge" : s.role === "planner" ? "plan" : "agent",
        state: ACTIVE.has(s.status)
          ? "active"
          : s.failure && PROVIDER_FAILURES.has(s.failure.class)
            ? "stopped" // its provider stopped it: not the agent's failure, so not red
            : BROKEN.has(s.status)
              ? "failed"
              : s.status === "cancelled"
                ? "cancelled"
                : "done",
        grow: growClass(seconds),
      };
    });
    found.push({
      root,
      startedAt: group[0].created_at,
      endedAt: running ? null : last.finished_at || null,
      running,
      needsYou,
      harness: lead.harness || "",
      model: lead.model || lead.requested_model || "",
      prompt: short(lead.prompt || "", 160),
      cwd: lead.cwd || "",
      segments,
      runCost: agentRunCost(group, rates),
      rounds: workers.length,
      judged: group.filter((s) => s.role === "judge").length,
      sentBack: group.filter((s) => s.sent_back_by).length,
      outcome: needsYou
        ? "needs-you"
        : running
          ? "running"
          : failed
            ? "failed"
            : DECIDED[review && review.decision] || "finished",
      detail: reviewWords(review),
      live: running ? liveWords(group.find((s) => ACTIVE.has(s.status)), now) : null,
      repeating: newestRepeat(running ? group.filter((s) => ACTIVE.has(s.status)) : []),
    });
  }
  found.sort((a, b) => (Date.parse(b.startedAt) || 0) - (Date.parse(a.startedAt) || 0));
  return found;
}

// How long a call may run, and an agent stay quiet, before a running lane says so.
const SHOW_CALL_AFTER = 60;
const SHOW_QUIET_AFTER = 5 * 60;

/**
 * What a running agent is doing right now, from the facts the log holds: "Running Bash
 * for 4m" when a call has been open a minute or more, "No output for 6m" when nothing
 * came for five minutes or more, else null. Nothing is stopped for either.
 */
export function liveWords(session, now = Date.now()) {
  if (!session) return null;
  const calls = Array.isArray(session.open_calls) ? session.open_calls : [];
  if (calls.length) {
    const oldest = calls[0];
    const seconds = (now - Date.parse(oldest.since)) / 1000;
    if (!(seconds >= SHOW_CALL_AFTER)) return null;
    const more = calls.length > 1 ? ` and ${calls.length - 1} more` : "";
    return `Running ${oldest.name}${more} for ${age(oldest.since, now)}`;
  }
  const said = session.last_output_at || session.created_at;
  const quiet = (now - Date.parse(said)) / 1000;
  return quiet >= SHOW_QUIET_AFTER ? `No output for ${age(said, now)}` : null;
}

/** The newest flag of repeated calls among these sessions, or null. */
function newestRepeat(sessions) {
  const flags = sessions.flatMap((s) => (Array.isArray(s.repeating) ? s.repeating : []));
  flags.sort((a, b) => String(a.latest_at).localeCompare(String(b.latest_at)));
  return flags.length ? flags[flags.length - 1] : null;
}

/**
 * One line for the New run form: how the work of each agent in this folder ended, as
 * counts ("3 of 4 accepted", of the conversations that closed), and which agent has
 * the most accepted work here, when one has at least 2 and more than any other. It
 * never chooses for you; "" when nothing in the folder has closed yet.
 */
export function agentEvidence(card, names = {}) {
  const folder = card && Array.isArray(card.folders) ? card.folders[0] : null;
  const rows = folder && Array.isArray(folder.agents) ? folder.agents.filter((row) => Number(row.closed) > 0) : [];
  if (!rows.length) return "";
  const label = (row) => `${names[row.harness] || row.harness}${row.model ? ` (${row.model})` : ""}`;
  const ranked = [...rows].sort(
    (a, b) => b.accepted - a.accepted || b.closed - a.closed || label(a).localeCompare(label(b)),
  );
  const shown = ranked.slice(0, 4).map((row) => `${label(row)} ${row.accepted} of ${row.closed} accepted`);
  const more = ranked.length > 4 ? `, and ${ranked.length - 4} more` : "";
  const [top, next] = ranked;
  const most = top.accepted >= 2 && (!next || top.accepted > next.accepted) ? ` Most accepted here: ${label(top)}.` : "";
  return `In this folder: ${shown.join("; ")}${more}.${most}`;
}

/** "Bash failed 4 times the same way", or "Read gave the same result 10 times". */
export function repeatWords(flag) {
  if (!flag) return "";
  const name = flag.name || "A call";
  return flag.failed
    ? `${name} failed ${flag.count} times the same way`
    : `${name} gave the same result ${flag.count} times`;
}

// Your decision on a review, as the lane's outcome (a fixed set of class names).
const DECIDED = { approve: "accepted", send_back: "sent-back", deny: "rejected", dismiss: "dismissed" };
const OUTCOME_WORDS = {
  "needs-you": "Needs you",
  running: "Running",
  failed: "Failed",
  accepted: "Accepted",
  "sent-back": "Sent back",
  rejected: "Rejected",
  dismissed: "Dismissed",
  finished: "Finished",
};

const CHECK_FACTS = {
  pass: "check passed",
  fail: "check failed",
  timeout: "check timed out",
  no_number: "check gave no number",
  empty: "no test passed",
  fixed_changed: "fixed paths changed",
  tampered: "protected path appeared",
  error: "check could not run",
  cancelled: "check cancelled",
  interrupted: "check interrupted",
};

const JUDGE_FACTS = { pass: ["judge passed it", "pass"], revise: ["judge wants changes", "wait"] };

/**
 * What a review card says at a glance, in order: the lines changed and in how many files,
 * the check, the judge, how often it went back, what ran outside the diff, and calls
 * refused. Every fact is words; a tone (pass, fail, wait) only adds a mark beside them.
 */
export function reviewFacts(data) {
  const d = data || {};
  const facts = [];
  const files = Number(d.files || 0);
  if (!files) facts.push({ kind: "lines", text: "no diff" });
  else if (d.added === null || d.added === undefined) facts.push({ kind: "lines", text: plural(files, "changed file") });
  else facts.push({ kind: "lines", added: d.added, deleted: d.deleted, text: `in ${plural(files, "file")}` });
  if (d.check && d.check.result) {
    let word = CHECK_FACTS[d.check.result] || `check: ${d.check.result}`;
    const base = d.check.base;
    if (d.check.result !== "pass" && base && base.result === "pass") word += ", passed before";
    else if (d.check.result !== "pass" && base && base.result && Array.isArray(base.lacked) && !base.lacked.length) word += ", as before";
    if (d.check.tests) word += ` (${testWords(d.check.tests)})`;
    facts.push({ kind: "check", tone: d.check.result === "pass" ? "pass" : "fail", text: word });
  }
  const verdicts = Array.isArray(d.verdicts) ? d.verdicts : [];
  const last = verdicts.length ? verdicts[verdicts.length - 1] : null;
  if (last) {
    const [word, tone] = JUDGE_FACTS[last.verdict] || ["no verdict from the judge", null];
    const open = requirementRows(last).filter((row) => row.tone !== "pass");
    const counted = requirementWords(last.requirements);
    const named = open.length ? short(open[0].what, 80) + (open.length > 1 ? `, and ${open.length - 1} more` : "") : counted;
    // A pass with something the judge could not tell is not a plain green: it says where to look.
    if (last.verdict === "pass" && open.length) facts.push({ kind: "judge", tone: "wait", text: `judge cannot tell: ${named}` });
    else facts.push({ kind: "judge", tone, text: named ? `${word}: ${named}` : word });
  }
  if (d.asks) facts.push({ kind: "asks", tone: "wait", text: `asks you: ${short(d.asks, 160)}` });
  const weakened = Array.isArray(d.weakened_tests) ? d.weakened_tests : [];
  if (weakened.length) facts.push({ kind: "tests", tone: "wait", text: `weakens tests: ${weakened.slice(0, 2).join("; ")}${weakened.length > 2 ? "; ..." : ""}` });
  const edited = Array.isArray(d.edited_tests) ? d.edited_tests : [];
  if (edited.length) facts.push({ kind: "tests", tone: "wait", text: `edits tests: ${edited.slice(0, 2).join("; ")}${edited.length > 2 ? "; ..." : ""}` });
  const told = Array.isArray(d.instructions) ? d.instructions : [];
  if (told.length) facts.push({ kind: "instructions", tone: "wait", text: `edits agent instructions: ${told.slice(0, 3).join(", ")}${told.length > 3 ? ", ..." : ""}` });
  if (d.round) facts.push({ kind: "round", text: `sent back ${plural(d.round, "time")}${whySentBack(d)}` });
  const unshown = Array.isArray(d.unshown) ? d.unshown : [];
  if (unshown.length && d.tree) facts.push({ kind: "unshown", tone: "wait", text: `not in the diff: ${unshown.slice(0, 3).join(", ")}${unshown.length > 3 ? ", ..." : ""}` });
  if (d.effects_total) facts.push({ kind: "effects", text: `${plural(d.effects_total, "command")} outside the diff` });
  if (d.refused_total) facts.push({ kind: "refused", tone: "wait", text: `${plural(d.refused_total, "refused call")}, not approved` });
  return facts;
}

/** ": check failed (2 passed, 1 failed)", when only the check has sent the work back: what the
 * first try, or the last one of several, left broken. */
function whySentBack(d) {
  const why = d.check && d.check.sent_back;
  if (!why || !why.result || d.check.send_backs !== d.round) return "";
  const said = CHECK_FACTS[why.result] || `check: ${why.result}`;
  return `${d.round > 1 ? ", last" : ""}: ${said}${why.tests ? ` (${testWords(why.tests)})` : ""}`;
}

/** "check passed, judge wants changes": what the newest review of a run says. */
function reviewWords(review) {
  if (!review || !review.data) return "";
  const parts = [];
  const check = review.data.check;
  if (check && check.result) parts.push(check.result === "pass" ? "check passed" : "check failed");
  const verdicts = Array.isArray(review.data.verdicts) ? review.data.verdicts : [];
  const last = verdicts.length ? verdicts[verdicts.length - 1] : null;
  const said = { pass: "judge passed it", revise: "judge wants changes" };
  if (last && last.verdict) parts.push(said[last.verdict] || "no verdict from the judge");
  return parts.join(", ");
}

/** A lane's state in words, so it never rests on colour alone. */
export function laneWords(lane) {
  const rounds = lane.rounds > 1 && (lane.outcome === "needs-you" || lane.outcome === "running") ? `, round ${lane.rounds}` : "";
  return (OUTCOME_WORDS[lane.outcome] || "Finished") + rounds;
}

// --------------------------------------------------------- benchmark receipts

/** Read one run's JSONL in the browser and keep only fields used for costing. */
export function parseBenchmarkRecords(text) {
  const records = [];
  const keys = new Set();
  let runId;
  let mode;
  for (const [i, line] of text.split("\n").entries()) {
    if (!line.trim()) continue;
    const fail = (message) => { throw new Error(`Line ${i + 1}: ${message}`); };
    let data;
    try { data = JSON.parse(line); } catch { fail("expected one JSON object per line."); }
    if (!data || typeof data !== "object" || Array.isArray(data)) fail("expected a query record.");
    const { model, item_id: itemId, dataset = "", run_id: id = null } = data;
    if (typeof model !== "string" || !model.trim() || typeof itemId !== "string" || !itemId.trim())
      fail("each query needs a model and an item_id.");
    if (typeof dataset !== "string" || (id !== null && (typeof id !== "string" || !id.trim())))
      fail("dataset and run_id must be strings.");
    if (!["live", "offline"].includes(data.mode)) fail("mode must be live or offline.");
    if (records.length && (data.mode !== mode || id !== runId)) fail("import one run and mode at a time.");
    mode = data.mode;
    runId = id;
    const key = JSON.stringify([model, dataset, itemId]);
    if (keys.has(key)) fail("duplicate model, dataset and item_id; use one record per query.");
    keys.add(key);
    const count = (value, name) => {
      if (value == null) return null;
      if (!Number.isSafeInteger(value) || value < 0) fail(`${name} must be a nonnegative token count.`);
      return value;
    };
    const input = count(data.prompt_tokens ?? data.usage?.prompt_tokens, "prompt_tokens");
    const output = count(data.completion_tokens ?? data.usage?.completion_tokens, "completion_tokens");
    const cacheRead = count(data.cached_input_tokens ?? data.usage?.prompt_tokens_details?.cached_tokens, "cached_input_tokens");
    if (cacheRead !== null && input !== null && cacheRead > input)
      fail("cached_input_tokens cannot exceed prompt_tokens.");
    const cost = data.cost_usd ?? null;
    if (cost !== null && (!Number.isFinite(cost) || cost < 0)) fail("cost_usd must be a nonnegative USD amount.");
    const cached = data.cached ?? null;
    if (cached !== null && typeof cached !== "boolean") fail("cached must be true or false.");
    const attempts = data.attempts ?? data.attempt ?? 1;
    if (!Number.isSafeInteger(attempts) || attempts < 1) fail("attempts must be a positive integer.");
    records.push({
      model, dataset, itemId, runId, mode, input, output, cacheRead, cached, attempts,
      reportedUsd: cost, includesRetries: data.cost_includes_retries === true,
    });
  }
  if (!records.length) throw new Error("The file has no query records.");
  return records;
}

/** Estimate usage in USD from the prices for this model, per million tokens. */
function priceQuery(record, rates) {
  if (record.mode === "offline") return { source: "simulated", costUsd: null };
  if (record.reportedUsd !== null) return { source: "reported", costUsd: record.reportedUsd };
  const { input, output, cacheRead } = record;
  if (input !== null && output !== null && rates && validRate(rates.input) && validRate(rates.output)) {
    // A distinct cached-input count needs its own price. When only total input
    // was recorded, a single input rate can price it, but two distinct rates cannot.
    const cacheRate = cacheRead === null || cacheRead === 0 ? rates.input : rates.cachedInput;
    const ambiguous = cacheRead === null && validRate(rates.cachedInput) && rates.cachedInput !== rates.input;
    if (!ambiguous && validRate(cacheRate)) {
      const cachedTokens = cacheRead ?? 0;
      const cost = (input - cachedTokens) / 1e6 * rates.input +
        cachedTokens / 1e6 * cacheRate + output / 1e6 * rates.output;
      if (Number.isFinite(cost)) return { source: "estimated", costUsd: cost };
    }
  }
  return { source: "unpriced", costUsd: null };
}

/** The attributed run cost includes the original price of reused responses.
 * New spend treats a replay as free and flags retries with unreported usage. */
export function benchmarkCosts(records, ratesByModel = {}) {
  const rows = records.map((record) => {
    const rates = Object.hasOwn(ratesByModel, record.model) ? ratesByModel[record.model] : null;
    const { source, costUsd } = priceQuery(record, rates);
    const partial = record.mode === "live" && record.attempts > 1 && !(source === "reported" && record.includesRetries);
    const incrementalUsd = record.mode === "offline" || record.cached === true
      ? 0 : record.cached === false ? costUsd : null;
    return { ...record, source, costUsd, incrementalUsd, partial };
  });
  const priced = rows.filter(r => r.costUsd !== null);
  const fresh = rows.filter(r => r.incrementalUsd !== null);
  return {
    rows, models: [...new Set(rows.map(r => r.model))], mode: rows[0]?.mode ?? null,
    queryCount: rows.length, pricedCount: priced.length,
    totalUsd: priced.length ? priced.reduce((sum, r) => sum + r.costUsd, 0) : null,
    complete: !!rows.length && priced.length === rows.length && !rows.some(r => r.partial),
    cachedCount: rows.filter(r => r.cached === true).length,
    incrementalUsd: fresh.length ? fresh.reduce((sum, r) => sum + r.incrementalUsd, 0) : null,
    incrementalComplete: !!rows.length && fresh.length === rows.length && !rows.some(r => r.partial && r.cached !== true),
  };
}
