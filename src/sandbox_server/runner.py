"""One private Unix HTTP listener per running job. The container keeps only its directory."""
import json
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler
from socketserver import UnixStreamServer

import httpx

from .agent_protocol import Exchange, FRAME_LIMIT, decode, require
from .capabilities import CapabilityError, CapabilityGateway, remaining
from .docker import socket_dir
from .files import SandboxFileError


class JobChannel:
    def __init__(self, sandbox, task, config, model, emit, deadline):
        self.gateway = CapabilityGateway(config, model, sandbox)
        self.task = dict(task, enabled=self.gateway.enabled_tools())
        self.protocol = Exchange(task)
        self.limit = min(config.max_model_calls, task["step_limit"])
        self.emit = emit
        self.deadline = deadline
        self.token = self.result = self.error = self.installing = None
        self.package_error = None
        self.closed = False

    def post(self, path, body):
        p = self.protocol
        start = time.monotonic()
        if path == "/task":
            require(self.token is None)
            self.token = secrets.token_hex(32)
            return {"task": self.task, "token": self.token}
        if self.installing:
            key, names, start = self.installing
            require(path == "/install/finish" and body["tool_call_id"] == key)
            require(body["error"] in ("", "INVALID_TARGET", "PIP_INSTALL_FAILED", "WORKSPACE_LIMIT", "TIMEOUT"))
            self.installing = None
            packages = self.gateway.providers["install"]
            packages.files.clear()
            error = body['error'] and (self.package_error or body['error'])
            if time.monotonic() >= packages.deadline:
                error = "TIMEOUT"
            result = ({"returncode": 0, "output": "Installed: " + ", ".join(names)} if not error
                      else {"returncode": 1, "output": "", "error": error})
            return self.complete("install", result, start)
        if path == "/llm/chat":
            p.request(body["messages"])
            if p.round > self.limit:
                raise ValueError("模型调用次数超限")
            self.emit("model.started", {"round": p.round})
            try:
                message = self.gateway.complete(body["messages"], remaining(self.deadline))
            except Exception as exc:
                raise RuntimeError(f"模型请求失败（{type(exc).__name__}）") from None
            require(not self.closed)
            p.reply(message)
            self.emit("model.completed", {"round": p.round, "status": "succeeded",
                                          "duration_ms": round((time.monotonic()-start)*1000)})
            return message
        if path == "/capability":
            key = body["tool_call_id"]
            tool, args = p.capability(key)
            result = self.gateway.execute(tool, args, self.deadline)
            if "install" in result:
                self.installing = key, args["packages"], start
                self.package_error = None
                return result
            return self.complete(tool, result, start, args)
        if path == "/event":
            self.emit(*p.event(body["name"], body["data"]))
        elif path == "/result":
            self.result = p.result(body["result"])
        else:
            raise ValueError("无效的任务请求")
        return {}

    def complete(self, tool, result, start, args=None):
        require(not self.closed)
        self.protocol.response = result
        event = {"tool": tool, "round": self.protocol.round, "status": result.get("error", "succeeded"),
                 "duration_ms": round((time.monotonic()-start)*1000)}
        if tool == "mcp_call" and not result["returncode"]:
            event["target"] = f"{args['server']}.{args['tool']}"
        self.emit("capability.completed", event)
        return result


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def reply(self, status, data=b"", kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def authorized(self):
        job = self.server.job
        return (not job.closed and job.result is None and job.token is not None
                and secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + job.token))

    def do_POST(self):
        job = self.server.job
        if not self.authorized() and not (self.path == "/task" and job.token is None):
            # HTTPConnection sends headers and payload separately. Drain bounded bodies
            # before closing so the caller can reliably receive the 403.
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if 0 < size <= FRAME_LIMIT:
                    self.rfile.read(size)
            except (ValueError, OSError):
                pass
            return self.reply(403)
        try:
            length = int(self.headers["Content-Length"])
            require(0 < length <= FRAME_LIMIT and "Transfer-Encoding" not in self.headers)
            body = decode(self.path, self.rfile.read(length))
            data = json.dumps(job.post(self.path, body), ensure_ascii=False, allow_nan=False).encode()
            require(len(data) <= FRAME_LIMIT)
        except Exception as exc:
            job.error = exc
            return self.reply(400)
        self.reply(200, data)

    def do_GET(self):
        job = self.server.job
        if not self.authorized() or not job.installing:
            return self.reply(403)
        try:
            kind, data = job.gateway.providers["install"].serve(self.path)
        except CapabilityError as exc:
            job.package_error = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            job.package_error = "TIMEOUT"
        except SandboxFileError:
            job.package_error = "WORKSPACE_LIMIT"
        except Exception:
            job.package_error = "PACKAGE_FETCH_FAILED"
        else:
            return self.reply(200, data, kind)
        self.reply(404)


def run_agent(sandbox, task, config, model, emit, stop, deadline):
    job = JobChannel(sandbox, task, config, model, emit, deadline)
    path = socket_dir(sandbox.managed_name) / "gateway.sock"
    path.unlink(missing_ok=True)
    cmd = ["docker", "exec", "-w", "/workspace", sandbox.container_id, "timeout", "-k", "2",
           str(remaining(deadline)), "python", "-I", "-B", "-m", "internal_agent"]
    try:
        with UnixStreamServer(str(path), Handler) as server:
            server.job = job
            path.chmod(0o666)  # Private host parent (0700), read-only mount for container UID 65534.
            server.timeout = 0.1

            def serve():
                while not job.closed:
                    server.handle_request()

            thread = threading.Thread(target=serve, daemon=True)
            with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as proc:
                thread.start()
                try:
                    while proc.poll() is None:
                        if stop.wait(0.1):
                            raise RuntimeError("服务已停止")
                        remaining(deadline)
                    if job.error:
                        raise job.error
                    if proc.returncode or job.result is None:
                        raise RuntimeError("内置 Agent 异常退出或缺少结果，请检查镜像版本和 UDS 挂载")
                    return job.result
                finally:
                    job.closed = True
                    if proc.poll() is None:
                        proc.kill()
                    thread.join(timeout=0.3)
    finally:
        path.unlink(missing_ok=True)
