// A small stand-in for a browser, for running the page script under node: a fake
// document, location, history, sessionStorage and timers. The test supplies fetch.
// Each test file runs in its own node process, so each gets a fresh page.

import assert from "node:assert/strict";

const realTimeout = globalThis.setTimeout;
const realClear = globalThis.clearTimeout;
const documentListeners = {};
/** What the page asked the window to tell it (`pagehide`), for a test to fire. */
export const pageListeners = {};

// ------------------------------------------------------------- a fake document

class Text {
  constructor(data) {
    this.nodeType = 3;
    this.data = String(data);
    this.parentNode = null;
  }
  get textContent() {
    return this.data;
  }
}

/** A node taken off the page: like a browser, the keyboard leaves it if it was inside. */
function dropped(child) {
  child.parentNode = null;
  const focused = globalThis.document && globalThis.document.activeElement;
  for (let at = focused; at; at = at.parentNode) {
    if (at === child) {
      globalThis.document.activeElement = null;
      return;
    }
  }
}

class Element {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.classes = new Set();
    this.classList = {
      add: (name) => this.classes.add(name),
      remove: (name) => this.classes.delete(name),
      toggle: (name, on = !this.classes.has(name)) => {
        if (on) this.classes.add(name);
        else this.classes.delete(name);
        return on;
      },
      contains: (name) => this.classes.has(name),
    };
    this.hidden = false;
    this.value = "";
    this.checked = false;
    this.disabled = false;
  }
  get firstChild() {
    return this.childNodes[0] || null;
  }
  get textContent() {
    return this.childNodes.map((child) => child.textContent).join("");
  }
  set textContent(value) {
    for (const child of this.childNodes) dropped(child);
    this.childNodes = [];
    if (value !== "") this.appendChild(new Text(value));
  }
  appendChild(child) {
    assert.ok(child instanceof Element || child instanceof Text, "only nodes may be appended");
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  removeChild(child) {
    this.childNodes = this.childNodes.filter((node) => node !== child);
    if (child.parentNode === this) dropped(child);
    return child;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "hidden") this.hidden = true;
    if (name === "disabled") this.disabled = true;
  }
  removeAttribute(name) {
    delete this.attributes[name];
  }
  getAttribute(name) {
    return name in this.attributes ? this.attributes[name] : null;
  }
  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }
  async fire(type, extra = {}) {
    for (const listener of this.listeners[type] || []) await listener({ target: this, key: "", ...extra });
  }
  focus() {
    document.activeElement = this;
  }
  blur() {
    if (document.activeElement === this) document.activeElement = null;
  }
  contains(node) {
    for (let at = node; at; at = at.parentNode) if (at === this) return true;
    return false;
  }
  all() {
    const found = [];
    for (const child of this.childNodes) {
      if (child instanceof Element) found.push(child, ...child.all());
    }
    return found;
  }
  querySelectorAll(selector) {
    if (selector.startsWith(".")) return this.all().filter((node) => node.classes.has(selector.slice(1)));
    return this.all().filter((node) => node.tagName === selector.toUpperCase());
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}


/**
 * Put the stand-in in place before the page script is imported, on a Mac until a test sets
 * another `navigator` (node has one of its own, of the computer it runs on). Returns the page's
 * fixed elements by id, what was kept in sessionStorage, and each address given to
 * history.replaceState.
 */
export function installPage(hash) {
  const ids = {};
  for (const [id, tag] of [
    ["main", "main"],
    ["status", "div"],
    ["flash", "div"],
    ["tabs", "nav"],
    ["tab-inbox", "button"],
    ["tab-sessions", "button"],
    ["tab-run", "button"],
    ["tab-score", "button"],
    ["tab-insights", "button"],
    ["strip", "footer"],
    ["strip-needs", "span"],
    ["strip-runs", "span"],
    ["strip-usage", "span"],
    ["activity", "ol"],
    ["activity-now", "span"],
    ["tasks-now", "span"],
    ["corner-waiting", "ul"],
    ["composer", "div"],
    ["panel-back", "button"],
    ["palette", "div"],
    ["open-commands", "button"],
  ]) {
    ids[id] = new Element(tag);
    ids[id].setAttribute("id", id);
  }
  for (const type of Object.keys(documentListeners)) delete documentListeners[type];
  for (const type of Object.keys(pageListeners)) delete pageListeners[type];
  globalThis.addEventListener = (type, listener) => (pageListeners[type] ||= []).push(listener);
  globalThis.document = {
    activeElement: null,
    createElement: (tag) => new Element(tag),
    createTextNode: (data) => new Text(data),
    getElementById: (id) => ids[id] || null,
    addEventListener: (type, listener) => (documentListeners[type] ||= []).push(listener),
  };
  onComputer("MacIntel");
  globalThis.location = { hash, pathname: "/", reloads: 0, reload() { this.reloads += 1; } };
  const replaced = [];
  globalThis.history = {
    replaceState: (_state, _title, url) => {
      replaced.push(url);
      globalThis.location.hash = "";
    },
  };
  const stored = new Map();
  Object.defineProperty(globalThis, "sessionStorage", {
    value: {
      getItem: (key) => (stored.has(key) ? stored.get(key) : null),
      setItem: (key, value) => stored.set(key, String(value)),
      removeItem: (key) => stored.delete(key),
    },
    configurable: true,
  });
  // The page's 30-second refresh fires only when a test calls it from `intervals`. Waits of
  // 3 seconds or more (the reconnect, a decision's hold) wait in `later` until a test fires
  // them; short waits run at once.
  const intervals = [];
  const later = [];
  let laterId = 1000000;
  globalThis.setInterval = (fn) => intervals.push(fn);
  globalThis.setTimeout = (fn, ms) => {
    if (ms < 3000) return realTimeout(fn, 0);
    laterId += 1;
    later.push({ id: laterId, fn, ms });
    return laterId;
  };
  globalThis.clearTimeout = (id) => {
    const at = later.findIndex((entry) => entry.id === id);
    if (at >= 0) later.splice(at, 1);
    else realClear(id);
  };
  return { ids, stored, replaced, intervals, later };
}

/** What the browser says this computer is: "MacIntel", "Win32", "Linux x86_64". */
export function onComputer(platform) {
  Object.defineProperty(globalThis, "navigator", { value: { platform }, configurable: true });
}

/** A key pressed where the keyboard is (or on `extra.target`): the listeners of the target
 * and the nodes it sits in, then the document's, as a browser bubbles a keydown. */
export async function press(key, extra = {}) {
  const target = extra.target || document.activeElement || null;
  const event = {
    key,
    shiftKey: false,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    isComposing: false,
    ...extra,
    target,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
  };
  for (let at = target; at; at = at.parentNode) {
    for (const listener of (at.listeners && at.listeners.keydown) || []) await listener(event);
  }
  for (const listener of documentListeners.keydown || []) await listener(event);
  await settle();
  return event;
}

/** A JSON answer as fetch gives it. */
export function reply(status, payload) {
  return { status, ok: status < 400, json: async () => payload, body: null };
}

/** An event stream whose events the test sends when it wants. */
export function eventStream() {
  const queue = [];
  let waiting = null;
  const encoder = new TextEncoder();
  return {
    response: {
      status: 200,
      ok: true,
      body: {
        getReader: () => ({
          read: () =>
            new Promise((resolve) => {
              if (queue.length) resolve(queue.shift());
              else waiting = resolve;
            }),
        }),
      },
    },
    send(text) {
      const chunk = { value: encoder.encode(text), done: false };
      if (waiting) {
        const resolve = waiting;
        waiting = null;
        resolve(chunk);
      } else queue.push(chunk);
    },
  };
}

/** Let the page's pending promises and short timers run. */
export async function settle() {
  for (let i = 0; i < 10; i += 1) await new Promise((resolve) => realTimeout(resolve, 5));
}

/** The buttons under a node with this label. */
export function byLabel(node, label) {
  return node.querySelectorAll("button").filter((button) => button.textContent === label);
}
