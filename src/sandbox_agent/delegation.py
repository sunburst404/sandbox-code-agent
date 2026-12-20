"""Delegate self-contained artifact tasks to the local sandbox job service."""

import json
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sandbox_agent.artifacts import publish_content
from sandbox_agent.file_tools import definition
from sandbox_client.jobs import TERMINAL, JobClient
from sandbox_client.http import SandboxError, SandboxTransportError
from sandbox_common.contract import ARTIFACT_ID_PATTERN, input_path
from sandbox_agent.utils.task_files import HOST_INPUT_LIMIT, TaskFileError


DELEGATE_JOB = definition("delegate_job", "Delegate a self-contained task to a sandbox agent and receive its published files. "
                          "Use task and artifacts to start a new job, or use only job_id to collect an existing job.", {
    "task": {"type": "string", "description": "Goal and success criteria for the sandbox agent"},
    "artifacts": {"type": "array", "items": {"type": "string"}, "description": "Required output file basenames"},
    "input_name": {"type": "string", "description": "One file already supplied by the user with --input"},
    "input_file_id": {"type": "string", "description": "One file ID returned by list_inputs, instead of input_name"},
    "job_id": {"type": "string", "description": "Previously recorded job from this conversation; collect without resubmitting"},
}, [])


class DelegateJob:
    def __init__(self, client: JobClient, checkpoint, files, inputs: dict[str, bytes], *, wait_seconds: int, progress):
        self.client, self.checkpoint, self.files, self.inputs = client, checkpoint, files, inputs
        self.wait_seconds, self.progress = wait_seconds, progress

    def _submit(self, args: dict) -> dict:
        names, task = args.get("artifacts"), args.get("task")
        if not isinstance(names, list) or not 1 <= len(names) <= 10 or any(
                not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
            raise ValueError("artifacts 须包含 1 至 10 个互不重复的简单文件名")
        for name in names:
            input_path(name)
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
        request = task + "\nRequired output filenames: " + json.dumps(names, ensure_ascii=False)
        job_id = self.client.submit(request, {source_name: content} if content is not None else {})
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
            if status == "completed":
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
            if type(sizes.get(name)) is not int or not 0 <= sizes[name] <= HOST_INPUT_LIMIT:
                raise ValueError(f"缺少所需产物或大小无效：{name}")
        if sum(sizes[name] for name in names) > HOST_INPUT_LIMIT:
            raise ValueError("委托产物超过宿主机接收上限")
        job_id = record["job_id"]
        for name in names:
            if name in record["delivered"]:
                continue
            destination = Path(self.files.output_dir) / name
            data = self.client.artifact(job_id, name, sizes[name])
            artifact_id = uuid5(NAMESPACE_URL, f"{self.client.base_url}/jobs/{job_id}/artifacts/{name}").hex

            def publish(_filename, path, *, on_published):
                return publish_content(self.files.conversation, path, data, artifact_id=artifact_id,
                                       on_published=on_published, trace=self.files.env.trace, source={"job_id": job_id})

            record["delivered"][name] = self.checkpoint.publish(publish, name, destination)
            self.checkpoint.save()
