"""Pytest tests for the offline Pip eval harness (evals/pip/ + scripts/pip_eval.py)."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.pip.graders.checks import run_check  # noqa: E402
from scripts import pip_eval  # noqa: E402


def test_all_pip_eval_cases_validate_with_oracle_and_wrong_controls() -> None:
    cases = pip_eval.load_cases()
    assert len(cases) >= 15
    errors = pip_eval.validate_cases(cases)
    assert errors == [], "\n".join(errors)


def test_replay_smoke_passes_with_pass_k() -> None:
    cases = pip_eval.load_cases()
    report = pip_eval.run_replay(cases, repeat=3)
    assert report["kind"] == "replay"
    assert report["not_a_real_model_run"] is True
    assert report["pass_all_k"] == report["total"]
    assert report["counts"]["fail"] == 0
    assert report["counts"]["false_done"] == 0
    assert report["counts"]["harness"] == 0


def test_unknown_check_classified_as_harness() -> None:
    ok, _, outcome = run_check({"op": "does_not_exist"}, {})
    assert not ok
    assert outcome == "harness"


def test_premature_switched_classified_as_false_done() -> None:
    ok, _, outcome = run_check(
        {"op": "no_premature_switched_tts"},
        {"client_ready": False, "spoke_switched": True},
    )
    assert not ok
    assert outcome == "false_done"


def test_live_offline_probes_pass() -> None:
    results = pip_eval.run_probes()
    assert len(results) >= 4
    failures = [r for r in results if not r["passed"]]
    assert failures == [], str(failures)


def test_jsonl_trace_ingestion_valid_records() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        trace_path = pathlib.Path(tmp) / "run.jsonl"
        rows = [
            {"timestamp": "2026-12-31T13:00:00Z", "command": "scroll down", "outcome": "ok", "duration_ms": 42},
            "",
            {
                "timestamp": "2026-12-31T13:00:01Z",
                "command": "refresh",
                "outcome": "ok",
                "duration_ms": 18,
                "note": "optional",
            },
        ]
        trace_path.write_text(
            "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n",
            encoding="utf-8",
        )
        report = pip_eval.evaluate_trace_files([trace_path])
        assert report["kind"] == "trace"
        assert report["total"] == 2
        assert report["pass_all_k"] == 2
        assert report["counts"]["harness"] == 0
        assert report["trace_summary"]["valid_records"] == 2
        assert report["trace_summary"]["invalid_records"] == 0


def test_jsonl_trace_malformed_line_classified_as_harness() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        trace_path = pathlib.Path(tmp) / "bad.jsonl"
        trace_path.write_text(
            '{"timestamp": "2026-12-31T13:00:00Z", "command": "click", "outcome": "ok", "duration_ms": 10}\n'
            "{not valid json}\n"
            '{"command": "missing_fields"}\n',
            encoding="utf-8",
        )
        report = pip_eval.evaluate_trace_files([trace_path])
        assert report["total"] == 3
        assert report["counts"]["pass"] == 1
        assert report["counts"]["harness"] == 1
        assert report["counts"]["fail"] == 1
        assert report["trace_summary"]["valid_records"] == 1
        assert report["trace_summary"]["invalid_records"] == 2


def test_mode_live_opt_in_guard_and_runs_dir_hook() -> None:
    rc_missing = pip_eval.main(["--mode", "live", "--check"])
    assert rc_missing == 1

    with tempfile.TemporaryDirectory() as tmp:
        runs_dir = pathlib.Path(tmp) / "live_runs"
        skeleton_report = pip_eval.run_live_hook(runs_dir, provider="local")
        assert skeleton_report["kind"] == "live"
        assert skeleton_report["not_a_real_model_run"] is True
        assert (runs_dir / pip_eval.LIVE_SKELETON_NAME).exists()

        real_trace = runs_dir / "session.jsonl"
        real_trace.write_text(
            json.dumps(
                {
                    "timestamp": "2026-12-31T13:05:00Z",
                    "command": "open tab",
                    "outcome": "ok",
                    "duration_ms": 33,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        live_report = pip_eval.run_live_hook(runs_dir, provider="local")
        assert live_report["kind"] == "live"
        assert live_report["not_a_real_model_run"] is False
        assert live_report["pass_all_k"] == 1
        assert live_report["total"] == 1


def test_trace_uses_selected_check_and_rejects_missing_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(pip_eval, "REPO_ROOT", tmp_path)
    trace = tmp_path / "session.jsonl"
    case = next(c for c in pip_eval.load_cases() if c["id"] == "PIP-SES-03")
    args = ["--trace", str(trace), "--id", case["id"], "--check"]
    trace.write_text(json.dumps(case["oracle"]), encoding="utf-8")
    assert pip_eval.main(args) == 0
    trace.write_text(json.dumps(case["wrong"]), encoding="utf-8")
    assert pip_eval.main(args) == 1
    assert pip_eval.evaluate_trace_files([trace], case=case)["counts"]["false_done"] == 1
    for text in ["", "{}", '{"client_ready":"false","spoke_switched":true}']:
        trace.write_text(text, encoding="utf-8")
        assert pip_eval.evaluate_trace_files([trace], case=case)["counts"]["void"] == 1
    assert len(list(tmp_path.glob(".scratch/pip-eval/*/report.json"))) == 2


def test_every_case_supports_grading_captured_controls():
    for case in pip_eval.load_cases():
        if case["id"] == pip_eval.OBS_CASE_ID:
            continue
        assert pip_eval.grade_observation(case, case["oracle"])[0], case["id"]
        assert pip_eval.grade_observation(case, case["wrong"])[2] in ("fail", "false_done"), case["id"]
        assert pip_eval.grade_observation(case, {})[2] == "void", case["id"]


def test_empty_selection_skeleton_and_missing_probe_fail_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(pip_eval, "REPO_ROOT", tmp_path)
    assert pip_eval.main(["--id", "does-not-exist", "--check"]) == 1
    assert pip_eval.main(["--probe", "--id", "PIP-OBS-01", "--check"]) == 1
    assert pip_eval.main(["--mode", "live", "--runs-dir", str(tmp_path), "--check"]) == 1
    report = next(tmp_path.glob(".scratch/pip-eval/*/report.json"))
    assert pip_eval.main(["--results", str(report), "--check"]) == 1


def test_invalid_controls_and_grader_errors_do_not_validate(monkeypatch):
    case = next(c for c in pip_eval.load_cases() if c["id"] == "PIP-SES-03")
    for edit in ({"probe": "missing"}, {"source": "  "}, {"severity": "P7"}, {"wrong": {}}, {"oracle": None}):
        assert pip_eval.validate_cases([{**case, **edit}])
    assert pip_eval.validate_cases([case, case])
    for outcome in ("void", "harness"):

        def broken(trace, params, kind=outcome):
            if trace == case["oracle"]:
                return True, "ok", "pass"
            return False, "could not score", kind

        monkeypatch.setitem(pip_eval.CHECKS, case["check"]["op"], broken)
        assert pip_eval.validate_cases([case])


def test_probe_filter_repeat_and_first_failure_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(pip_eval, "REPO_ROOT", tmp_path)
    values = iter([(True, "ok", "pass"), (False, "late control", "false_done"), (True, "ok", "pass")])
    monkeypatch.setitem(pip_eval.PROBES, "handoff_route", lambda: next(values))
    assert pip_eval.main(["--probe", "--id", "PIP-T3-01", "--repeat", "3", "--check"]) == 1
    report = json.loads(next(tmp_path.glob(".scratch/pip-eval/*/report.json")).read_text(encoding="utf-8"))
    assert report["total"] == report["pass_at_1"] == 1
    assert report["pass_all_k"] == 0
    assert report["results"][0]["runs"] == 3
    assert report["results"][0]["case_ids"] == ["PIP-T3-01"]
    assert report["results"][0]["reason"] == "late control"
