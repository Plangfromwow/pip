"""Local-only CLI runner for the Pip eval suite (evals/pip/).

No cloud CI, no paid APIs, no desktop focus/cursor/audio side effects by default.

Usage:
    python scripts/pip_eval.py --validate
    python scripts/pip_eval.py --suite smoke --mode replay --check
    python scripts/pip_eval.py --probe --check
    python scripts/pip_eval.py --suite smoke --repeat 3 --check
    python scripts/pip_eval.py --trace path/to/run.jsonl --check
    python scripts/pip_eval.py --mode live --runs-dir .scratch/pip-live --provider local
    python scripts/pip_eval.py --results .scratch/pip-eval/<ts>/report.json --check
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import pathlib
import struct
import subprocess
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
EVAL_DIR = REPO_ROOT / "evals" / "pip"
CASES_FILE = EVAL_DIR / "cases" / "pip_regressions.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from evals.pip.graders.checks import CHECKS, run_check  # noqa: E402

REQUIRED_FIELDS = (
    "id",
    "name",
    "category",
    "channel",
    "severity",
    "source",
    "failure_mode",
    "anti_pattern",
    "check",
    "oracle",
    "wrong",
)

OBS_CASE_ID = "PIP-OBS-01"
LIVE_SKELETON_NAME = "live_skeleton.jsonl"
DEFAULT_OBS_CHECK: dict[str, Any] = {
    "op": "jsonl_observability",
    "params": {"required_fields": ["timestamp", "command", "outcome", "duration_ms"]},
}


def _git_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def load_cases(path: pathlib.Path = CASES_FILE) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON array of cases")
    return data


def filter_cases(
    cases: list[dict[str, Any]],
    *,
    category: str | None = None,
    case_id: str | None = None,
    suite: str = "smoke",
) -> list[dict[str, Any]]:
    selected = cases
    if suite == "p0":
        selected = [c for c in selected if c.get("severity") == "P0"]
    if category:
        selected = [c for c in selected if c.get("category") == category]
    if case_id:
        selected = [c for c in selected if c.get("id") == case_id]
    return selected


def validate_cases(cases: list[dict[str, Any]]) -> list[str]:
    """Validate schema, required source, oracle PASS, and wrong FAIL."""
    errors: list[str] = []
    seen_ids: set[str] = set()
    for idx, case in enumerate(cases):
        cid = case.get("id", f"<index {idx}>")
        if cid in seen_ids:
            errors.append(f"{cid}: duplicate case id")
        seen_ids.add(cid)
        for field in REQUIRED_FIELDS:
            if field not in case or case[field] in (None, ""):
                errors.append(f"{cid}: missing required field '{field}'")
        check = case.get("check")
        if not isinstance(check, dict) or check.get("op") not in CHECKS:
            errors.append(f"{cid}: unknown check op {check!r}")
            continue
        ok, reason, outcome = run_check(check, case["oracle"])
        if not ok or outcome != "pass":
            errors.append(f"{cid}: oracle FAILED ({outcome}): {reason}")
        bad_ok, bad_reason, bad_outcome = run_check(check, case["wrong"])
        if bad_ok or bad_outcome == "pass":
            errors.append(f"{cid}: wrong control unexpectedly PASSED: {bad_reason}")
    return errors


# ---------------------------------------------------------------------------
# Offline live-repo probes (zero desktop focus, cursor, audio, or API calls)
# ---------------------------------------------------------------------------


def _probe_instant_brave_chrome() -> tuple[bool, str, str]:
    from freefall import instant

    if not instant.is_browser("brave") or not instant.is_browser("chrome"):
        return False, "instant.is_browser must return True for brave and chrome", "fail"
    return True, "instant.is_browser recognizes both brave and chrome", "pass"


def _probe_confirm_mishear_dropped() -> tuple[bool, str, str]:
    import pip_confirm

    if pip_confirm.classify_confirm_reply("Hello.") is not None:
        return False, "misheard 'Hello.' must not match a confirm decision", "fail"
    allow_reply = pip_confirm.classify_confirm_reply("Allow.")
    if allow_reply is None:
        return False, "'Allow.' did not classify as approval", "fail"
    if not pip_confirm.is_mid_task_cancel("cancel that"):
        return False, "'cancel that' was not classified as mid-task cancel", "fail"
    return True, f"confirm isolated 'Hello.', accepted 'Allow.' ({allow_reply!r}), and recognized 'cancel that'", "pass"


def _probe_voice_wav_and_no_snd_memory() -> tuple[bool, str, str]:
    import pip_voice

    wav = pip_voice.pcm16_to_wav(b"\x00\x00" * 160, sample_rate=16000)
    if len(wav) < 44 or wav[:4] != b"RIFF":
        return False, "pcm16_to_wav did not produce valid RIFF header", "fail"
    chunk_size = struct.unpack_from("<I", wav, 4)[0]
    if chunk_size == 0xFFFFFFFF:
        return False, "WAV header chunk size is 0xFFFFFFFF placeholder", "fail"
    src = (REPO_ROOT / "pip_voice.py").read_text(encoding="utf-8", errors="replace")
    code_lines = [line.split("#", 1)[0] for line in src.splitlines()]
    if any("SND_MEMORY" in line and "SND_ASYNC" in line for line in code_lines):
        return False, "pip_voice.py still uses forbidden SND_MEMORY | SND_ASYNC", "fail"
    return True, f"valid WAV RIFF size={chunk_size} and no SND_MEMORY|SND_ASYNC call path", "pass"


def _probe_agy_acp_image_blocks() -> tuple[bool, str, str]:
    from freefall.providers import agy
    from freefall.types import Frame

    if not hasattr(agy, "format_acp_prompt_blocks"):
        return False, "agy.format_acp_prompt_blocks missing", "void"
    tiny_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    frame = Frame(jpeg=tiny_jpg, width=16, height=16, t=0.0)
    blocks = agy.format_acp_prompt_blocks("test prompt", [frame])
    has_image = any(isinstance(b, dict) and b.get("type") == "image" for b in blocks)
    if not has_image:
        return False, f"format_acp_prompt_blocks emitted no image block: {blocks}", "fail"
    return True, "agy ACP prompt builder includes inline image block", "pass"


PROBES = {
    "instant_brave_chrome": _probe_instant_brave_chrome,
    "confirm_mishear_dropped": _probe_confirm_mishear_dropped,
    "voice_wav_and_no_snd_memory": _probe_voice_wav_and_no_snd_memory,
    "agy_acp_image_blocks": _probe_agy_acp_image_blocks,
}


def run_probes() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for name, fn in PROBES.items():
        try:
            ok, reason, outcome = fn()
        except Exception as exc:
            ok, reason, outcome = False, f"{type(exc).__name__}: {exc}", "harness"
        results.append({"id": f"PROBE-{name}", "name": name, "passed": ok, "outcome": outcome, "reason": reason})
    return results


def run_replay(cases: list[dict[str, Any]], *, repeat: int = 1) -> dict[str, Any]:
    case_results: list[dict[str, Any]] = []
    counts = {"pass": 0, "fail": 0, "false_done": 0, "harness": 0, "void": 0}
    pass_at_1 = 0
    pass_all_k = 0
    for case in cases:
        runs = []
        for _ in range(max(1, repeat)):
            ok, reason, outcome = run_check(case["check"], case["oracle"])
            runs.append({"passed": ok, "outcome": outcome, "reason": reason})
        all_ok = all(r["passed"] for r in runs)
        first_ok = runs[0]["passed"]
        outcome = runs[0]["outcome"] if all_ok else next((r["outcome"] for r in runs if not r["passed"]), "fail")
        counts[outcome] = counts.get(outcome, 0) + 1
        if first_ok:
            pass_at_1 += 1
        if all_ok:
            pass_all_k += 1
        case_results.append(
            {
                "id": case["id"],
                "name": case["name"],
                "category": case["category"],
                "severity": case["severity"],
                "source": case["source"],
                "passed": all_ok,
                "outcome": outcome,
                "reason": runs[0]["reason"],
                "runs": len(runs),
            }
        )
    total = len(cases)
    return {
        "kind": "replay",
        "not_a_real_model_run": True,
        "commit": _git_commit(),
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "repeat": repeat,
        "total": total,
        "pass_at_1": pass_at_1,
        "pass_all_k": pass_all_k,
        "counts": counts,
        "results": case_results,
    }


def _find_obs_check(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if cases:
        for case in cases:
            if case.get("id") == OBS_CASE_ID and isinstance(case.get("check"), dict):
                return case["check"]
    return DEFAULT_OBS_CHECK


def load_jsonl_trace(path: pathlib.Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read a JSONL trace file safely, classifying malformed lines as `harness` errors."""
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        errors.append(
            {
                "id": f"{OBS_CASE_ID}:{path.name}",
                "name": f"trace read {path.name}",
                "passed": False,
                "outcome": "harness",
                "reason": f"{type(exc).__name__}: {exc}",
                "runs": 1,
            }
        )
        return records, errors

    for line_no, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            errors.append(
                {
                    "id": f"{OBS_CASE_ID}:{path.name}:L{line_no}",
                    "name": f"malformed JSONL line {line_no}",
                    "passed": False,
                    "outcome": "harness",
                    "reason": f"malformed JSON at line {line_no}: {exc.msg}",
                    "runs": 1,
                }
            )
            continue
        if not isinstance(parsed, dict):
            errors.append(
                {
                    "id": f"{OBS_CASE_ID}:{path.name}:L{line_no}",
                    "name": f"non-object JSONL line {line_no}",
                    "passed": False,
                    "outcome": "harness",
                    "reason": f"expected JSON object at line {line_no}, got {type(parsed).__name__}",
                    "runs": 1,
                }
            )
            continue
        records.append({"line": line_no, "data": parsed})
    return records, errors


def evaluate_trace_files(
    paths: list[pathlib.Path],
    *,
    check_spec: dict[str, Any] | None = None,
    kind: str = "trace",
    not_a_real_model_run: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate PIP-OBS-01 (jsonl_observability) against parsed JSONL trace records."""
    spec = check_spec or DEFAULT_OBS_CHECK
    results: list[dict[str, Any]] = []
    counts = {"pass": 0, "fail": 0, "false_done": 0, "harness": 0, "void": 0}
    valid_records = 0
    invalid_records = 0

    for path in paths:
        records, errors = load_jsonl_trace(path)
        for err in errors:
            counts[err["outcome"]] = counts.get(err["outcome"], 0) + 1
            invalid_records += 1
            results.append(err)
        for rec in records:
            line_no = rec["line"]
            data = rec["data"]
            ok, reason, outcome = run_check(spec, {"jsonl_record": data})
            counts[outcome] = counts.get(outcome, 0) + 1
            if ok and outcome == "pass":
                valid_records += 1
            else:
                invalid_records += 1
            results.append(
                {
                    "id": f"{OBS_CASE_ID}:{path.name}:L{line_no}",
                    "name": f"{path.name} line {line_no}",
                    "passed": ok and outcome == "pass",
                    "outcome": outcome,
                    "reason": reason,
                    "runs": 1,
                }
            )

    total = len(results)
    report: dict[str, Any] = {
        "kind": kind,
        "not_a_real_model_run": not_a_real_model_run,
        "commit": _git_commit(),
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "repeat": 1,
        "total": total,
        "pass_at_1": counts["pass"],
        "pass_all_k": counts["pass"],
        "counts": counts,
        "trace_summary": {
            "files": [str(p) for p in paths],
            "total_records": valid_records + invalid_records,
            "valid_records": valid_records,
            "invalid_records": invalid_records,
        },
        "results": results,
    }
    if extra:
        report.update(extra)
    return report


def run_live_hook(
    runs_dir: pathlib.Path,
    *,
    provider: str | None = None,
    check_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Manual opt-in live hook: ingest existing *.jsonl traces or write a redacted skeleton."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    trace_files = [p for p in sorted(runs_dir.glob("*.jsonl")) if p.name != LIVE_SKELETON_NAME]
    if trace_files:
        report = evaluate_trace_files(
            trace_files,
            check_spec=check_spec,
            kind="live",
            not_a_real_model_run=True,
            extra={"runs_dir": str(runs_dir), "provider": provider},
        )
        has_real_records = any(r.get("outcome") != "harness" for r in report["results"])
        report["not_a_real_model_run"] = not has_real_records
        return report

    skeleton_path = runs_dir / LIVE_SKELETON_NAME
    if not skeleton_path.exists():
        placeholder = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "command": "<redacted>",
            "outcome": "pending",
            "duration_ms": 0,
            "provider": provider or "unspecified",
            "redacted": True,
            "placeholder": True,
        }
        skeleton_path.write_text(json.dumps(placeholder) + "\n", encoding="utf-8")
    return {
        "kind": "live",
        "not_a_real_model_run": True,
        "commit": _git_commit(),
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "repeat": 1,
        "total": 0,
        "pass_at_1": 0,
        "pass_all_k": 0,
        "counts": {"pass": 0, "fail": 0, "false_done": 0, "harness": 0, "void": 0},
        "runs_dir": str(runs_dir),
        "provider": provider,
        "skeleton_path": str(skeleton_path),
        "trace_summary": {
            "files": [],
            "total_records": 0,
            "valid_records": 0,
            "invalid_records": 0,
        },
        "results": [],
    }


def write_report(report: dict[str, Any]) -> pathlib.Path:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = REPO_ROOT / ".scratch" / "pip-eval" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "report.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return out_path


def print_summary(report: dict[str, Any]) -> None:
    counts = report["counts"]
    print(
        f"kind={report['kind']} commit={report['commit']} "
        f"total={report['total']} pass={counts.get('pass', 0)} "
        f"fail={counts.get('fail', 0)} false_done={counts.get('false_done', 0)} "
        f"harness={counts.get('harness', 0)} void={counts.get('void', 0)} "
        f"pass^k={report['pass_all_k']}/{report['total']}"
    )
    ts = report.get("trace_summary")
    if isinstance(ts, dict):
        print(
            f"trace_records={ts.get('total_records', 0)} "
            f"valid={ts.get('valid_records', 0)} "
            f"invalid={ts.get('invalid_records', 0)}"
        )
    for r in report["results"]:
        if not r["passed"]:
            print(f"  [{r['outcome'].upper()}] {r['id']}: {r['reason']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local-only Pip eval runner")
    parser.add_argument("--validate", action="store_true", help="Validate schema + oracle/wrong negative controls")
    parser.add_argument("--suite", default="smoke", choices=["smoke", "p0"], help="Case suite to select")
    parser.add_argument("--mode", default="replay", choices=["replay", "live"], help="Execution mode (offline replay default)")
    parser.add_argument("--trace", default=None, help="Ingest a .jsonl trace file and evaluate PIP-OBS-01")
    parser.add_argument("--runs-dir", default=None, help="Directory of *.jsonl traces for opt-in --mode live")
    parser.add_argument("--provider", default=None, help="Optional provider spec label for --mode live")
    parser.add_argument("--probe", action="store_true", help="Run offline probes against live repo Python modules")
    parser.add_argument("--category", default=None, help="Filter cases by category")
    parser.add_argument("--id", dest="case_id", default=None, help="Filter to a single case ID")
    parser.add_argument("--repeat", type=int, default=1, help="Repeat count for pass^k semantics")
    parser.add_argument("--results", default=None, help="Regrade/check an existing report JSON file")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if any case/probe fails")
    args = parser.parse_args(argv)

    if args.results:
        report = json.loads(pathlib.Path(args.results).read_text(encoding="utf-8"))
        print_summary(report)
        return 0 if (not args.check or report["pass_all_k"] == report["total"]) else 1

    cases = load_cases()
    if args.validate:
        errors = validate_cases(cases)
        if errors:
            for e in errors:
                print(f"INVALID: {e}")
            return 1
        print(f"VALID: {len(cases)} cases passed schema, oracle, and wrong-control checks.")
        if not args.probe and not args.check:
            return 0

    if args.trace:
        trace_path = pathlib.Path(args.trace)
        report = evaluate_trace_files([trace_path], check_spec=_find_obs_check(cases), kind="trace")
        path = write_report(report)
        print_summary(report)
        print(f"report={path}")
        if args.check and (
            report["pass_all_k"] != report["total"]
            or report["counts"].get("harness", 0) > 0
            or report["counts"].get("void", 0) > 0
        ):
            return 1
        return 0

    if args.mode == "live":
        if not args.runs_dir:
            print(
                "LIVE MODE NOT RUN: --mode live is manual opt-in and requires "
                "--runs-dir <dir> (and optionally --provider <spec>). "
                "No GUI apps, audio, or paid LLM APIs are launched automatically."
            )
            return 1 if args.check else 0
        report = run_live_hook(
            pathlib.Path(args.runs_dir),
            provider=args.provider,
            check_spec=_find_obs_check(cases),
        )
        path = write_report(report)
        print_summary(report)
        if report.get("skeleton_path"):
            print(f"skeleton={report['skeleton_path']}")
        print(f"report={path}")
        if args.check and (
            report["pass_all_k"] != report["total"]
            or report["counts"].get("harness", 0) > 0
            or report["counts"].get("void", 0) > 0
        ):
            return 1
        return 0

    exit_code = 0
    if args.probe:
        probe_results = run_probes()
        counts = {"pass": 0, "fail": 0, "false_done": 0, "harness": 0, "void": 0}
        for r in probe_results:
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
            status = "PASS" if r["passed"] else r["outcome"].upper()
            print(f"  [{status}] {r['id']}: {r['reason']}")
        report = {
            "kind": "probe",
            "not_a_real_model_run": True,
            "commit": _git_commit(),
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "repeat": 1,
            "total": len(probe_results),
            "pass_at_1": counts["pass"],
            "pass_all_k": counts["pass"],
            "counts": counts,
            "results": probe_results,
        }
        path = write_report(report)
        print_summary(report)
        print(f"report={path}")
        if args.check and counts["pass"] != len(probe_results):
            exit_code = 1
        return exit_code

    selected = filter_cases(cases, category=args.category, case_id=args.case_id, suite=args.suite)
    report = run_replay(selected, repeat=args.repeat)
    path = write_report(report)
    print_summary(report)
    print(f"report={path}")
    if args.check and (
        report["pass_all_k"] != report["total"]
        or report["counts"].get("harness", 0) > 0
        or report["counts"].get("void", 0) > 0
    ):
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
