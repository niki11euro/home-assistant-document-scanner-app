"use strict";

// Run with: node changes/document_scanner/tests/test_frontend.js
// Only synthetic state and a closed in-memory API are used. No network or scans.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const {webcrypto} = require("node:crypto");

const staticDirectory = path.join(__dirname, "..", "static");
const html = fs.readFileSync(path.join(staticDirectory, "index.html"), "utf8");
const productionCode = fs.readFileSync(path.join(staticDirectory, "app.js"), "utf8");
assert(!/innerHTML|https?:\/\//.test(productionCode), "No unsafe HTML or external endpoints");
assert.equal((html.match(/id="document-list"/g) || []).length, 1, "One shared document list");
assert(!/id="(?:recent-list|saved-list)"/.test(html), "The former duplicate lists are removed");
assert(html.indexOf('id="document-library"') > html.indexOf('id="save-form"'), "Documents follow the scan and naming workspace");
// Inspect private state only inside this test VM; the production file stays intact.
const testCode = productionCode.replace(
  "  restore();",
  "  globalThis.testUI = {state, scanPage, suggestName, saveDocument, refresh, resumePending};\n  restore();",
);

class Element {
  constructor(tag = "div") {
    this.tagName = tag;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.textContent = "";
    this.firstChild = {textContent: ""};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); }
  emit(type, event = {}) { for (const handler of this.listeners[type] || []) handler(event); }
  focus() {}
  scrollIntoView(options) { this.scrolledIntoView = options; }
  set src(value) { this.attrs.src = value; }
  get src() { return this.attrs.src; }
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
}

const clone = (value) => JSON.parse(JSON.stringify(value));
const flush = () => new Promise((resolve) => setImmediate(resolve));

async function setup({stored = null, initial = [], hpPanel = null, busy = false} = {}) {
  const elements = {};
  for (const match of html.matchAll(/id="([^"]+)"/g)) elements[match[1]] = new Element();
  const timers = new Map();
  const documentListeners = {};
  let timerId = 0;
  let jobSequence = 0;
  const local = new Map(stored ? [["private-document-scanner:v1", JSON.stringify(stored)]] : []);
  const server = {
    jobs: clone(initial), calls: [], physical: 0, replays: new Map(), busy, hpPanel: clone(hpPanel),
    loseCreate: false, losePageBefore: false, losePageAfter: false, loseSave: false, ai: null,
  };

  const fetch = async (endpoint, options = {}) => {
    assert(!endpoint.startsWith("/"), "Ingress requests must remain relative");
    const method = options.method || "GET";
    const body = options.body ? JSON.parse(options.body) : null;
    server.calls.push({path: endpoint, method, body, headers: options.headers});
    if (method !== "GET") assert.equal(options.headers["X-CSRF-Token"], "csrf-test");
    let data;
    if (endpoint === "api/status") {
      data = {csrf: "csrf-test", scan_enabled: true, ai_enabled: true, busy: server.busy,
              hp_panel: clone(server.hpPanel), jobs: clone(server.jobs)};
    } else if (endpoint === "api/jobs") {
      let job = server.jobs.find((item) => item.request_id === body.request_id);
      if (!job) {
        job = {id: `job-${++jobSequence}`, request_id: body.request_id, status: "ready", pages: []};
        server.jobs.unshift(job);
      }
      data = {job: clone(job)};
      if (server.loseCreate) { server.loseCreate = false; throw new TypeError("network"); }
    } else {
      const match = endpoint.match(/^api\/jobs\/([^/]+)\/(pages|suggest|save)$/);
      assert(match, `Unexpected endpoint: ${endpoint}`);
      const job = server.jobs.find((item) => item.id === match[1]);
      assert(job, "Existing job required");
      if (match[2] === "pages") {
        if (server.losePageBefore) { server.losePageBefore = false; throw new TypeError("network"); }
        if (!server.replays.has(body.request_id)) {
          server.replays.set(body.request_id, job.id);
          server.physical += 1;
          job.status = "scanning";
          job.pending_request_id = body.request_id;
          server.busy = true;
        }
        data = {job: clone(job)};
        if (server.losePageAfter) { server.losePageAfter = false; throw new TypeError("network"); }
      } else if (match[2] === "suggest") {
        data = server.ai ? await server.ai() : {filename: "KI_Name.pdf"};
      } else {
        job.status = "saved";
        job.filename = body.filename;
        data = {job: clone(job)};
        if (server.loseSave) { server.loseSave = false; throw new TypeError("network"); }
      }
    }
    return {ok: true, status: 200, json: async () => clone(data)};
  };

  const context = {
    document: {
      hidden: false,
      getElementById(id) { assert(elements[id], id); return elements[id]; },
      createElement: (tag) => new Element(tag),
      addEventListener(type, handler) { (documentListeners[type] ??= []).push(handler); },
    },
    localStorage: {getItem: (key) => local.get(key) || null, setItem: (key, value) => local.set(key, value)},
    crypto: webcrypto, Uint8Array, fetch, AbortController, console, Date,
    setTimeout(handler, milliseconds) { timers.set(++timerId, {handler, milliseconds}); return timerId; },
    clearTimeout(id) { timers.delete(id); },
  };
  vm.createContext(context);
  vm.runInContext(testCode, context);
  await flush();
  await flush();
  assert(context.testUI, "Test-only state binding installed");
  const visibility = async (hidden) => {
    context.document.hidden = hidden;
    for (const handler of documentListeners.visibilitychange || []) handler();
    await flush();
    await flush();
  };
  return {ui: context.testUI, elements, server, timers, visibility};
}

function completeScan(test) {
  const job = test.server.jobs.find((item) => item.status === "scanning");
  assert(job);
  job.pages.push({id: `page-${job.pages.length}`, request_id: job.pending_request_id});
  job.pending_request_id = null;
  job.status = "ready";
  test.server.busy = false;
}

async function run() {
  const passed = [];
  const test = await setup();
  assert.equal(test.server.calls.length, 1);
  assert.equal(test.timers.size, 0);
  passed.push("Idle has no periodic reads");

  const printerIdle = await setup({hpPanel: {enabled: true, listener: {ready: true}}});
  assert.deepEqual([...printerIdle.timers.values()].map((timer) => timer.milliseconds), [3000]);
  await printerIdle.visibility(true);
  assert.equal(printerIdle.timers.size, 0);
  const hiddenCalls = printerIdle.server.calls.length;
  printerIdle.server.jobs.push({id: "printer-scan", status: "saved", filename: "Druckerscan.pdf", pages: [{id: "printer-page"}]});
  await printerIdle.visibility(false);
  assert.equal(printerIdle.server.calls.length, hiddenCalls + 1);
  assert.equal(printerIdle.ui.state.jobs[0].id, "printer-scan");
  assert.deepEqual([...printerIdle.timers.values()].map((timer) => timer.milliseconds), [3000]);
  assert(printerIdle.server.calls.every((call) => call.method === "GET"));
  assert.equal(printerIdle.server.physical, 0);
  passed.push("Returning to an HP-enabled idle tab refreshes printer scans and resumes existing 3-second polling");

  const busyResume = await setup({busy: true});
  await busyResume.visibility(true);
  assert.equal(busyResume.timers.size, 0);
  const busyCalls = busyResume.server.calls.length;
  busyResume.server.busy = false;
  await busyResume.visibility(false);
  assert.equal(busyResume.server.calls.length, busyCalls + 1);
  assert.equal(busyResume.ui.state.busy, false);
  assert.equal(busyResume.timers.size, 0);
  assert(busyResume.server.calls.every((call) => call.method === "GET"));
  passed.push("Returning from a busy tab reconciles completion without starting another operation");

  const processingResume = await setup({initial: [{id: "processing", status: "ready", processing: true, pages: [{id: "processing-page"}]}]});
  await processingResume.visibility(true);
  assert.equal(processingResume.timers.size, 0);
  const processingCalls = processingResume.server.calls.length;
  await processingResume.visibility(false);
  assert.equal(processingResume.server.calls.length, processingCalls + 1);
  assert.deepEqual([...processingResume.timers.values()].map((timer) => timer.milliseconds), [700]);
  assert(processingResume.server.calls.every((call) => call.method === "GET"));
  assert.equal(processingResume.server.physical, 0);
  passed.push("Returning during automatic document processing resumes existing 700-ms status polling");

  const pausedResume = await setup({hpPanel: {enabled: true}});
  pausedResume.ui.state.pollPaused = true;
  await pausedResume.visibility(true);
  const pausedCalls = pausedResume.server.calls.length;
  await pausedResume.visibility(false);
  assert.equal(pausedResume.server.calls.length, pausedCalls);
  assert.equal(pausedResume.timers.size, 0);
  passed.push("Returning to a paused tab keeps the existing polling pause");

  const idleCalls = test.server.calls.length;
  await test.visibility(true);
  await test.visibility(false);
  assert.equal(test.server.calls.length, idleCalls);
  assert.equal(test.timers.size, 0);
  passed.push("Returning to a non-HP idle tab does not introduce periodic status requests");

  await test.ui.scanPage();
  assert.equal(test.server.physical, 1);
  assert.equal(test.ui.state.pendingPage.accepted, true);
  await test.ui.scanPage();
  assert.equal(test.server.physical, 1);
  assert(test.timers.size > 0);
  completeScan(test);
  await test.ui.refresh();
  assert.equal(test.ui.state.pendingPage, null);
  assert.equal(test.timers.size, 0);
  passed.push("One physical request per accepted page; polling stops on completion");

  let resolveAI;
  test.server.ai = () => new Promise((resolve) => { resolveAI = resolve; });
  const pendingAI = test.ui.suggestName();
  await flush();
  assert.equal(test.elements.filename.disabled, false);
  test.elements.filename.value = "Mein_eigener_Name.pdf";
  test.elements.filename.emit("input");
  resolveAI({filename: "Anderer_KI_Name.pdf"});
  await pendingAI;
  assert.equal(test.elements.filename.value, "Mein_eigener_Name.pdf");
  assert.equal(test.elements["suggestion-box"].hidden, false);
  test.elements["apply-suggestion-button"].emit("click");
  assert.equal(test.elements.filename.value, "Anderer_KI_Name.pdf");
  passed.push("AI preserves concurrent manual edits until explicit acceptance");

  test.server.ai = async () => ({filename: "Unveraendert_KI.pdf"});
  await test.ui.suggestName();
  assert.equal(test.elements.filename.value, "Unveraendert_KI.pdf");
  assert.equal(test.elements["suggestion-box"].hidden, true);
  passed.push("Unchanged name accepts the requested suggestion");

  await test.ui.saveDocument({preventDefault() {}});
  assert.equal(test.server.jobs[0].status, "saved");
  assert.equal(test.ui.state.selectedId, null);
  assert.equal(test.elements.filename.disabled, true);
  const saveCount = test.server.calls.filter((call) => call.path.endsWith("/save")).length;
  await test.ui.saveDocument({preventDefault() {}});
  assert.equal(test.server.calls.filter((call) => call.path.endsWith("/save")).length, saveCount);
  assert.equal(test.elements["document-list"].children.length, 1);
  assert.equal(test.elements["notice-open"].hidden, false);
  assert.equal(test.elements["notice-open"].href, `api/jobs/${test.server.jobs[0].id}/file`);
  passed.push("Saved PDFs cannot be resaved");
  passed.push("Save confirmation offers a direct link to reopen the saved PDF");

  const savedJobs = Array.from({length: 8}, (_,index) => ({
    id: `saved-${index}`, status: "saved", filename: `Synthetisch_${index}.pdf`,
    created_at: "2026-12-04T10:00:00Z", pages: [{id: "page-one"}, {id: "page-two"}],
  }));
  const libraryReload = await setup({initial: savedJobs});
  const documentRows = libraryReload.elements["document-list"].children;
  assert.equal(documentRows.length, 8);
  assert.equal(libraryReload.elements["document-count"].textContent, "8 Dokumente");
  assert.equal(libraryReload.elements["library-empty"].hidden, true);
  const documentOpen = documentRows[0].children[1].children[0];
  const documentDownload = documentRows[0].children[1].children[1];
  assert.equal(documentOpen.tagName, "a");
  assert.equal(documentOpen.href, "api/jobs/saved-0/file");
  assert.equal(documentOpen.target, "_blank");
  assert.equal(documentOpen.rel, "noopener");
  assert.equal(documentDownload.href, "api/jobs/saved-0/file?download=1");
  assert.equal(documentDownload.download, "Synthetisch_0.pdf");
  assert.match(documentRows[0].children[0].children[0].children[1].textContent, /Gespeichert · 2 Seiten/);
  assert.equal(libraryReload.server.calls.length, 1);
  assert.equal(libraryReload.server.calls[0].method, "GET");
  assert.equal(libraryReload.server.physical, 0);
  passed.push("A fresh browser shows all saved PDFs in one list without a six-document limit, with real open and download links");

  const mixedLibrary = await setup({initial: [
    {id: "older-pdf", status: "saved", filename: "Alt.pdf", created_at: "2026-12-01T10:00:00Z", pages: [{id: "p1"}]},
    {id: "latest-draft", status: "ready", filename: "Neuer Entwurf", created_at: "2026-12-05T10:00:00Z", pages: [{id: "p2"}, {id: "p3"}]},
    {id: "empty", status: "ready", created_at: "2026-12-06T10:00:00Z", pages: []},
    {id: "middle-pdf", status: "saved", filename: "Mitte.pdf", created_at: "2026-12-03T10:00:00Z", pages: [{id: "p4"}]},
    {id: "error-draft", status: "error", filename: "Unterbrochener Entwurf", created_at: "2026-12-02T10:00:00Z", pages: [{id: "p5"}]},
  ]});
  const mixedRows = mixedLibrary.elements["document-list"].children;
  assert.deepEqual(mixedRows.map((row) => row.children[0].children[0].children[0].textContent), ["Neuer Entwurf", "Mitte.pdf", "Unterbrochener Entwurf", "Alt.pdf"]);
  assert.equal(mixedLibrary.elements["document-count"].textContent, "4 Dokumente");
  assert.match(mixedRows[0].children[0].children[0].children[1].textContent, /Noch nicht gespeichert · 2 Seiten/);
  assert.equal(mixedRows[0].children[1].children[0].textContent, "Weiter bearbeiten");
  assert.equal(mixedRows[1].children[1].children[0].href, "api/jobs/middle-pdf/file");
  assert.match(mixedRows[2].children[0].children[0].children[1].textContent, /Scan unterbrochen · 1 Seite/);
  assert.equal(mixedLibrary.server.calls.length, 1);
  assert.equal(mixedLibrary.server.physical, 0);
  passed.push("Saved PDFs and populated drafts share one newest-first list with status and page counts; empty drafts stay out");

  const draftJobs = [
    {id: "empty", status: "ready", pages: []},
    {id: "filled-one", status: "ready", pages: [{id: "page-one"}]},
    {id: "filled-two", status: "ready", pages: [{id: "page-two"}]},
  ];
  const draftReload = await setup({initial: draftJobs});
  assert.equal(draftReload.ui.state.selectedId, "filled-one");
  assert.equal(draftReload.elements["page-count"].textContent, "1 Seite");
  const restoredDraft = await setup({
    initial: draftJobs,
    stored: {selectedId: "empty", names: {"filled-two": {value: "Mein_manueller_Name.pdf"}}},
  });
  assert.equal(restoredDraft.ui.state.selectedId, "filled-one");
  passed.push("Reload prefers an existing draft with pages over a new empty draft, including a restored empty selection");
  const editDraft = restoredDraft.elements["document-list"].children[1].children[1].children[0];
  assert.equal(editDraft.textContent, "Weiter bearbeiten");
  const callsBeforeEdit = restoredDraft.server.calls.length;
  editDraft.emit("click");
  assert.equal(restoredDraft.ui.state.selectedId, "filled-two");
  assert.equal(restoredDraft.elements.filename.value, "Mein_manueller_Name.pdf");
  assert.equal(restoredDraft.elements.workspace.scrolledIntoView.block, "start");
  assert.equal(restoredDraft.server.calls.length, callsBeforeEdit);
  assert.equal(restoredDraft.server.physical, 0);
  passed.push("Drafts in the shared list reopen the chosen pages and manual name without any API action or scan");

  const lostDraft = await setup();
  lostDraft.server.loseCreate = true;
  await lostDraft.ui.scanPage();
  assert.equal(lostDraft.server.physical, 0);
  assert.equal(lostDraft.server.calls.filter((call) => call.method === "POST").length, 1);
  assert.equal(lostDraft.ui.state.pendingCreate, null);
  assert.equal(lostDraft.ui.state.selectedId, "job-1");
  passed.push("Lost draft response reconciles without starting a scan");

  const before = await setup();
  before.server.losePageBefore = true;
  await before.ui.scanPage();
  const requestId = before.ui.state.pendingPage.requestId;
  assert.equal(before.server.physical, 0);
  assert.equal(before.elements["resume-button"].hidden, false);
  await before.ui.resumePending();
  assert.equal(before.server.physical, 1);
  const pageCalls = before.server.calls.filter((call) => call.path.endsWith("/pages"));
  assert.equal(pageCalls.length, 2);
  assert.equal(pageCalls[0].body.request_id, requestId);
  assert.equal(pageCalls[1].body.request_id, requestId);
  await before.ui.scanPage();
  assert.equal(before.server.physical, 1);
  passed.push("Explicit reconciliation reuses the exact persisted request ID");

  const after = await setup();
  after.server.losePageAfter = true;
  await after.ui.scanPage();
  assert.equal(after.server.physical, 1);
  assert.equal(after.ui.state.pendingPage.accepted, true);
  completeScan(after);
  await after.ui.refresh();
  assert.equal(after.ui.state.pendingPage, null);
  passed.push("Lost accepted page response reconciles without a second scan");

  const error = await setup();
  await error.ui.scanPage();
  const failedJob = error.server.jobs[0];
  failedJob.status = "error";
  failedJob.error = "Scan unterbrochen; bitte prüfen.";
  error.server.busy = false;
  await error.ui.refresh();
  assert.equal(error.ui.state.pendingPage, null);
  assert.equal(error.timers.size, 0);
  assert.equal(error.elements["notice-text"].textContent, failedJob.error);
  assert.equal(error.elements["scan-button"].disabled, false);
  assert.equal(error.server.physical, 1);
  passed.push("Error with retained request ID stops polling and allows only an explicit new action");

  const restartId = webcrypto.randomUUID();
  const restart = await setup({
    stored: {selectedId: "old", pendingPage: {jobId: "old", requestId: restartId, previousPageCount: 0, accepted: false}},
    initial: [{id: "old", request_id: webcrypto.randomUUID(), status: "error", error: "Unterbrochen", pending_request_id: restartId, pages: []}],
  });
  assert.equal(restart.ui.state.pendingPage, null);
  assert.equal(restart.timers.size, 0);
  assert.equal(restart.server.physical, 0);
  passed.push("Restart error with accepted ID never causes an automatic scan");

  const saveLoss = await setup();
  await saveLoss.ui.scanPage();
  completeScan(saveLoss);
  await saveLoss.ui.refresh();
  saveLoss.server.loseSave = true;
  await saveLoss.ui.saveDocument({preventDefault() {}});
  assert.equal(saveLoss.ui.state.pendingSave, null);
  assert.equal(saveLoss.server.jobs[0].status, "saved");
  assert.equal(saveLoss.server.calls.filter((call) => call.path.endsWith("/save")).length, 1);
  assert.equal(saveLoss.elements["notice-open"].hidden, false);
  assert.equal(saveLoss.elements["notice-open"].href, "api/jobs/job-1/file");
  passed.push("Lost save response reconciles without resaving");

  const automatic = await setup({initial: [{id: "automatic", request_id: webcrypto.randomUUID(), status: "ready", processing: true, pages: [{id: "page-auto"}]}]});
  assert.equal(automatic.elements["add-page-button"].disabled, true);
  assert.equal(automatic.elements["suggest-button"].disabled, true);
  assert.equal(automatic.elements["save-button"].disabled, true);
  assert.equal(automatic.elements["filename"].disabled, true);
  assert.match(automatic.elements["scan-hint"].textContent, /automatisch benannt und gespeichert/);
  await automatic.ui.scanPage();
  await automatic.ui.suggestName();
  await automatic.ui.saveDocument({preventDefault() {}});
  assert.equal(automatic.server.calls.filter((call) => call.method === "POST").length, 0);
  automatic.server.jobs[0].status = "saved";
  automatic.server.jobs[0].processing = false;
  automatic.server.jobs[0].filename = "2026-12-05_Gewerbeummeldung.pdf";
  await automatic.ui.refresh();
  assert.equal(automatic.ui.state.jobs[0].status, "saved");
  assert.equal(automatic.server.physical, 0);
  passed.push("Automatic finalization locks edits, reconciles the saved PDF and never starts another scan");

  console.log(JSON.stringify({passed: passed.length, checks: passed}, null, 2));
}

run().catch((error) => { console.error(error); process.exitCode = 1; });
