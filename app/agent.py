"""Autonomous 6-step research agent with real tool execution, decision-making, and adaptation."""

from __future__ import annotations

import json
import os
import queue
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from app.config import Settings
from app.gemini_client import GeminiClient, GeminiError
from app.tools import fetch_webpage, search_web, search_wikipedia

WORKFLOW_STEPS = [
    ("understand_objective", "Step 1: Understand Objective"),
    ("create_plan", "Step 2: Create Research Plan"),
    ("search_and_collect", "Step 3: Search & Collect Information"),
    ("analyse_information", "Step 4: Analyse Information"),
    ("decide_and_adapt", "Step 5: Make Decisions & Adapt"),
    ("generate_report", "Step 6: Generate Final Report"),
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def analyze_objective_clarity(
    objective: str, gemini: GeminiClient
) -> dict[str, Any]:
    """Check whether a research objective needs genuine clarification before starting."""
    if not gemini.configured:
        raise GeminiError(
            "GEMINI_API_KEY is not configured. Configure server .env before running research.",
            status_code=503,
        )

    system_prompt = (
        "You evaluate user research objectives before an autonomous AI agent begins work. "
        "Ask clarification questions ONLY when the objective is genuinely vague or ambiguous "
        "(for example, missing scope, entity, or comparison target like 'Research AI' or 'Compare both'). "
        "If the objective is already actionable, return needsClarification: false with empty questions. "
        "Respond strictly with JSON."
    )
    prompt = (
        f"Research objective: {objective}\n\n"
        "Return JSON with schema:\n"
        "{\n"
        '  "needsClarification": boolean,\n'
        '  "reason": string,\n'
        '  "questions": [{"id": string, "question": string, "placeholder": string}],\n'
        '  "interpretedQuestion": string\n'
        "}"
    )
    result = gemini.generate_json(prompt=prompt, system_instruction=system_prompt, temperature=0.1)
    questions = result.get("questions") or []
    if not isinstance(questions, list):
        questions = []
    return {
        "needsClarification": bool(result.get("needsClarification", False)) and len(questions) > 0,
        "reason": str(result.get("reason", "")),
        "questions": questions[:3],
        "interpretedQuestion": str(result.get("interpretedQuestion", objective)),
    }


class ResearchJobManager:
    """Manages active and recent autonomous research jobs with SSE event streaming."""

    def __init__(
        self,
        settings: Settings,
        tool_overrides: dict[str, Callable[..., dict[str, Any]]] | None = None,
    ) -> None:
        self.settings = settings
        self.tool_overrides = tool_overrides or {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._queues: dict[str, list[queue.Queue[dict[str, Any] | None]]] = {}
        self._lock = threading.Lock()

    def create_job(
        self,
        *,
        user_id: str,
        objective: str,
        clarifications: dict[str, str] | None = None,
        gemini_client: GeminiClient | None = None,
        background: bool = True,
    ) -> dict[str, Any]:
        """Create and launch a new autonomous research job."""
        job_id = f"res_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        job: dict[str, Any] = {
            "jobId": job_id,
            "userId": user_id,
            "objective": objective,
            "clarifications": clarifications or {},
            "status": "in_progress",
            "currentStep": "understand_objective",
            "steps": [
                {"id": key, "label": label, "status": "pending", "summary": ""}
                for key, label in WORKFLOW_STEPS
            ],
            "understanding": None,
            "plan": [],
            "sources": [],
            "activityLog": [],
            "analysis": None,
            "adaptations": [],
            "report": None,
            "error": None,
            "createdAt": now,
            "updatedAt": now,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._queues[job_id] = []

        client = gemini_client or GeminiClient(self.settings)
        if background:
            worker = threading.Thread(
                target=self._run_job,
                args=(job_id, client),
                daemon=True,
                name=f"ara-job-{job_id}",
            )
            worker.start()
        else:
            self._run_job(job_id, client)
        return self.get_job(job_id, user_id)  # type: ignore[return-value]

    def get_job(self, job_id: str, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["userId"] != user_id:
                return None
            return json.loads(json.dumps(job))

    def subscribe(self, job_id: str, user_id: str) -> queue.Queue[dict[str, Any] | None] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["userId"] != user_id:
                return None
            q: queue.Queue[dict[str, Any] | None] = queue.Queue()
            q.put({"type": "snapshot", "job": json.loads(json.dumps(job))})
            if job["status"] in {"completed", "completed_with_limitations", "failed"}:
                q.put(None)
            else:
                self._queues[job_id].append(q)
            return q

    def unsubscribe(self, job_id: str, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            listeners = self._queues.get(job_id)
            if listeners and q in listeners:
                listeners.remove(q)

    def _emit(self, job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job["updatedAt"] = _utc_now()
            snapshot = json.loads(json.dumps(job))
            event = {"type": event_type, "payload": payload, "job": snapshot}
            for q in list(self._queues.get(job_id, [])):
                q.put(event)

    def _close_streams(self, job_id: str) -> None:
        with self._lock:
            for q in list(self._queues.get(job_id, [])):
                q.put(None)

    def _log_activity(
        self, job_id: str, message: str, level: str = "info", step: str | None = None
    ) -> None:
        entry = {
            "id": uuid.uuid4().hex[:8],
            "timestamp": _utc_now(),
            "level": level,
            "step": step,
            "message": message,
        }
        with self._lock:
            self._jobs[job_id]["activityLog"].append(entry)
        self._emit(job_id, "activity", entry)

    def _set_step_status(
        self, job_id: str, step_id: str, status: str, summary: str = ""
    ) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job["currentStep"] = step_id
            for step in job["steps"]:
                if step["id"] == step_id:
                    step["status"] = status
                    if summary:
                        step["summary"] = summary
                    break
        self._emit(job_id, "step_update", {"stepId": step_id, "status": status, "summary": summary})

    def _execute_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name in self.tool_overrides:
            return self.tool_overrides[tool_name](**args)
        if tool_name == "web_search":
            return search_web(
                query=str(args.get("query", "")),
                settings=self.settings,
                max_results=int(args.get("max_results", 5) or 5),
            )
        if tool_name == "search_wikipedia":
            return search_wikipedia(
                query=str(args.get("query", "")),
                limit=int(args.get("limit", 4) or 4),
            )
        if tool_name == "fetch_webpage":
            return fetch_webpage(url=str(args.get("url", "")))
        return {"ok": False, "tool": tool_name, "error": f"Unknown tool '{tool_name}'."}

    def _add_source(self, job_id: str, source: dict[str, Any]) -> None:
        url = source.get("url", "").strip()
        if not url:
            return
        with self._lock:
            sources = self._jobs[job_id]["sources"]
            for existing in sources:
                if existing["url"] == url:
                    # Enrich existing entry if newly fetched full excerpt
                    if source.get("excerpt") and not existing.get("excerpt"):
                        existing["excerpt"] = source["excerpt"]
                    if source.get("title") and existing.get("title") == url:
                        existing["title"] = source["title"]
                    return
            sources.append(source)
        self._emit(job_id, "source_added", source)

    def _execute_plan_tasks(
        self, job_id: str, tasks: list[dict[str, Any]], gemini: GeminiClient
    ) -> None:
        """Execute research tasks using real tools and record real outcomes."""
        for task in tasks:
            if task["status"] in {"completed", "failed"}:
                continue

            with self._lock:
                task["status"] = "in_progress"
            self._emit(job_id, "plan_update", {"task": task})

            tool_name = task.get("tool", "web_search")
            target = task.get("queryOrUrl", "").strip()
            self._log_activity(
                job_id,
                f"Executing task '{task['title']}' using {tool_name} ({target}).",
                level="info",
                step=self._jobs[job_id]["currentStep"],
            )

            if tool_name == "fetch_webpage":
                result = self._execute_tool("fetch_webpage", {"url": target})
            elif tool_name == "search_wikipedia":
                result = self._execute_tool("search_wikipedia", {"query": target, "limit": 3})
            else:
                result = self._execute_tool("web_search", {"query": target, "max_results": 5})

            if not result.get("ok"):
                err = result.get("error") or "Tool returned no usable data."
                with self._lock:
                    task["status"] = "failed"
                    task["error"] = err
                self._log_activity(
                    job_id,
                    f"Task '{task['title']}' failed: {err}",
                    level="warning",
                    step=self._jobs[job_id]["currentStep"],
                )
                self._emit(job_id, "plan_update", {"task": task})
                continue

            collected_count = 0
            if tool_name == "fetch_webpage":
                self._add_source(
                    job_id,
                    {
                        "title": result.get("title") or target,
                        "url": result.get("url") or target,
                        "snippet": (result.get("excerpt") or "")[:360],
                        "excerpt": result.get("excerpt") or "",
                        "tool": "fetch_webpage",
                        "verified": True,
                    },
                )
                collected_count = 1
            else:
                hits = result.get("results") or []
                for hit in hits:
                    self._add_source(
                        job_id,
                        {
                            "title": hit.get("title") or hit.get("url", ""),
                            "url": hit.get("url", ""),
                            "snippet": hit.get("snippet", ""),
                            "excerpt": hit.get("snippet", ""),
                            "tool": tool_name,
                            "verified": True,
                        },
                    )
                    collected_count += 1

                # For web_search, fetch top pages to get deeper evidence (capped on Vercel serverless)
                if tool_name == "web_search" and hits:
                    is_vercel = os.getenv("VERCEL") == "1"
                    max_deep_fetches = 1 if is_vercel else 2
                    fetched_ok = 0
                    for candidate in hits[:3]:
                        if fetched_ok >= max_deep_fetches:
                            break
                        cand_url = candidate.get("url", "")
                        if not cand_url:
                            continue
                        self._log_activity(
                            job_id,
                            f"Reading full page content from {cand_url}...",
                            level="info",
                            step=self._jobs[job_id]["currentStep"],
                        )
                        page_res = self._execute_tool("fetch_webpage", {"url": cand_url})
                        if page_res.get("ok"):
                            self._add_source(
                                job_id,
                                {
                                    "title": page_res.get("title") or candidate.get("title") or cand_url,
                                    "url": page_res.get("url") or cand_url,
                                    "snippet": candidate.get("snippet") or (page_res.get("excerpt") or "")[:300],
                                    "excerpt": page_res.get("excerpt") or "",
                                    "tool": "fetch_webpage",
                                    "verified": True,
                                },
                            )
                            fetched_ok += 1
                        else:
                            self._log_activity(
                                job_id,
                                f"Source unavailable at {cand_url}: {page_res.get('error')}",
                                level="warning",
                                step=self._jobs[job_id]["currentStep"],
                            )

            with self._lock:
                task["status"] = "completed"
                task["resultSummary"] = f"Collected {collected_count} source record(s)."
            self._log_activity(
                job_id,
                f"Completed '{task['title']}' ({collected_count} source(s) collected).",
                level="success",
                step=self._jobs[job_id]["currentStep"],
            )
            self._emit(job_id, "plan_update", {"task": task})

    def _run_job(self, job_id: str, gemini: GeminiClient) -> None:
        try:
            job = self._jobs[job_id]
            objective = job["objective"]
            clarifications = job["clarifications"]
            clarification_text = (
                "\nUser clarifications:\n" + json.dumps(clarifications, indent=2)
                if clarifications
                else ""
            )

            # STEP 1: UNDERSTAND OBJECTIVE
            self._set_step_status(job_id, "understand_objective", "in_progress")
            self._log_activity(job_id, "Understanding research objective and key questions.", step="understand_objective")

            understanding = gemini.generate_json(
                system_instruction=(
                    "You are an autonomous research planner. Interpret the research objective and "
                    "identify the core research question, sub-questions, and required evidence domains. "
                    "Respond strictly in JSON."
                ),
                prompt=(
                    f"Objective: {objective}{clarification_text}\n\n"
                    "Return JSON:\n"
                    "{\n"
                    '  "mainQuestion": string,\n'
                    '  "subQuestions": [string],\n'
                    '  "requiredInformation": [string],\n'
                    '  "scopeSummary": string\n'
                    "}"
                ),
            )
            with self._lock:
                self._jobs[job_id]["understanding"] = understanding
            self._set_step_status(
                job_id,
                "understand_objective",
                "completed",
                summary=str(understanding.get("mainQuestion", objective))[:180],
            )

            # STEP 2: CREATE RESEARCH PLAN
            self._set_step_status(job_id, "create_plan", "in_progress")
            self._log_activity(job_id, "Creating multi-step research plan and selecting tools.", step="create_plan")

            plan_data = gemini.generate_json(
                system_instruction=(
                    "Decompose the research objective into 3 to 5 focused, ordered research tasks. "
                    "Available tools: 'web_search' (search query), 'search_wikipedia' (topic lookup), "
                    "and 'fetch_webpage' (only if a specific authoritative URL is strictly known). "
                    "Prefer 'web_search' and 'search_wikipedia'. Respond strictly in JSON."
                ),
                prompt=(
                    f"Main question: {understanding.get('mainQuestion', objective)}\n"
                    f"Sub-questions: {json.dumps(understanding.get('subQuestions', []))}\n"
                    f"Required info: {json.dumps(understanding.get('requiredInformation', []))}\n\n"
                    "Return JSON:\n"
                    "{\n"
                    '  "tasks": [\n'
                    "    {\n"
                    '      "title": string,\n'
                    '      "tool": "web_search" | "search_wikipedia" | "fetch_webpage",\n'
                    '      "queryOrUrl": string,\n'
                    '      "rationale": string\n'
                    "    }\n"
                    "  ]\n"
                    "}"
                ),
            )
            max_initial_tasks = 3 if os.getenv("VERCEL") == "1" else 5
            raw_tasks = (plan_data.get("tasks") or [])[:max_initial_tasks]
            if not raw_tasks:
                raw_tasks = [
                    {
                        "title": "Primary web search",
                        "tool": "web_search",
                        "queryOrUrl": objective,
                        "rationale": "Gather broad authoritative sources.",
                    },
                    {
                        "title": "Background encyclopedia lookup",
                        "tool": "search_wikipedia",
                        "queryOrUrl": objective[:120],
                        "rationale": "Establish foundational context.",
                    },
                ]

            plan_tasks: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_tasks, start=1):
                tool_choice = item.get("tool", "web_search")
                if tool_choice not in {"web_search", "search_wikipedia", "fetch_webpage"}:
                    tool_choice = "web_search"
                plan_tasks.append(
                    {
                        "id": f"task_{idx}",
                        "title": str(item.get("title", f"Research task {idx}"))[:140],
                        "tool": tool_choice,
                        "queryOrUrl": str(item.get("queryOrUrl", objective))[:300],
                        "rationale": str(item.get("rationale", ""))[:240],
                        "status": "pending",
                        "adapted": False,
                        "error": None,
                        "resultSummary": "",
                    }
                )

            with self._lock:
                self._jobs[job_id]["plan"] = plan_tasks
            self._emit(job_id, "plan_update", {"plan": plan_tasks})
            self._set_step_status(
                job_id,
                "create_plan",
                "completed",
                summary=f"Created {len(plan_tasks)} ordered research tasks.",
            )

            # STEP 3: SEARCH AND COLLECT INFORMATION
            self._set_step_status(job_id, "search_and_collect", "in_progress")
            self._log_activity(job_id, "Executing planned tool calls to collect live sources.", step="search_and_collect")
            self._execute_plan_tasks(job_id, self._jobs[job_id]["plan"], gemini)
            collected_count = len(self._jobs[job_id]["sources"])
            self._set_step_status(
                job_id,
                "search_and_collect",
                "completed" if collected_count > 0 else "failed",
                summary=f"Collected {collected_count} verified source(s).",
            )

            # STEP 4: ANALYSE INFORMATION
            self._set_step_status(job_id, "analyse_information", "in_progress")
            self._log_activity(job_id, "Analysing collected evidence and checking for gaps.", step="analyse_information")

            analysis = self._analyse_evidence(job_id, gemini)
            with self._lock:
                self._jobs[job_id]["analysis"] = analysis
            self._set_step_status(
                job_id,
                "analyse_information",
                "completed",
                summary="Sufficient evidence collected."
                if analysis.get("sufficient")
                else f"Identified {len(analysis.get('gaps') or [])} information gap(s).",
            )

            # STEP 5: MAKE DECISIONS AND ADAPT
            self._set_step_status(job_id, "decide_and_adapt", "in_progress")
            self._log_activity(
                job_id,
                "Evaluating results to decide whether plan adaptation or follow-up searches are needed.",
                step="decide_and_adapt",
            )

            max_adaptations = 1 if os.getenv("VERCEL") == "1" else 2
            adaptation_round = 0
            handled_failed_ids: set[str] = set()
            while adaptation_round < max_adaptations:
                current_plan = self._jobs[job_id]["plan"]
                unhandled_failures = [
                    t
                    for t in current_plan
                    if t["status"] == "failed" and t["id"] not in handled_failed_ids
                ]
                current_analysis = self._jobs[job_id]["analysis"] or {}
                needs_adaptation = (
                    (not current_analysis.get("sufficient", True))
                    or len(unhandled_failures) > 0
                    or len(self._jobs[job_id]["sources"]) < 2
                )

                if not needs_adaptation:
                    self._log_activity(
                        job_id,
                        "Decision: Collected evidence covers key research questions. Proceeding to report synthesis.",
                        level="success",
                        step="decide_and_adapt",
                    )
                    break

                adaptation_round += 1
                for failed_task in unhandled_failures:
                    handled_failed_ids.add(failed_task["id"])

                decision = gemini.generate_json(
                    system_instruction=(
                        "You are an autonomous research agent deciding the next action based on real tool outcomes. "
                        "If information is insufficient or tasks failed, propose 1 to 2 targeted follow-up queries "
                        "using 'web_search' or 'search_wikipedia' to close gaps. Do not repeat failed queries identically. "
                        "Respond strictly in JSON."
                    ),
                    prompt=(
                        f"Objective: {objective}\n"
                        f"Failed tasks: {json.dumps([{'title': t['title'], 'tool': t['tool'], 'query': t['queryOrUrl'], 'error': t.get('error')} for t in unhandled_failures])}\n"
                        f"Identified gaps: {json.dumps(current_analysis.get('gaps', []))}\n"
                        f"Sources collected so far: {len(self._jobs[job_id]['sources'])}\n\n"
                        "Return JSON:\n"
                        "{\n"
                        '  "decision": "adapt_and_search" | "proceed_with_limitations",\n'
                        '  "reasoning": string,\n'
                        '  "followUpTasks": [\n'
                        '    {"title": string, "tool": "web_search" | "search_wikipedia", "queryOrUrl": string, "rationale": string}\n'
                        "  ]\n"
                        "}"
                    ),
                )

                decision_type = decision.get("decision", "proceed_with_limitations")
                reasoning = str(decision.get("reasoning", "Evaluating coverage gaps."))
                follow_ups = (decision.get("followUpTasks") or [])[:2]

                with self._lock:
                    self._jobs[job_id]["adaptations"].append(
                        {
                            "round": adaptation_round,
                            "decision": decision_type,
                            "reasoning": reasoning,
                            "addedTasks": len(follow_ups) if decision_type == "adapt_and_search" else 0,
                        }
                    )

                self._log_activity(
                    job_id,
                    f"Autonomous decision (round {adaptation_round}): {decision_type} — {reasoning}",
                    level="info",
                    step="decide_and_adapt",
                )

                if decision_type != "adapt_and_search" or not follow_ups:
                    break

                new_tasks: list[dict[str, Any]] = []
                start_idx = len(self._jobs[job_id]["plan"]) + 1
                for offset, item in enumerate(follow_ups):
                    tool_choice = item.get("tool", "web_search")
                    if tool_choice not in {"web_search", "search_wikipedia"}:
                        tool_choice = "web_search"
                    new_tasks.append(
                        {
                            "id": f"task_{start_idx + offset}",
                            "title": f"[Adapted] {str(item.get('title', 'Follow-up research'))[:125]}",
                            "tool": tool_choice,
                            "queryOrUrl": str(item.get("queryOrUrl", objective))[:300],
                            "rationale": str(item.get("rationale", reasoning))[:240],
                            "status": "pending",
                            "adapted": True,
                            "error": None,
                            "resultSummary": "",
                        }
                    )

                with self._lock:
                    self._jobs[job_id]["plan"].extend(new_tasks)
                self._emit(job_id, "plan_update", {"plan": self._jobs[job_id]["plan"]})
                self._execute_plan_tasks(job_id, new_tasks, gemini)

                re_analysis = self._analyse_evidence(job_id, gemini)
                with self._lock:
                    self._jobs[job_id]["analysis"] = re_analysis

            self._set_step_status(
                job_id,
                "decide_and_adapt",
                "completed",
                summary=f"Completed with {len(self._jobs[job_id]['adaptations'])} adaptation evaluation(s).",
            )

            # STEP 6: GENERATE FINAL REPORT
            self._set_step_status(job_id, "generate_report", "in_progress")
            self._log_activity(job_id, "Synthesizing final structured report from verified sources.", step="generate_report")

            sources = self._jobs[job_id]["sources"]
            completed_tasks = [t for t in self._jobs[job_id]["plan"] if t["status"] == "completed"]
            incomplete_tasks = [t for t in self._jobs[job_id]["plan"] if t["status"] != "completed"]

            if not sources:
                final_status = "failed"
                report = {
                    "summary": "Unable to collect verifiable external sources for this research objective.",
                    "keyFindings": [],
                    "detailedReport": (
                        "### Execution Outcome\n\n"
                        "All external research tasks failed or returned no verifiable public sources. "
                        "No findings were fabricated."
                    ),
                    "limitations": [
                        "No live sources could be retrieved during this run.",
                        *[f"Task '{t['title']}' failed: {t.get('error')}" for t in incomplete_tasks],
                    ],
                    "sources": [],
                    "completedTasks": completed_tasks,
                    "incompleteTasks": incomplete_tasks,
                }
                self._set_step_status(job_id, "generate_report", "failed", summary="Insufficient verified sources.")
            else:
                evidence_bundle = [
                    {
                        "index": i + 1,
                        "title": s["title"],
                        "url": s["url"],
                        "content": (s.get("excerpt") or s.get("snippet") or "")[:2200],
                    }
                    for i, s in enumerate(sources[:12])
                ]
                report_json = gemini.generate_json(
                    system_instruction=(
                        "You are an expert research analyst writing a final structured report. "
                        "CRITICAL RULE: Base all factual claims ONLY on the provided verified sources. "
                        "Do NOT invent citations, statistics, or URLs. Explicitly mention any failed tasks "
                        "or gaps in the limitations list. Respond strictly in JSON."
                    ),
                    prompt=(
                        f"Research objective: {objective}\n"
                        f"Analysis summary: {json.dumps(self._jobs[job_id]['analysis'])}\n"
                        f"Incomplete tasks: {json.dumps([{'title': t['title'], 'error': t.get('error')} for t in incomplete_tasks])}\n"
                        f"Verified sources:\n{json.dumps(evidence_bundle, indent=2)}\n\n"
                        "Return JSON:\n"
                        "{\n"
                        '  "summary": string,\n'
                        '  "keyFindings": [string],\n'
                        '  "detailedReport": string (well-structured Markdown with headings and inline source titles),\n'
                        '  "limitations": [string]\n'
                        "}"
                    ),
                    temperature=0.2,
                )
                final_status = "completed_with_limitations" if incomplete_tasks else "completed"
                report = {
                    "summary": str(report_json.get("summary", "")),
                    "keyFindings": [str(x) for x in (report_json.get("keyFindings") or [])],
                    "detailedReport": str(report_json.get("detailedReport", "")),
                    "limitations": [str(x) for x in (report_json.get("limitations") or [])],
                    "sources": [{"title": s["title"], "url": s["url"], "tool": s.get("tool", "")} for s in sources],
                    "completedTasks": completed_tasks,
                    "incompleteTasks": incomplete_tasks,
                }
                self._set_step_status(job_id, "generate_report", "completed", summary="Final report ready.")

            with self._lock:
                self._jobs[job_id]["report"] = report
                self._jobs[job_id]["status"] = final_status
                self._jobs[job_id]["updatedAt"] = _utc_now()

            self._log_activity(
                job_id,
                f"Research session finished with status '{final_status}'.",
                level="success" if final_status == "completed" else "warning",
                step="generate_report",
            )
            self._emit(job_id, "job_completed", {"status": final_status, "report": report})
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "failed"
                job["error"] = str(exc)
                job["updatedAt"] = _utc_now()
                cur = job.get("currentStep")
                for step in job["steps"]:
                    if step["id"] == cur and step["status"] == "in_progress":
                        step["status"] = "failed"
                        step["summary"] = str(exc)[:180]
            self._log_activity(job_id, f"Research execution failed: {exc}", level="error")
            self._emit(job_id, "job_failed", {"error": str(exc)})
        finally:
            self._close_streams(job_id)

    def _analyse_evidence(self, job_id: str, gemini: GeminiClient) -> dict[str, Any]:
        job = self._jobs[job_id]
        sources = job["sources"]
        if not sources:
            return {
                "sufficient": False,
                "keyObservations": [],
                "gaps": ["No sources have been collected yet."],
            }

        digest = [
            {
                "title": s["title"],
                "url": s["url"],
                "excerpt": (s.get("excerpt") or s.get("snippet") or "")[:1200],
            }
            for s in sources[:10]
        ]
        return gemini.generate_json(
            system_instruction=(
                "Compare the collected evidence against the research objective and sub-questions. "
                "Identify solid findings, contradictions, and any missing information. "
                "Set sufficient=true only if key sub-questions are meaningfully addressed. Respond strictly in JSON."
            ),
            prompt=(
                f"Objective: {job['objective']}\n"
                f"Understanding: {json.dumps(job.get('understanding'))}\n"
                f"Collected sources:\n{json.dumps(digest, indent=2)}\n\n"
                "Return JSON:\n"
                "{\n"
                '  "sufficient": boolean,\n'
                '  "keyObservations": [string],\n'
                '  "gaps": [string]\n'
                "}"
            ),
            temperature=0.1,
        )
