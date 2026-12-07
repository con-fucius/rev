"use strict";
const $ = id => document.getElementById(id);
let session, activeVersion, queryRevision, queryCheckTimeout = 15000;
try {
  const theme = localStorage.getItem("revenue:theme") || "system";
  document.documentElement.dataset.theme = theme === "system" ? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light") : theme;
  document.documentElement.dataset.textSize = localStorage.getItem("revenue:text-size") || "100";
} catch { /* Appearance preferences do not block administration. */ }
async function api(path, body) {
  const response = await fetch(path, {method:body === undefined ? "GET" : "POST", credentials:"same-origin",
    signal:AbortSignal.timeout(path === "/api/admin/query-control" && body?.enabled ? queryCheckTimeout : 15000), headers:{"Content-Type":"application/json", ...(session ? {"X-CSRF-Token":session.csrf} : {})},
    ...(body === undefined ? {} : {body:JSON.stringify(body)})});
  const value = await response.json();
  if (!response.ok) throw Object.assign(new Error(`${value.error || "Request failed"}. Support: ${value.support_reference || "unavailable"}`), {code:value.error});
  return value;
}
function label(version) { const [name, hash] = version.split(":"); return `${name} · ${hash.slice(0,12)}`; }
function supportingPackage(editor, filename, bytes) {
  if (![".md", ".txt"].some(extension => filename.toLowerCase().endsWith(extension))) throw new Error("Choose a Markdown (.md) or text (.txt) file; DOCX is not supported.");
  if (bytes.byteLength > 32000) throw new Error("The supporting file exceeds 32 KB. No content was changed.");
  let text;
  try { text = new TextDecoder("utf-8", {fatal:true}).decode(bytes); }
  catch { throw new Error("The file must contain valid UTF-8 text. No content was changed."); }
  if (!text.trim() || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(text)) throw new Error("Choose non-empty text without binary control characters.");
  if ([...text].length > 12000) throw new Error("Supporting text exceeds 12,000 characters. No content was changed.");
  let value;
  try { value = JSON.parse(editor); } catch { throw new Error("Fix the package JSON before importing supporting text. Your draft was retained."); }
  if (!value || Array.isArray(value) || typeof value !== "object" || typeof value.supporting_text !== "string"
      || !value.context || !value.reference_cases) throw new Error("Load a content package before importing supporting text.");
  value.supporting_text = text;
  if (new TextEncoder().encode(JSON.stringify(value)).byteLength > 32000) throw new Error("The complete package would exceed 32 KB. No content was changed.");
  return JSON.stringify(value, null, 2);
}
async function load() {
  const version = $("content-version").value;
  const value = await api(`/api/admin/content/${encodeURIComponent(version)}`);
  $("content-editor").value = JSON.stringify(value.package, null, 2);
  $("export-content").href = `/api/admin/content/${encodeURIComponent(version)}/export`;
}
async function refresh(selected) {
  const data = await api("/api/admin/content"); activeVersion = data.active;
  $("active-version").textContent = `Active: ${label(data.active)}`; $("active-version").title = data.active;
  $("content-version").replaceChildren(...data.versions.map(v => {
    const option = document.createElement("option"); option.value = v.version;
    option.textContent = label(v.version) + (v.version === data.active ? " (active)" : ""); return option;
  }));
  $("content-version").value = selected || data.active; await load();
}
async function action(operation) {
  $("admin-error").hidden = true; $("admin-status").textContent = "";
  const controls = [...document.querySelectorAll("button,select,input")]; controls.forEach(el => el.disabled = true);
  try { await operation(); }
  catch(e) {
    $("admin-status").textContent = "";
    if (["query_control_conflict", "query_dependencies_unqualified"].includes(e.code)) { try { await loadControl(); } catch {} }
    $("admin-error").textContent = e.code === "query_control_conflict" ? "Query control changed during the check. Review its current state before applying again." : e.message;
    $("admin-error").hidden = false;
  }
  finally { controls.forEach(el => el.disabled = false); }
}
$("content-version").onchange = () => action(load);
$("reload-content").onclick = () => action(() => refresh($("content-version").value));
$("import-content").onchange = () => action(async () => {
  const file = $("import-content").files[0]; if (!file) return;
  if (file.size > 40000) throw new Error("The import file exceeds 40 KB. Package content is limited to 32 KB after validation.");
  let value; try { value = JSON.parse(await file.text()); } catch { throw new Error("Choose a valid JSON content package."); }
  $("content-editor").value = JSON.stringify(value, null, 2);
  $("admin-status").textContent = "File loaded into the editor. Save validates and records a new version.";
});
$("import-supporting").onchange = () => action(async () => {
  const input = $("import-supporting"), file = input.files[0]; if (!file) return;
  const draft = $("content-editor").value;
  try {
    if (file.size > 32000) throw new Error("The supporting file exceeds 32 KB. No content was changed.");
    const value = supportingPackage(draft, file.name, await file.arrayBuffer());
    if ($("content-editor").value !== draft) throw new Error("The editor changed during import. Your newer draft was retained; import again if needed.");
    $("content-editor").value = value;
    $("admin-status").textContent = "Supporting text replaced in the draft only. Review, save a validated version, then activate explicitly.";
  } finally { input.value = ""; }
});
$("save-content").onclick = () => action(async () => {
  let value; try { value = JSON.parse($("content-editor").value); } catch { throw new Error("The editor must contain valid JSON."); }
  const saved = await api("/api/admin/content", {package:value}); await refresh(saved.version);
  $("admin-status").textContent = "Version saved; active content was not changed.";
});
$("activate-content").onclick = () => action(async () => {
  const version = $("content-version").value;
  await api("/api/admin/content/activate", {version,expected_active:activeVersion}); await refresh(version);
  $("admin-status").textContent = "Selected version is active for new requests.";
});
$("save-query-control").onclick = () => action(async () => {
  if ($("queries-enabled").checked) $("admin-status").textContent = "Checking the approved executor before enabling new queries…";
  const value = await api("/api/admin/query-control", {enabled:$("queries-enabled").checked,expected_revision:queryRevision});
  queryRevision = value.revision;
  await loadControl();
  $("admin-status").textContent = value.enabled ? "New revenue queries enabled." : "New revenue queries disabled. Running query cancellation is not implied.";
});
async function loadControl() {
  const control = await api("/api/admin/query-control"); $("queries-enabled").checked = control.enabled;
  queryRevision = control.revision;
  queryCheckTimeout = (control.check_timeout_seconds + 5) * 1000;
  const check = control.qualification;
  $("query-status").textContent = check?.state === "qualified" ? "Query services qualified." :
    check?.state === "checking" ? "Checking query services." :
    `Query services unavailable${check?.problem ? `: ${check.problem.stage} / ${check.problem.code}` : "."} Apply with queries allowed to recheck.`;
}
async function loadServices() {
  const value = await api("/api/admin/services"), t = value.telemetry;
  $("services").textContent = `${value.release} · Identity: ${value.identity}. Traces ${t.enabled ? "enabled" : "disabled"}; failed ${t.failed_spans}; dropped ${t.dropped_spans}; queue ${t.queued_spans}/${t.queue_capacity}.` +
    (value.model ? ` Model: ${value.model.alias}; input capacity ${value.model.max_input_tokens} tokens; request cap ${value.model.max_input_bytes} bytes; output cap ${value.model.max_output_tokens} tokens.` : " No model configured.");
}
$("refresh-services").onclick = () => action(loadServices);
action(async () => {
  session = await api("/api/session"); await refresh(); await loadControl(); await loadServices();
});
