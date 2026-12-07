import io
import os
import tempfile
import unittest
from unittest.mock import patch

from dashboard_server import UnifiedDashboardServer
from web_common import TTLCache, read_json_body, resolve_cors_origin, resolve_safe_path


class Phase3WebSecurityTests(unittest.TestCase):
    def test_resolve_safe_path_blocks_sibling_prefix_and_traversal(self):
        """형제 디렉터리 접두어 우회(/tmp/dir_secret) 및 상위 경로 탈출을 차단하는지 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = os.path.join(tmpdir, "dashboard")
            sibling = os.path.join(tmpdir, "dashboard_secret")
            os.makedirs(base)
            os.makedirs(sibling)
            secret_file = os.path.join(sibling, "secret.txt")
            with open(secret_file, "w", encoding="utf-8") as f:
                f.write("secret")

            self.assertIsNone(resolve_safe_path(base, "../dashboard_secret/secret.txt"))
            self.assertIsNone(resolve_safe_path(base, "/%2e%2e/dashboard_secret/secret.txt"))
            valid_file = os.path.join(base, "index.html")
            with open(valid_file, "w", encoding="utf-8") as f:
                f.write("ok")
            self.assertEqual(resolve_safe_path(base, "index.html"), os.path.realpath(valid_file))

    def test_read_json_body_rejects_oversize_and_invalid_content_length(self):
        """1MB 초과 Content-Length(413) 및 음수/비정수(400)를 차단하는지 검증."""
        ok, _, code = read_json_body(io.BytesIO(b""), {"Content-Length": "2000000"})
        self.assertFalse(ok)
        self.assertEqual(code, 413)

        ok_neg, _, code_neg = read_json_body(io.BytesIO(b""), {"Content-Length": "-5"})
        self.assertFalse(ok_neg)
        self.assertEqual(code_neg, 400)

        ok_valid, data, code_valid = read_json_body(io.BytesIO(b'{"a":1}'), {"Content-Length": "7"})
        self.assertTrue(ok_valid)
        self.assertEqual(code_valid, 200)
        self.assertEqual(data, {"a": 1})

    def test_resolve_cors_origin_blocks_untrusted_external_origin(self):
        """외부 악성 Origin은 차단되고 로컬호스트만 허용되는지 검증."""
        self.assertEqual(resolve_cors_origin("http://127.0.0.1:7979"), "http://127.0.0.1:7979")
        self.assertEqual(resolve_cors_origin("http://localhost:3000"), "http://localhost:3000")
        self.assertIsNone(resolve_cors_origin("https://evil.example.com"))

    def test_get_common_config_has_no_nameerror_and_ttl_cache_works(self):
        """COMMON_CONFIG_SCHEMA NameError 없이 슬롯 설정이 반환되고 TTL 캐시가 중복 연산을 막는지 검증."""
        server = UnifiedDashboardServer(port=17998, host="127.0.0.1")
        with patch("dashboard_server.requests.get", side_effect=OSError("offline")):
            res = server.get_common_config()
            self.assertTrue(res.get("success"))
            self.assertIn("MAX_SCALP_POSITIONS", res.get("settings", {}))

        calls = {"n": 0}
        cache = TTLCache(ttl_sec=60.0)
        self.assertEqual(cache.get_or_compute(lambda: (calls.__setitem__("n", calls["n"] + 1) or "v1")), "v1")
        self.assertEqual(cache.get_or_compute(lambda: (calls.__setitem__("n", calls["n"] + 1) or "v2")), "v1")
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
