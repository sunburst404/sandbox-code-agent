"""验证文件选择和多个模型工具调用的边界。"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent_app.agents.default import DefaultAgent
from agent_app.exceptions import Submitted
from agent_app.file_tools import FileTools
from agent_app.models.utils.actions_toolcall import format_toolcall_observation_messages, parse_toolcall_actions


class FakeSandbox:
    trace = None

    def __init__(self):
        self.uploaded = []
        self.commands = []

    def upload_file(self, filename, content):
        self.uploaded.append((filename, content))
        return '/workspace/input/' + filename

    def publish_file(self, filename):
        return {'artifact_id': 'a' * 32, 'filename': filename, 'size_bytes': 6}

    def download_report(self, artifact_id):
        return b'result'

    def execute(self, action):
        self.commands.append(action.get('command'))
        return {'output': 'ok', 'returncode': 0, 'exception_info': ''}

    def get_template_vars(self):
        return {}

    def serialize(self):
        return {}


class FakeConversation:
    def __init__(self):
        self.artifacts = []

    def add_artifact(self, artifact_id, filename):
        self.artifacts.append((artifact_id, filename))


class FileToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.inputs = root / 'inputs'
        self.output = root / 'output'
        self.inputs.mkdir()
        (self.inputs / 'sales.csv').write_text('10')
        (self.inputs / 'inventory.csv').write_text('20')
        (self.inputs / 'link').symlink_to(self.inputs / 'sales.csv')
        self.env = FakeSandbox()
        self.conversation = FakeConversation()
        self.tools = FileTools(self.env, self.conversation, self.inputs, self.output)

    def test_select_one_and_publish_without_overwriting(self):
        result = self.tools.list_inputs()['files']
        self.assertEqual({item['name'] for item in result}, {'sales.csv', 'inventory.csv'})
        selected = next(item for item in result if item['name'] == 'sales.csv')
        self.tools.upload_input(selected['file_id'])
        self.assertEqual(self.env.uploaded, [('sales.csv', b'10')])
        self.tools.publish_file('summary.txt')
        self.assertEqual((self.output / 'summary.txt').read_bytes(), b'result')
        self.assertEqual(self.conversation.artifacts, [('a' * 32, 'summary.txt')])
        result = self.tools.execute({'name': 'publish_file', 'arguments': {'filename': 'summary.txt'}})
        self.assertEqual(result['returncode'], 1)
        self.assertIn('artifact_id=', result['exception_info'])
        self.assertEqual((self.output / 'summary.txt').read_bytes(), b'result')

    def test_rejects_replaced_file_and_escaping_name(self):
        candidate = next(item for item in self.tools.list_inputs()['files'] if item['name'] == 'sales.csv')
        (self.inputs / 'sales.csv').unlink()
        (self.inputs / 'sales.csv').symlink_to(self.inputs / 'inventory.csv')
        with self.assertRaises(OSError):
            self.tools.upload_input(candidate['file_id'])
        with self.assertRaises(ValueError):
            self.tools.publish_file('../outside')
        self.assertEqual(self.env.uploaded, [])

    def test_multiple_calls_and_submission_have_tool_results(self):
        calls = [SimpleNamespace(id='one', function=SimpleNamespace(name='list_inputs', arguments='{}')),
                 SimpleNamespace(id='two', function=SimpleNamespace(name='submit', arguments=json.dumps({'answer': '  '}))),
                 SimpleNamespace(id='three', function=SimpleNamespace(name='submit', arguments=json.dumps({'answer': '完成\n第二行'}))),
                 SimpleNamespace(id='four', function=SimpleNamespace(name='bash', arguments=json.dumps({'command': 'later'})))]
        actions = parse_toolcall_actions(calls, format_error_template='{{error}}')
        model = SimpleNamespace(get_template_vars=lambda: {}, format_observation_messages=lambda message, outputs, variables:
            format_toolcall_observation_messages(actions=message['extra']['actions'], outputs=outputs,
                                                  observation_template='{{output.output}}'))
        agent = DefaultAgent(model, self.tools, system_template='system', instance_template='{{task}}')
        with self.assertRaises(Submitted) as submitted:
            agent.execute_actions({'extra': {'actions': actions}})
        self.assertEqual(submitted.exception.messages[0]['content'], '完成\n第二行')
        self.assertEqual([m['tool_call_id'] for m in agent.messages], ['one', 'two', 'three', 'four'])
        self.assertEqual(agent.messages[1]['extra']['sandbox_state'], 'rejected')
        self.assertEqual(agent.messages[2]['content'], 'Task submitted.')
        self.assertEqual(agent.messages[3]['extra']['exception_info'], 'action was not executed')
        self.assertEqual(self.env.commands, [])


if __name__ == '__main__':
    unittest.main()
