import threading
import time
import uuid
from typing import Any

from backtest import QuantBacktester
from bithumb_api import BithumbAPI
from strategy_engine import StrategyPolicy
from upbit_api import UpbitAPI

DEFAULT_BACKTEST_MARKETS = ["KRW-BTC", "KRW-ETH", "KRW-XRP"]

# CommonConfig 키 -> StrategyPolicy 속성명 매핑
CONFIG_TO_POLICY_MAP: dict[str, str] = {
    "TRAILING_START_PCT": "TRAILING_START_PCT",
    "TRAILING_STOP_PCT": "TRAILING_DROP_PCT",
    "MAX_ALT_ALLOC_PCT": "MAX_ALT_ALLOC_PCT",
    "MIN_ALT_ALLOC_PCT": "MIN_ALT_ALLOC_PCT",
    "MAX_TOTAL_EXPOSURE_PCT": "MAX_EXPOSURE_NORMAL",
}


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
        return UpbitAPI() if exchange == "upbit" else BithumbAPI()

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
            "return_pct": round(float(res.get("return_pct", 0.0) or 0.0), 2),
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
    ) -> dict[str, Any]:
        """현재 설정 vs 변경안 비교 백테스트 비동기 잡을 시작한다."""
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
    ) -> None:
        try:
            api_client = self._create_api_client(exchange)
            fee_rate = 0.0005 if exchange == "upbit" else 0.0004
            backtester = QuantBacktester(
                initial_capital=initial_capital,
                fee_rate=fee_rate,
                bithumb_api=api_client,
            )
            candle_count = min(2000, max(120, days * 288))
            btc_candles = backtester.fetch_candles_paged("KRW-BTC", unit=5, total_count=candle_count)
            market_candles: dict[str, list[dict[str, Any]]] = {}
            for m in markets:
                if m == "KRW-BTC" and btc_candles:
                    market_candles[m] = btc_candles
                else:
                    c = backtester.fetch_candles_paged(m, unit=5, total_count=candle_count)
                    if c:
                        market_candles[m] = c

            if not market_candles:
                raise RuntimeError("시뮬레이션에 필요한 과거 캔들 데이터를 조회하지 못했습니다.")

            self._update_job(job_id, progress=45, message="현재 설정 기준 시뮬레이션 실행 중...")
            prev_base = self._apply_policy_overrides(current_params)
            try:
                base_raw = backtester.run_portfolio_backtest(market_candles=market_candles, unit=5, btc_candles=btc_candles)
            finally:
                self._restore_policy_overrides(prev_base)
            baseline = self._summarize_result(base_raw)

            self._update_job(job_id, progress=75, message="변경안 기준 시뮬레이션 실행 중...")
            prev_cand = self._apply_policy_overrides(candidate_params)
            try:
                cand_raw = backtester.run_portfolio_backtest(market_candles=market_candles, unit=5, btc_candles=btc_candles)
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
