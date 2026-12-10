"""发布本机产物，以及读取当前对话的本机或旧 Docker 产物。"""

from pathlib import Path

from agent_app.conversation import Conversation, ConversationError
from agent_app.sandbox_client import SandboxClient, SandboxError
from agent_app.sandbox_contract import ARTIFACT_ID_PATTERN, input_path
from agent_app.utils.task_files import TaskFileError, save_report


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


def publish_docker(sandbox, conversation: Conversation | None, filename: str, destination: Path, *,
                   automatic: bool = False, on_published=None) -> dict:
    artifact = {"artifact_id": sandbox.publish_report()} if automatic else sandbox.publish_file(filename)
    artifact_id = artifact["artifact_id"]
    if conversation is not None:
        conversation.add_artifact(artifact_id, destination.name)
    if on_published is not None:
        on_published(artifact_id)
    try:
        save_report(destination, sandbox.download_report(artifact_id))
    except (SandboxError, TaskFileError) as error:
        session = f"session_id={sandbox.session_id}，" if conversation is None else ""
        raise TaskFileError(f"产物已发布（{session}artifact_id={artifact_id}），但本机导出失败：{error}") from error
    print(f"产物已保存：{destination}（artifact_id={artifact_id}）", flush=True)
    return {**artifact, "saved": True}


def list_legacy_artifacts(conversation: Conversation, docker_url: str) -> list[dict]:
    status, body = SandboxClient(docker_url).request("GET", f"/sandboxes/{conversation.id}/artifacts")
    if status != 200 or not isinstance(body.get("artifacts"), list):
        raise SandboxError(f"查询产物失败（HTTP {status}）：{body.get('error', '')}")
    recorded = {item["artifact_id"]: item for item in body["artifacts"]}
    for artifact_id, filename, created in conversation.artifacts():
        recorded.setdefault(artifact_id, {"artifact_id": artifact_id, "filename": filename,
                                           "created_at": created, "size_bytes": "未知"})
    return list(recorded.values())


def download_artifact(conversation: Conversation, artifact_id: str, output_dir: str | None,
                      docker_url: str | None) -> Path:
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise ConversationError("产物 ID 无效")
    if not output_dir:
        raise ConversationError("下载产物需要先绑定 --output-dir")
    local = conversation.read_local_artifact(artifact_id)
    if local is not None:
        filename, content = local
    elif docker_url is not None:
        filename = next((name for key, name, _ in conversation.artifacts() if key == artifact_id), None)
        if filename is None:
            filename = next((item["filename"] for item in list_legacy_artifacts(conversation, docker_url)
                             if item["artifact_id"] == artifact_id), None)
        if filename is None:
            raise ConversationError("该对话没有这个产物")
        content = SandboxClient(docker_url).download(f"/sandboxes/{conversation.id}/artifacts/{artifact_id}")
    else:
        if any(key == artifact_id for key, _, _ in conversation.artifacts()):
            raise ConversationError("该产物由 Docker 服务保存，请使用 --sandbox-backend docker 下载")
        raise ConversationError("该对话没有这个产物")
    try:
        input_path(filename)
    except ValueError as error:
        raise ConversationError("产物记录中的文件名无效") from error
    destination = Path(output_dir) / filename
    save_report(destination, content)
    return destination
