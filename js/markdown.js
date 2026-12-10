/**
 * Safe HTML escaping and minimal XSS-proof Markdown renderer.
 */

export function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function sanitizeExternalUrl(url) {
  const raw = String(url ?? "").trim();
  if (!raw) return "";
  try {
    const parsed = new URL(raw);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.href;
    }
  } catch {
    return "";
  }
  return "";
}

function formatInline(rawText) {
  const linkTokens = [];
  const tokenized = String(rawText).replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    (fullMatch, label, url) => {
      const safeHref = sanitizeExternalUrl(url);
      if (!safeHref) return fullMatch;
      const token = `__ARALINK_${linkTokens.length}__`;
      linkTokens.push({ label: escapeHtml(label), url: escapeHtml(safeHref) });
      return token;
    }
  );

  let out = escapeHtml(tokenized);
  out = out.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  for (let i = 0; i < linkTokens.length; i += 1) {
    const { label, url } = linkTokens[i];
    out = out.replace(
      `__ARALINK_${i}__`,
      () => `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`
    );
  }
  return out;
}

export function renderSafeMarkdown(markdownText) {
  const lines = String(markdownText || "").split(/\r?\n/);
  const htmlParts = [];
  let inList = false;

  const closeList = () => {
    if (inList) {
      htmlParts.push("</ul>");
      inList = false;
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      closeList();
      continue;
    }

    if (trimmed.startsWith("### ")) {
      closeList();
      htmlParts.push(`<h3>${formatInline(trimmed.slice(4))}</h3>`);
    } else if (trimmed.startsWith("## ")) {
      closeList();
      htmlParts.push(`<h2>${formatInline(trimmed.slice(3))}</h2>`);
    } else if (trimmed.startsWith("# ")) {
      closeList();
      htmlParts.push(`<h1>${formatInline(trimmed.slice(2))}</h1>`);
    } else if (trimmed.startsWith("- ") || trimmed.startsWith("* ")) {
      if (!inList) {
        htmlParts.push("<ul>");
        inList = true;
      }
      htmlParts.push(`<li>${formatInline(trimmed.slice(2))}</li>`);
    } else {
      closeList();
      htmlParts.push(`<p>${formatInline(trimmed)}</p>`);
    }
  }

  closeList();
  return htmlParts.join("\n");
}
