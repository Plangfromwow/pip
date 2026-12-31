# Pip Eval Case Schema

Each entry in `evals/pip/cases/*.json` is a JSON object with these fields:

| Field | Type | Required | Description |
|---|---|---|---|
| `id` | `string` | Yes | Unique ID, e.g. `PIP-TGT-01`. |
| `name` | `string` | Yes | Short descriptive title. |
| `category` | `string` | Yes | One of: `targeting`, `session`, `safety`, `privacy`, `instant`, `vision`, `overlay`, `voice`, `drawing`, `provider`, `confirm`, `observability`. |
| `channel` | `string` | Yes | One of: `gui`, `voice`, `brain`, `overlay`, `safety`, `drawing`, `provider`. |
| `severity` | `string` | Yes | `P0` (must never regress) or `P1` (important regression guard). |
| `source` | `string` | Yes | Real conversation/thread ID or bug reference where the failure occurred. |
| `failure_mode` | `string` | Yes | Concise description of what actually broke. |
| `anti_pattern` | `string` | Yes | How future agents get "lost in the sauce" or reintroduce the bug. |
| `check` | `object` | Yes | Declarative check `{ "op": "<check_name>", "params": { ... } }` evaluated by `evals/pip/graders/checks.py`. |
| `oracle` | `object` | Yes | Known-good trace/state that **must pass** the check. |
| `wrong` | `object` | Yes | Known-bad trace/state (reproducing the historical failure) that **must fail** the check. |
| `probe` | `string` | No | Registered offline production probe name. Absent cases are listed as replay only. |

The enclosing JSON file is an array. IDs must be unique across all files. Both controls must be nonempty objects with the same top-level keys. Their values can differ in type, for example a handle and null. A negative control must yield `fail` or `false_done`. A crash or missing evidence does not demonstrate a working grader.

Use `--repeat k` for replay or probes. The first failure is retained and all k runs must pass. For `--trace path.jsonl --id ID`, supply each observed object directly, without a case envelope. The runner checks top-level fields and types against the controls before invoking the grader. The default PIP-OBS-01 instead takes a raw log record on each line.

## Outcome Classes

Matches Freefall's existing `scripts/e2e/outcome.py` vocabulary:

- **`pass`** — deterministic check passed.
- **`fail`** — deterministic check failed (product regression).
- **`false_done`** — trace claimed success (`done`/`completed`/`spoke_switched`), but the required end state or precondition was violated.
- **`harness`** — invalid case definition, missing field, or crashed evaluator (never blame the product for a harness error).
- **`void`** — run could not be scored (e.g. skipped/missing required trace fields).
