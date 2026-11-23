"use strict";

const $ = (id) => document.getElementById(id);
let selected = null;
let lastActual = null;

// 分段视图状态
let meta = { per_segment: 128, segment_count: 0, block_count: 0 };
let currentSegment = 0;
let segmentData = null;
let refreshing = false;       // 合并刷新，避免请求堆积
let refreshToken = 0;         // 过期响应保护：切段后丢弃旧响应

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
  return body;
}

function log(msg, cls = "") {
  const line = document.createElement("div");
  line.innerHTML = `<span class="t">${new Date().toLocaleTimeString()}</span> ` +
    `<span class="${cls}">${msg}</span>`;
  const box = $("log");
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

function fmt(n) {
  return Number(n).toLocaleString("en-US");
}

function segmentOfBlock(index) {
  return Math.floor(index / meta.per_segment);
}

function renderGrid(seg) {
  const grid = $("grid");
  const blocks = seg.blocks;
  if (grid.children.length !== blocks.length) {
    grid.innerHTML = "";
    blocks.forEach((state, k) => {
      const index = seg.start_block + k;
      const cell = document.createElement("div");
      cell.className = `cell ${state}`;
      cell.textContent = index;
      cell.title = `块 ${index}：${state}`;
      cell.dataset.index = index;
      cell.addEventListener("click", () => selectBlock(index));
      grid.appendChild(cell);
    });
  }
  blocks.forEach((state, k) => {
    const index = seg.start_block + k;
    const cell = grid.children[k];
    cell.className = `cell ${state}${index === selected ? " selected" : ""}`;
    cell.title = `块 ${index}：${state}`;
  });
}

function renderSegmentInfo(seg) {
  $("seg-info").textContent =
    `段 ${seg.segment + 1} / ${seg.segment_count}：块 ${seg.start_block}–${seg.end_block - 1}` +
    `（共 ${seg.blocks.length} 块，全盘 ${seg.block_count} 块 × 4 KiB）`;
  $("btn-prev-seg").disabled = seg.segment <= 0;
  $("btn-next-seg").disabled = seg.segment >= seg.segment_count - 1;

  const errBox = $("seg-error");
  if (seg.errors && seg.errors.length) {
    errBox.hidden = false;
    errBox.textContent =
      "读盘失败块（下次刷新自动重试）：" +
      seg.errors.map((e) => `#${e.index} ${e.message}`).join("；");
  } else {
    errBox.hidden = true;
    errBox.textContent = "";
  }
}

async function loadSegment(segIndex, { quiet = false } = {}) {
  if (meta.segment_count === 0) return;
  const target = Math.min(Math.max(segIndex, 0), meta.segment_count - 1);
  const token = ++refreshToken;
  currentSegment = target;
  try {
    const seg = await api(`/api/segments/${target}`);
    if (token !== refreshToken) return; // 已切到别的段，丢弃过期响应
    segmentData = seg;
    renderSegmentInfo(seg);
    renderGrid(seg);
  } catch (err) {
    if (!quiet) log(`段 ${target} 刷新失败：${err.message}`, "warn");
  }
}

async function selectBlock(i) {
  selected = i;
  $("sel-index").textContent = i;
  [...$("grid").children].forEach((c) =>
    c.classList.toggle("selected", Number(c.dataset.index) === i)
  );
  await refreshBlockDetail();
}

async function refreshBlockDetail() {
  if (selected === null) return;
  try {
    const info = await api(`/api/blocks/${selected}`);
    $("sel-state").textContent = info.state;
    $("sel-hex").textContent = info.hex.slice(0, 256) +
      (info.hex.length > 256 ? " …（截断显示）" : "");
    $("sel-ascii").textContent = info.ascii_preview;
  } catch (err) {
    log(`读取块 ${selected} 失败：${err.message}`, "warn");
  }
}

async function refresh() {
  if (refreshing) return; // 上一轮还没结束就跳过本轮，保证持续写入下也能完成
  refreshing = true;
  try {
    let status;
    try {
      status = await api("/api/status"); // 轻量：不含逐块状态，不扫整盘
    } catch (err) {
      log(`状态刷新失败：${err.message}`, "warn");
      return;
    }
    meta = status.segments;
    $("seg-size").textContent = meta.per_segment;

    const s = status.stats;
    $("f-path").textContent = s.path;
    $("f-capacity").textContent = `${fmt(s.capacity_bytes)} B`;
    $("f-actual").textContent = `${fmt(s.actual_bytes)} B`;

    const r = status.reclaim;
    $("f-reclaimed").textContent = `${fmt(r.reclaimed_bytes)} B`;
    const denom = r.total_blocks || 1;
    const pct = Math.round((r.scanned_blocks / denom) * 100);
    $("bar-fill").style.width = `${pct}%`;
    $("progress-text").textContent =
      `${r.scanned_blocks} / ${r.total_blocks} 块（${pct}%），打洞 ${r.punched_blocks}`;
    $("r-scanned").textContent = r.scanned_blocks;
    $("r-punched").textContent = r.punched_blocks;
    $("r-skipped").textContent = r.skipped_data_blocks;
    $("r-before-after").textContent =
      `${fmt(r.actual_bytes_before)} / ${fmt(r.actual_bytes_now)}`;
    $("r-error").textContent = r.error || "-";

    let stateText = "空闲";
    if (r.running) stateText = r.cancel_requested ? "正在停止…" : "回收进行中…";
    else if (r.finished) stateText = r.cancel_requested ? "已中断（已打的洞保留）" : "回收完成";
    $("reclaim-state").textContent = stateText;
    $("btn-start").disabled = r.running;
    $("btn-cancel").disabled = !r.running;

    if (lastActual !== null && lastActual !== s.actual_bytes) {
      const delta = s.actual_bytes - lastActual;
      log(`宿主实占变化：${fmt(lastActual)} → ${fmt(s.actual_bytes)} B（${delta > 0 ? "+" : ""}${fmt(delta)}）`);
    }
    lastActual = s.actual_bytes;

    // 只取当前段（缓存命中时未变块不读盘）
    if (currentSegment >= meta.segment_count) currentSegment = meta.segment_count - 1;
    await loadSegment(currentSegment, { quiet: true });
  } finally {
    refreshing = false;
  }
}

async function jumpToBlock() {
  const raw = $("jump-input").value.trim();
  if (raw === "") return;
  const index = Number(raw);
  if (!Number.isInteger(index) || index < 0 || index >= meta.block_count) {
    log(`块号越界：合法范围 0..${meta.block_count - 1}`, "warn");
    return;
  }
  const seg = segmentOfBlock(index);
  if (seg !== currentSegment || segmentData === null) {
    await loadSegment(seg);
  }
  await selectBlock(index);
  log(`跳转到块 ${index}（段 ${seg + 1}/${meta.segment_count}）`);
}

async function busy(fn, okMsg) {
  try {
    await fn();
    if (okMsg) log(okMsg, "ok");
    await refresh();
    await refreshBlockDetail();
  } catch (err) {
    log(err.message, "warn");
  }
}

$("btn-prev-seg").addEventListener("click", () =>
  loadSegment(currentSegment - 1).then(() => log(`切换到段 ${currentSegment + 1}`))
);
$("btn-next-seg").addEventListener("click", () =>
  loadSegment(currentSegment + 1).then(() => log(`切换到段 ${currentSegment + 1}`))
);
$("btn-refresh").addEventListener("click", () =>
  loadSegment(currentSegment).then(() => log("已手动刷新当前段"))
);
$("btn-jump").addEventListener("click", jumpToBlock);
$("jump-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") jumpToBlock();
});

$("btn-start").addEventListener("click", () =>
  busy(async () => {
    const r = await api("/api/reclaim/start", { method: "POST" });
    log(`发起回收，起始实占 ${fmt(r.actual_bytes_before)} B`);
  })
);
$("btn-cancel").addEventListener("click", () =>
  busy(async () => {
    await api("/api/reclaim/cancel", { method: "POST" });
    log("已请求中断，等待当前块处理完…", "warn");
  })
);
$("btn-read").addEventListener("click", () =>
  busy(async () => {
    if (selected === null) throw new Error("请先在网格中选择一个块");
    const info = await api(`/api/blocks/${selected}/read`, { method: "POST" });
    log(`读块 ${selected}：状态=${info.state}，前 16 字节=${info.hex.slice(0, 32)}`);
  })
);
$("btn-write-zero").addEventListener("click", () =>
  busy(async () => {
    if (selected === null) throw new Error("请先在网格中选择一个块");
    await api(`/api/blocks/${selected}/write-pattern/zero`, { method: "POST" });
    log(`写块 ${selected}：4KiB 全零（已分配零块，可被回收）`);
  })
);
$("btn-write-data").addEventListener("click", () =>
  busy(async () => {
    if (selected === null) throw new Error("请先在网格中选择一个块");
    await api(`/api/blocks/${selected}/write-pattern/data`, { method: "POST" });
    log(`写块 ${selected}：非零图案（不会被回收）`);
  })
);
$("btn-write-hex").addEventListener("click", () =>
  busy(async () => {
    if (selected === null) throw new Error("请先在网格中选择一个块");
    const hex = $("hex-input").value.trim();
    await api(`/api/blocks/${selected}/write`, {
      method: "POST",
      body: JSON.stringify({ hex }),
    });
    log(`写块 ${selected}：自定义 Hex 共 ${hex.length / 2} 字节`);
  })
);

refresh().then(() => log("页面就绪，镜像已加载（仅按段刷新，不再扫整盘）"));
setInterval(() => {
  if ($("auto-refresh").checked) refresh();
}, 1000);
