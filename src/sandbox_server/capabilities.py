"""Host-only providers. Each gateway belongs to one job and its Docker workspace."""
import json
import logging
import subprocess
import time
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from .files import SandboxFileError


class Provider(Protocol):
    """Interface shared by package, web and MCP adapters."""
    def execute(self, tool: str, args: dict, deadline: float) -> str | dict | list: ...


class CapabilityError(Exception):
    """Only fixed public error codes cross the container boundary."""


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def read_http(client, method, url, deadline, limit, **kwargs):
    with client.stream(method, url, timeout=remaining(deadline), **kwargs) as response:
        response.raise_for_status()
        data = bytearray()
        for block in response.iter_bytes(65536):
            remaining(deadline)
            if len(data) + len(block) > limit:
                raise CapabilityError("SIZE_LIMIT")
            data.extend(block)
        return bytes(data)


def extract_page(response, url, deadline):
    """Consume the actual extractor evidence, ignoring reasoning and generated summaries."""
    response.raise_for_status()
    size = 0
    for line in response.iter_lines():
        remaining(deadline)
        size += len(line)
        if size > 4 * 1024**2:
            raise CapabilityError("SIZE_LIMIT")
        if not line.startswith("data:") or not line[5:].strip().startswith("{"):
            continue
        event = json.loads(line[5:])
        item = event.get("item", {})
        if (event.get("type") == "response.output_item.done" and item.get("type") == "web_extractor_call"
                and item.get("status") == "completed" and url in item.get("urls", [])):
            evidence = item.get("output")
            if isinstance(evidence, str) and evidence.strip():
                return url + "\n" + evidence[:12000]
    raise CapabilityError("URL_NOT_FETCHED")


class WebProvider:
    def __init__(self, settings):
        self.settings = settings

    def execute(self, tool, args, deadline):
        fetch = tool == "web_fetch"
        field = "url" if fetch else "query"
        value = args.get(field)
        allowed = {"url", "goal"} if fetch else {"query"}
        goal = args.get("goal", "标题和主要内容")
        if (args.keys() - allowed or not isinstance(value, str) or not value.strip() or len(value) > 2048
                or not isinstance(goal, str) or len(goal) > 512):
            raise CapabilityError("INVALID_ARGUMENTS")
        tools = [{"type": "web_search"}]
        if fetch:
            url = urlsplit(value)
            if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
                raise CapabilityError("INVALID_ARGUMENTS")
            tools.append({"type": "web_extractor"})
        cfg = self.settings
        base = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        if (cfg.base_url or "").rstrip("/") != base or not cfg.api_key:
            raise CapabilityError("TOKEN_PLAN_CONFIG_REQUIRED")
        endpoint = base + "/responses"
        headers = {"Authorization": "Bearer " + cfg.api_key}
        body = {"model": cfg.model.removeprefix("openai/"), "enable_thinking": True, "tools": tools}
        with httpx.Client() as client:
            if fetch:
                body.update(stream=True, input=f"请实际使用网页抓取工具访问 {value} ，仅返回{goal}和来源链接。")
                with client.stream("POST", endpoint, headers=headers, json=body, timeout=remaining(deadline)) as response:
                    return extract_page(response, value, deadline)
            body["input"] = f"请实际联网搜索以下问题，提供简明结果及来源链接，限 300 字。\n{value}"
            reply = json.loads(read_http(client, "POST", endpoint, deadline, 4 * 1024**2,
                                         headers=headers, json=body))
        if reply.get("status") != "completed" or not any(
            item["type"] == "web_search_call" and item.get("status") == "completed" for item in reply["output"]
        ):
            raise CapabilityError("WEB_TOOL_NOT_USED")
        text = "\n".join(part["text"] for item in reply["output"] if item["type"] == "message"
                         for part in item["content"] if part["type"] == "output_text")
        if not text.strip():
            raise CapabilityError("EMPTY_RESULT")
        return text[:12000]


class CapabilityGateway:
    def __init__(self, config, model, sandbox):
        from .packages import PackageProvider
        from .mcp_provider import MCPProvider
        mcp = MCPProvider(config.mcp)
        self.model = model
        web = WebProvider(model.settings)
        packages = PackageProvider(config.packages, sandbox)
        self.providers: dict[str, Provider] = {"install": packages, "web_search": web, "web_fetch": web,
                                               "mcp_list": mcp, "mcp_call": mcp}
        self.policies = {packages: config.packages, web: config.web, mcp: config.mcp}
        self.used = {provider: 0 for provider in self.policies}

    def enabled_tools(self):
        return [name for name, provider in self.providers.items() if self.policies[provider].enabled]

    def complete(self, messages, remaining_seconds):
        return self.model.complete(messages, remaining_seconds)

    def execute(self, tool, arguments, deadline):
        provider = self.providers[tool]
        cfg = self.policies[provider]
        try:
            if not cfg.enabled:
                raise CapabilityError("DISABLED")
            if self.used[provider] >= cfg.max_calls:
                raise CapabilityError("QUOTA_EXCEEDED")
            self.used[provider] += 1
            end = min(deadline, time.monotonic() + cfg.timeout)
            remaining(end)
            result = provider.execute(tool, arguments, end)
            remaining(end)
            if tool == "install":
                return {"install": result}
            return {"returncode": 0, "output": result}
        except CapabilityError as exc:
            code = str(exc)
        except (TimeoutError, httpx.TimeoutException, subprocess.TimeoutExpired):
            code = "TIMEOUT"
        except SandboxFileError:
            code = "WORKSPACE_LIMIT"
        except httpx.HTTPStatusError as exc:
            code = f"HTTP_{exc.response.status_code}"
        except httpx.RequestError:
            code = "NETWORK_ERROR"
        except Exception as exc:
            logging.getLogger(__name__).warning("网关工具 %s 失败（%s）", tool, type(exc).__name__)
            code = "PROVIDER_ERROR"
        output = "Do not retry this capability in this job." if code in ("DISABLED", "QUOTA_EXCEEDED") else ""
        return {"returncode": 1, "output": output, "error": code}
