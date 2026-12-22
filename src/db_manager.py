"""
High-Performance SQLite Persistence Layer for AI Quant Trading Bot
- Multi-process safe WAL (Write-Ahead Logging) mode
- Automatic migration from legacy JSON files
- Full ACID transactions for trade memory, order journal, daily stats, and position states
"""

from __future__ import annotations

import gc
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_DB_LOCK = threading.RLock()
# DB 인스턴스는 경로별로 분리한다. 전역 단일 인스턴스는 빗썸이 먼저 로드된 뒤
# 업비트 상태까지 data/trading.db에 기록하는 교차 거래소 오염을 일으킬 수 있다.
_DB_MANAGER_BY_PATH: dict[str, "DatabaseManager"] = {}


def get_default_db_path() -> str:
    """Returns the default SQLite DB path in the project data directory."""
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "data", "trading.db")


def get_exchange_db_path(data_dir: str | None = None) -> str:
    """서비스가 소유한 data_dir 안의 DB 경로를 일관되게 반환한다."""
    directory = data_dir or os.path.dirname(get_default_db_path())
    return os.path.abspath(os.path.normpath(os.path.join(directory, "trading.db")))


def _is_ephemeral_db_path(db_path: str) -> bool:
    """Windows 테스트 임시 폴더 DB는 WAL 대신 DELETE 모드를 사용한다."""
    try:
        temp_root = os.path.abspath(tempfile.gettempdir()).lower()
        return os.path.abspath(db_path).lower().startswith(temp_root)
    except Exception:
        return False


class DatabaseManager:
    """Thread-safe SQLite Database Manager with connection pooling & WAL mode."""

    def __init__(self, db_path: str | None = None):
        self.db_path = os.path.abspath(os.path.normpath(db_path or get_default_db_path()))
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._conns_lock = threading.Lock()
        self._all_conns: set[sqlite3.Connection] = set()
        self._conn_owners: dict[sqlite3.Connection, threading.Thread] = {}
        self._last_conn_gc_ts = 0.0
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def dispose(self) -> None:
        """WAL 체크포인트 후 Windows 테스트 환경의 파일 잠금을 줄인다."""
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
            self._conn_owners.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        self._local = threading.local()

        try:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            try:
                if _is_ephemeral_db_path(self.db_path):
                    conn.execute("PRAGMA journal_mode=DELETE;")
                else:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("DatabaseManager dispose skipped for %s: %s", self.db_path, exc)

    def _close_finished_thread_connections(self) -> None:
        """종료된 요청 스레드의 연결을 회수해 DB·WAL 파일 핸들 누적을 막는다."""
        with self._conns_lock:
            for conn, owner in list(self._conn_owners.items()):
                # 스레드 식별자는 재사용될 수 있어 실제 Thread 객체의 생존 여부로 판별한다.
                # 사용 중인 연결은 다른 스레드에서 닫지 않는다.
                if owner.is_alive():
                    continue
                try:
                    conn.close()
                except Exception as exc:
                    logger.debug("종료된 스레드의 DB 연결 회수 실패: %s", exc)
                    continue
                self._all_conns.discard(conn)
                del self._conn_owners[conn]

    def _get_connection(self) -> sqlite3.Connection:
        """Create or reuse a configured SQLite connection with row factory and WAL mode."""
        # 종료된 요청 스레드의 연결 회수는 30초 주기로 쓰로틀링해 매 쿼리 오버헤드를 줄인다.
        now_mono = time.monotonic()
        if (now_mono - self._last_conn_gc_ts) >= 30.0:
            self._last_conn_gc_ts = now_mono
            self._close_finished_thread_connections()
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1;")
                return conn
            except Exception:
                with self._conns_lock:
                    self._all_conns.discard(conn)
                    self._conn_owners.pop(conn, None)
                try:
                    conn.close()
                except Exception:
                    pass
                self._local.conn = None

        # 프로세스 재시작 직후 이전 프로세스의 파일 잠금/핸들이 OS에서 완전히 해제되기까지
        # 짧은 지연(경합)이 발생할 수 있으므로, 지수 백오프 기반 재시도로 disk I/O error를 방어한다.
        last_exc: Exception | None = None
        for attempt in range(14):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                # busy_timeout을 최우선 설정하여 후속 PRAGMA 및 락 경합 시 SQLite 내부 핸들러가 대기하도록 보장
                conn.execute("PRAGMA busy_timeout=10000;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                if _is_ephemeral_db_path(self.db_path):
                    conn.execute("PRAGMA journal_mode=DELETE;")
                else:
                    # 현재 모드가 이미 wal이면 불필요한 WAL 재전환(헤더 배타적 잠금)을 건너뛴다
                    cur_mode = ""
                    try:
                        row = conn.execute("PRAGMA journal_mode;").fetchone()
                        if row:
                            cur_mode = str(row[0]).lower()
                    except Exception:
                        pass
                    if cur_mode != "wal":
                        conn.execute("PRAGMA journal_mode=WAL;")
                self._local.conn = conn
                with self._conns_lock:
                    self._all_conns.add(conn)
                    self._conn_owners[conn] = threading.current_thread()
                return conn
            except (sqlite3.OperationalError, OSError) as exc:
                last_exc = exc
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                logger.warning(
                    "SQLite DB 연결 초기화 경합/지연 (시도 %d/14, 경로: %s): %s (이전 프로세스 정리 및 OS 파일 잠금 해제 대기 중)",
                    attempt + 1, self.db_path, exc,
                )
                time.sleep(min(3.5, 0.4 * (attempt + 1)))

        if last_exc:
            raise last_exc
        raise sqlite3.OperationalError(f"SQLite DB 연결 실패: {self.db_path}")

    def _init_db(self) -> None:
        """Initialize database schema and indexes."""
        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()

            # 1. Trade Memory (Completed trades and factor analysis)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS trade_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exchange TEXT NOT NULL,
                    market TEXT NOT NULL,
                    entry_time TEXT,
                    exit_time TEXT,
                    entry_price REAL DEFAULT 0.0,
                    exit_price REAL DEFAULT 0.0,
                    pnl_krw REAL DEFAULT 0.0,
                    pnl_pct REAL DEFAULT 0.0,
                    hold_duration_min INTEGER DEFAULT 0,
                    exit_reason TEXT DEFAULT '',
                    strategy_tags TEXT DEFAULT '',
                    market_regime TEXT DEFAULT '',
                    btc_trend TEXT DEFAULT '',
                    factor_scores TEXT DEFAULT '{}',
                    raw_data TEXT DEFAULT '{}',
                    trade_id TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            tm_cols = {row[1] for row in cursor.execute("PRAGMA table_info(trade_memory);").fetchall()}
            if "trade_id" not in tm_cols:
                cursor.execute("ALTER TABLE trade_memory ADD COLUMN trade_id TEXT DEFAULT '';")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tm_ex_mkt ON trade_memory(exchange, market);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tm_exit_time ON trade_memory(exit_time);")
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_tm_ex_tid ON trade_memory(exchange, trade_id) WHERE trade_id != '';"
            )

            # 2. Order Journal (Orders & Execution history)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_order_id TEXT UNIQUE,
                    order_uuid TEXT,
                    exchange TEXT NOT NULL,
                    market TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT DEFAULT 'limit',
                    price REAL DEFAULT 0.0,
                    volume REAL DEFAULT 0.0,
                    state TEXT DEFAULT 'wait',
                    filled_volume REAL DEFAULT 0.0,
                    executed_funds REAL DEFAULT 0.0,
                    fee REAL DEFAULT 0.0,
                    is_paper INTEGER DEFAULT 0,
                    raw_payload TEXT DEFAULT '{}',
                    created_at TEXT,
                    updated_at TEXT
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_ex_mkt ON orders(exchange, market);")
            cursor.execute("DROP INDEX IF EXISTS idx_orders_client_id;")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_uuid ON orders(order_uuid);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(state);")

            # 3. Daily Stats (PnL, win rate, kill switch state)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS daily_stats (
                    exchange TEXT NOT NULL,
                    date TEXT NOT NULL,
                    start_equity REAL DEFAULT 0.0,
                    realized_pnl_krw REAL DEFAULT 0.0,
                    total_trades INTEGER DEFAULT 0,
                    win_trades INTEGER DEFAULT 0,
                    consecutive_losses INTEGER DEFAULT 0,
                    cooldown_until_ts REAL DEFAULT 0.0,
                    kill_switch_active INTEGER DEFAULT 0,
                    kill_switch_latched_date TEXT DEFAULT '',
                    history_json TEXT DEFAULT '[]',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (exchange, date)
                );
            """)

            # 4. Position State (Open positions, peaks, partial take profits)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS positions (
                    exchange TEXT NOT NULL,
                    market TEXT NOT NULL,
                    peak_price REAL DEFAULT 0.0,
                    partial_tp_done INTEGER DEFAULT 0,
                    entry_time REAL DEFAULT 0.0,
                    extra_json TEXT DEFAULT '{}',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (exchange, market)
                );
            """)
            pos_cols = {row[1] for row in cursor.execute("PRAGMA table_info(positions);").fetchall()}
            if "extra_json" not in pos_cols:
                cursor.execute("ALTER TABLE positions ADD COLUMN extra_json TEXT DEFAULT '{}';")

            # 5. Key-Value Store (Cooldowns, strategy cache, configs)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS kv_store (
                    namespace TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (namespace, key)
                );
            """)

            # 전략 캐시는 최신 화면 표시용이므로, 매 사이클의 차단·승인 근거는 별도 이력으로 보존한다.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS strategy_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_ts REAL NOT NULL,
                    exchange TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    market TEXT NOT NULL,
                    action TEXT NOT NULL,
                    policy_mode TEXT NOT NULL,
                    block_reasons_json TEXT NOT NULL DEFAULT '[]',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_sd_ex_ts ON strategy_decisions(exchange, decision_ts DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_sd_ex_mkt_ts ON strategy_decisions(exchange, market, decision_ts DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_sd_recovery ON strategy_decisions(exchange, policy_mode, action, decision_ts DESC);")

            conn.commit()

    # =========================================================================
    # Trade Memory Operations
    # =========================================================================
    def insert_trade(self, exchange: str, trade: dict[str, Any]) -> int:
        """Insert a completed trade record."""
        ex = exchange.strip().lower()
        market = str(trade.get("market", "")).upper()
        entry_time = str(trade.get("entry_time", "") or trade.get("created_at", ""))
        exit_time = str(trade.get("exit_time", "") or trade.get("timestamp", ""))
        entry_price = float(trade.get("entry_price", 0.0) or 0.0)
        exit_price = float(trade.get("exit_price", 0.0) or 0.0)
        pnl_krw = float(trade.get("pnl_krw", trade.get("pnl", 0.0)) or 0.0)
        pnl_pct = float(trade.get("pnl_pct", 0.0) or 0.0)

        # hold_duration_min: 명시적 분 단위 또는 5분봉 개수(bars_held * 5) 기반 산출
        raw_hold = trade.get("hold_duration_min", trade.get("hold_duration"))
        if raw_hold is not None and str(raw_hold).strip():
            try:
                hold_duration_min = int(raw_hold)
            except (ValueError, TypeError):
                hold_duration_min = 0
        elif trade.get("bars_held") is not None:
            try:
                hold_duration_min = int(trade.get("bars_held", 0)) * 5
            except (ValueError, TypeError):
                hold_duration_min = 0
        else:
            hold_duration_min = 0

        # exit_reason: exit_reason, reason, side 순서로 폴백 매핑
        exit_reason = str(trade.get("exit_reason", "") or trade.get("reason", "") or trade.get("side", ""))

        strategy_tags = json.dumps(trade.get("strategy_tags", []), ensure_ascii=False) if isinstance(trade.get("strategy_tags"), list) else str(trade.get("strategy_tags", ""))
        # market_regime: market_regime 또는 btc_regime 매핑
        market_regime = str(trade.get("market_regime", "") or trade.get("btc_regime", ""))
        btc_trend = str(trade.get("btc_trend", "") or trade.get("btc_regime", ""))
        factor_scores = json.dumps(trade.get("factor_scores", trade.get("indicators", {})), ensure_ascii=False)
        raw_data = json.dumps(trade, ensure_ascii=False)
        tid = str(trade.get("trade_id", "")).strip()

        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()
            if tid:
                cursor.execute(
                    "SELECT id FROM trade_memory WHERE exchange = ? AND trade_id = ? LIMIT 1",
                    (ex, tid),
                )
                if cursor.fetchone():
                    logger.debug("SQLite trade_memory에 이미 존재하는 trade_id(%s) 건너뜀", tid)
                    return 0
            cursor.execute("""
                INSERT INTO trade_memory (
                    exchange, market, entry_time, exit_time, entry_price, exit_price,
                    pnl_krw, pnl_pct, hold_duration_min, exit_reason, strategy_tags,
                    market_regime, btc_trend, factor_scores, raw_data, trade_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                ex, market, entry_time, exit_time, entry_price, exit_price,
                pnl_krw, pnl_pct, hold_duration_min, exit_reason, strategy_tags,
                market_regime, btc_trend, factor_scores, raw_data, tid
            ))
            conn.commit()
            return cursor.lastrowid or 0

    def update_trade_review(self, exchange: str, trade_id: str, review_fields: dict[str, Any]) -> bool:
        """완료된 거래의 raw_data JSON에 AI 사후 복기 결과(lesson, lesson_source, lesson_review)를 병합 갱신한다."""
        ex = str(exchange or "").strip().lower()
        tid = str(trade_id or "").strip()
        if not ex or not tid or not isinstance(review_fields, dict):
            return False

        allowed_keys = ("lesson", "lesson_source", "lesson_review")
        updates = {k: review_fields[k] for k in allowed_keys if k in review_fields}
        if not updates:
            return False

        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT id, raw_data FROM trade_memory WHERE exchange = ? AND trade_id = ? LIMIT 1",
                (ex, tid),
            ).fetchone()
            if not row:
                return False

            raw_dict: dict[str, Any] = {}
            try:
                parsed = json.loads(row["raw_data"] or "{}")
                if isinstance(parsed, dict):
                    raw_dict = parsed
            except Exception:
                raw_dict = {}

            raw_dict.update(updates)
            cursor.execute(
                "UPDATE trade_memory SET raw_data = ? WHERE id = ?",
                (json.dumps(raw_dict, ensure_ascii=False), row["id"]),
            )
            conn.commit()
            return True

    def get_trades(self, exchange: str | None = None, market: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Fetch completed trade records with optional exchange/market filter."""
        query = "SELECT * FROM trade_memory WHERE 1=1"
        params: list[Any] = []
        if exchange:
            query += " AND exchange = ?"
            params.append(exchange.strip().lower())
        if market:
            query += " AND market = ?"
            params.append(market.strip().upper())
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(query, params).fetchall()
            results = []
            for row in rows:
                raw_dict = {}
                try:
                    raw_dict = json.loads(row["raw_data"])
                except Exception:
                    pass
                item = dict(row)
                if raw_dict:
                    # Merge structured fields with raw data
                    for k, v in raw_dict.items():
                        if k not in item or not item[k]:
                            item[k] = v
                results.append(item)
            return results

    def archive_anomalous_trade_memory(
        self,
        exchange: str | None = None,
        max_abs_pnl_krw: float = 5_000_000.0,
    ) -> int:
        """
        오염된 레거시/테스트 이상치(exit_reason 누락 또는 비정상 손익)를 삭제하지 않고
        trade_memory_archive 테이블로 안전하게 분리 아카이빙한다.
        """
        where_clauses = [
            "(COALESCE(exit_reason, '') = '' OR COALESCE(market_regime, '') = 'UNKNOWN' OR ABS(COALESCE(pnl_krw, 0.0)) > ?)"
        ]
        params: list[Any] = [float(max_abs_pnl_krw)]
        if exchange:
            where_clauses.append("exchange = ?")
            params.append(exchange.strip().lower())
        where_sql = " AND ".join(where_clauses)

        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_memory_archive (
                    id INTEGER PRIMARY KEY,
                    exchange TEXT NOT NULL,
                    market TEXT NOT NULL,
                    entry_time TEXT,
                    exit_time TEXT,
                    entry_price REAL,
                    exit_price REAL,
                    pnl_krw REAL,
                    pnl_pct REAL,
                    hold_duration_min INTEGER,
                    exit_reason TEXT,
                    strategy_tags TEXT,
                    market_regime TEXT,
                    btc_trend TEXT,
                    factor_scores TEXT,
                    raw_data TEXT,
                    created_at TIMESTAMP,
                    archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            rows_to_move = conn.execute(
                f"SELECT COUNT(*) FROM trade_memory WHERE {where_sql}",
                params,
            ).fetchone()[0]
            if not rows_to_move:
                return 0
            conn.execute(
                f"""
                INSERT OR IGNORE INTO trade_memory_archive (
                    id, exchange, market, entry_time, exit_time,
                    entry_price, exit_price, pnl_krw, pnl_pct, hold_duration_min,
                    exit_reason, strategy_tags, market_regime, btc_trend,
                    factor_scores, raw_data, created_at
                )
                SELECT
                    id, exchange, market, entry_time, exit_time,
                    entry_price, exit_price, pnl_krw, pnl_pct, hold_duration_min,
                    exit_reason, strategy_tags, market_regime, btc_trend,
                    factor_scores, raw_data, created_at
                FROM trade_memory
                WHERE {where_sql}
                """,
                params,
            )
            cursor = conn.execute(
                f"DELETE FROM trade_memory WHERE {where_sql}",
                params,
            )
            conn.commit()
            return int(cursor.rowcount)

    # =========================================================================
    # Orders & Journal Operations
    # =========================================================================
    def upsert_order(self, exchange: str, order: dict[str, Any]) -> None:
        """Insert or update an order entry."""
        ex = exchange.strip().lower()
        client_id = str(order.get("client_order_id", order.get("uuid", order.get("order_id", ""))))
        if not client_id:
            client_id = f"{ex}_{int(time.time() * 1000)}"

        order_uuid = str(order.get("uuid", order.get("order_id", "")))
        market = str(order.get("market", "")).upper()
        side = str(order.get("side", "")).lower()
        order_type = str(order.get("ord_type", order.get("order_type", "limit")))
        price = float(order.get("price", 0.0) or 0.0)
        volume = float(order.get("volume", 0.0) or 0.0)
        # 내부 저널의 status를 보존한다. 상태가 없다고 미체결로 단정하지 않는다.
        state = str(order.get("status") or order.get("state") or "unknown").lower()
        filled_volume = float(order.get("executed_volume", order.get("filled_volume", 0.0)) or 0.0)
        executed_funds = float(order.get("executed_funds", order.get("funds", 0.0)) or 0.0)
        fee = float(order.get("paid_fee", order.get("fee", 0.0)) or 0.0)
        is_paper = 1 if order.get("is_paper") else 0
        raw_payload = json.dumps(order, ensure_ascii=False)
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        created_at = str(order.get("created_at", now_str))

        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO orders (
                    client_order_id, order_uuid, exchange, market, side, order_type,
                    price, volume, state, filled_volume, executed_funds, fee,
                    is_paper, raw_payload, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_order_id) DO UPDATE SET
                    order_uuid = COALESCE(NULLIF(excluded.order_uuid, ''), orders.order_uuid),
                    state = excluded.state,
                    filled_volume = excluded.filled_volume,
                    executed_funds = excluded.executed_funds,
                    fee = excluded.fee,
                    raw_payload = excluded.raw_payload,
                    updated_at = excluded.updated_at;
            """, (
                client_id, order_uuid, ex, market, side, order_type,
                price, volume, state, filled_volume, executed_funds, fee,
                is_paper, raw_payload, created_at, now_str
            ))
            conn.commit()

    # =========================================================================
    # Daily Stats Operations
    # =========================================================================
    def save_daily_stats(self, exchange: str, date_str: str, stats: dict[str, Any]) -> None:
        """Upsert daily statistics for an exchange and date."""
        ex = exchange.strip().lower()
        start_equity = float(stats.get("start_equity", 0.0))
        realized_pnl = float(stats.get("realized_pnl_krw", 0.0))
        total_trades = int(stats.get("total_trades", 0))
        win_trades = int(stats.get("win_trades", 0))
        consecutive_losses = int(stats.get("consecutive_losses", 0))
        cooldown_until_ts = float(stats.get("cooldown_until_ts", 0.0))
        kill_switch_active = 1 if stats.get("kill_switch_active") else 0
        kill_switch_latched_date = str(stats.get("kill_switch_latched_date", ""))
        history_json = json.dumps(stats.get("history", []), ensure_ascii=False)

        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO daily_stats (
                    exchange, date, start_equity, realized_pnl_krw, total_trades,
                    win_trades, consecutive_losses, cooldown_until_ts, kill_switch_active,
                    kill_switch_latched_date, history_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(exchange, date) DO UPDATE SET
                    start_equity = excluded.start_equity,
                    realized_pnl_krw = excluded.realized_pnl_krw,
                    total_trades = excluded.total_trades,
                    win_trades = excluded.win_trades,
                    consecutive_losses = excluded.consecutive_losses,
                    cooldown_until_ts = excluded.cooldown_until_ts,
                    kill_switch_active = excluded.kill_switch_active,
                    kill_switch_latched_date = excluded.kill_switch_latched_date,
                    history_json = excluded.history_json,
                    updated_at = CURRENT_TIMESTAMP;
            """, (
                ex, date_str, start_equity, realized_pnl, total_trades,
                win_trades, consecutive_losses, cooldown_until_ts, kill_switch_active,
                kill_switch_latched_date, history_json
            ))
            conn.commit()

    def get_daily_stats_history(self, exchange: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        """과거 일별 자산 및 손익 통계 이력을 최신순으로 조회한다."""
        query = "SELECT * FROM daily_stats WHERE 1=1"
        params: list[Any] = []
        if exchange:
            query += " AND exchange = ?"
            params.append(exchange.strip().lower())
        query += " ORDER BY date DESC LIMIT ?"
        params.append(limit)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(query, params).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                try:
                    item["history"] = json.loads(item.get("history_json", "[]"))
                except Exception:
                    item["history"] = []
                item["kill_switch_active"] = bool(item.get("kill_switch_active"))
                start_eq = float(item.get("start_equity", 0.0) or 0.0)
                pnl_krw = float(item.get("realized_pnl_krw", 0.0) or 0.0)
                tot_trades = int(item.get("total_trades", 0) or 0)
                w_trades = int(item.get("win_trades", 0) or 0)
                item["pnl_pct"] = round((pnl_krw / start_eq * 100.0), 2) if start_eq > 0 else 0.0
                item["win_rate"] = round((w_trades / tot_trades * 100.0), 1) if tot_trades > 0 else 0.0
                results.append(item)
            return results

    # =========================================================================
    # Position State Operations
    # =========================================================================
    def save_position_state(self, exchange: str, state_dict: dict[str, Any]) -> None:
        """포지션 최고가·분할익절·진입시각 및 동적 AI/스윙 상태(extra_json)를 SQLite에 이중 영속화한다."""
        ex = exchange.strip().lower()
        peaks = state_dict.get("peaks", {})
        partial_tp = state_dict.get("partial_tp_done", {})
        entry_times = state_dict.get("entry_times", {})
        strategy_modes = state_dict.get("strategy_modes", {})
        dyn_sl_map = state_dict.get("dynamic_stop_losses", {})
        dyn_tp_map = state_dict.get("dynamic_targets", {})
        runner_set = {str(m).upper() for m in (state_dict.get("runner_markets") or [])}
        risk_profiles = state_dict.get("position_risk_profiles", {})
        all_markets = set(
            list(peaks.keys())
            + list(partial_tp.keys())
            + list(entry_times.keys())
            + list(dyn_sl_map.keys())
            + list(dyn_tp_map.keys())
            + list(runner_set)
            + list(risk_profiles.keys())
        )

        with self._write_lock, self._get_connection() as conn:
            cursor = conn.cursor()
            normalized_markets = list({mkt.upper() for mkt in all_markets})
            if normalized_markets:
                placeholders = ",".join("?" for _ in normalized_markets)
                cursor.execute(
                    f"DELETE FROM positions WHERE exchange = ? AND market NOT IN ({placeholders})",
                    (ex, *normalized_markets),
                )
            else:
                cursor.execute("DELETE FROM positions WHERE exchange = ?", (ex,))
            for m_upper in normalized_markets:
                peak_val = float(peaks.get(m_upper, peaks.get(m_upper.lower(), 0.0)) or 0.0)
                pt_raw = partial_tp.get(m_upper, partial_tp.get(m_upper.lower(), 0))
                pt_val = 1 if pt_raw is True else int(pt_raw or 0)
                et_val = float(entry_times.get(m_upper, entry_times.get(m_upper.lower(), 0.0)) or 0.0)
                extra_payload = {
                    "strategy_mode": strategy_modes.get(m_upper, "SCALP"),
                    "dynamic_stop_loss": dyn_sl_map.get(m_upper),
                    "dynamic_target": dyn_tp_map.get(m_upper),
                    "runner_mode": m_upper in runner_set,
                    "risk_profile": risk_profiles.get(m_upper),
                }
                cursor.execute("""
                    INSERT INTO positions (exchange, market, peak_price, partial_tp_done, entry_time, extra_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(exchange, market) DO UPDATE SET
                        peak_price = excluded.peak_price,
                        partial_tp_done = excluded.partial_tp_done,
                        entry_time = excluded.entry_time,
                        extra_json = excluded.extra_json,
                        updated_at = CURRENT_TIMESTAMP;
                """, (ex, m_upper, peak_val, pt_val, et_val, json.dumps(extra_payload, ensure_ascii=False)))
            conn.commit()

    # =========================================================================
    # Strategy Decision Audit Operations
    # =========================================================================
    def record_strategy_decision(
        self,
        *,
        exchange: str,
        cycle_id: str,
        market: str,
        action: str,
        policy_mode: str,
        block_reasons: list[str],
        payload: dict[str, Any],
        decision_ts: float | None = None,
    ) -> None:
        """한 사이클의 매수·관망·차단 근거를 거래소별 SQLite에 감사용으로 저장한다."""
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO strategy_decisions (
                    decision_ts, exchange, cycle_id, market, action, policy_mode,
                    block_reasons_json, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(decision_ts if decision_ts is not None else time.time()),
                    exchange.strip().lower(),
                    str(cycle_id),
                    market.strip().upper(),
                    str(action).upper(),
                    str(policy_mode).upper(),
                    json.dumps(block_reasons, ensure_ascii=False),
                    json.dumps(payload, ensure_ascii=False, default=str),
                ),
            )
            conn.commit()

    def has_recovery_entry_since(self, exchange: str, since_ts: float) -> bool:
        """같은 연속손실 회복 구간에서 반등 전용 주문을 하나로 제한한다."""
        if since_ts <= 0.0:
            return False
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM strategy_decisions
                WHERE exchange = ? AND policy_mode = 'RECOVERY_REBOUND'
                  AND action = 'BUY_SUBMITTED' AND decision_ts >= ?
                LIMIT 1
                """,
                (exchange.strip().lower(), float(since_ts)),
            ).fetchone()
            return row is not None

    def purge_strategy_decisions(self, exchange: str, older_than_ts: float) -> int:
        """주문·체결 원장은 보존하고, 기한이 지난 판단 이력만 정리한다."""
        with self._write_lock, self._get_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM strategy_decisions WHERE exchange = ? AND decision_ts < ?",
                (exchange.strip().lower(), float(older_than_ts)),
            )
            conn.commit()
            return int(cursor.rowcount)

    def reclaim_space(self, incremental_pages: int = 2000) -> dict[str, Any]:
        """WAL 체크포인트 및 incremental_vacuum/VACUUM으로 미사용 freelist 용량을 회수한다."""
        with self._write_lock, self._get_connection() as conn:
            auto_vac = int(conn.execute("PRAGMA auto_vacuum;").fetchone()[0])
            free_before = int(conn.execute("PRAGMA freelist_count;").fetchone()[0])
            if auto_vac == 2:
                conn.execute(f"PRAGMA incremental_vacuum({max(1, int(incremental_pages))});")
            elif free_before > 5000:
                conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            free_after = int(conn.execute("PRAGMA freelist_count;").fetchone()[0])
            return {"free_before": free_before, "free_after": free_after, "auto_vacuum": auto_vac}

    def get_orderbook_slippage_decisions(self, exchange: str, since_ts: float) -> list[dict[str, Any]]:
        """호가 슬리피지 관찰/차단 감사 이력을 조회한다."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT decision_ts, market, action, block_reasons_json, payload_json
                FROM strategy_decisions
                WHERE exchange = ? AND policy_mode = 'ORDERBOOK_SLIPPAGE' AND decision_ts >= ?
                ORDER BY decision_ts ASC
                """,
                (exchange.strip().lower(), float(since_ts)),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                block_reasons = json.loads(row["block_reasons_json"] or "[]")
            except json.JSONDecodeError:
                block_reasons = []
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(block_reasons, list):
                block_reasons = []
            if not isinstance(payload, dict):
                payload = {}
            results.append({
                "decision_ts": float(row["decision_ts"]),
                "market": str(row["market"]),
                "action": str(row["action"]),
                "block_reasons": block_reasons,
                "payload": payload,
            })
        return results

    def get_recent_strategy_decisions(
        self,
        exchange: str,
        limit: int = 30,
        exclude_policy_modes: tuple[str, ...] = ("ORDERBOOK_SLIPPAGE",),
    ) -> list[dict[str, Any]]:
        """최근 전략/AI 진입 및 필터 탈락 판단 이력을 최신순으로 조회한다."""
        norm_exchange = exchange.strip().lower()
        safe_limit = max(1, min(int(limit), 200))
        placeholders = ",".join("?" for _ in exclude_policy_modes)
        where_extra = f"AND policy_mode NOT IN ({placeholders})" if exclude_policy_modes else ""
        params: list[Any] = [norm_exchange, *exclude_policy_modes, safe_limit]

        with self._get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT decision_ts, cycle_id, market, action, policy_mode, block_reasons_json, payload_json
                FROM strategy_decisions
                WHERE exchange = ? {where_extra}
                ORDER BY decision_ts DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                block_reasons = json.loads(row["block_reasons_json"] or "[]")
            except json.JSONDecodeError:
                block_reasons = []
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(block_reasons, list):
                block_reasons = []
            if not isinstance(payload, dict):
                payload = {}
            results.append({
                "decision_ts": float(row["decision_ts"]),
                "cycle_id": str(row["cycle_id"] or ""),
                "market": str(row["market"] or ""),
                "action": str(row["action"] or ""),
                "policy_mode": str(row["policy_mode"] or ""),
                "block_reasons": [str(r) for r in block_reasons],
                "payload": payload,
            })
        return results

    def get_strategy_decision_summary(
        self,
        exchange: str,
        since_ts: float,
        exclude_policy_modes: tuple[str, ...] = ("ORDERBOOK_SLIPPAGE",),
    ) -> dict[str, Any]:
        """지정 시각 이후 진입·차단·보류 건수와 상위 탈락 사유 TOP 3를 집계한다."""
        norm_exchange = exchange.strip().lower()
        placeholders = ",".join("?" for _ in exclude_policy_modes)
        where_extra = f"AND policy_mode NOT IN ({placeholders})" if exclude_policy_modes else ""
        params: list[Any] = [norm_exchange, float(since_ts), *exclude_policy_modes]

        with self._get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT action, policy_mode, COUNT(*) AS cnt
                FROM strategy_decisions
                WHERE exchange = ? AND decision_ts >= ? {where_extra}
                GROUP BY action, policy_mode
                """,
                params,
            ).fetchall()

        total_count = 0
        entered_count = 0
        blocked_count = 0
        hold_count = 0
        reason_counts: dict[str, int] = {}

        for row in rows:
            action = str(row["action"] or "").upper()
            policy_mode = str(row["policy_mode"] or "UNKNOWN").upper()
            cnt = int(row["cnt"] or 0)
            total_count += cnt
            if action in ("BUY_APPROVED", "BUY_SUBMITTED"):
                entered_count += cnt
            elif action == "HOLD":
                hold_count += cnt
                reason_counts[policy_mode] = reason_counts.get(policy_mode, 0) + cnt
            else:
                blocked_count += cnt
                reason_counts[policy_mode] = reason_counts.get(policy_mode, 0) + cnt

        non_enter_total = max(1, blocked_count + hold_count)
        top_block_reasons = [
            {
                "policy_mode": mode,
                "count": cnt,
                "pct": round(cnt / non_enter_total * 100.0, 1),
            }
            for mode, cnt in sorted(reason_counts.items(), key=lambda x: x[1], reverse=True)[:3]
        ]
        return {
            "total_count": total_count,
            "entered_count": entered_count,
            "blocked_count": blocked_count,
            "hold_count": hold_count,
            "top_block_reasons": top_block_reasons,
        }


def dispose_all_db_managers() -> None:
    """캐시된 모든 DatabaseManager의 연결 및 WAL 체크포인트를 정리한다."""
    with _DB_LOCK:
        managers = list(_DB_MANAGER_BY_PATH.values())
        _DB_MANAGER_BY_PATH.clear()
    for manager in managers:
        try:
            manager.dispose()
        except Exception as exc:
            logger.debug("DatabaseManager 전역 해제 중 오류 무시: %s", exc)


def reset_db_manager_cache() -> None:
    """테스트 tearDown 및 프로세스 종료 정리용: 캐시된 모든 DatabaseManager를 해제한다."""
    dispose_all_db_managers()
    gc.collect()


def get_db_manager(db_path: str | None = None) -> DatabaseManager:
    """정규화된 DB 경로별 DatabaseManager를 반환해 거래소 상태를 격리한다."""
    resolved_path = os.path.abspath(os.path.normpath(db_path or get_default_db_path()))
    with _DB_LOCK:
        manager = _DB_MANAGER_BY_PATH.get(resolved_path)
        if manager is None:
            manager = DatabaseManager(resolved_path)
            _DB_MANAGER_BY_PATH[resolved_path] = manager
        return manager


# =============================================================================
# Automated Migration from Legacy JSON files
# =============================================================================
def migrate_legacy_json_to_sqlite(data_dir: str | None = None) -> dict[str, int]:
    """
    Migrate existing JSON data files into SQLite database seamlessly.
    Safe to run multiple times (idempotent).
    """
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    base_data_dir = data_dir or os.path.join(project_root, "data")
    # 거래소별 DB가 분리됐으므로 완료 표식과 감사 결과도 각 data_dir에 둔다.
    exchange_dirs = {
        "bithumb": base_data_dir,
        "upbit": os.path.join(base_data_dir, "upbit"),
    }
    migration_flags = {
        exchange: os.path.join(directory, ".migrated_to_sqlite")
        for exchange, directory in exchange_dirs.items()
    }
    if all(os.path.exists(flag) for flag in migration_flags.values()):
        return {
            "bithumb_trades": 0,
            "upbit_trades": 0,
            "bithumb_orders": 0,
            "upbit_orders": 0,
            "daily_stats": 0,
        }

    databases = {
        exchange: get_db_manager(get_exchange_db_path(directory))
        for exchange, directory in exchange_dirs.items()
    }

    migration_stats = {
        "bithumb_trades": 0,
        "upbit_trades": 0,
        "bithumb_orders": 0,
        "upbit_orders": 0,
        "daily_stats": 0,
    }

    # 1. Migrate Trade Memories
    trade_files = [
        ("bithumb", os.path.join(base_data_dir, "trade_memory.json")),
        ("upbit", os.path.join(base_data_dir, "upbit", "trade_memory.json")),
    ]
    for ex, path in trade_files:
        if os.path.exists(path) and not os.path.exists(migration_flags[ex]):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                trades = data if isinstance(data, list) else data.get("completed_trades", [])
                rejected = 0
                for t in trades:
                    if isinstance(t, dict) and t.get("market"):
                        # 해당 거래소 파일은 자기 거래소 레코드만 적재한다.
                        t_ex = str(t.get("exchange", ex)).lower() or ex
                        if t_ex != ex:
                            rejected += 1
                            continue
                        databases[ex].insert_trade(ex, t)
                        migration_stats[f"{ex}_trades"] += 1
                logger.info("✅ [%s] trade_memory.json 마이그레이션 완료 (%d건, 타 거래소 %d건 제외)", ex.upper(), len(trades), rejected)
            except Exception as e:
                logger.warning(f"⚠️ [{ex.upper()}] trade_memory.json 마이그레이션 오류: {e}")

    # 2. Migrate Order Journals
    journal_files = [
        ("bithumb", os.path.join(base_data_dir, "order_journal.json")),
        ("upbit", os.path.join(base_data_dir, "upbit", "order_journal.json")),
    ]
    for ex, path in journal_files:
        if os.path.exists(path) and not os.path.exists(migration_flags[ex]):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                orders = data if isinstance(data, list) else data.get("orders", [])
                rejected = 0
                for o in orders:
                    if isinstance(o, dict) and (o.get("market") or o.get("uuid") or o.get("client_order_id")):
                        o_ex = str(o.get("exchange", ex)).lower() or ex
                        if o_ex != ex:
                            rejected += 1
                            continue
                        databases[ex].upsert_order(ex, o)
                        migration_stats[f"{ex}_orders"] += 1
                logger.info("✅ [%s] order_journal.json 마이그레이션 완료 (%d건, 타 거래소 %d건 제외)", ex.upper(), len(orders), rejected)
            except Exception as e:
                logger.warning(f"⚠️ [{ex.upper()}] order_journal.json 마이그레이션 오류: {e}")

    # 3. Migrate Daily Stats
    stats_files = [
        ("bithumb", os.path.join(base_data_dir, "daily_stats.json")),
        ("upbit", os.path.join(base_data_dir, "upbit", "daily_stats.json")),
    ]
    for ex, path in stats_files:
        if os.path.exists(path) and not os.path.exists(migration_flags[ex]):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("date"):
                    databases[ex].save_daily_stats(ex, data["date"], data)
                    migration_stats["daily_stats"] += 1
                logger.info(f"✅ [{ex.upper()}] daily_stats.json 마이그레이션 완료")
            except Exception as e:
                logger.warning(f"⚠️ [{ex.upper()}] daily_stats.json 마이그레이션 오류: {e}")

    # 4. Migrate Position States
    position_files = [
        ("bithumb", os.path.join(base_data_dir, "position_state.json")),
        ("upbit", os.path.join(base_data_dir, "upbit", "position_state.json")),
    ]
    for ex, path in position_files:
        if os.path.exists(path) and not os.path.exists(migration_flags[ex]):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    databases[ex].save_position_state(ex, data)
                logger.info(f"✅ [{ex.upper()}] position_state.json 마이그레이션 완료")
            except Exception as e:
                logger.warning(f"⚠️ [{ex.upper()}] position_state.json 마이그레이션 오류: {e}")

    for ex, migration_flag in migration_flags.items():
        if os.path.exists(migration_flag):
            continue
        try:
            # 재실행 시 중복 적재를 막는 완료 표식과 감사 가능한 결과를 함께 남긴다.
            audit_path = os.path.join(exchange_dirs[ex], "sqlite_migration.audit.json")
            with open(audit_path, "w", encoding="utf-8") as audit_file:
                json.dump({
                    "exchange": ex,
                    "db_path": databases[ex].db_path,
                    "completed_at": time.time(),
                    "counts": {key: value for key, value in migration_stats.items() if key.startswith(ex)},
                }, audit_file, ensure_ascii=False, indent=2)
            with open(migration_flag, "w", encoding="utf-8") as marker_file:
                marker_file.write("done\n")
        except Exception as exc:
            logger.warning("[%s] SQLite 마이그레이션 감사/완료 표식 기록 실패: %s", ex.upper(), exc)

    return migration_stats


def _maybe_install_test_db_cleanup() -> None:
    """unittest 실행 중 TemporaryDirectory 삭제 전 SQLite 잠금을 해제한다."""
    if "unittest" not in sys.modules:
        return
    try:
        tests_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tests")
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        import db_test_cleanup  # noqa: F401
    except Exception:
        pass


_maybe_install_test_db_cleanup()
