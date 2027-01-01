"""Tests hors ligne du module ui_term."""

from __future__ import annotations

import io
import os
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

import ui_term


class FakeTTY(io.StringIO):
    """Flux mémoire se présentant comme un TTY."""

    def isatty(self) -> bool:
        return True


class TestSuggestionsAndBanner(unittest.TestCase):
    def test_commands_order_and_entries(self) -> None:
        self.assertEqual(
            list(ui_term.COMMANDS),
            ["/help", "/run", "/agent", "/mode", "/status", "/diff", "/undo", "/clear", "/exit"],
        )
        self.assertEqual(ui_term.COMMANDS["/mode"], ("<read-only|workspace-write>", "change le mode d'approbation"))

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
        self.assertEqual(lines[0].index("cette aide"), lines[1].index("change le mode"))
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
        self.assertIn("ai-local : vérification d'Ollama…", output)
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


if __name__ == "__main__":
    unittest.main()
