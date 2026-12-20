"""在宿主机并行排空两个管道。命令内容只交给容器中的解释器。"""
import os
import selectors
import subprocess
import time
import uuid
from dataclasses import dataclass

from sandbox_common.contract import WORKSPACE_ROOT

@dataclass(frozen=True)
class ExecutionResult:
    state: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    infrastructure_error: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    workspace_state: str | None = None
    workspace_warning: str = ""


def run_bash(sandbox, command, timeout, cwd=None):
    shell = sandbox.config.shell
    flags = ["--noprofile", "--norc"] if shell == "/bin/bash" else []
    return _run(sandbox, [shell, *flags, "-c", command], timeout, cwd)


def collect(argv, seconds, limit):
    """保留各流的前 limit 字节及 stderr 尾部的完成标记，超时关闭 CLI。"""
    deadline = time.monotonic() + seconds
    buffers = [bytearray(), bytearray()]
    tail = bytearray()
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as proc, selectors.DefaultSelector() as streams:
        streams.register(proc.stdout, selectors.EVENT_READ, 0)
        streams.register(proc.stderr, selectors.EVENT_READ, 1)
        try:
            while streams.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, seconds)
                for key, _ in streams.select(remaining):
                    data = os.read(key.fd, 65536)
                    if not data:
                        streams.unregister(key.fileobj)
                        continue
                    buf = buffers[key.data]
                    buf.extend(data[:limit + 128 - len(buf)])
                    if key.data == 1:
                        tail.extend(data)
                        del tail[:-128]
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            proc.kill()
            raise
    return proc.returncode, bytes(buffers[0]), bytes(buffers[1]), bytes(tail)


# 进程正常退出时记录真实退出码，区分用户 exit 124/143 与 timeout。
# TERM trap 也处理 BusyBox 只向直接子进程发信号的情况。
SUPERVISE = r"""
marker=$1
shift
trap 'kill -TERM "$child" 2>/dev/null || :; wait "$child"; exit 143' TERM
"$@" &
child=$!
wait "$child"
printf '%s:%d:' "$marker" "$?" >&2
"""
WRAPPER = r"""
marker=$1
dir=$2
shift 2
if ! cd -P "$dir" || [ "$(pwd -P)" != "$dir" ]; then
    printf 'Invalid workspace directory: %s\n%s:2:%s:0' "$dir" "$marker" "$marker" >&2
    exit 0
fi
"$@"
printf '%s:%d' "$marker" "$?" >&2
"""


def _run(sandbox, argv, timeout, cwd=None):
    # zyw bash命令实际执行
    config = sandbox.config
    limits = config.execution
    marker = uuid.uuid4().hex
    args = ["docker", "exec", "-w", WORKSPACE_ROOT, sandbox.container_id,
            "/bin/sh", "-c", WRAPPER, "run", marker, cwd or config.workdir,
            "timeout", "-k", str(limits.kill_grace), str(timeout),
            "/bin/sh", "-c", SUPERVISE, "watch", marker, *argv]
    start = time.monotonic()
    try:
        code, out, err, tail = collect(args, timeout + limits.kill_grace + 5, limits.output_limit)
    except subprocess.TimeoutExpired:
        return discard(sandbox, "宿主机等待 Docker 执行超时")
    except (OSError, subprocess.SubprocessError) as error:
        return ExecutionResult("infrastructure_error", infrastructure_error=str(error))

    tag = marker.encode() + b":"
    if code or tag not in tail:
        return ExecutionResult("infrastructure_error",
                               infrastructure_error=err[:limits.output_limit].decode(errors="replace") or "Docker 未返回完成标记")
    _, _, outer = tail.rpartition(tag)
    if not outer.isdigit():
        return ExecutionResult("infrastructure_error", infrastructure_error="Docker 返回异常")
    err = err.partition(tag)[0]
    n = limits.output_limit
    output = dict(stdout=out[:n].decode(errors="replace"), stderr=err[:n].decode(errors="replace"),
                  stdout_truncated=len(out) > n, stderr_truncated=len(err) > n)
    inner = tail.split(tag)
    if len(inner) == 3 and inner[1][:-1].isdigit() and outer == b"0":
        status = int(inner[1][:-1])
        return ExecutionResult("failed" if status else "succeeded", exit_code=status, **output)
    if int(outer) in (124, 137, 143) and time.monotonic() - start >= timeout:
        return on_timeout(sandbox, timeout, output)
    return ExecutionResult("infrastructure_error", infrastructure_error="执行器未正常完成", **output)


def discard(sandbox, detail, **output):
    error = sandbox.close()
    return ExecutionResult("timed_out", infrastructure_error=detail + (f"，清理失败：{error}" if error else "，已删除会话容器"),
                           workspace_state="cleanup_failed" if error else "released", **output)


def on_timeout(sandbox, timeout, output):
    detail = f"执行超过 {timeout} 秒"
    try:
        if sandbox.idle():
            return ExecutionResult("timed_out", infrastructure_error=detail,
                                   workspace_state="retained", **output)
    except (OSError, subprocess.SubprocessError):
        pass
    return discard(sandbox, detail + "，无法确认子进程已清理", **output)
