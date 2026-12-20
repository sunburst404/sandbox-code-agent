"""Agent 命令行入口。"""
from .cli import parse_args
from .runtime import AgentRuntime


def main():
    args, settings = parse_args()
    return AgentRuntime(args, settings).run()


if __name__ == "__main__":
    raise SystemExit(main())
