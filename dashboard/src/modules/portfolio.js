// 대시보드 포트폴리오·후보·의사결정 피드·확정 체결·최근 거래·주문 저널 렌더링 모듈

import { escapeHtml } from '/src/utils/sanitize.js';
import { state } from '/src/modules/state.js';
import {
  formatKrw,
  formatPct,
  formatSignedKrw,
  formatPrice,
  formatOrderTime,
  isWithinLast24Hours,
  renderAlphaBadge,
  formatStrategyModeLabel,
  formatMarketRegime,
  formatConfirmedFillRegime,
  formatConfirmedFillEntryType,
  formatExchangeScopeLabel,
  formatOrderStatusDisplayLabel,
  renderActionBadge,
  formatReason,
  formatOrderStatusBadge,
  formatTradeSideBadge,
} from '/src/modules/formatters.js';

export function formatHoldSeconds(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return '확정 체결 시각 없음';
  const hours = Math.floor(value / 3600);
  const minutes = Math.floor((value % 3600) / 60);
  return hours > 0 ? `${hours}시간 ${minutes}분` : `${minutes}분`;
}

export function renderPositionRiskState(riskState) {
  const risk = (riskState && typeof riskState === 'object') ? riskState : {};
  const stage = Number(risk.partial_tp_stage || 0);
  const peak = Number(risk.peak_price || 0);
  const parts = [];
  if (risk.strategy_mode) {
    parts.push(formatStrategyModeLabel(risk.strategy_mode));
  }
  parts.push(`보유: ${formatHoldSeconds(risk.hold_seconds)}`, `분할익절: ${stage}단계`);
  if (peak > 0) parts.push(`고점: ${formatPrice(peak)}원`);
  if (risk.exit_in_progress === true) parts.push('청산 주문 진행 중');
  return `<div class="mt-1 text-[11px] text-amber-200">${parts.join(' · ')}</div>`;
}

// 이 우선순위는 화면 정렬 전용이다. 주문·손절 조건이나 포지션 상태에는 어떠한 변경도 가하지 않는다.
export function getPositionOperationalPriority(position) {
  const pos = (position && typeof position === 'object') ? position : {};
  const riskState = (pos.risk_state && typeof pos.risk_state === 'object') ? pos.risk_state : {};
  const action = String(pos.action || '').toUpperCase();
  const current = Number(pos.current_price || 0);
  const stopLoss = Number(pos.stop_loss || 0);

  if (riskState.exit_in_progress === true || action.includes('EMERGENCY') || action.includes('EXIT')) {
    return { rank: 0, label: '즉시 확인', detail: '청산 대응 또는 주문 진행 상태', tone: 'rose' };
  }
  if (current > 0 && stopLoss > 0 && current <= stopLoss) {
    return { rank: 0, label: '즉시 확인', detail: '현재가가 표시 손절가 이하', tone: 'rose' };
  }
  // 손절가 1% 이내는 주문 신호가 아니라 운용자가 확인할 표시상 관찰 구간이다.
  if (current > 0 && stopLoss > 0 && ((current - stopLoss) / current * 100) <= 1.0) {
    return { rank: 1, label: '관찰', detail: '표시 손절가 1% 이내', tone: 'amber' };
  }
  return { rank: 2, label: '정상', detail: '즉시 확인 조건 없음', tone: 'emerald' };
}

export function renderPositionOperationalPriority(priority) {
  const data = priority || { label: '정상', detail: '즉시 확인 조건 없음', tone: 'emerald' };
  const color = data.tone === 'rose'
    ? 'bg-rose-500/20 text-rose-200 border-rose-500/40'
    : (data.tone === 'amber'
      ? 'bg-amber-500/20 text-amber-200 border-amber-500/40'
      : 'bg-emerald-500/20 text-emerald-200 border-emerald-500/40');
  return `<div><span class="px-2 py-0.5 rounded text-xs font-bold border ${color}">${data.label}</span><div class="mt-1 text-[10px] text-slate-400">${data.detail}</div></div>`;
}

// 진입 가능성 칸은 상태를 빠르게 판단하는 용도이므로 긴 전략 근거를 반복하지 않는다.
// 상세 근거는 표의 마지막 "AI / 퀀트 진입 분석 근거" 열에 그대로 남긴다.
export function summarizeCandidateReason(reason) {
  const text = String(reason || '').trim();
  if (!text) return '개별 전략 기준 미통과';
  const headline = text.split(':', 1)[0].trim() || text;
  const scoreMatch = text.match(/알파\s*스코어\s*([0-9]+(?:\.[0-9]+)?)점/i);
  return scoreMatch ? `${headline} · 알파 ${scoreMatch[1]}점` : headline;
}

// 후보의 최종 주문 가능 여부는 엔진이 다시 판정한다. 이 값은 화면 조회 시점의 설명일 뿐이다.
export function getCandidateEntryAvailability(candidate, safety) {
  const cand = (candidate && typeof candidate === 'object') ? candidate : {};
  const reportedSafety = safety || {};
  // 통합 후보는 소속 거래소의 대사 상태로만 판단한다.
  const byExchange = reportedSafety.by_exchange;
  const scope = cand.exchange || (byExchange && Object.keys(byExchange).length === 1 ? Object.keys(byExchange)[0] : null);
  const safe = byExchange ? byExchange[scope] || {} : reportedSafety;
  if (typeof safe.entry_ready !== 'boolean') {
    return { label: '진입 상태 확인 불가', detail: '확인된 신규 매수 상태 없음', tone: 'slate' };
  }
  const candMarket = String(cand.market || '').trim().toUpperCase();
  const blockingMarkets = Array.isArray(safe.entry_blocking_markets)
    ? safe.entry_blocking_markets.map(m => String(m).trim().toUpperCase())
    : [];

  // 1. 해당 종목에 직접적인 체결 대사 대기나 확인 불가 주문이 있는 경우 (종목별 격리)
  if (candMarket && blockingMarkets.includes(candMarket)) {
    return { label: '체결 대사 대기', detail: '주문 접수 후 REST 체결 확정 확인 중', tone: 'amber' };
  }

  // 2. 시스템 전역 차단 (봇 일시정지, 킬스위치, 시세 스트림 비정상, 전역 대사 미완료 등)
  if (safe.entry_ready !== true) {
    const reasons = Array.isArray(safe.entry_block_reasons) ? safe.entry_block_reasons : [];
    // 차단 사유가 오직 특정 종목의 체결 대사/확인 불가뿐이고, 이 후보 종목은 해당 마켓이 아니라면 매수 검토 허용
    const onlyOtherMarketReconciling = candMarket
      && reasons.length > 0
      && reasons.every(r => typeof r === 'string' && (r.includes('체결 대사 진행 주문') || r.includes('확인 불가 주문')))
      && !blockingMarkets.includes(candMarket);

    if (!onlyOtherMarketReconciling) {
      return { label: '전역 차단', detail: reasons[0] || '안전 상태 확인 대기', tone: 'rose' };
    }
  }

  if (cand.allow_buy !== true) {
    return { label: '전략 관망', detail: summarizeCandidateReason(cand.reason), tone: 'slate' };
  }
  return { label: '진입 검토 가능', detail: '주문 직전 엔진의 최종 안전 검증 필요', tone: 'emerald' };
}

export function renderCandidateEntryAvailability(availability) {
  const data = availability || { label: '상태 확인 중', detail: '', tone: 'slate' };
  const color = data.tone === 'rose'
    ? 'bg-rose-500/20 text-rose-200 border-rose-500/40'
    : (data.tone === 'emerald'
      ? 'bg-emerald-500/20 text-emerald-200 border-emerald-500/40'
      : (data.tone === 'amber'
        ? 'bg-amber-500/20 text-amber-200 border-amber-500/40'
        : 'bg-slate-700/60 text-slate-200 border-slate-600'));
  return `<span class="px-2 py-0.5 rounded text-xs font-bold border ${color}">${data.label}</span>`;
}

// 주문 상태만으로 관측 가능한 흐름을 표시한다. ACK를 체결 확정처럼 보이지 않게 분리한다.
export function getOrderLifecycle(order) {
  const status = String(order && order.status || '').toUpperCase();
  if (status === 'FILLED') {
    return { label: '체결 완료 상태 보고', detail: '확정 체결 내역과 REST 대사 확인', tone: 'emerald' };
  }
  if (status === 'RECONCILIATION_PENDING' || status === 'RECONCILED') {
    return { label: '요청 → 접수 → REST 대사', detail: status === 'RECONCILED' ? '대사 완료, 체결 상태 확인' : '체결 대사 진행 중', tone: 'amber' };
  }
  if (status === 'ACK' || status === 'ACKNOWLEDGED' || status === 'OPEN' || status === 'WAIT' || status === 'PENDING' || status === 'SUBMITTED') {
    return { label: '요청 → 접수(체결 아님)', detail: 'REST 주문 대사 확인 대기', tone: 'blue' };
  }
  if (status === 'PARTIALLY_FILLED') {
    return { label: '부분 체결 관측', detail: '확정 반영은 REST 주문 대사 기준', tone: 'amber' };
  }
  if (status === 'UNKNOWN') {
    return { label: '상태 확인 필요', detail: 'REST 대사 전에는 체결로 처리하지 않음', tone: 'rose' };
  }
  return { label: '주문 상태 확인 중', detail: '확정 체결 여부 미판정', tone: 'slate' };
}

export function renderOrderProgress(order) {
  // 누락된 수량은 0으로 대체하지 않고 확인 불가로 표시한다.
  const numberOrNull = value => value === null || value === undefined || value === '' || !Number.isFinite(Number(value)) || Number(value) < 0 ? null : Number(value);
  const executed = numberOrNull(order.executed_volume);
  const requested = numberOrNull(order.volume);
  const remaining = numberOrNull(order.remaining_volume);
  const quantity = `보고 체결량 ${executed === null ? '확인 불가' : executed.toFixed(6)}${requested !== null && requested > 0 ? ` / 요청 ${requested.toFixed(6)}` : ''}`;
  const remainingText = remaining === null ? '보고 잔량 확인 불가' : `보고 잔량 ${remaining.toFixed(6)}`;
  const lifecycle = getOrderLifecycle(order);
  return `<div class="font-mono text-slate-200">${quantity}</div><div class="text-[11px] text-slate-400">${remainingText}</div><div class="text-[10px] mt-1 ${lifecycle.tone === 'rose' ? 'text-rose-300' : (lifecycle.tone === 'amber' ? 'text-amber-300' : 'text-slate-400')}">${lifecycle.label} · ${lifecycle.detail}</div>`;
}

// Render Positions Table & Mobile Cards
export function renderPositionsTable(positions) {
  const tbody = document.getElementById('positions_tbody');
  const cardsContainer = document.getElementById('positions_cards');

  if (!positions || positions.length === 0) {
    if (tbody) {
      tbody.innerHTML = `
        <tr>
          <td colspan="9" class="p-8 text-center text-slate-500">
            <div class="text-3xl mb-2">💼</div>
            <div class="text-sm font-medium">현재 보유 중인 포지션이 없습니다. (100% 현금 대기 중)</div>
          </td>
        </tr>
      `;
    }
    if (cardsContainer) {
      cardsContainer.innerHTML = `
        <div class="mobile-card text-center p-6 text-slate-500">
          <div class="text-2xl mb-1.5">💼</div>
          <div class="text-xs font-medium">현재 보유 중인 포지션이 없습니다. (100% 현금 대기 중)</div>
        </div>
      `;
    }
    return;
  }

  const prioritizedPositions = positions
    .map(pos => ({ pos, priority: getPositionOperationalPriority(pos) }))
    .sort((left, right) => left.priority.rank - right.priority.rank);

  // 1. 데스크톱 테이블 렌더링
  if (tbody) {
    tbody.innerHTML = prioritizedPositions.map(({ pos, priority }) => {
      const pnlPct = Number(pos.pnl_pct || 0);
      let pnlKrw = Number(pos.pnl_krw);
      if (isNaN(pnlKrw) || pos.pnl_krw === undefined || pos.pnl_krw === null) {
        const curPrice = Number(pos.current_price || 0);
        const avgBuy = Number(pos.avg_buy_price || 0);
        const bal = Number(pos.balance || pos.volume || 0);
        if (avgBuy > 0 && bal > 0) {
          pnlKrw = (curPrice - avgBuy) * bal;
        } else {
          pnlKrw = 0;
        }
      }
      const isProfit = pnlPct >= 0;
      const pnlCls = isProfit ? 'text-emerald-400' : 'text-rose-400';
      const targetStr = pos.target_price > 0 ? `${formatPrice(pos.target_price)} 원 (${pos.target_pct >= 0 ? '+' : ''}${(pos.target_pct || 0).toFixed(1)}%)` : '-';
      const stopStr = pos.stop_loss > 0 ? `${formatPrice(pos.stop_loss)} 원 (${pos.stop_pct || 0}%)` : '-';

      return `
        <tr class="hover:bg-slate-800/40 transition-colors border-b border-slate-800/80">
          <td class="p-3 whitespace-nowrap">
            <div class="font-bold text-slate-100 flex items-center gap-1.5 cursor-pointer hover:text-blue-400" data-chart-market="${escapeHtml(pos.market)}" data-chart-exchange="${escapeHtml(pos.exchange || state.activeExchange)}">
              <span>${escapeHtml(pos.korean_name || pos.market)}</span>
              <span class="text-xs text-slate-400 font-normal">(${escapeHtml(pos.market)})</span>
              ${pos.strategy_mode ? `<span class="text-xs text-amber-300">${formatStrategyModeLabel(pos.strategy_mode)}</span>` : '<span class="text-xs text-blue-400">📈</span>'}
            </div>
          </td>
          <td class="p-3 whitespace-nowrap">
            <div class="font-medium text-slate-200">${formatPrice(pos.current_price)} 원</div>
            <div class="text-xs text-slate-400">평단: ${formatPrice(pos.avg_buy_price)} 원</div>
          </td>
          <td class="p-3 whitespace-nowrap">
            <div class="font-medium text-slate-200">${formatKrw(pos.value || pos.total_val)}</div>
            <div class="text-xs text-slate-400">${Number(pos.balance || pos.volume || 0).toFixed(4)} 개</div>
          </td>
          <td class="p-3 whitespace-nowrap font-bold ${pnlCls}">
            <div>${formatPct(pnlPct)}</div>
            <div class="text-xs font-normal opacity-90">${formatSignedKrw(pnlKrw)}</div>
          </td>
          <td class="p-3 whitespace-nowrap">
            ${renderPositionOperationalPriority(priority)}
          </td>
          <td class="p-3 whitespace-nowrap">
            ${renderActionBadge(pos.action)}
          </td>
          <td class="p-3 whitespace-nowrap text-xs">
            <div class="text-emerald-400">목표: ${targetStr}</div>
            <div class="text-rose-400">손절: ${stopStr}</div>
          </td>
          <td class="p-3 whitespace-nowrap">
            ${renderAlphaBadge(pos.alpha_score)}
          </td>
          <td class="p-3 text-xs text-slate-300 max-w-xs break-words">
            ${escapeHtml(formatReason(pos.reason))}
            ${renderPositionRiskState(pos.risk_state)}
          </td>
        </tr>
      `;
    }).join('');
  }

  // 2. 모바일 반응형 카드 뷰 렌더링
  if (cardsContainer) {
    cardsContainer.innerHTML = prioritizedPositions.map(({ pos, priority }, idx) => {
      const pnlPct = Number(pos.pnl_pct || 0);
      let pnlKrw = Number(pos.pnl_krw);
      if (isNaN(pnlKrw) || pos.pnl_krw === undefined || pos.pnl_krw === null) {
        const curPrice = Number(pos.current_price || 0);
        const avgBuy = Number(pos.avg_buy_price || 0);
        const bal = Number(pos.balance || pos.volume || 0);
        if (avgBuy > 0 && bal > 0) {
          pnlKrw = (curPrice - avgBuy) * bal;
        } else {
          pnlKrw = 0;
        }
      }
      const isProfit = pnlPct >= 0;
      const pnlCls = isProfit ? 'text-emerald-400' : 'text-rose-400';
      const targetStr = pos.target_price > 0 ? `${formatPrice(pos.target_price)} 원 (${pos.target_pct >= 0 ? '+' : ''}${(pos.target_pct || 0).toFixed(1)}%)` : '-';
      const stopStr = pos.stop_loss > 0 ? `${formatPrice(pos.stop_loss)} 원 (${pos.stop_pct || 0}%)` : '-';
      const collapseId = `pos_detail_${idx}`;

      return `
        <div class="mobile-card">
          <!-- Header: 종목명 + 손익 + AI 행동 -->
          <div class="mobile-card-header">
            <div>
              <div class="font-bold text-slate-100 flex items-center gap-1.5 cursor-pointer hover:text-blue-400 text-sm" data-chart-market="${escapeHtml(pos.market)}" data-chart-exchange="${escapeHtml(pos.exchange || state.activeExchange)}">
                <span>${escapeHtml(pos.korean_name || pos.market)}</span>
                <span class="text-[11px] text-slate-400 font-normal">(${escapeHtml(pos.market)})</span>
                ${pos.strategy_mode ? `<span class="text-[10px] text-amber-300 font-normal">${formatStrategyModeLabel(pos.strategy_mode)}</span>` : '<span class="text-xs text-blue-400">📈</span>'}
              </div>
              <div class="mt-1 flex items-center gap-1.5">
                ${renderPositionOperationalPriority(priority)}
                ${renderAlphaBadge(pos.alpha_score)}
              </div>
            </div>
            <div class="text-right">
              <div class="font-bold text-sm ${pnlCls}">${formatPct(pnlPct)}</div>
              <div class="text-[11px] opacity-90 ${pnlCls}">${formatSignedKrw(pnlKrw)}</div>
              <div class="mt-1 flex justify-end">${renderActionBadge(pos.action)}</div>
            </div>
          </div>

          <!-- Grid: 핵심 지표 (현재가, 평단, 평가액, 목표가, 손절가) -->
          <div class="mobile-card-grid">
            <div>
              <div class="mobile-card-field-label">현재가 / 평단가</div>
              <div class="mobile-card-field-val">${formatPrice(pos.current_price)} 원</div>
              <div class="text-[10px] text-slate-400">평단: ${formatPrice(pos.avg_buy_price)} 원</div>
            </div>
            <div>
              <div class="mobile-card-field-label">평가액 / 보유량</div>
              <div class="mobile-card-field-val">${formatKrw(pos.value || pos.total_val)}</div>
              <div class="text-[10px] text-slate-400">${Number(pos.balance || pos.volume || 0).toFixed(4)} 개</div>
            </div>
            <div>
              <div class="mobile-card-field-label">목표가</div>
              <div class="text-emerald-400 font-semibold text-xs">${targetStr}</div>
            </div>
            <div>
              <div class="mobile-card-field-label">손절가</div>
              <div class="text-rose-400 font-semibold text-xs">${stopStr}</div>
            </div>
          </div>

          <!-- Accordion: AI 분석 근거 및 차트 팝업 버튼 -->
          <div class="mobile-card-footer">
            <button type="button" onclick="document.getElementById('${collapseId}').classList.toggle('hidden')" class="mobile-accordion-toggle">
              <span>🤖 AI 분석 근거 및 리스크 상세</span>
              <span class="text-[10px]">상세 보기 ▾</span>
            </button>
            <div id="${collapseId}" class="hidden mt-2 p-2.5 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-300 space-y-2">
              <div>${escapeHtml(formatReason(pos.reason))}</div>
              <div>${renderPositionRiskState(pos.risk_state)}</div>
              <div class="pt-2 border-t border-slate-800/80 flex justify-end">
                <button type="button" data-chart-market="${escapeHtml(pos.market)}" data-chart-exchange="${escapeHtml(pos.exchange || state.activeExchange)}" class="px-2.5 py-1 rounded bg-blue-600/30 hover:bg-blue-600/50 text-blue-300 text-xs font-medium flex items-center gap-1">
                  <span>📈</span> TradingView 차트 보기
                </button>
              </div>
            </div>
          </div>
        </div>
      `;
    }).join('');
  }
}

export function formatDecisionActionBadge(action) {
  const code = String(action || '').toUpperCase();
  if (code === 'BUY_SUBMITTED' || code === 'BUY_APPROVED') {
    return { text: code === 'BUY_SUBMITTED' ? '매수 실행' : '매수 승인', cls: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40' };
  }
  if (code === 'HOLD') {
    return { text: '관망(보류)', cls: 'bg-slate-700/60 text-slate-300 border-slate-600' };
  }
  return { text: '진입 차단', cls: 'bg-amber-500/20 text-amber-200 border-amber-500/40' };
}

export function formatPolicyModeLabel(policyMode) {
  const mode = String(policyMode || '').toUpperCase();
  const map = {
    SAFETY: '안전 게이트',
    INSUFFICIENT_CASH: '원화 잔고 부족',
    MARKET_COOLDOWN: '재진입 쿨다운',
    INSUFFICIENT_CANDLES: '캔들 데이터 부족',
    NEW_LISTING_INELIGIBLE: '신규상장 조건 미달',
    AI_PROVIDER: 'AI 공급자 제한',
    NORMAL: '정규 전략',
    NEW_LISTING: '신규상장 전략',
    RISK_OFF: '위험회피',
    CONSECUTIVE_LOSS_RECOVERY: '연속손실 회복',
  };
  return map[mode] || (mode || '-');
}

export function renderDecisionFeed(decisions, summary, _activeExchange) {
  const tbody = document.getElementById('decision_feed_tbody');
  const cardsContainer = document.getElementById('decision_feed_cards');
  const summaryEl = document.getElementById('decision_summary_text');
  const topReasonsEl = document.getElementById('decision_top_reasons');
  if (!tbody && !cardsContainer) return;

  const sum = (summary && typeof summary === 'object') ? summary : {};
  const total = Number(sum.total_count || 0);
  const entered = Number(sum.entered_count || 0);
  const blocked = Number(sum.blocked_count || 0);
  const hold = Number(sum.hold_count || 0);

  if (summaryEl) {
    summaryEl.textContent = total > 0
      ? `최근 1시간: 전체 ${total}건 · 진입 ${entered}건 · 차단 ${blocked}건 · 관망 ${hold}건`
      : '최근 1시간 내 기록된 스캔·의사결정 내역이 없습니다.';
  }

  if (topReasonsEl) {
    topReasonsEl.replaceChildren();
    const topReasons = Array.isArray(sum.top_block_reasons) ? sum.top_block_reasons : [];
    topReasons.forEach((item, idx) => {
      const chip = document.createElement('span');
      chip.className = 'inline-flex items-center gap-1 rounded-md border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-[11px] text-amber-200';
      const label = formatPolicyModeLabel(item.policy_mode);
      chip.textContent = `TOP ${idx + 1} · ${label} ${item.count || 0}건 (${item.pct || 0}%)`;
      topReasonsEl.appendChild(chip);
    });
  }

  const list = Array.isArray(decisions) ? decisions : [];
  const filter = state.decisionFilter || 'ALL';
  const filtered = list.filter((item) => {
    const act = String(item.action || '').toUpperCase();
    if (filter === 'ENTER') return act === 'BUY_APPROVED' || act === 'BUY_SUBMITTED';
    if (filter === 'BLOCKED') return act !== 'BUY_APPROVED' && act !== 'BUY_SUBMITTED';
    return true;
  });

  if (tbody) tbody.replaceChildren();
  if (cardsContainer) cardsContainer.replaceChildren();

  if (filtered.length === 0) {
    if (tbody) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 6;
      td.className = 'p-5 text-center text-slate-500';
      td.textContent = '조건에 해당하는 의사결정 내역이 없습니다.';
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
    if (cardsContainer) {
      const emptyCard = document.createElement('div');
      emptyCard.className = 'p-4 text-center text-slate-500 text-xs rounded-xl border border-slate-800 bg-slate-900/30';
      emptyCard.textContent = '조건에 해당하는 의사결정 내역이 없습니다.';
      cardsContainer.appendChild(emptyCard);
    }
    return;
  }

  filtered.forEach((item) => {
    const market = String(item.market || '-');
    const kName = String(item.korean_name || '');
    const marketLabel = kName ? `${kName} (${market})` : market;
    const badgeInfo = formatDecisionActionBadge(item.action);
    const stageLabel = formatPolicyModeLabel(item.policy_mode);
    const reasons = Array.isArray(item.block_reasons) ? item.block_reasons : [];
    const reasonText = reasons.length ? reasons.join(' · ') : '-';
    const regimeText = item.btc_regime ? String(item.btc_regime) : '-';

    if (tbody) {
      const tr = document.createElement('tr');
      tr.className = 'hover:bg-slate-800/40 transition-colors';

      const tdTime = document.createElement('td');
      tdTime.className = 'p-2.5 font-mono text-slate-400 whitespace-nowrap';
      tdTime.textContent = String(item.time_str || '-');

      const tdMarket = document.createElement('td');
      tdMarket.className = 'p-2.5 font-medium text-slate-200 whitespace-nowrap';
      tdMarket.textContent = marketLabel;

      const tdAction = document.createElement('td');
      tdAction.className = 'p-2.5 whitespace-nowrap';
      const badge = document.createElement('span');
      badge.className = `inline-block rounded-md border px-2 py-0.5 text-[11px] font-semibold ${badgeInfo.cls}`;
      badge.textContent = badgeInfo.text;
      tdAction.appendChild(badge);

      const tdStage = document.createElement('td');
      tdStage.className = 'p-2.5 text-slate-300 whitespace-nowrap';
      tdStage.textContent = stageLabel;

      const tdReason = document.createElement('td');
      tdReason.className = 'p-2.5 text-slate-300';
      tdReason.textContent = reasonText;

      const tdRegime = document.createElement('td');
      tdRegime.className = 'p-2.5 text-slate-400 whitespace-nowrap';
      tdRegime.textContent = regimeText;

      tr.append(tdTime, tdMarket, tdAction, tdStage, tdReason, tdRegime);
      tbody.appendChild(tr);
    }

    if (cardsContainer) {
      const card = document.createElement('div');
      card.className = 'rounded-xl border border-slate-800 bg-slate-900/40 p-3 space-y-1.5 text-xs';

      const head = document.createElement('div');
      head.className = 'flex items-center justify-between gap-2';
      const mEl = document.createElement('span');
      mEl.className = 'font-bold text-slate-200 truncate';
      mEl.textContent = marketLabel;
      const badge = document.createElement('span');
      badge.className = `inline-block rounded-md border px-2 py-0.5 text-[10px] font-semibold shrink-0 ${badgeInfo.cls}`;
      badge.textContent = badgeInfo.text;
      head.append(mEl, badge);

      const meta = document.createElement('div');
      meta.className = 'flex items-center justify-between text-[11px] text-slate-400';
      const stEl = document.createElement('span');
      stEl.textContent = `${stageLabel} · 레짐 ${regimeText}`;
      const tmEl = document.createElement('span');
      tmEl.className = 'font-mono';
      tmEl.textContent = String(item.time_str || '-');
      meta.append(stEl, tmEl);

      const rEl = document.createElement('div');
      rEl.className = 'text-[11px] text-slate-300 break-words';
      rEl.textContent = reasonText;

      card.append(head, meta, rEl);
      cardsContainer.appendChild(card);
    }
  });
}

// Render Candidates Watchlist Table & Mobile Cards
export function renderCandidatesTable(candidates, safety) {
  const tbody = document.getElementById('candidates_tbody');
  const cardsContainer = document.getElementById('candidates_cards');

  const allCandidates = candidates || [];
  const q = (state.candidateFilter || '').trim().toLowerCase();
  const filteredCandidates = q
    ? allCandidates.filter(c => (c.market && c.market.toLowerCase().includes(q)) || (c.korean_name && c.korean_name.toLowerCase().includes(q)))
    : allCandidates;

  const emptyMsg = q
    ? `'${escapeHtml(state.candidateFilter)}' 검색 조건에 일치하는 후보 종목이 없습니다.`
    : '현재 진입 기준을 통과한 신규 스캔 후보 종목이 없습니다.';

  // 1. 데스크톱 테이블 렌더링
  if (tbody) {
    if (filteredCandidates.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="8" class="p-8 text-center text-slate-500">
            <div class="text-3xl mb-2">🎯</div>
            <div class="text-sm font-medium">${emptyMsg}</div>
          </td>
        </tr>
      `;
    } else {
      tbody.innerHTML = filteredCandidates.map((cand, idx) => {
        const candidateTypeBadge = cand.candidate_type === 'EARLY_BREAKOUT'
          ? '<span class="text-xs text-emerald-400">🌱 초기 돌파</span>'
          : cand.candidate_type === 'NEW_LISTING'
          ? '<span class="text-xs text-amber-400">🆕 신규상장 단타</span>'
          : cand.candidate_type === 'MOMENTUM_BREAKOUT'
          ? '<span class="text-xs text-purple-400">💥 모멘텀 돌파</span>'
          : cand.candidate_type === 'SWING'
          ? '<span class="text-xs text-cyan-400">🌊 스윙 추세</span>'
          : '<span class="text-xs text-blue-400">📈 확인형</span>';
        const rawRr = Number(cand.risk_reward_ratio || cand.rr_ratio || 0);
        let rrDisplay = rawRr;
        if (rrDisplay <= 0 && cand.target_pct && cand.stop_pct) {
          rrDisplay = Math.abs(cand.target_pct) / Math.max(0.1, Math.abs(cand.stop_pct));
        }
        if (rrDisplay <= 0) rrDisplay = 1.0;
        const rrStr = rrDisplay.toFixed(1);

        const targetStr = cand.target_price > 0 ? `${formatPrice(cand.target_price)} 원 (${cand.target_pct >= 0 ? '+' : ''}${(cand.target_pct || 0).toFixed(1)}%)` : '-';
        const stopStr = cand.stop_loss > 0 ? `${formatPrice(cand.stop_loss)} 원 (${cand.stop_pct || 0}%)` : '-';
        const availability = getCandidateEntryAvailability(cand, safety);

        return `
          <tr class="hover:bg-slate-800/40 transition-colors border-b border-slate-800/80">
            <td class="p-3 whitespace-nowrap">
              <div class="font-bold text-slate-100 flex items-center gap-1.5 cursor-pointer hover:text-blue-400" data-chart-market="${escapeHtml(cand.market)}" data-chart-exchange="${escapeHtml(cand.exchange || state.activeExchange)}">
                <span class="text-slate-500 text-xs font-mono">#${idx + 1}</span>
                <span>${escapeHtml(cand.korean_name || cand.market)}</span>
                <span class="text-xs text-slate-400 font-normal">(${escapeHtml(cand.market)})</span>
                ${candidateTypeBadge}
              </div>
            </td>
            <td class="p-3 whitespace-nowrap font-medium text-slate-200">
              ${formatPrice(cand.current_price)} 원
            </td>
            <td class="p-3 whitespace-nowrap">
              ${renderAlphaBadge(cand.alpha_score)}
            </td>
            <td class="p-3 whitespace-nowrap">
              ${renderActionBadge(cand.action || (cand.allow_buy ? 'BUY' : 'HOLD'))}
            </td>
            <td class="p-3 whitespace-nowrap">
              ${renderCandidateEntryAvailability(availability)}
            </td>
            <td class="p-3 whitespace-nowrap text-xs">
              <div class="text-emerald-400">목표: ${targetStr}</div>
              <div class="text-rose-400">손절: ${stopStr}</div>
            </td>
            <td class="p-3 whitespace-nowrap text-xs">
              <span class="px-2 py-0.5 rounded font-mono font-bold bg-amber-500/10 text-amber-300 border border-amber-500/30">
                ${rrStr} : 1
              </span>
            </td>
            <td class="p-3 text-xs text-slate-300 max-w-xs break-words">
              ${escapeHtml(formatReason(cand.reason))}
            </td>
          </tr>
        `;
      }).join('');
    }
  }

  // 2. 모바일 반응형 카드 뷰 렌더링
  if (cardsContainer) {
    if (filteredCandidates.length === 0) {
      cardsContainer.innerHTML = `
        <div class="mobile-card text-center p-6 text-slate-500">
          <div class="text-2xl mb-1.5">🎯</div>
          <div class="text-xs font-medium">${emptyMsg}</div>
        </div>
      `;
    } else {
      cardsContainer.innerHTML = filteredCandidates.map((cand, idx) => {
        const candidateTypeBadge = cand.candidate_type === 'EARLY_BREAKOUT'
          ? '<span class="text-[10px] text-emerald-400">🌱 초기 돌파</span>'
          : cand.candidate_type === 'NEW_LISTING'
          ? '<span class="text-[10px] text-amber-400">🆕 신규상장</span>'
          : cand.candidate_type === 'MOMENTUM_BREAKOUT'
          ? '<span class="text-[10px] text-purple-400">💥 모멘텀 돌파</span>'
          : cand.candidate_type === 'SWING'
          ? '<span class="text-[10px] text-cyan-400">🌊 스윙 추세</span>'
          : '<span class="text-[10px] text-blue-400">📈 확인형</span>';
        const rawRr = Number(cand.risk_reward_ratio || cand.rr_ratio || 0);
        let rrDisplay = rawRr;
        if (rrDisplay <= 0 && cand.target_pct && cand.stop_pct) {
          rrDisplay = Math.abs(cand.target_pct) / Math.max(0.1, Math.abs(cand.stop_pct));
        }
        if (rrDisplay <= 0) rrDisplay = 1.0;
        const rrStr = rrDisplay.toFixed(1);

        const targetStr = cand.target_price > 0 ? `${formatPrice(cand.target_price)} 원 (${cand.target_pct >= 0 ? '+' : ''}${(cand.target_pct || 0).toFixed(1)}%)` : '-';
        const stopStr = cand.stop_loss > 0 ? `${formatPrice(cand.stop_loss)} 원 (${cand.stop_pct || 0}%)` : '-';
        const availability = getCandidateEntryAvailability(cand, safety);
        const collapseId = `cand_detail_${idx}`;

        return `
          <div class="mobile-card">
            <!-- Header: 순번+종목명 + 알파스코어 + 추천행동 -->
            <div class="mobile-card-header">
              <div>
                <div class="font-bold text-slate-100 flex items-center gap-1.5 cursor-pointer hover:text-blue-400 text-sm" data-chart-market="${escapeHtml(cand.market)}" data-chart-exchange="${escapeHtml(cand.exchange || state.activeExchange)}">
                  <span class="text-slate-500 text-xs font-mono">#${idx + 1}</span>
                  <span>${escapeHtml(cand.korean_name || cand.market)}</span>
                  <span class="text-[11px] text-slate-400 font-normal">(${escapeHtml(cand.market)})</span>
                </div>
                <div class="mt-1 flex items-center gap-1.5">
                  ${candidateTypeBadge}
                  ${renderCandidateEntryAvailability(availability)}
                </div>
              </div>
              <div class="text-right">
                <div class="font-bold text-sm text-slate-100">${formatPrice(cand.current_price)} 원</div>
                <div class="mt-1 flex items-center justify-end gap-1">
                  ${renderAlphaBadge(cand.alpha_score)}
                  ${renderActionBadge(cand.action || (cand.allow_buy ? 'BUY' : 'HOLD'))}
                </div>
              </div>
            </div>

            <!-- Grid: 목표가/손절가/손익비 -->
            <div class="mobile-card-grid">
              <div>
                <div class="mobile-card-field-label">목표가 (+%)</div>
                <div class="text-emerald-400 font-semibold text-xs">${targetStr}</div>
              </div>
              <div>
                <div class="mobile-card-field-label">손절가 (-%)</div>
                <div class="text-rose-400 font-semibold text-xs">${stopStr}</div>
              </div>
              <div>
                <div class="mobile-card-field-label">예상 손익비 (R:R)</div>
                <span class="px-1.5 py-0.5 rounded font-mono font-bold text-xs bg-amber-500/10 text-amber-300 border border-amber-500/30">
                  ${rrStr} : 1
                </span>
              </div>
              <div class="flex items-end justify-end">
                <button type="button" data-chart-market="${escapeHtml(cand.market)}" data-chart-exchange="${escapeHtml(cand.exchange || state.activeExchange)}" class="px-2.5 py-1 rounded bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 text-xs font-medium flex items-center gap-1">
                  <span>📈</span> 차트
                </button>
              </div>
            </div>

            <!-- Accordion: AI 분석 근거 -->
            <div class="mobile-card-footer">
              <button type="button" onclick="document.getElementById('${collapseId}').classList.toggle('hidden')" class="mobile-accordion-toggle">
                <span>🎯 AI / 퀀트 진입 분석 근거</span>
                <span class="text-[10px]">상세 보기 ▾</span>
              </button>
              <div id="${collapseId}" class="hidden mt-2 p-2.5 rounded-lg bg-slate-950/60 border border-slate-800 text-xs text-slate-300 leading-relaxed">
                ${escapeHtml(formatReason(cand.reason))}
              </div>
            </div>
          </div>
        `;
      }).join('');
    }
  }
}

export function mergeConfirmedFillLegsClient(btLegs, upLegs, limit) {
  const merged = []
    .concat((btLegs || []).map(l => Object.assign({}, l, { exchange: l.exchange || 'bithumb' })))
    .concat((upLegs || []).map(l => Object.assign({}, l, { exchange: l.exchange || 'upbit' })));
  merged.sort((a, b) => {
    const aKey = `${a.exit_at_kst || ''}|${a.kst_trading_date || ''}`;
    const bKey = `${b.exit_at_kst || ''}|${b.kst_trading_date || ''}`;
    return bKey.localeCompare(aKey);
  });
  return merged.slice(0, limit);
}

export function resolveConfirmedFillReport(d, activeExchange) {
  let root = d.confirmed_fill_performance || {};
  const gateway = state.lastData || {};

  // 통합 탭인데 단일 봇 응답(평탄 리포트)이면 게이트웨이의 거래소별 리포트로 재조립한다.
  if (activeExchange === 'combined' && !root.exchanges && (gateway.bithumb || gateway.upbit)) {
    root = {
      generated_at_kst: root.generated_at_kst || gateway.combined?.confirmed_fill_performance?.generated_at_kst,
      timezone: root.timezone || 'Asia/Seoul',
      exchanges: {
        bithumb: gateway.bithumb?.confirmed_fill_performance || {},
        upbit: gateway.upbit?.confirmed_fill_performance || {},
      },
      summary: gateway.combined?.confirmed_fill_performance?.summary,
      recent_trade_legs: gateway.combined?.confirmed_fill_performance?.recent_trade_legs,
    };
  }

  if (root.exchanges) {
    if (activeExchange === 'combined') {
      const bt = root.exchanges.bithumb || {};
      const up = root.exchanges.upbit || {};
      const btSum = bt.summary || {};
      const upSum = up.summary || {};
      const serverSummary = root.summary;
      const serverLegs = root.recent_trade_legs;
      const mergedLegs = Array.isArray(serverLegs) && serverLegs.length
        ? serverLegs
        : mergeConfirmedFillLegsClient(bt.recent_trade_legs, up.recent_trade_legs, 30);
      const mergedSummary = serverSummary && typeof serverSummary === 'object'
        ? serverSummary
        : {
          confirmed_fill_count: Number(btSum.confirmed_fill_count || 0) + Number(upSum.confirmed_fill_count || 0),
          win_count: Number(btSum.win_count || 0) + Number(upSum.win_count || 0),
          win_rate_pct: (Number(btSum.confirmed_fill_count || 0) + Number(upSum.confirmed_fill_count || 0)) > 0
            ? ((Number(btSum.win_count || 0) + Number(upSum.win_count || 0))
              / (Number(btSum.confirmed_fill_count || 0) + Number(upSum.confirmed_fill_count || 0)) * 100)
            : 0,
          profit_factor: null,
          total_net_pnl_krw: Number(btSum.total_net_pnl_krw || 0) + Number(upSum.total_net_pnl_krw || 0),
          order_status_excluded_counts: Object.assign(
            {},
            btSum.order_status_excluded_counts || {},
            upSum.order_status_excluded_counts || {}
          ),
        };
      return {
        generated_at_kst: root.generated_at_kst,
        timezone: root.timezone || 'Asia/Seoul',
        summary: mergedSummary,
        recent_trade_legs: mergedLegs,
        daily_stats_comparison: null,
        combined_note: '통합 탭은 두 거래소 레그를 합산 표시합니다. daily_stats 대비는 거래소별 탭에서 확인하세요.',
      };
    }
    return root.exchanges[activeExchange] || {};
  }
  return root;
}

export function renderConfirmedFillBreakdown(report) {
  const container = document.getElementById('confirmed_fill_breakdown');
  if (!container) return;
  container.replaceChildren();

  const regimes = Array.isArray(report && report.regime_breakdown) ? report.regime_breakdown : [];
  const hours = Array.isArray(report && report.hourly_kst_breakdown) ? report.hourly_kst_breakdown : [];
  if (regimes.length === 0 && hours.length === 0) {
    container.classList.add('hidden');
    return;
  }
  container.classList.remove('hidden');

  function buildBreakdownCard(titleText, rows, keyName, labelFn) {
    const card = document.createElement('div');
    card.className = 'rounded-xl border border-slate-800/80 bg-slate-900/50 p-3';
    const title = document.createElement('div');
    title.className = 'text-xs font-semibold text-slate-300 mb-2';
    title.textContent = titleText;
    card.appendChild(title);

    if (!rows.length) {
      const empty = document.createElement('div');
      empty.className = 'text-[11px] text-slate-500';
      empty.textContent = '집계된 체결 내역이 없습니다.';
      card.appendChild(empty);
      return card;
    }

    const list = document.createElement('div');
    list.className = 'space-y-1.5 max-h-40 overflow-y-auto pr-1';
    rows.forEach((row) => {
      const line = document.createElement('div');
      line.className = 'flex items-center justify-between gap-2 text-[11px] rounded-lg bg-slate-950/50 px-2.5 py-1.5 border border-slate-800/60';

      const left = document.createElement('span');
      left.className = 'font-medium text-slate-200';
      left.textContent = `${labelFn(row[keyName])} (${row.count || 0}건)`;

      const right = document.createElement('span');
      const pnl = Number(row.net_pnl_krw || 0);
      const winRate = Number(row.win_rate_pct || 0).toFixed(1);
      right.className = pnl >= 0 ? 'font-mono text-emerald-400' : 'font-mono text-rose-400';
      right.textContent = `승률 ${winRate}% · ${pnl >= 0 ? '+' : ''}${formatKrw(pnl)}`;

      line.append(left, right);
      list.appendChild(line);
    });
    card.appendChild(list);
    return card;
  }

  container.appendChild(buildBreakdownCard(
    '📊 시장 레짐별 성과 (확정 체결)',
    regimes,
    'regime',
    (r) => formatMarketRegime(String(r || 'UNKNOWN')),
  ));
  container.appendChild(buildBreakdownCard(
    '🕒 KST 시간대별 성과 (확정 체결)',
    hours,
    'hour_kst',
    (h) => String(h || '-'),
  ));
}

export function renderConfirmedFillReport(d, activeExchange) {
  const report = resolveConfirmedFillReport(d, activeExchange);
  const genEl = document.getElementById('confirmed_fill_generated_at');
  if (genEl) {
    const tzLabel = (report.timezone === 'Asia/Seoul' || !report.timezone) ? 'KST' : report.timezone;
    genEl.textContent = report.generated_at_kst
      ? `생성: ${report.generated_at_kst} (${tzLabel})`
      : '';
  }

  const cardsEl = document.getElementById('confirmed_fill_summary_cards');
  const summary = report.summary || {};
  const statusExcluded = summary.order_status_excluded_counts || {};
  if (cardsEl) {
    const pf = summary.profit_factor;
    const pfText = pf === null || pf === undefined ? '-' : Number(pf).toFixed(2);
    cardsEl.innerHTML = `
      <div class="bg-slate-900/50 rounded-lg p-3 border border-slate-800">
        <div class="text-[10px] text-slate-500 uppercase">확정 체결 수</div>
        <div class="text-lg font-bold text-white">${summary.confirmed_fill_count || 0}</div>
      </div>
      <div class="bg-slate-900/50 rounded-lg p-3 border border-slate-800">
        <div class="text-[10px] text-slate-500 uppercase">승률</div>
        <div class="text-lg font-bold text-emerald-400">${Number(summary.win_rate_pct || 0).toFixed(1)}%</div>
      </div>
      <div class="bg-slate-900/50 rounded-lg p-3 border border-slate-800">
        <div class="text-[10px] text-slate-500 uppercase">수익 팩터</div>
        <div class="text-lg font-bold text-blue-400">${pfText}</div>
      </div>
      <div class="bg-slate-900/50 rounded-lg p-3 border border-slate-800">
        <div class="text-[10px] text-slate-500 uppercase">순손익 합계</div>
        <div class="text-lg font-bold ${Number(summary.total_net_pnl_krw || 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'}">
          ${Number(summary.total_net_pnl_krw || 0) >= 0 ? '+' : ''}${formatKrw(summary.total_net_pnl_krw || 0)}
        </div>
      </div>
      <div class="col-span-2 sm:col-span-4 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-400 pt-1">
        <span>
          누적 수수료: <b class="text-slate-200">${formatKrw(summary.total_fee_krw || 0)}</b> ·
          평균 슬리피지(진입/청산): <b class="text-slate-200">${Number(summary.avg_entry_slippage_bps || 0).toFixed(1)} / ${Number(summary.avg_exit_slippage_bps || 0).toFixed(1)} bps</b> ·
          최대: <b class="text-amber-300">${Number(summary.max_slippage_bps || 0).toFixed(1)} bps</b>
        </span>
        <span class="text-slate-500">
          성과 제외 주문: ${formatOrderStatusDisplayLabel('RECONCILIATION_PENDING')} ${statusExcluded.RECONCILIATION_PENDING || 0}건 ·
          ${formatOrderStatusDisplayLabel('OPEN')} ${statusExcluded.OPEN || 0}건 ·
          ${formatOrderStatusDisplayLabel('CANCELED')} ${statusExcluded.CANCELED || 0}건 ·
          ${formatOrderStatusDisplayLabel('UNKNOWN')} ${statusExcluded.UNKNOWN || 0}건
        </span>
      </div>
    `;
  }

  renderConfirmedFillBreakdown(report);

  const cmpEl = document.getElementById('confirmed_fill_comparison');
  const cmp = report.daily_stats_comparison;
  if (cmpEl) {
    if (report.combined_note) {
      cmpEl.classList.remove('hidden');
      cmpEl.innerHTML = `<p class="text-amber-200/90">${escapeHtml(report.combined_note)}</p>`;
    } else if (cmp && cmp.kst_date) {
      cmpEl.classList.remove('hidden');
      const expl = (cmp.explanations || []).map(e => `<li>${escapeHtml(e)}</li>`).join('');
      cmpEl.innerHTML = `
        <p class="font-semibold text-slate-300 mb-1">일일 통계 대비 (${escapeHtml(cmp.kst_date)} KST)</p>
        <p>일일 통계 실현: <b>${formatKrw(cmp.daily_stats_realized_pnl_krw)}</b> ·
           확정 체결 순손익: <b>${formatKrw(cmp.confirmed_fill_net_pnl_krw)}</b> ·
           차이 <b class="${Number(cmp.delta_pnl_krw) >= 0 ? 'text-emerald-400' : 'text-rose-400'}">${formatKrw(cmp.delta_pnl_krw)}</b></p>
        <ul class="list-disc list-inside mt-2 text-slate-500">${expl}</ul>
      `;
    } else {
      cmpEl.classList.add('hidden');
      cmpEl.innerHTML = '';
    }
  }

  const tbody = document.getElementById('confirmed_fill_legs_tbody');
  if (!tbody) return;
  const legs = report.recent_trade_legs || [];
  if (!legs.length) {
    tbody.innerHTML = `
      <tr><td colspan="8" class="p-6 text-center text-slate-500">확정 체결 실현 레그가 없습니다.</td></tr>
    `;
    return;
  }
  tbody.innerHTML = legs.map(leg => {
    const net = Number(leg.net_pnl_krw || 0);
    const netCls = net >= 0 ? 'text-emerald-400 font-bold' : 'text-rose-400 font-bold';
    const exLabel = leg.exchange ? formatExchangeScopeLabel(leg.exchange) : '';
    const exTag = exLabel ? `<span class="text-[10px] text-slate-500">${exLabel}</span> ` : '';
    const regimeType = `${formatConfirmedFillRegime(leg.regime)} / ${formatConfirmedFillEntryType(leg.entry_type)}`;
    const priceRange = `${formatPrice(leg.entry_price)} → ${formatPrice(leg.exit_price)} 원`;
    const exitReasonDisplay = formatReason(leg.exit_reason || '');
    return `
      <tr class="hover:bg-slate-800/40 border-b border-slate-800/80">
        <td class="p-2.5 font-mono whitespace-nowrap">${escapeHtml(leg.kst_trading_date || '-')}</td>
        <td class="p-2.5 whitespace-nowrap">${exTag}${escapeHtml(leg.market || '-')}</td>
        <td class="p-2.5 whitespace-nowrap text-slate-400">${regimeType}</td>
        <td class="p-2.5 whitespace-nowrap font-mono text-[11px]">${priceRange}</td>
        <td class="p-2.5 whitespace-nowrap ${netCls}">${net >= 0 ? '+' : ''}${formatKrw(net)}</td>
        <td class="p-2.5 whitespace-nowrap text-slate-400">${formatKrw(leg.total_fee_krw || 0)}</td>
        <td class="p-2.5 whitespace-nowrap">${Number(leg.hold_duration_min || 0).toFixed(1)}</td>
        <td class="p-2.5">${escapeHtml(exitReasonDisplay || '-')}${leg.is_same_market_reentry ? ' <span class="text-amber-400/80">재진입</span>' : ''}</td>
      </tr>
    `;
  }).join('');
}

const TRADE_REVIEW_TAG_LABELS = {
  OVEREXTENDED_ENTRY: '과열 진입',
  WEAK_VOLUME_SUPPORT: '거래량 부족',
  REGIME_MISMATCH: '레짐 불일치',
  LATE_BREAKOUT_CHASE: '추격 돌파',
  STOP_HUNT_WHIPSAW: '휩쏘 손절',
  SLIPPAGE_DRAG: '슬리피지',
  TIME_STOP_STALL: '횡보 시간초과',
  CLEAN_TREND_FOLLOW: '추세 추종',
  SOLID_SUPPORT_BOUNCE: '지지 반등',
  SHAKEOUT_RECLAIM: '스윕 재탈환',
  DISCIPLINED_TP: '원칙 익절',
  OTHER: '기타',
};

export function formatTradeReviewHtml(trade) {
  const review = (trade && typeof trade.lesson_review === 'object' && trade.lesson_review) ? trade.lesson_review : {};
  const source = String(trade?.lesson_source || review.provider || 'template').trim().toLowerCase();
  const tag = String(trade?.root_cause_tag || review.root_cause_tag || '').trim().toUpperCase();
  const lesson = String(trade?.lesson || '').trim();
  const rule = String(trade?.actionable_rule || review.actionable_rule || '').trim();
  const isAiReviewed = source === 'local_llm' || source === 'groq';

  if (!isAiReviewed && !tag) {
    return '';
  }

  const sourceLabel = source === 'local_llm' ? 'Ollama' : (source === 'groq' ? 'Groq' : 'AI');
  const sourceCls = source === 'local_llm'
    ? 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30'
    : 'bg-violet-500/15 text-violet-300 border-violet-500/30';
  const tagLabel = tag ? (TRADE_REVIEW_TAG_LABELS[tag] || tag) : '';
  const isLossTag = [
    'OVEREXTENDED_ENTRY',
    'WEAK_VOLUME_SUPPORT',
    'REGIME_MISMATCH',
    'LATE_BREAKOUT_CHASE',
    'STOP_HUNT_WHIPSAW',
    'SLIPPAGE_DRAG',
    'TIME_STOP_STALL',
  ].includes(tag);
  const tagCls = isLossTag
    ? 'bg-rose-500/15 text-rose-300 border-rose-500/30'
    : (tag === 'OTHER' || !tag
      ? 'bg-slate-700/60 text-slate-300 border-slate-600/50'
      : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30');

  const titleAttr = rule ? ` title="권장 규칙: ${escapeHtml(rule)}"` : '';
  return `
    <div class="mt-1.5 flex flex-wrap items-center gap-1"${titleAttr}>
      <span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ${sourceCls}">${escapeHtml(sourceLabel)}</span>
      ${tag ? `<span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ${tagCls}" title="${escapeHtml(tag)}">${escapeHtml(tagLabel)}</span>` : ''}
    </div>
    ${lesson ? `<div class="mt-1 text-[11px] text-slate-400 leading-snug break-words"${titleAttr}>${escapeHtml(lesson)}</div>` : ''}
  `;
}

// Render Recent Completed Trades Table (최근 24시간 내 완료 거래만 표시)
export function renderRecentTradesTable(trades) {
  const tbody = document.getElementById('trades_tbody');
  if (!tbody) return;

  // 최근 24시간 이내 데이터만 필터링
  const filteredTrades = (trades || []).filter(t => isWithinLast24Hours(t.timestamp || t.created_at || t.time));

  if (filteredTrades.length === 0) {
    tbody.innerHTML = `<tr><td colspan="5" class="p-4 text-center text-slate-500">최근 24시간 내 완료된 거래 기록이 없습니다.</td></tr>`;
    return;
  }

  tbody.innerHTML = filteredTrades.map(t => {
    const pnlKrw = Number(t.pnl_krw || 0);
    const isProfit = pnlKrw >= 0;
    const pnlCls = isProfit ? 'text-emerald-400' : 'text-rose-400';
    const sideBadge = formatTradeSideBadge(t.side, isProfit, pnlKrw);
    const reasonDisplay = escapeHtml(formatReason(t.reason || t.exit_reason || t.side));
    const reviewHtml = formatTradeReviewHtml(t);

    return `
      <tr class="hover:bg-slate-800/30 border-b border-slate-800/60">
        <td class="p-2.5 whitespace-nowrap text-slate-400 font-mono text-xs">${formatOrderTime(t.timestamp)}</td>
        <td class="p-2.5 whitespace-nowrap font-medium text-slate-200">${escapeHtml(t.korean_name || t.market)}</td>
        <td class="p-2.5 whitespace-nowrap text-center">${sideBadge}</td>
        <td class="p-2.5 whitespace-nowrap font-bold ${pnlCls}">${pnlKrw !== 0 ? (pnlKrw > 0 ? '+' : '') + formatKrw(pnlKrw) : '-'}</td>
        <td class="p-2.5 text-xs text-slate-300 min-w-[200px] break-words">
          <div>${reasonDisplay}</div>
          ${reviewHtml}
        </td>
      </tr>
    `;
  }).join('');
}

// Render Order Journal Table (최근 24시간 내 주문 저널만 표시)
export function renderOrderJournalTable(orders) {
  const tbody = document.getElementById('orders_tbody');
  if (!tbody) return;

  // 최근 24시간 이내 데이터만 필터링
  const within24h = (orders || []).filter(o => isWithinLast24Hours(o.timestamp || o.created_at || o.updated_at));
  const q = (state.journalFilter || '').trim().toLowerCase();
  const filteredOrders = q
    ? within24h.filter(o => (o.market && o.market.toLowerCase().includes(q)) || (o.korean_name && o.korean_name.toLowerCase().includes(q)))
    : within24h;

  if (filteredOrders.length === 0) {
    const emptyMsg = q
      ? '검색 조건에 일치하는 주문 저널 기록이 없습니다.'
      : '최근 24시간 내 주문 저널 기록이 없습니다.';
    tbody.innerHTML = `<tr><td colspan="7" class="p-4 text-center text-slate-500">${emptyMsg}</td></tr>`;
    return;
  }

  tbody.innerHTML = filteredOrders.map(o => {
    const side = String(o.side || '').toLowerCase();
    const isBuy = side === 'bid' || side === 'buy';
    const isSell = side === 'ask' || side === 'sell';
    const exchange = state.activeExchange === 'combined' ? formatExchangeScopeLabel(o.exchange) || '거래소 확인 불가' : '';

    return `
      <tr class="hover:bg-slate-800/30 border-b border-slate-800/60">
        <td class="p-2.5 whitespace-nowrap text-slate-300 font-mono text-xs">${formatOrderTime(o.timestamp)}</td>
        <td class="p-2.5 whitespace-nowrap font-medium text-slate-200">${escapeHtml(o.korean_name || o.market || '-')} ${exchange ? `<span class="text-[11px] text-slate-400">(${escapeHtml(exchange)})</span>` : ''}</td>
        <td class="p-2.5 whitespace-nowrap">
          <span class="px-2 py-0.5 rounded text-xs font-bold ${isBuy ? 'bg-emerald-500/20 text-emerald-300' : (isSell ? 'bg-rose-500/20 text-rose-300' : 'bg-slate-700 text-slate-300')}">
            ${isBuy ? '매수' : (isSell ? '매도' : '방향 확인 불가')}
          </span>
        </td>
        <td class="p-2.5 whitespace-nowrap">
          ${formatOrderStatusBadge(o.status)}
        </td>
        <td class="p-2.5 whitespace-nowrap text-xs">
          ${renderOrderProgress(o)}
        </td>
        <td class="p-2.5 whitespace-nowrap text-xs text-slate-300 font-mono">
          ${formatPrice(o.avg_price || o.price)} 원
        </td>
        <td class="p-2.5 whitespace-nowrap text-[11px] text-slate-400 font-mono">
          <div>수수료 ${formatKrw(o.fee || 0)}</div>
          <div>슬리피지 ${Number(o.slippage_bps || 0).toFixed(1)} bps</div>
        </td>
      </tr>
    `;
  }).join('');
}
