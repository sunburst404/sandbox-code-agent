"""将运行进度实时写到终端，并可同时记录到 JSON 日志。"""

import sys

from sandbox_agent.utils.trace import Trace


STATUS_TEXT = {
    "succeeded": "完成", "submitted": "已提交", "failed": "非零退出",
    "timed_out": "超时", "terminated": "被信号终止", "unknown": "结果未知",
    "rejected": "请求被拒绝", "error": "出错", "interrupted": "已中断",
    "format_error": "工具调用格式错误",
}

LIMIT_TEXT = {
    "step_limit": "模型轮次上限", "cost_limit": "模型费用上限",
    "wall_time_limit": "任务时间上限", "format_error_limit": "连续格式错误上限",
}


class RunProgress:
    def __init__(self, *, enabled: bool, trace: Trace | None):
        self.enabled = enabled
        self.trace = trace

    def __call__(self, event: str, data: dict) -> None:
        if self.trace:
            self.trace(event, data)
        if not self.enabled:
            return

        match event:
            case "沙箱启动":
                text = f"正在启动或连接沙箱（{data['backend']}）"
            case "模型轮次开始":
                text = f"第 {data['round']} 轮 · 等待模型"
            case "沙箱委托状态":
                text = f"委托任务 {data['job_id']}（{data['status']}）"
            case "工具执行开始":
                text = f"第 {data['round']} 轮 · 执行 {data['tool']!r}"
            case "模型轮次结果" | "工具执行结果":
                phase = f"工具 {data['tool']!r}" if event == "工具执行结果" else "模型回复"
                status = STATUS_TEXT.get(data["status"], data["status"])
                detail = f"{data['duration_ms'] / 1000:.2f} 秒"
                if data.get("exit_code") is not None:
                    detail += f"，退出码 {data['exit_code']}"
                if data.get("error_type"):
                    detail += f"，{data['error_type']}"
                text = f"第 {data['round']} 轮 · {phase}{status}（{detail}）"
            case "运行达到上限":
                text = f"达到{LIMIT_TEXT[data['reason']]}（{data['value']}/{data['limit']}）"
            case _:
                return
        print(f"[进度] {text}", file=sys.stderr, flush=True)
