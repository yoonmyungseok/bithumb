import datetime
import logging
import math
import os
import threading
import time
from typing import Any

import requests

from db_manager import get_db_manager, get_exchange_db_path
from market_policy import get_excluded_markets
from state_store import load_json_with_backup_recovery, write_json_atomically
from strategy_engine import StrategyPolicy, is_major_market

logger = logging.getLogger(__name__)


def get_kst_now() -> datetime.datetime:
    """한국 표준시(KST) 현재 datetime 반환"""
    kst = datetime.timezone(datetime.timedelta(hours=9))
    return datetime.datetime.now(kst)


def get_kst_now_str() -> str:
    """한국 표준시(KST) 포맷팅 문자열 반환"""
    return get_kst_now().strftime("%Y-%m-%d %H:%M:%S")


_FNG_CACHE: dict[str, Any] = {}
_FNG_CACHE_TS: float = 0.0


def get_fear_and_greed_index(ttl_seconds: float = 600.0) -> dict[str, Any]:
    """글로벌 가상자산 크립토 공포 & 탐욕 지수 실시간 조회 (10분 캐싱으로 대시보드 지연 및 Rate Limit 방지)"""
    global _FNG_CACHE, _FNG_CACHE_TS
    now = time.time()
    if _FNG_CACHE and (now - _FNG_CACHE_TS < ttl_seconds):
        return _FNG_CACHE

    try:
        res = requests.get("https://api.alternative.me/fng/?limit=1", timeout=3)
        if res.status_code == 200:
            data = res.json().get("data", [{}])[0]
            val = int(data.get("value", 50))
            classification = data.get("value_classification", "Neutral")

            korean_map = {
                "Extreme Fear": "😱 극단적 공포 (투매/바닥권)",
                "Fear": "😨 공포 (보수적 접근)",
                "Neutral": "😐 중립 (균형)",
                "Greed": "🤑 탐욕 (상승 모멘텀)",
                "Extreme Greed": "🚀 극단적 탐욕 (과열/익절권)",
            }
            desc = korean_map.get(classification, classification)
            result = {
                "value": val,
                "classification": classification,
                "desc": f"{val}점 ({desc})",
                "is_extreme_fear": val <= 25,
                "is_extreme_greed": val >= 75,
            }
            _FNG_CACHE = result
            _FNG_CACHE_TS = now
            return result
    except (requests.exceptions.RequestException, KeyError, ValueError):
        pass

    if _FNG_CACHE:
        return _FNG_CACHE

    return {
        "value": 50,
        "classification": "Neutral",
        "desc": "50점 (중립)",
        "is_extreme_fear": False,
        "is_extreme_greed": False,
    }


def get_excluded_manual_holdings() -> set[str]:
    """
    수동 매매 전용으로 봇의 자동 매매 및 자산 평가에서 완전히 격리할 종목/화폐 집합 반환
    - KRW-HOLO, HOLO는 어떠한 경우에도 자동매매/자산평가 대상에서 엄격히 제외
    """
    return get_excluded_markets()


def filter_small_manual_holdings(
    balances: dict[str, dict[str, float]], order_journal: Any, trailing_tracker: Any = None,
) -> dict[str, dict[str, float]]:
    """확인 가능한 수동 소액 잔고만 시세 평가 대상에서 제외한다."""
    if order_journal is None:
        # 소유 여부를 확인할 저널이 없으면 봇 포지션 보호를 우선한다.
        return dict(balances)
    from position_guard import is_bot_managed_position

    filtered = {}
    for currency, info in balances.items():
        if currency in ("KRW", "P") or not isinstance(info, dict):
            filtered[currency] = info
            continue
        try:
            volume = float(info.get("balance", 0.0) or 0.0) + float(info.get("locked", 0.0) or 0.0)
            avg = float(info.get("avg_buy_price", 0.0) or 0.0)
            cost = volume * avg
            small = math.isfinite(volume) and math.isfinite(avg) and math.isfinite(cost) and volume > 0 and avg > 0 and cost < StrategyPolicy.MIN_ORDER_KRW
            if small and not is_bot_managed_position(order_journal, trailing_tracker, f"KRW-{currency}"):
                continue
        except (TypeError, ValueError, OverflowError):
            # 판정 불가능한 잔고는 시세 확인 및 fail-closed 대상에 남긴다.
            pass
        filtered[currency] = info
    return filtered


def _fetch_held_prices(balances: dict[str, dict[str, float]], exchange_api: Any) -> dict[str, float]:
    """보유 코인 마켓 가격을 일괄 조회해 market -> trade_price 맵 반환"""
    excluded = get_excluded_manual_holdings()
    markets: list[str] = []
    for cur, info in balances.items():
        if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
            continue
        vol = info.get("balance", 0.0) + info.get("locked", 0.0)
        if vol > 0:
            markets.append(f"KRW-{cur}")

    if not markets:
        return {}

    price_map: dict[str, float] = {}
    get_tickers_fn = getattr(exchange_api, "get_tickers", None)
    if callable(get_tickers_fn):
        try:
            tickers = get_tickers_fn(markets)
            for ticker in tickers:
                if isinstance(ticker, dict):
                    market = ticker.get("market")
                    if isinstance(market, str):
                        price_map[market] = float(ticker.get("trade_price", 0.0) or 0.0)
        except (requests.exceptions.RequestException, KeyError, ValueError, TypeError):
            logger.debug("보유 종목 일괄 시세 조회 예외 무시")
    else:
        for market in markets:
            try:
                price = float(exchange_api.get_current_price(market) or 0.0)
                if price > 0:
                    price_map[market] = price
            except (requests.exceptions.RequestException, KeyError, ValueError, TypeError):
                logger.debug(f"{market} 보유 시세 단건 조회 예외 무시")
    return price_map


def calculate_total_equity(
    balances: dict[str, dict[str, float]],
    exchange: Any,
    price_map: dict[str, float] | None = None,
    order_journal: Any = None,
    trailing_tracker: Any = None,
) -> float:
    """원화 잔고 및 보유 코인 평가금액을 합산하여 총 평가 자산 계산 (수동 격리 종목 완전 배제).

    order_journal 또는 trailing_tracker가 주어지면 봇이 관리하는 포지션만 합산하고
    모든 수동 매수 코인을 제외한다.
    """
    krw_balance = balances.get("KRW", {}).get("balance", 0.0) + balances.get("KRW", {}).get("locked", 0.0)
    total_coin_val = 0.0
    excluded = get_excluded_manual_holdings()
    if price_map is None:
        price_map = _fetch_held_prices(balances, exchange)

    is_bot_managed_fn = None
    if order_journal is not None or trailing_tracker is not None:
        from position_guard import is_bot_managed_position
        is_bot_managed_fn = is_bot_managed_position

    for cur, info in balances.items():
        if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
            continue
        vol = info.get("balance", 0.0) + info.get("locked", 0.0)
        if vol > 0:
            market = f"KRW-{cur}"
            if is_bot_managed_fn is not None and not is_bot_managed_fn(order_journal, trailing_tracker, market):
                continue
            price = price_map.get(market, 0.0)
            if price > 0:
                total_coin_val += vol * price

    return krw_balance + total_coin_val


def get_held_markets(
    balances: dict[str, dict[str, float]],
    exchange: Any,
    min_val_krw: float = 4000.0,
    price_map: dict[str, float] | None = None,
    order_journal: Any = None,
    trailing_tracker: Any = None,
) -> list[str]:
    """현재 의미 있게 보유 중인(4,000원 이상) 마켓 코드 목록 반환 (수동 격리 종목 완전 배제)"""
    held = []
    excluded = get_excluded_manual_holdings()
    if price_map is None:
        price_map = _fetch_held_prices(balances, exchange)
    
    # 봇 관리 종목 판별기 지연 임포트
    is_bot_managed_fn = None
    if order_journal is not None or trailing_tracker is not None:
        try:
            from position_guard import is_bot_managed_position
            is_bot_managed_fn = is_bot_managed_position
        except Exception:
            is_bot_managed_fn = None

    for cur, info in balances.items():
        if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
            continue
        total_vol = info.get("balance", 0.0) + info.get("locked", 0.0)
        if total_vol > 0:
            market = f"KRW-{cur}"
            # 수동 매수 포지션은 봇 보유 마켓 목록에서 완전 배제
            if is_bot_managed_fn and not is_bot_managed_fn(order_journal, trailing_tracker, market):
                continue
            price = price_map.get(market, 0.0)
            if price > 0 and (total_vol * price) >= min_val_krw:
                held.append(market)
    return held


def build_positions_data(
    balances: dict[str, dict[str, float]],
    exchange: Any,
    strategies: dict[str, dict[str, Any]] | None = None,
    price_map: dict[str, float] | None = None,
    order_journal: Any = None,
    trailing_tracker: Any = None,
) -> list[dict[str, Any]]:
    """웹 대시보드 표시용 보유 코인 포지션 목록 생성 (수동 격리 종목 완전 배제)"""
    positions = []
    strategies = strategies or {}
    excluded = get_excluded_manual_holdings()
    if price_map is None:
        price_map = _fetch_held_prices(balances, exchange)

    # 봇 관리 종목 판별기 지연 임포트
    is_bot_managed_fn = None
    if order_journal is not None or trailing_tracker is not None:
        try:
            from position_guard import is_bot_managed_position
            is_bot_managed_fn = is_bot_managed_position
        except Exception:
            is_bot_managed_fn = None

    for cur, info in balances.items():
        if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
            continue
        vol = info.get("balance", 0.0) + info.get("locked", 0.0)
        if vol <= 0:
            continue
        market = f"KRW-{cur}"
        # 수동 매수 포지션은 대시보드 봇 포지션 목록에서 완전 배제
        if is_bot_managed_fn and not is_bot_managed_fn(order_journal, trailing_tracker, market):
            continue
        try:
            price = price_map.get(market, 0.0)
            if price <= 0:
                continue
            val = vol * price
            if val < 1000.0:  # 1천원 미만 자투리/에어드랍 먼지 제외
                continue
            avg_price = info.get("avg_buy_price", 0.0)
            pnl_pct = ((price - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
            pnl_krw = ((price - avg_price) * vol) if avg_price > 0 else 0.0
            strat = strategies.get(market, {})
            action = strat.get("action") or strat.get("ACTION") or "HOLD"
            target_price = float(strat.get("target_price") or strat.get("TARGET_PRICE") or 0.0)
            stop_loss = float(strat.get("stop_loss") or strat.get("STOP_LOSS") or 0.0)
            if target_price <= 0.0 and price > 0.0:
                target_price = price * (1.0 + StrategyPolicy.PARTIAL_TP_1_PCT)
            if stop_loss <= 0.0 and price > 0.0:
                stop_loss = price * (1.0 - StrategyPolicy.STOP_LOSS_PCT)

            reason = strat.get("reason") or strat.get("REASON") or "보유 중 (AI 실시간 관망 및 모니터링)"
            alpha_score = int(strat.get("alpha_score", 0) or 0)
            factor_breakdown = strat.get("factor_breakdown", {})
            strategy_mode = str(strat.get("strategy_mode", "") or "")
            candidate_type = str(strat.get("candidate_type", "") or "")
            listing_maturity = str(strat.get("listing_maturity", "") or "")
            target_pct = float(strat.get("target_pct") or (((target_price - price) / price * 100) if price > 0 and target_price > 0 else 0.0))
            stop_pct = float(strat.get("stop_pct") or (((stop_loss - price) / price * 100) if price > 0 and stop_loss > 0 else 0.0))
            rr_denom = max(1e-6, price - stop_loss)
            rr_ratio = float(strat.get("risk_reward_ratio") or (((target_price - price) / rr_denom) if price > stop_loss > 0 and target_price > price else 0.0))
            if rr_ratio <= 0.0 and abs(stop_pct) > 0.0:
                rr_ratio = target_pct / abs(stop_pct)

            positions.append({
                "market": market,
                "korean_name": exchange.get_korean_name(market),
                "current_price": price,
                "avg_buy_price": avg_price,
                "balance": f"{vol:.6f}".rstrip("0").rstrip("."),
                "value": int(val),
                "pnl_pct": pnl_pct,
                "pnl_krw": round(pnl_krw, 2),
                "action": action,
                "target_price": target_price,
                "stop_loss": stop_loss,
                "reason": reason,
                "alpha_score": alpha_score,
                "factor_breakdown": factor_breakdown,
                "strategy_mode": strategy_mode,
                "candidate_type": candidate_type,
                "listing_maturity": listing_maturity,
                "target_pct": round(target_pct, 2),
                "stop_pct": round(stop_pct, 2),
                "risk_reward_ratio": round(rr_ratio, 2),
            })
        except (requests.exceptions.RequestException, KeyError, ValueError):
            continue
    return positions


def build_candidates_data(
    balances: dict[str, dict[str, float]],
    exchange_api: Any,
    strategies: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """웹 대시보드 표시용 신규 스캔 종목 AI 진입 전략 후보군 (미보유 종목)"""
    candidates = []
    strategies = strategies or {}
    excluded = get_excluded_manual_holdings()

    # 현재 보유 중인 마켓 목록 식별
    held_markets = set()
    for cur, info in balances.items():
        if cur in ("KRW", "P") or cur in excluded or f"KRW-{cur}" in excluded:
            continue
        vol = info.get("balance", 0.0) + info.get("locked", 0.0)
        if vol > 0:
            held_markets.add(f"KRW-{cur}")

    for market, strat in strategies.items():
        if not market or not isinstance(strat, dict):
            continue
        if market in held_markets or market.replace("KRW-", "") in excluded or market in excluded:
            continue

        try:
            curr_price = float(strat.get("current_price", 0.0) or 0.0)
            if curr_price <= 0:
                curr_price = float(exchange_api.get_current_price(market) or 0.0)

            korean_name = strat.get("korean_name") or exchange_api.get_korean_name(market)
            action = strat.get("action") or strat.get("ACTION") or "HOLD"
            entry_price = float(strat.get("entry_price", curr_price) or curr_price)
            target_price = float(strat.get("target_price") or strat.get("TARGET_PRICE") or 0.0)
            stop_loss = float(strat.get("stop_loss") or strat.get("STOP_LOSS") or 0.0)
            if target_price <= 0.0 and curr_price > 0.0:
                target_price = curr_price * (1.0 + StrategyPolicy.PARTIAL_TP_1_PCT)
            if stop_loss <= 0.0 and curr_price > 0.0:
                stop_loss = curr_price * (1.0 - StrategyPolicy.STOP_LOSS_PCT)

            alloc_pct = float(strat.get("alloc_pct", 0.0) or 0.0)
            reason = strat.get("reason") or strat.get("REASON") or "스캔 분석 완료"
            alpha_score = int(strat.get("alpha_score", 0) or 0)
            allow_buy = bool(strat.get("allow_buy", False))
            factor_breakdown = strat.get("factor_breakdown", {})
            updated_at = strat.get("updated_at", "")
            candidate_type = str(strat.get("candidate_type", "CONFIRMED") or "CONFIRMED")
            momentum_breakout = strat.get("momentum_breakout", {})
            strategy_mode = str(strat.get("strategy_mode", "") or "")
            listing_maturity = str(strat.get("listing_maturity", "") or "")

            target_pct = float(strat.get("target_pct") or (((target_price - curr_price) / curr_price * 100) if curr_price > 0 and target_price > 0 else 0.0))
            stop_pct = float(strat.get("stop_pct") or (((stop_loss - curr_price) / curr_price * 100) if curr_price > 0 and stop_loss > 0 else 0.0))
            rr_denom = max(1e-6, curr_price - stop_loss)
            rr_ratio = float(strat.get("risk_reward_ratio") or (((target_price - curr_price) / rr_denom) if curr_price > stop_loss > 0 and target_price > curr_price else 0.0))
            if rr_ratio <= 0.0 and abs(stop_pct) > 0.0:
                rr_ratio = target_pct / abs(stop_pct)

            candidates.append({
                "market": market,
                "korean_name": korean_name,
                "current_price": curr_price,
                "entry_price": entry_price,
                "target_price": target_price,
                "stop_loss": stop_loss,
                "action": action,
                "alloc_pct": alloc_pct,
                "reason": reason,
                "alpha_score": alpha_score,
                "allow_buy": allow_buy,
                "factor_breakdown": factor_breakdown,
                "candidate_type": candidate_type,
                "strategy_mode": strategy_mode,
                "listing_maturity": listing_maturity,
                "momentum_breakout": momentum_breakout,
                "target_pct": round(target_pct, 2),
                "stop_pct": round(stop_pct, 2),
                "risk_reward_ratio": round(rr_ratio, 2),
                "updated_at": updated_at,
            })
        except (requests.exceptions.RequestException, KeyError, ValueError, TypeError) as e:
            logger.debug(f"후보 종목 {market} 대시보드 데이터 생성 예외: {e}")
            continue

    # 1. 매수 허용(allow_buy) 여부 우선, 2. 알파 점수 높은 순 정렬
    candidates.sort(key=lambda x: (1 if x.get("allow_buy") else 0, x.get("alpha_score", 0)), reverse=True)
    return candidates


class TrailingStopTracker:
    """
    [3단계 다단계 분할 익절 + 40% 잔여 러너 가속 트레일링] 관리자 (영구 저장 연동, RLock 스레드 안전성 보장)
    """

    def __init__(
        self,
        start_profit_pct: float = 0.050,
        trailing_drop_pct: float = 0.045,
        data_dir: str | None = None,
        exchange: str | None = None,
    ):
        self._lock = threading.RLock()
        self.start_profit_pct = start_profit_pct
        self.trailing_drop_pct = trailing_drop_pct
        self.macro_defensive_mode = False
        self.peaks: dict[str, float] = {}
        self.partial_tp_done: dict[str, Any] = {}
        self.auto_breakeven_active: dict[str, bool] = {}
        self.entry_times: dict[str, float] = {}
        self.strategy_modes: dict[str, str] = {}
        self.dynamic_stop_losses: dict[str, float] = {}
        self.dynamic_targets: dict[str, float] = {}
        self.runner_markets: set[str] = set()
        # 스윙 동적 ATR/R-배수 리스크 프로필 (첫 확정 매수 체결 시점에만 영속화, 레거시 포지션은 고정 폴백)
        self.position_risk_profiles: dict[str, dict[str, float]] = {}
        self._exiting_markets: set[str] = set()
        self._last_log_ts: dict[str, float] = {}
        self._last_logged_peak: dict[str, float] = {}
        # 고빈도 가격 틱마다 디스크를 쓰지 않도록 마지막 영속 스냅샷을 보관한다.
        self._last_state_saved_ts = 0.0
        self._last_saved_peaks: dict[str, float] = {}
        self._last_saved_partial: dict[str, Any] = {}
        self.data_dir = data_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_file = os.path.join(self.data_dir, "position_state.json")
        # 명시적 exchange 인자를 우선하고, 미지정 시에만 경로명 기반 폴백을 사용한다.
        self.exchange = (str(exchange).strip().lower() if exchange else "") or (
            "upbit"
        )
        # 포지션 최고가·진입 시각은 거래소별 DB에 격리해 복원한다.
        self.db = get_db_manager(get_exchange_db_path(self.data_dir))
        self._load_state()

    def set_macro_defensive_mode(self, enabled: bool) -> None:
        """거시 BTC 급락 또는 위기 감지 시 전 포지션 트레일링 타이트닝 비상 방어 모드 설정"""
        with self._lock:
            if self.macro_defensive_mode != enabled:
                self.macro_defensive_mode = enabled
                if enabled:
                    logger.warning("🚨 [거시 BTC 급락 감지] ➜ 전 포지션 [비상 방어 모드] 가동 (익절 시작 +0.8% 초밀착 타이트닝)")
                else:
                    logger.info("🟢 [거시 시장 안정 복귀] ➜ 전 포지션 정상 트레일링 모드 복귀")

    def acquire_exit_lock(self, market: str) -> bool:
        """동일 종목의 동시 다발적 청산 주문 제출을 방지하기 위한 원자적 락 (P0-2)"""
        m_upper = market.upper()
        with self._lock:
            if m_upper in self._exiting_markets:
                return False
            self._exiting_markets.add(m_upper)
            return True

    def release_exit_lock(self, market: str) -> None:
        """청산 락 해제"""
        m_upper = market.upper()
        with self._lock:
            self._exiting_markets.discard(m_upper)

    def is_exiting(self, market: str) -> bool:
        """현재 청산 진행 중 여부 확인"""
        with self._lock:
            return market.upper() in self._exiting_markets

    def set_strategy_mode(self, market: str, mode: str = "SCALP", *, strict: bool = False) -> None:
        """포지션의 전략 모드 (SCALP, SWING, NEW_LISTING) 설정 및 영속 저장"""
        with self._lock:
            m_upper = market.upper()
            self.strategy_modes[m_upper] = str(mode or "SCALP").upper()
            self.strategy_modes[market] = self.strategy_modes[m_upper]
            self._save_state(force=True, strict=strict)

    def get_strategy_mode(self, market: str) -> str:
        """포지션의 전략 모드 반환 (기본 SCALP)"""
        with self._lock:
            return self.strategy_modes.get(market.upper(), self.strategy_modes.get(market, "SCALP"))

    def is_swing_position(self, market: str) -> bool:
        """스윙 포지션 여부 확인"""
        return self.get_strategy_mode(market) == "SWING"

    def is_new_listing_position(self, market: str) -> bool:
        """신규 상장 단타(NEW_LISTING) 포지션 여부 확인"""
        return self.get_strategy_mode(market) == "NEW_LISTING"

    def is_mean_reversion_position(self, market: str) -> bool:
        """1H 과매도 평균회귀(MEAN_REVERSION) 포지션 여부 확인"""
        return self.get_strategy_mode(market) == "MEAN_REVERSION"

    def get_mean_reversion_markets(self) -> list[str]:
        """현재 보유 중인 평균회귀 종목 목록 반환"""
        with self._lock:
            return [
                m for m, mode in self.strategy_modes.items()
                if mode == "MEAN_REVERSION" and m.startswith("KRW-")
            ]

    def get_swing_markets(self) -> list[str]:
        """현재 보유 중인 스윙 종목 목록 반환"""
        with self._lock:
            return [m for m, mode in self.strategy_modes.items() if mode == "SWING" and m.startswith("KRW-")]

    def get_new_listing_markets(self) -> list[str]:
        """현재 보유 중인 신규상장 단타 종목 목록 반환"""
        with self._lock:
            return [
                m for m, mode in self.strategy_modes.items()
                if mode == "NEW_LISTING" and m.startswith("KRW-")
            ]

    def set_position_risk_profile(
        self,
        market: str,
        profile: dict[str, Any] | None,
        *,
        strict: bool = False,
    ) -> None:
        """확정 매수 체결 시점의 스윙 4H ATR/R-배수 리스크 프로필을 영속 저장한다."""
        if not isinstance(profile, dict):
            return
        sanitized: dict[str, float] = {}
        for key in (
            "stop_dist_pct",
            "atr_4h_pct",
            "tp1_pct",
            "tp2_pct",
            "breakeven_trigger_pct",
            "breakeven_stop_pre_tp1_pct",
            "breakeven_stop_post_tp1_pct",
            "trailing_start_pct",
            "trailing_drop_pct",
            "hard_stop_pct",
            "severe_drop_pct",
        ):
            raw = profile.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = float(raw)
                if val > 0:
                    sanitized[key] = val
        if "stop_dist_pct" not in sanitized:
            return
        with self._lock:
            self.position_risk_profiles[market.upper()] = sanitized
            self._save_state(force=True, strict=strict)

    def get_position_risk_profile(self, market: str) -> dict[str, float] | None:
        """저장된 종목별 스윙 동적 리스크 프로필 반환 (없으면 None -> 레거시 고정값 폴백)."""
        with self._lock:
            prof = self.position_risk_profiles.get(market.upper())
            return dict(prof) if isinstance(prof, dict) else None

    def _load_state(self):
        with self._lock:
            data = load_json_with_backup_recovery(self.state_file, default={})
            if isinstance(data, dict):
                self.peaks = data.get("peaks", {})
                self.partial_tp_done = data.get("partial_tp_done", {})
                self.auto_breakeven_active = data.get("auto_breakeven_active", {})
                self.entry_times = data.get("entry_times", {})
                self.strategy_modes = data.get("strategy_modes", {})
                raw_dyn_sl = data.get("dynamic_stop_losses", {})
                raw_dyn_tp = data.get("dynamic_targets", {})
                raw_runners = data.get("runner_markets", [])
                self.dynamic_stop_losses = {
                    str(k).upper(): float(v)
                    for k, v in (raw_dyn_sl.items() if isinstance(raw_dyn_sl, dict) else [])
                    if isinstance(v, (int, float)) and float(v) > 0
                }
                self.dynamic_targets = {
                    str(k).upper(): float(v)
                    for k, v in (raw_dyn_tp.items() if isinstance(raw_dyn_tp, dict) else [])
                    if isinstance(v, (int, float)) and float(v) > 0
                }
                self.runner_markets = {
                    str(m).upper() for m in (raw_runners if isinstance(raw_runners, list) else []) if m
                }
                raw_profiles = data.get("position_risk_profiles", {})
                self.position_risk_profiles = {}
                if isinstance(raw_profiles, dict):
                    for mk, prof in raw_profiles.items():
                        if isinstance(prof, dict) and float(prof.get("stop_dist_pct", 0.0) or 0.0) > 0:
                            self.position_risk_profiles[str(mk).upper()] = {
                                str(pk): float(pv)
                                for pk, pv in prof.items()
                                if isinstance(pv, (int, float)) and not isinstance(pv, bool) and float(pv) > 0
                            }

    def _save_state(self, force: bool = False, *, strict: bool = False):
        """주문·체결 경계는 즉시, 최고가 갱신은 의미 있는 변화만 저장한다."""
        with self._lock:
            now_ts = time.time()
            peak_changed_meaningfully = any(
                peak > (float(self._last_saved_peaks.get(market, 0.0)) * 1.001)
                for market, peak in self.peaks.items()
            )
            stage_changed = self.partial_tp_done != self._last_saved_partial
            # 최고가는 0.1% 이상 상승했거나 5초가 지나야 파일/SQLite에 반영한다.
            if not force and not stage_changed and not peak_changed_meaningfully and now_ts - self._last_state_saved_ts < 5.0:
                return
            payload = {
                "peaks": self.peaks,
                "partial_tp_done": self.partial_tp_done,
                "auto_breakeven_active": self.auto_breakeven_active,
                "entry_times": self.entry_times,
                "strategy_modes": self.strategy_modes,
                "dynamic_stop_losses": self.dynamic_stop_losses,
                "dynamic_targets": self.dynamic_targets,
                "runner_markets": sorted(self.runner_markets),
                "position_risk_profiles": self.position_risk_profiles,
            }
            try:
                write_json_atomically(self.state_file, payload)
            except OSError as e:
                if strict:
                    raise
                logger.warning(f"포지션 상태 파일 저장 실패: {e}")
            try:
                self.db.save_position_state(self.exchange, payload)
            except Exception as e:
                if strict:
                    raise
                logger.debug(f"SQLite 포지션 저장 예외: {e}")
            self._last_state_saved_ts = now_ts
            self._last_saved_peaks = dict(self.peaks)
            self._last_saved_partial = dict(self.partial_tp_done)

    def set_entry_time(self, market: str, ts: float | None = None, *, strict: bool = False):
        with self._lock:
            self.entry_times[market] = ts or time.time()
            self._save_state(force=True, strict=strict)

    def get_entry_time(self, market: str) -> float:
        with self._lock:
            return float(self.entry_times.get(market, 0.0))

    def get_position_dashboard_state(self, market: str, now: float | None = None) -> dict[str, Any]:
        """대시보드용 포지션 상태를 읽기 전용으로 반환한다.

        체결 확정 시각이 없는 보유분에는 보유 시간을 만들지 않아, 재시작·수동 보유분이
        잘못된 타임스탑 경과 시간으로 보이지 않게 한다.
        """
        current_ts = now if now is not None else time.time()
        market_key = market.upper()
        with self._lock:
            entry_time = float(self.entry_times.get(market, self.entry_times.get(market_key, 0.0)) or 0.0)
            raw_stage = self.partial_tp_done.get(market, self.partial_tp_done.get(market_key, 0))
            stage = 1 if raw_stage is True else int(raw_stage or 0)
            peak_price = float(self.peaks.get(market, self.peaks.get(market_key, 0.0)) or 0.0)
            exiting = market_key in self._exiting_markets

        return {
            "entry_time": entry_time,
            "hold_seconds": max(0.0, current_ts - entry_time) if entry_time > 0.0 else None,
            "partial_tp_stage": stage,
            "peak_price": peak_price,
            "exit_in_progress": exiting,
            "strategy_mode": self.strategy_modes.get(market_key, self.strategy_modes.get(market, "SCALP")),
        }

    def set_btc_regime(self, regime: str) -> None:
        """현재 거시 비트코인 시장 레짐 갱신 (BULL_TREND, NORMAL, RISK_OFF, CRASH)"""
        with self._lock:
            self.current_btc_regime = (regime or "NORMAL").upper()

    def check_position(
        self, market: str, current_price: float, avg_buy_price: float, btc_regime: str | None = None
    ) -> tuple[str, float, float, float, float]:
        if avg_buy_price <= 0:
            return "NONE", 0.0, 0.0, 0.0, 0.0

        current_profit_rate = (current_price - avg_buy_price) / avg_buy_price
        current_profit_pct = current_profit_rate * 100.0

        with self._lock:
            m_upper = market.upper()
            is_swing = self.is_swing_position(market)
            is_new_listing = self.is_new_listing_position(market)
            is_mr = self.is_mean_reversion_position(market)
            is_major = is_major_market(market)
            regime = (btc_regime or getattr(self, "current_btc_regime", "NORMAL")).upper()
            is_bull = (regime == "BULL_TREND")

            # 0. 최고가(Peak) 상시 갱신
            previous_peak = max(
                float(self.peaks.get(market, 0.0) or 0.0),
                float(self.peaks.get(m_upper, 0.0) or 0.0),
                avg_buy_price,
            )
            current_peak = max(previous_peak, current_price)
            if current_peak > previous_peak:
                self.peaks[market] = current_peak
                self.peaks[m_upper] = current_peak
                self._save_state()

            # MEAN_REVERSION 전용 청산: 스윙/단타 분할익절·자동 본전·트레일링을 건너뛰고 목표가(1.5R) 전량 익절만 판정
            if is_mr:
                mr_target = float(self.dynamic_targets.get(m_upper) or 0.0)
                if mr_target > 0 and current_price >= mr_target:
                    return "MR_TP", current_peak, mr_target, ((current_peak - avg_buy_price) / avg_buy_price) * 100.0, current_profit_pct
                return "NONE", current_peak, mr_target, ((current_peak - avg_buy_price) / avg_buy_price) * 100.0, current_profit_pct

            swing_profile = self.position_risk_profiles.get(m_upper) if is_swing else None
            if is_swing and swing_profile and swing_profile.get("breakeven_trigger_pct", 0.0) > 0:
                auto_be_trigger = float(swing_profile["breakeven_trigger_pct"])
            else:
                auto_be_trigger = StrategyPolicy.get_auto_breakeven_trigger_pct(is_swing, is_major)
            if (current_peak - avg_buy_price) / avg_buy_price >= auto_be_trigger:
                if not (self.auto_breakeven_active.get(m_upper, False) or self.auto_breakeven_active.get(market, False)):
                    self.auto_breakeven_active[m_upper] = True
                    self.auto_breakeven_active[market] = True
                    logger.info(
                        f"🛡️ [{market}] 고점 수익률 +{((current_peak - avg_buy_price)/avg_buy_price)*100:.2f}% 도달 "
                        f"➜ [자동 본전 보장 스탑(Auto Break-Even)] 활성화 (손실 전환 방어)"
                    )
                    self._save_state(force=True)

            if is_swing:
                if swing_profile and swing_profile.get("tp1_pct", 0.0) > 0 and swing_profile.get("tp2_pct", 0.0) > 0:
                    tp_1_target = float(swing_profile["tp1_pct"])
                    tp_2_target = float(swing_profile["tp2_pct"])
                elif is_major:
                    tp_1_target = getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_1_PCT", 0.025)
                    tp_2_target = getattr(StrategyPolicy, "SWING_MAJOR_PARTIAL_TP_2_PCT", 0.050)
                else:
                    tp_1_target = StrategyPolicy.SWING_PARTIAL_TP_1_PCT
                    tp_2_target = StrategyPolicy.SWING_PARTIAL_TP_2_PCT
            elif is_new_listing:
                # 신규상장은 1차 분할익절(+3.0%, 50%)만 적용하고 2차 단계는 사용하지 않는다.
                tp_1_target = StrategyPolicy.NEW_LISTING_PARTIAL_TP_PCT
                tp_2_target = 10.0
            elif is_major:
                tp_1_target = StrategyPolicy.MAJOR_PARTIAL_TP_1_PCT
                tp_2_target = StrategyPolicy.MAJOR_PARTIAL_TP_2_PCT
            elif is_bull:
                tp_1_target = StrategyPolicy.BULL_PARTIAL_TP_1_PCT
                tp_2_target = StrategyPolicy.BULL_PARTIAL_TP_2_PCT
            else:
                tp_1_target = StrategyPolicy.PARTIAL_TP_1_PCT
                tp_2_target = StrategyPolicy.PARTIAL_TP_2_PCT

            # 1. [다단계 분할 익절: 1차 / 2차 / 잔여 러너 가속 트레일링]
            raw_stage = self.partial_tp_done.get(market, self.partial_tp_done.get(m_upper, 0))
            cur_stage = 1 if raw_stage is True else int(raw_stage or 0)

            # 1-A. 1차 분할 익절
            # 주문 신호는 상태 완료가 아니다. 실제 체결 델타가 OrderFillProcessor에
            # 도착할 때만 mark_partial_take_profit_filled()가 단계를 전진시킨다.
            if current_profit_rate >= tp_1_target and cur_stage < 1:
                self.peaks[market] = max(self.peaks.get(market, avg_buy_price), current_price)
                self.peaks[m_upper] = self.peaks[market]
                self._save_state()
                return "PARTIAL_TP_1", current_price, current_price, current_profit_pct, current_profit_pct

            # 1-B. 2차 추가 분할 익절 (러너 모드 + 상향 동적 목표가 설정 시 해당 목표까지 상향 추종)
            runner_active = m_upper in self.runner_markets
            if runner_active and cur_stage >= 1:
                dyn_target_p = float(self.dynamic_targets.get(m_upper) or 0.0)
                if dyn_target_p > avg_buy_price * (1.0 + tp_2_target):
                    tp_2_target = (dyn_target_p - avg_buy_price) / avg_buy_price
            if current_profit_rate >= tp_2_target and cur_stage < 2:
                self.peaks[market] = max(self.peaks.get(market, avg_buy_price), current_price)
                self.peaks[m_upper] = self.peaks[market]
                self._save_state()
                return "PARTIAL_TP_2", current_price, current_price, current_profit_pct, current_profit_pct

            # 2. [수익률 단계별 가속 트레일링 스탑 (Ratchet Tightening)]
            # 비상 방어 모드 가동 시: +0.8%부터 즉시 0.4% 초밀착 트레일링 가동
            if self.macro_defensive_mode:
                effective_start_pct = 0.008
                base_drop_pct = 0.004
            elif is_swing:
                if swing_profile and swing_profile.get("trailing_start_pct", 0.0) > 0 and swing_profile.get("trailing_drop_pct", 0.0) > 0:
                    effective_start_pct = float(swing_profile["trailing_start_pct"])
                    base_drop_pct = float(swing_profile["trailing_drop_pct"])
                elif is_major:
                    effective_start_pct = getattr(StrategyPolicy, "SWING_MAJOR_TRAILING_START_PCT", 0.025)
                    base_drop_pct = getattr(StrategyPolicy, "SWING_MAJOR_TRAILING_DROP_PCT", 0.012)
                else:
                    effective_start_pct = StrategyPolicy.SWING_TRAILING_START_PCT  # +8.0%
                    base_drop_pct = StrategyPolicy.SWING_TRAILING_DROP_PCT        # 4.0%
            elif is_new_listing:
                effective_start_pct = StrategyPolicy.NEW_LISTING_TRAILING_START_PCT  # +4.0%
                base_drop_pct = StrategyPolicy.NEW_LISTING_TRAILING_DROP_PCT        # 2.0%
            elif is_major:
                effective_start_pct = StrategyPolicy.MAJOR_TRAILING_START_PCT  # +1.5%
                base_drop_pct = StrategyPolicy.MAJOR_TRAILING_DROP_PCT        # 1.0%
            elif is_bull:
                effective_start_pct = StrategyPolicy.BULL_TRAILING_START_PCT  # +5.0%
                base_drop_pct = StrategyPolicy.BULL_TRAILING_DROP_PCT        # 2.5%
            else:
                effective_start_pct = self.start_profit_pct                    # +3.0%
                base_drop_pct = self.trailing_drop_pct                        # 2.0%

            has_peak_trailing = (market in self.peaks and self.peaks[market] >= avg_buy_price * (1.0 + effective_start_pct))

            if current_profit_rate >= effective_start_pct or (cur_stage >= 1) or has_peak_trailing:
                previous_peak = self.peaks.get(market, avg_buy_price)
                current_peak = max(previous_peak, current_price)
                self.peaks[market] = current_peak
                self.peaks[m_upper] = current_peak
                self._save_state()

                peak_profit_pct = ((current_peak - avg_buy_price) / avg_buy_price) * 100.0

                if self.macro_defensive_mode:
                    active_drop_pct = 0.004  # 비상 방어 모드: 0.4% 극초밀착
                elif is_swing:
                    if swing_profile and swing_profile.get("trailing_drop_pct", 0.0) > 0:
                        active_drop_pct = float(swing_profile["trailing_drop_pct"])
                    elif is_major:
                        active_drop_pct = getattr(StrategyPolicy, "SWING_MAJOR_TRAILING_DROP_PCT", 0.012)
                    else:
                        active_drop_pct = StrategyPolicy.SWING_TRAILING_DROP_PCT  # 스윙 4.0%
                elif is_new_listing:
                    active_drop_pct = StrategyPolicy.NEW_LISTING_TRAILING_DROP_PCT  # 신규상장 2.0%
                elif is_major:
                    active_drop_pct = min(base_drop_pct, 0.010)  # 메이저: 1.0% 밀착
                elif is_bull:
                    active_drop_pct = StrategyPolicy.BULL_TRAILING_DROP_PCT  # 상승장 트레일링 드롭 (5.0% 버퍼)
                elif peak_profit_pct >= 15.0:
                    active_drop_pct = max(base_drop_pct, 0.055)  # +15% 이상 급등 러너 구간: 5.5% 버퍼 유지
                elif peak_profit_pct >= 5.0:
                    active_drop_pct = base_drop_pct  # +5% 이상 구간: 기본 트레일링 버퍼(4.5%) 유지
                else:
                    active_drop_pct = base_drop_pct  # 기본 버퍼

                trailing_drop_adj = active_drop_pct
                if runner_active:
                    # AI RUNNER_HOLD 승인 포지션은 추세 랠리 중 조기 털림 방지를 위해 드롭 버퍼를 1.25배 확대(최대 6.5%)한다.
                    trailing_drop_adj = min(0.065, max(active_drop_pct, active_drop_pct * 1.25))
                trailing_stop_price = current_peak * (1.0 - trailing_drop_adj)

                # 수수료 및 슬리피지 차감 후 최소 안전 마진 확보 (방어모드 +0.5%, 스윙 +1.5%, 메이저 +0.3%, 알트 +1.5%)
                if self.macro_defensive_mode:
                    min_buffer = 1.005
                elif is_swing:
                    if swing_profile:
                        be_margin = float(
                            swing_profile.get("breakeven_stop_post_tp1_pct", 0.0)
                            if cur_stage >= 1
                            else swing_profile.get("breakeven_stop_pre_tp1_pct", 0.0)
                        )
                        if be_margin <= 0:
                            be_margin = StrategyPolicy.get_breakeven_stop_pct(True, is_major, tp_stage=cur_stage)
                        min_buffer = 1.0 + be_margin
                    else:
                        min_buffer = 1.0 + StrategyPolicy.get_breakeven_stop_pct(True, is_major, tp_stage=cur_stage)
                elif is_new_listing:
                    min_buffer = 1.0 + StrategyPolicy.BREAKEVEN_STOP_PCT
                elif is_major:
                    min_buffer = 1.003
                else:
                    min_buffer = 1.0 + getattr(StrategyPolicy, "MIN_PROFIT_BUFFER_PCT", 0.015)
                min_guaranteed_profit = avg_buy_price * min_buffer
                trailing_stop_price = max(trailing_stop_price, min_guaranteed_profit)

                # 트레일링 손절선이 고점 대비 너무 바짝 붙어 조기 털리지 않도록 최소 여유 간격(Gap, 최소 1.5%) 확보 (단 메이저는 1.0%)
                min_gap_pct = 0.010 if is_major else getattr(StrategyPolicy, "MIN_TRAILING_GAP_PCT", 0.015)
                max_allowed_trailing = current_peak * (1.0 - min_gap_pct)
                if max_allowed_trailing > min_guaranteed_profit:
                    trailing_stop_price = min(trailing_stop_price, max_allowed_trailing)

                now_ts = time.time()
                is_new_peak = current_peak > (self._last_logged_peak.get(market, 0.0) + 1e-6)
                is_time_to_log = (now_ts - self._last_log_ts.get(market, 0.0)) >= 15.0

                if is_new_peak or is_time_to_log:
                    if self.macro_defensive_mode:
                        mode_tag = " [🚨비상방어]"
                    elif is_swing:
                        mode_tag = "[🌊메이저스윙]" if is_major else "[🌊스윙]"
                    elif is_new_listing:
                        mode_tag = "[🆕신규상장]"
                    else:
                        mode_tag = ""
                    logger.info(
                        f"🎯 [{market}]{mode_tag} 가속 트레일링 추적 중: 최고점 {current_peak:,.2f}원 (+{peak_profit_pct:.2f}% | 드롭폭 {active_drop_pct*100:.1f}%) ➜ 익절기준선 {trailing_stop_price:,.2f}원"
                    )
                    self._last_log_ts[market] = now_ts
                    self._last_logged_peak[market] = current_peak

                if current_price <= trailing_stop_price:
                    realized_profit_pct = ((current_price - avg_buy_price) / avg_buy_price) * 100.0
                    # 트레일링 조건 충족은 매도 주문 요청일 뿐이다. 거절·타임아웃·부분
                    # 체결에서 보호 상태를 보존하기 위해 전체 상태 삭제는 확정 전량 체결 경계가 담당한다.
                    return "TRAILING_STOP", current_peak, trailing_stop_price, peak_profit_pct, realized_profit_pct

            return "NONE", self.peaks.get(market, current_price), 0.0, 0.0, current_profit_pct

    def get_tp_stage(self, market: str) -> int:
        """현재 포지션의 분할 익절 단계 반환 (0=미실행, 1=1차 완료, 2=2차 완료)"""
        with self._lock:
            raw = self.partial_tp_done.get(market, 0)
            return 1 if raw is True else int(raw or 0)

    def mark_partial_take_profit_filled(self, market: str, stage: int, fill_delta: float, *, strict: bool = False) -> bool:
        """확인된 분할익절 체결 증가분이 있을 때만 단계와 본전 보호를 활성화한다."""
        if fill_delta <= 0.0 or stage not in (1, 2):
            return False
        with self._lock:
            current_stage = self.get_tp_stage(market)
            if stage <= current_stage:
                if strict:
                    # 이전 저장이 JSON과 SQLite 사이에서 중단됐을 수 있으므로 다시 확정한다.
                    self._save_state(force=True, strict=True)
                return False
            self.partial_tp_done[market] = stage
            self._save_state(force=True, strict=strict)
            return True

    def is_breakeven_active(self, market: str, avg_buy_price: float = 0.0) -> bool:
        """1차 분할 익절 완료 또는 전략별 자동 본전 발동 고점 도달 시 본전 보장(Break-Even) 스탑 가동 여부"""
        with self._lock:
            m_upper = market.upper()
            if self.is_mean_reversion_position(market):
                return False
            if self.get_tp_stage(market) >= 1:
                return True
            if self.auto_breakeven_active.get(m_upper, False) or self.auto_breakeven_active.get(market, False):
                return True
            if avg_buy_price > 0:
                peak = float(self.peaks.get(market, self.peaks.get(m_upper, 0.0)) or 0.0)
                is_major_m = is_major_market(market) if "is_major_market" in globals() else market.upper() in ("KRW-BTC", "KRW-ETH", "KRW-SOL")
                is_swing_m = self.is_swing_position(market)
                swing_prof = self.position_risk_profiles.get(m_upper) if is_swing_m else None
                if swing_prof and swing_prof.get("breakeven_trigger_pct", 0.0) > 0:
                    trigger_pct = float(swing_prof["breakeven_trigger_pct"])
                else:
                    trigger_pct = StrategyPolicy.get_auto_breakeven_trigger_pct(is_swing_m, is_major_m)
                if peak >= avg_buy_price * (1.0 + trigger_pct):
                    self.auto_breakeven_active[m_upper] = True
                    self.auto_breakeven_active[market] = True
                    self._save_state(force=True)
                    return True
            return False

    def activate_breakeven(self, market: str) -> None:
        """수동 또는 타임스탑 유예 시 본전 보장(Auto Break-Even) 스탑 강제 활성화"""
        with self._lock:
            m_upper = market.upper()
            self.auto_breakeven_active[m_upper] = True
            self.auto_breakeven_active[market] = True
            self._save_state(force=True)

    def clear(self, market: str, *, strict: bool = False):
        with self._lock:
            m_upper = market.upper()
            self.peaks.pop(market, None)
            self.peaks.pop(m_upper, None)
            self.partial_tp_done.pop(market, None)
            self.partial_tp_done.pop(m_upper, None)
            self.auto_breakeven_active.pop(market, None)
            self.auto_breakeven_active.pop(m_upper, None)
            self.entry_times.pop(market, None)
            self.entry_times.pop(m_upper, None)
            self.strategy_modes.pop(market, None)
            self.strategy_modes.pop(m_upper, None)
            self.dynamic_stop_losses.pop(m_upper, None)
            self.dynamic_targets.pop(m_upper, None)
            self.runner_markets.discard(m_upper)
            self.position_risk_profiles.pop(m_upper, None)
            self._last_log_ts.pop(market, None)
            self._last_log_ts.pop(m_upper, None)
            self._last_logged_peak.pop(market, None)
            self._last_logged_peak.pop(m_upper, None)
            self._save_state(force=True, strict=strict)

    def update_dynamic_exit(
        self,
        market: str,
        target_price: float | None = None,
        stop_loss: float | None = None,
        runner_mode: bool = False,
    ) -> None:
        """Gemini AI가 제안한 동적 목표가/손절가 및 러너 모드 반영"""
        with self._lock:
            m_upper = market.upper()
            if target_price is not None and target_price > 0:
                self.dynamic_targets[m_upper] = target_price
            if stop_loss is not None and stop_loss > 0:
                cur_sl = self.dynamic_stop_losses.get(m_upper, 0.0)
                # 손절가는 오직 상향(Tighten)만 허용하여 기확보 수익/원금 방어
                self.dynamic_stop_losses[m_upper] = max(cur_sl, stop_loss)
            if runner_mode:
                self.runner_markets.add(m_upper)
            # 재시작 후에도 평균회귀 TP/SL 및 AI 동적 보호선이 유지되도록 즉시 원자 저장한다.
            self._save_state(force=True)

    def is_runner_mode(self, market: str) -> bool:
        with self._lock:
            return market.upper() in self.runner_markets

    def get_dynamic_stop_loss(self, market: str) -> float | None:
        with self._lock:
            return self.dynamic_stop_losses.get(market.upper())

    def get_dynamic_target_price(self, market: str) -> float | None:
        with self._lock:
            return self.dynamic_targets.get(market.upper())

    def reconcile_markets(self, held_markets: list[str], order_journal: Any = None) -> int:
        """Drop stale trailing state after a restart and reconcile orphan held positions with order journal verification."""
        # AB-BA 데드락 방지: order_journal._lock은 반드시 self._lock 진입 전에 먼저 조회해
        # 락 계층을 (order_journal._lock -> trailing_tracker._lock) 단방향으로 유지한다.
        from market_policy import is_protected_market

        journal_active_map: dict[str, bool] = {}
        journal_mode_map: dict[str, str] = {}
        if order_journal is not None:
            for market in held_markets:
                m_upper = market.upper()
                if is_protected_market(m_upper):
                    continue
                if hasattr(order_journal, "has_active_bot_position"):
                    journal_active_map[m_upper] = bool(order_journal.has_active_bot_position(m_upper))
                elif hasattr(order_journal, "orders"):
                    from position_guard import is_bot_managed_position
                    journal_active_map[m_upper] = is_bot_managed_position(order_journal, None, m_upper)
                else:
                    journal_active_map[m_upper] = False

            orders_snapshot: list[dict[str, Any]] = []
            if hasattr(order_journal, "list_orders_snapshot") and callable(order_journal.list_orders_snapshot):
                orders_snapshot = order_journal.list_orders_snapshot()
            elif hasattr(order_journal, "orders"):
                j_lock = getattr(order_journal, "_lock", None)
                if j_lock is not None:
                    with j_lock:
                        orders_snapshot = list(getattr(order_journal, "orders", []) or [])
                else:
                    orders_snapshot = list(getattr(order_journal, "orders", []) or [])
            for ord_rec in reversed(orders_snapshot):
                m_key = str(ord_rec.get("market", "")).upper()
                if not m_key or m_key in journal_mode_map:
                    continue
                if str(ord_rec.get("side", "")).lower() not in ("bid", "buy"):
                    continue
                if float(ord_rec.get("processed_executed_volume", 0.0) or 0.0) <= 0.0:
                    continue
                snap_mode = str((ord_rec.get("entry_strategy_snapshot") or {}).get("strategy_mode") or "").upper()
                if snap_mode:
                    journal_mode_map[m_key] = snap_mode

        with self._lock:
            # 1. 디스크/DB의 최신 상태 파일 동기화
            self._load_state()

            held_set = {m.upper() for m in held_markets}
            stale_markets = (
                set(self.peaks)
                | set(self.partial_tp_done)
                | set(self.auto_breakeven_active)
                | set(self.entry_times)
                | set(self.strategy_modes)
                | set(self.dynamic_stop_losses)
                | set(self.dynamic_targets)
                | set(self.runner_markets)
                | set(self.position_risk_profiles)
            ) - held_set
            for market in stale_markets:
                m_upper = market.upper()
                self.peaks.pop(market, None)
                self.peaks.pop(m_upper, None)
                self.partial_tp_done.pop(market, None)
                self.partial_tp_done.pop(m_upper, None)
                self.auto_breakeven_active.pop(market, None)
                self.auto_breakeven_active.pop(m_upper, None)
                self.entry_times.pop(market, None)
                self.entry_times.pop(m_upper, None)
                self.strategy_modes.pop(market, None)
                self.strategy_modes.pop(m_upper, None)
                self.dynamic_stop_losses.pop(m_upper, None)
                self.dynamic_targets.pop(m_upper, None)
                self.runner_markets.discard(m_upper)
                self.position_risk_profiles.pop(m_upper, None)

            # 2. 거래소 잔고에 존재하나 추적 정보가 누락된 포지션 처리:
            # 봇의 주문 저널(order_journal)에 유효한 매수 체결 이력이 뒷받침되는 경우에만 추적을 복구한다.
            # 저널 매수 이력이 없는 고아 포지션(사용자 수동 매수 등)은 절대로 자동 입양하지 않고 수동 종목으로 완전 격리 보호한다.
            adopted_count = 0
            for market in held_markets:
                m_upper = market.upper()
                if is_protected_market(m_upper):
                    continue
                current_entry_t = float(self.entry_times.get(market, self.entry_times.get(m_upper, 0.0)) or 0.0)
                current_mode = self.strategy_modes.get(m_upper, self.strategy_modes.get(market, ""))
                if current_entry_t <= 0.0 or not current_mode:
                    if order_journal is not None:
                        has_journal_buy = journal_active_map.get(m_upper, False)
                    else:
                        # order_journal이 명시적으로 주어지지 않은 경우(단위 테스트 등 하위 호환)
                        has_journal_buy = True

                    if not has_journal_buy:
                        logger.info(
                            f"🛡️ [{market}] 주문 저널 매수 이력 없는 수동 매수/고아 포지션 감지 ➜ 자동 입양 차단 및 수동 종목으로 완전 격리 보호"
                        )
                        continue

                    journal_mode = journal_mode_map.get(m_upper, "")
                    is_major = m_upper in ("KRW-BTC", "KRW-ETH", "KRW-SOL")
                    fallback_mode = "SWING" if (is_major or StrategyPolicy.is_swing_only_mode(self.exchange)) else "SCALP"
                    mode = current_mode or journal_mode or fallback_mode
                    self.entry_times[m_upper] = time.time()
                    self.entry_times[market] = self.entry_times[m_upper]
                    self.strategy_modes[m_upper] = mode
                    self.strategy_modes[market] = mode
                    adopted_count += 1
                    logger.info(
                        f"🔄 [{market}] 봇 매수 저널 확인된 잔고 포지션 ➜ 트래커 자동 복구 및 편입 완료(전략={mode})"
                    )

            if stale_markets or adopted_count > 0:
                self._save_state(force=True)
            return len(stale_markets)


class DailyRiskManager:
    """
    일일 손익 추적, 킬 스위치(Kill-Switch Latch) 및 연속 손절 30분 쿨다운 관리자 (영구 저장 연동, RLock 스레드 안전성 보장, P1-1)
    """

    def __init__(self, max_loss_pct: float = 0.05, data_dir: str | None = None, exchange: str | None = None):
        self._lock = threading.RLock()
        self.max_loss_pct = max_loss_pct
        self.data_dir = data_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.stats_file = os.path.join(self.data_dir, "daily_stats.json")
        self.exchange = (str(exchange).strip().lower() if exchange else "") or (
            "upbit"
        )
        # 킬스위치와 일일 통계도 거래소 전용 DB에 즉시 기록한다.
        self.db = get_db_manager(get_exchange_db_path(self.data_dir))

        self.current_date_str = ""
        self.daily_start_equity = 0.0
        self.last_known_equity = 0.0
        self.realized_pnl_krw = 0.0
        self.kill_switch_active = False
        self.kill_switch_latched_date = ""
        self.total_trades_today = 0
        self.win_trades_today = 0
        self.consecutive_losses = 0
        self.cooldown_until_ts = 0.0
        self.bot_equity = 0.0
        self.manual_isolated_equity = 0.0
        self.daily_history: list[dict[str, Any]] = []
        # 손익과 같은 원자 파일에 처리된 체결 증분 지문을 저장해 재시작 중복을 막는다.
        self._realized_fill_events: dict[str, dict[str, Any]] = {}
        self._load_state()

    def _load_state(self):
        with self._lock:
            data = load_json_with_backup_recovery(self.stats_file, default={})
            if isinstance(data, dict):
                self.current_date_str = data.get("date", "")
                self.daily_start_equity = float(data.get("start_equity", 0.0))
                self.last_known_equity = float(data.get("total_equity", self.daily_start_equity) or self.daily_start_equity)
                self.bot_equity = float(data.get("bot_equity", 0.0) or 0.0)
                self.manual_isolated_equity = float(data.get("manual_isolated_equity", 0.0) or 0.0)
                self.realized_pnl_krw = float(data.get("realized_pnl_krw", 0.0))
                self.total_trades_today = int(data.get("total_trades", 0))
                self.win_trades_today = int(data.get("win_trades", 0))
                self.consecutive_losses = int(data.get("consecutive_losses", 0))
                self.cooldown_until_ts = float(data.get("cooldown_until_ts", 0.0))
                self.kill_switch_latched_date = data.get("kill_switch_latched_date", "")
                self.daily_history = data.get("history", [])
                events = data.get("realized_fill_events", {})
                self._realized_fill_events = dict(events) if isinstance(events, dict) else {}

                # 오늘 날짜와 일치하는 킬스위치 Latch 복원 (이전 날짜 연속 손실은 당일 로드 시 초기화)
                now_kst_date = get_kst_now().strftime("%Y-%m-%d")
                if self.current_date_str and self.current_date_str != now_kst_date:
                    self.consecutive_losses = 0
                if self.kill_switch_latched_date == now_kst_date:
                    self.kill_switch_active = True
                    logger.warning(f"🛑 [일일 킬 스위치 복원] {now_kst_date} 킬스위치 Latch가 활성 상태입니다.")

    def _save_state(self, *, strict_db: bool = False):
        with self._lock:
            payload = {
                "date": self.current_date_str,
                "start_equity": self.daily_start_equity,
                "total_equity": self.last_known_equity,
                "bot_equity": self.bot_equity,
                "manual_isolated_equity": self.manual_isolated_equity,
                "realized_pnl_krw": self.realized_pnl_krw,
                "total_trades": self.total_trades_today,
                "win_trades": self.win_trades_today,
                "consecutive_losses": self.consecutive_losses,
                "cooldown_until_ts": self.cooldown_until_ts,
                "kill_switch_latched_date": self.kill_switch_latched_date,
                "kill_switch_active": self.kill_switch_active,
                "history": self.daily_history,
                "realized_fill_events": self._realized_fill_events,
            }
            saved = True
            try:
                write_json_atomically(self.stats_file, payload)
            except OSError as e:
                logger.warning(f"일일 통계 저장 실패: {e}")
                saved = False
            if saved and self.current_date_str:
                try:
                    self.db.save_daily_stats(self.exchange, self.current_date_str, payload)
                except Exception as e:
                    if strict_db:
                        raise
                    logger.debug(f"SQLite 일일 통계 저장 예외: {e}")
            return saved

    def add_realized_trade(
        self, pnl_krw: float, is_win: bool, event_key: str | None = None, *,
        event_ts: float | None = None,
    ):
        with self._lock:
            if event_key and event_key in self._realized_fill_events:
                prior = self._realized_fill_events[event_key]
                if abs(float(prior["pnl"]) - float(pnl_krw)) > 0.0001 or bool(prior["is_win"]) != bool(is_win):
                    raise ValueError("동일 확정 체결의 손익이 변경되어 대사가 필요합니다")
                if event_ts is not None:
                    # JSON 적용 뒤 DB 저장이 실패한 경우 동일 체결을 재가산하지 않고 DB를 복구한다.
                    if not self._save_state(strict_db=True):
                        raise OSError("확정 체결 일일 통계 재저장에 실패했습니다")
                return False
            before = (self.realized_pnl_krw, self.total_trades_today, self.win_trades_today,
                      self.consecutive_losses, self.cooldown_until_ts)
            prior_history = self.daily_history
            prior_day = (self.current_date_str, self.daily_start_equity,
                         self.kill_switch_active, self.kill_switch_latched_date)
            event_day = None
            if event_ts is not None:
                event_day = datetime.datetime.fromtimestamp(event_ts, tz=get_kst_now().tzinfo).date().isoformat()
            today = get_kst_now().date().isoformat()
            if event_day == today and self.current_date_str != today:
                # 당일 첫 체결이 잔고 스캔보다 먼저 도착해도 어제 통계에 섞지 않는다.
                if self.current_date_str:
                    self.daily_history = [*prior_history, {
                        "date": self.current_date_str, "total_trades": self.total_trades_today,
                        "win_trades": self.win_trades_today, "realized_pnl_krw": self.realized_pnl_krw,
                    }]
                    self.realized_pnl_krw = 0.0
                    self.total_trades_today = self.win_trades_today = self.consecutive_losses = 0
                    self.cooldown_until_ts = 0.0
                    self.daily_start_equity = 0.0
                    self.kill_switch_active = False
                    self.kill_switch_latched_date = ""
                self.current_date_str = today
            if event_day and event_day < (self.current_date_str or today):
                # 자정 이후 재처리한 어제 손익은 오늘 매수 한도와 연속 손실에 넣지 않는다.
                self.daily_history = [dict(row) for row in prior_history]
                history = next((row for row in self.daily_history if row.get("date") == event_day), None)
                if history is None:
                    history = {"date": event_day, "total_trades": 0, "win_trades": 0, "realized_pnl_krw": 0.0}
                    self.daily_history.append(history)
                history["realized_pnl_krw"] += pnl_krw
                history["total_trades"] += 1
                history["win_trades"] += int(is_win)
            else:
                self.realized_pnl_krw += pnl_krw
                self.total_trades_today += 1
                self.win_trades_today += int(is_win)
                self.consecutive_losses = 0 if is_win else self.consecutive_losses + 1
                if not is_win:
                    # 연속 손실 정책은 다음 주문 비중만 축소한다.
                    self.cooldown_until_ts = 0.0

            if event_key:
                self._realized_fill_events[event_key] = {"pnl": float(pnl_krw), "is_win": bool(is_win), "date": event_day}
            if not self._save_state(strict_db=event_ts is not None) and event_key:
                (self.realized_pnl_krw, self.total_trades_today, self.win_trades_today,
                 self.consecutive_losses, self.cooldown_until_ts) = before
                self.daily_history = prior_history
                (self.current_date_str, self.daily_start_equity,
                 self.kill_switch_active, self.kill_switch_latched_date) = prior_day
                self._realized_fill_events.pop(event_key, None)
                raise OSError("확정 체결 손익 영속화에 실패하여 재대사가 필요합니다")
            return True

    def is_cooling_down(self) -> tuple[bool, int]:
        with self._lock:
            now_ts = time.time()
            if now_ts < self.cooldown_until_ts:
                remain_minutes = max(1, int((self.cooldown_until_ts - now_ts) / 60))
                return True, remain_minutes
            return False, 0

    def get_risk_scale_factor(self) -> float:
        """연속 손실 횟수 기반 동적 자본 디스케일링 배율 반환 (0회: 1.0, 1회: 0.8, 2회 이상: 0.5)"""
        with self._lock:
            if self.consecutive_losses == 0:
                return 1.0
            elif self.consecutive_losses == 1:
                return 0.8
            else:
                return 0.5

    def register_cashflow(self, amount_krw: float, reason: str = "명시적 입출금") -> None:
        """명시적으로 확인된 외부 자금 입출금 시 시작 기준자산 수동/원장 보정 (P1-1)"""
        with self._lock:
            old_start = self.daily_start_equity
            self.daily_start_equity += amount_krw
            self._save_state()
            logger.info(
                f"💵 [명시적 자금 입출금 반영: {reason}] 변동액: {amount_krw:+,.0f}원 ➜ 당일 시작 기준자산 보정: {old_start:,.0f}원 -> {self.daily_start_equity:,.0f}원"
            )

    def manual_reset_kill_switch(self) -> None:
        """관리자 명시적 승인에 의한 당일 킬스위치 수동 해제"""
        with self._lock:
            self.kill_switch_active = False
            self.kill_switch_latched_date = ""
            self._save_state()
            logger.info("🔓 [관리자 수동 명령] 일일 킬 스위치가 수동 해제되었습니다.")

    def adjust_for_current_equity(self, current_total_equity: float) -> None:
        """초기 빈 계좌 입금 감지 (평가손익을 입출금으로 오인하지 않음)"""
        with self._lock:
            if current_total_equity <= 0:
                return
            if self.daily_start_equity < 5000.0 and current_total_equity >= 5000.0:
                old_start = self.daily_start_equity
                self.daily_start_equity = current_total_equity
                self.last_known_equity = current_total_equity
                self._save_state()
                logger.info(
                    f"💵 [초기 입금 감지 및 기준자산 리셋] 기존 잔고 {old_start:,.0f}원 ➜ 실투자 기준자산으로 재설정: {self.daily_start_equity:,.0f}원"
                )

    def update_daily_equity(
        self,
        current_total_equity: float,
        now_kst: datetime.datetime,
        bot_unrealized_pnl_krw: float | None = None,
        bot_equity: float | None = None,
    ) -> tuple[bool, float]:
        with self._lock:
            date_key = now_kst.strftime("%Y-%m-%d")

            # KST 자정 날짜 변경 시 일일 통계 및 킬스위치 초기화
            if date_key != self.current_date_str or self.daily_start_equity <= 0:
                if date_key != self.current_date_str and self.current_date_str:
                    self.daily_history.append({
                        "date": self.current_date_str,
                        "total_trades": self.total_trades_today,
                        "win_trades": self.win_trades_today,
                        "realized_pnl_krw": self.realized_pnl_krw,
                    })
                    self.realized_pnl_krw = 0.0
                    self.total_trades_today = 0
                    self.win_trades_today = 0
                    # 이전 날짜의 연속 손실이 다음 날 자본 배율(0.8x/0.5x)을 축소하지 않도록 KST 날짜 변경 시 초기화
                    self.consecutive_losses = 0

                self.current_date_str = date_key
                effective_start = bot_equity if (bot_equity is not None and bot_equity > 0) else current_total_equity
                self.daily_start_equity = effective_start
                self.last_known_equity = current_total_equity
                self.kill_switch_active = False
                self.kill_switch_latched_date = ""
                self._save_state()
                logger.info(
                    f"📅 [일일 손익 기준일 갱신: {date_key}] 시작 기준 자산: {self.daily_start_equity:,.0f}원 (계좌 총 자산: {current_total_equity:,.0f}원)"
                )
            else:
                effective_now = bot_equity if (bot_equity is not None and bot_equity > 0) else current_total_equity
                self.adjust_for_current_equity(effective_now)

            if bot_equity is not None:
                self.bot_equity = float(bot_equity)
                self.manual_isolated_equity = max(0.0, float(current_total_equity) - float(bot_equity))
            else:
                self.bot_equity = float(current_total_equity)
                self.manual_isolated_equity = 0.0

            self.last_known_equity = float(current_total_equity)

            # 손익률 계산:
            # 봇 관리 포지션의 미실현 손익이 전달된 경우, 봇 순수 손익(실현 + 미실현) 기반으로 독립 계산하여
            # 수동 격리 종목(사용자 매수 코인 등)의 시세 급락에 따른 미실현 손실이 봇 킬스위치를 침범하지 않도록 철저 분리
            if bot_unrealized_pnl_krw is not None and self.daily_start_equity > 0:
                bot_total_pnl = self.realized_pnl_krw + bot_unrealized_pnl_krw
                daily_pnl_pct = bot_total_pnl / self.daily_start_equity
            else:
                effective_equity = bot_equity if (bot_equity is not None and bot_equity > 0) else current_total_equity
                daily_pnl_pct = (
                    (effective_equity - self.daily_start_equity) / self.daily_start_equity
                    if self.daily_start_equity > 0
                    else 0.0
                )

            # 킬스위치 발동 및 당일 Latch 고정 (P1-1)
            if daily_pnl_pct <= -self.max_loss_pct:
                if not self.kill_switch_active:
                    self.kill_switch_active = True
                    self.kill_switch_latched_date = date_key
                    self._save_state()
                    logger.warning(
                        f"🛑 [일일 킬 스위치 발동 (Latch)] 당일 봇 손실률({daily_pnl_pct*100:.2f}%)이 한도(-{self.max_loss_pct*100:.1f}%)를 초과했습니다. 오늘 자정까지 신규 매수가 전면 차단됩니다."
                    )
            elif self.kill_switch_latched_date == date_key:
                # 이미 당일 킬스위치가 발동된 경우, 가격이 일시 반등해도 Latch 유지
                self.kill_switch_active = True
                self._save_state()
            else:
                self.kill_switch_active = False
                self._save_state()

            return self.kill_switch_active, daily_pnl_pct


class StrategyCacheManager:
    """
    프로그램 재시작 시 불필요한 중복 캔들 조회, 스크리닝 및 Gemini AI API 호출을 방지하고
    최근 유효 분석 데이터를 복원/보존하는 영속 캐시 관리자 (P0 Quota & Efficiency Guard)
    """

    def __init__(self, data_dir: str | None = None, exchange_name: str = "upbit"):
        self.exchange = (exchange_name or "upbit").lower()
        base_dir = data_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        if self.exchange == "upbit":
            self.cache_dir = os.path.join(base_dir, "upbit")
        else:
            self.cache_dir = base_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.cache_file = os.path.join(self.cache_dir, "strategy_cache.json")
        self._lock = threading.Lock()

    def save_cache(self, strategies: dict[str, dict[str, Any]]) -> None:
        if not strategies:
            return
        with self._lock:
            try:
                write_json_atomically(self.cache_file, {
                    "timestamp": time.time(),
                    "datetime": get_kst_now_str(),
                    "exchange": self.exchange,
                    "strategies": strategies,
                })
            except Exception as e:
                logger.debug("전략 캐시 저장 예외: %s", e)

    def load_cache(self) -> dict[str, Any]:
        with self._lock:
            data = load_json_with_backup_recovery(self.cache_file, default={})
            if isinstance(data, dict):
                return data
            return {}

    def get_valid_strategies(self, ttl: float = 270.0) -> tuple[dict[str, dict[str, Any]], float, bool]:
        """
        유효 캐시 반환 (전략 딕셔너리, 경과 시간(초), 유효 여부)
        """
        cache = self.load_cache()
        if not cache:
            return {}, 0.0, False
        cache_ts = float(cache.get("timestamp", 0.0))
        elapsed = time.time() - cache_ts
        is_valid = (0 < elapsed < ttl) and bool(cache.get("strategies"))
        return cache.get("strategies", {}), elapsed, is_valid
