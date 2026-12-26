// 대시보드 SPA 공용 상태 및 거래소 표시명 단일 원본

export const exchangeNames = { combined: '통합', upbit: '업비트' };

/**
 * 대시보드 전역 상태 초기 객체를 생성한다.
 * @returns {Record<string, any>}
 */
export function createInitialState() {
  return {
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
    configHistory: [],
  };
}

export const state = createInitialState();
