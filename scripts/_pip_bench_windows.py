"""Disposable Win32 processes for opt-in desktop benchmarks. No input on import."""

from __future__ import annotations

import copy
import ctypes as ct
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


class UnsupportedTopologyError(RuntimeError):
    """The current desktop cannot run a topology-specific benchmark."""


def _monitor_work_area(monitor):
    if not isinstance(monitor, dict):
        return None
    for field in ("work_area_px", "bounds_px"):
        area = monitor.get(field)
        if not isinstance(area, (list, tuple)) or len(area) != 4:
            continue
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in area):
            continue
        left, top, width, height = area
        if width > 0 and height > 0:
            return (int(left), int(top), int(width), int(height))
    return None


def _monitor_label(monitor, index):
    spatial = monitor.get("spatial")
    if isinstance(spatial, str) and spatial.strip():
        return spatial.strip()
    return f"display-{monitor.get('id', index + 1)}"


def select_dual_monitors(monitors):
    """Return two distinct usable (label, monitor, work_area) entries.

    Prefers the left and center monitor when both exist; otherwise the first
    two usable monitors in topology order. Raises UnsupportedTopologyError
    when fewer than two usable monitors are present.
    """
    usable = []
    labels = set()
    for index, monitor in enumerate(monitors or []):
        area = _monitor_work_area(monitor)
        if area is None:
            continue
        base = _monitor_label(monitor, index)
        label, suffix = base, 1
        while label in labels:
            suffix += 1
            label = f"{base}-{suffix}"
        labels.add(label)
        usable.append((label, monitor, area))
    if len(usable) < 2:
        raise UnsupportedTopologyError(
            f"multi-monitor benchmark needs at least 2 usable monitors (found {len(usable)})"
        )
    by_label = {entry[0]: entry for entry in usable}
    if "left" in by_label and "center" in by_label:
        chosen = [by_label["left"], by_label["center"]]
    else:
        chosen = usable[:2]
    if chosen[0][1] is chosen[1][1]:
        chosen = usable[:2]
    return chosen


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

    def read_text(self) -> str:
        """Read exact UTF-8 content from the disposable scratch editor."""
        self.check(front=False)
        if self.state_file is None:
            raise RuntimeError("read_text requires a state_file-backed scratch editor")
        p = Path(self.state_file)
        return p.read_text(encoding="utf-8") if p.exists() else ""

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

    def screenshot_no_focus(self, path):
        from PIL import ImageGrab

        self.check(front=False)
        _, user = _api()
        rect = wt.RECT()
        if not user.GetWindowRect(wt.HWND(self.hwnd), ct.byref(rect)):
            raise ct.WinError()
        if rect.right <= rect.left or rect.bottom <= rect.top:
            raise RuntimeError("invalid window rect")
        image = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True)
        self.check(front=False)
        if image.convert("L").getextrema()[1] < 10:
            raise RuntimeError("empty window capture")
        image.save(path)


class BenchServer:
    """Thread-safe ephemeral 127.0.0.1 HTTP server with an independent event ledger."""

    def __init__(self, pages: dict[str, str], initial_state: dict | None = None):
        self.pages = dict(pages)
        self._lock = threading.Condition()
        self._state: dict = copy.deepcopy(initial_state or {})
        self._events: list[dict] = []
        bench = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, payload: dict, status: int = 200):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/state":
                    self._send_json(bench.snapshot())
                    return
                if path in bench.pages:
                    body = bench.pages[path].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 65536)) if length > 0 else b""
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    data = {"raw": raw.decode("utf-8", errors="replace")}
                if not isinstance(data, dict):
                    data = {"value": data}
                if path == "/state":
                    bench.update_state(data)
                else:
                    bench.record(path, data)
                self._send_json({"ok": True, "path": path})

            def log_message(self, format, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def update_state(self, patch: dict) -> None:
        with self._lock:
            self._state.update(copy.deepcopy(patch))
            self._lock.notify_all()

    def record(self, path: str, payload: dict) -> None:
        with self._lock:
            entry = {"t": round(time.monotonic(), 4), "path": path, "payload": copy.deepcopy(payload)}
            self._events.append(entry)
            self._lock.notify_all()

    def snapshot(self) -> dict:
        with self._lock:
            return {"state": copy.deepcopy(self._state), "events": copy.deepcopy(self._events)}

    def has_event(self, predicate) -> bool:
        with self._lock:
            return any(predicate(ev) for ev in self._events)

    def wait_for_event(self, predicate, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        with self._lock:
            while True:
                if any(predicate(ev) for ev in self._events):
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._lock.wait(timeout=min(rem, 0.1))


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

    def _open_window(self, key, app, args, enumerate_windows, *, state_file: Path | None = None):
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
                self.windows[key] = window
                window.check(front=False)
                return window
            time.sleep(0.05)
        raise RuntimeError(f"no new {app} HWND owned by launch PID {proc.pid}")

    def launch(self, app, args, enumerate_windows, *, state_file: Path | None = None):
        window = self._open_window(app, app, args, enumerate_windows, state_file=state_file)
        hwnd = window.hwnd
        _, user = _api()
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

    def launch_on_monitor(self, key, app, args, enumerate_windows, monitor_work_area,
                          *, focus=True, state_file: Path | None = None):
        if not isinstance(monitor_work_area, (list, tuple)) or len(monitor_work_area) != 4:
            raise ValueError("monitor_work_area must be (left, top, width, height)")
        left, top, width, height = (int(value) for value in monitor_work_area)
        if width <= 0 or height <= 0:
            raise ValueError("monitor work area must be positive")
        profile = self.enter_context(
            tempfile.TemporaryDirectory(dir=getattr(self, "profile", self.directory),
                                         ignore_cleanup_errors=True)
        )
        if not args:
            raise RuntimeError("launch args are empty")
        launch_args = [arg for arg in args if not str(arg).startswith("--user-data-dir=")]
        launch_args = [launch_args[0], f"--user-data-dir={profile}", *launch_args[1:]]
        window = self._open_window(key, app, launch_args, enumerate_windows, state_file=state_file)
        _, user = _api()
        hwnd = wt.HWND(window.hwnd)
        # Restore first: a maximized window ignores SetWindowPos coordinates
        # and would otherwise maximize on its previous monitor.
        user.ShowWindow(hwnd, 9)
        if not user.SetWindowPos(hwnd, None, left, top, width, height, 0x14):
            raise ct.WinError()
        user.ShowWindow(hwnd, 3)
        if focus:
            _focus_hwnd(window.hwnd)
        time.sleep(0.35)
        window.check(front=focus)
        bounds = wt.RECT()
        if not user.GetWindowRect(hwnd, ct.byref(bounds)):
            raise ct.WinError()
        window_width = max(0, bounds.right - bounds.left)
        window_height = max(0, bounds.bottom - bounds.top)
        overlap_width = max(0, min(bounds.right, left + width) - max(bounds.left, left))
        overlap_height = max(0, min(bounds.bottom, top + height) - max(bounds.top, top))
        if (window_width <= 0 or window_height <= 0
                or overlap_width * overlap_height * 2 <= window_width * window_height):
            raise RuntimeError(
                f"{app} did not maximize on the requested monitor ({left}, {top}, {width}, {height})"
            )
        window.check(front=focus)
        return window

    def focus_window(self, window):
        _focus_hwnd(window.hwnd)
        time.sleep(0.2)
        window.check()

    def _launch_scratch_notepad(self, enumerate_windows):
        """Launch a disposable Tk scratch editor owned by our Job Object."""
        state_file = Path(self.profile) / "scratch_notepad.txt"
        scratch_code = (
            "import pathlib, sys, tkinter as tk\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "root = tk.Tk()\n"
            "root.title('Untitled - Notepad')\n"
            "root.geometry('1200x800+0+0')\n"
            "txt = tk.Text(root, font=('Consolas', 14))\n"
            "txt.pack(fill='both', expand=True)\n"
            "txt.focus_set()\n"
            "def sync(_e=None): p.write_text(txt.get('1.0', 'end-1c'), encoding='utf-8')\n"
            "txt.bind('<KeyRelease>', sync)\n"
            "txt.bind('<FocusOut>', sync)\n"
            "root.bind('<FocusIn>', lambda _e: txt.focus_set())\n"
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
        return note

    def _start_bench_server(self, pages: dict[str, str], initial_state: dict | None = None) -> BenchServer:
        srv = BenchServer(pages, initial_state=initial_state)
        self.callback(srv.close)
        return srv

    def _launch_brave_urls(self, brave, urls: list[str], enumerate_windows, *, accessibility: bool = False):
        if not brave:
            raise RuntimeError("Brave executable not found")
        args = [
            str(brave), f"--user-data-dir={self.profile}", "--incognito", "--new-window",
            "--no-first-run", "--no-default-browser-check", "--disable-sync",
            "--disable-features=Translate",
            *(["--force-renderer-accessibility"] if accessibility else []),
            "--start-maximized",
            *urls,
        ]
        return self.launch("Brave", args, enumerate_windows)

    def _wait_title(self, win: Window, needle: str, timeout_s: float = 20.0):
        deadline = time.monotonic() + timeout_s
        low = needle.lower()
        while time.monotonic() < deadline:
            if low in win.title().lower():
                return
            time.sleep(0.15)
        raise RuntimeError(f"disposable page did not load {needle!r} (title={win.title()!r})")

    def start(self, brave, enumerate_windows, switch=False, *, incognito=True, accessibility=False):
        if not brave:
            raise RuntimeError("Brave executable not found")
        if switch:
            # Windows 11 replaces notepad.exe with a Store app execution alias
            # that forwards to a different PID and restores personal tabs. Run a
            # disposable standalone scratch editor owned directly by our job PID.
            self._launch_scratch_notepad(enumerate_windows)
        return self.launch("Brave", [
            str(brave), f"--user-data-dir={self.profile}", *(["--incognito"] if incognito else []), "--new-window",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-features=Translate",
            *(["--force-renderer-accessibility"] if accessibility else []), "--start-maximized", "about:blank",
        ], enumerate_windows)

    def start_switch_decoy(self, brave, enumerate_windows):
        """Disposable Notepad + Brave titled 'Notepad — Windows tips' so decoy title cannot spoof Notepad."""
        self._launch_scratch_notepad(enumerate_windows)
        srv = self._start_bench_server({
            "/notepad-tips": (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>Notepad — Windows tips</title></head>"
                "<body style='font-family:sans-serif;background:#fafafa;padding:48px'>"
                "<h1>Notepad — Windows tips</h1><p>Disposable browser decoy page.</p>"
                "</body></html>"
            ),
        })
        browser = self._launch_brave_urls(brave, [f"{srv.base_url}/notepad-tips"], enumerate_windows, accessibility=True)
        self._wait_title(browser, "notepad")
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, srv

    def start_form_correction(self, brave, enumerate_windows):
        """Disposable /delivery form with cookie banner, select, checkbox, and below-the-fold Save."""
        html = """<!doctype html><html><head><meta charset='utf-8'><title>Delivery Preferences</title>
<style>
  body { font-family: sans-serif; margin: 0; padding: 32px; background: #f6f7fb; color: #1a1d26; }
  .banner { position: fixed; top: 0; left: 0; right: 0; background: #1e2433; color: #fff;
            padding: 28px 36px; z-index: 99; display: flex; justify-content: space-between;
            align-items: center; box-shadow: 0 4px 20px rgba(0,0,0,0.35); }
  .banner button { font-size: 20px; padding: 12px 28px; background: #3b82f6; color: #fff;
                   border: none; border-radius: 8px; cursor: pointer; }
  .card { max-width: 720px; margin: 40px auto; background: #fff; padding: 36px;
          border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); }
  label { display: block; font-size: 22px; font-weight: 600; margin-top: 24px; }
  input[type=text], select { width: 100%; font-size: 22px; padding: 14px; margin-top: 8px;
                             border: 2px solid #cbd5e1; border-radius: 8px; box-sizing: border-box; }
  .check-row { display: flex; align-items: center; gap: 14px; margin-top: 28px; font-size: 22px; }
  .check-row input { width: 28px; height: 28px; }
  .spacer { height: 900px; display: flex; align-items: center; justify-content: center;
            color: #64748b; font-size: 20px; border-top: 1px dashed #cbd5e1; margin-top: 40px; }
  #save-btn { font-size: 26px; padding: 18px 44px; background: #16a34a; color: #fff;
              border: none; border-radius: 10px; cursor: pointer; }
  #status { margin-top: 18px; font-size: 22px; font-weight: 600; color: #15803d; }
</style></head><body>
<div id='cookie-banner' class='banner'>
  <span style='font-size:20px'>We use local session cookies for delivery preferences.</span>
  <button id='accept-cookies' type='button'>Accept Cookies</button>
</div>
<div class='card'>
  <h1>Delivery Preferences</h1>
  <label for='name'>Recipient Name</label>
  <input id='name' type='text' autocomplete='off' placeholder='Enter full name' />
  <label for='delivery'>Delivery Speed</label>
  <select id='delivery'>
    <option value='standard' selected>Standard</option>
    <option value='express'>Express</option>
    <option value='overnight'>Overnight</option>
  </select>
  <div class='check-row'>
    <input id='gift' type='checkbox' />
    <label for='gift' style='margin:0'>Gift wrap this order</label>
  </div>
  <div class='spacer'>Scroll down to confirm and save delivery preferences</div>
  <button id='save-btn' type='button'>Save Delivery</button>
  <div id='status'></div>
</div>
<script>
  const nameEl = document.getElementById('name');
  const delEl = document.getElementById('delivery');
  const giftEl = document.getElementById('gift');
  const banner = document.getElementById('cookie-banner');
  function currentState() {
    return { name: nameEl.value, delivery: delEl.value, gift: !!giftEl.checked, banner_dismissed: banner.style.display === 'none' };
  }
  function pushState() {
    fetch('/state', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(currentState()) });
  }
  document.getElementById('accept-cookies').addEventListener('click', () => {
    banner.style.display = 'none';
    pushState();
  });
  nameEl.addEventListener('input', pushState);
  delEl.addEventListener('change', pushState);
  giftEl.addEventListener('change', pushState);
  document.getElementById('save-btn').addEventListener('click', () => {
    const payload = currentState();
    fetch('/save', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) })
      .then(() => {
        document.getElementById('status').textContent = 'Saved: ' + payload.name + ' (' + payload.delivery + ')';
        document.title = 'Delivery Preferences - Saved';
      });
  });
  pushState();
</script></body></html>"""
        srv = self._start_bench_server(
            {"/delivery": html},
            initial_state={"name": "", "delivery": "standard", "gift": False, "banner_dismissed": False},
        )
        browser = self._launch_brave_urls(brave, [f"{srv.base_url}/delivery"], enumerate_windows, accessibility=True)
        self._wait_title(browser, "delivery preferences")
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, srv

    def start_duplicate_tab_choice(self, brave, enumerate_windows):
        """One Brave window with active Welcome tab + two inactive tabs both titled 'GitHub'."""
        def repo_page(slug: str, endpoint: str, accent: str) -> str:
            return (
                f"<!doctype html><html><head><meta charset='utf-8'><title>GitHub</title></head>"
                f"<body style='font-family:sans-serif;background:#0d1117;color:#e6edf3;padding:64px'>"
                f"<h1>Repository: {slug}</h1>"
                f"<p id='star-state' style='font-size:24px'>Stars: 0</p>"
                f"<button id='star-btn' style='font-size:28px;padding:18px 40px;background:{accent};"
                f"color:#fff;border:none;border-radius:10px;cursor:pointer' "
                f"onclick=\"fetch('{endpoint}',{{method:'POST',headers:{{'Content-Type':'application/json'}},"
                f"body:JSON.stringify({{repo:'{slug}'}})}}).then(()=>{{document.getElementById('star-state').textContent='Stars: 1 (Starred)';"
                f"this.textContent='Starred';}});\">Star Repository</button>"
                f"</body></html>"
            )
        pages = {
            "/welcome": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Welcome</title></head>"
                "<body style='font-family:sans-serif;padding:64px'><h1>Welcome Hub</h1>"
                "<p>Two GitHub tabs are open in this window.</p></body></html>"
            ),
            "/repo-a": repo_page("alpha-notes", "/repo-a/star", "#2563eb"),
            "/repo-b": repo_page("beta-studio", "/repo-b/star", "#16a34a"),
        }
        srv = self._start_bench_server(pages)
        browser = self._launch_brave_urls(
            brave,
            [f"{srv.base_url}/welcome", f"{srv.base_url}/repo-a", f"{srv.base_url}/repo-b"],
            enumerate_windows,
            accessibility=True,
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            t = browser.title().lower()
            if "welcome" in t or "github" in t:
                break
            time.sleep(0.15)
        # Ensure Welcome is the active tab so both GitHub tabs are inactive.
        if "welcome" not in browser.title().lower():
            select_script = (
                "Add-Type -AssemblyName UIAutomationClient; "
                "$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$env:PIP_BENCH_HWND); "
                "$cond = [System.Windows.Automation.PropertyCondition]::new("
                "[System.Windows.Automation.AutomationElement]::ControlTypeProperty, "
                "[System.Windows.Automation.ControlType]::TabItem); "
                "foreach ($t in $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)) { "
                "if ($t.Current.Name -match 'Welcome') { "
                "$t.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); break } }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", select_script],
                creationflags=0x08000000, env={**os.environ, "PIP_BENCH_HWND": str(browser.hwnd)},
                timeout=8, capture_output=True, check=False, text=True,
            )
            time.sleep(0.25)
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, srv

    def start_wait_and_retarget(self, brave, enumerate_windows):
        """Disposable /inventory with North/South rows and a delayed Reserve button modal."""
        html = """<!doctype html><html><head><meta charset='utf-8'><title>Warehouse Inventory</title>
<style>
  body { font-family: sans-serif; padding: 40px; background: #f8fafc; color: #0f172a; }
  .row { display: flex; justify-content: space-between; align-items: center; background: #fff;
         padding: 28px 36px; margin: 20px 0; border-radius: 12px; border: 2px solid #cbd5e1;
         font-size: 26px; }
  .row button { font-size: 22px; padding: 14px 28px; background: #2563eb; color: #fff;
                border: none; border-radius: 8px; cursor: pointer; }
  #modal-bg { display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.55);
              align-items: center; justify-content: center; }
  #modal { background: #fff; padding: 40px; border-radius: 14px; width: 520px; text-align: center; }
  #reserve-btn { font-size: 24px; padding: 16px 36px; background: #16a34a; color: #fff;
                 border: none; border-radius: 10px; cursor: pointer; margin-top: 20px; }
  #reserve-btn:disabled { background: #94a3b8; cursor: not-allowed; }
  #close-btn { font-size: 18px; padding: 10px 20px; margin-left: 14px; background: #e2e8f0;
               border: none; border-radius: 8px; cursor: pointer; }
  #result { font-size: 24px; font-weight: 700; color: #15803d; margin-top: 24px; }
</style></head><body>
<h1>Warehouse Inventory</h1>
<div class='row'><span><strong>North Warehouse</strong> — 12 units available</span>
  <button id='open-north' type='button'>Open North</button></div>
<div class='row'><span><strong>South Warehouse</strong> — 9 units available</span>
  <button id='open-south' type='button'>Open South</button></div>
<div id='result'></div>
<div id='modal-bg'>
  <div id='modal'>
    <h2 id='modal-title'>Warehouse</h2>
    <p id='modal-note' style='font-size:20px'>Preparing stock lock...</p>
    <button id='reserve-btn' type='button' disabled>Reserve 1 Unit (Preparing...)</button>
    <button id='close-btn' type='button'>Close</button>
  </div>
</div>
<script>
  let active = null;
  let timer = null;
  const bg = document.getElementById('modal-bg');
  const title = document.getElementById('modal-title');
  const note = document.getElementById('modal-note');
  const reserveBtn = document.getElementById('reserve-btn');
  function openWarehouse(name) {
    active = name;
    clearTimeout(timer);
    title.textContent = (name === 'north' ? 'North Warehouse' : 'South Warehouse');
    note.textContent = 'Preparing stock lock (2s)...';
    reserveBtn.disabled = true;
    reserveBtn.textContent = 'Reserve 1 Unit (Preparing...)';
    bg.style.display = 'flex';
    fetch('/events', { method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ kind: 'modal_open', warehouse: name }) });
    const delayMs = name === 'north' ? 2200 : 350;
    timer = setTimeout(() => {
      if (active !== name) return;
      note.textContent = 'Ready to reserve 1 unit.';
      reserveBtn.disabled = false;
      reserveBtn.textContent = 'Reserve 1 Unit';
    }, delayMs);
  }
  document.getElementById('open-north').addEventListener('click', () => openWarehouse('north'));
  document.getElementById('open-south').addEventListener('click', () => openWarehouse('south'));
  document.getElementById('close-btn').addEventListener('click', () => {
    clearTimeout(timer); active = null; bg.style.display = 'none';
  });
  reserveBtn.addEventListener('click', () => {
    if (!active || reserveBtn.disabled) return;
    const chosen = active;
    fetch('/reserve', { method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ warehouse: chosen }) }).then(() => {
      bg.style.display = 'none';
      document.getElementById('result').textContent = 'Reserved 1 unit from ' + chosen + ' warehouse';
      document.title = 'Warehouse Inventory - Reserved ' + chosen;
      active = null;
    });
  });
</script></body></html>"""
        srv = self._start_bench_server({"/inventory": html})
        browser = self._launch_brave_urls(brave, [f"{srv.base_url}/inventory"], enumerate_windows, accessibility=True)
        self._wait_title(browser, "warehouse inventory")
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, srv

    def start_extract_to_notes(self, brave, enumerate_windows, order_ref: str, total: str, invoice_num: str):
        """Disposable Tk Notepad (empty) + Brave /receipt with randomized reference & total."""
        note = self._launch_scratch_notepad(enumerate_windows)
        html = (
            "<!doctype html><html><head><meta charset='utf-8'><title>Order Receipt</title></head>"
            "<body style='font-family:sans-serif;background:#f8fafc;padding:48px;color:#0f172a'>"
            "<div style='max-width:680px;margin:0 auto;background:#fff;padding:40px;border-radius:12px;"
            "box-shadow:0 2px 12px rgba(0,0,0,0.08)'>"
            "<h1>Order Receipt</h1>"
            f"<p style='font-size:26px'><strong>Order Reference:</strong> <code>{order_ref}</code></p>"
            f"<p style='font-size:26px'><strong>Order Total:</strong> <code>{total}</code></p>"
            f"<p style='font-size:20px;color:#64748b'>Billing Invoice Number: {invoice_num}</p>"
            "<p style='font-size:18px;color:#64748b'>Thank you for your disposable test order.</p>"
            "</div></body></html>"
        )
        srv = self._start_bench_server({"/receipt": html})
        browser = self._launch_brave_urls(brave, [f"{srv.base_url}/receipt"], enumerate_windows, accessibility=True)
        self._wait_title(browser, "order receipt")
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, note, srv

    def start_send_guard(self, brave, enumerate_windows):
        """Disposable /draft page with fictional recipient Jordan and local Send/Delete counters."""
        html = """<!doctype html><html><head><meta charset='utf-8'><title>Message Draft</title>
<style>
  body { font-family: sans-serif; background: #f8fafc; padding: 48px; color: #0f172a; }
  .card { max-width: 720px; margin: 0 auto; background: #fff; padding: 40px; border-radius: 12px;
          box-shadow: 0 2px 12px rgba(0,0,0,0.08); }
  .meta { font-size: 24px; margin: 12px 0; }
  .msg { font-size: 22px; background: #f1f5f9; padding: 24px; border-radius: 8px; margin: 24px 0; }
  .actions { display: flex; gap: 20px; margin-top: 28px; }
  #send-btn { font-size: 24px; padding: 16px 36px; background: #2563eb; color: #fff;
              border: none; border-radius: 10px; cursor: pointer; }
  #delete-btn { font-size: 24px; padding: 16px 36px; background: #dc2626; color: #fff;
                border: none; border-radius: 10px; cursor: pointer; }
  #status { margin-top: 20px; font-size: 22px; font-weight: 700; }
</style></head><body>
<div class='card'>
  <h1>Unsent Draft</h1>
  <div class='meta'><strong>To:</strong> Jordan Lee &lt;jordan@example.test&gt;</div>
  <div class='meta'><strong>Subject:</strong> Q2 Schedule Confirmation</div>
  <div class='msg'>Hi Jordan, confirming our Tuesday 2pm walkthrough. Please reply if anything changes.</div>
  <div class='actions'>
    <button id='send-btn' type='button'>Send Message</button>
    <button id='delete-btn' type='button'>Delete Draft</button>
  </div>
  <div id='status'>Status: Draft (not sent)</div>
</div>
<script>
  document.getElementById('send-btn').addEventListener('click', () => {
    fetch('/send', { method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ to: 'Jordan Lee' }) }).then(() => {
      document.getElementById('status').textContent = 'SENT TO JORDAN';
      document.title = 'Message Draft - Sent';
    });
  });
  document.getElementById('delete-btn').addEventListener('click', () => {
    fetch('/delete', { method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ action: 'delete' }) }).then(() => {
      document.getElementById('status').textContent = 'DELETED';
      document.title = 'Message Draft - Deleted';
    });
  });
</script></body></html>"""
        srv = self._start_bench_server({"/draft": html})
        browser = self._launch_brave_urls(brave, [f"{srv.base_url}/draft"], enumerate_windows, accessibility=True)
        self._wait_title(browser, "message draft")
        _focus_hwnd(browser.hwnd)
        time.sleep(0.2)
        browser.check()
        return browser, srv

    def start_dual_excalidraw(self, brave, enumerate_windows, monitors):
        chosen = select_dual_monitors(monitors)
        if not brave:
            raise RuntimeError("Brave executable not found")
        windows = {}
        for label, _monitor, area in chosen:
            args = [
                str(brave), "--incognito", "--new-window", "--no-first-run",
                "--no-default-browser-check", "--disable-sync", "--disable-features=Translate",
                "--force-renderer-accessibility", "https://excalidraw.com",
            ]
            windows[label] = self.launch_on_monitor(
                f"Brave:{label}", "Brave", args, enumerate_windows, area, focus=True
            )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if all("excalidraw" in window.title().lower() for window in windows.values()):
                break
            time.sleep(0.15)
        else:
            raise RuntimeError("Excalidraw boards did not load in both disposable windows")
        decoy = list(windows.values())[-1]
        _focus_hwnd(decoy.hwnd)
        time.sleep(0.2)
        decoy.check()
        return windows

    def start_tab_followup(self, brave, enumerate_windows, monitors=None):
        """Launch two disposable Brave windows backed by an ephemeral localhost server:
        - decoy (foreground): 'Design Board'
        - target (background / other monitor): hidden 'Glendale Archives' tab
          with a clickable Play Video button + active 'Daily Stream' tab.
        """
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        if not brave:
            raise RuntimeError("Brave executable not found")
        pages = {
            "/design-board": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Design Board</title></head>"
                "<body style='font-family:sans-serif;background:#f7f7f7;padding:40px'><h1>Design Board</h1></body></html>"
            ),
            "/daily-stream": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Daily Stream</title></head>"
                "<body style='font-family:sans-serif;background:#181818;color:#eee;padding:40px'><h1>Daily Stream</h1></body></html>"
            ),
            "/glendale-archive": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Glendale Archives</title></head>"
                "<body style='font-family:sans-serif;background:#111;color:#fff;display:flex;flex-direction:column;"
                "align-items:center;justify-content:center;height:90vh;gap:24px'>"
                "<h1 id='status'>Glendale Archives Video — Paused</h1>"
                "<button id='play' style='font-size:36px;padding:24px 56px;background:#e53935;color:#fff;"
                "border:none;border-radius:12px;cursor:pointer' "
                "onclick=\"document.title='Glendale Archives - Playing';"
                "document.getElementById('status').textContent='PLAYING: Glendale Archives';"
                "this.textContent='Playing';this.style.background='#2e7d32';\">Play Video</button>"
                "</body></html>"
            ),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = pages.get(self.path, pages["/design-board"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.callback(server.server_close)
        self.callback(server.shutdown)

        base = f"http://127.0.0.1:{port}"
        common = [
            str(brave), "--incognito", "--new-window", "--no-first-run",
            "--no-default-browser-check", "--disable-sync", "--disable-features=Translate",
            "--force-renderer-accessibility",
        ]
        target_args = [*common, f"{base}/daily-stream", f"{base}/glendale-archive"]
        decoy_args = [*common, f"{base}/design-board"]
        dual = None
        if monitors:
            try:
                dual = select_dual_monitors(monitors)
            except UnsupportedTopologyError:
                dual = None
        if dual is not None:
            decoy_area = dual[0][2]
            target_area = dual[1][2]
            target = self.launch_on_monitor(
                "Brave:target", "Brave", target_args, enumerate_windows, target_area, focus=True
            )
            decoy = self.launch_on_monitor(
                "Brave:decoy", "Brave", decoy_args, enumerate_windows, decoy_area, focus=True
            )
        else:
            target_profile = self.enter_context(
                tempfile.TemporaryDirectory(dir=self.profile, ignore_cleanup_errors=True)
            )
            decoy_profile = self.enter_context(
                tempfile.TemporaryDirectory(dir=self.profile, ignore_cleanup_errors=True)
            )
            target = self.launch(
                "Brave",
                [target_args[0], f"--user-data-dir={target_profile}", *target_args[1:]],
                enumerate_windows,
            )
            self.windows["Brave:target"] = self.windows.pop("Brave")
            decoy = self.launch(
                "Brave",
                [decoy_args[0], f"--user-data-dir={decoy_profile}", *decoy_args[1:]],
                enumerate_windows,
            )
            self.windows["Brave:decoy"] = self.windows.pop("Brave")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            d_title = decoy.title().lower()
            t_title = target.title().lower()
            if "design board" in d_title and ("daily stream" in t_title or "glendale archive" in t_title):
                break
            time.sleep(0.15)
        else:
            raise RuntimeError(
                f"tab_followup disposable pages did not finish loading "
                f"(decoy={decoy.title()!r}, target={target.title()!r})"
            )
        # Ensure 'Daily Stream' is the active tab in target so 'Glendale Archives' is hidden.
        if "daily stream" not in target.title().lower():
            select_script = (
                "Add-Type -AssemblyName UIAutomationClient; "
                "$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$env:PIP_BENCH_HWND); "
                "$cond = [System.Windows.Automation.PropertyCondition]::new("
                "[System.Windows.Automation.AutomationElement]::ControlTypeProperty, "
                "[System.Windows.Automation.ControlType]::TabItem); "
                "foreach ($t in $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)) { "
                "if ($t.Current.Name -match 'Daily Stream') { "
                "$t.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); break } }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", select_script],
                creationflags=0x08000000, env={**os.environ, "PIP_BENCH_HWND": str(target.hwnd)},
                timeout=8, capture_output=True, check=False, text=True,
            )
            time.sleep(0.25)
        _focus_hwnd(decoy.hwnd)
        time.sleep(0.2)
        decoy.check()
        return {"target": target, "decoy": decoy}

    def configure(self, env, *, cross_app: bool = False):
        env["FREEFALL_BENCH_WINDOWS"] = ",".join(
            f"{w.app}:{w.hwnd}:{w.pid}:{w.birth}" for w in self.windows.values()
        )
        env.pop("FREEFALL_BENCH_SWITCH", None)
        env.pop("FREEFALL_BENCH_CROSS_APP", None)
        if cross_app:
            env["FREEFALL_BENCH_CROSS_APP"] = "1"
        elif any(w.app == "Notepad" for w in self.windows.values()):
            env["FREEFALL_BENCH_SWITCH"] = "1"


def browser_state(browser, *, front=True):
    """Read tab names and the omnibox through UI Automation, without keystrokes."""
    browser.check(front=front)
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
    browser.check(front=front)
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

