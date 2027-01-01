# 업비트 AI 퀀트 트레이딩 봇

업비트에서 시세와 계좌 상태를 수집하고, 전략과 안전 조건에 따라 자동매매를 수행하는 Python 프로젝트입니다. 업비트 봇과 대시보드는 별도 프로세스로 실행됩니다. AI 판단은 전략의 보조 입력이며, 주문 안전과 리스크 조건을 대신하지 않습니다.

> **실거래 주의:** 설정에 따라 실제 자산으로 주문이 발생할 수 있습니다. 시작이나 재시작 전에 업비트 설정, `TRADING_MODE`, 보유 자산과 미해결 주문, 리스크 한도를 확인하고 운영 승인을 받으세요. 자동매매는 손실이 발생할 수 있습니다.

## 주요 기능과 구조

- 업비트의 시세 수집, 후보 선별, 진입·청산 및 포지션 보호
- 주문 저널과 REST 주문 대사, 업비트 상태 및 안전 조건 관리
- 대시보드의 상태·성과 조회와 원격 제어 기능
- Gemini 등 AI 제공자 연동, 보고서 생성 및 선택적인 스프레드시트 동기화

업비트 봇의 주요 상태 경로는 `data/upbit/`이며, 주요 로그는 `logs/trading_upbit.log`입니다. 상세 경계는 [아키텍처 문서](docs/project-design/architecture.md)를 참고하세요.

주문 접수 응답이나 WebSocket 이벤트만으로 체결이 확정되는 것은 아닙니다. REST 대사가 완료되지 않거나 상태가 불확실하면 신규 매수를 차단하도록 설계되어 있습니다. 운영 중에는 신규 매수 차단 상태와 기존 포지션 보호 상태를 각각 확인하세요. 자세한 내용은 [주문 및 안전성](docs/project-design/execution-and-safety.md)을 참고하세요.

## 설치

Python 3.11 이상이 필요합니다. 아래 명령은 macOS에서 프로젝트 루트 기준입니다.

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
```

개발 및 CI와 같은 린트 환경이 필요하면 다음을 실행합니다.

```bash
python -m pip install -r requirements-dev.txt
```

## 환경 설정

1. 새 설치 시 [.env.sample](.env.sample)을 참고해 공통 설정 파일 `.env`를 준비합니다. 이미 `.env`가 있다면 덮어쓰지 마세요. 예시에는 운영 전 검토해야 할 전략과 거래 모드 설정이 포함되어 있습니다.
2. 업비트 전용 설정은 `.env.upbit`에 분리합니다. 봇은 공통 `.env`를 읽은 뒤 `.env.upbit`의 값으로 덮어씁니다.
3. 업비트 인증 변수는 `UPBIT_ACCESS_KEY`, `UPBIT_SECRET_KEY`입니다. 신규 매수 AI에는 `UPBIT_GEMINI_API_KEY`가 사용됩니다. 관련 조건은 [거래소 격리 규칙](docs/agent-rules/exchange-isolation.md)을 참고하세요.
4. `DASHBOARD_HOST`, `DASHBOARD_PORT`, 내부 API 주소와 `DASHBOARD_ACTION_TOKEN`도 운영 환경에 맞게 검토합니다. 토큰이 비어 있으면 대시보드 명령이 차단됩니다.

키, 비밀값, 토큰, 계좌·주문 식별자를 문서나 저장소에 기록하지 마세요. `.env`와 거래소별 환경 파일은 Git 제외 대상입니다. 파일에 접근할 수 있는 사용자와 대시보드 노출 범위도 제한하세요.

### 거래 모드

두 봇의 클라이언트 생성 코드는 `TRADING_MODE=PAPER`일 때 공개 시세를 이용하는 `PaperBroker`를 어댑터에 연결하고 가상 계좌를 사용합니다. 거래소별 환경 파일이 공통 모드를 덮어쓸 수 있으므로 각 봇의 최종 설정을 확인해야 합니다. 설정이 없을 때 진입점은 실거래 계열 기본값을 사용합니다. PAPER 적용 범위 전체와 모든 별도 주문 경로가 실주문을 차단하는지는 이 문서 작성 시 검증하지 않았으므로, PAPER 설정만으로 모든 경로의 안전을 보장한다고 가정하지 마세요.

## 운영 명령어

아래 명령은 프로젝트 루트에서 실행합니다. 시작·재시작은 설정에 따라 실거래를 시작할 수 있고, 종료는 실행 중인 봇의 감시와 포지션 보호에도 영향을 줍니다. 현재 주문과 포지션을 확인하고 운영 승인을 받은 뒤 사용하세요.

| 명령 | 동작 |
| --- | --- |
| `./status_all.sh` | 활성 거래소와 통합 대시보드의 상태 확인 |
| `./start_all.sh` | 활성 거래소 봇과 통합 대시보드 시작 |
| `./stop_all.sh` | 활성 거래소 봇과 통합 대시보드 종료 |
| `./restart_upbit.sh` | 업비트 봇과 워치독 재시작 |
| `./restart_dashboard.sh` | 통합 대시보드 재시작 |
| `./restart_all.sh` | 전체 종료 후 활성 거래소와 대시보드 시작 |

봇 재시작 후에는 상태와 REST 주문 대사, 기존 포지션 보호 및 신규 매수 허용 여부를 확인하세요. 재시작 자체가 대사 완료를 의미하지 않습니다. 백그라운드 실행은 잠자기 방지나 재부팅 후 자동 시작을 설정하지 않습니다. 자세한 절차는 [운영 및 관측성](docs/project-design/operations-and-observability.md)을 참고하세요.

## 대시보드 접속

통합 대시보드 서버의 기본 포트는 `7979`입니다. 접속 주소는 실제 `DASHBOARD_HOST`와 `DASHBOARD_PORT` 설정에 따라 결정됩니다. 예를 들어 호스트를 `127.0.0.1`, 포트를 `7979`로 설정했다면 해당 컴퓨터에서 `http://127.0.0.1:7979`로 접속합니다. 코드의 호스트 기본값이 로컬 루프백이 아니므로, 설정하지 않은 상태에서 위 주소로 접속할 수 있다고 가정하지 마세요.

대시보드 서버가 기본적으로 조회하는 업비트 내부 API는 `127.0.0.1:17980`입니다. 포트와 주소는 설정에 따라 달라질 수 있습니다. 대시보드 실행 경로의 기본 접속 포트는 `7979`입니다. 실제 바인딩 주소는 설정과 시작 로그를 확인하세요.

Node.js 없이 `./start_all.sh` 또는 `./restart_dashboard.sh`를 실행하면 Python 내장 웹서버(`dashboard_server.py`)가 `dashboard/` 폴더를 직접 서빙합니다. 프론트엔드만 따로 개발할 때는 아래 [개발과 검증](#개발과-검증)의 Vite 개발 서버를 사용합니다.

대시보드 화면은 업비트 계좌·포지션·안전 상태·주문 대사 현황을 실시간으로 보여주고 원격 제어합니다.

- 4대 핵심 KPI 카드: 총 평가 자산, 금일 자산 변동(평가 손익), 실현 손익·승률, 공포탐욕지수·BTC 시장 레짐 뱃지
- 7대 알파 팩터 분석 칩: 보유 포지션과 신규 스캔 종목의 팩터 검증 결과 시각화
- TradingView 실시간 차트: 종목 클릭 시 차트 팝업
- 원격 비상 제어: 안전 확인 모달을 거치는 긴급 전량 매도(Panic Sell), 일시정지(Pause), 매매 재개(Resume)
- 실시간 주문 저널과 최근 거래 내역 타임라인

프론트엔드 모듈 구성과 개발 전용 안내는 [dashboard/README.md](dashboard/README.md)를 참고하세요.

## 개발과 검증

CI는 Python 3.11에서 다음 테스트와 지정된 모듈의 Ruff 검사를 실행합니다.

```bash
PYTHONPATH=src python -m unittest discover -s tests -p 'test_*.py' -q
ruff check src/operational_quality.py src/gemini_telemetry.py src/order_safety src/trading_bot_bootstrap.py src/trading_watchdog.py
```

CI는 추가로 `tools/check_design_docs.py`를 사용해 운영 코드 변경에 필요한 설계 문서 갱신을 확인합니다. 테스트 결과는 실행한 환경과 시점에 따라 확인해야 합니다.

프런트엔드 개발과 빌드에는 Node.js 및 npm이 필요합니다.

```bash
cd dashboard
npm install
npm run dev
```

Vite 개발 서버는 기본 포트 `5173`을 사용하며 `/api` 요청을 `http://127.0.0.1:7979`로 전달하도록 설정되어 있습니다. 이 프록시 주소는 백엔드의 실제 바인딩 설정과 맞아야 합니다. 빌드는 `dashboard/`에서 `npm run build`로 실행합니다.

## 디렉터리와 문서

| 경로 | 내용 |
| --- | --- |
| `src/` | 거래소 연동, 전략, 주문 안전, 프로세스 및 대시보드 서버 |
| `dashboard/` | 대시보드 화면과 프런트엔드 개발 설정 |
| `tests/` | 단위 및 회귀 테스트 |
| `scripts/` | 보고서 생성 등 보조 도구 |
| `data/`, `logs/` | 운영 상태와 로그. 거래소별 경계를 유지 |
| `docs/project-design/` | 상세 설계와 변경 이력 |

전체 문서 목록은 [설계 문서 인덱스](PROJECT_DESIGN.md)를 참고하세요. 특히 [전략 및 리스크](docs/project-design/strategy-and-risk.md), [주문 및 안전성](docs/project-design/execution-and-safety.md), [운영 및 관측성](docs/project-design/operations-and-observability.md)에 상세 정책이 있습니다. 개발 작업 규칙은 [AGENTS.md](AGENTS.md)에 있습니다.
