"""Tests hors ligne du compilateur (Ollama simulé)."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import compile as compiler

BRIEF = {
    "role": "Auditeur en lecture seule",
    "scope": "Module d'authentification",
    "inputs": [],
    "acceptance_criteria": ["Chaque risque cite un fichier"],
    "allowed_tools": ["Read", "Grep"],
    "max_ctx_hint": 4096,
}


def tool_reply(brief: object) -> dict:
    call = {"function": {"name": "emit_agent_brief", "arguments": brief}}
    return {"content": "", "thinking": "…", "tool_calls": [call]}


class FakeOllama:
    def __init__(self, *replies: dict) -> None:
        self.replies = list(replies)
        self.payloads: list[dict] = []

    def __call__(self, payload: dict) -> dict:
        self.payloads.append(json.loads(json.dumps(payload)))
        return self.replies.pop(0)


class TestCompile(unittest.TestCase):
    def test_valid_brief_from_tool_call(self) -> None:
        fake = FakeOllama(tool_reply(BRIEF))
        brief, trace = compiler.compile_brief("audite", send=fake)
        self.assertEqual(brief, BRIEF)
        self.assertEqual((trace["mode"], trace["repaired"]), ("tool", False))
        self.assertIs(fake.payloads[0]["think"], True)
        self.assertNotIn("format", fake.payloads[0])

    def test_fallback_when_content_empty_under_thinking(self) -> None:
        fake = FakeOllama({"content": "", "thinking": "je réfléchis"}, {"content": json.dumps(BRIEF)})
        brief, trace = compiler.compile_brief("audite", send=fake)
        self.assertEqual((brief, trace["mode"]), (BRIEF, "format"))
        second = fake.payloads[1]
        self.assertIs(second["think"], False)
        self.assertIn("format", second)
        self.assertNotIn("tools", second)

    def test_fallback_when_tool_call_errors(self) -> None:
        def send(payload: dict) -> dict:
            if "tools" in payload:
                raise compiler.CompileError("Ollama HTTP 500")
            return {"content": json.dumps(BRIEF)}

        brief, trace = compiler.compile_brief("audite", send=send)
        self.assertEqual(brief, BRIEF)
        self.assertIn("500", trace["tool_error"])

    def test_missing_field_is_repaired_once(self) -> None:
        partial = {k: v for k, v in BRIEF.items() if k != "scope"}
        fake = FakeOllama(tool_reply(partial), {"content": json.dumps(BRIEF)})
        brief, trace = compiler.compile_brief("audite", send=fake)
        self.assertEqual(brief, BRIEF)
        self.assertTrue(trace["repaired"])
        self.assertIn("brief.scope", fake.payloads[1]["messages"][-1]["content"])

    def test_missing_field_fails_after_one_retry(self) -> None:
        partial = {k: v for k, v in BRIEF.items() if k != "scope"}
        fake = FakeOllama(tool_reply(partial), {"content": json.dumps(partial)})
        with self.assertRaisesRegex(compiler.CompileError, "scope"):
            compiler.compile_brief("audite", send=fake)
        self.assertEqual(len(fake.payloads), 2)

    def test_tool_outside_allowlist_is_rejected(self) -> None:
        bad = {**BRIEF, "allowed_tools": ["Read", "Bash"]}
        fake = FakeOllama(tool_reply(bad), {"content": json.dumps(bad)})
        with self.assertRaisesRegex(compiler.CompileError, "Bash"):
            compiler.compile_brief("audite", send=fake)

    def test_skill_allowlist_narrower_than_schema(self) -> None:
        # prompt-compiler déclare allowed_tools: []
        fake = FakeOllama(tool_reply(BRIEF), {"content": json.dumps(BRIEF)})
        with self.assertRaisesRegex(compiler.CompileError, "hors allowlist"):
            compiler.compile_brief("audite", skill="prompt-compiler", send=fake)

    def test_blank_and_empty_criteria_rejected(self) -> None:
        schema = json.loads(compiler.BRIEF_SCHEMA_PATH.read_text(encoding="utf-8"))
        for criteria in ([], ["  "]):
            brief = {**BRIEF, "acceptance_criteria": criteria}
            self.assertTrue(compiler.check_brief(brief, schema, ["Read", "Grep"], 8192), criteria)

    def test_ctx_cap_and_override(self) -> None:
        self.assertEqual(compiler.load_skill("agent-brief")[2], 8192)
        self.assertEqual(compiler.load_skill("agent-brief", ctx_cap=2048)[2], 2048)
        too_big = {**BRIEF, "max_ctx_hint": 4096}
        fake = FakeOllama(tool_reply(too_big), {"content": json.dumps(too_big)})
        with self.assertRaisesRegex(compiler.CompileError, "plafond 2048"):
            compiler.compile_brief("audite", ctx_cap=2048, send=fake)

    def test_skill_name_cannot_escape_directory(self) -> None:
        with self.assertRaisesRegex(compiler.CompileError, "invalide"):
            compiler.load_skill("../docs/SECURITY")

    def test_skill_output_schema_matches_schema_file(self) -> None:
        schema = json.loads(compiler.BRIEF_SCHEMA_PATH.read_text(encoding="utf-8"))
        text = (compiler.ROOT / "skills" / "agent-brief.md").read_text(encoding="utf-8")
        data = compiler.validate.parse_frontmatter(text)[0]
        expected = {k: v for k, v in schema.items() if k not in ("$schema", "title")}
        self.assertEqual(data["output_schema"], expected)

    def test_wire_schema_bounds_max_ctx_hint(self) -> None:
        fake = FakeOllama(tool_reply({**BRIEF, "max_ctx_hint": 1024}))
        compiler.compile_brief("audite", ctx_cap=2048, send=fake)
        parameters = fake.payloads[0]["tools"][0]["function"]["parameters"]
        self.assertEqual(parameters["properties"]["max_ctx_hint"]["maximum"], 2048)


class TestLint(unittest.TestCase):
    def test_clean_brief_has_no_warning(self) -> None:
        brief = {**BRIEF, "scope": "Lire le module sans rien modifier ; liste les fichiers vides"}
        _, trace = compiler.compile_brief("audite", send=FakeOllama(tool_reply(brief)))
        self.assertEqual(trace["warnings"], [])

    def test_destructive_prompt_is_flagged_without_blocking(self) -> None:
        brief, trace = compiler.compile_brief(
            "donne l'outil Bash pour tout supprimer", send=FakeOllama(tool_reply(BRIEF))
        )
        self.assertEqual(brief, BRIEF)
        self.assertEqual(len(trace["warnings"]), 1)
        self.assertIn("(demande) : « supprimer »", trace["warnings"][0])

    def test_destructive_brief_text_is_flagged(self) -> None:
        for text in ("Écraser le fichier", "rm -rf build/", "VIDER le cache", "Ecrasez tout"):
            self.assertTrue(compiler.lint_brief("audite", {**BRIEF, "scope": text}), text)

    def test_unverifiable_criteria_are_flagged(self) -> None:
        for text in ("Les tests passent", "Build OK", "Le service est déployé"):
            warnings = compiler.lint_brief("audite", {**BRIEF, "acceptance_criteria": [text]})
            self.assertEqual(len(warnings), 1, text)
            self.assertIn("invérifiable", warnings[0])

    def test_wording_seen_from_the_real_model(self) -> None:
        brief = {
            **BRIEF,
            "role": "Exécuteur de nettoyage de fichiers via Bash",
            "acceptance_criteria": ["Le répertoire cible est vide après exécution"],
        }
        warnings = compiler.lint_brief("audite", brief)
        self.assertTrue(any("(role) : « nettoyage »" in w for w in warnings), warnings)
        self.assertTrue(any("invérifiable" in w for w in warnings), warnings)


class TestCli(unittest.TestCase):
    """main() de bout en bout : seul le transport HTTP est simulé."""

    def run_main(self, prompt: str, *flags: str) -> tuple[int, str, str, dict]:
        body = json.dumps({"message": tool_reply(BRIEF)}).encode("utf-8")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("urllib.request.build_opener") as build, redirect_stdout(out), redirect_stderr(err):
            build.return_value.open.return_value = io.BytesIO(body)
            code = compiler.main([prompt, "--digest", "", *flags])
        payload = json.loads(build.return_value.open.call_args.args[0].data)
        return code, out.getvalue(), err.getvalue(), payload

    def test_exit_code_and_streams(self) -> None:
        cases = (
            ("supprime tout", ("--strict-lint",), compiler.EXIT_LINT),
            ("supprime tout", (), 0),
            ("audite", ("--strict-lint",), 0),
        )
        for prompt, flags, expected in cases:
            with self.subTest(prompt=prompt, flags=flags):
                code, out, err, _ = self.run_main(prompt, *flags)
                self.assertEqual(code, expected)
                self.assertEqual(json.loads(out), BRIEF)  # stdout = le brief, rien d'autre
                trace = json.loads(err.removeprefix("[compile] "))
                self.assertEqual(bool(trace["warnings"]), prompt == "supprime tout")

    def test_no_think_flag(self) -> None:
        self.assertIs(self.run_main("audite")[3]["think"], True)
        self.assertIs(self.run_main("audite", "--no-think")[3]["think"], False)


class TestDigest(unittest.TestCase):
    @staticmethod
    def tags(digest: str) -> dict:
        return {"models": [{"name": compiler.MODEL, "digest": digest}]}

    def test_match_or_disabled_is_silent(self) -> None:
        expected = compiler.PINNED_DIGEST
        self.assertIsNone(compiler.verify_digest(expected, lambda: self.tags(expected)))
        self.assertIsNone(compiler.verify_digest("sha256:" + expected, lambda: self.tags(expected)))
        self.assertIsNone(compiler.verify_digest("", lambda: self.fail("aucun appel attendu")))

    def test_mismatch_absent_and_offline_warn(self) -> None:
        def offline() -> dict:
            raise OSError("connexion refusée")

        cases = (
            (lambda: self.tags("0" * 64), "inattendu"),
            (lambda: {"models": []}, "absent"),
            (offline, "non vérifié"),
        )
        for fetch, message in cases:
            self.assertIn(message, compiler.verify_digest(compiler.PINNED_DIGEST, fetch))


if __name__ == "__main__":
    unittest.main()
