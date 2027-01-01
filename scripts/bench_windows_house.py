#!/usr/bin/env python3
"""Real-world Windows desktop baseline benchmark for Pip / FastDriveLoop.

Runs the ACTUAL stack end-to-end on this Windows machine:
  freefall serve (--runs-dir isolated per trial)
    <-> voice_to_brain.py (--emit-overlay --mode drive --app auto)
    <-> release freefall-windows.exe (--mode drive --stdin --auto-approve)

Key properties:
- Opens a fresh maximized Brave Incognito window per trial (100% blank
  Excalidraw localStorage — no old houses, never touches personal Brave tabs)
  and closes only its own HWND and process tree at teardown.
- Non-blocking background stdout/stderr reader queue with monotonic deadlines.
- Injects realistic mid-task verbal commentary ("oof", "nice", "oh cool",
  "looking good") and verifies 0 accidental queued tasks.
- Runs an independent vision judge on the final window screenshot ONLY (no
  planner summary or command history leaked to the judge).
- Records per-trial wall-clock time, turn count, token/USD cost, screenshots,
  and per-trial JSONL traces.

Opt-in only (moves the real mouse/keyboard on this desktop). Never run during
headless CI/unit tests.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import random
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from ._pip_bench_windows import Desktop
else:
    from _pip_bench_windows import Desktop

REPO_ROOT = Path(__file__).resolve().parents[1]
CLIENT_EXE = REPO_ROOT / "clients" / "target-win" / "release" / "freefall-windows.exe"
VOICE_BRIDGE = REPO_ROOT / "voice_to_brain.py"

# OpenRouter pricing ($ per 1M tokens) for cost accounting.
MODEL_PRICES_PER_M = {
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    "anthropic/claude-sonnet-5.6": (2.00, 10.00),
    "openai/gpt-6-luna": (0.10, 0.50),
    "deepseek/deepseek-v4.1-flash-1214": (0.15, 0.60),
}

DEFAULT_BACKCHANNELS = ("oof", "nice", "oh cool", "looking good", "whoa", "hmm", "sweet")



def _read_dotenv_key(name: str) -> str | None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return None
    pat = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=\s*([\"']?)([^\s#\"'$]+)\1\s*(?:#.*)?$")
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = pat.match(line)
        if m:
            return m.group(2)
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_tcp(port: int, timeout_s: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.08)
    return False


def _find_brave_exe() -> Path | None:
    candidates = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_var)
        if base:
            candidates.append(Path(base) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _enum_visible_windows() -> dict[int, str]:
    user32 = ctypes.windll.user32
    found: dict[int, str] = {}

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            if buf.value.strip():
                found[int(hwnd)] = buf.value.strip()
        return True

    user32.EnumWindows(callback, 0)
    return found


async def _independent_grade_house(window_png: Path, env: dict[str, str], judge_spec: str, *, rubric_override: str = "") -> dict:
    """Independent vision judge: receives ONLY the final window screenshot and
    ZERO planner claims or command history."""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from io import BytesIO
    from PIL import Image
    from freefall.brain.drive_plan import extract_json_object
    from freefall.config import load_config
    from freefall.providers import get_provider
    from freefall.providers.base import Message
    from freefall.types import Frame

    with Image.open(window_png) as im:
        im = im.convert("RGB")
        im.thumbnail((1280, 1280))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=82)
        frame = Frame(buf.getvalue(), im.width, im.height, time.monotonic(), seq=1)

    old_key = os.environ.get("OPENROUTER_API_KEY")
    if env.get("OPENROUTER_API_KEY"):
        os.environ["OPENROUTER_API_KEY"] = env["OPENROUTER_API_KEY"]
    try:
        cfg = load_config(overrides={"provider": judge_spec})
        provider = get_provider(judge_spec, cfg)
        rubric = (
            "You are an independent, strict QA grader inspecting a browser screenshot.\n"
            "Do NOT be generous. Reply with ONE JSON object ONLY:\n"
            '{"on_excalidraw": true/false, "clean_address_bar": true/false, '
            '"has_walls": true/false, "has_pitched_roof_lines": true/false, '
            '"has_door": true/false, "has_windows": true/false, '
            '"duplicate_overdraw": true/false, "overall_pass": true/false, '
            '"notes": "1-sentence critique"}\n'
            "Rules:\n"
            "- overall_pass is true ONLY if on_excalidraw=true, clean_address_bar=true, "
            "has_walls=true, has_pitched_roof_lines=true (real lines, NOT arrows), "
            "has_door=true, and duplicate_overdraw=false (one clean house, not messy overlapping retries)."
        )
        msgs = [
            Message("system", rubric_override or rubric),
            Message("user", "Grade this screenshot strictly according to the JSON rubric."),
        ]
        parts: list[str] = []
        async for chunk in provider.stream(msgs, images=[frame], max_tokens=220):
            parts.append(str(chunk))
        parsed = extract_json_object("".join(parts))
        if isinstance(parsed, dict):
            return {"judge_model": judge_spec, **parsed}
        return {"judge_model": judge_spec, "overall_pass": False, "notes": f"unparseable judge output: {''.join(parts)[:160]}"}
    except Exception as exc:
        return {"judge_model": judge_spec, "overall_pass": False, "notes": f"judge error: {exc}"}
    finally:
        if old_key is not None:
            os.environ["OPENROUTER_API_KEY"] = old_key
        else:
            os.environ.pop("OPENROUTER_API_KEY", None)


def _estimate_cost_usd(events: list[dict]) -> dict:
    in_tok = 0
    out_tok = 0
    cost_usd = 0.0
    turns = 0
    verifies = 0
    escalated_turns = 0
    for ev in events:
        kind = ev.get("type")
        if kind not in ("fast_drive_turn", "fast_drive_verify"):
            continue
        if kind == "fast_drive_turn":
            turns += 1
            if ev.get("escalated"):
                escalated_turns += 1
        else:
            verifies += 1
        ti = int(ev.get("in_tokens") or 0)
        to = int(ev.get("out_tokens") or 0)
        in_tok += ti
        out_tok += to
        prov = str(ev.get("provider") or "")
        model_id = prov.split(":", 1)[1] if ":" in prov else prov
        pin, pout = MODEL_PRICES_PER_M.get(model_id, (0.10, 0.50))
        cost_usd += (ti * pin + to * pout) / 1e6
    return {
        "phase_ms": {
            "planning": sum(e.get("elapsed_ms", 0) for e in events if e.get("type") == "fast_drive_turn"),
            "execution": sum(e.get("exec_ms", 0) for e in events),
            "repaint": sum(e.get("frame_ms", 0) for e in events),
            "verification": sum(e.get("elapsed_ms", 0) for e in events if e.get("type") == "fast_drive_verify"),
        },
        "turns": turns,
        "verifies": verifies,
        "escalated_turns": escalated_turns,
        "in_tokens": in_tok,
        "out_tokens": out_tok,
        "cost_usd": round(cost_usd, 6),
    }


def _stack_commands(trial_runs_dir: Path, provider: str, escalate: str, max_turns: int):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    for key_name in ("OPENROUTER_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        if not env.get(key_name):
            val = _read_dotenv_key(key_name)
            if val:
                env[key_name] = val

    port = _pick_free_port()
    env["FREEFALL_OWNER_TOKEN"] = os.urandom(32).hex()
    env["FREEFALL_OWNER_BRAIN"] = f"ws://127.0.0.1:{port}/v1/session"
    env["FREEFALL_ALLOW_DRIVE"] = "1"
    env["FREEFALL_FAST_DRIVE"] = "1"
    env["FREEFALL_UNBRIDLED"] = "1"
    env["FREEFALL_GATE_PROFILE"] = "floor"
    env["FREEFALL_LOG_SESSIONS"] = "1"
    env["FREEFALL_MAX_TURNS"] = str(max_turns)
    env["FREEFALL_APP_RESPONSE_TIMEOUT_S"] = "0.5"
    if escalate:
        env["FREEFALL_ESCALATE_MODEL"] = escalate

    brain_cmd = [
        sys.executable,
        "-m",
        "freefall",
        "serve",
        "--provider",
        provider,
        "--decider",
        "local",
        "--runs-dir",
        str(trial_runs_dir),
        "--port",
        str(port),
    ]
    bridge_cmd = [
        sys.executable,
        "-u",
        str(VOICE_BRIDGE),
        "--app",
        "auto",
        "--port",
        str(port),
        "--client-exe",
        str(CLIENT_EXE),
        "--repaint-ms",
        "80",
        "--max-edge",
        "1280",
        "--mode",
        "drive",
        "--auto-approve",
        "--emit-overlay",
        "--no-voice",
    ]

    return env, port, brain_cmd, bridge_cmd


def _run_one_trial(
    trial_num: int,
    *,
    task: str,
    provider: str,
    escalate: str,
    judge_spec: str,
    max_turns: int,
    seconds: int,
    backchannels: bool,
    seed: int,
    use_incognito: bool,
    bench_dir: Path,
    stamp: str,
) -> dict:
    rng = random.Random(seed + trial_num * 97)
    trial_id = f"bench-{stamp}-t{trial_num}"
    trial_runs_dir = bench_dir / f"{trial_id}-runs"
    trial_runs_dir.mkdir(parents=True, exist_ok=True)

    env, port, brain_cmd, bridge_cmd = _stack_commands(trial_runs_dir, provider, escalate, max_turns)
    brain_stdout = bench_dir / f"{trial_id}-brain.stdout.log"
    brain_stderr = bench_dir / f"{trial_id}-brain.stderr.log"

    brain_proc = None
    bridge_proc = None
    line_q: queue.Queue[str | None] = queue.Queue()
    bridge_lines: list[tuple[float, str]] = []
    injected_backchannels: list[tuple[float, str]] = []
    backchannels_ignored = 0
    queued_behind_count = 0
    first_say_s: float | None = None
    first_click_or_drag_s: float | None = None
    pip_outcome = "TIMEOUT"
    elapsed_s = 0.0
    stop_chatter = threading.Event()
    stdin_lock = threading.Lock()
    shots: dict[str, str] = {}

    with (brain_stdout.open("w", encoding="utf-8") as b_out,
          brain_stderr.open("w", encoding="utf-8") as b_err, Desktop(bench_dir) as desktop):
        browser = desktop.start(_find_brave_exe(), _enum_visible_windows, incognito=use_incognito)
        desktop.configure(env)
        print(f"[trial {trial_num}] disposable Brave hwnd={browser.hwnd} pid={browser.pid}", flush=True)
        try:
            brain_proc = desktop.spawn(
                brain_cmd, cwd=str(REPO_ROOT), env=env, stdout=b_out, stderr=b_err
            )
            if not _wait_tcp(port, 12.0):
                return {"trial": trial_num, "error": "brain did not open port"}

            browser.check()
            bridge_proc = desktop.spawn(
                bridge_cmd,
                cwd=str(REPO_ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

            def _reader() -> None:
                try:
                    for raw in bridge_proc.stdout:
                        line_q.put(raw.rstrip("\r\n"))
                finally:
                    line_q.put(None)

            threading.Thread(target=_reader, daemon=True).start()

            with stdin_lock:
                bridge_proc.stdin.write("STATE awake\n")
                bridge_proc.stdin.flush()

            # Wait up to 3s for awake/warm client banner (non-blocking!).
            wake_deadline = time.monotonic() + 3.0
            while time.monotonic() < wake_deadline:
                try:
                    msg = line_q.get(timeout=0.15)
                except queue.Empty:
                    if bridge_proc.poll() is not None:
                        break
                    continue
                if msg is None:
                    break
                print(f"[trial {trial_num}][init] {msg}", flush=True)
                if "MONITOR " in msg or "READY" in msg:
                    break

            print(f"[trial {trial_num}] speaking task: {task!r}", flush=True)
            t0 = time.perf_counter()
            with stdin_lock:
                bridge_proc.stdin.write(f"STATE heard {task}\n")
                bridge_proc.stdin.flush()

            # Inject realistic verbal commentary during the run.
            def _chatter() -> None:
                if not backchannels:
                    return
                picks = ["oof", "nice"] + rng.sample(
                    [p for p in DEFAULT_BACKCHANNELS if p not in ("oof", "nice")], k=2
                )
                for idx, phrase in enumerate(picks):
                    delay = 0.9 if idx == 0 else rng.uniform(1.4, 2.4)
                    if stop_chatter.wait(delay):
                        return
                    dt = time.perf_counter() - t0
                    injected_backchannels.append((round(dt, 3), phrase))
                    print(f"[trial {trial_num}][+{dt:5.2f}s][user-chatter] {phrase!r}", flush=True)
                    try:
                        with stdin_lock:
                            if bridge_proc.poll() is None:
                                bridge_proc.stdin.write(f"STATE heard {phrase}\n")
                                bridge_proc.stdin.flush()
                    except Exception:
                        return

            threading.Thread(target=_chatter, daemon=True).start()

            hard_deadline = t0 + seconds + 5.0
            while True:
                now = time.perf_counter()
                dt = now - t0
                if now >= hard_deadline:
                    elapsed_s = dt
                    pip_outcome = "HARD_TIMEOUT"
                    break
                try:
                    msg = line_q.get(timeout=0.2)
                except queue.Empty:
                    if bridge_proc.poll() is not None:
                        elapsed_s = time.perf_counter() - t0
                        pip_outcome = "EOF"
                        break
                    continue
                if msg is None:
                    elapsed_s = time.perf_counter() - t0
                    pip_outcome = "EOF"
                    break
                dt = time.perf_counter() - t0
                bridge_lines.append((round(dt, 3), msg))
                print(f"[trial {trial_num}][+{dt:5.2f}s] {msg}", flush=True)
                if first_say_s is None and msg.startswith("SAY "):
                    first_say_s = round(dt, 3)
                if first_click_or_drag_s is None and (msg.startswith("CLICK ") or msg.startswith("POINTER ")):
                    first_click_or_drag_s = round(dt, 3)
                if "ignored backchannel:" in msg:
                    backchannels_ignored += 1
                if "queued behind current task" in msg:
                    queued_behind_count += 1
                if msg == "STATE awake done" or msg.startswith("[brain] ok "):
                    elapsed_s = dt
                    pip_outcome = "DONE"
                    break
                if msg == "STATE awake unverified":
                    elapsed_s = dt
                    pip_outcome = "UNVERIFIED"
                    break
                if msg == "STATE heard failed" or msg.startswith("[brain] error ") or msg.startswith("[brain] failed "):
                    elapsed_s = dt
                    pip_outcome = f"FAILED ({msg})"
                    break

            stop_chatter.set()
            time.sleep(0.35)
            window_path = bench_dir / f"{trial_id}-window.png"
            browser.screenshot(window_path)
            shots = {"window": str(window_path), "foreground_hwnd": str(browser.hwnd),
                     "foreground_title": browser.title(), "pid": str(browser.pid)}

            try:
                with stdin_lock:
                    bridge_proc.stdin.write("QUIT\n")
                    bridge_proc.stdin.flush()
                bridge_proc.wait(timeout=3.0)
            except Exception:
                pass
        finally:
            stop_chatter.set()
            if bridge_proc is not None and bridge_proc.poll() is None:
                bridge_proc.terminate()
                try:
                    bridge_proc.wait(timeout=2.0)
                except Exception:
                    bridge_proc.kill()
            if brain_proc is not None and brain_proc.poll() is None:
                brain_proc.terminate()
                try:
                    brain_proc.wait(timeout=2.0)
                except Exception:
                    brain_proc.kill()

    trace_files = sorted(trial_runs_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    trace_file = str(trace_files[0]) if trace_files else None
    events: list[dict] = []
    if trace_files:
        for raw in trace_files[0].read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                events.append(json.loads(raw))
            except ValueError:
                pass
    cost_stats = _estimate_cost_usd(events)

    judge_verdict: dict = {"overall_pass": False, "notes": "no window screenshot"}
    if shots.get("window") and Path(shots["window"]).is_file():
        judge_verdict = asyncio.run(_independent_grade_house(Path(shots["window"]), env, judge_spec))

    trial_result = {
        "trial": trial_num,
        "trial_id": trial_id,
        "task": task,
        "provider": provider,
        "escalate": escalate,
        "pip_outcome": pip_outcome,
        "elapsed_s": round(elapsed_s, 3),
        "first_say_s": first_say_s,
        "first_action_s": first_click_or_drag_s,
        "backchannels_injected": injected_backchannels,
        "backchannels_ignored": backchannels_ignored,
        "accidental_queues": queued_behind_count,
        "usage": cost_stats,
        "independent_grade": judge_verdict,
        "true_success": bool(
            pip_outcome == "DONE"
            and judge_verdict.get("overall_pass") is True
            and queued_behind_count == 0
        ),
        "false_completion": bool(
            pip_outcome == "DONE" and judge_verdict.get("overall_pass") is not True
        ),
        "screenshots": shots,
        "trace_file": trace_file,
        "brain_stderr": str(brain_stderr),
    }
    return trial_result


def main() -> int:
    parser = argparse.ArgumentParser(description="Real-world Windows Brave Incognito + Excalidraw house benchmark.")
    parser.add_argument(
        "--task",
        default="In this incognito Brave window, go to excalidraw.com using the address bar and draw a house",
        help="Exact plain-English spoken task",
    )
    parser.add_argument("--provider", default="openrouter:anthropic/claude-haiku-5.5")
    parser.add_argument("--escalate", default="openrouter:anthropic/claude-sonnet-5.6")
    parser.add_argument("--judge", default="openrouter:anthropic/claude-sonnet-5.6", help="Independent vision judge model")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--seconds", type=int, default=75)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--no-backchannels", action="store_true")
    parser.add_argument("--no-incognito", action="store_true", help="Use a disposable non-private profile")
    args = parser.parse_args()

    if not CLIENT_EXE.is_file():
        print(f"ERROR: missing release binary {CLIENT_EXE}", file=sys.stderr)
        return 2

    if b"FREEFALL_BENCH_WINDOWS" not in CLIENT_EXE.read_bytes():
        parser.error("rebuild the Windows client with disposable HWND checks first")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bench_dir = REPO_ROOT / ".scratch" / "pip-bench"
    bench_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for i in range(1, args.trials + 1):
        res = _run_one_trial(
            i,
            task=args.task,
            provider=args.provider,
            escalate=args.escalate,
            judge_spec=args.judge,
            max_turns=args.max_turns,
            seconds=args.seconds,
            backchannels=not args.no_backchannels,
            seed=args.seed,
            use_incognito=not args.no_incognito,
            bench_dir=bench_dir,
            stamp=stamp,
        )
        results.append(res)
        g = res.get("independent_grade", {})
        print(
            f"--- Trial {i}/{args.trials}: pip={res.get('pip_outcome')} "
            f"judge_pass={g.get('overall_pass')} elapsed={res.get('elapsed_s')}s "
            f"turns={res.get('usage', {}).get('turns')} cost=${res.get('usage', {}).get('cost_usd', 0):.5f} "
            f"chatter_ignored={res.get('backchannels_ignored')}/{len(res.get('backchannels_injected', []))} "
            f"queues={res.get('accidental_queues')} | {g.get('notes', '')}",
            flush=True,
        )

    times = [r["elapsed_s"] for r in results if isinstance(r.get("elapsed_s"), (int, float))]
    costs = [r.get("usage", {}).get("cost_usd", 0.0) for r in results]
    true_ok = sum(1 for r in results if r.get("true_success"))
    false_done = sum(1 for r in results if r.get("false_completion"))
    summary = {
        "stamp": stamp,
        "provider": args.provider,
        "escalate": args.escalate,
        "judge": args.judge,
        "trials": args.trials,
        "true_success": true_ok,
        "false_completions": false_done,
        "median_s": round(statistics.median(times), 3) if times else 0.0,
        "total_cost_usd": round(sum(costs), 6),
        "cost_per_success_usd": round(sum(costs) / true_ok, 6) if true_ok else None,
        "results": results,
    }
    out_path = bench_dir / f"baseline-{stamp}.json"
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n=== BASELINE SUMMARY ===", flush=True)
    print(
        f"true_success={true_ok}/{args.trials}  false_completions={false_done}  "
        f"median={summary['median_s']:.2f}s  total_cost=${summary['total_cost_usd']:.5f}  "
        f"report={out_path}",
        flush=True,
    )
    return 0 if (true_ok == args.trials and false_done == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
