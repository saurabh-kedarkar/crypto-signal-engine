/* Crypto Signal Engine dashboard: WebSocket client, charts, notifications. */
'use strict';

// ------------------------------------------------------------------ helpers
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const decimals = (p) => { const a = Math.abs(p || 0); return a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : a >= 0.01 ? 5 : 8; };
const fp = (p) => (p == null || isNaN(p) ? '—' : Number(p).toLocaleString('en-US', { minimumFractionDigits: decimals(p), maximumFractionDigits: decimals(p) }));
const fusd = (v, sign = true) => (v == null || isNaN(v) ? '—' : `${sign && v > 0 ? '+' : ''}${Number(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
const fpct = (v, d = 2) => (v == null || isNaN(v) ? '—' : `${v > 0 ? '+' : ''}${Number(v).toFixed(d)}%`);
const fnum = (v, d = 2) => (v == null || isNaN(v) ? '—' : Number(v).toFixed(d));
const cls = (v) => (v > 0 ? 'pos' : v < 0 ? 'neg' : 'muted');
const fdt = (ms) => (ms ? new Date(ms).toLocaleString(undefined, { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—');
const fdur = (ms) => { if (ms == null || ms < 0) return '—'; const m = Math.round(ms / 60000); return m < 60 ? `${m}m` : m < 1440 ? `${(m / 60).toFixed(1)}h` : `${(m / 1440).toFixed(1)}d`; };
const api = async (path, opts) => { const r = await fetch(path, opts); if (!r.ok) throw new Error(`${r.status} ${await r.text()}`); return r.json(); };
const LS = { get: (k, d) => { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } }, set: (k, v) => localStorage.setItem(k, JSON.stringify(v)) };

const S = {
  ws: null, wsDelay: 1000, settings: null, symbols: [], timeframes: [],
  chartSymbol: null, chartTf: null, trades: new Map(), signals: [], scanner: {}, configs: [],
  prices: {}, selected: null, priceLines: [], lastPrice: {}, histOffset: 0, histLimit: 100,
};

// ------------------------------------------------------------------ tabs
$$('.tab').forEach((b) => b.addEventListener('click', () => {
  $$('.tab').forEach((x) => x.classList.toggle('tab-active', x === b));
  $$('.tab-panel').forEach((p) => p.classList.toggle('hidden', p.id !== `tab-${b.dataset.tab}`));
  if (b.dataset.tab === 'analytics') loadAnalytics();
  if (b.dataset.tab === 'history') loadHistory();
  if (b.dataset.tab === 'validation') loadConfigs();
}));

// ------------------------------------------------------------------ main chart
const chartOpts = (el) => ({
  autoSize: true,
  layout: { background: { type: 'solid', color: '#11151d' }, textColor: '#94a3b8', fontSize: 11 },
  grid: { vertLines: { color: '#1b2130' }, horzLines: { color: '#1b2130' } },
  rightPriceScale: { borderColor: '#262e40' },
  timeScale: { borderColor: '#262e40', timeVisible: true, secondsVisible: false },
  crosshair: { mode: 0 },
});
const chart = LightweightCharts.createChart($('#chart'), chartOpts());
const candleSeries = chart.addCandlestickSeries({ upColor: '#22c55e', downColor: '#ef4444', borderVisible: false, wickUpColor: '#22c55e', wickDownColor: '#ef4444' });
const volSeries = chart.addHistogramSeries({ priceFormat: { type: 'volume' }, priceScaleId: 'vol' });
chart.priceScale('vol').applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });

const toBar = (c) => ({ time: Math.floor(c[0] / 1000), open: c[1], high: c[2], low: c[3], close: c[4] });
const toVol = (c) => ({ time: Math.floor(c[0] / 1000), value: c[5], color: c[4] >= c[1] ? '#22c55e40' : '#ef444440' });

async function loadChart() {
  const { chartSymbol: sym, chartTf: tf } = S;
  $$('#chartTfs button').forEach((b) => b.classList.toggle('btn-primary', b.dataset.tf === tf));
  try {
    const rows = await api(`/api/candles?symbol=${encodeURIComponent(sym)}&timeframe=${tf}&limit=600`);
    if (rows.length) {
      const d = decimals(rows[rows.length - 1][4]);
      candleSeries.applyOptions({ priceFormat: { type: 'price', precision: d, minMove: 1 / 10 ** d } });
    }
    candleSeries.setData(rows.map(toBar));
    volSeries.setData(rows.map(toVol));
    S.chartFirstTime = rows.length ? Math.floor(rows[0][0] / 1000) : 0;
    S.chartEmpty = !rows.length;
    if (!rows.length) { clearTimeout(S.chartRetry); S.chartRetry = setTimeout(loadChart, 3000); } // market still warming up
    chart.timeScale().scrollToRealTime();
  } catch (e) { toast('Chart', `Could not load candles: ${e.message}`, '#f59e0b'); }
  wsSend({ action: 'subscribe_chart', symbol: sym, timeframe: tf });
  updateMarkers();
  autoSelectTrade();
}

function updateMarkers() {
  const ms = S.signals
    .filter((s) => s.symbol === S.chartSymbol && s.timeframe === S.chartTf && s.candle_time / 1000 >= (S.chartFirstTime || 0))
    .map((s) => ({
      time: Math.floor(s.candle_time / 1000),
      position: s.side === 'LONG' ? 'belowBar' : 'aboveBar',
      color: s.side === 'LONG' ? '#22c55e' : '#ef4444',
      shape: s.side === 'LONG' ? 'arrowUp' : 'arrowDown',
      text: `#${s.id} ${Math.round(s.confidence_score)}`,
    }))
    .sort((a, b) => a.time - b.time);
  candleSeries.setMarkers(ms);
}

function clearLevels() { S.priceLines.forEach((l) => candleSeries.removePriceLine(l)); S.priceLines = []; }

function drawLevels(t) {
  clearLevels();
  if (!t) { $('#chartTradeLabel').textContent = ''; return; }
  const L = (price, color, title, style = 0, width = 1) => price != null && S.priceLines.push(candleSeries.createPriceLine({ price, color, title, lineWidth: width, lineStyle: style, axisLabelVisible: true }));
  const targets = t.targets || [t.tp1, t.tp2, t.tp3];
  L(t.entry_price, '#38bdf8', 'Entry', 0, 2);
  const sl = t.sl ?? t.current_sl ?? t.sl_price;
  const sl0 = t.initial_sl ?? t.sl_price;
  if (sl0 != null && Math.abs(sl0 - sl) > 1e-12) L(sl0, '#f43f5e66', 'Initial SL', 2);
  L(sl, '#f43f5e', t.sl_mode && t.sl_mode !== 'INITIAL' ? `SL (${t.sl_mode.toLowerCase()})` : 'SL', 0, 2);
  ['#22c55e', '#16a34a', '#15803d'].forEach((c, i) => L(targets[i], c, `TP${i + 1}${(t.tp_hits ?? t.max_tp_hit ?? 0) > i ? ' ✓' : ''}`, (t.tp_hits ?? t.max_tp_hit ?? 0) > i ? 1 : 0));
  $('#chartTradeLabel').innerHTML = `Plotting <b>#${t.signal_id ?? t.id}</b> ${esc(t.side)} ${esc(t.symbol)} ${esc(t.timeframe)}`;
}

function selectTrade(id, switchChart = true) {
  S.selected = id;
  const t = S.trades.get(id) || S.signals.find((s) => s.id === id);
  if (!t) return;
  if (switchChart && (t.symbol !== S.chartSymbol || t.timeframe !== S.chartTf)) {
    S.chartSymbol = t.symbol; S.chartTf = t.timeframe; $('#chartSymbol').value = t.symbol; loadChart().then(() => drawLevels(t));
  } else drawLevels(t);
  $$('.trade-card').forEach((c) => c.classList.toggle('selected', Number(c.dataset.id) === id));
}

function autoSelectTrade() {
  const sel = S.selected != null && (S.trades.get(S.selected) || S.signals.find((s) => s.id === S.selected));
  if (sel && sel.symbol === S.chartSymbol) { drawLevels(sel); return; }
  const t = [...S.trades.values()].find((x) => x.symbol === S.chartSymbol && x.timeframe === S.chartTf) || [...S.trades.values()].find((x) => x.symbol === S.chartSymbol);
  S.selected = t ? t.signal_id : null;
  drawLevels(t || null);
}

$('#chartSymbol').addEventListener('change', (e) => { S.chartSymbol = e.target.value; S.selected = null; loadChart(); });

// ------------------------------------------------------------------ active trades
function progressHTML(t) {
  const sgn = t.side === 'LONG' ? 1 : -1;
  const lo = t.initial_sl; const hi = t.targets[2];
  const pos = (p) => Math.max(0, Math.min(100, ((p - lo) * sgn) / ((hi - lo) * sgn) * 100));
  const marks = [['E', t.entry_price], ['TP1', t.targets[0]], ['TP2', t.targets[1]]].map(([n, p]) => `<div class="mark" style="left:${pos(p)}%"><span>${n}</span></div>`).join('');
  const slMark = t.sl_mode !== 'INITIAL' ? `<div class="mark" style="left:${pos(t.sl)}%;background:#f43f5e"><span style="color:#f87171">SL</span></div>` : '';
  return `<div class="progress" style="--entry:${pos(t.entry_price)}%">${marks}${slMark}<div class="dot" data-f="dot" style="left:${pos(t.current_price)}%"></div></div>`;
}

function tradeCardHTML(t) {
  return `<div class="trade-card ${S.selected === t.signal_id ? 'selected' : ''}" data-id="${t.signal_id}">
    <div class="flex items-center gap-2">
      <span class="pill ${t.side === 'LONG' ? 'pill-long' : 'pill-short'}">${t.side}</span>
      <b>${esc(t.symbol)}</b><span class="text-xs text-slate-400">${esc(t.timeframe)} · #${t.signal_id}</span>
      <span class="pill pill-status" data-f="status">${t.status}</span>
      <span class="ml-auto font-mono text-base" data-f="price">${fp(t.current_price)}</span>
    </div>
    <div class="mt-1.5 grid grid-cols-3 gap-x-2 text-xs">
      <div><span class="muted">uPnL</span> <span class="font-mono" data-f="upnl">—</span></div>
      <div><span class="muted">Total</span> <span class="font-mono" data-f="total">—</span></div>
      <div><span class="muted">R</span> <span class="font-mono" data-f="r">—</span></div>
      <div><span class="muted">Entry</span> <span class="font-mono">${fp(t.entry_price)}</span></div>
      <div><span class="muted">SL</span> <span class="font-mono" data-f="sl">${fp(t.sl)}</span></div>
      <div><span class="muted">Size</span> <span class="font-mono" data-f="qty">${fnum(t.qty_open, 4)}</span></div>
      <div><span class="muted">MFE</span> <span class="font-mono pos" data-f="mfe">—</span></div>
      <div><span class="muted">MAE</span> <span class="font-mono neg" data-f="mae">—</span></div>
      <div><span class="muted">Stop</span> <span data-f="slmode">${t.sl_mode}</span></div>
    </div>
    <div class="mt-3 mb-4 px-1" data-f="prog">${progressHTML(t)}</div>
    <div class="flex items-center justify-between text-[11px] text-slate-500">
      <span>TP ${t.targets.map(fp).join(' / ')}</span>
      <span>conf ${Math.round(t.confidence_score)} · RR ${fnum(t.risk_reward)} · open ${fdur(Date.now() - t.entry_time)}</span>
      <button class="btn btn-danger btn-sm" data-close="${t.signal_id}">Close</button>
    </div>
  </div>`;
}

function updateCard(card, t) {
  const f = (k) => card.querySelector(`[data-f="${k}"]`);
  const priceEl = f('price');
  const prev = S.lastPrice[t.signal_id];
  priceEl.textContent = fp(t.current_price);
  if (prev != null && prev !== t.current_price) {
    priceEl.classList.remove('flash-up', 'flash-down'); void priceEl.offsetWidth;
    priceEl.classList.add(t.current_price > prev ? 'flash-up' : 'flash-down');
  }
  S.lastPrice[t.signal_id] = t.current_price;
  const set = (k, html, c) => { const el = f(k); el.innerHTML = html; if (c) { el.classList.remove('pos', 'neg', 'muted'); el.classList.add(c); } };
  set('upnl', `${fusd(t.unrealized_pnl)} (${fpct(t.unrealized_pnl_pct)})`, cls(t.unrealized_pnl));
  set('total', fusd(t.total_pnl), cls(t.total_pnl));
  set('r', `${fnum(t.total_r)}R`, cls(t.total_r));
  set('mfe', `${fusd(t.mfe_usd)} (${fnum(t.mfe_r)}R)`);
  set('mae', `${fusd(t.mae_usd)} (${fnum(t.mae_r)}R)`);
  set('sl', fp(t.sl)); set('qty', fnum(t.qty_open, 4)); set('status', t.status); set('slmode', t.sl_mode);
  const prog = f('prog');
  if (prog.dataset.key !== `${t.sl}|${t.tp_hits}`) { prog.innerHTML = progressHTML(t); prog.dataset.key = `${t.sl}|${t.tp_hits}`; }
  else {
    const sgn = t.side === 'LONG' ? 1 : -1; const lo = t.initial_sl; const hi = t.targets[2];
    f('dot').style.left = `${Math.max(0, Math.min(100, ((t.current_price - lo) * sgn) / ((hi - lo) * sgn) * 100))}%`;
  }
}

function renderTrades(list) {
  const ids = list.map((t) => t.signal_id);
  const prevIds = [...S.trades.keys()];
  const changed = ids.length !== prevIds.length || ids.some((id) => !S.trades.has(id));
  const prevSel = S.selected != null ? S.trades.get(S.selected) : null;
  S.trades = new Map(list.map((t) => [t.signal_id, t]));
  const box = $('#activeTrades');
  if (changed) {
    box.innerHTML = list.length ? list.map(tradeCardHTML).join('') : '<p class="empty">No open trades. New signals open here automatically.</p>';
  }
  list.forEach((t) => { const card = box.querySelector(`[data-id="${t.signal_id}"]`); if (card) updateCard(card, t); });
  $('#activeCount').textContent = `${list.length} open`;
  $('#hdrOpen').textContent = list.length;
  const upnl = list.reduce((a, t) => a + (t.unrealized_pnl || 0), 0);
  $('#hdrUpnl').textContent = fusd(upnl); $('#hdrUpnl').className = `font-mono ${cls(upnl)}`;
  // keep plotted levels in sync with stop moves / TP hits
  const sel = S.selected != null ? S.trades.get(S.selected) : null;
  if (sel && (!prevSel || prevSel.sl !== sel.sl || prevSel.tp_hits !== sel.tp_hits) && sel.symbol === S.chartSymbol) drawLevels(sel);
  if (changed) autoSelectTrade();
}

$('#activeTrades').addEventListener('click', async (e) => {
  const closeBtn = e.target.closest('[data-close]');
  if (closeBtn) {
    e.stopPropagation();
    const id = Number(closeBtn.dataset.close);
    if (!confirm(`Close trade #${id} at market?`)) return;
    try { await api(`/api/trades/${id}/close`, { method: 'POST' }); } catch (err) { toast('Close failed', err.message, '#ef4444'); }
    return;
  }
  const card = e.target.closest('.trade-card');
  if (card) selectTrade(Number(card.dataset.id));
});

// ------------------------------------------------------------------ signal feed
function signalCardHTML(s) {
  const reasons = (s.reasons || []).filter((r) => r.passed && r.points > 0).map((r) => `<span class="rounded bg-ink-700 px-1.5 py-0.5 text-[10px] text-slate-300">${esc(r.factor)} +${Math.round(r.points)}</span>`).join(' ');
  const pnl = s.trade && s.trade.exit_time ? `<span class="font-mono ${cls(s.trade.realized_pnl_usd)}">${fusd(s.trade.realized_pnl_usd)} (${fnum(s.trade.r_multiple)}R)</span>` : '';
  return `<div class="trade-card" data-sig="${s.id}">
    <div class="flex flex-wrap items-center gap-2">
      <span class="pill ${s.side === 'LONG' ? 'pill-long' : 'pill-short'}">${s.side}</span>
      <b>${esc(s.symbol)}</b><span class="text-xs text-slate-400">${esc(s.timeframe)} · #${s.id}</span>
      <span class="pill pill-status">${esc(s.status)}</span>
      <span class="rounded bg-sky-900/60 px-1.5 text-xs text-sky-200">conf ${Math.round(s.confidence_score)}</span>
      <span class="ml-auto text-xs text-slate-400">${fdt(s.created_ms)}</span>
    </div>
    <div class="mt-1.5 grid grid-cols-3 gap-x-3 gap-y-0.5 font-mono text-xs sm:grid-cols-6">
      <div><span class="muted">Entry</span> ${fp(s.entry_price)}</div>
      <div><span class="muted">SL</span> <span class="neg">${fp(s.sl_price)}</span></div>
      <div><span class="muted">TP1</span> <span class="pos">${fp(s.tp1)}</span></div>
      <div><span class="muted">TP2</span> <span class="pos">${fp(s.tp2)}</span></div>
      <div><span class="muted">TP3</span> <span class="pos">${fp(s.tp3)}</span></div>
      <div><span class="muted">R:R</span> ${fnum(s.risk_reward)}</div>
    </div>
    <div class="mt-1.5 flex flex-wrap items-center gap-1">${reasons}<span class="ml-auto">${pnl}</span></div>
  </div>`;
}

function renderSignals() {
  const f = $('#feedFilter').value;
  const open = ['ACTIVE', 'TP1_HIT', 'TP2_HIT'];
  const list = S.signals.filter((s) => !f || (f === 'OPEN' ? open.includes(s.status) : !open.includes(s.status)));
  $('#signalFeed').innerHTML = list.length ? list.slice(0, 100).map(signalCardHTML).join('') : '<p class="empty">No signals yet. Signals appear when a validated pair/timeframe meets every confluence rule on a closed candle.</p>';
  updateMarkers();
}
$('#feedFilter').addEventListener('change', renderSignals);
$('#signalFeed').addEventListener('click', (e) => { const c = e.target.closest('[data-sig]'); if (c) openSignal(Number(c.dataset.sig)); });

function upsertSignal(sig) {
  const i = S.signals.findIndex((s) => s.id === sig.id);
  if (i >= 0) S.signals[i] = { ...S.signals[i], ...sig }; else S.signals.unshift(sig);
  S.signals.sort((a, b) => b.id - a.id);
  renderSignals();
}

// ------------------------------------------------------------------ signal modal
async function openSignal(id) {
  let d;
  try { d = await api(`/api/signals/${id}`); } catch (e) { toast('Signal', e.message, '#ef4444'); return; }
  $('#mTitle').innerHTML = `<span class="pill ${d.side === 'LONG' ? 'pill-long' : 'pill-short'}">${d.side}</span> ${esc(d.symbol)} ${esc(d.timeframe)} · Signal #${d.id} <span class="pill pill-status">${esc(d.status)}</span>`;
  const cats = ['TREND', 'MOMENTUM', 'VOLATILITY_VOLUME', 'RISK'];
  const reasons = cats.map((c) => {
    const rs = (d.reasons || []).filter((r) => r.category === c);
    const pts = rs.reduce((a, r) => a + r.points, 0);
    return `<div class="rounded border border-ink-700 p-2"><div class="mb-1 flex justify-between text-xs"><b>${c.replace('_', ' / ')}</b>${c !== 'RISK' ? `<span>${Math.round(pts)} pts</span>` : ''}</div>
      ${rs.map((r) => `<div class="flex gap-2 py-0.5 text-xs"><span>${r.passed ? '✅' : '▫️'}</span><div><b>${esc(r.factor)}</b>${r.points ? ` <span class="text-sky-300">+${fnum(r.points, 1)}</span>` : ''}<div class="text-slate-400">${esc(r.detail)}</div></div></div>`).join('')}</div>`;
  }).join('');
  const ind = Object.entries(d.indicators || {}).map(([k, v]) => `<div class="flex justify-between gap-2 border-b border-ink-800 py-0.5"><span class="muted">${esc(k)}</span><span class="font-mono">${v == null ? '—' : Math.abs(v) >= 1 ? fp(v) : Number(v).toPrecision(4)}</span></div>`).join('');
  const ev = (d.events || []).map((e) => `<div class="flex gap-3 border-b border-ink-800 py-1 text-xs"><span class="w-36 shrink-0 text-slate-400">${fdt(e.created_ms)}</span><b class="w-40 shrink-0">${esc(e.event_type)}</b><span>${esc(e.message)}</span></div>`).join('');
  const t = d.trade || {};
  const bal = S.settings ? S.settings.equity : 10000; const rp = S.settings ? S.settings.risk_per_trade_pct : 1;
  $('#mBody').innerHTML = `
    <div class="grid gap-3 md:grid-cols-6 text-sm">
      ${[['Entry', d.entry_price], ['Stop', d.sl_price], ['TP1', d.tp1], ['TP2', d.tp2], ['TP3', d.tp3]].map(([k, v]) => `<div class="kpi"><div class="k">${k}</div><div class="v font-mono">${fp(v)}</div></div>`).join('')}
      <div class="kpi"><div class="k">Conf · R:R</div><div class="v">${Math.round(d.confidence_score)} · ${fnum(d.risk_reward)}</div></div>
    </div>
    <div class="mt-3 grid gap-3 md:grid-cols-4 text-sm">
      <div class="kpi"><div class="k">Realized PnL</div><div class="v ${cls(t.realized_pnl_usd)}">${fusd(t.realized_pnl_usd)} <span class="text-xs">${fnum(t.r_multiple)}R</span></div></div>
      <div class="kpi"><div class="k">Fees</div><div class="v">${fusd(t.fees_usd, false)}</div></div>
      <div class="kpi"><div class="k">MFE / MAE</div><div class="v text-sm"><span class="pos">${fusd(t.max_favorable_excursion)}</span> / <span class="neg">${fusd(t.max_adverse_excursion)}</span></div></div>
      <div class="kpi"><div class="k">Exit</div><div class="v text-sm">${esc(t.exit_reason || 'open')} ${t.avg_exit_price ? '· avg ' + fp(t.avg_exit_price) : ''}</div></div>
    </div>
    <h3 class="card-title mt-4">Why this signal triggered</h3>
    <div class="grid gap-2 md:grid-cols-2">${reasons}</div>
    <div class="mt-4 grid gap-4 md:grid-cols-2">
      <div><h3 class="card-title">Indicator snapshot (signal candle)</h3><div class="text-xs">${ind}</div></div>
      <div>
        <h3 class="card-title">Position sizing calculator</h3>
        <div class="flex flex-wrap gap-2 text-xs">
          <label>Balance <input id="psBal" type="number" class="input w-28" value="${Math.round(bal)}"></label>
          <label>Risk % <input id="psRisk" type="number" step="0.1" class="input w-20" value="${rp}"></label>
          <label>Max lev <input id="psLev" type="number" step="0.5" class="input w-16" value="${S.settings ? S.settings.max_leverage : 3}"></label>
        </div>
        <div id="psOut" class="mt-2 font-mono text-sm"></div>
        <h3 class="card-title mt-4">Lifecycle</h3><div>${ev || '<p class="empty">No events</p>'}</div>
        <button id="mPlot" class="btn btn-primary mt-3">Show on chart</button>
      </div>
    </div>`;
  const calc = () => {
    const B = Number($('#psBal').value); const R = Number($('#psRisk').value); const lev = Number($('#psLev').value);
    const s = S.settings || { taker_fee: 0.0005, slippage_bps: 3 };
    const perUnit = Math.abs(d.entry_price - d.sl_price) + d.entry_price * 2 * (s.taker_fee + s.slippage_bps / 1e4);
    let qty = (B * R / 100) / perUnit; let capped = false;
    if (qty * d.entry_price > B * lev) { qty = (B * lev) / d.entry_price; capped = true; }
    const notional = qty * d.entry_price;
    $('#psOut').innerHTML = `Qty <b>${qty.toPrecision(6)}</b> · Notional <b>${fusd(notional, false)}</b> · Lev <b>${(notional / B).toFixed(2)}x</b> · Risk <b>${fusd(qty * perUnit, false)}</b>${capped ? ' <span class="text-amber-300">(leverage-capped)</span>' : ''}`;
  };
  ['#psBal', '#psRisk', '#psLev'].forEach((s) => $(s).addEventListener('input', calc)); calc();
  $('#mPlot').addEventListener('click', () => { closeModal(); upsertSignal(d); selectTrade(d.id); });
  $('#modal').classList.remove('hidden'); $('#modal').classList.add('flex');
}
const closeModal = () => { $('#modal').classList.add('hidden'); $('#modal').classList.remove('flex'); };
$('#mClose').addEventListener('click', closeModal);
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeModal(); $('#drawer').classList.remove('open'); } });

// ------------------------------------------------------------------ scanner
function renderScanner() {
  const rows = Object.values(S.scanner).sort((a, b) => (a.symbol + a.timeframe).localeCompare(b.symbol + b.timeframe));
  if (!rows.length) return;
  const conf = (v, setup) => v == null ? '—' : `<span class="${v >= (S.settings?.min_confidence ?? 55) ? 'text-sky-300 font-semibold' : ''}">${Math.round(v)}</span>`;
  $('#scannerBody').innerHTML = rows.map((r) => `<tr>
    <td>${esc(r.symbol)}</td><td>${esc(r.timeframe)}</td>
    <td>${r.enabled ? '<span class="badge badge-ok">live</span>' : '<span class="badge badge-warn" title="Not validated by backtest">off</span>'}</td>
    <td class="${r.trend === 'UP' ? 'long' : r.trend === 'DOWN' ? 'short' : 'muted'}">${esc(r.trend || '—')}</td>
    <td class="font-mono">${fp(r.close)}</td><td>${fnum(r.rsi, 1)}</td><td>${fnum(r.adx, 1)}</td><td>${fnum(r.vol_ratio, 2)}</td>
    <td>${conf(r.long_conf)}</td><td>${conf(r.short_conf)}</td>
    <td class="max-w-[260px] truncate text-xs text-slate-400" title="${esc(r.note)}">${esc(r.note || '')} <span class="muted">${fdt(r.candle_time)}</span></td></tr>`).join('');
}

// ------------------------------------------------------------------ status badges
function setMarketStatus(m) {
  if (!m) return;
  const streams = Object.values(m.streams || {});
  const bad = streams.filter((s) => s.state !== 'live' && s.state !== 'connected').length;
  const b = $('#mdBadge');
  if (!m.ready) { b.className = 'badge badge-warn'; b.textContent = `${m.exchange}: warming up`; }
  else if (bad) { b.className = 'badge badge-warn'; b.textContent = `${m.exchange} ${m.mode}: ${bad} reconnecting`; }
  else { b.className = 'badge badge-ok'; b.textContent = `${m.exchange} · ${m.mode}`; }
  b.title = streams.map((s) => `${s.state} ${s.detail || ''}`).join('\n');
  Object.assign(S.prices, m.prices || {});
  if (m.ready && S.chartEmpty && S.chartSymbol) loadChart();
}

function setValidation(v) {
  const b = $('#valBadge');
  if (v.running) {
    b.className = 'badge badge-info'; b.textContent = `Validating ${v.done}/${v.total}${v.current ? ' · ' + v.current : ''}`;
    $('#valProgress').classList.remove('hidden');
    $('#valBar').style.width = `${v.total ? (v.done / v.total) * 100 : 0}%`;
    $('#valText').textContent = `Grid search + out-of-sample test: ${v.done}/${v.total} ${v.current ? '— ' + v.current : ''}`;
  } else {
    b.className = 'badge hidden';
    $('#valProgress').classList.add('hidden');
    if (v.error) toast('Validation', v.error, '#f59e0b');
  }
  $('#btnValidate').disabled = !!v.running;
}

// ------------------------------------------------------------------ websocket
function wsSend(obj) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(obj)); }

function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  S.ws = ws;
  ws.onopen = () => {
    S.wsDelay = 1000;
    $('#wsBadge').className = 'badge badge-ok'; $('#wsBadge').textContent = 'Live';
    if (S.chartSymbol) loadChart(); // re-sync candles after any gap
  };
  ws.onmessage = (ev) => { try { handle(JSON.parse(ev.data)); } catch (e) { console.error(e); } };
  ws.onclose = () => {
    $('#wsBadge').className = 'badge badge-off'; $('#wsBadge').textContent = `Reconnecting…`;
    const d = S.wsDelay + Math.random() * 500; S.wsDelay = Math.min(S.wsDelay * 2, 30000);
    setTimeout(connectWS, d);
  };
  ws.onerror = () => ws.close();
}
setInterval(() => wsSend({ action: 'ping' }), 20000);

function handle(m) {
  switch (m.type) {
    case 'snapshot':
      setMarketStatus(m.market);
      S.signals = m.signals || []; renderSignals();
      renderTrades(m.trades || []);
      (m.scanner || []).forEach((r) => { S.scanner[`${r.symbol}|${r.timeframe}`] = r; }); renderScanner();
      setValidation(m.validation || {});
      S.configs = m.configs || []; renderConfigs();
      break;
    case 'ticks': {
      Object.assign(S.prices, m.prices);
      renderTrades(m.trades || []);
      const p = S.prices[S.chartSymbol];
      if (p != null) $('#chartPrice').textContent = fp(p);
      break;
    }
    case 'candle':
      if (m.symbol === S.chartSymbol && m.timeframe === S.chartTf) {
        try { candleSeries.update(toBar(m.candle)); volSeries.update(toVol(m.candle)); } catch (e) { /* out-of-order update after reload */ }
      }
      break;
    case 'signal':
      upsertSignal(m.signal);
      break;
    case 'trade_event':
      onTradeEvent(m);
      break;
    case 'trade_closed':
      S.trades.delete(m.signal_id);
      renderTrades([...S.trades.values()]);
      api(`/api/signals/${m.signal_id}`).then(upsertSignal).catch(() => {});
      break;
    case 'scanner':
      S.scanner[`${m.row.symbol}|${m.row.timeframe}`] = m.row; renderScanner();
      break;
    case 'status':
      setMarketStatus(m.market);
      break;
    case 'validation':
      setValidation(m);
      break;
    case 'configs':
      S.configs = m.configs; renderConfigs();
      break;
    default: break;
  }
}

// ------------------------------------------------------------------ notifications
const NOTIF_GROUPS = {
  signal: { label: 'New signal', types: ['SIGNAL_TRIGGERED'], def: true },
  tp: { label: 'TP1 / TP2 / TP3 hit', types: ['TP1_HIT', 'TP2_HIT', 'TP3_HIT'], def: true },
  sl: { label: 'Stop-loss hit', types: ['SL_HIT'], def: true },
  be: { label: 'SL → breakeven', types: ['SL_MOVED_BREAKEVEN'], def: true },
  trail: { label: 'Trailing SL moved', types: ['TRAILING_SL_MOVED'], def: false },
  closed: { label: 'Trade closed', types: ['CLOSED', 'TIME_EXIT', 'MANUAL_CLOSE'], def: false },
};
const filters = LS.get('notifFilters', Object.fromEntries(Object.entries(NOTIF_GROUPS).map(([k, g]) => [k, g.def])));
let soundOn = LS.get('soundOn', true);
let notifHistory = LS.get('notifHistory', []);
let unread = 0;
let swReg = null;

function groupOf(type) { return Object.keys(NOTIF_GROUPS).find((k) => NOTIF_GROUPS[k].types.includes(type)); }

function describe(m) {
  const e = m.event; const s = m.signal || {};
  const tag = `${e.symbol} ${e.side || ''} ${e.timeframe || ''}`.trim();
  switch (e.type) {
    case 'SIGNAL_TRIGGERED':
      return { icon: e.side === 'LONG' ? '🟢' : '🔴', color: e.side === 'LONG' ? '#22c55e' : '#ef4444', title: `${e.side} ${e.symbol} · ${e.timeframe}`,
        body: `Entry ${fp(e.entry_price)} | SL ${fp(e.sl)} | TP1 ${fp(e.targets[0])} | Confidence ${Math.round(e.confidence_score)}` };
    case 'TP1_HIT': case 'TP2_HIT': case 'TP3_HIT':
      return { icon: '🎯', color: '#22c55e', title: `${e.type.slice(0, 3)} hit — ${tag}`, body: e.message, good: true };
    case 'SL_HIT':
      return { icon: '🛑', color: '#ef4444', title: `Stop hit — ${tag}`, body: e.message, bad: (e.data?.sl_mode || 'INITIAL') === 'INITIAL' };
    case 'SL_MOVED_BREAKEVEN':
      return { icon: '🛡️', color: '#38bdf8', title: `Stop → breakeven — ${tag}`, body: e.message, good: true };
    case 'TRAILING_SL_MOVED':
      return { icon: '↗️', color: '#38bdf8', title: `Trailing stop moved — ${tag}`, body: e.message };
    case 'CLOSED': {
      const pnl = e.data?.realized_pnl;
      return { icon: pnl >= 0 ? '✅' : '❌', color: pnl >= 0 ? '#22c55e' : '#ef4444', title: `Trade closed — ${tag}`, body: e.message, good: pnl >= 0, bad: pnl < 0 };
    }
    case 'TEST': return { icon: '🔔', color: '#38bdf8', title: 'Test notification', body: e.message, good: true };
    default: return { icon: 'ℹ️', color: '#94a3b8', title: `${e.type} — ${tag}`, body: e.message };
  }
}

function onTradeEvent(m) {
  const e = m.event;
  if (!m.test && e.signal_id && m.signal) upsertSignal({ ...m.signal });
  const g = m.test ? 'test' : groupOf(e.type);
  if (!m.test && (!g || !filters[g])) return;
  const d = describe(m);
  notifHistory.unshift({ ts: e.ts || Date.now(), type: e.type, title: `${d.icon} ${d.title}`, body: d.body, color: d.color, signal_id: e.signal_id });
  notifHistory = notifHistory.slice(0, 200); LS.set('notifHistory', notifHistory);
  unread += 1; renderNotifHistory();
  toast(`${d.icon} ${d.title}`, d.body, d.color, e.signal_id);
  browserNotify(`${d.icon} ${d.title}`, d.body, e.signal_id, `${e.signal_id || 'test'}-${e.type}-${e.ts}`);
  if (soundOn) chime(d.bad ? 'bad' : d.good ? 'good' : 'info');
}

async function browserNotify(title, body, signalId, tag) {
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  const opts = { body, tag, icon: '/static/img/icon.svg', badge: '/static/img/icon.svg', renotify: true, data: { url: '/', signal_id: signalId } };
  try {
    if (swReg) await swReg.showNotification(title, opts);
    else { const n = new Notification(title, opts); n.onclick = () => { window.focus(); if (signalId) openSignal(signalId); }; }
  } catch (err) { console.warn('notification failed', err); }
}

let audioCtx = null;
function chime(kind) {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    const seq = kind === 'good' ? [660, 880, 1320] : kind === 'bad' ? [520, 390, 260] : [740, 988];
    seq.forEach((f, i) => {
      const o = audioCtx.createOscillator(); const g = audioCtx.createGain();
      const t0 = audioCtx.currentTime + i * 0.13;
      o.type = 'sine'; o.frequency.value = f; o.connect(g); g.connect(audioCtx.destination);
      g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(0.18, t0 + 0.02); g.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.25);
      o.start(t0); o.stop(t0 + 0.27);
    });
  } catch { /* audio unavailable */ }
}
// Browsers only allow audio after a user gesture: unlock on first interaction.
document.addEventListener('click', () => { if (!audioCtx) { try { audioCtx = new (window.AudioContext || window.webkitAudioContext)(); } catch { /* ignore */ } } }, { once: true });

function toast(title, body, color = '#38bdf8', signalId = null) {
  const el = document.createElement('div');
  el.className = 'toast'; el.style.borderLeftColor = color;
  el.innerHTML = `<div class="font-semibold">${esc(title)}</div><div class="mt-0.5 text-xs text-slate-300">${esc(body)}</div>`;
  if (signalId) { el.style.cursor = 'pointer'; el.onclick = () => openSignal(signalId); }
  $('#toasts').appendChild(el);
  setTimeout(() => el.remove(), 7000);
}

function renderNotifHistory() {
  const c = $('#notifCount');
  c.textContent = unread; c.classList.toggle('hidden', unread === 0);
  $('#notifList').innerHTML = notifHistory.length ? notifHistory.map((n) => `<div class="rounded border border-ink-700 bg-ink-850 p-2 text-sm" style="border-left:3px solid ${n.color}" ${n.signal_id ? `data-sig="${n.signal_id}"` : ''}>
    <div class="flex justify-between gap-2"><b>${esc(n.title)}</b><span class="shrink-0 text-[10px] text-slate-500">${fdt(n.ts)}</span></div>
    <div class="text-xs text-slate-400">${esc(n.body)}</div></div>`).join('') : '<p class="empty">No notifications yet.</p>';
}
$('#notifList').addEventListener('click', (e) => { const c = e.target.closest('[data-sig]'); if (c) openSignal(Number(c.dataset.sig)); });

function renderNotifFilters() {
  $('#notifFilters').innerHTML = Object.entries(NOTIF_GROUPS).map(([k, g]) => `<label class="flex items-center gap-1.5 text-xs"><input type="checkbox" data-nf="${k}" ${filters[k] ? 'checked' : ''}> ${g.label}</label>`).join('');
  $$('#notifFilters input').forEach((i) => i.addEventListener('change', () => { filters[i.dataset.nf] = i.checked; LS.set('notifFilters', filters); }));
}

function refreshPermissionUI() {
  const b = $('#btnNotify');
  if (!('Notification' in window)) { b.textContent = 'Notifications unsupported'; b.disabled = true; $('#permText').textContent = 'This browser has no Notification API; in-page toasts and sound still work.'; return; }
  const p = Notification.permission;
  b.textContent = p === 'granted' ? 'Notifications on ✓' : p === 'denied' ? 'Notifications blocked' : 'Enable Notifications';
  b.className = `btn ${p === 'granted' ? '' : p === 'denied' ? 'btn-danger' : 'btn-primary'}`;
  $('#permText').textContent = p === 'granted' ? 'Browser notifications are enabled. They also fire while this tab is in the background (keep the tab open).'
    : p === 'denied' ? 'Blocked by the browser. Allow notifications for this site in the address-bar site settings, then reload.'
    : 'Click "Enable Notifications" to allow desktop alerts.';
}

$('#btnNotify').addEventListener('click', async () => {
  if (!('Notification' in window)) return;
  if (Notification.permission === 'default') { await Notification.requestPermission(); }
  refreshPermissionUI();
  if (Notification.permission === 'granted') browserNotify('🔔 Notifications enabled', 'You will be alerted on new signals, targets and stops.', null, 'enabled');
});
$('#btnSound').addEventListener('click', () => { soundOn = !soundOn; LS.set('soundOn', soundOn); $('#btnSound').textContent = `🔔 Sound: ${soundOn ? 'on' : 'off'}`; if (soundOn) chime('info'); });
$('#btnTest').addEventListener('click', async () => {
  try { await api('/api/notifications/test', { method: 'POST' }); } catch (e) { toast('Test failed', e.message, '#ef4444'); }
});
$('#btnDrawer').addEventListener('click', () => { $('#drawer').classList.add('open'); unread = 0; renderNotifHistory(); });
$('#btnCloseDrawer').addEventListener('click', () => $('#drawer').classList.remove('open'));
$('#btnClearNotif').addEventListener('click', () => { notifHistory = []; LS.set('notifHistory', []); renderNotifHistory(); });

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').then((r) => { swReg = r; }).catch((e) => console.warn('SW registration failed', e));
  navigator.serviceWorker.addEventListener('message', (e) => { if (e.data?.type === 'open_signal' && e.data.data?.signal_id) openSignal(e.data.data.signal_id); });
}

// ------------------------------------------------------------------ analytics
const mkChart = (id) => LightweightCharts.createChart($(id), { ...chartOpts(), timeScale: { borderColor: '#262e40', timeVisible: true } });
let AN = null;
function ensureAnalyticsCharts() {
  if (AN) return AN;
  const eq = mkChart('#eqChart'); const dd = mkChart('#ddChart'); const daily = mkChart('#dailyChart'); const monthly = mkChart('#monthlyChart');
  AN = {
    eq: eq.addAreaSeries({ lineColor: '#38bdf8', topColor: '#38bdf840', bottomColor: '#38bdf805', lineWidth: 2 }),
    dd: dd.addAreaSeries({ lineColor: '#f43f5e', topColor: '#f43f5e05', bottomColor: '#f43f5e40', lineWidth: 2, invertFilledArea: true }),
    daily: daily.addHistogramSeries({}), monthly: monthly.addHistogramSeries({}), charts: [eq, dd, daily, monthly],
  };
  return AN;
}
const uniqTimes = (pts) => { let last = -Infinity; return pts.map((p) => { let t = Math.floor(p.time / 1000); if (t <= last) t = last + 1; last = t; return { ...p, time: t }; }); };

async function loadAnalytics() {
  const q = new URLSearchParams(); if ($('#anSymbol').value) q.set('symbol', $('#anSymbol').value); if ($('#anTf').value) q.set('timeframe', $('#anTf').value);
  let r; try { r = await api(`/api/analytics?${q}`); } catch (e) { toast('Analytics', e.message, '#ef4444'); return; }
  const s = r.summary;
  const k = (label, v, c = '') => `<div class="kpi"><div class="k">${label}</div><div class="v ${c}">${v}</div></div>`;
  $('#kpis').innerHTML = [
    k('Net PnL', fusd(s.net_pnl), cls(s.net_pnl)), k('Return', fpct(s.return_pct), cls(s.return_pct)), k('Trades', s.trades),
    k('Win rate', `${fnum(s.win_rate, 1)}%`), k('Profit factor', fnum(s.profit_factor)), k('Expectancy', `${fusd(s.expectancy_usd)} <span class="text-xs">${fnum(s.expectancy_r)}R</span>`, cls(s.expectancy_usd)),
    k('Max drawdown', `${fusd(s.max_drawdown_usd)} <span class="text-xs">${fpct(s.max_drawdown_pct)}</span>`, 'neg'),
    k('Sharpe', fnum(s.sharpe)), k('Sortino', fnum(s.sortino)), k('Avg win', fusd(s.avg_win), 'pos'), k('Avg loss', fusd(s.avg_loss), 'neg'),
    k('Win/Loss ratio', fnum(s.win_loss_ratio)), k('Avg hold', `${fnum(s.avg_hold_hours, 1)}h`), k('Fees paid', fusd(s.total_fees, false)),
  ].join('');
  const A = ensureAnalyticsCharts();
  const curve = r.equity_curve || [];
  const start = curve.length ? [{ time: curve[0].time - 1000, equity: s.initial_balance, drawdown_pct: 0 }] : [];
  const pts = uniqTimes([...start, ...curve]);
  A.eq.setData(pts.map((p) => ({ time: p.time, value: p.equity })));
  A.dd.setData(pts.map((p) => ({ time: p.time, value: p.drawdown_pct })));
  A.daily.setData((r.daily_pnl || []).map((d) => ({ time: d.period, value: d.pnl, color: d.pnl >= 0 ? '#22c55e' : '#ef4444' })));
  A.monthly.setData((r.monthly_pnl || []).map((d) => ({ time: `${d.period}-01`, value: d.pnl, color: d.pnl >= 0 ? '#22c55e' : '#ef4444' })));
  A.charts.forEach((c) => c.timeScale().fitContent());
  const table = (title, rows) => {
    const max = Math.max(1, ...rows.map((x) => Math.abs(x.net_pnl)));
    return `<div class="card p-0"><h3 class="card-title px-3 pt-3">${title}</h3><table class="tbl"><thead><tr><th></th><th>Trades</th><th>Net PnL</th><th>Win %</th><th>PF</th><th>Exp R</th><th>Hold h</th></tr></thead><tbody>
      ${rows.length ? rows.map((x) => `<tr><td>${esc(x.key)}</td><td>${x.trades}</td><td class="bar-cell ${cls(x.net_pnl)}"><div class="bar" style="width:${Math.abs(x.net_pnl) / max * 100}%;background:${x.net_pnl >= 0 ? '#22c55e' : '#ef4444'}"></div>${fusd(x.net_pnl)}</td><td>${fnum(x.win_rate, 1)}</td><td>${fnum(x.profit_factor)}</td><td class="${cls(x.expectancy_r)}">${fnum(x.expectancy_r)}</td><td>${fnum(x.avg_hold_hours, 1)}</td></tr>`).join('') : '<tr><td colspan="7" class="empty">No data</td></tr>'}
    </tbody></table></div>`;
  };
  $('#breakdowns').innerHTML = table('By coin', r.by_symbol) + table('By timeframe', r.by_timeframe) + table('Long vs Short', r.by_side)
    + table('By confidence bucket', r.by_confidence) + table('By exit reason', r.by_exit_reason);
}
$('#anRefresh').addEventListener('click', loadAnalytics);
['#anSymbol', '#anTf'].forEach((s) => $(s).addEventListener('change', loadAnalytics));

// ------------------------------------------------------------------ history
function historyQuery() {
  const q = new URLSearchParams();
  const v = (id) => $(id).value.trim();
  if (v('#hSearch')) q.set('search', v('#hSearch')); if (v('#hSymbol')) q.set('symbol', v('#hSymbol'));
  if (v('#hTf')) q.set('timeframe', v('#hTf')); if (v('#hSide')) q.set('side', v('#hSide'));
  if (v('#hFrom')) q.set('start', `${v('#hFrom')}T00:00:00`); if (v('#hTo')) q.set('end', `${v('#hTo')}T23:59:59`);
  return q;
}
async function loadHistory() {
  const q = historyQuery();
  $('#hCsv').href = `/api/export/trades.csv?${q}`;
  q.set('limit', S.histLimit); q.set('offset', S.histOffset);
  let r; try { r = await api(`/api/trades/history?${q}`); } catch (e) { toast('History', e.message, '#ef4444'); return; }
  $('#historyBody').innerHTML = r.rows.length ? r.rows.map((t) => `<tr class="cursor-pointer" data-sig="${t.signal_id}">
    <td>${t.signal_id}</td><td>${esc(t.symbol)}</td><td>${esc(t.timeframe)}</td><td class="${t.side === 'LONG' ? 'long' : 'short'}">${t.side}</td>
    <td>${Math.round(t.confidence_score)}</td><td>${fdt(t.entry_ms)}</td><td class="font-mono">${fp(t.entry_price)}</td><td class="font-mono">${fp(t.avg_exit_price)}</td>
    <td>${fnum(t.position_size, 4)}</td><td class="${cls(t.realized_pnl_usd)}">${fusd(t.realized_pnl_usd)}</td><td class="${cls(t.realized_pnl_pct)}">${fpct(t.realized_pnl_pct)}</td>
    <td class="${cls(t.r_multiple)}">${fnum(t.r_multiple)}</td><td>${fusd(t.fees_usd, false)}</td><td class="pos">${fusd(t.max_favorable_excursion)}</td><td class="neg">${fusd(t.max_adverse_excursion)}</td>
    <td>${t.max_tp_hit}</td><td>${esc(t.exit_reason)}</td><td>${fdur(t.exit_ms - t.entry_ms)}</td></tr>`).join('')
    : '<tr><td colspan="18" class="empty">No closed trades match.</td></tr>';
  $('#hPage').textContent = `${r.total ? S.histOffset + 1 : 0}–${Math.min(S.histOffset + S.histLimit, r.total)} of ${r.total}`;
  $('#hPrev').disabled = S.histOffset === 0; $('#hNext').disabled = S.histOffset + S.histLimit >= r.total;
}
$('#hApply').addEventListener('click', () => { S.histOffset = 0; loadHistory(); });
$('#hSearch').addEventListener('keydown', (e) => { if (e.key === 'Enter') { S.histOffset = 0; loadHistory(); } });
$('#hPrev').addEventListener('click', () => { S.histOffset = Math.max(0, S.histOffset - S.histLimit); loadHistory(); });
$('#hNext').addEventListener('click', () => { S.histOffset += S.histLimit; loadHistory(); });
$('#historyBody').addEventListener('click', (e) => { const r = e.target.closest('[data-sig]'); if (r) openSignal(Number(r.dataset.sig)); });

// ------------------------------------------------------------------ validation
async function loadConfigs() {
  try { const r = await api('/api/configs'); S.configs = r.configs; renderConfigs(); setValidation(r.validation); } catch (e) { toast('Configs', e.message, '#ef4444'); }
}
function renderConfigs() {
  const tfSec = { '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '2h': 7200, '4h': 14400, '1d': 86400 };
  const rows = [...(S.configs || [])].sort((a, b) => a.symbol.localeCompare(b.symbol) || (tfSec[a.timeframe] || 0) - (tfSec[b.timeframe] || 0));
  if (!rows.length) { $('#configBody').innerHTML = '<tr><td colspan="15" class="empty">No validation results yet — it runs automatically on first start (a few minutes).</td></tr>'; return; }
  $('#configBody').innerHTML = rows.map((c) => {
    const is = c.in_sample || {}; const oos = c.out_of_sample || {}; const full = c.full || {}; const p = c.params || {};
    const ov = c.manual_override === true ? 'on' : c.manual_override === false ? 'off' : 'auto';
    return `<tr>
      <td>${esc(c.symbol)}</td><td>${esc(c.timeframe)}</td>
      <td>${c.is_live ? '<span class="badge badge-ok">LIVE</span>' : '<span class="badge badge-off">OFF</span>'}${c.manual_override != null ? ' <span class="text-[10px] text-amber-300">manual</span>' : ''}</td>
      <td>${is.trades ?? '—'}</td><td class="${cls(is.expectancy_r)}">${fnum(is.expectancy_r, 3)}</td><td>${fnum(is.profit_factor)}</td><td>${fnum(is.t_stat)}</td>
      <td>${oos.trades ?? '—'}</td><td class="${cls(oos.expectancy_r)}">${fnum(oos.expectancy_r, 3)}</td><td>${fnum(oos.profit_factor)}</td>
      <td class="${cls(full.net_pnl)}">${fusd(full.net_pnl)}</td><td class="neg">${fnum(full.max_drawdown_pct)}</td>
      <td class="text-[11px] text-slate-400">ADX≥${p.adx_min} · conf≥${p.min_confidence} · vol×${p.vol_mult} · TP ${(p.tp_r || []).join('/')}R</td>
      <td class="max-w-[320px] whitespace-normal text-[11px] text-slate-400">${esc(c.reason)}</td>
      <td><select class="input text-xs" data-ov="${c.id}"><option value="auto" ${ov === 'auto' ? 'selected' : ''}>Auto</option><option value="on" ${ov === 'on' ? 'selected' : ''}>Force on</option><option value="off" ${ov === 'off' ? 'selected' : ''}>Force off</option></select></td>
    </tr>`;
  }).join('');
  $$('#configBody [data-ov]').forEach((sel) => sel.addEventListener('change', async () => {
    const override = sel.value === 'auto' ? null : sel.value === 'on';
    if (override === true && !confirm('Force-enable live signals for a configuration that may not have passed validation?')) { renderConfigs(); return; }
    try { await api(`/api/configs/${sel.dataset.ov}/override`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ override }) }); loadConfigs(); }
    catch (e) { toast('Override failed', e.message, '#ef4444'); }
  }));
}
$('#btnValidate').addEventListener('click', async () => {
  try { const r = await api('/api/backtest/validate', { method: 'POST' }); if (!r.started) toast('Validation', 'Already running', '#f59e0b'); } catch (e) { toast('Validation', e.message, '#ef4444'); }
});

// ------------------------------------------------------------------ boot
(async function boot() {
  renderNotifFilters(); renderNotifHistory(); refreshPermissionUI();
  $('#btnSound').textContent = `🔔 Sound: ${soundOn ? 'on' : 'off'}`;
  try {
    const st = await api('/api/status');
    S.settings = st.settings; S.symbols = st.settings.symbols; S.timeframes = st.settings.timeframes;
    $('#hdrEquity').textContent = fusd(st.settings.equity, false);
    setMarketStatus(st.market);
  } catch (e) { toast('Status', e.message, '#ef4444'); S.symbols = ['BTC/USDT']; S.timeframes = ['15m']; }
  const opt = (v) => `<option value="${esc(v)}">${esc(v)}</option>`;
  $('#chartSymbol').innerHTML = S.symbols.map(opt).join('');
  ['#anSymbol', '#hSymbol'].forEach((id) => $(id).insertAdjacentHTML('beforeend', S.symbols.map(opt).join('')));
  ['#anTf', '#hTf'].forEach((id) => $(id).insertAdjacentHTML('beforeend', S.timeframes.map(opt).join('')));
  $('#chartTfs').innerHTML = S.timeframes.map((tf) => `<button class="btn btn-sm" data-tf="${tf}">${tf}</button>`).join('');
  $$('#chartTfs button').forEach((b) => b.addEventListener('click', () => { S.chartTf = b.dataset.tf; loadChart(); }));
  S.chartSymbol = S.symbols[0]; S.chartTf = S.timeframes.includes('15m') ? '15m' : S.timeframes[0];
  connectWS();
  setInterval(async () => { try { const st = await api('/api/status'); S.settings = st.settings; $('#hdrEquity').textContent = fusd(st.settings.equity, false); } catch { /* offline */ } }, 30000);
})();
