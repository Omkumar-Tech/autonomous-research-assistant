# Autonomous Research Assistant (ARA) — Technical Evaluation & Audit Report

**Audit Date:** 2026-12-09  
**Workspace Audited:** `D:\prompt war`  
**Git HEAD at Audit:** `aa53190` (`main` branch, clean working tree)  
**Overall Score:** **85.17 / 100** *(unweighted mean across all 6 official evaluation categories)*

---

## Score Summary

| Category | Previous Score | Current Audit Score | Key Driver of Change |
|---|---:|---:|---|
| 1. Code Quality | 86 | **87 / 100** | Clean modular split & `dispatch_request` unification; offset by 365-line `_run_job()` & lock inconsistency |
| 2. Security | 99 | **78 / 100** | Secrets & SSRF protections intact, but Firebase Auth & `firestore.rules` removal left public API routes unauthenticated |
| 3. Efficiency | 80 | **81 / 100** | Zero-dependency stdlib & `VERCEL=1` task bounds; offset by sequential HTTP/LLM calls & full-state deep copies |
| 4. Testing | 98 | **85 / 100** | 17/17 Python unit/integration tests pass; penalized for zero JS/browser tests & mocked-only agent integration |
| 5. Accessibility | 96 | **91 / 100** | Strong landmarks, skip link, `:focus-visible`, labels; minor contrast, mobile focus-trap, & live-region gaps |
| 6. Problem Statement Alignment | 99 | **89 / 100** | Real 6-step autonomous workflow & adaptation intact; cloud auth/history removed & live Vercel run unverified |
| **Overall Score** | **93.74** | **85.17 / 100** | Transparent evidence-based evaluation of current repository state |

---

## Verification Scope: Verified vs. Not Tested

### Directly Verified During This Audit
- **Static compilation:** `python -m compileall -q app server.py tests` exited with code `0`.
- **Automated test suite:** `python -m unittest discover -s tests -v` ran **17 tests** and passed **17/17** in `5.785s` ([tests/test_agent_and_api.py](tests/test_agent_and_api.py), [tests/test_security_and_config.py](tests/test_security_and_config.py)).
- **Local HTTP server verification (`server.py` on ephemeral port `127.0.0.1`):**
  - `GET /` (`200`, `text/html; charset=utf-8`), `/css/styles.css` (`200`, `text/css; charset=utf-8`), `/js/app.js`, `/js/api.js`, `/js/markdown.js` (`200`, `application/javascript; charset=utf-8`), `/favicon.svg` (`200`, `image/svg+xml`).
  - `GET /api/health` (`200`, `{"status": "ok", "geminiConfigured": true, ...}`) and `GET /api/public-config` (`200`, `{"appName": "Autonomous Research Assistant", "geminiConfigured": true, "googleCustomSearchConfigured": false, "missingEnvVars": []}` — zero secrets exposed).
  - Security headers (`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`) verified on responses.
  - Static path restriction verified: `/server.py`, `/.env`, `/.env.example`, and `/../etc/passwd` all returned `404`.
  - Input validation verified: `POST /api/research/analyze` with `{"objective":"abc"}` returned `400` (`"Please enter a clearer research objective (at least 8 characters)."`).
  - Clean shutdown via `python server.py --stop`.

### Not Tested / Could Not Be Verified in This Audit
- **Live Vercel deployment (`https://*.vercel.app`):** `vercel` CLI and deployment URL were not available in this sandboxed audit; live serverless execution timing under Vercel's runtime limits could not be measured.
- **Live browser UI & interactive accessibility:** No browser automation (`chrome_devtools` MCP / Playwright) was available in this audit, so runtime DOM behavior, `localStorage` persistence across reloads, keyboard tab order, and rendered pixel contrast ratios could not be tested in a live browser.
- **Live external network calls (Gemini API, Bing News RSS, OpenAlex, Wikipedia, `fetch_webpage`):** The sandbox blocks outbound DNS/network access, so live API execution was not re-run during this read-only audit (verified via mocked tests locally).

---

## 1. Code Quality — **87 / 100**

### Detailed Findings
The backend and frontend are cleanly organized without unnecessary frameworks (`requirements.txt` requires zero third-party packages). Request handling is unified through `dispatch_request()` ([server.py#L150-L221](server.py#L150-L221)), which serves both local `ARAThreadingHTTPServer` and the Vercel PEP 3333 WSGI `app` ([server.py#L332-L368](server.py#L332-L368)). Frontend modules cleanly separate API transport ([js/api.js](js/api.js)), XSS-safe Markdown parsing ([js/markdown.js](js/markdown.js)), and UI state ([js/app.js](js/app.js)).

### Issues Identified
- **Critical:** None.
- **High:** None.
- **Medium:**
  1. **Monolithic `_run_job()` orchestrator:** [app/agent.py#L357-L722](app/agent.py#L357-L722) spans 365 lines executing all 6 workflow steps, error recovery, and report synthesis in one method, increasing cognitive load and making individual steps harder to unit test.
  2. **Inconsistent thread-lock usage on `self._jobs[job_id]`:** While mutations acquire `self._lock`, several reads inside `_execute_plan_tasks()` and `_run_job()` access `self._jobs[job_id]` without holding `self._lock` ([app/agent.py#L256](app/agent.py#L256), [app/agent.py#L275](app/agent.py#L275), [app/agent.py#L322](app/agent.py#L322), [app/agent.py#L343](app/agent.py#L343), [app/agent.py#L476](app/agent.py#L476), [app/agent.py#L512-L523](app/agent.py#L512-L523)).
- **Low:**
  1. **Dead CSS from removed auth/account screens:** [css/styles.css#L80-L260](css/styles.css#L80-L260) (`.auth-shell`, `.auth-brand`, `.auth-card`, etc.) and [css/styles.css#L991-L1032](css/styles.css#L991-L1032) (`.account-panel`, `.account-details`) remain unused after commit `a2f9f38`.
  2. **Unused helper functions:** `GeminiClient.extract_function_calls()` ([app/gemini_client.py#L146-L152](app/gemini_client.py#L146-L152)) is never called; `_unwrap_ddg_url()` and `_parse_ddg_results()` ([app/tools.py#L64-L119](app/tools.py#L64-L119)) are no longer invoked by `search_web()`.

### Recommended Fixes
- Extract each step of `_run_job()` into dedicated methods (`_understand_objective`, `_create_plan`, `_run_adaptation_loop`, `_build_final_report`).
- Read `currentStep` and `plan`/`sources` snapshots under `self._lock` (or pass `step_id` explicitly into `_execute_plan_tasks()`).
- Prune unused `.auth-*` and `.account-*` CSS rules and dead helper code.

---

## 2. Security — **78 / 100**

### Detailed Findings
Secret handling and outbound network safety are strong:
- `GEMINI_API_KEY` and `GOOGLE_SEARCH_API_KEY` are read server-side only ([app/config.py#L71-L97](app/config.py#L71-L97)) and excluded from `Settings.public_config()` ([app/config.py#L60-L68](app/config.py#L60-L68)).
- `validate_external_url()` ([app/security.py#L68-L116](app/security.py#L68-L116)) blocks non-HTTP(S) schemes, embedded URL credentials, internal hostnames (`localhost`, `.local`, `.internal`), and non-public IP ranges (`is_private`, `is_loopback`, `is_link_local`, etc.). `fetch_webpage()` validates every redirect hop ([app/tools.py#L497-L503](app/tools.py#L497-L503)).
- `_safe_static_path()` ([server.py#L81-L90](server.py#L81-L90)) enforces strict path allowlisting (`index.html`, `favicon.svg`, `css/`, `js/`), confirmed live (`404` on `/server.py`, `/.env`, `/.env.example`, `/../etc/passwd`).
- Frontend escapes all dynamic text and Markdown via `escapeHtml()` and `renderSafeMarkdown()` ([js/markdown.js#L5-L66](js/markdown.js#L5-L66)), limiting Markdown links to `https?://`.

### Issues Identified
- **Critical:** None (no server secrets are exposed to clients or tracked in Git).
- **High:**
  1. **Unauthenticated public API routes & shared job namespace:** In [server.py#L36](server.py#L36) and [server.py#L175-L215](server.py#L175-L215), authentication was removed and all sessions use `PUBLIC_USER_ID = "public"`. Any internet visitor on a public deployment can call `POST /api/research/analyze` and `POST /api/research/start` (consuming the owner's `GEMINI_API_KEY` quota) and read/stream any active in-memory `jobId`.
  2. **No rate limiting or abuse throttling:** Neither [server.py](server.py) nor [vercel.json](vercel.json) enforces IP or token-bucket rate limits on `POST /api/research/*`.
  3. **Cloud auth & Firestore rules removed:** Commit `a2f9f38` deleted `firestore.rules` and `js/firebase.js`, removing server-enforced user isolation and persistent cloud data access control.
- **Medium:**
  1. **Missing `Content-Security-Policy` header:** `_security_headers()` ([server.py#L93-L98](server.py#L93-L98)) sets `X-Content-Type-Options`, `X-Frame-Options`, and `Referrer-Policy`, but omits `Content-Security-Policy`.
- **Low:**
  1. **DNS rebinding TOCTOU window:** `validate_external_url()` resolves DNS before `http_request()` opens the TCP socket ([app/security.py#L105-L114](app/security.py#L105-L114), [app/http_utils.py#L82](app/http_utils.py#L82)).
  2. **Escaped ampersands in Markdown link URLs:** [js/markdown.js#L17](js/markdown.js#L17) runs after `escapeHtml()` ([js/markdown.js#L42](js/markdown.js#L42)), which preserves XSS safety, though `&` in query strings becomes `&amp;` inside `href` (safe in HTML5 attributes, minor cosmetic/parser edge case).

### Recommended Fixes
- Add server-side IP rate limiting (or re-enable optional token/passcode protection for public Vercel deployments) on `POST /api/research/analyze` and `POST /api/research/start`.
- Add `Content-Security-Policy: default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:` to `_security_headers()` in [server.py#L93-L98](server.py#L93-L98).

---

## 3. Efficiency — **81 / 100**

### Detailed Findings
The application has a tiny footprint (~341 KB excluding `.git` and `__pycache__`), zero Python runtime package dependencies, and bounded Vercel serverless execution (`maxDuration: 60` in [vercel.json](vercel.json), reduced task/fetch/adaptation limits when `VERCEL=1` in [app/agent.py#L311-L512](app/agent.py#L311-L512)). Browser history is capped at 50 entries in `localStorage` ([js/app.js#L90](js/app.js#L90)).

### Issues Identified
- **Critical:** None.
- **High:**
  1. **Sequential network & LLM pipeline:** `_execute_plan_tasks()` ([app/agent.py#L242-L345](app/agent.py#L242-L345)) runs planned searches and up to 3 `fetch_webpage()` calls (`timeout=12.0` each) sequentially. Similarly, `search_wikipedia()` ([app/tools.py#L438-L461](app/tools.py#L438-L461)) fetches article summaries one by one. In synchronous Vercel serverless mode, worst-case latency can approach timeout thresholds.
- **Medium:**
  1. **Full-object `json.loads(json.dumps(job))` on every SSE emit:** `_emit()` ([app/agent.py#L165](app/agent.py#L165)) deep-copies the entire `job` dict (including growing `activityLog` and `sources` excerpts) on every single log message and status update.
  2. **Unbounded in-memory `ResearchJobManager._jobs` dict:** [app/agent.py#L80](app/agent.py#L80) never evicts completed jobs or trims large `excerpt` payloads after report generation, causing steady RAM growth in long-running server instances.
  3. **No caching for external tool calls:** Repeated identical queries/URLs across tasks or adaptation rounds re-hit Bing News RSS, OpenAlex, Wikipedia, and target webpages.
  4. **Full `localStorage` re-serialization per SSE event:** `watchJobStream()` ([js/app.js#L354](js/app.js#L354)) calls `saveSessionLocally()` on every streamed event rather than throttling intermediate saves and saving unconditionally on completion.
- **Low:**
  1. **No static asset HTTP caching:** `_static_response()` ([server.py#L124-L147](server.py#L124-L147)) reads static files from disk on every request without `ETag` or `Cache-Control` for immutable/versioned CSS/JS.

### Recommended Fixes
- Parallelize independent `fetch_webpage()` and `search_wikipedia()` summary calls using `concurrent.futures.ThreadPoolExecutor(max_workers=4)`.
- Evict old terminal jobs in `ResearchJobManager._jobs` (e.g. LRU cap of 50 jobs or TTL) and avoid deep-copying large source excerpts into SSE `activity` events.
- Throttle `saveSessionLocally()` inside `watchJobStream()` to once every ~2.5s plus a forced save on terminal status.

---

## 4. Testing — **85 / 100**

### Detailed Findings
Automated Python tests are fast, deterministic, and verify core security, tool parsing, error surfacing, server lifecycle, and WSGI/SSE endpoints:
- `python -m unittest discover -s tests -v`: **17/17 tests passed** (`5.785s`).
  - [tests/test_agent_and_api.py](tests/test_agent_and_api.py) (6 tests): adaptation on `fetch_webpage` 403, honest failure when all tools fail, live `ThreadingHTTPServer` + SSE end-to-end, duplicate-launch prevention + restart, `--stop` PID cleanup, and Vercel `wsgi_app` synchronous execution.
  - [tests/test_security_and_config.py](tests/test_security_and_config.py) (11 tests): secret exclusion in `public_config()`, placeholder detection, frontend secret/Firebase absence, objective/clarification validation, SSRF URL blocking, HTML script stripping, DDG/Bing RSS parsing, OpenAlex abstract reconstruction, and non-masking of `403`/`429`/`503` search errors.
- Live local probe (`server.py` on ephemeral port) confirmed static files, `/api/health`, `/api/public-config`, `404` on `/server.py` and `/.env`, and `400` validation.

### Issues Identified
- **Critical:** None.
- **High:**
  1. **Zero automated frontend / browser tests:** [js/app.js](js/app.js), [js/api.js](js/api.js), and [js/markdown.js](js/markdown.js) have no JavaScript unit tests (e.g. `renderSafeMarkdown` XSS edge cases, `localStorage` history filtering/sorting) and no headless browser end-to-end UI tests.
- **Medium:**
  1. **`GeminiClient` HTTP error/retry paths lack direct unit tests:** [app/gemini_client.py#L74-L133](app/gemini_client.py#L74-L133) (including `429`/`503` retries, fence stripping, and non-dict JSON errors) is bypassed by `FakeGeminiClient` in `test_agent_and_api.py`.
  2. **Live Vercel deployment not verified:** Live behavior on Vercel (`https://*.vercel.app`) was not tested in this audit.
- **Low:**
  1. **No test covering `fetch_webpage()` redirect-to-private-IP SSRF guard:** Redirect validation in [app/tools.py#L497-L503](app/tools.py#L497-L503) is verified by inspection rather than a dedicated mock redirect test.

### Recommended Fixes
- Add unit tests for `GeminiClient.generate_content()` / `generate_json()` retry/error handling and `fetch_webpage()` redirect SSRF blocking.
- Add Node/browser or lightweight JS unit checks for `renderSafeMarkdown()` and `localStorage` session persistence, and verify the live Vercel URL after setting `GEMINI_API_KEY`.

---

## 5. Accessibility — **91 / 100**

### Detailed Findings
[index.html](index.html) and [css/styles.css](css/styles.css) implement strong baseline accessibility:
- Skip-to-content link ([index.html#L12](index.html#L12), [css/styles.css#L60-L73](css/styles.css#L60-L73)) and visible `:focus-visible` ring ([css/styles.css#L75-L78](css/styles.css#L75-L78)).
- Semantic structure (`<aside>`, `<main id="main-content" tabindex="-1">`, `<header>`, `<section>`, `<article>`).
- Explicit `<label for="...">` pairs for the research objective ([index.html#L154](index.html#L154)), history search/filter ([index.html#L309-L314](index.html#L309-L314)), and dynamically created clarification inputs ([js/app.js#L289](js/app.js#L289)).
- `aria-live="polite"` on Live Activity Log ([index.html#L228](index.html#L228)), `role="alert"` / `role="status"` on alerts, `aria-expanded`/`aria-controls` + `Escape` close on the mobile menu ([index.html#L16-L23](index.html#L16-L23), [js/app.js#L597-L601](js/app.js#L597-L601)), and responsive breakpoints (`980px` and `780px`, [css/styles.css#L1025-L1113](css/styles.css#L1025-L1113)).

### Issues Identified
- **Critical:** None.
- **High:** None.
- **Medium:**
  1. **Mobile navigation drawer lacks focus trap & focus restoration:** Opening `#sidebar-nav` ([js/app.js#L114-L124](js/app.js#L114-L124)) does not trap `Tab` navigation inside the drawer or return focus to `#mobile-menu-btn` when closed with `Escape`.
  2. **Contrast ratios not verified in browser; potential small-text marginal contrast:** `--text-muted: #64748b` on `#f5f3ff` / `#ffffff` and small `0.75rem–0.82rem` labels (`.timeline-time`, `.input-meta`, `.status-completed_with_limitations`) sit close to the WCAG AA `4.5:1` threshold and need automated browser contrast verification.
- **Low:**
  1. **Missing `aria-current="page"` on active sidebar nav item:** [js/app.js#L107-L109](js/app.js#L107-L109) toggles `.active` visually without updating `aria-current`.
  2. **Full `innerHTML` replacement on `aria-live="polite"` log:** [js/app.js#L436](js/app.js#L436) re-writes the entire `<ul id="live-activity-log">` on every update, which can cause assistive tech to re-read prior entries.

### Recommended Fixes
- Add focus management (`#mobile-menu-btn` focus restore on `Escape`/backdrop close, `inert` on `<main>` while drawer is open on mobile).
- Darken `--text-muted` slightly (e.g. `#475569`) for guaranteed `>= 4.5:1` contrast, toggle `aria-current="page"`, and append only new `<li>` elements to `#live-activity-log`.

---

## 6. Problem Statement Alignment — **89 / 100**

### Detailed Findings
The application genuinely implements Challenge 1 ("Build an AI Agent That Gets Things Done") without fake buttons, fake percentage bars, or fabricated citations:
- **Multi-step task execution:** 6-stage pipeline (`understand_objective` → `create_plan` → `search_and_collect` → `analyse_information` → `decide_and_adapt` → `generate_report`) in [app/agent.py#L17-L24](app/agent.py#L17-L24).
- **Tool interaction:** Real public `search_web` (Google Custom Search when configured, Bing News RSS + OpenAlex fallback, [app/tools.py#L328-L403](app/tools.py#L328-L403)), `search_wikipedia` ([app/tools.py#L406-L476](app/tools.py#L406-L476)), and SSRF-safe `fetch_webpage` ([app/tools.py#L479-L559](app/tools.py#L479-L559)).
- **Decision-making & adaptation:** Evaluates evidence sufficiency ([app/agent.py#L724-L760](app/agent.py#L724-L760)), detects failed tasks/gaps, and appends/executes `[Adapted]` follow-up tasks ([app/agent.py#L512-L617](app/agent.py#L512-L617)).
- **Direct access & persistent local history:** Opens directly on Dashboard and saves reports in `localStorage` ([js/app.js#L64-L97](js/app.js#L64-L97)) for viewing without re-running research.

### Issues Identified
- **Critical:** None.
- **High:** None.
- **Medium:**
  1. **Cross-device cloud persistence & multi-user isolation removed:** Removing Firebase/Auth per user request (`a2f9f38`) means history is browser-local (`localStorage`) rather than synced across devices/sessions per authenticated user.
  2. **Live Vercel deployment not yet verified end-to-end:** `vercel.json` and `server.py:app` are ready and pass local WSGI unit tests, but live Vercel execution with `GEMINI_API_KEY` set in Vercel Environment Variables has not been verified in this audit.
- **Low:**
  1. **Tool selection limited to planning & adaptation phases:** Step 3 executes the planned tool list rather than running an interactive multi-turn Gemini `functionDeclarations` loop during collection.

### Recommended Fixes
- Confirm `GEMINI_API_KEY` and `GEMINI_MODEL=gemini-3.5-flash-lite` are configured in Vercel Project Settings → Environment Variables, redeploy, and run a live research prompt on the deployed Vercel URL to verify end-to-end execution within Vercel's timeout window.

---

## Overall Conclusion
**Overall Score: 85.17 / 100.**  
The core Autonomous Research Assistant engine, multi-provider `web_search` repair, SSRF defenses, zero-dependency Python/WSGI architecture, and 17/17 automated tests are solid and locally verified. The primary score reductions compared to the earlier 93.74/100 score come directly from intentionally removing Firebase Authentication and Cloud Firestore rules (creating unauthenticated public API exposure and browser-only `localStorage` history) and from lacking automated browser/JS tests and live Vercel URL verification in this audit.
