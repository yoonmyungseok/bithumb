# 대시보드 프론트엔드

업비트 봇의 실시간 상태·성과 조회와 원격 제어를 담당하는 SPA(Single Page Application) 프론트엔드입니다. 설치, 환경 설정, 운영 명령어와 접속 기본값은 루트 [README.md](../README.md)의 "대시보드 접속" 절을 단일 원본으로 따릅니다.

## 개발 모드

Node.js와 npm이 필요합니다.

```bash
cd dashboard
npm install
npm run dev
```

Vite 개발 서버는 기본 포트 `5173`을 사용하며 `/api` 요청을 `http://127.0.0.1:7979`로 전달합니다. 이 프록시 주소는 백엔드의 실제 바인딩 설정(`DASHBOARD_HOST`, `DASHBOARD_PORT`)과 맞아야 합니다.

## 프로덕션 빌드

```bash
cd dashboard
npm run build
```

빌드 결과는 `dist/` 폴더에 정적 번들로 생성됩니다. Node.js 없이 Python 내장 웹서버가 `dashboard/` 폴더를 직접 서빙하는 기본 실행 경로와는 별개입니다.

## 구조

진입점은 `src/app.js`이며, 상태 폴링·뷰 라우팅·`window.*` 전역 바인딩 파사드 역할을 유지합니다. 도메인 로직은 `src/modules/`에 분리되어 있습니다.

| 모듈 | 역할 |
| --- | --- |
| `state.js` | 전역 `state`와 거래소 이름 단일 원본 |
| `api.js` | API 기본 주소와 토큰 헤더, `apiFetch` 계열 |
| `formatters.js` | 금액·퍼센트·시각·배지 포매터 |
| `portfolio.js` | 포지션·후보·결정 피드·체결·주문 저널 렌더링 |
| `analytics.js` | 전략 분석 뷰와 AI 진단 카드 |
| `settings.js` | 제어 액션·설정 모달·프리셋·변경 이력 |
| `charts.js` | 자산 차트와 종목 차트 모달 |
| `reports.js` | 일일 리포트와 24h 분석 보고서 뷰 |

공용 유틸리티는 `src/utils/`(`markdown.js`, `sanitize.js`)에 있습니다. 모듈별 상세 책임은 [아키텍처 문서](../docs/project-design/architecture.md)의 대시보드 프론트엔드 모듈 구성을 따릅니다.
