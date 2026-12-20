"""Trusted model boundary. A container may send text messages, never provider options."""
from sandbox_common.settings import load_settings


def tool(name, description, properties, *required):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False}}}


TOOLS = [
    tool("bash", "Run a shell command in the workspace.", {"command": {"type": "string"}}, "command"),
    tool("install", "Install missing PyPI wheels offline for this workspace. Use names or name==version.",
         {"packages": {"type": "array", "items": {"type": "string"}, "minItems": 1}}, "packages"),
    tool("web_search", "Search the public web through Token Plan. Never send private data.",
         {"query": {"type": "string"}}, "query"),
    tool("web_fetch", "Extract a public web page through Token Plan. Never send credentials or private URLs.",
         {"url": {"type": "string"}, "goal": {"type": "string", "description": "Public fact to extract"}}, "url"),
    tool("mcp_list", "Discover authorized host MCP tools and their JSON input schemas. Optionally filter by server.",
         {"server": {"type": "string"}}),
    tool("mcp_call", "Invoke a discovered MCP tool using its exact server, tool name and input schema.",
         {"server": {"type": "string"}, "tool": {"type": "string"},
          "arguments": {"type": "object", "additionalProperties": True}}, "server", "tool", "arguments"),
    tool("submit", "Finish with an answer and optional filenames under /workspace/output.",
         {"answer": {"type": "string"}, "artifacts": {"type": "array", "items": {"type": "string"}}}, "answer"),
]


def wire_message(msg):
    role = msg["role"]
    if role not in ("system", "user", "assistant", "tool") or not isinstance(msg.get("content"), (str, type(None))):
        raise ValueError("模型消息格式错误")
    result = {"role": role, "content": msg.get("content") or ""}
    if role == "tool":
        result["tool_call_id"] = str(msg["tool_call_id"])
    if role == "assistant" and msg.get("tool_calls"):
        result["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
            "name": c["function"]["name"], "arguments": c["function"]["arguments"]}}
            for c in msg["tool_calls"]]
    return result


class ModelProvider:
    def __init__(self, path):
        self.settings = load_settings(path)
        if not self.settings.model:
            raise ValueError("内置 Agent 需要在模型配置中指定 model")

    def complete(self, messages, remaining):
        import litellm
        cfg = self.settings
        response = litellm.completion(model=cfg.model, api_key=cfg.api_key, api_base=cfg.base_url,
                                      messages=[wire_message(m) for m in messages], tools=TOOLS,
                                      timeout=min(cfg.model_timeout_seconds, remaining), num_retries=0, drop_params=True)
        return wire_message(response.choices[0].message.model_dump())
