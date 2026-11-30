"""将模型的 Bash 动作转发给本机 Docker 沙箱服务。"""

import re
from urllib.parse import quote
from uuid import uuid4

from agent_app.environments import check_bash_submission
from agent_app.sandbox_client import SandboxClient, SandboxError, SandboxExecutionError
from agent_app.sandbox_contract import ARTIFACT_ID_PATTERN, input_path
from agent_app.utils.trace import Trace


class SandboxEnvironment:
    def __init__(self, base_url: str | int, session_id: str | None, *, trace: Trace | None = None):
        if session_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", session_id):
            raise SandboxError("--session-id 需要 1 至 64 个字符，以英文字母或数字开头")
        self.client = SandboxClient(base_url)
        self.trace = trace
        self.session_id = session_id or uuid4().hex
        self.session_path = f"/sandboxes/{self.session_id}"
        self.release_on_exit = session_id is None
        self.open_requested = False

    def start(self) -> None:
        """在模型调用前申请或复用容器。"""
        self.open_requested = True
        status, result = self.client.request("POST", "/sandboxes", {"session_id": self.session_id})
        if status != 200 or result.get("state") != "ready":
            detail = result.get("error") or result.get("infrastructure_error") or result.get("state")
            raise SandboxError(f"沙箱未就绪（HTTP {status}）：{detail}")
        if self.trace:
            self.trace("沙箱就绪", result)

    def upload_file(self, filename: str, content: bytes) -> str:
        """按原文件名将文件字节传进沙箱输入目录。"""
        expected = input_path(filename)
        url = f"{self.session_path}/input/{quote(filename, safe='')}"
        status, result = self.client.request("POST", url, content, content_type="application/octet-stream")
        if status != 200 or result.get("path") != expected:
            detail = result.get("error") or result.get("infrastructure_error") or "没有确认输入路径"
            raise SandboxError(f"上传文件失败（HTTP {status}）：{filename}，{detail}")
        if self.trace:
            self.trace("沙箱输入", result)
        return expected

    def publish_report(self) -> str:
        """将报告发布到容器外，并返回用于下载的产物 ID。"""
        status, result = self.client.request("POST", f"{self.session_path}/artifacts")
        artifact_id = result.get("artifact_id")
        if status != 201 or not isinstance(artifact_id, str) or not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
            detail = result.get("error") or result.get("infrastructure_error") or "没有取得有效的产物 ID"
            raise SandboxError(f"发布报告失败（HTTP {status}）：{detail}")
        if self.trace:
            self.trace("沙箱产物", result)
        return artifact_id

    def publish_file(self, filename: str) -> dict:
        """发布沙箱输出目录中的指定文件。"""
        status, result = self.client.request("POST", f"{self.session_path}/artifacts/files", {"filename": filename})
        artifact_id = result.get("artifact_id")
        if status != 201 or not isinstance(artifact_id, str) or not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
            detail = result.get("error") or result.get("infrastructure_error") or "没有取得有效的产物 ID"
            raise SandboxError(f"发布文件失败（HTTP {status}）：{detail}")
        if self.trace:
            self.trace("沙箱产物", result)
        return result

    def download_report(self, artifact_id: str) -> bytes:
        """下载这个会话下的报告副本。"""
        return self.client.download(f"{self.session_path}/artifacts/{artifact_id}")

    def close(self) -> None:
        """任务结束后释放本次运行自动申请的沙箱。"""
        if self.release_on_exit and self.open_requested:
            self.release()

    def release(self) -> None:
        status, result = self.client.request("DELETE", self.session_path)
        if status != 200 or not result.get("released"):
            detail = result.get("error") or result.get("infrastructure_error")
            raise SandboxError(f"释放沙箱失败（HTTP {status}）：{detail}")
        if self.trace:
            self.trace("沙箱释放", result)

    def execute(self, action: dict, cwd: str = "") -> dict:
        """在会话容器里执行一条命令，并转换为模型可读的观察。"""
        if action.get("name", "bash") != "bash":
            return {"output": "", "returncode": 1, "exception_info": "未知工具"}
        command = action.get("command")
        if cwd or not isinstance(command, str) or not command.strip() or "\x00" in command:
            return {"output": "", "returncode": None, "exception_info": "请在 /workspace 提交非空的 Bash 命令"}

        execution_id = uuid4().hex
        if self.trace:
            self.trace("沙箱命令", {"execution_id": execution_id, "tool_call_id": action.get("tool_call_id"), "command": command})
        status, result = self.client.execute(self.session_path, execution_id, command)
        if self.trace:
            self.trace("沙箱结果", {"http_status": status, "execution_id": execution_id, **result})
        state = result.get("state")
        detail = result.get("infrastructure_error") or result.get("error")
        if status in {400, 413}:
            return {"output": "", "returncode": None, "exception_info": detail or f"HTTP {status}",
                    "extra": {"sandbox_state": "rejected", "execution_id": execution_id}}
        if status != 200 or state not in {"succeeded", "failed"}:
            outcome = ": ".join(str(value) for value in (state, detail) if value)
            diagnostic = {"timed_out": "timed_out", "running": "unknown", "interrupted": "unknown"}.get(state, "error")
            raise SandboxExecutionError(f"沙箱命令未完成（HTTP {status}，execution_id={execution_id}）：{outcome}",
                                        state=diagnostic, execution_id=execution_id)

        stdout, stderr, returncode = result["stdout"], result["stderr"], result["exit_code"]
        if not result.get("stdout_truncated"):
            check_bash_submission(command, stdout, returncode)
        output = stdout
        if result.get("stdout_truncated"):
            output += "\n[stdout truncated]\n"
        if stderr:
            output += f"\n[stderr]\n{stderr}"
        if result.get("stderr_truncated"):
            output += "\n[stderr truncated]\n"
        return {"output": output, "returncode": returncode, "exception_info": "",
                "extra": {"execution_id": execution_id, "sandbox_state": state}}

    def get_template_vars(self, **kwargs) -> dict:
        """告知模型命令执行的位置。"""
        return {"execution_location": "a Docker sandbox starting in /workspace", **kwargs}

    def serialize(self) -> dict:
        """记录用于本次任务的沙箱会话。"""
        return {"info": {"sandbox": {"session_id": self.session_id, "base_url": self.client.base_url}}}
