import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

# Add src to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from web_server import DashboardWebServer


class TestWebServerStatic(unittest.TestCase):
    def setUp(self):
        self.mock_data = {
            "total_equity": 1050000.0,
            "krw_available": 500000.0,
            "daily_start_equity": 1000000.0,
            "daily_pnl_krw": 50000.0,
            "daily_pnl_pct": 5.0,
            "realized_pnl_krw": 30000.0,
            "total_trades": 5,
            "win_trades": 4,
            "win_rate": 80.0,
            "fear_and_greed": "Greed (65)",
            "bot_state": "🟢 정상 가동 중",
            "btc_regime": "NORMAL",
            "positions": [],
            "candidates": []
        }
        self.action_called = None
        self._orig_action_token = os.environ.get("DASHBOARD_ACTION_TOKEN")
        os.environ.pop("DASHBOARD_ACTION_TOKEN", None)
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]

    def tearDown(self):
        if hasattr(self, "server") and self.server:
            self.server.stop()
            time.sleep(0.1)
        if getattr(self, "_orig_action_token", None) is not None:
            os.environ["DASHBOARD_ACTION_TOKEN"] = self._orig_action_token
        else:
            os.environ.pop("DASHBOARD_ACTION_TOKEN", None)

    def _get_status(self):
        return dict(self.mock_data)

    def _handle_action(self, action_name: str) -> str:
        self.action_called = action_name
        return f"Action {action_name} executed"

    def test_cors_and_status_api(self):
        self.server = DashboardWebServer(
            port=self.port,
            host="127.0.0.1",
            data_provider=self._get_status,
            action_handler=self._handle_action,
            title="Test Bot",
        )
        self.server.start()
        time.sleep(0.2)

        # 1. Test GET /api/status (로컬호스트 Origin 허용, 미지정 시 와일드카드 미발행)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/status",
            headers={"Origin": "http://127.0.0.1:7979"},
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1:7979")
            self.assertIn("application/json", resp.headers.get("Content-Type"))
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["total_equity"], 1050000.0)
            self.assertEqual(data["title"], "Test Bot")

        # 2. Test OPTIONS preflight
        req_options = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/status",
            headers={"Origin": "http://localhost:7979"},
            method="OPTIONS",
        )
        with urllib.request.urlopen(req_options) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://localhost:7979")
            self.assertIn("GET", resp.headers.get("Access-Control-Allow-Methods"))

    def test_static_file_serving(self):
        self.server = DashboardWebServer(
            port=self.port,
            host="127.0.0.1",
            data_provider=self._get_status,
            action_handler=self._handle_action,
            title="Test Static Bot",
        )
        self.server.start()
        time.sleep(0.2)

        # Test GET / (index.html)
        req_root = urllib.request.Request(f"http://127.0.0.1:{self.port}/")
        with urllib.request.urlopen(req_root) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type"))
            content = resp.read().decode("utf-8")
            self.assertIn("AI 퀀트 트레이딩 Pro", content)

        # Test GET /src/styles.css
        req_css = urllib.request.Request(f"http://127.0.0.1:{self.port}/src/styles.css")
        with urllib.request.urlopen(req_css) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/css", resp.headers.get("Content-Type"))
            content = resp.read().decode("utf-8")
            self.assertIn("card-glass", content)

        # Test GET /src/app.js
        req_js = urllib.request.Request(f"http://127.0.0.1:{self.port}/src/app.js")
        with urllib.request.urlopen(req_js) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", resp.headers.get("Content-Type"))
            content = resp.read().decode("utf-8")
            self.assertIn("fetchStatus", content)

    def test_post_action(self):
        self.server = DashboardWebServer(
            port=self.port,
            host="127.0.0.1",
            data_provider=self._get_status,
            action_handler=self._handle_action,
        )
        self.server.start()
        time.sleep(0.2)

        req_post = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/action/pause",
            data=b"{}",
            headers={"Origin": "http://127.0.0.1:7979", "Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req_post) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1:7979")
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["success"])
            self.assertEqual(self.action_called, "pause")

    def test_fallback_when_no_static_dir(self):
        self.server = DashboardWebServer(
            port=self.port,
            host="127.0.0.1",
            data_provider=self._get_status,
            static_dir="/non/existent/path/here",
            title="Fallback Bot",
        )
        self.server.start()
        time.sleep(0.2)

        req_root = urllib.request.Request(f"http://127.0.0.1:{self.port}/")
        with urllib.request.urlopen(req_root) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type"))
            content = resp.read().decode("utf-8")
            self.assertIn("Fallback Bot", content)

    def test_daily_report_api_and_static_page(self):
        """web_server에서 /api/reports, /api/report 및 reports.html이 정상 서빙되는지 검증"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            sample_report = os.path.join(tmp_dir, "daily_quant_report_20261016.md")
            with open(sample_report, "w", encoding="utf-8") as f:
                f.write("# 20261016 테스트 보고서")

            self.server = DashboardWebServer(
                port=self.port,
                host="127.0.0.1",
                data_provider=self._get_status,
                reports_dir=tmp_dir,
                title="Report Web Bot",
            )
            self.server.start()
            time.sleep(0.2)

            # 1. /api/reports 테스트
            req_list = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/reports")
            with urllib.request.urlopen(req_list) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["success"])
                self.assertEqual(len(data["reports"]), 1)
                self.assertEqual(data["reports"][0]["raw_date"], "20261016")

            # 2. /api/report 내용 테스트
            req_content = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/report?date=20261016")
            with urllib.request.urlopen(req_content) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["success"])
                self.assertIn("테스트 보고서", data["content"])

            # 3. /reports.html 정적 서빙 테스트
            req_html = urllib.request.Request(f"http://127.0.0.1:{self.port}/reports.html")
            with urllib.request.urlopen(req_html) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type"))
                html_body = resp.read().decode("utf-8")
                self.assertIn("일일 퀀트", html_body)


if __name__ == "__main__":
    unittest.main()
