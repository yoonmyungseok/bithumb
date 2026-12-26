// 대시보드 제어 액션 모달·설정 모달·프리셋·변경 이력·7일 백테스트 비교 모듈

import { state } from '/src/modules/state.js';
import {
  apiFetch,
  buildActionAuthHeaders,
  setStoredActionToken,
} from '/src/modules/api.js';
import {
  formatKrw,
  formatExchangeScopeLabel,
} from '/src/modules/formatters.js';

let settingsDeps = {
  fetchStatus: () => {},
  selectDashboardStatus: () => null,
  renderDailyPerformanceChart: () => {},
};

export function initSettingsHandlers(deps = {}) {
  settingsDeps = { ...settingsDeps, ...deps };
}

// Quick Action Modal & Execution
const actionConfigs = {
  panic: {
    icon: '🚨',
    title: '긴급 전량 매도 (Panic Sell)',
    subtitle: '선택한 거래소에 긴급 매도 명령을 전달합니다.',
    body: '<p class="text-rose-400 font-bold">⚠️ 긴급 매도 명령은 실제 주문을 발생시킬 수 있습니다.</p><p>명령 전달만으로 매도나 체결이 완료되었다고 판단할 수 없습니다. 거래소별 주문과 REST 대사를 확인하세요.</p>',
    requireKeyword: true,
    btnClass: 'bg-rose-600 hover:bg-rose-700',
  },
  pause: {
    icon: '⏸️',
    title: '트레이딩 일시정지',
    subtitle: '신규 매수 진입을 중단하고 관망 모드로 전환합니다.',
    body: '<p>신규 매수 중지 명령을 전달합니다.</p><p class="text-amber-300">기존 포지션 보호 경로는 유지하도록 설계되어 있습니다. 실제 보호 관측을 따로 확인하세요.</p>',
    requireKeyword: false,
    btnClass: 'bg-amber-600 hover:bg-amber-700',
  },
  resume: {
    icon: '▶️',
    title: '트레이딩 매매 재개',
    subtitle: '자동매매 및 신규 진입 분석을 다시 가동합니다.',
    body: '<p class="text-emerald-400">일시정지 상태를 해제하고 7대 알파 모멘텀 스크리닝 및 자동 주문을 재개합니다.</p>',
    requireKeyword: false,
    btnClass: 'bg-emerald-600 hover:bg-emerald-700',
  },
};

// 게이트웨이의 최상위 성공값은 개별 거래소 결과의 성공을 뜻하지 않는다.
export function formatActionResult(result, target, enabled, httpOk) {
  const targets = target === 'all' ? enabled.filter(ex => ex === 'bithumb' || ex === 'upbit') : [target];
  const results = result && typeof result.results === 'object' && result.results !== null ? result.results : null;
  const lines = targets.map(ex => {
    const item = results ? results[ex] : (targets.length === 1 ? result : null);
    const label = ex === 'bithumb' ? '빗썸' : (ex === 'upbit' ? '업비트' : '대상 확인 불가');
    const status = !httpOk || item?.success === false ? '오류 응답 · 실제 상태 확인 필요' :
      item?.success === true ? '명령 응답 수신 · 실제 상태 확인 필요' : '응답 확인 불가';
    return `${label}: ${status}`;
  });
  if (!lines.length) lines.push('대상 거래소 확인 불가');
  return `${lines.join('\n')}\n명령 응답은 매도 체결이나 보호 정상의 증거가 아닙니다. 거래소별 상태와 REST 대사를 확인하세요.`;
}

export function updateActionTarget() {
  const selected = Array.from(document.getElementsByName('modal_action_exchange')).find(r => r.checked);
  const label = selected?.value === 'all' ? '전체 활성 거래소' :
    (selected?.value === 'bithumb' ? '빗썸' : (selected?.value === 'upbit' ? '업비트' : '확인 불가'));
  const summary = document.getElementById('modal-action-target-summary');
  if (summary) summary.textContent = `선택한 대상: ${label}`;
}

export function triggerAction(actionName) {
  const config = actionConfigs[actionName];
  if (!config) return;

  state.pendingAction = actionName;
  const modal = document.getElementById('action-confirm-modal');
  if (!modal) {
    // 모달 미존재 시 브라우저 confirm fallback
    const confirmMsg = `${config.title}을(를) 실행하시겠습니까?`;
    if (!confirm(confirmMsg)) return;
    state.pendingAction = actionName;
    confirmAndExecuteAction();
    return;
  }

  document.getElementById('modal-action-icon').innerText = config.icon;
  document.getElementById('modal-action-title').innerText = config.title;
  document.getElementById('modal-action-subtitle').innerText = config.subtitle;
  document.getElementById('modal-action-body').innerHTML = config.body;

  const btn = document.getElementById('modal-action-btn');
  if (btn) {
    btn.className = `px-4 py-2 rounded-xl text-xs font-bold text-white transition ${config.btnClass}`;
    btn.innerText = actionName === 'panic' ? '전량 매도 실행' : '확인 및 실행';
  }

  // 기본 대상 거래소: 단일 모드면 활성 거래소, 듀얼 모드면 현재 활성 탭
  const defaultTarget = state.enabledExchanges.length === 1
    ? state.defaultExchange
    : (state.activeExchange === 'combined' ? 'all' : (state.activeExchange || 'all'));
  const radios = document.getElementsByName('modal_action_exchange');
  radios.forEach(r => {
    r.checked = (r.value === defaultTarget);
  });
  updateActionTarget();

  const inputWrap = document.getElementById('modal-confirm-input-wrap');
  const inputEl = document.getElementById('modal_confirm_input');
  if (inputEl) inputEl.value = '';
  if (config.requireKeyword) {
    if (inputWrap) inputWrap.classList.remove('hidden');
  } else {
    if (inputWrap) inputWrap.classList.add('hidden');
  }

  modal.classList.remove('hidden');
}

export function closeActionModal() {
  const modal = document.getElementById('action-confirm-modal');
  if (modal) modal.classList.add('hidden');
  state.pendingAction = null;
}

export async function confirmAndExecuteAction() {
  const actionName = state.pendingAction;
  if (!actionName) return;
  const config = actionConfigs[actionName];

  // 키워드 확인 (전량 매도 시)
  if (config && config.requireKeyword) {
    const inputEl = document.getElementById('modal_confirm_input');
    const val = (inputEl ? inputEl.value : '').trim();
    if (val !== '전량매도') {
      alert('안전 확인을 위해 "전량매도"를 정확히 입력해야 합니다.');
      if (inputEl) inputEl.focus();
      return;
    }
  }

  // 대상 거래소 가져오기
  let targetEx = state.activeExchange || 'all';
  const radios = document.getElementsByName('modal_action_exchange');
  radios.forEach(r => {
    if (r.checked) targetEx = r.value;
  });

  closeActionModal();

  try {
    const headers = buildActionAuthHeaders();
    const res = await apiFetch(`/api/action/${actionName}?exchange=${targetEx}`, {
      method: 'POST',
      headers,
    });
    if (res.status === 401) {
      const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요. 토큰은 이 브라우저 세션에만 저장됩니다.');
      if (!suppliedToken) throw new Error('원격 제어 인증이 필요합니다.');
      setStoredActionToken(suppliedToken);
      alert('인증 토큰이 저장되었습니다. 안전 확인을 위해 명령을 다시 실행하세요.');
      return;
    }
    const result = await res.json();
    alert(formatActionResult(result, targetEx, state.enabledExchanges, res.ok));
    settingsDeps.fetchStatus();
  } catch (err) {
    alert('명령 응답을 확인하지 못했습니다. 실제 실행 여부를 단정하지 말고 거래소별 상태와 REST 대사를 확인하세요.');
    settingsDeps.fetchStatus();
  }
}

// Config Modal State & Handlers
let cachedConfig = null;

export async function openConfigModal() {
  const modal = document.getElementById('config-modal');
  if (!modal) return;
  modal.classList.remove('hidden');
  switchConfigTab('risk');
  const banner = document.getElementById('cfg-status-banner');
  if (banner) {
    banner.classList.add('hidden');
    banner.innerText = '';
  }

  try {
    const ex = state.activeExchange === 'combined'
      ? 'upbit'
      : state.activeExchange;
    const [res, presetRes] = await Promise.all([
      apiFetch('/api/config'),
      apiFetch(`/api/config/presets?exchange=${encodeURIComponent(ex)}`),
    ]);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (data && data.settings) {
      cachedConfig = data.settings;
      populateConfigForm(data.settings);
    }
    if (presetRes.ok) {
      const pData = await presetRes.json();
      renderPresetSelect(pData.presets || []);
    }
  } catch (err) {
    showConfigBanner(`설정 로드 실패: ${err.message}`, 'error');
  }
}

function renderPresetSelect(presets) {
  state.configPresets = Array.isArray(presets) ? presets : [];
  const sel = document.getElementById('cfg_preset_select');
  if (!sel) return;
  sel.replaceChildren();
  const defOpt = document.createElement('option');
  defOpt.value = '';
  defOpt.textContent = '프리셋 선택...';
  sel.appendChild(defOpt);
  state.configPresets.forEach(p => {
    const opt = document.createElement('option');
    opt.value = String(p.id || '');
    opt.textContent = p.builtin ? `${p.name} (기본)` : `${p.name} (사용자)`;
    sel.appendChild(opt);
  });
}

export function applySelectedPresetToForm() {
  const sel = document.getElementById('cfg_preset_select');
  if (!sel || !sel.value || !cachedConfig) return;
  const preset = state.configPresets.find(p => p.id === sel.value);
  if (!preset || !preset.settings) return;

  const merged = {};
  for (const [k, meta] of Object.entries(cachedConfig)) {
    merged[k] = Object.assign({}, meta);
    if (Object.prototype.hasOwnProperty.call(preset.settings, k)) {
      const raw = preset.settings[k];
      merged[k].value = raw;
      merged[k].display_value = meta.type === 'percent' ? Math.round(Number(raw) * 10000) / 100 : raw;
    }
  }
  populateConfigForm(merged);
  showConfigBanner(`🎛️ '${preset.name}' 프리셋 값을 폼에 불러왔습니다. [7일 백테스트 비교] 또는 [저장 및 즉시 적용]을 눌러주세요.`, 'info');
}

export async function saveCurrentAsPreset() {
  const payload = collectConfigFormPayload();
  if (!payload) return;
  const name = window.prompt('저장할 프리셋 이름을 입력하세요 (예: 업비트 단타 최적화)');
  if (!name || !name.trim()) return;

  try {
    const headers = buildActionAuthHeaders({ 'Content-Type': 'application/json' });
    const ex = state.activeExchange === 'combined'
      ? 'upbit'
      : state.activeExchange;

    const res = await apiFetch('/api/config/presets', {
      method: 'POST',
      headers,
      body: JSON.stringify({ action: 'save', exchange: ex, name: name.trim(), settings: payload }),
    });
    if (res.status === 401) {
      const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요.');
      if (!suppliedToken) return;
      setStoredActionToken(suppliedToken);
      return;
    }
    const data = await res.json();
    if (!res.ok || !data.success) throw new Error(data.message || `HTTP ${res.status}`);
    const listRes = await apiFetch(`/api/config/presets?exchange=${encodeURIComponent(ex)}`);
    if (listRes.ok) {
      const listData = await listRes.json();
      renderPresetSelect(listData.presets || []);
    }
    showConfigBanner(`✅ ${data.message}`, 'success');
  } catch (err) {
    showConfigBanner(`프리셋 저장 실패: ${err.message}`, 'error');
  }
}

export async function fetchConfigHistory() {
  try {
    const ex = state.activeExchange === 'combined'
      ? 'upbit'
      : state.activeExchange;
    const res = await apiFetch(`/api/config/history?exchange=${encodeURIComponent(ex)}&limit=30`);
    if (!res.ok) return;
    const data = await res.json();
    state.configHistory = Array.isArray(data.history) ? data.history : [];
    renderConfigHistoryPanel();
    if (state.lastData) {
      const d = settingsDeps.selectDashboardStatus(state.lastData, state.activeExchange);
      if (d && d.daily_stats_history) {
        settingsDeps.renderDailyPerformanceChart(d.daily_stats_history);
      }
    }
  } catch (_) {
    // 이력 조회 실패는 대시보드 본 흐름에 영향을 주지 않는다.
  }
}

export function renderConfigHistoryPanel() {
  const listEl = document.getElementById('cfg_history_list');
  const countEl = document.getElementById('cfg_history_count');
  if (!listEl) return;
  listEl.replaceChildren();

  const history = Array.isArray(state.configHistory) ? state.configHistory : [];
  if (countEl) countEl.textContent = `${history.length}건`;

  if (history.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'p-4 text-center text-slate-500 rounded-xl border border-slate-800 bg-slate-950/50';
    empty.textContent = '기록된 설정 변경 이력이 없습니다.';
    listEl.appendChild(empty);
    return;
  }

  history.forEach((ev) => {
    const card = document.createElement('div');
    card.className = 'rounded-xl border border-slate-800 bg-slate-950/60 p-3 space-y-1.5';

    const head = document.createElement('div');
    head.className = 'flex items-center justify-between gap-2';
    const title = document.createElement('span');
    title.className = 'font-semibold text-amber-300';
    const exLabel = formatExchangeScopeLabel(ev.exchange || '') || '공통';
    title.textContent = `${exLabel}${ev.label ? ` · ${ev.label}` : ''}`;
    const ts = document.createElement('span');
    ts.className = 'text-[11px] font-mono text-slate-400';
    ts.textContent = String(ev.ts_kst || ev.timestamp_kst || ev.date_kst || '-');
    head.append(title, ts);
    card.appendChild(head);

    const changes = Array.isArray(ev.changes) ? ev.changes : [];
    changes.forEach((c) => {
      const row = document.createElement('div');
      row.className = 'text-[11px] text-slate-300 flex flex-wrap items-center gap-1';
      const nameEl = document.createElement('span');
      nameEl.className = 'text-slate-400';
      nameEl.textContent = `${c.label || c.key}:`;
      const diffEl = document.createElement('span');
      diffEl.className = 'font-mono text-slate-200';
      const beforeVal = c.before !== undefined ? c.before : c.old;
      const afterVal = c.after !== undefined ? c.after : c.new;
      diffEl.textContent = `${beforeVal ?? '-'} → ${afterVal ?? '-'}`;
      row.append(nameEl, diffEl);
      card.appendChild(row);
    });

    listEl.appendChild(card);
  });
}

export function closeConfigModal() {
  const modal = document.getElementById('config-modal');
  if (modal) modal.classList.add('hidden');
}

export function switchConfigTab(tabName) {
  const tabs = ['risk', 'screening', 'portfolio', 'ai', 'history'];
  tabs.forEach(t => {
    const btn = document.getElementById(`cfg-tab-${t}`);
    const panel = document.getElementById(`cfg-panel-${t}`);
    if (t === tabName) {
      if (btn) {
        btn.className = 'cfg-tab-btn active px-3.5 py-2 rounded-t-lg text-xs font-bold transition border-b-2 border-indigo-500 text-indigo-400 bg-slate-800/60 shrink-0';
      }
      if (panel) panel.classList.remove('hidden');
    } else {
      if (btn) {
        btn.className = 'cfg-tab-btn px-3.5 py-2 rounded-t-lg text-xs font-bold transition border-b-2 border-transparent text-slate-400 hover:text-slate-200 shrink-0';
      }
      if (panel) panel.classList.add('hidden');
    }
  });
  if (tabName === 'history') {
    renderConfigHistoryPanel();
  }
}

function updateMinTradeValueDisplay() {
  const input = document.getElementById('cfg_MIN_TRADE_VALUE');
  const display = document.getElementById('cfg_MIN_TRADE_VALUE_display');
  if (!input || !display) return;
  const val = parseFloat(input.value) || 0;
  if (val >= 100000000) {
    display.innerText = `💡 현재 설정: ${(val / 100000000).toFixed(1).replace(/\.0$/, '')}억 원 (${val.toLocaleString()}원)`;
  } else {
    display.innerText = `💡 현재 설정: ${val.toLocaleString()}원`;
  }
}

function populateConfigForm(settings) {
  for (const [key, item] of Object.entries(settings)) {
    const el = document.getElementById(`cfg_${key}`);
    if (!el) continue;
    if (item.type === 'bool') {
      el.checked = Boolean(item.value);
    } else if (item.type === 'percent') {
      el.value = item.display_value !== undefined ? item.display_value : (item.value * 100);
    } else {
      el.value = item.value;
    }
  }

  updateMinTradeValueDisplay();

  const tradeValInput = document.getElementById('cfg_MIN_TRADE_VALUE');
  if (tradeValInput && !tradeValInput._hasListener) {
    tradeValInput.addEventListener('input', updateMinTradeValueDisplay);
    tradeValInput._hasListener = true;
  }
}

export function resetConfigDefaults() {
  if (!cachedConfig) return;
  for (const [key, item] of Object.entries(cachedConfig)) {
    const el = document.getElementById(`cfg_${key}`);
    if (!el) continue;
    if (item.type === 'bool') {
      el.checked = Boolean(item.default);
    } else if (item.type === 'percent') {
      const defNum = Number(item.default);
      el.value = Number.isFinite(defNum) ? Number((defNum * 100).toFixed(2)) : item.default;
    } else {
      el.value = item.default;
    }
  }
  updateMinTradeValueDisplay();
  showConfigBanner('기본값으로 복원되었습니다. 적용하려면 [저장 및 즉시 적용]을 누르세요.', 'info');
}

function showConfigBanner(msg, type = 'info') {
  const banner = document.getElementById('cfg-status-banner');
  if (!banner) return;
  banner.classList.remove('hidden');
  banner.innerText = msg;
  if (type === 'error') {
    banner.className = 'p-3 rounded-xl text-xs font-medium border bg-rose-500/20 text-rose-300 border-rose-500/40';
  } else if (type === 'success') {
    banner.className = 'p-3 rounded-xl text-xs font-medium border bg-emerald-500/20 text-emerald-300 border-emerald-500/40';
  } else {
    banner.className = 'p-3 rounded-xl text-xs font-medium border bg-blue-500/20 text-blue-300 border-blue-500/40';
  }
}

function collectConfigFormPayload() {
  if (!cachedConfig) return null;
  const payload = {};
  for (const [key, item] of Object.entries(cachedConfig)) {
    const el = document.getElementById(`cfg_${key}`);
    if (!el) continue;
    if (item.type === 'bool') {
      payload[key] = el.checked;
    } else if (item.type === 'int') {
      payload[key] = parseInt(el.value, 10);
    } else if (item.type === 'krw') {
      payload[key] = parseFloat(el.value);
    } else if (item.type === 'percent') {
      payload[key] = parseFloat(el.value) / 100.0;
    } else {
      payload[key] = el.value;
    }
  }
  return payload;
}

function renderBacktestComparisonBox(data) {
  const box = document.getElementById('cfg_backtest_result');
  if (!box) return;
  box.classList.remove('hidden');
  box.replaceChildren();

  const status = String((data && data.status) || '');
  if (status === 'running') {
    const msg = document.createElement('div');
    msg.className = 'text-cyan-300 font-medium';
    msg.textContent = `⏳ ${String(data.message || '시뮬레이션 진행 중...')} (${Number(data.progress || 0)}%)`;
    box.appendChild(msg);
    return;
  }
  if (status === 'error' || !data || data.success === false) {
    const err = document.createElement('div');
    err.className = 'text-rose-400 font-medium';
    err.textContent = `❌ ${String((data && data.message) || '시뮬레이션 실패')}`;
    box.appendChild(err);
    return;
  }

  const base = data.baseline || {};
  const cand = data.candidate || {};
  const delta = data.delta || {};

  const head = document.createElement('div');
  head.className = 'flex items-center justify-between text-slate-300 font-semibold';
  head.textContent = `🧪 최근 ${Number(data.days || 7)}일 포트폴리오 비교 (${(data.markets || []).join(', ')})`;

  const grid = document.createElement('div');
  grid.className = 'grid grid-cols-1 sm:grid-cols-3 gap-2';

  const makeCard = (titleText, stats, isDelta) => {
    const card = document.createElement('div');
    card.className = 'rounded-lg bg-slate-900/70 border border-slate-800 p-2.5 space-y-1';
    const t = document.createElement('div');
    t.className = 'font-bold text-slate-200';
    t.textContent = titleText;
    const l1 = document.createElement('div');
    l1.className = 'text-slate-400';
    const l2 = document.createElement('div');
    l2.className = 'font-semibold';
    if (isDelta) {
      const dRet = Number(stats.return_pct || 0);
      const dPnl = Number(stats.total_pnl_krw || 0);
      l1.textContent = `거래 ${Number(stats.total_trades || 0) >= 0 ? '+' : ''}${Number(stats.total_trades || 0)}건 · 승률 ${Number(stats.win_rate_pct || 0) >= 0 ? '+' : ''}${Number(stats.win_rate_pct || 0).toFixed(1)}%p`;
      l2.className = `font-semibold ${dPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
      l2.textContent = `수익률 ${dRet >= 0 ? '+' : ''}${dRet.toFixed(2)}%p (${dPnl >= 0 ? '+' : ''}${formatKrw(dPnl)})`;
    } else {
      const pnl = Number(stats.total_pnl_krw || 0);
      l1.textContent = `거래 ${Number(stats.total_trades || 0)}건 · 승률 ${Number(stats.win_rate_pct || 0).toFixed(1)}% · MDD ${Number(stats.max_drawdown_pct || 0).toFixed(2)}%`;
      l2.className = `font-semibold ${pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
      l2.textContent = `${Number(stats.return_pct || 0) >= 0 ? '+' : ''}${Number(stats.return_pct || 0).toFixed(2)}% (${pnl >= 0 ? '+' : ''}${formatKrw(pnl)})`;
    }
    card.append(t, l1, l2);
    return card;
  };

  grid.append(
    makeCard('현재 설정', base, false),
    makeCard('변경안', cand, false),
    makeCard('차이 (변경안 - 현재)', delta, true),
  );
  const assumptions = document.createElement('p');
  assumptions.className = 'text-slate-400';
  const modeLabel = data.entry_type === 'SWING' ? '스윙' : '확정봉';
  // 요청 기간과 실제 평가 범위가 다를 수 있으므로 사용한 봉 수를 표시한다.
  assumptions.textContent = `${modeLabel} · 평가 ${Number(data.candles_tested || 0)}봉 · 편도 수수료 ${(Number(data.fee_rate || 0) * 100).toFixed(2)}% · 편도 슬리피지 ${(Number(data.slippage_rate || 0) * 100).toFixed(2)}% · 과거 AI 판단·실시간 호가 미재현`;
  box.append(head, assumptions);
  if (data.period_start && data.period_end) {
    const period = document.createElement('p');
    period.className = 'text-slate-400';
    period.textContent = `UTC ${data.period_start} ~ ${data.period_end} (5분봉 시작 시각)`;
    box.append(period);
  }
  box.append(grid);
}

export async function runConfigBacktest() {
  const btn = document.getElementById('cfg-backtest-btn');
  const candidateParams = collectConfigFormPayload();
  if (!candidateParams) return;

  const currentParams = {};
  for (const [key, item] of Object.entries(cachedConfig)) {
    currentParams[key] = item.value;
  }

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span>⏳</span><span>시뮬레이션 중...</span>';
  }
  renderBacktestComparisonBox({ status: 'running', progress: 10, message: '백테스트 요청 전송 중...' });

  try {
    const headers = buildActionAuthHeaders({ 'Content-Type': 'application/json' });
    const ex = state.activeExchange === 'combined'
      ? 'upbit'
      : state.activeExchange;

    const res = await apiFetch('/api/backtest/run', {
      method: 'POST',
      headers,
      body: JSON.stringify({
        exchange: ex,
        days: 7,
        current_params: currentParams,
        candidate_params: candidateParams,
        entry_type: document.getElementById('cfg-backtest-strategy')?.value || 'CONFIRMED',
      }),
    });

    if (res.status === 401) {
      const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요. 토큰은 이 브라우저 세션에만 저장됩니다.');
      if (!suppliedToken) throw new Error('백테스트 실행 인증이 필요합니다.');
      setStoredActionToken(suppliedToken);
      throw new Error('인증 토큰이 저장되었습니다. 다시 클릭해 실행하세요.');
    }

    const startRes = await res.json();
    if (!res.ok || !startRes.success) {
      throw new Error(startRes.message || `HTTP ${res.status}`);
    }

    const jobId = startRes.job_id;
    for (let attempt = 0; attempt < 90; attempt++) {
      await new Promise(r => setTimeout(r, 1000));
      const pollRes = await apiFetch(`/api/backtest/status?job_id=${encodeURIComponent(jobId)}`);
      const pollData = await pollRes.json();
      renderBacktestComparisonBox(pollData);
      if (pollData.status === 'done' || pollData.status === 'error') {
        break;
      }
    }
  } catch (err) {
    renderBacktestComparisonBox({ success: false, status: 'error', message: err.message });
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = '<span>🧪</span><span>7일 백테스트 비교</span>';
    }
  }
}

export async function saveAndApplyConfig() {
  const saveBtn = document.getElementById('cfg-save-btn');
  const payload = collectConfigFormPayload();
  if (!payload) return;

  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.innerHTML = '<span>⏳</span><span>저장 중...</span>';
  }

  try {
    const headers = buildActionAuthHeaders({ 'Content-Type': 'application/json' });
    const res = await apiFetch('/api/config', {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
    });

    if (res.status === 401) {
      const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요. 토큰은 이 브라우저 세션에만 저장됩니다.');
      if (!suppliedToken) throw new Error('원격 제어 인증이 필요합니다.');
      setStoredActionToken(suppliedToken);
      showConfigBanner('인증 토큰이 저장되었습니다. [저장 및 즉시 적용]을 다시 눌러주세요.', 'info');
      return;
    }

    const result = await res.json();
    if (!res.ok || !result.success) {
      const errMsg = (result.errors && result.errors.length) ? result.errors.join(', ') : (result.message || '저장 실패');
      throw new Error(errMsg);
    }

    showConfigBanner('✅ 공통 설정이 .env에 저장되고 실행 중인 봇에 무중단(Hot-Reload) 반영되었습니다!', 'success');
    fetchConfigHistory();
    setTimeout(() => {
      closeConfigModal();
      settingsDeps.fetchStatus();
    }, 1200);
  } catch (err) {
    showConfigBanner(`❌ 저장 실패: ${err.message}`, 'error');
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.innerHTML = '<span>💾</span><span>저장 및 즉시 적용</span>';
    }
  }
}
