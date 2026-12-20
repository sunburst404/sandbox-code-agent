"""记录任务结果、产物交付、沙箱清理和最后一个工具调用。"""

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sandbox_agent.conversation import Conversation, ConversationError


class RunCheckpoint:
    def __init__(self, conversation: Conversation | None, task: str, *, inputs: list[str], output: str | None,
                 resumed_from: str | None = None):
        self.conversation = conversation
        artifact_ids = conversation.artifact_ids() if conversation else set()
        if conversation:
            previous = conversation.last_attempt()
            if previous is not None and "artifact_ids" not in previous:
                freeze_artifacts(previous, artifact_ids)
                if previous["status"] == "Running":
                    previous["status"] = "Interrupted"
                conversation.save_attempt(previous)
        self.run_id = uuid4().hex
        self.state = {"run_id": self.run_id, "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
                      "task": task, "status": "Running", "last_tool": None, "inputs": inputs, "output": output,
                      "existing_artifact_ids": sorted(artifact_ids), "workspace": None,
                      "delivery": {"status": "pending" if output else "not_requested", "files": []},
                      "cleanup": {"status": "not_applicable"}}
        if resumed_from is not None:
            self.state["resumed_from"] = resumed_from
        self.save()

    def save(self) -> None:
        if self.conversation is not None:
            self.conversation.save_attempt(self.state)

    def expect_report(self, filename: str, destination: Path) -> None:
        self.state["delivery"]["files"].append({"filename": filename, "destination": str(destination), "status": "waiting"})
        self.save()

    def observe(self, action: dict, result: dict | None) -> None:
        if result is None:
            self.state["last_tool"] = {
                "state": "started", "name": action.get("name", "bash"),
                "tool_call_id": action.get("tool_call_id"),
                "arguments": str(action.get("arguments", {}))[:2000],
            }
        else:
            self.state["last_tool"].update(
                state="finished", returncode=result.get("returncode"),
                output=str(result.get("output", ""))[:2000],
                error=str(result.get("exception_info", ""))[:500],
            )
            extra = result.get("extra", {})
            self.state["last_tool"].update({key: extra[key] for key in ("sandbox_state", "execution_id", "workspace_state") if extra.get(key) is not None})
        self.save()

    def publish(self, publisher: Callable[..., dict], filename: str, destination: Path) -> dict:
        delivery = self.state["delivery"]
        file = {"filename": filename, "destination": str(destination), "status": "pending"}
        # 重试同一路径时，汇总以最后一次交付结果为准。已发布的各版本仍可按 ID 下载。
        delivery["files"] = [item for item in delivery["files"] if item["destination"] != file["destination"]]
        delivery["files"].append(file)
        delivery["status"] = "pending"
        self.save()

        def published(artifact_id: str) -> None:
            file.update(status="published", artifact_id=artifact_id)
            self.save()

        try:
            result = publisher(filename, destination, on_published=published)
        except (Exception, KeyboardInterrupt) as error:
            file.update(status="failed", error=str(error) or type(error).__name__)
            raise
        else:
            file["status"] = "delivered"
            return result
        finally:
            update_delivery_status(delivery)
            self.save()

    def set_cleanup(self, status: str, **details) -> None:
        self.state["cleanup"].update(status=status, **details)
        self.save()

    def set_workspace(self, details: dict) -> None:
        self.state["workspace"] = dict(details)
        self.save()

    def finish_task(self, status: str, *, submission: str | None = None) -> None:
        self.state["status"] = status
        if submission is not None:
            self.state["submission"] = submission
        self.save()

    def finish(self, status: str) -> None:
        delivery = self.state["delivery"]
        for file in delivery["files"]:
            if file["status"] == "waiting":
                file["status"] = "skipped"
        if delivery["files"]:
            update_delivery_status(delivery)
        elif delivery["status"] == "pending":
            delivery["status"] = "skipped"
        freeze_artifacts(self.state, self.conversation.artifact_ids() if self.conversation else set())
        self.state["finished_at"] = datetime.now(timezone.utc).isoformat()
        self.finish_task(status)


def freeze_artifacts(state: dict, artifact_ids: set[str]) -> None:
    if "artifact_ids" not in state:
        state["artifact_ids"] = sorted(artifact_ids - set(state.pop("existing_artifact_ids", [])))


def update_delivery_status(delivery: dict) -> None:
    statuses = {item["status"] for item in delivery["files"]}
    if statuses & {"waiting", "pending", "published"}:
        delivery["status"] = "pending"
    else:
        delivery["status"] = statuses.pop() if len(statuses) == 1 else "partial"


def record_download(conversation: Conversation, artifact_id: str, destination: Path) -> None:
    for state in conversation.runs():
        delivery = state.get("delivery", {})
        for file in delivery.get("files", []):
            if file.get("artifact_id") == artifact_id:
                if file["status"] != "delivered":
                    file.update(status="delivered", exported_to=str(destination))
                    file.pop("error", None)
                    update_delivery_status(delivery)
                    conversation.save_attempt(state)
                return


def record_release(conversation: Conversation, server: str, sandbox_id: str) -> None:
    conversation.remove_docker_session(server, sandbox_id)
    for state in conversation.runs():
        cleanup = state.get("cleanup", {})
        if (cleanup.get("backend"), cleanup.get("server"), cleanup.get("sandbox_id")) == ("docker", server, sandbox_id):
            cleanup["status"] = "released"
            cleanup.pop("error", None)
            conversation.save_attempt(state)
            return


def attempt_details(conversation: Conversation, run_id: str | None = None) -> dict | None:
    state = conversation.last_attempt() if run_id is None else conversation.run(run_id)
    if state is not None:
        if "artifact_ids" not in state:
            freeze_artifacts(state, conversation.artifact_ids())
        state.setdefault("delivery", {"status": "unknown", "files": []})
        state.setdefault("cleanup", {"status": "unknown"})
    return state


def run_summaries(conversation: Conversation) -> list[dict]:
    return [{
        "run_id": state["run_id"], "started_at": state.get("started_at"), "finished_at": state.get("finished_at"),
        "task_preview": state["task"].partition("\n")[0][:120],
        "status": state["status"], "delivery_status": state.get("delivery", {}).get("status", "unknown"),
        "cleanup_status": state.get("cleanup", {}).get("status", "unknown"), "workspace": state.get("workspace"),
    } for state in conversation.runs()]


def resume_task(conversation: Conversation, *, retry_unknown: bool) -> dict:
    state = attempt_details(conversation)
    if state and state.get("mode") == "internal":
        raise ConversationError("请使用 --show-job 查看内置任务，或重新提交任务")
    if state and state["status"] == "Submitted":
        raise ConversationError("上次任务已提交。可用 --last-attempt 查看产物交付和沙箱清理结果")
    if not state:
        raise ConversationError("该对话没有可续跑的失败或中断任务")
    last_tool = state.get("last_tool")
    if (last_tool and not last_tool.get("job_id") and not retry_unknown
            and (last_tool["state"] == "started" or last_tool.get("sandbox_state") == "unknown")):
        raise ConversationError(f"上次工具 {last_tool['name']} 的结果未知。如确认允许重试，请使用 --resume --retry-unknown")
    return state
