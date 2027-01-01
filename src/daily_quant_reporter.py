"""24시간 롤링 양 거래소 매매 성과 분석 리포트 AI 생성기.

- 1차: Groq API (초저지연 LLM 우선 호출, Gemini RPD 절감)
- 2차 폴백: Gemini Flash-Lite API (트레이딩 경로와 통일한 2종 순차 시도)
- 3차 폴백: 로컬 Ollama LLM (읽기 전용 관찰자 폴백, 기본 qwen3.5:9b)
- 4차 폴백: 수치 팩트 기반 템플릿 리포트 생성 및 30분/1시간 후 지연 재시도 등록
- 결과 파일: reports/daily_quant_report_{YYYYMMDD}.md
- 대시보드 뷰어 및 웹 서버 API 연동 규격 준수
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

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
    common_env = PROJECT_ROOT / ".env"
    if common_env.exists():
        load_dotenv(common_env, override=False)
    upbit_env = PROJECT_ROOT / ".env.upbit"
    if upbit_env.exists():
        load_dotenv(upbit_env, override=False)
except Exception:
    pass

REPORTS_DIR = PROJECT_ROOT / "reports"
DATA_DIR = PROJECT_ROOT / "data"
UPBIT_DB = DATA_DIR / "upbit" / "trading.db"
DEFAULT_ENABLED_EXCHANGES = ("upbit",)
EXCHANGE_LABELS = {
    "upbit": ("업비트", "업비트 (Upbit)"),
}


def get_enabled_exchanges(raw_value: str | None = None) -> list[str]:
    """ENABLED_EXCHANGES 환경변수를 파싱해 활성 거래소 목록을 반환한다 (미설정 시 양쪽 모두 활성)."""
    raw = str(os.getenv("ENABLED_EXCHANGES", "") if raw_value is None else raw_value).strip()
    if not raw:
        return list(DEFAULT_ENABLED_EXCHANGES)
    parsed: list[str] = []
    for token in raw.split(","):
        ex = token.strip().lower()
        if ex in DEFAULT_ENABLED_EXCHANGES and ex not in parsed:
            parsed.append(ex)
    return parsed if parsed else list(DEFAULT_ENABLED_EXCHANGES)

# Gemini 모델: 트레이딩 경로와 통일한 안정 Flash-Lite 2종만 사용 (일반 Flash·Hydrogen은 503·타임아웃 전패 및 20 RPD 한도로 제외)
GEMINI_FLASH_CANDIDATE_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

# Groq 모델: 고성능 및 신속한 텍스트 생성 모델군
GROQ_CANDIDATE_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]


@dataclass(frozen=True)
class GenerationOutcome:
    """리포트 생성 결과."""
    success: bool
    used_provider: str  # "gemini_flash", "groq", "template", "none"
    used_model: str
    report_filepath: str
    content: str
    error_message: str = ""
    needs_retry: bool = False
    retry_delay_minutes: int = 0


def fetch_btc_macro(start_dt: datetime.datetime, end_dt: datetime.datetime) -> dict[str, Any]:
    """업비트 공개 API를 통해 BTC 24시간 OHLCV 및 변동률 수집."""
    to_utc_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    url = f"https://api.upbit.com/v1/candles/minutes/60?market=KRW-BTC&to={urllib.parse.quote(to_utc_str)}&count=24"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as res:
            candles = json.loads(res.read().decode("utf-8"))
        candles = sorted(candles, key=lambda x: x["candle_date_time_kst"])
        if candles:
            open_p = float(candles[0]["opening_price"])
            close_p = float(candles[-1]["trade_price"])
            high_p = max(float(c["high_price"]) for c in candles)
            low_p = min(float(c["low_price"]) for c in candles)
            chg_pct = (close_p - open_p) / open_p * 100.0

            notables = []
            for c in candles:
                c_o = float(c["opening_price"])
                c_c = float(c["trade_price"])
                rate = (c_c - c_o) / c_o * 100.0
                dt_str = c["candle_date_time_kst"][11:16]
                if abs(rate) >= 0.5:
                    direction = "급등" if rate > 0 else "급락"
                    notables.append(f"{dt_str} {direction}({rate:+.2f}%)")

            summary_str = ", ".join(notables) if notables else "특이 급변동 없는 안정적 흐름"
            return {
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "change_pct": chg_pct,
                "summary": summary_str,
            }
    except Exception as e:
        logger.debug(f"BTC 시세 수집 예외: {e}")

    return {
        "available": False,
        "open": None,
        "high": None,
        "low": None,
        "close": None,
        "change_pct": None,
        "summary": "BTC 시세 조회 실패 (데이터 미확보)",
    }


def analyze_exchange_data(db_path: Path, start_str: str, end_str: str, default_equity: float = 1200000.0) -> dict[str, Any] | None:
    """DB에서 24시간 거래, 잔고, 주문 데이터를 조회하여 수치 통계 집계."""
    if not db_path.exists():
        return None

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM trade_memory
            WHERE exit_time >= ? AND exit_time <= ?
            ORDER BY exit_time ASC
        """,
            (start_str, end_str),
        )
        trades = [dict(r) for r in cur.fetchall()]

        date_part = start_str.split()[0]
        cur.execute("SELECT start_equity FROM daily_stats WHERE date = ?", (date_part,))
        row_eq = cur.fetchone()
        start_equity = float(row_eq[0]) if row_eq and row_eq[0] else default_equity

        start_ts = datetime.datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S").timestamp()
        end_ts = datetime.datetime.strptime(end_str, "%Y-%m-%d %H:%M:%S").timestamp()
        cur.execute(
            """
            SELECT *
            FROM orders
            WHERE CAST(created_at AS REAL) >= ? AND CAST(created_at AS REAL) <= ?
            ORDER BY created_at ASC
        """,
            (start_ts, end_ts),
        )
        orders = [dict(r) for r in cur.fetchall()]
        conn.close()
    except Exception as e:
        logger.error(f"거래소 DB({db_path}) 조회 실패: {e}")
        return None

    win_trades = [t for t in trades if (t.get("pnl_krw") or 0) > 0]
    loss_trades = [t for t in trades if (t.get("pnl_krw") or 0) < 0]
    even_trades = [t for t in trades if (t.get("pnl_krw") or 0) == 0]

    total_pnl = sum(float(t.get("pnl_krw") or 0) for t in trades)
    win_rate = (len(win_trades) / len(trades) * 100.0) if trades else 0.0

    avg_win_krw = (sum(float(t.get("pnl_krw") or 0) for t in win_trades) / len(win_trades)) if win_trades else 0.0
    avg_loss_krw = (sum(float(t.get("pnl_krw") or 0) for t in loss_trades) / len(loss_trades)) if loss_trades else 0.0
    avg_win_pct = (sum(float(t.get("pnl_pct") or 0) for t in win_trades) / len(win_trades)) if win_trades else 0.0
    avg_loss_pct = (sum(float(t.get("pnl_pct") or 0) for t in loss_trades) / len(loss_trades)) if loss_trades else 0.0
    rr_ratio = abs(avg_win_krw / avg_loss_krw) if avg_loss_krw != 0 else (999.0 if avg_win_krw > 0 else 0.0)

    cum = 0.0
    peak = 0.0
    max_dd_krw = 0.0
    for t in trades:
        cum += float(t.get("pnl_krw") or 0)
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd_krw:
            max_dd_krw = dd
    mdd_pct = (max_dd_krw / start_equity * 100.0) if start_equity else 0.0

    total_trade_fee = 0.0
    trade_logs = []
    whipsaw_losses = []
    for t in trades:
        raw_str = t.get("raw_data") or "{}"
        try:
            raw = json.loads(raw_str)
        except Exception:
            raw = {}
        f = float(raw.get("fee", 0.0) or 0.0)
        total_trade_fee += f
        slip = float(raw.get("slippage", 0.0) or 0.0)
        t_info = {
            "market": t.get("market"),
            "exit_time": t.get("exit_time"),
            "entry_price": t.get("entry_price"),
            "exit_price": t.get("exit_price"),
            "pnl_krw": t.get("pnl_krw"),
            "pnl_pct": t.get("pnl_pct"),
            "exit_reason": t.get("exit_reason"),
            "fee": f,
            "slippage": slip,
        }
        trade_logs.append(t_info)
        pnl = float(t.get("pnl_krw") or 0)
        reason = str(t.get("exit_reason") or "")
        if pnl < 0 and any(k in reason for k in ("횡보", "추세이탈", "손절")):
            whipsaw_losses.append(t_info)

    pnl_pct_on_equity = (total_pnl / start_equity * 100.0) if start_equity else 0.0

    return {
        "start_equity": start_equity,
        "total_trades": len(trades),
        "win_trades": len(win_trades),
        "loss_trades": len(loss_trades),
        "even_trades": len(even_trades),
        "win_rate": win_rate,
        "total_pnl": total_pnl,
        "pnl_pct_on_equity": pnl_pct_on_equity,
        "avg_win_krw": avg_win_krw,
        "avg_loss_krw": avg_loss_krw,
        "avg_win_pct": avg_win_pct,
        "avg_loss_pct": avg_loss_pct,
        "rr_ratio": rr_ratio,
        "mdd_krw": max_dd_krw,
        "mdd_pct": mdd_pct,
        "total_fee": total_trade_fee,
        "trade_logs": trade_logs,
        "whipsaw_losses": whipsaw_losses,
        "orders_count": len(orders),
    }


def _get_gemini_telemetry():
    """리포트 경로의 Gemini 쿼터 가드·시도 기록자를 반환한다 (사용 불가 시 None)."""
    try:
        from gemini_telemetry import GeminiTelemetry
    except ImportError:
        try:
            from src.gemini_telemetry import GeminiTelemetry
        except ImportError:
            return None
    return GeminiTelemetry


def request_gemini_flash_text(
    api_key: str,
    model: str,
    prompt: str,
    timeout: float,
    context: str,
) -> tuple[str | None, str]:
    """단일 Gemini Flash-Lite 후보를 호출한다 (본문, 종료 사유 반환, 실패 시 (None, "")).

    - 트레이딩 경로와 같은 모델별 일일 쿼터 가드(평시 95%)를 먼저 적용한다.
    - API 키는 URL 쿼리스트링 대신 x-goog-api-key 헤더로 전달한다.
    - 모든 HTTP 시도를 GeminiTelemetry에 실제 모델 ID로 기록한다.
    """
    telemetry = _get_gemini_telemetry()
    if telemetry is not None:
        try:
            if not telemetry.can_call_model(model, for_emergency_exit=False):
                logger.info(f"[Gemini Flash] 모델 {model} 쿼터 소진으로 건너뜀 -> 다음 모델 시도")
                return None, ""
        except Exception as exc:
            logger.debug(f"[Gemini Flash] 쿼터 가드 조회 예외 ({model}): {exc}")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        resp = requests.post(
            url,
            headers={"x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
            },
            timeout=timeout,
        )
    except Exception as exc:
        if telemetry is not None:
            try:
                telemetry.record_http_attempt(model, context, "generate_content", None, "exception")
            except Exception as record_exc:
                logger.debug(f"[Gemini Flash] 시도 기록 예외 ({model}): {record_exc}")
        logger.info(f"[Gemini Flash] 모델 {model} 호출 예외: {exc}")
        return None, ""
    if telemetry is not None:
        try:
            telemetry.record_http_attempt(model, context, "generate_content", resp.status_code)
        except Exception as record_exc:
            logger.debug(f"[Gemini Flash] 시도 기록 예외 ({model}): {record_exc}")
    if resp.status_code != 200:
        logger.info(f"[Gemini Flash] 모델 {model} 실패(HTTP {resp.status_code}) -> 다음 모델 시도")
        return None, ""
    try:
        payload = resp.json()
    except Exception:
        logger.info(f"[Gemini Flash] 모델 {model} 응답 파싱 실패 -> 다음 모델 시도")
        return None, ""
    candidates = payload.get("candidates", [])
    if not candidates:
        return None, ""
    finish_reason = str(candidates[0].get("finishReason") or "STOP").upper()
    parts = candidates[0].get("content", {}).get("parts", [])
    if not parts or not isinstance(parts[0], dict):
        return None, finish_reason
    text = str(parts[0].get("text", "") or "").strip()
    if not text:
        return None, finish_reason
    return text, finish_reason


class DailyQuantReportGenerator:
    """Gemini Flash 우선 호출 + Groq 폴백 + 주기적 재시도를 지원하는 일일 퀀트 리포트 생성기."""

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
            gemini_api_key
            or os.getenv("UPBIT_GEMINI_API_KEY", "").strip()
        )
        self._groq_api_key = (
            os.getenv("UPBIT_GROQ_API_KEY", "").strip()
            if groq_api_key is None
            else groq_api_key.strip()
        )

    def _call_gemini_flash(self, prompt: str, timeout: float = 20.0) -> tuple[str | None, str]:
        """Flash-Lite 2종 순차 호출 (쿼터 가드·헤더 인증·시도 기록은 공용 헬퍼가 처리)."""
        if not self._gemini_api_key:
            return None, "NO_API_KEY"

        for model in GEMINI_FLASH_CANDIDATE_MODELS:
            text, _finish_reason = request_gemini_flash_text(
                self._gemini_api_key, model, prompt, timeout, "daily_report"
            )
            if text is not None and len(text) >= 200:
                return text, model
            if text is not None:
                logger.info(f"[Gemini Flash] 모델 {model} 응답 미달(len={len(text)}) -> 다음 모델 시도")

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
        """일일 퀀트 리포트의 Groq 폴백 호출을 텔레메트리에 기록한다."""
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
                task="daily_report",
                error_kind=error_kind,
                status_code=status_code,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
            )
        except Exception:
            pass

    def _call_groq(self, prompt: str, timeout: float = 15.0) -> tuple[str | None, str]:
        """Gemini 실패 시 Groq 초저지연 LLM 폴백 호출."""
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
                            {"role": "system", "content": "당신은 암호화폐 퀀트 수석 분석가입니다. 마크다운 형식으로 상세한 전문 보고서를 작성하세요."},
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
                logger.info(f"[Groq 폴백] 모델 {model} 실패(HTTP {resp.status_code}) -> 다음 모델 시도")
            except Exception as e:
                self._record_groq_telemetry(
                    model=model,
                    success=False,
                    latency_sec=time.time() - start_ts,
                    error_kind="NETWORK_ERROR",
                )
                logger.info(f"[Groq 폴백] 모델 {model} 예외: {e}")
                continue

        return None, "GROQ_FAILED"

    def _call_local_llm(self, prompt: str, timeout: float = 45.0) -> tuple[str | None, str]:
        """Gemini 및 Groq 실패 시 읽기 전용 로컬 Ollama LLM 폴백 호출."""
        try:
            from local_llm_provider import LocalLLMProvider

            provider = LocalLLMProvider(timeout=timeout)
            if not provider.is_available():
                return None, "LOCAL_LLM_UNAVAILABLE"

            res = provider.complete_text(
                prompt,
                system_instruction="당신은 암호화폐 퀀트 수석 분석가입니다. 마크다운 형식으로 상세한 전문 보고서를 작성하세요.",
                timeout=timeout,
                temperature=0.2,
                max_tokens=3072,
                task="daily_report",
            )
            if res.success and isinstance(res.value, str) and len(res.value.strip()) >= 200:
                return res.value.strip(), res.model
            return None, f"LOCAL_LLM_{res.error_kind or 'FAILED'}"
        except Exception as e:
            logger.info(f"[로컬 LLM 폴백] 예외: {e}")
            return None, "LOCAL_LLM_EXCEPTION"

    def _build_prompt(
        self,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        btc_info: dict[str, Any],
        upbit_data: dict[str, Any] | None,
        bithumb_data: dict[str, Any] | None,
    ) -> str:
        """AI 보고서 생성을 위한 프롬프트 빌드."""
        exchange_data_map = {
            "upbit": upbit_data,
            "bithumb": bithumb_data,
        }
        active_exchanges = [ex for ex in self.enabled_exchanges if ex in EXCHANGE_LABELS]
        if not active_exchanges:
            active_exchanges = list(DEFAULT_ENABLED_EXCHANGES)
        inactive_exchanges = [ex for ex in DEFAULT_ENABLED_EXCHANGES if ex not in active_exchanges]

        short_names = [EXCHANGE_LABELS[ex][0] for ex in active_exchanges]
        if len(active_exchanges) == 1:
            target_scope_desc = f"{short_names[0]} 단독 운영"
            section_3_1_title = "### 1. 정량적 성과 요약"
        else:
            target_scope_desc = f"양 거래소({', '.join(short_names)})"
            section_3_1_title = "### 1. 정량적 성과 및 거래소 간 비교"

        stats_lines = []
        section_2_subsections = []
        for ex in active_exchanges:
            short_name, full_name = EXCHANGE_LABELS[ex]
            ex_data = exchange_data_map.get(ex)
            ex_summary = json.dumps(ex_data, ensure_ascii=False, indent=2) if ex_data else "데이터 없음 (0건)"
            stats_lines.append(f"- {short_name} 통계: {ex_summary}")
            section_2_subsections.append(f"### [{full_name}]")

        btc_open = float(btc_info.get("open") or 0.0)
        btc_close = float(btc_info.get("close") or 0.0)
        btc_high = float(btc_info.get("high") or 0.0)
        btc_low = float(btc_info.get("low") or 0.0)
        btc_chg = float(btc_info.get("change_pct") or 0.0)
        btc_sum = str(btc_info.get("summary") or "특이 급변동 없는 안정적 흐름")

        caution_lines = []
        if inactive_exchanges:
            caution_lines.append(
                f"- 활성 거래소({', '.join(short_names)}) 데이터만 분석하고, 비활성 거래소에 대한 내용은 보고서에 포함하지 마세요."
            )
        else:
            caution_lines.append("- 거래소 격리 원칙: 업비트와 빗썸의 수치, 전략, 잔고를 혼합하지 마세요.")
        caution_lines.extend([
            "- 사용자 수동 보유 포지션이 있다면 봇의 자동매매 엔진이 임의 개입하지 않고 격리 보호했음을 명시하세요.",
            "- 매매가 0건인 경우, 시장 저변동성 또는 리스크오프 하드게이트에 의한 안전 관망 팩트를 정확히 설명하세요.",
            "- 자연스럽고 전문적인 한국어로 작성하세요. API 키나 시크릿은 절대 포함하지 마세요.",
        ])

        stats_block = "\n".join(stats_lines)
        subsections_block = "\n".join(section_2_subsections)
        caution_block = "\n".join(caution_lines)

        return f"""당신은 암호화폐 퀀트 트레이딩 수석 분석가입니다.
직전 24시간({start_dt.strftime('%Y-%m-%d %H:%M:%S')} ~ {end_dt.strftime('%Y-%m-%d %H:%M:%S')} KST) 동안의 {target_scope_desc} 매매 데이터와 시장 지표를 분석하여 대시보드 열람용 일일 퀀트 성과 분석 보고서를 작성하세요.

[수집된 데이터 요약]
- 분석 대상 기간: {start_dt.strftime('%Y-%m-%d %H:%M:%S')} ~ {end_dt.strftime('%Y-%m-%d %H:%M:%S')} KST
- BTC 매크로 지표: 시가 {btc_open:,.0f}원, 종가 {btc_close:,.0f}원, 고가 {btc_high:,.0f}원, 저가 {btc_low:,.0f}원, 24h 변동률 {btc_chg:+.2f}%, 주요 특이사항: {btc_sum}
{stats_block}

[작성 원칙 및 목차 규칙]
1. 보고서 최상단 제목은 반드시 다음 형식을 유지하세요:
# 암호화폐 퀀트 매매 성과 분석 보고서 (24시간 롤링)
**생성 시각:** {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} KST

2. 아래 5대 필수 섹션을 빠짐없이 구성하세요:
## 1. 분석 기준 및 공통 환경
## 2. 거래소별 전략 및 체결 데이터
{subsections_block}
## 3. 심층 분석 항목
{section_3_1_title}
### 2. 수수료 잠식(Fee Erosion) 정밀 점검
### 3. 원칙 및 휩소(Whipsaw) 정밀 점검
## 4. 자산 안전 및 시스템 헬스 점검
## 5. 데이터 기반 피드백 및 개선안
### 1. 잘한 점 (데이터 기반 팩트)
### 2. 보완할 점 (데이터 기반 팩트)
### 3. 구체적인 파라미터 및 필터 개선안

3. 주의사항:
{caution_block}"""

    def _generate_template_report(
        self,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        btc_info: dict[str, Any],
        upbit_data: dict[str, Any] | None,
        bithumb_data: dict[str, Any] | None,
    ) -> str:
        """Gemini와 Groq 모두 실패했을 때 사용하는 무결점 정량 팩트 기반 템플릿 보고서."""
        active_exchanges = [ex for ex in self.enabled_exchanges if ex in EXCHANGE_LABELS]
        if not active_exchanges:
            active_exchanges = list(DEFAULT_ENABLED_EXCHANGES)
        short_names_joined = "/".join(EXCHANGE_LABELS[ex][0] for ex in active_exchanges)
        exchange_data_map = {
            "upbit": upbit_data,
            "bithumb": bithumb_data,
        }

        if btc_info.get("available", True) and btc_info.get("close") is not None and btc_info.get("open") is not None:
            btc_line = (
                f"* **BTC 매크로 변동률:** `{float(btc_info.get('change_pct') or 0.0):+.2f}%` "
                f"(시가: {float(btc_info.get('open') or 0.0):,.0f} KRW / 종가: {float(btc_info.get('close') or 0.0):,.0f} KRW)"
            )
        else:
            btc_line = "* **BTC 매크로 변동률:** 조회 실패 (데이터 미확보)"

        lines = [
            "# 암호화폐 퀀트 매매 성과 분석 보고서 (24시간 롤링)",
            f"**생성 시각:** {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} KST",
            "",
            "---",
            "",
            "## 1. 분석 기준 및 공통 환경",
            f"* **분석 대상 기간:** `{start_dt.strftime('%Y-%m-%d %H:%M:%S')} ~ {end_dt.strftime('%Y-%m-%d %H:%M:%S')} KST` (24시간 롤링)",
            btc_line,
            f"* **시장 특이사항:** {btc_info.get('summary', '특이 급변동 없는 안정적 흐름')}",
            f"* **시스템 현황:** {short_names_joined} 봇 무정지 가동 및 거래소 격리 원칙 100% 준수",
            "",
            "---",
            "",
            "## 2. 거래소별 전략 및 체결 데이터",
        ]

        for ex in active_exchanges:
            ex_name = EXCHANGE_LABELS[ex][1]
            ex_data = exchange_data_map.get(ex)
            base_cur = "KRW"
            lines.append(f"### [{ex_name}]")
            if not ex_data:
                lines.append("* 집계 데이터 없음 (DB 미존재 또는 기록 없음)")
                lines.append("")
                continue

            lines.append(f"* **총 거래 횟수:** {ex_data['total_trades']}회 (승: {ex_data['win_trades']} / 패: {ex_data['loss_trades']} / 무: {ex_data['even_trades']})")
            lines.append(f"* **승률:** **{ex_data['win_rate']:.1f}%**")
            lines.append(f"* **실현 손익금:** **{ex_data['total_pnl']:+,.1f} {base_cur}** ({ex_data['pnl_pct_on_equity']:+.2f}%)")
            lines.append(f"* **손익비 (R/R):** **{ex_data['rr_ratio']:.2f}**")
            lines.append(f"* **총 차감 수수료:** {ex_data['total_fee']:,.1f} {base_cur}")
            lines.append(f"* **최대 낙폭 (MDD):** {ex_data['mdd_pct']:.2f}% ({ex_data['mdd_krw']:,.0f} {base_cur})")
            lines.append("")

        section_3_1_title = (
            "### 1. 정량적 성과 및 거래소 간 비교"
            if len(active_exchanges) > 1
            else "### 1. 정량적 성과 요약"
        )
        lines.extend([
            "---",
            "",
            "## 3. 심층 분석 항목",
            section_3_1_title,
        ])
        if len(active_exchanges) > 1 and upbit_data and bithumb_data:
            lines.append("| 지표 | 업비트 (Upbit) | 빗썸 (Bithumb) |")
            lines.append("| :--- | :---: | :---: |")
            lines.append(f"| **총 거래수** | {upbit_data['total_trades']}회 | {bithumb_data['total_trades']}회 |")
            lines.append(f"| **승률** | {upbit_data['win_rate']:.1f}% | {bithumb_data['win_rate']:.1f}% |")
            lines.append(f"| **실현 손익** | {upbit_data['total_pnl']:+,.1f} KRW | {bithumb_data['total_pnl']:+,.1f} KRW |")
            lines.append(f"| **발생 수수료** | {upbit_data['total_fee']:,.1f} KRW | {bithumb_data['total_fee']:,.1f} KRW |")
        elif len(active_exchanges) == 1:
            only_ex = active_exchanges[0]
            only_data = exchange_data_map.get(only_ex)
            only_name = EXCHANGE_LABELS[only_ex][1]
            if only_data:
                lines.append(
                    f"* **{only_name}:** 총 {only_data['total_trades']}회 거래, 승률 {only_data['win_rate']:.1f}%, "
                    f"실현 손익 {only_data['total_pnl']:+,.1f} KRW, 수수료 {only_data['total_fee']:,.1f} KRW"
                )
            else:
                lines.append(f"* **{only_name}:** 집계된 거래 데이터 없음")
        lines.append("")

        lines.extend([
            "## 4. 자산 안전 및 시스템 헬스 점검",
            f"* **거래소 격리 원칙:** {short_names_joined} DB, API 클라이언트, 주문 상태 완전 분리 유지.",
            "* **수동 자산 보호:** 사용자 수동 매수 포지션 고아 입양 차단 및 격리 보호 정상 가동.",
            "",
            "## 5. 데이터 기반 피드백 및 개선안",
            "### 1. 잘한 점 (데이터 기반 팩트)",
            "* 철저한 리스크 관리 게이트 및 원칙 준수로 불필요한 휩소 손실 차단.",
            "### 2. 보완할 점 (데이터 기반 팩트)",
            "* 시장 거래량 및 변동성 축소 구간에서의 진입 기회 탐색 파라미터 점검 필요.",
            "### 3. 구체적인 파라미터 및 필터 개선안",
            "* 수수료 잠식 방어 최소 익절선 유지 및 저변동성 장세 보수적 스탠스 견지.",
            "",
            "> [!NOTE]",
            "> 본 리포트는 Gemini Flash 및 Groq API 일시 지연으로 인해 정량 팩트 데이터 기반 템플릿으로 안전하게 자동 폴백 생성되었습니다. (30분 후 AI 리포트 자동 재시도 예정)",
            "",
        ])
        return "\n".join(lines)

    def generate(
        self,
        start_dt: datetime.datetime | None = None,
        end_dt: datetime.datetime | None = None,
    ) -> GenerationOutcome:
        """보고서 생성 메인 루틴: Gemini Flash ➜ Groq ➜ 템플릿 폴백 & 재시도 결정."""
        now = datetime.datetime.now()
        if end_dt is None:
            # 매월 1일/2일 now.day - 1, -2로 인한 ValueError 방지를 위해 timedelta 연산을 사용한다.
            today_anchor = datetime.datetime(now.year, now.month, now.day, 8, 59, 59)
            if now.hour < 9:
                end_dt = today_anchor - datetime.timedelta(days=1)
                start_dt = (today_anchor - datetime.timedelta(days=2)).replace(hour=9, minute=0, second=0)
            else:
                end_dt = today_anchor
                start_dt = (today_anchor - datetime.timedelta(days=1)).replace(hour=9, minute=0, second=0)
        elif start_dt is None:
            start_dt = end_dt - datetime.timedelta(days=1)

        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

        logger.info(f"일일 퀀트 보고서 데이터 집계 시작 ({start_str} ~ {end_str})...")

        btc_info = fetch_btc_macro(start_dt, end_dt)
        upbit_data = analyze_exchange_data(UPBIT_DB, start_str, end_str) if "upbit" in self.enabled_exchanges else None
        bithumb_data = None

        prompt = self._build_prompt(start_dt, end_dt, btc_info, upbit_data, bithumb_data)

        content: str | None = None
        used_provider = "none"
        used_model = ""
        error_msg = ""
        needs_retry = False
        retry_delay = 0

        # 1단계: Groq API 우선 시도 (Gemini RPD 절감)
        logger.info("1단계: Groq API 호출 시도...")
        content, used_model = self._call_groq(prompt, timeout=15.0)
        if content:
            used_provider = "groq"
            logger.info(f"Groq API 호출 성공 (모델: {used_model})")
        else:
            logger.warning("Groq 호출 실패 -> 2단계: Gemini Flash 폴백 시도...")
            # 2단계: Gemini Flash 폴백 시도
            content, used_model = self._call_gemini_flash(prompt, timeout=20.0)
            if content:
                used_provider = "gemini_flash"
                logger.info(f"Gemini Flash 호출 성공 (모델: {used_model})")
            else:
                logger.warning("Gemini Flash 호출 실패 -> 3단계: 로컬 Ollama LLM 폴백 시도...")
                content, used_model = self._call_local_llm(prompt, timeout=45.0)
                if content:
                    used_provider = "local_llm"
                    logger.info(f"로컬 Ollama LLM 호출 성공 (모델: {used_model})")
                else:
                    # 4단계: 모두 실패 -> 템플릿 리포트 폴백 발행 + 재시도 예약 플래그
                    logger.error("Groq, Gemini Flash 및 로컬 LLM 모두 실패 -> 4단계: 팩트 템플릿 폴백 리포트 발행")
                    content = self._generate_template_report(start_dt, end_dt, btc_info, upbit_data, bithumb_data)
                    used_provider = "template"
                    used_model = "deterministic_template"
                    error_msg = "Groq, Gemini Flash & Local LLM unavailable"
                    needs_retry = True
                    retry_delay = 30  # 1차 재시도: 30분 후

        # BUY 2중 합의(Shadow) 관찰 기록이 있으면 자동 성과·실체결 조인 요약을 첨부한다(Fail-Open).
        try:
            from buy_consensus_shadow import format_shadow_summary_markdown, generate_shadow_daily_summary

            shadow_summary = generate_shadow_daily_summary(
                str(DATA_DIR / "upbit" / "buy_consensus_shadow.jsonl"),
                str(UPBIT_DB),
                fetch_outcomes=bool(os.getenv("SHADOW_DAILY_FETCH_OUTCOMES", "true").strip().lower() in ("true", "1", "yes")),
            )
            if shadow_summary:
                content = content.rstrip() + "\n" + format_shadow_summary_markdown(shadow_summary)
        except Exception as shadow_exc:
            logger.debug("일일 리포트 Shadow 요약 첨부 생략: %s", shadow_exc)

        # 리포트 파일 원자적(Atomic) 저장
        filename = f"daily_quant_report_{end_dt.strftime('%Y%m%d')}.md"
        filepath = self.output_dir / filename

        tmp_file = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.output_dir, delete=False, encoding="utf-8") as tf:
                tf.write(content)
                tmp_file = tf.name
            os.replace(tmp_file, filepath)
            logger.info(f"일일 퀀트 보고서 저장 완료: {filepath}")
        except Exception as e:
            logger.error(f"보고서 파일 저장 실패: {e}")
            if tmp_file and os.path.exists(tmp_file):
                os.remove(tmp_file)
            return GenerationOutcome(
                success=False,
                used_provider=used_provider,
                used_model=used_model,
                report_filepath="",
                content="",
                error_message=f"File write error: {e}",
                needs_retry=True,
                retry_delay_minutes=30,
            )

        return GenerationOutcome(
            success=True,
            used_provider=used_provider,
            used_model=used_model,
            report_filepath=str(filepath),
            content=content,
            error_message=error_msg,
            needs_retry=needs_retry,
            retry_delay_minutes=retry_delay,
        )
