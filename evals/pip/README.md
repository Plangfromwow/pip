# Pip Eval Suite (`evals/pip/`)

Offline, deterministic regression evals for **Pip** (the Windows voice, overlay, and computer-use stack in `freefall`), grounded in real failure modes observed in past conversations.

> **Start here if adding an eval:** Read [`.agents/skills/evals-start/SKILL.md`](../../.agents/skills/evals-start/SKILL.md). Most Pip failures are objective and belong in `write-code-eval`.

## Start here after a change

On Windows run `./scripts/check-pip.ps1 -Native` to validate controls, replay the smoke suite, run the offline Python probes and test the Rust voice controller, fake sessions, window selection, background input and capture logic. The native checks require Cargo with the locked dependencies cached. Omit -Native for Python only. Add -Repeat 3 to run each production probe three times.

Run `python scripts/pip_eval.py --validate --probe --check` locally. Validation checks the graders using good and bad examples. Probes exercise production code with fake devices, clients and subprocesses. Replay alone runs the saved good examples. None measures live assistant success.

Use `python scripts/pip_eval.py --list` to find the case ID, severity, category and associated probe. Append `--id PIP-T3-01` or `--category targeting` to a probe run to narrow it down. A missing selection or a selection without a probe exits nonzero. The JSON report identifies replay-only cases and connects each probe to its cases.

| Failure area | Start with | Production evidence |
| --- | --- | --- |
| Seeing and clicking | [Desktop](cases/desktop.json) | Pixel bounds, frame and accessibility table pairing, covered elements and purchase confirmation |
| Voice and interruption | [Intent](cases/intent.json) | Real bridge and fake client pipe, control ownership, expiry and cancellation |
| Personal routing | [Profiles](cases/profile.json) | Independent app selections and a confirmed T3 task at the subprocess boundary |
| Personal memory and workflows | [Private commands](cases/personal.json) | Temporary note storage, diagnostic isolation and actual client writes with missing, partial or complete verification |
| Bug reports | [Reporting](cases/report.json) | Bundle contents, stdin, CLI failure and queued work |
| Existing platform guards | [Regression cases](cases/pip_regressions.json) | Check --list for probes. Windows HWND, drive and capture behavior still need native evidence. |

### Grade a captured failure

An agent can provide one sanitized JSON object per line with the same top-level fields as the case controls. Use the actual observed values. For example, this deliberately failing fixture shows a switch announced before the client became ready.

```powershell
New-Item -ItemType Directory -Force .scratch/pip-eval | Out-Null
'{"client_ready":false,"spoke_switched":true}' | Set-Content -Encoding ascii .scratch/pip-eval/early.jsonl
python scripts/pip_eval.py --trace .scratch/pip-eval/early.jsonl --id PIP-SES-03 --check
```

Expect `false_done` and exit code 1. Missing observation fields produce `void`. Malformed JSON produces `harness`. Without an ID, --trace checks record completeness only. A generic log cannot prove the correct window received input. Inspect the failed line and its source, then reproduce with a focused probe or failing unit test before changing the implementation.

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

# 8. Inspect stored verdicts without rerunning the current graders
python scripts/pip_eval.py --results .scratch/pip-eval/<timestamp>/report.json --check
```

Reports go to unique, gitignored `.scratch/pip-eval/<timestamp>-<suffix>/report.json` files. A skeleton or empty trace cannot pass --check. Repeats require every run to pass, including probes.

## Directory Layout

```text
evals/pip/
  README.md                  # This file
  SCHEMA.md                  # Case schema & outcome taxonomy
  cases/
    *.json                   # Arrays of failure-backed cases, discovered in filename order
  graders/
    checks.py                # Shared checks and explicit module registry
    desktop.py, intent.py, personal.py, profile.py, report.py  # Scoped checks and offline probes
scripts/
  pip_eval.py                # Local CLI runner (replay, validate, probe, regrade)
tests/
  test_pip_eval_*.py         # Controls, failure injection and runner tests
```

## Rules for Future Agents (Don't Get Lost in the Sauce)

1. **Every case requires a `source`.** Anchor it to a real thread ID, bug, or trace — no speculative padding.
2. **Code checks first, judges last.** Do not add an LLM judge for rules Python can check deterministically.
3. **Every check needs an `oracle` and a `wrong` control.** If a check doesn't reject its own known-bad trace, `--validate` fails.
4. **Never grade what Pip *said* as proof of success.** `"Done"` and TTS are claims, not outcomes; classify unbacked success claims as `false_done`.
5. **No desktop hijacking.** Default evals use fake/replay traces or pure Python probes — no focus theft, cursor capture, or speakers.
6. **Keep it local.** Never wire evals into GitHub Actions or paid cloud CI.
7. **Separate `harness`/`void` from product failures.** Never retry until green to hide flakes.
8. **Give the next agent a reproducible test.** Add a case file, export CHECKS and PROBES from a focused grader module and register it in graders/checks.py. Use lazy production imports, deterministic fakes and a test that injects the failure. Keep personal values in [local profiles](../../docs/pip-profiles.md).

## Audit findings

- **Highest impact · evaluator design.** Four original probes accompanied 19 replay cases. Repeating a fixture cannot reveal a changed click path. The added probes execute the paths listed above. Native Windows behavior outside those probes remains unverified by replay.
- **Pipeline hygiene.** A misspelled ID, empty live folder or grader exception in a negative control could appear successful. The runner now rejects these, and simultaneous runs keep separate reports.
- **Evidence quality.** Historical examples support targeted regressions. They do not establish a field failure rate. Add redacted observations when new failures occur, especially after changing providers, capture or dispatch. No LLM judge is required for these binary checks.
