"""GitHub-backed tools for the GRC Automation Agent.

Exposes @tool-decorated functions, grouped for the sub-agents that use them:
    READ_TOOLS:  list_repo_files, search_repo_content, list_github_files,
                 read_github_file, get_file_section
    WRITE_TOOLS: replace_in_file, update_github_file (text files),
                 update_excel_cells (.xlsx), replace_in_docx (.docx)
    open_pull_request (supervisor only)

File formats: text files are read as UTF-8. Excel, Word and PDF files are
read and searched through the markdown rendering in documents.py (cached per
immutable blob SHA). Excel and Word are edited in place by format-specific
tools that preserve formatting; PDFs are read-only.

Branching model: writes never touch the base branch (GITHUB_BRANCH, default
main). Each session commits to its own work branch, which the caller passes
as `configurable.work_branch` in the LangGraph run config. The branch is
created from base HEAD on the first write, and `open_pull_request` proposes
it back to base. Reads resolve to the work branch once it exists, so agents
see their own earlier edits. Every commit message is augmented with a NIST
trailer block before being sent to GitHub.

Every tool call is logged to both stderr (visible in the terminal running
Streamlit) and to logs/grc_agent.log (owner-only, rotated; override the
directory with GRC_AGENT_LOG_DIR) so we can verify which tools the model
is actually invoking.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TypedDict

from dotenv import load_dotenv
from github import Auth, Github, GithubException, UnknownObjectException
from github.Repository import Repository
from langchain_core.tools import tool
from langgraph.config import get_config

from documents import (
    BINARY_DOC_EXTENSIONS,
    CellValue,
    docx_replace,
    extract_text,
    file_ext,
    xlsx_set_cells,
)

load_dotenv()


_READ_CACHE: dict[tuple, tuple[float, str]] = {}
_READ_CACHE_TTL = 60.0


def _cache_get(tool_name: str, *args) -> str | None:
    key = (tool_name, *args)
    entry = _READ_CACHE.get(key)
    if entry is None:
        return None
    ts, result = entry
    if time.monotonic() - ts > _READ_CACHE_TTL:
        _READ_CACHE.pop(key, None)
        return None
    return result


def _cache_set(tool_name: str, *args, result: str) -> None:
    _READ_CACHE[(tool_name, *args)] = (time.monotonic(), result)


def _cache_clear() -> None:
    _READ_CACHE.clear()


# Audit log of every tool call. The directory is created owner-only (0700):
# that, not per-file modes, is what keeps rotated files private, since the
# rotating handler creates new files with the process umask.
_LOG_DIR = Path(
    os.getenv("GRC_AGENT_LOG_DIR") or Path(__file__).resolve().parent / "logs"
)
_LOG_PATH = _LOG_DIR / "grc_agent.log"
logger = logging.getLogger("grc_agent.tools")
if not logger.handlers:
    _LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(_LOG_DIR, 0o700)  # mkdir's mode is masked by umask; enforce it
    logger.setLevel(logging.INFO)
    fh = RotatingFileHandler(_LOG_PATH, maxBytes=5_000_000, backupCount=5)
    os.chmod(_LOG_PATH, 0o600)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(fh)
    logger.propagate = False


def _trace(tool_name: str, **kwargs) -> None:
    """Emit a one-line trace of a tool invocation to stderr + log file."""
    parts = []
    for k, v in kwargs.items():
        if isinstance(v, str) and len(v) > 80:
            parts.append(f"{k}=<str len={len(v)}>")
        else:
            parts.append(f"{k}={v!r}")
    msg = f"[TOOL] {tool_name}({', '.join(parts)})"
    print(msg, file=sys.stderr, flush=True)
    logger.info(msg)


def _trace_result(tool_name: str, result: str) -> None:
    preview = result.replace("\n", " ⏎ ")
    if len(preview) > 160:
        preview = preview[:157] + "..."
    msg = f"[TOOL ←] {tool_name}: {preview}"
    print(msg, file=sys.stderr, flush=True)
    logger.info(msg)


COMMIT_TRAILER = (
    "\n\n"
    "GRC mappings:\n"
    "- NIST 800-53 CM-3 (Configuration Change Control)\n"
    "- NIST 800-53 CA-7 (Continuous Monitoring)\n"
    "- NIST AI RMF MANAGE 2.4 (AI-assisted risk management)\n"
    "\n"
    "Co-Authored-By: GRC Automation Agent <agent@local>\n"
)


def _env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if value is None or value == "":
        raise RuntimeError(f"Missing required env var: {name}")
    return value


@lru_cache(maxsize=1)
def _repo() -> Repository:
    token = _env("GITHUB_TOKEN")
    repo_full = _env("GITHUB_REPO")
    return Github(auth=Auth.Token(token)).get_repo(repo_full)


def _base_branch() -> str:
    return os.getenv("GITHUB_BRANCH", "main")


def _work_branch() -> str | None:
    """The session's work branch, taken from the LangGraph run config.

    app.py and run.py set `configurable.work_branch`; sub-agents invoked
    inside a tool inherit the parent's config, so every agent in a session
    resolves the same branch without it being threaded through tool args.
    """
    try:
        return get_config().get("configurable", {}).get("work_branch")
    except RuntimeError:  # called outside a LangGraph run (e.g. a REPL)
        return None


_BRANCH_EXISTS: dict[str, bool] = {}


def _branch_exists(name: str) -> bool:
    if name not in _BRANCH_EXISTS:
        try:
            _repo().get_branch(name)
            _BRANCH_EXISTS[name] = True
        except GithubException as e:
            if e.status != 404:
                return False  # transient error: don't cache, fall back to base
            _BRANCH_EXISTS[name] = False
    return _BRANCH_EXISTS[name]


def _read_ref() -> str:
    """Branch to read from: the work branch once it exists, else base."""
    work = _work_branch()
    return work if work and _branch_exists(work) else _base_branch()


def _write_ref() -> str:
    """Return the work branch, creating it from base HEAD on first write.

    Raises RuntimeError if no work branch is configured or it equals the
    base branch, so a misconfiguration can never commit straight to main.
    """
    work = _work_branch()
    base = _base_branch()
    if not work:
        raise RuntimeError("no work branch configured for this session")
    if work == base:
        raise RuntimeError(f"work branch must differ from base branch '{base}'")
    if not _branch_exists(work):
        repo = _repo()
        base_sha = repo.get_branch(base).commit.sha
        try:
            repo.create_git_ref(f"refs/heads/{work}", base_sha)
        except GithubException as e:
            if e.status != 422:  # 422 = ref already exists
                raise
        _BRANCH_EXISTS[work] = True
        _cache_clear()  # cached base-branch reads are no longer the read ref
    return work


def _with_trailer(message: str) -> str:
    message = (message or "").strip() or "Update via GRC Automation Agent"
    if "GRC mappings:" in message:
        return message
    return message + COMMIT_TRAILER


EDIT_TOOL_FOR = {"xlsx": "update_excel_cells", "docx": "replace_in_docx"}
SEARCHABLE_EXTENSIONS = {"md"} | BINARY_DOC_EXTENSIONS

# Blob SHA -> readable text of that blob (UTF-8, or the extracted rendering
# for documents). Git blobs are content-addressed, so an entry can never go
# stale: a changed file has a new SHA. The cap only bounds memory.
_TEXT_CACHE: dict[str, str] = {}
_TEXT_CACHE_MAX = 5000
_SEARCH_FETCH_WORKERS = 8  # parallel blob downloads on a cold search


def _file_bytes(repo: Repository, content_file) -> bytes:
    """Raw bytes of a file. The contents API omits bodies over 1 MB, so
    fall back to the git blob API for those."""
    if content_file.encoding == "base64" and content_file.content:
        return content_file.decoded_content
    return base64.b64decode(repo.get_git_blob(content_file.sha).content)


def _blob_text(path: str, sha: str, fetch: Callable[[], bytes]) -> str:
    """Readable text of one blob, calling `fetch` for its bytes only on a miss."""
    if sha not in _TEXT_CACHE:
        data = fetch()
        if file_ext(path) in BINARY_DOC_EXTENSIONS:
            text = extract_text(path, data)
        else:
            text = data.decode("utf-8", errors="replace")
        if len(_TEXT_CACHE) >= _TEXT_CACHE_MAX:
            _TEXT_CACHE.clear()
        _TEXT_CACHE[sha] = text
    return _TEXT_CACHE[sha]


def _render(repo: Repository, content_file) -> str:
    """Readable text of a file fetched with the contents API."""
    return _blob_text(
        content_file.path, content_file.sha, lambda: _file_bytes(repo, content_file)
    )


def _text_edit_guard(path: str) -> str | None:
    """Error string if `path` is a document the text write tools would corrupt."""
    ext = file_ext(path)
    if ext == "pdf":
        return (
            f"ERROR: '{path}' is a PDF. PDFs are read-only; record the change "
            f"in the source document instead."
        )
    if ext in EDIT_TOOL_FOR:
        return (
            f"ERROR: '{path}' is a .{ext} file; this tool only edits text files. "
            f"Use `{EDIT_TOOL_FOR[ext]}` instead."
        )
    return None


@tool
def read_github_file(path: str) -> str:
    """Read the full contents of a file from the GRC GitHub repository.

    Use this whenever you need to inspect a document before editing it, or
    to answer questions about the current state of GRC documentation.
    Excel (.xlsx), Word (.docx) and PDF files are returned as a markdown
    rendering: Excel sheets as tables with column letters and row numbers
    (cell addresses), Word headings as `#` lines with paragraphs and tables
    in order, PDFs as page text.

    Args:
        path: Path relative to the repo root, e.g. "docs/ai-rmf/manage.md".

    Returns:
        The decoded UTF-8 contents of the file, or an error message string
        if the file does not exist.
    """
    _trace("read_github_file", path=path)
    ref = _read_ref()
    cached = _cache_get("read_github_file", ref, path)
    if cached is not None:
        _trace_result("read_github_file", f"CACHE HIT len={len(cached)}")
        return cached
    try:
        content_file = _repo().get_contents(path, ref=ref)
    except UnknownObjectException:
        out = f"ERROR: file not found at path '{path}' on branch '{ref}'."
        _trace_result("read_github_file", out)
        return out
    except GithubException as e:
        out = f"ERROR: GitHub API error reading '{path}': {e.data}"
        _trace_result("read_github_file", out)
        return out
    if isinstance(content_file, list):
        out = f"ERROR: '{path}' is a directory, not a file. Use list_github_files instead."
        _trace_result("read_github_file", out)
        return out
    try:
        text = _render(_repo(), content_file)
    except GithubException as e:
        out = f"ERROR: GitHub API error reading '{path}': {e.data}"
        _trace_result("read_github_file", out)
        return out
    ext = file_ext(path)
    if ext in BINARY_DOC_EXTENSIONS and not text.startswith("ERROR"):
        how = f"edit with `{EDIT_TOOL_FOR[ext]}`" if ext in EDIT_TOOL_FOR else "read-only"
        text = f"[Extracted rendering of .{ext} file '{path}'; {how}.]\n\n{text}"
    _cache_set("read_github_file", ref, path, result=text)
    _trace_result("read_github_file", f"OK len={len(text)}")
    return text


@tool
def list_github_files(directory: str = "") -> str:
    """List the files and subdirectories inside a directory of the GRC repo.

    Use this to discover what GRC artifacts exist (risk registers, control
    mappings, incident logs) before deciding which file to read or update.

    Args:
        directory: Directory path relative to repo root. Pass "" or "/" for
            the repo root. Examples: "docs", "docs/ai-rmf", "docs/grc".

    Returns:
        A newline-separated listing where each entry is "<type>\\t<path>"
        with type being "file" or "dir". Returns an error message string if
        the directory does not exist.
    """
    _trace("list_github_files", directory=directory)
    path = (directory or "").strip().lstrip("/")
    ref = _read_ref()
    cached = _cache_get("list_github_files", ref, path)
    if cached is not None:
        _trace_result("list_github_files", "CACHE HIT")
        return cached
    try:
        contents = _repo().get_contents(path, ref=ref)
    except UnknownObjectException:
        out = f"ERROR: directory not found: '{path or '<root>'}' on branch '{ref}'."
        _trace_result("list_github_files", out)
        return out
    except GithubException as e:
        out = f"ERROR: GitHub API error listing '{path}': {e.data}"
        _trace_result("list_github_files", out)
        return out
    if not isinstance(contents, list):
        out = f"ERROR: '{path}' is a file, not a directory. Use read_github_file instead."
        _trace_result("list_github_files", out)
        return out
    if not contents:
        out = f"(empty directory: {path or '<root>'})"
        _trace_result("list_github_files", out)
        return out
    lines = [f"{c.type}\t{c.path}" for c in sorted(contents, key=lambda x: (x.type != "dir", x.path))]
    out = "\n".join(lines)
    _cache_set("list_github_files", ref, path, result=out)
    _trace_result("list_github_files", f"OK {len(lines)} entries")
    return out


@tool
def update_github_file(path: str, content: str, commit_message: str) -> str:
    """Create a file, or replace a file's entire contents, and commit it.

    Commits go to this session's work branch (never the base branch); they
    reach base only through the pull request. The commit message is
    automatically extended with a NIST GRC-mapping trailer
    (CM-3 / CA-7 / AI RMF MANAGE 2.4) so commits are auditable.

    Reserve this for creating new files or genuine full rewrites. For any
    change describable as one substring substitution, use replace_in_file.

    Always pass the FULL new file contents in `content`. If you only want to
    change part of a file, first call read_github_file to get the current
    contents, modify them, then pass the result here.

    Args:
        path: Repo-relative path of the file to create or rewrite.
        content: Full new UTF-8 contents of the file.
        commit_message: Short, imperative summary of the change. The NIST
            trailer is appended automatically; do not include it yourself.

    Returns:
        A success message including the commit SHA, or an error message string.
    """
    _trace(
        "update_github_file",
        path=path,
        content_len=len(content or ""),
        commit_message=commit_message,
    )
    if guard := _text_edit_guard(path):
        _trace_result("update_github_file", guard)
        return guard
    repo = _repo()
    try:
        branch = _write_ref()
    except (RuntimeError, GithubException) as e:
        out = f"ERROR: cannot prepare work branch: {e}"
        _trace_result("update_github_file", out)
        return out
    full_message = _with_trailer(commit_message)

    try:
        existing = repo.get_contents(path, ref=branch)
    except UnknownObjectException:
        existing = None
    except GithubException as e:
        out = f"ERROR: GitHub API error checking '{path}': {e.data}"
        _trace_result("update_github_file", out)
        return out

    try:
        if existing is None:
            result = repo.create_file(
                path=path,
                message=full_message,
                content=content,
                branch=branch,
            )
            sha = result["commit"].sha
            _cache_clear()
            out = f"OK: created '{path}' on '{branch}' (commit {sha[:7]})."
            _trace_result("update_github_file", out)
            return out
        else:
            if isinstance(existing, list):
                out = f"ERROR: '{path}' is a directory, cannot update."
                _trace_result("update_github_file", out)
                return out
            existing_text = existing.decoded_content.decode("utf-8")
            # Safety guard: refuse if this would shrink the file dramatically.
            # Small local models often emit a docstring fragment as `content`,
            # which would clobber the entire file with a stub.
            existing_len = len(existing_text)
            new_len = len(content or "")
            if existing_len > 1000 and new_len < existing_len * 0.5:
                shrink_pct = round((1 - new_len / existing_len) * 100)
                out = (
                    f"ERROR: refusing to commit — this would shrink '{path}' "
                    f"by {shrink_pct}% ({existing_len} → {new_len} bytes). "
                    f"This pattern usually means the model emitted a stub "
                    f"instead of the full file. For targeted edits, use "
                    f"`replace_in_file(path, find, replace, commit_message)` "
                    f"instead. If you genuinely intend a full rewrite, include "
                    f"the phrase 'FULL REWRITE' in your commit_message."
                )
                if "FULL REWRITE" not in (commit_message or "").upper():
                    _trace_result("update_github_file", out)
                    return out
            if existing_text == content:
                out = f"NOOP: '{path}' already matches the provided content. No commit made."
                _trace_result("update_github_file", out)
                return out
            result = repo.update_file(
                path=path,
                message=full_message,
                content=content,
                sha=existing.sha,
                branch=branch,
            )
            sha = result["commit"].sha
            _cache_clear()
            out = f"OK: updated '{path}' on '{branch}' (commit {sha[:7]})."
            _trace_result("update_github_file", out)
            return out
    except GithubException as e:
        out = f"ERROR: commit failed for '{path}': {e.data}"
        _trace_result("update_github_file", out)
        return out


@tool
def get_file_section(path: str, section_header: str) -> str:
    """Return the body of a single markdown section by its heading.

    Useful when a file is large and you only need one risk entry, one control,
    or one section like "## LLM01: Prompt Injection". The match is on heading
    text only (the leading "#" characters are stripped before comparison) and
    is case-insensitive.

    The section body starts on the line AFTER the matching heading and ends
    at the next heading of equal or higher level (or end of file).

    Args:
        path: Repo-relative file path.
        section_header: The heading text to match. You may pass it with or
            without leading "#"s, e.g. "## LLM01: Prompt Injection",
            "LLM01: Prompt Injection", or "MAP-007".

    Returns:
        The section body (heading line included), or an error message if the
        file or section is not found.
    """
    _trace("get_file_section", path=path, section_header=section_header)
    content = read_github_file.invoke({"path": path})
    if content.startswith("ERROR"):
        _trace_result("get_file_section", content)
        return content

    target = section_header.lstrip("#").strip().lower()
    if not target:
        out = "ERROR: section_header is empty."
        _trace_result("get_file_section", out)
        return out

    lines = content.splitlines()
    heading_re = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")

    start_idx: int | None = None
    start_level: int = 0
    for i, line in enumerate(lines):
        m = heading_re.match(line)
        if not m:
            continue
        text = m.group(2).strip().lower()
        if text == target or text.startswith(target) or target in text:
            start_idx = i
            start_level = len(m.group(1))
            break

    if start_idx is None:
        out = f"ERROR: section '{section_header}' not found in '{path}'."
        _trace_result("get_file_section", out)
        return out

    end_idx = len(lines)
    for j in range(start_idx + 1, len(lines)):
        m = heading_re.match(lines[j])
        if m and len(m.group(1)) <= start_level:
            end_idx = j
            break

    out = "\n".join(lines[start_idx:end_idx]).rstrip() + "\n"
    _trace_result("get_file_section", f"OK lines={end_idx - start_idx}")
    return out


def _render_tree(paths: list[str], root_label: str) -> str:
    """Render a sorted list of paths as an ASCII tree string."""
    Node = dict  # nested {name: Node | None} where None marks a file
    root: dict = {}
    for p in paths:
        parts = p.split("/")
        cursor = root
        for part in parts[:-1]:
            if part not in cursor or cursor[part] is None:
                cursor[part] = {}
            cursor = cursor[part]
        cursor[parts[-1]] = None

    lines: list[str] = [f"{root_label}/"]

    def walk(node: dict, prefix: str) -> None:
        items = sorted(node.items(), key=lambda kv: (kv[1] is None, kv[0].lower()))
        for i, (name, child) in enumerate(items):
            is_last = i == len(items) - 1
            connector = "└── " if is_last else "├── "
            suffix = "/" if isinstance(child, dict) else ""
            lines.append(f"{prefix}{connector}{name}{suffix}")
            if isinstance(child, dict):
                walk(child, prefix + ("    " if is_last else "│   "))

    walk(root, "")
    return "\n".join(lines)


@tool
def list_repo_files(path: str = "") -> str:
    """Recursively list every file in the GRC repo (or a subdirectory) as an
    ASCII file tree.

    Call this FIRST in every new task to map the repository before
    deciding which files to read or update.

    Args:
        path: Optional repo-relative subdirectory to restrict the listing,
            e.g. "docs/owasp". Pass "" for the entire repo.

    Returns:
        An ASCII file tree such as:

            helpdesk-ai-grc/
            ├── README.md
            ├── configs/
            │   └── Caddyfile
            └── docs/
                └── owasp/
                    └── llm-top10.md

        Or an error message string.
    """
    _trace("list_repo_files", path=path)
    branch = _read_ref()
    cached = _cache_get("list_repo_files", branch, path or "")
    if cached is not None:
        _trace_result("list_repo_files", "CACHE HIT")
        return cached
    repo = _repo()
    try:
        head = repo.get_branch(branch).commit.sha
        tree = repo.get_git_tree(head, recursive=True)
    except GithubException as e:
        out = f"ERROR: GitHub API error reading tree: {e.data}"
        _trace_result("list_repo_files", out)
        return out

    prefix = (path or "").strip().strip("/")
    paths: list[str] = []
    for entry in tree.tree:
        if entry.type != "blob":
            continue
        if prefix and not (entry.path == prefix or entry.path.startswith(prefix + "/")):
            continue
        if prefix:
            rel = entry.path[len(prefix) + 1:] if entry.path != prefix else entry.path
            paths.append(rel)
        else:
            paths.append(entry.path)

    if not paths:
        out = f"(no files found under '{prefix or '<root>'}' on branch '{branch}')"
        _trace_result("list_repo_files", out)
        return out

    root_label = prefix if prefix else (repo.name or "repo")
    out = _render_tree(sorted(paths), root_label)
    _cache_set("list_repo_files", branch, path or "", result=out)
    _trace_result("list_repo_files", f"OK files={len(paths)}")
    return out


@tool
def search_repo_content(query: str, path_prefix: str = "") -> str:
    """Search markdown, Excel, Word and PDF files for a keyword or phrase.

    Use this when the user mentions something (a risk ID, a control number,
    a topic) and you don't yet know which file documents it. The search is
    case-insensitive substring matching. For .xlsx/.docx/.pdf files it runs
    over the same rendering read_github_file returns, so line numbers refer
    to that rendering (an Excel hit shows the row with its row number).

    Args:
        query: Text to look for. Required and non-empty.
        path_prefix: Optional repo-relative prefix to limit the search,
            e.g. "docs/owasp".

    Returns:
        Matching files with line numbers and the matching line, formatted as:

            path:line: <matching line>

        Up to 50 matches are returned. Returns "(no matches)" if nothing
        is found, or an error message string.
    """
    _trace("search_repo_content", query=query, path_prefix=path_prefix)
    branch = _read_ref()
    cached = _cache_get("search_repo_content", branch, query, path_prefix or "")
    if cached is not None:
        _trace_result("search_repo_content", "CACHE HIT")
        return cached
    q = (query or "").strip()
    if not q:
        out = "ERROR: query is empty."
        _trace_result("search_repo_content", out)
        return out
    q_lower = q.lower()

    repo = _repo()
    try:
        head = repo.get_branch(branch).commit.sha
        tree = repo.get_git_tree(head, recursive=True)
    except GithubException as e:
        out = f"ERROR: GitHub API error reading tree: {e.data}"
        _trace_result("search_repo_content", out)
        return out

    prefix = (path_prefix or "").strip().strip("/")
    entries = sorted(
        (
            e
            for e in tree.tree
            if e.type == "blob"
            and file_ext(e.path) in SEARCHABLE_EXTENSIONS
            and (not prefix or e.path == prefix or e.path.startswith(prefix + "/"))
        ),
        key=lambda e: e.path,
    )

    if not entries:
        out = f"(no searchable documents found under '{prefix or '<root>'}')"
        _trace_result("search_repo_content", out)
        return out

    def load(entry) -> str | None:
        fetch = lambda: base64.b64decode(repo.get_git_blob(entry.sha).content)  # noqa: E731
        try:
            return _blob_text(entry.path, entry.sha, fetch)
        except GithubException:
            return None

    misses = sum(e.sha not in _TEXT_CACHE for e in entries)
    with ThreadPoolExecutor(max_workers=_SEARCH_FETCH_WORKERS) as pool:
        texts = list(pool.map(load, entries))

    matches: list[str] = []
    files_scanned = len(entries)
    for entry, text in zip(entries, texts):
        if len(matches) >= 50:
            break
        if text is None or text.startswith("ERROR"):
            continue
        path = entry.path
        for lineno, line in enumerate(text.splitlines(), start=1):
            if q_lower in line.lower():
                snippet = line.rstrip()
                if len(snippet) > 240:
                    snippet = snippet[:237] + "..."
                matches.append(f"{path}:{lineno}: {snippet}")
                if len(matches) >= 50:
                    break

    if not matches:
        out = f"(no matches for {q!r} in {files_scanned} document(s))"
        _trace_result("search_repo_content", out)
        return out
    header = f"Found {len(matches)} match(es) for {q!r} across {files_scanned} document(s):\n"
    out = header + "\n".join(matches)
    _cache_set("search_repo_content", branch, query, path_prefix or "", result=out)
    _trace_result(
        "search_repo_content",
        f"OK matches={len(matches)} blobs_fetched={misses} cached={len(entries) - misses}",
    )
    return out


@tool
def replace_in_file(
    path: str, find: str, replace: str, commit_message: str
) -> str:
    """Edit a single line or fragment in an existing file and commit it.

    Use this for **targeted edits** — flipping a status cell, changing a
    line, updating one row in a table. The tool reads the file server-side,
    verifies the `find` string appears EXACTLY ONCE, substitutes `replace`,
    and commits the result. You do NOT need to pass the rest of the file.

    Prefer `replace_in_file` over `update_github_file` whenever you can
    describe the change as a single string substitution. Reserve
    `update_github_file` for creating new files or rewriting an entire file.

    Args:
        path: Repo-relative path of an existing file.
        find: The EXACT text fragment to replace. Must match a unique
            substring of the file byte-for-byte (including spaces and
            emoji). If `find` is missing or appears more than once, the
            commit is rejected.
        replace: The replacement text. Pass exactly what should appear in
            the file after the edit.
        commit_message: Short, imperative commit message. The system
            auto-appends the NIST GRC-mapping trailer.

    Returns:
        Success message with commit SHA, or a descriptive error string
        (e.g. "ERROR: 'find' not present in file" / "ERROR: 'find' appears
        3 times — make it more specific").
    """
    _trace(
        "replace_in_file",
        path=path,
        find_len=len(find or ""),
        replace_len=len(replace or ""),
        commit_message=commit_message,
    )
    if not find:
        out = "ERROR: 'find' is empty."
        _trace_result("replace_in_file", out)
        return out
    if guard := _text_edit_guard(path):
        _trace_result("replace_in_file", guard)
        return guard

    repo = _repo()
    try:
        branch = _write_ref()
    except (RuntimeError, GithubException) as e:
        out = f"ERROR: cannot prepare work branch: {e}"
        _trace_result("replace_in_file", out)
        return out
    try:
        existing = repo.get_contents(path, ref=branch)
    except UnknownObjectException:
        out = f"ERROR: file not found at path '{path}' on branch '{branch}'."
        _trace_result("replace_in_file", out)
        return out
    except GithubException as e:
        out = f"ERROR: GitHub API error reading '{path}': {e.data}"
        _trace_result("replace_in_file", out)
        return out
    if isinstance(existing, list):
        out = f"ERROR: '{path}' is a directory, cannot edit."
        _trace_result("replace_in_file", out)
        return out

    current = existing.decoded_content.decode("utf-8")
    occurrences = current.count(find)
    if occurrences == 0:
        out = (
            f"ERROR: 'find' string is not present in '{path}'. "
            f"Check that the snippet matches byte-for-byte (spaces, "
            f"emoji, table pipes). Use read_github_file or "
            f"get_file_section to copy the exact text first."
        )
        _trace_result("replace_in_file", out)
        return out
    if occurrences > 1:
        out = (
            f"ERROR: 'find' string appears {occurrences} times in '{path}'. "
            f"Make it more specific (include surrounding columns/words) so "
            f"there is exactly one match."
        )
        _trace_result("replace_in_file", out)
        return out

    new_content = current.replace(find, replace, 1)
    if new_content == current:
        out = f"NOOP: 'find' and 'replace' produce the same text in '{path}'."
        _trace_result("replace_in_file", out)
        return out

    full_message = _with_trailer(commit_message)
    try:
        result = repo.update_file(
            path=path,
            message=full_message,
            content=new_content,
            sha=existing.sha,
            branch=branch,
        )
    except GithubException as e:
        out = f"ERROR: commit failed for '{path}': {e.data}"
        _trace_result("replace_in_file", out)
        return out

    sha = result["commit"].sha
    _cache_clear()
    out = (
        f"OK: edited '{path}' on '{branch}' (commit {sha[:7]}). "
        f"Replaced 1 occurrence."
    )
    _trace_result("replace_in_file", out)
    return out


def _edit_document(
    tool_name: str,
    path: str,
    ext: str,
    commit_message: str,
    transform: Callable[[bytes], tuple[bytes | None, str]],
) -> str:
    """Shared flow for in-place document edits on the work branch.

    `transform` maps the current file bytes to (new bytes, summary), returns
    (None, "") for a no-op, or raises ValueError with a user-facing reason.
    """
    if file_ext(path) != ext:
        out = f"ERROR: '{path}' is not a .{ext} file."
        _trace_result(tool_name, out)
        return out
    repo = _repo()
    try:
        branch = _write_ref()
    except (RuntimeError, GithubException) as e:
        out = f"ERROR: cannot prepare work branch: {e}"
        _trace_result(tool_name, out)
        return out
    try:
        existing = repo.get_contents(path, ref=branch)
        if isinstance(existing, list):
            out = f"ERROR: '{path}' is a directory, cannot edit."
            _trace_result(tool_name, out)
            return out
        current = _file_bytes(repo, existing)
    except UnknownObjectException:
        out = f"ERROR: file not found at path '{path}' on branch '{branch}'."
        _trace_result(tool_name, out)
        return out
    except GithubException as e:
        out = f"ERROR: GitHub API error reading '{path}': {e.data}"
        _trace_result(tool_name, out)
        return out

    try:
        new_bytes, summary = transform(current)
    except ValueError as e:
        out = f"ERROR: {e}."
        _trace_result(tool_name, out)
        return out
    if new_bytes is None:
        out = f"NOOP: the requested values already match in '{path}'. No commit made."
        _trace_result(tool_name, out)
        return out

    try:
        result = repo.update_file(
            path=path,
            message=_with_trailer(commit_message),
            content=new_bytes,
            sha=existing.sha,
            branch=branch,
        )
    except GithubException as e:
        out = f"ERROR: commit failed for '{path}': {e.data}"
        _trace_result(tool_name, out)
        return out
    _cache_clear()
    out = f"OK: {summary} in '{path}' on '{branch}' (commit {result['commit'].sha[:7]})."
    _trace_result(tool_name, out)
    return out


class CellUpdate(TypedDict):
    cell: str
    value: CellValue


@tool
def update_excel_cells(
    path: str, sheet: str, updates: list[CellUpdate], commit_message: str
) -> str:
    """Set one or more cells in one sheet of an Excel (.xlsx) workbook and
    commit, preserving styles, formulas and every other cell.

    Use the cell addresses from read_github_file's rendering: the header row
    holds column letters and the first column holds row numbers, so the
    value in column C of row 5 is cell "C5". To add a row (e.g. a new risk),
    write to the first empty row below the last one shown. Change several
    cells of a row in one call so they land in one commit.

    Args:
        path: Repo-relative path of an existing .xlsx file.
        sheet: Exact sheet name, as in the rendering's "## Sheet: <name>".
        updates: [{"cell": "C5", "value": "Mitigated"}, ...]. Pass numbers
            as JSON numbers, null to clear a cell, and a string starting
            with "=" to write a formula.
        commit_message: Short, imperative commit message. The system
            auto-appends the NIST GRC-mapping trailer.

    Returns:
        "OK: set N cell(s) (Sheet!C5: 'Open' → 'Mitigated', ...) ..." with
        the commit SHA, a NOOP message, or an error message string.
    """
    _trace(
        "update_excel_cells",
        path=path,
        sheet=sheet,
        cells=[u.get("cell") for u in updates or []],
        commit_message=commit_message,
    )

    def transform(data: bytes) -> tuple[bytes | None, str]:
        if not updates:
            raise ValueError("no cell updates given")
        new_bytes, changes = xlsx_set_cells(
            data, sheet, [(u["cell"], u.get("value")) for u in updates]
        )
        if all(old == new for _, old, new in changes):
            return None, ""
        desc = ", ".join(f"{sheet}!{c}: {old!r} → {new!r}" for c, old, new in changes)
        return new_bytes, f"set {len(changes)} cell(s) ({desc})"

    return _edit_document("update_excel_cells", path, "xlsx", commit_message, transform)


@tool
def replace_in_docx(path: str, find: str, replace: str, commit_message: str) -> str:
    """Replace one fragment of text in a Word (.docx) document and commit,
    preserving the document's formatting.

    `find` must match text inside a single paragraph or table cell exactly
    once in the whole document (copy it from read_github_file's rendering,
    without the rendering's `#` heading markers or table pipes). The
    replacement keeps the formatting of the text it replaces. Newlines in
    `replace` create new paragraphs after the matched one with the same
    style — use that to append list items or log entries after an anchor
    line (find = the anchor line, replace = anchor line + "\n" + new lines).

    Args:
        path: Repo-relative path of an existing .docx file.
        find: Exact text to replace; must occur exactly once.
        replace: Replacement text ("" deletes the fragment).
        commit_message: Short, imperative commit message. The system
            auto-appends the NIST GRC-mapping trailer.

    Returns:
        "OK: replaced 1 occurrence ..." with the commit SHA, a NOOP message,
        or an error message string.
    """
    _trace(
        "replace_in_docx",
        path=path,
        find_len=len(find or ""),
        replace_len=len(replace or ""),
        commit_message=commit_message,
    )

    def transform(data: bytes) -> tuple[bytes | None, str]:
        if not find:
            raise ValueError("'find' is empty")
        if find == replace:
            return None, ""
        return docx_replace(data, find, replace), "replaced 1 occurrence"

    return _edit_document("replace_in_docx", path, "docx", commit_message, transform)


PR_FOOTER = (
    "\n\n---\n"
    "Opened by the GRC Automation Agent. Every commit on this branch carries "
    "the NIST 800-53 CM-3 / CA-7 / AI RMF MANAGE 2.4 trailer; merging this PR "
    "is the human change-approval step for CM-3."
)


@tool
def open_pull_request(title: str, body: str) -> str:
    """Open a pull request from this session's work branch into the base
    branch, or update the title/body of the one already open.

    Call this once all edits for the user's request are committed and the
    reviewer has passed them. Calling it again later in the session updates
    the same PR rather than opening a second one.

    Args:
        title: Short PR title summarising the change set.
        body: Markdown description: what changed, which files, which IDs,
            and the reviewer's verdict. A provenance footer is appended.

    Returns:
        "OK: opened|updated PR #N (...): <url>", a NOOP message if the
        session has made no commits, or an error message string.
    """
    _trace("open_pull_request", title=title, body_len=len(body or ""))
    work = _work_branch()
    base = _base_branch()
    if not work or not _branch_exists(work):
        out = "NOOP: no commits were made this session, so there is nothing to propose."
        _trace_result("open_pull_request", out)
        return out

    repo = _repo()
    try:
        if repo.compare(base, work).ahead_by == 0:
            out = f"NOOP: '{work}' has no commits ahead of '{base}'."
            _trace_result("open_pull_request", out)
            return out
        full_body = (body or "").strip() + PR_FOOTER
        open_prs = list(
            repo.get_pulls(state="open", base=base, head=f"{repo.owner.login}:{work}")
        )
        if open_prs:
            pr = open_prs[0]
            pr.edit(title=title, body=full_body)
            verb = "updated"
        else:
            pr = repo.create_pull(base=base, head=work, title=title, body=full_body)
            verb = "opened"
    except GithubException as e:
        out = f"ERROR: could not open PR from '{work}' to '{base}': {e.data}"
        _trace_result("open_pull_request", out)
        return out

    out = f"OK: {verb} PR #{pr.number} ({work} → {base}): {pr.html_url}"
    _trace_result("open_pull_request", out)
    return out


READ_TOOLS = [
    list_repo_files,
    search_repo_content,
    list_github_files,
    read_github_file,
    get_file_section,
]
WRITE_TOOLS = [replace_in_file, update_github_file, update_excel_cells, replace_in_docx]
