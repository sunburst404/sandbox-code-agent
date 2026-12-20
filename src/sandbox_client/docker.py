"""将模型的 Bash 动作转发给本机 Docker 沙箱服务。"""

from urllib.parse import urlencode
from uuid import uuid4

from sandbox_client.submission import check_bash_submission
from sandbox_client.http import SandboxClient, SandboxError, SandboxExecutionError, SandboxTransportError
from sandbox_common.contract import ID_PATTERN, WORKSPACE_ROOT, input_path, output_path
from collections.abc import Callable

Trace = Callable[[str, dict], None]


class SandboxEnvironment:
    def __init__(self, base_url: str | int, session_id: str | None, *, trace: Trace | None = None, client=None):
        if session_id is not None and not ID_PATTERN.fullmatch(session_id):
            raise SandboxError("--session-id 需要 1 至 64 个字符，以英文字母或数字开头")
        self.client = client or SandboxClient(base_url)
        self.uploaded_bytes = 0
        self.trace = trace
        self.session_id = session_id or uuid4().hex
        self.session_path = f"/sandboxes/{self.session_id}"
        self.release_on_exit = session_id is None
        self.environment = {}
        self.open_requested = False
        self.timeout_workspace_state = None

    def start(self) -> None:
        """在模型调用前申请或复用容器。"""
        self.open_requested = True
        try:
            status, result = self.client.request("POST", "/sandboxes", {"session_id": self.session_id})
        except SandboxTransportError as error:
            raise SandboxTransportError(f"{error}。请确认 agent-app-sandbox 已启动，且地址和端口正确。") from error
        if status != 200 or result.get("state") != "ready":
            detail = result.get("error") or result.get("infrastructure_error") or result.get("state")
            raise SandboxError(f"沙箱未就绪（HTTP {status}）：{detail}")
        self.environment = {k: result[k] for k in ("image", "shell", "workdir", "runtimes") if k in result}
        if self.trace:
            self.trace("沙箱就绪", result)

    def _files(self, path, resource="files"):
        return f"{self.session_path}/{resource}?" + urlencode({"path": path})

    def write_file(self, path, content):
        if len(content) > self.client.get_capabilities()["files"]["max_file_size"]:
            raise SandboxError("文件大小超过沙箱传输限制")
        status, result = self.client.request("PUT", self._files(path), content, content_type="application/octet-stream")
        if status != 200 or result.get("size_bytes") != len(content):
            raise SandboxError(result.get("error") or f"写入文件失败（HTTP {status}）")
        return result

    def read_file(self, path):
        return self.client.download(self._files(path), limit=self.client.get_capabilities()["files"]["max_file_size"])

    def list_files(self, path=WORKSPACE_ROOT):
        status, result = self.client.request("GET", self._files(path, "directories"))
        if status != 200:
            raise SandboxError(result.get("error") or f"枚举目录失败（HTTP {status}）")
        return result["entries"]

    def stat(self, path):
        status, version, size = self.client._request("HEAD", self._files(path))
        if status == 404:
            return None
        if status != 200 or not version or not size.isdigit():
            raise SandboxError(f"读取文件元数据失败（HTTP {status}）")
        return {"version": version, "size_bytes": int(size), "type": "file"}

    def upload_file(self, filename: str, content: bytes) -> str:
        expected = input_path(filename)
        limits = self.client.get_capabilities()["files"]
        if self.uploaded_bytes + len(content) > limits["max_input_total"]:
            raise SandboxError("本轮上传总量超过沙箱限制")
        result = self.write_file(expected, content)
        self.uploaded_bytes += len(content)
        if result.get("path") != expected:
            raise SandboxError("服务返回的输入路径不匹配")
        if self.trace:
            self.trace("沙箱输入", result)
        return expected

    def read_output_file(self, filename: str) -> bytes:
        return self.read_file(output_path(filename))

    def close(self) -> None:
        """任务结束后释放本次运行自动申请的沙箱。"""
        if self.release_on_exit and self.open_requested and self.timeout_workspace_state != "released":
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
        retained_timeout = state == "timed_out" and result.get("workspace_state") == "retained"
        if retained_timeout:
            self.timeout_workspace_state = "retained"
        elif status != 200 or state not in {"succeeded", "failed"}:
            outcome = ": ".join(str(value) for value in (state, detail) if value)
            diagnostic = {"timed_out": "timed_out", "running": "unknown", "interrupted": "unknown",
                          "infrastructure_error": "unknown"}.get(state, "unknown" if status >= 500 else "error")
            if state == "timed_out":
                self.timeout_workspace_state = result.get("workspace_state")
                if self.timeout_workspace_state not in {"released", "cleanup_failed"}:
                    try:
                        status_code, workspace = self.client.request("GET", self.session_path)
                    except SandboxError:
                        self.timeout_workspace_state = "unknown"
                    else:
                        self.timeout_workspace_state = (
                            "released" if status_code == 404 else
                            "cleanup_failed" if workspace.get("state") == "deleting" else "unknown"
                        )
            raise SandboxExecutionError(f"沙箱命令未完成（HTTP {status}，execution_id={execution_id}）：{outcome}",
                                        state=diagnostic, execution_id=execution_id,
                                        workspace_state=self.timeout_workspace_state)

        stdout, stderr, returncode = result["stdout"], result["stderr"], result["exit_code"]
        if retained_timeout:
            return {"output": stdout + ("\n[stderr]\n" + stderr if stderr else ""),
                    "returncode": -1, "exception_info": detail or "命令超时，工作区已保留",
                    "extra": {"execution_id": execution_id, "sandbox_state": state, "workspace_state": "retained"}}
        if not result.get("stdout_truncated"):
            check_bash_submission(command, stdout, returncode)
        if result.get("workspace_warning"):
            stderr += "\n" + result["workspace_warning"]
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
        return {"sandbox_runtime": self.environment, "execution_location": f"a Docker sandbox using the configured shell (POSIX sh or Bash), with files under {WORKSPACE_ROOT}", **kwargs}

    def serialize(self) -> dict:
        """记录用于本次任务的沙箱会话。"""
        return {"info": {"sandbox": {"session_id": self.session_id, "base_url": self.client.base_url}}}
