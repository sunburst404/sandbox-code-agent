"""Submit a job once. Reconnect only to read its durable events or results."""
import json
import time
from http.client import HTTPConnection, HTTPException
from urllib.parse import quote
from uuid import uuid4

from sandbox_common.contract import ARTIFACT_ID_PATTERN
from .http import SandboxClient, SandboxError, SandboxTransportError

TERMINAL = {"completed", "failed", "interrupted", "timed_out"}


def upload(request, files):
    boundary = uuid4().hex
    parts = []

    def add(field, data, filename=""):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"{filename}\r\n\r\n'.encode())
        parts.extend([data, b"\r\n"])

    add("request", json.dumps(request, ensure_ascii=False).encode())
    for name, content in files.items():
        add("files", content, "; filename*=utf-8''" + quote(name, safe=""))
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def validate_id(job):
    if not ARTIFACT_ID_PATTERN.fullmatch(job):
        raise SandboxError("任务 ID 无效")


class JobClient(SandboxClient):
    def checked(self, method, path, *args, **kwargs):
        status, result = self.request(method, path, *args, **kwargs)
        if status not in (200, 202):
            raise SandboxError(result.get("error", f"任务请求失败 HTTP {status}"))
        return result

    def submit(self, task, files, *, job_id=None, session=None, history=None, step_limit=20):
        job = job_id or uuid4().hex
        request = {"job_id": job, "session_id": session or job, "retain": bool(session),
                   "task": task, "history": history or [], "step_limit": step_limit}
        body, mime = upload(request, files)
        try:
            result = self.checked("POST", "/jobs", body, content_type=mime, headers={"X-Agent-Job": "1"})
        except SandboxTransportError as error:
            raise SandboxTransportError(f"提交结果未知，请查询任务 {job}，不要重复提交") from error
        if result.get("job_id") != job:
            raise SandboxTransportError(f"服务返回任务 ID 不匹配，请查询 {job}")
        return job

    def job(self, job):
        validate_id(job)
        return self.checked("GET", f"/jobs/{job}")

    def artifact(self, job, name, size):
        validate_id(job)
        data = self.download(f"/jobs/{job}/artifacts/{quote(name, safe='')}", limit=size)
        if len(data) != size:
            raise SandboxError("产物下载长度不匹配")
        return data

    def events(self, job, cursor=0):
        validate_id(job)
        failures = 0
        while True:
            connection = HTTPConnection(self.host, self.port, timeout=20)
            try:
                connection.request("GET", f"/jobs/{job}/events", headers={"Last-Event-ID": str(cursor)})
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise SandboxError(f"事件请求失败 HTTP {response.status}")
                    event = {}
                    for line in response:
                        if line == b"\n" and event:
                            cursor = int(event["id"])
                            failures = 0
                            yield event["event"], json.loads(event["data"])
                            if event["event"].removeprefix("job.") in TERMINAL:
                                return
                            event = {}
                        elif line.strip() and not line.startswith(b":"):
                            key, _, value = line.decode().partition(": ")
                            event[key] = value.rstrip()
                if self.job(job)["status"] in TERMINAL:
                    return
            except (HTTPException, OSError, SandboxTransportError):
                pass
            finally:
                connection.close()
            failures += 1
            if failures > 3:
                raise SandboxTransportError(f"事件连接中断，请用 --show-job {job} 查询")
            time.sleep(0.3 * failures)
