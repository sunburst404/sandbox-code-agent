"""单机沙箱的文件传输与本地报告发布。"""

import os
import subprocess
import tempfile
import uuid
from http import HTTPStatus

from agent_app.sandbox_contract import ARTIFACT_ID_PATTERN, MAX_INPUT_BYTES, MAX_REPORT_BYTES, REPORT_PATH, input_path
from agent_app.sandbox_file_commands import READ_REPORT, WRITE_INPUT


class SandboxFileError(Exception):
    def __init__(self, status, message):
        """保存可以直接返回给调用方的文件操作错误。"""
        super().__init__(message)
        self.status = status


def write_input(sandbox, filename, content):
    """通过 stdin 把文件内容写入沙箱的指定输入位置。"""
    completed = subprocess.run(
        ["docker", "exec", "-i", sandbox.container_id, "python3", "-I", "-c", WRITE_INPUT, filename],
        input=content, capture_output=True, timeout=10,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"写入沙箱输入失败：{completed.stderr.decode(errors='replace').strip()}")


def collect_report(sandbox, filename="report.txt"):
    """从沙箱输出目录读取一个普通文件，最多复制 1 MiB。"""
    try:
        input_path(filename)
    except (ValueError, UnicodeError) as error:
        raise SandboxFileError(HTTPStatus.BAD_REQUEST, "输出文件名无效") from error
    completed = subprocess.run(
        ["docker", "exec", sandbox.container_id, "python3", "-I", "-c", READ_REPORT, str(MAX_REPORT_BYTES), filename],
        capture_output=True, timeout=10,
    )
    if completed.returncode == 0:
        return completed.stdout
    detail = completed.stderr.decode(errors="replace").strip()
    if detail == "report-missing":
        raise SandboxFileError(HTTPStatus.NOT_FOUND, f"沙箱输出目录中没有文件：{filename}")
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
