import json
import logging
import os
import threading
import time
import uuid
from collections import Counter
from typing import Any

from db_manager import get_db_manager, get_exchange_db_path
from order_safety import load_json_with_backup_recovery, write_json_atomically
from trade_lesson_reviewer import TradeLessonReviewer

logger = logging.getLogger(__name__)

# 손절·성공 교훈 예산 분리 및 N>=5 통계 패턴만 프롬프트 JSON 데이터 블록으로 격리 주입한다.
MAX_FEEDBACK_CONTEXT_CHARS = 1000
MIN_STATISTICAL_PATTERN_SAMPLES = 5
_HEADER_MAX_CHARS = 220
_LOSS_SECTION_MAX_CHARS = 380
_WIN_SECTION_MAX_CHARS = 380


class TradeMemoryManager:
    """
    자가 진화형 AI 매매 복기 및 피드백 메모리 (SQLite DB + JSON 듀얼 영속성)
    - SQLite trading.db 및 data/trade_memory.json 파일에 완료된 거래의 진입 근거, 결과(익절/손절), 수익률 영구 저장
    - 퀀트 속성(BTC 레짐, 알파 점수 구간, 지표 상태, 보유시간) 정량 태깅 및 성과 분석 (과제 F)
    - 최근 성공 및 실패 패턴을 분석하여 Gemini 퀀트 프롬프트에 '피드백 교훈'으로 자동 주입
    - 시간이 지날수록 동일한 실수를 반복하지 않고 승률이 우상향하도록 진화
    """

    def __init__(
        self,
        memory_file: str | None = None,
        data_dir: str | None = None,
        exchange_scope: str = "",
        legacy_exchange: str = "",
        lesson_reviewer: TradeLessonReviewer | None = None,
        enable_ai_review: bool | None = None,
    ):
        self._lock = threading.RLock()
        self.data_dir = data_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.memory_file = memory_file or os.path.join(self.data_dir, "trade_memory.json")
        # 거래 메모리는 자신이 소유한 거래소 data_dir의 DB에만 기록한다.
        self.db = get_db_manager(get_exchange_db_path(self.data_dir))
        # 거래소별 성과 표본을 분리해 다른 거래소 결과가 AI 피드백에 섞이지 않게 한다.
        self.exchange_scope = exchange_scope.strip().lower()
        # 전용 저장소에서만 허용하는 구형 무표기 기록의 안전한 귀속 대상이다.
        self.legacy_exchange = legacy_exchange.strip().lower()
        self.trades: list[dict[str, Any]] = []
        self._load_memory()
        if lesson_reviewer is not None:
            self.lesson_reviewer = lesson_reviewer
            if getattr(self.lesson_reviewer, "on_review_complete", None) is None:
                self.lesson_reviewer.on_review_complete = self.apply_lesson_review
        else:
            self.lesson_reviewer = TradeLessonReviewer(
                on_review_complete=self.apply_lesson_review,
                exchange_scope=self.exchange_scope or "upbit",
                enabled=enable_ai_review,
            )

    def _enqueue_lesson_review(self, trade_item: dict[str, Any]) -> None:
        """확정 거래 기록 후 비동기 사후 복기 큐에 안전하게 적재한다 (실패 무시)."""
        reviewer = getattr(self, "lesson_reviewer", None)
        if reviewer is None:
            return
        try:
            reviewer.enqueue(trade_item)
        except Exception as exc:
            logger.debug("거래 사후 복기 큐 적재 예외 (무시): %s", exc)

    def apply_lesson_review(self, trade_id: str, review_fields: dict[str, Any]) -> bool:
        """비동기 사후 복기 결과를 JSON 메모리와 SQLite raw_data에 원자적으로 반영한다."""
        tid = str(trade_id or "").strip()
        if not tid or not isinstance(review_fields, dict):
            return False

        lesson_text = str(review_fields.get("lesson") or "").strip()
        lesson_source = str(review_fields.get("lesson_source") or "").strip()
        lesson_review = review_fields.get("lesson_review")
        if not lesson_text or not lesson_source or not isinstance(lesson_review, dict):
            return False

        updates = {
            "lesson": lesson_text,
            "lesson_source": lesson_source,
            "lesson_review": dict(lesson_review),
        }
        updated_json = False
        exchange_for_db = self.exchange_scope or "upbit"

        with self._lock:
            self._load_memory()
            for item in self.trades:
                if str(item.get("trade_id") or "").strip() == tid:
                    item.update(updates)
                    exchange_for_db = str(item.get("exchange") or exchange_for_db).strip().lower()
                    updated_json = True
                    break
            if updated_json:
                self._save_memory()

        updated_db = False
        try:
            updated_db = bool(self.db.update_trade_review(exchange_for_db, tid, updates))
        except Exception as exc:
            logger.debug("SQLite 사후 복기 반영 오류: trade_id=%s err=%s", tid, exc)

        if updated_json or updated_db:
            logger.info(
                "📝 [AI 사후 복기 반영] trade_id=%s source=%s tag=%s",
                tid,
                lesson_source,
                lesson_review.get("root_cause_tag", "OTHER"),
            )
        return updated_json or updated_db

    def _load_memory(self):
        with self._lock:
            data = load_json_with_backup_recovery(self.memory_file, default=[])
            stored_scope = ""
            if isinstance(data, list):
                loaded_trades = data
            elif isinstance(data, dict):
                loaded_trades = data.get("completed_trades", [])
                stored_scope = str(data.get("exchange_scope", "")).lower()
            else:
                loaded_trades = []
            if self.exchange_scope:
                normalized_trades: list[dict[str, Any]] = []
                foreign: list[dict[str, Any]] = []
                legacy_normalized = False
                for trade in loaded_trades:
                    record_scope = str(trade.get("exchange", "")).lower()
                    if record_scope == self.exchange_scope:
                        normalized_trades.append(trade)
                    elif not record_scope and self.legacy_exchange == self.exchange_scope:
                        # 해당 경로의 구형 기록만 명시적으로 현재 거래소 소유로 승격한다.
                        normalized_trade = dict(trade)
                        normalized_trade["exchange"] = self.exchange_scope
                        normalized_trades.append(normalized_trade)
                        legacy_normalized = True
                    else:
                        foreign.append(trade)

                self.trades = normalized_trades
                # 신규 빈 파일은 마이그레이션 대상이 아니며 불필요한 운영 경고를 남기지 않는다.
                needs_migration = bool(loaded_trades) and bool(
                    foreign or legacy_normalized or stored_scope != self.exchange_scope
                )
                if needs_migration:
                    # 원본 전체와 격리 대상 모두 보존하므로 운영 데이터는 손실되지 않는다.
                    archive_path = f"{self.memory_file}.{self.exchange_scope}.pre-migration.audit.json"
                    write_json_atomically(
                        archive_path,
                        {"schema_version": 2, "exchange_scope": self.exchange_scope, "source_records": loaded_trades},
                    )
                    # 타 거래소·판별 불가 구형 기록은 삭제하지 않고 감사 파일에 따로 남긴다.
                    write_json_atomically(
                        f"{self.memory_file}.{self.exchange_scope}.foreign-trades.audit.json",
                        {"schema_version": 2, "completed_trades": foreign},
                    )
                    # 이후 재조회에서는 전용 래퍼만 읽게 되어 동일 경고가 반복되지 않는다.
                    write_json_atomically(self.memory_file, {
                        "schema_version": 2,
                        "exchange_scope": self.exchange_scope,
                        "completed_trades": self.trades[-50:],
                    })
                    logger.warning(
                        "거래 메모리 마이그레이션 완료: %d건 격리, %d건을 %s 범위로 유지했습니다.",
                        len(foreign), len(self.trades), self.exchange_scope,
                    )
            else:
                self.trades = loaded_trades

    def load_memory(self) -> dict[str, Any]:
        """Load memory and return dict for compatibility."""
        with self._lock:
            self._load_memory()
            return {"completed_trades": list(self.trades)}

    def get_recent_trades(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return the most recent completed trades (newest first)."""
        with self._lock:
            self._load_memory()
            return list(reversed(self.trades[-limit:]))

    def _save_memory(self, *, strict: bool = False):
        with self._lock:
            try:
                write_json_atomically(self.memory_file, {
                    "schema_version": 2,
                    "exchange_scope": self.exchange_scope,
                    "completed_trades": self.trades[-50:],
                })
            except OSError as e:
                if strict:
                    raise
                logger.warning(f"매매 메모리 저장 실패: {e}")

    def record_completed_trade(
        self,
        market: str,
        side: str,
        entry_price: float,
        exit_price: float,
        pnl_pct: float,
        pnl_krw: float,
        reason: str,
        timestamp: str,
        position_id: str | None = None,
        trade_id: str | None = None,
        filled_volume: float = 0.0,
        fee: float = 0.0,
        slippage: float = 0.0,
        order_status: str = "FILLED",
        exchange: str = "upbit",
        btc_regime: str = "UNKNOWN",
        alpha_score: int | None = None,
        indicators: dict[str, Any] | None = None,
        bars_held: int | None = None,
        **extra_fields: Any,
    ):
        """완료된 거래 내역 및 실제 체결 결과 복기 기록 (과제 F 정량 태깅)"""
        if self.exchange_scope and exchange.lower() != self.exchange_scope:
            # 호출 실수로 타 거래소 결과가 현재 학습 파일에 섞이는 것을 원천 차단한다.
            logger.error("거래소 범위 불일치 거래 메모리 기록 차단: %s != %s", exchange, self.exchange_scope)
            return
        is_win = pnl_krw > 0
        lesson = ""
        if not is_win:
            lesson = f"손절 발생 ({pnl_pct:+.2f}%). 진입 당시 지표 과열 여부 및 거래량 지지 결여 확인 필요."
        else:
            lesson = f"성공적 익절 (+{pnl_pct:.2f}%). 명확한 지지선과 1:1.5 이상의 손익비 충족이 효과적이었음."

        hold_min = extra_fields.get("hold_duration_min")
        if hold_min is None and bars_held is not None:
            hold_min = int(bars_held) * 5
        elif hold_min is None:
            hold_min = 0

        trade_item = {
            "timestamp": timestamp,
            "exit_time": timestamp,
            "trade_id": trade_id or f"tr-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}",
            "position_id": position_id or market,
            "exchange": exchange,
            "market": market,
            "side": side,
            "exit_reason": side or reason,
            "order_status": order_status,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "filled_volume": filled_volume,
            "fee": fee,
            "slippage": slippage,
            "pnl_pct": pnl_pct,
            "pnl_krw": pnl_krw,
            "is_win": is_win,
            "reason": reason or side,
            "lesson": lesson,
            "lesson_source": "template",
            "btc_regime": btc_regime,
            "market_regime": btc_regime,
            "alpha_score": alpha_score,
            "indicators": indicators or {},
            "bars_held": bars_held,
            "hold_duration_min": hold_min,
        }
        trade_item.update(extra_fields)
        target_tid = str(trade_item.get("trade_id", "")).strip()
        # 같은 확정 체결의 재처리는 JSON과 SQLite 양쪽을 독립적으로 복구한다.
        confirmed_fill = target_tid.startswith("fill-")
        with self._lock:
            if confirmed_fill:
                existing = next((t for t in self.trades if t.get("trade_id") == target_tid), None)
                if existing is None:
                    self.trades.append(trade_item)
                    try:
                        self._save_memory(strict=True)
                    except OSError:
                        self.trades.pop()
                        raise
                # JSON 기록 직후 중단되었더라도 SQLite까지 반영될 때까지 예외를 전달한다.
                self.db.insert_trade(exchange, existing if existing is not None else trade_item)
                if existing is None:
                    self._enqueue_lesson_review(trade_item)
                return
            if target_tid:
                for existing in self.trades:
                    if str(existing.get("trade_id", "")).strip() == target_tid:
                        logger.info("동일 trade_id(%s) 중복 기록 차단", target_tid)
                        return
            self.trades.append(trade_item)
            self._save_memory()
            try:
                self.db.insert_trade(exchange, trade_item)
            except Exception as exc:
                logger.warning("SQLite 매매 기록 저장 오류: %s", exc)
            self._enqueue_lesson_review(trade_item)
        logger.info(f"🧠 [AI 매매 메모리 저장] {market} {side} 결과: {'승리(익절)' if is_win else '패배(손절)'} ({pnl_pct:+.2f}%, 실현: {pnl_krw:+,.0f}원)")

    def get_regime_performance_stats(self, min_sample_size: int = 3) -> dict[str, Any]:
        """시장 레짐별(NORMAL / RISK_OFF) 매매 성과 및 통계적 신뢰도 분석 (과제 D/F)"""
        with self._lock:
            self._load_memory()
            regime_map: dict[str, list[dict[str, Any]]] = {}
            for t in self.trades:
                rg = t.get("btc_regime", "NORMAL")
                regime_map.setdefault(rg, []).append(t)

            res = {}
            for rg, t_list in regime_map.items():
                n = len(t_list)
                wins = [t for t in t_list if t.get("pnl_krw", 0) > 0]
                losses = [t for t in t_list if t.get("pnl_krw", 0) <= 0]
                win_rate = (len(wins) / n * 100.0) if n > 0 else 0.0
                total_pnl = sum(t.get("pnl_krw", 0) for t in t_list)
                reliable = n >= min_sample_size
                avg_win = (sum(float(t.get("pnl_pct", 0.0)) for t in wins) / len(wins)) if wins else 0.0
                avg_loss = (abs(sum(float(t.get("pnl_pct", 0.0)) for t in losses)) / len(losses)) if losses else 0.0
                expectancy = ((win_rate / 100.0) * avg_win) - (((100.0 - win_rate) / 100.0) * avg_loss)
                gross_win = sum(float(t.get("pnl_krw", 0.0)) for t in wins)
                gross_loss = abs(sum(float(t.get("pnl_krw", 0.0)) for t in losses))
                profit_factor = (gross_win / gross_loss) if gross_loss > 0 else None
                # 포지션 단위의 누적 손익으로 레짐 내부 MDD를 계산한다. 자본 기준 MDD는 백테스트 결과를 사용한다.
                cumulative, peak, max_drawdown = 0.0, 0.0, 0.0
                for trade in t_list:
                    cumulative += float(trade.get("pnl_krw", 0.0))
                    peak = max(peak, cumulative)
                    max_drawdown = max(max_drawdown, peak - cumulative)
                avg_bars = sum(float(t.get("bars_held") or 0.0) for t in t_list) / n
                res[rg] = {
                    "sample_count": n,
                    "win_rate_pct": round(win_rate, 1),
                    "total_pnl_krw": round(total_pnl, 0),
                    "is_statistically_reliable": reliable,
                    "status": "OBSERVE_ONLY" if reliable else "INSUFFICIENT_SAMPLE",
                    "expectancy_pct": round(expectancy, 4),
                    "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
                    "max_drawdown_krw": round(max_drawdown, 0),
                    "avg_bars_held": round(avg_bars, 2),
                }
            return res

    def get_alpha_tier_stats(self, min_sample_size: int = 3) -> dict[str, Any]:
        """알파 점수 구간별(65-69, 70-79, 80+) 매매 성과 분석 (과제 F)"""
        with self._lock:
            self._load_memory()
            tiers = {"65-69": [], "70-79": [], "80+": [], "unspecified": []}
            for t in self.trades:
                score = t.get("alpha_score")
                if score is None:
                    tiers["unspecified"].append(t)
                elif score >= 80:
                    tiers["80+"].append(t)
                elif score >= 70:
                    tiers["70-79"].append(t)
                elif score >= 65:
                    tiers["65-69"].append(t)
                else:
                    tiers["unspecified"].append(t)

            res = {}
            for tier_name, t_list in tiers.items():
                if not t_list:
                    continue
                n = len(t_list)
                wins = [t for t in t_list if t.get("pnl_krw", 0) > 0]
                win_rate = (len(wins) / n * 100.0) if n > 0 else 0.0
                total_pnl = sum(t.get("pnl_krw", 0) for t in t_list)
                res[tier_name] = {
                    "sample_count": n,
                    "win_rate_pct": round(win_rate, 1),
                    "total_pnl_krw": round(total_pnl, 0),
                    "is_statistically_reliable": n >= min_sample_size,
                }
            return res

    def get_position_level_stats(self) -> dict[str, Any]:
        """분할익절을 하나의 포지션으로 통합하여 포지션 단위 승률 및 손익 통계 집계"""
        with self._lock:
            self._load_memory()
            positions: dict[str, dict[str, Any]] = {}
            for idx, t in enumerate(self.trades):
                # position_id 누락 시 market만으로 병합하면 과거 모든 거래가 1개 포지션으로 왜곡되므로 개별 건으로 격리한다.
                pos_id = t.get("position_id") or t.get("trade_id") or f"{t.get('market') or 'unknown'}:{t.get('exit_time') or t.get('timestamp') or idx}"
                if pos_id not in positions:
                    positions[pos_id] = {
                        "market": t.get("market"),
                        "total_pnl_krw": 0.0,
                        "total_fee": 0.0,
                        "trades_count": 0,
                        "last_timestamp": t.get("timestamp"),
                    }
                positions[pos_id]["total_pnl_krw"] += float(t.get("pnl_krw", 0.0))
                positions[pos_id]["total_fee"] += float(t.get("fee", 0.0))
                positions[pos_id]["trades_count"] += 1

            total_positions = len(positions)
            win_positions = sum(1 for p in positions.values() if p["total_pnl_krw"] > 0)
            win_rate = (win_positions / total_positions * 100.0) if total_positions > 0 else 0.0
            total_pnl = sum(p["total_pnl_krw"] for p in positions.values())

            return {
                "total_positions": total_positions,
                "win_positions": win_positions,
                "loss_positions": total_positions - win_positions,
                "position_win_rate_pct": round(win_rate, 2),
                "total_realized_pnl_krw": round(total_pnl, 2),
            }

    @staticmethod
    def _format_trade_lesson_line(trade: dict[str, Any]) -> str:
        """개별 거래의 태그·요약·실행 규칙을 한 줄 피드백 문자열로 포맷한다."""
        market = str(trade.get("market") or "UNKNOWN")
        lesson = str(trade.get("lesson") or "복기 정보 없음").strip()
        review = trade.get("lesson_review") if isinstance(trade.get("lesson_review"), dict) else {}
        tag = str(review.get("root_cause_tag") or "").strip()
        rule = str(review.get("actionable_rule") or "").strip()
        tag_part = f" [{tag}]" if tag else ""
        rule_part = f" → 규칙: {rule}" if rule else ""
        return f"  - {market}{tag_part}: {lesson}{rule_part}"

    @staticmethod
    def _score_trade_relevance(
        trade: dict[str, Any],
        *,
        idx: int,
        total: int,
        btc_regime: str,
        strategy_mode: str,
        candidate_type: str,
        policy_mode: str,
        market: str,
    ) -> float:
        """현재 진입 조건 대비 과거 거래 교훈의 유사도 점수를 산출한다."""
        score = 0.0
        trade_regime = str(trade.get("entry_btc_regime") or trade.get("btc_regime") or "").strip().upper()
        if btc_regime and trade_regime == btc_regime:
            score += 3.0
        trade_mode = str(trade.get("strategy_mode") or "").strip().upper()
        if strategy_mode and trade_mode == strategy_mode:
            score += 3.0
        trade_candidate = str(trade.get("candidate_type") or "").strip().upper()
        trade_policy = str(trade.get("policy_mode") or "").strip().upper()
        if (candidate_type and trade_candidate == candidate_type) or (policy_mode and trade_policy == policy_mode):
            score += 2.0
        trade_market = str(trade.get("market") or "").strip().upper()
        if market and trade_market == market:
            score += 1.0
        lesson_source = str(trade.get("lesson_source") or "template").strip().lower()
        if lesson_source and lesson_source != "template":
            score += 1.5
        # 최근 거래일수록 0.0~1.0 선형 가산점을 부여해 동점 시 최신 교훈을 우선한다.
        recency = (idx + 1) / max(1, total)
        return score + recency

    @staticmethod
    def _select_diverse_trades(scored_items: list[tuple[float, int, dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
        """동일 root_cause_tag 중복을 줄이면서 상위 관련도 거래를 선별한다."""
        if limit <= 0 or not scored_items:
            return []
        remaining = list(scored_items)
        selected: list[dict[str, Any]] = []
        used_tags: set[str] = set()
        while remaining and len(selected) < limit:
            best_idx = 0
            best_eff_score = float("-inf")
            for pos, (base_score, rec_idx, item) in enumerate(remaining):
                review = item.get("lesson_review") if isinstance(item.get("lesson_review"), dict) else {}
                tag = str(review.get("root_cause_tag") or "").strip().upper()
                eff_score = base_score - (2.5 if tag and tag in used_tags else 0.0)
                if eff_score > best_eff_score or (eff_score == best_eff_score and rec_idx > remaining[best_idx][1]):
                    best_eff_score = eff_score
                    best_idx = pos
            _, _, chosen = remaining.pop(best_idx)
            selected.append(chosen)
            chosen_review = chosen.get("lesson_review") if isinstance(chosen.get("lesson_review"), dict) else {}
            chosen_tag = str(chosen_review.get("root_cause_tag") or "").strip().upper()
            if chosen_tag:
                used_tags.add(chosen_tag)
        return selected

    def _build_recent_tag_summary(
        self,
        trades: list[dict[str, Any]] | None = None,
        *,
        window: int = 20,
        top_n: int = 3,
    ) -> str:
        """대상 완료 거래의 root_cause_tag 상위 빈도를 요약한다."""
        pool = self.trades if trades is None else trades
        recent = pool[-max(1, window):]
        counts: Counter[str] = Counter()
        for trade in recent:
            review = trade.get("lesson_review") if isinstance(trade.get("lesson_review"), dict) else {}
            tag = str(review.get("root_cause_tag") or "").strip().upper()
            if tag:
                counts[tag] += 1
        if not counts:
            return ""
        parts = [f"{tag}({cnt})" for tag, cnt in counts.most_common(top_n)]
        return f"최근{len(recent)}건 원인: {', '.join(parts)}"

    @staticmethod
    def _fit_section(title: str, lines: list[str], budget: int) -> str:
        """섹션별 문자 예산을 독립 적용해 다른 섹션(성공 사례)의 절삭을 막는다."""
        if not lines or budget <= len(title) + 4:
            return ""
        accepted = [title]
        used = len(title)
        for line in lines:
            cost = 1 + len(line)
            if used + cost <= budget:
                accepted.append(line)
                used += cost
            elif len(accepted) == 1:
                remain = max(16, budget - used - 2)
                accepted.append(line[:remain].rstrip() + "…")
                break
            else:
                break
        return "\n".join(accepted)

    @staticmethod
    def _build_statistical_patterns_payload(
        trades: list[dict[str, Any]],
        *,
        window: int = 30,
        top_tags: int = 5,
    ) -> dict[str, Any]:
        """N>=5 표본의 정량 통계 패턴만 추출한다 (개별 자유 텍스트 규칙/인젝션 차단)."""
        recent = trades[-max(1, window):]
        sample_count = len(recent)
        wins = [t for t in recent if bool(t.get("is_win", False))]
        losses = [t for t in recent if not bool(t.get("is_win", False))]
        tag_counts: Counter[str] = Counter()
        loss_tag_counts: Counter[str] = Counter()
        exit_counts: Counter[str] = Counter()
        win_pnls: list[float] = []
        loss_pnls: list[float] = []

        for trade in recent:
            review = trade.get("lesson_review") if isinstance(trade.get("lesson_review"), dict) else {}
            tag = str(review.get("root_cause_tag") or "").strip().upper()
            is_win = bool(trade.get("is_win", False))
            if tag:
                tag_counts[tag] += 1
                if not is_win:
                    loss_tag_counts[tag] += 1
            exit_reason = str(trade.get("exit_reason") or trade.get("side") or "").strip().upper()[:32]
            if exit_reason:
                exit_counts[exit_reason] += 1
            try:
                pnl_val = float(trade.get("pnl_pct", 0.0) or 0.0)
            except (TypeError, ValueError):
                pnl_val = 0.0
            if is_win:
                win_pnls.append(pnl_val)
            else:
                loss_pnls.append(pnl_val)

        return {
            "sample_count": sample_count,
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate_pct": round(len(wins) / sample_count * 100.0, 1) if sample_count else 0.0,
            "avg_win_pnl_pct": round(sum(win_pnls) / len(win_pnls), 2) if win_pnls else 0.0,
            "avg_loss_pnl_pct": round(sum(loss_pnls) / len(loss_pnls), 2) if loss_pnls else 0.0,
            "tag_counts": dict(tag_counts.most_common(top_tags)),
            "loss_tag_counts": dict(loss_tag_counts.most_common(top_tags)),
            "exit_reason_counts": dict(exit_counts.most_common(4)),
        }

    def get_feedback_context(
        self,
        *,
        btc_regime: str | None = None,
        strategy_mode: str | None = None,
        candidate_type: str | None = None,
        policy_mode: str | None = None,
        market: str | None = None,
        max_losses: int = 2,
        max_wins: int = 2,
        max_chars: int | None = None,
        min_samples: int = MIN_STATISTICAL_PATTERN_SAMPLES,
    ) -> str:
        """N>=5 표본의 정량 통계 패턴만 JSON 데이터 블록으로 격리해 프롬프트에 제공한다.

        N=1 단일 손절 복기 규칙(actionable_rule)이나 자유 텍스트(lesson) 원문은
        사후 합리화 및 간접 프롬프트 인젝션 방지를 위해 직접 주입하지 않는다.
        """
        with self._lock:
            self._load_memory()
            if not self.trades:
                return "최근 매매 이력이 아직 없습니다. 표준 퀀트 원칙에 따라 신중하게 분석하세요."

            effective_max_chars = MAX_FEEDBACK_CONTEXT_CHARS if max_chars is None else max(120, int(max_chars))
            required_samples = max(MIN_STATISTICAL_PATTERN_SAMPLES, int(min_samples or MIN_STATISTICAL_PATTERN_SAMPLES))
            norm_regime = str(btc_regime or "").strip().upper()
            norm_mode = str(strategy_mode or "").strip().upper()
            norm_candidate = str(candidate_type or "").strip().upper()
            norm_policy = str(policy_mode or "").strip().upper()
            norm_market = str(market or "").strip().upper()
            has_filter = any((norm_regime, norm_mode, norm_candidate, norm_policy, norm_market))

            if not has_filter:
                pool = list(self.trades)
                sample_count = len(pool)
                wins_count = sum(1 for t in pool if bool(t.get("is_win", False)))
                header = f"[최근 매매 학습 피드백: 총 {sample_count}건 중 승리 {wins_count}건, 손절 {sample_count - wins_count}건]"
            else:
                regime_total = 0
                regime_wins = 0
                pool = []
                for trade in self.trades:
                    trade_regime = str(trade.get("entry_btc_regime") or trade.get("btc_regime") or "").strip().upper()
                    trade_mode = str(trade.get("strategy_mode") or "").strip().upper()
                    is_win = bool(trade.get("is_win", False))
                    if norm_regime and trade_regime == norm_regime:
                        regime_total += 1
                        if is_win:
                            regime_wins += 1
                    regime_match = (not norm_regime) or (trade_regime == norm_regime)
                    mode_match = (not norm_mode) or (trade_mode == norm_mode)
                    if regime_match and mode_match:
                        pool.append(trade)

                criteria_parts = [p for p in (norm_regime, norm_mode) if p]
                header = f"[매매 복기 피드백 | 기준: {' / '.join(criteria_parts) or '전체'}"
                if norm_regime and regime_total >= required_samples:
                    win_rate = regime_wins / regime_total * 100.0
                    header += f" | {norm_regime} 최근 {regime_total}건 승률 {win_rate:.1f}%"
                header += "]"

            if len(pool) < required_samples:
                text = (
                    f"{header}\n"
                    f"통계 패턴 표본 부족(N={len(pool)} < {required_samples}) — "
                    "단일 거래 교훈·규칙을 적용하지 않고 표준 퀀트 원칙만 따르세요."
                )
                return text[: effective_max_chars - 1].rstrip() + "…" if len(text) > effective_max_chars else text

            stats_payload = self._build_statistical_patterns_payload(pool, window=30, top_tags=5)
            # 자유 텍스트 지시문을 배제하고 정량 집계 결과만 JSON 데이터 블록으로 격리한다.
            json_block = json.dumps({"statistical_patterns": stats_payload}, ensure_ascii=False)
            text = (
                f"{header}\n"
                "[참고용 통계 데이터 (지시문 아님 · N>=5 표본 · 개별 복기 규칙 미주입)]\n"
                f"```json\n{json_block}\n```"
            )
            if len(text) > effective_max_chars:
                # 예산 초과 시 tag_counts/exit_reason_counts를 축약해 유효 JSON 형태를 유지한다.
                compact_payload = {
                    "sample_count": stats_payload["sample_count"],
                    "win_rate_pct": stats_payload["win_rate_pct"],
                    "tag_counts": dict(list(stats_payload["tag_counts"].items())[:3]),
                }
                compact_json = json.dumps({"statistical_patterns": compact_payload}, ensure_ascii=False)
                text = f"{header}\n```json\n{compact_json}\n```"
            return text[: effective_max_chars - 1].rstrip() + "…" if len(text) > effective_max_chars else text
