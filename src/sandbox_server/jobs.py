"""Run a bounded number of jobs, with workspace lifetime independent of HTTP clients."""
import hashlib
import json
import logging
import subprocess
import threading
import time

from sandbox_common.contract import input_path, output_path
from . import files
from .gateway import ModelProvider
from .runner import run_agent
from .job_store import JobStore, ACTIVE
from .manager import RequestError

logger = logging.getLogger(__name__)


def output_versions(sandbox):
    """在会话锁内先取快照，只传输摘要。快照失败时禁止跳过检查。"""
    if not sandbox.idle():
        raise RuntimeError("工作区仍有活动进程")
    proc = subprocess.run(["docker", "exec", sandbox.container_id, "python", "-I", "-B", "-m",
                           "internal_agent.snapshot", str(sandbox.config.files.max_file_size)],
                          capture_output=True, timeout=10)
    if proc.returncode:
        raise RuntimeError("无法生成输出快照，请检查内置镜像、目录权限及输出文件数量（最多 256）")
    return json.loads(proc.stdout)


def collect_artifacts(sandbox, names, versions, deadline):
    artifacts = {}
    for name in names:
        if time.monotonic() >= deadline:
            raise TimeoutError("任务超时")
        data = files.operate(sandbox, "read", output_path(name))
        if name in versions and hashlib.sha256(data).hexdigest() == versions[name]:
            raise ValueError(f"拒绝交付本轮内容未更新的旧文件：{name}")
        artifacts[name] = data
        if sum(map(len, artifacts.values())) > sandbox.config.files.max_input_total:
            raise ValueError("产物合计超过传输上限")
    return artifacts


class JobManager:
    def __init__(self, service, config):
        self.service = service
        self.config = config
        self.model = ModelProvider(config.model_file)
        service.internal_config = service.config.model_copy(update={"image": config.image, "workdir": "/workspace"})
        self.packages = service._image_info(config.image).get("packages", [])
        self.store = JobStore(service.store.database)
        self.stop = threading.Event()
        self.workers = [
            threading.Thread(target=self.run, name=f"agent-jobs-{i}")
            for i in range(config.max_concurrent_jobs)
        ]
        self.lifecycle = threading.Lock()
        self.recovering = set()
        self.health_lock = threading.Lock()

    def submit(self, request, inputs):
        with self.lifecycle:
            self.store.submit(request, inputs)

    def release(self, session):
        with self.lifecycle:
            if any(row["session_id"] == session for row in self.store.pending(ACTIVE)):
                raise RequestError(409, "该工作区仍有任务")
            self.service.delete("internal:" + session)

    def close(self):
        self.stop.set()
        self.store.notify()
        for worker in self.workers:
            worker.join()

    def cleanup(self, key):
        try:
            self.service.delete(key)
            return "released"
        except Exception:
            logger.exception("任务工作区清理失败")
            return "failed"

    def recover(self, job, session):
        # 只修复未完成的记录。collecting 已原子保存回答和产物。
        status = self.store.get(job)["status"]
        if status not in ("running", "collecting"):
            return
        done = status == "collecting"
        self.store.finish(job, "completed" if done else "interrupted", self.cleanup("internal:" + session),
                          None if done else "任务中断，未自动重试")

    def start(self):
        for job, session in self.store.pending(("running", "collecting")):
            self.recover(job, session)
        for worker in self.workers:
            worker.start()

    def worker_status(self):
        with self.health_lock:
            return {"configured": len(self.workers), "alive": sum(w.is_alive() for w in self.workers),
                    "recovering": len(self.recovering)}

    def run(self):
        worker = threading.current_thread()
        claimed = None
        outcome = None
        delay = 0.1
        while not self.stop.is_set():
            try:
                # 上一轮异常退出时只做收尾，绝不重新运行可能已产生副作用的任务。
                if claimed is not None:
                    if outcome is None:
                        self.recover(*claimed)
                    else:
                        self.store.finish(claimed[0], *outcome)
                    claimed = outcome = None
                with self.store.changed:
                    if self.stop.is_set():
                        return
                    claimed = self.store.claim()
                    with self.health_lock:
                        self.recovering.discard(worker)
                    if claimed is None:
                        delay = 0.1
                        self.store.changed.wait()
                        continue
                job, session = claimed
                outcome = self.execute(job, "internal:" + session)
                self.store.finish(job, *outcome)
                claimed = outcome = None
                delay = 0.1
            except Exception:
                with self.health_lock:
                    self.recovering.add(worker)
                logger.exception("任务调度异常，任务 %s，%.1f 秒后恢复", claimed[0] if claimed else "未领取", delay)
                self.stop.wait(delay)
                delay = min(delay * 2, 5.0)

    def execute(self, job, key):
        service = self.service
        status, error, cleanup = "failed", None, "not_started"
        with service._lock_for(key):
            safe_to_reuse = False
            opened = False
            try:
                deadline = time.monotonic() + self.config.task_timeout
                request, inputs = self.store.load_inputs(job)
                old = service.store.get(key)
                service.get_or_create(key)
                record, sandbox = service._require_ready_sandbox(key)
                opened = True
                reused = old is not None and old.container_name == record.container_name
                self.store.event(job, "sandbox.ready", {"session_id": request["session_id"], "reused": reused})
                safe_to_reuse = True
                for name, data in inputs.items():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("任务超时")
                    files.operate(sandbox, "write", input_path(name), data)
                versions = output_versions(sandbox) if reused else {}
                task = dict(output_versions=versions, task=request["task"], files=list(inputs), reused=reused,
                            history=request["history"], packages=self.packages,
                            execution=dict(service.config.execution.model_dump(), timeout=service.command_timeout,
                                           shell=service.config.shell),
                            step_limit=min(request["step_limit"], self.config.step_limit))
                safe_to_reuse = False
                result = run_agent(sandbox, task, self.config, self.model,
                                   lambda name, data: self.store.event(job, name, data), self.stop, deadline)
                if not sandbox.idle():
                    raise RuntimeError("任务结束后仍有子进程")
                safe_to_reuse = True
                answer = result.get("answer")
                if result.get("exit_status"):
                    raise ValueError("Agent 停止：" + str(result.get("reason", result["exit_status"])))
                if not isinstance(answer, str) or not answer.strip() or len(answer.encode()) > 128 * 1024:
                    raise ValueError("Agent 未正常提交回答或回答过长")
                names = result["artifacts"]
                if (not isinstance(names, list) or len(names) > 64 or not all(isinstance(n, str) for n in names)
                        or len(set(names)) != len(names)):
                    raise ValueError("产物清单无效")
                artifacts = collect_artifacts(sandbox, names, versions, deadline)
                if time.monotonic() >= deadline:
                    raise TimeoutError("任务超时")
                self.store.collect(job, answer, artifacts)
                status = "completed"
            except Exception as exc:
                if self.stop.is_set():
                    status = "interrupted"
                elif isinstance(exc, TimeoutError) or time.monotonic() >= deadline:
                    status = "timed_out"
                error = str(exc)[:512] if isinstance(exc, (ValueError, RuntimeError, RequestError, TimeoutError, files.SandboxFileError)) else type(exc).__name__
                logger.warning("任务 %s %s: %s", job, status, error)
                if opened and not safe_to_reuse and request["retain"] and status == "failed":
                    # 模型出错后，只有确认 Agent 已经退出才能复用原来的文件。
                    try:
                        safe_to_reuse = sandbox.idle()
                    except Exception:
                        logger.warning("无法确认容器是否空闲，释放工作区")
            finally:
                if opened:
                    if safe_to_reuse and request["retain"]:
                        try:
                            service._ready(record)
                            cleanup = "retained"
                        except Exception:
                            logger.exception("无法更新工作区状态，尝试释放 %s", key)
                            cleanup = self.cleanup(key)
                    else:
                        cleanup = self.cleanup(key)
        return status, cleanup, error
