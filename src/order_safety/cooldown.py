"""Post-exit cooldown persistence, daily loss guards, and re-entry filters."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from state_store import load_json_with_backup_recovery, write_json_atomically
from strategy_engine import StrategyPolicy

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))


def get_kst_date_str() -> str:
    """KST 기준 현재 날짜 YYYY-MM-DD 문자열을 반환한다."""
    return datetime.now(KST).strftime("%Y-%m-%d")


def get_seconds_until_kst_midnight() -> float:
    """KST 기준 금일 자정(익일 00:00:00)까지 남은 초를 반환한다."""
    now_kst = datetime.now(KST)
    tomorrow_kst = (now_kst + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(0.0, (tomorrow_kst - now_kst).total_seconds())


def is_stop_loss_exit(exit_type: str) -> bool:
    """주어진 청산 사유가 손절(Stop Loss / Hard Stop / 손절 방어 / 비상탈출) 계열인지 판별한다."""
    raw = str(exit_type).strip()
    raw_upper = raw.upper()
    if "TIME" in raw_upper or "TRAILING" in raw_upper or "TP" in raw_upper or "PROFIT" in raw_upper or "익절" in raw:
        return False
    return "STOP" in raw_upper or "손절" in raw or "탈출" in raw or "EMERGENCY" in raw_upper or "DAILY_LOSS" in raw_upper


class CooldownManager:
    """Tracks post-exit cooldown periods, per-market daily loss counts, and price gaps."""

    def __init__(
        self,
        default_sl_cooldown: float = StrategyPolicy.COOLDOWN_STOP_LOSS_SEC,
        default_tp_cooldown: float = StrategyPolicy.COOLDOWN_TP_SEC,
        default_time_stop_cooldown: float = StrategyPolicy.COOLDOWN_TIME_STOP_SEC,
        daily_loss_cooldown: float = StrategyPolicy.COOLDOWN_DAILY_LOSS_LIMIT_SEC,
        max_daily_losses_per_market: int = StrategyPolicy.MAX_DAILY_LOSSES_PER_MARKET,
        state_file: str | None = None,
        data_dir: str | None = None,
    ):
        self._lock = threading.RLock()
        self.default_sl_cooldown = default_sl_cooldown
        self.default_tp_cooldown = default_tp_cooldown
        self.default_time_stop_cooldown = default_time_stop_cooldown
        self.daily_loss_cooldown = daily_loss_cooldown
        self.max_daily_losses_per_market = max_daily_losses_per_market
        d_dir = data_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        os.makedirs(d_dir, exist_ok=True)
        self.state_file = state_file or os.path.join(d_dir, "cooldown_state.json")
        self._last_mtime: float = 0.0
        self._daily_loss_date: str = get_kst_date_str()
        self._daily_loss_counts: dict[str, int] = {}
        self._confirmed_exits: dict[str, float] = {}
        self._records: dict[str, dict[str, Any]] = self._load()
        self._update_mtime()

    def _update_mtime(self) -> None:
        try:
            if os.path.exists(self.state_file):
                self._last_mtime = os.path.getmtime(self.state_file)
        except OSError:
            pass

    def _sync_external_changes_locked(self) -> None:
        """외부에서 상태 파일이 변경되었으면(수동 편집 또는 외부 초기화) 메모리로 다시 로드한다."""
        try:
            if not os.path.exists(self.state_file):
                return
            mtime = os.path.getmtime(self.state_file)
            if self._last_mtime > 0 and mtime > self._last_mtime:
                self._records = self._load()
                self._last_mtime = mtime
        except OSError:
            pass

    def _check_day_rollover_locked(self) -> None:
        """KST 자정이 지나 날짜가 변경되었으면 당일 손절 카운트를 초기화한다."""
        self._sync_external_changes_locked()
        today = get_kst_date_str()
        if today != self._daily_loss_date:
            logger.info("📅 [자정 날짜 변경 감지] 일일 종목별 손절 카운트 초기화 (%s -> %s)", self._daily_loss_date, today)
            self._daily_loss_date = today
            self._daily_loss_counts.clear()
            self._save()

    def _load(self) -> dict[str, dict[str, Any]]:
        data = load_json_with_backup_recovery(self.state_file, default={})
        records: dict[str, dict[str, Any]] = {}
        if not isinstance(data, dict):
            return records

        now = time.time()
        today = get_kst_date_str()

        saved_date = str(data.get("_daily_loss_date", ""))
        if saved_date == today:
            self._daily_loss_date = saved_date
            raw_counts = data.get("_daily_loss_counts", {})
            if isinstance(raw_counts, dict):
                self._daily_loss_counts = {str(k).upper(): int(v) for k, v in raw_counts.items()}
        else:
            self._daily_loss_date = today
            self._daily_loss_counts = {}

        saved_exits = data.get("_confirmed_exits", {})
        self._confirmed_exits = dict(saved_exits) if isinstance(saved_exits, dict) else {}
        source_records = data.get("_records", data)
        if isinstance(source_records, dict):
            for k, v in source_records.items():
                if str(k).startswith("_"):
                    continue
                m_key = str(k).upper()
                if isinstance(v, (int, float)):
                    if float(v) > (now - 7200.0):
                        records[m_key] = {
                            "expire_at": float(v),
                            "exit_type": "STOP_LOSS",
                            "exit_price": 0.0,
                            "timestamp": float(v) - self.default_sl_cooldown,
                        }
                elif isinstance(v, dict):
                    exit_type_str = str(v.get("exit_type", "UNKNOWN"))
                    exp = float(v.get("expire_at", 0.0))
                    ts = float(v.get("timestamp", exp - self.default_sl_cooldown))
                    if exp > now or (now - ts < 7200.0):
                        records[m_key] = {
                            "expire_at": exp,
                            "exit_type": exit_type_str,
                            "exit_price": float(v.get("exit_price", 0.0)),
                            "timestamp": ts,
                        }
        return records

    def _save(self, *, strict: bool = False) -> None:
        try:
            payload: dict[str, Any] = {
                "_daily_loss_date": self._daily_loss_date,
                "_daily_loss_counts": self._daily_loss_counts,
                "_records": self._records,
                "_confirmed_exits": self._confirmed_exits,
            }
            for k, v in self._records.items():
                payload[k] = v
            write_json_atomically(self.state_file, payload)
            self._update_mtime()
        except OSError as exc:
            if strict:
                raise
            logger.warning("쿨다운 상태 파일 저장 실패: %s", exc)

    def record_exit(
        self, market: str, exit_type: str, exit_price: float = 0.0, *,
        event_key: str | None = None, event_ts: float | None = None,
    ) -> None:
        m_key = market.upper()
        now = event_ts if event_ts is not None else time.time()
        event_dt = datetime.fromtimestamp(now, KST)
        event_day = event_dt.strftime("%Y-%m-%d")

        with self._lock:
            self._check_day_rollover_locked()
            if event_key and event_key in self._confirmed_exits:
                return

            # 손절 카운트와 적용 키를 한 번의 원자 저장으로 확정한다.
            previous_count = self._daily_loss_counts.get(m_key)
            previous_record = self._records.get(m_key)
            if is_stop_loss_exit(exit_type):
                duration = self.default_sl_cooldown
                if event_day == self._daily_loss_date:
                    count = (previous_count or 0) + 1
                    self._daily_loss_counts[m_key] = count
                    if count >= self.max_daily_losses_per_market:
                        midnight = (event_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                        duration = min(self.daily_loss_cooldown, (midnight - event_dt).total_seconds())
                        exit_type = f"DAILY_LOSS_LIMIT({count}회)"
            elif "NEW_LISTING" in exit_type.upper():
                duration = StrategyPolicy.NEW_LISTING_REENTRY_COOLDOWN_SEC
            elif "TIME" in exit_type.upper():
                duration = self.default_time_stop_cooldown
            else:
                duration = self.default_tp_cooldown

            if previous_record is None or now >= previous_record["timestamp"]:
                self._records[m_key] = {
                    "expire_at": now + duration,
                    "exit_type": exit_type,
                    "exit_price": float(exit_price),
                    "timestamp": now,
                }
            if event_key:
                self._confirmed_exits[event_key] = now
            try:
                self._save(strict=bool(event_key))
            except OSError:
                self._confirmed_exits.pop(event_key, None)
                if previous_count is None:
                    self._daily_loss_counts.pop(m_key, None)
                else:
                    self._daily_loss_counts[m_key] = previous_count
                if previous_record is None:
                    self._records.pop(m_key, None)
                else:
                    self._records[m_key] = previous_record
                raise

    def is_in_cooldown(self, market: str) -> tuple[bool, float]:
        now = time.time()
        m_key = market.upper()
        with self._lock:
            self._check_day_rollover_locked()
            rec = self._records.get(m_key)
            if not rec:
                return False, 0.0
            expire_at = float(rec.get("expire_at", 0.0))
            if expire_at > now:
                return True, expire_at - now
            ts = float(rec.get("timestamp", 0.0))
            if now - ts >= 7200.0:
                del self._records[m_key]
                self._save()
        return False, 0.0

    def get_last_exit_info(self, market: str) -> dict[str, Any] | None:
        m_key = market.upper()
        with self._lock:
            return self._records.get(m_key)

    def get_daily_loss_count(self, market: str) -> int:
        """해당 종목의 당일 손절 누적 횟수를 반환한다."""
        m_key = market.upper()
        with self._lock:
            self._check_day_rollover_locked()
            return self._daily_loss_counts.get(m_key, 0)

    def check_reentry_allowed(
        self,
        market: str,
        current_price: float,
        min_gap_pct: float = 0.015,
        expiry_sec: float = 7200.0,
        allow_shakeout_reclaim: bool = False,
    ) -> tuple[bool, str]:
        """
        쿨다운 타이머, 당일 손절 한도 및 직전 청산가 갭 필터를 검증하여 재진입 허용 여부를 결정한다.
        - 1차: 당일 종목당 손절 2회 누적 여부 확인 (당일 자정까지 차단)
        - 2차: 활성 쿨다운 잔여 시간 확인 (손절 30분 / 타임스탑 45분 / 익절 30분)
          (단, allow_shakeout_reclaim=True이고 직전 손절가를 종가로 재탈환한 경우 쿨다운 유예 통과)
        - 3차: 손절 후 추가 급락(-1.5% 미만) 추세 진행 시 떨어지는 칼날 잡기 방지
        - 4차: 타임스탑 청산가 대비 ±1.5% 박스권 횡보 구간 재진입 차단
        - 5차: 트레일링 익절 후 고점 근처(0 ~ +1.5%) 휩쏘 추격 방지
        """
        now = time.time()
        m_key = market.upper()
        with self._lock:
            self._check_day_rollover_locked()

            rec = self._records.get(m_key)
            loss_cnt = self._daily_loss_counts.get(m_key, 0)

            # 1차: 당일 손절 한도 도달 시 활성 쿨다운 확인
            if loss_cnt >= self.max_daily_losses_per_market and rec:
                expire_at = float(rec.get("expire_at", 0.0))
                if expire_at > now:
                    cd_rem = expire_at - now
                    return (
                        False,
                        f"🛑 당일 손절 {loss_cnt}회 누적으로 재진입 쿨다운 대기 중 ({cd_rem/60:.1f}분 남음)",
                    )

            if not rec:
                return True, "OK"

            expire_at = float(rec.get("expire_at", 0.0))
            exit_type = str(rec.get("exit_type", ""))
            exit_type_upper = exit_type.upper()
            exit_price = float(rec.get("exit_price", 0.0))

            if expire_at > now:
                cd_rem = expire_at - now
                if "DAILY_LOSS" in exit_type_upper or loss_cnt >= self.max_daily_losses_per_market:
                    return False, f"🛑 당일 손절 {loss_cnt}회 누적으로 재진입 쿨다운 대기 중 ({cd_rem/60:.1f}분 남음)"
                if "NEW_LISTING" in exit_type_upper:
                    return False, f"🆕 신규상장 재진입 쿨다운 대기 중 ({cd_rem/60:.1f}분 남음)"

                # 개미털기 재탈환(Shakeout Reclaim) 특례:
                # 손절 1회 후 쿨다운 중이더라도, 현재가가 직전 손절가 이상으로 복귀하여 개미털기 역매수 신호가 발생한 경우 쿨다운 유예 통과
                if (
                    allow_shakeout_reclaim
                    and is_stop_loss_exit(exit_type_upper)
                    and exit_price > 0
                    and current_price >= exit_price
                ):
                    logger.info(
                        f"🎯 [{market}] 손절 쿨다운 중({cd_rem/60:.1f}분 남음) 개미털기 재탈환(Shakeout Reclaim) 감지! "
                        f"현재가({current_price:,.2f}원) >= 직전손절가({exit_price:,.2f}원) 재진입 허용"
                    )
                    return True, "SHAKEOUT_RECLAIM_OK"

                return False, f"⏳ {exit_type} 쿨다운 대기 중 ({cd_rem/60:.1f}분 남음)"

            ts = float(rec.get("timestamp", 0.0))
            exit_price = float(rec.get("exit_price", 0.0))
            effective_gap_expiry = (
                max(expiry_sec, (expire_at - ts) + 3600.0)
                if "DAILY_LOSS" in exit_type_upper
                else expiry_sec
            )

            if (now - ts) < effective_gap_expiry and exit_price > 0 and current_price > 0:
                gap_pct = (current_price - exit_price) / exit_price

                if is_stop_loss_exit(exit_type_upper):
                    if gap_pct < -min_gap_pct:
                        return (
                            False,
                            f"직전 손절가({exit_price:,.2f}원) 대비 추가 하락 진행 중(현재 {current_price:,.2f}원, 갭 {gap_pct*100:+.2f}%)으로 칼날 잡기 방지",
                        )
                elif "TIME" in exit_type_upper:
                    if abs(gap_pct) < min_gap_pct:
                        return (
                            False,
                            f"직전 타임스탑 청산가({exit_price:,.2f}원) 대비 박스권 횡보 구간(현재 {current_price:,.2f}원, 갭 {gap_pct*100:+.2f}%)으로 휩쏘 재진입 방지",
                        )
                elif "TRAILING" in exit_type_upper or "TP" in exit_type_upper:
                    if gap_pct < min_gap_pct:
                        return (
                            False,
                            f"직전 트레일링 청산가({exit_price:,.2f}원) 대비 유의미한 회복(+{min_gap_pct*100:.1f}%) 미도달(현재 {current_price:,.2f}원, 갭 {gap_pct*100:+.2f}%)으로 재진입 방지",
                        )

            if expire_at <= now and (now - ts >= effective_gap_expiry):
                del self._records[m_key]
                self._save()

        return True, "OK"
