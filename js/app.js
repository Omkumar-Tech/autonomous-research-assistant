/**
 * Main controller for Autonomous Research Assistant (ARA).
 */

import {
  analyzeObjective,
  cancelResearchJob,
  fetchPublicConfig,
  fetchResearchJob,
  startResearch,
  streamResearchEvents,
} from "./api.js";
import { escapeHtml, renderSafeMarkdown, sanitizeExternalUrl } from "./markdown.js";

const EXAMPLE_OBJECTIVE =
  "Research renewable energy developments in India and prepare a structured report.";
const HISTORY_STORAGE_KEY = "ara_research_history_v1";
const JOB_TOKENS_STORAGE_KEY = "ara_job_tokens_v1";
const TERMINAL_STATUSES = new Set([
  "completed",
  "completed_with_limitations",
  "failed",
  "cancelled",
]);

const state = {
  publicConfig: null,
  sessions: [],
  activeJob: null,
  activeResult: null,
  jobTokens: {},
  streamAbort: null,
  pendingClarifications: false,
  lastLocalSaveMs: 0,
  renderedLogJobId: null,
  renderedLogIds: new Set(),
  lastAnnouncedStepKey: "",
};

const el = (id) => document.getElementById(id);

function formatDateTime(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  return date.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatStatusLabel(status) {
  const labels = {
    completed: "Completed",
    completed_with_limitations: "Completed (with limitations)",
    in_progress: "In Progress",
    pending: "Pending",
    failed: "Failed",
    cancelled: "Cancelled",
  };
  return labels[status] || String(status || "Unknown");
}

function announceStatus(message) {
  const box = el("sr-status-announcer");
  if (box && message) {
    box.textContent = message;
  }
}

function showGlobalAlert(message) {
  const box = el("global-alert");
  if (!message) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.textContent = message;
  box.classList.remove("hidden");
}

function loadJobTokens() {
  try {
    const raw = sessionStorage.getItem(JOB_TOKENS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

function saveJobToken(jobId, jobToken) {
  if (!jobId || !jobToken) return;
  state.jobTokens[jobId] = jobToken;
  try {
    sessionStorage.setItem(JOB_TOKENS_STORAGE_KEY, JSON.stringify(state.jobTokens));
  } catch {
    // Ignore storage quota errors cleanly
  }
}

function loadSavedSessions() {
  try {
    const raw = localStorage.getItem(HISTORY_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.sort((a, b) =>
      String(b.updatedAt || b.createdAt || "").localeCompare(
        String(a.updatedAt || a.createdAt || "")
      )
    );
  } catch {
    return [];
  }
}

function saveSessionLocally(job, force = false) {
  if (!job?.jobId) return;
  const now = Date.now();
  if (!force && now - state.lastLocalSaveMs < 2500) {
    return;
  }
  state.lastLocalSaveMs = now;

  const sessions = loadSavedSessions();
  const idx = sessions.findIndex((item) => item.jobId === job.jobId);
  if (idx >= 0) {
    sessions[idx] = job;
  } else {
    sessions.unshift(job);
  }
  try {
    localStorage.setItem(HISTORY_STORAGE_KEY, JSON.stringify(sessions.slice(0, 50)));
  } catch {
    // Ignore storage quota errors cleanly
  }
  state.sessions = loadSavedSessions();
  renderDashboard();
  renderHistory();
}

function setActiveView(viewName) {
  const views = ["dashboard", "new-research", "execution", "result", "history"];
  for (const name of views) {
    const section = el(`view-${name}`);
    if (section) {
      section.classList.toggle("hidden", name !== viewName);
    }
  }
  document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
    const isActive = btn.dataset.view === viewName;
    btn.classList.toggle("active", isActive);
    if (isActive) {
      btn.setAttribute("aria-current", "page");
    } else {
      btn.removeAttribute("aria-current");
    }
  });
  closeMobileDrawer({ restoreFocus: false });
  el("main-content")?.focus();
}

function openMobileDrawer() {
  const sidebar = el("sidebar-nav");
  sidebar.classList.add("open");
  el("sidebar-backdrop").classList.remove("hidden");
  el("mobile-menu-btn").setAttribute("aria-expanded", "true");
  el("main-content").inert = true;
  sidebar.querySelector(".nav-item")?.focus();
}

function closeMobileDrawer({ restoreFocus = true } = {}) {
  const sidebar = el("sidebar-nav");
  const wasOpen = sidebar.classList.contains("open");
  sidebar.classList.remove("open");
  el("sidebar-backdrop").classList.add("hidden");
  el("mobile-menu-btn").setAttribute("aria-expanded", "false");
  el("main-content").inert = false;
  if (wasOpen && restoreFocus) {
    el("mobile-menu-btn")?.focus();
  }
}

/* ==================== DASHBOARD & HISTORY ==================== */
function renderSessionsTable(container, sessions) {
  const rows = sessions
    .map((s) => {
      const status = s.status || "pending";
      return `
        <tr>
          <td class="objective-cell">${escapeHtml(s.objective)}</td>
          <td>${escapeHtml(formatDateTime(s.updatedAt || s.createdAt))}</td>
          <td><span class="status-badge status-${escapeHtml(status)}">${escapeHtml(
        formatStatusLabel(status)
      )}</span></td>
          <td>
            <button type="button" class="btn btn-secondary btn-sm view-session-btn" data-session-id="${escapeHtml(
              s.jobId
            )}">
              ${status === "in_progress" ? "Open Live View" : "View Result"}
            </button>
          </td>
        </tr>
      `;
    })
    .join("");

  container.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Research Objective</th>
          <th>Last Updated</th>
          <th>Status</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody>${rows}</tbody>
    </table>
  `;

  container.querySelectorAll(".view-session-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.sessionId;
      const found = state.sessions.find((item) => item.jobId === id);
      if (found) {
        openSavedSession(found);
      }
    });
  });
}

function renderDashboard() {
  const sessions = state.sessions;
  const completed = sessions.filter(
    (s) => s.status === "completed" || s.status === "completed_with_limitations"
  ).length;
  const inProgress = sessions.filter((s) => s.status === "in_progress").length;
  const failed = sessions.filter(
    (s) => s.status === "failed" || s.status === "cancelled"
  ).length;

  el("stat-total").textContent = String(sessions.length);
  el("stat-completed").textContent = String(completed);
  el("stat-progress").textContent = String(inProgress);
  el("stat-failed").textContent = String(failed);

  const emptyBox = el("dashboard-empty-state");
  const listWrap = el("dashboard-activity-list");
  if (sessions.length === 0) {
    emptyBox.classList.remove("hidden");
    listWrap.classList.add("hidden");
    listWrap.innerHTML = "";
  } else {
    emptyBox.classList.add("hidden");
    listWrap.classList.remove("hidden");
    renderSessionsTable(listWrap, sessions.slice(0, 6));
  }
}

function renderHistory() {
  const query = el("history-search-input").value.trim().toLowerCase();
  const statusFilter = el("history-status-filter").value;

  const filtered = state.sessions.filter((s) => {
    const matchesText = !query || String(s.objective || "").toLowerCase().includes(query);
    const matchesStatus = statusFilter === "all" || s.status === statusFilter;
    return matchesText && matchesStatus;
  });

  const emptyBox = el("history-empty-state");
  const listWrap = el("history-list");
  if (filtered.length === 0) {
    emptyBox.classList.remove("hidden");
    listWrap.classList.add("hidden");
    listWrap.innerHTML = "";
  } else {
    emptyBox.classList.add("hidden");
    listWrap.classList.remove("hidden");
    renderSessionsTable(listWrap, filtered);
  }
}

async function openSavedSession(session) {
  if (session.status === "in_progress") {
    if (state.activeJob?.jobId === session.jobId) {
      renderExecutionView(state.activeJob);
      setActiveView("execution");
      return;
    }
    if (state.publicConfig && state.publicConfig.supportsServerJobLookup === false) {
      const expiredSession = {
        ...session,
        status: "failed",
        error: "Serverless execution did not finish before the tab closed.",
        updatedAt: new Date().toISOString(),
      };
      saveSessionLocally(expiredSession, true);
      renderExecutionView(expiredSession);
      setActiveView("execution");
      return;
    }

    const token = state.jobTokens[session.jobId] || "";
    try {
      const latest = await fetchResearchJob(session.jobId, token);
      state.activeJob = latest;
      saveSessionLocally(latest, true);
      if (latest.report && TERMINAL_STATUSES.has(latest.status)) {
        renderResultView(latest);
        setActiveView("result");
        return;
      }
      renderExecutionView(latest);
      setActiveView("execution");
      if (!TERMINAL_STATUSES.has(latest.status) && state.publicConfig?.supportsLiveStreaming !== false) {
        watchJobStream(latest.jobId, token);
      }
      return;
    } catch {
      const expiredSession = {
        ...session,
        status: "failed",
        error: "Active server session could not be resumed (job expired or server restarted).",
        updatedAt: new Date().toISOString(),
      };
      saveSessionLocally(expiredSession, true);
      showGlobalAlert("Previous in-progress session expired on the server and was marked failed.");
      renderExecutionView(expiredSession);
      setActiveView("execution");
      return;
    }
  }
  if (session.report) {
    renderResultView(session);
    setActiveView("result");
    return;
  }
  renderExecutionView(session);
  setActiveView("execution");
}

/* ==================== NEW RESEARCH & CLARIFICATION ==================== */
function resetNewResearchForm() {
  el("new-research-error").classList.add("hidden");
  el("new-research-error").textContent = "";
  el("clarification-box").classList.add("hidden");
  el("clarification-fields").innerHTML = "";
  state.pendingClarifications = false;
  el("start-research-label").textContent = "Start Research";
}

function showNewResearchError(message) {
  const box = el("new-research-error");
  box.textContent = message;
  box.classList.remove("hidden");
}

function setNewResearchLoading(loading) {
  el("start-research-submit-btn").disabled = loading;
  el("start-research-spinner").classList.toggle("hidden", !loading);
}

async function handleNewResearchSubmit(event) {
  event.preventDefault();
  el("new-research-error").classList.add("hidden");

  const objective = el("research-objective-input").value.trim();
  if (objective.length < 8) {
    showNewResearchError("Please enter a research objective of at least 8 characters.");
    return;
  }

  if (!state.publicConfig?.geminiConfigured) {
    showNewResearchError(
      "GEMINI_API_KEY is not configured on the server. Add GEMINI_API_KEY to your environment variables."
    );
    return;
  }

  setNewResearchLoading(true);
  try {
    if (!state.pendingClarifications) {
      const analysis = await analyzeObjective(objective);
      if (analysis.needsClarification && Array.isArray(analysis.questions) && analysis.questions.length > 0) {
        state.pendingClarifications = true;
        el("clarification-reason").textContent =
          analysis.reason || "A quick clarification will help the agent search more accurately.";
        el("clarification-fields").innerHTML = analysis.questions
          .map(
            (q, i) => `
            <div class="form-group">
              <label for="clarify-${i}">${escapeHtml(q.question)}</label>
              <input
                id="clarify-${i}"
                type="text"
                data-question="${escapeHtml(q.question)}"
                placeholder="${escapeHtml(q.placeholder || "Enter clarification...")}"
              />
            </div>
          `
          )
          .join("");
        el("clarification-box").classList.remove("hidden");
        el("start-research-label").textContent = "Confirm & Start Research";
        setNewResearchLoading(false);
        el("clarify-0")?.focus();
        return;
      }
    }

    const clarifications = {};
    el("clarification-fields")
      .querySelectorAll("input[data-question]")
      .forEach((input) => {
        const val = input.value.trim();
        if (val) {
          clarifications[input.dataset.question] = val;
        }
      });

    const { job, jobToken } = await startResearch(objective, clarifications);
    if (jobToken) {
      saveJobToken(job.jobId, jobToken);
    }
    state.activeJob = job;
    saveSessionLocally(job, true);

    resetNewResearchForm();
    el("research-objective-input").value = "";
    el("objective-char-count").textContent = "0 / 2000";

    renderExecutionView(job);
    setActiveView("execution");

    if (!TERMINAL_STATUSES.has(job.status)) {
      watchJobStream(job.jobId, jobToken || "");
    }
  } catch (err) {
    showNewResearchError(err.message || "Unable to start research session.");
    announceStatus(err.message || "Unable to start research session.");
  } finally {
    setNewResearchLoading(false);
  }
}

/* ==================== EXECUTION VIEW & SSE STREAM ==================== */
async function watchJobStream(jobId, jobToken) {
  if (state.streamAbort) {
    state.streamAbort.abort();
  }
  const controller = new AbortController();
  state.streamAbort = controller;

  try {
    await streamResearchEvents(
      jobId,
      (eventData) => {
        if (eventData.job) {
          state.activeJob = eventData.job;
          renderExecutionView(state.activeJob);
          saveSessionLocally(state.activeJob, TERMINAL_STATUSES.has(state.activeJob.status));
        }
      },
      controller.signal,
      jobToken
    );
    if (!controller.signal.aborted && !TERMINAL_STATUSES.has(state.activeJob?.status)) {
      const latest = await fetchResearchJob(jobId, jobToken);
      state.activeJob = latest;
      renderExecutionView(latest);
      saveSessionLocally(latest, true);
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    try {
      const latest = await fetchResearchJob(jobId, jobToken);
      state.activeJob = latest;
      renderExecutionView(latest);
      saveSessionLocally(latest, true);
    } catch (fallbackErr) {
      showGlobalAlert(`Live stream interrupted: ${fallbackErr.message}`);
    }
  }
}

async function handleCancelResearch() {
  const job = state.activeJob;
  if (!job || TERMINAL_STATUSES.has(job.status)) return;
  const cancelBtn = el("exec-cancel-btn");
  cancelBtn.disabled = true;
  try {
    const token = state.jobTokens[job.jobId] || "";
    const res = await cancelResearchJob(job.jobId, token);
    if (state.streamAbort) {
      state.streamAbort.abort();
    }
    if (res?.job) {
      state.activeJob = res.job;
      renderExecutionView(res.job);
      saveSessionLocally(res.job, true);
    }
  } catch (err) {
    showGlobalAlert(`Unable to cancel research: ${err.message}`);
  } finally {
    cancelBtn.disabled = false;
  }
}

function renderActivityLogIncremental(jobId, logs) {
  const logEl = el("live-activity-log");
  if (state.renderedLogJobId !== jobId) {
    state.renderedLogJobId = jobId;
    state.renderedLogIds = new Set();
    logEl.innerHTML = "";
  }

  let appended = false;
  for (const entry of logs) {
    const entryId = entry.id || `${entry.timestamp}-${entry.message}`;
    if (state.renderedLogIds.has(entryId)) {
      continue;
    }
    state.renderedLogIds.add(entryId);
    const li = document.createElement("li");
    li.className = `timeline-item level-${entry.level || "info"}`;
    const timeSpan = document.createElement("span");
    timeSpan.className = "timeline-time";
    timeSpan.textContent = formatDateTime(entry.timestamp);
    const msgSpan = document.createElement("span");
    msgSpan.textContent = entry.message;
    li.append(timeSpan, msgSpan);
    logEl.appendChild(li);
    appended = true;
  }

  if (appended) {
    logEl.scrollTop = logEl.scrollHeight;
  }
}

function renderExecutionView(job) {
  state.activeJob = job;
  el("exec-objective-title").textContent = job.objective || "Research Execution";

  const statusBadge = el("exec-status-badge");
  statusBadge.className = `status-badge status-${job.status || "in_progress"}`;
  statusBadge.textContent = formatStatusLabel(job.status);

  const isTerminal = TERMINAL_STATUSES.has(job.status);
  el("exec-status-subtitle").textContent = isTerminal
    ? `Finished (${formatStatusLabel(job.status)}) on ${formatDateTime(job.updatedAt)}`
    : "Agent is executing autonomous steps and tool calls...";

  el("exec-cancel-btn").classList.toggle("hidden", isTerminal);
  el("exec-view-report-btn").classList.toggle("hidden", !job.report);

  const announceKey = `${job.jobId}:${job.currentStep}:${job.status}`;
  if (state.lastAnnouncedStepKey !== announceKey) {
    state.lastAnnouncedStepKey = announceKey;
    const activeStep = (job.steps || []).find((s) => s.id === job.currentStep);
    if (isTerminal) {
      announceStatus(`Research ${formatStatusLabel(job.status)}.`);
    } else if (activeStep) {
      announceStatus(`${activeStep.label}: ${formatStatusLabel(activeStep.status)}`);
    }
  }

  const stepsEl = el("workflow-steps-list");
  stepsEl.innerHTML = (job.steps || [])
    .map(
      (step) => `
      <li class="workflow-step is-${escapeHtml(step.status)}"${
        step.status === "in_progress" ? ' aria-current="step"' : ""
      }>
        <div>
          <div class="step-title">${escapeHtml(step.label)}</div>
          ${step.summary ? `<div class="step-summary">${escapeHtml(step.summary)}</div>` : ""}
        </div>
        <span class="status-badge status-${escapeHtml(step.status)}">${escapeHtml(
        formatStatusLabel(step.status)
      )}</span>
      </li>
    `
    )
    .join("");

  const planEl = el("exec-plan-list");
  const plan = job.plan || [];
  if (plan.length === 0) {
    planEl.innerHTML = `<p class="muted-text">Waiting for Step 2: Research plan generation...</p>`;
  } else {
    planEl.innerHTML = plan
      .map(
        (task) => `
        <div class="plan-card">
          <div class="plan-card-top">
            <strong>${escapeHtml(task.title)}</strong>
            <span class="status-badge status-${escapeHtml(task.status)}">${escapeHtml(
          formatStatusLabel(task.status)
        )}</span>
          </div>
          <span class="tool-tag">${escapeHtml(task.tool)}</span>
          <div class="step-summary">${escapeHtml(task.queryOrUrl || "")}</div>
          ${task.resultSummary ? `<div class="step-summary">${escapeHtml(task.resultSummary)}</div>` : ""}
          ${task.error ? `<div class="plan-error">${escapeHtml(task.error)}</div>` : ""}
        </div>
      `
      )
      .join("");
  }

  renderActivityLogIncremental(job.jobId, job.activityLog || []);

  const sources = job.sources || [];
  el("exec-sources-count").textContent = String(sources.length);
  const sourcesEl = el("exec-sources-list");
  if (sources.length === 0) {
    sourcesEl.innerHTML = `<li class="muted-text">No sources collected yet.</li>`;
  } else {
    sourcesEl.innerHTML = sources
      .map((src) => {
        const safeUrl = sanitizeExternalUrl(src.url);
        const label = escapeHtml(src.title || src.url);
        const linkHtml = safeUrl
          ? `<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">${label}</a>`
          : `<span>${label}</span>`;
        return `
        <li class="source-item">
          ${linkHtml}
          ${src.snippet ? `<div class="step-summary">${escapeHtml(src.snippet)}</div>` : ""}
        </li>
      `;
      })
      .join("");
  }
}

/* ==================== FINAL RESULT VIEW ==================== */
function renderResultView(session) {
  state.activeResult = session;
  const report = session.report || {};

  el("result-objective-title").textContent = session.objective || "Research Result";
  el("result-date").textContent = formatDateTime(session.updatedAt || session.createdAt);

  const badge = el("result-status-badge");
  badge.className = `status-badge status-${session.status || "completed"}`;
  badge.textContent = formatStatusLabel(session.status);

  el("result-summary").textContent = report.summary || "No summary available.";

  const findings = report.keyFindings || [];
  el("result-findings-list").innerHTML = findings.length
    ? findings.map((f) => `<li>${escapeHtml(f)}</li>`).join("")
    : `<li class="muted-text">No key findings recorded.</li>`;

  const limitations = report.limitations || [];
  el("result-limitations-list").innerHTML = limitations.length
    ? limitations.map((l) => `<li>${escapeHtml(l)}</li>`).join("")
    : `<li class="muted-text">No major limitations reported for the collected scope.</li>`;

  el("result-detailed-report").innerHTML = renderSafeMarkdown(report.detailedReport || "");

  const sources = report.sources || session.sources || [];
  el("result-sources-list").innerHTML = sources.length
    ? sources
        .map((s) => {
          const safeUrl = sanitizeExternalUrl(s.url);
          const label = escapeHtml(s.title || s.url);
          return safeUrl
            ? `<li><a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">${label}</a></li>`
            : `<li><span>${label}</span></li>`;
        })
        .join("")
    : `<li class="muted-text">No external sources verified.</li>`;

  const completedTasks =
    report.completedTasks || (session.plan || []).filter((t) => t.status === "completed");
  const incompleteTasks =
    report.incompleteTasks || (session.plan || []).filter((t) => t.status !== "completed");

  el("result-completed-tasks").innerHTML = completedTasks.length
    ? completedTasks
        .map((t) => `<li><strong>${escapeHtml(t.title)}</strong> (${escapeHtml(t.tool)})</li>`)
        .join("")
    : `<li class="muted-text">None</li>`;

  el("result-incomplete-tasks").innerHTML = incompleteTasks.length
    ? incompleteTasks
        .map(
          (t) =>
            `<li><strong>${escapeHtml(t.title)}</strong> — ${escapeHtml(
              t.error || formatStatusLabel(t.status)
            )}</li>`
        )
        .join("")
    : `<li class="muted-text">None — all planned tasks completed.</li>`;
}

/* ==================== BOOTSTRAP & EVENT WIRING ==================== */
function wireEvents() {
  document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.view;
      if (target === "history") renderHistory();
      setActiveView(target);
    });
  });

  const goNewResearch = () => {
    resetNewResearchForm();
    setActiveView("new-research");
    el("research-objective-input").focus();
  };
  el("dash-header-new-btn").addEventListener("click", goNewResearch);
  el("dash-card-new-btn").addEventListener("click", goNewResearch);
  el("empty-start-btn").addEventListener("click", goNewResearch);
  el("history-new-btn").addEventListener("click", goNewResearch);
  el("result-new-btn").addEventListener("click", goNewResearch);

  el("view-all-history-btn").addEventListener("click", () => {
    renderHistory();
    setActiveView("history");
  });
  el("cancel-new-research-btn").addEventListener("click", () => setActiveView("dashboard"));
  el("result-dash-btn").addEventListener("click", () => setActiveView("dashboard"));

  el("fill-example-btn").addEventListener("click", () => {
    const textarea = el("research-objective-input");
    textarea.value = EXAMPLE_OBJECTIVE;
    el("objective-char-count").textContent = `${EXAMPLE_OBJECTIVE.length} / 2000`;
    textarea.focus();
  });

  el("research-objective-input").addEventListener("input", (e) => {
    el("objective-char-count").textContent = `${e.target.value.length} / 2000`;
  });

  el("new-research-form").addEventListener("submit", handleNewResearchSubmit);
  el("exec-cancel-btn").addEventListener("click", handleCancelResearch);

  el("exec-view-report-btn").addEventListener("click", () => {
    if (state.activeJob) {
      renderResultView(state.activeJob);
      setActiveView("result");
    }
  });

  el("copy-report-btn").addEventListener("click", async () => {
    if (!state.activeResult?.report) return;
    const text = `# ${state.activeResult.objective}\n\n## Summary\n${state.activeResult.report.summary}\n\n${state.activeResult.report.detailedReport}`;
    try {
      await navigator.clipboard.writeText(text);
      el("copy-report-btn").textContent = "Copied!";
      announceStatus("Report markdown copied to clipboard.");
      setTimeout(() => {
        el("copy-report-btn").textContent = "Copy Markdown";
      }, 1800);
    } catch {
      showGlobalAlert("Clipboard permission denied.");
    }
  });

  el("history-search-input").addEventListener("input", renderHistory);
  el("history-status-filter").addEventListener("change", renderHistory);

  el("mobile-menu-btn").addEventListener("click", openMobileDrawer);
  el("sidebar-backdrop").addEventListener("click", () => closeMobileDrawer({ restoreFocus: true }));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeMobileDrawer({ restoreFocus: true });
    }
  });
}

async function bootstrap() {
  state.jobTokens = loadJobTokens();
  wireEvents();
  state.sessions = loadSavedSessions();
  renderDashboard();
  renderHistory();
  setActiveView("dashboard");

  try {
    state.publicConfig = await fetchPublicConfig();
    const missing = state.publicConfig.missingEnvVars || [];
    if (missing.length > 0) {
      showGlobalAlert(
        `Missing server configuration (${missing.join(", ")}). Update your environment variables before running live AI research.`
      );
    }
    const serverlessNote = el("serverless-mode-note");
    if (serverlessNote && state.publicConfig.supportsLiveStreaming === false) {
      serverlessNote.textContent =
        "Running in synchronous serverless mode: live step streaming and mid-run cancellation require local or container hosting; results appear once execution finishes.";
      serverlessNote.classList.remove("hidden");
    }
  } catch {
    showGlobalAlert(
      "Unable to contact backend server (/api/public-config). Make sure the server is running."
    );
  }
}

bootstrap();
