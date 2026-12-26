import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from dashboard_server import UnifiedDashboardServer


class UnifiedDashboardServerTests(unittest.TestCase):
    """통합 대시보드 게이트웨이 서버 단위 테스트"""

    def setUp(self):
        env_patcher = patch.dict(os.environ, {"ENABLED_EXCHANGES": ""})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("dashboard_server.resolve_exchange_db_path", return_value=Path(data_dir) / "trading.db"))
        self.server = UnifiedDashboardServer(
            port=17999,
            host="127.0.0.1",
            upbit_api_url="http://127.0.0.1:17980",
            enabled_exchanges=["upbit"],
        )

    def test_status_observation_preserves_zero_and_distinguishes_fallback(self):
        """0원 응답을 저장하고 실패·만료·복구를 업비트 기준으로 기록한다."""
        zero = MagicMock(status_code=200)
        zero.json.return_value = {"total_equity": 0, "positions": [], "recent_orders": []}
        wrong_exchange = MagicMock(status_code=200)
        wrong_exchange.json.return_value = {**zero.json.return_value, "exchange": "bithumb", "total_equity": 100}
        with (
            patch.object(self.server.http_session, "get", side_effect=[
                zero, wrong_exchange, TimeoutError(), TimeoutError(), zero,
            ]),
            patch("dashboard_server.time.time", side_effect=[1000, 1001, 1020, 1060, 1061]),
            patch("dashboard_server.time.monotonic", side_effect=[100, 101, 120, 160, 161]),
            patch.object(self.server, "_build_offline_exchange_status", return_value={"online": False}),
        ):
            read = lambda: self.server.fetch_exchange_status(self.server.upbit_api_url, "upbit")
            received = read()
            self.assertEqual(received["total_equity"], 0)
            self.assertEqual(received["status_observation"]["source"], "bot_response")
            cached = read()
            self.assertTrue(cached["online"])
            self.assertEqual(cached["total_equity"], 0)
            self.assertEqual(cached["status_observation"], {
                "result": "failure", "source": "gateway_cache", "last_success_at": 1000,
                "attempt_completed_at": 1001,
            })
            offline = read()
            self.assertFalse(offline["online"])
            self.assertEqual(offline["status_observation"]["source"], "gateway_cache")
            expired = read()
            self.assertEqual(expired["status_observation"]["source"], "unavailable")
            self.assertEqual(expired["status_observation"]["last_success_at"], 1000)
            self.assertEqual(read()["status_observation"]["last_success_at"], 1061)
        self.assertIn("upbit", self.server._last_known_good)

    def test_both_exchanges_online_aggregation(self):
        """업비트가 온라인일 때 자산, 손익, 포지션이 정확히 반영되는지 검증"""
        mock_upbit_resp = {
            "title": "Upbit Trading Core",
            "total_equity": 2_000_000.0,
            "krw_available": 1_200_000.0,
            "daily_start_equity": 2_000_000.0,
            "daily_pnl_krw": 0.0,
            "realized_pnl_krw": 35_000.0,
            "status": "ACTIVE",
            "positions": [{"market": "KRW-ETH", "korean_name": "이더리움", "balance": 0.2, "avg_buy_price": 4000000.0, "current_price": 4200000.0}],
            "candidates": [{"market": "KRW-SOL", "korean_name": "솔라나", "alpha_score": 80}],
            "recent_trades": [{"market": "KRW-ETH", "pnl_krw": 35000.0}],
            "recent_orders": [{"market": "KRW-ETH", "side": "bid", "price": 4000000.0}],
            "fear_and_greed": "65점 (탐욕)",
        }

        def mock_fetch(url, exchange_name):
            data = dict(mock_upbit_resp)
            data["online"] = True
            data["exchange"] = "upbit"
            return data

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)

        agg = self.server.get_aggregated_status()
        combined = agg["combined"]

        self.assertEqual(combined["total_equity"], 2_000_000.0)
        self.assertEqual(combined["krw_available"], 1_200_000.0)
        self.assertEqual(combined["realized_pnl_krw"], 35_000.0)
        self.assertEqual(len(combined["positions"]), 1)
        self.assertTrue(combined["upbit_online"])

    def test_recent_completed_trade_uses_confirmed_full_exit_despite_legacy_volume(self):
        """구형 잔량과 분리된 전량 청산만 왕복 수수료 차감 손익으로 표시한다."""
        legacy = {"market": "KRW-TEST", "side": "bid", "processed_executed_volume": 0.5}
        scope = {"market": "KRW-TEST", "status": "FILLED", "exchange_state": "done",
                 "remaining_volume": 0, "processed_executed_volume": 2}
        buy = {**scope, "exchange": "upbit", "side": "bid", "position_id": "모의 포지션",
               "confirmed_event_ts": 900, "confirmed_cumulative_average": 100.00000000000001,
               "processed_fee": 1, "accounting_blocked": False,
               "fill_cost_state": {"volume": "2", "cost": "200", "entry_fee": "1", "events": {}}}
        sell = {**scope, "side": "ask", "position_id": "KRW-TEST", "client_order_id": "모의 매도",
                "created_at": 990, "confirmed_event_ts": 995, "confirmed_cumulative_average": 95,
                "processed_fee": 2, "accounting_blocked": True, "avg_buy_price": 100,
                "exit_reason": "SWING_TREND_STOP"}
        payload = {"total_equity": 0, "positions": [], "recent_trades": [],
                   "recent_orders": [{"market": "KRW-TEST", "korean_name": "모의 종목"}]}
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("dashboard_server.resolve_exchange_db_path", return_value=Path(directory) / "trading.db"),
            patch.object(self.server.http_session, "get", return_value=response),
            patch("dashboard_server.time.time", return_value=1000),
        ):
            journal = Path(directory) / "order_journal.json"

            def read_rows(orders, exchange_scope="upbit"):
                journal.write_text(json.dumps({"exchange_scope": exchange_scope, "orders": orders}), encoding="utf-8")
                return self.server.get_aggregated_status()

            result = read_rows([legacy, buy, sell])
            trade, = result["upbit"]["recent_trades"]
            self.assertEqual(result["combined"]["recent_trades"], [trade])
            self.assertEqual(trade["pnl_krw"], -13)
            self.assertEqual(trade["korean_name"], "모의 종목")
            self.assertIn("저널 대사", trade["reason"])
            self.assertEqual(payload["recent_trades"], [])
            for changed_sell in (
                {**sell, "remaining_volume": 1}, {**sell, "exchange_state": "wait"},
                {**sell, "avg_buy_price": 101}, {**sell, "processed_executed_volume": 1},
                {**sell, "exchange": "bithumb"}, {**sell, "pending_confirmed_fill": {"volume": 2}},
                {**sell, "created_at": 998}, {**sell, "exit_reason": "PARTIAL_TP_1"},
            ):
                with self.subTest(changed_sell=changed_sell):
                    self.assertEqual(read_rows([legacy, buy, changed_sell])["upbit"]["recent_trades"], [])
            self.assertEqual(read_rows([legacy, buy, legacy, sell])["upbit"]["recent_trades"], [])
            earlier_buy = {**buy, "position_id": "다른 활성 포지션", "confirmed_event_ts": 800}
            self.assertEqual(read_rows([earlier_buy, buy, sell])["upbit"]["recent_trades"], [])
            self.assertEqual(read_rows([legacy, buy, {**sell, "confirmed_event_ts": 1001}])["upbit"]["recent_trades"], [])
            self.assertEqual(read_rows([legacy, buy, sell], "bithumb")["upbit"]["recent_trades"], [])
            payload["recent_trades"] = [{**trade, "reason": "기존 기록"}]
            self.assertEqual(read_rows([legacy, buy, sell])["upbit"]["recent_trades"], payload["recent_trades"])

    def test_combined_watchlist_sorts_by_alpha_score_across_exchanges(self):
        """Watchlist는 7대 알파 점수 내림차순이어야 한다."""
        def mock_fetch(_url, exchange_name):
            candidates = [
                {"market": "KRW-BTC", "alpha_score": 68},
                {"market": "KRW-ETH", "alpha_score": 91},
                {"market": "KRW-SOL", "alpha_score": 84},
                # 점수가 없거나 비수치인 후보도 화면에서 안전하게 최하위로 정렬한다.
                {"market": "KRW-XRP", "alpha_score": "invalid"},
            ]
            return {
                "online": True,
                "exchange": exchange_name,
                "candidates": candidates,
                "positions": [],
                "recent_trades": [],
                "recent_orders": [],
                "safety": {"entry_ready": True, "entry_block_reasons": [], "order_status_counts": {}},
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)

        candidates = self.server.get_aggregated_status()["combined"]["candidates"]

        self.assertEqual([item["market"] for item in candidates], ["KRW-ETH", "KRW-SOL", "KRW-BTC", "KRW-XRP"])
        self.assertEqual([item["exchange"] for item in candidates], ["upbit", "upbit", "upbit", "upbit"])

    def test_single_exchange_offline_graceful_handling(self):
        """업비트가 오프라인일 때도 크래시 없이 오프라인 상태가 표시되는지 검증"""
        def mock_fetch(url, exchange_name):
            return {
                "online": False,
                "status": "OFFLINE",
                "exchange": "upbit",
                "total_equity": 0.0,
                "krw_available": 0.0,
                "realized_pnl_krw": 0.0,
                "positions": [],
                "recent_orders": [],
                "message": "오프라인",
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)

        agg = self.server.get_aggregated_status()
        combined = agg["combined"]

        self.assertEqual(combined["total_equity"], 0.0)
        self.assertFalse(combined["upbit_online"])
        self.assertFalse(combined["safety"]["entry_ready"])
        self.assertIn("업비트 봇 오프라인", combined["safety"]["entry_block_reasons"])

    def test_combined_entry_ready_ignores_disabled_bithumb(self):
        self.server.fetch_exchange_status = MagicMock(return_value={
            "online": True,
            "safety": {"entry_ready": True},
        })
        status = self.server.get_aggregated_status()

        self.server.fetch_exchange_status.assert_called_once_with(self.server.upbit_api_url, "upbit")
        self.assertEqual(status["bithumb"]["status"], "DISABLED")
        self.assertTrue(status["combined"]["safety"]["entry_ready"])
        self.assertEqual(status["combined"]["safety"]["entry_block_reasons"], [])
        self.assertEqual(status["combined"]["safety"]["entry_blocking_markets"], [])

    def test_combined_entry_is_blocked_without_enabled_exchanges(self):
        with patch.object(self.server, "get_enabled_exchanges", return_value=[]), \
                patch.object(self.server, "fetch_exchange_status") as fetch:
            safety = self.server.get_aggregated_status()["combined"]["safety"]

        fetch.assert_not_called()
        self.assertFalse(safety["entry_ready"])
        self.assertEqual(safety["entry_block_reasons"], ["활성화된 거래소 없음"])

    def test_combined_safety_requires_active_exchange_to_be_entry_ready(self):
        """대사 또는 시세 상태가 불명확하면 매수를 차단한다."""
        def mock_fetch(_url, exchange_name):
            return {
                "online": True,
                "exchange": exchange_name,
                "total_equity": 1_000_000.0,
                "krw_available": 500_000.0,
                "positions": [],
                "candidates": [],
                "recent_trades": [],
                "recent_orders": [],
                "safety": {
                    "entry_ready": False,
                    "entry_block_reasons": ["체결 대사 진행 주문 1건"],
                    "entry_blocking_markets": ["KRW-FOLD"],
                    "order_status_counts": {"FILLED": 2, "RECONCILIATION_PENDING": 1},
                },
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)
        safety = self.server.get_aggregated_status()["combined"]["safety"]

        self.assertFalse(safety["entry_ready"])
        self.assertEqual(safety["entry_block_reasons"], ["업비트: 체결 대사 진행 주문 1건"])
        self.assertEqual(safety["entry_blocking_markets"], ["KRW-FOLD"])
        self.assertEqual(safety["order_status_counts"]["FILLED"], 2)
        self.assertEqual(safety["order_status_counts"]["RECONCILIATION_PENDING"], 1)

    def test_action_token_is_optional_but_enforced_when_configured(self):
        """기존 로컬 운용은 유지하되 환경 변수로 원격 제어 토큰을 강제할 수 있어야 한다."""
        with patch.dict("os.environ", {"DASHBOARD_ACTION_TOKEN": "test-action-token"}, clear=False):
            protected_server = UnifiedDashboardServer(port=17999)

        self.assertFalse(protected_server.is_action_authorized(""))
        self.assertFalse(protected_server.is_action_authorized("wrong-token"))
        self.assertTrue(protected_server.is_action_authorized("test-action-token"))

    def test_combined_safety_includes_exchange_feed_health(self):
        """시세 스트림 장애 시 DEGRADED로 표시한다."""
        def mock_fetch(_url, exchange_name):
            return {
                "online": True,
                "exchange": exchange_name,
                "positions": [],
                "candidates": [],
                "recent_trades": [],
                "recent_orders": [],
                "safety": {
                    "entry_ready": False,
                    "entry_block_reasons": ["시세 스트림 비정상 (STALE)"],
                    "order_status_counts": {},
                    "feed": {"is_healthy": False, "status": "STALE"},
                },
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)
        feed = self.server.get_aggregated_status()["combined"]["safety"]["feed"]

        self.assertFalse(feed["is_healthy"])
        self.assertEqual(feed["status"], "DATA_UNAVAILABLE")
        self.assertEqual(feed["by_exchange"]["upbit"]["status"], "STALE")

    @patch("requests.Session.post")
    def test_forward_action_routing(self, mock_post):
        """업비트 타겟 원격 액션 라우팅 검증"""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"success": True, "message": "일시정지 완료"}
        mock_post.return_value = mock_resp

        # 1. 업비트 전용 액션
        res_up = self.server.forward_action("pause", "upbit")
        self.assertTrue(res_up["success"])
        self.assertIn("upbit", res_up["results"])

        # 2. 전체 액션 (업비트 전용으로 전달)
        res_all = self.server.forward_action("pause", "all")
        self.assertTrue(res_all["success"])
        self.assertIn("upbit", res_all["results"])

    def test_alert_logs_returns_only_warning_or_higher_and_masks_secret(self):
        """경고 이상 로그만 조회하고 인증 값은 브라우저 응답에서 제거한다."""
        server = UnifiedDashboardServer(port=17999)
        # 파일 접근 자체는 별도 유틸리티로 분리했으므로 필터와 마스킹 계약을 단위 검증한다.
        server._read_recent_lines = MagicMock(side_effect=[
            [
                "2026-08-31 10:00:00 [INFO] 정상 상태",
                "2026-08-31 10:01:00 [WARNING] 지연 감지",
                "2026-08-31 10:02:00 [ERROR] token=secret-value 주문 실패",
            ],
            [], [],
        ])
        result = server.get_alert_logs("upbit")

        self.assertEqual([item["level"] for item in result["alerts"]], ["ERROR", "WARNING"])
        self.assertEqual(result["exchange"], "upbit")
        self.assertNotIn("secret-value", result["alerts"][0]["message"])
        self.assertIn("token=***", result["alerts"][0]["message"])

    def test_alert_logs_filter_sources_by_exchange_tab(self):
        """업비트 탭에서는 업비트 봇/워치독 로그만 조회된다."""
        server = UnifiedDashboardServer(port=17999)
        log_lines = {
            "trading_upbit.log": ["2026-08-31 10:01:00 [ERROR] 업비트 오류"],
            "watchdog_upbit.log": ["[2026-08-31 10:03:00] [CRITICAL] [UPBIT-WATCHDOG] 업비트 감시 오류"],
            "dashboard.log": ["2026-08-31 10:04:00 [ERROR] [DASHBOARD] 통합 오류"],
        }
        server._read_recent_lines = MagicMock(side_effect=lambda path: log_lines[os.path.basename(path)])

        upbit = server.get_alert_logs("upbit")
        self.assertEqual({item["source"] for item in upbit["alerts"]}, {"업비트 봇", "업비트 워치독"})

    def test_default_host_binding_from_env_or_default(self):
        """환경변수 DASHBOARD_HOST 설정 시 해당 값을 채택하고, 미설정 시 127.0.0.1을 기본 채택해야 한다."""
        with patch.dict(os.environ, {"DASHBOARD_HOST": "100.76.22.126", "DASHBOARD_PORT": "7979"}, clear=False):
            server = UnifiedDashboardServer()
            self.assertEqual(server.host, "100.76.22.126")
            self.assertEqual(server.port, 7979)

        with patch.dict(os.environ, {}, clear=False):
            if "DASHBOARD_HOST" in os.environ:
                del os.environ["DASHBOARD_HOST"]
            server_default = UnifiedDashboardServer(port=17999)
            self.assertEqual(server_default.host, "127.0.0.1")

    def test_explicit_host_override(self):
        """명시적으로 인자로 넘긴 host는 환경 변수보다 우선하여 바인딩되어야 한다."""
        with patch.dict(os.environ, {"DASHBOARD_HOST": "100.76.22.126"}):
            server = UnifiedDashboardServer(port=17999, host="127.0.0.1")
            self.assertEqual(server.host, "127.0.0.1")

    def test_dashboard_favicon_and_tab_icons(self):
        """파비콘 SVG 파일 존재 여부, HTML 파비콘 링크 및 탭 SVG 아이콘 포함 여부 검증"""
        dashboard_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard"))
        favicon_path = os.path.join(dashboard_dir, "favicon.svg")
        index_html_path = os.path.join(dashboard_dir, "index.html")

        # 1. favicon.svg 파일 존재 및 SVG 태그 유효성 검증
        self.assertTrue(os.path.isfile(favicon_path), "dashboard/favicon.svg must exist")
        with open(favicon_path, "r", encoding="utf-8") as f:
            svg_content = f.read()
        self.assertIn("<svg", svg_content)
        self.assertIn("</svg>", svg_content)

        # 2. index.html에 파비콘 링크 및 탭 SVG 아이콘 포함 검증
        with open(index_html_path, "r", encoding="utf-8") as f:
            html_content = f.read()
        self.assertIn('rel="icon"', html_content)
        self.assertIn('href="/favicon.svg"', html_content)
        self.assertIn('id="exchange_combined"', html_content)
        self.assertNotIn('id="exchange_bithumb"', html_content)
        self.assertIn('id="exchange_upbit"', html_content)
        self.assertIn('id="tab_all"', html_content)
        self.assertIn('id="tab_positions"', html_content)
        self.assertIn('id="tab_candidates"', html_content)

        # 3. _render_unified_html 경량 폴백 템플릿 검증
        fallback_html = self.server._render_unified_html()
        self.assertIn('href="/favicon.svg"', fallback_html)
        self.assertIn('href="/api/status"', fallback_html)
        self.assertIn("경량 폴백", fallback_html)

    def test_read_recent_lines_backward_chunk_scan_captures_alerts_beyond_first_chunk(self):
        """대량의 INFO 로그가 쌓여 첫 청크 범위를 벗어난 이전 WARNING도 역방향 스캔으로 정상 포착해야 한다."""
        import tempfile

        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as f:
            temp_path = f.name
            # 앞부분에 과거 WARNING 기록
            f.write("2026-09-08 04:00:00 [WARNING] 소켓 연결 끊김 테스트\n")
            # 청크 크기(1024 바이트)를 훌쩍 넘는 대량의 INFO 로그 추가 (약 10KB)
            for i in range(150):
                f.write(f"2026-09-08 05:00:{i%60:02d} [INFO] 사이클 정상 실행 중 {i}\n")

        try:
            # chunk_size를 1024 바이트로 작게 주입하여 역방향 청크 탐색 동작 강제
            lines = UnifiedDashboardServer._read_recent_lines(
                temp_path,
                chunk_size=1024,
                max_bytes=100 * 1024,
                min_alert_matches=1,
            )
            # 앞쪽의 WARNING 라인이 누락되지 않고 수집되었는지 검증
            warning_lines = [line for line in lines if "[WARNING]" in line]
            self.assertEqual(len(warning_lines), 1)
            self.assertIn("소켓 연결 끊김 테스트", warning_lines[0])

            # 존재하지 않는 파일이나 빈 파일도 크래시 없이 빈 리스트 반환 검증
            self.assertEqual(UnifiedDashboardServer._read_recent_lines("non_existent_file.log"), [])
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_recent_24h_filter_markup_and_scripts(self):
        """대시보드 완료 거래 내역 및 실시간 주문 저널의 최근 24시간 필터링 및 UI 표기 검증"""
        project_root = os.path.dirname(os.path.dirname(__file__))

        # 1. dashboard/index.html 검증
        index_html_path = os.path.join(project_root, "dashboard", "index.html")
        with open(index_html_path, "r", encoding="utf-8") as f:
            index_html = f.read()
        self.assertIn("최근 완료 거래 내역", index_html)
        self.assertIn("실시간 주문 저널 (Order Journal)", index_html)
        self.assertIn("비정상 운영 로그", index_html)
        self.assertIn("최근 24시간", index_html)
        self.assertIn("최근 24시간 내 완료된 거래 기록이 없습니다.", index_html)
        self.assertIn("최근 24시간 내 주문 저널 기록이 없습니다.", index_html)

        # 2. dashboard/src/app.js, portfolio.js 및 formatters.js 필터링·사건 요약 로직 검증
        app_js_path = os.path.join(project_root, "dashboard", "src", "app.js")
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()
        portfolio_js_path = os.path.join(project_root, "dashboard", "src", "modules", "portfolio.js")
        with open(portfolio_js_path, "r", encoding="utf-8") as f:
            portfolio_js = f.read()
        formatters_js_path = os.path.join(project_root, "dashboard", "src", "modules", "formatters.js")
        with open(formatters_js_path, "r", encoding="utf-8") as f:
            formatters_js = f.read()
        self.assertIn("function parseTimestampToMs", formatters_js)
        self.assertIn("function isWithinLast24Hours", formatters_js)
        self.assertIn("function extractIncidentHeadline", app_js)
        self.assertIn("isWithinLast24Hours(t.timestamp", portfolio_js)
        self.assertIn("isWithinLast24Hours(o.timestamp", portfolio_js)
        self.assertIn("isWithinLast24Hours(a.timestamp", app_js)

        # 3. src/dashboard_server.py 경량 폴백 템플릿 검증
        fallback_html = self.server._render_unified_html()
        self.assertIn('href="/api/status"', fallback_html)
        self.assertIn('href="/favicon.svg"', fallback_html)

        # 4. src/web_server.py 템플릿 검증
        web_server_path = os.path.join(project_root, "src", "web_server.py")
        with open(web_server_path, "r", encoding="utf-8") as f:
            web_server_code = f.read()
        self.assertIn("최근 완료 거래 내역 <span class=\"text-xs font-normal text-slate-400 ml-1\">(최근 24시간)</span>", web_server_code)
        self.assertIn("실시간 주문 저널 <span class=\"text-xs font-normal text-slate-400 ml-1\">(최근 24시간)</span>", web_server_code)
        self.assertIn("최근 24시간 내 완료된 거래 기록이 없습니다.", web_server_code)
        self.assertIn("최근 24시간 내 주문 저널 기록이 없습니다.", web_server_code)

    def test_get_alert_logs_caching(self):
        """get_alert_logs가 짧은 TTL 내에서 디스크 재스캔 없이 캐시된 결과를 즉시 반환하는지 검증"""
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "trading_upbit.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("2026-09-09 12:00:00 [WARNING] 첫 번째 경고 로그\n")

            server = UnifiedDashboardServer(alert_log_dir=tmpdir)

            with patch.object(server, "_read_recent_lines", wraps=server._read_recent_lines) as mock_read:
                # 첫 번째 호출: 디스크 읽기 발생
                res1 = server.get_alert_logs("upbit")
                self.assertEqual(len(res1["alerts"]), 1)
                self.assertEqual(mock_read.call_count, 2)  # trading_upbit.log, watchdog_upbit.log

                # 두 번째 호출 (즉시): 디스크 읽기 없이 캐시 반환
                res2 = server.get_alert_logs("upbit")
                self.assertEqual(len(res2["alerts"]), 1)
                self.assertEqual(mock_read.call_count, 2, "2초 TTL 내에는 _read_recent_lines가 재호출되지 않아야 함")

    def test_market_intelligence_ui_components_rendered(self):
        """대시보드 SPA(index.html/app.js)에 거시 시장 인텔리전스 위젯 마크업 및 JS 로직이 포함되어 있는지 검증"""
        project_root = os.path.dirname(os.path.dirname(__file__))
        with open(os.path.join(project_root, "dashboard", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(project_root, "dashboard", "src", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()

        # HTML 마크업 검증
        self.assertIn('id="market_intelligence_card"', html)
        self.assertIn('id="mi_regime_badge"', html)
        self.assertIn('id="mi_risk_score"', html)
        self.assertIn('id="mi_cash_ratio"', html)
        self.assertIn('id="mi_summary"', html)
        self.assertIn("거시 시장 인텔리전스 (Groq AI)", html)

        # CSS 뱃지 클래스 검증
        self.assertIn("badge-secondary", html)

        # JavaScript 렌더 함수 및 필드 바인딩 검증
        self.assertIn("function renderMarketIntelligence(d)", app_js)
        self.assertIn("mi.risk_score", app_js)
        self.assertIn("mi.recommended_cash_ratio", app_js)
        self.assertIn("mi.market_summary", app_js)

        # 업비트 중심 Groq AI 사용량 카드 UI 및 렌더 함수 검증
        self.assertIn('id="api_card_groq_upbit"', html)
        self.assertIn('id="groq_upbit_calls_ratio"', html)
        self.assertIn('id="groq_upbit_tokens_ratio"', html)
        self.assertIn("function renderGroqUpbitCard(gData)", app_js)

    def test_aggregated_status_includes_market_intelligence_at_root(self):
        """get_aggregated_status 응답 최상위에 market_intelligence 데이터가 정확히 매핑되는지 검증"""
        sample_mi = {
            "regime": "BULL_TREND",
            "risk_score": 25,
            "recommended_cash_ratio": 0.15,
            "market_summary": "비트코인 4H 강한 상승 추세 지속",
            "action_guideline": "적극 매수 기조 유지",
        }

        def mock_fetch(url, exchange_name):
            return {
                "online": True,
                "exchange": exchange_name,
                "total_equity": 1_000_000.0,
                "krw_available": 500_000.0,
                "daily_start_equity": 1_000_000.0,
                "positions": [],
                "candidates": [],
                "recent_trades": [],
                "recent_orders": [],
                "market_intelligence": sample_mi if exchange_name == "upbit" else {},
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch)
        status = self.server.get_aggregated_status()

        # 최상위 키 확인
        self.assertIn("market_intelligence", status)
        self.assertIn("market_intelligence_upbit", status)

        # 데이터 값 검증
        self.assertEqual(status["market_intelligence"]["regime"], "BULL_TREND")
        self.assertEqual(status["market_intelligence"]["risk_score"], 25)
        self.assertEqual(status["market_intelligence"]["recommended_cash_ratio"], 0.15)
        self.assertEqual(status["market_intelligence_upbit"]["regime"], "BULL_TREND")

    @patch("dashboard_server.MarketIntelligenceService.get_instance")
    def test_aggregated_status_falls_back_to_market_intelligence_service_when_missing(self, mock_get_mi):
        """내부 API 응답에 market_intelligence가 누락되어 있을 때 로컬 캐시 폴백이 정상 작동하는지 검증"""
        fallback_mi = {
            "regime": "BEAR_REGIME",
            "risk_score": 70,
            "recommended_cash_ratio": 0.5,
            "market_summary": "폴백 거시 시장 요약",
            "action_guideline": "방어적 운용",
        }
        mock_service = MagicMock()
        mock_service.get_latest_intelligence.return_value = fallback_mi
        mock_get_mi.return_value = mock_service

        def mock_fetch_without_mi(url, exchange_name):
            return {
                "online": True,
                "exchange": exchange_name,
                "total_equity": 1_000_000.0,
                "krw_available": 500_000.0,
                "daily_start_equity": 1_000_000.0,
                "positions": [],
                "candidates": [],
                "recent_trades": [],
                "recent_orders": [],
                # market_intelligence 필드가 의도적으로 누락됨
            }

        self.server.fetch_exchange_status = MagicMock(side_effect=mock_fetch_without_mi)
        status = self.server.get_aggregated_status()

        self.assertEqual(status["market_intelligence"]["regime"], "BEAR_REGIME")
        self.assertEqual(status["market_intelligence"]["risk_score"], 70)
        self.assertEqual(status["market_intelligence_upbit"]["regime"], "BEAR_REGIME")

    def test_get_daily_reports_listing_sorted(self):
        """보고서 목록 조회가 무관한 파일을 제외하고 최신순으로 정확히 정렬되는지 검증"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            # 3개의 일일 보고서와 1개의 무관한 파일 생성
            rep1 = os.path.join(tmp_dir, "daily_quant_report_20261014.md")
            rep2 = os.path.join(tmp_dir, "daily_quant_report_20261016.md")
            rep3 = os.path.join(tmp_dir, "daily_quant_report_20261015.md")
            other = os.path.join(tmp_dir, "other_report.txt")

            with open(rep1, "w", encoding="utf-8") as f: f.write("# 2026-10-14")
            with open(rep2, "w", encoding="utf-8") as f: f.write("# 2026-10-16")
            with open(rep3, "w", encoding="utf-8") as f: f.write("# 2026-10-15")
            with open(other, "w", encoding="utf-8") as f: f.write("ignore me")

            server = UnifiedDashboardServer(port=17999, reports_dir=tmp_dir)
            result = server.get_daily_reports()

            self.assertTrue(result["success"])
            self.assertEqual(result["total"], 3)
            reports = result["reports"]
            # 최신순(20261016 -> 20261015 -> 20261014) 정렬 확인
            self.assertEqual(reports[0]["raw_date"], "20261016")
            self.assertEqual(reports[0]["date"], "2026-10-16")
            self.assertEqual(reports[1]["raw_date"], "20261015")
            self.assertEqual(reports[2]["raw_date"], "20261014")

    def test_get_daily_report_content_latest_default(self):
        """파라미터 없이 조회할 경우 가장 최신 보고서가 기본 반환되는지 검증"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            rep1 = os.path.join(tmp_dir, "daily_quant_report_20261014.md")
            rep2 = os.path.join(tmp_dir, "daily_quant_report_20261016.md")
            with open(rep1, "w", encoding="utf-8") as f: f.write("# 구버전 보고서")
            with open(rep2, "w", encoding="utf-8") as f: f.write("# 최신 20261016 보고서")

            server = UnifiedDashboardServer(port=17999, reports_dir=tmp_dir)
            result = server.get_daily_report_content(None)

            self.assertTrue(result["success"])
            self.assertEqual(result["raw_date"], "20261016")
            self.assertEqual(result["content"], "# 최신 20261016 보고서")

    def test_get_daily_report_content_by_date_formats(self):
        """YYYY-MM-DD 및 YYYYMMDD 날짜 형식으로 보고서 내용이 조회되는지 검증"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            rep = os.path.join(tmp_dir, "daily_quant_report_20261015.md")
            with open(rep, "w", encoding="utf-8") as f: f.write("# 10월 15일 성과 분석")

            server = UnifiedDashboardServer(port=17999, reports_dir=tmp_dir)

            # 1. 2026-10-15 형식
            res1 = server.get_daily_report_content("2026-10-15")
            self.assertTrue(res1["success"])
            self.assertEqual(res1["content"], "# 10월 15일 성과 분석")

            # 2. 20261015 형식
            res2 = server.get_daily_report_content("20261015")
            self.assertTrue(res2["success"])
            self.assertEqual(res2["content"], "# 10월 15일 성과 분석")

            # 3. daily_quant_report_20261015.md 직접 전달
            res3 = server.get_daily_report_content("daily_quant_report_20261015.md")
            self.assertTrue(res3["success"])
            self.assertEqual(res3["content"], "# 10월 15일 성과 분석")

    def test_get_daily_report_content_traversal_attack_blocked(self):
        """디렉터리 트래버설 공격 시도 시 fail-closed로 거부되는지 검증"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            server = UnifiedDashboardServer(port=17999, reports_dir=tmp_dir)

            # 상위 경로 탈출 시도
            res1 = server.get_daily_report_content("../etc/passwd")
            self.assertFalse(res1["success"])

            res2 = server.get_daily_report_content("..\\windows\\system32")
            self.assertFalse(res2["success"])

            res3 = server.get_daily_report_content("20261016/../../secret.txt")
            self.assertFalse(res3["success"])

    def test_get_daily_report_content_not_found(self):
        """존재하지 않는 날짜 또는 빈 디렉터리 시 정상 에러 반환 검증"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            server = UnifiedDashboardServer(port=17999, reports_dir=tmp_dir)

            res = server.get_daily_report_content("2099-01-01")
            self.assertFalse(res["success"])
            self.assertIn("찾을 수 없습니다", res["message"])

    def test_combined_safety_includes_private_ws_health_and_isolation(self):
        """통합 탭은 거래소별 Private WS 상태를 보존하고 일부 연결 시 DEGRADED로 집계한다."""
        server = UnifiedDashboardServer(port=17999)

        def fake_fetch(_api_url: str, exchange_name: str):
            return {
                "online": True,
                "exchange": "upbit",
                "safety": {
                    "entry_ready": False,
                    "entry_block_reasons": ["초기 주문 체결 대사 미완료"],
                    "entry_blocking_markets": ["KRW-BTC"],
                    "reconciliation_state": "PENDING",
                    "order_status_counts": {"RECONCILIATION_PENDING": 1},
                    "feed": {"is_healthy": True, "status": "DATA_AVAILABLE"},
                    "private_ws": {"is_connected": False, "is_running": True, "status": "RECONNECTING", "pending_order_events": 2},
                },
            }

        server.fetch_exchange_status = fake_fetch
        agg = server.get_aggregated_status()
        safety = agg["combined"]["safety"]
        self.assertFalse(safety["entry_ready"])
        self.assertEqual(safety["private_ws"]["status"], "DISCONNECTED")
        self.assertFalse(safety["private_ws"]["is_connected"])
        self.assertEqual(safety["private_ws"]["pending_order_events"], 2)
        self.assertEqual(safety["by_exchange"]["upbit"]["private_ws"]["status"], "RECONNECTING")
        self.assertEqual(safety["entry_blocking_markets"], ["KRW-BTC"])

    def test_private_ws_health_status_masks_credentials_and_reports_states(self):
        """BasePrivateWebSocketClient.get_health_status는 자격 증명을 노출하지 않고 연결 상태를 정확히 반환한다."""
        from base_websocket import BasePrivateWebSocketClient

        disabled_client = BasePrivateWebSocketClient()
        disabled_health = disabled_client.get_health_status()
        self.assertEqual(disabled_health["status"], "DISABLED")
        self.assertFalse(disabled_health["enabled"])

        client = BasePrivateWebSocketClient(access_key="secret-access-key", secret_key="secret-key-value")
        stopped_health = client.get_health_status()
        self.assertEqual(stopped_health["status"], "STOPPED")
        self.assertNotIn("secret-access-key", str(stopped_health))
        self.assertNotIn("secret-key-value", str(stopped_health))

        client.is_running = True
        client.is_connected = True
        connected_health = client.get_health_status()
        self.assertEqual(connected_health["status"], "CONNECTED")
        self.assertTrue(connected_health["is_connected"])

    def test_strategy_decision_feed_db_isolation_and_aggregation(self):
        """strategy_decisions 조회·집계가 거래소별로 격리되고 통합 대시보드에서 최신순 병합되는지 검증"""
        import tempfile
        import time

        from db_manager import DatabaseManager, reset_db_manager_cache

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = DatabaseManager(os.path.join(tmp_dir, "test_decisions.db"))
            now = time.time()
            db.record_strategy_decision(
                exchange="bithumb", cycle_id="c1", market="KRW-BTC",
                action="BLOCKED", policy_mode="MARKET_COOLDOWN",
                block_reasons=["재진입 쿨다운 중"], payload={"btc_regime": "NORMAL"},
                decision_ts=now - 120,
            )
            db.record_strategy_decision(
                exchange="bithumb", cycle_id="c1", market="KRW-ETH",
                action="BUY_SUBMITTED", policy_mode="NORMAL",
                block_reasons=[], payload={"btc_regime": "BULL_TREND"},
                decision_ts=now - 60,
            )
            db.record_strategy_decision(
                exchange="bithumb", cycle_id="c1", market="KRW-XRP",
                action="OBSERVED", policy_mode="ORDERBOOK_SLIPPAGE",
                block_reasons=[], payload={}, decision_ts=now - 30,
            )
            db.record_strategy_decision(
                exchange="upbit", cycle_id="c2", market="KRW-SOL",
                action="HOLD", policy_mode="AI_PROVIDER",
                block_reasons=["AI 점수 미달"], payload={"btc_regime": "NORMAL"},
                decision_ts=now - 10,
            )

            bt_list = db.get_recent_strategy_decisions("bithumb", limit=10)
            self.assertEqual(len(bt_list), 2)
            self.assertEqual(bt_list[0]["market"], "KRW-ETH")
            self.assertEqual(bt_list[1]["market"], "KRW-BTC")

            bt_sum = db.get_strategy_decision_summary("bithumb", since_ts=now - 3600)
            self.assertEqual(bt_sum["total_count"], 2)
            self.assertEqual(bt_sum["entered_count"], 1)
            self.assertEqual(bt_sum["blocked_count"], 1)
            self.assertEqual(bt_sum["top_block_reasons"][0]["policy_mode"], "MARKET_COOLDOWN")

            up_sum = db.get_strategy_decision_summary("upbit", since_ts=now - 3600)
            self.assertEqual(up_sum["total_count"], 1)
            self.assertEqual(up_sum["hold_count"], 1)

            reset_db_manager_cache()

        server = UnifiedDashboardServer(port=17999)

        def fake_fetch(_api_url: str, exchange_name: str):
            if exchange_name == "bithumb":
                return {
                    "online": True,
                    "recent_decisions": [{"decision_ts": 100.0, "market": "KRW-BTC", "action": "BLOCKED", "policy_mode": "SAFETY"}],
                    "decision_summary": {"total_count": 2, "entered_count": 1, "blocked_count": 1, "hold_count": 0, "top_block_reasons": [{"policy_mode": "SAFETY", "count": 1, "pct": 100.0}]},
                }
            return {
                "online": True,
                "recent_decisions": [{"decision_ts": 200.0, "market": "KRW-SOL", "action": "HOLD", "policy_mode": "AI_PROVIDER"}],
                "decision_summary": {"total_count": 3, "entered_count": 0, "blocked_count": 1, "hold_count": 2, "top_block_reasons": [{"policy_mode": "AI_PROVIDER", "count": 2, "pct": 66.7}]},
            }

        server.fetch_exchange_status = fake_fetch
        agg = server.get_aggregated_status()["combined"]
        self.assertEqual(len(agg["recent_decisions"]), 1)
        self.assertEqual(agg["recent_decisions"][0]["exchange"], "upbit")
        self.assertEqual(agg["decision_summary"]["total_count"], 3)
        self.assertEqual(agg["decision_summary"]["entered_count"], 0)
        self.assertEqual(agg["decision_summary"]["top_block_reasons"][0]["policy_mode"], "AI_PROVIDER")

    def test_alert_logs_level_and_keyword_filtering_preserves_warning_boundary(self):
        """이상 로그 필터링 시 ERROR/WARNING 및 키워드 필터가 동작하며 INFO 미노출·마스킹을 유지하는지 검증"""
        from unittest.mock import MagicMock

        server = UnifiedDashboardServer(port=17999)
        server._read_recent_lines = MagicMock(side_effect=[
            [
                "2026-11-24 00:01:00 [INFO] 일반 정보 로그",
                "2026-11-24 00:02:00 [WARNING] 빗썸 WS 재연결 지연",
                "2026-11-24 00:03:00 [ERROR] 주문 REST 대사 타임아웃 token=mysecret123",
            ],
            [], [], [], [],
        ])
        err_only = server.get_alert_logs("upbit", level_filter="ERROR")
        self.assertEqual(len(err_only["alerts"]), 1)
        self.assertEqual(err_only["alerts"][0]["level"], "ERROR")
        self.assertNotIn("mysecret123", err_only["alerts"][0]["message"])

        warn_only = server.get_alert_logs("upbit", level_filter="WARNING")
        self.assertEqual(len(warn_only["alerts"]), 1)
        self.assertEqual(warn_only["alerts"][0]["level"], "WARNING")

        kw_res = server.get_alert_logs("upbit", level_filter="ALL", keyword="타임아웃")
        self.assertEqual(len(kw_res["alerts"]), 1)
        self.assertIn("타임아웃", kw_res["alerts"][0]["message"])

    def test_bot_controller_soft_kill_switch_pause_buy_and_resume_buy(self):
        """pause_buy 및 resume_buy 액션이 신규 매수 중지/재개 경로로 안전하게 연결되는지 검증"""
        from unittest.mock import MagicMock

        from bot_controller import BotController

        paused_state = {"val": False}
        ctrl = BotController(
            exchange_factory=MagicMock(),
            order_executor=MagicMock(),
            order_journal=MagicMock(),
            risk_manager=MagicMock(),
            trailing_tracker=MagicMock(),
            trade_memory=MagicMock(),
            telegram=MagicMock(),
            get_is_paused=lambda: paused_state["val"],
            set_is_paused=lambda v: paused_state.__setitem__("val", v),
        )
        msg_pause = ctrl.handle_web_action("pause_buy")
        self.assertTrue(paused_state["val"])
        self.assertIn("신규 매수", msg_pause)
        msg_resume = ctrl.handle_web_action("resume_buy")
        self.assertFalse(paused_state["val"])
        self.assertIn("재개", msg_resume)

    def test_single_exchange_mode_skips_disabled_exchange_and_exposes_metadata(self):
        """ENABLED_EXCHANGES=upbit 단일 모드 시 비활성 거래소 호출을 생략하고 메타데이터를 반환하는지 검증"""
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            server = UnifiedDashboardServer(
                upbit_api_url="http://127.0.0.1:17980",
                alert_log_dir=tmpdir,
                reports_dir=tmpdir,
                analysis_24h_dir=tmpdir,
                enabled_exchanges=["upbit"],
            )
            called_urls = []

            def fake_fetch(api_url, exchange_name):
                called_urls.append((api_url, exchange_name))
                return server._build_offline_exchange_status(exchange_name)

            with patch.object(server, "fetch_exchange_status", side_effect=fake_fetch):
                status = server.get_aggregated_status()

            self.assertEqual(status["enabled_exchanges"], ["upbit"])
            self.assertEqual(status["default_exchange"], "upbit")
            self.assertEqual(called_urls, [("http://127.0.0.1:17980", "upbit")])
            self.assertEqual(status["bithumb"]["status"], "DISABLED")

            post_urls = []

            class FakeResp:
                status_code = 200

                @staticmethod
                def json():
                    return {"success": True, "message": "ok"}

            def fake_post(url, timeout=2.0, headers=None):
                post_urls.append(url)
                return FakeResp()

            with patch.object(server.http_session, "post", side_effect=fake_post):
                action_res = server.forward_action("pause", "all")

            self.assertEqual(post_urls, ["http://127.0.0.1:17980/api/action/pause"])
            self.assertIn("upbit", action_res["results"])
            self.assertNotIn("bithumb", action_res["results"])


if __name__ == "__main__":
    unittest.main()

