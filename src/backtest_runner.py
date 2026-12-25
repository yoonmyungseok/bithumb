import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from backtest import QuantBacktester
from strategy_engine import StrategyPolicy
from upbit_api import UpbitAPI

DEFAULT_BACKTEST_MARKETS = ["KRW-BTC", "KRW-ETH", "KRW-XRP"]

# CommonConfig 키 -> StrategyPolicy 속성명 매핑
CONFIG_TO_POLICY_MAP: dict[str, str] = {
    "TRAILING_START_PCT": "TRAILING_START_PCT",
    "TRAILING_STOP_PCT": "TRAILING_DROP_PCT",
    "MAX_ALT_ALLOC_PCT": "MAX_ALT_ALLOC_PCT",
    "MIN_ALT_ALLOC_PCT": "MIN_ALT_ALLOC_PCT",
    "MAX_TOTAL_EXPOSURE_PCT": "REGIME_MAX_EXPOSURE.NORMAL",
}

# 전역 StrategyPolicy 임시 오버라이드는 단일 락으로 직렬화해 동시 변이 오염을 방지한다.
_GLOBAL_POLICY_OVERRIDE_LOCK = threading.Lock()


class BacktestRunner:
    """대시보드 설정 비교용 비동기 백테스트 실행기 (동시 1건 제한, 실거래 주문 경로 완전 분리)."""

    def __init__(self, api_factory: Any = None):
        self._api_factory = api_factory
        self._jobs: dict[str, dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()
        self._exec_lock = threading.Lock()

    def _create_api_client(self, exchange: str) -> Any:
        if self._api_factory is not None:
            return self._api_factory(exchange)
        return UpbitAPI()

    @staticmethod
    def _normalize_markets(markets: list[str] | None) -> list[str]:
        if not markets:
            return list(DEFAULT_BACKTEST_MARKETS)
        cleaned: list[str] = []
        for m in markets:
            sym = str(m or "").strip().upper()
            if sym and sym.startswith("KRW-") and sym not in cleaned:
                cleaned.append(sym)
            if len(cleaned) >= 5:
                break
        return cleaned if cleaned else list(DEFAULT_BACKTEST_MARKETS)

    @staticmethod
    def _apply_policy_overrides(params: dict[str, Any]) -> dict[str, Any]:
        """StrategyPolicy에 존재하는 안전 파라미터만 임시 오버라이드하고 원복용 이전 값을 반환한다."""
        previous: dict[str, Any] = {}
        if not isinstance(params, dict):
            return previous
        for cfg_key, val in params.items():
            policy_attr = CONFIG_TO_POLICY_MAP.get(str(cfg_key), str(cfg_key))
            # dict 중첩 키 지원 (예: REGIME_MAX_EXPOSURE.NORMAL)
            if "." in policy_attr:
                parent_attr, dict_key = policy_attr.split(".", 1)
                if not hasattr(StrategyPolicy, parent_attr):
                    continue
                orig_map = getattr(StrategyPolicy, parent_attr)
                if not isinstance(orig_map, dict):
                    continue
                try:
                    cast_val = float(val)
                except (TypeError, ValueError):
                    continue
                if parent_attr not in previous:
                    previous[parent_attr] = dict(orig_map)
                new_map = dict(orig_map)
                new_map[dict_key] = cast_val
                setattr(StrategyPolicy, parent_attr, new_map)
                continue
            if not hasattr(StrategyPolicy, policy_attr):
                continue
            orig = getattr(StrategyPolicy, policy_attr)
            if callable(orig):
                continue
            try:
                if isinstance(orig, bool):
                    cast_val: Any = bool(val)
                elif isinstance(orig, int):
                    cast_val = int(val)
                elif isinstance(orig, float):
                    cast_val = float(val)
                else:
                    continue
                previous[policy_attr] = orig
                setattr(StrategyPolicy, policy_attr, cast_val)
            except (TypeError, ValueError):
                continue
        return previous

    @staticmethod
    def _restore_policy_overrides(previous: dict[str, Any]) -> None:
        for attr, orig in previous.items():
            setattr(StrategyPolicy, attr, orig)

    @staticmethod
    def _summarize_result(res: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(res, dict) or not res:
            return {
                "total_trades": 0,
                "win_rate_pct": 0.0,
                "return_pct": 0.0,
                "total_pnl_krw": 0.0,
                "max_drawdown_pct": 0.0,
                "profit_factor": 0.0,
            }
        initial_cap = float(res.get("initial_capital", 1_000_000.0) or 1_000_000.0)
        final_cap = float(res.get("final_capital", initial_cap) or initial_cap)
        return {
            "total_trades": int(res.get("round_trip_count", res.get("total_trades", 0)) or 0),
            "win_rate_pct": round(float(res.get("position_win_rate", res.get("win_rate", 0.0)) or 0.0), 1),
            "return_pct": round(float(res.get("total_return_pct", res.get("return_pct", 0.0)) or 0.0), 2),
            "total_pnl_krw": round(final_cap - initial_cap, 0),
            "max_drawdown_pct": round(float(res.get("max_drawdown_pct", 0.0) or 0.0), 2),
            "profit_factor": round(float(res.get("profit_factor", 0.0) or 0.0), 2),
        }

    def start_comparison_job(
        self,
        exchange: str = "upbit",
        current_params: dict[str, Any] | None = None,
        candidate_params: dict[str, Any] | None = None,
        days: int = 7,
        markets: list[str] | None = None,
        initial_capital: float = 1_000_000.0,
        entry_type: str = "CONFIRMED",
    ) -> dict[str, Any]:
        """현재 설정 vs 변경안 비교 백테스트 비동기 잡을 시작한다."""
        mode = str(entry_type).strip().upper()
        if mode not in {"SWING", "CONFIRMED"}:
            return {"success": False, "status": "error", "message": "지원하지 않는 백테스트 전략입니다."}
        if not self._exec_lock.acquire(blocking=False):
            return {
                "success": False,
                "status": "busy",
                "message": "이미 백테스트 시뮬레이션이 실행 중입니다. 완료 후 다시 시도하세요.",
            }

        ex = "upbit" if str(exchange or "upbit").strip().lower() == "upbit" else "bithumb"
        safe_days = max(1, min(14, int(days or 7)))
        safe_markets = self._normalize_markets(markets)
        job_id = uuid.uuid4().hex[:12]

        job_state = {
            "success": True,
            "job_id": job_id,
            "exchange": ex,
            "entry_type": mode,
            "days": safe_days,
            "markets": safe_markets,
            "status": "running",
            "progress": 10,
            "message": "과거 캔들 데이터 수집 중...",
            "baseline": None,
            "candidate": None,
            "delta": None,
            "created_at": time.time(),
            "finished_at": None,
        }
        with self._jobs_lock:
            # 최근 10건만 메모리에 보관
            if len(self._jobs) >= 10:
                oldest_key = min(self._jobs.keys(), key=lambda k: self._jobs[k]["created_at"])
                self._jobs.pop(oldest_key, None)
            self._jobs[job_id] = job_state

        worker = threading.Thread(
            target=self._run_worker,
            args=(
                job_id,
                ex,
                dict(current_params or {}),
                dict(candidate_params or {}),
                safe_days,
                safe_markets,
                float(initial_capital or 1_000_000.0),
                mode,
            ),
            daemon=True,
        )
        worker.start()
        return {"success": True, "job_id": job_id, "status": "running", "markets": safe_markets, "days": safe_days}

    def _run_worker(
        self,
        job_id: str,
        exchange: str,
        current_params: dict[str, Any],
        candidate_params: dict[str, Any],
        days: int,
        markets: list[str],
        initial_capital: float,
        entry_type: str = "CONFIRMED",
    ) -> None:
        try:
            api_client = self._create_api_client(exchange)
            fee_rate = 0.0005
            backtester = QuantBacktester(
                initial_capital=initial_capital,
                fee_rate=fee_rate,
                api_client=api_client,
            )
            # SWING 모드는 4H 확정봉 20개 워밍업(약 1,008봉)을 확보하기 위해 조회 봉 수를 가산한다.
            warmup_bars = 1008 if entry_type == "SWING" else 0
            candle_count = min(3000, max(120, days * 288 + warmup_bars))
            btc_candles = backtester.fetch_candles_paged("KRW-BTC", unit=5, total_count=candle_count)
            market_candles: dict[str, list[dict[str, Any]]] = {}
            for m in markets:
                if m == "KRW-BTC" and btc_candles:
                    market_candles[m] = btc_candles
                else:
                    c = backtester.fetch_candles_paged(m, unit=5, total_count=candle_count)
                    if c:
                        market_candles[m] = c

            if entry_type == "SWING":
                now = datetime.now(timezone.utc)

                def closed_candles(candles):
                    # UTC 시각이 불명확한 봉은 전략 입력으로 조용히 대체하지 않는다.
                    closed = []
                    for candle in candles:
                        stamp = datetime.fromisoformat(candle["candle_date_time_utc"])
                        if stamp.tzinfo is None:
                            stamp = stamp.replace(tzinfo=timezone.utc)
                        if stamp + timedelta(minutes=5) <= now:
                            closed.append(candle)
                    return closed

                btc_candles = closed_candles(btc_candles)
                if not btc_candles:
                    raise RuntimeError("스윙 비교에 필요한 BTC 확정봉이 없습니다.")
                market_candles = {m: closed_candles(c) for m, c in market_candles.items()}

            if not market_candles:
                raise RuntimeError("시뮬레이션에 필요한 과거 캔들 데이터를 조회하지 못했습니다.")

            self._update_job(job_id, progress=45, message="현재 설정 기준 시뮬레이션 실행 중...")
            with _GLOBAL_POLICY_OVERRIDE_LOCK:
                prev_base = self._apply_policy_overrides(current_params)
                try:
                    base_raw = backtester.run_portfolio_backtest(market_candles=market_candles, unit=5, btc_candles=btc_candles, entry_type=entry_type)
                finally:
                    self._restore_policy_overrides(prev_base)
            baseline = self._summarize_result(base_raw)

            self._update_job(job_id, progress=75, message="변경안 기준 시뮬레이션 실행 중...")
            with _GLOBAL_POLICY_OVERRIDE_LOCK:
                prev_cand = self._apply_policy_overrides(candidate_params)
                try:
                    cand_raw = backtester.run_portfolio_backtest(market_candles=market_candles, unit=5, btc_candles=btc_candles, entry_type=entry_type)
                finally:
                    self._restore_policy_overrides(prev_cand)
            candidate = self._summarize_result(cand_raw)

            delta = {
                "total_trades": candidate["total_trades"] - baseline["total_trades"],
                "win_rate_pct": round(candidate["win_rate_pct"] - baseline["win_rate_pct"], 1),
                "return_pct": round(candidate["return_pct"] - baseline["return_pct"], 2),
                "total_pnl_krw": round(candidate["total_pnl_krw"] - baseline["total_pnl_krw"], 0),
                "max_drawdown_pct": round(candidate["max_drawdown_pct"] - baseline["max_drawdown_pct"], 2),
            }

            self._update_job(
                job_id,
                status="done",
                progress=100,
                message="시뮬레이션 비교가 완료되었습니다.",
                # 기간 입력은 최대 조회 범위이며 실제 평가에 사용한 봉 수를 함께 전달한다.
                candles_tested=base_raw.get("candles_tested", 0),
                period_start=base_raw.get("period_start"),
                period_end=base_raw.get("period_end"),
                markets=base_raw.get("markets", markets),
                fee_rate=backtester.fee_rate,
                slippage_rate=backtester.slippage_rate,
                baseline=baseline,
                candidate=candidate,
                delta=delta,
                finished_at=time.time(),
            )
        except Exception as exc:
            self._update_job(
                job_id,
                status="error",
                progress=100,
                message=f"시뮬레이션 실패: {exc}",
                finished_at=time.time(),
            )
        finally:
            self._exec_lock.release()

    def _update_job(self, job_id: str, **fields: Any) -> None:
        with self._jobs_lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(str(job_id or "").strip())
            if not job:
                return {"success": False, "status": "not_found", "message": "해당 시뮬레이션 작업을 찾을 수 없습니다."}
            return dict(job)
