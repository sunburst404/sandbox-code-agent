"""服务独立配置。Docker 参数只来自本机配置，HTTP 请求只能缩短超时。"""
import hashlib
from pathlib import Path
from typing import Literal

import yaml
from sandbox_common.contract import DEFAULT_SANDBOX_PORT, WORKSPACE_ROOT
from pydantic import BaseModel, ConfigDict, Field


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True)


class Server(Options):
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(DEFAULT_SANDBOX_PORT, ge=0, le=65535, strict=True)
    database: Path = Path("~/.local/state/agent-app/sandboxes.sqlite3")


class Resources(Options):
    memory: str = Field("256m", pattern=r"^[1-9][0-9]*[kmg]$")
    cpus: float = Field(0.5, gt=0, strict=True)
    pids_limit: int = Field(64, ge=8, strict=True)
    workspace_size: str = Field("128m", pattern=r"^[1-9][0-9]*[kmg]$")

    @property
    def workspace_bytes(self):
        return int(self.workspace_size[:-1]) * 1024 ** ("kmg".index(self.workspace_size[-1]) + 1)


class Execution(Options):
    timeout: int = Field(5, ge=1, le=120, strict=True)
    kill_grace: int = Field(2, ge=1, le=10, strict=True)
    output_limit: int = Field(16384, ge=1, le=65536, strict=True)


class Files(Options):
    max_file_size: int = Field(8 * 1024**2, ge=1, le=64 * 1024**2, strict=True)
    max_input_total: int = Field(32 * 1024**2, ge=1, le=128 * 1024**2, strict=True)


class Lifecycle(Options):
    idle_ttl: float = Field(300, gt=0, strict=True)
    cleanup_interval: float = Field(1, gt=0, strict=True)


class SandboxConfig(Options):
    image: str = Field("python:3.12-slim", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/@:-]*$")
    shell: Literal["/bin/sh", "/bin/bash"] = "/bin/bash"
    workdir: str = Field(WORKSPACE_ROOT, pattern=r"^/workspace(/[a-zA-Z0-9_-]+)*$")
    resources: Resources = Resources()
    execution: Execution = Execution()
    files: Files = Files()
    lifecycle: Lifecycle = Lifecycle()

    def container_key(self):
        """只比较影响复用的配置，允许独立修改超时和文件大小。"""
        fields = {"image", "shell", "workdir", "resources"}
        return hashlib.sha256(b"volume:" + self.model_dump_json(include=fields).encode()).hexdigest()


class Web(Options):
    enabled: bool = False
    timeout: int = Field(30, ge=1, le=300, strict=True)
    max_calls: int = Field(5, ge=1, strict=True)


class Packages(Options):
    enabled: bool = False
    timeout: int = Field(60, ge=1, le=300, strict=True)
    max_calls: int = Field(3, ge=1, strict=True)
    max_download_bytes: int = Field(32 * 1024**2, ge=1, le=128 * 1024**2, strict=True)
    cache_dir: Path = Path("~/.cache/agent-app/wheels")


class MCPServer(Options):
    command: str | None = None  # Defaults to the Sandbox Server's Python interpreter.
    args: list[str]
    allowed_tools: list[str] = Field(min_length=1)
    pass_env: list[str] = Field(default_factory=list)


class MCP(Options):
    enabled: bool = False
    timeout: int = Field(20, ge=1, le=300, strict=True)
    max_calls: int = Field(8, ge=1, strict=True)
    max_result_bytes: int = Field(32768, ge=1, le=131072, strict=True)
    servers: dict[str, MCPServer] = Field(default_factory=dict)


class InternalAgent(Options):
    mcp: MCP = MCP()
    web: Web = Web()
    packages: Packages = Packages()
    enabled: bool = False
    image: str = Field("agent-sandbox:internal", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/@:-]*$")
    step_limit: int = Field(20, ge=1, le=100, strict=True)
    max_concurrent_jobs: int = Field(2, ge=1, strict=True)
    task_timeout: int = Field(600, ge=1, le=3600, strict=True)
    max_model_calls: int = Field(25, ge=1, le=100, strict=True)
    model_file: Path = Path("agent.local.yaml")


class Config(Options):
    internal_agent: InternalAgent = InternalAgent()
    server: Server = Server()
    sandbox: SandboxConfig = SandboxConfig()


def load_config(path=None):
    source = path or Path("sandbox.yaml")
    if path is None and not source.exists():
        return Config()
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    return Config.model_validate({} if data is None else data)
