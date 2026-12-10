"""Delegate self-contained artifact tasks to the local Capability Sandbox gateway."""

import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid4, uuid5

from agent_app.artifacts import publish_content
from agent_app.file_tools import definition
from agent_app.sandbox_client import SandboxClient, SandboxError, SandboxTransportError
from agent_app.sandbox_contract import ARTIFACT_ID_PATTERN
from agent_app.utils.task_files import TaskFileError


JOB_FILE = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.-]{0,100}")
TERMINAL = {"done", "failed", "cancelled"}
MAX_ARTIFACT_BYTES = 10_000_000
DELEGATE_JOB = definition("delegate_job", "Delegate a self-contained task to a sandbox agent and receive its published files. "
                          "Use task and artifacts to start a new job, or use only job_id to collect an existing job.", {
    "task": {"type": "string", "description": "Goal and success criteria for the sandbox agent"},
    "artifacts": {"type": "array", "items": {"type": "string"}, "description": "Required output file basenames"},
    "input_name": {"type": "string", "description": "One file already supplied by the user with --input"},
    "input_file_id": {"type": "string", "description": "One file ID returned by list_inputs, instead of input_name"},
    "job_id": {"type": "string", "description": "Previously recorded job from this conversation; collect without resubmitting"},
}, [])


class CapabilityClient(SandboxClient):
    def __init__(self, url: str, token: str):
        super().__init__(url, timeout=5)
        if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
            raise SandboxError("请设置有效的 CAPABILITY_SANDBOX_ADMIN_TOKEN")
        self._authorization = {"Authorization": "Bearer " + token}

    def _json(self, method: str, path: str, *, body=None, content_type=None) -> dict:
        status, _, data = self._request(method, path, body, content_type=content_type, headers=self._authorization)
        if status != 200:
            error = SandboxTransportError if status >= 500 or 300 <= status < 400 else SandboxError
            raise error(f"委托网关返回 HTTP {status}")
        return self._json_result(status, data)

    def submit(self, task: str, content: bytes | None) -> str:
        if content is None:
            body, media_type = urlencode({"task": task}).encode(), "application/x-www-form-urlencoded"
        else:
            boundary = uuid4().hex
            part = f"--{boundary}\r\n".encode()
            body = b"".join((part, b'Content-Disposition: form-data; name="task"\r\n\r\n', task.encode(), b"\r\n",
                            part, b'Content-Disposition: form-data; name="file"; filename="input.csv"\r\n',
                            b"Content-Type: application/octet-stream\r\n\r\n", content, b"\r\n",
                            f"--{boundary}--\r\n".encode()))
            media_type = "multipart/form-data; boundary=" + boundary
        try:
            payload = self._json("POST", "/api/jobs", body=body, content_type=media_type)
            job_id = payload.get("id")
            if not isinstance(job_id, str) or not ARTIFACT_ID_PATTERN.fullmatch(job_id):
                raise SandboxTransportError("响应缺少有效的 job_id")
        except SandboxTransportError as error:
            raise SandboxTransportError("委托提交结果未知。请先在网关检查任务记录，避免重复提交。") from error
        return job_id

    def job(self, job_id: str) -> dict:
        result = self._json("GET", f"/api/jobs/{job_id}")
        status = result.get("status")
        if result.get("id") != job_id or not isinstance(status, str) or status not in TERMINAL | {"queued", "running"}:
            raise SandboxTransportError("委托网关返回了无效的任务状态")
        return result

    def artifact(self, job_id: str, name: str, expected_size: int) -> bytes:
        status, content_type, data = self._request("GET", f"/api/jobs/{job_id}/artifacts/{name}",
                                                  headers=self._authorization, response_limit=MAX_ARTIFACT_BYTES)
        if status != 200 or content_type != "application/octet-stream" or len(data) != expected_size:
            raise SandboxError(f"委托产物下载失败或大小不符（HTTP {status}）：{name}")
        return data


class DelegateJob:
    def __init__(self, client: CapabilityClient, checkpoint, files, inputs: dict[str, bytes], *, wait_seconds: int, progress):
        self.client, self.checkpoint, self.files, self.inputs = client, checkpoint, files, inputs
        self.wait_seconds, self.progress = wait_seconds, progress

    def _submit(self, args: dict) -> dict:
        names, task = args.get("artifacts"), args.get("task")
        if not isinstance(names, list) or not 1 <= len(names) <= 10 or any(
                not isinstance(name, str) or not JOB_FILE.fullmatch(name) for name in names) or len(set(names)) != len(names):
            raise ValueError("artifacts 须包含 1 至 10 个互不重复的简单文件名")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task 须为非空字符串")
        inputs = set(args) - {"artifacts", "task"}
        if inputs not in (set(), {"input_name"}, {"input_file_id"}):
            raise ValueError("每次委托只接受一个 input_name 或 input_file_id")
        source_name, content = None, None
        if "input_name" in inputs:
            name = args["input_name"]
            if not isinstance(name, str) or name not in self.inputs:
                raise ValueError("input_name 须为用户显式上传的文件名")
            source_name, content = name, self.inputs[name]
        elif "input_file_id" in inputs:
            file_id = args["input_file_id"]
            if not isinstance(file_id, str):
                raise ValueError("input_file_id 须为 list_inputs 返回的文件 ID")
            source_name, content = self.files.read_input_candidate(file_id)
        specification = {"task": task, "input_filename": "input.csv" if content is not None else None,
                         "original_input_name": source_name, "required_artifacts": names}
        request = "Complete the task in this specification and publish the required artifacts using finish.\n"
        request += json.dumps(specification, ensure_ascii=False)
        if len(request) > 8000:
            raise ValueError("委托任务和产物说明合计不能超过 8000 字符")
        job_id = self.client.submit(request, content)
        return {"job_id": job_id, "gateway": self.client.base_url, "expected": names, "status": "queued", "delivered": {}}

    def _find(self, job_id) -> dict:
        if not isinstance(job_id, str) or not ARTIFACT_ID_PATTERN.fullmatch(job_id):
            raise ValueError("job_id 无效")
        for run in self.files.conversation.runs():
            record = run.get("delegated_jobs", {}).get(job_id)
            if record and record["gateway"] == self.client.base_url:
                return record
        raise ValueError("该对话在当前网关没有此委托任务")

    def _record(self, action: dict, record: dict) -> None:
        job_id = record["job_id"]
        record["tool_call_id"] = action.get("tool_call_id")
        self.checkpoint.state.setdefault("delegated_jobs", {})[job_id] = record
        self.checkpoint.state["last_tool"]["job_id"] = job_id
        self.checkpoint.save()
        self.progress("沙箱委托状态", {"job_id": job_id, "status": record["status"], "tool_call_id": record["tool_call_id"]})

    def execute(self, action: dict) -> dict:
        args = action["arguments"]
        try:
            record = self._find(args["job_id"]) if set(args) == {"job_id"} else self._submit(args)
        except SandboxTransportError:
            raise
        except (ValueError, SandboxError, OSError) as error:
            return {"output": "", "returncode": 1, "exception_info": str(error), "extra": {"sandbox_state": "rejected"}}

        job_id = record["job_id"]
        self._record(action, record)
        deadline = time.monotonic() + self.wait_seconds
        error = ""
        try:
            while True:
                result = self.client.job(job_id)
                status = result["status"]
                if status != record["status"]:
                    record["status"] = status
                    self._record(action, record)
                remaining = deadline - time.monotonic()
                if status in TERMINAL or remaining <= 0:
                    break
                time.sleep(min(0.5, remaining))
            if status == "done":
                self._collect(record, result.get("artifacts"))
            elif status in TERMINAL:
                error = f"内置 Agent 任务以 {status} 结束。"
            else:
                error = "等待时限已到，请用同一个 job_id 继续查询。"
        except (ValueError, SandboxError, TaskFileError) as exc:
            error = f"{exc}。可用同一个 job_id 继续查询。"

        output = {"job_id": job_id, "status": record["status"], "artifacts": list(record["delivered"].values())}
        return {"output": json.dumps(output, ensure_ascii=False), "returncode": 1 if error else 0,
                "exception_info": error, "extra": {"job_id": job_id, "sandbox_state": "error" if error else "succeeded"}}

    def _collect(self, record: dict, artifacts) -> None:
        if not isinstance(artifacts, list) or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                                                  for item in artifacts):
            raise ValueError("委托网关未返回有效的产物清单")
        sizes = {item["name"]: item.get("size") for item in artifacts}
        names = record["expected"]
        for name in names:
            if type(sizes.get(name)) is not int or not 0 <= sizes[name] <= MAX_ARTIFACT_BYTES:
                raise ValueError(f"缺少所需产物或大小无效：{name}")
        if sum(sizes[name] for name in names) > 25_000_000:
            raise ValueError("委托产物合计超过 25 MB")
        job_id = record["job_id"]
        for name in names:
            if name in record["delivered"]:
                continue
            destination = Path(self.files.output_dir) / name
            data = self.client.artifact(job_id, name, sizes[name])
            artifact_id = uuid5(NAMESPACE_URL, f"{self.client.base_url}/api/jobs/{job_id}/artifacts/{name}").hex

            def publish(_filename, path, *, on_published):
                return publish_content(self.files.conversation, path, data, artifact_id=artifact_id,
                                       on_published=on_published, trace=self.files.env.trace, source={"job_id": job_id})

            record["delivered"][name] = self.checkpoint.publish(publish, name, destination)
            self.checkpoint.save()
