"""Agent 使用的沙箱 HTTP 接口约定。"""

import re

DEFAULT_SANDBOX_PORT = 18089
WORKSPACE_ROOT = "/workspace"
INPUT_DIR = f"{WORKSPACE_ROOT}/input"
OUTPUT_DIR = f"{WORKSPACE_ROOT}/output"
REPORT_PATH = f"{OUTPUT_DIR}/report.txt"
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ARTIFACT_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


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
    return f"{INPUT_DIR}/{filename}"


def output_path(filename: str) -> str:
    input_path(filename)
    return f"{OUTPUT_DIR}/{filename}"
