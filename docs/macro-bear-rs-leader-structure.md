# MACRO_BEAR 차단 규칙 및 RS 주도주 예외 조건 구조 정리

> **분석 범위 및 상태**: 2026-12-27 기준 읽기 전용 정적 분석 결과입니다. 소스 코드, 전략 상수, `.env*`, 운영 데이터, 실행 중인 서비스는 일절 변경하지 않았습니다.

---

## 1. 정책 상수 및 환경변수 단일 원본(SSOT)

기준 파일: [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py), `.env.sample` (참고: `.env.sample`에는 `MACRO_*`, `MR_*`, `RS_LEADER_*`, `RECOVERY_SHADOW_*`, `SWING_ONLY_*` 항목이 아직 등재되어 있지 않음)

### 1-1. `MACRO_BEAR` / `MACRO_RECOVERY` / `MEAN_REVERSION` 상수

| 상수명 | 기본값 | 환경변수 오버라이드 | 역할 | 출처 |
| --- | ---: | --- | --- | --- |
| `MACRO_REGIME_SWITCH_ENABLED` | `True` | `UPBIT_MACRO_REGIME_SWITCH_ENABLED` 우선, 공통 `MACRO_REGIME_SWITCH_ENABLED` | BTC 1D 거시 레짐 스위치 활성화 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L182) |
| `MACRO_BTC_EMA_PERIOD` | `60` | 없음 | 거시 추세 판정 BTC 일봉 확정 EMA 기간 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L183) |
| `MACRO_BTC_BULL_BUFFER_RATIO` | `1.000` | 없음 | `MACRO_BULL` 판정 버퍼 (`btc_close >= ema_val * buf`) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L184) |
| `MACRO_REGIME_BEAR_BLOCK_SWING` | `True` | 없음 | `MACRO_BEAR`/`MACRO_UNKNOWN` 시 신규 추세 스윙 차단 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L185) |
| `MACRO_RECOVERY_SHADOW_ENABLED` | `True` | `UPBIT_MACRO_RECOVERY_SHADOW_ENABLED` 우선 | 관찰 전용 `SHADOW_RECOVERY_SWING` 기록 활성 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L187) |
| `MACRO_RECOVERY_EMA_PERIOD` | `20` | 없음 | 회복 관찰 판정 BTC 1D 확정 EMA 기간 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L188) |
| `MACRO_RECOVERY_MIN_BTC_7D_PCT` | `0.0` | 없음 | 회복 관찰 최소 BTC 7일 변화율 (`> 0.0`) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L189) |
| `MACRO_RECOVERY_REQUIRE_SLOPE_UP` | `True` | 없음 | 회복 관찰 `1D EMA20` 전일 대비 기울기 `> 0` 필수 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L190) |
| `MACRO_RECOVERY_OBSERVE_MARKETS` | `("KRW-BTC", "KRW-ETH", "KRW-SOL")` | 없음 | 관찰 전용 자동 유입 대상(메이저 3종 고정) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L191) |
| `MR_ENABLED` | `True` | `UPBIT_MR_ENABLED` 우선 | 하락장 1H 평균회귀 신호 평가·감사 기록 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L192) |
| `MR_ENFORCEMENT_ENABLED` | `False` | `UPBIT_MR_ENFORCEMENT_ENABLED` 우선 | 평균회귀 소액 실주문 허용 (기본 관찰 전용) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L193) |
| `MR_RSI_MAX` / `MR_BB_Z_MAX` | `25.0` / `-2.0` | 없음 | 1H 확정봉 Wilder RSI(14) / 20봉 BB z-score 상한 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L194-L195) |
| `MR_BTC_7D_MAX_ABS_CHANGE_PCT` | `0.08` | 없음 | 횡보장 필터 (`abs(btc_7d) <= 8.0%`) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L196) |
| `MR_REQUIRE_BULL_CANDLE` | `True` | 없음 | 직전 1H 확정봉 양봉 반등 필수 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L197) |
| `MR_MAX_ALLOC_PCT` / `MR_MAX_OPEN_POSITIONS` | `0.10` / `2` | 없음 | 실주문 승인 시 종목당 최대 10%, 최대 2슬롯 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L204-L205) |
| `MR_ALLOW_MAJORS` | `True` | 없음 | 평균회귀 대상에 메이저 3종 포함 허용 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L208) |

### 1-2. `RS 주도주` 및 `SWING RISK_OFF` 관련 상수

| 상수명 | 기본값 | 환경변수 오버라이드 | 역할 | 출처 |
| --- | ---: | --- | --- | --- |
| `RS_LEADER_MIN_RS` | `0.020` (+2.0%) | 없음 | `is_rs_leader()` 판정 최소 상대강도 (`CRASH`/`BEAR_VOLATILE` 제외) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L909) |
| `RS_LEADER_EARLY_MAX_CHANGE_RATE` | `0.150` (+15.0%) | `RS_LEADER_EARLY_MAX_CHANGE_RATE` (`MOMENTUM_EARLY_MAX_CHANGE_RATE`가 우선) | RS 주도주 모멘텀 초입(`EARLY`) 상한 확대 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L910) |
| `RS_LEADER_BREAKOUT_TOLERANCE` | `0.992` | 없음 | 모멘텀 돌파 시 직전 고점 99.2% 이상 근접 지지 양봉 허용 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L911) |
| `RS_LEADER_ALPHA_THRESHOLD_RISK_OFF` | `50` | 없음 | **미참조 상수** (`src/` 내 호출처 없음) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L912) |
| `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT` | `False` | `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT` | `RISK_OFF` 중 RS 주도주 제한적 모멘텀 돌파 허용 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L550) |
| `RISK_OFF_RS_LEADER_BREAKOUT_MIN_ALPHA` | `82` | 없음 | 위 제한적 돌파 최소 알파 점수 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L551) |
| `RISK_OFF_RS_LEADER_BREAKOUT_ALLOC_RATIO` | `0.35` | 없음 | 위 제한적 돌파 비중 계수 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L552) |
| `SWING_ONLY_MODE` | `True` | `UPBIT_SWING_ONLY_MODE` 우선 | 단타 폐지 및 스윙 전용 모드 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L406) |
| `SWING_RISK_OFF_MIN_RS_PCT` | `1.5` (+1.5%) | 없음 | `RISK_OFF` 유연형 스윙 최소 RS | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L426) |
| `SWING_MIN_ALPHA_SCORE` / `RISK_OFF` | `55` / `60` | 없음 | 레거시 스윙 알파 하한 (및 `entry_gating.py` 재검증 기준) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L427-L428) |
| `SWING_MTF_ALPHA_ENABLED` | `True` | `UPBIT_SWING_MTF_ALPHA_ENABLED` 우선 | Phase 2 스윙 MTF 알파 스코어 활성 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L143) |
| `SWING_MTF_MIN_ALPHA_SCORE` / `RISK_OFF` | `60` / `65` | 없음 | 스윙 MTF 알파 최소 승인 점수 (`entry_signal` 적용) | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L145-L146) |
| `REGIME_SWING_CAP` | `BULL 8 / NORMAL 4 / RISK_OFF 2 / CRASH 0` | 없음 | 단기 레짐별 스윙 허용 슬롯 캡 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L417-L422) |

---

## 2. 실행 파이프라인 및 차단 순서도

핵심 구조상 **`MACRO_BEAR` 거시 차단 게이트가 RS 주도주·스윙·모멘텀 돌파 평가보다 훨씬 앞단에 위치**합니다.

```mermaid
flowchart TD
    A["사이클 시작 (cycle_prefix.py)"] --> B["BTC 1D 확정봉 EMA60 판정"]
    B --> C{"allow_trend_swing?"}
    C -- "False (MACRO_BEAR / UNKNOWN)" --> D["스크리너: scan_mean_reversion_markets()"]
    D --> E{"recovery_eligible?"}
    E -- "True (1D>=EMA20, 7d>0, slope>0)" --> F["메이저 3종 RECOVERY_OBSERVE 후미 추가"]
    E -- "False" --> G["후보 = 보유종목 + MR 후보"]
    F --> G

    C -- "True (MACRO_BULL)" --> H["스크리너: scan_swing_markets() (RISK_OFF 시 RS>=+1.5% 필터)"]
    H --> I["후보 = 보유종목 + SWING 후보"]

    G --> J["entry_gating.py: 안전/원화/쿨다운 체크"]
    I --> J
    J --> K["_evaluate_macro_regime_and_mr() (446행)"]

    K -- "MACRO_BEAR & 미보유" --> L{"candidate_type == RECOVERY_OBSERVE?"}
    L -- "Yes" --> M["SHADOW_RECOVERY_SWING 기록 후 즉시 종료"]
    L -- "No" --> N{"MR 신호 allow_buy?"}
    N -- "Yes & ENFORCE=False" --> O["SHADOW_MR_BUY 기록 후 종료"]
    N -- "Yes & ENFORCE=True" --> P["MEAN_REVERSION 실주문 승인 (최대 10%, 2슬롯)"]
    N -- "No" --> Q["(조건 시) SHADOW_RECOVERY_SWING 기록"]
    Q --> R["MACRO_BEAR_SWING_BLOCK 차단 종료"]

    K -- "MACRO_BULL 또는 보유중" --> S["캔들/SWING_ONLY_MODE 게이트 (540행)"]
    S --> T["entry_signal() / RS 주도주 특례 평가 (1044행~)"]
    T --> U["RISK_OFF 스윙·돌파·비중 가드 (1072~1315행)"]
    U --> V["AI 승인 및 주문 실행"]
```

### 핵심 단계별 근거 파일
1. **사이클 거시 판정**: [cycle_prefix.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/cycle_prefix.py#L249-L275) — 사이클당 1회 `classify_macro_trend_regime()` 호출, 일봉 캐시는 09:00 KST 만료
2. **후보 선별 분기**: [trading_orchestrator.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/trading_orchestrator.py#L523-L619) — `is_macro_bear_mr`가 참이면 `scan_swing_markets()` 대신 `scan_mean_reversion_markets()`를 호출하고, `recovery_eligible`이면 `MACRO_RECOVERY_OBSERVE_MARKETS`(BTC/ETH/SOL)만 `RECOVERY_OBSERVE`로 덧붙임
3. **스크리너 필터**:
   - 스윙 스크리너: [market_screener.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_screener.py#L761-L819) — `RISK_OFF`에서 `RS >= +1.5%` 및 `change_rate > 0` 조건 적용, 당일 급등 `+15%` 초과 제외
   - 평균회귀 스크리너: [market_screener.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_screener.py#L895-L989) — 하락폭 우선 정렬(`-25% ~ +2%`), `BTC CRASH`/매크로 쇼크 즉시 중단
4. **거시 차단 우선 실행**: [entry_gating.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/entry_gating.py#L45-L176), [entry_gating.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/entry_gating.py#L444-L455) — 미보유 종목이 `MACRO_BEAR`/`MACRO_UNKNOWN`이면 RS 주도주 판정(`1044행`)에 도달하기 **이전**에 `MACRO_BEAR_SWING_BLOCK`으로 반환
5. **관찰 기록 헬퍼**: [shadow_recovery.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/shadow_recovery.py#L31-L103) — `recovery_eligible=True`, 비-CRASH/비-쇼크, 4H 확정봉당 1회 중복 제거 후 `SHADOW_RECOVERY_SWING` 기록

---

## 3. `MACRO_BEAR` × `RS 주도주` 상호작용 매트릭스

현재 기본 설정(`MACRO_REGIME_SWITCH_ENABLED=True`, `SWING_ONLY_MODE=True`, `MR_ENFORCEMENT_ENABLED=False`, `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT=False`, `MACRO_RECOVERY_SHADOW_ENABLED=True`) 기준입니다.

| 거시 레짐 | 단기 레짐 | 후보 유형 | 메이저 3종 (BTC/ETH/SOL) | 알트코인 (RS >= +2.0% 주도주 포함) |
| --- | --- | --- | --- | --- |
| **`MACRO_BEAR` / `MACRO_UNKNOWN`** | `BULL_TREND` / `NORMAL` / `RISK_OFF` | `SWING` / `RS_LEADER` | **차단** (`MACRO_BEAR_SWING_BLOCK`) — 스윙 스캔 자체가 중단됨 | **차단** (`MACRO_BEAR_SWING_BLOCK`) — RS 특례 평가 미도달 |
| **`MACRO_BEAR` / `MACRO_UNKNOWN`** | 비-CRASH / 비-쇼크 | `RECOVERY_OBSERVE` | **Shadow 기록만** (`SHADOW_RECOVERY_SWING`, 실주문 금지) | **미포함** (`MACRO_RECOVERY_OBSERVE_MARKETS`에 미등재) |
| **`MACRO_BEAR` / `MACRO_UNKNOWN`** | 비-CRASH / 비-쇼크 | `MEAN_REVERSION` | `1H RSI<=25`, `BB z<=-2.0`, 양봉 등 충족 시 **Shadow 기록** (`SHADOW_MR_BUY`) | 동일 (단, 상승 중인 알트는 과매도 조건 미충족) |
| **`MACRO_BEAR` / `MACRO_UNKNOWN`** | `CRASH` | 전체 신규 진입 | **전면 차단** (Shadow 관찰 포함 생략) | **전면 차단** |
| **`MACRO_BULL`** | `BULL_TREND` / `NORMAL` | `SWING` | **허용** (슬롯 8/4, 4H·1H 정배열, MTF 알파 60점+) | **허용** (동일, RS 보너스로 랭킹 우대) |
| **`MACRO_BULL`** | `RISK_OFF` (비쇼크) | `SWING` | **허용** (단, `RS >= +1.5%`, `change_rate > 0`, MTF 알파 65점+ 충족 시) | **허용** (RS 주도주 최대 2슬롯) |
| **`MACRO_BULL`** | 전체 (`CRASH` 제외) | `MOMENTUM_BREAKOUT` (단타) | **`SWING_ONLY_MODE=True`로 차단** (`entry_gating.py:540`) | **`SWING_ONLY_MODE=True`로 차단** (옵션 해제 시에만 RS 특례 작동) |
| **`MACRO_BULL`** | `RISK_OFF` | `MOMENTUM_BREAKOUT` (`SWING_ONLY=False` 가정) | `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT=False`로 **기본 차단** | 옵션 `True` + `RS>=+2.0%` + 알파 82점+일 때 비중 35% 제한 허용 |

### "BTC·ETH·SOL 횡보 + 알트 독주" 시나리오 차단·누락 지점
1. **후보 탐색 단계**: `allow_trend_swing=False`여서 `scan_swing_markets()`가 호출되지 않습니다([trading_orchestrator.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/trading_orchestrator.py#L525-L551)). 대신 하락폭 우선 `scan_mean_reversion_markets()`가 실행되어 상승 중인 알트(`change_rate > +2%`)는 아예 제외됩니다([market_screener.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_screener.py#L975-L977)).
2. **관찰 기록 단계**: 반등 조건(`recovery_eligible=True`)이 충족되어도 자동 유입 대상이 `("KRW-BTC", "KRW-ETH", "KRW-SOL")`으로 고정되어 알트 독주 표본은 `SHADOW_RECOVERY_SWING`에도 남지 않습니다([strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L191)).
3. **진입 게이트 단계**: 설령 알트가 후보로 유입되더라도 `execute_entry_gating()` 446행에서 `MACRO_BEAR_SWING_BLOCK`으로 조기 종료되어, `1044행` 이후의 RS 주도주 예외(`pct_b_cap=0.90`, 비중 보정 등)는 전혀 평가되지 않습니다.

---

## 4. 코드 · 설계 문서 · AI 지침 간 정합성 점검 결과

| 구분 | 항목 | 확인된 불일치/드리프트 내용 | 영향도 | 위치 |
| --- | --- | --- | --- | --- |
| **코드 내부** | `RISK_OFF` 스윙 알파·RS 이중 검증 불일치 | **정리 완료**: `entry_gating.py`도 `is_swing_mtf_alpha_enabled` 기준(`65↔60`) 및 `strategy_snapshot.factor_breakdown.rolling_rs_composite` 우선 참조(폴백 `cand_rs`)로 `entry_signal()`과 단일화 | 완료 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L3496-L3512), [entry_gating.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/entry_gating.py#L1098-L1125) |
| **코드/주석** | RS 주도주 `%B` 상한 불일치 | **정리 완료**: `entry_gating.py` RS 주도주(비-스윙, 비-돌파) `%B` 상한을 `max(레짐별 상한, 0.75)`로 정렬(`MOMENTUM_BREAKOUT`만 `0.90` 유지) | 완료 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L3241-L3248), [entry_gating.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/entry_gating.py#L1059-L1079) |
| **코드/주석** | RS 주도주 초입 상한 주석 드리프트 | **정리 완료**: 독스트링을 기본 `15.0%`로 현행화 (`5ca3d13`) | 완료 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L956-L961) |
| **미참조 상수** | `RS_LEADER_ALPHA_THRESHOLD_RISK_OFF` | **제거 완료**: `src/`·`tests/` 미참조 죽은 상수 제거 (과거 변경 이력 보존) | 완료 | [strategy_engine.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/strategy_engine.py#L926-L929) |
| **AI 프롬프트** | `gemini_analyzer.py` 스윙 알파 수치 이중 표기 | **정리 완료**: `1420`행 `current_alpha_threshold`와 `1155`행 `_run_local_quant_engine()` 모두 `is_swing_mtf_alpha_enabled(exchange_scope)` 기준(`60/65` ↔ `55/60`)으로 정렬 완료 (`is_entry_fail_closed=True` 미도달 주석 병기) | 완료 | [gemini_analyzer.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/gemini_analyzer.py#L1085-L1170), [L1425-L1445](file:///Users/yoonms5319/Desktop/AI/bithumb/src/gemini_analyzer.py#L1425-L1445) |
| **명칭/폴백** | `ema100` 레거시 키 및 폴백값 | **정리 완료**: `cycle_prefix.py` 주석을 `EMA60`으로 수정하고 `market_intelligence.py` 폴백값(`115/275`행)을 `60`으로 통일 (`btc_1d_ema100` 호환 키 유지) | 완료 | [cycle_prefix.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/runtime/cycle_prefix.py#L249-L250), [market_intelligence.py](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_intelligence.py#L115), [L202](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_intelligence.py#L202), [L275](file:///Users/yoonms5319/Desktop/AI/bithumb/src/market_intelligence.py#L275) |
| **문서** | `.env.sample` 누락 | **정리 완료**: `MACRO_*`, `MR_*`, `SWING_*`, `RISK_OFF_ALLOW_RS_LEADER_BREAKOUT`, `RS_LEADER_EARLY_MAX_CHANGE_RATE` 등재 (`5ca3d13`) | 완료 | `.env.sample` |
| **문서** | 설계 문서 내 이력 수치 혼재 | **정리 완료**: `strategy-and-risk.md` 267행에 레거시 2026-12-13 기준(`55/60`)과 Phase 2 MTF(`60/65`) 구분 명시 | 완료 | [strategy-and-risk.md](file:///Users/yoonms5319/Desktop/AI/bithumb/docs/project-design/strategy-and-risk.md#L267) |

---

## 5. 테스트 커버리지 매핑 및 공백

| 테스트 파일 | 주요 검증 항목 | 확인된 공백 |
| --- | --- | --- |
| [test_macro_regime_and_mr.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_macro_regime_and_mr.py) (616줄) | `MACRO_BULL`/`BEAR`/`UNKNOWN` Fail-Closed, 09:00 KST 일봉 캐시 만료, `MACRO_BEAR` 스윙 차단 & MR 관찰/실주문 전환, `scan_mean_reversion_markets()`, `ema_period` 및 프롬프트 동기화 | `MACRO_BEAR`에서 RS 주도주 알트가 유입될 때의 차단/기록 명시 테스트 없음 |
| [test_macro_recovery_shadow.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_macro_recovery_shadow.py) (401줄) | `recovery_eligible` 조건(EMA20, 7d>0), 메이저 3종 `RECOVERY_OBSERVE` 유입, 4H당 1회 중복 제거, 실주문 비차단/비우회, CRASH 생략 | 알트코인 `RECOVERY_OBSERVE` 확장 시의 경계 테스트 없음(현재 설계상 메이저 3종 고정) |
| [test_recovery_shadow_report.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_recovery_shadow_report.py) (162줄) | 중복 제거, `--majors-only`, SL 우선/TP/타임스탑 판정, 왕복 수수료 반영 | - |
| [test_rs_leader_strategy.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_rs_leader_strategy.py) (123줄) | `is_rs_leader()` 자격, 초입 상한 동적 확장, 돌파 알파 완화, 99.2% 근접 허용, CRASH Fail-Closed | `SWING_ONLY_MODE=True` 및 `MACRO_BEAR` 연동 상태에서의 회귀 검증 없음, `%B 0.75 vs 0.90` 불일치 미검증 |
| [test_momentum_entry_enhancement.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_momentum_entry_enhancement.py) (120줄) | 모멘텀 돌파 RSI 상한, `RISK_OFF` 강한 RS 주도주 MTF 완화 | - |
| [test_market_intelligence.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_market_intelligence.py) (366줄) | 거시 레짐 프롬프트 주입 및 결측 폴백, 원자 저장 | `ema_period` 폴백값(`100` vs `60`) 일관성 테스트 없음 |
| [test_trading_runtime.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_trading_runtime.py) (1,567줄) | `entry_gating` 스윙 4H EMA20 차단/허용, 신규상장 경로, 캔들 부족 차단 | `entry_gating.py(60, cand_rs)` vs `strategy_engine.py(65, rolling_rs_composite)` 정합성 검증 없음 |
| [test_runner_trend_strategy.py](file:///Users/yoonms5319/Desktop/AI/bithumb/tests/test_runner_trend_strategy.py) (69줄) | 러너 트레일링/익절 추세 추종 | (본 구조 분석 범위 외, 추세 청산 참고용) |

---

## 6. 향후 검토 옵션 (참고)

실거래 `MACRO_BEAR` 차단 규칙은 건드리지 않고 진행할 수 있는 안전한 후속 선택지입니다.

1. **문서·주석·프롬프트 드리프트만 선제 정리**: 4장의 저위험 항목(`gemini_analyzer.py` 레거시 `55/60` 표기, `strategy_engine.py` `%B`/초입 주석, `cycle_prefix.py` 주석, `market_intelligence.py` 폴백값 `60` 통일, `.env.sample` 등재) 현행화
2. **이중 검증 정합성 정비 (설계 검토 우선)**: `entry_gating.py`와 `strategy_engine.py`의 `RISK_OFF` 스윙 RS/알파 기준(`60/cand_rs` vs `65/rolling_rs_composite`) 단일화 및 `RS_LEADER_ALPHA_THRESHOLD_RISK_OFF` 정리 여부 검토
3. **`MACRO_BEAR` 알트 독주 기회비용 측정 (관찰 전용)**: `RECOVERY_OBSERVE`와 별도로 실주문 경로를 절대 열지 않는 `SHADOW_BEAR_RS_ALT` 기록(또는 과거 백테스트 비교)을 통해 "BTC 횡보 + 알트 강세" 구간의 실제 기대수익/MDD 확인
