/**
 * 대시보드 공용 숫자·금액·시간·레짐·사유·뱃지 포매터 모듈
 */
import { escapeHtml } from '../utils/sanitize.js';

export function formatKrw(num) {
  if (num === undefined || num === null || isNaN(num)) return '0 원';
  return Math.round(num).toLocaleString('ko-KR') + ' 원';
}

export function formatPct(num) {
  if (num === undefined || num === null || isNaN(num)) return '0.00%';
  const sign = num > 0 ? '+' : '';
  return `${sign}${Number(num).toFixed(2)}%`;
}

export function formatSignedKrw(num) {
  if (num === undefined || num === null || isNaN(num)) return '0 원';
  const rounded = Math.round(num);
  const sign = rounded > 0 ? '+' : '';
  return `${sign}${rounded.toLocaleString('ko-KR')} 원`;
}

export function formatPrice(price) {
  if (!price || isNaN(price)) return '0';
  const num = Number(price);
  if (num >= 1000) return num.toLocaleString('ko-KR');
  if (num >= 1) return num.toFixed(2);
  return num.toFixed(4);
}

/**
 * 주문 일시 포맷터 (Unix 타임스탬프 숫자 및 ISO 문자열 지원)
 */
export function formatOrderTime(ts) {
  if (!ts) return '-';
  let d;
  if (typeof ts === 'number' || (!isNaN(Number(ts)) && !String(ts).includes('-') && !String(ts).includes(':'))) {
    const num = Number(ts);
    d = new Date(num > 1e11 ? num : num * 1000);
  } else {
    d = new Date(String(ts).replace(' ', 'T'));
  }

  if (isNaN(d.getTime())) {
    return String(ts).replace('T', ' ').substring(0, 19);
  }

  const pad = n => String(n).padStart(2, '0');
  const month = pad(d.getMonth() + 1);
  const day = pad(d.getDate());
  const hours = pad(d.getHours());
  const minutes = pad(d.getMinutes());
  const seconds = pad(d.getSeconds());
  return `${month}-${day} ${hours}:${minutes}:${seconds}`;
}

/**
 * 타임스탬프 파싱 헬퍼 (Unix 초/밀리초, ISO 및 날짜 문자열 지원)
 */
export function parseTimestampToMs(ts) {
  if (ts === undefined || ts === null || ts === '') return null;
  let d;
  if (typeof ts === 'number' || (!isNaN(Number(ts)) && !String(ts).includes('-') && !String(ts).includes(':'))) {
    const num = Number(ts);
    d = new Date(num > 1e11 ? num : num * 1000);
  } else {
    d = new Date(String(ts).replace(' ', 'T'));
  }
  const ms = d.getTime();
  return isNaN(ms) ? null : ms;
}

const MS_PER_24_HOURS = 24 * 60 * 60 * 1000;

/**
 * 최근 24시간 이내 여부 판정 (시계 오차 감안 미래 1분 허용, 최대 24시간)
 */
export function isWithinLast24Hours(ts, nowMs = Date.now()) {
  const ms = parseTimestampToMs(ts);
  if (ms === null) return false;
  const diff = nowMs - ms;
  return diff >= -60000 && diff <= MS_PER_24_HOURS;
}

/**
 * 7대 팩터 적격 수 뱃지 렌더러 (항상 7대 팩터 기준: "X / 7개 적격")
 */
export function renderFactorChips(factors, alphaScore) {
  const sc = Number(alphaScore || 0);
  const f = (factors && typeof factors === 'object') ? factors : {};
  if (Object.keys(f).length === 0) {
    return `<span class="px-2.5 py-0.5 rounded-full text-xs font-mono font-medium bg-slate-800 text-slate-400 border border-slate-700 inline-flex items-center gap-1" title="팩터 상세 데이터가 아직 수신되지 않았습니다."><span>-</span><span>팩터 미수신</span></span>`;
  }

  const standardFactors = [
    {
      label: '1H',
      isPass: f.mtf_score !== undefined
        ? Number(f.mtf_score) >= 10
        : (f.mtf_1h_trend === true || (typeof f.mtf_state === 'string' && f.mtf_state.includes('>=')) || sc >= 75),
      val: f.mtf_score ?? (typeof f.mtf_state === 'string' ? '1H추세' : (sc >= 75 ? '10' : '-'))
    },
    {
      label: 'VWAP',
      isPass: f.vwap_score !== undefined
        ? Number(f.vwap_score) >= 10
        : (f.vwap_ratio >= 1.0 || sc >= 70),
      val: f.vwap_score ?? (sc >= 70 ? '10' : '-')
    },
    {
      label: 'MACD',
      isPass: f.macd_score !== undefined
        ? Number(f.macd_score) >= 10
        : (f.macd_accel === true || sc >= 75),
      val: f.macd_score ?? (sc >= 75 ? '10' : '-')
    },
    {
      label: 'RSI',
      isPass: f.rsi_score !== undefined
        ? Number(f.rsi_score) >= 10
        : (f.rsi_golden_zone === true || (typeof f.rsi === 'number' && f.rsi >= 40 && f.rsi <= 68) || sc >= 65),
      val: f.rsi_score ?? (typeof f.rsi === 'number' ? f.rsi.toFixed(1) : (sc >= 65 ? '10' : '-'))
    },
    {
      label: 'BB',
      isPass: (f.bollinger_score !== undefined || f.bb_score !== undefined)
        ? Number(f.bollinger_score ?? f.bb_score) >= 10
        : (f.bollinger_b === true || (typeof f.pct_b === 'number' && f.pct_b >= 0.20 && f.pct_b <= 0.85) || sc >= 65),
      val: f.bollinger_score ?? f.bb_score ?? (typeof f.pct_b === 'number' ? f.pct_b.toFixed(2) : (sc >= 65 ? '10' : '-'))
    },
    {
      label: '수급',
      isPass: (f.orderflow_score !== undefined || f.orderbook_score !== undefined)
        ? Number(f.orderflow_score ?? f.orderbook_score) >= 10
        : (f.orderbook_imbalance === true || (typeof f.orderbook_raw_ratio === 'number' && f.orderbook_raw_ratio >= 1.0) || sc >= 75),
      val: f.orderflow_score ?? f.orderbook_score ?? (typeof f.orderbook_raw_ratio === 'number' ? f.orderbook_raw_ratio.toFixed(2) : (sc >= 75 ? '10' : '-'))
    },
    {
      label: '거래량',
      isPass: (f.volume_score !== undefined || f.vol_score !== undefined)
        ? Number(f.volume_score ?? f.vol_score) >= 7
        : (f.vol_spike === true || sc >= 70),
      val: f.volume_score ?? f.vol_score ?? (sc >= 70 ? '7' : '-')
    }
  ];

  let passCount = 0;
  const details = [];

  standardFactors.forEach(({ label, isPass, val }) => {
    if (isPass) passCount++;
    details.push(`${label}:${val}(${isPass ? '✓' : '✕'})`);
  });

  const totalCount = 7;
  const tooltip = escapeHtml(`7대 팩터 상세: ${details.join(', ')}`);
  if (passCount >= 6) {
    return `<span class="px-2.5 py-0.5 rounded-full text-xs font-mono font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 inline-flex items-center gap-1 cursor-help" title="${tooltip}">
      <span>✅</span><span>${passCount} / ${totalCount}개 적격</span>
    </span>`;
  }
  if (passCount >= 4) {
    return `<span class="px-2.5 py-0.5 rounded-full text-xs font-mono font-bold bg-blue-500/20 text-blue-300 border border-blue-500/40 inline-flex items-center gap-1 cursor-help" title="${tooltip}">
      <span>🔵</span><span>${passCount} / ${totalCount}개 적격</span>
    </span>`;
  }
  return `<span class="px-2.5 py-0.5 rounded-full text-xs font-mono font-medium bg-slate-800 text-slate-400 border border-slate-700 inline-flex items-center gap-1 cursor-help" title="${tooltip}">
    <span>⚪</span><span>${passCount} / ${totalCount}개 적격</span>
  </span>`;
}

/**
 * 7대 알파 스코어 조건부 서식 뱃지
 */
export function renderAlphaBadge(score) {
  const sc = Number(score || 0);
  if (sc >= 85) {
    return `<span class="px-2.5 py-1 rounded-lg text-xs font-mono font-black bg-amber-500/20 text-amber-300 border border-amber-500/40 shadow-sm shadow-amber-500/20 flex items-center gap-1">
      <span>🔥</span><span>${sc}점 (A+특급)</span>
    </span>`;
  }
  if (sc >= 75) {
    return `<span class="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 flex items-center gap-1">
      <span>🟢</span><span>${sc}점 (승인)</span>
    </span>`;
  }
  if (sc >= 60) {
    return `<span class="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-blue-500/20 text-blue-300 border border-blue-500/40 flex items-center gap-1">
      <span>🔵</span><span>${sc}점 (적격)</span>
    </span>`;
  }
  if (sc >= 50) {
    return `<span class="px-2.5 py-1 rounded-lg text-xs font-mono font-semibold bg-slate-700/60 text-slate-300 border border-slate-600 flex items-center gap-1">
      <span>⚪</span><span>${sc}점 (관망)</span>
    </span>`;
  }
  return `<span class="px-2.5 py-1 rounded-lg text-xs font-mono font-semibold bg-rose-500/20 text-rose-300 border border-rose-500/30 flex items-center gap-1">
    <span>🛑</span><span>${sc}점 (미달)</span>
  </span>`;
}

export function formatStrategyModeLabel(mode) {
  const normalized = String(mode || '').toUpperCase();
  if (normalized === 'NEW_LISTING') return '🆕 신규상장 단타';
  if (normalized === 'SWING') return '🌊 스윙 추세';
  if (normalized === 'SCALP') return '⚡ 단타';
  return mode || '';
}

export function formatMarketRegime(regime) {
  const raw = String(regime || '').toUpperCase();
  const map = {
    'CRASH': '🚨 급락 위기',
    'BEAR_REGIME': '🔴 하락 추세 (약세장)',
    'CAUTION_PULLBACK': '🟡 단기 조정 경계',
    'BULL_TREND': '🟢 강세 상승장',
    'NORMAL': '🔵 정상 안정세',
  };
  return map[raw] || raw || '대기 중';
}

export function formatConfirmedFillRegime(regime) {
  const raw = String(regime || '').toUpperCase();
  const btcMap = {
    RISK_OFF: 'BTC 약세',
    NORMAL: 'BTC 정상',
    CRASH: 'BTC 급락',
    UNKNOWN: '미상',
  };
  if (btcMap[raw]) return btcMap[raw];
  const macro = formatMarketRegime(raw);
  if (macro && macro !== raw) return macro;
  return raw || '미상';
}

export function formatConfirmedFillEntryType(entryType) {
  const normalized = String(entryType || '').toUpperCase();
  if (normalized === 'UNKNOWN') return '미상';
  if (normalized === 'STANDARD') return '표준';
  if (normalized === 'LIMIT') return '지정가';
  if (normalized === 'MARKET') return '시장가';
  const strategy = formatStrategyModeLabel(normalized);
  return strategy || entryType || '미상';
}

export function formatExchangeScopeLabel(exchange) {
  const key = String(exchange || '').toLowerCase();
  if (key === 'upbit') return '업비트';
  return exchange || '';
}

const ORDER_STATUS_DISPLAY_LABELS = {
  PENDING_SUBMISSION: '주문 제출 대기',
  ACKNOWLEDGED: '주문 접수',
  OPEN: '미체결 대기',
  PARTIALLY_FILLED: '부분 체결',
  FILLED: '체결 완료',
  CANCELED: '주문 취소',
  CANCELLED: '주문 취소',
  REJECTED: '주문 거절',
  FAILED: '주문 실패',
  UNKNOWN: '확인 필요',
  RECONCILIATION_PENDING: '체결 대사 진행 중',
  RECONCILED: '체결 대사 완료',
};

export function formatOrderStatusDisplayLabel(status) {
  const key = String(status || '').toUpperCase();
  return ORDER_STATUS_DISPLAY_LABELS[key] || key || '-';
}

export function renderActionBadge(action) {
  const act = (action || '').toUpperCase();
  if (act === 'BUY' || act === 'BID' || act.includes('STRONG_BUY')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40">🚀 매수 승인</span>`;
  }
  if (act.includes('EMERGENCY') || act.includes('PANIC')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-600 text-white border border-rose-500 whitespace-nowrap">🚨 비상 탈출</span>`;
  }
  if (act === 'SELL' || act === 'ASK' || act.includes('EXIT')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">🚨 즉시 청산</span>`;
  }
  if (act.includes('PARTIAL') || act.includes('TP')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-blue-500/20 text-blue-300 border border-blue-500/40">🎯 분할 익절</span>`;
  }
  if (act.includes('TRAILING')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-indigo-500/20 text-indigo-300 border border-indigo-500/40">🚀 트레일링</span>`;
  }
  if (act.includes('TIGHTEN')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40">🛡️ 손절선 상향</span>`;
  }
  if (act.includes('RUNNER')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-purple-500/20 text-purple-300 border border-purple-500/40">🏃 추세 홀딩</span>`;
  }
  if (act.includes('STOP') || act.includes('LOSS')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">🛡️ 손절 방어</span>`;
  }
  if (act.includes('HOLD') || act.includes('WATCH')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-slate-700/60 text-slate-300 border border-slate-600">🛡️ 관망/유지</span>`;
  }
  if (act.includes('FAIL') || act.includes('ERROR')) {
    return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">❌ 실패</span>`;
  }
  return `<span class="px-2 py-0.5 rounded text-xs font-bold bg-slate-800 text-slate-400 border border-slate-700">${escapeHtml(act || '-')}</span>`;
}

export function formatReason(r) {
  if (!r) return '-';
  return String(r)
    .replace(/AI_EMERGENCY_EXIT/gi, '🚨 AI 긴급 비상탈출')
    .replace(/AI_TIGHTENED_STOP/gi, '🤖🛡️ AI 손절선 상향 대응')
    .replace(/AI_EXIT/gi, '🤖 AI 청산')
    .replace(/AI_STOP/gi, '🤖 AI 방어 손절')
    .replace(/EMERGENCY_EXIT/gi, '🚨 긴급 비상탈출')
    .replace(/TIGHTENED_STOP/gi, '🛡️ 손절선 상향 방어')
    .replace(/TIGHTEN_STOP/gi, '🛡️ 손절선 상향 방어')
    .replace(/RUNNER_HOLD/gi, '🏃 추세 추종 홀딩')
    .replace(/NEW_LISTING_EARLY_EXIT/gi, '⚡ 신규상장 조기탈출 (30분)')
    .replace(/NEW_LISTING_TIME_STOP/gi, '⏳ 신규상장 타임스탑 (60분)')
    .replace(/SWING_TREND_STOP/gi, '🌊 스윙 추세 이탈')
    .replace(/MOMENTUM_EARLY_EXIT/gi, '⚡ 모멘텀 조기 본전탈출')
    .replace(/MOMENTUM_EXIT/gi, '⚡ 모멘텀 조기 탈출')
    .replace(/TIME_STOP/gi, '⏳ 타임스탑 (횡보 청산)')
    .replace(/TRAILING_STOP_PARTIAL/gi, '🚀 트레일링 분할익절')
    .replace(/TRAILING_STOP/gi, '🚀 가속 트레일링 익절')
    .replace(/PARTIAL_TP_1/gi, '🎯 1차 분할익절 (+2.5%)')
    .replace(/PARTIAL_TP_2/gi, '🎯 2차 분할익절 (+5.0%)')
    .replace(/PARTIAL_TP/gi, '🎯 1차 분할익절')
    .replace(/TAKE_PROFIT/gi, '🎯 목표가 전량익절')
    .replace(/PROFIT_TAKE/gi, '🎯 목표가 전량익절')
    .replace(/HARD_STOP/gi, '🛡️ 비상 하드스탑 손절')
    .replace(/STOP_LOSS/gi, '🛡️ 손절매 방어')
    .replace(/PANIC_SELL/gi, '🚨 긴급 전량매도')
    .replace(/MANUAL_EXIT/gi, '👤 수동 청산')
    .replace(/MANUAL/gi, '👤 수동 제어')
    .replace(/REGIME_FILTER/gi, '🛑 시장 급락 방어 청산')
    .replace(/REGIME_CRASH/gi, '🚨 BTC 급락 경보 청산')
    .replace(/MOMENTUM_BREAKOUT/gi, '💥 모멘텀 돌파')
    .replace(/NEW_LISTING/gi, '🆕 신규상장 단타')
    .replace(/MOMENTUM_PULLBACK/gi, '🌊 눌림목 반등')
    .replace(/VOLATILITY_BREAKOUT/gi, '💥 변동성 돌파')
    .replace(/EARLY_BREAKOUT/gi, '🌱 초기 돌파')
    .replace(/CONFIRMED_BREAKOUT/gi, '📈 확인형 돌파')
    .replace(/ORDERBOOK_IMBALANCE/gi, '📊 호가 불균형')
    .replace(/MARKET_COOLDOWN/gi, '⏳ 재진입 쿨다운')
    .replace(/DAILY_LOSS_LIMIT/gi, '🛑 일일 손실 한도 도달')
    .replace(/CIRCUIT_BREAKER/gi, '⚡ 서킷 브레이커')
    .replace(/KILL_SWITCH/gi, '🛑 킬스위치 활성화')
    .replace(/MAX_POSITIONS_REACHED/gi, '⚠️ 최대 포지션 도달')
    .replace(/MAX_POSITIONS/gi, '⚠️ 최대 포지션 도달')
    .replace(/MAX_POSITION/gi, '⚠️ 최대 포지션 도달')
    .replace(/INSUFFICIENT_BALANCE/gi, '💰 잔고 부족')
    .replace(/LOW_ALPHA_SCORE/gi, '📉 알파 점수 미달')
    .replace(/DISPARITY_OVERHEAT/gi, '🌡️ 이격도 과열')
    .replace(/REGIME_BEAR/gi, '🐻 약세장 진입 제한')
    .replace(/BTC_REGIME_RISK_OFF/gi, '🛑 BTC 약세 리스크 오프')
    .replace(/BTC_CRASH/gi, '🚨 BTC 급락 경보')
    .replace(/FEED_UNHEALTHY/gi, '📡 시세 수신 지연')
    .replace(/DATA_UNAVAILABLE/gi, '📡 데이터 수신 불가')
    .replace(/RECONCILIATION_PENDING/gi, '🔄 체결 대사 진행 중')
    .replace(/RECONCILIATION_SYNC/gi, '🔄 체결 대사 동기화')
    .replace(/UNKNOWN/gi, '❓ 상태 불명')
    .replace(/\bFAILED\b/gi, '❌ 실패')
    .replace(/\bFAIL\b/gi, '❌ 실패')
    .replace(/\bERROR\b/gi, '⚠️ 오류')
    .replace(/\bBUY\b/gi, '📈 매수')
    .replace(/\bBID\b/gi, '📈 매수')
    .replace(/\bSELL\b/gi, '📉 매도')
    .replace(/\bASK\b/gi, '📉 매도');
}

export function formatOrderStatusBadge(status) {
  if (!status) return '<span class="text-slate-500">-</span>';
  const s = String(status).toUpperCase();
  if (s === 'FILLED') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 whitespace-nowrap">체결 완료 상태 보고</span>';
  }
  if (s === 'RECONCILIATION_PENDING') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">🔄 체결 대사중</span>';
  }
  if (s === 'RECONCILED') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 whitespace-nowrap">✅ 대사 완료</span>';
  }
  if (s === 'PARTIALLY_FILLED') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">🟡 부분 체결 관측</span>';
  }
  if (s === 'OPEN' || s === 'WAIT' || s === 'ACK' || s === 'ACKNOWLEDGED' || s === 'PENDING' || s === 'SUBMITTED') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-blue-500/20 text-blue-300 border border-blue-500/40 whitespace-nowrap">⏳ 접수/대기</span>';
  }
  if (s === 'CANCELLED' || s === 'CANCELED' || s === 'CANCEL') {
    return '<span class="px-2 py-0.5 rounded text-xs font-semibold bg-slate-800 text-slate-400 border border-slate-700 whitespace-nowrap">❌ 취소 완료</span>';
  }
  if (s === 'REJECTED') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40 whitespace-nowrap">🛑 주문 거절</span>';
  }
  if (s === 'FAILED' || s === 'FAIL' || s === 'ERROR') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40 whitespace-nowrap">❌ 주문 실패</span>';
  }
  if (s === 'UNKNOWN') {
    return '<span class="px-2 py-0.5 rounded text-xs font-medium bg-purple-500/20 text-purple-300 border border-purple-500/40 whitespace-nowrap">❓ 확인 필요</span>';
  }
  return `<span class="px-2 py-0.5 rounded text-xs font-medium bg-slate-800 text-slate-300 border border-slate-700 whitespace-nowrap">${escapeHtml(status)}</span>`;
}

export function formatTradeSideBadge(side, isWin, pnlKrw) {
  if (!side) return '<span class="px-2 py-0.5 rounded text-xs font-semibold bg-slate-800 text-slate-300">매도</span>';
  const s = String(side).toUpperCase();
  if (s === 'BID' || s === 'BUY' || s === '매수') {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 whitespace-nowrap">매수</span>';
  }
  if (s.includes('AI_EMERGENCY') || s.includes('EMERGENCY')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-600 text-white whitespace-nowrap">🚨 AI비상탈출</span>';
  }
  if (s.includes('AI_TIGHTENED') || s.includes('TIGHTEN')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">🛡️ AI손절상향</span>';
  }
  if (s.includes('NEW_LISTING_EARLY_EXIT') || s.includes('신규상장 조기')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">신규상장조기탈출</span>';
  }
  if (s.includes('NEW_LISTING_TIME_STOP') || s.includes('신규상장 타임스탑')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">신규상장타임스탑</span>';
  }
  if (s.includes('SWING_TREND_STOP') || s.includes('스윙 추세')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 whitespace-nowrap">스윙추세이탈</span>';
  }
  if (s.includes('TIME_STOP') || s.includes('타임스탑')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap">타임스탑</span>';
  }
  if (s.includes('MOMENTUM') || s.includes('모멘텀')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 whitespace-nowrap">모멘텀탈출</span>';
  }
  if (s.includes('TRAILING') || s.includes('트레일링')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-indigo-500/20 text-indigo-300 border border-indigo-500/40 whitespace-nowrap">트레일링</span>';
  }
  if (s.includes('TP') || s.includes('PARTIAL') || s.includes('익절')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-blue-500/20 text-blue-300 border border-blue-500/40 whitespace-nowrap">분할익절</span>';
  }
  if (s.includes('PANIC') || s.includes('긴급')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-600 text-white whitespace-nowrap">긴급매도</span>';
  }
  if (s.includes('손절') || s.includes('STOP_LOSS') || s.includes('HARD_STOP') || s.includes('웹소켓 손절')) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40 whitespace-nowrap">손절</span>';
  }
  if (pnlKrw !== undefined && pnlKrw > 0) {
    return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 whitespace-nowrap">익절매도</span>';
  }
  return '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40 whitespace-nowrap">손절매도</span>';
}

export function formatStatusTime(value) {
  return Number.isFinite(value) && value > 0
    ? new Date(value * 1000).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', hour12: false })
    : '기록 없음';
}
