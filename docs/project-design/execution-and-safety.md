# 주문, 체결 및 안전성 설계

## 확정 체결 경계

ACK, `OPEN`, `PARTIALLY_FILLED`, Private WebSocket 이벤트는 체결 확정이 아니다. REST 주문 대사에서 체결 수량·잔량·평균가·수수료를 검증한 뒤에만 포지션, 손익, 보유 시간, 쿨다운, 거래 메모리를 갱신한다. `OrderJournal`과 `OrderFillProcessor`는 확정 체결 증가분만 반영해 중복 이벤트를 방지하고, 업비트 주문은 고유 `identifier`를 사용한다.

## 신규 BUY 안전 게이트 및 계좌 단위 대사 차단

`evaluate_pre_buy_submit_gate()`는 주문 직전에 최신가, 시세 WebSocket 상태, 대사 대기, 미해결 주문, 쿨다운, 호가 영향 조건을 재확인한다. 조회 실패, 0 이하 가격, `RECONCILIATION_PENDING`, 모순 상태, 호가 잔량 부족, 과도한 슬리피지는 신규 BUY를 차단한다. 또한 알트코인 최소 주문 예산 하한선(`MIN_ALT_ALLOC_PCT`)을 통해 수수료 대비 유효 마진을 보장하고 극소액 푼돈 주문을 방지한다.
- **빠른 단건 대사:** 매수·매도 ACK 및 Private WebSocket `trade`/`done`/`cancel` 알림 뒤 단일 워커(`AckReconcileScheduler`)로 비동기 REST 조회를 예약한다. `RealtimeRiskEngine`·`BotController`의 취소 요청 역시 직전 부분 체결 유실을 막기 위해 `RECONCILIATION_PENDING` 전이 후 최종 REST 대사로만 종료 상태를 확정한다.
- **저널 영속화 및 미체결 매칭 경계:** `OrderJournal.record_intent()`는 `_save()` 실패 시 예외를 발생시켜 주문을 차단하고, `_save()`는 최근 500건과 함께 500건 이전의 미해결 주문 및 활성 봇 포지션 마켓 주문을 함께 보존한다. `reconcile_open_orders()`는 기존 UUID 제외·수량·가격 교차 검증 후 유일 매칭일 때만 연결하며, `ExchangeAdapter.get_order_by_client_id()`는 `get_order(client_order_id=...)`로 위임한다. `BithumbAPI.get_order()` 실패와 빈 REST 응답은 fail-closed 대사 실패로 처리하고, `SafeOrderExecutor.submit()`의 5xx(`500/502/503/504`)·JSON 파싱 오류는 `UNKNOWN`으로 격리한다. `OrderFillProcessor`는 저널 락 외부에서 텔레그램 I/O를 실행하며, `DatabaseManager`는 인스턴스별 `_write_lock`으로 쓰기만 직렬화해 WAL 동시 읽기를 유지한다.
- **재호가 및 혼합 보유 경계:** `RealtimeRiskEngine.requote_pending_orders()`는 취소·REST 대사 후 `CANCELED`로 확정된 잔여 미체결 수량만 재주문하며, 실시간 자동 청산은 저널에 기록된 봇 순보유 수량(`get_bot_position_volume`)을 초과해 매도하지 않는다.
- **계좌 단위 진입 차단:** 한 종목이라도 대사 대기·UNKNOWN 등 미확정 상태가 있으면 같은 거래소의 모든 신규 BUY를 차단한다. 거래소 간 대사 상태는 분리한다.
- 봇 관리 포지션은 저널의 REST 대사 처리 수량을 매수·매도 순서대로 누적해 판단한다. 해당 필드가 없는 과거 기록은 체결 근거로 추정하지 않으므로 배포 전 별도 확인이 필요하다.
- 기존 포지션의 보호 청산은 계속 수행한다.

## 연결·성과

WebSocket은 상태머신, bounded queue, ping timeout, 지수 백오프(2초 -> 최대 60초)를 사용하며, 연결 수립(`_on_open`) 시 백오프를 2초로 초기화해 장시간 스트리밍 후 단절 시 60초 고착을 방지한다. 실제 종료 시 재연결·재구독과 REST 주문 대사를 모두 확인하며, 큐 포화와 대사 실패는 신규 BUY를 fail-closed로 전환한다. `confirmed_fill_performance.py`는 확정 체결 필드만 읽어 거래소별 성과를 read-only 재집계한다.

## 빗썸 API 인증 및 서버 시간 오프셋 동기화

빗썸 API 2.0은 Private API 호출 시 JWT 페이로드에 밀리초 단위 `timestamp`를 요구하며, 서버 시각과 약 20초 이상 차이 발생 시 `expired_jwt` (401)를 반환한다.
- **서버 시간 오프셋 자동 보정:** 모든 HTTP 응답의 `Date` 헤더(RFC 2822)로부터 `server_ts - local_ts` 오프셋을 추출하여 클래스 공용 상태로 유지하고, JWT 생성 시 이를 반영한다.
- **`expired_jwt` 안전 복구:** 401 `expired_jwt` 감지 시 즉시 서버 시각 오프셋을 재동기화한다. 멱등성이 보장되는 조회(`GET`) 요청은 새 토큰으로 1회 자동 재시도하며, 중복 체결 위험이 있는 주문(`POST`) 요청은 재시도하지 않고 fail-closed로 차단한다.
- **Private WebSocket 공유:** `BithumbPrivateWebSocketClient`도 동일한 서버 시간 오프셋을 반영하여 핸드셰이크 토큰을 생성한다.

## 주문 수량 정밀도 및 잔고 초과(insufficient_funds) 방지 내림(ROUND_DOWN) 정책

- **소수점 8자리 지원 및 내림(Floor/ROUND_DOWN) 강제**: 빗썸 API v2 및 업비트 API는 가상자산 주문 수량(`volume`)을 소수점 8자리까지 지원한다.
- **올림(Round Up) 원천 차단**: 분할 익절, 수수료 차감 등으로 발생하는 부동소수점 오차나 8자리 초과 수량을 반올림(`round()`)할 경우, 계좌 가용 잔고보다 주문 수량이 커져 거래소에서 `insufficient_funds (주문가능한 금액이 부족합니다)` 400 에러를 반환한다. 이를 방지하기 위해 빗썸(`BithumbAPI.round_volume`)과 업비트(`UpbitAPI.round_volume`) 모두 `Decimal` 기반의 소수점 8자리 무조건 내림(`ROUND_DOWN`) 처리를 단일 원칙으로 적용한다.

## 실현 손익 기반 청산 사유 레이블 직관화 및 양수 손익 분리

- **손익률 양수 시 청산 명칭 분리**: `OrderFillProcessor`는 주문에 지정된 원본 청산 코드(`STOP_LOSS`, `HARD_STOP`, `SWING_TREND_STOP`)에 관계없이, REST 대사로 확정된 순실현손익(`pnl_krw > 0`)이 발생한 경우 "손절 방어"가 아닌 `"본전 보장 익절"` 또는 `"스윙 추세 익절"`로 라벨을 분리하여 `trade_memory`와 주문 저널에 기록한다.
- **미세 손익 구간 본전 방어 표기**: `pnl_krw <= 0`이더라도 손익률이 `-0.5%` 이상으로 본전 근처에서 방어된 경우 `"본전 방어"`로 기록하여 통계 왜곡을 방지한다.
- **쿨다운 및 당일 손절 카운트 왜곡 방지**: 확정 순익(`is_win = True`)으로 청산된 거래는 쿨다운 매니저(`CooldownManager`)에 `BREAKEVEN_PROFIT_STOP` 코드를 전달하여 당일 손절 누적 횟수(`_daily_loss_counts`)가 불필요하게 증가하거나 30분 손절 쿨다운이 걸리지 않도록 방지하고, 통상 익절 쿨다운(5분)을 적용한다.

상세 작업 규칙은 [주문·체결 안전 규칙](../agent-rules/trading-safety.md)을 따른다.

- 잔고·보유 시세 평가 상태는 주문 대사와 별도로 관리한다. 재시작 직후, 빈 잔고 응답, 평가 대상 보유 시세 누락·0 이하·비정상 값 또는 마지막 정상 평가 후 10분 경과 시 신규 BUY를 차단한다. 정상 평가 후에만 해제하며 기존 청산 경로는 별도로 유지한다.

- 포트폴리오와 대시보드의 보유 시세 조회에서는 봇 관리 포지션이 아닌 잔고 중 양수 평균 매수가로 계산한 매수원금(가용·잠김 수량 합계)이 5,000원 미만이면 조회·평가 대상에서 제외한다. 매수원금은 현재 평가액이 아니며, 평균 매수가가 없거나 소유 여부를 확인할 저널이 없으면 제외하지 않는다. 봇 관리 포지션은 금액과 관계없이 시세를 확인하고 추적 상태를 유지한다.

- 빗썸 전용 수동 잔고의 고정 시세 평가 제외 목록은 2026-11-16 매수원금 5,000원 미만으로 확인한 ETH, BTG, ETZ, MED, PCI, HOLO다. 평균 매수가가 없어 매수원금 확인이 불가능한 ETHW와 DIS는 사용자 요청으로 추가한다. 고정 목록은 이후 매수원금이 변경돼도 유지되므로 수동 점검이 필요하다. 봇 관리 포지션은 이 목록보다 우선해 시세를 확인하며 업비트에는 적용하지 않는다.
