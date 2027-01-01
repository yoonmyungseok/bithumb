# 아키텍처 및 거래소 경계

## 시스템 구성

Python과 `process_manager.py` 기반의 업비트 전용 자동매매 시스템이다. 업비트는 REST API, Public·Private WebSocket, Gemini·Groq Provider, 데이터 경로(`data/upbit/`), 로그(`logs/trading_upbit.log`), 내부 API 포트(`17980`)를 독립적으로 사용하고 대시보드(`7979`)가 이를 조회해 표시한다.

| 구성 | 업비트 | 공통·대시보드 |
| --- | --- | --- |
| 진입점 | `src/main_upbit.py`, `src/watchdog_upbit.py` | `exchange_runtime_factory.py`, `trading_runtime.py` (`src/runtime/`), `trading_bot_bootstrap.py` |
| 통신 | `upbit_api.py`, Public·Private WS | `base_websocket.py` |
| 상태 | `data/upbit/` | 거래소 범위 원장·`state_store.py` |
| 로그·내부 API | `logs/trading_upbit.log`, 17980 | `dashboard_server.py`, `process_manager.py`, 7979 |
| 리포팅/동기화 | - | `src/sheets/` (`sync_worker.py`), 구글 스프레드시트 5분 동기화 |

### `src/runtime/` 사이클 모듈 구성 (`TradingCycleEngine` 위임)

`src/trading_runtime.py`의 `TradingCycleEngine`은 5분 사이클 전체 오케스트레이션 파사드와 기존 import/패치 호환성 경계만 유지하며, 세부 실행 로직은 `src/runtime/` 하위 모듈로 분리되어 있다.

| 모듈 | 역할 |
| --- | --- |
| `models.py` | 런타임 설정·컨텍스트·프로필·입출력 DTO 12종 및 `format_krw_display()` |
| `guards.py` | 긴급청산 안전 검증, 외부 거시 일정 컨텍스트 로더, 이벤트 기반 보유평가 스위치 |
| `swing_cache.py` | 사이클 단위 스윙 진입 판정 캐시 (`evaluate_swing_entry_cached`) |
| `cycle_prefix.py` | `.env`/오버라이드 로드(`load_cycle_environment`) 및 사이클 사전 준비(`execute_cycle_prefix`) |
| `macro_warmup.py` | 봇 기동 시 Groq·Gemini 거시 레짐 선제 웜업(`run_macro_regime_warmup`) |
| `ai_priority.py` | 사이클 AI 예산 산출(`resolve_cycle_ai_budget`) 및 우선순위 큐 정렬(`sort_markets_by_ai_priority`) |
| `market_loop.py` | 마켓 루프 사전 컨텍스트(AI 예산·BTC 4H·우선순위 정렬·유효 베타) 준비(`prepare_market_loop_context`) |
| `priority_exits.py` | 이벤트 기반 보유평가 판정 및 분할익절·트레일링·타임스탑·AI 긴급청산(`execute_priority_exits`) |
| `shadow_recovery.py` | `MACRO_RECOVERY` 구간 스윙 후보 읽기 전용 관찰 기록(`record_shadow_recovery_swing`) |
| `shadow_bear_rs.py` | `MACRO_BEAR` 구간 알트 RS 주도주 읽기 전용 관찰 기록(`record_shadow_bear_rs_alt`) |
| `entry_gating.py` | 거시 레짐·평균회귀·반등·모멘텀·AI 진입 게이팅 및 감사 페이로드 조립(`execute_entry_gating`) |
| `cycle_stop_loss.py` | 5분 사이클 손절 검사(`execute_cycle_stop_loss`) |
| `buy_execution.py` | Fail-Closed 게이트·포지션 사이징·호가 보정·매수 주문 제출(`execute_buy_execution`) |

### `dashboard/src/modules/` 대시보드 프론트엔드 모듈 구성 (`app.js` 진입점)

`dashboard/src/app.js`는 상태 폴링·뷰 라우팅·`window.*` 전역 바인딩 파사드 역할을 유지하며, 도메인 로직은 무빌드 ES Module(`dashboard/src/modules/*.js`)로 분리되어 있다.

| 모듈 | 역할 |
| --- | --- |
| `state.js` | 대시보드 전역 `state` 및 `exchangeNames` 단일 원본 |
| `api.js` | `getApiBaseUrl()`, 세션 제어 토큰(`X-Dashboard-Action-Token`) 헤더 및 `apiFetch`/`apiFetchJson` |
| `formatters.js` | 원화·퍼센트·시각(`formatStatusTime`)·전략/레짐/체결 배지 포매터 |
| `portfolio.js` | 보유 포지션·신규 후보·의사결정 피드·확정 체결·최근 거래·주문 저널 렌더링 |
| `analytics.js` | 전략 분석(`#view-analytics`), AI 진단 카드, 7일 비교 백테스트 연동 |
| `settings.js` | 제어 액션 모달·설정 모달·프리셋·변경 이력·7일 백테스트 비교 |
| `charts.js` | 14일 자산 Canvas 차트·일일 이력 테이블·TradingView 종목 차트 모달 |
| `reports.js` | 일일 퀀트/외부 시장 보고서 및 24h 종목 분석 보고서 뷰 |

## 핵심 흐름

1. 거래소별 REST·Public WebSocket에서 시세·호가를 수집하고 Private 이벤트는 bounded queue에 적재한다.
2. `TradingCycleEngine`이 REST 대사, 포트폴리오, 레짐, 스크리닝, 진입·청산을 공통 오케스트레이션으로 실행한다. 거래소 차이는 profile로만 주입한다.
3. `StrategyPolicy`가 확정봉 기반 후보를 평가하고 알트코인 포지션 사이징 하한(`MIN_ALT_ALLOC_PCT`) 균등화를 적용하며, `order_safety/`가 저널·멱등 주문·체결 증가분·쿨다운·호가 영향을 처리한다.
4. 각 거래소 상태 API는 독립 제공하며 통합 대시보드는 표시용으로만 합산한다.
5. `src/sheets/sync_worker.py`는 5분 주기로 업비트의 봇 미관리(수동 매수) 종목을 자동 수집하여 구글 스프레드시트에 Summary 탭 및 종목별 개별 탭(`UPBIT_BTC` 등)으로 시세와 손익 히스토리를 갱신한다.
6. `src/analysis_24h_generator.py`는 매일 09:00 KST에 `TradingBotBootstrap` 스케줄러에 의해 자동 실행되며, 업비트 수동 매수 종목(봇 관리 포지션 제외)에 대해 실시간 시세와 캔들 히스토리를 주입하고 Groq LLM(실패 시 관찰용 Gemini Flash-Lite 폴백)을 통해 24시간 분석 마크다운 보고서를 자동 생성하여 `24h/{SYMBOL}_24h_{YYYYMMDD}_UPBIT.md`로 저장한다.
7. **읽기 전용 관찰 Gemini 및 외부 거시·김치 프리미엄 브리핑 (`src/gemini_observer.py`, `src/external_macro_briefing.py`, `config/macro_events.json`)**: 실매매 의사결정 코어(`trading_runtime.py`, `trading_orchestrator.py`, `strategy_engine.py`, `order_safety/`)와 완전히 분리된 관찰자 계층이다. Python이 각 거래소 공개 BTC 시세, 해외 BTC 시세, 원/달러 환율, 로컬 거시 일정 캘린더를 직접 계산하고, 관찰용 Gemini Flash-Lite(`src/gemini_observer.py`, 트레이딩 경로와 통일한 2종 순차 시도·쿼터 가드·시도 기록 재사용)는 확정 수치의 한국어 브리핑 JSON 요약과 리포팅 폴백(`daily_quant_reporter.py`, `analysis_24h_generator.py`)만 담당한다. 총 쿼터 사용률이 관찰 상한(`GEMINI_OBSERVER_MAX_QUOTA_PCT`, 기본 70%)에 닿으면 관찰 호출을 자발적으로 건너뛰어 실매매 분석 쿼터를 보호하고 Groq·수치 템플릿 폴백으로 넘긴다. 영속 캐시는 `data/{exchange}/external_macro_briefing.json`에 거래소별로 격리 저장된다.
8. **BUY 전용 2중 합의 관찰 워커 (`src/buy_consensus_shadow.py`, `scripts/buy_consensus_report.py`)**: 기본 비활성화(`AI_BUY_CONSENSUS_SHADOW_ENABLED=false`)이며, 활성화 시 최종 `BUY` 확정 건만 비블로킹 백그라운드 큐로 받아 `UPBIT_GROQ_API_KEY` 기반 독립 2차 검증 결과를 `data/upbit/buy_consensus_shadow.jsonl`에 격리 기록한다. 실거래 주문·체결·안전 게이트에는 개입하지 않는다.

`TradingCycleEngine`은 스윙 포지션별 4H 확정봉 장애의 관측 시작 시각을 프로세스 메모리에서 추적한다. 프로세스 재시작 시 4H 확정봉 상태를 다시 관측한다.

`KRW-HOLO`는 업비트의 수동 관리 종목으로 환경 설정, 스크리닝, 매수, 주문, 자산 평가, 실시간 청산과 긴급 매도의 자동 경로에서 제외한다.

- 시스템은 업비트 전용으로 동작하며, `process_manager.py`의 `all` 명령은 `upbit`과 `dashboard`를 대상으로 시작·상태 확인·종료를 수행한다.

