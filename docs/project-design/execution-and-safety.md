# 주문, 체결 및 안전성 설계

## 확정 체결 경계

일일 실현손익은 체결 누적 수량을 포함한 해시 지문을 손익과 같은 상태 파일에 원자 저장한다. 저널 저장 실패 뒤 동일 체결을 재시도해도 일일 손익은 중복 증가하지 않는다. 손익 파일 저장 실패는 메모리 갱신을 되돌리고 오류를 전달한다. 기존 무지문 내역의 이전 처리 여부, 거래 메모리·쿨다운의 멱등 복구 및 매수 수수료의 운영 손익 반영은 별도 미완료 항목이다.

SQLite 주문 복제는 저널의 내부 `status`를 소문자로 보존한다. 과거 잘못 저장된 상태는 소급 수정하지 않는다. 기존 실현손익은 매도 수수료를 차감하지만 매수 수수료를 포함하지 않으므로 왕복 순손익과 구분한다.

ACK, `OPEN`, `PARTIALLY_FILLED`, Private WebSocket 이벤트는 체결 확정이 아니다. REST 주문 대사에서 체결 수량·잔량·평균가·수수료를 검증한 뒤에만 포지션, 손익, 보유 시간, 쿨다운, 거래 메모리를 갱신한다. `OrderJournal`과 `OrderFillProcessor`는 확정 체결 증가분만 반영해 중복 이벤트를 방지하고, 업비트 주문은 고유 `identifier`를 사용한다.

## 신규 BUY 안전 게이트 및 계좌 단위 대사 차단

5분 사이클은 오래된 주문 취소 전에 재정정을 먼저 검사한다. 주문 후 60~360초에 계획 진입가 이하의 유효한 상승 호가가 있을 때 최대 한 차례 정정하며, 취소 후 REST 최종 취소와 확정 잔여 수량을 확인하지 못하면 재주문하지 않는다. 재주문은 원래 잔여 주문 금액을 넘지 않으며 시세 스트림, 쿨다운, 대사 및 호가 잔량 검사를 다시 통과해야 한다. 나머지 180초 이상 미체결 주문은 기존처럼 정리한다. 별도 고빈도 주문 관리 작업은 실행하지 않는다.

체결 증가가 없으면 주문가와 기준가의 차이를 체결 슬리피지로 기록하지 않는다. REST 대사에서 확인한 거래소 원본 상태를 저널에 함께 저장하며 UUID 상태 변경도 저장 실패 시 롤백하고 신규 진입을 차단한다. 기존에 남은 과거 원본 상태는 자동으로 소급 수정하지 않는다.

`evaluate_pre_buy_submit_gate()`는 주문 직전에 최신가, 시세 WebSocket 상태, 대사 대기, 미해결 주문, 쿨다운, 호가 영향 조건을 재확인한다. 조회 실패, 0 이하 가격, `RECONCILIATION_PENDING`, 모순 상태, 호가 잔량 부족, 과도한 슬리피지는 신규 BUY를 차단한다. 최소 주문액에 미달하는 리스크 예산은 증액하지 않고 차단한다.
- **빠른 단건 대사:** 매수·매도 ACK 및 Private WebSocket `trade`/`done`/`cancel` 알림 뒤 단일 워커(`AckReconcileScheduler`)로 비동기 REST 조회를 예약한다. `RealtimeRiskEngine`·`BotController`의 취소 요청 역시 직전 부분 체결 유실을 막기 위해 `RECONCILIATION_PENDING` 전이 후 최종 REST 대사로만 종료 상태를 확정한다.
- **저널 영속화 및 미체결 매칭 경계:** `OrderJournal.record_intent()`는 `_save()` 실패 시 예외를 발생시켜 주문을 차단하고, `_save()`는 최근 500건과 함께 500건 이전의 미해결 주문 및 활성 봇 포지션 마켓 주문을 함께 보존한다. `reconcile_open_orders()`는 기존 UUID 제외·수량·가격 교차 검증 후 유일 매칭일 때만 연결하며, `ExchangeAdapter.get_order_by_client_id()`는 `get_order(client_order_id=...)`로 위임한다. `UpbitAPI.get_order()` 실패와 빈 REST 응답은 fail-closed 대사 실패로 처리하고, `SafeOrderExecutor.submit()`의 5xx(`500/502/503/504`)·JSON 파싱 오류는 `UNKNOWN`으로 격리한다. `OrderFillProcessor`는 저널 락 외부에서 텔레그램 I/O를 실행하며, `DatabaseManager`는 인스턴스별 `_write_lock`으로 쓰기만 직렬화해 WAL 동시 읽기를 유지한다.
- **재호가 및 혼합 보유 경계:** `RealtimeRiskEngine.requote_pending_orders()`는 `refresh_portfolio()`에서 `valuation_ready=True` 확정 이후에 실행하며, 취소 전 시세 스트림·쿨다운·호가 영향을 선검증해 재주문이 명백히 불가능한 경우 기존 주문을 취소하지 않는다. 취소·REST 대사 후 `CANCELED`로 확정된 잔여 미체결 수량만 재주문하며, 실시간 자동 청산과 긴급 전량 매도(`execute_panic_sell`) 모두 `is_exit_allowed()`로 수동 관리 종목을 제외하고 저널에 기록된 봇 순보유 수량(`get_bot_position_volume`)을 초과해 매도하지 않는다. 긴급 매도와 `BotController.cancel_bot_open_orders()`도 취소 직전 부분 체결 유실을 막기 위해 `fill_processor` 기반 REST 대사 후 잠금 해제된 가용 잔고를 재조회해 시장가 매도 수량을 산정한다.
- **분할익절 지정가 TTL 및 급락 손절 우선권:** `PARTIAL_TP` 지정가 주문의 TTL(기본 30초)은 메인 루프에서 5초 주기로 경량 점검하며, 미체결 `PARTIAL_TP` 지정가가 걸려 있는 상태에서도 `on_price_tick()`은 `balance + locked` 기준으로 급락 손절·하드스탑을 계속 감시해 발동 시 `PARTIAL_TP` 주문을 즉시 취소·재조회한 뒤 시장가 전량 손절을 우선 집행한다.
- **락 계층 및 회계 잔차 경계:** `TrailingStopTracker.reconcile_markets()`는 `self._lock` 획득 전에 `order_journal` 스냅샷을 먼저 조회해 `order_journal._lock → trailing_tracker._lock` 단방향 락 순서를 유지한다. `OrderJournal._save()`는 내부적으로 `self._lock`을 보유하며, `complete_reconciliation_if_safe()`는 정상 미체결(`OPEN`/`PARTIALLY_FILLED`)이 아닌 미확정·오류 상태(`_ENTRY_BLOCKING_ORDER_STATUSES`, `accounting_blocked`, `pending_confirmed_fill`, 실패 건수)만 전역 대사 복귀 차단 기준으로 삼는다. 업비트 수량 정밀도(`1e-8`) 이하 잔차는 전량 청산 완료로 처리하며, `clear_accounting_block()`으로 REST 대사 검증 후 회계 차단을 감사 사유와 함께 해소할 수 있다. `OrderFillProcessor`는 확정 매도 체결을 `trade_memory`에 기록할 때 `strategy_mode`, `candidate_type`, `policy_mode`를 `strategy_tags`로 함께 전달한다.
- **계좌 단위 진입 차단:** 한 종목이라도 대사 대기·UNKNOWN 등 미확정 상태가 있으면 같은 거래소의 모든 신규 BUY를 차단한다. 거래소 간 대사 상태는 분리한다.
- **BUY 관찰 2중 합의 경계:** `TradingCycleEngine.process_entry_gating()`의 `buy_consensus_shadow` 훅은 `refreshed_provider_block` 등 모든 신규 BUY 안전 게이트를 통과한 최종 `BUY` 건에만 비블로킹 관찰 큐 적재를 수행하며, 실매매 주문 제출·가격·비중·`entry_safety` fail-closed 판정에 영향을 주지 않는다.
- **`SHADOW_BEAR_RS_ALT` 관찰 전용 격리 경계:** `MACRO_BEAR` / `MACRO_UNKNOWN` 구간의 `BEAR_RS_ALT_OBSERVE` 마커 후보는 `src/runtime/entry_gating.py`의 `_evaluate_macro_regime_and_mr()`에서 호가·4H 정배열 점검 후 감사 테이블(`SHADOW_BEAR_RS_ALT`)에만 기록하고 즉시 반환(`should_continue=True`)하며, MR·AI·실주문 경로로 진입하지 않도록 이중 fail-closed로 차단한다. 기본값은 비활성(`MACRO_BEAR_RS_ALT_SHADOW_ENABLED=False`)이며, `CRASH`·매크로 쇼크 시 관찰 기록도 생략한다.
- **`RISK_OFF` 스윙 이중 검증 및 RS 주도주 `%B` 정렬 경계:** `src/runtime/entry_gating.py`의 `RISK_OFF` 스윙 가드는 `entry_signal()`과 동일하게 `is_swing_mtf_alpha_enabled()` 기준(`65↔60`) 및 `strategy_snapshot.factor_breakdown.rolling_rs_composite` 우선 참조(폴백 `cand_rs`)를 사용한다. RS 주도주(비-스윙·비-돌파) `%B` 상한은 `max(레짐별 상한, 0.75)`로 `entry_signal()`과 일치시키며 `MOMENTUM_BREAKOUT`만 `0.90`을 유지한다.
- 봇 관리 포지션은 저널의 REST 대사 처리 수량을 매수·매도 순서대로 누적해 판단한다. 해당 필드가 없는 과거 기록은 체결 근거로 추정하지 않으므로 배포 전 별도 확인이 필요하다.
- 기존 포지션의 보호 청산은 계속 수행한다.
- 4H 확정봉 장애에 따른 보호 청산은 보유 시간과 독립적으로 최초 실패 관측 후 12시간 연속 장애가 확인될 때 허용한다. 이미 진행 중인 청산은 주문 저널과 청산 락으로 중복 제출을 방지한다.

## 연결·성과

WebSocket은 상태머신, bounded queue, ping timeout, 지수 백오프(2초 -> 최대 60초)를 사용하며, 연결 수립(`_on_open`) 시 백오프를 2초로 초기화해 장시간 스트리밍 후 단절 시 60초 고착을 방지한다. 실제 종료 시 재연결·재구독과 REST 주문 대사를 모두 확인하며, 큐 포화와 대사 실패는 신규 BUY를 fail-closed로 전환한다. `confirmed_fill_performance.py`는 확정 체결 필드만 읽어 거래소별 성과를 read-only 재집계한다.

## 주문 수량 정밀도 및 잔고 초과(insufficient_funds) 방지 내림(ROUND_DOWN) 정책

- **소수점 8자리 지원 및 내림(Floor/ROUND_DOWN) 강제**: 업비트 API는 가상자산 주문 수량(`volume`)을 소수점 8자리까지 지원한다.
- **올림(Round Up) 원천 차단**: 분할 익절, 수수료 차감 등으로 발생하는 부동소수점 오차나 8자리 초과 수량을 반올림(`round()`)할 경우, 계좌 가용 잔고보다 주문 수량이 커져 거래소에서 `insufficient_funds (주문가능한 금액이 부족합니다)` 400 에러를 반환한다. 이를 방지하기 위해 `UpbitAPI.round_volume`은 `Decimal` 기반의 소수점 8자리 무조건 내림(`ROUND_DOWN`) 처리를 단일 원칙으로 적용한다.

## 실현 손익 기반 청산 사유 레이블 직관화 및 양수 손익 분리

- **손익률 양수 시 청산 명칭 분리**: `OrderFillProcessor`는 주문에 지정된 원본 청산 코드(`STOP_LOSS`, `HARD_STOP`, `SWING_TREND_STOP`)에 관계없이, REST 대사로 확정된 순실현손익(`pnl_krw > 0`)이 발생한 경우 "손절 방어"가 아닌 `"본전 보장 익절"` 또는 `"스윙 추세 익절"`로 라벨을 분리하여 `trade_memory`와 주문 저널에 기록한다.
- **미세 손익 구간 본전 방어 표기**: `pnl_krw <= 0`이더라도 손익률이 `-0.5%` 이상으로 본전 근처에서 방어된 경우 `"본전 방어"`로 기록하여 통계 왜곡을 방지한다.
- **쿨다운 및 당일 손절 카운트 왜곡 방지**: 확정 순익(`is_win = True`)으로 청산된 거래는 쿨다운 매니저(`CooldownManager`)에 `BREAKEVEN_PROFIT_STOP` 코드를 전달하여 당일 손절 누적 횟수(`_daily_loss_counts`)가 불필요하게 증가하거나 30분 손절 쿨다운이 걸리지 않도록 방지하고, 통상 익절 쿨다운(5분)을 적용한다.

상세 작업 규칙은 [주문·체결 안전 규칙](../agent-rules/trading-safety.md)을 따른다.

- 잔고·보유 시세 평가 상태는 주문 대사와 별도로 관리한다. 재시작 직후, 빈 잔고 응답, 평가 대상 보유 시세 누락·0 이하·비정상 값 또는 마지막 정상 평가 후 10분 경과 시 신규 BUY를 차단한다. 정상 평가 후에만 해제하며 기존 청산 경로는 별도로 유지한다.

- 포트폴리오와 대시보드의 보유 시세 조회에서는 봇 관리 포지션이 아닌 잔고 중 양수 평균 매수가로 계산한 매수원금(가용·잠김 수량 합계)이 5,000원 미만이면 조회·평가 대상에서 제외한다. 매수원금은 현재 평가액이 아니며, 평균 매수가가 없거나 소유 여부를 확인할 저널이 없으면 제외하지 않는다. 봇 관리 포지션은 금액과 관계없이 시세를 확인하고 추적 상태를 유지한다.

- 소액 수동 잔고의 시세 평가 제외는 `filter_small_manual_holdings()`에서 `MIN_ORDER_KRW` 미만 확인 가능한 소액 잔고만 제외하며, 봇 관리 포지션은 항상 시세를 확인해 보호한다.

주문 저널의 `mark`에서 저장을 확인하지 못하면 해당 주문의 메모리 변경을
되돌리고 대사 상태를 대기로 전환하며 호출자에게 오류를 전달한다. 이 경우
다음 대사에서 체결 누적량을 다시 비교할 수 있다. 저장소별 적용 확인은
아래의 체결 지문을 사용하며, 저널에서 영속된 대기 체결을 재처리한다.

신규로 확인된 첫 체결부터 검증된 누적 평균가를 별도로 보존한다. 후속
부분 체결의 가격은 누적 체결 금액 차이를 증가 수량으로 나누어 계산한다.
거래 메모리는 체결 지문을 JSON과 SQLite에서 공통 식별자로 사용하고
JSON 저장 뒤 SQLite 반영이 중단되면 동일 지문으로 SQLite를 재시도한다.
REST에서 확인한 새 포지션은 평균 원가 기준으로 매수 수수료를 매도 수량에 배분한다.
저널에 연결 근거가 없는 과거 보유분과 무지문 기록은 원가를 재구성하지 않는다.
보호 매도 체결량을 보존하고, 원가 검증이 막힌 주문은 신규 매수 차단 근거를 남긴다.
저널의 대기 체결 증빙과 최초 확인 시각이 먼저 저장되며, 이후 일일 통계, 거래 메모리,
쿨다운 및 재진입 차단에 공통 체결 지문을 전달한다. 최종 저널 저장에서 원가 체크포인트와
처리 수량을 함께 확정한다. 다음 REST 누적 응답이 더 앞서 있으면 재시작 뒤 저장된
대기 체결부터 적용한다.
