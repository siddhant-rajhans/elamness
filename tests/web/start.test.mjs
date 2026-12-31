// The desktop app's start page, run against stand-ins for its window and the app behind it.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const CODE = readFileSync(new URL("./start.js", import.meta.url), "utf8");

/** Open the start page at this address while no daemon answers, and say what it asked the app. */
async function open(hash, app = {}) {
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) {
      const listeners = {};
      nodes.set(id, { textContent: "", hidden: true, disabled: false, listeners, addEventListener: (type, run) => { listeners[type] = run; } });
    }
    return nodes.get(id);
  };
  const asked = [];
  const state = { connected: false, home: "~/state", port: 7421, reason: "Its daemon has not been started yet, or was stopped.", command: "elam daemon", managed: false, bundled: false, ...app };
  const invoke = async (name) => {
    asked.push(name);
    return name === "connect" ? state : null;
  };
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  vm.runInNewContext(CODE, {
    window: { __TAURI__: { core: { invoke } } },
    document: { getElementById: node },
    location: { hash },
    navigator: {},
    setTimeout: () => 0,
    clearTimeout: () => {},
  });
  await settle();
  return { node, asked, press: async (id) => { node(id).listeners.click(); await settle(); } };
}

test("opened as one program with its daemon, the app starts it", async () => {
  const { asked } = await open("", { bundled: true });
  assert.deepEqual(asked, ["connect", "start_daemon"]);
});

test("a daemon that was stopped is started again only when somebody asks", async () => {
  const { node, asked, press } = await open("#stopped", { bundled: true });
  assert.deepEqual(asked, ["connect"]);
  assert.equal(node("title").textContent, "Elamness is stopped");
  assert.equal(node("lead").textContent, "What waits for you is kept until it runs again.");
  assert.deepEqual([node("offline").hidden, node("start").hidden], [false, false]);
  await press("start");
  assert.deepEqual(asked, ["connect", "start_daemon"]);
});

test("without a daemon of its own, the app says what is missing and starts nothing", async () => {
  const { node, asked } = await open("");
  assert.deepEqual(asked, ["connect"]);
  assert.equal(node("title").textContent, "Elamness isn't running");
  assert.equal(node("lead").textContent, "Its daemon has not been started yet, or was stopped.");
});

test("a daemon named on the command line is started where its settings live", async () => {
  const { node } = await open("#stopped", { managed: true });
  assert.deepEqual([node("managed").hidden, node("start").hidden], [false, true]);
});
