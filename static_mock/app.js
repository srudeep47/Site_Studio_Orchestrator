"use strict";

const form = document.getElementById("request-form");
const promptInput = document.getElementById("request-prompt");
const runButton = document.getElementById("run-button");
const cancelButton = document.getElementById("cancel-button");
const apiKeyInput = document.getElementById("api-key");
const apiConnection = document.getElementById("api-connection");
const runStatus = document.getElementById("run-status");
const runClock = document.getElementById("run-clock");
const stateDot = document.getElementById("state-dot");
const agentSummary = document.getElementById("agent-summary");
const activityList = document.getElementById("activity-list");
const eventCount = document.getElementById("event-count");
const currentAction = document.getElementById("current-action");
const planGate = document.getElementById("plan-gate");
const reviewGate = document.getElementById("review-gate");
const planEmpty = document.getElementById("plan-empty");
const planContent = document.getElementById("plan-content");
const fileList = document.getElementById("file-list");
const fileContent = document.getElementById("file-content");
const fileCount = document.getElementById("file-count");
const candidateSummary = document.getElementById("candidate-summary");
const planTab = document.getElementById("plan-tab");
const filesTab = document.getElementById("files-tab");
const planView = document.getElementById("plan-view");
const filesView = document.getElementById("files-view");
const previewTab = document.getElementById("preview-tab");
const previewView = document.getElementById("preview-view");
const previewStatusText = document.getElementById("preview-status-text");
const previewEmpty = document.getElementById("preview-empty");
const previewFrameWrap = document.getElementById("preview-frame-wrap");
const previewFrame = document.getElementById("preview-frame");
const previewOpen = document.getElementById("preview-open");
const previewStart = document.getElementById("preview-start");
const previewStop = document.getElementById("preview-stop");
const downloadZip = document.getElementById("download-zip");

const terminalStates = new Set(["approved", "rejected", "failed", "cancelled"]);
let activeRunId = null;
let runActive = false;
let selectedFilePath = null;
let startedAt = 0;
let clockTimer = null;
let eventTotal = 0;
const previewRequestedFor = new Set();

function requestHeaders(jsonBody) {
  const headers = {};
  const apiKey = apiKeyInput.value.trim();
  if (apiKey) headers["X-API-Key"] = apiKey;
  if (jsonBody) headers["Content-Type"] = "application/json";
  return headers;
}

async function downloadCandidate() {
  if (!activeRunId) return;
  downloadZip.disabled = true;
  try {
    const response = await fetch(
      "/v1/runs/" + encodeURIComponent(activeRunId) + "/export",
      { headers: requestHeaders(false) }
    );
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.detail || "ZIP export failed with HTTP " + response.status + ".");
    }
    const archive = await response.blob();
    const objectUrl = URL.createObjectURL(archive);
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = "site-studio-" + activeRunId.replace(/[^A-Za-z0-9._-]/g, "_") + ".zip";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  } catch (error) {
    setRunStatus("Download error", "error");
    addActivity({ message: error.message, timestamp: new Date().toISOString() });
  } finally {
    downloadZip.disabled = false;
  }
}

async function requestJson(path, options) {
  const response = await fetch(path, {
    ...options,
    headers: { ...requestHeaders(Boolean(options && options.body)), ...((options && options.headers) || {}) }
  });
  const text = await response.text();
  let body;
  try {
    body = text ? JSON.parse(text) : {};
  } catch {
    throw new Error(text || "The API returned an unreadable response.");
  }
  if (!response.ok) {
    const detail = body && body.detail;
    const error = new Error(typeof detail === "string" ? detail : "Request failed with HTTP " + response.status + ".");
    error.status = response.status;
    throw error;
  }
  return body;
}

function setRunStatus(label, kind) {
  runStatus.textContent = label;
  stateDot.className = "state-dot" + (kind ? " " + kind : "");
}

function setAgent(name, status) {
  const card = document.querySelector('[data-agent="' + name + '"]');
  if (!card) return;
  card.classList.remove("active", "complete", "waiting", "failed");
  if (status === "Working") card.classList.add("active");
  if (status === "Done") card.classList.add("complete");
  if (status === "Waiting") card.classList.add("waiting");
  if (status === "Failed") card.classList.add("failed");
  card.querySelector(".agent-status").textContent = status;
}

function resetAgents() {
  document.querySelectorAll(".agent-card").forEach((card) => {
    card.classList.remove("active", "complete", "waiting", "failed");
    card.querySelector(".agent-status").textContent = "Queued";
  });
}

function finishAgents(status) {
  document.querySelectorAll(".agent-card").forEach((card) => {
    const name = card.dataset.agent;
    const current = card.querySelector(".agent-status").textContent;
    if (current === "Working") setAgent(name, status === "failed" ? "Failed" : "Stopped");
    else if (current === "Queued" || current === "Waiting") setAgent(name, "Skipped");
  });
}

function addActivity(event) {
  const empty = document.getElementById("empty-activity");
  if (empty) empty.remove();

  const item = document.createElement("div");
  item.className = "activity-item";
  const marker = document.createElement("span");
  marker.className = "activity-marker";
  marker.setAttribute("aria-hidden", "true");
  const content = document.createElement("div");
  const message = document.createElement("p");
  message.className = "activity-message";
  message.textContent = event.message || (event.stage + " · " + event.state);
  const time = document.createElement("time");
  time.className = "activity-time";
  const parsed = event.timestamp ? new Date(event.timestamp) : new Date();
  time.textContent = Number.isNaN(parsed.getTime())
    ? ""
    : parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  content.append(message, time);
  item.append(marker, content);
  activityList.prepend(item);
  eventTotal += 1;
  eventCount.textContent = eventTotal + (eventTotal === 1 ? " event" : " events");
}

function resetActivity() {
  activityList.replaceChildren();
  const empty = document.createElement("p");
  empty.id = "empty-activity";
  empty.className = "empty-activity";
  empty.textContent = "Waiting for progress events from the orchestrator.";
  activityList.append(empty);
  eventTotal = 0;
  eventCount.textContent = "0 events";
}

function card(title, className) {
  const element = document.createElement("section");
  element.className = "output-card" + (className ? " " + className : "");
  const heading = document.createElement("h3");
  heading.textContent = title;
  element.append(heading);
  return element;
}

function textParagraph(parent, text, className) {
  const paragraph = document.createElement("p");
  if (className) paragraph.className = className;
  paragraph.textContent = text;
  parent.append(paragraph);
  return paragraph;
}

function addList(parent, values) {
  const list = document.createElement("ul");
  list.className = "output-list";
  values.forEach((value) => {
    const item = document.createElement("li");
    item.textContent = typeof value === "string" ? value : JSON.stringify(value);
    list.append(item);
  });
  parent.append(list);
}

function renderPlan(state) {
  const plan = state.plan;
  planContent.replaceChildren();
  if (!plan) {
    planEmpty.hidden = false;
    planContent.hidden = true;
    return;
  }

  planEmpty.hidden = true;
  planContent.hidden = false;
  const summary = document.createElement("section");
  summary.className = "output-card";
  const title = document.createElement("h2");
  title.className = "plan-title";
  title.textContent = plan.title || "Architecture plan";
  summary.append(title);
  textParagraph(summary, plan.summary || "No plan summary was returned.", "plan-subtitle");
  if (plan.audience) textParagraph(summary, "Audience: " + plan.audience, "plan-subtitle");
  planContent.append(summary);

  const columns = document.createElement("div");
  columns.className = "plan-columns";
  if (Array.isArray(plan.pages)) {
    const pages = card("Pages");
    addList(pages, plan.pages);
    columns.append(pages);
  }
  if (Array.isArray(plan.entities)) {
    const entities = card("Data entities");
    addList(entities, plan.entities.map((entity) => {
      const fields = Array.isArray(entity.fields)
        ? entity.fields.map((field) => field.name + ": " + field.type).join(", ")
        : "";
      return entity.name + (fields ? " — " + fields : "");
    }));
    columns.append(entities);
  }
  if (Array.isArray(plan.api_operations)) {
    const operations = card("API operations");
    addList(operations, plan.api_operations.map((operation) =>
      operation.method + " " + operation.path + " — " + operation.purpose
    ));
    columns.append(operations);
  }
  planContent.append(columns);

  if (Array.isArray(plan.acceptance_checks)) {
    const acceptance = card("Acceptance checks");
    addList(acceptance, plan.acceptance_checks);
    planContent.append(acceptance);
  }
  if (Array.isArray(plan.assumptions) && plan.assumptions.length) {
    const assumptions = card("Assumptions");
    addList(assumptions, plan.assumptions);
    planContent.append(assumptions);
  }
  if (Array.isArray(state.clarifying_questions) && state.clarifying_questions.length) {
    const questions = card("Clarifying questions");
    addList(questions, state.clarifying_questions);
    planContent.append(questions);
  }
  if (state.supervisor_summary) {
    const supervisor = card("Supervisor");
    textParagraph(supervisor, state.supervisor_summary);
    planContent.prepend(supervisor);
  }
}

function renderVerification(state) {
  if (state.verification) {
    const verification = card("Verification · " + (state.verification.passed ? "passed" : "issues found"));
    if (state.verification.failure_category) textParagraph(verification, "Failure category: " + state.verification.failure_category);
    const list = document.createElement("div");
    list.className = "check-list";
    (state.verification.checks || []).forEach((check) => {
      const row = document.createElement("div");
      row.className = "check-row " + (check.passed ? "pass" : "fail");
      row.textContent = check.name + " — " + check.detail;
      list.append(row);
    });
    verification.append(list);
    if (state.verification.warning) textParagraph(verification, state.verification.warning);
    (state.verification.agent_warnings || []).forEach((warning) => textParagraph(verification, warning));
    planContent.append(verification);

    if (Array.isArray(state.verification.acceptance_checks) && state.verification.acceptance_checks.length) {
      const acceptance = card("Model test plan (not executed)");
      addList(acceptance, state.verification.acceptance_checks);
      planContent.append(acceptance);
    }
  }

  if (Array.isArray(state.manual_checks) && state.manual_checks.length) {
    const manual = card("Suggested manual checks (not executed)");
    addList(manual, state.manual_checks.map((check) => check.action + " → " + check.expected_result));
    planContent.append(manual);
  }

  if (state.quality_review) {
    const quality = card("Code quality review");
    textParagraph(quality, state.quality_review.summary || "No summary was returned.");
    if (Array.isArray(state.quality_review.findings) && state.quality_review.findings.length) {
      addList(quality, state.quality_review.findings.map((finding) =>
        finding.severity + " · " + finding.path + ":" + finding.line + " — " + finding.finding
      ));
    } else {
      textParagraph(quality, "No findings reported.");
    }
    if (state.quality_review.warning) textParagraph(quality, state.quality_review.warning);
    planContent.append(quality);
  }
}

function selectFile(path, content) {
  selectedFilePath = path;
  fileContent.textContent = content;
  fileList.querySelectorAll(".file-button").forEach((button) => {
    const selected = button.dataset.path === path;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-current", selected ? "true" : "false");
  });
}

function renderFiles(candidate) {
  const previousSelection = selectedFilePath;
  fileList.replaceChildren();
  if (!candidate.length) {
    const empty = document.createElement("div");
    empty.className = "file-list-empty";
    empty.textContent = "Generated files will be listed here after code generation.";
    fileList.append(empty);
    fileContent.textContent = "No generated source has been returned yet.";
    selectedFilePath = null;
    fileCount.textContent = "No generated files yet";
    return;
  }

  candidate.forEach((file) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "file-button";
    button.textContent = file.path;
    button.title = file.path;
    button.dataset.path = file.path;
    button.addEventListener("click", () => selectFile(file.path, file.content || ""));
    fileList.append(button);
  });
  fileCount.textContent = candidate.length + (candidate.length === 1 ? " generated file" : " generated files");
  const selected = candidate.find((file) => file.path === previousSelection) || candidate[0];
  selectFile(selected.path, selected.content || "");
}

function previewFramePath(runId) {
  return "/v1/runs/" + encodeURIComponent(runId) + "/preview/frame";
}

function renderPreview(run) {
  const preview = (run.state && run.state.preview) || { status: "not_started" };
  const running = preview.status === "running" && Boolean(run.run_id);
  previewEmpty.hidden = running;
  previewFrameWrap.hidden = !running;
  previewOpen.hidden = !running;
  previewStart.hidden = running;
  previewStop.hidden = !running;

  if (running) {
    previewStatusText.textContent =
      "Live Vite preview on port " + (preview.port || 5173) + " · FastAPI on port 8000.";
    previewOpen.href = previewFramePath(run.run_id);
    if (previewFrame.dataset.runId !== run.run_id) {
      previewFrame.src = previewFramePath(run.run_id);
      previewFrame.dataset.runId = run.run_id;
    }
  } else {
    previewStatusText.textContent = preview.status === "starting"
      ? "Starting the isolated preview sandbox…"
      : (preview.status === "stopped"
        ? "Preview sandbox was stopped."
        : "Preview starts after verification and candidate review.");
    if (previewFrame.dataset.runId) {
      previewFrame.removeAttribute("src");
      previewFrame.dataset.runId = "";
    }
  }
}

async function startPreview() {
  if (!activeRunId) {
    previewStatusText.textContent = "Start or load a run before starting a preview.";
    return;
  }
  previewStart.disabled = true;
  previewStatusText.textContent = "Starting the isolated preview sandbox…";
  try {
    await requestJson("/v1/runs/" + encodeURIComponent(activeRunId) + "/preview", { method: "POST" });
    await refreshRun(activeRunId);
  } catch (error) {
    previewStatusText.textContent = "Preview unavailable: " + error.message;
  } finally {
    previewStart.disabled = false;
  }
}

async function maybeStartPreview(run) {
  if (!run.run_id || run.run_id !== activeRunId) return;
  if (!["awaiting_review", "approved"].includes(run.status)) return;
  const verification = (run.state && run.state.verification) || {};
  if (!verification.passed) return;
  const preview = (run.state && run.state.preview) || {};
  if (preview.status === "running" || previewRequestedFor.has(run.run_id)) return;

  previewRequestedFor.add(run.run_id);
  try {
    await requestJson("/v1/runs/" + encodeURIComponent(run.run_id) + "/preview", { method: "POST" });
    await refreshRun(run.run_id);
  } catch (error) {
    // A 409 is permanent for this run state; keep the marker so repeated
    // progress refreshes do not spam the preview endpoint.
    if (error.status !== 409) previewRequestedFor.delete(run.run_id);
    previewStatusText.textContent = "Preview unavailable: " + error.message;
  }
}

async function stopPreview() {
  if (!activeRunId) return;
  previewStop.disabled = true;
  try {
    await requestJson("/v1/runs/" + encodeURIComponent(activeRunId) + "/preview/stop", { method: "POST" });
    previewRequestedFor.delete(activeRunId);
    await refreshRun(activeRunId);
  } catch (error) {
    previewStatusText.textContent = "Could not stop preview: " + error.message;
  } finally {
    previewStop.disabled = false;
  }
}

function renderRun(run) {
  const state = run.state || {};
  const status = run.status || state.status || "queued";
  const label = status.replaceAll("_", " ");
  const statusKind = status.startsWith("awaiting") ? "waiting"
    : (terminalStates.has(status) && status === "approved" ? "done"
      : (terminalStates.has(status) ? "error" : "running"));
  setRunStatus(label.charAt(0).toUpperCase() + label.slice(1), statusKind);

  renderPlan(state);
  renderVerification(state);
  renderPreview(run);
  void maybeStartPreview(run);
  const candidate = Array.isArray(state.candidate) ? state.candidate : [];
  renderFiles(candidate);
  downloadZip.hidden = !state.export_eligible;
  planGate.classList.toggle("visible", status === "awaiting_plan");
  reviewGate.classList.toggle("visible", status === "awaiting_review");
  if (state.verification) {
    const checkCount = (state.verification.checks || []).length;
    const passedCount = (state.verification.checks || []).filter((check) => check.passed).length;
    const runtime = state.verification.runtime_build;
    const runtimeText = runtime && runtime.passed === true
      ? "Daytona build and backend tests passed."
      : (runtime && runtime.passed === false ? "Daytona build or backend tests failed." : "Runtime build was not run.");
    candidateSummary.textContent =
      passedCount + " of " + checkCount + " checks passed. " + runtimeText + " Review files and checks before deciding.";
  }
  if (terminalStates.has(status)) {
    finishAgents(status);
    runActive = false;
    setRequestState(false);
    window.clearInterval(clockTimer);
  }
}

function updateAgentFromEvent(event) {
  const { stage, state } = event;
  currentAction.textContent = event.message || (stage.replaceAll("_", " ") + " · " + state.replaceAll("_", " "));
  if (stage === "supervisor" && state === "planning") setAgent("supervisor", "Working");
  if (stage === "architecture" && state === "planning") {
    setAgent("supervisor", "Done");
    setAgent("architecture", "Working");
  }
  if (stage === "plan_approval" && state === "awaiting_plan") setAgent("architecture", "Waiting");
  if (stage === "plan_approval" && state === "generating") {
    setAgent("architecture", "Done");
    setAgent("code_generation", "Working");
  }
  if (stage === "plan_approval" && state === "rejected") setAgent("architecture", "Done");
  if (stage === "code_generation") {
    setAgent("architecture", "Done");
    setAgent("code_generation", "Working");
  }
  if (stage === "testing" && state === "verifying") {
    setAgent("code_generation", "Done");
    setAgent("debugging", "Done");
    setAgent("testing", "Working");
  }
  if (stage === "testing" && ["repairing", "quality_review"].includes(state)) {
    setAgent("testing", "Done");
    const debuggerStatus = document.querySelector('[data-agent="debugging"] .agent-status').textContent;
    if (state === "quality_review" && debuggerStatus === "Queued") setAgent("debugging", "Skipped");
  }
  if (stage === "testing" && state === "failed") {
    setAgent("testing", "Failed");
    setAgent("debugging", "Skipped");
    setAgent("code_quality", "Skipped");
  }
  if (stage === "debugging") {
    setAgent("testing", "Done");
    setAgent("debugging", "Working");
  }
  if (stage === "code_quality") {
    setAgent("debugging", "Done");
    setAgent("testing", "Done");
    setAgent("code_quality", state === "quality_review" ? "Done" : "Working");
  }
  if (stage === "human_review" && ["awaiting_review", "approved", "rejected"].includes(state)) {
    setAgent("code_quality", "Done");
  }

  if (stage === "plan_approval" && state === "awaiting_plan") setRunStatus("Waiting for plan approval", "waiting");
  else if (stage === "human_review" && state === "awaiting_review") setRunStatus("Waiting for candidate review", "waiting");
  else if (terminalStates.has(state)) setRunStatus(state.charAt(0).toUpperCase() + state.slice(1), state === "approved" ? "done" : "error");
  else setRunStatus(state.replaceAll("_", " "), "running");
}

async function refreshRun(runId) {
  const run = await requestJson("/v1/runs/" + encodeURIComponent(runId));
  if (runId === activeRunId) renderRun(run);
}

function parseSseBlock(block) {
  let data = "";
  block.split(/\r?\n/).forEach((line) => {
    if (line.startsWith("data:")) data += line.slice(5).trim();
  });
  if (!data) return null;
  try {
    return JSON.parse(data);
  } catch {
    throw new Error("The event stream returned malformed progress data.");
  }
}

async function handleProgress(event) {
  addActivity(event);
  updateAgentFromEvent(event);
  await refreshRun(event.run_id);
}

async function consumeEvents(runId) {
  let after = 0;
  while (runActive && activeRunId === runId) {
    const response = await fetch(
      "/v1/runs/" + encodeURIComponent(runId) + "/events?after=" + after,
      { headers: requestHeaders(false) }
    );
    if (!response.ok || !response.body) {
      const text = await response.text();
      throw new Error(text || "Could not connect to the run event stream (HTTP " + response.status + ").");
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let terminalEvent = false;
    while (runActive && activeRunId === runId) {
      const part = await reader.read();
      if (part.done) break;
      buffer += decoder.decode(part.value, { stream: true });
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const event = parseSseBlock(block);
        if (event) {
          after = Math.max(after, Number(event.sequence) || 0);
          await handleProgress(event);
          if (
            terminalStates.has(event.state) &&
            !(event.stage === "testing" && event.state === "failed")
          ) {
            terminalEvent = true;
            runActive = false;
            break;
          }
        }
        boundary = buffer.indexOf("\n\n");
      }
      if (terminalEvent) break;
    }
    reader.releaseLock();
    if (terminalEvent || !runActive || activeRunId !== runId) break;
    await new Promise((resolve) => window.setTimeout(resolve, 500));
  }
}

function makeIdempotencyKey() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "ui-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

function resetOutputs() {
  planEmpty.hidden = false;
  planContent.hidden = true;
  planContent.replaceChildren();
  planGate.classList.remove("visible");
  reviewGate.classList.remove("visible");
  previewRequestedFor.clear();
  previewFrame.removeAttribute("src");
  previewFrame.dataset.runId = "";
  selectedFilePath = null;
  renderFiles([]);
  resetActivity();
  resetAgents();
  currentAction.textContent = "Waiting for a run to start.";
  candidateSummary.textContent = "Inspect generated files and static checks before approving or rejecting the candidate.";
}

function setRequestState(active) {
  runButton.disabled = active;
  cancelButton.disabled = !active;
  runButton.innerHTML = active
    ? "Run in progress…"
    : '<span aria-hidden="true">▶</span> Run agents';
}

async function startRun() {
  const prompt = promptInput.value.trim();
  if (prompt.length < 10) {
    promptInput.focus();
    setRunStatus("Prompt must be at least 10 characters", "error");
    return;
  }

  resetOutputs();
  activeRunId = null;
  runActive = true;
  startedAt = Date.now();
  runClock.textContent = "00:00:00";
  window.clearInterval(clockTimer);
  clockTimer = window.setInterval(() => {
    if (!startedAt) return;
    const seconds = Math.floor((Date.now() - startedAt) / 1000);
    runClock.textContent =
      "00:" + String(Math.floor(seconds / 60)).padStart(2, "0") + ":" + String(seconds % 60).padStart(2, "0");
  }, 1000);
  setRequestState(true);
  cancelButton.disabled = true;
  setRunStatus("Submitting prompt", "running");
  agentSummary.textContent = "Real orchestrator · waiting for events";
  currentAction.textContent = "Submitting the request to the orchestrator.";

  try {
    const accepted = await requestJson("/v1/runs", {
      method: "POST",
      headers: { "Idempotency-Key": makeIdempotencyKey() },
      body: JSON.stringify({
        project_id: "agent-test-ui",
        base_revision: "local",
        prompt
      })
    });
    activeRunId = accepted.run_id;
    cancelButton.disabled = false;
    agentSummary.textContent = "Run " + accepted.run_id.slice(0, 8);
    setRunStatus("Run accepted", "running");
    await consumeEvents(accepted.run_id);
    await refreshRun(accepted.run_id);
    if (runActive) {
      runActive = false;
      setRunStatus("Event stream ended", "error");
      addActivity({
        message: "The event stream ended before the run reached a final state. Refresh the page state or inspect the run in the API docs.",
        timestamp: new Date().toISOString()
      });
    }
  } catch (error) {
    runActive = false;
    setRequestState(false);
    setRunStatus("Run error", "error");
    addActivity({ message: error.message, timestamp: new Date().toISOString() });
    agentSummary.textContent = "Run could not be completed";
    window.clearInterval(clockTimer);
  }
}

async function decide(kind, approved) {
  if (!activeRunId) return;
  const gate = kind === "plan" ? planGate : reviewGate;
  gate.querySelectorAll("button").forEach((button) => { button.disabled = true; });
  setRunStatus(approved ? "Sending approval" : "Sending rejection", "running");
  try {
    const endpoint = kind === "plan" ? "plan-approval" : "review";
    await requestJson("/v1/runs/" + encodeURIComponent(activeRunId) + "/" + endpoint, {
      method: "POST",
      body: JSON.stringify({ approved })
    });
    gate.classList.remove("visible");
    setRunStatus("Resuming agents", "running");
  } catch (error) {
    setRunStatus("Approval error", "error");
    addActivity({ message: error.message, timestamp: new Date().toISOString() });
  } finally {
    gate.querySelectorAll("button").forEach((button) => { button.disabled = false; });
  }
}

async function cancelRun() {
  if (!activeRunId || !runActive) return;
  cancelButton.disabled = true;
  setRunStatus("Requesting cancellation", "waiting");
  try {
    await requestJson("/v1/runs/" + encodeURIComponent(activeRunId) + "/cancel", { method: "POST" });
  } catch (error) {
    cancelButton.disabled = false;
    setRunStatus("Cancel error", "error");
    addActivity({ message: error.message, timestamp: new Date().toISOString() });
  }
}

async function checkApi() {
  try {
    const result = await requestJson("/healthz");
    apiConnection.textContent = result.status === "ok" ? "API connected" : "API is starting";
    apiConnection.className = "connection-state " + (result.status === "ok" ? "connected" : "disconnected");
  } catch (error) {
    apiConnection.textContent = error.message.includes("401") || error.message.toLowerCase().includes("api key")
      ? "API key required"
      : "API unavailable · " + error.message;
    apiConnection.className = "connection-state disconnected";
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!runActive) startRun();
});
cancelButton.addEventListener("click", cancelRun);
document.querySelectorAll("[data-approval]").forEach((button) => {
  button.addEventListener("click", () => decide(button.dataset.approval, true));
});
document.querySelectorAll("[data-reject]").forEach((button) => {
  button.addEventListener("click", () => decide(button.dataset.reject, false));
});

function selectTab(selected) {
  const showingFiles = selected === "files";
  const showingPreview = selected === "preview";
  for (const [tab, view, active] of [
    [planTab, planView, !showingFiles && !showingPreview],
    [filesTab, filesView, showingFiles],
    [previewTab, previewView, showingPreview]
  ]) {
    tab.classList.toggle("selected", active);
    tab.setAttribute("aria-selected", String(active));
    view.hidden = !active;
  }
}
filesTab.addEventListener("click", () => selectTab("files"));
planTab.addEventListener("click", () => selectTab("plan"));
previewTab.addEventListener("click", () => selectTab("preview"));
previewStart.addEventListener("click", startPreview);
previewStop.addEventListener("click", stopPreview);
downloadZip.addEventListener("click", downloadCandidate);
apiKeyInput.addEventListener("change", checkApi);

async function loadRun(runId) {
  activeRunId = runId;
  runActive = false;
  previewRequestedFor.clear();
  selectTab("preview");
  await refreshRun(runId);
}

async function loadLatestPreviewableRun() {
  const runs = await requestJson("/v1/runs?limit=20");
  const previewable = runs.find((run) =>
    run.preview_status === "running" ||
    (run.verification_passed && ["awaiting_review", "approved"].includes(run.status))
  );
  if (!previewable) return false;
  await loadRun(previewable.run_id);
  return true;
}

async function loadRunFromQuery() {
  const runId = new URLSearchParams(window.location.search).get("run_id");
  if (runId) {
    try {
      await loadRun(runId);
    } catch (error) {
      previewStatusText.textContent = "Could not load run " + runId + ": " + error.message;
    }
    return;
  }
  try {
    if (!(await loadLatestPreviewableRun())) {
      previewStatusText.textContent = "Run agents or load a run to see a live preview.";
    }
  } catch (error) {
    previewStatusText.textContent = "Could not load the latest run: " + error.message;
  }
}

checkApi();
void loadRunFromQuery();
