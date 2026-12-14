"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const storageKey = "private-document-scanner:v1";
  const state = {
    jobs: [], csrf: "", connected: false, loaded: false, scanEnabled: false,
    aiEnabled: false, busy: false, selectedId: null, pageIndex: 0,
    operation: null, hpPanel: null, names: Object.create(null), suggestion: null, pendingCreate: null,
    pendingPage: null, pendingSave: null, pollPaused: false, pollErrors: 0,
    pollStarted: 0, refreshing: false, lastNotice: null, shownErrors: new Set(),
  };
  let pollTimer = null;
  let refreshPromise = null;
  const validId = (value) => typeof value === "string" && value.length > 0 && value.length < 201;
  const jobPath = (id) => `api/jobs/${encodeURIComponent(id)}`;
  const pagePath = (job, page) => `${jobPath(job.id)}/pages/${encodeURIComponent(page.id)}`;
  const draft = () => state.jobs.find((job) => job.id === state.selectedId && job.status !== "saved") || null;
  const pages = (job) => Array.isArray(job?.pages) ? job.pages.filter((page) => validId(page?.id)) : [];
  const scanning = () => state.jobs.some((job) => job.status === "scanning");
  const locked = () => !state.connected || !state.csrf || !!state.operation || state.busy || scanning() || draft()?.processing === true;
  const requestId = () => {
    if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  };
  const nameState = (id) => {
    if (!state.names[id]) {
      const job = state.jobs.find((item) => item.id === id);
      const today = new Date();
      const date = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
      state.names[id] = {value: job?.filename || `${date}_Dokument.pdf`, revision: 0};
    }
    return state.names[id];
  };

  function remember() {
    try {
      const names = Object.fromEntries(Object.entries(state.names).filter(([id]) => state.jobs.some((job) => job.id === id && job.status !== "saved")));
      localStorage.setItem(storageKey, JSON.stringify({selectedId: state.selectedId, pendingCreate: state.pendingCreate, pendingPage: state.pendingPage, pendingSave: state.pendingSave, names}));
    } catch { /* The interface also works without browser storage. */ }
  }

  function restore() {
    try {
      const data = JSON.parse(localStorage.getItem(storageKey) || "null");
      if (!data || typeof data !== "object") return;
      if (validId(data.selectedId)) state.selectedId = data.selectedId;
      if (validId(data.pendingCreate?.requestId)) state.pendingCreate = data.pendingCreate;
      if (validId(data.pendingPage?.jobId) && validId(data.pendingPage?.requestId)) state.pendingPage = data.pendingPage;
      if (validId(data.pendingSave?.jobId)) state.pendingSave = data.pendingSave;
      if (data.names && typeof data.names === "object") {
        for (const [id, entry] of Object.entries(data.names).slice(0, 100)) {
          if (validId(id) && typeof entry?.value === "string") state.names[id] = {value: entry.value.slice(0, 180), revision: 0};
        }
      }
    } catch { /* Ignore incomplete browser state. */ }
  }

  function notify(message, tone = "info", savedJob = null) {
    state.lastNotice = {message, tone};
    $("notice-text").textContent = message;
    $("notice").className = `notice ${tone}`;
    $("notice").hidden = !message;
    $("notice").setAttribute("role", tone === "error" ? "alert" : "status");
    const open = $("notice-open");
    open.hidden = !validId(savedJob?.id) || savedJob.status !== "saved";
    if (!open.hidden) open.href = `${jobPath(savedJob.id)}/file`;
    else open.removeAttribute("href");
  }

  class RequestError extends Error {
    constructor(message, uncertain = false) { super(message); this.uncertain = uncertain; }
  }

  async function api(path, {body, method = "GET", timeout = 20000} = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const headers = {Accept: "application/json"};
      if (method !== "GET") {
        headers["Content-Type"] = "application/json";
        headers["X-CSRF-Token"] = state.csrf;
      }
      let response;
      try {
        response = await fetch(path, {method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal, credentials: "same-origin", cache: "no-store"});
      } catch {
        throw new RequestError("Die Verbindung wurde unterbrochen. Bitte prüfe den Status, bevor du fortfährst.", true);
      }
      let data;
      try { data = await response.json(); }
      catch { throw new RequestError("Die Antwort konnte nicht bestätigt werden. Bitte prüfe den Status.", method !== "GET"); }
      if (!response.ok) {
        const message = typeof data.error === "string" ? data.error : typeof data.message === "string" ? data.message : "Der Vorgang konnte nicht abgeschlossen werden.";
        throw new RequestError(message, response.status >= 500 && method !== "GET");
      }
      return data;
    } finally { clearTimeout(timer); }
  }

  function mergeJob(job) {
    if (!validId(job?.id)) return null;
    const index = state.jobs.findIndex((item) => item.id === job.id);
    if (index < 0) state.jobs.unshift(job); else state.jobs[index] = job;
    return job;
  }

  function reconcile({preferPopulatedDraft = false} = {}) {
    const hadPending = !!state.pendingCreate || !!state.pendingPage || !!state.pendingSave;
    if (state.pendingCreate) {
      const matches = state.jobs.filter((job) => job.request_id === state.pendingCreate.requestId);
      if (matches.length === 1) {
        state.selectedId = matches[0].id;
        state.pendingCreate = null;
      }
    }
    if (state.pendingPage) {
      const pending = state.pendingPage;
      const job = state.jobs.find((item) => item.id === pending.jobId);
      if (job) {
        if (job.pending_request_id === pending.requestId) pending.accepted = true;
        if (pages(job).some((page) => page.request_id === pending.requestId) || pages(job).length > pending.previousPageCount || job.status === "saved") {
          state.pendingPage = null;
          state.pageIndex = Math.max(0, pages(job).length - 1);
        } else if (pending.accepted && job.status === "error" && !state.busy) {
          state.pendingPage = null;
        }
      }
    }
    if (state.pendingSave) {
      const job = state.jobs.find((item) => item.id === state.pendingSave.jobId);
      if (job?.status === "saved") {
        state.pendingSave = null;
        notify("Dein PDF wurde gespeichert.", "success", job);
      } else if (job && !state.busy && !state.operation && job.status !== "scanning") {
        state.pendingSave = null;
      }
    }
    const current = draft();
    if (!current || (preferPopulatedDraft && !hadPending && !pages(current).length && current.status !== "scanning")) {
      const candidates = state.jobs.filter((job) => job.status !== "saved");
      state.selectedId = (candidates.find((job) => job.status === "scanning") || candidates.find((job) => pages(job).length) || candidates[0])?.id || null;
      state.pageIndex = 0;
    }
    remember();
  }

  async function refresh({manual = false} = {}) {
    if (refreshPromise) return refreshPromise;
    if (manual) { state.pollPaused = false; state.pollErrors = 0; state.pollStarted = 0; }
    refreshPromise = (async () => {
      state.refreshing = true;
      try {
        const data = await api("api/status");
        if (!Array.isArray(data.jobs) || typeof data.csrf !== "string") throw new RequestError("Der Status konnte nicht gelesen werden.");
        const firstLoad = !state.loaded;
        state.jobs = data.jobs.filter((job) => validId(job?.id) && ["ready", "scanning", "error", "saved"].includes(job.status));
        state.csrf = data.csrf;
        state.scanEnabled = data.scan_enabled === true;
        state.aiEnabled = data.ai_enabled === true;
        state.busy = data.busy === true;
        state.hpPanel = data.hp_panel || null;
        state.connected = true;
        state.loaded = true;
        state.pollErrors = 0;
        reconcile({preferPopulatedDraft: firstLoad});
        if (manual && !state.pendingCreate && !state.pendingPage && !state.pendingSave && draft()?.status !== "error") notify("Status aktualisiert.");
        const job = draft();
        if (job?.status === "error" && job.error && !state.operation) {
          const message = typeof job.error === "string" ? job.error : "Der Scan konnte nicht abgeschlossen werden.";
          const key = `${job.id}:${message}`;
          if (!state.shownErrors.has(key)) { state.shownErrors.add(key); notify(message, "error"); }
        }
      } catch (error) {
        state.connected = false;
        state.pollErrors += 1;
        notify(error.message || "Die Verbindung ist gerade nicht verfügbar.", "warning");
      } finally {
        state.refreshing = false;
        render();
        schedulePoll();
      }
    })();
    try { await refreshPromise; } finally { refreshPromise = null; }
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    pollTimer = null;
    const active = scanning() || state.busy || state.jobs.some((job) => job.processing) || state.pendingPage?.accepted === true;
    if (!active) state.pollStarted = 0;
    if (!active && !state.hpPanel?.enabled) return;
    if (state.pollPaused || document.hidden) return;
    if (!active) {
      pollTimer = setTimeout(() => refresh(), state.pollErrors ? 5000 : 3000);
      return;
    }
    if (!state.pollStarted) state.pollStarted = Date.now();
    if (Date.now() - state.pollStarted > 20 * 60 * 1000 || state.pollErrors >= 3) {
      state.pollPaused = true;
      notify("Der Vorgang ist noch nicht bestätigt. Bitte prüfe den Status erneut. Es wird kein weiterer Scan gestartet.", "warning");
      return;
    }
    pollTimer = setTimeout(() => refresh(), state.pollErrors ? 5000 : 700);
  }

  function render() {
    const job = draft();
    const jobPages = pages(job);
    const uncertain = !!state.pendingCreate || !!state.pendingPage || !!state.pendingSave;
    const controlsLocked = locked() || uncertain;
    const hasPages = jobPages.length > 0;
    $("connection-status").textContent = !state.connected ? (state.loaded ? "Verbindung unterbrochen" : "Wird geladen") : state.busy || scanning() || state.operation ? "In Arbeit" : "Bereit";
    $("connection-status").className = `status-pill ${!state.connected ? "offline" : state.busy || scanning() || state.operation ? "working" : "ready"}`;
    $("refresh-button").disabled = state.refreshing;
    const panelInfo = $("hp-panel-status");
    if (panelInfo) {
      panelInfo.hidden = !state.hpPanel?.enabled;
      panelInfo.textContent = state.hpPanel?.listener?.ready
        ? "Am Drucker: Weitere Dokumente-Scans ergänzen dieselbe PDF. Nach 60 Sekunden Pause oder beim Wechsel zu Lexware wird automatisch mit kurzem KI-Namen gespeichert."
        : "Die Verbindung zur Scantaste am Drucker wird hergestellt. Scannen in dieser App bleibt separat verfügbar.";
      const session = state.hpPanel?.document_session;
      if (session?.phase === "collecting") panelInfo.textContent = `Dokument wird gesammelt. Nächste Seite am Drucker scannen oder ${Math.ceil(session.remaining_seconds || 0)} Sekunden warten: Dann werden alle Seiten automatisch benannt und als PDF gespeichert. Wechsel zu Lexware schließt das Dokument sofort ab.`;
      if (session?.phase === "finalizing") panelInfo.textContent = "Das Dokument wird mit einem kurzen KI-Namen als PDF gespeichert. Ein neuer Scan am Drucker startet ein neues Dokument; Lexware bleibt separat nutzbar.";
      const panelError = state.hpPanel?.lexware?.error || session?.error || state.hpPanel?.recent_events?.[0]?.error;
      if (typeof panelError === "string" && panelError) panelInfo.textContent = `Scantaste: ${panelError}`;
    }
    $("page-count").textContent = hasPages ? `${jobPages.length} ${jobPages.length === 1 ? "Seite" : "Seiten"}` : "Keine Seiten";
    $("scan-button").hidden = hasPages;
    $("scan-button").disabled = controlsLocked || !state.scanEnabled;
    $("scan-button-label").textContent = state.operation === "creating" ? "Wird vorbereitet …" : state.operation === "scanning" || job?.status === "scanning" ? "Scan läuft …" : job ? "Erste Seite scannen" : "Dokument scannen";
    $("add-page-button").hidden = !hasPages;
    $("add-page-button").disabled = controlsLocked || !state.scanEnabled;
    $("scan-indicator").hidden = !(job?.status === "scanning" || state.operation === "scanning" || state.pendingPage?.accepted);
    $("scan-hint").textContent = !state.scanEnabled && state.loaded ? "Der Scanner ist noch nicht freigegeben." : state.pendingCreate || state.pendingPage ? "Der letzte Auftrag wird geprüft. Starte währenddessen keinen neuen Scan." : job?.status === "scanning" ? "Bitte warte, bis die aktuelle Seite fertig ist." : job?.processing ? "Das Dokument wird automatisch benannt und gespeichert." : hasPages ? "Du kannst weitere Seiten ergänzen oder das Dokument speichern. Eine Aktion hier übernimmt einen Drucker-Entwurf zur manuellen Bearbeitung." : "Die Vorschau erscheint nach dem Scan.";

    const picker = $("draft-picker");
    const drafts = state.jobs.filter((item) => item.status !== "saved");
    picker.replaceChildren();
    for (const item of drafts) {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = `${state.names[item.id]?.value || item.filename || "Ungespeichertes Dokument"} · ${pages(item).length} ${pages(item).length === 1 ? "Seite" : "Seiten"}`;
      option.selected = item.id === state.selectedId;
      picker.append(option);
    }
    picker.disabled = !!state.operation || state.busy || scanning() || !!state.pendingCreate || !!state.pendingPage || !!state.pendingSave;
    $("draft-picker-wrap").hidden = drafts.length < 2;

    $("filename").disabled = !job || job.processing === true || state.operation === "saving" || !!state.pendingSave;
    const value = job ? nameState(job.id).value : "";
    if ($("filename").value !== value) $("filename").value = value;
    $("ai-section").hidden = !state.aiEnabled;
    $("suggest-button").disabled = controlsLocked || !hasPages || !state.aiEnabled;
    $("suggest-button-label").textContent = state.operation === "suggesting" ? "Vorschlag wird gesucht …" : "KI-Namen vorschlagen";
    $("save-button").disabled = controlsLocked || !hasPages || !value.trim();
    $("save-button").firstChild.textContent = state.operation === "saving" ? "Wird gespeichert … " : "Als PDF speichern ";
    $("suggestion-box").hidden = !state.suggestion || state.suggestion.jobId !== job?.id;
    $("suggestion-text").textContent = state.suggestion?.filename || "";
    $("apply-suggestion-button").disabled = !job || state.operation === "saving" || !!state.pendingSave;
    renderPages(job);
    renderDocuments();
    $("resume-button").hidden = !(state.pendingCreate || state.pendingPage) || !state.connected || !!state.operation || scanning() || state.busy;
    $("resume-button").disabled = !!state.operation;
  }

  function renderPages(job) {
    const list = pages(job);
    state.pageIndex = Math.min(state.pageIndex, Math.max(0, list.length - 1));
    $("empty-preview").hidden = list.length > 0;
    const image = $("preview-image");
    image.hidden = list.length === 0;
    if (list.length) {
      const url = pagePath(job, list[state.pageIndex]);
      if (image.getAttribute("src") !== url) {
        $("preview-error").hidden = true;
        image.src = url;
      }
      image.alt = `Vorschau, Seite ${state.pageIndex + 1}`;
    } else image.removeAttribute("src");
    const nav = $("page-thumbnails");
    nav.replaceChildren();
    nav.hidden = list.length < 2;
    list.forEach((page, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "thumbnail";
      button.setAttribute("aria-label", `Seite ${index + 1} anzeigen`);
      button.setAttribute("aria-current", String(index === state.pageIndex));
      const thumb = document.createElement("img");
      thumb.src = pagePath(job, page);
      thumb.alt = "";
      thumb.loading = "lazy";
      const number = document.createElement("span");
      number.textContent = String(index + 1);
      button.append(thumb, number);
      button.addEventListener("click", () => { state.pageIndex = index; renderPages(job); });
      nav.append(button);
    });
  }

  function selectDraft(id, scroll = false) {
    if (state.operation || state.busy || scanning() || state.pendingCreate || state.pendingPage || state.pendingSave) return;
    if (!state.jobs.some((job) => job.id === id && job.status !== "saved")) return;
    state.selectedId = id; state.pageIndex = 0; state.suggestion = null;
    remember(); render();
    if (scroll) $("workspace").scrollIntoView({block: "start"});
  }

  function renderDocuments() {
    const jobs = state.jobs.filter((job) => job.status === "saved" || pages(job).length).sort((a, b) => {
      const left = Date.parse(a.created_at), right = Date.parse(b.created_at);
      return Number.isFinite(left) && Number.isFinite(right) ? right - left : 0;
    });
    $("document-count").textContent = `${jobs.length} ${jobs.length === 1 ? "Dokument" : "Dokumente"}`;
    $("library-empty").hidden = jobs.length > 0;
    const list = $("document-list");
    list.replaceChildren();
    for (const job of jobs) {
      const saved = job.status === "saved";
      const row = document.createElement("article"); row.className = "saved-row";
      const info = document.createElement("div"); info.className = "saved-document";
      const details = document.createElement("div");
      const title = document.createElement("p"); title.className = "saved-name";
      title.textContent = (saved ? job.filename : state.names[job.id]?.value || job.filename) || "Ungespeichertes Dokument";
      const meta = document.createElement("p"); meta.className = "saved-meta";
      const status = saved ? (job.error ? "Gespeichert · Name prüfen" : "Gespeichert") : job.processing ? "Wird benannt und gespeichert" : job.status === "scanning" ? "Scan läuft" : job.status === "error" ? "Scan unterbrochen" : "Noch nicht gespeichert";
      const count = pages(job).length;
      const created = typeof job.created_at === "string" ? new Date(job.created_at) : null;
      const date = created && Number.isFinite(created.getTime()) ? ` · ${created.toLocaleString("de-DE", {dateStyle: "short", timeStyle: "short"})}` : "";
      meta.textContent = `${status} · ${count} ${count === 1 ? "Seite" : "Seiten"}${date}`;
      details.append(title, meta); info.append(details);
      const actions = document.createElement("div"); actions.className = "saved-actions";
      if (saved) {
        const open = document.createElement("a"); open.className = "button small primary"; open.textContent = "Öffnen";
        open.href = `${jobPath(job.id)}/file`; open.target = "_blank"; open.rel = "noopener";
        open.setAttribute("aria-label", `${job.filename || "Dokument"} öffnen`);
        const download = document.createElement("a"); download.className = "button small"; download.textContent = "Download";
        download.href = `${jobPath(job.id)}/file?download=1`; download.download = job.filename || "Dokument.pdf";
        download.setAttribute("aria-label", `${job.filename || "Dokument"} herunterladen`);
        actions.append(open, download);
      } else {
        const edit = document.createElement("button"); edit.type = "button"; edit.className = "button small"; edit.textContent = "Weiter bearbeiten";
        edit.disabled = locked() || !!state.pendingCreate || !!state.pendingPage || !!state.pendingSave;
        edit.addEventListener("click", () => selectDraft(job.id, true));
        actions.append(edit);
      }
      row.append(info, actions); list.append(row);
    }
  }

  function openPdf(job) {
    $("pdf-title").textContent = job.filename || "Dokumentvorschau";
    const url = `${jobPath(job.id)}/file`;
    $("pdf-frame").src = url;
    $("pdf-open").href = url;
    $("pdf-download").href = `${url}?download=1`;
    $("pdf-download").download = job.filename || "Dokument.pdf";
    const dialog = $("pdf-dialog");
    if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
  }

  async function scanPage() {
    if (locked() || state.pendingCreate || state.pendingPage || state.pendingSave || !state.scanEnabled) return;
    let job = draft();
    if (!job) {
      state.operation = "creating";
      state.pendingCreate = {requestId: requestId()};
      remember(); render();
      try {
        const data = await api("api/jobs", {method: "POST", body: {request_id: state.pendingCreate.requestId}});
        job = mergeJob(data.job || data);
        if (!job) { await refresh(); job = draft(); }
        if (!job || job.status === "saved") throw new RequestError("Der neue Entwurf konnte nicht sicher zugeordnet werden.", true);
        state.selectedId = job.id;
        state.pendingCreate = null;
      } catch (error) {
        if (!error.uncertain) state.pendingCreate = null;
        state.operation = null;
        await refresh();
        notify(!error.uncertain ? error.message : state.pendingCreate ? "Der Entwurf ist noch nicht bestätigt. Bitte prüfe den Status. Es wurde kein weiterer Scan gestartet." : "Der Entwurf wurde gefunden. Du kannst den ersten Scan selbst starten.", "warning");
        remember(); render(); return;
      }
    }
    state.operation = "scanning";
    state.pendingPage = {jobId: job.id, requestId: requestId(), previousPageCount: pages(job).length, accepted: false};
    remember(); render();
    try {
      const data = await api(`${jobPath(job.id)}/pages`, {method: "POST", body: {request_id: state.pendingPage.requestId}});
      state.pendingPage.accepted = true;
      mergeJob(data.job);
      notify("Die Seite wird gescannt. Bitte warte einen Moment.");
    } catch (error) {
      if (!error.uncertain) state.pendingPage = null;
      notify(error.uncertain ? "Die Scanantwort ist nicht angekommen. Der Status wird geprüft. Es wird kein zweiter Scan gestartet." : error.message, "warning");
    } finally {
      state.operation = null;
      await refresh();
      remember(); render(); schedulePoll();
    }
  }

  async function resumePending() {
    if (!state.connected || state.operation || state.busy || scanning()) return;
    // Reuse the persisted ID. The server guarantees this cannot scan twice.
    const creation = state.pendingCreate;
    const pending = state.pendingPage;
    if (!creation && !pending) return;
    state.operation = "resuming"; render();
    try {
      if (creation) {
        const data = await api("api/jobs", {method: "POST", body: {request_id: creation.requestId}});
        const job = mergeJob(data.job || data);
        if (job && job.status !== "saved") { state.selectedId = job.id; state.pendingCreate = null; }
        notify("Der Entwurf wird geprüft. Ein erster Scan startet erst nach deinem Klick.");
      } else {
        const data = await api(`${jobPath(pending.jobId)}/pages`, {method: "POST", body: {request_id: pending.requestId}});
        pending.accepted = true;
        mergeJob(data.job);
        notify("Der bestehende Scanauftrag wird abgeglichen. Ein bereits ausgeführter Scan wird nicht wiederholt.");
      }
    } catch (error) { notify(error.message, "warning"); }
    finally { state.operation = null; await refresh(); remember(); render(); schedulePoll(); }
  }

  async function suggestName() {
    const job = draft();
    if (!job || !pages(job).length || locked() || state.pendingPage || state.pendingSave || !state.aiEnabled) return;
    const start = {...nameState(job.id)};
    state.operation = "suggesting";
    state.suggestion = null;
    render();
    notify("Ein Namensvorschlag wird gesucht. Deinen Namen kannst du weiter bearbeiten.");
    try {
      const data = await api(`${jobPath(job.id)}/suggest`, {method: "POST", body: {}, timeout: 110000});
      if (typeof data.filename !== "string" || !data.filename.trim()) throw new RequestError("Es wurde kein passender Name vorgeschlagen.");
      const current = nameState(job.id);
      if (draft()?.id === job.id && current.revision === start.revision && current.value === start.value) {
        current.value = data.filename;
        current.revision += 1;
        notify("Der Namensvorschlag ist eingesetzt. Du kannst ihn noch ändern.", "success");
      } else {
        state.suggestion = {jobId: job.id, filename: data.filename};
        notify("Dein eingegebener Name bleibt erhalten. Du kannst den KI-Vorschlag bei Bedarf übernehmen.");
      }
    } catch (error) { notify(error.message, "warning"); }
    finally { state.operation = null; remember(); await refresh(); render(); }
  }

  async function saveDocument(event) {
    event.preventDefault();
    const job = draft();
    if (!job || !pages(job).length || locked() || state.pendingCreate || state.pendingPage || state.pendingSave) return;
    const filename = nameState(job.id).value.trim();
    if (!filename) { $("filename").focus(); return; }
    state.operation = "saving";
    state.pendingSave = {jobId: job.id, filename};
    remember(); render();
    try {
      const data = await api(`${jobPath(job.id)}/save`, {method: "POST", body: {filename}, timeout: 110000});
      const saved = mergeJob(data.job);
      if (saved?.status !== "saved") throw new RequestError("Das Speichern wurde noch nicht bestätigt.", true);
      state.pendingSave = null;
      delete state.names[job.id];
      state.suggestion = null;
      notify("Dein PDF wurde gespeichert.", "success", saved);
    } catch (error) {
      if (!error.uncertain) state.pendingSave = null;
      notify(error.uncertain ? "Der Speicherstatus ist noch unklar. Er wird geprüft; das Dokument wird nicht automatisch erneut gespeichert." : error.message, "warning");
    } finally {
      state.operation = null;
      await refresh();
      remember(); render();
    }
  }

  $("scan-button").addEventListener("click", scanPage);
  $("add-page-button").addEventListener("click", scanPage);
  $("suggest-button").addEventListener("click", suggestName);
  $("save-form").addEventListener("submit", saveDocument);
  $("filename").addEventListener("input", () => {
    const job = draft(); if (!job) return;
    const entry = nameState(job.id); entry.value = $("filename").value; entry.revision += 1;
    remember();
    $("save-button").disabled = locked() || !!state.pendingPage || !!state.pendingSave || !pages(job).length || !entry.value.trim();
  });
  $("apply-suggestion-button").addEventListener("click", () => {
    const job = draft();
    if (!job || state.suggestion?.jobId !== job.id || state.operation === "saving") return;
    const entry = nameState(job.id); entry.value = state.suggestion.filename; entry.revision += 1;
    state.suggestion = null; remember(); render();
  });
  $("draft-picker").addEventListener("change", () => {
    selectDraft($("draft-picker").value);
  });
  $("refresh-button").addEventListener("click", () => refresh({manual: true}));
  $("resume-button").addEventListener("click", resumePending);
  $("preview-image").addEventListener("error", () => { $("preview-error").hidden = false; });
  $("close-preview-button").addEventListener("click", () => {
    const dialog = $("pdf-dialog"); if (typeof dialog.close === "function") dialog.close(); else dialog.removeAttribute("open");
  });
  $("pdf-dialog").addEventListener("close", () => $("pdf-frame").removeAttribute("src"));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { clearTimeout(pollTimer); pollTimer = null; }
    else if (!state.pollPaused && (state.hpPanel?.enabled || scanning() || state.busy || state.jobs.some((job) => job.processing) || state.pendingPage?.accepted)) refresh();
  });
  restore();
  render();
  refresh();
})();
