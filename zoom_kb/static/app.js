const state = {view: "dashboard", channels: [], syncSettings: {initial_sync_days: 90, allowed_days: [30, 90, 180]}};
const content = document.querySelector("#content");
const notice = document.querySelector("#notice");
const syncButton = document.querySelector("#syncButton");
const headerActions = document.querySelector("#headerActions");
const progressStatus = document.querySelector("#progressStatus");
const authBanner = document.querySelector("#authBanner");
const internalNoteDialog = document.querySelector("#internalNoteDialog");
const internalNoteText = document.querySelector("#internalNoteText");
const internalNoteError = document.querySelector("#internalNoteError");
const saveInternalNote = document.querySelector("#saveInternalNote");
const cancelInternalNote = document.querySelector("#cancelInternalNote");
const mergeDialog = document.querySelector("#mergeDialog");
const mergeCandidates = document.querySelector("#mergeCandidates");
const mergeFilter = document.querySelector("#mergeFilter");
const mergeError = document.querySelector("#mergeError");
const confirmMerge = document.querySelector("#confirmMerge");
let mergeSourceId = null;
let progressTimer = null;
let internalNoteTopicId = null;
// Conversation Topics filters; the channel is remembered in this browser.
const topicFilter = {channel: (() => { try { return localStorage.getItem("topicChannel") || ""; } catch { return ""; } })(), search: ""};
const topicLanguageBuffer = new Map();
const esc = value => String(value ?? "").replace(/[&<>'"]/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[char]));
const localDateFormatter = new Intl.DateTimeFormat(undefined, {year:"numeric",month:"short",day:"numeric",hour:"numeric",minute:"2-digit",timeZoneName:"short"});
function fmtDate(value) { if(!value)return "—";const date=new Date(value);return Number.isNaN(date.getTime())?String(value):localDateFormatter.format(date); }

async function api(path, options = {}) {
  const response = await fetch(path, {headers: {"Content-Type": "application/json"}, ...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
  return data;
}
function show(message, error = false) { notice.textContent = message; notice.className = `notice${error ? " error" : ""}`; setTimeout(() => notice.classList.add("hidden"), 7000); }
function startProgress(title, detail) {
  const started = Date.now();
  document.querySelector("#progressTitle").textContent = title;
  document.querySelector("#progressDetail").textContent = detail;
  const update = () => { const seconds=Math.floor((Date.now()-started)/1000);document.querySelector("#progressElapsed").textContent=`Elapsed ${Math.floor(seconds/60)}:${String(seconds%60).padStart(2,"0")}`; };
  update();
  clearInterval(progressTimer);
  progressTimer = setInterval(update, 1000);
  progressStatus.classList.remove("hidden");
}
function stopProgress() { clearInterval(progressTimer);progressTimer=null;progressStatus.classList.add("hidden"); }
async function refreshAuthBanner() {
  let auth;
  try { auth = await api("/api/auth/zoom"); } catch { return; }
  const problem = !auth.token_present ? "Zoom is not connected. Syncing needs Zoom authorization."
    : auth.auth_error ? `Zoom authorization has expired (detected ${fmtDate(auth.auth_error.failed_at)}). Syncing is paused until you reconnect.` : "";
  authBanner.innerHTML = problem ? `<span>${esc(problem)}</span><a class="primary" href="${esc(auth.start_url)}">Reconnect Zoom</a>` : "";
  authBanner.classList.toggle("hidden", !problem);
}
function badge(status) { return `<span class="badge ${esc(status)}">${esc(status)}</span>`; }

const meta = {
  dashboard: ["Overview", "Zoom Chat sync status and local coverage"],
  channels: ["Channels & Readability", "Choose channels and verify whether message text is available"],
  topics: ["Conversation Topics", "AI turns related Zoom messages into traceable business topics"],
  knowledge: ["Knowledge Base", "Automatically archived, reusable knowledge with original Zoom messages preserved"],
  mentions: ["Mentions", "Local follow-up list without changing Zoom read state"],
  settings: ["Settings", "Configure automatic sync, identity matching, AI model tier, query language, and knowledge maturity"],
};

async function render(view = state.view) {
  state.view = view;
  document.querySelectorAll("nav button").forEach(button => button.classList.toggle("active", button.dataset.view === view));
  document.querySelector("#title").textContent = meta[view][0];
  document.querySelector("#subtitle").textContent = meta[view][1];
  // Channel selection has its own header actions; syncing belongs to the other views.
  syncButton.hidden = view === "settings" || view === "channels";
  headerActions.innerHTML = "";
  content.innerHTML = "<div class='panel empty'>Loading…</div>";
  refreshAuthBanner();
  try { await ({dashboard, channels, topics, knowledge, mentions, settings}[view])(); }
  catch (error) { content.innerHTML = `<div class="panel empty">${esc(error.message)}</div>`; show(error.message, true); }
}

function latestSyncPanel(run) {
  if(!run)return `<div class="panel"><h2>Latest sync</h2><p class="muted">Not run yet</p></div>`;
  const channelResults=run.channel_results||[];
  const updated=run.updated_channels||channelResults.filter(item=>(item.message_count||0)>0);
  const archive=run.knowledge_archive||{};
  const hasChannelDetail=channelResults.length>0||run.channel_count===0;
  const hasArchiveDetail=Object.keys(archive).length>0;
  const archived=archive.archived_topics||0;
  const updateRows=updated.map(item=>`<tr><td><b>${esc(item.channel_name||item.channel_id)}</b></td><td>${item.message_count} message${item.message_count===1?"":"s"}</td></tr>`).join("");
  const errorRows=(run.channel_errors||[]).map(item=>`<p class="sync-error"><b>${esc(item.channel||"Channel")}</b>: ${esc(item.error||"Sync failed")}</p>`).join("");
  return `<div class="panel"><div class="panel-head"><div><h2>Latest sync</h2><p class="muted">${esc(run.status)} · ${esc(fmtDate(run.finished_at||run.started_at))}</p></div></div>
    <div class="sync-summary"><div><span>Selected channels checked</span><b>${run.channel_count}</b></div><div><span>Channels with updates</span><b>${updated.length}</b></div><div><span>New or changed messages</span><b>${run.message_count}</b></div><div><span>Mature topics archived</span><b>${hasArchiveDetail?archived:"—"}</b></div></div>
    <h3>Channel updates</h3>${hasChannelDetail?(updateRows?`<table><thead><tr><th>Channel</th><th>Messages added or changed</th></tr></thead><tbody>${updateRows}</tbody></table>`:`<p class="muted">No selected channel had new or changed messages.</p>`):`<p class="muted">Per-channel counts will be available after the next sync.</p>`}
    <div class="archive-result"><b>Knowledge maturity:</b> ${hasArchiveDetail?`${archived} topic${archived===1?"":"s"} passed the age limit and entered the Knowledge Base. ${archive.created||0} created, ${archive.updated||0} updated, ${archive.related||0} related, ${archive.conflicts||0} conflicts.`:"Details will be available after the next sync."}</div>${errorRows}</div>`;
}

async function dashboard() {
  const data = await api("/api/dashboard");
  const channels = data.channels || {};
  content.innerHTML = `<div class="cards">
    <div class="card"><div class="label">Active channels</div><div class="value">${Object.values(channels).reduce((a,b)=>a+b,0)}</div></div>
    <div class="card"><div class="label">Selected for sync</div><div class="value">${data.selected_channels}</div></div>
    <div class="card"><div class="label">Local messages</div><div class="value">${data.messages}</div></div>
    <div class="card"><div class="label">Open mentions</div><div class="value">${data.open_mentions}</div></div>
  </div><div class="panel"><div class="panel-head"><h2>Readability distribution</h2></div><table><tbody>
    ${Object.entries(channels).map(([key,value])=>`<tr><td>${badge(key)}</td><td>${value} channels</td></tr>`).join("") || "<tr><td class='empty'>No channels scanned yet</td></tr>"}
  </tbody></table></div>${latestSyncPanel(data.last_run)}`;
}

async function channels() {
  [state.channels, state.syncSettings] = await Promise.all([api("/api/channels"), api("/api/settings/sync")]);
  const days = state.syncSettings.initial_sync_days;
  content.innerHTML = `<div class="panel"><div class="panel-head"><div><h2>Initial sync range for new channels</h2><p class="muted">Only affects channels that have not completed their first sync. Existing data is never deleted or automatically backfilled.</p></div>
    <select id="initialSyncDays">${state.syncSettings.allowed_days.map(day=>`<option value="${day}" ${day===days?"selected":""}>${day} days${day===90?" (default)":""}</option>`).join("")}</select></div>
    <div class="toolbar"><input id="channelSearch" placeholder="Search channels"></div><div id="channelTable"></div></div>`;
  headerActions.innerHTML = `<button class="primary" id="refreshChannels" title="Reload the channel list from Zoom">Refresh from Zoom</button><button class="success" id="probeSelected" title="Check whether message text is readable in the selected channels">Test Selected Channels</button>`;
  drawChannels();
  document.querySelector("#channelSearch").oninput = drawChannels;
  document.querySelector("#initialSyncDays").onchange = async event => { const days=Number(event.target.value);await api("/api/settings/sync",{method:"PUT",body:JSON.stringify({days})});state.syncSettings.initial_sync_days=days;drawChannels();show(`Initial sync range set to ${days} days. Existing data was not changed.`); };
  document.querySelector("#refreshChannels").onclick = event => work(event.target, async()=>{const result=await api("/api/channels/refresh",{method:"POST"});show(`Refreshed ${result.count} channels`);await channels();});
  document.querySelector("#probeSelected").onclick = event => work(event.target, async()=>{const ids=state.channels.filter(c=>c.selected).map(c=>c.id);if(!ids.length)throw new Error("Select at least one channel first.");const result=await api("/api/channels/probe",{method:"POST",body:JSON.stringify({channel_ids:ids,days:30})});show(`Tested ${result.count} channels`);await channels();});
}

function syncStage(stage) { return ({not_started:"Not synced",initial_failed:"Initial sync failed",incremental:"Incremental sync",incremental_failed:"Incremental sync failed"})[stage] || stage; }
function needsBackfill(channel) { if(!channel.initial_sync_completed_at)return false;const covered=channel.covered_from_at?new Date(channel.covered_from_at):null;const target=new Date(Date.now()-state.syncSettings.initial_sync_days*86400000);return !covered||covered>target; }
function drawChannels() {
  const query = (document.querySelector("#channelSearch")?.value || "").toLowerCase();
  const rows = state.channels.filter(channel => channel.name.toLowerCase().includes(query));
  document.querySelector("#channelTable").innerHTML = `<table><thead><tr><th>Sync</th><th>Channel</th><th>Message text</th><th>Sync stage / coverage</th><th>Local messages</th><th>Action</th></tr></thead><tbody>${rows.map(channel=>`<tr>
    <td><input type="checkbox" data-id="${esc(channel.id)}" ${channel.selected?"checked":""}></td><td><b>${esc(channel.name)}</b><br><span class="muted">${esc(channel.readability_reason||"")}</span></td>
    <td>${badge(channel.readability_status)}</td><td>${esc(syncStage(channel.sync_stage))}<br><span class="muted">${channel.covered_from_at?`Covered since ${esc(fmtDate(channel.covered_from_at))}`:"No coverage record"}${channel.last_error?`<br>${esc(channel.last_error)}`:""}</span></td>
    <td>${channel.message_count}</td><td>${needsBackfill(channel)?`<button class="secondary" data-backfill="${esc(channel.id)}">Backfill to ${state.syncSettings.initial_sync_days} days</button>`:`<span class="muted">${esc(fmtDate(channel.last_success_at||channel.last_sync_at))}</span>`}</td></tr>`).join("")}</tbody></table>`;
  document.querySelectorAll("#channelTable input[type=checkbox]").forEach(box=>box.onchange=async()=>{await api(`/api/channels/${encodeURIComponent(box.dataset.id)}`,{method:"PATCH",body:JSON.stringify({selected:box.checked})});const item=state.channels.find(c=>c.id===box.dataset.id);if(item)item.selected=box.checked;});
  document.querySelectorAll("[data-backfill]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const days=state.syncSettings.initial_sync_days;if(!confirm(`Backfill this channel to the last ${days} days? Existing messages will be preserved and deduplicated.`))return;const result=await api(`/api/channels/${encodeURIComponent(button.dataset.backfill)}/backfill`,{method:"POST",body:JSON.stringify({days})});show(result.changed?`Backfill complete: ${result.messages} messages inserted or updated.`:"This channel already covers the selected range.");await channels();}));
}

async function topics() {
  const channels = await api("/api/topics/channels");
  if (topicFilter.channel && !channels.some(channel=>channel.id===topicFilter.channel)) setTopicChannel("");
  const [rows, ai, knowledgeSettings] = await Promise.all([api(topicListUrl()), api("/api/ai/status"), api("/api/settings/knowledge")]);
  const total = channels.reduce((sum, channel)=>sum+channel.topic_count, 0);
  content.innerHTML = `<div class="panel"><div class="panel-head"><div><h2>Conversation topics</h2><p class="muted">Topics remain here for ${knowledgeSettings.maturity_days} days, then are automatically summarized in their source language and archived to the Knowledge Base. Keep Tracking leaves selected topics in this list after archiving.</p><p class="muted">${ai.configured?`${esc(ai.model_tier)} tier · ${esc(ai.model)}`:"OpenAI API is not configured"}</p></div><div class="actions">
    <button class="primary" id="analyzeTopics" ${ai.configured?"":"disabled"}>Extract New Topics</button></div></div>
    <div class="toolbar"><div class="topic-filters"><select id="topicChannel" title="Show topics from one chat channel"><option value="">All channels (${total})</option>${channels.map(channel=>`<option value="${esc(channel.id)}" ${channel.id===topicFilter.channel?"selected":""}>${esc(channel.name)} (${channel.topic_count})</option>`).join("")}</select><input id="topicSearch" placeholder="Search titles, problems, or discussions" value="${esc(topicFilter.search)}"></div><button class="secondary" id="searchTopics">Search</button></div><div id="topicList">${topicRows(rows)}</div></div>`;
  document.querySelector("#searchTopics").onclick=()=>{topicFilter.search=document.querySelector("#topicSearch").value.trim();reloadTopicList();};
  document.querySelector("#topicSearch").onkeydown=event=>{if(event.key==="Enter")document.querySelector("#searchTopics").click();};
  document.querySelector("#topicChannel").onchange=event=>{setTopicChannel(event.target.value);reloadTopicList();};
  document.querySelector("#analyzeTopics").onclick=event=>work(event.target,async()=>{const result=await api("/api/topics/analyze",{method:"POST",body:JSON.stringify({max_windows:8})});show(`Processed ${result.processed} windows across the ${result.analysis_days}-day maturity period, created ${result.topics} topics, skipped ${result.skipped} unchanged windows${result.errors.length?`, ${result.errors.length} errors`:""}`);await topics();},{label:"Extracting…",title:"Extracting conversation topics",detail:`Reading messages inside the ${knowledgeSettings.maturity_days}-day knowledge maturity period and calling the configured AI model.`});
  bindTopics();
}

function setTopicChannel(channel) {
  topicFilter.channel = channel;
  try { if (channel) localStorage.setItem("topicChannel", channel); else localStorage.removeItem("topicChannel"); } catch {}
}

function topicListUrl() {
  const params = new URLSearchParams();
  if (topicFilter.search) params.set("search", topicFilter.search);
  if (topicFilter.channel) params.set("channel_id", topicFilter.channel);
  const query = params.toString();
  return `/api/topics${query ? `?${query}` : ""}`;
}

async function reloadTopicList() {
  try {
    const rows = await api(topicListUrl());
    document.querySelector("#topicList").innerHTML = rows.length ? topicRows(rows) : '<p class="muted">No topics match this channel and search.</p>';
    bindTopics();
  } catch (error) { show(error.message, true); }
}

function topicRows(rows) {
  rows.forEach(topic=>topicLanguageBuffer.set(`${topic.id}:${topicLanguage(topic)}`,topic));
  return rows.map(topic=>`<article class="panel topic-card" style="box-shadow:none"><div class="panel-head"><div>${badge(topic.status)} ${topic.keep_tracking?'<span class="badge kept-badge">Kept</span>':''} ${topic.archived_at?'<span class="badge archived-badge">Archived</span>':''} <span class="muted">${Math.round(topic.confidence*100)}% confidence</span></div><span class="muted">${esc(topic.channel_name)} · ${esc(fmtDate(topic.last_message_at))}</span></div>
    <h2>${esc(topic.title)}</h2><p><b>Problem:</b> ${esc(topic.problem_summary||"—")}</p><p><b>Discussion:</b> ${esc(topic.discussion_summary||"—")}</p>
    <div data-topic-conclusions>${topicListBlock("Conclusions:",topic.conclusions)}</div><div data-topic-questions>${topicListBlock("Open questions:",topic.open_questions)}</div>
    ${internalContextBlock(topic)}
    <div class="actions topic-actions"><button class="topic-action topic-detail" data-topic-detail="${topic.id}">View Original Messages (${topic.source_message_count})</button><button class="topic-action topic-language" data-topic-switch-language="${topic.id}" data-current-language="${topicLanguage(topic)}" title="Switch between English and Chinese">Switch Language</button><button class="topic-action topic-search" data-topic-search-kb="${topic.id}">Search KB</button><button class="topic-action topic-note" data-topic-note="${topic.id}" data-topic-title="${esc(topic.title)}">Add Internal Note</button><button class="topic-action topic-merge" data-topic-merge="${topic.id}" data-topic-title="${esc(topic.title)}" title="Fold this duplicate into another topic">Merge into…</button><button class="topic-action topic-keep ${topic.keep_tracking?'active':''}" data-topic-keep="${topic.id}" data-enabled="${topic.keep_tracking?'true':'false'}" aria-pressed="${topic.keep_tracking?'true':'false'}" title="Keep this topic in Conversation Topics after it is archived">${topic.keep_tracking?'Keep Tracking ✓':'Keep Tracking'}</button><button class="topic-action topic-ignore" data-topic-ignore="${topic.id}" ${topic.keep_tracking?'disabled title="Turn off Keep Tracking before using Do not track"':'title="Hide this topic and stop tracking it"'}>Do not track</button></div><div id="topicSearchResults${topic.id}"></div><div id="topicSources${topic.id}"></div></article>`).join("") || "<div class='empty'>No recent topics. Sync messages, then select Extract New Topics.</div>";
}
function topicLanguage(topic){return topic.source_language==="chinese"||(/[\u4e00-\u9fff]/.test(`${topic.title} ${topic.problem_summary}`)&&topic.source_language!=="english")?"chinese":"english";}
function topicListBlock(label,items){return items?.length?`<div><b>${label}</b><ul>${items.map(item=>`<li>${esc(item)}</li>`).join("")}</ul></div>`:"";}
function internalContextBlock(topic){return topic.internal_context_summary?`<div class="internal-context"><div class="internal-context-head"><b>Internal context · non-Zoom</b><span>${topic.internal_note_count||0} note${topic.internal_note_count===1?"":"s"}</span></div><p>${esc(topic.internal_context_summary)}</p></div>`:"";}
function applyTopicLanguage(card,topic,language){const paragraphs=Array.from(card.children).filter(item=>item.tagName==="P");card.querySelector("h2").textContent=topic.title||"";paragraphs[0].innerHTML=`<b>Problem:</b> ${esc(topic.problem_summary||"—")}`;paragraphs[1].innerHTML=`<b>Discussion:</b> ${esc(topic.discussion_summary||"—")}`;card.querySelector("[data-topic-conclusions]").innerHTML=topicListBlock("Conclusions:",topic.conclusions);card.querySelector("[data-topic-questions]").innerHTML=topicListBlock("Open questions:",topic.open_questions);card.querySelector("[data-topic-switch-language]").dataset.currentLanguage=language;}
function sourceList(rows) { return `<div class="source-list"><p class="muted">Original Zoom Chat text is preserved verbatim for evidence and traceability.</p>${rows.map(source=>`<div class="source-item"><b>${esc(source.sender_name||"—")}</b> <span class="muted">${esc(source.channel_name||"")} ${esc(fmtDate(source.sent_at))}</span><div>${esc(source.body)}</div></div>`).join("")}</div>`; }
function internalNoteHistory(rows){return rows?.length?`<div class="internal-note-history"><h3>Internal notes · non-Zoom</h3><p class="muted">Private source notes stored locally. These are separate from the original Zoom messages.</p>${rows.map(note=>`<div class="internal-note-item"><span class="muted">${esc(fmtDate(note.created_at))}</span><div>${esc(note.note_text)}</div></div>`).join("")}</div>`:"";}
function bindTopics() {
  document.querySelectorAll("[data-topic-switch-language]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const id=button.dataset.topicSwitchLanguage;const target=button.dataset.currentLanguage==="chinese"?"english":"chinese";const key=`${id}:${target}`;let translated=topicLanguageBuffer.get(key);let cached=true;if(!translated){const result=await api(`/api/topics/${id}/translate`,{method:"POST",body:JSON.stringify({target_language:target})});translated=result.translation;cached=result.cached;topicLanguageBuffer.set(key,translated);}applyTopicLanguage(button.closest(".topic-card"),translated,target);show(`Showing ${target==="chinese"?"Chinese":"English"}${cached?" (cached)":""}. Original Zoom messages are unchanged.`);},{label:"Translating…",title:"Translating conversation topic",detail:"Translating the topic summary while keeping original Zoom messages unchanged."}));
  document.querySelectorAll("[data-topic-search-kb]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const id=button.dataset.topicSearchKb;const target=document.querySelector(`#topicSearchResults${id}`);if(target.dataset.loaded){target.innerHTML="";delete target.dataset.loaded;return;}const rows=await api(`/api/topics/${id}/search-knowledge`);target.dataset.loaded="1";target.innerHTML=`<div class="search-results"><div class="search-results-head"><h3>Related knowledge</h3><button class="secondary" data-close-kb="${id}">Close</button></div>${knowledgeMatches(rows)}</div>`;target.querySelector("[data-close-kb]").onclick=()=>{target.innerHTML="";delete target.dataset.loaded;};bindKnowledge();},{label:"Searching…",title:"Searching the Knowledge Base",detail:"Translating the query when needed and matching it against knowledge stored in its original language."}));
  document.querySelectorAll("[data-topic-merge]").forEach(button=>button.onclick=event=>work(event.target,()=>openMerge(button.dataset.topicMerge,button.dataset.topicTitle)));
  document.querySelectorAll("[data-topic-note]").forEach(button=>button.onclick=()=>openInternalNote(button.dataset.topicNote,button.dataset.topicTitle));
  document.querySelectorAll("[data-topic-keep]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const enabled=button.dataset.enabled==="true";if(enabled&&!confirm("Turn off Keep Tracking? This topic will follow the normal archive visibility period."))return;await api(`/api/topics/${button.dataset.topicKeep}/tracking`,{method:"PATCH",body:JSON.stringify({enabled:!enabled})});show(enabled?"Keep Tracking turned off":"Topic will remain in Conversation Topics after archiving");await topics();}));
  document.querySelectorAll("[data-topic-ignore]").forEach(button=>button.onclick=event=>work(event.target,async()=>{if(!confirm("Stop tracking this topic? It will stay hidden when matching messages are analyzed again."))return;await api(`/api/topics/${button.dataset.topicIgnore}/ignore`,{method:"POST"});show("Topic will no longer be tracked");await topics();}));
  document.querySelectorAll("[data-topic-detail]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const id=button.dataset.topicDetail;const target=document.querySelector(`#topicSources${id}`);if(target.dataset.loaded){target.innerHTML="";delete target.dataset.loaded;return;}const topic=await api(`/api/topics/${id}`);target.dataset.loaded="1";target.innerHTML=internalNoteHistory(topic.internal_notes)+sourceList(topic.sources);}));
}

function openInternalNote(topicId,topicTitle){internalNoteTopicId=topicId;document.querySelector("#internalNoteTopic").textContent=topicTitle;internalNoteText.value="";internalNoteError.textContent="";internalNoteError.classList.add("hidden");internalNoteDialog.showModal();setTimeout(()=>internalNoteText.focus(),0);}
async function openMerge(topicId,topicTitle){
  const rows=await api(`/api/topics/${topicId}/merge-candidates`);
  mergeSourceId=topicId;
  document.querySelector("#mergeSource").textContent=topicTitle;
  mergeFilter.value="";mergeError.textContent="";mergeError.classList.add("hidden");confirmMerge.disabled=true;
  mergeCandidates.innerHTML=rows.map(row=>`<label class="merge-option" data-title="${esc(row.title.toLowerCase())}"><input type="radio" name="mergeTarget" value="${row.id}"><span><b>${esc(row.title)}</b>${row.keep_tracking?' <span class="badge kept-badge">Kept</span>':''}<small>${row.shared_message_count} shared of ${row.source_message_count} messages · last message ${esc(fmtDate(row.last_message_at))}</small></span></label>`).join("")||"<div class='empty'>No other topics in this channel.</div>";
  mergeDialog.showModal();setTimeout(()=>mergeFilter.focus(),0);
}
mergeFilter.oninput=()=>{const query=mergeFilter.value.trim().toLowerCase();mergeCandidates.querySelectorAll(".merge-option").forEach(option=>option.hidden=!!query&&!option.dataset.title.includes(query));};
mergeCandidates.onchange=()=>{confirmMerge.disabled=!mergeCandidates.querySelector("input:checked");};
document.querySelector("#cancelMerge").onclick=()=>mergeDialog.close();
confirmMerge.onclick=async()=>{
  const selected=mergeCandidates.querySelector("input:checked");if(!selected)return;
  const targetTitle=selected.closest(".merge-option").querySelector("b").textContent;
  if(!confirm(`Merge into "${targetTitle}"? This topic will be hidden. This cannot be undone in the app.`))return;
  confirmMerge.disabled=true;
  try{await api(`/api/topics/${mergeSourceId}/merge`,{method:"POST",body:JSON.stringify({target_topic_id:Number(selected.value)})});mergeDialog.close();show(`Merged into "${targetTitle}".`);await topics();}
  catch(error){mergeError.textContent=error.message;mergeError.classList.remove("hidden");confirmMerge.disabled=false;}
};
function closeInternalNote(){internalNoteDialog.close();internalNoteTopicId=null;internalNoteText.value="";internalNoteError.textContent="";internalNoteError.classList.add("hidden");}

async function knowledge() {
  const [rows, importStatus, settings] = await Promise.all([api("/api/knowledge/recent?view=added"),api("/api/knowledge/bootstrap/status"),api("/api/settings/knowledge")]);
  content.innerHTML = `<div class="panel"><div class="panel-head"><div><h2>Knowledge Base</h2><p class="muted">Knowledge is archived automatically in the original conversation language. Search works across Chinese and English.</p><p class="muted">Historical import: ${esc(importStatus.status)} · ${importStatus.remaining_windows ?? 0} remaining · ${importStatus.processed_windows||0} processed · ${importStatus.identified_topics||0} topics · ${importStatus.knowledge_created||0} created · ${importStatus.knowledge_updated||0} updated · ${importStatus.error_count||0} failed · ${importStatus.elapsed_seconds||0}s</p></div><button class="primary" id="importHistorical">Continue Historical Import</button></div>
    <div class="toolbar"><input id="knowledgeSearch" placeholder="Search in Chinese or English"><button class="secondary" id="searchKnowledge">Search</button></div>
    <div class="view-tabs"><button class="secondary active" data-kview="added">Recently added</button><button class="secondary" data-kview="updated">Recently updated</button><button class="secondary" data-kview="unresolved">Unresolved</button><button class="secondary" data-kview="activity">New activity</button></div><div id="knowledgeList">${knowledgeRows(rows)}</div></div>`;
  document.querySelector("#searchKnowledge").onclick=async()=>{const query=document.querySelector("#knowledgeSearch").value.trim();if(!query)return;document.querySelector("#knowledgeList").innerHTML=knowledgeRows(await api("/api/knowledge/search",{method:"POST",body:JSON.stringify({query,limit:30})}));bindKnowledge();};
  document.querySelectorAll("[data-kview]").forEach(button=>button.onclick=async()=>{document.querySelectorAll("[data-kview]").forEach(x=>x.classList.remove("active"));button.classList.add("active");document.querySelector("#knowledgeList").innerHTML=knowledgeRows(await api(`/api/knowledge/recent?view=${button.dataset.kview}`));bindKnowledge();});
  document.querySelector("#importHistorical").onclick=event=>work(event.target,async()=>{const result=await api("/api/knowledge/bootstrap",{method:"POST",body:JSON.stringify({max_windows:8})});show(`Historical import ${result.status}: ${result.processed} processed, ${result.created} created, ${result.updated} updated, ${result.related} related, ${result.conflicts} conflicts, ${result.skipped} skipped${result.errors.length?`, ${result.errors.length} errors`:""}.`);await knowledge();},{label:"Building…",title:"Building historical knowledge",detail:"Scanning messages, extracting source-language topics, generating embeddings, and safely creating or updating knowledge."});
  bindKnowledge();
}
function knowledgeRows(rows) {
  return rows.map(item=>`<article class="knowledge-row"><div><h2>${esc(item.canonical_question)}</h2><p class="muted">${esc(item.source_language)} · ${esc(item.resolution_status)} · ${item.occurrences} conversations · ${item.source_count} messages · v${item.version}${item.match_score!==undefined?` · ${Math.round(item.match_score*100)}% match`:""}${item.has_new_activity?" · New activity detected":""}</p><p>${esc(item.problem_summary||"No problem summary")}</p>${item.conclusion_summary?`<p><b>Current result:</b> ${esc(item.conclusion_summary)}</p>`:`<p class="muted">No confirmed result yet.</p>`}<p class="muted">Last conversation ${esc(fmtDate(item.last_seen_at))} · Knowledge updated ${esc(fmtDate(item.updated_at))}</p></div><button class="secondary" data-kdetail="${item.id}">View Knowledge</button><div id="knowledgeDetail${item.id}" class="knowledge-detail"></div></article>`).join("") || "<div class='empty'>No knowledge in this view. Continue historical import or sync until recent topics mature.</div>";
}
function knowledgeMatches(rows){return rows.length?knowledgeRows(rows):"<div class='empty'>No related knowledge found.</div>";}
function bindKnowledge() {
  document.querySelectorAll("[data-kdetail]").forEach(button=>button.onclick=event=>work(event.target,async()=>{const id=button.dataset.kdetail,target=document.querySelector(`#knowledgeDetail${id}`);if(target.dataset.loaded){target.innerHTML="";delete target.dataset.loaded;return;}const [item,sources]=await Promise.all([api(`/api/knowledge/${id}`),api(`/api/knowledge/${id}/sources`)]);target.dataset.loaded="1";target.innerHTML=`<div class="detail-block"><h3>Problem</h3><p>${esc(item.problem_summary||"—")}</p><h3>Context</h3><p>${esc(item.context_summary||"—")}</p><h3>Result</h3><p>${esc(item.conclusion_summary||"No confirmed result")}</p>${item.open_questions.length?`<h3>Open questions</h3><ul>${item.open_questions.map(x=>`<li>${esc(x)}</li>`).join("")}</ul>`:""}<h3>Version history</h3>${item.versions.map(v=>`<p><b>v${v.version}</b> · ${esc(v.change_type)} · ${esc(fmtDate(v.created_at))} · ${esc(v.model||"")}</p>`).join("")||"<p class='muted'>No versions</p>"}<h3>Related knowledge</h3>${item.relations.map(r=>`<p>${esc(r.relation_type)} · ${esc(r.related_title)} · ${Math.round(r.confidence*100)}%</p>`).join("")||"<p class='muted'>None</p>"}<h3>Original Zoom messages</h3>${sourceList(sources)}</div>`;}));
}

async function mentions() {
  const view = state.mentionView || "open";
  const rows = await api(`/api/mentions?view=${view}`);
  const empty = view === "open" ? "No open mentions. Nice work." : "No handled mentions yet.";
  content.innerHTML = `<div class="view-tabs"><button class="secondary ${view==="open"?"active":""}" data-mention-view="open" title="New and in progress">Open</button><button class="secondary ${view==="handled"?"active":""}" data-mention-view="handled" title="Done and ignored">Handled</button></div><div class="panel"><table><thead><tr><th>Source</th><th>Original message</th><th>Status</th></tr></thead><tbody>${rows.map(item=>`<tr><td>${esc(item.channel_name)}<br><span class="muted">${esc(item.sender_name)} · ${esc(fmtDate(item.sent_at))}</span></td><td class="body">${esc(item.body)}</td><td><select data-mention="${item.message_id}">${["new","in_progress","done","ignored"].map(status=>`<option ${status===item.status?"selected":""}>${status}</option>`).join("")}</select></td></tr>`).join("") || `<tr><td colspan='3' class='empty'>${empty}</td></tr>`}</tbody></table></div>`;
  document.querySelectorAll("[data-mention-view]").forEach(button=>button.onclick=()=>{state.mentionView=button.dataset.mentionView;mentions();});
  // Rows stay put until the next visit or refresh, which then lists them under the other tab.
  document.querySelectorAll("[data-mention]").forEach(select=>select.onchange=()=>api(`/api/mentions/${select.dataset.mention}`,{method:"PATCH",body:JSON.stringify({status:select.value})}).catch(error=>show(error.message,true)));
}

async function settings() {
  const [identity, ai, knowledgeSettings, zoomAuth, autoSync] = await Promise.all([api("/api/settings/identity"), api("/api/settings/ai"), api("/api/settings/knowledge"), api("/api/auth/zoom"), api("/api/settings/auto-sync")]);
  const languageLabels = {chinese:"Chinese (default)",english:"English"};
  const tierLabels = {low:"GPT-5 mini — economical",mid:"GPT-5.6 Luna — fast (default)",high:"GPT-5.6 Terra — highest quality"};
  content.innerHTML = `<div class="panel"><h2>Zoom authorization</h2><p>${!zoomAuth.token_present ? "Zoom authorization is required." : zoomAuth.auth_error ? `Authorization expired: ${esc(zoomAuth.auth_error.reason)} Reconnect Zoom to resume syncing.` : "Authorization token saved. Refresh channels to verify access."}</p><p class="muted">Registered callback must match: ${esc(zoomAuth.redirect_uri)}</p><a class="primary" href="${esc(zoomAuth.start_url)}">${zoomAuth.token_present ? "Reconnect Zoom" : "Authorize Zoom"}</a></div>
    <div class="panel"><h2>Automatic sync</h2><p class="muted">Runs Sync Selected Channels once a day at this time (${esc(autoSync.timezone)}, this computer's time zone). The service must be running; if the computer was off at that time, the sync runs when the service is next running that day.</p>
    <div class="field"><label><input type="checkbox" id="autoSyncEnabled" ${autoSync.enabled?"checked":""}> Sync automatically every day</label></div>
    <div class="field"><label>Time</label><input type="time" id="autoSyncTime" value="${esc(autoSync.time)}"></div>
    <p class="muted">${autoSync.enabled?`Next run: ${esc(autoSync.next_run.replace("T"," "))}`:"Automatic sync is off."}${autoSync.last_run_at?` · Last run: ${esc(fmtDate(autoSync.last_run_at))}, ${esc(autoSync.last_status||"")}`:""}</p>
    <button class="primary" id="saveAutoSync">Save Automatic Sync</button></div>
    <div class="panel"><h2>AI model</h2><p class="muted">The API key is never shown here. Knowledge is always stored in the original conversation language; this language preference is used for query/display behavior.</p>
    <div class="field"><label>Model tier</label><select id="modelTier">${Object.entries(ai.model_tiers).map(([tier,model])=>`<option value="${tier}" ${tier===ai.model_tier?"selected":""}>${esc(tierLabels[tier]||tier)} · ${esc(model)}</option>`).join("")}</select></div>
    <div class="field"><label>Preferred query language</label><select id="outputLanguage">${ai.output_languages.map(language=>`<option value="${language}" ${language===ai.output_language?"selected":""}>${esc(languageLabels[language]||language)}</option>`).join("")}</select></div>
    <p class="muted">Credential source: ${esc(ai.config_source)} · API ${ai.configured?"configured":"not configured"}</p><button class="primary" id="saveAI">Save AI Settings</button></div>
    <div class="panel"><h2>Knowledge maturity</h2><p class="muted">Recent topics stay in Conversation Topics. After this quiet period they are automatically archived to the Knowledge Base. Changing the period never deletes messages or knowledge.</p><div class="field"><label>Archive after</label><select id="maturityDays">${knowledgeSettings.allowed_days.map(day=>`<option value="${day}" ${day===knowledgeSettings.maturity_days?"selected":""}>${day} days${day===knowledgeSettings.default_days?" (default)":""}</option>`).join("")}</select></div><button class="primary" id="saveKnowledgeSettings">Save Knowledge Settings</button></div>
    <div class="panel"><h2>Mention identity</h2><p class="muted">Zoom member ID is the most accurate match. Display name is used as a fallback for newly synced messages.</p><div class="field"><label>Zoom member ID</label><input id="memberId" value="${esc(identity.member_id)}"></div><div class="field"><label>Zoom display name</label><input id="displayName" value="${esc(identity.display_name)}"></div><button class="primary" id="saveIdentity">Save Identity</button></div>`;
  document.querySelector("#saveAutoSync").onclick=event=>work(event.target,async()=>{const result=await api("/api/settings/auto-sync",{method:"PUT",body:JSON.stringify({enabled:document.querySelector("#autoSyncEnabled").checked,time:document.querySelector("#autoSyncTime").value})});show(result.enabled?`Automatic sync on: daily at ${result.time}. Next run ${result.next_run.replace("T"," ")}.`:"Automatic sync is off.");await settings();});
  document.querySelector("#saveAI").onclick=event=>work(event.target,async()=>{const result=await api("/api/settings/ai",{method:"PUT",body:JSON.stringify({model_tier:document.querySelector("#modelTier").value,output_language:document.querySelector("#outputLanguage").value})});show(`AI settings saved: ${result.model} · ${result.output_language}`);await settings();});
  document.querySelector("#saveKnowledgeSettings").onclick=event=>work(event.target,async()=>{const maturity_days=Number(document.querySelector("#maturityDays").value);await api("/api/settings/knowledge",{method:"PUT",body:JSON.stringify({maturity_days})});show(`Knowledge maturity set to ${maturity_days} days.`);await settings();});
  document.querySelector("#saveIdentity").onclick=event=>work(event.target,async()=>{await api("/api/settings/identity",{method:"PUT",body:JSON.stringify({member_id:document.querySelector("#memberId").value,display_name:document.querySelector("#displayName").value})});show("Identity settings saved");});
}

async function work(button, fn, progress = null) { const original=button.textContent;button.disabled=true;if(progress){button.textContent=progress.label;startProgress(progress.title,progress.detail);}try{await fn();}catch(error){show(error.message,true);refreshAuthBanner();}finally{if(progress)stopProgress();button.textContent=original;button.disabled=false;} }
cancelInternalNote.onclick=closeInternalNote;
internalNoteDialog.addEventListener("cancel",()=>{internalNoteTopicId=null;internalNoteText.value="";internalNoteError.textContent="";internalNoteError.classList.add("hidden");});
saveInternalNote.onclick=async()=>{const note=internalNoteText.value.trim();if(!note){internalNoteError.textContent="Enter an internal note before saving.";internalNoteError.classList.remove("hidden");internalNoteText.focus();return;}const topicId=internalNoteTopicId;saveInternalNote.disabled=true;cancelInternalNote.disabled=true;saveInternalNote.textContent="Summarizing…";internalNoteError.classList.add("hidden");try{await api(`/api/topics/${topicId}/internal-notes`,{method:"POST",body:JSON.stringify({note})});closeInternalNote();show("Internal note saved and merged into the non-Zoom summary.");await topics();}catch(error){internalNoteError.textContent=error.message;internalNoteError.classList.remove("hidden");}finally{saveInternalNote.textContent="Summarize & Save";saveInternalNote.disabled=false;cancelInternalNote.disabled=false;}};
document.querySelectorAll("nav button").forEach(button=>button.onclick=()=>render(button.dataset.view));
syncButton.onclick=event=>work(event.target,async()=>{const result=await api("/api/sync-runs",{method:"POST"});if(result.auth_required){await render();show("Sync stopped: Zoom authorization has expired. Use Reconnect Zoom above, then sync again.",true);return;}const extraction=result.topic_extraction||{};const archive=result.knowledge_archive||{};show(`Sync complete: ${result.channels} channels checked, ${result.messages} new or changed messages${result.errors.length?`, ${result.errors.length} errors`:""}. Recent topics: ${extraction.topics||0} created. Mature topics archived: ${archive.archived_topics||0}.`);await render();},{label:"Syncing…",title:"Syncing channels, extracting topics, and archiving knowledge",detail:"Fetching new Zoom Chat messages, extracting recent conversation topics, and moving eligible completed discussions into the Knowledge Base."});
render();
