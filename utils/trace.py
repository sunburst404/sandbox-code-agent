"""把本次任务的运行细节写到终端，并遮盖认证信息。"""

import json
import os
import re
import sys
from collections.abc import Callable


Trace = Callable[[str, dict], None]
_PRIVATE_FIELDS = {
    "authorization", "proxy_authorization", "api_key", "apikey", "x_api_key",
    "access_token", "client_secret", "password", "cookie", "headers",
    "reasoning_content", "thinking_blocks",
}
_CREDENTIAL_PATTERN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|Bearer[ \t]+[A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)


def terminal_trace(label: str, payload: dict, *, api_key: str | None = None) -> None:
    """输出便于查看的 JSON，隐藏认证字段和已配置的 API Key。"""
    keys = {value for name, value in os.environ.items() if name.endswith("_API_KEY") and value}
    if api_key:
        keys.add(api_key)
    secrets = sorted(keys, key=len, reverse=True)

    def scrub(value):
        """递归清理即将输出的数据副本。"""
        if isinstance(value, dict):
            return {
                key: scrub(item)
                for key, item in value.items()
                if str(key).lower().replace("-", "_") not in _PRIVATE_FIELDS
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "[已脱敏]")
            return _CREDENTIAL_PATTERN.sub("[已脱敏]", value)
        return value

    print(f"\n[{label}]\n{json.dumps(scrub(payload), ensure_ascii=False, indent=2)}", file=sys.stderr, flush=True)
