const $ = id => document.getElementById(id);
const C = name => getComputedStyle(document.documentElement).getPropertyValue('--' + name).trim();
const PROBE_COLORS = {p1:'var(--p1)',p2:'var(--p2)',p3:'var(--p3)',p4:'var(--p4)'};
const HISTORY_PAGE = 30000;      // most rows the server returns per request
const FIRST_LOAD_SECONDS = 8100; // covers the default 1 h chart and the longest sparkline (2 h plus its 15 min average)
const KEEP_SECONDS = 14400;      // the widest fixed chart range
const FETCH_TIMEOUT_MS = 30000;

let hist = [];
let histFrom = null; // hist is complete from this time on
let range = 3600;
let state = null;
let cooks = [];
let selectedCookId = null;
let cookHist = [];
let lastCapsKey = '';
let toastTimer = null;

function el(tag, attrs = {}, ...children){
  const node = document.createElement(tag);
  for(const [k, v] of Object.entries(attrs)){
    if(k === 'class') node.className = v;
    else if(k === 'style') node.setAttribute('style', v);
    else if(k === 'dataset') Object.assign(node.dataset, v);
    else if(k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
    else if(v != null && v !== false) node.setAttribute(k, v === true ? '' : String(v));
  }
  for(const ch of children){
    if(ch == null || ch === false) continue;
    node.append(ch instanceof Node ? ch : document.createTextNode(String(ch)));
  }
  return node;
}

function showToast(msg, isError = false){
  const t = $('toast');
  t.textContent = msg;
  t.classList.toggle('err', isError);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3500);
}

function dur(s){
  if(s == null) return '--';
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
  return h ? `${h}h ${String(m).padStart(2, '0')}m` : m ? `${m}m ${String(sec).padStart(2, '0')}s` : `${sec}s`;
}

function arc(cx, cy, r, a0, a1){
  const p = a => [cx + r * Math.cos(a), cy + r * Math.sin(a)];
  const [x0, y0] = p(a0), [x1, y1] = p(a1);
  return `M${x0} ${y0} A${r} ${r} 0 ${a1 - a0 > Math.PI ? 1 : 0} 1 ${x1} ${y1}`;
}

function drawGauge(g, s, fahrenheit = true){
  const min = fahrenheit ? 100 : 40;
  const max = fahrenheit ? 550 : 290;
  const ticks = fahrenheit ? [150, 250, 350, 450, 550] : [50, 100, 150, 200, 250];
  const a0 = Math.PI * 0.8, a1 = Math.PI * 2.2;
  const ang = v => a0 + (Math.min(max, Math.max(min, v)) - min) / (max - min) * (a1 - a0);
  let svg = `<defs><linearGradient id="gg" x1="0" x2="1"><stop offset="0" stop-color="${C('ember2')}"/><stop offset="1" stop-color="${C('ember3')}"/></linearGradient></defs>`;
  svg += `<path d="${arc(140, 130, 110, a0, a1)}" stroke="${C('line')}" stroke-width="14" fill="none" stroke-linecap="round"/>`;
  if(g != null) svg += `<path d="${arc(140, 130, 110, a0, ang(g))}" stroke="url(#gg)" stroke-width="14" fill="none" stroke-linecap="round" style="filter:drop-shadow(0 0 6px rgba(${C('ember-rgb')},.55))"/>`;
  if(s){
    const a = ang(s), x0 = 140 + 96 * Math.cos(a), y0 = 130 + 96 * Math.sin(a), x1 = 140 + 124 * Math.cos(a), y1 = 130 + 124 * Math.sin(a);
    svg += `<line x1="${x0}" y1="${y0}" x2="${x1}" y2="${y1}" stroke="${C('set')}" stroke-width="3" stroke-linecap="round"/>`;
  }
  for(const v of ticks){
    const a = ang(v);
    svg += `<text x="${140 + 84 * Math.cos(a)}" y="${130 + 84 * Math.sin(a) + 4}" fill="${C('faint')}" font-size="10" font-family="JetBrains Mono" text-anchor="middle">${v}</text>`;
  }
  $('gauge').innerHTML = svg;
}

function drawChart(){
  const elChart = $('chart'), W = elChart.clientWidth, H = elChart.clientHeight;
  const src = selectedCookId != null ? cookHist : hist;
  const now = selectedCookId != null && src.length ? src[src.length - 1].t : (state ? state.now : Date.now() / 1000);
  const rows = (range && selectedCookId == null) ? src.filter(r => r.t >= now - range) : src;
  if(rows.length < 2){
    elChart.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle">Collecting data…</text>`;
    return;
  }
  const L = 42, R = 12, T = 10, B = 40;
  const t0 = selectedCookId != null ? rows[0].t : Math.min(now - 60, range ? Math.max(now - range, rows[0].t) : rows[0].t);
  const t1 = now;
  const vals = [];
  for(const r of rows) for(const k of ['grill', 'set', 'p1', 'p2', 'p3', 'p4']) if(r[k] != null) vals.push(r[k]);
  // A long cook has more values than Math.min(...vals) can take as arguments.
  let lo = Infinity, hi = -Infinity;
  for(const v of vals){ if(v < lo) lo = v; if(v > hi) hi = v; }
  lo = Math.floor((lo - 10) / 50) * 50;
  hi = Math.ceil((hi + 10) / 50) * 50;
  const x = t => L + (t - t0) / ((t1 - t0) || 1) * (W - L - R);
  const y = v => T + (1 - (v - lo) / ((hi - lo) || 1)) * (H - T - B);
  let svg = '';
  for(let v = lo; v <= hi; v += 50){
    svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="${C('grid')}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v}</text>`;
  }
  const span = t1 - t0, step = span > 7200 ? 3600 : span > 1800 ? 600 : span > 600 ? 300 : 60;
  for(let t = Math.ceil(t0 / step) * step; t <= t1; t += step){
    const d = new Date(t * 1000);
    svg += `<text x="${x(t)}" y="${H - B + 16}" text-anchor="middle">${d.getHours()}:${String(d.getMinutes()).padStart(2, '0')}</text>`;
  }
  const stripY = H - 14;
  let run = null;
  const flush = end => {
    if(run != null) svg += `<rect x="${x(run)}" y="${stripY}" width="${Math.max(1.5, x(end) - x(run))}" height="8" rx="2" fill="${C('ember2')}" opacity=".6"/>`;
    run = null;
  };
  for(const r of rows){
    if(r.auger && run == null) run = r.t;
    if(!r.auger && run != null) flush(r.t);
  }
  flush(rows[rows.length - 1].t);
  svg += `<line x1="${L}" x2="${W - R}" y1="${stripY + 4}" y2="${stripY + 4}" stroke="${C('grid')}"/>`;
  const line = (k, color, extra = '') => {
    let d = '', pen = false, prev = null;
    for(const r of rows){
      if(r[k] == null || (prev && r.t - prev > 30)) pen = false;
      if(r[k] != null){ d += (pen ? 'L' : 'M') + x(r.t).toFixed(1) + ' ' + y(r[k]).toFixed(1); pen = true; }
      prev = r.t;
    }
    if(d) svg += `<path d="${d}" fill="none" stroke="${color}" ${extra}/>`;
  };
  line('set', C('set'), 'stroke-width="1.5" stroke-dasharray="5 4"');
  for(const k of ['p1', 'p2', 'p3', 'p4']) line(k, C(k), 'stroke-width="2"');
  const last = rows[rows.length - 1];
  let area = '';
  {
    let d = '', first = null, lastx = null;
    for(const r of rows){
      if(r.grill != null){
        const X = x(r.t).toFixed(1);
        d += (first == null ? 'M' : 'L') + X + ' ' + y(r.grill).toFixed(1);
        if(first == null) first = X;
        lastx = X;
      }
    }
    if(d) area = `<path d="${d} L${lastx} ${H - B} L${first} ${H - B}Z" fill="url(#ga)"/>`;
  }
  svg = `<defs><linearGradient id="ga" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${C('ember')}" stop-opacity=".25"/><stop offset="1" stop-color="${C('ember')}" stop-opacity="0"/></linearGradient></defs>` + svg + area;
  line('grill', C('ember'), `stroke-width="2.5" stroke-linejoin="round" style="filter:drop-shadow(0 0 4px rgba(${C('ember-rgb')},.5))"`);
  if(last.grill != null) svg += `<circle cx="${x(last.t)}" cy="${y(last.grill)}" r="4" fill="${C('ember')}" stroke="${C('bg')}" stroke-width="2"/>`;
  elChart.innerHTML = svg;
}

let IX = null;
function indexHist(){
  const n = hist.length, first = hist[0].t, last = hist[n - 1].t;
  if(IX && IX.n === n && IX.first === first && IX.last === last) return IX;
  const T = new Float64Array(n), PA = new Float64Array(n + 1);
  for(let i = 0; i < n; i++){
    T[i] = hist[i].t;
    PA[i + 1] = PA[i] + (hist[i].auger ? 1 : 0);
  }
  return IX = {n, first, last, T, PA};
}
function lowerBound(T, t){
  let a = 0, b = T.length;
  while(a < b){ const m = (a + b) >> 1; if(T[m] < t) a = m + 1; else b = m; }
  return a;
}
function dutyAt(t0, t1){
  const i0 = lowerBound(IX.T, t0), i1 = lowerBound(IX.T, t1 + 0.001);
  return i1 - i0 >= 5 ? (IX.PA[i1] - IX.PA[i0]) / (i1 - i0) : null;
}
function meanAt(t0, t1, f){
  const i0 = lowerBound(IX.T, t0), i1 = lowerBound(IX.T, t1 + 0.001);
  let sum = 0, n = 0;
  for(let i = i0; i < i1; i++){ const v = f(hist[i]); if(v != null){ sum += v; n++; } }
  return n ? sum / n : null;
}
function sampleSeries(span, fn, N = 48){
  const now = state.now, start = Math.max(now - span, hist[0].t), step = (now - start) / N, out = [];
  for(let k = 0; k <= N; k++){ const t = start + step * k; out.push([t, fn(t, step)]); }
  return out;
}
function spark(id, pts, o = {}){
  const target = $(id);
  if(!target) return;
  const W = target.clientWidth, H = target.clientHeight, ok = pts.filter(p => p[1] != null);
  if(!W || !H || ok.length < 2){ target.innerHTML = ''; return; }
  let lo = o.min ?? Math.min(...ok.map(p => p[1])), hi = o.max ?? Math.max(...ok.map(p => p[1]));
  if(o.ref != null){ lo = Math.min(lo, o.ref); hi = Math.max(hi, o.ref); }
  const minSpan = o.minSpan || 1;
  if(hi - lo < minSpan){ const mid = (hi + lo) / 2; lo = Math.max(o.min ?? -Infinity, mid - minSpan / 2); hi = lo + minSpan; }
  const t0 = ok[0][0], t1 = ok[ok.length - 1][0];
  const X = t => 2 + (t - t0) / ((t1 - t0) || 1) * (W - 6);
  const Y = v => 3 + (1 - (v - lo) / (hi - lo)) * (H - 6);
  let line = '', pen = false;
  for(const [t, v] of pts){
    if(v == null){ pen = false; continue; }
    line += (pen ? 'L' : 'M') + X(t).toFixed(1) + ' ' + Y(v).toFixed(1);
    pen = true;
  }
  const area = `M${X(t0).toFixed(1)} ${H}` + ok.map(([t, v]) => `L${X(t).toFixed(1)} ${Y(v).toFixed(1)}`).join('') + `L${X(t1).toFixed(1)} ${H}Z`;
  const col = o.color || C('ember'), last = ok[ok.length - 1], gid = 'g' + id;
  target.setAttribute('viewBox', `0 0 ${W} ${H}`);
  target.innerHTML = `<defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${col}" stop-opacity=".26"/><stop offset="1" stop-color="${col}" stop-opacity="0"/></linearGradient></defs>`
    + (o.ref != null ? `<line x1="0" x2="${W}" y1="${Y(o.ref).toFixed(1)}" y2="${Y(o.ref).toFixed(1)}" stroke="${C('faint')}" stroke-width="1" stroke-dasharray="2 3"/>` : '')
    + `<path d="${area}" fill="url(#${gid})"/>`
    + `<path d="${line}" fill="none" stroke="${col}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>`
    + `<circle cx="${X(last[0]).toFixed(1)}" cy="${Y(last[1]).toFixed(1)}" r="2.6" fill="${col}"/>`;
}

function feedList(){
  const list = [];
  let cur = null;
  for(let i = 1; i < hist.length; i++){
    const a = hist[i - 1], b = hist[i];
    if(b.t - a.t > 15){ cur = null; continue; }
    if(b.auger && !a.auger){
      if(cur && cur.len != null){ cur.every = b.t - cur.t; list.push(cur); }
      cur = {t: b.t, len: null};
    } else if(a.auger && !b.auger && cur && cur.len == null){
      cur.len = b.t - cur.t;
    }
  }
  return list;
}

function sparkLines(id, series, o = {}){
  const target = $(id);
  if(!target) return;
  const W = target.clientWidth, H = target.clientHeight, all = series.flatMap(s => s.pts.filter(p => p[1] != null));
  if(!W || !H || all.length < 4){ target.innerHTML = ''; return; }
  const lo = o.min ?? Math.min(...all.map(p => p[1])), hi = Math.max(lo + 1, ...all.map(p => p[1]));
  const t0 = Math.min(...all.map(p => p[0])), t1 = Math.max(...all.map(p => p[0]));
  const X = t => 2 + (t - t0) / ((t1 - t0) || 1) * (W - 6);
  const Y = v => 3 + (1 - (v - lo) / (hi - lo)) * (H - 6);
  target.setAttribute('viewBox', `0 0 ${W} ${H}`);
  target.innerHTML = series.map(({pts, color}) => {
    let line = '', pen = false, last = null;
    for(const [t, v] of pts){
      if(v == null){ pen = false; continue; }
      line += (pen ? 'L' : 'M') + X(t).toFixed(1) + ' ' + Y(v).toFixed(1);
      pen = true;
      last = [t, v];
    }
    return line ? `<path d="${line}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/><circle cx="${X(last[0]).toFixed(1)}" cy="${Y(last[1]).toFixed(1)}" r="2.6" fill="${color}"/>` : '';
  }).join('');
}

function drawSparks(s, d){
  if(!hist.length || !state) return;
  indexHist();
  const now = state.now, lph = d.lbPerAugerHour || 4, cookStart = d.cookStart || hist[0].t;
  const pct = win => t => { const v = dutyAt(t - win, t); return v == null ? null : v * 100; };
  spark('s-d5', sampleSeries(3600, pct(300)), {minSpan: 25});
  spark('s-d15', sampleSeries(7200, pct(900)), {minSpan: 25});
  const dem = d.demand;
  if(dem && dem.baseline){
    const col = {coasting: C('set'), steady: C('ok'), 'working harder': C('ember'), 'losing heat': C('bad')}[dem.level];
    spark('s-dem', sampleSeries(3600, t => { const v = dutyAt(t - 90, t); return v == null ? null : v * 100 / dem.baseline; }), {ref: 1, min: 0, color: col});
  } else spark('s-dem', []);
  spark('s-hold', sampleSeries(3600, (t, step) => meanAt(t - step, t, r => r.grill != null && r.set ? r.grill - r.set : null)), {ref: 0, minSpan: 10, color: C('set')});
  spark('s-peak', sampleSeries(Math.max(60, now - cookStart), (t, step) => meanAt(t - step, t, r => r.grill)), {minSpan: 20});
  spark('s-rate', sampleSeries(7200, t => { const v = dutyAt(t - 900, t); return v == null ? null : v * lph; }), {min: 0, color: C('ember2')});
  const fl = feedList();
  const feedMean = (key, t) => {
    const xs = fl.filter(f => f.t > t - 300 && f.t <= t).map(f => f[key]);
    return xs.length >= 3 ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
  };
  sparkLines('s-rh', [
    {pts: sampleSeries(3600, t => feedMean('len', t)), color: C('ember')},
    {pts: sampleSeries(3600, t => feedMean('every', t)), color: C('set')},
  ]);
  for(const k of ['p1', 'p2', 'p3', 'p4']){
    if(s[k] != null) spark('s-' + k, sampleSeries(3600, (t, step) => meanAt(t - step, t, r => r[k])), {minSpan: 10, color: C(k)});
  }
  const ser = state.series || {};
  spark('s-rtt', (ser.rtt || []).map((v, i) => [i, v]), {min: 0, color: C('dim')});
  spark('s-ram', (ser.ram || []).map(([t, v]) => [t, v / 1024]), {minSpan: 4, color: C('dim')});
}

function renderControls(s, caps, u){
  if(!caps) return;
  const sel = $('ctl-temp');
  const key = `${caps.model}:${u}:${(caps.temp_increments || []).join(',')}`;
  if(key !== lastCapsKey){
    lastCapsKey = key;
    sel.textContent = '';
    for(const t of (caps.temp_increments || [])){
      sel.appendChild(el('option', {value: t}, `${t}${u}`));
    }
    if(s.set && (caps.temp_increments || []).includes(s.set)) sel.value = String(s.set);
  }
  $('ctl-temp-btn').disabled = !s.on;
  $('ctl-temp').disabled = !s.on;
  $('ctl-note').textContent = s.on ? `${caps.model} · ${caps.board}` : 'grill off (no remote ignition)';
  $('ctl-prime-btn').hidden = !caps.has_prime;
  $('ctl-prime-btn').classList.toggle('active', !!s.prime);
  $('ctl-prime-btn').textContent = s.prime ? 'Stop prime' : 'Prime auger';
  $('ctl-light-btn').hidden = !caps.has_lights;
  $('ctl-light-btn').classList.toggle('active', !!s.light);
  $('ctl-light-btn').textContent = s.light ? 'Light off' : 'Light on';
  $('ctl-off-btn').hidden = !caps.has_power_off;
  $('ctl-off-btn').disabled = !s.on;
}

function renderProbes(s, d, caps, u){
  const count = caps ? caps.meat_probes : 4;
  const nativeSet = new Set(caps ? caps.native_probe_targets : [1]);
  const pr = d.probes || {};
  const sw = state.softwareTargets || {};
  const container = $('probes');
  const keys = ['p1', 'p2', 'p3', 'p4'].slice(0, Math.max(1, count));

  // Avoid wiping input focus if the user is typing in a probe target input.
  if(container.contains(document.activeElement) && document.activeElement.tagName === 'INPUT'){
    return;
  }

  container.textContent = '';
  keys.forEach((k, i) => {
    const n = i + 1;
    const v = s[k];
    const info = pr[k] || {};
    const tgt = info.target ?? (i < 2 ? s[k + 'Target'] : null) ?? sw[k] ?? null;
    const isNative = nativeSet.has(n);
    const card = el('div', {class: `card probe${v == null ? ' na' : ''}`, style: `border-left-color:${PROBE_COLORS[k]}`});
    card.appendChild(el('div', {class: 'probe-head'},
      el('span', {style: 'color:var(--dim);font-size:12px'}, `Probe ${n}`),
      el('span', {class: 'probe-badge'}, isNative ? 'native target' : 'app target'),
    ));
    card.appendChild(el('div', {class: 'v', style: v == null ? 'color:var(--faint)' : ''}, v == null ? '--' : `${v}${u}`));
    if(v != null){
      const sp = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      sp.setAttribute('class', 'spark');
      sp.setAttribute('id', `s-${k}`);
      card.appendChild(sp);
    }
    let h = v == null ? 'not plugged in' : (tgt ? `target ${tgt}${u}` : 'no target');
    if(v != null && info.rate != null) h += ` · ${info.rate > 0 ? '+' : ''}${info.rate}${u}/min`;
    if(v != null && info.eta) h += ` · done in ~${dur(info.eta)}`;
    card.appendChild(el('div', {style: 'color:var(--faint);font-size:12px'}, h));

    const inp = el('input', {
      type: 'number',
      min: state.fahrenheit ? '50' : '10',
      max: state.fahrenheit ? '250' : '125',
      placeholder: tgt ? `${tgt}` : 'target',
      value: tgt != null ? String(tgt) : '',
      'aria-label': `Probe ${n} target temperature`,
    });
    const setBtn = el('button', {class: 'primary', onclick: () => {
      const val = parseInt(inp.value, 10);
      if(Number.isNaN(val)) return;
      apiPost('/api/control/probe-target', {probe: n, temp: val}, `Probe ${n} target set to ${val}${u}`);
    }}, 'Set');
    const clrBtn = el('button', {class: 'ghost', onclick: () => {
      inp.value = '';
      apiPost('/api/control/probe-target', {probe: n, temp: null}, `Probe ${n} target cleared`);
    }}, 'Clear');
    card.appendChild(el('div', {class: 'probe-ctl'}, inp, setBtn, clrBtn));
    container.appendChild(card);
  });
}

function render(){
  if(!state) return;
  const s = state.sample || {}, d = state.derived || {}, u = state.fahrenheit ? '°F' : '°C';
  const caps = state.capabilities || null;
  const freshWindow = Math.max(10, (state.pollInterval || 2) * 2.5 + 5);
  const fresh = state.now - state.lastOk < freshWindow;
  $('dot').className = 'dot ' + (fresh ? 'on' : 'off');
  $('livetxt').textContent = fresh
    ? (state.demo
      ? 'Demo · simulated cook'
      : s.on
        ? 'Live · grill on'
        : state.cooling
          ? 'Live · cooling down'
          : state.idle
            ? `Standby · idle (${Math.round(state.pollInterval || 30)}s poll)`
            : 'Live · grill off')
    : (state.error ? 'Grill not answering' : 'Waiting…');
  if(state.info){
    $('devname').textContent = state.info.id || state.info.model || 'Pit Boss';
    $('t-up').textContent = dur(state.info.uptime);
    const foot = $('foot');
    foot.textContent = '';
    const boardNote = state.info.known ? (state.info.tested ? '' : ' (untested, see /api/raw)') : ' (unknown board, see /api/raw)';
    for(const [label, val] of [
      ['Model', state.info.model || (caps ? caps.model : '')],
      ['Wi-Fi firmware', `${state.info.pbFirmware ?? '--'} (${state.info.fw_id ?? '--'})`],
      ['Control board', `${state.info.board ?? '--'}${boardNote}`],
      ['Mongoose OS', state.info.mg_version ?? '--'],
      ['Chip', state.info.arch ?? '--'],
      ['Network', state.info.ssid ?? '--'],
    ]){
      foot.appendChild(el('span', {}, el('b', {}, label), ` ${val}`));
    }
  }
  $('unit').textContent = u;
  $('gtemp').textContent = s.grill ?? '--';
  $('gset').textContent = s.set ? `Set ${s.set}${u}` : 'Set --';
  drawGauge(s.grill, s.set, state.fahrenheit);
  const trEl = $('trend');
  trEl.textContent = '';
  if(d.heatRate != null){
    const arrow = d.heatRate > 0.5 ? '▲' : d.heatRate < -0.5 ? '▼' : '●';
    trEl.appendChild(el('b', {}, `${arrow} ${d.heatRate > 0 ? '+' : ''}${d.heatRate}${u}/min`));
    if(d.etaSet) trEl.append(` · set temp in ~${dur(d.etaSet)}`);
    else if(s.grill != null && s.set && s.grill === s.set) trEl.append(' · holding near set temp');
    else if(s.grill != null && s.set && Math.abs(s.grill - s.set) <= (state.fahrenheit ? 8 : 4.5)) trEl.append(' · holding at set temp');
  }
  if(d.lid && d.lid.openNow){
    trEl.append(' · ', el('span', {class: 'lidnow'}, 'lid open?'));
  } else if(d.demand && d.demand.level === 'losing heat'){
    trEl.append(' · ', el('span', {class: 'lidnow'}, 'losing heat'));
  }
  for(const k of ['fan', 'auger', 'igniter', 'light', 'prime']) $('c-' + k).classList.toggle('on', !!s[k]);
  $('c-light').hidden = !!(caps && !caps.has_lights);
  const errs = s.errors || [];
  $('errors').style.display = errs.length ? 'block' : 'none';
  $('errors').textContent = '⚠ ' + errs.join(' · ');
  $('t-cook').textContent = dur(d.cookSeconds);
  $('t-cook-h').textContent = d.cookStart ? 'since ' + new Date(d.cookStart * 1000).toLocaleTimeString([], {hour:'numeric', minute:'2-digit'}) : 'grill off';
  $('t-pre').textContent = d.preheatSeconds != null ? dur(d.preheatSeconds) : (s.on ? 'heating' : '--');
  $('t-peak').textContent = d.peak != null ? d.peak + u : '--';
  for(const [k, v] of [['d5', d.augerDuty5], ['d15', d.augerDuty15]]) $('t-' + k).textContent = v != null ? v + '%' : '--';
  $('t-aon').textContent = d.augerOnSeconds != null ? dur(d.augerOnSeconds) : '--';
  $('t-hold').textContent = d.holdAvgDev != null ? '±' + d.holdAvgDev + u : '--';
  const sgn = v => (v > 0 ? '+' : '') + v;
  $('t-hold-h').textContent = d.holdSwing ? `swing ${sgn(d.holdSwing[0])} to ${sgn(d.holdSwing[1])}${u}, last 15 min` : 'starts once set temp is reached';
  const dem = d.demand;
  if(dem && dem.ratio != null){
    const col = {coasting: C('set'), steady: C('ok'), 'working harder': C('ember'), 'losing heat': C('bad')}[dem.level];
    $('t-dem').textContent = dem.ratio.toFixed(1) + '×';
    $('t-dem').style.color = col || '';
    $('t-dem-h').textContent = `${dem.level === 'losing heat' ? 'losing heat: lid, cold food or wind' : dem.level} · auger ${dem.duty}% vs ${dem.baseline}% normal`;
  } else {
    $('t-dem').textContent = '--';
    $('t-dem').style.color = '';
    $('t-dem-h').textContent = dem && dem.learning ? `learning normal pace (${dem.minutes}/5 min holding)` : 'starts once the grill holds its set temp';
  }
  $('t-zone').textContent = d.inZone != null ? d.inZone + '%' : '--';
  $('t-zone-h').textContent = `within ±${state.fahrenheit ? '10°F' : '5.5°C'} since reaching set`;

  renderControls(s, caps, u);
  renderExtras(s, d, u);
  renderProbes(s, d, caps, u);
  drawSparks(s, d);
  drawChart();
}

function renderExtras(s, d, u){
  const hop = d.hopper;
  if(hop){
    $('h-left').textContent = hop.left + ' lb';
    $('b-hop').style.width = Math.min(100, hop.left / hop.filled * 100) + '%';
    $('h-left-h').textContent = `of ${hop.filled} lb filled ${new Date(hop.at * 1000).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'})}`;
    $('h-empty').textContent = hop.emptyIn != null ? dur(hop.emptyIn) : '--';
    $('h-empty-h').textContent = hop.emptyIn != null ? 'around ' + new Date((state.now + hop.emptyIn) * 1000).toLocaleTimeString([], {hour:'numeric', minute:'2-digit'}) : 'needs the grill running';
  } else {
    $('h-left').textContent = '--';
    $('b-hop').style.width = '0';
    $('h-left-h').textContent = 'tap Filled hopper';
    $('h-empty').textContent = '--';
  }
  $('p-rate').textContent = d.burnRate != null ? d.burnRate + ' lb/h' : '--';
  $('p-cook').textContent = d.pelletsCook != null ? '≈' + d.pelletsCook + ' lb' : '--';
  $('p-cook-h').textContent = `estimate · ${d.lbPerAugerHour} lb per auger-hour`;
  const rh = d.rhythm;
  const rhEl = $('r-rh');
  rhEl.textContent = '';
  if(rh){
    rhEl.append(
      el('span', {style: 'color:var(--ember)'}, `${Math.round(rh.on)}s`),
      ' / ',
      el('span', {style: 'color:var(--set)'}, `${Math.round(rh.every)}s`),
    );
  } else {
    rhEl.textContent = '--';
  }
  const rhh = $('r-rh-h');
  rhh.textContent = '';
  if(rh){
    rhh.append(
      el('span', {style: 'color:var(--ember)'}, 'feeding'),
      ' vs ',
      el('span', {style: 'color:var(--set)'}, 'full cycle'),
      ` · ${rh.perMin} feeds/min`,
    );
  } else {
    rhh.textContent = 'feeding time vs full cycle';
  }
  const lid = d.lid;
  $('l-count').textContent = lid ? lid.count : '--';
  $('l-count-h').textContent = lid && lid.last ? `last: -${lid.last.drop}${u}, back in ${dur(lid.last.recovery)}` : 'detected from temp drops';
  const w = d.wifi || {};
  $('n-rssi').textContent = w.rssi != null ? w.rssi + ' dBm' : '--';
  const lvl = w.rssi == null ? 0 : w.rssi >= -55 ? 4 : w.rssi >= -65 ? 3 : w.rssi >= -75 ? 2 : 1;
  $('n-bars').innerHTML = [0, 1, 2, 3].map(i => `<rect x="${i * 6}" y="${12 - i * 4}" width="4" height="${4 + i * 4}" rx="1" fill="${i < lvl ? C('ok') : C('line')}"/>`).join('');
  $('n-rssi-h').textContent = w.rssi != null ? `${['', 'weak', 'fair', 'good', 'excellent'][lvl]}${w.name ? ' · ' + w.name : ''}` : 'first scan pending';
  const L = d.link || {};
  $('n-rtt').textContent = L.rttAvg != null ? L.rttAvg + ' ms' : '--';
  $('n-rtt-h').textContent = L.rttP95 != null ? `95% under ${L.rttP95} ms` : 'grill → this server';
  $('n-rel').textContent = L.reliability != null ? L.reliability + '%' : '--';
  $('n-rel-h').textContent = L.polls ? `${L.polls.toLocaleString()} polls answered` : 'polls answered';
  const inf = state.info;
  if(inf && inf.ram_free != null){
    $('n-ram').textContent = Math.round(inf.ram_free / 1024) + ' KB';
    $('n-ram-h').textContent = `low point ${Math.round((inf.ram_min_free || 0) / 1024)} KB · of ${Math.round((inf.ram_size || 0) / 1024)} KB`;
  }
  $('n-reads').textContent = d.readings != null ? d.readings.toLocaleString() : '--';
}

async function apiPost(url, body, okMsg){
  try{
    const resp = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if(resp.status === 401){
      $('login-modal').hidden = false;
      return null;
    }
    const data = await resp.json().catch(() => ({}));
    if(!resp.ok){
      showToast(data.detail || data.error || `Request failed (${resp.status})`, true);
      return null;
    }
    if(okMsg) showToast(okMsg);
    tick();
    return data;
  }catch(e){
    showToast('Network error talking to server', true);
    return null;
  }
}

async function getJson(url){
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), FETCH_TIMEOUT_MS);
  try{
    const resp = await fetch(url, {signal: ctl.signal});
    if(!resp.ok) throw Object.assign(new Error(`HTTP ${resp.status}`), {status: resp.status});
    return await resp.json();
  }finally{
    clearTimeout(timer);
  }
}

// All readings after `since` (and before `until`), however many requests that takes.
async function fetchHistory({since, ...filters}){
  let rows = [];
  for(;;){
    const page = await getJson('/api/history?' + new URLSearchParams({...filters, since}));
    rows = rows.concat(page);
    if(page.length < HISTORY_PAGE) return rows;
    since = page[page.length - 1].t;
  }
}

// Start of the running cook, or of the last one while the grill is off.
function latestCookStart(){
  const running = state && state.derived && state.derived.cookStart;
  return running || (cooks.length ? cooks[0].startedAt : null);
}

// Load the older readings the selected chart range needs. Newer ones come with each tick.
let loadingOlder = false;
async function loadOlder(){
  if(loadingOlder || histFrom == null) return;
  const from = range ? state.now - range : latestCookStart();
  if(from == null || from >= histFrom) return;
  loadingOlder = true;
  try{
    const older = await fetchHistory({since: from - 1, until: hist.length ? hist[0].t : histFrom});
    hist = older.concat(hist);
    histFrom = from;
    render();
  }catch(e){
    // The next tick tries again.
  }finally{
    loadingOlder = false;
  }
}

// Drop readings that no chart range can show any more, so an open page does not grow for ever.
function pruneHistory(){
  const keep = Math.min(state.now - KEEP_SECONDS, latestCookStart() ?? Infinity);
  if(loadingOlder || histFrom >= keep) return;
  const cut = hist.findIndex(r => r.t >= keep);
  hist = cut < 0 ? [] : hist.slice(cut);
  histFrom = keep;
}

async function loadCooks(){
  try{
    const resp = await fetch('/api/cooks?limit=30');
    if(!resp.ok) return;
    cooks = await resp.json();
    const sel = $('cook-select');
    const prev = sel.value;
    sel.textContent = '';
    sel.appendChild(el('option', {value: ''}, 'Live cook'));
    for(const c of cooks){
      const d = new Date(c.startedAt * 1000).toLocaleString([], {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'});
      const label = c.name ? `${c.name} (${d})` : `Cook #${c.id} · ${d}`;
      sel.appendChild(el('option', {value: String(c.id)}, label));
    }
    if(prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
  }catch(e){}
}

$('cook-select').addEventListener('change', async e => {
  const val = e.target.value;
  if(!val){
    selectedCookId = null;
    cookHist = [];
    $('cook-meta').hidden = true;
    $('cook-edit-btn').hidden = true;
    drawChart();
    return;
  }
  selectedCookId = parseInt(val, 10);
  const c = cooks.find(x => x.id === selectedCookId);
  try{
    cookHist = await fetchHistory({cook_id: selectedCookId, since: 0});
  }catch(e){
    showToast('Could not load that cook', true);
  }
  if(c){
    const parts = [];
    if(c.peakTemp != null) parts.push(`Peak ${c.peakTemp}°`);
    if(c.pelletsLbs) parts.push(`~${c.pelletsLbs} lb pellets`);
    if(c.readingCount != null) parts.push(`${c.readingCount} readings`);
    if(c.notes) parts.push(`Notes: ${c.notes}`);
    $('cook-meta').textContent = parts.join(' · ');
    $('cook-meta').hidden = !parts.length;
    $('cook-edit-btn').hidden = false;
  }
  drawChart();
});

$('cook-edit-btn').addEventListener('click', () => {
  const c = cooks.find(x => x.id === selectedCookId);
  if(!c) return;
  $('cook-name-in').value = c.name || '';
  $('cook-notes-in').value = c.notes || '';
  $('cook-modal').hidden = false;
});
$('cook-cancel').addEventListener('click', () => { $('cook-modal').hidden = true; });
$('cook-save').addEventListener('click', async () => {
  if(selectedCookId == null) return;
  const resp = await fetch(`/api/cooks/${selectedCookId}`, {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: $('cook-name-in').value, notes: $('cook-notes-in').value}),
  });
  if(resp.ok){
    $('cook-modal').hidden = true;
    showToast('Cook notes saved');
    await loadCooks();
  }else{
    showToast('Failed to save cook notes', true);
  }
});

$('ctl-temp-btn').addEventListener('click', () => {
  const val = parseInt($('ctl-temp').value, 10);
  if(!Number.isNaN(val)) apiPost('/api/control/grill-temp', {temp: val}, `Grill set temp updated to ${val}°`);
});
$('ctl-prime-btn').addEventListener('click', () => {
  const next = !(state && state.sample && state.sample.prime);
  apiPost('/api/control/prime', {on: next}, next ? 'Auger prime started, stops after a minute' : 'Auger prime stopped');
});
$('ctl-light-btn').addEventListener('click', () => {
  const next = !(state && state.sample && state.sample.light);
  apiPost('/api/control/light', {on: next}, next ? 'Light turned on' : 'Light turned off');
});
$('ctl-off-btn').addEventListener('click', () => { $('poweroff-modal').hidden = false; });
$('poweroff-cancel').addEventListener('click', () => { $('poweroff-modal').hidden = true; });
$('poweroff-confirm').addEventListener('click', () => {
  $('poweroff-modal').hidden = true;
  apiPost('/api/control/power-off', {confirm: true}, 'Shutdown command sent to grill');
});

$('btn-fill').addEventListener('click', () => {
  const v = prompt('How many pounds of pellets are in the hopper now? (0 clears it)', '20');
  if(v !== null && !isNaN(parseFloat(v))) apiPost('/api/settings', {hopperLbs: parseFloat(v)}, 'Hopper updated');
});
$('btn-cal').addEventListener('click', () => {
  const cur = state && state.derived ? state.derived.lbPerAugerHour : 4;
  const v = prompt(`Pounds of pellets the auger moves per hour of running (now ${cur}).\nTo calibrate: after a cook, pounds used / auger run time in hours.`, cur);
  if(v !== null && !isNaN(parseFloat(v))) apiPost('/api/settings', {lbPerAugerHour: parseFloat(v)}, 'Calibration saved');
});

$('alerts-btn').addEventListener('click', () => {
  if(state && state.alerts){
    const cfg = state.alerts.config || {};
    $('tg-status').textContent = state.alerts.telegramConfigured
      ? 'Telegram bot is configured and ready.'
      : 'Telegram bot is not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID).';
    $('al-enabled').checked = !!cfg.enabled;
    $('al-errors').checked = !!cfg.errors;
    $('al-preheat').checked = !!cfg.preheat;
    $('al-notReached').checked = !!cfg.notReached;
    $('al-probeTarget').checked = !!cfg.probeTarget;
    $('al-lowHopper').checked = !!cfg.lowHopper;
    $('al-lowHopperLbs').value = cfg.lowHopperLbs ?? 2.0;
    $('al-flameout').checked = !!cfg.flameout;
    $('al-cookDone').checked = !!cfg.cookDone;
    $('al-lostContact').checked = !!cfg.lostContact;
  }
  $('alerts-modal').hidden = false;
});
$('alerts-close').addEventListener('click', () => { $('alerts-modal').hidden = true; });
$('alerts-save').addEventListener('click', () => {
  apiPost('/api/settings', {alertConfig: {
    enabled: $('al-enabled').checked,
    errors: $('al-errors').checked,
    preheat: $('al-preheat').checked,
    notReached: $('al-notReached').checked,
    probeTarget: $('al-probeTarget').checked,
    lowHopper: $('al-lowHopper').checked,
    lowHopperLbs: parseFloat($('al-lowHopperLbs').value) || 2.0,
    flameout: $('al-flameout').checked,
    cookDone: $('al-cookDone').checked,
    lostContact: $('al-lostContact').checked,
  }}, 'Alert settings saved');
  $('alerts-modal').hidden = true;
});
$('alerts-test').addEventListener('click', () => {
  apiPost('/api/alerts/test', {}, 'Test Telegram alert sent');
});

$('login-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('login-err').hidden = true;
  const resp = await fetch('/api/auth/login', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({token: $('login-token').value}),
  });
  if(resp.ok){
    $('login-modal').hidden = true;
    $('login-token').value = '';
    tick();
    loadCooks();
  }else{
    $('login-err').textContent = 'Invalid token';
    $('login-err').hidden = false;
  }
});

let tickCount = 0;
let ticking = false;
async function tick(){
  if(ticking) return; // a slow reply must not lead to overlapping requests and duplicate rows
  ticking = true;
  try{
    state = await getJson('/api/state');
    if(histFrom == null){
      const from = state.now - FIRST_LOAD_SECONDS;
      hist = await fetchHistory({since: from});
      histFrom = from;
    }else{
      hist = hist.concat(await fetchHistory({since: hist.length ? hist[hist.length - 1].t : histFrom}));
      pruneHistory();
    }
    render();
    loadOlder();
    if(tickCount % 15 === 0) loadCooks();
    tickCount++;
  }catch(e){
    $('dot').className = 'dot off';
    if(e.status === 401){
      $('login-modal').hidden = false;
      $('livetxt').textContent = 'Sign in required';
    }else{
      $('livetxt').textContent = 'Dashboard server stopped';
    }
  }finally{
    ticking = false;
  }
}

const THEMES = [['ember', 'Ember'], ['daylight', 'Daylight'], ['midnight', 'Midnight'], ['hickory', 'Hickory'], ['smoke', 'Smoke'], ['auto', 'Match system']];
let themeChoice = 'ember';
try { themeChoice = new URLSearchParams(location.search).get('theme') || localStorage.getItem('grill-theme') || 'ember'; } catch (e) {}
const systemLight = matchMedia('(prefers-color-scheme: light)');

function applyTheme(choice, save){
  if(!THEMES.some(t => t[0] === choice)) choice = 'ember';
  themeChoice = choice;
  document.documentElement.dataset.theme = choice === 'auto' ? (systemLight.matches ? 'daylight' : 'ember') : choice;
  if(save){ try { localStorage.setItem('grill-theme', choice); } catch (e) {} }
  $('theme-name').textContent = THEMES.find(t => t[0] === choice)[1];
  document.querySelector('meta[name=theme-color]').content = C('bg');
  const menu = $('theme-menu');
  menu.textContent = '';
  for(const [id, label] of THEMES){
    const sw = el('span', {class: `sw${id === 'auto' ? ' auto' : ''}`, ...(id === 'auto' ? {} : {'data-theme': id})},
      el('i'), el('i'), el('i'));
    menu.appendChild(el('button', {'data-pick': id, class: id === choice ? 'sel' : ''}, sw, label));
  }
  if(state) render(); else drawGauge(null, null, true);
}
function placeThemeMenu(){
  const m = $('theme-menu');
  m.style.left = '';
  m.style.right = '0px';
  const r = m.getBoundingClientRect();
  if(r.left < 8){ m.style.right = 'auto'; m.style.left = '0px'; }
  const r2 = m.getBoundingClientRect();
  if(r2.right > innerWidth - 8) m.style.left = (8 - m.parentElement.getBoundingClientRect().left) + 'px';
}
$('theme-btn').addEventListener('click', e => {
  e.stopPropagation();
  $('theme-menu').hidden = !$('theme-menu').hidden;
  if(!$('theme-menu').hidden) placeThemeMenu();
});
$('theme-menu').addEventListener('click', e => {
  const b = e.target.closest('button[data-pick]');
  if(!b) return;
  applyTheme(b.dataset.pick, true);
  $('theme-menu').hidden = true;
});
document.addEventListener('click', e => { if(!e.target.closest('.theme-wrap')) $('theme-menu').hidden = true; });
systemLight.addEventListener('change', () => { if(themeChoice === 'auto') applyTheme('auto'); });
applyTheme(themeChoice);

const closeAllModals = () => {
  for(const id of ['alerts-modal', 'poweroff-modal', 'cook-modal']) $(id).hidden = true;
  $('theme-menu').hidden = true;
};
for(const id of ['alerts-modal', 'poweroff-modal', 'cook-modal']){
  $(id).addEventListener('click', e => { if(e.target === $(id)) $(id).hidden = true; });
}
document.addEventListener('keydown', e => { if(e.key === 'Escape') closeAllModals(); });

$('ranges').addEventListener('click', e => {
  const b = e.target.closest('button');
  if(!b) return;
  range = +b.dataset.r;
  document.querySelectorAll('#ranges button').forEach(x => x.classList.toggle('sel', x === b));
  drawChart();
  loadOlder();
});
new ResizeObserver(() => drawChart()).observe($('chart'));
tick();
loadCooks();
setInterval(tick, 2000);
