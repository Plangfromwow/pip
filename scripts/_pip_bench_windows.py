"""Disposable Win32 processes for opt-in desktop benchmarks. No input on import."""

from __future__ import annotations

import ctypes as ct
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path


def _api():
    kernel, user = ct.windll.kernel32, ct.windll.user32
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.OpenProcess.restype = wt.HANDLE
    user.GetForegroundWindow.restype = wt.HWND
    user.FindWindowExW.restype = wt.HWND
    return kernel, user


def _focus_hwnd(hwnd: int, timeout_s: float = 1.5) -> None:
    kernel, user = _api()
    target = wt.HWND(hwnd)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if user.GetForegroundWindow() == hwnd:
            return
        fg = user.GetForegroundWindow()
        fg_tid = user.GetWindowThreadProcessId(wt.HWND(fg), None) if fg else 0
        cur_tid = kernel.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user.BringWindowToTop(target)
            user.SetForegroundWindow(target)
        finally:
            if attached:
                user.AttachThreadInput(fg_tid, cur_tid, False)
        if user.GetForegroundWindow() == hwnd:
            return
        # Tap Alt to satisfy Windows foreground lock if SetForegroundWindow was ignored.
        user.keybd_event(0x12, 0, 0, 0)
        user.keybd_event(0x12, 0, 2, 0)
        user.SetForegroundWindow(target)
        time.sleep(0.08)


def _identity(hwnd):
    kernel, user = _api()
    pid = wt.DWORD()
    user.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(pid))
    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid.value))
    if not handle:
        raise RuntimeError("cannot identify disposable window")
    times = [ct.c_ulonglong() for _ in range(4)]
    try:
        if not kernel.GetProcessTimes(handle, *(ct.byref(t) for t in times)):
            raise ct.WinError()
        return pid.value, times[0].value
    finally:
        kernel.CloseHandle(handle)


@dataclass(frozen=True)
class Window:
    app: str
    hwnd: int
    pid: int
    birth: int
    state_file: str | None = None

    def check(self, *, front=True):
        _, user = _api()
        if _identity(self.hwnd) != (self.pid, self.birth) or not user.IsWindowVisible(wt.HWND(self.hwnd)):
            raise RuntimeError(f"{self.app} lost its disposable window")
        if front and user.GetForegroundWindow() != self.hwnd:
            raise RuntimeError(f"{self.app} lost foreground")

    def title(self):
        self.check(front=False)
        buf = ct.create_unicode_buffer(512)
        ct.windll.user32.GetWindowTextW(wt.HWND(self.hwnd), buf, len(buf))
        return buf.value

    def text_length(self):
        """Inspect scratch editor content length without synthetic input."""
        self.check(front=False)
        if self.state_file is not None:
            p = Path(self.state_file)
            return len(p.read_text(encoding="utf-8")) if p.exists() else 0
        _, user = _api()
        edit = user.FindWindowExW(wt.HWND(self.hwnd), None, "Edit", None)
        result = ct.c_size_t()
        if not edit or not user.SendMessageTimeoutW(wt.HWND(edit), 14, 0, 0, 2, 500, ct.byref(result)):
            raise RuntimeError("cannot inspect scratch Notepad")
        return result.value

    def screenshot(self, path):
        from PIL import ImageGrab

        self.check()
        _, user = _api()
        rect = wt.RECT()
        if not user.GetWindowRect(wt.HWND(self.hwnd), ct.byref(rect)):
            raise ct.WinError()
        # Chromium/Brave GPU surfaces often render black under PrintWindow (`window=hwnd`).
        # Since `self.check()` verified this HWND is foreground, grab its exact screen rect.
        image = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True)
        self.check()
        if image.convert("L").getextrema()[1] < 10:
            raise RuntimeError("empty window capture")
        image.save(path)


class Desktop(ExitStack):
    """Assign suspended children to a private job before they can spawn helpers."""

    def __init__(self, directory: Path):
        super().__init__()
        self.directory = directory
        self.processes = []
        self.windows = {}
        self.job = None

    def __enter__(self):
        kernel, user = _api()
        user.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
        self.profile = self.enter_context(
            tempfile.TemporaryDirectory(dir=self.directory, ignore_cleanup_errors=True)
        )
        self.job = wt.HANDLE(kernel.CreateJobObjectW(None, None))
        if not self.job:
            self.close()
            raise ct.WinError()
        self.callback(self._finish)
        return self

    def _finish(self):
        kernel, user = _api()
        try:
            for window in self.windows.values():
                try:
                    window.check(front=False)
                    user.PostMessageW(wt.HWND(window.hwnd), 0x10, 0, 0)
                except (OSError, RuntimeError):
                    continue
            if self.windows:
                time.sleep(0.25)
            # Includes browser helpers and the warm release client on failures.
            if not kernel.TerminateJobObject(self.job, 1):
                raise ct.WinError()
            for proc in self.processes:
                proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe:
                        pipe.close()
            time.sleep(0.25)
        finally:
            kernel.CloseHandle(self.job)

    def spawn(self, args, *, exact_image=False, **kwargs):
        proc = subprocess.Popen(args, creationflags=0x4 | 0x08000000, **kwargs)  # suspended, no console
        self.processes.append(proc)
        handle = wt.HANDLE(int(proc._handle))
        try:
            if not ct.windll.kernel32.AssignProcessToJobObject(self.job, handle):
                raise ct.WinError()
            if exact_image:
                # Reject app-execution redirects before a launcher can forward
                # the request to a personal Notepad or browser session.
                buf = ct.create_unicode_buffer(32768)
                size = wt.DWORD(len(buf))
                if not ct.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ct.byref(size)):
                    raise ct.WinError()
                if not os.path.samefile(buf.value, args[0]):
                    raise RuntimeError("disposable executable was redirected")
            if ct.windll.ntdll.NtResumeProcess(handle) != 0:
                raise RuntimeError("could not resume disposable process")
            return proc
        except BaseException:
            proc.kill()
            proc.wait()
            raise

    def launch(self, app, args, enumerate_windows, *, state_file: Path | None = None):
        before = set(enumerate_windows())
        proc = self.spawn(args, exact_image=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 12
        _, user = _api()
        while time.monotonic() < deadline and proc.poll() is None:
            for hwnd, title in enumerate_windows().items():
                if hwnd in before or app.lower() not in title.lower():
                    continue
                pid = wt.DWORD()
                user.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(pid))
                if pid.value != proc.pid:
                    continue
                window = Window(app, hwnd, *_identity(hwnd), state_file=str(state_file) if state_file else None)
                if window.pid != proc.pid:
                    raise RuntimeError("window changed during startup")
                self.windows[app] = window
                window.check(front=False)
                # Full-screen Drive starts on display 1. Both disposable
                # windows must cover the primary monitor before it captures.
                user.ShowWindow(wt.HWND(hwnd), 9)
                if not user.SetWindowPos(wt.HWND(hwnd), None, 0, 0, 0, 0, 0x15):
                    raise ct.WinError()
                user.ShowWindow(wt.HWND(hwnd), 3)
                _focus_hwnd(hwnd)
                time.sleep(0.35)
                window.check()
                bounds = wt.RECT()
                if not user.GetWindowRect(wt.HWND(hwnd), ct.byref(bounds)) or bounds.left > 0 or bounds.top > 0:
                    raise RuntimeError(f"{app} did not maximize on the primary monitor")
                return window
            time.sleep(0.05)
        raise RuntimeError(f"no new {app} HWND owned by launch PID {proc.pid}")

    def start(self, brave, enumerate_windows, switch=False, *, incognito=True, accessibility=False):
        if not brave:
            raise RuntimeError("Brave executable not found")
        if switch:
            # Windows 11 replaces notepad.exe with a Store app execution alias
            # that forwards to a different PID and restores personal tabs. Run a
            # disposable standalone scratch editor owned directly by our job PID.
            state_file = Path(self.profile) / "scratch_notepad.txt"
            scratch_code = (
                "import pathlib, sys, tkinter as tk\n"
                "p = pathlib.Path(sys.argv[1])\n"
                "root = tk.Tk()\n"
                "root.title('Untitled - Notepad')\n"
                "root.geometry('1200x800+0+0')\n"
                "txt = tk.Text(root, font=('Consolas', 14))\n"
                "txt.pack(fill='both', expand=True)\n"
                "def sync(_e=None): p.write_text(txt.get('1.0', 'end-1c'), encoding='utf-8')\n"
                "txt.bind('<KeyRelease>', sync)\n"
                "sync()\n"
                "root.mainloop()\n"
            )
            note = self.launch(
                "Notepad",
                [sys.executable, "-c", scratch_code, str(state_file)],
                enumerate_windows,
                state_file=state_file,
            )
            if note.text_length() != 0:
                raise RuntimeError("Notepad is not empty")
        return self.launch("Brave", [
            str(brave), f"--user-data-dir={self.profile}", *(["--incognito"] if incognito else []), "--new-window",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-features=Translate",
            *(["--force-renderer-accessibility"] if accessibility else []), "--start-maximized", "about:blank",
        ], enumerate_windows)

    def configure(self, env):
        env["FREEFALL_BENCH_WINDOWS"] = ",".join(
            f"{w.app}:{w.hwnd}:{w.pid}:{w.birth}" for w in self.windows.values()
        )
        env.pop("FREEFALL_BENCH_SWITCH", None)
        if "Notepad" in self.windows:
            env["FREEFALL_BENCH_SWITCH"] = "1"


def browser_state(browser):
    """Read tab names and the omnibox through UI Automation, without keystrokes."""
    browser.check()
    script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$env:PIP_BENCH_HWND)
function Get-BenchElements($type) {
    $condition = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $type)
    $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condition)
}
$strip = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
    [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Tab))
$tabs = if ($strip) {
    @($strip.FindAll([System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::TabItem)) |
        ForEach-Object { $_.Current.Name })
} else { @() }
$urls = @(Get-BenchElements ([System.Windows.Automation.ControlType]::Edit) |
    Where-Object { $_.Current.Name -match 'address|omnibox' } |
    ForEach-Object { $_.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value })
@{tabs=$tabs; urls=$urls} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        creationflags=0x08000000, env={**os.environ, "PIP_BENCH_HWND": str(browser.hwnd)},
        timeout=8, capture_output=True, check=True, text=True,
    )
    browser.check()
    raw = json.loads(result.stdout)
    tabs_raw = raw.get("tabs") or []
    urls_raw = raw.get("urls") or []
    if isinstance(tabs_raw, str):
        tabs_raw = [tabs_raw]
    if isinstance(urls_raw, str):
        urls_raw = [urls_raw]
    # Brave appends volatile " - Memory usage - XX.X MB" suffixes to tab UIA names.
    tabs = [t.split(" - Memory usage - ", 1)[0].strip() for t in tabs_raw if isinstance(t, str)]
    urls = [u for u in urls_raw if isinstance(u, str)]
    return {"tabs": tabs, "urls": urls, "title": browser.title()}


def held_inputs():
    # Poll just the high bit. The low bit describes unrelated historical events.
    return [vk for vk in (*range(1, 7), *range(8, 256)) if ct.windll.user32.GetAsyncKeyState(vk) & 0x8000]

