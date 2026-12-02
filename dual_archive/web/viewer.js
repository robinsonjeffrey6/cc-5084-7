'use strict';

const canvas = document.getElementById('canvas');
const ctx = canvas.getContext('2d');
const statusEl = document.getElementById('status');
const verificationEl = document.getElementById('verification');
const sampleEmptyEl = document.getElementById('sampleEmpty');
const sampleDataEl = document.getElementById('sampleData');
const probeBarEl = document.getElementById('probeBar');
const probeResultsEl = document.getElementById('probeResults');
const statsEl = document.getElementById('stats');
const gridToggle = document.getElementById('gridToggle');
const faultToggle = document.getElementById('faultToggle');
const prefetchToggle = document.getElementById('prefetchToggle');
const missingBlockInput = document.getElementById('missingBlockInput');
const regionNameInput = document.getElementById('regionNameInput');
const saveRegionBtn = document.getElementById('saveRegionBtn');
const clearRegionBtn = document.getElementById('clearRegionBtn');
const regionStatusEl = document.getElementById('regionStatus');
const regionReportEl = document.getElementById('regionReport');
const requestListEl = document.getElementById('requestList');
const indexInfoEl = document.getElementById('indexInfo');
const zoomSeg = document.getElementById('zoomSeg');

const ui = {
  archive: null,
  layer: 'preview',
  point: null,
  sample: null,
  images: {},
  showGrid: true,
  simulateFault: false,
  zoom: 'fit',
  region: null, // { rect, result, overlayImage, savedId }
  drag: null,
  marquee: null,
  busy: false,
};

const LAYER_URLS = {
  preview: '/preview.png',
  proxy: '/proxy.png',
  full: '/reconstruct.png',
};

function signed(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (number > 0) return `+${number}`;
  return String(number);
}

function deltaClass(value) {
  if (value > 0) return 'pos';
  if (value < 0) return 'neg';
  return 'zero';
}

function formatPixelBytes(reading) {
  if (!reading || !reading.canonical_bytes_hex) return '—';
  return reading.canonical_bytes_hex.match(/.{2}/g).join(' ').toUpperCase();
}

function channelNames(count) {
  const names = ['Y', 'YA', 'RGB', 'RGBA'];
  return (ui.archive && ui.archive.channel_order.split('')) || names[count - 1].split('');
}

function loadImage(src) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error(`无法加载图像: ${src.slice(0, 80)}`));
    image.src = src;
  });
}

async function apiGet(route) {
  const response = await fetch(route);
  const data = await response.json();
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

async function apiPost(route, payload) {
  const response = await fetch(route, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
  const data = await response.json();
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

function drawCheckerboard() {
  const size = 8;
  for (let y = 0; y < canvas.height; y += size) {
    for (let x = 0; x < canvas.width; x += size) {
      ctx.fillStyle = ((x / size + y / size) & 1) ? '#26324f' : '#1b2440';
      ctx.fillRect(x, y, size, size);
    }
  }
}

function drawGrid() {
  const archive = ui.archive;
  if (!archive || !ui.showGrid) return;
  const block = archive.block_size;
  ctx.save();
  ctx.lineWidth = 1;
  ctx.strokeStyle = 'rgba(248, 113, 113, 0.85)';
  ctx.setLineDash([]);
  ctx.beginPath();
  for (let x = block; x < canvas.width; x += block) {
    ctx.moveTo(x + 0.5, 0);
    ctx.lineTo(x + 0.5, canvas.height);
  }
  for (let y = block; y < canvas.height; y += block) {
    ctx.moveTo(0, y + 0.5);
    ctx.lineTo(canvas.width, y + 0.5);
  }
  ctx.stroke();

  const base = archive.base_grid;
  ctx.strokeStyle = 'rgba(96, 165, 250, 0.9)';
  ctx.setLineDash([4, 3]);
  ctx.beginPath();
  for (let x = base.origin_x + base.tile_width; x < canvas.width; x += base.tile_width) {
    ctx.moveTo(x + 0.5, 0);
    ctx.lineTo(x + 0.5, canvas.height);
  }
  for (let y = base.origin_y + base.tile_height; y < canvas.height; y += base.tile_height) {
    ctx.moveTo(0, y + 0.5);
    ctx.lineTo(canvas.width, y + 0.5);
  }
  ctx.stroke();
  ctx.restore();
}

function drawMarker(x, y, label, color, selected = false) {
  ctx.save();
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = selected ? 2 : 1.4;
  ctx.beginPath();
  ctx.arc(x + 0.5, y + 0.5, selected ? 4.5 : 3.2, 0, Math.PI * 2);
  ctx.stroke();
  if (selected) {
    ctx.beginPath();
    ctx.moveTo(x - 7, y + 0.5);
    ctx.lineTo(x + 8, y + 0.5);
    ctx.moveTo(x + 0.5, y - 7);
    ctx.lineTo(x + 0.5, y + 8);
    ctx.stroke();
  }
  if (label) {
    const text = label;
    ctx.font = 'bold 10px ui-monospace, monospace';
    const width = ctx.measureText(text).width + 6;
    const labelX = Math.min(canvas.width - width - 1, Math.max(1, x + 6));
    const labelY = Math.max(11, y - 7);
    ctx.fillStyle = 'rgba(15,23,42,0.88)';
    ctx.fillRect(labelX - 2, labelY - 9, width, 13);
    ctx.fillStyle = color;
    ctx.fillText(text, labelX, labelY + 1);
  }
  ctx.restore();
}

function drawRectLabel(rect, text, color) {
  ctx.save();
  ctx.font = 'bold 10px ui-monospace, monospace';
  const width = ctx.measureText(text).width + 8;
  const labelX = Math.min(canvas.width - width - 1, Math.max(1, rect.x));
  const labelY = Math.max(12, rect.y - 4);
  ctx.fillStyle = 'rgba(15,23,42,0.9)';
  ctx.fillRect(labelX - 2, labelY - 10, width, 14);
  ctx.fillStyle = color;
  ctx.fillText(text, labelX + 2, labelY + 1);
  ctx.restore();
}

function drawWaitingRect(rect) {
  const { x, y, width: w, height: h } = rect;
  ctx.save();
  ctx.fillStyle = 'rgba(248, 113, 113, 0.22)';
  ctx.fillRect(x, y, w, h);
  ctx.beginPath();
  ctx.rect(x, y, w, h);
  ctx.clip();
  ctx.strokeStyle = 'rgba(252, 165, 165, 0.95)';
  ctx.lineWidth = 1;
  const gap = 6;
  for (let d = -h; d < w + h; d += gap) {
    ctx.beginPath();
    ctx.moveTo(x + d, y + h);
    ctx.lineTo(x + d + h, y);
    ctx.stroke();
  }
  ctx.restore();
  ctx.save();
  ctx.strokeStyle = '#f87171';
  ctx.setLineDash([3, 2]);
  ctx.lineWidth = 1.4;
  ctx.strokeRect(x + 0.5, y + 0.5, Math.max(0, w - 1), Math.max(0, h - 1));
  ctx.restore();
  if (w >= 8 && h >= 8) drawRectLabel(rect, '缺块·等待', '#fca5a5');
}

function drawRegionOverlay() {
  const region = ui.region;
  if (!region || !region.result) return;
  const { rect, result, overlayImage } = region;
  if (overlayImage) {
    ctx.drawImage(overlayImage, rect.x, rect.y, rect.width, rect.height);
  }
  (result.waiting_rects || []).forEach(drawWaitingRect);

  const statusColor = result.status === 'exact'
    ? '#34d399'
    : result.status === 'partial'
      ? '#fbbf24'
      : '#f87171';
  ctx.save();
  ctx.strokeStyle = statusColor;
  ctx.lineWidth = 2;
  ctx.setLineDash([]);
  ctx.strokeRect(rect.x + 1, rect.y + 1, rect.width - 2, rect.height - 2);
  ctx.restore();
  drawRectLabel(
    rect,
    `精确选区 ${rect.width}×${rect.height} · ${result.status === 'exact' ? '已恢复' : result.status === 'partial' ? '部分恢复' : '未恢复'}`,
    statusColor,
  );
}

function drawMarquee() {
  const marquee = ui.marquee;
  if (!marquee) return;
  const { x, y, width: w, height: h } = marquee;
  ctx.save();
  ctx.fillStyle = 'rgba(96, 165, 250, 0.12)';
  ctx.fillRect(x, y, w, h);
  ctx.strokeStyle = '#93c5fd';
  ctx.lineWidth = 1.5;
  ctx.setLineDash([5, 3]);
  ctx.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1);
  ctx.restore();
  drawRectLabel(marquee, `选区 ${w}×${h}`, '#bfdbfe');
}

function draw() {
  if (!ui.archive) return;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  drawCheckerboard();
  const image = ui.images[ui.layer];
  if (image) ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
  drawGrid();

  const probes = ui.archive.probe_points || [];
  probes.forEach((point) => {
    const selected = ui.point && ui.point.x === point.x && ui.point.y === point.y;
    drawMarker(point.x, point.y, point.label, '#fbbf24', Boolean(selected));
  });
  if (ui.point && !probes.some((p) => p.x === ui.point.x && p.y === ui.point.y)) {
    drawMarker(ui.point.x, ui.point.y, '', '#f472b6', true);
  }
  drawRegionOverlay();
  drawMarquee();
}

function applyZoom() {
  if (ui.zoom === 'fit') {
    canvas.style.width = '';
    canvas.style.maxWidth = '100%';
  } else {
    const factor = Number(ui.zoom);
    canvas.style.maxWidth = 'none';
    canvas.style.width = `${canvas.width * factor}px`;
  }
  document.querySelectorAll('#zoomSeg button').forEach((button) => {
    button.classList.toggle('active', button.dataset.zoom === ui.zoom);
  });
}

async function switchLayer(layer) {
  ui.layer = layer;
  document.querySelectorAll('[data-layer]').forEach((button) => {
    button.classList.toggle('active', button.dataset.layer === layer);
  });
  try {
    if (!ui.images[layer]) {
      ui.images[layer] = await loadImage(`${LAYER_URLS[layer]}?v=${Date.now()}`);
    }
    draw();
  } catch (error) {
    statusEl.textContent = `图层加载失败：${error.message}`;
    statusEl.className = 'status bad';
  }
}

function renderVerification(state) {
  const report = state.verification || {};
  statusEl.textContent = report.ok
    ? `校验通过 · ${state.width}×${state.height} ${state.channel_order} u${state.bit_depth} · ${report.correction_blocks} 个修正块`
    : '归档校验失败：基图/修正层错配或损坏';
  statusEl.className = `status ${report.ok ? 'ok' : 'bad'}`;

  const errors = (report.errors || [])
    .map((error) => `<li>${escapeHtml(error)}</li>`)
    .join('');
  verificationEl.innerHTML = `
    <span class="badge ${report.ok ? 'good' : 'bad'}">${report.ok ? '正确组合：逐位还原' : '错配/篡改：拒绝'}</span>
    ${errors ? `<div class="error-box" style="margin-top:10px"><ul style="margin:0;padding-left:18px">${errors}</ul></div>` : ''}
    <dl class="meta">
      <dt>源图像摘要</dt><dd>${escapeHtml(report.source_digest || state.source?.source_digest || '—')}</dd>
      <dt>重建摘要</dt><dd>${escapeHtml(report.reconstructed_digest || '—')}</dd>
      <dt>解码预览摘要</dt><dd>${escapeHtml(report.preview_pixel_digest || '—')}</dd>
      <dt>修正块数</dt><dd>${report.correction_blocks ?? '—'}</dd>
    </dl>
  `;
}

function renderStats(stats) {
  const rows = Object.entries(stats || {})
    .map(([key, value]) => `${key.padEnd(28, ' ')} ${typeof value === 'number' ? value.toLocaleString('en-US') : value}`)
    .join('\n');
  statsEl.textContent = rows || '暂无统计';
}

function renderProbeBar(probes) {
  probeBarEl.innerHTML = '';
  probes.forEach((point) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'probe-btn';
    button.dataset.x = point.x;
    button.dataset.y = point.y;
    button.innerHTML = `<strong>${escapeHtml(point.label || 'P')}</strong> · (${point.x}, ${point.y})<br><span class="muted">${escapeHtml(point.reason || '跨块半透明像素')}</span>`;
    button.addEventListener('click', () => selectPoint(point.x, point.y));
    probeBarEl.appendChild(button);
  });
}

function readingCard(title, reading, className) {
  if (!reading) {
    return `<div class="reading ${className} missing"><h3>${title}</h3><div class="muted">该读数不可用</div></div>`;
  }
  const names = channelNames(reading.channels || ui.archive.channels);
  const samples = (reading.samples || []).map((value, index) => `
    <span class="byte"><small>${escapeHtml(names[index] || index)}</small>${value}
      <span class="muted">/0x${String(value).toString(16).toUpperCase().padStart(reading.bit_depth === 16 ? 4 : 2, '0')}</span>
    </span>`).join('');
  return `
    <div class="reading ${className}">
      <h3><span>${title}</span><span class="muted">u${reading.bit_depth}</span></h3>
      <div class="samples">${samples}</div>
      <div class="mono">字节: ${escapeHtml(formatPixelBytes(reading))}</div>
    </div>`;
}

function differenceRow(label, values) {
  if (!values) return `<tr><td>${label}</td><td colspan="4" class="muted">—</td></tr>`;
  return `<tr><td>${label}</td>${values.map((value) => `<td class="${deltaClass(value)}">${signed(value)}</td>`).join('')}</tr>`;
}

function renderSample(data) {
  ui.sample = data;
  sampleEmptyEl.hidden = true;
  sampleDataEl.hidden = false;
  document.querySelectorAll('.probe-btn').forEach((button) => {
    button.classList.toggle('active', Number(button.dataset.x) === data.x && Number(button.dataset.y) === data.y);
  });

  if (data.error) {
    sampleDataEl.innerHTML = `<div class="error-box">${escapeHtml(data.error)}</div>`;
    return;
  }

  const block = data.block || {};
  const readings = data.readings || {};
  const names = channelNames(ui.archive.channels);
  const unverifiable = block.status === 'unverifiable';
  const diffs = data.differences || {};

  sampleDataEl.innerHTML = `
    ${unverifiable ? `<div class="warning">区域不可验证：${escapeHtml(block.error || data.unverifiable_reason || '基块断开')}</div>` : ''}
    <div class="readings">
      ${readingCard('色调代理 Proxy（普通缩略图）', readings.proxy, 'proxy')}
      ${readingCard('第一层预览 Preview（残差基准）', readings.preview, 'preview')}
      ${readingCard('完整恢复 Exact（预览+残差）', readings.exact, 'exact')}
    </div>
    <table class="diff">
      <thead><tr><th>样本差</th>${names.map((name) => `<th>${escapeHtml(name)}</th>`).join('')}</tr></thead>
      <tbody>
        ${differenceRow('Exact − Preview 基值（残差）', diffs.exact_minus_preview_expanded)}
        ${differenceRow('Exact − Proxy（整数级差）', diffs.exact_minus_proxy)}
        ${differenceRow('Proxy − Preview', diffs.proxy_minus_preview)}
      </tbody>
    </table>
    <dl class="meta">
      <dt>坐标</dt><dd>(${data.x}, ${data.y})</dd>
      <dt>修正块</dt><dd>${JSON.stringify(block.correction || [])} · ${escapeHtml(JSON.stringify(block.correction_rect || {}))}</dd>
      <dt>取回基区</dt><dd>${escapeHtml(JSON.stringify(block.base_region || {}))}</dd>
      <dt>覆盖基块</dt><dd>${escapeHtml(JSON.stringify(block.base_tiles || []))}</dd>
      <dt>局部=全图</dt><dd>${data.local_composition_matches_full_reconstruction === null ? '未比较（断块）' : data.local_composition_matches_full_reconstruction ? '是，逐样本相等' : '否'}</dd>
      <dt>残差</dt><dd>${escapeHtml(JSON.stringify(data.residuals_in_source_domain || []))}</dd>
      <dt>绑定摘要</dt><dd>${escapeHtml((data.binding && data.binding.preview_pixel_digest) || '—')}</dd>
    </dl>
  `;
}

async function fetchSample(x, y) {
  const fault = ui.simulateFault ? '&fault=missing-base' : '';
  const response = await fetch(`/api/sample?x=${encodeURIComponent(x)}&y=${encodeURIComponent(y)}${fault}`);
  return response.json();
}

async function selectPoint(x, y) {
  ui.point = { x, y };
  draw();
  try {
    const data = await fetchSample(x, y);
    renderSample(data);
  } catch (error) {
    renderSample({ error: error.message });
  }
  draw();
}

async function renderProbeSummary(probes) {
  const results = await Promise.all(probes.map(async (point) => {
    try {
      const data = await fetchSample(point.x, point.y);
      return { point, data };
    } catch (error) {
      return { point, error: error.message };
    }
  }));

  probeResultsEl.classList.remove('muted');
  probeResultsEl.innerHTML = `
    <table class="probe-table">
      <thead><tr><th>探针</th><th>Proxy 解码字节</th><th>Preview 解码字节</th><th>Exact 精确读数</th><th>Exact−Proxy</th><th>局部一致性</th></tr></thead>
      <tbody>
        ${results.map(({ point, data, error }) => {
          if (error || data.error) {
            return `<tr><td>${escapeHtml(point.label)}</td><td colspan="5" class="error-box">${escapeHtml(error || data.error)}</td></tr>`;
          }
          const proxy = data.readings.proxy ? data.readings.proxy.samples.join(',') : '—';
          const preview = data.readings.preview ? data.readings.preview.samples.join(',') : '—';
          const exact = data.readings.exact ? data.readings.exact.samples.join(',') : '不可验证';
          const delta = data.differences.exact_minus_proxy || [];
          const match = data.local_composition_matches_full_reconstruction === null
            ? '断块'
            : data.local_composition_matches_full_reconstruction ? '相等' : '不一致';
          return `<tr>
            <td><button type="button" class="small-btn" data-probe-select="${point.x},${point.y}">${escapeHtml(point.label)} (${point.x},${point.y})</button></td>
            <td><code>${escapeHtml(proxy)}</code></td>
            <td><code>${escapeHtml(preview)}</code></td>
            <td><code>${escapeHtml(exact)}</code></td>
            <td><code>${escapeHtml(JSON.stringify(delta))}</code></td>
            <td>${match}</td>
          </tr>`;
        }).join('')}
      </tbody>
    </table>
  `;
  probeResultsEl.querySelectorAll('[data-probe-select]').forEach((button) => {
    button.addEventListener('click', () => {
      const [x, y] = button.dataset.probeSelect.split(',').map(Number);
      selectPoint(x, y);
    });
  });
}

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

/* ---------------- 残差归档区域恢复 ---------------- */

function eventToImage(event) {
  const rect = canvas.getBoundingClientRect();
  const x = Math.floor(((event.clientX - rect.left) * canvas.width) / rect.width);
  const y = Math.floor(((event.clientY - rect.top) * canvas.height) / rect.height);
  return {
    x: Math.max(0, Math.min(canvas.width - 1, x)),
    y: Math.max(0, Math.min(canvas.height - 1, y)),
  };
}

function normalizedPixelRect(start, current) {
  const x0 = Math.min(start.x, current.x);
  const y0 = Math.min(start.y, current.y);
  const x1 = Math.max(start.x, current.x);
  const y1 = Math.max(start.y, current.y);
  return { x: x0, y: y0, width: Math.min(canvas.width - x0, x1 - x0 + 1), height: Math.min(canvas.height - y0, y1 - y0 + 1) };
}

function parseBlockInput(text) {
  return String(text || '')
    .split(/[;；]/)
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part) => {
      const parts = part.split(/[,，\s:]+/).filter(Boolean).map(Number);
      if (parts.length !== 2 || parts.some((n) => !Number.isInteger(n) || n < 0)) {
        throw new Error(`缺块坐标格式应为 bx,by（例如 3,2），收到：${part}`);
      }
      return parts;
    });
}

function collectRegionParams() {
  return {
    missing_blocks: parseBlockInput(missingBlockInput.value),
    missing_base_tiles: [],
    prefetch_neighbors: prefetchToggle.checked,
    prefetch_radius: 1,
  };
}

function setRegionBusy(busy, message) {
  ui.busy = busy;
  saveRegionBtn.disabled = busy;
  clearRegionBtn.disabled = busy;
  if (busy) {
    regionStatusEl.className = 'region-status';
    regionStatusEl.textContent = message || '残差归档内核正在计算依赖范围并读取修正块…';
  }
}

function renderRegionIdle() {
  regionStatusEl.className = 'region-status idle';
  regionStatusEl.textContent = '尚未选择区域：画布当前是独立预览层，未读取任何修正残差字节。';
  regionReportEl.innerHTML = '';
}

function renderRegionError(message) {
  regionStatusEl.className = 'region-status error';
  regionStatusEl.textContent = `残差归档失败：${message}`;
  regionReportEl.innerHTML = `
    <div class="error-box">控件由残差归档内核驱动；本次请求未产生精确像素，画布保留原有预览，未把预览伪装为精确结果。</div>`;
}

function statusPill(status) {
  const label = {
    ready: '就绪·精确',
    exact: '全部精确',
    partial: '部分恢复',
    waiting: '必须等待',
    missing_chunk: '缺少修正块',
    missing_base: '缺少基块',
    error: '校验失败',
  }[status] || status;
  return `<span class="status-pill ${escapeHtml(status)}">${escapeHtml(label)}</span>`;
}

function formatBytes(value) {
  if (value === null || value === undefined) return '—';
  return `${Number(value).toLocaleString('en-US')} B`;
}

function renderRegionReport(data, extra) {
  const coverage = data.coverage || {};
  const ledger = data.ledger || {};
  const cost = data.index_cost || {};
  const statusClass = data.status === 'exact' ? 'exact' : data.status === 'partial' ? 'partial' : 'waiting';
  const statusText = data.status === 'exact'
    ? `选区已切换为原始精度：${coverage.blocks_exact ?? 0}/${coverage.blocks_required ?? 0} 个修正块逐样本恢复，精确像素 ${coverage.pixels_exact}/${coverage.pixels_total}。`
    : data.status === 'partial'
      ? `部分恢复：${coverage.pixels_exact}/${coverage.pixels_total} 像素精确；${coverage.pixels_waiting} 像素落在缺失/不可用块内，已用斜线标出并保持预览。`
      : '选区全部依赖缺失：没有任何像素可声明为精确结果，区域已明确标记为未恢复。';

  let verificationHtml = '';
  if (extra && extra.savedId) {
    if (extra.contextVerified) {
      verificationHtml = `<div class="warning" style="border-color:rgba(52,211,153,.5);background:rgba(52,211,153,.1);color:#a7f3d0">
        已打开工程请求 ${escapeHtml(extra.savedId)}：独立上下文逐块摘要与本次残差重读一致（context verified）。</div>`;
    } else {
      verificationHtml = `<div class="error-box">打开请求 ${escapeHtml(extra.savedId)} 后上下文校验未通过：${escapeHtml(JSON.stringify(extra.mismatches || []))}</div>`;
    }
  }
  if (extra && extra.justSaved) {
    verificationHtml += `<div class="warning" style="border-color:rgba(52,211,153,.5);background:rgba(52,211,153,.1);color:#a7f3d0">区域请求与独立精确上下文已保存到归档目录（${escapeHtml(extra.savedId)}），可在下方列表再次打开验证。</div>`;
  }

  const blockRows = (data.blocks || []).map((block) => `
    <tr>
      <td><code>${JSON.stringify(block.block)}</code></td>
      <td>${statusPill(block.status)}</td>
      <td><code>${escapeHtml(JSON.stringify(block.rect))}</code></td>
      <td><code>${escapeHtml(JSON.stringify(block.intersection))}</code></td>
      <td><code>${block.byte_range ? `${block.byte_range.offset} + ${block.byte_range.length}` : '—'}</code></td>
      <td><code>${escapeHtml(JSON.stringify(block.base_tiles || []))}</code></td>
      <td>${block.reason ? escapeHtml(block.reason) : '—'}</td>
    </tr>`).join('');

  const prefetchRows = (data.prefetch_blocks || []).filter((b) => b.prefetch).map((block) => `
    <tr><td><code>${JSON.stringify(block.block)}</code></td><td>${statusPill(block.status)}</td>
    <td><code>${block.byte_range ? `${block.byte_range.offset} + ${block.byte_range.length}` : '—'}</code></td></tr>`).join('');

  const purposeRows = Object.entries(ledger.bytes_by_purpose || {})
    .map(([purpose, bytes]) => `<span class="byte">${escapeHtml(purpose)} <strong>${bytes}</strong> B</span>`)
    .join(' ');
  const rangeRows = (ledger.ranges || []).slice(0, 40).map((range) =>
    `<div>[${range.offset}, ${range.end}) ${range.length} B · ${escapeHtml(range.purpose)}${range.block ? ` · block ${JSON.stringify(range.block)}` : ''}</div>`
  ).join('');

  regionStatusEl.className = `region-status ${statusClass}`;
  regionStatusEl.textContent = statusText;
  regionReportEl.innerHTML = `
    ${verificationHtml}
    <div class="ledger-grid">
      <div class="cell"><span class="k">选区坐标（图像像素）</span><span class="v">${data.request.x},${data.request.y} ${data.request.width}×${data.request.height}</span></div>
      <div class="cell"><span class="k">本次修正流实际读取</span><span class="v">${formatBytes(ledger.total_bytes_read)} · ${ledger.range_count ?? 0} 段</span></div>
      <div class="cell"><span class="k">其中块载荷</span><span class="v">${formatBytes(ledger.payload_bytes_read)} · ${ledger.blocks_read_count ?? 0} 块</span></div>
      <div class="cell"><span class="k">占 correction.delta</span><span class="v">${ledger.fraction_of_correction_file_read !== null && ledger.fraction_of_correction_file_read !== undefined ? `${(ledger.fraction_of_correction_file_read * 100).toFixed(2)}%` : '—'}</span></div>
      <div class="cell"><span class="k">空间索引体积（序列化）</span><span class="v">${formatBytes(cost.index_serialized_bytes ?? cost.index_bytes)}</span></div>
      <div class="cell"><span class="k">建索引读取（头+表）</span><span class="v">${formatBytes(cost.index_load_bytes)}</span></div>
      <div class="cell"><span class="k">存储后端</span><span class="v">${escapeHtml(data.store_kind || cost.chunk_layout || '—')}</span></div>
      <div class="cell"><span class="k">读取耗时</span><span class="v">${ledger.elapsed_ms ?? '—'} ms</span></div>
    </div>
    <div class="mono" style="margin:4px 0 6px">按用途计量：${purposeRows || '—'}</div>
    <details open><summary class="muted" style="cursor:pointer">实际磁盘读盘范围（${(ledger.ranges || []).length} 段，仅前 40 段）</summary>
      <div class="range-list">${rangeRows || '无'}</div>
    </details>
    <table class="region-blocks">
      <thead><tr><th>修正块</th><th>依赖状态</th><th>块矩形</th><th>与选区交集</th><th>字节范围</th><th>基图瓦片</th><th>说明</th></tr></thead>
      <tbody>${blockRows}</tbody>
    </table>
    ${prefetchRows ? `<h3 style="font-size:13px;margin:10px 0 4px">预取邻块</h3>
      <table class="region-blocks"><thead><tr><th>邻块</th><th>状态</th><th>字节范围</th></tr></thead><tbody>${prefetchRows}</tbody></table>` : ''}
    <dl class="meta">
      <dt>依赖基瓦片</dt><dd>${escapeHtml(JSON.stringify(data.required_base_tiles || []))}</dd>
      <dt>精确区域摘要</dt><dd>${escapeHtml(data.region_digest || '—')}</dd>
      <dt>坐标一致性</dt><dd>画布内部分辨率 = 归档 ${ui.archive.width}×${ui.archive.height}；指针坐标按 CSS 显示矩形等比换算；叠加层按图像像素矩形绘制，缩放不改变坐标。</dd>
    </dl>
  `;
}

async function restoreRegion(rect, options = {}) {
  setRegionBusy(true);
  try {
    const params = options.params || collectRegionParams();
    const payload = { rect, ...params };
    const data = await apiPost('/api/region/read', payload);
    if (!data.overlay_png_base64) throw new Error('内核未返回区域叠加图像');
    const overlayImage = await loadImage(`data:image/png;base64,${data.overlay_png_base64}`);
    ui.region = {
      rect: data.request,
      result: data,
      overlayImage,
      savedId: options.savedId || null,
    };
    if (ui.layer !== 'preview') {
      await switchLayer('preview');
    }
    draw();
    renderRegionReport(data, {
      savedId: options.savedId || null,
      contextVerified: options.contextVerified,
      mismatches: options.mismatches,
      justSaved: options.justSaved || false,
    });
  } catch (error) {
    renderRegionError(error.message);
    draw();
  } finally {
    setRegionBusy(false);
  }
}

async function saveCurrentRegion() {
  if (!ui.region) {
    renderRegionError('请先在画布上拖拽选择一个恢复区域。');
    return;
  }
  let params;
  try {
    params = collectRegionParams();
  } catch (error) {
    renderRegionError(error.message);
    return;
  }
  setRegionBusy(true, '正在把区域请求与独立精确上下文写入工程…');
  try {
    const name = regionNameInput.value.trim();
    const saved = await apiPost('/api/region/save', {
      name,
      rect: ui.region.rect,
      params,
    });
    ui.region.savedId = saved.request.id;
    const data = saved.result;
    renderRegionReport(data, { savedId: saved.request.id, justSaved: true });
    draw();
    await loadRequests();
  } catch (error) {
    renderRegionError(error.message);
  } finally {
    setRegionBusy(false);
  }
}

async function openSavedRequest(id) {
  setRegionBusy(true, `正在重新打开工程请求 ${id} 并核对独立上下文…`);
  try {
    const opened = await apiGet(`/api/region/open?id=${encodeURIComponent(id)}`);
    const data = opened.result;
    const overlayImage = await loadImage(`data:image/png;base64,${data.overlay_png_base64}`);
    ui.region = { rect: data.request, result: data, overlayImage, savedId: id };
    if (ui.layer !== 'preview') await switchLayer('preview');
    draw();
    renderRegionReport(data, {
      savedId: id,
      contextVerified: opened.context_verified,
      mismatches: opened.mismatches,
    });
  } catch (error) {
    renderRegionError(error.message);
  } finally {
    setRegionBusy(false);
  }
}

async function deleteSavedRequest(id) {
  try {
    await apiPost('/api/region/delete', { id });
    if (ui.region && ui.region.savedId === id) {
      ui.region.savedId = null;
    }
    await loadRequests();
  } catch (error) {
    renderRegionError(error.message);
  }
}

async function loadRequests() {
  try {
    const data = await apiGet('/api/region/requests');
    const requests = data.requests || [];
    if (!requests.length) {
      requestListEl.innerHTML = '<span class="muted">暂无保存的区域请求；框选后点击“保存区域请求”。</span>';
      return;
    }
    requestListEl.innerHTML = '';
    requests
      .slice()
      .reverse()
      .forEach((record) => {
        const item = document.createElement('div');
        item.className = 'req-item';
        const verification = record.last_verification;
        const verifyTag = verification
          ? `<span class="verify-tag ${verification.verified ? 'good' : 'bad'}">${verification.verified ? '重开校验通过' : '校验失败'}</span>`
          : '<span class="verify-tag" style="color:var(--muted);border:1px solid var(--line)">未重开</span>';
        const summary = record.summary || {};
        item.innerHTML = `
          <div class="req-main">
            <div class="req-name">${escapeHtml(record.name || record.id)} ${verifyTag}</div>
            <div class="req-meta">${escapeHtml(record.id)} · (${record.rect.x},${record.rect.y}) ${record.rect.width}×${record.rect.height} · ${escapeHtml(record.created_at || '')}</div>
            <div class="req-meta">状态 ${escapeHtml(summary.status || '—')} · 精确像素 ${summary.coverage?.pixels_exact ?? '—'}/${summary.coverage?.pixels_total ?? '—'} · 读盘 ${summary.ledger_total_bytes_read ?? '—'} B · 索引 ${summary.index_bytes ?? '—'} B</div>
          </div>
          <div class="req-actions">
            <button type="button" class="small-btn" data-open="${escapeHtml(record.id)}">打开并验证</button>
            <button type="button" class="small-btn" data-delete="${escapeHtml(record.id)}">删除</button>
          </div>`;
        item.querySelector('[data-open]').addEventListener('click', () => openSavedRequest(record.id));
        item.querySelector('[data-delete]').addEventListener('click', () => deleteSavedRequest(record.id));
        requestListEl.appendChild(item);
      });
  } catch (error) {
    requestListEl.innerHTML = `<div class="error-box">请求列表加载失败：${escapeHtml(error.message)}</div>`;
  }
}

async function loadIndexInfo() {
  try {
    const data = await apiGet('/api/residual/index');
    const index = data.index || {};
    const cost = data.cost || {};
    indexInfoEl.textContent =
      `空间索引：${index.block_count} 块 · 序列化 ${index.index_bytes ?? '—'} B · 网格 ${index.columns}×${index.rows} · 后端 ${data.store_kind} ` +
      `· 建索引读取头+表 ${cost.index_load_bytes ?? '—'} B · 索引来源 ${index.source}`;
  } catch (error) {
    indexInfoEl.textContent = `空间索引信息不可用：${error.message}`;
  }
}

/* ---------------- 画布指针交互：单击取点 / 拖拽框选 ---------------- */

canvas.addEventListener('pointerdown', (event) => {
  if (!ui.archive) return;
  const point = eventToImage(event);
  ui.drag = { start: point, current: point, pointerId: event.pointerId, moved: false };
  try {
    canvas.setPointerCapture(event.pointerId);
  } catch (_) {
    /* pointer capture is optional */
  }
});

canvas.addEventListener('pointermove', (event) => {
  if (!ui.drag) return;
  const point = eventToImage(event);
  ui.drag.current = point;
  if (Math.abs(point.x - ui.drag.start.x) + Math.abs(point.y - ui.drag.start.y) > 3) {
    ui.drag.moved = true;
  }
  if (ui.drag.moved) {
    ui.marquee = normalizedPixelRect(ui.drag.start, point);
    draw();
  }
});

function endPointer(event) {
  const drag = ui.drag;
  ui.drag = null;
  ui.marquee = null;
  if (!drag) return;
  const point = eventToImage(event);
  if (drag.moved) {
    const rect = normalizedPixelRect(drag.start, point);
    if (rect.width >= 1 && rect.height >= 1) {
      restoreRegion(rect);
    } else {
      draw();
    }
  } else {
    selectPoint(drag.start.x, drag.start.y);
  }
}

canvas.addEventListener('pointerup', endPointer);
canvas.addEventListener('pointercancel', () => {
  ui.drag = null;
  ui.marquee = null;
  draw();
});

document.querySelectorAll('[data-layer]').forEach((button) => {
  button.addEventListener('click', () => switchLayer(button.dataset.layer));
});
gridToggle.addEventListener('change', () => {
  ui.showGrid = gridToggle.checked;
  draw();
});
faultToggle.addEventListener('change', () => {
  ui.simulateFault = faultToggle.checked;
  if (ui.point) selectPoint(ui.point.x, ui.point.y);
});
zoomSeg.querySelectorAll('button').forEach((button) => {
  button.addEventListener('click', () => {
    ui.zoom = button.dataset.zoom;
    applyZoom();
    draw();
  });
});
saveRegionBtn.addEventListener('click', saveCurrentRegion);
clearRegionBtn.addEventListener('click', () => {
  ui.region = null;
  draw();
  renderRegionIdle();
});

async function init() {
  try {
    const response = await fetch('/api/state');
    const archive = await response.json();
    if (archive.error) throw new Error(archive.error);
    ui.archive = archive;
    canvas.width = archive.width;
    canvas.height = archive.height;
    applyZoom();
    renderVerification(archive);
    renderStats(archive.statistics || {});
    renderProbeBar(archive.probe_points || []);
    await switchLayer('preview');
    const probes = archive.probe_points || [];
    if (probes.length) {
      await selectPoint(probes[0].x, probes[0].y);
      await renderProbeSummary(probes);
    }
    renderRegionIdle();
    loadRequests();
    loadIndexInfo();
  } catch (error) {
    statusEl.textContent = `查看器初始化失败：${error.message}`;
    statusEl.className = 'status bad';
    verificationEl.innerHTML = `<div class="error-box">${escapeHtml(error.stack || error.message)}</div>`;
  }
}

init();
