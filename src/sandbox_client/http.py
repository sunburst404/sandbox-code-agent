"""通过本机 HTTP 接口管理 Docker 沙箱会话。"""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from sandbox_common.errors import SandboxError, SandboxExecutionError, SandboxTransportError

MAX_JSON_BYTES = 1024 * 1024


class SandboxClient:
    def __init__(self, base_url: str | int, *, timeout: int = 150):
        if isinstance(base_url, int):
            base_url = f"http://127.0.0.1:{base_url}"
        try:
            url = urlsplit(base_url)
            if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"}
                    or url.username is not None or url.path not in {"", "/"} or url.query or url.fragment):
                raise ValueError
            port = url.port if url.port is not None else 80
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError as error:
            raise SandboxError("沙箱地址须为本机 HTTP 地址，例如 http://127.0.0.1:18089") from error
        self.host = url.hostname
        self.port = port
        self.base_url = f"http://{self.host}:{port}"
        self.timeout = timeout
        self._capabilities = None

    def get_capabilities(self):
        if self._capabilities is None:
            status, _, raw = self._request("GET", "/capabilities", timeout=2)
            data = self._json_result(status, raw)
            files = data.get("files")
            if status != 200 or not isinstance(files, dict) or any(
                type(files.get(key)) is not int or files[key] <= 0
                for key in ("max_file_size", "max_input_total")
            ):
                raise SandboxError("沙箱能力查询失败，请确认服务版本及地址")
            self._capabilities = data
        return self._capabilities

    def _request(
        self, method: str, path: str, body: bytes | None = None, *, content_type: str | None = None,
        headers: dict[str, str] | None = None, response_limit: int = MAX_JSON_BYTES, timeout=None,
    ) -> tuple[int, str, bytes]:
        """向本机服务发送请求，读取有大小上限的原始响应。"""
        headers = dict(headers or {})
        if content_type:
            headers["Content-Type"] = content_type
        try:
            with closing(HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)) as connection:
                connection.request(method, path, body=body, headers=headers)
                with connection.getresponse() as response:
                    if method == "HEAD":
                        return response.status, response.getheader("ETag", ""), response.getheader("Content-Length", "0").encode()
                    data = response.read(response_limit + 1)
                    if len(data) > response_limit:
                        raise SandboxTransportError(f"沙箱响应超过 {response_limit} 字节")
                    if response.length:
                        raise SandboxTransportError("沙箱响应不完整")
                    return response.status, response.headers.get_content_type(), data
        except (OSError, HTTPException, ValueError) as error:
            raise SandboxTransportError(f"沙箱服务 {self.base_url} 请求失败：{error}") from error

    def request(
        self, method: str, path: str, body: dict | bytes | None = None, *, content_type: str = "application/json", headers=None,
    ) -> tuple[int, dict]:
        """发送 JSON 或文件字节，读取 JSON 响应。"""
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        status, _, raw = self._request(method, path, data, content_type=content_type if data is not None else None, headers=headers)
        return status, self._json_result(status, raw)

    def download(self, path: str, *, limit) -> bytes:
        """下载文件，保留服务端返回的错误信息。"""
        status, content_type, data = self._request("GET", path, response_limit=limit)
        if status != 200:
            result = self._json_result(status, data)
            detail = result.get("error") or result.get("infrastructure_error") or "未知错误"
            raise SandboxError(f"下载文件失败（HTTP {status}）：{detail}")
        if content_type != "application/octet-stream":
            raise SandboxTransportError("沙箱服务没有返回文件")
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
                raise SandboxExecutionError(f"无法查询命令结果，execution_id={execution_id}。{error}",
                                            state="unknown", execution_id=execution_id) from error
            if status != 200:
                raise SandboxExecutionError(f"命令结果未知，execution_id={execution_id}（查询返回 HTTP {status}）",
                                            state="unknown", execution_id=execution_id)
            return status, result
