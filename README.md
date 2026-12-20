[![CI](https://github.com/notrlck/prompt-eval-mini/actions/workflows/ci.yml/badge.svg)](https://github.com/notrlck/prompt-eval-mini/actions/workflows/ci.yml)

# prompt-eval-mini

A small, versioned prompt and model regression suite that runs on the Python 3 standard library. It replaces vibes-based checking ("this output looks fine") with deterministic checks: strict JSON parsing, a JSON Schema subset, required and forbidden strings or patterns, and hard and soft length budgets. A baseline comparison mode fails CI only when a case newly breaks.

## Why Deterministic Evaluation

A prompt or model change is easy to ship by accident when review means reading a few outputs by hand. A small deterministic suite catches the boring regressions every time:

- **Structure.** Outputs must parse as strict JSON (no `NaN`, no duplicate keys, no Markdown code fences). They must have the required keys and types and satisfy a schema: enums, numeric ranges, array sizes, string lengths, and no unexpected properties.
- **Content.** Required strings must appear. Forbidden strings and regex patterns must not, for example placeholder text, overconfident wording, or Markdown in a plain-text answer.
- **Budgets.** `max_chars` is a hard ceiling. `warn_over_chars` is a soft budget that produces a visible `WARN` without failing the run.
- **Regressions, not noise.** `--baseline` compares the candidate's verdicts with a baseline run, so CI blocks newly broken cases and not failures you already know about.

No LLM judge, network call, or third-party package is involved, so every run is reproducible.

## Quick Start

```bash
python runner/eval_run.py                                             # baseline outputs: 5 PASS, exit 0
python runner/eval_run.py --outputs evals/candidate_outputs.jsonl     # 1 FAIL, 1 WARN, exit 1
python runner/eval_run.py --baseline evals/baseline_outputs.jsonl \
                          --outputs evals/candidate_outputs.jsonl     # regression check, exit 1
```

```text
+----------+----------+-----------+-------------+------------------------------------------------------+
| Case     | Baseline | Candidate | Change      | Candidate details                                    |
+----------+----------+-----------+-------------+------------------------------------------------------+
| case-001 | PASS     | FAIL      | regressed   | FAIL: schema $: missing required property 'priority' |
| case-002 | PASS     | WARN      | new warning | WARN: length 255 > warn_over_chars 220               |
| case-003 | PASS     | PASS      | unchanged   | ok                                                   |
| case-004 | PASS     | PASS      | unchanged   | ok                                                   |
| case-005 | PASS     | PASS      | unchanged   | ok                                                   |
+----------+----------+-----------+-------------+------------------------------------------------------+
Summary: 1 regressed, 1 new warning, 0 still failing, 0 fixed, 0 improved, 3 unchanged | exit code: 1
```

Add `--json` for a machine-readable report or `--markdown` for a pull request comment or CI job summary.

## Checks

Each suite line has an `id`, an optional `name` and `prompt`, and a `checks` object:

| Check | Kind | Behavior |
| --- | --- | --- |
| `require_json` | hard | Output must parse as strict JSON with an object at the root |
| `required_keys` | hard | Each top-level key must exist (implies `require_json`) |
| `key_types` | hard | Top-level key types: `string`, `number`, `integer`, `boolean`, `array`, `object`, `null` |
| `json_schema` | hard | Output must satisfy a [JSON Schema subset](#json-schema-subset); the root may be any type |
| `required_strings` | hard | Each string must appear (case-insensitive) |
| `forbidden_strings` | hard | No string may appear (case-insensitive) |
| `required_patterns` | hard | Each Python regex must match somewhere in the output |
| `forbidden_patterns` | hard | No Python regex may match |
| `max_chars` | hard | Output length above this limit fails |
| `warn_over_chars` | soft | Output length above this limit warns; must not exceed `max_chars` |

The loader fails closed. Unknown check names such as a misspelled `forbiden_strings`, invalid regexes, wrong value types, and a `warn_over_chars` above `max_chars` (that warning could never fire) all abort the run with exit code `3`. None of them is silently ignored.

### JSON Schema Subset

| Keywords | Applies to |
| --- | --- |
| `type` (a name or a list of names) | any value; `2.0` is an integer, `true` is never a number |
| `enum`, `const` | any value; JSON equality, so `1 == 1.0` but `true != 1` |
| `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum` | numbers |
| `minLength`, `maxLength`, `pattern` | strings |
| `items`, `minItems`, `maxItems` | arrays |
| `properties`, `required`, `additionalProperties` (boolean) | objects |

Annotations (`title`, `description`, `default`, `examples`, `$schema`, `$id`, `$comment`) are allowed and ignored. Any other keyword, such as `oneOf` or `$ref`, is rejected when the suite loads, so a schema never looks stricter than it is.

```json
{
  "id": "case-001",
  "checks": {
    "json_schema": {
      "type": "object",
      "required": ["summary", "priority", "confidence"],
      "additionalProperties": false,
      "properties": {
        "summary": {"type": "string", "minLength": 10, "maxLength": 120},
        "priority": {"enum": ["low", "medium", "high"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1}
      }
    },
    "forbidden_strings": ["guaranteed", "TODO"],
    "max_chars": 260,
    "warn_over_chars": 200
  }
}
```

## Baseline Comparison

`--baseline FILE` evaluates the baseline outputs and the candidate outputs against the same suite and names each case's transition:

| Change | Baseline → candidate | Blocks CI |
| --- | --- | --- |
| `regressed` | `PASS` or `WARN` → `FAIL` | yes |
| `new warning` | `PASS` → `WARN` | no |
| `still failing` | `FAIL` → `FAIL` | no |
| `fixed` | `FAIL` → `PASS` or `WARN` | no |
| `improved` | `WARN` → `PASS` | no |
| `unchanged` | same verdict | no |

Only regressions exit `1`. You can adopt the suite on a model that already fails some cases, block anything new from breaking, and tighten the baseline as fixes land.

## Outputs Format

```json
{"id": "case-001", "output": "{\"summary\": \"...\", \"priority\": \"high\", \"confidence\": 0.92}"}
```

Outputs match suite cases by `id`. A missing output is a hard failure for that case. Output ids that are not in the suite are listed in a note. Duplicate ids and malformed JSONL abort the run with exit code `3`.

## Verdicts and Exit Codes

| Verdict | Meaning |
| --- | --- |
| `PASS` | Every hard check passed and no soft budget fired |
| `WARN` | Every hard check passed, but a soft budget fired |
| `FAIL` | At least one hard check failed |

| Exit code | Evaluate mode | Compare mode (`--baseline`) |
| --- | --- | --- |
| `0` | No case failed | No case regressed |
| `1` | At least one case failed | At least one case regressed |
| `3` | Input, suite, or usage error | Input, suite, or usage error |

## CI Usage

```yaml
- name: Prompt regression gate
  run: python runner/eval_run.py --baseline evals/baseline_outputs.jsonl --outputs out/candidate.jsonl

- name: Report
  if: always()
  run: python runner/eval_run.py --baseline evals/baseline_outputs.jsonl --outputs out/candidate.jsonl --markdown >> "$GITHUB_STEP_SUMMARY"
```

This repository's [workflow](.github/workflows/ci.yml) runs the unit tests on Linux, Windows, and macOS with Python 3.10 and the latest 3.x. It also proves the gate can fail: the baseline must exit `0`, while the candidate and the regression comparison must exit exactly `1`.

## Testing

```bash
python -m unittest discover -s tests -v
```

The suite covers the schema validator (types, JSON equality, bounds, nesting, and rejection of unsupported keywords), every check kind, strict JSON parsing, the compare-mode transitions, the loaders, and the CLI exit codes.

## Repository Layout

```text
prompt-eval-mini/
├── runner/eval_run.py              # Stdlib-only evaluator and CLI
├── evals/sample_suite.jsonl        # Five synthetic cases using every check kind
├── evals/baseline_outputs.jsonl    # Synthetic outputs that pass
├── evals/candidate_outputs.jsonl   # One regression (missing key) and one soft-budget warning
├── tests/test_eval_run.py          # unittest suite
└── .github/workflows/ci.yml        # OS x Python matrix, exact exit-code checks
```
