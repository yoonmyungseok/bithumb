# 운영 및 관측성 설계

전략·손절 로그는 저가 종목의 가격을 소수점 8자리로 출력한다. 기존 거래 메모리의 실현손익은 매수 수수료를 제외한 값이므로 왕복 비용을 포함한 손익과 구분한다.

주문 직전의 비용 가정 손익비는 실제 주문가와 계획 목표·손절가를 사용한 추정치다. 체결, 급락 갭, 부분 익절이나 추세 청산을 보장하지 않으며 계산이 불가능하면 그 사실을 기록한다.

업비트 봇과 대시보드는 독립 프로세스로 구동한다. 대시보드는 업비트 내부 API(`127.0.0.1:17980`)를 조회해 표시한다. 민감한 키, 시크릿, 토큰, 계좌·주문 식별자는 API·로그·대시보드에 노출하지 않는다. 대시보드 백엔드는 `enabled_exchanges=["upbit"]`·`default_exchange="upbit"` 메타데이터를 내려주며, 프론트엔드는 업비트 전용 UI를 렌더링한다.

## Gemini 진입 차단 복구

- 업비트 프로세스의 독립 작업이 스케줄러 가동 15초 뒤부터 5분마다 Gemini 차단을 확인한다. 차단 중이고 전용 키가 설정된 경우에만 `ListModels`를 새로 조회하고, 기존 매수용 Flash-Lite 순서와 쿼터·쿨다운 정책에 따라 고정 점검 JSON을 요청한다.
- 유효한 `{"status":"ok"}`를 받으면 점검 시작 시 확인한 차단이 여전히 유효한지 확인한 뒤 저장한다. 호출 실패·응답 불일치·최신 차단 변경·저장 실패 시 기존 차단을 유지한다. 점검은 주문·계좌 API를 사용하지 않으며 시장 레짐이나 주문 안전 게이트를 변경하지 않는다.
- 정상 복구는 `[업비트 Gemini 복구 점검]` 로그와 업비트 상태 API의 `api_usage.gemini.entry_safety`에서 확인한다. 이때 `entry_blocked=false`, `context=entry_recovery`, `http_status=200`이 기록된다.

## 상태 및 관측 데이터

- `market_intelligence` Groq 전송은 `[Groq 시장 분석 HTTP 시도]` 로그에 시작 시각(UTC), 기본 모델명(그 외 `other`), HTTP 상태 또는 `no_response`를 남긴다. 400 재시도와 모델 폴백은 각각 기록하며 키·요청·응답 본문은 기록하지 않는다. 시작 시각을 KST로 변환해 시간대별 시도와 429 비율을 계산할 수 있다. 프로세스 종료나 로그 유실 시 누락될 수 있으며 기존 일일 쿼터 계측과 별개다. 적용 전 이력은 용도별로 복원할 수 없다. 호출 주기 기본 900초와 레짐 캐시 유효기간 1200초는 변경하지 않는다.

- API·Gemini 텔레메트리는 거래소별 호출량, 쿼터, 실패, 폴백, 캐시 적중을 분리해 기록하며(`GeminiAnalyzer._record_cache_hit()`가 `GeminiTelemetry`와 설정된 `AIProviderTelemetry` 양쪽에 동기 반영), 일일 쿼터 안전선은 95%(평시) 및 98%(긴급 탈출)로 관리한다. 쿼터 소진으로 등록된 쿨다운은 임계치 상향이나 PT 자정 롤오버 시 자동 해제된다. 대시보드 UI는 구글 콘솔(Google AI Studio)의 RPD 집계 기준과 직관적으로 일치하도록 성공한 유효 호출량(`api_success`)을 주 지표로 표기하며, 구글 429 방어를 위한 총 HTTP 시도량과 오류 건수를 별도로 투명하게 병기한다.
- 사이클 관측성은 REST 대사, 포트폴리오, 후보 탐색, 캔들 조회, AI 분석, 주문 처리의 지연을 집계한다.
- `logs/trading_upbit.log`의 `[거시 레짐 감사]`는 판정 사이클마다 확정 일봉의 `btc_1d_candle_start`·`btc_1d_candle_end`(KST, ISO 8601), `btc_1d_close`, `btc_1d_ema100`, `btc_1d_cache_status`를 남긴다. 추세 스윙 차단과 평균회귀 판단에는 같은 값을 `strategy_decisions` 페이로드에 저장한다.
- 일봉 캐시 상태는 캐시에서 읽은 `REUSED`, 응답으로 캐시를 채운 `REFRESHED`, 캐시를 사용하지 않는 과거 시각 조회의 `BYPASSED`, 사용할 응답을 받지 못한 `UNAVAILABLE`, 소스에서 상태를 제공하지 않은 `UNKNOWN`으로 구분한다. 캐시 갱신 성공과 레짐 판정에 필요한 봉 확보 여부는 각각 기록한다.
- Provider 키 누락·AI 실패·스키마 실패는 신규 BUY만 차단하고, 기존 포지션 보호와 REST 대사는 계속한다.
- 업비트 Gemini 대시보드의 진입 안전 표시는 매매 엔진과 동일한 계측 인스턴스의 상태를 사용한다.
- 실거래 안전 상태(`safety`)는 거래소별로 `신규 BUY 허용/차단`, `REST 대사(reconciliation_state)`, `Private WebSocket(private_ws)` 및 `Public WebSocket(feed)` 상태를 분리해 노출한다. `BasePrivateWebSocketClient.get_health_status()`는 자격 증명을 노출하지 않고 연결 상태·재연결 횟수·대기 이벤트 수를 제공하며, 통합 대시보드는 거래소별 상태를 보존한 채 요약한다.
- AI·필터 의사결정 피드(`recent_decisions`, `decision_summary`)는 거래소별 SQLite(`strategy_decisions`)에서 최근 스캔·진입·필터 탈락 이력을 조회해 최근 1시간 요약과 상위 탈락 사유 TOP 3를 제공하며, 내부 코드(`action`, `policy_mode`)는 보존하고 UI 경계에서만 한국어 라벨로 표시한다.
- **전략 진단 분석 뷰(`src/analytics_service.py`, `#view-analytics`)**: 거래소별 SQLite(`strategy_decisions`, `trade_memory`)를 읽기 전용(`mode=ro`, 30초 TTL 캐시)으로 집계해 `/api/analytics/funnel`(진입 필터 병목 퍼널, 세부 차단 사유 TOP 10, 알파 스코어 분포)과 `/api/analytics/kpi`(청산 사유·시장 레짐·보유 시간·KST 시간대별 장기 KPI)를 제공한다. 실거래 DB 쓰기 경로나 주문 경로에 영향을 주지 않으며 거래소 격리를 유지한다.
- **전략 분석 읽기 전용 로컬 AI 진단(`src/analytics_advisor.py`, `GET /api/analytics/advisor`, `#analytics-advisor-card`)**: `#view-analytics`의 온디맨드 `[AI 진단 실행]` 버튼으로만 호출되며, 관찰용 Gemini Flash-Lite(`GeminiObserverProvider`, `task="analytics_advisor"`)를 사용해 퍼널·KPI 병목과 `BacktestRunner.CONFIG_TO_POLICY_MAP`·`COMMON_CONFIG_SCHEMA` 공통 허용 5종 파라미터(`TRAILING_START_PCT`, `TRAILING_STOP_PCT`, `MAX_ALT_ALLOC_PCT`, `MIN_ALT_ALLOC_PCT`, `MAX_TOTAL_EXPOSURE_PCT`)의 비교 제안 JSON을 생성한다. 표본 부족(`total_scans < 20` 및 `total_trades < 3`) 시 추론을 생략하고, 쿼터 부족·오류 시 결정론적 수치 요약으로 폴백(Fail-Open)하며, 실거래 설정 자동 반영 없이 사용자가 선택한 제안만 기존 `POST /api/backtest/run`(인증 토큰 필수)으로 전달한다.
- **설정 모달 백테스트 비교 시뮬레이터(`src/backtest_runner.py`)**: `QuantBacktester`를 래핑해 `POST /api/backtest/run`(원격 제어 토큰 검증, 동시 1건 뮤텍스 제한)과 `GET /api/backtest/status`로 현재 설정 vs 변경안의 최근 7일 포트폴리오 성과 비교를 비동기로 제공한다. 실거래 주문 경로와 완전 분리되며, 시뮬레이션 중 임시 오버라이드한 `StrategyPolicy` 속성은 `finally`에서 원복한다.
- 단일 종목 스윙 백테스트의 합성 4시간봉은 UTC 경계를 사용하고 누락된 5분봉이 있는 과거 구간은 추세 자료에서 제외한다. 포트폴리오 백테스트는 스윙 전용 운영 경로를 전부 재현하지 않는다.
- 포트폴리오 백테스터의 `entry_type="SWING"` 실험 경로는 시간축 불일치를 거부하고 스윙 진입·기본 손절·추세 청산을 적용한다. 실시간 호가, 2차 익절, 운영 트레일링, AI와 대사는 아직 재현하지 않으므로 운영 성과 평가로 사용하지 않는다. 대시보드 비교 경로는 이 실험 모드를 호출하지 않는다.
- 확정 체결 후 손익 상태 파일의 저장 실패는 통계 갱신을 취소하고 재대사 오류를 전달한다. 다른 저장소의 복구와 매수 수수료 배분은 이 보강으로 완성되지 않는다.
- **전략 프리셋 및 설정 변경 이력(`src/runtime_config.py` `ConfigPresetStore`)**: 거래소별 `data/{exchange}/config_presets.json`·`config_history.jsonl`에 내장 프리셋 3종(`방어형`, `표준형`, `추세추종형`), 사용자 프리셋, 그리고 `COMMON_CONFIG_SCHEMA` 키 기준의 변경 diff 이력만 저장(민감정보 저장 차단)한다. `/api/config/presets`, `/api/config/history`로 제공하며 대시보드 14일 일일 성과 차트에 설정 변경일 마커를 표시한다.
- 원격 제어 액션(`pause` / `pause_buy`, `resume` / `resume_buy`)은 기존 보유 포지션의 손절·트레일링 익절 감시를 유지한 채 신규 매수만 중지/재개하며, 비정상 운영 로그(`/api/alerts`)는 `WARNING` 이상만 노출하고 자격 증명 마스킹을 유지한 상태에서 수준(`ALL`/`ERROR`/`WARNING`)과 키워드 필터링을 지원한다.
- Public 가격 스트림 복구만으로 Private 주문·체결 정상화를 판단하지 않는다. 재연결 뒤 구독 상태와 REST 대사를 확인한다.
- 워치독은 거래소별 하트비트, stale 상태, crash-loop를 감시한다. 재시작과 실거래 활성화는 문서 변경과 별도의 운영 승인 사항이다.
- 대시보드 UI는 데스크톱 고밀도 다단 테이블과 스마트폰(sm 미만) 전용 반응형 카드 뷰(Card layout & Accordion)를 하이브리드로 지원한다. 모바일 환경에서 긴급 전량 매도 오터치를 방지하기 위해 터치 타겟과 간격을 분리하며, TradingView 차트 모달과 Canvas 성능 차트는 화면 회전(resize)에 즉시 반응하도록 설계되었다.
- 런타임 설정 매니저(`CommonConfigManager`)는 `MAX_ALT_ALLOC_PCT`, `MIN_ALT_ALLOC_PCT`뿐 아니라 AI 진입/스크리너 캐시 주기 및 사이클당 최대 AI 분석 후보 수(`MAX_AI_CANDIDATES_PER_CYCLE`)도 지원하여 대시보드 및 내부 API를 통해 봇 무중단 핫 리로드로 실시간 동적 조정 및 관측할 수 있다.
- 확정 체결 기준 운영 리포트(`src/confirmed_fill_performance.py`)는 주문 저널의 실제 체결량(`processed_executed_volume`)과 수수료만을 바탕으로 실현 레그 및 순손익(Net PnL)을 산출한다. 매도 주문에 대응하는 매수 주문 매칭 시 이미 이전 청산으로 전량 소진된 과거 매수 주문의 중복 매칭을 방지(체결 가용 수량 추적)하고, 매도 시각 이전의 유효 매수 주문이 없는 외부/수동 보유분 청산에 대해서는 매도 주문에 보존된 실제 계좌 평단가(`avg_buy_price`)를 기준 진입가로 채택하여 대시보드 최근 완료 거래 내역과의 손익 왜곡을 방지한다. 또한 평균 진입/청산·최대 슬리피지(`bps`), KST 시간대별(`hourly_kst_breakdown`) 및 시장 레짐별(`regime_breakdown`) 승률·순손익 집계를 함께 제공한다.
- 독립 리포팅 스크립트(`scripts/daily_performance_report.py`)를 통해 대화창이나 터미널에서 언제든 직전 24시간 양 거래소 비교 정밀 마크다운 보고서(`reports/daily_quant_report_YYYYMMDD.md`)를 즉시 생성·보관할 수 있다.
- 일일 퀀트 성과 분석 보고서(`reports/daily_quant_report_YYYYMMDD.md`)는 대시보드 서버(`src/dashboard_server.py`) 및 개별 봇 웹 서버(`src/web_server.py`)의 안전한 전용 API(`/api/reports`, `/api/report`)를 통해 대시보드에서 직접 열람할 수 있다. 대시보드 메인 상단 헤더의 [일일 퀀트 리포트] 메뉴를 통해 실시간 트레이딩 모니터링 메인 화면과 분리된 전용 페이지(`view-report`)로 전환되며, 날짜별 보고서 선택 드롭다운, 이전/다음 날짜 탐색, 새로고침, 마크다운 원문 복사, 다운로드 및 독립 전용 페이지(`/reports.html`) 직접 접근을 완벽히 지원한다. 임의 파일 노출 방지를 위해 정규식 패턴 검증과 상위 경로 탈출 검증을 fail-closed로 적용한다.
- 24h 종목 시세 흐름 및 전략 분석 보고서(`24h/{종목명}_24h_YYYYMMDD_UPBIT.md`, 과거 `_BITHUMB.md` 포함)는 대시보드 서버 및 개별 봇 웹 서버의 전용 API(`/api/analysis-24h`, `/api/analysis-24h/content`)를 통해 열람할 수 있다. 실시간 대시보드 및 일일 퀀트 리포트와 완전히 분리된 전용 화면([24h 종목 분석], `view-analysis-24h`) 및 독립 전용 페이지(`/analysis_24h.html`)를 제공한다. 기본 목록 조회 시에는 Google Drive 자동 동기화를 실행하지 않고(`auto_sync=False`) 로컬 `24h/` 파일과 60초 TTL 보유 종목 캐시(`_held_symbols_cache`)·목록 캐시(`_analysis_24h_cache`)만 사용해 즉시 응답한다(명시적 `auto_sync=True` 호출 시에만 Drive `24h_reports` 동기화). 종목별로 여러 날짜의 보고서가 존재하더라도 기본적으로 각 종목당 가장 최신 날짜의 보고서 1건만 목록에 노출(`only_latest=True`, 전체 조회는 `?all=true`)하여 과거 보고서 혼선을 방지한다. 종목 선택 드롭다운, 이전/다음 종목 탐색, 본문 마크다운 파싱 렌더링, MD 복사, 파일 다운로드, 최신일 역순 및 종목 심볼순 정렬, 디렉터리 트래버설 방어를 fail-closed로 지원한다.
- **전략 진단 분석([전략 분석], `view-analytics`, `dashboard/src/app.js`)**: `AnalyticsService`가 SQLite(`strategy_decisions`, `trade_memory`)를 읽기 전용으로 집계하는 퍼널·KPI 화면이며, 프론트엔드에서도 동일 거래소·기간 조합을 30초 TTL로 캐시(`state.analyticsCache`)해 탭 재전환 시 불필요한 재요청과 화면 초기화를 방지한다.
- **수동 매수 종목 Groq 24h 분석 보고서 스케줄러 자동화 (`src/analysis_24h_generator.py`, `src/sheets/manual_position_collector.py`)**: 업비트 봇의 `APScheduler`에 매일 오전 09:00 실행 태스크(`scheduler_24h_report_job_id`)가 등록되어, 봇 관리 포지션을 제외한 수동 매수 종목에 대해서만 Groq API(실패 시 관찰용 Gemini Flash-Lite 폴백)를 호출해 최근 24시간 시세, 캔들 히스토리, 포지션 평가손익 및 보유 평단가 기반 맞춤 대응 전략 보고서를 마크다운으로 자동 생성하여 `24h/{SYMBOL}_24h_{YYYYMMDD}_UPBIT.md`에 저장한다. CLI 도구(`scripts/generate_24h_reports.py`)로도 즉시 수동 실행할 수 있다.
- **외부 거시·김치 프리미엄 읽기 전용 브리핑 (`src/external_macro_briefing.py`, `src/gemini_observer.py`, `config/macro_events.json`)**: 대시보드 서버가 백그라운드 15분 주기로 거래소별 김치 프리미엄(%), 원/달러 환율, 거시 일정 주의 구간을 산출하고 관찰용 Gemini Flash-Lite(`GeminiObserverProvider`, `task="external_briefing"`)로 한국어 요약 JSON을 생성한다. 총 쿼터 사용률이 관찰 상한(`GEMINI_OBSERVER_MAX_QUOTA_PCT`, 기본 70%)에 닿으면 호출을 건너뛰어 실매매 분석 쿼터를 보호한다. 거시 일정은 무료 주간 경제 캘린더 JSON 피드(`MACRO_CALENDAR_FEED_URL`, 6시간 메모리·디스크 캐시 `data/shared/macro_calendar_cache.json`)에서 `USD` High-Impact 지표를 자동 동기화하고, 피드 장애·429 시 캐시 및 로컬 `config/macro_events.json`으로 폴백한다. 쿼터 부족·장애 시 수치 기반 기본 요약으로 즉시 폴백(Fail-Open)하며, `/api/status`의 `external_macro_briefing` 필드와 대시보드 참고 전용 카드(`#external_macro_briefing_card`)에 `textContent`로 안전 렌더링한다. `daily_quant_reporter.py`는 `Groq → Gemini Flash-Lite 2종(트레이딩 경로와 통일, 모델별 쿼터 가드·헤더 인증·시도 기록 적용) → 팩트 템플릿` 3단계 폴백을 사용한다. 리포트 2종의 Gemini 호출 성공/실패는 `GeminiTelemetry` 용도별(`daily_report`, `market_context_report`) 집계로 분리 기록되어 트레이딩 호출과 섞이지 않으며, 대시보드 Gemini 카드의 `📊 리포트 용도별` 행에 호출·실패율로 표시된다. 실매매 주문·레짐·비중 경로에는 일체 개입하지 않는다.
- **관찰 Gemini 호출 관측성 (`src/gemini_observer.py`)**: 별도 로컬 텔레메트리·대시보드 패널 없이 `GeminiTelemetry` 용도별 집계(`analytics_advisor`, `trade_review`, `external_briefing`, `analysis_24h` 컨텍스트)로 호출·성공·실패를 기록해 트레이딩 호출과 분리 집계한다. 기존 `#local_llm_panel` 카드 섹션과 `/api/status`의 `local_llm` 필드는 제거되었으며, 컴팩트한 3열 실거래 안전 상태(`#safety_panel`)와 Gemini·Groq 사용량 카드는 그대로 제공한다.
- **Groq AI 일일 사용량·토큰 텔레메트리 및 Provider 고도화 (`src/groq_telemetry.py`, `src/groq_provider.py`, `#api_card_groq_upbit`)**: `GroqTelemetry`가 UTC 일자(09:00 KST 리셋) 기준으로 거래소별(`data/<exchange>/groq_usage_daily.json`) Groq API 호출 건수, 성공/실패, 429 제한, 프롬프트/완료/총 토큰 사용량, 모델별·용도별(`market_intelligence`, `market_briefing`, `screener_rank`, `entry_eval`, `holding_eval`, `analysis_24h`, `daily_report`, `market_context_report`, `trade_review`) 집계를 원자적으로 영속화하며, `get_model_quota_status()`/`can_call_model()`로 모델별 RPD(1,000)·TPD(200,000) 사전 안전선(평시 95%, 긴급 98%)을 검증한다. `GroqProvider`는 `requests.Session` + `HTTPAdapter` 커넥션 풀링, 거래소별 모델 쿨다운 영속화(`data/<exchange>/groq_model_cooldowns.json`) 및 429(`Retry-After` 또는 일일 한도 UTC 자정)·404(24시간)·5xx(180초 기준)·타임아웃(300초 기준) 지수 백오프(상한 1,800초, HTTP 200 성공 시 연속 실패 카운터 초기화), 태스크별 `reasoning_effort`(`screener_rank`/`market_intelligence`/`market_briefing`은 `low`, `entry_eval`/`holding_eval`/`trade_review`/리포트는 `medium`, 미지원 400 시 1회 제거 재시도)를 적용한다. `BotController`와 `DashboardServer`는 `/api/status`의 `api_usage.groq` / `api_usage.groq_upbit`로 스냅샷을 노출하며(키 값 미노출, `configured` 불리언만 제공), 대시보드 UI는 업비트 중심의 `#api_card_groq_upbit` 카드에 RPD(1,000)·TPD(200,000) 진행률, 모델별 토큰·호출 현황, 지연시간 및 최근 오류를 표시한다.

- **대시보드 HTTP 보안 및 정적 서빙 경계(`src/web_common.py`, `dashboard/src/utils/sanitize.js`, `dashboard/src/utils/markdown.js`)**: 내부 트레이딩 코어 API(`17980`)는 `127.0.0.1` 루프백에만 고정 바인딩한다. 대시보드(`7979`) `DASHBOARD_HOST` 기본값은 `127.0.0.1`이며 Tailscale 원격 접속 시 환경변수로 바인딩하되 비로컬 바인딩에서는 `DASHBOARD_ACTION_TOKEN` 미설정 시 읽기·제어 API 모두 Fail-Closed(`401`)로 차단한다. 모든 `POST` 엔드포인트는 `Host` 헤더 화이트리스트(DNS Rebinding 차단), `Origin`/`Sec-Fetch-Site` 검증, `Content-Type: application/json` 검증(CSRF Simple Request 차단)과 `ALLOWED_REMOTE_ACTIONS` 화이트리스트를 적용하고 `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` 헤더를 반환한다. 정적 파일·보고서 경로는 `os.path.commonpath`와 `os.path.realpath`로 형제 디렉터리 우회를 차단하고, `POST` 본문은 1MB 상한을 검증한다. 프론트엔드 마크다운·테이블 출력은 `DOMPurify` + 강화된 로컬 폴백 새니타이저(`sanitize.js`), `escapeHtml` 및 `data-chart-*` 이벤트 위임으로 SPA(`app.js`)·폴백 HTML(`web_server.py`)·독립 뷰어(`reports.html`, `analysis_24h.html`) 전반에서 XSS를 방어한다. 정적 SPA 파일이 없는 환경에서는 `dashboard_server.py`의 `_render_unified_html()`이 최소 경량 안내 페이지만 제공한다.
- **상태 파일 크로스 프로세스 보호 및 Graceful Shutdown(`src/state_store.py`, `src/process_manager.py`, `src/trading_watchdog.py`)**: `write_json_atomically()`는 POSIX `fcntl.flock` 잠금과 원본·`.bak` 양쪽 임시 파일 + `fsync` + `os.replace` 원자 교체를 사용하며 비원자 덮어쓰기 폴백을 금지한다. 대시보드·리포터 등 읽기 전용 소비자는 `load_json_with_backup_recovery(..., allow_repair=False)`로 호출해 라이브 상태 파일을 `.bak`으로 역덮어쓰기하지 않는다. `process_manager.py`는 `ps` 커맨드라인 대조 후 `SIGTERM` 우선 대기(최대 12초) 뒤 미종료 시에만 `SIGKILL`로 에스컬레이션하고, `dashboard_server.py`도 `SIGTERM` 정상 종료를 처리한다. `trading_watchdog.py`는 단일 소유권 `flock` 확보 이후에만 PID 파일을 원자 기록하며 `.watchdog.lock` 파일은 unlink하지 않고 스폰 로그 핸들은 즉시 닫아 FD 누수를 방지한다.

상세 작업 규칙은 [대시보드·운영 규칙](../agent-rules/dashboard-operations.md)을 따른다.

## 대시보드 조회 상태

- 실거래 안전 패널은 상태 출처 안내 바로 아래에 표시한다. 손절 검사 관측은 매도 주문이나 체결의 보장이 아니며, 통합 자산에 이전 데이터나 거래소 누락 가능성이 있으면 자산 카드에 경고한다.
- 전략 진단은 실제 요청 거래소·기간·집계별 생성 시각과 기록 기반 추정임을 표시한다. 승인·제출은 체결로 표시하지 않으며, 퍼널과 KPI의 HTTP·네트워크 오류나 응답 거래소 불일치는 각각 표시하고 실패한 집계만 숨긴다. 현재 분석 API의 빈 응답만으로 DB 부재와 정상 빈 기록을 구분할 수 없어 원천 확인이 필요하다고 표시한다.
- 주문 목록은 거래소별 최근 최대 10건 중 최근 24시간에 해당하는 항목이다. 통합 목록에는 거래소명을 표시하고, 수량은 보고값으로 표시하며 누락된 수량은 확인 불가로 표시한다. 주문 상태만으로 확정 처리 수량을 새로 판정하지 않고 REST 대사와 확정 체결 내역 확인을 안내한다.
- 업비트 최근 완료 거래 내역은 거래 메모리를 우선한다. AI 사후 복기가 반영된 거래는 `lesson_source`(`gemini`/`groq`), `root_cause_tag`, `lesson`, `actionable_rule`을 함께 반환하고 대시보드 체결 사유 열에 출처 배지(`Gemini`/`Groq`)·원인 태그 배지·한 줄 교훈(툴팁에 권장 규칙)으로 표시한다. 회계 연결이 차단된 전량 매도가 최근 24시간 이내에 있고 직전 같은 종목 주문이 유일한 활성 원가 장부를 가진 확정 매수인 경우, 양쪽 REST 전량 체결 수량과 매도 주문의 계좌 평단가를 교차 확인한다. 조건이 충족되면 왕복 수수료를 차감한 실현손익을 `저널 대사`로 표시한다. 이 표시는 거래 메모리, 일일 손익, 주문 저널 및 주문 안전 정책을 갱신하지 않는다.
- 원격 제어 확인창은 선택한 대상 거래소를 명시하고 통합 응답의 최상위 성공 여부 대신 거래소별 응답을 구분한다. 응답 누락·전송 오류는 실행 실패로 단정하지 않으며 거래소별 실제 상태와 REST 대사를 확인한다.
- 금일 자산 변동은 봇 평가 자산과 일일 기준 자산의 차이로 표시한다. 일일 통계 DB, 거래 메모리 KPI, 확정 체결 저널 성과는 집계 원천이 달라 결과가 다를 수 있다. 현금 흐름이나 평가손익은 확인되지 않은 값으로 역산하지 않는다.
- 종목별 손절 검사 시각은 현재 상태 응답에 제공되지 않는다. 집계 관측만으로 미관측 종목을 추론하지 않으며, 개별 관측 제공은 API 계약·성능 검토가 필요한 별도 과제로 남긴다.
- 실시간 탭은 선택한 거래소의 상태 응답만 표시한다. 조회 전, 봇 초기화 중, 선택 응답 누락 및 오프라인 상태에서는 자산·주문·포지션을 조회 불가로 표시한다. 통합 탭은 활성 거래소만 상태 요약에 집계하며, 일부 조회가 불가능하면 통합 수치에 누락 또는 이전 값이 포함될 수 있다고 표시한다.
- 상단은 거래소별 마지막 유효 응답 수신 시각, 봇의 상태 생성 시각, 게이트웨이 집계 시각을 한국 시간으로 구분한다. 거래소 상태의 `status_observation`은 최근 조회 결과, 조회 완료 시각, 데이터 출처를 제공한다. 게이트웨이와 독립 봇의 `/api/status`는 `status_served_at`을 제공하고, 봇은 `status_snapshot_generated_at`을 성공한 스냅샷에만 기록한다. 자산 0원도 필수 필드와 출처가 유효하면 정상 수신에 포함한다.
- 조회 실패로 캐시를 반환하면 즉시 이전 데이터로 표시한다. 수신·생성·집계 중 확인된 시각이 하나라도 20초 이상 지나면 현재 안전 상태 판정을 보류하며, 60초 이상이면 상태값을 숨긴다. 이 기준은 화면 관측용이다. 필수 시각이나 출처가 없는 구형 응답은 신선도 확인 불가로 표시한다.
- 브라우저 상태 조회가 실패하면 이전 화면 정보라는 안내를 표시하고 신규 매수, REST 대사, Public·Private WebSocket의 현재 상태를 확인 불가로 표시한다. 새 응답의 화면 반영에 성공하면 안내를 갱신한다.
- 통합 대시보드는 활성 거래소가 2개 이상일 때만 통합 탭을 제공한다. 업비트 단독 운영에서는 통합 탭을 숨기고 업비트 탭만 표시하며, 독립 봇 화면에서도 해당 거래소 탭만 제공한다. 백엔드 `/api/status` 응답의 `combined` 계약은 기존 호환성을 위해 유지한다.
- 통합 신규 매수 상태와 차단 사유, 잠금 종목은 활성 거래소 기준으로 집계한다. 활성 거래소가 없거나 활성 봇이 오프라인이거나 안전 게이트를 통과하지 못하면 게이트웨이의 통합 매수 상태는 차단이다.
- 매수 상태는 신선도가 확인된 봇의 명시적 허용·차단 정보와 같은 거래소의 Gemini 차단 보고를 표시한다. 주문 접수와 Private WebSocket 이벤트는 관측 정보이며, 포지션과 체결 확정은 REST 주문 대사 검증을 기준으로 한다.
- `position_check_observation`은 표시 대상 포지션 중 최근 15초 안에 실시간 손절 검사에 도달한 종목 수와 마지막 관측 시각을 제공한다. 관측되지 않았거나 근거가 만료되면 확인 불가로 표시한다. 주기적 청산 경로의 실행과 매도 주문·체결은 이 관측 범위에 포함되지 않는다. 요청, 주문, 계좌 식별자는 관측값에 포함하지 않는다.

## macOS 개별 재시작

- 프로젝트 루트의 `./restart_dashboard.sh`, `./restart_upbit.sh`는 해당 서비스만 종료한 뒤 `process_manager.py <서비스> start --background`로 시작하고 터미널로 복귀한다. 봇은 거래소별 워치독이 구동하므로 기존 비정상 종료 복구와 하트비트 감시가 유지된다. 대시보드는 독립 백그라운드 프로세스로 실행한다. `process_manager.py all start/status/stop`과 `scripts/send_test_telegram.py`도 인자 미지정 시 `ENABLED_EXCHANGES` 환경변수에 등록된 활성 거래소만 대상으로 동작한다.
- 스크립트는 자신의 경로를 기준으로 프로젝트를 찾고 실행 가능한 `venv/bin/python3`, `venv/bin/python` 순으로 선택한다. 가상환경 누락 또는 종료 명령 실패 시 새 프로세스를 시작하지 않는다. Windows 전용 콘솔 PID 기록은 수행하지 않는다.
- Unix 백그라운드 프로세스는 새 세션으로 터미널의 세션·프로세스 그룹에서 분리한다. 입력은 `/dev/null`, 출력은 서비스별 기존 `logs/*_spawn.log`로 연결하고 부모의 로그 핸들은 즉시 닫는다. 스크립트는 시작 명령의 종료 코드를 전달하며 각 서비스를 같은 터미널에서 순차 실행할 수 있다.
- 상태는 `./status_all.sh`, 전체 종료는 `./stop_all.sh`, 개별 종료는 `venv/bin/python src/process_manager.py <서비스> stop`으로 수행한다. 터미널을 닫거나 셸에서 `Ctrl+C`를 누르는 것으로 이미 분리된 서비스를 종료하지 않는다. 대시보드 접속 주소는 기존 환경 설정을 유지하며 시작 로그로 확인한다.
- 백그라운드 실행은 시스템 잠자기 방지나 재부팅 후 자동 시작을 설정하지 않는다. 24시간 운영에는 전원·잠자기·네트워크 유지가 별도로 필요하며 재부팅 후 자동 시작은 별도 서비스 등록이 필요하다.
- `logs/`, `reports/`, `24h/`는 프로젝트 루트 심볼릭 링크를 통해 `/Volumes/WD/upbit-logs/` 하위에 저장할 수 있다. 시작·재시작 스크립트(`start_all.sh`, `restart_all.sh`, `restart_upbit.sh`, `restart_dashboard.sh`, `start_sheets_sync.sh`)는 `scripts/_common.sh`의 `ensure_external_log_storage()`를 호출해 심볼릭 링크 대상 디렉터리의 마운트 준비를 최대 30초 대기·검증한 뒤 프로세스를 기동하며, 접근 불가 시 즉시 실패 종료한다.

## SQLite 연결 수명과 파일 핸들 고갈 방지

- `DatabaseManager`는 거래소별 DB 경로 안에서 스레드별 연결을 재사용한다. 각 연결의 소유 `Thread` 객체를 함께 보관하고, DB 접근 전에 종료된 스레드의 연결을 닫아 DB·WAL 파일 핸들을 회수한다. 스레드 식별자 재사용으로 인한 오판을 피하며 실행 중인 스레드의 연결은 회수하지 않는다.
- SQLite 연결의 `with` 문은 커밋·롤백만 수행하므로 연결 종료를 대신하지 않는다. 대시보드 요청마다 생성되는 스레드가 끝나더라도 연결을 전역 집합에 보관하면 파일 핸들이 누적될 수 있다. 마지막으로 종료된 스레드의 연결은 다음 DB 접근 또는 명시적 `dispose()`에서 회수된다.
- 파일 핸들 고갈은 macOS에서 `Too many open files`뿐 아니라 DNS `NameResolutionError`로 나타날 수 있다. 운영 분석 시 거래소별 열린 DB·WAL 핸들 수와 별도 정상 프로세스의 DNS 조회 결과를 함께 확인한다.
- 수정본은 이미 실행 중인 프로세스에 자동 적용되지 않는다. 운영 승인을 받아 거래소별 봇을 순차적으로 정상 재시작한 뒤 DB 핸들 누적 여부, DNS·잔고 조회 복구와 REST 주문 대사를 확인한다. 재시작만으로 대사 완료나 신규 BUY 허용을 가정하지 않는다.

## 설계 문서 동반 갱신 검사

GitHub Actions는 `tools/check_design_docs.py`를 실행한다. `src/` 운영 코드가 변경되면 변경 이력 단일 원본인 `docs/project-design/changelog.md`와 최소 한 개의 설계 문서가 필요하며, 전략·주문 안전·운영·아키텍처 책임 경로는 각각 대응하는 설계 문서도 함께 변경되어야 한다. 테스트 파일만 변경한 경우에는 이 검사를 요구하지 않는다. 루트 `changelog.md`는 포인터이므로 검사 대상이 아니다.

- 24시간 보고서는 거래소 접미사로 동일 종목의 파일을 분리한다. 기존 접미사 없는 보고서도 열람하며, 최신 보고서는 거래소와 종목별로 구분한다. 동일 종목 조회가 모호하면 파일을 명시해야 한다.

- 보유 시세 평가가 불완전하면 신규 매수 차단 사유에 표시하고 일일 기준 자산·킬스위치 갱신을 보류한다. 대시보드 조회는 기준 자산을 변경하지 않는다.

- 포트폴리오 및 대시보드의 수동 소액 잔고 판정은 현재가가 아닌 매수원금 기준이다. 매수원금 5,000원 미만으로 확인된 수동 잔고는 시세 조회·평가에서 제외하며, 평단이 없으면 시세 누락에 따른 매수 차단이 유지될 수 있다.

- 통합형 외부 시장 환경 + 봇 대응 복기 리포트(`src/market_context_reporter.py`, `scripts/generate_market_context_report.py`)는 읽기 전용 관찰자 모듈로 동작하며, 외부 지표(BTC 24h 변동, 해외 시세·환율·김치 프리미엄, 거시 일정, 공포·탐욕 지수, 선물 펀딩비·미결제약정)와 거래소별 격리된 `market_intelligence.json`, `strategy_decisions`, `trade_memory` 집계를 결합해 `reports/market_context_report_{YYYYMMDD}.md`로 원자 저장한다. `src/main_upbit.py`와 `src/trading_bot_bootstrap.py`의 APScheduler에 매일 `09:01:00` KST 크론 잡(`upbit_market_context_report`, 실패·템플릿 폴백 시 최대 2회 지연 재시도)으로 연동되어 자동 발행된다. 기존 `daily_quant_report` 및 대시보드 API 계약은 변경하지 않으며, 대시보드는 별도 읽기 전용 엔드포인트(`/api/market-context-reports`, `/api/market-context-report`)와 리포트 뷰 유형 전환 버튼을 통해 조회한다.

설정 화면의 백테스트 비교에서 확정봉 또는 스윙 모드를 선택할 수 있다.
비교 결과에는 사용한 봉 수, 편도 수수료·슬리피지 가정과 과거 AI·호가 미재현을 표시한다.

## 진입 후보 병행 평가 (연구 기록, 기본 비활성화)

실거래에서 Gemini 분석을 받지 못한 후보 일부를 별도 프로세스(`src/parallel_entry_eval/`)에서 평가하고, 공개 시세 기반 사후 성과와 대조군을 비교하기 위한 독립 연구 도구다.

- **실거래 격리 원칙**: `PARALLEL_EVAL_ENABLED=false`가 기본값이며, 봇 시작 시 자동 실행되거나 주문 사이클에서 호출되지 않는다. 주문·잔고·Private WebSocket 클라이언트를 초기화하지 않고, 기존 `strategy_decisions` SQLite는 읽기 전용(`mode=ro`) URI로만 조회한다. 결과와 PT 일자 쿼터 상태는 별도 SQLite(`data/upbit/parallel_entry_eval.db`)에 영속 저장한다.
- **실거래 감사 기록 보강**: `src/trading_runtime.py`의 `MarketEntryInputs`에 선택적 `ai_budget_remaining` 필드를 추가하고, `process_entry_gating`의 `entry_audit_payload`에 공개 시장 특징(`public_market_features`), 안전 상태(`safety_state`), 게이트 결과(`gating_checks`), `ai_budget_exhausted`, `called_ai`, `local_allow_buy`, `alpha_score`, `strategy_path`만 추가했다. 기존 `action`, `policy_mode`, `block_reasons`, 진입 조건, 후보 순서, 캐시, 타임아웃은 변경하지 않았으며, 민감 정보(잔고·계좌/주문 식별자·키·원본 운영 로그·거래 메모리)는 포함하지 않는다.
- **실험 전용 자격 증명 및 단일 모델**: `PARALLEL_EVAL_GEMINI_API_KEY`, `PARALLEL_EVAL_GEMINI_PROJECT_ID`, `PARALLEL_EVAL_GEMINI_MODEL`이 모두 명시적으로 설정되고 실거래 키·프로젝트와 다를 때만 호출한다. 모델 목록 조회, 자동 재시도, 다른 모델 폴백을 두지 않는다.
- **PT 일자 기준 일일 20회 원자적 제한**: `America/Los_Angeles` 날짜 기준으로 HTTP 요청 직전에 `BEGIN IMMEDIATE` 트랜잭션으로 `attempts_used`를 1회 차감한다. 성공·실패·429·타임아웃·전송 불확실성 모두 차감을 유지한다. 429 발생 시 해당 PT 날짜의 추가 호출을 즉시 차단하며, 최소 호출 간격(`PARALLEL_EVAL_MIN_INTERVAL_SECONDS`, 기본 1800초)을 적용한다. 예산 저장소 오류 시 fail-closed로 호출을 중단한다.
- **후보 선정·대조군 매칭 규칙 (`v1.0`)**:
  - 그룹 A: 안전 상태가 명확히 통과이고 하드 게이트 통과 상태에서 확인 가능한 소프트 기준 1개(`alpha_score` 5점 이내, `orderbook_ratio` 0.05 이내, `pct_b` 0.05 이내, `rsi` 3.0 이내)에 근소하게 미달해 관망한 후보.
  - 그룹 B: 안전 상태가 명확히 통과이고 `local_allow_buy=true`이면서 `ai_budget_exhausted=true`로 AI 예산 소진이 명시적으로 확인된 후보.
  - 동일 `exchange:market:bar_5m_utc`는 한 번만 평가하며, 안전 상태·확정봉·제외 사유가 불명확한 행은 제외 사유를 집계한다.
  - Gemini 결과 확인 전에 동일 `(btc_regime, strategy_path, alpha_band)` 미호출 후보를 대조군(`CONTROL`)으로 매칭하고, 후보가 없으면 `UNMATCHED`로 기록한다.
- **평가·사후 성과**: 응답은 `'진입 우호'`, `'관망'`, `'정보 부족'` 중 하나와 `reason_codes`, `evidence_values` JSON 스키마로 엄격 검증하며 오류·타임아웃은 실패 상태로 남긴다(`관망` 변환 금지). 사후 성과는 판단 이후 첫 확정 5분봉 시가 기준 1시간·4시간 비용 공제 전/후 수익률 및 MFE/MAE를 계산하고(기본 편도 수수료 0.05%, 슬리피지 0.10%), 봉 누락·미확정 시 `MISSING_DATA` 또는 `PENDING`으로 둔다.
- **로컬 실행·조회·중단 명령**:
  - 상태 조회: `PYTHONPATH=src venv/bin/python -m parallel_entry_eval.cli status`
  - 후보 선정(Gemini 호출 없음): `PYTHONPATH=src venv/bin/python -m parallel_entry_eval.cli select`
  - 평가 실행(전용 설정 및 `PARALLEL_EVAL_ENABLED=true` 필수): `PYTHONPATH=src venv/bin/python -m parallel_entry_eval.cli evaluate --max-items 20`
  - 사후 성과 계산: `PYTHONPATH=src venv/bin/python -m parallel_entry_eval.cli outcomes`
  - 비교 리포트 조회: `PYTHONPATH=src venv/bin/python -m parallel_entry_eval.cli report`
  - 즉시 중단: `PARALLEL_EVAL_ENABLED=false` 유지(또는 프로세스 종료).
- **제한 사항**: 운영 Gemini 호출, 스케줄러 등록, 실거래 배포·재시작은 별도 승인 범위다. 기존 누적 `strategy_decisions` 행 중 새 메타데이터(`safety_state`, `public_market_features`, `ai_budget_exhausted`)가 없는 과거 이력은 선정 단계에서 불명확 표본으로 제외된다.

## BUY 전용 2중 합의 검증 (관찰 / Shadow 모드, 기본 비활성화)

- **실거래 완전 분리**: `AI_BUY_CONSENSUS_SHADOW_ENABLED=false`가 기본값이며, 활성화해도 `src/buy_consensus_shadow.py`의 단일 백그라운드 데몬 워커와 Bounded Queue(`AI_BUY_CONSENSUS_MAX_QUEUE=16`)가 비블로킹으로 실행되어 실거래 `BUY` 주문 지연이나 차단을 유발하지 않는다.
- **Blind 검증·격리 저장**: 업비트 전용 `UPBIT_GROQ_API_KEY`만 사용하고(공용 `GROQ_API_KEY` 금지), `SHADOW_FORBIDDEN_KEYS` 재귀 검사로 계좌 잔고·키·주문 ID·Gemini 1차 결론을 원천 차단한다. 결과는 `data/upbit/buy_consensus_shadow.jsonl`에 append-only로 영속 저장하며, `strategy_decisions`에는 DDL 변경 없이 `entry_audit_payload["buy_consensus_shadow"]` 참조 ID만 기록한다.
- **비교 리포트 조회**: `PYTHONPATH=src venv/bin/python scripts/buy_consensus_report.py` (사후 1H/4H 성과 포함 시 `--with-outcomes`, JSON 출력 `--json`)로 `AGREE_BUY` vs `VETO_HOLD` vs `FAILED` 성과 및 Enforcement 승격 기준을 점검한다.
