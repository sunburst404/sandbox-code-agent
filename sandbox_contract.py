"""Agent 使用的沙箱 HTTP 接口约定。"""

import re

MAX_INPUT_BYTES = 1024 * 1024
MAX_REPORT_BYTES = 1024 * 1024
REPORT_PATH = "/workspace/output/report.txt"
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
    return f"/workspace/input/{filename}"
