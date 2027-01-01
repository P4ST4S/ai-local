"""Tests hors ligne du harness (compile.py et agent.py simulés)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import agent
import harness
import ui_term
from test_compile import BRIEF


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestHarness(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / "root"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        (self.root / "Makefile").write_text("all:\n", encoding="utf-8")
        (self.tmp / "secret.py").write_text("SECRET\n", encoding="utf-8")

    def fake_log(self, status: str, step: int) -> Path:
        path = self.tmp / "agent-test.jsonl"
        records = [{"step": 1, "status": "ok"}, {"step": step, "status": status}]
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def run_main(self, *flags: str, run: object) -> tuple[int, str, str, mock.Mock]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("harness.subprocess.run", side_effect=run) as spy, redirect_stdout(out), redirect_stderr(err):
            code = harness.main(["ask", "--root", str(self.root), *flags])
        return code, out.getvalue(), err.getvalue(), spy

    def reply(self, code: int = 0, stdout: str = "", stderr: str = "") -> object:
        return lambda command, **_: subprocess.CompletedProcess(command, code, stdout, stderr)

    def agent_reply(self, status: str, step: int, stdout: str = "") -> object:
        trace = json.dumps({"stop": status, "log": str(self.fake_log(status, step))})
        return self.reply(stdout=stdout, stderr=f"[brief] {{}}\n[agent] {trace}\n")

    def test_forced_final_needs_verification(self) -> None:
        code, out, err, _ = self.run_main("q", "--json", run=self.agent_reply("forced_final", 5, "partiel\n"))
        report = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(
            (report["status"], report["needs_verification"], report["turns"], report["answer"]),
            ("forced_final", True, 5, "partiel"),
        )
        self.assertIn("[brief]", err)

    def test_final_is_completed(self) -> None:
        out = self.run_main("q", "--json", run=self.agent_reply("final", 2, "ok"))[1]
        self.assertEqual((json.loads(out)["status"], json.loads(out)["needs_verification"]), ("completed", False))
        self.assertIn("needs_verification : non", self.run_main("q", run=self.agent_reply("final", 2, "ok"))[1])

    def test_citations_are_checked_against_root(self) -> None:
        answer = (
            "Voir `src/a.py:2`, [src/a.py:1-2](x), Makefile:1 et src/a.py:2.\n"
            "Faux : src/a.py:3, src/a.py:0, src/a.py:2-1, absent.py:1, ../secret.py:1, a.py:1.\n"
            f"Faux aussi : {'n' * 300}.py:1. Ignorés : http://127.0.0.1:11434, 127.0.0.1:80, étape:2."
        )
        verified, unverified = harness.check_refs(answer, self.root)
        self.assertEqual(verified, ["src/a.py:2", "src/a.py:1-2", "Makefile:1"])
        self.assertEqual(
            unverified,
            ["src/a.py:3", "src/a.py:0", "src/a.py:2-1", "absent.py:1", "../secret.py:1", "a.py:1", "n" * 300 + ".py:1"],
        )

    def test_flags_are_forwarded(self) -> None:
        run = self.agent_reply("final", 1)
        flags = ("--strict-lint", "--no-think", "--num-ctx", "8192", "--max-steps", "3", "--brief", "b.json")
        command = self.run_main(*flags, run=run)[3].call_args.args[0]
        self.assertEqual(command[4:], ["--brief", "b.json", "--num-ctx", "8192", "--max-steps", "3", "--no-think"])
        self.assertEqual(self.run_main("q", run=run)[3].call_args.args[0][4:], ["--no-strict-lint", "--", "q"])

    def test_refusal_and_failure_without_log(self) -> None:
        for code, line, status in ((3, "REFUS : warnings", "lint_refused"), (1, "ÉCHEC : Ollama", "error")):
            got, out, _, _ = self.run_main("q", "--json", run=self.reply(code, stderr=f"[lint] w\n{line}\n"))
            report = json.loads(out)
            self.assertEqual((got, report["status"], report["turns"]), (code, status, 0))
            self.assertEqual((report["needs_verification"], report["error"], report["warnings"]), (True, line, ["[lint] w"]))

    def test_contract_with_real_agent(self) -> None:
        """agent.py réel, modèle et compilation simulés : le format de trace reste lisible."""

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = agent.main(["--digest", "", "--log-dir", str(self.tmp / "logs"), *command[2:]])
            return subprocess.CompletedProcess(command, code, out.getvalue(), err.getvalue())

        with mock.patch("compile.compile_brief", return_value=(BRIEF, {})):
            with mock.patch("compile.chat", return_value={"content": "Voir src/a.py:1"}):
                code, out, _, _ = self.run_main("q", "--json", run=run)
        report = json.loads(out)
        self.assertEqual((code, report["status"], report["turns"]), (0, "completed", 1))
        self.assertEqual(report["verified_refs"], ["src/a.py:1"])


    def test_colors_on_tty_and_control_char_neutralisation(self) -> None:
        report = {
            "status": "error",
            "needs_verification": True,
            "turns": 1,
            "exit_code": 1,
            "answer": "réponse brute",
            "verified_refs": ["src/a.py:1\x1b[31m"],
            "unverified_refs": ["bad.py:9\r"],
            "warnings": ["[lint] note\x1b[32m\nsuite", "WARNING: digest"],
            "error": "ÉCHEC\x1b[0m",
            "log": "/tmp/log.jsonl",
        }
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        env["TERM"] = "xterm-256color"
        tty = _FakeTTY()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(tty):
            lines = harness.render(report).split("\n")
        self.assertEqual(
            lines,
            [
                "statut             : error (code 1)",
                "needs_verification : oui",
                "tours              : 1",
                "citations          : 1 existante(s), 1 non vérifiée(s)",
                f"{ui_term.STYLES['ok']}  ok src/a.py:1\\x1b[31m{ui_term.RESET}",
                f"{ui_term.STYLES['warning']}  ?? bad.py:9\\r{ui_term.RESET}",
                f"{ui_term.STYLES['warning']}[lint] note\\x1b[32m\\nsuite{ui_term.RESET}",
                f"{ui_term.STYLES['warning']}WARNING: digest{ui_term.RESET}",
                f"{ui_term.STYLES['error']}erreur             : ÉCHEC\\x1b[0m{ui_term.RESET}",
                "journal            : /tmp/log.jsonl",
                "",
                "réponse brute",
            ],
        )

    def test_no_color_and_non_tty_and_json_never_colored(self) -> None:
        report = {
            "status": "error",
            "needs_verification": True,
            "turns": 1,
            "exit_code": 1,
            "answer": "ok",
            "verified_refs": ["src/a.py:1"],
            "unverified_refs": ["bad.py:9"],
            "warnings": ["[lint] w", "WARNING: d"],
            "error": "ÉCHEC",
            "log": None,
        }
        base_env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        base_env["TERM"] = "xterm-256color"
        with mock.patch.dict(os.environ, {**base_env, "NO_COLOR": ""}, clear=True), redirect_stdout(_FakeTTY()):
            self.assertNotIn("\033", harness.render(report))
        with mock.patch.dict(os.environ, base_env, clear=True), redirect_stdout(io.StringIO()):
            self.assertNotIn("\033", harness.render(report))
        tty = _FakeTTY()
        err = io.StringIO()
        reply = self.reply(1, stdout="Voir src/a.py:1", stderr="[lint] w\nÉCHEC : Ollama\n")
        with mock.patch.dict(os.environ, base_env, clear=True), mock.patch("harness.subprocess.run", side_effect=reply):
            with redirect_stdout(tty), redirect_stderr(err):
                code = harness.main(["ask", "--root", str(self.root), "--no-color", "q"])
            self.assertEqual(os.environ.get("NO_COLOR"), "1")
        self.assertEqual(code, 1)
        self.assertNotIn("\033", tty.getvalue())
        tty_json = _FakeTTY()
        with mock.patch.dict(os.environ, base_env, clear=True), mock.patch("harness.subprocess.run", side_effect=reply):
            with redirect_stdout(tty_json), redirect_stderr(io.StringIO()):
                harness.main(["ask", "--root", str(self.root), "--json", "q"])
        self.assertNotIn("\033", tty_json.getvalue())
        self.assertEqual(json.loads(tty_json.getvalue())["error"], "ÉCHEC : Ollama")


if __name__ == "__main__":
    unittest.main()
