"""Shared process bootstrap for dual-exchange trading entry points.

Telegram listener, internal API, WebSocket lifecycle, strategy cache restore,
APScheduler, graceful shutdown, and the main heartbeat loop are centralized here.
"""

from __future__ import annotations

import atexit
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler

from db_manager import migrate_legacy_json_to_sqlite
from market_intelligence import MarketIntelligenceService
from web_server import DashboardWebServer


@dataclass(frozen=True)
class ExchangeBootstrapProfile:
    """Exchange-specific bootstrap labels, ports, and paths."""

    exchange_key: str
    migration_base_dir: str
    data_dir: str
    heartbeat_bot_name: str
    internal_port_env_key: str
    internal_port_default: int
    internal_api_title: str
    scheduler_cycle_job_id: str
    scheduler_morning_job_id: str
    startup_banner_lines: tuple[str, ...]
    shutdown_start_message: str
    shutdown_complete_message: str
    log_prefix: str = ""
    catch_main_loop_exceptions: bool = False
    scheduler_24h_report_job_id: str = ""
    scheduler_daily_quant_report_job_id: str = ""
    scheduler_market_context_report_job_id: str = ""


@dataclass
class TradingBootstrapContext:
    """Runtime dependencies injected from each exchange entry point."""

    logger: Any
    telegram: Any
    bot_controller: Any
    ws_client: Any
    private_ws: Any | None
    strategy_cache_manager: Any
    latest_strategies: dict[str, Any]
    interval_minutes: int
    create_exchange_client: Callable[[], Any]
    get_held_markets: Callable[..., list[str]]
    run_cycle: Callable[[], None]
    send_daily_morning_report: Callable[[], None]
    update_heartbeat: Callable[[], None]
    cycle_offset_seconds: int = 0
    reconcile_after_private_ws: Callable[[], None] | None = None
    warmup_callback: Callable[[], None] | None = None
    run_24h_analysis_report: Callable[..., Any] | None = None
    run_daily_quant_report: Callable[..., Any] | None = None
    run_market_context_report: Callable[..., Any] | None = None
    retry_ai_entry_safety: Callable[[], None] | None = None


class TradingBotBootstrap:
    """Bootstraps long-running trading process lifecycle for one exchange."""

    def __init__(self, profile: ExchangeBootstrapProfile, context: TradingBootstrapContext) -> None:
        self.profile = profile
        self.ctx = context
        self._web_server: DashboardWebServer | None = None
        self._scheduler: BackgroundScheduler | None = None
        self._is_exiting = False

    def run(self) -> None:
        """Start services and block on the main heartbeat loop."""
        self._log_startup_banner()
        self._migrate_sqlite()
        self.ctx.update_heartbeat()
        self._start_telegram_listener()
        self._start_internal_api()
        self._start_websockets()
        self._run_warmup_if_provided()
        should_run_immediate = self._restore_strategy_cache()
        self._start_scheduler(should_run_immediate)
        self._run_initial_cycle_if_needed(should_run_immediate)
        self._register_shutdown_handlers()
        self._main_loop()

    def _run_warmup_if_provided(self) -> None:
        if self.ctx.warmup_callback is not None:
            try:
                self.ctx.warmup_callback()
            except Exception as exc:
                self.ctx.logger.debug("선제 웜업 콜백 실행 예외 (무시): %s", exc)

    def _log_startup_banner(self) -> None:
        self.ctx.logger.info("============================================================")
        for line in self.profile.startup_banner_lines:
            self.ctx.logger.info(line)
        self.ctx.logger.info("============================================================")

    def _migrate_sqlite(self) -> None:
        try:
            migrate_legacy_json_to_sqlite(self.profile.migration_base_dir)
        except Exception as exc:
            self.ctx.logger.warning("SQLite 초기 마이그레이션 건너뜀: %s", exc)

    def _start_telegram_listener(self) -> None:
        controller = self.ctx.bot_controller
        self.ctx.telegram.start_command_listener(
            status_callback=controller.get_status_message,
            balance_callback=controller.get_balance_message,
            panic_callback=controller.execute_panic_sell,
            pause_callback=controller.pause_bot,
            resume_callback=controller.resume_bot,
            diag_callback=controller.get_diagnostics_message,
            trades_callback=controller.get_trades_summary_message,
        )

    def _start_internal_api(self) -> None:
        internal_port = int(
            os.getenv(self.profile.internal_port_env_key, str(self.profile.internal_port_default))
        )
        # 내부 코어 API는 루프백(127.0.0.1)에만 바인딩해 외부 네트워크 직접 노출을 차단한다.
        self._web_server = DashboardWebServer(
            host="127.0.0.1",
            port=internal_port,
            data_provider=self.ctx.bot_controller.get_dashboard_data,
            action_handler=self.ctx.bot_controller.handle_web_action,
            config_provider=self.ctx.bot_controller.get_runtime_config,
            config_updater=self.ctx.bot_controller.update_runtime_config,
            title=self.profile.internal_api_title,
            is_api_only=True,
        )
        self._web_server.start()

    def _start_websockets(self) -> None:
        self.ctx.ws_client.start()
        if self.ctx.private_ws:
            self.ctx.private_ws.start()

    def _restore_strategy_cache(self) -> bool:
        cycle_ttl = self.ctx.interval_minutes * 60 - 30
        cached_strats, elapsed_sec, is_cache_valid = (
            self.ctx.strategy_cache_manager.get_valid_strategies(ttl=cycle_ttl)
        )
        if cached_strats:
            self.ctx.latest_strategies.update(cached_strats)
            try:
                exchange = self.ctx.create_exchange_client()
                held_markets = self.ctx.get_held_markets(exchange.get_balances(), exchange)
                self.ctx.bot_controller.restore_missing_position_strategies(held_markets)
            except Exception as exc:
                self.ctx.logger.debug(
                    "%s포지션 전략 복원 예외: %s",
                    self.profile.log_prefix,
                    exc,
                )
            self.ctx.logger.info(
                "📂 [전략 캐시 복원] 디스크에서 %d개 종목의 직전 분석 데이터를 대시보드에 즉시 복원했습니다.",
                len(cached_strats),
            )
        return not is_cache_valid

    def _start_scheduler(self, should_run_immediate: bool) -> None:
        interval_minutes = self.ctx.interval_minutes
        offset_sec = max(0, getattr(self.ctx, "cycle_offset_seconds", 0))
        cycle_ttl = interval_minutes * 60 - 30
        _, elapsed_sec, is_cache_valid = (
            self.ctx.strategy_cache_manager.get_valid_strategies(ttl=cycle_ttl)
        )

        if is_cache_valid:
            remaining_sec = max(15, int(interval_minutes * 60 - elapsed_sec))
            first_run_time = datetime.now() + timedelta(seconds=remaining_sec)
            self.ctx.logger.info(
                "⚡ [스마트 캐시 유지] 직전 분석 후 %.0f초 경과 (5분 캔들 유효). "
                "중복 AI/REST 호출을 생략하고 %d초 후 다음 정기 분석을 시작합니다.",
                elapsed_sec,
                remaining_sec,
            )
        else:
            if offset_sec > 0:
                first_run_time = datetime.now() + timedelta(seconds=offset_sec)
                self.ctx.logger.info(
                    "⏰ [사이클 오프셋 적용] 타 거래소와의 API 호출 분산을 위해 %d초(%.1f분) 후 첫 정기 분석을 시작합니다.",
                    offset_sec,
                    offset_sec / 60.0,
                )
            else:
                first_run_time = datetime.now() + timedelta(minutes=interval_minutes)

        self._scheduler = BackgroundScheduler(timezone="Asia/Seoul")
        # 시스템 일시 부하나 WebSocket/I/O 경합으로 1~2초 지연 시 사이클이 누락(missed)되지 않도록
        # misfire_grace_time을 충분히 부여한다 (기본값 1초 -> 120초).
        cycle_grace_time = max(120, interval_minutes * 30)
        self._scheduler.add_job(
            self.ctx.run_cycle,
            "interval",
            minutes=interval_minutes,
            next_run_time=first_run_time,
            id=self.profile.scheduler_cycle_job_id,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=cycle_grace_time,
        )
        if self.ctx.retry_ai_entry_safety is not None:
            # 후보 심사 및 주문 스케줄과 별개로 제때 Provider 상태를 재검증한다.
            self._scheduler.add_job(
                self.ctx.retry_ai_entry_safety,
                "interval",
                minutes=5,
                next_run_time=datetime.now() + timedelta(seconds=15),
                id=f"{self.profile.exchange_key}_retry_ai_entry_safety",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
        self._scheduler.add_job(
            self.ctx.send_daily_morning_report,
            "cron",
            hour=9,
            minute=0,
            second=15,
            id=self.profile.scheduler_morning_job_id,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )
        # 무거운 일일 AI 리포트 3종은 09:00 정각 부하 집중 및 5분 매매 사이클 경합을 피하기 위해
        # 시차 분산(09:03 / 09:06 / 09:09 KST)하며, DISABLE_IN_BOT_DAILY_REPORTS=true 시 외부 워커로 분리한다.
        disable_in_bot_reports = os.getenv("DISABLE_IN_BOT_DAILY_REPORTS", "false").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if not disable_in_bot_reports:
            # 24시간 수동 종목 분석 보고서 스케줄러 (매일 오전 09:03:00 KST 실행 및 1시간 후 재시도 지원)
            run_24h_report_fn = getattr(self.ctx, "run_24h_analysis_report", None)
            if callable(run_24h_report_fn):
                report_24h_job_id = getattr(self.profile, "scheduler_24h_report_job_id", "") or f"{self.profile.exchange_key}_24h_analysis_report"
                retry_24h_job_id = f"{report_24h_job_id}_retry"

                def _wrapped_24h_report_runner(is_retry: bool = False) -> None:
                    """보고서 생성 실행 및 실패 시 1시간 후 1회성 재시도 등록."""
                    failed_items: list[str] = []
                    try:
                        res = run_24h_report_fn()
                        if isinstance(res, (list, tuple)) and len(res) == 2:
                            _, failed_items = res
                    except Exception as ex:
                        self.ctx.logger.error("24h 분석 보고서 실행 중 예외: %s", ex, exc_info=True)
                        failed_items = ["ALL"]

                    if not is_retry:
                        if failed_items:
                            retry_time = datetime.now() + timedelta(hours=1)
                            self.ctx.logger.warning(
                                "⚠️ [24h 분석 보고서] 미완료 종목(%s) 감지 -> 1시간 뒤(%s) 재시도 스케줄 등록",
                                ", ".join(failed_items),
                                retry_time.strftime("%H:%M:%S"),
                            )
                            if self._scheduler:
                                try:
                                    self._scheduler.add_job(
                                        _wrapped_24h_report_runner,
                                        "date",
                                        run_date=retry_time,
                                        id=retry_24h_job_id,
                                        args=[True],
                                        replace_existing=True,
                                        misfire_grace_time=600,
                                    )
                                except Exception as s_err:
                                    self.ctx.logger.error("24h 보고서 재시도 잡 등록 실패: %s", s_err)
                        else:
                            # 모두 성공한 경우 이전 남아있던 재시도 잡이 있다면 제거
                            if self._scheduler and self._scheduler.get_job(retry_24h_job_id):
                                try:
                                    self._scheduler.remove_job(retry_24h_job_id)
                                except Exception:
                                    pass

                self._scheduler.add_job(
                    _wrapped_24h_report_runner,
                    "cron",
                    hour=9,
                    minute=3,
                    second=0,
                    id=report_24h_job_id,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=600,
                )

            # 24시간 롤링 매매 성과 분석 리포트 AI 생성기 스케줄러 (매일 오전 09:06:00 KST 실행 및 지연 재시도 지원)
            self._register_daily_report_job_with_retry(
                runner=getattr(self.ctx, "run_daily_quant_report", None),
                job_id=getattr(self.profile, "scheduler_daily_quant_report_job_id", "") or f"{self.profile.exchange_key}_daily_quant_report",
                label="일일 퀀트 보고서",
                hour=9,
                minute=6,
                second=0,
            )

            # 통합형 외부 시장 환경 + 봇 대응 복기 리포트 AI 생성기 스케줄러 (매일 오전 09:09:00 KST 실행 및 지연 재시도 지원)
            self._register_daily_report_job_with_retry(
                runner=getattr(self.ctx, "run_market_context_report", None),
                job_id=getattr(self.profile, "scheduler_market_context_report_job_id", "") or f"{self.profile.exchange_key}_market_context_report",
                label="시장 환경 복기 보고서",
                hour=9,
                minute=9,
                second=0,
            )
            report_mode_desc = "매일 09:00 모닝 / 09:03·09:06·09:09 시차 분산 AI 리포트"
        else:
            report_mode_desc = "매일 09:00 모닝 리포트 (무거운 AI 리포트 3종은 외부 워커 분리)"
        self._scheduler.start()
        self.ctx.logger.info(
            "⏰ APScheduler 가동 완료 (%d분 주기 매매 및 %s)",
            interval_minutes,
            report_mode_desc,
        )

    def _register_daily_report_job_with_retry(
        self,
        runner: Callable[..., Any] | None,
        job_id: str,
        label: str,
        hour: int,
        minute: int,
        second: int,
    ) -> None:
        """일일 AI 리포트 크론 잡을 등록하고 실패·템플릿 폴백 시 최대 2회 지연 재시도를 예약한다."""
        if not callable(runner) or self._scheduler is None:
            return

        retry_job_id = f"{job_id}_retry"

        def _wrapped_runner(retry_count: int = 0) -> None:
            """리포트 생성 실행 및 필요 시 30분/1시간 후 단계별 재시도 잡 등록."""
            needs_retry = False
            retry_delay_minutes = 30
            try:
                res = runner()
                if isinstance(res, tuple) and len(res) >= 2:
                    # (success, needs_retry, retry_delay_minutes)
                    needs_retry = bool(res[1])
                    if len(res) >= 3 and isinstance(res[2], int):
                        retry_delay_minutes = res[2]
                elif hasattr(res, "needs_retry"):
                    needs_retry = bool(res.needs_retry)
                    retry_delay_minutes = int(getattr(res, "retry_delay_minutes", 30))
            except Exception as ex:
                self.ctx.logger.error("%s 생성 중 예외: %s", label, ex, exc_info=True)
                needs_retry = True
                retry_delay_minutes = 30 if retry_count == 0 else 60

            if needs_retry and retry_count < 2:
                next_retry_count = retry_count + 1
                # 반환된 retry_delay_minutes가 있으면 우선 사용하고 기본 30분/60분으로 폴백
                delay = retry_delay_minutes if retry_delay_minutes > 0 else (30 if next_retry_count == 1 else 60)
                retry_time = datetime.now() + timedelta(minutes=delay)
                self.ctx.logger.warning(
                    "⚠️ [%s] AI 생성 미완료(폴백 템플릿 발행됨) -> %d분 뒤(%s) 재시도 스케줄 등록 (시도 %d/2)",
                    label,
                    delay,
                    retry_time.strftime("%H:%M:%S"),
                    next_retry_count,
                )
                if self._scheduler:
                    try:
                        self._scheduler.add_job(
                            _wrapped_runner,
                            "date",
                            run_date=retry_time,
                            id=retry_job_id,
                            args=[next_retry_count],
                            replace_existing=True,
                            misfire_grace_time=600,
                        )
                    except Exception as s_err:
                        self.ctx.logger.error("%s 재시도 잡 등록 실패: %s", label, s_err)
            elif not needs_retry:
                if self._scheduler and self._scheduler.get_job(retry_job_id):
                    try:
                        self._scheduler.remove_job(retry_job_id)
                    except Exception:
                        pass

        self._scheduler.add_job(
            _wrapped_runner,
            "cron",
            hour=hour,
            minute=minute,
            second=second,
            id=job_id,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )

    def _run_initial_cycle_if_needed(self, should_run_immediate: bool) -> None:
        offset_sec = max(0, getattr(self.ctx, "cycle_offset_seconds", 0))
        # 오프셋이 설정된 경우 초기 즉시 실행을 건너뛰고 스케줄러의 first_run_time(offset 후)에 실행
        if not should_run_immediate or offset_sec > 0:
            return
        try:
            self.ctx.run_cycle()
        except Exception as exc:
            self.ctx.logger.error("초기 사이클 실행 중 오류: %s", exc)

    def _register_shutdown_handlers(self) -> None:
        signal.signal(signal.SIGINT, self._handle_exit)
        signal.signal(signal.SIGTERM, self._handle_exit)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, self._handle_exit)
        atexit.register(self._handle_exit)

    def _handle_exit(self, sig=None, frame=None) -> None:
        if self._is_exiting:
            return
        self._is_exiting = True
        prefix = self.profile.log_prefix
        self.ctx.logger.info(self.profile.shutdown_start_message)
        try:
            self.ctx.telegram.stop()
        except Exception as exc:
            self.ctx.logger.debug("%s텔레그램 종료 예외: %s", prefix, exc)
        try:
            self.ctx.ws_client.stop()
        except Exception as exc:
            self.ctx.logger.debug("%sWebSocket 종료 예외: %s", prefix, exc)
        if self.ctx.private_ws:
            try:
                self.ctx.private_ws.stop()
            except Exception as exc:
                self.ctx.logger.debug("%sPrivate WS 종료 예외: %s", prefix, exc)
        if self._web_server:
            try:
                self._web_server.stop()
            except Exception as exc:
                self.ctx.logger.debug("%s웹 대시보드 종료 예외: %s", prefix, exc)
        if self._scheduler:
            try:
                self._scheduler.shutdown(wait=False)
            except Exception as exc:
                self.ctx.logger.debug("%s스케줄러 종료 예외: %s", prefix, exc)
        stop_exit_worker = getattr(getattr(self.ctx, "realtime_engine", None), "stop_exit_worker", None)
        if callable(stop_exit_worker):
            try:
                stop_exit_worker()
            except Exception as exc:
                self.ctx.logger.debug("%s실시간 청산 워커 종료 예외: %s", prefix, exc)
        try:
            scope = getattr(self.profile, "exchange_key", "upbit").lower()
            MarketIntelligenceService.get_instance(exchange_scope=scope).stop_periodic_updater()
        except Exception as exc:
            self.ctx.logger.debug("%s정기 시장 분석 스레드 종료 예외: %s", prefix, exc)
        try:
            from db_manager import dispose_all_db_managers
            dispose_all_db_managers()
        except Exception as exc:
            self.ctx.logger.debug("%s데이터베이스 해제 예외: %s", prefix, exc)
        self.ctx.logger.info(self.profile.shutdown_complete_message)
        if sig is not None or not getattr(sys, "is_finalizing", lambda: False)():
            sys.exit(0)

    def _main_loop(self) -> None:
        last_hb_ts = 0.0
        last_ptp_check_ts = 0.0
        prefix = self.profile.log_prefix
        while True:
            try:
                now_ts = time.time()
                # WebSocket 수신 콜백은 큐만 적재하므로 주문·파일 작업은 메인 스레드에서 직렬화한다.
                drained = self.ctx.ws_client.drain_callbacks()
                if self.ctx.private_ws is not None:
                    self.ctx.private_ws.drain_order_events()
                    if self.ctx.reconcile_after_private_ws is not None:
                        try:
                            self.ctx.reconcile_after_private_ws()
                        except Exception as exc:
                            self.ctx.logger.debug(
                                "%sPrivate WebSocket 큐 복구 REST 대사 예외: %s",
                                prefix,
                                exc,
                            )
                # 분할익절 지정가 TTL(30초)은 5분 사이클을 기다리지 않고 5초 주기로 경량 점검한다.
                if now_ts - last_ptp_check_ts >= 5.0:
                    last_ptp_check_ts = now_ts
                    rt_engine = getattr(self.ctx, "realtime_engine", None)
                    clean_ptp = getattr(rt_engine, "clean_expired_partial_tp_orders", None)
                    if callable(clean_ptp):
                        try:
                            clean_ptp()
                        except Exception as exc:
                            self.ctx.logger.debug("%s분할익절 TTL 점검 예외: %s", prefix, exc)
                if now_ts - last_hb_ts >= 15.0:
                    self.ctx.update_heartbeat()
                    last_hb_ts = now_ts
                # 큐에 대기 중인 작업이 많았을 경우 즉시 추가 소화하고, 비어있을 때는 짧게 대기(50ms)하여 CPU 과열 방지 및 실시간성 확보
                drained_count = 0
                try:
                    drained_count = int(drained) if drained is not None else 0
                except (TypeError, ValueError):
                    drained_count = 0
                if drained_count < 200:
                    time.sleep(0.05)
            except (KeyboardInterrupt, SystemExit):
                self._handle_exit(None, None)
            except Exception as exc:
                if not self.profile.catch_main_loop_exceptions:
                    raise
                self.ctx.logger.error(
                    "%s메인 루프 예외 발생: %s",
                    prefix,
                    exc,
                    exc_info=True,
                )
                time.sleep(1)


def execute_daily_morning_report_shared(
    *,
    exchange_name: str,
    create_exchange_client: Callable[[], Any],
    risk_manager: Any,
    telegram: Any,
    logger: Any,
    build_analyzer: Callable[[], Any | None],
    web_port: int,
    now_str: str | None = None,
    calculate_total_equity: Callable[[dict[str, Any], Any], float] | None = None,
    get_held_markets: Callable[[dict[str, Any], Any], list[str]] | None = None,
    get_fear_and_greed_index: Callable[[], dict[str, Any]] | None = None,
) -> None:
    """업비트 매일 아침 09:00 KST 일일 결산 모닝 리포트를 생성 및 전송한다."""
    from risk_manager import (
        _fetch_held_prices as _default_held_prices,
    )
    from risk_manager import (
        calculate_total_equity as _default_calc_equity,
    )
    from risk_manager import (
        get_fear_and_greed_index as _default_fng,
    )
    from risk_manager import (
        get_held_markets as _default_held_markets,
    )
    from risk_manager import (
        get_kst_now_str as _default_kst_now,
    )

    if now_str is None:
        now_str = _default_kst_now()
    if calculate_total_equity is None:
        calculate_total_equity = _default_calc_equity
    if get_held_markets is None:
        get_held_markets = _default_held_markets
    if get_fear_and_greed_index is None:
        get_fear_and_greed_index = _default_fng

    logger.info("📊 [%s 아침 9시 일일 결산 브리핑 발송: %s]", exchange_name, now_str)

    try:
        exchange_client = create_exchange_client()
        fng = get_fear_and_greed_index()
        balances = exchange_client.get_balances()
        held_price_map = _default_held_prices(balances, exchange_client)
        total_equity = calculate_total_equity(balances, exchange_client, price_map=held_price_map)
        bot_equity = total_equity
        try:
            from position_guard import calculate_bot_equity
            bot_equity = calculate_bot_equity(balances, held_price_map)
        except Exception:
            pass
        krw_avail = balances.get("KRW", {}).get("balance", 0.0)

        daily_pnl_krw = bot_equity - risk_manager.daily_start_equity
        daily_pnl_pct = (
            (daily_pnl_krw / risk_manager.daily_start_equity) * 100.0
            if risk_manager.daily_start_equity > 0
            else 0.0
        )

        held_markets = get_held_markets(balances, exchange_client, price_map=held_price_map)
        held_names = [f"{exchange_client.get_korean_name(m)}({m.split('-')[-1]})" for m in held_markets]
        held_desc = ", ".join(held_names) if held_names else "없음 (100% 현금 보유)"

        # 24시간 롤링 퀀트 성과 분석 (수수료 잠식, 승률, 휩소 감지)
        quant_block = ""
        try:
            from confirmed_fill_performance import (
                format_24h_quant_telegram_block,
                get_24h_quant_summary,
            )
            q_summary = get_24h_quant_summary(exchange_name)
            quant_block = format_24h_quant_telegram_block(q_summary)
        except Exception as q_err:
            logger.debug("%s 24시간 퀀트 성과 요약 생성 예외: %s", exchange_name, q_err)

        ai_briefing = ""
        analyzer = build_analyzer()
        if analyzer is not None and hasattr(analyzer, "generate_market_briefing"):
            try:
                macro_diag = None
                try:
                    from market_intelligence import MarketIntelligenceService
                    scope = "upbit"
                    groq_intel = MarketIntelligenceService.get_instance(exchange_scope=scope).get_latest_intelligence(
                        max_age_sec=1200.0
                    )
                    if groq_intel:
                        macro_diag = {
                            "regime": groq_intel.get("regime", "NORMAL"),
                            "risk_score": groq_intel.get("risk_score", 40),
                            "summary": groq_intel.get("market_summary", ""),
                        }
                except Exception:
                    macro_diag = None

                if macro_diag is None:
                    candles_1h = exchange_client.get_candles(unit=60, count=30, market="KRW-BTC")
                    macro_diag = analyzer.diagnose_macro_regime(candles_1h, fng_index=fng)

                ai_comment = analyzer.generate_market_briefing(
                    exchange_name=exchange_name,
                    total_equity=bot_equity,
                    daily_pnl_krw=daily_pnl_krw,
                    daily_pnl_pct=daily_pnl_pct,
                    held_positions_desc=held_desc,
                    macro_diag=macro_diag,
                    fng_desc=fng.get("desc", ""),
                )
                if ai_comment:
                    ai_briefing = f"\n\n🤖 <b>[{exchange_name} AI 종합 시황 브리핑]</b>\n{ai_comment}"
            except Exception as e:
                logger.debug("%s AI 브리핑 생성 예외: %s", exchange_name, e)

        telegram.send_message(
            f"🌅 <b>[{exchange_name} AI 퀀트 봇 - 09:00 KST 일일 성과 결산 브리핑]</b>\n\n"
            f"• <b>총 평가 자산:</b> {bot_equity:,.0f} KRW\n"
            f"• <b>금일 자산 변동:</b> {daily_pnl_krw:+,.0f} KRW ({daily_pnl_pct:+.2f}%)\n"
            f"• <b>금일 확정 실현 손익:</b> {risk_manager.realized_pnl_krw:+,.0f} KRW (총 {risk_manager.total_trades_today}회 거래)\n"
            f"• <b>가용 원화 잔고:</b> {krw_avail:,.0f} KRW\n"
            f"• <b>현재 보유 포지션:</b> {held_desc}\n"
            f"• <b>크립토 공포/탐욕 지수:</b> {fng['desc']}\n"
            f"{quant_block}\n\n"
            f"• <b>손익 집계 기준:</b> KST 자정(00:00) 리셋 기준\n"
            f"• <b>웹 대시보드:</b> <code>http://localhost:{web_port}</code>\n"
            f"• <b>기준 일시:</b> {now_str}"
            f"{ai_briefing}"
        )
    except Exception as e:
        logger.error("%s 모닝 리포트 발송 실패: %s", exchange_name, e)


def create_exchange_screener_shared(
    exchange_name: str,
    exchange: Any,
    *,
    get_env_setting: Callable[..., Any],
    min_change_rate_early: float,
    max_candidates_early: int,
) -> Any:
    """사이클마다 최신 env를 반영한 거래소별 스크리너를 생성한다."""
    from market_screener import MarketScreener

    is_momentum_enabled = get_env_setting(
        exchange_name, "MOMENTUM_BREAKOUT_ENABLED", default=True, type_cast=bool,
    )
    return MarketScreener(
        exchange,
        min_trade_value_krw=float(get_env_setting(exchange_name, "MIN_TRADE_VALUE", 1000000000, type_cast=float)),
        min_change_rate=float(get_env_setting(exchange_name, "MIN_CHANGE_RATE", 0.005, type_cast=float)),
        max_change_rate=float(get_env_setting(exchange_name, "MAX_CHANGE_RATE", 0.06, type_cast=float)),
        enable_early_breakout=is_momentum_enabled,
        early_breakout_min_change_rate=min_change_rate_early,
        early_breakout_max_candidates=max_candidates_early,
    )

