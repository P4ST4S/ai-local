"""Tests hors ligne de la boucle agentique et de la sandbox (Ollama simulé)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import agent
import tools_ro
from test_compile import BRIEF, FakeOllama

ALL = ["Read", "Grep", "Glob"]


def calls(*pairs: tuple[str, dict]) -> dict:
    return {"content": "", "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in pairs]}


class Sandbox(unittest.TestCase):
    """root/ contient des fichiers ; secret.txt est à côté, hors racine."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / "root"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text("x = 1\ntruncate = False\n", encoding="utf-8")
        (self.tmp / "secret.txt").write_text("truncate SECRET\n", encoding="utf-8")
        (self.root / "file_link").symlink_to(self.tmp / "secret.txt")
        (self.root / "dir_link").symlink_to(self.tmp)
        self.log = self.tmp / "log.jsonl"

    def run_tool(self, name: str, args: dict, max_chars: int = 1000) -> str:
        return tools_ro.run_tool(self.root, ALL, name, args, max_chars)

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


class TestTools(Sandbox):
    def test_traversal_symlinks_and_outside_absolute_paths_are_rejected(self) -> None:
        outside = str(self.tmp / "secret.txt")
        for name, args in (
            ("Read", {"path": "../secret.txt"}),
            ("Read", {"path": "src/../../secret.txt"}),
            ("Read", {"path": outside}),
            ("Read", {"path": "file_link"}),
            ("Read", {"path": "dir_link/secret.txt"}),
            ("Grep", {"pattern": "SECRET", "path": ".."}),
            ("Grep", {"pattern": "SECRET", "path": "dir_link"}),
            ("Glob", {"pattern": "*", "path": "dir_link"}),
            ("Glob", {"pattern": "../*"}),
            ("Glob", {"pattern": str(self.tmp / "*")}),
        ):
            with self.subTest(name=name, args=args), self.assertRaisesRegex(tools_ro.ToolError, "refusé"):
                self.run_tool(name, args)

    def test_walks_do_not_leak_through_symlinks(self) -> None:
        self.assertEqual(self.run_tool("Grep", {"pattern": "truncate"}), "src/a.py:2: truncate = False")
        for pattern in ("**/*", "*", "dir_link/*"):
            self.assertNotIn("secret", self.run_tool("Glob", {"pattern": pattern}))
            self.assertNotIn("file_link", self.run_tool("Glob", {"pattern": pattern}))

    def test_read_is_bounded_and_resumable(self) -> None:
        self.assertEqual(self.run_tool("Read", {"path": "src/a.py"}, 8), "1: x = 1\n[tronqué : reprendre avec offset=2]")
        self.assertEqual(self.run_tool("Read", {"path": str(self.root / "src/a.py"), "offset": 2}), "2: truncate = False")
        with mock.patch.object(tools_ro, "MAX_FILE_BYTES", 3), self.assertRaisesRegex(tools_ro.ToolError, "octets"):
            self.run_tool("Read", {"path": "src/a.py"})

    def test_bad_arguments_are_tool_errors(self) -> None:
        for args in ({}, {"path": 3}, {"path": "a\0b"}, {"path": "src/a.py", "root": "/"}):
            with self.subTest(args=args), self.assertRaises(tools_ro.ToolError):
                self.run_tool("Read", args)

    def test_invalid_regex_is_searched_as_text(self) -> None:
        (self.root / "b.txt").write_text("call(\n", encoding="utf-8")
        self.assertEqual(self.run_tool("Grep", {"pattern": "call("}), "b.txt:1: call(")

    def test_catastrophic_regex_is_interrupted(self) -> None:
        (self.root / "b.txt").write_text("a" * 40 + "!\n", encoding="utf-8")
        with mock.patch.object(tools_ro, "TIMEOUT_S", 0.2), self.assertRaisesRegex(tools_ro.ToolError, "Interrompu"):
            self.run_tool("Grep", {"pattern": "(a+)+$", "path": "b.txt"})

    def test_skip_dirs_exclude_workflow_and_metadata_with_explicit_override(self) -> None:
        for d in (".agy-sdd", ".git", "logs", "__pycache__"):
            (self.root / d).mkdir(exist_ok=True)
            (self.root / d / "note.txt").write_text("marqueur_skip\n", encoding="utf-8")
        listed = self.run_tool("Glob", {"pattern": "**/*"})
        found = self.run_tool("Grep", {"pattern": "marqueur_skip"})
        for d in (".agy-sdd", ".git", "logs", "__pycache__"):
            self.assertNotIn(d, listed)
            self.assertNotIn(d, found)
        self.assertEqual(self.run_tool("Glob", {"pattern": "**/*", "path": ".agy-sdd"}), ".agy-sdd/note.txt")
        self.assertEqual(self.run_tool("Glob", {"pattern": ".agy-sdd/**/*"}), ".agy-sdd/note.txt")
        self.assertEqual(
            self.run_tool("Grep", {"pattern": "marqueur_skip", "path": ".agy-sdd"}),
            ".agy-sdd/note.txt:1: marqueur_skip",
        )
        self.assertEqual(self.run_tool("Read", {"path": ".agy-sdd/note.txt"}), "1: marqueur_skip")

    def test_read_not_found_is_concise_without_hint(self) -> None:
        with self.assertRaises(tools_ro.ToolNotFound) as ctx:
            self.run_tool("Read", {"path": "src/absent.py"})
        self.assertEqual(str(ctx.exception), "Fichier introuvable : 'absent.py'.")
        self.assertNotIn("Grep", str(ctx.exception))
        with self.assertRaisesRegex(tools_ro.ToolError, "Grep"):
            self.run_tool("Grep", {"pattern": "x", "path": "dossier_absent"})


class TestLoop(Sandbox):
    def run_agent(self, fake: FakeOllama, allowed: list[str] = ALL, **kwargs: object) -> tuple[str, str]:
        brief = {**BRIEF, "allowed_tools": allowed}
        return agent.run_agent(brief, self.root, 4096, self.log, send=fake, **kwargs)

    def test_glob_then_read_then_answer_and_log_format(self) -> None:
        fake = FakeOllama(
            calls(("Glob", {"pattern": "**/*.py"})),
            calls(("Read", {"path": "src/a.py"})),
            {"content": "Défini dans src/a.py:2"},
        )
        self.assertEqual(self.run_agent(fake), ("final", "Défini dans src/a.py:2"))
        self.assertEqual(fake.payloads[1]["messages"][-1], {"role": "tool", "tool_name": "Glob", "content": "src/a.py"})
        self.assertIn("truncate = False", fake.payloads[2]["messages"][-1]["content"])
        for payload in fake.payloads:
            self.assertIs(payload["truncate"], False)
            self.assertEqual(payload["options"]["num_ctx"], 4096)

        records = self.records()
        self.assertEqual([(r["step"], r["tool_name"], r["status"]) for r in records],
                         [(1, "Glob", "ok"), (2, "Read", "ok"), (3, None, "final")])
        keys = {"step", "tool_name", "args", "status", "duration_ms", "output_chars"}
        self.assertTrue(all(set(r) == keys for r in records))
        self.assertGreater(records[1]["output_chars"], 0)
        self.assertNotIn("truncate = False", self.log.read_text(encoding="utf-8"))

    def test_log_is_append_only(self) -> None:
        for _ in range(2):
            self.run_agent(FakeOllama({"content": "ok"}))
        self.assertEqual(len(self.records()), 2)

    def test_tool_outside_brief_is_blocked_and_logged(self) -> None:
        fake = FakeOllama(calls(("Read", {"path": "src/a.py"}), ("Bash", {"command": "ls"})), {"content": "fin"})
        self.assertEqual(self.run_agent(fake, allowed=["Grep"])[0], "final")
        self.assertEqual([r["status"] for r in self.records()], ["blocked", "blocked", "final"])
        self.assertEqual([t["function"]["name"] for t in fake.payloads[0]["tools"]], ["Grep"])
        self.assertNotIn("truncate = False", json.dumps(fake.payloads[1]))

    def test_max_steps_stops_the_loop(self) -> None:
        fake = FakeOllama(*[calls(("Glob", {"pattern": "*"}))] * 3)
        self.assertEqual(self.run_agent(fake, max_steps=3), ("max_steps", ""))
        self.assertEqual(len(fake.payloads), 3)
        self.assertEqual([r["status"] for r in self.records()], ["ok", "ok", "blocked", "max_steps"])

    def test_last_turn_has_no_tools_and_forces_an_answer(self) -> None:
        fake = FakeOllama(calls(("Glob", {"pattern": "*"})), {"content": "partiel"})
        self.assertEqual(self.run_agent(fake, max_steps=2), ("forced_final", "partiel"))
        self.assertIn("tools", fake.payloads[0])
        self.assertNotIn("tools", fake.payloads[1])
        self.assertEqual(fake.payloads[1]["messages"][-1]["content"], agent.LAST_TURN)
        self.assertEqual(self.records()[-1]["status"], "forced_final")

    def test_hard_cap(self) -> None:
        fake = FakeOllama(*[calls(("Glob", {"pattern": "*"}))] * 11)
        self.run_agent(fake, max_steps=99)
        self.assertEqual(len(fake.payloads), agent.HARD_MAX_STEPS)

    def test_same_failing_call_twice_stops(self) -> None:
        bad = calls(("Read", {"path": "absent"}))
        fake = FakeOllama(bad, bad)
        self.assertEqual(self.run_agent(fake)[0], "repeated_error")
        self.assertEqual([r["status"] for r in self.records()], ["error", "error", "repeated_error"])


class TestCli(Sandbox):
    def run_main(self, brief: object, *flags: str, reply: dict | None = None) -> tuple[int, str, mock.Mock]:
        path = self.tmp / "brief.json"
        path.write_text(json.dumps(brief), encoding="utf-8")
        argv = ["--brief", str(path), "--root", str(self.root), "--digest", "", "--log-dir", str(self.tmp / "logs")]
        out = io.StringIO()
        with mock.patch("compile.chat", return_value=reply or {"content": "réponse"}) as chat:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = agent.main([*argv, *flags])
        return code, out.getvalue(), chat

    def test_answer_on_stdout_and_log_created(self) -> None:
        code, out, _ = self.run_main(BRIEF)
        self.assertEqual((code, out), (0, "réponse\n"))
        self.assertEqual(len(list((self.tmp / "logs").glob("agent-*.jsonl"))), 1)

    def test_num_ctx_is_inherited_floored_and_capped(self) -> None:
        cases = (
            (2048, (), 8192),  # plancher
            (12000, (), 12000),  # hérité
            (2048, ("--ctx-cap", "1024"), 1024),  # le plafond l'emporte sur le plancher
            (2048, ("--num-ctx", "4096"), 4096),  # un choix explicite n'est pas relevé
            (2048, ("--num-ctx", "99999"), 16384),
        )
        for hint, flags, expected in cases:
            chat = self.run_main({**BRIEF, "max_ctx_hint": hint}, *flags)[2]
            self.assertEqual(chat.call_args.args[0]["options"]["num_ctx"], expected, (hint, flags))

    def test_no_think(self) -> None:
        self.assertIs(self.run_main(BRIEF)[2].call_args.args[0]["think"], True)
        self.assertIs(self.run_main(BRIEF, "--no-think")[2].call_args.args[0]["think"], False)

    def test_lint_warning_refuses_by_default(self) -> None:
        brief = {**BRIEF, "scope": "supprimer les fichiers"}
        code, _, chat = self.run_main(brief)
        self.assertEqual((code, chat.called), (3, False))
        self.assertEqual(self.run_main(brief, "--no-strict-lint")[0], 0)

    def test_invalid_brief_is_refused(self) -> None:
        code, _, chat = self.run_main({**BRIEF, "allowed_tools": ["Bash"]})
        self.assertEqual((code, chat.called), (1, False))


if __name__ == "__main__":
    unittest.main()
