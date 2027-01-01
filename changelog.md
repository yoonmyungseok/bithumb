# 변경 이력

> [!NOTE]
> 변경 이력의 단일 원본(SSOT)은 [docs/project-design/changelog.md](docs/project-design/changelog.md)이며(`PROJECT_DESIGN.md` 및 `tools/check_design_docs.py` 기준), 이 루트 문서는 주요 변경 요약 인덱스 역할을 병행합니다.

## 2027-01-01

- 로컬 Ollama 모듈 2종을 삭제하고 관찰 5종(전략 진단·거래 복기·거시 브리핑·리포트 2종·24h 분석)을 관찰용 Gemini Flash-Lite(`src/gemini_observer.py`)로 전환했다. 총 쿼터 `is_tight`(70%) 시 관찰 호출을 건너뛰어 실매매 분석 쿼터를 보호하며, 대시보드 로컬 LLM 패널·`local_llm` 상태 필드를 제거했다(실매매 경로 무변경).
- 12/25~31 운영 로그 점검 결과 관찰 예상 사용량은 평시 약 120회(12%), 스파이크 약 230회(23%)로 70% 임계는 유지하되, 트레이딩 `is_tight`와 결합된 판정을 `GEMINI_OBSERVER_MAX_QUOTA_PCT`(기본 70%, 5%~90% 클램프) 독립 노브로 분리했다.
- 리포트 Gemini 후보(`GEMINI_FLASH_CANDIDATE_MODELS`)를 트레이딩 경로와 동일한 안정 Flash-Lite 2종으로 축소하고 테스트·운영 문서를 동기화했다(일반 Flash·Hydrogen 3종 제외, 대시보드 응답 계약 무변경).
- 리포트 Gemini 호출을 공용 헬퍼(`request_gemini_flash_text`)로 묶어 모델별 쿼터 가드·헤더 인증·시도 기록을 트레이딩 경로와 일치시켰다(사용 키·응답 계약 무변경, 공유 쿼터 집계에 정직 반영).
- 리포트 2종의 Gemini 성공/실패를 용도별로 분리 집계해 대시보드 Gemini 카드의 `📊 리포트 용도별` 행에 실패율로 노출했다(표시 전용, 트레이딩 호출과 분리).
- 백테스트 시간 경계를 합성 회귀로 보정했다. 타임스탑은 UTC 봉 시각으로 주간·심야를 판정하고, 단일 종목 같은 봉의 익절·종가 발동은 다음 봉부터 트레일링에 반영하며, 확정봉 윈도우 전체(최대 25봉)가 시간축과 어긋난 종목의 신규 신호를 건너뛰고, 스윙 BTC 1시간 입력에서 최신 확정봉이 빠지지 않게 했다(공유 전략 함수 무변경, `TimeBoundaryRegressions` 8건 추가, 기존 기대 1건 새 정책에 맞게 갱신).
- 포트폴리오 백테스트의 예약 매수는 체결봉 시가 직전까지 확정된 BTC 봉으로 급락을 판정한다. 스윙은 다음 5분봉이 누락되면 예약을 만료한다.
- `CONFIRMED`와 포트폴리오 Walk-Forward에 UTC 정렬을 적용했다. 종목이나 BTC 봉 누락 시 배열 위치가 밀리거나 BTC 급락 차단이 사라지는 문제를 보정했다.
- BTC 종가 누락·비정상 값은 포트폴리오의 신규 신호를 차단하고 정상 종가 네 봉 연속 확보 후 재개한다.
- 보유 BTC는 종가가 비정상이어도 관측된 시가·저가로 예약 청산과 손절을 처리한다. 이후 샹들리에 ATR은 비정상 종가를 제외한다.
- 포트폴리오 `CONFIRMED` 트레일링은 발동 다음 봉부터 적용하며, 저가가 비정상인 봉에서도 유효한 시가의 보호선 통과를 반영한다.
- 포트폴리오 예약 추세 시가 청산 로그는 직전 확정 BTC 레짐을 사용하고 직전 레짐을 확인할 수 없으면 `UNKNOWN`으로 기록한다.
- 모든 시계열에서 직전 봉이 누락된 경우에도 예약 청산 로그에 오래된 BTC 레짐 대신 `UNKNOWN`을 기록한다. BTC 입력을 생략한 실험의 기본값은 유지한다.
- 단일 종목과 Walk-Forward의 UTC 정렬 및 예약 체결을 보정했다. 알트 예약 청산에도 유효 시가를 요구하고, `CONFIRMED`의 1시간 집계와 BTC 이력은 누락을 이어 붙이지 않는다. 일반 청산 로그에도 미확정 BTC 레짐을 `UNKNOWN`으로 기록한다.
- 스윙 포트폴리오의 급락 보호를 마지막 확정 `CRASH` BTC 봉 종료 후 10분까지 적용한다. 새 확정 레짐은 다음 시가부터 반영하며 `UNKNOWN` 타임스탑의 기존 표준 기준은 유지한다.

## 2026-12-27

- **`entry_gating.py` `RISK_OFF` 스윙 이중 검증 단일화 및 RS 주도주 `%B` 0.75 정렬**:
  - 후단 `RISK_OFF` 스윙 가드를 `is_swing_mtf_alpha_enabled` 기준(`65↔60`)과 `rolling_rs_composite` 우선 참조(폴백 `cand_rs`)로 `entry_signal()`과 단일화하고, RS 주도주(비-스윙·비-돌파) `%B` 상한을 `0.75`로 정렬했다(`MOMENTUM_BREAKOUT`만 `0.90` 유지).
- **미참조 RS 상수 제거, `SWING` AI 프롬프트 알파 기준 정렬 및 문서·폴백값 정비**:
  - `StrategyPolicy.RS_LEADER_ALPHA_THRESHOLD_RISK_OFF`(미참조)를 제거하고, `GeminiAnalyzer.analyze()`의 `SWING` 프롬프트 `current_alpha_threshold` 및 `_run_local_quant_engine()` 폴백 임계값을 모두 `is_swing_mtf_alpha_enabled(exchange_scope)` 기준(`60/65` ↔ `55/60`)으로 정렬했다(`is_entry_fail_closed=True` 미도달 주석 병기).
  - `src/market_intelligence.py`의 `MACRO_BTC_EMA_PERIOD` 폴백값(`100` → `60`) 통일, `docs/project-design/execution-and-safety.md`의 `SHADOW_BEAR_RS_ALT` 격리 경계 보강 및 `tests/test_gemini_prompt_contract.py` 회귀 테스트를 추가했다.
- **관찰 전용 `MACRO_BEAR` 알트 RS 주도주 로그(`SHADOW_BEAR_RS_ALT`) 구현 (실거래 진입 규칙 무변경, 기본 비활성 opt-in)**:
  - `StrategyPolicy` 상수·헬퍼(`MACRO_BEAR_RS_ALT_SHADOW_ENABLED=False`, `is_macro_bear_rs_alt_shadow_enabled()` 등)와 `MarketScreener.scan_bear_rs_alt_observe_markets()`(`ticker_seed` 재사용, `CRASH`/쇼크 Fail-Closed), `TradingOrchestrator.select_target_markets()` 후미 유입을 추가했다.
  - `src/runtime/shadow_bear_rs.py`(`record_shadow_bear_rs_alt`)와 `src/runtime/entry_gating.py` 이중 Fail-Closed 가드로 `BEAR_RS_ALT_OBSERVE`의 MR·AI·실주문 진입을 원천 차단하고, 호가·4H 정배열 통과 시 `ticker_rs_24h`/`rolling_rs_composite`를 함께 기록한다.
  - 읽기 전용 사후 분석 CLI `scripts/bear_rs_shadow_report.py`, 회귀 테스트 `tests/test_macro_bear_rs_alt_shadow.py`, 설계 문서·`.env.sample`·저위험 주석 동기화를 마쳤다(상세 내역은 `docs/project-design/changelog.md` 참조).

## 2026-12-26

- **Phase 3 `P3-2` Stage C-0~C-5 대시보드 프론트엔드 ES Module 분리 (`9abf4fc`, `3514534`)**:
  - `dashboard/src/app.js`(5,178줄 → 2,234줄)에서 `dashboard/src/modules/{state,api,portfolio,analytics,settings,charts,reports}.js` 7개 모듈을 추가 분리하고 `formatters.js`에 `formatStatusTime()`을 공용화했다(기존 `window.*` 바인딩 및 토큰 인증·XSS 방어 계약 유지).
  - `docs/project-design/architecture.md` 및 `tests/test_dashboard_frontend_korean.py`, `tests/test_dashboard_server.py`를 현행화했다.
- **Phase 3 `P3-1` Step 6~10 사이클 구조 리팩터링 마감 (`1c253a2`, `3514534`)**:
  - `src/trading_runtime.py`(3,909줄 → 660줄)의 실행 로직을 `src/runtime/{cycle_prefix,priority_exits,buy_execution,shadow_recovery,entry_gating,market_loop}.py`로 분리하고 `TradingCycleEngine` 파사드 위임 구조로 전환했다(기존 `mock.patch`·안전 불변식 보존).
  - `docs/project-design/architecture.md`에 `src/runtime/` 12개 모듈 구성표를 반영했다.
- **안 B 관찰 전용 `MACRO_RECOVERY` 스윙 로그(`SHADOW_RECOVERY_SWING`) 구현**:
  - `StrategyPolicy`에 관찰 전용 상수·헬퍼(`MACRO_RECOVERY_SHADOW_ENABLED`, `MACRO_RECOVERY_EMA_PERIOD=20`, `MACRO_RECOVERY_MIN_BTC_7D_PCT=0.0`, `MACRO_RECOVERY_REQUIRE_SLOPE_UP=True`, `MACRO_RECOVERY_OBSERVE_MARKETS=("KRW-BTC", "KRW-ETH", "KRW-SOL")`, `is_macro_recovery_shadow_enabled()`)를 추가하고, `classify_btc_macro_regime()`이 기존 `allow_trend_swing` 계약은 무변경으로 유지하면서 관찰 보조 필드(`recovery_eligible`, `btc_1d_ema20`, `ema20_gap_pct`, `ema20_slope_1d`, `recovery_reason`)를 반환하도록 확장했다.
  - `TradingOrchestrator.select_target_markets()`는 `MACRO_RECOVERY` 구간에서 기존 후보 목록에 없는 메이저 3종만 `candidate_type="RECOVERY_OBSERVE"`로 후미에 중복 없이 추가한다.
  - `TradingCycleEngine.process_entry_gating()`은 `RECOVERY_OBSERVE`를 MR·AI·실주문 경로와 완전 격리하고, 4H 확정봉 기준 중복 없이 `SHADOW_RECOVERY_SWING`(`MACRO_RECOVERY_OBSERVE`) 감사 로그만 기록한 뒤 `should_continue=True`로 종료한다(일반 후보의 기존 `MACRO_BEAR_SWING_BLOCK` 감사는 유지).
  - `tests/test_macro_recovery_shadow.py` 및 `docs/project-design/strategy-and-risk.md`를 추가·갱신했다.
  - 읽기 전용 사후 성과 리포트 CLI `scripts/recovery_shadow_report.py`(`--db`, `--fetch-outcomes`, `--majors-only`, `--no-dedup`, 4H 최대 15일/90봉 기준)와 단위 테스트 `tests/test_recovery_shadow_report.py`를 추가하고 설계 문서를 동기화했다.

## 2026-12-25

- **Phase 3 `P3-3` 운영 위생 정비 및 `P3-1` Step 1~5 구조 리팩터링**:
  - 임시 테스트 파일(`_test.vbs`, `_wtest.txt`) Git 추적 제거, `.gitignore` 정비, `src/`/`tests/` Ruff 린트 0 errors 정리, `tests/conftest.py` 백그라운드 워커·`GeminiTelemetry` 테스트 격리 보강.
  - `src/runtime/{models,guards,cycle_stop_loss,macro_warmup,ai_priority}.py` 분리 및 `src/trading_runtime.py` re-export 호환 경계 구축(상세 내역은 `docs/project-design/changelog.md` 참조).
- `StrategyPolicy.MACRO_BTC_EMA_PERIOD`를 `100` → `60`으로 전환하고 `GeminiProvider.SYSTEM_INSTRUCTION`, Groq 거시 분석 프롬프트, 설계 문서, 회귀 테스트를 동기화했다(기존 `ema100`/`btc_1d_ema100` 키는 호환 보존).
- BTC 일봉 워밍업 캔들 수를 `120` → `200`(업비트 단일 요청 상한)으로 상향해 초기 시드 오차를 줄였다.
- Groq `market_intelligence.json`에 선택 필드 `macro_regime`을 저장해 대시보드 거시 시장 인텔리전스 카드에 실제 `1D MACRO_BEAR/BULL · 스윙 차단/허용` 배지와 종가 비교를 표시한다.
- `MACRO_BEAR_SWING_BLOCK` 감사 페이로드에 평균회귀 탈락 사유·관찰 지표(`rsi_wilder`, `bb_z`, `atr_1h`, `btc_7d_change_pct`)를 기록하고, `KRW-USDS`/`KRW-RLUSD` 스테이블 제외 및 평균회귀 스크리너 메이저 편향 완화·스캔 요약 로그를 추가했다.

## 2026-12-23

- BTC 거시 레짐 감사 기록에 확정 일봉 시작·마감 시각, 종가, EMA100과 일봉 캐시 처리 상태를 남긴다.
- 업비트 일봉 캐시를 09:00 KST에 만료시켜 전환 후 첫 거시 레짐 판단부터 최신 BTC 확정 일봉 종가와 EMA100을 계산한다.

## 2026-12-22

- 업비트 Gemini 진입 차단을 별도 스케줄에서 재검증한다. 매수용 Flash-Lite의 모델 탐색과 점검 JSON 검증이 성공하고 동일 차단의 해제가 저장된 경우에만 Gemini 상태를 정상으로 전환한다.

- **Phase 3 AI 레드팀 피처 보강·보유 평가/러너 실연동·자가학습 폐루프**:
  - `src/base_websocket.py`, `src/upbit_websocket.py`: 1분 링버퍼(`maxlen=15`) 기반 WebSocket 실제 5m/15m CVD·체결강도(`record_trade_flow`, `get_real_trade_flow`)를 추가했다.
  - `src/gemini_analyzer.py`, `src/ai_provider.py`: `ENTRY_JSON_SCHEMA`에 선택 필드 `CONFIDENCE`(0.5~1.0)·`RED_FLAGS`를 추가하고 `analyze_orderbook()` 근접(1~3)/원거리(10~15) 깊이·허매수벽 경고(`spoofing_warning`), 압축 4H 캔들 시퀀스, 포트폴리오·김프/거시 이벤트 컨텍스트, 레드팀 반증 지침을 반영했다. `evaluate_holding_position()`에 `candles_1h` 실제 분석과 `candles_4h`·전략 모드·낙폭·분할익절 단계·실시간 체결강도를 연결했다.
  - `src/risk_manager.py`, `src/db_manager.py`: `TrailingStopTracker.check_position()`에 `runner_markets`(트레일링 드롭 1.25배, 상한 6.5%)와 `dynamic_targets`를 실연동하고 SQLite `positions.extra_json`에 동적 SL/TP·러너·리스크 프로필을 이중 영속화했다(`PRAGMA table_info` 마이그레이션 가드 포함).
  - `src/trading_runtime.py`: `process_entry_gating()` 신규 AI 피처 공급·`CONFIDENCE` 비중 보정(`[0.7, 1.0]`)·읽기 전용 매크로 이벤트 캐시 로드, 이벤트 드리븐 보유 평가(`UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED`), `consensus_id` 종단 전파(`EntryGatingResult` → `MarketBuyInputs` → `entry_strategy_snapshot`)를 연결했다.
  - `src/order_safety/fill_processor.py`, `src/trade_memory.py`: `bars_held_4h` 및 `consensus_id` 거래 메모리 저장, 손절/성공 독립 문자 예산(`MAX_FEEDBACK_CONTEXT_CHARS=1000`, 손절 380/성공 380/헤더 220)과 최근 20건 `root_cause_tag` 상위 빈도 요약을 적용했다.
  - `src/buy_consensus_shadow.py`, `scripts/buy_consensus_report.py`, `src/daily_quant_reporter.py`: 실체결 `consensus_id` 조인(`load_realized_trades_by_consensus_id`), `--with-realized` CLI 옵션, 일일 퀀트 리포트 Shadow 섹션 자동 병합(Fail-Open)을 구현했다.
  - `docs/project-design/strategy-and-risk.md`, `tests/test_phase3_ai_and_closed_loop.py`: 설계 문서 및 단위·통합 테스트를 동기화했다.

- **Phase 2-3 시장 폭(Breadth) 레짐·연속 2봉 히스테리시스·72H BTC 베타 캡·18~05h 적응형 필터**:
  - `src/strategy_engine.py`: `calculate_market_breadth()`, `calculate_btc_beta_72h()`, `calculate_portfolio_effective_btc_beta()`, `is_us_volatility_session()`, `classify_swing_entry_style()` 및 4종 환경변수 롤백 토글(`MARKET_BREADTH_ENABLED`, `REGIME_HYSTERESIS_ENABLED`, `PORTFOLIO_BETA_CAP_ENABLED`, `SWING_ADAPTIVE_SESSION_FILTER_ENABLED`)을 추가했다. `classify_btc_regime()`의 비긴급 추세 판정을 확정 1H 봉 기준으로 분리(긴급 `CRASH`/`MACRO_SHOCK` 실시간 즉시 감지 유지)하고 `entry_signal(SWING)`에 18~05h 적응형 필터를 연동했다.
  - `src/market_screener.py`, `src/trading_orchestrator.py`: `scan_swing_markets()`/`scan_mean_reversion_markets()` 전체 티커를 `last_scan_tickers`로 공유(추가 API 0회)하고 `RegimeHysteresisFilter`(연속 2회 확인, `CRASH`/쇼크/V자 반등 즉시 전환)와 `BROAD_WEAKNESS`→`RISK_OFF` 보조 격상을 연결했다(기존 3원소 반환 계약 유지).
  - `src/trading_runtime.py`: `BTC_DOMINANCE` 알트 비중 0.75배 조정, `PORTFOLIO_MAX_BTC_BETA`(기본 1.35x) 기반 신규 예산 클램핑/차단(`PORTFOLIO_BTC_BETA_CAP`), 스윙 18~05h 적응형 비중 분기(눌림 지지 정상 / 추격 0.70배)를 연동했다.
  - `src/gemini_analyzer.py`, `src/ai_provider.py`, `docs/project-design/strategy-and-risk.md`, `tests/test_phase2_3_regime_beta_session.py`: AI 프롬프트·시스템 지침, 설계 문서 및 단위·통합 테스트를 동기화했다.

- **Phase 2 스윙 전용 MTF 알파 스코어, 4H ATR 동적 손절·R-배수 익절·리스크 패리티 및 100만 원↑ 티어 충돌 해소**:
  - `src/strategy_engine.py`: `calculate_adx()`, `calculate_rolling_relative_strength()`(확정 4H 롤링 24H/72H BTC RS), `calculate_volume_zscore()`, `calculate_swing_alpha_score()`(4H 구조 30 + 1H ATR 눌림 25 + RS·거래대금 Z-score 25 + 5m 타이밍 20), `calculate_swing_dynamic_exit_plan()`(`2.0*ATR_4H%` 클램프, `+1.5R` 본전 / `+2.0R` 1차 / `+3.5R` 2차 / `2.0*ATR_4H%` 트레일링) 및 env 롤백 토글(`SWING_MTF_ALPHA_ENABLED`, `SWING_DYNAMIC_RISK_ENABLED`)을 구현하고 `entry_signal(entry_type="SWING")`에 연동했다.
  - `src/risk_controls.py`, `src/main_upbit.py`, `src/trading_runtime.py`: `get_dynamic_portfolio_tiers(..., swing_only=...)`로 100만 원↑ 스윙 티어(`4슬롯, 30%`)를 분리(기본 계약 보존)하고, 스윙 동적 슬롯 경로에서 `equity / dyn_max_positions`(16.7%) 절삭을 제거해 동적 `stop_dist` 기반 리스크 패리티 및 메이저 35% / 알트 30% 상한으로 단일화했다.
  - `src/risk_manager.py`, `src/order_safety/fill_processor.py`, `src/realtime_engine.py`: `TrailingStopTracker.position_risk_profiles` 영속화·복원·레거시 폴백을 추가하고 첫 확정 매수 체결 시점 등록 및 실시간/5분 루프 동적 SL·하드스탑·휩소 완충·R-배수 익절/트레일링을 일관 연동했다.
  - `src/market_screener.py`, `src/backtest.py`, `src/gemini_analyzer.py`, `src/ai_provider.py`, `docs/project-design/strategy-and-risk.md`, `tests/test_phase2_swing_alpha_and_risk.py`: 롤링 24H/72H RS 스크리너, 스윙 포트폴리오·Walk-Forward 백테스트, AI 프롬프트·시스템 지침, 설계 문서 및 단위·회귀 테스트를 동기화했다.

- **Phase 1 잔여 4건 보완(실시간 `TIGHTEN_STOP`, 메인 RSI/ATR Wilder RMA, 스마트오더 버퍼·분할익절 지정가, 스윙 Walk-Forward)**:
  - `src/realtime_engine.py`: 일반·스윙·신규상장 실시간 틱 손절 판정에도 `get_dynamic_stop_loss()`를 즉시 반영해 AI 상향 손절선(`TIGHTEN_STOP`)의 5분 사이클 지연을 해소하고, 발동 시 `AI_TIGHTENED_STOP` 사유로 기록하도록 정합화했다.
  - `src/strategy_engine.py`: 메인 `calculate_rsi()` 및 `calculate_atr()`를 Wilder RMA로 표준화하고 `calculate_rsi_wilder()`는 SSOT 위임으로 통합했다. (`GeminiAnalyzer.calculate_rsi` 자동 동기화)
  - `src/strategy_engine.py`, `src/trading_runtime.py`, `src/realtime_engine.py`, `src/gemini_analyzer.py`: `calculate_planned_entry_price_cap()`에 최소 틱 버퍼(`LIMIT_ORDER_CHASE_MIN_TICKS=1`, 상한 `LIMIT_ORDER_CHASE_MAX_PCT=0.0035`)를 추가하고 스마트오더 최초 제출·최종 상한 가드에 연동했다. 1차/2차 분할익절은 `calculate_partial_tp_limit_price()`로 최우선 매도호가(Ask 1) 지정가 제출(불가 시 시장가 폴백)로 전환하고, `clean_stale_orders()`에서 `PARTIAL_TP_LIMIT_TTL_SEC`(30초) 만료 시 취소·REST 대사(`CANCELED`) 후 잔여 수량만 시장가 폴백하도록 구현했다.
  - `src/backtest.py`: `run_backtest(eval_start_idx=...)`, `run_walk_forward_backtest(entry_type=..., warmup_bars=...)`, `run_portfolio_walk_forward_backtest(entry_type=..., warmup_bars=...)` 스윙 모드 및 기본 4H 워밍업(960봉)을 추가하고, 기존 `run_portfolio_walk_forward_backtest` 반환 키(`num_windows`, `max_positions`, `mean_out_of_sample_return_pct`)를 온전히 보존했다.
  - `tests/test_phase1_remaining_fixes.py`, `docs/project-design/strategy-and-risk.md`: 단위·회귀 테스트 및 설계 문서를 추가·갱신했다.

- **1H 평균회귀 관찰 신호 품질 강화 (`MR_BB_Z_MAX=-2.0`, 횡보장 `|BTC 7d|<=8%`)**:
  - 상위 30개 마켓·200일 교차 검증 결과를 반영해 `StrategyPolicy.MR_BB_Z_MAX`를 `-1.8 → -2.0`으로 상향하고 `MR_BTC_7D_MAX_ABS_CHANGE_PCT = 0.08` 횡보장 필터를 `classify_btc_macro_regime()`(`btc_7d_change_pct` 산출) → `mean_reversion_signal_1h()` → `TradingCycleEngine.process_entry_gating()` 관찰 경로에 추가했다(추가 API 호출 없음).
  - `UpbitGeminiProvider.SYSTEM_INSTRUCTION`, 설계 문서, `tests/test_macro_regime_and_mr.py`를 동기화했다.

- **평균회귀 실주문 대비 보강(동적 TP/SL 영속화 & `MACRO_BEAR` 전용 후보 스캔)**:
  - `TrailingStopTracker`의 `_load_state()`/`_save_state()`/`update_dynamic_exit()`에 `dynamic_stop_losses`, `dynamic_targets`, `runner_markets` 원자 영속화·복원을 추가해 재시작 후에도 `MEAN_REVERSION` 목표/손절 및 AI 동적 보호선이 유실되지 않도록 보강했다.
  - `MarketScreener.scan_mean_reversion_markets()`와 `TradingOrchestrator.select_target_markets(..., macro_regime_state=...)` 연동을 추가해 `MACRO_BEAR`/`MACRO_UNKNOWN` 구간(단, `BTC CRASH`/매크로 쇼크 제외)에서 과매도 후보를 직접 스캔·평가하도록 개선했다.
  - `scripts/mr_shadow_report.py`가 `strategy_decisions.decision_ts`의 Unix epoch float 및 ISO 문자열을 모두 파싱하도록 수정했다.

- **BTC 1D EMA100 거시 레짐 스위치 & 1H 과매도 평균회귀(관찰/Shadow 기본)**:
  - `UpbitAPI.get_daily_candles()`(`/v1/candles/days`, TTL 3,600초, 분봉과 캐시 키 분리)와 `ExchangeAdapter.get_daily_candles()`(선택적 기본 메서드)를 추가했다.
  - `StrategyPolicy`에 `MACRO_REGIME_SWITCH_ENABLED=True`(하락장/미확정 시 추세 스윙 신규 진입 Fail-Closed 차단)와 `MR_ENABLED=True`, `MR_ENFORCEMENT_ENABLED=False`(기본 관찰 모드) 및 `classify_btc_macro_regime()`, `calculate_rsi_wilder()`, `mean_reversion_signal_1h()` SSOT 함수를 추가했다.
  - `TradingOrchestrator.classify_macro_trend_regime()`(기존 3원소 `classify_market_regime` 계약 유지)와 `TradingCycleEngine` 거시 레짐 차단·관찰 감사(`SHADOW_MR_BUY`)·소액 실주문(최대 10%, 2슬롯)을 연동하고, `TrailingStopTracker`/`RealtimeRiskEngine`/`OrderFillProcessor`에서 `MEAN_REVERSION` 전용 청산(`MR_TP`, `MR_TIME_STOP` 30시간, `-6.5%` 하드스탑) 및 체결 라벨·동적 SL/TP 동기화를 분리했다.
  - AI 시스템 지침(`src/ai_provider.py`), 스윙 프롬프트(`src/gemini_analyzer.py`), 설계 문서(`PROJECT_DESIGN.md`, `docs/project-design/strategy-and-risk.md`), 읽기 전용 사후 성과 리포트 CLI(`scripts/mr_shadow_report.py`)를 추가·동기화했다.

- **Phase 1 나머지 4개 항목(지표 정밀도·ATR·스윙 스크리너 필터·지정가 버퍼)**:
  - `calculate_composite_alpha_score()`의 `factor_breakdown`에 `atr`/`atr_pct`를 추가해 사문화된 `hard_gate_atr`(비메이저 알트 극저변동성 `< 0.25%` 차단)를 복구했다.
  - `_round_indicator_value()` 가격대 적응형 반올림을 도입해 저가 알트코인(100원 미만)에서 BB·MACD·MACD 가속도·ATR·VWAP·샹들리에 값이 `0.0`으로 소실되는 문제를 수정했다.
  - `MarketScreener.scan_swing_markets()`에서 `self._exchange_name()` 스코프 참조 수정, 4H 확정봉 미확보 시 Fail-Closed 제외, 일반 스크리너와 동일한 호가 스프레드·`max_tick_ratio`·상위 5호가 유동성(2,000만 원) 필터를 추가했다.
  - `calculate_planned_entry_price_cap()`(`LIMIT_ORDER_CHASE_BUFFER_PCT = 0.0015`, `+0.15%`)을 추가해 최초 지정가 제출가는 `entry_price`를 유지하면서 스윙·고확신/좁은 스프레드 주문의 미체결 재정정 허용 상한(`planned_entry_price`)을 부여했다(계획가 초과 금지 불변식 유지).

- **Phase 1 스윙 손익비·안전성·정합성 개선**:
  - `TradingCycleEngine`에서 `SWING_ONLY_MODE`/스윙 후보의 단타 역매수(`SHAKEOUT_SWEEP`/`RECOVERY_REBOUND`) 우회와 단타 후단 가드(`%B 0.70`, `RISK_OFF 72점·5m 반등/MACD`, `NORMAL/SIDEWAYS -1.5%` 손절 캡) 덮어쓰기를 분리하고, `evaluate_swing_entry_cached()`의 `candles_1h` 전달 및 보유 스윙 `target_price` 폴백을 정합화했다.
  - 알트 스윙 자동 본전 스탑 발동을 `+5.0%`(`SWING_ALT_AUTO_BREAKEVEN_TRIGGER_PCT`) / `+0.5%`(`SWING_ALT_AUTO_BREAKEVEN_STOP_PCT`, 1차 익절 완료 후 `+1.5%`)로 완화하고 메이저 스윙(`+1.8%`/`+0.5%`)·단타(`+3.0%`/`+0.5%`)와 함께 `StrategyPolicy.get_auto_breakeven_trigger_pct()` / `get_breakeven_stop_pct()` SSOT 헬퍼로 일원화했다.
  - `calculate_realtime_severe_drop_threshold()`로 스윙 급락 즉시 우회 기준을 `-7.0%`(`SWING_SEVERE_DROP_PCT`)로 분리해 기본 손절(`-5.5% ~ -7.0%`) 구간에서 실시간 3초/5틱 휩소 완충을 복구했다.
  - `evaluate_swing_trend_exit()`에 선택적 `candles_1h`/`confirm_with_1h=True` 모드를 추가해 4H 확정 종가 이탈 시 즉시 청산, 장중 이탈 시 1H 확정봉 EMA20 이탈 동시 확인으로 휩소 청산을 완화했다(`trading_runtime.py`, `backtest.py` 연동).
  - `OrderFillProcessor`에서 `trailing_tracker.clear()` 이전에 `hold_duration_min`, `bars_held`, `entry_time`, `exit_btc_regime`을 실측 기록하도록 결측을 수정하고, `QuantBacktester.run_portfolio_backtest()` 후보 정렬 키(`alpha_score`) 버그와 스윙 본전·1차 익절 보호선을 실거래와 동기화했다.
  - `GeminiAnalyzer` 스윙 프롬프트와 `UpbitGeminiProvider.SYSTEM_INSTRUCTION`, `docs/project-design/strategy-and-risk.md` 및 관련 회귀 테스트를 동기화했다.

- 업비트 신규 BUY `TRADING_MODELS`에서 구체 Flash-Lite(`3.5`/`3.1`) 1개 이상이 확인된 경우에만 `gemini-flash-lite-latest`를 최후(3순위) 폴백으로 공식 허용하도록 통일하고(구체 모델 부재 시 `required_model_unavailable` fail-closed 유지), `exchange-isolation.md` 및 관련 테스트를 동기화했다.
- Gemini + Groq `BUY` 전용 2중 합의 검증 관찰(Shadow) 모드(`src/buy_consensus_shadow.py`, 기본 비활성화 `AI_BUY_CONSENSUS_SHADOW_ENABLED=false`)와 `TradingCycleEngine.process_entry_gating()` 비블로킹 관찰 훅, 사후 성과 비교 리포트 CLI(`scripts/buy_consensus_report.py`)를 추가했다.
- `rank_candidate_markets`(`screener_rank`)와 `evaluate_holding_position`(`holding_eval`)에 업비트 전용 Groq 1순위(실패 시 Gemini 폴백) 라우팅을 추가하고, Gemini 전패 폴백 모델(`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-4-hydrogen`)을 제거해 Flash-Lite 2종(`3.5` → `3.1`)으로 통일했다.
- `GeminiAnalyzer._record_cache_hit()`가 `AIProviderTelemetry`에도 캐시 적중을 동기 기록하도록 보강하고, 5분 사이클 경계 만료를 피하기 위해 `GEMINI_ENTRY_CACHE_SEC` 기본값을 600초로 조정했다.
- `GroqProvider`에 `requests.Session` 커넥션 풀링, 거래소별 모델 쿨다운 영속화(`groq_model_cooldowns.json`)·5xx/타임아웃 지수 백오프, `GroqTelemetry` 기반 사전 RPD/TPD 쿼터 가드(평시 95%·긴급 98%), 태스크별 `reasoning_effort` 옵션 및 미지원 400 제거 재시도를 구현했다.
- Gemini `TRADING`/`MACRO`/`BRIEFING` 기본 모델 우선순위와 동적 정렬을 `gemini-3.5-flash-lite` 중심으로 통일하고 `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-4-hydrogen`을 후순위로 배치했다.
- Gemini 모델 쿨다운과 연속 실패 횟수를 거래소별 `gemini_model_cooldowns.json`에 원자적으로 영속화해 재시작 시 만료 전 쿨다운이 초기화되지 않도록 개선하고, 5xx(300초~1800초)·타임아웃(600초~1800초) 지수 백오프 및 HTTP 200 성공 시 리셋을 적용했다.

## 2026-12-21

- 스윙 4시간봉 보호 청산은 확정봉 장애의 관측 지속 시간이 12시간에 도달하면 허용한다. AI `RUNNER_HOLD`와 `TIGHTEN_STOP`에 공통 손절 보호 기준을 적용한다.

- 업비트 단독 운영에서는 대시보드 상단의 통합 탭을 숨기고 업비트 탭만 표시한다. (기존 `/api/status`의 `combined` 응답 계약은 유지)

- 통합 대시보드의 신규 매수 가능 여부와 차단 사유를 활성 거래소 기준으로 집계한다.

- 최근 완료 거래 내역에 저널로 대사된 업비트 전량 매도의 순실현손익을 보완한다.

## 2026-12-19

- `SWING` 진입 분기(`entry_signal`)에 5분봉 단기 과열 및 전고점 정점 추격 차단 가드(`SWING_MIN_DISTANCE_BELOW_HIGH=0.003`, `SWING_MAX_PCT_B=0.75`, `SWING_MAX_RSI=70.0`)를 추가하고, `GeminiAnalyzer` 프롬프트·`GeminiProvider.SYSTEM_INSTRUCTION`·설계 문서·단위/프롬프트 회귀 테스트를 동기화했다.

## 2026-12-17

- 미체결 주문 재정정 검사를 취소보다 먼저 수행하고 계획가 상한과 REST 취소 확인을 유지하며 정정을 한 차례로 제한했다.
- 미체결 주문의 잘못된 체결 슬리피지 경고와 REST 원본 상태 저장 누락을 수정했다.

- 동일 봉 BUY 분석 재사용을 중단하고 HOLD 캐시의 가격 변동 기준을 0.5% 미만으로 강화했다.
- 후보 순위 캐시를 레짐별로 분리하고 재사용 시 현재 후보 데이터를 유지한다.
- HOLD 캐시에 거래량·호가 변화 검사, 후보 순위 캐시에 가격 변화 검사를 추가하고 신규상장 프롬프트 테스트의 기존 상한 기대값을 현행 정책에 맞췄다.
