import argparse
from pathlib import Path

from sandbox_common.settings import SettingsError, load_settings


def parse_args():
    parser = argparse.ArgumentParser(description="在沙箱中运行一次 Agent 任务")
    parser.add_argument("--mode", choices=("external", "internal"), default="external", help="Agent 位置，默认 external")
    parser.add_argument("--detach", action="store_true", help="提交内置任务后立即返回")
    jobs = parser.add_mutually_exclusive_group()
    jobs.add_argument("--list-jobs", action="store_true", help="查看最近 100 个内置任务")
    jobs.add_argument("--show-job", metavar="ID", help="查看任务状态和回答")
    jobs.add_argument("--download-job", metavar="ID", help="下载任务产物到 --output-dir")
    jobs.add_argument("--watch-job", metavar="ID", help="回放并跟随任务事件")
    task_group = parser.add_mutually_exclusive_group()
    task_group.add_argument("--task", help="要完成的任务")
    task_group.add_argument("--resume", action="store_true", help="继续当前对话最近一次失败或中断的任务")
    parser.add_argument("--retry-unknown", action="store_true", help="允许 --resume 重试结果未知的工具调用")
    parser.add_argument("--last-attempt", action="store_true", help="查看当前对话的最近一次运行")
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 agent.local.yaml")
    parser.add_argument("--model", help="LiteLLM 模型名，可覆盖配置文件中的模型")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", help="宿主机模式的命令工作目录")
    parser.add_argument("--sandbox-port", type=int, help="本机 Docker 沙箱服务端口，可覆盖配置文件")
    parser.add_argument("--sandbox-url", help="本机 Docker 沙箱服务的 HTTP 地址")
    parser.add_argument("--session-id", help="指定可复用的 Docker 沙箱会话，任务结束后保留到空闲回收")
    parser.add_argument("--conversation", help="创建或继续指定 ID 的持久对话")
    parser.add_argument("--conversation-db", type=Path, default=Path.home() / ".local/state/agent-app/conversations.sqlite3")
    management = parser.add_mutually_exclusive_group()
    management.add_argument("--list-conversations", action="store_true", help="列出本机持久对话 ID")
    management.add_argument("--show-conversation", action="store_true", help="查看对话的目录、保留工作区和最近一次运行")
    management.add_argument("--list-runs", action="store_true", help="按时间倒序列出当前对话的运行记录")
    management.add_argument("--show-run", metavar="RUN_ID", help="查看当前对话中指定运行的详情")
    management.add_argument("--release-workspace", action="store_true", help="释放当前对话的沙箱工作区")
    management.add_argument("--retry-cleanup", action="store_true", help="重试当前对话最近一次未确认的沙箱清理")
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
    validate_args(parser, args)
    return configure(parser, args)


def validate_args(parser, args):
    if args.sandbox_url and args.sandbox_port is not None:
        parser.error("--sandbox-url 和 --sandbox-port 只能指定一个")
    args.job_command = bool(args.list_jobs or args.show_job or args.download_job or args.watch_job)
    if args.job_command:
        args.mode = "internal"
        if (args.task or args.input or args.input_dir or args.list_conversations or args.show_conversation
                or args.list_runs or args.show_run or args.release_workspace or args.last_attempt or args.retry_cleanup
                or args.list_artifacts or args.download_artifact):
            parser.error("请单独执行任务查询命令")
    if args.detach and (not args.task or args.mode != "internal"):
        parser.error("--detach 需要 --mode internal 和 --task")
    if args.mode == "internal" and (args.allow_local_shell or args.session_id or args.output or args.model
                                    or args.resume or args.retry_cleanup):
        parser.error("内置模式由服务端控制模型，使用 --conversation 复用工作区，--output-dir 接收产物")
    if not args.conversation and ((args.mode == "external" and (args.input_dir or args.output_dir)) or args.list_artifacts or args.download_artifact
                                  or args.resume or args.last_attempt):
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
    if not has_task and not (args.job_command or args.list_artifacts or args.download_artifact or args.last_attempt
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
    args.manages_conversation = manages_conversation


def configure(parser, args):
    has_task = args.task or args.resume
    try:
        settings = load_settings(args.config)
    except SettingsError as error:
        parser.error(str(error))
    model_name = args.model or settings.model
    if not model_name and has_task and args.mode == "external":
        parser.error("请在配置文件填写 model，或传入 --model")
    sandbox_url = args.sandbox_url or (f"http://127.0.0.1:{args.sandbox_port}" if args.sandbox_port is not None else settings.sandbox_url) or f"http://127.0.0.1:{settings.sandbox_port}"
    args.model = model_name
    args.sandbox_url = sandbox_url
    return args, settings
