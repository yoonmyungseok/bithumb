// AI Quant Trading Pro - Single Page Application Engine
import { escapeHtml, sanitizeHtml } from '/src/utils/sanitize.js';
import { state, exchangeNames } from '/src/modules/state.js';
import {
  getApiBaseUrl,
  getStoredActionToken,
  setStoredActionToken,
  buildActionAuthHeaders,
  apiFetch,
} from '/src/modules/api.js';
import {
  renderPositionsTable,
  renderDecisionFeed,
  renderCandidatesTable,
  renderConfirmedFillReport,
  renderRecentTradesTable,
  renderOrderJournalTable,
} from '/src/modules/portfolio.js';
import {
  fetchStrategyAnalytics,
  runAnalyticsAdvisor,
  runAdvisorBacktest,
} from '/src/modules/analytics.js';
import {
  initSettingsHandlers,
  updateActionTarget,
  triggerAction,
  closeActionModal,
  confirmAndExecuteAction,
  openConfigModal,
  applySelectedPresetToForm,
  saveCurrentAsPreset,
  fetchConfigHistory,
  closeConfigModal,
  switchConfigTab,
  resetConfigDefaults,
  runConfigBacktest,
  saveAndApplyConfig,
} from '/src/modules/settings.js';
import {
  renderDailyPerformanceChart,
  renderDailyHistoryTable,
  showChartModal,
  closeChartModal,
} from '/src/modules/charts.js';
import {
  updateReportTypeButtons,
  setReportType,
  fetchReportList,
  loadReport,
  navigateReport,
  copyReportMarkdown,
  downloadReportMarkdown,
  openReportInNewTab,
  fetchAnalysis24hList,
  loadAnalysis24h,
  navigateAnalysis24h,
  copyAnalysis24hMarkdown,
  downloadAnalysis24hMarkdown,
  openAnalysis24hInNewTab,
} from '/src/modules/reports.js';
import {
  formatKrw,
  formatStatusTime,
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

  // State & API Helper는 /src/modules/state.js, /src/modules/api.js 사용
  // Formatters (/src/modules/formatters.js 공용 사용)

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
      const reqHeaders = buildActionAuthHeaders({ 'Accept': 'application/json' });
      let res = await apiFetch('/api/status', {
        headers: reqHeaders,
        signal: controller.signal,
        cache: 'no-store',
      });
      if (res.status === 401 && !state._authPromptDismissed) {
        const entered = window.prompt('원격 대시보드 API 인증 토큰(DASHBOARD_ACTION_TOKEN)을 입력하세요:');
        if (entered && entered.trim()) {
          setStoredActionToken(entered.trim());
          reqHeaders['X-Dashboard-Action-Token'] = getStoredActionToken();
          res = await apiFetch('/api/status', {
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
      const res = await apiFetch(`/api/alerts?exchange=${encodeURIComponent(exchange)}`, {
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

      // 리포트 용도별 Gemini 성공/실패율 (트레이딩 호출과 분리 집계, 기록이 있을 때만 표시)
      if (modelListEl) {
        const contextsObj = (gData.contexts && typeof gData.contexts === 'object') ? gData.contexts : {};
        const ctxRows = Object.entries(contextsObj).filter(([, st]) => Number(st?.calls || 0) > 0);
        if (ctxRows.length) {
          const divider = document.createElement('div');
          divider.className = 'pt-1 mt-1 border-t border-slate-800/60 text-slate-500';
          divider.textContent = '📊 리포트 용도별';
          modelListEl.appendChild(divider);
          ctxRows.forEach(([ctx, st]) => {
            const ctxCalls = Number(st.calls || 0);
            const ctxSucc = Number(st.success || 0);
            const ctxFailed = Number(st.failed !== undefined ? st.failed : Math.max(0, ctxCalls - ctxSucc));
            const ctxPct = Number(st.failure_rate_pct !== undefined ? st.failure_rate_pct : (ctxCalls ? (ctxFailed / ctxCalls) * 100 : 0));
            const row = document.createElement('div');
            const label = document.createElement('div');
            const name = document.createElement('span');
            const ratio = document.createElement('span');
            row.className = 'space-y-1';
            label.className = 'flex justify-between gap-2 text-slate-400';
            name.className = 'min-w-0 truncate font-medium text-sky-300/90';
            name.textContent = `📊 ${st.label || ctx}`;
            ratio.className = ctxFailed > 0 ? 'shrink-0 font-medium text-rose-300' : 'shrink-0 font-medium text-slate-300';
            ratio.textContent = `성공 ${ctxSucc.toLocaleString()} · 실패 ${ctxFailed.toLocaleString()} (${ctxPct.toFixed(1)}%)`;
            label.append(name, ratio);
            row.append(label);
            modelListEl.appendChild(row);
          });
        }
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

  // Render Positions Table, Decision Feed, Candidates Table → /src/modules/portfolio.js
  // Render Daily Performance Chart & Daily History Table → /src/modules/charts.js

  // Render Confirmed Fill Report, Recent Trades, Order Journal → /src/modules/portfolio.js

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

  // Quick Action Modal & Config Modal → /src/modules/settings.js
  initSettingsHandlers({
    fetchStatus,
    selectDashboardStatus,
    renderDailyPerformanceChart,
  });
  window.updateActionTarget = updateActionTarget;
  window.triggerAction = triggerAction;
  window.closeActionModal = closeActionModal;
  window.confirmAndExecuteAction = confirmAndExecuteAction;
  window.openConfigModal = openConfigModal;
  window.applySelectedPresetToForm = applySelectedPresetToForm;
  window.saveCurrentAsPreset = saveCurrentAsPreset;
  window.closeConfigModal = closeConfigModal;
  window.switchConfigTab = switchConfigTab;
  window.resetConfigDefaults = resetConfigDefaults;
  window.runConfigBacktest = runConfigBacktest;
  window.saveAndApplyConfig = saveAndApplyConfig;

  // ESC 키로 설정 모달 닫기 지원
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      window.closeConfigModal();
    }
  });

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

  // Chart Modal Handler → /src/modules/charts.js
  window.showChartModal = showChartModal;
  window.closeChartModal = closeChartModal;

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

  // 일일 퀀트/외부 시장 보고서 & 24h 종목 분석 보고서 뷰 → /src/modules/reports.js
  // Strategy Analytics, AI Advisor & Advisor Backtest → /src/modules/analytics.js
  window.runAnalyticsAdvisor = runAnalyticsAdvisor;
  window.runAdvisorBacktest = runAdvisorBacktest;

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
