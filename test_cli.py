"""Offline tests for the interactive CLI and write tools (mocked Ollama)."""

from __future__ import annotations

import io
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import cli
import tools_net
import tools_ro
import tools_rw
import ui_term
from test_agent import calls
from test_compile import FakeOllama
from test_tools_net import FakeSocket, PUBLIC_V4, _addrinfo, _http_response
from test_ui_term import FakeTTY

PATCH = ("ApplyPatch", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
TEST = ("RunTest", {"command": "python3 -m unittest"})


class Base(unittest.TestCase):
    """root/ is a git repo; secret.txt sits next to it, outside root."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / "root"
        self.root.mkdir()
        (self.root / "a.py").write_text("x = 1\ny = 1\n", encoding="utf-8")
        (self.tmp / "secret.txt").write_text("SECRET\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.log = self.tmp / "logs" / "cli-test.jsonl"
        self.log.parent.mkdir()
        self.err = io.StringIO()

    def text(self, name: str = "a.py") -> str:
        return (self.root / name).read_text(encoding="utf-8")

    def session(self, *replies: dict, flags: tuple[str, ...] = ("--approval-mode", "workspace-write")) -> cli.Session:
        args = cli.build_parser().parse_args(["--root", str(self.root), *flags])
        self.fake = FakeOllama(*replies)
        return cli.Session(args, self.log, "abc (verified)", send=self.fake)

    def turn(self, session: cli.Session, answers: list | None = None) -> tuple[str, str]:
        """Run one turn; `answers` replies to [y/N], and an unexpected prompt fails the test."""
        with mock.patch("builtins.input", side_effect=answers or []), redirect_stderr(self.err):
            return session.turn("fais")

    def command(self, session: cli.Session, line: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            session.command(line)
        return out.getvalue()

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


class TestApproval(Base):
    def test_read_only_blocks_writes_and_tests(self) -> None:
        session = self.session(calls(PATCH, TEST), {"content": "non"}, flags=())
        with mock.patch.object(tools_rw, "run_test") as run:
            self.assertEqual(self.turn(session)[0], "final")
        run.assert_not_called()
        self.assertEqual(self.text(), "x = 1\ny = 1\n")
        self.assertEqual(
            [t["function"]["name"] for t in self.fake.payloads[0]["tools"]],
            [
                "Read", "Grep", "Glob", "Outline", "Clock", "EnvInfo",
                "GitInspect", "TaskState", "MemoryRead", "MemoryAppend", "DelegateSubagent",
            ],
        )
        first, second, last = self.records()
        for record in (first, second):
            self.assertEqual((record["status"], record["approved"], record["approval_mode"]),
                             ("blocked", False, "read-only"))
        self.assertIs(last["needs_verification"], False)

    def test_patch_needs_an_explicit_yes(self) -> None:
        for reply, expected in (("n", "x = 1"), ("", "x = 1"), (EOFError, "x = 1"), ("y", "x = 2")):
            with self.subTest(reply=reply):
                self.turn(self.session(calls(PATCH), {"content": "fin"}), [reply])
                self.assertTrue(self.text().startswith(expected))
        self.assertIn("-x = 1", self.err.getvalue())  # diff is shown before the prompt
        patches = [r for r in self.records() if r["tool_name"] == "ApplyPatch"]
        self.assertEqual([(r["status"], r["approved"]) for r in patches], [("denied", False)] * 3 + [("ok", True)])

    def test_yes_and_full_access_do_not_ask(self) -> None:
        for flags in (("--approval-mode", "workspace-write", "--yes"), ("--approval-mode", "full-access")):
            (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
            self.turn(self.session(calls(PATCH), {"content": "fin"}, flags=flags))
            self.assertEqual(self.text(), "x = 2\n")

    def test_full_access_requires_allow_danger(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            cli.main(["--root", str(self.root), "--approval-mode", "full-access"])
        self.assertEqual(stop.exception.code, 2)

    def test_mode_command_cannot_reach_full_access(self) -> None:
        session = self.session()
        self.command(session, "/mode full-access")
        self.assertEqual(session.mode, "workspace-write")
        self.command(session, "/mode read-only")
        self.assertEqual(session.mode, "read-only")

    def test_terminal_escapes_are_neutralised(self) -> None:
        self.assertEqual(cli.safe("a\x1b[2K\rb\u202e\n"), "a\\x1b[2K\\rb\\u202e\n")


class TestPatch(Base):
    def patch(self, args: dict, **kwargs: object) -> list[tools_rw.Change]:
        return tools_rw.plan_patch(self.root, args, **kwargs)

    def test_outside_symlinks_dotenv_git_and_logs_are_refused(self) -> None:
        (self.root / "file_link").symlink_to(self.tmp / "secret.txt")
        (self.root / "dir_link").symlink_to(self.tmp)
        (self.root / ".env").write_text("K=1\n", encoding="utf-8")
        (self.root / "env_link").symlink_to(self.root / ".env")
        for path in ("file_link", "dir_link/secret.txt", "dir_link/new.txt", "../secret.txt", str(self.tmp / "x"),
                     ".env", ".ENV", ".env.local", "sub/.env", "env_link", ".git/hooks/pre-commit", ".GIT/config"):
            with self.subTest(path=path), self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
                self.patch({"path": path, "old": "", "new": "pwn"})
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            self.patch({"diff": "--- a/file_link\n+++ b/file_link\n@@ -1 +1 @@\n-SECRET\n+pwn\n"})
        with self.assertRaisesRegex(tools_ro.ToolError, "journal"):
            self.patch({"path": "t.jsonl", "old": "", "new": "x"}, log_dir=self.root)
        self.assertEqual((self.tmp / "secret.txt").read_text(encoding="utf-8"), "SECRET\n")
        self.assertTrue(self.patch({"path": ".env", "old": "K=1", "new": "K=2"}, allow_dotenv=True))

    def test_hardlink_to_outside_is_not_written_through(self) -> None:
        os.link(self.tmp / "secret.txt", self.root / "hard")
        tools_rw.apply_changes(self.root, self.patch({"path": "hard", "old": "SECRET", "new": "pwn"}), 1000)
        self.assertEqual((self.tmp / "secret.txt").read_text(encoding="utf-8"), "SECRET\n")

    def test_unified_diff_with_wrong_line_numbers_and_new_file(self) -> None:
        diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -40,2 +40,2 @@\n x = 1\n-y = 1\n+y = 3\n"
                "diff --git a/n/b.py b/n/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/n/b.py\n@@ -0,0 +1 @@\n+z = 0\n")
        report = tools_rw.apply_changes(self.root, self.patch({"diff": diff}), 4000)
        self.assertEqual((self.text(), self.text("n/b.py")), ("x = 1\ny = 3\n", "z = 0\n"))
        self.assertIn("?? n/b.py", report)  # git check after write

    def test_ambiguous_or_unsupported_patches_change_nothing(self) -> None:
        (self.root / "a.py").write_text("y\ny\n", encoding="utf-8")
        for args in (
            {"path": "a.py", "old": "y", "new": "z"},
            {"diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-y\n+z\n"},
            {"diff": "--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-y\n"},
            {"diff": "n'importe quoi"},
            {"path": "a.py"},
        ):
            with self.subTest(args=args), self.assertRaises(tools_ro.ToolError):
                self.patch(args)
        self.assertEqual(self.text(), "y\ny\n")

    def test_diff_lines_that_look_like_headers(self) -> None:
        (self.root / "q.sql").write_text("-- a\nx\n", encoding="utf-8")
        diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- a\n+++ b\n x\n"
        tools_rw.apply_changes(self.root, self.patch({"diff": diff}), 1000)
        self.assertEqual(self.text("q.sql"), "++ b\nx\n")

    def test_crlf_is_preserved(self) -> None:
        (self.root / "w.txt").write_bytes(b"a\r\nb\r\n")
        tools_rw.apply_changes(self.root, self.patch({"path": "w.txt", "old": "a\nb", "new": "a\nc"}), 1000)
        self.assertEqual((self.root / "w.txt").read_bytes(), b"a\r\nc\r\n")


class TestUndo(Base):
    def test_undo_reverts_in_reverse_order_and_removes_created_files(self) -> None:
        create = ("ApplyPatch", {"path": "new.py", "old": "", "new": "n\n"})
        session = self.session(calls(PATCH, create), {"content": "fin"})
        self.turn(session, ["y", "y"])
        self.assertIn("new.py", self.command(session, "/undo"))
        self.assertFalse((self.root / "new.py").exists())
        self.command(session, "/undo")
        self.assertEqual(self.text(), "x = 1\ny = 1\n")
        self.assertIn("Nothing to undo", self.command(session, "/undo"))

    def test_undo_does_not_overwrite_later_edits(self) -> None:
        session = self.session(calls(PATCH), {"content": "fin"})
        self.turn(session, ["y"])
        (self.root / "a.py").write_text("travail de l'utilisateur\n", encoding="utf-8")
        self.assertIn("refused", self.command(session, "/undo"))
        self.assertEqual(self.text(), "travail de l'utilisateur\n")


    def test_patch_that_wrote_nothing_is_not_undoable(self) -> None:
        session = self.session(calls(PATCH), {"content": "fin"})

        def edit_then_approve() -> str:
            (self.root / "a.py").write_text("x = 1  # édité pendant la question\n", encoding="utf-8")
            return "y"

        self.turn(session, edit_then_approve)
        self.assertEqual((session.undo_stack, self.records()[0]["status"]), ([], "error"))


class TestRunTest(Base):
    def test_only_allowlisted_commands_inside_root(self) -> None:
        allow = tools_rw.DEFAULT_ALLOWLIST
        for command in ("python3 -c 'print(1)'", "bash -c ls", "python3 -m unittest discover -s ..",
                        "python3 -m unittest discover -s /tmp", "python3 -m unittest discover -s/tmp",
                        "python3 -m unittest --locals=1", "python3 -m unittest '", ""):
            with self.subTest(command=command), self.assertRaises(tools_ro.ToolError):
                tools_rw.plan_test(self.root, {"command": command}, allow)
        command = {"command": "python3 -m unittest discover -s . -p 'test_*.py' -v"}
        self.assertEqual(tools_rw.plan_test(self.root, command, allow)[-1], "-v")

    def test_exit_code_output_and_log(self) -> None:
        (self.root / "test_x.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test(self):\n        self.fail('raté')\n",
            encoding="utf-8",
        )
        self.turn(self.session(calls(TEST), {"content": "fin"}), ["y"])
        record = self.records()[0]
        self.assertEqual((record["tool_name"], record["approved"], record["exit_code"], record["status"]),
                         ("RunTest", True, 1, "ok"))
        self.assertIn("raté", self.fake.payloads[1]["messages"][-1]["content"])

    def test_timeout_and_truncation(self) -> None:
        argv = ["python3", "-c", "import time; print('a' * 500, flush=True); time.sleep(30)"]
        code, report = tools_rw.run_test(self.root, argv, timeout=1, max_chars=100)
        self.assertIsNone(code)
        self.assertIn("[début tronqué]", report)
        self.assertLess(len(report), 300)


class TestSession(Base):
    def test_status(self) -> None:
        out = self.command(self.session(flags=("--num-ctx", "2048")), "/status")
        for expected in ("read-only", cli.compiler.MODEL, "abc (verified)", "num_ctx : 8192", str(self.log)):
            self.assertIn(expected, out)

    def test_diff_and_help(self) -> None:
        session = self.session()
        self.assertIn("?? a.py", self.command(session, "/diff"))
        self.assertIn("/undo", self.command(session, "/help"))
        with redirect_stdout(io.StringIO()):
            self.assertFalse(session.command("/exit"))

    def test_forced_final_needs_verification(self) -> None:
        session = self.session(calls(("Glob", {"pattern": "*"})), {"content": "partiel"}, flags=("--max-steps", "2"))
        self.assertEqual(self.turn(session), ("forced_final", "partiel"))
        self.assertIs(self.records()[-1]["needs_verification"], True)
        self.assertNotIn("tools", self.fake.payloads[1])
        self.assertIs(self.fake.payloads[0]["truncate"], False)

    def test_history_is_kept_between_turns(self) -> None:
        session = self.session({"content": "un"}, {"content": "deux"})
        self.turn(session)
        self.turn(session)
        self.assertEqual([m["role"] for m in self.fake.payloads[1]["messages"]],
                         ["system", "user", "assistant", "user"])

    def test_repl_survives_ctrl_c(self) -> None:
        session = self.session()
        session.send = mock.Mock(side_effect=[KeyboardInterrupt, {"content": "encore là"}])
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=["a", KeyboardInterrupt, "b", "/exit"]):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                session.repl()
        self.assertIn("encore là", out.getvalue())
        self.assertEqual([r["status"] for r in self.records()], ["interrupted", "final"])

    def test_prompt_mode(self) -> None:
        out = io.StringIO()
        with mock.patch("compile.chat", return_value={"content": "réponse"}):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = cli.main(["--root", str(self.root), "--prompt", "q", "--digest", "",
                                 "--log-dir", str(self.tmp / "logs2")])
        self.assertEqual((code, out.getvalue()), (0, "réponse\n"))
        self.assertEqual(len(list((self.tmp / "logs2").glob("cli-*.jsonl"))), 1)


class TestTerminalUI(Base):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def test_help_and_commands_match_ui_term(self) -> None:
        session = self.session()
        self.assertIn("Tab", cli.HELP)
        self.assertIn("Ctrl+C", cli.HELP)
        for name in ui_term.COMMANDS:
            with self.subTest(command=name):
                self.assertIn(name, cli.HELP)
                out = self.command(session, name)
                self.assertNotIn("Unknown command", out)

    def test_partial_command_suggests_without_executing(self) -> None:
        create = ("ApplyPatch", {"path": "new.py", "old": "", "new": "n\n"})
        session = self.session(calls(create), {"content": "fin"})
        self.turn(session, ["y"])
        out_slash = self.command(session, "/")
        self.assertEqual(out_slash, ui_term.banner(list(ui_term.COMMANDS)) + "\n")
        out_st = self.command(session, "/st")
        self.assertIn("/status", out_st)
        self.assertNotIn("num_ctx :", out_st)
        out_un = self.command(session, "/un")
        self.assertIn("/undo", out_un)
        self.assertEqual(len(session.undo_stack), 1)
        self.assertTrue((self.root / "new.py").exists())
        self.assertIn("Unknown command", self.command(session, "/zzz"))

    def test_splash_skipped_for_prompt_no_splash_and_non_tty(self) -> None:
        cases = (
            ("prompt", ["--prompt", "q"], True, True),
            ("no_splash", ["--no-splash"], True, True),
            ("non_tty_stdin", [], False, True),
            ("non_tty_stderr", [], True, False),
            ("empty_digest", ["--digest", ""], True, True),
        )
        for label, flags, stdin_tty, stderr_tty in cases:
            with self.subTest(label=label):
                stdin = FakeTTY() if stdin_tty else io.StringIO()
                stderr = FakeTTY() if stderr_tty else io.StringIO()
                argv = ["--root", str(self.root), "--log-dir", str(self.tmp / f"logs-{label}"), *flags]
                with (
                    mock.patch.object(sys, "stdin", stdin),
                    mock.patch.object(sys, "stderr", stderr),
                    mock.patch.object(sys, "stdout", io.StringIO()),
                    mock.patch("ui_term.splash") as splash,
                    mock.patch("ui_term.setup_readline"),
                    mock.patch("compile.verify_digest", return_value=None) as verify,
                    mock.patch("compile.chat", return_value={"content": "ok"}),
                    mock.patch("builtins.input", side_effect=["/exit"]),
                ):
                    code = cli.main(argv)
                self.assertEqual(code, 0)
                splash.assert_not_called()
                verify.assert_called_once()

    def test_repl_with_ttys_uses_splash_and_prints_pending_warning_once(self) -> None:
        def fake_splash(check, on_done, stream, **_kwargs):
            self.assertIs(stream, stderr)
            on_done(check())
            return True

        stderr = FakeTTY()
        stdout = FakeTTY()
        prompts: list[str] = []

        def fake_input(prompt: str) -> str:
            prompts.append(prompt)
            return "/status" if len(prompts) == 1 else "/exit"

        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stdin", FakeTTY()),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(sys, "stderr", stderr),
            mock.patch("ui_term.splash", side_effect=fake_splash) as splash,
            mock.patch("ui_term.setup_readline") as setup_rl,
            mock.patch("compile.verify_digest", return_value="digest inattendu") as verify,
            mock.patch("ui_term.read_line", side_effect=fake_input),
        ):
            code = cli.main(["--root", str(self.root), "--log-dir", str(self.tmp / "logs-tty")])
        self.assertEqual(code, 0)
        splash.assert_called_once()
        setup_rl.assert_called_once()
        verify.assert_called_once()
        self.assertEqual(prompts, ["\n" + ui_term.PROMPT, "\n" + ui_term.PROMPT])
        self.assertEqual(stderr.getvalue().count("digest inattendu"), 1)
        self.assertIn(ui_term.STYLES["warning"], stderr.getvalue())
        self.assertIn(ui_term.STYLES["read-only"] + "read-only" + ui_term.RESET, stdout.getvalue())
        self.assertIn(ui_term.STYLES["warning"] + "digest  : digest inattendu" + ui_term.RESET, stdout.getvalue())

    def test_pending_warning_printed_once_before_prompt(self) -> None:
        session = self.session()
        session.pending_warning = "attention tardive"
        err = io.StringIO()
        with (
            mock.patch("builtins.input", side_effect=["/clear", "/exit"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            session.repl()
        self.assertEqual(err.getvalue().count("attention tardive"), 1)
        self.assertIsNone(session.pending_warning)

    def test_no_color_flag_disables_colors_on_tty(self) -> None:
        stderr = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stderr", stderr),
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch("compile.verify_digest", return_value=None),
            mock.patch("compile.chat", return_value={"content": "ok"}),
        ):
            code = cli.main([
                "--root", str(self.root), "--prompt", "q", "--digest", "",
                "--no-color", "--log-dir", str(self.tmp / "logs-nc"),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(os.environ.get("NO_COLOR"), "1")
            cli.note("alerte", "error")
        self.assertNotIn("\033[", stderr.getvalue())

    def test_note_neutralises_escapes_before_colouring_and_styles(self) -> None:
        stderr = FakeTTY()
        with mock.patch.dict(os.environ, self.clean_env(), clear=True), mock.patch.object(sys, "stderr", stderr):
            cli.note("a\x1b[2K\rb", "error")
        out = stderr.getvalue()
        self.assertEqual(out, f"{ui_term.STYLES['error']}a\\x1b[2K\\rb{ui_term.RESET}\n")

        session = self.session(calls(PATCH, ("Glob", {"pattern": "*"})), {"content": "fin"}, flags=())
        stderr2 = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stderr", stderr2),
        ):
            session.turn("go")
        trace = stderr2.getvalue()
        self.assertIn(f"{ui_term.STYLES['dim']}[1] ApplyPatch", trace)
        self.assertIn(f"{ui_term.STYLES['error']}    blocked:", trace)
        self.assertIn(f"{ui_term.STYLES['dim']}[cli] ", trace)

    def test_mode_and_status_colors_on_tty(self) -> None:
        session = self.session()
        stdout = FakeTTY()
        with mock.patch.dict(os.environ, self.clean_env(), clear=True), mock.patch.object(sys, "stdout", stdout):
            session.command("/mode workspace-write")
            session.command("/status")
        out = stdout.getvalue()
        self.assertIn(f"{ui_term.STYLES['workspace-write']}workspace-write{ui_term.RESET}", out)
        self.assertIn(f"{ui_term.STYLES['ok']}digest  : abc (verified){ui_term.RESET}", out)

    def test_piped_run_contains_no_escape_byte(self) -> None:
        proc = subprocess.run(
            ["python3", "cli.py", "--root", str(self.root), "--digest", "",
             "--log-dir", str(self.tmp / "logs-pipe")],
            input="/help\n/st\n/mode workspace-write\n/status\n/exit\n",
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertNotIn("\x1b", proc.stdout)
        self.assertNotIn("\x1b", proc.stderr)


class TestChatFastPath(Base):
    def test_is_chat_whitelist_examples(self) -> None:
        truthy = (
            "hello", "Bonjour !", "salut, ça va ?", "ok merci", "?", "???", " ? ",
            "D’accord", "d'accord", "hi", "hey", "bonsoir", "coucou", "merci beaucoup",
            "thanks", "thank you", "okay", "super", "parfait", "bye", "au revoir", "hello…",
        )
        falsy = (
            "", "   ", "ok vas-y", "oui", "hello.py", "bonjour, lis cli.py",
            "merci de corriger le bug", "audit", "okapi", "ok/merci", "!, .",
        )
        for text in truthy:
            with self.subTest(text=text, expected=True):
                self.assertTrue(cli.is_chat(text))
        for text in falsy:
            with self.subTest(text=text, expected=False):
                self.assertFalse(cli.is_chat(text))

    def test_chat_makes_single_toolless_call_and_ignores_tool_calls(self) -> None:
        reply = {
            "content": "Bonjour !",
            "tool_calls": [{"function": {"name": "Glob", "arguments": {"pattern": "**/*"}}}],
        }
        session = self.session(reply, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(session.turn("hello"), ("final", "Bonjour !"))
        self.assertEqual(len(self.fake.payloads), 1)
        payload = self.fake.payloads[0]
        self.assertNotIn("tools", payload)
        self.assertIs(payload["think"], False)
        self.assertIs(payload["truncate"], False)
        self.assertEqual(payload["messages"][0], {"role": "system", "content": cli.CHAT_SYSTEM})
        self.assertEqual(payload["messages"][-1], {"role": "user", "content": "hello"})
        self.assertNotIn(cli.agent.LAST_TURN, json.dumps(payload))
        self.assertEqual([r["tool_name"] for r in self.records()], [None])
        self.assertEqual(self.records()[0]["status"], "final")

    def test_chat_empty_and_model_error_and_history(self) -> None:
        session = self.session({"content": "Salut !"}, {"content": "De rien !"}, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(session.turn("hello"), ("final", "Salut !"))
            self.assertEqual(session.turn("merci"), ("final", "De rien !"))
        self.assertEqual(
            [m["role"] for m in self.fake.payloads[1]["messages"]],
            ["system", "user", "assistant", "user"],
        )

        empty_session = self.session({"content": "   "}, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(empty_session.turn("hello"), ("empty_answer", ""))

        err_session = self.session(flags=())
        err_session.send = mock.Mock(side_effect=cli.compiler.CompileError("boom"))
        with redirect_stderr(self.err):
            self.assertEqual(err_session.turn("hello"), ("model_error", "boom"))
        self.assertEqual(
            [(r["step"], r["status"]) for r in self.records()[-2:]],
            [(1, "model_error"), (0, "model_error")],
        )

    def test_think_flag_and_mutual_exclusion(self) -> None:
        session = self.session({"content": "Bonjour !"}, flags=("--think",))
        with redirect_stderr(self.err):
            self.assertEqual(session.turn("hello"), ("final", "Bonjour !"))
        self.assertIs(self.fake.payloads[0]["think"], True)

        tech = self.session({"content": "ok"}, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(tech.turn("lis cli.py"), ("final", "ok"))
        self.assertIn("tools", self.fake.payloads[0])
        self.assertIs(self.fake.payloads[0]["think"], True)

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            cli.main(["--root", str(self.root), "--think", "--no-think"])
        self.assertEqual(stop.exception.code, 2)

    def test_run_and_agent_prefixes_in_repl_and_prompt(self) -> None:
        for prefix in ("/run", "/agent"):
            with self.subTest(mode="repl", prefix=prefix):
                session = self.session({"content": "réponse"}, flags=())
                out = io.StringIO()
                with (
                    mock.patch("builtins.input", side_effect=[f"{prefix} hello", prefix, f"{prefix}   ", "/exit"]),
                    redirect_stdout(out),
                    redirect_stderr(io.StringIO()),
                ):
                    session.repl()
                self.assertEqual(len(self.fake.payloads), 1)
                self.assertIn("tools", self.fake.payloads[0])
                self.assertEqual(self.fake.payloads[0]["messages"][-1], {"role": "user", "content": "hello"})
                self.assertEqual(session.history[0], {"role": "user", "content": "hello"})
                self.assertIn("réponse", out.getvalue())
                self.assertEqual(out.getvalue().count(f"Usage: {prefix} <request>"), 2)

            with self.subTest(mode="prompt", prefix=prefix):
                fake = FakeOllama({"content": "ok"})
                out = io.StringIO()
                with (
                    mock.patch("compile.chat", side_effect=fake),
                    redirect_stdout(out),
                    redirect_stderr(io.StringIO()),
                ):
                    code = cli.main([
                        "--root", str(self.root), "--prompt", f"{prefix} hello",
                        "--digest", "", "--log-dir", str(self.tmp / f"logs-{prefix[1:]}"),
                    ])
                self.assertEqual((code, out.getvalue()), (0, "ok\n"))
                self.assertIn("tools", fake.payloads[0])
                self.assertEqual(fake.payloads[0]["messages"][-1], {"role": "user", "content": "hello"})

            with self.subTest(mode="empty_prompt", prefix=prefix):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                    cli.main(["--root", str(self.root), "--prompt", prefix, "--digest", ""])
                self.assertEqual(stop.exception.code, 2)

        session = self.session(flags=())
        self.assertIn("Unknown command: /runner", self.command(session, "/runner x"))
        self.assertEqual(len(self.fake.payloads), 0)


class TestReadGuardrail(Base):
    def test_two_missing_reads_same_dir_across_steps_force_final(self) -> None:
        session = self.session(
            calls(("Read", {"path": "sub/a.py"})),
            calls(("Read", {"path": "sub/b.py"})),
            {"content": "synthèse"},
            flags=("--max-steps", "5"),
        )
        self.assertEqual(self.turn(session), ("forced_final", "synthèse"))
        self.assertEqual(len(self.fake.payloads), 3)
        self.assertNotIn("tools", self.fake.payloads[2])
        self.assertEqual(self.fake.payloads[2]["messages"][-1]["content"], cli.agent.LAST_TURN)
        self.assertNotIn("Grep", self.fake.payloads[1]["messages"][-1]["content"])

    def test_glob_between_missing_reads_does_not_reset(self) -> None:
        session = self.session(
            calls(("Read", {"path": "sub/a.py"})),
            calls(("Glob", {"pattern": "*.py"})),
            calls(("Read", {"path": "sub/b.py"})),
            {"content": "synthèse"},
            flags=("--max-steps", "6"),
        )
        self.assertEqual(self.turn(session), ("forced_final", "synthèse"))
        self.assertNotIn("tools", self.fake.payloads[3])

    def test_two_missing_reads_in_same_message_finish_calls_then_force_final(self) -> None:
        session = self.session(
            calls(("Read", {"path": "sub/a.py"}), ("Read", {"path": "sub/b.py"}), ("Read", {"path": "a.py"})),
            {"content": "synthèse"},
            flags=("--max-steps", "5"),
        )
        self.assertEqual(self.turn(session), ("forced_final", "synthèse"))
        tool_msgs = [m for m in self.fake.payloads[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 3)
        self.assertNotIn("tools", self.fake.payloads[1])

    def test_identical_missing_reads_force_final_instead_of_repeated_error(self) -> None:
        for replies in (
            (calls(("Read", {"path": "sub/a.py"})), calls(("Read", {"path": "sub/a.py"})), {"content": "synthèse"}),
            (calls(("Read", {"path": "sub/a.py"}), ("Read", {"path": "sub/a.py"})), {"content": "synthèse"}),
        ):
            with self.subTest(steps=len(replies)):
                session = self.session(*replies, flags=("--max-steps", "5"))
                self.assertEqual(self.turn(session), ("forced_final", "synthèse"))
                self.assertNotIn("tools", self.fake.payloads[-1])

    def test_different_dirs_and_successful_read_reset_counter(self) -> None:
        session = self.session(
            calls(("Read", {"path": "d1/a.py"})),
            calls(("Read", {"path": "d2/b.py"})),
            calls(("Read", {"path": "a.py"})),
            calls(("Read", {"path": "d2/c.py"})),
            {"content": "ok"},
            flags=("--max-steps", "6"),
        )
        self.assertEqual(self.turn(session), ("final", "ok"))
        for payload in self.fake.payloads:
            self.assertIn("tools", payload)

    def test_max_steps_reached_makes_no_extra_call(self) -> None:
        session = self.session(
            calls(("Read", {"path": "sub/a.py"}), ("Read", {"path": "sub/b.py"})),
            {"content": "ne doit pas être appelé"},
            flags=("--max-steps", "1"),
        )
        self.assertEqual(self.turn(session), ("max_steps", ""))
        self.assertEqual(len(self.fake.payloads), 1)

    def test_other_repeated_error_does_not_cancel_forced_synthesis(self) -> None:
        bad = ("Grep", {"pattern": "x", "path": "absent"})
        session = self.session(
            calls(("Read", {"path": "sub/a.py"}), ("Read", {"path": "sub/b.py"}), bad, bad),
            {"content": "synthèse"},
        )
        self.assertEqual(self.turn(session), ("forced_final", "synthèse"))

    def test_repeated_error_unchanged_for_other_errors(self) -> None:
        (self.root / "dir").mkdir()
        bad = calls(("Read", {"path": "dir"}))
        session = self.session(bad, bad, {"content": "jamais"}, flags=("--max-steps", "5"))
        self.assertEqual(self.turn(session), ("repeated_error", ""))
        self.assertEqual(len(self.fake.payloads), 2)


class TestThinking(Base):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def waiting_tty(self) -> tuple[FakeTTY, threading.Event]:
        frame_written = threading.Event()

        class WaitingTTY(FakeTTY):
            def write(self, s: str) -> int:
                count = super().write(s)
                if s.startswith("\r") and s != "\r\033[K":
                    frame_written.set()
                return count

        return WaitingTTY(), frame_written

    def wait_no_new_threads(self, before: set[int | None], timeout: float = 2.0) -> list[threading.Thread]:
        deadline = time.monotonic() + timeout
        alive: list[threading.Thread] = []
        while time.monotonic() < deadline:
            alive = [t for t in threading.enumerate() if t.ident not in before and t.is_alive()]
            if not alive:
                break
            time.sleep(0.01)
        return alive

    def test_start_stop_erases_and_stops_thread(self) -> None:
        stream, frame_written = self.waiting_tty()
        before = {t.ident for t in threading.enumerate()}
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((20, 24))),
        ):
            with ui_term.Thinking(stream, "une étiquette très longue pour le terminal"):
                self.assertTrue(frame_written.wait(2.0))
            snapshot = stream.getvalue()
        self.assertEqual(self.wait_no_new_threads(before), [])
        self.assertEqual(stream.getvalue(), snapshot)
        self.assertTrue(snapshot.endswith("\r\033[K"))
        frames = [part for part in snapshot.split("\r") if part and part != "\033[K"]
        self.assertTrue(frames)
        for frame in frames:
            self.assertTrue(frame.endswith("\033[K"))
            self.assertLessEqual(len(frame[:-3]), 19)

    def test_write_error_stops_thread_silently(self) -> None:
        for exc_type in (OSError, ValueError):
            with self.subTest(exc_type=exc_type):
                failed = threading.Event()
                before = {t.ident for t in threading.enumerate()}

                class BrokenTTY(FakeTTY):
                    def write(self, s: str) -> int:
                        if s != "\r\033[K":
                            failed.set()
                        raise exc_type("cassé")

                with mock.patch.dict(os.environ, self.clean_env(), clear=True):
                    with ui_term.Thinking(BrokenTTY()):
                        self.assertTrue(failed.wait(2.0))
                self.assertEqual(self.wait_no_new_threads(before), [])

    def test_keyboard_interrupt_clears_before_trace(self) -> None:
        stderr, frame_written = self.waiting_tty()
        stdout = io.StringIO()
        session = self.session(flags=())

        def interrupted_send(_payload: dict) -> dict:
            self.assertTrue(frame_written.wait(2.0))
            raise KeyboardInterrupt

        session.send = interrupted_send
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stderr", stderr),
            redirect_stdout(stdout),
        ):
            self.assertEqual(session.turn("fais"), ("interrupted", ""))
        self.assertEqual(stdout.getvalue(), "")
        out = stderr.getvalue()
        self.assertIn("thinking…", out)
        clear_idx = out.rfind("\r\033[K")
        trace_idx = out.find("[cli]")
        self.assertGreaterEqual(clear_idx, 0)
        self.assertGreater(trace_idx, clear_idx)
        self.assertEqual(out[clear_idx:trace_idx], f"\r\033[K{ui_term.STYLES['warning']}")

    def test_compile_error_clears_line(self) -> None:
        for prompt in ("hello", "fais"):
            with self.subTest(prompt=prompt):
                stderr, frame_written = self.waiting_tty()
                session = self.session(flags=())

                def failing_send(_payload: dict) -> dict:
                    self.assertTrue(frame_written.wait(2.0))
                    raise cli.compiler.CompileError("boom")

                session.send = failing_send
                with (
                    mock.patch.dict(os.environ, self.clean_env(), clear=True),
                    mock.patch.object(sys, "stderr", stderr),
                ):
                    self.assertEqual(session.turn(prompt), ("model_error", "boom"))
                out = stderr.getvalue()
                clear_idx = out.rfind("\r\033[K")
                trace_idx = out.find("[cli]")
                self.assertGreaterEqual(clear_idx, 0)
                self.assertGreater(trace_idx, clear_idx)
                self.assertEqual(out[clear_idx:trace_idx], f"\r\033[K{ui_term.STYLES['warning']}")

    def test_disabled_for_non_tty_no_color_and_no_splash(self) -> None:
        cases = (
            ("non_tty", io.StringIO, {}, (), False),
            ("no_color", FakeTTY, {"NO_COLOR": "1"}, (), False),
            ("no_splash", FakeTTY, {}, ("--no-splash",), True),
        )
        for label, factory, extra_env, flags, allow_esc in cases:
            with self.subTest(label=label):
                stderr = factory()
                session = self.session({"content": "ok"}, flags=flags)
                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.object(sys, "stderr", stderr),
                    mock.patch("threading.Thread") as thread_cls,
                ):
                    self.assertEqual(session.turn("hello"), ("final", "ok"))
                thread_cls.assert_not_called()
                out = stderr.getvalue()
                self.assertNotIn("thinking…", out)
                if not allow_esc:
                    self.assertNotIn("\033", out)

    def test_step_label_for_agent_and_absent_for_chat(self) -> None:
        cases = (
            ("agent", "fais", ("--max-steps", "4"), "thinking… step 1/4", True),
            ("chat", "hello", (), "thinking…", False),
        )
        for label, prompt, flags, expected, has_step in cases:
            with self.subTest(label=label):
                stderr, frame_written = self.waiting_tty()
                session = self.session(flags=flags)

                def waiting_send(_payload: dict) -> dict:
                    self.assertTrue(frame_written.wait(2.0))
                    return {"content": "ok"}

                session.send = waiting_send
                with (
                    mock.patch.dict(os.environ, self.clean_env(), clear=True),
                    mock.patch.object(sys, "stderr", stderr),
                ):
                    self.assertEqual(session.turn(prompt), ("final", "ok"))
                out = stderr.getvalue()
                self.assertIn(expected, out)
                if not has_step:
                    self.assertNotIn("step", out)
                self.assertIn("\r\033[K", out)

    def test_stderr_erase_precedes_stdout_reply(self) -> None:
        events: list[tuple[str, str]] = []
        frame_written = threading.Event()

        class RecordingTTY(FakeTTY):
            def write(self, s: str) -> int:
                events.append(("stderr", s))
                if s.startswith("\r") and s != "\r\033[K":
                    frame_written.set()
                return super().write(s)

        class RecordingStdout(io.StringIO):
            def write(self, s: str) -> int:
                events.append(("stdout", s))
                return super().write(s)

        stderr = RecordingTTY()
        stdout = RecordingStdout()
        stdout_during_spinner: list[str] = []
        session = self.session(flags=())

        def fake_send(_payload: dict) -> dict:
            self.assertTrue(frame_written.wait(2.0))
            stdout_during_spinner.extend(s for stream, s in events if stream == "stdout")
            return {"content": "réponse"}

        session.send = fake_send
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stderr", stderr),
            redirect_stdout(stdout),
        ):
            session._reply("fais")

        self.assertEqual(stdout_during_spinner, [])
        erase_idx = max(i for i, (stream, s) in enumerate(events) if stream == "stderr" and s == "\r\033[K")
        reply_idx = min(i for i, (stream, s) in enumerate(events) if stream == "stdout" and "réponse" in s)
        self.assertLess(erase_idx, reply_idx)


class TestSlashMenu(Base):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def test_read_line_disabled_for_non_tty_and_no_color(self) -> None:
        cases = (
            ("non_tty_stdin", io.StringIO, FakeTTY, {}, {}),
            ("non_tty_stdout", FakeTTY, io.StringIO, {}, {}),
            ("no_color", FakeTTY, FakeTTY, {"NO_COLOR": "1"}, {}),
            ("term_dumb", FakeTTY, FakeTTY, {"TERM": "dumb"}, {}),
            ("no_prompt_toolkit", FakeTTY, FakeTTY, {}, {"prompt_toolkit": None}),
        )
        for label, stdin_cls, stdout_cls, extra_env, modules in cases:
            with self.subTest(label=label):
                stdout = stdout_cls()
                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.dict(sys.modules, modules),
                    mock.patch.object(sys, "stdin", stdin_cls()),
                    mock.patch.object(sys, "stdout", stdout),
                    mock.patch("builtins.input", return_value="ok") as mock_input,
                ):
                    self.assertEqual(ui_term.read_line("\n" + ui_term.PROMPT), "ok")
                mock_input.assert_called_once_with("\n" + ui_term.PROMPT)
                self.assertEqual(stdout.getvalue(), "")


class TestReadToolsAndCompression(Base):
    """Tests for path guard, Clock, EnvInfo, Outline, and output compression."""

    def test_is_dotenv_casefolded(self) -> None:
        for parts in ((".env",), (".ENV",), (".Env.local",), ("sub", ".env.prod")):
            with self.subTest(parts=parts, expected=True):
                self.assertTrue(tools_ro.is_dotenv(parts))
        for parts in ((), ("a.py",), (".envrc",), ("foo.env",), ("sub", "env")):
            with self.subTest(parts=parts, expected=False):
                self.assertFalse(tools_ro.is_dotenv(parts))

    def test_dotenv_and_in_root_symlinks_are_blocked_or_hidden(self) -> None:
        (self.root / ".env").write_text("SECRET_TOKEN=xyz\n", encoding="utf-8")
        (self.root / ".env.local").write_text("LOCAL_TOKEN=abc\n", encoding="utf-8")
        (self.root / "env_link").symlink_to(self.root / ".env")
        (self.root / "a_link.py").symlink_to(self.root / "a.py")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "real.py").write_text("marqueur = 1\n", encoding="utf-8")
        (self.root / "sub_link").symlink_to(self.root / "sub")
        (self.root / "sub_env_dir").mkdir()
        (self.root / "sub_env_dir" / "nested_link").symlink_to(self.root / ".env")

        for tool_name, args in (
            ("Read", {"path": ".env"}),
            ("Read", {"path": ".ENV"}),
            ("Read", {"path": ".env.local"}),
            ("Read", {"path": "env_link"}),
            ("Read", {"path": "a_link.py"}),
            ("Read", {"path": "sub_link/real.py"}),
            ("Grep", {"pattern": "SECRET_TOKEN", "path": ".env"}),
            ("Grep", {"pattern": "SECRET_TOKEN", "path": "env_link"}),
            ("Grep", {"pattern": "marqueur", "path": "sub_link"}),
            ("Glob", {"pattern": "*", "path": "sub_link"}),
            ("Outline", {"path": ".env"}),
            ("Outline", {"path": "a_link.py"}),
        ):
            with self.subTest(tool=tool_name, args=args), self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
                tools_ro.run_tool(self.root, list(tools_ro.TOOLS), tool_name, args, 2000)

        # allow_dotenv allows direct .env but still refuses a symlink to .env
        self.assertEqual(tools_ro.resolve_safe(self.root, ".env", allow_dotenv=True), self.root / ".env")
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            tools_ro.resolve_safe(self.root, "env_link", allow_dotenv=True)

        # Traversals reveal neither .env nor internal symlinks
        self.assertEqual(tools_ro.grep(self.root, 2000, "SECRET_TOKEN"), "(aucune correspondance)")
        self.assertEqual(tools_ro.grep(self.root, 2000, "LOCAL_TOKEN"), "(aucune correspondance)")
        self.assertEqual(tools_ro.grep(self.root, 2000, "marqueur"), "sub/real.py:1: marqueur = 1")
        for pattern in ("**/*", "*", ".*", "sub_link/*", "sub_env_dir/*"):
            with self.subTest(pattern=pattern):
                listed = tools_ro.glob(self.root, 2000, pattern)
                for hidden in (".env", "env_link", "a_link.py", "sub_link", "nested_link"):
                    self.assertNotIn(hidden, listed)

    def test_bench_ai_local_and_logs_skipped_by_default_and_reachable(self) -> None:
        for directory in ("bench", ".ai-local", "logs"):
            (self.root / directory).mkdir()
            (self.root / directory / "note.py").write_text("def marqueur():\n    pass\n", encoding="utf-8")

        listed = tools_ro.glob(self.root, 2000, "**/*")
        found = tools_ro.grep(self.root, 2000, "marqueur")
        outlined = tools_ro.outline(self.root, 2000)
        for directory in ("bench", ".ai-local", "logs"):
            self.assertNotIn(directory, listed)
            self.assertNotIn(directory, found)
            self.assertNotIn(directory, outlined)

        for directory in ("bench", ".ai-local", "logs"):
            with self.subTest(directory=directory):
                self.assertEqual(tools_ro.glob(self.root, 2000, "**/*", directory), f"{directory}/note.py")
                self.assertEqual(tools_ro.glob(self.root, 2000, f"{directory}/**/*"), f"{directory}/note.py")
                self.assertIn(f"{directory}/note.py:1:", tools_ro.grep(self.root, 2000, "marqueur", directory))
                self.assertIn("def marqueur", tools_ro.outline(self.root, 2000, f"{directory}/note.py"))

    def test_clock_and_env_info(self) -> None:
        now_text = tools_ro.clock()
        self.assertRegex(
            now_text,
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z) "
            r"\((?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\)$",
        )

        with mock.patch.dict(os.environ, {"FAKE_API_SECRET": "topsecret123"}):
            info = tools_ro.env_info(self.root, mode="read-only", modele="local")
        lines = dict(line.split(" : ", 1) for line in info.splitlines())
        self.assertEqual(lines["os"], f"{platform.system()} {platform.release()}")
        self.assertEqual(lines["architecture"], platform.machine())
        self.assertEqual(lines["python"], platform.python_version())
        self.assertEqual(lines["racine"], str(self.root))
        self.assertEqual(lines["mode"], "read-only")
        self.assertEqual(lines["modele"], "local")
        self.assertNotIn("FAKE_API_SECRET", info)
        self.assertNotIn("topsecret123", info)
        if platform.node():
            self.assertNotIn(platform.node(), info)
        for user_key in ("USER", "LOGNAME"):
            user = os.environ.get(user_key)
            if user and len(user) > 3 and user not in str(self.root):
                self.assertNotIn(user, info)

    def test_outline_python_typescript_and_directory(self) -> None:
        (self.root / "mod.py").write_text(
            "import os\n"
            "from pathlib import Path\n\n"
            "class Service:\n"
            "    def start(self):\n"
            "        def nested_in_method():\n"
            "            pass\n"
            "    async def stop(self):\n"
            "        pass\n\n"
            "async def fetch():\n"
            "    def nested_in_func():\n"
            "        pass\n",
            encoding="utf-8",
        )
        py_out = tools_ro.outline(self.root, 2000, "mod.py")
        for expected in (
            "1: import os",
            "2: from pathlib import Path",
            "4: class Service",
            "5:   def start",
            "8:   async def stop",
            "11: async def fetch",
        ):
            self.assertIn(expected, py_out)
        self.assertNotIn("nested_in_method", py_out)
        self.assertNotIn("nested_in_func", py_out)

        (self.root / "app.ts").write_text(
            "import { x } from './x';\n"
            "export interface User { id: string }\n"
            "type Id = string;\n"
            "enum Role { Admin }\n"
            "class Store {}\n"
            "function helper() {}\n"
            "export const run = async (id: Id): Promise<void> => {\n"
            "  const inner = () => 1;\n"
            "};\n"
            "const localArrow = (n: number) => n + 1;\n",
            encoding="utf-8",
        )
        ts_out = tools_ro.outline(self.root, 2000, "app.ts")
        for expected in (
            "1: import { x } from './x';",
            "2: export interface User",
            "3: type Id = string;",
            "4: enum Role { Admin }",
            "5: class Store {}",
            "6: function helper() {}",
            "7: export const run = async",
            "10: const localArrow = (n: number) => n + 1;",
        ):
            self.assertIn(expected, ts_out)
        self.assertNotIn("inner", ts_out)

        (self.root / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
        (self.root / "bin.py").write_bytes(b"\x00\x01\x02")
        (self.root / "notes.md").write_text("# titre\n", encoding="utf-8")
        full_dir_out = tools_ro.outline(self.root, 4000)
        for expected in ("a.py:", "mod.py:", "app.ts:", "bad.py:", "(syntaxe invalide, ligne 1)"):
            self.assertIn(expected, full_dir_out)
        self.assertNotIn("bin.py", full_dir_out)
        self.assertNotIn("notes.md", full_dir_out)

        (self.root / "big.py").write_text("x" * 64, encoding="utf-8")
        with mock.patch.object(tools_ro, "MAX_FILE_BYTES", 20):
            sized_out = tools_ro.outline(self.root, 4000)
        self.assertIn("a.py:", sized_out)
        self.assertNotIn("big.py", sized_out)

        capped = tools_ro.outline(self.root, 40, "mod.py")
        self.assertIn("[tronqué :", capped)

        with self.assertRaisesRegex(tools_ro.ToolError, "non prise en charge"):
            tools_ro.outline(self.root, 2000, "notes.md")

    def test_specs_and_tools_registration(self) -> None:
        self.assertEqual(set(tools_ro.TOOLS), {"Read", "Grep", "Glob", "Outline"})
        for name in ("Clock", "EnvInfo", "Outline"):
            self.assertIn(name, tools_ro.SPECS)
            self.assertEqual(tools_ro.SPECS[name]["function"]["parameters"]["required"], [])
        self.assertEqual(tools_ro.SPECS["Clock"]["function"]["parameters"]["properties"], {})
        self.assertEqual(tools_ro.SPECS["EnvInfo"]["function"]["parameters"]["properties"], {})
        self.assertIn("path", tools_ro.SPECS["Outline"]["function"]["parameters"]["properties"])
        for denied in ("Clock", "EnvInfo"):
            with self.assertRaises(tools_ro.ToolDenied):
                tools_ro.run_tool(self.root, [denied], denied, {}, 1000)

    def test_compress_output_short_long_huge_line_and_mode(self) -> None:
        # Short output: unchanged, no file created
        short = "ligne 1\nligne 2\n"
        short_path = self.tmp / "archive" / "short.log"
        self.assertEqual(tools_ro.compress_output(short, short_path), short)
        self.assertFalse(short_path.exists())
        self.assertFalse(short_path.parent.exists())

        # Long output with errors in the middle
        rows = [f"ligne {i:03d}" for i in range(1, 201)]
        rows[49] = "ERROR: connexion interrompue"
        rows[79] = "échec de la validation"
        rows[109] = "Traceback (most recent call last):"
        rows[129] = "Exception: boom"
        rows[139] = "Fail check"
        rows[149] = "Erreur critique"
        long_text = "\n".join(rows) + "\n"
        long_path = self.tmp / "nested" / "out.log"
        summary = tools_ro.compress_output(long_text, long_path)

        self.assertTrue(long_path.exists())
        self.assertEqual(long_path.read_text(encoding="utf-8"), long_text)
        self.assertEqual(stat.S_IMODE(long_path.stat().st_mode), 0o600)
        self.assertLessEqual(len(summary), 8000)
        lines = summary.splitlines()
        self.assertEqual(
            lines[0],
            f"[compressé : 200 lignes, {len(long_text)} caractères ; sortie complète : {long_path} "
            "(Read avec offset/limit)]",
        )
        self.assertIn("ligne 001", summary)
        self.assertIn("ligne 020", summary)
        self.assertIn("50: ERROR: connexion interrompue", summary)
        self.assertIn("80: échec de la validation", summary)
        self.assertIn("110: Traceback (most recent call last):", summary)
        self.assertIn("130: Exception: boom", summary)
        self.assertIn("140: Fail check", summary)
        self.assertIn("150: Erreur critique", summary)
        self.assertIn("ligne 171", summary)
        self.assertIn("ligne 200", summary)
        self.assertIn("[…]", summary)
        # No duplicates across sections
        self.assertEqual(summary.count("ligne 001"), 1)
        self.assertEqual(summary.count("ligne 200"), 1)
        self.assertEqual(summary.count("ERROR: connexion interrompue"), 1)

        # A single huge line
        huge_line = "A" * 20000
        huge_path = self.tmp / "nested" / "huge.log"
        huge_summary = tools_ro.compress_output(huge_line, huge_path)
        self.assertEqual(huge_path.read_text(encoding="utf-8"), huge_line)
        self.assertLessEqual(len(huge_summary), 8000)
        huge_lines = huge_summary.splitlines()
        self.assertEqual(len(huge_lines), 2)
        self.assertEqual(huge_lines[1], "A" * 300)

        # Many long lines (> 8000 chars potential): head and tail take priority
        wide_rows = [f"{i:03d}:" + ("x" * 400) for i in range(1, 151)]
        wide_path = self.tmp / "nested" / "wide.log"
        wide_summary = tools_ro.compress_output("\n".join(wide_rows), wide_path)
        self.assertLessEqual(len(wide_summary), 8000)
        self.assertTrue(wide_summary.startswith("[compressé : 150 lignes,"))
        self.assertIn("150:" + ("x" * 296), wide_summary)
        self.assertTrue(all(len(line) <= 300 for line in wide_summary.splitlines()[1:]))
        self.assertEqual(re.findall(r"150:", wide_summary), ["150:"])


class TestStateAndGitInspect(Base):
    """Tests for check_target/.ai-local, looks_secret, State, and GitInspect."""

    def test_check_target_refuses_ai_local_and_in_root_symlinks(self) -> None:
        (self.root / ".ai-local").mkdir()
        (self.root / "in_link.py").symlink_to(self.root / "a.py")
        for path in (".ai-local/tasks.json", ".AI-LOCAL/memory.md", "sub/.ai-local/x", "in_link.py"):
            with self.subTest(path=path), self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
                tools_rw.plan_patch(self.root, {"path": path, "old": "", "new": "x"})
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            tools_rw.plan_patch(self.root, {"diff": "--- /dev/null\n+++ b/.ai-local/x\n@@ -0,0 +1 @@\n+x\n"})
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            tools_rw.check_target(self.root, "in_link.py", allow_dotenv=True)
        # plan_test now uses resolve_safe (refuses symlinks and .env)
        (self.root / ".env").write_text("K=1\n", encoding="utf-8")
        for cmd in ("python3 -m unittest discover -s in_link.py", "python3 -m unittest discover -s .env"):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
                tools_rw.plan_test(self.root, {"command": cmd}, tools_rw.DEFAULT_ALLOWLIST)

    def test_looks_secret(self) -> None:
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.sig12345"
        secrets = (
            "password = hunter2",
            "passwd: abc",
            "mot de passe : monsecret",
            "secret=top",
            "token: xyz",
            "api key = 1234",
            '{"api_key": "abc123"}',
            '{"token": "xyz"}',
            "DB_PASSWORD=val",
            "-----BEGIN RSA PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----",
            "sk-12345678abcd",
            "ghp_1234567890abcdef",
            "github_pat_1234567890",
            "AKIAIOSFODNN7EXAMPLE",
            "xoxb-1234-5678-abcd",
            "xoxp-12345678-abcd",
            "Bearer abcdefghijklmnop1234",
            jwt,
        )
        for sample in secrets:
            with self.subTest(sample=sample, expected=True):
                self.assertTrue(tools_rw.looks_secret(sample))
        prose = (
            "le token est lu dans compile.py",
            "Attention : le token est lu dans compile.py",
            "vérifier le mot de passe utilisateur",
            "max_tokens = 100",
            'password = ""',
            "Bearer token",
            "tâche normale sans secret",
        )
        for sample in prose:
            with self.subTest(sample=sample, expected=False):
                self.assertFalse(tools_rw.looks_secret(sample))

    def test_state_persist_false_and_switch_to_true(self) -> None:
        state_dir = self.root / ".ai-local"
        state_dir.mkdir()
        (state_dir / "tasks.json").write_text(
            json.dumps([{"id": 1, "title": "existant", "status": "todo"}]), encoding="utf-8"
        )
        (state_dir / "memory.md").write_text("- 2026-12-01 note initiale\n", encoding="utf-8")

        state = tools_rw.State(self.root)
        self.assertEqual(state.tasks({"action": "list"}, persist=False), "#1 [todo] existant")
        out = state.tasks({"action": "add", "title": "  tâche\n  session  "}, persist=False)
        self.assertEqual(out, "#1 [todo] existant\n#2 [todo] tâche session")
        self.assertFalse((state_dir / ".gitignore").exists())
        disk_tasks = json.loads((state_dir / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(disk_tasks), 1)

        note_line = state.append({"text": "  memo\n session "}, persist=False)
        self.assertRegex(note_line, r"^- \d{4}-\d{2}-\d{2} memo session$")
        self.assertIn("memo session", state.read_notes(persist=False))
        self.assertNotIn("memo session", (state_dir / "memory.md").read_text(encoding="utf-8"))

        # Switching to persist=True: session data is not lost
        self.assertIn("#2 [doing] tâche session", state.tasks({"action": "update", "id": "2", "status": "doing"}, True))
        self.assertEqual((state_dir / ".gitignore").read_text(encoding="utf-8").strip(), "*")
        disk_tasks = json.loads((state_dir / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual([(t["id"], t["status"]) for t in disk_tasks], [(1, "todo"), (2, "doing")])

        state.append({"text": "persistée"}, persist=True)
        disk_notes = (state_dir / "memory.md").read_text(encoding="utf-8")
        self.assertIn("note initiale", disk_notes)
        self.assertIn("memo session", disk_notes)
        self.assertIn("persistée", disk_notes)

    def test_state_persist_false_creates_no_dir(self) -> None:
        state = tools_rw.State(self.root)
        self.assertEqual(state.tasks({"action": "list"}, persist=False), "(aucune tâche)")
        self.assertEqual(state.read_notes(persist=False), "(aucune note)")
        state.tasks({"action": "add", "title": "temporaire"}, persist=False)
        state.append({"text": "éphémère"}, persist=False)
        self.assertFalse((self.root / ".ai-local").exists())

    def test_state_eviction_and_limits(self) -> None:
        state = tools_rw.State(self.root)
        for i in range(1, 31):
            state.tasks({"action": "add", "title": f"t{i}"}, persist=False)
        with self.assertRaisesRegex(tools_ro.ToolError, "30"):
            state.tasks({"action": "add", "title": "trop"}, persist=False)
        state.tasks({"action": "update", "id": 2, "status": "done"}, persist=False)
        state.tasks({"action": "update", "id": 5, "status": "done"}, persist=False)
        out = state.tasks({"action": "add", "title": "t31"}, persist=False)
        self.assertNotIn("#2 [done]", out)
        self.assertIn("#5 [done]", out)
        self.assertIn("#31 [todo] t31", out)
        self.assertEqual(len(out.splitlines()), 30)

        for i in range(1, 55):
            state.append({"text": f"n{i}"}, persist=False)
        notes = state.read_notes(persist=False).splitlines()
        self.assertEqual(len(notes), 50)
        self.assertTrue(notes[0].endswith(" n5"))
        self.assertTrue(notes[-1].endswith(" n54"))

    def test_state_refuses_secrets_bad_args_symlinks_and_corrupt_json(self) -> None:
        state = tools_rw.State(self.root)
        secret = "sk-supersecret123456"
        with self.assertRaises(tools_ro.ToolError) as task_err:
            state.tasks({"action": "add", "title": f"clé {secret}"}, persist=True)
        self.assertNotIn(secret, str(task_err.exception))
        with self.assertRaises(tools_ro.ToolError) as note_err:
            state.append({"text": f"clé {secret}"}, persist=True)
        self.assertNotIn(secret, str(note_err.exception))
        self.assertFalse((self.root / ".ai-local").exists())

        for bad_args in (
            {"action": "list", "extra": 1},
            {"action": "delete"},
            {"action": "add", "title": "   "},
            {"action": "add", "title": "x" * 201},
            {"action": "update", "id": True, "status": "done"},
            {"action": "update", "id": "abc", "status": "done"},
            {"action": "update", "id": 1, "status": "autre"},
        ):
            with self.subTest(args=bad_args), self.assertRaises(tools_ro.ToolError):
                state.tasks(bad_args, persist=False)
        for bad_note in ({}, {"text": 1}, {"text": "x", "extra": 1}, {"text": "   "}, {"text": "x" * 301}):
            with self.subTest(note=bad_note), self.assertRaises(tools_ro.ToolError):
                state.append(bad_note, persist=False)

        # Corrupt tasks.json file is preserved
        state_dir = self.root / ".ai-local"
        state_dir.mkdir()
        corrupt = b"{pas du json"
        (state_dir / "tasks.json").write_bytes(corrupt)
        corrupt_state = tools_rw.State(self.root)
        with self.assertRaises(tools_ro.ToolError):
            corrupt_state.tasks({"action": "list"}, persist=True)
        with self.assertRaises(tools_ro.ToolError):
            corrupt_state.tasks({"action": "add", "title": "ne doit pas écraser"}, persist=True)
        self.assertEqual((state_dir / "tasks.json").read_bytes(), corrupt)

        # Symlink inside .ai-local and symlinked .ai-local dir are refused
        (state_dir / "tasks.json").unlink()
        outside = self.tmp / "outside.json"
        outside.write_text("[]", encoding="utf-8")
        (state_dir / "tasks.json").symlink_to(outside)
        with self.assertRaisesRegex(tools_ro.ToolError, "symbolique"):
            tools_rw.State(self.root).tasks({"action": "list"}, persist=False)

        other_root = self.tmp / "other"
        other_root.mkdir()
        (other_root / ".ai-local").symlink_to(state_dir)
        with self.assertRaisesRegex(tools_ro.ToolError, "symbolique"):
            tools_rw.State(other_root).read_notes(persist=False)

    def test_git_inspect(self) -> None:
        self.assertIn("?? a.py", tools_rw.git_inspect(self.root, {"op": "status"}))
        self.assertEqual(tools_rw.git_inspect(self.root, {"op": "diff"}), "(rien à signaler)")
        subprocess.run(["git", "-C", str(self.root), "add", "a.py"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "init"],
            check=True,
        )
        self.assertIn("init", tools_rw.git_inspect(self.root, {"op": "log"}))
        self.assertEqual(tools_rw.git_inspect(self.root, {"op": "status"}), "(rien à signaler)")
        (self.root / "a.py").write_text("x = 2\n", encoding="utf-8")
        self.assertIn("a.py", tools_rw.git_inspect(self.root, {"op": "diff"}))

        for bad in ({"op": "show"}, {"op": "status", "extra": "x"}, {}, "status"):
            with self.subTest(bad=bad), self.assertRaises(tools_ro.ToolError):
                tools_rw.git_inspect(self.root, bad)
        non_git = self.tmp / "nogit"
        non_git.mkdir()
        with self.assertRaises(tools_ro.ToolError):
            tools_rw.git_inspect(non_git, {"op": "status"})


class TestMcpClient(Base):
    """Tests for MCP config, allowlist, and stdio protocol (modern, legacy, silent)."""

    def write_script(self, name: str, body: str) -> Path:
        path = self.tmp / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_load_mcp_config_validation(self) -> None:
        cfg_path = self.tmp / "mcp.json"
        valid = {"servers": {"demo": {"command": [sys.executable, "-c", "pass"], "tools": ["ping"]}}}
        cfg_path.write_text(json.dumps(valid), encoding="utf-8")
        loaded = tools_rw.load_mcp_config(cfg_path, self.root)
        self.assertEqual(loaded["demo"]["tools"], ["ping"])

        # Config under root (or symlink pointing into root) is refused
        in_root = self.root / "mcp.json"
        in_root.write_text(json.dumps(valid), encoding="utf-8")
        link_to_root = self.tmp / "mcp_link.json"
        link_to_root.symlink_to(in_root)
        for path in (in_root, link_to_root):
            with self.subTest(path=path), self.assertRaisesRegex(tools_ro.ToolError, "root"):
                tools_rw.load_mcp_config(path, self.root)

        bad_configs = (
            {"servers": {}, "extra": 1},
            {"servers": {"*": {"command": ["x"], "tools": ["t"]}}},
            {"servers": {"s": {"command": ["x"], "tools": ["*"]}}},
            {"servers": {"s": {"command": ["x"], "tools": ["read_*"]}}},
            {"servers": {"s": {"command": [], "tools": ["t"]}}},
            {"servers": {"s": {"command": ["x"], "tools": []}}},
            {"servers": {"s": {"command": [123], "tools": ["t"]}}},
            {"servers": {"s": {"command": ["x"], "tools": ["t"], "env": {}}}},
        )
        for bad in bad_configs:
            with self.subTest(bad=bad):
                cfg_path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(tools_ro.ToolError):
                    tools_rw.load_mcp_config(cfg_path, self.root)

    def test_plan_mcp_allowlist_and_specs(self) -> None:
        with self.assertRaisesRegex(tools_ro.ToolDenied, "McpCall désactivé"):
            tools_rw.plan_mcp({}, {"server": "s", "tool": "t"})
        servers = {"demo": {"command": ["x"], "tools": ["ping"]}}
        self.assertEqual(tools_rw.plan_mcp(servers, {"server": "demo", "tool": "ping"}), ("demo", "ping", {}))
        self.assertEqual(
            tools_rw.plan_mcp(servers, {"server": "demo", "tool": "ping", "arguments": {"n": 1}}),
            ("demo", "ping", {"n": 1}),
        )
        with self.assertRaises(tools_ro.ToolDenied):
            tools_rw.plan_mcp(servers, {"server": "other", "tool": "ping"})
        with self.assertRaises(tools_ro.ToolDenied):
            tools_rw.plan_mcp(servers, {"server": "demo", "tool": "ping2"})
        with self.assertRaises(tools_ro.ToolError):
            tools_rw.plan_mcp(servers, {"server": "demo", "tool": "ping", "arguments": []})
        with self.assertRaises(tools_ro.ToolError):
            tools_rw.plan_mcp(servers, {"server": "demo", "tool": "ping", "extra": 1})

        self.assertEqual(set(tools_rw.SPECS), {"ApplyPatch", "RunTest", "McpCall"})
        self.assertEqual(
            set(tools_rw.STATE_SPECS), {"TaskState", "MemoryRead", "MemoryAppend", "GitInspect"}
        )
        self.assertEqual(tools_rw.STATE_SPECS["TaskState"]["function"]["parameters"]["properties"]["id"]["type"],
                         "integer")
        self.assertEqual(
            tools_rw.STATE_SPECS["TaskState"]["function"]["parameters"]["properties"]["action"]["enum"],
            ["list", "add", "update"],
        )
        self.assertEqual(
            tools_rw.SPECS["McpCall"]["function"]["parameters"]["properties"]["arguments"]["type"], "object"
        )
        self.assertNotIn("McpCall", self.session().tools())

    def test_mcp_call_modern_protocol_and_filtering(self) -> None:
        script = self.write_script(
            "mcp_modern.py",
            """import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    if method == "server/discover":
        print("pas du json", flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/log", "params": {}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "method": "server/ping"}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": 999, "result": {}}), flush=True)
        assert req["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"supportedVersions": ["2026-07-28"]}}
        print(json.dumps(resp), flush=True)
    elif method == "tools/call":
        assert req["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        env_keys = sorted(os.environ.keys())
        text = f"{req['params']['name']}:{req['params']['arguments']['x']}:{','.join(env_keys)}"
        resp = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {"content": [{"type": "text", "text": text}, {"type": "image", "data": "abc"}]},
        }
        print(json.dumps(resp), flush=True)
""",
        )
        with mock.patch.dict(os.environ, {**os.environ, "TOP_SECRET_ENV": "ne_doit_pas_passer"}):
            result = tools_rw.mcp_call([sys.executable, str(script)], "echo", {"x": 42}, self.root, timeout=5)
        self.assertIn("echo:42:", result)
        self.assertIn("[contenu image ignoré]", result)
        self.assertNotIn("TOP_SECRET_ENV", result)

    def test_mcp_call_legacy_fallback(self) -> None:
        script = self.write_script(
            "mcp_legacy.py",
            """import json, sys
seen = []
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    seen.append(method)
    if method == "server/discover":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32601, "message": "inconnu"}}),
              flush=True)
    elif method == "initialize":
        assert req["params"]["protocolVersion"] == "2025-11-25"
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-11-25"}}),
              flush=True)
    elif method == "notifications/initialized":
        continue
    elif method == "tools/call":
        assert seen == ["server/discover", "initialize", "notifications/initialized", "tools/call"]
        assert "_meta" not in req["params"]
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": "ok"}]}}),
              flush=True)
""",
        )
        self.assertEqual(tools_rw.mcp_call([sys.executable, str(script)], "ping", {}, self.root, timeout=5), "ok")

    def test_mcp_call_silent_timeout_kills_process(self) -> None:
        pid_file = self.tmp / "silent.pid"
        script = self.write_script(
            "mcp_silent.py",
            f"""import os, pathlib, sys, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
sys.stdout.write("{{")
sys.stdout.flush()
time.sleep(30)
""",
        )
        with self.assertRaisesRegex(tools_ro.ToolError, "Délai MCP"):
            tools_rw.mcp_call([sys.executable, str(script)], "ping", {}, self.root, timeout=0.6)
        pid = int(pid_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_mcp_call_errors_and_size_limit(self) -> None:
        err_script = self.write_script(
            "mcp_err.py",
            """import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if req.get("method") == "server/discover":
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"supportedVersions": ["2026-07-28"]}}
    else:
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"isError": True,
                "content": [{"type": "text", "text": "E" * 900}]}}
    print(json.dumps(resp), flush=True)
""",
        )
        with self.assertRaises(tools_ro.ToolError) as err:
            tools_rw.mcp_call([sys.executable, str(err_script)], "boom", {}, self.root, timeout=5)
        self.assertLessEqual(len(str(err.exception)), 500)

        # JSON-RPC error truncated to 500 chars and size limit exceeded
        rpc_err_script = self.write_script(
            "mcp_rpc_err.py",
            """import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if req.get("method") == "server/discover":
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"supportedVersions": ["2026-07-28"]}}
    else:
        resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32000, "message": "X" * 900}}
    print(json.dumps(resp), flush=True)
""",
        )
        with self.assertRaises(tools_ro.ToolError) as rpc_err:
            tools_rw.mcp_call([sys.executable, str(rpc_err_script)], "boom", {}, self.root, timeout=5)
        self.assertLessEqual(len(str(rpc_err.exception)), 500)

        with mock.patch.object(tools_rw, "MCP_MAX_BYTES", 200):
            with self.assertRaisesRegex(tools_ro.ToolError, "4 Mo"):
                tools_rw.mcp_call([sys.executable, str(err_script)], "boom", {}, self.root, timeout=5)

        with self.assertRaises(tools_ro.ToolError):
            tools_rw.mcp_call(["/commande/inexistante/mcp"], "boom", {}, self.root, timeout=5)


class TestFactsFastPath(Base):
    """Tests for the Clock/EnvInfo fast path and anchoring rule."""

    def test_fast_facts_positive_and_negative(self) -> None:
        clock_prompts = (
            "quelle heure est-il ?",
            "quel jour sommes-nous ?",
            "on est quel jour ?",
            "quelle est la date d'aujourd'hui ?",
            "date",
            "what time is it?",
            "Bonjour, quelle heure est-il ? merci",
            "salut, quelle est la date d'aujourd'hui, svp ?",
        )
        env_prompts = (
            "quel OS ?",
            "quelle version de python ?",
            "quel modèle utilises-tu ?",
            "dans quel dossier es-tu ?",
            "environnement",
            "Hello, quel OS ? thanks",
            "bonsoir, quelle version de python, s'il te plaît ?",
        )
        negative_prompts = (
            "à quelle date a été ajouté cli.py ?",
            "quelle heure dans logs/ ?",
            "date.py",
            "quelle version de python dans pyproject.toml ?",
            "bonjour",
            "?",
            "",
            "lis cli.py",
        )
        for text in clock_prompts:
            with self.subTest(text=text, expected="Clock"):
                self.assertEqual(cli.fast_facts(text), "Clock")
        for text in env_prompts:
            with self.subTest(text=text, expected="EnvInfo"):
                self.assertEqual(cli.fast_facts(text), "EnvInfo")
        for text in negative_prompts:
            with self.subTest(text=text, expected=None):
                self.assertIsNone(cli.fast_facts(text))

    def test_clock_and_env_fast_path_payload_and_single_call(self) -> None:
        reply = {
            "content": "Données lues.",
            "tool_calls": [{"function": {"name": "Glob", "arguments": {"pattern": "**/*"}}}],
        }
        clock_session = self.session(reply, flags=())
        with mock.patch("tools_ro.clock", return_value="2027-01-01T12:00:00+01:00 (vendredi)"):
            with redirect_stderr(self.err):
                self.assertEqual(clock_session.turn("quelle heure est-il ?"), ("final", "Données lues."))
        self.assertEqual(len(self.fake.payloads), 1)
        payload = self.fake.payloads[0]
        self.assertNotIn("tools", payload)
        self.assertIs(payload["think"], False)
        sys_msg = payload["messages"][0]["content"]
        self.assertIn("2027-01-01T12:00:00+01:00 (vendredi)", sys_msg)
        self.assertIn("uniquement", sys_msg)
        self.assertEqual([r["tool_name"] for r in self.records()], [None])

        subprocess.run(["git", "-C", str(self.root), "checkout", "-qb", "demo-branch"], check=True)
        env_session = self.session(reply, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(env_session.turn("quel OS ?"), ("final", "Données lues."))
        self.assertEqual(len(self.fake.payloads), 1)
        env_payload = self.fake.payloads[0]
        self.assertNotIn("tools", env_payload)
        self.assertIs(env_payload["think"], False)
        env_sys = env_payload["messages"][0]["content"]
        self.assertIn(platform.python_version(), env_sys)
        self.assertIn("mode : read-only", env_sys)
        self.assertIn(f"modèle : {cli.compiler.MODEL}", env_sys)
        self.assertIn("branche git : demo-branch", env_sys)

        think_session = self.session({"content": "ok"}, flags=("--think",))
        with redirect_stderr(self.err):
            self.assertEqual(think_session.turn("date"), ("final", "ok"))
        self.assertIs(self.fake.payloads[0]["think"], True)

    def test_run_forces_loop_on_fast_facts_and_system_anchor(self) -> None:
        session = self.session({"content": "boucle"}, flags=())
        with redirect_stderr(self.err):
            self.assertEqual(session.turn("quelle heure est-il ?", force_agent=True), ("final", "boucle"))
        self.assertIn("tools", self.fake.payloads[0])
        sys_prompt = self.fake.payloads[0]["messages"][0]["content"]
        self.assertIn("Clock", sys_prompt)
        self.assertIn("EnvInfo", sys_prompt)
        self.assertIn("GitInspect", sys_prompt)
        self.assertIn("bench/", sys_prompt)
        self.assertIn("logs/", sys_prompt)


class TestHooksAndState(Base):
    """Tests for pre_tool/post_tool hooks, RunTest compression, secrets, archives, and local state."""

    def test_run_test_long_output_compressed_and_exact_log_readable(self) -> None:
        (self.root / "test_big.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_big(self):\n"
            "        for i in range(1, 201):\n"
            "            print(f'LIGNE_{i:03d}_OK')\n"
            "        print('MARQUEUR_FINAL_UNIQUE')\n",
            encoding="utf-8",
        )
        cmd = ("RunTest", {"command": "python3 -m unittest test_big"})
        # 1st call: RunTest; 2nd: Read on exact log; 3rd: Read on sibling file (refused)
        log_file = self.log.with_suffix("") / "001-RunTest.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        sibling = log_file.parent / "sibling.log"
        sibling.write_text("SECRET_SIBLING\n", encoding="utf-8")

        session = self.session(
            calls(cmd),
            calls(("Read", {"path": str(log_file), "offset": 195, "limit": 10})),
            calls(("Read", {"path": str(sibling)})),
            {"content": "fini"},
            flags=("--approval-mode", "workspace-write", "--yes"),
        )
        with mock.patch.object(tools_rw, "run_test", wraps=tools_rw.run_test) as spy:
            self.assertEqual(self.turn(session)[0], "final")
        self.assertEqual(spy.call_args.args[3], cli.RUN_TEST_MAX_CHARS)

        # Compressed output is sent to the model and printed on stderr
        test_msg = self.fake.payloads[1]["messages"][-1]["content"]
        self.assertIn("[compressé :", test_msg)
        self.assertIn(str(log_file), test_msg)
        self.assertNotIn("LIGNE_100_OK", test_msg)
        self.assertIn("[compressé :", self.err.getvalue())
        self.assertNotIn("LIGNE_100_OK", self.err.getvalue())

        # Full file exists and Read on exact path succeeds without archive prefix
        self.assertTrue(log_file.exists())
        full = log_file.read_text(encoding="utf-8")
        self.assertIn("LIGNE_100_OK", full)
        self.assertIn("MARQUEUR_FINAL_UNIQUE", full)
        read_msg = self.fake.payloads[2]["messages"][-1]["content"]
        self.assertIn("LIGNE_195_OK", read_msg)
        self.assertIn("MARQUEUR_FINAL_UNIQUE", read_msg)
        self.assertNotIn("archive :", read_msg)

        # A sibling path outside root is refused
        sibling_msg = self.fake.payloads[3]["messages"][-1]["content"]
        self.assertIn("refusé", sibling_msg)
        self.assertNotIn("SECRET_SIBLING", sibling_msg)

        # A symlink pointing to the compressed log is refused
        link_to_log = self.root / "log_link.log"
        link_to_log.symlink_to(log_file)
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            session.pre_tool("Read", {"path": str(link_to_log)}, session.tools())

    def test_pre_tool_refuses_dotenv_and_symlink_for_read(self) -> None:
        (self.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.root / "link.py").symlink_to(self.root / "a.py")
        session = self.session(flags=("--approval-mode", "workspace-write", "--allow-dotenv"))
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            session.pre_tool("Read", {"path": ".env"}, session.tools())
        with self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
            session.pre_tool("Read", {"path": "link.py"}, session.tools())
        # --allow-dotenv allows ApplyPatch only
        session.pre_tool("ApplyPatch", {"path": ".env", "old": "SECRET=1", "new": "SECRET=2"}, session.tools())
        with self.assertRaises(tools_ro.ToolError):
            session.pre_tool("Read", "pas-un-objet", session.tools())
        with self.assertRaises(tools_ro.ToolDenied):
            session.pre_tool("OutilInconnu", {}, session.tools())

    def test_post_tool_trace_fields_no_output_and_secret_masking(self) -> None:
        sentinel = "SENTINEL_CONTENU_UNIQUE_9876"
        (self.root / "data.txt").write_text(f"{sentinel}\n", encoding="utf-8")
        secret = "sk-verysecret123456"
        session = self.session(
            calls(("Read", {"path": "data.txt"})),
            calls(("MemoryAppend", {"text": f"clé {secret}"})),
            {"content": "ok"},
            flags=("--approval-mode", "workspace-write"),
        )
        self.assertEqual(self.turn(session)[0], "final")
        read_rec, mem_rec, _final = self.records()
        for key in ("step", "tool_name", "args", "status", "duration_ms", "output_chars",
                    "turn", "approval_mode", "approved", "exit_code"):
            self.assertIn(key, read_rec)
        raw_log = self.log.read_text(encoding="utf-8")
        self.assertNotIn(sentinel, raw_log)
        self.assertNotIn(secret, raw_log)
        self.assertNotIn(secret, self.err.getvalue())
        self.assertEqual(mem_rec["args"], "[masked]")
        self.assertIn("[masked]", self.err.getvalue())

    def test_archive_prefix_for_bench_and_logs_not_for_own_compressed_log(self) -> None:
        for directory in ("bench", "logs"):
            (self.root / directory).mkdir()
            (self.root / directory / "old.py").write_text("def x():\n    pass\n", encoding="utf-8")
        # Session log placed inside root/logs/
        own_log_dir = self.root / "logs"
        args = cli.build_parser().parse_args(["--root", str(self.root), "--approval-mode", "workspace-write", "--yes"])
        self.fake = FakeOllama(
            calls(("Read", {"path": "bench/old.py"})),
            calls(("Grep", {"pattern": "def x", "path": "logs"})),
            calls(("Glob", {"pattern": "bench/*.py"})),
            calls(("Outline", {"path": "bench/old.py"})),
            calls(("RunTest", {"command": "python3 -m unittest test_long"})),
            {"content": "fin"},
        )
        (self.root / "test_long.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_l(self):\n"
            "        for i in range(150): print(f'row {i}')\n",
            encoding="utf-8",
        )
        session = cli.Session(args, own_log_dir / "cli-own.jsonl", "abc (verified)", send=self.fake)
        self.assertEqual(self.turn(session)[0], "final")
        for idx in range(1, 5):
            msg = self.fake.payloads[idx]["messages"][-1]["content"]
            self.assertTrue(msg.startswith(cli.ARCHIVE_PREFIX), f"idx={idx}: {msg!r}")

        # Reading own compressed log under root/logs/: no archive prefix
        own_compressed = next(iter(session.compressed_logs))
        res = session.call("Read", {"path": own_compressed})
        res = session.post_tool(9, "Read", {"path": own_compressed}, res, time.monotonic())
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["output"].startswith(cli.ARCHIVE_PREFIX))

    def test_read_only_state_no_ai_local_memory_approval_and_clear(self) -> None:
        session = self.session(
            calls(("TaskState", {"action": "add", "title": "t1"})),
            calls(("MemoryAppend", {"text": "note session"})),
            calls(("MemoryRead", {})),
            {"content": "ok"},
            flags=(),
        )
        # No prompt asked in read-only mode
        self.assertEqual(self.turn(session, answers=[])[0], "final")
        self.assertFalse((self.root / ".ai-local").exists())
        mem_msg = self.fake.payloads[3]["messages"][-1]["content"]
        self.assertTrue(mem_msg.startswith(cli.MEMORY_HEADER))
        self.assertIn("note session", mem_msg)
        # Memory is never injected automatically into the system message
        self.assertNotIn("note session", self.fake.payloads[0]["messages"][0]["content"])

        # /clear keeps tasks and notes
        self.command(session, "/clear")
        self.assertEqual(session.history, [])
        self.assertIn("t1", session.state.tasks({"action": "list"}, persist=False))
        self.assertIn("note session", session.state.read_notes(persist=False))

        # In workspace-write, MemoryAppend asks confirmation while showing the note
        rw_session = self.session(calls(("MemoryAppend", {"text": "note persistante"})), {"content": "ok"})
        self.assertEqual(self.turn(rw_session, answers=["n"])[0], "final")
        self.assertFalse((self.root / ".ai-local").exists())

        rw_session2 = self.session(calls(("MemoryAppend", {"text": "note persistante"})), {"content": "ok"})
        self.assertEqual(self.turn(rw_session2, answers=["y"])[0], "final")
        self.assertIn("note persistante", (self.root / ".ai-local" / "memory.md").read_text(encoding="utf-8"))


class TestSubagent(Base):
    """Tests for the bounded DelegateSubagent subagent."""

    def test_subagent_blocked_on_write_tools_even_in_full_access(self) -> None:
        session = self.session(
            calls(("DelegateSubagent", {"task": "tente de modifier", "max_steps": 2})),
            calls(
                PATCH,
                TEST,
                ("MemoryAppend", {"text": "x"}),
                ("TaskState", {"action": "add", "title": "x"}),
                ("DelegateSubagent", {"task": "récursion"}),
            ),
            {"content": "tout refusé"},
            {"content": "synthèse"},
            flags=("--approval-mode", "full-access", "--yes"),
        )
        session.history = [{"role": "user", "content": "SECRET_HISTORY"}, {"role": "assistant", "content": "ok"}]
        self.assertEqual(self.turn(session)[0], "final")
        self.assertEqual(self.text(), "x = 1\ny = 1\n")

        # Tools strictly limited to SUBAGENT_TOOLS and isolated history
        sub_payload = self.fake.payloads[1]
        self.assertEqual([t["function"]["name"] for t in sub_payload["tools"]], list(cli.SUBAGENT_TOOLS))
        self.assertNotIn("SECRET_HISTORY", json.dumps(sub_payload["messages"]))
        self.assertIn(cli.READ_ONLY_RIGHTS, sub_payload["messages"][0]["content"])
        self.assertIn(cli.ANCHOR_RULE, sub_payload["messages"][0]["content"])

        sub_records = [r for r in self.records() if r.get("subagent") is True]
        self.assertEqual(len(sub_records), 5)
        self.assertTrue(all(r["status"] == "blocked" for r in sub_records))
        # Main turn receives the subagent's final answer
        self.assertEqual(self.fake.payloads[3]["messages"][-1]["content"], "tout refusé")

    def test_subagent_step_limit_quota_and_error_reason(self) -> None:
        # Strict max_steps=1 (1 model call only) and error naming the reason
        s1 = self.session(
            calls(("DelegateSubagent", {"task": "boucle", "max_steps": 1})),
            calls(("Read", {"path": "a.py"})),
            {"content": "parent"},
        )
        self.assertEqual(self.turn(s1)[0], "final")
        self.assertEqual(len(self.fake.payloads), 3)
        sub_result = self.fake.payloads[2]["messages"][-1]["content"]
        self.assertIn("max_steps", sub_result)

        # max_steps=99 is clamped to 4 (3 tool calls + forced_final at step 4)
        s_clamp = self.session(
            calls(("DelegateSubagent", {"task": "quatre max", "max_steps": 99})),
            calls(("Read", {"path": "a.py"})),
            calls(("Read", {"path": "a.py"})),
            calls(("Read", {"path": "a.py"})),
            {"content": "forcé"},
            {"content": "parent"},
        )
        self.assertEqual(self.turn(s_clamp)[0], "final")
        self.assertEqual(len(self.fake.payloads), 6)
        self.assertNotIn("tools", self.fake.payloads[4])
        self.assertEqual(self.fake.payloads[5]["messages"][-1]["content"], "forcé")

        # Quota: max 2 delegations per turn
        self.log.unlink()
        s2 = self.session(
            calls(
                ("DelegateSubagent", {"task": "un", "max_steps": 0}),
                ("DelegateSubagent", {"task": "deux", "max_steps": 99}),
                ("DelegateSubagent", {"task": "trois"}),
            ),
            {"content": "r1"},
            {"content": "r2"},
            {"content": "fin"},
        )
        self.assertEqual(self.turn(s2)[0], "final")
        records = [r for r in self.records() if r["tool_name"] == "DelegateSubagent"]
        self.assertEqual([r["status"] for r in records], ["ok", "ok", "blocked"])

    def test_subagent_counters_isolated_and_keyboard_interrupt(self) -> None:
        session = self.session(
            calls(("Read", {"path": "sub/miss1.py"})),
            calls(("DelegateSubagent", {"task": "lecture"})),
            calls(("Read", {"path": "a.py"})),
            {"content": "sub ok"},
            calls(("Read", {"path": "sub/miss2.py"})),
            {"content": "synthèse"},
            flags=("--max-steps", "6"),
        )
        self.assertEqual(self.turn(session), ("forced_final", "synthèse"))
        self.assertNotIn("tools", self.fake.payloads[-1])

        interrupt_session = self.session(flags=())
        interrupt_session.send = mock.Mock(
            side_effect=[calls(("DelegateSubagent", {"task": "stop"})), KeyboardInterrupt]
        )
        with redirect_stderr(self.err):
            self.assertEqual(interrupt_session.turn("go"), ("interrupted", ""))


class TestMcpIntegration(Base):
    """Integration tests for McpCall and --mcp-config in the CLI."""

    def test_mcp_refused_by_default_and_not_offered(self) -> None:
        for flags in ((), ("--approval-mode", "workspace-write"), ("--approval-mode", "full-access")):
            with self.subTest(flags=flags):
                session = self.session(
                    calls(("McpCall", {"server": "s", "tool": "t"})), {"content": "fin"}, flags=flags
                )
                self.assertNotIn("McpCall", session.tools())
                self.assertEqual(self.turn(session)[0], "final")
                rec = [r for r in self.records() if r["tool_name"] == "McpCall"][-1]
                self.assertEqual(rec["status"], "blocked")
                self.assertIn("McpCall désactivé", rec["error"])

    def test_mcp_allowlisted_denied_and_approved_and_cli_flag(self) -> None:
        cfg_path = self.tmp / "mcp.json"
        cfg = {"servers": {"demo": {"command": ["echo"], "tools": ["ping"]}}}
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        loaded = tools_rw.load_mcp_config(cfg_path, self.root)

        args = cli.build_parser().parse_args([
            "--root", str(self.root), "--approval-mode", "workspace-write", "--test-timeout", "12",
        ])
        self.fake = FakeOllama(
            calls(("McpCall", {"server": "demo", "tool": "ping", "arguments": {"q": "a\x1b[2K\u202e"}})),
            {"content": "refusé"},
        )
        session = cli.Session(args, self.log, "abc (verified)", send=self.fake, mcp=loaded)
        self.assertIn("McpCall", session.tools())
        prompts: list[str] = []

        def fake_ask(question: str) -> bool:
            prompts.append(question)
            return False

        with (
            mock.patch.object(session, "approve", side_effect=fake_ask),
            mock.patch.object(tools_rw, "mcp_call") as spy,
            redirect_stderr(self.err),
        ):
            self.assertEqual(session.turn("appelle mcp")[0], "final")
        spy.assert_not_called()
        self.assertEqual(len(prompts), 1)
        self.assertIn("demo", prompts[0])
        self.assertIn("ping", prompts[0])
        self.assertNotIn("\x1b", prompts[0])
        self.assertNotIn("\u202e", prompts[0])
        self.assertIn("\\u202e", prompts[0])
        rec = [r for r in self.records() if r["tool_name"] == "McpCall"][0]
        self.assertEqual((rec["status"], rec["approved"]), ("denied", False))

        # MCP approval: mcp_call receives --test-timeout
        approved_session = cli.Session(args, self.log, "abc (verified)", send=FakeOllama(
            calls(("McpCall", {"server": "demo", "tool": "ping", "arguments": {"n": 1}})),
            {"content": "ok"},
        ), mcp=loaded)
        with (
            mock.patch.object(approved_session, "approve", return_value=True),
            mock.patch.object(tools_rw, "mcp_call", return_value="pong") as spy,
            redirect_stderr(self.err),
        ):
            self.assertEqual(approved_session.turn("appelle")[0], "final")
        spy.assert_called_once_with(["echo"], "ping", {"n": 1}, self.root, 12.0)

        # Config under root refused by cli.main (exit 2)
        bad_cfg = self.root / "mcp.json"
        bad_cfg.write_text(json.dumps(cfg), encoding="utf-8")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            cli.main(["--root", str(self.root), "--mcp-config", str(bad_cfg), "--prompt", "q", "--digest", ""])
        self.assertEqual(stop.exception.code, 2)

        # Valid config loaded by cli.main
        with (
            mock.patch("compile.chat", return_value={"content": "ok"}),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            code = cli.main([
                "--root", str(self.root), "--mcp-config", str(cfg_path),
                "--prompt", "q", "--digest", "", "--log-dir", str(self.tmp / "logs-mcp"),
            ])
        self.assertEqual(code, 0)


class TestHookDetails(Base):
    def test_session_notes_are_shown_before_being_persisted(self) -> None:
        session = self.session(flags=())
        session.call("MemoryAppend", {"text": "note de lecture"})
        session.mode = "workspace-write"
        with mock.patch.object(session, "approve", return_value=True) as approve:
            session.call("MemoryAppend", {"text": "note suivante"})
            self.assertIn("note de lecture", approve.call_args.args[0])
            session.call("MemoryAppend", {"text": "troisième"})
            self.assertNotIn("note de lecture", approve.call_args.args[0])
        self.assertIn("note de lecture", self.text(".ai-local/memory.md"))

    def test_external_error_text_is_not_logged(self) -> None:
        session = self.session(calls(("McpCall", {"server": "s", "tool": "t"})), {"content": "fin"},
                               flags=("--approval-mode", "full-access"))
        session.mcp = {"s": {"command": ["x"], "tools": ["t"]}}
        with mock.patch.object(tools_rw, "mcp_call", side_effect=tools_ro.ToolError("CONTENU_EXTERNE")):
            self.turn(session)
        self.assertIn("CONTENU_EXTERNE", self.fake.payloads[1]["messages"][-1]["content"])
        self.assertNotIn("CONTENU_EXTERNE", self.log.read_text(encoding="utf-8"))

    def test_archive_prefix_does_not_hide_errors(self) -> None:
        self.turn(self.session(calls(("Read", {"path": "bench/absent.py"})), {"content": "fin"}, flags=()))
        self.assertTrue(self.fake.payloads[1]["messages"][-1]["content"].startswith("Fichier introuvable"))

    def test_outline_survives_a_pathological_file(self) -> None:
        (self.root / "b.py").write_text("x = " + "-" * 100_000 + "1\n", encoding="utf-8")
        (self.root / "c.py").write_text("def f(): pass\n", encoding="utf-8")
        self.assertIn("1: def f", tools_ro.outline(self.root, 4000))


class TestMarkdownOutput(Base):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def test_reply_and_prompt_render_markdown_on_tty_and_keep_raw_jsonl(self) -> None:
        answer = "# Titre\n**gras** et `code` et \x1b[31mrouge\x1b[0m"
        expected = "\033[1mTitre\033[22m\n\033[1mgras\033[22m et \033[36mcode\033[39m et \\x1b[31mrouge\\x1b[0m\n"

        # Session._reply
        session = self.session({"content": answer}, flags=())
        stdout = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stdout", stdout),
            redirect_stderr(self.err),
        ):
            session._reply("question")
        self.assertEqual(stdout.getvalue(), expected)
        self.assertNotIn("\x1b[31m", stdout.getvalue())
        self.assertNotIn("\x1b[0m", stdout.getvalue())
        self.assertEqual(session.history[-1]["content"], answer)
        rec = self.records()[-1]
        self.assertEqual(rec["status"], "final")
        self.assertNotIn("\033[1m", json.dumps(rec))

        # main with --prompt
        log_dir = self.tmp / "logs-md-tty"
        stdout_prompt = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stdout", stdout_prompt),
            mock.patch("compile.chat", return_value={"content": answer}),
            redirect_stderr(io.StringIO()),
        ):
            code = cli.main(["--root", str(self.root), "--prompt", "q", "--digest", "", "--log-dir", str(log_dir)])
        self.assertEqual((code, stdout_prompt.getvalue()), (0, expected))
        log_file = next(log_dir.glob("cli-*.jsonl"))
        raw_log = log_file.read_text(encoding="utf-8")
        self.assertNotIn("\\u001b[1m", raw_log)
        self.assertNotIn("\x1b[1m", raw_log)

    def test_table_answer_renders_boxes_on_tty_and_keeps_raw_history_and_log(self) -> None:
        answer = "| Nom | Note |\n| --- | ---: |\n| **Ada** | 20 |"
        session = self.session({"content": answer}, flags=())
        tty_out = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(COLUMNS="80"), clear=True),
            mock.patch.object(sys, "stdout", tty_out),
            redirect_stderr(io.StringIO()),
        ):
            session._reply("tableau")
        self.assertIn("┌", tty_out.getvalue())
        self.assertIn("│", tty_out.getvalue())
        self.assertIn("└", tty_out.getvalue())
        self.assertNotIn("\033[0m", tty_out.getvalue())
        self.assertEqual(session.history[-1]["content"], answer)
        raw_rec = json.dumps(self.records()[-1])
        self.assertNotIn("┌", raw_rec)
        self.assertNotIn("│", raw_rec)
        self.assertNotIn("\x1b", raw_rec)
        self.assertNotIn("\\u001b", raw_rec)

        plain_out = io.StringIO()
        session2 = self.session({"content": answer}, flags=())
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stdout", plain_out),
            redirect_stderr(io.StringIO()),
        ):
            session2._reply("tableau")
        self.assertEqual(plain_out.getvalue(), answer + "\n")
        self.assertEqual(session2.history[-1]["content"], answer)
        log_raw = self.log.read_text(encoding="utf-8")
        for forbidden in ("┌", "│", "└", "\x1b", "\\u001b"):
            self.assertNotIn(forbidden, log_raw)

    def test_plain_text_for_non_tty_no_color_and_term_dumb(self) -> None:
        answer = "# Titre\n**gras** et `code`"
        cases = (
            ("non_tty", io.StringIO, {}),
            ("no_color", FakeTTY, {"NO_COLOR": "1"}),
            ("term_dumb", FakeTTY, {"TERM": "dumb"}),
        )
        for label, factory, extra_env in cases:
            with self.subTest(label=label):
                out_reply = factory()
                session = self.session({"content": answer}, flags=())
                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.object(sys, "stdout", out_reply),
                    redirect_stderr(io.StringIO()),
                ):
                    session._reply("q")
                self.assertEqual(out_reply.getvalue(), answer + "\n")

                out_prompt = factory()
                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.object(sys, "stdout", out_prompt),
                    mock.patch("compile.chat", return_value={"content": answer}),
                    redirect_stderr(io.StringIO()),
                ):
                    code = cli.main([
                        "--root", str(self.root), "--prompt", "q", "--digest", "",
                        "--log-dir", str(self.tmp / f"logs-md-{label}"),
                    ])
                self.assertEqual((code, out_prompt.getvalue()), (0, answer + "\n"))


class TestLogoStartup(Base):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM", "COLORTERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def test_logo_printed_once_before_splash_and_repl_line(self) -> None:
        stdout = FakeTTY()
        stderr = FakeTTY()
        seen_before_splash: list[str] = []

        def fake_splash(check, on_done, stream, **_kwargs):
            seen_before_splash.append(stdout.getvalue())
            on_done(check())
            return True

        env = self.clean_env(COLORTERM="truecolor")
        with mock.patch.dict(os.environ, env, clear=True):
            expected_logo = ui_term.logo()
            with (
                mock.patch.object(sys, "stdin", FakeTTY()),
                mock.patch.object(sys, "stdout", stdout),
                mock.patch.object(sys, "stderr", stderr),
                mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((41, 24))),
                mock.patch("ui_term.splash", side_effect=fake_splash) as splash,
                mock.patch("ui_term.setup_readline"),
                mock.patch("compile.verify_digest", return_value=None),
                mock.patch("ui_term.read_line", return_value="/exit"),
            ):
                code = cli.main(["--root", str(self.root), "--log-dir", str(self.tmp / "logs-logo")])
        self.assertEqual(code, 0)
        splash.assert_called_once()
        self.assertEqual(seen_before_splash, [expected_logo + "\n"])
        out = stdout.getvalue()
        self.assertEqual(out.count(expected_logo), 1)
        self.assertLess(out.index(expected_logo), out.index("ai-local CLI, mode "))

    def test_logo_independent_of_digest_and_stderr(self) -> None:
        stdout = FakeTTY()
        env = self.clean_env()
        with mock.patch.dict(os.environ, env, clear=True):
            expected_logo = ui_term.logo()
            with (
                mock.patch.object(sys, "stdin", FakeTTY()),
                mock.patch.object(sys, "stdout", stdout),
                mock.patch.object(sys, "stderr", io.StringIO()),
                mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 24))),
                mock.patch("ui_term.splash") as splash,
                mock.patch("ui_term.setup_readline"),
                mock.patch("compile.verify_digest", return_value=None),
                mock.patch("ui_term.read_line", return_value="/exit"),
            ):
                code = cli.main([
                    "--root", str(self.root), "--digest", "", "--log-dir", str(self.tmp / "logs-logo-nodigest"),
                ])
        self.assertEqual(code, 0)
        splash.assert_not_called()
        self.assertEqual(stdout.getvalue().count(expected_logo), 1)

    def test_logo_skipped_when_conditions_not_met(self) -> None:
        cases = (
            ("stdin_non_tty", io.StringIO, FakeTTY, {}, (), 80),
            ("stdout_non_tty", FakeTTY, io.StringIO, {}, (), 80),
            ("no_color_env", FakeTTY, FakeTTY, {"NO_COLOR": "1"}, (), 80),
            ("no_color_empty", FakeTTY, FakeTTY, {"NO_COLOR": ""}, (), 80),
            ("no_color_flag", FakeTTY, FakeTTY, {}, ("--no-color",), 80),
            ("term_dumb", FakeTTY, FakeTTY, {"TERM": "dumb"}, (), 80),
            ("no_splash", FakeTTY, FakeTTY, {}, ("--no-splash",), 80),
            ("prompt", FakeTTY, FakeTTY, {}, ("--prompt", "q"), 80),
            ("narrow_equal", FakeTTY, FakeTTY, {}, (), 40),
            ("narrow_small", FakeTTY, FakeTTY, {}, (), 30),
        )
        for label, stdin_cls, stdout_cls, extra_env, flags, cols in cases:
            with self.subTest(label=label):
                stdout = stdout_cls()
                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.object(sys, "stdin", stdin_cls()),
                    mock.patch.object(sys, "stdout", stdout),
                    mock.patch.object(sys, "stderr", FakeTTY()),
                    mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((cols, 24))),
                    mock.patch("ui_term.splash"),
                    mock.patch("ui_term.setup_readline"),
                    mock.patch("compile.verify_digest", return_value=None),
                    mock.patch("compile.chat", return_value={"content": "ok"}),
                    mock.patch("ui_term.read_line", return_value="/exit"),
                    mock.patch("builtins.input", return_value="/exit"),
                ):
                    code = cli.main([
                        "--root", str(self.root), "--log-dir", str(self.tmp / f"logs-skip-{label}"), *flags,
                    ])
                self.assertEqual(code, 0)
                self.assertNotIn("local agent", stdout.getvalue())


class TestWebFetchIntegration(Base):
    """Integration tests for opt-in WebFetch in the CLI (no real network or DNS)."""

    def test_webfetch_refused_by_default_in_all_modes(self) -> None:
        call = ("WebFetch", {"url": "http://example.com/"})
        for flags in ((), ("--approval-mode", "workspace-write"), ("--approval-mode", "full-access")):
            with self.subTest(flags=flags):
                session = self.session(calls(call), {"content": "fin"}, flags=flags)
                self.assertNotIn("WebFetch", session.tools())
                with (
                    mock.patch.object(tools_net.socket, "getaddrinfo") as dns,
                    mock.patch.object(tools_net.socket, "create_connection") as conn,
                ):
                    self.assertEqual(self.turn(session)[0], "final")
                dns.assert_not_called()
                conn.assert_not_called()
                tool_names = [t["function"]["name"] for t in self.fake.payloads[0]["tools"]]
                self.assertNotIn("WebFetch", tool_names)
                rec = [r for r in self.records() if r["tool_name"] == "WebFetch"][-1]
                self.assertEqual(rec["status"], "blocked")
                self.assertEqual(rec["error"], "WebFetch désactivé : option --allow-net absente.")
                # Even if passed in allowed, pre_tool still denies without --allow-net
                with self.assertRaisesRegex(tools_ro.ToolDenied, "option --allow-net absente"):
                    session.pre_tool("WebFetch", {"url": "http://example.com/"}, ["WebFetch"])

    def test_webfetch_present_in_read_only_without_prompt_and_subagent_never_gets_it(self) -> None:
        sock = FakeSocket(_http_response(headers={"Content-Type": "text/plain"}, body=b"bonjour web"))
        session = self.session(
            calls(("WebFetch", {"url": "http://example.com/"})),
            calls(("DelegateSubagent", {"task": "tente web", "max_steps": 2})),
            calls(("WebFetch", {"url": "http://example.com/"})),
            {"content": "sous-agent fini"},
            {"content": "fin"},
            flags=("--allow-net",),
        )
        self.assertIn("WebFetch", session.tools())
        self.assertNotIn("WebFetch", cli.BASE_TOOLS)
        self.assertNotIn("WebFetch", cli.SUBAGENT_TOOLS)
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            mock.patch.object(tools_net.socket, "create_connection", return_value=sock),
        ):
            self.assertEqual(self.turn(session, answers=[])[0], "final")
        main_tools = [t["function"]["name"] for t in self.fake.payloads[0]["tools"]]
        sub_tools = [t["function"]["name"] for t in self.fake.payloads[2]["tools"]]
        self.assertIn("WebFetch", main_tools)
        self.assertNotIn("WebFetch", sub_tools)
        self.assertIn("bonjour web", self.fake.payloads[1]["messages"][-1]["content"])
        recs = [r for r in self.records() if r["tool_name"] == "WebFetch"]
        self.assertEqual((recs[0]["status"], recs[0]["approved"]), ("ok", None))
        self.assertEqual((recs[1]["status"], recs[1].get("subagent")), ("blocked", True))

    def test_private_ip_and_allowlist_end_to_end(self) -> None:
        # Private IP blocked with no connection attempt
        s_priv = self.session(calls(("WebFetch", {"url": "http://example.com/"})), {"content": "fin"},
                              flags=("--allow-net",))
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo("127.0.0.1")]),
            mock.patch.object(tools_net.socket, "create_connection") as conn,
        ):
            self.assertEqual(self.turn(s_priv)[0], "final")
        conn.assert_not_called()
        rec = [r for r in self.records() if r["tool_name"] == "WebFetch"][-1]
        self.assertEqual(rec["status"], "blocked")
        self.assertIn("127.0.0.1", rec["error"])

        # Allowlist blocks other host and allows subdomain
        sock = FakeSocket(_http_response(headers={"Content-Type": "text/plain"}, body=b"ok doc"))
        s_allow = self.session(
            calls(("WebFetch", {"url": "http://evil.org/"})),
            calls(("WebFetch", {"url": "http://docs.example.com/page"})),
            {"content": "fin"},
            flags=("--allow-net", "--net-domains", "example.com"),
        )
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            mock.patch.object(tools_net.socket, "create_connection", return_value=sock),
        ):
            self.assertEqual(self.turn(s_allow)[0], "final")
        recs = [r for r in self.records() if r["tool_name"] == "WebFetch"][-2:]
        self.assertEqual(recs[0]["status"], "blocked")
        self.assertIn("evil.org", recs[0]["error"])
        self.assertEqual((recs[1]["status"], recs[1]["approved"]), ("ok", None))
        self.assertIn("ok doc", self.fake.payloads[2]["messages"][-1]["content"])

    def test_long_page_compressed_with_0600_archive_and_readable(self) -> None:
        lines = [f"WEB_LINE_{i:03d}" for i in range(1, 201)]
        lines[149] = "WEB_MID_MARKER_UNIQUE"
        body = ("\n".join(lines) + "\n").encode("utf-8")
        sock = FakeSocket(_http_response(headers={"Content-Type": "text/plain"}, body=body))
        archive = self.log.with_suffix("") / "001-WebFetch.log"
        session = self.session(
            calls(("WebFetch", {"url": "http://example.com/long"})),
            calls(("Read", {"path": str(archive), "offset": 151, "limit": 5})),
            {"content": "fin"},
            flags=("--allow-net",),
        )
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            mock.patch.object(tools_net.socket, "create_connection", return_value=sock),
        ):
            self.assertEqual(self.turn(session)[0], "final")
        fetch_msg = self.fake.payloads[1]["messages"][-1]["content"]
        self.assertIn("[compressé :", fetch_msg)
        self.assertIn(str(archive), fetch_msg)
        self.assertNotIn("WEB_MID_MARKER_UNIQUE", fetch_msg)
        self.assertTrue(archive.exists())
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertIn("WEB_MID_MARKER_UNIQUE", archive.read_text(encoding="utf-8"))
        read_msg = self.fake.payloads[2]["messages"][-1]["content"]
        self.assertIn("WEB_MID_MARKER_UNIQUE", read_msg)

    def test_sentinels_from_page_error_and_redirect_absent_from_jsonl(self) -> None:
        page_sentinel = "SENTINEL_PAGE_CONTENT_9911"
        err_sentinel = "SENTINEL_ERROR_DETAIL_8822"
        redir_blocked_sentinel = "SENTINEL_REDIRECT_BLOCKED_7733"
        redir_ok_sentinel = "SENTINEL_REDIRECT_OK_6644"

        # 1) Page sentinel
        sock_page = FakeSocket(_http_response(headers={"Content-Type": "text/plain"}, body=page_sentinel.encode()))
        s1 = self.session(calls(("WebFetch", {"url": "http://example.com/p"})), {"content": "fin"},
                          flags=("--allow-net",))
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            mock.patch.object(tools_net.socket, "create_connection", return_value=sock_page),
        ):
            self.assertEqual(self.turn(s1)[0], "final")

        # 2) Error sentinel
        s2 = self.session(calls(("WebFetch", {"url": "http://example.com/e"})), {"content": "fin"},
                          flags=("--allow-net",))
        with mock.patch.object(cli.tools_net, "web_fetch", side_effect=tools_ro.ToolError(err_sentinel)):
            self.assertEqual(self.turn(s2)[0], "final")
        self.assertIn(err_sentinel, self.fake.payloads[1]["messages"][-1]["content"])

        # 3) Redirect Location sentinel (both blocked cross-host and followed same-host)
        sock_redir_block = FakeSocket(_http_response(
            status=302, reason="Found",
            headers={"Location": f"http://other.example/{redir_blocked_sentinel}"},
            body=b"",
        ))
        sock_redir_ok_1 = FakeSocket(_http_response(
            status=302, reason="Found",
            headers={"Location": f"/{redir_ok_sentinel}"},
            body=b"",
        ))
        sock_redir_ok_2 = FakeSocket(_http_response(headers={"Content-Type": "text/plain"}, body=b"final body"))
        s3 = self.session(
            calls(("WebFetch", {"url": "http://example.com/r1"})),
            calls(("WebFetch", {"url": "http://example.com/r2"})),
            {"content": "fin"},
            flags=("--allow-net",),
        )
        with (
            mock.patch.object(tools_net.socket, "getaddrinfo", return_value=[_addrinfo(PUBLIC_V4)]),
            mock.patch.object(
                tools_net.socket, "create_connection",
                side_effect=[sock_redir_block, sock_redir_ok_1, sock_redir_ok_2],
            ),
        ):
            self.assertEqual(self.turn(s3)[0], "final")

        raw_jsonl = self.log.read_text(encoding="utf-8")
        for sentinel in (page_sentinel, err_sentinel, redir_blocked_sentinel, redir_ok_sentinel):
            self.assertNotIn(sentinel, raw_jsonl)
        err_rec = next(r for r in self.records() if r["tool_name"] == "WebFetch" and r["status"] == "error")
        self.assertEqual(err_rec["error"], "WebFetch failed (details not logged)")

    def test_system_prompts_require_gfm_tables(self) -> None:
        session = self.session({"content": "ok"}, flags=())
        self.turn(session)
        sent = self.fake.payloads[0]["messages"][0]["content"]
        for prompt in (sent, cli.CHAT_SYSTEM, cli.agent.SYSTEM):
            self.assertIn(cli.agent.TABLE_RULE, prompt)

    def test_system_prompt_default_unchanged_and_allow_net_variants(self) -> None:
        self.assertEqual(
            cli.READ_ONLY_RIGHTS,
            "Lecture seule : aucune écriture, exécution ni requête réseau n'est possible.",
        )
        self.assertIn(cli.READ_ONLY_RIGHTS, cli.SUBAGENT_SYSTEM)

        # Default read-only system prompt keeps READ_ONLY_RIGHTS byte-identical
        s_default = self.session({"content": "ok"}, flags=())
        self.turn(s_default)
        default_sys = self.fake.payloads[0]["messages"][0]["content"]
        self.assertIn(cli.READ_ONLY_RIGHTS, default_sys)

        # --allow-net in read-only without allowlist
        s_ro_net = self.session({"content": "ok"}, flags=("--allow-net",))
        self.turn(s_ro_net)
        ro_net_sys = self.fake.payloads[0]["messages"][0]["content"]
        self.assertNotIn(cli.READ_ONLY_RIGHTS, ro_net_sys)
        self.assertNotIn("ni requête réseau", ro_net_sys)
        for phrase in ("WebFetch", "HTTP(S)", "tout hôte public", "seul accès réseau", "non vérifiée", "secret"):
            self.assertIn(phrase, ro_net_sys)

        # --allow-net in workspace-write with allowlist
        s_rw_net = self.session(
            {"content": "ok"},
            flags=("--approval-mode", "workspace-write", "--allow-net", "--net-domains", "example.com,docs.org"),
        )
        self.turn(s_rw_net)
        rw_net_sys = self.fake.payloads[0]["messages"][0]["content"]
        self.assertIn("ApplyPatch", rw_net_sys)
        self.assertIn("example.com, docs.org", rw_net_sys)
        self.assertIn("seul accès réseau", rw_net_sys)
        self.assertIn("non vérifiée", rw_net_sys)

    def test_parser_errors_and_domain_parsing(self) -> None:
        bad_argvs = (
            ["--net-domains", "example.com"],
            ["--net-domains", ""],
            ["--allow-net", "--net-domains", ""],
            ["--allow-net", "--net-domains", "https://example.com"],
            ["--allow-net", "--net-domains", "*.example.com"],
            ["--allow-net", "--net-domains", "127.0.0.1"],
        )
        for bad in bad_argvs:
            with self.subTest(argv=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                cli.main(["--root", str(self.root), *bad])
            self.assertEqual(stop.exception.code, 2)

        with (
            mock.patch("compile.chat", return_value={"content": "ok"}),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            code = cli.main([
                "--root", str(self.root), "--allow-net",
                "--net-domains", "Example.com,a.org", "--net-domains", "b.org",
                "--prompt", "q", "--digest", "", "--log-dir", str(self.tmp / "logs-net"),
            ])
        self.assertEqual(code, 0)

    def test_help_and_status_network_lines(self) -> None:
        self.assertNotIn("WebFetch", ui_term.COMMANDS)
        s_off = self.session(flags=())
        help_out = self.command(s_off, "/help")
        self.assertIn("Tools", help_out)
        self.assertIn("WebFetch", help_out)
        self.assertIn("disabled without --allow-net", help_out)
        self.assertIn("network : disabled (--allow-net required)", self.command(s_off, "/status"))

        s_any = self.session(flags=("--allow-net",))
        self.assertIn("network : WebFetch, any public host", self.command(s_any, "/status"))

        s_dom = self.session(flags=("--allow-net", "--net-domains", "example.com,docs.org", "--net-domains", "b.io"))
        self.assertIn("network : WebFetch, example.com, docs.org, b.io", self.command(s_dom, "/status"))


if __name__ == "__main__":
    unittest.main()
