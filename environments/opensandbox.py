"""在一个临时 OpenSandbox 中运行本次任务的 Bash 调用。"""

import base64
import hashlib
import shlex
import time
from datetime import timedelta
from textwrap import dedent
from uuid import uuid4

from opensandbox import SandboxManagerSync, SandboxSync
from opensandbox.config import ConnectionConfigSync
from opensandbox.exceptions import SandboxApiException, SandboxException
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.execd_sync import ExecutionHandlersSync
from opensandbox.transport.retry import RetryPolicy

from agent_app.config.settings import Settings
from agent_app.environments import check_bash_submission
from agent_app.sandbox_client import SandboxError, SandboxTransportError
from agent_app.sandbox_contract import MAX_INPUT_BYTES, MAX_REPORT_BYTES, input_path
from agent_app.sandbox_file_commands import READ_REPORT, WRITE_INPUT
from agent_app.utils.trace import Trace


WORKSPACE = "/workspace"
OUTPUT_LIMIT = 16 * 1024

# execd 的超时和其他信号终止共用退出码 -1。命令组内的计时器在发送信号前写出可核对的标记。
DEADLINE_SCRIPT = dedent("""\
    import os
    import signal
    import subprocess
    import sys
    import threading

    seconds, marker, command = sys.argv[1:]
    argv = ['/bin/bash', '-c', command]
    if os.getpid() != os.getpgrp():
        os.execv(argv[0], argv)

    process = subprocess.Popen(argv)

    def expire():
        if process.poll() is None:
            try:
                os.write(2, ('\\n' + marker + '\\n').encode('ascii'))
            finally:
                os.killpg(os.getpgrp(), signal.SIGKILL)

    timer = threading.Timer(float(seconds), expire)
    timer.start()
    try:
        code = process.wait()
    finally:
        timer.cancel()
        timer.join()
    if code < 0:
        if -code != signal.SIGKILL:
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    sys.exit(code)
    """)


def collect_output_line(buffer: bytearray, text: str, limit: int) -> None:
    """execd 的 stdout/stderr 事件按行发送，文本不带换行符。"""
    remaining = limit + 1 - len(buffer)
    if remaining:
        buffer.extend((text.encode("utf-8") + b"\n")[:remaining])


def describe_error(error: SandboxException) -> str:
    detail = f"HTTP {error.status_code}, " if isinstance(error, SandboxApiException) and error.status_code else ""
    detail += error.error.code
    if error.request_id:
        detail += f", request_id={error.request_id}"
    return detail


def release_sandbox(base_url: str, sandbox_id: str, *, api_key: str | None) -> None:
    """通过管理接口释放沙箱，工作区执行端点无需在线。"""
    connection = ConnectionConfigSync(domain=base_url, api_key=api_key, retry_policy=RetryPolicy.disabled(),
                                      disable_metrics=True)
    try:
        with SandboxManagerSync.create(connection) as manager:
            manager.kill_sandbox(sandbox_id)
    except SandboxApiException as error:
        if error.status_code != 404:
            raise SandboxError(f"OpenSandbox 释放失败（{describe_error(error)}）") from error
    except SandboxException as error:
        raise SandboxError(f"OpenSandbox 释放失败（{describe_error(error)}）") from error


class OpenSandboxEnvironment:
    def __init__(self, base_url: str, image: str, *, api_key: str | None = None, trace: Trace | None = None,
                 command_timeout_seconds: int = Settings.command_timeout_seconds,
                 sandbox_ttl_seconds: int = Settings.sandbox_ttl_seconds, on_workspace: Trace | None = None):
        self.base_url = base_url
        self.image = image
        self.trace = trace
        self.on_workspace = on_workspace or trace
        self.command_timeout = command_timeout_seconds
        self.sandbox_ttl = timedelta(seconds=sandbox_ttl_seconds)
        self.connection = ConnectionConfigSync(
            domain=base_url, api_key=api_key, request_timeout=timedelta(seconds=max(90, self.command_timeout + 5)),
            retry_policy=RetryPolicy.disabled(), disable_metrics=True,
        )
        self.sandbox: SandboxSync | None = None
        self.session_id: str | None = None
        self.workspace_expires_at: float | None = None
        self.reused_workspace = False
        self.retain_workspace = False

    def start(self, previous: tuple[str, float] | None = None, *, reuse_requested: bool = False) -> None:
        if self.sandbox is not None:
            return
        self.session_id = None
        self.workspace_expires_at = None
        self.reused_workspace = False
        self.retain_workspace = False
        reason = "no_binding" if reuse_requested else "reuse_disabled"
        details = {}
        if previous is not None:
            old_id, expires_at = previous
            details = {"previous_sandbox_id": old_id, "previous_expires_at": expires_at}
            reason = "expired"
            if expires_at > time.time():
                try:
                    reused = self._connect_workspace(old_id, expires_at)
                except SandboxError as error:
                    self._report_workspace("failed", "reconnect_failed", **details, error=str(error))
                    raise
                if reused:
                    self._report_workspace("reuse", "reconnected", **details, sandbox_id=old_id)
                    return
                reason = "remote_not_found"
                details["http_status"] = 404
        self._report_workspace("create", reason, **details)
        self.workspace_expires_at = time.time() + self.sandbox_ttl.total_seconds()
        try:
            self.sandbox = SandboxSync.create(
                self.image, connection_config=self.connection,
                timeout=self.sandbox_ttl, ready_timeout=timedelta(seconds=60),
            )
        except SandboxException as error:
            raise SandboxError(f"OpenSandbox 创建或就绪检查失败（{self.base_url}，{describe_error(error)}）") from error
        self.session_id = self.sandbox.id
        result = self._run(f"mkdir -p {WORKSPACE}/input {WORKSPACE}/output", cwd="/")
        if result["exit_code"] != 0:
            raise SandboxError(f"OpenSandbox 初始化 {WORKSPACE} 失败，退出码 {result['exit_code']}")
        if self.trace:
            self.trace("沙箱就绪", {"backend": "opensandbox", "session_id": self.session_id, "workspace": WORKSPACE,
                                 "expires_at": self.workspace_expires_at})

    def _report_workspace(self, decision: str, reason: str, **details) -> None:
        if self.on_workspace:
            self.on_workspace("工作区决策", {"backend": "opensandbox", "decision": decision, "reason": reason,
                                             "server": self.base_url, "image": self.image, **details})

    def _connect_workspace(self, sandbox_id: str, expires_at: float) -> bool:
        try:
            self.sandbox = SandboxSync.connect(sandbox_id, connection_config=self.connection)
        except SandboxApiException as error:
            if error.status_code == 404:
                return False
            raise SandboxError(f"OpenSandbox 工作区连接失败（{describe_error(error)}）") from error
        except SandboxException as error:
            raise SandboxError(f"OpenSandbox 工作区连接失败（{describe_error(error)}）") from error
        self.session_id = sandbox_id
        self.workspace_expires_at = expires_at
        self.reused_workspace = True
        if self.trace:
            self.trace("沙箱复用", {"backend": "opensandbox", "session_id": sandbox_id, "workspace": WORKSPACE})
        return True

    def _run(self, command: str, *, cwd: str, stdout_limit: int = OUTPUT_LIMIT,
             distinguish_timeout: bool = False) -> dict:
        if self.sandbox is None:
            raise SandboxError("OpenSandbox 会话尚未启动")
        stdout, stderr = bytearray(), bytearray()
        marker = f"__agent_app_deadline_{uuid4().hex}__" if distinguish_timeout else None
        deadline_reached = False

        def collect_stderr(message):
            nonlocal deadline_reached
            if marker is not None and message.text == marker:
                deadline_reached = True
                return
            collect_output_line(stderr, message.text, OUTPUT_LIMIT)

        argv = ["/bin/bash", "-c", command]
        service_timeout = max(self.command_timeout, Settings.command_timeout_seconds)
        if marker is not None:
            argv = ["python3", "-I", "-c", DEADLINE_SCRIPT, str(self.command_timeout), marker, command]
            # execd 在连接断开时仍清理同一个进程组，硬时限给内部标记一点时间送达。
            service_timeout = self.command_timeout + 1
        started = time.monotonic()
        try:
            execution = self.sandbox.commands.run(
                shlex.join(["exec", *argv]),
                opts=RunCommandOpts(working_directory=cwd, timeout=timedelta(seconds=service_timeout)),
                handlers=ExecutionHandlersSync(
                    on_stdout=lambda message: collect_output_line(stdout, message.text, stdout_limit),
                    on_stderr=collect_stderr,
                    skip_accumulation=True,
                ),
            )
        except SandboxException as error:
            raise SandboxTransportError(f"OpenSandbox 命令结果无法确认（{describe_error(error)}）") from error
        return {
            "execution_id": execution.id, "exit_code": execution.exit_code,
            "error": execution.error.name if execution.error else None,
            "deadline_reached": deadline_reached, "duration_ms": round((time.monotonic() - started) * 1000),
            "stdout": stdout[:stdout_limit].decode("utf-8", errors="replace"),
            "stderr": stderr[:OUTPUT_LIMIT].decode("utf-8", errors="replace"),
            "stdout_truncated": len(stdout) > stdout_limit,
            "stderr_truncated": len(stderr) > OUTPUT_LIMIT,
        }

    def upload_file(self, filename: str, content: bytes) -> str:
        path = input_path(filename)
        if len(content) > MAX_INPUT_BYTES:
            raise SandboxError("输入文件超过 1 MiB")
        if self.sandbox is None:
            raise SandboxError("OpenSandbox 会话尚未启动")
        staged = f"/tmp/agent-app-{uuid4().hex}"
        try:
            self.sandbox.files.write_file(staged, content, mode=600)
        except SandboxException as error:
            raise SandboxTransportError(f"OpenSandbox 上传失败（{describe_error(error)}）：{filename}") from error
        command = shlex.join(["exec", "python3", "-I", "-c", WRITE_INPUT, filename, staged, str(MAX_INPUT_BYTES)])
        result = self._run(command, cwd="/")
        if result["exit_code"] is None:
            raise SandboxTransportError(f"OpenSandbox 上传结果无法确认：{filename}")
        if result["exit_code"] != 0:
            raise SandboxError(f"无法把文件保存到沙箱输入目录：{filename}")
        if self.trace:
            self.trace("沙箱输入", {"backend": "opensandbox", "session_id": self.session_id,
                                  "filename": filename, "path": path, "size_bytes": len(content)})
        return path

    def read_output_file(self, filename: str) -> bytes:
        input_path(filename)
        command = shlex.join(["exec", "python3", "-I", "-c", READ_REPORT, str(MAX_REPORT_BYTES), filename, "--base64"])
        result = self._run(command, cwd="/", stdout_limit=2 * MAX_REPORT_BYTES)
        if result["exit_code"] is None:
            raise SandboxTransportError(f"OpenSandbox 输出读取结果无法确认：{filename}")
        if result["exit_code"] != 0:
            detail = {
                "report-missing": "沙箱输出目录中找不到文件",
                "report-not-regular": "报告必须是输出目录中的普通文件",
                "report-too-large": "报告超过 1 MiB",
            }.get(result["stderr"].strip(), "读取沙箱报告失败")
            raise SandboxError(f"{detail}：{filename}")
        expected, _, encoded = result["stdout"].partition("\n")
        try:
            content = base64.b64decode("".join(encoded.splitlines()), validate=True)
        except ValueError as error:
            raise SandboxError(f"文件传输格式无效：{filename}") from error
        if (result["stdout_truncated"] or len(content) > MAX_REPORT_BYTES
                or hashlib.sha256(content).hexdigest() != expected):
            raise SandboxError(f"文件传输不完整：{filename}")
        return content

    def execute(self, action: dict, cwd: str = "") -> dict:
        if action.get("name", "bash") != "bash":
            return {"output": "", "returncode": 1, "exception_info": "未知工具", "extra": {"sandbox_state": "rejected"}}
        command = action.get("command")
        if cwd or not isinstance(command, str) or not command.strip() or "\x00" in command:
            return {"output": "", "returncode": None, "exception_info": "请在 /workspace 提交非空的 Bash 命令",
                    "extra": {"sandbox_state": "rejected"}}

        diagnostic = {"backend": "opensandbox", "session_id": self.session_id,
                      "tool_call_id": action.get("tool_call_id"), "timeout_seconds": self.command_timeout}
        if self.trace:
            self.trace("沙箱命令", {**diagnostic, "command": command})
        try:
            result = self._run(command, cwd=WORKSPACE, distinguish_timeout=True)
        except SandboxTransportError as error:
            if self.trace:
                self.trace("沙箱结果", {**diagnostic, "state": "unknown", "error": str(error), "exit_code": None})
            raise
        returncode = result["exit_code"]
        if returncode is None:
            state = "unknown"
        elif result["deadline_reached"]:
            state = "timed_out"
        elif returncode < 0:
            state = "terminated"
        else:
            state = "failed" if returncode else "succeeded"
        if self.trace:
            self.trace("沙箱结果", {**diagnostic, **result, "state": state})
        if returncode is None:
            detail = result["error"] or "缺少退出码"
            raise SandboxTransportError(f"OpenSandbox 命令结果无法确认（execution_id={result['execution_id']}，{detail}）")

        stdout, stderr = result["stdout"], result["stderr"]
        if not result["stdout_truncated"]:
            check_bash_submission(command, stdout, returncode)
        output = stdout
        if result["stdout_truncated"]:
            output += "\n[stdout truncated]\n"
        if stderr:
            output += f"\n[stderr]\n{stderr}"
        if result["stderr_truncated"]:
            output += "\n[stderr truncated]\n"
        issue = {"timed_out": f"沙箱命令运行超过 {self.command_timeout} 秒，已终止命令进程组。",
                 "terminated": "沙箱命令被信号终止。"}.get(state, "")
        return {"output": output, "returncode": returncode, "exception_info": issue,
                "extra": {"execution_id": result["execution_id"], "sandbox_state": state}}

    def close(self) -> None:
        sandbox, self.sandbox = self.sandbox, None
        if sandbox is None:
            return
        if self.retain_workspace:
            sandbox.close()
            if self.trace:
                self.trace("沙箱保留", {"backend": "opensandbox", "session_id": self.session_id,
                                        "expires_at": self.workspace_expires_at})
            return
        try:
            sandbox.destroy()
        except SandboxApiException as error:
            if error.status_code != 404:
                raise SandboxError(f"OpenSandbox 释放失败（{describe_error(error)}）") from error
        except SandboxException as error:
            raise SandboxError(f"OpenSandbox 释放失败（{describe_error(error)}）") from error
        if self.trace:
            self.trace("沙箱释放", {"backend": "opensandbox", "session_id": self.session_id})

    def get_template_vars(self, **kwargs) -> dict:
        return {"execution_location": f"an OpenSandbox sandbox starting in {WORKSPACE}",
                "fresh_workspace": not self.reused_workspace, **kwargs}

    def serialize(self) -> dict:
        return {"info": {"sandbox": {"backend": "opensandbox", "session_id": self.session_id, "base_url": self.base_url}}}
