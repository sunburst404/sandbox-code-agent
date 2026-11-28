"""通过本机 HTTP 接口管理 Docker 沙箱会话。"""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException

from .sandbox_files import MAX_REPORT_BYTES


class SandboxError(RuntimeError):
    """沙箱请求无法得到可靠的执行结果。"""


class SandboxTransportError(SandboxError):
    """沙箱服务无法连接或响应不完整。"""


class SandboxClient:
    def __init__(self, port: int, *, timeout: int = 150):
        self.port = port
        self.timeout = timeout

    def _request(
        self, method: str, path: str, body: bytes | None = None, *, content_type: str | None = None,
    ) -> tuple[int, str, bytes]:
        """向本机服务发送请求，读取有大小上限的原始响应。"""
        headers = {"Content-Type": content_type} if content_type else {}
        try:
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)) as connection:
                connection.request(method, path, body=body, headers=headers)
                with connection.getresponse() as response:
                    data = response.read(MAX_REPORT_BYTES + 1)
                    if len(data) > MAX_REPORT_BYTES:
                        raise SandboxTransportError("沙箱响应超过 1 MiB")
                    if response.length:
                        raise SandboxTransportError("沙箱响应不完整")
                    return response.status, response.headers.get_content_type(), data
        except (OSError, HTTPException, ValueError) as error:
            raise SandboxTransportError(f"沙箱服务 127.0.0.1:{self.port} 请求失败：{error}") from error

    def request(
        self, method: str, path: str, body: dict | bytes | None = None, *, content_type: str = "application/json",
    ) -> tuple[int, dict]:
        """发送 JSON 或文件字节，读取 JSON 响应。"""
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        status, _, raw = self._request(method, path, data, content_type=content_type if data is not None else None)
        return status, self._json_result(status, raw)

    def download(self, path: str) -> bytes:
        """下载已发布报告，保留服务端返回的错误信息。"""
        status, content_type, data = self._request("GET", path)
        if status != 200:
            result = self._json_result(status, data)
            detail = result.get("error") or result.get("infrastructure_error") or "未知错误"
            raise SandboxError(f"下载报告失败（HTTP {status}）：{detail}")
        if content_type != "application/octet-stream":
            raise SandboxTransportError("沙箱服务没有返回报告文件")
        return data

    @staticmethod
    def _json_result(status: int, data: bytes) -> dict:
        """解析服务返回的 JSON 对象。"""
        try:
            result = json.loads(data)
        except (ValueError, RecursionError) as error:
            raise SandboxTransportError(f"沙箱服务返回了无效 JSON（HTTP {status}）") from error
        if not isinstance(result, dict):
            raise SandboxTransportError(f"沙箱服务返回了无效响应（HTTP {status}）")
        return result

    def execute(self, session_path: str, execution_id: str, command: str) -> tuple[int, dict]:
        """提交一次命令，连接失败时只按原执行 ID 查询。"""
        try:
            return self.request("POST", f"{session_path}/commands", {"execution_id": execution_id, "command": command})
        except SandboxTransportError:
            try:
                status, result = self.request("GET", f"{session_path}/executions/{execution_id}")
            except SandboxTransportError as error:
                raise SandboxError(f"无法查询命令结果，execution_id={execution_id}。{error}") from error
            if status != 200:
                raise SandboxError(f"命令结果未知，execution_id={execution_id}（查询返回 HTTP {status}）")
            return status, result
