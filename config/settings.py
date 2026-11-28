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
        raise SettingsError("配置文件应由 model、api_key、base_url 和 sandbox_port 字段组成")
    if data.keys() - {"model", "api_key", "base_url", "sandbox_port", "sandbox_url"}:
        raise SettingsError("配置项仅支持 model、api_key、base_url、sandbox_port 和 sandbox_url")

    values = {}
    for name in ("model", "api_key", "base_url"):
        value = data.get(name)
        if value is not None and not isinstance(value, str):
            raise SettingsError(f"{name} 必须是字符串")
        values[name] = (value.strip() or None) if value is not None else None

    if not values["model"] and (values["api_key"] or values["base_url"]):
        raise SettingsError("填写 api_key 或 base_url 时，也要填写对应的 model")
    if values["api_key"] and any(char.isspace() for char in values["api_key"]):
        raise SettingsError("api_key 不能包含空白字符")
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
    return Settings(**values, sandbox_port=port, sandbox_url=sandbox_url)
