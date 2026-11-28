"""Agent 客户端只依赖 HTTP，并保留执行结果未知时的语义。"""

import unittest
from unittest.mock import patch

from agent_app.sandbox_client import SandboxClient, SandboxError, SandboxTransportError


class SandboxClientTest(unittest.TestCase):
    def test_query_after_lost_response_does_not_resubmit(self):
        client = SandboxClient('http://localhost:18089')
        with patch.object(client, 'request', side_effect=[SandboxTransportError('连接中断'),
                                                          (200, {'state': 'succeeded'})]) as request:
            self.assertEqual(client.execute('/sandboxes/demo', 'run-1', 'echo hi'),
                             (200, {'state': 'succeeded'}))
        self.assertEqual([call.args[:2] for call in request.call_args_list], [
            ('POST', '/sandboxes/demo/commands'), ('GET', '/sandboxes/demo/executions/run-1'),
        ])

    def test_missing_result_reports_unknown_without_resubmitting(self):
        client = SandboxClient('http://127.0.0.1:18089')
        with patch.object(client, 'request', side_effect=[SandboxTransportError('连接中断'), (404, {})]) as request:
            with self.assertRaisesRegex(SandboxError, '结果未知.*run-1'):
                client.execute('/sandboxes/demo', 'run-1', 'echo hi')
        self.assertEqual(request.call_count, 2)

    def test_rejects_unsupported_address(self):
        for value in ('https://example.com', 'http://example.com', 'http://127.0.0.1:0', 'http://localhost:18089/path',
                      'http://user@localhost:18089'):
            with self.subTest(value=value), self.assertRaises(SandboxError):
                SandboxClient(value)


if __name__ == '__main__':
    unittest.main()
