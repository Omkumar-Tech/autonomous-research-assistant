/**
 * Main controller for Autonomous Research Assistant (ARA).
 */

import {
  analyzeObjective,
  fetchPublicConfig,
  fetchResearchJob,
  startResearch,
  streamResearchEvents,
} from "./api.js";
import {
  getIdToken,
  initFirebase,
  listUserResearchSessions,
  loginEmail,
  loginGoogle,
  logoutFirebase,
  mapAuthError,
  observeAuth,
  saveResearchSession,
  sendPasswordReset,
  signupEmail,
  syncUserProfile,
} from "./firebase.js";
import { escapeHtml, renderSafeMarkdown } from "./markdown.js";

const EXAMPLE_OBJECTIVE =
  "Research renewable energy developments in India and prepare a structured report.";

const state = {
  publicConfig: null,
  user: null,
  authMode: "login",
  sessions: [],
  activeJob: null,
  activeResult: null,
  streamAbort: null,
  pendingClarifications: false,
  lastFirestoreSyncMs: 0,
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
  };
  return labels[status] || String(status || "Unknown");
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

function setActiveView(viewName) {
  const views = ["dashboard", "new-research", "execution", "result", "history", "account"];
  for (const name of views) {
    const section = el(`view-${name}`);
    if (section) {
      section.classList.toggle("hidden", name !== viewName);
    }
  }
  document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  closeMobileDrawer();
  el("main-content")?.focus();
}

function openMobileDrawer() {
  el("sidebar-nav").classList.add("open");
  el("sidebar-backdrop").classList.remove("hidden");
  el("mobile-menu-btn").setAttribute("aria-expanded", "true");
}

function closeMobileDrawer() {
  el("sidebar-nav").classList.remove("open");
  el("sidebar-backdrop").classList.add("hidden");
  el("mobile-menu-btn").setAttribute("aria-expanded", "false");
}

/* ==================== AUTH SCREEN LOGIC ==================== */
function setAuthMode(mode) {
  state.authMode = mode;
  const isLogin = mode === "login";
  el("tab-login").classList.toggle("active", isLogin);
  el("tab-signup").classList.toggle("active", !isLogin);
  el("tab-login").setAttribute("aria-selected", String(isLogin));
  el("tab-signup").setAttribute("aria-selected", String(!isLogin));
  el("auth-submit-label").textContent = isLogin ? "Login" : "Create Account";
  el("auth-switch-prompt").textContent = isLogin
    ? "New to Autonomous Research Assistant?"
    : "Already have an account?";
  el("auth-switch-link").textContent = isLogin ? "Sign Up" : "Login";
  el("forgot-password-btn").classList.toggle("hidden", !isLogin);
  el("auth-password").setAttribute("autocomplete", isLogin ? "current-password" : "new-password");
  hideAuthError();
  hideAuthSuccess();
}

function showAuthError(message) {
  hideAuthSuccess();
  const alertBox = el("auth-error-alert");
  alertBox.textContent = message;
  alertBox.classList.remove("hidden");
}

function hideAuthError() {
  el("auth-error-alert").classList.add("hidden");
  el("auth-error-alert").textContent = "";
}

function showAuthSuccess(message) {
  hideAuthError();
  const alertBox = el("auth-success-alert");
  alertBox.textContent = message;
  alertBox.classList.remove("hidden");
}

function hideAuthSuccess() {
  el("auth-success-alert").classList.add("hidden");
  el("auth-success-alert").textContent = "";
}

function setAuthLoading(loading) {
  el("auth-submit-btn").disabled = loading;
  el("auth-spinner").classList.toggle("hidden", !loading);
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  hideAuthError();

  if (!state.publicConfig?.firebaseConfigured) {
    showAuthError(
      "Firebase Authentication is not configured yet. Set FIREBASE_* variables in .env and restart the server."
    );
    return;
  }

  const email = el("auth-email").value.trim();
  const password = el("auth-password").value;
  const remember = el("remember-session").checked;

  if (!email || !email.includes("@")) {
    showAuthError("Please enter a valid email address.");
    return;
  }
  if (!password || password.length < 6) {
    showAuthError("Password must be at least 6 characters long.");
    return;
  }

  setAuthLoading(true);
  try {
    if (state.authMode === "login") {
      await loginEmail(email, password, remember);
    } else {
      await signupEmail(email, password, remember);
    }
  } catch (err) {
    showAuthError(mapAuthError(err));
  } finally {
    setAuthLoading(false);
  }
}

async function handlePasswordReset() {
  hideAuthError();
  hideAuthSuccess();

  if (!state.publicConfig?.firebaseConfigured) {
    showAuthError(
      "Firebase Authentication is not configured yet. Set FIREBASE_* variables in .env and restart the server."
    );
    return;
  }

  const email = el("auth-email").value.trim();
  if (!email || !email.includes("@")) {
    showAuthError("Enter your account email address above, then click Forgot password.");
    el("auth-email").focus();
    return;
  }

  setAuthLoading(true);
  try {
    await sendPasswordReset(email);
    showAuthSuccess(`Password reset email sent to ${email}. Check your inbox.`);
  } catch (err) {
    showAuthError(mapAuthError(err));
  } finally {
    setAuthLoading(false);
  }
}

async function handleGoogleSignIn() {
  hideAuthError();
  if (!state.publicConfig?.googleSignInEnabled) {
    showAuthError("Google Sign-In is not enabled in server configuration.");
    return;
  }
  setAuthLoading(true);
  try {
    await loginGoogle(el("remember-session").checked);
  } catch (err) {
    showAuthError(mapAuthError(err));
  } finally {
    setAuthLoading(false);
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
  const failed = sessions.filter((s) => s.status === "failed").length;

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

async function refreshUserSessions() {
  if (!state.user) return;
  try {
    state.sessions = await listUserResearchSessions(state.user.uid);
    showGlobalAlert("");
  } catch (err) {
    showGlobalAlert(
      `Unable to load saved Firestore history: ${err.message}. Check your Firestore security rules and network connection.`
    );
  }
  renderDashboard();
  renderHistory();
}

function openSavedSession(session) {
  if (session.status === "in_progress" && state.activeJob?.jobId === session.jobId) {
    renderExecutionView(state.activeJob);
    setActiveView("execution");
    return;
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
      "GEMINI_API_KEY is not configured on the server. Add your Gemini key to .env to run autonomous research."
    );
    return;
  }

  setNewResearchLoading(true);
  try {
    const idToken = await getIdToken();

    if (!state.pendingClarifications) {
      const analysis = await analyzeObjective(objective, idToken);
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

    const { job } = await startResearch(objective, clarifications, idToken);
    state.activeJob = job;

    try {
      await saveResearchSession(state.user.uid, job);
      await refreshUserSessions();
    } catch (fsErr) {
      showGlobalAlert(`Session started, but initial Firestore save failed: ${fsErr.message}`);
    }

    resetNewResearchForm();
    el("research-objective-input").value = "";
    el("objective-char-count").textContent = "0 / 2000";

    renderExecutionView(job);
    setActiveView("execution");
    const isTerminal = ["completed", "completed_with_limitations", "failed"].includes(job.status);
    if (!isTerminal) {
      watchJobStream(job.jobId, idToken);
    }
  } catch (err) {
    showNewResearchError(err.message || "Unable to start research session.");
  } finally {
    setNewResearchLoading(false);
  }
}

/* ==================== EXECUTION VIEW & SSE STREAM ==================== */
async function syncJobToFirestore(job, force = false) {
  if (!state.user || !job) return;
  const now = Date.now();
  if (!force && now - state.lastFirestoreSyncMs < 2500) {
    return;
  }
  state.lastFirestoreSyncMs = now;
  try {
    await saveResearchSession(state.user.uid, job);
  } catch (err) {
    if (force) {
      showGlobalAlert(`Unable to save final session to Firestore: ${err.message}`);
    }
  }
}

async function watchJobStream(jobId, idToken) {
  if (state.streamAbort) {
    state.streamAbort.abort();
  }
  const controller = new AbortController();
  state.streamAbort = controller;

  try {
    await streamResearchEvents(
      jobId,
      idToken,
      async (eventData) => {
        if (eventData.job) {
          state.activeJob = eventData.job;
          renderExecutionView(state.activeJob);
          const isTerminal = ["completed", "completed_with_limitations", "failed"].includes(
            state.activeJob.status
          );
          await syncJobToFirestore(state.activeJob, isTerminal);
          if (isTerminal) {
            await refreshUserSessions();
          }
        }
      },
      controller.signal
    );
  } catch (err) {
    if (err.name === "AbortError") return;
    // Fallback single fetch if SSE drops
    try {
      const latest = await fetchResearchJob(jobId, idToken);
      state.activeJob = latest;
      renderExecutionView(latest);
      await syncJobToFirestore(latest, true);
      await refreshUserSessions();
    } catch (fallbackErr) {
      showGlobalAlert(`Live stream interrupted: ${fallbackErr.message}`);
    }
  }
}

function renderExecutionView(job) {
  state.activeJob = job;
  el("exec-objective-title").textContent = job.objective || "Research Execution";

  const statusBadge = el("exec-status-badge");
  statusBadge.className = `status-badge status-${job.status || "in_progress"}`;
  statusBadge.textContent = formatStatusLabel(job.status);

  const isTerminal = ["completed", "completed_with_limitations", "failed"].includes(job.status);
  el("exec-status-subtitle").textContent = isTerminal
    ? `Finished on ${formatDateTime(job.updatedAt)}`
    : "Agent is executing autonomous steps and tool calls...";

  const viewReportBtn = el("exec-view-report-btn");
  if (job.report) {
    viewReportBtn.classList.remove("hidden");
  } else {
    viewReportBtn.classList.add("hidden");
  }

  // Render 6 workflow steps
  const stepsEl = el("workflow-steps-list");
  stepsEl.innerHTML = (job.steps || [])
    .map(
      (step) => `
      <li class="workflow-step is-${escapeHtml(step.status)}">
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

  // Render dynamic research plan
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

  // Render Live Activity Log
  const logEl = el("live-activity-log");
  const logs = job.activityLog || [];
  logEl.innerHTML = logs
    .map(
      (entry) => `
      <li class="timeline-item level-${escapeHtml(entry.level || "info")}">
        <span class="timeline-time">${escapeHtml(formatDateTime(entry.timestamp))}</span>
        <span>${escapeHtml(entry.message)}</span>
      </li>
    `
    )
    .join("");
  logEl.scrollTop = logEl.scrollHeight;

  // Render Collected Sources
  const sources = job.sources || [];
  el("exec-sources-count").textContent = String(sources.length);
  const sourcesEl = el("exec-sources-list");
  if (sources.length === 0) {
    sourcesEl.innerHTML = `<li class="muted-text">No sources collected yet.</li>`;
  } else {
    sourcesEl.innerHTML = sources
      .map(
        (src) => `
        <li class="source-item">
          <a href="${escapeHtml(src.url)}" target="_blank" rel="noopener noreferrer">
            ${escapeHtml(src.title || src.url)}
          </a>
          ${src.snippet ? `<div class="step-summary">${escapeHtml(src.snippet)}</div>` : ""}
        </li>
      `
      )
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
        .map(
          (s) => `
          <li>
            <a href="${escapeHtml(s.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(
            s.title || s.url
          )}</a>
          </li>
        `
        )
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

/* ==================== ACCOUNT VIEW ==================== */
function renderAccountView(user) {
  el("account-email").textContent = user.email || "—";
  el("account-uid").textContent = user.uid || "—";
  el("account-verified").textContent = user.emailVerified ? "Verified" : "Not verified";
  const providerIds = (user.providerData || []).map((p) => p.providerId).join(", ");
  el("account-provider").textContent = providerIds || "password";
  el("account-created").textContent = user.metadata?.creationTime || "—";
  el("account-last-signin").textContent = user.metadata?.lastSignInTime || "—";
}

/* ==================== BOOTSTRAP & EVENT WIRING ==================== */
function wireEvents() {
  el("tab-login").addEventListener("click", () => setAuthMode("login"));
  el("tab-signup").addEventListener("click", () => setAuthMode("signup"));
  el("auth-switch-link").addEventListener("click", () =>
    setAuthMode(state.authMode === "login" ? "signup" : "login")
  );

  el("toggle-password-btn").addEventListener("click", () => {
    const input = el("auth-password");
    const btn = el("toggle-password-btn");
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    btn.setAttribute("aria-pressed", String(!showing));
    btn.setAttribute("aria-label", showing ? "Show password" : "Hide password");
  });

  el("auth-form").addEventListener("submit", handleAuthSubmit);
  el("forgot-password-btn").addEventListener("click", handlePasswordReset);
  el("google-signin-btn").addEventListener("click", handleGoogleSignIn);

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
      setTimeout(() => {
        el("copy-report-btn").textContent = "Copy Markdown";
      }, 1800);
    } catch {
      showGlobalAlert("Clipboard permission denied.");
    }
  });

  el("history-search-input").addEventListener("input", renderHistory);
  el("history-status-filter").addEventListener("change", renderHistory);

  const doLogout = async () => {
    if (state.streamAbort) {
      state.streamAbort.abort();
    }
    await logoutFirebase();
  };
  el("logout-btn").addEventListener("click", doLogout);
  el("account-logout-btn").addEventListener("click", doLogout);

  el("mobile-menu-btn").addEventListener("click", openMobileDrawer);
  el("sidebar-backdrop").addEventListener("click", closeMobileDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeMobileDrawer();
    }
  });
}

async function bootstrap() {
  wireEvents();

  try {
    state.publicConfig = await fetchPublicConfig();
  } catch (err) {
    el("auth-config-alert").classList.remove("hidden");
    el("auth-config-message").textContent =
      "Unable to contact backend server (/api/public-config). Make sure server.py is running.";
    return;
  }

  if (!state.publicConfig.firebaseConfigured) {
    el("auth-config-alert").classList.remove("hidden");
    el("auth-config-message").textContent =
      "Firebase credentials are missing. Copy .env.example to .env, add your FIREBASE_* and GEMINI_API_KEY values, and restart the server.";
  } else {
    try {
      await initFirebase(state.publicConfig.firebaseConfig);
    } catch (err) {
      el("auth-config-alert").classList.remove("hidden");
      el("auth-config-message").textContent =
        `Failed to initialize Firebase SDK: ${err.message}`;
    }
  }

  if (state.publicConfig.googleSignInEnabled) {
    el("google-signin-wrap").classList.remove("hidden");
  }

  observeAuth(async (user) => {
    state.user = user;
    if (!user) {
      state.sessions = [];
      state.activeJob = null;
      state.activeResult = null;
      el("app-shell").classList.add("hidden");
      el("auth-screen").classList.remove("hidden");
      return;
    }

    el("auth-screen").classList.add("hidden");
    el("app-shell").classList.remove("hidden");
    el("sidebar-user-email").textContent = user.email || user.uid;
    el("mobile-user-badge").textContent = user.email || "";

    renderAccountView(user);
    setActiveView("dashboard");
    try {
      await syncUserProfile(user);
    } catch {
      // Non-fatal if Firestore profile write fails; research history refresh below surfaces rule errors.
    }
    await refreshUserSessions();
  });
}

bootstrap();
