# Installed Eval Skills Source

- **Repository:** `https://github.com/ai-evals-course/evals-skills`
- **Commit:** `80d5f7b0127c7572ed9e9339937adbfd7240ffeb` (v0.3.1, Apache-2.0)
- **Authors:** Shreya Shankar and Hamel Husain
- **License:** [LICENSE-evals-skills.txt](./LICENSE-evals-skills.txt)

## Installed Skills

- `evals-start` — entry-point router
- `eval-audit` — audit existing eval pipelines before trusting metrics
- `error-discovery` — trace review and failure taxonomy discovery
- `generate-synthetic-data` — dimension/tuple generation when real traces are missing
- `write-code-eval` — deterministic code evaluators for objective failure modes
- `write-judge-prompt` — single-criterion binary Pass/Fail LLM judges
- `validate-evaluator` — TPR/TNR calibration on train/dev/test splits
- `build-review-interface` — custom local annotation UI

## Omitted

- `evaluate-rag` — omitted intentionally (Pip does not use a RAG pipeline).
