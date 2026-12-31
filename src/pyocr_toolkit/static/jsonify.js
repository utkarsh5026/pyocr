/* Jsonify tab of the page inspector: a model designs the best JSON structure for this page and says why,
   then fills it in. Loaded before workspace.js, whose `state` and helpers it uses once the page runs. */
"use strict";

const jsonifyTab = (() => {
  let runs = [];          // stored designs for the current page, newest first
  let pick = null;        // key of the one shown
  let view = "data";      // data | why | json | schema
  let busy = null;        // { page, step } while a run is going on
  let error = null;       // { page, message } of the last failed run

  const current = () => runs.find((r) => r.key === pick) || runs[0];
  const VIEWS = [["data", "Result"], ["why", "Why"], ["json", "JSON"], ["schema", "Schema"]];

  // ---------------------------------------------------------------- where on the page
  const norm = (s) => String(s).toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");

  /** Boxes of every place `text` is printed, from the text layer or else the OCR words. */
  function locate(text) {
    const want = String(text).split(/\s+/).map(norm).filter(Boolean);
    for (const layer of [state.native, state.ocr]) {
      const words = (layer?.words || []).map((w) => ({ box: w, t: norm(w[4]) })).filter((w) => w.t);
      const boxes = [];
      for (let i = 0; want.length && i + want.length <= words.length; i++) {
        if (want.every((t, k) => words[i + k].t === t)) boxes.push(...words.slice(i, i + want.length).map((w) => w.box));
      }
      if (boxes.length) return boxes;
    }
    return [];
  }

  function pointAt(text) {
    const boxes = locate(text);
    state.focusBoxes = boxes;
    drawHighlights();
    if (state.pre) toast("Reset Adjust image to see where this is on the page.");
    else if (!boxes.length) {
      toast(state.native?.words.length || state.ocr?.words.length
        ? "Those exact words aren't in the page's text: it may be described, or read differently."
        : "This page has no word positions yet. Run OCR to see where values come from.");
    } else $("#highlight-layer .focus")?.scrollIntoView({ block: "center", behavior: "smooth" });
  }

  // ---------------------------------------------------------------- rendering
  const spot = (text) => `<button type="button" class="jz-spot" data-spot="${esc(text)}" title="Show on the page">${esc(text)}</button>`;

  function valueHtml(v) {
    if (v === null || v === undefined || v === "") return '<span class="muted">empty</span>';
    if (typeof v === "boolean") return `<span class="badge ${v ? "ok" : ""}">${v ? "yes" : "no"}</span>`;
    return spot(v);
  }

  /** Any JSON value: groups as label/value rows, lists of flat rows as tables, deeper lists as numbered cards. */
  function dataHtml(v) {
    if (Array.isArray(v)) {
      if (!v.length) return '<span class="muted">none</span>';
      const isRow = (x) => x && typeof x === "object" && !Array.isArray(x);
      if (!v.every(isRow)) return `<ul class="jz-list">${v.map((x) => `<li>${dataHtml(x)}</li>`).join("")}</ul>`;
      const cols = [...new Set(v.flatMap(Object.keys))];
      if (v.every((row) => cols.every((c) => row[c] === null || typeof row[c] !== "object"))) {
        return `<div class="table-wrap"><table class="table compact jz-table"><thead><tr>${cols.map((c) => `<th>${esc(_fieldLabel(c))}</th>`).join("")}</tr></thead><tbody>` +
          v.map((row) => `<tr>${cols.map((c) => `<td>${valueHtml(row[c])}</td>`).join("")}</tr>`).join("") + "</tbody></table></div>";
      }
      return v.map((x, i) => `<div class="jz-card"><span class="jz-n">${i + 1}</span>${dataHtml(x)}</div>`).join("");
    }
    if (v && typeof v === "object") {
      return `<dl class="jz-group">${Object.entries(v).map(([k, x]) =>
        `<div class="${x && typeof x === "object" ? "wide" : ""}"><dt>${esc(_fieldLabel(k))}</dt><dd>${dataHtml(x)}</dd></div>`).join("")}</dl>`;
    }
    return valueHtml(v);
  }

  function whyHtml(r) {
    const depth = (path) => path.split(".").length - 1;
    const fields = r.fields.map((f) => `<li style="--d:${depth(f.path)}">
      <div><code>${esc(f.path.split(".").pop())}</code> <span class="badge">${esc(f.type)}</span></div>
      ${f.reason ? `<div>${esc(f.reason)}</div>` : ""}
      ${f.evidence ? `<div class="small muted">Seen as “${spot(f.evidence)}”</div>` : ""}</li>`).join("");
    const list = (title, items) => (items.length ? `<h4>${title}</h4><ul>${items.map((x) => `<li>${x}</li>`).join("")}</ul>` : "");
    return `<ul class="jz-fields">${fields}</ul>` +
      list("Other structures considered", r.alternatives.map((a) => `<b>${esc(a.structure)}</b>: ${esc(a.why_not)}`)) +
      list("What the model saw on the page", r.contents.map(esc));
  }

  /** The free check against the page's own text: what was left out, and values that aren't printed. */
  function coverageHtml(c) {
    if (!c) {
      return '<p class="small muted">Run OCR on this page to check how much of it made it into the JSON.</p>';
    }
    const cls = c.percent >= 90 ? "good" : c.percent >= 70 ? "warn" : "bad";
    const more = (total, list) => (total > list.length ? ` and ${total - list.length} more` : "");
    const details = (c.missing.length ? `<p><b>Left out:</b> ${c.missing.map(spot).join(" · ")}${more(c.missing_count, c.missing)}</p>` : "") +
      (c.unsupported.length ? `<p><b>Not in that text</b> (described, or read differently): ${c.unsupported.map((u) =>
        `<code>${esc(u.path)}</code> ${esc(u.value)}`).join(" · ")}${more(c.unsupported_count, c.unsupported)}</p>` : "");
    const head = `<span class="${cls}"><b>${c.percent}%</b></span> of the page's words are in the JSON ` +
      `<span class="muted">· checked against ${esc(c.source_label)}</span>` +
      (c.unsupported_count ? ` · <span class="warn">${plural(c.unsupported_count, "value")} to check</span>` : "");
    return details ? `<details class="jz-check small"><summary><span>${head} · <u>details</u></span></summary>${details}</details>` : `<p class="jz-check small">${head}</p>`;
  }

  function costLine(r) {
    const calls = [r, r.result].filter((x) => x?.model);
    if (!calls.length) return "";
    const sum = (f) => calls.reduce((a, x) => a + (f(x) || 0), 0);
    const costs = calls.map((x) => x.cost).filter(Boolean);
    const cost = costs.length === calls.length ? ` · ${costHtml({ ...costs[0], usd: sum((x) => x.cost.usd), inr: sum((x) => x.cost.inr) })}` : "";
    return `<b>${esc(calls[0].model)}</b> · ${plural(calls.length, "call")} · ${(sum((x) => x.latency_ms) / 1000).toFixed(1)}s · ` +
      `${fmtInt(sum((x) => x.input_tokens))} in / ${fmtInt(sum((x) => x.output_tokens))} out tokens${cost}`;
  }

  function bodyHtml(r) {
    if (view === "why") return whyHtml(r);
    if (view === "schema") return `<pre class="code">${highlightJson(_pretty(r.schema))}</pre>`;
    const filled = r.result;
    if (!filled) {
      return busy ? "" : '<p class="muted">The structure is ready but not filled in. <button type="button" class="btn small" data-jz="fill">Fill it in</button></p>';
    }
    if (filled.data == null) return `<p class="err">The model's reply wasn't usable JSON. Re-run, or try another model.</p><pre class="code">${esc(filled.text)}</pre>`;
    return view === "json" ? `<pre class="code">${highlightJson(_pretty(filled.data))}</pre>` : dataHtml(filled.data);
  }

  function render() {
    const out = $("#jz-out"), r = current(), here = busy?.page === state.page;
    const sel = $("#jz-pick");
    sel.hidden = runs.length < 2;
    sel.innerHTML = runs.map((x) => `<option value="${esc(x.key)}">${esc(x.title)} · ${esc(x.model || "blank page")}` +
      `${x.goal ? ` · ${esc(x.goal.slice(0, 40))}` : ""}</option>`).join("");
    if (r) sel.value = r.key;
    $("#jz-run .lbl").textContent = r ? "Re-run" : "Jsonify this page";
    const status = here ? `<p class="jz-status"><span class="is-busy btn small">${esc(busy.step)}</span></p>`
      : error?.page === state.page ? `<p class="err">${esc(error.message)}</p>` : "";
    if (!r || (here && busy.fresh)) {
      out.innerHTML = status || `<div class="jz-empty"><p><b>Any page in, the right JSON out.</b></p>
        <p class="muted">A model works out what this page is, designs the JSON structure that fits it, explains every field,
        and fills it in. Invoices, forms, charts, photos, handwriting, prose: no fields to set up.</p>
        <p class="small muted">Two model calls, paid like any other and cached.</p></div>`;
      return;
    }
    const conf = { high: "ok", medium: "fair", low: "bad" }[r.confidence];
    const warnings = [...new Set([...(r.warnings || []), ...(r.result?.warnings || [])])];
    const problems = (r.result?.data_errors || []).map((e) => `${e.path}: ${e.message}`);
    out.innerHTML = `${status}
      <div class="jz-head"><h3>${esc(r.page_type)}</h3><span class="badge ${conf}">${esc(r.confidence)} confidence</span></div>
      <p>${esc(r.summary)}</p>
      <div class="jz-why"><b>Why this structure</b><p>${esc(r.reasoning)}</p></div>
      ${[...r.caveats, ...warnings, ...problems].map((w) => `<div class="warn small">⚠ ${esc(w)}</div>`).join("")}
      ${r.schema ? `${r.result?.data != null ? coverageHtml(r.coverage) : ""}
        <div class="jz-bar"><div class="mini-tabs" role="tablist">${VIEWS.map(([id, label]) =>
          `<button type="button" role="tab" data-jz-view="${id}" class="${id === view ? "active" : ""}" aria-selected="${id === view}">${label}</button>`).join("")}</div>
          <div class="spacer"></div>
          <button type="button" class="btn small ghost" data-jz="copy" title="Copy the ${view === "why" || view === "schema" ? "JSON Schema" : "JSON"}">Copy</button>
          <button type="button" class="btn small ghost" data-jz="edit" title="Open this structure in the field editor (LLM tab) to change it">Edit fields</button>
          ${state.pages.length > 1 ? '<button type="button" class="btn small ghost" data-jz="all" title="Fill this structure in from every page, as a background job">Run on all pages</button>' : ""}
        </div><div class="jz-body">${bodyHtml(r)}</div>` : ""}
      <p class="small muted jz-cost">${costLine(r)}</p>`;
  }

  function renderModel(provider, model) {
    $("#jz-model").innerHTML = `${logoHtml(provider.brand, "sm")} <b>${esc(model)}</b>` +
      (provider.configured ? "" : ' · <span class="warn">not configured</span>') +
      (state.pre ? ' · <span class="badge accent">adjusted image</span>' : "");
  }

  // ---------------------------------------------------------------- actions
  async function load(n) {
    runs = [];
    pick = null;
    state.focusBoxes = [];
    render();
    const stored = await api(pageUrl(n, "/jsonify"));
    if (n !== state.page) return;
    runs = stored;
    render();
  }

  /** Fill a design and refresh what is stored; also makes the result show up in the LLM tab. */
  async function fill(n, design, force) {
    const res = await postJSON(pageUrl(n, "/llm"), { provider: design.provider, model: design.requested_model,
      preprocess: design.preprocess, prompt_mode: "jsonify", extract_schema: design.schema, force });
    const [stored, llm] = await Promise.all([api(pageUrl(n, "/jsonify")), api(pageUrl(n, "/llm"))]);
    state.pages[n].llm_results = llm.length;
    refreshPageBadges(n);
    if (n !== state.page) return;
    runs = stored;
    state.llmResults = llm;
    renderLlm(res.key);
    renderCompareOptions();
  }

  async function working(step, fresh, action) {
    if (busy) { toast("Jsonify is still working on another page."); return; }
    const n = state.page, btn = $("#jz-run"), t0 = Date.now();
    error = null;
    busy = { page: n, step, fresh };
    btn.disabled = true;
    $("#page-frame").classList.add("is-reading");
    const label = busy;
    const tick = setInterval(() => {
      const el = $(".jz-status .btn");
      if (el && state.page === n) el.textContent = `${label.step} ${fmtDuration((Date.now() - t0) / 1000)}`;
    }, 1000);
    render();
    try {
      await action(n);
    } catch (e) {
      error = { page: n, message: e.message };
      if (n !== state.page) toast(`Page ${n + 1}: ${e.message}`, true);
    } finally {
      clearInterval(tick);
      busy = null;
      btn.disabled = false;
      $("#page-frame").classList.remove("is-reading");
      render();
    }
  }

  /** Two requests, so the structure and the reasons are there to read while the values are being filled in. */
  async function run(force) {
    const { provider, model } = state.picker.spec(false);
    const body = { provider, model, preprocess: state.pre || null, goal: $("#jz-goal").value.trim(), force, fill: false };
    await working("Working out what this page is…", true, async (n) => {
      const design = await postJSON(pageUrl(n, "/jsonify"), body);
      Object.assign(busy, { step: "Filling it in…", fresh: false });
      if (n === state.page) {
        view = "why";
        runs = [design, ...runs.filter((r) => r.key !== design.key)];
        pick = design.key;
        render();
      }
      if (design.schema && (force || !design.result)) await fill(n, design, force);
      else if (design.cached) toast("Showing the stored result. Click Re-run to ask the model again.");
      if (n === state.page && view === "why") view = "data";
    });
  }

  async function runOnAll(r) {
    const n = state.pages.length;
    if (!confirm(`Fill this structure in from all ${n} pages with ${r.requested_model}?\n\n` +
      "Pages that already have it are skipped. It suits pages of the same kind; others come back mostly empty.")) return;
    await postJSON(docUrl("/jobs"), { kind: "llm", llm: { provider: r.provider, model: r.requested_model,
      preprocess: r.preprocess, prompt_mode: "jsonify", extract_schema: r.schema } });
    toast("Started. Follow it under Jobs; export it from Overview.");
  }

  function wire() {
    $("#jz-form").addEventListener("submit", (e) => {
      e.preventDefault();
      // A new goal, model or image is a new question; asking the same one again means "try again".
      const r = current(), { provider, model } = state.picker.spec(false);
      const same = r && r.goal === $("#jz-goal").value.trim() && r.provider === provider
        && (r.preprocess || "") === (state.pre || "") && r.requested_model === (model || state.picker.provider().default_model);
      guard(run)(!!same);
    });
    $("#jz-change").addEventListener("click", (e) => { e.preventDefault(); switchTab("llm"); $("#llm-setup").open = true; });
    $("#jz-pick").addEventListener("change", (e) => { pick = e.target.value; render(); });
    $("#jz-out").addEventListener("click", guard(async (e) => {
      const r = current(), at = (sel) => e.target.closest(sel);
      if (at("[data-spot]")) return pointAt(at("[data-spot]").dataset.spot);
      if (at("[data-jz-view]")) { view = at("[data-jz-view]").dataset.jzView; return render(); }
      switch (at("[data-jz]")?.dataset.jz) {
        case "copy": return copyText(_pretty(view === "why" || view === "schema" || r.result?.data == null ? r.schema : r.result.data));
        case "fill": return working("Filling it in…", false, (n) => fill(n, r, false));
        case "all": return runOnAll(r);
        case "edit":
          state.picker.useSchema(r.schema);
          switchTab("llm");
          $("#llm-setup").open = true;
          return renderLlmSetup();
      }
    }));
  }

  return { load, run, wire, renderModel };
})();
