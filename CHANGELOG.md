# Changelog

## v0.1.0-beta

First tagged release.

- Checks saved model outputs against a versioned suite: JSON keys and types, a JSON Schema subset, required and forbidden text or patterns, and length limits.
- `--baseline` compares two sets of outputs and fails only on regressions.
- Strict JSON parsing: NaN and duplicate keys are rejected, and so are unknown checks in a suite.
- Text, JSON, and Markdown reports, with exit code 3 for input errors.
