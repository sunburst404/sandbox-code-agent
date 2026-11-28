"""运行精简版上游 Agent。"""
import argparse
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="在本机 Docker 沙箱中运行一次 Agent 任务")
    parser.add_argument("--task", required=True, help="要完成的任务")
    parser.add_argument("--model", required=True, help="LiteLLM 模型名，例如 deepseek/deepseek-flash")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", help="宿主机模式的命令工作目录")
    parser.add_argument("--sandbox-port", type=int, default=18089, help="本机沙箱服务端口")
    parser.add_argument("--session-id", help="指定可复用的沙箱会话，任务结束后保留到空闲回收")
    parser.add_argument("--step-limit", type=int, default=20)
    parser.add_argument("-v", "--verbose", action="store_true", help="显示模型请求、回复和沙箱执行结果")
    args = parser.parse_args()
    if args.step_limit < 1:
        parser.error("--step-limit 必须为正数")
    if not 1 <= args.sandbox_port <= 65535:
        parser.error("--sandbox-port 必须在 1 到 65535 之间")
    if args.cwd is not None and not args.allow_local_shell:
        parser.error("--cwd 仅适用于 --allow-local-shell，沙箱命令从 /workspace 开始")
    if args.session_id is not None and args.allow_local_shell:
        parser.error("--session-id 仅适用于沙箱模式")
    import yaml
    from litellm.exceptions import AuthenticationError

    from agent_app import package_dir
    from agent_app.agents.default import DefaultAgent
    from agent_app.environments.local import LocalEnvironment
    from agent_app.environments.sandbox import SandboxEnvironment
    from agent_app.models.litellm_model import LitellmModel
    from agent_app.sandbox.client import SandboxError
    from agent_app.utils.trace import terminal_trace

    config = yaml.safe_load((package_dir / "config" / "default.yaml").read_text())
    config["agent"]["step_limit"] = args.step_limit
    trace = terminal_trace if args.verbose else None
    sandbox = None
    try:
        if args.allow_local_shell:
            environment = LocalEnvironment(cwd=str(Path(args.cwd or ".").resolve()), **config.get("environment", {}))
        else:
            sandbox = environment = SandboxEnvironment(args.sandbox_port, args.session_id, trace=trace)
            sandbox.start()
            print(f"沙箱会话：{sandbox.session_id}", flush=True)

        model = LitellmModel(model_name=args.model, trace=trace, **config.get("model", {}))
        agent = DefaultAgent(model, environment, **config["agent"])
        result = agent.run(args.task)
        print(f"状态：{result['exit_status']}\n{result.get('submission', '')}")
        return 0 if result["exit_status"] == "Submitted" else 1
    except AuthenticationError:
        print("模型认证失败。请在当前终端配置所选供应商的 API Key。", file=sys.stderr)
        return 1
    except SandboxError as error:
        print(f"沙箱错误：{error}", file=sys.stderr)
        return 1
    finally:
        if sandbox is not None:
            try:
                sandbox.close()
            except SandboxError as error:
                print(f"沙箱会话 {sandbox.session_id} 清理失败：{error}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
