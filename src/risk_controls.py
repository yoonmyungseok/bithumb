"""Pre-trade portfolio limits and position-size calculations.

Kept independent from order persistence and exchange transport so risk rules can
be tested and evolved without touching order lifecycle code.
"""

from __future__ import annotations

from market_policy import is_protected_market
from strategy_engine import StrategyPolicy, is_major_market


def get_dynamic_portfolio_tiers(
    total_equity: float,
    custom_max_positions: int | None = None,
    custom_max_position_pct: float | None = None,
    *,
    swing_only: bool = False,
) -> tuple[int, float, int]:
    """
    계좌 자본 규모에 따른 포트폴리오 슬롯·단일 종목 비중·스크리닝 상한을 반환한다.
    - swing_only=False(기본): 기존 단타/레거시 티어 계약 보존 (100만 원 이상 6슬롯/20%).
    - swing_only=True: 스윙 집중 리스크 패리티 티어 적용 (100만 원 이상 4슬롯/30%, 30만~100만 원 4슬롯/30%).
    """
    if custom_max_positions and custom_max_positions > 0:
        max_pct = custom_max_position_pct if (custom_max_position_pct is not None and custom_max_position_pct > 0) else round(min(0.50, max(0.15, 1.0 / custom_max_positions + 0.05)), 2)
        return custom_max_positions, max_pct, max(10, min(20, custom_max_positions * 3))
    if swing_only:
        if total_equity < 300_000.0:
            base_pos, base_pct, base_top = 3, 0.38, 10
        elif total_equity < 1_000_000.0:
            base_pos, base_pct, base_top = 4, 0.30, 12
        else:
            base_pos, base_pct, base_top = 4, 0.30, 15
    else:
        if total_equity < 300_000.0:
            base_pos, base_pct, base_top = 3, 0.38, 10
        elif total_equity < 1_000_000.0:
            base_pos, base_pct, base_top = 5, 0.25, 12
        else:
            base_pos, base_pct, base_top = 6, 0.20, 15
    if custom_max_position_pct is not None and custom_max_position_pct > 0:
        base_pct = custom_max_position_pct
    return base_pos, base_pct, base_top


class RiskGuard:
    """Single decision point for new BUY orders; exits are never blocked."""

    def __init__(
        self,
        min_order_krw: float,
        max_open_positions: int,
        max_position_pct: float,
        max_total_exposure_pct: float,
        max_order_krw: float,
        max_swing_positions: int = 0,
        max_new_listing_positions: int = 0,
        dynamic_slots_enabled: bool | None = None,
        dynamic_safety_max_positions: int | None = None,
        isolated_budget_mode: bool = False,
        bot_allocated_budget: float = 0.0,
    ):
        self.min_order_krw = min_order_krw
        self.max_open_positions = max_open_positions
        self.max_position_pct = max_position_pct
        self.max_total_exposure_pct = max_total_exposure_pct
        self.max_order_krw = max_order_krw
        self.max_swing_positions = max_swing_positions
        self.max_new_listing_positions = max_new_listing_positions
        self.dynamic_slots_enabled = (
            bool(dynamic_slots_enabled)
            if dynamic_slots_enabled is not None
            else False
        )
        self.dynamic_safety_max_positions = (
            StrategyPolicy.get_dynamic_slot_safety_max_positions()
            if dynamic_safety_max_positions is None
            else int(dynamic_safety_max_positions)
        )
        self.isolated_budget_mode = bool(isolated_budget_mode)
        self.bot_allocated_budget = float(bot_allocated_budget or 0.0)
        self.current_regime: str = "NORMAL"

    def set_current_regime(self, regime: str) -> None:
        """시장 오케스트레이터로부터 최신 확정 레짐을 전달받아 동적 슬롯 정책에 반영"""
        self.current_regime = str(regime or "NORMAL").strip().upper()

    @property
    def max_scalp_positions(self) -> int:
        reserved = self.max_swing_positions + self.max_new_listing_positions
        return max(0, self.max_open_positions - reserved)

    def update_limits(
        self,
        max_open_positions: int | None = None,
        max_position_pct: float | None = None,
        max_total_exposure_pct: float | None = None,
        max_swing_positions: int | None = None,
        max_new_listing_positions: int | None = None,
        max_order_krw: float | None = None,
        max_scalp_positions: int | None = None,
        dynamic_slots_enabled: bool | None = None,
        current_regime: str | None = None,
        isolated_budget_mode: bool | None = None,
        bot_allocated_budget: float | None = None,
    ) -> None:
        if isolated_budget_mode is not None:
            self.isolated_budget_mode = bool(isolated_budget_mode)
        if bot_allocated_budget is not None:
            self.bot_allocated_budget = float(bot_allocated_budget or 0.0)
        if dynamic_slots_enabled is not None:
            self.dynamic_slots_enabled = bool(dynamic_slots_enabled)
        if current_regime is not None:
            self.set_current_regime(current_regime)
        if max_swing_positions is not None:
            self.max_swing_positions = max_swing_positions
        if max_new_listing_positions is not None:
            self.max_new_listing_positions = max_new_listing_positions
        if max_scalp_positions is not None:
            self.max_open_positions = max_scalp_positions + self.max_swing_positions + self.max_new_listing_positions
        elif max_open_positions is not None:
            self.max_open_positions = max_open_positions
        if max_position_pct is not None:
            self.max_position_pct = max_position_pct
        if max_total_exposure_pct is not None:
            self.max_total_exposure_pct = max_total_exposure_pct
        if max_order_krw is not None:
            self.max_order_krw = max_order_krw

    def validate_buy(
        self,
        market: str,
        order_krw: float,
        available_krw: float,
        total_equity: float,
        held_markets: list[str],
        strategy_mode: str = "SCALP",
        held_swing_markets: list[str] | None = None,
        held_new_listing_markets: list[str] | None = None,
    ) -> tuple[bool, str]:
        if is_protected_market(market):
            return False, f"수동 관리 격리 종목 ({market}) 매수 불가"
        if order_krw < self.min_order_krw:
            return False, "최소 주문금액 미달"
        if order_krw > available_krw:
            return False, "가용 KRW 초과"
        if self.max_order_krw > 0 and order_krw > self.max_order_krw:
            return False, "건당 주문 한도 초과"

        # 봇 독립 시드 모드: 수동 자산을 비중 분모에서 완전 분리
        eval_equity = (
            self.bot_allocated_budget
            if (self.isolated_budget_mode and self.bot_allocated_budget > 0)
            else total_equity
        )
        if eval_equity <= 0:
            return False, "총 자산 평가 실패"

        mode_upper = str(strategy_mode).upper()
        is_swing = mode_upper == "SWING"
        is_new_listing = mode_upper == "NEW_LISTING"
        if is_swing:
            effective_max_pct = max(self.max_position_pct, 0.35)
        elif is_new_listing:
            effective_max_pct = self.max_position_pct * StrategyPolicy.NEW_LISTING_ALLOC_RATIO
        else:
            effective_max_pct = self.max_position_pct
        if order_krw / eval_equity > effective_max_pct:
            return False, "종목당 비중 한도 초과"

        swing_held = set(held_swing_markets or [])
        new_listing_held = set(held_new_listing_markets or [])

        # ==========================================================
        # 1. 동적 슬롯(Dynamic Slots) 모드: 레짐 및 자본 노출도 중심 판정
        # ==========================================================
        if self.dynamic_slots_enabled:
            # (1) 시스템 물리적 안전 상한선 (하드웨어/웹소켓/API 한도 보호)
            if len(held_markets) >= self.dynamic_safety_max_positions and market not in held_markets:
                return False, f"동적 슬롯 물리적 안전 상한({self.dynamic_safety_max_positions}개) 도달"

            # (2) 시장 레짐별 전략 허용 캡 검사
            if is_swing:
                swing_cap = StrategyPolicy.get_regime_swing_cap(self.current_regime)
                if swing_cap <= 0:
                    return False, f"현재 시장 레짐({self.current_regime})에서는 스윙 신규 진입이 차단됩니다"
                if len(swing_held) >= swing_cap and market not in swing_held:
                    return False, f"현재 레짐({self.current_regime}) 스윙 전용 보유 종목 수 한도({swing_cap}개) 초과"
            elif is_new_listing:
                if (
                    self.max_new_listing_positions > 0
                    and len(new_listing_held) >= self.max_new_listing_positions
                    and market not in new_listing_held
                ):
                    return False, f"신규상장 전용 보유 종목 수 한도({self.max_new_listing_positions}개) 초과"

            # (3) 레짐별 동적 총 투자 비중(Total Exposure) 한도 검사
            regime_max_exposure = StrategyPolicy.get_regime_max_exposure(self.current_regime, self.max_total_exposure_pct)
            effective_total_exposure = min(self.max_total_exposure_pct, regime_max_exposure)
            effective_available = min(available_krw, eval_equity) if self.isolated_budget_mode else available_krw
            projected_exposure = 1.0 - max(0.0, effective_available - order_krw) / eval_equity
            if projected_exposure > effective_total_exposure:
                return False, f"총 투자 비중 한도 초과 ({self.current_regime} 레짐 상한 {effective_total_exposure*100:.0f}%)"

            return True, "OK"

        # ==========================================================
        # 2. 기존 정적(Static) 슬롯 모드: 고정 칸막이 수량 검사 (하위 호환성)
        # ==========================================================
        uses_reserved_slots = self.max_swing_positions > 0 or self.max_new_listing_positions > 0
        if uses_reserved_slots:
            if is_swing:
                if self.max_swing_positions > 0 and len(swing_held) >= self.max_swing_positions and market not in swing_held:
                    return False, f"스윙 전용 보유 종목 수 한도({self.max_swing_positions}개) 초과"
            elif is_new_listing:
                if (
                    self.max_new_listing_positions > 0
                    and len(new_listing_held) >= self.max_new_listing_positions
                    and market not in new_listing_held
                ):
                    return False, f"신규상장 전용 보유 종목 수 한도({self.max_new_listing_positions}개) 초과"
            else:
                # 단타 슬롯: 스윙·신규상장 예약 슬롯을 제외한 나머지만 사용
                scalp_held = [m for m in held_markets if m not in swing_held and m not in new_listing_held]
                reserved = self.max_swing_positions + self.max_new_listing_positions
                max_scalp_positions = max(0, self.max_open_positions - reserved)
                if len(scalp_held) >= max_scalp_positions and market not in scalp_held:
                    return False, f"단타 전용 보유 종목 수 한도({max_scalp_positions}개) 초과"

        # 전체 총 포지션 한도
        if len(held_markets) >= self.max_open_positions and market not in held_markets:
            return False, "동시 보유 종목 수 한도 초과"

        effective_available = min(available_krw, eval_equity) if self.isolated_budget_mode else available_krw
        projected_exposure = 1.0 - max(0.0, effective_available - order_krw) / eval_equity
        return (False, "총 투자 비중 한도 초과") if projected_exposure > self.max_total_exposure_pct else (True, "OK")


def estimate_cost_adjusted_reward_risk(
    entry_price: float, target_price: float, stop_price: float,
    fee_rate: float, slippage_rate: float,
) -> float | None:
    """가정된 편도 비용을 반영한 손익비이며 실제 체결이나 수익을 보장하지 않는다."""
    import math

    try:
        entry_price, target_price, stop_price, fee_rate, slippage_rate = (
            float(value) for value in (entry_price, target_price, stop_price, fee_rate, slippage_rate)
        )
    except (ValueError, TypeError):
        return None
    if not all(math.isfinite(value) for value in (entry_price, target_price, stop_price, fee_rate, slippage_rate)):
        return None
    if not (0 < stop_price < entry_price < target_price and 0 <= fee_rate < 1 and 0 <= slippage_rate < 1):
        return None
    # 지정가 진입은 주문가에 매수 수수료만 가정하고, 양쪽 청산은 불리한 슬리피지를 가정한다.
    cost = entry_price * (1 + fee_rate)
    target_proceeds = target_price * (1 - slippage_rate) * (1 - fee_rate)
    stop_proceeds = stop_price * (1 - slippage_rate) * (1 - fee_rate)
    reward = target_proceeds - cost
    risk = cost - stop_proceeds
    return reward / risk if risk > 0 else None


def calculate_risk_position_size(
    total_equity: float,
    entry_price: float,
    stop_loss: float,
    risk_fraction: float = 0.01,
    fee_rate: float = 0.0004,
    slippage_rate: float = 0.001,
    max_position_pct: float = 0.35,
    min_order_krw: float = 5000.0,
    available_krw: float | None = None,
    open_slots: int = 3,
    risk_scale_factor: float = 1.0,
    strategy_mode: str = "SCALP",
    market: str = "",
) -> float:
    if total_equity <= 0 or entry_price <= 0:
        return 0.0
    scale = max(0.1, min(float(risk_scale_factor), 1.0))
    mode_upper = str(strategy_mode).upper()
    is_swing = mode_upper == "SWING"
    is_new_listing = mode_upper == "NEW_LISTING"

    # 스윙 모드는 리스크 버퍼를 1.5%로 적용해 동적 stop_dist 기반 변동성 역가중(리스크 패리티)을 구현한다.
    effective_risk_fraction = max(risk_fraction, 0.015) if is_swing else risk_fraction
    risk_capital = total_equity * effective_risk_fraction * scale
    stop_dist_pct = abs(entry_price - stop_loss) / entry_price
    effective_loss_pct = max(0.008, stop_dist_pct + (2.0 * fee_rate) + slippage_rate)
    raw_position_krw = risk_capital / effective_loss_pct

    effective_slots = 2 if is_swing else max(1, open_slots)
    if is_swing:
        if market:
            single_cap = (
                StrategyPolicy.SWING_MAJOR_MAX_SINGLE_POS_PCT
                if is_major_market(market)
                else StrategyPolicy.SWING_ALT_MAX_SINGLE_POS_PCT
            )
            effective_max_pct = min(max(max_position_pct, single_cap), single_cap)
        else:
            effective_max_pct = max(max_position_pct, 0.35)
    elif is_new_listing:
        effective_max_pct = max_position_pct * StrategyPolicy.NEW_LISTING_ALLOC_RATIO
    else:
        effective_max_pct = max_position_pct
    max_allowed_krw = min(total_equity * effective_max_pct * scale, (total_equity / effective_slots) * scale)

    if available_krw is not None:
        max_allowed_krw = min(max_allowed_krw, max(0.0, float(available_krw)))
    final_krw = min(raw_position_krw, max_allowed_krw)
    return round(final_krw, 2) if final_krw >= min_order_krw else 0.0

