"""创建和释放供单机沙箱服务使用的 Docker 容器。"""

import subprocess


MANAGED_CONTAINER_LABEL = "org.sandbox-study.container"


class SessionSandbox:
    def __init__(
        self, session_id: str, image: str = "python:3.12-slim", *, managed_name: str | None = None
    ):
        """准备单个会话的 Docker 沙箱配置。"""
        self.session_id = session_id
        self.image = image
        self.managed_name = managed_name
        self.container_id: str | None = None
        self.usable = False

    def start(self) -> None:
        """创建带有指定隔离和资源配置的容器，并启动它。"""
        if self.container_id is not None:
            raise RuntimeError("该会话已经绑定容器")
        identity = []
        if self.managed_name:
            identity = ["--name", self.managed_name, "--label", f"{MANAGED_CONTAINER_LABEL}={self.managed_name}"]
        created = subprocess.run(
            [
                "docker", "create", *identity, "--pull", "never", "--network", "none",
                "--memory", "256m", "--cpus", "0.5", "--pids-limit", "64",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--read-only", "--tmpfs", "/workspace:rw,nosuid,nodev,noexec,size=16m,mode=1777",
                "--user", "65534:65534", "--workdir", "/workspace", self.image,
                "sleep", "infinity",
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
        self.usable = True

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
        return ""
