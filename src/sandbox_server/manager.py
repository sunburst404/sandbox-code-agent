import hashlib
import json
import logging
import sqlite3
import subprocess
import threading
import time
import uuid
import weakref
from dataclasses import asdict, replace
from http import HTTPStatus

from sandbox_common.contract import WORKSPACE_ROOT
from .config import SandboxConfig
from .store import Session, SessionStore
from . import execution, files
from .docker import MANAGED_CONTAINER_LABEL, SessionSandbox


DOCKER_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)
logger = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status, message):
        """保存要返回给客户端的 HTTP 状态码和错误说明。"""
        super().__init__(message)
        self.status = status


class SandboxService:
    def __init__(self, database, idle_ttl, *, command_timeout=None, clock=time.time, config=None):
        """准备会话存储、空闲回收配置和会话操作所用的锁。"""
        self.config = config or SandboxConfig()
        self.internal_config = None
        self.runtimes = {}
        self.store = SessionStore(database)
        self.idle_ttl = idle_ttl
        self.command_timeout = command_timeout or self.config.execution.timeout
        self.clock = clock
        self.image_info = self._image_info()
        self.locks = weakref.WeakValueDictionary()
        self.lock_guard = threading.Lock()

    def config_for(self, session_id):
        # 内部会话使用公共 HTTP 会话 ID 不允许的冒号作为命名空间。
        if session_id.startswith("internal:") and self.internal_config:
            return self.internal_config
        return self.config

    def _image_info(self, image_name=None):
        # 仅读取本地镜像元数据，不运行容器。
        try:
            result = subprocess.run(["docker", "image", "inspect", "--format", "{{json .Config}}",
                                     image_name or self.config.image], check=True, capture_output=True, timeout=5)
            image = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}
        labels = image.get("Labels") or {}
        info = {"packages": labels.get("agent-app.packages", "").split()}
        for item in image.get("Env") or []:
            if item.startswith("PYTHON_VERSION="):
                info["python"] = item.split("=", 1)[1]
        return info

    def describe_capabilities(self):
        data = self.config.model_dump()
        data["execution"]["timeout"] = self.command_timeout
        data["lifecycle"]["idle_ttl"] = self.idle_ttl
        data["resources"].update(storage="volume", quota_mode="soft")
        return dict(data, backend="docker", network=False, **self.image_info)

    def _lock_for(self, session_id):
        """持有者和等待者保留强引用，最后一个使用者离开后自动移除。"""
        with self.lock_guard:
            lock = self.locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self.locks[session_id] = lock
            return lock

    def _locate(self, record):
        """按容器名和标签查询 Docker，取得实际容器 ID 和运行状态。"""
        listed = subprocess.run(
            [
                "docker", "container", "ls", "--all", "--no-trunc",
                "--filter", f"name=^/{record.container_name}$",
                "--filter", f"label={MANAGED_CONTAINER_LABEL}={record.container_name}",
                "--format", '{{.ID}}\t{{.State}}\t{{.Label "agent-app.config"}}',
            ],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
        if not listed:
            return None
        if len(listed) != 1:
            raise RuntimeError("Docker 返回了多个匹配容器")
        container_id, state, key = listed[0].split("\t")
        sandbox = SessionSandbox(record.session_id, config=self.config_for(record.session_id), managed_name=record.container_name)
        sandbox.container_id = container_id
        sandbox.usable = state == "running"
        sandbox.compatible = key == sandbox.container_key()
        return sandbox

    def _ready(self, record):
        """将会话记为就绪，并刷新最后活动时间。"""
        record = replace(record, state="ready", last_activity=self.clock())
        self.store.save(record)
        return record

    def _describe(self, record, sandbox):
        """结合会话记录和实际容器状态，生成对外返回的数据。"""
        running = sandbox is not None and sandbox.usable
        state = record.state
        if sandbox and not sandbox.compatible:
            state = "config_changed"
        elif state == "executing":
            state = "interrupted"
        elif state == "ready" and not running:
            state = "stopped" if sandbox else "missing"
        return {
            "session_id": record.session_id,
            "container_id": sandbox.container_id if sandbox else None,
            "container_running": running,
            "state": state,
            "last_activity": record.last_activity,
            "image": self.config_for(record.session_id).image, "shell": self.config.shell, "workdir": self.config.workdir,
            "runtimes": self.runtimes.get(record.container_name, []),
        }

    def get_or_create(self, session_id):
        """锁定会话，复用已运行的容器，或创建并绑定新容器。"""
        with self._lock_for(session_id):
            record = self.store.get(session_id)
            sandbox = self._locate(record) if record else None
            if sandbox and not sandbox.compatible and record.state != "deleting":
                raise RequestError(409, "容器配置与当前服务不符，保留原工作区。请先显式释放或使用新会话")
            if record and record.state == "executing" and sandbox:
                raise RequestError(HTTPStatus.CONFLICT, "上次执行结果未知，请检查状态或显式释放沙箱")
            if record and record.state != "creating":
                if record.state == "ready" and sandbox and sandbox.usable:
                    if record.container_name not in self.runtimes:
                        sandbox.probe()
                        self.runtimes[record.container_name] = sandbox.runtimes
                    return self._describe(self._ready(record), sandbox)
                self._delete_locked(record, sandbox)
                record, sandbox = None, None
            if record is None:
                record = Session(session_id, f"agent-app-{uuid.uuid4().hex}", "creating", self.clock())
                self.store.save(record)
            try:
                if sandbox is None:
                    sandbox = SessionSandbox(session_id, config=self.config_for(record.session_id), managed_name=record.container_name)
                    sandbox.start()
                elif not sandbox.usable:
                    sandbox.start_container()
                else:
                    sandbox.initialize_volume()
                sandbox.probe()
                self.runtimes[record.container_name] = sandbox.runtimes
            except DOCKER_ERRORS:
                self._delete_locked(record, self._locate(record))
                raise
            return self._describe(self._ready(record), sandbox)

    def status(self, session_id):
        """查询该会话绑定的沙箱及其当前运行状态。"""
        with self._lock_for(session_id):
            record = self._require_session(session_id)
            return self._describe(record, self._locate(record))

    def _require_session(self, session_id):
        """取出必须存在的会话记录，查不到时返回 404 错误。"""
        record = self.store.get(session_id)
        if record is None:
            raise RequestError(HTTPStatus.NOT_FOUND, "会话尚未创建沙箱")
        return record

    def _require_ready_sandbox(self, session_id):
        """在持有会话锁时查找已就绪的容器与绑定。"""
        record = self._require_session(session_id)
        sandbox = self._locate(record)
        if record.state != "ready" or not sandbox or not sandbox.usable or not sandbox.compatible:
            raise RequestError(HTTPStatus.CONFLICT, "沙箱尚不可执行，请先查询状态")
        return record, sandbox

    def execute(self, session_id, execution_id, source, *, cwd=None, timeout=None):
        """按执行 ID 取回已有结果，或首次在容器内运行请求。"""
        try:
            request_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        except UnicodeError as error:
            raise RequestError(400, "command 须能编码为 UTF-8") from error
        if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= self.command_timeout):
            raise RequestError(400, "timeout 必须为正整数且不能超过服务上限")
        if cwd is not None:
            if not isinstance(cwd, str) or not (cwd.startswith(WORKSPACE_ROOT + "/") or cwd == WORKSPACE_ROOT):
                raise RequestError(400, "cwd 必须位于 /workspace")
            files.relative_path(cwd, root=True)
        if cwd is not None or timeout is not None:
            request_hash += ":" + json.dumps([cwd, timeout])
        request_hash = f"bash:{request_hash}"
        with self._lock_for(session_id):
            existing = self.store.get_execution(session_id, execution_id)
            if existing:
                saved_hash, state, result = existing
                if saved_hash != request_hash:
                    raise RequestError(HTTPStatus.CONFLICT, "这个 execution_id 已用于不同的执行类型或内容")
                return self._execution_body(execution_id, state, result)
            _, sandbox = self._require_ready_sandbox(session_id)
            self.store.begin_execution(session_id, execution_id, request_hash, self.clock())
            result = execution.run_bash(sandbox, source, timeout or self.command_timeout, cwd)
            session_state = "executing"
            if result.state in {"succeeded", "failed"} or result.workspace_state == "retained":
                session_state = "ready"
                try:
                    warning = sandbox.space_warning()
                except DOCKER_ERRORS:
                    warning = "无法统计工作区占用，请检查工作区权限"
                if warning:
                    result = replace(result, workspace_warning=warning)
            elif result.state == "timed_out":
                session_state = "deleting" if result.workspace_state == "cleanup_failed" else None
            self.store.finish_execution(session_id, execution_id, result, session_state, self.clock())
            return {"execution_id": execution_id, **asdict(result)}

    def _execution_body(self, execution_id, state, result):
        """把已存结果或当前状态转换为统一的执行响应。"""
        outcome = json.loads(result) if result else asdict(execution.ExecutionResult(state))
        return {"execution_id": execution_id, **outcome}

    def execution_status(self, session_id, execution_id):
        """查询执行结果，查询时不等待运行中的沙箱任务。"""
        existing = self.store.get_execution(session_id, execution_id)
        if existing is None:
            raise RequestError(HTTPStatus.NOT_FOUND, "找不到这个 execution_id")
        _, state, result = existing
        return self._execution_body(execution_id, state, result)

    def file_operation(self, session_id, operation, path, data=b""):
        with self._lock_for(session_id):
            record, sandbox = self._require_ready_sandbox(session_id)
            result = files.operate(sandbox, operation, path, data)
            self._ready(record)
            return result

    def _delete_locked(self, record, sandbox):
        """在已持有会话锁时释放容器，再移除绑定记录。"""
        self.store.save(replace(record, state="deleting"))
        error = sandbox.close() if sandbox else ""
        if error and self._locate(record) is not None:
            raise RuntimeError(f"删除容器失败：{error}")
        if not sandbox or error:
            SessionSandbox.remove_volume(record.container_name)
        self.runtimes.pop(record.container_name, None)
        self.store.delete(record.session_id)

    def delete(self, session_id):
        """锁定会话并释放它当前绑定的沙箱。"""
        with self._lock_for(session_id):
            record = self.store.get(session_id)
            if record:
                self._delete_locked(record, self._locate(record))

    def collect_idle(self):
        """复核回收候选，释放仍为空闲或待删除的沙箱。"""
        # 进程重启后不能确定原命令是否仍在运行。给最长命令及清理留足时间。
        interrupted_cutoff = self.clock() - max(self.idle_ttl, 150)
        for session_id in self.store.due_for_cleanup(self.clock() - self.idle_ttl, interrupted_cutoff):
            lock = self._lock_for(session_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                record = self.store.get(session_id)
                cutoff = self.clock() - self.idle_ttl
                if record and (
                    record.state == "deleting"
                    or (record.state in {"ready", "creating"} and record.last_activity <= cutoff)
                    or (record.state == "executing" and record.last_activity <= interrupted_cutoff)
                ):
                    self._delete_locked(record, self._locate(record))
                    logger.info("已回收会话 %s 的沙箱", session_id)
            except (*DOCKER_ERRORS, sqlite3.Error):
                logger.exception("清理会话 %s 失败，将在下一轮重试", session_id)
            finally:
                lock.release()
