/* A read-only JSON viewer: colours, line numbers, folding and search. No dependencies.
   jsonRows() is pure (tested in Node); jsonView() turns its rows into DOM. */
"use strict";

/**
 * The lines of pretty-printed JSON, one object per line:
 * { depth, key, path, kind, text, comma } plus, on a line that opens a group, `end` (index of its closing
 * line) and `count`. `kind` is str | num | lit | open | close | empty; `text` is the JSON as written.
 */
function jsonRows(value) {
  const rows = [];
  (function add(v, key, path, depth, comma) {
    const row = { depth, key, path, comma };
    rows.push(row);
    if (v === null || typeof v !== "object") {
      const kind = typeof v === "string" ? "str" : typeof v === "number" ? "num" : "lit";
      Object.assign(row, { kind, text: JSON.stringify(v) ?? "null", value: v });
      return;
    }
    const list = Array.isArray(v), entries = list ? v.map((x, i) => [i, x]) : Object.entries(v);
    const [open, close] = list ? "[]" : "{}";
    if (!entries.length) { Object.assign(row, { kind: "empty", text: open + close }); return; }
    Object.assign(row, { kind: "open", text: open, close, count: entries.length, list });
    entries.forEach(([k, x], i) =>
      add(x, list ? null : k, list ? `${path}[${k}]` : path ? `${path}.${k}` : k, depth + 1, i < entries.length - 1));
    row.end = rows.length;
    rows.push({ depth, key: null, path, comma, kind: "close", text: close });
  })(value, null, "", 0, false);
  return rows;
}

/**
 * Show `value` in `host`. Options: `onValue(text)` when a value is clicked; `notes`, a Map from a field's path
 * (`rows[].amount`) to a hint for its key; `query`, a search to start with.
 */
function jsonView(host, value, { onValue, notes, query = "" } = {}) {
  const rows = jsonRows(value);
  const folded = new Set();
  let hits = [], at = -1;
  const TK = { str: "tk-str", num: "tk-num", lit: "tk-lit" };

  const lineHtml = (r, i) => {
    const hint = notes?.get(r.path.replace(/\[\d+\]/g, "[]"));
    const key = r.key === null ? "" : `<span class="tk-key" data-t title="${esc(r.path + (hint ? `\n${hint}` : ""))}">` +
      `${esc(JSON.stringify(r.key))}</span><span class="tk-p">: </span>`;
    const comma = r.comma ? '<span class="tk-p">,</span>' : "";
    let text;
    if (r.kind === "open") {
      const what = r.list ? plural(r.count, "item") : plural(r.count, "field");
      text = `<span class="tk-p">${r.text}</span><button type="button" class="jv-more" data-fold="${i}" title="Unfold">${what}</button>` +
        `<span class="jv-tail tk-p">${r.close}${r.comma ? "," : ""}</span>`;
    } else if (TK[r.kind]) {
      const clickable = onValue && r.value !== null && r.value !== "" && typeof r.value !== "boolean";
      text = `<span class="${TK[r.kind]}${clickable ? " jv-click" : ""}" data-t${clickable ? ` data-v="${i}" title="Show on the page"` : ""}>${esc(r.text)}</span>${comma}`;
    } else text = `<span class="tk-p">${r.text}</span>${comma}`;
    const fold = r.kind === "open"
      ? `<button type="button" class="jv-fold" data-fold="${i}" aria-expanded="true" aria-label="Fold ${esc(r.path || "everything")}"></button>` : "<span></span>";
    return `<div class="jv-row" style="--d:${r.depth}"><span class="jv-n">${i + 1}</span>${fold}<code>${key}${text}</code></div>`;
  };

  host.innerHTML = `<div class="jv">
    <div class="jv-bar"><input type="search" class="jv-q" placeholder="Find in JSON…" aria-label="Find in JSON" title="Enter: next match, Shift+Enter: previous">
      <span class="jv-count small muted" aria-live="polite"></span><span class="spacer"></span>
      <button type="button" class="link small" data-all="fold">Collapse all</button>
      <button type="button" class="link small" data-all="open">Expand all</button></div>
    <div class="jv-lines" tabindex="0" aria-label="JSON">${rows.map(lineHtml).join("")}</div></div>`;
  const els = $$(".jv-row", host), input = $(".jv-q", host), count = $(".jv-count", host);

  function layout() {
    for (let i = 0, until = -1; i < rows.length; i++) {
      els[i].hidden = i <= until;
      if (rows[i].kind !== "open") continue;
      const shut = folded.has(i);
      els[i].classList.toggle("shut", shut);
      $(".jv-fold", els[i]).setAttribute("aria-expanded", String(!shut));
      if (shut && i > until) until = rows[i].end;
    }
  }
  function goto(k) {
    els[hits[at]]?.classList.remove("now");
    if (!hits.length) return;
    at = (k + hits.length) % hits.length;
    const i = hits[at];
    for (const f of [...folded]) if (f < i && rows[f].end > i) folded.delete(f);  // a match is never left hidden
    layout();
    els[i].classList.add("now");
    els[i].scrollIntoView({ block: "nearest" });
    count.textContent = `${at + 1} of ${hits.length}`;
  }
  function search() {
    const q = input.value.trim();
    els[hits[at]]?.classList.remove("now");
    hits = [];
    els.forEach((el, i) => {
      for (const t of $$("[data-t]", el)) t.innerHTML = q ? highlight(t.textContent, q) : esc(t.textContent);
      if (q && $("mark", el)) hits.push(i);
    });
    at = -1;
    count.textContent = q && !hits.length ? "no matches" : "";
    goto(0);
  }

  input.addEventListener("input", search);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); goto(at + (e.shiftKey ? -1 : 1)); }
  });
  $(".jv", host).addEventListener("click", (e) => {
    const fold = e.target.closest("[data-fold]"), all = e.target.closest("[data-all]"), v = e.target.closest("[data-v]");
    if (fold) {
      const i = +fold.dataset.fold;
      if (!folded.delete(i)) folded.add(i);
      layout();
    } else if (all) {
      folded.clear();
      // the outermost braces stay open: folding them too would leave a single line
      if (all.dataset.all === "fold") rows.forEach((r, i) => { if (r.kind === "open" && i) folded.add(i); });
      layout();
    } else if (v && !String(getSelection())) onValue(String(rows[+v.dataset.v].value));
  });
  if (query) { input.value = query; search(); }
}
