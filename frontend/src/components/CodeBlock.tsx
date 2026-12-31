import { useMemo } from "react";
import hljs from "highlight.js/lib/core";
import python from "highlight.js/lib/languages/python";
import typescript from "highlight.js/lib/languages/typescript";
import json from "highlight.js/lib/languages/json";
import yaml from "highlight.js/lib/languages/yaml";
import { Icon } from "./Icon";

hljs.registerLanguage("python", python);
hljs.registerLanguage("typescript", typescript);
hljs.registerLanguage("json", json);
hljs.registerLanguage("yaml", yaml);

export function langFor(path: string): string | null {
  const ext = path.split(".").pop()?.toLowerCase() || "";
  if (ext === "py") return "python";
  if (["ts", "tsx", "js", "jsx", "mjs", "cjs"].includes(ext)) return "typescript";
  if (ext === "json") return "json";
  if (ext === "yaml" || ext === "yml") return "yaml";
  return null;
}

function escapeHtml(s: string) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** Highlighted HTML for a short snippet, escaped when the language is unknown. */
export function highlightHtml(code: string, lang: string | null): string {
  try {
    return lang ? hljs.highlight(code, { language: lang, ignoreIllegals: true }).value : escapeHtml(code);
  } catch {
    return escapeHtml(code);
  }
}

/** Split highlighted HTML into lines, re-opening spans that cross a line break. */
function splitLines(html: string): string[] {
  const lines: string[] = [];
  const stack: string[] = [];
  let cur = "";
  const re = /(<span[^>]*>|<\/span>|\n)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(html))) {
    cur += html.slice(last, m.index);
    const t = m[0];
    if (t === "\n") {
      cur += "</span>".repeat(stack.length);
      lines.push(cur);
      cur = stack.join("");
    } else if (t.startsWith("</")) {
      stack.pop();
      cur += t;
    } else {
      stack.push(t);
      cur += t;
    }
    last = m.index + t.length;
  }
  cur += html.slice(last);
  lines.push(cur);
  return lines;
}

export function CodeBlock({
  code,
  file,
  startLine,
  highlight = [],
  strong,
  aside,
}: {
  code: string;
  file: string;
  startLine: number;
  highlight?: number[];
  /** Lines a finding is anchored to, drawn stronger than plain highlights, with a short tag. */
  strong?: Map<number, { tag: string; sev: string }>;
  aside?: React.ReactNode;
}) {
  const lines = useMemo(() => {
    const lang = langFor(file);
    // Drop the indent every line shares, so nested code starts at the left edge.
    const raw = code.split("\n");
    const indents = raw.filter((l) => l.trim()).map((l) => (l.match(/^[ \t]*/) || [""])[0].length);
    const cut = indents.length ? Math.min(...indents) : 0;
    const src = cut > 0 ? raw.map((l) => l.slice(Math.min(cut, (l.match(/^[ \t]*/) || [""])[0].length))).join("\n") : code;
    let html: string;
    try {
      html = lang ? hljs.highlight(src, { language: lang, ignoreIllegals: true }).value : escapeHtml(src);
    } catch {
      html = escapeHtml(src);
    }
    const out = splitLines(html);
    while (out.length > 1 && out[out.length - 1].replace(/<[^>]+>/g, "").trim() === "") out.pop();
    return out;
  }, [code, file]);
  const hl = new Set(highlight);
  return (
    <figure className="code" style={{ margin: undefined }}>
      <figcaption className="code-h">
        <Icon name="file" className="muted" />
        <span className="path">{file}</span>
        <span className="aside">{aside}</span>
      </figcaption>
      <div className="code-body">
        <table>
          <tbody>
            {lines.map((l, i) => {
              const n = startLine + i;
              const mark = strong?.get(n);
              const tag = mark?.tag;
              const on = hl.has(n);
              const prevTag = strong?.get(n - 1)?.tag;
              return (
                <tr
                  key={n}
                  className={mark ? `hl strong s-${mark.sev}` : on ? "hl" : undefined}
                  aria-label={tag != null ? `line ${n}, ${tag} is anchored here` : on ? `line ${n}, highlighted` : undefined}
                >
                  <td className="ln">{n}</td>
                  <td className="src" dangerouslySetInnerHTML={{ __html: l || " " }} />
                  {strong && strong.size > 0 && <td className="tag">{tag && tag !== prevTag ? <span>{tag}</span> : null}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </figure>
  );
}
