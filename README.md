# GRC Automation Agent

A multi-agent system that reads and maintains GRC documentation — markdown, Excel, Word and PDF: risk registers, NIST 800-53 / AI RMF control mappings, OWASP LLM Top 10 status, incident logs — in a GitHub repository, using natural language. Use it from a Streamlit chat UI, or run it headless on a schedule.

Ask a question ("What risks are open or partially mitigated?") and it researches and reports. Give an instruction ("Mark R-008 as mitigated", or "ingest this audit report" with a PDF attached) and it plans the work, makes the edits on a session branch, has them independently reviewed, and opens a pull request. Every commit is auto-tagged with the relevant NIST control mapping.

## Architecture

```
 Streamlit UI / run.py ─▶ Supervisor ── write_todos (live plan)
                            │  ├─ delegate_research ─▶ Researcher  (read-only tools)
                            │  ├─ delegate_edit ─────▶ Editor      (read + write tools)
                            │  ├─ delegate_review ───▶ Reviewer    (read-only, PASS / FAIL)
                            │  └─ open_pull_request
                            ▼
               GitHub: commits on grc-agent/<session> ──PR──▶ base branch
```

- **Supervisor** (`agent.py`) — owns the request. Plans multi-step work with `write_todos` (`TodoListMiddleware`), delegates to specialists, sends failed reviews back to the Editor (up to 2 corrections), and opens the PR. It never touches the repo itself.
- **Sub-agents** (`subagents.py`) — each is its own `create_agent` loop with a role prompt and a restricted toolset, exposed to the supervisor as a tool. They're stateless: every delegation is a self-contained task, and only the final report goes back to the supervisor. Their tool calls are streamed to the UI as they happen.
- **Prompts** (`prompts.py`) — one supervisor prompt and three role prompts, built from shared rule blocks (repo discovery, status vocabulary, the write workflow and its error recovery, worked examples).
- **Tools** (`tools.py`) — GitHub tools via [PyGithub](https://pygithub.readthedocs.io/). See [Change control](#change-control) for how branches work.
- **Streaming** (`streaming.py`) — turns LangGraph stream chunks into simple `tool` / `todos` / `reply` events for the UI and the CLI.
- **UI** (`app.py`) — Streamlit chat. Shows the live plan, nested tool-call breadcrumbs labelled by role, the session's work branch, and a link to the PR. Documents you upload (`documents.py`: PDF, markdown, text, CSV, JSON, YAML) are attached to your next message as source material.
- **Headless runner** (`run.py`) — the same agent without a UI, for cron or CI.

All agents use `ChatAnthropic` with adaptive thinking and `AnthropicPromptCachingMiddleware`. `ModelCallLimitMiddleware` caps model calls per turn (supervisor: 40, each delegation: 25) as a guard against runaway loops.

### Tools

| Tool | Used by | Purpose |
|---|---|---|
| `list_repo_files(path)` | Researcher, Editor, Reviewer | Recursive ASCII file tree |
| `search_repo_content(query, path_prefix)` | Researcher, Editor, Reviewer | Case-insensitive substring search across markdown, Excel, Word and PDF files |
| `list_github_files(directory)` | Researcher, Editor, Reviewer | One-level directory listing |
| `read_github_file(path)` | Researcher, Editor, Reviewer | Full contents of one file |
| `get_file_section(path, section_header)` | Researcher, Editor, Reviewer | Body of one markdown section by heading |
| `replace_in_file(path, find, replace, commit_message)` | Editor | Single-substring edit + commit (preferred) |
| `update_github_file(path, content, commit_message)` | Editor | Create a text file or rewrite it entirely + commit |
| `update_excel_cells(path, sheet, updates, commit_message)` | Editor | Set cells in an `.xlsx` sheet by address + commit |
| `replace_in_docx(path, find, replace, commit_message)` | Editor | Replace text in a `.docx`, keeping formatting + commit |
| `open_pull_request(title, body)` | Supervisor | Open, or update, the session's PR |

### File formats

| Format | Read & search | Edit |
|---|---|---|
| Markdown / text | As-is | `replace_in_file`, `update_github_file` |
| Excel `.xlsx` | Each sheet rendered as a table with column letters and row numbers, so every value has a cell address (`F12`) | `update_excel_cells`: formulas, styles and other cells are preserved. Workbooks with charts or images are refused, because openpyxl would drop them on save. |
| Word `.docx` | Headings as `#`, paragraphs and tables in document order | `replace_in_docx`: the match must be within one paragraph or cell; formatting is preserved; newlines append same-style paragraphs |
| PDF | Extracted page text | Read-only |

`documents.py` produces these renderings and performs the edits. Renderings are cached per git blob SHA. Legacy `.doc`/`.xls`, and creating new Excel or Word files, are not supported. New artifacts are created as markdown. You can upload all of these formats in the chat as source material.

## Change control

- Every session (one chat session, or one `run.py` invocation) gets a work branch `grc-agent/<session-id>`. It's created from the base branch the first time something is written, so read-only sessions leave no branches behind.
- **Nothing is ever committed to the base branch.** Edits reach it only when you merge the PR, which serves as the human approval step for NIST CM-3.
- Reads use the work branch once it exists, so the agents (especially the Reviewer) see the session's own commits.
- The branch name comes from the LangGraph run config (`configurable.work_branch`), so concurrent sessions never share a branch.

## Setup

Requires Python 3.13+.

```bash
uv sync --frozen   # exact versions from uv.lock
cp .env.example .env
```

Edit `.env`:

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Required. From [console.anthropic.com](https://console.anthropic.com/). |
| `ANTHROPIC_MODEL` | Default `claude-opus-5-5`. |
| `ANTHROPIC_EFFORT` | Default `high`. |
| `ANTHROPIC_MAX_TOKENS` | Default `16384`. |
| `ANTHROPIC_CACHE_TTL` | Prompt cache TTL, default `5m`. |
| `GITHUB_TOKEN` | Fine-grained GitHub PAT scoped to the target repo only, with **Contents: read + write** and **Pull requests: read + write**. |
| `GITHUB_REPO` | `owner/name` of the target repo. |
| `GITHUB_BRANCH` | Base branch that PRs target. Default `main`. |

## Run

Chat UI:

```bash
streamlit run app.py
```

Headless:

```bash
python run.py "Mark R-008 as mitigated and log why in the incident log"
python run.py --weekly-review     # review criteria are defined in run.py
```

`run.py` prints the plan and every tool call. It exits non-zero if the run fails. Because no one can answer questions in a headless run, the agent is told to make conservative choices and record its assumptions in the PR body.

### Scheduled weekly review (GitHub Actions)

```yaml
# .github/workflows/grc-weekly-review.yml
name: GRC weekly review
on:
  schedule: [{ cron: "0 13 * * 1" }]   # Mondays 13:00 UTC
  workflow_dispatch: {}
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - run: uv sync --frozen
      - run: uv run python run.py --weekly-review
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          GITHUB_TOKEN: ${{ secrets.GRC_AGENT_GITHUB_TOKEN }}   # the fine-grained PAT, not the Actions token
          GITHUB_REPO: owner/grc-docs-repo
          GITHUB_BRANCH: main
```

## Notes

- `replace_in_file` requires the `find` string to match exactly once. `update_github_file` refuses to shrink an existing file by more than 50% unless the commit message contains `FULL REWRITE`, which guards against the model emitting a stub instead of the full file.
- Tool calls from every agent are logged to stderr and to `logs/grc_agent.log`, so you can audit which tools were actually invoked. The log directory is owner-only (`0700`), rotates at 5 MB with 5 backups, and is gitignored. Set `GRC_AGENT_LOG_DIR` to put it somewhere else.
- The chat UI has no login of its own. `.streamlit/config.toml` binds it to `localhost`, so only this machine can reach it. Don't expose it on a network without putting authentication in front of it, because whoever can reach it acts with your GitHub token.
- Dependencies are locked in `uv.lock`; install with `uv sync --frozen` to get exactly the tested versions.
