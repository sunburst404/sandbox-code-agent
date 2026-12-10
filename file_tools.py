"""读取用户授权的本机输入并在必要时与沙箱传递文件。"""

import csv
import json
import os
import stat
from io import StringIO
from pathlib import Path
from uuid import uuid4

from agent_app.artifacts import publish_docker
from agent_app.sandbox_client import SandboxError, SandboxTransportError
from agent_app.sandbox_contract import MAX_INPUT_BYTES, input_path
from agent_app.utils.task_files import TaskFileError


def definition(name, description, properties, required):
    """生成模型可用的工具定义。"""
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}}


LIST_INPUTS = definition("list_inputs", "List available files in the user's input directory, without uploading them.", {}, [])
READ_INPUT = definition("read_input", "Read bounded UTF-8 text or a structured CSV preview from an authorized local input. "
                        "Provide input_name for a file supplied with --input, or file_id from list_inputs. "
                        "If next_offset is a number, pass it as offset to read the next part.", {
    "input_name": {"type": "string", "description": "Filename supplied with --input"},
    "file_id": {"type": "string", "description": "File ID returned by list_inputs"},
    "view": {"type": "string", "enum": ["text", "table"], "description": "Text by default. Table returns CSV columns, row count, and a sample."},
    "offset": {"type": "integer", "minimum": 0, "description": "Offset in the text view, starting at zero"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 4000, "description": "Maximum characters in the text view"},
}, [])
UPLOAD_INPUT = definition("upload_input", "Upload a file selected from list_inputs to the sandbox.",
                          {"file_id": {"type": "string", "description": "file_id returned by list_inputs"}}, ["file_id"])
PUBLISH_FILE = definition("publish_file", "Publish one file from /workspace/output/ and save it to the user's output directory.",
                           {"filename": {"type": "string", "description": "Single filename within /workspace/output/"}}, ["filename"])
RESTORE_ARTIFACT = definition("restore_artifact", "Copy a published artifact from this conversation into the sandbox inputs.",
                              {"artifact_id": {"type": "string", "description": "ID of a published artifact"}}, ["artifact_id"])


class FileTools:
    def __init__(self, environment, conversation, input_dir, output_dir, *, publisher=None, automatic_report=None,
                 restore_enabled=False, input_files=None, ensure_workspace=None):
        self.env = environment
        self.conversation = conversation
        self.input_dir = Path(input_dir) if input_dir else None
        self.output_dir = Path(output_dir) if output_dir else None
        self.publisher = publisher
        self.automatic_report = automatic_report
        self.restore_enabled = restore_enabled
        self.input_files = input_files or {}
        self.ensure_workspace = ensure_workspace
        self.candidates = {}
        self.delegate = None

    def get_template_vars(self, **kwargs):
        return self.env.get_template_vars(**kwargs)

    def serialize(self):
        return self.env.serialize()

    def execute(self, action):
        """分发 Bash 和文件工具，并保留每次工具调用的结果。"""
        name, args = action.get("name", "bash"), action.get("arguments", {})
        if name == "bash":
            self._prepare_workspace()
            return self.env.execute({"command": args.get("command", action.get("command")), "tool_call_id": action.get("tool_call_id")})
        if name == "delegate_job" and self.delegate is not None:
            return self.delegate.execute(action)
        if self.env.trace:
            self.env.trace("文件工具调用", {"name": name, "arguments": args, "tool_call_id": action.get("tool_call_id")})
        try:
            if name == "list_inputs" and self.input_dir and not args:
                result = self.list_inputs()
            elif name == "read_input" and (self.input_files or self.input_dir):
                result = self.read_input(args)
            elif name == "upload_input" and self.input_dir and set(args) == {"file_id"} and isinstance(args["file_id"], str):
                result = self.upload_input(args["file_id"])
            elif name == "publish_file" and self.output_dir and set(args) == {"filename"} and isinstance(args["filename"], str):
                result = self.publish_file(args["filename"])
            elif name == "restore_artifact" and self.restore_enabled and set(args) == {"artifact_id"} and isinstance(args["artifact_id"], str):
                result = self.restore_artifact(args["artifact_id"])
            else:
                raise ValueError("未知工具或参数无效")
            output = {"output": json.dumps(result, ensure_ascii=False), "returncode": 0, "exception_info": ""}
        except SandboxTransportError:
            raise
        except (OSError, ValueError, TaskFileError, SandboxError) as error:
            output = {"output": "", "returncode": 1, "exception_info": str(error)}
        if self.env.trace:
            self.env.trace("文件工具结果", {"name": name, "tool_call_id": action.get("tool_call_id"), **output})
        return output

    def list_inputs(self):
        """列出目录内的普通文件并给本轮使用的文件分配 ID。"""
        self.candidates = {}
        files = []
        with os.scandir(self.input_dir) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    input_path(entry.name)
                except (ValueError, UnicodeError):
                    continue
                metadata = entry.stat(follow_symlinks=False)
                file_id = uuid4().hex
                self.candidates[file_id] = (entry.name, metadata.st_dev, metadata.st_ino)
                files.append({"file_id": file_id, "name": entry.name, "size_bytes": metadata.st_size})
        return {"files": files}

    def upload_input(self, file_id):
        """读取用户选择的普通文件并上传，检查文件未被替换。"""
        filename, content = self.read_input_candidate(file_id)
        self._prepare_workspace()
        sandbox_path = self.env.upload_file(filename, content)
        return {"file_id": file_id, "path": sandbox_path, "size_bytes": len(content)}

    def read_input_candidate(self, file_id: str) -> tuple[str, bytes]:
        if file_id not in self.candidates:
            raise ValueError("文件 ID 无效，请重新调用 list_inputs")
        filename, device, inode = self.candidates[file_id]
        directory = os.open(self.input_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                metadata = os.fstat(source.fileno())
                if not stat.S_ISREG(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != (device, inode):
                    raise ValueError("文件已变化，请重新调用 list_inputs")
                content = source.read(MAX_INPUT_BYTES + 1)
        finally:
            os.close(directory)
        if len(content) > MAX_INPUT_BYTES:
            raise ValueError("输入文件超过 1 MiB")
        return filename, content

    def read_input(self, args: dict) -> dict:
        sources = set(args) - {"view", "offset", "limit"}
        if sources not in ({"input_name"}, {"file_id"}):
            raise ValueError("请提供 input_name 或 file_id 中的一项")
        view = args.get("view", "text")
        if view not in ("text", "table") or (view == "table" and ({"offset", "limit"} & args.keys())):
            raise ValueError("view 须为 text 或 table，offset 和 limit 用于 text")
        offset, limit = args.get("offset", 0), args.get("limit", 4000)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 4000:
            raise ValueError("offset 须为非负整数，limit 须为 1 至 4000 的整数")
        if "input_name" in sources:
            filename = args["input_name"]
            if not isinstance(filename, str) or filename not in self.input_files:
                raise ValueError("input_name 须为通过 --input 授权的文件名")
            content = self.input_files[filename]
        else:
            file_id = args["file_id"]
            if not isinstance(file_id, str):
                raise ValueError("file_id 须为 list_inputs 返回的文件 ID")
            filename, content = self.read_input_candidate(file_id)
        try:
            decoded = content.decode("utf-8-sig")
            if "\x00" in decoded:
                raise ValueError
        except ValueError:
            raise ValueError("read_input 仅支持 UTF-8 文本。可以通过执行工具处理其他格式。") from None
        if view == "table":
            if Path(filename).suffix.lower() != ".csv":
                raise ValueError("table 视图仅支持 CSV")
            return {"filename": filename, **self._csv_preview(decoded)}
        end = offset + limit
        return {"filename": filename, "content": decoded[offset:end], "size_bytes": len(content),
                "offset": offset, "next_offset": end if end < len(decoded) else None}

    @staticmethod
    def _csv_preview(content: str) -> dict:
        try:
            rows = (row for row in csv.reader(StringIO(content, newline=""), strict=True) if row)
            columns = next(rows, [])
            rows_preview = []
            row_count = 0
            for row in rows:
                row_count += 1
                if len(rows_preview) < 5:
                    rows_preview.append([cell[:80] for cell in row[:12]])
        except csv.Error as error:
            raise ValueError(f"无法解析 CSV：{error}") from error
        return {"columns": [cell[:80] for cell in columns[:12]], "column_count": len(columns),
                "row_count": row_count, "rows_preview": rows_preview,
                "preview_limits": {"rows": 5, "columns": 12, "characters_per_cell": 80}}

    def _prepare_workspace(self) -> None:
        if self.ensure_workspace:
            self.ensure_workspace()

    def restore_artifact(self, artifact_id: str) -> dict:
        artifact = self.conversation.read_local_artifact(artifact_id)
        if artifact is None:
            raise ValueError("该对话没有这个可恢复产物")
        filename, content = artifact
        suffix = Path(filename).suffix[:32]
        self._prepare_workspace()
        path = self.env.upload_file(f"artifact-{artifact_id}{suffix}", content)
        return {"artifact_id": artifact_id, "filename": filename, "path": path, "size_bytes": len(content)}

    def publish_file(self, filename):
        """发布指定文件，登记产物后下载到用户绑定的目录。"""
        input_path(filename)
        if filename == self.automatic_report:
            raise ValueError(f"{filename} 将在提交后由 --output 自动导出")
        self._prepare_workspace()
        if self.publisher is not None:
            return self.publisher(filename, self.output_dir / filename)
        return publish_docker(self.env, self.conversation, filename, self.output_dir / filename)
