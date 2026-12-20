"""单机沙箱管理服务。SQLite 记录管理意图，Docker 提供运行状态。"""
import fcntl
import json
import logging
import sqlite3
import threading
import uuid
from contextlib import closing
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .manager import DOCKER_ERRORS, RequestError, SandboxService
from . import files
from sandbox_common.contract import ID_PATTERN

MAX_REQUEST_BYTES = 32 * 1024
logger = logging.getLogger(__name__)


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

    def do_PUT(self):
        self._handle("PUT")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_DELETE(self):
        """接收释放会话沙箱的 DELETE 请求。"""
        self._handle("DELETE")

    def _handle(self, method):
        """处理请求并返回 JSON 或报告字节。"""
        try:
            result = self._dispatch(method)
            if result is None:
                return
            status, body = result
        except (RequestError, files.SandboxFileError) as error:
            status, body = error.status, {"error": str(error)}
        except DOCKER_ERRORS as error:
            detail = str(getattr(error, "stderr", "") or error).strip()
            status, body = HTTPStatus.BAD_GATEWAY, {"infrastructure_error": detail}
        except sqlite3.Error:
            logger.exception("会话记录访问失败")
            status, body = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "会话记录访问失败"}
        self.send_response(status)
        if method == "HEAD" and status == 200:
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(body["size_bytes"]))
            self.send_header("ETag", '"' + body["version"] + '"')
            self.end_headers()
            return
        if isinstance(body, bytes):
            payload = body
            self.send_header("Content-Type", "application/octet-stream")
        else:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        try:
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            logger.info("客户端已断开，结束本次响应")

    def _dispatch(self, method):
        """按 HTTP 方法和路径调用对应的沙箱操作。"""
        host = self.headers.get("Host", "").split(":", 1)[0].lower()
        if host not in {"localhost", "127.0.0.1"}:
            raise RequestError(HTTPStatus.BAD_REQUEST, "请使用本机回环地址")
        path = urlsplit(self.path).path.strip("/").split("/")
        if path[0] in {"jobs", "job-workspaces"}:
            from .job_http import dispatch
            return dispatch(self, getattr(self.service, "jobs", None), method, path)
        match method, path:
            case "GET", ["health"]:
                return self._health()
            case "GET", ["capabilities"]:
                return 200, dict(self.service.describe_capabilities(), internal_agent=bool(getattr(self.service, "jobs", None)))
            case "POST", ["sandboxes"]:
                session = self._session_id(self._json_body().get("session_id"))
                return HTTPStatus.OK, self.service.get_or_create(session)
            case "GET", ["sandboxes", session]:
                return HTTPStatus.OK, self.service.status(self._session_id(session))
            case "DELETE", ["sandboxes", session]:
                session = self._session_id(session)
                self.service.delete(session)
                return HTTPStatus.OK, {"session_id": session, "released": True}
            case "POST", ["sandboxes", session, "commands"]:
                session = self._session_id(session)
                request = self._json_body()
                if request.keys() - {"command", "execution_id", "cwd", "timeout"}:
                    raise RequestError(400, "请求参数无效")
                source = request.get("command")
                if not isinstance(source, str) or not source.strip() or "\x00" in source:
                    raise RequestError(400, "command 必须是非空命令")
                execution_id = request.get("execution_id")
                if execution_id is None:
                    execution_id = uuid.uuid4().hex
                result = self.service.execute(session, self._execution_id(execution_id), source,
                                              cwd=request.get("cwd"),
                                              timeout=request.get("timeout"))
                status = {
                    "interrupted": HTTPStatus.CONFLICT,
                    "timed_out": HTTPStatus.BAD_GATEWAY,
                    "infrastructure_error": HTTPStatus.BAD_GATEWAY,
                }.get(result["state"], HTTPStatus.OK)
                return status, result
            case "GET", ["sandboxes", session, "executions", execution_id]:
                result = self.service.execution_status(self._session_id(session), self._execution_id(execution_id))
                return HTTPStatus.OK, result
            case _, ["sandboxes", session, ("files" | "directories") as resource]:
                session = self._session_id(session)
                try:
                    query = parse_qs(urlsplit(self.path).query, strict_parsing=True, errors="strict", max_num_fields=1)
                    target, = query.get("path", [])
                except ValueError as error:
                    raise RequestError(400, "请提供单个 path") from error
                if resource == "directories":
                    if method != "GET":
                        raise RequestError(405, "目录只支持 GET")
                    return 200, {"entries": self.service.file_operation(session, "list", target)}
                if method == "PUT":
                    if self.headers.get_content_type() != "application/octet-stream":
                        raise RequestError(415, "请上传 application/octet-stream")
                    data = self._request_body(max_bytes=self.service.config.files.max_file_size, allow_empty=True)
                    return 200, self.service.file_operation(session, "write", target, data)
                if method in {"GET", "HEAD"}:
                    return 200, self.service.file_operation(session, "read" if method == "GET" else "stat", target)
                raise RequestError(405, "文件只支持 GET、HEAD 或 PUT")
        raise RequestError(HTTPStatus.NOT_FOUND, "找不到这个接口")

    def _health(self):
        manager = self.service.jobs
        workers = manager.worker_status() if manager else None
        result = {"workers": workers, "status": "degraded"}
        try:
            with closing(sqlite3.connect(self.service.store.database, timeout=0.2)) as db:
                result["sandboxes"] = {"registered": db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]}
                if manager:
                    rows = db.execute("SELECT status, COUNT(*) FROM jobs "
                                      "WHERE status IN ('queued','running','collecting') GROUP BY status")
                    result["jobs"] = {"queued": 0, "running": 0, "collecting": 0, **dict(rows)}
        except sqlite3.Error:
            return 503, dict(result, database="unavailable")
        result["database"] = "readable"
        if manager and (manager.stop.is_set() or workers["alive"] < workers["configured"] or workers["recovering"]):
            return 503, result
        return 200, dict(result, status="healthy")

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


def serve(database, port, idle_ttl, *, command_timeout=None, config=None, internal=None):
    """锁定数据库文件并启动本机 HTTP 服务和回收线程。"""
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_suffix(database.suffix + ".lock").open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("已有一个管理服务使用这个 SQLite 文件") from error

        service = SandboxService(database, idle_ttl, command_timeout=command_timeout, config=config)
        service.jobs = None
        if internal and internal.enabled:
            from .jobs import JobManager
            service.jobs = JobManager(service, internal)
        stop = threading.Event()

        def sweep():
            """在服务运行期间定期检查并回收空闲沙箱。"""
            while not stop.wait(min(service.config.lifecycle.cleanup_interval, idle_ttl)):
                try:
                    service.collect_idle()
                except sqlite3.Error:
                    logger.exception("读取待回收会话失败")

        worker = threading.Thread(target=sweep, name="idle-sandbox-sweeper")
        handler = partial(SandboxHandler, service=service)
        with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
            server.daemon_threads = False
            if service.jobs:
                service.jobs.start()
            worker.start()
            logger.info("沙箱管理服务监听 http://127.0.0.1:%d，记录位于 %s", server.server_port, database)
            try:
                server.serve_forever()
            finally:
                stop.set()
                if service.jobs:
                    service.jobs.close()
                worker.join()
