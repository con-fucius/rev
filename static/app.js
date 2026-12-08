"use strict";
const $ = (id) => document.getElementById(id);
function appearance() {
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const theme = $("theme"), size = $("text-size");
  try {
    const savedTheme = localStorage.getItem("revenue:theme");
    const savedSize = localStorage.getItem("revenue:text-size");
    if (["system", "light", "dark"].includes(savedTheme)) theme.value = savedTheme;
    if (["100", "115", "130", "150", "200"].includes(savedSize)) size.value = savedSize;
  } catch { /* Browser storage is optional for presentation preferences. */ }
  function apply() {
    document.documentElement.dataset.theme = theme.value === "system" ? (system.matches ? "dark" : "light") : theme.value;
    document.documentElement.dataset.textSize = size.value;
  }
  function save() {
    apply();
    try {
      localStorage.setItem("revenue:theme", theme.value);
      localStorage.setItem("revenue:text-size", size.value);
    } catch { /* The selected appearance still applies for this page. */ }
  }
  theme.addEventListener("change", save);
  size.addEventListener("change", save);
  system.addEventListener("change", apply);
  apply();
}
appearance();
new ResizeObserver(() => {
  const thread = $("thread");
  thread.parentElement.style.setProperty("--thread-gutter", `${thread.offsetWidth - thread.clientWidth}px`);
}).observe($("thread"));
let session = null, conversationId = null, busy = false, source = null, reconnects = 0, viewRequest = 0;
let renderedChat = null, renderedRun = null;
let serviceTimer = null, checkingService = false;
let developmentLogin = false;
const canQuery = () => ["synthetic_development","qualified_internal"].includes(session?.query_execution);
function availability() {
  const enabled = canQuery();
  $("send").disabled = busy || !enabled; $("message").disabled = busy || !enabled;
  for (const control of $("thread").querySelectorAll("[data-clarification]")) {
    control.disabled = !enabled || control.closest(".turn").dataset.submitting === "true";
  }
  $("connection").textContent = busy ? "This conversation has an active or unresolved request" : enabled ? "" :
    session?.query_status === "checking" ? "Checking query services. Saved work remains available." :
    "New queries are unavailable. Saved work remains available.";
}
async function checkService() {
  if (!session || document.hidden || checkingService) return;
  checkingService = true;
  try {
    const current = session, value = await api("/api/session");
    if (session !== current) return;
    if (value.subject !== current.subject) { location.reload(); return; }
    Object.assign(session, {query_execution:value.query_execution,query_status:value.query_status,content_admin:value.content_admin});
    $("admin-link").hidden = !session.content_admin;
    availability();
  } catch {
    if (session) { session.query_execution = "unqualified"; session.query_status = "unavailable"; availability(); }
  } finally { checkingService = false; }
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkService(); });
function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function error(message) { $("error").textContent = message; $("error").hidden = !message; }
async function clarify(run, answer, node) {
  if (node.dataset.submitting === "true" || !canQuery()) return;
  const chatId = conversationId;
  node.dataset.submitting = "true"; availability();
  try {
    await api(`/api/runs/${run.id}/clarification`, {method:"POST", body:JSON.stringify({clarification_id:run.clarification.id, revision:run.revision, answer})});
    if (conversationId === chatId) await openConversation(chatId);
  } catch(e) { error(e.message); }
  finally { delete node.dataset.submitting; availability(); }
}
async function api(path, options = {}) {
  const identity = session;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(path, {...options, credentials: "same-origin", signal: controller.signal,
      headers: {"Content-Type": "application/json", ...(session ? {"X-CSRF-Token": session.csrf} : {}), ...(options.headers || {})}});
    const data = await response.json();
    if (session !== identity) throw new Error("Session changed. Reopen the conversation.");
    if (!response.ok) {
      if (response.status === 401 || data.error === "identity_not_authorized") signedOut();
      throw Object.assign(new Error(`${data.error || "Request failed"}. ${data.next_action || ""} Support: ${data.support_reference || "unavailable"}`), {status:response.status});
    }
    return data;
  } finally { clearTimeout(timer); }
}
function storageKey(suffix) { return `revenue:${session.subject}:${suffix}`; }
function pendingKey(id) { return storageKey(`pending:${id}`); }
function pendingFor(id) { return JSON.parse(sessionStorage.getItem(pendingKey(id)) || "null"); }
function unavailableChat(id) {
  const pending = pendingFor(id);
  if (pending) $("message").value = pending.message;
  sessionStorage.removeItem(pendingKey(id));
  if (conversationId === id) {
    conversationId = null; localStorage.removeItem(storageKey("conversation")); render([]);
  }
  return "That chat is no longer available. Your question is kept as a draft; send it to start a new chat.";
}
function signedOut() {
  clearInterval(serviceTimer); serviceTimer = null;
  session = null; conversationId = null; busy = false;
  pages.clear(); viewRequest++;
  if (source) source.close(); source = null;
  $("identity").textContent = "Signed out"; $("login-panel").hidden = false;
  $("login").hidden = !developmentLogin; $("company-sign-in").hidden = developmentLogin;
  $("login-panel").querySelector("h2").textContent = developmentLogin ? "Local development sign-in" : "Company sign-in required";
  $("login-panel").querySelector("p").textContent = developmentLogin ? "Use your local development sign-in key. Available only on this computer." : "Open this application through your company's authenticated access. Contact platform support if access remains unavailable.";
  $("logout").hidden = true; $("new-chat").disabled = true;
  $("admin-link").hidden = true;
  $("message").disabled = true; $("send").disabled = true;
  $("message").value = "";
  $("conversations").replaceChildren(); $("thread").replaceChildren();
  $("connection").textContent = "Sign in to begin";
}
async function sidebar() {
  const chats = await api("/api/conversations");
  $("conversations").replaceChildren(...chats.map(chat => {
    const button = element("button", chat.title);
    button.setAttribute("aria-current", String(chat.id === conversationId));
    button.onclick = () => openConversation(chat.id).catch(e => error(e.message));
    return button;
  }));
}
function table(result) {
  const wrap = element("div", undefined, "table-scroll"), node = element("table");
  const head = element("thead"), hr = element("tr");
  const labels = {revenue_date: "Date", net_revenue: "Net revenue (KES)"};
  for (const [index, column] of result.columns.entries()) { const unit = result.column_units?.[index] === "percent" ? "%" : result.column_units?.[index]; const name = result.column_labels?.[index] || labels[column] || column; const cell = element("th", name + (unit && !name.includes(unit) ? ` (${unit})` : "")); cell.scope = "col"; hr.append(cell); }
  head.append(hr); node.append(head);
  const body = element("tbody");
  for (const row of result.rows) { const tr = element("tr"); for (const [index, value] of row.entries()) {
    let text = value === null ? (result.column_units?.[index] === "percent" ? "Not defined" : "Missing") : String(value);
    if (result.column_types[index] === "decimal" && value !== null && /^-?[0-9]+(?:\.[0-9]+)?$/.test(text)) {
      const parts = text.split(".");
      text = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (parts[1]?.replace(/0+$/, "") ? "." + parts[1].replace(/0+$/, "") : "");
    }
    tr.append(element("td", text, result.column_types[index] === "decimal" ? "numeric" : ""));
  } body.append(tr); }
  node.append(body); wrap.append(node); return wrap;
}
const pages = new Map();
function savedResult(run) {
  if (run.results?.length > 1 && run.result_index === undefined) {
    const section = element("section"), label = element("label", "Saved analysis", "analysis-selection"), select = element("select"), content = element("div");
    select.setAttribute("aria-label", "Saved analysis");
    run.results.forEach((result, index) => {const option = element("option", `Analysis ${index + 1} · ${result.period}`); option.value = String(index); select.append(option);});
    select.value = String(pages.get(run.id + ":selection") ?? run.results.length - 1);
    function show() {const index = Number(select.value); pages.set(run.id + ":selection", index); content.replaceChildren(savedResult({...run, result_index: index, result: run.results[index]}));}
    select.onchange = show; label.append(select); section.append(label, content); show(); return section;
  }
  const index = run.result_index ?? 0, pageKey = `${run.id}:${index}`;
  const section = element("section"), rows = element("div"), controls = element("div", undefined, "pagination");
  const state = pages.get(pageKey) || {offset: 0, limit: 10}; pages.set(pageKey, state);
  const previous = element("button", "Previous"), next = element("button", "Next"), label = element("span");
  const select = element("select"); select.setAttribute("aria-label", "Rows per page");
  for (const size of [10, 30, 100]) { const option = element("option", `${size} rows`); option.value = String(size); select.append(option); }
  select.value = String(state.limit);
  async function load() {
    previous.disabled = next.disabled = select.disabled = true;
    try {
      const data = await api(`/api/runs/${run.id}/result?offset=${state.offset}&limit=${state.limit}&analysis=${index}`);
      controls.hidden = data.total_rows <= 10;
      rows.replaceChildren(table(data));
      label.textContent = data.total_rows ? `${state.offset + 1}–${Math.min(state.offset + data.rows.length, data.total_rows)} of ${data.total_rows}` : "No observed rows";
      previous.disabled = state.offset === 0; next.disabled = state.offset + state.limit >= data.total_rows;
      select.disabled = false;
    } catch(e) {
      rows.replaceChildren(element("p", e.message));
      const retry = element("button", "Reload saved rows"); retry.onclick = load; rows.append(retry);
    }
  }
  previous.onclick = () => { state.offset = Math.max(0, state.offset - state.limit); load(); };
  next.onclick = () => { state.offset += state.limit; load(); };
  select.onchange = () => { state.limit = Number(select.value); state.offset = 0; load(); };
  controls.append(previous, label, next, select); section.append(rows, controls); load();
  if (run.result.complete && run.result.total_rows >= 3 && run.result.columns.includes("revenue_date") && run.result.columns.includes("net_revenue")) {
    const show = element("button", "Show daily trend"), plot = element("div");
    show.onclick = async () => {
      if (plot.childElementCount) { plot.replaceChildren(); show.textContent = "Show daily trend"; return; }
      show.disabled = true;
      try { const data = await api(`/api/runs/${run.id}/daily-series?analysis=${index}`); plot.append(dailyChart(data)); show.textContent = "Hide daily trend"; }
      catch(e) { error(e.message); } finally { show.disabled = false; }
    };
    const chartControls = element("div", undefined, "chart-controls");
    chartControls.append(show); section.append(chartControls, plot);
  } else if ((run.result.complete || run.result.observed) && run.result.total_rows >= 2 && run.result.total_rows <= 100 &&
      run.result.column_types.filter(t => ["date","text"].includes(t)).length === 1 &&
      (run.result.column_types.includes("date") || run.result.total_rows <= 30)) {
    const measures = run.result.column_types.map((t,i) => ["decimal","integer"].includes(t) ? i : -1).filter(i => i >= 0);
    if (measures.length) {
      const selectMeasure = element("select"), show = element("button", "Show chart"), plot = element("div");
      selectMeasure.setAttribute("aria-label", "Chart measure");
      for (const i of measures) { const option = element("option", run.result.column_labels?.[i] || run.result.columns[i]); option.value = String(i); selectMeasure.append(option); }
      const draw = async () => {
        show.disabled = true;
        try { const data = await api(`/api/runs/${run.id}/chart?analysis=${index}&measure=${selectMeasure.value}`); plot.replaceChildren(resultChart(data)); show.textContent = "Hide chart"; }
        catch(e) { error(e.message); } finally { show.disabled = false; }
      };
      show.onclick = () => { if (plot.childElementCount) { plot.replaceChildren(); show.textContent = "Show chart"; } else draw(); };
      selectMeasure.onchange = () => { if (plot.childElementCount) draw(); };
      const chartControls = element("div", undefined, "chart-controls");
      if (measures.length > 1) chartControls.append(selectMeasure);
      chartControls.append(show); section.append(chartControls, plot);
    }
  }
  const link = element("a", "Download saved CSV"); link.href = `/api/runs/${run.id}/export?analysis=${index}`; section.append(link);
  return section;
}
function dailyChart(series) {
  const unit = series.currency || "KES", measureLabel = series.label || "Daily net revenue";
  const namespace = "http://www.w3.org/2000/svg";
  function svgNode(tag, attrs, text) {
    const node = document.createElementNS(namespace, tag);
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
    if (text !== undefined) node.textContent = text; return node;
  }
  const values = series.points.map(p => Number(p.value));
  if (!values.every(Number.isFinite)) throw new Error("The saved values cannot be plotted safely. Use the exact values in the table.");
  const low = Math.min(...values), high = Math.max(...values);
  const padding = (high - low || Math.abs(high) || 1) * .12;
  const min = low >= 0 ? Math.max(0, low - padding) : low - padding;
  const max = high <= 0 && low < 0 ? Math.min(0, high + padding) : high + padding;
  const range = max - min;
  const x = i => 75 + i * 620 / (values.length - 1), y = v => 225 - (v - min) * 190 / range;
  const figure = element("figure"), svg = svgNode("svg", {viewBox: "0 0 760 280", role: "img", "aria-label": `${measureLabel} in ${unit}; ${series.period}; all ${values.length} saved observations`});
  svg.append(svgNode("title", {}, `${measureLabel} · ${series.period}`));
  for (const tick of [min, min + range / 2, max]) {
    svg.append(svgNode("line", {x1: 75, x2: 695, y1: y(tick), y2: y(tick), class: "chart-grid"}));
    svg.append(svgNode("text", {x: 68, y: y(tick) + 4, "text-anchor": "end", class: "chart-label"}, new Intl.NumberFormat("en-KE", {notation: "compact", maximumFractionDigits: 2}).format(tick)));
  }
  // Plot date gaps without inventing observations or zero values.
  const times = series.points.map(p => Date.parse(`${p.date}T00:00:00Z`));
  const span = times.at(-1) - times[0];
  const dateX = i => span ? 75 + (times[i] - times[0]) * 620 / span : x(i);
  svg.append(svgNode("polyline", {points: values.map((v, i) => `${dateX(i)},${y(v)}`).join(" "), class: "chart-line"}));
  values.forEach((value, i) => {
    const point = svgNode("circle", {cx: dateX(i), cy: y(value), r: 4, class: "chart-point", tabindex: 0});
    point.append(svgNode("title", {}, `${series.points[i].date}: ${unit} ${series.points[i].value}`)); svg.append(point);
  });
  for (const index of [0, values.length - 1]) svg.append(svgNode("text", {x: dateX(index), y: 250, "text-anchor": index ? "end" : "start", class: "chart-label"}, series.points[index].date));
  figure.append(svg, element("figcaption", `${unit} · all ${values.length} saved days · watermark ${series.watermark || "unavailable"}. Axis scales to the observed range. Exact values are in the table; the line connects observed dates.`));
  return figure;
}
function resultChart(data) {
  const qualification = data.complete ? "" : " Completeness unverified; observed values only.";
  if (data.kind === "line") {
    const figure = dailyChart({...data, currency:data.unit, points:data.points.map(p => ({date:p.label,value:p.value}))});
    figure.querySelector("svg").setAttribute("aria-label", `${data.label}; ${data.period}; all ${data.points.length} saved observations`);
    figure.querySelector("figcaption").textContent = `${data.label} (${data.unit}) · all ${data.points.length} saved observations · ${data.period} · watermark ${data.watermark || "unavailable"}. Exact values are in the table.${qualification}`;
    for (const title of figure.querySelectorAll("circle title")) title.textContent = title.textContent.replace("KES", data.unit);
    return figure;
  }
  const ns = "http://www.w3.org/2000/svg", values = data.points.map(p => Number(p.value));
  if (!values.every(Number.isFinite)) throw new Error("Use the exact saved values in the table.");
  const observedLow = Math.min(0,...values), observedHigh = Math.max(0,...values);
  const target = (observedHigh-observedLow || 1)/4, magnitude = 10**Math.floor(Math.log10(target));
  const step = [1,2,2.5,5,10].find(n => n*magnitude >= target)*magnitude;
  const low = Math.floor(observedLow/step)*step;
  const high = observedHigh === observedLow ? low+4*step : Math.ceil(observedHigh/step)*step;
  const range = high-low, intervals = Math.round(range/step);
  const axisFormat = new Intl.NumberFormat("en-KE", range >= 10000
    ? {notation:"compact",maximumFractionDigits:2}
    : {maximumFractionDigits:Math.min(10,Math.max(0,1-Math.floor(Math.log10(step))))});
  const x = v => 190 + (v-low)*480/range, height = 65+data.points.length*34;
  const figure = element("figure"), svg = document.createElementNS(ns,"svg");
  svg.setAttribute("viewBox",`0 0 760 ${height}`); svg.setAttribute("role","img"); svg.setAttribute("aria-label",`${data.label}; ${data.period}; all ${values.length} saved categories`);
  function add(tag, attrs, text) {const n = document.createElementNS(ns,tag); for (const [k,v] of Object.entries(attrs)) n.setAttribute(k,String(v)); if (text !== undefined) n.textContent = text; svg.append(n); return n;}
  for (let i=0;i<=intervals;i++) {
    const value = low+i*step;
    add("line",{x1:x(value),x2:x(value),y1:16,y2:height-30,class:"chart-grid"});
    add("text",{x:x(value),y:height-9,"text-anchor":"middle",class:"chart-label"},axisFormat.format(value));
  }
  data.points.forEach((point,i) => {
    const y = 20+i*34;
    const label = add("text",{x:180,y:y+16,"text-anchor":"end",class:"chart-label"},point.label.length > 22 ? point.label.slice(0,20)+"…" : point.label);
    const title = document.createElementNS(ns,"title"); title.textContent = point.label; label.append(title);
    const bar = add("rect",{x:Math.min(x(0),x(values[i])),y,width:values[i] === 0 ? 0 : Math.max(1,Math.abs(x(values[i])-x(0))),height:22,class:"chart-bar",tabindex:0});
    const tip = document.createElementNS(ns,"title"); tip.textContent = `${point.label}: ${data.unit} ${point.value}`; bar.append(tip);
  });
  figure.append(svg,element("figcaption",`${data.label} (${data.unit}) · all ${values.length} saved categories · ${data.period} · watermark ${data.watermark || "unavailable"}. Bars use a zero baseline; exact values are in the table.${qualification}`));
  return figure;
}
function render(runs) {
  const thread = $("thread"), previousScroll = thread.scrollTop;
  const followLatest = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 100
    || renderedChat !== conversationId || renderedRun !== runs.at(-1)?.id;
  renderedChat = conversationId; renderedRun = runs.at(-1)?.id;
  $("thread").replaceChildren();
  if (!runs.length) {
    const empty = element("div", undefined, "empty");
    empty.append(element("h2", "Ask a revenue question."));
    $("thread").append(empty);
  }
  busy = runs.some(run => ["accepted", "ready", "clarifying", "dispatching", "uncertain", "stopping", "result_saved"].includes(run.state));
  availability();
  for (const run of runs) {
    const node = element("article", undefined, "turn");
    const states = {accepted: "Request accepted", ready: "Continuing", dispatching: "Query submitted", clarifying: "Needs your input", uncertain: "Execution status unconfirmed", stopping: "Stop requested", result_saved: "Result saved", blocked: "Unavailable", failed: "Couldn’t complete", cancelled: "Stopped"};
    node.append(element("div", run.original_request, "question"), element("div", states[run.state] || (run.result ? "Verified result" : "Answered"), "state"));
    let answer = run.answer || run.message || "Request saved.";
    const followUp = answer.match(/\nNext question: [^\n]+$/);
    if (followUp) answer = answer.slice(0,followUp.index);
    node.append(element("div", answer, "answer"));
    const actions = element("div", undefined, "actions");
    if (run.state === "clarifying" && run.clarification && !run.clarification.consumed) {
      node.append(element("p", run.clarification.question));
      for (const choice of run.clarification.choices) {
        const button = element("button", choice.label);
        button.dataset.clarification = "true";
        button.disabled = !canQuery();
        button.onclick = () => clarify(run, choice.value, node);
        actions.append(button);
      }
      if (run.clarification.allow_free_text) {
        const form = element("form", undefined, "clarification-form");
        const input = element("input"); input.type = "text"; input.required = true; input.maxLength = 500;
        input.setAttribute("aria-label", "Clarification answer"); input.placeholder = "Type your answer";
        const submit = element("button", "Continue"); submit.type = "submit";
        input.dataset.clarification = submit.dataset.clarification = "true";
        input.disabled = submit.disabled = !canQuery();
        form.append(input, submit);
        form.onsubmit = async event => {
          event.preventDefault(); await clarify(run, input.value.trim(), node);
        };
        actions.append(form);
      }
    }
    if (run.result) {
      if (!run.answer) node.append(element("p", `${run.result.complete ? "Complete" : "INCOMPLETE: not a complete total"} · ${run.result.period} · ${run.result.currency} · Watermark: ${run.result.watermark || "unavailable"}`));
      node.append(savedResult(run));
    }
    if (["accepted", "ready", "clarifying", "dispatching", "uncertain"].includes(run.state)) {
      const stop = element("button", "Stop request"); stop.onclick = async () => { stop.disabled = true; try {
        await api(`/api/runs/${run.id}/stop`, {method: "POST"}); await openConversation(conversationId);
      } catch(e) { error(e.message); stop.disabled = false; } }; actions.append(stop);
    }
    node.append(actions);
    if (["blocked", "failed", "uncertain", "stopping"].includes(run.state)) node.append(element("p", `Support reference: ${run.id}`, "support"));
    if (followUp) node.append(element("p", followUp[0].trim(), "follow-up"));
    $("thread").append(node);
  }
  requestAnimationFrame(() => { thread.scrollTop = followLatest ? thread.scrollHeight : previousScroll; });
}
function watch(runId, chatId, after = -1) {
  if (source) source.close();
  const identity = session;
  const current = new EventSource(`/api/runs/${runId}/events?after=${after}`); source = current;
  const refresh = () => { if (conversationId === chatId) loadConversation(chatId).catch(e => error(e.message)); };
  function retry(delay, failed = true) {
    if (source !== current) return;
    current.close(); source = null;
    if (conversationId === chatId && session === identity && (!failed || reconnects++ < 4)) {
      setTimeout(() => { if (conversationId === chatId && session === identity && source === null) watch(runId, chatId, after); }, delay);
    } else {
      $("connection").textContent = "Live updates paused. Reopen this conversation to check its saved status.";
      refresh();
    }
  }
  current.addEventListener("status", event => {
    if (source !== current) return;
    const cursor = Number(event.lastEventId);
    if (Number.isSafeInteger(cursor) && cursor >= 0) after = cursor;
    refresh();
  });
  current.addEventListener("snapshot", () => { if (source !== current) return; current.close(); source = null; refresh(); });
  current.addEventListener("reconnect", () => { reconnects = 0; retry(250, false); });
  current.addEventListener("error", () => {
    if (source !== current) return;
    $("connection").textContent = "Connection interrupted. Saved status is available; reopen this conversation.";
    retry(Math.min(8000, 1000 * 2 ** reconnects));
  });
}
async function loadConversation(id) {
  const request = ++viewRequest;
  const chat = await api(`/api/conversations/${id}`);
  if (conversationId === id && request === viewRequest) render(chat.runs);
  return chat;
}
async function openConversation(id) {
  if (source) source.close(); source = null;
  conversationId = id; localStorage.setItem(storageKey("conversation"), id); error(""); reconnects = 0;
  let chat;
  try { chat = await loadConversation(id); }
  catch(e) { if (e.status === 404 && conversationId === id) throw new Error(unavailableChat(id)); throw e; }
  if (conversationId !== id) return;
  await sidebar();
  if (conversationId !== id) return;
  const active = chat.runs.find(run => ["accepted", "ready", "dispatching", "result_saved"].includes(run.state));
  if (active) watch(active.id, id);
  const pending = pendingFor(id);
  if (pending) {
    $("message").value = pending.message;
    error("A submission was interrupted in this chat. Send the question again to retrieve or resume the same saved request.");
  }
}
async function resumeSession() {
  session = await api("/api/session"); $("identity").textContent = session.subject;
  $("login-panel").hidden = true; $("logout").hidden = false; $("new-chat").disabled = false;
  $("admin-link").hidden = !session.content_admin;
  availability();
  clearInterval(serviceTimer); serviceTimer = setInterval(checkService, 30000);
  const legacy = sessionStorage.getItem(storageKey("pending"));
  if (legacy) {
    const pending = JSON.parse(legacy);
    if (!sessionStorage.getItem(pendingKey(pending.conversation_id))) sessionStorage.setItem(pendingKey(pending.conversation_id), legacy);
    sessionStorage.removeItem(storageKey("pending"));
  }
  await sidebar();
  render([]);
  const old = localStorage.getItem(storageKey("conversation"));
  if (old) { try { await openConversation(old); } catch(e) { error(e.message); } }
}
$("login").onsubmit = async (event) => {
  event.preventDefault(); error("");
  const key = $("login-key").value; $("login-key").value = "";
  try { await api("/auth/development", {method: "POST", headers: {Authorization: `Bearer ${key}`}}); await resumeSession(); }
  catch(e) { error(e.message); }
};
$("logout").onclick = async () => { try { await api("/auth/logout", {method: "POST"}); signedOut(); } catch(e) { error(e.message); } };
$("new-chat").onclick = async () => { try {
  const chat = await api("/api/conversations", {method: "POST", body: JSON.stringify({title: "New chat"})});
  await openConversation(chat.id); $("message").focus();
} catch(e) { error(e.message); } };
$("message").addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault(); $("composer").requestSubmit();
  }
});
$("composer").onsubmit = async (event) => {
  event.preventDefault(); if (!session || busy || !canQuery()) return; error("");
  const message = $("message").value.trim(); if (!message) return;
  busy = true; $("send").disabled = true;
  let pending;
  try {
    if (!conversationId) {
      const chat = await api("/api/conversations", {method: "POST", body: JSON.stringify({title: message.slice(0, 80)})});
      conversationId = chat.id;
    }
    pending = pendingFor(conversationId);
    if (pending && pending.message !== message) throw new Error("An interrupted submission is still pending. Restore its original question and retry it before sending a different request.");
    if (!pending) {
      pending = {conversation_id: conversationId, request_id: crypto.randomUUID(), message};
      sessionStorage.setItem(pendingKey(conversationId), JSON.stringify(pending));
    }
    const run = await api(`/api/conversations/${pending.conversation_id}/runs`, {method: "POST", body: JSON.stringify({request_id: pending.request_id, message: pending.message})});
    sessionStorage.removeItem(pendingKey(pending.conversation_id)); $("message").value = "";
    await openConversation(run.conversation_id);
  } catch(e) { error(e.status === 404 && pending ? unavailableChat(pending.conversation_id) : e.message); busy = false; availability(); }
};
$("company-sign-in").onclick = () => location.reload();
async function boot() {
  try { developmentLogin = (await api("/api/auth-mode")).development; }
  catch(e) { if (e.status === 404) developmentLogin = true; }
  try { await resumeSession(); }
  catch(e) { signedOut(); if (!e.message.startsWith("authentication_required")) error(e.message); }
}
boot();
