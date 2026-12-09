/**
 * Backend API client with Bearer authentication and SSE streaming support.
 */

export async function fetchPublicConfig() {
  const resp = await fetch("/api/public-config", { cache: "no-store" });
  if (!resp.ok) {
    throw new Error("Failed to load server configuration.");
  }
  return resp.json();
}

async function postJson(path, body, idToken) {
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${idToken}`,
    },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `Request failed (${resp.status}).`);
  }
  return data;
}

export function analyzeObjective(objective, idToken) {
  return postJson("/api/research/analyze", { objective }, idToken);
}

export function startResearch(objective, clarifications, idToken) {
  return postJson("/api/research/start", { objective, clarifications }, idToken);
}

export async function fetchResearchJob(jobId, idToken) {
  const resp = await fetch(`/api/research/${encodeURIComponent(jobId)}`, {
    headers: { Authorization: `Bearer ${idToken}` },
    cache: "no-store",
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `Failed to load research job (${resp.status}).`);
  }
  return data.job;
}

export async function streamResearchEvents(jobId, idToken, onEvent, signal) {
  const resp = await fetch(`/api/research/${encodeURIComponent(jobId)}/stream`, {
    headers: { Authorization: `Bearer ${idToken}` },
    cache: "no-store",
    signal,
  });

  if (!resp.ok || !resp.body) {
    const errData = await resp.json().catch(() => ({}));
    throw new Error(errData.error || `Unable to open live progress stream (${resp.status}).`);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() || "";

    for (const chunk of chunks) {
      const lines = chunk.split("\n");
      let eventName = "message";
      const dataLines = [];
      for (const line of lines) {
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim());
        }
      }
      if (eventName === "end") {
        return;
      }
      if (dataLines.length > 0) {
        try {
          const parsed = JSON.parse(dataLines.join("\n"));
          onEvent(parsed);
        } catch {
          // Ignore malformed keepalive chunks
        }
      }
    }
  }
}
