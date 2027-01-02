//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI (unless `--auto-approve`), Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends, TypedCheck};
use crate::draw::{self, DrawShape, DrawSink};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, AxNode, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::brain::AxFocus;
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport, deadline_after};
use crate::typed::without_typed_text;

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `--auto-approve`: answer every `confirm.request` with `approved: true`
    /// while the session is running (off by default: confirmations are denied
    /// by a client without UI).
    pub auto_approve: bool,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Black out password manager windows in every frame (on by default;
    /// `--show-password-managers` turns it off).
    pub hide_password_managers: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            auto_approve: false,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
            hide_password_managers: true,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// Names the planner and users give the apps the real set shares, by the
/// process name a session binds (`--private`): the planner writes
/// `open "Calculator"` for the `CalculatorApp` it sees. Only decides whether
/// an `open` names the app already shared; it never widens what is shared.
const APP_NAMES: [(&str, &[&str]); 7] = [
    ("calculatorapp", &["calculator", "calc", "calculatrice"]),
    (
        "systemsettings",
        &["settings", "windows settings", "paramÃƒÆ’Ã‚Â¨tres", "parametres"],
    ),
    (
        "explorer",
        &[
            "file explorer",
            "windows explorer",
            "explorateur de fichiers",
            "explorateur",
        ],
    ),
    ("notepad", &["bloc-notes", "bloc notes"]),
    ("gnome-calculator", &["calculator"]),
    ("gnome-text-editor", &["text editor"]),
    ("nautilus", &["files"]),
];

/// Whether `open "name"` names the app bound as `target`.
fn names_app(name: &str, target: &str) -> bool {
    let norm = |s: &str| {
        // `--private C:\Windows\System32\notepad.exe` is the app `notepad`.
        let s = s.trim().rsplit(['\\', '/']).next().unwrap_or_default().to_lowercase();
        let s = s.strip_suffix(".exe").unwrap_or(&s).to_string();
        s.strip_prefix("the ").unwrap_or(&s).trim().to_string()
    };
    let (name, target) = (norm(name), norm(target));
    name == target
        || APP_NAMES
            .iter()
            .any(|(process, names)| *process == target && names.contains(&name.as_str()))
}

/// A key name as the planner reads it: Return or Space, under any alias.
fn submit_key(key: &str) -> Option<&'static str> {
    match key {
        "return" | "enter" | "ret" | "ÃƒÂ¢Ã¢â‚¬Â Ã‚Â©" => Some("return"),
        "space" | "spacebar" => Some("space"),
        _ => None,
    }
}

/// Lines whose keys go into the focused field: typing, Return with any
/// modifiers (Ctrl+Return can submit a form), Space with Shift at most
/// (Ctrl+Space and Win+Space are shortcuts), pressed or held.
fn into_focused_field(line: &Line) -> bool {
    match line {
        Line::Type { .. } => true,
        Line::Press { keys } => {
            keys.iter().any(|k| submit_key(k) == Some("return"))
                || (keys.iter().any(|k| submit_key(k) == Some("space"))
                    && keys.iter().all(|k| submit_key(k) == Some("space") || k == "shift"))
        }
        Line::Hold { key } => submit_key(key).is_some(),
        _ => false,
    }
}

/// Typed text that leaves the field (Tab, backtab, Escape or another control
/// character but a line break) and then types or presses more.
fn leaves_field_then_types(line: &Line) -> bool {
    let Line::Type { text } = line else {
        return false;
    };
    let breaks = ['\n', '\r'];
    match text
        .char_indices()
        .find(|(_, ch)| ch.is_control() && !breaks.contains(ch))
    {
        Some((i, ch)) => text[i + ch.len_utf8()..]
            .chars()
            .any(|c| breaks.contains(&c) || !c.is_control()),
        None => false,
    }
}

/// Frames a pointer line can still name. Frames go out up to 4 times a
/// second and a model can think for a minute, so a click planned on any of
/// these still maps (public #2741). The input backend can also check whether
/// the target under a point is still the one from the frame (`Input::check_frame`).
pub const KEEP_FRAMES: usize = 256;
/// Frames keys and text into a password field may still name: the newest 16,
/// as before KEEP_FRAMES was raised. Credentials are only typed against a
/// frame the user just saw.
pub const SECRET_KEEP_FRAMES: usize = 16;
const KEEP_TABLES: usize = 8;
/// How long after a command a focus read is sent again: the brain counts a
/// `client.state` focus only once it arrives 1.2 s after a line that may
/// have moved focus (`FOCUS_REPORT_LAG_S` in server/dispatch.py), plus room
/// for the result to reach it.
pub const FOCUS_SETTLE: Duration = Duration::from_millis(1500);

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// A posted line's `observed` with its typed-text read-back (public #3454):
/// `verified: true` when a fresh read showed the text, `verified: false` and
/// `unverified: <reason>` when the text went out but nothing showed that it
/// arrived. Absent when the line typed nothing the backend reads back.
fn typed_observed(mut observed: Value, check: Option<TypedCheck>) -> Value {
    match check {
        Some(TypedCheck::Verified) => observed["verified"] = json!(true),
        Some(TypedCheck::Unverified(why)) => {
            observed["verified"] = json!(false);
            observed["unverified"] = json!(why);
        }
        None => {}
    }
    observed
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

/// Pending interactive confirmation awaiting `APPROVE <id>` / `DENY <id>`
/// (or expiry) in a stdin-driven client session.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PendingConfirm {
    pub confirm_id: String,
    pub summary: String,
    pub deadline: Instant,
}

fn sanitize_overlay_token(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join("_")
}

fn sanitize_overlay_summary(text: &str) -> String {
    let single: String = text
        .chars()
        .map(|ch| if ch.is_control() { ' ' } else { ch })
        .collect();
    single.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Format a `confirm.request` as a single-line `OVERLAY_CONFIRM` event.
fn overlay_confirm_line(confirm_id: &str, timeout_s: u64, summary: &str) -> String {
    let id = sanitize_overlay_token(confirm_id);
    let clean = sanitize_overlay_summary(summary);
    let body = if clean.is_empty() {
        "confirm action"
    } else {
        &clean
    };
    format!("OVERLAY_CONFIRM {id} {timeout_s} {body}")
}

/// Format a resolved/expired confirmation as `OVERLAY_CONFIRM_CLEAR`.
fn overlay_confirm_clear_line(confirm_id: &str) -> String {
    format!("OVERLAY_CONFIRM_CLEAR {}", sanitize_overlay_token(confirm_id))
}

/// Only the bridge and this client know the stdout token. The brain
/// correlates its evidence with the ordinary input envelope ID instead.
struct Workflow {
    token: String,
    input_id: Option<u64>,
    acted: bool,
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    workflow: Option<Workflow>,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    /// Start of the last successful grab, invalidated by input or a failed capture.
    reusable_frame: Option<Instant>,
    target_epoch: u64,
    active_window: Option<String>,
    active_tab: Option<String>,
    destination_repaint: bool,
    benchmark_target: Option<(u64, u32)>,
    /// Only ax.query needs the mask, and it always uses the newest frame.
    last_keep: Option<Vec<[f64; 4]>>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    /// The last table sent, its gate-only rows (`privacy::gate_table`), and
    /// the frame size: the same again goes out as `unchanged`.
    last_table: Option<(Vec<AxElement>, Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Return to the stdin loop between full-screen Drive commands for spoken stop.
    pub(crate) interruptible_drive: bool,
    /// Successful actions awaiting repaint scheduling (public #549).
    repaint_actions: u8,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// The last pixel click this client posted, with the frame it was in:
    /// a password field under it has focus for the `type` after it.
    clicked: Option<((i64, i64), Mapping)>,
    /// The last element line acted on a password field (`focus #N`,
    /// `press #N`, a confirmed `type #N`).
    secure_focus: bool,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// The id of the last command this client ran (`ax_focus.after_cmd`).
    last_ran: Option<String>,
    /// When it ran, and whether the focus read since was sent once that long
    /// ago that the brain counts it (`FOCUS_SETTLE`).
    last_ran_at: Option<Instant>,
    focus_settled: bool,
    /// The `ax_focus` of the last `client.state` sent (None: none, as before
    /// the first report).
    reported_focus: Option<AxFocus>,
    /// What [`Client::keep_alive`] read and did not act on, oldest first;
    /// `pump` hands it over before reading the socket again.
    unread: VecDeque<Result<Incoming, String>>,
    /// The hold reported in `client.state` while the Private-mode target has
    /// no window on screen: the reason and since when (public #3401).
    frames_held: Option<(String, f64)>,
    /// Optional overlay sink for `x-draw` lines. Only attached when the
    /// client draws (the Windows overlay), so sessions without one behave as
    /// before and do not advertise the `draw` capability.
    draw_sink: Option<Box<dyn DrawSink>>,
    /// Interactive confirmation mode for stdin-driven clients (off by default).
    interactive_confirm: bool,
    /// Confirmation waiting for `APPROVE <id>` / `DENY <id>` or expiry.
    pending_confirm: Option<PendingConfirm>,
    /// Queued `OVERLAY_CONFIRM` / `OVERLAY_CONFIRM_CLEAR` lines for the runner.
    overlay_events: Vec<String>,
}

/// Format a `BrainEvent::Say` payload as a single-line `OVERLAY_SAY` entry.
fn overlay_say_line(text: &str) -> Option<String> {
    let single = text.replace(['\r', '\n'], " ");
    let trimmed = single.trim();
    (!trimmed.is_empty()).then(|| format!("OVERLAY_SAY {trimmed}"))
}

// Only the opt-in disposable browser harness restricts system shortcuts.
// The native Windows backend independently checks HWND, PID and creation time.
fn bench_shortcut_allowed(line: &Line) -> bool {
    match line {
        Line::Press { keys } => match keys.as_slice() {
            [key] => matches!(
                key.as_str(),
                "escape" | "backspace" | "delete" | "forwarddelete" | "return"
                    | "up" | "down" | "left" | "right" | "space" | "tab"
                    | "1" | "2" | "3" | "4" | "5" | "6" | "7"
            ),
            [modifier, key] => modifier == "control" && matches!(key.as_str(), "l" | "t" | "a" | "z"),
            _ => false,
        },
        Line::Hold { key } => key.starts_with("mouse"),
        _ => true,
    }
}

/// Format a posted pointer line as an `OVERLAY_POINTER` or `OVERLAY_CLICK`
/// entry using the mapped desktop virtual-screen coordinates from `events`.
fn overlay_pointer_line(line: &Line, events: &[plan::PlannedEvent]) -> Option<String> {
    // Optional trailing labels are ignored by older overlays. Only describe the
    // operation, never include typed content or a private field's value.
    let (verb, action) = match line {
        Line::Click { .. } => ("OVERLAY_CLICK", "Clicking"),
        Line::Double { .. } => ("OVERLAY_CLICK", "Double-clicking"),
        Line::Move { .. } => ("OVERLAY_POINTER", "Moving"),
        Line::Scroll { .. } => ("OVERLAY_POINTER", "Scrolling"),
        Line::Drag { .. } => ("OVERLAY_POINTER", "Dragging"),
        _ => return None,
    };
    let (sx, sy) = events.iter().rev().find_map(|e| match e {
        plan::PlannedEvent::MouseMove { x, y } => Some((x.round() as i64, y.round() as i64)),
        _ => None,
    })?;
    Some(format!("{verb} {sx} {sy} {action}"))
}

/// Format the start point of a `Drag` line as `OVERLAY_POINTER` so Pip's
/// drop flies to the drag origin before sweeping to the drag destination.
fn overlay_drag_start_line(line: &Line, events: &[plan::PlannedEvent]) -> Option<String> {
    if !matches!(line, Line::Drag { .. }) {
        return None;
    }
    let (sx, sy) = events.iter().find_map(|e| match e {
        plan::PlannedEvent::MouseMove { x, y } => Some((x.round() as i64, y.round() as i64)),
        _ => None,
    })?;
    Some(format!("OVERLAY_POINTER {sx} {sy} Dragging"))
}

/// Format an accessibility element action (`press #N`, `type #N`, `focus #N`)
/// as `OVERLAY_CLICK` or `OVERLAY_POINTER` at the element's mapped virtual
/// desktop screen center so Pip's cursor visibly moves to every button/field.
fn overlay_element_line(line: &Line, el: &AxElement, m: &Mapping) -> Option<String> {
    let (verb, action) = match line {
        Line::PressElement { .. } => ("OVERLAY_CLICK", "Pressing"),
        Line::TypeElement { .. } => ("OVERLAY_POINTER", "Typing"),
        Line::FocusElement { .. } => ("OVERLAY_POINTER", "Focusing"),
        _ => return None,
    };
    let [fw, fh] = m.frame;
    if fw == 0 || fh == 0 {
        return None;
    }
    let cx = (el.x + el.w / 2).clamp(0, fw as i64 - 1);
    let cy = (el.y + el.h / 2).clamp(0, fh as i64 - 1);
    let (gx, gy) = m.to_global(cx, cy).ok()?;
    Some(format!("{verb} {} {} {action}", gx.round() as i64, gy.round() as i64))
}

/// Write a live overlay protocol line directly to stdout and flush immediately
/// so piped consumers (`voice_to_brain.py`) see it before `TASK_OK`/`TASK_ERR`.
fn emit_overlay_line(line: &str) {
    use std::io::Write;
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

/// `frames_held` while the Private-mode target has no window on screen. X11
/// and Windows list a minimized window and one on another desktop alike.
pub const WINDOW_AWAY: &str = "the window is minimized or on another desktop";

/// Messages `keep_alive` holds at most; past that it stops reading (TCP holds
/// the brain back) until `pump` catches up.
const KEEP_UNREAD: usize = 256;

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            workflow: None,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            reusable_frame: None,
            target_epoch: 0,
            active_window: None,
            active_tab: None,
            destination_repaint: false,
            benchmark_target: None,
            last_keep: None,
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            repaint_actions: 0,
            interruptible_drive: false,
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            monitor: None,
            clicked: None,
            secure_focus: false,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
            last_ran: None,
            last_ran_at: None,
            focus_settled: true,
            reported_focus: None,
            unread: VecDeque::new(),
            frames_held: None,
            draw_sink: None,
            interactive_confirm: false,
            pending_confirm: None,
            overlay_events: Vec::new(),
        }
    }

    /// Read the brain socket for up to `timeout` without acting on anything:
    /// reading is what answers the brain's keepalive pings (the WebSocket
    /// library sends the pong on its next read). What arrives is held for
    /// `pump`, so a wait outside the session loop (the consent question) keeps
    /// the session open and acts on nothing before the user said yes. Stops
    /// reading once the brain closed or the socket failed.
    pub fn keep_alive(&mut self, timeout: Duration) {
        if self.unread.len() >= KEEP_UNREAD || matches!(self.unread.back(), Some(Ok(Incoming::Closed)) | Some(Err(_))) {
            return;
        }
        match self.t.recv(timeout) {
            Ok(None) => {}
            Ok(Some(m)) => self.unread.push_back(Ok(m)),
            Err(e) => self.unread.push_back(Err(e)),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn record_action(&mut self) {
        if let Some(step) = &mut self.workflow {
            step.acted = true;
        }
        // A task can finish before its scheduled repaint. The next command
        // must not reuse the frame from before that input.
        self.reusable_frame = None;
        if self.cfg.mode == Mode::Drive || (self.binding().is_some() && self.cfg.mode == Mode::Background) {
            self.repaint_actions = self.repaint_actions.saturating_add(1);
        }
    }

    pub(crate) fn drive_batch_pending(&self) -> bool {
        self.interruptible_drive && !self.queue.is_empty()
    }

    pub(crate) fn take_repaint_actions(&mut self) -> u8 {
        std::mem::take(&mut self.repaint_actions)
    }

    pub(crate) fn has_fresh_frame(&self, now: Instant) -> bool {
        self.reusable_frame
            .is_some_and(|at| now.duration_since(at) < Duration::from_millis(250))
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn full_drive(&self) -> bool {
        self.cfg.mode == Mode::Drive && self.binding().is_none()
    }

    pub(crate) fn target_reply(&mut self, request_id: String, text: String) -> Result<(), String> {
        self.send(ev::TARGET_REPLY, &json!({ "request_id": request_id, "text": text }))
    }

    pub(crate) fn take_destination_repaint(&mut self) -> bool {
        std::mem::take(&mut self.destination_repaint)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if self.full_drive() {
            capabilities.push("desktop.targets.v1".into());
        }
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        if self.draw_sink.is_some() {
            // Only clients with an overlay to draw on advertise `draw`; the
            // default (no sink: --fake, Linux) keeps the previous capabilities.
            capabilities.push("draw".to_string());
        }
        if self.workflow.is_some() {
            capabilities.push("pip.workflow".to_string());
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let Some(index) = displays.iter().position(|d| d.id == self.cfg.scope.display())
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        // No arithmetic that can panic (public #3210): a huge timeout does
        // not overflow the deadline, and the time left is zero, not a panic,
        // when the deadline passes between the check and the subtraction.
        let deadline = deadline_after(timeout);
        let left = || deadline.saturating_duration_since(Instant::now());
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(left()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(left()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))?;
        if let Some(step) = &mut self.workflow {
            step.input_id = Some(self.ids);
            step.acted = false;
        }
        Ok(())
    }

    /// Switch active capture to another monitor (full-screen single-monitor mode only).
    /// Emits `OVERLAY_MONITOR` and clears stale frames so the next capture targets that screen.
    pub fn switch_display(&mut self, display: u32) -> Result<Option<[f64; 4]>, String> {
        let CaptureScope::FullScreen { display: current } = self.cfg.scope else {
            return Err("cannot switch monitors in --private mode".into());
        };
        self.b.capture.refresh();
        let Some(bounds) = self.b.capture.display_bounds(display) else {
            return Ok(None);
        };
        if current != display {
            self.reset_destination(display, bounds);
        }
        Ok(Some(bounds))
    }

    fn reset_destination(&mut self, display: u32, bounds: [f64; 4]) {
        self.b.capture.invalidate_streams();
        self.active_window = None;
        self.active_tab = None;
        self.target_epoch += 1;
        self.destination_repaint = true;
        self.cfg.scope = CaptureScope::FullScreen { display };
        self.guard = FrameGuard::new(&self.cfg.scope);
        self.frames.clear();
        self.reusable_frame = None;
        self.overlay_events.push(format!(
            "OVERLAY_MONITOR {:.0} {:.0} {:.0} {:.0}",
            bounds[0], bounds[1], bounds[2], bounds[3]
        ));
    }

    /// Search all monitors for a window matching `query`; if found on another monitor
    /// (in full-screen single-monitor mode), switch capture there and emit `OVERLAY_MONITOR`.
    pub fn find_and_focus_display(&mut self, query: &str) -> Result<Option<(u32, String, bool)>, String> {
        let CaptureScope::FullScreen { display: current } = self.cfg.scope else {
            return Err("cannot switch monitors in --private mode".into());
        };
        self.b.capture.refresh();
        let Some((display, label)) = self.b.capture.find_window_display(query) else {
            return Ok(None);
        };
        let moved = display != current;
        if moved {
            self.switch_display(display)?;
        }
        Ok(Some((display, label, moved)))
    }

    pub fn send_live_start(&mut self, provider: Option<String>, speak: bool) -> Result<(), String> {
        let mut data = serde_json::Map::new();
        if let Some(p) = provider.filter(|s| !s.trim().is_empty()) {
            data.insert("provider".into(), json!(p));
        }
        if speak {
            data.insert("speak".into(), json!(true));
        }
        self.send(ev::LIVE_START, &serde_json::Value::Object(data))
    }

    pub fn send_live_stop(&mut self) -> Result<(), String> {
        self.send(ev::LIVE_STOP, &json!({}))
    }

    pub fn send_audio_in(&mut self, pcm16: &[u8]) -> Result<(), String> {
        if pcm16.is_empty() {
            return Ok(());
        }
        if !pcm16.len().is_multiple_of(2) {
            return Err("invalid PCM16 audio chunk (odd byte length)".into());
        }
        self.ids += 1;
        let seq = (self.ids & 0xFFFF_FFFF) as u32;
        let frame = media::encode(media::MediaKind::AudioIn, self.now(), seq, pcm16);
        self.t.send_binary(frame)
    }

    pub(crate) fn enable_workflow(&mut self, token: String) {
        if token.len() == 32 && token.bytes().all(|b| b.is_ascii_hexdigit()) {
            self.workflow = Some(Workflow {
                token,
                input_id: None,
                acted: false,
            });
        }
    }

    pub(crate) fn workflow_enabled(&self) -> bool {
        self.workflow.is_some()
    }

    fn invalidate_step(&mut self) {
        if let Some(step) = &mut self.workflow {
            step.input_id = None;
        }
    }

    /// The `OVERLAY_SAY` line for a finished task's last note (its `done`
    /// summary), unless the brain already said the same trimmed words.
    pub(crate) fn task_done_say_line(&self, task: &TaskUpdated) -> Option<String> {
        if task.state != "done" {
            return None;
        }
        let line = overlay_say_line(task.notes.last()?)?;
        if self
            .said
            .iter()
            .any(|s| overlay_say_line(s).as_deref() == Some(line.as_str()))
        {
            return None;
        }
        Some(line)
    }

    /// Called only for the request's own terminal update. Evidence from the
    /// brain is necessary even after successful input or a local read-back.
    pub(crate) fn workflow_marker(&self, task: &TaskUpdated) -> Option<String> {
        let step = self.workflow.as_ref()?;
        if task.state != "done"
            || task.origin.as_deref() != Some("user")
            || task.verified_input_id.as_deref()? != event_id(step.input_id?)
            || !step.acted
            || self.cfg.mode.posts_nothing()
            || self.stopped
            || self.pending_confirm.is_some()
            || !self.queue.is_empty()
            || self
                .results
                .iter()
                .any(|r| !r.ok || r.observed.as_ref().is_some_and(|o| o["verified"] == false))
        {
            return None;
        }
        Some(format!("TASK_VERIFIED {}", step.token))
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        self.reusable_frame = None;
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let mut plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                // Tell the brain at once: its last picture is old now. Its
                // settle waits 1.5 s after an action and the next turn
                // starts right after, so a later report came too late for
                // a window minimized just after a press (public #3401).
                if self.frames_held.is_none() {
                    self.frames_held = Some((WINDOW_AWAY.into(), self.now()));
                    let held = self.b.input.held();
                    self.send_state(held, Point { x: 0.0, y: 0.0 }, None)?;
                }
                return Ok(false);
            }
        };
        if self.cfg.hide_password_managers {
            // Read before the grab; the backend reads again after it (CapturePlan::hidden_after_grab).
            plan.hide = privacy::hidden_rects(
                &self.b.capture.password_manager_windows_for(plan.target_pid),
                plan.region,
            );
            plan.hide_password_managers = true;
        }
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let grab_started = Instant::now();
        let captured = grab_started.duration_since(self.started).as_secs_f64();
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        if self.frames_held.take().is_some() {
            // The clear goes out before the frame: the brain counts only
            // frames that arrive after it as fresh.
            let held = self.b.input.held();
            self.send_state(held, Point { x: 0.0, y: 0.0 }, None)?;
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
        };
        let mut meta = json!(meta);
        if self.full_drive() {
            meta["layout_epoch"] = json!(self.b.capture.layout_epoch());
            meta["target_epoch"] = json!(self.target_epoch);
            if let Some(id) = &self.active_window {
                meta["window_id"] = json!(id);
            }
            if let Some(id) = &self.active_tab {
                meta["tab_id"] = json!(id);
            }
        }
        self.send(ev::FRAME_META, &meta)?;
        self.destination_repaint = false;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        self.last_keep = plan.keep;
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if self.checks_frame_layout() {
            let oldest = self.frames.front().map_or(seq, |(s, _)| *s);
            self.b.input.frame_sent(seq, oldest);
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        }
        self.reusable_frame = Some(grab_started);
        self.repaint_actions = 0;
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        self.report_focus(&tree, target)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        let offscreen = privacy::gate_table(&tree, target, size, &elements);
        if self.last_table.as_ref() == Some(&(elements.clone(), offscreen.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    app: None,
                    covered: None,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                    offscreen: None,
                    read_t: None,
                    menu_bar: None,
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), offscreen.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                app: None,
                covered: None,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
                offscreen: (!offscreen.is_empty()).then_some(offscreen),
                // Not stamped here: the brain then pairs as before.
                read_t: None,
                menu_bar: None,
            },
        )
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        self.expire_confirm()?;
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = match self.wake {
            Some(t) => timeout.min(left(t)),
            None if self.drive_batch_pending() => Duration::ZERO,
            None => timeout,
        };
        let incoming = match self.unread.pop_front() {
            Some(unread) => Some(unread?),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(bytes)) => {
                if let Ok((media::MediaKind::VoiceOut, _, _, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                {
                    self.overlay_events.push(format!("VOICE_OUT {}", encode_base64(payload)));
                }
                return Ok(None);
            }
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let (session, event) = BrainEvent::parse_with_session(&text)?;
        // Input IDs are unique only within a session. Neither an action
        // nor its verdict may cross a session boundary.
        if session.is_none() || session != self.session || matches!(event, BrainEvent::SessionCreated(_)) {
            self.invalidate_step();
        }
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::DesktopQuery(q) => {
                let mut data = if self.full_drive() {
                    self.b.capture.desktop_targets(q.include_tabs).ok()
                } else {
                    None
                }
                .unwrap_or_else(|| {
                    json!({
                        "layout_epoch": 0, "revision": 0, "foreground_window_id": null, "displays": [], "windows": []
                    })
                });
                data["query_id"] = json!(q.query_id);
                data["capture_display"] = json!(self.cfg.scope.display());
                self.send(ev::CLIENT_TARGETS, &data)?;
            }
            BrainEvent::TargetChoice(tc) => {
                self.overlay_events.push(format!(
                    "TARGET_CHOICE {} {}",
                    sanitize_overlay_token(&sanitize_overlay_summary(&tc.request_id)),
                    sanitize_overlay_summary(&tc.prompt)
                ));
            }
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.clear_pending_confirm("task ended")?;
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => {
                self.said.push(s.text.clone());
                if self.draw_sink.is_some()
                    && let Some(note) = overlay_say_line(&s.text)
                {
                    emit_overlay_line(&note);
                }
            }
            BrainEvent::Error(e) => {
                self.invalidate_step();
                self.log
                    .push(without_typed_text(&format!("brain error {}: {}", e.code, e.message)));
            }
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                let auto_approve = self.cfg.auto_approve;
                let policy_approve = auto_approve || self.cfg.confirm == ConfirmPolicy::Approve;
                // The summary is the line asked about: a typed value prints as its length.
                let summary = without_typed_text(&r.summary);
                if self.interactive_confirm && !policy_approve && !self.stopped {
                    if r.countdown_s.is_finite() && r.countdown_s > 0.0 {
                        let _ = self.clear_pending_confirm("superseded")?;
                        let timeout_s = r.countdown_s.ceil() as u64;
                        let deadline = deadline_after(Duration::from_secs_f64(r.countdown_s));
                        let clean_summary = sanitize_overlay_summary(&summary);
                        self.log.push(format!("confirm pending ({timeout_s}s): {clean_summary}"));
                        self.overlay_events
                            .push(overlay_confirm_line(&r.confirm_id, timeout_s, &clean_summary));
                        self.pending_confirm = Some(PendingConfirm {
                            confirm_id: r.confirm_id.clone(),
                            summary: clean_summary,
                            deadline,
                        });
                        return Ok(());
                    }
                    self.log.push(format!("confirm false: {summary}"));
                    self.reply_confirm(r.confirm_id.clone(), false)?;
                    return Ok(());
                }
                let approved = policy_approve && !self.stopped;
                if auto_approve && approved {
                    self.log.push(format!("auto-approved: {summary}"));
                } else {
                    self.log.push(format!("confirm {:?}: {}", approved, summary));
                }
                self.reply_confirm(r.confirm_id.clone(), approved)?;
            }
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements; without one, nothing (no other app is read).
                let (elements, frame, windows) = match (self.binding(), self.frames.back()) {
                    (Some(target), Some((_, m))) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        let windows = self
                            .last_keep
                            .as_ref()
                            .map(|rects| rects.iter().map(|&r| m.mask_rect(r)).collect());
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame), windows)
                    }
                    _ => (Vec::new(), None, None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                        windows,
                        table: None,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(t) => {
                if let Some(line) = self.task_done_say_line(t) {
                    if self.draw_sink.is_some() {
                        emit_overlay_line(&line);
                    }
                    if let Some(text) = line.strip_prefix("OVERLAY_SAY ") {
                        self.said.push(text.to_string());
                    }
                }
            }
            BrainEvent::LiveState(ls) => {
                let mut parts = vec![format!("LIVE_STATE on={}", ls.on)];
                if let Some(p) = &ls.provider {
                    let clean = p.replace(['\r', '\n', ' '], "_");
                    if !clean.is_empty() {
                        parts.push(format!("provider={clean}"));
                    }
                }
                if let Some(err) = &ls.error {
                    let clean = err.replace(['\r', '\n'], " ").trim().to_string();
                    if !clean.is_empty() {
                        parts.push(format!("error={clean}"));
                    }
                }
                self.overlay_events.push(parts.join(" "));
            }
            BrainEvent::LiveTranscript(lt) => {
                let role = match lt.role {
                    freefall_protocol::brain::Speaker::User => "user",
                    freefall_protocol::brain::Speaker::Agent => "agent",
                };
                let status = if lt.is_final.unwrap_or(false) { "final" } else { "partial" };
                let clean = lt.text.replace(['\r', '\n'], " ").trim().to_string();
                if !clean.is_empty() {
                    self.overlay_events
                        .push(format!("LIVE_TRANSCRIPT {role} {status} {clean}"));
                }
            }
            BrainEvent::LiveActivity(la) => {
                let who = match la.who {
                    freefall_protocol::brain::Speaker::User => "user",
                    freefall_protocol::brain::Speaker::Agent => "agent",
                };
                let mut line = format!("LIVE_ACTIVITY {who} active={}", la.active);
                if la.interrupted == Some(true) {
                    line.push_str(" interrupted=true");
                }
                self.overlay_events.push(line);
            }
            BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if c.destination.is_none()
                && let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            let failed = !result.ok;
            self.finished.push(result);
            self.queue.pop_front();
            if !failed && self.drive_batch_pending() {
                // Give stdin a chance to drain CANCEL_TASK before the next stroke.
                break;
            }
            if failed && !self.queue.is_empty() && self.stops_batch_after(&c) {
                // A failed step in a full-screen Drive batch (or a shared
                // batch prefix) stops the rest of that batch: the user should
                // see the failure, not a pile of follow-up actions that no
                // longer make sense. A takeover seen by poll_user NACKs them
                // itself and drains the queue first.
                if self.poll_user()? == Decision::Ignore {
                    let at = self.now();
                    while let Some(remaining) = self.queue.pop_front() {
                        self.finished.push(CommandResult {
                            cmd_id: remaining.cmd_id,
                            ok: false,
                            at,
                            error: Some("skipped: earlier command in batch failed".into()),
                            observed: None,
                        });
                    }
                }
                break;
            }
        }
        self.send_results()
    }

    /// Whether a failed command stops the remaining queued commands: always in
    /// full-screen Drive, and otherwise only when the queue behind it shares
    /// its `<batch>:<n>`-style prefix. Bound/Background/DryRun batches keep
    /// their per-line results so a planner can react to each one separately.
    fn stops_batch_after(&self, failed: &WireCommand) -> bool {
        let full_screen_drive = self.binding().is_none()
            && self.cfg.mode == Mode::Drive
            && match failed.mode {
                Some(mode) => mode == Mode::Drive,
                None => true,
            };
        if full_screen_drive {
            return true;
        }
        let Some(prefix) = batch_prefix(&failed.cmd_id) else {
            return false;
        };
        self.queue.iter().all(|c| batch_prefix(&c.cmd_id) == Some(prefix))
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        self.benchmark_target = None;
        let mut outcome = self.run(c);
        if let (Ok(observed), Some((hwnd, display))) = (&mut outcome, self.benchmark_target) {
            observed["target_hwnd"] = json!(hwnd);
            observed["target_display"] = json!(display);
        }
        self.last_ran = Some(c.cmd_id.clone());
        self.last_ran_at = Some(Instant::now());
        self.focus_settled = false;
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        if let Some(value) = &c.destination {
            if !self.full_drive() {
                return Err("destination requires full-screen Drive".into());
            }
            safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, false)?;
            let dest: Destination =
                serde_json::from_value(value.clone()).map_err(|e| format!("invalid destination: {e}"))?;
            self.b.capture.refresh();
            let epoch = self.b.capture.layout_epoch();
            if dest.layout_epoch.is_some_and(|e| e != epoch) {
                return Err("stale layout_epoch".into());
            }
            // Even a failed foreground/tab verification may have changed the desktop.
            let mut observed = self.b.capture.destination(&dest).inspect_err(|_| {
                self.frames.clear();
                self.reusable_frame = None;
                self.active_window = None;
                self.active_tab = None;
                self.destination_repaint = true;
                self.b.capture.invalidate_streams();
            })?;
            let display = observed["display"]
                .as_u64()
                .and_then(|n| u32::try_from(n).ok())
                .ok_or("unknown display")?;
            let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
            self.reset_destination(display, bounds);
            self.active_window = observed["window_id"].as_str().map(str::to_owned);
            self.active_tab = observed["tab_id"].as_str().map(str::to_owned);
            self.record_action();
            observed["via"] = json!("destination");
            observed["op"] = json!(dest.op);
            observed["layout_epoch"] = json!(epoch);
            observed["target_epoch"] = json!(self.target_epoch);
            return Ok(observed);
        }
        // Drawings are shown on the client's overlay in every mode (Guide
        // included) and never post input. Only lines parsed by the x-draw
        // parser reach the sink; without an attached sink the old command
        // handling (and its errors) is left untouched.
        if let Some(cmd) = draw::parse_draw_line(&c.line)
            && let Some(sink) = self.draw_sink.as_mut()
        {
            match &cmd.shape {
                DrawShape::Clear => sink.clear(),
                _ => sink.apply(&cmd)?,
            }
            return Ok(json!({ "via": "overlay" }));
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if std::env::var_os("FREEFALL_BENCH_WINDOWS").is_some() && !bench_shortcut_allowed(&line) {
            return Err("benchmark: shortcut outside disposable browser".into());
        }
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            if std::env::var_os("FREEFALL_BENCH_WINDOWS").is_some() {
                self.benchmark_target = self.b.input.benchmark_target(self.cfg.mode);
            }
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        let mapping = if plan::needs_mapping(&line) {
            let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
            let mapping = self
                .frames
                .iter()
                .find(|(s, _)| *s == seq)
                .map(|(_, m)| *m)
                .ok_or("no_frame_mapping")?;
            Some(mapping)
        } else {
            None
        };
        let events = match mapping {
            Some(mapping) => plan::plan(&line, &mapping)?,
            None => plan::plan_unmapped(&line)?,
        };
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        // Inside a full-screen Drive command batch (e.g. click to focus canvas
        // followed by drawing strokes), command #0 intentionally changes window
        // focus/popups; only validate the pre-batch layout on command #0 (or on
        // private/single commands) so subsequent strokes don't trip stale_target.
        let mid_fullscreen_batch = self.binding().is_none()
            && self.cfg.mode == Mode::Drive
            && c.cmd_id
                .rsplit_once('_')
                .and_then(|(prefix, idx)| {
                    (prefix.starts_with('b') && idx.parse::<usize>().ok().is_some_and(|n| n > 0)).then_some(())
                })
                .is_some();
        if mapping.is_some()
            && self.checks_frame_layout()
            && !mid_fullscreen_batch
            && let Some(seq) = c.frame_seq.or(c.seq)
        {
            // A mapped pointer command may name a frame up to KEEP_FRAMES old.
            self.b.input.check_frame(seq, &events)?;
        }
        // Fail closed: typing into a password field needs the user's yes on
        // this very line, whatever the brain could name. Nothing is typed;
        // the brain asks and sends the line again with `confirmed`.
        // Return submits the field and Space presses what has focus, so they
        // need the yes too; text that leaves the field with Tab and goes on
        // lands in a field this read never saw, so it needs one whatever the
        // focus (found in review).
        // On a frame this client no longer holds (or none named), those
        // lines stay refused even with the yes, as before keys and text ran
        // without their frame: credentials are only typed against the frame
        // the user saw. Keys and text into any other field still run.
        // Only the newest SECRET_KEEP_FRAMES count here, however many frames
        // pointer lines may name.
        let frame_retained = c.frame_seq.or(c.seq).is_some_and(|seq| {
            self.frames
                .iter()
                .rev()
                .take(SECRET_KEEP_FRAMES)
                .any(|(s, _)| *s == seq)
        });
        let unbridled_drive =
            self.cfg.auto_approve && self.cfg.mode == Mode::Drive && self.binding().is_none();
        if !unbridled_drive
            && mapping.is_none()
            && !frame_retained
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err("no_frame_mapping".into());
        }
        if !unbridled_drive
            && c.confirmed != Some(true)
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err(privacy::SECURE_FIELD.into());
        }
        let emit_pointer = self.draw_sink.is_some() && matches!(self.cfg.mode, Mode::Background | Mode::Drive);
        if emit_pointer {
            if let Some(note) = overlay_drag_start_line(&line, &events) {
                emit_overlay_line(&note);
            } else if !matches!(line, Line::Drag { .. })
                && let Some(note) = overlay_pointer_line(&line, &events)
            {
                emit_overlay_line(&note);
            }
        }
        let via = self.post(&c.cmd_id, &events, target)?;
        if emit_pointer
            && matches!(line, Line::Drag { .. })
            && let Some(note) = overlay_pointer_line(&line, &events)
        {
            emit_overlay_line(&note);
        }
        if !matches!(
            line,
            Line::Move { .. } | Line::Release { .. } | Line::Scroll { dx: 0, dy: 0, .. }
        ) {
            self.record_action();
        }
        match line {
            Line::Click { x, y, .. } | Line::Double { x, y } => {
                self.clicked = Some(((x, y), mapping.expect("click requires a frame mapping")));
                self.secure_focus = false;
            }
            _ => {}
        }
        Ok(typed_observed(json!({ "via": via }), self.b.input.take_typed_check()))
    }

    /// Windows also validates the bound window's geometry in private mode.
    fn checks_frame_layout(&self) -> bool {
        if self.binding().is_some() {
            self.cfg.platform.as_deref() == Some("windows") && matches!(self.cfg.mode, Mode::Drive | Mode::Background)
        } else {
            self.cfg.mode == Mode::Drive
        }
    }

    fn post(
        &mut self,
        cmd_id: &str,
        events: &[plan::PlannedEvent],
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if std::env::var_os("FREEFALL_BENCH_WINDOWS").is_some() {
            self.benchmark_target = self.b.input.benchmark_target(self.cfg.mode);
        }
        self.b.input.post(events, self.cfg.mode, target).inspect_err(|e| {
            // Part of the events may have gone out: let go of anything
            // the agent still holds before reporting the failure.
            let released = self.release_input();
            if !released.is_empty() {
                self.log.push(format!("released after a failed post: {released:?}"));
            }
            if self.cfg.platform.as_deref() == Some("windows")
                && self.cfg.mode == Mode::Background
                && e == "off_target_window"
                && let Some(hint) = refusal_hint(events)
            {
                self.refusals.push(InputRefusal {
                    cmd_id: cmd_id.to_string(),
                    hint,
                });
            }
        })
    }

    /// Whether keys would land in a password field of the bound target: the
    /// last element line focused one, it has keyboard focus, or the last
    /// click landed in one. Reads roles, frames and focus only (no value).
    /// Fails closed: a read that fails (a timeout, a dead bus) or no frame
    /// to read it for counts as a password field. Without a target nothing
    /// is read (no other app's tree): Background needs a target, and this
    /// client refuses Drive, so it counts as one too.
    fn types_into_secure(&mut self) -> bool {
        if self.secure_focus {
            return true;
        }
        let Some(target) = self.binding() else {
            return true;
        };
        let (clicked, m) = match self.clicked {
            Some((p, m)) => (Some(p), m),
            None => match self.frames.back() {
                Some((_, m)) => (None, *m),
                None => return true,
            },
        };
        match self.b.ax.tree(target, m.region, m.frame) {
            Ok(tree) => privacy::types_into_secure(&tree, target, clicked),
            Err(e) => {
                self.log
                    .push(format!("focus read failed, counted as a password field: {e}"));
                true
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.invalidate_step();
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Attach an optional overlay sink for `x-draw` lines. Must be called
    /// before [`Client::start`] so `session.create` advertises the `draw`
    /// capability. When attached, parsed draw lines are applied to the sink
    /// and acknowledged with `observed.via = "overlay"`; they never post input.
    /// A single user Esc clears the sink.
    pub fn set_draw_sink(&mut self, sink: Box<dyn DrawSink>) {
        self.draw_sink = Some(sink);
    }

    /// Whether a draw sink (overlay) is attached.
    pub fn has_draw_sink(&self) -> bool {
        self.draw_sink.is_some()
    }

    /// Enable interactive confirmation prompts for stdin-driven clients.
    ///
    /// Has no effect when `cfg.auto_approve` or `ConfirmPolicy::Approve` is set.
    pub fn set_interactive_confirm(&mut self, enabled: bool) {
        self.interactive_confirm = enabled;
    }

    /// Active confirmation waiting for a reply, if any.
    pub fn pending_confirm(&self) -> Option<&PendingConfirm> {
        self.pending_confirm.as_ref()
    }

    /// Drain queued `OVERLAY_CONFIRM` / `OVERLAY_CONFIRM_CLEAR` lines.
    pub fn take_overlay_events(&mut self) -> Vec<String> {
        std::mem::take(&mut self.overlay_events)
    }

    fn reply_confirm(&mut self, confirm_id: String, approved: bool) -> Result<(), String> {
        if !approved {
            self.invalidate_step();
        }
        self.send(ev::CONFIRM_REPLY, &ConfirmReply { confirm_id, approved })
    }

    /// Resolve a pending interactive confirmation matching `confirm_id`.
    /// Returns `Ok(true)` if matched and sent, `Ok(false)` if stale or unknown.
    pub fn resolve_confirm(&mut self, confirm_id: &str, approved: bool) -> Result<bool, String> {
        let wanted = confirm_id.trim();
        let matches = self
            .pending_confirm
            .as_ref()
            .is_some_and(|p| p.confirm_id == wanted);
        if !matches {
            return Ok(false);
        }
        let pending = self.pending_confirm.take().expect("checked above");
        self.log.push(format!("confirm {approved:?}: {}", pending.summary));
        self.overlay_events
            .push(overlay_confirm_clear_line(&pending.confirm_id));
        self.reply_confirm(pending.confirm_id, approved)?;
        Ok(true)
    }

    /// Expire the pending confirmation if its deadline has passed.
    pub fn expire_confirm(&mut self) -> Result<bool, String> {
        self.expire_confirm_at(Instant::now())
    }

    /// Expire the pending confirmation at an explicit timestamp (for tests).
    pub fn expire_confirm_at(&mut self, now: Instant) -> Result<bool, String> {
        let expired = self.pending_confirm.as_ref().is_some_and(|p| now >= p.deadline);
        if !expired {
            return Ok(false);
        }
        self.clear_pending_confirm("expired")
    }

    fn clear_pending_confirm(&mut self, reason: &str) -> Result<bool, String> {
        let Some(pending) = self.pending_confirm.take() else {
            return Ok(false);
        };
        self.log.push(format!("confirm {reason}: {}", pending.summary));
        self.overlay_events
            .push(overlay_confirm_clear_line(&pending.confirm_id));
        self.reply_confirm(pending.confirm_id, false)?;
        Ok(true)
    }

    /// Abort the currently running task while keeping the session warm and awake.
    ///
    /// Clears any pending confirmation, releases held input, NACKs queued
    /// commands with `NackScope::UserInput`, and leaves `stopped()` as `false`.
    pub fn cancel_task(&mut self) -> Result<(), String> {
        self.invalidate_step();
        self.clear_pending_confirm("cancelled")?;
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: cancelled by the user".into()),
            observed: None,
        }));
        self.log.push("task cancelled by user (session kept warm)".into());
        let nack = InputNack {
            scope: NackScope::UserInput,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app (`Notepad` is `notepad.exe`, `Calculator` is the
    /// `CalculatorApp` it is shared as). Dry-run plans it. The shared app is
    /// open while its bound process runs (the Windows client opens it at the
    /// start when it was not), so that answers `already-open` instead
    /// of a refusal the planner kept working around. Anything else: the
    /// clients have no launcher, so acting says so instead of acknowledging it.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        if let CaptureScope::Private {
            name: target, binding, ..
        } = &self.cfg.scope
        {
            if !names_app(name, target) {
                return Err("off_target_app".into());
            }
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
            }
            if self.b.probe.start_time(binding.pid) != Some(binding.start_time) {
                return Err("target_exited: target exited or its pid was reused".into());
            }
            // A live process is not enough: a Store app can stay suspended
            // with no window after it was closed (second opinion).
            let shown = self
                .b
                .capture
                .windows()
                .iter()
                .any(|w| w.owner == *binding && w.on_screen);
            if !shown {
                return Err("target_not_shown: the shared app has no window on screen".into());
            }
            return Ok(json!({ "via": "already-open" }));
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        if self.cfg.mode == Mode::Drive {
            self.b.capture.refresh();
            let outcome = self.b.capture.open_target(name)?;
            if let Some(display) = outcome.display
                && let Some(bounds) = self.b.capture.display_bounds(display)
            {
                self.reset_destination(display, bounds);
            } else {
                self.active_window = None;
                self.active_tab = None;
                self.frames.clear();
            }
            // Switching to another window or tab changes what is on screen
            // even when the display did not change: never reuse a frame from
            // before the open, the next grab must show the newly focused one.
            self.record_action();
            return Ok(json!({
                "via": "open",
                "open": outcome.kind,
                "opened_app": outcome.opened_app,
                "display": outcome.display,
            }));
        }
        Err("bad_command: this client cannot open apps or folders yet".into())
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        // A password row: every element line on it would focus it (`type #N`
        // focuses it before the keys), so in Background it is refused here,
        // before the `secure_field` check, whether or not the line carries the
        // yes: the user is never asked for a line that cannot run.
        let secure_row = current.role == privacy::SECURE_ROLE;
        if self.cfg.mode == Mode::Background && secure_row {
            return Err(privacy::SECURE_BACKGROUND_FOCUS.into());
        }
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        let emit_element_pointer = || {
            if self.draw_sink.is_some()
                && matches!(self.cfg.mode, Mode::Background | Mode::Drive)
                && let Some(note) = overlay_element_line(line, &current, &m)
            {
                emit_overlay_line(&note);
            }
        };
        let secure = current.role == privacy::SECURE_ROLE;
        if secure && let AxAction::Insert(text) = &action {
            // Never typed into without the user's yes on this line. With it:
            // AX focus, then the keys (a password field's value is never read
            // or set through accessibility).
            if c.confirmed != Some(true) {
                return Err(privacy::SECURE_FIELD.into());
            }
            emit_element_pointer();
            self.b.ax.act(target, &current, &AxAction::Focus)?;
            self.clicked = None;
            self.secure_focus = true;
            let events = plan::plan(&Line::Type { text: text.clone() }, &m)?;
            let via = self.post(&c.cmd_id, &events, Some(target))?;
            self.record_action();
            return Ok(json!({ "via": via, "element": read_back }));
        }
        emit_element_pointer();
        if std::env::var_os("FREEFALL_BENCH_WINDOWS").is_some() {
            self.benchmark_target = self.b.input.benchmark_target(Mode::Background);
        }
        let via = self.b.ax.act(target, &current, &action)?;
        // Only an action that actually focuses an element moves keyboard focus.
        // ValuePattern.SetValue (`ax-value`), AT-SPI EditableText (`ax-insert`)
        // and Invoke/Toggle/DoAction (`ax-press`) can act without moving focus
        // out of a previously clicked or focused password field.
        if secure {
            self.clicked = None;
            self.secure_focus = true;
        } else if via == "ax-focus" {
            self.clicked = None;
            self.secure_focus = false;
        }
        self.record_action();
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        // One Esc clears the drawings; Esc twice still stops everything below.
        if e.tag != safety::EVENT_TAG
            && matches!(e.kind, safety::UserEventKind::KeyDown { escape: true })
            && let Some(sink) = self.draw_sink.as_mut()
        {
            sink.clear();
        }
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts && (!self.queue.is_empty() || !self.b.input.held().is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        self.invalidate_step();
        let _ = self.clear_pending_confirm("interrupted")?;
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            ax_focus: self.reported_focus.clone(),
            frames_held: self.frames_held.as_ref().map(|(why, _)| why.clone()),
            frames_held_since: self.frames_held.as_ref().map(|(_, since)| *since),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// Tell the brain what has keyboard focus in the bound target, read from
    /// the tree of the frame just captured: `client.state` `ax_focus` with the
    /// element's role and name, never its value, and `after_cmd`, the last
    /// command run before the read (the brain ignores a report older than a
    /// line that may have moved focus). Sent when it changed, and once more
    /// on the first frame `FOCUS_SETTLE` after the last command: the brain
    /// does not count a report that arrives sooner after a line that may have
    /// moved focus, and would never get a later one. Without it the
    /// gate cannot tell what Space or Return would press, so every typed
    /// space asked and a headless client refused it (public #3003, #1966).
    /// A report without `ax_focus` (nothing of the target has focus) clears
    /// the brain's last one. The pointer is not tracked here: it is sent as
    /// (0, 0), which the brain does not read (a request's pointer comes with
    /// the request).
    fn report_focus(&mut self, tree: &[AxNode], target: TargetBinding) -> Result<(), String> {
        let focus = privacy::focused_element(tree, target).map(|(role, title)| AxFocus {
            role,
            title,
            context: None,
            after_cmd: self.last_ran.clone(),
            bundle: None,
        });
        let settled = self.last_ran_at.is_none_or(|t| t.elapsed() >= FOCUS_SETTLE);
        let resend = !self.focus_settled && settled && focus.is_some();
        if self.reported_focus == focus && !resend {
            return Ok(());
        }
        self.reported_focus = focus;
        self.focus_settled = settled;
        let held = self.b.input.held();
        self.send_state(held, Point { x: 0.0, y: 0.0 }, None)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

/// The shared prefix of cmd_ids from one batch (`<batch>:<n>`, `<batch>#<n>`,
/// `<batch>|<n>`), when the id carries one. Plain serial ids (`c_0001`, `c1`)
/// have none: their batches cannot be recognized from the id alone.
fn batch_prefix(cmd_id: &str) -> Option<&str> {
    for (idx, ch) in cmd_id.char_indices() {
        if matches!(ch, ':' | '#' | '|') && idx > 0 && idx + ch.len_utf8() < cmd_id.len() {
            return Some(&cmd_id[..idx]);
        }
    }
    None
}

fn encode_base64(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let b0 = chunk[0] as usize;
        let b1 = chunk.get(1).copied().unwrap_or(0) as usize;
        let b2 = chunk.get(2).copied().unwrap_or(0) as usize;
        out.push(TABLE[b0 >> 2] as char);
        out.push(TABLE[((b0 & 0x03) << 4) | (b1 >> 4)] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((b1 & 0x0f) << 2) | (b2 >> 6)] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[b2 & 0x3f] as char);
        } else {
            out.push('=');
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_typed_lines_read_back_is_named_in_observed() {
        let base = || json!({ "via": "pid-events" });
        assert_eq!(typed_observed(base(), None), base());
        assert_eq!(
            typed_observed(base(), Some(TypedCheck::Verified)),
            json!({ "via": "pid-events", "verified": true })
        );
        assert_eq!(
            typed_observed(base(), Some(TypedCheck::Unverified("read_failed"))),
            json!({ "via": "pid-events", "verified": false, "unverified": "read_failed" })
        );
    }

    #[test]
    fn an_open_names_the_shared_app_by_its_process_or_its_everyday_name() {
        // On a Windows test machine: --private CalculatorApp, and the planner wrote open "Calculator".
        assert!(names_app("Calculator", "CalculatorApp"));
        assert!(names_app("calculatrice", "CalculatorApp"));
        assert!(names_app("the Settings", "SystemSettings"));
        assert!(names_app("File Explorer", "explorer"));
        assert!(names_app("Bloc-notes", "notepad"));
        assert!(names_app("notepad.exe", "Notepad"));
        assert!(names_app(" NOTEPAD ", "notepad.exe"));
        assert!(
            names_app("Notepad", r"C:\Windows\System32\notepad.exe"),
            "--private as a path"
        );
        // Never another app, and never the other way round.
        assert!(!names_app("Calculator", "notepad"));
        assert!(!names_app("CalculatorApp", "calculator"));
        assert!(!names_app("Settings", "explorer"));
        assert!(!names_app("", "notepad"));
    }

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    // Public #3210: Client::start never panics on its deadline arithmetic.
    fn client(token: Option<&str>) -> (Client<crate::transport::MemTransport>, crate::transport::MemTransport) {
        let (transport, brain) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.owner_token = token.map(str::to_string);
        (Client::new(cfg, transport, backends), brain)
    }

    fn created(brain: &mut crate::transport::MemTransport) {
        let body = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &body))
            .unwrap();
    }

    #[test]
    fn workflow_read_back_and_escape_can_veto_a_brain_verdict() {
        let (mut c, mut brain) = client(None);
        c.cfg.mode = Mode::Drive;
        c.cfg.drive_consent = true;
        c.enable_workflow("a".repeat(32));
        created(&mut brain);
        c.start(Duration::from_secs(1)).unwrap();
        assert!(c.capture_once().unwrap());
        c.send_text("type hello").unwrap();
        let mut task = TaskUpdated {
            task_id: json!(1),
            title: "test".into(),
            origin: Some("user".into()),
            state: "done".into(),
            verified_input_id: Some(event_id(c.ids)),
            notes: Vec::new(),
        };
        let batch = json!({"cmds":[{"cmd_id":"c", "line":r#"type "hello""#, "frame_seq":1, "confirmed":true}]});
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &batch))
            .unwrap();
        c.pump(Duration::ZERO).unwrap();
        assert!(c.results[0].ok, "{:?}", c.results);
        let read_back = |check| Some(typed_observed(json!({"via":"hid-events"}), Some(check)));
        c.results[0].observed = read_back(TypedCheck::Unverified("read_failed"));
        assert!(c.workflow_marker(&task).is_none());
        c.results[0].observed = read_back(TypedCheck::Verified);
        assert!(c.workflow_marker(&task).is_some());
        let proof = task.verified_input_id.take();
        assert!(c.workflow_marker(&task).is_none(), "read-back alone cannot verify a task");
        task.verified_input_id = proof;
        for t in [1.0, 1.1] {
            c.on_user_event(UserEvent {
                kind: safety::UserEventKind::KeyDown { escape: true },
                tag: 0,
                t,
            })
            .unwrap();
        }
        assert!(c.stopped());
        assert!(c.workflow_marker(&task).is_none());
    }

    #[test]
    fn only_a_successful_capture_after_input_can_be_reused() {
        let (transport, mut brain) = crate::transport::mem_pair();
        let target = crate::runner::FAKE_TARGET;
        let (backends, h) = crate::fakes::backends(Some(target));
        let mut cfg = ClientConfig::new("freefall-windows/0.2");
        cfg.mode = Mode::Drive;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: target,
            name: "Fixture".into(),
        };
        let mut c = Client::new(cfg, transport, backends);
        created(&mut brain);
        c.start(Duration::from_secs(1)).unwrap();
        assert!(!c.has_fresh_frame(Instant::now()));
        assert!(c.capture_once().unwrap());
        let at = c.reusable_frame.unwrap();
        assert!(c.has_fresh_frame(at + Duration::from_millis(249)));
        assert!(!c.has_fresh_frame(at + Duration::from_millis(250)));
        c.record_action();
        assert_eq!(c.take_repaint_actions(), 1);
        assert!(!c.has_fresh_frame(at));
        assert!(c.capture_once().unwrap());
        h.windows.borrow_mut().clear();
        assert!(!c.capture_once().unwrap());
        assert!(!c.has_fresh_frame(Instant::now()));
        assert_eq!(*h.grabs.borrow(), 2);
    }

    #[test]
    fn open_in_full_screen_drive_clears_reusable_frame_and_switches_display() {
        use crate::backend::{Capture, Frame, OpenOutcome};
        use crate::privacy::{CapturePlan, WindowInfo};
        use std::cell::Cell;
        use std::rc::Rc;

        struct OpenCapture {
            inner: crate::fakes::FakeCapture,
            outcome_display: Rc<Cell<Option<u32>>>,
            opened: Rc<std::cell::RefCell<Vec<String>>>,
        }

        impl Capture for OpenCapture {
            fn displays(&self) -> Vec<DisplayInfo> {
                let d = &self.inner.display;
                vec![
                    d.clone(),
                    DisplayInfo {
                        id: 2,
                        width_pt: d.width_pt,
                        height_pt: d.height_pt,
                        scale: 1.0,
                        origin: [d.width_pt, 0.0],
                    },
                ]
            }
            fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
                self.displays()
                    .into_iter()
                    .find(|d| d.id == display)
                    .map(|d| [d.origin[0], d.origin[1], d.width_pt, d.height_pt])
            }
            fn windows(&self) -> Vec<WindowInfo> {
                self.inner.windows()
            }
            fn open_target(&mut self, name: &str) -> Result<OpenOutcome, String> {
                self.opened.borrow_mut().push(name.to_string());
                Ok(OpenOutcome {
                    kind: "url",
                    opened_app: "Example - Browser".into(),
                    display: self.outcome_display.get(),
                })
            }
            fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
                self.inner.grab(display, plan)
            }
        }

        let (transport, mut brain) = crate::transport::mem_pair();
        let (mut backends, _) = crate::fakes::backends(None);
        let outcome_display = Rc::new(Cell::new(Some(2u32)));
        let opened = Rc::new(std::cell::RefCell::new(Vec::new()));
        backends.capture = Box::new(OpenCapture {
            inner: crate::fakes::FakeCapture::new(),
            outcome_display: outcome_display.clone(),
            opened: opened.clone(),
        });
        let mut cfg = ClientConfig::new("freefall-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, transport, backends);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();

        assert!(c.capture_once().unwrap());
        assert!(c.reusable_frame.is_some());
        let out = c.open("https://example.com").unwrap();
        assert_eq!(out["via"], json!("open"));
        assert_eq!(c.take_repaint_actions(), 1);
        assert_eq!(out["display"], json!(2));
        assert_eq!(c.cfg.scope.display(), 2, "switched to the target display");
        assert!(c.frames.is_empty(), "old display frames were dropped");
        assert_eq!(c.reusable_frame, None, "no stale pixels after open");

        // Same display: opening another tab/window still invalidates the
        // reusable frame so the next grab shows the new foreground window.
        assert!(c.capture_once().unwrap());
        assert!(c.reusable_frame.is_some());
        let out = c.open("https://example.com/again").unwrap();
        assert_eq!(out["display"], json!(2));
        assert_eq!(c.cfg.scope.display(), 2);
        assert_eq!(c.reusable_frame, None, "cleared even without a display switch");
        assert_eq!(
            opened.borrow().as_slice(),
            ["https://example.com", "https://example.com/again"]
        );
    }

    #[test]
    fn disposable_forms_allow_plain_navigation_only() {
        for line in [
            "press Down",
            "press Enter",
            "press Up",
            "press ArrowLeft",
            "press Right",
            "press Tab",
            "press Space",
        ] {
            assert!(bench_shortcut_allowed(&lines::parse(line).unwrap()), "{line}");
        }
        for line in [
            "press alt+down",
            "press win+left",
            "press ctrl+tab",
            "press alt+space",
            "hold down",
        ] {
            assert!(!bench_shortcut_allowed(&lines::parse(line).unwrap()), "{line}");
        }
    }

    #[test]
    fn disposable_browser_blocks_system_shortcuts() {
        for line in [
            "press ctrl+l", "press ctrl+t", "press enter", "press 6", "press escape",
            "press ctrl+a", "press delete", "press del", "press backspace", "press bksp",
        ] {
            assert!(bench_shortcut_allowed(&lines::parse(line).unwrap()));
        }
        for line in ["press alt+tab", "press win+r", "press ctrl+n", "press ctrl+alt+del", "hold alt"] {
            assert!(!bench_shortcut_allowed(&lines::parse(line).unwrap()));
        }
    }

    #[test]
    fn stdin_drive_can_cancel_between_two_posts() {
        let (transport, mut brain) = crate::transport::mem_pair();
        let (backends, h) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, transport, backends);
        c.interruptible_drive = true;
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        let batch = json!({"cmds": [
            {"cmd_id": "c1", "line": "press a", "mode": "drive"},
            {"cmd_id": "c2", "line": "press b", "mode": "drive"}
        ]});
        brain.send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &batch)).unwrap();
        c.pump(Duration::ZERO).unwrap();
        assert!(c.drive_batch_pending());
        assert_eq!(c.take_repaint_actions(), 1);
        c.cancel_task().unwrap();
        assert!(!c.drive_batch_pending());
        assert!(!c.results[1].ok);
        assert_eq!(h.posted.borrow().len(), 2); // only a down/up
    }

    #[test]
    fn a_failed_command_in_a_full_screen_drive_batch_skips_the_rest() {
        let (transport, mut brain) = crate::transport::mem_pair();
        let (backends, h) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        let mut c = Client::new(cfg, transport, backends);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        while brain.recv(Duration::ZERO).unwrap().is_some() {}
        assert!(c.capture_once().unwrap());
        while brain.recv(Duration::ZERO).unwrap().is_some() {}

        let batch = json!({"cmds": [
            {"cmd_id": "c1", "line": "press a", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c2", "line": "click 10 20", "frame_seq": 9999, "mode": "drive"},
            {"cmd_id": "c3", "line": "press b", "frame_seq": 1, "mode": "drive"},
        ]});
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &batch))
            .unwrap();
        c.pump(Duration::ZERO).unwrap();
        let results = &c.results;
        assert_eq!(results.len(), 3, "{results:?}");
        assert!(results[0].ok, "{results:?}");
        assert!(!results[1].ok, "{results:?}");
        assert_eq!(results[1].error.as_deref(), Some("no_frame_mapping"));
        assert_eq!(results[1].cmd_id, "c2");
        assert!(!results[2].ok, "{results:?}");
        assert_eq!(results[2].cmd_id, "c3");
        assert_eq!(
            results[2].error.as_deref(),
            Some("skipped: earlier command in batch failed")
        );
        assert!(results[2].observed.is_none());
        assert!(c.queue.is_empty());
        let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
        assert_eq!(posted, ["key_down a", "key_up a"], "c3 never ran");
    }

    #[test]
    fn start_with_the_longest_timeout_does_not_overflow() {
        let (mut c, mut brain) = client(None);
        created(&mut brain);
        let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| c.start(Duration::MAX)));
        assert!(got.is_ok(), "start panicked on Duration::MAX");
        assert_eq!(got.unwrap().unwrap().session, "s_1");
    }

    #[test]
    fn start_with_a_passed_deadline_returns_an_error() {
        for token in [None, Some("t0ken")] {
            let (mut c, _brain) = client(token);
            let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| c.start(Duration::ZERO)));
            let err = got.expect("start panicked").expect_err("no session.created arrived");
            assert!(err.contains("no session.created"), "{err}");
        }
    }

    #[test]
    fn start_with_a_silent_brain_returns_an_error_after_its_timeout() {
        let (mut c, _brain) = client(None);
        let t0 = Instant::now();
        let err = c.start(Duration::from_millis(30)).expect_err("nothing was sent");
        assert!(err.contains("no session.created"), "{err}");
        assert!(t0.elapsed() < Duration::from_secs(5));
    }

    struct RecordingSink {
        applied: std::rc::Rc<std::cell::RefCell<Vec<crate::draw::DrawCommand>>>,
        clears: std::rc::Rc<std::cell::Cell<usize>>,
    }

    impl DrawSink for RecordingSink {
        fn apply(&mut self, cmd: &crate::draw::DrawCommand) -> Result<(), String> {
            self.applied.borrow_mut().push(cmd.clone());
            Ok(())
        }
        fn clear(&mut self) {
            self.clears.set(self.clears.get() + 1);
        }
    }

    #[allow(clippy::type_complexity)]
    fn recording_sink() -> (
        Box<dyn DrawSink>,
        std::rc::Rc<std::cell::RefCell<Vec<crate::draw::DrawCommand>>>,
        std::rc::Rc<std::cell::Cell<usize>>,
    ) {
        let applied = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let clears = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let sink = RecordingSink {
            applied: applied.clone(),
            clears: clears.clone(),
        };
        (Box::new(sink), applied, clears)
    }

    #[test]
    fn draw_capability_is_sent_only_when_a_sink_is_attached() {
        use crate::protocol::{encode, ev};
        use crate::transport::Incoming;

        fn capabilities_for(attach: bool) -> Value {
            let (transport, mut brain) = crate::transport::mem_pair();
            let brain_side = std::thread::spawn(move || {
                let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                    panic!("no session.create");
                };
                let create: Value = serde_json::from_str(&create).unwrap();
                let body = json!({"session": "s_1", "brain": "test"});
                brain
                    .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &body))
                    .unwrap();
                create["data"]["capabilities"].clone()
            });
            let (backends, _) = crate::fakes::backends(None);
            let mut c = Client::new(ClientConfig::new("freefall-test/0.1"), transport, backends);
            if attach {
                let (sink, _, _) = recording_sink();
                c.set_draw_sink(sink);
            }
            c.start(Duration::from_secs(5)).unwrap();
            brain_side.join().unwrap()
        }

        assert_eq!(capabilities_for(false), json!(["ax.query"]));
        assert_eq!(capabilities_for(true), json!(["ax.query", "draw"]));
    }

    #[test]
    fn draw_lines_route_to_the_sink_ack_as_overlay_and_never_post_input() {
        use crate::protocol::{encode, ev};

        let (transport, mut brain) = crate::transport::mem_pair();
        let (backends, h) = crate::fakes::backends(None);
        let mut c = Client::new(ClientConfig::new("freefall-test/0.1"), transport, backends);
        let (sink, applied, clears) = recording_sink();
        c.set_draw_sink(sink);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();

        let cmds = json!({"cmds": [
            {"cmd_id": "c_1", "line": "box 10 20 30 40", "mode": "guide"},
            {"cmd_id": "c_2", "line": "circle 100 100 20 \"hi\"", "mode": "guide"},
            {"cmd_id": "c_3", "line": "clear", "mode": "guide"},
        ]});
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &cmds))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(applied.borrow().len(), 2, "{:?}", applied.borrow());
        assert_eq!(clears.get(), 1);
        assert!(h.posted.borrow().is_empty(), "drawing never posts input");
        let results: Vec<_> = c.results.iter().filter(|r| r.cmd_id.starts_with("c_")).collect();
        assert_eq!(results.len(), 3, "{:?}", c.results);
        for r in results {
            assert!(r.ok, "{:?}", r.error);
            assert_eq!(
                r.observed.as_ref().and_then(|o| o.get("via")).and_then(Value::as_str),
                Some("overlay")
            );
        }

        // A single Esc clears the sink and does not stop the session.
        let esc = UserEvent {
            kind: safety::UserEventKind::KeyDown { escape: true },
            tag: 0,
            t: 0.0,
        };
        let d = c.on_user_event(esc).unwrap();
        assert_eq!(d, Decision::Ignore);
        assert_eq!(clears.get(), 2);
        assert!(!c.stopped());
    }

    #[test]
    fn overlay_say_and_pointer_lines_are_logged_for_live_overlay() {
        use crate::lines::parse;
        use crate::plan::plan;

        assert_eq!(
            overlay_say_line("  hello\nworld\r\n "),
            Some("OVERLAY_SAY hello world".into())
        );
        assert_eq!(overlay_say_line("  \r\n  "), None);

        let m = Mapping {
            region: [100.0, 200.0, 1000.0, 500.0],
            frame: [1000, 500],
        };
        let planned = |l: &str| {
            let line = parse(l).unwrap();
            let events = plan(&line, &m).unwrap();
            (line, events)
        };

        let (line, events) = planned("move 50 60");
        assert_eq!(overlay_pointer_line(&line, &events), Some("OVERLAY_POINTER 151 261 Moving".into()));
        let (line, events) = planned("click 50 60");
        assert_eq!(overlay_pointer_line(&line, &events), Some("OVERLAY_CLICK 151 261 Clicking".into()));
        let (line, events) = planned("double 50 60");
        assert_eq!(overlay_pointer_line(&line, &events), Some("OVERLAY_CLICK 151 261 Double-clicking".into()));
        let (line, events) = planned("scroll 50 60 0 120");
        assert_eq!(overlay_pointer_line(&line, &events), Some("OVERLAY_POINTER 151 261 Scrolling".into()));
        let (line, events) = planned("drag 10 20 80 90");
        assert_eq!(
            overlay_drag_start_line(&line, &events),
            Some("OVERLAY_POINTER 111 221 Dragging".into())
        );
        assert_eq!(overlay_pointer_line(&line, &events), Some("OVERLAY_POINTER 181 291 Dragging".into()));
        let (line, events) = planned(r#"type "hi""#);
        assert_eq!(overlay_pointer_line(&line, &events), None);

        // Element actions (`press #N`, `type #N`, `focus #N`) map element center
        // into virtual screen coordinates (including negative X on Display 3).
        let display3 = Mapping {
            region: [-1920.0, 190.0, 1920.0, 1080.0],
            frame: [1280, 720],
        };
        let btn = AxElement {
            n: Some(1),
            role: "button".into(),
            title: Some("Rectangle".into()),
            x: 600,
            y: 100,
            w: 80,
            h: 40,
            enabled: Some(true),
            ..AxElement::default()
        };
        // Center = (640, 120) on 1280x720 -> (-1920 + 640.5 * 1.5, 190 + 120.5 * 1.5) = (-959, 371)
        assert_eq!(
            overlay_element_line(&parse("press #1").unwrap(), &btn, &display3),
            Some("OVERLAY_CLICK -959 371 Pressing".into())
        );
        assert_eq!(
            overlay_element_line(&parse(r#"type #1 "hello""#).unwrap(), &btn, &display3),
            Some("OVERLAY_POINTER -959 371 Typing".into())
        );
        assert_eq!(
            overlay_element_line(&parse("focus #1").unwrap(), &btn, &display3),
            Some("OVERLAY_POINTER -959 371 Focusing".into())
        );

        // BrainEvent::Say pushes self.said without polluting self.log.
        let (mut c, mut b) = client(None);
        created(&mut b);
        c.start(Duration::from_secs(5)).unwrap();
        b.send_text(encode(ev::SAY, Some("s_1"), 0.0, 2, &json!({ "text": "line1\nline2" })))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(c.said, vec!["line1\nline2"]);
        assert!(c.log.is_empty(), "{:?}", c.log);
    }

    #[test]
    fn done_task_summary_is_announced_once_and_never_repeats_a_say() {
        let (transport, mut brain) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut c = Client::new(ClientConfig::new("freefall-test/0.1"), transport, backends);
        let (sink, _, _) = recording_sink();
        c.set_draw_sink(sink);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();

        // An active task's note is not spoken.
        let active = json!({"task_id": 1, "state": "active", "title": "Open Notes", "notes": ["working"]});
        brain
            .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, 2, &active))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert!(c.said.is_empty(), "{:?}", c.said);

        // A done task's last note (the planner's summary) is spoken once.
        let done = json!({"task_id": 1, "state": "done", "title": "Open Notes",
            "notes": ["instant: open", "Opened Notes, your notes are ready."]});
        brain
            .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 2.0, 3, &done))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(c.said, vec!["Opened Notes, your notes are ready."]);
        let task = match BrainEvent::parse(&encode(ev::TASK_UPDATED, Some("s_1"), 2.0, 3, &done)).unwrap() {
            BrainEvent::TaskUpdated(t) => t,
            other => panic!("{other:?}"),
        };
        assert_eq!(c.task_done_say_line(&task), None, "already announced");
        // A repeated done update with the same notes (e.g. with routine data)
        // does not speak the summary again.
        brain
            .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 3.0, 4, &done))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(c.said, vec!["Opened Notes, your notes are ready."]);

        // Words the brain already said during the task are not repeated,
        // even when trimmed or wrapped across lines differently.
        let said = json!({"text": "Already said"});
        brain
            .send_text(encode(ev::SAY, Some("s_1"), 4.0, 5, &said))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        let repeated = json!({"task_id": 2, "state": "done", "title": "Other",
            "notes": ["  Already\nsaid  "]});
        brain
            .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 5.0, 6, &repeated))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(c.said, vec!["Opened Notes, your notes are ready.", "Already said"]);

        // Empty notes or a note of only whitespace are never spoken.
        let blank = json!({"task_id": 3, "state": "done", "title": "Blank", "notes": ["  \n "]});
        brain
            .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 6.0, 7, &blank))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(c.said.len(), 2);
    }

    #[test]
    fn confirm_requests_are_auto_approved_only_when_auto_approve_is_on() {
        for (auto_approve, expected) in [(false, false), (true, true)] {
            let (transport, mut brain) = crate::transport::mem_pair();
            let (backends, _) = crate::fakes::backends(None);
            let mut cfg = ClientConfig::new("freefall-test/0.1");
            assert!(!cfg.auto_approve, "auto-approve is off by default");
            cfg.auto_approve = auto_approve;
            let mut c = Client::new(cfg, transport, backends);
            created(&mut brain);
            c.start(Duration::from_secs(5)).unwrap();
            let Some(Incoming::Text(create)) = brain.recv(Duration::from_secs(1)).unwrap() else {
                panic!("no session.create");
            };
            let create: Value = serde_json::from_str(&create).unwrap();
            assert_eq!(create["type"], ev::SESSION_CREATE);

            let request = json!({
                "confirm_id": "k_1",
                "cmd_id": "c_1",
                "summary": "press return",
                "countdown_s": 5.0,
            });
            brain
                .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 2, &request))
                .unwrap();
            let event = c.pump(Duration::from_secs(1)).unwrap();
            assert!(matches!(event, Some(BrainEvent::ConfirmRequest(_))));

            let Some(Incoming::Text(reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
                panic!("no confirm.reply");
            };
            let reply: Value = serde_json::from_str(&reply).unwrap();
            assert_eq!(reply["type"], ev::CONFIRM_REPLY);
            assert_eq!(reply["data"]["confirm_id"], "k_1");
            assert_eq!(reply["data"]["approved"], expected);
            assert_eq!(
                c.log.iter().any(|l| l.starts_with("auto-approved: ")),
                auto_approve,
                "{:?}",
                c.log
            );
        }
    }

    #[test]
    fn interactive_confirm_emits_overlay_events_and_resolves_once() {
        let (mut c, mut brain) = client(None);
        c.set_interactive_confirm(true);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap(); // session.create

        let req = json!({
            "confirm_id": "k_42",
            "cmd_id": "c_1",
            "summary": "send\nemail\tnow",
            "countdown_s": 5.0,
        });
        brain
            .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 2, &req))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();

        assert!(c.pending_confirm().is_some());
        assert_eq!(
            c.take_overlay_events(),
            vec!["OVERLAY_CONFIRM k_42 5 send email now"]
        );
        // No confirm.reply has been sent yet while waiting for user input.
        assert!(brain.recv(Duration::from_millis(20)).unwrap().is_none());

        // Mismatched id is ignored without clearing the active confirmation.
        assert!(!c.resolve_confirm("k_other", true).unwrap());
        assert!(c.pending_confirm().is_some());
        assert!(c.take_overlay_events().is_empty());

        // Matching approve sends confirm.reply and emits clear.
        assert!(c.resolve_confirm("k_42", true).unwrap());
        assert!(c.pending_confirm().is_none());
        assert_eq!(c.take_overlay_events(), vec!["OVERLAY_CONFIRM_CLEAR k_42"]);
        let Some(Incoming::Text(reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("no confirm.reply");
        };
        let reply: Value = serde_json::from_str(&reply).unwrap();
        assert_eq!(reply["type"], ev::CONFIRM_REPLY);
        assert_eq!(reply["data"]["confirm_id"], "k_42");
        assert_eq!(reply["data"]["approved"], true);

        // Duplicate reply is a no-op.
        assert!(!c.resolve_confirm("k_42", false).unwrap());
        assert!(c.take_overlay_events().is_empty());
    }

    #[test]
    fn interactive_confirm_expires_with_deny_and_clear() {
        let (mut c, mut brain) = client(None);
        c.set_interactive_confirm(true);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();

        let req = json!({
            "confirm_id": "k_exp",
            "summary": "delete file",
            "countdown_s": 2.0,
        });
        brain
            .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 2, &req))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        assert_eq!(
            c.take_overlay_events(),
            vec!["OVERLAY_CONFIRM k_exp 2 delete file"]
        );

        let deadline = c.pending_confirm().unwrap().deadline;
        assert!(!c.expire_confirm_at(deadline - Duration::from_millis(1)).unwrap());
        assert!(c.expire_confirm_at(deadline).unwrap());
        assert!(c.pending_confirm().is_none());
        assert_eq!(c.take_overlay_events(), vec!["OVERLAY_CONFIRM_CLEAR k_exp"]);

        let Some(Incoming::Text(reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("no confirm.reply");
        };
        let reply: Value = serde_json::from_str(&reply).unwrap();
        assert_eq!(reply["data"]["confirm_id"], "k_exp");
        assert_eq!(reply["data"]["approved"], false);
    }

    #[test]
    fn interactive_confirm_is_bypassed_by_auto_approve() {
        let (transport, mut brain) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.auto_approve = true;
        let mut c = Client::new(cfg, transport, backends);
        c.set_interactive_confirm(true);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();

        let req = json!({
            "confirm_id": "k_auto",
            "summary": "press return",
            "countdown_s": 5.0,
        });
        brain
            .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 2, &req))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();

        assert!(c.pending_confirm().is_none());
        assert!(c.take_overlay_events().is_empty());
        let Some(Incoming::Text(reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("no confirm.reply");
        };
        let reply: Value = serde_json::from_str(&reply).unwrap();
        assert_eq!(reply["data"]["approved"], true);
    }

    #[test]
    fn cancel_task_clears_pending_confirm_and_keeps_session_warm() {
        let (mut c, mut brain) = client(None);
        c.set_interactive_confirm(true);
        created(&mut brain);
        c.start(Duration::from_secs(5)).unwrap();
        let _ = brain.recv(Duration::from_secs(1)).unwrap();

        let req = json!({
            "confirm_id": "k_cancel",
            "summary": "submit form",
            "countdown_s": 10.0,
        });
        brain
            .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 2, &req))
            .unwrap();
        c.pump(Duration::from_secs(1)).unwrap();
        let _ = c.take_overlay_events();

        c.cancel_task().unwrap();
        assert!(!c.stopped(), "mid-task cancel must keep session warm");
        assert!(c.pending_confirm().is_none());
        assert_eq!(c.take_overlay_events(), vec!["OVERLAY_CONFIRM_CLEAR k_cancel"]);

        let Some(Incoming::Text(confirm_reply)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("no confirm.reply");
        };
        let confirm_reply: Value = serde_json::from_str(&confirm_reply).unwrap();
        assert_eq!(confirm_reply["type"], ev::CONFIRM_REPLY);
        assert_eq!(confirm_reply["data"]["approved"], false);

        let Some(Incoming::Text(nack)) = brain.recv(Duration::from_secs(1)).unwrap() else {
            panic!("no input.nack");
        };
        let nack: Value = serde_json::from_str(&nack).unwrap();
        assert_eq!(nack["type"], ev::INPUT_NACK);
        assert_eq!(nack["data"]["scope"], "user-input");
    }

    #[test]
    fn fullscreen_drive_auto_approve_allows_typing_without_secure_field() {
        for (auto_approve, expect_ok) in [(false, false), (true, true)] {
            let (transport, mut brain) = crate::transport::mem_pair();
            let (backends, _) = crate::fakes::backends(None);
            let mut cfg = ClientConfig::new("freefall-test/0.1");
            cfg.mode = Mode::Drive;
            cfg.drive_consent = true;
            cfg.auto_approve = auto_approve;
            let mut c = Client::new(cfg, transport, backends);
            created(&mut brain);
            c.start(Duration::from_secs(5)).unwrap();
            while brain.recv(Duration::ZERO).unwrap().is_some() {}
            assert!(c.capture_once().unwrap());
            while brain.recv(Duration::ZERO).unwrap().is_some() {}

            let cmds = json!({
                "cmds": [
                    {
                        "cmd_id": "b1_0",
                        "line": "type \"excalidraw.com\"",
                        "seq": 1,
                        "frame_seq": 1,
                        "mode": "drive"
                    }
                ]
            });
            brain
                .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &cmds))
                .unwrap();
            c.pump(Duration::ZERO).unwrap();

            assert_eq!(c.results.len(), 1, "expected 1 command result: {:?}", c.results);
            assert_eq!(c.results[0].ok, expect_ok, "auto_approve={auto_approve}: {:?}", c.results);
            if !expect_ok {
                assert_eq!(c.results[0].error.as_deref(), Some("secure_field"));
            }
        }
    }
}
