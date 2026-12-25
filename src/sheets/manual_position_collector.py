"""업비트의 수동 매수(봇 비관리) 종목 잔고 및 시세 수집기."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

# 상위 src 디렉터리를 sys.path에 추가
SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from upbit_api import UpbitAPI

logger = logging.getLogger(__name__)


class ManualPositionCollector:
    """수동 매수 종목 데이터 수집기 (봇 포지션 완전 격리)."""

    def __init__(
        self,
        min_eval_krw: float = 1000.0,  # 1,000원 미만 극소액 먼지 코인은 제외
        exchange_scope: str = "upbit",
    ):
        self.min_eval_krw = min_eval_krw
        self.exchange_scope = "upbit"

        self.project_root = os.path.dirname(SRC_DIR)
        self.data_dir_upbit = os.path.join(self.project_root, "data", "upbit")

        # 업비트 API 클라이언트 및 주문 저널 초기화
        self.upbit_api: UpbitAPI | None = None
        self.upbit_journal: Any = None

        from dotenv import dotenv_values
        common_env = dotenv_values(os.path.join(self.project_root, ".env"))

        upbit_env = dotenv_values(os.path.join(self.project_root, ".env.upbit"))
        upbit_access = upbit_env.get("UPBIT_ACCESS_KEY") or common_env.get("UPBIT_ACCESS_KEY") or os.getenv("UPBIT_ACCESS_KEY", "")
        upbit_secret = upbit_env.get("UPBIT_SECRET_KEY") or common_env.get("UPBIT_SECRET_KEY") or os.getenv("UPBIT_SECRET_KEY", "")

        if upbit_access and upbit_secret:
            try:
                self.upbit_api = UpbitAPI(access_key=upbit_access, secret_key=upbit_secret)
                logger.info("[ManualPositionCollector] 업비트 API 클라이언트 연결 성공")
            except Exception as e:
                logger.warning(f"[ManualPositionCollector] 업비트 API 초기화 실패: {e}")

        # 별도 프로세스(sheets_sync)가 봇의 trading.db에 DDL 쓰기 락을 걸지 않도록
        # 기동 시 OrderJournal 인스턴스를 보유하지 않고 매 주기 order_journal.json을 읽기 전용으로 재조회한다.
        self.upbit_journal = None
        self.upbit_journal_path = os.path.join(self.data_dir_upbit, "order_journal.json")

    def _load_active_bot_markets_readonly(self) -> set[str]:
        """order_journal.json을 allow_repair=False로 읽어 봇의 순보유 활성 마켓 집합을 반환한다."""
        from state_store import load_json_with_backup_recovery

        if self.upbit_journal is not None and hasattr(self.upbit_journal, "has_active_bot_position"):
            return set()
        raw = load_json_with_backup_recovery(self.upbit_journal_path, default={}, allow_repair=False)
        orders = raw.get("orders", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        remaining: dict[str, float] = {}
        for order in orders:
            if not isinstance(order, dict):
                continue
            market = str(order.get("market", "")).upper()
            if not market:
                continue
            try:
                vol = max(0.0, float(order.get("processed_executed_volume", 0.0) or 0.0))
            except (TypeError, ValueError):
                continue
            side = str(order.get("side", "")).lower()
            if side in ("bid", "buy"):
                remaining[market] = remaining.get(market, 0.0) + vol
            elif side in ("ask", "sell"):
                remaining[market] = max(0.0, remaining.get(market, 0.0) - vol)
        return {m for m, qty in remaining.items() if qty > 1e-12}

    def collect_upbit_manual_positions(self) -> list[dict[str, Any]]:
        """업비트 수동 매수 포지션 수집."""
        if not self.upbit_api:
            return []

        results: list[dict[str, Any]] = []
        try:
            balances = self.upbit_api.get_balances()
        except Exception as e:
            logger.error(f"[ManualPositionCollector] 업비트 잔고 조회 실패: {e}")
            return []

        active_bot_markets = self._load_active_bot_markets_readonly()

        for currency, info in balances.items():
            curr_upper = currency.upper()
            if curr_upper in ("KRW", "POINT", "VOTE"):
                continue

            balance = float(info.get("balance", 0.0))
            locked = float(info.get("locked", 0.0))
            total_vol = balance + locked
            if total_vol <= 0:
                continue

            market = f"KRW-{curr_upper}"
            # 봇이 관리 중인 포지션인지 매 주기 최신 저널로 확인 (봇 포지션이면 제외)
            is_bot_managed = (
                self.upbit_journal.has_active_bot_position(market)
                if (self.upbit_journal is not None and hasattr(self.upbit_journal, "has_active_bot_position"))
                else (market.upper() in active_bot_markets)
            )
            if is_bot_managed:
                logger.debug(f"[Upbit] {market}은 봇 관리 포지션이므로 수동 목록에서 제외합니다.")
                continue

            avg_buy_price = float(info.get("avg_buy_price", 0.0))

            # 현재가 조회
            try:
                current_price = self.upbit_api.get_current_price(market)
            except Exception as e:
                logger.warning(f"[Upbit] {market} 현재가 조회 실패: {e}")
                current_price = avg_buy_price

            if current_price <= 0:
                current_price = avg_buy_price

            eval_amount = total_vol * current_price
            if eval_amount < self.min_eval_krw:
                continue

            total_buy_price = total_vol * avg_buy_price
            unrealized_pnl = eval_amount - total_buy_price
            unrealized_pnl_pct = (
                (unrealized_pnl / total_buy_price * 100.0) if total_buy_price > 0 else 0.0
            )

            results.append({
                "exchange": "UPBIT",
                "currency": curr_upper,
                "market": market,
                "volume": total_vol,
                "available": balance,
                "locked": locked,
                "avg_buy_price": avg_buy_price,
                "current_price": current_price,
                "total_buy_price": total_buy_price,
                "eval_amount": eval_amount,
                "unrealized_pnl": unrealized_pnl,
                "unrealized_pnl_pct": unrealized_pnl_pct,
            })

        return results

    def get_all_manual_positions(self) -> list[dict[str, Any]]:
        """collect_all_manual_positions의 별칭(호환성 보장)."""
        return self.collect_all_manual_positions()

    def collect_all_manual_positions(self) -> list[dict[str, Any]]:
        """업비트의 모든 수동 매수 포지션을 수집하여 정렬 반환."""
        all_positions = self.collect_upbit_manual_positions()
        # 평가금액 높은 순으로 정렬
        all_positions.sort(key=lambda x: x.get("eval_amount", 0.0), reverse=True)
        return all_positions
