"""通过本机 HTTP 接口管理 Docker 沙箱会话。"""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException


class SandboxError(RuntimeError):
    """沙箱请求无法得到可靠的执行结果。"""


class SandboxTransportError(SandboxError):
    """沙箱服务无法连接或响应不完整。"""


class SandboxClient:
    def __init__(self, port: int, *, timeout: int = 150):
        self.port = port
        self.timeout = timeout

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        """请求回环地址上的服务，返回 HTTP 状态和 JSON 对象。"""
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        try:
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)) as connection:
                connection.request(method, path, body=data, headers=headers)
                with connection.getresponse() as response:
                    status = response.status
                    result = json.load(response)
        except (OSError, HTTPException, ValueError) as error:
            raise SandboxTransportError(f"沙箱服务 127.0.0.1:{self.port} 请求失败：{error}") from error
        if not isinstance(result, dict):
            raise SandboxTransportError(f"沙箱服务返回了无效响应（HTTP {status}）")
        return status, result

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
