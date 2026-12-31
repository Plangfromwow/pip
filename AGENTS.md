# Agent Instructions for Freefall / Pip

## Evals & Regression Checks

- **Entry-point skill:** Read `.agents/skills/evals-start/SKILL.md` before creating or editing evals.
- **Pip eval suite:** See `evals/pip/README.md` and `evals/pip/SCHEMA.md`.
- **Personal settings** belong in a [local profile](docs/pip-profiles.md). Use fictional profiles and temporary directories in tests. Never commit a user's settings, transcripts, screenshots or diagnostic bundles.
- **Find production coverage** with `python scripts/pip_eval.py --list`. Run `python scripts/pip_eval.py --id PIP-T3-01 --probe --check` with the affected ID. For a replay-only case, add an offline probe or grade recorded state with `--trace`. Report replay and production evidence separately.
- **Default workflow:**
  1. Start from an **observed failure** (thread, trace, or bug), never vanity metrics.
  2. Write a **deterministic code evaluator** first (`write-code-eval`) with both a passing `oracle` and a failing `wrong` negative control.
  3. Only reach for an LLM judge (`write-judge-prompt` + `validate-evaluator`) when code cannot check the rule.
- **Run locally:**
  - On Windows, `./scripts/check-pip.ps1 -Native` combines the checks below with offline Rust voice, fake-session, window targeting, capture and background input tests.
  - `python scripts/pip_eval.py --validate`
  - `python scripts/pip_eval.py --suite smoke --mode replay --check`
  - `python scripts/pip_eval.py --probe --check`

## Constraints

- **Local only:** Do NOT create, enable, or trigger GitHub Actions or remote cloud CI for evals.
- **Desktop safety:** Default tests and evals must run offline/headlessly without stealing window focus, capturing the mouse cursor, or playing audio.
- **No false `done`:** Grade actual end state and event traces — never trust assistant text ("Done") or TTS claims alone.
