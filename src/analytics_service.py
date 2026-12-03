import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from db_manager import get_exchange_db_path

KST = timezone(timedelta(hours=9))
ALPHA_SCORE_PATTERN = re.compile(r"알파스코어\s*(\d+)\s*점")

# 세부 차단 사유 정규화 규칙: (매칭 패턴들, 표시 라벨, 관련 설정 힌트)
BLOCK_REASON_RULES: list[tuple[tuple[str, ...], str, str]] = [
    (("하드게이트 차단",), "로컬 퀀트 하드게이트 미충족", "ALPHA_BUY_THRESHOLD / 필터"),
    (("MACD가속도 비양수", "MACD 가속도"), "MACD 가속도 비양수 차단", "추세 가속도 게이트"),
    (("반등확인 차단", "반등 미확인", "rebound_confirmed"), "5분봉 반등 미확인", "RISK_OFF 반등 가드"),
    (("RISK_OFF 약세장", "모멘텀 돌파 RISK_OFF"), "약세장 모멘텀 돌파 차단", "MOMENTUM_BREAKOUT_ENABLED"),
    (("모멘텀 확장 후반", "EXTENDED"), "모멘텀 확장 후반 추격 차단", "MOMENTUM_EXTENDED_ALLOC_RATIO"),
    (("호가 잔량비", "orderbook"), "호가 잔량비(매도벽 우위) 차단", "RISK_OFF_MIN_ORDERBOOK_RATIO"),
    (("%B", "과열", "RSI", "이격"), "볼린저 %B / RSI 과열 상한", "PCT_B_MAX / RSI 상한"),
    (("스윕이탈=미달", "개미털기 스윕"), "개미털기 스윕 조건 미달", "SHAKEOUT_SWEEP 필터"),
    (("전고점", "저항선", "윗꼬리"), "전고점 근접 / 윗꼬리 덤핑 차단", "MAX_UPPER_SHADOW_RATIO"),
    (("가용 원화", "INSUFFICIENT_CASH", "예산"), "가용 원화 / 예산 한도 부족", "BOT_ALLOCATED_BUDGET"),
    (("쿨다운", "COOLDOWN", "MACRO_SHOCK"), "매크로 쇼크 / 종목 쿨다운", "MACRO_SHOCK_COOLDOWN_SEC"),
    (("대사", "WebSocket", "SAFETY", "킬스위치"), "안전 게이트(대사·WS·킬스위치)", "실거래 안전 상태"),
]


def resolve_exchange_db_path(exchange: str, project_root: str | None = None) -> str:
    """거래소 스코프에 맞는 읽기 대상 SQLite DB 경로를 반환한다."""
    root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ex = str(exchange or "upbit").strip().lower()
    data_dir = os.path.join(root, "data", "upbit") if ex == "upbit" else os.path.join(root, "data")
    return get_exchange_db_path(data_dir)


def _extract_alpha_score(reasons_text: str, payload: dict[str, Any]) -> int | None:
    """의사결정 로그의 payload 또는 사유 문자열에서 알파 점수를 추출한다."""
    candidate = payload.get("candidate") if isinstance(payload, dict) else None
    if isinstance(candidate, dict) and candidate.get("alpha_score") is not None:
        try:
            return int(float(candidate["alpha_score"]))
        except (TypeError, ValueError):
            pass
    if isinstance(payload, dict) and payload.get("alpha_score") is not None:
        try:
            return int(float(payload["alpha_score"]))
        except (TypeError, ValueError):
            pass
    match = ALPHA_SCORE_PATTERN.search(reasons_text)
    if match:
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None
    return None


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _parse_exit_datetime(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=KST)
        except ValueError:
            continue
    return None


class AnalyticsService:
    """거래소별 SQLite(strategy_decisions, trade_memory)를 읽기 전용으로 집계하는 분석 서비스."""

    def __init__(self, exchange: str = "upbit", db_path: str | None = None, cache_ttl_sec: float = 30.0):
        self.exchange = str(exchange or "upbit").strip().lower()
        self.db_path = os.path.abspath(db_path) if db_path else resolve_exchange_db_path(self.exchange)
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _connect_readonly(self) -> sqlite3.Connection | None:
        """실거래 DB 쓰기 락과 충돌하지 않도록 읽기 전용 URI 모드로 연결한다."""
        if not os.path.exists(self.db_path):
            return None
        try:
            return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=3.0)
        except sqlite3.Error:
            return None

    def _get_cached(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        if self.cache_ttl_sec <= 0:
            return None
        now = time.time()
        with self._lock:
            entry = self._cache.get(key)
            if entry and (now - entry[0]) < self.cache_ttl_sec:
                return entry[1]
        return None

    def _set_cached(self, key: tuple[Any, ...], value: dict[str, Any]) -> None:
        if self.cache_ttl_sec <= 0:
            return
        with self._lock:
            self._cache[key] = (time.time(), value)

    def get_entry_funnel(self, days: int = 14) -> dict[str, Any]:
        """strategy_decisions 테이블을 집계해 진입 필터 병목 퍼널과 알파 분포를 반환한다."""
        days_val = int(days)
        cache_key = ("funnel", self.exchange, days_val)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        conn = self._connect_readonly()
        if conn is None:
            return self._empty_funnel(days_val)

        try:
            cur = conn.cursor()
            has_table = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_decisions'"
            ).fetchone()
            if not has_table:
                return self._empty_funnel(days_val)

            if days_val > 0:
                cutoff_ts = time.time() - (days_val * 86400)
                rows = cur.execute(
                    """
                    SELECT action, policy_mode, block_reasons_json, payload_json
                    FROM strategy_decisions
                    WHERE decision_ts >= ?
                    """,
                    (cutoff_ts,),
                ).fetchall()
            else:
                rows = cur.execute(
                    "SELECT action, policy_mode, block_reasons_json, payload_json FROM strategy_decisions"
                ).fetchall()
        except sqlite3.Error:
            return self._empty_funnel(days_val)
        finally:
            conn.close()

        total_scans = len(rows)
        passed_safety_budget = 0
        passed_regime_momentum = 0
        passed_technical = 0
        passed_alpha = 0
        buy_executed = 0

        reason_counts: dict[str, dict[str, Any]] = {}
        alpha_buckets = {"0~39": 0, "40~49": 0, "50~59": 0, "60~69": 0, "70+": 0}
        alpha_samples = 0

        for action, policy_mode, reasons_raw, payload_raw in rows:
            act = str(action or "").upper()
            mode = str(policy_mode or "").upper()
            reasons_list = _parse_json_safe(reasons_raw, [])
            if not isinstance(reasons_list, list):
                reasons_list = [str(reasons_list)]
            reasons_text = " | ".join(str(x) for x in reasons_list)
            payload = _parse_json_safe(payload_raw, {})

            is_buy = act in ("BUY_APPROVED", "BUY_SUBMITTED")
            if is_buy:
                buy_executed += 1

            alpha_val = _extract_alpha_score(reasons_text, payload)
            if alpha_val is not None:
                alpha_samples += 1
                if alpha_val < 40:
                    alpha_buckets["0~39"] += 1
                elif alpha_val < 50:
                    alpha_buckets["40~49"] += 1
                elif alpha_val < 60:
                    alpha_buckets["50~59"] += 1
                elif alpha_val < 70:
                    alpha_buckets["60~69"] += 1
                else:
                    alpha_buckets["70+"] += 1

            # 1) 안전/쿨다운/예산 게이트
            safety_blocked = (
                mode in ("SAFETY", "MARKET_COOLDOWN", "BUDGET")
                or (act == "BLOCKED" and not is_buy)
            )
            if not safety_blocked or is_buy:
                passed_safety_budget += 1
            else:
                self._count_reasons(reasons_text, reason_counts, default_label="안전·쿨다운·예산 차단", default_hint="실거래 안전 상태")
                continue

            # 2) 레짐·모멘텀 게이트
            regime_blocked = any(
                k in reasons_text
                for k in ("RISK_OFF 약세장", "모멘텀 돌파 RISK_OFF", "모멘텀 확장 후반", "BTC CRASH", "CRASH 레짐")
            )
            if not regime_blocked or is_buy:
                passed_regime_momentum += 1

            # 3) 기술적 하드 게이트
            tech_blocked = any(
                k in reasons_text
                for k in ("하드게이트 차단", "MACD가속도 비양수", "반등확인 차단", "호가 잔량비", "%B", "스윕이탈=미달")
            )
            if (not regime_blocked and not tech_blocked) or is_buy:
                passed_technical += 1

            # 4) 알파 기준 통과
            alpha_ok = is_buy or (alpha_val is not None and alpha_val >= 70 and not tech_blocked and not regime_blocked)
            if alpha_ok:
                passed_alpha += 1

            if not is_buy:
                self._count_reasons(reasons_text, reason_counts, default_label="기타 진입 조건 미충족", default_hint="전략 임계값")

        def _pct(cnt: int) -> float:
            return round((cnt / total_scans * 100.0), 2) if total_scans > 0 else 0.0

        stages = [
            {"key": "total_scans", "label": "전체 후보 스캔", "count": total_scans, "pct": _pct(total_scans)},
            {"key": "safety_budget", "label": "안전·쿨다운·예산 통과", "count": passed_safety_budget, "pct": _pct(passed_safety_budget)},
            {"key": "regime_momentum", "label": "레짐·모멘텀 게이트 통과", "count": passed_regime_momentum, "pct": _pct(passed_regime_momentum)},
            {"key": "technical_gates", "label": "기술 지표·호가 통과", "count": passed_technical, "pct": _pct(passed_technical)},
            {"key": "alpha_passed", "label": "알파 점수 기준 통과", "count": passed_alpha, "pct": _pct(passed_alpha)},
            {"key": "buy_executed", "label": "최종 매수 승인/제출", "count": buy_executed, "pct": _pct(buy_executed)},
        ]

        top_reasons = sorted(
            [
                {
                    "label": label,
                    "count": info["count"],
                    "pct": _pct(info["count"]),
                    "hint": info["hint"],
                }
                for label, info in reason_counts.items()
            ],
            key=lambda x: x["count"],
            reverse=True,
        )[:10]

        alpha_histogram = [
            {
                "bucket": bucket,
                "count": cnt,
                "pct": round((cnt / alpha_samples * 100.0), 1) if alpha_samples > 0 else 0.0,
            }
            for bucket, cnt in alpha_buckets.items()
        ]

        result = {
            "success": True,
            "exchange": self.exchange,
            "days": days_val,
            "total_scans": total_scans,
            "buy_executed": buy_executed,
            "stages": stages,
            "top_block_reasons": top_reasons,
            "alpha_histogram": alpha_histogram,
            "alpha_samples": alpha_samples,
            "generated_at": time.time(),
        }
        self._set_cached(cache_key, result)
        return result

    @staticmethod
    def _count_reasons(
        reasons_text: str,
        reason_counts: dict[str, dict[str, Any]],
        default_label: str,
        default_hint: str,
    ) -> None:
        matched_any = False
        for keywords, label, hint in BLOCK_REASON_RULES:
            if any(kw in reasons_text for kw in keywords):
                matched_any = True
                entry = reason_counts.setdefault(label, {"count": 0, "hint": hint})
                entry["count"] += 1
        if not matched_any:
            entry = reason_counts.setdefault(default_label, {"count": 0, "hint": default_hint})
            entry["count"] += 1

    def _empty_funnel(self, days_val: int) -> dict[str, Any]:
        return {
            "success": True,
            "exchange": self.exchange,
            "days": days_val,
            "total_scans": 0,
            "buy_executed": 0,
            "stages": [],
            "top_block_reasons": [],
            "alpha_histogram": [],
            "alpha_samples": 0,
            "generated_at": time.time(),
        }

    def get_kpi_matrix(self, days: int = 90) -> dict[str, Any]:
        """trade_memory 테이블을 청산 사유, 시장 레짐, 보유시간, KST 시간대별로 집계한다."""
        days_val = int(days)
        cache_key = ("kpi", self.exchange, days_val)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        conn = self._connect_readonly()
        if conn is None:
            return self._empty_kpi(days_val)

        try:
            cur = conn.cursor()
            has_table = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_memory'"
            ).fetchone()
            if not has_table:
                return self._empty_kpi(days_val)

            rows = cur.execute(
                """
                SELECT exit_time, pnl_krw, pnl_pct, hold_duration_min, exit_reason, market_regime
                FROM trade_memory
                """
            ).fetchall()
        except sqlite3.Error:
            return self._empty_kpi(days_val)
        finally:
            conn.close()

        cutoff_dt = (datetime.now(KST) - timedelta(days=days_val)) if days_val > 0 else None
        filtered_rows: list[tuple[datetime | None, float, float, int, str, str]] = []
        for exit_time, pnl_krw, pnl_pct, hold_min, exit_reason, regime in rows:
            dt = _parse_exit_datetime(exit_time)
            if cutoff_dt is not None:
                if dt is None or dt < cutoff_dt:
                    continue
            filtered_rows.append((
                dt,
                float(pnl_krw or 0.0),
                float(pnl_pct or 0.0),
                int(hold_min or 0),
                str(exit_reason or "").strip() or "미분류(구버전)",
                str(regime or "").strip().upper() or "미기록",
            ))

        total_trades = len(filtered_rows)
        win_trades = sum(1 for r in filtered_rows if r[1] > 0)
        total_pnl = sum(r[1] for r in filtered_rows)
        gross_profit = sum(r[1] for r in filtered_rows if r[1] > 0)
        gross_loss = abs(sum(r[1] for r in filtered_rows if r[1] < 0))
        profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (None if gross_profit == 0 else 99.9)
        avg_pnl_pct = round(sum(r[2] for r in filtered_rows) / total_trades, 2) if total_trades > 0 else 0.0

        by_exit_reason = self._aggregate_group(filtered_rows, key_fn=lambda r: r[4])
        by_regime = self._aggregate_group(filtered_rows, key_fn=lambda r: r[5])
        by_hold_duration = self._aggregate_group(filtered_rows, key_fn=lambda r: self._hold_bucket(r[3]))
        by_hour_block = self._aggregate_group(filtered_rows, key_fn=lambda r: self._hour_block(r[0]))

        result = {
            "success": True,
            "exchange": self.exchange,
            "days": days_val,
            "summary": {
                "total_trades": total_trades,
                "win_trades": win_trades,
                "win_rate_pct": round((win_trades / total_trades * 100.0), 1) if total_trades > 0 else 0.0,
                "total_pnl_krw": round(total_pnl, 0),
                "avg_pnl_pct": avg_pnl_pct,
                "profit_factor": profit_factor,
            },
            "by_exit_reason": by_exit_reason,
            "by_regime": by_regime,
            "by_hold_duration": by_hold_duration,
            "by_hour_block": by_hour_block,
            "generated_at": time.time(),
        }
        self._set_cached(cache_key, result)
        return result

    @staticmethod
    def _hold_bucket(hold_min: int) -> str:
        if hold_min <= 0:
            return "미기록"
        if hold_min < 15:
            return "15분 미만"
        if hold_min < 60:
            return "15~60분"
        if hold_min < 180:
            return "1~3시간"
        return "3시간 이상"

    @staticmethod
    def _hour_block(dt: datetime | None) -> str:
        if dt is None:
            return "미기록"
        start = (dt.hour // 4) * 4
        return f"{start:02d}~{start + 3:02d}시 KST"

    @staticmethod
    def _aggregate_group(
        rows: list[tuple[datetime | None, float, float, int, str, str]],
        key_fn: Any,
    ) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = key_fn(row)
            g = groups.setdefault(key, {"label": key, "count": 0, "wins": 0, "pnl_krw": 0.0, "pct_sum": 0.0, "hold_sum": 0, "hold_cnt": 0})
            g["count"] += 1
            if row[1] > 0:
                g["wins"] += 1
            g["pnl_krw"] += row[1]
            g["pct_sum"] += row[2]
            if row[3] > 0:
                g["hold_sum"] += row[3]
                g["hold_cnt"] += 1

        out = []
        for g in groups.values():
            cnt = g["count"]
            out.append({
                "label": g["label"],
                "count": cnt,
                "wins": g["wins"],
                "win_rate_pct": round((g["wins"] / cnt * 100.0), 1) if cnt > 0 else 0.0,
                "total_pnl_krw": round(g["pnl_krw"], 0),
                "avg_pnl_pct": round((g["pct_sum"] / cnt), 2) if cnt > 0 else 0.0,
                "avg_hold_min": round((g["hold_sum"] / g["hold_cnt"]), 1) if g["hold_cnt"] > 0 else None,
            })
        out.sort(key=lambda x: x["count"], reverse=True)
        return out

    def _empty_kpi(self, days_val: int) -> dict[str, Any]:
        return {
            "success": True,
            "exchange": self.exchange,
            "days": days_val,
            "summary": {
                "total_trades": 0,
                "win_trades": 0,
                "win_rate_pct": 0.0,
                "total_pnl_krw": 0.0,
                "avg_pnl_pct": 0.0,
                "profit_factor": None,
            },
            "by_exit_reason": [],
            "by_regime": [],
            "by_hold_duration": [],
            "by_hour_block": [],
            "generated_at": time.time(),
        }
