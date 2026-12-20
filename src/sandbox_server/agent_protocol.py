"""Validate HTTP requests from one internal Agent process."""
import json

FRAME_LIMIT = 2 * 1024**2
CAPABILITIES = ("web_search", "web_fetch", "install", "mcp_list", "mcp_call")
EVENTS = {"工具执行开始": "tool.started", "工具执行结果": "tool.completed"}


def require(valid):
    if not valid:
        raise ValueError("内置 Agent 协议错误")


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(path, body):
    require(len(body) <= FRAME_LIMIT)
    try:
        packet = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
        fields = {"/task": set(), "/llm/chat": {"messages"}, "/event": {"name", "data"},
                  "/capability": {"tool_call_id"}, "/install/finish": {"tool_call_id", "error"},
                  "/result": {"result"}}
        require(isinstance(packet, dict) and packet.keys() == fields[path])
        json.dumps(packet, ensure_ascii=False, allow_nan=False).encode()
        return packet
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("内置 Agent 消息格式错误") from None


class Exchange:
    """Only accept the expected history plus observations for the last model reply."""
    def __init__(self, task):
        self.initial = [*task["history"], {"role": "user", "content": task["task"]}]
        self.history = []
        self.pending = []
        self.active = False
        self.response = None
        self.observations = []
        self.submission = None
        self.round = 0

    def request(self, messages):
        require(isinstance(messages, list) and messages and not self.pending and self.submission is None)
        if not self.history:
            system = messages[0]
            require(isinstance(system, dict) and system.keys() == {"role", "content"}
                    and system["role"] == "system" and isinstance(system["content"], str)
                    and messages[1:] == self.initial)
        else:
            n = len(self.history)
            require(messages[:n] == self.history and len(messages) == n + len(self.observations))
            for msg, (key, response) in zip(messages[n:], self.observations):
                require(isinstance(msg, dict) and isinstance(msg.get("content"), str))
                expected = {"role": "tool", "tool_call_id": key} if key else {"role": "user"}
                require(msg == {**expected, "content": msg["content"]})
                if response is not None:
                    require(msg["content"] == json.dumps(response, ensure_ascii=False))
            self.observations.clear()
        self.history = messages.copy()
        self.round += 1

    def reply(self, message):
        require(message["role"] == "assistant")
        calls = message.get("tool_calls", [])
        if not calls:
            # GatewayModel retries a text-only answer with this format reminder.
            self.observations.append((None, None))
            return
        self.history.append(message)
        ids = set()
        for call in calls:
            tool, key = call["function"]["name"], call["id"]
            require(tool in ("bash", "submit", *CAPABILITIES) and isinstance(key, str) and key.strip() and key not in ids
                    and isinstance(call["function"]["arguments"], str))
            ids.add(key)
            self.pending.append((tool, key, call["function"]["arguments"]))

    def capability(self, key):
        # The container references a call. Only the original model arguments are used.
        require(self.active and self.response is None)
        tool, expected, raw = self.pending[0]
        require(key == expected and tool in CAPABILITIES)
        args = json.loads(raw, object_pairs_hook=unique_object)
        require(isinstance(args, dict))
        return tool, args

    def event(self, name, data):
        require(isinstance(name, str) and isinstance(data, dict) and type(data.get("round")) is int)
        require(name in EVENTS and self.pending and data["round"] == self.round and self.submission is None)
        tool, key, arguments = self.pending[0]
        base = {"round": self.round, "tool": tool, "tool_call_id": key}
        if name == "工具执行开始":
            require(not self.active and data == base)
            self.active = True
        else:
            require(self.active and data.keys() == base.keys() | {"duration_ms", "status", "exit_code"}
                    and all(data[k] == v for k, v in base.items()))
            code, status = data["exit_code"], data["status"]
            require(type(data["duration_ms"]) is int and data["duration_ms"] >= 0 and type(code) is int)
            if tool in CAPABILITIES and status != "rejected":
                require(self.response is not None and code == self.response["returncode"])
            require((tool == "submit" and status == "submitted" and code == 0)
                    or (status == "rejected" and code == 1 and self.response is None)
                    or (tool in CAPABILITIES and self.response is not None
                        and status == ("succeeded" if code == 0 else "failed"))
                    or (tool == "bash" and ((status == "timed_out" and code == -1)
                        or status == ("succeeded" if code == 0 else "failed"))))
            self.active = False
            self.pending.pop(0)
            self.observations.append((key, self.response))
            self.response = None
            if status == "submitted":
                args = json.loads(arguments, object_pairs_hook=unique_object)
                require(isinstance(args, dict) and isinstance(args.get("answer"), str))
                self.submission = {"answer": args["answer"], "artifacts": args.get("artifacts", [])}
        return EVENTS[name], {k: v for k, v in data.items() if k != "tool_call_id"}

    def result(self, result):
        require(isinstance(result, dict) and self.round and not self.active)
        if self.submission is not None:
            require(result == self.submission)
        else:
            require(not self.pending and result.keys() == {"exit_status", "submission", "reason", "value", "limit"}
                    and (result["exit_status"], result["reason"]) in (("LimitsExceeded", "step_limit"),
                                                                    ("RepeatedFormatError", "format_error_limit"))
                    and result["submission"] == ""
                    and all(type(result[k]) is int for k in ("value", "limit"))
                    and 0 < result["value"] == result["limit"] <= self.round)
        return result
