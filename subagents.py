"""Specialist sub-agents, exposed to the supervisor as delegate tools.

Each sub-agent is its own `create_agent` loop with a role prompt and a
restricted toolset:

    researcher — READ_TOOLS
    editor     — READ_TOOLS + WRITE_TOOLS
    reviewer   — READ_TOOLS

Sub-agents are stateless: every delegation starts a fresh conversation from
the supervisor's self-contained task string, and only the sub-agent's final
message is returned. They inherit the parent run's config, so they read and
write the session's work branch. Their tool calls are forwarded to the
parent's `custom` stream channel so the UI can show them live.
"""

from __future__ import annotations

from collections.abc import Callable

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, tool
from langgraph.config import get_stream_writer

from prompts import editor_prompt, researcher_prompt, reviewer_prompt
from streaming import EventParser
from tools import READ_TOOLS, WRITE_TOOLS

# Per-delegation cap on model calls: a runaway sub-agent ends its task with
# whatever it has instead of burning the session's budget.
SUBAGENT_MODEL_CALL_LIMIT = 25


def _run(role: str, agent, task: str) -> str:
    writer = get_stream_writer()
    parser = EventParser(role)
    reply = ""
    for chunk in agent.stream(
        {"messages": [HumanMessage(content=task)]}, stream_mode="updates"
    ):
        for event in parser.parse(chunk):
            if event["type"] == "reply":
                reply = event["text"]
            elif event["type"] == "tool":
                writer(event)
    return reply or f"({role} finished without a report)"


def build_delegate_tools(
    llm: BaseChatModel,
    repo: str,
    base: str,
    middleware: list[AgentMiddleware],
) -> list[BaseTool]:
    """Build the three sub-agents and wrap each one as a supervisor tool."""

    def make(role: str, prompt: Callable[[str, str], str], tools: list[BaseTool]):
        return create_agent(
            model=llm,
            tools=tools,
            system_prompt=prompt(repo, base),
            middleware=[
                *middleware,
                ModelCallLimitMiddleware(run_limit=SUBAGENT_MODEL_CALL_LIMIT),
            ],
            checkpointer=False,  # stateless: never persist under the parent thread
            name=role,
        )

    researcher = make("researcher", researcher_prompt, READ_TOOLS)
    editor = make("editor", editor_prompt, READ_TOOLS + WRITE_TOOLS)
    reviewer = make("reviewer", reviewer_prompt, READ_TOOLS)

    @tool
    def delegate_research(task: str) -> str:
        """Hand a read-only research task to the Researcher sub-agent.

        It can map the repo, search, read files and sections, and answer
        analytical questions. It has no memory of this conversation, so the
        task must be self-contained: the question, any known paths/IDs, and
        what the report should include (e.g. "quote the exact current row").

        Returns the Researcher's report, citing `path:line` for every fact.
        """
        return _run("researcher", researcher, task)

    @tool
    def delegate_edit(task: str) -> str:
        """Hand an edit task to the Editor sub-agent, which commits it to
        this session's work branch (never the base branch).

        It has no memory of this conversation, so the task must be
        self-contained: target path(s), the exact change and intended new
        value, the commit message, and any source text it must insert.

        Returns the Editor's report with an `OK:` commit line per file, or
        the `ERROR:` it could not recover from.
        """
        return _run("editor", editor, task)

    @tool
    def delegate_review(task: str) -> str:
        """Ask the Reviewer sub-agent to independently verify committed
        changes on the work branch.

        Include the path(s), the commit SHA(s), the intended change, and any
        IDs whose other (mirror) locations must agree.

        Returns a verdict starting with `PASS` or `FAIL: <reason>`.
        """
        return _run("reviewer", reviewer, task)

    return [delegate_research, delegate_edit, delegate_review]
