//! Process identity (OpenProcess plus GetProcessTimes) and the top-level
//! window list (EnumWindows, visible, not cloaked). The decisions are in
//! [`crate::winlist`]; this only reads the raw values.

use std::cell::RefCell;
use std::ffi::c_void;
use std::sync::RwLock;
use std::time::{Duration, Instant};

use freefall_client_core::privacy::{ProcessProbe, TargetBinding, WindowInfo};
use windows::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, HWND, LPARAM, RECT, WAIT_TIMEOUT};
use windows::Win32::Graphics::Dwm::{DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
use windows::Win32::System::Threading::{
    GetProcessTimes, OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
    QueryFullProcessImageNameW, WaitForSingleObject,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, EnumWindows, GA_ROOT, GW_OWNER, GWL_EXSTYLE, GetAncestor, GetClassNameW, GetForegroundWindow,
    GetWindow, GetWindowDisplayAffinity, GetWindowLongPtrW, GetWindowRect, GetWindowTextW, GetWindowThreadProcessId,
    IsIconic, IsWindowVisible, WS_EX_APPWINDOW, WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT,
};
use windows::core::{BOOL, PWSTR};

use crate::winlist::{self, RawWindow};

struct Process(HANDLE);

impl Drop for Process {
    fn drop(&mut self) {
        // SAFETY: the handle came from OpenProcess and is closed once.
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

fn open(pid: u32) -> Option<Process> {
    if pid == 0 {
        return None;
    }
    // SAFETY: query access plus SYNCHRONIZE (to tell a live process from an
    // exited one); the handle is owned by Process.
    unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, false, pid) }
        .ok()
        .map(Process)
}

/// The creation time of a running process (FILETIME ticks), None when the
/// pid is gone, has exited, or cannot be opened.
pub fn start_time(pid: u32) -> Option<u64> {
    let p = open(pid)?;
    // A process object outlives its process while anyone holds a handle.
    // Signalled means exited. (GetProcessTimes' exit time is undefined while
    // the process runs, so it cannot answer this.)
    // SAFETY: a zero timeout wait on a handle we own.
    if unsafe { WaitForSingleObject(p.0, 0) } != WAIT_TIMEOUT {
        return None;
    }
    let (mut created, mut exited, mut kernel, mut user) = (
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
    );
    // SAFETY: four valid out pointers for the duration of the call.
    unsafe { GetProcessTimes(p.0, &mut created, &mut exited, &mut kernel, &mut user) }.ok()?;
    let t = winlist::filetime(created.dwLowDateTime, created.dwHighDateTime);
    (t != 0).then_some(t)
}

/// [`start_time`] remembered per pid for one read (a tree has thousands of
/// nodes from a handful of processes).
pub fn memo_start_time() -> impl Fn(u32) -> Option<u64> {
    let seen = std::cell::RefCell::new(std::collections::HashMap::new());
    move |pid| *seen.borrow_mut().entry(pid).or_insert_with(|| start_time(pid))
}

/// Full image path of a process (for `--private NAME`).
pub fn image_path(pid: u32) -> Option<String> {
    let p = open(pid)?;
    let mut buf = vec![0u16; 1024];
    let mut len = buf.len() as u32;
    // SAFETY: buf holds len u16s; len is updated to the written length.
    unsafe { QueryFullProcessImageNameW(p.0, PROCESS_NAME_WIN32, PWSTR(buf.as_mut_ptr()), &mut len) }.ok()?;
    Some(String::from_utf16_lossy(&buf[..len as usize]))
}

pub fn hwnd(raw: isize) -> HWND {
    HWND(raw as *mut c_void)
}

pub fn pid_of(h: HWND) -> u32 {
    let mut pid = 0u32;
    // SAFETY: valid out pointer; an invalid hwnd yields pid 0.
    unsafe { GetWindowThreadProcessId(h, Some(&mut pid)) };
    pid
}

unsafe extern "system" fn collect(h: HWND, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<HWND> passed to EnumWindows or
    // EnumChildWindows below, alive for the call.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
    out.push(h);
    BOOL(1)
}

/// Short-lived cache for discovery only. Privacy and input use fresh reads.
const RAW_WINDOWS_CACHE_TTL: Duration = Duration::from_millis(30);

thread_local! {
    static RAW_WINDOWS_CACHE: RefCell<Option<(Instant, Vec<RawWindow>)>> = const { RefCell::new(None) };
    // Session planning and frame_sent run on the same thread. Preserve the
    // exact scoped top-level geometry, in z-order, until that frame is sent.
    static PLANNED_WINDOWS: RefCell<Vec<RawWindow>> = const { RefCell::new(Vec::new()) };
}

/// Every top-level window, topmost first.
pub fn raw_windows() -> Vec<RawWindow> {
    let now = Instant::now();
    if let Some(cached) = RAW_WINDOWS_CACHE.with(|cell| {
        cell.borrow()
            .as_ref()
            .filter(|(at, _)| now.saturating_duration_since(*at) < RAW_WINDOWS_CACHE_TTL)
            .map(|(_, list)| list.clone())
    }) {
        return cached;
    }
    let list = fresh_raw_windows().unwrap_or_default();
    RAW_WINDOWS_CACHE.with(|cell| {
        *cell.borrow_mut() = Some((now, list.clone()));
    });
    list
}

/// Privacy checks must distinguish a failed enumeration from an empty desktop.
pub fn fresh_raw_windows() -> Result<Vec<RawWindow>, String> {
    let mut hwnds: Vec<HWND> = Vec::new();
    // SAFETY: the callback only pushes into `hwnds`, which outlives the call.
    unsafe { EnumWindows(Some(collect), LPARAM(&mut hwnds as *mut Vec<HWND> as isize)) }
        .map_err(|e| format!("EnumWindows: {e}"))?;
    Ok(hwnds.into_iter().map(raw_window).collect())
}

pub fn class_name(h: HWND) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: buf is a valid out buffer; a stale handle yields 0 characters.
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

/// A window's title (only read to list the windows `--private NAME`
/// considered when none matched).
pub fn title(raw: isize) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: buf is a valid out buffer; a stale handle yields 0 characters.
    let n = unsafe { GetWindowTextW(hwnd(raw), &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

/// A Store app frame's child windows as (class, pid, hwnd); empty for any
/// other window (only the frame is ever re-attributed, see winlist::owner).
fn hosted(h: HWND, class: &str) -> Vec<(String, u32, isize)> {
    if class != winlist::FRAME_HOST_CLASS {
        return Vec::new();
    }
    let mut children: Vec<HWND> = Vec::new();
    // SAFETY: the callback only pushes into `children`, which outlives the call.
    let _ = unsafe { EnumChildWindows(Some(h), Some(collect), LPARAM(&mut children as *mut Vec<HWND> as isize)) };
    children
        .into_iter()
        .map(|c| (class_name(c), pid_of(c), c.0 as isize))
        .collect()
}

/// The app process a top-level window belongs to, and the window UI
/// Automation starts from (a Store app's CoreWindow, else the window).
pub fn owner_of(h: HWND) -> (u32, isize) {
    let class = class_name(h);
    let pid = pid_of(h);
    let raw = RawWindow {
        hwnd: h.0 as isize,
        pid,
        hosted: hosted(h, &class),
        frame_host: frame_host(pid, &class),
        class,
        ..Default::default()
    };
    winlist::owner(&raw)
}

/// The window's process is ApplicationFrameHost.exe; only asked for windows
/// of the Store frame class (an image path read per frame, not per window).
fn frame_host(pid: u32, class: &str) -> bool {
    class == winlist::FRAME_HOST_CLASS && image_path(pid).is_some_and(|p| winlist::is_frame_host_image(&p))
}

pub(crate) fn raw_window(h: HWND) -> RawWindow {
    // SAFETY: read-only queries on a window handle; a stale handle fails harmlessly.
    unsafe {
        // Fast-path: ~85% of EnumWindows HWNDs are invisible. Checking visibility
        // first avoids two DWM IPC calls, class/exstyle/affinity queries, and
        // Store-frame child enumeration on every hidden window.
        if !IsWindowVisible(h).as_bool() {
            return RawWindow {
                hwnd: h.0 as isize,
                pid: pid_of(h),
                visible: false,
                ..Default::default()
            };
        }
        let mut cloaked = 0u32;
        let cloaked =
            DwmGetWindowAttribute(h, DWMWA_CLOAKED, &mut cloaked as *mut u32 as *mut c_void, 4).is_ok() && cloaked != 0;
        let mut r = RECT::default();
        if DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut r as *mut RECT as *mut c_void,
            size_of::<RECT>() as u32,
        )
        .is_err()
        {
            let _ = GetWindowRect(h, &mut r);
        }
        let ex = GetWindowLongPtrW(h, GWL_EXSTYLE) as u32;
        let class = class_name(h);
        let pid = pid_of(h);
        RawWindow {
            hwnd: h.0 as isize,
            pid,
            hosted: hosted(h, &class),
            frame_host: frame_host(pid, &class),
            class,
            visible: true,
            cloaked,
            iconic: IsIconic(h).as_bool(),
            tool: ex & WS_EX_TOOLWINDOW.0 != 0 && ex & WS_EX_APPWINDOW.0 == 0,
            bounds: [r.left, r.top, r.right, r.bottom],
            see_through: ex & (WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0) != 0,
            excluded_from_capture: {
                let mut affinity = 0u32;
                // An unreadable affinity counts as excluded: it never covers a vault.
                GetWindowDisplayAffinity(h, &mut affinity).is_err() || affinity != 0
            },
        }
    }
}

/// The session binds a single top-level HWND. Keep process identity and
/// window together so readers never see a partially updated filter.
#[derive(Clone, Copy)]
pub(crate) struct BoundWindow {
    pub target: TargetBinding,
    pub hwnd: isize,
    thread: u32,
    pub display: [f64; 4],
}

static BOUND_WINDOW: RwLock<Option<BoundWindow>> = RwLock::new(None);

pub(crate) fn bound_window() -> Option<BoundWindow> {
    *BOUND_WINDOW.read().unwrap()
}

pub fn clear_bound_window() {
    *BOUND_WINDOW.write().unwrap() = None;
    RAW_WINDOWS_CACHE.with(|cell| *cell.borrow_mut() = None);
    PLANNED_WINDOWS.with(|cell| cell.borrow_mut().clear());
}

pub(crate) fn owner_hwnd(raw: isize) -> isize {
    // SAFETY: read-only query on a top-level window.
    unsafe { GetWindow(hwnd(raw), GW_OWNER) }.map_or(0, |h| h.0 as isize)
}

// Opt-in local benchmark. A private Brave profile and a scratch editor
// supply exact window/process identities. Never resolve a name globally.
pub(super) fn bench_window(app: &str) -> Result<Option<(HWND, TargetBinding)>, String> {
    let Some(spec) = std::env::var_os("FREEFALL_BENCH_WINDOWS") else {
        return Ok(None);
    };
    let spec = spec.to_string_lossy();
    let exact = std::env::var("PIP_WINDOW_HINT").ok();
    // SAFETY: read-only foreground query.
    let front = unsafe { GetForegroundWindow() }.0 as isize;
    let (hwnd, target) = bench_choice(&spec, app, exact.as_deref(), front)
        .ok_or("benchmark: ambiguous or outside disposable windows")?;
    let h = HWND(hwnd as *mut _);
    if pid_of(h) != target.pid || start_time(target.pid) != Some(target.start_time) {
        return Err("benchmark: window identity changed".into());
    }
    Ok(Some((h, target)))
}

/// Pin the registered root for this command, even when a menu is in front.
/// Cross-app commands may select another registered root between commands.
pub(super) fn bench_foreground_window(receipt: Option<isize>) -> Result<Option<(isize, TargetBinding)>, String> {
    let Some(spec) = std::env::var_os("FREEFALL_BENCH_WINDOWS") else {
        return Ok(None);
    };
    if std::env::var_os("FREEFALL_BENCH_SWITCH").is_some() {
        return Err("benchmark: input outside disposable browser".into());
    }
    let cross_app = std::env::var_os("FREEFALL_BENCH_CROSS_APP").is_some();
    let hint = std::env::var("PIP_WINDOW_HINT").ok();
    // SAFETY: read-only query for direct callers without a receipt.
    let front = receipt.unwrap_or_else(|| unsafe { GetForegroundWindow() }.0 as isize);
    let (root, target) =
        bench_foreground_choice(&spec.to_string_lossy(), front, cross_app, hint.as_deref(), &owner_hwnd)
            .ok_or("benchmark: foreground outside disposable windows")?;
    if !bench_contains(root, target, hwnd(front)) {
        return Err("benchmark: window identity changed".into());
    }
    Ok(Some((root, target)))
}

fn bench_foreground_choice(
    spec: &str,
    mut front: isize,
    cross_app: bool,
    hint: Option<&str>,
    owner: &dyn Fn(isize) -> isize,
) -> Option<(isize, TargetBinding)> {
    // Stop at the nearest registered window. A sibling with the same PID
    // cannot stand in for an explicitly selected browser window.
    for _ in 0..32 {
        if front == 0 {
            return None;
        }
        for entry in spec.split(',') {
            let (_, identity) = entry.split_once(':')?;
            let (raw, pid, start_time) = crate::preview::parse_hwnd_hint(&format!("hwnd:{identity}"))?;
            if raw == front {
                let selected = (raw, TargetBinding { pid, start_time });
                if !cross_app && bench_choice(spec, "Brave", hint, front)? != selected {
                    return None;
                }
                return Some(selected);
            }
        }
        front = owner(front);
    }
    None
}

/// GA_ROOT follows child links only. A Chromium select popup has its own
/// root, so follow GW_OWNER as well, checking the live process at each hop.
pub(super) fn bench_contains(root: isize, target: TargetBinding, h: HWND) -> bool {
    bench_member(
        root,
        target,
        h.0 as isize,
        root_of(h).0 as isize,
        &|raw| pid_of(hwnd(raw)),
        &start_time,
        &owner_hwnd,
    )
}

fn bench_member(
    root: isize,
    target: TargetBinding,
    raw: isize,
    top: isize,
    pid: &dyn Fn(isize) -> u32,
    birth: &dyn Fn(u32) -> Option<u64>,
    owner: &dyn Fn(isize) -> isize,
) -> bool {
    raw != 0
        && pid(raw) == target.pid
        && pid(root) == target.pid
        && birth(target.pid) == Some(target.start_time)
        && winlist::belongs_to(top, root, &|w| if pid(w) == target.pid { owner(w) } else { 0 })
}

fn bench_choice(spec: &str, app: &str, hint: Option<&str>, front: isize) -> Option<(isize, TargetBinding)> {
    let mut entries = Vec::new();
    for entry in spec.split(',') {
        let (name, identity) = entry.split_once(':')?;
        if name.eq_ignore_ascii_case(app) {
            entries.push(crate::preview::parse_hwnd_hint(&format!("hwnd:{identity}"))?);
        }
    }
    let (raw, pid, start_time) = if let Some(hint) = hint.filter(|s| s.starts_with("hwnd:")) {
        let wanted = crate::preview::parse_hwnd_hint(hint)?;
        entries.into_iter().find(|e| *e == wanted)?
    } else if entries.len() == 1 {
        entries[0]
    } else {
        entries.into_iter().find(|e| e.0 == front)?
    };
    Some((raw, TargetBinding { pid, start_time }))
}

#[test]
fn multi_brave_bench_allowlist_entries() {
    let spec = "Brave:11:2:3,Brave:22:2:3";
    assert_eq!(bench_choice(spec, "Brave", None, 22).unwrap().0, 22);
    assert_eq!(bench_choice(spec, "Brave", Some("hwnd:11:2:3"), 22).unwrap().0, 11);
    assert!(bench_choice(spec, "Brave", Some("hwnd:22:2:4"), 22).is_none());
    assert!(bench_choice(spec, "Brave", None, 0).is_none());
}

#[test]
fn bench_foreground_choice_matches_any_registered_disposable_hwnd_only() {
    let spec = "Brave:11:2:3,Notepad:44:5:6";
    let choose = |front| bench_foreground_choice(spec, front, true, None, &|_| 0);
    assert_eq!(choose(11).unwrap().1.pid, 2);
    assert_eq!(choose(44).unwrap().1.pid, 5);
    assert!(choose(99).is_none());
    assert!(choose(0).is_none());
    assert!(bench_foreground_choice(spec, 99, true, None, &|w| w).is_none());
    assert!(bench_foreground_choice(spec, 44, false, None, &|_| 0).is_none());
}

#[test]
fn bench_select_popup_requires_live_owner_chain_to_selected_browser() {
    let spec = "Brave:11:2:3,Brave:22:2:3";
    // Chrome_WidgetWin_1 popup 12, nested popup 13 and unrelated sibling 22.
    let owner = |w| match w {
        12 => 11,
        13 => 12,
        _ => 0,
    };
    let choose = |front| bench_foreground_choice(spec, front, false, Some("hwnd:11:2:3"), &owner);
    let (root, target) = choose(12).unwrap();
    assert_eq!(root, 11);
    assert!(choose(22).is_none());
    assert!(choose(33).is_none());
    let member = |h, top, foreign, birth| {
        bench_member(
            root,
            target,
            h,
            top,
            &|w| if w == foreign { 7 } else { 2 },
            &|_| birth,
            &owner,
        )
    };
    assert!(member(12, 12, 0, Some(3)));
    assert!(member(14, 13, 0, Some(3)));
    assert!(member(11, 11, 0, Some(3))); // Focus may stay on the browser.
    for foreign in [11, 12, 13, 14] {
        assert!(!member(14, 13, foreign, Some(3)));
    }
    assert!(!member(12, 12, 0, Some(4)));
    assert!(!member(12, 12, 0, None));
    assert!(!member(22, 22, 0, Some(3)));
    assert!(!member(33, 33, 0, Some(3)));
}

#[test]
fn cross_app_click_and_type_use_registered_editor_and_its_children() {
    use crate::{keys, winlist::ThreadFocus};
    use freefall_client_core::{lines::Button, plan::PlannedEvent};

    let spec = "Brave:11:2:3,Notepad:44:5:6";
    let owner = |w| if w == 46 { 44 } else { 0 };
    let (root, target) = bench_foreground_choice(spec, 44, true, None, &owner).unwrap();
    assert_eq!(
        bench_foreground_choice(spec, 46, true, None, &owner),
        Some((root, target))
    );
    let owns = |h| {
        // TkChild 45 belongs to TkTopLevel 44. Window 47 is an unregistered
        // sibling in the same process, and 46 is an owned popup.
        let top = if h == 45 { 44 } else { h };
        bench_member(
            root,
            target,
            h,
            top,
            &|w| if w == 11 { 2 } else { 5 },
            &|_| Some(6),
            &owner,
        )
    };
    let click = [
        PlannedEvent::MouseMove { x: 513.0, y: 289.0 },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
    ];
    let typing = [PlannedEvent::Unicode {
        text: "NX-1024 - $90.78".into(),
    }];
    let cursor = (1500.0, 900.0);
    let hit = |x, y| (x, y) == (513.0, 289.0) && owns(45);
    assert!(keys::require_on_target(&click, cursor, &hit, owns(44)).is_ok());
    assert!(keys::require_on_target(&typing, cursor, &hit, owns(44)).is_ok());
    let focus = |h| ThreadFocus {
        focus: (h, owns(h)),
        caret: (45, owns(45)),
        active: (44, owns(44)),
    };
    assert!(focus(45).checked().is_ok());
    assert!(focus(46).checked().is_ok());
    for other in [11, 47] {
        assert!(focus(other).checked().is_err());
        assert!(keys::require_on_target(&click, cursor, &|_, _| owns(other), true).is_err());
        assert!(keys::require_on_target(&typing, cursor, &hit, owns(other)).is_err());
    }
}

#[cfg(test)]
fn bench_identity(spec: &str, app: &str) -> Option<(isize, TargetBinding)> {
    bench_choice(spec, app, None, 0)
}

pub(super) fn inventory_identity(w: &RawWindow) -> Option<(String, String)> {
    let (pid, _) = winlist::owner(w);
    let birth = start_time(pid)?;
    let path = image_path(pid)?;
    let app = std::path::Path::new(&path).file_stem()?.to_string_lossy().into_owned();
    let mut current = 0;
    // SAFETY: read-only query, recheck the enumerated root before publishing its identity.
    let thread = unsafe { GetWindowThreadProcessId(hwnd(w.hwnd), Some(&mut current)) };
    if thread == 0 || current != w.pid { return None; }
    Some((format!("hwnd:{}:{pid}:{birth}", w.hwnd), app))
}

#[test]
fn bench_identity_requires_exact_name_and_process_birth() {
    let spec = "Brave:23:456:789,Notepad:11:222:333";
    assert_eq!(bench_identity(spec, "brave").unwrap().0, 23);
    assert_eq!(bench_identity(spec, "Notepad").unwrap().1.start_time, 333);
    assert!(bench_identity(spec, "Note").is_none());
    assert!(bench_identity("Brave:1:2", "Brave").is_none());
    assert!(bench_identity(spec, "https://example.com").is_none());
}

pub(crate) fn root_of(h: HWND) -> HWND {
    // SAFETY: GA_ROOT walks parents only, returning null on failure.
    unsafe { GetAncestor(h, GA_ROOT) }
}

pub(crate) fn bind_private(app: &str, needle: Option<&str>, displays: &[[f64; 4]]) -> Result<TargetBinding, String> {
    let raws = fresh_raw_windows()?;
    // SAFETY: read-only foreground query. Only a foreground window of the
    // requested app can break a tie, including an owned menu or dialog.
    let front = unsafe { GetForegroundWindow() }.0 as isize;
    let foreground = raws
        .iter()
        .find(|w| w.hwnd == front && w.on_screen())
        .filter(|w| image_path(winlist::owner(w).0).is_some_and(|p| winlist::exe_matches(&p, app)))
        .map_or(0, |w| w.hwnd);
    let hint = std::env::var("PIP_WINDOW_HINT").ok().filter(|_| needle.is_none());
    // ':' cannot occur in a normalized title hint. Older title-only clients
    // therefore reject a tab or hwnd request rather than choosing the foreground.
    let tab = hint.as_deref().and_then(|s| s.strip_prefix("tab:"));
    let exact_hwnd = hint.as_deref().and_then(|s| {
        s.starts_with("hwnd:").then_some(s)
    });
    let request = winlist::WindowRequest {
        app,
        title: needle,
        spoken_hint: hint.as_deref(),
        displays,
        foreground,
    };
    let bound = if let Some(spec) = exact_hwnd {
        bind_exact_hwnd(&request, &raws, spec)?
    } else if let Some(key) = tab {
        bind_browser_tab(&request, &raws, key)?
    } else {
        let (target, raw) = request.resolve(&raws, &memo_start_time(), &image_path, &title, &owner_hwnd)?;
        let rect = raws.iter().find(|w| w.hwnd == raw).ok_or("stale_target")?.rect();
        binding(target, raw, rect, displays)?
    };
    let raw = bound.hwnd;
    let live = bound.live().ok_or("stale_target")?;
    if winlist::display_for_window(live.rect(), displays) != Some(bound.display)
        || (exact_hwnd.is_some() && live.excluded_from_capture)
        || (tab.is_none()
            && exact_hwnd.is_none()
            && hint.as_ref().is_some_and(|s| !winlist::matches_spoken_hint(&title(raw), s)))
        || needle.is_some_and(|s| !title(raw).to_ascii_lowercase().contains(&s.trim().to_ascii_lowercase()))
    {
        return Err("stale_target".into());
    }
    *BOUND_WINDOW.write().unwrap() = Some(bound);
    Ok(bound.target)
}

fn bind_exact_hwnd(request: &winlist::WindowRequest<'_>, raws: &[RawWindow], spec: &str) -> Result<BoundWindow, String> {
    let (wanted_hwnd, wanted_pid, wanted_start) =
        crate::preview::parse_hwnd_hint(spec).ok_or("stale_target")?;
    let w = raws.iter().find(|w| w.hwnd == wanted_hwnd).ok_or("stale_target")?;
    if w.excluded_from_capture {
        return Err("stale_target".into());
    }
    let start = memo_start_time();
    let target = request
        .eligible(w, &start, &image_path, &owner_hwnd)
        .ok_or("stale_target")?;
    if target.pid != wanted_pid || target.start_time != wanted_start {
        return Err("stale_target".into());
    }
    binding(target, w.hwnd, w.rect(), request.displays)
}

fn binding(target: TargetBinding, raw: isize, rect: [f64; 4], displays: &[[f64; 4]]) -> Result<BoundWindow, String> {
    // SAFETY: stale handles return zero.
    let thread = unsafe { GetWindowThreadProcessId(hwnd(raw), None) };
    Ok(BoundWindow {
        target,
        hwnd: raw,
        thread,
        display: winlist::display_for_window(rect, displays).ok_or("stale_target")?,
    })
}

fn bind_browser_tab(request: &winlist::WindowRequest<'_>, raws: &[RawWindow], key: &str) -> Result<BoundWindow, String> {
    let browsers = ["brave", "chrome", "msedge", "firefox", "opera", "vivaldi"];
    if !browsers.iter().any(|app| winlist::exe_matches(request.app, app))
        || key.chars().count() < 2
        || !key.chars().all(char::is_alphanumeric)
    {
        return Err("no matching spoken window or browser tab".into());
    }
    let start = memo_start_time();
    let mut roots = Vec::new();
    for w in raws {
        if let Some(target) = request.eligible(w, &start, &image_path, &owner_hwnd) {
            roots.push(binding(target, w.hwnd, w.rect(), request.displays)?);
        }
    }
    let handles: Vec<_> = roots.iter().map(|b| b.hwnd).collect();
    let selected = super::browser_tabs::select_unique(&handles, key, |h| {
        roots.iter().any(|b| {
            b.hwnd == h
                && b.live().is_some_and(|w| {
                    owner_hwnd(h) == 0
                        && !w.tool
                        && winlist::display_for_window(w.rect(), request.displays) == Some(b.display)
                })
        })
    })?;
    roots.into_iter().find(|b| b.hwnd == selected).ok_or_else(|| "stale_target".into())
}

impl BoundWindow {
    fn live(self) -> Option<RawWindow> {
        let h = hwnd(self.hwnd);
        let raw = raw_window(h);
        // SAFETY: a stale handle has thread id zero.
        (self.thread != 0
            && unsafe { GetWindowThreadProcessId(h, None) } == self.thread
            && raw.on_screen()
            && winlist::overlaps(raw.rect(), self.display)
            && winlist::owner(&raw).0 == self.target.pid
            && start_time(self.target.pid) == Some(self.target.start_time))
        .then_some(raw)
    }

    fn contains(self, h: HWND) -> bool {
        // SAFETY: GA_ROOT walks parents only; GW_OWNER then walks popups.
        let top = root_of(h);
        if top.0 as isize == self.hwnd {
            return true;
        }
        if !winlist::belongs_to(top.0 as isize, self.hwnd, &owner_hwnd) {
            return false;
        }
        let popup = raw_window(top);
        popup.on_screen()
            && winlist::owner(&popup).0 == self.target.pid
            && winlist::overlaps(popup.rect(), self.display)
    }
}

/// Children and nested owned popups must still belong to the live binding.
/// Callers also verify the individual window's process (including Store hosts).
pub fn matches_bound_window(h: HWND) -> bool {
    bound_window().is_none_or(|b| b.contains(h) && b.live().is_some())
}

/// Current bounds of a visible, in-scope top-level window.
pub(crate) fn target_rect(h: HWND, target: TargetBinding) -> Option<[i32; 4]> {
    let raw = raw_window(h);
    (raw.on_screen()
        && winlist::owner(&raw).0 == target.pid
        && start_time(target.pid) == Some(target.start_time)
        && matches_bound_window(h))
    .then_some(raw.bounds)
}

fn scoped_windows(raws: &[RawWindow]) -> Vec<(isize, WindowInfo)> {
    let start = memo_start_time();
    let Some(bound) = bound_window() else {
        return winlist::window_infos(raws, &start);
    };
    if bound.live().is_none() {
        return Vec::new();
    }
    let windows = winlist::window_infos(raws, &|pid| {
        (pid == bound.target.pid).then_some(bound.target.start_time)
    });
    winlist::scoped_windows(windows, bound.target, bound.hwnd, bound.display, &owner_hwnd)
}

/// Live enumeration in z-order for private composition, UIA and input.
pub(crate) fn fresh_windows() -> Vec<(isize, WindowInfo)> {
    fresh_raw_windows()
        .map(|raws| scoped_windows(&raws))
        .unwrap_or_default()
}

pub fn windows() -> Vec<(isize, WindowInfo)> {
    if bound_window().is_some() {
        return fresh_windows();
    }
    scoped_windows(&raw_windows())
}

/// Core chooses the display of the first target window. A popup on another
/// monitor must not pull the session away from the selected top-level HWND.
pub(crate) fn windows_for_plan() -> Vec<WindowInfo> {
    let Some(bound) = bound_window() else {
        return windows().into_iter().map(|(_, w)| w).collect();
    };
    let mut raws = fresh_raw_windows().unwrap_or_default();
    let mut list = scoped_windows(&raws);
    raws.retain(|raw| list.iter().any(|(h, _)| *h == raw.hwnd));
    PLANNED_WINDOWS.with(|cell| *cell.borrow_mut() = raws);
    list.sort_by_key(|(h, _)| *h != bound.hwnd);
    list.into_iter().map(|(_, w)| w).collect()
}

pub(crate) fn take_planned_windows() -> Vec<RawWindow> {
    PLANNED_WINDOWS.with(RefCell::take)
}

/// On-screen password manager windows, `[x, y, w, h]` (winlist::password_manager_rects).
pub fn password_manager_windows() -> Vec<[f64; 4]> {
    password_manager_windows_for(None)
}

/// On-screen password manager windows for `target_pid` (Private mode: only
/// that process's own windows can cover its vaults; None for full screen).
pub fn password_manager_windows_for(target_pid: Option<u32>) -> Vec<[f64; 4]> {
    let seen = std::cell::RefCell::new(std::collections::HashMap::new());
    let exe = |pid: u32| seen.borrow_mut().entry(pid).or_insert_with(|| image_path(pid)).clone();
    let raws = fresh_raw_windows().unwrap_or_default();
    winlist::password_manager_rects_for(&raws, target_pid, &exe, &title)
}

/// The real process probe for the frame guard.
pub struct WinProbe;

impl ProcessProbe for WinProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        start_time(pid)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_live_process_has_a_stable_start_time_and_an_exited_one_has_none() {
        let me = std::process::id();
        let t = start_time(me).expect("own start time");
        assert_eq!(start_time(me), Some(t), "the same instance answers the same time");
        assert!(image_path(me).unwrap().to_ascii_lowercase().ends_with(".exe"));

        let mut child = std::process::Command::new("cmd")
            .args(["/C", "exit 0"])
            .spawn()
            .unwrap();
        let pid = child.id();
        child.wait().unwrap();
        // `child` still holds its handle, so the pid cannot be reused yet:
        // the exited process must answer None anyway. (From public #75.)
        assert_eq!(start_time(pid), None);
        assert_eq!(start_time(0), None);
    }

    #[test]
    fn an_ordinary_window_is_its_own_owner() {
        for w in raw_windows()
            .into_iter()
            .filter(|w| w.class != winlist::FRAME_HOST_CLASS)
            .take(20)
        {
            assert_eq!(owner_of(hwnd(w.hwnd)), (w.pid, w.hwnd));
        }
    }
}
