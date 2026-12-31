# Pip Eval Suite (`evals/pip/`)

Offline, deterministic regression evals for **Pip** (the Windows voice, overlay, and computer-use stack in `freefall`), grounded in real failure modes observed in past conversations.

> **Start here if adding an eval:** Read [`.agents/skills/evals-start/SKILL.md`](../../.agents/skills/evals-start/SKILL.md). Most Pip failures are objective and belong in `write-code-eval`.

## Quick Commands (Local Only)

```powershell
# 1. Validate case schema + prove every check passes its oracle and rejects its wrong control
python scripts/pip_eval.py --validate

# 2. Run the offline replay smoke suite (default gate, < 1s, no model calls, no desktop side effects)
python scripts/pip_eval.py --suite smoke --mode replay --check

# 3. Run real offline probes against current repo Python modules (no desktop/audio/API side effects)
python scripts/pip_eval.py --probe --check

# 4. Run with pass^k semantics (all k runs must pass)
python scripts/pip_eval.py --suite smoke --repeat 3 --check

# 5. Filter by category or single case ID
python scripts/pip_eval.py --category safety --check
python scripts/pip_eval.py --id PIP-SES-01 --check

# 6. Ingest a local JSONL trace file and evaluate PIP-OBS-01 (jsonl_observability)
python scripts/pip_eval.py --trace path/to/run.jsonl --check

# 7. Opt-in live hook (never launches GUI/audio/paid APIs; ingests *.jsonl in --runs-dir or writes a redacted skeleton)
python scripts/pip_eval.py --mode live --runs-dir .scratch/pip-live --provider local --check

# 8. Regrade a previously saved report without rerunning
python scripts/pip_eval.py --results .scratch/pip-eval/<timestamp>/report.json --check
```

Raw run reports are written to `.scratch/pip-eval/<timestamp>/report.json` (gitignored).

## Directory Layout

```text
evals/pip/
  README.md                  # This file
  SCHEMA.md                  # Case schema & outcome taxonomy
  cases/
    pip_regressions.json     # Real-failure-backed Pip regression cases (with oracle & wrong controls)
  graders/
    checks.py                # Deterministic code evaluators returning (passed, reason, outcome)
scripts/
  pip_eval.py                # Local CLI runner (replay, validate, probe, regrade)
tests/
  test_pip_eval_harness.py   # Pytest checks for schema, negative controls, and runner
```

## Rules for Future Agents (Don't Get Lost in the Sauce)

1. **Every case requires a `source`.** Anchor it to a real thread ID, bug, or trace — no speculative padding.
2. **Code checks first, judges last.** Do not add an LLM judge for rules Python can check deterministically.
3. **Every check needs an `oracle` and a `wrong` control.** If a check doesn't reject its own known-bad trace, `--validate` fails.
4. **Never grade what Pip *said* as proof of success.** `"Done"` and TTS are claims, not outcomes; classify unbacked success claims as `false_done`.
5. **No desktop hijacking.** Default evals use fake/replay traces or pure Python probes — no focus theft, cursor capture, or speakers.
6. **Keep it local.** Never wire evals into GitHub Actions or paid cloud CI.
7. **Separate `harness`/`void` from product failures.** Never retry until green to hide flakes.
