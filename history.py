"""压缩发送给模型的旧对话轮次。"""

import json
import re


ARTIFACT_ID = re.compile(r'"artifact_id"\s*:\s*"([0-9a-f]{32})"')


def compact_history(messages: list[dict], budget: int, *, keep_turns: int = 2) -> list[dict]:
    """按字符估算历史体积，保留最近的完整轮次及其工具调用配对。"""
    wire = [{key: value for key, value in message.items() if key != "extra"} for message in messages]
    if budget == 0 or len(json.dumps(wire, ensure_ascii=False)) <= budget:
        return messages

    turns = []
    for index, message in enumerate(messages):
        content = message.get("content")
        if (message.get("role") == "user" and isinstance(content, str)
                and content.startswith("Complete this user task:")):
            turns.append(index)
    if len(turns) <= keep_turns:
        return messages

    end_of_old = turns[-keep_turns]
    notes = []
    remaining = max(256, budget // 3)
    for start, end in reversed(list(zip(turns[:-keep_turns], turns[1:]))):
        turn = messages[start:end]
        task = turn[0]["content"].partition("\n\n")[0].removeprefix("Complete this user task:").strip()
        answer = next((msg.get("content") for msg in reversed(turn)
                       if msg.get("role") == "assistant" and not msg.get("tool_calls") and msg.get("content")), "")
        artifact_ids = dict.fromkeys(key for msg in turn if msg.get("role") == "tool"
                                     for key in ARTIFACT_ID.findall(str(msg.get("extra", {}).get("raw_output")
                                                                       or msg.get("content", ""))))
        note = f"Task: {task[:160]}\nResult: {str(answer)[:320]}"
        if artifact_ids:
            note += "\nArtifacts: " + ", ".join(artifact_ids)
        if remaining <= 0:
            break
        notes.append(note[:remaining])
        remaining -= len(notes[-1]) + 2

    summary = "Summary of earlier conversation turns:\n\n" + "\n\n".join(reversed(notes))
    return [{"role": "user", "content": summary}, *messages[end_of_old:]]
