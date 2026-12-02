/* 虚机镜像块缓存演示前端（原生 JS，无构建步骤） */
"use strict";

const $ = (sel) => document.querySelector(sel);
const api = async (path, opts) => {
  const resp = await fetch(path, opts);
  const text = await resp.text();
  let body;
  try { body = text ? JSON.parse(text) : {}; } catch { body = { raw: text }; }
  if (!resp.ok) throw Object.assign(new Error(body.reason || resp.statusText), { body });
  return body;
};
const post = (path, body) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

let META = { block_count: 0, capacity: 0 };
let STATE = null;
let SOURCE = { host: null, resident: [] };
const selected = new Set();

async function loadMeta() {
  META = await api("/api/meta");
  $("#meta").textContent =
    `共 ${META.block_count} 个块 · 缓存容量 ${META.capacity} 块 · 源站 ${META.origin}` +
    (META.handover?.enabled ? ` · 交接源 ${META.handover.source}` : " · 未配置交接源");
  if (META.handover?.enabled) {
    $("#handoverDelay").value = META.handover.default_delay ?? 0.5;
  } else {
    $("#btnHandover").disabled = true;
    $("#btnHandover").title = "未配置 PEER_URL，无法交接";
  }
  renderBlockGrid();
  renderOriginTableSkeleton();
}

async function loadSource() {
  if (!META.handover?.enabled) return;
  try {
    SOURCE = await api("/api/handover/source");
    $("#sourceSummary").textContent =
      `源机 ${SOURCE.host} 驻留 ${SOURCE.resident.length} 块：${SOURCE.resident.join(", ") || "（空）"}`;
  } catch (e) {
    SOURCE = { host: null, resident: [] };
    $("#sourceSummary").textContent = `源机不可用：${e.message}`;
  }
}

async function refreshState() {
  STATE = await api("/api/state");
  await loadSource();
  renderBlockGrid();
  renderCacheTable();
  renderOriginTable();
  renderEvents();
}

function entryMap() {
  const m = new Map();
  for (const e of STATE.entries) m.set(e.block, e);
  return m;
}
function inflightMap() {
  const m = new Map();
  for (const j of STATE.inflight) m.set(j.block, j);
  return m;
}

function renderBlockGrid() {
  if (!META.block_count) return;
  const grid = $("#blockGrid");
  const entries = STATE ? entryMap() : new Map();
  const inflight = STATE ? inflightMap() : new Map();
  grid.innerHTML = "";
  for (let i = 0; i < META.block_count; i++) {
    const e = entries.get(i);
    const job = inflight.get(i);
    const card = document.createElement("div");
    let cls = "block-card";
    let kindLabel = "空位";
    if (job) { cls += " inflight"; kindLabel = `回源中: ${job.reason}`; }
    else if (e) {
      cls += ` ${e.kind}`;
      if (e.kind === "prewarm" && e.used) cls += " prewarm-used";
      kindLabel = e.kind === "startup" ? "启动用块"
        : e.kind === "handover" ? "交接块"
        : (e.used ? "预热块(已读)" : "预热块");
    }
    if (selected.has(i)) cls += " selected";
    if (SOURCE.resident.includes(i)) cls += " on-a";
    card.className = cls;
    const st = STATE?.stats?.[i] || {};
    card.innerHTML = `
      <input type="checkbox" ${selected.has(i) ? "checked" : ""} />
      <div class="idx">#${i}</div>
      <div class="kind">${kindLabel}</div>
      <div class="stat">命中 ${st.hits || 0} · 回源 ${st.fetches || 0} · 失败 ${st.fetch_failures || 0}</div>`;
    card.querySelector("input").addEventListener("change", (ev) => {
      ev.stopPropagation();
      ev.target.checked ? selected.add(i) : selected.delete(i);
      card.classList.toggle("selected", ev.target.checked);
    });
    card.addEventListener("click", () => {
      const cb = card.querySelector("input");
      cb.checked = !cb.checked;
      cb.dispatchEvent(new Event("change"));
    });
    grid.appendChild(card);
  }
}

function renderCacheTable() {
  const tbody = $("#cacheTable tbody");
  tbody.innerHTML = "";
  const entries = entryMap();
  $("#cacheSummary").innerHTML =
    `已用 <b>${STATE.used}</b> / ${STATE.capacity} 块` +
    ((STATE.reserved ?? 0) > STATE.used ? `（含在途/交接预留共 ${STATE.reserved}）` : "");
  const bar = document.createElement("div");
  bar.className = "bar";
  bar.innerHTML = `<div style="width:${Math.min(100, (STATE.reserved / STATE.capacity) * 100)}%"></div>`;
  $("#cacheSummary").appendChild(bar);

  for (const h of STATE.handovers || []) {
    const div = document.createElement("div");
    div.className = "handover-progress";
    div.textContent =
      `交接 ${h.id}：选中 ${h.targets.length} 块，需从 A 取 ${h.needed.length} 块，` +
      `已收到 ${h.received.length} 块（预留 ${h.held_slots.length} 槽），` +
      `已用 ${h.elapsed.toFixed(2)}s（尚未提交）`;
    $("#cacheSummary").appendChild(div);
  }
  for (const e of STATE.entries) {
    const kindLabel = e.kind === "startup" ? '<span class="ok">启动用</span>'
      : e.kind === "handover" ? '<span class="handover-tag">交接</span>' : "预热";
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>#${e.block}</td>
      <td>${kindLabel}</td>
      <td>${e.used ? "是" : "否"}</td>
      <td>${e.bytes}</td>
      <td>${new Date(e.last_read_at * 1000).toLocaleTimeString()}</td>
      <td></td>`;
    const td = tr.lastElementChild;
    const readBtn = document.createElement("button");
    readBtn.className = "small";
    readBtn.textContent = "启动读";
    readBtn.onclick = () => startupRead(e.block);
    const evictBtn = document.createElement("button");
    evictBtn.className = "small";
    evictBtn.textContent = "淘汰";
    evictBtn.style.marginLeft = "6px";
    evictBtn.onclick = async () => { await post(`/api/blocks/${e.block}/evict`); refreshState(); };
    td.append(readBtn, evictBtn);
    tbody.appendChild(tr);
  }
}

function renderOriginTableSkeleton() {
  const tbody = $("#originTable tbody");
  tbody.innerHTML = "";
  for (let i = 0; i < META.block_count; i++) {
    const tr = document.createElement("tr");
    tr.id = `origin-row-${i}`;
    tr.innerHTML = `
      <td>#${i}</td>
      <td><input type="number" min="0" step="0.5" class="delay" value="0" /></td>
      <td><input type="number" min="0" step="1" class="fails" value="0" /></td>
      <td><input type="checkbox" class="failing" /></td>
      <td class="fetch-count">-</td>
      <td><button class="small apply">应用</button></td>`;
    tr.querySelector(".apply").onclick = async () => {
      const body = {
        delay_seconds: Number(tr.querySelector(".delay").value),
        fail_times: Number(tr.querySelector(".fails").value),
        failing: tr.querySelector(".failing").checked,
      };
      await post(`/api/origin/blocks/${i}/config`, body);
      await refreshState();
    };
    tbody.appendChild(tr);
  }
}

function renderOriginTable() {
  const cfg = STATE.origin_config?.blocks || {};
  const counts = STATE.origin_stats?.per_block || {};
  for (let i = 0; i < META.block_count; i++) {
    const tr = $(`#origin-row-${i}`);
    if (!tr) continue;
    const c = cfg[String(i)] || {};
    if (document.activeElement !== tr.querySelector(".delay"))
      tr.querySelector(".delay").value = c.delay_seconds ?? 0;
    if (document.activeElement !== tr.querySelector(".fails"))
      tr.querySelector(".fails").value = c.fail_times ?? 0;
    tr.querySelector(".failing").checked = !!c.failing;
    tr.querySelector(".fetch-count").textContent = counts[String(i)] ?? 0;
  }
}

function renderEvents() {
  const box = $("#eventLog");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 20;
  box.innerHTML = "";
  for (const ev of STATE.events) {
    const div = document.createElement("div");
    div.className = `ev ${ev.event}`;
    const detail = Object.entries(ev)
      .filter(([k]) => !["ts", "event", "block"].includes(k))
      .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
      .join("  ");
    div.innerHTML = `
      <span class="ts">${new Date(ev.ts * 1000).toLocaleTimeString()}</span>
      <span class="name">${ev.event}${ev.block !== undefined ? ` #${ev.block}` : ""}</span>
      <span class="detail">${detail}</span>`;
    box.appendChild(div);
  }
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function showReadResult(idx, result) {
  const box = $("#readResult");
  const status =
    result.result === "hit" ? '<span class="ok">命中缓存</span>'
    : result.result === "miss" ? '<span class="warn">未命中，已回源</span>'
    : '<span class="bad">回源失败</span>';
  let html = `
    <div class="kv">
      <b>块</b><span>#${idx}</span>
      <b>结果</b><span>${status}</span>
      <b>共用回源</b><span>${result.shared_inflight ? "是（与慢预热共用同一回源）" : "否"}</span>
      <b>预热转换</b><span>${result.converted_from_prewarm ? "是，预热块 → 启动用块" : "—"}</span>
      <b>发生回源</b><span>${result.origin_fetch ? "是" : "否"}</span>`;
  if (result.store_no_slot)
    html += `<b>槽位</b><span class="warn">无可用槽位，已返回字节但未入缓存</span>`;
  if (result.error) html += `<b>错误</b><span class="bad">${escapeHtml(result.error)}</span>`;
  html += `</div>`;
  if (result.content) {
    html += `
      <b>读出内容（${result.content.bytes} 字节，前 128 字节预览）</b>
      <pre>${escapeHtml(result.content.preview)}</pre>
      <details><summary>完整内容（Base64）</summary><pre>${result.content.base64}</pre></details>`;
  }
  box.innerHTML = html;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function startupRead(idx) {
  try {
    const result = await api(`/api/blocks/${idx}`);
    await showReadResult(idx, result);
  } catch (e) {
    $("#readResult").innerHTML = `<span class="bad">请求失败: ${escapeHtml(e.message)}</span>`;
  }
  await refreshState();
}

$("#selectAll").addEventListener("change", (ev) => {
  selected.clear();
  if (ev.target.checked) for (let i = 0; i < META.block_count; i++) selected.add(i);
  refreshState();
});
$("#btnPrewarm").onclick = async () => {
  if (!selected.size) return alert("请先选择块");
  await post("/api/prewarm", { blocks: [...selected] });
  await refreshState();
};
$("#btnStartup").onclick = async () => {
  if (!selected.size) return alert("请先选择块");
  for (const idx of [...selected].sort((a, b) => a - b)) await startupRead(idx);
};
$("#btnHandover").onclick = async () => {
  if (!selected.size) return alert("请先选择要交接的块");
  const blocks = [...selected].sort((a, b) => a - b);
  const delay = Number($("#handoverDelay").value) || 0;
  const box = $("#handoverResult");
  box.innerHTML = `<span class="warn">交接进行中（${blocks.length} 块，延迟 ${delay}s/块）…</span>`;
  try {
    const r = await post("/api/handover", { blocks, delay_seconds: delay });
    box.innerHTML = describeHandover(r);
  } catch (e) {
    box.innerHTML = `<span class="bad">交接请求失败: ${escapeHtml(e.message)}</span>`;
  }
  await refreshState();
};

function describeHandover(r) {
  const ok = r.action === "committed";
  let html = `<div class="kv">
    <b>交接批次</b><span>${r.id || "—"}</span>
    <b>结果</b><span>${ok ? '<span class="ok">整批提交</span>' : '<span class="bad">拒绝/失败，未写入任何块</span>'}</span>
    <b>原因</b><span>${escapeHtml(r.reason || "—")}</span>
    <b>源机</b><span>${escapeHtml(r.source || "—")}</span>`;
  if (r.detail) html += `<b>说明</b><span>${escapeHtml(r.detail)}</span>`;
  if (r.missing_blocks?.length) html += `<b>缺块</b><span class="bad">${r.missing_blocks.join(", ")}</span>`;
  if (r.committed_blocks) html += `<b>本次写入</b><span>${r.committed_blocks.join(", ") || "（无，均已在 B）"}</span>`;
  if (r.already_resident) html += `<b>B 已有</b><span>${r.already_resident.join(", ") || "—"}</span>`;
  html += `<b>回源</b><span>${r.fetched_from_origin ? "是" : "否，全程未回源"}</span></div>`;
  return html;
}
$("#btnReset").onclick = async () => {
  await post("/api/reset", {});
  selected.clear();
  $("#readResult").textContent = "已重置。";
  await refreshState();
};

let timer = null;
function setupAutoRefresh() {
  if (timer) clearInterval(timer);
  if ($("#autoRefresh").checked) timer = setInterval(refreshState, 1000);
}
$("#autoRefresh").addEventListener("change", setupAutoRefresh);

(async function main() {
  await loadMeta();
  await refreshState();
  setupAutoRefresh();
})().catch((e) => { $("#meta").textContent = `初始化失败: ${e.message}`; });