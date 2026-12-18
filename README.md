[![CI](https://github.com/notrlck/prompt-eval-mini/actions/workflows/ci.yml/badge.svg)](https://github.com/notrlck/prompt-eval-mini/actions/workflows/ci.yml)

# prompt-eval-mini

A tiny, versioned prompt and model regression suite that runs on the Python 3 standard library. It replaces vibes-based checking ("this output looks fine") with deterministic checks over JSON shape and keys, required and forbidden strings, and hard/soft length budgets.

## Why Deterministic Evaluation

Model or prompt changes are easy to ship accidentally when review depends on reading a few outputs by hand. A small deterministic suite catches the boring regressions immediately:

- **JSON validity, required keys, and key types** — A structured response that drops a field or returns a string where a number is expected fails the check, every time.
- **Forbidden strings** — Prompt drift or policy leakage such as placeholder text or overconfident wording becomes a hard failure.
- **Length and token budgets** — `max_chars` is a hard ceiling; `warn_over_chars` is a soft budget that produces a visible warning without failing the run.
- **Baseline vs. candidate outputs** — Store expected-good model outputs alongside a candidate run and diff their verdicts in CI.

No LLM judge, network call, or third-party package is involved. Every check is deterministic and reproducible.

## Quick Start

Run the suite against the passing baseline (exit `0`):

```bash
python3 runner/eval_run.py --suite evals/sample_suite.jsonl --outputs evals/baseline_outputs.jsonl
```

The runner defaults to the sample suite and baseline outputs, so this also works:

```bash
python3 runner/eval_run.py
```

Run against the synthetic candidate outputs (one hard regression and one warning; exits `1`):

```bash
python3 runner/eval_run.py --suite evals/sample_suite.jsonl --outputs evals/candidate_outputs.jsonl
```

Machine-readable output is available with `--json`:

```bash
python3 runner/eval_run.py --json
```

## Repository Layout

```text
prompt-eval-mini/
├── README.md
├── .github/
│   └── workflows/
│       └── ci.yml                  # Runs the baseline eval on push and pull request
├── evals/
│   ├── sample_suite.jsonl          # Five synthetic eval cases
│   ├── baseline_outputs.jsonl      # Synthetic baseline outputs (all PASS)
│   └── candidate_outputs.jsonl     # Synthetic candidate outputs (1 FAIL, 1 WARN)
├── runner/
│   └── eval_run.py                 # Stdlib-only CLI evaluator
├── LICENSE
└── .gitignore
```

## Eval Suite Format

`evals/sample_suite.jsonl` has one JSON object per line:

```json
{
  "id": "case-001",
  "name": "support-ticket-json",
  "prompt": "Return only JSON with keys summary, priority, and confidence ...",
  "checks": {
    "require_json": true,
    "required_keys": ["summary", "priority", "confidence"],
    "key_types": {"summary": "string", "priority": "string", "confidence": "number"},
    "forbidden_strings": ["guaranteed", "TODO"],
    "max_chars": 260,
    "warn_over_chars": 200
  }
}
```

Supported checks:

| Check | Behavior |
| --- | --- |
| `require_json` | Parse the output as JSON and require an object at the root |
| `required_keys` | Each listed key must exist in the parsed JSON object |
| `key_types` | Validate top-level types: `string`, `number`, `integer`, `boolean`, `array`, `object`, `null` |
| `forbidden_strings` | Case-insensitive substring match; any hit is a hard failure |
| `max_chars` | Raw output length above this limit is a hard failure |
| `warn_over_chars` | Raw output length above this limit emits a warning (not a failure) |

## Outputs Format

Outputs files are JSONL with one object per line:

```json
{"id": "case-001", "output": "{\"summary\": \"...\", \"priority\": \"high\", \"confidence\": 0.92}"}
```

The runner matches outputs to suite cases by `id`. A missing output for a case is a hard failure. Duplicate output ids or malformed JSONL abort the run with exit code `3`.

## Verdicts and Exit Codes

| Verdict | Meaning | Exit code |
| --- | --- | --- |
| `PASS` | All hard checks passed and no warnings were emitted | `0` |
| `WARN` | All hard checks passed, but at least one soft budget warning fired | `0` (warnings do not fail the run) |
| `FAIL` | At least one hard check failed | `1` |

Configuration, input, or file errors exit `3`. The included workflow runs the baseline suite on every push and pull request and asserts a green exit.
