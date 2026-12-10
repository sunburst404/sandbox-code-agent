"""运行精简版上游 Agent。"""
import argparse
import json
import os
import sqlite3
import sys
from functools import partial
from pathlib import Path

from agent_app.config.settings import SettingsError, load_settings, validate_opensandbox_url


def release_recorded_sandbox(record: dict, *, opensandbox_url: str, sandbox_url: str, api_key: str | None) -> None:
    from agent_app.conversation import ConversationError

    backend, server, sandbox_id = record["backend"], record["server"], record["sandbox_id"]
    if backend == "opensandbox":
        if server != opensandbox_url:
            raise ConversationError(f"该沙箱绑定到 {server}，请通过 --opensandbox-url 指定该地址")
        from agent_app.environments.opensandbox import release_sandbox

        release_sandbox(server, sandbox_id, api_key=api_key)
    else:
        if server != sandbox_url:
            raise ConversationError(f"该沙箱绑定到 {server}，请通过 --sandbox-backend docker --sandbox-url 指定该地址")
        from agent_app.environments.sandbox import SandboxEnvironment

        SandboxEnvironment(server, sandbox_id).release()


def main():
    parser = argparse.ArgumentParser(description="在沙箱中运行一次 Agent 任务")
    task_group = parser.add_mutually_exclusive_group()
    task_group.add_argument("--task", help="要完成的任务")
    task_group.add_argument("--resume", action="store_true", help="继续当前对话最近一次失败或中断的任务")
    parser.add_argument("--retry-unknown", action="store_true", help="允许 --resume 重试结果未知的工具调用")
    parser.add_argument("--last-attempt", action="store_true", help="查看当前对话的最近一次运行")
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 agent.local.yaml")
    parser.add_argument("--model", help="LiteLLM 模型名，可覆盖配置文件中的模型")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", help="宿主机模式的命令工作目录")
    parser.add_argument("--sandbox-backend", choices=("docker", "opensandbox"), help="沙箱后端，默认 opensandbox")
    parser.add_argument("--sandbox-port", type=int, help="本机 Docker 沙箱服务端口，可覆盖配置文件")
    parser.add_argument("--sandbox-url", help="本机 Docker 沙箱服务的 HTTP 地址")
    parser.add_argument("--opensandbox-url", help="OpenSandbox 管理服务地址，可覆盖配置文件")
    parser.add_argument("--session-id", help="指定可复用的 Docker 沙箱会话，任务结束后保留到空闲回收")
    parser.add_argument("--conversation", help="创建或继续指定 ID 的持久对话")
    parser.add_argument("--conversation-db", type=Path, default=Path.home() / ".local/state/agent-app/conversations.sqlite3")
    management = parser.add_mutually_exclusive_group()
    management.add_argument("--list-conversations", action="store_true", help="列出本机持久对话 ID")
    management.add_argument("--show-conversation", action="store_true", help="查看对话的目录、保留工作区和最近一次运行")
    management.add_argument("--list-runs", action="store_true", help="按时间倒序列出当前对话的运行记录")
    management.add_argument("--show-run", metavar="RUN_ID", help="查看当前对话中指定运行的详情")
    management.add_argument("--release-workspace", action="store_true", help="释放当前对话保留的 OpenSandbox 工作区")
    management.add_argument("--retry-cleanup", action="store_true", help="重试当前对话最近一次未确认的沙箱清理")
    parser.add_argument("--reuse-workspace", action="store_true", help="在对话中保留并复用尚未到期的 OpenSandbox 工作区")
    parser.add_argument("--history-chars", type=int, default=16000, help="超过此字符数时压缩较旧历史；0 表示关闭")
    parser.add_argument("--input-dir", type=Path, help="绑定对话的本机输入目录")
    parser.add_argument("--output-dir", type=Path, help="绑定对话的本机输出目录")
    parser.add_argument("--list-artifacts", action="store_true", help="列出对话已发布的报告")
    parser.add_argument("--download-artifact", metavar="ID", help="下载对话已发布的报告")
    parser.add_argument("--input", type=Path, metavar="FILE", action="append", default=[],
                        help="授权 Agent 读取本机输入文件，可重复使用")
    parser.add_argument("--output", type=Path, metavar="PATH", help="将沙箱生成的 report.txt 保存到本机指定路径")
    parser.add_argument("--step-limit", type=int, default=20)
    parser.add_argument("-v", "--verbose", action="store_true", help="将模型和沙箱交互保存为 JSON 日志")
    parser.add_argument("--no-progress", action="store_true", help="关闭终端实时进度")
    parser.add_argument("--trace-file", type=Path, default=Path("agent-trace.json"), help="JSON 日志路径（默认 agent-trace.json）")
    args = parser.parse_args()
    if args.sandbox_url and args.sandbox_port is not None:
        parser.error("--sandbox-url 和 --sandbox-port 只能指定一个")
    if not args.conversation and (args.input_dir or args.output_dir or args.list_artifacts or args.download_artifact
                                  or args.resume or args.reuse_workspace or args.last_attempt):
        parser.error("目录绑定、产物查询、运行记录、续跑和工作区复用需要 --conversation")
    manages_conversation = (args.show_conversation or args.list_runs or args.show_run is not None
                            or args.release_workspace or args.retry_cleanup)
    if manages_conversation and not args.conversation:
        parser.error("对话管理命令需要 --conversation")
    if args.list_conversations and args.conversation:
        parser.error("--list-conversations 不需要 --conversation")
    if (manages_conversation or args.list_conversations) and (args.task or args.resume or args.last_attempt
            or args.input_dir or args.output_dir or args.list_artifacts or args.download_artifact or args.input or args.output):
        parser.error("请单独执行对话管理命令")
    if args.conversation and (args.allow_local_shell or args.session_id):
        parser.error("--conversation 不能与 --session-id 或 --allow-local-shell 一起使用")
    has_task = bool(args.task or args.resume)
    if not has_task and not (args.list_artifacts or args.download_artifact or args.last_attempt
                             or manages_conversation or args.list_conversations):
        parser.error("请提供任务、对话管理或产物命令，可用 --help 查看")
    if args.retry_unknown and not args.resume:
        parser.error("--retry-unknown 需要 --resume")
    if args.history_chars < 0:
        parser.error("--history-chars 不能为负数")
    if args.step_limit < 1:
        parser.error("--step-limit 必须为正数")
    if args.sandbox_port is not None and not 1 <= args.sandbox_port <= 65535:
        parser.error("--sandbox-port 必须在 1 到 65535 之间")
    if args.cwd is not None and not args.allow_local_shell:
        parser.error("--cwd 仅适用于 --allow-local-shell，沙箱命令从 /workspace 开始")
    if args.session_id is not None and args.allow_local_shell:
        parser.error("--session-id 仅适用于沙箱模式")
    if args.allow_local_shell and (args.input or args.output is not None):
        parser.error("--input 和 --output 仅适用于沙箱模式")
    try:
        settings = load_settings(args.config)
        opensandbox_url = (validate_opensandbox_url(args.opensandbox_url)
                           if args.opensandbox_url is not None else settings.opensandbox_url)
    except SettingsError as error:
        parser.error(str(error))
    backend = args.sandbox_backend or settings.sandbox_backend
    if args.reuse_workspace and (backend != "opensandbox" or not has_task):
        parser.error("--reuse-workspace 需要 OpenSandbox 后端以及 --task 或 --resume")
    if backend == "opensandbox":
        if args.session_id is not None:
            parser.error("--session-id 仅适用于 Docker 后端；OpenSandbox 用 --conversation 延续对话")
        if args.sandbox_url is not None or args.sandbox_port is not None:
            parser.error("OpenSandbox 服务地址请使用 --opensandbox-url")
    elif args.opensandbox_url is not None:
        parser.error("--opensandbox-url 需要 --sandbox-backend opensandbox 或对应配置")
    model_name = args.model or settings.model
    if not model_name and has_task:
        parser.error("请在配置文件填写 model，或传入 --model")
    sandbox_url = args.sandbox_url or (f"http://127.0.0.1:{args.sandbox_port}" if args.sandbox_port is not None else settings.sandbox_url) or f"http://127.0.0.1:{settings.sandbox_port}"
    use_config_credentials = settings.model and model_name and settings.model.split("/", 1)[0] == model_name.split("/", 1)[0]
    from agent_app.artifacts import download_artifact, list_legacy_artifacts, publish_docker, publish_local
    from agent_app.conversation import Conversation, ConversationError
    from agent_app.history import compact_history
    from agent_app.run_state import RunCheckpoint, attempt_details, record_download, record_release, resume_task, run_summaries
    from agent_app.sandbox_client import SandboxError
    from agent_app.sandbox_contract import REPORT_PATH, input_path
    from agent_app.utils.progress import RunProgress
    from agent_app.utils.task_files import TaskFileError, check_report_destination, read_input_files
    from agent_app.utils.trace import JsonTrace

    trace = JsonTrace(args.trace_file, api_key=settings.api_key,
                      opensandbox_api_key=settings.opensandbox_api_key) if args.verbose else None
    progress = RunProgress(enabled=not args.no_progress, trace=trace)
    sandbox = None
    conversation = None
    checkpoint = None
    workspace_requested = False
    workspace_ready = False
    attempt_status = "Failed"
    submission = ""
    exit_code = 0
    retains_workspace = False
    try:
        history = []
        resume_info = None
        resumed_from = None
        input_dir = output_dir = None
        if args.list_conversations:
            for conversation_id in Conversation.list_ids(args.conversation_db):
                print(conversation_id)
            return 0
        if args.conversation:
            conversation = Conversation(args.conversation_db, args.conversation, create=not (manages_conversation or args.resume))
            input_dir, output_dir = conversation.bindings(args.input_dir, args.output_dir)
            if args.show_conversation:
                print(json.dumps({"conversation_id": conversation.id, "input_dir": input_dir, "output_dir": output_dir,
                                  "workspace": conversation.workspace_details(), "last_attempt": attempt_details(conversation)},
                                 ensure_ascii=False, indent=2))
                return 0
            if args.list_runs:
                print(json.dumps(run_summaries(conversation), ensure_ascii=False, indent=2))
                return 0
            if args.show_run is not None:
                state = attempt_details(conversation, args.show_run)
                if state is None:
                    raise ConversationError(f"该对话没有此运行记录：{args.show_run}")
                print(json.dumps(state, ensure_ascii=False, indent=2))
                return 0
            if args.release_workspace or args.retry_cleanup:
                if args.release_workspace:
                    workspace = conversation.workspace_details()
                    if workspace is None:
                        print("该对话没有保留的 OpenSandbox 工作区")
                        return 0
                    record = {**workspace, "backend": "opensandbox"}
                else:
                    record = ((conversation.last_attempt() or {}).get("cleanup") or {})
                    if record.get("status") not in {"pending", "failed"} or not record.get("sandbox_id"):
                        print("最近一次运行没有可重试的沙箱清理")
                        return 0
                release_recorded_sandbox(record, opensandbox_url=opensandbox_url, sandbox_url=sandbox_url,
                                         api_key=settings.opensandbox_api_key)
                record_release(conversation, record["backend"], record["server"], record["sandbox_id"])
                print(f"沙箱已请求释放：{record['sandbox_id']}")
                return 0
            if args.list_artifacts:
                recorded = conversation.local_artifacts()
                if backend == "docker":
                    recorded.extend(list_legacy_artifacts(conversation, sandbox_url))
                for item in recorded:
                    print(f"{item['artifact_id']}\t{item['filename']}\t{item['size_bytes']}\t{item['created_at']}")
            if args.download_artifact:
                destination = download_artifact(conversation, args.download_artifact, output_dir,
                                                sandbox_url if backend == "docker" else None)
                record_download(conversation, args.download_artifact, destination)
                print(f"报告已保存：{destination}")
            if args.last_attempt:
                print(json.dumps(attempt_details(conversation), ensure_ascii=False, indent=2))
            if not has_task:
                return 0
            if args.resume:
                previous = resume_task(conversation, retry_unknown=args.retry_unknown)
                resumed_from = previous["run_id"]
                args.task = previous["task"]
                if not args.input:
                    args.input = [Path(path) for path in previous.get("inputs", [])]
                if args.output is None and previous.get("output"):
                    args.output = Path(previous["output"])
                resume_info = {key: previous[key] for key in ("status", "last_tool", "artifact_ids")}
                print(f"继续上次任务（上次状态：{resume_info['status']}）", flush=True)
            history = conversation.messages()
        checkpoint = RunCheckpoint(conversation, args.task, inputs=[str(path) for path in args.input],
                                   output=str(args.output) if args.output is not None else None,
                                   resumed_from=resumed_from)
        print(f"运行 ID：{checkpoint.run_id}", flush=True)
        if trace:
            trace("运行开始", {"run_id": checkpoint.run_id, "conversation_id": args.conversation})
        request_history = compact_history(history, args.history_chars)
        if trace and request_history is not history:
            trace("历史压缩", {"before_messages": len(history), "after_messages": len(request_history)})
        if args.output is not None and output_dir and not args.output.is_absolute():
            args.output = Path(output_dir) / args.output
        if args.output is not None:
            checkpoint.expect_report(Path(REPORT_PATH).name, args.output)
            check_report_destination(args.output)
        paths = [Path(input_dir) / p if input_dir and not p.is_absolute() else p for p in args.input]
        input_files = read_input_files(paths)

        import yaml
        from litellm.exceptions import AuthenticationError, Timeout

        from agent_app import package_dir
        from agent_app.agents.default import DefaultAgent
        from agent_app.environments.local import LocalEnvironment
        from agent_app.environments.sandbox import SandboxEnvironment
        from agent_app.file_tools import FileTools, LIST_INPUTS, PUBLISH_FILE, READ_INPUT, RESTORE_ARTIFACT, UPLOAD_INPUT
        from agent_app.models.litellm_model import LitellmModel

        config = yaml.safe_load((package_dir / "config" / "default.yaml").read_text(encoding="utf-8"))
        config["agent"]["step_limit"] = args.step_limit
        config["model"].setdefault("model_kwargs", {}).update(timeout=settings.model_timeout_seconds, num_retries=0)
        delegation_client = None
        if settings.capability_sandbox_url and output_dir and args.output is None:
            from agent_app.delegation import CapabilityClient

            delegation_client = CapabilityClient(settings.capability_sandbox_url, os.environ.get("CAPABILITY_SANDBOX_ADMIN_TOKEN", ""))
        publisher = None
        automatic_publisher = None
        available_artifacts = []
        if args.allow_local_shell:
            environment = LocalEnvironment(cwd=str(Path(args.cwd or ".").resolve()), **config.get("environment", {}))
        else:
            if backend == "opensandbox":
                try:
                    from agent_app.environments.opensandbox import OpenSandboxEnvironment
                except ModuleNotFoundError as error:
                    if error.name == "opensandbox":
                        raise SandboxError("请在当前环境重新安装 agent-app：python -m pip install -e .") from error
                    raise

                def on_workspace(event: str, details: dict) -> None:
                    checkpoint.set_workspace(details)
                    progress(event, details)

                sandbox = OpenSandboxEnvironment(opensandbox_url, settings.opensandbox_image,
                                                 api_key=settings.opensandbox_api_key, trace=trace,
                                                 command_timeout_seconds=settings.command_timeout_seconds,
                                                 sandbox_ttl_seconds=settings.sandbox_ttl_seconds, on_workspace=on_workspace)
                publisher = partial(publish_local, sandbox, conversation)
                automatic_publisher = publisher
            else:
                sandbox = SandboxEnvironment(sandbox_url, args.conversation or args.session_id, trace=trace)
                publisher = partial(publish_docker, sandbox, conversation)
                automatic_publisher = partial(publisher, automatic=True)
            def ensure_workspace() -> None:
                nonlocal workspace_requested, workspace_ready, retains_workspace
                if workspace_ready:
                    return
                if workspace_requested:
                    raise SandboxError("直接执行工作区初始化未完成")
                workspace_requested = True
                progress("沙箱启动", {"backend": backend})
                if args.reuse_workspace:
                    sandbox.start(conversation.workspace(opensandbox_url, settings.opensandbox_image), reuse_requested=True)
                else:
                    sandbox.start()
                    retains_workspace = backend == "docker" and not sandbox.release_on_exit
                checkpoint.set_cleanup("pending", backend=backend, sandbox_id=sandbox.session_id,
                                       server=opensandbox_url if backend == "opensandbox" else sandbox_url)
                if checkpoint.state["workspace"] is not None:
                    checkpoint.set_workspace({**checkpoint.state["workspace"], "sandbox_id": sandbox.session_id,
                                              "expires_at": sandbox.workspace_expires_at})
                if args.reuse_workspace:
                    conversation.save_workspace(opensandbox_url, settings.opensandbox_image, sandbox.session_id,
                                                sandbox.workspace_expires_at)
                    sandbox.retain_workspace = True
                    retains_workspace = True
                print(f"沙箱会话：{sandbox.session_id}", flush=True)
                if trace and conversation is not None:
                    trace("对话沙箱绑定", {"conversation_id": conversation.id, "session_id": sandbox.session_id, "backend": backend})
                for name, content in input_files.items():
                    sandbox.upload_file(name, content)
                workspace_ready = True

        model = LitellmModel(
            model_name=model_name, trace=trace,
            api_key=settings.api_key if use_config_credentials else None,
            base_url=settings.base_url if use_config_credentials else None,
            **config.get("model", {}),
        )
        if sandbox is not None:
            if backend == "opensandbox" and conversation is not None:
                available_artifacts = [{"artifact_id": item["artifact_id"], "filename": item["filename"]}
                                       for item in conversation.local_artifacts()[-20:]]
                if available_artifacts or delegation_client:
                    model.tools.append(RESTORE_ARTIFACT)
            automatic_report = Path(REPORT_PATH).name if backend == "opensandbox" and args.output is not None else None
            environment = FileTools(sandbox, conversation, input_dir, output_dir, publisher=partial(checkpoint.publish, publisher),
                                    automatic_report=automatic_report,
                                    restore_enabled=backend == "opensandbox" and bool(available_artifacts or delegation_client),
                                    input_files=input_files, ensure_workspace=ensure_workspace)
            if input_files or input_dir:
                model.tools.append(READ_INPUT)
            if input_dir:
                model.tools.extend([LIST_INPUTS, UPLOAD_INPUT])
            if output_dir:
                model.tools.append(PUBLISH_FILE)
            if delegation_client:
                from agent_app.delegation import DELEGATE_JOB, DelegateJob

                environment.delegate = DelegateJob(delegation_client, checkpoint, environment, input_files,
                                                   wait_seconds=settings.delegation_wait_seconds, progress=progress)
                model.tools.append(DELEGATE_JOB)
        agent = DefaultAgent(model, environment, on_action=checkpoint.observe if conversation else None,
                             on_progress=progress, **config["agent"])
        try:
            result = agent.run(args.task, history=request_history,
                               input_files={name: input_path(name) for name in input_files},
                               has_input_dir=bool(input_dir), has_output_dir=bool(output_dir),
                               available_artifacts=available_artifacts, resume_info=resume_info,
                               delegation_enabled=delegation_client is not None,
                               report_path=REPORT_PATH if args.output is not None else None)
        except AuthenticationError:
            attempt_status = "AuthenticationError"
            if trace:
                trace("运行错误", {"type": "AuthenticationError", "message": "模型认证失败"})
            print("模型认证失败。请检查本机配置文件或所选供应商的 API Key 环境变量。", file=sys.stderr)
            exit_code = 1
        except Timeout:
            attempt_status = "ModelTimeout"
            if trace:
                trace("运行错误", {"type": attempt_status, "timeout_seconds": settings.model_timeout_seconds})
            print(f"模型请求超时（配置上限 {settings.model_timeout_seconds} 秒）", file=sys.stderr)
            exit_code = 1
        else:
            attempt_status = result["exit_status"]
            submission = result.get("submission", "")
            checkpoint.finish_task(attempt_status, submission=submission)
            if trace:
                trace("任务结果", result)
            if attempt_status == "Submitted":
                if conversation:
                    saved = history + agent.messages[1 + len(request_history):-1]
                    saved.append({"role": "assistant", "content": submission})
                    conversation.save_messages(saved)
                if automatic_publisher is not None and args.output is not None:
                    ensure_workspace()
                    checkpoint.publish(automatic_publisher, Path(REPORT_PATH).name, args.output)
            else:
                exit_code = 1
    except SandboxError as error:
        if attempt_status == "Failed":
            attempt_status = type(error).__name__
        if trace:
            trace("运行错误", {"type": type(error).__name__, "message": str(error)})
        print(f"沙箱错误：{error}", file=sys.stderr)
        exit_code = 1
    except TaskFileError as error:
        if attempt_status == "Failed":
            attempt_status = "TaskFileError"
        if trace:
            trace("运行错误", {"type": "TaskFileError", "message": str(error)})
        print(f"文件错误：{error}", file=sys.stderr)
        exit_code = 1
    except ConversationError as error:
        if trace:
            trace("运行错误", {"type": "ConversationError", "message": str(error)})
        print(f"对话错误：{error}", file=sys.stderr)
        exit_code = 1
    except (OSError, sqlite3.Error) as error:
        if attempt_status == "Failed":
            attempt_status = type(error).__name__
        if trace:
            trace("运行错误", {"type": type(error).__name__, "message": str(error)})
        print(f"本地状态访问失败：{error}", file=sys.stderr)
        exit_code = 1
    except KeyboardInterrupt:
        if attempt_status == "Failed":
            attempt_status = "Interrupted"
        print("任务已中断", file=sys.stderr)
        exit_code = 130
    except Exception as error:
        if attempt_status == "Failed":
            attempt_status = type(error).__name__
        if trace:
            trace("运行错误", {"type": type(error).__name__, "message": str(error)})
        raise
    finally:
        if workspace_requested:
            cleanup = checkpoint.state["cleanup"]
            if backend == "opensandbox":
                has_sandbox = sandbox.session_id is not None
            else:
                has_sandbox = cleanup["status"] == "pending" or sandbox.open_requested and sandbox.release_on_exit
            cleanup_error = None
            try:
                sandbox.close()
            except (Exception, KeyboardInterrupt) as error:
                cleanup_error = str(error) or type(error).__name__
                if trace:
                    trace("清理错误", {"session_id": sandbox.session_id, "message": cleanup_error})
                print(f"沙箱会话 {sandbox.session_id} 清理失败：{cleanup_error}", file=sys.stderr)
                exit_code = 130 if isinstance(error, KeyboardInterrupt) else exit_code or 1
            if has_sandbox:
                cleanup.update(status="failed" if cleanup_error else "retained" if retains_workspace else "released",
                               backend=backend, sandbox_id=sandbox.session_id,
                               server=opensandbox_url if backend == "opensandbox" else sandbox_url)
                if cleanup_error:
                    cleanup["error"] = cleanup_error
                if checkpoint.state["workspace"] is not None:
                    checkpoint.state["workspace"].update(sandbox_id=sandbox.session_id, expires_at=sandbox.workspace_expires_at)
        try:
            if checkpoint is not None:
                checkpoint.finish(attempt_status)
        except sqlite3.Error as error:
            exit_code = exit_code or 1
            print(f"运行状态保存失败：{error}", file=sys.stderr)
        finally:
            if conversation is not None:
                conversation.close()
        if checkpoint is not None:
            delivery = checkpoint.state["delivery"]
            cleanup = checkpoint.state["cleanup"]
            if trace:
                trace("运行状态", {"run_id": checkpoint.run_id, "status": attempt_status, "delivery": delivery,
                                   "cleanup": cleanup, "workspace": checkpoint.state["workspace"]})
            print(f"状态：{attempt_status}\n产物交付：{delivery['status']}\n沙箱清理：{cleanup['status']}", flush=True)
            if submission:
                print(submission, flush=True)
            if delivery["status"] in {"failed", "partial"}:
                exit_code = exit_code or 1
        if trace:
            try:
                trace.write()
                print(f"交互日志已保存：{trace.path}")
            except OSError as error:
                print(f"交互日志保存失败：{error}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
