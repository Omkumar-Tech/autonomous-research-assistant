# Autonomous Research Assistant (ARA)

**PromptWars x Rungta University — Challenge 1: Autonomous Systems**  
*"Build an AI Agent That Gets Things Done."*

Autonomous Research Assistant (ARA) is a full-stack web application featuring a real multi-step AI research agent powered by Google Gemini, live external web/Wikipedia/webpage tools, autonomous decision-making and adaptation, Firebase Authentication, and per-user persistent history in Cloud Firestore.

---

## Key Features

- **Real Authentication & Protected Workspace:** Firebase Email/Password authentication (Login, Sign Up, session persistence, logout, and optional Google Sign-In) protecting Dashboard, Research Execution, History, and Account views.
- **6-Step Autonomous Research Agent:**
  1. **Understand Objective** (with pre-execution clarification check when genuinely ambiguous)
  2. **Create Research Plan** (ordered tasks with tool selection)
  3. **Search & Collect Information** (real HTTP web search, Wikipedia API, and SSRF-safe webpage extraction)
  4. **Analyse Information** (evidence synthesis and gap detection)
  5. **Make Decisions & Adapt** (retries or modifies the research plan when sources fail or evidence is incomplete)
  6. **Generate Final Report** (structured report strictly grounded in verified sources, with limitations clearly noted)
- **Live Activity Timeline:** Server-Sent Events (SSE) stream real step updates, tool calls, failures, and adaptations without fake progress bars.
- **Persistent User History:** Private per-user research sessions saved in Cloud Firestore and protected by `firestore.rules`.
- **Security First:** `GEMINI_API_KEY` stays strictly server-side, Firebase ID tokens are verified on every API call, and outbound URL fetching enforces strict SSRF protections.

---

## Project Structure

```text
├── app/
│   ├── agent.py          # 6-step autonomous orchestrator + adaptation loop
│   ├── config.py         # Environment config & secret-safe public config
│   ├── gemini_client.py  # Google Gemini REST API client
│   ├── http_utils.py     # Standard-library HTTP client helper
│   ├── security.py       # Input validation, SSRF protection, Firebase token check
│   └── tools.py          # Real web search, Wikipedia, and webpage fetch tools
├── css/styles.css        # Responsive modern SaaS dashboard styling
├── js/
│   ├── api.js            # Authenticated API & SSE client
│   ├── app.js            # UI state & screen controllers
│   ├── firebase.js       # Firebase Auth & Firestore integration
│   └── markdown.js       # XSS-safe Markdown renderer
├── tests/                # Unit & integration tests
├── .env.example          # Placeholder environment variables
├── Dockerfile            # Google Cloud Run container definition
├── firestore.rules       # Strict user-scoped Firestore security rules
├── index.html            # Semantic multi-screen web application
├── requirements.txt      # Zero external Python dependencies required
└── server.py             # ThreadingHTTPServer API & static server
```

---

## Run Locally

1. **Prerequisites:** Python 3.11+ (tested on Python 3.13.15). No third-party Python packages are required.
2. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your real credentials:
   - `GEMINI_API_KEY` (from Google AI Studio)
   - `FIREBASE_WEB_API_KEY`, `FIREBASE_AUTH_DOMAIN`, `FIREBASE_PROJECT_ID`, `FIREBASE_APP_ID`, etc. (from Firebase Console -> Project Settings -> Web App)
   - Optional: `GOOGLE_SEARCH_API_KEY` & `GOOGLE_SEARCH_ENGINE_ID`
3. **Deploy Firestore Security Rules:**
   Publish `firestore.rules` to your Firebase project in the Firebase Console (Firestore -> Rules) or with `firebase deploy --only firestore:rules`.
4. **Start the server:**
   ```bash
   python server.py
   ```
   Open `http://localhost:8080`.

---

## Run Tests

```bash
python -m unittest discover -s tests -v
```

---

## Deploy to Google Cloud Run

```bash
gcloud run deploy autonomous-research-assistant \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --set-env-vars "APP_ENV=production,GEMINI_MODEL=gemini-3.5-flash-lite,FIREBASE_AUTH_DOMAIN=...,FIREBASE_PROJECT_ID=...,FIREBASE_APP_ID=...,FIREBASE_WEB_API_KEY=..." \
  --set-secrets "GEMINI_API_KEY=GEMINI_API_KEY:latest"
```
