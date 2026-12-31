/* Jsonify tab of the page inspector: a model designs the best JSON structure for this page and says why,
   then fills it in. Loaded before workspace.js, whose `state` and helpers it uses once the page runs. */
"use strict";

const jsonifyTab = (() => {
  let runs = [];          // stored designs for the current page, newest first
  let pick = null;        // key of the one shown
  let view = _store.get("pyocr.jsonifyView") || "data";  // one of VIEWS; remembered
  let busy = null;        // { page, step } while a run is going on
  let error = null;       // { page, message } of the last failed run

  const current = () => runs.find((r) => r.key === pick) || runs[0];
  const VIEWS = [["data", "Table"], ["json", "JSON"], ["schema", "Schema"], ["why", "Why"], ["check", "Check"]];
  /** Before the values are in there is nothing to show but the structure and its reasons. */
  const shownView = (r) => (!r.result && busy?.page === state.page && view !== "schema" ? "why" : view);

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
    } else if (root.classList.contains("full-alone")) toggleFullPage(true);
    if (boxes.length) $("#highlight-layer .focus")?.scrollIntoView({ block: "center", behavior: "smooth" });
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
    return `<div class="jz-why"><b>Why this structure</b><p>${esc(r.reasoning)}</p></div><ul class="jz-fields">${fields}</ul>` +
      list("Other structures considered", r.alternatives.map((a) => `<b>${esc(a.structure)}</b>: ${esc(a.why_not)}`)) +
      list("What the model saw on the page", r.contents.map(esc));
  }

  /** The free check against the page's own text: what was left out, and values that aren't printed. */
  function checkHtml(r) {
    const c = r.coverage;
    const notes = r.caveats.length ? `<h4>The model's own doubts</h4><ul>${r.caveats.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "";
    if (!c) return '<p class="muted">Nothing to check against yet. Run OCR on this page to see how much of it made it into the JSON.</p>' + notes;
    const cls = c.percent >= 90 ? "good" : c.percent >= 70 ? "warn" : "bad";
    const more = (total, list) => (total > list.length ? `<li class="muted">and ${total - list.length} more</li>` : "");
    return `<div class="jz-meter ${cls}"><b>${c.percent}%</b><span class="bar"><i style="width:${c.percent}%"></i></span></div>
      <p class="small muted">${fmtInt(c.covered)} of the page's ${fmtInt(c.words)} words are in the JSON, checked against ${esc(c.source_label)}.</p>` +
      (c.unsupported.length ? `<h4>Values that aren't in that text</h4><p class="small muted">Misread, or described rather than copied.</p>
        <ul>${c.unsupported.map((u) => `<li><code>${esc(u.path)}</code> ${esc(u.value)}</li>`).join("")}${more(c.unsupported_count, c.unsupported)}</ul>` : "") +
      (c.missing.length ? `<h4>Left out of the JSON</h4><ul>${c.missing.map((m) => `<li>${spot(m)}</li>`).join("")}${more(c.missing_count, c.missing)}</ul>` : "") + notes;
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

  /** What Copy and Download take: the structure on the views about it, the values elsewhere. */
  const isAboutSchema = (r) => ["schema", "why"].includes(shownView(r)) || r.result?.data == null;

  function renderBody(el, r) {
    const which = shownView(r), filled = r.result;
    if (which === "why") el.innerHTML = whyHtml(r);
    else if (which === "schema") jsonView(el, r.schema);
    else if (!filled) {
      el.innerHTML = '<p class="muted">The structure is ready but not filled in. <button type="button" class="btn small" data-jz="fill">Fill it in</button></p>';
    } else if (filled.data == null) {
      el.innerHTML = `<p class="err">The model's reply wasn't usable JSON. Re-run, or try another model.</p><pre class="code">${esc(filled.text)}</pre>`;
    } else if (which === "json") {
      jsonView(el, filled.data, { onValue: pointAt, notes: new Map(r.fields.map((f) => [f.path, f.reason])) });
    } else el.innerHTML = which === "check" ? checkHtml(r) : dataHtml(filled.data);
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
    const problems = [...new Set([...(r.warnings || []), ...(r.result?.warnings || []),
      ...(r.result?.data_errors || []).map((e) => `${e.path}: ${e.message}`)])];
    const which = shownView(r), toCheck = r.coverage?.unsupported_count || 0;
    const tab = ([id, label]) => `<button type="button" role="tab" data-jz-view="${id}" class="${id === which ? "active" : ""}" aria-selected="${id === which}">` +
      `${label}${id === "check" && toCheck ? ` <span class="jz-dot" title="${plural(toCheck, "value")} to check">${toCheck}</span>` : ""}</button>`;
    out.innerHTML = `${status}
      <div class="jz-head"><h3>${esc(r.page_type)}</h3><span class="badge ${conf}">${esc(r.confidence)} confidence</span></div>
      <p>${esc(r.summary)}</p>
      ${r.schema ? (which === "why" ? "" : `<button type="button" class="jz-because" data-jz-view="why" title="Read the full reasoning"><b>Why this structure?</b> ${esc(r.reasoning)}</button>`)
        : `<p class="muted">${esc(r.reasoning)}</p>`}
      ${problems.map((w) => `<div class="warn small">⚠ ${esc(w)}</div>`).join("")}
      ${r.schema ? `<div class="jz-bar"><div class="mini-tabs" role="tablist">${VIEWS.map(tab).join("")}</div>
        <span class="spacer"></span>${$("#jz-actions").innerHTML}</div><div class="jz-body"></div>` : ""}
      <p class="small muted jz-cost">${costLine(r)}</p>`;
    if (!r.schema) return;
    $('[data-jz="all"]', out).hidden = state.pages.length < 2;
    renderBody($(".jz-body", out), r);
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
        runs = [design, ...runs.filter((r) => r.key !== design.key)];
        pick = design.key;
        render();
      }
      if (design.schema && (force || !design.result)) await fill(n, design, force);
      else if (design.cached) toast("Showing the stored result. Click Re-run to ask the model again.");
    });
  }

  function download(r) {
    const schema = isAboutSchema(r), a = document.createElement("a");
    const name = r.title.replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "").toLowerCase() || "page";
    a.href = URL.createObjectURL(new Blob([_pretty(schema ? r.schema : r.result.data)], { type: "application/json" }));
    a.download = `${name}-page-${state.page + 1}${schema ? ".schema" : ""}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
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
      if (at("[data-jz-view]")) {
        view = at("[data-jz-view]").dataset.jzView;
        _store.set("pyocr.jsonifyView", view);
        return render();
      }
      at("details.menu > div")?.parentElement.removeAttribute("open");
      switch (at("[data-jz]")?.dataset.jz) {
        case "copy": return copyText(_pretty(isAboutSchema(r) ? r.schema : r.result.data));
        case "download": return download(r);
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

  return { load, run, wire, renderModel, pointAt };
})();
