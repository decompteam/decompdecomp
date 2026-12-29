// Exercise the real restore handlers with delayed requests, project-folder inspection, and a drawer rebuilt on each visit.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
let elements = {}, requests = [], opening, polling, rejectCancel = false, inspectMap = {}, toasts = [];
const ctx = {
  $: (id) => elements[id] || null,
  esc: (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]),
  S: {}, location: {}, JOB_POLL_MS: 1,
  dialog() {
    elements = Object.fromEntries(["rsSource", "rsGame", "rsOwn", "rsRun", "rsGameField", "rsOwnRow", "rsRunRow", "rsInfo",
      "rsGo", "rsCancel", "rsWork", "rsStatus", "rsLog", "dialogBody"]
      .map((id) => [id, { value: "", checked: false, textContent: "", innerHTML: "", hidden: false, className: "" }]));
    elements.dialogBody.querySelector = (s) => elements[s.slice(1)];
    elements.dialogBody.querySelectorAll = () => [];
    ctx.S.dialogKind = "restore";
    return elements.dialogBody;
  },
  closeDialog() { elements = {}; ctx.S.dialogKind = ""; },
  showJobError(el, message) {
    el.error = message;
    if (message && !el.textContent.includes(message)) el.textContent += `\n${message}`;
  },
  toast(msg) { toasts.push(msg); }, loadNav() {}, plural: (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`,
  sleep: () => new Promise(() => {}),
  api(url, options) {
    requests.push([url, options]);
    if (url === "/api/saves/inspect") {
      const hit = inspectMap[options?.body?.source];
      if (hit instanceof Error) return Promise.reject(hit);
      if (hit) return Promise.resolve(hit);
      return Promise.resolve({ kind: "rom", needs_rom: true, remote: false, title: "Save", matched: 1, best: 0 });
    }
    if (url === "/api/restore") return new Promise((resolve) => { opening = resolve; });
    if (url === "/api/job/cancel") return rejectCancel ? Promise.reject(new Error("Try again")) : Promise.resolve({});
    return new Promise((resolve) => { polling = resolve; });
  },
};
vm.createContext(ctx);
const source = fs.readFileSync(path.join(__dirname, "../src/decompnet/app/static/js/home.js"), "utf8");
vm.runInContext(source.slice(source.indexOf("let restoreJob =")), ctx);
const tick = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
const reopen = () => { ctx.closeDialog(); ctx.openRestore(); };
async function main() {
  ctx.openRestore();
  assert.equal(elements.rsWork.hidden, true);
  elements.rsSource.value = "save";
  elements.rsSource.oninput();
  await tick();
  elements.rsGame.value = "game";
  elements.rsGame.oninput();
  reopen();
  assert.equal(elements.rsSource.value, "save");
  assert.equal(elements.rsGame.value, "game");
  assert.equal(elements.rsGameField.hidden, false);
  assert.equal(elements.rsOwnRow.hidden, false);
  assert.equal(elements.rsOwn.checked, false);
  assert.equal(elements.rsGo.disabled, true);
  elements.rsOwn.checked = true;
  elements.rsOwn.onchange();
  reopen();
  assert.equal(elements.rsGo.disabled, false);
  const work = elements.rsGo.onclick();
  assert.equal(elements.rsWork.hidden, false);
  assert.match(elements.rsStatus.textContent, /Opening saved project/);
  await elements.rsCancel.onclick();
  reopen();
  assert.equal(elements.rsCancel.disabled, true);
  assert.equal(elements.rsGo.disabled, true);
  assert.equal(requests.filter(([url]) => url === "/api/restore").length, 1);
  opening({ job: "first" });
  await tick();
  assert.equal(requests.find(([url]) => url === "/api/job/cancel")[1].body.id, "first");
  polling({ id: "first", state: "cancelled", log: ["checking"], error: "Cancelled" });
  await work;
  reopen();
  assert.equal(elements.rsWork.hidden, true);
  assert.equal(elements.rsLog.error, "Cancelled");
  assert.match(elements.rsStatus.textContent, /Cancelled/);
  assert.match(elements.rsLog.textContent, /checking\nCancelled/);
  assert.equal(elements.rsGo.disabled, false);
  // A reopened terminal dialog still has working handlers, including retry.
  const retry = elements.rsGo.onclick();
  opening({ job: "second" });
  await tick();
  rejectCancel = true;
  await elements.rsCancel.onclick();
  assert.equal(elements.rsCancel.disabled, false);
  assert.equal(elements.rsLog.error, "Try again");
  rejectCancel = false;
  await elements.rsCancel.onclick();
  assert.equal(elements.rsCancel.disabled, true);
  polling({ id: "second", state: "error", log: ["failed"], error: "Missing save" });
  await retry;
  reopen();
  assert.equal(elements.rsWork.hidden, true);
  assert.equal(elements.rsGo.disabled, false);
  assert.match(elements.rsStatus.textContent, /Missing save/);
  assert.match(elements.rsLog.textContent, /failed\nMissing save/);
  await elements.rsCancel.onclick();
  ctx.openRestore();
  assert.equal(elements.rsSource.value, "");
  assert.equal(elements.rsOwn.checked, false);

  // #400: an existing project-mode folder hides the game-file and ownership inputs, shows its summary, and opens in place.
  inspectMap["/decomp/main-dol"] = {
    kind: "project", needs_rom: false, folder: "/decomp/main-dol", title: "Demo <GC>",
    origin: "scratch", platform: "gc", platform_name: "GameCube", version: "GCDE01",
    compiler: "GC/1.3.2", has_objdiff: true, units: 12, error: null, warning: null,
  };
  inspectMap["/decomp/already-open"] = {
    kind: "project", needs_rom: false, folder: "/decomp/already-open", title: "Opened Game",
    origin: "scratch", platform: "pc", platform_name: "Windows PC", has_objdiff: true, units: 4,
    error: "This folder is already open in decompdecomp as Opened Game (opened-game).", warning: null,
  };
  elements.rsSource.value = "/decomp/already-open";
  elements.rsSource.oninput();
  await tick();
  assert.equal(elements.rsGameField.hidden, true);
  assert.equal(elements.rsOwnRow.hidden, true);
  assert.equal(elements.rsGo.disabled, true);
  assert.match(elements.rsInfo.innerHTML, /already open/);

  // Re-picking the same path after fixing an inspect error (or clearing a warning) must re-inspect rather than
  // keeping the stale error.
  inspectMap["/decomp/fixable"] = new Error("the project's objdiff.json can't be read");
  elements.rsSource.value = "/decomp/fixable";
  elements.rsSource.oninput({ isTrusted: false });
  await tick();
  assert.match(elements.rsInfo.innerHTML, /objdiff\.json can&#39;t be read/);
  assert.equal(elements.rsGo.disabled, true);
  inspectMap["/decomp/fixable"] = {
    kind: "project", needs_rom: false, folder: "/decomp/fixable", title: "Fixed Project",
    origin: "scratch", platform: "gc", platform_name: "GameCube", has_objdiff: false, units: 0,
    error: null, warning: "No objdiff.json in this folder yet.",
  };
  elements.rsSource.oninput({ isTrusted: false });
  await tick();
  assert.match(elements.rsInfo.innerHTML, /Fixed Project/);
  assert.match(elements.rsInfo.innerHTML, /No objdiff\.json/);
  assert.equal(elements.rsGo.disabled, false);
  // Picking the same path again via Choose… refreshes even when the earlier check had no error.
  inspectMap["/decomp/fixable"] = {
    kind: "project", needs_rom: false, folder: "/decomp/fixable", title: "Fixed Project",
    origin: "scratch", platform: "gc", platform_name: "GameCube", has_objdiff: true, units: 5,
    error: null, warning: null,
  };
  elements.rsSource.oninput({ isTrusted: false });
  await tick();
  assert.doesNotMatch(elements.rsInfo.innerHTML, /No objdiff\.json/);
  assert.match(elements.rsInfo.innerHTML, />5</);
  // A plain blur/change after a clean inspection skips a redundant re-fetch so clicking Open stays enabled.
  const inspectCountBeforeBlur = requests.filter(([url]) => url === "/api/saves/inspect").length;
  elements.rsSource.onchange();
  await tick();
  assert.equal(requests.filter(([url]) => url === "/api/saves/inspect").length, inspectCountBeforeBlur);
  assert.equal(elements.rsGo.disabled, false);

  elements.rsSource.value = "/decomp/main-dol";
  elements.rsSource.oninput();
  await tick();
  reopen();
  assert.equal(elements.rsGameField.hidden, true);
  assert.equal(elements.rsOwnRow.hidden, true);
  assert.equal(elements.rsRunRow.hidden, true);
  assert.equal(elements.rsInfo.hidden, false);
  assert.match(elements.rsInfo.innerHTML, /Demo &lt;GC&gt;/);
  assert.match(elements.rsInfo.innerHTML, /GameCube/);
  assert.match(elements.rsInfo.innerHTML, /Opens in place: no files are copied or overwritten/);
  assert.equal(elements.rsGo.disabled, false);
  const projectOpen = elements.rsGo.onclick();
  assert.equal(elements.rsWork.hidden, false);
  let restoreCalls = requests.filter(([url]) => url === "/api/restore");
  assert.deepEqual(JSON.parse(JSON.stringify(restoreCalls[restoreCalls.length - 1][1].body)), { source: "/decomp/main-dol" });
  opening({ job: "third" });
  await tick();
  polling({ id: "third", state: "done", log: ["done"], result: { slug: "main-dol", kind: "project", matched: 7, functions: 12, ready: true } });
  await projectOpen;
  assert.equal(ctx.location.hash, "#/p/main-dol");
  assert.match(toasts[toasts.length - 1], /7 matched functions of 12/);

  // Review finding #1: folders needing setup/configure show their commands, default to NOT running them,
  // never claim "no files are copied or overwritten" once running is enabled, and reset opt-in on path change.
  inspectMap["/decomp/untrusted"] = {
    kind: "project", needs_rom: false, folder: "/decomp/untrusted", title: "Untrusted",
    origin: "scratch", platform: "pc", platform_name: "Windows PC", has_objdiff: true, units: 1,
    needs_commands: true, command_reason: "stale_build",
    setup_commands: ["python -c 'open(\"<pwn>\", \"w\")'"],
    error: null,
    warning: "This folder's build.ninja needs updating. Updating it requires running a command defined by this folder, which rewrites build files.",
  };
  ctx.openRestore();
  elements.rsSource.value = "/decomp/untrusted";
  elements.rsSource.oninput();
  await tick();
  assert.equal(elements.rsRunRow.hidden, false);
  assert.equal(elements.rsRun.checked, false);
  assert.match(elements.rsInfo.innerHTML, /Commands defined by this folder:/);
  assert.match(elements.rsInfo.innerHTML, /&lt;pwn&gt;/);
  assert.match(elements.rsInfo.innerHTML, /without running commands from this folder/);

  // Opening without checking rsRun sends no run_commands flag.
  const safeOpen = elements.rsGo.onclick();
  restoreCalls = requests.filter(([url]) => url === "/api/restore");
  assert.deepEqual(JSON.parse(JSON.stringify(restoreCalls[restoreCalls.length - 1][1].body)), { source: "/decomp/untrusted" });
  opening({ job: "fourth" });
  await tick();
  polling({ id: "fourth", state: "done", log: ["done"], result: { slug: "untrusted", kind: "project", matched: 1, functions: 2, ready: true } });
  await safeOpen;

  // Checking rsRun updates the copy to warn that build files may be overwritten, persists across reopen,
  // resets if the path changes, and sends run_commands: true when submitted.
  ctx.openRestore();
  elements.rsSource.value = "/decomp/untrusted";
  elements.rsSource.oninput();
  await tick();
  elements.rsRun.checked = true;
  elements.rsRun.onchange();
  reopen();
  assert.equal(elements.rsRun.checked, true);
  assert.doesNotMatch(elements.rsInfo.innerHTML, /no files are copied or overwritten/);
  assert.match(elements.rsInfo.innerHTML, /may write or overwrite build files/);

  // Switching to another folder resets the opt-in checkbox immediately.
  elements.rsSource.value = "/decomp/main-dol";
  elements.rsSource.oninput();
  await tick();
  assert.equal(elements.rsRun.checked, false);
  assert.equal(elements.rsRunRow.hidden, true);

  // Returning to /decomp/untrusted starts unchecked again until explicitly checked.
  elements.rsSource.value = "/decomp/untrusted";
  elements.rsSource.oninput();
  await tick();
  assert.equal(elements.rsRun.checked, false);
  elements.rsRun.checked = true;
  elements.rsRun.onchange();
  const optedOpen = elements.rsGo.onclick();
  restoreCalls = requests.filter(([url]) => url === "/api/restore");
  assert.deepEqual(JSON.parse(JSON.stringify(restoreCalls[restoreCalls.length - 1][1].body)),
    { source: "/decomp/untrusted", run_commands: true });
  opening({ job: "fifth" });
  await tick();
  polling({ id: "fifth", state: "done", log: ["done"], result: { slug: "untrusted", kind: "project", matched: 1, functions: 2, ready: true } });
  await optedOpen;
}
main().catch((e) => { console.error(e); process.exitCode = 1; });
