# Agent Instructions for Freefall / Pip

## Evals & Regression Checks

- **Entry-point skill:** Read `.agents/skills/evals-start/SKILL.md` before creating or editing evals.
- **Pip eval suite:** See `evals/pip/README.md` and `evals/pip/SCHEMA.md`.
- **Default workflow:**
  1. Start from an **observed failure** (thread, trace, or bug), never vanity metrics.
  2. Write a **deterministic code evaluator** first (`write-code-eval`) with both a passing `oracle` and a failing `wrong` negative control.
  3. Only reach for an LLM judge (`write-judge-prompt` + `validate-evaluator`) when code cannot check the rule.
- **Run locally:**
  - `python scripts/pip_eval.py --validate`
  - `python scripts/pip_eval.py --suite smoke --mode replay --check`
  - `python scripts/pip_eval.py --probe --check`

## Constraints

- **Local only:** Do NOT create, enable, or trigger GitHub Actions or remote cloud CI for evals.
- **Desktop safety:** Default tests and evals must run offline/headlessly without stealing window focus, capturing the mouse cursor, or playing audio.
- **No false `done`:** Grade actual end state and event traces — never trust assistant text ("Done") or TTS claims alone.
