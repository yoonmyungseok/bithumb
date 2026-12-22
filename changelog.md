# 변경 이력

## 2026-12-22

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
