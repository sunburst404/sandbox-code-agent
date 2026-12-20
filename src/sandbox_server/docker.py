"""创建和释放供单机沙箱服务使用的 Docker 容器。"""

import subprocess
from pathlib import Path
import time

from sandbox_common.contract import WORKSPACE_ROOT
from .files import SandboxFileError

from .config import SandboxConfig


MANAGED_CONTAINER_LABEL = "org.sandbox-study.container"


def socket_dir(name):
    return Path.home() / ".cache/agent-app/uds" / name


def clear_socket(name):
    folder = socket_dir(name)
    (folder / "gateway.sock").unlink(missing_ok=True)
    if folder.exists():
        folder.rmdir()


class SessionSandbox:
    def __init__(
        self, session_id: str, *, config=None, managed_name: str | None = None
    ):
        """准备单个会话的 Docker 沙箱配置。"""
        self.session_id = session_id
        self.config = config or SandboxConfig()
        self.image = self.config.image
        self.managed_name = managed_name
        self.container_id: str | None = None
        self.usable = False
        self.runtimes = []
        self.compatible = True

    def container_key(self):
        return ("uds-" if self.session_id.startswith("internal:") else "") + self.config.container_key()

    def start(self) -> None:
        """创建带有指定隔离和资源配置的容器，并启动它。"""
        if self.container_id is not None:
            raise RuntimeError("该会话已经绑定容器")
        resources = self.config.resources
        if not self.managed_name:
            raise RuntimeError("卷需要服务分配的唯一名称")
        # 与容器共用同一个随机名，SQLite 在创建任何 Docker 资源之前已保存此名称。
        subprocess.run(["docker", "volume", "create", "--label",
                        f"{MANAGED_CONTAINER_LABEL}={self.managed_name}", self.managed_name],
                       check=True, capture_output=True, timeout=10)
        self.verify_volume(self.managed_name)
        mounts = []
        if self.session_id.startswith("internal:"):
            folder = socket_dir(self.managed_name)
            folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder.mkdir(mode=0o711, exist_ok=True)
            folder.chmod(0o711)
            mounts = ["--mount", f"type=bind,src={folder},dst=/run/agent,readonly"]
        created = subprocess.run(
            [
                "docker", "create", "--name", self.managed_name,
                "--label", f"{MANAGED_CONTAINER_LABEL}={self.managed_name}", "--label", f"agent-app.config={self.container_key()}",
                "--init", "--pull", "never", "--network", "none",
                "--memory", resources.memory, "--cpus", str(resources.cpus),
                "--pids-limit", str(resources.pids_limit),
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--read-only", "--mount", f"type=volume,src={self.managed_name},dst={WORKSPACE_ROOT},volume-nocopy",
                *mounts, "--user", "65534:65534", "--workdir", WORKSPACE_ROOT, "--entrypoint", "sleep", self.image, "infinity",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if created.returncode != 0:
            raise RuntimeError(f"创建容器失败：{created.stderr.strip()}")
        container_id = created.stdout.strip()
        if not container_id:
            raise RuntimeError("Docker 没有返回容器 ID")
        self.container_id = container_id
        self.start_container()

    def start_container(self) -> None:
        """按已有容器 ID 启动容器。"""
        if self.container_id is None:
            raise RuntimeError("缺少要启动的容器 ID")
        started = subprocess.run(
            ["docker", "start", self.container_id], capture_output=True, text=True, timeout=30,
        )
        if started.returncode != 0:
            raise RuntimeError(f"启动容器失败：{started.stderr.strip()}")
        self.initialize_volume()
        self.usable = True

    def initialize_volume(self):
        # 仅设置空卷根目录权限，应用进程仍使用 65534。
        subprocess.run(["docker", "exec", "-u", "0", self.container_id, "chmod", "1777", WORKSPACE_ROOT],
                       capture_output=True, check=True, timeout=5)

    @staticmethod
    def verify_volume(name):
        result = subprocess.run(["docker", "volume", "inspect", "--format",
                                 '{{index .Labels "org.sandbox-study.container"}}', name],
                                capture_output=True, text=True, timeout=5, check=True)
        if result.stdout.strip() != name:
            raise RuntimeError("拒绝操作不属于此工作区的数据卷")

    @classmethod
    def remove_volume(cls, name):
        clear_socket(name)
        volumes = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"name={name}"],
                                 check=True, capture_output=True, text=True, timeout=10)
        if name in volumes.stdout.splitlines():
            cls.verify_volume(name)
            subprocess.run(["docker", "volume", "rm", name], check=True, capture_output=True, timeout=10)

    def space_warning(self, incoming=0):
        result = subprocess.run(["docker", "exec", self.container_id, "du", "-sk", WORKSPACE_ROOT],
                                capture_output=True, check=True, timeout=5)
        used = int(result.stdout.split()[0]) * 1024
        limit = self.config.resources.workspace_bytes
        if used + incoming > limit:
            return f"工作区软限制 {limit} 字节，已用 {used} 字节，本次新增 {incoming} 字节，请清理文件"
        return ""

    def check_space(self, incoming):
        warning = self.space_warning(incoming)
        if warning:
            raise SandboxFileError(507, warning)
        disk = subprocess.run(["docker", "exec", self.container_id, "df", "-Pk", WORKSPACE_ROOT],
                              capture_output=True, check=True, timeout=5)
        if int(disk.stdout.splitlines()[-1].split()[3]) * 1024 < incoming:
            raise SandboxFileError(507, "卷所在磁盘剩余空间不足")

    def probe(self):
        """只在新建或服务重启后的首次连接验证镜像。"""
        script = """
        set -eu
        for tool in timeout cat mkdir mv rm stat head mktemp sha256sum du df; do
            command -v "$tool" >/dev/null || { echo "missing $tool" >&2; exit 1; }
        done
        timeout -k 1 2 /bin/sh -c 'exit 0'
        mkdir -p "$1"
        cd "$1"
        tmp=$(mktemp .probe.XXXXXX)
        rm -f "$tmp"
        for tool in python3 node java go; do
            if command -v "$tool" >/dev/null; then echo "$tool"; fi
        done
        """
        result = subprocess.run(
            ["docker", "exec", self.container_id, self.config.shell, "-c", script, "probe", self.config.workdir],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode:
            raise RuntimeError(f"镜像能力检查失败：{(result.stderr or result.stdout).strip()}")
        self.runtimes = result.stdout.splitlines()

    def idle(self):
        """仅允许容器的 init 和 sleep 存活。无法确认时不复用。"""
        # BusyBox timeout 的监控进程可能比命令本身晚一个轮询周期退出。
        deadline = time.monotonic() + 1.6
        while True:
            result = subprocess.run(["docker", "top", self.container_id, "-eo", "pid,comm"],
                                    capture_output=True, timeout=3, check=True)
            names = [row.split(maxsplit=1)[-1] for row in result.stdout.splitlines()[1:]]
            if sorted(names) in ([b"docker-init", b"sleep"], [b"sleep", b"tini"]):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    def close(self) -> str:
        """删除当前容器，删除失败时返回错误说明。"""
        self.usable = False
        if self.container_id is None:
            return ""
        try:
            removed = subprocess.run(
                ["docker", "rm", "--force", self.container_id],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        if removed.returncode != 0:
            return removed.stderr.strip() or "删除容器失败"
        self.container_id = None
        try:
            self.remove_volume(self.managed_name)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return f"清理卷失败：{exc}"
        return ""
