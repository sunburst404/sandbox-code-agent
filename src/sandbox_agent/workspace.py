"""工作区按需启动及本轮收尾。"""

import sys

from sandbox_agent.artifacts import report_version
from sandbox_client.http import SandboxError
from sandbox_agent.utils.task_files import TaskFileError


class Workspace:
    def __init__(self, sandbox, checkpoint, conversation, inputs, *, server,
                 auto_report, progress, trace):
        self.sandbox = sandbox
        self.checkpoint = checkpoint
        self.conversation = conversation
        self.inputs = inputs
        self.server = server
        self.auto_report = auto_report
        self.progress = progress
        self.trace = trace
        self.requested = False
        self.ready = False
        self.closed = False
        self.retained = False
        self.previous_report = None

    def ensure_ready(self):
        if self.closed:
            raise SandboxError("工作区已关闭")
        if self.ready:
            return
        if self.requested:
            raise SandboxError("直接执行工作区初始化未完成")
        self.requested = True
        sandbox = self.sandbox
        self.progress("沙箱启动", {"backend": "docker"})
        sandbox.start()
        self.retained = not sandbox.release_on_exit
        self.checkpoint.set_cleanup("pending", backend="docker", sandbox_id=sandbox.session_id, server=self.server)
        self.checkpoint.set_workspace({"backend": "docker", "sandbox_id": sandbox.session_id, **sandbox.environment})
        print(f"沙箱会话：{sandbox.session_id}", flush=True)
        if self.trace and self.conversation is not None:
            self.trace("对话沙箱绑定", {"conversation_id": self.conversation.id, "session_id": sandbox.session_id,
                                       "backend": "docker"})
        if self.retained and self.auto_report:
            self.previous_report = report_version(sandbox)
        for name, content in self.inputs.items():
            sandbox.upload_file(name, content)
        self.ready = True

    def check_report(self):
        if self.previous_report is not None and report_version(self.sandbox) == self.previous_report:
            raise TaskFileError("固定报告在本轮未更新，请生成新的 report.txt 或主动发布旧产物")

    def close(self):
        if self.closed or not self.requested:
            return 0
        self.closed = True
        sandbox = self.sandbox
        cleanup = self.checkpoint.state["cleanup"]
        has_sandbox = cleanup["status"] == "pending" or sandbox.open_requested
        status = "retained" if self.retained else "released"
        if self.retained:
            status = {"released": "released", "cleanup_failed": "failed", "unknown": "unknown"}.get(
                sandbox.timeout_workspace_state, status)
        elif has_sandbox and not sandbox.release_on_exit:
            status = "unknown"

        exit_code = 0
        try:
            sandbox.close()
        except (Exception, KeyboardInterrupt) as error:
            status = "failed"
            detail = str(error) or type(error).__name__
            cleanup["error"] = detail
            if self.trace:
                self.trace("清理错误", {"session_id": sandbox.session_id, "message": detail})
            print(f"沙箱会话 {sandbox.session_id} 清理失败：{detail}", file=sys.stderr)
            exit_code = 130 if isinstance(error, KeyboardInterrupt) else 1
        if has_sandbox:
            cleanup.update(status=status, backend="docker", sandbox_id=sandbox.session_id, server=self.server)
        return exit_code
