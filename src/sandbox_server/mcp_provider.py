"""Host-side adapter for trusted local MCP servers. Credentials stay in the host configuration."""
import asyncio
import json
import os
import sys

from .capabilities import CapabilityError, remaining


async def allowed_tools(client, allowed):
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor)
        for entry in page.tools:
            if entry.name in allowed:
                yield entry
        cursor = page.nextCursor
        if not cursor:
            return


async def invoke(client, entry, arguments):
    from jsonschema import Draft202012Validator
    from referencing import Registry

    # Only local schema references are allowed.
    if not Draft202012Validator(entry.inputSchema, registry=Registry()).is_valid(arguments):
        return CapabilityError("INVALID_ARGUMENTS")
    reply = await client.call_tool(entry.name, arguments)
    if reply.isError:
        return CapabilityError("MCP_TOOL_FAILED")
    if reply.structuredContent is not None:
        return reply.structuredContent
    text = [part.text for part in reply.content if part.type == "text"]
    return "\n".join(text) if text else CapabilityError("MCP_NO_TEXT")



class MCPProvider:
    def __init__(self, config):
        self.config = config

    def execute(self, tool, args, deadline):
        listing = tool == "mcp_list"
        if listing:
            if args.keys() - {"server"}:
                raise CapabilityError("INVALID_ARGUMENTS")
        elif (set(args) != {"server", "tool", "arguments"} or not isinstance(args["tool"], str)
              or not isinstance(args["arguments"], dict)):
            raise CapabilityError("INVALID_ARGUMENTS")
        servers = self.config.servers
        if "server" in args:
            name = args["server"]
            if not isinstance(name, str) or name not in servers:
                raise CapabilityError("MCP_SERVER_DENIED")
            servers = {name: servers[name]}
            if not listing and args["tool"] not in servers[name].allowed_tools:
                raise CapabilityError("MCP_TOOL_DENIED")
        try:
            result = asyncio.run(asyncio.wait_for(self.run(servers, args), timeout=remaining(deadline)))
        except asyncio.TimeoutError:
            raise TimeoutError from None
        except Exception:
            raise CapabilityError("MCP_SERVER_ERROR") from None
        if isinstance(result, CapabilityError):
            raise result
        if len(json.dumps(result, ensure_ascii=False).encode()) > self.config.max_result_bytes:
            raise CapabilityError("MCP_RESULT_TOO_LARGE")
        return result

    async def run(self, servers, args):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        catalog = []
        for name, config in servers.items():
            params = StdioServerParameters(command=config.command or sys.executable, args=config.args,
                                           env={key: os.environ[key] for key in config.pass_env})
            with open(os.devnull, "w") as log:
                async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as client:
                    await client.initialize()
                    async for entry in allowed_tools(client, config.allowed_tools):
                        if "tool" not in args:
                            catalog.append(dict(server=name, tool=entry.name, description=entry.description,
                                                inputSchema=entry.inputSchema))
                        elif entry.name == args["tool"]:
                            return await invoke(client, entry, args["arguments"])
        return catalog if "tool" not in args else CapabilityError("MCP_TOOL_UNAVAILABLE")
