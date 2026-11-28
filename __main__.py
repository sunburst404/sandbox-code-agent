"""运行精简版上游 Agent。"""
import argparse
import sqlite3
import sys
from functools import partial
from pathlib import Path

from agent_app.config.settings import SettingsError, load_settings


def main():
    parser = argparse.ArgumentParser(description="在本机 Docker 沙箱中运行一次 Agent 任务")
    parser.add_argument("--task", help="要完成的任务")
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 agent.local.yaml")
    parser.add_argument("--model", help="LiteLLM 模型名，可覆盖配置文件中的模型")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", help="宿主机模式的命令工作目录")
    parser.add_argument("--sandbox-port", type=int, help="本机沙箱服务端口，可覆盖配置文件")
    parser.add_argument("--sandbox-url", help="沙箱服务的本机 HTTP 地址")
    parser.add_argument("--session-id", help="指定可复用的沙箱会话，任务结束后保留到空闲回收")
    parser.add_argument("--conversation", help="创建或继续指定 ID 的持久对话")
    parser.add_argument("--conversation-db", type=Path, default=Path.home() / ".local/state/agent-app/conversations.sqlite3")
    parser.add_argument("--input-dir", type=Path, help="绑定对话的本机输入目录")
    parser.add_argument("--output-dir", type=Path, help="绑定对话的本机输出目录")
    parser.add_argument("--list-artifacts", action="store_true", help="列出对话已发布的报告")
    parser.add_argument("--download-artifact", metavar="ID", help="下载对话已发布的报告")
    parser.add_argument("--input", type=Path, metavar="FILE", action="append", default=[],
                        help="上传本机文件到沙箱的 /workspace/input/，可重复使用")
    parser.add_argument("--output", type=Path, metavar="PATH", help="将沙箱生成的 report.txt 保存到本机指定路径")
    parser.add_argument("--step-limit", type=int, default=20)
    parser.add_argument("-v", "--verbose", action="store_true", help="显示模型请求、回复和沙箱执行结果")
    args = parser.parse_args()
    if args.sandbox_url and args.sandbox_port is not None:
        parser.error("--sandbox-url 和 --sandbox-port 只能指定一个")
    if not args.conversation and (args.input_dir or args.output_dir or args.list_artifacts or args.download_artifact):
        parser.error("目录绑定和产物查询需要 --conversation")
    if args.conversation and (args.allow_local_shell or args.session_id):
        parser.error("持久对话使用自己的沙箱会话，不能与 --session-id 或 --allow-local-shell 一起使用")
    if not args.task and not (args.list_artifacts or args.download_artifact):
        parser.error("请提供 --task、--list-artifacts 或 --download-artifact")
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
    except SettingsError as error:
        parser.error(str(error))
    model_name = args.model or settings.model
    if not model_name and args.task:
        parser.error("请在配置文件填写 model，或传入 --model")
    sandbox_url = args.sandbox_url or (f"http://127.0.0.1:{args.sandbox_port}" if args.sandbox_port is not None else settings.sandbox_url) or f"http://127.0.0.1:{settings.sandbox_port}"
    use_config_credentials = settings.model and model_name and settings.model.split("/", 1)[0] == model_name.split("/", 1)[0]
    import yaml
    from litellm.exceptions import AuthenticationError

    from agent_app import package_dir
    from agent_app.conversation import Conversation, ConversationError
    from agent_app.agents.default import DefaultAgent
    from agent_app.environments.local import LocalEnvironment
    from agent_app.environments.sandbox import SandboxEnvironment
    from agent_app.models.litellm_model import LitellmModel
    from agent_app.sandbox_client import SandboxClient, SandboxError
    from agent_app.sandbox_contract import REPORT_PATH
    from agent_app.utils.task_files import TaskFileError, check_report_destination, read_input_files, save_report
    from agent_app.utils.trace import terminal_trace

    config = yaml.safe_load((package_dir / "config" / "default.yaml").read_text())
    config["agent"]["step_limit"] = args.step_limit
    trace = partial(terminal_trace, api_key=settings.api_key) if args.verbose else None
    sandbox = None
    conversation = None
    try:
        history = []
        input_dir = output_dir = None
        if args.conversation:
            conversation = Conversation(args.conversation_db, args.conversation)
            input_dir, output_dir = conversation.bindings(args.input_dir, args.output_dir)
            history = conversation.messages()
            if args.list_artifacts:
                for artifact_id, filename, created in conversation.artifacts():
                    print(f"{artifact_id}\t{filename}\t{created}")
            if args.download_artifact:
                matches = [item for item in conversation.artifacts() if item[0] == args.download_artifact]
                if not matches:
                    raise ConversationError("该对话没有这个产物")
                if not output_dir:
                    raise ConversationError("下载产物需要先绑定 --output-dir")
                destination = Path(output_dir) / matches[0][1]
                content = SandboxClient(sandbox_url).download(f"/sandboxes/{conversation.id}/artifacts/{args.download_artifact}")
                save_report(destination, content)
                print(f"报告已保存：{destination}")
            if not args.task:
                return 0
        paths = [Path(input_dir) / p if input_dir and not p.is_absolute() else p for p in args.input]
        input_files = read_input_files(paths)
        if args.output is not None and output_dir and not args.output.is_absolute():
            args.output = Path(output_dir) / args.output
        if args.output is not None:
            check_report_destination(args.output)

        input_paths = []
        if args.allow_local_shell:
            environment = LocalEnvironment(cwd=str(Path(args.cwd or ".").resolve()), **config.get("environment", {}))
        else:
            sandbox = environment = SandboxEnvironment(sandbox_url, args.conversation or args.session_id, trace=trace)
            sandbox.start()
            print(f"沙箱会话：{sandbox.session_id}", flush=True)
            input_paths = [sandbox.upload_file(name, content) for name, content in input_files.items()]

        model = LitellmModel(
            model_name=model_name, trace=trace,
            api_key=settings.api_key if use_config_credentials else None,
            base_url=settings.base_url if use_config_credentials else None,
            **config.get("model", {}),
        )
        agent = DefaultAgent(model, environment, **config["agent"])
        result = agent.run(args.task, history=history, input_paths=input_paths, report_path=REPORT_PATH if args.output is not None else None)
        if conversation and result["exit_status"] == "Submitted":
            # 提交动作以异常结束，没有 tool 结果；保存最终回答，避免留下不完整的工具调用。
            saved = agent.messages[1:-2] + [{"role": "assistant", "content": result.get("submission", "")}]
            conversation.save_messages(saved)
        if sandbox is not None and args.output is not None and result["exit_status"] == "Submitted":
            artifact_id = sandbox.publish_report()
            if conversation:
                conversation.add_artifact(artifact_id, args.output.name)
            try:
                save_report(args.output, sandbox.download_report(artifact_id))
            except (SandboxError, TaskFileError):
                print(f"报告已发布，可重试下载（session_id={sandbox.session_id}，artifact_id={artifact_id}）", file=sys.stderr)
                raise
            print(f"报告已保存：{args.output}（artifact_id={artifact_id}）")
        print(f"状态：{result['exit_status']}\n{result.get('submission', '')}")
        return 0 if result["exit_status"] == "Submitted" else 1
    except AuthenticationError:
        print("模型认证失败。请检查本机配置文件或所选供应商的 API Key 环境变量。", file=sys.stderr)
        return 1
    except SandboxError as error:
        print(f"沙箱错误：{error}", file=sys.stderr)
        return 1
    except TaskFileError as error:
        print(f"文件错误：{error}", file=sys.stderr)
        return 1
    except ConversationError as error:
        print(f"对话错误：{error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as error:
        print(f"本地状态访问失败：{error}", file=sys.stderr)
        return 1
    finally:
        if sandbox is not None:
            try:
                sandbox.close()
            except SandboxError as error:
                print(f"沙箱会话 {sandbox.session_id} 清理失败：{error}", file=sys.stderr)
        if conversation is not None:
            conversation.close()


if __name__ == "__main__":
    raise SystemExit(main())
