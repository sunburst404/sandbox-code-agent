"""运行精简版上游 Agent。"""
import argparse
import sys
from functools import partial
from pathlib import Path

from agent_app.config.settings import SettingsError, load_settings


def main():
    parser = argparse.ArgumentParser(description="在本机 Docker 沙箱中运行一次 Agent 任务")
    parser.add_argument("--task", required=True, help="要完成的任务")
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 agent.local.yaml")
    parser.add_argument("--model", help="LiteLLM 模型名，可覆盖配置文件中的模型")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", help="宿主机模式的命令工作目录")
    parser.add_argument("--sandbox-port", type=int, help="本机沙箱服务端口，可覆盖配置文件")
    parser.add_argument("--session-id", help="指定可复用的沙箱会话，任务结束后保留到空闲回收")
    parser.add_argument("--input", type=Path, metavar="FILE", action="append", default=[],
                        help="上传本机文件到沙箱的 /workspace/input/，可重复使用")
    parser.add_argument("--output", type=Path, metavar="PATH", help="将沙箱生成的 report.txt 保存到本机指定路径")
    parser.add_argument("--step-limit", type=int, default=20)
    parser.add_argument("-v", "--verbose", action="store_true", help="显示模型请求、回复和沙箱执行结果")
    args = parser.parse_args()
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
    if not model_name:
        parser.error("请在配置文件填写 model，或传入 --model")
    sandbox_port = args.sandbox_port if args.sandbox_port is not None else settings.sandbox_port
    use_config_credentials = settings.model and settings.model.split("/", 1)[0] == model_name.split("/", 1)[0]
    import yaml
    from litellm.exceptions import AuthenticationError

    from agent_app import package_dir
    from agent_app.agents.default import DefaultAgent
    from agent_app.environments.local import LocalEnvironment
    from agent_app.environments.sandbox import SandboxEnvironment
    from agent_app.models.litellm_model import LitellmModel
    from agent_app.sandbox.client import SandboxError
    from agent_app.sandbox.sandbox_files import REPORT_PATH
    from agent_app.utils.task_files import TaskFileError, check_report_destination, read_input_files, save_report
    from agent_app.utils.trace import terminal_trace

    config = yaml.safe_load((package_dir / "config" / "default.yaml").read_text())
    config["agent"]["step_limit"] = args.step_limit
    trace = partial(terminal_trace, api_key=settings.api_key) if args.verbose else None
    sandbox = None
    try:
        input_files = read_input_files(args.input)
        if args.output is not None:
            check_report_destination(args.output)

        input_paths = []
        if args.allow_local_shell:
            environment = LocalEnvironment(cwd=str(Path(args.cwd or ".").resolve()), **config.get("environment", {}))
        else:
            sandbox = environment = SandboxEnvironment(sandbox_port, args.session_id, trace=trace)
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
        result = agent.run(args.task, input_paths=input_paths, report_path=REPORT_PATH if args.output is not None else None)
        if sandbox is not None and args.output is not None and result["exit_status"] == "Submitted":
            artifact_id = sandbox.publish_report()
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
    finally:
        if sandbox is not None:
            try:
                sandbox.close()
            except SandboxError as error:
                print(f"沙箱会话 {sandbox.session_id} 清理失败：{error}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
