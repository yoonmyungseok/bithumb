"""트레이딩 런타임 안전 가드 및 외부 매크로·토글 헬퍼.

`src/trading_runtime.py`에서 `TradingCycleEngine` 상태에 의존하지 않는
긴급 탈출 안전 가드와 보조 헬퍼 3종을 분리한 모듈이다. 기존 호출자 및
테스트 호환성을 위해 `trading_runtime` 모듈에서 동일 심볼을 그대로 re-export한다.
"""

from __future__ import annotations

import json
import math
import os
import time
from typing import Any

from strategy_engine import calculate_ema


def validate_emergency_exit_safety(
    market: str,
    korean_name: str,
    current_price: float,
    avg_buy_price: float,
    pnl_pct_current: float,
    hold_duration_sec: float,
    ai_eval: dict[str, Any],
    candles_5m: list[dict[str, Any]] | None,
    is_btc_crashing: bool = False,
    is_bot_managed: bool = True,
    candles_1h: list[dict[str, Any]] | None = None,
    is_swing: bool = False,
) -> tuple[bool, str, str]:
    """AI EMERGENCY_EXIT의 과민 반응 및 성급한 털림을 방지하는 확정적 6중 안전 가드.

    Returns:
        (is_approved, guard_reason, fallback_action)
        - is_approved: True면 긴급 탈출 시장가 매도 집행
        - guard_reason: 승인 또는 차단/완화 상세 사유
        - fallback_action: 차단 시 대체할 행동 ('HOLD' 또는 'TIGHTEN_STOP')
    """
    # [가드 1] 수동/외부 매수 포지션 보호: 봇이 진입하지 않은 종목은 자동 긴급 매도에서 완전 제외
    if not is_bot_managed:
        return (
            False,
            "수동 관리 포지션 보호: 봇 매수 이력이 없는 외부/수동 잔고는 자동 긴급 매도 대상에서 제외됩니다.",
            "HOLD",
        )

    # [가드 1-1] 스윙(SWING) 포지션 보호: 중기 추세 추종 종목은 5분봉 단기 AI 비상탈출을 차단하고 4H 추세/정규 스윙 손절선(-5.5%) 준수
    if is_swing:
        return (
            False,
            f"스윙 포지션 보호: 중기 추세추종 종목({korean_name})은 5분봉 단기 AI 비상탈출 대상에서 제외되며 정규 스윙 손절선(-5.5%) 및 4H EMA20 추세를 따릅니다.",
            "HOLD",
        )

    # [가드 2] AI 신뢰도(Confidence) 임계치 검증 (80점 미만 시 비상 탈출 불허)
    confidence = int(ai_eval.get("confidence") or 70)
    if confidence < 80 and not is_btc_crashing:
        return (
            False,
            f"AI 신뢰도 부족({confidence}점 < 기준 80점)으로 긴급 탈출 보류 (정상 추세 관망)",
            "HOLD",
        )

    # [가드 3] 진입 직후 노이즈 보호 (15분 / 900초 미만)
    # 진입 후 15분 이내의 잔파동/스프레드에 의한 조기 털림 방지
    if hold_duration_sec < 900.0:
        # 손실률이 -2.0% 이하로 급락하거나 대장주(BTC) 급락 경보가 아닌 한 차단
        if pnl_pct_current > -2.0 and not is_btc_crashing:
            return (
                False,
                f"진입 초기 노이즈 보호: 보유 {hold_duration_sec / 60.0:.1f}분 (<15분) 및 경미 손익({pnl_pct_current:+.2f}% > -2.00%) 구간으로 탈출 유보",
                "HOLD",
            )

    # [가드 4] 경미 손실/약보합 구간 시장가 투매 차단 (손익률 >= -1.20%)
    # -1.2% 이내의 경미한 손실에서 시장가로 매도하면 슬리피지/수수료로 손실이 확정되므로 차단하고 손절선 상향으로 완화
    if pnl_pct_current >= -1.20:
        return (
            False,
            f"약보합/경미 손실 구간 보호({pnl_pct_current:+.2f}% >= -1.20%): 시장가 투매 대신 TIGHTEN_STOP(방어 손절선)으로 완화",
            "TIGHTEN_STOP",
        )

    # [가드 5] 캔들/모멘텀 기술적 확인 (단순 호가창 일시 왜곡 필터링)
    if candles_5m and len(candles_5m) >= 2 and pnl_pct_current > -1.5 and not is_btc_crashing:
        latest_c = candles_5m[0]
        o_price = float(latest_c.get("opening_price", 0.0) or 0.0)
        c_price = float(latest_c.get("trade_price", 0.0) or 0.0)
        # 최신 5분봉이 양봉(종가 >= 시가)인 경우 일시적 호가 왜곡으로 판단하여 탈출 유보
        if o_price > 0 and c_price >= o_price:
            return (
                False,
                f"캔들 퀀트 검증: 최신 5분봉 양봉 지지 유지(시가 {o_price:,.0f} <= 종가 {c_price:,.0f})로 탈출 유보",
                "HOLD",
            )

    # [가드 6] MTF 1시간봉 대세 상승 지지 보호 (상위 타임프레임 추세 추종)
    # 1시간봉이 EMA20 위에서 우상향 지지 중이고 손실이 -2.0% 이내라면, 5분봉 단기 윗꼬리/체결강도 저하에 의한 털림 방지
    if candles_1h and len(candles_1h) >= 20 and pnl_pct_current > -2.0 and not is_btc_crashing:
        prices_1h = [float(c.get("trade_price", 0.0) or 0.0) for c in candles_1h]
        ema20_1h = calculate_ema(prices_1h, 20)
        curr_1h = prices_1h[0] if prices_1h else current_price
        if curr_1h >= ema20_1h * 0.998:
            return (
                False,
                f"MTF 1H 대세 상승 지지 유지 (1H {curr_1h:,.1f} >= EMA20 {ema20_1h:,.1f}): 5분봉 단기 흔들기 투매 방지 및 TIGHTEN_STOP으로 완화",
                "TIGHTEN_STOP",
            )

    # 모든 안전 가드 통과: 실제 급락/세력 덤핑 위험 확인
    return (
        True,
        f"다층 안전 가드 통과 (손익: {pnl_pct_current:+.2f}%, 신뢰도: {confidence}점, 보유: {hold_duration_sec / 60.0:.1f}분) ➜ 긴급 탈출 승인",
        "EMERGENCY_EXIT",
    )


def _load_external_macro_event_context(
    exchange_scope: str,
    *,
    max_age_sec: float = 3600.0,
) -> dict[str, Any] | None:
    """외부 매크로 브리핑 JSON에서 김치 프리미엄·거시 이벤트 정보를 읽기 전용으로 로드한다(Fail-Open)."""
    scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
    # src/runtime/guards.py 기준 3단계 상위가 저장소 루트다.
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(repo_root, "data", scope, "external_macro_briefing.json")
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        updated_at = float(data.get("updated_at", 0.0) or 0.0)
        if updated_at <= 0 or (time.time() - updated_at) > max_age_sec:
            return None
        cal = data.get("calendar") if isinstance(data.get("calendar"), dict) else {}
        next_ev = cal.get("next_event") if isinstance(cal.get("next_event"), dict) else None
        next_event_desc = "없음"
        if next_ev:
            ev_name = str(next_ev.get("name") or "").strip()
            hours_left = cal.get("hours_to_next_event")
            if ev_name:
                if isinstance(hours_left, (int, float)) and math.isfinite(float(hours_left)):
                    next_event_desc = f"{ev_name} ({float(hours_left):.1f}h 후)"
                else:
                    next_event_desc = ev_name
        return {
            "kimchi_premium_pct": data.get("kimchi_premium_pct"),
            "kimchi_label": str(data.get("kimchi_label") or ""),
            "event_window_active": bool(cal.get("event_window_active", False)),
            "upcoming_24h": bool(cal.get("upcoming_24h", False)),
            "next_event_desc": next_event_desc,
            "mood": str(data.get("mood") or ""),
        }
    except Exception:
        return None


def _is_event_driven_holding_eval_enabled() -> bool:
    """보유 포지션 이벤트 드리븐 AI 평가 활성 여부(롤백 토글)."""
    raw = os.getenv("UPBIT_EVENT_DRIVEN_HOLDING_EVAL_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


__all__ = [
    "_is_event_driven_holding_eval_enabled",
    "_load_external_macro_event_context",
    "validate_emergency_exit_safety",
]
