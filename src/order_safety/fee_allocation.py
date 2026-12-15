"""확정 체결의 수수료 배분을 격리 검증하는 순수 계산기.

운영 손익 처리에는 연결하지 않는다. 호출자는 같은 포지션의 확정 체결 증가분을
시간순으로 제공하고 결과 상태를 원자적으로 저장할 책임이 있다.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from typing import Any


def confirmed_fill_delta(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, str]:
    """REST 누적 평균에서 이전 확정분을 빼 실제 증가분 평균과 비용을 구한다."""
    try:
        old_volume, old_average, old_fee = (Decimal(str(previous[k])) for k in ("volume", "average", "fee"))
        new_volume, new_average, new_fee = (Decimal(str(current[k])) for k in ("volume", "average", "fee"))
    except (InvalidOperation, TypeError, KeyError) as exc:
        raise ValueError("누적 확정 체결 자료가 유효하지 않습니다") from exc
    values = (old_volume, old_average, old_fee, new_volume, new_average, new_fee)
    if not all(v.is_finite() and v >= 0 for v in values):
        raise ValueError("확정 체결 자료는 음수가 아닌 유한값이어야 합니다")
    if new_volume <= old_volume or new_fee < old_fee or new_average <= 0 or (old_volume > 0 and old_average <= 0):
        raise ValueError("증가분이 없거나 누적 체결 정보가 역행했습니다")
    volume = new_volume - old_volume
    amount = new_volume * new_average - old_volume * old_average
    if amount <= 0:
        raise ValueError("체결 금액 증가분이 유효하지 않아 REST 재대사가 필요합니다")
    return {"volume": str(volume), "price": str(amount / volume), "fee": str(new_fee - old_fee)}


def apply_confirmed_fill(state: dict[str, Any] | None, event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """평균 원가 방식으로 매수 수수료를 배분하고 중복 확정 체결을 무시한다."""
    # 호출자 상태를 수정하지 않아 예외나 저장 실패 시 원상태를 보존한다.
    result = deepcopy(state or {"volume": "0", "cost": "0", "entry_fee": "0", "events": {}})
    key = str(event.get("event_key") or "")
    side = event.get("side")
    if not key or side not in ("buy", "sell"):
        raise ValueError("확정 체결의 고유 키와 매수·매도 구분이 필요합니다")
    try:
        volume, price, fee = (Decimal(str(event.get(k))) for k in ("volume", "price", "fee"))
        held, cost, held_fee = (Decimal(str(result[k])) for k in ("volume", "cost", "entry_fee"))
    except (InvalidOperation, TypeError, KeyError) as exc:
        raise ValueError("확정 체결 또는 잔여 상태의 숫자가 유효하지 않습니다") from exc
    if not all(x.is_finite() for x in (volume, price, fee, held, cost, held_fee)):
        raise ValueError("유한한 숫자만 허용됩니다")
    if volume <= 0 or price <= 0 or fee < 0 or min(held, cost, held_fee) < 0:
        raise ValueError("수량·가격·수수료가 유효하지 않습니다")
    if (held == 0 and (cost != 0 or held_fee != 0)) or (held > 0 and cost <= 0):
        raise ValueError("잔여 수량과 원가 상태가 일치하지 않습니다")
    events = result["events"]
    fingerprint = [side, str(volume.normalize()), str(price.normalize()), str(fee.normalize())]
    if key in events:
        if events[key] != fingerprint:
            raise ValueError("동일 체결 키의 내용이 변경되어 대사가 필요합니다")
        return result, {"processed": False}
    if side == "buy":
        held += volume
        cost += price * volume
        held_fee += fee
        outcome = {"processed": True, "entry_fee": "0", "net_pnl": None}
    else:
        if held <= 0 or volume > held:
            raise ValueError("확정 매도 수량이 증빙된 보유 수량을 초과합니다")
        fraction = volume / held
        allocated_cost = cost * fraction
        allocated_fee = held_fee * fraction
        net = price * volume - fee - allocated_cost - allocated_fee
        held -= volume
        cost -= allocated_cost
        held_fee -= allocated_fee
        # 전량 청산 시 Decimal 나눗셈 잔차를 남기지 않는다.
        if held == 0:
            cost = held_fee = Decimal(0)
        outcome = {"processed": True, "entry_fee": str(allocated_fee), "net_pnl": str(net)}
    result.update(volume=str(held), cost=str(cost), entry_fee=str(held_fee))
    events[key] = fingerprint
    return result, outcome
