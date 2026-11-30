"""单机沙箱管理服务。SQLite 记录管理意图，Docker 提供运行状态。"""

import argparse
import fcntl
import hashlib
import json
import logging
import math
import re
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent_app.config.settings import SettingsError, load_settings

from . import sandbox_execution, sandbox_files
from .docker import MANAGED_CONTAINER_LABEL, SessionSandbox


ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_REQUEST_BYTES = 32 * 1024
DOCKER_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)
logger = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status, message):
        """保存要返回给客户端的 HTTP 状态码和错误说明。"""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Session:
    session_id: str
    container_name: str
    state: str
    last_activity: float


class SessionStore:
    def __init__(self, database):
        """打开指定的 SQLite 数据库，并在首次使用时创建会话表。"""
        self.database = database
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    container_name TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    last_activity REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS executions (
                    session_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    result TEXT,
                    PRIMARY KEY (session_id, execution_id)
                )"""
            )
            db.execute("""CREATE TABLE IF NOT EXISTS published_artifacts (
                session_id TEXT NOT NULL, artifact_id TEXT NOT NULL, filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (session_id, artifact_id)
            )""")
            db.execute("UPDATE executions SET state = 'interrupted' WHERE state = 'running'")

    def get(self, session_id):
        """按会话 ID 读取绑定记录，查不到时返回 None。"""
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return Session(*row) if row else None

    def save(self, session):
        """新增或更新一条会话绑定记录。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                """INSERT INTO sessions (session_id, container_name, state, last_activity)
                   VALUES (:session_id, :container_name, :state, :last_activity)
                   ON CONFLICT(session_id) DO UPDATE SET
                       container_name = excluded.container_name,
                       state = excluded.state,
                       last_activity = excluded.last_activity""",
                asdict(session),
            )

    def delete(self, session_id):
        """从 SQLite 移除指定会话的绑定记录。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def due_for_cleanup(self, cutoff):
        """找出待重试删除和已超过空闲期限的候选会话。"""
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                """SELECT session_id FROM sessions
                   WHERE state = 'deleting' OR (state = 'ready' AND last_activity <= ?)""",
                (cutoff,),
            )
            return [row[0] for row in rows]

    def get_execution(self, session_id, execution_id):
        """按会话和执行 ID 读取请求摘要、状态和已保存的结果。"""
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT code_hash, state, result FROM executions WHERE session_id = ? AND execution_id = ?",
                (session_id, execution_id),
            ).fetchone()

    def begin_execution(self, session_id, execution_id, code_hash):
        """在调用 Docker 之前一起保存执行意图与会话状态。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO executions (session_id, execution_id, code_hash, state) VALUES (?, ?, ?, 'running')",
                (session_id, execution_id, code_hash),
            )
            db.execute("UPDATE sessions SET state = 'executing' WHERE session_id = ?", (session_id,))

    def finish_execution(self, session_id, execution_id, result, session_state, now):
        """一起保存执行结果和会话的后续状态。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE executions SET state = ?, result = ? WHERE session_id = ? AND execution_id = ?",
                (result.state, json.dumps(asdict(result)), session_id, execution_id),
            )
            if session_state is None:
                db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            else:
                db.execute(
                    "UPDATE sessions SET state = ?, last_activity = ? WHERE session_id = ?",
                    (session_state, now, session_id),
                )


class SandboxService:
    def __init__(self, database, idle_ttl, *, command_timeout=sandbox_execution.TIME_LIMIT, clock=time.time):
        """准备会话存储、空闲回收配置和会话操作所用的锁。"""
        self.store = SessionStore(database)
        self.artifacts = database.with_name(f"{database.name}.artifacts")
        self.idle_ttl = idle_ttl
        self.command_timeout = command_timeout
        self.clock = clock
        self.locks = tuple(threading.Lock() for _ in range(32))

    def _lock_for(self, session_id):
        """返回该会话的操作共用的锁。"""
        return self.locks[hash(session_id) % len(self.locks)]

    def _locate(self, record):
        """按容器名和标签查询 Docker，取得实际容器 ID 和运行状态。"""
        listed = subprocess.run(
            [
                "docker", "container", "ls", "--all", "--no-trunc",
                "--filter", f"name=^/{record.container_name}$",
                "--filter", f"label={MANAGED_CONTAINER_LABEL}={record.container_name}",
                "--format", "{{.ID}}\t{{.State}}",
            ],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
        if not listed:
            return None
        if len(listed) != 1:
            raise RuntimeError("Docker 返回了多个匹配容器")
        container_id, state = listed[0].split("\t", 1)
        sandbox = SessionSandbox(record.session_id, managed_name=record.container_name)
        sandbox.container_id = container_id
        sandbox.usable = state == "running"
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
        if state == "executing":
            state = "interrupted"
        elif state == "ready" and not running:
            state = "stopped" if sandbox else "missing"
        return {
            "session_id": record.session_id,
            "container_id": sandbox.container_id if sandbox else None,
            "container_running": running,
            "state": state,
            "last_activity": record.last_activity,
        }

    def get_or_create(self, session_id):
        """锁定会话，复用已运行的容器，或创建并绑定新容器。"""
        with self._lock_for(session_id):
            record = self.store.get(session_id)
            sandbox = self._locate(record) if record else None
            if record and record.state == "executing" and sandbox:
                raise RequestError(HTTPStatus.CONFLICT, "上次执行结果未知，请检查状态或显式释放沙箱")
            if record and record.state != "creating":
                if record.state == "ready" and sandbox and sandbox.usable:
                    return self._describe(self._ready(record), sandbox)
                self._delete_locked(record, sandbox)
                record, sandbox = None, None
            if record is None:
                record = Session(session_id, f"agent-app-{uuid.uuid4().hex}", "creating", self.clock())
                self.store.save(record)
            if sandbox is None:
                sandbox = SessionSandbox(session_id, managed_name=record.container_name)
                sandbox.start()
            elif not sandbox.usable:
                sandbox.start_container()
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
        if record.state != "ready" or not sandbox or not sandbox.usable:
            raise RequestError(HTTPStatus.CONFLICT, "沙箱尚不可执行，请先查询状态")
        return record, sandbox

    def execute(self, session_id, execution_id, source, *, bash=False):
        """按执行 ID 取回已有结果，或首次在容器内运行请求。"""
        try:
            request_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        except UnicodeError as error:
            field = "command" if bash else "code"
            raise RequestError(HTTPStatus.BAD_REQUEST, f"{field} 须能编码为 UTF-8") from error
        if bash:
            # Bash 摘要加类型前缀，已有 Python 摘要仍能按原 ID 查询和重试。
            request_hash = f"bash:{request_hash}"
        with self._lock_for(session_id):
            existing = self.store.get_execution(session_id, execution_id)
            if existing:
                saved_hash, state, result = existing
                if saved_hash != request_hash:
                    raise RequestError(HTTPStatus.CONFLICT, "这个 execution_id 已用于不同的执行类型或内容")
                return self._execution_body(execution_id, state, result)
            _, sandbox = self._require_ready_sandbox(session_id)
            self.store.begin_execution(session_id, execution_id, request_hash)
            if bash:
                result = sandbox_execution.run_bash(sandbox, source, self.command_timeout)
            else:
                result = sandbox_execution.run_python(sandbox, source)
            session_state = "executing"
            if result.state in {"succeeded", "failed"}:
                session_state = "ready"
            elif result.state == "timed_out":
                session_state = "deleting" if sandbox.container_id else None
            self.store.finish_execution(session_id, execution_id, result, session_state, self.clock())
            return {"execution_id": execution_id, **asdict(result)}

    def _execution_body(self, execution_id, state, result):
        """把已存结果或当前状态转换为统一的执行响应。"""
        outcome = json.loads(result) if result else asdict(sandbox_execution.ExecutionResult(state))
        return {"execution_id": execution_id, **outcome}

    def execution_status(self, session_id, execution_id):
        """查询执行结果，查询时不等待运行中的沙箱任务。"""
        existing = self.store.get_execution(session_id, execution_id)
        if existing is None:
            raise RequestError(HTTPStatus.NOT_FOUND, "找不到这个 execution_id")
        _, state, result = existing
        return self._execution_body(execution_id, state, result)

    def put_input(self, session_id, filename, content):
        """把输入送进就绪沙箱，并更新会话活动时间。"""
        try:
            path = sandbox_files.input_path(filename)
        except ValueError as error:
            raise RequestError(HTTPStatus.BAD_REQUEST, "输入文件名无效") from error
        with self._lock_for(session_id):
            record, sandbox = self._require_ready_sandbox(session_id)
            sandbox_files.write_input(sandbox, filename, content)
            self._ready(record)
        return {"path": path, "size_bytes": len(content)}

    def publish_report(self, session_id, filename="report.txt"):
        """收集沙箱报告并发布一个与容器生命周期独立的副本。"""
        with self._lock_for(session_id):
            record, sandbox = self._require_ready_sandbox(session_id)
            content = sandbox_files.collect_report(sandbox, filename)
            self._ready(record)
            artifact_id = sandbox_files.publish_report(self.artifacts, session_id, content)
            try:
                with closing(sqlite3.connect(self.store.database)) as db, db:
                    db.execute("INSERT INTO published_artifacts(session_id, artifact_id, filename, size_bytes) VALUES (?, ?, ?, ?)",
                               (session_id, artifact_id, filename, len(content)))
            except sqlite3.Error:
                (self.artifacts / session_id / artifact_id).unlink(missing_ok=True)
                raise
        return {"artifact_id": artifact_id, "filename": filename, "size_bytes": len(content)}

    def list_artifacts(self, session_id):
        """列出本会话已经发布的产物，容器释放后仍可查询。"""
        with closing(sqlite3.connect(self.store.database)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT artifact_id, filename, size_bytes, created_at FROM published_artifacts WHERE session_id = ? ORDER BY rowid", (session_id,))
            return {"artifacts": [dict(row) for row in rows]}

    def read_artifact(self, session_id, artifact_id):
        """按会话和产物 ID 查询已经发布的报告。"""
        return sandbox_files.read_artifact(self.artifacts, session_id, artifact_id)

    def _delete_locked(self, record, sandbox):
        """在已持有会话锁时释放容器，再移除绑定记录。"""
        self.store.save(replace(record, state="deleting"))
        if sandbox:
            error = sandbox.close()
            if error and self._locate(record) is not None:
                raise RuntimeError(f"删除容器失败：{error}")
        self.store.delete(record.session_id)

    def delete(self, session_id):
        """锁定会话并释放它当前绑定的沙箱。"""
        with self._lock_for(session_id):
            record = self.store.get(session_id)
            if record:
                self._delete_locked(record, self._locate(record))

    def collect_idle(self):
        """复核回收候选，释放仍为空闲或待删除的沙箱。"""
        for session_id in self.store.due_for_cleanup(self.clock() - self.idle_ttl):
            lock = self._lock_for(session_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                record = self.store.get(session_id)
                cutoff = self.clock() - self.idle_ttl
                if record and (
                    record.state == "deleting"
                    or (record.state == "ready" and record.last_activity <= cutoff)
                ):
                    self._delete_locked(record, self._locate(record))
                    logger.info("已回收会话 %s 的沙箱", session_id)
            except (*DOCKER_ERRORS, sqlite3.Error):
                logger.exception("清理会话 %s 失败，将在下一轮重试", session_id)
            finally:
                lock.release()


class SandboxHandler(BaseHTTPRequestHandler):
    timeout = 15

    def __init__(self, *args, service, **kwargs):
        """把沙箱管理服务交给当前 HTTP 请求处理器。"""
        self.service = service
        super().__init__(*args, **kwargs)

    def do_GET(self):
        """接收状态查询或产物下载请求。"""
        self._handle("GET")

    def do_POST(self):
        """接收建箱、执行或文件操作请求。"""
        self._handle("POST")

    def do_DELETE(self):
        """接收释放会话沙箱的 DELETE 请求。"""
        self._handle("DELETE")

    def _handle(self, method):
        """处理请求并返回 JSON 或报告字节。"""
        try:
            status, body = self._dispatch(method)
        except (RequestError, sandbox_files.SandboxFileError) as error:
            status, body = error.status, {"error": str(error)}
        except DOCKER_ERRORS as error:
            detail = (getattr(error, "stderr", "") or str(error)).strip()
            status, body = HTTPStatus.BAD_GATEWAY, {"infrastructure_error": detail}
        except sqlite3.Error:
            logger.exception("会话记录访问失败")
            status, body = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "会话记录访问失败"}
        self.send_response(status)
        if isinstance(body, bytes):
            payload = body
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="report.txt"')
        else:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        try:
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            logger.info("客户端已断开，结束本次响应")

    def _dispatch(self, method):
        """按 HTTP 方法和路径调用对应的沙箱操作。"""
        host = self.headers.get("Host", "").split(":", 1)[0].lower()
        if host not in {"localhost", "127.0.0.1"}:
            raise RequestError(HTTPStatus.BAD_REQUEST, "请使用本机回环地址")
        path = urlsplit(self.path).path.strip("/").split("/")
        match method, path:
            case "POST", ["sandboxes"]:
                session = self._session_id(self._json_body().get("session_id"))
                return HTTPStatus.OK, self.service.get_or_create(session)
            case "GET", ["sandboxes", session]:
                return HTTPStatus.OK, self.service.status(self._session_id(session))
            case "DELETE", ["sandboxes", session]:
                session = self._session_id(session)
                self.service.delete(session)
                return HTTPStatus.OK, {"session_id": session, "released": True}
            case "POST", ["sandboxes", session, ("exec" | "commands") as endpoint]:
                session = self._session_id(session)
                request = self._json_body()
                bash = endpoint == "commands"
                field = "command" if bash else "code"
                if bash and request.keys() - {"command", "execution_id"}:
                    raise RequestError(HTTPStatus.BAD_REQUEST, "请求只接受 command 和 execution_id")
                source = request.get(field)
                if not isinstance(source, str) or not source.strip() or "\x00" in source:
                    language = "Bash 命令" if bash else "Python 代码"
                    raise RequestError(HTTPStatus.BAD_REQUEST, f"{field} 必须是非空的 {language}")
                execution_id = request.get("execution_id")
                if execution_id is None:
                    execution_id = uuid.uuid4().hex
                result = self.service.execute(session, self._execution_id(execution_id), source, bash=bash)
                status = {
                    "interrupted": HTTPStatus.CONFLICT,
                    "timed_out": HTTPStatus.BAD_GATEWAY,
                    "infrastructure_error": HTTPStatus.BAD_GATEWAY,
                }.get(result["state"], HTTPStatus.OK)
                return status, result
            case "GET", ["sandboxes", session, "executions", execution_id]:
                result = self.service.execution_status(self._session_id(session), self._execution_id(execution_id))
                return HTTPStatus.OK, result
            case "POST", ["sandboxes", session, "input"]:
                session = self._session_id(session)
                if self.headers.get_content_type() != "text/csv":
                    raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请上传 text/csv")
                return HTTPStatus.OK, self.service.put_input(session, "input.csv", self._request_body())
            case "POST", ["sandboxes", session, "input", name]:
                session = self._session_id(session)
                if self.headers.get_content_type() != "application/octet-stream":
                    raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请上传 application/octet-stream")
                try:
                    filename = unquote(name, errors="strict")
                except UnicodeError as error:
                    raise RequestError(HTTPStatus.BAD_REQUEST, "输入文件名须能编码为 UTF-8") from error
                data = self._request_body(max_bytes=sandbox_files.MAX_INPUT_BYTES, allow_empty=True)
                return HTTPStatus.OK, self.service.put_input(session, filename, data)
            case "POST", ["sandboxes", session, "artifacts"]:
                return HTTPStatus.CREATED, self.service.publish_report(self._session_id(session))
            case "POST", ["sandboxes", session, "artifacts", "files"]:
                request = self._json_body()
                if set(request) != {"filename"} or not isinstance(request["filename"], str):
                    raise RequestError(HTTPStatus.BAD_REQUEST, "请求必须包含 filename")
                return HTTPStatus.CREATED, self.service.publish_report(self._session_id(session), request["filename"])
            case "GET", ["sandboxes", session, "artifacts"]:
                return HTTPStatus.OK, self.service.list_artifacts(self._session_id(session))
            case "GET", ["sandboxes", session, "artifacts", artifact_id]:
                return HTTPStatus.OK, self.service.read_artifact(self._session_id(session), artifact_id)
            case "POST", ["sandboxes", session, "artifacts", artifact_id, "restore"]:
                session = self._session_id(session)
                content = self.service.read_artifact(session, artifact_id)
                return HTTPStatus.OK, self.service.put_input(session, "report.txt", content)
        raise RequestError(HTTPStatus.NOT_FOUND, "找不到这个接口")

    def _session_id(self, value):
        """校验并返回请求里的会话 ID。"""
        if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
            raise RequestError(HTTPStatus.BAD_REQUEST, "session_id 需要 1 至 64 个字符，以字母或数字开头")
        return value

    def _execution_id(self, value):
        """校验并返回请求里的执行 ID。"""
        if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
            raise RequestError(HTTPStatus.BAD_REQUEST, "execution_id 需要 1 至 64 个字符，以字母或数字开头")
        return value

    def _json_body(self):
        """读取并校验 HTTP 请求中的 JSON 对象。"""
        if self.headers.get_content_type() != "application/json":
            raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请发送 application/json")
        payload = self._request_body("缺少 JSON 请求体")
        try:
            body = json.loads(payload)
        except (UnicodeError, ValueError, RecursionError) as error:
            raise RequestError(HTTPStatus.BAD_REQUEST, "无效的 JSON 请求体") from error
        if not isinstance(body, dict):
            raise RequestError(HTTPStatus.BAD_REQUEST, "请求体须为 JSON 对象")
        return body

    def _request_body(self, missing_message="缺少请求体", *, max_bytes=MAX_REQUEST_BYTES, allow_empty=False):
        """按 Content-Length 读取有上限的完整请求体。"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise RequestError(HTTPStatus.BAD_REQUEST, "Content-Length 无效") from error
        if length > max_bytes:
            raise RequestError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"请求体超过 {max_bytes // 1024} KiB")
        if length < 0 or (length == 0 and not allow_empty):
            raise RequestError(HTTPStatus.BAD_REQUEST, missing_message)
        try:
            body = self.rfile.read(length)
        except TimeoutError as error:
            raise RequestError(HTTPStatus.REQUEST_TIMEOUT, "读取请求超时") from error
        if len(body) != length:
            raise RequestError(HTTPStatus.BAD_REQUEST, "请求体未传输完整")
        return body


def serve(database, port, idle_ttl, *, command_timeout=sandbox_execution.TIME_LIMIT):
    """锁定数据库文件并启动本机 HTTP 服务和回收线程。"""
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_suffix(database.suffix + ".lock").open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("已有一个管理服务使用这个 SQLite 文件") from error

        service = SandboxService(database, idle_ttl, command_timeout=command_timeout)
        stop = threading.Event()

        def sweep():
            """在服务运行期间定期检查并回收空闲沙箱。"""
            while not stop.wait(min(1, idle_ttl)):
                try:
                    service.collect_idle()
                except sqlite3.Error:
                    logger.exception("读取待回收会话失败")

        worker = threading.Thread(target=sweep, name="idle-sandbox-sweeper")
        handler = partial(SandboxHandler, service=service)
        with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
            server.daemon_threads = False
            worker.start()
            logger.info("沙箱管理服务监听 http://127.0.0.1:%d，记录位于 %s", server.server_port, database)
            try:
                server.serve_forever()
            finally:
                stop.set()
                worker.join()


def _stop_server(_signum, _frame):
    """收到终止信号后，让服务进入退出流程。"""
    raise KeyboardInterrupt


def main():
    """解析命令行参数并启动管理服务。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 agent.local.yaml")
    parser.add_argument("--port", type=int, help="监听端口，可覆盖配置文件")
    parser.add_argument("--db", type=Path, default=Path.home() / ".local/state/agent-app/sandboxes.sqlite3")
    parser.add_argument("--idle-ttl", type=float, default=300, help="空闲回收时间，单位为秒")
    parser.add_argument("--command-timeout", type=int, default=sandbox_execution.TIME_LIMIT,
                        help="Bash 执行超时，单位为秒（1 至 120，默认 5）")
    args = parser.parse_args()
    if not math.isfinite(args.idle_ttl) or args.idle_ttl <= 0:
        parser.error("--idle-ttl 必须是有限正数")
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("--port 必须是 0 到 65535 之间的端口")
    if not 1 <= args.command_timeout <= 120:
        parser.error("--command-timeout 必须是 1 到 120 之间的秒数")
    try:
        settings = load_settings(args.config)
    except SettingsError as error:
        parser.error(str(error))
    port = args.port if args.port is not None else settings.sandbox_port
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _stop_server)
    try:
        serve(args.db.resolve(), port, args.idle_ttl, command_timeout=args.command_timeout)
    except KeyboardInterrupt:
        logger.info("管理服务已退出")
    except (OSError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
