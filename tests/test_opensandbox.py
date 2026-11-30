"""验证 OpenSandbox 的提交协议和工作区复用。"""

import shlex
import time
import unittest
from datetime import timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_app.environments import SUBMISSION_MARKER
from agent_app.exceptions import Submitted
from agent_app.sandbox_client import SandboxError


@unittest.skipUnless(find_spec("opensandbox"), "需要 OpenSandbox SDK")
class OpenSandboxTest(unittest.TestCase):
    def test_line_events_preserve_the_final_answer(self):
        from opensandbox.models.execd import Execution, OutputMessage

        from agent_app.environments.opensandbox import OpenSandboxEnvironment

        def run(command, *, opts, handlers):
            for line in (SUBMISSION_MARKER, "工作目录：/workspace", "", "文件内容：hello"):
                handlers.on_stdout(OutputMessage(text=line, timestamp=0))
            return Execution(id="test", exit_code=0)

        env = OpenSandboxEnvironment("http://127.0.0.1:18088", "python:3.12-slim")
        env.sandbox = SimpleNamespace(commands=SimpleNamespace(run=Mock(side_effect=run)))
        with self.assertRaises(Submitted) as submitted:
            env.execute({"command": f"printf '%s\\n' {SUBMISSION_MARKER} '工作目录：/workspace\n\n文件内容：hello'"})
        self.assertEqual(submitted.exception.messages[0]["content"], "工作目录：/workspace\n\n文件内容：hello\n")

    def test_retained_workspace_is_replaced_after_remote_deletion(self):
        from opensandbox import SandboxSync
        from opensandbox.exceptions import SandboxApiException

        from agent_app.environments.opensandbox import OpenSandboxEnvironment

        decisions = Mock()
        env = OpenSandboxEnvironment("http://127.0.0.1:18088", "python:3.12-slim", sandbox_ttl_seconds=120,
                                     on_workspace=decisions)
        previous = "old", time.time() + 120
        original, replacement = Mock(id="old"), Mock(id="new")
        with (patch.object(SandboxSync, "connect", side_effect=[original, SandboxApiException(status_code=404)]),
              patch.object(SandboxSync, "create", return_value=replacement) as create,
              patch.object(env, "_run", return_value={"exit_code": 0})):
            env.start(previous)
            self.assertTrue(env.reused_workspace)
            self.assertEqual(decisions.call_args.args[1]["decision"], "reuse")
            self.assertEqual(decisions.call_args.args[1]["sandbox_id"], "old")
            env.retain_workspace = True
            env.close()
            original.close.assert_called_once()
            original.destroy.assert_not_called()

            env.start(previous)
            self.assertEqual(env.session_id, "new")
            self.assertFalse(env.reused_workspace)
            details = decisions.call_args.args[1]
            self.assertEqual((details["reason"], details["previous_sandbox_id"], details["http_status"]),
                             ("remote_not_found", "old", 404))
            self.assertEqual(create.call_args.kwargs["timeout"], timedelta(seconds=120))
            env.close()
            replacement.destroy.assert_called_once()

    def test_workspace_creation_reasons_and_reconnect_errors(self):
        from opensandbox import SandboxSync
        from opensandbox.exceptions import SandboxApiException

        from agent_app.environments.opensandbox import OpenSandboxEnvironment

        trace = Mock()
        env = OpenSandboxEnvironment("http://127.0.0.1:18088", "python:3.12-slim", trace=trace)
        with (patch.object(SandboxSync, "connect", side_effect=SandboxApiException(status_code=403)) as connect,
              patch.object(SandboxSync, "create", return_value=Mock(id="new")) as create,
              patch.object(env, "_run", return_value={"exit_code": 0})):
            for previous, requested, reason in ((None, False, "reuse_disabled"), (None, True, "no_binding"),
                                                (("old", time.time() - 60), True, "expired")):
                env.start(previous, reuse_requested=requested)
                event, ready = trace.call_args_list[-2:]
                self.assertEqual(event.args[0], "工作区决策")
                self.assertEqual(event.args[1]["reason"], reason)
                self.assertEqual(ready.args[0], "沙箱就绪")
                env.close()
            connect.assert_not_called()
            with self.assertRaises(SandboxError):
                env.start(("old", time.time() + 120), reuse_requested=True)
            self.assertEqual(trace.call_args.args[1]["reason"], "reconnect_failed")
            self.assertEqual(create.call_count, 3)

    def test_only_a_deadline_marker_classifies_signal_termination_as_timeout(self):
        from opensandbox.models.execd import Execution, OutputMessage

        from agent_app.environments.opensandbox import OpenSandboxEnvironment

        env = OpenSandboxEnvironment("http://127.0.0.1:18088", "python:3.12-slim", command_timeout_seconds=3)

        def run(command, *, opts, handlers):
            seconds, marker, bash_command = shlex.split(command)[-3:]
            self.assertEqual(seconds, "3")
            self.assertEqual(opts.timeout, timedelta(seconds=4))
            handlers.on_stderr(OutputMessage(text="before exit", timestamp=0))
            if bash_command == "sleep 60":
                handlers.on_stderr(OutputMessage(text=marker, timestamp=0))
            return Execution(id="test", exit_code=-1)

        env.sandbox = SimpleNamespace(commands=SimpleNamespace(run=run))
        timed_out = env.execute({"command": "sleep 60"})
        terminated = env.execute({"command": "kill -TERM $$"})
        self.assertEqual(timed_out["extra"]["sandbox_state"], "timed_out")
        self.assertIn("超过 3 秒", timed_out["exception_info"])
        self.assertEqual(terminated["extra"]["sandbox_state"], "terminated")
        self.assertEqual(timed_out["returncode"], terminated["returncode"])
        self.assertIn("before exit", timed_out["output"])
        self.assertNotIn("__agent_app_deadline", timed_out["output"])
