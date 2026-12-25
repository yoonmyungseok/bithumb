"""Phase 2 P2-4 (09:00 KST 리포트 분리·실시간 청산 비동기 오프로딩·핫 리로드 영속화) 단위 테스트."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from realtime_engine import RealtimeRiskEngine
from runtime_config import (
    CommonConfigManager,
    apply_runtime_overrides_to_environ,
    load_runtime_overrides,
    save_runtime_overrides,
)
from trading_bot_bootstrap import ExchangeBootstrapProfile, TradingBotBootstrap, TradingBootstrapContext


def test_runtime_overrides_persist_across_dotenv_reload(tmp_path):
    """핫 리로드 오버라이드는 .env 재로드(override=True) 이후에도 유지되어야 한다."""
    data_dir = str(tmp_path / "upbit")
    saved = save_runtime_overrides("upbit", {"TRAILING_STOP_PCT": 0.045, "UNKNOWN_KEY": "ignored"}, data_dir=data_dir)
    assert "TRAILING_STOP_PCT" in saved
    assert "UNKNOWN_KEY" not in saved

    loaded = load_runtime_overrides("upbit", data_dir=data_dir)
    assert loaded["TRAILING_STOP_PCT"] == 0.045

    with patch.dict(os.environ, {"TRAILING_STOP_PCT": "0.020"}, clear=False):
        apply_runtime_overrides_to_environ("upbit", data_dir=data_dir)
        assert os.environ["TRAILING_STOP_PCT"] == "0.045"


def test_common_config_manager_save_to_env_batch_with_flock(tmp_path):
    """CommonConfigManager._save_to_env_batch()가 파일 락과 함께 기존 주석을 보존하며 원자 저장한다."""
    env_file = tmp_path / ".env"
    env_file.write_text("# comment line\nTRAILING_STOP_PCT=0.02\n", encoding="utf-8")
    mgr = CommonConfigManager(env_path=str(env_file))
    mgr._save_to_env_batch({"TRAILING_STOP_PCT": "0.035", "NEW_KEY": "1"})

    content = env_file.read_text(encoding="utf-8")
    assert "# comment line" in content
    assert "TRAILING_STOP_PCT=0.035" in content
    assert "NEW_KEY=1" in content
    assert (tmp_path / ".env.lock").exists()


def test_realtime_get_cached_balances_runs_rest_outside_lock_and_protects_epoch():
    """_get_cached_balances()는 _balance_lock 밖에서 REST를 호출하고 무효화 epoch 경합 시 덮어쓰기를 방지한다."""
    engine = RealtimeRiskEngine(
        exchange_factory=lambda: mock_exchange,
        order_executor=MagicMock(),
        order_journal=MagicMock(),
        risk_manager=MagicMock(),
        cooldown_manager=MagicMock(),
        trade_memory=MagicMock(),
        trailing_tracker=MagicMock(),
        telegram=MagicMock(),
        async_exit_enabled=False,
    )

    lock_was_held_during_rest = []

    def _fake_balances():
        # REST 호출 중 _balance_lock을 획득할 수 있어야 한다(락 밖 실행 검증).
        acquired = engine._balance_lock.acquire(blocking=False)
        lock_was_held_during_rest.append(not acquired)
        if acquired:
            engine._balance_lock.release()
        # 조회 도중 주문 체결로 캐시가 무효화되는 상황을 재현한다.
        engine._invalidate_balance_cache()
        return {"KRW": {"balance": "10000", "locked": "0", "avg_buy_price": "0"}}

    mock_exchange = MagicMock()
    mock_exchange.get_balances.side_effect = _fake_balances

    res = engine._get_cached_balances(ttl=1.5)
    assert res["KRW"]["balance"] == "10000"
    assert lock_was_held_during_rest == [False]
    # 조회 도중 무효화가 일어났으므로 오래된 응답이 캐시 타임스탬프를 갱신하지 않아야 한다.
    assert engine._last_balance_ts == 0.0


def test_realtime_async_exit_worker_dispatches_and_stops():
    """async_exit_enabled=True 시 청산 태스크가 별도 RealtimeExitWorker 스레드에서 비동기 실행된다."""
    engine = RealtimeRiskEngine(
        exchange_factory=MagicMock,
        order_executor=MagicMock(),
        order_journal=MagicMock(),
        risk_manager=MagicMock(),
        cooldown_manager=MagicMock(),
        trade_memory=MagicMock(),
        trailing_tracker=MagicMock(),
        telegram=MagicMock(),
        async_exit_enabled=True,
    )
    done = threading.Event()
    worker_names: list[str] = []

    def _task():
        worker_names.append(threading.current_thread().name)
        done.set()

    try:
        engine._dispatch_exit_task(_task)
        assert done.wait(timeout=2.0)
        assert worker_names == ["RealtimeExitWorker"]
    finally:
        engine.stop_exit_worker(timeout=2.0)


def test_bootstrap_staggers_and_optionally_disables_daily_ai_reports():
    """09:00 정각 부하 집중을 피하도록 AI 리포트 3종이 시차 분산(09:03/09:06/09:09)되고 분리 스위치가 동작한다."""
    profile = ExchangeBootstrapProfile(
        exchange_key="upbit",
        migration_base_dir=".",
        data_dir="data/upbit",
        heartbeat_bot_name="upbit_bot",
        internal_port_env_key="UPBIT_INTERNAL_PORT",
        internal_port_default=17980,
        internal_api_title="upbit",
        scheduler_cycle_job_id="upbit_cycle",
        scheduler_morning_job_id="upbit_morning",
        startup_banner_lines=(),
        shutdown_start_message="",
        shutdown_complete_message="",
        scheduler_24h_report_job_id="upbit_24h",
        scheduler_daily_quant_report_job_id="upbit_daily_quant",
        scheduler_market_context_report_job_id="upbit_market_ctx",
    )
    fake_cache_mgr = MagicMock()
    fake_cache_mgr.get_valid_strategies.return_value = ({}, 0.0, False)
    ctx = SimpleNamespace(
        logger=logging.getLogger("test_p2_4_bootstrap"),
        strategy_cache_manager=fake_cache_mgr,
        interval_minutes=5,
        cycle_offset_seconds=0,
        run_cycle=lambda: None,
        retry_ai_entry_safety=None,
        send_daily_morning_report=lambda: None,
        run_24h_analysis_report=lambda: ([], []),
        run_daily_quant_report=lambda: (True, False, 0),
        run_market_context_report=lambda: (True, False, 0),
    )

    # 1) 기본: 시차 분산(09:03 / 09:06 / 09:09)
    with patch.dict(os.environ, {"DISABLE_IN_BOT_DAILY_REPORTS": "false"}, clear=False):
        boot = TradingBotBootstrap(profile, ctx)
        boot._start_scheduler(should_run_immediate=False)
        try:
            assert boot._scheduler.get_job("upbit_morning") is not None
            assert boot._scheduler.get_job("upbit_24h") is not None
            assert boot._scheduler.get_job("upbit_daily_quant") is not None
            assert boot._scheduler.get_job("upbit_market_ctx") is not None
            assert str(boot._scheduler.get_job("upbit_24h").trigger).find("minute='3'") >= 0
            assert str(boot._scheduler.get_job("upbit_daily_quant").trigger).find("minute='6'") >= 0
            assert str(boot._scheduler.get_job("upbit_market_ctx").trigger).find("minute='9'") >= 0
        finally:
            boot._scheduler.shutdown(wait=False)

    # 2) DISABLE_IN_BOT_DAILY_REPORTS=true: 무거운 AI 리포트 3종 분리
    with patch.dict(os.environ, {"DISABLE_IN_BOT_DAILY_REPORTS": "true"}, clear=False):
        boot2 = TradingBotBootstrap(profile, ctx)
        boot2._start_scheduler(should_run_immediate=False)
        try:
            assert boot2._scheduler.get_job("upbit_morning") is not None
            assert boot2._scheduler.get_job("upbit_24h") is None
            assert boot2._scheduler.get_job("upbit_daily_quant") is None
            assert boot2._scheduler.get_job("upbit_market_ctx") is None
        finally:
            boot2._scheduler.shutdown(wait=False)
