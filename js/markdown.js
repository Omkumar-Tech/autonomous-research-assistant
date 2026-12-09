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

function formatInline(escapedText) {
  let out = escapedText.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
    return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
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

    const escaped = escapeHtml(trimmed);
    if (escaped.startsWith("### ")) {
      closeList();
      htmlParts.push(`<h3>${formatInline(escaped.slice(4))}</h3>`);
    } else if (escaped.startsWith("## ")) {
      closeList();
      htmlParts.push(`<h2>${formatInline(escaped.slice(3))}</h2>`);
    } else if (escaped.startsWith("# ")) {
      closeList();
      htmlParts.push(`<h1>${formatInline(escaped.slice(2))}</h1>`);
    } else if (escaped.startsWith("- ") || escaped.startsWith("* ")) {
      if (!inList) {
        htmlParts.push("<ul>");
        inList = true;
      }
      htmlParts.push(`<li>${formatInline(escaped.slice(2))}</li>`);
    } else {
      closeList();
      htmlParts.push(`<p>${formatInline(escaped)}</p>`);
    }
  }

  closeList();
  return htmlParts.join("\n");
}
