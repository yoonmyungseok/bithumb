# 변경 이력

## 2026-12-22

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
