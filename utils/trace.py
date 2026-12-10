"""收集本次任务的交互，并以 JSON 文件保存。"""

import json
import os
import re
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path


Trace = Callable[[str, dict], None]
_PRIVATE_FIELDS = {
    "authorization", "proxy_authorization", "api_key", "apikey", "x_api_key", "opensandbox_api_key",
    "access_token", "client_secret", "password", "cookie", "headers",
    "reasoning_content", "thinking_blocks",
}
_CREDENTIAL_PATTERN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|Bearer[ \t]+[A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)


class JsonTrace:
    def __init__(self, path: Path, *, api_key: str | None = None, opensandbox_api_key: str | None = None):
        self.path = path
        self.events = []
        keys = {value for name, value in os.environ.items() if name.endswith("_API_KEY") and value}
        if token := os.environ.get("CAPABILITY_SANDBOX_ADMIN_TOKEN"):
            keys.add(token)
        keys.update(key for key in (api_key, opensandbox_api_key) if key)
        self.secrets = sorted(keys, key=len, reverse=True)

    def _scrub(self, value):
        """递归复制并清理即将写入日志的内容。"""
        if isinstance(value, dict):
            return {key: self._scrub(item) for key, item in value.items()
                    if str(key).lower().replace("-", "_") not in _PRIVATE_FIELDS}
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[已脱敏]")
            return _CREDENTIAL_PATTERN.sub("[已脱敏]", value)
        return value

    def __call__(self, label: str, payload: dict) -> None:
        """按事件发生顺序记录消息和操作结果。"""
        self.events.append({"event": label, "timestamp": datetime.now(timezone.utc).isoformat(),
                            "data": self._scrub(payload)})

    def write(self) -> None:
        """完整写入临时文件后替换目标，避免留下不完整 JSON。"""
        data = {"generated_at": datetime.now(timezone.utc).isoformat(), "events": self.events}
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".agent-trace-", delete=False) as file:
                temporary = Path(file.name)
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.write("\n")
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
