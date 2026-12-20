import shlex

from sandbox_common.errors import Submitted


SUBMISSION_MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def check_submission(stdout: str, returncode: int | None) -> None:
    """识别上游完成信号并取出随后的最终回复。"""
    lines = stdout.lstrip().splitlines(keepends=True)
    if returncode == 0 and lines and lines[0].strip() == SUBMISSION_MARKER:
        submission = "".join(lines[1:])
        raise Submitted({
            "role": "exit",
            "content": submission,
            "extra": {"exit_status": "Submitted", "submission": submission},
        })


def check_bash_submission(command: str, stdout: str, returncode: int | None) -> None:
    """仅将显式提交命令的输出识别为任务结束信号。"""
    if not stdout.lstrip().startswith(SUBMISSION_MARKER):
        return
    try:
        args = shlex.split(command)
    except ValueError:
        return
    if args[:2] == ["echo", SUBMISSION_MARKER] or args[:3] == ["printf", r"%s\n", SUBMISSION_MARKER]:
        check_submission(stdout, returncode)
