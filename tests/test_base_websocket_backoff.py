"""BasePublicWebSocketClient 재연결 백오프 초기화 및 지수 증가 단위 테스트."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from base_websocket import BasePublicWebSocketClient


class _DummyPublicWebSocketClient(BasePublicWebSocketClient):
    WS_URL = "wss://example.com/ws"
    CLIENT_NAME = "DummyPublicWebSocket"

    def _send_subscription(self):
        return None

    def _on_message(self, ws, message):
        return None


class BaseWebSocketBackoffTests(unittest.TestCase):
    """Public WebSocket 재연결 백오프가 연결 성공 시 2초로 초기화되고 연속 실패 시 60초까지 증가하는지 검증한다."""

    @patch("base_websocket.time.sleep")
    @patch("base_websocket.websocket.WebSocketApp")
    def test_backoff_resets_to_2s_after_successful_connection(self, mock_ws_app_cls, mock_sleep):
        """연결 실패로 백오프가 증가한 뒤 정상 연결(_on_open) 후 단절되면 다음 대기 시간이 2초로 리셋되어야 한다."""
        client = _DummyPublicWebSocketClient()
        client.is_running = True

        # 1회차: 연결 실패(_on_open 미호출) -> 2초 대기 후 4초로 증가
        # 2회차: 연결 실패(_on_open 미호출) -> 4초 대기 후 8초로 증가
        # 3회차: _on_open 호출(연결 성공) 후 단절 -> 백오프가 2초로 리셋되어 2초 대기
        attempt = {"count": 0}

        def _fake_ws_factory(*args, **kwargs):
            ws_instance = MagicMock()
            on_open = kwargs["on_open"]

            def _run_forever(**_kw):
                attempt["count"] += 1
                if attempt["count"] == 3:
                    on_open(ws_instance)

            ws_instance.run_forever.side_effect = _run_forever
            return ws_instance

        mock_ws_app_cls.side_effect = _fake_ws_factory

        def _stop_after_three_sleeps(_sec):
            if mock_sleep.call_count >= 3:
                client.is_running = False

        mock_sleep.side_effect = _stop_after_three_sleeps

        client._run_loop()

        sleep_delays = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertEqual(sleep_delays, [2, 4, 2])

    @patch("base_websocket.time.sleep")
    @patch("base_websocket.websocket.WebSocketApp")
    def test_backoff_exponentially_increases_up_to_60s_on_consecutive_failures(self, mock_ws_app_cls, mock_sleep):
        """연결이 성립하지 않고 연속 실패하면 백오프가 2 -> 4 -> 8 -> 16 -> 32 -> 60 -> 60초로 증가해야 한다."""
        client = _DummyPublicWebSocketClient()
        client.is_running = True

        def _fake_ws_factory(*args, **kwargs):
            ws_instance = MagicMock()
            ws_instance.run_forever.side_effect = RuntimeError("connection refused")
            return ws_instance

        mock_ws_app_cls.side_effect = _fake_ws_factory

        def _stop_after_seven_sleeps(_sec):
            if mock_sleep.call_count >= 7:
                client.is_running = False

        mock_sleep.side_effect = _stop_after_seven_sleeps

        client._run_loop()

        sleep_delays = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertEqual(sleep_delays, [2, 4, 8, 16, 32, 60, 60])


if __name__ == "__main__":
    unittest.main()
