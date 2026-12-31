"""Tests unitaires hors ligne des fonctions pures de bench.py et check_tools.py."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench
import check_tools


class TestBenchPureFunctions(unittest.TestCase):
    def test_compute_median_odd_and_even(self) -> None:
        self.assertEqual(bench.compute_median([30, 10, 20]), 20.0)
        self.assertEqual(bench.compute_median([4, 1, 3, 2]), 2.5)
        self.assertEqual(bench.compute_median([7]), 7.0)

    def test_compute_median_ignores_none_and_empty(self) -> None:
        self.assertEqual(bench.compute_median([None, 5.0, None, 1.0, 3.0]), 3.0)
        self.assertIsNone(bench.compute_median([]))
        self.assertIsNone(bench.compute_median([None, None]))

    def test_compute_rate_tok_s(self) -> None:
        self.assertAlmostEqual(bench.compute_rate_tok_s(100, 2_000_000_000), 50.0)
        self.assertIsNone(bench.compute_rate_tok_s(100, 0))
        self.assertIsNone(bench.compute_rate_tok_s(100, -10))
        self.assertIsNone(bench.compute_rate_tok_s(None, 1_000_000_000))
        self.assertIsNone(bench.compute_rate_tok_s(100, None))

    def test_has_non_empty_payload(self) -> None:
        self.assertFalse(bench.has_non_empty_payload({}))
        self.assertFalse(bench.has_non_empty_payload({"message": {"content": "", "thinking": ""}}))
        self.assertFalse(bench.has_non_empty_payload({"message": {"tool_calls": []}}))
        self.assertTrue(bench.has_non_empty_payload({"message": {"content": "Bonjour"}}))
        self.assertTrue(bench.has_non_empty_payload({"message": {"thinking": "analyse"}}))
        self.assertTrue(
            bench.has_non_empty_payload(
                {"message": {"tool_calls": [{"function": {"name": "submit_brief"}}]}}
            )
        )

    def test_parse_swap_used_mb(self) -> None:
        sample = "vm.swapusage: total = 2048.00M  used = 512.25M  free = 1535.75M  (encrypted)"
        self.assertAlmostEqual(bench.parse_swap_used_mb(sample), 512.25)
        self.assertAlmostEqual(
            bench.parse_swap_used_mb("vm.swapusage: total = 4.00G used = 1.50G free = 2.50G"),
            1536.0,
        )
        self.assertAlmostEqual(
            bench.parse_swap_used_mb("vm.swapusage: total = 2048K used = 512K free = 1536K"),
            0.5,
        )
        self.assertIsNone(bench.parse_swap_used_mb("sortie inattendue"))

    def test_sum_ollama_rss_kib(self) -> None:
        ps_out = "\n".join(
            [
                " 102400 /Applications/Ollama.app/Contents/Resources/ollama serve",
                "2048000 /Applications/Ollama.app/Contents/Resources/ollama runner --model x",
                "  12000 /Applications/Ollama.app/Contents/MacOS/Ollama",
                "  35000 python3 /Users/demo/ollama-bench/bench/bench.py",
                "  99999 /usr/bin/grep ollama",
                "invalide",
            ]
        )
        self.assertEqual(bench.sum_ollama_rss_kib(ps_out), 102400 + 2048000 + 12000)

    def test_extract_run_metrics(self) -> None:
        final_chunk = {
            "done": True,
            "done_reason": "stop",
            "load_duration": 1_500_000_000,
            "prompt_eval_count": 1500,
            "prompt_eval_cached_count": 0,
            "prompt_eval_duration": 3_000_000_000,
            "eval_count": 200,
            "eval_duration": 4_000_000_000,
        }
        ps_info = {"size": 6_000_000_000, "size_vram": 5_500_000_000, "context_length": 4096}
        metrics = bench.extract_run_metrics(
            final_chunk=final_chunk,
            ttft_s=3.2,
            total_s=7.2,
            peak_rss_kib=2048,
            ps_info=ps_info,
        )
        self.assertAlmostEqual(metrics["load_duration_s"], 1.5)
        self.assertAlmostEqual(metrics["prompt_tok_s"], 500.0)
        self.assertAlmostEqual(metrics["gen_tok_s"], 50.0)
        self.assertEqual(metrics["prompt_eval_cached_count"], 0)
        self.assertAlmostEqual(metrics["peak_rss_mib"], 2.0)
        self.assertEqual(metrics["ps_context_length"], 4096)


class TestCheckToolsPureFunctions(unittest.TestCase):
    def _valid_brief(self) -> dict[str, object]:
        return {
            "objective": "Valider des fiches JSON locales",
            "constraints": ["stdlib uniquement", "hors ligne"],
            "priority": "high",
        }

    def test_validate_schema_valid(self) -> None:
        self.assertEqual(
            check_tools.validate_schema(self._valid_brief(), check_tools.BRIEF_SCHEMA),
            [],
        )

    def test_validate_schema_errors(self) -> None:
        self.assertTrue(check_tools.validate_schema("pas un objet", check_tools.BRIEF_SCHEMA))

        missing = {"objective": "Test", "constraints": ["a"]}
        errors = check_tools.validate_schema(missing, check_tools.BRIEF_SCHEMA)
        self.assertTrue(any("priority" in err for err in errors))

        extra = self._valid_brief()
        extra["bonus"] = True
        errors = check_tools.validate_schema(extra, check_tools.BRIEF_SCHEMA)
        self.assertTrue(any("bonus" in err for err in errors))

        bad_enum = self._valid_brief()
        bad_enum["priority"] = "urgent"
        errors = check_tools.validate_schema(bad_enum, check_tools.BRIEF_SCHEMA)
        self.assertTrue(any("priority" in err for err in errors))

        bad_items = self._valid_brief()
        bad_items["constraints"] = ["ok", 42]
        errors = check_tools.validate_schema(bad_items, check_tools.BRIEF_SCHEMA)
        self.assertTrue(any("[1]" in err for err in errors))

    def test_accumulate_stream_chunks(self) -> None:
        chunks = [
            {"message": {"thinking": "Réfle"}},
            {"message": {"thinking": "xion."}},
            {"message": {"content": '{"a":'}},
            {"message": {"content": "1}"}},
            {
                "message": {"tool_calls": [{"function": {"name": "submit_brief", "arguments": {}}}]},
                "done": True,
                "done_reason": "stop",
            },
        ]
        merged = check_tools.accumulate_stream_chunks(chunks)
        self.assertEqual(merged["thinking"], "Réflexion.")
        self.assertEqual(merged["content"], '{"a":1}')
        self.assertEqual(len(merged["tool_calls"]), 1)
        self.assertEqual(merged["done_reason"], "stop")

    def test_evaluate_tools_mode(self) -> None:
        good = {
            "content": "",
            "thinking": "Analyse faite.",
            "tool_calls": [
                {"function": {"name": "submit_brief", "arguments": self._valid_brief()}}
            ],
        }
        self.assertEqual(check_tools.evaluate_result("tools", True, good), [])

        missing_think = dict(good, thinking="")
        self.assertTrue(check_tools.evaluate_result("tools", True, missing_think))

        unexpected_think = dict(good, thinking="présent")
        self.assertTrue(check_tools.evaluate_result("tools", False, unexpected_think))

        wrong_name = {
            "content": "",
            "thinking": "",
            "tool_calls": [
                {"function": {"name": "other_tool", "arguments": self._valid_brief()}}
            ],
        }
        self.assertTrue(check_tools.evaluate_result("tools", False, wrong_name))

        no_calls = {"content": "texte", "thinking": "", "tool_calls": []}
        self.assertTrue(check_tools.evaluate_result("tools", False, no_calls))

        leaked_tag = dict(good, content="<tool_call>x</tool_call>")
        self.assertTrue(check_tools.evaluate_result("tools", True, leaked_tag))

    def test_evaluate_format_mode(self) -> None:
        json_text = (
            '{"objective":"Compiler","constraints":["local"],"priority":"medium"}'
        )
        good = {"content": json_text, "thinking": "", "tool_calls": []}
        self.assertEqual(check_tools.evaluate_result("format", False, good), [])

        fenced = {"content": f"```json\n{json_text}\n```", "thinking": "", "tool_calls": []}
        self.assertTrue(check_tools.evaluate_result("format", False, fenced))

        leaked_think = {
            "content": f"<think>oops</think>{json_text}",
            "thinking": "ok",
            "tool_calls": [],
        }
        self.assertTrue(check_tools.evaluate_result("format", True, leaked_think))


if __name__ == "__main__":
    unittest.main()
