#!/usr/bin/env python3
"""Deterministic prompt and model regression evaluator (stdlib only).

Compares a JSONL eval suite against a JSONL outputs file. Each output is
checked for JSON validity, required keys and key types, forbidden strings,
and hard/soft length budgets.

Verdicts and exit codes:

* PASS  - every hard check passed and no warnings were emitted (exit 0)
* WARN  - hard checks passed, but at least one soft budget warning fired (exit 0)
* FAIL / any hard failure in the run exits 1
* Input or configuration errors exit 3
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SUITE = ROOT / "evals" / "sample_suite.jsonl"
DEFAULT_OUTPUTS = ROOT / "evals" / "baseline_outputs.jsonl"

SUPPORTED_KEY_TYPES = {
    "string",
    "number",
    "integer",
    "boolean",
    "array",
    "object",
    "null",
}


def _iter_jsonl(path: Path):
    """Yield (line_number, object) pairs from a JSONL file."""
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path.name}:{line_number}: invalid JSON: {exc.msg}"
                ) from exc
            if not isinstance(value, dict):
                raise ValueError(
                    f"{path.name}:{line_number}: each line must be a JSON object"
                )
            yield line_number, value


def load_suite(path: Path) -> list[dict[str, Any]]:
    """Load and validate suite cases from a JSONL file."""
    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_number, record in _iter_jsonl(path):
        case_id = record.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError(
                f"{path.name}:{line_number}: case must have a non-empty string 'id'"
            )
        if case_id in seen_ids:
            raise ValueError(f"{path.name}:{line_number}: duplicate case id '{case_id}'")
        seen_ids.add(case_id)

        checks = record.get("checks")
        if not isinstance(checks, dict):
            raise ValueError(
                f"{path.name}:{line_number}: case '{case_id}' must have a 'checks' object"
            )

        for key in ("required_keys", "forbidden_strings"):
            value = checks.get(key, [])
            if not isinstance(value, list) or any(
                not isinstance(item, str) for item in value
            ):
                raise ValueError(
                    f"{path.name}:{line_number}: case '{case_id}' field '{key}' "
                    "must be a list of strings"
                )

        key_types = checks.get("key_types", {})
        if not isinstance(key_types, dict):
            raise ValueError(
                f"{path.name}:{line_number}: case '{case_id}' field 'key_types' "
                "must be an object"
            )
        for key_name, expected_type in key_types.items():
            if expected_type not in SUPPORTED_KEY_TYPES:
                raise ValueError(
                    f"{path.name}:{line_number}: case '{case_id}' key '{key_name}' "
                    f"uses unsupported type '{expected_type}'"
                )

        for key in ("max_chars", "warn_over_chars"):
            value = checks.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(
                    f"{path.name}:{line_number}: case '{case_id}' field '{key}' "
                    "must be a non-negative integer"
                )

        cases.append(record)

    if not cases:
        raise ValueError(f"{path.name}: suite contains no cases")
    return cases


def load_outputs(path: Path) -> dict[str, str]:
    """Load output id -> string mappings from a JSONL file."""
    outputs: dict[str, str] = {}
    for line_number, record in _iter_jsonl(path):
        output_id = record.get("id")
        if not isinstance(output_id, str) or not output_id:
            raise ValueError(
                f"{path.name}:{line_number}: output must have a non-empty string 'id'"
            )
        output_text = record.get("output")
        if not isinstance(output_text, str):
            raise ValueError(
                f"{path.name}:{line_number}: output '{output_id}' must have string 'output'"
            )
        if output_id in outputs:
            raise ValueError(
                f"{path.name}:{line_number}: duplicate output id '{output_id}'"
            )
        outputs[output_id] = output_text
    return outputs


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return False


def evaluate_case(case: dict[str, Any], outputs: dict[str, str]) -> dict[str, Any]:
    """Evaluate one case against its matching output."""
    case_id = case["id"]
    checks = case["checks"]
    failures: list[str] = []
    warnings: list[str] = []

    max_chars = checks.get("max_chars")
    warn_over_chars = checks.get("warn_over_chars")

    if case_id not in outputs:
        failures.append("missing output")
        return {
            "id": case_id,
            "name": case.get("name", case_id),
            "verdict": "FAIL",
            "failures": failures,
            "warnings": warnings,
            "length": 0,
            "max_chars": max_chars,
            "warn_over_chars": warn_over_chars,
        }

    output = outputs[case_id]
    length = len(output)

    if max_chars is not None and length > max_chars:
        failures.append(f"length {length} > max_chars {max_chars}")
    elif warn_over_chars is not None and length > warn_over_chars:
        warnings.append(f"length {length} > warn_over_chars {warn_over_chars}")

    for needle in checks.get("forbidden_strings", []):
        if needle.lower() in output.lower():
            failures.append(f"forbidden string {needle!r}")

    require_json = bool(checks.get("require_json", False))
    required_keys = checks.get("required_keys", [])
    key_types = checks.get("key_types", {})
    needs_json = require_json or bool(required_keys) or bool(key_types)

    parsed: Any = None
    if needs_json:
        try:
            parsed = json.loads(output.strip())
        except json.JSONDecodeError as exc:
            failures.append(f"invalid JSON: {exc.msg}")
            parsed = None
        else:
            if not isinstance(parsed, dict):
                failures.append(
                    f"JSON root must be an object, got {_type_name(parsed)}"
                )
                parsed = None

    if isinstance(parsed, dict):
        for key in required_keys:
            if key not in parsed:
                failures.append(f"missing key {key!r}")
        for key, expected_type in key_types.items():
            if key in parsed and not _matches_type(parsed[key], expected_type):
                actual_type = _type_name(parsed[key])
                failures.append(
                    f"key {key!r} expected {expected_type}, got {actual_type}"
                )

    if failures:
        verdict = "FAIL"
    elif warnings:
        verdict = "WARN"
    else:
        verdict = "PASS"

    return {
        "id": case_id,
        "name": case.get("name", case_id),
        "verdict": verdict,
        "failures": failures,
        "warnings": warnings,
        "length": length,
        "max_chars": max_chars,
        "warn_over_chars": warn_over_chars,
    }


def format_table(headers: list[str], rows: list[list[Any]]) -> str:
    """Render an ASCII table with aligned columns."""
    cells = [[str(cell) for cell in row] for row in rows]
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in cells))
        if cells
        else len(headers[i])
        for i in range(len(headers))
    ]
    separator = "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    def render(row: list[str]) -> str:
        return (
            "| "
            + " | ".join(row[i].ljust(widths[i]) for i in range(len(headers)))
            + " |"
        )

    lines = [separator, render([str(h) for h in headers]), separator]
    lines.extend(render(row) for row in cells)
    lines.append(separator)
    return "\n".join(lines)


def build_report(
    results: list[dict[str, Any]], suite_path: Path, outputs_path: Path
) -> dict[str, Any]:
    passed = sum(result["verdict"] == "PASS" for result in results)
    warned = sum(result["verdict"] == "WARN" for result in results)
    failed = sum(result["verdict"] == "FAIL" for result in results)
    exit_code = 1 if failed else 0
    return {
        "suite": suite_path.as_posix(),
        "outputs": outputs_path.as_posix(),
        "summary": {
            "total_cases": len(results),
            "passed": passed,
            "warned": warned,
            "failed": failed,
            "hard_failures": sum(len(result["failures"]) for result in results),
            "warnings": sum(len(result["warnings"]) for result in results),
            "exit_code": exit_code,
        },
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare a prompt eval suite against JSONL model outputs."
    )
    parser.add_argument(
        "--suite",
        type=Path,
        default=DEFAULT_SUITE,
        help="Path to suite JSONL (default: evals/sample_suite.jsonl)",
    )
    parser.add_argument(
        "--outputs",
        type=Path,
        default=DEFAULT_OUTPUTS,
        help="Path to outputs JSONL (default: evals/baseline_outputs.jsonl)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the evaluation report as JSON",
    )
    args = parser.parse_args(argv)

    try:
        cases = load_suite(args.suite)
        outputs = load_outputs(args.outputs)
        results = [evaluate_case(case, outputs) for case in cases]
        report = build_report(results, args.suite, args.outputs)
    except (OSError, ValueError, KeyError) as exc:
        print(f"eval_run: error: {exc}", file=sys.stderr)
        return 3

    exit_code = report["summary"]["exit_code"]

    if args.json:
        print(json.dumps(report, indent=2))
        return exit_code

    table_rows: list[list[Any]] = []
    for result in results:
        failures = result["failures"]
        warnings = result["warnings"]
        details: list[str] = []
        details.extend(f"FAIL: {item}" for item in failures)
        details.extend(f"WARN: {item}" for item in warnings)
        table_rows.append(
            [
                result["id"],
                result["verdict"],
                str(len(failures)),
                str(len(warnings)),
                "; ".join(details) if details else "ok",
            ]
        )

    print(
        format_table(
            ["Case", "Verdict", "Hard failures", "Warnings", "Details"],
            table_rows,
        )
    )
    summary = report["summary"]
    print(
        f"Summary: {summary['passed']} PASS, {summary['warned']} WARN, "
        f"{summary['failed']} FAIL | hard failures: {summary['hard_failures']} | "
        f"warnings: {summary['warnings']} | exit code: {exit_code}"
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
