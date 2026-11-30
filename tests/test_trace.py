"""验证 JSON 日志覆盖和密钥脱敏。"""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agent_app.utils.trace import JsonTrace
from agent_app.utils.progress import RunProgress


class JsonTraceTest(unittest.TestCase):
    def test_overwrites_with_valid_json_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'EXAMPLE_API_KEY': 'env-secret-abc'}):
            path = Path(directory) / 'trace.json'
            path.write_text('previous content')
            trace = JsonTrace(path, api_key='custom-secret-value')
            mutable = {'command': 'echo custom-secret-value env-secret-abc', 'api_key': 'hidden'}
            trace('模型请求', mutable)
            mutable['command'] = 'changed after event'
            trace('沙箱结果', {'status': 'succeeded', 'stdout': 'Bearer abcdefghijkl'})
            trace.write()
            content = path.read_text()
            record = json.loads(content)
            self.assertEqual([event['event'] for event in record['events']], ['模型请求', '沙箱结果'])
            self.assertIsNotNone(datetime.fromisoformat(record['events'][0]['timestamp']).tzinfo)
            self.assertNotIn('previous content', content)
            self.assertNotIn('custom-secret-value', content)
            self.assertNotIn('env-secret-abc', content)
            self.assertNotIn('abcdefghijkl', content)
            self.assertNotIn('changed after event', content)
            self.assertNotIn('api_key', record['events'][0]['data'])

    def test_disabled_terminal_progress_still_records_timing(self):
        trace = JsonTrace(Path('trace.json'))
        progress = RunProgress(enabled=False, trace=trace)
        with redirect_stderr(StringIO()) as output:
            progress('工具执行结果', {'round': 1, 'tool': 'bash', 'duration_ms': 10200, 'status': 'timed_out', 'exit_code': -1})
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(trace.events[0]['data']['status'], 'timed_out')
        self.assertEqual(trace.events[0]['data']['duration_ms'], 10200)


if __name__ == '__main__':
    unittest.main()
