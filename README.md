# Autonomous Research Assistant (ARA)

**PromptWars 2026 — Challenge 1: Autonomous Systems**
*"Build an AI Agent That Gets Things Done."*

Autonomous Research Assistant (ARA) is a full-stack web application featuring a 6-step autonomous AI research agent powered by Google Gemini, live external search/academic/Wikipedia/webpage tools, failure-driven adaptation, and browser-persisted research history.

---

## Core Features & Architecture

- **Backend (`server.py`, `app/`):** Zero-dependency Python 3.11+ standard-library server exposing both a threaded local/container HTTP+SSE server and a PEP 3333 WSGI `app` entrypoint.
- **6-Step Autonomous Workflow (`app/agent.py`):**
  1. **Understand Objective** (runs a pre-execution clarity check when genuinely vague)
  2. **Create Research Plan** (selects `web_search`, `search_wikipedia`, and `fetch_webpage` tasks)
  3. **Search & Collect Information** (executes tasks concurrently via Bing News RSS, OpenAlex, Wikipedia API, optional Google Custom Search, and IP-pinned webpage extraction)
  4. **Analyse Information** (synthesizes evidence and identifies information gaps)
  5. **Make Decisions & Adapt** (proposes and executes targeted follow-up tasks when evidence is insufficient or sources fail)
  6. **Generate Final Report** (outputs a structured report strictly grounded in collected URLs, noting limitations/incomplete tasks)
- **Frontend (`index.html`, `css/`, `js/`):** Responsive accessible SPA using `sessionStorage` job tokens and `localStorage` research history.
- **Security Controls (`app/security.py`, `app/http_utils.py`):** Server-side `GEMINI_API_KEY`, signed `HttpOnly` session cookies + per-job bearer tokens, strict SSRF filtering (blocking non-global/private/CGNAT/loopback/reserved IPs with DNS IP pinning), untrusted-proxy header protection, CSRF/Origin checks, dual-tier rate limiting, and bounded job/SSE concurrency.

---

## Local Setup

1. **Prerequisites:** Python 3.11+ (zero external Python dependencies; see `requirements.txt`).
2. **Configure environment variables:**
   Copy `.env.example` to `.env` and set `GEMINI_API_KEY`.
   - `GEMINI_API_KEY` *(required)*: Google Gemini API key (kept strictly server-side).
   - `GEMINI_MODEL` *(default: `gemini-3.5-flash-lite`)*: Gemini model identifier.
   - `ARA_SESSION_SECRET`: Required (`>= 32` random chars) when `APP_ENV=production` or `VERCEL=1`; optional in local development (ephemeral per-process secret used if omitted).
   - `RATE_LIMIT_PER_MINUTE` *(default: `20`)*: Per-session request limit (shared-IP ceiling scales automatically for multi-user NAT).
   - `TRUST_PROXY_HEADERS` *(default: `false`)*: Set `true` only behind a trusted reverse proxy (`X-Forwarded-For` / `X-Forwarded-Host`); auto-enabled when `VERCEL=1`.
   - `GOOGLE_SEARCH_API_KEY`, `GOOGLE_SEARCH_ENGINE_ID` *(optional)*: Enables Google Custom Search before built-in public feeds.
3. **Start the server:**
   ```bash
   python -u server.py
   ```
   Open `http://localhost:8080`. Stop anytime with `python server.py --stop`.

---

## Deployment Modes & Limitations

### Recommended: Persistent Container / Cloud Run (`Dockerfile`)
Running `server.py` continuously (locally or via `Dockerfile` on Google Cloud Run / a VM) supports all features: asynchronous background jobs, real-time SSE streaming (`/api/research/<jobId>/stream`), mid-run cancellation, and live job reconnection on page refresh. Ensure `APP_ENV=production`, `GEMINI_API_KEY`, and a 32+ character `ARA_SESSION_SECRET` are set (and `TRUST_PROXY_HEADERS=true` if behind a load balancer).

### Vercel Serverless (`vercel.json`)
`server.py` exports a WSGI `app` configured with `maxDuration: 60` in `vercel.json`. Set `GEMINI_API_KEY`, `GEMINI_MODEL`, and a 32+ character `ARA_SESSION_SECRET` in **Vercel Project Settings → Environment Variables**.
- **Serverless Limitations:** Because Vercel Functions are stateless and short-lived with in-memory job state, Vercel runs `/api/research/start` **synchronously** inside a single request. Live SSE streaming (`/stream`), cross-instance `GET /api/research/<jobId>` polling, and mid-run cancellation are unavailable on Vercel without adding an external store/queue, and research runs exceeding Vercel's 60-second limit will time out. History is stored per browser in `localStorage`.

---

## Run Tests

```bash
python -m compileall -q app server.py tests
python -m unittest discover -s tests -v
```
