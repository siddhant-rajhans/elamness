// The start page: find the daemon, or offer to start it. When the daemon
// answers, the app itself switches this window to the daemon's web screen.

const { invoke } = window.__TAURI__.core;
const $ = (id) => document.getElementById(id);

let retryTimer = null;
// The daemon was stopped while this window showed it: it starts again when somebody asks.
const stopped = location.hash === "#stopped";
let startedOnce = stopped;
let command = "";
// Until then a daemon this page started may still be on its way.
let settleUntil = 0;

function waitFor(ms) {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(check, ms);
}

function showOffline(state) {
  $("title").textContent = stopped ? "Elamness is stopped" : "Elamness isn't running";
  $("lead").textContent = stopped ? "What waits for you is kept until it runs again." : state.reason || "The daemon is not answering.";
  $("home").textContent = state.home;
  $("port").textContent = String(state.port);
  $("command").textContent = state.command;
  command = state.command;
  // A daemon named with --home or --port is started where its settings live.
  $("managed").hidden = !state.managed;
  $("start").hidden = state.managed;
  $("start-note").hidden = state.managed;
  $("offline").hidden = false;
  $("spinner").hidden = true;
}

async function check() {
  let state;
  try {
    state = await invoke("connect");
  } catch (error) {
    $("error").textContent = String(error);
    $("error").hidden = false;
    waitFor(3000);
    return;
  }
  if (state.connected) {
    $("title").textContent = "Opening Elamness";
    $("lead").textContent = "Connected.";
    $("offline").hidden = true;
    $("spinner").hidden = false;
    return;
  }
  if (state.bundled && !state.managed && !startedOnce) {
    // Installed as one program: opening it starts it. After that, only the button does.
    startedOnce = true;
    $("title").textContent = "Starting Elamness";
    $("lead").textContent = "The first start takes a few seconds.";
    try {
      await invoke("start_daemon");
      waitFor(700);
      settleUntil = Date.now() + 20000;
      return;
    } catch (error) {
      $("error").textContent = String(error);
      $("error").hidden = false;
    }
  }
  if (Date.now() < settleUntil) {
    waitFor(700);
    return;
  }
  showOffline(state);
  waitFor(2500);
}

$("start").addEventListener("click", async () => {
  const button = $("start");
  button.disabled = true;
  button.textContent = "Starting…";
  $("error").hidden = true;
  try {
    await invoke("start_daemon");
    waitFor(700);
  } catch (error) {
    $("error").textContent = String(error);
    $("error").hidden = false;
  } finally {
    setTimeout(() => {
      button.disabled = false;
      button.textContent = "Start Elamness";
    }, 4000);
  }
});

$("retry").addEventListener("click", () => {
  $("error").hidden = true;
  check();
});

$("copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(command);
    $("copy").textContent = "Copied";
    setTimeout(() => ($("copy").textContent = "Copy"), 1500);
  } catch {
    $("copy").textContent = "Select it to copy";
  }
});

check();
