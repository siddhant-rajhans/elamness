// The page opened without a token, given a wrong one, then the right one. Runs on
// the stand-in browser in fakepage.mjs, in a node process of its own.

import assert from "node:assert/strict";
import test from "node:test";

import { byLabel, eventStream, installPage, reply, settle } from "./fakepage.mjs";

const GOOD = "the-right-token-0123456789-abcdefghijklmn";
const { ids, stored, replaced } = installPage("");
const requests = [];

globalThis.fetch = async (url, init = {}) => {
  requests.push({ url, init });
  if (init.headers.Authorization !== "Bearer " + GOOD) {
    return reply(401, { error: { code: "unauthorized", message: "missing or wrong token" } });
  }
  const path = url.split("?")[0];
  if (path === "/v1/events/stream") return eventStream().response;
  if (path === "/v1/health") {
    return reply(200, { version: "0.0.1", active_sessions: 0, open_inbox: 0, last_seq: 0, limits: {} });
  }
  if (path === "/v1/inbox") return reply(200, { items: [] });
  return reply(404, { error: { code: "not_found", message: "no route" } });
};

const main = ids.main;
const box = () => main.all().find((node) => node.getAttribute("id") === "token-box");

test("without a token the page asks for one and sends nothing", async () => {
  await import("./app.js");
  await settle();
  assert.equal(requests.length, 0);
  assert.equal(ids.tabs.hidden, true);
  assert.deepEqual(replaced, [], "there was no fragment to take out");
  assert.match(main.textContent, /elam open/);
  assert.ok(box(), "a box to paste a token");
  assert.equal(box().getAttribute("type"), "password");
});

test("a wrong token is refused, forgotten and asked for again", async () => {
  box().value = "a-wrong-token";
  await byLabel(main, "Use token")[0].fire("click");
  await settle();
  assert.ok(requests.length >= 1);
  assert.equal(stored.size, 0, "a refused token is not kept");
  assert.match(main.textContent, /did not accept the token/);
  assert.equal(ids.tabs.hidden, true);
  assert.ok(box());
});

test("the right token opens the inbox and is kept for the tab", async () => {
  const before = requests.length;
  box().value = "  " + GOOD + "  ";
  await byLabel(main, "Use token")[0].fire("click");
  await settle();
  assert.equal(stored.get("elamness-token"), GOOD);
  assert.equal(ids.tabs.hidden, false);
  assert.match(main.textContent, /Nothing needs you/);
  for (const { url, init } of requests.slice(before)) {
    assert.equal(init.headers.Authorization, "Bearer " + GOOD, url);
    assert.ok(!url.includes(GOOD), url);
  }
});
