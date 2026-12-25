// AI Quant Trading Pro - Single Page Application Engine
import { escapeHtml, sanitizeHtml } from '/src/utils/sanitize.js';
import { formatFileSize, renderMarkdown } from '/src/utils/markdown.js';
import {
  formatKrw,
  formatPct,
  formatSignedKrw,
  formatPrice,
  formatOrderTime,
  parseTimestampToMs,
  isWithinLast24Hours,
  renderFactorChips,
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

(function () {
  'use strict';

  // State Management
  const state = {
    currentTab: 'all',
    activeExchange: 'upbit',
    enabledExchanges: ['upbit'],
    defaultExchange: 'upbit',
    customPort: window.location.port || '7979',
    autoRefreshInterval: 5000,
    timerId: null,
    isFetching: false,
    selectedCoin: null,
    lastData: null,
    lastStatusReceivedAt: null,
    lastStatusReceivedMono: null,
    statusDisplaySignature: null,
    statusRequestFailed: false,
    alertRequestId: 0,
    lastAlertFetchedAt: 0,
    updatePollingCadence: null,
    countdown: 5,
    countdownTimer: null,
    candidateFilter: '',
    journalFilter: '',
    decisionFilter: 'ALL',
    alertLevelFilter: 'ALL',
    alertKeyword: '',
    cachedAlerts: [],
    pendingAction: null,
    // 일일 퀀트/외부 시장 보고서 상태
    currentView: 'dashboard',
    currentReportType: 'quant',
    reportList: [],
    currentReportDate: '',
    currentReportData: null,
    isReportLoading: false,
    // 24h 종목 분석 보고서 상태
    analysis24hList: [],
    currentAnalysis24hTarget: '',
    currentAnalysis24hData: null,
    isAnalysis24hLoading: false,
    // 전략 진단 분석 뷰 상태
    analyticsDays: 14,
    isAnalyticsLoading: false,
    analyticsCache: {},
    analyticsRenderedKey: '',
    // 전략 프리셋 및 설정 변경 이력 상태
    configPresets: [],
    configHistory: []
  };

  // API Helper
  function getApiBaseUrl() {
    if (window.location.port) {
      return '';
    }
    return 'http://127.0.0.1:7979';
  }

  // Formatters (/src/modules/formatters.js 공용 사용)

  const exchangeNames = { combined: '통합', upbit: '업비트' };

  function isStatusObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }

  // 독립 봇 응답은 기존 서버 타이틀로 출처를 확인한다. 통합 응답에는 거래소 간 대체를 허용하지 않는다.
  function getDirectStatusExchange(data) {
    if (!isStatusObject(data)) return null;
    if (data.title === 'Upbit Trading Core API') return 'upbit';
    return null;
  }

  function selectDashboardStatus(data, exchange) {
    if (!isStatusObject(data)) return null;
    const direct = getDirectStatusExchange(data);
    const snapshot = direct ? (direct === exchange ? data : null) : data[exchange];
    if (!isStatusObject(snapshot) || !Array.isArray(snapshot.positions) ||
        !Array.isArray(snapshot.recent_orders) || !Number.isFinite(snapshot.total_equity)) return null;
    if (snapshot.exchange && snapshot.exchange !== exchange) return null;
    return snapshot;
  }

  // 온라인 플래그는 게이트웨이의 보고값이다. 응답 성공만으로 봇 상태의 신선도를 판정하지 않는다.
  function isExchangeStatusAvailable(snapshot, direct = false) {
    return snapshot !== null && (direct || snapshot.online === true) &&
      !['OFFLINE', 'UPDATING', 'DISABLED'].includes(snapshot.status) &&
      !(Array.isArray(snapshot.safety?.entry_block_reasons) &&
        snapshot.safety.entry_block_reasons.includes('대시보드 상태 초기화 대기'));
  }

  // 응답 기준 시계에 브라우저 단조 시계의 경과를 더해 기기 시각 차이와 백그라운드 정체를 구분한다.
  function getStatusReferenceTime(data) {
    if (!Number.isFinite(data?.status_served_at) || state.lastStatusReceivedMono === null) return null;
    return data.status_served_at + Math.max(0, performance.now() - state.lastStatusReceivedMono) / 1000;
  }

  function classifyExchangeStatus(snapshot, direct, now, aggregateAt) {
    const observation = snapshot?.status_observation;
    const lookupAt = direct ? snapshot?.status_served_at : observation?.last_success_at;
    const generatedAt = snapshot?.status_snapshot_generated_at;
    const available = isExchangeStatusAvailable(snapshot, direct);
    const age = value => Number.isFinite(now) && Number.isFinite(value) ? now - value : null;
    const lookupAge = age(direct ? generatedAt : lookupAt);
    const stages = [lookupAge, age(generatedAt)];
    if (!direct) stages.push(age(aggregateAt));
    const source = observation?.source;

    // 캐시 표시 수명과 현재 상태 판정 수명을 분리한다. 캐시의 매수 판단은 즉시 보류한다.
    let quality = 'unknown';
    if (generatedAt === null || source === 'unavailable' || stages.some(value => value !== null && value >= 60) ||
        (!available && source !== 'gateway_cache')) {
      quality = 'unavailable';
    } else if (source === 'gateway_cache' || stages.some(value => value !== null && value >= 20)) {
      quality = 'stale';
    } else if ((direct || (source === 'bot_response' && observation.result === 'success')) &&
        stages.every(value => value !== null && value >= 0)) {
      quality = 'fresh';
    }
    return { quality, lookupAt, generatedAt, lookupAge, source, result: observation?.result, attemptAt: observation?.attempt_completed_at };
  }

  function getDashboardContext(data, exchange, now = getStatusReferenceTime(data)) {
    const direct = getDirectStatusExchange(data);
    const configured = direct ? [direct] : data?.enabled_exchanges;
    const active = Array.isArray(configured) && configured.length > 0 &&
      configured.every(ex => ex === 'bithumb' || ex === 'upbit') ? [...new Set(configured)] : [];
    const exchanges = exchange === 'combined' ? active : [exchange];
    const observations = {};
    const snapshots = Object.fromEntries(exchanges.map(ex => {
      const snapshot = selectDashboardStatus(data, ex);
      const status = classifyExchangeStatus(snapshot, direct === ex, now, data?.timestamp);
      observations[ex] = status;
      return [ex, status.quality === 'unavailable' ? null : snapshot];
    }));
    const available = Object.values(snapshots).filter(Boolean).length;
    return { snapshots, observations, available, total: exchanges.length, now, aggregateAt: data?.timestamp, direct };
  }

  function formatStatusTime(value) {
    return Number.isFinite(value) && value > 0
      ? new Date(value * 1000).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', hour12: false })
      : '기록 없음';
  }

  function formatPositionCheck(observation, now) {
    if (!Number.isFinite(now) || !Number.isInteger(observation?.position_count) ||
        !Number.isInteger(observation.observed_count) || observation.position_count < 0 ||
        observation.observed_count < 0 || observation.observed_count > observation.position_count) return '확인 불가';
    if (observation.position_count === 0) return '표시 대상 포지션 없음';
    if (!Number.isFinite(observation.last_check_at) || observation.last_check_at > now ||
        !Number.isFinite(observation.valid_until) || observation.valid_until <= now ||
        observation.observed_count === 0) return '최근 검사 확인 불가';
    return `최근 손절 검사 ${observation.observed_count}/${observation.position_count} · ${formatStatusTime(observation.last_check_at)}`;
  }

  function getStatusDisplaySignature(context) {
    return JSON.stringify(Object.entries(context.observations).map(([ex, status]) => [
      ex, status.quality, status.quality === 'fresh'
        ? formatPositionCheck(context.snapshots[ex]?.position_check_observation, context.now) : null,
    ]));
  }

  function renderStatusOverview(context, showValues) {
    const conn = document.getElementById('connection-status');
    const banner = document.getElementById('dashboard-data-status');
    const values = document.getElementById('dashboard-snapshot');
    if (values) values.classList.toggle('hidden', !showValues);
    if (conn) {
      conn.textContent = state.statusRequestFailed ? '상태 조회 실패' :
        (state.lastStatusReceivedAt ? '대시보드 응답 수신' : '대시보드 응답 대기');
      conn.classList.toggle('text-rose-400', state.statusRequestFailed);
    }
    if (!banner) return;
    const scope = exchangeNames[state.activeExchange];
    const parts = [scope];
    if (state.statusRequestFailed) {
      parts.push(showValues ? '조회 실패 · 마지막 화면 정보 · 현재 안전 상태 확인 불가' : '조회 실패 · 표시할 데이터 없음');
    } else if (!state.lastStatusReceivedAt) {
      parts.push('상태 수신 대기');
    } else if (context.total === 0) {
      parts.push('활성 거래소 구성 확인 불가');
    } else if (!showValues) {
      parts.push('선택 화면의 상태 데이터 조회 불가');
    } else if (context.available < context.total || Object.values(context.observations).some(item => item.quality !== 'fresh')) {
      parts.push('일부 또는 전체 상태를 확인할 수 없음 · 이전 값이나 누락이 포함될 수 있음');
    } else {
      parts.push('최근 상태 확인');
    }
    const details = document.getElementById('dashboard-source-details');
    if (details) {
      const qualityLabels = { fresh: '최근 상태 확인', stale: '이전 데이터', unavailable: '조회 불가', unknown: '신선도 확인 불가' };
      const lines = Object.entries(context.observations).filter(() => state.lastStatusReceivedAt).map(([ex, item]) => {
        const label = state.statusRequestFailed && item.quality === 'fresh' ? '이전 화면 정보' : qualityLabels[item.quality];
        const failure = item.result === 'failure' ? ` · 최근 조회 실패 ${formatStatusTime(item.attemptAt)}` : '';
        const path = item.source === 'gateway_cache' ? `${failure} · 캐시 사용` : failure;
        const received = context.direct ? '' : ` · 마지막 정상 조회 ${formatStatusTime(item.lookupAt)}`;
        const elapsed = Number.isFinite(item.lookupAge) && item.lookupAge >= 0 ? ` (${Math.floor(item.lookupAge)}초 전)` : '';
        return context.direct
          ? `${exchangeNames[ex]} ${label} · 봇 상태 생성 ${formatStatusTime(item.generatedAt)}${elapsed}`
          : `${exchangeNames[ex]} ${label}${path}${received}${elapsed} · 봇 상태 생성 ${formatStatusTime(item.generatedAt)}`;
      });
      if (!context.direct && Number.isFinite(context.aggregateAt)) {
        lines.push(`게이트웨이 집계 ${formatStatusTime(context.aggregateAt)} (한국 시간)`);
      } else if (state.lastStatusReceivedAt) {
        lines.push(`브라우저 응답 수신 ${formatStatusTime(state.lastStatusReceivedAt / 1000)} (한국 시간)`);
      }
      details.textContent = lines.join('\n');
    }
    const message = parts.join(' · ');
    if (banner.textContent !== message) banner.textContent = message;
    const equityWarning = document.getElementById('equity_scope_warning');
    if (equityWarning) {
      const incomplete = state.activeExchange === 'combined' && (state.statusRequestFailed ||
        context.total === 0 || context.available < context.total ||
        Object.values(context.observations).some(item => item.quality !== 'fresh'));
      equityWarning.classList.toggle('hidden', !incomplete);
      equityWarning.textContent = incomplete ? '일부 거래소의 이전 값이나 누락이 포함될 수 있습니다. 거래소별 상태를 확인하세요.' : '';
    }
  }

  async function fetchStatus() {
    if (state.isFetching) return;
    state.isFetching = true;
    const controller = new AbortController();
    // 백그라운드 수집 전에 두 내부 API를 순차 조회하는 게이트웨이 경로도 고려한다.
    const timeout = setTimeout(() => controller.abort(), 15000);
    const previousData = state.lastData;
    const previousReceivedAt = state.lastStatusReceivedAt;
    const previousReceivedMono = state.lastStatusReceivedMono;
    try {
      const reqHeaders = { 'Accept': 'application/json' };
      const savedToken = window.sessionStorage.getItem('dashboardActionToken');
      if (savedToken) reqHeaders['X-Dashboard-Action-Token'] = savedToken;
      let res = await fetch(`${getApiBaseUrl()}/api/status`, {
        headers: reqHeaders,
        signal: controller.signal,
        cache: 'no-store',
      });
      if (res.status === 401 && !state._authPromptDismissed) {
        const entered = window.prompt('원격 대시보드 API 인증 토큰(DASHBOARD_ACTION_TOKEN)을 입력하세요:');
        if (entered && entered.trim()) {
          window.sessionStorage.setItem('dashboardActionToken', entered.trim());
          reqHeaders['X-Dashboard-Action-Token'] = entered.trim();
          res = await fetch(`${getApiBaseUrl()}/api/status`, {
            headers: reqHeaders,
            signal: controller.signal,
            cache: 'no-store',
          });
        } else {
          state._authPromptDismissed = true;
        }
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (!isStatusObject(data) || (!getDirectStatusExchange(data) &&
          !['combined', 'bithumb', 'upbit'].some(ex => Object.hasOwn(data, ex)))) {
        throw new Error('상태 응답 형식 오류');
      }
      state.lastData = data;
      state.lastStatusReceivedAt = Date.now();
      state.lastStatusReceivedMono = performance.now();
      state.statusRequestFailed = false;
      renderDashboard(data);
      const nowMs = Date.now();
      if (nowMs - state.lastAlertFetchedAt >= 15000) {
        state.lastAlertFetchedAt = nowMs;
        fetchAlertLogs();
      }
      state.countdown = 5;
    } catch (err) {
      // 복구는 새 응답을 화면에 반영한 뒤에만 인정한다.
      console.warn('대시보드 상태 조회 또는 표시 실패:', err);
      state.lastData = previousData;
      state.lastStatusReceivedAt = previousReceivedAt;
      state.lastStatusReceivedMono = previousReceivedMono;
      state.statusRequestFailed = true;
      try {
        renderDashboard(previousData);
      } catch (renderError) {
        renderStatusOverview(getDashboardContext(null, state.activeExchange), false);
        console.warn('이전 대시보드 정보 표시 실패:', renderError);
      }
    } finally {
      clearTimeout(timeout);
      state.isFetching = false;
    }
  }

  // 비정상 운영 로그의 구성요소 표시명에서 불필요한 [upbit]·업비트 접두어를 제거한다.
  function formatAlertSource(rawSource) {
    let source = String(rawSource || '').trim();
    source = source.replace(/\[upbit\]\s*/gi, '').trim();
    source = source.replace(/^업비트\s+/, '').trim();
    return source || '-';
  }

  // 비정상 운영 로그 내용에서 일시 컬럼과 중복되는 선두 시각과 [upbit] 태그를 제거한다.
  // 워치독·대시보드 등 예외 출처는 내용 앞에 태그를 붙여 구분한다.
  function formatAlertMessage(rawMsg, rawSource = '') {
    let msg = String(rawMsg || '').trim();
    msg = msg.replace(/^\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\]?\s*/, '');
    msg = msg.replace(/\[upbit\]\s*/gi, '');
    msg = msg.replace(/\s{2,}/g, ' ').trim();
    const text = msg || '-';
    const source = rawSource ? formatAlertSource(rawSource) : '';
    if (source && source !== '-' && source !== '봇') {
      const tag = source === '통합 대시보드' ? '대시보드' : source;
      return `[${tag}] ${text}`;
    }
    return text;
  }

  // 비정상 로그 원문에서 사건 유형(Incident Headline)을 정규화하여 추출
  function extractIncidentHeadline(rawMsg) {
    let msg = String(rawMsg || '').trim();
    // 1. 타임스탬프 및 밀리초 제거 (예: [2026-09-09 14:12:09,161] 또는 2026-09-09 14:12:09,161)
    msg = msg.replace(/^\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\]?\s*/, '');
    // 2. 로그 레벨 제거 [WARNING], [ERROR], [CRITICAL], [INFO]
    msg = msg.replace(/^\[(WARNING|ERROR|CRITICAL|INFO)\]\s*/i, '');
    // 3. 소스 파일, 라인 번호 및 [upbit] 태그 제거 (예: [trading_orchestrator.py:50], [upbit])
    msg = msg.replace(/^\[[\w\.-]+:\d+\]\s*/, '');
    msg = msg.replace(/\[upbit\]\s*/gi, '');
    // 4. 선두 이모지 및 특수기호 제거 (⚠️, ⚡, 🛑, 🚨, 🔔 등)
    msg = msg.replace(/^[\u26a0\ufe0f\u26a1\ud83d\uded1\ud83d\udea8\ud83d\udd14\s]+/, '');
    // 5. 종목 코드 태그 제거 (예: [KRW-EDGEX], [KRW-BTC] 등) -> 종목이 달라도 같은 유형 사건으로 통합
    msg = msg.replace(/^\[KRW-[A-Z0-9]+\]\s*/i, '');

    // 6. 대표 패턴별 간결하고 직관적인 사건 제목 매핑
    if (/full_cycle.*목표 초과/i.test(msg) || /사이클.*지연/i.test(msg)) {
      return '사이클 지연 (full_cycle 초과)';
    }
    if (/Gemini.*분석 장애/i.test(msg)) {
      const m = msg.match(/Gemini.*?장애\(([^)]+)\)/i);
      return m ? `Gemini 분석 장애 (${m[1]})` : 'Gemini 분석 장애';
    }
    if (/슬리피지 편차 감지/i.test(msg)) {
      return '슬리피지 편차 감지';
    }
    if (/API \[\d+\].*일시 오류/i.test(msg)) {
      const m = msg.match(/API \[(\d+)\]\s*([^\s]+)/i);
      return m ? `API ${m[1]} 일시 오류 (${m[2]})` : 'API 일시 오류';
    }
    if (/Private WebSocket/i.test(msg)) {
      return 'Private WebSocket 오류';
    }
    if (/실시간.*손절 발동/i.test(msg)) {
      return '실시간 손절 발동';
    }
    if (/연속.*손절/i.test(msg)) {
      return '연속 손절 쿨다운 발동';
    }
    if (/구글 시트.*실패/i.test(msg)) {
      return '구글 시트 연동 실패';
    }
    if (/소켓 연결/i.test(msg)) {
      return '소켓 연결 이상';
    }
    if (/포트.*바인딩 실패/i.test(msg)) {
      return '포트 바인딩 실패';
    }
    if (/REST 체결 데이터가 모순/i.test(msg)) {
      return 'REST 체결 데이터 모순 감지';
    }
    if (/수동 관리 격리 종목/i.test(msg)) {
      return '수동 관리 종목 주문 차단';
    }

    // fallback: 구두점 또는 개행 이전의 첫 문맥 추출 (최대 35자)
    const firstSentence = msg.split(/[.:\n]/)[0].trim();
    if (!firstSentence) return '기타 비정상 로그';
    return firstSentence.length > 35 ? `${firstSentence.slice(0, 32)}...` : firstSentence;
  }

  function filterAlertItems(alerts, levelFilter, keyword) {
    const list = Array.isArray(alerts) ? alerts : [];
    const lvl = String(levelFilter || 'ALL').toUpperCase();
    const kw = String(keyword || '').trim().toLowerCase();
    return list.filter((item) => {
      const itemLvl = String((item && item.level) || '').toUpperCase();
      if (lvl === 'ERROR' && itemLvl !== 'ERROR' && itemLvl !== 'CRITICAL') return false;
      if (lvl === 'WARNING' && itemLvl !== 'WARNING') return false;
      if (kw) {
        const hay = `${item.source || ''} ${item.level || ''} ${item.message || ''}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }

  function applyAlertFiltersAndRender() {
    const filtered = filterAlertItems(state.cachedAlerts, state.alertLevelFilter, state.alertKeyword);
    renderAlertLogs(filtered);
    const countEl = document.getElementById('alerts_count');
    if (countEl) {
      countEl.textContent = filtered.length === state.cachedAlerts.length
        ? `${filtered.length}건`
        : `${filtered.length}/${state.cachedAlerts.length}건`;
    }
  }

  // WARNING, ERROR, CRITICAL 로그 전용 조회. 로그 원문은 반드시 textContent로 렌더링한다.
  async function fetchAlertLogs() {
    const tbody = document.getElementById('alerts_tbody');
    const countEl = document.getElementById('alerts_count');
    if (!tbody) return;

    const requestId = ++state.alertRequestId;
    // 활성 거래소 탭에 맞춰 로그 범위를 서버에서 제한한다.
    const exchange = ['combined', 'bithumb', 'upbit'].includes(state.activeExchange)
        ? state.activeExchange
      : 'combined';
    try {
      const res = await fetch(`${getApiBaseUrl()}/api/alerts?exchange=${encodeURIComponent(exchange)}`, {
        headers: { 'Accept': 'application/json' }
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (requestId !== state.alertRequestId || exchange !== state.activeExchange) return;
      const rawAlerts = Array.isArray(data.alerts) ? data.alerts : [];
      // 최근 24시간 이내 로그만 선별 필터링
      state.cachedAlerts = rawAlerts.filter(a => !a.timestamp || isWithinLast24Hours(a.timestamp));
      applyAlertFiltersAndRender();
    } catch (err) {
      if (requestId !== state.alertRequestId || exchange !== state.activeExchange) return;
      tbody.replaceChildren();
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 3;
      cell.className = 'p-4 text-center text-rose-400';
      cell.textContent = `비정상 로그 조회 실패: ${err.message}`;
      row.appendChild(cell);
      tbody.appendChild(row);
      if (countEl) countEl.textContent = '조회 실패';
    }
  }

  // 서버 로그는 외부 입력으로 취급해 HTML 삽입 없이 셀/카드 단위로 안전하게 표시한다.
  function renderAlertLogs(alerts) {
    const tbody = document.getElementById('alerts_tbody');
    const cardsContainer = document.getElementById('alerts_cards');
    if (!tbody && !cardsContainer) return;
    if (tbody) tbody.replaceChildren();
    if (cardsContainer) cardsContainer.replaceChildren();

    if (!alerts || alerts.length === 0) {
      if (tbody) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.colSpan = 3;
        cell.className = 'p-4 text-center text-emerald-400';
        cell.textContent = '최근 24시간 내 WARNING 이상 비정상 로그가 없습니다.';
        row.appendChild(cell);
        tbody.appendChild(row);
      }
      if (cardsContainer) {
        const emptyCard = document.createElement('div');
        emptyCard.className = 'p-4 text-center text-emerald-400 text-xs rounded-xl border border-slate-800 bg-slate-900/40';
        emptyCard.textContent = '최근 24시간 내 WARNING 이상 비정상 로그가 없습니다.';
        cardsContainer.appendChild(emptyCard);
      }
      renderAlertIncidentSummary(alerts || []);
      return;
    }

    alerts.forEach(alert => {
      const level = String(alert.level || '').toUpperCase();
      const levelClass = level === 'WARNING' ? 'text-amber-300' : 'text-rose-400';
      const displayMessage = formatAlertMessage(alert.message, alert.source);
      if (tbody) {
        const row = document.createElement('tr');
        row.className = 'hover:bg-slate-800/30 border-b border-slate-800/60';
        const cells = [
          { value: alert.timestamp || '-', className: 'p-2.5 whitespace-nowrap text-slate-400 font-mono' },
          { value: level || '-', className: `p-2.5 whitespace-nowrap font-bold ${levelClass}` },
          { value: displayMessage, className: 'p-2.5 text-slate-300 break-all whitespace-pre-wrap' }
        ];
        cells.forEach(({ value, className }) => {
          const cell = document.createElement('td');
          cell.className = className;
          cell.textContent = String(value);
          row.appendChild(cell);
        });
        tbody.appendChild(row);
      }
      if (cardsContainer) {
        const card = document.createElement('div');
        card.className = 'rounded-xl border border-slate-800 bg-slate-900/50 p-3 space-y-1.5 text-xs';
        const top = document.createElement('div');
        top.className = 'flex items-center justify-between gap-2';
        const lvlEl = document.createElement('span');
        lvlEl.className = `font-bold ${levelClass}`;
        lvlEl.textContent = level || '-';
        const tsEl = document.createElement('span');
        tsEl.className = 'text-[11px] font-mono text-slate-400';
        tsEl.textContent = String(alert.timestamp || '-');
        top.append(lvlEl, tsEl);

        const msgEl = document.createElement('div');
        msgEl.className = 'text-[11px] text-slate-300 break-all whitespace-pre-wrap';
        msgEl.textContent = displayMessage;

        card.append(top, msgEl);
        cardsContainer.appendChild(card);
      }
    });
    renderAlertIncidentSummary(alerts);
  }

  // 같은 종류의 경고를 사건 단위로 묶어 운영자가 원문을 모두 읽기 전에 우선순위를 파악하게 한다.
  // 원문 메시지는 이 함수에서도 HTML로 삽입하지 않아 로그 기반 스크립트 실행을 차단한다.
  function renderAlertIncidentSummary(alerts) {
    const container = document.getElementById('alert_incident_summary');
    if (!container) return;
    container.replaceChildren();

    if (!alerts || alerts.length === 0) {
      const empty = document.createElement('span');
      empty.className = 'text-slate-500';
      empty.textContent = '최근 24시간 내 비정상 사건이 없습니다.';
      container.appendChild(empty);
      return;
    }

    const incidents = new Map();
    alerts.forEach(alert => {
      const source = alert && alert.source ? formatAlertSource(alert.source) : '알 수 없는 구성요소';
      const level = String(alert && alert.level || 'WARNING').toUpperCase();
      const headline = extractIncidentHeadline(alert && alert.message);
      const key = `${source}|${level}|${headline}`;
      const saved = incidents.get(key) || {
        source,
        level,
        headline,
        sampleMsg: formatAlertMessage(alert && alert.message, alert && alert.source),
        count: 0
      };
      saved.count += 1;
      incidents.set(key, saved);
    });

    [...incidents.values()]
      .sort((a, b) => b.count - a.count)
      .slice(0, 8)
      .forEach(incident => {
        const chip = document.createElement('span');
        const severe = incident.level === 'CRITICAL' || incident.level === 'ERROR';
        chip.className = severe
          ? 'px-2.5 py-1 rounded-lg border border-rose-500/40 bg-rose-500/10 text-rose-200 flex items-center gap-1.5'
          : 'px-2.5 py-1 rounded-lg border border-amber-500/40 bg-amber-500/10 text-amber-100 flex items-center gap-1.5';
        
        // 칩 텍스트: 기본 봇은 출처 표기를 생략하고, 워치독·대시보드 등 예외 출처만 접두어로 표시한다.
        const sourceTag = incident.source === '통합 대시보드' ? '대시보드' : incident.source;
        chip.textContent = (sourceTag && sourceTag !== '봇' && sourceTag !== '알 수 없는 구성요소')
          ? `${sourceTag} · ${incident.headline} (${incident.level} ${incident.count}건)`
          : `${incident.headline} (${incident.level} ${incident.count}건)`;
        chip.title = incident.sampleMsg || incident.headline;
        container.appendChild(chip);
      });
  }

  // 접속 불가와 안전 정보 누락은 봇이 실제 차단 중이라는 관측과 분리한다.
  function getDashboardSafety(snapshot, context, requestFailed) {
    const byExchange = Object.fromEntries(Object.entries(context.snapshots).map(([ex, item]) => {
      if (requestFailed || context.observations[ex]?.quality !== 'fresh') return [ex, {}];
      const safety = {
        ...(isStatusObject(item?.safety) ? item.safety : {}),
        positionCheckLabel: formatPositionCheck(item?.position_check_observation, context.now),
      };
      // 같은 거래소의 Gemini 차단 정보도 반영해 안전 카드와 API 카드가 모순되지 않게 한다.
      if (item.api_usage?.gemini?.entry_safety?.entry_blocked !== true) return [ex, safety];
      const reasons = Array.isArray(safety.entry_block_reasons) ? safety.entry_block_reasons : [];
      return [ex, { ...safety, entry_ready: false, entry_block_reasons: [...reasons, 'Gemini 신규 매수 차단'] }];
    }));
    const details = Object.values(byExchange);
    const allReported = details.length > 0 && details.every(item => typeof item.entry_ready === 'boolean');
    const source = details.length === 1 ? details[0] : snapshot.safety || {};
    return {
      ...source,
      by_exchange: byExchange,
      entry_ready: allReported ? details.every(item => item.entry_ready === true) : undefined,
      entry_block_reasons: allReported ? Object.entries(byExchange).flatMap(([ex, item]) => {
        if (item.entry_ready !== false || !Array.isArray(item.entry_block_reasons)) return [];
        return item.entry_block_reasons.filter(reason => typeof reason === 'string').map(reason =>
          details.length === 1 ? reason : `${exchangeNames[ex]}: ${reason}`);
      }) : [],
      entry_blocking_markets: allReported ? source.entry_blocking_markets : [],
      order_status_counts: requestFailed ? undefined : source.order_status_counts,
    };
  }

  function formatEntryStatus(ready) {
    if (ready === true) return { text: '신규 매수 가능', tone: 'ok' };
    if (ready === false) return { text: '신규 매수 차단', tone: 'bad' };
    return { text: '신규 매수 상태 확인 불가', tone: 'muted' };
  }

  // 서버가 전달한 안전 상태는 HTML로 삽입하지 않고 DOM 텍스트로만 표시한다.
  function renderSafetyPanel(safety) {
    const data = (safety && typeof safety === 'object') ? safety : {};
    const entry = formatEntryStatus(data.entry_ready);
    const badge = document.getElementById('entry_ready_badge');
    const summary = document.getElementById('safety_summary');
    const reasonsEl = document.getElementById('entry_block_reasons');
    const countsEl = document.getElementById('order_status_counts');

    if (badge) {
      badge.textContent = entry.tone === 'muted' ? entry.text : `응답 기준 · ${entry.text}`;
      const badgeColors = {
        ok: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40',
        bad: 'bg-rose-500/20 text-rose-300 border-rose-500/40',
        muted: 'bg-slate-700 text-slate-200 border-slate-600',
      };
      badge.className = `px-3 py-1 rounded-full text-xs font-bold border ${badgeColors[entry.tone]}`;
    }
    if (summary) summary.textContent = '포지션 보호는 거래소별 손절 검사 관측을 확인하세요.';
    if (reasonsEl) {
      reasonsEl.replaceChildren();
      const reasons = Array.isArray(data.entry_block_reasons) ? data.entry_block_reasons : [];
      (reasons.length ? reasons : [entry.tone === 'ok' ? '응답에 차단 사유 없음' : '차단 사유 확인 불가']).forEach(reason => {
        const item = document.createElement('li');
        item.textContent = `• ${String(reason)}`;
        item.className = entry.tone === 'ok' ? 'text-emerald-300' : 'text-amber-200';
        reasonsEl.appendChild(item);
      });
    }
    if (countsEl) {
      const counts = (data.order_status_counts && typeof data.order_status_counts === 'object') ? data.order_status_counts : {};
      // 저장 상태 코드는 그대로 두고, 사용자 화면에서만 한글 상태명으로 변환한다.
      const text = Object.entries(counts)
        .map(([status, count]) => `${formatOrderStatusDisplayLabel(status)} ${count}건`)
        .join(' · ');
      countsEl.textContent = text || (isStatusObject(data.order_status_counts) ? '집계된 주문 없음' : '주문 상태 집계 확인 불가');
    }

    const nlSlotEl = document.getElementById('new_listing_slot_status');
    if (nlSlotEl) {
      const used = Number(data.new_listing_slot_used || 0);
      const max = Number(data.new_listing_slot_max || 0);
      const enabled = data.new_listing_enabled === true;
      const enforcement = data.new_listing_enforcement === true;
      const modeLabel = !enabled
        ? '비활성'
        : (enforcement ? '차단 활성' : '관찰 모드(ENFORCEMENT=false)');
      nlSlotEl.textContent = typeof data.new_listing_enabled !== 'boolean' ? '슬롯 상태 확인 불가' :
        enabled ? `신규상장 슬롯 ${used}/${max} · ${modeLabel}` : '신규상장 경로 비활성';
    }

    // 통합 탭은 거래소별 안전 원인을 나란히 보여 주되, 개별 탭에서는 현재 거래소 하나만 표시한다.
    renderSafetyAlertBanner(data);
    renderExchangeSafetyDetails(data);
  }

  function formatReconciliationLabel(state, pendingCount, unknownCount) {
    const norm = String(state || 'PENDING').toUpperCase();
    const pending = Number(pendingCount || 0);
    const unknown = Number(unknownCount || 0);
    if (norm === 'READY' && pending === 0 && unknown === 0) {
      return { text: '완료(정상)', tone: 'ok' };
    }
    if (pending > 0 || unknown > 0) {
      const parts = [];
      if (pending > 0) parts.push(`대기 ${pending}건`);
      if (unknown > 0) parts.push(`미확인 ${unknown}건`);
      return { text: `주의(${parts.join(', ')})`, tone: 'warn' };
    }
    if (norm === 'READY') {
      return { text: '완료(정상)', tone: 'ok' };
    }
    if (norm === 'PENDING') return { text: '대사 대기', tone: 'warn' };
    return { text: '확인 불가', tone: 'muted' };
  }

  function formatPrivateWsLabel(privateWs) {
    const pws = (privateWs && typeof privateWs === 'object') ? privateWs : {};
    const status = String(pws.status || 'UNAVAILABLE').toUpperCase();
    const queueCnt = Number(pws.pending_order_events || 0);
    const queueSuffix = queueCnt > 0 ? ` · 대기 ${queueCnt}건` : '';
    if (status === 'CONNECTED') return { text: `연결됨${queueSuffix}`, tone: 'ok' };
    if (status === 'RECONNECTING') return { text: `재연결 중${queueSuffix}`, tone: 'warn' };
    if (status === 'DEGRADED') return { text: `일부 연결${queueSuffix}`, tone: 'warn' };
    if (status === 'DISABLED') return { text: '비활성', tone: 'muted' };
    if (status === 'UNAVAILABLE') return { text: '확인 불가', tone: 'muted' };
    if (status === 'OFFLINE' || status === 'STOPPED') return { text: '오프라인', tone: 'bad' };
    return { text: `미연결(${status})${queueSuffix}`, tone: 'bad' };
  }

  function formatPublicWsLabel(feed) {
    const f = (feed && typeof feed === 'object') ? feed : {};
    const status = String(f.status || 'DATA_UNAVAILABLE').toUpperCase();
    if (f.is_healthy === true || status === 'DATA_AVAILABLE') return { text: '정상 수신', tone: 'ok' };
    if (status === 'STALE' || status === 'PROCESSING_DELAY' || status === 'DEGRADED') return { text: `지연(${status})`, tone: 'warn' };
    if (status === 'OFFLINE') return { text: '오프라인', tone: 'bad' };
    if (status === 'DATA_UNAVAILABLE') return { text: '확인 불가', tone: 'muted' };
    return { text: `비정상(${status})`, tone: 'bad' };
  }

  function createSafetyChip(label, valueObj) {
    const chip = document.createElement('span');
    const toneMap = {
      ok: 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300',
      warn: 'border-amber-500/35 bg-amber-500/10 text-amber-200',
      bad: 'border-rose-500/35 bg-rose-500/10 text-rose-300',
      muted: 'border-slate-700 bg-slate-800/70 text-slate-400',
    };
    chip.className = `inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium ${toneMap[valueObj.tone] || toneMap.muted}`;
    chip.textContent = `${label}: ${valueObj.text}`;
    return chip;
  }

  function renderSafetyAlertBanner(safety) {
    const banner = document.getElementById('safety_alert_banner');
    if (!banner) return;
    const data = (safety && typeof safety === 'object') ? safety : {};
    const byExchange = (data.by_exchange && typeof data.by_exchange === 'object')
      ? data.by_exchange
      : { current: data };
    const warnings = [];
    const labels = { bithumb: '빗썸', upbit: '업비트', current: '현재 거래소' };

    Object.entries(byExchange).forEach(([exchange, item]) => {
      const exData = (item && typeof item === 'object') ? item : {};
      const exLabel = labels[exchange] || exchange;
      const recState = String(exData.reconciliation_state || '').toUpperCase();
      const pending = Number(exData.reconciliation_pending_count || 0);
      const unknown = Number(exData.unknown_orders_count || 0);
      const pws = (exData.private_ws && typeof exData.private_ws === 'object') ? exData.private_ws : {};
      const pwsStatus = String(pws.status || '').toUpperCase();
      const blockingMarkets = Array.isArray(exData.entry_blocking_markets) ? exData.entry_blocking_markets : [];

      if (recState && recState !== 'READY') {
        warnings.push(`${exLabel} REST 대사 대기(${recState})`);
      }
      if (pending > 0 || unknown > 0) {
        warnings.push(`${exLabel} 미해결 주문(대사 ${pending} · 확인불가 ${unknown})`);
      }
      if (pwsStatus && pwsStatus !== 'CONNECTED' && pwsStatus !== 'DISABLED' && pwsStatus !== 'UNAVAILABLE') {
        warnings.push(`${exLabel} Private WS ${pwsStatus}`);
      }
      if (blockingMarkets.length > 0) {
        warnings.push(`${exLabel} 매수 잠금 종목: ${blockingMarkets.slice(0, 5).join(', ')}`);
      }
    });

    if (warnings.length === 0) {
      banner.classList.add('hidden');
      banner.textContent = '';
      return;
    }
    banner.classList.remove('hidden');
    banner.textContent = `응답 기준 안전 관제 알림 · ${warnings.join(' | ')}`;
  }

  function renderExchangeSafetyDetails(safety) {
    const container = document.getElementById('safety_exchange_detail');
    if (!container) return;
    container.replaceChildren();

    const byExchange = safety && safety.by_exchange && typeof safety.by_exchange === 'object'
      ? safety.by_exchange
      : null;
    const details = byExchange || { current: safety || {} };
    const isMultiDetail = Object.keys(details).length > 1;
    container.classList.toggle('md:grid-cols-2', isMultiDetail);
    const labels = { bithumb: '🟡 빗썸', upbit: '🔵 업비트', current: '현재 거래소' };

    Object.entries(details).forEach(([exchange, item]) => {
      const data = (item && typeof item === 'object') ? item : {};
      const entry = formatEntryStatus(data.entry_ready);
      const feed = (data.feed && typeof data.feed === 'object') ? data.feed : {};
      const privateWs = (data.private_ws && typeof data.private_ws === 'object') ? data.private_ws : {};
      const reasons = Array.isArray(data.entry_block_reasons) ? data.entry_block_reasons : [];
      const blockingMarkets = Array.isArray(data.entry_blocking_markets) ? data.entry_blocking_markets : [];
      const recMetrics = (data.reconciliation_metrics && typeof data.reconciliation_metrics === 'object')
        ? data.reconciliation_metrics
        : {};

      const card = document.createElement('div');
      card.className = 'rounded-xl border border-slate-700 bg-slate-900/50 p-2.5';
      const title = document.createElement('div');
      title.className = 'font-semibold text-slate-100 text-xs';
      title.textContent = labels[exchange] || exchange;

      const chips = document.createElement('div');
      chips.className = 'flex flex-wrap gap-1.5 mt-1.5';
      chips.appendChild(createSafetyChip('응답 기준', entry));
      chips.appendChild(createSafetyChip('REST 대사', formatReconciliationLabel(
        data.reconciliation_state,
        data.reconciliation_pending_count,
        data.unknown_orders_count,
      )));
      chips.appendChild(createSafetyChip('Private WS', formatPrivateWsLabel(privateWs)));
      chips.appendChild(createSafetyChip('Public WS', formatPublicWsLabel(feed)));
      chips.appendChild(createSafetyChip('포지션 보호 관측', { text: data.positionCheckLabel || '확인 불가', tone: 'muted' }));

      const body = document.createElement('div');
      body.className = 'text-[11px] mt-1.5 text-slate-300';
      if (reasons.length) {
        body.textContent = reasons.slice(0, 2).join(' · ');
      } else if (recMetrics.last_suspend_reason) {
        body.textContent = `최근 대사 보류 이력: ${String(recMetrics.last_suspend_reason)}`;
      } else if (entry.tone !== 'ok') {
        body.textContent = '차단 사유 확인 불가';
      }

      const topWrap = document.createElement('div');
      topWrap.append(title, chips, body);

      if (blockingMarkets.length > 0) {
        const lockedEl = document.createElement('div');
        lockedEl.className = 'text-[11px] mt-1.5 text-amber-300 font-medium';
        lockedEl.textContent = `매수 잠금 종목: ${blockingMarkets.join(', ')}`;
        topWrap.appendChild(lockedEl);
      }
      card.appendChild(topWrap);

      if (!isMultiDetail && Object.keys(data).length > 0) {
        const metricsGrid = document.createElement('div');
        metricsGrid.className = 'grid grid-cols-2 gap-1.5 mt-2 pt-2 border-t border-slate-800/70 text-[11px]';

        const pubSub = Number(feed.subscribed_count || 0);
        const pubLat = (feed.latency_seconds !== null && feed.latency_seconds !== undefined)
          ? `${Number(feed.latency_seconds).toFixed(1)}s`
          : '-';
        const pubReconn = Number(feed.reconnect_count || 0);
        const pubQueue = Number(feed.callback_queue_depth || 0);
        const privReconn = Number(privateWs.reconnect_count || 0);
        const privPending = Number(privateWs.pending_order_events || 0);
        const recPending = Number(data.reconciliation_pending_count || 0);
        const recUnknown = Number(data.unknown_orders_count || 0);

        const metricItems = [
          ['시세 구독 / 지연', `${pubSub}종목 · ${pubLat}`],
          ['시세 재연결 / 큐', `${pubReconn}회 · ${pubQueue}건`],
          ['체결 WS 재연결 / 대기', `${privReconn}회 · ${privPending}건`],
          ['REST 미해결 / 미확인', `${recPending}건 · ${recUnknown}건`],
        ];
        metricItems.forEach(([labelText, valText]) => {
          const box = document.createElement('div');
          box.className = 'rounded-lg bg-slate-900/50 border border-slate-800/70 px-2 py-1 flex items-center justify-between gap-1.5';
          const lbl = document.createElement('span');
          lbl.className = 'text-slate-400';
          lbl.textContent = labelText;
          const val = document.createElement('span');
          val.className = 'text-slate-200 font-medium tabular-nums';
          val.textContent = valText;
          box.append(lbl, val);
          metricsGrid.appendChild(box);
        });
        card.appendChild(metricsGrid);
      }
      container.appendChild(card);
    });
  }

  // 거래소 Open API 잔여 쿼터 표시 (업비트 Remaining-Req, 빗썸 미제공 시 '-')
  function renderExchangeQuotaEl(el, data, secLimit = 10, minLimit = 600) {
    if (!el) return;
    data = data || {};
    const hasSec = data.remaining_sec !== null && data.remaining_sec !== undefined;
    const hasMin = data.remaining_min !== null && data.remaining_min !== undefined;
    const sec = hasSec ? `${data.remaining_sec}/${secLimit}` : '-';
    const min = hasMin ? `${data.remaining_min}/${minLimit}` : '-';
    el.innerText = `초당: ${sec} / 분당: ${min}`;
    if (hasSec && data.remaining_sec <= 2) {
      el.className = 'font-medium text-amber-400';
    } else if (hasSec) {
      el.className = 'font-medium text-emerald-400';
    } else {
      el.className = 'font-medium text-slate-400';
    }
  }

  // 거래소 Open API GET/POST 누적 (빗썸 등 잔여 쿼터 미제공 시 보조 관측)
  function renderExchangeMethodsEl(el, data) {
    if (!el) return;
    data = data || {};
    const getC = (data.by_method && data.by_method.GET) || 0;
    const postC = (data.by_method && data.by_method.POST) || 0;
    el.innerText = `GET ${getC.toLocaleString()} / POST ${postC.toLocaleString()}`;
  }

  // API 일일 사용량 & 쿼터 패널 렌더링
  function renderApiUsagePanel(apiUsage, activeExchange) {
    if (!apiUsage) return;

    // 날짜 표시
    const dateEl = document.getElementById('api_usage_date');
    const todayStr = (apiUsage.gemini && apiUsage.gemini.date) || 
                     (apiUsage.bithumb && apiUsage.bithumb.date) ||
                     (apiUsage.upbit && apiUsage.upbit.date) ||
                     (apiUsage.exchange && apiUsage.exchange.date) || '오늘';
    if (dateEl) {
      dateEl.innerText = `${todayStr} 기준`;
    }

    // 카드 표시/숨김은 syncExchangeVisibility()의 hidden 토글로 일원화한다.

    // 1. 빗썸 API
    let btData = apiUsage.bithumb;
    if (!btData && apiUsage.exchange && activeExchange === 'bithumb') {
      btData = apiUsage.exchange;
    }
    btData = btData || {};

    const btCallsEl = document.getElementById('bithumb_api_calls');
    if (btCallsEl) {
      btCallsEl.innerHTML = `${(btData.total_calls || 0).toLocaleString()}<span class="text-xs font-normal text-slate-400 ml-1">회</span>`;
    }
    renderExchangeMethodsEl(document.getElementById('bithumb_api_methods'), btData);
    const btErrorsEl = document.getElementById('bithumb_api_errors');
    if (btErrorsEl) {
      const errC = btData.errors || 0;
      const r429 = btData.rate_limited_429 || 0;
      btErrorsEl.innerText = `${errC} / 429: ${r429}회`;
      btErrorsEl.className = r429 > 0 ? 'font-medium text-rose-400' : 'font-medium text-slate-300';
    }
    const btBadgeEl = document.getElementById('bithumb_api_badge');
    if (btBadgeEl) {
      if ((btData.rate_limited_429 || 0) > 0) {
        btBadgeEl.innerText = '429 발생';
        btBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30';
      } else if ((btData.total_calls || 0) > 0) {
        btBadgeEl.innerText = '정상';
        btBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
      } else {
        btBadgeEl.innerText = '대기';
        btBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-slate-700 text-slate-400 border border-slate-600';
      }
    }
    const btLastEl = document.getElementById('bithumb_api_last');
    if (btLastEl) {
      btLastEl.innerText = btData.last_endpoint ? `${btData.last_endpoint} (${btData.last_status || '-'})` : '-';
    }

    // 2. 업비트 API
    let upData = apiUsage.upbit;
    if (!upData && apiUsage.exchange && activeExchange === 'upbit') {
      upData = apiUsage.exchange;
    }
    upData = upData || {};

    const upCallsEl = document.getElementById('upbit_api_calls');
    if (upCallsEl) {
      upCallsEl.innerHTML = `${(upData.total_calls || 0).toLocaleString()}<span class="text-xs font-normal text-slate-400 ml-1">회</span>`;
    }
    renderExchangeQuotaEl(document.getElementById('upbit_api_quota'), upData);
    const upErrorsEl = document.getElementById('upbit_api_errors');
    if (upErrorsEl) {
      const errC = upData.errors || 0;
      const r429 = upData.rate_limited_429 || 0;
      upErrorsEl.innerText = `${errC} / 429: ${r429}회`;
      upErrorsEl.className = r429 > 0 ? 'font-medium text-rose-400' : 'font-medium text-slate-300';
    }
    const upBadgeEl = document.getElementById('upbit_api_badge');
    if (upBadgeEl) {
      if ((upData.rate_limited_429 || 0) > 0) {
        upBadgeEl.innerText = '429 발생';
        upBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30';
      } else if ((upData.total_calls || 0) > 0) {
        upBadgeEl.innerText = '정상';
        upBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
      } else {
        upBadgeEl.innerText = '대기';
        upBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-slate-700 text-slate-400 border border-slate-600';
      }
    }
    const upLastEl = document.getElementById('upbit_api_last');
    if (upLastEl) {
      upLastEl.innerText = upData.last_endpoint ? `${upData.last_endpoint} (${upData.last_status || '-'})` : '-';
    }

    // 3. 빗썸·업비트 Gemini 카드는 같은 UI 계약으로 렌더링하되 원본 계측 데이터는 분리한다.
    let btGeminiData = apiUsage.gemini_bithumb || apiUsage.ai_provider_bithumb;
    if (!btGeminiData && activeExchange === 'bithumb') {
      btGeminiData = apiUsage.gemini;
    }
    let upGeminiData = apiUsage.gemini_upbit;
    if (!upGeminiData && activeExchange === 'upbit') {
      upGeminiData = apiUsage.gemini;
    }

    function renderAiProviderCard(prefix, gData, gradientClass) {
      gData = gData || {};
      const calls = gData.api_calls || 0;
      const success = gData.api_success !== undefined ? gData.api_success : calls;
      const errors = gData.http_errors || 0;
      const limit = gData.quota_limit || 1000;
      // 구글 콘솔(Google AI Studio) RPD와 정확히 맞추기 위해 성공한 유효 호출량을 기준으로 소진율 계산
      const pct = limit > 0 ? Math.round((success / limit) * 1000) / 10 : 0;

      const ratioEl = document.getElementById(`${prefix}_api_calls_ratio`);
      if (ratioEl) {
        if (errors > 0) {
          ratioEl.innerText = `${success.toLocaleString()} / ${limit.toLocaleString()}회 (성공, 총 ${calls.toLocaleString()}회)`;
        } else {
          ratioEl.innerText = `${success.toLocaleString()} / ${limit.toLocaleString()}회`;
        }
      }

      const barEl = document.getElementById(`${prefix}_quota_bar`);
      if (barEl) {
        const clampPct = Math.min(100, Math.max(0, pct));
        barEl.style.width = `${clampPct}%`;
        if (clampPct >= 90) {
          barEl.className = 'bg-rose-500 h-2 rounded-full transition-all duration-500';
        } else if (clampPct >= 70) {
          barEl.className = 'bg-amber-500 h-2 rounded-full transition-all duration-500';
        } else {
          barEl.className = `${gradientClass} h-2 rounded-full transition-all duration-500`;
        }
      }

      const badgeEl = document.getElementById(`${prefix}_api_badge`);
      if (badgeEl) {
        // 두 거래소 모두 Gemini 장애 시 쿼터보다 신규 BUY 차단 상태를 우선 표시한다.
        const entrySafety = gData.entry_safety || {};
        if (entrySafety.entry_blocked) {
          badgeEl.innerText = '신규 BUY 차단';
          badgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/30';

        } else if (pct >= 90) {
          badgeEl.innerText = `${pct}% 소진`;
          badgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/30';
        } else if (pct >= 70) {
          badgeEl.innerText = `${pct}% 소진`;
          badgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30';
        } else {
          badgeEl.innerText = `${pct}% 소진`;
          badgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-purple-500/20 text-purple-300 border border-purple-500/30';
        }
      }

      const cacheEl = document.getElementById(`${prefix}_api_cache`);
      if (cacheEl) cacheEl.innerText = `${(gData.cache_hits || 0).toLocaleString()}회`;

      const fallbackEl = document.getElementById(`${prefix}_api_fallback`);
      if (fallbackEl) {
        const fbCount = gData.local_fallback || 0;
        const r429 = gData.rate_limited || 0;
        fallbackEl.innerText = `${fbCount.toLocaleString()} / 429: ${r429.toLocaleString()}회`;
        fallbackEl.className = r429 > 0 ? 'font-medium text-rose-400' : 'font-medium text-slate-300';
      }

      const lastEl = document.getElementById(`${prefix}_api_last`);
      if (lastEl) {
        const entrySafety = gData.entry_safety || {};
        // 오류 메시지 원문 대신 서버가 제한한 목적·상태·코드만 표시한다.
        if (entrySafety.entry_blocked) {
          const details = [entrySafety.context, entrySafety.http_status ? `HTTP ${entrySafety.http_status}` : '', entrySafety.error_code]
            .filter(Boolean).join(' · ');
          lastEl.innerText = details ? `Gemini 장애: ${details}` : 'Gemini 장애: 신규 BUY 차단';
          lastEl.className = 'font-medium truncate max-w-[140px] text-rose-400';
        } else {
          lastEl.innerText = gData.last_event || '-';
          lastEl.className = 'font-medium truncate max-w-[140px] text-slate-400';
        }
      }

      // 실제 모델 ID와 ListModels 호출을 함께 표시해 하위 행의 합계가 총 호출 수와 같도록 한다.
      const modelListEl = document.getElementById(`${prefix}_models_list`);
      if (modelListEl) {
        const sourceModels = gData.models_by_id || gData.models || {};
        const rows = Object.entries(sourceModels)
          .filter(([model, stat]) => Number(stat?.calls || 0) > 0 && !model.includes('latest'))
          .sort(([, left], [, right]) => Number(right.calls || 0) - Number(left.calls || 0));
        const countedCalls = rows.reduce((sum, [, stat]) => sum + Number(stat.calls || 0), 0);
        const unclassifiedCalls = Math.max(0, calls - countedCalls);

        // 구버전 영속 파일처럼 모델별 상세가 일부 없더라도 총계와 화면 합계가 달라지지 않게 보정한다.
        if (unclassifiedCalls > 0) rows.push(['unclassified', { calls: unclassifiedCalls }]);
        if (!rows.length) rows.push(['empty', { calls: 0 }]);

        modelListEl.replaceChildren();
        rows.forEach(([model, stat]) => {
          const row = document.createElement('div');
          const label = document.createElement('div');
          const name = document.createElement('span');
          const ratio = document.createElement('span');
          const barWrap = document.createElement('div');
          const bar = document.createElement('div');
          const modelCalls = Number(stat.calls || 0);
          const modelSuccess = Number(stat.success !== undefined ? stat.success : stat.calls || 0);
          const modelErrors = Number(stat.errors || 0);
          let quotaLimit = Number(stat.quota_limit !== undefined ? stat.quota_limit : 0);
          if (!quotaLimit && model !== 'list_models') {
            if (model.includes('flash-lite') || model.includes('flash_lite')) {
              quotaLimit = 500;
            } else if (model.includes('flash')) {
              quotaLimit = 20;
            }
          }
          // 구글 콘솔 RPD와 일치하도록 성공 건수를 주 지표로 소진율 계산
          const quotaPct = quotaLimit > 0 ? Math.min(100, Math.max(0, (modelSuccess / quotaLimit) * 100)) : 0;

          row.className = 'space-y-1';
          label.className = 'flex justify-between gap-2 text-slate-400';
          name.className = 'min-w-0 truncate font-medium text-amber-300/90 flex items-center gap-1';
          ratio.className = 'shrink-0 font-medium text-slate-300';
          const iconSpan = document.createElement('span');
          iconSpan.textContent = model === 'list_models' ? '📋' : '⚡';
          const textSpan = document.createElement('span');
          textSpan.textContent = model === 'list_models' ? '모델 목록 조회' : (model === 'unclassified' ? '기타 API 요청' : (model === 'empty' ? '모델 호출 기록 없음' : model));
          name.append(iconSpan, textSpan);
          if (quotaLimit > 0) {
            ratio.textContent = modelErrors > 0
              ? `${modelSuccess.toLocaleString()} / ${quotaLimit.toLocaleString()}회 (${quotaPct.toFixed(1)}%, 오류 ${modelErrors.toLocaleString()}회)`
              : `${modelSuccess.toLocaleString()} / ${quotaLimit.toLocaleString()}회 (${quotaPct.toFixed(1)}%)`;
          } else {
            ratio.textContent = modelErrors > 0
              ? `${modelSuccess.toLocaleString()}회 (오류 ${modelErrors.toLocaleString()}회)`
              : `${modelSuccess.toLocaleString()}회`;
          }
          barWrap.className = 'w-full bg-slate-800 h-1 rounded-full overflow-hidden';
          bar.className = quotaPct >= 90 ? 'bg-rose-500 h-1 rounded-full transition-all duration-500' : 'bg-amber-400 h-1 rounded-full transition-all duration-500';
          bar.style.width = `${quotaPct}%`;
          label.append(name, ratio);
          barWrap.appendChild(bar);
          row.append(label, barWrap);
          modelListEl.appendChild(row);
        });
      }

      // 리셋 정보 렌더링
      const resetInfo = gData.reset_info || {};
      const resetEl = document.getElementById(`${prefix}_api_reset`);
      if (resetEl) {
        // Google Gemini의 일일 쿼터 기준은 두 거래소에 동일하게 적용한다.
        let timeKst = resetInfo.reset_time_kst || '16:00 KST';
        const timeMatch = timeKst.match(/(\d{2}:\d{2})(?::\d{2})?\s*KST/i);
        if (timeMatch) {
          timeKst = `${timeMatch[1]} KST`;
        }
        let remStr = resetInfo.remaining_str ? ` (${resetInfo.remaining_str})` : '';
        if (!remStr && resetInfo.remaining_seconds) {
          const remH = Math.floor(resetInfo.remaining_seconds / 3600);
          const remM = Math.floor((resetInfo.remaining_seconds % 3600) / 60);
          remStr = ` (${remH}시간 ${remM.toString().padStart(2, '0')}분 후 리셋)`;
        }
        resetEl.innerText = `${timeKst}${remStr}`;
      }
    }

    renderAiProviderCard('gemini_bithumb', btGeminiData, 'bg-gradient-to-r from-blue-500 to-indigo-500');
    renderAiProviderCard('gemini_upbit', upGeminiData, 'bg-gradient-to-r from-blue-500 to-indigo-500');

    // 하위 호환: 기존 단일 gemini 카드 요소가 남아있을 경우 합산값 렌더링
    const combinedGemini = apiUsage.gemini;
    if (combinedGemini && document.getElementById('gemini_api_calls_ratio')) {
      renderAiProviderCard('gemini', combinedGemini, 'bg-gradient-to-r from-purple-500 to-indigo-500');
    }

    // 4. 업비트 Groq AI 카드 렌더링
    const upGroqData = apiUsage.groq_upbit || (activeExchange === 'upbit' ? apiUsage.groq : null) || apiUsage.groq;
    renderGroqUpbitCard(upGroqData);
  }

  function renderGroqUpbitCard(gData) {
    gData = (gData && typeof gData === 'object') ? gData : {};
    const configured = gData.configured !== false;
    const totalCalls = Number(gData.total_calls || 0);
    const successCalls = Number(gData.success_calls || 0);
    const failedCalls = Number(gData.failed_calls || 0);
    const rateLimited = Number(gData.rate_limited || 0);
    const rpdLimit = Number(gData.quota_limit_rpd || 1000);
    const rpdPct = rpdLimit > 0 ? Math.round((successCalls / rpdLimit) * 1000) / 10 : 0;

    const totalTokens = Number(gData.total_tokens || 0);
    const tpdLimit = Number(gData.quota_limit_tpd || 200000);
    const tpdPct = tpdLimit > 0 ? Math.round((totalTokens / tpdLimit) * 1000) / 10 : 0;

    const badgeEl = document.getElementById('groq_upbit_api_badge');
    if (badgeEl) {
      if (!configured) {
        badgeEl.textContent = '키 미설정';
        badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-bold bg-slate-700 text-slate-300 border border-slate-600 shrink-0';
      } else if (rateLimited > 0 || tpdPct >= 90 || rpdPct >= 90) {
        badgeEl.textContent = rateLimited > 0 ? `429 주의 (${rateLimited}회)` : `${Math.max(rpdPct, tpdPct)}% 소진`;
        badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/30 shrink-0';
      } else if (failedCalls > 0 && gData.last_error) {
        badgeEl.textContent = '최근 오류';
        badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30 shrink-0';
      } else {
        badgeEl.textContent = `${tpdPct}% 토큰`;
        badgeEl.className = 'px-2 py-0.5 rounded-full text-[11px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 shrink-0';
      }
    }

    const callsRatioEl = document.getElementById('groq_upbit_calls_ratio');
    if (callsRatioEl) {
      callsRatioEl.textContent = failedCalls > 0
        ? `${successCalls.toLocaleString()} / ${rpdLimit.toLocaleString()}회 (총 ${totalCalls.toLocaleString()}회)`
        : `${successCalls.toLocaleString()} / ${rpdLimit.toLocaleString()}회`;
    }
    const rpdBarEl = document.getElementById('groq_upbit_rpd_bar');
    if (rpdBarEl) {
      const clampRpd = Math.min(100, Math.max(0, rpdPct));
      rpdBarEl.style.width = `${clampRpd}%`;
      rpdBarEl.className = clampRpd >= 90
        ? 'bg-rose-500 h-1.5 rounded-full transition-all duration-500'
        : 'bg-gradient-to-r from-amber-400 to-orange-500 h-1.5 rounded-full transition-all duration-500';
    }

    const tokensRatioEl = document.getElementById('groq_upbit_tokens_ratio');
    if (tokensRatioEl) {
      tokensRatioEl.textContent = `${totalTokens.toLocaleString()} / ${tpdLimit.toLocaleString()}`;
    }
    const tpdBarEl = document.getElementById('groq_upbit_tpd_bar');
    if (tpdBarEl) {
      const clampTpd = Math.min(100, Math.max(0, tpdPct));
      tpdBarEl.style.width = `${clampTpd}%`;
      tpdBarEl.className = clampTpd >= 90
        ? 'bg-rose-500 h-1.5 rounded-full transition-all duration-500'
        : 'bg-gradient-to-r from-cyan-400 to-emerald-500 h-1.5 rounded-full transition-all duration-500';
    }

    const modelsEl = document.getElementById('groq_upbit_models_list');
    if (modelsEl) {
      const modelsObj = (gData.models && typeof gData.models === 'object') ? gData.models : {};
      const rows = Object.entries(modelsObj)
        .filter(([, st]) => Number(st?.calls || 0) > 0)
        .sort(([, a], [, b]) => Number(b?.calls || 0) - Number(a?.calls || 0));
      modelsEl.replaceChildren();
      if (!rows.length) {
        const emptyRow = document.createElement('div');
        emptyRow.className = 'text-slate-400';
        emptyRow.textContent = '⚡ 모델 호출 기록 없음';
        modelsEl.appendChild(emptyRow);
      } else {
        rows.forEach(([modelId, st]) => {
          const row = document.createElement('div');
          const label = document.createElement('div');
          const nameSpan = document.createElement('span');
          const statSpan = document.createElement('span');
          row.className = 'space-y-1';
          label.className = 'flex justify-between gap-2 text-slate-400';
          nameSpan.className = 'min-w-0 truncate font-medium text-amber-300/90';
          nameSpan.textContent = `⚡ ${modelId}`;
          statSpan.className = 'shrink-0 font-medium text-slate-300';
          const mSucc = Number(st.success || 0);
          const mErr = Number(st.errors || 0);
          const mTok = Number(st.total_tokens || 0);
          statSpan.textContent = mErr > 0
            ? `${mSucc.toLocaleString()}회 · ${mTok.toLocaleString()} tok (오류 ${mErr.toLocaleString()})`
            : `${mSucc.toLocaleString()}회 · ${mTok.toLocaleString()} tok`;
          label.append(nameSpan, statSpan);
          row.appendChild(label);
          modelsEl.appendChild(row);
        });
      }
    }

    const countsEl = document.getElementById('groq_upbit_status_counts');
    if (countsEl) {
      countsEl.textContent = `${successCalls.toLocaleString()} / ${failedCalls.toLocaleString()} · 429: ${rateLimited.toLocaleString()}회`;
      countsEl.className = rateLimited > 0 ? 'font-medium text-rose-400' : 'font-medium text-slate-300';
    }

    const latEl = document.getElementById('groq_upbit_latency');
    if (latEl) {
      const avgLat = Number(gData.avg_latency_sec || 0);
      const lastLat = Number(gData.last_latency_sec || 0);
      latEl.textContent = totalCalls > 0 ? `${avgLat.toFixed(2)}s / ${lastLat.toFixed(2)}s` : '- / -';
    }

    const resetEl = document.getElementById('groq_upbit_api_reset');
    if (resetEl) {
      const resetInfo = gData.reset_info || {};
      const timeKst = resetInfo.reset_time_kst || '09:00 KST';
      const remStr = resetInfo.remaining_str ? ` (${resetInfo.remaining_str})` : '';
      resetEl.textContent = `${timeKst}${remStr}`;
    }

    const lastEl = document.getElementById('groq_upbit_api_last');
    if (lastEl) {
      if (gData.last_error) {
        lastEl.textContent = `${gData.last_event || gData.last_error}`;
        lastEl.className = 'font-medium truncate max-w-[180px] text-rose-400';
      } else {
        lastEl.textContent = gData.last_event || '-';
        lastEl.className = 'font-medium truncate max-w-[180px] text-slate-400';
      }
    }
  }

  // 로컬 LLM(Ollama) 일일 사용량 및 모니터링 패널 렌더링
  function renderLocalLlmPanel(localLlm) {
    const data = (localLlm && typeof localLlm === 'object') ? localLlm : {};
    const enabled = data.enabled !== false;
    const available = data.available === true;
    const totalCalls = Number(data.total_calls || 0);
    const successCalls = Number(data.success_calls || 0);
    const failedCalls = Number(data.failed_calls || 0);
    const successRate = Number(data.success_rate_pct || 0);

    const dateEl = document.getElementById('local_llm_date');
    if (dateEl) {
      dateEl.textContent = `${data.date_kst || data.date || '오늘'} 기준`;
    }

    const healthBadge = document.getElementById('local_llm_health_badge');
    if (healthBadge) {
      if (!enabled) {
        healthBadge.textContent = '⚪ 비활성';
        healthBadge.className = 'px-2.5 py-1 rounded-full text-xs font-bold bg-slate-800 text-slate-400 border border-slate-700';
      } else if (available) {
        healthBadge.textContent = '🟢 Ollama 온라인';
        healthBadge.className = 'px-2.5 py-1 rounded-full text-xs font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/40';
      } else {
        healthBadge.textContent = '🔴 Ollama 오프라인';
        healthBadge.className = 'px-2.5 py-1 rounded-full text-xs font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40';
      }
    }

    const modelEl = document.getElementById('local_llm_model');
    if (modelEl) modelEl.textContent = data.model || data.last_model || '미설정';

    const endpointEl = document.getElementById('local_llm_endpoint');
    if (endpointEl) {
      const rawUrl = String(data.base_url || '-').replace(/^https?:\/\//i, '');
      endpointEl.textContent = rawUrl || '-';
    }

    const ctxEl = document.getElementById('local_llm_ctx_keepalive');
    if (ctxEl) {
      const numCtx = data.num_ctx ? `${Number(data.num_ctx).toLocaleString()}` : '-';
      const keepAlive = data.keep_alive || '-';
      ctxEl.textContent = `${numCtx} / ${keepAlive}`;
    }

    const totalEl = document.getElementById('local_llm_total_calls');
    if (totalEl) {
      totalEl.replaceChildren();
      totalEl.appendChild(document.createTextNode(totalCalls.toLocaleString()));
      const unitSpan = document.createElement('span');
      unitSpan.className = 'text-xs font-normal text-slate-400 ml-1';
      unitSpan.textContent = '회';
      totalEl.appendChild(unitSpan);
    }

    const rateBadgeEl = document.getElementById('local_llm_success_rate_badge');
    if (rateBadgeEl) {
      rateBadgeEl.textContent = `${successRate.toFixed(1)}% 성공`;
      if (totalCalls === 0) {
        rateBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-slate-400 border border-slate-700';
      } else if (successRate >= 90) {
        rateBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
      } else if (successRate >= 70) {
        rateBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/30';
      } else {
        rateBadgeEl.className = 'px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/30';
      }
    }

    const barEl = document.getElementById('local_llm_success_bar');
    if (barEl) {
      const clampPct = Math.min(100, Math.max(0, totalCalls > 0 ? successRate : 0));
      barEl.style.width = `${clampPct}%`;
    }

    const sfEl = document.getElementById('local_llm_success_fail');
    if (sfEl) {
      sfEl.textContent = `${successCalls.toLocaleString()}회 / ${failedCalls.toLocaleString()}회`;
      sfEl.className = failedCalls > 0 ? 'font-medium text-amber-300' : 'font-medium text-slate-200';
    }

    const errEl = document.getElementById('local_llm_errors_summary');
    if (errEl) {
      const byError = (data.by_error && typeof data.by_error === 'object') ? data.by_error : {};
      const errEntries = Object.entries(byError).filter(([, cnt]) => Number(cnt) > 0);
      errEl.textContent = errEntries.length
        ? errEntries.map(([k, cnt]) => `${k} ${cnt}`).join(', ')
        : '없음';
      errEl.className = errEntries.length
        ? 'font-medium truncate max-w-[160px] text-rose-300'
        : 'font-medium truncate max-w-[160px] text-slate-400';
    }

    const timeoutBadgeEl = document.getElementById('local_llm_timeout_badge');
    if (timeoutBadgeEl) {
      const tSec = Number(data.timeout_sec || 0);
      timeoutBadgeEl.textContent = tSec > 0 ? `타임아웃 ${tSec.toFixed(0)}s` : '타임아웃 -';
    }

    const avgLatEl = document.getElementById('local_llm_avg_latency');
    if (avgLatEl) {
      const avgLat = Number(data.avg_latency_sec || 0);
      avgLatEl.replaceChildren();
      avgLatEl.appendChild(document.createTextNode(avgLat.toFixed(2)));
      const unitSpan = document.createElement('span');
      unitSpan.className = 'text-xs font-normal text-slate-400 ml-1';
      unitSpan.textContent = '초';
      avgLatEl.appendChild(unitSpan);
    }

    const lmLatEl = document.getElementById('local_llm_last_max_latency');
    if (lmLatEl) {
      const lastLat = Number(data.last_latency_sec || 0);
      const maxLat = Number(data.max_latency_sec || 0);
      lmLatEl.textContent = `${lastLat.toFixed(2)}s / ${maxLat.toFixed(2)}s`;
    }

    const charsEl = document.getElementById('local_llm_chars_io');
    if (charsEl) {
      const pChars = Number(data.prompt_chars_total || 0);
      const rChars = Number(data.response_chars_total || 0);
      charsEl.textContent = `${pChars.toLocaleString()} / ${rChars.toLocaleString()}자`;
    }

    const tasksListEl = document.getElementById('local_llm_tasks_list');
    if (tasksListEl) {
      tasksListEl.replaceChildren();
      const taskLabels = {
        external_briefing: '외부 거시·김프 브리핑',
        daily_report: '일일 퀀트 리포트',
        analysis_24h: '24h 종목 분석',
        general: '기타 추론',
      };
      const byTask = (data.by_task && typeof data.by_task === 'object') ? data.by_task : {};
      const entries = Object.entries(byTask);
      if (entries.length === 0) {
        const emptyRow = document.createElement('div');
        emptyRow.className = 'flex justify-between text-slate-400';
        const lSpan = document.createElement('span');
        lSpan.textContent = '오늘 호출 기록 없음';
        const rSpan = document.createElement('span');
        rSpan.textContent = '-';
        emptyRow.append(lSpan, rSpan);
        tasksListEl.appendChild(emptyRow);
      } else {
        entries.forEach(([taskKey, stat]) => {
          const s = (stat && typeof stat === 'object') ? stat : {};
          const row = document.createElement('div');
          row.className = 'flex justify-between items-center gap-2 text-slate-300';
          const nameSpan = document.createElement('span');
          nameSpan.className = 'truncate text-slate-300';
          nameSpan.textContent = taskLabels[taskKey] || taskKey;
          const cntSpan = document.createElement('span');
          cntSpan.className = 'font-medium tabular-nums shrink-0 text-slate-200';
          const c = Number(s.calls || 0);
          const f = Number(s.failed || 0);
          cntSpan.textContent = f > 0 ? `${c}회 (실패 ${f})` : `${c}회`;
          row.append(nameSpan, cntSpan);
          tasksListEl.appendChild(row);
        });
      }
    }

    const lastTimeEl = document.getElementById('local_llm_last_event_time');
    if (lastTimeEl) {
      lastTimeEl.textContent = data.last_event_time_kst || '-';
    }

    const lastEventEl = document.getElementById('local_llm_last_event');
    if (lastEventEl) {
      lastEventEl.textContent = data.last_event || '-';
    }
  }

  // 표시 문구가 코드의 StrategyPolicy와 달라지지 않도록 API 값을 사용한다.
  function renderPolicyGuide(policy) {
    if (!policy || typeof policy !== 'object') return;
    const pct = value => `${(Number(value || 0) * 100).toFixed(1)}%`;
    const setText = (id, value) => {
      const el = document.getElementById(id);
      if (el) el.textContent = value;
    };
    setText('policy_partial_tp_1', `• 1차 +${pct(policy.partial_tp_1_pct)} 도달 시 ${pct(policy.partial_tp_1_ratio)} 익절`);
    setText('policy_partial_tp_2', `• 2차 +${pct(policy.partial_tp_2_pct)} 도달 시 ${pct(policy.partial_tp_2_ratio)} 추가 익절`);
    const beStopPct = policy.breakeven_stop_pct != null ? policy.breakeven_stop_pct : 0.003;
    setText('policy_breakeven_stop', `• 1차 익절 완료 시 본전스탑(+${pct(beStopPct)}) 보장`);
    setText('policy_trailing_start', `• +${pct(policy.trailing_start_pct)} 수익 시 트레일링 감시 가동`);
    setText('policy_trailing_drop', `• 최고점 대비 ${pct(policy.trailing_drop_pct)} 하락 시 잔여분 청산`);
    const minBufferPct = policy.min_profit_buffer_pct != null ? policy.min_profit_buffer_pct : 0.015;
    setText('policy_min_profit_buffer', `• 최소 보장 마진 +${pct(minBufferPct)} 슬리피지 방어`);
    setText('policy_alpha_threshold', `• ${policy.alpha_buy_threshold_normal ?? '-'}점(정상장) / ${policy.alpha_buy_threshold_risk_off ?? '-'}점(약세장) 미만 차단`);
    const normalMinutes = Math.round(Number(policy.time_stop_seconds_normal || 0) / 60);
    const riskOffMinutes = Math.round(Number(policy.time_stop_seconds_risk_off || 0) / 60);
    setText('policy_time_stop', `• 정상장 ${normalMinutes}분 / 약세장 ${riskOffMinutes}분 타임스탑 기준`);
    const nlPct = value => `${(Number(value || 0) * 100).toFixed(1)}%`;
    setText(
      'policy_new_listing_alloc',
      `• 진입 비중 ${nlPct(policy.new_listing_alloc_ratio)} (단타 슬롯 내 소액)`,
    );
    setText(
      'policy_new_listing_stop',
      `• 손절 ${nlPct(policy.new_listing_stop_loss_pct)} / 하드스탑 ${nlPct(policy.new_listing_hard_stop_pct)}`,
    );
    const nlTimeMin = Math.round(Number(policy.new_listing_time_stop_seconds || 0) / 60);
    const nlEarlyMin = Math.round(Number(policy.new_listing_early_exit_seconds || 0) / 60);
    setText(
      'policy_new_listing_time',
      `• ${nlEarlyMin}분 조기탈출 / ${nlTimeMin}분 타임스탑 · 재진입 ${Math.round(Number(policy.new_listing_reentry_cooldown_sec || 0) / 60)}분`,
    );
    setText(
      'policy_new_listing_alpha',
      `• 알파 ${policy.new_listing_alpha_threshold_normal ?? '-'}점(주간) / ${policy.new_listing_alpha_threshold_night ?? '-'}점(야간)`,
    );
  }

  function formatHoldSeconds(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value < 0) return '확정 체결 시각 없음';
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    return hours > 0 ? `${hours}시간 ${minutes}분` : `${minutes}분`;
  }

  function renderPositionRiskState(riskState) {
    const state = (riskState && typeof riskState === 'object') ? riskState : {};
    const stage = Number(state.partial_tp_stage || 0);
    const peak = Number(state.peak_price || 0);
    const parts = [];
    if (state.strategy_mode) {
      parts.push(formatStrategyModeLabel(state.strategy_mode));
    }
    parts.push(`보유: ${formatHoldSeconds(state.hold_seconds)}`, `분할익절: ${stage}단계`);
    if (peak > 0) parts.push(`고점: ${formatPrice(peak)}원`);
    if (state.exit_in_progress === true) parts.push('청산 주문 진행 중');
    return `<div class="mt-1 text-[11px] text-amber-200">${parts.join(' · ')}</div>`;
  }

  // 이 우선순위는 화면 정렬 전용이다. 주문·손절 조건이나 포지션 상태에는 어떠한 변경도 가하지 않는다.
  function getPositionOperationalPriority(position) {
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

  function renderPositionOperationalPriority(priority) {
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
  function summarizeCandidateReason(reason) {
    const text = String(reason || '').trim();
    if (!text) return '개별 전략 기준 미통과';
    const headline = text.split(':', 1)[0].trim() || text;
    const scoreMatch = text.match(/알파\s*스코어\s*([0-9]+(?:\.[0-9]+)?)점/i);
    return scoreMatch ? `${headline} · 알파 ${scoreMatch[1]}점` : headline;
  }

  // 후보의 최종 주문 가능 여부는 엔진이 다시 판정한다. 이 값은 화면 조회 시점의 설명일 뿐이다.
  function getCandidateEntryAvailability(candidate, safety) {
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

  function renderCandidateEntryAvailability(availability) {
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
  function getOrderLifecycle(order) {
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

  function renderOrderProgress(order) {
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

  // Render Macro Market Intelligence (Groq AI) — formatMarketRegime은 /src/modules/formatters.js 사용

  function renderMarketIntelligence(d) {
    const mi = d.market_intelligence || {};

    const badgeEl = document.getElementById('mi_regime_badge');
    const macroBadgeEl = document.getElementById('mi_macro_regime_badge');
    const macroDetailWrapEl = document.getElementById('mi_macro_regime_detail_wrap');
    const macroDetailEl = document.getElementById('mi_macro_regime_detail');
    const scoreEl = document.getElementById('mi_risk_score');
    const cashEl = document.getElementById('mi_cash_ratio');
    const summaryEl = document.getElementById('mi_summary');

    // BTC 1D EMA100 거시 레짐 스위치 배지 및 종가 비교 문구 (textContent 안전 렌더링)
    const macro = mi && typeof mi.macro_regime === 'object' && mi.macro_regime ? mi.macro_regime : null;
    if (macroBadgeEl && macro && macro.macro_regime) {
      const mKey = String(macro.macro_regime).toUpperCase();
      const allowSwing = Boolean(macro.allow_trend_swing);
      const swingLabel = allowSwing ? '스윙 허용' : '스윙 차단';
      macroBadgeEl.textContent = `1D ${mKey} · ${swingLabel}`;
      macroBadgeEl.className = 'badge ' + (
        mKey === 'MACRO_BULL' && allowSwing ? 'badge-success' :
        mKey === 'MACRO_BEAR' ? 'badge-danger' : 'badge-warning'
      );
      if (macroDetailWrapEl && macroDetailEl) {
        const btcClose = Number(macro.btc_close || 0);
        const ema100 = Number(macro.ema100 || 0);
        const period = Number(macro.ema_period || 100);
        if (btcClose > 0 && ema100 > 0) {
          const gap = macro.gap_pct != null ? Number(macro.gap_pct) : null;
          const gapStr = gap != null && Number.isFinite(gap) ? ` (${gap >= 0 ? '+' : ''}${gap.toFixed(2)}%)` : '';
          macroDetailEl.textContent = `종가 ${Math.round(btcClose).toLocaleString('ko-KR')}원 vs EMA${period} ${Math.round(ema100).toLocaleString('ko-KR')}원${gapStr}`;
          macroDetailWrapEl.classList.remove('hidden');
        } else {
          macroDetailWrapEl.classList.add('hidden');
        }
      }
    } else if (macroBadgeEl) {
      macroBadgeEl.className = 'badge badge-secondary hidden';
      if (macroDetailWrapEl) macroDetailWrapEl.classList.add('hidden');
    }

    if (badgeEl && mi && mi.regime) {
      badgeEl.textContent = formatMarketRegime(mi.regime);
      // 레짐별 뱃지 색상 클래스 적용
      badgeEl.className = 'badge ' + (
        mi.regime === 'CRASH' ? 'badge-danger' :
        mi.regime === 'BEAR_REGIME' ? 'badge-warning' :
        mi.regime === 'CAUTION_PULLBACK' ? 'badge-secondary' :
        mi.regime === 'BULL_TREND' ? 'badge-success' : 'badge-info'
      );
      if (scoreEl) scoreEl.textContent = mi.risk_score != null ? mi.risk_score : '-';
      if (cashEl) cashEl.textContent = mi.recommended_cash_ratio != null ? (mi.recommended_cash_ratio * 100).toFixed(0) + '%' : '-%';
      if (summaryEl) summaryEl.textContent = mi.market_summary || '특이사항 없음';
    } else if (badgeEl) {
      badgeEl.textContent = '대기 중';
      badgeEl.className = 'badge badge-secondary';
      if (scoreEl) scoreEl.textContent = '-';
      if (cashEl) cashEl.textContent = '-%';
      if (summaryEl) summaryEl.textContent = '데이터 수신 대기 중';
    }
  }

  // 읽기 전용 외부 거시·김치 프리미엄 브리핑 카드 렌더링 (거래소별 탭 격리 + textContent 안전 렌더링)
  function renderExternalMacroBriefing(d) {
    const extBrief = d.external_macro_briefing || {};

    const extMoodEl = document.getElementById('ext_mood_badge');
    const extSrcEl = document.getElementById('ext_source_badge');
    const extKimchiEl = document.getElementById('ext_kimchi_pct');
    const extFxEl = document.getElementById('ext_usd_krw');
    const extEventEl = document.getElementById('ext_next_event');
    const extSumEl = document.getElementById('ext_summary_ko');
    const extWatchEl = document.getElementById('ext_watch_point_ko');

    if (extMoodEl && extBrief && Object.keys(extBrief).length > 0) {
      const moodMap = {
        'RISK_ON': '🟢 우호적',
        'NEUTRAL': '🔵 중립',
        'CAUTION': '🟡 주의',
        'EVENT_ALERT': '🚨 거시 일정 주의',
      };
      const moodKey = String(extBrief.mood || 'NEUTRAL').toUpperCase();
      extMoodEl.textContent = moodMap[moodKey] || moodKey;
      extMoodEl.className = 'badge ' + (
        moodKey === 'EVENT_ALERT' ? 'badge-danger' :
        moodKey === 'CAUTION' ? 'badge-warning' :
        moodKey === 'RISK_ON' ? 'badge-success' : 'badge-info'
      );

      if (extSrcEl) {
        extSrcEl.textContent = extBrief.llm_used
          ? ('로컬 AI: ' + (extBrief.llm_model || 'ollama'))
          : '수치 기반 요약';
      }

      if (extKimchiEl) {
        if (state.activeExchange === 'combined' && (extBrief.bithumb_kimchi_premium_pct != null || extBrief.upbit_kimchi_premium_pct != null)) {
          const btKp = extBrief.bithumb_kimchi_premium_pct != null ? formatPct(extBrief.bithumb_kimchi_premium_pct) : '-';
          const upKp = extBrief.upbit_kimchi_premium_pct != null ? formatPct(extBrief.upbit_kimchi_premium_pct) : '-';
          extKimchiEl.textContent = `빗썸 ${btKp} / 업비트 ${upKp}`;
        } else if (extBrief.kimchi_premium_pct != null) {
          extKimchiEl.textContent = extBrief.kimchi_label || formatPct(extBrief.kimchi_premium_pct);
        } else {
          extKimchiEl.textContent = '조회 대기';
        }
      }

      if (extFxEl) {
        extFxEl.textContent = extBrief.usd_krw_rate != null
          ? (Number(extBrief.usd_krw_rate).toLocaleString('ko-KR', { maximumFractionDigits: 1 }) + ' 원')
          : '조회 대기';
      }

      if (extEventEl) {
        const cal = extBrief.calendar || {};
        if (cal.event_window_active && cal.active_event) {
          extEventEl.textContent = `⚠️ ${cal.active_event.name || '주요 이벤트'} 진행 중`;
        } else if (cal.next_event) {
          const hrs = cal.hours_to_next_event != null ? ` (${cal.hours_to_next_event}시간 후)` : '';
          extEventEl.textContent = `${cal.next_event.name || '예정 일정'}${hrs}`;
        } else {
          extEventEl.textContent = '예정된 주요 일정 없음';
        }
      }

      if (extSumEl) extSumEl.textContent = extBrief.summary_ko || '브리핑 요약 대기 중';
      if (extWatchEl) extWatchEl.textContent = extBrief.watch_point_ko || '-';
    } else if (extMoodEl) {
      extMoodEl.textContent = '대기 중';
      extMoodEl.className = 'badge badge-secondary';
      if (extSrcEl) extSrcEl.textContent = '수집 대기';
      if (extKimchiEl) extKimchiEl.textContent = '-';
      if (extFxEl) extFxEl.textContent = '-';
      if (extEventEl) extEventEl.textContent = '-';
      if (extSumEl) extSumEl.textContent = '외부 지표 수집 대기 중';
      if (extWatchEl) extWatchEl.textContent = '-';
    }
  }

  // 활성 거래소 목록(ENABLED_EXCHANGES)에 맞춰 탭, API 카드, 제어 모달 표시를 동기화한다.
  function updateExchangeTabStyles(exchange) {
    document.querySelectorAll('.exchange-tab-btn').forEach(btn => {
      btn.classList.remove('bg-blue-600', 'text-white');
      btn.classList.add('text-slate-400');
    });
    const activeBtn = document.getElementById(`exchange_${exchange}`);
    if (activeBtn) {
      activeBtn.classList.add('bg-blue-600', 'text-white');
      activeBtn.classList.remove('text-slate-400');
    }
  }

  function canSelectExchange(exchange, data) {
    // 단일 거래소 운영(예: 업비트 단독)에서는 통합 탭을 노출·선택하지 않는다.
    if (exchange === 'combined') {
      return state.enabledExchanges.length > 1
        && !getDirectStatusExchange(data)
        && isStatusObject(data?.combined);
    }
    return state.enabledExchanges.includes(exchange);
  }

  function syncExchangeVisibility(data) {
    const direct = getDirectStatusExchange(data);
    if (direct) {
      state.enabledExchanges = [direct];
    } else if (data && Array.isArray(data.enabled_exchanges) && data.enabled_exchanges.length > 0) {
      state.enabledExchanges = data.enabled_exchanges
        .map(x => String(x || '').trim().toLowerCase())
        .filter(x => x === 'upbit');
    }
    if (state.enabledExchanges.length === 0) {
      state.enabledExchanges = ['upbit'];
    }
    const isSingle = state.enabledExchanges.length === 1;
    state.defaultExchange = (data && data.default_exchange)
      && state.enabledExchanges.includes(data.default_exchange)
      ? data.default_exchange
      : (isSingle ? state.enabledExchanges[0] : 'combined');

    if (!canSelectExchange(state.activeExchange, data)) {
      state.activeExchange = state.defaultExchange;
    }
    updateExchangeTabStyles(state.activeExchange);

    const tabCombined = document.getElementById('exchange_combined');
    const tabBithumb = document.getElementById('exchange_bithumb');
    const tabUpbit = document.getElementById('exchange_upbit');
    if (tabCombined) tabCombined.classList.toggle('hidden', !canSelectExchange('combined', data));
    if (tabBithumb) tabBithumb.classList.toggle('hidden', !state.enabledExchanges.includes('bithumb'));
    if (tabUpbit) tabUpbit.classList.toggle('hidden', !state.enabledExchanges.includes('upbit'));

    const cardBithumb = document.getElementById('api_card_bithumb');
    const cardBithumbGemini = document.getElementById('api_card_gemini_bithumb');
    const cardUpbit = document.getElementById('api_card_upbit');
    const cardUpbitGemini = document.getElementById('api_card_gemini_upbit');
    const cardUpbitGroq = document.getElementById('api_card_groq_upbit');
    const showBt = state.enabledExchanges.includes('bithumb');
    const showUp = state.enabledExchanges.includes('upbit');
    const showBtCards = showBt && state.activeExchange !== 'upbit';
    const showUpCards = showUp && state.activeExchange !== 'bithumb';
    if (cardBithumb) cardBithumb.classList.toggle('hidden', !showBtCards);
    if (cardBithumbGemini) cardBithumbGemini.classList.toggle('hidden', !showBtCards);
    if (cardUpbit) cardUpbit.classList.toggle('hidden', !showUpCards);
    if (cardUpbitGemini) cardUpbitGemini.classList.toggle('hidden', !showUpCards);
    if (cardUpbitGroq) cardUpbitGroq.classList.toggle('hidden', !showUpCards);

    const apiGrid = document.getElementById('api_cards_grid');
    if (apiGrid) {
      apiGrid.classList.toggle('xl:grid-cols-4', !isSingle);
      apiGrid.classList.toggle('md:grid-cols-2', !isSingle);
      apiGrid.classList.toggle('api-cards-grid-single', isSingle);
    }

    const safetyApiLayout = document.getElementById('safety_api_layout');
    if (safetyApiLayout) {
      safetyApiLayout.classList.toggle('space-y-4', !isSingle);
      safetyApiLayout.classList.toggle('sm:space-y-6', !isSingle);
      safetyApiLayout.classList.toggle('safety-api-layout-single', isSingle);
    }

    const labelAll = document.getElementById('modal_action_label_all');
    const labelBt = document.getElementById('modal_action_label_bithumb');
    const labelUp = document.getElementById('modal_action_label_upbit');
    const actionGrid = document.getElementById('modal-action-exchange-grid');
    if (labelAll) labelAll.classList.toggle('hidden', isSingle);
    if (labelBt) labelBt.classList.toggle('hidden', !showBt);
    if (labelUp) labelUp.classList.toggle('hidden', !showUp);
    if (actionGrid) {
      actionGrid.classList.toggle('grid-cols-3', !isSingle);
      actionGrid.classList.toggle('grid-cols-1', isSingle);
    }
  }

  // 값이 없는 화면에서는 이전 탭의 카드와 오프라인 대체 숫자를 모두 숨긴다.
  function renderDashboard(data) {
    if (data) syncExchangeVisibility(data);
    const context = getDashboardContext(data, state.activeExchange);
    const d = selectDashboardStatus(data, state.activeExchange);
    const showValues = Boolean(d && context.available > 0);
    state.statusDisplaySignature = getStatusDisplaySignature(context);
    renderStatusOverview(context, showValues);

    const titleEl = document.getElementById('bot-header-title');
    if (titleEl) titleEl.textContent = showValues && d.title ? d.title : 'AI 퀀트 트레이딩 Pro';
    if (!showValues) return;
    const safety = getDashboardSafety(d, context, state.statusRequestFailed);

    // 0. Macro Market Intelligence Card (Groq AI)
    renderMarketIntelligence(d);
    renderExternalMacroBriefing(d);

    // 1. Total Equity (수동 매수 종목 배제한 봇 운용 평가 자산)
    const totalEqEl = document.getElementById('total_equity');
    const displayEquity = (d.bot_equity != null && d.bot_equity > 0) ? d.bot_equity : (d.total_equity || 0);
    if (totalEqEl) totalEqEl.innerText = formatKrw(displayEquity);

    const krwAvailEl = document.getElementById('krw_avail');
    if (krwAvailEl) krwAvailEl.innerText = formatKrw(d.krw_available);

    const manualRow = document.getElementById('manual_isolated_row');
    const manualVal = document.getElementById('manual_isolated_val');
    if (manualRow && manualVal) {
      const manualEq = Number(d.manual_isolated_equity || 0);
      if (manualEq > 0) {
        manualRow.classList.remove('hidden');
        manualVal.innerText = `${formatKrw(manualEq)} (제외됨)`;
      } else {
        manualRow.classList.add('hidden');
      }
    }

    // 2. Daily PnL
    const dailyPnlKrw = d.daily_pnl_krw || 0;
    const dailyPnlPct = d.daily_pnl_pct || 0;
    const dailyPnlEl = document.getElementById('daily_pnl');
    if (dailyPnlEl) {
      dailyPnlEl.innerText = `${formatKrw(dailyPnlKrw)} (${formatPct(dailyPnlPct)})`;
      dailyPnlEl.className = `text-2xl font-bold mt-1 ${dailyPnlKrw >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
    }

    const startEqEl = document.getElementById('start_equity');
    if (startEqEl) startEqEl.innerText = formatKrw(d.daily_start_equity);

    // 3. Realized PnL
    const realPnl = d.realized_pnl_krw || 0;
    const realPnlEl = document.getElementById('realized_pnl');
    if (realPnlEl) {
      realPnlEl.innerText = `${realPnl >= 0 ? '+' : ''}${formatKrw(realPnl)}`;
      realPnlEl.className = `text-2xl font-bold mt-1 ${realPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`;
    }

    const tradeStatsEl = document.getElementById('trade_stats');
    if (tradeStatsEl) {
      tradeStatsEl.innerText = `${d.total_trades || 0}회 중 ${d.win_trades || 0}승 (승률 ${(d.win_rate || 0).toFixed(0)}%)`;
    }

    // 4. Fear & Greed / BTC Market Regime
    const fgEl = document.getElementById('fear_greed');
    if (fgEl) fgEl.innerText = d.fear_and_greed || '-';

    const btcRegime = String(d.btc_regime || 'NORMAL').toUpperCase();
    const btcBadgeEl = document.getElementById('btc_regime_badge');
    if (btcBadgeEl) {
      if (btcRegime === 'RISK_OFF') {
        btcBadgeEl.innerText = '🟡 약세 조정장';
        btcBadgeEl.className = 'px-2.5 py-0.5 rounded-full text-xs font-semibold badge-regime-warn';
      } else if (btcRegime === 'CRASH') {
        btcBadgeEl.innerText = '🚨 급락 경보';
        btcBadgeEl.className = 'px-2.5 py-0.5 rounded-full text-xs font-semibold badge-regime-danger';
      } else {
        btcBadgeEl.innerText = '🟢 정상장';
        btcBadgeEl.className = 'px-2.5 py-0.5 rounded-full text-xs font-semibold badge-regime-normal';
      }
    }

    const btcDescEl = document.getElementById('btc_regime_desc');
    if (btcDescEl) {
      btcDescEl.innerText = d.btc_regime_reason ? `BTC: ${d.btc_regime_reason}` : (btcRegime === 'RISK_OFF' ? '1H EMA50 하회' : '1H EMA50 상회 안정세');
    }

    const botStateEl = document.getElementById('bot_state');
    if (botStateEl) {
      const allFresh = Object.values(context.observations).every(item => item.quality === 'fresh');
      botStateEl.innerText = state.statusRequestFailed || !allFresh ? '현재 가동 상태 확인 불가' :
        state.activeExchange === 'combined' ? '활성 거래소 상태 확인' :
          (d.bot_state ? `응답 기준 ${d.bot_state}` : '가동 상태 정보 없음');
    }

    const safetyWithSlots = Object.assign({}, safety, {
      new_listing_slot_used: d.new_listing_slot_used,
      new_listing_slot_max: d.new_listing_slot_max,
      new_listing_enabled: typeof safety.entry_ready !== 'boolean' ? undefined : d.new_listing_enabled,
      new_listing_enforcement: d.new_listing_enforcement,
      new_listing_markets: d.new_listing_markets,
    });
    renderSafetyPanel(safetyWithSlots);
    const policyAvailable = isStatusObject(d.policy) && Object.keys(d.policy).length > 0;
    document.getElementById('dashboard-policy-guide')?.classList.toggle('hidden', !policyAvailable);
    if (policyAvailable) renderPolicyGuide(d.policy);
    renderApiUsagePanel(d.api_usage || {}, state.activeExchange);

    // 로컬 LLM은 거래소별 실거래 텔레메트리와 별개인 대시보드 공용 서비스다.
    const localLlm = data.local_llm || d.api_usage?.local_llm;
    document.getElementById('local_llm_panel')?.classList.toggle('hidden', !isStatusObject(localLlm));
    if (isStatusObject(localLlm)) renderLocalLlmPanel(localLlm);

    // Tab Counts
    const positions = d.positions || [];
    const candidates = d.candidates || [];
    const countPosEl = document.getElementById('count_positions');
    const countCandEl = document.getElementById('count_candidates');
    if (countPosEl) countPosEl.innerText = positions.length;
    if (countCandEl) countCandEl.innerText = candidates.length;

    // Render Tables
    renderPositionsTable(positions);
    renderCandidatesTable(candidates, safety);
    renderDecisionFeed(d.recent_decisions || [], d.decision_summary || {}, state.activeExchange);
    renderDailyHistoryTable(d.daily_stats_history || []);
    renderConfirmedFillReport(d, state.activeExchange);
    renderRecentTradesTable(d.recent_trades || []);
    renderOrderJournalTable(d.recent_orders || []);
  }

  // Render Positions Table
  // Render Positions Table & Mobile Cards
  function renderPositionsTable(positions) {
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

  function formatDecisionActionBadge(action) {
    const code = String(action || '').toUpperCase();
    if (code === 'BUY_SUBMITTED' || code === 'BUY_APPROVED') {
      return { text: code === 'BUY_SUBMITTED' ? '매수 실행' : '매수 승인', cls: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40' };
    }
    if (code === 'HOLD') {
      return { text: '관망(보류)', cls: 'bg-slate-700/60 text-slate-300 border-slate-600' };
    }
    return { text: '진입 차단', cls: 'bg-amber-500/20 text-amber-200 border-amber-500/40' };
  }

  function formatPolicyModeLabel(policyMode) {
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

  function renderDecisionFeed(decisions, summary, activeExchange) {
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
  function renderCandidatesTable(candidates, safety) {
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

  // Render Daily Performance Canvas Chart (14일 자산 추이 및 일일 손익 히스토그램)
  function renderDailyPerformanceChart(history) {
    const canvas = document.getElementById('daily_pnl_canvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const rect = canvas.getBoundingClientRect();
    const width = rect.width || canvas.parentElement.clientWidth || 600;
    const height = rect.height || 160;
    const dpr = window.devicePixelRatio || 1;

    canvas.width = width * dpr;
    canvas.height = height * dpr;
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    if (!history || history.length === 0) {
      ctx.fillStyle = '#64748b';
      ctx.font = '12px sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('표시할 14일 일일 성과 데이터가 없습니다.', width / 2, height / 2);
      return;
    }

    // 시간 순서 정렬 (과거 -> 최근)
    const items = [...history].sort((a, b) => (a.date || '').localeCompare(b.date || '')).slice(-14);
    const n = items.length;
    if (n === 0) return;

    // 데이터 범위 추출
    const pnls = items.map(d => Number(d.realized_pnl_krw || 0));
    const equities = items.map(d => Number(d.start_equity || 0));

    const maxPnl = Math.max(...pnls, 1000);
    const minPnl = Math.min(...pnls, -1000);
    const absMaxPnl = Math.max(Math.abs(maxPnl), Math.abs(minPnl));

    const maxEq = Math.max(...equities);
    const minEq = Math.min(...equities);
    const eqRange = Math.max(maxEq - minEq, 1);

    const padLeft = 10;
    const padRight = 10;
    const padTop = 20;
    const padBottom = 26;
    const chartW = width - padLeft - padRight;
    const chartH = height - padTop - padBottom;

    // 제로 라인 (손익 = 0)
    const zeroY = padTop + chartH * (absMaxPnl / (absMaxPnl * 2));

    // 제로 라인 점선 가이드
    ctx.beginPath();
    ctx.strokeStyle = 'rgba(100, 116, 139, 0.35)';
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 3]);
    ctx.moveTo(padLeft, zeroY);
    ctx.lineTo(width - padRight, zeroY);
    ctx.stroke();
    ctx.setLineDash([]);

    const slotW = chartW / n;
    const barW = Math.max(6, Math.min(24, slotW * 0.55));

    // 1. 손익 막대 그리기
    items.forEach((item, i) => {
      const pnl = pnls[i];
      const cx = padLeft + slotW * i + slotW / 2;
      const barH = (Math.abs(pnl) / absMaxPnl) * (chartH / 2 - 4);

      ctx.fillStyle = pnl >= 0 ? '#10b981' : '#f43f5e';
      if (pnl >= 0) {
        ctx.fillRect(cx - barW / 2, zeroY - barH, barW, Math.max(2, barH));
      } else {
        ctx.fillRect(cx - barW / 2, zeroY, barW, Math.max(2, barH));
      }

      // 날짜 레이블 (MM-DD)
      const dateStr = String(item.date || '').slice(5);
      ctx.fillStyle = '#94a3b8';
      ctx.font = '10px monospace';
      ctx.textAlign = 'center';
      ctx.fillText(dateStr || `${i + 1}`, cx, height - 8);
    });

    // 2. 기준 자산 추이 라인 그리기 (Line Chart)
    if (equities.some(eq => eq > 0)) {
      ctx.beginPath();
      ctx.strokeStyle = '#60a5fa';
      ctx.lineWidth = 2;
      const eqPoints = items.map((item, i) => {
        const cx = padLeft + slotW * i + slotW / 2;
        const normEq = (equities[i] - minEq) / eqRange;
        const cy = padTop + (chartH - 8) * (1 - normEq) + 4;
        return { x: cx, y: cy, val: equities[i] };
      });

      eqPoints.forEach((pt, i) => {
        if (i === 0) ctx.moveTo(pt.x, pt.y);
        else ctx.lineTo(pt.x, pt.y);
      });
      ctx.stroke();

      // 포인트 원형 닷
      eqPoints.forEach(pt => {
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, 3, 0, Math.PI * 2);
        ctx.fillStyle = '#1e3a8a';
        ctx.fill();
        ctx.strokeStyle = '#93c5fd';
        ctx.lineWidth = 1.5;
        ctx.stroke();
      });
    }

    // 설정 변경 이력 마커 표시 (해당 날짜에 세로 점선 + ⚙️)
    const historyList = Array.isArray(state.configHistory) ? state.configHistory : [];
    const byDate = {};
    historyList.forEach(ev => {
      if (ev && ev.date_kst) {
        if (!byDate[ev.date_kst]) byDate[ev.date_kst] = [];
        byDate[ev.date_kst].push(ev);
      }
    });

    const matchedNotes = [];
    items.forEach((d, i) => {
      const dateStr = d && d.date ? String(d.date) : '';
      if (!dateStr || !byDate[dateStr]) return;
      const cx = padLeft + i * slotW + slotW / 2;
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = '#f59e0b';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(cx, padTop - 4);
      ctx.lineTo(cx, height - padBottom);
      ctx.stroke();
      ctx.restore();

      ctx.fillStyle = '#fbbf24';
      ctx.font = '10px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('⚙', cx, 11);

      const ev = byDate[dateStr][0];
      const summaryTxt = (ev.changes || []).slice(0, 2).map(c => c.label || c.key).join(', ');
      matchedNotes.push(`${dateStr}: ${ev.label ? `[${ev.label}] ` : ''}${summaryTxt}`);
    });

    const notesEl = document.getElementById('daily_chart_change_notes');
    if (notesEl) {
      if (matchedNotes.length > 0) {
        notesEl.classList.remove('hidden');
        notesEl.textContent = `⚙️ 설정 변경 이력 마커 — ${matchedNotes.slice(0, 3).join(' | ')}`;
      } else {
        notesEl.classList.add('hidden');
        notesEl.textContent = '';
      }
    }

    canvas._chartMeta = { items, pnls, equities, padLeft, slotW, width, byDate };
    if (!canvas._tooltipBound) {
      canvas._tooltipBound = true;
      const showTooltipAt = (clientX) => {
        const meta = canvas._chartMeta;
        const tip = document.getElementById('daily_chart_tooltip');
        if (!meta || !tip || !meta.items || meta.items.length === 0) return;
        const cRect = canvas.getBoundingClientRect();
        const relX = clientX - cRect.left;
        const idx = Math.floor((relX - meta.padLeft) / meta.slotW);
        if (idx < 0 || idx >= meta.items.length) {
          tip.classList.add('hidden');
          return;
        }
        const item = meta.items[idx];
        const dateStr = String(item.date || '-');
        const pnl = meta.pnls[idx] || 0;
        const eq = meta.equities[idx] || 0;
        const lines = [
          `📅 ${dateStr}`,
          `실현 손익: ${formatSignedKrw(pnl)}`,
          `기준 자산: ${formatKrw(eq)}`,
        ];
        if (meta.byDate[dateStr] && meta.byDate[dateStr].length > 0) {
          const ev = meta.byDate[dateStr][0];
          const summaryTxt = (ev.changes || []).slice(0, 2).map(c => c.label || c.key).join(', ');
          lines.push(`⚙️ 설정 변경: ${summaryTxt || ev.label || '이력 있음'}`);
        }
        tip.textContent = lines.join('\n');
        tip.classList.remove('hidden');
        const leftPx = Math.min(Math.max(relX + 10, 8), Math.max(8, cRect.width - 210));
        tip.style.left = `${leftPx}px`;
        tip.style.top = '8px';
      };
      canvas.addEventListener('mousemove', (e) => showTooltipAt(e.clientX));
      canvas.addEventListener('touchstart', (e) => {
        if (e.touches && e.touches[0]) showTooltipAt(e.touches[0].clientX);
      }, { passive: true });
      canvas.addEventListener('mouseleave', () => {
        const tip = document.getElementById('daily_chart_tooltip');
        if (tip) tip.classList.add('hidden');
      });
    }
  }

  // Render Daily Asset & Performance History Table
  function renderDailyHistoryTable(history) {
    renderDailyPerformanceChart(history);
    const tbody = document.getElementById('daily_history_tbody');
    if (!tbody) return;

    if (!history || history.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="7" class="p-6 text-center text-slate-500">
            <div class="text-2xl mb-1">📅</div>
            <div class="text-xs font-medium">기록된 일일 자산 변동 데이터가 없습니다.</div>
          </td>
        </tr>
      `;
      return;
    }

    tbody.innerHTML = history.map(item => {
      const pnlKrw = Number(item.realized_pnl_krw || 0);
      const pnlPct = Number(item.pnl_pct || 0);
      const isProfit = pnlKrw >= 0;
      const pnlCls = isProfit ? (pnlKrw > 0 ? 'text-emerald-400 font-bold' : 'text-slate-300') : 'text-rose-400 font-bold';
      const pnlSign = pnlKrw > 0 ? '+' : '';
      const pnlPctCls = isProfit ? (pnlPct > 0 ? 'text-emerald-400' : 'text-slate-400') : 'text-rose-400';
      
      const totalTrades = Number(item.total_trades || 0);
      const winTrades = Number(item.win_trades || 0);
      const winRate = Number(item.win_rate || (totalTrades > 0 ? (winTrades / totalTrades * 100) : 0));
      
      const isKillSwitch = Boolean(item.kill_switch_active);
      const riskStatusBadge = isKillSwitch
        ? '<span class="px-2 py-0.5 rounded text-[11px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">🛑 킬스위치</span>'
        : (totalTrades > 0
          ? '<span class="px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">🟢 정상 운용</span>'
          : '<span class="px-2 py-0.5 rounded text-[11px] font-medium bg-slate-800 text-slate-400 border border-slate-700">⚪ 대기</span>');

      return `
        <tr class="hover:bg-slate-800/40 transition-colors border-b border-slate-800/80">
          <td class="p-3 whitespace-nowrap font-mono text-xs text-slate-300 font-semibold">
            ${item.date || '-'}
          </td>
          <td class="p-3 whitespace-nowrap font-medium text-slate-200 text-xs">
            ${formatKrw(item.start_equity || 0)}
          </td>
          <td class="p-3 whitespace-nowrap text-xs ${pnlCls}">
            ${pnlSign}${formatKrw(pnlKrw)}
          </td>
          <td class="p-3 whitespace-nowrap text-xs font-mono font-bold ${pnlPctCls}">
            ${formatPct(pnlPct)}
          </td>
          <td class="p-3 whitespace-nowrap text-xs text-slate-300">
            <span class="font-bold ${winTrades > 0 ? 'text-emerald-400' : 'text-slate-300'}">${winTrades}</span> / <span class="text-slate-400">${totalTrades} 회</span>
          </td>
          <td class="p-3 whitespace-nowrap text-xs font-mono">
            ${totalTrades > 0 ? `<span class="font-bold ${winRate >= 60 ? 'text-emerald-400' : (winRate >= 50 ? 'text-blue-400' : 'text-amber-400')}">${winRate.toFixed(1)}%</span>` : '<span class="text-slate-500">-</span>'}
          </td>
          <td class="p-3 whitespace-nowrap text-xs">
            ${riskStatusBadge}
          </td>
        </tr>
      `;
    }).join('');
  }

  function mergeConfirmedFillLegsClient(btLegs, upLegs, limit) {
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

  function resolveConfirmedFillReport(d, activeExchange) {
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

  function renderConfirmedFillBreakdown(report) {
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

  function renderConfirmedFillReport(d, activeExchange) {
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

  function formatTradeReviewHtml(trade) {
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
  function renderRecentTradesTable(trades) {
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
  function renderOrderJournalTable(orders) {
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

  // Search Handlers
  window.onCandidateSearch = function (val) {
    state.candidateFilter = val || '';
    const d = selectDashboardStatus(state.lastData, state.activeExchange);
    const context = getDashboardContext(state.lastData, state.activeExchange);
    if (d && context.available > 0) {
      renderCandidatesTable(d.candidates || [], getDashboardSafety(d, context, state.statusRequestFailed));
    }
  };

  window.onOrderSearch = function (val) {
    state.journalFilter = val || '';
    const d = selectDashboardStatus(state.lastData, state.activeExchange);
    if (d) renderOrderJournalTable(d.recent_orders);
  };

  // Quick Action Modal & Execution
  const actionConfigs = {
    panic: {
      icon: '🚨',
      title: '긴급 전량 매도 (Panic Sell)',
      subtitle: '선택한 거래소에 긴급 매도 명령을 전달합니다.',
      body: '<p class="text-rose-400 font-bold">⚠️ 긴급 매도 명령은 실제 주문을 발생시킬 수 있습니다.</p><p>명령 전달만으로 매도나 체결이 완료되었다고 판단할 수 없습니다. 거래소별 주문과 REST 대사를 확인하세요.</p>',
      requireKeyword: true,
      btnClass: 'bg-rose-600 hover:bg-rose-700'
    },
    pause: {
      icon: '⏸️',
      title: '트레이딩 일시정지',
      subtitle: '신규 매수 진입을 중단하고 관망 모드로 전환합니다.',
      body: '<p>신규 매수 중지 명령을 전달합니다.</p><p class="text-amber-300">기존 포지션 보호 경로는 유지하도록 설계되어 있습니다. 실제 보호 관측을 따로 확인하세요.</p>',
      requireKeyword: false,
      btnClass: 'bg-amber-600 hover:bg-amber-700'
    },
    resume: {
      icon: '▶️',
      title: '트레이딩 매매 재개',
      subtitle: '자동매매 및 신규 진입 분석을 다시 가동합니다.',
      body: '<p class="text-emerald-400">일시정지 상태를 해제하고 7대 알파 모멘텀 스크리닝 및 자동 주문을 재개합니다.</p>',
      requireKeyword: false,
      btnClass: 'bg-emerald-600 hover:bg-emerald-700'
    }
  };

  // 게이트웨이의 최상위 성공값은 개별 거래소 결과의 성공을 뜻하지 않는다.
  function formatActionResult(result, target, enabled, httpOk) {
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

  window.updateActionTarget = function () {
    const selected = Array.from(document.getElementsByName('modal_action_exchange')).find(r => r.checked);
    const label = selected?.value === 'all' ? '전체 활성 거래소' :
      (selected?.value === 'bithumb' ? '빗썸' : (selected?.value === 'upbit' ? '업비트' : '확인 불가'));
    const summary = document.getElementById('modal-action-target-summary');
    if (summary) summary.textContent = `선택한 대상: ${label}`;
  };

  window.triggerAction = function (actionName) {
    const config = actionConfigs[actionName];
    if (!config) return;

    state.pendingAction = actionName;
    const modal = document.getElementById('action-confirm-modal');
    if (!modal) {
      // 모달 미존재 시 브라우저 confirm fallback
      const confirmMsg = `${config.title}을(를) 실행하시겠습니까?`;
      if (!confirm(confirmMsg)) return;
      state.pendingAction = actionName;
      window.confirmAndExecuteAction();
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
    window.updateActionTarget();

    const inputWrap = document.getElementById('modal-confirm-input-wrap');
    const inputEl = document.getElementById('modal_confirm_input');
    if (inputEl) inputEl.value = '';
    if (config.requireKeyword) {
      if (inputWrap) inputWrap.classList.remove('hidden');
    } else {
      if (inputWrap) inputWrap.classList.add('hidden');
    }

    modal.classList.remove('hidden');
  };

  window.closeActionModal = function () {
    const modal = document.getElementById('action-confirm-modal');
    if (modal) modal.classList.add('hidden');
    state.pendingAction = null;
  };

  window.confirmAndExecuteAction = async function () {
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

    window.closeActionModal();

    try {
      const baseUrl = getApiBaseUrl();
      const actionToken = window.sessionStorage.getItem('dashboardActionToken') || '';
      const headers = actionToken ? { 'X-Dashboard-Action-Token': actionToken } : {};
      const res = await fetch(`${baseUrl}/api/action/${actionName}?exchange=${targetEx}`, {
        method: 'POST',
        headers
      });
      if (res.status === 401) {
        const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요. 토큰은 이 브라우저 세션에만 저장됩니다.');
        if (!suppliedToken) throw new Error('원격 제어 인증이 필요합니다.');
        window.sessionStorage.setItem('dashboardActionToken', suppliedToken);
        alert('인증 토큰이 저장되었습니다. 안전 확인을 위해 명령을 다시 실행하세요.');
        return;
      }
      const result = await res.json();
      alert(formatActionResult(result, targetEx, state.enabledExchanges, res.ok));
      fetchStatus();
    } catch (err) {
      alert('명령 응답을 확인하지 못했습니다. 실제 실행 여부를 단정하지 말고 거래소별 상태와 REST 대사를 확인하세요.');
      fetchStatus();
    }
  };

  // Config Modal State & Handlers
  let cachedConfig = null;

  window.openConfigModal = async function () {
    const modal = document.getElementById('config-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    window.switchConfigTab('risk');
    const banner = document.getElementById('cfg-status-banner');
    if (banner) {
      banner.classList.add('hidden');
      banner.innerText = '';
    }

    try {
      const baseUrl = getApiBaseUrl();
      const ex = state.activeExchange === 'combined'
        ? ('upbit')
        : state.activeExchange;
      const [res, presetRes] = await Promise.all([
        fetch(`${baseUrl}/api/config`),
        fetch(`${baseUrl}/api/config/presets?exchange=${encodeURIComponent(ex)}`),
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
  };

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

  window.applySelectedPresetToForm = function () {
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
  };

  window.saveCurrentAsPreset = async function () {
    const payload = collectConfigFormPayload();
    if (!payload) return;
    const name = window.prompt('저장할 프리셋 이름을 입력하세요 (예: 업비트 단타 최적화)');
    if (!name || !name.trim()) return;

    try {
      const baseUrl = getApiBaseUrl();
      const actionToken = window.sessionStorage.getItem('dashboardActionToken') || '';
      const headers = { 'Content-Type': 'application/json' };
      if (actionToken) headers['X-Dashboard-Action-Token'] = actionToken;
      const ex = state.activeExchange === 'combined'
        ? ('upbit')
        : state.activeExchange;

      const res = await fetch(`${baseUrl}/api/config/presets`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ action: 'save', exchange: ex, name: name.trim(), settings: payload }),
      });
      if (res.status === 401) {
        const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요.');
        if (!suppliedToken) return;
        window.sessionStorage.setItem('dashboardActionToken', suppliedToken);
        return;
      }
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.message || `HTTP ${res.status}`);
      const listRes = await fetch(`${baseUrl}/api/config/presets?exchange=${encodeURIComponent(ex)}`);
      if (listRes.ok) {
        const listData = await listRes.json();
        renderPresetSelect(listData.presets || []);
      }
      showConfigBanner(`✅ ${data.message}`, 'success');
    } catch (err) {
      showConfigBanner(`프리셋 저장 실패: ${err.message}`, 'error');
    }
  };

  async function fetchConfigHistory() {
    try {
      const baseUrl = getApiBaseUrl();
      const ex = state.activeExchange === 'combined'
        ? ('upbit')
        : state.activeExchange;
      const res = await fetch(`${baseUrl}/api/config/history?exchange=${encodeURIComponent(ex)}&limit=30`);
      if (!res.ok) return;
      const data = await res.json();
      state.configHistory = Array.isArray(data.history) ? data.history : [];
      renderConfigHistoryPanel();
      if (state.lastData) {
        const d = selectDashboardStatus(state.lastData, state.activeExchange);
        if (d && d.daily_stats_history) {
          renderDailyPerformanceChart(d.daily_stats_history);
        }
      }
    } catch (_) {
      // 이력 조회 실패는 대시보드 본 흐름에 영향을 주지 않는다.
    }
  }

  function renderConfigHistoryPanel() {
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

  window.closeConfigModal = function () {
    const modal = document.getElementById('config-modal');
    if (modal) modal.classList.add('hidden');
  };

  window.switchConfigTab = function (tabName) {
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
  };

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

  // ESC 키로 설정 모달 닫기 지원
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      window.closeConfigModal();
    }
  });

  window.resetConfigDefaults = function () {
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
  };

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

  window.runConfigBacktest = async function () {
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
      const baseUrl = getApiBaseUrl();
      const actionToken = window.sessionStorage.getItem('dashboardActionToken') || '';
      const headers = { 'Content-Type': 'application/json' };
      if (actionToken) headers['X-Dashboard-Action-Token'] = actionToken;

      const ex = state.activeExchange === 'combined'
        ? ('upbit')
        : state.activeExchange;

      const res = await fetch(`${baseUrl}/api/backtest/run`, {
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
        window.sessionStorage.setItem('dashboardActionToken', suppliedToken);
        throw new Error('인증 토큰이 저장되었습니다. 다시 클릭해 실행하세요.');
      }

      const startRes = await res.json();
      if (!res.ok || !startRes.success) {
        throw new Error(startRes.message || `HTTP ${res.status}`);
      }

      const jobId = startRes.job_id;
      for (let attempt = 0; attempt < 90; attempt++) {
        await new Promise(r => setTimeout(r, 1000));
        const pollRes = await fetch(`${baseUrl}/api/backtest/status?job_id=${encodeURIComponent(jobId)}`);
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
  };

  window.saveAndApplyConfig = async function () {
    const saveBtn = document.getElementById('cfg-save-btn');
    const payload = collectConfigFormPayload();
    if (!payload) return;

    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.innerHTML = '<span>⏳</span><span>저장 중...</span>';
    }

    try {
      const baseUrl = getApiBaseUrl();
      const actionToken = window.sessionStorage.getItem('dashboardActionToken') || '';
      const headers = { 'Content-Type': 'application/json' };
      if (actionToken) headers['X-Dashboard-Action-Token'] = actionToken;

      const res = await fetch(`${baseUrl}/api/config`, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload)
      });

      if (res.status === 401) {
        const suppliedToken = window.prompt('원격 제어 토큰을 입력하세요. 토큰은 이 브라우저 세션에만 저장됩니다.');
        if (!suppliedToken) throw new Error('원격 제어 인증이 필요합니다.');
        window.sessionStorage.setItem('dashboardActionToken', suppliedToken);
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
        window.closeConfigModal();
        fetchStatus();
      }, 1200);

    } catch (err) {
      showConfigBanner(`❌ 저장 실패: ${err.message}`, 'error');
    } finally {
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.innerHTML = '<span>💾</span><span>저장 및 즉시 적용</span>';
      }
    }
  };

  // Tab Switcher
  window.switchStrategyTab = function (tab) {
    state.currentTab = tab;
    document.querySelectorAll('.tab-button').forEach(btn => btn.classList.remove('active'));
    const activeBtn = document.getElementById(`tab_${tab}`);
    if (activeBtn) activeBtn.classList.add('active');

    const secPos = document.getElementById('section_positions');
    const secCand = document.getElementById('section_candidates');

    if (tab === 'all') {
      if (secPos) secPos.style.display = 'block';
      if (secCand) secCand.style.display = 'block';
    } else if (tab === 'positions') {
      if (secPos) secPos.style.display = 'block';
      if (secCand) secCand.style.display = 'none';
    } else if (tab === 'candidates') {
      if (secPos) secPos.style.display = 'none';
      if (secCand) secCand.style.display = 'block';
    }
  };

  // Exchange Switcher
  window.switchExchange = function switchExchange(exchange) {
    const targetEx = canSelectExchange(exchange, state.lastData) ? exchange : state.defaultExchange;
    if (state.activeExchange !== targetEx) {
      // 늦게 도착한 이전 탭의 로그가 새 탭에 섞이지 않도록 조회 결과를 무효화한다.
      state.alertRequestId++;
      state.lastAlertFetchedAt = 0;
      state.cachedAlerts = [];
      applyAlertFiltersAndRender();
      window.closeChartModal();
    }
    state.activeExchange = targetEx;
    updateExchangeTabStyles(targetEx);
    renderDashboard(state.lastData);
    fetchConfigHistory();
    fetchStatus();
  };

  // Chart Modal Handler (TradingView 심볼 & 거래소 명시 연동)
  window.showChartModal = function (market, exchange) {
    const modal = document.getElementById('chart-modal');
    const container = document.getElementById('chart-container');
    const titleEl = document.getElementById('chart-coin-title');
    if (!modal || !container) return;

    state.selectedCoin = market;
    const cleanSymbol = market.replace('KRW-', '');

    // 거래소 판별: 파라미터 exchange > activeExchange > 기본값 upbit
    let targetEx = (exchange || state.activeExchange || 'upbit').toLowerCase();
    if (targetEx === 'combined') {
      targetEx = 'upbit';
    }
    const tvPrefix = 'UPBIT';
    const exNameKo = '업비트';

    if (titleEl) titleEl.innerText = `[${exNameKo}] ${market} 실시간 인터랙티브 차트 (TradingView)`;

    // 모바일 뷰포트 높이 비율에 맞춘 유연한 차트 위젯 높이 산출 (상단바/헤더 고려 300~440px)
    const isMobile = window.innerWidth < 640;
    const chartHeight = isMobile
      ? Math.min(Math.max(Math.floor(window.innerHeight * 0.58), 300), 440)
      : 480;

    container.innerHTML = `
      <div id="tradingview_widget" style="height: ${chartHeight}px; width: 100%;"></div>
    `;

    if (window.TradingView) {
      new window.TradingView.widget({
        autosize: true,
        symbol: `${tvPrefix}:${cleanSymbol}KRW`,
        interval: '15',
        timezone: 'Asia/Seoul',
        theme: 'dark',
        style: '1',
        locale: 'kr',
        toolbar_bg: '#0b0e14',
        enable_publishing: false,
        allow_symbol_change: true,
        container_id: 'tradingview_widget'
      });
    } else {
      container.innerHTML = `
        <div class="p-12 text-center text-slate-400">
          <p class="mb-2">트레이딩뷰 차트 로드 중...</p>
          <a href="https://www.tradingview.com/symbols/${cleanSymbol}KRW/" target="_blank" class="text-blue-400 hover:underline">TradingView에서 직접 보기 ↗</a>
        </div>
      `;
    }

    modal.classList.remove('hidden');
  };

  window.closeChartModal = function () {
    const modal = document.getElementById('chart-modal');
    if (modal) modal.classList.add('hidden');
  };

  // Setup Countdown and Periodic Polling with Page Visibility Optimization
  function setupPolling() {
    fetchStatus();

    function startInterval(intervalMs) {
      if (state.timerId && state.autoRefreshInterval === intervalMs) return;
      if (state.timerId) clearInterval(state.timerId);
      state.autoRefreshInterval = intervalMs;
      state.timerId = setInterval(fetchStatus, intervalMs);
    }

    function updatePollingCadence(triggerImmediate = false) {
      const shouldSlowDown = document.hidden || state.currentView !== 'dashboard';
      const targetMs = shouldSlowDown ? 15000 : 5000;
      startInterval(targetMs);
      if (!shouldSlowDown && triggerImmediate) {
        state.countdown = 5;
        const cdEl = document.getElementById('refresh-countdown');
        if (cdEl) cdEl.innerText = '5s';
        if (state.lastData) renderDashboard(state.lastData);
        fetchStatus();
      }
    }

    state.updatePollingCadence = updatePollingCadence;
    updatePollingCadence(false);

    state.countdownTimer = setInterval(() => {
      if (document.hidden || state.currentView !== 'dashboard') return; // 백그라운드/비-대시보드 뷰에서는 불필요한 카운트다운 렌더링 생략
      if (state.lastData) {
        const context = getDashboardContext(state.lastData, state.activeExchange);
        if (state.statusDisplaySignature !== getStatusDisplaySignature(context)) {
          renderDashboard(state.lastData);
        } else {
          renderStatusOverview(context, Boolean(selectDashboardStatus(state.lastData, state.activeExchange) && context.available > 0));
        }
      }
      state.countdown = Math.max(0, state.countdown - 1);
      const cdEl = document.getElementById('refresh-countdown');
      if (cdEl) cdEl.innerText = `${state.countdown}s`;
      if (state.countdown === 0) state.countdown = 5;
    }, 1000);

    // Page Visibility API: 탭이 숨겨지면 15초로 완화, 탭으로 복귀 시 즉시 갱신 후 5초 복원
    document.addEventListener('visibilitychange', () => {
      updatePollingCadence(!document.hidden);
    });
  }

  // ==========================================================================
  // 일일 퀀트 보고서 (Daily Quant Report) 뷰어 엔진 (/src/utils/markdown.js 공용 사용)
  // ==========================================================================

  function switchView(viewName, targetParam) {
    state.currentView = viewName;
    const dashView = document.getElementById('view-dashboard');
    const repView = document.getElementById('view-report');
    const analysisView = document.getElementById('view-analysis-24h');
    const analyticsView = document.getElementById('view-analytics');
    const navDashBtn = document.getElementById('view_nav_dashboard');
    const navRepBtn = document.getElementById('view_nav_report');
    const navAnalysisBtn = document.getElementById('view_nav_analysis_24h');
    const navAnalyticsBtn = document.getElementById('view_nav_analytics');

    const activeNavClass = "px-3 py-1.5 rounded-lg text-xs font-bold transition bg-indigo-600 text-white inline-flex items-center gap-1.5 shadow-sm";
    const inactiveNavClass = "px-3 py-1.5 rounded-lg text-xs font-bold transition text-slate-400 hover:text-white inline-flex items-center gap-1.5";

    if (viewName === 'analytics') {
      if (dashView) dashView.classList.add('hidden');
      if (repView) repView.classList.add('hidden');
      if (analysisView) analysisView.classList.add('hidden');
      if (analyticsView) analyticsView.classList.remove('hidden');

      if (navDashBtn) navDashBtn.className = inactiveNavClass;
      if (navRepBtn) navRepBtn.className = inactiveNavClass;
      if (navAnalysisBtn) navAnalysisBtn.className = inactiveNavClass;
      if (navAnalyticsBtn) navAnalyticsBtn.className = activeNavClass;

      fetchStrategyAnalytics(state.analyticsDays);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } else if (viewName === 'analysis-24h' || viewName === 'analysis24h') {
      if (dashView) dashView.classList.add('hidden');
      if (repView) repView.classList.add('hidden');
      if (analyticsView) analyticsView.classList.add('hidden');
      if (analysisView) analysisView.classList.remove('hidden');

      if (navDashBtn) navDashBtn.className = inactiveNavClass;
      if (navRepBtn) navRepBtn.className = inactiveNavClass;
      if (navAnalyticsBtn) navAnalyticsBtn.className = inactiveNavClass;
      if (navAnalysisBtn) navAnalysisBtn.className = activeNavClass;

      if (state.analysis24hList.length === 0) {
        fetchAnalysis24hList(targetParam);
      } else if (targetParam) {
        loadAnalysis24h(targetParam);
      }
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } else if (viewName === 'report') {
      if (dashView) dashView.classList.add('hidden');
      if (analysisView) analysisView.classList.add('hidden');
      if (analyticsView) analyticsView.classList.add('hidden');
      if (repView) repView.classList.remove('hidden');

      if (navDashBtn) navDashBtn.className = inactiveNavClass;
      if (navAnalysisBtn) navAnalysisBtn.className = inactiveNavClass;
      if (navAnalyticsBtn) navAnalyticsBtn.className = inactiveNavClass;
      if (navRepBtn) navRepBtn.className = activeNavClass;

      if (state.reportList.length === 0) {
        fetchReportList(targetParam);
      } else if (targetParam) {
        loadReport(targetParam);
      }
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } else {
      if (repView) repView.classList.add('hidden');
      if (analysisView) analysisView.classList.add('hidden');
      if (analyticsView) analyticsView.classList.add('hidden');
      if (dashView) dashView.classList.remove('hidden');

      if (navRepBtn) navRepBtn.className = inactiveNavClass;
      if (navAnalysisBtn) navAnalysisBtn.className = inactiveNavClass;
      if (navAnalyticsBtn) navAnalyticsBtn.className = inactiveNavClass;
      if (navDashBtn) navDashBtn.className = activeNavClass;

      if (window.location.hash.startsWith('#report') || window.location.hash.startsWith('#analysis-24h') || window.location.hash.startsWith('#analytics')) {
        history.replaceState(null, '', window.location.pathname);
      }
    }
    if (state.updatePollingCadence) {
      state.updatePollingCadence(viewName !== 'analytics' && viewName !== 'analysis-24h' && viewName !== 'analysis24h' && viewName !== 'report');
    }
  }

  function getReportEndpoints(reportType) {
    if (reportType === 'market_context') {
      return {
        listPath: '/api/market-context-reports',
        itemPath: '/api/market-context-report',
        defaultTitle: '통합형 외부 시장 환경 + 봇 대응 복기 리포트',
        emptyMsg: '현재 확인 가능한 외부 시장 + 봇 대응 복기 보고서 파일이 없습니다.',
      };
    }
    return {
      listPath: '/api/reports',
      itemPath: '/api/report',
      defaultTitle: '암호화폐 퀀트 매매 성과 분석 보고서',
      emptyMsg: '현재 확인 가능한 일일 퀀트 보고서 파일이 없습니다.',
    };
  }

  function updateReportTypeButtons() {
    const quantBtn = document.getElementById('report-type-quant-btn');
    const marketBtn = document.getElementById('report-type-market-btn');
    const activeCls = 'px-2.5 py-1 rounded-lg text-xs font-bold bg-indigo-600 text-white transition';
    const inactiveCls = 'px-2.5 py-1 rounded-lg text-xs font-bold text-slate-300 hover:text-white transition';
    if (quantBtn) quantBtn.className = state.currentReportType === 'quant' ? activeCls : inactiveCls;
    if (marketBtn) marketBtn.className = state.currentReportType === 'market_context' ? activeCls : inactiveCls;
  }

  function setReportType(reportType, selectDate) {
    const normalized = reportType === 'market_context' ? 'market_context' : 'quant';
    state.currentReportType = normalized;
    state.currentReportDate = '';
    state.currentReportData = null;
    updateReportTypeButtons();
    fetchReportList(selectDate || '');
  }

  async function fetchReportList(selectDate) {
    updateReportTypeButtons();
    const cfg = getReportEndpoints(state.currentReportType);
    try {
      const res = await fetch(getApiBaseUrl() + cfg.listPath);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.reportList = data.reports || [];

      const selectEl = document.getElementById('report-date-select');
      if (selectEl) {
        selectEl.innerHTML = '';
        if (state.reportList.length === 0) {
          selectEl.innerHTML = '<option value="">등록된 보고서가 없습니다</option>';
        } else {
          state.reportList.forEach((rep, idx) => {
            const opt = document.createElement('option');
            opt.value = rep.raw_date;
            opt.textContent = `${rep.date}${idx === 0 ? ' (최신)' : ''} [${formatFileSize(rep.size)}]`;
            selectEl.appendChild(opt);
          });
        }
      }

      let target = selectDate;
      if (!target && state.reportList.length > 0) {
        target = state.reportList[0].raw_date;
      }
      if (target) {
        loadReport(target);
      } else {
        const loadingEl = document.getElementById('report-loading');
        const errorEl = document.getElementById('report-error');
        const errorMsg = document.getElementById('report-error-msg');
        if (loadingEl) loadingEl.classList.add('hidden');
        if (errorEl) errorEl.classList.remove('hidden');
        if (errorMsg) errorMsg.textContent = cfg.emptyMsg;
      }
    } catch (err) {
      console.error('보고서 목록 로드 오류:', err);
      const loadingEl = document.getElementById('report-loading');
      const errorEl = document.getElementById('report-error');
      const errorMsg = document.getElementById('report-error-msg');
      if (loadingEl) loadingEl.classList.add('hidden');
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = `보고서 목록을 가져오는 데 실패했습니다: ${err.message}`;
    }
  }

  async function loadReport(target) {
    state.isReportLoading = true;
    const loadingEl = document.getElementById('report-loading');
    const errorEl = document.getElementById('report-error');
    const errorMsg = document.getElementById('report-error-msg');
    const bodyEl = document.getElementById('report-content-body');
    const selectEl = document.getElementById('report-date-select');
    const prevBtn = document.getElementById('report-prev-btn');
    const nextBtn = document.getElementById('report-next-btn');

    if (loadingEl) loadingEl.classList.remove('hidden');
    if (errorEl) errorEl.classList.add('hidden');
    if (bodyEl) bodyEl.classList.add('hidden');

    const cfg = getReportEndpoints(state.currentReportType);
    try {
      const param = target ? `?date=${encodeURIComponent(target)}` : '';
      const res = await fetch(getApiBaseUrl() + cfg.itemPath + param);
      const data = await res.json();

      if (!res.ok || !data.success) {
        throw new Error(data.message || `HTTP ${res.status}`);
      }

      state.currentReportData = data;
      state.currentReportDate = data.raw_date || target;

      if (selectEl && state.currentReportDate) {
        selectEl.value = state.currentReportDate;
      }

      // 메타 정보 표시
      const titleEl = document.getElementById('report-header-title');
      const dateEl = document.getElementById('report-meta-date');
      const filenameEl = document.getElementById('report-meta-filename');
      const sizeEl = document.getElementById('report-meta-size');
      const mtimeEl = document.getElementById('report-meta-mtime');

      if (titleEl) titleEl.textContent = data.title || cfg.defaultTitle;
      if (dateEl) dateEl.textContent = data.date || '-';
      if (filenameEl) {
        filenameEl.textContent = data.filename || '-';
        filenameEl.title = data.filename || '-';
      }
      if (sizeEl) sizeEl.textContent = formatFileSize(data.size);
      if (mtimeEl) {
        const d = data.mtime ? new Date(data.mtime * 1000) : new Date();
        mtimeEl.textContent = d.toLocaleString('ko-KR');
      }

      // 마크다운 파싱 및 본문 주입
      if (bodyEl) {
        const rawHtml = renderMarkdown(data.content);
        bodyEl.innerHTML = rawHtml;

        // 테이블 요소들을 가로 스크롤 컨테이너로 감싸기
        const tables = bodyEl.querySelectorAll('table');
        tables.forEach(tbl => {
          if (!tbl.parentElement.classList.contains('table-container')) {
            const wrapper = document.createElement('div');
            wrapper.className = 'table-container';
            tbl.parentNode.insertBefore(wrapper, tbl);
            wrapper.appendChild(tbl);
          }
        });

        bodyEl.classList.remove('hidden');
      }

      // 이전/다음 날짜 버튼 상태 업데이트
      const currIdx = state.reportList.findIndex(r => r.raw_date === state.currentReportDate);
      if (currIdx !== -1) {
        if (prevBtn) prevBtn.disabled = (currIdx >= state.reportList.length - 1);
        if (nextBtn) nextBtn.disabled = (currIdx <= 0);
      }

      // URL 해시 갱신
      if (state.currentView === 'report') {
        const typeSuffix = state.currentReportType === 'market_context' ? '&type=market_context' : '';
        history.replaceState(null, '', `#report?date=${state.currentReportDate}${typeSuffix}`);
      }

    } catch (err) {
      console.error('보고서 로드 오류:', err);
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = err.message || '보고서를 불러올 수 없습니다.';
    } finally {
      state.isReportLoading = false;
      if (loadingEl) loadingEl.classList.add('hidden');
    }
  }

  function navigateReport(delta) {
    if (!state.reportList || state.reportList.length === 0) return;
    const currIdx = state.reportList.findIndex(r => r.raw_date === state.currentReportDate);
    if (currIdx === -1) return;
    // delta = -1: 과거 보고서(리스트상 index + 1)
    // delta = 1: 최신 보고서(리스트상 index - 1)
    const targetIdx = delta === -1 ? currIdx + 1 : currIdx - 1;
    if (targetIdx >= 0 && targetIdx < state.reportList.length) {
      loadReport(state.reportList[targetIdx].raw_date);
    }
  }

  function copyReportMarkdown() {
    if (!state.currentReportData || !state.currentReportData.content) {
      alert('복사할 보고서 내용이 없습니다.');
      return;
    }
    navigator.clipboard.writeText(state.currentReportData.content)
      .then(() => alert('일일 퀀트 보고서 마크다운 원문이 클립보드에 복사되었습니다.'))
      .catch(() => alert('클립보드 복사에 실패했습니다.'));
  }

  function downloadReportMarkdown() {
    if (!state.currentReportData || !state.currentReportData.content) {
      alert('다운로드할 보고서 데이터가 없습니다.');
      return;
    }
    const blob = new Blob([state.currentReportData.content], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = state.currentReportData.filename || 'daily_quant_report.md';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  function openReportInNewTab() {
    const query = [];
    if (state.currentReportDate) query.push(`date=${encodeURIComponent(state.currentReportDate)}`);
    if (state.currentReportType === 'market_context') query.push('type=market_context');
    const qs = query.length > 0 ? `?${query.join('&')}` : '';
    window.open(`/reports.html${qs}`, '_blank');
  }

  // --- 24h 종목 시세 흐름 및 전략 분석 보고서 관련 로직 ---
  async function fetchAnalysis24hList(selectTarget) {
    try {
      const res = await fetch(getApiBaseUrl() + '/api/analysis-24h');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.analysis24hList = data.reports || [];

      const selectEl = document.getElementById('analysis-24h-select');
      if (selectEl) {
        selectEl.innerHTML = '';
        if (state.analysis24hList.length === 0) {
          selectEl.innerHTML = '<option value="">24h 디렉터리에 분석 보고서가 없습니다</option>';
        } else {
          state.analysis24hList.forEach((rep, idx) => {
            const opt = document.createElement('option');
            opt.value = rep.filename;
            // 파일명 접미사로 거래소를 구분해 기존 응답 필드는 유지한다.
            const exchangeMatch = rep.filename.match(/_(BITHUMB|UPBIT)\.md$/);
            opt.textContent = `[${exchangeMatch ? exchangeMatch[1] + " / " : ""}${rep.symbol}] ${rep.title} (최신: ${rep.date}) [${formatFileSize(rep.size)}]`;
            selectEl.appendChild(opt);
          });
        }
      }

      let target = selectTarget;
      if (!target && state.analysis24hList.length > 0) {
        target = state.analysis24hList[0].filename;
      }
      if (target) {
        loadAnalysis24h(target);
      } else {
        const loadingEl = document.getElementById('analysis-24h-loading');
        const errorEl = document.getElementById('analysis-24h-error');
        const errorMsg = document.getElementById('analysis-24h-error-msg');
        if (loadingEl) loadingEl.classList.add('hidden');
        if (errorEl) errorEl.classList.remove('hidden');
        if (errorMsg) errorMsg.textContent = '현재 확인 가능한 24h 종목 분석 보고서 파일이 없습니다.';
      }
    } catch (err) {
      console.error('24h 보고서 목록 로드 오류:', err);
      const loadingEl = document.getElementById('analysis-24h-loading');
      const errorEl = document.getElementById('analysis-24h-error');
      const errorMsg = document.getElementById('analysis-24h-error-msg');
      if (loadingEl) loadingEl.classList.add('hidden');
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = `24h 보고서 목록을 가져오는 데 실패했습니다: ${err.message}`;
    }
  }

  async function loadAnalysis24h(target) {
    state.isAnalysis24hLoading = true;
    const loadingEl = document.getElementById('analysis-24h-loading');
    const errorEl = document.getElementById('analysis-24h-error');
    const errorMsg = document.getElementById('analysis-24h-error-msg');
    const bodyEl = document.getElementById('analysis-24h-content-body');
    const selectEl = document.getElementById('analysis-24h-select');

    if (loadingEl) loadingEl.classList.remove('hidden');
    if (errorEl) errorEl.classList.add('hidden');
    if (bodyEl) bodyEl.classList.add('hidden');

    try {
      const param = target ? `?file=${encodeURIComponent(target)}` : '';
      const res = await fetch(getApiBaseUrl() + '/api/analysis-24h' + param);
      const data = await res.json();

      if (!res.ok || !data.success) {
        throw new Error(data.message || `HTTP ${res.status}`);
      }

      state.currentAnalysis24hData = data;
      state.currentAnalysis24hTarget = data.filename || target;

      if (selectEl && state.currentAnalysis24hTarget) {
        selectEl.value = state.currentAnalysis24hTarget;
      }

      // 메타 정보 표시
      const titleEl = document.getElementById('analysis-24h-header-title');
      const symbolBadge = document.getElementById('analysis-24h-badge-symbol');
      const symbolMeta = document.getElementById('analysis-24h-meta-symbol');
      const dateEl = document.getElementById('analysis-24h-meta-date');
      const filenameEl = document.getElementById('analysis-24h-meta-filename');
      const sizeEl = document.getElementById('analysis-24h-meta-size');

      if (titleEl) titleEl.textContent = data.title || `${data.symbol} 24시간 시세 분석 보고서`;
      if (symbolBadge) symbolBadge.textContent = data.symbol || '-';
      if (symbolMeta) symbolMeta.textContent = data.symbol || '-';
      if (dateEl) dateEl.textContent = data.date || '-';
      if (filenameEl) {
        filenameEl.textContent = data.filename || '-';
        filenameEl.title = data.filename || '-';
      }
      if (sizeEl) sizeEl.textContent = formatFileSize(data.size);

      // 마크다운 파싱 및 본문 주입
      if (bodyEl) {
        const rawHtml = renderMarkdown(data.content);
        bodyEl.innerHTML = rawHtml;

        const tables = bodyEl.querySelectorAll('table');
        tables.forEach(tbl => {
          if (!tbl.parentElement.classList.contains('table-container')) {
            const wrapper = document.createElement('div');
            wrapper.className = 'table-container';
            tbl.parentNode.insertBefore(wrapper, tbl);
            wrapper.appendChild(tbl);
          }
        });

        bodyEl.classList.remove('hidden');
      }

      updateAnalysis24hNavButtons();
    } catch (err) {
      console.error('24h 보고서 내용 로드 오류:', err);
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = err.message || '24h 보고서 데이터를 불러오지 못했습니다.';
    } finally {
      state.isAnalysis24hLoading = false;
      if (loadingEl) loadingEl.classList.add('hidden');
    }
  }

  function updateAnalysis24hNavButtons() {
    const prevBtn = document.getElementById('analysis-24h-prev-btn');
    const nextBtn = document.getElementById('analysis-24h-next-btn');
    if (!state.analysis24hList || state.analysis24hList.length === 0) {
      if (prevBtn) prevBtn.disabled = true;
      if (nextBtn) nextBtn.disabled = true;
      return;
    }

    const currentIndex = state.analysis24hList.findIndex(r => r.filename === state.currentAnalysis24hTarget);
    if (currentIndex === -1) {
      if (prevBtn) prevBtn.disabled = true;
      if (nextBtn) nextBtn.disabled = true;
      return;
    }

    if (prevBtn) prevBtn.disabled = (currentIndex >= state.analysis24hList.length - 1);
    if (nextBtn) nextBtn.disabled = (currentIndex <= 0);
  }

  function navigateAnalysis24h(direction) {
    if (!state.analysis24hList || state.analysis24hList.length === 0) return;
    const currentIndex = state.analysis24hList.findIndex(r => r.filename === state.currentAnalysis24hTarget);
    if (currentIndex === -1) return;

    const nextIndex = currentIndex - direction;
    if (nextIndex >= 0 && nextIndex < state.analysis24hList.length) {
      const nextTarget = state.analysis24hList[nextIndex].filename;
      loadAnalysis24h(nextTarget);
    }
  }

  function copyAnalysis24hMarkdown() {
    if (!state.currentAnalysis24hData || !state.currentAnalysis24hData.content) {
      alert('복사할 24h 보고서 내용이 아직 로드되지 않았습니다.');
      return;
    }
    navigator.clipboard.writeText(state.currentAnalysis24hData.content)
      .then(() => alert('24h 분석 보고서 마크다운 원문이 클립보드에 복사되었습니다.'))
      .catch(err => {
        console.error('복사 실패:', err);
        const textarea = document.createElement('textarea');
        textarea.value = state.currentAnalysis24hData.content;
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand('copy');
        document.body.removeChild(textarea);
        alert('24h 분석 보고서 마크다운 원문이 클립보드에 복사되었습니다.');
      });
  }

  function downloadAnalysis24hMarkdown() {
    if (!state.currentAnalysis24hData || !state.currentAnalysis24hData.content) {
      alert('다운로드할 24h 보고서 데이터가 없습니다.');
      return;
    }
    const blob = new Blob([state.currentAnalysis24hData.content], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = state.currentAnalysis24hData.filename || 'analysis_24h.md';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  function openAnalysis24hInNewTab() {
    const fileParam = state.currentAnalysis24hTarget ? `?file=${encodeURIComponent(state.currentAnalysis24hTarget)}` : '';
    window.open(`/analysis_24h.html${fileParam}`, '_blank');
  }

  async function fetchStrategyAnalytics(days, forceRefresh = false) {
    if (state.isAnalyticsLoading) return;
    const dVal = Number.isFinite(Number(days)) ? Number(days) : 14;
    const ex = state.activeExchange === 'combined'
      ? ('upbit')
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

  function renderAnalyticsAdvisor(data) {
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

  window.runAnalyticsAdvisor = async function (refresh = false) {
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
      const baseUrl = getApiBaseUrl();
      const res = await fetch(`${baseUrl}/api/analytics/advisor?exchange=${encodeURIComponent(ex)}&days=${dVal}&refresh=${refresh ? 'true' : 'false'}`);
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
  };

  window.runAdvisorBacktest = async function () {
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
      const baseUrl = getApiBaseUrl();
      const actionToken = window.sessionStorage.getItem('dashboardActionToken') || '';
      const headers = { 'Content-Type': 'application/json' };
      if (actionToken) headers['X-Dashboard-Action-Token'] = actionToken;
      const ex = advisor.exchange || (state.activeExchange === 'combined' ? 'upbit' : state.activeExchange);

      const res = await fetch(`${baseUrl}/api/backtest/run`, {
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
        window.sessionStorage.setItem('dashboardActionToken', suppliedToken);
        throw new Error('인증 토큰이 저장되었습니다. 다시 클릭해 실행하세요.');
      }
      const startRes = await res.json();
      if (!res.ok || !startRes.success) {
        throw new Error(startRes.message || `HTTP ${res.status}`);
      }
      const jobId = startRes.job_id;
      for (let attempt = 0; attempt < 90; attempt++) {
        await new Promise(r => setTimeout(r, 1000));
        const pollRes = await fetch(`${baseUrl}/api/backtest/status?job_id=${encodeURIComponent(jobId)}`);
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
  };

  function renderAnalyticsGroupList(containerId, items) {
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

  function renderStrategyAnalytics(funnelData, kpiData) {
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

  function checkHashRoute() {
    const hash = window.location.hash;
    if (hash.startsWith('#analytics')) {
      switchView('analytics');
    } else if (hash.startsWith('#analysis-24h') || hash.startsWith('#analysis24h')) {
      const match = hash.match(/file=([^&]+)/) || hash.match(/symbol=([^&]+)/);
      const target = match ? decodeURIComponent(match[1]) : '';
      switchView('analysis-24h', target);
    } else if (hash.startsWith('#report')) {
      const dateMatch = hash.match(/date=([^&]+)/);
      const typeMatch = hash.match(/type=([^&]+)/);
      const targetDate = dateMatch ? decodeURIComponent(dateMatch[1]) : '';
      const targetType = typeMatch && decodeURIComponent(typeMatch[1]) === 'market_context' ? 'market_context' : 'quant';
      state.currentReportType = targetType;
      updateReportTypeButtons();
      switchView('report', targetDate);
    } else if (state.currentView === 'report' || state.currentView === 'analysis-24h') {
      switchView('dashboard');
    }
  }

  // 전역 노출 바인딩
  window.switchView = switchView;
  window.setReportType = setReportType;
  window.onReportDateSelect = (val) => loadReport(val);
  window.navigateReport = navigateReport;
  window.refreshCurrentReport = () => loadReport(state.currentReportDate);
  window.copyReportMarkdown = copyReportMarkdown;
  window.downloadReportMarkdown = downloadReportMarkdown;
  window.openReportInNewTab = openReportInNewTab;

  window.onAnalysis24hSelect = (val) => loadAnalysis24h(val);
  window.navigateAnalysis24h = navigateAnalysis24h;
  window.refreshCurrentAnalysis24h = () => loadAnalysis24h(state.currentAnalysis24hTarget);
  window.copyAnalysis24hMarkdown = copyAnalysis24hMarkdown;
  window.downloadAnalysis24hMarkdown = downloadAnalysis24hMarkdown;
  window.openAnalysis24hInNewTab = openAnalysis24hInNewTab;
  window.onAnalyticsDaysChange = (val) => {
    state.analyticsDays = Number(val || 0);
    fetchStrategyAnalytics(state.analyticsDays);
  };
  window.refreshStrategyAnalytics = () => fetchStrategyAnalytics(state.analyticsDays, true);

  // Initialize on DOM Ready
  document.addEventListener('DOMContentLoaded', () => {
    window.switchExchange(state.defaultExchange || 'upbit');
    setupPolling();
    fetchConfigHistory();

    // 초기 해시 라우팅 확인
    checkHashRoute();
    window.addEventListener('hashchange', checkHashRoute);

    // 모바일 화면 회전 및 브라우저 창 리사이즈 시 14일 자산 Canvas 차트 선명하게 재계산
    let resizeTimer = null;
    function handleResize() {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        const d = selectDashboardStatus(state.lastData, state.activeExchange);
        if (Array.isArray(d?.daily_stats_history)) renderDailyPerformanceChart(d.daily_stats_history);
      }, 150);
    }
    window.addEventListener('resize', handleResize);
    window.addEventListener('orientationchange', handleResize);

    // 의사결정 피드 필터 버튼 바인딩
    document.querySelectorAll('.decision-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextFilter = btn.getAttribute('data-decision-filter') || 'ALL';
        state.decisionFilter = nextFilter;
        document.querySelectorAll('.decision-filter-btn').forEach((b) => {
          const isActive = b.getAttribute('data-decision-filter') === nextFilter;
          b.className = isActive
            ? 'decision-filter-btn px-2.5 py-1 rounded-lg text-xs font-medium bg-blue-600 text-white'
            : 'decision-filter-btn px-2.5 py-1 rounded-lg text-xs font-medium bg-slate-800 text-slate-300 hover:bg-slate-700';
        });
        if (state.lastData) {
          renderDashboard(state.lastData);
        }
      });
    });

    // 이상 로그 수준 필터 및 키워드 검색 바인딩
    document.querySelectorAll('.alert-level-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextLevel = btn.getAttribute('data-alert-level') || 'ALL';
        state.alertLevelFilter = nextLevel;
        document.querySelectorAll('.alert-level-btn').forEach((b) => {
          const isActive = b.getAttribute('data-alert-level') === nextLevel;
          b.className = isActive
            ? 'alert-level-btn px-2 py-1 rounded-lg text-[11px] font-medium bg-blue-600 text-white'
            : 'alert-level-btn px-2 py-1 rounded-lg text-[11px] font-medium bg-slate-800 text-slate-300 hover:bg-slate-700';
        });
        applyAlertFiltersAndRender();
      });
    });

    const alertSearchEl = document.getElementById('alerts_keyword_input');
    if (alertSearchEl) {
      alertSearchEl.addEventListener('input', (e) => {
        state.alertKeyword = e.target.value || '';
        applyAlertFiltersAndRender();
      });
    }

    // 인라인 onclick XSS 방지를 위한 차트 모달 이벤트 위임
    document.addEventListener('click', (e) => {
      const target = e.target && e.target.closest ? e.target.closest('[data-chart-market]') : null;
      if (!target) return;
      const market = target.getAttribute('data-chart-market');
      const exchange = target.getAttribute('data-chart-exchange') || state.activeExchange;
      if (market && typeof window.showChartModal === 'function') {
        window.showChartModal(market, exchange);
      }
    });
  });

})();
