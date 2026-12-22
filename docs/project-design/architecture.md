# 아키텍처 및 거래소 경계

## 시스템 구성

Python과 `process_manager.py` 기반의 업비트 전용 자동매매 시스템이다. 업비트는 REST API, Public·Private WebSocket, Gemini·Groq Provider, 데이터 경로(`data/upbit/`), 로그(`logs/trading_upbit.log`), 내부 API 포트(`17980`)를 독립적으로 사용하고 대시보드(`7979`)가 이를 조회해 표시한다.

| 구성 | 업비트 | 공통·대시보드 |
| --- | --- | --- |
| 진입점 | `src/main_upbit.py`, `src/watchdog_upbit.py` | `exchange_runtime_factory.py`, `trading_runtime.py`, `trading_bot_bootstrap.py` |
| 통신 | `upbit_api.py`, Public·Private WS | `base_websocket.py` |
| 상태 | `data/upbit/` | 거래소 범위 원장·`state_store.py` |
| 로그·내부 API | `logs/trading_upbit.log`, 17980 | `dashboard_server.py`, `process_manager.py`, 7979 |
| 리포팅/동기화 | - | `src/sheets/` (`sync_worker.py`), 구글 스프레드시트 5분 동기화 |

## 핵심 흐름

1. 거래소별 REST·Public WebSocket에서 시세·호가를 수집하고 Private 이벤트는 bounded queue에 적재한다.
2. `TradingCycleEngine`이 REST 대사, 포트폴리오, 레짐, 스크리닝, 진입·청산을 공통 오케스트레이션으로 실행한다. 거래소 차이는 profile로만 주입한다.
3. `StrategyPolicy`가 확정봉 기반 후보를 평가하고 알트코인 포지션 사이징 하한(`MIN_ALT_ALLOC_PCT`) 균등화를 적용하며, `order_safety/`가 저널·멱등 주문·체결 증가분·쿨다운·호가 영향을 처리한다.
4. 각 거래소 상태 API는 독립 제공하며 통합 대시보드는 표시용으로만 합산한다.
5. `src/sheets/sync_worker.py`는 5분 주기로 업비트의 봇 미관리(수동 매수) 종목을 자동 수집하여 구글 스프레드시트에 Summary 탭 및 종목별 개별 탭(`UPBIT_BTC` 등)으로 시세와 손익 히스토리를 갱신한다.
6. `src/analysis_24h_generator.py`는 매일 09:00 KST에 `TradingBotBootstrap` 스케줄러에 의해 자동 실행되며, 업비트 수동 매수 종목(봇 관리 포지션 제외)에 대해 실시간 시세와 캔들 히스토리를 주입하고 Groq LLM(실패 시 또는 `ANALYSIS_24H_PREFER_LOCAL_LLM=true` 시 로컬 Ollama LLM 폴백)을 통해 24시간 분석 마크다운 보고서를 자동 생성하여 `24h/{SYMBOL}_24h_{YYYYMMDD}_UPBIT.md`로 저장한다.
7. **읽기 전용 로컬 LLM 및 외부 거시·김치 프리미엄 브리핑 (`src/local_llm_provider.py`, `src/external_macro_briefing.py`, `config/macro_events.json`)**: 실매매 의사결정 코어(`trading_runtime.py`, `trading_orchestrator.py`, `strategy_engine.py`, `order_safety/`)와 완전히 분리된 관찰자 계층이다. Python이 각 거래소 공개 BTC 시세, 해외 BTC 시세, 원/달러 환율, 로컬 거시 일정 캘린더를 직접 계산하고, 로컬 Ollama(`qwen3.5:9b`)는 확정 수치의 한국어 브리핑 JSON 요약과 리포팅 폴백(`daily_quant_reporter.py`, `analysis_24h_generator.py`)만 담당한다. 영속 캐시는 `data/{exchange}/external_macro_briefing.json`에 거래소별로 격리 저장된다.
8. **BUY 전용 2중 합의 관찰 워커 (`src/buy_consensus_shadow.py`, `scripts/buy_consensus_report.py`)**: 기본 비활성화(`AI_BUY_CONSENSUS_SHADOW_ENABLED=false`)이며, 활성화 시 최종 `BUY` 확정 건만 비블로킹 백그라운드 큐로 받아 `UPBIT_GROQ_API_KEY` 기반 독립 2차 검증 결과를 `data/upbit/buy_consensus_shadow.jsonl`에 격리 기록한다. 실거래 주문·체결·안전 게이트에는 개입하지 않는다.

`TradingCycleEngine`은 스윙 포지션별 4H 확정봉 장애의 관측 시작 시각을 프로세스 메모리에서 추적한다. 프로세스 재시작 시 4H 확정봉 상태를 다시 관측한다.

`KRW-HOLO`는 업비트의 수동 관리 종목으로 환경 설정, 스크리닝, 매수, 주문, 자산 평가, 실시간 청산과 긴급 매도의 자동 경로에서 제외한다.

- 시스템은 업비트 전용으로 동작하며, `process_manager.py`의 `all` 명령은 `upbit`과 `dashboard`를 대상으로 시작·상태 확인·종료를 수행한다.

