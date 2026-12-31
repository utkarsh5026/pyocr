/* Renders Markdown transcriptions, so a person can check headings, lists and tables the way a reader sees them.

   Written here because the frontend has no dependencies. It covers what models return (headings, paragraphs,
   nested lists, task lists, GFM tables, quotes, code, links, emphasis) and follows CommonMark/GFM, except that:
   - the text comes from a document, so it is untrusted: everything is escaped, only http(s)/mailto links are
     clickable, and images are named instead of loaded (loading one would tell its server who is reading);
   - no text may disappear, because the point is to check it: unknown HTML shows as written, and table rows
     with too many cells keep them;
   - indented text is a paragraph, not code: printed pages are full of indents. */
"use strict";

const MD_MAX_DEPTH = 12;       // nested quotes and lists; deeper ones show as plain text
const MD_MAX_INLINE = 20000;   // one longer paragraph skips inline formatting, whose matching is quadratic at worst

const MD_LIST = /^( {0,3})([-+*]|\d{1,9}[.)])( +|$)(.*)$/;
const MD_HEADING = /^ {0,3}(#{1,6})(?: +(.*))?$/;
const MD_RULE = /^ {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$/;
const MD_FENCE = /^ {0,3}(`{3,}|~{3,}) *([^`]*)$/;
const MD_QUOTE = /^ {0,3}>/;

/** Safe HTML for the inline Markdown in `text`. */
function mdInline(text) {
  if (text.length > MD_MAX_INLINE) return esc(text);
  // Finished HTML is swapped for \u0001<index>\u0002 so that later rules can't touch it. `written` has what it
  // stands for: a URL or image name that contains a placeholder must get that text, never HTML inside an attribute.
  const kept = [], written = [];
  const keep = (html, source = "") => { written.push(source); return `\u0001${kept.push(html) - 1}\u0002`; };
  const plain = (s) => s.replace(/\u0001(\d+)\u0002/g, (_, i) => written[i]);
  const open = (url) => `<a href="${esc(plain(url))}" target="_blank" rel="noopener noreferrer nofollow">`;
  const bareUrl = /\bhttps?:\/\/[^\s<>"]*[^\s<>".,;:!?)*_\]]/gi;
  const s = text
    .replace(/(?<![\\`])(`+)(?!`)([^\u0001]*?[^`])\1(?!`)/g, (all, _ticks, code) => {
      const c = code.replace(/\n/g, " ");
      return keep(`<code>${esc(/^ .*\S.* $/.test(c) ? c.slice(1, -1) : c)}</code>`, all);
    })
    .replace(/ {2,}\n|\\\n/g, () => keep("<br>") + "\n")
    .replace(/\\([!-/:-@[-`{-~])/g, (_, c) => keep(esc(c), c))
    .replace(/<br *\/?>/gi, (all) => keep("<br>", all))
    .replace(/<(sup|sub|u|b|i|strong|em)>([^<]*)<\/\1>/gi, (_, tag, inner) =>
      keep(`<${tag.toLowerCase()}>`) + inner + keep(`</${tag.toLowerCase()}>`))
    .replace(/!\[([^[\]]*)\]\(([^()\s]*)(?: +"[^"]*")?\)/g, (all, alt, url) =>
      keep(`<span class="md-img" title="${esc(plain(url))}">image: ${esc(plain(alt || url))}</span>`, plain(all)))
    .replace(/\[([^[\]]+)\]\(<?((?:https?:\/\/|mailto:)(?:[^()\s<>]|\([^()\s<>]*\))+)>?(?: +"[^"]*")?\)/gi, (_, label, url) =>
      keep(open(url)) + label.replace(bareUrl, (u) => keep(esc(plain(u)), u)) + keep("</a>"))
    .replace(/<(https?:\/\/[^\s<>]+)>/gi, (_, url) => keep(`${open(url)}${esc(plain(url))}</a>`))
    .replace(bareUrl, (url) => keep(`${open(url)}${esc(plain(url))}</a>`));
  return esc(s)
    .replace(/&amp;(#\d{1,7}|#x[\da-f]{1,6}|[a-z][a-z\d]{1,31});/gi, "&$1;")  // entities written in the source
    .replace(/\*{3}(?=[^\s*])([^*]*[^\s*])\*{3}(?!\*)/g, "<em><strong>$1</strong></em>")
    .replace(/\*\*(?=[^\s*])(.*?[^\s*]\**)\*\*(?!\*)/gs, "<strong>$1</strong>")
    .replace(/(?<![\w_])__(?=[^\s_])(.*?[^\s_])__(?![\w_])/gs, "<strong>$1</strong>")
    .replace(/\*(?=[^\s*])([^*]*[^\s*])\*/g, "<em>$1</em>")
    .replace(/(?<![\w_])_(?=[^\s_])([^_]*(?:_\w[^_]*)*?[^\s_])_(?![\w_])/g, "<em>$1</em>")
    .replace(/~~(?=[^\s~])([^~]*[^\s~])~~/g, "<del>$1</del>")
    .replace(/\u0001(\d+)\u0002/g, (_, i) => kept[i]);
}

/** The cells of one table row; `\|` is a literal pipe. */
function mdRow(line) {
  const cells = line.trim().replace(/^\|/, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  if (cells.length > 1 && cells[cells.length - 1] === "") cells.pop();
  return cells;
}

/** Column alignments when `line` is the |---|:-:| row under a header with `n` cells, else null. */
function mdAlign(line, n) {
  if (!line?.includes("|") && !(n > 1)) return null;
  const cells = mdRow(line || "");
  if (cells.length !== n || !cells.every((c) => /^:?-+:?$/.test(c))) return null;
  return cells.map((c) => (c.endsWith(":") ? (c.startsWith(":") ? "center" : "right") : ""));
}

const mdIsTable = (lines, i) => lines[i].includes("|") && !!mdAlign(lines[i + 1], mdRow(lines[i]).length);
const mdIndent = (line) => line.length - line.trimStart().length;

/** Whether `line` starts a block that ends the paragraph above it. */
function mdInterrupts(line) {
  if (MD_HEADING.test(line) || MD_RULE.test(line) || MD_FENCE.test(line) || MD_QUOTE.test(line)) return true;
  const m = MD_LIST.exec(line);  // "1987. was a year" inside a paragraph is not a list; neither is a lone "-"
  return !!m && !!m[4] && (!/\d/.test(m[2]) || parseInt(m[2], 10) === 1);
}

function mdList(lines, start, depth) {
  const first = MD_LIST.exec(lines[start]);
  const ordered = /\d/.test(first[2]), kind = first[2].slice(-1);
  const items = [];
  let i = start, loose = false;
  while (i < lines.length) {
    const m = MD_LIST.exec(lines[i]);
    if (!m || m[2].slice(-1) !== kind || /\d/.test(m[2]) !== ordered || MD_RULE.test(lines[i])) break;
    const pad = m[1].length + m[2].length + (m[3].length > 4 || !m[4] ? 1 : m[3].length);
    const item = [m[4]];
    let blank = false;
    for (i++; i < lines.length; i++) {
      const line = lines[i];
      if (!line.trim()) { blank = true; item.push(""); continue; }
      if (mdIndent(line) >= pad) item.push(line.slice(pad));
      else if (blank || MD_LIST.test(line) || mdInterrupts(line)) break;
      else item.push(line.trimStart());  // a wrapped line that isn't indented
      if (blank) loose = true;
      blank = false;
    }
    if (blank && i < lines.length && MD_LIST.exec(lines[i])?.[2].slice(-1) === kind) loose = true;
    items.push(item);
  }
  const html = items.map((item) => {
    const task = /^\[([ xX])\] +(.*)$/.exec(item[0]);
    if (task) item[0] = task[2];
    const box = task ? `<input type="checkbox" disabled${task[1] === " " ? "" : " checked"}> ` : "";
    return `<li${task ? ' class="md-task"' : ""}>${box}${mdBlocks(item, depth + 1, !loose)}</li>`;
  }).join("");
  const from = ordered ? parseInt(first[2], 10) : 1;
  return [ordered ? `<ol${from !== 1 ? ` start="${from}"` : ""}>${html}</ol>` : `<ul>${html}</ul>`, i];
}

function mdTable(lines, start) {
  const head = mdRow(lines[start]), align = mdAlign(lines[start + 1], head.length);
  const row = (cells, tag) => "<tr>" + cells.map((c, k) =>
    `<${tag}${align[k] ? ` class="md-${align[k]}"` : ""}>${mdInline(c)}</${tag}>`).join("") + "</tr>";
  let i = start + 2, body = "";
  for (; i < lines.length && lines[i].trim() && !mdInterrupts(lines[i]); i++) {
    const cells = mdRow(lines[i]);
    while (cells.length < head.length) cells.push("");
    body += row(cells, "td");
  }
  return [`<div class="md-table"><table><thead>${row(head, "th")}</thead><tbody>${body}</tbody></table></div>`, i];
}

/** HTML for a list of lines. `tight` leaves out the <p> around paragraphs (items of a list without blank lines). */
function mdBlocks(lines, depth = 0, tight = false) {
  if (depth > MD_MAX_DEPTH) return esc(lines.join("\n"));
  let html = "", i = 0;
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (!line.trim()) { i++; continue; }
    if ((m = MD_FENCE.exec(line))) {
      const close = new RegExp(`^ {0,3}${m[1][0]}{${m[1].length},} *$`), code = [];
      for (i++; i < lines.length && !close.test(lines[i]); i++) code.push(lines[i]);
      i++;
      html += `<pre class="code">${esc(code.join("\n"))}</pre>`;
    } else if ((m = MD_HEADING.exec(line))) {
      const n = m[1].length;
      html += `<h${n}>${mdInline((m[2] || "").trim().replace(/(^| )#+$/, ""))}</h${n}>`;
      i++;
    } else if (MD_RULE.test(line)) {
      html += "<hr>";
      i++;
    } else if (MD_QUOTE.test(line)) {
      const inner = [];
      for (; i < lines.length && lines[i].trim() && (MD_QUOTE.test(lines[i]) || !mdInterrupts(lines[i])); i++) {
        inner.push(lines[i].replace(/^ {0,3}> ?/, ""));
      }
      html += `<blockquote>${mdBlocks(inner, depth + 1)}</blockquote>`;
    } else if (MD_LIST.test(line)) {
      const [list, next] = mdList(lines, i, depth);
      html += list;
      i = next;
    } else if (mdIsTable(lines, i)) {
      const [table, next] = mdTable(lines, i);
      html += table;
      i = next;
    } else {
      const para = [line.trimStart()];
      let level = 0;
      for (i++; i < lines.length && lines[i].trim(); i++) {
        if ((m = /^ {0,3}(=+|-+) *$/.exec(lines[i]))) { level = m[1][0] === "=" ? 1 : 2; i++; break; }  // underlined heading
        if (mdInterrupts(lines[i]) || mdIsTable(lines, i)) break;
        para.push(lines[i].trimStart());
      }
      const inner = mdInline(para.join("\n").trimEnd());
      html += level ? `<h${level}>${inner}</h${level}>` : tight ? inner : `<p>${inner}</p>`;
    }
  }
  return html;
}

/** Safe HTML for a Markdown document. */
function markdownHtml(text) {
  let src = String(text ?? "").replace(/\r\n?/g, "\n").replace(/[\u0001\u0002]/g, "");
  // some models wrap the whole reply in a ```markdown fence although the prompt says not to
  const fenced = /^\s*```(?:markdown|md) *\n([\s\S]*?)\n```\s*$/i.exec(src);
  if (fenced && !/^ {0,3}```/m.test(fenced[1])) src = fenced[1];
  return mdBlocks(src.split("\n").map((l) => l.replace(/^[ \t]+/, (w) => w.replace(/\t/g, "    "))));
}

/** A custom prompt may or may not ask for Markdown: look for a heading or a table before offering to render it. */
const looksLikeMarkdown = (text) => /^ {0,3}#{1,6} \S/m.test(text || "") || /^ *\|? *:?-{3,}:? *\|[ :|-]*$/m.test(text || "");

/** Fill `el` with rendered Markdown, matches of `q` marked. Copying must use the source text, not this. */
function renderMarkdown(el, text, q) {
  el.innerHTML = markdownHtml(text);
  const re = queryRegex(q);
  if (!re) return;
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    if (node.data.search(re) < 0) continue;
    const span = document.createElement("span");
    span.innerHTML = highlight(node.data, q);
    node.replaceWith(...span.childNodes);
  }
}

/** Rendered or source: one remembered choice for every page that shows Markdown. */
const markdownView = {
  get rendered() { try { return localStorage.getItem("pyocr.markdownView") !== "source"; } catch (_) { return this._on ?? true; } },
  set rendered(on) { this._on = on; try { localStorage.setItem("pyocr.markdownView", on ? "rendered" : "source"); } catch (_) { /* private mode */ } },
};
