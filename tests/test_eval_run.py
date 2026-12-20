"""Unit tests for runner/eval_run.py (standard library unittest only)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import eval_run  # noqa: E402

SCRIPT = ROOT / "runner" / "eval_run.py"
SUITE = ROOT / "evals" / "sample_suite.jsonl"
BASELINE = ROOT / "evals" / "baseline_outputs.jsonl"
CANDIDATE = ROOT / "evals" / "candidate_outputs.jsonl"


def case(checks: dict[str, Any], case_id: str = "c1") -> dict[str, Any]:
    eval_run._check_case_checks(checks, case_id)  # same validation the loader applies
    return {"id": case_id, "checks": checks}


def verdict(checks: dict[str, Any], output: str | None) -> dict[str, Any]:
    return eval_run.evaluate_case(case(checks), output)


class SchemaValidationTests(unittest.TestCase):
    def errors(self, value: Any, schema: dict[str, Any]) -> list[str]:
        eval_run.check_schema(schema, "schema")
        return eval_run.validate_schema(value, schema)

    def test_types_follow_json_schema_rules(self) -> None:
        self.assertEqual(self.errors(3, {"type": "integer"}), [])
        self.assertEqual(self.errors(3.0, {"type": "integer"}), [])
        self.assertTrue(self.errors(3.5, {"type": "integer"}))
        self.assertTrue(self.errors(True, {"type": "integer"}))
        self.assertTrue(self.errors(True, {"type": "number"}))
        self.assertEqual(self.errors(None, {"type": ["string", "null"]}), [])

    def test_enum_and_const_use_json_equality(self) -> None:
        self.assertEqual(self.errors("high", {"enum": ["low", "high"]}), [])
        self.assertTrue(self.errors("urgent", {"enum": ["low", "high"]}))
        self.assertTrue(self.errors(True, {"const": 1}))  # Python says True == 1
        self.assertEqual(self.errors(1.0, {"const": 1}), [])

    def test_numeric_bounds(self) -> None:
        schema = {"type": "number", "minimum": 0, "maximum": 1}
        self.assertEqual(self.errors(0, schema), [])
        self.assertEqual(self.errors(1, schema), [])
        self.assertTrue(self.errors(1.01, schema))
        self.assertTrue(self.errors(0, {"exclusiveMinimum": 0}))
        self.assertTrue(self.errors(5, {"exclusiveMaximum": 5}))

    def test_strings_and_arrays(self) -> None:
        self.assertTrue(self.errors("ab", {"minLength": 3}))
        self.assertTrue(self.errors("abcd", {"maxLength": 3}))
        self.assertTrue(self.errors("v1.2", {"pattern": "^v\\d+$"}))
        self.assertEqual(self.errors(["a", "b"], {"type": "array", "minItems": 2, "items": {"type": "string"}}), [])
        self.assertEqual(
            self.errors(["a", 2], {"items": {"type": "string"}}),
            ["$[1]: expected string, got integer"],
        )
        self.assertTrue(self.errors([1, 2, 3, 4], {"maxItems": 3}))

    def test_objects(self) -> None:
        schema = {
            "type": "object",
            "required": ["a"],
            "additionalProperties": False,
            "properties": {"a": {"type": "object", "properties": {"b": {"type": "boolean"}}}},
        }
        self.assertEqual(self.errors({"a": {"b": True}}, schema), [])
        self.assertEqual(self.errors({}, schema), ["$: missing required property 'a'"])
        self.assertEqual(self.errors({"a": {"b": "yes"}}, schema), ["$.a.b: expected boolean, got string"])
        self.assertEqual(self.errors({"a": {}, "z": 1}, schema), ["$: unexpected properties 'z'"])

    def test_unsupported_or_malformed_schemas_fail_closed(self) -> None:
        bad_schemas = [
            {"oneOf": [{"type": "string"}]},
            {"type": "float"},
            {"minLength": -1},
            {"required": "a"},
            {"additionalProperties": {"type": "string"}},
            {"pattern": "("},
            {"properties": {"a": {"minimun": 1}}},
            {"maximum": "10"},
        ]
        for schema in bad_schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(ValueError):
                    eval_run.check_schema(schema, "schema")


class CheckTests(unittest.TestCase):
    def test_required_and_forbidden_strings_are_case_insensitive(self) -> None:
        checks = {"required_strings": ["Fallback"], "forbidden_strings": ["ZERO RISK"]}
        self.assertEqual(verdict(checks, "needs a fallback")["verdict"], "PASS")
        failures = verdict(checks, "Zero risk!")["failures"]
        self.assertIn("missing required string 'Fallback'", failures)
        self.assertIn("forbidden string 'ZERO RISK'", failures)

    def test_patterns(self) -> None:
        checks = {"required_patterns": ["HTTP \\d{3}"], "forbidden_patterns": ["(?m)^\\s*[-*] "]}
        self.assertEqual(verdict(checks, "returned HTTP 503")["verdict"], "PASS")
        result = verdict(checks, "- returned an error")
        self.assertEqual(result["verdict"], "FAIL")
        self.assertEqual(len(result["failures"]), 2)

    def test_length_budgets(self) -> None:
        checks = {"max_chars": 10, "warn_over_chars": 5}
        self.assertEqual(verdict(checks, "12345")["verdict"], "PASS")
        self.assertEqual(verdict(checks, "123456")["verdict"], "WARN")
        self.assertEqual(verdict(checks, "12345678901")["verdict"], "FAIL")

    def test_json_parsing_is_strict(self) -> None:
        checks = {"require_json": True}
        self.assertEqual(verdict(checks, ' {"a": 1} ')["verdict"], "PASS")
        for output in ('{"a": NaN}', '{"a": 1, "a": 2}', "not json", "```json\n{}\n```"):
            with self.subTest(output=output):
                self.assertEqual(verdict(checks, output)["verdict"], "FAIL")
        self.assertEqual(verdict(checks, "[1]")["failures"], ["JSON root must be an object, got array"])

    def test_key_shorthand(self) -> None:
        checks = {"required_keys": ["a", "b"], "key_types": {"a": "integer"}}
        self.assertEqual(
            verdict(checks, '{"a": "1"}')["failures"],
            ["missing key 'b'", "key 'a' expected integer, got string"],
        )

    def test_schema_may_describe_a_non_object_root(self) -> None:
        checks = {"json_schema": {"type": "array", "items": {"type": "integer"}}}
        self.assertEqual(verdict(checks, "[1, 2]")["verdict"], "PASS")

    def test_missing_output_is_a_failure(self) -> None:
        self.assertEqual(verdict({}, None)["failures"], ["missing output"])

    def test_invalid_checks_are_rejected(self) -> None:
        bad = [
            {"forbiden_strings": ["typo"]},
            {"forbidden_patterns": ["("]},
            {"max_chars": 10, "warn_over_chars": 20},
            {"max_chars": -1},
            {"require_json": "yes"},
            {"key_types": {"a": "float"}},
            {"required_strings": "fallback"},
        ]
        for checks in bad:
            with self.subTest(checks=checks):
                with self.assertRaises(ValueError):
                    eval_run._check_case_checks(checks, "case")


class CompareTests(unittest.TestCase):
    def test_transitions(self) -> None:
        expected = {
            ("PASS", "FAIL"): "regressed",
            ("WARN", "FAIL"): "regressed",
            ("FAIL", "FAIL"): "still failing",
            ("FAIL", "PASS"): "fixed",
            ("FAIL", "WARN"): "fixed",
            ("PASS", "WARN"): "new warning",
            ("WARN", "PASS"): "improved",
            ("PASS", "PASS"): "unchanged",
            ("WARN", "WARN"): "unchanged",
        }
        for (before, after), change in expected.items():
            with self.subTest(before=before, after=after):
                self.assertEqual(eval_run.classify_change(before, after), change)

    def test_only_regressions_fail_the_comparison(self) -> None:
        cases = [case({"required_strings": ["ok"]}, "a"), case({"required_strings": ["ok"]}, "b")]
        known_failure = eval_run.build_compare_report(
            cases, {"a": "nope", "b": "ok"}, {"a": "nope", "b": "ok"}, SUITE, BASELINE, CANDIDATE
        )
        self.assertEqual(known_failure["summary"]["still failing"], 1)
        self.assertEqual(known_failure["summary"]["exit_code"], 0)

        regression = eval_run.build_compare_report(
            cases, {"a": "ok", "b": "ok"}, {"a": "ok", "b": "nope"}, SUITE, BASELINE, CANDIDATE
        )
        self.assertEqual(regression["summary"]["regressed"], 1)
        self.assertEqual(regression["summary"]["exit_code"], 1)


class LoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def write(self, text: str) -> Path:
        path = self.dir / "file.jsonl"
        path.write_text(text, encoding="utf-8")
        return path

    def test_sample_suite_loads(self) -> None:
        self.assertEqual(len(eval_run.load_suite(SUITE)), 5)

    def test_bad_files_are_rejected(self) -> None:
        suites = [
            "",
            '{"id": "a"}\n',
            '{"id": "a", "checks": {}}\n{"id": "a", "checks": {}}\n',
            "[1]\n",
            '{"id": "a", "checks": {}\n',
        ]
        for text in suites:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    eval_run.load_suite(self.write(text))
        with self.assertRaises(ValueError):
            eval_run.load_outputs(self.write('{"id": "a", "output": 5}\n'))


class CliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_exit_codes(self) -> None:
        self.assertEqual(self.run_cli("--outputs", str(BASELINE)).returncode, 0)
        self.assertEqual(self.run_cli("--outputs", str(CANDIDATE)).returncode, 1)
        self.assertEqual(self.run_cli("--baseline", str(BASELINE), "--outputs", str(CANDIDATE)).returncode, 1)
        self.assertEqual(self.run_cli("--baseline", str(BASELINE), "--outputs", str(BASELINE)).returncode, 0)
        self.assertEqual(self.run_cli("--outputs", "missing.jsonl").returncode, 3)
        self.assertEqual(self.run_cli("--no-such-flag").returncode, 3)

    def test_candidate_report_names_the_regression(self) -> None:
        result = self.run_cli("--baseline", str(BASELINE), "--outputs", str(CANDIDATE), "--json")
        report = json.loads(result.stdout)
        changes = {row["id"]: row["change"] for row in report["cases"]}
        self.assertEqual(changes["case-001"], "regressed")
        self.assertEqual(changes["case-002"], "new warning")
        self.assertEqual(report["summary"]["unchanged"], 3)

    def test_markdown(self) -> None:
        result = self.run_cli("--outputs", str(CANDIDATE), "--markdown")
        self.assertIn("| case-001 | FAIL |", result.stdout)


if __name__ == "__main__":
    unittest.main()
