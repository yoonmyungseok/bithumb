"""Shared, behavior-preserving operations for dual-exchange trading cycles.

This is intentionally small at first: only operations with identical safety
semantics are moved here.  Exchange-specific execution remains in each entry
point until its contract is covered by a cross-exchange test.
"""

from __future__ import annotations

import datetime
import logging
import math
import os
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable

from exchange_adapter import ExchangeAdapter
from market_intelligence import MarketIntelligenceService
from strategy_engine import (
    StrategyPolicy,
    calculate_market_breadth,
    classify_btc_macro_regime,
    classify_btc_regime,
    classify_listing_maturity,
)

# 단일 사이클 내 전략 입력 prefetch 유효 시간(초). 주문 직전 검증에는 사용하지 않는다.
DEFAULT_STRATEGY_INPUT_PREFETCH_TTL_SEC = 45.0
# RS(상대강도) 계산에 필요한 BTC 5분봉 최소 개수
MIN_BTC_5M_CANDLES_FOR_RS = 10


def resolve_strategy_input_prefetch_ttl(
    interval_minutes: int,
    *,
    configured_ttl: float | None = None,
) -> float:
    """사이클 주기의 절반을 상한으로 prefetch TTL을 결정한다."""
    if configured_ttl is None:
        configured_ttl = float(
            os.getenv(
                "STRATEGY_INPUT_PREFETCH_TTL_SEC",
                str(DEFAULT_STRATEGY_INPUT_PREFETCH_TTL_SEC),
            )
        )
    cap_seconds = max(1.0, float(interval_minutes) * 60.0 * 0.5)
    return min(max(1.0, float(configured_ttl)), cap_seconds)


class RegimeHysteresisFilter:
    """비긴급 단기 레짐 전환에 연속 N회 확인(히스테리시스)을 적용해 단발성 휩소 플립을 억제한다.

    - CRASH / macro_shock / V자 반등 조기 해제는 지연 없이 즉시 전환한다.
    - 초기 기동 첫 판정은 즉시 확정한다.
    """

    def __init__(self, confirm_count: int | None = None):
        self._confirm_count = max(
            1,
            int(confirm_count if confirm_count is not None else StrategyPolicy.REGIME_HYSTERESIS_CONFIRM_COUNT),
        )
        self._state: dict[str, dict[str, Any]] = {}

    def apply(
        self,
        scope: str,
        candidate_regime: str,
        *,
        immediate: bool = False,
        confirm_count: int | None = None,
    ) -> tuple[str, bool, str]:
        """(확정 레짐, 전환 보류 여부, 보조 사유)를 반환한다."""
        sc = str(scope or "global").strip().lower()
        cand = str(candidate_regime or "NORMAL").upper()
        req = max(1, int(confirm_count if confirm_count is not None else self._confirm_count))

        entry = self._state.get(sc)
        if entry is None or immediate or req <= 1:
            self._state[sc] = {"regime": cand, "pending": None, "count": 0}
            return cand, False, ""

        current = str(entry["regime"])
        if cand == current:
            entry["pending"] = None
            entry["count"] = 0
            return current, False, ""

        if entry.get("pending") == cand:
            new_count = int(entry.get("count", 0)) + 1
        else:
            new_count = 1
        if new_count >= req:
            self._state[sc] = {"regime": cand, "pending": None, "count": 0}
            return cand, False, f"히스테리시스 {new_count}회 확정 전환({current}->{cand})"

        entry["pending"] = cand
        entry["count"] = new_count
        return current, True, f"히스테리시스 대기({current} 유지, 후보 {cand} {new_count}/{req})"


class TradingOrchestrator:
    """Common orchestration operations used by both five-minute cycles."""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        # 한 사이클의 반복 잔고 조회를 줄이되, 주문 직전에는 force_refresh로 우회한다.
        self._balance_snapshot: dict[str, Any] = {}
        self._balance_snapshot_at = 0.0
        self._balance_snapshot_exchange_id: int | None = None
        # 최근 실행 구간만 보존해 장기 실행 중 메모리 증가 없이 p50/p95를 관찰한다.
        self._latencies: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=40))
        # 항목별 누적 측정 횟수를 추적하여 maxlen 버퍼 포화 후에도 정확히 20회 주기로 요약한다.
        self._latency_counts: dict[str, int] = defaultdict(int)
        # 스크리너가 이미 조회한 ticker를 같은 사이클 prefetch가 재사용한다.
        self._last_screener_ticker_seed: dict[str, dict[str, Any]] = {}
        self._strategy_input_prefetch_ttl_seconds = DEFAULT_STRATEGY_INPUT_PREFETCH_TTL_SEC
        # 비긴급 단기 레짐 잦은 플립 억제용 히스테리시스 및 직전 사이클 시장 폭(Breadth) 상태
        self.regime_hysteresis = RegimeHysteresisFilter()
        self.last_market_breadth: dict[str, Any] = {}

    def configure_strategy_input_prefetch_ttl(self, interval_minutes: int) -> None:
        """사이클 시작 시 interval 기반 prefetch TTL을 갱신한다."""
        self._strategy_input_prefetch_ttl_seconds = resolve_strategy_input_prefetch_ttl(interval_minutes)

    def record_latency(self, name: str, elapsed_seconds: float) -> None:
        """성능 측정값을 누적하고 20회마다 운영 로그로 요약한다."""
        samples = self._latencies[name]
        samples.append(max(0.0, float(elapsed_seconds)))
        self._latency_counts[name] += 1
        count = self._latency_counts[name]
        if count < 20 or count % 20 != 0:
            return
        ordered = sorted(samples)
        p50 = ordered[len(ordered) // 2]
        p95 = ordered[min(len(ordered) - 1, int((len(ordered) - 1) * 0.95))]
        self.logger.info(
            "[성능 계측] %s 최근 %d회: p50=%.3fs p95=%.3fs max=%.3fs",
            name, len(ordered), p50, p95, ordered[-1],
        )
        if name == "full_cycle":
            self._log_full_cycle_phase_summary()
        if name == "full_cycle" and p95 > 45.0:
            self.logger.warning(
                "[성능 경고] full_cycle p95=%.3fs > 45s 임계 초과 (실제 주기 위험은 사이클 상세 로그 확인)",
                p95,
            )

    def _log_full_cycle_phase_summary(self) -> None:
        """full_cycle 20회 주기마다 단계별 병목 p50을 한 줄로 요약한다."""
        phase_keys = (
            "cycle_reconcile",
            "cycle_portfolio",
            "market_candidate_scan",
            "candle_prefetch",
            "cycle_ai_analysis",
            "cycle_order_processing",
            "cycle_suffix",
        )
        labels = {
            "cycle_reconcile": "대사",
            "cycle_portfolio": "포트폴리오",
            "market_candidate_scan": "후보스캔",
            "candle_prefetch": "캔들",
            "cycle_ai_analysis": "AI분석",
            "cycle_order_processing": "주문처리",
            "cycle_suffix": "캐시저장",
        }
        parts: list[str] = []
        for key in phase_keys:
            samples = self._latencies.get(key)
            if not samples:
                continue
            ordered = sorted(samples)
            p50 = ordered[len(ordered) // 2]
            parts.append(f"{labels.get(key, key)}={p50:.3f}s")
        if parts:
            self.logger.info("[성능 계측] 단계별 p50: %s", " ".join(parts))

    def log_slow_cycle_detail(
        self,
        *,
        cycle_id: str,
        total_seconds: float,
        interval_seconds: float,
        timings: dict[str, float],
        slow_markets: list[tuple[str, float]],
    ) -> bool:
        """목표를 넘긴 단일 사이클만 단계별 지연을 한 줄로 남긴다."""
        if total_seconds <= 15.0:
            return False

        # 주문·응답 원문 대신 안전한 단계명과 경과 시간만 노출해 운영 원인을 연결한다.
        phase_order = (
            "주문대사", "포트폴리오", "레짐", "마켓선정", "구독갱신",
            "전략사전조회", "캔들사전조회", "AI분석", "주문처리", "마켓루프", "캐시저장",
        )
        has_screener_breakdown = any(k in timings for k in ("후보스캔", "AI후보랭킹", "스윙스캔"))

        phase_parts: list[str] = []
        for name in phase_order:
            if name not in timings:
                continue
            elapsed_sec = max(0.0, timings.get(name, 0.0))
            if name == "마켓선정" and has_screener_breakdown:
                sub_scan = max(0.0, timings.get("후보스캔", 0.0))
                sub_ai = max(0.0, timings.get("AI후보랭킹", 0.0))
                sub_swing = max(0.0, timings.get("스윙스캔", 0.0))
                sub_other = max(0.0, elapsed_sec - sub_scan - sub_ai - sub_swing)
                phase_parts.append(
                    f"마켓선정={elapsed_sec:.3f}s (후보스캔={sub_scan:.3f}s AI후보랭킹={sub_ai:.3f}s 스윙스캔={sub_swing:.3f}s 기타={sub_other:.3f}s)"
                )
            else:
                phase_parts.append(f"{name}={elapsed_sec:.3f}s")

        phase_text = " ".join(phase_parts) or "측정 단계 없음"
        market_text = ", ".join(
            f"{market}={elapsed:.3f}s"
            for market, elapsed in sorted(slow_markets, key=lambda item: item[1], reverse=True)[:3]
        ) or "없음"
        slack_seconds = interval_seconds - total_seconds
        risk_level = "주기여유부족" if slack_seconds <= interval_seconds * 0.2 else "목표초과"
        log_format = "[성능 상세] cycle=%s total=%.3fs slack=%.3fs 상태=%s | %s | 느린마켓=%s"
        if risk_level == "주기여유부족":
            self.logger.warning(
                log_format,
                cycle_id,
                total_seconds,
                slack_seconds,
                risk_level,
                phase_text,
                market_text,
            )
        else:
            self.logger.info(
                log_format,
                cycle_id,
                total_seconds,
                slack_seconds,
                risk_level,
                phase_text,
                market_text,
            )
        return True

    def get_balance_snapshot(
        self, exchange: ExchangeAdapter, *, force_refresh: bool = False, ttl_seconds: float = 2.0,
    ) -> dict[str, Any]:
        """짧은 TTL의 잔고 스냅샷을 재사용하고, 주문 경계에서는 강제 최신 조회를 허용한다."""
        now_ts = time.monotonic()
        same_exchange = self._balance_snapshot_exchange_id == id(exchange)
        if (
            not force_refresh
            and same_exchange
            and self._balance_snapshot
            and now_ts - self._balance_snapshot_at < ttl_seconds
        ):
            return self._balance_snapshot
        balances = exchange.get_balances()
        # 실패/빈 응답은 캐시하지 않아 오래된 잔고가 신규 매수 승인에 쓰이지 않게 한다.
        if not isinstance(balances, dict):
            raise RuntimeError("거래소 잔고 스냅샷이 유효하지 않습니다.")
        self._balance_snapshot = balances
        self._balance_snapshot_at = now_ts
        self._balance_snapshot_exchange_id = id(exchange)
        return balances

    def reconcile_orders(
        self,
        exchange: ExchangeAdapter,
        order_journal: Any,
        fill_processor: Any,
        *,
        label: str = "",
        ack_reconcile_scheduler: Any | None = None,
    ) -> int:
        """Reconcile pending orders and only reopen entries after a safe result."""
        try:
            reconciled = order_journal.reconcile_exchange_statuses(
                get_order=exchange.get_order,
                get_order_by_client_id=getattr(exchange, "get_order_by_client_id", None),
                fill_processor=fill_processor,
            )
            if reconciled:
                self.logger.info("🔄 [%sREST 체결 재조정] 미완료 주문 %d건 체결 상태 최신화 완료", label, reconciled)
            if ack_reconcile_scheduler is not None:
                try:
                    ack_reconcile_scheduler.reconcile_next(
                        order_journal, exchange, fill_processor,
                    )
                except Exception as ack_exc:
                    self.logger.debug("%sACK 직후 단건 REST 대사 예외: %s", label, ack_exc)
            order_journal.complete_reconciliation_if_safe()
            return reconciled
        except Exception as exc:
            order_journal.suspend_entry_for_reconciliation("rest_reconcile_exception")
            self.logger.debug("%s주기적 REST 주문 상태 재조정 예외: %s", label, exc)
            return 0

    def refresh_portfolio(
        self,
        exchange: ExchangeAdapter,
        *,
        calculate_total_equity: Callable[[dict[str, Any], Any], float],
        get_held_markets: Callable[[dict[str, Any], Any], list[str]],
        trailing_tracker: Any,
        realtime_engine: Any,
        risk_manager: Any,
        risk_guard: Any,
        get_portfolio_tiers: Callable[[float], tuple[int, float, int]],
        now: datetime.datetime,
        order_journal: Any = None,
    ) -> "PortfolioSnapshot":
        """Refresh the shared account/risk snapshot without changing trade rules."""
        # 조회 도중 실패하거나 사이클이 중단돼도 이전 평가로 신규 주문하지 않는다.
        valuation_setter = getattr(order_journal, "set_valuation_ready", None)
        if callable(valuation_setter):
            valuation_setter(False)
        # 포트폴리오·킬스위치 계산은 매 사이클 첫 조회를 강제 최신 상태로 시작한다.
        balances = self.get_balance_snapshot(exchange, force_refresh=True)
        from position_guard import calculate_bot_equity, calculate_bot_unrealized_pnl
        from risk_manager import _fetch_held_prices, filter_small_manual_holdings

        def _evaluate_balances(current_balances: dict[str, Any]) -> tuple[dict[str, Any], dict[str, float], float, list[str]]:
            val_balances = filter_small_manual_holdings(current_balances, order_journal, trailing_tracker)
            p_map = _fetch_held_prices(val_balances, exchange)
            try:
                t_equity = calculate_total_equity(
                    current_balances,
                    exchange,
                    price_map=p_map,
                    order_journal=order_journal,
                    trailing_tracker=trailing_tracker,
                )
            except TypeError:
                try:
                    t_equity = calculate_total_equity(current_balances, exchange, price_map=p_map)
                except TypeError:
                    t_equity = calculate_total_equity(current_balances, exchange)

            try:
                h_markets = get_held_markets(
                    current_balances,
                    exchange,
                    price_map=p_map,
                    order_journal=order_journal,
                    trailing_tracker=trailing_tracker,
                )
            except TypeError:
                try:
                    h_markets = get_held_markets(current_balances, exchange, price_map=p_map)
                except TypeError:
                    h_markets = get_held_markets(current_balances, exchange)
            return val_balances, p_map, t_equity, h_markets

        valuation_balances, price_map, total_equity, held_markets = _evaluate_balances(balances)

        # 추적 상태 삭제는 평가액이 아닌 실제 잔고로 판단한다. 시세 누락이나
        # 최소 평가액 미달만으로 보유 포지션의 손절 상태를 지우면 안 된다.
        balance_markets = [
            f"KRW-{currency}"
            for currency, info in balances.items()
            if currency not in ("KRW", "P")
            and isinstance(info, dict)
            and float(info.get("balance", 0.0) or 0.0) + float(info.get("locked", 0.0) or 0.0) > 0
        ]
        if balances:
            try:
                stale_states = trailing_tracker.reconcile_markets(balance_markets, order_journal=order_journal)
            except TypeError:
                stale_states = trailing_tracker.reconcile_markets(balance_markets)
        else:
            # 빈 응답은 실제 빈 계좌인지 조회 실패인지 구분할 수 없다.
            self.logger.warning("잔고가 비어 있어 트레일링 상태 정리를 보류합니다.")
            stale_states = 0

        # 확정된 소액 수동 잔고를 제외한 평가 대상의 양수 잔고와 시세를 먼저 검증해
        # requote_pending_orders()가 valuation_ready=False로 불필요하게 차단되지 않게 한다.
        from market_policy import is_protected_market

        def _compute_valuation_ready(
            curr_balances: dict[str, Any],
            curr_val_balances: dict[str, Any],
            curr_price_map: dict[str, float],
        ) -> bool:
            req_markets = [
                f"KRW-{currency}" for currency, info in curr_val_balances.items()
                if currency not in ("KRW", "P") and not is_protected_market(currency)
                and isinstance(info, dict)
                and float(info.get("balance", 0.0) or 0.0) + float(info.get("locked", 0.0) or 0.0) > 0
            ]
            return bool(curr_balances) and all(
                math.isfinite(float(curr_price_map.get(market, 0.0) or 0.0))
                and float(curr_price_map.get(market, 0.0) or 0.0) > 0
                for market in req_markets
            )

        valuation_ready = _compute_valuation_ready(balances, valuation_balances, price_map)
        if callable(valuation_setter):
            valuation_setter(valuation_ready)

        # 기존 주문을 정리하기 전에 제한된 재정정 기회를 먼저 확인한다.
        # 잔고·시세 평가가 미완료(valuation_ready=False)면 재정정이 취소 후 무조건 차단되므로 시도를 건너뛴다.
        requoted = realtime_engine.requote_pending_orders() if valuation_ready else 0
        canceled_stale = realtime_engine.clean_stale_orders(max_age_seconds=180)
        if canceled_stale or requoted:
            # 취소/재호가 직후에는 잠긴 잔고가 달라질 수 있으므로 다시 강제 조회하고 평가 상태를 재검증한다.
            balances = self.get_balance_snapshot(exchange, force_refresh=True)
            valuation_balances, price_map, total_equity, held_markets = _evaluate_balances(balances)
            valuation_ready = _compute_valuation_ready(balances, valuation_balances, price_map)
            if callable(valuation_setter):
                valuation_setter(valuation_ready)

        krw_available = float(balances.get("KRW", {}).get("balance", 0.0))

        # 봇 관리 포지션의 순수 미실현 손익 및 봇 유효 자산 계산 (수동 격리 종목 배제)
        bot_unrealized_pnl = calculate_bot_unrealized_pnl(
            balances,
            price_map,
            order_journal=order_journal,
            trailing_tracker=trailing_tracker,
        )
        bot_equity = calculate_bot_equity(
            balances,
            price_map,
            order_journal=order_journal,
            trailing_tracker=trailing_tracker,
        )
        if valuation_ready:
            try:
                is_kill_switch, daily_pnl = risk_manager.update_daily_equity(
                    total_equity, now, bot_unrealized_pnl_krw=bot_unrealized_pnl, bot_equity=bot_equity,
                )
            except TypeError:
                is_kill_switch, daily_pnl = risk_manager.update_daily_equity(total_equity, now)
            if callable(valuation_setter):
                valuation_setter(True)
        else:
            # 잘못된 평가로 기준 자산과 킬스위치를 바꾸지 않는다.
            self.logger.warning("잔고 또는 보유 시세가 불완전하여 일일 위험 갱신과 신규 매수를 보류합니다.")
            is_kill_switch = bool(getattr(risk_manager, "kill_switch_active", False))
            daily_pnl = 0.0
        is_cooldown, cooldown_minutes = risk_manager.is_cooling_down()
        max_positions, max_position_pct, top_count = get_portfolio_tiers(total_equity)
        risk_guard.update_limits(max_open_positions=max_positions, max_position_pct=max_position_pct)
        return PortfolioSnapshot(
            balances=balances,
            total_equity=total_equity,
            held_markets=held_markets,
            krw_available=krw_available,
            stale_states=stale_states,
            canceled_stale=canceled_stale,
            requoted=requoted,
            is_kill_switch=is_kill_switch,
            daily_pnl=daily_pnl,
            is_cooldown=is_cooldown,
            cooldown_minutes=cooldown_minutes,
            max_positions=max_positions,
            max_position_pct=max_position_pct,
            top_count=top_count,
            bot_equity=bot_equity,
        )

    def select_target_markets(
        self,
        exchange: ExchangeAdapter,
        *,
        held_markets: list[str],
        is_auto_mode: bool,
        raw_markets: str,
        max_positions: int,
        top_count: int,
        create_screener: Callable[[], Any],
        btc_regime: str = "NORMAL",
        analyzer: Any | None = None,
        on_screened_candidates: Callable[[list[dict[str, Any]]], None] | None = None,
        metrics: dict[str, float] | None = None,
        macro_regime_state: dict[str, Any] | None = None,
    ) -> list[str]:
        """Select markets through one policy while retaining exchange exclusions."""
        held = [market for market in held_markets if exchange.is_tradeable_market(market)]
        self._last_screener_ticker_seed = {}
        if is_auto_mode:
            screener = create_screener()
            ex_scope = (
                getattr(exchange, "exchange_name", None)
                or getattr(getattr(exchange, "client", None), "exchange_name", None)
                or "upbit"
            )
            swing_only_mode = StrategyPolicy.is_swing_only_mode(str(ex_scope).lower())

            if swing_only_mode:
                # 단타 폐지 모드: 보유 포지션 감시 슬롯만 유지하고 신규 후보는 스윙 스캐너에서만 선별한다.
                screened = [
                    {
                        "market": m,
                        "candidate_type": "HELD",
                        "is_held": True,
                    }
                    for m in held
                ]
                candidate_scan_sec = 0.0
                ai_ranking_sec = 0.0
                ticker_seed = []
            else:
                try:
                    screened = screener.scan_markets(top_count=top_count, held_markets=held, btc_regime=btc_regime, analyzer=analyzer)
                except TypeError:
                    screened = screener.scan_markets(top_count=top_count, held_markets=held, btc_regime=btc_regime)

                # 스크리너의 세부 계측(후보스캔, AI후보랭킹)을 안전하게 추출한다.
                screener_metrics = getattr(screener, "last_scan_metrics", {}) or {}
                candidate_scan_sec = max(0.0, float(screener_metrics.get("candidate_scan", 0.0) or 0.0))
                ai_ranking_sec = max(0.0, float(screener_metrics.get("ai_ranking", 0.0) or 0.0))

                ticker_seed = getattr(screener, "last_scan_tickers", None) or []
                for ticker in ticker_seed:
                    if isinstance(ticker, dict) and isinstance(ticker.get("market"), str):
                        self._last_screener_ticker_seed[ticker["market"]] = ticker

            # [Dual-Track / Swing-Only / MACRO_BEAR 평균회귀]
            ex_key = str(ex_scope).lower()
            is_macro_bear_mr = (
                StrategyPolicy.is_macro_regime_switch_enabled(ex_key)
                and StrategyPolicy.is_mr_enabled(ex_key)
                and isinstance(macro_regime_state, dict)
                and not bool(macro_regime_state.get("allow_trend_swing", True))
                and hasattr(screener, "scan_mean_reversion_markets")
            )
            swing_scan_sec = 0.0
            if is_macro_bear_mr:
                swing_started_at = time.monotonic()
                try:
                    mr_top_count = max(4, StrategyPolicy.MR_MAX_OPEN_POSITIONS * 2)
                    mr_kwargs: dict[str, Any] = {
                        "top_count": mr_top_count,
                        "held_markets": held,
                        "btc_regime": btc_regime,
                    }
                    if ticker_seed:
                        mr_kwargs["ticker_seed"] = ticker_seed
                    mr_candidates = screener.scan_mean_reversion_markets(**mr_kwargs)
                    if mr_candidates:
                        screened.extend(mr_candidates)
                except Exception as exc:
                    self.logger.debug("평균회귀 후보 스크리닝 예외: %s", exc)
                finally:
                    swing_scan_sec = max(0.0, time.monotonic() - swing_started_at)
            elif hasattr(screener, "scan_swing_markets"):
                swing_started_at = time.monotonic()
                try:
                    if StrategyPolicy.is_dynamic_slots_enabled(str(ex_scope).lower()):
                        regime_cap = StrategyPolicy.get_regime_swing_cap(btc_regime)
                        if regime_cap <= 0:
                            swing_top_count = 0
                        elif str(btc_regime).upper() == "BULL_TREND":
                            swing_top_count = min(5, regime_cap)
                        else:
                            swing_top_count = min(4, regime_cap)
                    else:
                        swing_top_count = 3 if swing_only_mode else 1

                    if swing_top_count > 0:
                        swing_kwargs: dict[str, Any] = {
                            "top_count": swing_top_count,
                            "held_markets": held,
                            "btc_regime": btc_regime,
                        }
                        if ticker_seed:
                            swing_kwargs["ticker_seed"] = ticker_seed
                        swing_candidates = screener.scan_swing_markets(**swing_kwargs)
                        if swing_candidates:
                            screened.extend(swing_candidates)
                        if swing_only_mode:
                            swing_tickers = getattr(screener, "last_scan_tickers", None) or []
                            for ticker in swing_tickers:
                                if isinstance(ticker, dict) and isinstance(ticker.get("market"), str):
                                    self._last_screener_ticker_seed[ticker["market"]] = ticker
                except TypeError:
                    try:
                        swing_candidates = screener.scan_swing_markets(top_count=1, held_markets=held, btc_regime=btc_regime)
                        if swing_candidates:
                            screened.extend(swing_candidates)
                        if swing_only_mode:
                            swing_tickers = getattr(screener, "last_scan_tickers", None) or []
                            for ticker in swing_tickers:
                                if isinstance(ticker, dict) and isinstance(ticker.get("market"), str):
                                    self._last_screener_ticker_seed[ticker["market"]] = ticker
                    except Exception as exc:
                        self.logger.debug("스윙 후보 스크리닝 폴백: %s", exc)
                except Exception as exc:
                    self.logger.debug("스윙 후보 스크리닝 폴백: %s", exc)
                finally:
                    swing_scan_sec = max(0.0, time.monotonic() - swing_started_at)

            # [안 B 관찰 전용] MACRO_RECOVERY 구간에서 메이저(BTC/ETH/SOL) 표본 누락을 막기 위해
            # 실거래 후보 목록 뒤에 관찰 전용 마커(RECOVERY_OBSERVE)로 중복 없이 덧붙인다.
            if (
                StrategyPolicy.is_macro_regime_switch_enabled(ex_key)
                and StrategyPolicy.is_macro_recovery_shadow_enabled(ex_key)
                and isinstance(macro_regime_state, dict)
                and not bool(macro_regime_state.get("allow_trend_swing", True))
                and bool(macro_regime_state.get("recovery_eligible", False))
            ):
                existing_markets = {
                    str(item.get("market", "")).upper()
                    for item in screened
                    if isinstance(item, dict) and item.get("market")
                } | {m.upper() for m in held if m}
                for obs_market in StrategyPolicy.MACRO_RECOVERY_OBSERVE_MARKETS:
                    obs_upper = obs_market.upper()
                    if obs_upper not in existing_markets and exchange.is_tradeable_market(obs_upper):
                        screened.append({
                            "market": obs_upper,
                            "candidate_type": "RECOVERY_OBSERVE",
                            "strategy_mode": "RECOVERY_OBSERVE",
                            "is_held": False,
                        })
                        existing_markets.add(obs_upper)

            # [관찰 전용] MACRO_BEAR 구간 알트 RS 주도주 표본 누락을 막기 위해
            # 실거래/RECOVERY_OBSERVE 후보 목록 뒤에 BEAR_RS_ALT_OBSERVE 마커로 중복 없이 덧붙인다.
            if (
                StrategyPolicy.is_macro_regime_switch_enabled(ex_key)
                and StrategyPolicy.is_macro_bear_rs_alt_shadow_enabled(ex_key)
                and isinstance(macro_regime_state, dict)
                and not bool(macro_regime_state.get("allow_trend_swing", True))
                and hasattr(screener, "scan_bear_rs_alt_observe_markets")
            ):
                existing_markets_rs = {
                    str(item.get("market", "")).upper()
                    for item in screened
                    if isinstance(item, dict) and item.get("market")
                } | {m.upper() for m in held if m}
                try:
                    rs_seed = ticker_seed or getattr(screener, "last_scan_tickers", None) or []
                    bear_rs_candidates = screener.scan_bear_rs_alt_observe_markets(
                        top_count=StrategyPolicy.MACRO_BEAR_RS_ALT_TOP_COUNT,
                        held_markets=held,
                        excluded_markets=existing_markets_rs,
                        btc_regime=btc_regime,
                        ticker_seed=rs_seed,
                    )
                    for item in (bear_rs_candidates or []):
                        obs_market = str(item.get("market", "")).upper() if isinstance(item, dict) else ""
                        if obs_market and obs_market not in existing_markets_rs and exchange.is_tradeable_market(obs_market):
                            screened.append({
                                **item,
                                "market": obs_market,
                                "candidate_type": "BEAR_RS_ALT_OBSERVE",
                                "strategy_mode": "BEAR_RS_ALT_OBSERVE",
                                "is_held": False,
                            })
                            existing_markets_rs.add(obs_market)
                except Exception as exc:
                    self.logger.debug("알트 RS 관찰 후보 스크리닝 예외(무시): %s", exc)

            if metrics is not None:
                metrics["후보스캔"] = candidate_scan_sec
                metrics["AI후보랭킹"] = ai_ranking_sec
                metrics["스윙스캔"] = swing_scan_sec

            # 호출자가 후보 유형 등 선별 메타데이터를 주문 기록에 보존할 수 있게 전달한다.
            if on_screened_candidates is not None:
                on_screened_candidates(screened)
            candidates = [item.get("market", "") for item in screened if isinstance(item, dict)]
        else:
            if metrics is not None:
                metrics["후보스캔"] = 0.0
                metrics["AI후보랭킹"] = 0.0
                metrics["스윙스캔"] = 0.0
            # 수동 종목 목록에는 스크리너 메타데이터가 없으므로 이전 사이클 정보를 비운다.
            if on_screened_candidates is not None:
                on_screened_candidates([])
            candidates = [market.strip().upper() for market in raw_markets.split(",") if market.strip()]

        return list(dict.fromkeys(
            market for market in [*held, *candidates]
            if market and exchange.is_tradeable_market(market)
        ))

    def prefetch_market_inputs(
        self,
        exchange: ExchangeAdapter,
        markets: list[str],
        *,
        ticker_seed: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """동일 사이클의 전략 입력만 일괄 조회하고, 주문 직전 검증에는 사용하지 않는다."""
        unique_markets = list(dict.fromkeys(market for market in markets if market))
        if not unique_markets:
            return {}

        started_at = time.monotonic()
        observed_at = time.monotonic()
        result: dict[str, dict[str, Any]] = {}
        seed = ticker_seed if ticker_seed is not None else self._last_screener_ticker_seed
        markets_needing_ticker: list[str] = []
        for market in unique_markets:
            seeded = (seed or {}).get(market)
            if isinstance(seeded, dict):
                try:
                    price = float(seeded.get("trade_price", 0.0) or 0.0)
                except (TypeError, ValueError):
                    markets_needing_ticker.append(market)
                    continue
                if price > 0:
                    result.setdefault(market, {})["price"] = price
                else:
                    markets_needing_ticker.append(market)
            else:
                markets_needing_ticker.append(market)

        try:
            tickers = exchange.get_tickers(markets_needing_ticker) if markets_needing_ticker else []
            orderbooks = exchange.get_orderbooks(unique_markets)
        except Exception as exc:
            # 사전 조회 실패는 캐시를 만들지 않아 이후 단건 조회와 fail-closed 경계를 보존한다.
            self.logger.debug("전략 입력 일괄 사전 조회 실패: %s", exc)
            return {}
        finally:
            self.record_latency("strategy_input_prefetch", time.monotonic() - started_at)

        for ticker in tickers or []:
            if isinstance(ticker, dict) and isinstance(ticker.get("market"), str):
                try:
                    price = float(ticker.get("trade_price", 0.0) or 0.0)
                except (TypeError, ValueError):
                    # 손상된 가격은 사전 조회에서 제외해 단건 조회/fail-closed 경계로 넘긴다.
                    continue
                if price > 0:
                    result.setdefault(ticker["market"], {})["price"] = price
        for orderbook in orderbooks or []:
            if isinstance(orderbook, dict) and isinstance(orderbook.get("market"), str):
                result.setdefault(orderbook["market"], {})["orderbook"] = orderbook
        for payload in result.values():
            payload["observed_at"] = observed_at
        return result

    def prefetch_cycle_candles(
        self,
        exchange: ExchangeAdapter,
        markets: list[str],
        interval_minutes: int,
        *,
        max_workers: int = 5,
        prefetch_4h: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """사이클 내 스냅샷·우선순위 평가가 공유하는 캔들 사전 조회. 예외 시 단건 폴백을 허용한다."""
        unique_markets = list(dict.fromkeys(market for market in markets if market))
        if not unique_markets:
            return {}

        started_at = time.monotonic()
        cache: dict[str, dict[str, Any]] = {}
        worker_count = max(1, min(max_workers, len(unique_markets)))

        def _fetch_market_candles(market: str) -> tuple[str, dict[str, Any] | None]:
            try:
                candles_5m = exchange.get_candles(unit=interval_minutes, count=60, market=market)
                candles_1h = exchange.get_candles(unit=60, count=50, market=market)
                payload: dict[str, Any] = {
                    "candles_5m": candles_5m,
                    "candles_1h": candles_1h,
                }
                if prefetch_4h:
                    four_hour_history = self._load_swing_candles_safely(exchange, market)
                    payload["candles_4h"] = four_hour_history.candles
                    payload["four_hour_history_status"] = four_hour_history.status
                else:
                    payload["four_hour_history_status"] = "DEFERRED"
                return market, payload
            except Exception as exc:
                self.logger.debug("캔들 사전 조회 실패(%s): %s", market, exc)
                return market, None

        try:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = {pool.submit(_fetch_market_candles, market): market for market in unique_markets}
                for future in as_completed(futures):
                    market, payload = future.result()
                    if payload:
                        cache[market] = payload
        except Exception as exc:
            self.logger.debug("캔들 사전 조회 병렬 실행 실패: %s", exc)
        finally:
            self.record_latency("candle_prefetch", time.monotonic() - started_at)
        return cache

    def _resolve_prefetch_window(
        self,
        prefetched_input: dict[str, Any] | None,
        *,
        ttl_seconds: float | None = None,
    ) -> tuple[bool, float, dict[str, Any] | None]:
        """단일 사이클 prefetch TTL 안에서만 ticker·호가를 재사용한다 (주문 경계 제외)."""
        ttl = ttl_seconds if ttl_seconds is not None else self._strategy_input_prefetch_ttl_seconds
        is_fresh_prefetch = bool(
            prefetched_input
            and time.monotonic() - float(prefetched_input.get("observed_at", 0.0) or 0.0) <= ttl
        )
        prefetched_price = float((prefetched_input or {}).get("price", 0.0) or 0.0)
        prefetched_orderbook = (prefetched_input or {}).get("orderbook")
        return is_fresh_prefetch, prefetched_price, prefetched_orderbook if isinstance(prefetched_orderbook, dict) else None

    @staticmethod
    def resolve_cycle_btc_candles_5m(
        exchange: ExchangeAdapter,
        candle_prefetch_cache: dict[str, dict[str, Any]] | None,
        interval_minutes: int,
    ) -> list[dict[str, Any]]:
        """사이클당 BTC 5분봉 1회 확보. 캐시·조회 실패 시 빈 리스트로 fail-closed 폴백한다."""
        btc_payload = (candle_prefetch_cache or {}).get("KRW-BTC", {})
        cached = btc_payload.get("candles_5m") if isinstance(btc_payload, dict) else None
        if isinstance(cached, list) and len(cached) >= MIN_BTC_5M_CANDLES_FOR_RS:
            return cached
        try:
            fetched = exchange.get_candles(unit=interval_minutes, count=60, market="KRW-BTC")
            if isinstance(fetched, list) and len(fetched) >= MIN_BTC_5M_CANDLES_FOR_RS:
                return fetched
        except Exception:
            pass
        return []

    @staticmethod
    def _resolve_cached_candles(
        market: str,
        interval_minutes: int,
        exchange: ExchangeAdapter,
        candle_cache: dict[str, dict[str, Any]] | None,
        *,
        load_4h: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], FourHourHistoryResult]:
        """사전 조회 캐시가 없으면 단건 REST로 fail-closed 폴백한다."""
        cached = (candle_cache or {}).get(market, {})
        candles_5m = cached.get("candles_5m")
        candles_1h = cached.get("candles_1h")
        if "candles_4h" in cached:
            four_hour_history = FourHourHistoryResult(
                cached.get("candles_4h") or [],
                str(cached.get("four_hour_history_status", "AVAILABLE")),
            )
        elif str(cached.get("four_hour_history_status", "")).upper() == "DEFERRED":
            four_hour_history = FourHourHistoryResult([], "DEFERRED")
        else:
            four_hour_history = None

        if not isinstance(candles_5m, list):
            candles_5m = exchange.get_candles(unit=interval_minutes, count=60, market=market)
        if not isinstance(candles_1h, list):
            candles_1h = exchange.get_candles(unit=60, count=50, market=market)
        if four_hour_history is None:
            if load_4h:
                four_hour_history = TradingOrchestrator._load_swing_candles_safely(exchange, market)
            else:
                four_hour_history = FourHourHistoryResult([], "DEFERRED")
        return candles_5m, candles_1h, four_hour_history

    @staticmethod
    def needs_four_hour_candles(
        market: str,
        *,
        is_held_swing: bool,
        candidate_metadata: dict[str, Any],
    ) -> bool:
        """스윙·신규상장·보유 스윙만 4시간봉 REST를 요청한다. 일반 단타는 5분+1시간만 사용."""
        if is_held_swing:
            return True
        strategy_mode = str(candidate_metadata.get("strategy_mode", "")).upper()
        candidate_type = str(candidate_metadata.get("candidate_type", "")).upper()
        if strategy_mode == "SWING" or candidate_type == "SWING":
            return True
        if candidate_metadata.get("new_listing_screener_verified"):
            return True
        return False

    @staticmethod
    def cap_cycle_target_markets(
        target_markets: list[str],
        held_markets: list[str],
        max_markets: int,
    ) -> list[str]:
        """보유 종목 순서를 보존한 뒤 나머지 후보를 상한까지 채운다."""
        if max_markets <= 0:
            return list(target_markets)
        held_set = set(held_markets)
        capped: list[str] = []
        for market in target_markets:
            if market in held_set:
                capped.append(market)
        for market in target_markets:
            if market not in capped and len(capped) < max_markets:
                capped.append(market)
        return capped

    def load_priority_eval_snapshot(
        self,
        exchange: ExchangeAdapter,
        market: str,
        interval_minutes: int,
        prefetched_input: dict[str, Any] | None = None,
        *,
        candle_cache: dict[str, dict[str, Any]] | None = None,
        load_4h: bool = True,
    ) -> "MarketSnapshot":
        """AI 우선순위 정렬에 필요한 최소 필드만 조회한다. 주문·청산 경로에는 사용하지 않는다."""
        started_at = time.monotonic()
        currency = market.split("-")[-1] if "-" in market else market
        is_fresh_prefetch, prefetched_price, prefetched_orderbook = self._resolve_prefetch_window(prefetched_input)
        candles_5m, candles_1h, four_hour_history = self._resolve_cached_candles(
            market, interval_minutes, exchange, candle_cache, load_4h=load_4h,
        )
        snapshot = MarketSnapshot(
            market=market,
            currency=currency,
            korean_name="",
            balances={},
            krw_available=0.0,
            coin_available=0.0,
            avg_buy_price=0.0,
            current_price=(
                prefetched_price
                if is_fresh_prefetch and prefetched_price > 0
                else exchange.get_current_price(market)
            ),
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=four_hour_history.candles,
            four_hour_history_status=four_hour_history.status,
            orderbook=(
                prefetched_orderbook
                if is_fresh_prefetch and prefetched_orderbook is not None
                else exchange.get_orderbook(market)
            ),
            listing_maturity=classify_listing_maturity(
                four_hour_history.candles, candles_1h, candles_5m, four_hour_history.status,
            ),
            is_priority_eval_only=True,
        )
        self.record_latency("priority_eval_snapshot", time.monotonic() - started_at)
        return snapshot

    def load_market_snapshot(
        self,
        exchange: ExchangeAdapter,
        market: str,
        interval_minutes: int,
        prefetched_input: dict[str, Any] | None = None,
        *,
        candle_cache: dict[str, dict[str, Any]] | None = None,
        priority_snapshot: "MarketSnapshot | None" = None,
        load_4h: bool = True,
    ) -> "MarketSnapshot":
        """Load the common per-market inputs used by strategy and exit logic."""
        started_at = time.monotonic()
        currency = market.split("-")[-1] if "-" in market else market
        # 시장별 분석은 짧은 TTL 잔고 스냅샷을 공유해 종목 수만큼 REST를 반복하지 않는다.
        balances = self.get_balance_snapshot(exchange)
        coin = balances.get(currency, {"balance": 0.0, "locked": 0.0, "avg_buy_price": 0.0})
        is_fresh_prefetch, prefetched_price, prefetched_orderbook = self._resolve_prefetch_window(prefetched_input)
        if (
            priority_snapshot is not None
            and priority_snapshot.market == market
            and priority_snapshot.is_priority_eval_only
        ):
            candles_5m = priority_snapshot.candles_5m
            candles_1h = priority_snapshot.candles_1h
            if load_4h and str(priority_snapshot.four_hour_history_status).upper() != "AVAILABLE":
                four_hour_history = TradingOrchestrator._load_swing_candles_safely(exchange, market)
            else:
                four_hour_history = FourHourHistoryResult(
                    priority_snapshot.candles_4h,
                    priority_snapshot.four_hour_history_status,
                )
            listing_maturity = classify_listing_maturity(
                four_hour_history.candles, candles_1h, candles_5m, four_hour_history.status,
            )
        else:
            candles_5m, candles_1h, four_hour_history = self._resolve_cached_candles(
                market, interval_minutes, exchange, candle_cache, load_4h=load_4h,
            )
            listing_maturity = classify_listing_maturity(
                four_hour_history.candles, candles_1h, candles_5m, four_hour_history.status,
            )
        snapshot = MarketSnapshot(
            market=market,
            currency=currency,
            korean_name=exchange.get_korean_name(market),
            balances=balances,
            krw_available=float(balances.get("KRW", {}).get("balance", 0.0)),
            coin_available=float(coin.get("balance", 0.0)),
            avg_buy_price=float(coin.get("avg_buy_price", 0.0)),
            current_price=prefetched_price if is_fresh_prefetch and prefetched_price > 0 else exchange.get_current_price(market),
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=four_hour_history.candles,
            four_hour_history_status=four_hour_history.status,
            orderbook=prefetched_orderbook if is_fresh_prefetch and prefetched_orderbook is not None else exchange.get_orderbook(market),
            listing_maturity=listing_maturity,
            is_priority_eval_only=False,
        )
        self.record_latency("market_snapshot", time.monotonic() - started_at)
        return snapshot

    @staticmethod
    def _load_swing_candles_safely(exchange: ExchangeAdapter, market: str) -> "FourHourHistoryResult":
        """4시간봉 실제 희소 이력과 조회 장애를 분리해 신규 진입 오판을 막는다."""
        try:
            candles = exchange.get_candles(unit=240, count=25, market=market)
            if not isinstance(candles, list) or not candles:
                return FourHourHistoryResult([], "UNAVAILABLE")
            if not all(isinstance(candle, dict) for candle in candles):
                return FourHourHistoryResult([], "UNAVAILABLE")
            return FourHourHistoryResult(candles, "AVAILABLE")
        except Exception:
            return FourHourHistoryResult([], "UNAVAILABLE")

    def classify_macro_trend_regime(self, exchange: ExchangeAdapter) -> dict[str, Any]:
        """BTC 일봉 확정봉 EMA(MACRO_BTC_EMA_PERIOD, 기본 60) 기반 거시 추세 레짐을 판정한다(기존 3원소 classify_market_regime 계약 보존)."""
        period = StrategyPolicy.MACRO_BTC_EMA_PERIOD
        buf = StrategyPolicy.MACRO_BTC_BULL_BUFFER_RATIO
        # 워밍업 초기 SMA 시드 오차를 줄이기 위해 업비트 단일 요청 상한(200봉)으로 일봉을 확보한다.
        count = max(200, period + 20)
        cache_status = "UNAVAILABLE"
        try:
            fetch_with_status = getattr(exchange, "get_daily_candles_with_cache_status", None)
            if callable(fetch_with_status):
                candles_1d, cache_status = fetch_with_status(count=count, market="KRW-BTC")
            else:
                get_daily = getattr(exchange, "get_daily_candles", None)
                candles_1d = get_daily(count=count, market="KRW-BTC") if callable(get_daily) else []
                if candles_1d:
                    cache_status = "UNKNOWN"
            result = classify_btc_macro_regime(candles_1d, period=period, buffer_ratio=buf)
            result["btc_1d_cache_status"] = cache_status
            return result
        except Exception as exc:
            self.logger.warning("BTC 일봉 거시 레짐 조회 실패(Fail-Closed): %s", exc)
            return {
                "macro_regime": "MACRO_UNKNOWN",
                "btc_close": 0.0,
                "ema100": 0.0,
                "gap_pct": 0.0,
                "btc_1d_cache_status": cache_status,
                "allow_trend_swing": False,
                "reason": f"BTC 일봉 조회 실패(Fail-Closed): {exc}",
            }

    def classify_market_regime(
        self,
        exchange: ExchangeAdapter,
        *,
        interval_minutes: int,
        crash_threshold_pct: float,
        analyzer: Any | None = None,
        fng_index: dict[str, Any] | None = None,
    ) -> tuple[bool, str, str]:
        """Use one fail-closed BTC regime decision for every exchange cycle."""
        try:
            candles_5m = exchange.get_candles(unit=interval_minutes, count=20, market="KRW-BTC")
            candles_1h = exchange.get_candles(unit=60, count=50, market="KRW-BTC")
            if len(candles_5m) < 5:
                return True, "CRASH", "BTC 데이터 부족 (Fail-Closed: 안전 관망)"
            result = classify_btc_regime(candles_5m, candles_1h, crash_threshold_pct=crash_threshold_pct)
            regime = str(result.get("regime", "CRASH"))
            reason = str(result.get("reason", "BTC 정상 안정세"))

            scope = (
                getattr(exchange, "exchange_name", None)
                or getattr(getattr(exchange, "client", None), "exchange_name", None)
                or getattr(exchange, "key", None)
                or "bithumb"
            )
            scope = str(scope).lower()

            # BTC 매크로 쇼크 발생 시 30분 신규 BUY 쿨다운 등록 (이미 활성 중이면 중복 경고 방지 및 롤링 연장 방지)
            trough_price = float(result.get("trough_price", 0.0))
            if result.get("macro_shock", False):
                shock_reason = str(result.get("shock_reason") or reason)
                is_shock_active, current_until, _ = StrategyPolicy.is_macro_shock_active(scope)
                if not is_shock_active:
                    shock_until = time.time() + StrategyPolicy.MACRO_SHOCK_COOLDOWN_SEC
                    StrategyPolicy.set_macro_shock(scope, shock_until, shock_reason, trough_price=trough_price)
                    self.logger.warning(
                        f"🚨 [{scope.upper()}] BTC 매크로 쇼크 발동! 향후 30분간 신규 매수 차단 등록 (사유: {shock_reason})"
                    )
                else:
                    # 쿨다운 유지 중 V자 반등 조기 해제 검증
                    v_released, v_details = StrategyPolicy.check_macro_shock_v_shape_release(candles_5m, scope)
                    if v_released:
                        rebound_pct = v_details.get("rebound_pct", 0.0)
                        vol_ratio = v_details.get("volume_ratio", 0.0)
                        self.logger.info(
                            f"🚀 [{scope.upper()}] BTC 강력 V자 반등 감지! 매크로 쇼크 30분 쿨다운 조기 해제 "
                            f"(저점 대비 +{rebound_pct:.2f}%, 거래량 {vol_ratio:.1f}배 ➜ 알트 진입 기회 복원)"
                        )
                        result["macro_shock"] = False
                        regime = "NORMAL"
                        reason = f"BTC V자 반등 조기 해제 (반등 +{rebound_pct:.2f}%, 거래량 {vol_ratio:.1f}배)"
                    else:
                        remain_min = max(0.0, (current_until - time.time()) / 60.0)
                        self.logger.info(
                            f"🛡️ [{scope.upper()}] BTC 매크로 쇼크 쿨다운 유지 중 (잔여: {remain_min:.1f}분, 사유: {shock_reason})"
                        )
            else:
                # 신규 쇼크 조건은 아니지만 과거 쇼크 쿨다운이 잔여 중인 경우에도 V자 반등 조기 해제 검사
                is_shock_active, current_until, shock_reason = StrategyPolicy.is_macro_shock_active(scope)
                if is_shock_active:
                    v_released, v_details = StrategyPolicy.check_macro_shock_v_shape_release(candles_5m, scope)
                    if v_released:
                        rebound_pct = v_details.get("rebound_pct", 0.0)
                        vol_ratio = v_details.get("volume_ratio", 0.0)
                        self.logger.info(
                            f"🚀 [{scope.upper()}] BTC 강력 V자 반등 감지! 잔여 매크로 쇼크 쿨다운 조기 해제 "
                            f"(저점 대비 +{rebound_pct:.2f}%, 거래량 {vol_ratio:.1f}배 ➜ 알트 진입 기회 복원)"
                        )
                        result["macro_shock"] = False
                        if regime == "RISK_OFF":
                            regime = "NORMAL"
                        reason = f"BTC V자 반등 조기 해제 (반등 +{rebound_pct:.2f}%, 거래량 {vol_ratio:.1f}배)"

            # 1차 로컬 판별에서 이미 급락이면 즉시 차단
            if regime == "CRASH":
                return True, "CRASH", reason

            # [2순위] Groq 실시간 거시 시장 분석(15분 주기 유효 캐시) 선제 반영
            has_fresh_groq_intel = False
            try:
                mi_service = MarketIntelligenceService.get_instance(exchange_scope=scope)
                groq_intel = mi_service.get_latest_intelligence(max_age_sec=1200.0)
                if groq_intel:
                    has_fresh_groq_intel = True
                    groq_regime = str(groq_intel.get("regime", "")).upper()
                    groq_risk = int(groq_intel.get("risk_score", 50))
                    groq_summary = str(groq_intel.get("market_summary", ""))

                    if groq_regime == "CRASH" or groq_risk >= 85:
                        return True, "CRASH", f"Groq 거시 위기 경보 (위험도 {groq_risk}/100): {groq_summary}"
                    elif groq_regime == "BEAR_REGIME" and regime != "CRASH":
                        regime = "RISK_OFF"
                        reason = f"{reason} | Groq: {groq_summary}"
                    elif groq_regime == "CAUTION_PULLBACK" and regime != "CRASH":
                        # CAUTION_PULLBACK은 공포지수 등으로 빈번히 발생하므로 실제 위험도가 임계치(기본 65) 이상일 때만 RISK_OFF 격상
                        caution_min_risk = int(
                            getattr(StrategyPolicy, "GROQ_CAUTION_PULLBACK_RISK_OFF_MIN_SCORE", 65)
                        )
                        if groq_risk >= caution_min_risk:
                            regime = "RISK_OFF"
                            reason = f"{reason} | Groq: {groq_summary}"
                        else:
                            reason = f"{reason} | Groq 조정경계(위험도 {groq_risk}<{caution_min_risk}, 정상유지): {groq_summary}"
                    elif groq_regime == "BULL_TREND" and regime == "NORMAL":
                        regime = "BULL_TREND"
                        reason = f"{reason} | Groq: {groq_summary}"
            except Exception as exc:
                self.logger.debug("Groq 거시 시장 분석 참조 예외 (무시): %s", exc)

            # [3순위] AI 매크로 정밀 진단 결합 (Groq 유효 캐시가 없을 때만 Gemini 폴백 호출해 중복 호출 절감)
            if not has_fresh_groq_intel and analyzer is not None and hasattr(analyzer, "diagnose_macro_regime") and candles_1h:
                try:
                    macro_diag = analyzer.diagnose_macro_regime(
                        btc_candles_1h=candles_1h,
                        fng_index=fng_index,
                        background=True,
                    )
                    ai_regime = str(macro_diag.get("regime", "")).upper()
                    if ai_regime == "CRASH":
                        return True, "CRASH", f"AI 거시 위기 경보: {macro_diag.get('summary')}"
                    elif ai_regime in ("BEAR_REGIME", "CAUTION_PULLBACK") and regime != "CRASH":
                        regime = "RISK_OFF"
                        reason = f"{reason} | AI: {macro_diag.get('summary')}"
                    elif ai_regime == "BULL_TREND" and regime == "NORMAL":
                        regime = "BULL_TREND"
                        reason = f"{reason} | AI: {macro_diag.get('summary')}"
                except TypeError:
                    try:
                        macro_diag = analyzer.diagnose_macro_regime(
                            btc_candles_1h=candles_1h,
                            fng_index=fng_index,
                        )
                        ai_regime = str(macro_diag.get("regime", "")).upper()
                        if ai_regime == "CRASH":
                            return True, "CRASH", f"AI 거시 위기 경보: {macro_diag.get('summary')}"
                        elif ai_regime in ("BEAR_REGIME", "CAUTION_PULLBACK") and regime != "CRASH":
                            regime = "RISK_OFF"
                            reason = f"{reason} | AI: {macro_diag.get('summary')}"
                        elif ai_regime == "BULL_TREND" and regime == "NORMAL":
                            regime = "BULL_TREND"
                            reason = f"{reason} | AI: {macro_diag.get('summary')}"
                    except Exception as exc:
                        self.logger.debug("AI 매크로 진단 폴백: %s", exc)
                except Exception as exc:
                    self.logger.debug("AI 매크로 진단 폴백: %s", exc)

            # [4순위] 업비트 시장 폭(Market Breadth) 보조 판정 (직전 사이클 티커 캐시 재사용, 추가 API 0회)
            if StrategyPolicy.is_market_breadth_enabled(scope):
                cached_tickers = list(self._last_screener_ticker_seed.values())
                if cached_tickers:
                    breadth = calculate_market_breadth(cached_tickers)
                    self.last_market_breadth = breadth
                    b_regime = breadth.get("breadth_regime", "NEUTRAL")
                    if b_regime == "BROAD_WEAKNESS" and regime == "NORMAL":
                        regime = "RISK_OFF"
                        reason = f"{reason} | Breadth: {breadth.get('reason')}"
                    elif b_regime in ("ALT_SEASON", "BTC_DOMINANCE"):
                        reason = f"{reason} | Breadth: {breadth.get('reason')}"
                else:
                    self.last_market_breadth = {}

            # [5순위] 비긴급 단기 레짐 연속 2봉 히스테리시스 (CRASH/매크로 쇼크/V자 반등 해제는 즉시 전환)
            is_immediate = (
                regime == "CRASH"
                or bool(result.get("macro_shock", False))
                or "V자 반등" in reason
            )
            if StrategyPolicy.is_regime_hysteresis_enabled(scope):
                final_regime, held_back, h_note = self.regime_hysteresis.apply(
                    scope,
                    regime,
                    immediate=is_immediate,
                )
                if h_note:
                    reason = f"{reason} | {h_note}"
                if held_back:
                    self.logger.info("⚖️ [%s] %s", scope.upper(), h_note)
                regime = final_regime
            else:
                self.regime_hysteresis.apply(scope, regime, immediate=True)

            return regime == "CRASH", regime, reason
        except Exception as exc:
            self.logger.warning("BTC market-state lookup failed; blocking entries: %s", exc)
            return True, "CRASH", f"BTC 조회 실패 (Fail-Closed: {exc})"


@dataclass(frozen=True)
class PortfolioSnapshot:
    balances: dict[str, Any]
    total_equity: float
    held_markets: list[str]
    krw_available: float
    stale_states: int
    canceled_stale: int
    requoted: int
    is_kill_switch: bool
    daily_pnl: float
    is_cooldown: bool
    cooldown_minutes: int
    max_positions: int
    max_position_pct: float
    top_count: int
    bot_equity: float = 0.0


@dataclass(frozen=True)
class FourHourHistoryResult:
    """4시간봉 응답의 신뢰 상태를 보존한다. 빈 응답은 신규상장 증거가 아니다."""

    candles: list[dict[str, Any]]
    status: str


@dataclass(frozen=True)
class MarketSnapshot:
    market: str
    currency: str
    korean_name: str
    balances: dict[str, Any]
    krw_available: float
    coin_available: float
    avg_buy_price: float
    current_price: float
    candles_5m: list[dict[str, Any]]
    candles_1h: list[dict[str, Any]]
    candles_4h: list[dict[str, Any]]
    orderbook: dict[str, Any]
    four_hour_history_status: str = "UNAVAILABLE"
    listing_maturity: str = "MATURE"
    is_priority_eval_only: bool = False
