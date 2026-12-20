#!/usr/bin/env python3
"""Deterministic prompt and model regression evaluator (stdlib only).

Checks each model output in a JSONL file against the matching case in a JSONL
suite: strict JSON parsing, required keys and key types, a JSON Schema
subset, required or forbidden strings and regex patterns, and hard and soft
character-length budgets.

Case verdicts:

* PASS - every hard check passed and no soft budget fired
* WARN - every hard check passed, but a soft budget fired
* FAIL - at least one hard check failed

Exit codes: 0 when no case fails, 1 when any case fails, 3 on input, suite,
or usage errors.

With ``--baseline FILE`` the runner evaluates a baseline outputs file and
the candidate outputs against the same suite and compares verdicts. It exits
1 only when a case regresses (its verdict becomes FAIL). Failures already
present in the baseline are reported but do not block, so a suite can be
adopted on an imperfect model and ratchet quality upward.

Uses only the Python standard library (3.10+).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, NoReturn

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SUITE = ROOT / "evals" / "sample_suite.jsonl"
DEFAULT_OUTPUTS = ROOT / "evals" / "baseline_outputs.jsonl"
ERROR_EXIT_CODE = 3

JSON_TYPES = ("string", "number", "integer", "boolean", "array", "object", "null")
STRING_LIST_CHECKS = ("required_keys", "required_strings", "forbidden_strings")
PATTERN_CHECKS = ("required_patterns", "forbidden_patterns")
LENGTH_CHECKS = ("max_chars", "warn_over_chars")
KNOWN_CHECKS = frozenset(
    {"require_json", "key_types", "json_schema", *STRING_LIST_CHECKS, *PATTERN_CHECKS, *LENGTH_CHECKS}
)

SCHEMA_ANNOTATIONS = frozenset({"$schema", "$id", "$comment", "title", "description", "default", "examples"})
SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "enum",
        "const",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    }
)

CHANGE_ORDER = ("regressed", "new warning", "still failing", "fixed", "improved", "unchanged")


# --------------------------------------------------------------------------
# JSON helpers
# --------------------------------------------------------------------------


def json_type(value: Any) -> str:
    """Return the JSON type name of a parsed value."""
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


def is_type(value: Any, expected: str) -> bool:
    """JSON Schema type test: booleans are never numbers; 2.0 is an integer."""
    actual = json_type(value)
    if expected == "number":
        return actual in ("integer", "number")
    if expected == "integer":
        return actual == "integer" or (actual == "number" and float(value).is_integer())
    return actual == expected


def json_equal(left: Any, right: Any) -> bool:
    """JSON equality: 1 == 1.0, but true != 1 (unlike Python's ==)."""
    left_type, right_type = json_type(left), json_type(right)
    numeric = ("integer", "number")
    if left_type in numeric and right_type in numeric:
        return bool(left == right)
    if left_type != right_type:
        return False
    if left_type == "array":
        return len(left) == len(right) and all(json_equal(a, b) for a, b in zip(left, right))
    if left_type == "object":
        return left.keys() == right.keys() and all(json_equal(left[key], right[key]) for key in left)
    return bool(left == right)


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def parse_strict_json(text: str) -> Any:
    """Parse JSON, rejecting NaN/Infinity and duplicate keys, which json.loads accepts."""
    return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_reject_duplicates)


# --------------------------------------------------------------------------
# JSON Schema subset
# --------------------------------------------------------------------------


def _compile(pattern: Any, where: str) -> re.Pattern[str]:
    if not isinstance(pattern, str):
        raise ValueError(f"{where} must be a string")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{where}: invalid regular expression: {exc}") from exc


def _non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def check_schema(schema: Any, where: str) -> None:
    """Reject schemas with unsupported keywords or malformed keyword values.

    Failing closed matters here: a misspelled or unsupported keyword would
    otherwise be ignored and let invalid outputs pass.
    """
    if not isinstance(schema, dict):
        raise ValueError(f"{where} must be an object")
    for key, value in schema.items():
        at = f"{where}.{key}"
        if key in SCHEMA_ANNOTATIONS:
            continue
        if key not in SCHEMA_KEYWORDS:
            raise ValueError(f"{where} uses unsupported JSON Schema keyword {key!r}")
        if key == "type":
            types = value if isinstance(value, list) else [value]
            if not types or any(item not in JSON_TYPES for item in types):
                raise ValueError(f"{at} must be a JSON type name or a list of them")
        elif key == "enum":
            if not isinstance(value, list) or not value:
                raise ValueError(f"{at} must be a non-empty list")
        elif key == "properties":
            if not isinstance(value, dict):
                raise ValueError(f"{at} must be an object")
            for name, subschema in value.items():
                check_schema(subschema, f"{at}.{name}")
        elif key == "required":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{at} must be a list of strings")
        elif key == "additionalProperties":
            if not isinstance(value, bool):
                raise ValueError(f"{at} must be true or false")
        elif key == "items":
            check_schema(value, at)
        elif key in ("minItems", "maxItems", "minLength", "maxLength"):
            if not _non_negative_int(value):
                raise ValueError(f"{at} must be a non-negative integer")
        elif key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{at} must be a finite number")
        elif key == "pattern":
            _compile(value, at)


def validate_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a parsed value against a checked schema; return error messages."""
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(is_type(value, expected) for expected in types):
            return [f"{path}: expected {' or '.join(types)}, got {json_type(value)}"]

    errors: list[str] = []
    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(f"{path}: expected {json.dumps(schema['const'])}")
    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        errors.append(f"{path}: {json.dumps(value)} is not one of {json.dumps(schema['enum'])}")

    if json_type(value) in ("integer", "number"):
        bounds = (
            ("minimum", lambda limit: value < limit, "<"),
            ("maximum", lambda limit: value > limit, ">"),
            ("exclusiveMinimum", lambda limit: value <= limit, "<="),
            ("exclusiveMaximum", lambda limit: value >= limit, ">="),
        )
        for keyword, violates, symbol in bounds:
            if keyword in schema and violates(schema[keyword]):
                errors.append(f"{path}: {value} {symbol} {keyword} {schema[keyword]}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: length {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: length {len(value)} > maxLength {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: {len(value)} items < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: {len(value)} items > maxItems {schema['maxItems']}")
        if "items" in schema:
            for index, item in enumerate(value):
                errors.extend(validate_schema(item, schema["items"], f"{path}[{index}]"))

    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}: missing required property {name!r}")
        properties = schema.get("properties", {})
        for name, subschema in properties.items():
            if name in value:
                errors.extend(validate_schema(value[name], subschema, f"{path}.{name}"))
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                errors.append(f"{path}: unexpected properties {', '.join(map(repr, extra))}")
    return errors


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _iter_jsonl(path: Path):
    """Yield (line_number, object) pairs from a JSONL file."""
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                value = parse_strict_json(line)
            except ValueError as exc:
                raise ValueError(f"{path.name}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"{path.name}:{line_number}: each line must be a JSON object")
            yield line_number, value


def _check_case_checks(checks: dict[str, Any], where: str) -> None:
    unknown = sorted(set(checks) - KNOWN_CHECKS)
    if unknown:
        raise ValueError(
            f"{where}: unknown check(s) {', '.join(unknown)}; "
            f"supported: {', '.join(sorted(KNOWN_CHECKS))}"
        )
    if "require_json" in checks and not isinstance(checks["require_json"], bool):
        raise ValueError(f"{where}: 'require_json' must be true or false")
    for key in STRING_LIST_CHECKS + PATTERN_CHECKS:
        value = checks.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{where}: '{key}' must be a list of strings")
    for key in PATTERN_CHECKS:
        for index, pattern in enumerate(checks.get(key, [])):
            _compile(pattern, f"{where}: {key}[{index}]")
    key_types = checks.get("key_types", {})
    if not isinstance(key_types, dict):
        raise ValueError(f"{where}: 'key_types' must be an object")
    for key_name, expected in key_types.items():
        if expected not in JSON_TYPES:
            raise ValueError(f"{where}: key {key_name!r} uses unsupported type {expected!r}")
    if "json_schema" in checks:
        check_schema(checks["json_schema"], f"{where}: json_schema")
    for key in LENGTH_CHECKS:
        if key in checks and not _non_negative_int(checks[key]):
            raise ValueError(f"{where}: '{key}' must be a non-negative integer")
    if "max_chars" in checks and "warn_over_chars" in checks and checks["warn_over_chars"] > checks["max_chars"]:
        raise ValueError(f"{where}: 'warn_over_chars' must not exceed 'max_chars', or the warning never fires")


def load_suite(path: Path) -> list[dict[str, Any]]:
    """Load and validate suite cases from a JSONL file."""
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line_number, record in _iter_jsonl(path):
        where = f"{path.name}:{line_number}"
        case_id = record.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError(f"{where}: case must have a non-empty string 'id'")
        if case_id in seen:
            raise ValueError(f"{where}: duplicate case id {case_id!r}")
        seen.add(case_id)
        checks = record.get("checks")
        if not isinstance(checks, dict):
            raise ValueError(f"{where}: case {case_id!r} must have a 'checks' object")
        _check_case_checks(checks, f"{where}: case {case_id!r}")
        cases.append(record)
    if not cases:
        raise ValueError(f"{path.name}: suite contains no cases")
    return cases


def load_outputs(path: Path) -> dict[str, str]:
    """Load ``{"id": ..., "output": ...}`` records into an id -> text map."""
    outputs: dict[str, str] = {}
    for line_number, record in _iter_jsonl(path):
        where = f"{path.name}:{line_number}"
        output_id = record.get("id")
        if not isinstance(output_id, str) or not output_id:
            raise ValueError(f"{where}: output must have a non-empty string 'id'")
        if not isinstance(record.get("output"), str):
            raise ValueError(f"{where}: output {output_id!r} must have a string 'output'")
        if output_id in outputs:
            raise ValueError(f"{where}: duplicate output id {output_id!r}")
        outputs[output_id] = record["output"]
    return outputs


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def _json_failures(checks: dict[str, Any], output: str) -> list[str]:
    required_keys = checks.get("required_keys", [])
    key_types = checks.get("key_types", {})
    schema = checks.get("json_schema")
    wants_object = bool(checks.get("require_json")) or bool(required_keys) or bool(key_types)
    if not wants_object and schema is None:
        return []

    try:
        parsed = parse_strict_json(output.strip())
    except ValueError as exc:
        return [f"invalid JSON: {exc}"]

    failures: list[str] = []
    if wants_object:
        if not isinstance(parsed, dict):
            failures.append(f"JSON root must be an object, got {json_type(parsed)}")
        else:
            failures.extend(f"missing key {key!r}" for key in required_keys if key not in parsed)
            for key, expected in key_types.items():
                if key in parsed and not is_type(parsed[key], expected):
                    failures.append(f"key {key!r} expected {expected}, got {json_type(parsed[key])}")
    if schema is not None:
        failures.extend(f"schema {error}" for error in validate_schema(parsed, schema))
    return failures


def evaluate_case(case: dict[str, Any], output: str | None) -> dict[str, Any]:
    """Run every check of one case against its output (None = missing)."""
    checks = case["checks"]
    failures: list[str] = []
    warnings: list[str] = []
    length = 0

    if output is None:
        failures.append("missing output")
    else:
        length = len(output)
        max_chars = checks.get("max_chars")
        warn_over = checks.get("warn_over_chars")
        if max_chars is not None and length > max_chars:
            failures.append(f"length {length} > max_chars {max_chars}")
        elif warn_over is not None and length > warn_over:
            warnings.append(f"length {length} > warn_over_chars {warn_over}")

        folded = output.casefold()
        failures.extend(
            f"missing required string {needle!r}"
            for needle in checks.get("required_strings", [])
            if needle.casefold() not in folded
        )
        failures.extend(
            f"forbidden string {needle!r}"
            for needle in checks.get("forbidden_strings", [])
            if needle.casefold() in folded
        )
        failures.extend(
            f"no match for required pattern {pattern!r}"
            for pattern in checks.get("required_patterns", [])
            if not re.search(pattern, output)
        )
        for pattern in checks.get("forbidden_patterns", []):
            match = re.search(pattern, output)
            if match:
                failures.append(f"forbidden pattern {pattern!r} matched {match.group(0)[:40]!r}")
        failures.extend(_json_failures(checks, output))

    verdict = "FAIL" if failures else "WARN" if warnings else "PASS"
    return {
        "id": case["id"],
        "name": case.get("name", case["id"]),
        "verdict": verdict,
        "failures": failures,
        "warnings": warnings,
        "length": length,
    }


def evaluate(cases: list[dict[str, Any]], outputs: dict[str, str]) -> list[dict[str, Any]]:
    return [evaluate_case(case, outputs.get(case["id"])) for case in cases]


def classify_change(before: str, after: str) -> str:
    """Name the verdict transition of one case between baseline and candidate."""
    if after == "FAIL":
        return "still failing" if before == "FAIL" else "regressed"
    if before == "FAIL":
        return "fixed"
    if before == "PASS" and after == "WARN":
        return "new warning"
    if before == "WARN" and after == "PASS":
        return "improved"
    return "unchanged"


def _display(path: Path) -> str:
    """Show paths relative to the working directory so reports stay portable."""
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _unmatched(cases: list[dict[str, Any]], outputs: dict[str, str]) -> list[str]:
    case_ids = {case["id"] for case in cases}
    return sorted(output_id for output_id in outputs if output_id not in case_ids)


def build_evaluate_report(
    cases: list[dict[str, Any]], outputs: dict[str, str], suite: Path, outputs_path: Path
) -> dict[str, Any]:
    results = evaluate(cases, outputs)
    failed = sum(result["verdict"] == "FAIL" for result in results)
    return {
        "mode": "evaluate",
        "suite": _display(suite),
        "outputs": _display(outputs_path),
        "summary": {
            "total_cases": len(results),
            "passed": sum(result["verdict"] == "PASS" for result in results),
            "warned": sum(result["verdict"] == "WARN" for result in results),
            "failed": failed,
            "hard_failures": sum(len(result["failures"]) for result in results),
            "warnings": sum(len(result["warnings"]) for result in results),
            "exit_code": 1 if failed else 0,
        },
        "unmatched_outputs": _unmatched(cases, outputs),
        "cases": results,
    }


def build_compare_report(
    cases: list[dict[str, Any]],
    baseline: dict[str, str],
    candidate: dict[str, str],
    suite: Path,
    baseline_path: Path,
    candidate_path: Path,
) -> dict[str, Any]:
    rows = []
    for before, after in zip(evaluate(cases, baseline), evaluate(cases, candidate)):
        rows.append(
            {
                "id": after["id"],
                "name": after["name"],
                "baseline": before["verdict"],
                "candidate": after["verdict"],
                "change": classify_change(before["verdict"], after["verdict"]),
                "failures": after["failures"],
                "warnings": after["warnings"],
            }
        )
    counts = {change: sum(row["change"] == change for row in rows) for change in CHANGE_ORDER}
    return {
        "mode": "compare",
        "suite": _display(suite),
        "baseline": _display(baseline_path),
        "outputs": _display(candidate_path),
        "summary": {**counts, "total_cases": len(rows), "exit_code": 1 if counts["regressed"] else 0},
        "unmatched_outputs": {
            "baseline": _unmatched(cases, baseline),
            "candidate": _unmatched(cases, candidate),
        },
        "cases": rows,
    }


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render an ASCII table with aligned columns."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    separator = "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    def render(cells: list[str]) -> str:
        return "| " + " | ".join(cell.ljust(width) for cell, width in zip(cells, widths)) + " |"

    return "\n".join([separator, render(headers), separator, *map(render, rows), separator])


def _details(failures: list[str], warnings: list[str]) -> str:
    parts = [f"FAIL: {item}" for item in failures] + [f"WARN: {item}" for item in warnings]
    return "; ".join(parts) if parts else "ok"


def _table(report: dict[str, Any]) -> tuple[list[str], list[list[str]]]:
    if report["mode"] == "compare":
        headers = ["Case", "Baseline", "Candidate", "Change", "Candidate details"]
        rows = [
            [case["id"], case["baseline"], case["candidate"], case["change"], _details(case["failures"], case["warnings"])]
            for case in report["cases"]
        ]
    else:
        headers = ["Case", "Verdict", "Hard failures", "Warnings", "Details"]
        rows = [
            [case["id"], case["verdict"], str(len(case["failures"])), str(len(case["warnings"])), _details(case["failures"], case["warnings"])]
            for case in report["cases"]
        ]
    return headers, rows


def _summary_line(report: dict[str, Any]) -> str:
    summary = report["summary"]
    if report["mode"] == "compare":
        counts = ", ".join(f"{summary[change]} {change}" for change in CHANGE_ORDER)
        return f"Summary: {counts} | exit code: {summary['exit_code']}"
    return (
        f"Summary: {summary['passed']} PASS, {summary['warned']} WARN, {summary['failed']} FAIL | "
        f"hard failures: {summary['hard_failures']} | warnings: {summary['warnings']} | "
        f"exit code: {summary['exit_code']}"
    )


def _notes(report: dict[str, Any]) -> list[str]:
    unmatched = report["unmatched_outputs"]
    groups = unmatched.items() if isinstance(unmatched, dict) else [("outputs", unmatched)]
    return [
        f"Note: {len(ids)} {label} id(s) not in the suite were ignored: {', '.join(ids)}"
        for label, ids in groups
        if ids
    ]


def render_text(report: dict[str, Any]) -> str:
    headers, rows = _table(report)
    return "\n".join([format_table(headers, rows), *_notes(report), _summary_line(report)])


def render_markdown(report: dict[str, Any]) -> str:
    headers, rows = _table(report)
    title = "Prompt regression: baseline vs candidate" if report["mode"] == "compare" else "Prompt eval report"
    sources = f"`{report['outputs']}` against `{report['suite']}`"
    if report["mode"] == "compare":
        sources += f", baseline `{report['baseline']}`"
    lines = [
        f"## {title}",
        "",
        f"Outputs: {sources}",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows)
    lines.extend(["", *_notes(report), _summary_line(report)])
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


class _ArgumentParser(argparse.ArgumentParser):
    """Usage errors exit 3 like other input errors (argparse defaults to 2)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(ERROR_EXIT_CODE, f"{self.prog}: error: {message}\n")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = _ArgumentParser(description="Evaluate JSONL model outputs against a deterministic prompt suite.")
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE, help="suite JSONL (default: evals/sample_suite.jsonl)")
    parser.add_argument(
        "--outputs",
        type=Path,
        default=DEFAULT_OUTPUTS,
        help="outputs JSONL to evaluate (default: evals/baseline_outputs.jsonl)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="baseline outputs JSONL; compare verdicts and exit 1 only on regressions",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the report as JSON")
    output.add_argument("--markdown", action="store_true", help="print the report as Markdown")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        cases = load_suite(args.suite)
        candidate = load_outputs(args.outputs)
        if args.baseline is not None:
            baseline = load_outputs(args.baseline)
            report = build_compare_report(cases, baseline, candidate, args.suite, args.baseline, args.outputs)
        else:
            report = build_evaluate_report(cases, candidate, args.suite, args.outputs)
    except (OSError, ValueError) as exc:
        print(f"eval_run: error: {exc}", file=sys.stderr)
        return ERROR_EXIT_CODE

    if args.json:
        print(json.dumps(report, indent=2))
    elif args.markdown:
        print(render_markdown(report))
    else:
        print(render_text(report))
    return report["summary"]["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
