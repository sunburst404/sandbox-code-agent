import json

from .artifacts import download_artifact
from .conversation import ConversationError
from .run_state import attempt_details, record_download, record_release, run_summaries


def manage(args, conversation, input_dir, output_dir):
    """处理查询、导出和清理命令，返回是否已完成本次请求。"""
    sandbox_url = args.sandbox_url
    if args.show_conversation:
        print(json.dumps({"conversation_id": conversation.id, "input_dir": input_dir, "output_dir": output_dir,
                          "docker_session_id": conversation.docker_session(sandbox_url),
                          "internal_session_id": conversation.docker_session("internal:" + sandbox_url),
                          "last_attempt": attempt_details(conversation)},
                         ensure_ascii=False, indent=2))
        return True
    if args.list_runs:
        print(json.dumps(run_summaries(conversation), ensure_ascii=False, indent=2))
        return True
    if args.show_run is not None:
        state = attempt_details(conversation, args.show_run)
        if state is None:
            raise ConversationError(f"该对话没有此运行记录：{args.show_run}")
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return True
    if args.release_workspace or args.retry_cleanup:
        if args.release_workspace:
            sandbox_id = conversation.docker_session(sandbox_url)
            if not sandbox_id:
                print("该对话没有匹配的工作区")
                return True
        else:
            record = (conversation.last_attempt() or {}).get("cleanup") or {}
            sandbox_id = record.get("sandbox_id")
            if (record.get("backend") != "docker" or not sandbox_id
                    or record.get("status") not in {"pending", "failed", "unknown"}):
                print("最近一次运行没有可重试的沙箱清理")
                return True
            if record["server"] != sandbox_url:
                raise ConversationError(f"该沙箱绑定到 {record['server']}，请通过 --sandbox-url 指定该地址")
        from sandbox_client.docker import SandboxEnvironment

        SandboxEnvironment(sandbox_url, sandbox_id).release()
        record_release(conversation, sandbox_url, sandbox_id)
        print(f"沙箱已请求释放：{sandbox_id}")
        return True
    if args.list_artifacts:
        recorded = conversation.local_artifacts()
        for item in recorded:
            print(f"{item['artifact_id']}\t{item['filename']}\t{item['size_bytes']}\t{item['created_at']}")
    if args.download_artifact:
        destination = download_artifact(conversation, args.download_artifact, output_dir)
        record_download(conversation, args.download_artifact, destination)
        print(f"报告已保存：{destination}")
    if args.last_attempt:
        print(json.dumps(attempt_details(conversation), ensure_ascii=False, indent=2))
    return not (args.task or args.resume)
