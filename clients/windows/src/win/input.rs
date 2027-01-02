//! Input. Background mode: window messages posted to the bound target only
//! (the window under the point, or the target's focused window), checked
//! against the target's pid and start time; the pointer never moves. A plain
//! text line that did not reach a document of a target behind another window
//! is written to that same control with a non-activating `EM_REPLACESEL`
//! message instead (public #3454), never activating the foreground window and
//! never into a password field.
//! Drive mode: SendInput records tagged with EVENT_TAG in dwExtraInfo,
//! refused while the user holds a modifier (keys the agent holds aside), kept
//! on the target's window in Private mode; what the agent holds is tracked
//! and released (`keys::drive`, `Input::release_all`).

use std::mem::ManuallyDrop;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Input, TypedCheck};
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, RECT, VARIANT_TRUE, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::System::Variant::{VARIANT, VARIANT_0, VARIANT_0_0, VARIANT_0_0_0, VT_BOOL};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, CUIAutomation8, IUIAutomation, IUIAutomation2, IUIAutomationElement, IUIAutomationTextPattern,
    IUIAutomationValuePattern, TreeScope_Subtree, UIA_IsPasswordPropertyId, UIA_TextPatternId, UIA_ValuePatternId,
};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, IsWindowEnabled,
    KEYBD_EVENT_FLAGS, KEYBDINPUT, MAPVK_VK_TO_VSC, MOUSE_EVENT_FLAGS, MOUSEINPUT, MapVirtualKeyW, SendInput,
    VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GA_PARENT, GUITHREADINFO, GWL_EXSTYLE, GWL_STYLE, GetAncestor, GetClassNameW, GetCursorPos,
    GetForegroundWindow, GetGUIThreadInfo, GetSystemMetrics, GetWindowLongPtrW, GetWindowRect,
    GetWindowThreadProcessId, IsChild, IsHungAppWindow, IsWindow, IsWindowVisible, PostMessageW, RealGetWindowClassW,
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SMTO_ABORTIFHUNG,
    SendMessageTimeoutW, WM_NULL, WS_EX_LAYERED, WS_EX_TRANSPARENT, WindowFromPoint,
};
use windows::core::{BOOL, Interface};

use super::{monitor, probe};
use crate::background::{self, Msg};
use crate::keys::{self, EXTRA_INFO, Record};
use crate::layout::{self, FrameLayouts};
use crate::winlist;

const MAX_ANCESTOR_DEPTH: usize = 40;
/// UIA connection and transaction timeout for this client's own calls.
const UIA_TIMEOUT_MS: u32 = 2_000;
/// How long after a Start-key line the next typing may still see Start come
/// forward (`TypingWatch::after_start_key`). The brain holds the next key
/// line at most 1.5 s, and a planner may wait a little longer.
const START_KEY_FRESH: Duration = Duration::from_secs(5);

/// Holds what the agent holds down in drive mode (so the modifier guard skips
/// it and `release_all` lets go), plus lazy UIA and last-clicked state for
/// background typing (public #1155).
#[derive(Default)]
pub struct WinInput {
    held: Held,
    destination: Option<super::topology::Identity>,
    bench_hwnd: Option<isize>,
    /// The layout the keys in `held` went down with (public #1561).
    held_layout: keys::HeldLayout<HKL>,
    uia: Option<IUIAutomation>,
    last_clicked: Option<(TargetBinding, isize)>,
    /// When the last drive batch was a Start-key line (`keys::is_start_key`);
    /// any later batch that is not only pauses clears it.
    start_key_at: Option<Instant>,
    /// The read-back of the text the last post typed (`Input::take_typed_check`).
    typed_check: Option<TypedCheck>,
    /// The windows in scope when each mapped frame went out.
    frame_layouts: FrameLayouts,
    /// Background mode: last pointer position and held mouse buttons across
    /// lines (`move`, `hold mouse`, `move`, `release mouse`).
    bg_pointer: background::BgPointerState,
    /// Bound target that `bg_pointer` belongs to.
    bg_target: Option<TargetBinding>,
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("input: {what}: {e}")
}

/// The window is the bound instance's (same pid, same start time, and matching
/// the private HWND or one of its owned popups).
fn owned_by(h: HWND, target: TargetBinding) -> bool {
    !h.0.is_null()
        && probe::pid_of(h) == target.pid
        && probe::start_time(target.pid) == Some(target.start_time)
        && probe::matches_bound_window(h)
        && probe::bench_window("Brave").is_ok_and(|b| b.is_none_or(|(hwnd, _)| probe::root_of(h) == hwnd))
}

/// The bound instance owns the foreground window.
fn in_front(target: TargetBinding) -> bool {
    // SAFETY: GetForegroundWindow takes no arguments; the result is checked.
    owned_by(unsafe { GetForegroundWindow() }, target)
}

fn class_name(h: HWND) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: valid out buffer; stale handles return 0.
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

/// The class a window was made from: `Edit` for a WinForms
/// (`WindowsForms10.EDIT...`) or VCL (`TEdit`) edit, whose own class is not.
fn real_class_name(h: HWND) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: valid out buffer; stale handles return 0.
    let n = unsafe { RealGetWindowClassW(h, &mut buf) } as usize;
    String::from_utf16_lossy(&buf[..n.min(buf.len())])
}

/// An `Edit` or `RichEdit*` control by its own class or the one it was made
/// from, so its `ES_*` style bits mean what they say.
fn is_text_control(h: HWND) -> bool {
    winlist::is_text_control_class(&class_name(h)) || winlist::is_text_control_class(&real_class_name(h))
}

fn edit_style(h: HWND) -> u32 {
    // SAFETY: plain style query; stale handles return 0.
    unsafe { GetWindowLongPtrW(h, GWL_STYLE) as u32 }
}

/// `ES_PASSWORD` on an edit of any class (`Edit`, WinForms, VCL, RichEdit).
fn is_password_style(h: HWND) -> bool {
    is_text_control(h) && (edit_style(h) & winlist::ES_PASSWORD) != 0
}

/// Whether UI Automation reports a password field at `h` or anywhere inside
/// it, for every class. Fails closed: true when UIA is missing or the answer
/// cannot be read (public #1155 review).
fn uia_holds_password(uia: Option<&IUIAutomation>, h: HWND) -> bool {
    let Some(uia) = uia else {
        return true;
    };
    let truth = VARIANT {
        Anonymous: VARIANT_0 {
            Anonymous: ManuallyDrop::new(VARIANT_0_0 {
                vt: VT_BOOL,
                Anonymous: VARIANT_0_0_0 { boolVal: VARIANT_TRUE },
                ..Default::default()
            }),
        },
    };
    // SAFETY: read-only UIA queries on a window of the target; a VT_BOOL
    // VARIANT owns nothing, so it needs no clear.
    unsafe {
        let Ok(el) = uia.ElementFromHandle(h) else {
            return true;
        };
        if el.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true) {
            return true;
        }
        let Ok(cond) = uia.CreatePropertyCondition(UIA_IsPasswordPropertyId, &truth) else {
            return true;
        };
        match el.FindFirst(TreeScope_Subtree, &cond) {
            Ok(_) => true,
            // No match is an error with a null result in windows-rs.
            Err(e) => e.code().is_err(),
        }
    }
}

/// Password, or possibly password, by style or by UI Automation.
fn may_be_password(uia: Option<&IUIAutomation>, h: HWND) -> bool {
    is_password_style(h) || uia_holds_password(uia, h)
}

unsafe extern "system" fn collect_child(h: HWND, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is &mut Vec<HWND> passed by child_windows below.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
    out.push(h);
    BOOL(1)
}

/// The windows on screen now, for the check that a pointer
/// line still lands where it did on its frame (`layout`). Win32 reads only:
/// EnumWindows, EnumChildWindows, IsWindowVisible, GetAncestor, GetWindowRect
/// and window styles never send a message to the window's thread, so a hung
/// app cannot stall it, and no UI Automation call is made.
fn layout_now() -> layout::Layout {
    let Ok(raws) = probe::fresh_raw_windows() else {
        return layout::Layout::default(); // incomplete, refuse pointer commands
    };
    layout_for(raws)
}

fn layout_for(raws: Vec<winlist::RawWindow>) -> layout::Layout {
    let mut tops = Vec::new();
    let mut children = Vec::new();
    let bound = probe::bound_window();
    for raw in raws.into_iter().filter(|w| w.on_screen()) {
        let h = probe::hwnd(raw.hwnd);
        // Don't enumerate controls in unrelated windows on every private frame.
        if let Some(b) = bound
            && (winlist::owner(&raw).0 != b.target.pid || !probe::matches_bound_window(h))
        {
            continue;
        }
        // SAFETY: a plain style read; a stale handle gives 0.
        let ex = unsafe { GetWindowLongPtrW(h, GWL_EXSTYLE) } as u32;
        let click_through = ex & WS_EX_LAYERED.0 != 0 && ex & WS_EX_TRANSPARENT.0 != 0;
        tops.push(layout::Win {
            hwnd: raw.hwnd,
            parent: 0,
            pid: raw.pid,
            rect: raw.bounds,
            click_through,
        });
        if click_through || children.len() > layout::MAX_CHILDREN {
            continue;
        }
        let mut hwnds: Vec<HWND> = Vec::new();
        // SAFETY: the callback pushes into hwnds, which outlives the call.
        let _ = unsafe {
            EnumChildWindows(
                Some(h),
                Some(collect_child),
                LPARAM(&mut hwnds as *mut Vec<HWND> as isize),
            )
        };
        for c in hwnds {
            // SAFETY: read-only queries; a stale handle fails harmlessly and
            // is left out (not visible, or no rect).
            let (visible, parent, rect) = unsafe {
                let mut r = RECT::default();
                let rect = GetWindowRect(c, &mut r)
                    .is_ok()
                    .then_some([r.left, r.top, r.right, r.bottom]);
                (IsWindowVisible(c).as_bool(), GetAncestor(c, GA_PARENT), rect)
            };
            if let (true, Some(rect)) = (visible, rect) {
                children.push(layout::Win {
                    hwnd: c.0 as isize,
                    parent: parent.0 as isize,
                    pid: probe::pid_of(c),
                    rect,
                    click_through: false,
                });
            }
        }
    }
    layout::Layout::new(tops, children)
}

/// The target's child windows for the key target. The password state is read
/// (fail closed) for every window the chooser can pick or that sits in the
/// clicked one; any other is marked as one, so it is never picked.
fn child_windows(
    uia: Option<&IUIAutomation>,
    top: HWND,
    target: TargetBinding,
    clicked: Option<isize>,
) -> Vec<winlist::ChildWindow> {
    let mut hwnds: Vec<HWND> = Vec::new();
    // SAFETY: callback pushes into hwnds which outlives the call.
    let _ = unsafe {
        EnumChildWindows(
            Some(top),
            Some(collect_child),
            LPARAM(&mut hwnds as *mut Vec<HWND> as isize),
        )
    };
    let clicked_hwnd = clicked.map(probe::hwnd);
    hwnds
        .into_iter()
        .filter(|&c| owned_by(c, target))
        .map(|c| {
            let text_control = is_text_control(c);
            let style = edit_style(c);
            // SAFETY: plain read-only queries on an owned child window.
            let (visible, enabled, rect, under_clicked) = unsafe {
                let mut r = RECT::default();
                let has_rect = GetWindowRect(c, &mut r).is_ok();
                let under = clicked_hwnd.is_some_and(|ch| ch == c || IsChild(ch, c).as_bool());
                (
                    IsWindowVisible(c).as_bool(),
                    IsWindowEnabled(c).as_bool(),
                    if has_rect { r } else { RECT::default() },
                    under,
                )
            };
            let password = if text_control || under_clicked {
                (text_control && (style & winlist::ES_PASSWORD) != 0) || uia_holds_password(uia, c)
            } else {
                true
            };
            winlist::ChildWindow {
                hwnd: c.0 as isize,
                text_control,
                visible,
                enabled,
                has_area: rect.right > rect.left && rect.bottom > rect.top,
                password,
                read_only: text_control && (style & winlist::ES_READONLY) != 0,
                under_clicked,
            }
        })
        .collect()
}

/// Store apps use the CoreWindow thread. Explorer uses its folder window.
fn input_top(
    target: TargetBinding,
    windows: &[(isize, freefall_client_core::privacy::WindowInfo)],
) -> Result<HWND, String> {
    let top = winlist::shared_windows(winlist::paint_order(windows, target), |hwnd| {
        probe::class_name(probe::hwnd(hwnd))
    })
    .last()
    .map(|(h, _)| probe::hwnd(*h))
    .ok_or("off_target_window")?;
    let top = probe::hwnd(probe::owner_of(top).1);
    if !owned_by(top, target) {
        return Err("off_target_window".into());
    }
    Ok(top)
}

fn thread_focus(top: HWND, target: TargetBinding) -> Result<winlist::ThreadFocus, String> {
    // SAFETY: plain queries. Thread zero would read the foreground thread,
    // which may be an unrelated app. An unreadable thread is not "no focus".
    unsafe {
        let id = GetWindowThreadProcessId(top, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        if id == 0 || GetGUIThreadInfo(id, &mut gui).is_err() {
            return Err("off_target_window".into());
        }
        let tag = |h: HWND| (h.0 as isize, owned_by(h, target));
        Ok(winlist::ThreadFocus {
            focus: tag(gui.hwndFocus),
            caret: tag(gui.hwndCaret),
            active: tag(gui.hwndActive),
        }
        .checked()?)
    }
}

/// UIA marks the same focus/caret/active window used by the input guard.
pub(super) fn focus_window(
    target: TargetBinding,
    windows: &[(isize, freefall_client_core::privacy::WindowInfo)],
) -> Result<HWND, String> {
    let top = input_top(target, windows)?;
    let gui = thread_focus(top, target)?;
    Ok(probe::hwnd(winlist::first_window(
        &[gui.focus.0, gui.caret.0, gui.active.0],
        top.0 as isize,
    )))
}

fn key_route(top: HWND, h: HWND, target: TargetBinding) -> Result<winlist::KeyRoute, String> {
    let mut r = RECT::default();
    // SAFETY: read-only window queries, invalid handles fail the route.
    if !owned_by(h, target)
        || !owned_by(top, target)
        || unsafe {
            !IsWindowVisible(h).as_bool() || !IsWindowEnabled(h).as_bool() || GetWindowRect(h, &mut r).is_err()
        }
        || r.right <= r.left
        || r.bottom <= r.top
    {
        return Err("off_target_window".into());
    }
    if let Some(bound) = probe::bound_window()
        && !winlist::overlaps(
            [
                r.left as f64,
                r.top as f64,
                (r.right - r.left) as f64,
                (r.bottom - r.top) as f64,
            ],
            bound.display,
        )
    {
        return Err("off_target_window".into());
    }
    Ok(winlist::KeyRoute {
        top: top.0 as isize,
        focus: thread_focus(top, target)?,
        hwnd: h.0 as isize,
        rect: [r.left, r.top, r.right, r.bottom],
    })
}

fn validate_route(route: winlist::KeyRoute, target: TargetBinding) -> Result<HWND, String> {
    let h = probe::hwnd(route.hwnd);
    route.check(key_route(probe::hwnd(route.top), h, target)?)?;
    Ok(h)
}

/// Target window for background keys/chars: thread focus or caret first (each
/// must be the target's; focus, caret or active in another process refuses
/// the line, as `focus_window` does), then the last clicked text control, a
/// unique visible writable text child (`RichEditD2DPT`, `Edit`) so outer
/// shells like Windows 11 Notepad never swallow `WM_CHAR`, then main's
/// fallback. A window picked beyond focus and caret is checked again for a
/// password field just before use (fail closed).
fn key_target(
    uia: Option<&IUIAutomation>,
    target: TargetBinding,
    last_clicked: Option<(TargetBinding, isize)>,
) -> Result<(winlist::KeyTarget, winlist::KeyRoute), String> {
    let top = input_top(target, &probe::fresh_windows())?;
    let thread = thread_focus(top, target)?;
    // SAFETY: read-only checks on the last click and the chosen top window.
    unsafe {
        let last_click = match last_clicked.filter(|(b, _)| *b == target) {
            None => winlist::LastClick::None,
            Some((_, raw)) => {
                let h = probe::hwnd(raw);
                if IsWindow(Some(h)).as_bool() && owned_by(h, target) && (h == top || IsChild(top, h).as_bool()) {
                    winlist::LastClick::Window(raw)
                } else {
                    winlist::LastClick::Lost
                }
            }
        };
        if last_click == winlist::LastClick::Lost && thread.focus.0 == 0 && thread.caret.0 == 0 {
            return Err("stale_target".into());
        }
        let clicked = match last_click {
            winlist::LastClick::Window(h) => Some(h),
            _ => None,
        };
        // A hung app answers no UIA call: its password state is unknown.
        let uia = if IsHungAppWindow(top).as_bool() { None } else { uia };
        let children = if thread.focus.0 == 0 && thread.caret.0 == 0 {
            child_windows(uia, top, target, clicked)
        } else {
            Vec::new()
        };
        let chosen = winlist::background_key_target(thread, last_click, &children, top.0 as isize)?;
        let h = probe::hwnd(chosen.hwnd());
        if !owned_by(h, target) {
            return Err("off_target_window".into());
        }
        // Read once more right before use: the field may have changed since
        // the list was read.
        if matches!(
            chosen,
            winlist::KeyTarget::ClickedText(_) | winlist::KeyTarget::UniqueText(_) | winlist::KeyTarget::Clicked(_)
        ) && may_be_password(uia, h)
        {
            return Err(winlist::MAY_BE_PASSWORD.into());
        }
        let route = key_route(top, h, target)?;
        if route.focus != thread {
            return Err("stale_target".into());
        }
        Ok((chosen, route))
    }
}

#[derive(Clone, Copy)]
enum TextSource {
    TextPattern,
    ValuePattern,
}

struct Readback {
    hwnd: HWND,
    element: IUIAutomationElement,
    /// UI Automation control type of `element`, read before typing.
    control_type: i32,
    source: TextSource,
    before: background::FieldSnapshot,
}

/// True when `el` or any same-process ancestor is a password field, or when
/// that cannot be determined (fail-closed: secrets are never read).
fn is_password_or_under(uia: &IUIAutomation, el: &IUIAutomationElement, pid: u32) -> bool {
    // SAFETY: read-only UIA queries on a live element from this thread's client.
    unsafe {
        if el.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true) {
            return true;
        }
        let Ok(walker) = uia.RawViewWalker() else {
            return true;
        };
        let mut cur = el.clone();
        for _ in 0..MAX_ANCESTOR_DEPTH {
            let Ok(parent) = walker.GetParentElement(&cur) else {
                return false;
            };
            let Ok(parent_pid) = parent.CurrentProcessId() else {
                return true;
            };
            if parent_pid as u32 != pid {
                return false;
            }
            if parent.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true) {
                return true;
            }
            cur = parent;
        }
        true
    }
}

fn read_text_pattern(tp: &IUIAutomationTextPattern) -> Option<(String, Option<String>)> {
    let cap = (background::MAX_READBACK_CHARS + 1) as i32;
    // SAFETY: read-only UIA TextPattern queries on a verified non-password element.
    unsafe {
        let doc = tp.DocumentRange().ok()?;
        let doc_text = doc.GetText(cap).ok()?.to_string();
        if doc_text.encode_utf16().count() > background::MAX_READBACK_CHARS {
            return None;
        }
        let selection = match tp.GetSelection() {
            Ok(arr) if arr.Length().ok() == Some(1) => {
                let sel = arr.GetElement(0).ok()?.GetText(cap).ok()?.to_string();
                if sel.encode_utf16().count() > background::MAX_READBACK_CHARS {
                    return None;
                }
                Some(sel)
            }
            _ => None,
        };
        Some((doc_text, selection))
    }
}

fn read_value_pattern(el: &IUIAutomationElement) -> Option<String> {
    // SAFETY: read-only UIA ValuePattern query on a verified non-password element.
    unsafe {
        let vp = el
            .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
            .ok()?;
        let val = vp.CurrentValue().ok()?.to_string();
        (val.encode_utf16().count() <= background::MAX_READBACK_CHARS).then_some(val)
    }
}

impl Readback {
    /// Whether the control's thread handles a message within
    /// `SETTLE_TIMEOUT_MS`: sent messages are handled when it next pumps,
    /// ahead of the keys still queued (`verify_typed`'s settle step).
    fn thread_answers(&self) -> bool {
        // SAFETY: WM_NULL does nothing; SMTO_ABORTIFHUNG gives up on a hung
        // thread at once. A zero result is a timeout or a dead window.
        unsafe {
            SendMessageTimeoutW(
                self.hwnd,
                WM_NULL,
                WPARAM(0),
                LPARAM(0),
                SMTO_ABORTIFHUNG,
                background::SETTLE_TIMEOUT_MS,
                None,
            )
        }
        .0 != 0
    }

    fn read_snapshot(&self, uia: &IUIAutomation, target: TargetBinding) -> Option<background::FieldSnapshot> {
        // SAFETY: plain validity/ownership/privacy checks before reading.
        unsafe {
            if !IsWindow(Some(self.hwnd)).as_bool() || !owned_by(self.hwnd, target) || is_password_style(self.hwnd) {
                return None;
            }
            let pid = self.element.CurrentProcessId().ok()? as u32;
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                return None;
            }
            if is_password_or_under(uia, &self.element, pid) {
                return None;
            }
        }
        match self.source {
            TextSource::TextPattern => {
                // SAFETY: read-only pattern query on the previously verified element.
                let tp = unsafe {
                    self.element
                        .GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId)
                }
                .ok()?;
                read_text_pattern(&tp).map(|(text, selection)| background::FieldSnapshot { text, selection })
            }
            TextSource::ValuePattern => {
                read_value_pattern(&self.element).map(|text| background::FieldSnapshot { text, selection: None })
            }
        }
    }

    fn read_after(&self, uia: &IUIAutomation, target: TargetBinding) -> Option<String> {
        self.read_snapshot(uia, target).map(|s| s.text)
    }
}

fn post(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<(), String> {
    // SAFETY: PostMessageW copies the values; the window was checked to be the target's.
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(err("post"))
}

impl WinInput {
    fn uia(&mut self) -> Option<&IUIAutomation> {
        if self.uia.is_none() {
            // SAFETY: COM (MTA) is initialized by win::init. Without UIA the
            // readback is skipped and every password check fails closed.
            self.uia = unsafe {
                CoCreateInstance::<_, IUIAutomation>(&CUIAutomation8, None, CLSCTX_INPROC_SERVER)
                    .or_else(|_| CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER))
            }
            .ok();
            // A hung target must not hold a line for UIA's default 20 s per
            // call: a call that times out fails, and failures fail closed.
            if let Some(Ok(uia2)) = self.uia.as_ref().map(|u| u.cast::<IUIAutomation2>()) {
                // SAFETY: plain setters on this client's own UIA object.
                unsafe {
                    let _ = uia2.SetConnectionTimeout(UIA_TIMEOUT_MS);
                    let _ = uia2.SetTransactionTimeout(UIA_TIMEOUT_MS);
                }
            }
        }
        self.uia.as_ref()
    }

    /// The key target's text before typing, or why it cannot be read back
    /// (`background::PASSWORD` for a password field, else an
    /// `observed.unverified` code).
    fn begin_readback(&mut self, h: HWND, target: TargetBinding) -> Result<Readback, &'static str> {
        use background::unverified::{NO_UIA, OTHER_PROCESS, READ_FAILED};
        if !owned_by(h, target) {
            return Err(OTHER_PROCESS);
        }
        if is_password_style(h) {
            return Err(background::PASSWORD);
        }
        let uia = self.uia().ok_or(NO_UIA)?;
        // SAFETY: read-only UIA queries; password fields and other processes are refused.
        let el = unsafe { uia.ElementFromHandle(h) }.map_err(|_| READ_FAILED)?;
        let pid = unsafe { el.CurrentProcessId() }.map_err(|_| READ_FAILED)? as u32;
        if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
            return Err(OTHER_PROCESS);
        }
        let control_type = unsafe { el.CurrentControlType() }.map_err(|_| READ_FAILED)?.0;
        if let Some(why) = background::readback_refusal(control_type, is_password_or_under(uia, &el, pid)) {
            return Err(why);
        }
        if let Ok(tp) = unsafe { el.GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId) } {
            let (text, selection) = read_text_pattern(&tp).ok_or(READ_FAILED)?;
            return Ok(Readback {
                hwnd: h,
                element: el,
                control_type,
                source: TextSource::TextPattern,
                before: background::FieldSnapshot { text, selection },
            });
        }
        let text = read_value_pattern(&el).ok_or(READ_FAILED)?;
        Ok(Readback {
            hwnd: h,
            element: el,
            control_type,
            source: TextSource::ValuePattern,
            before: background::FieldSnapshot { text, selection: None },
        })
    }

    fn resolve_key_hwnd(
        uia: Option<&IUIAutomation>,
        focus: &mut Option<winlist::KeyRoute>,
        target: TargetBinding,
        last_clicked: Option<(TargetBinding, isize)>,
        reject_ambiguous: bool,
    ) -> Result<HWND, String> {
        if let Some(route) = *focus {
            return validate_route(route, target);
        }
        let (chosen, route) = key_target(uia, target, last_clicked)?;
        if reject_ambiguous && matches!(chosen, winlist::KeyTarget::AmbiguousText(_)) {
            return Err("type_not_delivered: target window has multiple text fields; click one first".into());
        }
        *focus = Some(route);
        Ok(probe::hwnd(route.hwnd))
    }

    /// The posted line `text` did not reach `rb`'s control, a document of a
    /// target behind another window (`background::replace_sel_fallback`): write
    /// it to that same control with a non-activating `EM_REPLACESEL` message
    /// (public #3454). The control is the one the posted line went to
    /// (`key_target`, with its password and ambiguity rules), never one picked
    /// by size. Its password and read-only state are checked again right before
    /// the write, failing closed: a password field, a read-only field, or one
    /// whose state cannot be read is never written here. `Ok(None)`: no write
    /// started, and the posted line's error stands. The same control is read
    /// back after the write.
    fn write_replace_sel(
        uia: &IUIAutomation,
        rb: &Readback,
        text: &str,
        target: TargetBinding,
        route: winlist::KeyRoute,
    ) -> Result<Option<TypedCheck>, String> {
        let h = rb.hwnd;
        // SAFETY: read-only Win32/UIA checks run before one EM_REPLACESEL
        // message to the verified non-password text control of the bound
        // target; `wide` outlives `SendMessageTimeoutW`.
        unsafe {
            // A hung app answers no UIA call: its password state is unknown.
            if !IsWindow(Some(h)).as_bool() || !IsWindowEnabled(h).as_bool() || IsHungAppWindow(h).as_bool() {
                return Ok(None);
            }
            let el = &rb.element;
            let pid = el.CurrentProcessId().ok().map(|p| p as u32);
            let same_instance = owned_by(h, target)
                && pid == Some(target.pid)
                && probe::start_time(target.pid) == Some(target.start_time);
            let password = is_password_style(h)
                || uia_holds_password(Some(uia), h)
                || pid.is_none_or(|p| is_password_or_under(uia, el, p));
            let control_type = el.CurrentControlType().map(|c| c.0).unwrap_or(0);
            let text_control = is_text_control(h);
            // EM_REPLACESEL can bypass ES_READONLY on RichEdit controls, so
            // check both the Win32 style bit and UIA ValuePattern.IsReadOnly
            // (failing closed whenever read-only cannot be read).
            let uia_read_only = el
                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                .and_then(|p| p.CurrentIsReadOnly())
                .map(|b| b.as_bool())
                .unwrap_or(true);
            let read_only = (edit_style(h) & winlist::ES_READONLY) != 0 || uia_read_only;
            let field = background::ReplaceSelField {
                control_type,
                text_control,
                password,
                read_only,
                same_instance,
            };
            if background::replace_sel_refusal(&field).is_some() {
                return Ok(None);
            }
            let Some(wide) = background::replace_sel_utf16(text) else {
                return Ok(None);
            };
            let Some(before) = rb.read_snapshot(uia, target) else {
                return Ok(None);
            };
            if validate_route(route, target)? != h || in_front(target) {
                return Err("stale_target".into());
            }
            let mut result = 0usize;
            let sent = SendMessageTimeoutW(
                h,
                background::EM_REPLACESEL,
                WPARAM(1),
                LPARAM(wide.as_ptr() as isize),
                SMTO_ABORTIFHUNG,
                background::SETTLE_TIMEOUT_MS,
                Some(&mut result),
            );
            if sent.0 == 0 {
                return Err("type_not_delivered: could not write the target control; \
                     look at a new screenshot before typing it again"
                    .to_string());
            }
            let observed = rb.read_after(uia, target);
            background::replace_sel_check(&before, text, observed.as_deref()).map(Some)
        }
    }

    fn background(&mut self, events: &[PlannedEvent], target: TargetBinding) -> Result<&'static str, String> {
        if self.bg_target != Some(target) {
            self.bg_pointer.clear();
            self.bg_target = Some(target);
        }
        let mut next_pointer = self.bg_pointer.clone();
        let msgs = background::messages_with_state(events, &mut next_pointer)?;
        let expected = background::readback_target(events);
        let has_unicode = background::has_unicode_text(events);
        // Only a click or double line names the window keys go to next, as
        // the core's `clicked` (a drag, hold or scroll leaves it).
        let click_batch = background::is_click_batch(events);
        let takes_keys = msgs.iter().any(|m| matches!(m, Msg::Key { .. } | Msg::Char { .. }));
        let uia = if takes_keys { self.uia().cloned() } else { None };
        let uia = uia.as_ref();
        let mut focus = None;
        let mut readback: Option<Readback> = None;
        // Set once the whole click has posted: a refused button-up leaves the
        // core's `clicked` where it was, so the key target stays too.
        let mut clicked_now: Option<isize> = None;

        // A line whose read-back cannot start is unverified (public #3454),
        // except on a password field, which is never read.
        let mut typed_check = None;
        if has_unicode && expected.is_some() {
            let h = Self::resolve_key_hwnd(uia, &mut focus, target, self.last_clicked, true)?;
            match self.begin_readback(h, target) {
                Ok(rb) => readback = Some(rb),
                Err(why) => typed_check = background::check_without_readback(why),
            }
        }

        for m in msgs {
            match m {
                Msg::Mouse { msg, x, y, wparam } => {
                    let screen = POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    };
                    // SAFETY: plain queries; the result is checked before use.
                    let h = unsafe { WindowFromPoint(screen) };
                    if !owned_by(h, target) {
                        return Err("off_target_window".into());
                    }
                    if matches!(
                        msg,
                        background::WM_LBUTTONDOWN | background::WM_RBUTTONDOWN | background::WM_MBUTTONDOWN
                    ) {
                        if click_batch {
                            clicked_now = Some(h.0 as isize);
                        }
                        focus = None;
                    }
                    let mut client = screen;
                    // SAFETY: valid window and out pointer.
                    if !unsafe { ScreenToClient(h, &mut client) }.as_bool() {
                        return Err("stale_target".into());
                    }
                    post(h, msg, wparam, background::point_lparam(client.x, client.y))?;
                    self.bg_pointer.at = Some((x, y));
                    match msg {
                        background::WM_LBUTTONDOWN | background::WM_RBUTTONDOWN | background::WM_MBUTTONDOWN => {
                            if self.bg_pointer.buttons == 0 {
                                self.bg_pointer.pressed_at = Some((x, y));
                            }
                            self.bg_pointer.buttons = wparam;
                        }
                        background::WM_LBUTTONUP | background::WM_RBUTTONUP | background::WM_MBUTTONUP => {
                            self.bg_pointer.buttons = wparam;
                            if self.bg_pointer.buttons == 0 {
                                self.bg_pointer.pressed_at = None;
                            }
                        }
                        _ => {}
                    }
                }
                Msg::Wheel { msg, x, y, delta } => {
                    let screen = POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    };
                    // SAFETY: as above.
                    let h = unsafe { WindowFromPoint(screen) };
                    if !owned_by(h, target) {
                        return Err("off_target_window".into());
                    }
                    post(
                        h,
                        msg,
                        ((delta as u16) as usize) << 16,
                        background::point_lparam(screen.x, screen.y),
                    )?;
                }
                Msg::Key { msg, vk } => {
                    let h = Self::resolve_key_hwnd(uia, &mut focus, target, self.last_clicked, has_unicode)?;
                    // SAFETY: a pure mapping call.
                    let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
                    let extended = keys::EXTENDED_VKS.contains(&vk);
                    post(h, msg, vk as usize, background::key_lparam(msg, scan, extended))?;
                }
                Msg::Char { unit } => {
                    let h = Self::resolve_key_hwnd(uia, &mut focus, target, self.last_clicked, true)?;
                    post(h, background::WM_CHAR, unit as usize, 1)?;
                }
                Msg::Sleep { ms } => std::thread::sleep(Duration::from_millis(ms)),
            }
        }

        if let Some(h) = clicked_now {
            self.last_clicked = Some((target, h));
        }
        if let (Some(expected), Some(rb), Some(uia)) = (expected.as_deref(), readback, self.uia.as_ref()) {
            let posted = background::verify_typed(
                &rb.before,
                expected,
                &mut || rb.read_after(uia, target),
                &mut || rb.thread_answers(),
                &mut |ms| std::thread::sleep(Duration::from_millis(ms)),
            );
            typed_check = Some(match posted {
                // Nothing arrived at a document behind another window: write
                // to that same control with EM_REPLACESEL instead (public #3454).
                Err(e)
                    if e == background::NOT_DELIVERED
                        && background::replace_sel_fallback(in_front(target), rb.control_type) =>
                {
                    match Self::write_replace_sel(uia, &rb, expected, target, focus.ok_or("stale_target")?)? {
                        Some(check) => check,
                        None => return Err(e),
                    }
                }
                posted => posted?,
            });
        }
        self.typed_check = typed_check;
        Ok("pid-events")
    }
}

fn input(r: &Record) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

/// One SendInput call; returns how many records Windows accepted.
fn send(records: &[Record]) -> usize {
    let inputs: Vec<INPUT> = records.iter().filter_map(input).collect();
    if inputs.is_empty() {
        return records.len();
    }
    // SAFETY: a slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

/// The virtual screen and the foreground thread's keyboard layout.
fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    // SAFETY: system metrics and the foreground thread's layout are plain reads.
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let thread = GetWindowThreadProcessId(GetForegroundWindow(), None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn check_drive_batch(
    records: &[Record],
    points: &mut impl Iterator<Item = (f64, f64)>,
    target: TargetBinding,
    route: Option<winlist::KeyRoute>,
    screen: keys::VirtualScreen,
    bench_hwnd: Option<isize>,
) -> Result<(), String> {
    let mut at = None;
    for record in records {
        match *record {
            Record::Key { flags, .. } if flags & keys::KEYEVENTF_KEYUP == 0 => {
                let route = route.ok_or("off_target_window")?;
                validate_route(route, target)?;
                // SAFETY: read-only query immediately before SendInput.
                if unsafe { GetForegroundWindow() }.0 as isize != route.top
                    || bench_hwnd.is_some_and(|raw| raw != route.top)
                {
                    return Err("off_target_window".into());
                }
            }
            // Button-up records alone must still release held buttons.
            Record::Mouse { flags, .. } if flags & (0x0004 | 0x0010 | 0x0040) == 0 => {
                if screen_and_layout().0 != screen {
                    return Err("stale_target".into());
                }
                if flags & keys::MOUSEEVENTF_MOVE != 0 {
                    let (x, y) = points.next().ok_or("stale_target")?;
                    at = Some(POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    });
                }
                // SAFETY: read-only queries, never use an unknown cursor.
                let mut point = POINT::default();
                if let Some(p) = at {
                    point = p;
                } else {
                    unsafe { GetCursorPos(&mut point) }.map_err(err("cursor"))?;
                }
                let hit = unsafe { WindowFromPoint(point) };
                // Two disposable windows can share one browser process.
                if !owned_by(hit, target) || bench_hwnd.is_some_and(|raw| raw != probe::root_of(hit).0 as isize) {
                    return Err("off_target_window".into());
                }
            }
            _ => {}
        }
    }
    Ok(())
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        // SAFETY: VkKeyScanExW is a pure lookup in the layout.
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

impl WinInput {
    fn drive(&mut self, events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<&'static str, String> {
        let target = if std::env::var_os("FREEFALL_BENCH_WINDOWS").is_some() {
            if std::env::var_os("FREEFALL_BENCH_SWITCH").is_some() {
                return Err("benchmark: input outside disposable browser".into());
            }
            if std::env::var_os("FREEFALL_BENCH_CROSS_APP").is_some() {
                let Some((_hwnd, binding)) = probe::bench_foreground_window()? else {
                    return Err("benchmark: foreground outside disposable windows".into());
                };
                Some(binding)
            } else if let Some((hwnd, binding)) = probe::bench_window("Brave")? {
                // SAFETY: read-only foreground query.
                if unsafe { GetForegroundWindow() } != hwnd {
                    return Err("benchmark: input outside disposable browser".into());
                }
                Some(binding)
            } else {
                return Err("benchmark: input outside disposable browser".into());
            }
        } else {
            target
        };
        // Only the batch right after a Start-key line (a `wait` between them
        // aside) may see Start come forward while it types (public #3045).
        let after_start = self.start_key_at.is_some_and(|t| t.elapsed() <= START_KEY_FRESH);
        if !keys::only_pauses(events) {
            self.start_key_at = None;
        }
        // SAFETY: GetAsyncKeyState only reads key state.
        keys::modifier_guard(
            &|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0,
            &keys::held_vks(&self.held),
        )?;
        let mut route = None;
        if let Some(target) = target {
            // Private mode: the pointer and the keys stay on the bound app,
            // as in background mode. Checked before anything is sent.
            let mut cursor = POINT::default();
            // SAFETY: plain reads; results are checked before use.
            let (cursor, front) = unsafe {
                GetCursorPos(&mut cursor).map_err(err("cursor"))?;
                (cursor, GetForegroundWindow())
            };
            let on_target = |x: f64, y: f64| {
                // SAFETY: a plain query; the window is checked against the target.
                owned_by(
                    unsafe {
                        WindowFromPoint(POINT {
                            x: x.floor() as i32,
                            y: y.floor() as i32,
                        })
                    },
                    target,
                )
            };
            keys::require_on_target(
                events,
                (cursor.x as f64, cursor.y as f64),
                &on_target,
                owned_by(front, target),
            )?;
            if events
                .iter()
                .any(|e| matches!(e, PlannedEvent::KeyDown { .. } | PlannedEvent::Unicode { .. }))
            {
                let gui = thread_focus(front, target)?;
                let h = probe::hwnd(winlist::first_window(&[gui.focus.0, gui.caret.0], front.0 as isize));
                let initial = key_route(front, h, target)?;
                if initial.focus != gui {
                    return Err("stale_target".into());
                }
                route = Some(initial);
            }
        }
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_batch(front_layout);
        // Checked again before each typed character after the first (#939
        // review): Esc, a takeover, a held modifier or another window in
        // front stops the line within one pause.
        let user_input = monitor::user_input_count;
        // SAFETY: GetAsyncKeyState only reads key state.
        let modifiers =
            |held: &Held| keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &keys::held_vks(held));
        // SAFETY: a plain read.
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let on_target = |w: isize| target.is_none_or(|t| owned_by(HWND(w as *mut _), t));
        let is_start =
            |w: isize| probe::image_path(probe::pid_of(probe::hwnd(w))).is_some_and(|p| keys::is_start_image(&p));
        let mut watch = keys::TypingWatch::new(&user_input, &modifiers, &front, &on_target);
        if after_start {
            watch = watch.after_start_key(&is_start);
        }
        // SendInput batches are separated by sleeps. Recheck at the send
        // boundary too, including the first character and double-clicks.
        // Always allow emergency key/button ups from keys::drive.
        let mut stopped = None;
        let mut points = layout::points(events);
        let driven = keys::drive(
            events,
            screen,
            &layout_fn(layout),
            &mut self.held,
            &mut |records| {
                if let Some(t) = target
                    && let Err(why) = check_drive_batch(records, &mut points, t, route, screen, self.bench_hwnd)
                {
                    stopped = Some(why);
                    return 0;
                }
                if let Some(window) = &self.destination
                    && records
                        .iter()
                        .any(|r| matches!(r, Record::Key { flags, .. } if flags & keys::KEYEVENTF_KEYUP == 0))
                    && !window.front()
                {
                    stopped = Some("off_target_window".to_string());
                    return 0;
                }
                send(records)
            },
            &mut |ms| std::thread::sleep(Duration::from_millis(ms)),
            &mut |ms, held| {
                std::thread::sleep(Duration::from_millis(ms));
                watch.check(held)
            },
        );
        self.held_layout.after_batch(&self.held, layout);
        if let Some(why) = stopped {
            return Err(why);
        }
        driven?;
        if keys::is_start_key(events) {
            self.start_key_at = Some(Instant::now());
        }
        Ok("hid-events")
    }
}

/// Use the normal tagged Drive path and recheck the exact browser on each send.
pub(super) fn navigate(window: &super::topology::Identity, url: Option<&str>, new_tab: bool) -> Result<(), String> {
    use PlannedEvent::{KeyDown, KeyUp, Unicode};
    let mut input = WinInput {
        destination: Some(window.clone()),
        ..Default::default()
    };
    let start = monitor::user_input_count();
    let mut post = |events: &[PlannedEvent]| {
        if start != monitor::user_input_count() || !window.front() {
            return Err("destination lost focus".into());
        }
        input.drive(events, None).map(|_| ())
    };
    let key = if new_tab { "t" } else { "l" };
    post(&[
        KeyDown { key: "control".into() },
        KeyDown { key: key.into() },
        KeyUp { key: key.into() },
        KeyUp { key: "control".into() },
    ])?;
    if let Some(url) = url {
        std::thread::sleep(Duration::from_millis(120));
        post(&[Unicode { text: url.into() }])?;
        post(&[KeyDown { key: "enter".into() }, KeyUp { key: "enter".into() }])?;
    }
    Ok(())
}

impl Input for WinInput {
    fn benchmark_target(&mut self, mode: Mode) -> Option<(u64, u32)> {
        // SAFETY: read only, immediately before posting.
        let raw = if mode == Mode::Background {
            probe::bound_window()?.hwnd
        } else {
            unsafe { GetForegroundWindow() }.0 as isize
        };
        self.bench_hwnd = Some(raw);
        let w = probe::raw_window(probe::hwnd(raw));
        let [x, y, r, b] = w.bounds;
        let ms = super::topology::layout();
        let display = crate::topology::dominant(&ms, [x, y, r.saturating_sub(x), b.saturating_sub(y)]);
        Some((raw as u64, display.map_or(0, |m| m.id)))
    }

    fn name(&self) -> &'static str {
        "win32"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.typed_check = None;
        match mode {
            Mode::Background => {
                self.start_key_at = None;
                self.background(events, target.ok_or("no_target_app")?)
            }
            Mode::Drive => self.drive(events, target),
            Mode::DryRun | Mode::Guide => Err("bad_command: nothing is posted in this mode".into()),
        }
    }

    fn take_typed_check(&mut self) -> Option<TypedCheck> {
        self.typed_check.take()
    }

    fn held(&self) -> Vec<String> {
        let mut names = self.held.names();
        for name in self.bg_pointer.held_names() {
            if !names.contains(&name) {
                names.push(name);
            }
        }
        names
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        let mut names = self.release_with(keys::release_records)?;
        names.extend(self.release_background(false));
        Ok(names)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        let mut names = self.release_with(keys::let_go_records)?;
        names.extend(self.release_background(true));
        Ok(names)
    }

    fn frame_sent(&mut self, seq: u32, oldest_kept: u32) {
        let snapshot = if let Some(bound) = probe::bound_window() {
            // The image is mapped to the pre-grab plan. Refuse the frame
            // if a window moved or closed before its controls were sampled.
            let planned = probe::take_planned_windows();
            if winlist::plan_is_current(&planned, bound.hwnd, |h| {
                probe::target_rect(probe::hwnd(h), bound.target)
            }) {
                layout_for(planned)
            } else {
                layout::Layout::default()
            }
        } else {
            layout_now()
        };
        self.frame_layouts.sent(seq, oldest_kept, snapshot);
    }

    fn check_frame(&mut self, seq: u32, events: &[PlannedEvent]) -> Result<(), String> {
        let dragging = probe::bound_window().is_none() && self.held.names().iter().any(|n| n.starts_with("mouse_"));
        self.frame_layouts.check(seq, events, dragging, layout_now)
    }
}

type Records = fn(&Held, keys::VirtualScreen, &dyn Fn(char) -> Option<i16>) -> Vec<keys::Record>;

impl WinInput {
    fn release_with(&mut self, records_for: Records) -> Result<Vec<String>, String> {
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_release(front_layout);
        let records = records_for(&self.held, screen, &layout_fn(layout));
        // Forget them either way: retrying a blocked release would only repeat.
        self.held.clear();
        if send(&records) < records.len() {
            return Err(format!("input: Windows blocked releasing {}", names.join(", ")));
        }
        Ok(names)
    }

    fn release_background(&mut self, back: bool) -> Vec<String> {
        if !self.bg_pointer.has_held_buttons() {
            return Vec::new();
        }
        let target = self.bg_target;
        let (names, msgs) = self.bg_pointer.release_messages(back);
        if let Some(target) = target {
            for m in msgs {
                if let Msg::Mouse { msg, x, y, wparam } = m {
                    let screen = POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    };
                    // SAFETY: plain query; only posts when the window belongs to the bound target.
                    let h = unsafe { WindowFromPoint(screen) };
                    if owned_by(h, target) {
                        let mut client = screen;
                        // SAFETY: valid window and out pointer.
                        unsafe {
                            let _ = ScreenToClient(h, &mut client);
                        }
                        let _ = post(h, msg, wparam, background::point_lparam(client.x, client.y));
                    }
                }
            }
        }
        names
    }
}
