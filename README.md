# Autonomous Research Assistant (ARA)

**PromptWars x Rungta University — Challenge 1: Autonomous Systems**  
*"Build an AI Agent That Gets Things Done."*

Autonomous Research Assistant (ARA) is a full-stack web application featuring a multi-step AI research agent powered by Google Gemini, live external web/academic/Wikipedia tools, autonomous decision-making and adaptation, and browser-persisted research history—ready to run locally or deploy directly to **Vercel** or **Google Cloud Run**.

---

## Key Features

- **Direct Dashboard Access:** Opens directly into the research workspace with zero login friction.
- **6-Step Autonomous Research Agent:**
  1. **Understand Objective** (with pre-execution clarification check when genuinely ambiguous)
  2. **Create Research Plan** (ordered tasks with tool selection)
  3. **Search & Collect Information** (Bing News RSS, OpenAlex scholarly works, Wikipedia API, and SSRF-safe webpage extraction)
  4. **Analyse Information** (evidence synthesis and gap detection)
  5. **Make Decisions & Adapt** (retries or modifies the research plan when sources fail or evidence is incomplete)
  6. **Generate Final Report** (structured report strictly grounded in verified sources, with limitations clearly noted)
- **Live Activity & Serverless Support:** Streams live step updates via SSE locally and executes seamlessly via WSGI (`app`) on Vercel Serverless Functions.
- **Security First:** `GEMINI_API_KEY` stays strictly server-side, inputs are validated, and outbound URL fetching enforces strict SSRF protections.

---

## Run Locally

1. **Prerequisites:** Python 3.11+ (zero external Python dependencies required).
2. **Configure environment variables:**
   Copy `.env.example` to `.env` and set `GEMINI_API_KEY`.
3. **Start the server:**
   ```bash
   python -u server.py
   ```
   Open `http://localhost:8080`. Stop anytime with `python server.py --stop`.

---

## Deploy on Vercel

1. Import the GitHub repository on Vercel (Python framework preset).
2. Add environment variables in **Vercel Project Settings → Environment Variables**:
   - `GEMINI_API_KEY`
   - `GEMINI_MODEL=gemini-3.5-flash-lite`
3. Deploy — `server.py` exposes the top-level WSGI `app` entrypoint with `vercel.json` configured.

---

## Run Tests

```bash
python -m unittest discover -s tests -v
```
