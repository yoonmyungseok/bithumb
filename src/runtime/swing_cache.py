"""동일 종목 매매 사이클 내 스윙 추세 판별 중복 호출을 방지하는 경량 캐시 헬퍼."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def evaluate_swing_entry_cached(
    cache: dict[tuple[str, float, int], tuple[bool, str]],
    market: str,
    candles_4h: list[dict[str, Any]] | None,
    current_price: float,
    eval_fn: Callable[[list[dict[str, Any]] | None, float], tuple[bool, str]],
) -> tuple[bool, str]:
    """동일 마켓·현재가·4H 캔들 길이에 대해 evaluate_swing_trend_entry를 1회만 계산한다."""
    key = (str(market or "").upper(), float(current_price or 0.0), len(candles_4h or ()))
    if key in cache:
        return cache[key]
    res = eval_fn(candles_4h, current_price)
    cache[key] = res
    return res
