"""Job control plane and replayable one-way event stream."""
import json
from email.parser import BytesParser
from email.policy import HTTP
from urllib.parse import unquote

from sandbox_common.contract import ARTIFACT_ID_PATTERN, input_path
from .job_store import ACTIVE
from .manager import RequestError


def parse_upload(handler):
    limits = handler.service.config.files
    if handler.headers.get_content_type() != "multipart/form-data" or not handler.headers.get_boundary():
        raise RequestError(415, "任务需要 multipart/form-data")
    body = handler._request_body(max_bytes=limits.max_input_total + 1024**2)
    # Only count actual boundaries. A binary input can contain header-like text.
    boundary = handler.headers.get_boundary()
    if not boundary.isascii() or len(boundary) > 70:
        raise RequestError(400, "无效的 multipart 边界")
    if body.count(b"--" + boundary.encode()) > 66:
        raise RequestError(413, "输入文件数量超限")
    try:
        header = handler.headers["Content-Type"].encode("ascii")
        packet = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + header + b"\r\n\r\n" + body)
        if packet.defects or not packet.is_multipart():
            raise ValueError
        request = None
        files = {}
        for part in packet.iter_parts():
            field = part.get_param("name", header="content-disposition")
            content = part.get_payload(decode=True)
            if part.defects or part.is_multipart() or part.get("Content-Transfer-Encoding"):
                raise ValueError
            if field == "request" and request is None and len(content) <= 768 * 1024:
                request = json.loads(content)
            elif field == "files" and len(files) < 64:
                name = part.get_filename()
                input_path(name)
                if name in files:
                    raise ValueError
                if len(content) > limits.max_file_size:
                    raise RequestError(413, "文件超过单文件上限")
                files[name] = content
            else:
                raise ValueError
        if sum(map(len, files.values())) > limits.max_input_total:
            raise RequestError(413, "输入文件合计超限")
        if not isinstance(request, dict) or set(request) != {"task","job_id","session_id","retain","history","step_limit"}:
            raise ValueError
        for key in ("job_id", "session_id"):
            if not ARTIFACT_ID_PATTERN.fullmatch(request[key]):
                raise ValueError
        if (not isinstance(request["task"], str) or not request["task"].strip()
                or type(request["retain"]) is not bool or type(request["step_limit"]) is not int
                or request["step_limit"] <= 0 or not isinstance(request["history"], list)):
            raise ValueError
        for msg in request["history"]:
            if (not isinstance(msg, dict) or set(msg) != {"role","content"} or msg["role"] not in ("user","assistant")
                    or not isinstance(msg["content"], str)):
                raise ValueError
        json.dumps(request, ensure_ascii=False).encode()
        return request, files
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as error:
        raise RequestError(400, "无效的任务、历史或输入文件") from error


def stream(handler, manager, job):
    store = manager.store
    store.get(job)
    try:
        cursor = int(handler.headers.get("Last-Event-ID", "0"))
        if not 0 <= cursor < 2**63:
            raise ValueError
    except ValueError:
        raise RequestError(400, "事件 ID 无效")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        while not manager.stop.is_set():
            with store.changed:
                rows = store.events(job, cursor)
                if not rows:
                    if store.get(job)["status"] not in ACTIVE:
                        # A terminal commit can race the first SELECT.
                        rows = store.events(job, cursor)
                        if not rows:
                            return
                    else:
                        store.changed.wait(timeout=5)
            if not rows:
                handler.wfile.write(b": ping\n\n")
            for cursor, name, data in rows:
                handler.wfile.write(f"id: {cursor}\nevent: {name}\ndata: {data}\n\n".encode())
            handler.wfile.flush()
    except OSError:
        return


def dispatch(handler, manager, method, path):
    if manager is None:
        raise RequestError(404, "请启用 internal_agent 并重启服务")
    if handler.headers.get("Origin") or (method == "POST" and handler.headers.get("X-Agent-Job") != "1"):
        raise RequestError(403, "请通过本机任务客户端访问")
    if len(path) > 1 and not ARTIFACT_ID_PATTERN.fullmatch(path[1]):
        raise RequestError(400, "任务或会话 ID 无效")
    store = manager.store
    match method, path:
        case "POST", ["jobs"]:
            request, files = parse_upload(handler)
            manager.submit(request, files)
            return 202, {"job_id": request["job_id"]}
        case "GET", ["jobs"]:
            return 200, {"jobs": store.recent()}
        case "GET", ["jobs", job]:
            return 200, store.get(job)
        case "GET", ["jobs", job, "events"]:
            stream(handler, manager, job)
            return None
        case "GET", ["jobs", job, "artifacts", name]:
            return 200, store.artifact(job, unquote(name))
        case "DELETE", ["job-workspaces", session]:
            manager.release(session)
            return 200, {"released": True}
    raise RequestError(404, "未知任务接口")
