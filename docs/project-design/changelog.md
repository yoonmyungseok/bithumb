# 변경 이력

## 2027-01-01 Groq 시장 분석 호출 관측

- Groq `market_intelligence` HTTP 시도의 시작 UTC·모델·응답 상태를 로그로 구분해 시간대별 429 분석을 지원한다. 호출 간격과 매매 판단은 변경하지 않았다.

## 2027-01-01 로컬 LLM 제거 및 관찰 5종 Gemini 전환

- 로컬 Ollama 모듈(`src/local_llm_provider.py`, `src/local_llm_telemetry.py`)과 `LOCAL_LLM_*`·`ANALYSIS_24H_PREFER_LOCAL_LLM` 분기를 삭제하고, 관찰 작업 공용 어댑터 `src/gemini_observer.py`(`GeminiObserverProvider`, Flash-Lite 2종 순차 시도·`x-goog-api-key` 헤더·`GeminiTelemetry` 시도 기록)를 추가했다.
- 전략 진단(`analytics_advisor.py`), 거래 사후 복기(`trade_lesson_reviewer.py`, 기본 순서 `gemini,groq`), 거시 브리핑(`external_macro_briefing.py`)을 관찰 Gemini로 전환하고, 일일/시장 리포트는 `Groq → Gemini Flash → 팩트 템플릿` 3단계로, 24h 분석은 `Groq → 관찰 Gemini`로 단순화했다. 관찰 호출은 총 쿼터 `is_tight`(70%) 시 자발적으로 건너뛰어 실매매 분석 쿼터(95% 게이트)를 보호한다.
- 대시보드 `#local_llm_panel`·`renderLocalLlmPanel`·`/api/status`의 `local_llm` 필드를 제거하고 AI 진단 배지·복기 출처 배지를 `Gemini` 표기로 교체했다(관찰 호출은 `GeminiTelemetry` 용도별 컨텍스트로 분리 집계).
- `tests/test_local_llm_telemetry.py`를 삭제하고 관련 8종 테스트를 관찰 Gemini 기준으로 갱신했으며, 실매매 코어의 관찰 모듈 import 금지 AST 테스트는 `gemini_observer` 기준으로 유지했다. 실매매 진입·청산·주문·리스크 경로는 무변경이다.

## 2027-01-01 관찰 Gemini 쿼터 상한 독립 노브 분리

- 2026-12-25~31 운영 주간 실측 결과, 관찰 5종의 Gemini 전환 후 예상 일일 사용량은 평시 약 120회(12%), 스파이크 약 230회(23%)이며 Gemini 429는 주간 제로였다. 실매매 Gemini 사용량은 일 10회 미만으로, 합산해도 쿼터(1,000 RPD)에 크게 못 미친다.
- 이에 따라 차단 임계 70% 값 자체는 유지하되, 트레이딩 `is_tight`(70% 압축 개시)와 결합되어 있던 관찰 스킵 판정을 `GEMINI_OBSERVER_MAX_QUOTA_PCT`(기본 70%, 5%~90% 클램프, NaN·비수치 방어) 독립 노브로 분리했다. 관찰 상한 조정은 트레이딩 압축·차단선에 영향을 주지 않는다.
- `tests/test_external_macro_briefing.py`에 상한 기본값·클램프·경계(699/1,000 허용, 700/1,000 차단) 회귀 테스트를 추가했다.

## 2027-01-01 대시보드 리포트 Gemini 실패율 노출

- `src/gemini_telemetry.py`에 리포트 용도별 집계(`daily_report`, `market_context_report`)를 추가했다. 시장명 등 트레이딩 컨텍스트는 제외하고 고정 2종만 성공/실패·429·오류를 집계하며, PT 자정 롤오버·리셋·영속 복원과 `snapshot().to_dict()["contexts"]` 노출까지 연결했다.
- `src/dashboard_server.py` 결합 Gemini 카드에 `contexts` 합산을 추가하고(구 페이로드 무Contexts 호환), `dashboard/src/app.js` Gemini 카드의 모델 목록 아래에 `📊 리포트 용도별` 행(성공·실패·실패율, 무호출 용도 숨김)을 렌더링한다. 표시 전용 변경으로 API 계약·주문 경로·키는 무변경이다.
- `tests/test_gemini_telemetry_contexts.py`에 집계·영속화·리셋 회귀 테스트를, `tests/test_api_telemetry.py`에 결합 합산 테스트를, `tests/test_dashboard_frontend_korean.py`에 카드 렌더링 테스트를 추가했다.

## 2027-01-01 리포트 Gemini 호출 규약 통일(쿼터 가드·헤더 인증)

- `src/daily_quant_reporter.py`에 공용 `request_gemini_flash_text()`를 추가해 단일 후보 호출을 트레이딩 경로 규약과 일치시켰다(모델별 일일 쿼터 가드 평시 95% 선적용, `x-goog-api-key` 헤더 인증, 모든 HTTP 시도의 `GeminiTelemetry` 실제 모델 ID 기록). `src/market_context_reporter.py`도 같은 헬퍼를 경유하며 STOP 종료·400자·섹션 게이트는 그대로 유지한다. 사용 키(`UPBIT_GEMINI_API_KEY`)와 리포트 응답 계약은 무변경이며, 리포트 시도는 공유 쿼터 집계에 정직하게 반영된다(Groq 우선이라 평시 영향은 미미).
- `tests/test_daily_quant_reporter.py`에 헤더 인증·시도 기록·쿼터 소진 스킵·200자 게이트 회귀 테스트를, `tests/test_market_context_reporter.py`에 STOP·섹션 게이트 유지 테스트를 추가했다.

## 2027-01-01 리포트 Gemini 후보 Flash-Lite 2종 통일

- `src/daily_quant_reporter.py`의 `GEMINI_FLASH_CANDIDATE_MODELS`를 트레이딩 경로와 동일한 안정 Flash-Lite 2종(`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`)으로 축소했다(일반 Flash·Hydrogen 3종은 503·타임아웃 전패 및 20 RPD 한도로 제외). `src/market_context_reporter.py`는 같은 상수를 공유하므로 함께 적용되며, 대시보드 리포트 응답 계약은 변경하지 않았다.
- `tests/test_daily_quant_reporter.py`의 후보 목록 검증을 2종 일치 검사로 갱신하고, `docs/project-design/operations-and-observability.md`의 리포트 폴백 서술을 동기화했다.

## 2027-01-01 백테스트 시간 경계 합성 회귀 보정

- 단일 종목과 포트폴리오 타임스탑은 UTC 봉 시각으로 주간·심야를 판정한다. KST 필드 충돌·누락이나 실행 시각(벽시계)에 결과가 달라지지 않으며, `UNKNOWN`은 기존대로 표준 기준으로 판단한다.
- 단일 종목은 같은 봉의 분할 익절·종가 발동을 다음 봉부터 트레일링에 반영한다. 봉 내부 순서를 가정하지 않아 같은 봉 저가로 소급 청산하지 않으며, 연속봉 정상 청산과 기존 보호선(손절 우선)은 유지한다.
- 포트폴리오는 신규 신호의 확정봉 윈도우 전체(최대 25봉)가 UTC 시간축과 어긋나면 평가를 건너뛴다. 결측을 걸러낸 오래된 봉이 윈도우 안에 섞여 확정봉으로 둔갑하지 않으며, 공통 봉 누락과 개별 종목 누락을 구분해 검증한다.
- 스윙 포트폴리오는 진행 중 1시간봉을 포함한 합성을 분류 함수에 전달한다. 분류 함수가 확정봉을 제외하므로 최신 확정 1시간봉이 추세 계산에서 빠지지 않으며, BTC `CRASH` 10분 유예 정책은 유지한다.
- `tests/test_backtest_candle_boundaries.py`에 `TimeBoundaryRegressions` 8건을 추가하고, 윈도우 전체 검사와 충돌하던 `test_confirmed_signal_gets_only_valid_closed_hour_bars`의 기대를 새 정책에 맞게 갱신했다(합성은 완전 구간만 내는 단위 검증으로 유지, 신호 평가는 fail-closed 건너뜀과 재개 검증). `test_missing_bar_on_all_markets_does_not_roll_reservation_forward`는 공통 누락이 시간축과 일치하므로 변경 없이 통과한다(공유 전략 함수는 무변경, 백테스트 경로만 수정).

## 2027-01-01 포트폴리오 백테스트 예약 매수의 BTC 시점 보정

- `QuantBacktester.run_portfolio_backtest()`는 체결봉 시가 직전의 BTC 급락 여부를 적용한다. 같은 봉에서 뒤늦게 확정되는 BTC 종가나 누락된 시가를 대신한 종가로 시가 매수를 결정하지 않는다.
- 스윙 모드는 공통 시간축에서 빠진 5분봉을 건너뛰어 예약을 체결하지 않으며, BTC 연속 4봉을 확보한 뒤에 신규 신호 평가를 재개한다. 모의 캔들로 UTC 자정, BTC 급락·회복, 봉 누락과 시가 누락을 검증한다.
- `CONFIRMED`와 포트폴리오 Walk-Forward도 같은 UTC 시간축을 사용한다. BTC 봉이 더 적어도 입력 전체를 버리지 않고 누락 위치를 보존하며, 학습·검증·워밍업 구간을 정렬 이후 같은 경계에서 분할한다.
- BTC 종가가 누락·0 이하·비유한값·변환 불가이면 신규 신호를 차단한다. 정상 종가 네 봉이 연속된 뒤 판단하며 비정상 봉 이전의 BTC 이력을 지표에 혼합하지 않는다. BTC 거래 종목의 해당 봉 종가 평가는 건너뛰고 예약 매수의 시가 판단에는 직전 확정 정보만 적용한다.
- 보유 BTC의 예약 추세 청산은 유효한 시가로 처리하고, 손절선에 닿은 유효한 저가는 종가와 독립적으로 사용한다. 시가 없이 저가만으로 손절을 확인하면 그 저가를 체결 기준으로 삼는다. 이후 샹들리에 ATR은 비정상 종가 봉을 제외한다. 모의 봉의 청산 시각·가격과 MDD 전이를 회귀 테스트로 검증한다.
- 포트폴리오 `CONFIRMED`에서는 종가 발동과 분할 익절 이후의 트레일링을 다음 봉부터 적용한다. 활성 상태는 보유 중 유지하고 직전까지 확정된 봉으로 보호선을 계산한다. 저가가 비정상이면 유효한 시가가 보호선 이하인지 판정한다.
- 예약 추세 시가 청산 로그의 BTC 레짐을 직전 확정 상태로 기록하고, 직전 BTC 봉 부족·누락 등으로 판정할 수 없으면 `UNKNOWN`을 기록한다.
- 모든 종목과 BTC의 직전 봉이 함께 빠져 공통 시간축에 없는 경우에도 시간 간격을 확인해 `UNKNOWN`을 기록한다. BTC 입력을 명시적으로 생략한 경우에는 `NORMAL`을 유지한다.
- 단일 종목과 Walk-Forward에 UTC 정렬을 적용하고, 예약 매수는 정확히 다음 봉의 유효 시가와 직전 레짐을 확인한다. 스윙 포트폴리오의 알트 예약 청산에도 유효 시가 기준을 적용한다.
- `CONFIRMED` 1시간봉은 UTC 경계의 완전한 구간만 집계한다. BTC 분류 입력은 공통 누락 전후의 이력을 분리하고, 일반 청산 로그도 관측 불가 레짐을 `UNKNOWN`으로 기록한다. 스윙 급락 보호와 타임스탑의 체결 기준은 유지한다.
- 스윙 포트폴리오의 급락 보호는 마지막 확정 `CRASH` BTC 봉 종료 후 10분까지 적용한다. 봉 누락은 만료 시각을 연장하지 않고, 새로 확정된 레짐은 다음 시가부터 적용한다. `UNKNOWN` 타임스탑은 계속 표준 기준으로 판단하고 관측 레짐은 `UNKNOWN`으로 기록한다.

## 2026-12-27 MACRO_BEAR 알트 RS 주도주 관찰 전용(`SHADOW_BEAR_RS_ALT`) 추가

- **`entry_gating.py` `RISK_OFF` 스윙 이중 검증 단일화 및 RS 주도주 `%B` 0.75 정렬 (`src/runtime/entry_gating.py`, `src/strategy_engine.py`)**:
  - `RISK_OFF` 스윙 후단 가드에서 `is_swing_mtf_alpha_enabled(entry_profile.signal_exchange)` 기준으로 알파 임계값(`65` ↔ 롤백 시 `60`)과 `rolling_rs_composite` 우선 참조(미존재 시 `cand_rs` 폴백)를 적용해 `entry_signal()`과 기준을 단일화했다.
  - RS 주도주(비-스윙·비-돌파) 후단 `%B` 상한을 `max(레짐별 상한, 0.75)`로 `entry_signal()`과 일치시켰으며 `MOMENTUM_BREAKOUT`만 `0.90`을 유지했다.
  - 회귀 테스트(`tests/test_trading_runtime.py`)와 설계 문서(`docs/project-design/strategy-and-risk.md`, `docs/project-design/execution-and-safety.md`, `reports/archive/macro-bear-rs-leader-structure.md`)를 갱신했다.
- **미참조 상수 정리 및 `SWING` AI 프롬프트 알파 기준 정렬 (`src/strategy_engine.py`, `src/gemini_analyzer.py`, `src/market_intelligence.py`, `docs/project-design/execution-and-safety.md`)**:
  - `src/`·`tests/`에서 미참조 상태였던 `StrategyPolicy.RS_LEADER_ALPHA_THRESHOLD_RISK_OFF`를 제거했다(과거 변경 이력은 보존).
  - `GeminiAnalyzer.analyze()`의 `SWING` `current_alpha_threshold` 계산(`1420`행 부근)과 `_run_local_quant_engine()` 폴백 임계값(`1155`행 부근)을 모두 `StrategyPolicy.is_swing_mtf_alpha_enabled(exchange_scope)` 기준(`60/65` ↔ 롤백 시 `55/60`)으로 정렬하고, 업비트 실거래(`is_entry_fail_closed=True`) 미도달 주석을 명시했다.
  - `src/market_intelligence.py`의 `MACRO_BTC_EMA_PERIOD` 폴백값을 `60`으로 통일하고, `docs/project-design/execution-and-safety.md`에 `SHADOW_BEAR_RS_ALT` 이중 Fail-Closed 격리 경계를 추가했다.
- **관찰 전용 알트 RS 주도주 기록 파이프라인 구현 (실거래 진입 규칙 무변경, 기본 비활성 opt-in)**:
  - `StrategyPolicy`에 `MACRO_BEAR_RS_ALT_SHADOW_ENABLED=False` 및 필터 상수(`MIN_RS_PCT=2.0`, `MIN_CHANGE_RATE=0.005`, `MAX_CHANGE_RATE=0.150`, `MIN_TRADE_VALUE_KRW=100억`, `TOP_COUNT=3`, `REQUIRE_4H_TREND=True`)와 거래소 우선 env 헬퍼 `is_macro_bear_rs_alt_shadow_enabled()`를 추가했다(`src/strategy_engine.py`, `.env.sample`).
  - `MarketScreener.scan_bear_rs_alt_observe_markets()`가 기존 `ticker_seed`를 재사용해 추가 티커 REST 호출 없이 알트 RS 주도주 후보(`BEAR_RS_ALT_OBSERVE`)를 선별하며(`CRASH`/매크로 쇼크 Fail-Closed), `TradingOrchestrator.select_target_markets()`가 `MACRO_BEAR`/`MACRO_UNKNOWN` 구간에서 `RECOVERY_OBSERVE` 후미에 중복 없이 추가한다.
  - `src/runtime/shadow_bear_rs.py`(`record_shadow_bear_rs_alt`), `src/trading_runtime.py`, `src/runtime/entry_gating.py` 이중 Fail-Closed 가드를 통해 AI·MR·실주문 경로 진입을 원천 차단하고, 호가·4H 정배열 충족 시 `ticker_rs_24h`와 `rolling_rs_composite`를 함께 `SHADOW_BEAR_RS_ALT`(`MACRO_BEAR_RS_ALT_OBSERVE`)로 4H 확정봉당 1회 기록한다.
  - 읽기 전용 사후 성과 CLI `scripts/bear_rs_shadow_report.py`와 회귀 테스트 `tests/test_macro_bear_rs_alt_shadow.py`를 추가하고, `docs/project-design/strategy-and-risk.md`와 저위험 주석·독스트링(`cycle_prefix.py`, `strategy_engine.py`, `.env.sample`)을 동기화했다.

## 2026-12-26 Phase 3 P3-2 Stage C-0~C-5 대시보드 프론트엔드 모듈화 최종 마감

- **대시보드 차트·리포트 뷰 모듈 분리 및 Stage D 현행화 (`dashboard/src/modules/charts.js`, `dashboard/src/modules/reports.js`, `dashboard/src/app.js`, `docs/project-design/architecture.md`)**:
  - 14일 자산 Canvas 차트·일일 이력 테이블·TradingView 종목 차트 모달(`renderDailyPerformanceChart`, `renderDailyHistoryTable`, `showChartModal`, `closeChartModal`)을 `dashboard/src/modules/charts.js`로 분리했다.
  - 일일 퀀트/외부 시장 보고서 및 24h 종목 분석 보고서 뷰(`fetchReportList`, `loadReport`, `fetchAnalysis24hList`, `loadAnalysis24h` 등 15개 함수)를 `dashboard/src/modules/reports.js`로 분리했다(`dashboard/src/app.js` 2,960줄 → 2,234줄, 최초 5,178줄 대비 56.9% 축소).
  - `docs/project-design/architecture.md`에 `dashboard/src/modules/` 8개 모듈 구성표를 반영해 Phase 3 `P3-2`를 최종 마감했다.
- **대시보드 설정·프리셋·변경 이력·백테스트 비교·제어 액션 모달 분리 (`dashboard/src/modules/settings.js`, `dashboard/src/app.js`)**:
  - `openConfigModal`, `applySelectedPresetToForm`, `saveCurrentAsPreset`, `fetchConfigHistory`, `renderConfigHistoryPanel`, `resetConfigDefaults`, `runConfigBacktest`, `saveAndApplyConfig` 및 제어 액션 모달(`triggerAction`, `confirmAndExecuteAction`, `updateActionTarget`, `closeActionModal`, `formatActionResult`)을 `dashboard/src/modules/settings.js`로 분리했다(`dashboard/src/app.js` 3,583줄 → 2,960줄).
  - `initSettingsHandlers()` 콜백 주입으로 순환 참조를 제거하고, `window.*` 전역 바인딩과 `X-Dashboard-Action-Token` / `sessionStorage` 토큰 인증 계약을 그대로 보존했다.
- **대시보드 전략 분석·AI 진단·백테스트 연동 모듈 분리 (`dashboard/src/modules/analytics.js`, `dashboard/src/modules/formatters.js`, `dashboard/src/app.js`)**:
  - `fetchStrategyAnalytics`, `renderAnalyticsAdvisor`, `runAnalyticsAdvisor`, `runAdvisorBacktest`, `renderAnalyticsGroupList`, `renderStrategyAnalytics`를 `dashboard/src/modules/analytics.js`로 분리하고 `formatStatusTime()`을 `dashboard/src/modules/formatters.js`로 공용화했다(`dashboard/src/app.js` 4,061줄 → 3,583줄).
  - `window.runAnalyticsAdvisor`, `window.runAdvisorBacktest`, `window.onAnalyticsDaysChange`, `window.refreshStrategyAnalytics` 전역 바인딩과 백테스트 토큰 인증·XSS 방어 계약을 그대로 유지했다.
- **대시보드 포트폴리오·후보·체결·저널·의사결정 피드 모듈 분리 (`dashboard/src/modules/portfolio.js`, `dashboard/src/app.js`)**:
  - `renderPositionsTable`, `renderCandidatesTable`, `renderDecisionFeed`, `renderConfirmedFillReport`, `renderRecentTradesTable`, `renderOrderJournalTable` 및 관련 포맷·우선순위·진입가능성 헬퍼를 `dashboard/src/modules/portfolio.js`로 분리했다(`dashboard/src/app.js` 5,125줄 → 4,061줄).
  - `escapeHtml`·`textContent` 기반 XSS 방어와 `window.onCandidateSearch`·`window.onOrderSearch` 등 기존 `window.*` 전역 바인딩 및 테스트 계약을 그대로 유지했다.
- **대시보드 `state`·`api` 모듈 분리 (`dashboard/src/modules/state.js`, `dashboard/src/modules/api.js`, `dashboard/src/app.js`)**:
  - `dashboard/src/app.js` 내부의 전역 `state`, `exchangeNames`를 `dashboard/src/modules/state.js`로, `getApiBaseUrl()`·토큰 저장/헤더 헬퍼(`getStoredActionToken`, `setStoredActionToken`, `buildActionAuthHeaders`)·`apiFetch`/`apiFetchJson`을 `dashboard/src/modules/api.js`로 분리했다.
  - 기존 `window.*` 전역 바인딩 32개와 `/src/app.js` 정적 서빙·XSS/토큰 인증 계약을 그대로 유지했다.

## 2026-12-26 Phase 3 P3-1 Step 6~10 사이클 구조 리팩터링 최종 마감 및 설계 문서 현행화

- **P3-1 구조 리팩터링 Step 10 및 Stage D 최종 마감 (`src/runtime/market_loop.py`, `src/trading_runtime.py`, `docs/project-design/architecture.md`)**:
  - `TradingCycleEngine.run_market_loop()` 상단의 AI 예산·BTC 4H 캔들·우선순위 큐 정렬·포트폴리오 유효 베타 산출을 `src/runtime/market_loop.py`의 `prepare_market_loop_context()`로 분리하고, `run_market_loop()` 내부에는 청산(`process_priority_exits`) → 진입(`process_entry_gating`) → 손절(`process_cycle_stop_loss`) → 매수(`process_buy_execution`) 오케스트레이션 루프만 유지해 `inspect.getsource` 계약 및 `mock.patch` 호환성을 보존했다(`src/trading_runtime.py` 745줄 → 660줄).
  - `docs/project-design/architecture.md`에 `src/runtime/` 12개 모듈 구성표와 `TradingCycleEngine` 파사드 책임을 현행화하여 `P3-1`을 최종 마감했다.
- **P3-1 구조 리팩터링 Step 9 구현 완료 (`src/runtime/shadow_recovery.py`, `src/runtime/entry_gating.py`, `src/trading_runtime.py`)**:
  - `TradingCycleEngine._maybe_record_shadow_recovery_swing()` 및 `process_entry_gating()` 본문을 `src/runtime/shadow_recovery.py`(`record_shadow_recovery_swing`)와 `src/runtime/entry_gating.py`(`execute_entry_gating`)로 분리하고 위임 호출로 전환했다(`src/trading_runtime.py` 2,296줄 → 745줄).
  - 거시 레짐·1H 평균회귀 분기(`_evaluate_macro_regime_and_mr`), 병행 평가 감사 메타데이터(`_populate_parallel_eval_audit_metadata`)를 내부 헬퍼로 정돈하고, `entry_signal`, `recovery_rebound_signal`, `select_completed_candles`, `StrategyPolicy`, `time` 등을 인자로 주입해 `entry_audit_payload` 계약과 기존 `mock.patch` 호환성을 100% 보존했다.
- **P3-1 구조 리팩터링 Step 8 구현 완료 (`src/runtime/buy_execution.py`, `src/trading_runtime.py`)**:
  - `TradingCycleEngine.process_buy_execution()` 본문을 `src/runtime/buy_execution.py`의 `execute_buy_execution()`으로 분리하고 위임 호출로 전환했다(`src/trading_runtime.py` 2,819줄 → 2,296줄).
  - `time`, `StrategyPolicy`, `calculate_planned_entry_price_cap`, `calculate_risk_position_size`, `estimate_cost_adjusted_reward_risk`, `is_major_market`, `evaluate_swing_entry_cached`, `evaluate_swing_trend_entry`, `is_night_session`, `calculate_btc_beta_72h`, `evaluate_buy_orderbook_impact`를 인자로 주입해 기존 `mock.patch` 호환성, Fail-Closed 게이트, 포지션 사이징, 호가 보정 불변식을 100% 보존했다.
- **P3-1 구조 리팩터링 Step 7 구현 완료 (`src/runtime/priority_exits.py`, `src/trading_runtime.py`)**:
  - `TradingCycleEngine._should_run_holding_eval()` 및 `process_priority_exits()` 본문을 `src/runtime/priority_exits.py`의 `should_run_holding_eval()`, `execute_priority_exits()`로 분리하고 위임 호출로 전환했다(`src/trading_runtime.py` 3,493줄 → 2,819줄).
  - `time`, `StrategyPolicy`, `calculate_vwap`, `calculate_ema`, `validate_emergency_exit_safety`, `calculate_partial_take_profit_volume`, `calculate_partial_tp_limit_price`, `evaluate_swing_trend_exit` 등을 인자로 주입하고 `engine._is_bot_managed_position()` / `engine._should_run_holding_eval()`을 경유해 기존 `mock.patch` 호환성, 안전 락(`acquire_exit_lock`/`release_exit_lock`), 수동 자산 보호 계약을 100% 보존했다.
- **P3-1 구조 리팩터링 Step 6 구현 완료 (`src/runtime/cycle_prefix.py`, `src/trading_runtime.py`)**:
  - `TradingCycleEngine._load_cycle_environment()` 및 `run_cycle_prefix()` 본문을 `src/runtime/cycle_prefix.py`의 `load_cycle_environment()`, `execute_cycle_prefix()`로 분리하고 위임 호출로 전환했다(`src/trading_runtime.py` 3,909줄 → 3,493줄).
  - `load_dotenv`, `load_runtime_risk_settings`, `get_kst_now`, `get_kst_now_str`, `get_fear_and_greed_index`, `get_exchange_env_setting`, `format_krw_display`, `GeminiAnalyzer`를 인자로 주입해 기존 `trading_runtime.*` `mock.patch` 호환성과 `CyclePrefixResult` 계약을 100% 유지했다.

## 2026-12-26 MACRO_RECOVERY 관찰 전용(`SHADOW_RECOVERY_SWING`) 기능 추가

- **안 B 관찰 전용 `MACRO_RECOVERY` 스윙 로그(`SHADOW_RECOVERY_SWING`) 구현 (`9d62150`, 루트 `changelog.md`와 동기화)**:
  - `StrategyPolicy`에 관찰 전용 상수·헬퍼(`MACRO_RECOVERY_SHADOW_ENABLED`, `MACRO_RECOVERY_EMA_PERIOD=20`, `MACRO_RECOVERY_MIN_BTC_7D_PCT=0.0`, `MACRO_RECOVERY_REQUIRE_SLOPE_UP=True`, `MACRO_RECOVERY_OBSERVE_MARKETS=("KRW-BTC", "KRW-ETH", "KRW-SOL")`, `is_macro_recovery_shadow_enabled()`)를 추가하고, `classify_btc_macro_regime()`이 기존 `allow_trend_swing` 계약은 무변경으로 유지하면서 관찰 보조 필드(`recovery_eligible`, `btc_1d_ema20`, `ema20_gap_pct`, `ema20_slope_1d`, `recovery_reason`)를 반환하도록 확장했다.
  - `TradingOrchestrator.select_target_markets()`는 `MACRO_RECOVERY` 구간에서 기존 후보 목록에 없는 메이저 3종만 `candidate_type="RECOVERY_OBSERVE"`로 후미에 중복 없이 추가한다.
  - `TradingCycleEngine.process_entry_gating()`은 `RECOVERY_OBSERVE`를 MR·AI·실주문 경로와 완전 격리하고, 4H 확정봉 기준 중복 없이 `SHADOW_RECOVERY_SWING`(`MACRO_RECOVERY_OBSERVE`) 감사 로그만 기록한 뒤 `should_continue=True`로 종료한다(이후 `P3-1` Step 9에서 `src/runtime/shadow_recovery.py`로 분리).
  - `tests/test_macro_recovery_shadow.py`, `scripts/recovery_shadow_report.py`, `tests/test_recovery_shadow_report.py` 및 `docs/project-design/strategy-and-risk.md`를 추가·갱신했다.

## 2026-12-25 Phase 3 P3-3 운영 위생 정비 및 P3-1 리팩터링 Step 1 설계

- **임시 테스트 파일 Git 추적 제거 및 `.gitignore` 정비 (`.gitignore`, `_test.vbs`, `_wtest.txt`)**:
  - 저장소 내 참조가 없는 Windows 임시 테스트 파일 `_test.vbs`, `_wtest.txt`를 `git rm --cached`로 추적 제거하고 `.gitignore`에 `/_test.vbs`, `/_wtest.txt` 재추적 방지 규칙을 추가했다.
  - `config/macro_events.json`은 미국 CPI/FOMC/PCE/NFP 발표 일정만 포함된 공개 캘린더로 민감정보가 없음을 확인해 `.gitignore`에 `!config/macro_events.json` 예외 규칙을 반영했다(`config/service_account.json` 제외 유지).
- **`src/` Ruff 잔여 7건 정리 (`ruff check src` 0 errors)**:
  - `I001` import 정렬 5건(`src/backtest.py`, `src/backtest_runner.py`, `src/buy_consensus_shadow.py`, `src/order_safety/fill_processor.py`, `src/trading_runtime.py`)과 `F401` 미사용 import 2건(`src/bot_controller.py`의 `AIProviderTelemetry`, `src/market_context_reporter.py`의 `dataclass`)을 제거/정렬했다.
- **P3-1 구조 리팩터링 Step 1~5 구현 완료 (`src/runtime/models.py`, `src/runtime/guards.py`, `src/runtime/cycle_stop_loss.py`, `src/runtime/macro_warmup.py`, `src/runtime/ai_priority.py`, `src/trading_runtime.py`)**:
  - Step 1: `src/trading_runtime.py` L63-L387의 순수 DTO 12종 및 `format_krw_display()`를 `src/runtime/models.py`로 분리하고(`TYPE_CHECKING`으로 순환 import 차단), `src/trading_runtime.py`에서 모든 심볼을 그대로 re-export해 기존 import 경로·외부 인터페이스·테스트 `mock.patch` 경로를 100% 보존했다.
  - Step 2: `validate_emergency_exit_safety()`, `_load_external_macro_event_context()`(`src/runtime/guards.py` 기준 `repo_root` 3단계 상위 보정 포함), `_is_event_driven_holding_eval_enabled()`를 `src/runtime/guards.py`로 분리하고 `src/trading_runtime.py`에서 re-export했다.
  - Step 3: `TradingCycleEngine.process_cycle_stop_loss()` 본문을 `src/runtime/cycle_stop_loss.py`의 `execute_cycle_stop_loss()`로 분리하고 위임 호출로 전환해 외부 인터페이스와 테스트 `mock.patch` 호환성을 유지했다.
  - Step 4: `TradingCycleEngine.warmup_macro_regime()` 본문을 `src/runtime/macro_warmup.py`의 `run_macro_regime_warmup()`으로 분리하고(`fetch_fng_index` 인자 주입으로 `trading_runtime.get_fear_and_greed_index` patch 호환 유지), `src/trading_runtime.py`의 미사용 `MarketIntelligenceService` import를 제거했다.
  - Step 5: `TradingCycleEngine.run_market_loop()` 내부의 AI 예산 산출 및 우선순위 큐 정렬 블록을 `src/runtime/ai_priority.py`의 `resolve_cycle_ai_budget()`·`sort_markets_by_ai_priority()`로 분리하고(`entry_signal`, `select_completed_candles`, `is_night_session` 인자 주입), 기존 `mock.patch` 및 스냅샷 캐시 재사용 계약을 유지했다.
- **테스트 백그라운드 데몬 스레드·텔레메트리 격리 보강 (`tests/conftest.py`, `tests/test_ai_priority_queue.py`)**:
  - 전체 `pytest` 실행 중 미종료 `TelegramQueueWorker`·`TradeLessonReviewer` 데몬 스레드가 누적되어(17개 확인) 후속 테스트의 `@patch("requests.post")` 카운트(`test_gemini_prompt_uses_current_policy_context`: `45 != 2`, `7 != 2`)를 간섭하던 원인을 해소하기 위해, `tests/conftest.py`에 `TRADE_MEMORY_AI_REVIEW_ENABLED="false"` 기본 격리와 테스트별 워커 인스턴스 자동 추적·종료(`stop(timeout=0.5)`)를 추가했다.
  - `test_run_market_loop_sorts_allow_buy_first`가 실제 운영 `GeminiTelemetry` 상태(`is_tight=True`, `is_pacing_restricted=True`)에 의존해 `max_ai_candidates`가 1로 압축되던 문제를 해소하기 위해 `get_daily_quota_budget`·`get_pacing_budget` mock을 추가해 결정적으로 격리했다.
  - `tests/conftest.py`에서 `GeminiTelemetry` 저장소를 `tmp_path/gemini_telemetry.json`으로 리다이렉트하고 카운터를 초기화·복원하도록 보강해, 실제 운영 쿼터(`951/1000`, `is_critical=True`)로 인해 발생하던 4건 실패를 해소했다.

## 2026-12-25 Phase 2 잔여 P2-4 리포트 시차 분산 · 실시간 잔고/청산 비동기 경계 · 핫 리로드 영속화

- **09:00 KST 일일 리포트 시차 분산 및 분리 스위치 (`src/trading_bot_bootstrap.py`)**:
  - 09:00 정각 1분 내 4개 리포트 동시 실행으로 인한 부하 집중을 해소하기 위해 모닝 결산(`09:00:15`) 외 무거운 AI 리포트 3종을 시차 분산(`09:03:00` 24h 수동 종목 분석, `09:06:00` 일일 퀀트 보고서, `09:09:00` 시장 환경 복기 보고서)했다.
  - `DISABLE_IN_BOT_DAILY_REPORTS=true` 환경변수 설정 시 봇 프로세스 내부 AI 리포트 3종 스케줄을 비활성화해 별도 cron/워커로 분리할 수 있도록 지원하고, 종료 핸들러에서 `stop_exit_worker()`를 호출한다.
- **실시간 잔고 락 밖 조회 및 청산 비동기 워커 (`src/realtime_engine.py`)**:
  - `_get_cached_balances()`가 `_balance_lock` 밖에서 `exchange.get_balances()` REST I/O를 수행하고, `_balance_invalidation_epoch` 비교로 조회 도중 캐시가 무효화된 오래된 응답의 덮어쓰기를 방지하도록 수정했다.
  - `REALTIME_ASYNC_EXIT_ENABLED=true` 또는 `async_exit_enabled=True` 시 단일 데몬 워커(`RealtimeExitWorker`) 큐로 청산 태스크를 오프로딩하는 `_dispatch_exit_task()` / `stop_exit_worker()`를 추가했다(기본/기존 동기 경로 호환).
- **핫 리로드 오버라이드 영속화 및 `.env` 크로스 프로세스 락 (`src/runtime_config.py`, `src/bot_controller.py`, `src/trading_runtime.py`)**:
  - `CommonConfigManager._save_to_env_batch()`에 POSIX `fcntl.flock` / Windows `msvcrt.locking` 크로스 프로세스 파일 락(`.env.lock`)을 적용했다.
  - `save_runtime_overrides()`, `load_runtime_overrides()`, `apply_runtime_overrides_to_environ()`을 추가해 `BotController.update_runtime_config()` 변경분을 원자 저장하고, `TradingCycleEngine._load_cycle_environment()`가 `.env` 재로드(`override=True`) 직후 오버라이드를 재적용해 5분 사이클 경과 후에도 핫 리로드 설정이 유지되도록 수정했다.
- **회귀/신규 테스트 (`tests/test_phase2_p2_4_runtime.py`)**: 오버라이드 영속화 및 `.env` 재로드 유지, `.env.lock` 원자 저장, `_get_cached_balances()` 락 밖 조회/epoch 보호, 비동기 청산 워커, 09:00 KST 리포트 시차 분산 및 분리 스위치 테스트를 추가했다.

## 2026-12-25 Phase 2 잔여 P2-3 AI 파이프라인 정렬

- **보유 평가 캐시 무효화 및 음수 캐시 분리 (`src/gemini_analyzer.py`)**:
  - `evaluate_holding_position()` 캐시 재사용 시 가격 변동(1.5%), 고점 대비 낙폭 악화(1.5%p), 호가/거래량 스냅샷, 분할익절 단계(`partial_tp_stage`) 변화를 검증하는 `_holding_eval_cache_matches()`를 추가해 보유 중 급락 시 Stale `HOLD`를 방지하고 `EMERGENCY_EXIT` 재평가를 즉시 허용했다.
  - `analyze()` API 실패 응답(`failure=True`)을 정상 장기 캐시(`stable_cache_key`)에서 완전히 분리해 `cache_key`에만 짧은 음수 캐시(`GEMINI_NEGATIVE_CACHE_SEC`, 기본 60초)로 저장하고, `evaluate_holding_position()` 예외 폴백도 동일하게 60초 음수 캐시로 분리했다.
- **프롬프트·사후 가드레일 임계값 단일 원천화 (`src/gemini_analyzer.py`)**:
  - `_resolve_overheat_limits()`를 추가해 `StrategyPolicy` 상수(`SWING_MAX_RSI`, `SWING_MAX_PCT_B`, `RSI_MAX_NORMAL`/`RISK_OFF`, `PCT_B_MAX`/`RISK_OFF`, `MOMENTUM_BREAKOUT_RSI_MAX`, `NEW_LISTING_RSI_MAX`)를 AI 진입 프롬프트와 사후 과열 가드레일에 동일하게 동적 주입하도록 통합했다.
  - `evaluate_holding_position()` 프롬프트의 `TIGHTEN_STOP` 최소 수익률 기준을 `StrategyPolicy.BREAKEVEN_MIN_PROFIT_PCT * 100`으로 동기화하고, `analyze()`·`evaluate_holding_position()`의 수치 파싱에 `_safe_finite_float()`를 적용했다.
- **JSON 정제 및 재귀 스키마 검증 정합화 (`src/ai_provider.py`, `src/groq_provider.py`)**:
  - `_parse_json_text()`에 `parse_constant` 가드를 추가해 `NaN`/`Infinity`/`-Infinity` 리터럴을 거부하고, `_validate_schema()`가 `number`/`integer`에서 `bool` 및 비유한 수치를 차단하며 중첩 `object`/`array`를 재귀 검증하도록 강화했다.
  - `GroqProvider`가 얕은 자체 검증기·`json.loads()` 대신 `ai_provider._parse_json_text()` 및 `_validate_schema()`를 재사용하도록 통합했다.
- **거래 복기 N>=5 통계 패턴 격리 주입 (`src/trade_memory.py`, `src/trade_lesson_reviewer.py`)**:
  - `TradeMemoryManager.get_feedback_context()`가 N=1 단일 손절 복기 규칙(`actionable_rule`)이나 자유 텍스트(`lesson`) 원문을 직접 프롬프트에 주입하지 않도록 차단하고, 표본이 `N>=5`(`MIN_STATISTICAL_PATTERN_SAMPLES`)일 때만 집계 수치를 JSON 데이터 블록(`statistical_patterns`)으로 격리 주입하도록 변경했다.
  - `TradeLessonReviewer` 시스템 지침·프롬프트에 입력 JSON 내부 문자열을 신뢰할 수 없는 데이터로 취급하는 경계를 명시했다.
- **테스트 (`tests/test_phase2_p2_3_ai_pipeline.py`, `tests/test_gemini_call_reduction.py`, `tests/test_gemini_prompt_contract.py`)**: 보유 급락 캐시 무효화, 60초 음수 캐시 분리, 임계값 단일 주입, 재귀 스키마 검증(`bool`/`NaN`/`Infinity` 차단), N>=5 JSON 통계 격리 단위 테스트를 추가하고 기존 테스트 2건을 새 계약에 맞춰 현행화했다.

## 2026-12-25 대시보드 직접 로컬/원격 인증 정책 조정

- **요청 출발지 기준 인증 분리 (`src/dashboard_server.py`)**:
  - `is_direct_local_request()`를 추가해 프록시·Tailscale 헤더(`X-Forwarded-For`, `Forwarded`, `X-Real-IP`, `Tailscale-User-Login`, `Tailscale-App-Capabilities`)가 없는 직접 루프백(`127.0.0.1`, `::1`, `::ffff:127.0.0.1`) 접속을 판별한다.
  - 직접 로컬 접속은 읽기(`GET`)·제어(`POST`) 모두 `DASHBOARD_ACTION_TOKEN`을 면제하고(기존 CSRF `Host`/`Origin`/`Sec-Fetch-Site`/`Content-Type: application/json` 검증 유지), 원격·프록시 접속은 읽기(`GET`)는 면제하되 제어(`POST`)에는 토큰을 필수로 요구(미설정 시 Fail-Closed 차단)한다.
  - 제어 `POST` 엔드포인트 4곳이 `X-Dashboard-Action-Token`과 `Authorization: Bearer`를 모두 수용하도록 `extract_auth_token()`으로 통일했다.
- **회귀 테스트 (`tests/test_phase0_critical_fixes.py`)**: 직접 로컬 면제, 원격 읽기 면제·제어 토큰 필수, 프록시/Tailscale 헤더 우회 차단 검증으로 갱신했다.

## 2026-12-25 Phase 2 백테스트 결정성 · 안전 오버라이드 · KPI 정합화 (P2-1 ~ P2-2)

- **P2-1 전략 벽시계 시간 누수 제거 · 락 보호 · 백테스트 정합화 (`src/strategy_engine.py`, `src/backtest.py`, `src/backtest_runner.py`)**:
  - `entry_signal()`과 `get_time_stop_bars_5m()`에 `eval_dt: datetime | None = None`을 추가하고 `backtest.py`에서 캔들 시각을 전달해 실행 시간대에 따라 결과가 달라지는 벽시계 의존성을 제거했다.
  - `StrategyPolicy.FEE_RATE`를 업비트 표준(`0.0005`)으로 통일하고, `check_macro_shock_v_shape_release()`의 `_MACRO_SHOCK_STATE` 쓰기에 `_MACRO_SHOCK_LOCK`을 적용했다.
  - `QuantBacktester.run_backtest()`의 매수 수수료 누락(`unit_cost = trade_budget / position_vol`)과 SWING 모드 단타 타임스탑 오작동을 수정하고, `run_portfolio_backtest()`의 익봉 시가 체결 전 `curr_btc_regime == "CRASH"` 차단 가드를 추가했다.
  - `BacktestRunner`의 `CONFIG_TO_POLICY_MAP["MAX_TOTAL_EXPOSURE_PCT"]`를 `REGIME_MAX_EXPOSURE.NORMAL`로 교정하고, 전역 오버라이드에 `_GLOBAL_POLICY_OVERRIDE_LOCK` 직렬화와 SWING 워밍업 봉(`+1008`) 조회를 적용했다.
- **P2-2 KPI 단일 SSOT 정합화 (`src/confirmed_fill_performance.py`, `src/trade_memory.py`)**:
  - `get_24h_quant_summary()`에서 `daily_stats` 미존재 시 `1,200,000원` 하드코딩 폴백을 제거해 `pnl_pct`/`mdd_pct`를 `None`으로 명시하고, 0원 손익 거래를 `even_trades`로 분리 집계하도록 수정했다.
  - `TradeMemoryManager.get_position_level_stats()`에서 `position_id` 누락 시 `market`만으로 과거 별개 거래를 병합하지 않고 `trade_id`/개별 건 기준으로 격리했다.
- **회귀 테스트 (`tests/test_phase2_fixes.py`)**: `FEE_RATE`, `eval_dt` 결정성, `REGIME_MAX_EXPOSURE.NORMAL` 오버라이드·원복, 24h KPI `None`/`even_trades`, `position_id` 미병합 테스트를 추가했다.

## 2026-12-25 Phase 1 안정화 수정 (P1-1 ~ P1-4)

- **P1-1 트레이딩 코어·리스크·WebSocket 버그 수정 (`src/trading_runtime.py`, `src/realtime_engine.py`, `src/order_safety/risk_off_loss_reentry.py`, `src/upbit_websocket.py`, `src/bot_controller.py`)**:
  - `btc_candles_4h` 캐시 키(`"KRW-BTC"`) 및 `exchange.get_candles(unit=240, count=30, market="KRW-BTC")` 시그니처 불일치(`TypeError`)를 수정했다.
  - `_should_run_holding_eval()`의 `select_completed_candles(..., 20)` 인자 오용과 `calculate_ema()` 역순 입력을 교정했다.
  - 실시간 손절·하드스탑 `exit_reason`에 표준 접두어(`HARD_STOP:`/`STOP_LOSS:`/`AI_TIGHTENED_STOP:`)를 부여하고 `qualifies_risk_off_loss_reentry_record()`가 `HARD-STOP`·`SWING_TREND_STOP`·한국어 손절 사유를 인식하도록 통합했다.
  - `realtime_engine.on_price_tick()`에 `MR_TP` 실시간 익절 분기와 `get_order_by_client_id` 우선 조회를 추가하고, `UpbitWebSocketClient._send_subscription()` 실패 시 `subscription_error`를 기록하도록 수정했다.
  - `BotController.get_dashboard_data()`가 하드코딩 `"NORMAL"` 대신 `trailing_tracker.current_btc_regime` 실값을 반환하도록 개선했다.
- **P1-2 리포터·인텔리전스·브리핑 런타임 버그 수정 (`src/market_intelligence.py`, `src/daily_quant_reporter.py`, `src/analysis_24h_generator.py`, `src/external_macro_briefing.py`, `src/dashboard_server.py`)**:
  - `MarketIntelligenceService.is_available()` 괄호 누락(항상 Truthy), `DailyQuantReportGenerator.generate()` 매월 1·2일 `ValueError`(`timedelta` 전환) 및 가짜 BTC 시세 폴백 제거(`available: False`), `Analysis24hGenerator.run_with_failures()` 0종목 반환 튜플(`[], []`), `fetch_exchange_btc_krw_price()` 미정의 변수 `scope` → `exchange_scope`, `dashboard_server.py` `field_def.name` → `field_def.label`을 수정했다.
- **P1-3 대시보드 프론트엔드·`combined`·분석 정합화 (`dashboard/src/app.js`, `dashboard/reports.html`, `dashboard/src/modules/formatters.js`, `src/dashboard_server.py`, `src/analytics_advisor.py`)**:
  - 설정 모달 기본값 복원(`updateSlotsBreakdownDisplay` 제거 + `percent` 변환), 설정 이력(`ts_kst`/`before`/`after`), Advisor 백테스트(`baseline`), 전략 분석 새로고침 캐시 우회(`forceRefresh`), `reports.html` 빈 목록 무한 스피너를 수정했다.
  - `combined` 집계(`feed`, `private_ws`, Gemini 한도)에서 비활성 거래소(`bithumb`)를 제외하고, `analytics_advisor`가 `CommonConfigManager` 실설정 우선 참조 및 캐시 32건 상한을 유지하도록 수정했으며, `renderFactorChips()`의 `factors` 미수신 시 임의 합성을 중단했다.
- **P1-4 `sheets_sync` 읽기 전용 저널 재로드 및 로그 로테이션 (`src/sheets/manual_position_collector.py`, `src/sheets/sync_worker.py`, `start_sheets_sync.sh`)**:
  - `ManualPositionCollector`가 `OrderJournal`/`trading.db` 연결 없이 매 주기 `order_journal.json`을 `allow_repair=False`로 재조회하도록 개선하고, `sheets_sync.log` 일별 로테이션(`TimedRotatingFileHandler`, 7일 보존) 및 stdout 2중 기록 분리를 적용했다.
- **회귀 테스트 (`tests/test_phase1_fixes.py`)**: P1-1 ~ P1-4 핵심 결함 재현 및 회귀 방지 테스트를 추가했다.

## 2026-12-25 Phase 0 긴급 안전·웹 보안·데드락·데이터 보호 핫픽스 (P0-1 ~ P0-7)

- **P0-1 긴급 매도 수동 자산 격리 및 취소 대사 일원화 (`src/bot_controller.py`, `src/main_upbit.py`)**: `execute_panic_sell()`에 `is_exit_allowed()`·`get_bot_position_volume()` 상한·`locked` 포함 잔고 재조회·`acquire_exit_lock()`을 적용해 수동 매수 코인 투매를 차단하고, `cancel_bot_open_orders()`가 `realtime_engine` 위임 또는 `fill_processor` 주입으로 취소 직전 부분 체결 회계 유실을 방지하도록 수정했다.
- **P0-2 AB-BA 데드락 해소 (`src/risk_manager.py`)**: `TrailingStopTracker.reconcile_markets()`가 `self._lock` 진입 전에 `order_journal` 스냅샷을 먼저 조회하도록 변경해 `order_journal._lock → trailing_tracker._lock` 단방향 락 계층을 확립했다.
- **P0-3 재정정 순서 및 분할익절 중 손절 마비 해소 (`src/trading_orchestrator.py`, `src/realtime_engine.py`, `src/trading_bot_bootstrap.py`)**: `refresh_portfolio()`에서 `valuation_ready` 확정 후에만 `requote_pending_orders()`를 호출하고 취소 전 시세·쿨다운·호가 1차 검증을 추가했다. `PARTIAL_TP` 지정가 30초 TTL을 메인 루프 5초 주기 경량 점검으로 분리하고, 미체결 `PARTIAL_TP` 진행 중에도 `balance+locked` 기준 급락 손절·하드스탑이 우선 집행되도록 보강했다.
- **P0-4 주문 저널 동시성·정밀도·대사 복귀 보강 (`src/order_safety/journal.py`, `src/order_safety/fill_processor.py`)**: `OrderJournal._save()` 락 보호, `get_active_position_id()`, `1e-8` 수량 잔차 허용, `clear_accounting_block()` 추가 및 `complete_reconciliation_if_safe()`가 정상 `OPEN`/`PARTIALLY_FILLED` 주문을 계좌 전역 차단으로 오판하지 않도록 수정했다.
- **P0-5/P0-6 웹 보안·Tailscale 인증·CSRF/XSS 방어 (`src/trading_bot_bootstrap.py`, `src/web_common.py`, `src/dashboard_server.py`, `src/web_server.py`, `src/process_manager.py`, `dashboard/src/`)**: 내부 코어 API `127.0.0.1` 고정, 개인 Tailscale IP 하드코딩 제거, 비로컬 바인딩 시 `DASHBOARD_ACTION_TOKEN` Fail-Closed(읽기·제어 API 모두 인증), `POST` `Host`/`Origin`/`Sec-Fetch-Site`/`Content-Type: application/json` 검증, `ALLOWED_REMOTE_ACTIONS` 화이트리스트, 보안 응답 헤더 추가, 프론트엔드 `candidateFilter`·`formatReason`·모바일 카드·`formatters.js`·`sanitize.js`·`web_server._render_html` XSS 제거 및 차트 모달 이벤트 위임 전환을 적용했다.
- **P0-7 저장소 Split-Brain 차단 및 Graceful Shutdown (`src/state_store.py`, `src/confirmed_fill_performance.py`, `src/market_context_reporter.py`, `src/process_manager.py`, `src/trading_watchdog.py`)**: `write_json_atomically()`에 POSIX `fcntl.flock` 및 `.bak` 원자 교체를 적용하고 비원자 폴백을 제거했으며, 읽기 전용 소비자에 `allow_repair=False`를 적용했다. `process_manager.py`에 `ps` 커맨드라인 검증과 `SIGTERM → 대기 → SIGKILL`을 적용하고, `trading_watchdog.py`의 락 선확보 후 PID 원자 기록·락 파일 unlink 금지·스폰 핸들 FD 누수 수정을 반영했다.
- **회귀 테스트 (`tests/test_phase0_critical_fixes.py`)**: P0-1 ~ P0-7 전체 핵심 시나리오 회귀 테스트를 추가했다.

## 2026-12-25 거시 레짐 1D EMA60 전환, 워밍업 200봉 교정, Groq/대시보드 정합화, 평균회귀 관측성 개선

- `StrategyPolicy.MACRO_BTC_EMA_PERIOD`를 `100` → `60`으로 변경했다(2022~2026 `KRW-BTC` 확정 일봉 1,599개 연도별 검증 기반: `EMA60` 4년 연속 플러스, 전체 `+315.8%`, MDD `-18.3%`, Calmar `2.48`). 기존 DB·로그·테스트 계약 호환을 위해 `ema100`/`btc_1d_ema100` 키 이름은 보존하고 `macro_regime.ema_period`로 실제 기간을 명시한다.
- `GeminiProvider.SYSTEM_INSTRUCTION`과 Groq `MarketIntelligenceService` 프롬프트를 `1D EMA60`/동적 `EMA{period}`로 동기화했다.
- 일봉 조회 워밍업을 `count=120` → `count=200`(업비트 단일 요청 상한)으로 상향해 초기 SMA 시드 오차(`+4.47%` → `-0.64%`)를 교정했다.
- `MarketIntelligenceService` 프롬프트에 BTC 1D 거시 레짐 상태를 주입하고 `market_intelligence.json`의 선택 필드 `macro_regime`을 통해 대시보드 카드에 `1D MACRO_BEAR · 스윙 차단` 배지 및 종가 비교 문구를 표시한다.
- `MACRO_BEAR_SWING_BLOCK` 감사 페이로드에 `mr_evaluated`, `mr_reject_reason`, `mr_rsi_wilder`, `mr_bb_z`, `mr_btc_7d_change_pct`를 기록하고, `mean_reversion_signal_1h()` 차단 시에도 1H 확정봉이 충분하면 관찰용 지표를 선계산한다.
- `EXCLUDED_STABLE_MARKETS`에 `KRW-USDS`, `KRW-RLUSD`를 추가하고, `scan_mean_reversion_markets()`의 `major_bonus`(10→1)·거래대금 가중(2.0→0.5) 완화 및 스캔 완료 로그를 추가했다.

## 2026-12-23 BTC 거시 레짐 감사

- 거시 레짐 판정에 사용한 확정 일봉의 시작·마감 시각, 종가, EMA100과 캐시 재사용·갱신 여부를 로그와 관련 전략 판단에 기록한다.

## 2026-12-23 업비트 일봉 캐시 갱신

- 일봉 캐시는 1시간 TTL과 09:00 KST 경계 중 먼저 도달하는 시점에 만료된다. 전환 전 요청의 늦은 응답은 폐기하며 조회 실패 시 BTC 거시 레짐을 `MACRO_UNKNOWN`으로 처리한다.
- 회귀 테스트는 09:00 KST 경계의 재조회, 실패 후 복구 시 최신 확정 종가와 EMA100 반영, 지연 응답의 캐시 덮어쓰기 방지를 검증한다.

## 2026-12-22 업비트 Gemini 진입 차단 복구

- 운영 봇에서 매수용 Flash-Lite 목록과 점검 JSON을 주문 루프 밖에서 재검증한다. 실패, 응답 스키마 불일치, 새 차단 추가, 저장 실패에는 차단을 유지한다.

## 2026-12-22 업비트 신규 BUY gemini-flash-lite-latest 최후(3순위) 폴백 정책 통일

- `src/ai_provider.py`: `CONCRETE_TRADING_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")`를 명시하고, `_discover_models()`에서 구체 모델이 1개 이상 존재할 때만 `gemini-flash-lite-latest`를 최후(3순위) 폴백으로 허용하도록 통일했다(구체 모델 부재·`latest` 단독 시 기존 `required_model_unavailable` fail-closed 차단 유지). `3.5`/`3.1` 503 동시 발생 시 동일 사이클 내 즉시 `latest`로 폴백해 불필요한 BUY 차단을 방지한다.
- `tests/test_upbit_gemini_fail_closed.py`, `tests/test_gemini_cooldown_backoff.py`, `docs/agent-rules/exchange-isolation.md`, `docs/project-design/strategy-and-risk.md`: 새 단일 정책 기준과 회귀 테스트를 동기화했다.

## 2026-12-22 Gemini + Groq BUY 전용 2중 합의 검증 (관찰/Shadow 모드) 구현

- `src/buy_consensus_shadow.py`: 기본 비활성화(`AI_BUY_CONSENSUS_SHADOW_ENABLED=false`) 관찰 워커(`BuyConsensusShadowEvaluator`, Bounded Queue `maxsize=16`, 단일 백그라운드 데몬 스레드, 동일 봉 중복 방지)를 추가했다. 확증 편향 차단용 Blind 스냅샷(`build_blind_snapshot`, `SHADOW_FORBIDDEN_KEYS` 재귀 검사로 계좌·민감 키·Gemini 결론 배제), `UPBIT_GROQ_API_KEY` 전용 Groq 호출(`task="entry_eval"`, `reasoning_effort="medium"`, 평시 95% 쿼터 가드), 엄격 스키마 검증(`AGREE_BUY`/`VETO_HOLD`, 오류는 `FAILED_*` 분리), `data/upbit/buy_consensus_shadow.jsonl` 영속 저장 및 그룹별 사후 성과 비교 집계(`summarize_shadow_records`)를 구현했다.
- `src/trading_runtime.py`: `process_entry_gating()`에서 모든 진입·안전 게이트(`refreshed_provider_block` 포함)를 통과한 최종 `BUY` 확정 건에 한해 비블로킹 관찰 훅(`maybe_enqueue_buy_consensus_shadow`)을 호출하고 `entry_audit_payload["buy_consensus_shadow"]` 참조 ID만 선택 기록하도록 연결했다(실거래 결과·지연·fail-closed 영향 없음).
- `scripts/buy_consensus_report.py`: `data/upbit/buy_consensus_shadow.jsonl`과 공개 5분봉 사후 성과(`parallel_entry_eval.outcomes.compute_candidate_outcome` 재사용)를 결합해 `AGREE_BUY` vs `VETO_HOLD` vs `FAILED` 비교 및 Enforcement 승격 기준을 출력하는 읽기 전용 CLI를 추가했다.
- `tests/test_buy_consensus_shadow.py`: 기본 비활성화, Blind 프롬프트·금지 키 차단, 엄격 응답 검증, 비동기 워커·공용 키 차단·중복 방지, 오류 분리·큐 포화 드롭, `TradingCycleEngine.process_entry_gating` 최종 BUY 한정 트리거 및 실거래 BUY 보존, 비교 집계·CLI JSON 출력 단위/통합 테스트를 추가했다.

## 2026-12-22 screener_rank·holding 평가 Groq 1순위 라우팅, Gemini 전패 폴백 정리 및 cache_hits 개선

- `src/gemini_analyzer.py`: 업비트 전용 키(`UPBIT_GROQ_API_KEY`, 공용 키 폴백 금지) 기반 공유 `GroqProvider` 캐시(`_get_groq_provider`, Session 풀 재사용)를 추가하고, `rank_candidate_markets()`(`task="screener_rank"`, `reasoning_effort="low"`)와 `evaluate_holding_position()`(`task="holding_eval"`, `for_emergency=True`, `reasoning_effort="medium"`) 및 `generate_market_briefing()`에 Groq 1순위(미설정·실패 시 기존 Gemini 폴백) 라우팅을 적용했다.
- `src/ai_provider.py`, `src/gemini_analyzer.py`: 운영 실측에서 503·타임아웃 전패(성공률 0%)였던 `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-4-hydrogen`을 `TRADING`/`MACRO`/`BRIEFING` 기본 폴백 및 동적 트레이딩 탐색(`_discover_models`, `fetch_available_models`)에서 배제하고 안정 Flash-Lite 2종(`gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`)으로 통일했다.
- `src/gemini_analyzer.py`, `src/runtime_config.py`: `cache_hits: 0` 원인이었던 ① `_record_cache_hit()`의 `AIProviderTelemetry.record_cache_hit()` 미호출 누락을 동기 기록으로 수정하고, ② 5분(300초) 매매 사이클 경계에서 1~5초 실행 지연으로 매번 만료되던 `GEMINI_ENTRY_CACHE_SEC` 기본값을 300초에서 600초(10분)로 조정했다.
- `tests/test_groq_core_routing_and_cache.py`, `tests/test_gemini_cooldown_backoff.py`, `tests/test_gemini_macro_flash.py`, `tests/test_upbit_gemini_fail_closed.py`, `tests/test_macro_regime_timeout_safety.py`: Groq 1순위/Gemini 폴백, 공용 키 격리, Gemini 쿼터 소진 시 Groq 보유 평가, 전패 모델 배제, 양쪽 텔레메트리 `cache_hits` 동기 기록 및 5분 사이클 경계(305초) 캐시 적중 테스트를 추가·갱신했다.

## 2026-12-22 GroqProvider 커넥션 풀링, 모델 쿨다운 영속화, 사전 쿼터 가드 및 태스크별 reasoning_effort 도입

- `src/groq_telemetry.py`: 모델별 일일 RPD(1,000)·TPD(200,000) 안전선(평시 95%, 긴급 98%)과 `estimated_tokens`를 사전 검증하는 `get_model_quota_status()` 및 `can_call_model()`을 추가하고, `screener_rank`/`entry_eval`/`holding_eval` 한국어 태스크 라벨을 확장했다.
- `src/groq_provider.py`: 프로덕션 호출용 `requests.Session` + `HTTPAdapter` 커넥션 풀링(단위 테스트의 `requests.post` 모킹 호환 유지), 거래소별 모델 쿨다운 영속화(`data/<exchange>/groq_model_cooldowns.json`, 원자적 저장·재시작 복원)와 429(`Retry-After`/일일 한도 UTC 자정)·404(24시간)·5xx(180초 기준)·타임아웃(300초 기준) 지수 백오프(상한 1,800초, HTTP 200 시 리셋), 호출 전 RPD/TPD 쿼터 가드(`can_call_model_safety`, `get_available_models`), 태스크별·모델 패밀리별 `reasoning_effort` 주입 및 미지원 HTTP 400 자동 제거 재시도를 구현했다.
- `tests/test_groq_provider.py`, `tests/test_groq_telemetry.py`: Session 풀링 재사용, 쿨다운 재시작 복원·지수 백오프·429/404/503/Timeout 처리, 사전 RPD/TPD 쿼터 가드(평시/긴급/예상 토큰), 태스크별 `reasoning_effort` 매핑 및 400 재시도 단위 테스트를 추가하고 임시 저장소 격리를 적용했다.

## 2026-12-22 Gemini 모델 우선순위 통일 및 쿨다운 영속화·지수 백오프

- `src/ai_provider.py`, `src/gemini_analyzer.py`: `TRADING_MODELS`, `MACRO_FALLBACK_MODELS`, `BRIEFING_FALLBACK_MODELS` 및 동적 정렬(`_briefing_model_priority_key`, `_macro_model_priority_key`)을 모두 `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-4-hydrogen` 순으로 통일해 503·타임아웃 빈발 모델의 선행 호출과 불필요한 폴백을 줄였다.
- `src/ai_provider.py`: `BaseGeminiProvider`에 거래소별 격리 쿨다운 영속화(`gemini_model_cooldowns.json`, 원자적 저장·재시작 복원, 서브클래스 속성 분리 방지를 위해 `BaseGeminiProvider` 클래스 상태 직접 참조)와 5xx(300초 기준)·타임아웃(600초 기준) 연속 실패 지수 백오프(상한 1800초, HTTP 200 성공 시 연속 실패 카운터 초기화)를 추가했다.
- `tests/test_gemini_cooldown_backoff.py`, `tests/test_gemini_macro_flash.py`, `tests/test_gemini_dynamic_models.py`, `tests/test_upbit_gemini_fail_closed.py`, `tests/test_macro_regime_timeout_safety.py`: 새 우선순위 기준 반영 및 영속화·지수 백오프·성공 시 리셋 단위 테스트(53건 통과)를 추가/갱신했다.

## 2026-12-21 업비트 단독 운영 시 대시보드 통합 탭 숨김

- `dashboard/src/app.js`: `canSelectExchange()`에서 활성 거래소가 2개 이상(`state.enabledExchanges.length > 1`)일 때만 `combined` 탭을 허용하도록 변경하고, 초기 진입 탭을 `state.defaultExchange || 'upbit'`로 맞췄다.
- `dashboard/index.html`: 초기 로드 시 깜빡임 없이 업비트 탭만 활성 표시되도록 `exchange_combined`에 기본 `hidden` 클래스를 추가하고 `exchange_upbit`에 활성 스타일을 적용했다.
- `tests/test_dashboard_frontend_korean.py`: 업비트 단독 게이트웨이 응답 시 `exchange_combined` 숨김 및 `switchExchange('combined')` 호출 시에도 `activeExchange`가 `'upbit'`로 유지됨을 검증하도록 `test_upbit_only_gateway_hides_combined_tab`으로 갱신했다.

## 2026-12-21 전략 분석 읽기 전용 로컬 AI 진단 및 백테스트 제안 API/UI

- `src/analytics_advisor.py`: `AnalyticsService`의 퍼널·KPI 읽기 전용 집계와 허용 5종 파라미터(`TRAILING_START_PCT`, `TRAILING_STOP_PCT`, `MAX_ALT_ALLOC_PCT`, `MIN_ALT_ALLOC_PCT`, `MAX_TOTAL_EXPOSURE_PCT`)만 사용해 로컬 Ollama(`task="analytics_advisor"`)로 진단하고 비교 백테스트 후보를 제안하는 `StrategyAnalyticsAdvisor`를 추가했다. 민감·절대 금액 제외, 범위·상호 제약(`MIN_ALT_ALLOC_PCT <= MAX_ALT_ALLOC_PCT`) 검증, 표본 부족 스킵, 5분 캐시 및 `refresh` 30초 쿨다운, 미가동 시 수치 기반 폴백(Fail-Open)을 적용했다.
- `src/dashboard_server.py`: `GET /api/analytics/advisor?exchange=...&days=...&refresh=...` 읽기 전용 엔드포인트를 추가하고 `src/local_llm_telemetry.py`에 `analytics_advisor`(`전략 분석 AI 진단`) 라벨을 추가했다.
- `dashboard/index.html`, `dashboard/src/app.js`: `#view-analytics`에 온디맨드 `#analytics-advisor-card`를 추가해 진단 요약, 병목 카드, 체크박스 선택형 파라미터 제안 테이블, 참고 관측 포인트, 기존 `POST /api/backtest/run`(토큰 인증 필수) 연동 `[선택 제안으로 7일 백테스트 비교 실행]` 버튼을 구현했다.
- `tests/test_analytics_advisor.py`: 화이트리스트, 절대 금액 배제, 범위·충돌 검증, 표본 부족 스킵, 캐시·폴백, 엔드포인트 테스트를 추가했다.

## 2026-12-21 대시보드 최근 완료 거래 AI 사후 복기 표시 확장

- `src/bot_controller.py`: `recent_trades` 응답에 `lesson_source`(`template`/`local_llm`/`groq`), `lesson`, `root_cause_tag`, `actionable_rule` 및 정제된 `lesson_review` 필드를 명시적으로 정규화해 노출하도록 확장했다.
- `dashboard/src/app.js`: `renderRecentTradesTable()`의 체결 사유 열에 AI 복기 완료 거래(`local_llm`/`groq`)의 출처 배지(`Ollama`/`Groq`), 한국어 원인 태그 배지(`root_cause_tag` 코드 툴팁), 한 줄 교훈(`lesson`, 권장 규칙 툴팁)을 XSS 이스케이프(`escapeHtml`) 적용 상태로 표시하도록 추가했다.

## 2026-12-21 거래 메모리 비동기 AI 사후 복기 및 조건부 교훈 주입

- `src/trade_lesson_reviewer.py`: Gemini 쿼터를 사용하지 않는 단일 백그라운드 데몬 워커(`TradeLessonReviewer`, 기본 `TRADE_MEMORY_AI_REVIEW_ENABLED=true`, `TRADE_MEMORY_REVIEW_PROVIDER_ORDER=local,groq`, `TRADE_MEMORY_REVIEW_TIMEOUT_SEC=15.0`, Bounded Queue `maxsize=32`, `trade_id` 중복 방지)를 추가했다. 민감정보·원화 절대 손익액을 제외한 정제 페이로드와 화이트리스트 기반 JSON 스키마 검증을 적용하고 실패 시 Fail-Open으로 기존 템플릿을 유지한다.
- `src/db_manager.py`: DDL 변경 없이 `trade_memory.raw_data` JSON에 `lesson`, `lesson_source`, `lesson_review`를 병합 갱신하는 `update_trade_review()`를 추가했다.
- `src/trade_memory.py`: `record_completed_trade()` 시 초기 `lesson_source="template"` 동기 저장 후 비동기 복기를 큐에 적재하고, `apply_lesson_review()`로 JSON 메모리(최근 50건)와 SQLite를 갱신하도록 확장했다. `get_feedback_context()`는 레짐·전략·후보 유형·종목 유사도 스코어링, AI 복기 가산점, `root_cause_tag` 중복 방지, 레짐 승률 헤더(표본 3건 이상), 600자 상한 캡을 지원하며 인자 없는 하위 호환 호출을 유지한다.
- `src/trading_runtime.py`: `GeminiAnalyzer.analyze()` 직전에 현재 `btc_regime`, `strategy_mode`, `candidate_type`, `policy_mode`, `market`을 `get_feedback_context()`로 전달하고(테스트 더블 `TypeError` 하위 호환 포함), `src/local_llm_telemetry.py`·`src/groq_telemetry.py`에 `trade_review`(`매매 사후 복기`) 라벨을 추가했다.
- `tests/test_trade_memory_ai_review.py`: 정제 페이로드, 스키마 검증, `local -> groq` 폴백/Fail-Open, 비동기 JSON+SQLite 갱신, 50건 초과 DB 갱신, 조건부 선별·다양성·600자 캡 단위·통합 테스트를 추가하고 회귀 테스트 73건 통과를 확인했다.

## 2026-12-21 진입 후보 병행 평가(연구 기록) 구현

- `src/parallel_entry_eval/` 독립 실행 패키지와 CLI(`select`, `evaluate`, `outcomes`, `report`, `status`)를 추가했다. 기본 비활성화(`PARALLEL_EVAL_ENABLED=false`)이며 주문·잔고·Private WebSocket 클라이언트를 초기화하지 않는다.
- `src/trading_runtime.py`: `MarketEntryInputs`에 선택적 `ai_budget_remaining` 필드를 추가하고, `entry_audit_payload`에 공개 시장 특징(`public_market_features`), 안전 상태(`safety_state`), 게이트 결과(`gating_checks`), `ai_budget_exhausted`, `called_ai`, `local_allow_buy`, `alpha_score`, `strategy_path`만 추가했다. 기존 `action`, `policy_mode`, `block_reasons`, 진입 조건, 후보 순서, 캐시, 타임아웃은 변경하지 않았다.
- `America/Los_Angeles` 날짜 기준 일일 20회 원자적 쿼터 차감(`BEGIN IMMEDIATE`), 429 발생 시 당일 차단, 단일 모델·재시도·폴백 없음, 엄격한 응답 검증(`관망` 변환 금지), 미래 데이터·민감정보 배제, 대조군 매칭 및 비용 공제 전/후 사후 성과 집계를 구현했다.
- `tests/test_parallel_entry_eval.py`: 격리 테스트 10건 및 `tests/test_trading_runtime.py` 회귀 테스트 40건 통과를 확인했다. 운영 Gemini 호출·스케줄러 등록·봇 재시작은 수행하지 않았다.

## 2026-12-21 스윙 데이터 장애 및 AI 손절 보호

- 4H 확정봉 실패를 포지션별 최초 관측 시점부터 측정하고, 복구 시 초기화한다. 12시간 연속 실패 뒤에만 데이터 장애 보호 청산을 허용한다.
- AI `RUNNER_HOLD`와 `TIGHTEN_STOP`에서 수익률, 평단 대비 하한, 현재가 대비 여유를 공통으로 검증한다.

## 2026-12-21 통합 신규 매수 상태

- 업비트 단독 운영에서도 통합 탭을 제공한다.
- 통합 신규 매수 가능 여부, 차단 사유와 잠금 종목을 활성 거래소 기준으로 집계한다.

## 2026-12-21 완료 거래 표시 보완

- 업비트 최근 완료 거래 내역에 직전 확정 매수와 교차 검증된 회계 연결 차단 전량 매도의 순실현손익을 표시한다.

## 2026-12-17 주문 대사 및 재정정

- 미체결 체결가 경고를 방지하고 REST 원본 상태와 내부 상태를 함께 저장한다.
- 5분 사이클에서 기존 계획가 이내의 재정정을 취소보다 먼저 최대 한 번 시도하며, 취소와 잔여 수량은 REST로 확인한다.
 
 버전별 상세 근거는 관련 커밋과 설계 문서를 함께 확인한다. 이후 변경은 관련 설계 문서 갱신과 동시에 맨 위에 추가한다.

## 2026-12-16 스윙 진입 과열 차단·손절 전 잔고 재조회·전략 태그 보강 및 문서 동기화

- `src/strategy_engine.py`, `src/market_screener.py`: `StrategyPolicy.SWING_MAX_CHANGE_RATE`(0.15) 및 `SWING_MAX_4H_EMA20_DISPARITY`(1.15)를 추가해 스윙 스크리너의 당일 급등 상투 추격과 4H EMA20 과열 이격 진입을 차단했다.
- `src/realtime_engine.py`, `src/trading_runtime.py`: 실시간 손절 및 `SWING_TREND_STOP` 청산 시 봇 미체결 주문 취소 건수가 있으면 가용 잔고를 재조회(봇 보유 수량 상한 유지)한 뒤 시장가 매도 수량을 산정하도록 보강했다.
- `src/order_safety/fill_processor.py`: 확정 매도 체결을 `trade_memory`에 기록할 때 `strategy_mode`, `candidate_type`, `policy_mode`를 `strategy_tags` 리스트로 함께 전달해 SQLite `strategy_tags` 컬럼 누락을 보완했다.
- `docs/project-design/strategy-and-risk.md`, `docs/project-design/execution-and-safety.md`: 레짐별 노출도·스윙 캡 현행화 및 위 변경사항을 반영했다.
- `tests/test_swing_improvements.py`: 스윙 과열 차단, 손절 전 잔고 재조회, `strategy_tags` 전달 단위 테스트 4건을 추가하고 통과를 확인했다.

## 2026-12-16 24h 종목 분석·전략 분석 대시보드 버퍼링 정리

- `src/dashboard_server.py`, `src/web_server.py`: `get_analysis_24h_reports()` 기본 동작에서 불필요한 Google Drive(`24h_reports`) 자동 동기화를 비활성화(`auto_sync=False`)하고, `dashboard_server.py`에서 `_analysis_24h_cache`와 `_held_symbols_cache`(60초 TTL)를 연결해 반복 업비트 잔고·현재가 REST 조회를 제거했다.
- `dashboard/src/app.js`: `fetchStrategyAnalytics()`에 거래소·기간별 30초 프론트엔드 캐시(`state.analyticsCache`)를 적용해 동일 조건 재진입 시 즉시 렌더링하고, 동일 키 재조회 중 기존 DOM을 먼저 숨기지 않도록 개선했다(거래소·기간 변경 시에는 기존처럼 즉시 초기화해 출처 혼선을 차단).

## 2026-12-15 일일 손익 중복 방지

- 확정 매도 체결의 지문과 일일 손익을 같은 파일에 저장하고, 재시작 후 동일 증분을 재처리해도 손익 통계가 중복 적용되지 않도록 했다. 손익 파일 저장 실패 시 메모리 변경을 되돌린다.
- 거래 메모리·쿨다운의 완전한 복구 및 매수 수수료를 포함한 운영 회계는 아직 연결되지 않았다.

## 2026-12-15 스윙 포트폴리오 및 누적 체결 모형 보강

- 포트폴리오 백테스터에 스윙 진입, 기본 손절 및 추세 청산 실험 경로를 추가했다. 시간축 불일치는 차단한다. 운영 전략 전체 및 대시보드 연동은 아직 미완료다.
- 누적 평균 체결가에서 증가분 체결가와 수수료를 계산하는 순수 함수를 추가했다. 운영 손익·저널에는 연결하지 않았다.

## 2026-12-15 백테스트 4시간봉 경계 보정

- 5분봉을 UTC 4시간 경계에 맞춰 묶으며, 누락·중복된 과거 구간은 추세 자료로 사용하지 않는다. 진행 중 최신 구간은 확정봉 선택 단계에서 제외한다.
- 실제 4시간봉 자료가 없고 5분봉에 공백이 많은 종목에서는 신규 진입이 보수적으로 차단될 수 있다. AI·호가·실시간 청산을 포함한 전체 운영 전략 재현은 미완료다.

## 2026-12-15 회계 장애 재현 및 스윙 백테스트 한계 조사

- 주문 저널 저장 실패 뒤 동일 체결 재처리 시 일일 손익 갱신이 중복될 수 있음을 격리 모의 검증으로 확인했다. 운영 수수료 회계 연결은 미완료다.
- 공개 5분봉을 이용한 단일 종목 실험과 운영 전략 재현 한계를 `reports/archive/2026-12-15-백테스트-회계검증.md`에 기록했다. 전체 전략 검증이나 수익성 증거가 아니다.

## 2026-12-15 공개 캔들 사후 비교 및 수수료 배분 모형

- 확정 5분봉을 이용한 두 손절의 사후 관찰과 단순 반사실 가정을 `reports/archive/2026-12-15-손절-사후검증.md`에 기록했다. 완전한 전략 백테스트가 아니다.
- 복수 매수·분할 매도의 평균 원가와 수수료 배분을 독립 순수 함수로 구현하고 중복 처리·상태 복구를 합성 데이터로 시험했다. 운영 주문·실현손익에는 연결하지 않았다.

## 2026-12-15 주문 비용 관측 및 테스트 검증 개선

- 실제 제출 예정 가격을 기준으로 가정된 수수료·청산 슬리피지를 반영한 손익비를 로그에 기록한다. 관측 전용이며 매수 차단 또는 체결 확정 기준으로 사용하지 않는다.
- 5분 주기 테스트의 대사 준비 모의 객체가 마켓 인자를 수용하도록 수정해 내부 예외가 성공 결과에 가려지지 않도록 했다.
- 기존 확정 체결 성과 집계는 매수 수수료를 배분하지만 복수 매수 매칭이 제한적이다. 운영 손익 회계 변경과 과거 캔들 기반 성과 검증은 완료 전이다.

## 2026-12-15 스윙 손절 및 주문 기록 정합성

- 5분 주기와 실시간 감시의 전략별 기본 손절을 통일했다. 스윙 기본 손절은 평단 대비 -5.5%로, 기존 5분 주기의 -1.8%보다 손실 위험이 커질 수 있다.
- 계획 진입가를 스마트 주문·재정정 상한으로 유지하고 리스크 예산 증액을 방지했다. 계획가가 없는 기존 주문의 자동 정정은 생략한다.
- 주문 저널 상태를 SQLite에 보존하고 손절 가격 로그 정밀도를 높였다. 과거 DB는 소급 수정하지 않았다.
- ATR 임계값, 매수 수수료 회계 및 과거 성과 우위는 검증되지 않아 별도 변경하지 않았다.

## 2026-12-13 `RISK_OFF` 진입 임계값 균형 완화 (옵션 2)

- **진입 필터 임계값 조정 (`src/strategy_engine.py`, `src/trading_runtime.py`)**:
  - 최근 7일간 업비트 운영 데이터(`strategy_decisions` 19,328건)에서 `RISK_OFF` 94.56% 고착 및 1차 퀀트 통과율 0.61% 병목이 확인되어 임계값을 균형 완화했다.
  - `StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF`: `80` → `72` (`src/trading_runtime.py` 폴백 기본값 포함)
  - `StrategyPolicy.ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF`: `80` → `75`
  - `StrategyPolicy.PCT_B_MAX_RISK_OFF` 및 `PULLBACK_PCT_B_MAX_RISK_OFF`: `0.65` → `0.72`
  - `StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH`: `0.006` (0.6%) → `0.003` (0.3%)
- **테스트 및 문서 갱신**:
  - `tests/test_risk_off_enhanced_gates.py`, `tests/test_trading_runtime_risk_off_guards.py`, `tests/test_leader_breakout_and_ai_direct_block.py`를 새 임계값 기준으로 갱신했다.
  - `docs/project-design/strategy-and-risk.md`를 갱신했다.

## 2026-12-13 Groq `CAUTION_PULLBACK` 레짐의 `RISK_OFF` 격상 조건 완화

- **Groq 조정 경계 임계값 도입 (`src/strategy_engine.py`, `src/trading_orchestrator.py`)**:
  - `StrategyPolicy.GROQ_CAUTION_PULLBACK_RISK_OFF_MIN_SCORE = 65`를 추가하고, `TradingOrchestrator.classify_market_regime()`에서 Groq 거시 인텔리전스가 `CAUTION_PULLBACK`을 반환하더라도 `risk_score >= 65`일 때만 `RISK_OFF`로 격상하도록 완화했다. (`risk_score < 65`이면 로컬 BTC 레짐 유지)
  - `BEAR_REGIME`(즉시 `RISK_OFF`) 및 `CRASH` / `risk_score >= 85`(즉시 `CRASH` 차단) 규칙은 그대로 유지했다.
- **테스트 및 문서 갱신**:
  - `tests/test_market_intelligence.py`에 `CAUTION_PULLBACK` 위험도 경계(`60 < 65` 시 `NORMAL` 유지, `65 >= 65` 시 `RISK_OFF` 격상) 검증을 반영하고 통과 확인했다.
  - `docs/project-design/strategy-and-risk.md`를 갱신했다.

## 2026-12-13 KST 날짜 변경 시 연속 손실(`consecutive_losses`) 리셋 반영

- **리스크 배율 날짜 격리 (`src/risk_manager.py`)**:
  - `DailyRiskManager.update_daily_equity()`에서 KST 날짜가 바뀔 때 일일 손익·거래 통계와 함께 `consecutive_losses = 0`으로 초기화하도록 수정했다.
  - `DailyRiskManager._load_state()`에서도 저장된 상태 파일의 `date`가 현재 KST 날짜와 다르면 `consecutive_losses = 0`으로 초기화해, 재시작 직후에도 이전 날짜의 연속 손실이 당일 자본 배율(`get_risk_scale_factor()`)을 축소하지 않도록 보강했다.
- **테스트 및 문서 갱신**:
  - `tests/test_risk_manager.py`에 `test_daily_risk_manager_resets_consecutive_losses_on_kst_date_change`를 추가해 자정 전환 및 다음 날 재시작 시 `consecutive_losses`와 자본 배율(1.0) 복원을 검증했다.
  - `docs/project-design/strategy-and-risk.md`를 갱신했다.

## 2026-12-13 스윙 전용 모드 감사 결함 수정 및 SSOT/회귀 테스트 복구

- **Critical / High 실거래·리스크 결함 수정**:
  - `src/market_screener.py`: `StrategyPolicy.is_macro_shock_active()`의 튜플 반환값을 안전 언패킹해 `RISK_OFF` 비쇼크 구간 스윙 스캔이 차단되던 결함을 수정했다.
  - `src/strategy_engine.py`: `entry_signal(..., entry_type="SWING")`에서 `RISK_OFF` `relative_strength`를 소수 비율(`SWING_RISK_OFF_MIN_RS_PCT / 100.0`) 기준으로 비교하도록 통일했다.
  - `src/trading_runtime.py`: 스윙 알트코인에도 `RISK_OFF` 비중(25%)·금액(40만 원) 상한 및 심야 비중 상한이 일관 적용되도록 보강하고, 메이저 스윙 목표가(+5.0%), `policy_mode="SWING"`, `candles_1h` 캐시 키 일관화를 반영했다.
  - `src/risk_manager.py`: `TrailingStopTracker.check_position()`의 메이저 스윙 자동 본전 스탑 기준(+1.8%)을 `is_breakeven_active()`와 통일하고, `reconcile_markets()` 복구 시 `order_journal`의 `entry_strategy_snapshot.strategy_mode`를 우선 복원하도록 수정했다.
- **SSOT · AI 폴백 · 백테스트 · 문서 동기화**:
  - `src/gemini_analyzer.py`: `_run_local_quant_engine()`에 `SWING` 알파 기준 분기를 추가하고, 도달 불가 중복 `elif` 및 구버전 단타 문구를 정리했다.
  - `src/order_safety/fill_processor.py`: `trade_memory.record_completed_trade()`에 `strategy_mode`, `candidate_type`, `policy_mode`를 전달하도록 보완했다.
  - `src/backtest.py`: `run_backtest(..., entry_type="SWING")` 및 `synthesize_4h_candles()` 기반 스윙 백테스트 모드를 추가했다.
  - `docs/project-design/strategy-and-risk.md`의 `AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT`(+20.0%) 표기를 코드 SSOT와 동기화했다.

## 2026-12-13 단타 폐지 및 스윙(1H/4H 추세 추종) 중심 전환

- **스윙 전용 모드 (`StrategyPolicy.SWING_ONLY_MODE = True`) 및 레짐별 스윙 슬롯 확대**:
  - `src/strategy_engine.py`, `src/trading_orchestrator.py`, `src/trading_runtime.py`, `src/runtime/swing_cache.py`를 개편해 단타 신규 진입 경로를 차단하고 스윙(`SWING`) 후보 중심으로 전환했다. (기존 보유 포지션 감시·청산 로직은 유지)
  - `REGIME_SWING_CAP`을 `BULL_TREND=8`, `NORMAL=4`, `RISK_OFF=2`(비쇼크 구간 RS 주도주 한정), `CRASH=0`으로 조정했다.
- **스윙 스크리너·1H/4H 진입 게이트·AI 프롬프트 동기화**:
  - `src/market_screener.py`의 일반 알트 스윙 최소 거래대금을 `100억 원`(`SWING_MIN_TRADE_VALUE_KRW`), 메이저 가산점을 `15.0`으로 조정하고 `RISK_OFF` 비쇼크 시 `RS >= +1.5%` 주도주 필터를 적용했다.
  - `evaluate_swing_trend_entry()`와 `entry_signal(..., entry_type="SWING")`에 1H EMA20/50 정배열·지지 및 스윙 전용 진입 게이트를 구현했다.
  - `src/gemini_analyzer.py`와 `src/ai_provider.py`(`GeminiProvider.SYSTEM_INSTRUCTION`)를 스윙 중심 및 `RISK_OFF` 유연형 기준으로 동기화했다.
- **검증 및 문서**:
  - `tests/test_swing_only_transition.py`를 추가해 `tests/test_swing_4h_safety.py`, `tests/test_swing_strategy.py`와 함께 18개 테스트 통과를 확인했다.
  - `docs/project-design/strategy-and-risk.md`를 갱신했다.

## 2026-12-12 로그·리포트 외장 저장소(`/Volumes/WD/upbit-logs/`) 이전 및 마운트 가드 추가

- **외장 볼륨 심볼릭 링크 이전 (`logs`, `reports`, `24h`)**:
  - 프로젝트 루트의 `logs/`, `reports/`, `24h/` 데이터를 `/Volumes/WD/upbit-logs/{logs,reports,24h}`로 이전하고 프로젝트 루트에 심볼릭 링크를 연결했다.
  - `.gitignore`에 `logs`, `logs/`, `reports`, `reports/`, `24h`, `24h/`를 추가하고 기존 추적 중이던 `reports/`, `24h/` 파일을 Git 인덱스에서 제외했다.
- **마운트 검증 가드 추가 (`scripts/_common.sh`, `start_all.sh`, `restart_all.sh`, `restart_upbit.sh`, `restart_dashboard.sh`, `start_sheets_sync.sh`)**:
  - `ensure_external_log_storage()`를 추가해 심볼릭 링크 대상 디렉터리 마운트 완료를 최대 30초 대기·검증한 뒤 프로세스를 기동하도록 보강했다.
- **설계 문서 갱신 (`docs/project-design/operations-and-observability.md`)**:
  - 외장 저장소 심볼릭 링크 운영 방식 및 마운트 가드 동작을 반영했다.

## 2026-12-12 업비트 전용 코드·설정·대시보드·문서 정리

- **빗썸 전용 모듈 및 진입점 제거**:
  - `src/bithumb_api.py`, `src/bithumb_ai.py`, `src/main.py`, `src/watchdog.py`, `src/private_websocket_manager.py`, `src/websocket_manager.py`와 빗썸 전용 테스트(`tests/test_bithumb_api.py`, `tests/test_bithumb_gemini_provider.py`)를 제거했다.
  - 직전 작업에서 `src/bithumb_api.py`와 `src/private_websocket_manager.py`에 반영됐던 `get_order` 예외 전파 및 `identifier` 정규화 보완은 `src/upbit_api.py`와 `src/upbit_private_websocket.py`에 동일하게 존재함을 확인했다.
- **공통 모듈·대시보드·스크립트·규칙 업비트 전용화**:
  - `src/exchange_adapter.py`, `src/ai_provider.py`, `src/gemini_analyzer.py`, `src/groq_provider.py`, `src/groq_telemetry.py`, `src/external_macro_briefing.py`, `src/market_intelligence.py`, `src/market_screener.py`, `src/backtest.py`, `src/backtest_runner.py`, `src/bot_controller.py`, `src/realtime_engine.py`, `src/risk_manager.py`, `src/trading_runtime.py`, `src/process_manager.py`, `src/dashboard_server.py`, `src/analysis_24h_generator.py`, `src/daily_quant_reporter.py`, `src/market_context_reporter.py`, `src/sheets/manual_position_collector.py` 및 프론트엔드(`dashboard/`)를 업비트 전용으로 정리했다.
  - `.env.sample`, `pyproject.toml`, `scripts/`, `README.md`, `PROJECT_DESIGN.md`, `docs/project-design/*.md`, `docs/agent-rules/*.md`, `AGENTS.md`, `.cursor/rules/`, `tools/check_design_docs.py`를 업비트 전용 구조와 일치시켰다.
- **사용자 데이터 보존**:
  - `.env`, `.env.bithumb`, `.env.upbit`, `data/`, `logs/`, `reports/`, `24h/` 내 기존 데이터 및 과거 이력 문서는 삭제하지 않고 보존했다.

## 2026-12-12 주문·대사·보유량 격리 운영 위험 보완

- **재호가 부분체결 과다 매수 차단 (`src/realtime_engine.py`)**:
  - `requote_pending_orders()`가 취소 및 REST 단건 대사 후 `CANCELED` 상태와 확정 잔여 수량(`requested_volume - processed_executed_volume`)만 재주문하도록 수정했다.
- **REST 대사 실패 은폐 및 `UNKNOWN` 복구 단절 해소 (`src/bithumb_api.py`, `src/exchange_adapter.py`, `src/order_safety/journal.py`, `src/order_safety/executor.py`)**:
  - `BithumbAPI.get_order()`가 조회 실패 시 `{}` 대신 예외를 전파하도록 변경하고, `OrderJournal._parse_and_validate_remote_order()`가 빈 응답을 거부하도록 보강했다.
  - `ExchangeAdapter.get_order_by_client_id()`가 `client.get_order(client_order_id=...)`로 위임하도록 연결하고, `SafeOrderExecutor.submit()`이 5xx(`500/502/503/504`) 및 JSON 파싱 오류를 `FAILED` 대신 `OrderStatus.UNKNOWN`으로 마킹하도록 수정했다.
- **혼합 보유 수량 상한·저널 500건 보존·취소 후 대사 통일 (`src/order_safety/journal.py`, `src/realtime_engine.py`, `src/bot_controller.py`, `src/order_safety/fill_processor.py`, `src/private_websocket_manager.py`)**:
  - `OrderJournal._save()`가 500건 이전의 미해결·활성 포지션 주문을 함께 보존하도록 개선하고, `get_bot_position_volume()`을 통해 실시간 청산 시 수동 보유분 초과 매도를 차단했다.
  - `BotController.cancel_bot_open_orders()`도 `RECONCILIATION_PENDING` 전이 후 단건 REST 대사를 거치도록 통일하고, `OrderFillProcessor`의 2차 분할익절 라벨 및 잔량 0 판정(`<= 1e-8`), `BithumbPrivateWebSocketClient`의 `identifier` 정규화를 보완했다.
- **회귀 테스트 및 설계 문서 갱신 (`tests/test_audit_safety_fixes.py`, `docs/project-design/execution-and-safety.md`)**:
  - 7개 핵심 안전 시나리오 단위 테스트를 추가하고 주문·안전성 설계 문서를 갱신했다.

## 2026-12-12 통합형 「외부 시장 환경 + 봇 대응 복기」 리포트 스케줄러 연동

- **봇 부트스트랩 일일 리포트 스케줄러 통합 (`src/trading_bot_bootstrap.py`, `src/main_upbit.py`)**:
  - `TradingBotBootstrap`의 일일 AI 리포트 크론·지연 재시도 등록 로직을 `_register_daily_report_job_with_retry()` 공용 헬퍼로 통합하고 `run_market_context_report` 콜백을 추가했다.
  - `src/main_upbit.py`에 `run_upbit_market_context_report()`를 추가해 매일 `09:01:00` KST에 `reports/market_context_report_{YYYYMMDD}.md`를 자동 생성·텔레그램 알림 전송하고, 실패 또는 템플릿 폴백 시 최대 2회 자동 재시도하도록 연동했다.
- **단위 테스트·문서 갱신 (`tests/test_trading_bot_bootstrap.py`, `docs/project-design/operations-and-observability.md`)**:
  - `09:00:30` `upbit_daily_quant_report` 및 `09:01:00` `upbit_market_context_report` 크론 잡 등록과 재시도 잡 예약을 검증하는 단위 테스트를 추가했다.

## 2026-12-12 Gemini RPD 부담 절감 및 Groq AI 우선 활용 확대

- **거시 레짐 진단 중복 호출 생략 (`src/trading_orchestrator.py`, `src/trading_bot_bootstrap.py`)**:
  - `MarketIntelligenceService`(Groq) 유효 캐시(1200초 이내)가 존재할 때는 `analyzer.diagnose_macro_regime()`(Gemini) 추가 호출을 건너뛰고, Groq 캐시가 없거나 만료됐을 때만 Gemini 폴백을 호출하도록 개선했다.
- **09:00 시황 브리핑 Groq 1순위 전환 (`src/gemini_analyzer.py`)**:
  - `generate_market_briefing()`에서 Groq API를 우선 시도하고, 미설정·실패·품질 미달 시에만 기존 Gemini `complete_text()`로 폴백하도록 변경했다.
- **일일 리포트 2종 Groq 우선 전환 (`src/daily_quant_reporter.py`, `src/market_context_reporter.py`)**:
  - 리포트 생성 폴백 순서를 `Groq → Gemini Flash → 로컬 Ollama → 정량 팩트 템플릿`으로 전환해 Gemini Flash 일일 할당량 소모를 줄였다.
- **회귀 테스트 보강 (`tests/test_groq_telemetry.py`, `tests/test_gemini_dynamic_models.py`)**:
  - `generate_market_briefing`의 Groq 우선 호출 및 `GroqTelemetry` 기록 검증 테스트를 추가하고, Gemini 브리핑 단위 테스트의 Groq 환경변수 격리를 추가했다.

## 2026-12-12 Groq AI 일일 사용량·토큰 텔레메트리 및 업비트 중심 대시보드 카드 추가

- **Groq 일일 영속 텔레메트리 신설 (`src/groq_telemetry.py`)**:
  - 거래소 스코프별로 격리된 `data/<exchange>/groq_usage_daily.json` 저장소와 UTC 자정(09:00 KST) 기준 일일 롤오버를 구현해 호출 수, 성공/실패, 429 제한, 프롬프트/완료/총 토큰, 모델별·용도별(`market_intelligence`, `analysis_24h`, `daily_report`, `market_context_report`) 통계를 추적한다.
- **Groq 호출부 계측 연동 (`src/groq_provider.py`, `src/market_intelligence.py`, `src/analysis_24h_generator.py`, `src/daily_quant_reporter.py`, `src/market_context_reporter.py`)**:
  - `complete_json()`, `complete_text()` 및 일일 리포터 `_call_groq()` 폴백 호출 시 `usage` 토큰과 오류·지연시간이 `GroqTelemetry`에 자동 기록되도록 연동했다.
- **대시보드 API 및 업비트 중심 UI 추가 (`src/bot_controller.py`, `src/dashboard_server.py`, `dashboard/index.html`, `dashboard/src/app.js`)**:
  - 기존 응답 계약(`exchange`, `gemini`, `local_llm`)을 유지한 채 `api_usage.groq`·`api_usage.groq_upbit` 필드를 추가하고, 대시보드 `#api_cards_grid`에 업비트 Groq AI 카드(`#api_card_groq_upbit`)를 배치해 RPD/TPD 소진율, 모델별 호출·토큰, 평균/최근 지연시간, 최근 이벤트를 표시한다.
- **테스트 및 문서 갱신 (`tests/test_groq_telemetry.py`, `tests/test_dashboard_server.py`, `docs/project-design/operations-and-observability.md`)**:
  - 스코프 격리, 토큰·429 집계, UTC 일일 롤오버, 대시보드 UI 요소 검증 테스트를 추가하고 운영·관측성 문서를 갱신했다.

## 2026-12-11 업비트 단일 운영 기준 스크립트 및 프로세스 매니저 정리

- **프로세스 매니저 `ENABLED_EXCHANGES` 일관성 강화 (`src/process_manager.py`)**:
  - `stop_action("all")`이 `bithumb`을 무조건 포함하던 동작을 `get_enabled_exchanges()` 기준으로 변경해 활성 거래소(현재 `upbit`)와 `dashboard`만 종료하도록 정리했다.
  - CLI 거래소 미지정 시 기본값을 `bithumb` 하드코딩 대신 `get_enabled_exchanges()`의 첫 번째 활성 거래소(fallback `upbit`)로 변경했다.
- **루트 쉘 스크립트 정리 (`restart_bithumb.sh` 삭제, `restart_upbit.sh`, `restart_dashboard.sh`)**:
  - 미사용 `restart_bithumb.sh`를 제거하고, `restart_upbit.sh`·`restart_dashboard.sh`가 `scripts/_common.sh`의 `resolve_project_python`을 공통 사용하도록 통합했다.
- **유틸리티 CLI 스크립트 `ENABLED_EXCHANGES` 반영 (`scripts/generate_24h_reports.py`, `scripts/send_test_telegram.py`)**:
  - `--exchange` 또는 대상 인자를 생략할 때 `.env`의 `ENABLED_EXCHANGES` 설정을 읽어 활성 거래소만 대상으로 실행하도록 개선했다(명시적 인자 지정 시 기존 동작 유지).
- **문서 갱신 (`README.md`, `docs/project-design/operations-and-observability.md`)**:
  - `restart_bithumb.sh` 제거 및 `ENABLED_EXCHANGES` 기준 운영 스크립트 동작을 반영했다.

## 2026-12-11 Gemini 가용 5종 모델 동기화 · 20 RPD 한도 보호 · 구형 모델 사전 배제

- **구형/종료 Gemini 모델 동적 탐색 사전 배제 (`src/gemini_analyzer.py`)**:
  - `GeminiAnalyzer._is_supported_model_generation()`을 추가하여 `ListModels` 기반 모델 탐색(`fetch_available_models`, `fetch_available_briefing_models`, `fetch_available_macro_models`)에서 `gemini-2.5-flash-lite` 등 버전 `3.0` 미만 구형/종료 모델을 사전 제외하도록 개선했다(`latest` 별칭은 유지).
- **HTTP 404 미지원/종료 모델 24시간 블랙리스트 등록 (`src/ai_provider.py`)**:
  - `BaseGeminiProvider._register_unsupported_model_404()`를 추가하여 `complete_json()`·`complete_text()`에서 HTTP 404 발생 시 기존 30분(1800초) 단기 쿨다운 대신 24시간(86400초) 쿨다운을 등록하고 `GeminiAnalyzer._MODEL_BLACKLIST`에도 동기화해 반복 호출을 차단했다.
- **`gemini-4-hydrogen` 20 RPD 일일 한도 보호 및 Fallback 목록 5종 정리 (`src/gemini_telemetry.py`, `src/ai_provider.py`, `src/gemini_analyzer.py`, `src/daily_quant_reporter.py`)**:
  - `quota_limit_for_bucket("gemini-4-hydrogen")` 및 빗썸 한도 체크(`can_call_model_safety`)에서 `hydrogen` 모델 한도를 `20` RPD로 반영해 95% 선제 차단이 동작하도록 수정했다.
  - `MACRO_FALLBACK_MODELS`, `BRIEFING_FALLBACK_MODELS`, `GEMINI_FLASH_CANDIDATE_MODELS`에서 미지원 모델(`gemini-3.7-flash`, `gemini-3.5-flash`, `gemini-3-flash`, `gemini-flash-latest`)을 제거하고 실제 가용 5종(`gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`) 기준으로 통일했다.
- **회귀 테스트 추가·갱신 (`tests/test_gemini_dynamic_models.py`, `tests/test_gemini_quota_guard.py`, `tests/test_bithumb_gemini_provider.py`, `tests/test_upbit_gemini_fail_closed.py`, `tests/test_gemini_macro_flash.py`, `tests/test_daily_quant_reporter.py`)**:
  - 3.0 미만 모델 사전 배제, HTTP 404 24시간 블랙리스트 등록, `gemini-4-hydrogen` 20 RPD 한도 검증을 추가하고 5종 모델 목록에 맞게 기존 테스트를 동기화했다.

## 2026-12-11 급등 추세추종 + 러너 전략 및 25~30% 집중 사이징 개편

- **포지션 집중 비중 및 레짐 총 노출 상향 (`src/strategy_engine.py`, `src/runtime_config.py`, `.env`)**:
  - `MIN_ALT_ALLOC_PCT=0.20`, `MAX_ALT_ALLOC_PCT=0.30`, `NIGHT_SESSION_MAX_ALLOC_PCT=0.20`, `RISK_OFF_MAX_ALT_ALLOC_PCT=0.25`(`RISK_OFF_MAX_ALT_BUDGET_KRW=400000`)로 상향하고 `REGIME_MAX_EXPOSURE`(`RISK_OFF 0.70`, `NORMAL 0.80`, `BULL_TREND 0.90`)를 확대했다.
- **급등 초입·주도주 진입 필터 완화 (`src/strategy_engine.py`, `src/gemini_analyzer.py`, `src/ai_provider.py`)**:
  - `MOMENTUM_EARLY_MAX_CHANGE_RATE=0.080`, `RS_LEADER_EARLY_MAX_CHANGE_RATE=0.150`, `MAX_MA20_DISPARITY=1.050`/`1.080`, `RSI_MAX=75.0`/`70.0`/`82.0`, `AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT=0.20`, `MOMENTUM_BREAKOUT_ALLOC_RATIO=1.00`을 반영하고 업비트/빗썸 Gemini 프롬프트·`SYSTEM_INSTRUCTION`을 동기화했다.
- **익절 축소·러너 트레일링·타임스탑 완화 (`src/strategy_engine.py`, `src/risk_manager.py`, `.env`)**:
  - 1차 분할익절(`+6.0%`, 30%)·2차 분할익절(`+15.0%`, 30%) 이후 잔여 40% 러너 물량이 `-4.5%`(상승장 `-5.0%`, +15% 이상 고수익 구간 `-5.5%`) 버퍼로 랠리를 추종하도록 개편하고, 타임스탑을 `240분`(상승장 `360분`)으로 확대했다.
- **회귀 테스트 갱신 및 추가 (`tests/test_runner_trend_strategy.py`, `tests/test_strategy_policy_ssot.py`, `tests/test_bull_trend_strategy.py`, `tests/test_trade_improvement_guards.py`, `tests/test_relative_strength.py`)**:
  - 신규 러너 전략 단위 테스트를 추가하고 관련 SSOT·사이징 테스트를 새 기준에 맞게 갱신했다.

## 2026-12-10 업비트 전략 진입 병목 완화 · 호가 틱 비용 방어 · 대시보드 로그 UI 정제

- **약세장(`RISK_OFF`) 고알파 진입 병목 완화 및 비중 보정 (`src/strategy_engine.py`, `src/trading_runtime.py`)**:
  - `RISK_OFF`에서 알파 80점 이상·1H MTF·반등확인을 동시 충족한 후보는 5분봉 MACD 비양수 시 하드 차단 대신 `alloc_multiplier=0.70`으로 비중 축소 진입을 허용했다.
  - 전고점 0.3% 완화(`PULLBACK_SOFT_PASS_MIN_ALPHA`)는 최근 1000봉 업비트 포트폴리오 백테스트에서 상투 추격 증가(32→51건, -2.75%→-5.31%)가 확인되어 기본값 `999`(비활성, 0.6% 마진 유지)로 보호했다.
- **호가 슬리피지 강제 차단 및 저가 코인 틱 비용 방어 (`src/order_safety/orderbook.py`, `src/market_screener.py`, `src/strategy_engine.py`, `.env`)**:
  - `calculate_tick_ratio()`와 `evaluate_buy_orderbook_impact(..., max_spread_pct)`를 추가하고 `.env`의 `ORDERBOOK_SLIPPAGE_ENFORCEMENT=true`를 활성화했다.
  - `MarketScreener`에서 1호가 비율(`MAX_TICK_RATIO=0.0030`) 초과 종목을 제외하고 `get_effective_breakeven_min_pct()`에 `tick_ratio`를 반영해 마이너스 본전방어를 예방했다.
- **백테스트 포트폴리오 분할익절 호출 정합성 수정 (`src/backtest.py`)**:
  - `run_portfolio_backtest()`의 `calculate_partial_take_profit_volume()` 키워드 인자 불일치를 현재 시그니처에 맞게 수정하고 `alloc_multiplier`를 반영했다.
- **대시보드 비정상 운영 로그·의사결정 피드 UI 정제 (`dashboard/index.html`, `dashboard/src/app.js`)**:
  - 비정상 운영 로그에서 `구성요소` 열과 중복 선두 시각·`[upbit]` 표기를 제거해 `일시 | 수준 | 내용` 3열로 정리(`워치독`·`대시보드`만 태그 표시)하고, AI·필터 의사결정 피드에서 `거래소` 열을 제거했다.

## 2026-12-10 대시보드 중복 코드 통합 · 비핵심 UI 축소 · 경량 폴백 정리

- **공용 마크다운/새니타이저 모듈 통합 (`dashboard/src/utils/markdown.js`, `dashboard/src/app.js`, `dashboard/reports.html`, `dashboard/analysis_24h.html`)**:
  - 3개 파일에 중복 구현되어 있던 마크다운 폴백 파서·인라인 포매터·파일 크기 변환·XSS 정제 로직을 `dashboard/src/utils/markdown.js`로 통합하고 `sanitize.js`를 재사용하도록 정리했다.
- **실시간 화면 비핵심·중복 UI 축소 (`dashboard/index.html`, `dashboard/src/app.js`)**:
  - 하단 `#dashboard-policy-guide` 카드를 기본 접힘 상태의 `<details>` 아코디언으로 축소(기존 `#policy_*` DOM ID 계약 유지)해 실시간 관제 화면의 세로 점유를 줄이고, `renderApiUsagePanel()`의 중복 `opacity-30` 토글을 제거해 `syncExchangeVisibility()`의 `hidden` 제어로 일원화했다.
- **대시보드 서버 인라인 폴백 경량화 (`src/dashboard_server.py`, `tests/test_dashboard_server.py`)**:
  - 정적 SPA 파일 부재 시에만 사용되는 `_render_unified_html()`의 약 927줄 구형 복제 HTML/JS를 최소 경량 안내 페이지로 축소하고, 관련 단위 테스트를 실제 SPA 및 경량 폴백 계약에 맞게 정비했다.

## 2026-12-09 통합형 「외부 시장 환경 + 봇 대응 복기」 리포트 추가

- **통합형 시장 환경·봇 복기 리포터 (`src/market_context_reporter.py`, `scripts/generate_market_context_report.py`)**:
  - 읽기 전용 관찰자 모듈로서 BTC 24시간 변동, 해외 시세·원/달러 환율·김치 프리미엄, 거시경제 일정 캘린더, 공포·탐욕 지수, 글로벌 선물 펀딩비·미결제약정(OI)과 거래소별 격리된 `market_intelligence.json`, `strategy_decisions` 차단 사유, `trade_memory` 확정 체결을 결합해 `reports/market_context_report_{YYYYMMDD}.md`로 원자 저장한다.
  - Gemini Flash → Groq → 로컬 Ollama → 확정 수치 기반 템플릿 순의 안전 폴백을 적용하고, 기존 `daily_quant_report` 및 대시보드 응답 계약은 변경하지 않았다.
- **대시보드 연동 (`src/web_common.py`, `src/dashboard_server.py`, `src/web_server.py`, `dashboard/index.html`, `dashboard/src/app.js`, `dashboard/reports.html`)**:
  - `/api/market-context-reports` 및 `/api/market-context-report` 읽기 전용 엔드포인트를 추가하고, 대시보드 리포트 뷰 및 독립 리포트 페이지에 `일일 퀀트 매매` / `외부 시장 + 봇 복기` 유형 전환 버튼을 추가했다.
- **단위 테스트 (`tests/test_market_context_reporter.py`)**:
  - 차단 사유 정규화, `strategy_decisions` 기간 집계, 거래소 격리 및 템플릿 폴백 저장을 검증하는 단위 테스트를 추가했다.

## 2026-12-07 대시보드 안전 상태와 전략 진단 표시 개선

- 안전 패널을 상단에 배치하고 손절 검사 관측의 한계 및 통합 자산의 이전 값·누락 가능성을 표시한다.
- 전략 진단에 실제 대상 거래소·기간·생성 시각과 근사 집계 안내를 추가하고, 승인·제출과 체결을 구분한다. 조회 오류나 응답 거래소 불일치 시 결과를 숨긴다. API 계약과 거래 정책은 변경하지 않는다.
- 주문 목록에 조회 범위와 통합 거래소 출처를 표시하고 보고 수량과 확정 체결 확인을 구분한다. 누락 수량과 주문 방향은 확인 불가로 표시한다.
- 전략 진단의 퍼널과 KPI 조회 실패를 별도로 표시해 한쪽이 실패해도 정상 응답을 확인할 수 있도록 했다. 기존 분석 API는 DB 오류와 정상 빈 결과가 같으므로 빈 결과의 원천 확인 안내를 유지한다.
- 원격 제어 대상과 거래소별 응답을 표시하고, 응답·전송 오류만으로 체결이나 실행 실패를 단정하지 않도록 했다. 금일 자산 변동과 성과 집계의 원천을 설명한다.

## 2026-12-07 업비트 운영 로그 결함 3건 수정 (WebSocket 백오프 초기화·Gemini `macro_regime` 폴백·24h 보고서 거래소 격리)

- **Public WebSocket 재연결 백오프 초기화 (`src/base_websocket.py`)**:
  - `BasePublicWebSocketClient`의 `retry_delay`를 인스턴스 상태(`self._retry_delay = 2`)로 승격하고, 연결 수립(`_on_open`) 시 `2초`로 리셋하도록 수정해 장시간 정상 스트리밍 후 단절 시 `60초` 대기에 영구 고착되던 버그를 제거했다. 연결 직후 연속 실패 시에는 기존 지수 백오프(`2s -> 4s -> ... -> 60s`)를 유지한다.
- **Gemini `macro_regime` 폴백 시간 예산 및 모델 우선순위 조정 (`src/gemini_analyzer.py`, `src/ai_provider.py`)**:
  - `_sync_diagnose_macro_regime()`의 단일 모델 호출 `timeout`을 `15.0`초에서 `8.0`초로 단축하고, `BaseGeminiProvider.complete_json()`의 `macro_regime` 전체 폴백 예산을 `max(timeout * 3.5, 28.0)`(=28초)으로 조정해 상위 2개 모델이 연속 타임아웃·503에 걸려도 3~4순위 정상 모델까지 폴백 도달하도록 개선했다.
  - `BaseGeminiProvider.MACRO_FALLBACK_MODELS`와 `GeminiAnalyzer.MACRO_FALLBACK_MODELS`에서 503·타임아웃이 빈발하는 `gemini-4-hydrogen`을 후순위로 배치하고 `gemini-3.8-flash` 및 Flash-Lite 계열이 먼저 시도되도록 조정했다(`TRADING_MODELS`의 신규 BUY fail-closed 정책 및 거래소 격리 쿨다운은 유지).
- **업비트 `Analysis24hGenerator` 거래소 격리 (`src/sheets/manual_position_collector.py`, `src/analysis_24h_generator.py`)**:
  - `ManualPositionCollector.__init__`에 `exchange_scope: str = "all"` 인자를 추가(기본 `"all"` 하위 호환)해 지정된 거래소의 API 클라이언트와 `OrderJournal`만 초기화하도록 분리했다.
  - `Analysis24hGenerator.__init__`에서 `ManualPositionCollector(..., exchange_scope=self.exchange_scope)`를 전달하고, `GroqProvider`도 `self.exchange_scope`에 해당하는 거래소만 초기화해 업비트 봇 실행 시 빗썸 저널(`PENDING` 경고)·키가 혼합 초기화되던 문제를 제거했다.
- **단위 테스트 (`tests/test_base_websocket_backoff.py`, `tests/test_macro_regime_timeout_safety.py`, `tests/test_analysis_24h_generator.py`, `tests/test_bithumb_gemini_provider.py`)**:
  - Public WebSocket 연결 성공 후 백오프 2초 초기화 및 연속 실패 시 60초 상한 지수 증가, `macro_regime` 2회 연속 장애 후 3순위 모델 도달, `exchange_scope`별 API·저널·GroqProvider 격리 초기화 검증 테스트를 추가·갱신했다.

## 2026-12-07 전 영역 안전성·AI 텔레메트리·웹 보안·DB 최적화·위생 개선

- **트레이딩 코어·주문 안전성 (`src/trading_runtime.py`, `src/realtime_engine.py`, `src/risk_manager.py`, `src/order_safety/`, `src/runtime/`)**:
  - `TradingCycleEngine`에 `exchange_scope`를 명시 바인딩하고 1차 진입 게이팅의 5분봉 최신봉(`candles_5m[0]`, `candles_5m[:20]`) 정렬 기준과 `warmup_macro_regime()`의 `self.analyzer` 참조를 교정했으며 프로덕션 내 `unittest.mock.Mock` 분기를 제거하고 동일 사이클 스윙 판별 캐시(`runtime/swing_cache.py`)를 적용했다.
  - `RealtimeRiskEngine`이 공용 `fill_processor`를 주입받도록 개선하고, 주문 취소 직후 즉시 `CANCELED`로 단정하지 않고 `RECONCILIATION_PENDING` 전이 후 단건 REST 대사로 확정하도록 변경했다.
  - `TrailingStopTracker.reconcile_markets()`가 청산 종목의 `strategy_modes`·`auto_breakeven_active`를 함께 정리하도록 수정했다.
  - `OrderJournal.record_intent()`/`reconcile_client_order()`의 `_save()` 실패 시 fail-closed 차단, `reconcile_open_orders()` 유일 매칭 제한, `OrderFillProcessor` 저널 락 외부로 텔레그램 I/O 분리, `AckReconcileScheduler` 단일 워커 및 매도 ACK 대사 예약을 반영했다.
- **AI 파이프라인 (`src/ai_provider.py`, `src/gemini_analyzer.py`, `src/local_llm_provider.py`, `src/groq_provider.py`, `src/trading_bot_bootstrap.py`)**:
  - `AIProviderTelemetry.get_daily_quota_budget()`/`get_pacing_budget()`의 `api_calls` 키 불일치 버그, `get_entry_block_reason()` 만료 해제 미저장 버그, `.lock` 파일 무한 성장 버그를 수정했다.
  - Gemini REST 호출을 `?key=` 쿼리스트링에서 `x-goog-api-key` 헤더와 `Session` 커넥션 풀링으로 전환하고 `GeminiAnalyzer` 캐시 키에 `exchange_scope` 격리 및 상한을 적용했다.
- **대시보드·보안 (`src/web_common.py`, `src/dashboard_server.py`, `src/web_server.py`, `dashboard/`)**:
  - `COMMON_CONFIG_SCHEMA` 누락 `NameError`와 중복 `cfg_MAX_ORDER_KRW` ID를 수정하고, `os.path.commonpath` 기반 경로 검증, `Content-Length` 1MB 상한, 화이트리스트 CORS, `DASHBOARD_HOST` 기본값 `127.0.0.1`화, `/api/analysis-24h` 60초 TTL 캐시, DOMPurify + `escapeHtml` XSS 방어를 적용했다.
- **DB·거래소 격리·운영·위생 (`src/db_manager.py`, `src/exchange_runtime_factory.py`, `src/main.py`, `src/main_upbit.py`, `scripts/`, `.github/workflows/test.yml`, `.gitignore`)**:
  - `DatabaseManager` 인스턴스별 쓰기 락(`_write_lock`) 분리로 WAL 동시 읽기를 복원하고 `trade_id` 유니크 인덱스·`idx_orders_uuid`·차등 `save_position_state()` UPSERT·`reclaim_space()`를 추가했다.
  - `main_upbit.py`·유틸리티 스크립트의 공용 키/포트 폴백을 차단하고, 공통 안전 컴포넌트 조립을 `exchange_runtime_factory.py`로 통합했다.
  - `data_backup/`·레거시 임시 파일 Git 추적 해제, 민감 파일 `chmod 600`, CI Ruff 전체 검사 확대 및 58개 잔여 린트 경고를 해소했다.

## 2026-12-05 거래소별 상태 신선도와 실시간 손절 검사 관측 추가

- 상태 API에 게이트웨이의 거래소별 조회 결과·캐시 출처·최근 성공 시각, 응답 시각과 봇 스냅샷 생성 시각을 추가했다. 조회 실패, 봇 내부 갱신 정체, 통합 집계 정체를 구분하며 오래된 데이터의 안전 상태는 확인 불가로 표시한다.
- 실시간 리스크 엔진의 손절 검사 관측을 거래소별 집계로 표시한다. 관측은 화면 표시를 위한 읽기 전용 정보이며 주문 제출과 체결 확정 경로의 기존 조건을 유지한다.

## 2026-12-05 대시보드 조회 상태와 안전 상태 표시 개선

- 거래소별 화면과 검색은 지정된 거래소 응답을 사용한다. 조회 불가 시 대체 숫자를 숨기며, 브라우저 조회 실패 후에는 수신 시각과 이전 화면 정보 안내를 표시한다.
- 통합 화면은 활성 거래소만 상태 요약에 사용한다. 매수 허용·차단·확인 불가를 구분하고, 포지션 보호와 REST 대사 상태는 독립적으로 표시한다.
- 주문 저널에서 접수와 부분 체결 관측을 확정 체결과 구분한다. 상태 API와 실제 주문·리스크 경로는 기존 동작을 유지한다.

## 2026-12-05 대시보드 실거래 안전 카드 컴팩트화 및 로컬 LLM 일일 사용량·모니터링 섹션 추가

- `src/local_llm_telemetry.py`: KST 일자 기준 로컬 Ollama 호출 수, 성공/실패율, 평균/최근/최대 지연시간, 입출력 문자 수, 용도별(`external_briefing`, `daily_report`, `analysis_24h`, `general`)·오류별 집계를 `data/local_llm_usage_daily.json`에 원자적으로 기록·복원하는 `LocalLLMTelemetry` 구현.
- `src/local_llm_provider.py`, `src/external_macro_briefing.py`, `src/daily_quant_reporter.py`, `src/analysis_24h_generator.py`: `complete_json()`/`complete_text()`에 `task` 인자 및 자동 텔레메트리 기록 연동, `get_monitoring_status()` 스냅샷 메서드 추가.
- `src/dashboard_server.py`: `UnifiedDashboardServer.get_local_llm_status()` 및 `/api/status`의 `local_llm`·`combined.api_usage.local_llm` 필드 노출(60초 TTL 헬스체크 캐시 사용).
- `dashboard/index.html`, `dashboard/src/styles.css`, `dashboard/src/app.js`:
  - `#safety_api_layout`을 단일 모드 50:50(`minmax(0, 1fr) minmax(0, 1fr)`, `align-items: start`)으로 구성해 왼쪽에 `#api_usage_panel`, 오른쪽 `#right_llm_safety_col`에 `#local_llm_panel`(2카드 대칭 구조)과 컴팩트 `#safety_panel`(`sm:grid-cols-3`, 2x2 관제 지표)을 상하로 배치해 빈 공간과 전체 세로 높이를 최소화. `renderLocalLlmPanel()` 구현(Ollama 온라인/오프라인/비활성 상태, 모델/컨텍스트 정보, 일일 호출/성공률, 응답 지연시간, 용도별 분포·최근 이벤트 안전 렌더링).
- `tests/test_local_llm_telemetry.py`, `tests/test_dashboard_frontend_korean.py`: 로컬 LLM 텔레메트리 영속화·Provider 연동·대시보드 API 노출 및 프론트엔드 안전 상태 3열 배치·로컬 LLM 패널 렌더링 단위 테스트 추가.

## 2026-12-05 읽기 전용 로컬 LLM(`qwen3.5:9b`) 외부 거시·김치 프리미엄 브리핑 및 리포팅 폴백 추가

- `src/local_llm_provider.py`: 외부 SDK 없이 Ollama `/api/chat`을 호출하는 읽기 전용 `LocalLLMProvider` 구현(`think: false`, JSON Schema 강제, `<think>`·코드블록 정제, `num_ctx=8192`·`keep_alive=5m` 메모리 보호, 동시 추론 직렬화 락, 헬스체크 캐시).
- `config/macro_events.json`, `src/external_macro_briefing.py`: Python이 거래소별 김치 프리미엄(%), 원/달러 환율, 거시 일정 주의 구간(`-30분 ~ +15분`)을 직접 산출하고 로컬 Ollama는 한국어 요약 JSON만 생성하는 `ExternalMacroBriefingService` 구현(무료 주간 경제 캘린더 JSON 피드 6시간 메모리·디스크 캐시 `data/shared/macro_calendar_cache.json` 자동 동기화 및 `USD` High-Impact 필터링·중복 제거·로컬 JSON 폴백 포함, 장애 시 수치 기반 요약 Fail-Open, `data/{exchange}/external_macro_briefing.json` 거래소별 격리 저장).
- `src/dashboard_server.py`: `/api/status`에 거래소별 격리된 `external_macro_briefing` 필드 추가, 15분 백그라운드 업데이터 연동 및 UI에 `매매 미반영 참고용` 카드(`#external_macro_briefing_card`, `textContent` 안전 렌더링) 추가.
- `src/daily_quant_reporter.py`, `src/analysis_24h_generator.py`: 일일 퀀트 리포트 3차 폴백(템플릿 직전) 및 수동 종목 24시간 분석 보고서 로컬 LLM 폴백/우선 옵션(`ANALYSIS_24H_PREFER_LOCAL_LLM`) 연동.
- **안전 영향:** 실매매 실행 경로(`trading_runtime.py`, `trading_orchestrator.py`, `strategy_engine.py`, `order_safety/`)는 일체 수정하지 않았으며, AST 정적 테스트로 참조 차단을 검증.
- `tests/test_external_macro_briefing.py`, `tests/test_daily_quant_reporter.py`: 로컬 LLM JSON 파싱·폴백, 김프/거시 캘린더, 거래소 격리, 트레이딩 코어 AST 격리, 대시보드·리포터 연동 단위 테스트 추가 및 Mac mini Ollama(`qwen3.5:9b`) 실동작 스모크 테스트 검증.

## 2026-12-04 전략 프리셋 원클릭 전환 & 설정 변경 이력·차트 마커 추가 (Phase 2-B)

- `src/runtime_config.py`: `ConfigPresetStore` 및 내장 프리셋 3종(`defensive`, `balanced`, `trend`) 추가. `COMMON_CONFIG_SCHEMA` 키만 허용해 민감정보 저장을 차단하고, 변경된 키의 `before → after` diff를 거래소별 `config_history.jsonl`에 기록.
- `src/dashboard_server.py`: `GET/POST /api/config/presets`(`is_action_authorized` 검증), `GET /api/config/history` 추가 및 `update_common_config()` 저장 시 자동 변경 이력 기록 연결.
- `dashboard/index.html`, `dashboard/src/app.js`: 설정 모달 상단에 프리셋 선택·폼 적용·현재값 저장 바 추가 및 14일 일일 성과 차트(`renderDailyPerformanceChart`)에 설정 변경일 세로 점선 마커(`⚙️`) 표시.
- `tests/test_config_presets.py`: 프리셋 민감정보 필터링·diff 변경 이력 기록 단위 테스트 추가.

## 2026-12-04 설정 모달 백테스트 비교 시뮬레이터 추가 (Phase 2-A)

- `src/backtest_runner.py`: `QuantBacktester` 기반 비동기 설정 비교 실행기 `BacktestRunner` 구현(동시 실행 1건 뮤텍스 제한, 동일 캔들 데이터 공유 A/B 비교, `StrategyPolicy` 임시 오버라이드 후 `finally` 원복, 실거래 주문 경로 완전 분리).
- `src/dashboard_server.py`: `POST /api/backtest/run`(`is_action_authorized` 토큰 인증, 동시 실행 시 409 반환) 및 `GET /api/backtest/status` 엔드포인트 연결.
- `dashboard/index.html`, `dashboard/src/app.js`: `⚙️ 공통 설정` 모달에 `🧪 7일 백테스트 비교` 버튼 및 `#cfg_backtest_result` 비교 카드 추가(`collectConfigFormPayload()` 공통 헬퍼 추출).
- `tests/test_backtest_runner.py`: 비교 잡 완료·`StrategyPolicy` 원복·동시 실행 차단 단위 테스트 추가.

## 2026-12-04 대시보드 전략 진단 분석 뷰 추가 (Phase 1: 진입 필터 병목 퍼널 & 장기 KPI)

- `src/analytics_service.py`: 거래소별 SQLite(`strategy_decisions`, `trade_memory`)를 읽기 전용(`mode=ro`)으로 집계하는 `AnalyticsService` 구현(30초 TTL 캐시, 진입 필터 단계별 통과 퍼널, 세부 차단 사유 TOP 10, 알파 스코어 히스토그램, 청산 사유·레짐·보유시간·KST 시간대별 장기 KPI).
- `src/dashboard_server.py`: `/api/analytics/funnel`, `/api/analytics/kpi` GET 엔드포인트 연결(거래소 격리 및 활성 거래소 스코프 보정).
- `dashboard/index.html`, `dashboard/src/app.js`: 상단 `[📈 전략 분석]` 탭 및 `#view-analytics` 화면 구현(`#analytics` 해시 라우팅 지원, XSS 방지 `textContent` 렌더링).
- `tests/test_analytics_service.py`: 퍼널·알파 분포·청산 사유별 KPI 집계 및 미존재 DB 방어 단위 테스트 추가.

## 2026-12-03 코드 삭제 없는 단일 거래소 전환(`ENABLED_EXCHANGES`) 및 대시보드 전용 표시 지원

- `src/process_manager.py`: `ENABLED_EXCHANGES` 환경변수 파싱(`get_enabled_exchanges()`)을 추가하고 `all start`/`all status`가 활성화된 거래소와 대시보드만 대상으로 실행되도록 개선(`all stop`은 잔여 프로세스 정리를 위해 전체 종료 유지).
- `src/dashboard_server.py`: `/api/status`에 `enabled_exchanges`·`default_exchange` 메타데이터를 추가하고, 비활성 거래소에 대한 내부 HTTP 호출, 원격 제어(`forward_action`), 공통 설정 전파(`get_common_config`/`update_common_config`), 이상 로그(`get_alert_logs`) 수집을 생략하도록 개선.
- `dashboard/index.html`, `dashboard/src/app.js`, `dashboard/src/styles.css`: `syncExchangeVisibility()`를 통해 단일 거래소 모드 감지 시 비활성 거래소·통합 탭, API 사용량 카드, 긴급 제어 모달 대상 라디오를 숨기고 기본 거래소를 자동 고정. 또한 단일 모드에서 실거래 안전 상세 패널(`#safety_exchange_detail`) 1열 확장 및 세부 관제 지표(시세 구독/지연, 재연결/큐, 체결 WS, REST 미해결/미확인) 표시, API 카드 2열 균등 배치(`.api-cards-grid-single`), 데스크톱(`xl+`) 실거래 안전 상태(좌 5)와 API 사용량 패널(우 7) 2단 나란히 배치(`.safety-api-layout-single`)로 세로 길이와 우측/하단 공백을 제거하고, 일일 성과 이력·확정 체결 성과 테이블에 최대 10건 높이 스크롤(`.table-scroll-daily-history`, `.table-scroll-confirmed-fills`) 및 고정 헤더(`sticky`) 적용.
- `.env.sample`, `docs/project-design/architecture.md`, `docs/project-design/operations-and-observability.md`: `ENABLED_EXCHANGES` 설정 및 단일 거래소 운영 동작 반영.
- `tests/test_process_manager_status.py`, `tests/test_dashboard_server.py`: 단일 거래소 모드(`ENABLED_EXCHANGES=upbit`) 프로세스 디스패치 및 대시보드 비활성 거래소 스킵 회귀 테스트 추가.

## 2026-11-25 DB KPI 기반 전략 개선 (전 레짐 호가 잔량비·저탄력 필터 및 타임스탑 정교화)

- `src/strategy_engine.py`: `StrategyPolicy`에 `NORMAL_MIN_ORDERBOOK_RATIO = 0.95`, `BULL_MIN_ORDERBOOK_RATIO = 0.95`, `MIN_ENTRY_ATR_PCT = 0.25`, `get_min_orderbook_ratio()`를 추가하고, `entry_signal()`의 `hard_gate_orderbook`과 `hard_gate_atr`에 반영.
- `src/trading_runtime.py`: `process_entry_gating`의 호가 잔량비 가드를 전 레짐으로 확장하고, `process_priority_exits` 타임스탑 로직에서 `BULL_TREND` 1H 추세 생존 시 정상 눌림목(`-1.5%` 초과) 조기 손절 보호 및 `NORMAL`/`RISK_OFF` 5m+1H 동시 추세 훼손 시 절반 시간 경과 후 조기 탈출을 추가.
- `src/gemini_analyzer.py`, `src/ai_provider.py`: 매수 분석 프롬프트 및 `GeminiProvider`/`BithumbGeminiProvider` `SYSTEM_INSTRUCTION`에 전 레짐 호가 잔량비(`>= 0.95`, `RISK_OFF >= 1.00`)와 비메이저 `ATR% >= 0.25%` 기준 동기화.
- `tests/test_strategy_kpi_improvements.py`: 전 레짐 호가 게이트, 비메이저 극저변동성 차단, 타임스탑 추세 보호/조기 탈출, AI 지침 동기화 회귀 테스트 6건 추가(전체 통과) 및 DB 과거 거래 필터 시뮬레이션 검증(`손절 방어 + 타임스탑 추세이탈청산` 손실 빗썸 `-40.6%`, 업비트 `-41.3%` 축소).

## 2026-11-24 대시보드 Soft Kill-Switch 명확화 및 이상 로그 탐색기 추가 (4단계)

- `src/bot_controller.py`: `handle_web_action()`에 `pause_buy` / `resume_buy` 액션 경로 추가(기존 보유 포지션 보호는 유지하고 신규 매수만 중지/재개).
- `src/dashboard_server.py`: `get_alert_logs()` 및 `/api/alerts`에 `level`(ALL/ERROR/WARNING)과 `keyword` 필터 지원 추가(`WARNING` 이상 경계 및 시크릿 마스킹 유지).
- `dashboard/index.html`, `dashboard/src/app.js`: 상단 제어 버튼 라벨을 `신규매수 중지`로 명확화하고, `#section_alerts`에 수준 필터 버튼(`전체(WARNING+)` / `ERROR+` / `WARNING`)과 키워드 검색 입력(`#alerts_keyword_input`, `filterAlertItems`) 추가.
- `tests/test_dashboard_server.py`, `tests/test_dashboard_frontend_korean.py`: 이상 로그 수준·키워드 필터링, `pause_buy`/`resume_buy` 액션, 클라이언트 필터 헬퍼 회귀 테스트 추가.

## 2026-11-24 대시보드 체결 품질(슬리피지·수수료) 및 시간대·레짐별 성과 분석 추가 (3단계)

- `src/confirmed_fill_performance.py`: `summarize_trade_legs()`에 `avg_entry_slippage_bps`, `avg_exit_slippage_bps`, `max_slippage_bps` 추가, `aggregate_by_hour_kst()` 및 `aggregate_by_regime()` 구현, `merge_exchange_reports()`에 통합 슬리피지 가중 평균 및 시간대·레짐 브레이크다운 병합 추가.
- `dashboard/index.html`, `dashboard/src/app.js`: 확정 체결 성과 카드에 누적 수수료·진입/청산/최대 슬리피지 요약 표시 및 `#confirmed_fill_breakdown` 패널(시장 레짐별·KST 시간대별 승률 및 순손익) 구현.
- `tests/test_confirmed_fill_performance.py`: 슬리피지 요약·KST 시간대별·레짐별 집계 및 통합 병합 회귀 테스트 추가.

## 2026-11-24 대시보드 AI·필터 의사결정 피드("왜 안 샀지?") 추가 (2단계)

- `src/db_manager.py`: `DatabaseManager`에 거래소별 `get_recent_strategy_decisions()` 및 최근 1시간 `get_strategy_decision_summary()`(TOP 3 탈락 사유 집계) 추가.
- `src/bot_controller.py`: `/api/status`에 `recent_decisions`와 `decision_summary` 필드 노출(거래소별 격리 DB 조회).
- `src/dashboard_server.py`: 오프라인 폴백 및 통합 `combined` 응답에 양 거래소 의사결정 피드 최신순 병합 및 요약 합산 추가.
- `dashboard/index.html`, `dashboard/src/app.js`: `#decision_feed_panel` 섹션과 필터(`전체` / `진입` / `차단·보류`), TOP 3 탈락 사유 뱃지, UI 경계 한국어 라벨 변환(`formatDecisionActionBadge`, `formatPolicyModeLabel`) 구현.
- `tests/test_dashboard_server.py`, `tests/test_dashboard_frontend_korean.py`: 거래소별 DB 격리·통합 병합 및 한국어 라벨 변환 회귀 테스트 추가.

## 2026-11-24 대시보드 안전·대사·Private WS 상태 가시화 강화 (1단계)

- `src/base_websocket.py`: `BasePrivateWebSocketClient`에 연결/수신/재연결 상태 추적 및 `get_health_status()` 추가(자격 증명 미노출).
- `src/bot_controller.py`, `src/main.py`, `src/main_upbit.py`: `get_private_ws_health` 콜백을 연결해 `/api/status`의 `safety.private_ws` 필드로 노출.
- `src/dashboard_server.py`: 오프라인 폴백 및 통합 `combined.safety` 집계에 `private_ws` 상태와 거래소별 격리 보존 추가.
- `dashboard/index.html`, `dashboard/src/app.js`: 상단 안전 관제 경고 배너(`#safety_alert_banner`)와 거래소별 카드 내 4대 상태 칩(`신규 BUY`, `REST 대사`, `Private WS`, `Public WS`), 매수 잠금 종목(`entry_blocking_markets`) 표시 추가.
- `tests/test_dashboard_server.py`, `tests/test_dashboard_frontend_korean.py`: Private WS 상태 집계·자격 증명 마스킹 및 안전 상태 포맷터 회귀 테스트 추가.

## 2026-11-16 빗썸 수동 잔고 고정 제외 추가

- 사용자 요청에 따라 평균 매수가를 확인할 수 없는 ETHW와 DIS를 빗썸 수동 잔고 시세 평가 고정 제외 목록에 추가한다. 업비트 및 봇 관리 포지션은 제외하지 않는다.

## 2026-11-16 빗썸 소액 수동 잔고 고정 제외

- 빗썸에서 매수원금 5,000원 미만으로 확인된 ETH, BTG, ETZ, MED, PCI, HOLO를 포트폴리오·대시보드 수동 잔고 시세 평가에서 고정 제외한다. 업비트와 봇 관리 포지션에는 적용하지 않는다.

## 2026-11-16 소액 수동 잔고 시세 조회 제외

- 사용자 선택에 따라 매수원금이 5,000원 미만으로 확인된 수동 잔고를 포트폴리오·대시보드 보유 시세 조회에서 제외한다. 봇 관리 포지션과 평균 매수가 미확인 잔고는 계속 조회한다.

## 2026-11-16 주문 대사·포지션 추적·보고서 격리 보완

- Private 취소 이벤트를 REST 대사 대기로 유지하고 미확정 주문이 있으면 신규 BUY를 전역 차단한다. 기존 포지션 보호 경로는 유지한다.
- 봇 소유 포지션은 저널의 REST 확정 처리 수량으로 판정하며, 가격 누락이나 소액 평가만으로 잔고가 있는 포지션의 추적 상태를 삭제하지 않는다. 과거 저널이 불완전한 경우 운영상 별도 대사가 필요하다.
- 24시간 보고서 파일명에 거래소 접미사를 추가하고 기존 파일 열람을 유지한다.
- 보유 시세 평가 상태를 주문 대사와 독립적으로 검사하고 평가가 불완전하거나 오래되면 신규 BUY와 일일 위험 갱신을 보류한다.

## 2026-11-14 Gemini 4 Hydrogen (`gemini-4-hydrogen`) 모델 지원 추가

- **배경 및 문제**:
  - Google의 최신 Gemini 4 시리즈 모델 `gemini-4-hydrogen`이 출시되었으나, 기존 모델 라우터·필터(`flash-lite` / `flash` 문자열 기반 필터) 및 `thinkingConfig` 처리(`thinkingBudget` 전용)에서 지원되지 않았다.
- **구현 내용**:
  - `src/ai_provider.py`: `BaseGeminiProvider`의 `TRADING_MODELS` 폴백, `MACRO_FALLBACK_MODELS`·`BRIEFING_FALLBACK_MODELS` 최우선 목록 및 `_discover_models()` 필터에 `gemini-4-hydrogen`을 추가하고, `_apply_thinking_config()` 헬퍼로 Gemini 4 계열에 `thinkingLevel: "low"`를 적용(400 응답 시 자동 제거 재시도 유지).
  - `src/gemini_analyzer.py`: `FALLBACK_MODELS`, `BRIEFING_FALLBACK_MODELS`, `MACRO_FALLBACK_MODELS` 및 `ListModels` 필터/우선순위 정렬에 `gemini-4-hydrogen` 추가.
  - `src/gemini_telemetry.py`: `quota_bucket_for_model()`에 `gemini-4-hydrogen` 버킷 매핑 추가.
  - `src/daily_quant_reporter.py`: `GEMINI_FLASH_CANDIDATE_MODELS`에 `gemini-4-hydrogen` 추가.
  - `tests/test_bithumb_gemini_provider.py`, `tests/test_gemini_quota_guard.py`: `gemini-4-hydrogen` 탐색·정렬·`thinkingLevel`·텔레메트리 버킷 회귀 테스트 추가.

## 2026-11-14 PaperBroker 호가·슬리피지 현실화 및 포트폴리오 Walk-Forward 백테스트 도입

- **배경 및 문제**:
  - `PaperBroker`가 슬리피지와 호가 잔량을 반영하지 않고 지정가를 즉시 체결해 페이퍼 트레이딩 성과가 낙관적으로 왜곡됐다.
  - `QuantBacktester`가 단일 종목 독립 백테스트만 지원해 다중 마켓 자본 경합, 최대 동시 보유 슬롯 제한, OOS 워밍업 분리를 검증하기 어려웠다.
- **구현 내용**:
  - `src/paper_broker.py`: `PAPER_SLIPPAGE_RATE`(기본 `0.0005`) 및 `get_orderbook` 기반 VWAP 호가 소진 체결, 지정가 미체결(`wait`)·잠금(`locked`)·자동 체결·취소 상태 관리를 구현.
  - `src/backtest.py`: 다중 마켓 공유 자본·동시 포지션 한도·소액 분할익절 전량 청산 규칙을 반영한 `run_portfolio_backtest()` 및 워밍업 분리 `run_portfolio_walk_forward_backtest()` 추가.
  - `tests/test_paper_broker.py`, `tests/test_backtest_rigor_pro.py` 회귀 테스트 추가.

## 2026-11-14 trade_memory 오염 데이터 아카이빙 및 strategy_decisions 보존 기간 단축

- **배경 및 문제**:
  - `trade_memory`에 `exit_reason` 누락 또는 `UNKNOWN` 레짐의 과거 이상치 레코드가 혼입되어 있었고, `strategy_decisions`의 30일 보관 정책으로 양 거래소 DB가 각각 약 300MB까지 비대화됐다.
- **구현 내용**:
  - `src/db_manager.py`: 비정상 레거시 레코드를 `trade_memory_archive` 테이블로 무손실 분리 이관하는 `archive_anomalous_trade_memory()` 추가.
  - `src/trading_runtime.py`: `strategy_decisions` 기본 보존 기간을 30일에서 14일(`STRATEGY_DECISION_RETENTION_DAYS`)로 단축.
  - `tests/test_storage_and_fill_boundaries.py` 회귀 테스트 추가 및 양 거래소 DB 백업 후 정제 실행.

## 2026-11-14 Gemini/Groq 모델 체인 슬림화 및 타임아웃·컨텍스트 길이 보호

- **배경 및 문제**:
  - `BaseGeminiProvider`의 `MACRO_FALLBACK_MODELS`·`BRIEFING_FALLBACK_MODELS`에 상시 타임아웃이 발생하는 모델(`gemini-3.7-flash`, `gemini-3.6-flash`)이 포함되고 타임아웃 쿨다운이 120초에 불과해 매 사이클 40~50초 지연이 반복됐다.
  - `GroqProvider` 기본 목록에 404 종료 모델(`groq/compound`, `groq/compound-mini`)과 짧은 컨텍스트로 400 오류를 내는 `allam-2-7b`가 포함되어 있었다.
- **구현 내용**:
  - `src/ai_provider.py`: 기존 모델 목록 호환성을 유지하면서 타임아웃 쿨다운을 600초·404 쿨다운을 1800초로 상향하고, 폴백 루프 전체 시간 예산(`max(timeout*2, 22s)`) 상한을 추가해 연쇄 타임아웃 블로킹 차단.
  - `src/daily_quant_reporter.py`: 안정 응답이 확인된 `gemini-3.5-flash-lite`·`gemini-3.1-flash-lite`를 최우선 배치.
  - `src/groq_provider.py`: 404/400 유발 모델 제거, 18,000자 초과 프롬프트 안전 축약(`_prepare_groq_prompt`) 및 시간 예산 상한 적용.
  - `tests/test_ai_provider_resilience.py` 신설.

## 2026-11-14 소액 계좌 분할익절 최소주문금액 보정 및 리스크 사이징 폴백 차단

- **배경 및 문제**:
  - 10만 원대 소액 포지션(1만~1.5만 원)에서 분할익절 시 매도 금액 또는 잔여 평가액이 `MIN_ORDER_KRW`(5,000원) 미만으로 떨어져 익절 주문이 거절되거나 Dust 잔고가 발생할 위험이 있었고, `trading_runtime.py`가 `risk_based_budget <= 0`일 때 `slot_budget`으로 폴백해 리스크 한도를 우회할 수 있었다.
- **구현 내용**:
  - `src/order_safety/position_sizing.py`: `calculate_partial_take_profit_volume()`에 `current_price`, `min_order_krw` 파라미터를 추가해 분할 매도액 또는 잔여액이 최소주문금액 미만이면 자동 전량 익절로 전환하고, 시드 증액 시 자동으로 분할익절을 유지하도록 구현 (`src/realtime_engine.py`, `src/trading_runtime.py` 호출부 연동).
  - `src/trading_runtime.py`: `risk_based_budget <= 0`일 때 `slot_budget` 폴백을 제거하고 `trade_budget <= 0`이면 신규 매수를 차단(`RISK_SIZING_ZERO`).
  - `tests/test_swing_partial_take_profit_sizing.py` 및 `docs/project-design/strategy-and-risk.md` 갱신.

## 2026-11-14 BTC 매크로 쇼크 필터 기간 정합성 수정 및 임계값 현실화

- **배경 및 문제**:
  - `classify_btc_regime()`가 1시간봉 3봉 전(`prices_1h[3]`, 즉 3시간 전) 가격과 비교해 `drop_1h`를 산출하고 있었고, `MACRO_SHOCK_RECENT_DROP_PCT = 0.004`(-0.4%)·`MACRO_SHOCK_1H_DROP_PCT = 0.004`(-0.4%) 임계값이 일상적 변동폭에서도 30분 전역 매수 차단을 반복 유발했다.
- **구현 내용**:
  - `src/strategy_engine.py`: `prices_1h[1]`(실제 직전 1시간봉) 대비 변동률로 수정하고, `MACRO_SHOCK_RECENT_DROP_PCT = 0.008`(-0.8%), `MACRO_SHOCK_1H_DROP_PCT = 0.012`(-1.2%)로 상향해 완만한 조정(`RISK_OFF`)과 급락 쇼크(`MACRO_SHOCK`)를 분리.
  - `tests/test_macro_shock_and_guards.py` 및 `docs/project-design/strategy-and-risk.md` 갱신.

## 2026-11-11 24시간 일일 퀀트 매매 성과 분석 보고서 Gemini Flash 연동 및 다단계 재시도 자동화 신설

- **배경 및 요구사항**:
  - 기존에 사용자가 Antigravity 대화창에 수동 요청하여 마크다운 보고서로 발행하던 24시간 매매 성과 분석 리포트를 Gemini Flash API와 연동하여 완전 자동화.
  - Gemini 모델 선택 시 Pro 모델은 완전 배제하고 Flash 계열(`gemini-3.5-flash`, `gemini-3.8-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite` 등)만 사용.
  - Gemini API의 일시적 장애(429, 503, 타임아웃)에 대비한 다단계 복원력 및 재시도 전략 구성:
    1. 1차: Gemini Flash 계열 순차 시도
    2. 2차: Groq LLM 즉시 폴백
    3. 3차: 모두 실패 시 정량 팩트 데이터 기반 템플릿 리포트 폴백 발행 + 30분 / 1시간 후 단계별 지연 재시도 스케줄 자동 등록
- **구현 내용**:
  1. `src/daily_quant_reporter.py` 신설:
     - 24시간 롤링 DB 거래, 체결, 수수료, 승률, PnL, MDD, BTC 시세 지표 집계.
     - Gemini Flash (Pro 완전 제외) ➜ Groq LLM ➜ 정량 템플릿 폴백 엔진 탑재.
     - 대시보드 뷰어 및 웹 서버 API 연동 규격(`reports/daily_quant_report_{YYYYMMDD}.md`) 준수.
  2. `scripts/generate_daily_quant_report.py` 신설: 수동 실행 및 테스트 CLI 도구.
  3. `src/trading_bot_bootstrap.py` 및 `src/main_upbit.py` 스케줄러 연동:
     - 매일 09:00:30 KST 자동 실행 등록 및 실패 시 30분(1차), 60분(2차) 지연 재시도 잡 연계.
     - 텔레그램 발행 완료 및 재시도 알림 지원.
  4. 단위 테스트 `tests/test_daily_quant_reporter.py` 작성 및 전체 검증 통과 (Pro 모델 배제 검증, Gemini Flash 성공, Groq 폴백 성공, 템플릿 폴백 및 30분 재시도 플래그 검증).

 
## 2026-11-08 업비트 Gemini 진입 안전 상태 표시 수정

- 매매 엔진과 대시보드가 같은 업비트 Gemini 진입 안전 상태를 읽도록 모듈 경로를 일치시켰다. 실제 신규 BUY 안전 정책은 변경하지 않았다.
- 차단 및 복구 상태가 대시보드 계측에 반영되는 회귀 테스트를 추가했다.

## 2026-10-29 수동 매수 종목 Groq API 기반 24시간 시세 분석 보고서 스케줄러 자동화 구현

- **배경 및 요구사항**:
  - 기존에 구글 드라이브 동기화로 수동 업로드되던 24시간 종목 시세 흐름 분석 보고서를, Groq API를 연동하여 완전 자동화하도록 요청.
  - 조건 1: 매일 오전 09:00 정각에 해당 작업 시작.
  - 조건 2: 봇 자동 매매 포지션을 엄격히 제외하고 사용자가 수동으로 매수한 종목에 대해서만 작업 진행.
  - 조건 3: 작업이 완료된 마크다운 파일은 `24h/{SYMBOL}_24h_{YYYYMMDD}.md` 디렉터리에 저장하여 대시보드와 즉시 연동.
  - 실행 방식: 봇 스케줄러(`APScheduler`) 태스크로 상시 구동되도록 구현.
- **설계 및 구현 내용**:
  1. **Groq Provider 마크다운 텍스트 생성 메서드 추가 (`src/groq_provider.py`)**:
     - 기존 JSON 모드 외에 마크다운 및 분석 텍스트를 고속 생성할 수 있는 `complete_text` 메서드 구현.
     - 지원 모델(`openai/gpt-oss-120b` -> `qwen/qwen3.8-27b` -> `openai/gpt-oss-20b`) 자동 순차 폴백 및 Rate Limit(429) 복원력 보장.
  2. **수동 종목 24h 분석 보고서 생성기 신설 (`src/analysis_24h_generator.py`)**:
     - `ManualPositionCollector`와 연동하여 봇 관리 포지션을 제외한 순수 수동 매수 포지션(보유수량, 평단가, 평가액, 손익률, 계좌 내 비중) 자동 수집.
     - 업비트/빗썸 실시간 시세 및 최근 일봉 캔들(`v1/candles/days`) 데이터를 주입하여 정합성 보장(Hallucination 원천 방지).
     - 5개 핵심 섹션(최근 24시간 흐름, 24시간 단기 예측, 중장기 예측, 평단가 기반 맞춤 대응 전략, 핵심 요약) 및 포지션 요약 표 서식 엄격 적용.
     - 원자적 파일 쓰기(`save_report`)를 통해 `24h/{SYMBOL}_24h_{YYYYMMDD}.md`로 안전하게 저장.
  3. **봇 스케줄러(APScheduler) 연동 및 거래소 격리 (`src/trading_bot_bootstrap.py`, `src/main_upbit.py`, `src/main.py`)**:
     - `TradingBotBootstrap`: 매일 09:00 정각에 실행되는 `scheduler_24h_report_job_id` 크론 잡 등록.
     - 거래소 격리 원칙 엄격 준수: `main_upbit.py`는 업비트 수동 종목(예: HOLO, RSR)만, `main.py`는 빗썸 수동 종목(예: US)만 처리하도록 스코프 분리.
     - 생성 완료 시 텔레그램 발행 요약 알림 전송.
  4. **수동 실행 CLI 도구 신설 (`scripts/generate_24h_reports.py`)**:
     - 즉시 테스트 및 특정 종목 개별 생성을 위한 CLI 도구 제공 (`--exchange`, `--symbol`, `--min-eval` 지원).
  5. **단위 테스트 작성 (`tests/test_analysis_24h_generator.py`)**:
     - 파일 저장, 프롬프트 구조, Groq 응답 정제, 복수 종목 순회 및 저장 로직 단위 테스트 4종 작성 및 통과 (4/4 OK).

- **배경 및 요구사항**:
  - 사용자가 거래소(빗썸, 업비트)에서 직접 수동 매수한 종목(예: `KRW-US`, `KRW-CAP`, `KRW-RSR` 등)이 대시보드의 총 평가 자산, 금일 자산 변동(평가손익), 금일 확정 실현 손익 및 보유 포지션 목록에 포함되어 봇 자체의 알고리즘 운용 성과가 심각하게 왜곡되는 문제 해결 요청.
- **수정 및 개선 내용**:
  1. **총 평가 자산 및 금일 자산 변동 기준 정렬 (`src/bot_controller.py`, `src/trading_bot_bootstrap.py`)**:
     - `get_dashboard_data`: 대시보드 메인 KPI `total_equity`를 봇 운용 평가 자산(`bot_equity` = 원화 잔고 + 봇 관리 포지션 평가액)으로 설정하고, 계좌 전체 총 자산은 `account_total_equity`로 분리 보존.
     - `adjust_for_current_equity`: 장중 기준자산 보정 시 기존 `total_equity` 전달 버그를 수정하여 `bot_equity`를 전달.
     - `daily_pnl_krw` 및 `daily_pnl_pct`: `bot_equity - daily_start_equity` 기준으로 재산출하여, 수동 보유 코인의 급등락이 당일 손익률을 왜곡하지 않도록 완전 분리.
     - `get_status_message` 및 `send_morning_report_shared`: 텔레그램 `/status` 및 09:00 모닝 리포트에서도 `bot_equity` 및 봇 기준 자산 변동을 단일 기준으로 통일.
  2. **수동 거래 실현 손익 누적 차단 (`src/order_safety/fill_processor.py`)**:
     - 매도 체결 시 `MANUAL` 청산, `order.is_manual`, 영구 보호 종목 등 수동 매수/수동 거래 건은 `risk_manager.add_realized_trade` 호출을 배제하여 봇의 `realized_pnl_krw` 및 당일 승률 통계에 일절 합산되지 않도록 원천 차단.
  3. **대시보드 통합 게이트웨이 및 프론트엔드 연동 (`src/dashboard_server.py`, `dashboard/`)**:
     - `dashboard_server.py`: `combined` 데이터의 `total_equity`를 `total_bot_equity`로 일치시키고, 내장 폴백 템플릿에서도 `bot_equity`를 단일 기준으로 렌더링.
     - `dashboard/src/app.js` & `index.html`: 카드 1(총 평가 자산)에 `displayEquity`(`bot_equity` 우선) 적용 및 수동 격리 자산 존재 시 `수동 격리: X원 (제외됨)` 안내 뱃지 추가.
  4. **보유 포지션 목록 수동 코인 배제 (`src/risk_manager.py`)**:
     - `build_positions_data` 및 `get_held_markets`: 주문 저널에 봇 매수 이력이 없는 수동 포지션(`is_bot_managed_position = False`)을 포지션 테이블 및 보유 목록에서 원천 배제.
- **검증**:
  - `tests/test_manual_assets_exclusion_from_metrics.py`: 대시보드 지표, 텔레그램 상태, 수동 매도 체결, 통합 게이트웨이, 포지션 목록 배제 전용 단위 테스트 5종 신규 작성 및 통과 (5/5 OK).
  - 리스크 관리, 체결 품질, 일일 통계 등 관련 테스트 스위트 51종 전체 통과 확인.

## 2026-10-25 구글 드라이브(24h_reports 폴더) 24h 종목 분석 보고서 자동 동기화 기능 구현

- **배경 및 요구사항**:
  - Gemini 웹 등에서 구글 스프레드시트(`현재가_확인`)를 분석하여 작성한 마크다운 분석 보고서를 구글 드라이브 `24h_reports` 폴더에 `.md` 또는 Google Docs로 저장 시, 로컬 `24h/{종목심볼}_24h_{YYYYMMDD}.md` 파일로 자동 다운로드·동기화하고 대시보드에 즉시 노출되도록 요청.
- **설계 및 구현 내용**:
  1. **구글 드라이브 24h 보고서 동기화 모듈 신설 (`src/drive_sync.py`)**:
     - `DriveAnalysis24hSyncer`: 서비스 계정 키(`config/service_account.json`)를 통해 구글 드라이브 API 연동.
     - `24h_reports` 폴더 자동 감지 및 `{종목심볼}_24h_{YYYYMMDD}.md` 명명 규칙 매칭 파일 탐색.
     - Google Docs 형식(`application/vnd.google-apps.document`)은 `mimeType=text/markdown`으로 안전하게 Export 추출하고 일반 텍스트/.md 파일은 직접 다운로드.
     - 원격 수정 일시(`modifiedTime`) 및 로컬 수정 일시(`mtime`) 비교를 통해 변경된 파일만 효율적으로 다운로드하고, 불필요한 API 호출 방지를 위해 60초 TTL 캐싱 적용.
  2. **대시보드 및 웹 서버 자동 동기화 트리거 연동 (`src/web_server.py`, `src/dashboard_server.py`)**:
     - `get_analysis_24h_reports()` API 호출 시 `_drive_syncer.sync()`를 자동 실행하여 대시보드 24h 분석 페이지 진입 또는 새로고침 시 최신 보고서가 로컬에 자동 반영되도록 구현.
     - 마크다운 헤더 파싱 로직을 개선하여 `# **제목**` 형태의 볼드 마크다운도 정갈하게 제목으로 추출하도록 처리.
     - 단위 테스트 등 독립 격리 디렉터리 사용 시에는 자동 동기화를 비활성화하여 테스트 안전성 보장.
  3. **단위 테스트 추가 (`tests/test_drive_sync.py`)**:
     - Google Docs/바이너리 파일 다운로드 및 로컬 저장 모킹 테스트, TTL 캐싱 검증 완료 (2/2 통과).
     - 기존 `tests/test_analysis_24h_dashboard.py` (6/6 통과) 확인.

 
## 2026-10-17 봇 전용 독립 시드 모드, 매크로 쇼크 V자 반등 조기 해제, 수동 포지션 관측 알림 구현

- **배경 및 요구사항**:
  1. **파라미터: 봇 전용 독립 시드 모드 (`ISOLATED_BOT_BUDGET_MODE`)**: 계좌에 대량의 수동 코인이 존재할 때 계좌 총 평가액이 비중 분모로 사용되어 총 익스포저(헤드룸) 계산 시 신규 매수가 0원으로 클램핑되거나 전면 차단되는 문제를 해결. 수동 자산을 비중 분모에서 완전 분리하고 봇 전용 할당 예산(예: 100,000 KRW) 기준으로만 종목당 비중(38%)을 산정하도록 개선.
  2. **필터: BTC 매크로 쇼크 V자 반등 조기 해제 (`MACRO_SHOCK_V_SHAPE_EARLY_RELEASE`)**: 급락 직후 저점 대비 +1.5% 이상 거래량(180%+)을 동반한 V자 반등 발생 시 30분 쿨다운을 조기 해제하여 주도 알트코인의 반등 모멘텀을 선별 포착할 수 있도록 필터 보완.
  3. **기능: 수동 포지션 스마트 모니터링 알림 (`MANUAL_POSITION_OBSERVER`)**: 봇의 매매 격리 원칙을 엄격히 준수하면서, 수동 보유 종목의 24시간 고점 대비 -8% 이상 급락 또는 주요 지지선(일봉 EMA20) 이탈 시 텔레그램으로 참고용 시황 알림을 전송하는 관측 모드 추가.

- **설계 및 구현 내용**:
  1. **봇 전용 독립 시드 모드 (`ISOLATED_BOT_BUDGET_MODE`, `BOT_ALLOCATED_BUDGET`)**:
     - `src/risk_controls.py`:
       - `get_dynamic_portfolio_tiers`: 소액 구간(30만 원 미만) 시드에서 최대 3종목 분할 시 종목당 비중 상한을 기존 35%에서 **38%**(`0.38`)로 현실화.
       - `RiskGuard`: `isolated_budget_mode`, `bot_allocated_budget` 속성 및 `update_limits` 지원 추가. `validate_buy`에서 `eval_equity`(봇 할당 예산)를 기준으로 종목당 비중 및 총 익스포저(`projected_exposure = 1.0 - max(0.0, min(available_krw, eval_equity) - order_krw) / eval_equity`)를 독립 검사.
     - `src/position_guard.py`:
       - `get_bot_held_markets()` 및 `get_manual_held_markets()` 신설: 봇 매수 포지션과 수동 자산을 명확히 분리하여 봇 보유 슬롯 수 카운트 시 수동 코인 배제.
     - `src/trading_runtime.py`:
       - `ISOLATED_BOT_BUDGET_MODE` 활성화 시 `current_total_equity` 대신 `eval_equity`(예: 100,000원)를 적용하여 사전 헤드룸 클램핑(가용 헤드룸 85,000원 유지) 및 알트코인 포지션 균등화가 정상 작동하도록 개선.
  2. **BTC 매크로 쇼크 V자 반등 조기 해제 (`MACRO_SHOCK_V_SHAPE_EARLY_RELEASE`)**:
     - `src/strategy_engine.py`:
       - `StrategyPolicy`: `ENABLE_V_SHAPE_SHOCK_RELEASE = True`, `V_SHAPE_REBOUND_THRESHOLD = 0.015`(+1.5%), `V_SHAPE_VOLUME_RATIO = 1.8`(180%) 선언.
       - `set_macro_shock` 시 저점 가격(`trough_price`) 영속 기록 지원.
       - `check_macro_shock_v_shape_release(candles_5m, scope)`: 최근 30분 내 최저점 대비 +1.5% 이상 반등 및 20이평 거래량 대비 1.8배 이상 거래량 급증 검증 후 `clear_macro_shock` 호출.
     - `src/trading_orchestrator.py`:
       - `classify_market_regime`: 쿨다운 유지 중 매 사이클마다 V자 반등을 감지하여 성립 시 30분 쿨다운 조기 해제 및 `NORMAL` 레짐 복원.
  3. **수동 포지션 스마트 모니터링 알림 (`MANUAL_POSITION_OBSERVER`)**:
     - `src/manual_position_observer.py`:
       - `ManualPositionObserver`: 수동 보유 종목에 대해 일봉 30일 캔들을 조회하여 24시간 고가 대비 -8% 이상 급락(`drop_from_high <= -0.08`) 또는 일봉 EMA20 하향 이탈(`cur_price < ema20_daily`) 감지.
       - 동일 종목당 최소 2시간(7200초) 쿨다운 디바운싱을 적용하여 텔레그램 중복 도배 방지.
       - 봇의 매매와 절대 간섭하지 않는 안전 관측 전용 설계 보장.
     - `src/trading_runtime.py`, `src/main.py`, `src/main_upbit.py`:
       - 매 5분 사이클마다 `ManualPositionObserver` 실행 연동 및 `TradingRuntimeContext.telegram` 주입 완료.
  4. **설정 스키마 및 공통 SSOT 동기화 (`src/runtime_config.py`)**:
     - `COMMON_CONFIG_SCHEMA`에 `ISOLATED_BOT_BUDGET_MODE`, `BOT_ALLOCATED_BUDGET`, `ISOLATE_MANUAL_ASSETS_FROM_HEADROOM`, `MACRO_SHOCK_V_SHAPE_EARLY_RELEASE`, `MANUAL_POSITION_OBSERVER` 등록.

- **테스트 및 검증**:
  - `tests/test_isolated_bot_budget.py`: 소액 38% 티어 산정, 수동 코인 1천만 원 상태에서 10만 원 봇 예산 기준 38,000원 주문 정상 승인, 45,000원 비중 초과 차단, 헤드룸 85,000원 정상 산정, 봇 보유 슬롯 격리 등 4개 테스트 완료 (4/4 OK).
  - `tests/test_macro_shock_v_shape.py`: +1.5% 반등 및 1.8배 거래량 동반 조기 해제, 반등 부족 시 유지, 거래량 부족 시 유지, 오케스트레이터 사이클 연동 등 4개 테스트 완료 (4/4 OK).
  - `tests/test_manual_position_observer.py`: 수동 코인 -10% 급락 알림, 봇 매수 코인 제외 격리, 2시간 쿨다운 중복 방지 등 3개 테스트 완료 (3/3 OK).
  - 기존 관련 테스트(`test_macro_shock_and_guards.py`, `test_position_guard.py`, `test_manual_position_kill_switch_isolation.py`, `test_runtime_config_manager.py` 등 총 42개) 100% 통과 (42/42 OK).

## 2026-10-17 24h 종목 분석 보고서 대시보드 전용 페이지 분리 열람 기능 구현

- **배경 및 요구사항**:
  - `24h/` 디렉터리에 생성되는 종목별 24시간 시세 흐름 및 전략 분석 보고서(`{종목명}_24h_YYYYMMDD.md`, 예: `HOLO_24h_20261017.md`, `RSR_24h_20261017.md`, `US_24h_20261017.md`)를 대시보드에서 열람할 수 있도록 지원.
  - 기존 실시간 대시보드, 일일 퀀트 리포트와 페이지를 완전히 분리하여 독립된 전용 뷰 및 페이지 제공 요청.
  - 종목별 여러 일자의 보고서가 누적되더라도 혼선을 방지하고 각 종목당 가장 최신의 보고서 1건만 열람할 수 있도록 필터링 지원.
- **설계 및 구현 내용**:
  - **백엔드 API 구현 (`src/dashboard_server.py`, `src/web_server.py`)**:
    - `GET /api/analysis-24h` (또는 `/api/reports-24h`): `24h/` 디렉터리 내 정규식(`^([A-Za-z0-9_]+)_24h_(\d{8})\.md$`) 매칭 파일 목록을 스캔하고, 종목별로 가장 최신 날짜의 보고서 1건만 남기도록 필터링(`only_latest=True`, 전체 조회는 `?all=true`). 최신 날짜 역순 및 종목 심볼 알파벳 오름차순으로 정렬. 파일 첫 줄 헤더(`# ...`)에서 한국어 타이틀 자동 추출.
    - `GET /api/analysis-24h?file=...` 및 `GET /api/analysis-24h/content`: 특정 파일명 또는 종목 심볼의 마크다운 원문 및 메타데이터 반환. 파라미터 미지정 시 가장 최신 보고서 자동 반환.
    - 보안: 파일명 정규식 검증, 상위 경로 탈출(`..`) 차단, `os.path.abspath` 경로 검증으로 디렉터리 트래버설 공격을 fail-closed로 방어.
  - **프론트엔드 전용 페이지 및 뷰 분리 (`dashboard/analysis_24h.html`, `dashboard/index.html`, `dashboard/reports.html`, `dashboard/src/app.js`)**:
    - **독립 전용 페이지 (`dashboard/analysis_24h.html`)**: URL 직접 접근(`/analysis_24h.html`) 또는 새 탭 열기로 접근 가능한 풀스크린 24h 종목 분석 뷰어. 종목 드롭다운(종목별 최신 기준 표시), 이전/다음 종목 탐색, 마크다운 파싱 렌더링, MD 복사, 다운로드 및 상단 네비게이션 탭([📊 실시간 대시보드], [📑 일일 퀀트 리포트], [⏱️ 24h 종목 분석]) 탑재.
    - **일일 퀀트 리포트 (`dashboard/reports.html`)**: 상단 및 하단 네비게이션에 [⏱️ 24h 종목 분석] 링크를 추가하여 3개 페이지 간 분리와 유기적 이동 연결.
    - **통합 메인 SPA (`dashboard/index.html`, `dashboard/src/app.js`)**: 상단 메인 메뉴에 3개 페이지 탭([📊 실시간 대시보드], [📑 일일 퀀트 리포트], [⏱️ 24h 종목 분석])을 배치하고, `#view-analysis-24h` 독립 컨테이너를 탑재하여 SPA 화면 전환 및 해시 라우팅(`#analysis-24h`)을 완벽 지원.
  - **테스트 및 검증**:
    - `tests/test_analysis_24h_dashboard.py`: 종목별 최신 1건 필터링, 전체 조회 옵션(`only_latest=False`), 최신 기본 선택, 파일명/심볼별 조회, 디렉터리 트래버설 공격 차단, 웹 서버 메서드 등 6개 단위 테스트 추가 및 전체 통과.
    - 대시보드 및 웹 서버 관련 58개 단위 테스트 100% 통과 (58/58 OK).

- **배경 및 요구사항**:
  - 매일 자동/수동 생성되는 24시간 롤링 성과 분석 보고서(`reports/daily_quant_report_YYYYMMDD.md`)를 대시보드 메인 모니터링 화면이 아닌 다른 페이지로 넘어가서 열람할 수 있도록 지원 요청.
- **설계 및 구현 내용**:
  - **백엔드 API 안전 구현 (`src/dashboard_server.py`, `src/web_server.py`)**:
    - `GET /api/reports`: `reports/` 디렉터리 내 일일 보고서 목록(`daily_quant_report_YYYYMMDD.md`)을 정규식 필터링하여 최신 날짜 역순으로 반환.
    - `GET /api/report?date=...`: 특정 날짜(또는 파일명)의 마크다운 원본을 반환하며, 파라미터 미지정 시 가장 최신 보고서 자동 반환.
    - 보안: 파일명 및 날짜 형식 정규식 매칭, 상위 경로 탈출(`..`) 차단, `os.path.abspath` 경로 검증으로 임의 파일 유출을 원천 방어.
  - **프론트엔드 네비게이션 및 전용 뷰어 (`dashboard/index.html`, `dashboard/src/app.js`, `dashboard/src/styles.css`)**:
    - 상단 헤더에 [📊 실시간 대시보드] 및 [📑 일일 퀀트 리포트] 페이지 전환 네비게이션 탭 추가.
    - 메인 모니터링 화면(`view-dashboard`)과 분리된 일일 리포트 전용 뷰(`view-report`) 탑재.
    - 상단 컨트롤 바: 날짜 선택 드롭다운, 이전/다음 날짜 탐색 버튼, 새로고침, 마크다운 원문 복사, 다운로드, 독립 새 창 열기 버튼 제공.
    - 메타데이터 카드(분석 기준일, 파일명, 용량, 갱신 시각) 및 다크 모드 최적화 마크다운 렌더러(표 반응형 스크롤 컨테이너 포함) 구축.
    - `marked.js` CDN 및 부재 시 동작하는 안전한 내장 마크다운 폴백 파서 구현.
    - URL 해시 라우팅(`#report`, `#report?date=YYYYMMDD`) 지원으로 새로고침 및 북마크 시에도 페이지/날짜 상태 유지.
  - **독립 전용 페이지 지원 (`dashboard/reports.html`)**:
    - URL 주소창 직접 입력 또는 새 창 열기로 바로 접근 가능한 독립형 풀스크린 리포트 전용 HTML 페이지 제공.
- **검증**:
  - `tests/test_dashboard_server.py`: 보고서 목록 정렬, 최신 기본 선택, 포맷별 조회, 디렉터리 트래버설 공격 방어, 404 처리 등 단위 테스트 5종 추가 및 통과 (23/23 OK).
  - `tests/test_web_server_static.py`: 웹 서버 API 및 `reports.html` 정적 서빙 통합 테스트 추가 및 통과 (5/5 OK).
  - 실제 `reports/` 내 20개 일일 보고서 정상 감지 및 최신 보고서 내용 렌더링 확인.
  - `tools/check_design_docs.py --base HEAD`: 설계 문서 동반 갱신 검사 통과.

## 2026-10-16 미사용 원격 서버 동기화 기능 및 관련 코드/설정 완전 삭제

- **배경 및 요구사항**:
  - 원격 서버(Linux SFTP/SSH) 동기화 기능은 사용하지 않으므로 관련된 코드, 스크립트, 환경 변수 설정을 일괄 삭제하여 코드베이스 경량화 및 불필요한 설정 관리 부담 제거.
- **삭제 및 정리 내용**:
  - 스크립트 및 모듈 삭제:
    - `src/sync_manager.py`: 원격 SFTP 양방향 동기화 매니저 삭제.
    - `sync_all_to_server.sh`, `sync_data_to_server.sh`, `sync_data_to_server.bat`: 로컬 ➡️ 서버 업로드 스크립트 삭제.
    - `sync_data_from_server.sh`, `sync_data_from_server.bat`: 서버 ➡️ 로컬 다운로드 스크립트 삭제.
  - 환경 변수 설정 정리:
    - `.env` 및 `.env.sample`: `REMOTE_SERVER_*` 설정 블록(호스트, 포트, 계정, 비밀번호, 배포경로) 완전 삭제 및 섹션 번호 재정렬.
- **검증**:
  - 코드베이스 전체에서 `REMOTE_SERVER`, `sync_manager`, `sync_all_to_server` 등 관련 참조 잔재가 남아있지 않음을 전수 검색으로 확인.

+## 2026-10-15 수동 매수 종목 구글 스프레드시트 5분 동기화 모듈 구현 (Gemini 웹 연동 지원)
+
+- **배경 및 요구사항**:
+  - 사용자가 업비트 및 빗썸에서 수동 매수한 종목들의 현재가와 손익 현황을 구글 스프레드시트에 5분 주기로 자동 업데이트.
+  - 단일 스프레드시트 내에서 전체 현황을 한눈에 볼 수 있는 `Summary` 종합 요약 탭과 종목마다 독립적인 개별 탭(`UPBIT_{종목}`, `BITHUMB_{종목}`)을 자동 생성/갱신.
+  - Gemini 웹(`gemini.google.com`)에서 Google Workspace(@Google Drive) 확장을 통해 스프레드시트를 참조하여 실시간 질의응답 및 포트폴리오 분석을 지원.
+- **설계 및 구현 내용**:
+  - `src/sheets/sheet_manager.py`:
+    - `gspread` + Google Cloud Service Account 기반 스프레드시트 통신 모듈 구현.
+    - `Summary` 종합 요약 탭(투자원금, 평가금, 평가손익, 총 수익률, 전 종목 테이블) 갱신.
+    - 종목별 탭(`UPBIT_HOLO`, `BITHUMB_US`, `UPBIT_RSR` 등) 동적 생성 및 상단 포지션 지표 카드 + 하단 5분 주기 시세/손익 히스토리 테이블 자동 누적 기록.
+    - API Quota(분당 쓰기 60회) 보호를 위해 셀 단위 쓰기 대신 배치 업데이트(`batch_update`) 및 주기 간 딜레이 적용.
+  - `src/sheets/manual_position_collector.py`:
+    - 빗썸과 업비트의 잔고 조회 API를 각각의 키/환경변수로 철저히 격리 호출.
+    - `OrderJournal.has_active_bot_position(market)`을 통해 봇이 진입한 포지션은 제외하고, 순수 **수동 매수 종목만 정확히 필터링**.
+  - `src/sheets/sync_worker.py`:
+    - 5분(300초) 주기 백그라운드 스케줄러 워커. `--once` 플래그로 1회 즉시 실행 및 테스트 지원.
+  - 운영 스크립트:
+    - `start_sheets_sync.sh`, `stop_sheets_sync.sh`, `status_sheets_sync.sh` 제공.
+- **검증**:
+  - `src/sheets/sync_worker.py --once` 테스트 실행 완료:
+    - 실제 계좌의 수동 매수 종목 3종목(`UPBIT_HOLO`, `BITHUMB_US`, `UPBIT_RSR`) 정확히 감지 및 추출.
+    - 구글 스프레드시트(`현재가_확인`)에 `Summary` 및 3개 개별 탭 자동 생성, 시세 및 손익 데이터 기록 성공.
+  - 백그라운드 데몬 구동(`start_sheets_sync.sh`) 및 프로세스 상태 정상 확인.
+

## 2026-10-12 가용 예수금 Standby Gate (P0), 2-트랙 자산 분리 표시 (P1), 주말 적응형 가드 (P2) 구현

- **배경 및 원인 분석**:
  - **P0 가용 예수금 부족 시 낭비**: 거래소 가용 원화가 최소 주문 금액(5,000원) 미만(예: 업비트 잔여 0.03원)임에도 불구하고, 매 사이클마다 AI 분석 큐(`should_call_ai`)에 후보 종목들을 등록하고 스크리닝을 수행하여 Gemini 일일 무료 쿼터(RPD) 및 시스템 자원을 낭비함.
  - **P1 수동 격리 자산의 대시보드 통계 왜곡**: 수동 매수 격리 종목(빗썸 `KRW-US` 100% 폭등, 업비트 `KRW-CAP`)이 계좌 총 평가액에 합산 표시되어 대시보드 및 일일 통계에서 봇 자체의 알고리즘 운용 자산(`bot_equity`)과 수동 격리 자산(`manual_isolated_equity`)의 성과 구분이 불가능함.
  - **P2 주말/저유동성 장세 휩소 취약**: 주말(금 23시 ~ 일 24시 KST) 세션은 기관 유동성이 급감하고 세력의 가짜 돌파(Fake Breakout) 및 호가 왜곡이 빈번하여 평시 모멘텀 돌파 기준(알파 75점, 거래량 1.2배)으로 진입 시 휩소 손절 위험이 높음.
- **수정 및 개선 내용**:
  - `src/trading_runtime.py` (P0):
    - `allocate_ai_budget`: 가용 원화가 `StrategyPolicy.MIN_ORDER_KRW`(5,000원) 미만인 경우 AI 예산 할당을 0으로 차단하고 신규 진입 분석 등록을 원천 스킵.
    - `process_entry_gating`: 가용 예수금 부족 시 즉시 `INSUFFICIENT_CASH` 사유로 신속 Fail-Closed 차단.
  - `src/risk_manager.py` (P1):
    - `DailyRiskManager`: `bot_equity`, `manual_isolated_equity` 필드 추가 및 상태 파일(`daily_risk_{exchange}.json`)에 2-트랙 자산과 `total_equity` 영속화 및 로드 복원 지원.
  - `src/bot_controller.py` & `src/dashboard_server.py` (P1):
    - `bot_controller`: `calculate_bot_equity`를 통해 `bot_equity` 및 `manual_isolated_equity`를 산출하여 대시보드 브로드캐스트 데이터에 주입.
    - `dashboard_server`: 거래소별 개요 및 통합(`combined`) 데이터에 `bot_equity`, `manual_isolated_equity`를 분리 노출.
  - `src/strategy_engine.py` (P2):
    - `is_weekend_session(dt)` 헬퍼 구현 (금요일 23:00 ~ 일요일 23:59:59 KST 판별).
    - `StrategyPolicy`에 `WEEKEND_MOMENTUM_ALPHA_THRESHOLD(78)`, `WEEKEND_VOLUME_RATIO_MIN(1.50)`, `WEEKEND_MAX_POS_PCT(0.10)` 신설.
    - `get_momentum_breakout_alpha_threshold`: 주말 세션 시 알파 허들을 78점으로 동적 상향.
    - `entry_signal`: 모멘텀 돌파 경로에서 주말 세션 거래량 1.5배 미달 시 `WEEKEND_VOLUME_INSUFFICIENT`로 진입 차단.
- **검증**:
  - `tests/test_trading_runtime.py`: 예수금 부족 시 AI 큐 스킵 및 신속 게이팅 차단 단위 테스트 통과 (42/42).
  - `tests/test_risk_manager.py`: `DailyRiskManagerDualTrackTests` 2-트랙 자산 영속화 및 로드 단위 테스트 통과 (5/5).
  - `tests/test_strategy_weekend_regime.py`: 주말 세션 판별, 알파 78점 상향, 거래량 1.5배 가드 단위 테스트 신규 작성 및 통과 (3/3).
  - 대시보드 및 리스크 관리 전체 회귀 테스트 통과.

## 2026-10-11 수동 격리 포지션의 미실현 손익 분리 및 봇 일일 킬 스위치 독립 산출 (P0)

- **배경 및 원인 분석**:
  - 사용자가 거래소에서 직접 수동 매수한 종목(예: `KRW-US` 탈루스, `KRW-CAP`)의 시세가 급락(-24.78%)할 때, 봇의 일일 손실률 산출 로직(`DailyRiskManager.update_daily_equity`)이 계좌 전체 총 평가액(Total Equity)을 기준으로 계산되는 구조적 맹점 확인.
  - 봇 자체 알고리즘 매매는 2전 2승으로 이익(+616.96원) 상태였음에도 불구하고, 수동 매수 종목의 미실현 평가손실이 봇의 일일 손실 한도(-5.0%)를 침범하여 `일일 킬 스위치 (Latch)`가 오발동되고 신규 매수가 전면 차단되는 부작용 발생.
- **수정 및 개선 내용**:
  - `src/position_guard.py`:
    - `calculate_bot_unrealized_pnl()` 함수 신설: 주문 저널에 유효한 봇 매수 이력이 뒷받침되는 봇 관리 포지션(`is_bot_managed_position = True`)의 미실현 평가손익만 집계하고, 수동 매수/고아 포지션은 0원으로 완전 격리.
    - `calculate_bot_equity()` 함수 신설: 수동 매수 종목의 평가금을 제외한 `가용/잠김 원화 + 봇 관리 포지션 평가액`만으로 봇 유효 자산을 산출.
  - `src/risk_manager.py`:
    - `DailyRiskManager.update_daily_equity()` 확장: `bot_unrealized_pnl_krw` 및 `bot_equity` 인자를 추가 지원하여, 봇 당일 손익률을 `(realized_pnl_krw + bot_unrealized_pnl_krw) / daily_start_equity`로 독립 계산.
    - 수동 매수 종목의 평가손실이 봇의 일일 킬 스위치 한도(-5.0%)를 절대 침범하지 않도록 철저히 차단. 기존 2인자 호출과의 100% 하위 호환성 유지.
  - `src/trading_orchestrator.py`:
    - `PortfolioSnapshot`에 `bot_equity: float = 0.0` 필드 추가.
    - `refresh_portfolio()`에서 `calculate_bot_unrealized_pnl` 및 `calculate_bot_equity`를 계산하여 `risk_manager.update_daily_equity`에 전달 연동.
- **검증**:
  - `tests/test_manual_position_kill_switch_isolation.py` 신규 작성 및 전원 통과:
    * 수동 매수 종목 -50% 폭락 시 봇 킬스위치 미발동 검증 (`test_manual_position_crash_does_not_trigger_bot_kill_switch`)
    * 봇 관리 포지션 -12% 하락 시 봇 킬스위치 정상 발동 검증 (`test_bot_managed_position_loss_triggers_kill_switch`)
    * 봇 실현 손실 초과 시 킬스위치 정상 발동 검증 (`test_bot_realized_loss_triggers_kill_switch`)
    * 구형 2인자 호출 하위 호환성 검증 (`test_legacy_call_backward_compatibility`)
    * `TradingOrchestrator.refresh_portfolio` 통합 연동 검증 (`test_orchestrator_refresh_portfolio_manual_position_isolation`)
  - 기존 리스크/안전 테스트 44건 전원 통과 확인.


## 2026-10-10 타임스탑 청산 라벨링 세분화 및 RISK_OFF 약세장 진입 게이트 강화

- **배경 및 원인 분석**:
  - **타임스탑 라벨링 한계**: 보유 시간 경과 후 높은 수익률(예: `KRW-STX` +4.07%)에서 타임스탑으로 청산된 거래임에도 단일하게 `"타임스탑 본전익절"`로 표기되어, 실제 성격(고수익 익절 vs 미세 본전익절)이 모호하고 분석 통계에 혼선을 초래함.
  - **약세장(RISK_OFF) 불완전 모멘텀 진입 손실**: 비트코인 약세장(`RISK_OFF`) 국면에서 알파 점수가 78점 수준이거나 MACD 가속도가 NEUTRAL/NEGATIVE 상태인 미완성 반등 종목(예: `KRW-MET` 78점, MACD NEUTRAL)에 진입하여 모멘텀 지속 부재로 단기 손절(-1.99%)이 발생하는 문제 확인.
- **수정 및 개선 내용**:
  - `src/order_safety/fill_processor.py`:
    - `TIME_STOP` 계열 청산 시 손익률(`pnl_pct`)에 따라 4단계로 세분화:
      * `pnl_pct >= +1.5%`: `"타임스탑 고수익익절 (PROFIT_TIMESTOP)"`
      * `+0.2% <= pnl_pct < +1.5%`: `"타임스탑 본전익절 (BREAKEVEN_TIMESTOP)"`
      * `-0.5% <= pnl_pct < +0.2%`: `"타임스탑 횡보청산"`
      * `pnl_pct < -0.5%`: `"타임스탑 추세이탈청산"`
    - `cooldown_manager` 연동 시 `is_win = True`인 건에 대해 `PROFIT_TIMESTOP` 및 `BREAKEVEN_TIMESTOP` 코드를 매핑하여 손절 페널티 쿨다운 왜곡 방지.
  - `src/web_server.py`:
    - 대시보드 UI 포맷 함수(`formatTradeAction`, `formatTradeSide`)에 `PROFIT_TIMESTOP`("타임스탑 고수익익절") 및 `BREAKEVEN_TIMESTOP`("타임스탑 본전익절") 매핑 추가.
  - `src/strategy_engine.py`:
    - 약세장 알파 승인 점수 상향: `ALPHA_BUY_THRESHOLD_RISK_OFF`를 기존 72점에서 **80점 이상**으로 대폭 상향, `ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF`도 75점에서 **80점**으로 상향.
    - `calculate_composite_alpha_score` 및 `entry_signal`: `regime_upper == "RISK_OFF"`일 때 MACD 가속도(`slope > 0` 또는 `is_accelerating`) 양수(POSITIVE)를 필수 하드게이트(`hard_gate_macd_risk_off`)로 강제하고, NEUTRAL / NEGATIVE 종목의 매수 승인을 원천 차단.
    - `indicators` 및 `strategy_snapshot`에 `macd_slope`, `macd_is_accelerating`, `macd_momentum_state`, `hard_gate_macd_risk_off` 스냅샷 기록.
  - `src/trading_runtime.py`:
    - `btc_regime == "RISK_OFF"` 진입 가드에 최소 알파 80점 허들 검증(`risk_off_alpha_ok`) 및 MACD 가속도 양수 검증(`risk_off_macd_ok`)을 추가하여 로컬 및 AI 단독 매수 양쪽 모두에서 2중 하드 방어.
  - `src/gemini_analyzer.py`:
    - AI 프롬프트의 7대 팩터 검증 규칙 중 3번(MACD 가속도)에 `약세장 RISK_OFF 시 히스토그램 기울기(Slope) > 0 양수(POSITIVE) 필수, NEUTRAL/NEGATIVE는 매수 승인 절대 금지` 명시.
- **검증**:
  - `tests/test_storage_and_fill_boundaries.py`에 타임스탑 세분화 검증 테스트(`test_time_stop_exit_reason_refined_to_breakeven_and_profit`) 추가 및 통과.
  - `tests/test_risk_off_enhanced_gates.py`에 알파 80점 허들, MACD 비양수 차단, 동시 충족 통과 테스트 4건 작성 및 전원 통과.
  - `tests/test_trading_runtime_risk_off_guards.py` 단위 테스트 작성 및 통과.

## 2026-10-09 실현 손익 양수 시 청산 명칭 분리 및 쿨다운 왜곡 방지

- **배경 및 원인 분석**:
  - `Auto Break-Even` 또는 `AI Tightened Stop`에 의해 손절선이 매수가 위로 상향된 상태에서 스탑 주문(`STOP_LOSS`)이 체결되어 순이익(흑자)으로 청산된 거래(예: `KRW-APT` +0.29%, `KRW-WLD` +0.42%)가 `fill_processor.py`에서 단일하게 `"손절 방어"`로 기록되어 데이터 통계 및 리포트 해석에 혼선을 초래함.
  - 확정 순이익 거래임에도 `cooldown_manager`에 `STOP_LOSS` 코드가 그대로 전달되어 `_daily_loss_counts`(당일 손절 누적 횟수)가 증가하고 30분 손절 쿨다운이 적용되는 불필요한 페널티 왜곡 발생.
- **수정 및 개선 내용**:
  - `src/order_safety/fill_processor.py`:
    - `STOP_LOSS` / `HARD_STOP` / `손절` 계열 청산 시 `pnl_krw > 0`인 경우 `"본전 보장 익절"`, `pnl_pct >= -0.5%`인 경우 `"본전 방어"`, 그 이하 손실인 경우 `"손절 방어"`로 레이블을 3단계로 명확히 분리.
    - `SWING_TREND_STOP` 계열 청산 시 `pnl_krw > 0`인 경우 `"스윙 추세 익절"`, `pnl_pct >= -0.5%`인 경우 `"스윙 추세 본전방어"`, 손실인 경우 `"스윙 추세 이탈"`로 분리.
    - `cooldown_manager.record_exit()` 호출 시 `is_win = True`인 순익 거래는 `BREAKEVEN_PROFIT_STOP` 코드로 매핑하여 전달.
  - `src/order_safety/cooldown.py`:
    - `is_stop_loss_exit()` 분류기에 `"PROFIT" in raw_upper` 조건을 추가하여 `BREAKEVEN_PROFIT_STOP`이 손절로 분류되지 않고 익절 쿨다운(5분) 및 손절 카운트 미반영으로 정상 처리되도록 보강.
  - `src/web_server.py`:
    - 대시보드 UI 포맷 함수(`formatAction`, `formatTradeSide`)에 `BREAKEVEN_PROFIT_STOP`, `BREAKEVEN_STOP`, `"본전 보장 익절"` 매핑 추가.
- **검증**:
  - `tests/test_storage_and_fill_boundaries.py`에 손실 체결(-10%), 본전 부근 미세 손실(-0.2%), 이익 체결(+5%) 각각에 대한 사유 라벨 및 쿨다운 코드 매핑 검증 테스트(`test_stop_loss_exit_reason_refined_on_profit_and_loss`) 추가 및 전체 통과.
  - `tests/test_order_safety.py` 등 연관 회귀 테스트 39건 전원 통과.

## 2026-10-07 사용자 수동 매수 종목 보호 및 고아 포지션 자동 입양 차단

- **배경 및 원인 분석**:
  - 사용자가 거래소 앱/웹에서 직접 수동 매수한 종목(예: `KRW-CAP`)이 존재할 때, 봇이 포트폴리오 갱신(`refresh_portfolio` ➜ `reconcile_markets`) 시 잔고에 있다는 이유만으로 트래커(`TrailingStopTracker`)에 임의의 진입 시각과 전략 모드(`SCALP`)를 부여하여 자동 입양(Auto-Adopt)함.
  - 이로 인해 `position_guard`가 해당 종목을 봇 관리 포지션으로 오판하여, 5분 사이클 및 실시간 웹소켓 틱에서 분할익절, 손절, 타임스탑 매도 주문을 실행해 사용자의 수동 매수 물량을 임의 매도해버리는 치명적 결함 발생.
- **수정 및 개선 내용**:
  - `src/order_safety/journal.py`: `has_active_bot_position(market)` 메서드 추가. 주문 저널의 가장 최근 체결 내역이 매수이거나 분할 익절(`PARTIAL`)인 경우에만 봇 활성 포지션으로 판별하고, 과거 전량 매도 완료 후 수동 매수한 종목은 `False`로 반환.
  - `src/position_guard.py`: `is_bot_managed_position()`에서 `order_journal`을 최우선 단일 진실 공급원(SSOT)으로 승격. 저널 상에 유효한 봇 매수 체결 이력이 없는 종목은 트래커에 데이터가 남아있더라도 봇 관리 포지션에서 원천 배제하여 자동 매도/청산 차단.
  - `src/risk_manager.py`: `TrailingStopTracker.reconcile_markets(held_markets, order_journal=None)`에 주문 저널 검증 로직 추가. 주문 저널 매수 이력이 없는 고아 포지션은 자동 입양하지 않고 수동 종목으로 완전 격리 보호.
  - `src/trading_orchestrator.py` & `src/trading_runtime.py`: `refresh_portfolio()` 호출 체인에 `order_journal`을 전달하여 포트폴리오 동기화 시 저널 검증이 항상 적용되도록 연동.
  - 기존 오작동으로 트래커 상태 파일(`data/position_state.json`, `data/upbit/position_state.json`)에 임의 입양되어 있던 `KRW-CAP` 추적 키 완전 제거.
- **검증**:
  - `tests/test_position_guard.py`, `tests/test_risk_manager.py` 단위 테스트 추가 및 검증 완료.


- **배경 및 원인 분석**:
  - `MAX_CHANGE_RATE`가 30.0%로 과도하게 높아 이미 10% 이상 폭등한 과열 종목을 뒤늦게 추격 매수하여 손실을 내는 패턴이 지속됨.
  - 급등 이후 모멘텀 돌파 명목으로 진입하여 윗꼬리에 물리고, 손실로 직결되는 현상 심화.
- **수정 및 개선 내용**:
  - `src/runtime_config.py`, `src/main_upbit.py`, `src/trading_runtime.py`, `src/trading_bot_bootstrap.py`: `MAX_CHANGE_RATE` 기본값을 30.0%에서 **6.0%**로 대폭 하향 적용.
  - `src/strategy_engine.py`: 모멘텀 초입 제한(`MOMENTUM_EARLY_MAX_CHANGE_RATE`) 8.0% ➜ **3.5%**, 주도주 초입 제한(`RS_LEADER_EARLY_MAX_CHANGE_RATE`) 12.0% ➜ **5.0%**로 축소. 신규 상장 등락률 상한도 5.0%로 하향. 볼린저 밴드 과열 상한(%B)도 주도주 특례 0.90 ➜ **0.75**로 하향하여 상단 이탈 종목 기계적 차단.
  - `src/ai_provider.py`: 빗썸 및 업비트 AI 시스템 지시문에 "10% 이상 급등한 종목 추격 매수 영구 금지", "급등 전 수렴/횡보, 1차 파동 후 눌림목 등 오르기 직전 바닥에서 선취매" 원칙 강제.
- **문서 동기화**:
  - `docs/project-design/strategy-and-risk.md`: 주도주 포착 명목의 30% 등락률 상향 정책 폐기 및 선취매(바닥/눌림목) 정책 명문화, 볼린저 %B 상한(0.75) 엄격 통제 반영.

## 2026-10-05 잡매매 원천 차단 및 고확신 진입 필터 대폭 강화

- **배경 및 원인 분석**:
  - 강세 상승장(`BULL_TREND`) 환경에서 헐거운 알파 허들(50~55점)과 짧은 모멘텀 룩백(4봉=20분)으로 인해 하루 18회에 달하는 과잉 뇌동 매매 및 상투 피뢰침 매수 발생.
  - 진입 후 180분 타임스탑 강제 집행으로 지지선이 유지 중임에도 +0.27% 푼돈에 조기 청산되거나 -1%대에 시장가로 털려 극단적인 비대칭 손익비(승리 시 +400원 vs 패배 시 -4,000원)로 계좌 손실 누적.
- **수정 및 개선 내용**:
  - `src/strategy_engine.py`:
    - 알파 승인 점수 전면 상향: 상승장 `ALPHA_BUY_THRESHOLD_BULL` (55 ➜ 72점), 일반장 `ALPHA_BUY_THRESHOLD_NORMAL` (55 ➜ 70점), 로컬 자율 매수 `LOCAL_AUTONOMOUS_BUY_MIN_ALPHA` (55 ➜ 75점), 심야 세션 (65 ➜ 75~78점).
    - 모멘텀 돌파(`MOMENTUM_BREAKOUT`) 강화: 직전 고점 룩백 `MOMENTUM_BREAKOUT_LOOKBACK_BARS`를 4봉(20분)에서 **12봉(60분 = 1시간)**으로 확대, 알파 임계값 상승장 75점 / 일반장 72점으로 상향.
    - 피뢰침 매도 캔들 차단 강화: `MAX_UPPER_SHADOW_RATIO`를 0.60(60%)에서 **0.35(35%)**로 강화하여 윗꼬리 덤핑 캔들 즉시 매수 차단.
    - 개미털기 역매수(`SHAKEOUT_SWEEP`) 강화: 직전 전저점 탐색 구간을 12봉에서 **24봉(120분 = 2시간)**으로 확대, 거래량 배수 1.6배, 알파 70점 상향.
    - 타임스탑 최대 유예 시간: `TIME_STOP_MAX_HOLD_SECONDS`를 10,800초(180분)에서 **14,400초(240분 = 4시간)**으로 연장.
  - `src/trading_runtime.py`:
    - 수익권 종목은 Auto Break-Even(본전 스탑) 활성화 후 지지선 유지 시 타임스탑 푼돈 익절(+0.2%)로 추세를 끊지 않고 목표가/트레일링까지 홀딩하도록 보강.
    - 1시간봉 추세(`current_1h >= ema20_1h * 0.985`) 및 지지선이 살아있는 경우 단순 횡보 시간에 의한 조기 타임스탑 손절을 유예하여 휩쏘 털림 차단.
- **문서 동기화**:
  - `docs/project-design/strategy-and-risk.md`: 잡매매 원천 차단 및 고확신 진입 필터 정책 섹션 반영.

## 2026-10-04 macOS 개별 재시작 스크립트 추가

- `restart_dashboard.sh`, `restart_bithumb.sh`, `restart_upbit.sh`: 해당 서비스의 기존 프로세스를 종료한 뒤 프로젝트 가상환경으로 백그라운드 시작한다. 거래소별 봇은 기존 워치독 경로를 사용한다. 작업 디렉터리와 공백이 있는 경로를 지원하며 가상환경 누락·종료 명령 실패 시 시작을 중단한다.
- `src/process_manager.py`: Unix 백그라운드 시작 시 새 세션을 생성해 터미널과 분리하고, 성공·실패 모두 부모의 로그 핸들을 닫는다. Windows 생성 플래그와 거래소별 로그·PID 경로는 유지한다.
- `tests/test_process_manager_status.py`: 실제 검사 자식 프로세스의 새 세션·입출력 분리와 로그 기록, 시작 실패 시 핸들 정리, Windows 생성 플래그를 검증한다.
- 기존 포트, 접속 호스트, 거래소별 데이터 경로와 주문 계약은 유지한다. 스크립트 작성·검증 과정에서 실제 운영 서비스는 재시작하지 않는다.

## 2026-10-04 SQLite 요청 스레드 연결 누수 수정

- `src/db_manager.py`: 연결 소유 스레드를 추적하고 DB 접근 전 종료된 스레드의 연결을 회수해 대시보드 반복 조회에 따른 DB·WAL 파일 핸들 누적을 방지한다. 사용 중인 연결, 거래소별 DB 경로와 트랜잭션 계약은 유지한다.
- `tests/test_db_concurrency_resilience.py`: 일회성 스레드 150개 처리 시 연결 수 제한과 커밋 보존, 살아 있는 스레드 연결 보호, 거래소별 데이터 격리 및 명시적 정리를 검증한다.
- 운영 영향: 파일 핸들 고갈에 따른 DNS 조회 및 환경 파일 읽기 실패의 원인 경로를 제거한다. 기존 프로세스에는 운영 승인 후 재시작이 필요하며, 별도의 대시보드 호스트 바인딩 오류는 이 수정 범위에 포함하지 않는다.

## v9.25 (2026-10-02)

- **시장 주도주 스크리너 고도화 및 개미털기 역매수 반등 확인 안전 가드 강화**:
  - `src/market_screener.py`:
    - `max_change_rate`: 기존 12%(0.12) 상한선으로 인해 당일 +15%~+30% 폭발적 랠리를 펼치는 시장 핵심 주도주(SAND, POD 등)가 스크리너에서 원천 탈락하던 병목을 해결하여 기본값을 **+30.0%**(`0.30`)로 상향.
    - 거래대금 순위(Liquidity Power) 보너스 도입: 전체 마켓 24h 거래대금 순위를 실시간 계산하여 TOP 3(+80점), TOP 10(+50점), TOP 20(+25점) 보너스 및 거래대금 규모별 승수(1.15~1.30배)를 적용. 돈이 실제로 몰리는 주도주가 스크리너 최상위(1~3위)에 랭크되도록 보정.
    - 모멘텀 점수 산식 개선: 당일 +6%~+15% 주도주 구간에 2.2배, +15%~+25% 고변동 랠리 구간에 1.8배 가중치를 부여하고 점수 반영 변동률 상한을 30%까지 개방.
    - 개미털기 역매수(`SHAKEOUT_SWEEP`) 필터 강화: 당일 음봉 종목 중 신저가를 계속 파고드는 하락 진행 중인 칼날을 원천 차단하고, 당일 최저가 대비 **+1.2% 이상 반등 확인**(`bounce_from_low >= 0.012`), 거래대금 30억 원 이상, 고점 대비 -15% 초과 폭락 차단 조건을 동시 충족하는 '확실한 반등 기미가 있는 종목'만 엄선하도록 고도화.
  - `src/strategy_engine.py`:
    - `evaluate_shakeout_sweep_setup`: 연속 음봉 폭락 지속 칼날 차단 및 턴어라운드(양봉 전환 또는 긴 밑꼬리 망치형 반등 캔들, `turnaround_passed`) 필수 검증을 추가하여 떨어지는 칼날 잡기 원천 차단.
  - `src/runtime_config.py` & `src/trading_bot_bootstrap.py` & `src/main_upbit.py` & `src/trading_runtime.py`:
    - `MAX_CHANGE_RATE` 기본값을 **0.30**으로 일관되게 정합화.
  - `docs/project-design/strategy-and-risk.md`:
    - 실시간 마켓 스크리너 주도주 포착 정책 및 개미털기 역매수 턴어라운드 검증 요건 문서화.

- **주도주 모멘텀 돌파 수용 및 AI 단독 진입 안전 비활성화**:
  - `src/strategy_engine.py` & `.env` & `src/runtime_config.py`:
    - `ENABLE_AI_DIRECT_ENTRY: bool = False`: 로컬 퀀트 규칙이 관망(`allow_buy=False`)인 힘 빠진 역추세 종목을 AI가 뇌피셜로 매수하여 손실을 발생시키던 오류를 원천 차단.
  - `src/trading_runtime.py`:
    - 모멘텀 돌파(`MOMENTUM_BREAKOUT`) 및 RS 주도주에 대해 볼린저 %B 상한을 `0.90`까지 개방하여, 잘 오르는 돌파 종목이 눌림목 잣대(%B <= 0.70)에 걸려 강제 취소(HOLD)되던 치명적 모순 해결.
  - `src/gemini_analyzer.py`:
    - 과열 가드레일에서 모멘텀 돌파 종목에 대해 체결강도 350% 캡을 해제하고, 비정상 단일 틱 조작(>2500%) 수준만 필터링하도록 현실화.
  - `src/market_screener.py`:
    - 상대강도 주도주 및 +6%~+15% 상승 종목의 모멘텀 가중치를 정상 우대하고 점수 산정 상한을 8%에서 15%로 상향하여, 당일 강세 주도주가 스크리닝 1순위로 올라오도록 보정.
  - `tests/test_leader_breakout_and_ai_direct_block.py`:
    - AI 단독 진입 기본 비활성화, 스크리너 주도주 가중치 우대 검증 단위 테스트 추가.

## v9.23 (2026-09-28)

- **확정 체결 성과 리포트 진입가 매칭 및 소진 가용 수량 추적 보정**:
  - `src/confirmed_fill_performance.py`:
    - `_find_entry_order()`: 청산 시각 이전 체결 검증 및 가용 수량(`available_volumes`) 필터를 추가하여, 이미 이전 청산에 전량 매칭되어 소진된 과거 매수 주문이 후속 매도 주문에 중복 오매칭되는 현상을 차단.
    - `build_trade_legs_from_journal()`: 주문 저널 순회 시 매수 주문 가용 체결 수량을 추적하며, 유효한 매수 주문이 없는 외부/수동 보유분 청산에 대해서는 매도 주문에 보존된 실제 계좌 평단가(`avg_buy_price`)를 기준 진입가로 채택.
    - 빗썸 비트코인(BTC) 및 이더리움(ETH) 청산 건에서 과거 9/17 매수 단가로 오매칭되어 확정 체결 기준 순손익이 왜곡되던 문제를 해결하고, 최근 완료 거래 내역과의 실현 손익 정합성을 확보.
  - `tests/test_confirmed_fill_performance.py`:
    - 소진된 매수 주문 재사용 차단 및 `avg_buy_price` 우선권 검증, 미래 매수 주문 오매칭 방지 회귀 테스트 2건 추가 (10개 테스트 100% PASS).

## v9.22 (2026-09-28)

- **고아 포지션 자동 입양(Auto-Adopt) 및 봇 관리 포지션 판정 강화**:
  - `src/position_guard.py`:
    - `is_bot_managed_position()`: 트레일링 추적기(`trailing_tracker`)에 유효한 진입 시각 또는 전략 모드가 등록된 종목을 최우선 봇 관리 포지션으로 승인하여, 과거 주문 저널의 `ask FILLED`로 인해 활성 포지션이 수동 관리로 방치되던 구조적 결함 해결.
    - 주문 저널 내에 과거 봇 매수 체결(`bid FILLED`) 이력이 존재하는 경우에도 계좌 잔여 포지션으로 정상 관리하도록 판정 로직 보강.
  - `src/risk_manager.py`:
    - `TrailingStopTracker.reconcile_markets()`: 매 사이클마다 디스크/DB의 상태를 재동기화(`_load_state()`)하고, 거래소 잔고에 코인이 존재하나 추적 정보가 누락된 고아 포지션 발견 시 메이저(`SWING`), 알트(`SCALP`)로 즉시 자동 입양(Auto-Adopt) 및 영속 저장.
  - `data/position_state.json` & `data/trading.db`:
    - 빗썸에서 9월 21일 백업 마이그레이션 누락으로 방치되어 있던 `KRW-BTC`, `KRW-ETH` 중기 스윙(SWING) 포지션 상태 및 매수 저널을 정상 복원 완료.
  - `tests/test_position_guard.py` & `tests/test_risk_manager.py`:
    - 트레일링 추적기 우선권, 과거 매수 이력 잔여분 인정, 고아 포지션 자동 입양 단위 테스트 추가 (12개 테스트 100% PASS).

## v9.21 (2026-09-28)

- **약세장(RISK_OFF) AI 단독 자율 승인(AI Direct Entry) 전면 차단 (옵션 A 정책)**:
  - `src/strategy_engine.py`:
    - `is_ai_direct_entry_eligible()`: 비트코인 레짐이 `RISK_OFF`, `CRASH`, `BEAR_VOLATILE`일 때 로컬 퀀트 관망 룰 바이패스(AI Direct Entry)를 즉시 차단(`return False`).
  - `src/trading_runtime.py`:
    - `should_call_ai`: 약세장 국면에서는 AI Direct Entry 후보에 대한 AI 분석 호출을 사전 차단하여 API 쿼터 낭비 및 역추세 뇌동 매수 원천 차단.
- **손익비 정상화 및 트레일링 스탑 기준 상향 (+3.5%)**:
  - `src/runtime_config.py` & `.env`:
    - `TRAILING_START_PCT`를 기존 2.0%에서 **3.5%**(`0.035`)로 상향 조정하여, 1%대 잔파동 흔들림에 의한 조기 털림 방지 및 손익비 1:1.5 이상 확보.
  - `src/risk_manager.py`:
    - `AUTO_BREAKEVEN_TRIGGER_PCT` fallback을 3.0%로 정합화하여 실질 추세 발생 시에만 본전 스탑 활성화.
- **스윙(SWING) 포지션 단기 5분봉 AI 비상탈출 차단 가드**:
  - `src/trading_runtime.py`:
    - `validate_emergency_exit_safety()`: `is_swing` 검증 가드를 신설하여, 중기 추세 추종 스윙 종목이 5분봉 단기 잔파동/음봉으로 인해 30분 만에 패닉 셀링되는 오류를 원천 차단(`HOLD` 유지).
    - 스윙 포지션은 정규 스윙 손절선(`-5.5%`) 또는 4시간봉 추세 이탈(`SWING_TREND_STOP`, 4H EMA20의 98.5% 미달) 시에만 청산되도록 전략 독립성을 엄격히 보장.
- **약세장(RISK_OFF) 개미털기 유동성 스윕(SHAKEOUT_SWEEP) 필터 강화**:
  - `src/strategy_engine.py`:
    - 약세장 알파 임계치를 60점에서 **70점**(`StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_RISK_OFF`)으로 상향.
    - 약세장 투매 소화 거래량 기준을 직전 20봉 평균 대비 1.3배에서 **1.8배**(`StrategyPolicy.SHAKEOUT_SWEEP_VOLUME_RATIO_MIN_RISK_OFF`)로, 아랫꼬리 최소 비율을 50%에서 **60% 이상**(`StrategyPolicy.SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO_RISK_OFF`)으로 강화.
- `tests/test_option_a_trading_improvements.py`: 옵션 A 정책, 트레일링 기준, 스윙 비상탈출 차단, 약세장 스윕 강화 전용 단위 테스트 추가 (4개 테스트 100% PASS).

## v9.20 (2026-09-28)

- **BTC 매크로 쇼크 필터(Macro Shock Filter) 구축 및 급락 직후 휩소 방지**:
  - `src/strategy_engine.py`:
    - `classify_btc_regime()`: 15분 캔들 -0.4%(`MACRO_SHOCK_RECENT_DROP_PCT`) 또는 1시간봉 -0.4%(`MACRO_SHOCK_1H_DROP_PCT`) 급락 감지 시 `MACRO_SHOCK` 플래그 발동 및 `RISK_OFF`로 강제 격하.
    - 12시간 정배열 상태이더라도 최근 1시간 급락(`drop_1h <= -0.003`) 발생 시 `BULL_TREND` 판정을 즉시 취소하여 기술적 반등 휩소 원천 차단.
    - `StrategyPolicy`: 거래소별 격리된 매크로 쇼크 상태 관리(`set_macro_shock`, `is_macro_shock_active`) 및 30분(`MACRO_SHOCK_COOLDOWN_SEC = 1800초`) 쿨다운 지원.
  - `src/trading_orchestrator.py`:
    - 쇼크 발생 감지 시 거래소 스코프별로 30분 쿨다운 등록 및 최초 발동 시 경고 로깅 연동.
    - 이미 매크로 쇼크 쿨다운이 활성화된 동안에는 매 5분 사이클마다 쿨다운 만료 시각이 뒤로 계속 밀리는 롤링 연장(rolling extension) 현상을 방지하고, 중복 경고 대신 잔여 시간 안내 로그(INFO)로 처리하도록 개선.
  - `src/trading_runtime.py`:
    - `is_macro_valid`에 매크로 쇼크 쿨다운 검사를 추가하여 쇼크 활성 중 모든 알트코인 신규 BUY 일시 중단(HOLD).
- **AI 단독 자율 승인(AI Direct Entry) 오버라이드 가드레일 강화**:
  - `src/strategy_engine.py`:
    - 당일 변동률 `+8.0%`(`AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT`) 초과 종목은 AI 단독 자율 승인을 원천 불허하여 고점 과열 추격 매수 방지.
    - AI 단독 승인을 위한 최소 스코어 75점(`AI_DIRECT_OVERRIDE_MIN_SCORE`) 의무화.
  - `src/trading_runtime.py`:
    - 로컬 퀀트 룰이 스윙을 승인하지 않은 종목은 AI가 자율 승인하더라도 넓은 스윙 손절(-5.5%) 허용을 금지하고, 레짐별 타이트 손절선(박스권 -1.5%, 일반 -1.8%)을 강제 적용하여 단일 종목 대형 손실 방어.
- **박스권/횡보(NORMAL/SIDEWAYS) 레짐 가변 타이트 손절 적용**:
  - `src/strategy_engine.py`:
    - 박스권 레짐 기본 손절폭을 -2.2%에서 **-1.5%**(`STOP_LOSS_PCT_SIDEWAYS`)로 타이트하게 축소 적용.
    - 횡보 타임스탑 대기 시간을 기존 45분에서 **30분**(`TIME_STOP_SECONDS_SIDEWAYS`)으로 단축하여 불필요한 장기 노출 및 손실 심화 조기 차단.
- `tests/test_macro_shock_and_guards.py`: 매크로 쇼크 감지, 30분 쿨다운, 8% 상승률 캡, 스코어 검증 단위 테스트 추가 (5개 테스트 100% PASS).

## v9.19 (2026-09-27)

- **매매 사이클 주기 지연 해소 및 SQLite 판단 이력 조회 병목 최적화**:
  - `src/db_manager.py`:
    - `strategy_decisions` 테이블에 복합 인덱스 `idx_sd_recovery (exchange, policy_mode, action, decision_ts DESC)` 추가하여 반등 매수 이력 조회 시 5만 건 이상의 풀스캔을 방지하고 0.0005초 이하로 즉시 처리되도록 최적화.
    - `has_recovery_entry_since()`에 `since_ts <= 0.0` 조기 반환 가드를 추가하여 비정상 과거 전체 조회 차단.
  - `src/trading_runtime.py`:
    - `process_entry_gating()`에서 급락 후 반등(`RECOVERY_REBOUND`) 슬롯 가용 여부 DB 조회를 평상시에 건너뛰고, 실제 쿨다운 발동 중이며 반등 매수 조건이 충족되었을 때만 최근 30분 이력으로 단락 평가(short-circuit)하도록 개선.
    - 마켓 루프 게이팅 속도를 종목당 ~10.5초에서 ~0.001초(8,800배 단축)로 개선하여 5분 스케줄러 인스턴스 중복 스킵(maximum number of running instances reached) 경고 원천 해소.

## v9.18 (2026-09-26)

- **Google 무료 티어 환경 내 Gemini API 호출 최적화 및 쿼터 활용도 극대화**:
  - `src/gemini_telemetry.py` & `src/ai_provider.py`:
    - 24시간 쿼터 페이싱 사이클당 허용 후보 수를 기존 최대 2개 상한에서 최대 4개(기본 3개)로 확대 (`ideal_per_cycle >= 2.5` 시 4개, `1.8` 시 3개, `1.0` 시 2개, `0.4` 시 1개).
    - 잔여 쿼터 축소 시 자동으로 허용량을 줄여 95% 안전선(950 RPD) 및 Fail-Closed는 철저히 보존.
  - `src/gemini_analyzer.py`:
    - 진입 판단 캐시(`GEMINI_ENTRY_CACHE_SEC`) 기본값을 600초(10분)에서 **300초(5분, 1개 사이클)**로 단축하여 매 5분 확정봉마다 최신 호가창과 수급을 즉시 재평가.
    - 스크리너 AI 랭킹 캐시(`GEMINI_RANK_CACHE_SEC`) 기본값을 1,800초(30분)에서 **900초(15분)**로 단축하여 주도주 교체 주기를 2배 신속하게 반영.
  - `src/trading_runtime.py`:
    - 사이클당 AI 심층 분석 후보 기본값(`MAX_AI_CANDIDATES_PER_CYCLE`)을 2개에서 **3개(최대 4개)**로 상향.
  - `src/runtime_config.py` & `src/dashboard_server.py`:
    - `MAX_AI_CANDIDATES_PER_CYCLE`을 공통 런타임 설정 스키마 및 대시보드 모달(`🤖 AI 자율권 & 캐시` 탭)에 추가하여 봇 재시작 없이 웹 UI에서 즉시 제어 가능하도록 연동.
    - 캐시 기본값(진입 300초, 스크리너 900초) 가이드 갱신.
  - `tests/test_gemini_call_reduction.py`:
    - 페이싱 상한 완화 및 단계 세분화 단위 테스트 갱신 완료 (전체 91개 테스트 100% PASS).
  - `src/runtime_config.py` & `tests/test_runtime_config_manager.py`:
    - **Windows 환경 `.env` 저장 시 `[WinError 5] 액세스가 거부되었습니다` 에러 원천 해결**:
      - 기존에 루프를 돌며 키마다 `dotenv.set_key`를 반복 호출(연속 `os.replace`)하여 Windows OS 파일 잠금/백신 실시간 검사와 충돌하던 문제를 단 1회의 디스크 I/O 및 일괄(Batch) 원자적 교체(`_save_to_env_batch`)로 전면 개선.
      - 일시적 파일 점유 상황에 대응하는 5회 지수 백오프 재시도 및 fallback 덮어쓰기 로직 탑재.
      - 기존 주석 및 줄바꿈 완전 보존 단위 테스트 추가 (16개 테스트 100% PASS).

## v9.17 (2026-09-26)

- **매수 종목 선정·진입 타점·청산 타이밍 손익비 정상화 (상투 매수 및 푼돈 익절 근절)**:
  - `src/strategy_engine.py`:
    - **호가 잔량비(Orderbook Ratio) 하드게이트 일원화**: `entry_signal`에 `hard_gate_orderbook`을 추가하여, 매수벽 대비 매도벽이 두터운 종목(`orderbook_smoothed_ratio < 1.0`, 약세장 기준)은 AI 및 로컬 룰 승인 여부와 무관하게 신규 BUY를 Fail-Closed로 전면 차단 (FLOCK, PUMP 등 매도벽 잡알트 선정 방지).
    - **전고점 상투(꼭지) 매수 원천 차단**: 직전 12개 봉(60분) 최고점 턱밑(거리 0.0%~0.3%) 추격매수 예외(알파 점수 55점 이상 시 면제)를 전면 삭제하고, 최소 0.6%(주도주 0.3%) 이상 눌림목 지지가 형성된 자리에서만 진입을 허용(`PULLBACK_MIN_DISTANCE_BELOW_HIGH = 0.006`).
    - **약세장(`RISK_OFF`) 모멘텀 돌파 전면 금지**: 비트코인이 약세/조정 국면일 때는 알트코인의 돌파 신호가 대다수 페이크 돌파(Bull Trap) 및 윗꼬리 급락으로 이어지므로, `RISK_OFF`에서는 모멘텀 돌파(`MOMENTUM_BREAKOUT`) 신규 진입을 전면 차단하고 바닥 지지 반등(`PULLBACK`) 및 개미털기 역매수(`SHAKEOUT_SWEEP`)만 허용.
    - **볼린저 밴드 과열 상한 정상화**: %B 상한을 일반장 `0.70`(`PCT_B_MAX`), 약세장 `0.65`(`PCT_B_MAX_RISK_OFF`), RSI 상한을 일반장 68.0, 약세장 62.0으로 정상화하여 꼭대기 매수를 원천 차단.
    - **1차 분할익절 비중 상향**: `PARTIAL_TP_1_RATIO`를 기존 40%에서 **60%**로 상향하여 1차 목표 달성 시 의미 있는 수익금을 확정.
  - `src/trading_runtime.py`:
    - **공통 안전 가드 적용**: 로컬 룰 승인(`selected_entry.get("allow_buy")`) 경로에도 상투 과열 차단(%B 한도), 약세장 반등 확정 여부, 호가 잔량비 검사를 일원화하여 필수 적용.
    - **타임스탑 푼돈 익절 폐지 및 본전 보장(Auto Break-Even) 홀딩 전환**: 120분 경과 시 손익률이 실질 본전(+0.3% 이상)인 경우 푼돈(300원~400원) 시장가 투매를 전면 폐지하고, 즉시 본전 보장 스탑(`Auto Break-Even`)을 락인한 후 목표가(+4.0%) 또는 트레일링 스탑까지 끝까지 추세를 추종하도록 전환.
  - `src/risk_manager.py`:
    - `activate_breakeven(market)` 메서드를 추가하여 횡보 타임스탑 시 수익권 포지션의 본전 보장 스탑을 안전하게 원자적으로 강제 활성화.
  - `src/market_screener.py`:
    - 모멘텀 주도주 스크리닝 요건을 당일 변동률 3.0% 이상 및 상대강도(RS) 1.5% 이상으로 정상화하여 잡알트의 무분별한 모멘텀 돌파 분류 방어.

## v9.16 (2026-09-25)

- **Gemini AI 자율 매수(Direct Entry) 활성화 및 실시간 캐시 튜닝 대시보드 Hot-Reload 통합**:
  - `src/runtime_config.py`:
    - `COMMON_CONFIG_SCHEMA`에 AI 카테고리(`ai`) 4대 핵심 설정 항목 신설:
      - `ENABLE_AI_DIRECT_ENTRY`: 로컬 퀀트 규칙 관망 시에도 Gemini의 심층 분석 판단으로 단독 매수를 승인하는 자율 진입 플래그 (기본값: `True`).
      - `AI_DIRECT_ENTRY_MIN_ALPHA`: AI 분석 호출 대상 최소 알파 점수 (기본값: `55점`, 50~100점).
      - `GEMINI_ENTRY_CACHE_SEC`: 안정 구간(HOLD 및 가격 변동 1.5% 이내) AI 판단 재사용 캐시 주기 (기본값: `600초(10분)`, 60~3600초).
      - `GEMINI_RANK_CACHE_SEC`: 스크리너 AI 유망 랭킹 캐시 주기 (기본값: `1800초(30분)`, 300~7200초).
  - `src/bot_controller.py`:
    - 런타임 설정 갱신 핸들러(`update_runtime_config`)에 `StrategyPolicy.ENABLE_AI_DIRECT_ENTRY` 및 `StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA` 실시간 인메모리 주입 로직 추가.
  - `src/gemini_analyzer.py`:
    - `entry_cache_ttl`: 하한 클램프를 540초에서 60초로 완화하고 기본값을 600초로 설정하여 유연한 캐시 단축 지원.
    - `rank_cache_ttl`: 하한 클램프를 1800초에서 300초로 완화하고 기본값을 1800초로 최적화.
  - `src/dashboard_server.py`:
    - 공통 설정 모달에 `🤖 AI 자율권 & 캐시` 탭(`cfg-tab-ai`, `cfg-panel-ai`) 신설 및 4대 설정 폼 연동.
    - 변경 즉시 `.env`에 영구 저장되고 빗썸·업비트 활성 봇에 무중단 실시간 반영(`Hot-Reload`).
  - `.env`:
    - `ENABLE_AI_DIRECT_ENTRY=true`, `AI_DIRECT_ENTRY_MIN_ALPHA=55`, `GEMINI_ENTRY_CACHE_SEC=600`, `GEMINI_RANK_CACHE_SEC=1800` 영구 반영.
  - `tests/test_runtime_config_manager.py`:
    - 스키마 커버리지 및 AI 설정 핫 리로드 단위 테스트 추가 및 100% 통과 검증.

## v9.15 (2026-09-25)

- **적극적 매매 전환 및 볼린저 밴드·전고점 마진·자율 매수 기준 전면 완화**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.PCT_B_MAX`: 기존 0.65에서 **0.80**으로 상향.
    - `StrategyPolicy.PCT_B_MAX_RISK_OFF`: 기존 0.68에서 **0.85**로 상향.
    - `is_rs_leader` 특례: BTC 대비 상대강도가 우수한 독자 주도주는 %B를 최대 **0.90**까지 허용하여 강력한 상승 랠리 코인을 기계적 하드 차단 없이 즉시 포착.
    - `StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH`: 직전 12봉 최고점 대비 최소 눌림 거리 요구치를 0.8%에서 **0.3%**(`0.003`)로 완화하고, RS 주도주 또는 알파 55점 이상 우량 코인은 전고점 턱밑 돌파 시점(0.0%~0.3%)에서도 즉시 진입을 허용.
    - `StrategyPolicy.LOCAL_AUTONOMOUS_BUY_MIN_ALPHA`: 기존 60점에서 **55점**으로 완화하여 55~59점 구간의 우량 종목(ONDO, BLAST, WAXP 등)을 AI 호출 대기 없이 즉시 100% 정상 비중으로 자율 매수.
    - `StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA`: 기존 60점에서 **55점**으로 완화.
    - `StrategyPolicy.ALPHA_BUY_THRESHOLD`: 기존 60점에서 **55점**으로 완화.
    - `StrategyPolicy.ALPHA_BUY_THRESHOLD_NORMAL`: 55점, `ALPHA_BUY_THRESHOLD_BULL`: 55점, `ALPHA_BUY_THRESHOLD_RISK_OFF`: 60점으로 완화.
    - `StrategyPolicy.RSI_MAX_NORMAL` / `RSI_MAX_RISK_OFF`: 기존 68.0에서 **72.0**으로 상향.
    - `StrategyPolicy.RS_LEADER_ALPHA_THRESHOLD_RISK_OFF`: 기존 55점에서 **50점**으로 완화.
  - `src/market_screener.py`:
    - `is_momentum_leader` 판정 조건: 당일 변동률 `+2.0%` 이상 및 상대강도(RS) `+1.0%` 이상으로 완화하여 상승 탄력이 붙은 알트코인을 `MOMENTUM_BREAKOUT` 경로로 조기 편입.
    - 초입 우대 가중치 구간을 `+1.0% ~ +6.0%`로 확대.
  - `src/gemini_analyzer.py`:
    - AI 매수 분석 프롬프트의 볼린저 밴드 기준을 `%B <= 0.85 (약세장 RISK_OFF 시 %B <= 0.80)`로 완화하고, 지침 문구를 상투 추격 방지와 적극적 추세 돌파 BUY 승인 병행으로 개선.
    - 로컬 과열 가드레일: 일반 RSI 한도 72.0, %B 한도 0.85~0.88, MA20 이격도 한도 103.5%~104.5%로 상향하여 AI의 BUY 판정이 임의로 HOLD 전환되는 결함 해소.
  - `tests/`:
    - `test_strategy_policy_ssot.py`, `test_trade_improvement_guards.py`, `test_local_autonomous_buy.py`, `test_gemini_call_reduction.py`, `test_gemini_prompt_contract.py`, `test_relative_strength.py`, `test_market_screener.py` 전 단위 테스트 52개 100% PASS 확인.
  - `docs/project-design/`:
    - `PROJECT_DESIGN.md` 및 `docs/project-design/strategy-and-risk.md`에 완화된 적극 매매 정책 명시.

## v9.14 (2026-09-25)

- **모멘텀 돌파(MOMENTUM_BREAKOUT) 진입 비중 상향 (25% ➜ 50%) 및 동적 제어**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.MOMENTUM_BREAKOUT_ALLOC_RATIO`: 기존 0.25에서 **0.50 (50%)**으로 전격 상향. 1슬롯 예산(약 24만원 기준) 투입 금액을 약 6만원에서 **약 12만원**으로 2배 확대하여 급등 돌파 성공 시의 실질적 이익 극대화.
    - `StrategyPolicy.MOMENTUM_EXTENDED_ALLOC_RATIO`: 기존 0.15에서 **0.30 (30%)**으로 비례 상향.
    - `get_momentum_breakout_alloc_ratio()`, `get_momentum_extended_alloc_ratio()` 신설: 환경변수 `MOMENTUM_BREAKOUT_ALLOC_RATIO` 및 `MOMENTUM_EXTENDED_ALLOC_RATIO`를 통한 동적 오버라이드 지원.
  - `src/trading_runtime.py`:
    - 동적 getter 연동 및 주문 근거 라벨을 `[⚡모멘텀 돌파]`로 명확화.
  - `tests/test_strategy_policy_ssot.py`:
    - 모멘텀 돌파 비중(50%/30%) 및 환경변수 오버라이드 단위 테스트 추가 (19/19 PASS).
  - `docs/project-design/strategy-and-risk.md`:
    - 모멘텀 돌파 비중 현실화 정책 문서화.
- **Gemini API 구글 콘솔(Google AI Studio) RPD 기준 대시보드 표시 정밀화**:
  - `dashboard/src/app.js`:
    - 구글 콘솔의 RPD(Requests Per Day) 집계 기준에 맞춰 성공한 유효 호출량(`api_success`)을 대시보드 메인 쿼터 사용량의 주 지표로 표기(`성공 / 한도 (성공, 총 N회)`).
    - 모델별 상세 목록에서도 성공 건수(`modelSuccess`)를 주 지표로 소진율(%)을 산출하고, 503/타임아웃 등 실패 시도(`modelErrors`)를 별도 병기하여 구글 콘솔 화면과의 1:1 대조 정밀성 확보.
  - `dashboard/index.html`:
    - 빗썸 및 업비트 Gemini AI 카드의 사용량 라벨을 `일일 유효 사용량 (구글 콘솔 RPD)`로 명확화.
  - `docs/project-design/operations-and-observability.md`:
    - 구글 콘솔 RPD(성공 유효 호출)와 봇 내부 안전 시도량(총 HTTP 시도)의 대시보드 표기 기준 동기화 명시.

## v9.13 (2026-09-24)

- **고점 추격 매수 차단, 손익비 정상화(대탐소실) 및 실시간 틱 휩쏘 방어 완충**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH`: 직전 12봉(60분) 최고점 대비 최소 0.8% 이상 눌림 검증 게이트 신설. 0.0%~0.8% 전고점 턱밑 저항선 꼭대기에서의 뇌동 추격 매수(FOMO)를 원천 차단.
    - 볼린저 밴드 과열 상한 축소: `PCT_B_MAX`(0.72 -> 0.65), `PCT_B_MAX_RISK_OFF`(0.80 -> 0.68)로 상단 과열권 진입을 배제하고 중심선(EMA20) 지지/하단 반등에서만 진입하도록 강제.
    - `StrategyPolicy.STOP_LOSS_PCT`: 기본 손절선을 -2.2%에서 **-1.8%**로 축소하여 눌림목 바닥 지지 이탈 시 손실을 최소화.
    - `StrategyPolicy.PARTIAL_TP_1_PCT`: 1차 익절을 +3.5%에서 **+4.0%**(수량 40% 실현)로 상향하고, 잔여 60% 물량으로 2차(+8.0%) 및 트레일링(+3.5% 개시) 추세 추종을 극대화하여 손익비(Risk/Reward)를 1:2.2 이상으로 대폭 개선.
    - `StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF`: 약세장 알트 단타 기준을 60점에서 **65점**으로 엄선.
    - `StrategyPolicy.MOMENTUM_BREAKOUT_VOLUME_RATIO_MIN`: 1.1에서 **1.15**로 상향하여 거래량 없는 가짜 돌파(Bull Trap) 방어 강화.
    - `signal_5m`, `checklist_details`, `pullback_passed`에 `not_near_recent_high` 검증 결합.
  - `src/realtime_engine.py`:
    - `RealtimeEngine._sl_first_hit_time`: 알트코인 호가창 순간 긁힘(Spike)에 의한 0.05초 바닥 털림을 방어하기 위해 3초 하회 지속(`hit_duration >= 3.0초`) 또는 5회 이상 틱 누적 검증 완충 장치 구현. 반등 시 즉시 리셋.
  - `tests/test_strategy_policy_ssot.py`:
    - %B 상한(0.65/0.68) 및 전고점 안전 마진 정책 검증 동기화 완료 (18/18 PASS).
  - `docs/project-design/strategy-and-risk.md`:
    - 전고점 저항선 안전 마진 및 손익비 정상화 정책 문서 갱신.

## v9.12 (2026-09-24)

- **적극적 매수 공격성 복원 및 매매 기회 극대화 (소극적 매매 방지)**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.LOCAL_AUTONOMOUS_BUY_MIN_ALPHA`: 70점에서 시스템 공식 매수 기준선인 **60점**으로 전격 하향 조정. 퀀트 신호(`allow_buy=True`)가 뜬 모든 우량 종목이 AI 순번이나 쿼터 제한에 구애받지 않고 100% 매수 집행되도록 보장.
    - `StrategyPolicy.LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO`: 0.80에서 **1.00**(정규 100% 비중)으로 정상화하여 비중 축소 없이 정상 규모로 공격적 진입.
    - `StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA`: 65점에서 **60점**으로 조정하여 로컬 관망 종목 중 60점 이상 유망 종목의 AI 역발상 저점 매수 기회 확대.
  - `src/trading_runtime.py`:
    - `max_ai_candidates`: 2개 하드코딩 클램프(`min(2, ...)`)를 해제하고 `max(1, min(4, default_max_ai))`로 유연화하여, 한 사이클에 여러 종목이 동시 돌파할 때 최대 3~4개까지 AI가 심층 분석하고 직접 승인하도록 지원.
    - `TradingCycleEngine.process_entry_gating`: 자율 매수 기본 fallback 임계치(60점) 및 진입 비중(1.00) 동기화.
  - `tests/test_local_autonomous_buy.py`:
    - 기본 최소 알파 60점 및 100% 비중 반영, 65점/75점 자율 매수 정상 발동, 55점 미만 HOLD 관망 검증 단위 테스트 갱신 및 100% 통과.
  - `tests/test_gemini_call_reduction.py`:
    - `AI_DIRECT_ENTRY_MIN_ALPHA` 기본값 60점 검증 동기화 완료.
  - `docs/project-design/strategy-and-risk.md`:
    - 적극적 매수 보장 정책 및 파라미터 문서 동기화.

## v9.11 (2026-09-24)

- **Gemini 모델 쿨다운 중복 등록 및 반복 경고 로깅 억제**:
  - `src/ai_provider.py`:
    - `set_model_cooldown`: 이미 유효한 쿨다운이 활성화되어 있고 동일한 사유이거나, 더 긴 한도 도달 쿨다운이 걸려 있는 경우 중복 등록 및 `logger.warning` 출력을 스킵하도록 개선.
    - `can_call_model_safety`: 업비트/빗썸 일일 쿼터(RPD) 한도 도달 검증 시 이미 쿨다운 상태(`is_cooling`)이고 한도 도달 사유(`is_quota_guard_cooldown`)인 경우 중복 `set_model_cooldown` 호출을 방지하고 즉시 차단(False 반환).
  - `tests/test_gemini_model_cooldown.py`:
    - `test_duplicate_cooldown_registration_suppresses_redundant_logging` 단위 테스트 추가: 중복 쿨다운 호출 시 경고 로그가 1회만 발생하고 추가 로깅이 안전하게 억제되는지 검증 완료.
  - `docs/project-design/strategy-and-risk.md`:
    - 모델 쿨다운 중복 등록 및 반복 경고 로깅 억제 정책 문서 동기화.

## v9.10 (2026-09-24)

- **로컬 퀀트 고알파 자율 매수(Local Autonomous Buy·옵션 B) 경로 신설**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy`에 `LOCAL_AUTONOMOUS_BUY_ENABLED: bool = True`, `LOCAL_AUTONOMOUS_BUY_MIN_ALPHA: int = 70`, `LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO: float = 0.80` 추가.
    - 환경변수 제어 헬퍼: `is_local_autonomous_buy_enabled()`, `get_local_autonomous_buy_min_alpha()`, `get_local_autonomous_buy_alloc_ratio()` 제공.
  - `src/trading_runtime.py`:
    - `TradingCycleEngine.process_entry_gating`: 24시간 쿼터 페이싱으로 인해 사이클당 AI 분석 상한(1~2개)에 들지 못했거나 일일 AI 쿼터가 소진된 경우(`allow_ai=False`), 로컬 퀀트 룰이 매수를 승인(`selected_entry['allow_buy']=True`)하고 알파 점수가 70점 이상이면 AI 승인 없이 즉시 매수를 집행하는 자율 매수 분기 추가.
    - 진입 사유: `[로컬 퀀트 고알파 자율 매수·AI예산보존] (알파:{local_alpha_score}점) ...`
    - 진입 비중: AI 미검증 감안 기본 비중의 80%(`LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO`)로 안전 진입.
    - `pre_qualification_passed` 변수 정의 복구: 캔들·매크로·RSI·1H 대세 추세 정합성 보장.
  - `tests/test_local_autonomous_buy.py`:
    - 환경변수 오버라이드, AI 예산 부재 시 고알파(75점) 자율 매수 발동, 알파 기준 미달(65점) 시 HOLD 관망, 정책 비활성화 시 HOLD 관망 검증 단위 테스트 4종 추가 및 100% 통과.
  - `docs/project-design/strategy-and-risk.md`:
    - 로컬 퀀트 고알파 자율 매수 설계 정책 문서 갱신.

## v9.09 (2026-09-24)

- **Gemini AI API 호출량 폭증 방어 및 1·2단계 안정화·예산 페이싱 구현**:
  - `src/gemini_telemetry.py` & `src/ai_provider.py`:
    - **24시간 쿼터 페이싱(Pacing) 동적 토큰 제어기**: PT 자정 리셋 시점까지 남은 시간과 잔여 쿼터를 실시간 계산하여 사이클당 허용량을 동적으로 조절하는 `get_pacing_budget()` 구현 (여유 시 2개, 부족 시 1개, 고갈 시 0개 로컬 전용).
  - `src/gemini_analyzer.py`:
    - **실패 응답 네거티브 캐싱 (Negative Caching - 300초)**: 구글 서버 503/Timeout 등으로 실패(fail-closed) 시, 해당 결과를 300초(5분, 1개 사이클) 동안 캐싱하여 동일 사이클 내 반복 호출 폭풍 차단.
    - `evaluate_holding_position` 및 `rank_candidate_markets`에도 예외 발생 시 300초 네거티브 캐시를 적용하여 에러 시 재호출 낭비 방지.
    - **스크리너 AI 랭킹 캐시 유연화 (TTL 60분 / 40% 완화)**: 스크리너 캐시 기본값을 1,800초에서 **3,600초(60분)**로 확대하고, 개별 종목 점수 캐시 재사용 비율을 60%에서 **40%**(8개 중 4개 이상 유효 시 API 생략 및 캐시 점수 합성)로 완화하여 스크리너 단계의 Gemini 호출 횟수를 70% 이상 절감.
    - **보유 포지션 평가 LOSS_ALERT 간격 정상화 (300초)**: 손익 -2% 이하(`LOSS_ALERT`) 재평가 간격을 기존 60초에서 **300초(5분)**로 상향하여, 로컬 손절/트레일링 스탑에 1차 안전을 위임하고 동일 사이클 내 불필요한 반복 AI 호출 낭비를 방지.
  - `src/ai_provider.py`:
    - **서버 에러(500/502/503/504) 및 타임아웃 단기 모델 쿨다운(120초)**: 구글 서버 장애 시 120초간 해당 모델 쿨다운을 부여하여, 한 사이클 내 10개 종목 전체가 503을 맞으며 차순위 모델로 연쇄 폴백(호출수 2배 가속)하는 현상 원천 차단.
  - `src/strategy_engine.py`:
    - `StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA` 상수(기본 65점) 및 `get_ai_direct_entry_min_alpha()` 헬퍼 추가.
  - `src/trading_runtime.py`:
    - 관망 종목의 AI Direct Entry 품질 게이트 기준을 기존 50점에서 **65점**으로 상향하여 무의미한 관망 종목에 대한 AI 호출 60% 이상 절감.
    - `EntryGatingResult` 조기 반환(`should_continue=True`) 시 `called_ai` 플래그 누락 버그 수정: AI가 HOLD/PAUSE를 반환하더라도 `ai_budget_remaining`이 정상 차감되도록 보장하여, 사이클당 신규 AI 분석 상한(기본 2개)이 엄격히 준수되도록 수정.
    - 24시간 쿼터 페이싱 예산(`pacing_budget`)을 실시간 반영하여 시간대별 가용량에 맞게 사이클당 후보 수를 동적 제어.
    - `MAX_AI_CALLS_PER_CYCLE` 환경변수 호환 지원.
  - `tests/test_gemini_call_reduction.py`:
    - 네거티브 캐싱 재호출 방지, 503/Timeout 쿨다운 등록, 최소 알파 기준(65점), called_ai 플래그 보존, 24시간 페이싱 예산 계산, 스크리너 40% 캐시 합성, LOSS_ALERT 300초 TTL 등 7개 신규 단위 테스트 추가 및 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`:
    - Gemini 호출량 절감, 네거티브 캐싱 및 페이싱 제어 설계 정책 문서 동기화.

## v9.08 (2026-09-23)

- **개미털기(SHAKEOUT_SWEEP) 유동성 스윕 역매수 및 휩쏘 방어·스마트 재진입 구현**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy`에 `SHAKEOUT_SWEEP` 전용 파라미터 신설 (`SHAKEOUT_SWEEP_ENABLED`, `SHAKEOUT_SWEEP_LOOKBACK_BARS: 12`, `SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO: 0.50`, `SHAKEOUT_SWEEP_MAX_UPPER_SHADOW_RATIO: 0.25`, `SHAKEOUT_SWEEP_VOLUME_RATIO_MIN: 1.3`, `SHAKEOUT_SWEEP_RECLAIM_BUFFER_RATIO: 1.001`, `SHAKEOUT_SWEEP_ALLOC_RATIO: 0.70`, `SHAKEOUT_SWEEP_TARGET_PCT: 0.040`, `SHAKEOUT_SWEEP_TIME_STOP_SECONDS: 2700`).
    - `evaluate_shakeout_sweep_setup()` 구현: 전저점 스윕(스탑 헌팅) 이탈 여부, 종가 전저점 재탈환(Reclaim), 아랫꼬리 50% 이상, 윗꼬리 25% 이하, 거래량 1.3배 이상 폭증, RSI 30.0 이상, %B 0.10 이상 정량 검증.
    - `evaluate_entry_rules()` 연동: `entry_type="SHAKEOUT_SWEEP"` 경로 지원 및 스윕 저점 기준 초타이트 손절가(-1.0%~-2.0%) 및 목표가(+4.0% 이상, 손익비 1:2.0 이상) 산출.
    - `get_shakeout_sweep_alpha_threshold()`: 레짐별 알파 기준(BULL 50점, NORMAL 55점, RISK_OFF 60점, 심야 +5점) SSOT 함수 제공.
  - `src/market_screener.py`:
    - 스크리너에서 당일 변동률 -5.0% ~ +0.5% 내외에서 급락 후 반등 셋업을 보이는 유망 알트코인을 탐지하여 `candidate_type="SHAKEOUT_SWEEP"`으로 분류 및 사이클 우선 배정.
  - `src/order_safety/cooldown.py`:
    - `CooldownManager.check_reentry_allowed()`에 `allow_shakeout_reclaim` 옵션 추가: 손절 1회 후 쿨다운 중이더라도 현재가가 직전 손절가 이상으로 복귀하여 스윕 신호가 확인되면 쿨다운을 유예하고 즉시 본전 회복 재진입 허용 (당일 손절 2회 누적 시에는 일일 한도 엄격 차단 유지).
  - `src/trading_runtime.py`:
    - `SHAKEOUT_SWEEP` 진입 타입 처리: 비중(70% 캡), 45분 타임스탑, 대시보드 상태 표시에 `SHAKEOUT_SWEEP` 경로 정보 노출.
    - `is_in_cooldown` Mock 객체 및 튜플 언패킹 방어 코드 적용.
  - `src/gemini_analyzer.py` & `src/ai_provider.py`:
    - Gemini AI 매수 분석 시스템 프롬프트 및 정책 지침에 `SHAKEOUT_SWEEP` 경로 규정 동기화.
  - `tests/test_shakeout_sweep.py`:
    - 스윕 캔들 통과, 장대 음봉(떨어지는 칼날) 차단, BTC CRASH 차단, 스마트 재진입 쿨다운 바이패스 단위 테스트 작성 및 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`:
    - 개미털기 유동성 스윕 역매수 및 스마트 재진입 설계 정책 문서 갱신.

## v9.07 (2026-09-23)

- **강세장(BULL_TREND) 손익비 정상화 및 알트코인 휩쏘(Whipsaw) 조기 손절 방지 체계 개편**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.BULL_STOP_LOSS_PCT`: `0.020` (-2.0%) $\rightarrow$ `0.035` (-3.5%)로 완화하여 강세장 특유의 일시적 -2~3% 눌림목(롱 스퀴즈) 조기 털림 방지.
    - `StrategyPolicy.BULL_PARTIAL_TP_1_PCT`: `0.030` (+3.0%) $\rightarrow$ `0.050` (+5.0%)로 상향.
    - `StrategyPolicy.BULL_PARTIAL_TP_2_PCT`: `0.060` (+6.0%) $\rightarrow$ `0.100` (+10.0%)로 상향하여 대세 상승 추세 수익 극대화.
    - `StrategyPolicy.BULL_TRAILING_START_PCT`: `0.030` (+3.0%) $\rightarrow$ `0.050` (+5.0%), `StrategyPolicy.BULL_TRAILING_DROP_PCT`: `0.015` $\rightarrow$ `0.025` (2.5%)로 버퍼 확장.
    - `StrategyPolicy.BULL_TIME_STOP_SECONDS`: 7,200초 (2시간) $\rightarrow$ `14,400초` (4시간), `StrategyPolicy.BULL_TIME_STOP_MAX_HOLD_SECONDS`: 10,800초 $\rightarrow$ `21,600초` (6시간)로 연장.
    - `StrategyPolicy.AUTO_BREAKEVEN_TRIGGER_PCT`: `0.018` (+1.8%) $\rightarrow$ `0.030` (+3.0%)로 상향하여 미세한 잔파동에 본전 스탑이 켜져 조기 청산되는 현상 원천 차단.
  - `src/risk_manager.py`:
    - `TrailingStopTracker.check_position`: `is_bull` 레짐 트레일링 드롭 계산 시 하드코딩된 `0.015` 대신 `StrategyPolicy.BULL_TRAILING_DROP_PCT`(2.5%)를 직접 참조하도록 수정하여 SSOT 단일 기준 준수.
  - `src/realtime_engine.py`:
    - 실시간 0.1초 웹소켓 손절 감시에서 `is_bull_regime` 시 급락 즉시 손절 기준(`severe_drop_threshold`)을 기존 0.965에서 `0.950`(-5.0%)으로 동기화하여 2회 틱 휩쏘 방어 로직 정상 작동 보장.
  - `src/market_screener.py`:
    - `BULL_TREND` 레짐에서 비트코인 대비 상대강도(RS)가 -1.0% 이상 뒤처지는 역행 약세 알트코인에 감점(-25점)을 적용하여 상승장 주도주 위주로 후보 선별.
  - `tests/test_strategy_policy_ssot.py`, `tests/test_bull_trend_strategy.py`:
    - 신규 BULL_TREND 파라미터 및 손익비(1.42~2.85), 타임스탑 봉 수(48봉/72봉), 트레일링 2.5% 동작 단위 테스트 갱신 및 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`:
    - 강세장 손익비 정상화 및 휩쏘 방어 설계 문서 반영.

## v9.06 (2026-09-23)

- **Gemini AI 일일 쿼터(RPD) 안전 가드 임계치 95% 상향 및 쿨다운 자동 복구 개선**:
  - `src/gemini_telemetry.py`:
    - `can_call_model`: 모델별 평시 안전 임계치를 기존 85%(Flash-Lite 425회)에서 `95%`(Flash-Lite 475회, 일반 Flash 19회)로 상향. 긴급 탈출(`for_emergency_exit=True`)은 `98%`(Flash-Lite 490회, 일반 Flash 20회)로 보장.
    - `can_make_api_call`: 일일 총 HTTP 호출 시도량 기준 가드를 기존 850회(85%)에서 `950회`(95%)로 상향하여, 단체 가드로 인한 가용 모델(3.1 Flash-Lite 등)의 조기 차단 방지. 긴급 탈출은 `980회`(98%)까지 허용.
  - `src/ai_provider.py`:
    - `_COOLDOWN_REASONS_BY_EXCHANGE` 추가: 쿨다운 등록 사유를 거래소별로 정밀 추적.
    - `can_call_model_safety`: 빗썸 쿼터 안전선을 95%로 상향하고, 사전 임계치 검사("한도 도달")로 걸렸던 쿨다운에 대해 잔여 쿼터 확인 시 자동 해제(`clear_model_cooldown`) 로직 구현. 외부 HTTP 429 에러 쿨다운은 안전하게 보존.
  - `src/gemini_analyzer.py`:
    - `get_candidate_models` 주석 및 독스트링을 95% 안전선(Flash-Lite 475회 / Flash 19회)으로 동기화.
  - `tests/test_gemini_quota_guard.py`, `tests/test_gemini_pt_rollover.py`, `tests/test_gemini_model_cooldown.py`:
    - 95% 임계치 및 비상 탈출 한도 단위 테스트 갱신 및 36개 관련 테스트 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`, `docs/project-design/operations-and-observability.md`:
    - 일일 쿼터 가드 정책 및 텔레메트리 관측성 설계 문서 동반 갱신.

## v9.05 (2026-09-22)

- **약세장(RISK_OFF) 레짐 알트코인 단타 적극 매수 완화 및 가용 헤드룸 사전 클램핑 구현**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.REGIME_MAX_EXPOSURE["RISK_OFF"]`: 기존 `0.20`(20%)에서 `0.50`(50%)로 상향하여 조정/약세장에서도 최대 50%까지 코인 보유 허용.
    - 환경변수 `REGIME_RISK_OFF_MAX_EXPOSURE`를 통한 동적 오버라이드 지원 (`get_regime_max_exposure`).
    - `StrategyPolicy.RISK_OFF_MAX_ALT_ALLOC_PCT`: 기존 `0.06`(6%)에서 `0.12`(12%)로 상향 (`get_risk_off_max_alt_alloc_pct`).
    - `StrategyPolicy.RISK_OFF_MAX_ALT_BUDGET_KRW`: 기존 75,000원에서 200,000원으로 상향 (`get_risk_off_max_alt_budget_krw`).
    - `REGIME_SWING_CAP["RISK_OFF"]`: `0` 유지 (약세장에서는 단타만 집중 운용).
  - `src/trading_runtime.py`:
    - `trade_budget` 산정 시 `StrategyPolicy` 헬퍼 메서드 및 환경변수와 완벽 연동.
    - 레짐별 총 투자 비중 상한에 따른 남은 가용 헤드룸(`max_headroom_order`) 사전 계산 및 자동 클램핑 로직 구현.
    - 한도에 미세하게 걸쳐 주문이 전면 차단되던 구조적 문제를 해결하고, 남은 헤드룸 범위 내에서 안전하게 부분 매수 집행.
  - `tests/test_dynamic_slots.py`:
    - 상향된 50% 익스포저 한도, 단타 연속 매수 허용, 3번째 한도 초과 차단 및 환경변수 오버라이드 단위 테스트 갱신/추가 완료 (전원 통과).
  - `docs/project-design/strategy-and-risk.md`:
    - `RISK_OFF` 알트코인 단타 적극 매수 정책 및 한도, 헤드룸 사전 클램핑 설계 명세 반영.

- **수익 반납 및 손실 전환 방지를 위한 메이저 스윙 분할익절 현실화 및 전 전략 자동 본전 보장(Auto Break-Even) 스탑 구현**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy`에 메이저 전용 스윙 파라미터 신규 정의: `SWING_MAJOR_PARTIAL_TP_1_PCT=0.025` (+2.5%, 40%), `SWING_MAJOR_PARTIAL_TP_2_PCT=0.050` (+5.0%, 30%), `SWING_MAJOR_TRAILING_START_PCT=0.025` (+2.5%), `SWING_MAJOR_TRAILING_DROP_PCT=0.012` (1.2% 반락 시 시장가 청산), `SWING_MAJOR_BREAKEVEN_STOP_PCT=0.005` (+0.5% 마진).
    - 전 전략 공통 자동 본전 보장 파라미터 정의: `AUTO_BREAKEVEN_TRIGGER_PCT=0.018` (+1.8% 고점 도달 시 활성화), `AUTO_BREAKEVEN_STOP_PCT=0.003` (+0.3% 수수료 보장).
  - `src/risk_manager.py`:
    - `TrailingStopTracker`: 포지션 진입가 초과 시 상시 최고가(`self.peaks`) 갱신 체계 구축.
    - 고점 수익률 `+1.8%` 도달 시 `auto_breakeven_active`를 영속 활성화하여 분할익절 완료 전이라도 손절선을 평단가 위로 강제 락인.
    - `is_breakeven_active(market, avg_buy_price)` 개선: 1차 분할익절 체결 또는 +1.8% 고점 도달 시 모두 `True` 반환.
    - `check_position()`에서 `is_swing and is_major` 분기 적용하여 BTC/ETH/SOL이 비현실적인 +8%를 기다리지 않고 +2.5%에서 선제 익절 및 트레일링하도록 개편.
  - `src/realtime_engine.py`, `src/trading_runtime.py`:
    - 실시간 0.1초 틱 및 5분 주기 평가 시 `is_breakeven_active`와 연동하여 메이저 스윙 `+0.5%`, 알트 스윙 `+1.5%`, 일반 단타 `+0.3%` 이상으로 손절선 하한선 보장.
    - 메이저 스윙 1차/2차 분할익절 문구 및 로그를 실제 기준(+2.5%/+5.0%)에 맞게 정밀 표기.
  - `tests/test_swing_major_and_breakeven.py`, `tests/test_swing_strategy.py`:
    - 어제 발생한 ETH(+2.11% 도달 후 급락) 시나리오 완벽 방어 검증, SOL 메이저 스윙 분할익절, 비트코인 1.2% 트레일링 청산, 재시작 복원, 알트 스윙 독립성 단위 테스트 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`:
    - 메이저 스윙 분할익절 및 자동 본전 보장 스탑 설계 정책 명세화 완료.

## v9.03 (2026-09-22)

- **사이클당 최대 분석 종목 수(`MAX_CYCLE_MARKETS`) 대시보드 웹 UI 연동 및 빗썸/업비트 공통 핫리로드 구축**:
  - `src/runtime_config.py`:
    - `COMMON_CONFIG_SCHEMA`에 `MAX_CYCLE_MARKETS` (정수형, 기본값 10개, 0=제한없음, 범위 0~30개) 필드 신규 등록 및 유효성 검증 체계 구현.
  - `src/dashboard_server.py`:
    - 대시보드 `⚙️ 공통 설정` 모달의 `🔍 스크리닝 & 전략` 탭에 `cfg_MAX_CYCLE_MARKETS` 입력 폼 추가.
    - [💾 저장 및 즉시 적용] 클릭 시 `.env` 영구 저장 및 활성 봇 코어(17979/17980) 핫리로드 무중단 반영 지원.
  - `src/trading_runtime.py`:
    - 빗썸과 업비트 공통으로 사이클당 타겟 마켓 상한 로직(`cap_cycle_target_markets`) 확장.
    - 거래소 전용 환경변수(`BITHUMB_MAX_CYCLE_MARKETS`, `UPBIT_MAX_CYCLE_MARKETS`) 우선순위 및 공통 `MAX_CYCLE_MARKETS` 연동.
    - 캡핑 시 현재 보유 종목(`held_markets`)을 최우선 보장하여 포지션 보호 완벽 유지.
  - `.env`, `.env.sample`, `.env.upbit`:
    - 공통 `.env` 및 샘플에 `MAX_CYCLE_MARKETS=10` 적용, `.env.upbit`는 주석화하여 공통 설정 자동 상속 지원.
  - `tests/test_runtime_config_manager.py`, `tests/test_trading_runtime.py`:
    - 스키마 커버리지, 정규화/유효성 검사 및 빗썸/업비트 캡핑 동작 단위 테스트 추가 및 전원 통과 검증.
  - `docs/project-design/strategy-and-risk.md`:
    - 사이클당 최대 분석 종목 수 상한 캡 및 대시보드 핫리로드 정책 명세화.

## v9.02 (2026-09-21)

- **상승장 매수 지정가 미체결 취소 방지를 위한 스마트 오더 체결(Smart Order Placement) 적극성 상향**:
  - `src/trading_runtime.py`:
    - 상승장에서 가격이 급등할 때 매수 호가 내림(`floor`) 지정가가 체결되지 못하고 3분 타임아웃(`clean_stale_orders`)으로 취소되는 결함을 해결.
    - 스마트 테이커 발동 조건 완화: 고알파(`alpha_score >= 65`), 모멘텀 돌파(`MOMENTUM_BREAKOUT`), 신규상장(`NEW_LISTING`) 포함.
    - 호가 스프레드 허용폭을 기존 0.20%에서 **0.50%**로, 최우선 매도호가 한도를 현재가 대비 **0.50% 이내**로 현실화.
    - 최우선 매도호가(Ask 1) 제출 시 `adjust_price_to_tick(side="bid", mode="round")`을 적용하여 불필요한 매수호가 내림 방지 및 즉시 체결 유도.
- **업비트 5분 사이클 분석 종목 수 상한 해제 (빗썸과 동일화)**:
  - `src/main_upbit.py`, `src/trading_runtime.py`, `.env.upbit`:
    - 기존 업비트 전용 `UPBIT_MAX_CYCLE_MARKETS=6` 하드 캡을 기본값 `0`(제한 없음, `None`)으로 전환하여, 빗썸과 동일하게 스크리너가 추출한 전 종목(약 18~20개)을 5분마다 전수 분석하도록 개편.
    - 런타임 환경 변수(`UPBIT_MAX_CYCLE_MARKETS`) 변경 시 다음 사이클에 즉시 동적 반영 지원.
  - `tests/test_smart_taker_and_cycle_cap.py`:
    - 스마트 테이커 발동 조건, 모멘텀 돌파, 스프레드 과대 폴백, 업비트 마켓 상한 해제 동작 단위 테스트 작성 및 전원 통과 검증.
- `docs/project-design/strategy-and-risk.md`:
  - 스마트 오더 체결 적극성 정책 및 업비트 분석 종목 수 상한 해제 설계 문서화 완료.

## v9.01 (2026-09-21)

- **시장 국면(Regime) 연동 동적 유동 슬롯(Dynamic Slots) 및 자본 노출도(Exposure) 중심 포트폴리오 관리 시스템 구축**:
  - `src/strategy_engine.py`:
    - `StrategyPolicy.DYNAMIC_SLOTS_ENABLED` (기본 활성, 환경변수/대시보드 제어), `DYNAMIC_SLOT_SAFETY_MAX_POSITIONS` (물리적 안전 상한선 8개) 정책 상수 신설.
    - `REGIME_MAX_EXPOSURE`: 강세장(`BULL_TREND`: 85%), 횡보/일반(`NORMAL`: 55%), 약세장(`RISK_OFF`: 20%), 급락장(`CRASH`: 0%) 차등 배분.
    - `REGIME_SWING_CAP`: 강세장 무제한(최대 8개 내 자율 확장), 횡보장 1개 캡, 약세/급락장 0개(스윙 차단) 정의.
    - 레짐별 정책 조회 헬퍼 메서드(`get_regime_max_exposure`, `get_regime_swing_cap`) 구현.
  - `src/risk_controls.py`:
    - `RiskGuard`: `dynamic_slots_enabled`, `dynamic_safety_max_positions`, `current_regime` 속성 및 `set_current_regime` 메서드 추가.
    - `validate_buy`: 동적 모드 활성화 시 고정 칸막이(`max_swing_positions`, `max_scalp_positions`) 대신 [물리적 안전 상한선(8개)] + [레짐별 스윙 캡] + [레짐별 총 익스포저 상한선]을 종합 판정하여 슬롯 인위적 병목을 완전 해소.
    - 기존 고정 슬롯 모드(`dynamic_slots_enabled=False`)와의 100% 하위 호환성 유지.
  - `src/trading_orchestrator.py`:
    - 스윙 후보 스크리닝(`scan_swing_markets`): 기존 무조건 `top_count=1` 고정 호출에서 탈피하여, 동적 모드 및 강세장(`BULL_TREND`) 시 상위 3개까지 유망 스윙 후보를 수집해 복수 진입 파이프라인으로 연결.
  - `src/trading_runtime.py`:
    - 사이클마다 확정된 `btc_regime`을 `ctx.risk_guard.set_current_regime(btc_regime)`에 즉시 전달하여 실시간 리스크 가드 동기화.
  - `src/runtime_config.py`, `src/bot_controller.py`, `src/dashboard_server.py`:
    - 대시보드 포트폴리오 탭에서 혼란을 유발하던 수동 슬롯 입력 필드(`단타/스윙/신규상장 예약 슬롯 수`, `총 동시 보유 수`) 및 자동 합산/로컬스토리지 보존 자바스크립트 로직을 전면 제거.
    - 대신 직관적이고 현대적인 **[스마트 동적 슬롯 시스템 가동 중] 상태 안내 카드**(레짐별 노출도·스윙 운용·안전 상한 8개 표시)로 교체하여 사용자 인지 부하를 최소화하고, 자본 익스포저 핵심 설정에만 집중하도록 UI를 대폭 단순화.
    - 런타임 핫 리로드(Hot-Reload) 연동 유지.
  - `tests/test_dynamic_slots.py`:
    - 강세장 복수 스윙 연속 승인, 횡보장 스윙 1개 캡 및 단타 허용, 약세장 스윙 차단 및 20% 노출도 캡, 물리적 상한선 8개 차단, 기존 고정 모드 호환성 등 8개 단위 테스트 작성 및 전원 통과 검증 완료.

## v9.00 (2026-09-18)

- **주문 수량 정밀도 내림(ROUND_DOWN) 보정 및 잔고 부족(`insufficient_funds`) 오류 원천 해결**:
  - `src/bithumb_api.py`: `BithumbAPI.round_volume`을 기존 과거 4자리 반올림(`round(volume, 4)`)에서 빗썸 v2 공식 규격인 소수점 8자리 및 `Decimal` 기반 무조건 내림(`ROUND_DOWN`)으로 전면 개편.
    - **원인 분석**: 1차 50% 분할 익절 후 남은 잔여 수량(예: EDEN 283.50009262개)을 타임스탑/보호청산으로 전량 매도할 때, `round(..., 4)`로 인해 `283.5001`개로 올림되어 계좌 잔고를 초과, 빗썸 API에서 `400 Client Error: insufficient_funds (주문가능한 금액(EDEN)이 부족합니다.)` 에러가 발생하여 5분 루프마다 크래시가 반복되던 문제를 해결.
  - `src/upbit_api.py`: `UpbitAPI.round_volume` 역시 반올림(`round(volume, 8)`) 대신 `Decimal` 기반 소수점 8자리 내림(`ROUND_DOWN`)을 적용하고, `create_order` 지정가/시장가 매도 시 보정 수량을 전송하도록 일관화.
  - `tests/test_startup_integration.py`, `tests/test_upbit_api.py`: 빗썸/업비트 소수점 8자리 보존 및 초과 자릿수 내림 검증, EDEN 잔고 이슈 재현 케이스 단위 테스트 추가 및 통과 검증.
- **APScheduler 일시 지연 시 사이클 건너뜀(Missed Run Time) 방지**:
  - `src/trading_bot_bootstrap.py`: `BackgroundScheduler.add_job`에 `misfire_grace_time`을 명시적으로 설정(`run_cycle` 최소 120초, 모닝 리포트 600초).
  - **원인 분석**: APScheduler 기본 `misfire_grace_time`이 1초에 불과하여, WebSocket I/O나 고래 체결 감지 등 백그라운드 작업 경합으로 스케줄러가 예정 시각보다 단 1.3초 늦게 트리거되었을 때 사이클 전체가 건너뛰어지던(`missed by 0:00:01.326796`) 문제를 해결.
- **스윙 전략 진입 승인 로깅 포맷 에러 수정**:
  - `src/trading_runtime.py`: `process_entry_gating`의 스윙 전략 진입 승인 로그에서 파이썬 `%` 연산자에 지원되지 않는 콤마 포맷 지정자(`%,.2f`)를 사용하여 `ValueError: unsupported format character ',' (0x2c)` 에러가 발생하던 문제를 표준 f-string (`{target_price:,.2f}원`)으로 교체하여 해결.
  - `tests/test_swing_4h_safety.py`: 버퍼 비율 상향(1.005)에 맞게 단위 테스트 단언문 동기화 및 14건 전체 통과.

## v8.99 (2026-09-18)

- 전일 매매 실데이터 분석 기반 3대 전략·리스크 안전성 정밀 강화 (승률-손익 역전 해소 및 조기 청산 방지):
  - **포지션 사이징 균등화 및 RISK_OFF 하드 캡**:
    - `strategy_engine.py`: `StrategyPolicy.RISK_OFF_MAX_ALT_ALLOC_PCT` (6.0%), `RISK_OFF_MAX_ALT_BUDGET_KRW` (최대 75,000 KRW), `RISK_OFF_MIN_ORDERBOOK_RATIO` (1.00) 정책 상수 신설.
    - `trading_runtime.py`: 약세장(`RISK_OFF`) 시 알트코인 포지션 배분 한도를 최대 6.0% 및 최대 75,000원으로 강제 클램핑. 평상시 알트 최소 10% 하한선 강제를 약세장에서 제외하여 소액/분할 진입을 보장하고, 승률이 높아도 손실 종목에 과다 금액이 투입되어 계좌가 역전되는 현상 원천 차단.
  - **스윙 전략 진입·청산 룰 안전 버퍼 동기화**:
    - `strategy_engine.py`: `SWING_ENTRY_EMA20_BUFFER_RATIO`를 기존 1.000에서 1.005(+0.5% 상단 지지)로 상향. 청산 기준(0.985, -1.5%)과의 간격을 최소 2.0% 확보.
    - `market_screener.py`: 스윙 후보 스크리닝(`screen_swing_candidates`) 시점에 4H 확정봉 지지 여부를 사전 평가하여 4H EMA20 미달 종목을 조기 탈락.
    - `trading_runtime.py`: 스윙 진입 승인 시 목표가/손절가/배분비중 및 지지 확인 상세 내역을 명시적으로 로깅.
  - **약세장(RISK_OFF) AI 단독 승인 안전 가드 강화**:
    - `trading_runtime.py`: 로컬 관망 후 AI 단독 자율 승인 시, `RISK_OFF` 환경에서는 반등 확정(`rebound_confirmed == True`) 및 호가 잔량비(`orderbook_ratio >= 1.00`)를 필수 통과 조건으로 강제. 떨어지는 칼날 잡기와 매도 압박 구간 진입 차단.
    - `strategy_engine.py`: 호가 잔량비 점수(`score_orderflow`) 구간을 세분화하여 1.0 미만 매도벽 우세 종목에 대한 감점 반영.
  - **체결 처리기(fill_processor) 멱등적 후속 대사 경고 노이즈 억제**:
    - `src/order_safety/fill_processor.py`: 이미 `FILLED` 완료된 주문에 대해 직후 도착한 REST 대사의 체결 증가분이 0인 경우, 기존에는 불필요한 `WARNING`("체결 증가분 없이 FILLED 상태를 거부했습니다")이 발생하여 콘솔(StreamHandler)에 출력되던 문제를 개선. 이미 완료된 주문의 후속 대사는 `DEBUG` 레벨로 정상 처리하여 커맨드 창 노이즈를 제거하고, 미체결 주문에 대한 가짜 체결 승격 방어는 완벽히 유지.
  - `tests/test_trade_improvement_guards.py`, `tests/test_storage_and_fill_boundaries.py`: 단위 테스트 추가 및 검증 완료.

## v8.98 (2026-09-18)

- 스윙 전략(SWING) 4H EMA20 추세 지지 진입 게이트 신설 및 진입 직후 조기 청산(자가당착) 방지:
  - `strategy_engine.py`: `StrategyPolicy.SWING_ENTRY_EMA20_BUFFER_RATIO` (기본 1.000, 100% 이상 지지) 및 `SWING_TREND_EXIT_BUFFER_RATIO` (기본 0.985) SSOT 상수 정의.
  - `strategy_engine.py`: `evaluate_swing_trend_entry` 함수 신설. 4시간봉 확정 EMA20 상단 안착 여부를 사전 검증하여, 현재가가 4H EMA20 미달인 역배열/하락추세 종목의 스윙 진입을 원천 차단.
  - `trading_runtime.py`:
    - 1차 게이트(`entry_gating`): 스윙 후보 종목에 대해 4H EMA20 지지선 미달 시 조기 관망(`HOLD`) 처리하여 불필요한 AI 호출 및 휩소 진입 방지.
    - 2차 게이트(`AI Direct Entry`): 로컬 관망 후 AI 단독 자율 승인 시에도 스윙 후보는 4H EMA20 지지 검증을 통과해야만 진입 허용.
    - 3차/4차 방어선: 스윙 전략 목표가/손절가 할당 직전 및 주문 실행(`process_buy_execution`) 직전 4H 추세 미달 시 fail-closed 차단.
  - `gemini_analyzer.py`: 스윙(SWING) 경로 프롬프트 지침에 4H EMA20 상단 지지 필수 원칙 및 역배열 종목 BUY 금지 지침 동기화.
  - `tests/test_swing_4h_safety.py`, `tests/test_swing_strategy.py`, `tests/test_trading_runtime.py`: 스윙 진입 게이트 통과/차단 단위 및 통합 테스트 추가 완료.

## v8.97 (2026-09-17)

- 투 트랙(Two-Track) 퀀트 분석 체계 구축 및 09:00 텔레그램 모닝 리포트 24시간 결산 연동:
  - `confirmed_fill_performance.py`: 직전 24시간 롤링 확정 체결 퀀트 성과 집계 함수(`get_24h_quant_summary`) 및 텔레그램 HTML 포맷팅 함수(`format_24h_quant_telegram_block`) 추가. 거래소 격리를 준수하여 지정 거래소 DB만 조회하며, 승률·손익·수수료·수수료 잠식률(Fee Erosion)·MDD·Whipsaw 손절 내역을 산출.
  - `trading_bot_bootstrap.py`: `execute_daily_morning_report_shared`에 24시간 롤링 퀀트 결산 블록 연동. 퀀트 모듈 오류 시에도 기본 잔고/손익 리포트가 정상 발송되는 Fail-Safe 보장.
  - `scripts/daily_performance_report.py`: 대화창 및 터미널용 24시간 롤링 양 거래소 비교 정밀 보고서 생성기 추가 (`reports/daily_quant_report_YYYYMMDD.md` 자동 저장).
  - 외부 AI API 장애나 Rate Limit과 무관하게 100% 무결점 파이썬 퀀트 계산 엔진 기반으로 신뢰성 확보.

## v8.96 (2026-09-17)

- 당일 손절 2회 누적 차단 정책 완화 (자정 고정 차단 ➔ 3시간 쿨다운 완화 및 상태 파일 mtime 자동 동기화):
  - `strategy_engine.py`: `StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC` (기본 10,800.0초 / 3시간, 환경변수 연동) 및 `MAX_DAILY_LOSSES_PER_MARKET` SSOT 정의.
  - `cooldown.py`: 당일 2회 이상 손절 발생 시 자정까지 무조건 전면 차단하던 경직성을 3시간 쿨다운 만료 후 재진입 허용으로 완화. 직전 청산가 대비 떨어지는 칼날 잡기 방지(-1.5% 급락 차단) 및 갭 필터는 계속 엄격하게 유지. 상태 파일 mtime 감지 로직 추가로 외부 상태 편집 시 프로세스 재시작 없는 핫 리로드 지원.
  - `risk_off_loss_reentry.py`: 당일 2회 이상 손실(Soft Blacklist) 차단 기간을 동일하게 3시간 쿨다운 기준으로 일원화하여 모듈 간 정합성 유지.
  - `main.py`, `main_upbit.py`, `trading_runtime.py`: `daily_loss_cooldown` SSOT 파라미터 주입 및 쿨다운 만료 기반 재진입 검증 연동.

## v8.95 (2026-09-17)

- 빗썸(00:00 KST)과 업비트(09:00 KST) 일봉 리셋 시차 및 스크리너 완충(Reset Grace Period) 정책 도입:
  - `market_screener.py`: 거래소별 리셋 직후 30분(업비트 09:00~09:30, 빗썸 00:00~00:30) 동안 `min_change_rate`를 50% 수준(최소 +0.2% 이상)으로 완화하는 완충 세션(`is_reset_grace_period`, `get_effective_change_rate_thresholds`) 도입으로 개장 직후 후보 기근 방어.
  - 리셋 직후 10% 이상 급등한 개장 펌핑 잡코인에 대해 과열 피로도 감점(`momentum_multiplier = 0.3`) 및 `EXTENDED` 단계 지정으로 뇌동 추격 매수 차단.
  - `gemini_analyzer.py`: AI 프롬프트의 `24h변동` 오표기를 `당일변동({reset_desc} 리셋)`으로 정정하고 거래소별 리셋 기준을 명시하여 LLM의 추세 오판 방지.
  - `strategy_engine.py` & `docs/project-design/strategy-and-risk.md`: 빗썸(00,04,08,12,16,20시)과 업비트(01,05,09,13,17,21시) 간 4시간봉(240분봉) 1시간 위상차 특성 및 확정봉 기반 안전성 명문화.
  - `trading_bot_bootstrap.py` & `bot_controller.py`: 09:00 KST 일일 모닝 리포트 및 대화형 명령어(`/status`, `/trades`) 메시지에 `손익 집계 기준: KST 자정(00:00) 리셋` 문구를 명시하여 업비트 앱(09:00 리셋)과의 혼동 방지.

## v8.94 (2026-09-17)

- 주문 즉시 단건 REST 대사(Fast Reconciliation) 및 종목별 차단 격리(Per-Market Isolation) 구현:
  - `AckReconcileScheduler.trigger_async` 추가: 주문 접수(ACK) 및 Private WebSocket `trade`/`done` 알림 직후 0.5~1.5초 내에 비동기 백그라운드 단건 REST 대사를 자동 실행하여 체결 대사 지연을 기존 최대 300초(5분)에서 1~2초 이내로 단축.
  - `OrderJournal`: `is_system_entry_ready()`, `get_entry_blocking_markets()` 추가로 시스템 전역 정지와 단일 종목 대사 대기 격리.
  - `trading_runtime.py`: 단일 종목 대사 중에도 시스템 레벨이 정상이면 AI 후보 랭킹 및 AI 예산 배분을 차단하지 않고 타 종목 매수 기회 보존.
  - `bot_controller.py` & `dashboard_server.py`: `entry_blocking_markets`를 `safety` 페이로드에 연동.
  - `dashboard/src/app.js`: 대사 대기 중인 종목만 황색 `[체결 대사 대기]`로 표기하고, 무관한 타 후보 종목은 녹색 `[진입 검토 가능]` 또는 `[전략 관망]`으로 정상 판정.

## v8.93 (2026-09-17)

- 알트코인 단일 종목 최소 진입 비중(`MIN_ALT_ALLOC_PCT`) 상향 조정:
  - 수수료 대비 실익 확보를 위해 알트코인 최소 비중 하한선을 5%(약 6만원)에서 **10%(약 12만원)**로 상향 (`DEFAULT_ALT_ALLOC_PCT` 12%, `NIGHT_SESSION_MAX_ALLOC_PCT` 10% 일치 동기화).
  - 미세 변동 시 수수료 역마진(왕복 0.1%~0.5%) 및 극소액 푼돈 진입 방지.
  - `runtime_config.py` 스키마 및 `bot_controller.py` 핫리로드 주입 지원, 대시보드 설정 UI 필드 연동.

## v8.92 (2026-09-17)

- 빗썸 API 서버 시간 오프셋 자동 보정 및 `expired_jwt` 복구 패치:
  - HTTP 응답의 `Date` 헤더(RFC 2822) 기반 로컬 시계 드리프트(Time Drift) 오프셋 자동 계산 및 공용 상태 동기화.
  - `BithumbAPI._generate_jwt_token` 및 `BithumbPrivateWebSocketClient`의 JWT `timestamp` 생성 시 서버 시각 오프셋 보정 적용.
  - HTTP 401 `expired_jwt` 수신 시 서버 시각 즉시 재동기화 및 멱등성이 보장되는 조회(`GET`) 요청에 한해 1회 안전 자동 재시도 적용 (`POST` 주문은 중복 방지를 위해 fail-closed 유지).

## v8.91 (2026-09-17)

- 대시보드 모바일 UI/UX 전면 최적화:
  - 데스크톱 고밀도 테이블 보존 및 스마트폰(640px 미만) 전용 하이브리드 반응형 카드 뷰(Card layout & Accordion) 지원.
  - 전략 탭 바 및 설정 모달 탭의 가로 스크롤 스와이프 지원 (`no-scrollbar`).
  - 테이블 컨테이너의 모바일 고정 max-height 축소로 모바일 스크롤 트랩 해소.
  - 상단 헤더의 거래소 전환 및 퀵 액션 버튼의 모바일 flex-wrap 간격 조정 및 긴급 전량 매도 버튼 오터치 방지 간격 확보.
  - TradingView 인터랙티브 차트 모달의 모바일 높이 동적 가변화 및 Canvas 14일 자산 추이 차트의 화면 회전(`resize`, `orientationchange`) 즉시 리드로우 핸들러 추가.

## v8.90 ~ v8.88 (2026-09-16)

- v8.90: 레거시 `.agentrules`를 제거하고 Codex·Cursor·Antigravity 규칙 경로를 정리했다. 거래 코드와 실거래 상태는 변경하지 않았다.
- v8.89: 도구별 규칙 진입점과 `docs/agent-rules/` 단일 원본 구조를 정합화했다.
- v8.88: 작업 규칙을 기능별 문서로 분리하고 루트 `AGENTS.md`를 라우터로 정리했다.

## v8.87 ~ v8.50 (2026-09-03 ~ 2026-09-15)

- 사이클·Gemini 장애 관측성, 확정 체결 성과 리포트, 주문 제출 직전 안전 게이트와 ACK 후 REST 대사 예약을 추가했다.
- 거래소별 Gemini 키·모델·거시 브리핑 폴백, 런타임 설정·포지션 슬롯 핫 리로드, WebSocket 보호와 공통 런타임·부트스트랩·워치독 profile 분리를 개선했다.

## v8.4 ~ v7.0 (2026-08-30 ~ 2026-09-02)

- 주문 저널, REST 대사, 확정 체결 증가분, 거래소별 경로와 제외 종목 보호를 보존하며 공통 실행 엔진을 정비했다.
- 확정봉 모멘텀, 호가 영향 검증, 재진입 쿨다운, 회복 반등, 전략 판단 이력, 거래소별 SQLite 격리를 추가했다.

## v6.3 ~ v4.0 (2026-08-24 ~ 2026-08-25)

- `StrategyPolicy` 기반 실거래·백테스트 SSOT, 확정봉 진입, 하드 안전 게이트와 알파 팩터를 정립했다.
- 체결 슬리피지·호가 정정, 트레일링·타임스탑·일일 손실 제한, 원자적 상태 저장, 워치독, 업비트 듀얼 거래소 지원을 구축했다.

## 문서 분리 (2026-09-16)

- 기존 단일 문서의 아키텍처, 전략·리스크, 주문·체결 안전, 운영·관측성 설명을 주제별 문서로 분리했다.
- 루트 `PROJECT_DESIGN.md` 경로는 인덱스로 유지했다. 코드·환경 변수·주문 API·대시보드 응답 계약·실거래 실행 구성은 변경하지 않았다.
- `tools/check_design_docs.py`와 GitHub Actions 검사를 추가해 운영 코드 변경에 관련 설계 문서와 변경 이력이 빠지면 CI가 실패하도록 했다.

### 스윙 백테스트와 저널 저장 실패 처리

- 스윙 포트폴리오에 UTC 시간축, 2차 분할 익절, 이전 고점 보호 및 양방향 비용을 반영했다.
- 비교 실행기와 대시보드에 스윙 선택 및 시뮬레이션 가정을 추가했다.
- 주문 저널 저장 검증 실패 시 메모리 체결 누적량 복원과 대사 대기 전환을 추가했다.
- 후속 부분 체결의 증분 단가 계산과 거래 메모리의 JSON·SQLite 중복 방지 재시도를 추가했다.
- REST 확정 체결에 매수 수수료 평균 원가 배분을 연결하고, 저널 선기록과 저장소별 체결 지문으로 재처리한다.
- 비교 대시보드가 포트폴리오 수익률과 실제 평가 기간을 표시하도록 수정했다.
