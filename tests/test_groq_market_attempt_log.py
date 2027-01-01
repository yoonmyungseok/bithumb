"""시장 인텔리전스 HTTP 시도 로그의 격리 회귀 테스트."""

import unittest
from unittest.mock import MagicMock, patch

import requests

from groq_provider import GroqProvider


def response(status, body):
    result = MagicMock()
    result.status_code = status
    result.headers = {'Retry-After': '30'}
    result.json.return_value = body
    return result


class MarketAttemptLogTest(unittest.TestCase):
    def setUp(self):
        self.provider = GroqProvider(api_key='dummy', exchange_scope='upbit')
        for name, result in (
            ('_check_model_availability', (True, '')),
            ('set_model_cooldown', None),
            ('_reset_model_failure_count', None),
            ('_compute_transient_backoff', (1, 1)),
        ):
            patcher = patch.object(self.provider, name, return_value=result)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch('groq_provider.GroqTelemetry.record_call')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_retry_and_model_fallback_are_separate_http_attempts(self):
        unsupported = response(400, {'error': {'code': 'invalid_request_error', 'message': 'unsupported reasoning'}})
        limited = response(429, {'error': {'code': 'rate_limit_exceeded', 'message': 'RPM'}})
        ok = response(200, {'choices': [{'message': {'content': '{"ok": true}'}}]})
        with patch.object(self.provider, '_http_post', side_effect=[unsupported, limited, ok]), \
             self.assertLogs('groq_provider', level='INFO') as logs:
            result = self.provider.complete_json(
                'dummy prompt', models=['openai/gpt-oss-120b', 'openai/gpt-oss-20b'],
                task='market_intelligence',
            )
        self.assertTrue(result.success)
        attempts = [line for line in logs.output if '[Groq 시장 분석 HTTP 시도]' in line]
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(f'상태={status}' in line for line, status in zip(attempts, (400, 429, 200))))
        self.assertTrue(all('시작_UTC=' in line for line in attempts))
        self.assertNotIn('dummy', ' '.join(attempts))

    def test_timeout_and_unknown_model_are_safely_logged(self):
        with patch.object(self.provider, '_http_post', side_effect=requests.Timeout()), \
             self.assertLogs('groq_provider', level='INFO') as logs:
            result = self.provider.complete_json('dummy prompt', models=['untrusted-model'], task='market_intelligence')
        self.assertFalse(result.success)
        attempt = next(line for line in logs.output if '[Groq 시장 분석 HTTP 시도]' in line)
        self.assertIn('모델=other 상태=no_response', attempt)
        self.assertNotIn('untrusted-model', attempt)

    def test_text_retry_and_logging_failure_do_not_change_result(self):
        bad = response(400, {'error': {'code': 'invalid_request_error', 'message': 'unsupported reasoning'}})
        ok = response(200, {'choices': [{'message': {'content': 'hello'}}]})
        with patch.object(self.provider, '_http_post', side_effect=[bad, ok]), \
             patch('groq_provider.logger.info', side_effect=RuntimeError('log unavailable')):
            result = self.provider.complete_text(
                'dummy', models=['openai/gpt-oss-20b'], task='market_intelligence',
            )
        self.assertTrue(result.success)
        self.assertEqual(result.value, 'hello')

    def test_unrelated_task_does_not_emit_market_attempt_log(self):
        ok = response(200, {'choices': [{'message': {'content': 'hello'}}]})
        with patch.object(self.provider, '_http_post', return_value=ok), patch('groq_provider.logger.info') as info:
            result = self.provider.complete_text('dummy', models=['openai/gpt-oss-20b'], task='daily_report')
        self.assertTrue(result.success)
        self.assertFalse(any('[Groq 시장 분석 HTTP 시도]' in str(call) for call in info.call_args_list))


if __name__ == '__main__':
    unittest.main()
