"""运行精简版上游 Agent。"""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="单次运行 Agent（目前仅支持本机 shell）")
    parser.add_argument("--task", required=True, help="要完成的任务")
    parser.add_argument("--model", required=True, help="LiteLLM 模型名，例如 deepseek/deepseek-chat")
    parser.add_argument("--allow-local-shell", action="store_true", help="允许模型在本机执行 shell 命令")
    parser.add_argument("--cwd", default=".", help="命令的工作目录")
    parser.add_argument("--step-limit", type=int, default=20)
    args = parser.parse_args()
    if not args.allow_local_shell:
        parser.error("当前执行环境是本机 shell；确认后请传入 --allow-local-shell")
    if args.step_limit < 1:
        parser.error("--step-limit 必须为正数")
    import yaml

    from agent_app import package_dir
    from agent_app.agents.default import DefaultAgent
    from agent_app.environments.local import LocalEnvironment
    from agent_app.models.litellm_model import LitellmModel

    config = yaml.safe_load((package_dir / "config" / "default.yaml").read_text())
    config["agent"]["step_limit"] = args.step_limit
    agent = DefaultAgent(
        LitellmModel(model_name=args.model, **config.get("model", {})),
        LocalEnvironment(cwd=str(Path(args.cwd).resolve()), **config.get("environment", {})),
        **config["agent"],
    )
    result = agent.run(args.task)
    print(f"状态：{result.get('exit_status', '')}\n{result.get('submission', '')}")


if __name__ == "__main__":
    main()
