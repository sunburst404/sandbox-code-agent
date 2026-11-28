"""单机沙箱的文件传输与本地报告发布。"""

import os
import re
import subprocess
import tempfile
import textwrap
import uuid
from http import HTTPStatus


MAX_INPUT_BYTES = 1024 * 1024
MAX_REPORT_BYTES = 1024 * 1024
REPORT_PATH = "/workspace/output/report.txt"
ARTIFACT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")

WRITE_INPUT = textwrap.dedent("""\
    import os
    import shutil
    import sys
    import uuid

    os.makedirs('/workspace/input', exist_ok=True)
    directory = os.open('/workspace/input', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = '.upload-' + uuid.uuid4().hex
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        with os.fdopen(descriptor, 'wb') as target:
            shutil.copyfileobj(sys.stdin.buffer, target)
        os.replace(temporary, sys.argv[1], src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.close(directory)
    """)

READ_REPORT = textwrap.dedent("""\
    import os
    import stat
    import sys

    try:
        directory = os.open('/workspace/output', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptor = os.open('report.txt', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                sys.exit('report-not-regular')
            limit = int(sys.argv[1])
            content = source.read(limit + 1)
    except FileNotFoundError:
        sys.exit('report-missing')
    except OSError:
        sys.exit('report-not-regular')

    if len(content) > limit:
        sys.exit('report-too-large')
    sys.stdout.buffer.write(content)
    """)


class SandboxFileError(Exception):
    def __init__(self, status, message):
        """保存可以直接返回给调用方的文件操作错误。"""
        super().__init__(message)
        self.status = status


def input_path(filename: str) -> str:
    """只允许输入目录下一层文件名，避免上传路径越界。"""
    if (
        filename in {"", ".", ".."}
        or "/" in filename
        or "\\" in filename
        or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        or len(filename.encode("utf-8")) > 255
    ):
        raise ValueError("输入文件名必须是单个合法文件名，且不超过 255 个 UTF-8 字节")
    return f"/workspace/input/{filename}"


def write_input(sandbox, filename, content):
    """通过 stdin 把文件内容写入沙箱的指定输入位置。"""
    completed = subprocess.run(
        ["docker", "exec", "-i", sandbox.container_id, "python3", "-I", "-c", WRITE_INPUT, filename],
        input=content, capture_output=True, timeout=10,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"写入沙箱输入失败：{completed.stderr.decode(errors='replace').strip()}")


def collect_report(sandbox):
    """从沙箱读取固定报告，在读取端限制最多复制 1 MiB。"""
    completed = subprocess.run(
        ["docker", "exec", sandbox.container_id, "python3", "-I", "-c", READ_REPORT, str(MAX_REPORT_BYTES)],
        capture_output=True, timeout=10,
    )
    if completed.returncode == 0:
        return completed.stdout
    detail = completed.stderr.decode(errors="replace").strip()
    if detail == "report-missing":
        raise SandboxFileError(HTTPStatus.NOT_FOUND, "沙箱里还没有 output/report.txt")
    if detail == "report-not-regular":
        raise SandboxFileError(HTTPStatus.BAD_REQUEST, "报告必须是输出目录中的普通文件")
    if detail == "report-too-large":
        raise SandboxFileError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "报告超过 1 MiB")
    raise RuntimeError(f"读取沙箱报告失败：{detail}")


def publish_report(storage, session_id, content):
    """完整写入临时文件后，在同一目录内一次性发布报告。"""
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = storage / session_id
    directory.mkdir(mode=0o700, exist_ok=True)
    artifact_id = uuid.uuid4().hex
    descriptor, temporary = tempfile.mkstemp(prefix=".upload-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(content)
        os.replace(temporary, directory / artifact_id)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return artifact_id


def read_artifact(storage, session_id, artifact_id):
    """只从指定会话的报告目录读取已发布的副本。"""
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise SandboxFileError(HTTPStatus.NOT_FOUND, "找不到已发布的报告")
    try:
        return (storage / session_id / artifact_id).read_bytes()
    except FileNotFoundError as error:
        raise SandboxFileError(HTTPStatus.NOT_FOUND, "找不到已发布的报告") from error
