"use strict";
const $ = id => document.getElementById(id);
const names = {
  invoiceNumber:"Invoice number", invoiceDate:"Invoice date", workOrderNumber:"Work order",
  supplierId:"Supplier ID", supplierName:"Supplier", site:"Service location", fieldTicket:"Field ticket",
  amount:"Total", currency:"Currency", tax:"Tax", paymentTerms:"Payment terms", serviceDate:"Service date",
  contractReference:"Contract", completionNotes:"Completion notes", lineItems:"Billed work",
  bankDetailsChanged:"Bank-detail change"
};
const checkNames = {
  mandatory_fields:"Mandatory fields", document_instructions:"Document integrity", duplicate:"Duplicate check",
  bank_details:"Bank-detail change", work_order:"Work order", supplier:"Supplier master", location:"Service location",
  field_ticket:"Service record", completed_scope:"Completion and quantities", contract:"Contract",
  price_and_totals:"Pricing and totals", tax:"Tax", approval_limit:"Approval limit", confidence:"Evidence confidence"
};
let rows = [];
let selected = null;
let rejectedUploads = "—";
let queuePage = 0;
const casesPerPage = 50;

function element(tag, content, cls) {
  const node = document.createElement(tag);
  if (content !== undefined && content !== null) node.textContent = content;
  if (cls) node.className = cls;
  return node;
}

function badge(value) {
  const style = { "Authorised":"good", "Dispute":"bad", "Work not done":"neutral", "Need Review":"warn",
    "PASS":"good", "REVIEW":"warn", "FAIL":"bad" }[value] || "neutral";
  return element("span", value, "badge " + style);
}

function pipelineChip(value) {
  const [label, tone] = {
    INCOMPLETE: ["Incomplete", "warn"], HUMAN_REVIEW: ["Human review", "warn"],
    EXCEPTION: ["Exception", "bad"], READY_FOR_PAYMENT_REQUEST: ["Ready for payment request", "good"],
  }[value];
  return element("span", label, "badge pipeline-chip " + tone);
}

function percent(value) { return Math.round(value * 100) + "%"; }
function currency(value) { return new Intl.NumberFormat("en-US", {style:"currency",currency:"USD"}).format(value / 100); }

function status(text, error = false) {
  $("message").textContent = text;
  $("message").classList.toggle("error", error);
}

async function api(path, options) {
  const reply = await fetch(path, options);
  const result = await reply.json();
  if (!reply.ok) throw Object.assign(new Error(result.error || "The request failed."), {code: result.code});
  return result;
}

function table(headers) {
  const node = element("table"), tr = node.createTHead().insertRow();
  headers.forEach(name => { const th = element("th", name); th.scope = "col"; tr.append(th); });
  return {node, body:node.createTBody()};
}

function updateQueue() {
  const metrics = [
    [rows.length, "Invoices received"],
    [rows.filter(row => row.status === "SAP submitted").length, "Mock SAP accepted"],
    [rows.filter(row => ["Review queued", "Correction requested"].includes(row.status)).length, "Open exceptions"],
    [rejectedUploads, "Rejected uploads"],
  ];
  $("metrics").replaceChildren(...metrics.map(([count, label]) => {
    const block = element("div", null, "metric");
    block.append(element("strong", count), element("span", label));
    return block;
  }));
  renderDashboard();
  const filter = $("filter").value, visible = rows.filter(row => !filter || row.status === filter);
  if (!visible.length) {
    $("queue").replaceChildren(element("div", filter ? "No cases match this filter." :
      "Upload an invoice or run a demo scenario to review a case.", "empty"));
    return;
  }
  const {node, body} = table(["Invoice", "Work order", "Classification", "Status", "Pipeline status", "Confidence"]);
  const pages = Math.ceil(visible.length / casesPerPage);
  queuePage = Math.min(queuePage, pages - 1);
  for (const data of visible.slice(queuePage * casesPerPage, (queuePage + 1) * casesPerPage)) {
    const row = body.insertRow();
    row.classList.toggle("selected", data.id === selected);
    const item = element("button", data.invoiceNumber || data.id, "link-button");
    item.type = "button";
    item.addEventListener("click", () => selectCase(data.id).catch(error => status(error.message, true)));
    row.insertCell().append(item);
    row.insertCell().textContent = data.linkedWorkOrder || "Unlinked";
    row.insertCell().append(badge(data.classification));
    row.insertCell().textContent = data.status;
    row.insertCell().append(pipelineChip(data.pipelineStatus));
    row.insertCell().textContent = percent(data.confidence);
  }
  $("queue").replaceChildren(node);
  if (pages > 1) {
    const pagination = element("div", null, "section-top");
    const previous = element("button", "Previous", "button secondary");
    const next = element("button", "Next", "button secondary");
    previous.disabled = queuePage === 0;
    next.disabled = queuePage === pages - 1;
    previous.addEventListener("click", () => { queuePage--; updateQueue(); });
    next.addEventListener("click", () => { queuePage++; updateQueue(); });
    pagination.append(previous, element("span", `Page ${queuePage + 1} of ${pages}`), next);
    $("queue").append(pagination);
  }
}

function sourceList(entries) {
  const details = element("details"), summary = element("summary", "Source evidence");
  details.append(summary);
  for (const source of entries) {
    const label = (source.document ? source.document + " " : "") + "page " + source.page + ", line " + source.line;
    details.append(element("div", label + " (" + percent(source.confidence) + ") " + source.excerpt, "source"));
  }
  return details;
}

function checksPanel(data) {
  const panel = element("div");
  const checks = [...data.checks].sort((a,b) => Number(a.status === "PASS") - Number(b.status === "PASS"));
  for (const check of checks) {
    const row = element("div", null, "check"), left = element("div"), copy = element("div");
    left.append(badge(check.status));
    copy.append(element("h3", checkNames[check.code]), element("p", check.reason));
    if (check.evidence.length) copy.append(sourceList(check.evidence));
    row.append(left, copy);
    panel.append(row);
  }
  return panel;
}

function fieldsPanel(data) {
  const panel = element("div"), grid = table(["Extracted invoice field", "Value", "Confidence"]);
  for (const [key,label] of Object.entries(names)) {
    const field = data.invoice.fields[key];
    const row = grid.body.insertRow();
    row.insertCell().textContent = label;
    const target = row.insertCell();
    if (!field) {
      target.textContent = "—";
      row.insertCell().textContent = "—";
      continue;
    }
    const value = field.value;
    const shown = key === "amount" || key === "tax" ? currency(value) :
      Array.isArray(value) ? value.map(item => item.quantity + " × " + item.description + " @ " + currency(item.unitPriceCents)).join(", ") :
      value === true ? "Flagged" : String(value);
    target.append(element("div", shown), sourceList(field.source));
    row.insertCell().textContent = percent(field.confidence);
  }
  panel.append(element("p", data.invoice.methods.join(" / ") || "No readable source"), grid.node);
  return panel;
}

function jsonPanel(data) {
  return element("pre", JSON.stringify(data, null, 2));
}

function reviewField(form, name, display, maximum) {
  const label = element("label", display);
  const input = element("input");
  input.name = name;
  input.required = true;
  input.maxLength = maximum;
  input.autocomplete = "off";
  label.append(input);
  form.append(label);
}

function reviewPanel(data) {
  const panel = element("div");
  if (data.receipt) return jsonPanel(data.receipt);
  if (data.mail) panel.append(jsonPanel(data.mail));
  if (!["Review queued","Correction requested"].includes(data.status)) return panel;
  const review = element("form"), buttons = element("div", null, "controls");
  review.id = "review-form";
  reviewField(review, "reviewer", "Reviewer", 80);
  reviewField(review, "note", "Reason for the action", 500);
  for (const [action, title] of [["request_correction","Request correction"],["reject","Reject case"]]) {
    const button = element("button", title, "button secondary");
    button.type = "submit";
    button.value = action;
    buttons.append(button);
  }
  review.append(buttons);
  review.addEventListener("submit", event => {
    event.preventDefault();
    const fields = new FormData(review);
    run(event.submitter, "Recording review decision…", () => api("/api/cases/" + data.id + "/review", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({reviewer:fields.get("reviewer"), note:fields.get("note"), action:event.submitter.value})
    }));
  });
  const correction = element("form"), file = element("input"), send = element("button","Validate corrected invoice","button primary");
  correction.id = "correction-form";
  reviewField(correction, "reviewer", "Reviewer", 80);
  reviewField(correction, "note", "Correction note", 500);
  file.type = "file";
  file.id = "correction-file";
  file.required = true;
  file.accept = ".pdf,.jpg,.jpeg,.png,.tif,.tiff";
  const label = element("label", "Revised invoice");
  label.htmlFor = file.id;
  correction.append(label, file, send);
  correction.addEventListener("submit", event => {
    event.preventDefault();
    const fields = new FormData(correction);
    const query = new URLSearchParams({correction:data.id});
    if (data.linkedWorkOrder) query.set("workOrder", data.linkedWorkOrder);
    if (data.intake === "manual") query.set("ocr", $("ocr-mode").value);
    const endpoint = data.intake === "manual" ? "/api/intake/invoices?" : "/api/invoices?";
    run(send, "Revalidating corrected evidence…", () => api(endpoint + query, {
      method:"POST", body:file.files[0], headers:{"Content-Type":"application/octet-stream",
        "X-Reviewer":encodeURIComponent(fields.get("reviewer")), "X-Review-Note":encodeURIComponent(fields.get("note"))}
    }));
  });
  for (const [title, form] of [["Review decision",review],["Submit corrected evidence",correction]]) {
    const fieldset = element("fieldset");
    fieldset.append(element("legend",title), form);
    panel.append(fieldset);
  }
  return panel;
}

function renderCase(data) {
  const main = $("case");
  main.hidden = false;
  const title = element("div", null, "case-title");
  title.append(element("h2", data.invoiceNumber || "Unidentified invoice"), badge(data.classification),
    pipelineChip(data.pipelineStatus));
  const tabs = element("nav", null, "tabs"), panel = element("div");
  tabs.setAttribute("aria-label","Case details");
  const sections = [
    ["Validation", () => checksPanel(data)],
    ["Extracted fields", () => fieldsPanel(data)],
    ["Linked records", () => jsonPanel({workOrder:data.workOrder.fields, ...data.referenceData,
      supportingAttachments:data.supportingAttachments || []})],
    ["AI mode", () => agentPanel(data)],
    [data.receipt ? "SAP receipt" : "Mailbox and review", () => reviewPanel(data)],
    ["Audit trail", () => timelinePanel(data.audit)]
  ];
  for (const [label, build] of sections) {
    const tab = element("button", label);
    tab.type = "button";
    tab.setAttribute("aria-pressed", "false");
    tab.addEventListener("click", () => {
      for (const item of tabs.children) item.setAttribute("aria-pressed", String(item === tab));
      panel.replaceChildren(build());
    });
    tabs.append(tab);
  }
  main.replaceChildren(title, element("div", data.id + " · " + data.status + " · " + percent(data.confidence) + " confidence","case-id"),
    element("p", data.rationale), tabs, panel);
  tabs.firstElementChild.click();
}

function agentPanel(data) {
  const section = element("section", null, "agent-review");
  const intro = element("p", "Get a second opinion on completed work and one evidence-backed next step. Payment follows the case’s validation checks.");
  const controls = element("div", null, "controls");
  const mode = element("select");
  mode.setAttribute("aria-label", "AI review mode");
  mode.append(new Option("Offline review", "offline"), new Option("Auto · Groq → Ollama → offline", "auto"));
  const button = element("button", "Run AI review", "button primary");
  button.type = "button";
  const notice = element("p");
  notice.setAttribute("role", "status");
  const output = element("div");
  const metrics = element("p", "", "muted");
  const providerStats = element("div");
  controls.append(mode, button);
  section.append(intro, controls, notice, output, metrics, providerStats);

  const show = review => {
    const provider = review.model ? review.provider + " · " + review.model : review.provider;
    const comparison = review.scopeAgreement === null ? "" :
      review.scopeAgreement ? "Agrees with the policy scope check." : "Differs from the policy scope check. Verify the cited evidence.";
    const trace = review.attempts.map(item => [
      item.provider, item.status.replaceAll("_", " "), item.latencyMs === undefined ? "—" : item.latencyMs + " ms",
      item.promptTokens ?? "—", item.completionTokens ?? "—"
    ]);
    const sources = review.references.flatMap(ref => {
      const evidence = data.checks.find(check => check.code === ref.check)?.evidence || [];
      const source = evidence.find(ev => ev.document === ref.document && ev.page === ref.page && ev.line === ref.line);
      return source ? [source] : [];
    });
    const card = element("div", null, "agent-result");
    card.append(element("h3", review.scopeSummary), element("p", review.nextStep));
    if (comparison) card.append(element("p", comparison));
    card.append(element("p", provider + " · " + review.latencyMs + " ms · " + review.inputGuard, "case-id"));
    if (sources.length) card.append(sourceList(sources));
    if (trace.length) card.append(simpleTable(["Provider", "Result", "Latency", "Input tokens", "Output tokens"], trace));
    output.replaceChildren(card);
  };
  const loadMetrics = async () => {
    try {
      const summary = await api("/api/agent/metrics");
      metrics.textContent = "Workspace audit · " + summary.reviews + " reviews · Automatic offline fallbacks: " + summary.offlineFallbacks;
      const providers = Object.entries(summary.providers).map(([name, item]) => [
        name, item.attempts, item.rejected, item.errors,
        item.accepted ? item.scopeMatches + " / " + item.accepted : "—",
        item.attempts ? Math.round(item.latencyMs / item.attempts) + " ms" : "—", item.reportedTokens
      ]);
      providerStats.replaceChildren();
      if (providers.length) providerStats.append(simpleTable(
        ["Provider", "Attempts", "Rejected", "Errors", "Policy agreement", "Mean latency", "Reported tokens"], providers));
    } catch (error) {
      metrics.textContent = error.message;
    }
  };
  const latest = data.audit.findLast(event => event.event === "agent_review");
  if (latest) show(latest.details);
  loadMetrics();
  button.addEventListener("click", async () => {
    button.disabled = true;
    mode.disabled = true;
    notice.textContent = "Reviewing case evidence…";
    try {
      const result = await api("/api/cases/" + data.id + "/agent", {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode: mode.value})
      });
      show(result);
      notice.textContent = "Review saved to the case audit trail.";
      data.audit = (await api("/api/cases/" + data.id)).audit;
      await loadMetrics();
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      button.disabled = false;
      mode.disabled = false;
    }
  });
  return section;
}

async function selectCase(id) {
  const data = await api("/api/cases/" + id);
  selected = id;
  updateQueue();
  renderCase(data);
}

async function run(button, working, operation) {
  button.disabled = true;
  $("wrong-file").hidden = true;
  status(working);
  try {
    const data = await operation();
    rows = await api("/api/cases");
    $("filter").value = "";
    queuePage = 0;
    selected = data.id;
    updateQueue();
    renderCase(data);
    status(data.classification + " · " + data.status);
  } catch (error) {
    if (error.code === "WRONG_FILE") {
      status("");
      $("wrong-file-reason").textContent = error.message;
      $("wrong-file").hidden = false;
      await refreshRejectedUploads();
    } else {
      status(error.message, true);
    }
  } finally {
    button.disabled = false;
  }
}

async function refreshRejectedUploads() {
  try {
    rejectedUploads = (await api("/api/intake/stats")).rejectedUploads;
  } catch {
    rejectedUploads = "—";
  }
  updateQueue();
}

$("filter").addEventListener("change", () => { queuePage = 0; updateQueue(); });

function showWorkOrders({workOrders, handwritingOCR}) {
  $("registered-orders").textContent = `${workOrders.length} work order${workOrders.length === 1 ? "" : "s"} registered`;
  $("ocr-mode").options[1].disabled = !handwritingOCR;
  if (handwritingOCR) $("ocr-hint").textContent = "Handwriting mode sends the selected synthetic files to Azure for OCR.";
}

async function uploadFiles(files, endpoint, form, attachments = []) {
  const controls = document.querySelectorAll(".intake input, .intake button, #ocr-mode, #reset-demo");
  const disabled = Array.from(controls, control => control.disabled);
  controls.forEach(control => control.disabled = true);
  $("wrong-file").hidden = true;
  $("upload-log").hidden = false;
  $("upload-log").open = true;
  $("upload-items").replaceChildren();
  const url = endpoint + "?" + new URLSearchParams({ocr:$("ocr-mode").value});
  let succeeded = 0, latestCase;
  try {
    for (const [index, file] of files.entries()) {
      status(`Processing file ${index + 1} of ${files.length} · ${file.name}`);
      try {
        const size = file.size + attachments.reduce((sum, item) => sum + item.size, 0);
        if (size > 12 * 1024 * 1024) throw new Error("The file and its supporting documents exceed 12 MiB.");
        const options = {method:"POST", body:file, headers:{"Content-Type":"application/octet-stream"}};
        if (attachments.length) {
          options.body = new FormData();
          options.body.append("invoice", file);
          for (const attachment of attachments) options.body.append("attachment", attachment);
          delete options.headers;
        }
        const result = await api(url, options);
        succeeded++;
        if (result.id) latestCase = result;
        const summary = result.id ? result.classification : `${result.workOrder} · ${result.registered ? "Registered" : "Already registered"}`;
        $("upload-items").append(element("li", `${file.name} · ${summary}`));
      } catch (error) {
        $("upload-items").append(element("li", `${file.name} · ${error.message}`, "error"));
      }
    }
    form.reset();
    if (latestCase) {
      rows = await api("/api/cases");
      $("filter").value = "";
      queuePage = 0;
      selected = latestCase.id;
      renderCase(latestCase);
      closeView();
    }
    showWorkOrders(await api("/api/intake/work-orders"));
    await refreshRejectedUploads();
    status(`${succeeded} of ${files.length} files processed. ${files.length - succeeded} failed.`, succeeded !== files.length);
  } catch (error) {
    status(error.message, true);
  } finally {
    controls.forEach((control, index) => control.disabled = disabled[index]);
  }
}

$("work-order-upload").addEventListener("submit", event => {
  event.preventDefault();
  uploadFiles(Array.from($("work-order-files").files), "/api/intake/work-orders", event.currentTarget);
});
$("upload").addEventListener("submit", event => {
  event.preventDefault();
  const files = Array.from($("file").files);
  const attachments = Array.from($("attachments").files);
  if (attachments.length && (files.length !== 1 || attachments.length > 3)) {
    return status("Choose one invoice to add up to three supporting files.", true);
  }
  uploadFiles(files, "/api/intake/invoices", event.currentTarget, attachments);
});

Promise.all([api("/api/cases"), api("/api/scenarios"), api("/api/intake/work-orders")]).then(([cases, scenes, orders]) => {
  rows = cases;
  updateQueue();
  refreshRejectedUploads();
  showWorkOrders(orders);
  for (const scene of scenes) {
    const button = element("button", null, "scenario");
    button.type = "button";
    button.append(element("strong",scene.name), element("span",scene.detail),element("b","›"));
    button.addEventListener("click", () => run(button,"Running " + scene.name.toLowerCase() + "…",
      () => api("/api/demo/" + scene.id,{method:"POST"})));
    $("scenarios").append(button);
  }
}).catch(error => status(error.message, true));


/* ---------- Dashboard ---------- */
function barChart(title, entries, tones) {
  const box = element("div", null, "chart"), max = Math.max(1, ...entries.map(e => e[1]));
  box.append(element("h3", title));
  for (const [label, count] of entries) {
    const row = element("div", null, "bar-row"), track = element("div", null, "bar-track"), fill = element("div", null, "bar-fill " + (tones[label] || "neutral"));
    fill.style.width = (count ? Math.max(3, count / max * 100) : 0) + "%";
    track.append(fill);
    row.append(element("span", label, "bar-label"), track, element("b", count));
    box.append(row);
  }
  return box;
}

function renderDashboard() {
  const total = rows.length, paid = rows.filter(r => r.status === "SAP submitted").length;
  const open = rows.filter(r => ["Review queued", "Correction requested"].includes(r.status)).length;
  const human = rows.reduce((sum, r) => sum + (r.humanActions || 0), 0);
  const kpis = [[total ? Math.round(paid / total * 100) + "%" : "—", "Straight-through rate"],
                [open, "In exception queue"], [human, "Human reviewer actions"]];
  const strip = element("div", null, "kpis");
  for (const [value, label] of kpis) { const k = element("div", null, "kpi"); k.append(element("strong", value), element("span", label)); strip.append(k); }
  const count = (key, values) => values.map(v => [v, rows.filter(r => r[key] === v).length]);
  const tones = { "Authorised":"good", "Dispute":"bad", "Work not done":"neutral", "Need Review":"warn",
    "SAP submitted":"good", "Review queued":"warn", "Correction requested":"warn", "Rejected":"bad", "Superseded":"neutral" };
  const charts = element("div", null, "charts");
  charts.append(barChart("Decisions", count("classification", ["Authorised", "Work not done", "Dispute", "Need Review"]), tones),
                barChart("Case status", count("status", ["SAP submitted", "Review queued", "Correction requested", "Rejected", "Superseded"]), tones));
  const panel = element("div", null, "panel");
  const head = element("div", null, "section-top"); head.append(element("h2", "Dashboard"));
  panel.append(head, strip, total ? charts : element("div", "No cases yet. Run a demo scenario to see the dashboard.", "empty"));
  $("dashboard").replaceChildren(panel);
}

/* ---------- Audit timeline ---------- */
function shortTime(iso) { const d = new Date(iso); return isNaN(d) ? String(iso) : d.toLocaleString(); }

function describeEvent(e) {
  const d = e.details || {};
  switch (e.event) {
    case "agent_review": return ["AI review", d.provider + " · " + d.scopeSummary, "system"];
    case "received": return ["Invoice received", "Document fingerprint " + String(d.sha256 || "").slice(0, 12) + "… read by " + ((d.methods || []).join(" + ") || "unknown method"), "system"];
    case "validated": {
      const c = d.checks || [], n = s => c.filter(x => x.status === s).length;
      return ["Validation complete: " + d.classification, n("PASS") + " passed, " + n("REVIEW") + " need review, " + n("FAIL") + " failed. " + (d.rationale || ""), "system"];
    }
    case "policy_approved": return ["Approval policy applied", "Policy " + (d.policy || "") + " allowed automatic progress.", "system"];
    case "mock_sap_accepted": { const p = (d.receipt || {}).payload || {};
      return ["Mock SAP accepted payment request", (p.paymentRequestId || "") + (p.payment ? " for " + p.payment.paymentAmount + " " + p.currency : ""), "system"]; }
    case "mock_email_sent": { const m = d.mail || {};
      return ["Exception email sent to mock mailbox", "To " + (m.to || "") + " (" + (m.role || "") + "). Subject: " + (m.subject || ""), "system"]; }
    case "request_correction": return ["Human: correction requested", "Reviewer " + (d.reviewer || "") + ". Note: " + (d.note || ""), "human"];
    case "reject": return ["Human: case rejected", "Reviewer " + (d.reviewer || "") + ". Note: " + (d.note || ""), "human"];
    case "human_correction": return ["Human: corrected invoice submitted", "Reviewer " + (d.reviewer || "") + ". Note: " + (d.note || "") + (d.originalCaseId ? " (replaces " + d.originalCaseId + ")" : ""), "human"];
    case "corrected_evidence_submitted": return ["Human: corrected evidence received", "Reviewer " + (d.reviewer || "") + ". Revalidation started.", "human"];
    default: return [e.event, "", "system"];
  }
}

function timelinePanel(events) {
  const list = element("ol", null, "timeline");
  for (const e of events) {
    const [title, text, actor] = describeEvent(e);
    const item = element("li", null, "tl-item " + actor), head = element("div", null, "tl-head");
    head.append(element("strong", title), element("span", actor === "human" ? "Human action" : "Automated", "badge " + (actor === "human" ? "warn" : "neutral")));
    const raw = element("details"); raw.append(element("summary", "Raw event"), element("pre", JSON.stringify(e.details, null, 2)));
    item.append(element("time", shortTime(e.at)), head, element("p", text), raw);
    list.append(item);
  }
  return list;
}

/* ---------- Detail views: results table, mailbox, SAP receipts ---------- */
function simpleTable(headers, rowsData) {
  const wrap = element("div"), grid = table(headers);
  wrap.style.overflowX = "auto";
  for (const cells of rowsData) {
    const tr = grid.body.insertRow();
    for (const cell of cells) {
      const td = tr.insertCell();
      if (cell instanceof Node) td.append(cell); else td.textContent = cell;
    }
  }
  wrap.append(grid.node);
  return wrap;
}

function jsonDetails(label, value) {
  const d = element("details"); d.append(element("summary", label), element("pre", JSON.stringify(value, null, 2))); return d;
}

const views = {
  results: {
    wait: "Loading upload results…",
    load: () => api("/api/intake/results.json"),
    render(data) {
      const box = element("div"), top = element("div", null, "section-top");
      top.append(element("h2", "Upload results · " + data.length + " invoice cases"));
      const links = element("div");
      for (const [label, href] of [["Download Excel", "/api/intake/outcome.xlsx"], ["Download Excel + payment JSONs", "/api/intake/outcome.zip"]]) {
        const a = element("a", label, "rerun"); a.href = href; a.style.marginLeft = "14px"; links.append(a);
      }
      top.append(links);
      box.append(top, simpleTable(["WO#", "Description", "Completion notes", "Classification", "Rationale", "Payment request (JSON)"],
        data.map(r => [r.workOrder, r.description, r.completionNotes, badge(r.classification), r.rationale,
          r.payment ? jsonDetails(r.payment.paymentRequestId, r.payment) : "—"])));
      return box;
    }
  },
  mailbox: {
    wait: "Loading mailbox…",
    load: () => api("/mock/mailbox"),
    render(data) {
      const box = element("div"), top = element("div", null, "section-top");
      top.append(element("h2", "Mock mailbox: " + data.length + " exception email" + (data.length === 1 ? "" : "s")));
      box.append(top);
      if (!data.length) { box.append(element("div", "No exception emails yet. Run a demo scenario such as Missing invoice information.", "empty")); return box; }
      box.append(simpleTable(["Sent", "Case", "To", "Role", "Subject", "Message", "State"],
        data.map(m => [shortTime(m.createdAt), m.caseId, m.to, m.role, m.subject, jsonDetails("Read message", m.body), m.state])));
      return box;
    }
  },
  sap: {
    wait: "Loading SAP receipts…",
    load: () => api("/mock/sap/payment-requests"),
    render(data) {
      const box = element("div"), top = element("div", null, "section-top");
      top.append(element("h2", "Mock SAP receipts: " + data.length));
      box.append(top);
      if (!data.length) { box.append(element("div", "No payment requests yet. Run Straight-through approval to create one.", "empty")); return box; }
      box.append(simpleTable(["Created", "Case", "Payment ID", "Vendor", "Invoice", "Amount", "Status", "Payload"],
        data.map(r => { const p = r.payload || {};
          return [shortTime(r.createdAt), r.caseId, p.paymentRequestId, p.vendor ? p.vendor.vendorName : "", p.invoice ? p.invoice.invoiceNumber : "",
            p.payment ? p.payment.paymentAmount + " " + p.currency : "", r.status, jsonDetails("View JSON", p)]; })));
      return box;
    }
  }
};
let activeView = null;

function closeView() {
  $("results").hidden = true; activeView = null;
  document.querySelectorAll("[data-view]").forEach(b => b.setAttribute("aria-pressed", "false"));
}

document.querySelectorAll("[data-view]").forEach(button => button.addEventListener("click", () => {
  const key = button.dataset.view, view = views[key];
  if (activeView === key) return closeView();
  const buttons = document.querySelectorAll("[data-view]"), label = button.textContent;
  buttons.forEach(b => b.disabled = true); button.textContent = view.wait;
  view.load().then(data => {
    $("results").replaceChildren(view.render(data));
    $("results").hidden = false; activeView = key;
    buttons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
    $("results").scrollIntoView({behavior: "smooth", block: "start"});
  }).catch(e => status(e.message, true)).finally(() => { buttons.forEach(b => b.disabled = false); button.textContent = label; });
}));

/* ---------- Reset demo ---------- */
$("reset-demo").addEventListener("click", async () => {
  if (!window.confirm("Clear demo cases and their mock emails, SAP receipts and audit events?")) return;
  const button = $("reset-demo");
  button.disabled = true;
  try {
    await api("/api/reset", {method:"POST"});
    rows = await api("/api/cases"); selected = null; queuePage = 0;
    $("filter").value = "";
    $("case").hidden = true; $("case").replaceChildren();
    closeView();
    updateQueue();
    status("Demo data cleared. You can start again.");
  } catch (error) {
    status(error.message, true);
  } finally {
    button.disabled = false;
  }
});
