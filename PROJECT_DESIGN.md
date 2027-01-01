# Upbit AI Pro Quant Trading Bot (v9.26)

업비트 전용으로 운영하는 AI 퀀트 트레이딩 시스템의 설계 문서 진입점입니다. 기존 참조 호환성을 위해 이 경로는 유지하며, 실제 설계의 단일 원본은 아래 하위 문서입니다.

> [!IMPORTANT]
> 코드·전략·안전 정책·데이터 흐름·운영 절차를 변경할 때는 관련 설계 문서와 [변경 이력](docs/project-design/changelog.md)을 같은 변경에서 갱신해야 합니다. 정책 수치는 코드의 `StrategyPolicy`와 실제 실행 경로가 단일 기준입니다.

## 설계 문서 목차

| 문서 | 책임 | 갱신 시점 |
| --- | --- | --- |
| [아키텍처](docs/project-design/architecture.md) | 디렉터리, 모듈, 거래소별 프로세스·데이터 경계 | 모듈·경로·구동 흐름 변경 |
| [전략 및 리스크](docs/project-design/strategy-and-risk.md) | 진입·청산·레짐·비중·쿨다운·백테스트 | 전략·임계값·AI 판단·리스크 변경 |
| [주문 및 안전성](docs/project-design/execution-and-safety.md) | 주문 저널, 확정 체결, REST 대사, WebSocket | 주문·체결·재조정·포지션 보호 변경 |
| [운영 및 관측성](docs/project-design/operations-and-observability.md) | 대시보드, 알림, 텔레메트리, 워치독 | 운영 절차·로그·관측 변경 |
| [변경 이력](docs/project-design/changelog.md) | 버전별 구현·안전 영향·검증 | 모든 기능 변경 |

## 문서 경계

- 미체결 재정정 순서와 REST 취소·체결 기록 경계는 [주문 및 안전성](docs/project-design/execution-and-safety.md)을 따른다.

- 대시보드 통합 탭의 활성 거래소 기준 신규 매수 상태와 거래소별 수신·생성 시각, 이전 응답, 실시간 손절 검사 표시 기준은 [대시보드 조회 상태](docs/project-design/operations-and-observability.md#대시보드-조회-상태)를 따른다.
- 대시보드의 회계 연결 차단 거래 보완 기준은 [운영 및 관측성](docs/project-design/operations-and-observability.md)을 따른다.

- macOS 개별 재시작 스크립트의 백그라운드 실행·워치독 감시·상태 확인과 업비트 Gemini 진입 안전 상태 표시는 [운영 및 관측성](docs/project-design/operations-and-observability.md)을 따른다.
- 업비트의 [Gemini 진입 차단 복구](docs/project-design/operations-and-observability.md#gemini-진입-차단-복구)는 별도의 스케줄 작업으로 실행한다.
- DB 연결 수명과 요청 스레드 종료 후 자원 회수는 [운영 및 관측성](docs/project-design/operations-and-observability.md)의 SQLite 연결 관리 절차를 따른다.
- 스윙 손절 경로 일관성 및 계획 진입가 상한은 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
- BTC 거시 레짐의 확정 일봉 선택과 09:00 KST 캐시 갱신은 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
- BTC 거시 레짐의 일봉 시각과 캐시 상태는 [운영 및 관측성](docs/project-design/operations-and-observability.md#상태-및-관측-데이터)의 감사 로그에서 확인한다.
- 4시간 확정봉 장애 시간과 AI 동적 손절의 공통 보호 기준은 [전략 및 리스크의 진입·청산·리스크](docs/project-design/strategy-and-risk.md#진입청산리스크)를 따른다.
- 백테스트의 합성 4시간봉과 운영 재현 한계는 [운영 및 관측성](docs/project-design/operations-and-observability.md)을 따른다.
- `docs/agent-rules/`는 작업 규칙의 단일 원본이고, 이 문서 묶음은 실제 구현 구조와 동작 흐름을 설명한다.
- 업비트의 키, API 클라이언트, 포트, 주문 상태, 데이터, 로그, 거래 메모리를 안전하게 격리한다.
- 주문 ACK, `OPEN`, Private WebSocket 이벤트는 체결 확정이 아니다. REST 대사 전 신규 BUY는 fail-closed로 차단하며 기존 포지션 보호는 유지한다.

단일 종목·포트폴리오 백테스트와 Walk-Forward의 UTC 정렬, 시간봉 집계, 예약 체결, BTC 관측 레짐, 급락 보호 유예 및 청산 로그 기준은 [전략과 리스크](docs/project-design/strategy-and-risk.md)에서 확인한다. 주문 저널 저장 실패 처리는 [체결과 안전](docs/project-design/execution-and-safety.md)에서 확인한다.

- AI 진입·후보 순위 캐시의 재사용 조건은 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
- 실거래와 격리된 진입 후보 병행 평가(연구 기록, 기본 비활성화)의 규칙·쿼터·조회 절차는 [운영 및 관측성](docs/project-design/operations-and-observability.md#진입-후보-병행-평가-연구-기록-기본-비활성화)을 따른다.
- 거래 메모리 비동기 AI 사후 복기 및 레짐·전략별 교훈 선별 주입 규칙은 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
- 실거래와 격리된 Gemini + Groq BUY 전용 2중 합의 검증(관찰/Shadow 모드, 기본 비활성화)의 규칙·격리·비교 리포트 절차는 [운영 및 관측성](docs/project-design/operations-and-observability.md#buy-전용-2중-합의-검증-관찰--shadow-모드-기본-비활성화)과 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
- BTC 1D EMA60 거시 레짐 스위치(하락장 추세 스윙 차단)와 1H 과매도 평균회귀(기본 관찰/Shadow 모드, `scripts/mr_shadow_report.py`) 규칙은 [전략 및 리스크](docs/project-design/strategy-and-risk.md)를 따른다.
