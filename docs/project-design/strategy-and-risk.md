# 전략 및 리스크 설계

## 단일 기준

`StrategyPolicy`는 진입·청산·레짐·세션·쿨다운·포지션 비중의 단일 기준이다. 실거래와 백테스트는 동일한 확정봉 기준을 사용하며, 대시보드 정책 표시는 정책 API의 값을 사용한다.

후보는 진행 중인 캔들을 제외하고 기술 지표, 상대강도, 거래량·호가 유동성, 상위 시간대 추세를 평가한다. AI는 보조 판단만 하며 로컬 하드 게이트, 주문 대사, WebSocket 상태, 쿨다운, 리스크 한도, 호가 영향 검증을 우회할 수 없다. 누락·모순 데이터나 AI 장애는 신규 BUY를 `HOLD` 또는 fail-closed로 처리한다.

## 진입·청산·리스크

- 5분 주기와 실시간 경로는 보유 포지션의 전략 유형과 레짐에 따라 같은 기본 손절선을 계산한다. 스윙 기본값은 확정 평단의 -5.5%이며, 별도의 추세 청산·본전 보호·비상 하드스탑은 계속 적용된다. 실시간 틱 확인 조건과 5분 주기 확인 시점은 서로 다르다. 이는 과거 -1.8% 주기 손절보다 손실이 확대될 수 있다.
- 스윙 포지션의 4H 확정봉 장애는 최초 미확보 관측 시점부터 단조 시계로 계산하고, 연속 12시간이 지난 실패 관측부터 보호 청산을 허용한다. 확정봉이 복구되거나 포지션이 바뀌면 누적 시간을 초기화한다. 프로세스 재시작 후에는 최초 실패 관측부터 다시 계산한다.
- AI의 `TIGHTEN_STOP`과 `RUNNER_HOLD`는 최소 수익률 +2.0%와 손절선의 허용 범위를 공유한다. 허용 범위는 평단가 대비 +0.5%와 현재가 대비 1.5% 여유 사이이며, 양쪽 경계를 동시에 만족할 수 없으면 `HOLD`로 처리한다. 이전에 설정된 보호선의 하향을 허용하지 않는다.
- 주문 시 계획 진입가를 상한으로 적용하고, 스마트 호가 및 재정정도 상한을 초과하지 않는다. 계획가가 없는 기존 주문은 자동 재정정을 생략한다. 리스크 산출 예산을 최소 주문금액 또는 알트 최소 비중으로 증액하지 않는다.
- ATR 대비 손절 폭 및 비용을 고려한 별도 진입 임계값은 검증 전까지 추가하지 않는다. 스윙 손절 폭 확대의 성과 우위도 입증된 것은 아니다.
- 매수 예산 산출 뒤 계획가와 실제 주문가, 가정 비용 반영 손익비를 로그에 기록한다. 지정가 매수에 편도 수수료 0.05%, 목표·손절 시장가 청산에 편도 수수료 0.05%와 슬리피지 0.10%를 가정한 관측값이며 거래 승인 기준이나 실제 손익이 아니다.

- 일반 알파, `MOMENTUM_BREAKOUT`, 회복 반등, 신규 상장 경로는 같은 하드 안전 게이트를 통과해야 한다.
- BTC `CRASH`, 스트림 이상, 미완료 REST 대사, 미해결 주문, 종목별 쿨다운은 어떤 진입 경로도 우회할 수 없다.
- 기존 포지션의 손절, 분할익절, 트레일링, 타임스탑, 본전 보호는 신규 BUY 차단과 분리해 계속 수행한다.
- `DailyRiskManager`는 일일 손실·킬스위치를, `RiskGuard`는 포지션 수·비중·총 노출을, `CooldownManager`는 반복 손실과 재진입을 제어한다.
- `DailyRiskManager`는 KST 자정 날짜 변경 시(및 이전 날짜 상태 파일 로드 시) 일일 거래 통계·킬스위치와 함께 `consecutive_losses`를 `0`으로 초기화하여, 이전 날짜의 연속 손실이 다음 날 신규 진입 리스크 배율(`get_risk_scale_factor`)을 축소하지 않도록 유지한다.
- `CooldownManager`는 종목당 당일 손절 2회 누적 시 자정까지 무조건 전면 차단하던 경직성을 완화하여, `StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC`(기본 3시간 = 10,800초, 환경변수 연동) 동안 쿨다운을 적용한 후 시장 안정 및 기술적 반등 시 재진입을 허용한다. 쿨다운 만료 후에도 직전 청산가 대비 떨어지는 칼날 잡기 방지(-1.5% 급락 차단) 및 갭 필터는 엄격히 유지된다.
- `RiskOffLossReentryGuard`의 당일 2회 이상 연속 손실(Soft Blacklist) 차단 기간도 동일하게 3시간 쿨다운 기준으로 일원화하여 모듈 간 정합성을 유지한다.
- 알트코인 포지션 사이징은 수수료 대비 실익을 보장하기 위해 `MIN_ALT_ALLOC_PCT`(10%, 120만원 기준 최소 12만원) 하한선과 `MAX_ALT_ALLOC_PCT`(15%) 상한선을 적용하며, 심야 세션(`NIGHT_SESSION_MAX_ALLOC_PCT`)도 10% 캡을 유지해 극소액 푼돈 진입을 원천 차단한다.
- **약세장(RISK_OFF) 알트코인 단타 적극 매수 정책 및 한도**:
  - 비트코인 레짐이 `RISK_OFF`(일상적 조정/약세)일 때도 유망 알트코인 단타 진입을 적극 허용하기 위해, 알트코인 단일 종목 최대 비중을 `StrategyPolicy.RISK_OFF_MAX_ALT_ALLOC_PCT`(기본 12.0%, 환경변수 지원) 및 `StrategyPolicy.RISK_OFF_MAX_ALT_BUDGET_KRW`(최대 200,000 KRW, 환경변수 지원)로 상향 적용한다.
  - 주문 예산 계산 시 레짐 총 투자 비중 상한에 따른 남은 가용 헤드룸(Headroom)을 사전 계산하여 자동 클램핑함으로써, 한도에 미세하게 걸쳐 주문이 전면 차단되는 현상을 방지하고 남은 한도 내에서 안전하게 부분 체결되도록 보장한다.
- **스윙 전략(SWING) 4H EMA20 추세 지지 진입 게이트**:
  - 스윙 포지션은 중기 추세 추종을 전제로 하므로, 진입 시점에 4시간봉 확정 20지수이동평균선(4H EMA20) 상단 지지(`현재가 >= 4H EMA20 * SWING_ENTRY_EMA20_BUFFER_RATIO`, 1.005, 즉 +0.5% 이상 지지 안착)가 필수 하드 게이트로 검증된다.
  - 진입 시 4H EMA20 +0.5% 미달(하향 이탈/역배열)인 종목은 로컬 및 AI 승인과 무관하게 신규 BUY를 원천 차단하여, 진입 직후 `SWING_TREND_STOP`(4H EMA20의 98.5% 미달 시 시장가 청산)과 최소 2.0%의 안전 마진을 유지하며 수 분 내 조기 청산되는 자가당착을 방지한다. 스크리너 단계에서도 4H EMA20 미달 후보를 사전 탈락시키며, 동일 5분 사이클 내 중복 평가를 피하기 위해 `runtime/swing_cache.py`로 캐싱한다.
  - `StrategyPolicy._MACRO_SHOCK_STATE`는 `RLock`으로 스레드 보호되며 스코프별 조기 해제 시 타 스코프(`global` 포함)를 교차 삭제하지 않는다. `TrailingStopTracker.reconcile_markets()`는 청산된 종목의 `strategy_modes`와 `auto_breakeven_active` 상태까지 함께 정리한다.
  - 4H 확정봉이 20개 미만인 경우 스윙 진입은 Fail-Closed로 차단된다.
- **약세장(RISK_OFF) 진입 안전 가드 강화**:
  - `RISK_OFF` 레짐에서는 로컬 룰 및 AI 단독 승인 모두 5분봉 상 반등 확정(`rebound_confirmed == True`), 호가 잔량비(`orderbook_ratio >= StrategyPolicy.RISK_OFF_MIN_ORDERBOOK_RATIO`, 1.00 이상), 최소 알파 점수 72점(심야 75점) 이상(`StrategyPolicy.ALPHA_BUY_THRESHOLD_RISK_OFF = 72`, `ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF = 75`), 그리고 MACD 가속도 양수(`slope > 0` 또는 `is_accelerating == True`)를 필수로 충족해야만 진입이 허용된다. 떨어지는 칼날 잡기, 매도벽 압박, 모멘텀 미완성 역추세 진입을 원천 차단한다.
- **타임스탑 청산 라벨링 세분화**:
  - 타임스탑(`TIME_STOP`) 청산 시 실현 손익률에 따라 사유를 명확히 분리 기록한다:
    * `+1.5% 이상`: `타임스탑 고수익익절 (PROFIT_TIMESTOP)`
    * `+0.2% ~ +1.5%`: `타임스탑 본전익절 (BREAKEVEN_TIMESTOP)`
    * `-0.5% ~ +0.2%`: `타임스탑 횡보청산`
    * `-0.5% 미만`: `타임스탑 추세이탈청산`
  - 확정 순이익 타임스탑 건은 쿨다운 매니저에 `PROFIT_TIMESTOP` / `BREAKEVEN_TIMESTOP`으로 전달되어 손절 카운트 증가 및 손절 쿨다운 페널티를 방지한다.
- **시장 국면(Regime) 연동 동적 유동 슬롯(Dynamic Slots) 및 자본 노출도(Exposure) 관리**:
  - 기존의 고정 슬롯 수량 칸막이(`max_open_positions`, `max_swing_positions`)의 비효율성을 해소하기 위해, 시장 레짐과 자본 노출도 중심의 동적 유동 슬롯 모드(`DYNAMIC_SLOTS_ENABLED`)를 지원한다.
  - **물리적 안전 상한선(Safety Ceiling)**: 아무리 강세장이라도 웹소켓/API 부하 및 동시 체결 지연을 방어하기 위해 최대 동시 보유 종목 수를 `StrategyPolicy.DYNAMIC_SLOT_SAFETY_MAX_POSITIONS`(기본 8개)로 엄격히 제한한다.
  - **레짐별 총 투자 허용 노출도(`REGIME_MAX_EXPOSURE`)**:
    - `BULL_TREND` (강세장): 자산의 최대 **90%**까지 적극 투자 허용 (현금 10% 버퍼 확보).
    - `NORMAL` (횡보/일반): 자산의 최대 **80%** 투자 (현금 20% 유동성 확보).
    - `RISK_OFF` (조정/약세): 자산의 최대 **70%**까지 주도주 집중 매수 허용 (현금 30% 버퍼 확보, 환경변수 `REGIME_RISK_OFF_MAX_EXPOSURE` 지원).
    - `CRASH` (급락/위기): 신규 BUY **0%** 전면 차단 (Fail-Closed).
  - **레짐별 스윙 진입 캡(`REGIME_SWING_CAP`)**:
    - `BULL_TREND`: 스윙 무제한 허용 (안전 상한 8개 및 총 노출도 90% 내에서 자율 확장).
    - `NORMAL`: 스윙 최대 **4개** 허용.
    - `RISK_OFF`: 비쇼크 구간에서 RS 주도주(+1.5% 이상) 스윙 최대 **2개** 허용 (매크로 쇼크 발동 시 전면 차단).
  - **스윙 과열 상투 추격 차단**:
    - `MarketScreener.scan_swing_markets()`는 당일 등락률이 `StrategyPolicy.SWING_MAX_CHANGE_RATE`(15%)를 초과한 급등 종목을 후보에서 제외한다.
    - `evaluate_swing_trend_entry()`는 4H EMA20 상단 지지(+0.5% 이상)와 함께 과열 이격 상한(`StrategyPolicy.SWING_MAX_4H_EMA20_DISPARITY`, 4H EMA20 대비 +15% 초과)을 검증해 고점 추격 진입을 차단한다.
    - `entry_signal(entry_type="SWING")`은 1H/4H 추세와 함께 5분봉 단기 과열 상한(`StrategyPolicy.SWING_MAX_RSI = 70.0`, `StrategyPolicy.SWING_MAX_PCT_B = 0.75`) 및 직전 12봉 전고점 대비 최소 눌림 이격(`StrategyPolicy.SWING_MIN_DISTANCE_BELOW_HIGH = 0.003`, 0.3%)을 검증해 5분봉 꼭짓점(0.00%) 추격을 차단한다.
- **스마트 오더 체결(Smart Order Placement) 및 매수 호가 적극성 정책**:
  - 상승장에서 양봉 추세 시 매수 호가 내림(`floor`) 지정가가 체결되지 못하고 3분 타임아웃(`clean_stale_orders`)으로 취소되는 결함을 방지하기 위해 스마트 테이커 조건을 현실화한다.
  - 고알파(`alpha_score >= 65`), 모멘텀 돌파(`MOMENTUM_BREAKOUT`), 신규상장(`NEW_LISTING`) 또는 고확신 매수 셋업의 경우, 호가 스프레드가 0.50% 이내이고 최우선 매도호가(Ask 1)가 현재가 대비 0.50% 이내이면 최우선 매도호가로 제출하여 즉시 체결을 유도한다.
  - 오더북 잔량 충격 검증(`evaluate_buy_orderbook_impact`) 및 슬리피지 한도 가드는 그대로 유지되어 무분별한 시장가 슬리피지를 원천 차단한다.
- **사이클당 최대 분석 종목 수(`MAX_CYCLE_MARKETS`) 상한 캡 및 대시보드 핫리로드 정책**:
  - 1회 5분 매매 사이클에서 AI 심층 분석을 수행할 최대 마켓 수(상한 캡)를 공통 환경변수(`MAX_CYCLE_MARKETS`) 및 대시보드 웹 UI(공통 설정 모달의 스크리닝 탭)에서 사용자가 동적으로 제어한다.
  - **보유 종목 우선 보장**: 상한 적용 시 현재 보유 중인 종목(`held_markets`)을 1순위로 무조건 보장하고, 남은 슬롯을 스크리너 상위 종목으로 채워 포지션 감시 및 청산 안전성을 Fail-Closed로 완벽 보장한다.
  - **유연한 설정 범위**: `0` 설정 시 제한 없이 전수 분석(약 18~20개)을 수행하며, 양수(권장: `10`) 설정 시 AI 무료 쿼터 절감 및 5분 주기 초과를 방지한다.
  - **거래소 격리 및 우선순위**: 업비트 전용 환경변수(`UPBIT_MAX_CYCLE_MARKETS`)가 명시된 경우 이를 최우선 적용하고, 미설정 시 공통 `MAX_CYCLE_MARKETS` 설정을 따른다.
- **사용자 수동 매수 종목 보호 및 고아 포지션 자동 입양 차단 정책**:
  - 거래소 잔고에 존재하더라도 주문 저널(`order_journal`)에 유효한 봇 매수 체결(bid `FILLED`/`DONE`) 기록이 없는 종목은 절대로 `TrailingStopTracker`에서 자동 입양(`Auto-Adopt`)하지 않는다.
  - 주문 저널 상 전량 매도 완료(ask `FILLED`, non-partial)된 이후 사용자가 재차 수동 매수한 종목 역시 봇 관리 포지션에서 완전 제외된다.
  - `position_guard`는 주문 저널을 단일 진실 공급원(SSOT)으로 삼아, 저널의 활성 매수 체결이 없는 종목에 대한 실시간 손절·익절·타임스탑·트레일링스탑 매도 주문 생성을 원천 차단(Fail-Closed)한다.
- **메이저 코인(BTC/ETH/SOL) 스윙 분할익절 현실화 및 자동 본전 보장(Auto Break-Even) 스탑 정책**:
  - **스윙 메이저 분할익절 현실화**: BTC, ETH, SOL 등 대형 메이저 코인이 중기 스윙(SWING) 모드로 진입했을 때, 비현실적인 고목표(+8.0%)로 인해 수익 반납 후 손실로 전환되는 현상을 방지한다. 메이저 스윙은 1차 분할익절 `+2.5%`(수량 40%), 2차 분할익절 `+5.0%`(수량 30%), 트레일링 개시 `+2.5%`(고점 대비 1.2% 반락 시 시장가 청산), 본전 스탑 마진 `+0.5%`를 적용한다.
- **전 전략 공통 및 스윙 세분화 자동 본전 보장(Auto Break-Even) 정책**: 단타는 고점 `+3.0%`(`AUTO_BREAKEVEN_TRIGGER_PCT`) 도달 시 `+0.5%`(`BREAKEVEN_STOP_PCT`), 메이저 스윙은 고점 `+1.8%`(`SWING_MAJOR_AUTO_BREAKEVEN_TRIGGER_PCT`) 도달 시 `+0.5%`(`SWING_MAJOR_BREAKEVEN_STOP_PCT`)를 적용한다. 알트 스윙은 조기 털림을 막기 위해 고점 `+5.0%`(`SWING_ALT_AUTO_BREAKEVEN_TRIGGER_PCT`) 도달 시 `+0.5%`(`SWING_ALT_AUTO_BREAKEVEN_STOP_PCT`)로 락인하고, 1차 분할익절(`+8.0%`) 체결 확정 이후에만 `+1.5%`(`SWING_BREAKEVEN_STOP_PCT`)로 상향한다. 모든 경로(`TrailingStopTracker`, `RealtimeRiskEngine`, `TradingRuntime`, `QuantBacktester`)는 `StrategyPolicy.get_auto_breakeven_trigger_pct()` / `get_breakeven_stop_pct()` 단일 헬퍼를 공유한다.
  - **스윙 실시간 휩소 완충 복구**: `calculate_realtime_severe_drop_threshold()`로 스윙 포지션의 급락 즉시 우회 임계치를 `-7.0%`(`SWING_SEVERE_DROP_PCT`)로 분리하여 기본 손절(`-5.5% ~ -7.0%`) 구간에서 3초/5틱 휩소 검증이 정상 동작하도록 한다(`-7.0%` 초과 급락 및 `-8.0%` 하드스탑은 즉시 청산).
  - **4H 추세 이탈 청산 정교화**: `evaluate_swing_trend_exit(..., candles_1h=..., confirm_with_1h=True)`는 직전 4H 확정봉 종가가 `4H EMA20 * 0.985` 미만이면 즉시 청산하고, 장중 가격만 이탈한 경우 1H 확정봉 20개 이상이 확보되면 직전 1H 확정봉 종가가 `1H EMA20` 미만일 때만 추세 이탈 청산을 확정한다(1H 확정봉 지지 유지 시 보류).
  - **스윙 단타 잔재 제거 (`TradingCycleEngine`)**: `SWING_ONLY_MODE` 또는 스윙 후보는 `SHAKEOUT_SWEEP`/`RECOVERY_REBOUND` 우회 평가·선택을 차단하고, 후단 `%B` 상한(`SWING_MAX_PCT_B=0.75`; RS 주도주 단타도 `entry_signal`과 동일하게 최소 `0.75`, `MOMENTUM_BREAKOUT`만 `0.90`), `RISK_OFF` 가드(`SWING_MTF_ALPHA_ENABLED` 기준 `65`/`rolling_rs_composite` 우선 참조, 롤백 시 `60`/`cand_rs`, `RS >= +1.5%`), `NORMAL/SIDEWAYS` 단타 손절 캡(`-1.5%`), 보유 스윙 `target_price` 폴백(`+2.5%` / `+8.0%`)을 단타와 분리하며, 두 번째 `evaluate_swing_entry_cached()` 호출에도 `candles_1h`를 일관 전달한다.
  - **체결 기록 결측 및 백테스트 정렬 버그 수정**: `OrderFillProcessor`는 `trailing_tracker.clear()` 이전에 진입 시각과 `current_btc_regime`을 확보해 `hold_duration_min`, `bars_held`, `entry_time`, `exit_btc_regime`을 거래 메모리에 기록한다. `QuantBacktester.run_portfolio_backtest()`는 `sig.get("alpha_score", sig.get("score", 0.0))`으로 후보를 알파 점수 내림차순 정렬하고 스윙 본전·4H 추세 이탈 기준을 실거래와 동기화한다.
  - **`hard_gate_atr` 복구 및 저가 코인 지표 정밀도 보정**: `calculate_composite_alpha_score()`가 `factor_breakdown`에 `atr`·`atr_pct`를 기록해 비메이저 알트 극저변동성(`ATR% < 0.25%`) 차단 게이트를 복구하고, `_round_indicator_value()`로 가격대별 반올림 자릿수(100원 이상 2자리, 1원 이상 4자리, 0.01원 이상 6자리, 미만 8자리)를 적용해 저가 알트코인의 MACD·ATR·VWAP·BB·샹들리에 값 소실(`0.0`)을 방지한다.
  - **스윙 스크리너 호가·4H Fail-Closed 필터**: `MarketScreener.scan_swing_markets()`는 `self._exchange_name()`으로 거래소 스코프를 정확히 읽고, 4H 확정봉 미확보·조회 실패 시 Fail-Closed로 제외하며, 일반 스크리너와 동일한 호가 스프레드·`max_tick_ratio`·상위 5호가 유동성(2,000만 원) 필터를 통과한 종목만 반환한다.
  - **지정가 미체결 재정정 허용 계획가 버퍼**: 최초 지정가 제출가(`order_price`)는 지지선 `entry_price`를 유지하고, 스윙 또는 고확신(`alpha >= 65`, `MOMENTUM_BREAKOUT`, `NEW_LISTING`)이면서 호가 스프레드가 `0.50%` 이내일 때만 `calculate_planned_entry_price_cap()`으로 최대 `LIMIT_ORDER_CHASE_BUFFER_PCT`(`+0.15%`) 이내의 재정정 상한(`planned_entry_price`)을 부여한다. 스마트 호가 및 `requote_pending_orders()`의 `planned_entry_price` 상한 초과 금지 불변식은 그대로 유지된다.
- **BTC 1D EMA60 거시 레짐 스위치 및 1H 과매도 평균회귀(MEAN_REVERSION) 관찰/소액 모드**:
  - `UpbitAPI.get_daily_candles(count=200)`(워밍업 오차 축소를 위한 단일 요청 상한 200봉)와 `classify_btc_macro_regime()`으로 BTC 확정 일봉 종가와 `1D EMA60`(`MACRO_BTC_EMA_PERIOD=60`)을 비교해 사이클당 1회 거시 레짐을 판정한다(`MACRO_BULL` / `MACRO_BEAR` / `MACRO_UNKNOWN`). 기존 로그·DB·테스트 계약을 보존하기 위해 내부 반환·감사 키 이름(`ema100`, `btc_1d_ema100`)은 유지하고, `macro_regime.ema_period`로 실제 적용 기간을 기록한다.
  - 일봉 캐시는 `(market, "1d", count)`별로 최대 3,600초 동안 재사용하며 09:00 KST(UTC 자정)에 만료된다. 전환 뒤 첫 판단은 `/v1/candles/days`에서 다시 조회하며, 전환 전 요청의 응답이 전환 후 도착하면 폐기한다. 조회 실패·확정봉 60개 미만 시 `MACRO_UNKNOWN`으로 처리해 신규 추세 스윙 BUY를 차단하고 기존 포지션 보호 청산을 유지한다.
  - 감사 기록의 시작 시각은 종가와 EMA 계산에 사용한 최신 확정봉의 시작 필드에서 읽으며, 마감은 그 시각으로부터 24시간 뒤다. 시작 필드를 읽을 수 없으면 두 시각을 비운다.
  - 기본 활성화(`MACRO_REGIME_SWITCH_ENABLED=true`, `UPBIT_MACRO_REGIME_SWITCH_ENABLED=false`로 해제 가능) 상태에서 `MACRO_BEAR`/`MACRO_UNKNOWN` 구간이면 신규 추세 스윙 진입을 `MACRO_BEAR_SWING_BLOCK`으로 차단한다. 이 감사 페이로드에는 사후 분석을 위해 평균회귀 평가 결과(`mr_evaluated`, `mr_reject_reason`, `mr_rsi_wilder`, `mr_bb_z`, `mr_btc_7d_change_pct`)를 함께 기록한다.
  - `MR_ENABLED=true`일 때 하락장에서 `mean_reversion_signal_1h()`(1H 확정봉 Wilder RSI(14) ≤ 25, BB(20) z-score ≤ -2.0, 횡보장 `|BTC 7d| ≤ 8.0%`, 확정 양봉 반등, 호가 매도벽 및 BTC CRASH/매크로 쇼크 차단, 손절 `clamp(2.0 × ATR_1H, 1.5%, 6.0%)`, 목표 `1.5R`)를 평가한다. 차단 조건에 걸려도 1H 확정봉이 25봉 이상이고 가격이 유효하면 관찰용 `rsi_wilder`, `bb_z`, `atr_1h`를 실제 값으로 산출해 기록하며(`allow_buy=False` 유지), 기본은 **관찰/Shadow 모드(`MR_ENFORCEMENT_ENABLED=false`)**로 `strategy_decisions` 감사 DB에 `SHADOW_MR_BUY`만 기록하고 실주문을 막는다. `UPBIT_MR_ENFORCEMENT_ENABLED=true` 명시 승인 시에만 최대 비중 `10%`(`MR_MAX_ALLOC_PCT`)·최대 `2`슬롯(`MR_MAX_OPEN_POSITIONS`) 소액 실주문과 전용 청산(`MR_TP` 전량 익절, `MR_TIME_STOP` 30시간 타임스탑, `-6.5%` 하드스탑)이 동작한다.
  - 사후 성과는 읽기 전용 CLI `scripts/mr_shadow_report.py`로 `SHADOW_MR_BUY` 이후 1H/4H/12H/24H/30H 수익률 및 MFE/MAE를 점검한다.
  - **관찰 전용 `MACRO_RECOVERY` 스윙 로그(`SHADOW_RECOVERY_SWING`, 안 B)**: 실거래 `allow_trend_swing` 계약과 `MACRO_BEAR_SWING_BLOCK` 차단은 그대로 유지한다. `StrategyPolicy.MACRO_RECOVERY_SHADOW_ENABLED=true`(환경변수 `UPBIT_MACRO_RECOVERY_SHADOW_ENABLED=false`로 해제 가능) 상태에서 `1D 종가 < EMA60`이면서 `1D 종가 >= EMA20`, `BTC 7d > 0`, `EMA20` 전일 대비 기울기 `> 0`이면 `classify_btc_macro_regime()`이 관찰 보조 필드(`recovery_eligible`, `btc_1d_ema20`, `ema20_gap_pct`, `ema20_slope_1d`, `recovery_reason`)를 제공한다. `TradingOrchestrator.select_target_markets()`는 표본 누락 방지를 위해 목록에 없는 메이저(`KRW-BTC`, `KRW-ETH`, `KRW-SOL`)만 `candidate_type="RECOVERY_OBSERVE"`로 후미에 덧붙이고, `TradingCycleEngine.process_entry_gating()`은 해당 마커를 MR·AI·실주문 경로에 넘기지 않고 `evaluate_swing_trend_entry()` + `calculate_swing_dynamic_exit_plan()` 결과를 4H 확정봉당 1회 `SHADOW_RECOVERY_SWING`(`MACRO_RECOVERY_OBSERVE`)으로 기록한 뒤 즉시 반환한다(일반 MR/held 후보가 거시 차단되는 경우에도 기존 `MACRO_BEAR_SWING_BLOCK`과 병행 기록, BTC 급락·매크로 쇼크 중에는 관찰 기록 생략). 사후 성과는 읽기 전용 CLI `scripts/recovery_shadow_report.py --db data/upbit/trading.db [--fetch-outcomes] [--majors-only] [--no-dedup]`로 조회한다(`(market, completed_4h_utc)` 중복 제거 기본 적용, 최대 15일/90봉 4H 캔들 기준 SL/TP/MFE/MAE 집계).
  - **관찰 전용 `MACRO_BEAR` 알트 RS 주도주 로그(`SHADOW_BEAR_RS_ALT`, 기본 비활성 opt-in)**: 실거래 `allow_trend_swing` 계약과 `MACRO_BEAR_SWING_BLOCK` 차단은 그대로 유지한다. `StrategyPolicy.MACRO_BEAR_RS_ALT_SHADOW_ENABLED=false`(환경변수 `UPBIT_MACRO_BEAR_RS_ALT_SHADOW_ENABLED=true`로 명시 활성화) 상태에서 `MACRO_BEAR`/`MACRO_UNKNOWN` 구간(단, `BTC CRASH`/매크로 쇼크 제외)일 때 `MarketScreener.scan_bear_rs_alt_observe_markets()`가 기존 `ticker_seed`를 재사용해 메이저 3종·스테이블·유의·보유·수동 보호를 제외한 알트(`RS >= +2.0%`, `+0.5% <= 당일 등락률 <= +15.0%`, `24h 거래대금 >= 100억 원`) 상위 `3`개를 `candidate_type="BEAR_RS_ALT_OBSERVE"`로 후미에 덧붙인다. `src/runtime/shadow_bear_rs.py`(`record_shadow_bear_rs_alt`)와 `src/runtime/entry_gating.py`의 이중 Fail-Closed 가드로 거시 스위치 비활성·`MACRO_BULL` 전환 시에도 MR·AI·실주문 경로 진입을 원천 차단하며, 호가(스프레드·틱 비율·상위 5호가 2,000만 원) 및 4H 정배열(`MACRO_BEAR_RS_ALT_REQUIRE_4H_TREND=true`) 통과 시 `ticker_rs_24h`와 `rolling_rs_composite`를 함께 `SHADOW_BEAR_RS_ALT`(`MACRO_BEAR_RS_ALT_OBSERVE`)로 4H 확정봉당 1회 기록한다. 사후 성과는 읽기 전용 CLI `scripts/bear_rs_shadow_report.py --db data/upbit/trading.db [--fetch-outcomes]`로 조회한다.
  - **동적 TP/SL 영속화 및 `MACRO_BEAR` 전용 후보 스캔**: `TrailingStopTracker`는 `dynamic_stop_losses`, `dynamic_targets`, `runner_markets`를 상태 파일에 원자 저장·복원(`update_dynamic_exit()` 호출 시 즉시 저장)해 재시작 후에도 평균회귀 목표/손절과 AI 동적 보호선이 유지된다. `MarketScreener.scan_mean_reversion_markets()`는 `MACRO_BEAR`/`MACRO_UNKNOWN` 구간(단, `BTC CRASH`/매크로 쇼크 제외)에서 하락폭 우선(-25% 미만 칼날·+2% 초과 상승·유의/스테이블(`KRW-USDS`/`KRW-RLUSD` 포함)/수동 보호/호가·유동성 미달 제외, `major_bonus=1.0`, `0.5 * log10(acc_trade_price_24h)`)으로 평균회귀 후보를 선별하고 스캔 요약 로그를 남기며, `TradingOrchestrator.select_target_markets()`가 `macro_regime_state`에 따라 스윙 스캔 대신 MR 후보를 우선 공급한다.
  - **알트코인 스윙 모드 유지**: 고베타 알트코인은 기존의 높은 추세 목표(1차 `+8.0%`, 2차 `+15.0%`, 트레일링 드롭 4.0%)를 유지하여 큰 추세를 추종하되, +3.0% 도달 시 자동 본전 스탑 락인을 통해 하방 리스크를 통제한다.
- **강세장(BULL_TREND) 손익비 정상화 및 알트코인 휩쏘(Whipsaw) 방어 정책**:
  - 강세장에서 승률 대비 계좌 손실이 발생하는 손익비 역전(익절 +2.4% vs 손절 -4.2%)과 타이트한 손절선(-2.0%)으로 인한 조기 털림을 해결하기 위해 대세 상승장 파라미터를 전면 현실화한다.
  - **손절선 완화**: `StrategyPolicy.BULL_STOP_LOSS_PCT`를 `3.5%`(-3.5%)로 확장하여, 상승 추세 중의 지극히 정상적인 -2%~-3% 알트코인 눌림목(흔들기)에서 털리지 않고 2차 반등 파동을 추종하도록 안전 마진을 확보한다. 실시간 급락 틱 즉시 손절 임계치(`severe_drop_threshold`)도 `0.950`(-5.0%)으로 동기화하여 2회 틱 휩쏘 검증을 보장한다.
  - **추세 익절 상향**: 1차 분할익절 `+5.0%`(`BULL_PARTIAL_TP_1_PCT`), 2차 분할익절 `+10.0%`(`BULL_PARTIAL_TP_2_PCT`), 트레일링 스탑 개시 `+5.0%`(`BULL_TRAILING_START_PCT`), 트레일링 드롭 `2.5%`(`BULL_TRAILING_DROP_PCT`)를 적용하여 조기 푼돈 청산을 방지하고 손익비 1.4~2.8 이상을 구조적으로 확보한다.
  - **타임스탑 유예 확대**: `BULL_TIME_STOP_SECONDS`를 `14,400초`(4시간), `BULL_TIME_STOP_MAX_HOLD_SECONDS`를 `21,600초`(6시간)로 연장하여 상승장 수렴 및 횡보 구간에서의 섣부른 조기 투매를 원천 차단한다.
  - **스크리너 주도주 엄선**: 비트코인 대비 상대강도가 -1.0% 이상 뒤처지는 역행 약세 알트코인에 감점을 부여하여 주도주 위주로 후보를 선별한다.
- **잡매매(과잉 매매·가짜 돌파) 원천 차단 및 고확신 진입 필터 대폭 강화 정책**:
  - **알파 임계값 전면 상향 (A급 셋업 엄선)**:
    - 상승장(`BULL_TREND`): 기존 55점에서 **72점**으로 대폭 상향.
    - 일반/횡보장(`NORMAL`): 기존 55점에서 **70점**으로 상향.
    - 로컬 자율 매수(`LOCAL_AUTONOMOUS_BUY_MIN_ALPHA`): 기존 55점에서 **75점**으로 상향.
    - 심야 세션: 상승장 **75점**, 일반장 **78점**으로 상향.
  - **모멘텀 돌파(`MOMENTUM_BREAKOUT`) 조건 엄격화**:
    - 직전 고점 탐색 기간: 기존 4봉(20분)에서 **12봉(60분 = 1시간 전고점)**으로 확대하여 잔파동 노이즈 돌파 차단.
    - 최소 거래량 배수: 기존 1.15배에서 **1.20배 이상** 유의미한 거래량 폭발 돌파만 인정.
    - 돌파 알파 허들: 상승장 **75점**, 일반장 **72점**, 심야 **78점**으로 상향.
  - **피뢰침(윗꼬리) 덤핑 캔들 차단 강화**:
    - `MAX_UPPER_SHADOW_RATIO`를 기존 0.60(60%)에서 **0.35(35%)**로 강화하여 윗꼬리 매도벽 압박 캔들 즉시 매수 차단.
  - **개미털기 역매수(`SHAKEOUT_SWEEP`) 엄격화**:
    - 전저점 탐색 구간: 기존 12봉(60분)에서 **24봉(120분 = 2시간 전저점)** 유의미한 스윕으로 확대.
    - 최소 거래량 배수: 기존 1.3배에서 **1.6배**로 상향.
    - 알파 임계값: 상승장 **70점**, 일반장 **70점**, 약세장 **75점**으로 상향.
  - **푼돈 조기 청산 방지 및 타임스탑 정상화**:
    - `TIME_STOP_MAX_HOLD_SECONDS`: 기존 180분에서 **240분(4시간)**으로 확대.
    - 수익권 종목은 본전 보장(Auto Break-Even) 스탑을 걸고 목표가(+4% 이상) 및 트레일링까지 추세를 끝까지 추종하며, 단순 횡보를 이유로 +0.2% 푼돈에 조기 청산하지 않음.
    - 1시간봉 추세(`1H >= EMA20 * 0.985`) 및 지지선이 유지되는 경우, 정규 손절선 도달 전까지 시간 경과만으로 성급하게 시장가 손절(-1%대)하지 않도록 보호.
- **개미털기(SHAKEOUT_SWEEP) 유동성 스윕 역매수 및 스마트 재진입 정책**:
  - 세력의 스탑 헌팅(전저점·지지선 순간 이탈 후 급반등)을 역이용하여 바닥에서 저점 매수하는 독립 경로(`SHAKEOUT_SWEEP`)를 지원한다.
  - **하락 칼날 배제 및 턴어라운드(반등 기미) 필수 검증**:
    - 스크리너 단계: 24h 거래대금 30억 원 이상(`acc_price_24h >= 30억`), 당일 최저가 대비 **+1.2% 이상 반등 확인**(`bounce_from_low >= 0.012`), 당일 고점 대비 -15% 초과 폭락 칼날 종목 배제. 저점 부근에서 신저가를 파고드는 하락 진행 중인 종목을 원천 차단.
    - 전략 엔진 단계: 연속 음봉 폭락 지속 칼날 차단, 양봉 또는 몸통 대비 아랫꼬리가 월등히 긴 망치형 반등 캔들 및 캔들 중간값 회복(`turnaround_passed`)을 필수로 검증하여 확실한 반등 기미가 있는 종목만 진입 허용.
  - **정량 검증 요건**: 직전 12개봉(60분) 최저점 하향 이탈 후 종가 재탈환(`reclaim >= 100.1%`), 캔들 아랫꼬리 비율 50% 이상(`lower_shadow >= 50%`), 윗꼬리 25% 이하(`upper_shadow <= 25%`), 거래량 1.3배 이상 폭증, RSI 30.0 이상, %B 0.10 이상을 동시 충족해야 한다.
  - **초타이트 손절 및 손익비 극대화**: 손절선은 스윕 캔들 최저점 바로 아래(`sweep_low * 0.995`)로 설정하되 -1.0%~-2.0% 범위로 클램프하여, 세력의 추가 폭락 발생 시 1%대 미세 손실로 칼손절 탈출한다. 목표가는 최소 +4.0% 및 손익비 1:2.0 이상을 구조적으로 확보한다.
  - **손절 후 스마트 재진입(Shakeout Reclaim)**: 손절 1회 후 쿨다운 중이더라도, 현재가가 직전 손절가 이상으로 강력히 복귀하고 스윕 신호가 확인되면 쿨다운을 유예하고 즉시 본전 회복 재진입을 허용한다. 단, 당일 손절 2회 누적 시에는 일일 손절 한도를 엄격히 유지(Fail-Closed)한다.
  - **BTC CRASH 면역**: BTC가 `CRASH` 레짐일 때는 연쇄 폭락 방지를 위해 신규 BUY가 전면 차단된다.
- **실시간 마켓 스크리너 고도화 (주도주 포착 및 유동성 집중)**:
  - **최대 등락률 상한선(`MAX_CHANGE_RATE`) 하향 및 선취매 정책**: 10% 이상 이미 급등한 코인을 꼭지에서 추격 매수(상투 잡기)하여 손실을 보는 현상을 원천 차단하기 위해 기본값을 **+6.0%**로 대폭 하향 적용. 오르기 전 바닥/수렴 구간이나 확실한 눌림목에서만 선취매하도록 스크리너와 AI 프롬프트가 강제함.
  - **거래대금 순위(Liquidity Power) 보너스**: KRW 마켓 24h 거래대금 순위에 따라 TOP 3(+80점), TOP 10(+50점), TOP 20(+25점) 보너스 및 거래대금 규모별 승수(1.15~1.30배)를 적용하여 돈이 몰리는 시장 주도주가 스크리너 최상위에 랭크되도록 전면 개선.
  - **모멘텀 랠리 가중치 확장**: 당일 상승률 +6%~+15% 주도주 구간에 2.2배, +15%~+25% 고변동 랠리 구간에 1.8배 가중치를 부여.
- **Gemini AI 일일 쿼터 가드 및 Fail-Closed 정책**:
  - Google AI Studio 무료 티어(Flash-Lite 모델당 500 RPD, 총 1,000 RPD) 환경에서 Google 429 에러를 방지하고 잔여 쿼터를 최대한 활용하기 위해, 평시 신규 BUY 안전 임계치를 **95%**(Flash-Lite 모델당 475회, 일일 총 950회)로 상향 적용한다.
  - 긴급 탈출 및 보유 포지션 보호(TP/SL/트레일링)는 **98%**(Flash-Lite 490회, 총 980회)까지 허용하며, 쿼터 소진 시 신규 BUY는 fail-closed로 전면 차단하되 보유 포지션 관리는 로컬 퀀트 알고리즘 엔진으로 영속 유지한다.
  - **실패 응답 네거티브 캐싱 (Negative Caching)**: 외부 API 호출 실패(`http_error`, `503`, `timeout` 등)로 인한 fail-closed 발생 시, 해당 종목/조건에 대한 실패 결과(HOLD)를 **300초(5분, 1개 사이클)** 동안 캐싱하여 동일 사이클 내 반복 호출 및 폭풍 재시도를 방지한다. 보유 포지션 평가 및 스크리너 랭킹 예외 시에도 300초 네거티브 캐시를 적용한다.
  - **서버 에러(500/502/503/504) 및 타임아웃 120초 단기 쿨다운**: 구글 서버 일시 장애 시 120초간 해당 모델을 쿨다운 등록하여, 동일 사이클 내 10개 종목 전체가 503을 맞거나 차순위 모델로 연쇄 폴백(호출수 2배 가속)하는 현상을 차단한다.
  - **모델 쿨다운 중복 등록 및 반복 경고 로깅 억제**: 이미 유효한 쿨다운이 활성화된 모델에 대해 매 사이클 또는 종목별 검증마다 반복적으로 `set_model_cooldown` 경고 로그가 발생하는 오버헤드를 방지한다. 동일 사유로 기존 만료 시각이 유지되거나 더 긴 쿨다운(예: 일일 한도 도달 PT 자정 쿨다운)이 적용 중인 경우 재등록과 중복 로깅을 즉시 억제하고 안전하게 차순위 모델을 우선 호출한다.
  - **AI Direct Entry 자율 매수 승인 및 최소 알파 기준 (기본 활성화, 55점)**: 로컬 퀀트 관망 종목이더라도 Gemini가 차트·수급 심층 분석을 통해 매수를 추천할 경우 AI 단독 자율 진입(`ENABLE_AI_DIRECT_ENTRY=true`)을 허용하며, 분석 요청 최소 알파 기준선을 **55점**(`StrategyPolicy.AI_DIRECT_ENTRY_MIN_ALPHA`)으로 적용하여 잠재력 높은 코인의 AI 역발상 저점 매수 기회를 극대화한다.
  - **AI 진입 및 스크리너 캐시 주기 최적화 및 핫 리로드**:
    - **진입 판단 캐시 (`GEMINI_ENTRY_CACHE_SEC`)**: 5분(300초) 매매 사이클 경계에서 실행 지연(1~5초)으로 다음 사이클에 캐시가 매번 만료되는 현상을 방지하기 위해 안정 구간(`HOLD` 및 가격 변동 0.5%·거래량/호가 잔량 10% 미만) 캐시 기본값을 **600초(10분)**로 설정한다. 같은 봉에서도 `BUY`는 재분석하며, 동일 5분봉 키 캐시는 최대 300초·안정 구간 키 캐시는 `GEMINI_ENTRY_CACHE_SEC`(기본 600초)를 적용한다. 캐시 적중 시 `GeminiTelemetry`와 `AIProviderTelemetry`(설정된 경우) 양쪽에 동기 기록한다.
    - **스크리너 랭킹 (`screener_rank`) 및 보유 포지션 감시 (`evaluate_holding_position`) Groq 1순위 라우팅**: `UPBIT_GROQ_API_KEY`가 설정된 경우(공용 `GROQ_API_KEY` 폴백 금지) `rank_candidate_markets()`는 Groq(`task="screener_rank"`, `reasoning_effort="low"`)를, `evaluate_holding_position()`은 Groq(`task="holding_eval"`, `for_emergency=True`, `reasoning_effort="medium"`)를 1순위로 호출하고, 미설정·실패·쿼터 소진 시 기존 Gemini 경로로 자동 폴백한다. 공유 `GroqProvider` 캐시로 `requests.Session` 커넥션 풀을 재사용한다.
    - **Gemini 폴백 모델 통일**: `MACRO`/`BRIEFING` 기본 폴백과 동적 모델 탐색에서 503·타임아웃 전패 모델(`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-4-hydrogen`)을 배제하고 안정 Flash-Lite 2종(`gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`)으로 통일한다. 신규 BUY(`TRADING_MODELS`)는 구체 Flash-Lite(`3.5` → `3.1`) 중 1개 이상이 `ListModels`에 존재할 때만 `gemini-flash-lite-latest`를 최후(3순위) 폴백으로 공식 허용한다(구체 모델 부재·`latest` 단독 시 `required_model_unavailable` fail-closed 차단 유지).
    - **BUY 전용 2중 합의 검증 (관찰/Shadow 모드, 기본 비활성화)**: `AI_BUY_CONSENSUS_SHADOW_ENABLED=true`일 때만 `TradingCycleEngine.process_entry_gating()`의 최종 `BUY` 확정 건(HOLD·차단 건 미호출)에 대해 `src/buy_consensus_shadow.py`가 비블로킹 백그라운드 워커(Bounded Queue `maxsize=16`)로 Groq(`UPBIT_GROQ_API_KEY` 전용, `task="entry_eval"`, `reasoning_effort="medium"`, 평시 95% 쿼터 가드) 독립 2차 검증을 수행하고 `data/upbit/buy_consensus_shadow.jsonl`에 기록한다. 확증 편향 방지를 위해 Gemini 결론(`ACTION`/`REASON`/`ALPHA_SCORE`)과 계좌·민감 키를 제외한 Blind 공개 지표 스냅샷만 전달하며, 오류·타임아웃·쿼터 소진은 `FAILED_*`로 분리하고 실거래 주문·가격·비중·fail-closed 게이트에는 일체 개입하지 않는다. `scripts/buy_consensus_report.py`로 `AGREE_BUY` vs `VETO_HOLD` 사후 성과(1H/4H 순수익률, MFE/MAE)와 승격 기준을 비교한다.
    - **스크리너 랭킹 캐시 (`GEMINI_RANK_CACHE_SEC`)**: 기본값을 1,800초(30분)에서 **900초(15분)**로 단축하여 시장 주도주 및 유망 코인을 더 신속하게 갱신한다. 레짐이 바뀌면 순위 및 종목별 점수를 재사용하지 않고, 순위 캐시 사용 시 현재 후보 데이터를 유지한다.
    - **대시보드 실시간 Hot-Reload 연동**: 대시보드 설정 모달에 `🤖 AI 자율권 & 캐시` 탭을 통해, 사이클당 분석 후보 수(`MAX_AI_CANDIDATES_PER_CYCLE`), 캐시 주기 등을 봇 재시작 없이 웹 UI에서 즉시 변경·저장·적용 가능하도록 일원화.
  - **24시간 쿼터 페이싱(Pacing) 및 유연한 AI 분석 상한 (기본 3개, 최대 4개)**: PT 자정까지 남은 시간과 잔여 쿼터를 실시간 계산하여 사이클당 허용량을 조절하되, 유망 종목 동시 발생 시 2개에 갇히지 않고 최대 3~4개까지 AI 심층 분석을 수용(`max_ai_candidates = max(1, min(4, default_max_ai))`, `ideal_per_cycle >= 2.5` 시 4개, `ideal_per_cycle >= 1.8` 시 3개 허용)하여 매수 기회를 극대화한다. 잔여 예산 축소 시 자동으로 2개 ➜ 1개로 압축하여 95% 안전선을 완벽히 보호한다.
  - **보유 포지션 평가 LOSS_ALERT 간격 정상화 (300초)**: 손익 -2% 이하(`LOSS_ALERT`) 재평가 간격을 기존 60초에서 **300초(5분)**로 상향하여, 로컬 손절/트레일링 스탑에 1차 안전을 위임하고 동일 사이클 내 불필요한 반복 AI 호출 낭비를 방지한다.
  - **로컬 퀀트 자율 매수 적극성 복원 (기준 55점·정상 비중 100%)**: 24시간 쿼터 페이싱으로 인해 사이클당 AI 분석 상한에 들지 못했거나 일일 AI 쿼터가 소진된 경우에도, 로컬 퀀트 룰이 명확히 매수를 승인(`allow_buy=True`)하고 시스템 정규 알파 기준인 55점 이상(`StrategyPolicy.LOCAL_AUTONOMOUS_BUY_MIN_ALPHA`)을 충족하면 AI 승인 없이 즉시 매수를 집행한다. 매매 공격성을 복원하기 위해 진입 비중은 100% 정상 비중(`LOCAL_AUTONOMOUS_BUY_ALLOC_RATIO = 1.00`)으로 전액 집행하며, 쿨다운 해제·BTC 정상·WebSocket 정상·음봉 급락 배제 등 기본 다층 안전망(`base_safety_passed`)을 엄격히 통과한 경우에만 발동한다.
- **적극적 매매 전환 및 볼린저 밴드·전고점 마진·스크리닝 요건 전면 완화 정책**:
  - **볼린저 밴드 과열 상한 완화**: %B 상한을 일반장 `0.80`(`PCT_B_MAX`), 약세장 `0.85`(`PCT_B_MAX_RISK_OFF`)로 전격 완화하고, 독자 수급을 받는 RS 주도주는 최대 `0.90`까지 허용하여 상승 탄력을 받은 주도주가 상단 부근에서도 적극적으로 매수되도록 보장한다.
  - **전고점 저항선 안전 마진 완화**: 직전 12개 봉(60분) 최고점과의 거리(`distance_below_recent_high`) 요구치를 기존 0.8%에서 **0.3%**(`StrategyPolicy.PULLBACK_MIN_DISTANCE_BELOW_HIGH = 0.003`)로 완화하고, RS 주도주이거나 알파 스코어 55점 이상 우량 종목은 전고점 턱밑 돌파 시점(0.0%~0.3%)에서도 즉시 진입을 허용한다.
  - **모멘텀 주도주 스크리닝 요건 완화**: 당일 변동률 `+2.0%` 이상 및 비트코인 대비 상대강도(RS) `+1.0%` 이상인 종목을 모멘텀 돌파 후보(`MOMENTUM_BREAKOUT`)로 조기 승격시켜 눌림목 대기 없이 즉시 시세를 추종하도록 지원한다.
  - **Gemini AI 프롬프트 및 로컬 과열 가드레일 완화**: AI 매수 분석 프롬프트의 %B 기준을 0.85로 상향 조정하고 로컬 2단계 검증의 %B 한도를 0.85~0.88, RSI 한도를 72.0, 이격도 한도를 103.5%~104.5%로 상향하여 AI의 유효한 BUY 판단이 임의로 HOLD 전환되는 결함을 차단한다.
- **전고점 저항선 안전 마진(Resistance Buffer) 및 손익비(RR Ratio) 구조적 정상화 정책**:
  - **손익비(Risk/Reward) 정상화 (대탐소실)**:
    - 기본 손절선(`STOP_LOSS_PCT`)을 `1.8%`(-1.8%)로 축소하여, 바닥/눌림목 지지선 이탈 시 미세 손실로 칼손절 탈출한다.
    - 1차 분할익절(`PARTIAL_TP_1_PCT`)을 `+4.0%`(수량 40%), 2차 분할익절(`PARTIAL_TP_2_PCT`)을 `+8.0%`(수량 30%), 트레일링 스탑 개시를 `+3.5%`로 상향하여 잔여 60% 물량으로 큰 추세를 추종한다.
    - 손익비(RR Ratio)를 기존 0.5(소탐대실)에서 **1:2.2 이상(대탐소실)**으로 구조적 전환한다.
  - **실시간 웹소켓 0.1초 호가 긁힘(Spike) 휩쏘 완충 장치**:
    - 알트코인의 순간적인 호가창 긁힘(0.1~0.5초짜리 틱 스파이크)으로 인한 바닥 조기 털림을 방지하기 위해, 하드스탑(-4.5%)이나 급락(-5.0%)이 아닌 일반 손절선 터치는 **최소 3.0초 이상 손절선 하회 유지** 또는 **5회 이상 틱 누적** 시에만 매도를 집행한다. 가격이 손절선 위로 반등하면 카운터와 터치 시각을 즉시 초기화하여 세력의 개미털기 꼬리를 무력화한다.
- **모멘텀 돌파(MOMENTUM_BREAKOUT) 진입 비중 현실화 및 동적 제어 정책**:
  - 돌파 성공 시 급등 수익을 실질적으로 확보할 수 있도록 기본 진입 비중(`MOMENTUM_BREAKOUT_ALLOC_RATIO`)을 기존 25%(`0.25`)에서 **50%(`0.50`)**로 전격 상향한다 (1슬롯 예산의 절반 투입).
  - 확장 후반 추격 진입 비중(`MOMENTUM_EXTENDED_ALLOC_RATIO`)도 기존 15%(`0.15`)에서 **30%(`0.30`)**로 비례 상향한다.
  - 환경변수 `MOMENTUM_BREAKOUT_ALLOC_RATIO` 및 `MOMENTUM_EXTENDED_ALLOC_RATIO`를 통한 동적 오버라이드를 지원하여, 시장 상황에 따라 사용자가 70% 또는 100% 등으로 유연하게 확장할 수 있도록 보장한다.
- `QuantBacktester`는 실거래와 같은 확정봉·정책 값을 사용한다. 전략 변경 시 Gemini 프롬프트와 단위·회귀 테스트를 함께 갱신한다.
- **매수 종목 선정·진입 타점·청산 타이밍 손익비 정상화 정책 (상투 매수 및 푼돈 익절 근절)**:
  - **호가 잔량비(Orderbook Ratio) 하드 게이트 일원화**: 매수벽 대비 매도벽이 두터운 종목(`orderbook_smoothed_ratio < 1.0`, 약세장 기준)은 AI 및 로컬 룰 승인 여부와 무관하게 신규 BUY를 Fail-Closed로 전면 차단하여 매도 폭탄 알트코인 선정을 원천 방어한다.
  - **전고점 상투(꼭지) 매수 방어 마진 균형 완화**: 직전 12개 봉(60분) 최고점 턱밑(거리 0.0%~0.3%) 추격매수 예외(알파 점수 55점 이상 시 면제)는 삭제 상태를 유지하되, 최소 0.3%(주도주/고알파 소프트 패스 0.15%) 이상 눌림목 지지가 형성된 자리에서 진입을 허용한다(`PULLBACK_MIN_DISTANCE_BELOW_HIGH = 0.003`).
  - **약세장(`RISK_OFF`) 모멘텀 돌파 전면 금지**: 비트코인이 약세/조정 국면일 때는 알트코인의 돌파 신호가 대다수 페이크 돌파(Bull Trap) 및 윗꼬리 급락으로 이어지므로, `RISK_OFF`에서는 모멘텀 돌파(`MOMENTUM_BREAKOUT`) 신규 진입을 전면 차단하고 바닥 지지 반등(`PULLBACK`) 및 개미털기 역매수(`SHAKEOUT_SWEEP`)만 허용한다.
  - **볼린저 밴드 과열 상한 균형 조정**: %B 상한을 일반장 `0.70`(`PCT_B_MAX`), 약세장 `0.72`(`PCT_B_MAX_RISK_OFF`, `PULLBACK_PCT_B_MAX_RISK_OFF = 0.72`), RSI 상한을 일반장 75.0, 약세장 70.0으로 설정해 과도한 기회 차단을 완화하면서도 상투 매수를 방어한다.
  - **타임스탑 푼돈 익절 폐지 및 자동 본전 보장(Auto Break-Even) 홀딩 전환**: 120분 경과 시 손익률이 실질 본전(+0.3% 이상)인 경우 푼돈(300원~400원) 시장가 투매를 전면 폐지하고, 즉시 본전 보장 스탑(`Auto Break-Even`)을 락인한 후 목표가(+4.0%) 또는 트레일링 스탑까지 끝까지 추세를 추종하도록 전환한다.
  - **1차 분할익절 비중 현실화 및 소액 계좌 Dust 방지 자동 전량 전환**: 1차 분할익절 비중(`PARTIAL_TP_1_RATIO`)을 기존 40%에서 **60%**로 상향하여 1차 목표 달성 시 의미 있는 수익금을 확정한다. 단, 소액 계좌에서 분할 매도액 또는 잔여 평가액이 거래소 최소 주문금액(`MIN_ORDER_KRW`, 5,000원) 미만이면 `calculate_partial_take_profit_volume()`이 자동으로 전량 익절로 전환하며, 시드 증액 시 자동으로 분할익절이 재개된다. 리스크 기반 사이징(`calculate_risk_position_size()`)이 최소 주문금액 미달(`0.0`)을 반환한 경우에는 슬롯 한도로 우회 진입하지 않고 신규 매수를 차단한다.
- **BTC 매크로 쇼크 필터(Macro Shock Filter) 및 30분 신규 BUY 쿨다운 정책**:
  - 15분 캔들 기준 BTC 변동률 `recent_drop <= -0.8%`(`MACRO_SHOCK_RECENT_DROP_PCT = 0.008`) 또는 직전 1시간봉 대비 1시간봉 `drop_1h <= -1.2%`(`MACRO_SHOCK_1H_DROP_PCT = 0.012`) 감지 시 `MACRO_SHOCK` 플래그가 발동된다. (완만한 조정은 일반 `RISK_OFF` 레짐으로 분류되어 방어적 선별 진입을 유지한다.)
  - 쇼크 발동 시 해당 거래소 스코프에 30분(`StrategyPolicy.MACRO_SHOCK_COOLDOWN_SEC = 1800초`) 신규 BUY 쿨다운이 즉시 등록되며, 쿨다운 만료 시까지 모든 알트코인의 신규 BUY를 일시 차단(HOLD)하고 보유 포지션 관리만 수행한다.
  - 쿨다운이 이미 활성화된 상태에서는 5분 사이클마다 종료 시각을 뒤로 계속 연장(Rolling Extension)하지 않고 최초 발동 시점의 30분 만료 시각을 유지하며, 중복 경고 로그 대신 잔여 시간 안내 로그(`INFO`)로 기록한다.
  - **V자 반등 조기 해제 (`MACRO_SHOCK_V_SHAPE_EARLY_RELEASE`)**: 급락 직후 30분 쿨다운 잔여 시간이 남아있더라도, BTC가 저점 대비 +1.5%(`V_SHAPE_REBOUND_THRESHOLD`) 이상 반등하고 20이평 거래량 대비 1.8배(`V_SHAPE_VOLUME_RATIO = 1.8`) 이상의 강력한 수급을 동반한 V자 반등 발생 시 쿨다운을 즉시 조기 해제하여 주도 알트코인의 반등 모멘텀을 선별 포착한다.
  - 12시간 정배열 상태여도 최근 1시간 내 급락이 발생한 경우 `BULL_TREND` 판정을 즉시 취소하고 `RISK_OFF`로 격하하여, BTC 단기 급락 직후 기술적 반등(Dead-cat bounce) 구간에서의 휩소 진입을 원천 차단한다.
- **AI 단독 자율 승인(AI Direct Entry) 오버라이드 가드레일 강화 정책 (옵션 A)**:
  - **약세장(RISK_OFF / CRASH / BEAR_VOLATILE) 전면 차단 (옵션 A 정책)**: 비트코인이 약세/조정 국면일 때는 로컬 퀀트 룰이 관망(HOLD)으로 판정한 종목에 대해 AI가 단독으로 매수를 승인(AI Direct Entry)하는 경로를 원천 차단한다. AI 분석 후보 큐 등록 단계(`should_call_ai`)에서도 사전 스킵하여 불필요한 API 호출을 방지하고 약세장 역추세 뇌동 매매를 차단한다.
  - **당일 상승률 상한 캡**: 로컬 룰이 관망(HOLD)인 종목에 대해 당일 전일대비 변동률이 `+20.0%`(`AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT = 0.20`)를 초과한 종목은 AI 단독 자율 승인을 원천 불허한다.
  - **최소 승인 알파 점수**: AI 단독 승인을 위한 최소 점수를 `75점`(`AI_DIRECT_OVERRIDE_MIN_SCORE`) 이상으로 의무화한다.
  - **임의 스윙 손절 전환 금지**: 로컬 퀀트 룰이 스윙을 승인하지 않은 종목은 AI가 자율 승인하더라도 넓은 스윙 손절(-5.5%) 허용을 금지하고, 레짐별 타이트 손절선(박스권 -1.5%, 일반 -1.8%)을 강제 적용하여 단일 종목 대형 손실을 방지한다.
- **주도주 모멘텀 돌파 수용 및 AI 단독 진입 안전 비활성화 정책 (v9.24)**:
  - **AI 단독 자율 승인(AI Direct Entry) 기본 비활성화 (`ENABLE_AI_DIRECT_ENTRY=false`)**: 로컬 퀀트 규칙이 관망(`allow_buy=False`)으로 판정한 힘 빠진 종목을 AI가 "눌림목 및 손익비" 명목으로 뇌피셜 매수하여 손실을 유발하던 현상을 원천 차단한다. 오직 기술적 퀀트 하드게이트와 수급 요건을 통과한 종목만 매수할 수 있다.
  - **모멘텀 돌파(`MOMENTUM_BREAKOUT`) 및 RS 주도주 볼린저 %B 상한 통제 (최대 0.75)**: 돌파 매매나 주도주라 하더라도 과열된 꼭지에서 추격 매수하는 것을 원천 차단하기 위해 %B 상한을 최대 **0.75**로 엄격히 통제한다. 이미 밴드 상단을 뚫고 날아가는 종목은 매수에서 배제하고, 지지와 눌림이 확인된 초입에서만 진입을 허용한다.
  - **체결강도 과열 가드레일 정상화**: `gemini_analyzer`에서 모멘텀 돌파 종목에 대해 기존의 350% 획일적 체결강도 차단을 해제하고, 비정상 단일 틱 조작(>2500%) 수준만 필터링하도록 현실화하여 수급이 폭발하는 주도주 매수를 보장한다.
  - **스크리너 주도주 스코어링 가중치 정상화**: `market_screener`에서 상대강도 주도주 및 +6%~+15% 상승 종목의 모멘텀 가중치(1.6~2.0배)를 우대하고 점수 산정 상한을 8%에서 **15%**로 확장하여, 당일 시장을 이끄는 진짜 주도주가 스크리닝 1순위로 우선 분석되도록 개선한다.
- **손익비 정상화 및 트레일링 스탑 기준 상향 (+3.5%)**:
  - `runtime_config` 및 `.env`의 `TRAILING_START_PCT`를 기존 2.0%에서 **3.5%**(`0.035`)로 상향 조정하여, 1%대 잔파동 흔들림에 조기 컷되는 현상을 방지하고 손익비 1:1.5 이상을 구조적으로 확보한다.
  - 자동 본전 보장(`AUTO_BREAKEVEN_TRIGGER_PCT`) 트리거도 고점 **+3.0%** 도달 시 활성화되도록 일원화하여, 잔파동에서 섣부르게 털리지 않고 최소 +2.5%~+3.0% 이상의 추세를 실현하도록 보장한다.
- **스윙(SWING) 포지션 단기 5분봉 AI 비상탈출 차단 가드**:
  - `validate_emergency_exit_safety()`에 `is_swing` 검증 가드를 신설하여, 중기 추세 추종 스윙 종목이 5분봉 단기 잔파동/음봉으로 인해 30분 만에 패닉 셀링되는 결함을 원천 차단한다.
  - 스윙 포지션은 정규 스윙 손절선(`-5.5%`) 또는 4시간봉 추세 이탈(`SWING_TREND_STOP`, 4H EMA20의 98.5% 미달) 시에만 청산되도록 전략 독립성을 엄격히 보장한다.
- **약세장(RISK_OFF) 개미털기 유동성 스윕(SHAKEOUT_SWEEP) 필터 강화**:
  - 비트코인 약세장(`RISK_OFF`) 시 스윕 진입 요구 알파 스코어를 기존 60점에서 **70점**(`StrategyPolicy.SHAKEOUT_SWEEP_ALPHA_THRESHOLD_RISK_OFF`)으로 상향한다.
  - 약세장 투매 소화 거래량 기준을 직전 20봉 평균 대비 1.3배에서 **1.8배**(`StrategyPolicy.SHAKEOUT_SWEEP_VOLUME_RATIO_MIN_RISK_OFF`)로, 아랫꼬리 최소 비율을 50%에서 **60% 이상**(`StrategyPolicy.SHAKEOUT_SWEEP_MIN_LOWER_SHADOW_RATIO_RISK_OFF`)으로 강화하여 약세장에서의 추가 급락 트랩을 원천 차단한다.
- **박스권/횡보(NORMAL/SIDEWAYS) 레짐 가변 타이트 손절 정책**:
  - BTC 24시간 변동률이 ±1.0% 이내인 박스권 장세에서는 알트코인의 기본 손절폭을 -2.2%에서 **-1.5%**(`STOP_LOSS_PCT_SIDEWAYS`)로 타이트하게 축소 적용한다.
  - 횡보 타임스탑 대기 시간을 기존 45분에서 **30분**(`TIME_STOP_SECONDS_SIDEWAYS`)으로 단축하여 불필요한 장기 노출 및 손실 심화를 조기에 차단한다.

## 거래소별 일봉 리셋 주기 및 스크리너 완충(Grace Period) 정책

- **일봉 및 당일 전일대비 변동률(`signed_change_rate`) 초기화 기준**:
  - **업비트(Upbit)**: 매일 **09:00 KST(오전 9시 / UTC 00:00)** 기준 전일 종가 확정 및 당일 변동률 초기화.
- **리셋 직후 완충 세션(Reset Grace Period)**:
  - 개장 리셋 직후 30분(업비트: 09:00~09:30 KST)에는 전 종목 변동률이 0%로 초기화되어 주도주 후보 기근이 발생할 수 있다.
  - 스크리너는 완충 세션 동안 `min_change_rate`를 50% 수준(최소 +0.2% 이상)으로 완화 적용하여 정상 유동성 주도주 풀 형성을 지원한다.
  - 동시에 개장 직후 1~5분 내 10% 이상 급등하는 초단기 펌핑 잡코인은 과열 피로도 감점(`momentum_multiplier = 0.3`) 및 `EXTENDED` 분류를 적용하여 뇌동 추격 매수를 차단한다.
- **4시간봉(240분봉) 위상차(Phase Shift)**:
  - 업비트(`01, 05, 09, 13, 17, 21시 KST`)의 4시간봉 확정 주기에 맞춰 연산한다.
  - 모든 4시간봉 기반 추세 판단(`evaluate_swing_trend_exit`) 및 상장 성숙도 판정은 확정 완성봉(`select_completed_candles`)만을 사용해 위상차 휩소를 방어한다.
- **텔레그램 알림 손익 집계 기준 명시**:
  - 봇 내부의 계좌 일일 손익(`RiskGuard`) 및 킬스위치는 두 거래소 모두 **매일 자정(00:00 KST)** 기준으로 일원화되어 초기화된다.
  - 09:00 KST 모닝 리포트와 대화형 명령어(`/status`, `/trades`)에 `KST 자정(00:00) 리셋 기준`을 명시하여 업비트 앱(09시 리셋)과의 혼동을 방지한다.
- **봇 관리 포지션 복구 정책**:
  - 추적 정보가 누락된 보유 종목은 주문 저널의 REST 대사 처리 수량에 근거한 봇 잔여 수량이 있을 때만 추적 상태를 복구한다. 저널 근거가 없는 고아·수동 포지션은 자동 입양하지 않는다.
  - 시세 누락이나 최소 평가액 미달만으로 양수 잔고의 추적 상태를 삭제하지 않는다. 빈 잔고 응답은 상태 정리를 보류한다.
  - 저널에 확정 처리 수량이 없거나 과거 주문 이력이 불완전하면 봇 소유 여부를 보장할 수 없으므로 운영자가 대사 및 복구를 확인해야 한다.
- **수동 격리 포지션의 봇 리스크 및 일일 킬 스위치 완전 분리 정책 (P0)**:
  - **배경**: 사용자가 거래소에서 직접 수동 매수한 종목(예: `KRW-US`, `KRW-CAP`)의 시세 급락에 따른 미실현 평가손실이 봇의 일일 손실률(`DailyRiskManager.update_daily_equity`) 계산에 합산되어, 봇 알고리즘 매매가 수익 상태임에도 일일 킬 스위치(-5.0% Latch)가 오발동되어 신규 매수가 전면 차단되던 결함을 근절한다.
  - **봇 순수 미실현 손익 기반 독립 산출 (`calculate_bot_unrealized_pnl`)**: 잔고 내 보유 코인 중 주문 저널에 봇 매수 이력이 뒷받침되는 봇 관리 포지션(`is_bot_managed_position = True`)의 미실현 평가손익만 집계하고, 수동 매수/고아 포지션의 평가손익은 0원으로 완전 격리한다.
  - **일일 봇 손익률 독립 판정 (`update_daily_equity`)**: 봇 당일 손익률을 `(realized_pnl_krw + bot_unrealized_pnl_krw) / daily_start_equity`로 산출하여, 수동 종목의 폭락이 봇의 킬 스위치를 침범하지 못하도록 구조적으로 분리한다.
  - **봇 유효 자산 집계 (`calculate_bot_equity`)**: 수동 매수 종목의 평가금을 제외한 `가용/잠김 원화 + 봇 관리 포지션 평가액`을 봇 유효 자산(`PortfolioSnapshot.bot_equity`)으로 독립 산출·보존한다.
- **가용 예수금 Standby Gate (P0)**:
  - 가용 원화(`krw_available`)가 최소 주문 금액(`StrategyPolicy.MIN_ORDER_KRW = 5,000원`) 미만인 경우 신규 매수가 불가능하므로, 불필요한 AI 분석 큐 등록(`should_call_ai`) 및 신규 진입 스크리닝을 사전에 바이패스/스킵하여 Gemini 일일 쿼터 및 시스템 연산 자원을 절약한다.
  - `trading_runtime.py`의 `process_entry_gating`에서 가용 예수금 부족 시 `INSUFFICIENT_CASH`로 신속 Fail-Closed 처리하여 불필요한 오더북 충격 분석 및 슬롯 계산 오버헤드를 차단한다.
- **대시보드 및 핵심 성과 지표 수동 매수 자산 완전 배제 정책 (P0)**:
  - **총 평가 자산 (Card 1)**: 대시보드 및 텔레그램 상태/모닝 리포트의 총 평가 자산은 사용자가 수동 매수한 종목을 배제한 봇 운용 평가 자산(`bot_equity` = 원화 잔고 + 봇 관리 포지션 평가액)만을 단일 기준으로 표시한다. 수동 격리 자산(`manual_isolated_equity`)은 대시보드 보조 안내 또는 별도 분리 라벨로만 제공하며 총 평가 자산 본문에 합산하지 않는다.
  - **금일 자산 변동 (Card 2)**: `daily_pnl_krw` 및 `daily_pnl_pct` 산출 시 계좌 전체 총액(`total_equity`)이 아닌 수동 종목을 배제한 `bot_equity - daily_start_equity` 기준으로 계산하여, 수동 보유 종목의 급등락으로 인한 당일 봇 운용 성과 왜곡을 원천 차단한다. 장중 자산 보정(`adjust_for_current_equity`) 역시 `bot_equity`를 단일 기준으로 전달한다.
  - **금일 확정 실현 손익 (Card 3)**: 사용자가 수동 매수한 종목 또는 수동 청산(`MANUAL`) 체결 건은 봇의 일일 확정 실현 손익(`realized_pnl_krw`) 및 일일 거래 횟수 집계에서 완전 제외하여, 봇 자체 알고리즘 매매 성과만 순수하게 추적한다.
  - **보유 포지션 목록 (`positions`)**: 대시보드의 포지션 목록 및 마켓 스캔 목록(`build_positions_data`, `get_held_markets`)에서 주문 저널에 매수 기록이 없는 수동 보유 종목(`is_bot_managed_position = False`)을 원천 배제하여, 봇이 관리하지 않는 코인이 봇 포지션 목록에 관망/보유로 표시되는 혼선을 방지한다.
  - `DailyRiskManager`의 상태 파일(`daily_risk_{exchange}.json`)에 `bot_equity`, `manual_isolated_equity`, `total_equity`를 명시적으로 분리 저장 및 로드 복원한다.
  - `DashboardServer` 및 UI 개요 API(`get_overview_data`)에 `bot_equity`, `manual_isolated_equity`를 제공하여, 수동 보유 자산(예: 업비트 `KRW-CAP`, `KRW-HOLO`)의 변동성이 봇 성과 지표를 왜곡하지 않고 투명하게 분리 모니터링되도록 보장한다.
- **주말/저유동성 장세 적응형 파라미터 가드 (P2)**:
  - 주말 세션(금요일 23:00 ~ 일요일 23:59:59 KST, `is_weekend_session`) 동안 기관 참여 부재 및 거래량 급감으로 인한 휩소(Fake Breakout)를 방어하기 위해 적응형 가드를 발동한다.
  - **모멘텀 돌파 알파 점수 허들 상향**: 평시 75점에서 주말 **78점**(`StrategyPolicy.WEEKEND_MOMENTUM_ALPHA_THRESHOLD`)으로 상향한다.
  - **모멘텀 돌파 최소 거래량 배수 강화**: 평시 1.20배에서 주말 **1.50배**(`StrategyPolicy.WEEKEND_VOLUME_RATIO_MIN`)로 강화하여, 유의미한 수급 폭발이 동반되지 않은 돌파는 `WEEKEND_VOLUME_INSUFFICIENT`로 진입을 원천 차단한다.
  - **주말 단일 포지션 비중 통제**: 주말 신규 진입 시 최대 비중을 10%(`StrategyPolicy.WEEKEND_MAX_POS_PCT`)로 제한하여 저유동성 주말 하방 변동성에 대한 노출을 축소한다.
- **봇 전용 독립 시드 모드 (`ISOLATED_BOT_BUDGET_MODE`) 정책 (P0)**:
  - **배경**: 계좌 내 수백만 원 상당의 수동 코인이 존재할 때 계좌 전체 평가액(`total_equity`)이 비중 분모로 사용되면, 총 투자 비중 상한(헤드룸) 계산 시 현금 부족으로 신규 매수가 0원으로 클램핑되거나 전면 차단되는 결함을 근절한다.
  - **수동 자산의 비중 분모 완전 분리**: 봇 전용 할당 예산(`BOT_ALLOCATED_BUDGET`, 기본 100,000 KRW) 또는 봇 유효 자산(`bot_equity`)만을 분모(`eval_equity`)로 적용한다.
  - **소액 구간 3종목 분할 비중 38% 보장**: 30만 원 미만 소액 시드에서 최대 3종목 분할(`get_dynamic_portfolio_tiers`) 시 종목당 비중 상한을 **38%**(`0.38`)로 산정하여, 10만 원 시드 기준 3종목 분할(종목당 약 38,000원) 진입이 원활하게 집행되도록 보장한다.
  - **헤드룸 및 익스포저 독립 검사**: 사전 헤드룸 클램핑 및 `RiskGuard.validate_buy`의 총 익스포저 계산 시 `eval_equity`와 가용 원화만을 비교하여, 수동 자산으로 인한 오차단을 원천 차단한다.
  - **보유 슬롯 수 카운트 격리**: 봇이 직접 매수한 포지션(`get_bot_held_markets`)만 봇 슬롯(`max_open_positions`)으로 집계하여, 수동 코인으로 인한 슬롯 고갈을 방지한다.
- **수동 포지션 스마트 모니터링 알림 (`MANUAL_POSITION_OBSERVER`) 정책 (P1)**:
  - **목적**: 봇의 수동 자산 완전 격리(매매 불간섭) 원칙을 엄격히 준수하면서도, 사용자가 시장 급변 상황을 신속히 인지할 수 있도록 지원한다.
  - **관측 조건**: 수동 보유 종목의 최근 24시간(또는 당일) 고점 대비 낙폭이 **-8%**(`drop_threshold_pct = 0.08`) 이상이거나 주요 지지선(일봉 EMA20)을 하향 이탈할 경우 텔레그램 시황 알림을 발송한다.
  - **안전 디바운싱**: 동일 종목에 대해 최소 **2시간**(7200초) 쿨다운(`cooldown_sec`)을 적용하여 과도한 메시지 도배를 원천 방지한다.
  - **격리 보장**: 본 모드는 순수 관측 및 알림 전용이며, 주문 생성·취소·체결·청산 등 봇의 트레이딩 엔진에는 일절 개입하지 않는다.
- **전 레짐 호가 잔량비·저탄력 진입 필터 및 타임스탑 추세 보호 정교화**:
  - **전 레짐 호가 잔량비 게이트 (`StrategyPolicy.get_min_orderbook_ratio`)**: `RISK_OFF`(`1.00`)뿐 아니라 `BULL_TREND` 및 `NORMAL` 레짐에서도 최소 호가 잔량비를 `0.95`로 상향(`NORMAL_MIN_ORDERBOOK_RATIO`, `BULL_MIN_ORDERBOOK_RATIO`)해 매도벽 우위 추격 매수를 차단한다.
  - **비메이저 알트 최소 진입 변동성 (`MIN_ENTRY_ATR_PCT = 0.25%`)**: 메이저(`BTC`/`ETH`/`SOL`)를 제외한 알트코인의 `atr_pct < 0.25%` 극저변동성 횡보 진입을 차단해 수수료 대비 기대수익 부족과 `타임스탑 추세이탈청산`을 억제한다.
  - **타임스탑 추세 이탈 정교화**: `BULL_TREND`에서 1H 추세가 살아있고 정상 눌림목(`pnl_pct > -1.5%`) 구간이면 `effective_max_hold` 도래 전 5분봉 단기 이탈만으로 성급히 손실 청산하지 않도록 보호하며, `NORMAL`/`RISK_OFF`에서 5분봉과 1H 추세가 동시에 훼손되면 `effective_time_stop * 0.5` 경과 후 조기 탈출한다.
- **약세장(`RISK_OFF`) 고알파 진입 병목 완화 및 호가·틱 비용 방어 (2026-12-10)**:
  - **`RISK_OFF` 고알파 MACD 완화 및 비중 보정 (`StrategyPolicy.RISK_OFF_MACD_SOFT_PASS_ALPHA = 80`)**: `RISK_OFF` 레짐에서 알파 80점 이상이고 `1H MTF` 추세 및 `rebound_confirmed`를 동시에 충족한 후보는 5분봉 MACD 기울기 미전환만으로 봉쇄하지 않고 `alloc_multiplier = 0.70`으로 비중을 축소해 진입을 허용한다. (80점 미만은 기존 하드 게이트 유지; RS 주도주 제한적 돌파 `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT`는 기본 `False` 유지)
  - **전고점 0.6% 안전 마진 유지**: 백테스트 검증 결과 전고점 마진 완화(0.3%) 시 상투 추격 빈도 증가로 손실이 확대되어 `PULLBACK_SOFT_PASS_MIN_ALPHA` 기본값은 `999`(비활성)로 유지한다.
  - **호가 스프레드·틱 비율(Tick-to-Price) 방어**: `order_safety/orderbook.py`의 `calculate_tick_ratio()` 및 `evaluate_buy_orderbook_impact(..., max_spread_pct)`로 스프레드·슬리피지(`ORDERBOOK_SLIPPAGE_ENFORCEMENT=true`)를 강제 검증하고, `MarketScreener`에서 `MAX_TICK_RATIO`(기본 `0.0030`) 초과 저가 호가 종목을 제외하며, `StrategyPolicy.get_effective_breakeven_min_pct()`에 `tick_ratio` 기반 최소 본전 마진(`round_trip_fee + tick_ratio * 2 + 0.001`)을 반영한다.
- **급등 추세추종 + 러너 전략 및 25~30% 집중 사이징 개편 (2026-12-11)**:
  - **포지션 집중화 및 노출 확대**: `MIN_ALT_ALLOC_PCT=0.20`, `MAX_ALT_ALLOC_PCT=0.30`, `NIGHT_SESSION_MAX_ALLOC_PCT=0.20`, `RISK_OFF_MAX_ALT_ALLOC_PCT=0.25`(`RISK_OFF_MAX_ALT_BUDGET_KRW=400000`)로 상향하고, `REGIME_MAX_EXPOSURE`를 `RISK_OFF 0.70 / NORMAL 0.80 / BULL_TREND 0.90`으로 확대해 25~30% 비중으로 3종목 이상 동시 보유가 가능하도록 조정한다.
  - **모멘텀·이격·RSI 진입 필터 완화**: `MOMENTUM_EARLY_MAX_CHANGE_RATE=0.080`, `RS_LEADER_EARLY_MAX_CHANGE_RATE=0.150`, `MAX_MA20_DISPARITY=1.050`, `MAX_MA20_DISPARITY_MOMENTUM=1.080`, `RSI_MAX_NORMAL=75.0`, `RSI_MAX_RISK_OFF=70.0`, `MOMENTUM_BREAKOUT_RSI_MAX=82.0`, `AI_DIRECT_ENTRY_MAX_24H_GAIN_PCT=0.20`, `MOMENTUM_BREAKOUT_ALLOC_RATIO=1.00`, `MOMENTUM_EXTENDED_ALLOC_RATIO=0.60`으로 조정해 급등 초입 및 주도주 돌파 진입을 허용한다.
  - **익절 축소 및 러너 트레일링(+20~50% 랠리 추종)**: `PARTIAL_TP_1_PCT=0.060`/`PARTIAL_TP_1_RATIO=0.30`, `PARTIAL_TP_2_PCT=0.150`/`PARTIAL_TP_2_RATIO=0.30`, `TRAILING_START_PCT=0.050`, `TRAILING_DROP_PCT=0.045`(상승장 `BULL_PARTIAL_TP_1_PCT=0.080`, `BULL_PARTIAL_TP_2_PCT=0.200`, `BULL_TRAILING_START_PCT=0.070`, `BULL_TRAILING_DROP_PCT=0.050`)로 개편한다. `TrailingStopTracker`의 +15% 이상 고수익 러너 구간은 드롭폭을 `-5.5%` 이상으로 유지해 급등 중 눌림목 조기 청산을 방지하고, `TIME_STOP_SECONDS_NORMAL`/`RISK_OFF=14400`(240분), `BULL_TIME_STOP_SECONDS=21600`(360분)으로 타임스탑을 완화한다.
- **단타 폐지 및 스윙(1H/4H 추세 추종) 중심 전환 (2026-12-13)**:
  - **스윙 전용 모드 (`StrategyPolicy.SWING_ONLY_MODE = True`)**: `TradingOrchestrator`에서 일반 단타 스크리닝(`scan_markets`) 호출을 중단하고 보유 종목 감시 슬롯과 `scan_swing_markets()` 스윙 후보만 운용한다. `TradingRuntime.process_entry_gating()`에서도 보유 중이 아닌 비-스윙 후보의 신규 매수를 이중 차단한다(기존 보유 포지션의 손절·익절·트레일링·타임스탑 감시는 유지).
  - **레짐별 스윙 슬롯 확대 및 `RISK_OFF` 유연형 적용 (`REGIME_SWING_CAP`)**: `BULL_TREND=8`, `NORMAL=4`(기존 1에서 확대), `RISK_OFF=2`(기존 0에서 확대, 단 매크로 쇼크/CRASH 시 즉시 0), `CRASH=0`으로 설정한다.
  - **스윙 스크리너 거래대금 현실화 및 메이저 편향 완화**: `SWING_MIN_TRADE_VALUE_KRW`를 `100억 원`(`10_000_000_000.0`)으로 조정하고 `SWING_MAJOR_SCORE_BONUS`를 `15.0`으로 낮춰 알트 강세장에서 유동성·RS 상위 알트코인이 정상 선별되도록 개선한다. `RISK_OFF` 비쇼크 구간에서는 `RS >= +1.5%`(`SWING_RISK_OFF_MIN_RS_PCT`) 및 양봉 상승세가 확인된 주도주만 스윙 후보로 허용한다.
  - **1H/4H 추세 정배열 및 스윙 전용 진입 게이트**: `evaluate_swing_trend_entry()`는 4H EMA20(+0.5% 이상 지지)과 1H 확정봉 기준 `현재가 >= 1H EMA20` 및 `1H EMA20 >= 1H EMA50 * 0.995` 정배열을 검증하며, `entry_signal(..., entry_type="SWING")`은 5분봉 단타 눌림목 조건 대신 1H 정배열·단기 과열(`SWING_MAX_RSI=75.0`)·윗꼬리·매도벽·음봉 급락 여부와 알파 점수(`SWING_MIN_ALPHA_SCORE=55`, `RISK_OFF` 60점 및 `RS >= +1.5%`; 레거시 2026-12-13 기준이며 Phase 2 `SWING_MTF_ALPHA_ENABLED=true` 시 `entry_signal()`은 `SWING_MTF_MIN_ALPHA_SCORE=60` / `RISK_OFF` `65` 적용)로 판정한다.
- **Groq 거시 인텔리전스 `CAUTION_PULLBACK`의 `RISK_OFF` 격상 임계값 적용 (2026-12-13)**:
  - `TradingOrchestrator.classify_market_regime()`에서 Groq 거시 시장 인텔리전스(`MarketIntelligenceService`)가 `CAUTION_PULLBACK`을 반환할 때, 극단적 공포 지수 등으로 인한 과도한 `RISK_OFF` 고착을 방지하기 위해 `risk_score >= StrategyPolicy.GROQ_CAUTION_PULLBACK_RISK_OFF_MIN_SCORE`(기본 `65`)일 때만 `RISK_OFF`로 격상하고 `65` 미만은 로컬 BTC 캔들 판별(`NORMAL` 등)을 유지한다. (`BEAR_REGIME` 즉시 `RISK_OFF`, `CRASH` 또는 `risk_score >= 85` 즉시 `CRASH` 차단은 기존과 동일하게 유지)
- **업비트 7일 운영 병목 진단 기반 `RISK_OFF` 진입 임계값 균형 완화 (2026-12-13)**:
  - 최근 7일간 `RISK_OFF` 94.56% 구간에서 1차 퀀트 통과율이 0.61%(115/18,778건)로 과도하게 축소된 병목을 해소하기 위해 `StrategyPolicy` 임계값을 균형 조정한다: `ALPHA_BUY_THRESHOLD_RISK_OFF = 72`, `ALPHA_BUY_THRESHOLD_NIGHT_RISK_OFF = 75`, `PCT_B_MAX_RISK_OFF = 0.72`, `PULLBACK_PCT_B_MAX_RISK_OFF = 0.72`, `PULLBACK_MIN_DISTANCE_BELOW_HIGH = 0.003`. (과거 7일 데이터 시뮬레이션 기준 1차 퀀트 통과율 0.61% → 4.68%로 개선, 최종 매수 승인은 Gemini 2차 검증 유지)



단일 종목과 포트폴리오 백테스트는 UTC 시각으로 종목과 BTC 봉을 맞추며,
누락 시간에는 해당 종목의 주문을 체결하지 않는다. `CONFIRMED` 1시간 추세에는
UTC 경계 안에 필요한 하위 봉이 모두 있는 확정 집계봉을 사용한다. 입력 간격이 1시간을
정확히 나누지 않으면 1시간 집계봉을 만들지 않는다. 스윙 1시간·4시간 집계는 추세 함수가
최신 구간을 제외할 수 있도록 맨 앞에 유지한다. Walk-Forward는 학습·검증 구간과
워밍업을 UTC 경계로 자르며, 단일 종목은 종목 봉의 범위에 맞춰 BTC를 자른다.
UTC 시각이 없거나 중복된 입력은 거부한다. 예약 매수의 BTC 급락 판정은
시가 직전까지 확정된 봉을 사용한다. 같은 봉의 BTC 종가로 시가 매수를 소급해
취소하지 않으며, 그 봉의 청산 대금이나 종가를 시가 매수 자본으로 사용하지 않는다.
시가가 없거나 유효하지 않으면 예약 매수는 만료된다. 예약은 정확히 다음 봉에서만
체결하며, BTC 레짐 판단에는 연속된 네 개의 봉이 필요하다.
BTC를 명시적으로 생략한 실험(`None`)은 BTC 필터 없이 실행하고, 조회 결과가 비었거나
연속된 봉이 부족하면 신규 진입을 차단한다.
BTC 종가가 누락되었거나 양의 유한 숫자가 아니면 해당 봉을 레짐 판단에서 제외하고
정상 종가를 가진 봉 네 개가 연속될 때까지 신규 신호를 차단한다. BTC 단기 레짐과 추세
집계는 비정상 봉이나 UTC 간격 누락을 지나 이전 이력을 다시 합치지 않는다. BTC를 거래 종목으로도 사용하는
경우 비정상 종가로는 자산을 평가하거나 타임스탑·신규 신호를 판단하지 않는다.
스윙 포트폴리오의 예약 추세 청산에는 종목 구분 없이 유효한 시가를 사용한다. 시가가 없으면 예약을 유지하며,
유효한 저가가 손절선을 통과하면 손절을 먼저 처리한다. 손절 체결가는 유효한 시가와
손절선 중 낮은 값이고, 시가 없이 저가로 손절을 확인한 경우 관측된 저가를 사용한다.
체결가에는 슬리피지를 적용한다. 보유 BTC의 샹들리에 ATR은 이전 봉 중 유효한 종가만
사용한다. 비정상 종가 봉에서 포지션이 남아 있으면 자산과 MDD는 마지막 유효 종가로
평가하며, 청산된 포지션은 실제 모의 체결 대금을 반영한다.
체결봉의 BTC 캔들만 누락됐다면 직전 확정 레짐과 대상 종목의 시가로 체결을 판단하며,
해당 봉의 종가 단계에서는 BTC 연속성이 복구될 때까지 새 진입 신호를 만들지 않는다.
1·2차 분할 익절은 최초 매수 수량을 기준으로 하며, 청산 손익은 매수 및
매도 수수료를 포함한다. 스윙 트레일링은 직전 봉까지의 고점으로 계산하고
봉 안에서 보호선과 목표가를 모두 통과하면 보호 청산을 우선한다.
`CONFIRMED` 트레일링은 종가가 발동 기준에 도달하거나 분할 익절이 체결된 다음 봉부터
적용한다. 활성화 이후에는 직전까지 확정된 봉으로 샹들리에 보호선을 계산하고,
저가가 비정상이어도 유효한 시가가 보호선 이하이면 그 시가를 체결 기준으로 삼는다.
스윙 포트폴리오의 급락 트레일링은 마지막 확정 `CRASH` BTC 봉의 UTC 종료 시각부터
10분 이내에 시작하는 종목 봉에 적용한다. 정확히 10분인 시가는 포함한다. BTC 봉 또는 공통
시간축의 봉이 누락되어도 만료 시각은 연장되지 않는다. 새 `CRASH`가 확정되면 그 봉의 종료
시각으로 갱신하고, 다른 레짐이 확정되면 다음 종목 시가부터 급락 보호를 해제한다.
레짐을 확인할 수 없는 `CONFIRMED` 타임스탑은 기존 `NORMAL` 기준을 적용하되,
청산 로그의 관측 레짐은 `UNKNOWN`을 유지한다.
신규 신호의 확정봉 윈도우 검사는 최대 25봉을 사용한다. 진입 신호가 실제로 참조하는 범위(볼린저·이평 20봉, RSI(14) 15구간, ATR(14) 14봉, 거래량 평균 21봉)는 25봉 안에 들어가고, 범위를 넘는 MACD 가속도와 VWAP는 25봉 이전 봉의 기여가 지수 감쇠로 소멸하거나 가중치가 작아 결측이 있어도 판정이 왜곡되지 않는다. MACD 가속도는 38봉 미만이면 중립 상태를 반환하므로 결측은 값을 만들지 않고 중립으로 귀결된다. 재고 조건은 진입 신호가 25봉보다 오래된 봉을 직접 참조하는 지표를 새로 쓰거나, 오래된 결측이 손익에 유의미한 차이를 만든다는 실측이 나오는 경우로 한정한다. 그때는 검사 상한 숫자만 넓히면 되며, 그 전까지 단 한 번의 오래된 결측으로 백테스트 전체를 무용지물로 만들지 않는다(fail-closed 비용이 이득을 앞지르는 구간이므로 현행 정책으로 확정한다).
종가 기준 4시간 추세 이탈은 다음 유효 봉의 시가에 처리하며, 신규 진입에는
BTC 레짐별 노출과 스윙 슬롯 한도를 적용한다. OHLC에서 알 수 없는 틱 순서,
실시간 호가, AI 판단과 실시간 비상 신호는 재현 범위에서 제외한다.
예약 추세 시가 청산 로그에는 직전 확정 BTC 레짐을 기록하며, 직전 레짐을 확인할 수
없으면 `UNKNOWN`으로 기록한다. 모든 시계열에서 직전 봉이 빠져 공통 시간축에 없는
경우에도 시간 간격으로 누락을 확인한다. BTC 입력을 명시적으로 생략한 실험은 기존 `NORMAL`
기본값을 유지한다. 일반 손절·익절·타임스탑은 해당 봉의 종가 단계에서 관측한 레짐을 기록하며,
BTC를 제공했지만 확인할 수 없는 경우 `UNKNOWN`을 기록한다.

- 진입 HOLD 캐시는 거래량과 호가 총 매수·매도 잔량이 각각 10% 미만, 최우선 매수·매도 호가가 각각 0.5% 미만으로 변한 경우에만 재사용한다. 유효한 데이터가 없으면 재분석한다. API 실패로 인한 동일 조건의 HOLD는 재시도 폭주 방지를 위해 최대 300초 유지한다.
- 후보 순위는 모든 후보의 분석 당시 가격 대비 변동이 0.5% 미만일 때만 재사용한다. 개별 점수 합성도 모든 후보에 유효한 점수와 가격 기준이 있어야 하며 원래 분석 시간을 유지한다.
- **거래 메모리 비동기 AI 사후 복기 및 레짐·전략별 교훈 선별 주입 (`src/trade_lesson_reviewer.py`, `src/trade_memory.py`)**:
  - 확정 매도 체결 시 `record_completed_trade()`는 기존과 동일하게 `lesson_source="template"`으로 JSON·SQLite에 즉시 동기 저장해 체결 경로를 블로킹하지 않는다.
  - 이후 단일 백그라운드 데몬 워커(`TradeLessonReviewer`, `maxsize=32`, `trade_id` 중복 제거)가 기본 활성화(`TRADE_MEMORY_AI_REVIEW_ENABLED=true`) 상태에서 관찰용 Gemini(`gemini`) -> Groq(`groq`) 우선순위(`TRADE_MEMORY_REVIEW_PROVIDER_ORDER=gemini,groq`, `TRADE_MEMORY_REVIEW_TIMEOUT_SEC=15.0`)로 사후 복기를 수행한다. 총 쿼터 사용률이 관찰 상한(`GEMINI_OBSERVER_MAX_QUOTA_PCT`, 기본 70%)에 닿으면 Gemini를 건너뛰어 실매매 분석 쿼터를 보호한다.
  - LLM 입력에는 API 키·계좌/주문 식별자·원화 절대 손익액을 제외하고 비율(%)·레짐·전략·허용 지표 스냅샷만 정제해 전달하며, 응답 JSON(`root_cause_tag`, `lesson_summary`, `actionable_rule`, `confidence`)을 화이트리스트와 길이 상한으로 검증한다. 실패·타임아웃·스키마 오류 시 예외를 전파하지 않고 기존 템플릿 교훈을 유지한다(Fail-Open).
  - 진입 시 `TradeMemoryManager.get_feedback_context()`는 현재 `btc_regime`, `strategy_mode`, `candidate_type`, `policy_mode`, `market` 기준 유사도 점수와 AI 복기 완료 가산점, `root_cause_tag` 다양성 규칙, 레짐 승률 헤더(표본 3건 이상)를 적용하고 600자 이내로 캡핑해 `GeminiAnalyzer.analyze()`에 주입한다. 인자 없는 호출은 기존과 호환된다.
- **Phase 1 잔여 보완 (2026-12-22)**:
  - **실시간 `TIGHTEN_STOP` 연동 (`src/realtime_engine.py`)**: 일반·스윙·신규상장 실시간 틱 손절 검사에서도 `TrailingStopTracker.get_dynamic_stop_loss()`를 즉시 반영해 5분 사이클 지연을 해소한다. AI 상향 손절선으로 발동 시 `AI_TIGHTENED_STOP` 사유를 남겨 체결 라벨과 일치시킨다.
  - **메인 `calculate_rsi` / `calculate_atr` Wilder RMA 표준화 (`src/strategy_engine.py`)**: 기존 단순 평균(SMA) 대신 Wilder RMA 평활화로 일원화하고 `calculate_rsi_wilder()`는 `calculate_rsi()`에 위임한다. `GeminiAnalyzer.calculate_rsi()`도 동일 SSOT를 공유한다.
  - **스마트오더 추격 버퍼 및 분할익절 지정가+TTL 폴백 (`src/strategy_engine.py`, `src/trading_runtime.py`, `src/realtime_engine.py`)**: `calculate_planned_entry_price_cap()`에 최소 1틱 버퍼(`LIMIT_ORDER_CHASE_MIN_TICKS=1`, 상한 `LIMIT_ORDER_CHASE_MAX_PCT=0.0035`)를 추가하고 스마트오더 최초 제출·최종 상한 가드까지 일관 적용한다(스프레드 0.50% 이하 제한 유지). 1차/2차 분할익절은 최우선 매도호가(Ask 1) 지정가(`calculate_partial_tp_limit_price`)로 제출하되 호가 미확보/평단가 미만 시 시장가 폴백하고, `PARTIAL_TP_LIMIT_TTL_SEC`(30초) 경과 미체결 주문은 취소·REST 단건 대사(`OrderStatus.CANCELED`) 후 잔여 수량만 시장가로 안전 폴백한다.
  - **스윙 Walk-Forward 백테스트 (`src/backtest.py`)**: `run_backtest()`에 `eval_start_idx`를 추가하고, `run_walk_forward_backtest()` 및 `run_portfolio_walk_forward_backtest()`가 `entry_type="SWING"` 및 스윙 기본 워밍업(`warmup_bars=960`, 4H 확정봉 20개 확보)을 지원한다.
- **Phase 2 스윙 전용 멀티타임프레임 알파 & 4H ATR 동적 손절·R-배수·리스크 패리티 (2026-12-22)**:
  - **스윙 전용 MTF 알파 스코어 (`calculate_swing_alpha_score`)**: 5분봉 단타 7대 팩터와 분리된 100점 스코어러를 신설한다(4H EMA20/50 구조·기울기·Wilder ADX 30점 + 1H EMA20 대비 ATR 정규화 눌림목 품질 25점 + 확정 4H 기반 롤링 24H/72H BTC 초과수익률 및 거래대금 Z-score 25점 + 5m 급락·윗꼬리·매도벽 회피 타이밍 20점). 승인 임계값은 일반 60점 / `RISK_OFF` 65점이며 `UPBIT_SWING_MTF_ALPHA_ENABLED=false`로 즉시 롤백 가능하다.
  - **4H Wilder ATR 동적 손절·R-배수 익절·샹들리에 트레일링 (`calculate_swing_dynamic_exit_plan`)**: `stop_dist_pct = clamp(2.0 * ATR_4H%, min_sl, max_sl)`(메이저 `2.0%~3.5%`, 알트 `3.5%~6.5%`)을 1R 기준으로 삼아 `+1.5R` 본전 발동, `+2.0R` 1차 분할익절(40%), `+3.5R` 2차 분할익절(30%), `+2.0R` 개시 `2.0 * ATR_4H%` 트레일링(메이저 `1.5%~3.0%`, 알트 `2.5%~5.5%`) 및 동적 하드스탑·휩소 완충 임계치를 일원화한다(`UPBIT_SWING_DYNAMIC_RISK_ENABLED=false`로 즉시 롤백 가능).
  - **확정 체결 기반 리스크 프로필 영속화 (`TrailingStopTracker.position_risk_profiles`, `OrderFillProcessor`)**: 주문 ACK가 아닌 첫 확정 매수 체결 시점에만 스윙 리스크 프로필을 `position_state.json`에 원자 저장·복원하며, 프로필이 없는 기존 보유 포지션은 레거시 고정 정책으로 무중단 폴백한다.
  - **진정한 리스크 패리티 및 100만 원↑ 티어 충돌 해소 (`risk_controls.py`, `trading_runtime.py`, `main_upbit.py`)**: `get_dynamic_portfolio_tiers(..., swing_only=True)`에서 100만 원 이상 스윙 티어를 `(4슬롯, 30%)`로 분리(기본 `swing_only=False` 레거시 계약 보존)하고, 스윙 동적 슬롯 경로에서 `equity / 6`(16.7%) 강제 절삭을 제거해 동적 `stop_dist` 기반 변동성 역가중 리스크 패리티와 단일 종목 상한(메이저 35% / 알트 30%)·레짐 총 노출도 헤드룸으로 단일화한다.
  - **스크리너·백테스트·AI 지침 동기화**: `MarketScreener.scan_swing_markets()`가 4H 롤링 24H/72H RS를 반영하고, `QuantBacktester`(단일·포트폴리오·Walk-Forward 스윙) 및 `GeminiAnalyzer`/`GeminiProvider` 지침이 동일 SSOT를 공유한다.
- **Phase 2-3 시장 폭(Breadth) 레짐·연속 2봉 히스테리시스·72H BTC 베타 캡·18~05h 적응형 필터 (2026-12-22)**:
  - **업비트 시장 폭(Market Breadth) 레짐 (`calculate_market_breadth`)**: 스크리너가 수집한 전체 KRW 티커를 재사용(추가 API 호출 0회)해 `ALT_SEASON`(상승비율 >= 60%, 상위20 평균 RS >= +0.8%), `BTC_DOMINANCE`(BTC >= +0.5%, 상승비율 < 42%, 상위20 RS <= -1.0%, 알트 비중 0.75배), `BROAD_WEAKNESS`(상승비율 <= 30%, 상위20 RS <= -1.5%, `NORMAL -> RISK_OFF` 격상), `NEUTRAL`을 판정한다. `CRASH`/`MACRO_SHOCK`은 완화하지 않으며 `UPBIT_MARKET_BREADTH_ENABLED=false`로 롤백 가능하다.
  - **단기 레짐 확정 1H 기준 & 연속 2봉 히스테리시스 (`classify_btc_regime`, `RegimeHysteresisFilter`)**: 긴급 `CRASH`/`MACRO_SHOCK`/V자 반등 해제는 실시간 봉으로 즉시(1회) 전환하고, 비긴급 추세 판정(`BULL_TREND`/`NORMAL`/`RISK_OFF`)은 확정 1H 봉과 연속 2회 확인(`REGIME_HYSTERESIS_CONFIRM_COUNT=2`)을 요구한다(`UPBIT_REGIME_HYSTERESIS_ENABLED=false`로 롤백 가능).
  - **포트폴리오 72H 유효 BTC 베타 캡 (`calculate_btc_beta_72h`, `calculate_portfolio_effective_btc_beta`)**: 확정 4H 18개 수익률(72H)로 종목별 BTC 베타(`[0.3, 2.5]`)와 보유 가중 유효 베타 합계를 산출해 상한(`PORTFOLIO_MAX_BTC_BETA=1.35x`) 초과 시 신규 예산을 자동 축소하고 헤드룸 소진 시 `PORTFOLIO_BTC_BETA_CAP`으로 차단한다(`UPBIT_PORTFOLIO_BETA_CAP_ENABLED=false`로 롤백 가능).
  - **18~05h 미국장 시간대별 적응형 필터 (`is_us_volatility_session`, `classify_swing_entry_style`)**: 스윙 진입을 `PULLBACK_SUPPORT`(1H ATR 이격 <= 1.2, `%B <= 0.65`, 직전 고점 대비 >= 0.5% 눌림)와 `BREAKOUT_CHASE`로 구분해, KST 18:00~05:59 구간에서 눌림 지지는 정상(100%) 허용하고 돌파 추격만 알파 허들 `+8점` 및 비중 `0.70배`를 적용한다(`UPBIT_SWING_ADAPTIVE_SESSION_FILTER_ENABLED=false`로 기존 00~07h 일괄 50% 모드 롤백 가능).
- **Phase 3 AI 레드팀 피처 보강·보유 평가/러너 실연동·자가학습 폐루프 (2026-12-22)**:
  - **AI 입력 피처 보강 & 레드팀 반증 심사 (`base_websocket.py`, `upbit_websocket.py`, `gemini_analyzer.py`, `trading_runtime.py`)**: 1분 링버퍼(`maxlen=15`) 기반 WebSocket 실제 5m/15m CVD·체결강도, 근접(1~3호가) vs 원거리(10~15호가) 호가 깊이 및 허매수벽(`spoofing_warning`) 탐지, 압축 4H 캔들 시퀀스, 포트폴리오 노출도·보유 종목·유효 BTC 베타, `external_macro_briefing.json` 기반 김치 프리미엄 및 거시 이벤트 임박 여부(읽기 전용·Fail-Open)를 `GeminiAnalyzer.analyze()`에 공급한다. `ENTRY_JSON_SCHEMA`에 호환성을 유지한 선택 필드 `CONFIDENCE`(0.5~1.0, 실비중 보정 `[0.7, 1.0]` 클램핑)와 `RED_FLAGS`를 추가했다.
  - **보유 평가 이벤트 드리븐 전환 & `RUNNER_HOLD`/`extra_json` 실연동 (`trading_runtime.py`, `risk_manager.py`, `db_manager.py`, `gemini_analyzer.py`)**: `evaluate_holding_position()`에 `candles_1h`(실제 1H 추세 호출)·`candles_4h`·전략 모드·진입 근거·고점 대비 낙폭·분할익절 단계·실시간 체결강도를 공급하고, 15분 주기 헛호출 대신 TP1 도달/직전·스윙 EMA20 이탈 임박·`+3%↑` 구간 `1.5%↑` 되돌림·`-2.5%↓` 손실 심화·60분 하트비트 기반 이벤트 드리븐으로 전환했다(`UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED=false` 롤백 가능). `TrailingStopTracker.check_position()`에 `runner_markets`(트레일링 드롭 1.25배, 상한 6.5%)와 `dynamic_targets`를 실연동하고 SQLite `positions.extra_json`에 동적 보호선·러너·리스크 프로필을 이중 영속화한다.
  - **자가학습 폐루프 연결 (`fill_processor.py`, `trade_memory.py`, `buy_consensus_shadow.py`, `buy_consensus_report.py`, `daily_quant_reporter.py`)**: `consensus_id`를 `EntryGatingResult` → `MarketBuyInputs` → `entry_strategy_snapshot` → `OrderFillProcessor` → `TradeMemoryManager`로 종단 전파하고 SWING 보유봉 수(`bars_held_4h`)를 기록한다. `TradeMemoryManager.get_feedback_context()`에 손절·성공 독립 문자 예산(`MAX_FEEDBACK_CONTEXT_CHARS=1000`, 손절 380/성공 380/헤더 220)과 최근 20건 `root_cause_tag` 상위 빈도 요약을 적용해 `✅` 성공 패턴 절삭 편향을 해소했다. `buy_consensus_shadow.py`에 실거래 `consensus_id` 조인(`load_realized_trades_by_consensus_id`), 마크다운 일일 리포트 집계(`daily_quant_reporter.py`, `SHADOW_DAILY_FETCH_OUTCOMES`), `--with-realized` CLI 옵션을 추가했다.
