"""통합형 「외부 시장 환경 + 봇 대응 복기」 일일 리포트 생성기.

- 읽기 전용 관찰자 모듈로, 실매매 의사결정·주문·포지션 상태에 일체 개입하지 않습니다.
- 외부 시장 지표(BTC 24h 변동, 해외 시세·환율·김치 프리미엄, 거시경제 캘린더,
  공포·탐욕 지수, 글로벌 선물 펀딩비·미결제약정)와 거래소별 봇 내부 데이터
  (MarketIntelligence 레짐, strategy_decisions 차단 사유, trade_memory 확정 체결)를
  결합해 'reports/market_context_report_{YYYYMMDD}.md'를 생성합니다.
- Groq -> Gemini Flash -> 로컬 Ollama -> 정량 팩트 템플릿 순으로 안전하게 폴백합니다.
- 거래소별 DB·캐시 경로 격리 원칙(upbit / bithumb 분리)을 엄격히 준수합니다.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from daily_quant_reporter import (  # noqa: E402
    DEFAULT_ENABLED_EXCHANGES,
    EXCHANGE_LABELS,
    GEMINI_FLASH_CANDIDATE_MODELS,
    GROQ_CANDIDATE_MODELS,
    GenerationOutcome,
    analyze_exchange_data,
    fetch_btc_macro,
    get_enabled_exchanges,
)
from external_macro_briefing import (  # noqa: E402
    calculate_kimchi_premium_pct,
    classify_kimchi_premium_status,
    evaluate_macro_calendar,
    fetch_global_btc_usd_price,
    fetch_usd_krw_rate,
)
from state_store import load_json_with_backup_recovery  # noqa: E402

logger = logging.getLogger(__name__)

KST = datetime.timezone(datetime.timedelta(hours=9))
REPORTS_DIR = PROJECT_ROOT / "reports"
DATA_DIR = PROJECT_ROOT / "data"


def _get_exchange_db_path(exchange: str) -> Path:
    """거래소별 격리된 SQLite DB 경로를 반환한다."""
    if exchange == "upbit":
        return DATA_DIR / "upbit" / "trading.db"
    return DATA_DIR / "trading.db"


def _get_exchange_data_dir(exchange: str) -> Path:
    """거래소별 격리된 상태 파일 디렉터리를 반환한다."""
    return DATA_DIR / exchange


def fetch_fear_and_greed(timeout: float = 4.0) -> dict[str, Any]:
    """Alternative.me 공개 API에서 공포·탐욕 지수(금일/전일)를 읽기 전용으로 조회한다."""
    url = "https://api.alternative.me/fng/?limit=2"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as res:
            payload = json.loads(res.read().decode("utf-8"))
        items = payload.get("data") or []
        if items:
            today_item = items[0]
            prev_item = items[1] if len(items) > 1 else None
            val = int(today_item["value"])
            prev_val = int(prev_item["value"]) if prev_item and "value" in prev_item else None
            return {
                "available": True,
                "value": val,
                "classification": str(today_item.get("value_classification") or ""),
                "prev_value": prev_val,
                "delta": (val - prev_val) if prev_val is not None else None,
            }
    except Exception as exc:
        logger.debug(f"공포·탐욕 지수 조회 예외 (폴백): {exc}")
    return {"available": False, "value": None, "classification": "", "prev_value": None, "delta": None}


def fetch_binance_derivatives_metrics(timeout: float = 4.0) -> dict[str, Any]:
    """바이낸스 선물 공개 API에서 BTCUSDT 펀딩비 및 미결제약정(OI)을 읽기 전용으로 조회한다."""
    result: dict[str, Any] = {
        "available": False,
        "funding_rate_pct": None,
        "open_interest_btc": None,
    }
    try:
        fr_resp = requests.get(
            "https://fapi.binance.com/fapi/v1/fundingRate",
            params={"symbol": "BTCUSDT", "limit": 1},
            timeout=timeout,
        )
        if fr_resp.status_code == 200:
            fr_list = fr_resp.json()
            if isinstance(fr_list, list) and fr_list:
                result["funding_rate_pct"] = round(float(fr_list[-1]["fundingRate"]) * 100.0, 4)
                result["available"] = True
    except Exception as exc:
        logger.debug(f"바이낸스 펀딩비 조회 예외 (폴백): {exc}")

    try:
        oi_resp = requests.get(
            "https://fapi.binance.com/fapi/v1/openInterest",
            params={"symbol": "BTCUSDT"},
            timeout=timeout,
        )
        if oi_resp.status_code == 200:
            oi_data = oi_resp.json()
            if isinstance(oi_data, dict) and "openInterest" in oi_data:
                result["open_interest_btc"] = round(float(oi_data["openInterest"]), 2)
                result["available"] = True
    except Exception as exc:
        logger.debug(f"바이낸스 미결제약정 조회 예외 (폴백): {exc}")

    return result


def collect_external_market_context(
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    primary_exchange: str = "upbit",
) -> dict[str, Any]:
    """외부 시장 지표(BTC 시세, 김프, 환율, 거시 일정, 공포탐욕, 선물 수급)를 종합 수집한다."""
    btc_macro = fetch_btc_macro(start_dt, end_dt)
    fng = fetch_fear_and_greed()
    derivatives = fetch_binance_derivatives_metrics()

    # 거래소별 브리핑 캐시가 있으면 우선 참조해 불필요한 외부 호출을 줄이고, 없으면 실시간 조회로 보완한다.
    briefing_path = _get_exchange_data_dir(primary_exchange) / "external_macro_briefing.json"
    cached_briefing = load_json_with_backup_recovery(str(briefing_path), default=None)
    if not isinstance(cached_briefing, dict):
        cached_briefing = {}

    global_btc_usd = cached_briefing.get("global_btc_usd")
    global_btc_source = cached_briefing.get("global_btc_source", "")
    if not global_btc_usd:
        global_btc_usd, global_btc_source = fetch_global_btc_usd_price()

    usd_krw_rate = cached_briefing.get("usd_krw_rate")
    fx_source = cached_briefing.get("fx_source", "")
    if not usd_krw_rate:
        usd_krw_rate, fx_source = fetch_usd_krw_rate()

    krw_btc_price = cached_briefing.get("krw_btc_price") or btc_macro.get("close")
    kimchi_pct = calculate_kimchi_premium_pct(krw_btc_price, global_btc_usd, usd_krw_rate)
    kimchi_status, kimchi_label = classify_kimchi_premium_status(kimchi_pct)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    calendar = evaluate_macro_calendar(now_utc=now_utc)

    return {
        "btc_macro": btc_macro,
        "krw_btc_price": krw_btc_price,
        "global_btc_usd": global_btc_usd,
        "global_btc_source": global_btc_source or "-",
        "usd_krw_rate": usd_krw_rate,
        "fx_source": fx_source or "-",
        "kimchi_premium_pct": kimchi_pct,
        "kimchi_status": kimchi_status,
        "kimchi_label": kimchi_label,
        "fear_and_greed": fng,
        "derivatives": derivatives,
        "calendar": calendar,
        "cached_mood": cached_briefing.get("mood", "NEUTRAL"),
        "cached_summary_ko": cached_briefing.get("summary_ko", ""),
        "cached_watch_point_ko": cached_briefing.get("watch_point_ko", ""),
    }


def _normalize_block_reason(raw_reason: str) -> str:
    """긴 차단 사유 문자열에서 핵심 카테고리 라벨만 추출한다."""
    text = str(raw_reason or "").strip()
    if not text:
        return "기타 사유"
    # 파이프(|)로 연결된 복합 사유는 첫 번째 핵심 사유를 우선 분류
    head = text.split("|", 1)[0].strip()
    for sep in (":", "("):
        if sep in head:
            head = head.split(sep, 1)[0].strip()
    return head[:60] if head else "기타 사유"


def analyze_bot_decisions(db_path: Path, start_str: str, end_str: str) -> dict[str, Any]:
    """SQLite strategy_decisions 테이블에서 기간 내 봇 의사결정·차단 사유를 읽기 전용 집계한다."""
    empty: dict[str, Any] = {
        "available": False,
        "total_decisions": 0,
        "action_counts": {},
        "policy_mode_counts": {},
        "top_block_reasons": [],
    }
    if not db_path.exists():
        return empty

    try:
        # KST 기준 입력 문자열을 Unix 타임스탬프로 변환해 decision_ts와 비교한다.
        start_dt = datetime.datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        end_dt = datetime.datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        start_ts = start_dt.timestamp()
        end_ts = end_dt.timestamp()

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """
            SELECT action, policy_mode, block_reasons_json
            FROM strategy_decisions
            WHERE decision_ts >= ? AND decision_ts <= ?
            """,
            (start_ts, end_ts),
        )
        rows = cur.fetchall()
        conn.close()
    except Exception as exc:
        logger.warning(f"strategy_decisions 조회 예외 ({db_path}): {exc}")
        return empty

    action_counter: Counter[str] = Counter()
    policy_counter: Counter[str] = Counter()
    reason_counter: Counter[str] = Counter()

    for row in rows:
        action = str(row["action"] or "UNKNOWN").upper()
        policy = str(row["policy_mode"] or "UNKNOWN").upper()
        action_counter[action] += 1
        policy_counter[policy] += 1

        raw_reasons = row["block_reasons_json"]
        if raw_reasons:
            try:
                parsed = json.loads(raw_reasons)
                if isinstance(parsed, list):
                    for item in parsed:
                        label = _normalize_block_reason(str(item))
                        reason_counter[label] += 1
            except Exception:
                pass

    return {
        "available": True,
        "total_decisions": len(rows),
        "action_counts": dict(action_counter.most_common()),
        "policy_mode_counts": dict(policy_counter.most_common()),
        "top_block_reasons": reason_counter.most_common(5),
    }


def collect_exchange_bot_reaction(
    exchange: str,
    start_str: str,
    end_str: str,
) -> dict[str, Any]:
    """특정 거래소의 봇 레짐, 의사결정 차단 통계, 확정 체결 성과를 격리 수집한다."""
    data_dir = _get_exchange_data_dir(exchange)
    db_path = _get_exchange_db_path(exchange)

    intel = load_json_with_backup_recovery(str(data_dir / "market_intelligence.json"), default=None)
    if not isinstance(intel, dict):
        intel = {}

    decisions = analyze_bot_decisions(db_path, start_str, end_str)
    trades = analyze_exchange_data(db_path, start_str, end_str)

    return {
        "exchange": exchange,
        "label": EXCHANGE_LABELS.get(exchange, (exchange, exchange))[1],
        "intelligence": {
            "regime": intel.get("regime", "N/A"),
            "risk_score": intel.get("risk_score", "N/A"),
            "recommended_cash_ratio": intel.get("recommended_cash_ratio", "N/A"),
            "market_summary": intel.get("market_summary", ""),
            "action_guideline": intel.get("action_guideline", ""),
        },
        "decisions": decisions,
        "trades": trades,
    }


class MarketContextReportGenerator:
    """통합형 「외부 시장 환경 + 봇 대응 복기」 리포트 생성기."""

    def __init__(
        self,
        output_dir: Path | str | None = None,
        gemini_api_key: str | None = None,
        groq_api_key: str | None = None,
        enabled_exchanges: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.output_dir = Path(output_dir or REPORTS_DIR)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if enabled_exchanges is None:
            self.enabled_exchanges = get_enabled_exchanges()
        else:
            parsed = [
                str(ex).strip().lower()
                for ex in enabled_exchanges
                if str(ex).strip().lower() in DEFAULT_ENABLED_EXCHANGES
            ]
            self.enabled_exchanges = list(dict.fromkeys(parsed)) or list(DEFAULT_ENABLED_EXCHANGES)

        self._gemini_api_key = (
            (
                os.getenv("UPBIT_GEMINI_API_KEY", "").strip()
                or os.getenv("BITHUMB_GEMINI_API_KEY", "").strip()
            )
            if gemini_api_key is None
            else gemini_api_key.strip()
        )
        self._groq_api_key = (
            (
                os.getenv("UPBIT_GROQ_API_KEY", "").strip()
                or os.getenv("BITHUMB_GROQ_API_KEY", "").strip()
            )
            if groq_api_key is None
            else groq_api_key.strip()
        )

    def _call_gemini_flash(self, prompt: str, timeout: float = 20.0) -> tuple[str | None, str]:
        if not self._gemini_api_key:
            return None, "NO_API_KEY"
        for model in GEMINI_FLASH_CANDIDATE_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={self._gemini_api_key}"
            try:
                resp = requests.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
                    },
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    candidates = payload.get("candidates", [])
                    if candidates:
                        finish_reason = str(candidates[0].get("finishReason") or "STOP").upper()
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts:
                            text = parts[0].get("text", "").strip()
                            if finish_reason == "STOP" and len(text) >= 400 and "## 3." in text:
                                return text, model
                            logger.info(
                                f"[Gemini Flash] 모델 {model} 응답 불완전(finish={finish_reason}, len={len(text)}) -> 다음 모델 시도"
                            )
            except Exception as exc:
                logger.info(f"[Gemini Flash] 모델 {model} 호출 예외: {exc}")
        return None, "GEMINI_FLASH_FAILED"

    def _record_groq_telemetry(
        self,
        *,
        model: str,
        success: bool,
        latency_sec: float,
        error_kind: str = "",
        status_code: int | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        """시장 환경 리포트의 Groq 폴백 호출을 텔레메트리에 기록한다."""
        try:
            try:
                from groq_telemetry import GroqTelemetry
            except ImportError:
                from src.groq_telemetry import GroqTelemetry
            scope = "upbit" if "upbit" in self.enabled_exchanges else (
                self.enabled_exchanges[0] if self.enabled_exchanges else "upbit"
            )
            u = usage if isinstance(usage, dict) else {}
            p_tok = int(u.get("prompt_tokens", 0) or 0)
            c_tok = int(u.get("completion_tokens", 0) or 0)
            t_tok = int(u.get("total_tokens", 0) or (p_tok + c_tok))
            GroqTelemetry.record_call(
                exchange_scope=scope,
                model=model,
                success=success,
                latency_sec=latency_sec,
                task="market_context_report",
                error_kind=error_kind,
                status_code=status_code,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
            )
        except Exception:
            pass

    def _call_groq(self, prompt: str, timeout: float = 15.0) -> tuple[str | None, str]:
        if not self._groq_api_key:
            return None, "NO_API_KEY"
        headers = {
            "Authorization": f"Bearer {self._groq_api_key}",
            "Content-Type": "application/json",
        }
        for model in GROQ_CANDIDATE_MODELS:
            start_ts = time.time()
            try:
                resp = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [
                            {
                                "role": "system",
                                "content": "당신은 암호화폐 거시시장 및 퀀트 시스템 수석 분석가입니다. 제공된 팩트 수치만 바탕으로 한국어 마크다운 보고서를 작성하세요.",
                            },
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 4096,
                    },
                    timeout=timeout,
                )
                latency = time.time() - start_ts
                if resp.status_code == 200:
                    data = resp.json()
                    usage = data.get("usage")
                    choices = data.get("choices", [])
                    if choices:
                        content = choices[0].get("message", {}).get("content", "").strip()
                        if len(content) >= 200:
                            self._record_groq_telemetry(
                                model=model,
                                success=True,
                                latency_sec=latency,
                                status_code=200,
                                usage=usage,
                            )
                            return content, model
                    self._record_groq_telemetry(
                        model=model,
                        success=False,
                        latency_sec=latency,
                        error_kind="EMPTY_OR_SHORT_CONTENT",
                        status_code=200,
                        usage=usage,
                    )
                else:
                    err_kind = "RATE_LIMIT_EXCEEDED" if resp.status_code == 429 else (
                        "MODEL_NOT_FOUND" if resp.status_code == 404 else f"HTTP_{resp.status_code}"
                    )
                    self._record_groq_telemetry(
                        model=model,
                        success=False,
                        latency_sec=latency,
                        error_kind=err_kind,
                        status_code=resp.status_code,
                    )
            except Exception as exc:
                self._record_groq_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    error_kind="NETWORK_ERROR",
                )
                logger.info(f"[Groq 폴백] 모델 {model} 예외: {exc}")
        return None, "GROQ_FAILED"

    def _call_local_llm(self, prompt: str, timeout: float = 45.0) -> tuple[str | None, str]:
        try:
            from local_llm_provider import LocalLLMProvider

            provider = LocalLLMProvider(timeout=timeout)
            if not provider.is_available():
                return None, "LOCAL_LLM_UNAVAILABLE"
            res = provider.complete_text(
                prompt,
                system_instruction="당신은 암호화폐 거시시장 및 퀀트 시스템 수석 분석가입니다. 제공된 팩트 수치만 바탕으로 한국어 마크다운 보고서를 작성하세요.",
                timeout=timeout,
                temperature=0.2,
                max_tokens=3072,
                task="market_context_report",
            )
            if res.success and isinstance(res.value, str) and len(res.value.strip()) >= 200:
                return res.value.strip(), res.model
            return None, f"LOCAL_LLM_{res.error_kind or 'FAILED'}"
        except Exception as exc:
            logger.info(f"[로컬 LLM 폴백] 예외: {exc}")
            return None, "LOCAL_LLM_EXCEPTION"

    def _build_prompt(
        self,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        external_ctx: dict[str, Any],
        bot_reactions: dict[str, dict[str, Any]],
    ) -> str:
        """외부 시장 팩트와 거래소별 봇 대응 데이터를 결합한 AI 프롬프트를 생성한다."""
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        gen_time = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")

        btc = external_ctx["btc_macro"]
        fng = external_ctx["fear_and_greed"]
        deriv = external_ctx["derivatives"]
        cal = external_ctx["calendar"]

        fng_text = (
            f"{fng['value']} ({fng['classification']}, 전일 대비 {fng['delta']:+d})"
            if fng.get("available") and fng.get("delta") is not None
            else (f"{fng['value']} ({fng['classification']})" if fng.get("available") else "조회 불가")
        )
        fr_text = f"{deriv['funding_rate_pct']:+.4f}%" if deriv.get("funding_rate_pct") is not None else "조회 불가"
        oi_text = f"{deriv['open_interest_btc']:,.2f} BTC" if deriv.get("open_interest_btc") is not None else "조회 불가"
        usd_btc_text = f"${external_ctx['global_btc_usd']:,.2f}" if external_ctx.get("global_btc_usd") else "조회 불가"
        fx_text = f"{external_ctx['usd_krw_rate']:,.2f} KRW/USD" if external_ctx.get("usd_krw_rate") else "조회 불가"

        upcoming_lines = []
        for ev in (cal.get("upcoming_events_24h") or [])[:5]:
            fc = f", 예상 {ev['forecast']}" if ev.get("forecast") else ""
            pv = f", 이전 {ev['previous']}" if ev.get("previous") else ""
            upcoming_lines.append(
                f"  - {ev.get('timestamp_kst', '')} | [{ev.get('impact', '')}] {ev.get('name', '')} ({ev.get('minutes_until', '')}분 후{fc}{pv})"
            )
        upcoming_block = "\n".join(upcoming_lines) if upcoming_lines else "  - 향후 24시간 내 주요 HIGH 거시 이벤트 없음"

        bot_blocks = []
        for ex in self.enabled_exchanges:
            br = bot_reactions.get(ex)
            if not br:
                continue
            intel = br["intelligence"]
            dec = br["decisions"]
            tr = br["trades"]
            top_reasons = ", ".join(f"{r}({c}회)" for r, c in dec.get("top_block_reasons", [])) or "없음"
            trade_summary = (
                f"체결 {tr['total_trades']}건 (승 {tr['win_trades']} / 패 {tr['loss_trades']}, "
                f"승률 {tr['win_rate']:.1f}%, 실현손익 {tr['total_pnl']:+,.1f} KRW, MDD {tr['mdd_pct']:.2f}%)"
                if tr
                else "확정 체결 DB 기록 없음"
            )
            bot_blocks.append(
                f"""### [{br['label']}]
- 거시 레짐(MarketIntelligence): {intel['regime']} (위험도 {intel['risk_score']}/100, 권장 현금비중 {intel['recommended_cash_ratio']})
- 레짐 요약: {intel['market_summary'] or '없음'}
- 24h 전략 의사결정 총수: {dec['total_decisions']:,}건 | 액션 분포: {dec['action_counts']} | 정책모드: {dec['policy_mode_counts']}
- 주요 진입 차단 사유 TOP 5: {top_reasons}
- 24h 확정 체결 성과: {trade_summary}"""
            )
        bot_section = "\n\n".join(bot_blocks)

        return f"""당신은 암호화폐 거시경제·파생상품 분석가이자 AI 퀀트 트레이딩 시스템 수석 리뷰어입니다.
아래 확정 팩트 데이터를 바탕으로 **「통합형 외부 시장 환경 + 봇 대응 복기 리포트」**를 한국어 마크다운으로 작성하세요.
제공되지 않은 수치를 임의로 지어내지 말고, 조회 불가 항목은 그대로 명시하세요.

[기준 정보]
- 리포트 제목: # 통합형 외부 시장 환경 + 봇 대응 복기 리포트
- 생성 시각: {gen_time}
- 분석 기간: {start_str} ~ {end_str} KST (24시간 롤링)
- 활성 거래소: {', '.join(EXCHANGE_LABELS[e][1] for e in self.enabled_exchanges if e in EXCHANGE_LABELS)}

[1. 외부 시장 및 거시경제 데이터]
- 국내 BTC (KRW): 시가 {btc['open']:,.0f}원 / 고가 {btc['high']:,.0f}원 / 저가 {btc['low']:,.0f}원 / 종가 {btc['close']:,.0f}원 ({btc['change_pct']:+.2f}%)
- 시간대별 주요 급변동(±0.5%↑): {btc['summary']}
- 해외 BTC (USD): {usd_btc_text} (출처: {external_ctx['global_btc_source']})
- 원/달러 환율: {fx_text} (출처: {external_ctx['fx_source']})
- 김치 프리미엄: {external_ctx['kimchi_label']}
- 공포·탐욕 지수(FnG): {fng_text}
- 바이낸스 BTCUSDT 선물 펀딩비: {fr_text} | 미결제약정(OI): {oi_text}
- 24시간 내 예정 거시경제 일정:
{upcoming_block}

[2. 거래소별 봇 레짐 및 대응 실적]
{bot_section}

[필수 리포트 목차]
## 1. 오늘의 외부 시장 환경 요약 (가격·환율·김프·파생수급)
## 2. 주요 거시경제 일정 및 변동성 타임라인 분석
## 3. 거래소별 봇 레짐 판단 및 진입 차단·체결 복기
## 4. 종합 평가: 외부 환경 대비 봇 대응이 적절했는가? (잘 방어한 점 / 보수·공격적 아쉬움 / 내일 주의 포인트)
"""

    def _generate_template_report(
        self,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        external_ctx: dict[str, Any],
        bot_reactions: dict[str, dict[str, Any]],
    ) -> str:
        """LLM 모두 실패 시 확정 수치 팩트만으로 안전하게 폴백 리포트를 생성한다."""
        gen_time = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        btc = external_ctx["btc_macro"]
        fng = external_ctx["fear_and_greed"]
        deriv = external_ctx["derivatives"]
        cal = external_ctx["calendar"]

        fng_str = (
            f"{fng['value']} ({fng['classification']})"
            if fng.get("available")
            else "조회 불가"
        )
        fr_str = f"{deriv['funding_rate_pct']:+.4f}%" if deriv.get("funding_rate_pct") is not None else "조회 불가"
        oi_str = f"{deriv['open_interest_btc']:,.2f} BTC" if deriv.get("open_interest_btc") is not None else "조회 불가"
        usd_btc_str = f"${external_ctx['global_btc_usd']:,.2f}" if external_ctx.get("global_btc_usd") else "조회 불가"
        fx_str = f"{external_ctx['usd_krw_rate']:,.2f} KRW" if external_ctx.get("usd_krw_rate") else "조회 불가"

        lines = [
            "# 통합형 외부 시장 환경 + 봇 대응 복기 리포트",
            f"**생성 시각:** {gen_time}",
            f"**분석 기간:** {start_str} ~ {end_str} KST (24시간 롤링)",
            "",
            "---",
            "",
            "## 1. 오늘의 외부 시장 환경 요약",
            f"* **국내 BTC (KRW):** {btc['open']:,.0f}원 → {btc['close']:,.0f}원 (**{btc['change_pct']:+.2f}%**, 고가 {btc['high']:,.0f}원 / 저가 {btc['low']:,.0f}원)",
            f"* **해외 BTC / 환율 / 김치 프리미엄:** {usd_btc_str} / {fx_str} / **{external_ctx['kimchi_label']}**",
            f"* **시간대별 급변동 구간:** {btc['summary']}",
            f"* **공포·탐욕 지수:** {fng_str}",
            f"* **글로벌 선물 지표(바이낸스 BTCUSDT):** 펀딩비 {fr_str} | 미결제약정(OI) {oi_str}",
            "",
            "## 2. 주요 거시경제 일정 (향후 24시간)",
        ]

        upcoming = cal.get("upcoming_events_24h") or []
        if upcoming:
            for ev in upcoming[:5]:
                lines.append(
                    f"* **{ev.get('timestamp_kst', '')}** | [{ev.get('impact', '')}] {ev.get('name', '')} "
                    f"(약 {ev.get('minutes_until', '')}분 후)"
                )
        else:
            lines.append("* 향후 24시간 내 예정된 주요 거시경제 이벤트가 없습니다.")

        lines.extend(["", "## 3. 거래소별 봇 레짐 판단 및 대응 복기"])
        for ex in self.enabled_exchanges:
            br = bot_reactions.get(ex)
            if not br:
                continue
            intel = br["intelligence"]
            dec = br["decisions"]
            tr = br["trades"]
            lines.append(f"### {br['label']}")
            lines.append(
                f"* **거시 레짐:** `{intel['regime']}` (위험도 {intel['risk_score']}/100, 권장 현금비중 {intel['recommended_cash_ratio']})"
            )
            lines.append(f"* **의사결정 집계:** 총 {dec['total_decisions']:,}건 (액션 분포: `{dec['action_counts']}`)")
            if dec["top_block_reasons"]:
                reasons_str = ", ".join(f"{r} ({c}회)" for r, c in dec["top_block_reasons"])
                lines.append(f"* **주요 진입 차단 사유:** {reasons_str}")
            if tr:
                lines.append(
                    f"* **확정 체결:** {tr['total_trades']}건 (승률 {tr['win_rate']:.1f}%, 실현손익 {tr['total_pnl']:+,.1f} KRW, MDD {tr['mdd_pct']:.2f}%)"
                )
            else:
                lines.append("* **확정 체결:** 기간 내 체결 기록 없음")
            lines.append("")

        lines.extend([
            "## 4. 종합 평가",
            "* 외부 변동성 및 거시 일정 대기 구간에서 각 거래소 봇의 레짐·하드게이트 필터가 독립적으로 작동했습니다.",
            "",
            "> [!NOTE]",
            "> 본 리포트는 외부 AI API 일시 불가로 인해 수집된 확정 팩트 기반 템플릿으로 생성되었습니다.",
            "",
        ])
        return "\n".join(lines)

    def generate(
        self,
        start_dt: datetime.datetime | None = None,
        end_dt: datetime.datetime | None = None,
    ) -> GenerationOutcome:
        """통합형 외부 시장 + 봇 대응 복기 리포트를 생성해 원자적으로 저장한다."""
        now = datetime.datetime.now(KST).replace(tzinfo=None)
        if end_dt is None:
            if now.hour < 9:
                end_dt = datetime.datetime(now.year, now.month, now.day, 8, 59, 59) - datetime.timedelta(days=1)
                start_dt = end_dt - datetime.timedelta(days=1) + datetime.timedelta(seconds=1)
            else:
                end_dt = datetime.datetime(now.year, now.month, now.day, 8, 59, 59)
                start_dt = end_dt - datetime.timedelta(days=1) + datetime.timedelta(seconds=1)
        elif start_dt is None:
            start_dt = end_dt - datetime.timedelta(days=1) + datetime.timedelta(seconds=1)

        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

        primary_ex = "upbit" if "upbit" in self.enabled_exchanges else self.enabled_exchanges[0]
        external_ctx = collect_external_market_context(start_dt, end_dt, primary_exchange=primary_ex)

        bot_reactions: dict[str, dict[str, Any]] = {}
        for ex in self.enabled_exchanges:
            bot_reactions[ex] = collect_exchange_bot_reaction(ex, start_str, end_str)

        prompt = self._build_prompt(start_dt, end_dt, external_ctx, bot_reactions)

        content: str | None = None
        used_provider = "none"
        used_model = ""
        error_msg = ""

        content, used_model = self._call_groq(prompt, timeout=15.0)
        if content:
            used_provider = "groq"
        else:
            content, used_model = self._call_gemini_flash(prompt, timeout=20.0)
            if content:
                used_provider = "gemini_flash"
            else:
                content, used_model = self._call_local_llm(prompt, timeout=45.0)
                if content:
                    used_provider = "local_llm"
                else:
                    content = self._generate_template_report(start_dt, end_dt, external_ctx, bot_reactions)
                    used_provider = "template"
                    used_model = "deterministic_template"
                    error_msg = "Groq, Gemini Flash & Local LLM unavailable"

        filename = f"market_context_report_{end_dt.strftime('%Y%m%d')}.md"
        filepath = self.output_dir / filename

        tmp_file = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.output_dir, delete=False, encoding="utf-8") as tf:
                tf.write(content)
                tmp_file = tf.name
            os.replace(tmp_file, filepath)
        except Exception as exc:
            if tmp_file and os.path.exists(tmp_file):
                os.remove(tmp_file)
            return GenerationOutcome(
                success=False,
                used_provider=used_provider,
                used_model=used_model,
                report_filepath="",
                content="",
                error_message=f"File write error: {exc}",
            )

        return GenerationOutcome(
            success=True,
            used_provider=used_provider,
            used_model=used_model,
            report_filepath=str(filepath),
            content=content,
            error_message=error_msg,
        )
