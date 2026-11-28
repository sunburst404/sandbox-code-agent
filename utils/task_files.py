"""读取任务的本机输入，并保存发布后的报告。"""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from agent_app.sandbox.sandbox_files import MAX_INPUT_BYTES, input_path


class TaskFileError(RuntimeError):
    """无法读取输入或在本机保存报告。"""


def read_input_files(paths: list[Path]) -> dict[str, bytes]:
    """在申请容器前读取输入，避免上传同名文件或超过工作区容量。"""
    files = {}
    total_bytes = 0
    for path in paths:
        try:
            input_path(path.name)
        except ValueError as error:
            raise TaskFileError(f"输入文件名无效：{path.name}") from error
        if path.name in files:
            raise TaskFileError(f"输入文件同名：{path.name}")
        data = read_input_file(path)
        total_bytes += len(data)
        if total_bytes > 16 * 1024 * 1024:
            raise TaskFileError("输入文件总大小超过 16 MiB 的沙箱工作区容量")
        files[path.name] = data
    return files


def read_input_file(path: Path) -> bytes:
    """读取有限大小的原始文件字节。"""
    try:
        if not path.is_file():
            raise TaskFileError(f"输入必须是可读取的普通文件：{path}")
        with path.open("rb") as source:
            data = source.read(MAX_INPUT_BYTES + 1)
    except OSError as error:
        raise TaskFileError(f"读取输入失败：{path}（{error.strerror}）") from error
    if len(data) > MAX_INPUT_BYTES:
        raise TaskFileError(f"输入文件超过 1 MiB：{path}")
    return data


def check_report_destination(path: Path) -> None:
    """开始任务前检查目标路径，避免覆盖已有文件。"""
    if os.path.lexists(path):
        raise TaskFileError(f"输出路径已存在，请指定新路径：{path}")


def save_report(path: Path, content: bytes) -> None:
    """完整写入临时文件后再发布到本机，并避免覆盖已有路径。"""
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, prefix=".agent-report-", delete=False) as file:
            temporary = Path(file.name)
            file.write(content)
        os.link(temporary, path)
    except FileExistsError as error:
        raise TaskFileError(f"输出路径已存在，请指定新路径：{path}") from error
    except OSError as error:
        raise TaskFileError(f"保存报告失败：{path}（{error.strerror}）") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
