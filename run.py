"""Headless runner for the GRC Automation Agent (cron / CI friendly).

    python run.py "Mark R-008 as mitigated"
    python run.py --weekly-review

Each run is a fresh session with its own work branch. Any edits end up in a
pull request against the base branch, exactly as in the chat UI. Progress is
printed to stdout; the exit code is non-zero if the agent run fails.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from agent import new_session, stream_turn

REVIEW_REPORT_DIR = "reviews"

UNATTENDED_PREAMBLE = """<unattended_run>
This request comes from a scheduled job: nobody is available to answer clarifying questions. Where the request is ambiguous, make the most conservative reasonable choice, record that assumption in the PR body, and continue. If you cannot proceed safely at all, make no edits and explain why in your final reply.
</unattended_run>

"""

# What makes a GRC item "need attention" in the weekly review. Each entry is
# one plain-language criterion the agent checks every risk, control, finding
# and incident against.
WEEKLY_REVIEW_CRITERIA: list[str] = [
    # TODO(you): define your program's review criteria, e.g. a review-date
    # threshold, which severities need an owner, how long items may stay
    # open, and what "stale" means for evidence in your repo.
]


def weekly_review_task() -> str:
    if not WEEKLY_REVIEW_CRITERIA:
        raise SystemExit(
            "WEEKLY_REVIEW_CRITERIA in run.py is empty: define your review "
            "criteria before running --weekly-review."
        )
    today = date.today().isoformat()
    criteria = "\n".join(f"- {c}" for c in WEEKLY_REVIEW_CRITERIA)
    report = f"{REVIEW_REPORT_DIR}/weekly-review-{today}.md"
    return f"""Run the weekly GRC review for {today}.

1. Research every risk register, control mapping, findings/assessment report and incident log in the repo.
2. Flag every item that meets ANY of these criteria:
{criteria}
3. Create a new file `{report}` (you are authorized to create it) with: a one-paragraph summary, then one table per criterion listing each flagged item's ID, title, source `path`, current status, and why it was flagged. If nothing is flagged for a criterion, say so under its heading.
4. Do NOT change the status of any existing item; this review only reports.
5. Have the report reviewed, then open a PR titled "Weekly GRC review — {today}" whose body summarises the counts per criterion."""


def _preview(args: dict, width: int = 60) -> str:
    text = ", ".join(f"{k}={str(v)!r}" for k, v in args.items()).replace("\n", " ")
    return text if len(text) <= width else text[: width - 3] + "..."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("task", nargs="?", help="Natural-language request to run.")
    group.add_argument(
        "--weekly-review", action="store_true", help="Run the weekly review preset."
    )
    args = parser.parse_args()

    task = weekly_review_task() if args.weekly_review else args.task
    thread_id, work_branch = new_session()
    print(f"[run] session={thread_id[:8]} work_branch={work_branch}", flush=True)

    reply = ""
    try:
        for event in stream_turn(
            UNATTENDED_PREAMBLE + task, thread_id=thread_id, work_branch=work_branch
        ):
            if event["type"] == "todos":
                plan = "; ".join(f"[{t['status']}] {t['content']}" for t in event["todos"])
                print(f"[plan] {plan}", flush=True)
            elif event["type"] == "tool":
                first_line = (event["result"].strip().splitlines() or [""])[0][:120]
                print(
                    f"[{event['role']}] {event['name']}({_preview(event['args'])}) → {first_line}",
                    flush=True,
                )
            elif event["type"] == "reply":
                reply = event["text"]
    except Exception as e:
        print(f"[run] agent error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print("\n" + (reply or "(no reply)"))
    return 0 if reply else 1


if __name__ == "__main__":
    sys.exit(main())
