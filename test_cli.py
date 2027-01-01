"""Tests hors ligne du CLI interactif et des outils d'écriture (Ollama simulé)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import cli
import tools_ro
import tools_rw
import ui_term
from test_agent import calls
from test_compile import FakeOllama
from test_ui_term import FakeTTY

PATCH = ("ApplyPatch", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
TEST = ("RunTest", {"command": "python3 -m unittest"})


class Base(unittest.TestCase):
    """root/ est un dépôt git ; secret.txt est à côté, hors racine."""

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
        return cli.Session(args, self.log, "abc (vérifié)", send=self.fake)

    def turn(self, session: cli.Session, answers: list | None = None) -> tuple[str, str]:
        """Un tour ; `answers` répond aux [y/N], et une question imprévue fait échouer le test."""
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
        self.assertEqual([t["function"]["name"] for t in self.fake.payloads[0]["tools"]], ["Read", "Grep", "Glob"])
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
        self.assertIn("-x = 1", self.err.getvalue())  # le diff est montré avant la question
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
        self.assertIn("?? n/b.py", report)  # vérification git après écriture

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
        self.assertIn("Rien à annuler", self.command(session, "/undo"))

    def test_undo_does_not_overwrite_later_edits(self) -> None:
        session = self.session(calls(PATCH), {"content": "fin"})
        self.turn(session, ["y"])
        (self.root / "a.py").write_text("travail de l'utilisateur\n", encoding="utf-8")
        self.assertIn("refusée", self.command(session, "/undo"))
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
        for expected in ("read-only", cli.compiler.MODEL, "abc (vérifié)", "num_ctx : 8192", str(self.log)):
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
                self.assertNotIn("Commande inconnue", out)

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
        self.assertIn("Commande inconnue", self.command(session, "/zzz"))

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
            mock.patch("builtins.input", side_effect=fake_input),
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
        self.assertIn(f"{ui_term.STYLES['error']}    blocked :", trace)
        self.assertIn(f"{ui_term.STYLES['dim']}[cli] ", trace)

    def test_mode_and_status_colors_on_tty(self) -> None:
        session = self.session()
        stdout = FakeTTY()
        with mock.patch.dict(os.environ, self.clean_env(), clear=True), mock.patch.object(sys, "stdout", stdout):
            session.command("/mode workspace-write")
            session.command("/status")
        out = stdout.getvalue()
        self.assertIn(f"{ui_term.STYLES['workspace-write']}workspace-write{ui_term.RESET}", out)
        self.assertIn(f"{ui_term.STYLES['ok']}digest  : abc (vérifié){ui_term.RESET}", out)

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
                self.assertEqual(out.getvalue().count(f"Usage : {prefix} <demande>"), 2)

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
        self.assertIn("Commande inconnue : /runner", self.command(session, "/runner x"))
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


if __name__ == "__main__":
    unittest.main()
