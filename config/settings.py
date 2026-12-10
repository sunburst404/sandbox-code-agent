"""加载命令行 Agent 和沙箱服务共用的本机配置。"""

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


DEFAULT_CONFIG_PATH = Path("agent.local.yaml")


class SettingsError(ValueError):
    """本机配置无法读取或字段无效。"""


@dataclass(frozen=True)
class Settings:
    model: str | None = None
    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = None
    sandbox_port: int = 18089
    sandbox_url: str | None = None
    sandbox_backend: str = "opensandbox"
    opensandbox_url: str = "http://127.0.0.1:18088"
    opensandbox_api_key: str | None = field(default=None, repr=False)
    opensandbox_image: str = "python:3.12-slim"
    command_timeout_seconds: int = 10
    sandbox_ttl_seconds: int = 600
    model_timeout_seconds: int = 90
    capability_sandbox_url: str | None = None
    delegation_wait_seconds: int = 120


def validate_opensandbox_url(value: str) -> str:
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or url.port == 0 or any(char.isspace() for char in value)):
            raise ValueError
    except ValueError as error:
        raise SettingsError("opensandbox_url 须为不含账号凭据、查询参数或片段的 HTTP 或 HTTPS 地址") from error
    return value.rstrip("/")


def load_settings(path: Path | None = None) -> Settings:
    """读取显式配置路径，或当前目录下可选的 agent.local.yaml。"""
    if path is None:
        path = DEFAULT_CONFIG_PATH
        if not path.exists():
            return Settings()

    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise SettingsError(f"无法读取配置文件：{path}") from error
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        location = f"第 {mark.line + 1} 行" if mark else "格式无效"
        raise SettingsError(f"YAML 配置无效：{path}（{location}）") from error

    if data is None:
        return Settings()
    if not isinstance(data, dict):
        raise SettingsError("配置文件应是字段名到配置值的键值表")
    if data.keys() - Settings.__dataclass_fields__.keys():
        raise SettingsError("配置中包含未知字段，请参考 agent.example.yaml")

    values = {}
    for name in ("model", "api_key", "base_url", "opensandbox_api_key"):
        value = data.get(name)
        if value is not None and not isinstance(value, str):
            raise SettingsError(f"{name} 必须是字符串")
        values[name] = (value.strip() or None) if value is not None else None

    if not values["model"] and (values["api_key"] or values["base_url"]):
        raise SettingsError("填写 api_key 或 base_url 时，也要填写对应的 model")
    for name in ("api_key", "opensandbox_api_key"):
        if values[name] and any(char.isspace() for char in values[name]):
            raise SettingsError(f"{name} 不能包含空白字符")
    if values["base_url"]:
        try:
            url = urlsplit(values["base_url"])
            if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
                raise ValueError
        except ValueError as error:
            raise SettingsError("base_url 须为不含账号凭据的 HTTP 或 HTTPS 地址") from error

    port = data.get("sandbox_port", Settings.sandbox_port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise SettingsError("sandbox_port 必须是 1 到 65535 之间的整数")
    sandbox_url = data.get("sandbox_url")
    if sandbox_url is not None and (not isinstance(sandbox_url, str) or not sandbox_url.strip()):
        raise SettingsError("sandbox_url 必须是非空字符串")
    backend = data.get("sandbox_backend", Settings.sandbox_backend)
    if backend not in ("docker", "opensandbox"):
        raise SettingsError("sandbox_backend 必须是 docker 或 opensandbox")
    for name in ("opensandbox_url", "opensandbox_image"):
        value = data.get(name, getattr(Settings, name))
        if not isinstance(value, str) or not value.strip():
            raise SettingsError(f"{name} 必须是非空字符串")
        values[name] = value.strip()
    values["opensandbox_url"] = validate_opensandbox_url(values["opensandbox_url"])
    capability_url = data.get("capability_sandbox_url")
    if capability_url is not None and (not isinstance(capability_url, str) or not capability_url.strip()):
        raise SettingsError("capability_sandbox_url 必须是非空字符串")
    values["capability_sandbox_url"] = capability_url.strip() if capability_url is not None else None
    for name, minimum in (("command_timeout_seconds", 1), ("sandbox_ttl_seconds", 60),
                          ("model_timeout_seconds", 1), ("delegation_wait_seconds", 1)):
        value = data.get(name, getattr(Settings, name))
        if type(value) is not int or value < minimum:
            raise SettingsError(f"{name} 必须是大于等于 {minimum} 的整数（秒）")
        values[name] = value
    if values["command_timeout_seconds"] >= values["sandbox_ttl_seconds"]:
        raise SettingsError("command_timeout_seconds 必须小于 sandbox_ttl_seconds")
    return Settings(**values, sandbox_port=port, sandbox_url=sandbox_url, sandbox_backend=backend)
