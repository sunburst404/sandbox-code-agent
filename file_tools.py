"""在用户指定的本机目录和会话沙箱之间传递选中的文件。"""

import json
import os
import stat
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
UPLOAD_INPUT = definition("upload_input", "Upload a file selected from list_inputs to the sandbox.",
                          {"file_id": {"type": "string", "description": "file_id returned by list_inputs"}}, ["file_id"])
PUBLISH_FILE = definition("publish_file", "Publish one file from /workspace/output/ and save it to the user's output directory.",
                           {"filename": {"type": "string", "description": "Single filename within /workspace/output/"}}, ["filename"])
RESTORE_ARTIFACT = definition("restore_artifact", "Copy a published artifact from this conversation into the sandbox inputs.",
                              {"artifact_id": {"type": "string", "description": "ID of a published artifact"}}, ["artifact_id"])


class FileTools:
    def __init__(self, environment, conversation, input_dir, output_dir, *, publisher=None, automatic_report=None,
                 restore_enabled=False):
        self.env = environment
        self.conversation = conversation
        self.input_dir = Path(input_dir) if input_dir else None
        self.output_dir = Path(output_dir) if output_dir else None
        self.publisher = publisher
        self.automatic_report = automatic_report
        self.restore_enabled = restore_enabled
        self.candidates = {}

    def get_template_vars(self, **kwargs):
        return self.env.get_template_vars(**kwargs)

    def serialize(self):
        return self.env.serialize()

    def execute(self, action):
        """分发 Bash 和文件工具，并保留每次工具调用的结果。"""
        name, args = action.get("name", "bash"), action.get("arguments", {})
        if name == "bash":
            return self.env.execute({"command": args.get("command"), "tool_call_id": action.get("tool_call_id")})
        if self.env.trace:
            self.env.trace("文件工具调用", {"name": name, "arguments": args, "tool_call_id": action.get("tool_call_id")})
        try:
            if name == "list_inputs" and self.input_dir and not args:
                result = self.list_inputs()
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
        sandbox_path = self.env.upload_file(filename, content)
        return {"file_id": file_id, "path": sandbox_path, "size_bytes": len(content)}

    def restore_artifact(self, artifact_id: str) -> dict:
        artifact = self.conversation.read_local_artifact(artifact_id)
        if artifact is None:
            raise ValueError("该对话没有这个可恢复产物")
        filename, content = artifact
        suffix = Path(filename).suffix[:32]
        path = self.env.upload_file(f"artifact-{artifact_id}{suffix}", content)
        return {"artifact_id": artifact_id, "filename": filename, "path": path, "size_bytes": len(content)}

    def publish_file(self, filename):
        """发布指定文件，登记产物后下载到用户绑定的目录。"""
        input_path(filename)
        if filename == self.automatic_report:
            raise ValueError(f"{filename} 将在提交后由 --output 自动导出")
        if self.publisher is not None:
            return self.publisher(filename, self.output_dir / filename)
        return publish_docker(self.env, self.conversation, filename, self.output_dir / filename)
