import datetime
import logging
import math
import os
import time
from typing import Any

import requests

from market_policy import get_excluded_markets
from order_safety.orderbook import calculate_tick_ratio
from strategy_engine import (
    StrategyPolicy,
    calculate_rolling_relative_strength,
    classify_listing_maturity,
    evaluate_swing_trend_entry,
    is_new_listing_eligible,
    is_night_session,
)

logger = logging.getLogger(__name__)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Exchange payloads can contain null/empty/non-finite numeric fields."""
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def is_reset_grace_period(exchange_name: str, now_kst: datetime.datetime | None = None) -> bool:
    """
    거래소별 일봉 및 전일대비 변동률 리셋 직후 완충 세션(Grace Period) 여부 반환
    - 업비트: 09:00 ~ 09:30 KST (UTC 00:00 일봉 리셋 직후 30분)
    - 빗썸: 00:00 ~ 00:30 KST (KST 00:00 일봉 리셋 직후 30분)
    """
    if now_kst is None:
        kst = datetime.timezone(datetime.timedelta(hours=9))
        now_kst = datetime.datetime.now(kst)

    ex = (exchange_name or "").lower()
    h = now_kst.hour
    m = now_kst.minute

    if "upbit" in ex:
        return h == 9 and m < 30
    return h == 0 and m < 30


def get_effective_change_rate_thresholds(
    min_change_rate: float,
    early_breakout_min_change_rate: float,
    in_grace_period: bool,
) -> tuple[float, float]:
    """
    완충 세션(리셋 직후 30분)일 경우 최소 변동률 임계값을 완화하여 리셋 직후 후보 기근을 방어한다.
    - min_change_rate: 기본값의 50% 수준으로 완화 (최소 0.002, +0.2%)
    - early_breakout_min_change_rate: 기본값의 50% 수준으로 완화 (최소 0.001, +0.1%)
    """
    if in_grace_period:
        eff_min = max(0.002, min_change_rate * 0.5)
        eff_early = max(0.001, early_breakout_min_change_rate * 0.5)
        return eff_min, eff_early
    return min_change_rate, early_breakout_min_change_rate


EXCLUDED_STABLE_MARKETS: set[str] = {
    "KRW-USDT",
    "KRW-USDC",
    "KRW-DAI",
    "KRW-TUSD",
    "KRW-FDUSD",
    "KRW-USDE",
    "KRW-USDS",
    "KRW-RLUSD",
}

# 대형 메이저 코인은 단타 급등주 발굴 풀에서 제외하고 시장 레짐 및 상대강도(RS) 지표로 전담 활용
EXCLUDED_MAJOR_SCALPING_MARKETS: set[str] = {
    "KRW-BTC",
    "KRW-ETH",
    "KRW-SOL",
    "KRW-XRP",
}



def get_excluded_manual_holdings() -> set[str]:
    return get_excluded_markets()


class MarketScreener:
    """
    업비트 실시간 거래대금 상위 + 급등 모멘텀 + BTC 대비 상대 강도(RS) 동적 탐색기 (Screener)
    - KRW 마켓 전체를 실시간 스캔하여 거래대금과 상승률이 우수한 유망 단타 종목 자동 선별
    - RISK_OFF 약세장 시 BTC 대비 초과 상승(RS >= +0.8%)과 거래대금을 확인해 공격형 후보를 선별
    - 기보유 중인 코인은 매도/손절 완료 전까지 최우선으로 목록에 유지
    - USDT, USDC 등 무변동 스테이블코인은 자금 잠김 방지를 위해 원천 배제
    """

    def __init__(
        self,
        exchange_api: Any,
        min_trade_value_krw: float = 1_000_000_000.0,
        min_change_rate: float = 0.005,
        max_change_rate: float = 0.30,
        max_spread_pct: float = 0.0035,
        enable_early_breakout: bool = False,
        early_breakout_min_change_rate: float = 0.003,
        early_breakout_max_candidates: int = 2,
    ):
        self.api = exchange_api
        self.min_trade_value_krw = min_trade_value_krw
        self.min_change_rate = min_change_rate
        self.max_change_rate = max_change_rate
        env_max_spread = os.getenv("MAX_SPREAD_PCT", "").strip()
        if env_max_spread and max_spread_pct == 0.0035:
            try:
                max_spread_pct = float(env_max_spread)
            except ValueError:
                pass
        self.max_spread_pct = max_spread_pct
        try:
            self.max_tick_ratio = float(os.getenv("MAX_TICK_RATIO", "0.0030"))
        except ValueError:
            self.max_tick_ratio = 0.0030
        # 모멘텀 돌파는 확인형 후보와 분리해 소수 슬롯에서만 평가한다.
        self.enable_early_breakout = enable_early_breakout
        self.early_breakout_min_change_rate = max(0.0, early_breakout_min_change_rate)
        self.early_breakout_max_candidates = max(0, early_breakout_max_candidates)
        # 동일 사이클 prefetch가 스크리너 ticker 조회를 재사용할 수 있도록 마지막 스캔 결과를 보관한다.
        self.last_scan_tickers: list[dict[str, Any]] = []
        # 마켓선정 성능 계측 세분화: 이번 호출의 후보스캔 및 AI 랭킹 지연을 보관한다.
        self.last_scan_metrics: dict[str, float] = {
            "candidate_scan": 0.0,
            "ai_ranking": 0.0,
        }

    def _exchange_name(self) -> str:
        key = getattr(self.api, "key", None)
        if key:
            return str(key).lower()
        profile = getattr(self.api, "profile", None)
        if profile and hasattr(profile, "key"):
            return str(profile.key).lower()
        return "upbit" if "upbit" in str(type(self.api)).lower() else "bithumb"

    def _load_four_hour_history(self, market: str) -> tuple[list[dict[str, Any]], str]:
        """4시간봉 실제 희소 이력과 조회 장애를 분리한다. trading_orchestrator와 동일 계약."""
        get_candles_fn = getattr(self.api, "get_candles", None)
        if not callable(get_candles_fn):
            return [], "UNAVAILABLE"
        try:
            candles = get_candles_fn(unit=240, count=25, market=market)
            if not isinstance(candles, list) or not candles:
                return [], "UNAVAILABLE"
            if not all(isinstance(candle, dict) for candle in candles):
                return [], "UNAVAILABLE"
            return candles, "AVAILABLE"
        except Exception:
            return [], "UNAVAILABLE"

    def _passes_new_listing_screener_prefilter(
        self,
        candidate: dict[str, Any],
        btc_regime: str,
    ) -> bool:
        """
        NEW_LISTING 경로만 is_new_listing_eligible() SSOT로 사전 검증한다.
        MATURE·INSUFFICIENT는 신규상장 필터를 적용하지 않는다.
        """
        market = str(candidate.get("market", ""))
        if not market:
            return False

        get_candles_fn = getattr(self.api, "get_candles", None)
        if not callable(get_candles_fn):
            # 테스트·구형 API mock은 런타임 게이트에 맡기고 사전 필터를 생략한다.
            return True

        candles_4h, four_hour_status = self._load_four_hour_history(market)
        candles_5m = get_candles_fn(unit=5, count=30, market=market)
        maturity = classify_listing_maturity(candles_4h, None, candles_5m, four_hour_status)
        if maturity != "NEW_LISTING":
            return True

        eligible, reason = is_new_listing_eligible(
            maturity,
            acc_trade_price_24h=float(candidate.get("acc_trade_price_24h", 0.0) or 0.0),
            change_rate=float(candidate.get("change_rate", 0.0) or 0.0),
            relative_strength=float(candidate.get("relative_strength", 0.0) or 0.0),
            btc_regime=btc_regime,
            exchange=self._exchange_name(),
        )
        if eligible:
            candidate["new_listing_screener_verified"] = True
            return True

        logger.debug("[%s] 신규상장 스크리너 사전 필터 제외: %s", market, reason)
        return False

    def _filter_new_listing_ineligible_candidates(
        self,
        candidates: list[dict[str, Any]],
        btc_regime: str,
    ) -> list[dict[str, Any]]:
        """스프레드 통과 shortlist에서 NEW_LISTING 자격 미충족 종목을 제거한다."""
        if not candidates:
            return []
        filtered: list[dict[str, Any]] = []
        for cand in candidates:
            if self._passes_new_listing_screener_prefilter(cand, btc_regime):
                filtered.append(cand)
        return filtered

    def scan_markets(
        self,
        top_count: int = 3,
        held_markets: list[str] | None = None,
        btc_regime: str = "NORMAL",
        analyzer: Any | None = None,
        ticker_seed: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        scan_started_at = time.monotonic()
        ai_ranking_duration = 0.0
        held_set: set[str] = {m.upper() for m in (held_markets or [])}
        is_bull_trend = (btc_regime or "NORMAL").upper() == "BULL_TREND"

        try:
            try:
                all_markets_data = self.api.get_all_markets(is_details=True)
            except TypeError:
                all_markets_data = self.api.get_all_markets()

            krw_markets = []
            for m in all_markets_data:
                m_code = m.get("market", "")
                if not m_code.startswith("KRW-"):
                    continue
                m_event = m.get("market_event") or {}
                if isinstance(m_event, dict) and m_event.get("warning") is True:
                    continue
                if m.get("market_warning") in ("CAUTION", "WARNING"):
                    continue
                krw_markets.append(m_code)

            if not krw_markets:
                self.last_scan_tickers = []
                total_duration = max(0.0, time.monotonic() - scan_started_at)
                self.last_scan_metrics = {
                    "candidate_scan": total_duration,
                    "ai_ranking": 0.0,
                }
                return [{"market": m, "reason": "기본 마켓"} for m in (held_markets or ["KRW-BTC"])]

            if ticker_seed:
                all_tickers = list(ticker_seed)
            else:
                chunk_size = 50
                all_tickers: list[dict[str, Any]] = []
                for i in range(0, len(krw_markets), chunk_size):
                    chunk = krw_markets[i : i + chunk_size]
                    tickers_chunk = self.api.get_tickers(chunk)
                    all_tickers.extend(tickers_chunk)
            self.last_scan_tickers = list(all_tickers)

            ex_name = "업비트" if self._exchange_name() == "upbit" else "빗썸"
            in_grace = is_reset_grace_period(self._exchange_name())
            eff_min_change_rate, eff_early_min_change_rate = get_effective_change_rate_thresholds(
                self.min_change_rate,
                self.early_breakout_min_change_rate,
                in_grace,
            )
            grace_tag = f", 리셋 완충 세션: ON (최소변동률 {eff_min_change_rate*100:.2f}%)" if in_grace else ""
            logger.info(f"{ex_name} KRW 마켓 {len(all_tickers)}개 종목 시세 스캔 완료 (레짐: {btc_regime}{grace_tag})")

            btc_ticker = next((t for t in all_tickers if t.get("market") == "KRW-BTC"), None)
            btc_change_rate = _safe_float(btc_ticker.get("signed_change_rate", btc_ticker.get("change_rate", 0.0))) if btc_ticker else 0.0
            btc_candles_4h, btc_4h_status = self._load_four_hour_history("KRW-BTC")
            if btc_4h_status != "AVAILABLE":
                btc_candles_4h = []

            # 24시간 거래대금 기준 순위 맵 (수급 집중 주도주 우대 & 소외주 감점)
            sorted_by_val = sorted(
                all_tickers,
                key=lambda x: _safe_float(x.get("acc_trade_price_24h", x.get("acc_trade_value_24h", 0.0))),
                reverse=True,
            )
            val_rank_map: dict[str, int] = {t.get("market", ""): idx + 1 for idx, t in enumerate(sorted_by_val) if t.get("market")}

            qualified_candidates: list[dict[str, Any]] = []
            early_breakout_candidates: list[dict[str, Any]] = []
            shakeout_candidates: list[dict[str, Any]] = []
            held_candidates: list[dict[str, Any]] = []
            excluded_manual = get_excluded_manual_holdings()

            # 알트코인 독립 매수: 비트코인 급락(CRASH) 외에는 BTC 레짐(RISK_OFF 등)에 영향받지 않고 기본 최소 거래대금 기준 적용
            min_trade_val = self.min_trade_value_krw
            if is_night_session():
                min_trade_val = min_trade_val * StrategyPolicy.NIGHT_TRADE_VALUE_MULTIPLIER

            for t in all_tickers:
                market = t.get("market", "")
                trade_price = _safe_float(t.get("trade_price"))
                change_rate = _safe_float(t.get("signed_change_rate", t.get("change_rate")))
                acc_price_24h = _safe_float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0)))
                low_price = _safe_float(t.get("low_price", trade_price), trade_price)
                high_price = _safe_float(t.get("high_price", trade_price), trade_price)
                relative_strength = change_rate - btc_change_rate
                val_rank = val_rank_map.get(market, 999)

                if not market or trade_price <= 0:
                    continue

                if market in EXCLUDED_STABLE_MARKETS or market in excluded_manual or market.replace("KRW-", "") in excluded_manual:
                    continue

                ticker_info = {
                    "market": market,
                    "trade_price": trade_price,
                    "change_rate": change_rate,
                    "acc_trade_price_24h": acc_price_24h,
                    "relative_strength": relative_strength,
                    "val_rank": val_rank,
                }

                if market in held_set:
                    ticker_info["is_held"] = True
                    held_candidates.append(ticker_info)
                    continue

                # 대형 메이저 코인(BTC/ETH/SOL/XRP) 처리:
                # - BULL_TREND(대세 상승장)일 때는 시장 주도 대형 메이저(BTC/ETH/SOL)를 단타 풀에 허용하여 추세 랠리 직접 참여
                # - 그 외 레짐에서는 자금 잠김 방지를 위해 단타 급등주 발굴 풀에서 배제
                if market in EXCLUDED_MAJOR_SCALPING_MARKETS:
                    if not (is_bull_trend and market in ("KRW-BTC", "KRW-ETH", "KRW-SOL")):
                        continue

                if trade_price < StrategyPolicy.MIN_ASSET_PRICE_KRW:
                    continue

                if acc_price_24h < min_trade_val:
                    continue

                # 시장 전체 수급 순위(Liquidity Power) 및 절대 규모 가중치 계산
                if val_rank <= 3:
                    liquidity_rank_bonus = 80.0   # 시장 거래대금 TOP 3 초대형 주도주
                    val_scale_mult = 1.30
                elif val_rank <= 10:
                    liquidity_rank_bonus = 50.0   # 시장 거래대금 TOP 10 주도주
                    val_scale_mult = 1.15
                elif val_rank <= 20:
                    liquidity_rank_bonus = 25.0
                    val_scale_mult = 1.05
                elif val_rank <= 40:
                    liquidity_rank_bonus = 10.0
                    val_scale_mult = 1.00
                else:
                    liquidity_rank_bonus = -20.0  # 거래대금 하위 소외 코인 감점
                    val_scale_mult = 0.85

                # 확인형 후보는 변동률 조건을 검사한다 (리셋 완충 세션 반영, 최대 30%까지 수용).
                if eff_min_change_rate <= change_rate <= self.max_change_rate:
                    # 모멘텀 주도주는 당일 변동률 3.0% 이상 및 상대강도(RS) 1.5% 이상인 주도주로 엄선하여 페이크 돌파 방어
                    is_momentum_leader = (
                        self.enable_early_breakout
                        and change_rate >= 0.030
                        and relative_strength >= 0.015
                    )
                    early_max_change_rate = (
                        StrategyPolicy.get_momentum_early_max_change_rate(relative_strength)
                        if hasattr(StrategyPolicy, "get_momentum_early_max_change_rate")
                        else getattr(StrategyPolicy, "MOMENTUM_EARLY_MAX_CHANGE_RATE", 0.080)
                    )
                    momentum_phase = (
                        "EARLY"
                        if change_rate <= early_max_change_rate
                        else "EXTENDED"
                    )

                    # 상승 초입(+1.0% ~ +6.0%) 및 강력한 랠리 주도주(+6.0% ~ +25.0%)에 우대 가중치 부여
                    is_rs_leader_flag = relative_strength >= getattr(StrategyPolicy, "RS_LEADER_MIN_RS", 0.020)
                    if 0.010 <= change_rate <= 0.060:
                        momentum_multiplier = 2.0   # 상승 초입 최고 가중치
                    elif 0.060 < change_rate <= 0.150 or (is_rs_leader_flag and change_rate <= 0.200):
                        momentum_multiplier = 2.2   # 강력한 거래대금 폭발 랠리 주도주 최고 우대
                    elif 0.150 < change_rate <= 0.250:
                        momentum_multiplier = 1.8   # 고변동 랠리 주도주 우대
                    elif 0.250 < change_rate <= 0.300:
                        momentum_multiplier = 1.3   # 과열 주의 구간
                    elif eff_min_change_rate <= change_rate < 0.010:
                        momentum_multiplier = 1.2   # 바닥 탈출 초기 구간
                    else:
                        momentum_multiplier = 0.6   # 30% 초과 초과열 상투 종목 (피로도 감점)

                    # 완충 세션 중 리셋 직후 비이성적 급등(+10% 이상)은 개장 펌핑 피로도로 추가 감점 및 EXTENDED 강화
                    if in_grace and change_rate >= 0.100:
                        momentum_multiplier = 0.3
                        momentum_phase = "EXTENDED"

                    rs_bonus = max(0.0, relative_strength * 60.0)
                    if is_bull_trend and relative_strength < -0.010:
                        rs_bonus -= 25.0  # 상승장 BTC 대비 역행 약세 알트코인 감점 (흡성대법 손절 방어)

                    # 거래대금의 로그 스케일과 수급 순위/배수를 결합 (주도주 반영 위해 30%까지 수용)
                    effective_rate = min(change_rate, 0.30)
                    base_score = ((effective_rate * 100.0) * momentum_multiplier * math.log10(max(1.0, acc_price_24h))) * val_scale_mult
                    score = base_score + rs_bonus + liquidity_rank_bonus
                    ticker_info["score"] = score
                    ticker_info["candidate_type"] = "MOMENTUM_BREAKOUT" if is_momentum_leader else "CONFIRMED"
                    # 주문 엔진과 대시보드가 같은 진입 단계로 판단하도록 후보 메타데이터에만 추가한다.
                    ticker_info["momentum_phase"] = (
                        momentum_phase
                        if (is_momentum_leader or (in_grace and change_rate >= 0.100))
                        else "CONFIRMED"
                    )
                    ticker_info["is_held"] = False
                    qualified_candidates.append(ticker_info)
                    continue

                # 초기 돌파 후보는 당일 상승률이 확인형 기준에 도달하기 전 구간만 별도로 감시한다.
                if (
                    self.enable_early_breakout
                    and eff_early_min_change_rate <= change_rate < eff_min_change_rate
                    and relative_strength >= StrategyPolicy.MOMENTUM_BREAKOUT_RS_MIN
                ):
                    # 상대강도와 거래대금은 이미 위에서 검증했으므로, 초입 변동과 유동성을 함께 점수화한다.
                    early_score = (change_rate * 100.0 * math.log10(max(1.0, acc_price_24h)) * val_scale_mult) + max(0.0, relative_strength * 80.0) + (liquidity_rank_bonus * 0.5)
                    ticker_info["score"] = early_score
                    ticker_info["candidate_type"] = "MOMENTUM_BREAKOUT"
                    ticker_info["momentum_phase"] = "EARLY"
                    ticker_info["is_held"] = False
                    early_breakout_candidates.append(ticker_info)
                    continue

                # 개미털기 역이용(SHAKEOUT_SWEEP) 후보: 당일 음봉(-5.0% ~ +0.5%) 중 저점 지지 후 반등 기미가 있는 종목 엄선
                # [안전 원칙]: 하락 진행 중인 칼날(신저가 갱신 등)은 원천 배제하고, 저점 대비 확실한 반등 탄력(+1.2% 이상)이 확인된 종목만 선별
                is_sweep_enabled = (
                    StrategyPolicy.is_shakeout_sweep_enabled()
                    if hasattr(StrategyPolicy, "is_shakeout_sweep_enabled")
                    else True
                )
                bounce_from_low = ((trade_price - low_price) / low_price) if low_price > 0 else 0.0
                drop_from_high = ((trade_price - high_price) / high_price) if high_price > 0 else 0.0

                if (
                    is_sweep_enabled
                    and -0.050 <= change_rate < eff_min_change_rate
                    and relative_strength >= -0.030
                    and acc_price_24h >= 3_000_000_000.0  # 거래대금 최소 30억 이상 (수급 없는 죽은 종목 배제)
                    and bounce_from_low >= 0.012          # 저점 대비 최소 +1.2% 이상 반등하여 바닥 지지 및 상승 기미 확인
                    and drop_from_high >= -0.150         # 당일 고점 대비 -15% 초과 폭락 칼날 종목 배제
                ):
                    # 저점 대비 반등 탄력(bounce_from_low)과 수급 순위를 반영하여 유망 역매수 후보 점수화
                    sweep_score = (
                        (math.log10(max(1.0, acc_price_24h)) * 10.0)
                        + (bounce_from_low * 500.0)
                        + max(0.0, (relative_strength + 0.030) * 50.0)
                        + (liquidity_rank_bonus * 0.5)
                    )
                    ticker_info["score"] = sweep_score
                    ticker_info["candidate_type"] = "SHAKEOUT_SWEEP"
                    ticker_info["momentum_phase"] = "SHAKEOUT_SWEEP"
                    ticker_info["is_held"] = False
                    ticker_info["bounce_from_low"] = bounce_from_low
                    shakeout_candidates.append(ticker_info)

            qualified_candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            early_breakout_candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            shakeout_candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)

            top_candidates = qualified_candidates[: max(top_count * 4, 20)]
            early_scan_limit = max(4, self.early_breakout_max_candidates * 3)
            top_candidates.extend(early_breakout_candidates[:early_scan_limit])
            top_candidates.extend(shakeout_candidates[:2])
            markets_to_check = [c["market"] for c in top_candidates if "market" in c]
            ob_map: dict[str, dict[str, Any]] = {}

            if hasattr(self.api, "get_orderbooks") and markets_to_check:
                try:
                    raw_obs = self.api.get_orderbooks(markets_to_check)
                    for ob in (raw_obs or []):
                        if isinstance(ob, dict) and "market" in ob:
                            ob_map[ob["market"]] = ob
                except Exception as exc:
                    logger.debug("호가창 일괄 조회 폴백: %s", exc)

            screened_by_spread: list[dict[str, Any]] = []
            for cand in top_candidates:
                m = cand["market"]
                try:
                    ob = ob_map.get(m)
                    if not ob:
                        time.sleep(0.05)
                        ob = self.api.get_orderbook(m)
                    units = ob.get("orderbook_units", []) if ob else []
                    if not units:
                        continue

                    top_ask = float(units[0].get("ask_price", 0.0))
                    top_bid = float(units[0].get("bid_price", 0.0))
                    if top_bid <= 0 or top_ask <= 0:
                        continue

                    spread = (top_ask - top_bid) / top_bid
                    if spread > self.max_spread_pct:
                        continue

                    # 1호가 비율(tick_size / price)이 과도한 저가 호가 종목은 1~2호가 밀림만으로 수수료+본전 마진을 잠식하므로 제외한다.
                    tick_ratio = calculate_tick_ratio(top_bid, ob)
                    if self.max_tick_ratio > 0 and tick_ratio > self.max_tick_ratio:
                        continue

                    top5_bid_krw = sum(float(u.get("bid_price", 0.0)) * float(u.get("bid_size", 0.0)) for u in units[:5])
                    if top5_bid_krw < 20_000_000.0:
                        continue

                    screened_by_spread.append(cand)
                    # 확인형과 초기 돌파형을 모두 검사해 한 유형이 다른 유형의 검사를 막지 않게 한다.
                    if len(screened_by_spread) >= (top_count * 2 + early_scan_limit):
                        break
                except Exception:
                    continue

            # 신규상장(NEW_LISTING) 자격 미충족 종목은 AI 랭킹·런타임 사이클 소모 전에 제외한다.
            screened_by_spread = self._filter_new_listing_ineligible_candidates(
                screened_by_spread, btc_regime,
            )

            # 초기 돌파(변동률 < eff_min_change_rate)는 별도 소수 슬롯으로 격리 관리하고,
            # 주도주 모멘텀(변동률 >= eff_min_change_rate)은 일반 확인형과 함께 종합 순위 풀에서 경쟁한다.
            screened_early_breakouts = [
                c for c in screened_by_spread
                if c.get("candidate_type") == "MOMENTUM_BREAKOUT" and c.get("change_rate", 0.0) < eff_min_change_rate
            ]
            qualified_candidates = [c for c in screened_by_spread if c not in screened_early_breakouts]

            # [2순위] 1차 스프레드 통과 후보들에 대해 Gemini AI 1회 배치 랭킹 적용
            active_analyzer = analyzer or getattr(self, "analyzer", None)
            if active_analyzer is not None and hasattr(active_analyzer, "rank_candidate_markets"):
                candidates_to_rank = [c for c in qualified_candidates if not c.get("is_held")]
                if len(candidates_to_rank) >= 2:
                    ai_rank_started_at = time.monotonic()
                    try:
                        ranked = active_analyzer.rank_candidate_markets(
                            candidates_to_rank,
                            btc_regime=btc_regime,
                            btc_change_rate=btc_change_rate,
                        )
                        if ranked:
                            qualified_candidates = ranked
                    except Exception as exc:
                        logger.debug("AI 스크리너 랭킹 예외 폴백: %s", exc)
                    finally:
                        ai_ranking_duration += max(0.0, time.monotonic() - ai_rank_started_at)

            # 알트코인 독립 매수: RISK_OFF 상태에서도 후보 종목 풀을 정상 발굴
            if len(qualified_candidates) < top_count:
                min_fb_trade_val = min(self.min_trade_value_krw, 1_000_000_000.0)
                fallback_tickers = [
                    t for t in all_tickers
                    if t.get("market", "") not in held_set
                    and t.get("market", "") not in EXCLUDED_STABLE_MARKETS
                    and t.get("market", "") not in EXCLUDED_MAJOR_SCALPING_MARKETS
                    and t.get("market", "") not in excluded_manual
                    and t.get("market", "").replace("KRW-", "") not in excluded_manual
                    and _safe_float(t.get("trade_price")) >= StrategyPolicy.MIN_ASSET_PRICE_KRW
                    and _safe_float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0))) >= min_fb_trade_val
                ]

                fallback_tickers.sort(
                    key=lambda x: _safe_float(x.get("acc_trade_price_24h", x.get("acc_trade_value_24h", 0.0))), reverse=True
                )
                fb_candidates_to_fetch = [
                    ft.get("market", "") for ft in fallback_tickers[:10]
                    if ft.get("market", "") and not any(c["market"] == ft.get("market", "") for c in qualified_candidates)
                ]
                fb_ob_map: dict[str, dict[str, Any]] = {}
                if hasattr(self.api, "get_orderbooks") and fb_candidates_to_fetch:
                    try:
                        raw_fb_obs = self.api.get_orderbooks(fb_candidates_to_fetch)
                        for ob in (raw_fb_obs or []):
                            if isinstance(ob, dict) and "market" in ob:
                                fb_ob_map[ob["market"]] = ob
                    except Exception:
                        pass

                for ft in fallback_tickers:
                    if len(qualified_candidates) >= top_count:
                        break
                    m = ft.get("market", "")
                    if any(c["market"] == m for c in qualified_candidates):
                        continue

                    try:
                        ob = fb_ob_map.get(m)
                        if not ob:
                            time.sleep(0.05)
                            ob = self.api.get_orderbook(m)
                        units = ob.get("orderbook_units", []) if ob else []
                        if not units:
                            continue
                        top_ask = float(units[0].get("ask_price", 0.0))
                        top_bid = float(units[0].get("bid_price", 0.0))
                        if top_bid <= 0 or top_ask <= 0:
                            continue
                        if (top_ask - top_bid) / top_bid > self.max_spread_pct:
                            continue
                        top5_bid_krw = sum(float(u.get("bid_price", 0.0)) * float(u.get("bid_size", 0.0)) for u in units[:5])
                        if top5_bid_krw < 20_000_000.0:
                            continue
                    except Exception:
                        continue

                    qualified_candidates.append({
                        "market": m,
                        "trade_price": _safe_float(ft.get("trade_price")),
                        "change_rate": _safe_float(ft.get("signed_change_rate", ft.get("change_rate"))),
                        "acc_trade_price_24h": _safe_float(ft.get("acc_trade_price_24h", ft.get("acc_trade_value_24h", 0.0))),
                        "relative_strength": _safe_float(ft.get("signed_change_rate", ft.get("change_rate"))) - btc_change_rate,
                        "candidate_type": "CONFIRMED_FALLBACK",
                        "is_held": False,
                    })

            qualified_candidates = self._filter_new_listing_ineligible_candidates(
                qualified_candidates, btc_regime,
            )

            final_selection: list[dict[str, Any]] = []
            selected_markets_set: set[str] = set()

            for hc in held_candidates:
                final_selection.append(hc)
                selected_markets_set.add(hc["market"])

            for qc in qualified_candidates:
                if len(final_selection) >= (len(held_candidates) + top_count):
                    break
                if qc["market"] not in selected_markets_set:
                    final_selection.append(qc)
                    selected_markets_set.add(qc["market"])

            # 초기 돌파형은 확인형 후보와 별도의 소수 슬롯만 사용한다.
            for ec in screened_early_breakouts[:self.early_breakout_max_candidates]:
                if ec["market"] not in selected_markets_set:
                    final_selection.append(ec)
                    selected_markets_set.add(ec["market"])

            logger.info("========== [실시간 핫스팟 코인 스크리닝 결과] ==========")
            for rank, item in enumerate(final_selection, 1):
                if item.get("is_held"):
                    held_tag = " [🔒보유중 포지션]"
                elif item.get("candidate_type") == "MOMENTUM_BREAKOUT":
                    held_tag = " [⚡모멘텀 돌파 후보]"
                else:
                    held_tag = " [🔥신규 급등 포착]"
                trade_b_krw = item.get("acc_trade_price_24h", 0.0) / 100_000_000.0
                rs_info = f" | RS: {item.get('relative_strength', 0.0)*100:+.2f}%" if "relative_strength" in item else ""
                logger.info(
                    f"#{rank} {item['market']}{held_tag} | 현재가: {item['trade_price']:,.2f}원 | 당일변동: {item['change_rate']*100:+.2f}%{rs_info} | 24h거래대금: {trade_b_krw:,.0f}억 원"
                )

            total_duration = max(0.0, time.monotonic() - scan_started_at)
            candidate_scan = max(0.0, total_duration - ai_ranking_duration)
            self.last_scan_metrics = {
                "candidate_scan": candidate_scan,
                "ai_ranking": ai_ranking_duration,
            }

            return final_selection

        except (requests.exceptions.RequestException, KeyError, ValueError, IndexError) as e:
            logger.error(f"마켓 스크리닝 중 오류 발생: {e}")
            total_duration = max(0.0, time.monotonic() - scan_started_at)
            candidate_scan = max(0.0, total_duration - ai_ranking_duration)
            self.last_scan_metrics = {
                "candidate_scan": candidate_scan,
                "ai_ranking": ai_ranking_duration,
            }
            fallback = [{"market": m} for m in (held_markets or ["KRW-BTC"])]
            return fallback

    def scan_swing_markets(
        self,
        top_count: int = 2,
        held_markets: list[str] | None = None,
        btc_regime: str = "NORMAL",
        ticker_seed: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        중기/추세추종 스윙(SWING) 유망 종목 스크리닝 (Dual-Track)
        - 대형 메이저 코인(BTC/ETH/SOL/XRP) 우선 선별
        - 24시간 거래대금 300억 원 이상 최상위 우량 코인 중 유동성과 추세가 안정적인 종목
        - CRASH 레짐에서는 신규 스윙 진입 차단 (Fail-Closed)
        """
        held_set: set[str] = {m.upper() for m in (held_markets or [])}
        regime_upper = (btc_regime or "NORMAL").upper()
        if regime_upper in ("CRASH", "BEAR_VOLATILE"):
            logger.info("⚠️ BTC CRASH 레짐으로 인해 스윙 신규 스캔 중단")
            return []
        ex_scope = str(self._exchange_name() or "upbit").lower()
        shock_raw = StrategyPolicy.is_macro_shock_active(ex_scope)
        is_macro_shock = bool(shock_raw[0]) if isinstance(shock_raw, (tuple, list)) else bool(shock_raw)
        if regime_upper == "RISK_OFF" and is_macro_shock:
            logger.info("⚠️ BTC 매크로 쇼크 쿨다운 중으로 인해 RISK_OFF 유연형 스윙 스캔 중단")
            return []

        try:
            try:
                all_markets_data = self.api.get_all_markets(is_details=True)
            except TypeError:
                all_markets_data = self.api.get_all_markets()

            krw_markets = [
                m for m in all_markets_data
                if isinstance(m, dict)
                and m.get("market", "").startswith("KRW-")
                and not (isinstance(m.get("market_event"), dict) and m.get("market_event", {}).get("warning") is True)
                and m.get("market_warning") not in ("CAUTION", "WARNING")
            ]
            krw_market_codes = [m["market"] for m in krw_markets if "market" in m]
            if not krw_market_codes:
                return []

            if ticker_seed:
                all_tickers = list(ticker_seed)
            else:
                chunk_size = 50
                all_tickers: list[dict[str, Any]] = []
                get_tickers_fn = getattr(self.api, "get_tickers", None)
                if callable(get_tickers_fn):
                    for i in range(0, len(krw_market_codes), chunk_size):
                        chunk = krw_market_codes[i : i + chunk_size]
                        tickers_chunk = get_tickers_fn(chunk)
                        all_tickers.extend(tickers_chunk)
                elif callable(getattr(self.api, "get_ticker", None)):
                    ticker_res = self.api.get_ticker(krw_market_codes)
                    if isinstance(ticker_res, list):
                        all_tickers.extend(ticker_res)
                    elif isinstance(ticker_res, dict):
                        all_tickers.append(ticker_res)

            if not all_tickers:
                return []
            # 추가 API 호출 없이 다음 사이클 시장 폭(Breadth) 계산이 재사용하도록 보관한다.
            self.last_scan_tickers = list(all_tickers)

            btc_ticker = next((t for t in all_tickers if t.get("market") == "KRW-BTC"), None)
            btc_change_rate = _safe_float(btc_ticker.get("signed_change_rate", btc_ticker.get("change_rate", 0.0))) if btc_ticker else 0.0
            btc_candles_4h, btc_4h_status = self._load_four_hour_history("KRW-BTC")
            if btc_4h_status != "AVAILABLE":
                btc_candles_4h = []

            swing_candidates: list[dict[str, Any]] = []
            excluded_manual = get_excluded_manual_holdings()

            # 스윙 최소 거래대금 (기본 100억 원: 알트 강세장 후보 고갈 방지)
            min_swing_trade_val = StrategyPolicy.SWING_MIN_TRADE_VALUE_KRW
            min_risk_off_rs_ratio = StrategyPolicy.SWING_RISK_OFF_MIN_RS_PCT / 100.0

            for t in all_tickers:
                market = t.get("market", "")
                trade_price = _safe_float(t.get("trade_price"))
                change_rate = _safe_float(t.get("signed_change_rate", t.get("change_rate")))
                acc_price_24h = _safe_float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0)))
                relative_strength = change_rate - btc_change_rate

                if not market or trade_price <= 0:
                    continue
                if market in EXCLUDED_STABLE_MARKETS or market in excluded_manual or market.replace("KRW-", "") in excluded_manual:
                    continue
                if market in held_set:
                    continue
                # RISK_OFF 유연형 스윙: BTC 대비 독자 강세(RS >= +1.5%)와 양봉 상승세가 확인된 주도주만 선별
                if regime_upper == "RISK_OFF" and (relative_strength < min_risk_off_rs_ratio or change_rate <= 0.0):
                    continue
                # 당일 이미 급등한 고점권 상투 추격 방지
                swing_max_change_rate = getattr(StrategyPolicy, "SWING_MAX_CHANGE_RATE", 0.15)
                if swing_max_change_rate > 0 and change_rate > swing_max_change_rate:
                    continue

                is_major = market in EXCLUDED_MAJOR_SCALPING_MARKETS
                # 메이저는 거래대금 조건 완화(50억 이상), 일반 알트는 100억 이상
                if is_major and acc_price_24h < 5_000_000_000.0:
                    continue
                elif not is_major and acc_price_24h < min_swing_trade_val:
                    continue

                # 4시간봉 확정봉 지지선 사전 검증 (미확보·조회 실패 시 Fail-Closed로 상위 슬롯 점유 방지)
                candles_4h, four_hour_status = self._load_four_hour_history(market)
                if four_hour_status != "AVAILABLE" or not candles_4h:
                    logger.debug("[%s] 스윙 4H 확정봉 미확보(%s)로 후보 제외", market, four_hour_status)
                    continue
                is_swing_ok, _ = evaluate_swing_trend_entry(candles_4h, trade_price)
                if not is_swing_ok:
                    continue

                # 업비트 09:00 KST 리셋 편향을 완화하기 위해 이미 조회한 4H 캔들로 롤링 24H/72H BTC RS를 산출해 랭킹에 반영한다.
                # 기존 당일 relative_strength 계약 및 RISK_OFF 사전 필터는 보존하고 롤링 RS가 유효할 때 50:50으로 블렌딩한다.
                rolling_rs_info = calculate_rolling_relative_strength(
                    candles_4h=candles_4h,
                    btc_candles_4h=btc_candles_4h,
                    fallback_rs=relative_strength,
                )
                rolling_comp_rs = float(rolling_rs_info["composite_rs"])
                blended_rs = (
                    (0.5 * relative_strength) + (0.5 * rolling_comp_rs)
                    if rolling_rs_info["source"] != "FALLBACK"
                    else relative_strength
                )

                # 스윙 점수 산출: 메이저 소폭 가산점(15점) + 거래대금 로그 점수 + 블렌딩 RS 보너스
                major_bonus = StrategyPolicy.SWING_MAJOR_SCORE_BONUS if is_major else 0.0
                rs_bonus = max(-10.0, min(30.0, blended_rs * 100.0))
                score = major_bonus + (math.log10(max(1.0, acc_price_24h)) * 5.0) + rs_bonus

                swing_candidates.append({
                    "market": market,
                    "trade_price": trade_price,
                    "change_rate": change_rate,
                    "acc_trade_price_24h": acc_price_24h,
                    "relative_strength": relative_strength,
                    "rolling_rs_24h": rolling_rs_info["rs_24h"],
                    "rolling_rs_72h": rolling_rs_info["rs_72h"],
                    "rolling_rs_composite": rolling_comp_rs,
                    "score": score,
                    "candidate_type": "SWING",
                    "strategy_mode": "SWING",
                    "is_held": False,
                })

            swing_candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            swing_candidates = self._filter_new_listing_ineligible_candidates(
                swing_candidates, btc_regime,
            )

            # 호가 스프레드·틱 비율·상위 5호가 유동성 필터 (일반 스크리너와 동일 품질 기준 적용)
            markets_to_check = [c["market"] for c in swing_candidates[: max(top_count * 3, 10)] if "market" in c]
            ob_map: dict[str, dict[str, Any]] = {}
            if hasattr(self.api, "get_orderbooks") and markets_to_check:
                try:
                    raw_obs = self.api.get_orderbooks(markets_to_check)
                    for ob in (raw_obs or []):
                        if isinstance(ob, dict) and "market" in ob:
                            ob_map[ob["market"]] = ob
                except Exception as exc:
                    logger.debug("스윙 호가창 일괄 조회 폴백: %s", exc)

            screened_swing: list[dict[str, Any]] = []
            for cand in swing_candidates[: max(top_count * 3, 10)]:
                m = cand["market"]
                try:
                    ob = ob_map.get(m)
                    if not ob:
                        time.sleep(0.05)
                        ob = self.api.get_orderbook(m)
                    units = ob.get("orderbook_units", []) if isinstance(ob, dict) else []
                    if not units:
                        continue
                    top_ask = float(units[0].get("ask_price", 0.0) or 0.0)
                    top_bid = float(units[0].get("bid_price", 0.0) or 0.0)
                    if top_bid <= 0 or top_ask <= 0:
                        continue
                    spread = (top_ask - top_bid) / top_bid
                    if spread > self.max_spread_pct:
                        continue
                    tick_ratio = calculate_tick_ratio(top_bid, ob)
                    if self.max_tick_ratio > 0 and tick_ratio > self.max_tick_ratio:
                        continue
                    top5_bid_krw = sum(
                        float(u.get("bid_price", 0.0) or 0.0) * float(u.get("bid_size", 0.0) or 0.0)
                        for u in units[:5]
                    )
                    if top5_bid_krw < 20_000_000.0:
                        continue
                    screened_swing.append(cand)
                    if len(screened_swing) >= top_count:
                        break
                except Exception:
                    continue
            return screened_swing[:top_count]

        except Exception as e:
            logger.error(f"스윙 마켓 스크리닝 중 오류: {e}")
            return []

    def scan_mean_reversion_markets(
        self,
        top_count: int = 4,
        held_markets: list[str] | None = None,
        btc_regime: str = "RISK_OFF",
        ticker_seed: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        거시 하락장(MACRO_BEAR/MACRO_UNKNOWN) 전용 1H 과매도 평균회귀(MEAN_REVERSION) 후보 스크리닝.
        - BTC CRASH 또는 매크로 쇼크 중에는 신규 후보를 반환하지 않는다 (Fail-Closed).
        - 스윙 스크리너와 달리 하락/과매도 종목을 우선 정렬하되, -25% 초과 상폐급 폭락 칼날과
          유의/경고/스테이블/수동 보호/호가·유동성 미달 종목은 제외한다.
        """
        held_set: set[str] = {m.upper() for m in (held_markets or [])}
        regime_upper = (btc_regime or "RISK_OFF").upper()
        if regime_upper in ("CRASH", "BEAR_VOLATILE"):
            logger.info("⚠️ BTC CRASH 레짐으로 인해 평균회귀 신규 스캔 중단")
            return []
        ex_scope = str(self._exchange_name() or "upbit").lower()
        shock_raw = StrategyPolicy.is_macro_shock_active(ex_scope)
        is_macro_shock = bool(shock_raw[0]) if isinstance(shock_raw, (tuple, list)) else bool(shock_raw)
        if is_macro_shock:
            logger.info("⚠️ BTC 매크로 쇼크 쿨다운 중으로 인해 평균회귀 신규 스캔 중단")
            return []

        try:
            try:
                all_markets_data = self.api.get_all_markets(is_details=True)
            except TypeError:
                all_markets_data = self.api.get_all_markets()

            krw_markets = [
                m for m in all_markets_data
                if isinstance(m, dict)
                and m.get("market", "").startswith("KRW-")
                and not (isinstance(m.get("market_event"), dict) and m.get("market_event", {}).get("warning") is True)
                and m.get("market_warning") not in ("CAUTION", "WARNING")
            ]
            krw_market_codes = [m["market"] for m in krw_markets if "market" in m]
            if not krw_market_codes:
                return []

            if ticker_seed:
                all_tickers = list(ticker_seed)
            else:
                chunk_size = 50
                all_tickers: list[dict[str, Any]] = []
                get_tickers_fn = getattr(self.api, "get_tickers", None)
                if callable(get_tickers_fn):
                    for i in range(0, len(krw_market_codes), chunk_size):
                        chunk = krw_market_codes[i : i + chunk_size]
                        all_tickers.extend(get_tickers_fn(chunk))
                elif callable(getattr(self.api, "get_ticker", None)):
                    ticker_res = self.api.get_ticker(krw_market_codes)
                    if isinstance(ticker_res, list):
                        all_tickers.extend(ticker_res)
                    elif isinstance(ticker_res, dict):
                        all_tickers.append(ticker_res)
            if not all_tickers:
                return []
            # 추가 API 호출 없이 다음 사이클 시장 폭(Breadth) 계산이 재사용하도록 보관한다.
            self.last_scan_tickers = list(all_tickers)

            btc_ticker = next((t for t in all_tickers if t.get("market") == "KRW-BTC"), None)
            btc_change_rate = _safe_float(btc_ticker.get("signed_change_rate", btc_ticker.get("change_rate", 0.0))) if btc_ticker else 0.0
            btc_candles_4h, btc_4h_status = self._load_four_hour_history("KRW-BTC")
            if btc_4h_status != "AVAILABLE":
                btc_candles_4h = []
            excluded_manual = get_excluded_manual_holdings()
            min_alt_val = StrategyPolicy.SWING_MIN_TRADE_VALUE_KRW

            mr_candidates: list[dict[str, Any]] = []
            for t in all_tickers:
                market = t.get("market", "")
                trade_price = _safe_float(t.get("trade_price"))
                change_rate = _safe_float(t.get("signed_change_rate", t.get("change_rate")))
                acc_price_24h = _safe_float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0)))
                if not market or trade_price <= 0:
                    continue
                if market in EXCLUDED_STABLE_MARKETS or market in excluded_manual or market.replace("KRW-", "") in excluded_manual:
                    continue
                if market in held_set:
                    continue
                is_major = market in EXCLUDED_MAJOR_SCALPING_MARKETS
                if (not StrategyPolicy.MR_ALLOW_MAJORS) and is_major:
                    continue
                # 급락 칼날(-25% 미만)과 상승 과열(+2% 초과) 종목 제외
                if change_rate < -0.25 or change_rate > 0.02:
                    continue
                if is_major and acc_price_24h < 5_000_000_000.0:
                    continue
                if (not is_major) and acc_price_24h < min_alt_val:
                    continue

                # 하락폭(과매도 가능성)을 주 지표로 삼고, 메이저/거래대금 가산점은 동률·근소 차이 보정 수준으로만 제한한다.
                major_bonus = 1.0 if is_major else 0.0
                dip_score = max(0.0, (-change_rate) * 100.0)
                score = major_bonus + dip_score + (math.log10(max(1.0, acc_price_24h)) * 0.5)
                mr_candidates.append({
                    "market": market,
                    "trade_price": trade_price,
                    "change_rate": change_rate,
                    "acc_trade_price_24h": acc_price_24h,
                    "relative_strength": change_rate - btc_change_rate,
                    "score": score,
                    "is_major": is_major,
                    "candidate_type": "MEAN_REVERSION",
                    "strategy_mode": "MEAN_REVERSION",
                    "is_held": False,
                })

            mr_candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            markets_to_check = [c["market"] for c in mr_candidates[: max(top_count * 3, 12)] if "market" in c]
            ob_map: dict[str, dict[str, Any]] = {}
            if hasattr(self.api, "get_orderbooks") and markets_to_check:
                try:
                    raw_obs = self.api.get_orderbooks(markets_to_check)
                    for ob in (raw_obs or []):
                        if isinstance(ob, dict) and "market" in ob:
                            ob_map[ob["market"]] = ob
                except Exception as exc:
                    logger.debug("평균회귀 호가창 일괄 조회 폴백: %s", exc)

            screened_mr: list[dict[str, Any]] = []
            for cand in mr_candidates[: max(top_count * 3, 12)]:
                m = cand["market"]
                try:
                    ob = ob_map.get(m)
                    if not ob:
                        time.sleep(0.05)
                        ob = self.api.get_orderbook(m)
                    units = ob.get("orderbook_units", []) if isinstance(ob, dict) else []
                    if not units:
                        continue
                    top_ask = float(units[0].get("ask_price", 0.0) or 0.0)
                    top_bid = float(units[0].get("bid_price", 0.0) or 0.0)
                    if top_bid <= 0 or top_ask <= 0:
                        continue
                    if (top_ask - top_bid) / top_bid > self.max_spread_pct:
                        continue
                    tick_ratio = calculate_tick_ratio(top_bid, ob)
                    if self.max_tick_ratio > 0 and tick_ratio > self.max_tick_ratio:
                        continue
                    top5_bid_krw = sum(
                        float(u.get("bid_price", 0.0) or 0.0) * float(u.get("bid_size", 0.0) or 0.0)
                        for u in units[:5]
                    )
                    if top5_bid_krw < 20_000_000.0:
                        continue
                    screened_mr.append(cand)
                    if len(screened_mr) >= top_count:
                        break
                except Exception:
                    continue
            selected = screened_mr[:top_count]
            major_pool = sum(1 for c in mr_candidates if c.get("is_major"))
            alt_pool = len(mr_candidates) - major_pool
            if selected:
                summary = ", ".join(
                    f"{c['market']}({c['change_rate'] * 100:+.1f}%)"
                    for c in selected
                )
                logger.info(
                    "🔎 [평균회귀 스캔 완료] 1차 과매도 풀=%d개 (알트=%d, 메이저=%d) ➜ 호가·유동성 통과=%d/%d개: %s",
                    len(mr_candidates),
                    alt_pool,
                    major_pool,
                    len(selected),
                    top_count,
                    summary,
                )
            else:
                logger.info(
                    "🔎 [평균회귀 스캔 완료] 1차 과매도 풀=%d개 (알트=%d, 메이저=%d) ➜ 통과 후보 없음",
                    len(mr_candidates),
                    alt_pool,
                    major_pool,
                )
            return selected
        except Exception as exc:
            logger.error("평균회귀 마켓 스크리닝 중 오류: %s", exc)
            return []

    def scan_bear_rs_alt_observe_markets(
        self,
        top_count: int = 3,
        held_markets: list[str] | None = None,
        excluded_markets: set[str] | frozenset[str] | None = None,
        btc_regime: str = "RISK_OFF",
        ticker_seed: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        거시 하락장(MACRO_BEAR/MACRO_UNKNOWN) 알트 RS 주도주 관찰 전용(Shadow) 후보 스크리닝.
        - BTC CRASH 또는 매크로 쇼크 중에는 빈 리스트를 반환한다 (Fail-Closed).
        - 메이저 3종(RECOVERY_OBSERVE 대상), 스테이블, 유의/경고, 보유, 수동 보호, 기유입 제외 종목을 배제한다.
        - ticker_seed가 제공되면 추가 전종목 티커 REST 호출 없이 재사용한다.
        - 실주문·AI 분석 경로에는 절대 사용되지 않는 BEAR_RS_ALT_OBSERVE 마커만 반환한다.
        """
        cap = max(0, int(top_count or 0))
        if cap <= 0:
            return []
        regime_upper = str(btc_regime or "RISK_OFF").upper()
        if regime_upper in ("CRASH", "BEAR_VOLATILE"):
            return []
        ex_scope = str(self._exchange_name() or "upbit").lower()
        shock_raw = StrategyPolicy.is_macro_shock_active(ex_scope)
        is_macro_shock = bool(shock_raw[0]) if isinstance(shock_raw, (tuple, list)) else bool(shock_raw)
        if is_macro_shock:
            return []

        held_set = {str(m).upper() for m in (held_markets or []) if m}
        excluded_set = {str(m).upper() for m in (excluded_markets or set()) if m}
        excluded_manual = get_excluded_manual_holdings()

        try:
            warning_markets: set[str] = set()
            all_markets_data = []
            try:
                all_markets_data = self.api.get_all_markets(is_details=True)
            except TypeError:
                all_markets_data = self.api.get_all_markets()

            krw_market_codes: list[str] = []
            for m in (all_markets_data or []):
                if not isinstance(m, dict):
                    continue
                code = str(m.get("market", "")).upper()
                if not code.startswith("KRW-"):
                    continue
                is_warning = (
                    (isinstance(m.get("market_event"), dict) and m.get("market_event", {}).get("warning") is True)
                    or m.get("market_warning") in ("CAUTION", "WARNING")
                )
                if is_warning:
                    warning_markets.add(code)
                    continue
                krw_market_codes.append(code)

            if ticker_seed:
                all_tickers = [t for t in ticker_seed if isinstance(t, dict)]
            else:
                if not krw_market_codes:
                    return []
                chunk_size = 50
                all_tickers = []
                get_tickers_fn = getattr(self.api, "get_tickers", None)
                if callable(get_tickers_fn):
                    for i in range(0, len(krw_market_codes), chunk_size):
                        chunk = krw_market_codes[i : i + chunk_size]
                        all_tickers.extend(get_tickers_fn(chunk) or [])
                elif callable(getattr(self.api, "get_ticker", None)):
                    ticker_res = self.api.get_ticker(krw_market_codes)
                    if isinstance(ticker_res, list):
                        all_tickers.extend(ticker_res)
                    elif isinstance(ticker_res, dict):
                        all_tickers.append(ticker_res)
                if all_tickers:
                    self.last_scan_tickers = list(all_tickers)

            if not all_tickers:
                return []

            btc_ticker = next((t for t in all_tickers if str(t.get("market", "")).upper() == "KRW-BTC"), None)
            btc_change_rate = (
                _safe_float(btc_ticker.get("signed_change_rate", btc_ticker.get("change_rate", 0.0)))
                if btc_ticker
                else 0.0
            )
            min_rs_ratio = StrategyPolicy.MACRO_BEAR_RS_ALT_MIN_RS_PCT / 100.0
            min_chg = StrategyPolicy.MACRO_BEAR_RS_ALT_MIN_CHANGE_RATE
            max_chg = StrategyPolicy.MACRO_BEAR_RS_ALT_MAX_CHANGE_RATE
            min_val = StrategyPolicy.MACRO_BEAR_RS_ALT_MIN_TRADE_VALUE_KRW

            candidates: list[dict[str, Any]] = []
            for t in all_tickers:
                market = str(t.get("market", "")).upper()
                if not market.startswith("KRW-"):
                    continue
                if market in warning_markets:
                    continue
                if (
                    market in EXCLUDED_STABLE_MARKETS
                    or market in EXCLUDED_MAJOR_SCALPING_MARKETS
                    or market in held_set
                    or market in excluded_set
                    or market in excluded_manual
                    or market.replace("KRW-", "") in excluded_manual
                ):
                    continue
                trade_price = _safe_float(t.get("trade_price"))
                change_rate = _safe_float(t.get("signed_change_rate", t.get("change_rate")))
                acc_price_24h = _safe_float(t.get("acc_trade_price_24h", t.get("acc_trade_value_24h", 0.0)))
                if trade_price <= 0 or acc_price_24h < min_val:
                    continue
                if change_rate < min_chg or change_rate > max_chg:
                    continue
                relative_strength = change_rate - btc_change_rate
                if relative_strength < min_rs_ratio:
                    continue

                rs_score = (relative_strength * 100.0) + (math.log10(max(1.0, acc_price_24h)) * 2.0)
                candidates.append({
                    "market": market,
                    "trade_price": trade_price,
                    "change_rate": change_rate,
                    "acc_trade_price_24h": acc_price_24h,
                    "relative_strength": relative_strength,
                    "score": rs_score,
                    "is_major": False,
                    "candidate_type": "BEAR_RS_ALT_OBSERVE",
                    "strategy_mode": "BEAR_RS_ALT_OBSERVE",
                    "is_held": False,
                })

            candidates.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            selected = candidates[:cap]
            if selected:
                summary = ", ".join(
                    f"{c['market']}(chg {c['change_rate'] * 100:+.1f}%, RS {c['relative_strength'] * 100:+.1f}%)"
                    for c in selected
                )
                logger.info(
                    "🧪 [알트 RS 관찰 스캔] 후보 풀=%d개 ➜ 상위 %d/%d개: %s",
                    len(candidates),
                    len(selected),
                    cap,
                    summary,
                )
            return selected
        except Exception as exc:
            logger.debug("알트 RS 주도주 관찰 스크리닝 예외(무시): %s", exc)
            return []

