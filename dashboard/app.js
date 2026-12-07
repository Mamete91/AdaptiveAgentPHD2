/**
 * app.js — Dashboard real-time per PHD2 Adaptive Agent
 * Connessione WebSocket + aggiornamento UI + Chart.js
 */

// ===== CONFIG =====
const MAX_CHART_POINTS = 120;  // ultimi N frame nel grafico
const WS_URL = `ws://${location.host}/ws`;
const API_BASE = `${location.protocol}//${location.host}`;

// ===== STATO =====
let wsConn = null;
let frameCount = 0;
let actionCount = 0;
let isDryRun = true;
let exposureMarkerMeta = [];  // parallel to chart labels; null or {dir, old_ms, new_ms, state}
let ninaMarkerMeta = [];      // §46: parallel; null o {penalty, conf_phd2, conf_final, state}

// ===== CHART =====
const chartCtx = document.getElementById('guide-chart').getContext('2d');
const guideChart = new Chart(chartCtx, {
  type: 'line',
  data: {
    labels: [],
    datasets: [
      {
        label: 'RMS RA',
        data: [],
        borderColor: '#5b9cf6',
        backgroundColor: 'rgba(91,156,246,0.08)',
        borderWidth: 2,
        pointRadius: 0,
        pointHoverRadius: 4,
        tension: 0.35,
        fill: true,
      },
      {
        label: 'RMS Dec',
        data: [],
        borderColor: '#34d399',
        backgroundColor: 'rgba(52,211,153,0.06)',
        borderWidth: 2,
        pointRadius: 0,
        pointHoverRadius: 4,
        tension: 0.35,
        fill: true,
      },
      {
        label: 'RMS Totale',
        data: [],
        borderColor: '#a78bfa',
        backgroundColor: 'rgba(167,139,250,0.05)',
        borderWidth: 2.5,
        pointRadius: 0,
        pointHoverRadius: 5,
        tension: 0.35,
        fill: false,
        borderDash: [],
      },
      {
        label: 'Exp. Change',
        data: [],
        borderColor: 'transparent',
        backgroundColor: (ctx) => {
          const meta = exposureMarkerMeta[ctx.dataIndex];
          if (!meta) return 'transparent';
          return meta.dir === 'UP' ? 'rgba(255,210,107,0.9)' : 'rgba(0,214,143,0.9)';
        },
        borderWidth: 0,
        showLine: false,
        pointRadius: (ctx) => (exposureMarkerMeta[ctx.dataIndex] ? 8 : 0),
        pointHoverRadius: (ctx) => (exposureMarkerMeta[ctx.dataIndex] ? 10 : 0),
        pointStyle: 'triangle',
      },
      {
        // §46 — marcatore "NINA ha modulato la confidence del SEEING"
        label: 'NINA mod',
        data: [],
        borderColor: 'transparent',
        backgroundColor: 'rgba(167,139,250,0.95)',
        borderWidth: 0,
        showLine: false,
        pointRadius: (ctx) => (ninaMarkerMeta[ctx.dataIndex] ? 7 : 0),
        pointHoverRadius: (ctx) => (ninaMarkerMeta[ctx.dataIndex] ? 9 : 0),
        pointStyle: 'rectRot',
      },
    ],
  },
  options: {
    responsive: true,
    maintainAspectRatio: false,
    animation: { duration: 0 },
    interaction: { mode: 'index', intersect: false },
    plugins: {
      legend: {
        display: true,
        labels: {
          color: '#8a9cc0',
          font: { family: 'Inter', size: 12 },
          usePointStyle: true,
          pointStyleWidth: 10,
          boxHeight: 4,
        },
      },
      tooltip: {
        backgroundColor: '#0d1424',
        borderColor: 'rgba(100,160,255,0.2)',
        borderWidth: 1,
        titleColor: '#e8f0ff',
        bodyColor: '#8a9cc0',
        filter: (item) => {
          if (item.datasetIndex === 3 && !exposureMarkerMeta[item.dataIndex]) return false;
          if (item.datasetIndex === 4 && !ninaMarkerMeta[item.dataIndex]) return false;
          return true;
        },
        callbacks: {
          label: ctx => {
            if (ctx.datasetIndex === 3) {
              const meta = exposureMarkerMeta[ctx.dataIndex];
              if (meta) return ` Exp ${meta.dir}: ${meta.old_ms}ms → ${meta.new_ms}ms`;
              return null;
            }
            if (ctx.datasetIndex === 4) {
              const meta = ninaMarkerMeta[ctx.dataIndex];
              if (meta) return ` NINA: confidence ${meta.conf_phd2}→${meta.conf_final} (trasparenza ${meta.state || ''})`;
              return null;
            }
            return ` ${ctx.dataset.label}: ${ctx.parsed.y.toFixed(3)}″`;
          },
        },
      },
    },
    scales: {
      x: {
        ticks: { display: false },
        grid: { color: 'rgba(100,160,255,0.05)' },
        border: { display: false },
      },
      y: {
        min: 0,
        suggestedMax: 1.2,
        ticks: {
          color: '#4d5f7a',
          font: { family: 'JetBrains Mono', size: 11 },
          callback: v => `${v.toFixed(2)}″`,
        },
        grid: { color: 'rgba(100,160,255,0.07)' },
        border: { display: false },
      },
    },
  },
});

// Soglie orizzontali (linee reference)
const _rmsHighPlugin = {
  id: 'threshLines',
  afterDraw(chart) {
    if (!chart.chartArea || !chart.scales || !chart.scales.y) return;
    const { ctx, chartArea: { left, right }, scales: { y } } = chart;
    const drawLine = (val, color, dash) => {
      const yPx = y.getPixelForValue(val);
      if (yPx === undefined || isNaN(yPx)) return;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.setLineDash(dash);
      ctx.beginPath();
      ctx.moveTo(left, yPx);
      ctx.lineTo(right, yPx);
      ctx.stroke();
      ctx.restore();
    };
    drawLine(0.80, 'rgba(255,154,60,0.5)', [5, 4]);   // soglia alta
    drawLine(0.35, 'rgba(0,214,143,0.4)', [5, 4]);    // soglia bassa
  },
};
Chart.register(_rmsHighPlugin);


// ===== WEBSOCKET =====
function connectWS() {
  updateConnStatus('reconnecting', 'Connessione…');

  wsConn = new WebSocket(WS_URL);

  wsConn.onopen = () => {
    updateConnStatus('connected', 'Connesso');
    // Carica stato iniziale via REST
    fetchStatus();
  };

  wsConn.onmessage = (evt) => {
    try {
      const msg = JSON.parse(evt.data);
      handleMessage(msg);
    } catch (e) {
      console.warn('WS parse error:', e);
    }
  };

  wsConn.onclose = () => {
    updateConnStatus('disconnected', 'Disconnesso');
    setTimeout(connectWS, 3000);
  };

  wsConn.onerror = () => {
    wsConn.close();
  };
}

function handleMessage(msg) {
  if (msg.type === 'guide_step') {
    updateGuideStep(msg);
  } else if (msg.type === 'status') {
    applyFullStatus(msg);
  } else if (msg.type === 'star_lost') {
    setCondition('STAR_LOST', 'mirinoLost', 'Stella persa');
  } else if (msg.type === 'start_guiding') {
    setCondition('NOMINAL', 'mirino', 'Guida avviata');
  } else if (msg.type === 'guiding_stopped') {
    setCondition('UNKNOWN', '⏸', 'Guida ferma');
  }
  // ping ignorato
}


// ===== REST STATUS =====
async function fetchStatus() {
  try {
    const r = await fetch(`${API_BASE}/status`);
    const data = await r.json();
    applyFullStatus(data);
  } catch (e) { /* nessuna conn */ }
}

function applyFullStatus(data) {
  const ctrl = data.controller || {};
  const an = data.analyzer || {};

  // §63 — ciclo del motore (raccolta dati / valuta senza intervenire / intervento)
  updateEngineCycle(ctrl.engine || {});

  // Aggiorna controller UI
  if (ctrl.guiding_state) {
    updateCtrlState(ctrl.guiding_state);
  }
  if (ctrl.ra) {
    el('ra-aggr').textContent = ctrl.ra.current_aggr?.toFixed(1) ?? '—';
    el('ra-mm').textContent = ctrl.ra.current_minmove?.toFixed(3) ?? '—';
    el('ra-param-name').textContent = ctrl.ra.aggr_param || '—';
  }
  if (ctrl.dec) {
    el('dec-aggr').textContent = ctrl.dec.current_aggr?.toFixed(1) ?? '—';
    el('dec-mm').textContent = ctrl.dec.current_minmove?.toFixed(3) ?? '—';
    el('dec-param-name').textContent = ctrl.dec.aggr_param || '—';
  }
  isDryRun = ctrl.dry_run ?? true;
  // §73 — l'interruttore nell'header non esiste più (sostituito dallo stato del
  // Safety Monitor): la MODALITÀ resta comunque visibile nel badge qui sotto.
  el('mode-badge').textContent = isDryRun ? 'MODALITÀ TEST' : 'LIVE CONTROL';
  el('mode-badge').classList.toggle('live', !isDryRun);
  

  // Aggiorna analyzer UI se disponibile
  if (an.rms_ra !== undefined) {
    updateRmsDisplay(an.rms_ra, an.rms_dec, an.rms_total);
    el('snr-val').textContent = an.snr_avg?.toFixed(1) ?? '—';
    el('hfd-val').textContent = an.hfd_avg?.toFixed(2) ?? '—';
    el('spike-val').textContent = an.spike_score !== undefined
      ? (an.spike_score * 100).toFixed(0) + '%' : '—';
    if (an.condition) {
      setConditionFromName(an.condition, an.condition_description || '');
    }
  }

  // Esposizione dinamica + escalation gate
  if (ctrl.exposure || ctrl.escalation_gate) {
    updateExposureEscalation(ctrl);
  }

  // Auto-calibrazione (pixel scale + soglie RMS adattive)
  if (ctrl.auto_calibration) {
    updateAutoCalibration(ctrl.auto_calibration);
  }

  // §31 — Seeing Diagnostic Engine
  if (ctrl.diagnostic_engine) {
    updateDiagnosticEngine(ctrl.diagnostic_engine);
  }

  // §104 — provenienza della taratura di partenza (Guiding Assistant)
  updateGaBaseline(ctrl.ga_baseline, ctrl.exposure);
  // §122 — un solo banner per tutte le fasi della serata, che nomina
  // l'Assistente di guida ovunque ci sia qualcosa da fare.
  updateFase(ctrl);
  // §45 — Transparency Index (NINA, Layer-2)
  updateTransparency(data.nina);
  updateRecoveryHint(data.recovery_hint, data.safety);
  updateMeteo(data.meteo_locale);   // §135 — solo se una stazione invia
  syncOpsRow();            // §96 — la riga operativa esiste solo se ha contenuto
  updateLevel1(data);      // §81 — include lo slot SESSIONE
  updateLevel2(data);      // §82 — solo in deviazione
  updateSkyStory(data);
  updateDynamicPanels(data);

  // §51 — Adaptive MinMove (cap adattivo)
  updateMinMoveCap(ctrl.minmove_cap);

  // Actions history
  if (ctrl.last_actions?.length) {
    el('action-log').innerHTML = ''; // prevent duplication
    ctrl.last_actions.forEach(a => addActionLog(a));
  }
}


// ===== AGGIORNAMENTO UI =====
function updateGuideStep(msg) {
  frameCount++;
  el('frame-count').textContent = `${frameCount} frame`;

  updateRmsDisplay(msg.rms_ra, msg.rms_dec, msg.rms_total);

  // Grafico — cerca azione esposizione per marker
  let expMarker = null;
  if (msg.actions?.length) {
    const expAction = msg.actions.find(a => a.axis === 'exposure');
    if (expAction) {
      expMarker = {
        dir: expAction.new_value > expAction.old_value ? 'UP' : 'DOWN',
        old_ms: Math.round(expAction.old_value),
        new_ms: Math.round(expAction.new_value),
        state: msg.condition || '',
      };
    }
  }

  // §46 — marcatore quando NINA ha modulato (penalizzato) la confidence del SEEING
  let ninaMarker = null;
  if (msg.nina_mod && msg.nina_mod.penalty > 0) {
    ninaMarker = {
      penalty: msg.nina_mod.penalty,
      conf_phd2: msg.nina_mod.conf_phd2,
      conf_final: msg.nina_mod.conf_final,
      state: msg.nina_mod.state,
    };
  }

  const ts = new Date(msg.ts * 1000).toLocaleTimeString('it-IT', { hour12: false });
  addChartPoint(ts, msg.rms_ra, msg.rms_dec, msg.rms_total, expMarker, ninaMarker);

  // Condizione
  if (msg.condition) {
    setConditionFromName(msg.condition, msg.condition_desc || '');
  }

  // Azioni controller
  if (msg.actions?.length) {
    msg.actions.forEach(a => addActionLog(a));
  }
}

function updateRmsDisplay(ra, dec, tot) {
  // Valori
  setGauge('rms-ra-val', ra, 'bar-ra');
  setGauge('rms-dec-val', dec, 'bar-dec');
  setGauge('rms-total-val', tot, 'bar-total');
}

function setGauge(valId, rms, barId) {
  const valEl = el(valId);
  const barEl = el(barId);
  if (rms === undefined || rms === null) return;

  valEl.textContent = rms.toFixed(3);

  // Classificazione colore
  let cls = 'good';
  let barColor = 'var(--green)';
  if (rms > 0.80) { cls = 'crit'; barColor = 'var(--red)'; }
  else if (rms > 0.60) { cls = 'bad'; barColor = 'var(--orange)'; }
  else if (rms > 0.35) { cls = 'warn'; barColor = 'var(--yellow)'; }

  valEl.className = `gauge-value ${cls}`;

  // Barra: mappa 0–1.5 arcsec in 0–100%
  const pct = Math.min(100, (rms / 1.5) * 100);
  barEl.style.width = pct + '%';
  barEl.style.background = barColor;
}

function addChartPoint(label, ra, dec, tot, expMarker = null, ninaMarker = null) {
  const d = guideChart.data;
  d.labels.push(label);
  d.datasets[0].data.push(ra);
  d.datasets[1].data.push(dec);
  d.datasets[2].data.push(tot);
  // 4th dataset: small y-value at marker points (renders as triangle dot)
  d.datasets[3].data.push(expMarker ? 0.06 : null);
  exposureMarkerMeta.push(expMarker);
  // 5th dataset (§46): marcatore NINA-modulazione, leggermente più in basso
  d.datasets[4].data.push(ninaMarker ? 0.03 : null);
  ninaMarkerMeta.push(ninaMarker);

  if (d.labels.length > MAX_CHART_POINTS) {
    d.labels.shift();
    d.datasets.forEach(ds => ds.data.shift());
    exposureMarkerMeta.shift();
    ninaMarkerMeta.shift();
  }
  guideChart.update('none');
}

// Condizione seeing
const CONDITION_MAP = {
  NOMINAL:         { icon: 'mirino',     color: '#00d68f', label: 'Nominale' },
  DEGRADED_SEEING: { icon: 'diagSeeing', color: '#ff9a3c', label: 'Seeing Degradato' },
  OSCILLATING:     { icon: 'diagOver'  , color: '#ffd66b', label: 'Oscillazione' },
  LOW_SNR:         { icon: 'ondaGiu',    color: '#8a9cc0', label: 'SNR Basso' },
  STAR_LOST:       { icon: 'mirinoLost', color: '#ff5555', label: 'Stella Persa' },
  UNKNOWN:         { icon: 'mirinoOff',  color: '#4d5f7a', label: 'In attesa…' },
};

function setCondition(key, iconOverride, labelOverride) {
  const cfg = CONDITION_MAP[key] || CONDITION_MAP.UNKNOWN;
  setGlyph('condition-icon', iconOverride || cfg.icon);
  el('condition-name').textContent = labelOverride || cfg.label;
  el('condition-name').style.color = cfg.color;
}

function setConditionFromName(condName, desc) {
  const cfg = CONDITION_MAP[condName] || CONDITION_MAP.UNKNOWN;
  setGlyph('condition-icon', cfg.icon);
  el('condition-name').textContent = cfg.label;
  el('condition-name').style.color = cfg.color;
  el('condition-desc').textContent = desc;
}

function updateCtrlState(state) {
  const badge = el('ctrl-state-badge');
  badge.className = `ctrl-state-badge ${state.toLowerCase()}`;
  el('ctrl-state-label').textContent = state.replace('_', ' ');
}

function updateExposureEscalation(ctrl) {
  const exp = ctrl.exposure;
  const gate = ctrl.escalation_gate;

  if (exp) {
    // State badge
    const stateName = exp.state || 'NOMINAL';
    el('exp-state-label').textContent = stateName.replace(/_/g, ' ');
    const badgeEl = el('exp-state-badge');
    badgeEl.className = 'exposure-state-badge';
    if (stateName === 'NOMINAL') badgeEl.classList.add('nominal');
    else if (stateName === 'BOOSTED_FOR_SNR') badgeEl.classList.add('boosted-snr');
    else if (stateName === 'BOOSTED_FOR_SEEING') badgeEl.classList.add('boosted-seeing');

    // Values
    const cur = exp.current_ms;
    const base = exp.base_ms;
    el('exp-current-ms').textContent = cur != null ? `${cur} ms` : '—';
    el('exp-base-ms').textContent = base != null ? `${base} ms` : '—';

    // §95 — la Base e' un riferimento dichiarato o e' stata adottata da PHD2?
    const baseEl = el('exp-base-ms');
    if (baseEl) {
      baseEl.title = exp.target_ms
        ? `Riferimento dichiarato in configurazione: ${exp.target_ms} ms`
        : 'Nessun riferimento dichiarato: base adottata da PHD2 all\'avvio';
    }

    // §95 — cosa espone PHD2 davvero. Se diverge dal valore interno e' un dato
    // diagnostico, non un dettaglio: la notte 17-18/8 l'Agente ragionava su una
    // base che nessuno aveva scelto e dalla dashboard non si poteva vedere.
    const phd2El = el('exp-phd2-ms');
    if (phd2El) {
      const phd2 = exp.phd2_ms;
      const diverge = phd2 != null && cur != null && phd2 !== cur;
      phd2El.textContent = phd2 != null ? `${phd2} ms` : '—';
      phd2El.classList.toggle('divergent', diverge);
      phd2El.title = diverge
        ? `Disallineamento: l'Agente crede ${cur} ms, PHD2 espone ${phd2} ms`
        : "L'esposizione che la camera sta usando davvero, letta da PHD2.";
    }
    el('exp-steps').textContent = exp.steps_above_base != null ? exp.steps_above_base : '—';

    // Cooldown bar
    const residuo = exp.cooldown_residuo_s ?? 0;
    const total = exp.cooldown_total_s ?? 1;
    const pct = total > 0 ? Math.min(100, (residuo / total) * 100) : 0;
    const barEl = el('exp-cooldown-bar');
    barEl.style.width = pct + '%';
    barEl.classList.toggle('hot', pct > 50);
    el('exp-cooldown-text').textContent = pct > 0 ? `${residuo.toFixed(0)}s / ${total}s` : 'pronto';
  }

  if (gate) {
    const enabledBadge = el('gate-enabled-badge');
    const gateOn = gate.enabled === true;
    enabledBadge.textContent = gateOn ? 'ATTIVO' : 'DISATTIVO';
    enabledBadge.classList.toggle('on', gateOn);

    // RA
    const raEl = el('gate-ra-badge');
    raEl.textContent = gate.ra ? 'SATURATE' : 'OK';
    raEl.className = `gate-status-badge ${gate.ra ? 'saturated' : 'ok'}`;

    // DEC
    const decEl = el('gate-dec-badge');
    decEl.textContent = gate.dec ? 'SATURATE' : 'OK';
    decEl.className = `gate-status-badge ${gate.dec ? 'saturated' : 'ok'}`;

    // Note
    const anysat = gate.ra || gate.dec;
    el('gate-note').textContent = anysat
      ? 'Gate aperto: path B può intervenire sull\'esposizione'
      : 'Gate chiuso: leve RA e DEC non ancora al limite';
  }
}

function updateAutoCalibration(ac) {
  // Pixel scale + fonte (PHD2 / TOML fallback)
  const scale = ac.pixel_scale_arcsec;
  el('autocal-scale').textContent = scale != null ? `${scale.toFixed(3)}"/px` : '—';
  const srcEl = el('autocal-source');
  const fromPhd2 = ac.pixel_scale_source === 'phd2';
  srcEl.textContent = fromPhd2 ? 'PHD2' : 'TOML';
  srcEl.className = `gate-status-badge ${fromPhd2 ? 'ok' : 'saturated'}`;

  // Baseline RMS misurata
  // §120 — la baseline calcolata dal pavimento del GA, o osservata come prima.
  const anc = (ac && ac.ancoraggio) || {};
  const ancEl = el('autocal-ancoraggio');
  if (ancEl) {
    if (anc.ancorata) {
      ancEl.textContent = `dal pavimento (${anc.pavimento}" + rig ${anc.rig}")`;
      ancEl.style.color = '#4ade80';
      ancEl.title = `pavimento misurato stanotte ${anc.pavimento}", contributo della `
        + `montatura ${anc.rig}" su ${anc.rig_campioni} notti -> baseline ${anc.prevista}"`;
    } else {
      ancEl.textContent = 'osservata';
      ancEl.style.color = '#fbbf24';
      ancEl.title = anc.motivo ? `osservata perché: ${anc.motivo}` : '';
    }
  }

  el('autocal-baseline').textContent = ac.baseline_rms_arcsec != null
    ? `${ac.baseline_rms_arcsec.toFixed(3)}"` : '—';

  // Progresso baseline (es. "42/60" o "completata")
  el('autocal-progress').textContent = ac.baseline_done
    ? 'completata' : (ac.baseline_progress || '—');

  // Soglie RMS attive (config efficace in memoria)
  el('autocal-rms-high').textContent = ac.rms_high_active != null
    ? `${ac.rms_high_active.toFixed(3)}"` : '—';
  el('autocal-rms-low').textContent = ac.rms_low_active != null
    ? `${ac.rms_low_active.toFixed(3)}"` : '—';

  // §23 — cap rms_high (proporzionale alla pixel scale)
  const capEl = el('autocal-rms-high-cap');
  const capActiveBadge = el('autocal-cap-active-badge');
  if (ac.rms_high_cap_arcsec != null) {
    capEl.textContent = `${ac.rms_high_cap_arcsec.toFixed(2)}"`;
    capActiveBadge.style.display = ac.rms_high_cap_active ? 'inline-block' : 'none';
  } else {
    capEl.textContent = '—';
    capActiveBadge.style.display = 'none';
  }

  // §23 — baseline rifiutata (sessione non rappresentativa)
  el('autocal-baseline-rejected-badge').style.display =
    ac.baseline_rejected ? 'inline-block' : 'none';

  // §25 — refresh ciclico baseline (tightest-wins)
  const refreshEl = el('autocal-refresh-status');
  if (ac.refresh_enabled === false) {
    refreshEl.textContent = 'spento';
  } else if (ac.refresh_in_progress) {
    refreshEl.textContent = 'in corso: ' + (ac.refresh_progress || '0/0');
  } else if (ac.refresh_seconds_to_next != null) {
    const total = Math.max(0, Math.floor(ac.refresh_seconds_to_next));
    const m = Math.floor(total / 60);
    const s = total % 60;
    refreshEl.textContent = `prossimo tra ${m}m ${s.toString().padStart(2, '0')}s`;
  } else {
    refreshEl.textContent = '—';
  }

  const lastBadge = el('autocal-last-refresh-badge');
  if (ac.last_refresh_action === 'applicato') {
    lastBadge.textContent = 'ULTIMO: APPLICATO';
    lastBadge.className = 'gate-status-badge ok';
    lastBadge.style.display = 'inline-block';
  } else if (ac.last_refresh_action === 'rifiutato') {
    lastBadge.textContent = 'ULTIMO: RIFIUTATO';
    lastBadge.className = 'gate-status-badge';   // neutro grigio (palette di default)
    lastBadge.style.display = 'inline-block';
  } else {
    lastBadge.style.display = 'none';
  }
}

// §31 — Seeing Diagnostic Engine
const DIAG_STATE_COLOR = {
  NOMINAL:           '#00d68f',
  SEEING:            '#ffd66b',
  OVERCORRECTION:    '#ff9a3c',
  DRIFT:             '#8b5cf6',
  UNCERTAIN:         '#8a9cc0',
  INSUFFICIENT_DATA: '#4d5f7a',
};
const DIAG_KIND_LABEL = {
  engine: 'azione motore', micro: 'micro-correzione',
  block: 'intervento BLOCK', attenuate: 'intervento ATTENUATE',
};

function fmtDelta(v) {
  if (v === undefined || v === null) return '—';
  return (v > 0 ? '+' : '') + v.toFixed(3);
}

const TRANSP_STATE = {
  CLEAR: { icon: '\u{1F30C}', color: '#4ade80', label: 'CIELO LIMPIDO' },
  HAZE:  { icon: '\u{1F32B}\uFE0F', color: '#fbbf24', label: 'VELATURE' },
  CLOUD: { icon: '\u2601\uFE0F', color: '#f87171', label: 'NUVOLE' },
};

// §96 — una sezione vuota in un contenitore flex con gap lascia comunque un
// buco verticale: la riga operativa va nascosta esplicitamente, non solo svuotata.
function syncOpsRow() {
  const row = el('ops-row');
  if (!row) { return; }
  const qualcosaDaDire = ['ga-baseline-card', 'transparency-card', 'meteo-card',
                          'recovery-card'].some(id => {
    const c = el(id);
    return c && c.style.display !== 'none';
  });
  row.hidden = !qualcosaDaDire;
}

// §122 — le fasi della serata. Il banner nomina l'Assistente di guida in OGNI
// stato in cui c'e' qualcosa da fare, e tace solo quando e' tutto a posto e la
// scheda "Taratura di partenza" dice gia' tutto.
//
// La catena e' imposta da PHD2, non da noi: la guida non parte senza
// calibrazione, e il pulsante Inizia dell'Assistente resta grigio finche' la
// guida non e' attiva (guiding_assistant.cpp:1738). Per questo la fase 2 dice
// "avvia la guida" PRIMA di parlare dell'Assistente: senza, si trova il
// pulsante spento.
const FASI = {
  non_connesso: {
    icona: '\u{1F50C}', tono: 'neutro',
    titolo: 'Assistente di guida — si parte da qui',
    sub: "Collega camera e montatura in PHD2. Poi tre passi in fila: calibrazione, "
       + "guida avviata, Assistente di guida per consentire all'Agente Adattivo di "
       + "ottimizzare le sue prestazioni.",
    tip: "Senza periferiche PHD2 non puo' fare niente. La sequenza e': collega, calibra, "
       + "avvia la guida, Assistente di guida. L'Agente prende i suoi valori dall'ultimo passo.",
  },
  non_calibrato: {
    icona: '\u{1F9ED}', tono: 'neutro',
    titolo: "Prima la calibrazione, poi l'Assistente di guida",
    sub: "Calibrare a declinazione 0 vicino al meridiano: e' lo stesso punto buono "
       + "anche per l'Assistente di Guida.",
    tip: "La calibrazione manda impulsi di prova e misura in che direzione e di quanti "
       + "pixel si sposta la stella: serve a PHD2 per sapere come correggere. L'Assistente "
       + "e' un'altra cosa — misura di quanto la stella si muove da sola. Falla a "
       + "declinazione 0 vicino al meridiano, che e' lo stesso punto buono per l'Assistente.",
  },
  pronto_senza_ga: {
    icona: '\u{1F4D0}', tono: 'neutro',
    titolo: 'Assistente di guida — da eseguire',
    sub: "Porta il telescopio al meridiano, scegli la stella e avvia la guida: solo "
       + "allora si accende Inizia nell'Assistente. Bastano 4-5 minuti di G.A. per "
       + "avere un RMS migliore tutta la notte.",
    tip: "Per 4-5 minuti l'Assistente spegne le correzioni e guarda la stella muoversi "
       + "da sola: e' l'unico momento in cui si vede il seeing vero. Da li' escono soglia "
       + "di intervento, gioco meccanico e tempo di posa, e l'Agente li adotta da solo.",
  },
  pronto_ga_vecchio: {
    icona: '\u{1F4D0}', tono: 'ambra-tenue',
    titolo: "Assistente di guida — l'ultima misura e' di un'altra notte",
    sub: "L'ultima misura e' del {DATA}. Si puo' usare, ma il seeing cambia da una sera "
       + "all'altra. Per rifarla: posiziona il telescopio al meridiano, avvia la guida, "
       + "poi Assistente di Guida per 4/5 minuti \u2192 Inizia.",
    tip: "Il seeing e' una proprieta' della notte, non del telescopio: una misura di "
       + "un'altra sera non e' sbagliata, e' di un altro cielo. Se stanotte non puoi "
       + "rifarla si continua con questa, la sessione non e' invalida.",
  },
  pronto_ga_stanotte: {
    icona: '\u2705', tono: 'verde',
    titolo: 'Assistente di guida — fatto stanotte',
    sub: "Misura delle {ORA} in vigore: MinMove {MINMOVE} px, posa {POSA} s. "
       + "Pronto per una guida stabile.",
    tip: "Questi valori li ha misurati l'Assistente stanotte, a correzioni spente. "
       + "L'Agente parte da li' e si muove dentro un recinto stretto attorno a loro.",
  },
  calibrazione: {
    icona: '\u{1F9ED}', tono: 'blu',
    titolo: 'Calibrazione in corso — Agente in pausa',
    sub: "PHD2 sta mandando impulsi di prova per capire in che direzione e di quanto "
       + "risponde la montatura. L'Agente non interviene. Appena finisce: avvia la guida "
       + "e poi l'Assistente.",
    tip: "PHD2 manda impulsi di prova per capire direzione e velocita' di risposta della "
       + "montatura su ciascun asse. L'Agente non interviene finche' non ha finito.",
  },
  misura: {
    icona: '\u23F8', tono: 'blu',
    titolo: 'Misura in corso — Agente in pausa',
    sub: "Correzioni spente per la misura — l'errore mostrato e' quello grezzo.",
    tip: "In questo momento PHD2 ha spento le correzioni per misurare il seeing della "
       + "serata. L'Agente Adattivo (AA) prendera' i valori raccomandati dall'Assistente "
       + "di Guida come riferimento per tutta la notte.",
  },
  guida_ok: {
    icona: '\u2705', tono: 'verde',
    titolo: 'Guida attiva',
    sub: "L'Agente lavora sui valori misurati stanotte dall'Assistente di Guida in "
       + "condizioni ottimali.",
    tip: "Taratura misurata stanotte a correzioni spente. Non c'e' niente da fare: la "
       + "scheda Taratura di partenza mostra i valori in vigore.",
  },
  guida_ga_vecchio: {
    icona: '\u{1F4D0}', tono: 'ambra-tenue',
    titolo: 'Guida attiva',
    sub: "Taratura dell'Assistente del {DATA}, non di stanotte.",
    tip: "Si guida con una misura di un'altra sera. Funziona, ma il seeing cambia da una "
       + "notte all'altra: alla prossima occasione conviene rifare l'Assistente.",
  },
  guida_stimata: {
    icona: '\u{1F9EE}', tono: 'ambra',
    titolo: 'Guida attiva su valori stimati',
    sub: "L'Assistente di guida non e' mai stato eseguito su questo profilo.",
    tip: "I valori di partenza sono calcolati dalla formula di PHD2 sulla scala del "
       + "sensore: funzionano, ma non sono misurati sul tuo cielo. Alla prima occasione "
       + "esegui l'Assistente di guida.",
  },
};

const MESI = ['gennaio', 'febbraio', 'marzo', 'aprile', 'maggio', 'giugno',
              'luglio', 'agosto', 'settembre', 'ottobre', 'novembre', 'dicembre'];

// Il timestamp del GA e' "YYYY-MM-DD HH:MM:SS" in ora LOCALE.
function _dataGA(ts) {
  const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})/.exec(ts || '');
  if (!m) { return { data: '—', ora: '—' }; }
  return { data: `${Number(m[3])} ${MESI[Number(m[2]) - 1]}`, ora: `${m[4]}:${m[5]}` };
}

function updateFase(ctrl) {
  const banner = el('fase-banner');
  if (!banner) { return; }
  const f = FASI[ctrl && ctrl.fase];
  if (!f) { banner.hidden = true; return; }
  const gab = (ctrl && ctrl.ga_baseline) || {};
  const q = _dataGA(gab.ga_timestamp);
  const posa = gab.ga_exposure_ms != null ? (gab.ga_exposure_ms / 1000).toFixed(1) : '—';
  const mm = gab.ra_minmove != null ? gab.ra_minmove.toFixed(2) : '—';
  const riempi = s => s.replace('{DATA}', q.data).replace('{ORA}', q.ora)
                       .replace('{MINMOVE}', mm).replace('{POSA}', posa);
  banner.hidden = false;
  banner.className = 'banner-fase tono-' + f.tono;
  banner.title = riempi(f.tip);
  setGlyph('fase-icona', f.icona);
  el('fase-titolo').textContent = f.titolo;
  el('fase-sub').textContent = riempi(f.sub);
}

// §104 — provenienza della taratura di partenza. La domanda a cui risponde:
// i MinMove da cui parte la notte sono MISURATI o STIMATI?
const GAB_STATE = {
  guide_assistant: { icon: '\u{1F4CF}', color: '#4ade80', label: 'MISURATA' },
  formula_phd2:    { icon: '\u{1F9EE}', color: '#fbbf24', label: 'STIMATA' },
  fallback_phd2:   { icon: '❔',    color: '#f87171', label: 'NON NOTA' },
};

function updateGaBaseline(gab, ctrlExp) {
  const card = el('ga-baseline-card');
  if (!card) { return; }
  if (!gab || !gab.sorgente || gab.sorgente === 'non_risolta') {
    card.style.display = 'none';
    return;
  }
  card.style.display = '';
  const cfg = GAB_STATE[gab.sorgente]
    || { icon: '❔', color: '#9ca3af', label: gab.sorgente };
  // §118 — il confine non è più "posa diversa da quella del GA", che era una regola
  // nostra: verificato sulla sorgente, PHD2 la posa del GA la salva solo per
  // mostrarla e applica il MinMove misurato comunque. Il confine è l'INTERVALLO che
  // PHD2 raccomanda per questo setup — l'unico che dichiari lui, e in base alla
  // deriva misurata di questa montatura. Dentro l'intervallo si guida sereni;
  // l'avviso, se serve, arriva dall'Agente ed è già negli `avvisi`.
  const avvisi = (gab.avvisi || []).slice();
  const posaOra = (ctrlExp && (ctrlExp.phd2_ms || ctrlExp.current_ms)) || null;
  const posaOraS = posaOra ? posaOra / 1000 : null;
  const fuoriIntervallo = (posaOraS != null
    && gab.posa_min_s != null && gab.posa_max_s != null
    && (posaOraS < gab.posa_min_s - 1e-9 || posaOraS > gab.posa_max_s + 1e-9));

  // §117 — tre stati, non due. "Misurata" e "misurata stanotte" non sono la
  // stessa cosa: il seeing è una proprietà della notte, e la zona morta è tarata
  // su quello. Una misura di un'altra notte resta valida e si usa — l'etichetta
  // dice solo che è di un'altra notte.
  const misurata = (gab.sorgente === 'guide_assistant');
  // §125 — ambra solo quando la misura e' VECCHIA (oltre la soglia in giorni),
  // non per il semplice "non e' di stanotte": una di ieri non merita un allarme.
  const vecchia = (misurata && gab.ga_vecchia === true);

  setGlyph('gab-icon', cfg.icon);
  let etichetta = cfg.label;
  if (misurata && fuoriIntervallo) { etichetta = 'MISURATA · posa fuori intervallo'; }
  else if (vecchia) { etichetta = 'MISURATA · da rifare'; }
  el('gab-state').textContent = etichetta;
  el('gab-state').style.color = ((misurata && fuoriIntervallo) || vecchia)
    ? '#fbbf24' : cfg.color;

  // §122 — il banner non si governa più da qui: c'è un unico banner delle fasi
  // (`updateFase`), che copre anche il caso "nessuna caratterizzazione".

  const desc = el('gab-detail');
  desc.textContent = avvisi.length ? avvisi[0] : (gab.dettaglio || '');
  desc.title = avvisi.length ? avvisi.join('\n') : (gab.dettaglio || '');
  desc.style.color = avvisi.length ? '#fbbf24' : '';

  const px = v => (v != null ? `${v.toFixed(2)} px` : '—');
  el('gab-ra').textContent = px(gab.ra_minmove);
  el('gab-dec').textContent = px(gab.dec_minmove);
  el('gab-snr').textContent = gab.ga_snr != null ? gab.ga_snr.toFixed(1) : '—';

  // §119 — il pavimento misurato ad anello aperto. Informativo: non entra in
  // nessuna decisione finché non avremo misurato quanto vale il rapporto con
  // l'errore guidato su più notti.
  const pavEl = el('gab-pavimento');
  if (pavEl) {
    const pav = gab.pavimento_totale_arcsec;
    pavEl.textContent = (pav != null) ? `${pav.toFixed(2)}"` : '—';
    pavEl.title = (pav != null)
      ? `${pav.toFixed(2)} secondi d'arco: il minimo raggiungibile la notte della misura.`
      : '';
  }

  // §115 — errore di allineamento polare. Non è un parametro di guida: è un
  // problema a monte che l'Agente non può correggere e non deve inseguire.
  const paEl = el('gab-pa');
  if (paEl) {
    const pa = gab.pa_error_arcmin;
    const soglia = gab.pa_error_soglia_arcmin != null ? gab.pa_error_soglia_arcmin : 5.0;
    if (pa == null) {
      paEl.textContent = '—';
      paEl.style.color = '';
      paEl.title = '';
    } else {
      paEl.textContent = `${pa.toFixed(1)}'`;
      const storta = pa > soglia;
      paEl.style.color = storta ? '#fbbf24' : '#4ade80';
      paEl.title = storta
        ? `${pa.toFixed(1)} primi d'arco: sopra la soglia di ${soglia.toFixed(0)}'. `
          + 'La deriva in Declinazione che ne nasce non è seeing — riallinea la '
          + 'montatura, non toccare i parametri di guida.'
        : `${pa.toFixed(1)} primi d'arco, sotto la soglia di ${soglia.toFixed(0)}'.`;
    }
  }

  // §111 — la posa, confrontata con l'intervallo misurato dall'Assistente e con
  // il limite-deriva (che è più stringente: l'intervallo è largo 2 s per costruzione).
  const posaEl = el('gab-posa');
  if (posaEl) {
    const min = gab.posa_min_s, max = gab.posa_max_s, lim = gab.posa_limite_deriva_s;
    const ora = posaOra ? posaOra / 1000 : null;
    posaEl.style.color = '';
    if (ora == null) {
      posaEl.textContent = '—';
      posaEl.title = '';
    } else if (min == null) {
      posaEl.textContent = `${ora.toFixed(1)} s`;
      posaEl.title = "Nessuna caratterizzazione: non c'è un intervallo con cui confrontare.";
    } else {
      const fuori = (ora < min - 1e-9 || ora > max + 1e-9);
      const sopraLimite = (lim != null && ora > lim * 1.15);
      posaEl.textContent = `${ora.toFixed(1)} s`;
      if (fuori || sopraLimite) { posaEl.style.color = '#fbbf24'; }
      const cons = gab.posa_consigliata_ms;
      posaEl.title = `Intervallo raccomandato ${min.toFixed(1)}–${max.toFixed(1)} s`
        + (lim != null ? `, limite-deriva ${lim.toFixed(1)} s.` : '.')
        + (cons != null
            ? `\n\nL'Assistente consiglia ${(cons / 1000).toFixed(1)} s`
              + (Math.abs(cons / 1000 - ora) < 0.05
                  ? ', ed è quella che stai usando.'
                  : `: la tua ${ora.toFixed(1)} s va bene lo stesso finché resta `
                    + `dentro l'intervallo.`)
            : '')
        + (fuori
            ? "\n\nSei FUORI dall'intervallo raccomandato."
           : sopraLimite
            ? "\n\nSei dentro l'intervallo ma sopra il limite-deriva: "
              + "fra una correzione e l'altra la montatura si sposta più della soglia."
           : "\n\nSei dentro entrambi.");
    }
  }

  // Backlash. Un solo fatto azionabile: PHD2 non puo' uscire dalla banda
  // [floor, ceiling], e il tetto vale 1.5x il valore applicato. Se il valore
  // corrente e' incollato al tetto, l'anello chiede piu' di quanto gli sia
  // concesso. Nessun confronto con il numero dell'Assistente: quello e' un punto
  // di partenza, e PHD2 lo modula in continuazione.
  const corrente = gab.backlash_pulse_ms;
  const tetto = gab.backlash_ceiling_ms;
  const attivo = gab.backlash_enabled;
  const bl = el('gab-backlash');
  const SPIEGAZIONE =
    "Compensazione del gioco meccanico in Declinazione.\n\n"
    + "Quando la montatura inverte il senso di marcia in Dec, gli ingranaggi hanno "
    + "un piccolo vuoto da recuperare prima che il movimento riparta. PHD2 lo "
    + "compensa con un impulso in piu', e ne regola la durata da solo durante la "
    + "notte.\n\n"
    + "Non puo' pero' superare un tetto, che vale una volta e mezza il valore "
    + "applicato quando hai premuto Applica nell'Assistente di guida.";
  bl.style.color = '';
  if (corrente == null && !attivo) {
    bl.textContent = '—';
    bl.title = SPIEGAZIONE;
  } else if (attivo === false) {
    bl.textContent = 'disattivo';
    bl.style.color = '#f87171';
    bl.title = SPIEGAZIONE + "\n\nAdesso e' SPENTA: PHD2 non compensa il gioco.";
  } else if (corrente != null && tetto != null && tetto > 0 && corrente >= tetto) {
    bl.textContent = `${corrente} ms · al tetto`;
    bl.style.color = '#fbbf24';
    bl.title = SPIEGAZIONE
      + `

Adesso e' fermo esattamente contro quel tetto (${tetto} ms): vorrebbe `
      + "compensare di piu' e non ci arriva. Se capita spesso, alza il valore dalle "
      + "impostazioni avanzate di PHD2 — il tetto si sposta di conseguenza.";
  } else {
    bl.textContent = (corrente != null) ? `${corrente} ms` : '—';
    bl.title = SPIEGAZIONE
      + (tetto != null ? `

Adesso: ${corrente} ms, tetto ${tetto} ms. `
                       + "PHD2 lo regola da solo dentro questo margine." : '');
  }
}

// §45 — card Transparency Index (NINA). Graceful: senza telemetria la card è nascosta.
function updateTransparency(nina) {
  const card = el('transparency-card');
  if (!card) { return; }
  const t = (nina && nina.transparency) || null;
  if (!t || !t.enabled || !t.available || t.index == null) {
    card.style.display = 'none';
    return;
  }
  card.style.display = '';
  const cfg = TRANSP_STATE[t.state] || { icon: '\u2754', color: '#9ca3af', label: t.state || '—' };
  setGlyph('transp-icon', cfg.icon);
  el('transp-state').textContent = cfg.label;
  el('transp-state').style.color = cfg.color;
  const dpct = (t.deficit_pct != null) ? t.deficit_pct : 0;
  el('transp-index-desc').textContent = dpct > 0
    ? `−${dpct}% vs cielo limpido recente`
    : 'al livello del cielo limpido recente';
  // §66 — accanto a stelle/riferimento, il MEGLIO della serata per questo filtro:
  // rende visibile la deriva del riferimento (prima invisibile: "rana bollita").
  el('transp-stars').textContent = (t.star_count != null && t.base_stars != null)
    ? `${Math.round(t.star_count)}/${Math.round(t.base_stars)}`
      + (t.base_stars_session_best != null
         && Math.round(t.base_stars_session_best) > Math.round(t.base_stars)
          ? ` · best ${Math.round(t.base_stars_session_best)}` : '')
    : '—';
  // Deriva significativa (>15%): il metro si è spostato rispetto al meglio della notte.
  const drift = t.ref_drift_pct;
  el('transp-index-desc').title = (drift != null)
    ? `Riferimento ${drift}% sotto il meglio della serata (stesso filtro)` : '';
  el('transp-index').textContent = t.index != null ? t.index.toFixed(2) : '—';
  // §67 — contesto da NINA: filtro + target, e airmass come telemetria osservabile.
  el('transp-filter').textContent = (t.filter || '—')
    + (t.target ? ` · ${t.target}` : '')
    + (t.airmass != null ? ` · X ${t.airmass.toFixed(2)}` : '');

  // §55 (fix N6) — freschezza esplicita: FRESH (verde, età) o STANTIA (rossa,
  // età vs finestra §43). Con telemetria stantia l'indice è CONGELATO all'ultimo
  // valore: renderlo evidente evita di fidarsi di un cielo che non stiamo più vedendo.
  const freshEl = el('transp-fresh');
  if (freshEl) {
    const age = (t.age_s != null) ? Math.round(t.age_s) : null;
    if (t.fresh) {
      freshEl.textContent = age != null ? `FRESH · ${age}s` : 'FRESH';
      freshEl.style.color = '#34d399';
    } else {
      const win = (t.window_s != null) ? Math.round(t.window_s) : null;
      freshEl.textContent = (age != null && win != null)
        ? `STANTIA · ${age}s > ${win}s` : 'STANTIA';
      freshEl.style.color = '#f87171';
    }
  }
}

// ---------------------------------------------------------------------------
//  §135 — Stazione meteo locale (scheda + casella «Condensa»).
//  La logica (punto di brina, margine, livelli, tendenze) sta nell'Agente, con i
//  suoi test: qui si mostra soltanto. Senza stazione non compare nulla; con i
//  dati vecchi tutto diventa grigio: mai un colore su un dato fermo.
// ---------------------------------------------------------------------------
const MT_LV   = { verde: 'lv-green', giallo: 'lv-yellow', rosso: 'lv-red', vecchio: 'lv-stale' };
const MT_TONE = { verde: 'tone-green', giallo: 'tone-yellow', rosso: 'tone-red mt-pulse', vecchio: '' };
const MT_MSG  = {
  verde:   () => 'Asciutto: la fascia non serve',
  giallo:  () => 'Attenzione: fascia al minimo o paraluce',
  rosso:   (tipo) => `Rischio ${tipo}: accendi la fascia`,
  vecchio: () => 'Dati vecchi: il margine non è aggiornato',
};
const MT_FRECCIA = { calo: '↘', aumento: '↗', stabile: '→' };
const MT_SCALA_MIN = 8;          // °C: fondo scala minimo della barra del margine
const MT_SPARK_SPAN_MIN = 2;     // hPa: i salti di 0,1-0,2 della stazione restano piatti

// Numero all'italiana: virgola e meno tipografico, mai "−0,0".
function nIt(v, dec) {
  if (v == null || !isFinite(v)) { return '—'; }
  let r = Number(Number(v).toFixed(dec));
  if (r === 0) { r = 0; }
  return r.toFixed(dec).replace('.', ',').replace('-', '−');
}
function nItSegno(v, dec) {
  const t = nIt(v, dec);
  return (Number(Number(v).toFixed(dec)) > 0 ? '+' : '') + t;
}
function mtEta(s) {
  if (s == null) { return ''; }
  s = Math.round(s);
  return s < 60 ? `${s} s fa` : `${Math.round(s / 60)} min fa`;
}
function mtDurata(s) {
  const m = Math.round(s / 60), h = Math.floor(m / 60), r = m % 60;
  return h ? `${h} h${r ? ` ${r} min` : ''}` : `${r} min`;
}
// Testo con parti in grassetto, senza innerHTML: [testo, ['b', testo], ...]
function mtRich(id, parti) {
  const n = el(id);
  if (!n) { return; }
  n.replaceChildren(...parti.map(x => {
    if (Array.isArray(x)) { const b = document.createElement('b'); b.textContent = x[1]; return b; }
    return document.createTextNode(x);
  }));
}
function mtVerso(c) {
  if (c.verso === 'cala') { return `↘ cala ${nIt(Math.abs(c.tendenza_c_h), 1)} °C/h`; }
  if (c.verso === 'sale') { return `↗ sale ${nIt(c.tendenza_c_h, 1)} °C/h`; }
  if (c.verso === 'stabile') { return '→ stabile'; }
  return ' ';
}

function updateMeteo(m) {
  const card = el('meteo-card'), slot = el('l1-meteo'), strip = el('l1-strip');
  if (!card || !slot) { return; }
  const presente = !!(m && m.enabled && m.accettati > 0);
  card.style.display = presente ? '' : 'none';
  slot.hidden = !presente;
  if (strip) { strip.classList.toggle('con-meteo', presente); }
  if (!presente) { return; }

  const fresco = !!m.fresh;
  const v = m.valori || {};
  card.classList.toggle('mt-stale', !fresco);
  el('mt-dot').className = 'status-dot ' + (fresco ? 'connected' : 'disconnected');
  el('mt-fresh').textContent = (fresco ? 'locale · ' : 'dati vecchi · ') + mtEta(m.age_s);
  el('mt-temp').textContent = nIt(v.temp_c, 1);
  el('mt-rh').textContent = v.umidita != null ? `${v.umidita} %` : '—';

  // --- condensa
  const c = m.condensa;
  el('mt-dew').hidden = !c;
  el('mt-brina-box').hidden = !c;
  el('mt-rugiada-box').hidden = !c;
  let tip = '';
  if (c) {
    const brina = c.tipo === 'brina';
    const lv = c.livello in MT_LV ? c.livello : 'vecchio';
    // §135-bis — umidita', brina e rugiada sempre in vista. In colore quella che si
    // formerebbe per prima (la soglia del margine), l'altra in grigio. Sopra zero
    // (punto di rugiada >= 0) la brina non c'e': il vapore diventa prima rugiada.
    el('mt-punti').className = 'mt-punti ' + MT_LV[lv];
    el('mt-brina').textContent = brina ? `${nIt(c.brina_c, 1)} °C` : '—';
    el('mt-rugiada').textContent = `${nIt(c.rugiada_c, 1)} °C`;
    ['mt-brina-lbl', 'mt-brina'].forEach(id => el(id).classList.toggle('on', brina));
    ['mt-rugiada-lbl', 'mt-rugiada'].forEach(id => el(id).classList.toggle('on', !brina));
    el('mt-brina-box').title = brina
      ? 'Punto di brina: la temperatura alla quale il vapore si deposita come ghiaccio. ' +
        "Sotto zero viene sempre un po' prima del punto di rugiada."
      : "Sopra zero il vapore diventa rugiada prima di poter diventare ghiaccio: la brina non c'è.";
    el('mt-dew').className = 'mt-dew ' + MT_LV[lv];
    el('mt-dew-u').setAttribute('href', brina ? '#i-brina' : '#i-goccia');
    el('mt-dew-lbl').textContent = brina ? 'Margine dalla brina' : 'Margine dalla rugiada';
    el('mt-dew-val').textContent = `${nIt(c.margine_c, 1)} °C`;
    el('mt-dew-trend').textContent = fresco ? mtVerso(c) : ' ';
    el('mt-msg').textContent = MT_MSG[lv](c.tipo);

    // barra: le zone seguono le soglie dell'Agente (config [meteo_locale])
    const g = c.soglia_gialla_c, vd = c.soglia_verde_c;
    const max = Math.max(MT_SCALA_MIN, Math.ceil(vd + 3));
    const zona = c.margine_c < g ? 'red' : (c.margine_c < vd ? 'yellow' : 'green');
    [['red', g], ['yellow', vd - g], ['green', max - vd]].forEach(([z, w]) => {
      const n = el('mt-z-' + z);
      n.style.flex = String(w);
      n.classList.toggle('on', fresco && z === zona);
    });
    el('mt-mark').style.left = `${Math.min(Math.max(c.margine_c, 0), max) / max * 100}%`;
    [['mt-s-gialla', g], ['mt-s-verde', vd]].forEach(([id, x]) => {
      el(id).textContent = nIt(x, x % 1 ? 1 : 0);
      el(id).style.left = `${x / max * 100}%`;
    });
    el('mt-s-max').textContent = `${max} °C`;
    el('mt-s-max').style.left = '100%';

    // casella della striscia
    const Tipo = brina ? 'Brina' : 'Rugiada';
    const freccia = { cala: ' ↘', sale: ' ↗', stabile: ' →' }[c.verso] || '';
    const titolo = { verde: 'Asciutto', giallo: `${Tipo}: attenzione`,
                     rosso: `Rischio ${c.tipo}`, vecchio: 'Dati vecchi' }[lv];
    const val = lv === 'vecchio'
      ? `${mtDurata(m.age_s || 0)} senza invii`
      : `margine ${nIt(c.margine_c, 1)} °C${freccia}`;
    tip = `CONDENSA — ${titolo.toUpperCase()}\n` +
      (lv === 'vecchio'
        ? `Nessun invio dalla stazione da ${mtDurata(m.age_s || 0)}: il margine non è aggiornato.`
        : `L'aria deve scendere ancora di ${nIt(c.margine_c, 1)} °C prima che si formi la ${c.tipo} ` +
          `(punto di ${c.tipo} ${nIt(c.soglia_c, 1)} °C, dalla stazione meteo locale).`) +
      "\nIl tubo e le ottiche esposte al cielo sono più fredde dell'aria: il margine vero su di loro è più piccolo." +
      `\n\nVerde da ${nIt(vd, 1)} °C, giallo tra ${nIt(g, 1)} e ${nIt(vd, 1)}, rosso sotto ${nIt(g, 1)} ` +
      '(soglie provvisorie, nel file di configurazione).\nSolo informazione: non sospende e non accende nulla.';
    l1('meteo', brina ? 'brina' : 'goccia', MT_TONE[lv], titolo, val, tip);
  } else {
    l1('meteo', 'goccia', '', 'Nessuna misura', 'servono aria e umidità',
       "CONDENSA\nLa stazione non manda temperatura e umidità dell'aria: il margine non si può calcolare.");
  }

  // --- vento e pressione
  const w = m.vento, p = m.pressione;
  el('mt-wind-cell').hidden = !w;
  el('mt-press-cell').hidden = !p;
  el('mt-grid').hidden = !w && !p;
  el('mt-grid').classList.toggle('mt-one', !w || !p);
  if (w) {
    el('mt-wind').textContent = nIt(w.media_ms, 1);
    el('mt-gust').textContent = nIt(w.raffica_ms, 1);
    el('mt-gust-max').textContent = nIt(w.raffica_max_giorno_ms, 1);
    const ago = el('mt-needle');
    if (w.dir_gradi != null) {
      ago.setAttribute('transform', `rotate(${w.dir_gradi} 32 32)`);
      ago.style.visibility = '';
      mtRich('mt-dir', ['da ', ['b', w.dir_cardinale || '—'], ` · ${Math.round(w.dir_gradi)}°`]);
    } else {
      ago.style.visibility = 'hidden';
      mtRich('mt-dir', ['direzione —']);
    }
  }
  if (p) {
    el('mt-press').textContent = nIt(p.hpa, 1);
    const t = p.tendenza;
    if (!t) {
      mtRich('mt-press-trend', ['tendenza dopo 1 h']);
      el('mt-press-delta').textContent = ' ';
    } else if (t.completa) {
      mtRich('mt-press-trend', [`${MT_FRECCIA[t.verso] || ''} `, ['b', t.descrizione || '—']]);
      el('mt-press-delta').textContent = `${nItSegno(t.delta_hpa, 1)} hPa in 3 h`;
    } else {
      mtRich('mt-press-trend', [`${MT_FRECCIA[t.verso] || ''} `, ['b', `${nItSegno(t.delta_hpa, 1)} hPa`]]);
      el('mt-press-delta').textContent = `in ${mtDurata(t.finestra_s)}`;
    }
    mtSpark(p.serie || []);
  }

  // --- pioggia e batteria
  const r = m.pioggia;
  el('mt-rain').hidden = !r;
  if (r) {
    mtRich('mt-rain-txt', [['b', nIt(r.mm_h, 1)], ' mm/h · oggi ', ['b', nIt(r.giorno_mm, 1)], ' mm']);
    el('mt-rain').classList.toggle('wet', fresco && !!r.piove);
  }
  el('mt-batt').hidden = m.batteria_esterna_bassa !== true;
}

// Curva della pressione (ultime 3 ore a passi di 10 minuti, dall'Agente).
function mtSpark(serie) {
  const linea = el('mt-spark-line'), punto = el('mt-spark-dot');
  if (!linea || !punto) { return; }
  if (!serie.length) { linea.setAttribute('points', ''); punto.setAttribute('d', ''); return; }
  const W = 150, H = 30, pad = 3, inizio = 170;
  const vals = serie.map(s => s.hpa);
  const mid = (Math.max(...vals) + Math.min(...vals)) / 2;
  const span = Math.max(Math.max(...vals) - Math.min(...vals), MT_SPARK_SPAN_MIN);
  const xy = serie.map(s => [
    (inizio - s.min_fa) / inizio * W,
    H - pad - (s.hpa - (mid - span / 2)) / span * (H - 2 * pad),
  ]);
  linea.setAttribute('points', xy.length > 1 ? xy.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ') : '');
  const [lx, ly] = xy[xy.length - 1];
  punto.setAttribute('d', `M${lx.toFixed(1)} ${ly.toFixed(1)}h0`);   // tratto nullo, testa tonda
}

// ---------------------------------------------------------------------------
//  §73 — Stato del monitor Condizioni del Cielo (§78)
//  Il monitor decide nel plugin; qui si RIFLETTE soltanto. Uno stato per volta,
//  quello vero: nessuno stato inventato. La causa dell'UNSAFE è mostrata come
//  stato perché è l'azione operativa distinta ("guarda la camera" ≠ "aspetta la
//  nuvola"); il dettaglio racconta cosa sta facendo il recupero.
// ---------------------------------------------------------------------------
const SAFETY_UI = {
  SAFE: { glyph: 'scudoOk', tone: 'tone-green', title: 'Autorizzata', cause: 'SAFE',
    tip: "SESSIONE AUTORIZZATA\nNessuna condizione di rischio rilevata: la sequenza può procedere normalmente." },
  MERIDIAN_PROTECTION: { glyph: 'scudoFlip', tone: 'tone-blue', title: 'Finestra meridiano', cause: 'FLIP AUTORIZZATO',
    tip: "FINESTRA MERIDIANO\nStato transitorio: il monitor riporta safe per lasciar fare a NINA il meridian flip e lo protegge fino alla fine (ricentraggio e ripartenza della guida compresi). Sotto, il giudizio sul cielo continua: finito il flip, se il cielo non è ancora sereno la sequenza torna sospesa." },
  STAR_LOST: { glyph: 'scudoAlert', tone: 'tone-red', title: 'Sospesa', cause: 'STELLA PERSA',
    tip: "SOSPESA — STELLA PERSA\nPHD2 ha perso la stella di guida in modo persistente (oltre il tempo di consolidamento delle Opzioni del plugin: 5 minuti di fabbrica). La sequenza resta sospesa finché la stella non torna tracciata." },
  AGENT_LOST: { glyph: 'scudoAlert', tone: 'tone-red', title: 'Sospesa', cause: 'AGENTE PERSO',
    tip: "SOSPESA — AGENTE PERSO\nL'Agente è irraggiungibile durante una sessione attiva: perdere l'osservazione è di per sé una condizione di rischio. A guida volutamente ferma non scatta." },
  GUIDE_UNOBSERVABLE: { glyph: 'scudoAlert', tone: 'tone-red', title: 'Sospesa', cause: 'CANALE GUIDA MUTO',
    tip: "SOSPESA — CANALE GUIDA MUTO\nIl canale di guida non fornisce più informazioni affidabili (nessun frame mentre la guida era attesa). Controlla camera di guida, cavo e USB." },
  // §132 — la catena della guida e' rotta: NINA non e' collegato a PHD2, PHD2 e' caduto
  // o ha perso camera/montatura. La sequenza non puo' usare la guida.
  GUIDE_UNAVAILABLE: { glyph: 'scudoAlert', tone: 'tone-red', title: 'Sospesa', cause: 'GUIDA NON DISPONIBILE',
    tip: "SOSPESA — GUIDA NON DISPONIBILE\nLa guida era in uso ma la sequenza non può più usarla: NINA ha perso il collegamento con PHD2 (PHD2 chiuso o crashato), oppure PHD2 ha perso la camera di guida o la montatura (USB). Il Recovery probe prova a ricollegare la guida in NINA (al massimo una volta ogni 10 minuti); se non basta, ricollega a mano la guida in NINA e controlla cavo e USB." },
  // §126 — le nubi le dichiara la guida (§128: l'unico giudice del cielo).
  CLOUD: { glyph: 'scudoAlert', tone: 'tone-red', title: 'Sospesa', cause: 'NUBI O CAMERA GUIDA',
    tip: "SOSPESA — NUBI (O CAMERA DI GUIDA)\nIl segnale della stella di guida è sceso sotto metà del sereno ed è rimasto lì (circa 3 minuti e mezzo con i valori di fabbrica). Di solito sono nubi; se la camera di ripresa vede il campo pieno di stelle, controlla la camera di guida. Si riparte da soli quando la stella torna sopra l'80% del sereno per un minuto (cinque se intanto è cambiata la stella o la posa di guida), tracciata stabilmente.\nQuesto stato compare anche dopo una stella persa, un Agente perso o un canale di guida muto: tornata la guida, si aspetta che confermi il sereno." },
  UNKNOWN: { glyph: 'scudoIgn', tone: '', title: 'Sconosciuta', cause: 'NESSUNA NOTIZIA',
    tip: "STATO SCONOSCIUTO\nIl monitor delle Condizioni del Cielo non sta pubblicando il proprio stato: non è connesso in NINA, oppure il plugin non è attivo. Assenza di notizie non significa 'sicuro'." },
};

// §126/§128 — il cielo lo giudica la camera di guida. Il plugin pubblica "GUIDE", oppure
// "NONE" quando l'Agente in esecuzione non puo' fare da giudice: allora le nubi non sono
// giudicate e la dashboard lo dice.
// §126-sexies — quanto deve durare il sereno ADESSO (1 minuto di norma, 5 dopo un
// cambio di stella o di posa avvenuto durante l'UNSAFE).
function durataSereno(rh) {
  const s = rh && rh.sustained_target_s != null ? Number(rh.sustained_target_s) : 60;
  if (s <= 60) return 'un minuto';
  const m = Math.round(s / 60);
  return `${m} minuti`;
}

function senzaGiudice(safety) {
  // Solo con notizie fresche da un monitor collegato: a NINA chiusa l'ultimo giudice
  // noto resta nello stato, ma non deve tenere acceso l'avviso.
  return !!(safety && safety.fresh && safety.connected && safety.judge === 'NONE');
}

// §126-bis — lo stato della stella di guida MISURATO ADESSO dall'Agente. Il racconto
// del recupero non deve dire "sereno in conferma" mentre PHD2 non vede nessuna stella.
function statoStellaGuida(gh) {
  if (!gh || gh.enabled !== true) { return 'n/d'; }
  if (gh.star_lost === true) { return 'persa'; }
  if (gh.guiding_expected === false) { return 'ferma'; }
  if (gh.star_tracked !== true) { return 'muta'; }
  return 'ok';
}

// ---------------------------------------------------------------------------
//  §81 — LIVELLO 1. Cinque slot fissi. La regola che li governa: il livello 1
//  non RIASSUME, ELEGGE. Nessuna icona nuova qui sopra — ogni slot mostra una
//  delle icone del vocabolario, promossa perché è quella che adesso conta di
//  più. Così una macro-condizione non diventa mai uno stato inventato (§73).
// ---------------------------------------------------------------------------
const GUIDA_UI = {
  NORMAL:     ['mirino',     'tone-green',  'Stabile'],
  DEGRADED:   ['mirino',     'tone-yellow', 'In degrado'],
  CRITICAL:   ['mirino',     'tone-orange', 'Critico'],
  RECOVERING: ['mirinoRec',  'tone-blue',   'In recupero'],
  STAR_LOST:  ['mirinoLost', 'tone-red',    'Stella persa'],
  INACTIVE:   ['mirinoOff',  '',            'Ferma'],
};
// §94 — emoji, non glifi: il cielo ha un vocabolario che tutti conoscono gia'.
// CLEAR e' la Via Lattea e non un sole: qui si riprende di notte, e "limpido"
// significa stelle visibili.
const CIELO_UI = {
  CLEAR: ['\u{1F30C}', 'tone-green',  'Limpido'],
  HAZE:  ['\u{1F32B}\uFE0F', 'tone-yellow', 'Velatura'],
  CLOUD: ['\u2601\uFE0F', 'tone-orange', 'Coperto'],
};
const DIAG_UI = {
  NOMINAL:           ['diagStabile', 'tone-green'],
  SEEING:            ['diagSeeing',  'tone-yellow'],
  OVERCORRECTION:    ['diagOver',    'tone-orange'],
  DRIFT:             ['diagDrift',   'tone-purple'],
  UNCERTAIN:         ['diagIgn',     ''],
  INSUFFICIENT_DATA: ['diagIgn',     ''],
};
const VERDICT_IT = { CONFIRM: 'confermata', ATTENUATE: 'attenuata', BLOCK: 'bloccata' };

// §81 — scambia il glifo di un contenitore <svg><use>. Un solo punto di
// verita' per tutte le icone della dashboard: il vocabolario e' quello.
function setGlyph(id, glyph) {
  // Due modalità decise dal DOM: contenitore con <use> = icona disegnata,
  // contenitore semplice = emoji come testo. Cosi' il chiamante non deve
  // sapere quale dei due sta usando.
  const u = el(id + '-u');
  if (u) { u.setAttribute('href', '#i-' + glyph); return; }
  const e = el(id);
  if (e) { e.textContent = glyph; }
}

function l1(key, glyph, tone, title, val, tip) {
  const slot = el('l1-' + key);
  if (!slot) { return; }
  slot.className = 'l1-slot' + (key === 'ctrl' ? ' l1-primary' : '') + (tone ? ' ' + tone : '');
  const em = el('l1-' + key + '-e');          // presente solo dove usiamo le emoji
  if (em) { em.textContent = glyph; }
  else { el('l1-' + key + '-u').setAttribute('href', '#i-' + glyph); }
  el('l1-' + key + '-t').textContent = title;
  el('l1-' + key + '-v').textContent = val || '';
  slot.title = tip || '';
}

function hhmm(iso) {
  if (!iso) { return ''; }
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleTimeString('it-IT', { hour: '2-digit', minute: '2-digit' });
}

// ---------------------------------------------------------------------------
//  §82 — LIVELLO 2: "perché / cosa sta intervenendo".
//
//  Tre vincoli, tutti e tre posti in revisione e tutti e tre verificabili
//  leggendo questa funzione:
//    1. SOLO campi già esposti su /status — nessuna metrica nuova, nessuno
//       stato sintetico. Ogni voce nasce da un booleano che esiste già.
//    2. SOLO icone del vocabolario (§81). Nessuna forma nuova.
//    3. Compare SOLO in deviazione. Il verde lo mostra il livello 1, che è
//       quello che rassicura; qui si parla solo quando c'è da capire.
//
//  Rapporto col livello 1: lo slot RECUPERO lassù ELEGGE una fase sola.
//  Qui si vede anche ciò che l'elezione ha dovuto lasciare fuori — ed è
//  esattamente il compito del livello: spiegare, non riassumere.
// ---------------------------------------------------------------------------
function escAttr(s) {
  return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;')
                  .replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

let _l2Signature = null;

function updateLevel2(data) {
  const row = el('l2-row');
  if (!row) { return; }

  const ctrl = data.controller || {};
  const rh = data.recovery_hint || {};
  const gh = data.guide_health || {};
  const de = ctrl.diagnostic_engine || {};
  const unsafeOra = (data.safety || {}).state === 'UNSAFE';
  const chips = [];
  const add = (glyph, tone, label, val, tip) => chips.push([glyph, tone, label, val, tip]);

  // --- COSA RILEVO -------------------------------------------------------
  if (rh.degrading) {
    add('ondaGiu', 'tone-orange', 'Cielo dalla guida',
        `cielo in peggioramento · ${Math.round(rh.degrade_s || 0)} s`,
        "Il canale di guida vede il segnale della stella calare rispetto al sereno recente" +
        (rh.snr != null && rh.snr_ref != null ? ` (${rh.snr} contro ${rh.snr_ref})` : '') +
        ".\nÈ la guida a giudicare il cielo: se il calo dura, la sequenza viene sospesa.");
  }
  if (gh.enabled && gh.channel_ready === false) {
    const why = (gh.channel_not_ready_reasons || []).join(', ');
    add('segnaleDebole', 'tone-yellow', 'Canale guida', 'non pronto',
        (why ? why + ".\n\n" : '') +
        "Finché la stella non è tracciata in modo stabile, la guida non può confermare il " +
        "sereno: un ritorno a SAFE aspetta.");
  }

  // --- COSA STO FACENDO --------------------------------------------------
  const mm = ctrl.minmove_cap || {};
  if (mm.enabled && mm.clamping_active === true) {
    add('bandaStringe', 'tone-yellow', 'Adaptive MinMove', 'sta limitando',
        "La banda morta sta effettivamente trattenendo correzioni: il seeing chiede di non " +
        "inseguire il rumore." +
        (mm.cap_arcsec != null ? `\n\nTetto corrente ${mm.cap_arcsec}"` : '') +
        (mm.winning ? ` (vince il termine ${mm.winning}).` : '.'));
  }
  // §126 — a cielo sereno `active` e' sempre vero: e' notizia solo durante una sospensione.
  if (unsafeOra && rh.active) {
    add('nubeSu', 'tone-blue', 'Cielo dalla guida', 'sereno confermato',
        "La guida ha confermato il sereno" +
        (rh.snr != null && rh.snr_ref != null ? ` (${rh.snr} su ${rh.snr_ref})` : '') +
        ".\nCon la stella tracciata stabilmente il monitor riautorizza la sequenza entro pochi controlli.");
  }
  // §126-septies — perche' il ritorno a SAFE chiede piu' tempo del solito.
  if (unsafeOra && rh.conferma_lunga && !rh.active) {
    add('nubeFerma', 'tone-blue', 'Conferma lunga',
        `${Math.round(rh.accumulator_s || 0)}/${Math.round(rh.sustained_target_s || 300)} s`,
        "Durante la sospensione è cambiata la stella di guida o la posa" +
        (rh.conferma_lunga_motivo ? ` (${rh.conferma_lunga_motivo})` : '') +
        ".\nCon la sola SNR una stella più luminosa sotto la nube sembrerebbe sereno: per questo il sereno deve durare 5 minuti invece di uno.");
  }
  // §128 — l'Agente in esecuzione non puo' giudicare il cielo: dirlo, sempre.
  if (senzaGiudice(data.safety)) {
    add('nubeIgn', 'tone-orange', 'Nubi', 'non giudicate',
        "L'Agente in esecuzione non può fare da giudice del cielo (versione precedente alla 3.1, " +
        "o sensore del cielo spento): le nubi non portano a UNSAFE. Stella persa, canale di guida " +
        "muto e Agente perso restano attivi. Aggiorna l'Agente o riaccendi il sensore.");
  }

  // --- COSA HO DECISO ----------------------------------------------------
  // §80 — l'anello che chiude la catena rilevo -> diagnostico -> decido.
  // Solo quando la decisione ha CAMBIATO qualcosa: un CONFIRM è la norma e tace.
  const lv = de.last_verdict;
  if (lv && lv.verdict !== 'CONFIRM') {
    const att = lv.verdict === 'ATTENUATE';
    add(att ? 'gAttenua' : 'gBlocca', att ? 'tone-yellow' : 'tone-red',
        'Ultimo verdetto',
        (att ? `attenuata ×${lv.factor}` : 'bloccata') +
        (lv.context ? ` · ${lv.context}` : ''),
        `L'ultima azione proposta è stata ${att ? 'ridotta' : 'fermata'} prima di toccare la leva` +
        (lv.context ? ` (${lv.context})` : '') +
        (hhmm(lv.ts_utc) ? `, alle ${hhmm(lv.ts_utc)}` : '') + '.' +
        (lv.reason ? `\n\nMotivo: ${lv.reason}` : '') +
        "\n\nÈ l'ultimo verdetto emesso, non lo stato corrente: il Guardian non ha uno stato, " +
        "giudica una azione per volta.");
  }

  // Firma: si ridisegna solo se cambia davvero qualcosa, altrimenti il tooltip
  // aperto sotto il puntatore sparirebbe a ogni refresh.
  const sig = chips.map(c => c.slice(0, 4).join('|')).join('||');
  if (sig === _l2Signature) { return; }
  _l2Signature = sig;

  row.hidden = chips.length === 0;
  row.innerHTML = chips.map(([g, tone, lbl, val, tip]) =>
    `<div class="l2-chip ${tone}" title="${escAttr(tip)}">` +
    `<svg class="l2-ico" aria-hidden="true"><use href="#i-${g}"/></svg>` +
    `<span class="l2-lbl">${lbl}</span>` +
    `<span class="l2-val">${val}</span></div>`).join('');
}

function updateLevel1(data) {
  const ctrl = data.controller || {};

  // --- 1. CONTROLLO ADATTIVO: la DIAGNOSI, cioè la causa. Gli effetti sulle
  //        leve (MinMove che stringe, esposizione alzata, gate saturo) vivono
  //        al livello 2, dove compaiono solo se stanno accadendo.
  const de = ctrl.diagnostic_engine || {};
  if (de.enabled !== true) {
    l1('ctrl', 'diagIgn', '', 'Motore spento', 'regole di base',
       "CONTROLLO ADATTIVO — SPENTO\nIl motore diagnostico è disattivato: le leve seguono le sole regole di base, senza interpretazione del comportamento della guida.");
  } else {
    const [g, tone] = DIAG_UI[de.state] || DIAG_UI.INSUFFICIENT_DATA;
    let tip = (de.label || 'DATI INSUFFICIENTI') + "\n" + (de.suggestion || '');
    const m = de.metrics || {};
    if (m.nina_penalty != null && m.nina_penalty > 0 && m.confidence_phd2 != null) {
      tip += `\n\nConfidenza ${de.confidence}% = PHD2 ${m.confidence_phd2} − NINA ${m.nina_penalty}` +
             " (il cielo degradato abbassa la fiducia nella diagnosi).";
    }
    // §80 — ULTIMO verdetto, non "stato del Guardian": porta istante e leva
    // proprio per non poter essere letto come condizione corrente.
    const lv = de.last_verdict;
    if (lv) {
      tip += `\n\nUltimo verdetto: azione ${VERDICT_IT[lv.verdict] || lv.verdict}` +
             (lv.context ? ` su ${lv.context}` : '') +
             (lv.verdict === 'ATTENUATE' ? ` (ampiezza ×${lv.factor})` : '') +
             (hhmm(lv.ts_utc) ? ` alle ${hhmm(lv.ts_utc)}` : '') +
             (lv.reason ? ` — ${lv.reason}` : '');
    }
    const gc = de.guardian_counts || {};
    if (gc.CONFIRM || gc.ATTENUATE || gc.BLOCK) {
      tip += `\n\nIn questa sessione: ${gc.CONFIRM || 0} confermate, ` +
             `${gc.ATTENUATE || 0} attenuate, ${gc.BLOCK || 0} bloccate.`;
    }
    l1('ctrl', g, tone, de.label || 'DATI INSUFFICIENTI',
       de.confidence != null ? `confidenza ${de.confidence}%` : '', tip);
  }

  // --- 2. GUIDA: stato diretto, nessuna derivazione.
  const gs = ctrl.guiding_state || 'INACTIVE';
  const [gg, gt, gl] = GUIDA_UI[gs] || GUIDA_UI.INACTIVE;
  l1('guida', gg, gt, gl, gs.replace(/_/g, ' '),
     `GUIDA — ${gl.toUpperCase()}\nQualità della guida secondo l'Agente (${gs}). Non è il giudizio ` +
     "sul cielo: se la sequenza è sospesa lo dice lo slot Sessione.");

  // --- 3. CIELO: stato diretto. Senza pose non c'è indice, e l'assenza di dati
  //        non è mai "sereno" (stessa disciplina del §55).
  const t = (data.nina || {}).transparency || {};
  if (t.state && CIELO_UI[t.state]) {
    const [cg, ct, cl] = CIELO_UI[t.state];
    const idx = t.index != null ? Number(t.index).toFixed(2) : '—';
    let tip = `CIELO — ${cl.toUpperCase()}\nIndice di trasparenza ${idx}` +
      (t.base_stars != null ? ` sul riferimento di ${t.base_stars} stelle.` : '.');
    // §126/§128 — l'indice della camera di ripresa e' solo informazione.
    tip += "\nSolo informativo: il cielo lo giudica la camera di guida.";
    l1('cielo', cg, ct, cl, `${t.state} · ${idx}`, tip);
  } else {
    // Ignoranza dichiarata: prima ricadeva sull'icona del sereno in grigio,
    // cioe' mostrava "limpido" quando non sappiamo nulla.
    l1('cielo', '\u2754', '', 'Nessuna misura', '—',
       "CIELO — NESSUNA MISURA\nNon arrivano pose da NINA: senza immagini non c'è indice di trasparenza. L'assenza di dati non è mai «sereno»." +
       "\nL'indice è solo informativo: il cielo lo giudica la camera di guida.");
  }

  // --- 4. SESSIONE: la CONSEGUENZA operativa. Titolo = cosa accade alla
  //        sequenza; riga sotto = la causa, che è l'azione operativa distinta.
  updateSafetyState(data.safety, data.guide_health);

  // --- 5. RECUPERO: elezione per fase. A riposo resta uno slot muto, non
  //        sparisce: le posizioni fisse sono ciò che rende leggibile la striscia.
  const rh = data.recovery_hint || {};
  const unsafeOra = (data.safety || {}).state === 'UNSAFE';
  const snrRif = rh.snr != null && rh.snr_ref != null ? `${rh.snr} / ${rh.snr_ref}` : '';
  if (rh.degrading) {
    l1('recup', 'ondaGiu', 'tone-orange', 'Cielo in peggioramento',
       `${Math.round(rh.degrade_s || 0)} s`,
       "RECUPERO — CIELO IN PEGGIORAMENTO\nIl canale di guida vede il segnale della stella crollare rispetto al sereno recente" +
       (rh.snr != null && rh.snr_ref != null ? ` (${rh.snr} contro ${rh.snr_ref})` : '') +
       ".\nÈ la guida a giudicare il cielo: se il calo dura, la sequenza viene sospesa.");
  } else {
    // §126 — il racconto segue la stella di guida: nessuna posa di verifica.
    const stella = statoStellaGuida(data.guide_health);
    if (unsafeOra && stella === 'persa') {
      l1('recup', 'nubeFerma', 'tone-red', 'Stella persa', '',
         "RECUPERO — STELLA PERSA\nPHD2 cerca la stella di guida. Se resta persa a lungo, la sonda di recupero fa ripartire la guida; ritrovata la stella, la guida conferma anche il sereno prima di riautorizzare.");
    } else if (unsafeOra && stella === 'ferma') {
      l1('recup', 'nubeFerma', 'tone-orange', 'Guida ferma', '',
         "RECUPERO — GUIDA FERMA\nSenza guida il cielo non si può giudicare: la sonda di recupero la fa ripartire dopo l'intervallo minimo.");
    } else if (unsafeOra && stella === 'muta') {
      l1('recup', 'nubeFerma', 'tone-orange', 'Attendo i frame', '',
         "RECUPERO — CANALE DI GUIDA MUTO\nDalla camera di guida non arrivano frame con la stella: controlla camera, cavo e USB.");
    } else if (unsafeOra && rh.active) {
      l1('recup', 'nubeSu', 'tone-blue', 'Sereno confermato', snrRif,
         "RECUPERO — SERENO CONFERMATO\nLa guida ha confermato il sereno: con la stella tracciata stabilmente il monitor riautorizza la sequenza entro pochi controlli (circa un minuto con i valori di fabbrica).");
    } else if (unsafeOra && rh.sereno_in_conferma) {
      // §126-septies — la guida sta accumulando sereno (Agente 3.2).
      l1('recup', 'nubeSu', 'tone-blue', 'Sereno in conferma',
         `${Math.round(rh.accumulator_s || 0)}/${Math.round(rh.sustained_target_s || 60)} s`,
         "RECUPERO — SERENO IN CONFERMA\nLa stella di guida è sopra l'80% del sereno" +
         (rh.snr != null && rh.snr_ref != null ? ` (${rh.snr} su ${rh.snr_ref})` : '') +
         ": deve restarci per " + durataSereno(rh) + " prima che la guida lo confermi." +
         (rh.conferma_lunga
           ? "\nCinque minuti invece di uno perché durante la sospensione è cambiata la stella di guida o la posa: con la sola SNR una stella più luminosa sotto la nube sembrerebbe sereno."
           : ''));
    } else if (unsafeOra) {
      l1('recup', 'nubeFerma', 'tone-orange', 'Attendo il sereno', snrRif,
         "RECUPERO — IN ATTESA\nLa guida continua a osservare il cielo anche a sequenza ferma. Si riparte quando la stella torna sopra l'80% del sereno per " + durataSereno(rh) + "." +
         (rh.conferma_lunga
           ? "\nDopo un cambio di stella o di posa durante l'UNSAFE il sereno deve durare di più: con la sola SNR una stella più luminosa sotto la nube sembrerebbe sereno."
           : ''));
    } else if (rh.sky_state === 'DEGRADED' || rh.sotto_il_sereno) {
      l1('recup', 'nubeFerma', 'tone-yellow', 'Sotto il sereno', snrRif,
         "RECUPERO — CIELO SOTTO IL SERENO\nLa stella di guida è sotto l'80% del suo sereno. Si sospende solo sotto la metà, e solo se dura; per dirlo di nuovo sereno deve tornare sopra l'80% per un minuto.");
    } else {
      l1('recup', 'nubeFerma', '', 'Nessuno', '—',
         "RECUPERO — NESSUNO IN CORSO\nLa guida vede il cielo al livello del sereno. È lo stato normale di una notte buona.");
    }
  }
}

// ===========================================================================
//  §74 — PANNELLI DINAMICI
//  "L'informazione più importante non è tutto ciò che esiste, ma ciò che sta
//  succedendo adesso." I pannelli che descrivono l'ATTIVITÀ INTERNA del motore
//  restano una barra finché non lavorano davvero; quando intervengono si aprono
//  da soli e si richiudono dopo un periodo di quiete.
//
//  Restano SEMPRE visibili i pannelli di STATO GENERALE (Condizioni del Cielo,
//  Trasparenza, Recovery, grafico guida, stato Agente): sono quelli che
//  l'operatore deve poter consultare in qualsiasi momento.
//
//  Regole (deliberate, per non nascondere mai ciò che conta):
//   1. attività  -> il pannello si APRE sempre, anche se era stato chiuso a
//      mano: un intervento del motore deve attirare l'occhio, è il suo scopo.
//   2. quiete    -> si richiude dopo PANEL_IDLE_MS, MA MAI se l'operatore lo
//      ha aperto lui (pin): una scelta esplicita non viene mai contraddetta.
//   3. da chiuso la barra porta comunque lo STATO (chip), così l'informazione
//      essenziale non sparisce mai — si comprime.
//  Il log decisioni resta la memoria persistente: la chiusura non perde nulla.
// ===========================================================================

const PANEL_IDLE_MS = 120000;   // 2 min di quiete prima di richiudere

const DYNAMIC_PANELS = [
  {
    key: 'controller',
    find: () => document.querySelector('.controller-card'),
    // Attività EVENTO: il motore ha eseguito un'azione (il contatore cresce).
    read: (d) => {
      const ctrl = d.controller || {};
      const eng = ctrl.engine || {};
      const st = ctrl.guiding_state || '—';
      return {
        active: false,
        pulse: eng.actions_total || 0,
        chip: String(st).replace(/_/g, ' '),
        working: st && st !== 'INACTIVE',
      };
    },
  },
  {
    key: 'exposure',
    // La card "Esposizione Dinamica" (l'altra .exposure-card è Adaptive MinMove).
    find: () => document.querySelector('.exposure-card:not(#minmove-cap-card)'),
    // Attività STATO: esposizione sopra la base o cooldown in corso.
    read: (d) => {
      const exp = (d.controller || {}).exposure;
      if (!exp) { return { active: false, chip: '—', working: false }; }
      const steps = exp.steps_above_base || 0;
      const boosted = (exp.state || 'NOMINAL') !== 'NOMINAL';
      const cooling = (exp.cooldown_residuo_s ?? 0) > 0;
      return {
        active: boosted || steps > 0 || cooling,
        chip: boosted ? String(exp.state).replace(/_/g, ' ')
                      : (steps > 0 ? `+${steps} step` : 'NOMINAL'),
        working: boosted || steps > 0,
      };
    },
  },
  {
    key: 'escalation',
    find: () => document.querySelector('.escalation-card'),
    chipTip: "Il cancello autorizza gli interventi più incisivi solo quando le leve "
           + "normali sono esaurite. Chiuso significa che aggressività e MinMove hanno "
           + "ancora margine, e l'Agente preferisce usare quelli.",
    // Attività STATO: un asse è al limite -> il gate è APERTO (path B può agire).
    read: (d) => {
      const g = (d.controller || {}).escalation_gate;
      if (!g) { return { active: false, chip: '—', working: false }; }
      const open = !!(g.ra || g.dec);
      return {
        active: open,
        chip: open ? 'GATE APERTO' : (g.enabled ? 'GATE CHIUSO' : 'DISATTIVO'),
        working: open,
      };
    },
  },
  {
    key: 'minmove',
    find: () => document.getElementById('minmove-cap-card'),
    // Attività STATO. Attenzione ai due flag distinti del controller:
    //   cap_active      = il cap ESISTE (baseline filtrata pronta)
    //   clamping_active = il cap ha davvero TAGLIATO una richiesta (§0-bis)
    // "Occupare spazio in proporzione all'attività" significa il SECONDO:
    // un cap pronto ma che non taglia nulla non sta lavorando.
    read: (d) => {
      const mc = (d.controller || {}).minmove_cap;
      const ready = !!(mc && mc.enabled !== false && mc.cap_active === true);
      const clamping = !!(mc && mc.clamping_active === true);
      return {
        active: clamping,
        chip: clamping ? 'STA LIMITANDO' : (ready ? 'PRONTO' : 'NON ATTIVO'),
        working: clamping,
      };
    },
  },
];

const panelState = {};   // key -> {card, body, chipEl, pinEl, pinned, lastPulse, lastActiveTs}

function setupDynamicPanels() {
  for (const spec of DYNAMIC_PANELS) {
    const card = spec.find();
    if (!card) { continue; }

    // Header = la riga che contiene il titolo (a volte già dentro un wrapper).
    const head = card.querySelector('.diag-header') || card.querySelector('h2');
    if (!head) { continue; }

    // Corpo = tutto ciò che segue l'header, spostato in un contenitore
    // richiudibile. Nessun id viene toccato: le funzioni di update esistenti
    // continuano a trovare i propri elementi esattamente come prima.
    const body = document.createElement('div');
    body.className = 'panel-body';
    let node = head.nextSibling;
    while (node) {
      const next = node.nextSibling;
      body.appendChild(node);
      node = next;
    }
    card.appendChild(body);

    head.classList.add('panel-head');
    const chevron = document.createElement('span');
    chevron.className = 'panel-chevron';
    chevron.textContent = '▼';
    head.insertBefore(chevron, head.firstChild);

    const pin = document.createElement('span');
    pin.className = 'panel-pin';
    pin.textContent = '📌';
    pin.hidden = true;
    head.appendChild(pin);

    // Il chip di stato si aggiunge solo se l'header non ha già un badge suo
    // (Adaptive MinMove ce l'ha): niente informazione duplicata.
    let chip = null;
    if (!head.querySelector('[class*="badge"]')) {
      chip = document.createElement('span');
      chip.className = 'panel-chip';
      chip.textContent = '—';
      if (spec.chipTip) { chip.title = spec.chipTip; }   // §97
      head.appendChild(chip);
    }

    panelState[spec.key] = {
      card, body, chip, pin, pinned: false, lastPulse: null, lastActiveTs: 0,
    };
    card.classList.add('panel-collapsed');   // si parte compatti

    head.addEventListener('click', () => {
      const st = panelState[spec.key];
      const collapsed = card.classList.toggle('panel-collapsed');
      // Aperto a mano = scelta esplicita: l'automatismo non lo richiude più.
      st.pinned = !collapsed;
      st.pin.hidden = !st.pinned;
    });
  }
}

function updateDynamicPanels(data) {
  const now = Date.now();
  for (const spec of DYNAMIC_PANELS) {
    const st = panelState[spec.key];
    if (!st) { continue; }

    let info;
    try {
      info = spec.read(data) || {};
    } catch (e) {
      continue;   // un pannello non deve mai rompere il refresh degli altri
    }

    if (st.chip) {
      st.chip.textContent = info.chip || '—';
      st.chip.classList.toggle('working', !!info.working);
    }

    // Regola 1 — evento (contatore che cresce) o stato attivo: APRE sempre.
    const pulsed = info.pulse != null && st.lastPulse != null && info.pulse > st.lastPulse;
    if (info.pulse != null) { st.lastPulse = info.pulse; }

    if (info.active || pulsed) {
      st.lastActiveTs = now;
      if (st.card.classList.contains('panel-collapsed')) {
        st.card.classList.remove('panel-collapsed');
      }
      continue;
    }

    // Regola 2 — quiete: si richiude, ma mai contro una scelta dell'operatore.
    if (!st.pinned && !st.card.classList.contains('panel-collapsed')
        && st.lastActiveTs > 0 && (now - st.lastActiveTs) > PANEL_IDLE_MS) {
      st.card.classList.add('panel-collapsed');
    }
  }
}

// ===========================================================================
//  §77 — "Condizioni del Cielo": il racconto del recupero
//
//  §126/§128 — il cielo lo giudica la camera di guida (SNR della stella, ogni
//  pochi secondi, anche a sequenza ferma); la camera di ripresa e' una nota
//  informativa. Questa riga NON decide nulla: racconta cosa sta facendo il
//  monitor e perche'. Ordine di precedenza: il fatto piu' urgente e piu' fresco,
//  uno solo alla volta.
// ===========================================================================

function updateSkyStory(data) {
  const box = el('sky-story');
  if (!box) { return; }

  const rh = data.recovery_hint || {};
  const t = ((data.nina || {}).transparency) || {};
  const safety = data.safety || {};
  const state = t.state || null;
  const unsafe = safety.state === 'UNSAFE';

  // §77-bis — DUE righe brevi. Il racconto è dal punto di vista del recupero nel
  // suo insieme, in prima persona: chi legge vuole sapere cosa sta facendo il
  // sistema, non quale sottocomponente ha prodotto quale valore. I nomi interni
  // (hint, sonda, N1, latch) non compaiono mai; i numeri stanno nel tooltip.
  let cls = '', icon = '\u{1F319}';
  let seeing = 'In attesa dei primi dati…';
  let doing = '';
  let detail = '';

  if (rh.degrading) {
    cls = 'worsening'; icon = '\u2601\uFE0F';
    seeing = 'Il cielo sta peggiorando rapidamente.';
    doing = 'Se il calo dura, sospendo la sequenza.';
    detail = `Segnale della stella di guida in calo da ${Math.round(rh.degrade_s || 0)}s` +
             (rh.snr != null && rh.snr_ref != null
               ? ` (${rh.snr} contro ${rh.snr_ref} del cielo sereno recente).` : '.');
  } else {
    // §126 — il racconto segue la stella, la camera di ripresa e' una nota informativa.
    const numeri = rh.snr != null && rh.snr_ref != null
      ? `Stella di guida a ${rh.snr} contro ${rh.snr_ref} del sereno.` : '';
    const stella = statoStellaGuida(data.guide_health);
    if (unsafe && stella === 'persa') {
      cls = 'clouded'; icon = '\u2601\uFE0F';
      seeing = 'Stella di guida persa.';
      doing = 'PHD2 la cerca; se non torna, la sonda fa ripartire la guida.';
    } else if (unsafe && stella === 'ferma') {
      cls = 'probing'; icon = '\u{1F50D}';
      seeing = 'Guida ferma.';
      doing = 'Senza guida il cielo non si giudica: la sonda la fa ripartire.';
    } else if (unsafe && stella === 'muta') {
      cls = 'probing'; icon = '\u{1F50D}';
      seeing = 'Nessun frame dalla camera di guida.';
      doing = 'Controlla camera di guida, cavo e USB.';
    } else if (unsafe && rh.active) {
      cls = 'recovering'; icon = '\u{1F324}\uFE0F';
      seeing = 'Il cielo è tornato.';
      doing = "La guida l'ha confermato: la sequenza riparte a breve.";
    } else if (unsafe && rh.sereno_in_conferma) {
      cls = 'recovering'; icon = '\u{1F324}\uFE0F';
      seeing = 'Il cielo sta tornando.';
      doing = `La guida lo conferma per ${durataSereno(rh)}, poi la sequenza riparte da sola.`;
    } else if (unsafe) {
      cls = 'clouded'; icon = '\u2601\uFE0F';
      seeing = 'Cielo coperto (o camera di guida in difficoltà).';
      doing = 'La guida resta in osservazione: si riparte quando la stella torna.';
    } else if (rh.snr == null) {
      // Nessun dato dalla guida (sensore spento, guida mai partita): non e' «limpido».
      cls = ''; icon = '\u{1F319}';
      seeing = 'In attesa dei primi dati…';
      doing = '';
    } else if (rh.sky_state === 'DEGRADED' || rh.sotto_il_sereno) {
      cls = 'clouded'; icon = '\u{1F32B}\uFE0F';
      seeing = 'Cielo sotto il sereno.';
      doing = 'Non abbastanza per sospendere: continuo a osservare.';
    } else {
      cls = 'clear'; icon = '\u{1F30C}';
      seeing = 'Cielo limpido.';
      doing = (state === 'CLOUD' || state === 'HAZE')
        ? 'La camera di ripresa vede meno stelle: lo segnalo, ma decide la guida.'
        : 'La stella di guida è al livello del sereno.';
    }
    detail = numeri;
    if (unsafe && rh.sereno_in_conferma && !rh.active) {
      detail += ` Sereno accumulato ${Math.round(rh.accumulator_s || 0)} s su ` +
                `${Math.round(rh.sustained_target_s || 60)}.` +
                (rh.conferma_lunga ? ' Cinque minuti perché durante la sospensione è cambiata la stella di guida o la posa.' : '');
    }
  }

  box.className = `sky-story ${cls}`;
  el('sky-story-icon').textContent = icon;
  el('sky-story-text').textContent = seeing;
  el('sky-story-action').textContent = doing;
  box.title = detail || `${seeing} ${doing}`.trim();
}

function updateSafetyState(safety, guideHealth) {
  const state = (safety && safety.state) || 'UNKNOWN';
  const cause = (safety && safety.cause) || null;
  // Per l'UNSAFE è la CAUSA a fare lo stato visibile (azione operativa distinta).
  const key = state === 'UNSAFE' ? (SAFETY_UI[cause] ? cause : 'STAR_LOST') : state;
  const ui = SAFETY_UI[key] || SAFETY_UI.UNKNOWN;

  // Dettaglio: il fatto MISURATO dall'Agente dietro la decisione del monitor.
  // Mai affermazioni su ciò che l'Agente non può sapere (§73-bis).
  let detail = (safety && safety.detail) || '';
  if (!detail && state === 'UNSAFE' && guideHealth && guideHealth.enabled) {
    if (guideHealth.channel_ready === false) {
      detail = (guideHealth.channel_not_ready_reasons || [])[0] || 'canale guida non ancora affidabile';
    } else if (guideHealth.channel_ready === true) {
      detail = 'canale guida stabile';
    }
  }

  let tip = ui.tip;
  // §126-septies — il rientro da queste cause passa dal cielo della guida (il plugin
  // satura il suo accumulatore): il SAFE arriva col sereno confermato.
  if (state === 'UNSAFE' && !senzaGiudice(safety)) {
    const ritorno = "la guida deve anche confermare il sereno prima di riautorizzare: un minuto, " +
                    "cinque se nel frattempo è cambiata la stella o la posa di guida.";
    if (key === 'STAR_LOST') { tip += "\n\nRitrovata la stella, " + ritorno; }
    else if (key === 'AGENT_LOST') { tip += "\n\nQuando l'Agente torna raggiungibile, " + ritorno; }
    else if (key === 'GUIDE_UNOBSERVABLE') { tip += "\n\nQuando i frame tornano, " + ritorno; }
    else if (key === 'GUIDE_UNAVAILABLE') { tip += "\n\nRicollegata e ripartita la guida, " + ritorno; }
  }
  if (detail) { tip += "\n\n" + detail + "."; }
  // §128 — l'Agente in esecuzione non puo' giudicare il cielo: le nubi non contano.
  if (senzaGiudice(safety)) {
    tip += "\n\nATTENZIONE: l'Agente in esecuzione non può giudicare il cielo (versione precedente " +
           "alla 3.1, o sensore spento): le nubi non portano a UNSAFE.";
  }
  // §72 — dentro la finestra il riportato diverge dall'interno: dirlo esplicitamente.
  if (safety && safety.internal_safe === false && state === 'MERIDIAN_PROTECTION') {
    tip += "\n\nValutazione interna: ancora UNSAFE — al termine del flip la sequenza torna sospesa.";
  }
  if (safety && safety.age_s != null && safety.fresh === false) {
    tip += `\n\nUltimo aggiornamento ${Math.round(safety.age_s)} s fa.`;
  }
  l1('sess', ui.glyph, ui.tone, ui.title, ui.cause, tip);
}

// §126 — card "Cielo dalla guida": SNR, riferimento, sereno accumulato.
// Graceful: nascosta se il sensore è spento o non ha ancora dati.
function updateRecoveryHint(rh, safety) {
  const card = el('recovery-card');
  if (!card) { return; }
  const hasContext = rh && rh.enabled && (rh.snr != null || rh.active);
  if (!hasContext) {
    card.style.display = 'none';
    return;
  }
  card.style.display = '';
  const stateEl = el('recovery-state');
  if (senzaGiudice(safety)) {
    // §128 — l'Agente in esecuzione non fa da giudice: la scheda lo dice per prima cosa.
    setGlyph('recovery-icon', 'nubeIgn');
    stateEl.textContent = 'NUBI NON GIUDICATE';
    stateEl.style.color = '#f59e0b';
  } else if (rh.sereno_in_conferma && !rh.active) {
    // §126-septies — la stella e' sopra l'80%: la guida sta confermando il sereno.
    setGlyph('recovery-icon', 'nubeSu');
    stateEl.textContent = `SERENO IN CONFERMA · ${durataSereno(rh)}`;
    stateEl.style.color = '#60a5fa';
  } else if (rh.sky_state === 'DEGRADED' || rh.sotto_il_sereno) {
    // §126 — il giudice guida vede il cielo sotto il sereno.
    setGlyph('recovery-icon', 'nubeFerma');
    stateEl.textContent = 'SOTTO IL SERENO';
    stateEl.style.color = '#f59e0b';
  } else if (rh.active) {
    setGlyph('recovery-icon', 'nubeSu');
    stateEl.textContent = 'SERENO (GUIDA)';
    stateEl.style.color = '#34d399';
  } else {
    setGlyph('recovery-icon', 'lenteVuota');
    stateEl.textContent = 'IN OSSERVAZIONE';
    stateEl.style.color = '#9ca3af';
  }
  el('recovery-reason').textContent = rh.reason || '';
  el('recovery-snr').textContent =
    (rh.snr != null ? rh.snr.toFixed(1) : '—') + ' / ' +
    (rh.snr_ref != null ? rh.snr_ref.toFixed(1) : '—');
  el('recovery-acc').textContent =
    `${rh.accumulator_s != null ? rh.accumulator_s : '—'}s/${rh.sustained_target_s != null ? rh.sustained_target_s : '—'}s`;
}

// §51 — card "Adaptive MinMove": badge ACTIVE/IDLE (da clamping_active), cap, baseline
// filtrata, termine vincente (GUIDING/IMAGING), MinMove efficace RA/DEC. Graceful: cap
// assente/kill-switch off -> "non attivo" (badge grigio), nessun crash.
function updateMinMoveCap(mc) {
  const badge = el('mmcap-status-badge');
  if (!badge) { return; }
  const winner = el('mmcap-winner-badge');

  // Graceful: blocco assente o cap disabilitato/non pronto.
  if (!mc || mc.enabled === false || mc.cap_active !== true) {
    badge.textContent = 'NON ATTIVO';
    badge.style.background = 'rgba(138,156,192,0.15)';
    badge.style.color = '#8a9cc0';
    badge.title = mc && mc.enabled === false
      ? 'Cap MinMove adattivo disattivato (kill-switch)'
      : 'Cap MinMove adattivo non ancora pronto (baseline filtrata in formazione)';
    el('mmcap-cap').textContent = '—';
    el('mmcap-baseline').textContent = '—';
    el('mmcap-minmove').textContent = '—';
    el('mmcap-params').textContent = '—';
    if (winner) { winner.style.display = 'none'; }
    return;
  }

  // Badge ACTIVE/IDLE — guidato da clamping_active (NON da "MinMove == cap").
  if (mc.clamping_active === true) {
    badge.textContent = 'ACTIVE';
    badge.style.background = 'rgba(251,146,60,0.18)';
    badge.style.color = '#fb923c';
    badge.title = 'Il MinMove richiesto dal controllore è stato limitato dal cap adattivo';
  } else {
    badge.textContent = 'IDLE';
    badge.style.background = 'rgba(74,222,128,0.15)';
    badge.style.color = '#4ade80';
    badge.title = 'Il controllore sta operando senza limitazioni del cap adattivo';
  }

  const capArc = mc.cap_arcsec != null ? mc.cap_arcsec.toFixed(2) : '—';
  const capPx = mc.cap_px != null ? mc.cap_px.toFixed(2) : '—';
  el('mmcap-cap').textContent = `${capArc}″ (${capPx} px)`;
  el('mmcap-baseline').textContent = mc.baseline_filtered_arcsec != null
    ? mc.baseline_filtered_arcsec.toFixed(2) + '″' : '—';
  const ra = mc.minmove_ra_arcsec != null ? mc.minmove_ra_arcsec.toFixed(2) : '—';
  const dec = mc.minmove_dec_arcsec != null ? mc.minmove_dec_arcsec.toFixed(2) : '—';
  el('mmcap-minmove').textContent = `${ra}″ / ${dec}″`;
  el('mmcap-params').textContent = (mc.k != null ? `k=${mc.k}` : 'k=—')
    + (mc.imaging_ceiling_arcsec != null ? ` · imaging ≤ ${mc.imaging_ceiling_arcsec}″` : '');

  if (winner) {
    if (mc.winning === 'guiding' || mc.winning === 'imaging') {
      winner.style.display = '';
      const isGuiding = mc.winning === 'guiding';
      winner.textContent = isGuiding ? 'GUIDING' : 'IMAGING';
      winner.style.background = isGuiding ? 'rgba(91,156,246,0.18)' : 'rgba(167,139,250,0.18)';
      winner.style.color = isGuiding ? '#5b9cf6' : '#a78bfa';
      winner.title = isGuiding
        ? 'Il limite è attualmente determinato dalla baseline di guida'
        : 'Il limite è determinato dal requisito di imaging del setup';
    } else {
      winner.style.display = 'none';
    }
  }
}

// §63 — rende visibile la differenza tra "sta ancora raccogliendo dati", "valuta
// regolarmente ma non c'è motivo di intervenire" e "ha effettuato un intervento".
// Senza questa riga, durante la validazione un motore sano ma quieto sembra fermo.
function updateEngineCycle(eng) {
  const elx = el('engine-cycle');
  if (!elx) return;
  const n = eng.eval_count || 0;
  const fmt = ts => ts ? new Date(ts * 1000).toLocaleTimeString('it-IT') : '—';
  if (n === 0) {
    elx.textContent = 'In raccolta dati — nessuna valutazione ancora';
    elx.style.color = '#e0a800';
  } else if (!eng.actions_total) {
    elx.textContent = `ATTIVO — valuta e non interviene (${n} valutazioni · ultima ${fmt(eng.last_eval_ts)})`;
    elx.style.color = '#34d399';
  } else {
    elx.textContent = `ATTIVO — ${n} valutazioni · ultimo intervento ${fmt(eng.last_action_ts)}: ${eng.last_action || ''}`;
    elx.style.color = '#4a9eff';
  }
}

function updateDiagnosticEngine(de) {
  const enabled = de.enabled === true;

  // Badge modalità (read-only). §54: JITTER è deprecata (fuori dal toggle); se un config
  // legacy la riporta ancora, la mostriamo etichettata "(deprecato)" senza rompere nulla.
  const modeBadge = el('diag-mode-badge');
  const curMode = de.mode || 'guardian';
  modeBadge.textContent = enabled
    ? (curMode === 'jitter' ? 'JITTER (deprecato)' : curMode.toUpperCase())
    : 'OFF';
  modeBadge.className = 'diag-mode-badge ' + (enabled ? ('mode-' + curMode) : 'mode-off');

  // HERO — diagnosi
  const state = de.state || 'INSUFFICIENT_DATA';
  const labelEl = el('diag-label');
  labelEl.textContent = de.label || 'DATI INSUFFICIENTI';
  labelEl.style.color = DIAG_STATE_COLOR[state] || DIAG_STATE_COLOR.INSUFFICIENT_DATA;

  const confEl = el('diag-confidence');
  if (enabled && de.confidence != null) {
    // §46 — decomposizione confidence quando NINA ha modulato il SEEING:
    // "57% (PHD2 76 − NINA 19)". Numeri di confidence, mai conteggi assoluti di stelle.
    const m = de.metrics || {};
    let txt = de.confidence + '%';
    if (m.nina_penalty != null && m.nina_penalty > 0 && m.confidence_phd2 != null) {
      txt += ` (PHD2 ${m.confidence_phd2} − NINA ${m.nina_penalty})`;
    } else if (!de.confidence_calibrated) {
      txt += ' · provvisoria';
    } else if (m.transparency_state) {
      txt += ` · trasparenza ${m.transparency_state}`;
    }
    confEl.textContent = txt;
    confEl.style.display = '';
  } else {
    confEl.style.display = 'none';
  }

  el('diag-suggestion').textContent = de.suggestion
    || (enabled ? '' : 'Motore spento — la guida usa solo le regole di base.');

  // Evidenze (✓ a sostegno / ◦ neutro) — il "perché" senza numeri
  const evEl = el('diag-evidence');
  evEl.innerHTML = '';
  (de.evidence || []).forEach(line => {
    const li = document.createElement('li');
    li.textContent = line;
    li.className = line.trim().startsWith('✓') ? 'ev-yes' : 'ev-neutral';
    evEl.appendChild(li);
  });

  // Azione & esito ultima azione
  const actEl = el('diag-action');
  const lo = de.last_outcome;
  if (!enabled) {
    actEl.textContent = '—';
  } else if (lo) {
    actEl.textContent = (DIAG_KIND_LABEL[lo.action_kind] || lo.action_kind || '') +
      (lo.state ? ' · ' + lo.state : '');
  } else {
    actEl.textContent = 'nessuna azione';
  }

  const outEl = el('diag-outcome');
  if (lo && lo.delta) {
    const lc = (lo.lever_changes && lo.lever_changes.length)
      ? lo.lever_changes.map(c => `${(c.axis || '').toUpperCase()} ${c.param} ${c.old}→${c.new}`).join(', ')
      : (lo.action_kind === 'block' ? 'mossa delle regole di base bloccata' : '—');
    const d = lo.delta;
    outEl.innerHTML =
      `<span class="diag-out-leve">${lc}</span>` +
      `<span class="diag-out-delta">ΔRMS ${fmtDelta(d.rms_total)} · Δjitter ${fmtDelta(d.jitter)} · Δspike ${fmtDelta(d.spike_score)}</span>`;
    outEl.style.display = '';
  } else {
    outEl.style.display = 'none';
  }

  // Dettaglio tecnico (numeri grezzi dietro le evidenze)
  const m = de.metrics || {};
  el('diag-m-rms').textContent = m.rms != null ? m.rms.toFixed(3) + '″' : '—';
  el('diag-m-hfd').textContent = m.hfd != null
    ? `${m.hfd.toFixed(2)} (${(m.hfd_ref || 0).toFixed(2)})` : '—';
  el('diag-m-jitter').textContent = m.jitter != null
    ? `${m.jitter.toFixed(3)} (${(m.jitter_ref || 0).toFixed(3)})` : '—';
  el('diag-m-lag1').textContent = m.lag1_ra != null
    ? `${m.lag1_ra.toFixed(2)} / ${(m.lag1_dec ?? 0).toFixed(2)}` : '—';
  el('diag-m-trend').textContent = m.trend_max != null ? m.trend_max.toFixed(3) : '—';
  const gc = de.guardian_counts || {};
  el('diag-m-counts').textContent =
    `${gc.CONFIRM || 0} / ${gc.ATTENUATE || 0} / ${gc.BLOCK || 0} / ${gc.micro || 0}`;

  // Switcher: OFF sempre attivo (kill switch); GUARDIAN gated. §54: JITTER rimossa dal
  // toggle (deprecata/sperimentale, mai validata — scavalca §44/§50/§51/§53).
  const allow = de.allow_dashboard_mode_switch === true;
  ['off', 'guardian'].forEach(mode => {
    const btn = el('diag-btn-' + mode);
    if (!btn) return;
    const active = enabled ? (de.mode === mode) : (mode === 'off');
    btn.classList.toggle('active', active);
    btn.disabled = (mode !== 'off') && !allow;
  });
}

// Log azioni
function addActionLog(action) {
  const logBody = el('action-log');

  // Rimuovi placeholder
  const placeholder = logBody.querySelector('.log-placeholder');
  if (placeholder) placeholder.remove();

  const entry = document.createElement('div');
  entry.className = `log-entry ${action.dry_run ? 'dry' : 'live'}`;

  const time = new Date(action.timestamp * 1000).toLocaleTimeString('it-IT', { hour12: false });
  const isDown = action.new_value < action.old_value;
  const valClass = isDown ? 'down' : '';

  const oldVal = action.old_value !== undefined && action.old_value !== null ? Number(action.old_value).toFixed(1) : '—';
  const newVal = action.new_value !== undefined && action.new_value !== null ? Number(action.new_value).toFixed(1) : '—';

  entry.innerHTML = `
    <span class="log-time">${time}</span>
    <div class="log-content">
      <div>
        <span class="log-axis">${(action.axis || '').toUpperCase()}</span>
        <span class="log-param" style="margin-left:8px">${action.param || ''}</span>
        <span class="log-change" style="margin-left:8px">
          <span class="old-val">${oldVal}</span>
          <span class="arrow">→</span>
          <span class="new-val ${valClass}">${newVal}</span>
        </span>
      </div>
      <div class="log-reason">${action.reason || ''}</div>
    </div>
    <span class="log-badge ${action.dry_run ? 'dry' : 'live'}">${action.dry_run ? 'TEST' : 'LIVE'}</span>
  `;

  logBody.prepend(entry);

  // Mantieni al massimo 50 entry nel DOM
  const entries = logBody.querySelectorAll('.log-entry');
  if (entries.length > 50) {
    entries[entries.length - 1].remove();
  }
}

function updateConnStatus(state, label) {
  const dot = document.querySelector('.status-dot');
  dot.className = `status-dot ${state}`;
  el('conn-label').textContent = label;
}


// ===== CONTROLLI =====
el('btn-clear-chart').addEventListener('click', () => {
  guideChart.data.labels = [];
  guideChart.data.datasets.forEach(ds => ds.data = []);
  exposureMarkerMeta = [];
  ninaMarkerMeta = [];
  guideChart.update();
  frameCount = 0;
  el('frame-count').textContent = '0 frame';
});

el('btn-clear-log').addEventListener('click', () => {
  el('action-log').innerHTML = '<div class="log-placeholder">Log pulito.</div>';
});

// §73 — il toggle MODALITÀ TEST è stato sostituito dall'indicatore di stato del
// Safety Monitor (spazio dell'header, molto più utile sul campo). La modalità resta
// impostabile da config.toml ([control] dry_run) o da CLI (--dry-run), e resta
// visibile nel badge di modalità: si è rimosso l'interruttore, non la funzione.


// §31/§54 — switcher modalità motore. OFF = kill switch (nessuna conferma); attivare
// GUARDIAN richiede conferma (e allow_dashboard_mode_switch lato server). JITTER è
// deprecata e NON esposta qui (guard-rail anche lato backend).
['off', 'guardian'].forEach(mode => {
  const btn = el('diag-btn-' + mode);
  if (!btn) return;
  btn.addEventListener('click', async () => {
    if (btn.disabled) return;
    if (mode === 'guardian' &&
        !confirm('Attivare GUARDIAN? Le regole di base continuano a guidare; il motore adattivo conferma, attenua o blocca le loro mosse e fa piccole correzioni nei momenti liberi.')) return;
    try {
      const r = await fetch(`${API_BASE}/config/diagnostic_mode`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
      });
      const res = await r.json();
      if (res && res.error === 'not_allowed') {
        alert('Attivazione non permessa: allow_dashboard_mode_switch=false nel config.toml.');
      }
    } catch (e) {
      console.error('Errore set diagnostic_mode:', e);
    }
    fetchStatus();
  });
});


// ===== HELPERS =====
function el(id) { return document.getElementById(id); }


// ===== BRANDING (§26): byline + footer da /about (chiamato 1x al load) =====
async function loadBrandInfo() {
  try {
    const resp = await fetch('/about');
    if (!resp.ok) return;
    const a = await resp.json();

    const byline = el('brand-byline');
    if (byline) byline.textContent = `${a.project_name} v${a.version} — by ${a.author}`;

    const footer = el('brand-footer');
    if (footer) {
      // Costruzione sicura: textContent + nodo <a> per il link Telegram
      footer.textContent = '';
      footer.append(`${a.project_name} v${a.version} · by ${a.author} · ${a.copyright} · `);
      const tgLink = document.createElement('a');
      tgLink.href = a.contact_telegram;
      tgLink.textContent = 'Community Telegram';
      tgLink.target = '_blank';
      tgLink.rel = 'noopener noreferrer';
      tgLink.className = 'brand-contact';
      footer.appendChild(tgLink);
    }
  } catch (_e) {
    // silent: branding non critico, la dashboard funziona comunque
  }
}


// ===== §130 — GUIDA RAPIDA (IT/EN) =====
// Pannello sopra la dashboard (non una finestra nuova: dentro NINA potrebbe
// non aprirsi). La dashboard sotto continua ad aggiornarsi. La lingua scelta
// resta ricordata in questo browser; se lo spazio non c'e', vale quella di sistema.
const GUIDE_LANG_KEY = 'aa-guide-lang';

function guideLangIniziale() {
  try {
    const s = localStorage.getItem(GUIDE_LANG_KEY);
    if (s === 'it' || s === 'en') return s;
  } catch (_e) { /* spazio non disponibile: si usa la lingua di sistema */ }
  return String(navigator.language || 'it').toLowerCase().startsWith('it') ? 'it' : 'en';
}

function applicaGuideLang(lang) {
  document.documentElement.dataset.guideLang = lang;
  document.querySelectorAll('.guide-lang-btn').forEach((b) => {
    const on = b.dataset.lang === lang;
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

function setupGuide() {
  const btn = el('guide-btn');
  const ov = el('guide');
  if (!btn || !ov) return;
  const panel = ov.querySelector('.guide-panel');
  const body = ov.querySelector('.guide-body');
  const chiudi = el('guide-close');

  applicaGuideLang(guideLangIniziale());

  const apri = () => {
    ov.hidden = false;
    btn.setAttribute('aria-expanded', 'true');
    document.body.classList.add('guide-open');
    (chiudi || panel).focus();
  };
  const chiudiGuida = () => {
    ov.hidden = true;
    btn.setAttribute('aria-expanded', 'false');
    document.body.classList.remove('guide-open');
    btn.focus();
  };

  btn.addEventListener('click', apri);
  if (chiudi) chiudi.addEventListener('click', chiudiGuida);
  ov.addEventListener('click', (e) => { if (e.target === ov) chiudiGuida(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !ov.hidden) chiudiGuida();
  });

  ov.querySelectorAll('.guide-lang-btn').forEach((b) => b.addEventListener('click', () => {
    const lang = b.dataset.lang;
    applicaGuideLang(lang);
    try { localStorage.setItem(GUIDE_LANG_KEY, lang); } catch (_e) { /* solo comodita' */ }
    if (body) body.scrollTop = 0;
  }));

  // Indice e rimandi: il titolo porta al capitolo e lo apre; il titolo in
  // alto riporta all'indice della lingua visibile (come nella guida di AIS).
  ov.addEventListener('click', (e) => {
    const a = e.target.closest('[data-vai]');
    if (!a || !ov.contains(a)) return;
    e.preventDefault();
    const vai = a.dataset.vai;
    if (vai === 'indice') {
      if (body) body.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    const dest = document.getElementById(vai);
    if (!dest) return;
    if (dest.tagName === 'DETAILS') dest.open = true;
    dest.scrollIntoView({ behavior: 'smooth', block: 'start' });
    const s = dest.querySelector('summary');
    if (s) s.focus({ preventScroll: true });
  });
}


// ===== AVVIO =====
document.addEventListener('DOMContentLoaded', () => {
  setupGuide();           // §130 — prima di tutto: non dipende dall'Agente
  loadBrandInfo();
  setupDynamicPanels();   // §74
  connectWS();

  // Poll status ogni 5s come fallback se il WS non manda aggiornamenti
  setInterval(fetchStatus, 5000);
});
