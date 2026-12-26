// 대시보드 전략 분석(#view-analytics), AI 진단 카드, 7일 비교 백테스트 연동 모듈

import { escapeHtml } from '/src/utils/sanitize.js';
import { state, exchangeNames } from '/src/modules/state.js';
import {
  getApiBaseUrl,
  apiFetch,
  buildActionAuthHeaders,
  setStoredActionToken,
} from '/src/modules/api.js';
import { formatKrw, formatStatusTime } from '/src/modules/formatters.js';

export async function fetchStrategyAnalytics(days, forceRefresh = false) {
  if (state.isAnalyticsLoading) return;
  const dVal = Number.isFinite(Number(days)) ? Number(days) : 14;
  const ex = state.activeExchange === 'combined'
    ? 'upbit'
    : state.activeExchange;
  const requestedScope = state.activeExchange;
  const cacheKey = `${ex}:${dVal}`;
  const statusEl = document.getElementById('analytics-status');

  // 동일 거래소·기간의 최근 조회 결과(30초 이내)가 있으면 재요청 없이 즉시 표시 (새로고침 클릭 시 우회)
  const cached = state.analyticsCache[cacheKey];
  if (!forceRefresh && cached && (Date.now() - cached.fetchedAt) < 30000) {
    renderStrategyAnalytics(cached.funnelData || {}, cached.kpiData || {});
    document.querySelectorAll('#view-analytics > .analytics-funnel').forEach(section => section.classList.toggle('hidden', !cached.funnelData));
    document.querySelectorAll('#view-analytics > .analytics-kpi').forEach(section => section.classList.toggle('hidden', !cached.kpiData));
    state.analyticsRenderedKey = cacheKey;
    if (statusEl) {
      statusEl.textContent = `${exchangeNames[ex]} · ${dVal === 0 ? '전체 기간' : `최근 ${dVal}일`} · 퍼널 ${cached.funnelData ? `생성 ${formatStatusTime(cached.funnelData.generated_at)}` : '조회 실패 또는 출처 확인 불가'} · KPI ${cached.kpiData ? `생성 ${formatStatusTime(cached.kpiData.generated_at)}` : '조회 실패 또는 출처 확인 불가'} · 기록 기반 추정`;
    }
    return;
  }

  state.isAnalyticsLoading = true;
  // 거래소나 기간이 바뀐 경우에만 이전 결과를 즉시 숨겨 출처 혼선을 방지한다.
  if (state.analyticsRenderedKey !== cacheKey) {
    const resultSections = document.querySelectorAll('#view-analytics > .analytics-result');
    resultSections.forEach(section => section.classList.add('hidden'));
    renderStrategyAnalytics({}, {});
  }
  if (statusEl) statusEl.textContent = `${exchangeNames[ex]} · 전략 진단 조회 중`;

  try {
    const baseUrl = getApiBaseUrl();
    // 한 집계의 실패가 다른 집계의 정상 결과를 가리지 않도록 각각 검증한다.
    const loadAnalytics = async endpoint => {
      const response = await fetch(`${baseUrl}/api/analytics/${endpoint}?exchange=${encodeURIComponent(ex)}&days=${dVal}`);
      if (!response.ok) throw new Error('전략 진단 응답 오류');
      const data = await response.json();
      if (data.exchange !== ex || data.success !== true) throw new Error('전략 진단 출처 확인 실패');
      return data;
    };
    const [funnel, kpi] = await Promise.allSettled([loadAnalytics('funnel'), loadAnalytics('kpi')]);
    if (state.activeExchange !== requestedScope) throw new Error('조회 중 거래소 변경');
    const funnelData = funnel.status === 'fulfilled' ? funnel.value : null;
    const kpiData = kpi.status === 'fulfilled' ? kpi.value : null;
    if (funnelData || kpiData) {
      state.analyticsCache[cacheKey] = { funnelData, kpiData, fetchedAt: Date.now() };
      state.analyticsRenderedKey = cacheKey;
    }
    renderStrategyAnalytics(funnelData || {}, kpiData || {});
    document.querySelectorAll('#view-analytics > .analytics-funnel').forEach(section => section.classList.toggle('hidden', !funnelData));
    document.querySelectorAll('#view-analytics > .analytics-kpi').forEach(section => section.classList.toggle('hidden', !kpiData));
    if (statusEl) statusEl.textContent = `${exchangeNames[ex]} · ${dVal === 0 ? '전체 기간' : `최근 ${dVal}일`} · 퍼널 ${funnelData ? `생성 ${formatStatusTime(funnelData.generated_at)}` : '조회 실패 또는 출처 확인 불가'} · KPI ${kpiData ? `생성 ${formatStatusTime(kpiData.generated_at)}` : '조회 실패 또는 출처 확인 불가'} · 기록 기반 추정`;
  } catch (err) {
    state.analyticsRenderedKey = '';
    renderStrategyAnalytics({}, {});
    if (statusEl) statusEl.textContent = `${exchangeNames[ex]} · 전략 진단 조회 실패 또는 출처 확인 불가`;
    console.warn('전략 분석 데이터 조회 실패:', err);
  } finally {
    state.isAnalyticsLoading = false;
  }
}

export function renderAnalyticsAdvisor(data) {
  const badgeEl = document.getElementById('analytics_advisor_badge');
  const timeEl = document.getElementById('analytics_advisor_time');
  const bodyEl = document.getElementById('analytics_advisor_body');
  if (!bodyEl) return;

  const status = String(data?.status || '');
  const source = String(data?.source || '');
  if (badgeEl) {
    if (status === 'ok' && source === 'local_llm') {
      badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-cyan-500/15 text-cyan-300 border border-cyan-500/30';
      badgeEl.textContent = `Ollama ${data?.model || 'local'}${data?.cached ? ' · 캐시' : ''}`;
    } else if (status === 'insufficient_data') {
      badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/30';
      badgeEl.textContent = '표본 부족';
    } else if (status === 'fallback') {
      badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-slate-700/70 text-slate-200 border border-slate-600';
      badgeEl.textContent = '수치 기반 폴백';
    } else {
      badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-rose-500/15 text-rose-300 border border-rose-500/30';
      badgeEl.textContent = '오류';
    }
  }
  if (timeEl) {
    timeEl.textContent = data?.generated_at ? `생성 ${formatStatusTime(data.generated_at)}` : '';
  }

  const areaLabels = { entry: '진입', exit: '청산', regime: '레짐', time: '시간대' };
  const bottlenecks = Array.isArray(data?.bottlenecks) ? data.bottlenecks : [];
  const proposals = Array.isArray(data?.proposed_changes) ? data.proposed_changes : [];
  const hints = Array.isArray(data?.observation_only_hints) ? data.observation_only_hints : [];

  const bottleneckHtml = bottlenecks.length > 0
    ? `<div class="grid grid-cols-1 md:grid-cols-3 gap-2">${bottlenecks.map(b => `
        <div class="rounded-lg border border-slate-800 bg-slate-900/60 p-2.5">
          <div class="flex items-center gap-1.5 mb-1">
            <span class="px-1.5 py-0.5 rounded bg-slate-800 text-[10px] font-semibold text-cyan-300">${escapeHtml(areaLabels[b.area] || b.area || '진입')}</span>
            <span class="font-semibold text-slate-200 truncate">${escapeHtml(b.title || '')}</span>
          </div>
          <div class="text-[11px] text-slate-400 break-words">${escapeHtml(b.evidence || '')}</div>
        </div>`).join('')}</div>`
    : '';

  const proposalsHtml = proposals.length > 0
    ? `
      <div class="overflow-x-auto rounded-lg border border-slate-800">
        <table class="w-full text-left text-xs text-slate-300">
          <thead class="bg-slate-800/80 text-slate-400">
            <tr>
              <th class="p-2 w-8 text-center">선택</th>
              <th class="p-2 whitespace-nowrap">파라미터</th>
              <th class="p-2 whitespace-nowrap text-right">현재 값</th>
              <th class="p-2 whitespace-nowrap text-right">제안 값</th>
              <th class="p-2 whitespace-nowrap text-right">증감</th>
              <th class="p-2">제안 근거</th>
              <th class="p-2 whitespace-nowrap text-center">신뢰도</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-800 bg-slate-900/30">
            ${proposals.map(p => {
              const cur = Number(p.current_value || 0);
              const prop = Number(p.proposed_value || 0);
              const diff = prop - cur;
              const diffCls = diff >= 0 ? 'text-emerald-400' : 'text-rose-400';
              const confCls = p.confidence === 'HIGH'
                ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                : (p.confidence === 'MEDIUM'
                  ? 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                  : 'bg-slate-700/60 text-slate-300 border-slate-600/50');
              return `
                <tr>
                  <td class="p-2 text-center">
                    <input type="checkbox" class="advisor-param-chk rounded border-slate-600 bg-slate-900 text-cyan-500" data-key="${escapeHtml(p.key)}" data-value="${escapeHtml(String(prop))}" checked>
                  </td>
                  <td class="p-2 whitespace-nowrap">
                    <div class="font-semibold text-slate-200">${escapeHtml(p.label || p.key)}</div>
                    <div class="text-[10px] font-mono text-slate-500">${escapeHtml(p.key)}</div>
                  </td>
                  <td class="p-2 whitespace-nowrap text-right font-mono">${escapeHtml(String(cur))}</td>
                  <td class="p-2 whitespace-nowrap text-right font-mono font-bold text-cyan-300">${escapeHtml(String(prop))}</td>
                  <td class="p-2 whitespace-nowrap text-right font-mono ${diffCls}">${diff >= 0 ? '+' : ''}${diff.toFixed(4).replace(/\.?0+$/, '')}</td>
                  <td class="p-2 text-[11px] text-slate-300 break-words">${escapeHtml(p.reason || '')}</td>
                  <td class="p-2 text-center"><span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ${confCls}">${escapeHtml(p.confidence || 'LOW')}</span></td>
                </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>
      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <p class="text-[11px] text-slate-400">백테스트는 과거 확정봉 기반 근사 시뮬레이션이며 호가·AI 판단·실제 체결을 보장하지 않습니다. 실거래 설정 자동 반영 없음.</p>
        <button id="analytics_advisor_bt_btn" onclick="window.runAdvisorBacktest()" class="px-3 py-1.5 rounded-xl text-xs font-semibold bg-indigo-600 hover:bg-indigo-700 text-white transition inline-flex items-center gap-1.5">
          <span>🧪</span>
          <span>선택 제안으로 7일 백테스트 비교 실행</span>
        </button>
      </div>`
    : `<div class="text-[11px] text-slate-400">현재 허용 파라미터(5종)에 대한 추가 백테스트 제안이 없습니다.</div>`;

  const hintsHtml = hints.length > 0
    ? `<div class="rounded-lg border border-slate-800/80 bg-slate-950/50 p-2.5 space-y-1">
        <div class="text-[11px] font-semibold text-slate-300">참고 관측 포인트 (BacktestRunner 미지원 범위)</div>
        <ul class="list-disc list-inside text-[11px] text-slate-400 space-y-0.5">
          ${hints.map(h => `<li>${escapeHtml(h)}</li>`).join('')}
        </ul>
      </div>`
    : '';

  bodyEl.innerHTML = `
    <div class="rounded-lg border border-slate-800 bg-slate-900/50 p-3 text-slate-200 leading-relaxed">${escapeHtml(data?.summary || '진단 결과가 없습니다.')}</div>
    ${bottleneckHtml}
    ${proposalsHtml}
    ${hintsHtml}
  `;
}

export async function runAnalyticsAdvisor(refresh = false) {
  const runBtn = document.getElementById('analytics_advisor_run_btn');
  const refBtn = document.getElementById('analytics_advisor_refresh_btn');
  const badgeEl = document.getElementById('analytics_advisor_badge');
  const ex = state.activeExchange === 'combined' ? 'upbit' : (state.activeExchange || 'upbit');
  const dVal = Number(state.analyticsDays ?? 14);

  if (runBtn) runBtn.disabled = true;
  if (refBtn) refBtn.disabled = true;
  if (badgeEl) {
    badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-semibold bg-cyan-500/15 text-cyan-300 border border-cyan-500/30';
    badgeEl.textContent = '진단 중...';
  }

  try {
    const res = await apiFetch(`/api/analytics/advisor?exchange=${encodeURIComponent(ex)}&days=${dVal}&refresh=${refresh ? 'true' : 'false'}`);
    const data = await res.json();
    if (!res.ok || !data.success) {
      throw new Error(data.message || `HTTP ${res.status}`);
    }
    state.lastAdvisorData = data;
    renderAnalyticsAdvisor(data);
  } catch (err) {
    renderAnalyticsAdvisor({
      status: 'error',
      summary: `AI 전략 진단 조회 실패: ${err.message || err}`,
      bottlenecks: [],
      proposed_changes: [],
      observation_only_hints: [],
    });
  } finally {
    if (runBtn) runBtn.disabled = false;
    if (refBtn) refBtn.disabled = false;
  }
}

export async function runAdvisorBacktest() {
  const advisor = state.lastAdvisorData;
  const btBox = document.getElementById('analytics_advisor_backtest_result');
  const btn = document.getElementById('analytics_advisor_bt_btn');
  if (!advisor || !btBox) return;

  const candidateParams = {};
  document.querySelectorAll('.advisor-param-chk:checked').forEach(chk => {
    const key = chk.getAttribute('data-key');
    const val = Number(chk.getAttribute('data-value'));
    if (key && Number.isFinite(val)) candidateParams[key] = val;
  });
  if (Object.keys(candidateParams).length === 0) {
    btBox.classList.remove('hidden');
    btBox.innerHTML = `<span class="text-amber-300">비교할 파라미터를 1개 이상 선택하세요.</span>`;
    return;
  }

  btBox.classList.remove('hidden');
  btBox.innerHTML = `<span class="text-cyan-300">⏳ 7일 비교 백테스트 요청 중...</span>`;
  if (btn) btn.disabled = true;

  try {
    const headers = buildActionAuthHeaders({ 'Content-Type': 'application/json' });
    const ex = advisor.exchange || (state.activeExchange === 'combined' ? 'upbit' : state.activeExchange);

    const res = await apiFetch('/api/backtest/run', {
      method: 'POST',
      headers,
      body: JSON.stringify({
        exchange: ex,
        days: 7,
        entry_type: 'CONFIRMED',
        current_params: advisor.current_params || {},
        candidate_params: candidateParams,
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
      if (pollData.status === 'done') {
        const cur = pollData.baseline || pollData.current || {};
        const cand = pollData.candidate || {};
        btBox.innerHTML = `
          <div class="font-semibold text-emerald-300 mb-1">✅ 7일 비교 백테스트 완료 (CONFIRMED)</div>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px]">
            <div class="rounded bg-slate-900/70 p-2">현재 설정: 거래 ${escapeHtml(String(cur.total_trades ?? 0))}건 · 승률 ${escapeHtml(String(cur.win_rate_pct ?? 0))}% · 수익률 ${escapeHtml(String(cur.return_pct ?? 0))}% · MDD ${escapeHtml(String(cur.max_drawdown_pct ?? 0))}%</div>
            <div class="rounded bg-slate-900/70 p-2 border border-cyan-500/30">제안 설정: 거래 ${escapeHtml(String(cand.total_trades ?? 0))}건 · 승률 ${escapeHtml(String(cand.win_rate_pct ?? 0))}% · 수익률 ${escapeHtml(String(cand.return_pct ?? 0))}% · MDD ${escapeHtml(String(cand.max_drawdown_pct ?? 0))}%</div>
          </div>`;
        break;
      }
      if (pollData.status === 'error') {
        throw new Error(pollData.message || '백테스트 오류');
      }
      btBox.innerHTML = `<span class="text-cyan-300">⏳ 시뮬레이션 진행 중... (${escapeHtml(String(pollData.progress ?? 0))}%)</span>`;
    }
  } catch (err) {
    btBox.innerHTML = `<span class="text-rose-300">❌ ${escapeHtml(err.message || String(err))}</span>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

export function renderAnalyticsGroupList(containerId, items) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el.replaceChildren();
  if (!Array.isArray(items) || items.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'text-slate-500 text-center py-4';
    empty.textContent = '기록이 없거나 원천을 확인할 수 없습니다.';
    el.appendChild(empty);
    return;
  }
  items.forEach(item => {
    const row = document.createElement('div');
    row.className = 'rounded-lg bg-slate-900/60 border border-slate-800/80 px-3 py-2 flex items-center justify-between gap-2';

    const left = document.createElement('div');
    const lbl = document.createElement('div');
    lbl.className = 'font-semibold text-slate-200';
    lbl.textContent = String(item.label || '-');
    const sub = document.createElement('div');
    sub.className = 'text-[11px] text-slate-400';
    sub.textContent = `${item.count || 0}건 · 승률 ${Number(item.win_rate_pct || 0).toFixed(1)}%`;
    left.append(lbl, sub);

    const pnl = Number(item.total_pnl_krw || 0);
    const right = document.createElement('div');
    right.className = `font-bold tabular-nums ${pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
    right.textContent = `${pnl >= 0 ? '+' : ''}${formatKrw(pnl)}`;

    row.append(left, right);
    el.appendChild(row);
  });
}

export function renderStrategyAnalytics(funnelData, kpiData) {
  const funnelBadge = document.getElementById('analytics_funnel_badge');
  if (funnelBadge) {
    const total = Number((funnelData && funnelData.total_scans) || 0);
    const buys = Number((funnelData && funnelData.buy_executed) || 0);
    funnelBadge.textContent = `기록 ${total.toLocaleString()}건 → 매수 승인·제출 ${buys.toLocaleString()}건`;
  }

  const stagesEl = document.getElementById('analytics_funnel_stages');
  if (stagesEl) {
    stagesEl.replaceChildren();
    const stages = (funnelData && Array.isArray(funnelData.stages)) ? funnelData.stages : [];
    if (stages.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'text-slate-500 text-center py-4';
      empty.textContent = '기록이 없거나 원천을 확인할 수 없습니다.';
      stagesEl.appendChild(empty);
    } else {
      stages.forEach(st => {
        const wrap = document.createElement('div');
        wrap.className = 'space-y-1';
        const head = document.createElement('div');
        head.className = 'flex justify-between text-slate-300';
        const lSpan = document.createElement('span');
        lSpan.textContent = String(st.label || '');
        const rSpan = document.createElement('span');
        rSpan.className = 'font-mono text-slate-200';
        rSpan.textContent = `${Number(st.count || 0).toLocaleString()}건 (${Number(st.pct || 0).toFixed(1)}%)`;
        head.append(lSpan, rSpan);

        const track = document.createElement('div');
        track.className = 'w-full h-2 rounded-full bg-slate-800 overflow-hidden';
        const bar = document.createElement('div');
        bar.className = 'h-full rounded-full bg-gradient-to-r from-indigo-500 to-cyan-400';
        bar.style.width = `${Math.max(1, Math.min(100, Number(st.pct || 0)))}%`;
        track.appendChild(bar);
        wrap.append(head, track);
        stagesEl.appendChild(wrap);
      });
    }
  }

  const alphaEl = document.getElementById('analytics_alpha_histogram');
  if (alphaEl) {
    alphaEl.replaceChildren();
    const hist = (funnelData && Array.isArray(funnelData.alpha_histogram)) ? funnelData.alpha_histogram : [];
    hist.forEach(item => {
      const box = document.createElement('div');
      box.className = 'rounded-lg bg-slate-900/70 border border-slate-800 p-2';
      const bLbl = document.createElement('div');
      bLbl.className = 'text-slate-400 font-semibold';
      bLbl.textContent = String(item.bucket || '');
      const bVal = document.createElement('div');
      bVal.className = 'text-sm font-bold text-white mt-0.5';
      bVal.textContent = `${Number(item.pct || 0).toFixed(0)}%`;
      const bCnt = document.createElement('div');
      bCnt.className = 'text-[10px] text-slate-500';
      bCnt.textContent = `${Number(item.count || 0).toLocaleString()}건`;
      box.append(bLbl, bVal, bCnt);
      alphaEl.appendChild(box);
    });
  }

  const reasonsEl = document.getElementById('analytics_top_reasons');
  if (reasonsEl) {
    reasonsEl.replaceChildren();
    const reasons = (funnelData && Array.isArray(funnelData.top_block_reasons)) ? funnelData.top_block_reasons : [];
    if (reasons.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'text-slate-500 text-center py-4';
      empty.textContent = '집계된 사유가 없거나 원천을 확인할 수 없습니다.';
      reasonsEl.appendChild(empty);
    } else {
      reasons.forEach((item, idx) => {
        const row = document.createElement('div');
        row.className = 'rounded-lg bg-slate-900/60 border border-slate-800/80 px-3 py-2 flex items-center justify-between gap-2';
        const left = document.createElement('div');
        const title = document.createElement('div');
        title.className = 'font-medium text-slate-200';
        title.textContent = `${idx + 1}. ${String(item.label || '')}`;
        const hint = document.createElement('div');
        hint.className = 'text-[11px] text-slate-400';
        hint.textContent = `관련 설정: ${String(item.hint || '-')}`;
        left.append(title, hint);

        const right = document.createElement('div');
        right.className = 'text-right shrink-0 font-mono text-amber-300 font-semibold';
        right.textContent = `${Number(item.count || 0).toLocaleString()}건 (${Number(item.pct || 0).toFixed(1)}%)`;
        row.append(left, right);
        reasonsEl.appendChild(row);
      });
    }
  }

  const summaryEl = document.getElementById('analytics_kpi_summary');
  const summary = (kpiData && kpiData.summary) ? kpiData.summary : {};
  if (summaryEl) {
    summaryEl.replaceChildren();
    const totalPnl = Number(summary.total_pnl_krw || 0);
    const chips = [
      `총 거래 ${Number(summary.total_trades || 0).toLocaleString()}건`,
      `승률 ${Number(summary.win_rate_pct || 0).toFixed(1)}%`,
      `수익팩터 ${summary.profit_factor != null ? Number(summary.profit_factor).toFixed(2) : '-'}`,
      `누적 순손익 ${totalPnl >= 0 ? '+' : ''}${formatKrw(totalPnl)}`,
    ];
    chips.forEach(txt => {
      const span = document.createElement('span');
      span.className = 'px-2.5 py-1 rounded-lg bg-slate-900 border border-slate-700 text-slate-200 font-semibold';
      span.textContent = txt;
      summaryEl.appendChild(span);
    });
  }

  const tbody = document.getElementById('analytics_exit_reasons_tbody');
  if (tbody) {
    tbody.replaceChildren();
    const rows = (kpiData && Array.isArray(kpiData.by_exit_reason)) ? kpiData.by_exit_reason : [];
    if (rows.length === 0) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 6;
      td.className = 'p-4 text-center text-slate-500';
      td.textContent = '해당 기간의 청산 거래 기록이 없습니다.';
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      rows.forEach(item => {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-slate-800/40';
        const pnl = Number(item.total_pnl_krw || 0);
        const avgPct = Number(item.avg_pnl_pct || 0);
        const cells = [
          { text: String(item.label || '-'), cls: 'p-2.5 font-semibold text-slate-200' },
          { text: `${Number(item.count || 0)}건`, cls: 'p-2.5 tabular-nums' },
          { text: `${Number(item.win_rate_pct || 0).toFixed(1)}%`, cls: 'p-2.5 tabular-nums' },
          { text: `${avgPct >= 0 ? '+' : ''}${avgPct.toFixed(2)}%`, cls: `p-2.5 tabular-nums ${avgPct >= 0 ? 'text-emerald-400' : 'text-rose-400'}` },
          { text: `${pnl >= 0 ? '+' : ''}${formatKrw(pnl)}`, cls: `p-2.5 font-bold tabular-nums ${pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}` },
          { text: item.avg_hold_min != null ? `${item.avg_hold_min}분` : '-', cls: 'p-2.5 tabular-nums text-slate-400' },
        ];
        cells.forEach(c => {
          const td = document.createElement('td');
          td.className = c.cls;
          td.textContent = c.text;
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
    }
  }

  renderAnalyticsGroupList('analytics_regime_list', (kpiData && kpiData.by_regime) || []);
  renderAnalyticsGroupList('analytics_hold_list', (kpiData && kpiData.by_hold_duration) || []);
  renderAnalyticsGroupList('analytics_hour_list', (kpiData && kpiData.by_hour_block) || []);
}
