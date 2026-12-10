/**
 * Backend API & SSE streaming client.
 */

export async function fetchPublicConfig() {
  const resp = await fetch("/api/public-config", { cache: "no-store" });
  if (!resp.ok) {
    throw new Error("Failed to load server configuration.");
  }
  return resp.json();
}

async function postJson(path, body, headers = {}) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `Request failed (${resp.status}).`);
  }
  return data;
}

export function analyzeObjective(objective) {
  return postJson("/api/research/analyze", { objective });
}

export function startResearch(objective, clarifications) {
  return postJson("/api/research/start", { objective, clarifications });
}

function tokenHeaders(jobToken) {
  return jobToken ? { "X-ARA-Job-Token": jobToken } : {};
}

export async function fetchResearchJob(jobId, jobToken = "") {
  const resp = await fetch(`/api/research/${encodeURIComponent(jobId)}`, {
    headers: tokenHeaders(jobToken),
    cache: "no-store",
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `Failed to load research job (${resp.status}).`);
  }
  return data.job;
}

export function cancelResearchJob(jobId, jobToken = "") {
  return postJson(`/api/research/${encodeURIComponent(jobId)}/cancel`, {}, tokenHeaders(jobToken));
}

export async function streamResearchEvents(jobId, onEvent, signal, jobToken = "") {
  const resp = await fetch(`/api/research/${encodeURIComponent(jobId)}/stream`, {
    headers: tokenHeaders(jobToken),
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

  const processChunks = (chunks) => {
    for (const chunk of chunks) {
      const lines = chunk.split("\n");
      let eventName = "message";
      const dataLines = [];
      for (const line of lines) {
        if (!line || line.startsWith(":")) {
          continue;
        }
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim());
        }
      }
      if (eventName === "end") {
        return true;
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
    return false;
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      if (buffer.trim()) {
        processChunks([buffer]);
      }
      break;
    }
    buffer += decoder.decode(value, { stream: true }).replaceAll("\r\n", "\n");

    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() || "";

    if (processChunks(chunks)) {
      return;
    }
  }
}
