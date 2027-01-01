"""Offline tests for the ui_term module."""

from __future__ import annotations

import builtins
import importlib.util
import io
import os
import pty
import re
import sys
import termios
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import ui_term

_HAS_PTK = importlib.util.find_spec("prompt_toolkit") is not None


class FakeTTY(io.StringIO):
    """In-memory stream presenting itself as a TTY."""

    def isatty(self) -> bool:
        return True


class TestSuggestionsAndBanner(unittest.TestCase):
    def test_commands_order_and_entries(self) -> None:
        self.assertEqual(
            list(ui_term.COMMANDS),
            ["/help", "/run", "/agent", "/mode", "/status", "/diff", "/undo", "/clear", "/exit"],
        )
        self.assertEqual(ui_term.COMMANDS["/mode"], ("<read-only|workspace-write>", "change approval mode"))

    def test_suggest_filtering(self) -> None:
        self.assertEqual(ui_term.suggest("/"), list(ui_term.COMMANDS))
        self.assertEqual(ui_term.suggest("/s"), ["/status"])
        self.assertEqual(ui_term.suggest("/mode "), ["/mode read-only", "/mode workspace-write"])
        self.assertEqual(ui_term.suggest("/mode w"), ["/mode workspace-write"])
        self.assertEqual(ui_term.suggest("/zzz"), [])
        self.assertEqual(ui_term.suggest("bonjour"), [])
        self.assertEqual(ui_term.suggest(""), [])

    def test_banner_alignment_and_modes(self) -> None:
        text = ui_term.banner(["/help", "/mode"])
        self.assertFalse(text.endswith("\n"))
        self.assertNotIn("\033[", text)
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].index("this help"), lines[1].index("change approval mode"))
        self.assertEqual(ui_term.banner(["/mode read-only", "/mode workspace-write"]),
                         "/mode read-only\n/mode workspace-write")
        self.assertEqual(ui_term.banner([]), "")


class TestColor(unittest.TestCase):
    def test_use_color_rules(self) -> None:
        tty = FakeTTY()
        non_tty = io.StringIO()
        clean = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        with mock.patch.dict(os.environ, {**clean, "TERM": "xterm-256color"}, clear=True):
            self.assertTrue(ui_term.use_color(tty))
            self.assertFalse(ui_term.use_color(non_tty))
        for val in ("", "1"):
            with self.subTest(no_color=val), mock.patch.dict(
                os.environ, {**clean, "NO_COLOR": val, "TERM": "xterm-256color"}, clear=True
            ):
                self.assertFalse(ui_term.use_color(tty))
        with mock.patch.dict(os.environ, {**clean, "TERM": "dumb"}, clear=True):
            self.assertFalse(ui_term.use_color(tty))

    def test_paint_styles_and_multiline(self) -> None:
        tty = FakeTTY()
        clean = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        with mock.patch.dict(os.environ, {**clean, "TERM": "xterm-256color"}, clear=True):
            for style in ("read-only", "workspace-write", "full-access", "ok", "warning", "error", "dim"):
                self.assertIn(style, ui_term.STYLES)
                out = ui_term.paint("ligne 1\nligne 2", style, tty)
                code = ui_term.STYLES[style]
                self.assertEqual(out, f"{code}ligne 1\033[0m\n{code}ligne 2\033[0m")
            self.assertEqual(ui_term.paint("a\n\nb", "ok", tty), "\033[32ma\033[0m\n\n\033[32mb\033[0m")
            with self.assertRaises(KeyError):
                ui_term.paint("x", "inconnu", tty)
        with mock.patch.dict(os.environ, {**clean, "NO_COLOR": "1"}, clear=True):
            self.assertEqual(ui_term.paint("texte", "ok", tty), "texte")
            with self.assertRaises(KeyError):
                ui_term.paint("x", "inconnu", tty)


class TestReadlineAndComplete(unittest.TestCase):
    def test_complete_prefill_and_state(self) -> None:
        self.assertEqual(ui_term.complete("/s", 0), "/status")
        self.assertIsNone(ui_term.complete("/s", 1))
        self.assertIsNone(ui_term.complete("/zzz", 0))
        self.assertEqual(ui_term.complete("/mode w", 0), "/mode workspace-write")
        self.assertEqual(ui_term.complete("/m", 0), "/mode")

    def test_complete_ambiguous_prints_banner(self) -> None:
        out = io.StringIO()
        with mock.patch("readline.get_line_buffer", return_value="/"), redirect_stdout(out):
            self.assertIsNone(ui_term.complete("/", 0))
        printed = out.getvalue()
        self.assertTrue(printed.startswith("\n"))
        self.assertIn(ui_term.banner(list(ui_term.COMMANDS)), printed)
        self.assertTrue(printed.endswith(f"\n{ui_term.PROMPT}/"))

    def test_complete_ambiguous_common_prefix_prefills(self) -> None:
        with mock.patch.dict(ui_term.COMMANDS, {"/foo": ("", "a"), "/foobar": ("", "b")}, clear=True):
            self.assertEqual(ui_term.complete("/f", 0), "/foo")

    def test_setup_readline_skips_non_tty(self) -> None:
        fake_rl = mock.MagicMock()
        with (
            mock.patch.dict(sys.modules, {"readline": fake_rl}),
            mock.patch.object(sys, "stdin", io.StringIO()),
            mock.patch.object(sys, "stdout", FakeTTY()),
        ):
            ui_term.setup_readline()
        fake_rl.set_completer.assert_not_called()
        fake_rl.set_completer_delims.assert_not_called()
        fake_rl.parse_and_bind.assert_not_called()

    def test_setup_readline_binds_by_backend(self) -> None:
        for backend, expected in (("editline", "bind ^I rl_complete"), ("readline", "tab: complete")):
            with self.subTest(backend=backend):
                fake_rl = mock.MagicMock(backend=backend)
                with (
                    mock.patch.dict(sys.modules, {"readline": fake_rl}),
                    mock.patch.object(sys, "stdin", FakeTTY()),
                    mock.patch.object(sys, "stdout", FakeTTY()),
                ):
                    ui_term.setup_readline()
                fake_rl.set_completer_delims.assert_called_once_with("")
                fake_rl.set_completer.assert_called_once_with(ui_term.complete)
                fake_rl.parse_and_bind.assert_called_once_with(expected)

    def test_setup_readline_handles_missing_module(self) -> None:
        with (
            mock.patch.dict(sys.modules, {"readline": None}),
            mock.patch.object(sys, "stdin", FakeTTY()),
            mock.patch.object(sys, "stdout", FakeTTY()),
        ):
            ui_term.setup_readline()


class TestSplash(unittest.TestCase):
    def test_splash_fast_check_respects_min_and_erases(self) -> None:
        stream = FakeTTY()
        results: list[str | None] = []
        started = time.monotonic()
        finished = ui_term.splash(lambda: "ok", results.append, stream, min_s=0.12, max_s=0.5)
        elapsed = time.monotonic() - started
        self.assertTrue(finished)
        self.assertGreaterEqual(elapsed, 0.1)
        self.assertEqual(results, ["ok"])
        output = stream.getvalue()
        self.assertIn("ai-local: checking Ollama…", output)
        self.assertTrue(output.endswith("\r\033[K"))
        self.assertNotIn("\033[?25l", output)

    def test_splash_blocking_check_times_out_and_still_calls_on_done(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        called = threading.Event()
        results: list[str | None] = []

        def slow_check() -> str:
            release.wait()
            return "tardif"

        def on_done(res: str | None) -> None:
            results.append(res)
            called.set()

        stream = FakeTTY()
        started = time.monotonic()
        finished = ui_term.splash(slow_check, on_done, stream, min_s=0.1, max_s=0.25)
        elapsed = time.monotonic() - started
        self.assertFalse(finished)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(stream.getvalue().endswith("\r\033[K"))
        release.set()
        self.assertTrue(called.wait(1.0))
        self.assertEqual(results, ["tardif"])

    def test_splash_exception_passed_to_on_done(self) -> None:
        stream = FakeTTY()
        results: list[str | None] = []

        def failing() -> str | None:
            raise RuntimeError("Ollama injoignable")

        finished = ui_term.splash(failing, results.append, stream, min_s=0.05, max_s=0.4)
        self.assertTrue(finished)
        self.assertEqual(results, ["Ollama injoignable"])
        self.assertTrue(stream.getvalue().endswith("\r\033[K"))

    def test_splash_swallows_keyboard_interrupt_and_erases(self) -> None:
        class InterruptStream(FakeTTY):
            def __init__(self) -> None:
                super().__init__()
                self.interrupted = False

            def write(self, s: str) -> int:
                if not self.interrupted and "\r" in s and "\033[K" not in s:
                    self.interrupted = True
                    raise KeyboardInterrupt
                return super().write(s)

        release = threading.Event()
        self.addCleanup(release.set)
        stream = InterruptStream()
        finished = ui_term.splash(lambda: (release.wait(), None)[1], lambda _: None, stream, min_s=0.1, max_s=0.5)
        self.assertFalse(finished)
        self.assertTrue(stream.getvalue().endswith("\r\033[K"))


class TestMenuRows(unittest.TestCase):
    def test_limits_alignment_active_and_no_signatures(self) -> None:
        names = list(ui_term.COMMANDS)
        rows = ui_term.menu_rows(names, 0)
        self.assertEqual(len(rows), ui_term.MENU_ROWS)
        self.assertEqual([active for active, _ in rows], [True, False, False, False, False, False])
        expected_col = max(len(name) for name in names) + 2
        for name, (_, text) in zip(names, rows):
            desc = ui_term.COMMANDS[name][1]
            self.assertEqual(text.index(desc), expected_col)
            self.assertNotIn("<", text)
            self.assertNotIn("\033[", text)

    def test_scrolls_when_last_selected_and_keeps_global_width(self) -> None:
        names = list(ui_term.COMMANDS)
        rows = ui_term.menu_rows(names, len(names) - 1)
        self.assertEqual(len(rows), ui_term.MENU_ROWS)
        self.assertEqual(sum(active for active, _ in rows), 1)
        self.assertTrue(rows[-1][0])
        self.assertTrue(rows[-1][1].startswith("/exit"))
        expected_col = max(len(name) for name in names) + 2
        self.assertEqual(rows[-1][1].index(ui_term.COMMANDS["/exit"][1]), expected_col)

    def test_modes_have_no_description_and_empty_list(self) -> None:
        self.assertEqual(
            ui_term.menu_rows(["/mode read-only", "/mode workspace-write"], 1),
            [(False, "/mode read-only"), (True, "/mode workspace-write")],
        )
        self.assertEqual(ui_term.menu_rows([], 0), [])


class TestReadLineFallback(unittest.TestCase):
    def clean_env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color", **extra}

    def test_fallback_without_importing_prompt_toolkit(self) -> None:
        cases = (
            ("non_tty_stdin", io.StringIO, FakeTTY, {}),
            ("non_tty_stdout", FakeTTY, io.StringIO, {}),
            ("no_color", FakeTTY, FakeTTY, {"NO_COLOR": "1"}),
            ("term_dumb", FakeTTY, FakeTTY, {"TERM": "dumb"}),
        )
        real_import = builtins.__import__
        for label, stdin_cls, stdout_cls, extra_env in cases:
            with self.subTest(label=label):
                stdout = stdout_cls()
                imported: list[str] = []

                def spy_import(name: str, *args: object, **kwargs: object) -> object:
                    imported.append(name)
                    return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch.dict(os.environ, self.clean_env(**extra_env), clear=True),
                    mock.patch.object(sys, "stdin", stdin_cls()),
                    mock.patch.object(sys, "stdout", stdout),
                    mock.patch("builtins.__import__", side_effect=spy_import),
                    mock.patch("builtins.input", return_value="ok") as mock_input,
                ):
                    self.assertEqual(ui_term.read_line("\n" + ui_term.PROMPT), "ok")
                mock_input.assert_called_once_with("\n" + ui_term.PROMPT)
                self.assertEqual(stdout.getvalue(), "")
                self.assertFalse(any(name.startswith("prompt_toolkit") for name in imported))

    def test_fallback_when_prompt_toolkit_absent(self) -> None:
        stdout = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.dict(sys.modules, {"prompt_toolkit": None}),
            mock.patch.object(sys, "stdin", FakeTTY()),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch("builtins.input", return_value="ok") as mock_input,
        ):
            self.assertEqual(ui_term.read_line("\n" + ui_term.PROMPT), "ok")
        mock_input.assert_called_once_with("\n" + ui_term.PROMPT)
        self.assertEqual(stdout.getvalue(), "")


@unittest.skipUnless(_HAS_PTK, "prompt_toolkit not installed")
class TestReadLinePromptToolkit(unittest.TestCase):
    def setUp(self) -> None:
        self._old_history = ui_term._history
        ui_term._history = None

    def tearDown(self) -> None:
        ui_term._history = self._old_history

    def clean_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
        return {**env, "TERM": "xterm-256color"}

    def _run_keys(self, keys: str, prompt: str = "\n" + ui_term.PROMPT) -> tuple[str, str]:
        from prompt_toolkit.application.current import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        stdout = FakeTTY()
        with (
            mock.patch.dict(os.environ, self.clean_env(), clear=True),
            mock.patch.object(sys, "stdin", FakeTTY()),
            mock.patch.object(sys, "stdout", stdout),
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            pipe.send_text(keys)
            return ui_term.read_line(prompt), stdout.getvalue()

    def test_selection_tab_submenu_escape_plain_and_history(self) -> None:
        cases = (
            ("prefix_enter", "/st\r", "/status"),
            ("down_to_status", "/\x1b[B\x1b[B\x1b[B\x1b[B\r", "/status"),
            ("up_wraps_to_exit", "/\x1b[A\r", "/exit"),
            ("tab_then_enter", "/st\t\r", "/status"),
            ("run_arg", "/ru\rx\r", "/run x"),
            ("mode_submenu", "/mo\r\x1b[B\r", "/mode workspace-write"),
            ("escape_keeps_slash", "/\x1b\r", "/"),
            ("plain_text", "bonjour\r", "bonjour"),
            ("unknown_command", "/zzz\r", "/zzz"),
            ("tab_closed_noop", "bonjour\t\r", "bonjour"),
        )
        for label, keys, expected in cases:
            with self.subTest(label=label):
                result, written = self._run_keys(keys)
                self.assertEqual(result, expected)
                self.assertEqual(written, "\n")

        self.assertEqual(self._run_keys("\x1b[A\r")[0], "bonjour")

    def test_history_walks_past_slash_commands(self) -> None:
        for line in ("premier", "/status", "/exit"):
            self._run_keys(line + "\r")
        self.assertEqual(self._run_keys("\x1b[A" * 3 + "\r")[0], "premier")

    def test_ctrl_c_and_ctrl_d(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self._run_keys("/\x03")
        with self.assertRaises(EOFError):
            self._run_keys("\x04")
        self.assertEqual(self._run_keys("ab\x1b[D\x1b[D\x04\r")[0], "b")

    def test_vt100_cleanup_after_ctrl_c_and_exit(self) -> None:
        from prompt_toolkit.application.current import create_app_session
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output.vt100 import Vt100_Output

        descriptions = [desc for _, desc in ui_term.COMMANDS.values()]
        for label, follow_up, expected_exc in (
            ("ctrl_c", "\x03", KeyboardInterrupt),
            ("exit", "exit\r", None),
        ):
            with self.subTest(label=label):
                menu_drawn = threading.Event()

                class Sink(io.StringIO):
                    def write(self, s: str) -> int:
                        count = super().write(s)
                        if "this help" in self.getvalue():
                            menu_drawn.set()
                        return count

                sink = Sink()
                out = Vt100_Output(sink, lambda: Size(rows=24, columns=80), term="xterm-256color", enable_cpr=False)
                with (
                    mock.patch.dict(os.environ, self.clean_env(), clear=True),
                    mock.patch.object(sys, "stdin", FakeTTY()),
                    mock.patch.object(sys, "stdout", FakeTTY()),
                    create_pipe_input() as pipe,
                    create_app_session(input=pipe, output=out),
                ):
                    def feed() -> None:
                        pipe.send_text("/")
                        menu_drawn.wait(2.0)
                        pipe.send_text(follow_up)

                    sender = threading.Thread(target=feed, daemon=True)
                    sender.start()
                    if expected_exc is not None:
                        with self.assertRaises(expected_exc):
                            ui_term.read_line("\n" + ui_term.PROMPT)
                    else:
                        self.assertEqual(ui_term.read_line("\n" + ui_term.PROMPT), "/exit")
                    sender.join(timeout=2.0)

                self.assertTrue(menu_drawn.is_set())
                raw = sink.getvalue()
                last_clear = max(raw.rfind("\x1b[J"), raw.rfind("\x1b[0J"))
                self.assertGreaterEqual(last_clear, 0)
                tail = raw[last_clear:]
                for desc in descriptions:
                    self.assertNotIn(desc, tail)

    def test_menu_opens_with_existing_history(self) -> None:
        self._run_keys("bonjour\r")
        self.assertEqual(self._run_keys("/\x1b[A\r")[0], "/exit")


class TestThinkingEcho(unittest.TestCase):
    def test_echo_is_off_during_spinner_and_restored_after_interrupt(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        with (
            open(slave) as stdin,
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.dict(os.environ, {**env, "TERM": "xterm-256color"}, clear=True),
        ):
            before = termios.tcgetattr(stdin)
            with self.assertRaises(KeyboardInterrupt), ui_term.Thinking(FakeTTY()):
                self.assertFalse(termios.tcgetattr(stdin)[3] & termios.ECHO)
                raise KeyboardInterrupt
            self.assertEqual(termios.tcgetattr(stdin), before)


class TestRenderMarkdown(unittest.TestCase):
    def test_color_false_returns_text_verbatim(self) -> None:
        raw = "# Titre\n**gras** *it* _it2_ `code`\n- item\n```py\n**x**\n```\n"
        self.assertEqual(ui_term.render_markdown(raw, color=False), raw)
        self.assertEqual(ui_term.render_markdown("", color=False), "")

    def test_render_markdown_multi_backtick_code(self) -> None:
        for raw in ("``a`b``", "**``a`b``**", "```a`b```x"):
            with self.subTest(raw=raw):
                self.assertIn("\033[36ma`b\033[39m", ui_term.render_markdown(raw, color=True))

    def test_inline_styles_and_no_reset_zero(self) -> None:
        self.assertEqual(ui_term.render_markdown("**gras**", color=True), "\033[1mgras\033[22m")
        self.assertEqual(ui_term.render_markdown("*italique*", color=True), "\033[3mitalique\033[23m")
        self.assertEqual(ui_term.render_markdown("_italique_", color=True), "\033[3mitalique\033[23m")
        self.assertEqual(ui_term.render_markdown("`code`", color=True), "\033[36mcode\033[39m")
        combo = ui_term.render_markdown("**gras et *it* et `c`** et _a **b**_", color=True)
        self.assertNotIn("\033[0m", combo)
        self.assertEqual(
            combo,
            "\033[1mgras et \033[3mit\033[23m et \033[36mc\033[39m\033[22m et \033[3ma \033[1mb\033[22m\033[23m",
        )

    def test_inline_code_protects_content_and_works_in_bold(self) -> None:
        self.assertEqual(ui_term.render_markdown("`a*b*c`", color=True), "\033[36ma*b*c\033[39m")
        self.assertEqual(ui_term.render_markdown("`**x**`", color=True), "\033[36m**x**\033[39m")
        self.assertEqual(
            ui_term.render_markdown("**lance `x_y_z` ici**", color=True),
            "\033[1mlance \033[36mx_y_z\033[39m ici\033[22m",
        )
        self.assertEqual(
            ui_term.render_markdown("**a `**` b**", color=True),
            "\033[1ma \033[36m**\033[39m b\033[22m",
        )
        self.assertEqual(
            ui_term.render_markdown("`a` **b**", color=True),
            "\033[36ma\033[39m \033[1mb\033[22m",
        )

    def test_no_false_positives_and_no_multiline_emphasis(self) -> None:
        unchanged = (
            "snake_case_name",
            "__init__",
            "2 * 3 * 4",
            "a*b*c",
            "foo_bar_baz",
            "**",
            "*",
            "_",
            "`",
            "``",
            "***",
            "****",
            "**non fermé",
            "*non fermé",
            "_non fermé",
            "`non fermé",
            "** espace avant**",
            "**espace après **",
            "mot * espace*",
            "*espace *",
            "_ espace_",
            "_espace _",
            "*a\nb*",
            "**a\nb**",
            "_a\nb_",
        )
        for text in unchanged:
            with self.subTest(text=text):
                self.assertEqual(ui_term.render_markdown(text, color=True), text)

    def test_headings(self) -> None:
        for level in range(1, 7):
            with self.subTest(level=level):
                self.assertEqual(
                    ui_term.render_markdown(f"{'#' * level} Titre", color=True),
                    "\033[1mTitre\033[22m",
                )
        self.assertEqual(
            ui_term.render_markdown("## Un **titre** avec `**code**`", color=True),
            "\033[1mUn titre avec \033[36m**code**\033[39m\033[22m",
        )
        self.assertNotIn("\033[22m\033[1m", ui_term.render_markdown("## **A** et **B**", color=True))
        self.assertEqual(ui_term.render_markdown("## **A** et **B**", color=True), "\033[1mA et B\033[22m")
        self.assertEqual(ui_term.render_markdown("#hashtag", color=True), "#hashtag")
        self.assertEqual(ui_term.render_markdown("####### trop", color=True), "####### trop")
        self.assertEqual(ui_term.render_markdown("  # indenté", color=True), "  # indenté")

    def test_bullets(self) -> None:
        self.assertEqual(ui_term.render_markdown("- **gras**", color=True), "• \033[1mgras\033[22m")
        self.assertEqual(ui_term.render_markdown("* `code`", color=True), "• \033[36mcode\033[39m")
        self.assertEqual(ui_term.render_markdown("  - sous _item_", color=True), "  • sous \033[3mitem\033[23m")
        self.assertEqual(ui_term.render_markdown("\t* tab", color=True), "\t• tab")
        self.assertEqual(ui_term.render_markdown("---", color=True), "---")
        self.assertEqual(ui_term.render_markdown("-x", color=True), "-x")

    def test_fenced_code_blocks_and_unclosed(self) -> None:
        block = "avant **a**\n  ```python\n**gras**\n# titre\n- puce\n  ```\naprès _b_"
        self.assertEqual(
            ui_term.render_markdown(block, color=True),
            "avant \033[1ma\033[22m\n"
            "\033[2m  ```python\033[22m\n"
            "**gras**\n# titre\n- puce\n"
            "\033[2m  ```\033[22m\n"
            "après \033[3mb\033[23m",
        )
        nested = "````md\n```\n```py\n``` \n````\n*ok*"
        self.assertEqual(
            ui_term.render_markdown(nested, color=True),
            "\033[2m````md\033[22m\n"
            "```\n```py\n``` \n"
            "\033[2m````\033[22m\n"
            "\033[3mok\033[23m",
        )
        unclosed = "```py\n**gras**\n- puce\n# titre"
        rendered = ui_term.render_markdown(unclosed, color=True)
        self.assertEqual(rendered.splitlines()[1:], ["**gras**", "- puce", "# titre"])
        self.assertNotIn("\033[1m", rendered)
        self.assertNotIn("\033[3m", rendered)
        self.assertEqual(
            ui_term.render_markdown("```inline```\n**gras**", color=True),
            "\033[36minline\033[39m\n\033[1mgras\033[22m",
        )

    def test_preserves_lines_trailing_newline_and_is_linear(self) -> None:
        self.assertEqual(ui_term.render_markdown("", color=True), "")
        for text in ("a\n", "a\nb\n\n", "# T\n- a\n```\nx\n```\n"):
            rendered = ui_term.render_markdown(text, color=True)
            self.assertEqual(rendered.count("\n"), text.count("\n"))
            self.assertEqual(rendered.endswith("\n"), text.endswith("\n"))
        for pathological in ("*a " * 5000, "**a " * 5000, "`" * 5001, "a" * 5000 + "```"):
            started = time.monotonic()
            ui_term.render_markdown(pathological, color=True)
            self.assertLess(time.monotonic() - started, 1.0)


class TestRenderMarkdownTables(unittest.TestCase):
    _ANSI_RE = re.compile(r"\033\[[0-9;]*m")

    def _strip(self, text: str) -> str:
        return self._ANSI_RE.sub("", text)

    def _vis_width(self, line: str) -> int:
        return ui_term._visible_width(line)

    def test_simple_table_and_three_alignments(self) -> None:
        md = (
            "| L | C | R |\n"
            "| :--- | :---: | ---: |\n"
            "| a | bb | ccc |\n"
            "| long | x | 1 |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        self.assertNotIn("\033[0m", out)
        self.assertEqual(
            self._strip(out),
            "┌──────┬────┬─────┐\n"
            "│ L    │ C  │   R │\n"
            "├──────┼────┼─────┤\n"
            "│ a    │ bb │ ccc │\n"
            "│ long │ x  │   1 │\n"
            "└──────┴────┴─────┘\n",
        )
        # Center alignment puts extra space on the right.
        md_center = (
            "| Title |\n"
            "| :---: |\n"
            "| ab |\n"
        )
        self.assertEqual(
            self._strip(ui_term.render_markdown(md_center, color=True, width=80)),
            "┌───────┐\n"
            "│ Title │\n"
            "├───────┤\n"
            "│  ab   │\n"
            "└───────┘\n",
        )
        # Optional trailing pipe and up to 3 leading spaces; zero body rows valid.
        md_empty = "   | A | B\n  | --- | ---:"
        self.assertEqual(
            self._strip(ui_term.render_markdown(md_empty, color=True, width=80)),
            "┌───┬───┐\n"
            "│ A │ B │\n"
            "├───┼───┤\n"
            "└───┴───┘",
        )
        # 4 leading spaces is not a table.
        indented = "    | A | B |\n    | --- | --- |"
        self.assertEqual(ui_term.render_markdown(indented, color=True, width=80), indented)

    def test_inline_styles_alignment_and_exact_sgr(self) -> None:
        md = (
            "| Name | Role |\n"
            "| --- | ---: |\n"
            "| **Al** | `dev` |\n"
            "| *B* | **x** |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        self.assertNotIn("\033[0m", out)
        self.assertEqual(
            self._strip(out),
            "┌──────┬──────┐\n"
            "│ Name │ Role │\n"
            "├──────┼──────┤\n"
            "│ Al   │  dev │\n"
            "│ B    │    x │\n"
            "└──────┴──────┘\n",
        )
        b = "\033[2;38;5;141m"
        nb = "\033[22;39m"
        lines = out.split("\n")
        self.assertEqual(lines[0], f"{b}┌──────┬──────┐{nb}")
        self.assertEqual(lines[1], f"{b}│{nb} \033[1mName\033[22m {b}│{nb} \033[1mRole\033[22m {b}│{nb}")
        self.assertEqual(lines[2], f"{b}├──────┼──────┤{nb}")
        self.assertEqual(lines[3], f"{b}│{nb} \033[1mAl\033[22m   {b}│{nb}  \033[36mdev\033[39m {b}│{nb}")
        self.assertEqual(lines[4], f"{b}│{nb} \033[3mB\033[23m    {b}│{nb}    \033[1mx\033[22m {b}│{nb}")
        self.assertEqual(lines[5], f"{b}└──────┴──────┘{nb}")

    def test_header_uses_in_bold_and_triple_star_stays_literal(self) -> None:
        md = (
            "| **H** *i* | ***lit*** |\n"
            "| --- | --- |\n"
            "| ***x*** | ok |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        self.assertNotIn("\033[22m\033[1m", out)
        self.assertIn("\033[1mH \033[3mi\033[23m\033[22m", out)
        self.assertIn("***lit***", self._strip(out))
        self.assertIn("***x***", self._strip(out))

    def test_fenced_table_ignored_closed_and_unclosed(self) -> None:
        closed = "```md\n| a | b |\n| --- | --- |\n| 1 | 2 |\n```"
        rendered = ui_term.render_markdown(closed, color=True, width=80)
        self.assertEqual(rendered.splitlines()[1:4], ["| a | b |", "| --- | --- |", "| 1 | 2 |"])
        self.assertNotIn("┌", rendered)

        unclosed = "```md\n| a | b |\n| --- | --- |\n| 1 | 2 |"
        rendered2 = ui_term.render_markdown(unclosed, color=True, width=80)
        self.assertEqual(rendered2.splitlines()[1:], ["| a | b |", "| --- | --- |", "| 1 | 2 |"])
        self.assertNotIn("┌", rendered2)

    def test_gfm_table_is_drawn_while_fenced_code_stays_intact(self) -> None:
        code = 'def f(a: int | None) -> str:\n    return "**x** | `y`"  # _z_\n\n| not | a table |\n|---|---|\n┌─┐'
        md = f"| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\n{code}\n```"
        out = ui_term.render_markdown(md, color=True, width=80)
        table, rest = out.split("\n\n", 1)
        self.assertEqual(self._strip(table), "┌───┬───┐\n│ a │ b │\n├───┼───┤\n│ 1 │ 2 │\n└───┴───┘")
        self.assertEqual(rest, f"\033[2m```python\033[22m\n{code}\n\033[2m```\033[22m")

    def test_wrap_narrow_and_80_columns_preserves_all_words(self) -> None:
        words = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "superlongwordwithoutspaces"]
        long_text = " ".join(words)
        md = (
            "| ID | Description |\n"
            "| --- | --- |\n"
            f"| 1 | {long_text} |\n"
        )
        for max_w in (20, 80):
            with self.subTest(width=max_w):
                out = ui_term.render_markdown(md, color=True, width=max_w)
                plain_lines = self._strip(out).split("\n")
                self.assertIn("┌", plain_lines[0])
                for line in plain_lines:
                    self.assertLessEqual(self._vis_width(line), max_w)
                joined_no_borders = "".join(
                    ch for line in plain_lines for ch in line if ch not in "┌┬┐├┼┤└┴┘─│ "
                )
                for word in words:
                    self.assertIn(word, joined_no_borders)

    def test_style_reopened_across_wrap_and_border_isolated(self) -> None:
        md = (
            "| H |\n"
            "| --- |\n"
            "| **one two three four** |\n"
            "| `code span wrap` |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=10)
        self.assertNotIn("\033[0m", out)
        # Inner content column width is 6 (10 - 4).
        bold_lines = [l for l in out.split("\n") if "one" in l or "two" in l or "three" in l or "four" in l]
        self.assertGreaterEqual(len(bold_lines), 3)
        for line in bold_lines:
            self.assertIn("\033[1m", line)
            self.assertIn("\033[22m", line)
            self.assertTrue(line.endswith("\033[22;39m"))
            self.assertLessEqual(self._vis_width(line), 10)
        code_lines = [l for l in out.split("\n") if "code" in l or "span" in l or "wrap" in l]
        self.assertGreaterEqual(len(code_lines), 3)
        for line in code_lines:
            self.assertIn("\033[36m", line)
            self.assertIn("\033[39m", line)
            self.assertLessEqual(self._vis_width(line), 10)

    def test_color_false_returns_raw_table(self) -> None:
        md = "| A | B |\n| --- | --- |\n| 1 | 2 |\n"
        self.assertEqual(ui_term.render_markdown(md, color=False, width=10), md)

    def test_escaped_pipe_short_and_long_rows_and_tabs(self) -> None:
        md = (
            "| A | B |\n"
            "| --- | --- |\n"
            "| a\\|b | `x\\|y` |\n"
            "| only |\n"
            "| one | two | three | four |\n"
            "| t1\tt2 | ok |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        plain = self._strip(out)
        expected_lines = [
            "┌───────┬────────────────────┐",
            "│ A     │ B                  │",
            "├───────┼────────────────────┤",
            "│ a|b   │ x|y                │",
            "│ only  │                    │",
            "│ one   │ two | three | four │",
            "│ t1 t2 │ ok                 │",
            "└───────┴────────────────────┘",
        ]
        self.assertEqual(plain, "\n".join(expected_lines) + "\n")

    def test_mismatched_delimiter_renders_as_today(self) -> None:
        md = "| A | B |\n| --- |\n| 1 | 2 |"
        with mock.patch("shutil.get_terminal_size") as gts:
            out = ui_term.render_markdown(md, color=True)
        gts.assert_not_called()
        self.assertEqual(out, md)
        # Non-delimiter second line does not trigger table or terminal size lookup.
        md2 = "| **A** | B |\n| c | d |"
        with mock.patch("shutil.get_terminal_size") as gts:
            out2 = ui_term.render_markdown(md2, color=True)
        gts.assert_not_called()
        self.assertEqual(out2, "| \033[1mA\033[22m | B |\n| c | d |")

    def test_wide_characters_and_variation_selector(self) -> None:
        md = (
            "| K | V |\n"
            "| --- | ---: |\n"
            "| 日本 | ok |\n"
            "| ✅ | ⚠️ |\n"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        plain = self._strip(out)
        self.assertEqual(
            plain,
            "┌──────┬────┐\n"
            "│ K    │  V │\n"
            "├──────┼────┤\n"
            "│ 日本 │ ok │\n"
            "│ ✅   │ ⚠️ │\n"
            "└──────┴────┘\n",
        )
        for line in plain.splitlines():
            self.assertEqual(self._vis_width(line), 13)

        # Wrapping never separates U+FE0F or combining mark from base.
        md_wrap = "| E |\n| --- |\n| ⚠️⚠️⚠️ |\n| e\u0301e\u0301e\u0301e\u0301 |"
        wrapped = ui_term.render_markdown(md_wrap, color=True, width=7)  # content width 3
        for line in self._strip(wrapped).split("\n"):
            self.assertLessEqual(self._vis_width(line), 7)
            self.assertNotIn("│ \ufe0f", line)
            self.assertNotIn("│ \u0301", line)

    def test_too_narrow_returns_source_unchanged(self) -> None:
        md = "| Alpha | Beta |\n| --- | --- |\n| one | two |"
        # Minimum width for 2 cols with min 3 each is 3+3 + 3*2 + 1 = 13.
        self.assertEqual(ui_term.render_markdown(md, color=True, width=12), md)
        rendered_13 = ui_term.render_markdown(md, color=True, width=13)
        self.assertIn("┌", rendered_13)
        for line in self._strip(rendered_13).split("\n"):
            self.assertLessEqual(self._vis_width(line), 13)

    def test_text_before_and_after_table(self) -> None:
        md = (
            "# Title\n"
            "Before **bold**\n"
            "| A | B |\n"
            "| --- | --- |\n"
            "| 1 | 2 |\n"
            "After *italic*\n"
            "- item"
        )
        out = ui_term.render_markdown(md, color=True, width=80)
        plain = self._strip(out)
        self.assertEqual(
            plain,
            "Title\n"
            "Before bold\n"
            "┌───┬───┐\n"
            "│ A │ B │\n"
            "├───┼───┤\n"
            "│ 1 │ 2 │\n"
            "└───┴───┘\n"
            "After italic\n"
            "• item",
        )
        self.assertTrue(out.startswith("\033[1mTitle\033[22m\nBefore \033[1mbold\033[22m\n"))
        self.assertTrue(out.endswith("\nAfter \033[3mitalic\033[23m\n• item"))

    def test_default_width_from_columns_env(self) -> None:
        md = "| Col | Description |\n| --- | --- |\n| a | word1 word2 word3 word4 word5 word6 |"
        with mock.patch.dict(os.environ, {"COLUMNS": "24"}, clear=False):
            out = ui_term.render_markdown(md, color=True)
        plain_lines = self._strip(out).split("\n")
        self.assertIn("┌", plain_lines[0])
        for line in plain_lines:
            self.assertLessEqual(self._vis_width(line), 24)

    def test_performance_large_table_and_huge_cell(self) -> None:
        rows = ["| K | V |", "| --- | --- |"] + [f"| r{i} | **val** {i} |" for i in range(2000)]
        t0 = time.monotonic()
        out = ui_term.render_markdown("\n".join(rows), color=True, width=80)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIn("r1999", out)

        huge = "word " * 4000
        md_huge = f"| H |\n| --- |\n| {huge} |"
        t1 = time.monotonic()
        out_huge = ui_term.render_markdown(md_huge, color=True, width=80)
        self.assertLess(time.monotonic() - t1, 2.0)
        for line in self._strip(out_huge).split("\n"):
            self.assertLessEqual(self._vis_width(line), 80)


class TestLogo(unittest.TestCase):
    _ANSI_RE = re.compile(r"\033\[[0-9;]*m")

    def _per_col_codes(self, text: str) -> list[list[str]]:
        rows: list[list[str]] = []
        for line in text.split("\n"):
            current = ""
            cols: list[str] = []
            pos = 0
            while pos < len(line):
                m = self._ANSI_RE.match(line, pos)
                if m:
                    current = m.group(0)
                    pos = m.end()
                else:
                    cols.append(current)
                    pos += 1
            rows.append(cols)
        return rows

    def test_logo_constant_and_always_colored(self) -> None:
        lines = ui_term.LOGO.split("\n")
        self.assertEqual(len(lines), 6)
        self.assertEqual(max(len(line) for line in lines), 40)
        for line in lines:
            self.assertEqual(line, line.rstrip(" "))
        self.assertFalse(ui_term.LOGO.endswith("\n"))
        self.assertEqual(
            ui_term.LOGO,
            "  ╷ ╷ ╷\n"
            "╭─┴─┴─┴─╮\n"
            "┤ ▄▀█ █ ├   ▄▀█ █ ▄▄ █   █▀█ █▀▀ ▄▀█ █\n"
            "┤ █▀█ █ ├   █▀█ █    █▄▄ █▄█ █▄▄ █▀█ █▄▄\n"
            "╰─┬─┬─┬─╯   local agent\n"
            "  ╵ ╵ ╵",
        )
        clean = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM", "COLORTERM")}
        with mock.patch.dict(os.environ, {**clean, "NO_COLOR": "1", "TERM": "dumb"}, clear=True):
            colored = ui_term.logo()
        self.assertIn("\033[38;5;", colored)
        self.assertEqual(self._ANSI_RE.sub("", colored), ui_term.LOGO)

    def test_logo_truecolor_gradient(self) -> None:
        clean = {k: v for k, v in os.environ.items() if k != "COLORTERM"}
        for value in ("truecolor", "24bit"):
            with self.subTest(colorterm=value), mock.patch.dict(
                os.environ, {**clean, "COLORTERM": value}, clear=True
            ):
                rendered = ui_term.logo()
                self.assertFalse(rendered.endswith("\n"))
                self.assertNotIn("\033[38;5;", rendered)
                self.assertEqual(self._ANSI_RE.sub("", rendered), ui_term.LOGO)
                for line in rendered.split("\n"):
                    self.assertTrue(line.endswith(ui_term.RESET))
                per_col = self._per_col_codes(rendered)
                # Same color across rows for each column.
                longest = max(per_col, key=len)
                for row in per_col:
                    self.assertEqual(row, longest[: len(row)])
                self.assertEqual(longest[0], "\033[38;2;124;58;237m")
                self.assertEqual(longest[39], "\033[38;2;192;132;252m")
                # Midpoint close to #A855F7 (168, 85, 247).
                mid = [int(x) for x in longest[19][7:-1].split(";")]
                for actual, expected in zip(mid, (168, 85, 247)):
                    self.assertLessEqual(abs(actual - expected), 2)

    def test_logo_256_colors_quarters(self) -> None:
        clean = {k: v for k, v in os.environ.items() if k != "COLORTERM"}
        for env_extra in ({}, {"COLORTERM": ""}, {"COLORTERM": "other"}):
            with self.subTest(colorterm=env_extra), mock.patch.dict(
                os.environ, {**clean, **env_extra}, clear=True
            ):
                rendered = ui_term.logo()
                self.assertFalse(rendered.endswith("\n"))
                self.assertNotIn("\033[38;2;", rendered)
                self.assertEqual(self._ANSI_RE.sub("", rendered), ui_term.LOGO)
                for line in rendered.split("\n"):
                    self.assertTrue(line.endswith(ui_term.RESET))
                per_col = self._per_col_codes(rendered)
                longest = max(per_col, key=len)
                for row in per_col:
                    self.assertEqual(row, longest[: len(row)])
                expected = [f"\033[38;5;{code}m" for code in (93, 135, 141, 177) for _ in range(10)]
                self.assertEqual(longest, expected)


if __name__ == "__main__":
    unittest.main()
