"""Streamlit chat UI for the GRC Automation Agent."""

from __future__ import annotations

import json
import uuid

import streamlit as st
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent import build_agent, runtime_info
from documents import extract_text

MAX_UPLOAD_CHARS = 60_000  # guard against blowing the context window

st.set_page_config(
    page_title="GRC Automation Agent",
    page_icon="📋",
    layout="wide",
)


# Code-block language hint per tool so st.code renders nicely.
TOOL_RESULT_LANG = {
    "read_github_file": "markdown",
    "get_file_section": "markdown",
    "list_repo_files": "text",
    "list_github_files": "text",
    "search_repo_content": "text",
    "update_github_file": "text",
}


def _init_state() -> None:
    if "thread_id" not in st.session_state:
        st.session_state.thread_id = str(uuid.uuid4())
    if "display_messages" not in st.session_state:
        st.session_state.display_messages = []
    if "uploaded_docs" not in st.session_state:
        st.session_state.uploaded_docs = {}  # filename -> extracted text
    if "pending_doc_context" not in st.session_state:
        st.session_state.pending_doc_context = {}  # not yet attached to a turn
    if "processed_upload_ids" not in st.session_state:
        st.session_state.processed_upload_ids = set()
    if "uploader_key" not in st.session_state:
        st.session_state.uploader_key = 0


def _sidebar() -> None:
    info = runtime_info()
    with st.sidebar:
        st.header("GRC Automation Agent")
        st.markdown(
            f"""
- **Repo:** `{info['repo']}`
- **Branch:** `{info['branch']}`
- **Model:** `{info['model']}` (Anthropic API)
- **Effort:** `{info['effort']}` · **Max tokens:** `{info['max_tokens']}`
- **Prompt cache:** `{info['cache_ttl']}` TTL
- **Session:** `{st.session_state.thread_id[:8]}`
"""
        )
        st.divider()
        st.caption(
            "Commits are written directly to the branch above. "
            "Every commit message is auto-tagged with NIST 800-53 CM-3, "
            "CA-7, and AI RMF MANAGE 2.4."
        )
        if st.button("New session", use_container_width=True):
            st.session_state.thread_id = str(uuid.uuid4())
            st.session_state.display_messages = []
            st.session_state.uploaded_docs = {}
            st.session_state.pending_doc_context = {}
            st.session_state.processed_upload_ids = set()
            st.session_state.uploader_key += 1
            st.rerun()

        st.divider()
        st.subheader("Try")
        examples = [
            "What files are in this repository?",
            "Give me the repo file tree.",
            "What compliance frameworks or artifacts does this repo track?",
            "What items are currently open or not yet implemented?",
            "Search the repo for mentions of a specific risk or control ID.",
        ]
        for ex in examples:
            if st.button(ex, key=f"ex-{ex}", use_container_width=True):
                st.session_state._queued_input = ex
                st.rerun()

        st.divider()
        _document_uploader()


def _document_uploader() -> None:
    st.subheader("Import documents")
    st.caption(
        "Upload a policy, assessment, or reference doc. Its text is attached "
        "to your next message so the agent can use it to update the repo."
    )
    uploads = st.file_uploader(
        "Upload files",
        type=["pdf", "md", "markdown", "txt", "csv", "json", "yaml", "yml"],
        accept_multiple_files=True,
        key=f"uploader-{st.session_state.uploader_key}",
        label_visibility="collapsed",
    )
    for f in uploads or []:
        if f.file_id in st.session_state.processed_upload_ids:
            continue
        text = extract_text(f.name, f.getvalue())
        if text.startswith("ERROR"):
            st.error(f"`{f.name}`: {text}")
        else:
            if len(text) > MAX_UPLOAD_CHARS:
                text = text[:MAX_UPLOAD_CHARS] + "\n\n[...truncated...]"
            st.session_state.uploaded_docs[f.name] = text
            st.session_state.pending_doc_context[f.name] = text
        st.session_state.processed_upload_ids.add(f.file_id)

    if st.session_state.uploaded_docs:
        for name in st.session_state.uploaded_docs:
            pending = name in st.session_state.pending_doc_context
            status = "queued for next message" if pending else "already sent"
            st.caption(f"📄 `{name}` — {status}")
        if st.button("Clear uploaded files", use_container_width=True):
            st.session_state.uploaded_docs = {}
            st.session_state.pending_doc_context = {}
            st.session_state.processed_upload_ids = set()
            st.session_state.uploader_key += 1
            st.rerun()


def _extract_text(content) -> str:
    """Return only the visible text from an AIMessage.content payload.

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


def _args_preview(args: dict) -> str:
    parts = []
    for k, v in args.items():
        s = str(v).replace("\n", " ")
        if len(s) > 40:
            s = s[:37] + "..."
        parts.append(f"{k}={s!r}")
    return ", ".join(parts)


def _format_args(args: dict) -> str:
    try:
        return json.dumps(args, indent=2, default=str)
    except Exception:
        return str(args)


def _render_tool_result(container, name: str, args: dict, result: str) -> None:
    """Render a completed tool call as a collapsed breadcrumb.

    The raw tool output and call args are tucked inside an expander so the
    model's reply is the primary thing the user sees. Click the expander
    label to view the raw output for verification.
    """
    label = f"↳ called `{name}({_args_preview(args)})`"
    with container.expander(label, expanded=False):
        st.code(result, language=TOOL_RESULT_LANG.get(name, "text"))
        st.caption("Call args:")
        st.code(_format_args(args), language="json")


def _render_history() -> None:
    for msg in st.session_state.display_messages:
        with st.chat_message(msg["role"]):
            if msg["role"] == "assistant":
                for call in msg.get("tool_calls", []):
                    _render_tool_result(
                        st,
                        call["name"],
                        call["args"],
                        call["result"],
                    )
            if msg.get("content"):
                st.markdown(msg["content"])
            attached = msg.get("attached_docs")
            if attached:
                st.caption("📎 attached: " + ", ".join(f"`{n}`" for n in attached))


def _build_message_content(user_input: str) -> str:
    """Prepend any queued uploaded-document text as context blocks."""
    docs = st.session_state.pending_doc_context
    if not docs:
        return user_input
    blocks = [
        f'<uploaded_document filename="{name}">\n{text}\n</uploaded_document>'
        for name, text in docs.items()
    ]
    st.session_state.pending_doc_context = {}
    return "\n\n".join(blocks) + "\n\n" + user_input


def _run_turn(user_input: str) -> None:
    attached = list(st.session_state.pending_doc_context.keys())
    message_content = _build_message_content(user_input)
    st.session_state.display_messages.append(
        {"role": "user", "content": user_input, "attached_docs": attached}
    )
    with st.chat_message("user"):
        st.markdown(user_input)
        if attached:
            st.caption("📎 attached: " + ", ".join(f"`{n}`" for n in attached))

    agent = build_agent()
    config = {"configurable": {"thread_id": st.session_state.thread_id}}

    assistant_record = {"role": "assistant", "content": "", "tool_calls": []}
    pending_calls: dict[str, dict] = {}

    with st.chat_message("assistant"):
        live_container = st.container()
        try:
            for chunk in agent.stream(
                {"messages": [HumanMessage(content=message_content)]},
                config=config,
                stream_mode="updates",
            ):
                for node_name, node_state in chunk.items():
                    for m in node_state.get("messages", []):
                        if isinstance(m, AIMessage):
                            for call in getattr(m, "tool_calls", []) or []:
                                args = call.get("args", {}) or {}
                                pending_calls[call["id"]] = {
                                    "name": call["name"],
                                    "args": args,
                                }
                            text = _extract_text(m.content)
                            if text:
                                assistant_record["content"] = text
                        elif isinstance(m, ToolMessage):
                            call_id = getattr(m, "tool_call_id", None)
                            meta = pending_calls.pop(call_id, None)
                            name = meta["name"] if meta else "tool"
                            args = meta["args"] if meta else {}
                            result = _extract_text(m.content) or (
                                m.content if isinstance(m.content, str) else str(m.content)
                            )
                            assistant_record["tool_calls"].append(
                                {
                                    "name": name,
                                    "args": args,
                                    "result": result,
                                }
                            )
                            _render_tool_result(live_container, name, args, result)
            if assistant_record["content"]:
                live_container.markdown(assistant_record["content"])
        except Exception as e:
            error_msg = f"⚠️ Agent error: `{type(e).__name__}: {e}`"
            live_container.error(error_msg)
            assistant_record["content"] = error_msg

    st.session_state.display_messages.append(assistant_record)


def main() -> None:
    _init_state()
    _sidebar()

    st.title("GRC Automation Agent")
    st.caption(
        "Natural-language commands that read and update the GRC markdown "
        "documentation in your GitHub repo."
    )

    _render_history()

    queued = st.session_state.pop("_queued_input", None)
    user_input = st.chat_input("Ask a question or describe a change…")
    if queued and not user_input:
        user_input = queued

    if user_input:
        _run_turn(user_input)


if __name__ == "__main__":
    main()
