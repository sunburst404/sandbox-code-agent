"""验证长对话、产物回传和续跑使用同一个持久对话。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_app.__main__ import main
from agent_app.conversation import Conversation
from agent_app.file_tools import FileTools
from agent_app.history import compact_history
from agent_app.run_state import RunCheckpoint, resume_task


class FollowupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "conversation.sqlite3"
        self.config = Path(directory.name) / "agent.yaml"
        self.config.write_text("{}", encoding="utf-8")

    def test_cli_compacts_history_and_saves_the_unmodified_turns(self):
        artifact_id = "a" * 32
        history = []
        for index in range(4):
            tool_id = f"tool-{index}"
            history.extend([
                {"role": "user", "content": f"Complete this user task: task {index}\n\n" + "x" * 2000},
                {"role": "assistant", "tool_calls": [{"id": tool_id}]},
                {"role": "tool", "tool_call_id": tool_id, "content": "data",
                 "extra": {"raw_output": json.dumps({"artifact_id": artifact_id})}},
                {"role": "assistant", "content": "total=30"},
            ])
        compacted = compact_history(history, 1500)
        self.assertEqual(compacted[1:], history[-8:])
        self.assertIn("total=30", compacted[0]["content"])
        self.assertIn(artifact_id, compacted[0]["content"])
        conversation = Conversation(self.database, "demo")
        try:
            conversation.save_messages(history)
        finally:
            conversation.close()

        model = Mock(tools=[])
        model.get_template_vars.return_value = {}
        model.serialize.return_value = {}
        model.format_message.side_effect = lambda **message: message
        received = []

        def query(messages):
            received.extend(messages)
            return {"role": "assistant", "extra": {"actions": [{"name": "submit", "arguments": {"answer": "ok"}}]}}

        model.query.side_effect = query
        model.format_observation_messages.return_value = [{"role": "tool", "content": "Task submitted."}]
        sandbox = Mock(session_id="test-sandbox")
        sandbox.get_template_vars.return_value = {}
        sandbox.serialize.return_value = {}
        args = ["agent-app", "--config", str(self.config), "--conversation", "demo", "--conversation-db", str(self.database),
                "--model", "test/model", "--task", "next", "--history-chars", "1500"]
        with (patch("sys.argv", args), patch("agent_app.models.litellm_model.LitellmModel", return_value=model),
              patch("agent_app.environments.opensandbox.OpenSandboxEnvironment", return_value=sandbox),
              redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as progress):
            self.assertEqual(main(), 0)
        self.assertIn("第 1 轮 · 等待模型", progress.getvalue())
        self.assertIn("工具 'submit'已提交", progress.getvalue())
        sandbox.execute.assert_not_called()
        self.assertNotIn("[进度]", stdout.getvalue())
        self.assertEqual(received[1:-1], compacted)
        self.assertIn("call submit", received[-1]["content"])
        self.assertNotIn("COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT", received[-1]["content"])
        conversation = Conversation(self.database, "demo")
        try:
            saved = conversation.messages()
            self.assertEqual(saved[:len(history)], history)
            self.assertEqual(saved[-1], {"role": "assistant", "content": "ok"})
        finally:
            conversation.close()

    def test_restore_artifact_is_scoped_to_the_current_conversation(self):
        conversation = Conversation(self.database, "demo")
        other = Conversation(self.database, "other")
        try:
            content = b"\x00test\xff"
            artifact_id = conversation.publish_artifact("result.bin", content)["artifact_id"]
            upload = Mock(return_value="/workspace/input/restored.bin")
            sandbox = SimpleNamespace(upload_file=upload, trace=None)
            action = {"name": "restore_artifact", "arguments": {"artifact_id": artifact_id}}
            self.assertEqual(FileTools(sandbox, other, None, None, restore_enabled=True).execute(action)["returncode"], 1)
            upload.assert_not_called()
            self.assertEqual(FileTools(sandbox, conversation, None, None, restore_enabled=True).execute(action)["returncode"], 0)
            upload.assert_called_once_with(f"artifact-{artifact_id}.bin", content)
        finally:
            other.close()
            conversation.close()

    def test_resume_rejects_unknown_tool_without_confirmation(self):
        conversation = Conversation(self.database, "demo")
        try:
            checkpoint = RunCheckpoint(conversation, "run it", inputs=["input.csv"], output=None)
            checkpoint.observe({"name": "bash", "arguments": {"command": "echo hello"}}, None)
            artifact = conversation.publish_artifact("summary.csv", b"result")
            checkpoint.finish("Interrupted")
            resumed = resume_task(conversation, retry_unknown=True)
            self.assertEqual(resumed["inputs"], ["input.csv"])
            self.assertEqual(resumed["artifact_ids"], [artifact["artifact_id"]])
        finally:
            conversation.close()
        args = ["agent-app", "--config", str(self.config), "--conversation", "demo", "--conversation-db", str(self.database),
                "--resume", "--model", "test/model"]
        with patch("sys.argv", args), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(), 1)
        self.assertIn("--retry-unknown", stderr.getvalue())
        args = ["agent-app", "--config", str(self.config), "--conversation", "demo", "--conversation-db",
                str(self.database), "--last-attempt"]
        with patch("sys.argv", args), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["last_tool"]["state"], "started")
