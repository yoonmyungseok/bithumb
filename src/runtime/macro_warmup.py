"""거시 레짐 및 Groq 시장 분석 선제 웜업 위임 헬퍼.

`TradingCycleEngine.warmup_macro_regime()`의 본문 로직을 분리한 모듈이다.
`get_fear_and_greed_index` 등 `trading_runtime` 네임스페이스 의존성은
인자(`fetch_fng_index`)로 주입받아 기존 `mock.patch` 호환성을 보존한다.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Callable

from market_intelligence import MarketIntelligenceService

if TYPE_CHECKING:
    from gemini_analyzer import GeminiAnalyzer
    from runtime.models import ExchangeCycleProfile, TradingRuntimeContext


def run_macro_regime_warmup(
    *,
    profile: ExchangeCycleProfile,
    context: TradingRuntimeContext,
    analyzer: GeminiAnalyzer | None,
    fetch_fng_index: Callable[[], dict[str, Any]],
) -> None:
    """봇 기동 시 백그라운드로 거시 레짐 진단을 선제 웜업하여 첫 사이클 지연을 방지한다."""
    scope = profile.exchange_key.lower()
    try:
        # 1. Groq 정기 시장 분석기 가동 (15분 주기) 및 즉시 웜업 요청
        mi_service = MarketIntelligenceService.get_instance(exchange_scope=scope)
        if mi_service.is_available():
            def _fetch_data():
                ex = context.create_exchange_client()
                c1h = ex.get_candles(unit=60, count=50, market="KRW-BTC")
                c4h = ex.get_candles(unit=240, count=30, market="KRW-BTC") if hasattr(ex, "get_candles") else None
                fng_idx = fetch_fng_index()
                macro_regime_state = None
                orchestrator = getattr(context, "orchestrator", None)
                if orchestrator is not None and hasattr(orchestrator, "classify_macro_trend_regime"):
                    try:
                        macro_regime_state = orchestrator.classify_macro_trend_regime(ex)
                    except Exception as macro_exc:
                        context.logger.debug("Groq용 BTC 1D 거시 레짐 조회 예외 (무시): %s", macro_exc)
                return c1h, c4h, fng_idx, macro_regime_state

            interval_sec = float(os.getenv("GROQ_MARKET_UPDATE_INTERVAL_SEC", "900.0"))
            mi_service.start_periodic_updater(interval_sec=interval_sec, data_fetcher=_fetch_data)

            # 첫 사이클 대비 선제 비동기 갱신 트리거
            c1h, c4h, fng_idx, macro_regime_state = _fetch_data()
            mi_service.update_intelligence(
                c1h,
                c4h,
                fng_idx,
                background=True,
                macro_regime_state=macro_regime_state,
            )
            context.logger.info(f"⚡ [{scope.upper()}] Groq 시장 분석 백그라운드 웜업 및 정기 스레드 가동")
    except Exception as exc:
        context.logger.debug("Groq 시장 분석 웜업 예외 (무시): %s", exc)

    if analyzer is None or not hasattr(analyzer, "diagnose_macro_regime"):
        return
    try:
        exchange = context.create_exchange_client()
        candles_1h = exchange.get_candles(unit=60, count=50, market="KRW-BTC")
        fng = fetch_fng_index()
        if candles_1h:
            analyzer.diagnose_macro_regime(
                btc_candles_1h=candles_1h,
                fng_index=fng,
                background=True,
            )
            context.logger.info("🚀 [거시 레짐 선제 웜업] 백그라운드 AI 거시 진단 비동기 요청 완료")
    except Exception as exc:
        context.logger.debug("거시 레짐 선제 웜업 예외 (무시): %s", exc)


__all__ = ["run_macro_regime_warmup"]
