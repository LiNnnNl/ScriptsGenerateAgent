import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src.llm_json_client import LLMJsonClient


class LLMJsonClientTests(unittest.TestCase):
    def test_ark_sends_thinking_disabled_and_accepts_valid_json(self):
        def open_response(url, *, json, headers):
            # Reproduce a service that returns only reasoning without the Ark setting.
            content = '{"groups": [], "singles": []}' if json.get('thinking') == {'type': 'disabled'} else ''
            response = {'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}
            return Mock(json=Mock(return_value=response))

        env = {'API_KEY': 'test-only', 'BASE_URL': 'https://ark.cn-beijing.volces.com/api/v3'}
        with patch.dict(os.environ, env, clear=True), \
                patch('src.llm_json_client.httpx.Client.post', side_effect=open_response) as request, \
                patch('src.llm_json_client.time.sleep'):
            self.assertEqual({'groups': [], 'singles': []}, LLMJsonClient().complete_json('分组', {}))
        request.assert_called_once()

    def test_ark_thinking_override_is_respected(self):
        env = {'API_KEY': 'test-only', 'BASE_URL': 'https://ark.cn-beijing.volces.com/api/v3',
               'STRUCTURED_MODEL_THINKING': 'enabled'}
        response = Mock(json=Mock(return_value={'choices': [{'finish_reason': 'stop', 'message': {'content': '{}'}}]}))
        with patch.dict(os.environ, env, clear=True), \
                patch('src.llm_json_client.httpx.Client.post', return_value=response) as request:
            LLMJsonClient().complete_json('分组', {})
        self.assertEqual({'type': 'enabled'}, request.call_args.kwargs['json']['thinking'])

    def test_empty_truncated_reply_keeps_length_reason_without_logging_reasoning(self):
        env = {'API_KEY': 'test-only', 'BASE_URL': 'https://ark.cn-beijing.volces.com/api/v3'}
        body = {'choices': [{'finish_reason': 'length', 'message': {'content': None, 'reasoning_content': 'hidden'}}]}
        with patch.dict(os.environ, env, clear=True), \
                patch('src.llm_json_client.httpx.Client.post', return_value=Mock(json=Mock(return_value=body))):
            client = LLMJsonClient()
            client.retries = 1
            with self.assertLogs('src.llm_json_client', level='WARNING') as logs, \
                    self.assertRaisesRegex(RuntimeError, '长度限制.*finish_reason=length'):
                client.complete_json('分组', {})
        self.assertIn('reasoning_chars=6', logs.output[0])
        self.assertNotIn('hidden', logs.output[0])
