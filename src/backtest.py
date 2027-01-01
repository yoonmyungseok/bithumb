import argparse
import logging
import sys
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from order_safety import calculate_partial_take_profit_volume, calculate_risk_position_size
from strategy_engine import (
    StrategyPolicy,
    calculate_chandelier_exit,
    calculate_swing_dynamic_exit_plan,
    classify_btc_regime,
    entry_signal,
    evaluate_swing_trend_entry,
    evaluate_swing_trend_exit,
    get_time_stop_bars_5m,
    is_major_market,
    select_completed_candles,
)
from upbit_api import UpbitAPI


def _utc_stamp(candle: dict[str, Any]) -> datetime:
    stamp = datetime.fromisoformat(candle["candle_date_time_utc"])
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def _aggregate_utc_candles(candles, *, hours, unit, include_open_bucket):
    """UTC 경계에서 연속된 완전 구간을 집계한다."""
    if not candles or unit <= 0 or hours <= 0 or hours * 60 % unit:
        return []
    step = unit * 60
    interval = hours * 3600
    buckets: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    try:
        previous = None
        for candle in candles:
            stamp = _utc_stamp(candle)
            epoch = int(stamp.timestamp())
            if stamp.microsecond or epoch % step or (previous is not None and epoch <= previous):
                return []
            buckets.setdefault(epoch // interval, []).append((epoch, candle))
            previous = epoch
    except (KeyError, ValueError, TypeError, OverflowError):
        return []
    groups = sorted(buckets.items())
    last_bucket = groups[-1][0]
    output = []
    # 최신 구간에서 과거로 연속된 완전 구간만 사용한다. 누락을 메워 추정하지 않는다.
    expected_bucket = last_bucket
    for bucket, pairs in reversed(groups):
        if bucket != expected_bucket:
            break
        times = [t for t, _ in pairs]
        complete = times == list(range(bucket * interval, (bucket + 1) * interval, step))
        last_source_stamp = (bucket + 1) * interval - step
        if bucket == last_bucket and not include_open_bucket and times[-1] < last_source_stamp:
            # 평가 시점에 아직 닫히지 않은 최신 구간만 건너뛴다.
            expected_bucket -= 1
            continue
        if not complete and (bucket != last_bucket or not include_open_bucket):
            break
        chunk = [c for _, c in pairs]
        prices = [
            tuple(_positive_price(c.get(field)) for field in ("opening_price", "high_price", "low_price", "trade_price"))
            for c in chunk
        ]
        if any(value is None for row in prices for value in row):
            break
        output.append({
            "candle_date_time_utc": datetime.fromtimestamp(bucket * interval, timezone.utc).isoformat(),
            "opening_price": prices[0][0],
            "high_price": max(row[1] for row in prices),
            "low_price": min(row[2] for row in prices),
            "trade_price": prices[-1][3],
            "candle_acc_trade_volume": sum(float(c.get("candle_acc_trade_volume", 0.0)) for c in chunk),
        })
        expected_bucket -= 1
    return output


def synthesize_4h_candles(candles_5m_chronological: list[dict[str, Any]], *, hours: int = 4) -> list[dict[str, Any]]:
    """스윙 소비자가 첫 봉을 제외할 수 있도록 평가 중인 UTC 구간을 함께 반환한다."""
    return _aggregate_utc_candles(candles_5m_chronological, hours=hours, unit=5, include_open_bucket=True)


# 윈도우 cp949 인코딩 표준화
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("Backtester")
_SWING_CRASH_PROTECTION_GRACE = timedelta(minutes=10)


def _positive_price(raw: Any) -> float | None:
    """유한한 양수 가격만 반환한다."""
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and value > 0 else None


def _has_valid_close(candle: dict[str, Any] | None) -> bool:
    """BTC 종가가 실제 양의 유한 수인지 판정한다."""
    return candle is not None and _positive_price(candle.get("trade_price")) is not None


def synthesize_1h_candles(sorted_candles: list[dict[str, Any]], *, unit: int = 5) -> list[dict[str, Any]]:
    """완전한 UTC 1시간봉을 최신순으로 반환한다."""
    return _aggregate_utc_candles(sorted_candles, hours=1, unit=unit, include_open_bucket=False)


def _index_candles(candles, unit):
    """최신순 입력을 검증하고 UTC 시각을 키로 하는 시간순 인덱스를 만든다."""
    if unit <= 0:
        raise ValueError("백테스트 봉 간격은 양수여야 합니다")
    indexed = {}
    for candle in reversed(candles):
        try:
            stamp = _utc_stamp(candle)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("백테스트의 UTC 봉 시각이 유효하지 않습니다") from exc
        if stamp.microsecond or int(stamp.timestamp()) % (unit * 60):
            raise ValueError("백테스트의 UTC 봉 시각이 분봉 경계와 일치하지 않습니다")
        if indexed and stamp <= next(reversed(indexed)):
            raise ValueError("백테스트에는 중복 없는 최신순 UTC 봉이 필요합니다")
        indexed[stamp] = candle
    return indexed


def _btc_history_starts(timeline, candles, bar_interval):
    """각 시각에 이어지는 유효 BTC 봉의 시작 위치를 계산한다."""
    start = 0
    starts = []
    for i, (stamp, candle) in enumerate(zip(timeline, candles)):
        if not _has_valid_close(candle):
            start = i + 1
        elif i and stamp - timeline[i - 1] != bar_interval:
            start = i
        starts.append(start)
    return starts


class QuantBacktester:
    """
    업비트 과거 캔들 데이터 기반 비편향(Unbiased) 퀀트 백테스터 v2.0
    - Next-Bar Open 체결 모델링 & 시가 갭 보호(Gap Filter)
    - Pessimistic Intra-Candle Matching (동일 봉 High/Low 충돌 시 손절 우선)
    - 샹들리에 스탑: 직전 확정 봉까지의 최고가/ATR로만 산출 (캔들 내 룩어헤드 제거)
    - MTF(1H) 합성 캔들 및 BTC 레짐 연동 시뮬레이션
    - 1% Fixed Risk Volatility Position Sizing
    - 손절 후 재진입 쿨다운 (StrategyPolicy.COOLDOWN_STOP_LOSS_SEC) 시뮬레이션
    - Paging 기반 대규모 캔들(수백~수천 개) 백테스트 지원
    """

    def __init__(
        self,
        initial_capital: float = 1_000_000.0,
        fee_rate: float = 0.0005,
        slippage_rate: float = 0.001,
        risk_fraction: float = 0.01,
        api_client: Any = None,
    ):
        self.initial_capital = initial_capital
        self.fee_rate = max(0.0, fee_rate)
        self.slippage_rate = max(0.0, slippage_rate)
        self.risk_fraction = risk_fraction
        self.api = api_client if api_client is not None else UpbitAPI()

    def fetch_candles_paged(self, market: str, unit: int = 5, total_count: int = 200) -> list[dict[str, Any]]:
        """Fetch historical candles with pagination (Upbit returns newest-first)."""
        all_candles: list[dict[str, Any]] = []
        to_param: str | None = None
        remaining = total_count

        while remaining > 0:
            fetch_n = min(remaining, 200)
            chunk = self.api.get_candles(unit=unit, count=fetch_n, market=market, to=to_param)
            if not chunk:
                break
            all_candles.extend(chunk)
            remaining -= len(chunk)
            if len(chunk) < fetch_n:
                break

            # Use oldest candle timestamp in chunk as next 'to' parameter
            oldest = chunk[-1]
            oldest_ts = oldest.get("candle_date_time_utc") or oldest.get("candle_date_time_kst")
            if oldest_ts:
                # UTC를 명시하여 페이지 경계의 시각이 서버 기본 시간대로 해석되지 않게 한다.
                if oldest.get("candle_date_time_utc"):
                    utc = datetime.fromisoformat(oldest_ts)
                    utc = utc.replace(tzinfo=timezone.utc) if utc.tzinfo is None else utc.astimezone(timezone.utc)
                    to_param = utc.isoformat()
                else:
                    to_param = oldest_ts.replace("T", " ")
            else:
                break

        return all_candles

    def run_backtest(
        self,
        market: str = "KRW-BTC",
        unit: int = 5,
        count: int = 200,
        candles: list[dict[str, Any]] | None = None,
        btc_candles: list[dict[str, Any]] | None = None,
        entry_type: str = "CONFIRMED",
        eval_start_idx: int = 25,
    ) -> dict[str, Any]:
        normalized_entry_type = str(entry_type or "CONFIRMED").upper()
        is_swing_mode = normalized_entry_type == "SWING"
        logger.info(f"🧪 [{market}] 과거 {count}개 {unit}분봉 캔들 백테스팅 시작 (초기 자본: {self.initial_capital:,.0f}원)")

        if candles is None:
            candles = self.fetch_candles_paged(market=market, unit=unit, total_count=count)
        if not candles or len(candles) < 30:
            logger.warning(f"{market} 캔들 데이터 부족 ({len(candles) if candles else 0}개)")
            return {}

        market_index = _index_candles(candles, unit)
        timeline = list(market_index)
        sorted_candles = list(market_index.values())
        bar_interval = timedelta(minutes=unit)
        if btc_candles is not None:
            btc_index = {
                stamp: candle for stamp, candle in _index_candles(btc_candles, unit).items()
                if timeline[0] <= stamp <= timeline[-1]
            }
            btc_positions = {stamp: i for i, stamp in enumerate(btc_index)}
            sorted_btc = list(btc_index.values())
            btc_starts = _btc_history_starts(list(btc_index), sorted_btc, bar_interval)

        capital = self.initial_capital
        peak_capital = capital
        max_drawdown = 0.0

        in_position = False
        entry_price = 0.0
        unit_cost = 0.0
        position_vol = 0.0
        partial_tp_done = False
        trailing_armed = False
        peak_price = 0.0
        active_target = 0.0
        active_stop = 0.0
        bars_held = 0
        cooldown_until_idx = 0

        pending_entry = False
        pending_signal: dict[str, Any] = {}
        prior_btc_regime = "UNKNOWN"
        last_mark = None

        trade_logs = []
        round_trip_positions: list[dict[str, Any]] = []
        current_pos_info: dict[str, Any] = {}
        equity_curve = [capital]

        start_idx = max(25, int(eval_start_idx))
        for i in range(start_idx, len(sorted_candles)):
            window = sorted_candles[: i + 1]
            c_candle = window[-1]
            open_price = _positive_price(c_candle.get("opening_price"))
            cur_price = _positive_price(c_candle.get("trade_price"))
            high_price = _positive_price(c_candle.get("high_price"))
            low_price = _positive_price(c_candle.get("low_price"))
            if cur_price is not None:
                last_mark = cur_price

            window_desc = window[::-1]

            # 0. 익봉 시가 진입 처리 (Next-Bar Open Execution & Gap Protection)
            if pending_entry and not in_position:
                pending_entry = False
                if (i >= cooldown_until_idx and open_price is not None
                        and timeline[i] - timeline[i - 1] == bar_interval
                        and prior_btc_regime not in ("UNKNOWN", "CRASH")):
                    # 직전 종가 및 ATR 기준 갭 검증
                    prior_close = float(window_desc[1].get("trade_price", open_price))
                    prior_atr = pending_signal.get("atr", prior_close * 0.015)
                    gap_pct = abs(open_price - prior_close) / prior_close if prior_close > 0 else 0.0
                    max_allowable_gap = 1.5 * (prior_atr / prior_close) if prior_close > 0 else 0.03

                    # 시가 갭이 너무 크면 진입 취소 (Gap Protection)
                    if gap_pct <= max_allowable_gap:
                        entry_price = open_price * (1.0 + self.slippage_rate)

                        # 실제 체결가 기준으로 StrategyPolicy 동적 목표가/손절가 재계산
                        current_atr = prior_atr
                        if is_swing_mode:
                            swing_prof = pending_signal.get("swing_risk_profile") or calculate_swing_dynamic_exit_plan(
                                entry_price=entry_price,
                                candles_4h=synthesize_4h_candles(sorted_candles[:i]),
                                market=market,
                                enabled=StrategyPolicy.is_swing_dynamic_risk_enabled("backtest"),
                            )
                            active_target = entry_price * (1.0 + float(swing_prof["tp2_pct"]))
                            active_stop = entry_price * (1.0 - float(swing_prof["stop_dist_pct"]))
                        else:
                            target_offset = max(entry_price * StrategyPolicy.MIN_TARGET_PCT, current_atr * StrategyPolicy.ATR_TARGET_MULTIPLIER)
                            stop_offset = max(entry_price * StrategyPolicy.MIN_STOP_PCT, current_atr * StrategyPolicy.ATR_STOP_MULTIPLIER)
                            active_target = entry_price + target_offset
                            active_stop = entry_price - stop_offset

                        # 1% 고정 리스크 포지션 사이징 (스윙은 4H ATR stop_dist 기반 리스크 패리티)
                        trade_budget = calculate_risk_position_size(
                            total_equity=capital,
                            entry_price=entry_price,
                            stop_loss=active_stop,
                            risk_fraction=self.risk_fraction,
                            fee_rate=self.fee_rate,
                            slippage_rate=self.slippage_rate,
                            max_position_pct=0.35,
                            min_order_krw=StrategyPolicy.MIN_ORDER_KRW,
                            strategy_mode="SWING" if is_swing_mode else "SCALP",
                            market=market,
                        )

                        if trade_budget >= StrategyPolicy.MIN_ORDER_KRW:
                            position_vol = (trade_budget * (1.0 - self.fee_rate)) / entry_price
                            unit_cost = trade_budget / position_vol
                            capital -= trade_budget
                            in_position = True
                            partial_tp_done = False
                            trailing_armed = False
                            peak_price = entry_price
                            bars_held = 0
                            current_pos_info = {
                                "entry_idx": i,
                                "entry_price": entry_price,
                                "trade_budget": trade_budget,
                                "pnl_krw": 0.0,
                                "btc_regime": prior_btc_regime,
                                "events": ["BUY"],
                            }
                            trade_logs.append({
                                "type": "BUY",
                                "price": entry_price,
                                "target": active_target,
                                "stop": active_stop,
                                "candle_idx": i,
                                "btc_regime": prior_btc_regime,
                            })

            # 종가 단계에서는 종목과 같은 UTC 봉까지 확정된 BTC 이력만 본다.
            curr_btc_regime = "NORMAL" if btc_candles is None else "UNKNOWN"
            btc_window_desc = []
            if btc_candles is not None:
                btc_pos = btc_positions.get(timeline[i])
                if btc_pos is not None and btc_pos - btc_starts[btc_pos] >= 3:
                    btc_window_desc = sorted_btc[btc_starts[btc_pos]:btc_pos + 1][::-1]
                    curr_btc_regime = classify_btc_regime(btc_window_desc).get("regime", "UNKNOWN")
            prior_btc_regime = curr_btc_regime

            # 1. 포지션 보유 중인 경우: 보수적(Pessimistic) 청산 검사
            if in_position and entry_price > 0:
                bars_held += 1
                # 이번 봉 진입 이전까지 무장된 트레일링만 이번 봉에 적용한다.
                trail_was_armed = trailing_armed
                if high_price is not None:
                    peak_price = max(peak_price, high_price)

                # A. 손절선 검사 (Pessimistic Rule: 손절을 1순위로 평가하여 동일봉 낙관 왜곡 차단)
                hit_stop = ((open_price is not None and open_price <= active_stop)
                            or (low_price is not None and low_price <= active_stop))
                hit_tp = high_price is not None and high_price >= active_target and not partial_tp_done

                # 동일 캔들에서 Stop과 TP가 동시에 닿은 경우 -> 보수적으로 Stop Loss 우선 처리
                if hit_stop:
                    execution_price = min(open_price, active_stop) if open_price is not None else low_price
                    exit_p = execution_price * (1.0 - self.slippage_rate)
                    loss_pct = ((exit_p - entry_price) / entry_price) * 100.0
                    proceeds = position_vol * exit_p * (1.0 - self.fee_rate)
                    loss_krw = proceeds - (position_vol * unit_cost)
                    capital += proceeds
                    in_position = False
                    cooldown_until_idx = i + int(StrategyPolicy.COOLDOWN_STOP_LOSS_SEC / 300.0)  # 30분 쿨다운
                    if current_pos_info:
                        current_pos_info["pnl_krw"] += loss_krw
                        current_pos_info["events"].append("STOP_LOSS")
                        current_pos_info["bars_held"] = bars_held
                        round_trip_positions.append(dict(current_pos_info))
                        current_pos_info = {}
                    trade_logs.append({
                        "type": "STOP_LOSS",
                        "price": exit_p,
                        "pnl_pct": loss_pct,
                        "profit_krw": loss_krw,
                        "candle_idx": i,
                        "bars_held": bars_held,
                        "btc_regime": curr_btc_regime,
                    })
                    position_vol = 0.0
                    trailing_armed = False
                    continue

                # B. 1차 분할 익절 (ATR 목표가 도달 시)
                if hit_tp:
                    partial_tp_done = True
                    sell_vol = position_vol * StrategyPolicy.PARTIAL_TP_1_RATIO
                    exit_price = active_target * (1.0 - self.slippage_rate)
                    realized_val = sell_vol * exit_price * (1.0 - self.fee_rate)
                    realized_profit = realized_val - (sell_vol * unit_cost)
                    capital += realized_val
                    position_vol -= sell_vol
                    pnl_pct = ((exit_price - entry_price) / entry_price) * 100.0
                    if current_pos_info:
                        current_pos_info["pnl_krw"] += realized_profit
                        current_pos_info["events"].append("PARTIAL_TP")
                    trade_logs.append({
                        "type": "PARTIAL_TP",
                        "price": exit_price,
                        "pnl_pct": pnl_pct,
                        "profit_krw": realized_profit,
                        "candle_idx": i,
                        "bars_held": bars_held,
                        "btc_regime": curr_btc_regime,
                    })
                    # 본절가 방어선 가동 (수수료 보전)
                    active_stop = max(active_stop, entry_price * (1.0 + (2.0 * self.fee_rate) + StrategyPolicy.MIN_PROFIT_BUFFER_PCT))

                # C. 샹들리에 트레일링 스탑 (직전 확정 봉 window_desc[1:] 기준으로만 산출 -> 인트라바 미래 고가 참조 차단)
                # 같은 봉의 분할 익절·종가 발동은 다음 봉부터 적용한다. OHLC 순서가 불명확한 봉의 저가로 당일 발동을 소급하지 않는다.
                if trail_was_armed:
                    ch_stop = calculate_chandelier_exit(window_desc[1:], period=14, multiplier=StrategyPolicy.ATR_STOP_MULTIPLIER)
                    trail_stop_price = max(ch_stop, entry_price * (1.0 + StrategyPolicy.MIN_PROFIT_BUFFER_PCT))
                    if low_price is not None and low_price <= trail_stop_price:
                        exit_p = trail_stop_price * (1.0 - self.slippage_rate)
                        pnl_pct = ((exit_p - entry_price) / entry_price) * 100.0
                        proceeds = position_vol * exit_p * (1.0 - self.fee_rate)
                        profit_krw = proceeds - (position_vol * unit_cost)
                        capital += proceeds
                        in_position = False
                        cooldown_until_idx = i + int(StrategyPolicy.COOLDOWN_TP_SEC / 300.0)  # 5분 쿨다운
                        if current_pos_info:
                            current_pos_info["pnl_krw"] += profit_krw
                            current_pos_info["events"].append("TRAILING_STOP")
                            current_pos_info["bars_held"] = bars_held
                            round_trip_positions.append(dict(current_pos_info))
                            current_pos_info = {}
                        trade_logs.append({
                            "type": "TRAILING_STOP",
                            "price": exit_p,
                            "pnl_pct": pnl_pct,
                            "profit_krw": profit_krw,
                            "candle_idx": i,
                            "bars_held": bars_held,
                            "btc_regime": curr_btc_regime,
                        })
                        position_vol = 0.0
                        trailing_armed = False
                        continue

                # 같은 봉에서 새로 생긴 발동(분할 익절·종가 기준)은 다음 봉부터 무장한다.
                trailing_armed = partial_tp_done or (
                    cur_price is not None
                    and cur_price >= entry_price * (1.0 + StrategyPolicy.TRAILING_START_PCT)
                )

                # D. 동적 본전 보장 타임스탑 (SWING 모드는 단타 타임스탑 미적용, UTC 봉 시각 기준으로 주간·심야 판정)
                # UTC와 KST 필드가 충돌하거나 KST가 없어도 UTC 봉 시각만 사용해 벽시계 의존을 제거한다.
                cur_eval_dt = timeline[i]
                be_pct = StrategyPolicy.TIME_STOP_BREAKEVEN_MIN_PNL_PCT * 100.0
                cur_unrealized_pct = ((cur_price - entry_price) / entry_price) * 100.0 if cur_price is not None else 0.0
                time_stop_regime = "NORMAL" if curr_btc_regime == "UNKNOWN" else curr_btc_regime
                profit_stop_bars, max_hold_bars = get_time_stop_bars_5m(time_stop_regime, eval_dt=cur_eval_dt)
                should_time_stop = not is_swing_mode and cur_price is not None and (
                    (bars_held >= profit_stop_bars and cur_unrealized_pct >= be_pct)
                    or (bars_held >= max_hold_bars)
                )
                if should_time_stop:
                    exit_p = cur_price * (1.0 - self.slippage_rate)
                    pnl_pct = ((exit_p - entry_price) / entry_price) * 100.0
                    proceeds = position_vol * exit_p * (1.0 - self.fee_rate)
                    profit_krw = proceeds - (position_vol * unit_cost)
                    capital += proceeds
                    in_position = False
                    cooldown_until_idx = i + int(StrategyPolicy.COOLDOWN_TIME_STOP_SEC / 300.0)
                    if current_pos_info:
                        current_pos_info["pnl_krw"] += profit_krw
                        current_pos_info["events"].append("TIME_STOP")
                        current_pos_info["bars_held"] = bars_held
                        round_trip_positions.append(dict(current_pos_info))
                        current_pos_info = {}
                    trade_logs.append({
                        "type": "TIME_STOP",
                        "price": exit_p,
                        "pnl_pct": pnl_pct,
                        "profit_krw": profit_krw,
                        "candle_idx": i,
                        "btc_regime": curr_btc_regime,
                    })
                    position_vol = 0.0
                    trailing_armed = False
                    continue

            # 2. 미보유 상태: 퀀트 진입 신호 검사 (동적 BTC 레짐 및 합성 1H/4H MTF 결합)
            elif (not in_position and capital >= 10_000 and i >= cooldown_until_idx
                  and cur_price is not None and curr_btc_regime != "UNKNOWN"):
                candles_1h_synth = (synthesize_4h_candles(window, hours=1) if is_swing_mode
                                     else synthesize_1h_candles(window, unit=unit))
                completed_window = select_completed_candles(window_desc, minimum_count=25)
                if not completed_window:
                    continue
                candles_4h_synth = None
                btc_4h_synth = None
                if is_swing_mode:
                    candles_4h_synth = synthesize_4h_candles(sorted_candles[: i + 1])
                    if btc_candles is not None:
                        btc_4h_synth = synthesize_4h_candles(btc_window_desc[::-1])
                    swing_ok, _ = evaluate_swing_trend_entry(
                        candles_4h_synth,
                        cur_price,
                        candles_1h=candles_1h_synth,
                    )
                    if not swing_ok:
                        continue
                signal = entry_signal(
                    completed_window,
                    candles_1h=candles_1h_synth,
                    btc_regime=curr_btc_regime,
                    market=market,
                    exchange="backtest",
                    entry_type=normalized_entry_type,
                    candles_4h=candles_4h_synth,
                    btc_candles_4h=btc_4h_synth,
                    eval_dt=timeline[i],
                )
                if signal["allow_buy"]:
                    # 익봉 시가에 진입하기 위해 예약
                    pending_entry = True
                    pending_signal = signal

            # MDD 추적
            cur_equity = capital + (position_vol * (last_mark or entry_price) if in_position else 0.0)
            peak_capital = max(peak_capital, cur_equity)
            dd = (peak_capital - cur_equity) / peak_capital * 100.0 if peak_capital > 0 else 0.0
            max_drawdown = max(max_drawdown, dd)
            equity_curve.append(cur_equity)

        # 미청산 포지션 잔여 가치 합산
        if in_position:
            last_price = last_mark or entry_price
            leftover_val = position_vol * last_price * (1.0 - self.slippage_rate) * (1.0 - self.fee_rate)
            leftover_profit = leftover_val - (position_vol * entry_price)
            capital += leftover_val
            if current_pos_info:
                current_pos_info["pnl_krw"] += leftover_profit
                current_pos_info["events"].append("UNREALIZED_CLOSE")
                round_trip_positions.append(dict(current_pos_info))

        total_return_pct = ((capital - self.initial_capital) / self.initial_capital) * 100.0
        completed_trades = [t for t in trade_logs if t["type"] in ("PARTIAL_TP", "TRAILING_STOP", "STOP_LOSS", "TIME_STOP")]
        win_trades = [t for t in completed_trades if t.get("profit_krw", 0) > 0]
        loss_trades = [t for t in completed_trades if t.get("profit_krw", 0) <= 0]
        win_rate = (len(win_trades) / len(completed_trades) * 100.0) if completed_trades else 0.0

        pos_win_trades = [p for p in round_trip_positions if p.get("pnl_krw", 0) > 0]
        position_win_rate = (len(pos_win_trades) / len(round_trip_positions) * 100.0) if round_trip_positions else win_rate

        total_win_krw = sum(t.get("profit_krw", 0) for t in win_trades)
        total_loss_krw = abs(sum(t.get("profit_krw", 0) for t in loss_trades))
        profit_factor = (total_win_krw / total_loss_krw) if total_loss_krw > 0 else (99.9 if total_win_krw > 0 else 1.0)

        # 최대 연속 손실 계산
        max_consecutive_losses = 0
        current_losses = 0
        for t in completed_trades:
            if t.get("profit_krw", 0) <= 0:
                current_losses += 1
                max_consecutive_losses = max(max_consecutive_losses, current_losses)
            else:
                current_losses = 0

        # 레짐별 (NORMAL / RISK_OFF) 성과 분리 집계 (과제 D)
        regime_breakdown: dict[str, Any] = {}
        for rg in ("NORMAL", "RISK_OFF", "CRASH"):
            rg_trades = [t for t in completed_trades if t.get("btc_regime") == rg]
            if rg_trades:
                rg_win = [t for t in rg_trades if t.get("profit_krw", 0) > 0]
                rg_loss = [t for t in rg_trades if t.get("profit_krw", 0) <= 0]
                rg_win_rate = (len(rg_win) / len(rg_trades) * 100.0)
                rg_win_krw = sum(t.get("profit_krw", 0) for t in rg_win)
                rg_loss_krw = abs(sum(t.get("profit_krw", 0) for t in rg_loss))
                rg_pf = (rg_win_krw / rg_loss_krw) if rg_loss_krw > 0 else (99.9 if rg_win_krw > 0 else 1.0)
                rg_avg_win = (sum(t.get("pnl_pct", 0) for t in rg_win) / len(rg_win)) if rg_win else 0.0
                rg_avg_loss = (abs(sum(t.get("pnl_pct", 0) for t in rg_loss)) / len(rg_loss)) if rg_loss else 0.0
                rg_exp = ((rg_win_rate / 100.0) * rg_avg_win) - (((100.0 - rg_win_rate) / 100.0) * rg_avg_loss)
                rg_avg_bars = sum(t.get("bars_held", 0) for t in rg_trades) / len(rg_trades)
                regime_breakdown[rg] = {
                    "trades_count": len(rg_trades),
                    "win_rate": round(rg_win_rate, 1),
                    "profit_factor": round(rg_pf, 2),
                    "expectancy_pct": round(rg_exp, 2),
                    "total_pnl_krw": round(rg_win_krw - rg_loss_krw, 0),
                    "avg_bars_held": round(rg_avg_bars, 1),
                }

        # 1회 거래당 종합 기대수익률 (Expectancy)
        avg_win_pct = (sum(t.get("pnl_pct", 0) for t in win_trades) / len(win_trades)) if win_trades else 0.0
        avg_loss_pct = (abs(sum(t.get("pnl_pct", 0) for t in loss_trades)) / len(loss_trades)) if loss_trades else 0.0
        expectancy_pct = ((win_rate / 100.0) * avg_win_pct) - (((100.0 - win_rate) / 100.0) * avg_loss_pct)

        result = {
            "market": market,
            "candles_tested": len(sorted_candles),
            "initial_capital": self.initial_capital,
            "final_capital": capital,
            "total_return_pct": round(total_return_pct, 2),
            "max_drawdown_pct": round(max_drawdown, 2),
            "total_trades": len(completed_trades),
            "win_trades": len(win_trades),
            "loss_trades": len(loss_trades),
            "win_rate": round(win_rate, 1),
            "round_trip_count": len(round_trip_positions),
            "position_win_rate": round(position_win_rate, 1),
            "profit_factor": round(profit_factor, 2),
            "max_consecutive_losses": max_consecutive_losses,
            "expectancy_pct": round(expectancy_pct, 2),
            "fee_rate": self.fee_rate,
            "slippage_rate": self.slippage_rate,
            "timestop_bars": StrategyPolicy.TIME_STOP_BARS_5M,
            "regime_breakdown": regime_breakdown,
            "completed_trades": completed_trades,
            "equity_curve": equity_curve,
        }

        self._print_report(result)
        return result

    def run_walk_forward_backtest(
        self,
        market: str = "KRW-BTC",
        unit: int = 5,
        candles: list[dict[str, Any]] | None = None,
        btc_candles: list[dict[str, Any]] | None = None,
        num_windows: int = 4,
        train_ratio: float = 0.7,
        entry_type: str = "CONFIRMED",
        warmup_bars: int | None = None,
    ) -> dict[str, Any]:
        """
        Walk-Forward 시계열 롤링 전진 검증 (과최적화 방지 및 전략 견고성 입증).
        - entry_type="SWING" 지정 시 기본 warmup_bars=960(5분봉 기준 4H 확정봉 20개 확보)을 사용한다.
        """
        normalized_entry_type = str(entry_type or "CONFIRMED").upper()
        is_swing_mode = normalized_entry_type == "SWING"
        eff_warmup = int(warmup_bars) if warmup_bars is not None else (960 if is_swing_mode else 25)
        if candles is None:
            fetch_total = max(400, (eff_warmup + 200) * 2) if is_swing_mode else 400
            candles = self.fetch_candles_paged(market=market, unit=unit, total_count=fetch_total)
        min_required = max(60, eff_warmup + 30) if is_swing_mode else 60
        if not candles or len(candles) < min_required:
            logger.warning("Walk-Forward 검증에 필요한 최소 캔들 수(%d개) 부족 (현재 %d개)", min_required, len(candles) if candles else 0)
            return {}

        market_index = _index_candles(candles, unit)
        market_times = list(market_index)
        sorted_candles = list(market_index.values())
        btc_index = None if btc_candles is None else _index_candles(btc_candles, unit)
        btc_times = list(btc_index) if btc_index is not None else []

        def btc_slice(start, stop):
            if btc_index is None:
                return None
            if start >= stop:
                return []
            left = bisect_left(btc_times, market_times[start])
            right = bisect_right(btc_times, market_times[stop - 1])
            return [btc_index[stamp] for stamp in reversed(btc_times[left:right])]

        total_len = len(sorted_candles)
        window_size = total_len // max(1, num_windows)
        min_window_size = max(30, eff_warmup + 20) if is_swing_mode else 30

        if window_size < min_window_size:
            window_size = total_len
            num_windows = 1

        windows_results = []
        out_returns = []
        out_win_rates = []

        for w_idx in range(num_windows):
            start_idx = w_idx * (window_size // 2) if num_windows > 1 else 0
            end_idx = min(start_idx + window_size, total_len)
            sub_candles = sorted_candles[start_idx:end_idx]

            if len(sub_candles) < min_window_size:
                continue

            split_pt = int(len(sub_candles) * train_ratio)
            if is_swing_mode:
                split_pt = max(eff_warmup + 1, min(len(sub_candles) - 10, split_pt))
            train_candles = sub_candles[:split_pt][::-1]
            train_btc = btc_slice(start_idx, start_idx + split_pt)

            # Out-of-Sample 구간 앞에 warmup을 선행 결합해 4H/지표 워밍업 손실을 제거한다.
            oos_slice_start = max(start_idx, start_idx + split_pt - eff_warmup)
            actual_warmup = (start_idx + split_pt) - oos_slice_start
            test_candles = sorted_candles[oos_slice_start:end_idx][::-1]
            test_btc = btc_slice(oos_slice_start, end_idx)

            # In-Sample (Train) 백테스트
            in_sample_res = self.run_backtest(
                market=market,
                unit=unit,
                candles=train_candles,
                btc_candles=train_btc,
                entry_type=normalized_entry_type,
                eval_start_idx=eff_warmup if is_swing_mode else 25,
            )

            # Out-of-Sample (Test) 전진 검증
            out_sample_res = self.run_backtest(
                market=market,
                unit=unit,
                candles=test_candles,
                btc_candles=test_btc,
                entry_type=normalized_entry_type,
                eval_start_idx=max(25, actual_warmup) if is_swing_mode else 25,
            )

            out_ret = out_sample_res.get("total_return_pct", 0.0)
            out_wr = out_sample_res.get("win_rate", 0.0)
            out_returns.append(out_ret)
            out_win_rates.append(out_wr)

            windows_results.append({
                "window_index": w_idx + 1,
                "in_sample": in_sample_res,
                "out_of_sample": out_sample_res,
            })

        mean_out_return = sum(out_returns) / len(out_returns) if out_returns else 0.0
        mean_out_win_rate = sum(out_win_rates) / len(out_win_rates) if out_win_rates else 0.0
        robustness_score = round(max(0.0, min(100.0, 50.0 + (mean_out_return * 5.0) + (mean_out_win_rate * 0.5))), 1)

        summary = {
            "market": market,
            "entry_type": normalized_entry_type,
            "warmup_bars": eff_warmup,
            "num_windows": len(windows_results),
            "mean_out_of_sample_return_pct": round(mean_out_return, 2),
            "mean_out_of_sample_win_rate": round(mean_out_win_rate, 1),
            "robustness_score": robustness_score,
            "windows": windows_results,
        }

        print("\n" + "=" * 65)
        print(f" 🔄 [Walk-Forward 시계열 전진 검증 리포트 - {market}]")
        print("=" * 65)
        print(f"• 분할 검증 윈도우 수: {len(windows_results)}개 구간")
        print(f"• Out-of-Sample 평균 수익률: {mean_out_return:+.2f}%")
        print(f"• Out-of-Sample 평균 승률: {mean_out_win_rate:.1f}%")
        print(f"• 전략 견고성 지수 (Robustness Score): {robustness_score} / 100 점")
        print("=" * 65 + "\n")

        return summary

    def run_monte_carlo_simulation(
        self,
        completed_trades: list[dict[str, Any]],
        num_simulations: int = 1000,
        initial_capital: float | None = None,
    ) -> dict[str, Any]:
        """
        1,000회 부트스트랩 리샘플링 몬테카를로 시뮬레이션 (MDD VaR 95% 및 파산 위험도 산출)
        """
        import random
        base_capital = initial_capital or self.initial_capital
        profits = [float(t.get("profit_krw", 0.0)) for t in completed_trades]

        if not profits:
            return {
                "simulations": num_simulations,
                "trades_count": 0,
                "mdd_var_95_pct": 0.0,
                "mdd_var_99_pct": 0.0,
                "worst_mdd_pct": 0.0,
                "ruin_probability_pct": 0.0,
            }

        simulated_mdds = []
        simulated_returns = []
        ruin_count = 0

        for _ in range(num_simulations):
            # 복원 무작위 리샘플링
            sampled_profits = [random.choice(profits) for _ in range(len(profits))]
            cap = base_capital
            peak = cap
            max_dd = 0.0

            for p in sampled_profits:
                cap += p
                peak = max(peak, cap)
                dd = (peak - cap) / peak * 100.0 if peak > 0 else 0.0
                max_dd = max(max_dd, dd)

            ret = ((cap - base_capital) / base_capital) * 100.0
            simulated_mdds.append(max_dd)
            simulated_returns.append(ret)

            if max_dd >= 50.0 or cap <= (base_capital * 0.5):
                ruin_count += 1

        simulated_mdds.sort()
        simulated_returns.sort()

        idx_95 = int(num_simulations * 0.95)
        idx_99 = int(num_simulations * 0.99)

        mdd_var_95 = round(simulated_mdds[min(idx_95, num_simulations - 1)], 2)
        mdd_var_99 = round(simulated_mdds[min(idx_99, num_simulations - 1)], 2)
        worst_mdd = round(simulated_mdds[-1], 2)
        ruin_prob = round((ruin_count / num_simulations) * 100.0, 2)

        res = {
            "simulations": num_simulations,
            "trades_count": len(profits),
            "mdd_var_95_pct": mdd_var_95,
            "mdd_var_99_pct": mdd_var_99,
            "worst_mdd_pct": worst_mdd,
            "ruin_probability_pct": ruin_prob,
            "median_return_pct": round(simulated_returns[num_simulations // 2], 2),
        }

        print("\n" + "=" * 65)
        print(" 🎲 [몬테카를로 1,000회 리샘플링 스트레스 테스트 리포트]")
        print("=" * 65)
        print(f"• 시뮬레이션 반복 횟수: {num_simulations:,}회")
        print(f"• 표본 거래 수: {len(profits)}건")
        print(f"• 95% 신뢰수준 최대 낙폭 (MDD VaR 95%): {mdd_var_95:.2f}%")
        print(f"• 99% 신뢰수준 최대 낙폭 (MDD VaR 99%): {mdd_var_99:.2f}%")
        print(f"• 최악의 시나리오 낙폭 (Worst MDD): {worst_mdd:.2f}%")
        print(f"• 계좌 반토막(파산) 위험률 (Risk of Ruin): {ruin_prob:.2f}%")
        print("=" * 65 + "\n")

        return res

    def run_sensitivity_analysis(
        self,
        market: str = "KRW-BTC",
        unit: int = 5,
        candles: list[dict[str, Any]] | None = None,
        btc_candles: list[dict[str, Any]] | None = None,
        risk_fractions: list[float] | None = None,
    ) -> list[dict[str, Any]]:
        """
        리스크 비율 및 파라미터 민감도 분석 (Parameter Sensitivity Grid)
        """
        if risk_fractions is None:
            risk_fractions = [0.005, 0.010, 0.015, 0.020]

        results = []
        orig_risk = self.risk_fraction

        for rf in risk_fractions:
            self.risk_fraction = rf
            res = self.run_backtest(
                market=market,
                unit=unit,
                candles=candles,
                btc_candles=btc_candles,
            )
            results.append({
                "risk_fraction_pct": round(rf * 100.0, 2),
                "total_return_pct": res.get("total_return_pct", 0.0),
                "max_drawdown_pct": res.get("max_drawdown_pct", 0.0),
                "win_rate": res.get("win_rate", 0.0),
                "profit_factor": res.get("profit_factor", 0.0),
            })

        self.risk_fraction = orig_risk
        return results

    def _summarize_completed_trades(
        self,
        completed_trades: list[dict[str, Any]],
        round_trip_positions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        win_trades = [t for t in completed_trades if t.get("profit_krw", 0) > 0]
        loss_trades = [t for t in completed_trades if t.get("profit_krw", 0) <= 0]
        win_rate = (len(win_trades) / len(completed_trades) * 100.0) if completed_trades else 0.0
        pos_win_trades = [p for p in round_trip_positions if p.get("pnl_krw", 0) > 0]
        position_win_rate = (len(pos_win_trades) / len(round_trip_positions) * 100.0) if round_trip_positions else win_rate
        total_win_krw = sum(t.get("profit_krw", 0) for t in win_trades)
        total_loss_krw = abs(sum(t.get("profit_krw", 0) for t in loss_trades))
        profit_factor = (total_win_krw / total_loss_krw) if total_loss_krw > 0 else (99.9 if total_win_krw > 0 else 1.0)
        avg_win_pct = (sum(t.get("pnl_pct", 0) for t in win_trades) / len(win_trades)) if win_trades else 0.0
        avg_loss_pct = (abs(sum(t.get("pnl_pct", 0) for t in loss_trades)) / len(loss_trades)) if loss_trades else 0.0
        expectancy_pct = ((win_rate / 100.0) * avg_win_pct) - (((100.0 - win_rate) / 100.0) * avg_loss_pct)
        return {
            "total_trades": len(completed_trades),
            "win_trades": len(win_trades),
            "loss_trades": len(loss_trades),
            "win_rate": round(win_rate, 1),
            "round_trip_count": len(round_trip_positions),
            "position_win_rate": round(position_win_rate, 1),
            "profit_factor": round(profit_factor, 2),
            "expectancy_pct": round(expectancy_pct, 2),
        }

    @staticmethod
    def _align_portfolio_candles(market_candles, btc_candles, unit):
        """종목과 BTC를 UTC 시각으로 정렬하고 각 시계열의 누락을 보존한다."""
        indexed_markets = {market: _index_candles(candles, unit) for market, candles in market_candles.items() if candles}
        indexed_btc = _index_candles(btc_candles or [], unit)
        timeline = sorted(set().union(indexed_btc, *indexed_markets.values()))
        sorted_map = {market: [indexed.get(stamp) for stamp in timeline] for market, indexed in indexed_markets.items()}
        # None은 BTC 없이 실행하겠다는 뜻이고, 빈 목록은 BTC를 공급했으나 확보한 봉이 없다는 뜻이다.
        sorted_btc = None if btc_candles is None else [indexed_btc.get(stamp) for stamp in timeline]
        return timeline, sorted_map, sorted_btc

    def run_portfolio_backtest(
        self,
        market_candles: dict[str, list[dict[str, Any]]],
        unit: int = 5,
        btc_candles: list[dict[str, Any]] | None = None,
        max_positions: int = 3,
        eval_start_idx: int = 25,
        entry_type: str = "CONFIRMED",
    ) -> dict[str, Any]:
        """다중 마켓 공유 자본·동시 포지션 한도·BTC 레짐을 반영한 포트폴리오 백테스트."""
        is_swing_mode = str(entry_type).upper() == "SWING"
        if not any(market_candles.values()):
            return {}
        if is_swing_mode and unit != 5:
            raise ValueError("스윙 포트폴리오는 5분봉을 사용합니다")
        timeline, sorted_map, sorted_btc = self._align_portfolio_candles(market_candles, btc_candles, unit)
        return self._run_aligned_portfolio(
            timeline, sorted_map, sorted_btc, unit=unit, max_positions=max_positions,
            eval_start_idx=eval_start_idx, is_swing_mode=is_swing_mode,
        )

    def _run_aligned_portfolio(
        self, timeline, sorted_map, sorted_btc, *, unit, max_positions, eval_start_idx, is_swing_mode
    ):
        """정렬된 시계열을 실행한다. Walk-Forward 슬라이스의 빈 칸도 그대로 평가한다."""
        sorted_map = {market: candles for market, candles in sorted_map.items() if any(candles)}
        common_len = len(timeline)
        start_idx = max(25, eval_start_idx)
        if not sorted_map or common_len <= start_idx:
            return {}

        cash = self.initial_capital
        peak_capital = cash
        max_drawdown = 0.0
        max_concurrent = 0

        positions: dict[str, dict[str, Any]] = {}
        cooldown_until: dict[str, int] = {}
        pending_entries: list[dict[str, Any]] = []
        trade_logs: list[dict[str, Any]] = []
        round_trip_positions: list[dict[str, Any]] = []
        equity_curve = [cash]

        last_marks = {}
        prior_btc_regime = "NORMAL"
        prior_btc_ready = False
        bar_interval = timedelta(minutes=unit)
        crash_protection_until: datetime | None = None
        btc_starts = _btc_history_starts(timeline, sorted_btc, bar_interval) if sorted_btc is not None else None
        for i in range(start_idx, common_len):
            opening_marks = dict(last_marks)
            for market, candles in sorted_map.items():
                candle = candles[i]
                if candle is not None:
                    open_mark = _positive_price(candle.get("opening_price"))
                    if open_mark is not None:
                        opening_marks[market] = open_mark
                    close_mark = _positive_price(candle.get("trade_price"))
                    if close_mark is not None:
                        last_marks[market] = close_mark
            # 1. 예약 매수는 다음 시가에 한 번만 평가하고, 직전까지 확정된 BTC 상태로 차단한다.
            # 체결봉의 BTC 종가와 그 봉에서 나중에 생긴 매도 대금은 시가 시점에 알 수 없다.
            is_next_bar = timeline[i] - timeline[i - 1] == bar_interval
            if pending_entries and is_next_bar and prior_btc_ready and prior_btc_regime != "CRASH":
                for cand in sorted(pending_entries, key=lambda x: (-x.get("score", 0.0), x["market"])):
                    if len(positions) >= max_positions or cash < StrategyPolicy.MIN_ORDER_KRW:
                        break
                    if is_swing_mode and len(positions) >= StrategyPolicy.get_regime_swing_cap(cand["btc_regime"]):
                        continue
                    m = cand["market"]
                    if m in positions or i < cooldown_until.get(m, 0):
                        continue
                    c_candle = sorted_map[m][i]
                    if c_candle is None or sorted_map[m][i - 1] is None:
                        continue
                    open_price = _positive_price(c_candle.get("opening_price"))
                    if open_price is None:
                        continue
                    prior_close = float(sorted_map[m][i - 1].get("trade_price", open_price))
                    prior_atr = float(cand.get("atr", prior_close * 0.015))
                    gap_pct = abs(open_price - prior_close) / prior_close if prior_close > 0 else 0.0
                    max_allowable_gap = 1.5 * (prior_atr / prior_close) if prior_close > 0 else 0.03
                    if gap_pct > max_allowable_gap:
                        continue

                    entry_price = open_price * (1.0 + self.slippage_rate)
                    target_offset = max(entry_price * StrategyPolicy.MIN_TARGET_PCT, prior_atr * StrategyPolicy.ATR_TARGET_MULTIPLIER)
                    stop_offset = max(entry_price * StrategyPolicy.MIN_STOP_PCT, prior_atr * StrategyPolicy.ATR_STOP_MULTIPLIER)
                    active_target = entry_price + target_offset
                    active_stop = entry_price - stop_offset
                    swing_prof = cand.get("swing_risk_profile") if is_swing_mode else None
                    if is_swing_mode:
                        if not isinstance(swing_prof, dict):
                            history_prev = [c for c in sorted_map[m][:i] if c is not None]
                            swing_prof = calculate_swing_dynamic_exit_plan(
                                entry_price=entry_price,
                                candles_4h=synthesize_4h_candles(history_prev),
                                market=m,
                                enabled=StrategyPolicy.is_swing_dynamic_risk_enabled("backtest"),
                            )
                        active_stop = entry_price * (1.0 - float(swing_prof["stop_dist_pct"]))
                        active_target = entry_price * (1.0 + float(swing_prof["tp1_pct"]))

                    total_equity = cash + sum(
                        p["vol"] * opening_marks.get(pm, p["entry_price"])
                        for pm, p in positions.items()
                    )
                    alloc_multiplier = float(cand.get("alloc_multiplier", 1.0) or 1.0)
                    exposure_room = (max(0.0, total_equity * StrategyPolicy.get_regime_max_exposure(cand["btc_regime"])
                                         - (total_equity - cash)) if is_swing_mode else cash)
                    trade_budget = min(
                        cash, exposure_room,
                        calculate_risk_position_size(
                            total_equity=total_equity,
                            entry_price=entry_price,
                            stop_loss=active_stop,
                            risk_fraction=self.risk_fraction,
                            fee_rate=self.fee_rate,
                            slippage_rate=self.slippage_rate,
                            max_position_pct=0.35 * max(0.1, min(1.0, alloc_multiplier)),
                            min_order_krw=StrategyPolicy.MIN_ORDER_KRW,
                            strategy_mode="SWING" if is_swing_mode else "SCALP",
                            market=m,
                        ),
                    )
                    if trade_budget >= StrategyPolicy.MIN_ORDER_KRW:
                        vol = trade_budget / (entry_price * (1.0 + self.fee_rate))
                        cash -= trade_budget
                        positions[m] = {
                            "entry_price": entry_price,
                            "vol": vol,
                            "original_volume": vol,
                            "unit_cost": trade_budget / vol,
                            "tp_stage": 0,
                            "partial_tp_done": False,
                            "confirmed_trail_active": False,
                            "peak_price": entry_price,
                            "active_target": active_target,
                            "active_stop": active_stop,
                            "swing_risk_profile": dict(swing_prof) if isinstance(swing_prof, dict) else None,
                            "bars_held": 0,
                            "rt": {
                                "market": m, "entry_idx": i, "entry_price": entry_price,
                                "trade_budget": trade_budget, "pnl_krw": 0.0,
                                "btc_regime": cand["btc_regime"], "events": ["BUY"],
                            },
                        }
                        trade_logs.append({
                            "market": m, "type": "BUY", "price": entry_price,
                            "target": active_target, "stop": active_stop,
                            "candle_idx": i, "btc_regime": cand["btc_regime"],
                        })
            pending_entries = []

            # 이번 봉을 포함한 BTC 레짐은 시가 매수가 끝난 뒤에 계산한다.
            curr_btc_regime = "NORMAL" if sorted_btc is None else "UNKNOWN"
            if sorted_btc is not None:
                btc_history_start = btc_starts[i]
                if i - btc_history_start >= 3:
                    btc_desc = sorted_btc[btc_history_start : i + 1][::-1]
                    if is_swing_mode:
                        # 진행 중 시간봉을 포함한 합성을 그대로 전달한다. 분류 함수가 내부에서 확정봉만 골라 최신 확정 1시간봉이 빠지지 않게 한다.
                        btc_1h = synthesize_4h_candles(btc_desc[::-1], hours=1)
                        curr_btc_regime = classify_btc_regime(btc_desc, btc_1h).get("regime", "NORMAL")
                    else:
                        curr_btc_regime = classify_btc_regime(btc_desc).get("regime", "NORMAL")
            btc_data_ready = curr_btc_regime != "UNKNOWN"
            # 시가에는 이전까지 확정된 급락만 사용하며, 정확히 10분인 시가도 포함한다.
            macro_defense = crash_protection_until is not None and timeline[i] <= crash_protection_until

            # 2. 보유 포지션 청산 검사 (기존 보호선 -> 분할/전량 익절 -> 타임스탑)
            for m in list(positions.keys()):
                pos = positions[m]
                c_candle = sorted_map[m][i]
                if c_candle is None:
                    continue
                # 시가 청산과 손절은 종가와 독립적으로 관측된 가격을 사용한다.
                open_price = _positive_price(c_candle.get("opening_price"))
                low_price = _positive_price(c_candle.get("low_price"))
                cur_price = _positive_price(c_candle.get("trade_price"))
                high_price = _positive_price(c_candle.get("high_price"))

                pos["bars_held"] += 1
                previous_peak = pos["peak_price"]
                if cur_price is not None and high_price is not None:
                    pos["peak_price"] = max(previous_peak, high_price)

                # 이전 확정봉까지의 고점으로 만든 트레일링 선만 현재 봉에 적용한다.
                # 현재 봉에서 손절과 익절이 겹치면 먼저 보호 청산을 적용한다.
                major = is_major_market(m)
                pos_swing_prof = pos.get("swing_risk_profile") if is_swing_mode else None
                if is_swing_mode and isinstance(pos_swing_prof, dict) and float(pos_swing_prof.get("trailing_start_pct", 0.0) or 0.0) > 0:
                    swing_start = float(pos_swing_prof["trailing_start_pct"])
                    swing_drop = float(pos_swing_prof["trailing_drop_pct"])
                    be_trigger = float(pos_swing_prof["breakeven_trigger_pct"])
                    buffer = float(
                        pos_swing_prof["breakeven_stop_post_tp1_pct"]
                        if pos["tp_stage"] >= 1
                        else pos_swing_prof["breakeven_stop_pre_tp1_pct"]
                    )
                else:
                    swing_start = (StrategyPolicy.SWING_MAJOR_TRAILING_START_PCT if major
                                   else StrategyPolicy.SWING_TRAILING_START_PCT)
                    swing_drop = (StrategyPolicy.SWING_MAJOR_TRAILING_DROP_PCT if major
                                  else StrategyPolicy.SWING_TRAILING_DROP_PCT)
                    be_trigger = StrategyPolicy.get_auto_breakeven_trigger_pct(is_swing_mode, major)
                    buffer = StrategyPolicy.get_breakeven_stop_pct(is_swing_mode, major, tp_stage=pos["tp_stage"])
                if is_swing_mode and macro_defense:
                    swing_start, swing_drop = 0.008, 0.004
                if is_swing_mode and previous_peak >= pos["entry_price"] * (1.0 + be_trigger):
                    pos["active_stop"] = max(pos["active_stop"], pos["entry_price"] * (1.0 + buffer))
                swing_trail = 0.0
                if is_swing_mode and (pos["tp_stage"] or previous_peak >= pos["entry_price"] * (1.0 + swing_start)):
                    if macro_defense:
                        buffer = 0.005
                    swing_trail = max(previous_peak * (1.0 - swing_drop), pos["entry_price"] * (1.0 + buffer))
                confirmed_trail = 0.0
                if not is_swing_mode and (pos["confirmed_trail_active"] or pos["partial_tp_done"]):
                    # 직전까지 활성화된 샹들리에만 현재 봉의 시가·저가에 적용한다.
                    history = [c for c in sorted_map[m][:i][::-1] if _has_valid_close(c)]
                    ch_stop = calculate_chandelier_exit(history, period=14, multiplier=StrategyPolicy.ATR_STOP_MULTIPLIER)
                    confirmed_trail = max(ch_stop, pos["entry_price"] * (1.0 + StrategyPolicy.MIN_PROFIT_BUFFER_PCT))
                trail_stop = max(swing_trail, confirmed_trail)
                stop_price = max(pos["active_stop"], trail_stop)
                stop_type = "TRAILING_STOP" if trail_stop > pos["active_stop"] else "STOP_LOSS"
                hit_stop = (
                    (open_price is not None and open_price <= stop_price)
                    or (low_price is not None and low_price <= stop_price)
                )
                stage = pos["tp_stage"] + 1
                target = pos["active_target"]
                if is_swing_mode and stage == 2:
                    if isinstance(pos_swing_prof, dict) and float(pos_swing_prof.get("tp2_pct", 0.0) or 0.0) > 0:
                        tp2 = float(pos_swing_prof["tp2_pct"])
                    else:
                        tp2 = (StrategyPolicy.SWING_MAJOR_PARTIAL_TP_2_PCT if is_major_market(m)
                               else StrategyPolicy.SWING_PARTIAL_TP_2_PCT)
                    target = pos["entry_price"] * (1.0 + tp2)
                hit_tp = (
                    cur_price is not None and high_price is not None
                    and high_price >= target and stage <= (2 if is_swing_mode else 1)
                )

                trend_at_open = is_swing_mode and pos.get("trend_exit_pending") and open_price is not None
                if trend_at_open or hit_stop:
                    if trend_at_open:
                        stop_type = "SWING_TREND_STOP"
                        execution_price = open_price
                    else:
                        # 시가 없이 저가만 손절을 확인하면 관측된 저가로 보수적으로 체결한다.
                        execution_price = min(open_price, stop_price) if open_price is not None else low_price
                    exit_p = execution_price * (1.0 - self.slippage_rate)
                    proceeds = pos["vol"] * exit_p * (1.0 - self.fee_rate)
                    loss_krw = proceeds - (pos["vol"] * pos["unit_cost"])
                    loss_pct = ((exit_p - pos["entry_price"]) / pos["entry_price"]) * 100.0
                    cash += proceeds
                    cooldown_sec = (StrategyPolicy.COOLDOWN_TP_SEC if not is_swing_mode and stop_type == "TRAILING_STOP"
                                    else StrategyPolicy.COOLDOWN_STOP_LOSS_SEC)
                    cooldown_until[m] = i + int(cooldown_sec / 300.0)
                    pos["rt"]["pnl_krw"] += loss_krw
                    pos["rt"]["events"].append(stop_type)
                    pos["rt"]["bars_held"] = pos["bars_held"]
                    round_trip_positions.append(pos["rt"])
                    trade_logs.append({
                        "market": m, "type": stop_type, "price": exit_p,
                        "pnl_pct": loss_pct, "profit_krw": loss_krw,
                        # 공통 시간축에서 봉 전체가 빠져도 오래된 레짐을 직전 봉으로 보지 않는다.
                        "candle_idx": i, "bars_held": pos["bars_held"],
                        "btc_regime": (prior_btc_regime if prior_btc_ready
                                       and (sorted_btc is None or is_next_bar) else "UNKNOWN")
                        if trend_at_open else curr_btc_regime,
                    })
                    positions.pop(m)
                    continue

                if hit_tp:
                    pos["partial_tp_done"] = True
                    pos["tp_stage"] = stage
                    sell_vol = calculate_partial_take_profit_volume(
                        is_swing=is_swing_mode,
                        stage=stage,
                        available_volume=pos["vol"],
                        original_filled_volume=pos["original_volume"],
                        scalp_stage_ratio=StrategyPolicy.PARTIAL_TP_1_RATIO,
                        current_price=target,
                        min_order_krw=StrategyPolicy.MIN_ORDER_KRW,
                    )
                    is_full_exit = (pos["vol"] - sell_vol) <= 1e-12
                    exit_price = target * (1.0 - self.slippage_rate)
                    realized_val = sell_vol * exit_price * (1.0 - self.fee_rate)
                    realized_profit = realized_val - (sell_vol * pos["unit_cost"])
                    cash += realized_val
                    pos["vol"] -= sell_vol
                    pnl_pct = ((exit_price - pos["entry_price"]) / pos["entry_price"]) * 100.0
                    pos["rt"]["pnl_krw"] += realized_profit
                    pos["rt"]["events"].append(f"PARTIAL_TP_{stage}" if is_swing_mode else "PARTIAL_TP")
                    trade_logs.append({
                        "market": m, "type": "PARTIAL_TP", "stage": stage, "price": exit_price,
                        "pnl_pct": pnl_pct, "profit_krw": realized_profit,
                        "candle_idx": i, "bars_held": pos["bars_held"], "btc_regime": curr_btc_regime,
                    })
                    if is_full_exit or pos["vol"] <= 1e-12:
                        pos["rt"]["bars_held"] = pos["bars_held"]
                        round_trip_positions.append(pos["rt"])
                        cooldown_until[m] = i + int(StrategyPolicy.COOLDOWN_TP_SEC / 300.0)
                        positions.pop(m)
                        continue
                    if is_swing_mode:
                        if isinstance(pos_swing_prof, dict) and float(pos_swing_prof.get("breakeven_stop_post_tp1_pct", 0.0) or 0.0) > 0:
                            be_after_tp = float(pos_swing_prof["breakeven_stop_post_tp1_pct"])
                        else:
                            be_after_tp = StrategyPolicy.get_breakeven_stop_pct(True, is_major_market(m), tp_stage=stage)
                        pos["active_stop"] = max(
                            pos["active_stop"],
                            pos["entry_price"] * (1.0 + be_after_tp),
                        )
                        # 이번 봉의 익절 이후 새 보호선을 같은 봉의 저가에 소급하지 않는다.
                        continue
                    pos["active_stop"] = max(
                        pos["active_stop"],
                        pos["entry_price"] * (1.0 + (2.0 * self.fee_rate) + StrategyPolicy.MIN_PROFIT_BUFFER_PCT),
                    )

                if cur_price is None:
                    continue
                # 종가로 처음 확인한 발동 상태는 다음 봉부터 사용한다.
                if not is_swing_mode and cur_price >= pos["entry_price"] * (1.0 + StrategyPolicy.TRAILING_START_PCT):
                    pos["confirmed_trail_active"] = True
                be_pct = StrategyPolicy.TIME_STOP_BREAKEVEN_MIN_PNL_PCT * 100.0
                cur_unrealized_pct = ((cur_price - pos["entry_price"]) / pos["entry_price"]) * 100.0
                # 로그용 관측 레짐과 기존 타임스탑 대체 기준을 구분한다.
                # UTC 봉 시각 기준으로 주간·심야를 판정한다. 실행 시각(벽시계)을 사용하지 않는다.
                # UNKNOWN은 기존 정책대로 NORMAL 임계값을 사용한다.
                time_stop_regime = "NORMAL" if curr_btc_regime == "UNKNOWN" else curr_btc_regime
                profit_stop_bars, max_hold_bars = get_time_stop_bars_5m(time_stop_regime, eval_dt=timeline[i])
                if not is_swing_mode and ((pos["bars_held"] >= profit_stop_bars and cur_unrealized_pct >= be_pct) or (pos["bars_held"] >= max_hold_bars)):
                    exit_p = cur_price * (1.0 - self.slippage_rate)
                    proceeds = pos["vol"] * exit_p * (1.0 - self.fee_rate)
                    profit_krw = proceeds - (pos["vol"] * pos["unit_cost"])
                    pnl_pct = ((exit_p - pos["entry_price"]) / pos["entry_price"]) * 100.0
                    cash += proceeds
                    cooldown_until[m] = i + int(StrategyPolicy.COOLDOWN_TIME_STOP_SEC / 300.0)
                    pos["rt"]["pnl_krw"] += profit_krw
                    pos["rt"]["events"].append("TIME_STOP")
                    pos["rt"]["bars_held"] = pos["bars_held"]
                    round_trip_positions.append(pos["rt"])
                    trade_logs.append({
                        "market": m, "type": "TIME_STOP", "price": exit_p,
                        "pnl_pct": pnl_pct, "profit_krw": profit_krw,
                        "candle_idx": i, "bars_held": pos["bars_held"], "btc_regime": curr_btc_regime,
                    })
                    positions.pop(m)

            # 종가로 판단한 4시간 추세 이탈은 다음 유효 봉의 시가에 청산한다.
            if is_swing_mode:
                for market, position in positions.items():
                    if position.get("trend_exit_pending"):
                        continue
                    bars = sorted_map[market]
                    if _has_valid_close(bars[i]):
                        history = [c for c in bars[:i + 1] if _has_valid_close(c)]
                        trend_exit, _ = evaluate_swing_trend_exit(
                            synthesize_4h_candles(history),
                            last_marks[market],
                            candles_1h=synthesize_4h_candles(history, hours=1),
                            confirm_with_1h=True,
                        )
                        position["trend_exit_pending"] = trend_exit
            if btc_data_ready:
                prior_btc_regime = curr_btc_regime
                if is_swing_mode:
                    # 새 확정 레짐은 다음 시가부터 반영한다. 누락은 만료 시각을 연장하지 않는다.
                    crash_protection_until = (
                        timeline[i] + bar_interval + _SWING_CRASH_PROTECTION_GRACE
                        if curr_btc_regime == "CRASH" else None
                    )
            prior_btc_ready = btc_data_ready

            # 3. 미보유 마켓 신규 진입 신호 평가
            # 공통 봉이 누락된 시각에는 신규 신호를 평가하지 않는다. 오래된 확정봉으로 새 신호를 만들지 않게 한다.
            if len(positions) < max_positions and cash >= StrategyPolicy.MIN_ORDER_KRW and is_next_bar:
                next_candidates = []
                for m, s_candles in sorted_map.items():
                    if m in positions or i < cooldown_until.get(m, 0) or not _has_valid_close(s_candles[i]):
                        continue
                    if not btc_data_ready or (is_swing_mode and curr_btc_regime == "CRASH"):
                        continue
                    window_desc = [c for c in s_candles[: i + 1][::-1] if _has_valid_close(c)]
                    completed_window = select_completed_candles(window_desc, minimum_count=25)
                    if not completed_window:
                        continue
                    # 신규 신호에 쓰는 확정봉 윈도우 전체(최대 25봉)가 UTC 시간축과 어긋나지 않았는지 확인한다.
                    # 공통 봉 누락은 시간축에도 없으므로 그대로 통과하고, 종목 개별 누락만 걸러진다.
                    # 결측을 걸러낸 오래된 봉이 윈도우 안에 섞여 확정봉으로 둔갑하면 신규 신호 평가를 건너뛴다.
                    window_aligned = True
                    for k in range(min(len(completed_window), 25)):
                        try:
                            bar_stamp = _utc_stamp(completed_window[k])
                        except (KeyError, TypeError, ValueError):
                            window_aligned = False
                            break
                        if bar_stamp != timeline[i - 1 - k]:
                            window_aligned = False
                            break
                    if not window_aligned:
                        continue
                    # 1시간 추세에도 UTC 경계 및 연속성 검사를 적용한다.
                    candles_1h_synth = (synthesize_4h_candles(window_desc[::-1], hours=1)
                                         if is_swing_mode else synthesize_1h_candles(window_desc[::-1], unit=unit))
                    four_hour = None
                    btc_four_hour = None
                    if is_swing_mode:
                        four_hour = synthesize_4h_candles(window_desc[::-1])
                        if sorted_btc is not None:
                            btc_hist = sorted_btc[btc_history_start : i + 1]
                            btc_four_hour = synthesize_4h_candles(btc_hist)
                        allowed, _ = evaluate_swing_trend_entry(four_hour, float(s_candles[i].get("trade_price", 0.0)), candles_1h=candles_1h_synth, require_1h=True)
                        if not allowed:
                            continue
                    sig = entry_signal(
                        completed_window,
                        candles_1h=candles_1h_synth,
                        btc_regime=curr_btc_regime,
                        market=m,
                        exchange="backtest",
                        entry_type="SWING" if is_swing_mode else "CONFIRMED",
                        candles_4h=four_hour,
                        btc_candles_4h=btc_four_hour,
                        eval_dt=timeline[i],
                    )
                    if sig.get("allow_buy"):
                        next_candidates.append({
                            "market": m,
                            "atr": sig.get("atr", 0.0),
                            "btc_regime": curr_btc_regime,
                            "score": float(sig.get("alpha_score", sig.get("score", 0.0)) or 0.0),
                            "alloc_multiplier": sig.get("alloc_multiplier", 1.0),
                            "swing_risk_profile": sig.get("swing_risk_profile"),
                        })
                pending_entries = next_candidates

            # 4. 포트폴리오 자산 및 MDD 갱신
            max_concurrent = max(max_concurrent, len(positions))
            cur_equity = cash + sum(
                p["vol"] * last_marks.get(pm, p["entry_price"])
                for pm, p in positions.items()
            )
            peak_capital = max(peak_capital, cur_equity)
            dd = (peak_capital - cur_equity) / peak_capital * 100.0 if peak_capital > 0 else 0.0
            max_drawdown = max(max_drawdown, dd)
            equity_curve.append(cur_equity)

        # 잔여 미청산 포지션 마감 평가
        for m, pos in list(positions.items()):
            last_price = last_marks.get(m, pos["entry_price"])
            leftover_val = pos["vol"] * last_price * (1.0 - self.slippage_rate) * (1.0 - self.fee_rate)
            leftover_profit = leftover_val - (pos["vol"] * pos["unit_cost"])
            cash += leftover_val
            pos["rt"]["pnl_krw"] += leftover_profit
            pos["rt"]["events"].append("UNREALIZED_CLOSE")
            round_trip_positions.append(pos["rt"])

        completed_trades = [t for t in trade_logs if t["type"] in ("PARTIAL_TP", "TRAILING_STOP", "STOP_LOSS", "TIME_STOP", "SWING_TREND_STOP")]
        summary_stats = self._summarize_completed_trades(completed_trades, round_trip_positions)
        total_return_pct = ((cash - self.initial_capital) / self.initial_capital) * 100.0

        market_breakdown: dict[str, Any] = {}
        for m in sorted_map:
            m_trades = [t for t in completed_trades if t.get("market") == m]
            m_rts = [p for p in round_trip_positions if p.get("market") == m]
            m_stats = self._summarize_completed_trades(m_trades, m_rts)
            m_stats["total_pnl_krw"] = round(sum(t.get("profit_krw", 0.0) for t in m_trades), 0)
            market_breakdown[m] = m_stats

        return {
            "markets": list(sorted_map),
            "candles_tested": common_len - start_idx,
            "period_start": timeline[start_idx].isoformat() if is_swing_mode else None,
            "period_end": timeline[-1].isoformat() if is_swing_mode else None,
            "initial_capital": self.initial_capital,
            "final_capital": cash,
            "total_return_pct": round(total_return_pct, 2),
            "max_drawdown_pct": round(max_drawdown, 2),
            "max_concurrent_positions": max_concurrent,
            "market_breakdown": market_breakdown,
            "completed_trades": completed_trades,
            "equity_curve": equity_curve,
            **summary_stats,
        }

    def run_portfolio_walk_forward_backtest(
        self,
        market_candles: dict[str, list[dict[str, Any]]],
        unit: int = 5,
        btc_candles: list[dict[str, Any]] | None = None,
        num_windows: int = 3,
        train_ratio: float = 0.7,
        max_positions: int = 3,
        warmup_bars: int | None = None,
        entry_type: str = "CONFIRMED",
    ) -> dict[str, Any]:
        """다중 마켓 포트폴리오 기반 Walk-Forward 시계열 전진 검증 (스윙 모드 및 4H 워밍업 지원)."""
        normalized_entry_type = str(entry_type or "CONFIRMED").upper()
        is_swing_mode = normalized_entry_type == "SWING"
        eff_warmup = int(warmup_bars) if warmup_bars is not None else (960 if is_swing_mode else 25)
        valid_markets = {m: c for m, c in market_candles.items() if c}
        if not valid_markets:
            return {}
        if is_swing_mode and unit != 5:
            raise ValueError("스윙 포트폴리오는 5분봉을 사용합니다")
        timeline, sorted_map, sorted_btc = self._align_portfolio_candles(valid_markets, btc_candles, unit)
        common_len = len(timeline)
        min_required = max(60, eff_warmup + 20) if is_swing_mode else 60
        if common_len < min_required:
            logger.warning(
                "포트폴리오 Walk-Forward 검증에 필요한 최소 캔들 수(%d개) 부족 (현재 %d개)",
                min_required,
                common_len,
            )
            return {}

        min_window_size = max(45, eff_warmup + 20) if is_swing_mode else 45
        window_size = common_len // max(1, num_windows)
        if window_size < min_window_size:
            window_size = common_len
            num_windows = 1

        step = max(1, window_size // 2) if num_windows > 1 else common_len
        windows_results: list[dict[str, Any]] = []
        out_returns: list[float] = []
        out_win_rates: list[float] = []
        out_mdds: list[float] = []

        for w_idx in range(num_windows):
            start_idx = w_idx * step if num_windows > 1 else 0
            end_idx = min(start_idx + window_size, common_len)
            sub_len = end_idx - start_idx
            if sub_len < min_window_size:
                continue

            min_split = eff_warmup + 1 if is_swing_mode else 30
            split_pt = max(min_split, min(sub_len - 10, int(sub_len * train_ratio)))
            # 정렬을 마친 하나의 UTC 시간축에서 모든 종목과 BTC를 같은 경계로 자른다.
            split_idx = start_idx + split_pt
            train_slice = slice(start_idx, split_idx)
            train_map = {m: sc[train_slice] for m, sc in sorted_map.items()}
            train_btc = sorted_btc[train_slice] if sorted_btc is not None else None

            # Out-of-Sample 구간 앞에 eff_warmup를 붙여 지표/4H 확정봉 워밍업 손실을 제거한다.
            oos_slice_start = max(start_idx, split_idx - eff_warmup)
            actual_warmup = split_idx - oos_slice_start
            test_slice = slice(oos_slice_start, end_idx)
            test_map = {m: sc[test_slice] for m, sc in sorted_map.items()}
            test_btc = sorted_btc[test_slice] if sorted_btc is not None else None

            in_sample_res = self._run_aligned_portfolio(
                timeline[train_slice],
                train_map,
                train_btc,
                unit=unit,
                max_positions=max_positions,
                eval_start_idx=eff_warmup,
                is_swing_mode=is_swing_mode,
            )
            out_sample_res = self._run_aligned_portfolio(
                timeline[test_slice],
                test_map,
                test_btc,
                unit=unit,
                max_positions=max_positions,
                eval_start_idx=max(eff_warmup, actual_warmup),
                is_swing_mode=is_swing_mode,
            )
            if not out_sample_res:
                continue

            out_returns.append(out_sample_res.get("total_return_pct", 0.0))
            out_win_rates.append(out_sample_res.get("win_rate", 0.0))
            out_mdds.append(out_sample_res.get("max_drawdown_pct", 0.0))
            windows_results.append({
                "window_index": w_idx + 1,
                "in_sample": in_sample_res,
                "out_of_sample": out_sample_res,
            })

        mean_out_return = sum(out_returns) / len(out_returns) if out_returns else 0.0
        mean_out_win_rate = sum(out_win_rates) / len(out_win_rates) if out_win_rates else 0.0
        mean_out_mdd = sum(out_mdds) / len(out_mdds) if out_mdds else 0.0
        robustness_score = round(
            max(0.0, min(100.0, 50.0 + (mean_out_return * 5.0) + (mean_out_win_rate * 0.5) - (mean_out_mdd * 1.5))),
            1,
        )

        return {
            "markets": list(valid_markets.keys()),
            "entry_type": normalized_entry_type,
            "warmup_bars": eff_warmup,
            "num_windows": len(windows_results),
            "max_positions": max_positions,
            "mean_out_of_sample_return_pct": round(mean_out_return, 2),
            "mean_out_of_sample_win_rate": round(mean_out_win_rate, 1),
            "mean_out_of_sample_mdd_pct": round(mean_out_mdd, 2),
            "robustness_score": robustness_score,
            "windows": windows_results,
        }

    def _print_report(self, r: dict[str, Any]):
        print("\n" + "=" * 65)
        print(f" 📊 [업비트 비편향 퀀트 백테스팅 리포트 v2.0 - {r.get('market', '')}]")
        print("=" * 65)
        print(f"• 테스트 캔들 수: {r.get('candles_tested', 0)}개 캔들")
        print(f"• 초기 투자 자본: {r.get('initial_capital', 0):,.0f} KRW")
        print(f"• 최종 평가 자본: {r.get('final_capital', 0):,.0f} KRW")
        print(f"• 총 누적 수익률: {r.get('total_return_pct', 0.0):+.2f}%")
        print(f"• 최대 낙폭(MDD): {r.get('max_drawdown_pct', 0.0):.2f}%")
        print(f"• 총 거래 횟수: {r.get('total_trades', 0)}회 (승리: {r.get('win_trades', 0)}회 / 패배: {r.get('loss_trades', 0)}회)")
        print(f"• 실시간 승률: {r.get('win_rate', 0.0):.1f}%")
        print(f"• 손익비(Profit Factor): {r.get('profit_factor', 0.0):.2f}")
        print(f"• 비용 가정: 수수료 {r.get('fee_rate', 0.0)*100:.3f}% / 편도 슬리피지 {r.get('slippage_rate', 0.0)*100:.3f}%")
        print(f"• 체결 모델: Next-Bar Open + Gap Filter + 확정봉 Chandelier Stop + 타임스탑 {r.get('timestop_bars', 12)}봉")

        # 레짐별 성과 출력 (과제 D)
        regime_bd = r.get("regime_breakdown", {})
        if regime_bd:
            print("-----------------------------------------------------------------")
            print(" [레짐별 성과 분리 분석 (Market Regime Breakdown)]")
            for rg_name, stats in regime_bd.items():
                print(
                    f"  • {rg_name:<10}: 거래 {stats['trades_count']}회 | 승률 {stats['win_rate']:.1f}% | "
                    f"PF {stats['profit_factor']:.2f} | 기대수익 {stats['expectancy_pct']:+.2f}% | "
                    f"손익 {stats['total_pnl_krw']:+,.0f}원 | 평균보유 {stats['avg_bars_held']}봉"
                )
        print("=" * 65 + "\n")

    @staticmethod
    def save_report_json(result: dict[str, Any], filepath: str) -> None:
        """백테스팅 결과를 JSON 파일로 저장 (P3-2)"""
        import json
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

    @staticmethod
    def save_report_markdown(result: dict[str, Any], filepath: str) -> None:
        """백테스팅 결과를 Markdown 문서로 저장 (P3-2)"""
        md_content = f"""# 📊 퀀트 백테스팅 결과 리포트: {result.get('market', '')}

| 지표 항목 | 백테스트 결과 | 비고 |
| :--- | :--- | :--- |
| **테스트 마켓** | `{result.get('market', '')}` | 5분봉 기준 |
| **테스트 캔들 수** | {result.get('candles_tested', 0):,} 개 | |
| **초기 투자 자본** | {result.get('initial_capital', 0):,.0f} KRW | |
| **최종 평가 자본** | {result.get('final_capital', 0):,.0f} KRW | |
| **총 누적 수익률** | **{result.get('total_return_pct', 0.0):+.2f}%** | Next-Bar Open 체결 |
| **최대 낙폭 (MDD)** | {result.get('max_drawdown_pct', 0.0):.2f}% | |
| **총 매매 횟수** | {result.get('total_trades', 0)} 회 | 승리 {result.get('win_trades', 0)} / 패배 {result.get('loss_trades', 0)} |
| **승률 (Win Rate)** | {result.get('win_rate', 0.0):.1f}% | |
| **손익비 (Profit Factor)** | {result.get('profit_factor', 0.0):.2f} | |
| **기대수익률 (Expectancy)** | {result.get('expectancy_pct', 0.0):+.2f}% / 회 | |
| **수수료 및 슬리피지** | 편도 {result.get('fee_rate', 0.0)*100:.2f}% / 슬리피지 {result.get('slippage_rate', 0.0)*100:.2f}% | 보수적 마찰비용 반영 |
"""
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(md_content)


def main():
    parser = argparse.ArgumentParser(description="업비트 퀀트 백테스팅 시뮬레이터 v2.0")
    parser.add_argument("--market", type=str, default="KRW-BTC", help="테스트할 마켓 (예: KRW-BTC, KRW-ENA)")
    parser.add_argument("--unit", type=int, default=5, help="분봉 단위 (1, 3, 5, 15, 60)")
    parser.add_argument("--count", type=int, default=200, help="캔들 개수 (최대 2000)")
    parser.add_argument("--capital", type=float, default=1_000_000.0, help="초기 자본금")
    parser.add_argument("--fee-rate", type=float, default=0.0004, help="편도 수수료율 (기본: 0.04%%)")
    parser.add_argument("--slippage-rate", type=float, default=0.001, help="편도 슬리피지율 (기본: 0.10%%)")
    parser.add_argument("--export-json", type=str, default="", help="JSON 리포트 저장 경로")
    parser.add_argument("--export-md", type=str, default="", help="Markdown 리포트 저장 경로")
    args = parser.parse_args()

    backtester = QuantBacktester(args.capital, args.fee_rate, args.slippage_rate)
    res = backtester.run_backtest(market=args.market, unit=args.unit, count=args.count)

    if res:
        if args.export_json:
            QuantBacktester.save_report_json(res, args.export_json)
        if args.export_md:
            QuantBacktester.save_report_markdown(res, args.export_md)


if __name__ == "__main__":
    main()
