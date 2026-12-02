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

const ui = {
  archive: null,
  layer: 'preview',
  point: null,
  sample: null,
  images: {},
  showGrid: true,
  simulateFault: false,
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
    image.onerror = () => reject(new Error(`无法加载图像: ${src}`));
    image.src = src;
  });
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

canvas.addEventListener('click', (event) => {
  const rect = canvas.getBoundingClientRect();
  const x = Math.floor(((event.clientX - rect.left) * canvas.width) / rect.width);
  const y = Math.floor(((event.clientY - rect.top) * canvas.height) / rect.height);
  if (x >= 0 && y >= 0 && x < canvas.width && y < canvas.height) {
    selectPoint(x, y);
  }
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

async function init() {
  try {
    const response = await fetch('/api/state');
    const archive = await response.json();
    if (archive.error) throw new Error(archive.error);
    ui.archive = archive;
    canvas.width = archive.width;
    canvas.height = archive.height;
    renderVerification(archive);
    renderStats(archive.statistics || {});
    renderProbeBar(archive.probe_points || []);
    await switchLayer('preview');
    const probes = archive.probe_points || [];
    if (probes.length) {
      await selectPoint(probes[0].x, probes[0].y);
      await renderProbeSummary(probes);
    }
  } catch (error) {
    statusEl.textContent = `查看器初始化失败：${error.message}`;
    statusEl.className = 'status bad';
    verificationEl.innerHTML = `<div class="error-box">${escapeHtml(error.stack || error.message)}</div>`;
  }
}

init();
