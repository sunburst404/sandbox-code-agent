from functools import partial
from pathlib import Path

from .artifacts import publish_local
from .utils.progress import RunProgress
from .workspace import Workspace
from sandbox_common.contract import OUTPUT_DIR, REPORT_PATH, input_path


def create_workspace(args, checkpoint, conversation, input_files, progress, trace, client):
    from sandbox_client.docker import SandboxEnvironment

    server = args.sandbox_url
    session_id = conversation.docker_session(server, create=True) if conversation else args.session_id
    sandbox = SandboxEnvironment(server, session_id, trace=trace, client=client)
    return Workspace(sandbox, checkpoint, conversation, input_files, server=server,
                     auto_report=args.output is not None, progress=progress, trace=trace)


def build_agent(runtime, input_files, input_dir, output_dir):
    """组装本轮可用工具。创建工作区对象时不会连接容器。"""
    args, settings = runtime.args, runtime.settings
    checkpoint, conversation, trace = runtime.checkpoint, runtime.conversation, runtime.trace
    progress = RunProgress(enabled=not args.no_progress, trace=trace)
    model_name = args.model
    workspace = sandbox = None
    use_config_credentials = settings.model and model_name and settings.model.split("/", 1)[0] == model_name.split("/", 1)[0]
    import yaml
    from sandbox_agent import package_dir
    from sandbox_agent.agent import DefaultAgent
    from sandbox_agent.local import LocalEnvironment
    from sandbox_agent.file_tools import FileTools, LIST_INPUTS, PUBLISH_FILE, READ_INPUT, RESTORE_ARTIFACT, UPLOAD_INPUT
    from sandbox_agent.models.litellm_model import LitellmModel

    config = yaml.safe_load((package_dir / "default.yaml").read_text(encoding="utf-8"))
    config["agent"]["step_limit"] = args.step_limit
    config["model"].setdefault("model_kwargs", {}).update(timeout=settings.model_timeout_seconds, num_retries=0)
    delegation_client = None
    if (settings.allow_delegation and runtime.capabilities.get("internal_agent")
            and conversation and output_dir and args.output is None):
        from sandbox_client.jobs import JobClient
        delegation_client = JobClient(args.sandbox_url)
    available_artifacts = []
    if args.allow_local_shell:
        environment = LocalEnvironment(cwd=str(Path(args.cwd or ".").resolve()), **config.get("environment", {}))
    else:
        workspace = create_workspace(args, checkpoint, conversation, input_files, progress, trace, runtime.docker_client)
        publisher = partial(publish_local, workspace.sandbox, conversation)
        sandbox = workspace.sandbox

    model = LitellmModel(
        model_name=model_name, trace=trace,
        api_key=settings.api_key if use_config_credentials else None,
        base_url=settings.base_url if use_config_credentials else None,
        **config.get("model", {}),
    )
    if sandbox is not None:
        if conversation is not None:
            available_artifacts = [{"artifact_id": item["artifact_id"], "filename": item["filename"]}
                                   for item in conversation.local_artifacts()[-20:]]
            if available_artifacts or delegation_client:
                model.tools.append(RESTORE_ARTIFACT)
        automatic_report = Path(REPORT_PATH).name if args.output is not None else None
        environment = FileTools(sandbox, conversation, input_dir, output_dir, publisher=partial(checkpoint.publish, publisher),
                                automatic_report=automatic_report,
                                restore_enabled=bool(available_artifacts or delegation_client),
                                input_files=input_files, input_limit=runtime.input_limit, ensure_workspace=workspace.ensure_ready)
        if input_files or input_dir:
            model.tools.append(READ_INPUT)
        if input_dir:
            model.tools.extend([LIST_INPUTS, UPLOAD_INPUT])
        if output_dir:
            model.tools.append(PUBLISH_FILE)
        if delegation_client:
            from sandbox_agent.delegation import DELEGATE_JOB, DelegateJob

            environment.delegate = DelegateJob(delegation_client, checkpoint, environment, input_files,
                                               wait_seconds=settings.delegation_wait_seconds, progress=progress)
            model.tools.append(DELEGATE_JOB)
    agent = DefaultAgent(model, environment, on_action=checkpoint.observe if conversation else None,
                         on_progress=progress, **config["agent"])
    return agent, workspace, {
        "output_dir_path": OUTPUT_DIR,
        "capabilities": runtime.capabilities,
        "available_artifacts": available_artifacts,
        "delegation_enabled": delegation_client is not None,
        "has_input_dir": bool(input_dir),
        "has_output_dir": bool(output_dir),
        "input_files": {name: input_path(name) for name in input_files},
        "report_path": REPORT_PATH if args.output is not None else None,
    }
