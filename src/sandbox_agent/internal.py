"""CLI for durable jobs. No host agent or model is constructed here."""
import json
import sys
from pathlib import Path
from uuid import uuid4, uuid5, NAMESPACE_URL

from sandbox_client.jobs import JobClient, TERMINAL
from sandbox_client.http import SandboxError, SandboxTransportError
from sandbox_common.contract import input_path
from .history import compact_history, user_task
from .run_state import RunCheckpoint
from .utils.progress import RunProgress
from .utils.task_files import read_input_files, save_report, HOST_INPUT_LIMIT, TaskFileError

PROGRESS = {"model.started": "模型轮次开始", "model.completed": "模型轮次结果",
            "tool.started": "工具执行开始", "tool.completed": "工具执行结果"}


EVENT_TEXT = {"job.queued": "任务已排队", "job.running": "准备工作区", "job.collecting": "收集产物",
              "artifact.saved": "服务端已保存产物", "job.completed": "任务完成", "job.failed": "任务失败",
              "job.timed_out": "任务超时", "job.interrupted": "任务中断"}


def watch(runtime, client, job):
    progress = RunProgress(enabled=not runtime.args.no_progress, trace=runtime.trace)
    for event, data in client.events(job):
        if event in PROGRESS:
            progress(PROGRESS[event], data)
            continue
        if runtime.trace:
            runtime.trace(event, data)
        if event == "sandbox.ready":
            print("沙箱会话：", data["session_id"], "（复用）" if data["reused"] else "（空工作区）", flush=True)
        elif not runtime.args.no_progress:
            if event == "capability.completed":
                print(f"[网关] {data.get('target', data['tool'])} · {data['status']}（{data['duration_ms']} ms）", file=sys.stderr, flush=True)
                continue
            text = EVENT_TEXT.get(event, event)
            print(f"[进度] {text} {data.get('filename', '')}".rstrip(), file=sys.stderr, flush=True)


def fetch(client, result):
    total = 0
    for item in result["artifacts"]:
        name, size = item["name"], item["size"]
        try:
            input_path(name)
        except (TypeError, ValueError) as error:
            raise SandboxError("服务返回非法产物名") from error
        if type(size) is not int or not 0 <= size <= HOST_INPUT_LIMIT - total:
            raise SandboxError("产物大小超限")
        total += size
        yield name, client.artifact(result["job_id"], name, size)


def sync(conversation, client, state, result):
    if state["status"] != "Pending" or result["status"] not in TERMINAL:
        return
    completed = result["status"] == "completed"
    artifacts = []
    if completed:
        for name, data in fetch(client, result):
            identifier = uuid5(NAMESPACE_URL, f"{client.base_url}/jobs/{result['job_id']}/{name}").hex
            artifacts.append(conversation.publish_artifact(name, data, artifact_id=identifier))
    state.pop("existing_artifact_ids", None)
    state.update(status="Submitted" if completed else result["status"], submission=result.get("answer"),
                 error=result.get("error"), finished_at=result["finished_at"],
                 artifact_ids=[a["artifact_id"] for a in artifacts])
    state["cleanup"]["status"] = result["cleanup_status"]
    state["delivery"] = {"status": "published" if artifacts else "not_requested",
                         "files": [dict(a, status="published") for a in artifacts]}
    conversation.finish_job(state, result["answer"] if completed else None)


def sync_pending(conversation, *, require_idle=True):
    state = conversation.last_attempt()
    if state and state.get("mode") == "internal" and state["status"] == "Pending":
        client = JobClient(state["server"])
        try:
            result = client.job(state["job_id"])
        except SandboxError:
            if require_idle:
                raise
            return
        if require_idle and result["status"] not in TERMINAL:
            raise SandboxError(f"该对话仍在执行任务 {state['job_id']}")
        sync(conversation, client, state, result)


def history_for_job(conversation, budget):
    if not conversation:
        return []
    # Do not forward external tool logs, prompts or provider response metadata.
    messages = []
    for msg in conversation.messages():
        role, content = msg.get("role"), msg.get("content")
        if role == "user" and isinstance(content, str) and content.startswith("Complete this user task:"):
            messages.append({"role": role, "content": user_task(msg)})
        elif role == "assistant" and not msg.get("tool_calls") and isinstance(content, str):
            messages.append({"role": role, "content": content})
    return compact_history(messages, budget)


def dispatch(runtime, input_dir, output_dir):
    args, conversation = runtime.args, runtime.conversation
    client = JobClient(args.sandbox_url)
    binding = "internal:" + args.sandbox_url
    if args.list_jobs:
        print(json.dumps(client.checked("GET", "/jobs")["jobs"], ensure_ascii=False, indent=2))
        return 0
    if args.release_workspace:
        sync_pending(conversation)
        session = conversation.docker_session(binding)
        if session:
            client.checked("DELETE", f"/job-workspaces/{session}")
            conversation.remove_docker_session(binding, session)
            for run in conversation.runs():
                if (run.get("mode") == "internal" and run["workspace"]["sandbox_id"] == session
                        and run["cleanup"]["status"] == "retained"):
                    run["cleanup"]["status"] = "released"
                    conversation.save_attempt(run)
                    break
        print("内置工作区已释放" if session else "没有匹配的内置工作区")
        return 0

    state = None
    job = args.show_job or args.download_job or args.watch_job
    if job:
        if conversation:
            state = conversation.run(job)
            if not state or state.get("server") != args.sandbox_url or state.get("job_id") != job:
                raise SandboxError("该对话没有此服务的任务")
    else:
        if conversation:
            sync_pending(conversation)
        capabilities = client.get_capabilities()
        if not capabilities.get("internal_agent"):
            raise SandboxError("服务未启用内置 Agent，请用 sandbox.internal.yaml 启动")
        limits = capabilities["files"]
        paths = [Path(input_dir) / p if input_dir and not p.is_absolute() else p for p in args.input]
        inputs = read_input_files(paths, limit=min(HOST_INPUT_LIMIT, limits["max_file_size"]),
                                  total_limit=min(HOST_INPUT_LIMIT, limits["max_input_total"]))
        history = history_for_job(conversation, args.history_chars)
        session = conversation.docker_session(binding, create=True) if conversation else None
        job = uuid4().hex
        if conversation:
            checkpoint = RunCheckpoint(conversation, args.task, inputs=list(inputs), output=None)
            job = checkpoint.run_id
            state = checkpoint.state
            state.update(job_id=job, mode="internal", server=args.sandbox_url, status="Pending",
                         workspace={"backend": "internal", "sandbox_id": session}, cleanup={"status": "pending"})
            checkpoint.save()
        print("任务 ID：", job, flush=True)
        try:
            client.submit(args.task, inputs, job_id=job, session=session, history=history, step_limit=args.step_limit)
        except SandboxTransportError:
            raise
        except SandboxError as error:
            if conversation:
                state["error"] = str(error)
                checkpoint.finish("Rejected")
            raise
        if runtime.trace:
            runtime.trace("任务提交", {"job_id": job, "session_id": session, "inputs": list(inputs)})
        if args.detach:
            return 0

    if args.task or args.watch_job:
        watch(runtime, client, job)
    result = client.job(job)
    if conversation:
        sync(conversation, client, state, result)
    if runtime.trace:
        runtime.trace("任务结果", result)
    if args.show_job:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"任务状态：{result['status']}，工作区：{result['cleanup_status']}")
    if result["status"] != "completed":
        print(result.get("error") or "任务尚未完成", file=sys.stderr)
        return 1
    print(result["answer"])
    if args.download_job and not output_dir:
        raise SandboxError("下载需要 --output-dir")
    if output_dir and not args.watch_job:
        if conversation:
            from .run_state import update_delivery_status
            delivery = state["delivery"]
            for item in delivery["files"]:
                name, data = conversation.read_local_artifact(item["artifact_id"])
                path = Path(output_dir) / name
                try:
                    save_report(path, data)
                except TaskFileError as exc:
                    item.update(status="failed", error=str(exc))
                    raise
                else:
                    item.update(status="delivered", exported_to=str(path))
                    item.pop("error", None)
                    print("产物已保存：", path)
                finally:
                    update_delivery_status(delivery)
                    conversation.save_attempt(state)
        else:
            for name, data in fetch(client, result):
                path = Path(output_dir) / name
                save_report(path, data)
                print("产物已保存：", path)
    elif result["artifacts"]:
        print("已发布产物：", ", ".join(item["name"] for item in result["artifacts"]))
    return 0
