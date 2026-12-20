import sqlite3
import sys
from pathlib import Path

from .commands import manage
from .conversation import Conversation, ConversationError
from .history import compact_history
from .run_state import RunCheckpoint, resume_task
from .setup import build_agent
from sandbox_client.http import SandboxClient, SandboxError
from sandbox_common.contract import REPORT_PATH
from .artifacts import publish_local
from sandbox_agent.utils.task_files import HOST_INPUT_LIMIT, TaskFileError, check_report_destination, read_input_files
from sandbox_agent.utils.trace import JsonTrace


class AgentRuntime:
    """一轮 CLI 调用所持有的资源，异常和正常退出共用收尾流程。"""

    def __init__(self, args, settings):
        self.args = args
        self.settings = settings
        self.trace = JsonTrace(args.trace_file, api_key=settings.api_key) if args.verbose else None
        self.conversation = None
        self.checkpoint = None
        self.workspace = None
        self.attempt_status = "Failed"
        self.submission = ""

    def run(self):
        exit_code = 0
        try:
            exit_code = self.dispatch()
        except (SandboxError, TaskFileError, ConversationError, OSError, sqlite3.Error) as error:
            if self.attempt_status == "Failed":
                self.attempt_status = type(error).__name__
            if self.trace:
                self.trace("运行错误", {"type": type(error).__name__, "message": str(error)})
            label = next((label for kind, label in (
                (SandboxError, "沙箱错误"), (TaskFileError, "文件错误"), (ConversationError, "对话错误")
            ) if isinstance(error, kind)), "本地状态访问失败")
            print(f"{label}：{error}", file=sys.stderr)
            exit_code = 1
        except KeyboardInterrupt:
            if self.attempt_status == "Failed":
                self.attempt_status = "Interrupted"
            if self.args.mode == "internal":
                print("已停止等待。已提交的任务会在服务端继续，请用 --list-jobs 查看。", file=sys.stderr)
            else:
                print("任务已中断", file=sys.stderr)
            exit_code = 130
        except Exception as error:
            if self.attempt_status == "Failed":
                self.attempt_status = type(error).__name__
            if self.trace:
                self.trace("运行错误", {"type": type(error).__name__, "message": str(error)})
            raise
        finally:
            exit_code = self.finish(exit_code)
        return exit_code

    def dispatch(self):
        args = self.args
        input_dir = output_dir = None
        if args.list_conversations:
            for conversation_id in Conversation.list_ids(args.conversation_db):
                print(conversation_id)
            return 0
        if args.conversation:
            self.conversation = Conversation(args.conversation_db, args.conversation, create=not (args.manages_conversation or args.resume))
            input_dir, output_dir = self.conversation.bindings(args.input_dir, args.output_dir)
        if args.job_command or (args.mode == "internal" and (args.task or args.release_workspace)):
            from .internal import dispatch
            return dispatch(self, input_dir or args.input_dir, output_dir or args.output_dir)
        if self.conversation:
            from .internal import sync_pending
            sync_pending(self.conversation, require_idle=bool(args.task or args.resume))
            if manage(args, self.conversation, input_dir, output_dir):
                return 0

        return self.execute(input_dir, output_dir)

    def execute(self, input_dir, output_dir):
        args, settings = self.args, self.settings
        resumed_from, resume_info = resume(args, self.conversation) if args.resume else (None, None)
        history = self.conversation.messages() if self.conversation else []
        self.checkpoint = RunCheckpoint(self.conversation, args.task, inputs=[str(path) for path in args.input],
                                   output=str(args.output) if args.output is not None else None,
                                   resumed_from=resumed_from)
        print(f"运行 ID：{self.checkpoint.run_id}", flush=True)
        if self.trace:
            self.trace("运行开始", {"run_id": self.checkpoint.run_id, "conversation_id": args.conversation})
        request_history = compact_history(history, args.history_chars)
        if self.trace and request_history is not history:
            self.trace("历史压缩", {"before_messages": len(history), "after_messages": len(request_history)})
        if args.output is not None and output_dir and not args.output.is_absolute():
            args.output = Path(output_dir) / args.output
        if args.output is not None:
            self.checkpoint.expect_report(Path(REPORT_PATH).name, args.output)
            check_report_destination(args.output)
        paths = [Path(input_dir) / p if input_dir and not p.is_absolute() else p for p in args.input]
        self.docker_client = None
        self.capabilities = {}
        self.input_limit = HOST_INPUT_LIMIT
        total_limit = HOST_INPUT_LIMIT
        if not args.allow_local_shell:
            self.docker_client = SandboxClient(args.sandbox_url)
            try:
                self.capabilities = self.docker_client.get_capabilities()
                if self.trace:
                    self.trace("沙箱能力", self.capabilities)
            except SandboxError:
                # 允许在服务离线时仅预览宿主机文件。实际传输前仍需成功查询。
                pass
            limits = self.capabilities.get("files", {})
            total_limit = min(HOST_INPUT_LIMIT, limits.get("max_input_total", HOST_INPUT_LIMIT))
            self.input_limit = min(total_limit, limits.get("max_file_size", HOST_INPUT_LIMIT))
        input_files = read_input_files(paths, limit=self.input_limit, total_limit=total_limit)
        from litellm.exceptions import AuthenticationError, Timeout

        # zyw 构建agent入口
        agent, self.workspace, context = build_agent(self, input_files, input_dir, output_dir)
        try:
            result = agent.run(args.task, history=request_history, resume_info=resume_info, **context)
        except AuthenticationError:
            self.attempt_status = "AuthenticationError"
            if self.trace:
                self.trace("运行错误", {"type": "AuthenticationError", "message": "模型认证失败"})
            print("模型认证失败。请检查本机配置文件或所选供应商的 API Key 环境变量。", file=sys.stderr)
            return 1
        except Timeout:
            self.attempt_status = "ModelTimeout"
            if self.trace:
                self.trace("运行错误", {"type": self.attempt_status, "timeout_seconds": settings.model_timeout_seconds})
            print(f"模型请求超时（配置上限 {settings.model_timeout_seconds} 秒）", file=sys.stderr)
            return 1
        return self.save_result(agent, result, history, request_history)

    def save_result(self, agent, result, history, request_history):
        self.attempt_status = result["exit_status"]
        self.submission = result.get("submission", "")
        self.checkpoint.finish_task(self.attempt_status, submission=self.submission)
        if self.trace:
            self.trace("任务结果", result)
        if self.attempt_status != "Submitted":
            return 1
        if self.conversation:
            turn = agent.messages[1 + len(request_history):-1]
            if turn and turn[0].get("role") == "user":
                turn[0].setdefault("extra", {})["user_task"] = self.args.task
            saved = history + turn
            saved.append({"role": "assistant", "content": self.submission})
            self.conversation.save_messages(saved)
        if self.workspace is not None and self.args.output is not None:
            self.workspace.ensure_ready()
            self.checkpoint.publish(self.publish_report, Path(REPORT_PATH).name, self.args.output)
        return 0

    def publish_report(self, filename, destination, *, on_published):
        self.workspace.check_report()
        return publish_local(self.workspace.sandbox, self.conversation, filename, destination, on_published=on_published)

    def finish(self, exit_code):
        if self.workspace is not None:
            close_code = self.workspace.close()
            exit_code = 130 if close_code == 130 else exit_code or close_code
        try:
            if self.checkpoint is not None:
                self.checkpoint.finish(self.attempt_status)
        except sqlite3.Error as error:
            exit_code = exit_code or 1
            print(f"运行状态保存失败：{error}", file=sys.stderr)
        finally:
            if self.conversation is not None:
                self.conversation.close()
        if self.checkpoint is not None:
            delivery = self.checkpoint.state["delivery"]
            cleanup = self.checkpoint.state["cleanup"]
            if self.trace:
                self.trace("运行状态", {"run_id": self.checkpoint.run_id, "status": self.attempt_status, "delivery": delivery,
                                   "cleanup": cleanup, "workspace": self.checkpoint.state["workspace"]})
            print(f"状态：{self.attempt_status}\n产物交付：{delivery['status']}\n沙箱清理：{cleanup['status']}", flush=True)
            if self.submission:
                print(self.submission, flush=True)
            if delivery["status"] in {"failed", "partial"}:
                exit_code = exit_code or 1
        if self.trace:
            try:
                self.trace.write()
                print(f"交互日志已保存：{self.trace.path}")
            except OSError as error:
                print(f"交互日志保存失败：{error}", file=sys.stderr)
        return exit_code


def resume(args, conversation):
    previous = resume_task(conversation, retry_unknown=args.retry_unknown)
    resumed_from = previous["run_id"]
    args.task = previous["task"]
    if not args.input:
        args.input = [Path(path) for path in previous.get("inputs", [])]
    if args.output is None and previous.get("output"):
        args.output = Path(previous["output"])
    resume_info = {key: previous[key] for key in ("status", "last_tool", "artifact_ids")}
    print(f"继续上次任务（上次状态：{resume_info['status']}）", flush=True)
    return resumed_from, resume_info
