// Live site-config GUI behavior: supported/new/beta/recommended badges, status notes, and dismissible #siteNotice.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (file) =>
  fs.readFileSync(path.join(__dirname, "../src/decompnet/app/static/js", file + ".js"), "utf8").replace(/\r\n/g, "\n");

function makeEl(dataset = {}) {
  const classes = new Set();
  return {
    hidden: false,
    textContent: "",
    innerHTML: "",
    title: "",
    className: "",
    dataset,
    style: {},
    onclick: null,
    _mark: null,
    classList: {
      toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
      has(name) { return classes.has(name); },
    },
    querySelector(sel) { return sel === ".rec-mark" ? this._mark : null; },
    insertAdjacentHTML(_pos, html) {
      if (html.includes("rec-mark")) this._mark = { remove: () => { this._mark = null; } };
      this.innerHTML += html;
    },
  };
}

const elements = new Map();
const get = (id) => { if (!elements.has(id)) elements.set(id, makeEl()); return elements.get(id); };
const storage = new Map();
const platSpans = [
  makeEl({ p: "n64" }),
  makeEl({ p: "ps" }),
  makeEl({ p: "ps4" }),
];

const ctx = {
  $: get,
  S: { st: { consoles: [] }, roomSig: "" },
  document: { querySelectorAll: (sel) => (sel === "#platRow [data-p]" ? platSpans : []) },
  localStorage: {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  },
  setHtml: (el, html) => { el.innerHTML = html; },
  codePct: () => 0,
  pctNum: (n) => `${n}%`,
  cFunctions: (ov) => ov.functions || 0,
  linkedText: () => "",
  plural: (n, w) => `${n} ${w}s`,
  workingAgents: () => ({ n: 0, running: [] }),
  renderRoomCover() {},
  retintFeed() {},
};
vm.createContext(ctx);
const base = read("base");
vm.runInContext(base.slice(base.indexOf("const esc ="), base.indexOf("\n", base.indexOf("const esc ="))), ctx);
const project = read("project");
vm.runInContext(project.slice(project.indexOf("function consoleOf(p)"), project.indexOf("// a guest's pill")), ctx);
const home = read("home");
vm.runInContext(home.slice(home.indexOf("const SITE_NOTICE_KEY"), home.indexOf("function renderBridgesNotice")), ctx);

// 1. Platform badge states (recommended, supported, new) + status_note tooltips + dynamic legend.
ctx.S.st.consoles = [
  { id: "n64", aliases: [], status: "recommended", status_label: "Recommended", status_note: "" },
  { id: "ps", aliases: ["psx"], status: "supported", status_label: "Supported", status_note: "PSY-Q verified" },
  { id: "ps4", aliases: [], status: "new", status_label: "New", status_note: "Linux x86-64 only" },
];
ctx.markPlatforms();
assert.equal(platSpans[0].classList.has("rec"), true);
assert.ok(platSpans[0]._mark, "recommended gets star mark");
assert.equal(platSpans[1].classList.has("rec"), true);
assert.equal(platSpans[1]._mark, null, "supported has no star mark");
assert.match(platSpans[1].title, /PSY-Q verified/);
assert.equal(platSpans[2].classList.has("new"), true);
assert.match(platSpans[2].title, /Linux x86-64 only/);
assert.equal(get("platLegend").hidden, false);
assert.doesNotMatch(get("platLegend").innerHTML, /the rest are beta/);

// Header shows 'new' chip with live note, no 'beta' chip for supported.
const baseOv = { kind: "fork", origin: "scratch", layout: "decomp", title: "Demo", ready: true, compiler_label: "Clang", matched: 0, functions: 10, attempts: 0, room: null };
ctx.S.ov = { ...baseOv, platform: "ps4", platform_name: "PlayStation 4" };
ctx.renderHeader(ctx.S.ov);
assert.match(get("phChips").innerHTML, /chip-s new.*title="Linux x86-64 only".*>new</);

ctx.S.ov = { ...baseOv, platform: "ps", platform_name: "PlayStation" };
ctx.renderHeader(ctx.S.ov);
assert.doesNotMatch(get("phChips").innerHTML, /chip-s beta|chip-s new/);

// When all consoles are supported (no recommended, no beta), legend stays hidden.
ctx.S.st.consoles = [
  { id: "n64", aliases: [], status: "supported", status_label: "Supported", status_note: "" },
  { id: "ps", aliases: ["psx"], status: "supported", status_label: "Supported", status_note: "" },
  { id: "ps4", aliases: [], status: "supported", status_label: "Supported", status_note: "" },
];
ctx.markPlatforms();
assert.equal(platSpans[0]._mark, null, "star mark removed when no longer recommended");
assert.equal(get("platLegend").hidden, true);

// 2. Announcement banner renders, escapes HTML, blocks non-https links, and remembers dismissal.
ctx.S.st.site_announcement = {
  id: 42,
  message: "New <release> ready",
  link_label: "Details",
  link_url: "https://decompdecomp.xyz/updates/v1",
  tone: "warning",
};
ctx.renderSiteNotice();
assert.equal(get("siteNotice").hidden, false);
assert.equal(get("siteNotice").className, "notice bad");
assert.match(get("siteNotice").innerHTML, /New &lt;release&gt; ready/);
assert.match(get("siteNotice").innerHTML, /https:\/\/decompdecomp\.xyz\/updates\/v1/);

// Dismiss hides it and persists in localStorage.
get("siteNoticeOk").onclick();
assert.equal(get("siteNotice").hidden, true);
ctx.renderSiteNotice();
assert.equal(get("siteNotice").hidden, true, "stays dismissed on reload");

// New announcement id shows again and drops javascript: link.
ctx.S.st.site_announcement = {
  id: 43,
  message: "Second notice",
  link_label: "Bad",
  link_url: "javascript:alert(1)",
  tone: "highlight",
};
ctx.renderSiteNotice();
assert.equal(get("siteNotice").hidden, false);
assert.doesNotMatch(get("siteNotice").innerHTML, /javascript:/);

console.log("gui_site_config: ok");
