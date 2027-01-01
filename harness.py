"""Harness CLI: runs agent.py (which compiles the brief via compile.py), reads its log, and checks citations.

Usage: python3 harness.py ask ("prompt" | --brief brief.json) [--root DIR] [--json] [--strict-lint]
                              [--no-think] [--no-color] [--num-ctx N] [--max-steps N]

Exit codes: same as agent.py (0, 1, 2, 3, 4). Without --strict-lint, lint warnings are
reported but do not block (the agent is read-only), as in compile.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import compile as compiler
import tools_ro
import ui_term

AGENT = Path(__file__).resolve().parent / "agent.py"
# ponytail: only "path:line[-end]" without spaces is recognized; "a.py, ligne 3" is ignored.
CITATION = re.compile(r"(?<![\w./@-])(/?(?:[\w.@-]+/)*[\w.@-]+):(\d+)(?:-(\d+))?")


def check_refs(answer: str, root: Path) -> tuple[list[str], list[str]]:
    """Sort citations by whether the file and line exist under `root` (not their content)."""
    verified: list[str] = []
    unverified: list[str] = []
    for match in CITATION.finditer(answer):
        path, first, last = match.groups()
        # skip "127.0.0.1:11434" or "étape:2"; os.path does not raise on overly long names
        if not ("/" in path or re.search(r"\.[A-Za-z]\w*$", path) or os.path.isfile(root / path)):
            continue
        try:
            start, end = int(first), int(last or first)
            args = {"path": path, "offset": end, "limit": 1}
            found = 1 <= start <= end and tools_ro.run_tool(root, ["Read"], "Read", args, 200) != "(aucune ligne)"
        except (ValueError, tools_ro.ToolError):
            found = False
        (verified if found else unverified).append(match[0])
    return list(dict.fromkeys(verified)), list(dict.fromkeys(unverified))


def read_log(path: Path) -> tuple[str, int]:
    """Return (status, turn count) from the last line of the agent log."""
    last = json.loads(path.read_text(encoding="utf-8").strip().split("\n")[-1])
    return "completed" if last["status"] == "final" else last["status"], last["step"]


def ask(args: argparse.Namespace) -> tuple[dict, str]:
    """Run agent.py and return (report, agent stderr)."""
    command = [sys.executable, str(AGENT), "--root", str(args.root)]
    for flag, value in (("--brief", args.brief), ("--num-ctx", args.num_ctx), ("--max-steps", args.max_steps)):
        if value is not None:
            command += [flag, str(value)]
    if args.no_think:
        command.append("--no-think")
    if not args.strict_lint:
        command.append("--no-strict-lint")
    if args.prompt is not None:
        command += ["--", args.prompt]
    proc = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")

    lines = proc.stderr.split("\n")  # not splitlines(): U+2028 may appear in the brief
    trace: dict = {}
    status, turns = "error", 0
    if proc.returncode == compiler.EXIT_LINT:
        status = "lint_refused"
    else:
        try:
            trace = json.loads([line for line in lines if line.startswith("[agent] ")][-1][len("[agent] ") :])
            status, turns = read_log(Path(trace["log"]))
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass  # stopped before the loop (compilation, usage) or unreadable log

    answer = proc.stdout.rstrip("\n")
    verified, unverified = check_refs(answer, args.root.resolve())
    failures = [line for line in lines if line.startswith(("FAILED", "REFUSED", "agent.py: error"))]
    report = {
        "status": status,
        "needs_verification": status != "completed",
        "turns": turns,
        "exit_code": proc.returncode if proc.returncode >= 0 else 1,
        "answer": answer,
        "verified_refs": verified,
        "unverified_refs": unverified,
        "warnings": [line for line in lines if line.startswith(("[lint] ", "WARNING:"))],
        "error": trace.get("error") or (failures[-1] if failures else None),
        "log": trace.get("log"),
    }
    return report, proc.stderr


def _safe(text: str) -> str:
    return "".join(c if c.isprintable() or c == "\t" else repr(c)[1:-1] for c in text)


def render(report: dict) -> str:
    verified, unverified = report["verified_refs"], report["unverified_refs"]
    rows = [
        f"status            : {report['status']} (code {report['exit_code']})",
        f"needs_verification: {'yes' if report['needs_verification'] else 'no'}",
        f"turns             : {report['turns']}",
        f"citations         : {len(verified)} existing, {len(unverified)} unverified",
    ]
    rows += [ui_term.paint(_safe(f"  ok {ref}"), "ok", sys.stdout) for ref in verified]
    rows += [ui_term.paint(_safe(f"  ?? {ref}"), "warning", sys.stdout) for ref in unverified]
    rows += [ui_term.paint(_safe(line), "warning", sys.stdout) for line in report["warnings"]]
    if report["error"]:
        rows.append(ui_term.paint(_safe(f"error             : {report['error']}"), "error", sys.stdout))
    if report["log"]:
        rows.append(f"log               : {report['log']}")
    if report["answer"]:
        rows += ["", report["answer"]]
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orchestrates compile.py and agent.py (read-only).")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("ask", help="ask a question about the contents of --root")
    sub.add_argument("prompt", nargs="?", help="raw prompt, compiled into a brief")
    sub.add_argument("--brief", type=Path, help="already reviewed JSON brief (instead of the prompt)")
    sub.add_argument("--root", type=Path, default=Path("."), help="readable directory (default: %(default)s)")
    sub.add_argument("--json", action="store_true", help="JSON report on stdout")
    sub.add_argument("--strict-lint", action="store_true", help="reject brief on any warning (exit code 3)")
    sub.add_argument("--no-think", action="store_true", help="disable reasoning (faster)")
    sub.add_argument("--no-color", action="store_true", help="disable colors (same as NO_COLOR)")
    sub.add_argument("--num-ctx", type=int)
    sub.add_argument("--max-steps", type=int)
    args = parser.parse_args(argv)
    if args.no_color:
        os.environ["NO_COLOR"] = "1"

    report, stderr = ask(args)
    sys.stderr.write(stderr)  # brief to review and digest warning
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
