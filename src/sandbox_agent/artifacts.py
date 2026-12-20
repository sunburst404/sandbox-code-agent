"""发布本机产物，以及读取当前对话的产物。"""

from pathlib import Path

from sandbox_agent.conversation import Conversation, ConversationError
from sandbox_common.contract import ARTIFACT_ID_PATTERN, REPORT_PATH, input_path
from sandbox_agent.utils.task_files import TaskFileError, save_report


def report_version(sandbox) -> str | None:
    info = sandbox.stat(REPORT_PATH)
    return info["version"] if info else None


def publish_local(sandbox, conversation: Conversation | None, filename: str, destination: Path, *, on_published=None) -> dict:
    if conversation is not None:
        try:
            input_path(destination.name)
        except ValueError as error:
            raise TaskFileError(f"产物文件名无效：{destination.name}") from error
    return publish_content(conversation, destination, sandbox.read_output_file(filename), on_published=on_published,
                           trace=sandbox.trace, source={"session_id": sandbox.session_id} if sandbox.trace else None)


def publish_content(conversation: Conversation | None, destination: Path, content: bytes, *, on_published=None,
                    artifact_id: str | None = None, trace=None, source=None) -> dict:
    if conversation is None:
        save_report(destination, content)
        print(f"产物已保存：{destination}", flush=True)
        return {"filename": destination.name, "size_bytes": len(content), "saved": True}
    artifact = conversation.publish_artifact(destination.name, content, artifact_id=artifact_id)
    artifact_id = artifact["artifact_id"]
    if on_published is not None:
        on_published(artifact_id)
    if trace:
        trace("沙箱产物", {**(source or {}), "conversation_id": conversation.id, **artifact})
    try:
        save_report(destination, content)
    except TaskFileError as error:
        raise TaskFileError(f"产物已发布，artifact_id={artifact_id}，但本机导出失败：{error}") from error
    print(f"产物已保存：{destination}（artifact_id={artifact_id}）", flush=True)
    return {**artifact, "saved": True}


def download_artifact(conversation: Conversation, artifact_id: str, output_dir: str | None) -> Path:
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise ConversationError("产物 ID 无效")
    if not output_dir:
        raise ConversationError("下载产物需要先绑定 --output-dir")
    local = conversation.read_local_artifact(artifact_id)
    if local is None:
        raise ConversationError("该对话没有这个产物")
    filename, content = local
    try:
        input_path(filename)
    except ValueError as error:
        raise ConversationError("产物记录中的文件名无效") from error
    destination = Path(output_dir) / filename
    save_report(destination, content)
    return destination
