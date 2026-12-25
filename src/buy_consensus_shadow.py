"""Gemini + Groq BUY 전용 2중 합의 검증 (관찰 / Shadow 모드).

- 실거래 주문 경로(BUY 승인/차단, 가격, 비중, entry_safety fail-closed)에 일체 개입하지 않는다.
- 기본값은 비활성화(`AI_BUY_CONSENSUS_SHADOW_ENABLED=false`)이며, 활성화 시에도
  최종 `action == "BUY"` 확정 건만 Bounded Queue + 단일 백그라운드 데몬 스레드로 비동기 검증한다.
- 확증 편향 방지를 위해 Gemini의 결론(`ACTION`/`REASON`/`ALPHA_SCORE`)을 숨긴 Blind 스냅샷만
  Groq(`UPBIT_GROQ_API_KEY` 전용, `task="entry_eval"`, `reasoning_effort="medium"`, 평시 95% 쿼터 가드)에 전달한다.
- 오류·타임아웃·쿼터 소진은 절대 `VETO_HOLD`/`AGREE_BUY`로 변환하지 않고 `FAILED_*` 상태로 분리 기록한다.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import statistics
import threading
import time
from collections import Counter
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 폴백
    fcntl = None  # type: ignore[assignment]

try:
    from parallel_entry_eval.selector import FORBIDDEN_PRIVATE_KEYS as _BASE_FORBIDDEN_KEYS
except ImportError:  # pragma: no cover
    try:
        from src.parallel_entry_eval.selector import FORBIDDEN_PRIVATE_KEYS as _BASE_FORBIDDEN_KEYS
    except ImportError:
        _BASE_FORBIDDEN_KEYS = frozenset({
            "krw_available", "coin_available", "avg_buy_price", "account", "account_id",
            "uuid", "order_id", "identifier", "api_key", "access_key", "secret_key",
            "trade_memory_context", "raw_log", "log_line",
        })

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPT_VERSION = "buy_consensus_shadow_v1"
SCHEMA_VERSION = "1.0"

# 민감정보 및 확증 편향 유발(Gemini 1차 결론) 키를 스냅샷에서 원천 차단한다.
SHADOW_FORBIDDEN_KEYS = _BASE_FORBIDDEN_KEYS | frozenset({
    "krw_balance",
    "coin_balance",
    "coin_value",
    "trade_memory",
    "gemini_action",
    "gemini_reason",
    "gemini_alpha_score",
    "gemini_model",
    "primary_action",
    "primary_reason",
})

ALLOWED_VERDICTS = frozenset({"AGREE_BUY", "VETO_HOLD"})

BUY_CONSENSUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "confidence", "alpha_score", "red_flags", "reason"],
    "properties": {
        "verdict": {"type": "string", "enum": ["AGREE_BUY", "VETO_HOLD"]},
        "confidence": {"type": "integer"},
        "alpha_score": {"type": "integer"},
        "red_flags": {"type": "array"},
        "reason": {"type": "string"},
    },
}

SHADOW_SYSTEM_INSTRUCTION = (
    "당신은 업비트 현물 암호화폐 매수 시나리오의 독립 2차 리스크 심사관입니다. "
    "제공된 공개 확정봉 데이터, 기술 지표, 호가·수급 수치와 시나리오 가격 구조만 사용해 독립적으로 판단하세요. "
    "허위 돌파, 윗꼬리 매도벽 덤핑, 과열 추격, 약세장 역추세, 손익비 부족 등 반대 근거(red_flags)를 우선 점검하세요. "
    "외부 정보나 미래 가격을 추측하지 말고, 데이터가 불충분하거나 리스크가 우세하면 VETO_HOLD를 선택하세요. "
    "반드시 마크다운 없이 유효한 JSON 객체만 출력하고, reason은 자연스러운 한국어 1~2줄로 작성하세요."
)


def is_shadow_enabled() -> bool:
    """관찰(Shadow) 모드 활성화 여부를 반환한다. 기본값은 안전을 위해 false다."""
    return os.getenv("AI_BUY_CONSENSUS_SHADOW_ENABLED", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _default_storage_path(exchange_scope: str = "upbit") -> str:
    scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
    return os.path.join(PROJECT_ROOT, "data", scope, "buy_consensus_shadow.jsonl")


def assert_no_forbidden_keys(obj: Any, path: str = "") -> None:
    """Groq 전송 페이로드에 비공개·민감 키 또는 1차 결론 편향 키가 없는지 재귀 검사한다."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).strip().lower()
            if key_lower in SHADOW_FORBIDDEN_KEYS:
                raise ValueError(f"FORBIDDEN_SHADOW_KEY:{path}{k}")
            assert_no_forbidden_keys(v, f"{path}{k}.")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_no_forbidden_keys(item, f"{path}[{idx}].")


def build_blind_snapshot(
    *,
    market: str,
    bar_5m_utc: str,
    current_price: float,
    btc_regime: str,
    strategy_path: str,
    candidate_type: str,
    entry_price: float,
    target_price: float,
    stop_loss: float,
    alpha_threshold: int | None = None,
    public_market_features: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gemini 결론과 계좌 비밀정보를 제외한 순수 공개 시장 + 시나리오 스냅샷을 생성한다."""
    cur_p = float(current_price or 0.0)
    ent_p = float(entry_price or cur_p)
    tp_p = float(target_price or 0.0)
    sl_p = float(stop_loss or 0.0)
    rr_ratio = 0.0
    if ent_p > sl_p > 0 and tp_p > ent_p:
        rr_ratio = round((tp_p - ent_p) / max(1e-9, ent_p - sl_p), 3)

    clean_features: dict[str, Any] = {}
    if isinstance(public_market_features, dict):
        for k, v in public_market_features.items():
            if str(k).strip().lower() not in SHADOW_FORBIDDEN_KEYS:
                clean_features[str(k)] = v

    snapshot: dict[str, Any] = {
        "exchange": "upbit",
        "market": str(market or "").upper(),
        "bar_5m_utc": str(bar_5m_utc or ""),
        "btc_regime": str(btc_regime or "NORMAL").upper(),
        "strategy_path": str(strategy_path or "STANDARD").upper(),
        "candidate_type": str(candidate_type or "CONFIRMED").upper(),
        "current_price": cur_p,
        "scenario_plan": {
            "entry_price": ent_p,
            "target_price": tp_p,
            "stop_loss": sl_p,
            "risk_reward_ratio": rr_ratio,
        },
        "public_market_features": clean_features,
    }
    if alpha_threshold is not None:
        snapshot["alpha_threshold"] = int(alpha_threshold)

    assert_no_forbidden_keys(snapshot)
    return snapshot


def build_consensus_prompt(blind_snapshot: dict[str, Any]) -> str:
    """Blind 공개 스냅샷 기반 2차 독립 검증 프롬프트를 생성한다."""
    assert_no_forbidden_keys(blind_snapshot)
    body = json.dumps(blind_snapshot, ensure_ascii=False, sort_keys=True)
    return (
        f"[PROMPT_VERSION={PROMPT_VERSION} SCHEMA_VERSION={SCHEMA_VERSION}]\n"
        "아래는 업비트 현물 종목의 확정 공개 시장 지표와 검토 대상 매수 시나리오 가격 구조입니다.\n"
        "사전 결론 없이 독립적으로 진입 타당성과 반대 리스크(허위 돌파, 윗꼬리 덤핑, 과열, 약세장 역추세, 손익비)를 심사하세요.\n"
        "반드시 아래 JSON 스키마로만 응답하세요:\n"
        '{"verdict": "AGREE_BUY" | "VETO_HOLD", "confidence": 0~100, "alpha_score": 0~100, '
        '"red_flags": ["CODE_OR_SHORT_TAG"], "reason": "한국어 1~2줄 근거 및 가장 강한 반대 근거"}\n'
        f"SCENARIO_SNAPSHOT={body}"
    )


def validate_consensus_response(raw: Any) -> tuple[bool, dict[str, Any], str]:
    """Groq 2차 검증 JSON 응답을 엄격히 검증한다. 실패 시 절대 VETO/AGREE로 변환하지 않는다."""
    if not isinstance(raw, dict):
        return False, {}, "RESPONSE_NOT_OBJECT"

    verdict = str(raw.get("verdict") or "").strip().upper()
    if verdict not in ALLOWED_VERDICTS:
        return False, {}, "INVALID_VERDICT"

    raw_conf = raw.get("confidence")
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        return False, {}, "INVALID_CONFIDENCE"
    confidence = max(0, min(100, int(round(float(raw_conf)))))

    raw_alpha = raw.get("alpha_score")
    if isinstance(raw_alpha, bool) or not isinstance(raw_alpha, (int, float)):
        return False, {}, "INVALID_ALPHA_SCORE"
    alpha_score = max(0, min(100, int(round(float(raw_alpha)))))

    raw_flags = raw.get("red_flags")
    if not isinstance(raw_flags, list):
        return False, {}, "INVALID_RED_FLAGS"
    red_flags = [
        str(item).strip()[:64]
        for item in raw_flags
        if isinstance(item, str) and item.strip()
    ][:10]

    reason = str(raw.get("reason") or "").strip()
    if not reason:
        return False, {}, "EMPTY_REASON"

    return True, {
        "verdict": verdict,
        "confidence": confidence,
        "alpha_score": alpha_score,
        "red_flags": red_flags,
        "reason": reason[:300],
    }, "OK"


def _classify_provider_failure(error_kind: str) -> str:
    err = str(error_kind or "").strip().upper()
    if err == "TIMEOUT":
        return "FAILED_TIMEOUT"
    if err in ("QUOTA_EXHAUSTED", "RATE_LIMIT_EXCEEDED"):
        return "FAILED_QUOTA"
    if err in ("ALL_MODELS_COOLING_DOWN", "ALL_MODELS_UNAVAILABLE"):
        return "FAILED_COOLDOWN"
    if err in ("JSON_PARSE_ERROR", "SCHEMA_VALIDATION_FAILED", "EMPTY_CHOICES"):
        return "FAILED_INVALID"
    if err == "API_KEY_MISSING":
        return "FAILED_CONFIG"
    return "FAILED_HTTP"


def _create_default_groq_provider(exchange_scope: str, timeout_sec: float) -> Any | None:
    """업비트 전용 키(UPBIT_GROQ_API_KEY)가 있을 때만 GroqProvider를 생성한다."""
    scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
    if scope != "upbit":
        return None
    api_key = os.getenv("UPBIT_GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        from groq_provider import GroqProvider
    except ImportError:
        from src.groq_provider import GroqProvider
    return GroqProvider(api_key=api_key, exchange_scope=scope, timeout=timeout_sec)


class BuyConsensusShadowEvaluator:
    """BUY 확정 건만 백그라운드로 Groq 2차 독립 검증해 JSONL로 영속화하는 관찰 워커."""

    _instances: dict[str, BuyConsensusShadowEvaluator] = {}
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(
        cls,
        exchange_scope: str = "upbit",
        *,
        storage_path: str | None = None,
    ) -> BuyConsensusShadowEvaluator:
        scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
        with cls._instance_lock:
            inst = cls._instances.get(scope)
            if inst is None:
                inst = cls(exchange_scope=scope, storage_path=storage_path)
                cls._instances[scope] = inst
            return inst

    @classmethod
    def reset_instances(cls) -> None:
        """단위 테스트 격리를 위해 싱글톤 워커를 안전하게 종료·초기화한다."""
        with cls._instance_lock:
            for inst in list(cls._instances.values()):
                inst.stop(timeout=2.0)
            cls._instances.clear()

    def __init__(
        self,
        *,
        exchange_scope: str = "upbit",
        storage_path: str | None = None,
        groq_provider: Any | None = None,
        timeout_sec: float | None = None,
        max_queue: int | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.exchange_scope = str(exchange_scope or "upbit").strip().lower() or "upbit"
        self.storage_path = (storage_path or _default_storage_path(self.exchange_scope)).strip()
        self.timeout_sec = float(
            timeout_sec if timeout_sec is not None else os.getenv("AI_BUY_CONSENSUS_TIMEOUT_SEC", "6.0")
        )
        self.max_queue = max(
            1,
            int(max_queue if max_queue is not None else os.getenv("AI_BUY_CONSENSUS_MAX_QUEUE", "16")),
        )
        self._now_fn = now_fn
        self._injected_groq_provider = groq_provider
        self._cached_groq: tuple[str, Any] | None = None

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=self.max_queue)
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._seen_dedup_keys: set[str] = set()
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        # 운영 관측 카운터
        self.enqueued_count = 0
        self.dropped_queue_full = 0
        self.dropped_duplicate = 0
        self.processed_count = 0

        self._load_existing_dedup_keys()

    def _load_existing_dedup_keys(self) -> None:
        """재시작 시 최근 JSONL 기록의 중복 키를 적재해 동일 봉 중복 호출을 막는다."""
        if not self.storage_path or not os.path.isfile(self.storage_path):
            return
        try:
            with open(self.storage_path, "r", encoding="utf-8") as fp:
                for line in fp:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        rec = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    dedup_key = str(rec.get("dedup_key") or "").strip()
                    if dedup_key:
                        self._seen_dedup_keys.add(dedup_key)
        except OSError:
            pass

    def _resolve_groq_provider(self) -> Any | None:
        if self._injected_groq_provider is not None:
            return self._injected_groq_provider
        if self.exchange_scope != "upbit":
            return None
        api_key = os.getenv("UPBIT_GROQ_API_KEY", "").strip()
        if not api_key:
            return None
        with self._lock:
            if self._cached_groq is not None and self._cached_groq[0] == api_key:
                return self._cached_groq[1]
            if self._cached_groq is not None and hasattr(self._cached_groq[1], "close"):
                try:
                    self._cached_groq[1].close()
                except Exception:
                    pass
            provider = _create_default_groq_provider(self.exchange_scope, self.timeout_sec)
            if provider is not None:
                self._cached_groq = (api_key, provider)
            return provider

    def _ensure_worker_started_locked(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name=f"{self.exchange_scope}_BuyConsensusShadowWorker",
        )
        self._worker_thread.start()

    def enqueue(
        self,
        *,
        market: str,
        bar_5m_utc: str,
        decision_ts: float,
        current_price: float,
        btc_regime: str,
        strategy_path: str,
        candidate_type: str,
        entry_price: float,
        target_price: float,
        stop_loss: float,
        alloc_pct: float,
        gemini_alpha_score: int = 0,
        gemini_model: str = "",
        alpha_threshold: int | None = None,
        public_market_features: dict[str, Any] | None = None,
    ) -> str | None:
        """BUY 확정 건을 비블로킹으로 관찰 큐에 적재하고 consensus_id를 반환한다. 실패/드롭 시 None."""
        norm_market = str(market or "").strip().upper()
        norm_bar = str(bar_5m_utc or "").strip()
        ts_val = float(decision_ts or self._now_fn())
        dedup_key = f"{self.exchange_scope}:{norm_market}:{norm_bar}" if norm_bar else ""
        consensus_id = f"{self.exchange_scope}:{norm_market}:{norm_bar or int(ts_val)}:{int(ts_val)}"

        try:
            blind_snapshot = build_blind_snapshot(
                market=norm_market,
                bar_5m_utc=norm_bar,
                current_price=current_price,
                btc_regime=btc_regime,
                strategy_path=strategy_path,
                candidate_type=candidate_type,
                entry_price=entry_price,
                target_price=target_price,
                stop_loss=stop_loss,
                alpha_threshold=alpha_threshold,
                public_market_features=public_market_features,
            )
        except Exception as exc:
            logger.warning("[%s] BUY 2중 합의 관찰 스냅샷 생성 차단(안전 스킵): %s", norm_market, exc)
            return None

        job: dict[str, Any] = {
            "consensus_id": consensus_id,
            "dedup_key": dedup_key,
            "exchange": self.exchange_scope,
            "market": norm_market,
            "bar_5m_utc": norm_bar,
            "decision_ts": ts_val,
            "btc_regime": str(btc_regime or "NORMAL").upper(),
            "strategy_path": str(strategy_path or "STANDARD").upper(),
            "candidate_type": str(candidate_type or "CONFIRMED").upper(),
            "primary_summary": {
                "provider": "gemini",
                "model": str(gemini_model or ""),
                "alpha_score": int(gemini_alpha_score or 0),
                "entry_price": float(entry_price or 0.0),
                "target_price": float(target_price or 0.0),
                "stop_loss": float(stop_loss or 0.0),
                "alloc_pct": float(alloc_pct or 0.0),
            },
            "blind_snapshot": blind_snapshot,
        }

        with self._lock:
            if dedup_key and dedup_key in self._seen_dedup_keys:
                self.dropped_duplicate += 1
                return None
            if len(self._seen_dedup_keys) > 2000:
                self._seen_dedup_keys.clear()
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                self.dropped_queue_full += 1
                logger.info("[%s] BUY 2중 합의 관찰 큐 포화(max=%d)로 스킵", norm_market, self.max_queue)
                return None
            if dedup_key:
                self._seen_dedup_keys.add(dedup_key)
            self.enqueued_count += 1
            self._ensure_worker_started_locked()

        return consensus_id

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                self._queue.task_done()
                break
            try:
                self._process_job(job)
            except Exception as exc:
                logger.debug("BUY 2중 합의 관찰 워커 예외(무시): %s", exc)
            finally:
                self.processed_count += 1
                self._queue.task_done()

    def _process_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """단일 관찰 건을 Groq로 독립 검증하고 JSONL에 영속 기록한다."""
        started = time.monotonic()
        status = "FAILED_CONFIG"
        groq_model = ""
        verdict: str | None = None
        confidence: int | None = None
        groq_alpha_score: int | None = None
        red_flags: list[str] = []
        reason = ""
        error_code = ""

        provider = self._resolve_groq_provider()
        if provider is None or not getattr(provider, "is_available", False):
            status = "FAILED_CONFIG"
            error_code = "GROQ_KEY_MISSING"
        else:
            try:
                prompt = build_consensus_prompt(job["blind_snapshot"])
                res = provider.complete_json(
                    prompt,
                    system_instruction=SHADOW_SYSTEM_INSTRUCTION,
                    schema=BUY_CONSENSUS_SCHEMA,
                    timeout=self.timeout_sec,
                    max_tokens=1024,
                    temperature=0.1,
                    for_emergency=False,
                    task="entry_eval",
                )
                groq_model = str(getattr(res, "model", "") or "")
                if getattr(res, "success", False):
                    ok, parsed, err = validate_consensus_response(getattr(res, "value", None))
                    if ok:
                        status = "SUCCESS"
                        verdict = parsed["verdict"]
                        confidence = parsed["confidence"]
                        groq_alpha_score = parsed["alpha_score"]
                        red_flags = parsed["red_flags"]
                        reason = parsed["reason"]
                    else:
                        status = "FAILED_INVALID"
                        error_code = err
                else:
                    raw_err = str(getattr(res, "error_kind", "") or "HTTP_ERROR")
                    status = _classify_provider_failure(raw_err)
                    error_code = raw_err
            except Exception as exc:
                status = "FAILED_HTTP"
                error_code = type(exc).__name__

        latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        record: dict[str, Any] = {
            "consensus_id": job["consensus_id"],
            "dedup_key": job.get("dedup_key", ""),
            "mode": "SHADOW",
            "prompt_version": PROMPT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "exchange": job["exchange"],
            "market": job["market"],
            "bar_5m_utc": job["bar_5m_utc"],
            "decision_ts": job["decision_ts"],
            "btc_regime": job["btc_regime"],
            "strategy_path": job["strategy_path"],
            "candidate_type": job["candidate_type"],
            "primary": job["primary_summary"],
            "secondary": {
                "provider": "groq",
                "model": groq_model,
                "status": status,
                "verdict": verdict,
                "confidence": confidence,
                "alpha_score": groq_alpha_score,
                "red_flags": red_flags,
                "reason": reason,
                "error_code": error_code,
                "latency_ms": latency_ms,
            },
            "evaluated_at": float(self._now_fn()),
        }
        self._append_record(record)
        logger.info(
            "🔍 [BUY 2중 합의 관찰 - %s] status=%s verdict=%s conf=%s flags=%s (%.0fms)",
            job["market"],
            status,
            verdict or "-",
            confidence if confidence is not None else "-",
            ",".join(red_flags[:3]) or "-",
            latency_ms,
        )
        return record

    def _append_record(self, record: dict[str, Any]) -> None:
        """JSONL 파일에 파일 락과 flush/fsync으로 안전하게 1줄 추가한다."""
        if not self.storage_path:
            return
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._file_lock:
            parent = os.path.dirname(os.path.abspath(self.storage_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.storage_path, "a", encoding="utf-8") as fp:
                if fcntl is not None:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                try:
                    fp.write(line)
                    fp.flush()
                    os.fsync(fp.fileno())
                finally:
                    if fcntl is not None:
                        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)

    def flush(self, timeout: float = 5.0) -> bool:
        """대기 중인 모든 관찰 작업이 완료될 때까지 최대 timeout초 대기한다."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.02)
        return self._queue.unfinished_tasks == 0

    def stop(self, timeout: float = 2.0) -> None:
        """워커 스레드와 내부 Groq Session을 안전하게 종료한다."""
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread = self._worker_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            if self._cached_groq is not None and hasattr(self._cached_groq[1], "close"):
                try:
                    self._cached_groq[1].close()
                except Exception:
                    pass
            self._cached_groq = None


def maybe_enqueue_buy_consensus_shadow(
    *,
    exchange_scope: str = "upbit",
    market: str,
    bar_5m_utc: str,
    decision_ts: float,
    current_price: float,
    btc_regime: str,
    strategy_path: str,
    candidate_type: str,
    entry_price: float,
    target_price: float,
    stop_loss: float,
    alloc_pct: float,
    gemini_alpha_score: int = 0,
    gemini_model: str = "",
    alpha_threshold: int | None = None,
    public_market_features: dict[str, Any] | None = None,
) -> str | None:
    """Shadow 모드가 활성화된 경우에만 BUY 확정 건을 비블로킹 관찰 큐에 등록한다."""
    if not is_shadow_enabled():
        return None
    try:
        evaluator = BuyConsensusShadowEvaluator.get_instance(exchange_scope=exchange_scope)
        return evaluator.enqueue(
            market=market,
            bar_5m_utc=bar_5m_utc,
            decision_ts=decision_ts,
            current_price=current_price,
            btc_regime=btc_regime,
            strategy_path=strategy_path,
            candidate_type=candidate_type,
            entry_price=entry_price,
            target_price=target_price,
            stop_loss=stop_loss,
            alloc_pct=alloc_pct,
            gemini_alpha_score=gemini_alpha_score,
            gemini_model=gemini_model,
            alpha_threshold=alpha_threshold,
            public_market_features=public_market_features,
        )
    except Exception as exc:
        logger.debug("[%s] BUY 2중 합의 관찰 적재 생략: %s", market, exc)
        return None


def load_shadow_records(storage_path: str) -> list[dict[str, Any]]:
    """저장된 JSONL 관찰 기록을 읽기 전용으로 적재한다."""
    if not storage_path or not os.path.isfile(storage_path):
        return []
    records: list[dict[str, Any]] = []
    with open(storage_path, "r", encoding="utf-8") as fp:
        for line in fp:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def load_realized_trades_by_consensus_id(db_path: str) -> dict[str, dict[str, Any]]:
    """SQLite trade_memory.raw_data에서 consensus_id가 기록된 실체결 손익을 읽기 전용으로 조인한다."""
    import sqlite3

    result: dict[str, dict[str, Any]] = {}
    if not db_path or not os.path.exists(db_path):
        return result
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        rows = conn.execute("SELECT pnl_pct, pnl_krw, raw_data FROM trade_memory").fetchall()
        for pnl_pct, pnl_krw, raw_data in rows:
            if not raw_data:
                continue
            try:
                raw = json.loads(raw_data)
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("consensus_id") or "").strip()
            if not cid:
                continue
            result[cid] = {
                "pnl_pct": float(pnl_pct or raw.get("pnl_pct") or 0.0),
                "pnl_krw": float(pnl_krw or raw.get("pnl_krw") or 0.0),
                "is_win": float(pnl_krw or raw.get("pnl_krw") or 0.0) > 0,
            }
    except Exception:
        return result
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result


def summarize_shadow_records(
    records: list[dict[str, Any]],
    outcomes_by_id: dict[str, dict[str, Any]] | None = None,
    realized_trades_by_consensus_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """AGREE_BUY / VETO_HOLD / FAILED 그룹별 빈도, 지연, 사후 성과, 실체결 PnL 조인 및 승격 기준을 집계한다."""
    outcomes = outcomes_by_id or {}
    realized = realized_trades_by_consensus_id or {}
    buckets: dict[str, list[dict[str, Any]]] = {
        "AGREE_BUY": [],
        "VETO_HOLD": [],
        "FAILED": [],
    }
    red_flag_counter: Counter[str] = Counter()
    latencies: list[float] = []
    regimes: set[str] = set()

    for rec in records:
        sec = rec.get("secondary") if isinstance(rec.get("secondary"), dict) else {}
        status = str(sec.get("status") or "")
        verdict = str(sec.get("verdict") or "").upper()
        reg = str(rec.get("btc_regime") or "").upper()
        if reg:
            regimes.add(reg)
        lat = sec.get("latency_ms")
        if isinstance(lat, (int, float)) and lat >= 0:
            latencies.append(float(lat))
        for flag in sec.get("red_flags") or []:
            if isinstance(flag, str) and flag.strip():
                red_flag_counter[flag.strip()] += 1

        if status == "SUCCESS" and verdict in ("AGREE_BUY", "VETO_HOLD"):
            buckets[verdict].append(rec)
        else:
            buckets["FAILED"].append(rec)

    def _agg_group(group_records: list[dict[str, Any]]) -> dict[str, Any]:
        ret_1h: list[float] = []
        ret_4h: list[float] = []
        mae_4h: list[float] = []
        mfe_4h: list[float] = []
        realized_pnl_pcts: list[float] = []
        realized_wins = 0
        false_veto_2pct = 0
        for rec in group_records:
            cid = str(rec.get("consensus_id") or "")
            rz = realized.get(cid)
            if isinstance(rz, dict):
                realized_pnl_pcts.append(float(rz.get("pnl_pct") or 0.0))
                if rz.get("is_win"):
                    realized_wins += 1
            out = outcomes.get(cid)
            if not isinstance(out, dict) or out.get("outcome_status") != "COMPLETE":
                continue
            r1 = out.get("return_1h_net")
            r4 = out.get("return_4h_net")
            mfe = out.get("mfe_4h_net")
            mae = out.get("mae_4h_net")
            if isinstance(r1, (int, float)):
                ret_1h.append(float(r1))
            if isinstance(r4, (int, float)):
                ret_4h.append(float(r4))
            if isinstance(mfe, (int, float)):
                mfe_4h.append(float(mfe))
                if float(mfe) >= 0.02:
                    false_veto_2pct += 1
            if isinstance(mae, (int, float)):
                mae_4h.append(float(mae))

        def _mean(vals: list[float]) -> float | None:
            return round(statistics.mean(vals), 6) if vals else None

        def _win_rate(vals: list[float]) -> float | None:
            if not vals:
                return None
            return round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 2)

        return {
            "count": len(group_records),
            "complete_outcomes": len(ret_4h),
            "win_rate_1h_pct": _win_rate(ret_1h),
            "win_rate_4h_pct": _win_rate(ret_4h),
            "mean_return_1h_net": _mean(ret_1h),
            "mean_return_4h_net": _mean(ret_4h),
            "mean_mfe_4h_net": _mean(mfe_4h),
            "mean_mae_4h_net": _mean(mae_4h),
            "surge_2pct_count": false_veto_2pct,
            "realized_count": len(realized_pnl_pcts),
            "realized_win_rate_pct": round(realized_wins / len(realized_pnl_pcts) * 100.0, 2) if realized_pnl_pcts else None,
            "realized_mean_pnl_pct": round(statistics.mean(realized_pnl_pcts), 4) if realized_pnl_pcts else None,
        }

    total = len(records)
    success_total = len(buckets["AGREE_BUY"]) + len(buckets["VETO_HOLD"])
    success_rate_pct = round((success_total / total) * 100.0, 2) if total > 0 else 0.0

    latencies_sorted = sorted(latencies)
    p50_ms = round(statistics.median(latencies_sorted), 2) if latencies_sorted else 0.0
    p95_idx = min(len(latencies_sorted) - 1, int(len(latencies_sorted) * 0.95)) if latencies_sorted else 0
    p95_ms = round(latencies_sorted[p95_idx], 2) if latencies_sorted else 0.0

    groups = {name: _agg_group(items) for name, items in buckets.items()}
    agree_4h = groups["AGREE_BUY"]["mean_return_4h_net"]
    veto_4h = groups["VETO_HOLD"]["mean_return_4h_net"]
    promotion_checks = {
        "enough_agree_samples": groups["AGREE_BUY"]["count"] >= 20,
        "enough_veto_samples": groups["VETO_HOLD"]["count"] >= 10,
        "multi_regime_covered": len(regimes) >= 2,
        "success_rate_ok": total > 0 and success_rate_pct >= 95.0,
        "p95_latency_ok": bool(latencies_sorted) and p95_ms <= 3500.0,
        "veto_underperforms_agree": (
            agree_4h is not None and veto_4h is not None and veto_4h < agree_4h
        ),
    }

    return {
        "total_records": total,
        "success_rate_pct": success_rate_pct,
        "latency_p50_ms": p50_ms,
        "latency_p95_ms": p95_ms,
        "regimes_observed": sorted(regimes),
        "groups": groups,
        "top_red_flags": red_flag_counter.most_common(10),
        "promotion_checks": promotion_checks,
        "ready_for_enforcement": all(promotion_checks.values()),
    }


def format_shadow_summary_markdown(summary: dict[str, Any]) -> str:
    """일일 퀀트 리포트에 부착할 2중 합의 Shadow 요약 마크다운 섹션을 생성한다."""
    lines = [
        "",
        "## BUY 2중 합의(Gemini + Groq Shadow) 자동 집계",
        f"- 총 관찰: {summary.get('total_records', 0)}건 | 검증 성공률: {summary.get('success_rate_pct', 0.0):.1f}% | "
        f"p50={summary.get('latency_p50_ms', 0.0):.0f}ms / p95={summary.get('latency_p95_ms', 0.0):.0f}ms | "
        f"승격 준비: {'예' if summary.get('ready_for_enforcement') else '아니오'}",
    ]
    for label, key in (("AGREE_BUY", "AGREE_BUY"), ("VETO_HOLD", "VETO_HOLD"), ("FAILED", "FAILED")):
        g = (summary.get("groups") or {}).get(key) or {}
        r4 = f"{g['mean_return_4h_net'] * 100:+.2f}%" if isinstance(g.get("mean_return_4h_net"), (int, float)) else "-"
        rz_cnt = int(g.get("realized_count", 0) or 0)
        rz_pnl = f"{g['realized_mean_pnl_pct']:+.2f}%" if isinstance(g.get("realized_mean_pnl_pct"), (int, float)) else "-"
        lines.append(f"- `{label}`: {g.get('count', 0)}건 | 4H 평균순수익={r4} | 실체결 조인 {rz_cnt}건(평균 {rz_pnl})")
    return "\n".join(lines) + "\n"


def generate_shadow_daily_summary(
    shadow_path: str,
    db_path: str = "",
    *,
    fetch_outcomes: bool = False,
) -> dict[str, Any] | None:
    """일일 배치용 Shadow 성과·실체결 조인 집계 (파일 부재·오류 시 Fail-Open None 반환)."""
    if not shadow_path or not os.path.exists(shadow_path):
        return None
    try:
        records = load_shadow_records(shadow_path)
        if not records:
            return None
        realized = load_realized_trades_by_consensus_id(db_path) if db_path else {}
        outcomes = None
        if fetch_outcomes:
            try:
                import requests

                from parallel_entry_eval.outcomes import compute_candidate_outcome
                from parallel_entry_eval.selector import parse_utc_timestamp

                candles_cache: dict[str, list[dict[str, Any]]] = {}
                outcomes = {}
                now_ts = time.time()
                for rec in records[-100:]:
                    cid = str(rec.get("consensus_id") or "")
                    market = str(rec.get("market") or "").upper()
                    if not cid or not market:
                        continue
                    if market not in candles_cache:
                        resp = requests.get(
                            "https://api.upbit.com/v1/candles/minutes/5",
                            params={"market": market, "count": 200},
                            timeout=5.0,
                        )
                        resp.raise_for_status()
                        data = resp.json()
                        candles_cache[market] = data if isinstance(data, list) else []
                    bar_utc = str(rec.get("bar_5m_utc") or "")
                    outcomes[cid] = compute_candidate_outcome(
                        {
                            "candidate_key": cid,
                            "decision_ts": float(rec.get("decision_ts") or now_ts),
                            "bar_5m_utc": bar_utc,
                            "bar_5m_ts": parse_utc_timestamp(bar_utc),
                        },
                        candles_cache[market],
                        now_ts=now_ts,
                    )
            except Exception:
                outcomes = None
        return summarize_shadow_records(
            records,
            outcomes_by_id=outcomes,
            realized_trades_by_consensus_id=realized,
        )
    except Exception:
        return None
