"""읽기 전용 외부 거시경제·김치 프리미엄 브리핑 서비스입니다.

- 실매매 의사결정 경로(매수·매도·레짐·비중·청산)에 일체 개입하지 않는 관찰자 전용 서비스입니다.
- 김치 프리미엄(%), 원/달러 환율, 해외 BTC 시세, 거시 일정 카운트다운 등 모든 수치는 Python이 직접 계산합니다.
- 로컬 LLM(Ollama qwen3.5:9b)은 계산된 확정 수치를 바탕으로 한국어 요약·주의 포인트만 JSON으로 생성하며,
  장애·미가동 시 즉시 수치 기반 기본 요약으로 폴백(Fail-Open)합니다.
- 거래소 격리 원칙에 따라 bithumb / upbit 인스턴스와 캐시 경로를 엄격히 분리합니다.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from local_llm_provider import LocalLLMProvider
from state_store import load_json_with_backup_recovery, write_json_atomically

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CALENDAR_PATH = os.path.join(PROJECT_ROOT, "config", "macro_events.json")
DEFAULT_MACRO_CALENDAR_CACHE_PATH = os.path.join(PROJECT_ROOT, "data", "shared", "macro_calendar_cache.json")
DEFAULT_MACRO_CALENDAR_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
DEFAULT_MACRO_CALENDAR_FEED_TTL_SEC = 21600.0  # 6시간 캐시 (하루 최대 4회 조회로 429 방지)

# 대시보드/브리핑용 김치 프리미엄 참고 임계치 (읽기 전용 분류 기준)
KIMCHI_WARN_PCT = 5.0
KIMCHI_EXTREME_PCT = 8.0
KIMCHI_REVERSE_PCT = -1.0

VALID_MOODS = ("RISK_ON", "NEUTRAL", "CAUTION", "EVENT_ALERT")

EXTERNAL_BRIEFING_LLM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["mood", "summary_ko", "watch_point_ko"],
    "properties": {
        "mood": {"type": "string", "enum": list(VALID_MOODS)},
        "summary_ko": {"type": "string"},
        "watch_point_ko": {"type": "string"},
    },
}

# 공유 외부 시세(해외 BTC, 환율) 및 주간 거시 캘린더 피드는 거래소와 무관한 글로벌 기준값이므로 TTL 캐시로 외부 호출을 최소화한다.
_GLOBAL_QUOTE_LOCK = threading.Lock()
_GLOBAL_BTC_CACHE: dict[str, Any] = {"price": None, "source": "", "ts": 0.0}
_GLOBAL_FX_CACHE: dict[str, Any] = {"rate": None, "source": "", "ts": 0.0}

_REMOTE_CALENDAR_LOCK = threading.Lock()
_REMOTE_CALENDAR_CACHE: dict[str, Any] = {"events": [], "source": "", "fetched_at": 0.0}


def _safe_positive_float(value: Any) -> float | None:
    try:
        num = float(value)
        if math.isfinite(num) and num > 0.0:
            return num
    except (TypeError, ValueError):
        return None
    return None


def calculate_kimchi_premium_pct(
    krw_btc_price: float | None,
    global_btc_usd: float | None,
    usd_krw_rate: float | None,
) -> float | None:
    """국내 원화 BTC 가격과 해외 USD BTC × 환율 간 김치 프리미엄(%)을 계산한다."""
    krw_p = _safe_positive_float(krw_btc_price)
    usd_p = _safe_positive_float(global_btc_usd)
    fx = _safe_positive_float(usd_krw_rate)
    if krw_p is None or usd_p is None or fx is None:
        return None
    implied_krw = usd_p * fx
    if implied_krw <= 0.0:
        return None
    return round(((krw_p / implied_krw) - 1.0) * 100.0, 2)


def classify_kimchi_premium_status(kimchi_pct: float | None) -> tuple[str, str]:
    """김치 프리미엄 수치를 읽기 전용 상태 코드와 한국어 라벨로 분류한다."""
    if kimchi_pct is None:
        return "UNAVAILABLE", "조회 대기"
    if kimchi_pct >= KIMCHI_EXTREME_PCT:
        return "EXTREME_OVERHEAT", f"극단 과열 ({kimchi_pct:+.2f}%)"
    if kimchi_pct >= KIMCHI_WARN_PCT:
        return "OVERHEAT_WARN", f"과열 경계 ({kimchi_pct:+.2f}%)"
    if kimchi_pct <= KIMCHI_REVERSE_PCT:
        return "REVERSE_PREMIUM", f"역프리미엄 ({kimchi_pct:+.2f}%)"
    return "NORMAL", f"정상 ({kimchi_pct:+.2f}%)"


def _parse_utc_iso(raw_ts: str) -> datetime | None:
    text = str(raw_ts or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_macro_calendar_feed_enabled() -> bool:
    raw = os.getenv("MACRO_CALENDAR_FEED_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off", "disable", "disabled"}


def localize_macro_event_title(raw_title: str) -> str:
    """미국 거시경제 지표 영문명을 대시보드 표시용 한국어 명칭으로 변환한다."""
    title = str(raw_title or "").strip()
    lower = title.lower()
    mapping = [
        ("federal funds rate", "미국 FOMC 기준금리 결정"),
        ("fomc statement", "미국 FOMC 성명서 발표"),
        ("fomc press conference", "미국 FOMC 기자회견"),
        ("fomc meeting minutes", "미국 FOMC 의사록 공개"),
        ("core cpi", "미국 근원 CPI(소비자물가지수)"),
        ("cpi", "미국 CPI(소비자물가지수)"),
        ("non-farm employment change", "미국 비농업 고용지표(NFP)"),
        ("unemployment rate", "미국 실업률"),
        ("average hourly earnings", "미국 시간당 평균임금"),
        ("core pce price index", "미국 근원 PCE 물가지수"),
        ("pce price index", "미국 PCE 물가지수"),
        ("core ppi", "미국 근원 PPI(생산자물가지수)"),
        ("ppi", "미국 PPI(생산자물가지수)"),
        ("core retail sales", "미국 근원 소매판매"),
        ("retail sales", "미국 소매판매"),
        ("ism manufacturing pmi", "미국 ISM 제조업 PMI"),
        ("ism services pmi", "미국 ISM 서비스업 PMI"),
        ("gdp", "미국 GDP 성장률"),
        ("powell speaks", "파월 연준 의장 연설"),
    ]
    for keyword, ko_name in mapping:
        if keyword in lower:
            return ko_name
    return f"미국 {title}" if title else "미국 주요 거시 이벤트"


def _canonical_event_group(raw_title_or_name: str) -> str:
    """로컬 캘린더와 원격 피드 간 동일 이벤트 중복 제거를 위한 정규화 키를 생성한다."""
    lower = str(raw_title_or_name or "").lower()
    if "fomc" in lower or "federal funds rate" in lower:
        return "fomc"
    if "core cpi" in lower or "근원 cpi" in lower:
        return "core_cpi"
    if "cpi" in lower:
        return "cpi"
    if "non-farm" in lower or "비농업" in lower or "nfp" in lower:
        return "nfp"
    if "core pce" in lower or "근원 pce" in lower:
        return "core_pce"
    if "pce" in lower:
        return "pce"
    if "unemployment" in lower or "실업률" in lower:
        return "unemployment"
    if "gdp" in lower:
        return "gdp"
    return "".join(ch for ch in lower if ch.isalnum())[:32]


def _parse_remote_calendar_items(raw_items: Any) -> list[dict[str, Any]]:
    """FairEconomy 주간 JSON 배열에서 USD High-Impact 이벤트만 추출·정규화한다."""
    if not isinstance(raw_items, list):
        return []
    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        country = str(item.get("country", "")).strip().upper()
        impact = str(item.get("impact", "")).strip().upper()
        if country != "USD" or impact != "HIGH":
            continue
        event_dt = _parse_utc_iso(str(item.get("date", "")))
        if event_dt is None:
            continue
        raw_title = str(item.get("title", "")).strip()
        forecast = str(item.get("forecast", "") or "").strip()
        previous = str(item.get("previous", "") or "").strip()
        parsed.append(
            {
                "id": f"remote_{event_dt.strftime('%Y%m%d_%H%M')}_{idx}",
                "name": localize_macro_event_title(raw_title),
                "raw_title": raw_title,
                "impact": "HIGH",
                "timestamp_utc": event_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "forecast": forecast,
                "previous": previous,
                "source": "remote_feed",
            }
        )
    return parsed


def fetch_remote_macro_calendar_events(
    *,
    ttl_sec: float | None = None,
    timeout: float = 4.0,
    cache_path: str | None = None,
    feed_url: str | None = None,
    force_refresh: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """무료 주간 경제 캘린더 JSON 피드에서 USD High-Impact 일정을 6시간 캐시로 수집한다."""
    if not _is_macro_calendar_feed_enabled():
        return [], "disabled"

    resolved_ttl = (
        float(ttl_sec)
        if ttl_sec is not None
        else max(60.0, float(os.getenv("MACRO_CALENDAR_FEED_TTL_SEC", str(DEFAULT_MACRO_CALENDAR_FEED_TTL_SEC)) or DEFAULT_MACRO_CALENDAR_FEED_TTL_SEC))
    )
    resolved_url = (feed_url or os.getenv("MACRO_CALENDAR_FEED_URL") or DEFAULT_MACRO_CALENDAR_FEED_URL).strip()
    resolved_cache_path = cache_path or DEFAULT_MACRO_CALENDAR_CACHE_PATH
    now = time.time()

    with _REMOTE_CALENDAR_LOCK:
        if (
            not force_refresh
            and _REMOTE_CALENDAR_CACHE.get("fetched_at", 0.0) > 0.0
            and (now - float(_REMOTE_CALENDAR_CACHE.get("fetched_at", 0.0))) < resolved_ttl
        ):
            return list(_REMOTE_CALENDAR_CACHE.get("events", [])), str(_REMOTE_CALENDAR_CACHE.get("source", "remote_feed"))

    # 디스크 캐시가 유효하면 재시작 직후에도 불필요한 외부 호출(429)을 막는다.
    disk_cache = load_json_with_backup_recovery(resolved_cache_path, default=None)
    if (
        not force_refresh
        and isinstance(disk_cache, dict)
        and isinstance(disk_cache.get("events"), list)
        and (now - float(disk_cache.get("fetched_at", 0.0))) < resolved_ttl
    ):
        cached_events = list(disk_cache["events"])
        with _REMOTE_CALENDAR_LOCK:
            _REMOTE_CALENDAR_CACHE.update({"events": cached_events, "source": "remote_cached", "fetched_at": float(disk_cache.get("fetched_at", now))})
        return cached_events, "remote_cached"

    # 원격 주간 JSON 피드 조회
    try:
        res = requests.get(
            resolved_url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (QuantBriefingBot/1.0)"},
        )
        if res.status_code == 200:
            events = _parse_remote_calendar_items(res.json())
            payload = {
                "fetched_at": now,
                "feed_url": resolved_url,
                "events": events,
            }
            try:
                write_json_atomically(resolved_cache_path, payload)
            except Exception as save_exc:
                logger.debug("주간 거시 캘린더 디스크 캐시 저장 예외 (무시): %s", save_exc)
            with _REMOTE_CALENDAR_LOCK:
                _REMOTE_CALENDAR_CACHE.update({"events": events, "source": "remote_feed", "fetched_at": now})
            return events, "remote_feed"
        logger.debug("주간 거시 캘린더 피드 HTTP %s (캐시/로컬 폴백)", res.status_code)
    except (requests.RequestException, ValueError) as exc:
        logger.debug("주간 거시 캘린더 피드 조회 실패 (캐시/로컬 폴백): %s", exc)

    # 실패 시 만료됐더라도 7일 이내 디스크/메모리 캐시 재사용 (Fail-Open)
    if isinstance(disk_cache, dict) and isinstance(disk_cache.get("events"), list):
        if (now - float(disk_cache.get("fetched_at", 0.0))) < 604800.0:
            return list(disk_cache["events"]), "remote_cached"

    with _REMOTE_CALENDAR_LOCK:
        if _REMOTE_CALENDAR_CACHE.get("events") and (now - float(_REMOTE_CALENDAR_CACHE.get("fetched_at", 0.0))) < 604800.0:
            return list(_REMOTE_CALENDAR_CACHE["events"]), "remote_cached"

    return [], "unavailable"


def evaluate_macro_calendar(
    now_utc: datetime | None = None,
    calendar_path: str | None = None,
    *,
    include_remote_feed: bool = True,
    remote_cache_path: str | None = None,
) -> dict[str, Any]:
    """로컬 거시 일정 JSON과 무료 주간 캘린더 피드를 병합해 주의 구간 및 다음 주요 이벤트를 계산한다."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    path = calendar_path or DEFAULT_CALENDAR_PATH

    result: dict[str, Any] = {
        "available": False,
        "event_window_active": False,
        "active_event": None,
        "next_event": None,
        "hours_to_next_event": None,
        "upcoming_24h": False,
        "upcoming_events_24h": [],
        "calendar_source": "none",
        "pre_window_minutes": 30,
        "post_window_minutes": 15,
    }

    pre_min = 30
    post_min = 15
    local_events: list[dict[str, Any]] = []
    has_local = False

    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if isinstance(raw, dict):
                has_local = True
                pre_min = max(5, int(raw.get("pre_window_minutes", 30) or 30))
                post_min = max(5, int(raw.get("post_window_minutes", 15) or 15))
                if isinstance(raw.get("events"), list):
                    for ev in raw["events"]:
                        if isinstance(ev, dict):
                            copied = dict(ev)
                            copied.setdefault("source", "local_calendar")
                            local_events.append(copied)
        except (OSError, ValueError) as exc:
            logger.debug("거시 일정 캘린더 로드 실패 (폴백 유지): %s", exc)

    remote_events: list[dict[str, Any]] = []
    remote_status = "disabled"
    if include_remote_feed:
        remote_events, remote_status = fetch_remote_macro_calendar_events(cache_path=remote_cache_path)

    if not has_local and not remote_events:
        return result

    result["available"] = True
    result["pre_window_minutes"] = pre_min
    result["post_window_minutes"] = post_min
    if remote_events and has_local:
        result["calendar_source"] = f"{remote_status}+local"
    elif remote_events:
        result["calendar_source"] = remote_status
    else:
        result["calendar_source"] = "local_only"

    # 원격 피드(예상치/이전치 포함)를 우선 적재한 뒤 로컬 일정으로 빈 구간을 보완한다.
    merged_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in [*remote_events, *local_events]:
        if not isinstance(item, dict):
            continue
        event_dt = _parse_utc_iso(str(item.get("timestamp_utc", "")))
        if event_dt is None:
            continue
        ts_minute_key = event_dt.strftime("%Y-%m-%dT%H:%M")
        group_key = _canonical_event_group(str(item.get("raw_title") or item.get("name") or ""))
        dedup_key = (ts_minute_key, group_key)
        if dedup_key not in merged_by_key:
            merged_by_key[dedup_key] = item

    future_candidates: list[tuple[float, dict[str, Any]]] = []
    for item in merged_by_key.values():
        event_dt = _parse_utc_iso(str(item.get("timestamp_utc", "")))
        if event_dt is None:
            continue

        impact = str(item.get("impact", "MEDIUM")).upper()
        delta_sec = (event_dt - now).total_seconds()
        kst_str = event_dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
        normalized = {
            "id": str(item.get("id", "")),
            "name": str(item.get("name", "주요 거시 이벤트")),
            "impact": impact,
            "timestamp_utc": event_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "timestamp_kst": kst_str,
            "minutes_until": round(delta_sec / 60.0, 1),
            "forecast": str(item.get("forecast", "") or ""),
            "previous": str(item.get("previous", "") or ""),
            "source": str(item.get("source", "local_calendar")),
        }

        # 발표 전 pre_min ~ 발표 후 post_min 구간이면 변동성 주의 구간으로 표시
        if impact == "HIGH" and (-post_min * 60.0 <= delta_sec <= pre_min * 60.0):
            result["event_window_active"] = True
            result["active_event"] = normalized

        if delta_sec >= -post_min * 60.0:
            future_candidates.append((delta_sec, normalized))

    if future_candidates:
        future_candidates.sort(key=lambda pair: pair[0])
        nearest_delta, nearest_event = future_candidates[0]
        hours_until = round(max(0.0, nearest_delta) / 3600.0, 1)
        result["next_event"] = nearest_event
        result["hours_to_next_event"] = hours_until
        result["upcoming_24h"] = nearest_delta <= 86400.0
        result["upcoming_events_24h"] = [ev for delta, ev in future_candidates if delta <= 86400.0][:5]

    return result


def fetch_exchange_btc_krw_price(exchange_scope: str, timeout: float = 3.0) -> float | None:
    """각 거래소 공개 시세 API에서 KRW-BTC 현재가를 독립 조회한다 (인증 키 불필요)."""
    scope = str(exchange_scope or "bithumb").lower()
    url = (
        "https://api.upbit.com/v1/ticker?markets=KRW-BTC"
        if scope == "upbit"
        else "https://api.bithumb.com/v1/ticker?markets=KRW-BTC"
    )
    try:
        res = requests.get(url, timeout=timeout)
        if res.status_code != 200:
            return None
        payload = res.json()
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            return _safe_positive_float(payload[0].get("trade_price"))
    except (requests.RequestException, ValueError, KeyError) as exc:
        logger.debug("[%s] 공개 BTC 시세 조회 실패 (폴백 유지): %s", scope.upper(), exc)
    return None


def fetch_global_btc_usd_price(ttl_sec: float = 300.0, timeout: float = 3.0) -> tuple[float | None, str]:
    """해외 BTC/USD(USDT) 가격을 조회한다 (1차 Binance, 2차 CoinGecko 폴백)."""
    now = time.time()
    with _GLOBAL_QUOTE_LOCK:
        cached_price = _GLOBAL_BTC_CACHE.get("price")
        if cached_price is not None and (now - float(_GLOBAL_BTC_CACHE.get("ts", 0.0))) < ttl_sec:
            return float(cached_price), str(_GLOBAL_BTC_CACHE.get("source", ""))

    # 1차: Binance 공개 시세
    try:
        res = requests.get("https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", timeout=timeout)
        if res.status_code == 200:
            price = _safe_positive_float((res.json() or {}).get("price"))
            if price is not None:
                with _GLOBAL_QUOTE_LOCK:
                    _GLOBAL_BTC_CACHE.update({"price": price, "source": "binance", "ts": now})
                return price, "binance"
    except (requests.RequestException, ValueError, KeyError):
        pass

    # 2차: CoinGecko 공개 시세 폴백
    try:
        res = requests.get(
            "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
            timeout=timeout,
        )
        if res.status_code == 200:
            btc_obj = (res.json() or {}).get("bitcoin") or {}
            price = _safe_positive_float(btc_obj.get("usd"))
            if price is not None:
                with _GLOBAL_QUOTE_LOCK:
                    _GLOBAL_BTC_CACHE.update({"price": price, "source": "coingecko", "ts": now})
                return price, "coingecko"
    except (requests.RequestException, ValueError, KeyError):
        pass

    # 실패 시 직전 정상 캐시 최대 30분 재사용
    with _GLOBAL_QUOTE_LOCK:
        if _GLOBAL_BTC_CACHE.get("price") is not None and (now - float(_GLOBAL_BTC_CACHE.get("ts", 0.0))) < 1800.0:
            return float(_GLOBAL_BTC_CACHE["price"]), f"{_GLOBAL_BTC_CACHE.get('source', '')}_cached"
    return None, ""


def fetch_usd_krw_rate(ttl_sec: float = 3600.0, timeout: float = 3.0) -> tuple[float | None, str]:
    """원/달러(USD/KRW) 환율을 조회한다 (1시간 TTL, 실패 시 최대 24시간 캐시 유지)."""
    now = time.time()
    with _GLOBAL_QUOTE_LOCK:
        cached_rate = _GLOBAL_FX_CACHE.get("rate")
        if cached_rate is not None and (now - float(_GLOBAL_FX_CACHE.get("ts", 0.0))) < ttl_sec:
            return float(cached_rate), str(_GLOBAL_FX_CACHE.get("source", ""))

    try:
        res = requests.get("https://open.er-api.com/v6/latest/USD", timeout=timeout)
        if res.status_code == 200:
            rates = (res.json() or {}).get("rates") or {}
            rate = _safe_positive_float(rates.get("KRW"))
            if rate is not None:
                with _GLOBAL_QUOTE_LOCK:
                    _GLOBAL_FX_CACHE.update({"rate": rate, "source": "open.er-api", "ts": now})
                return rate, "open.er-api"
    except (requests.RequestException, ValueError, KeyError):
        pass

    with _GLOBAL_QUOTE_LOCK:
        if _GLOBAL_FX_CACHE.get("rate") is not None and (now - float(_GLOBAL_FX_CACHE.get("ts", 0.0))) < 86400.0:
            return float(_GLOBAL_FX_CACHE["rate"]), f"{_GLOBAL_FX_CACHE.get('source', '')}_cached"
    return None, ""


def build_fallback_summary(
    exchange_scope: str,
    kimchi_pct: float | None,
    kimchi_label: str,
    usd_krw_rate: float | None,
    calendar_info: dict[str, Any],
) -> dict[str, str]:
    """로컬 LLM 미가동·실패 시 확정 수치만으로 읽기 전용 기본 요약을 생성한다."""
    ex_label = "업비트" if exchange_scope == "upbit" else "빗썸"
    fx_text = f"환율 {usd_krw_rate:,.1f}원" if usd_krw_rate else "환율 조회 대기"
    kimchi_text = f"{ex_label} 김치 프리미엄 {kimchi_pct:+.2f}%({kimchi_label})" if kimchi_pct is not None else f"{ex_label} 김프 산출 대기"

    if calendar_info.get("event_window_active") and isinstance(calendar_info.get("active_event"), dict):
        ev = calendar_info["active_event"]
        return {
            "mood": "EVENT_ALERT",
            "summary_ko": f"{ev.get('name', '주요 거시 이벤트')} 변동성 구간입니다. {kimchi_text}, {fx_text}.",
            "watch_point_ko": "발표 전후 급등락(휩소) 가능성이 높으므로 참고 지표로만 확인하세요.",
        }

    if kimchi_pct is not None and kimchi_pct >= KIMCHI_EXTREME_PCT:
        mood = "CAUTION"
        watch = "국내 프리미엄 극단 과열 구간으로 김프 축소 변동성에 유의하세요."
    elif kimchi_pct is not None and kimchi_pct >= KIMCHI_WARN_PCT:
        mood = "CAUTION"
        watch = "국내 프리미엄이 다소 높은 편이므로 추격 매수 과열 여부를 참고하세요."
    elif kimchi_pct is not None and kimchi_pct <= KIMCHI_REVERSE_PCT:
        mood = "RISK_ON"
        watch = "국내 역프리미엄 구간으로 해외 대비 국내 과열 부담이 낮습니다."
    else:
        mood = "NEUTRAL"
        watch = "외부 프리미엄 및 거시 일정 특이사항이 적어 평상시 모니터링 수준입니다."

    next_ev = calendar_info.get("next_event")
    if isinstance(next_ev, dict) and calendar_info.get("upcoming_24h"):
        hours = calendar_info.get("hours_to_next_event")
        ev_text = f" | 임박 일정: {next_ev.get('name')} ({hours}시간 후)"
    else:
        ev_text = ""

    return {
        "mood": mood,
        "summary_ko": f"{kimchi_text} · {fx_text}{ev_text}",
        "watch_point_ko": watch,
    }


class ExternalMacroBriefingService:
    """거래소별 격리된 읽기 전용 외부 거시·김치 프리미엄 브리핑 서비스."""

    _instances: dict[str, ExternalMacroBriefingService] = {}
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(
        cls,
        exchange_scope: str = "bithumb",
        *,
        data_dir: str | None = None,
        calendar_path: str | None = None,
    ) -> ExternalMacroBriefingService:
        scope = str(exchange_scope or "bithumb").lower()
        with cls._instance_lock:
            if scope not in cls._instances:
                cls._instances[scope] = cls(
                    exchange_scope=scope,
                    data_dir=data_dir,
                    calendar_path=calendar_path,
                )
            return cls._instances[scope]

    def __init__(
        self,
        exchange_scope: str = "bithumb",
        *,
        data_dir: str | None = None,
        calendar_path: str | None = None,
        llm_provider: LocalLLMProvider | None = None,
    ) -> None:
        self.exchange_scope = str(exchange_scope or "bithumb").lower()
        base_dir = data_dir or os.path.join(PROJECT_ROOT, "data", self.exchange_scope)
        self.storage_path = os.path.join(base_dir, "external_macro_briefing.json")
        self.calendar_path = calendar_path or DEFAULT_CALENDAR_PATH
        self.llm_provider = llm_provider or LocalLLMProvider()

        self._lock = threading.RLock()
        self._cached_data: dict[str, Any] | None = None
        self._is_updating = False
        self._periodic_thread: threading.Thread | None = None
        self._stop_periodic = threading.Event()

        self._load_from_storage()

    def _load_from_storage(self) -> None:
        try:
            data = load_json_with_backup_recovery(self.storage_path, default=None)
            if isinstance(data, dict) and "exchange" in data:
                self._cached_data = data
        except Exception as exc:
            logger.debug("[%s] 외부 거시 브리핑 캐시 로드 예외 (무시): %s", self.exchange_scope.upper(), exc)

    def _save_to_storage(self, data: dict[str, Any]) -> None:
        try:
            write_json_atomically(self.storage_path, data)
        except Exception as exc:
            logger.warning("[%s] 외부 거시 브리핑 캐시 저장 예외: %s", self.exchange_scope.upper(), exc)

    def get_latest_briefing(self, max_age_sec: float = 3600.0) -> dict[str, Any] | None:
        """최신 외부 브리핑 스냅샷을 0ms로 반환한다 (만료 시 None)."""
        with self._lock:
            if not self._cached_data:
                return None
            updated_at = float(self._cached_data.get("updated_at", 0.0))
            if max_age_sec > 0 and (time.time() - updated_at) > max_age_sec:
                return None
            return dict(self._cached_data)

    def refresh_briefing(
        self,
        *,
        krw_btc_price: float | None = None,
        global_btc_usd: float | None = None,
        usd_krw_rate: float | None = None,
        now_utc: datetime | None = None,
        background: bool = False,
    ) -> dict[str, Any] | None:
        """외부 지표 수집 + 로컬 LLM 요약 브리핑을 갱신한다."""
        with self._lock:
            if self._is_updating:
                return dict(self._cached_data) if self._cached_data else None

        if background:
            t = threading.Thread(
                target=self._sync_refresh,
                kwargs={
                    "krw_btc_price": krw_btc_price,
                    "global_btc_usd": global_btc_usd,
                    "usd_krw_rate": usd_krw_rate,
                    "now_utc": now_utc,
                },
                daemon=True,
                name=f"{self.exchange_scope}_ExternalMacroBriefingWorker",
            )
            t.start()
            return self.get_latest_briefing(max_age_sec=0)

        return self._sync_refresh(
            krw_btc_price=krw_btc_price,
            global_btc_usd=global_btc_usd,
            usd_krw_rate=usd_krw_rate,
            now_utc=now_utc,
        )

    def _sync_refresh(
        self,
        *,
        krw_btc_price: float | None = None,
        global_btc_usd: float | None = None,
        usd_krw_rate: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._is_updating and self._cached_data:
                return dict(self._cached_data)
            self._is_updating = True

        try:
            krw_price = _safe_positive_float(krw_btc_price)
            if krw_price is None:
                krw_price = fetch_exchange_btc_krw_price(self.exchange_scope)

            if global_btc_usd is not None:
                usd_price = _safe_positive_float(global_btc_usd)
                global_source = "injected"
            else:
                usd_price, global_source = fetch_global_btc_usd_price()

            if usd_krw_rate is not None:
                fx_rate = _safe_positive_float(usd_krw_rate)
                fx_source = "injected"
            else:
                fx_rate, fx_source = fetch_usd_krw_rate()

            kimchi_pct = calculate_kimchi_premium_pct(krw_price, usd_price, fx_rate)
            kimchi_status, kimchi_label = classify_kimchi_premium_status(kimchi_pct)
            calendar_info = evaluate_macro_calendar(now_utc=now_utc, calendar_path=self.calendar_path)

            fallback = build_fallback_summary(
                self.exchange_scope,
                kimchi_pct,
                kimchi_label,
                fx_rate,
                calendar_info,
            )

            mood = fallback["mood"]
            summary_ko = fallback["summary_ko"]
            watch_point_ko = fallback["watch_point_ko"]
            llm_used = False
            llm_model = ""
            llm_latency_sec = 0.0
            llm_status = "FALLBACK_NUMERIC"

            # 확정 수치가 하나 이상 있고 로컬 Ollama가 가용할 때만 요약 JSON을 요청한다.
            if (kimchi_pct is not None or calendar_info.get("available")) and self.llm_provider.is_available():
                next_ev = calendar_info.get("next_event")
                next_ev_desc = (
                    f"{next_ev.get('name')} ({next_ev.get('timestamp_kst')}, 약 {calendar_info.get('hours_to_next_event')}시간 후)"
                    if isinstance(next_ev, dict)
                    else "예정된 주요 일정 없음"
                )
                ex_label = "업비트(Upbit)" if self.exchange_scope == "upbit" else "빗썸(Bithumb)"
                prompt = (
                    f"아래 확정된 외부 시장 수치만을 근거로 한국어 브리핑 JSON을 작성하세요.\n"
                    f"숫자를 임의로 바꾸거나 매매 지시(매수/매도 명령)를 하지 마세요.\n\n"
                    f"[확정 데이터]\n"
                    f"- 대상 거래소: {ex_label}\n"
                    f"- 국내 BTC 가격: {f'{krw_price:,.0f} KRW' if krw_price else '미수신'}\n"
                    f"- 해외 BTC 가격: {f'{usd_price:,.2f} USD ({global_source})' if usd_price else '미수신'}\n"
                    f"- 원/달러 환율: {f'{fx_rate:,.2f} KRW' if fx_rate else '미수신'}\n"
                    f"- 김치 프리미엄: {f'{kimchi_pct:+.2f}% ({kimchi_label})' if kimchi_pct is not None else '미산출'}\n"
                    f"- 거시 이벤트 주의 구간 활성: {'예' if calendar_info.get('event_window_active') else '아니오'}\n"
                    f"- 다음 주요 거시 일정: {next_ev_desc}\n\n"
                    f"[출력 기준]\n"
                    f"- mood: RISK_ON | NEUTRAL | CAUTION | EVENT_ALERT 중 1개\n"
                    f"- summary_ko: 현재 김프·환율·거시 일정 핵심 요약 (한국어 1~2문장, 120자 이내)\n"
                    f"- watch_point_ko: 사용자가 대시보드에서 참고할 주의 포인트 (한국어 1문장, 100자 이내)"
                )
                llm_res = self.llm_provider.complete_json(
                    prompt,
                    schema=EXTERNAL_BRIEFING_LLM_SCHEMA,
                    max_tokens=256,
                    task="external_briefing",
                )
                if llm_res.success and isinstance(llm_res.value, dict):
                    parsed_mood = str(llm_res.value.get("mood", "")).upper()
                    parsed_summary = str(llm_res.value.get("summary_ko", "")).strip()
                    parsed_watch = str(llm_res.value.get("watch_point_ko", "")).strip()
                    if parsed_mood in VALID_MOODS and parsed_summary and parsed_watch:
                        mood = parsed_mood
                        summary_ko = parsed_summary
                        watch_point_ko = parsed_watch
                        llm_used = True
                        llm_model = llm_res.model
                        llm_latency_sec = llm_res.latency_sec
                        llm_status = "LOCAL_LLM_OK"
                else:
                    llm_status = f"FALLBACK_{llm_res.error_kind or 'ERROR'}"

            now_ts = time.time()
            briefing = {
                "exchange": self.exchange_scope,
                "read_only": True,
                "affects_trading": False,
                "updated_at": now_ts,
                "updated_at_kst": datetime.fromtimestamp(now_ts, tz=KST).strftime("%Y-%m-%d %H:%M:%S KST"),
                "krw_btc_price": krw_price,
                "global_btc_usd": usd_price,
                "global_btc_source": global_source,
                "usd_krw_rate": fx_rate,
                "fx_source": fx_source,
                "kimchi_premium_pct": kimchi_pct,
                "kimchi_status": kimchi_status,
                "kimchi_label": kimchi_label,
                "calendar": calendar_info,
                "mood": mood,
                "summary_ko": summary_ko,
                "watch_point_ko": watch_point_ko,
                "llm_used": llm_used,
                "llm_provider": "ollama" if llm_used else "numeric_fallback",
                "llm_model": llm_model,
                "llm_latency_sec": llm_latency_sec,
                "llm_status": llm_status,
            }

            with self._lock:
                self._cached_data = briefing
            self._save_to_storage(briefing)
            return briefing
        finally:
            with self._lock:
                self._is_updating = False

    def start_periodic_updater(self, interval_sec: float = 900.0) -> None:
        """백그라운드 스레드에서 주기적으로 외부 거시·김프 브리핑을 갱신한다."""
        with self._lock:
            if self._periodic_thread and self._periodic_thread.is_alive():
                return
            self._stop_periodic.clear()

            def _loop() -> None:
                # 기동 직후 1회 비동기 수집 후 주기 대기
                try:
                    self._sync_refresh()
                except Exception as exc:
                    logger.debug("[%s] 초기 외부 브리핑 갱신 예외 (무시): %s", self.exchange_scope.upper(), exc)

                while not self._stop_periodic.wait(interval_sec):
                    try:
                        self._sync_refresh()
                    except Exception as exc:
                        logger.debug("[%s] 정기 외부 브리핑 갱신 예외 (무시): %s", self.exchange_scope.upper(), exc)

            self._periodic_thread = threading.Thread(
                target=_loop,
                daemon=True,
                name=f"{self.exchange_scope}_ExternalMacroPeriodicUpdater",
            )
            self._periodic_thread.start()

    def stop_periodic_updater(self) -> None:
        self._stop_periodic.set()
