# Lessons

Technical lessons that apply across subsystems. Keep at most 40 entries; when the file is full,
remove the oldest entry with the lowest count to make room. This file holds technical content only:
no names, personal detail, or private context.

## Move release pins in the same change that adds a surface

Why: the denominator and bindings tests fail on the next unrelated change otherwise.

Evidence: `release_acceptance/denominator.json` reason history.

Seen: 1 times, last 2026-12-07

## Run the database suites one at a time

Why: they share the `pitwall_test` database and reset its schema.

Evidence: `make test-int`.

Seen: 1 times, last 2026-12-07

## CI parity means running `ci.yml`'s commands, not a subset

Why: whole-tree ruff, the lint job, semgrep and pip-audit catch what `src/` and `tests/` checks
miss.

Evidence: `.github/workflows/ci.yml`.

Seen: 1 times, last 2026-12-07

## Renames are pinned by tests

Why: tests assert old command and plugin names.

Evidence: grep `tests/` for the old name before renaming.

Seen: 1 times, last 2026-12-07

## Harness output is the source of truth for failures

Why: providers word the same limit differently per harness, and some retry for days before the run
times out.

Evidence: `tests/agents/test_failure.py`.

Seen: 1 times, last 2026-12-07

## Shim entry paths stay light

Why: shims start per dispatch.

Evidence: `tests/test_startup_imports.py`, `tests/agents/test_dispatch_import_weight.py`.

Seen: 1 times, last 2026-12-07
