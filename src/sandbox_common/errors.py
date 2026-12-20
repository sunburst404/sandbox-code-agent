"""Shared agent control flow and execution failures."""

class InterruptAgentFlow(Exception):
    """Raised to interrupt the agent flow and add messages."""

    def __init__(self, *messages: dict):
        self.messages = messages
        super().__init__()


class Submitted(InterruptAgentFlow):
    """Raised when the agent has completed its task."""


class LimitsExceeded(InterruptAgentFlow):
    """Raised when the agent has exceeded its cost or step limit."""


class TimeExceeded(LimitsExceeded):
    """Raised when the agent has exceeded its wall-clock time limit."""


class FormatError(InterruptAgentFlow):
    """Raised when the LM's output is not in the expected format."""


class SandboxError(RuntimeError):
    """沙箱请求无法得到可靠的执行结果。"""


class SandboxTransportError(SandboxError):
    """沙箱服务无法连接或响应不完整。"""


class SandboxExecutionError(SandboxError):
    """服务报告了一个带状态或执行 ID 的命令异常。"""

    def __init__(self, message: str, *, state: str, execution_id: str, workspace_state: str | None = None):
        super().__init__(message)
        self.state = state
        self.execution_id = execution_id
        self.workspace_state = workspace_state
