// Exercise renderNext() on a moved/reopened project whose configure command wasn't run on open.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function makeElement(id) {
  return {
    id, disabled: false, hidden: false, textContent: "", innerHTML: "", attrs: {}, dataset: {}, children: [],
    setAttribute(key, value) { this.attrs[key] = value; },
    append(child) { this.children.push(child); },
    before(child) {
      if (child.className === "workbar") this.bar = child;
      child.previousElementSibling = this.previousElementSibling;
      this.previousElementSibling = child;
    },
    remove() { this.removed = true; },
  };
}

let elements = new Map();
const get = (id) => {
  if (!elements.has(id)) elements.set(id, makeElement(id));
  return elements.get(id);
};
const requests = [];
const toasts = [];
let refreshedOverview = null;
let checkResponse = null;
let jobResult = null;
let statsRendered = [];

const ctx = {
  $: get,
  document: { createElement: () => makeElement("anon") },
  esc: (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]),
  setHtml: (el, html) => { if (el._html !== html) { el.innerHTML = html; el._html = html; } },
  plural: (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`,
  workingAgents: () => ({ n: 0, running: [], outside: [] }),
  toast(msg, kind) { toasts.push([msg, kind]); },
  renderStats(ov) { statsRendered.push(ov); ctx.renderNext(ov); },
  S: { slug: "moved-pc", st: {}, ov: null },
  sleep: async () => {},
  api(url, options) {
    requests.push([url, options]);
    if (url === "/api/fork/reconfigure") {
      if (options?.body?.check_only) return Promise.resolve(checkResponse);
      return Promise.resolve({ job: "reconf-1" });
    }
    if (url === "/api/job?id=reconf-1") return Promise.resolve(jobResult);
    if (url.startsWith("/api/project?")) return Promise.resolve(refreshedOverview);
    return Promise.resolve({});
  },
};

vm.createContext(ctx);
const base = fs.readFileSync(path.join(__dirname, "../src/decompnet/app/static/js/base.js"), "utf8").replace(/\r\n/g, "\n");
vm.runInContext(base.slice(base.indexOf("const JOB_POLL_MS"), base.indexOf("/* The map's still")), ctx);
const project = fs.readFileSync(path.join(__dirname, "../src/decompnet/app/static/js/project.js"), "utf8").replace(/\r\n/g, "\n");
const start = project.indexOf("function renderNext(ov) {");
const end = project.indexOf("\n/* ------------------------------------------------------------------ team", start);
vm.runInContext(project.slice(start, end), ctx);

async function main() {
  const brokenOv = {
    slug: "moved-pc", kind: "fork", ready: true, functions: 10, matched: 2,
    build_problem: "build.ninja runs /old/python, which is not on this computer",
    skip_auto_reconfigure: true,
    reconfigure_command: "python tools/configure.py --game <demo>",
  };
  const fixedOv = {
    slug: "moved-pc", kind: "fork", ready: true, functions: 10, matched: 2,
    build_problem: null, skip_auto_reconfigure: false, reconfigure_command: null,
  };

  // 1) Shows the escaped configure command and both "Run configure" and "Check again" buttons.
  ctx.renderNext(brokenOv);
  const box = get("nextStep");
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /Configure command defined by this folder: <code>python tools\/configure\.py --game &lt;demo&gt;<\/code>/);
  assert.match(box.innerHTML, /id="nextReconfigure"[^>]*>Run configure<\/button>/);
  assert.match(box.innerHTML, /id="nextCheckBuild"[^>]*>Check again<\/button>/);

  // 2) "Check again" sends check_only: true, shows progress, and reports if still broken without replacing the banner.
  checkResponse = { slug: "moved-pc", build_problem: brokenOv.build_problem };
  await get("nextCheckBuild").onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(requests[requests.length - 1])),
    ["/api/fork/reconfigure", { method: "POST", body: { slug: "moved-pc", check_only: true } }]);
  assert.equal(get("nextReconfigureLog")._errorBox.textContent, brokenOv.build_problem);
  assert.equal(get("nextReconfigureLog").bar.removed, true);
  assert.equal(get("nextCheckBuild").disabled, false);
  assert.equal(get("nextReconfigure").disabled, false);

  // 3) After fixing build.ninja externally, "Check again" clears the notice and refreshes overview.
  checkResponse = { slug: "moved-pc", build_problem: null };
  refreshedOverview = fixedOv;
  await get("nextCheckBuild").onclick();
  assert.equal(ctx.S.ov, fixedOv);
  assert.match(box.innerHTML, /Next: start your agents/);
  assert.equal(toasts[toasts.length - 1][0], "Build checks out.");

  // 4) Reset back to broken, test "Run configure" failing cleanly, then succeeding and clearing the notice.
  ctx.renderNext(brokenOv);
  jobResult = { id: "reconf-1", state: "error", log: ["$ python tools/configure.py"], error: "its setup failed: boom" };
  await get("nextReconfigure").onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(requests.find(([u, o]) => u === "/api/fork/reconfigure" && !o.body.check_only))),
    ["/api/fork/reconfigure", { method: "POST", body: { slug: "moved-pc" } }]);
  assert.equal(get("nextReconfigureLog")._errorBox.textContent, "its setup failed: boom");
  assert.equal(get("nextReconfigure").disabled, false);
  assert.equal(get("nextReconfigureLog").bar.removed, true);

  jobResult = { id: "reconf-1", state: "done", log: ["$ python tools/configure.py", "ok"], result: { slug: "moved-pc", build_problem: null } };
  refreshedOverview = fixedOv;
  await get("nextReconfigure").onclick();
  assert.equal(ctx.S.ov, fixedOv);
  assert.match(box.innerHTML, /Next: start your agents/);
  assert.equal(toasts[toasts.length - 1][0], "Build updated.");
}

main().catch((e) => { console.error(e); process.exitCode = 1; });
