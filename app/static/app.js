"use strict";
// Uploaded content is data: everything is inserted as text nodes, never as HTML.
const root = document.getElementById("app");
const viewer = document.getElementById("viewer");
let me = null;
let workspaces = [];
let view = 0;          // bumps on every navigation; late responses for an old client are dropped
let pollTimer = null;

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else if (value !== false && value != null) el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child != null && child !== false) el.append(child);
  return el;
}

async function api(path, { method = "GET", json, form } = {}) {
  const headers = { "X-Requested-With": "practice-desk" };
  if (json) headers["Content-Type"] = "application/json";
  const response = await fetch("/api" + path, { method, headers, body: json ? JSON.stringify(json) : form });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map(d => `${d.loc.at(-1)}: ${d.msg}`).join("; ") : data.detail;
    throw Object.assign(new Error(detail || `Request failed (${response.status})`), { status: response.status });
  }
  return data;
}

function formView(fields, label, submit) {
  const error = h("p", { class: "error" });
  const form = h("form", { class: "stack" },
    fields.map(([name, text, type]) => h("input", { name, placeholder: text, type: type || "text", required: true })),
    h("button", {}, label), error);
  form.addEventListener("submit", async e => {
    e.preventDefault();
    error.textContent = "";
    try { await submit(Object.fromEntries(new FormData(form)), form); }
    catch (err) { error.textContent = err.message; }
  });
  return form;
}

function signedOut() {
  const enter = path => async values => { await api(path, { method: "POST", json: values }); location.hash = ""; start(); };
  root.replaceChildren(h("main", { class: "narrow" },
    h("h1", {}, "Practice Desk"),
    h("div", { class: "card" }, h("h2", {}, "Sign in"),
      formView([["email", "Email", "email"], ["password", "Password", "password"]], "Sign in", enter("/login"))),
    h("div", { class: "card" }, h("h2", {}, "Create a new practice"),
      formView([["firm_name", "Practice name"], ["name", "Your name"], ["email", "Email", "email"],
                ["password", "Password (8+ characters)", "password"]], "Sign up", enter("/signup")))));
}

async function inviteView(token) {
  let info;
  try { info = await api(`/invites/${encodeURIComponent(token)}`); }
  catch (err) { root.replaceChildren(h("main", { class: "narrow" }, h("p", { class: "error" }, err.message),
    h("a", { href: "#" }, "Go to sign in"))); return; }
  root.replaceChildren(h("main", { class: "narrow" }, h("div", { class: "card" },
    h("h2", {}, `Join ${info.firm_name}`), h("p", {}, `${info.email} as ${info.role}`),
    formView([["name", "Your name"], ["password", "Choose a password (8+ characters)", "password"]], "Accept invite",
      async values => {
        await api("/invites/accept", { method: "POST", json: { ...values, token } });
        location.hash = ""; me = null; start();
      }))));
}

async function start() {
  clearTimeout(pollTimer);
  view++;
  const [, part, arg, extra] = location.hash.split("/");
  if (part === "invite") return inviteView(arg);
  try { me = await api("/me"); } catch { return signedOut(); }
  workspaces = await api("/workspaces");
  const admin = me.role === "owner" || me.role === "admin";
  const current = workspaces.find(w => w.id === arg) || workspaces[0];
  const tab = part === "team" && admin ? "team" : (extra || "documents");
  if (viewer.open) viewer.close();

  const switcher = h("select", { "aria-label": "Active client", onchange: e => { location.hash = `#/w/${e.target.value}/${tab === "team" ? "documents" : tab}`; } },
    workspaces.map(w => h("option", { value: w.id, selected: current && w.id === current.id }, w.name)));
  const link = (name, text, href) => h("a", { href, class: tab === name ? "active" : "" }, text);
  const main = h("main", {},
    h("nav", {},
      current && link("documents", "Documents", `#/w/${current.id}/documents`),
      current && link("ask", "Ask", `#/w/${current.id}/ask`),
      admin && link("team", "Team & clients", "#/team")));
  root.replaceChildren(h("header", {},
    h("span", { class: "firm" }, me.firm_name),
    current ? h("label", {}, "Client: ", switcher) : h("span", {}, "No client workspace"),
    h("span", { class: "who" }, `${me.name} (${me.role}) `,
      h("button", { class: "ghost", onclick: async () => { await api("/logout", { method: "POST" }); location.hash = ""; start(); } }, "Sign out"))),
    main);

  const body = h("div", {});
  main.append(body);
  if (tab === "team") return teamView(body);
  if (!current) {
    body.append(h("div", { class: "card" }, admin ? "Create your first client workspace under Team & clients."
      : "You have not been assigned a client yet. Ask a firm admin."));
    return;
  }
  (tab === "ask" ? askView : documentsView)(body, current);
}

const badge = status => h("span", { class: `badge ${status}` }, status);

function showEvidence(ws, cite) {
  const bbox = (cite.bbox || []).join(",");
  viewer.replaceChildren(
    h("div", { class: "row" }, h("strong", { class: "grow" }, `${cite.filename} · page ${cite.page}`),
      h("a", { href: `/api/workspaces/${ws.id}/documents/${cite.document_id}/file#page=${cite.page}`, target: "_blank", rel: "noopener" }, "Open original"),
      h("button", { class: "ghost", onclick: () => viewer.close() }, "Close")),
    cite.quote && h("blockquote", {}, cite.quote),
    cite.section && h("p", { class: "muted" }, `Section: ${cite.section}`),
    cite.context && h("p", { class: "muted" }, cite.context),
    h("img", { alt: "Source page with the cited region highlighted",
      src: `/api/workspaces/${ws.id}/documents/${cite.document_id}/pages/${cite.page}/image?bbox=${bbox}` }));
  if (!viewer.open) viewer.showModal();
}

function documentsView(body, ws) {
  const mine = view;
  const list = h("div", { class: "card" }, "Loading…");
  const inspect = h("div", {});
  const result = h("div", {});
  const input = h("input", { type: "file", multiple: true, required: true, accept: ".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg" });
  const fault = h("select", { "aria-label": "Simulate failure" },
    h("option", { value: "" }, "No simulated failure"),
    h("option", { value: "extraction" }, "Simulate one transient error in extraction"),
    h("option", { value: "indexing" }, "Simulate one transient error in indexing"));
  const faultRow = h("span", { hidden: true }, fault);
  const button = h("button", {}, "Upload");
  const form = h("form", { class: "card" }, h("h2", {}, `Upload for ${ws.name}`),
    h("div", { class: "row" }, input, faultRow, button),
    h("p", { class: "muted" }, "PDF, PNG or JPEG up to 20 MB and 100 pages; up to 50 PDFs and 50 images per client."), result);
  form.addEventListener("submit", async e => {
    e.preventDefault();
    button.disabled = true;
    const data = new FormData();
    for (const file of input.files) data.append("files", file);
    data.append("simulate_fault", fault.value);
    try {
      const reply = await api(`/workspaces/${ws.id}/documents`, { method: "POST", form: data });
      result.replaceChildren(...reply.results.map(r => h("div", { class: r.rejected ? "error" : "" },
        `${r.filename}: ` + (r.rejected ? `rejected: ${r.rejected}` : r.duplicate
          ? `same bytes already uploaded (${r.status}); nothing new created` : `accepted, ID ${r.document_id}`))));
      form.reset();
      refresh();
    } catch (err) { result.replaceChildren(h("p", { class: "error" }, err.message)); }
    button.disabled = false;
  });

  async function refresh() {
    clearTimeout(pollTimer);
    let data;
    try { data = await api(`/workspaces/${ws.id}/documents`); }
    catch (err) { if (mine === view) list.textContent = err.message; return; }
    if (mine !== view) return;
    faultRow.hidden = !data.demo_faults;
    const rows = data.documents.map(d => h("tr", {},
      h("td", {}, d.filename, h("div", { class: "muted" }, `${d.id} · sha256 ${d.sha256.slice(0, 12)}`)),
      h("td", {}, badge(d.status), d.status === "processing" && h("div", { class: "muted" }, d.stage),
        d.status === "failed" && h("div", { class: "error" }, `${d.failed_stage} failed after ${d.attempts} attempt(s): ${d.error}`),
        d.status === "queued" && d.error && h("div", { class: "muted" }, `will retry: ${d.error}`)),
      h("td", {}, d.doc_type || ""), h("td", {}, d.page_count || ""),
      h("td", {},
        h("button", { class: "ghost", onclick: () => inspectDocument(inspect, ws, d.id) }, "Inspect"), " ",
        d.status === "failed" && h("button", { onclick: async () => {
          await api(`/workspaces/${ws.id}/documents/${d.id}/retry`, { method: "POST" }); refresh(); } }, "Retry"))));
    list.replaceChildren(h("h2", {}, `${ws.name}: documents (${data.documents.length})`),
      rows.length ? h("table", {}, h("tr", {}, ["File", "Status", "Type", "Pages", ""].map(t => h("th", {}, t))), rows)
        : h("p", { class: "muted" }, "No documents yet."));
    if (data.documents.some(d => d.status === "queued" || d.status === "processing")) pollTimer = setTimeout(refresh, 2500);
  }

  body.append(form, list, inspect);
  refresh();
}

async function inspectDocument(target, ws, id) {
  const mine = view;
  target.replaceChildren(h("div", { class: "card" }, "Loading…"));
  const base = `/workspaces/${ws.id}/documents/${id}`;
  let doc;
  try { doc = await api(`${base}/extraction`); }
  catch (err) { target.replaceChildren(h("div", { class: "card error" }, err.message)); return; }
  if (mine !== view) return;

  const data = doc.data || {};
  const show = source => source && showEvidence(ws, { document_id: id, filename: doc.filename, page: source.page, bbox: source.bbox, quote: source.anchor });
  const sourced = (source, cells) => h("tr", { class: source ? "click" : "", onclick: () => show(source) }, cells.map(c => h("td", {}, c)));
  const table = (heads, rows) => h("table", {}, h("tr", {}, heads.map(t => h("th", {}, t))), rows);
  const missing = () => h("span", { class: "muted" }, "not found");

  const order = ["vendor", "invoice_number", "date", "currency", "subtotal", "tax_total", "other_charges", "total"];
  const fields = (data.fields ? order : []).map(name => [name, data.fields[name]]).map(([name, f]) =>
    sourced(f && f.source, [name, f ? f.value : missing(), f ? (f.verified ? "matches source" : "please verify") : "", f && f.source ? `p.${f.source.page}` : ""]));
  const parties = (data.parties || []).map(p =>
    sourced(p.source, [p.role, p.name, p.gstin || missing(), p.source ? `p.${p.source.page}` : ""]));
  const items = (data.line_items || []).map(i => sourced(i.source,
    [i.description, [i.quantity, i.unit].filter(Boolean).join(" ") || "–", i.unit_price ?? "–", i.amount ?? "–", `p.${i.source.page}`]));
  const register = data.register_rows || [];
  const registerKeys = register.length ? Object.keys(register[0].values) : [];

  const image = h("img", { alt: "Source page" });
  const lines = h("ul", { class: "lines" });
  const pageSelect = h("select", {}, doc.pages.map(p => h("option", { value: p.page_no }, `Page ${p.page_no} (${p.method})`)));
  const openPage = () => {
    const page = doc.pages.find(p => p.page_no === Number(pageSelect.value));
    if (!page) return;
    const url = `/api${base}/pages/${page.page_no}/image`;
    image.src = url;
    lines.replaceChildren(...page.lines.map(l => h("li", { class: `click ${l.kind}`, title: "Highlight on page",
      onclick: () => { image.src = `${url}?bbox=${l.bbox.join(",")}`; } },
      l.text, l.confidence === "low" ? h("span", { class: "badge failed" }, "review") : null)));
  };
  pageSelect.addEventListener("change", openPage);

  target.replaceChildren(h("div", { class: "card" },
    h("div", { class: "row" }, h("h2", { class: "grow" }, `${doc.filename} · ${data.doc_type || doc.status}`),
      h("a", { href: `/api${base}/export.json` }, "Export JSON"),
      h("a", { href: `/api${base}/file`, target: "_blank", rel: "noopener" }, "Original file")),
    !doc.complete && h("div", { class: "warn" }, "This document is not Ready; the output below may be incomplete."),
    doc.warnings.map(w => h("div", { class: "warn", onclick: () => show(w.source) },
      `${w.code}: ${w.message}${w.source ? ` (p.${w.source.page})` : ""}`)),
    fields.length ? [h("h3", {}, "Header fields"), table(["Field", "Value", "Check", "Page"], fields)] : null,
    parties.length ? [h("h3", {}, "Parties"), table(["Role", "Name", "GSTIN", "Page"], parties)] : null,
    items.length ? [h("h3", {}, `Line items (${items.length})`), table(["Description", "Quantity", "Unit price", "Amount", "Page"], items)] : null,
    register.length ? [h("h3", {}, `Register rows (${register.length})`), table([...registerKeys, "page"],
      register.map(r => sourced(r.source, [...registerKeys.map(k => r.values[k] ?? "–"), r.source.page])))] : null,
    h("h3", {}, "Page transcription in reading order"),
    h("div", { class: "row" }, pageSelect, h("span", { class: "muted" }, "Select a line or row to highlight it.")),
    h("div", { class: "split" }, lines, h("div", {}, image))));
  openPage();
  target.scrollIntoView({ behavior: "smooth" });
}

async function askView(body, ws) {
  const mine = view;
  const scope = h("select", { "aria-label": "Search scope" }, h("option", { value: "" }, "All ready documents"));
  const question = h("input", { class: "grow", placeholder: `Ask about ${ws.name}'s documents`, required: true, minlength: 3, maxlength: 600 });
  const button = h("button", {}, "Ask");
  const log = h("div", {});
  const form = h("form", { class: "card row" }, scope, question, button);
  const entry = r => h("div", { class: "card" },
    h("strong", {}, r.question),
    h("p", {}, r.answer),
    r.conflicts && h("div", { class: "warn" }, `Passages differ: ${r.conflicts}`),
    r.notice === "keyword_search_only" && h("div", { class: "warn" }, "Semantic search was unavailable; keyword ranking only."),
    r.documents_still_processing ? h("div", { class: "muted" }, `${r.documents_still_processing} document(s) still processing are not covered.`) : null,
    r.citations.map((c, i) => h("blockquote", {},
      h("a", { href: "#", onclick: e => { e.preventDefault(); showEvidence(ws, c); } }, `[${i + 1}] ${c.filename}, page ${c.page}`),
      c.section ? h("span", { class: "muted" }, ` · ${c.section}`) : null,
      h("div", {}, `“${c.quote}”`),
      c.context !== c.passage && h("div", { class: "muted" }, c.context))),
    h("div", { class: "muted" }, h("span", { class: `badge ${r.cache}` }, `retrieval cache ${r.cache}`),
      ` index v${r.index_version} · evidence assembled in ${r.retrieval_ms} ms`));
  form.addEventListener("submit", async e => {
    e.preventDefault();
    button.disabled = true;
    try {
      const reply = await api(`/workspaces/${ws.id}/ask`, { method: "POST", json: { question: question.value, document_id: scope.value || null } });
      if (mine !== view) return;
      log.prepend(entry(reply));
      question.value = "";
    } catch (err) { log.prepend(h("div", { class: "card error" }, err.message)); }
    button.disabled = false;
  });
  body.append(form, log);
  const [docs, history] = await Promise.all([api(`/workspaces/${ws.id}/documents`), api(`/workspaces/${ws.id}/chat`)]);
  if (mine !== view) return;
  scope.append(...docs.documents.filter(d => d.status === "ready").map(d => h("option", { value: d.id }, d.filename)));
  for (const item of history) log.prepend(entry(item.response));
}

async function teamView(body) {
  const mine = view;
  const [members, ops] = await Promise.all([api("/members"), api("/ops")]);
  if (mine !== view) return;
  const link = h("p", {});
  const email = h("input", { type: "email", placeholder: "Email", required: true });
  const role = h("select", {}, ["accountant", "client", ...(me.role === "owner" ? ["admin"] : [])].map(r => h("option", { value: r }, r)));
  const client = h("select", {}, h("option", { value: "" }, "No client yet"), workspaces.map(w => h("option", { value: w.id }, w.name)));
  const invite = h("form", { class: "card" }, h("h2", {}, "Invite a person"),
    h("div", { class: "row" }, email, role, client, h("button", {}, "Create invite link")), link);
  invite.addEventListener("submit", async e => {
    e.preventDefault();
    try {
      const reply = await api("/invites", { method: "POST", json: { email: email.value, role: role.value, workspace_id: client.value || null } });
      link.replaceChildren("Send this single-use link (valid 7 days): ", h("code", {}, location.origin + reply.invite_path));
    } catch (err) { link.replaceChildren(h("span", { class: "error" }, err.message)); }
  });

  body.append(
    h("div", { class: "card" }, h("h2", {}, "New client workspace"),
      formView([["name", "Client name"]], "Create", async values => { await api("/workspaces", { method: "POST", json: values }); start(); })),
    invite,
    h("div", { class: "card" }, h("h2", {}, "Members and client assignments"),
      h("table", {}, h("tr", {}, h("th", {}, "Person"), h("th", {}, "Role"), h("th", {}, "Assigned clients")),
        members.map(m => h("tr", {}, h("td", {}, m.name, h("div", { class: "muted" }, m.email)), h("td", {}, m.role),
          h("td", {}, m.role === "owner" || m.role === "admin" ? "all clients" : workspaces.map(w =>
            h("label", {}, h("input", { type: "checkbox", checked: m.workspace_ids.includes(w.id), onchange: async e => {
              try { await api(`/workspaces/${w.id}/assignments/${m.id}`, { method: e.target.checked ? "PUT" : "DELETE" }); }
              catch (err) { alert(err.message); e.target.checked = !e.target.checked; }
            } }), ` ${w.name}  `))))))),
    h("div", { class: "card" }, h("h2", {}, "Processing backlog (this firm)"),
      h("p", {}, `Queued ${ops.queued} · running ${ops.running} · failed ${ops.failed} · oldest queued ${ops.oldest_queued_seconds}s`)));
}

window.addEventListener("hashchange", start);
start();
