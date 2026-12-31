"""Tests hors ligne du compilateur (Ollama simulé)."""

from __future__ import annotations

import json
import unittest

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


if __name__ == "__main__":
    unittest.main()
