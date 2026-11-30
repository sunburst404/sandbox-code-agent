"""验证提交后的副作用可诊断和单独恢复。"""

import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from agent_app.__main__ import main
from agent_app.config.settings import SettingsError, load_settings
from agent_app.conversation import Conversation
from agent_app.run_state import RunCheckpoint
from agent_app.sandbox_client import SandboxError


class RuntimeStatesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "conversation.sqlite3"
        self.config = self.root / "agent.yaml"
        self.config.write_text("model: openai/gpt-4o-mini\nmodel_timeout_seconds: 7\n", encoding="utf-8")

    def cli(self, *arguments, expected=0):
        argv = ["agent-app", "--config", str(self.config), "--conversation-db", str(self.database), *arguments]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(), expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_submitted_task_survives_export_and_cleanup_failures(self):
        output = self.root / "summary.txt"

        def read_report(_):
            output.write_bytes(b"another process created this file")
            return b"total=30\n"

        sandbox = Mock(session_id="test-sandbox", trace=None)
        sandbox.read_output_file.side_effect = read_report
        sandbox.close.side_effect = SandboxError("temporary cleanup failure")
        agent = Mock(messages=[])
        agent.run.return_value = {"exit_status": "Submitted", "submission": "total=30"}
        with (patch("agent_app.agents.default.DefaultAgent", return_value=agent),
              patch("agent_app.environments.opensandbox.OpenSandboxEnvironment", return_value=sandbox)):
            stdout, _ = self.cli("--conversation", "demo", "--task", "sum", "--output", str(output), expected=1)
        self.assertIn("状态：Submitted", stdout)
        self.assertIn("产物交付：failed", stdout)
        self.assertIn("沙箱清理：failed", stdout)
        sandbox.close.assert_called_once()

        state = json.loads(self.cli("--conversation", "demo", "--last-attempt")[0])
        self.assertEqual(state["submission"], "total=30")
        artifact_id, = state["artifact_ids"]
        self.assertEqual(state["delivery"]["files"][0]["artifact_id"], artifact_id)
        self.assertEqual(state["cleanup"]["sandbox_id"], "test-sandbox")
        _, error = self.cli("--conversation", "demo", "--resume", expected=1)
        self.assertIn("上次任务已提交", error)

        failed_run_id = state["run_id"]
        with patch("agent_app.environments.opensandbox.release_sandbox") as release:
            self.cli("--conversation", "demo", "--retry-cleanup", "--opensandbox-url", "http://127.0.0.1:1", expected=1)
            release.assert_not_called()
            self.cli("--conversation", "demo", "--retry-cleanup")
            release.assert_called_once_with("http://127.0.0.1:18088", "test-sandbox", api_key=None)
        conversation = Conversation(self.database, "demo")
        try:
            latest = RunCheckpoint(conversation, "newer task", inputs=[], output=None)
            latest.finish("Submitted")
        finally:
            conversation.close()

        recovery = self.root / "recovery"
        self.cli("--conversation", "demo", "--output-dir", str(recovery), "--download-artifact", artifact_id)
        self.assertEqual((recovery / output.name).read_bytes(), b"total=30\n")
        self.assertEqual(output.read_bytes(), b"another process created this file")
        state = json.loads(self.cli("--conversation", "demo", "--show-run", failed_run_id)[0])
        self.assertEqual((state["status"], state["delivery"]["status"], state["cleanup"]["status"]),
                         ("Submitted", "delivered", "released"))
        current = json.loads(self.cli("--conversation", "demo", "--last-attempt")[0])
        self.assertEqual(current["run_id"], latest.run_id)

    def test_lists_existing_conversations_and_releases_only_the_retained_workspace(self):
        self.assertEqual(self.cli("--list-conversations")[0], "")
        self.cli("--conversation", "unknown", "--show-conversation", expected=1)
        self.assertFalse(self.database.exists())
        conversation = Conversation(self.database, "demo")
        try:
            conversation.bindings(self.root, self.root / "output")
            conversation.save_messages([{"role": "assistant", "content": "kept"}])
            conversation.save_workspace("http://127.0.0.1:18088", "python:3.12-slim", "kept", time.time() + 600)
        finally:
            conversation.close()
        self.assertEqual(self.cli("--list-conversations")[0], "demo\n")
        details = json.loads(self.cli("--conversation", "demo", "--show-conversation")[0])
        self.assertEqual(details["input_dir"], str(self.root))
        self.assertEqual(details["workspace"]["status"], "retained")
        self.assertIn("+00:00", details["workspace"]["expires_at"])
        with patch("agent_app.environments.opensandbox.release_sandbox") as release:
            self.cli("--conversation", "demo", "--release-workspace")
            self.cli("--conversation", "demo", "--release-workspace")
            release.assert_called_once_with("http://127.0.0.1:18088", "kept", api_key=None)
        details = json.loads(self.cli("--conversation", "demo", "--show-conversation")[0])
        self.assertIsNone(details["workspace"])
        conversation = Conversation(self.database, "demo")
        try:
            self.assertEqual(conversation.messages(), [{"role": "assistant", "content": "kept"}])
        finally:
            conversation.close()

    def test_configured_model_timeout_marks_task_and_cleans_up_without_retry(self):
        from litellm.exceptions import Timeout

        sandbox = Mock(session_id="test-sandbox", trace=None)
        sandbox.get_template_vars.return_value = {}
        sandbox.serialize.return_value = {}
        with (patch("agent_app.models.litellm_model.litellm.completion",
                    side_effect=Timeout("timeout", "gpt-4o-mini", "openai")) as completion,
              patch("agent_app.environments.opensandbox.OpenSandboxEnvironment", return_value=sandbox)):
            _, error = self.cli("--conversation", "demo", "--task", "wait", "--output", str(self.root / "report.txt"), expected=1)
        completion.assert_called_once()
        self.assertEqual(completion.call_args.kwargs["timeout"], 7)
        self.assertEqual(completion.call_args.kwargs["num_retries"], 0)
        self.assertIn("模型请求超时", error)
        state = json.loads(self.cli("--conversation", "demo", "--last-attempt")[0])
        self.assertEqual((state["status"], state["delivery"]["status"], state["cleanup"]["status"]),
                         ("ModelTimeout", "skipped", "released"))

    def test_rejects_invalid_timeout_settings(self):
        for field, value in (("command_timeout_seconds", "false"), ("sandbox_ttl_seconds", "59"),
                             ("model_timeout_seconds", "0"), ("command_timeout_seconds", "600")):
            with self.subTest(field=field, value=value):
                self.config.write_text(f"{field}: {value}\n", encoding="utf-8")
                with self.assertRaisesRegex(SettingsError, field):
                    load_settings(self.config)

    def test_legacy_attempt_and_interrupted_run_stay_queryable_after_new_runs(self):
        conversation = Conversation(self.database, "demo")
        try:
            legacy_artifact = conversation.publish_artifact("legacy.txt", b"earlier")["artifact_id"]
        finally:
            conversation.close()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO last_attempts VALUES (?, ?)", ("demo", json.dumps({
                "task": "previous version", "status": "Submitted", "existing_artifact_ids": [], "last_tool": None,
            })))

        legacy, = json.loads(self.cli("--conversation", "demo", "--list-runs")[0])
        self.assertIsNone(legacy["started_at"])
        self.assertEqual(legacy["status"], "Submitted")
        conversation = Conversation(self.database, "demo")
        try:
            interrupted = RunCheckpoint(conversation, "first new run", inputs=[], output=None)
            interrupted.set_workspace({"decision": "create", "reason": "no_binding", "sandbox_id": "first-box"})
            first_id = conversation.publish_artifact("first.txt", b"first")["artifact_id"]
            latest = RunCheckpoint(conversation, "second new run", inputs=[], output=None, resumed_from=interrupted.run_id)
            latest.set_workspace({"decision": "reuse", "reason": "reconnected", "sandbox_id": "first-box"})
            second_id = conversation.publish_artifact("second.txt", b"second")["artifact_id"]
            latest.finish("Submitted")
        finally:
            conversation.close()
        other = Conversation(self.database, "other")
        other.close()

        summaries = json.loads(self.cli("--conversation", "demo", "--list-runs")[0])
        self.assertEqual([r["run_id"] for r in summaries], [latest.run_id, interrupted.run_id, legacy["run_id"]])
        self.assertEqual([r["status"] for r in summaries], ["Submitted", "Interrupted", "Submitted"])
        self.assertEqual(summaries[0]["task_preview"], "second new run")
        self.assertEqual(summaries[1]["workspace"]["reason"], "no_binding")
        for run_id, artifact_id in ((latest.run_id, second_id), (interrupted.run_id, first_id),
                                    (legacy["run_id"], legacy_artifact)):
            state = json.loads(self.cli("--conversation", "demo", "--show-run", run_id)[0])
            self.assertEqual(state["artifact_ids"], [artifact_id])
        current = json.loads(self.cli("--conversation", "demo", "--last-attempt")[0])
        self.assertEqual((current["run_id"], current["resumed_from"]), (latest.run_id, interrupted.run_id))
        self.cli("--conversation", "other", "--show-run", latest.run_id, expected=1)
