"""Turn LangGraph `updates` stream chunks into simple, UI-friendly events.

Shared by the supervisor stream (agent.stream_turn), the sub-agent delegate
tools (subagents.py), the Streamlit UI and the headless runner, so all four
agree on one event shape:

    {"type": "tool",  "role": str, "name": str, "args": dict, "result": str}
    {"type": "todos", "todos": list[dict]}
    {"type": "reply", "text": str}
"""

from __future__ import annotations

from collections.abc import Iterator

from langchain_core.messages import AIMessage, ToolMessage


def extract_text(content) -> str:
    """Return only the visible text from a message's content payload.

    With extended thinking enabled, content is a list of blocks like
    [{"type": "thinking", ...}, {"type": "text", "text": "..."}].
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts)
    return str(content) if content else ""


def _node_updates(chunk: dict) -> Iterator[dict]:
    """Yield each state update dict in an `updates` chunk.

    Middleware nodes may report None, and tools returning Commands (e.g.
    write_todos) may report a list of updates for a single node.
    """
    for update in chunk.values():
        for u in update if isinstance(update, list) else [update]:
            if isinstance(u, dict):
                yield u


class EventParser:
    """Stateful parser: pairs each ToolMessage with the AIMessage tool call
    that requested it, so tool events carry the call's name and args."""

    def __init__(self, role: str):
        self.role = role
        self._pending: dict[str, dict] = {}

    def parse(self, chunk: dict) -> Iterator[dict]:
        for update in _node_updates(chunk):
            if "todos" in update:
                yield {"type": "todos", "todos": update["todos"]}
            for m in update.get("messages", []) or []:
                if isinstance(m, AIMessage):
                    for call in m.tool_calls or []:
                        self._pending[call["id"]] = {
                            "name": call["name"],
                            "args": call.get("args") or {},
                        }
                    text = extract_text(m.content)
                    if text:
                        yield {"type": "reply", "text": text}
                elif isinstance(m, ToolMessage):
                    meta = self._pending.pop(m.tool_call_id, {"name": "tool", "args": {}})
                    yield {
                        "type": "tool",
                        "role": self.role,
                        "name": meta["name"],
                        "args": meta["args"],
                        "result": extract_text(m.content),
                    }
