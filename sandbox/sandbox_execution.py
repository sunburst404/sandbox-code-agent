"""有输出上限的沙箱执行，以及程序退出和执行通道错误的区分。"""

import json
import subprocess
import textwrap
from dataclasses import dataclass


OUTPUT_LIMIT = 16 * 1024
TIME_LIMIT = 5

COLLECT_OUTPUT = textwrap.dedent("""\
    import json
    import os
    import selectors
    import subprocess
    import sys

    limit = int(sys.argv[1])
    output = {'stdout': bytearray(), 'stderr': bytearray()}
    truncated = {'stdout': False, 'stderr': False}
    with subprocess.Popen(
        sys.argv[2:],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as user_process, selectors.DefaultSelector() as streams:
        streams.register(user_process.stdout, selectors.EVENT_READ, 'stdout')
        streams.register(user_process.stderr, selectors.EVENT_READ, 'stderr')
        while streams.get_map():
            for key, _ in streams.select():
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                stream = key.data
                remaining = limit - len(output[stream])
                output[stream].extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated[stream] = True
        returncode = user_process.wait()

    print(json.dumps({
        'exit_code': returncode if returncode >= 0 else 128 - returncode,
        'stdout': output['stdout'].decode(errors='replace'),
        'stderr': output['stderr'].decode(errors='replace'),
        'stdout_truncated': truncated['stdout'],
        'stderr_truncated': truncated['stderr'],
    }))
    """)


@dataclass(frozen=True)
class ExecutionResult:
    state: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    infrastructure_error: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False


def run_python(sandbox, code):
    """用隔离模式在容器内执行 Python。"""
    return _run(sandbox, ["python3", "-I", "-c", code], TIME_LIMIT)


def run_bash(sandbox, command, timeout=TIME_LIMIT):
    """在容器内用 Bash 执行命令，继承容器的默认工作目录。"""
    return _run(sandbox, ["/bin/bash", "--noprofile", "--norc", "-c", command], timeout)


def _run(sandbox, argv, timeout):
    """在容器内收集输出，并在无法按时取得结果时尝试删除容器。"""
    try:
        completed = subprocess.run(
            ["docker", "exec", sandbox.container_id, "python3", "-I", "-c", COLLECT_OUTPUT, str(OUTPUT_LIMIT), *argv],
            capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        cleanup_error = sandbox.close()
        detail = f"清理失败：{cleanup_error}" if cleanup_error else "已删除会话容器"
        return ExecutionResult("timed_out", infrastructure_error=f"执行超过 {timeout} 秒，{detail}")
    except (OSError, subprocess.SubprocessError) as error:
        return ExecutionResult("infrastructure_error", infrastructure_error=str(error))

    if completed.returncode != 0:
        detail = completed.stderr.decode(errors="replace").strip()
        return ExecutionResult("infrastructure_error", infrastructure_error=detail or "Docker 执行通道失败")
    try:
        result = json.loads(completed.stdout)
        state = "succeeded" if result["exit_code"] == 0 else "failed"
        return ExecutionResult(state, **result)
    except (ValueError, TypeError, KeyError):
        return ExecutionResult("infrastructure_error", infrastructure_error="未收到有效的容器执行结果")
