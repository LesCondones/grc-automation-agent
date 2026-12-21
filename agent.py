"""Supervisor agent wired to Anthropic Claude, sub-agents and GitHub tools.

The supervisor is a `langchain.agents.create_agent` loop with:
  - TodoListMiddleware — a `write_todos` planning tool whose state the UI
    renders as a live checklist;
  - AnthropicPromptCachingMiddleware — system prompt and tool schemas are
    cached server-side, so later turns read the prefix at ~10% cost;
  - ModelCallLimitMiddleware — a per-turn runaway guard.

Its tools are the three delegate_* sub-agents (subagents.py) and
open_pull_request. Every session writes to its own work branch, passed as
`configurable.work_branch`; see tools.py for the branching model.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from functools import lru_cache

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, TodoListMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.middleware.prompt_caching import (
    AnthropicPromptCachingMiddleware,
)
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from prompts import supervisor_prompt
from streaming import EventParser
from subagents import build_delegate_tools
from tools import open_pull_request

load_dotenv()

SUPERVISOR_MODEL_CALL_LIMIT = 40  # per user turn
RECURSION_LIMIT = 150  # graph steps per run, inherited by sub-agents


def _config() -> dict:
    return {
        "model": os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5"),
        "effort": os.getenv("ANTHROPIC_EFFORT", "high"),
        "max_tokens": int(os.getenv("ANTHROPIC_MAX_TOKENS", "16384")),
        "cache_ttl": os.getenv("ANTHROPIC_CACHE_TTL", "5m"),
        "repo": os.getenv("GITHUB_REPO", "LesCondones/helpdesk-ai-grc"),
        "branch": os.getenv("GITHUB_BRANCH", "main"),
    }


def _build_llm(cfg: dict) -> ChatAnthropic:
    """Construct ChatAnthropic with adaptive thinking + effort.

    Falls back to a vanilla constructor if this langchain-anthropic build
    doesn't yet accept the adaptive thinking / effort arguments.
    """
    base_kwargs: dict = {
        "model": cfg["model"],
        "max_tokens": cfg["max_tokens"],
        "api_key": os.getenv("ANTHROPIC_API_KEY"),
    }
    try:
        return ChatAnthropic(
            **base_kwargs,
            temperature=1,
            thinking={"type": "adaptive"},
            model_kwargs={"output_config": {"effort": cfg["effort"]}},
        )
    except TypeError as e:
        print(
            f"[AGENT] adaptive thinking/effort not accepted by this "
            f"langchain-anthropic build ({e}); falling back.",
            file=sys.stderr,
            flush=True,
        )
        return ChatAnthropic(**base_kwargs, temperature=0)


@lru_cache(maxsize=1)
def build_agent():
    """Compile and cache the supervisor agent (and its sub-agents)."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Add it to .env "
            "(get one at https://console.anthropic.com/)."
        )

    cfg = _config()
    print(
        f"[AGENT] building: model={cfg['model']} effort={cfg['effort']} "
        f"max_tokens={cfg['max_tokens']} cache_ttl={cfg['cache_ttl']} "
        f"repo={cfg['repo']} base={cfg['branch']}",
        file=sys.stderr,
        flush=True,
    )
    llm = _build_llm(cfg)
    caching = AnthropicPromptCachingMiddleware(
        ttl=cfg["cache_ttl"],
        unsupported_model_behavior="warn",
    )
    tools = [
        *build_delegate_tools(llm, cfg["repo"], cfg["branch"], [caching]),
        open_pull_request,
    ]
    agent = create_agent(
        model=llm,
        tools=tools,
        system_prompt=supervisor_prompt(repo=cfg["repo"], base=cfg["branch"]),
        middleware=[
            TodoListMiddleware(),
            caching,
            ModelCallLimitMiddleware(run_limit=SUPERVISOR_MODEL_CALL_LIMIT),
        ],
        checkpointer=MemorySaver(),
        name="supervisor",
    )
    print(
        "[AGENT] ready: supervisor tools = write_todos, "
        + ", ".join(t.name for t in tools),
        file=sys.stderr,
        flush=True,
    )
    return agent


def new_session() -> tuple[str, str]:
    """Return a fresh (thread_id, work_branch) pair for one session."""
    thread_id = str(uuid.uuid4())
    return thread_id, f"grc-agent/{thread_id[:8]}"


def stream_turn(content: str, *, thread_id: str, work_branch: str) -> Iterator[dict]:
    """Run one user turn and yield events (see streaming.py for the shapes).

    Supervisor events come from the `updates` channel; sub-agent tool calls
    arrive pre-parsed on the `custom` channel from the delegate tools.
    """
    config = {
        "configurable": {"thread_id": thread_id, "work_branch": work_branch},
        "recursion_limit": RECURSION_LIMIT,
    }
    parser = EventParser("supervisor")
    for mode, chunk in build_agent().stream(
        {"messages": [HumanMessage(content=content)]},
        config=config,
        stream_mode=["updates", "custom"],
    ):
        if mode == "custom":
            yield chunk
        else:
            yield from parser.parse(chunk)


def runtime_info() -> dict:
    """Return current config so the UI can display it."""
    return _config()
