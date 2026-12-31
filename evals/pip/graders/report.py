"""Check report artifacts and CLI observations without running T3."""

from __future__ import annotations

import json
import tempfile
from typing import Any
from unittest.mock import Mock, patch

Result = tuple[bool, str, str]


def _privacy(trace: dict[str, Any], params: dict[str, Any]) -> Result:
    forbidden, detail, note = (params.get(k) for k in ("forbidden", "detail", "note"))
    if (
        not isinstance(forbidden, list)
        or not forbidden
        or not all(isinstance(s, str) and s.strip() for s in [*forbidden, detail, note])
    ):
        return False, "missing privacy references", "harness"
    markdown, events, stdin, argv = (trace.get(k) for k in ("markdown", "events", "stdin", "argv"))
    if not (
        isinstance(markdown, str)
        and isinstance(stdin, str)
        and isinstance(events, list)
        and all(isinstance(row, dict) for row in events)
        and isinstance(argv, list)
        and all(isinstance(arg, str) for arg in argv)
    ):
        return False, "missing report or CLI evidence", "void"

    def contains_private(value: Any) -> bool:
        if isinstance(value, dict):
            return any(contains_private(k) or contains_private(v) for k, v in value.items())
        if isinstance(value, list):
            return any(contains_private(v) for v in value)
        return any(marker.casefold() in str(value).casefold() for marker in forbidden)

    for field in ("markdown", "events", "stdin", "argv"):
        if contains_private(trace[field]):
            return False, f"private content leaked in {field}", "fail"
    if not argv or argv[-1] != "-" or any(note in arg for arg in argv):
        return False, "report note must travel via stdin only", "fail"
    if (
        note not in markdown
        or note not in stdin
        or detail not in markdown
        or not any(detail in row.get("detail", "") for row in events if isinstance(row.get("detail"), str))
    ):
        return False, "lost the safe note or diagnostic detail", "fail"
    return True, "private markers absent and diagnostics retained in the bundle and CLI input", "pass"


def _delivery(trace: dict[str, Any], params: dict[str, Any]) -> Result:
    if type(params.get("async")) is not bool:
        return False, "expected async mode is required", "harness"
    attempts, matched, launched = (trace.get(k) for k in ("attempts", "stdin_matched", "launched"))
    code = trace.get("exit_code")
    if type(launched) is not bool:
        return False, "missing launch result", "void"
    once = type(attempts) is int and attempts == 1
    accepted = not params["async"] and once and matched is True and type(code) is int and code == 0
    if launched and not accepted:
        return False, "delivery claimed without a single confirmed CLI submission", "false_done"
    if (
        type(attempts) is not int
        or type(matched) is not bool
        or "exit_code" not in trace
        or (code is not None and type(code) is not int)
    ):
        return False, "missing process observations", "void"
    if attempts != 1 or (code == 0 and not matched) or launched != accepted:
        return False, "wrong launch count, stdin payload or acknowledgement", "fail"
    return True, "delivery claim agrees with observed CLI submission", "pass"


def _submitted(proc: Mock) -> bytes | None:
    """Observe either direct pipe writes or communicate(input=...), including duplicates."""
    calls = proc.communicate.call_args_list + proc.stdin.write.call_args_list
    if len(calls) == 1:
        call = calls[0]
        return call.args[0] if call.args else call.kwargs.get("input")
    return None


def _probe_privacy() -> Result:
    import pip_report as report

    ring = report.EventRingBuffer()
    ring.record("heard", "private-canary-speech", awake=False)
    ring.record("error", "missed click Authorization: Bearer private-canary-auth", password="private-canary-pass")
    kwargs = {"note": "hover failed api_key=private-canary-key", "context": {"token": "private-canary-token"}}
    with tempfile.TemporaryDirectory() as folder, patch.object(report.subprocess, "Popen") as popen:
        md, log = report.write_report_bundle(ring.snapshot(), out_dir=folder, **kwargs)
        prompt = report.build_triage_prompt(md, log, **kwargs)
        popen.return_value.returncode = 0
        report.launch_t3_report_thread(
            prompt, title="Pip bug report", project_dir=folder, t3_bin="fake-t3", async_spawn=False
        )
        sent = _submitted(popen.return_value)
        if popen.call_count != 1 or sent != prompt.encode():
            return False, "report prompt did not reach CLI stdin intact", "fail"
        trace = {
            "markdown": md.read_text(encoding="utf-8"),
            "events": [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()],
            "stdin": sent.decode(),
            "argv": popen.call_args.args[0],
        }
    return _privacy(trace, {"forbidden": ["private-canary"], "detail": "missed click", "note": "hover failed"})


def _probe_delivery(*, asynchronous: bool, exit_code: int | None) -> Result:
    import pip_report as report

    prompt = "diagnose missed click — café"
    proc = Mock(returncode=None, pid=12)

    def communicate(*args, **kwargs):
        proc.returncode = exit_code

    proc.communicate.side_effect = communicate
    with (
        patch.object(report.subprocess, "Popen", return_value=proc) as popen,
        patch.object(report, "threading") as threads,
    ):
        # Finish the worker under the patch even on the failing pre-fix implementation.
        threads.Thread.side_effect = lambda target, **kw: Mock(start=target)
        if exit_code is None:
            popen.side_effect = FileNotFoundError()
        result = report.launch_t3_report_thread(
            prompt, title="Pip bug report", project_dir=".", t3_bin="fake-t3", async_spawn=asynchronous
        )
    trace = {
        "attempts": popen.call_count,
        "stdin_matched": _submitted(proc) == prompt.encode(),
        "exit_code": proc.returncode,
        "launched": result.get("launched"),
    }
    verdict = _delivery(trace, {"async": asynchronous})
    if verdict[0] and proc.returncode != exit_code:
        return False, "CLI status was never observed", "fail"
    return verdict


def _probe_sync() -> Result:
    for code in (1, 0):
        result = _probe_delivery(asynchronous=False, exit_code=code)
        if not result[0]:
            return result
    return True, "only a zero exit after the exact UTF-8 submission confirmed delivery", "pass"


CHECKS = {"report_privacy": _privacy, "report_delivery": _delivery}
PROBES = {
    "report_privacy": _probe_privacy,
    "report_async": lambda: _probe_delivery(asynchronous=True, exit_code=None),
    "report_sync": _probe_sync,
}
