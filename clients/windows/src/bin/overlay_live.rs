//! Interactive live click-through overlay driven by line-based stdin commands.
//!
//! Protocol (one command per line, case-insensitive verbs):
//!   STATE asleep|awake|listening|heard [text]
//!   LEVEL <0..1>
//!   MONITOR <virtual-x> <virtual-y> <width> <height>
//!   SHOW circle|box|arrow|highlight|clear
//!   POINTER <x> <y> [action]
//!   CLICK <x> <y> [action]
//!   SAY <text>
//!   DRAW <x-draw line>
//!   DRAW_CLEAR
//!   CONFIRM <id> <seconds> <summary>
//!   CONFIRM_CLEAR [id]
//!   USAGE [summary text]
//!   DONE
//!   FAIL
//!   QUIT
//!
//! Pass `--dry-run` to execute a built-in script without opening any window.

use std::io::{self, BufRead};
use std::time::{Duration, Instant};

use freefall_client_core::draw::{DrawColor, DrawCommand, DrawShape, DrawState, parse_draw_line};
use freefall_windows::win::draw_bridge;
use freefall_windows::win::overlay::{
    OverlayColor, OverlayItem, OverlaySnapshot, TagIcon, TargetTag, VirtualBounds, primary_monitor_rect,
    virtual_to_canvas,
};

// Pip darker-purple palette (obsidian-plum glass dark mode).
const CANOPY: OverlayColor = OverlayColor::rgb(0x7C, 0x3A, 0xED);
const HOLD: OverlayColor = OverlayColor::rgb(0xFB, 0xBF, 0x24);
const LANDED: OverlayColor = OverlayColor::rgb(0x36, 0xD3, 0x99);
const SKY: OverlayColor = OverlayColor::rgb(0xA7, 0x8B, 0xFA);

const CONFIRM_MAX_SECS: f32 = 3600.0;

#[derive(Debug, Clone, PartialEq, Eq)]
enum VoiceState {
    Idle,
    Asleep,
    Awake,
    Listening,
    Heard,
    Done,
    Failed,
    Cancelled,
    Unverified,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ActiveShape {
    None,
    Circle,
    Box,
    Arrow,
    Highlight,
}

#[derive(Debug, Clone)]
struct Focus {
    point: (f32, f32), // virtual desktop coordinates
    action: String,
    guide_seq: Option<u64>,
}

#[derive(Debug, Clone)]
struct ConfirmState {
    id: String,
    summary: String,
    started_at: Instant,
    duration: Duration,
}

impl ConfirmState {
    fn remaining(&self, now: Instant) -> Duration {
        self.duration
            .saturating_sub(now.saturating_duration_since(self.started_at))
    }

    fn remaining_secs_ceil(&self, now: Instant) -> u64 {
        let remaining = self.remaining(now);
        remaining.as_secs() + u64::from(remaining.subsec_nanos() != 0)
    }

    fn is_expired(&self, now: Instant) -> bool {
        now.saturating_duration_since(self.started_at) >= self.duration
    }
}

const TRAVEL: Duration = Duration::from_millis(320);

#[derive(Debug, Clone)]
struct Motion {
    from: (f32, f32),
    to: (f32, f32),
    start: Instant,
}

impl Motion {
    fn point(&self, now: Instant) -> (f32, f32) {
        let t = (now.saturating_duration_since(self.start).as_secs_f32() / TRAVEL.as_secs_f32()).min(1.0);
        let ease = t * t * (3.0 - 2.0 * t);
        let blend = |a: f32, b: f32| a + (b - a) * ease;
        (blend(self.from.0, self.to.0), blend(self.from.1, self.to.1))
    }
}

#[derive(Debug, Clone)]
struct LiveState {
    voice: VoiceState,
    running: bool,
    shape: ActiveShape,
    draw_state: DrawState,
    confirm: Option<ConfirmState>,
    usage_text: Option<String>,
    focus: Option<Focus>,
    last_point: Option<(f32, f32)>,
    motion: Option<Motion>,
    response: Option<(String, Instant)>,
    default_target: VirtualBounds,
    last_tick: Instant,
}

impl LiveState {
    fn new(target: VirtualBounds, now: Instant) -> Self {
        Self {
            voice: VoiceState::Idle,
            running: false,
            shape: ActiveShape::None,
            draw_state: DrawState::new(),
            confirm: None,
            usage_text: None,
            focus: None,
            last_point: None,
            motion: None,
            response: None,
            default_target: target,
            last_tick: now,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
enum LiveCmd {
    State {
        state: VoiceState,
        text: Option<String>,
    },
    Level(f32),
    Monitor(VirtualBounds),
    Show(ActiveShape),
    Pointer {
        x: f32,
        y: f32,
        action: String,
    },
    Say(String),
    Draw(DrawCommand),
    DrawClear,
    Confirm {
        id: String,
        duration: Duration,
        summary: String,
    },
    ConfirmClear(Option<String>),
    Usage(Option<String>),
    Done,
    Fail,
    Quit,
}

fn parse_line(line: &str) -> Result<Option<LiveCmd>, String> {
    let trimmed = line.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return Ok(None);
    }

    let (verb, rest) = match trimmed.split_once(char::is_whitespace) {
        Some((v, r)) => (v, r.trim()),
        None => (trimmed, ""),
    };

    match verb.to_ascii_uppercase().as_str() {
        "STATE" => {
            if rest.is_empty() {
                return Err("STATE requires asleep|awake|listening|heard [text]".into());
            }
            let (kind, text_raw) = match rest.split_once(char::is_whitespace) {
                Some((k, t)) => (k, t.trim()),
                None => (rest, ""),
            };
            let state = match kind.to_ascii_lowercase().as_str() {
                "asleep" => VoiceState::Asleep,
                "awake" => VoiceState::Awake,
                "listening" => VoiceState::Listening,
                "heard" => VoiceState::Heard,
                "thinking" => VoiceState::Heard,
                _ => VoiceState::Awake,
            };
            let text = if text_raw.is_empty() {
                None
            } else {
                Some(text_raw.to_string())
            };
            Ok(Some(LiveCmd::State { state, text }))
        }
        "MONITOR" => {
            let mut parts = rest.split_whitespace();
            let mut next = || parts.next().and_then(|s| s.parse::<i32>().ok());
            if let (Some(x), Some(y), Some(width), Some(height)) = (next(), next(), next(), next())
                && parts.next().is_none()
                && width > 0 && height > 0
                && x.checked_add(width).is_some() && y.checked_add(height).is_some()
            {
                return Ok(Some(LiveCmd::Monitor(VirtualBounds { x, y, width, height })));
            }
            Err("MONITOR requires x y width height with positive dimensions".into())
        }
        "LEVEL" => {
            let level = rest
                .parse::<f32>()
                .map_err(|_| format!("invalid LEVEL value: {rest}"))?;
            Ok(Some(LiveCmd::Level(level.clamp(0.0, 1.0))))
        }
        "SHOW" => {
            let shape = match rest.to_ascii_lowercase().as_str() {
                "circle" => ActiveShape::Circle,
                "box" => ActiveShape::Box,
                "arrow" => ActiveShape::Arrow,
                "highlight" => ActiveShape::Highlight,
                "clear" | "none" => ActiveShape::None,
                other => return Err(format!("unknown SHOW shape: {other}")),
            };
            Ok(Some(LiveCmd::Show(shape)))
        }
        "POINTER" | "MOVE" | "CLICK" => {
            let mut parts = rest.split_whitespace();
            let mut coord = || {
                parts
                    .next()
                    .and_then(|v| v.parse::<f32>().ok())
                    .filter(|v| v.is_finite())
                    .ok_or_else(|| "expected finite pointer coordinates".to_string())
            };
            let (x, y) = (coord()?, coord()?);
            let label = parts.collect::<Vec<_>>().join(" ");
            let action = if !label.is_empty() {
                label
            } else if verb.eq_ignore_ascii_case("click") {
                "Clicking".into()
            } else {
                "Working".into()
            };
            Ok(Some(LiveCmd::Pointer { x, y, action }))
        }
        "SAY" | "BUBBLE" => {
            if rest.is_empty() {
                return Ok(None);
            }
            Ok(Some(LiveCmd::Say(rest.to_string())))
        }
        "DRAW" => {
            if rest.is_empty() {
                return Err("DRAW requires an x-draw command".into());
            }
            let cmd = parse_draw_line(rest).ok_or_else(|| format!("invalid DRAW command: {rest}"))?;
            Ok(Some(LiveCmd::Draw(cmd)))
        }
        "DRAW_CLEAR" => Ok(Some(LiveCmd::DrawClear)),
        "CONFIRM" => {
            let (id, after_id) = rest
                .split_once(char::is_whitespace)
                .ok_or_else(|| "CONFIRM requires <id> <seconds> <summary>".to_string())?;
            let after_id = after_id.trim();
            let (secs_raw, summary_raw) = after_id
                .split_once(char::is_whitespace)
                .ok_or_else(|| "CONFIRM requires <id> <seconds> <summary>".to_string())?;
            let secs = secs_raw
                .parse::<f32>()
                .map_err(|_| format!("invalid CONFIRM seconds: {secs_raw}"))?;
            if !secs.is_finite() || secs <= 0.0 {
                return Err(format!("CONFIRM seconds must be > 0: {secs_raw}"));
            }
            let summary = summary_raw.trim();
            if summary.is_empty() {
                return Err("CONFIRM requires a non-empty summary".into());
            }
            Ok(Some(LiveCmd::Confirm {
                id: id.to_string(),
                duration: Duration::from_secs_f32(secs.min(CONFIRM_MAX_SECS)),
                summary: summary.to_string(),
            }))
        }
        "CONFIRM_CLEAR" => {
            let id = if rest.is_empty() { None } else { Some(rest.to_string()) };
            Ok(Some(LiveCmd::ConfirmClear(id)))
        }
        "USAGE" => {
            let text = if rest.is_empty() { None } else { Some(rest.to_string()) };
            Ok(Some(LiveCmd::Usage(text)))
        }
        "DONE" => Ok(Some(LiveCmd::Done)),
        "FAIL" => Ok(Some(LiveCmd::Fail)),
        "QUIT" | "EXIT" => Ok(Some(LiveCmd::Quit)),
        other => Err(format!("unknown command: {other}")),
    }
}

fn default_draw_color(cmd: &DrawCommand) -> DrawCommand {
    let mut out = cmd.clone();
    if out.options.color.is_none() {
        out.options.color = Some(DrawColor::rgb(CANOPY.r, CANOPY.g, CANOPY.b));
    }
    out
}

fn draw_focus_point(shape: &DrawShape) -> Option<(f32, f32)> {
    match *shape {
        DrawShape::Circle {
            x,
            y,
            element: None,
            ..
        } => Some((x, y)),
        DrawShape::Box {
            x,
            y,
            w,
            h,
            element: None,
            ..
        } => Some((x + w * 0.5, y + h * 0.5)),
        DrawShape::Ellipse {
            x,
            y,
            w,
            h,
            element: None,
            ..
        } => Some((x + w * 0.5, y + h * 0.5)),
        DrawShape::Arrow {
            x2,
            y2,
            element: None,
            ..
        } => Some((x2, y2)),
        DrawShape::Step {
            x,
            y,
            element: None,
            ..
        } => Some((x, y)),
        _ => None,
    }
}

fn offset_overlay_item(item: OverlayItem, ox: f32, oy: f32) -> OverlayItem {
    if ox == 0.0 && oy == 0.0 {
        return item;
    }
    match item {
        OverlayItem::TargetTag(mut tag) => {
            tag.x += ox;
            tag.y += oy;
            tag.tail_y += oy;
            OverlayItem::TargetTag(tag)
        }
        OverlayItem::Box {
            x,
            y,
            w,
            h,
            color,
            stroke_width,
            radius,
        } => OverlayItem::Box {
            x: x + ox,
            y: y + oy,
            w,
            h,
            color,
            stroke_width,
            radius,
        },
        OverlayItem::Highlight {
            x,
            y,
            w,
            h,
            fill,
            border,
            stroke_width,
            radius,
        } => OverlayItem::Highlight {
            x: x + ox,
            y: y + oy,
            w,
            h,
            fill,
            border,
            stroke_width,
            radius,
        },
        OverlayItem::Circle {
            cx,
            cy,
            radius,
            color,
            fill,
            stroke_width,
        } => OverlayItem::Circle {
            cx: cx + ox,
            cy: cy + oy,
            radius,
            color,
            fill,
            stroke_width,
        },
        OverlayItem::Ellipse {
            cx,
            cy,
            rx,
            ry,
            color,
            fill,
            stroke_width,
        } => OverlayItem::Ellipse {
            cx: cx + ox,
            cy: cy + oy,
            rx,
            ry,
            color,
            fill,
            stroke_width,
        },
        OverlayItem::Line {
            x1,
            y1,
            x2,
            y2,
            color,
            stroke_width,
        } => OverlayItem::Line {
            x1: x1 + ox,
            y1: y1 + oy,
            x2: x2 + ox,
            y2: y2 + oy,
            color,
            stroke_width,
        },
        OverlayItem::Arrow {
            x1,
            y1,
            x2,
            y2,
            color,
            stroke_width,
            head_size,
            curved,
            label,
        } => OverlayItem::Arrow {
            x1: x1 + ox,
            y1: y1 + oy,
            x2: x2 + ox,
            y2: y2 + oy,
            color,
            stroke_width,
            head_size,
            curved,
            label,
        },
        OverlayItem::Stroke {
            points,
            color,
            stroke_width,
        } => OverlayItem::Stroke {
            points: points.into_iter().map(|(x, y)| (x + ox, y + oy)).collect(),
            color,
            stroke_width,
        },
        OverlayItem::StepBadge {
            cx,
            cy,
            number,
            radius,
            bg,
            fg,
        } => OverlayItem::StepBadge {
            cx: cx + ox,
            cy: cy + oy,
            number,
            radius,
            bg,
            fg,
        },
        OverlayItem::Label {
            x,
            y,
            text,
            fg,
            bg,
            font_size,
        } => OverlayItem::Label {
            x: x + ox,
            y: y + oy,
            text,
            fg,
            bg,
            font_size,
        },
        OverlayItem::Card {
            x,
            y,
            w,
            h,
            title,
            body,
            bg,
            border,
            fg,
        } => OverlayItem::Card {
            x: x + ox,
            y: y + oy,
            w,
            h,
            title,
            body,
            bg,
            border,
            fg,
        },
        OverlayItem::Pointer {
            x,
            y,
            radius,
            color,
        } => OverlayItem::Pointer {
            x: x + ox,
            y: y + oy,
            radius,
            color,
        },
        OverlayItem::StatusPill {
            x,
            y,
            w,
            h,
            title,
            subtitle,
            dot_color,
            border_color,
            mic_level,
        } => OverlayItem::StatusPill {
            x: x + ox,
            y: y + oy,
            w,
            h,
            title,
            subtitle,
            dot_color,
            border_color,
            mic_level,
        },
        OverlayItem::DropPointer {
            x,
            y,
            color,
            scale,
            angle_deg,
            opacity,
            pulse,
            glow,
        } => OverlayItem::DropPointer {
            x: x + ox,
            y: y + oy,
            color,
            scale,
            angle_deg,
            opacity,
            pulse,
            glow,
        },
        OverlayItem::Ripple {
            x,
            y,
            radius,
            stroke_width,
            color,
        } => OverlayItem::Ripple {
            x: x + ox,
            y: y + oy,
            radius,
            stroke_width,
            color,
        },
        OverlayItem::TrailDot {
            x,
            y,
            radius,
            color,
        } => OverlayItem::TrailDot {
            x: x + ox,
            y: y + oy,
            radius,
            color,
        },
        OverlayItem::TrailRibbon { points, color } => OverlayItem::TrailRibbon {
            points: points
                .into_iter()
                .map(|(x, y, k)| (x + ox, y + oy, k))
                .collect(),
            color,
        },
        OverlayItem::SpeechBubble {
            x,
            y,
            w,
            h,
            text,
            tail_left,
            tail_y,
            bg,
            border,
            fg,
            accent,
            show_cursor,
            opacity,
        } => OverlayItem::SpeechBubble {
            x: x + ox,
            y: y + oy,
            w,
            h,
            text,
            tail_left,
            tail_y: tail_y + oy,
            bg,
            border,
            fg,
            accent,
            show_cursor,
            opacity,
        },
    }
}

/// The overlay spans the desktop. Park on the requested display, but follow
/// virtual pointer events onto the monitor that actually contains their target.
fn monitor_for_point(point: (f32, f32), fallback: VirtualBounds) -> VirtualBounds {
    #[cfg(windows)]
    {
        use windows::Win32::Foundation::POINT;
        use windows::Win32::Graphics::Gdi::{GetMonitorInfoW, MONITOR_DEFAULTTONULL, MONITORINFO, MonitorFromPoint};
        let (x, y) = point;
        if !(fallback.x as f32..(fallback.x + fallback.width) as f32).contains(&x)
            || !(fallback.y as f32..(fallback.y + fallback.height) as f32).contains(&y)
        {
            let mut info = MONITORINFO {
                cbSize: std::mem::size_of::<MONITORINFO>() as u32,
                ..Default::default()
            };
            // SAFETY: local output buffer and a monitor handle from the same point lookup.
            unsafe {
                let mon = MonitorFromPoint(
                    POINT {
                        x: x as i32,
                        y: y as i32,
                    },
                    MONITOR_DEFAULTTONULL,
                );
                if !mon.is_invalid() && GetMonitorInfoW(mon, &mut info).as_bool() {
                    let r = info.rcMonitor;
                    return VirtualBounds {
                        x: r.left,
                        y: r.top,
                        width: r.right - r.left,
                        height: r.bottom - r.top,
                    };
                }
            }
        }
    }
    #[cfg(not(windows))]
    let _ = point;
    fallback
}

fn place_tag(
    bounds: VirtualBounds,
    monitor: VirtualBounds,
    point: Option<(f32, f32)>,
    icon: TagIcon,
    label: &str,
    detail: &str,
) -> [OverlayItem; 2] {
    let (ox, oy) = virtual_to_canvas(monitor.x as f32, monitor.y as f32, bounds);
    let (w, h) = (monitor.width as f32, monitor.height as f32);
    let (px, py) = point.map_or((w - 24.0, 68.0), |(x, y)| virtual_to_canvas(x, y, monitor));
    let (px, py) = (px.clamp(0.0, w - 1.0), py.clamp(0.0, h - 1.0));
    // Keep the hotspot clear. Rotate the entire drop around its tip so the
    // bulb and the tag stay on the same side, including at bottom corners.
    let gap = 39.0;
    let margin = 10.0;
    let room = (px.max(w - px) - gap - margin).clamp(1.0, 420.0);
    let mut tag = TargetTag::new(icon, label, detail, room, (h - 2.0 * margin).max(1.0));
    let right = point.is_some() && (px + gap + tag.w + margin <= w || px < w * 0.5);
    let down = py + 34.0 <= h;
    let (sx, sy) = (if right { 1.0 } else { -1.0 }, if down { 1.0 } else { -1.0 });
    let angle_deg = match (right, down) {
        (true, true) => 0.0,
        (false, true) => 90.0,
        (true, false) => -90.0,
        (false, false) => 180.0,
    };
    let cx = ox + px;
    let cy = oy + py;
    let bulb_y = cy + sy * 17.0;
    let left = if right { px + gap } else { px - gap - tag.w };
    let top = if point.is_none() { py } else { bulb_y - oy - tag.h * 0.5 };
    let fit = |pos: f32, space: f32| {
        let inset = margin.min(space * 0.5);
        pos.clamp(inset, space - inset)
    };
    tag.x = ox + fit(left, w - tag.w);
    tag.y = oy + fit(top, h - tag.h);
    tag.tail_left = right;
    let inset = 14.0_f32.min(tag.h * 0.5);
    tag.tail_y = bulb_y.clamp(tag.y + inset, tag.y + tag.h - inset);
    [
        OverlayItem::DropPointer {
            x: cx + sx * 4.0,
            y: cy + sy * 4.0,
            color: CANOPY,
            scale: 1.0,
            angle_deg,
            opacity: 1.0,
            pulse: 0.0,
            glow: 0.0,
        },
        OverlayItem::TargetTag(tag),
    ]
}

impl LiveState {
    fn finish(&mut self, state: VoiceState) {
        if state != VoiceState::Done {
            self.motion = None;
        }
        self.voice = state;
        self.running = false;
        self.focus = None;
    }

    fn apply_at(&mut self, cmd: LiveCmd, now: Instant) -> bool {
        let target = self.default_target;
        // A sleeping listener can still forward background transcripts and
        // late worker replies. Only a wake/listen event may restore the UI.
        if self.voice == VoiceState::Asleep
            && !matches!(
                cmd,
                LiveCmd::State {
                    state: VoiceState::Awake,
                    text: None
                } | LiveCmd::State {
                    state: VoiceState::Listening,
                    ..
                } | LiveCmd::Quit
            )
        {
            return false;
        }
        match cmd {
            LiveCmd::State { state, text } => {
                let text = text.as_deref().unwrap_or_default();
                match state {
                    VoiceState::Asleep => {
                        *self = Self::new(target, now);
                        self.voice = VoiceState::Asleep;
                    }
                    VoiceState::Heard if text.eq_ignore_ascii_case("failed") => self.finish(VoiceState::Failed),
                    VoiceState::Awake if text.eq_ignore_ascii_case("done") => self.finish(VoiceState::Done),
                    VoiceState::Awake if text.eq_ignore_ascii_case("cancelled") => {
                        self.response = None;
                        self.finish(VoiceState::Cancelled);
                    }
                    VoiceState::Awake if text.eq_ignore_ascii_case("unverified") => self.finish(VoiceState::Unverified),
                    // An approval reply is captured by the voice bridge. Keep the
                    // prompt at its target until the matching clear or expiry.
                    VoiceState::Heard | VoiceState::Listening if self.confirm.is_some() => {}
                    VoiceState::Heard => {
                        // The remainder is a user transcript, never presentation text.
                        self.motion = None;
                        self.running = text.starts_with("running:");
                        self.voice = VoiceState::Heard;
                        self.focus = None;
                        self.response = None;
                    }
                    // VAD returns to awake after each utterance, even during execution.
                    VoiceState::Awake if self.running || self.confirm.is_some() => {}
                    VoiceState::Listening => {
                        self.response = None;
                        self.finish(state);
                    }
                    _ => self.finish(state),
                }
            }
            LiveCmd::Monitor(bounds) => {
                if bounds != target {
                    // Local guide coordinates belong to the old capture monitor.
                    self.draw_state.clear();
                    self.focus = None;
                    self.last_point = None;
                    self.shape = ActiveShape::None;
                    self.motion = None;
                    self.default_target = bounds;
                }
            }
            LiveCmd::Level(_) => {} // Accepted for compatibility. No idle mic animation.
            LiveCmd::Show(shape) => {
                self.motion = None;
                self.shape = shape;
                if shape == ActiveShape::None {
                    self.draw_state.clear();
                    self.focus = None;
                } else {
                    let cx = target.x as f32 + target.width as f32 * 0.5;
                    let cy = target.y as f32 + target.height as f32 * 0.5;
                    let point = match shape {
                        ActiveShape::Circle => (cx + 68.0, cy - 68.0),
                        ActiveShape::Box => (cx + 120.0, cy - 70.0),
                        ActiveShape::Arrow => (cx + 10.0, cy - 10.0),
                        ActiveShape::Highlight => (cx + 140.0, cy - 20.0),
                        ActiveShape::None => unreachable!(),
                    };
                    self.last_point = Some(point);
                    self.focus = Some(Focus {
                        point,
                        action: "Look here".into(),
                        guide_seq: None,
                    });
                }
            }
            LiveCmd::Pointer { x, y, action } => {
                let from = self.motion.as_ref().map(|m| m.point(now))
                    .or_else(|| self.focus.as_ref().map(|f| f.point))
                    .or(self.last_point)
                    .unwrap_or((target.x as f32 + target.width as f32 - 24.0, target.y as f32 + 68.0));
                self.motion = Some(Motion { from, to: (x, y), start: now });
                self.last_point = Some((x, y));
                self.focus = Some(Focus {
                    point: (x, y),
                    action,
                    guide_seq: None,
                });
            }
            LiveCmd::Say(text) => {
                let seconds = (text.chars().count() as f32 / 14.0 + 1.5).clamp(4.0, 45.0);
                self.response = Some((text, now + Duration::from_secs_f32(seconds)));
            }
            LiveCmd::Draw(cmd) => {
                self.motion = None;
                if let Err(e) = self.draw_state.apply_at(&default_draw_color(&cmd), now) {
                    eprintln!("freefall-overlay-live: DRAW failed: {e}");
                } else if let Some((x, y)) = draw_focus_point(&cmd.shape) {
                    let label = match &cmd.shape {
                        DrawShape::Circle { label, .. }
                        | DrawShape::Box { label, .. }
                        | DrawShape::Ellipse { label, .. }
                        | DrawShape::Arrow { label, .. }
                        | DrawShape::Step { label, .. } => label.as_deref(),
                        _ => None,
                    };
                    let point = (target.x as f32 + x, target.y as f32 + y);
                    self.last_point = Some(point);
                    self.focus = Some(Focus {
                        point,
                        action: label.filter(|s| !s.is_empty()).unwrap_or("Look here").into(),
                        guide_seq: self.draw_state.entries().iter().map(|entry| entry.seq).max(),
                    });
                }
                self.clear_missing_guide();
            }
            LiveCmd::DrawClear => {
                self.draw_state.clear();
                self.clear_missing_guide();
            }
            LiveCmd::Confirm { id, duration, summary } => {
                self.motion = None;
                self.confirm = Some(ConfirmState {
                    id,
                    summary,
                    started_at: now,
                    duration,
                });
            }
            LiveCmd::ConfirmClear(filter) => {
                if filter.is_none_or(|id| self.confirm.as_ref().is_some_and(|c| c.id == id)) {
                    self.confirm = None;
                }
            }
            LiveCmd::Usage(text) => self.usage_text = text,
            LiveCmd::Done => self.finish(VoiceState::Done),
            LiveCmd::Fail => self.finish(VoiceState::Failed),
            LiveCmd::Quit => return true,
        }
        false
    }

    fn clear_missing_guide(&mut self) {
        if let Some(seq) = self.focus.as_ref().and_then(|f| f.guide_seq)
            && !self.draw_state.entries().iter().any(|e| e.seq == seq)
        {
            self.focus = None;
        }
    }

    fn next_timeout(&self, now: Instant) -> Duration {
        let mut timeout = Duration::from_millis(500);
        if let Some(m) = &self.motion
            && now < m.start + TRAVEL
        {
            timeout = Duration::from_millis(16);
        }
        if let Some(c) = &self.confirm {
            let remaining = c.remaining(now);
            let nanos = remaining.subsec_nanos();
            timeout = timeout.min(if nanos == 0 {
                remaining
            } else {
                Duration::from_nanos(nanos.into())
            });
        }
        self.draw_state
            .entries()
            .iter()
            .filter_map(|e| e.expires_at)
            .chain(self.response.as_ref().map(|(_, until)| *until))
            .fold(timeout, |t, expiry| t.min(expiry.saturating_duration_since(now)))
    }

    fn tick(&mut self, now: Instant) -> bool {
        let mut dirty = self.draw_state.expire(now) > 0;
        if let Some(m) = &self.motion {
            dirty |= self.last_tick < m.start + TRAVEL;
            if now >= m.start + TRAVEL {
                self.motion = None;
                dirty = true;
            }
        }
        self.clear_missing_guide();
        if self.response.as_ref().is_some_and(|(_, until)| now >= *until) {
            self.response = None;
            dirty = true;
        }
        if let Some(c) = &self.confirm {
            dirty |= c.remaining_secs_ceil(now) != c.remaining_secs_ceil(self.last_tick);
            if c.is_expired(now) {
                self.confirm = None;
                dirty = true;
            }
        }
        self.last_tick = now;
        dirty
    }

    fn companion(&self, bounds: VirtualBounds, target: VirtualBounds, now: Instant) -> Option<[OverlayItem; 2]> {
        let point = self.motion.as_ref().map(|m| m.point(now))
            .or_else(|| self.focus.as_ref().map(|f| f.point))
            .or(self.last_point);
        let monitor = point.map_or(target, |p| monitor_for_point(p, target));
        if let Some(c) = self.confirm.as_ref().filter(|c| !c.is_expired(now)) {
            let prompt = format!("Say “allow” or “cancel”  ·  Cancels in {}s", c.remaining_secs_ceil(now));
            return Some(place_tag(bounds, monitor, point, TagIcon::Shield, &c.summary, &prompt));
        }
        let say = self
            .response
            .as_ref()
            .filter(|(_, until)| now < *until)
            .map(|(s, _)| s.as_str());
        let (icon, label) = if let Some(f) = &self.focus {
            (TagIcon::Action, f.action.as_str())
        } else {
            match self.voice {
                VoiceState::Idle if say.is_none() => return None,
                VoiceState::Asleep => return None,
                VoiceState::Idle | VoiceState::Awake => (TagIcon::Ready, "Ready"),
                VoiceState::Listening => (TagIcon::Mic, "Listening"),
                VoiceState::Heard => (TagIcon::Thinking, "Thinking"),
                VoiceState::Done => (TagIcon::Done, "Done"),
                VoiceState::Failed => (TagIcon::Error, "Couldn't finish"),
                VoiceState::Cancelled => (TagIcon::Cancelled, "Cancelled"),
                VoiceState::Unverified => (TagIcon::Error, "Couldn't verify"),
            }
        };
        let mut detail = String::new();
        let (icon, label) = match (icon, say) {
            (TagIcon::Ready | TagIcon::Thinking, Some(text)) => (TagIcon::Speech, text),
            (_, Some(text)) => {
                detail.push_str(text);
                (icon, label)
            }
            _ => (icon, label),
        };
        if let Some(usage) = &self.usage_text {
            if !detail.is_empty() {
                detail.push_str("  ·  ");
            }
            detail.push_str(usage);
        }
        let mut items = place_tag(bounds, monitor, point, icon, label, &detail);
        // A second press at the same coordinates should still be visible.
        if let Some(m) = &self.motion
            && let OverlayItem::DropPointer { scale, .. } = &mut items[0]
        {
            let t = now.saturating_duration_since(m.start).as_secs_f32() / TRAVEL.as_secs_f32();
            if t < 1.0 {
                *scale += 0.25 * (t * std::f32::consts::PI).sin();
            }
        }
        Some(items)
    }

    fn build_snapshot_at(&self, bounds: VirtualBounds, now: Instant) -> OverlaySnapshot {
        let target = self.default_target;
        let (ox, oy) = virtual_to_canvas(target.x as f32, target.y as f32, bounds);
        let cx = ox + target.width as f32 * 0.5;
        let cy = oy + target.height as f32 * 0.5;
        let mut items: Vec<_> = draw_bridge::snapshot_from_state_at(&self.draw_state, now)
            .items
            .into_iter()
            .map(|item| offset_overlay_item(item, ox, oy))
            .collect();

        match self.shape {
            ActiveShape::None => {}
            ActiveShape::Circle => items.push(OverlayItem::Circle {
                cx,
                cy,
                radius: 96.0,
                color: HOLD,
                fill: Some(OverlayColor::rgba(HOLD.r, HOLD.g, HOLD.b, 32)),
                stroke_width: 3.0,
            }),
            ActiveShape::Box => items.push(OverlayItem::Box {
                x: cx - 180.0,
                y: cy - 110.0,
                w: 360.0,
                h: 220.0,
                color: LANDED,
                stroke_width: 2.5,
                radius: 14.0,
            }),
            ActiveShape::Arrow => items.push(OverlayItem::Arrow {
                x1: cx - 190.0,
                y1: cy + 120.0,
                x2: cx + 10.0,
                y2: cy - 10.0,
                color: CANOPY,
                stroke_width: 3.2,
                head_size: 16.0,
                curved: true,
                label: Some("Look here".into()),
            }),
            ActiveShape::Highlight => items.push(OverlayItem::Highlight {
                x: cx - 220.0,
                y: cy - 80.0,
                w: 440.0,
                h: 160.0,
                fill: OverlayColor::rgba(SKY.r, SKY.g, SKY.b, 24),
                border: Some(OverlayColor::rgba(SKY.r, SKY.g, SKY.b, 128)),
                stroke_width: 1.5,
                radius: 14.0,
            }),
        }

        if let Some(companion) = self.companion(bounds, target, now) {
            items.extend(companion);
        }
        OverlaySnapshot { items }
    }
}

struct CliArgs {
    dry_run: bool,
    display: Option<usize>,
}

fn parse_display_value(val: &str) -> Result<usize, String> {
    let n = val
        .parse::<usize>()
        .map_err(|_| format!("invalid --display value: {val}"))?;
    if n == 0 {
        return Err("--display must be >= 1 (1-indexed)".into());
    }
    Ok(n)
}

fn parse_args() -> Result<CliArgs, String> {
    let mut dry_run = false;
    let mut display = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--dry-run" => dry_run = true,
            "--display" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--display requires a 1-indexed monitor number".to_string())?;
                display = Some(parse_display_value(&val)?);
            }
            s if s.starts_with("--display=") => {
                let val = &s["--display=".len()..];
                display = Some(parse_display_value(val)?);
            }
            "--help" | "-h" => {
                println!("Usage: freefall-overlay-live [--dry-run] [--display <N>]");
                println!("  --display <N>  Anchor Pip and Guide drawings to 1-indexed monitor N (default: primary)");
                println!("Stdin commands:");
                println!("  STATE asleep|awake|listening|heard [text]");
                println!("  LEVEL <0..1>");
                println!("  SHOW circle|box|arrow|highlight|clear");
                println!("  POINTER <x> <y> [action]");
                println!("  CLICK <x> <y> [action]");
                println!("  SAY <text>");
                println!("  DRAW <x-draw line>");
                println!("  DRAW_CLEAR");
                println!("  CONFIRM <id> <seconds> <summary>");
                println!("  CONFIRM_CLEAR [id]");
                println!("  USAGE [summary text]");
                println!("  DONE | FAIL | QUIT");
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(CliArgs { dry_run, display })
}

#[cfg(windows)]
fn resolve_target_display(display: Option<usize>) -> (VirtualBounds, String) {
    use windows::Win32::Foundation::{LPARAM, RECT};
    use windows::Win32::Graphics::Gdi::{
        EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO, MONITORINFOEXW,
    };
    use windows::core::BOOL;

    struct MonEntry {
        device: String,
        bounds: VirtualBounds,
        is_primary: bool,
    }

    const MONITORINFOF_PRIMARY: u32 = 1;

    unsafe extern "system" fn collect_cb(
        m: HMONITOR,
        _hdc: HDC,
        _rc: *mut RECT,
        data: LPARAM,
    ) -> BOOL {
        // SAFETY: `data` points to `Vec<MonEntry>` alive for the EnumDisplayMonitors call.
        let out = unsafe { &mut *(data.0 as *mut Vec<MonEntry>) };
        let mut info = MONITORINFOEXW::default();
        info.monitorInfo.cbSize = std::mem::size_of::<MONITORINFOEXW>() as u32;
        // SAFETY: valid HMONITOR and sized MONITORINFOEXW whose first field is MONITORINFO.
        if unsafe { GetMonitorInfoW(m, (&mut info as *mut MONITORINFOEXW).cast::<MONITORINFO>()) }
            .as_bool()
        {
            let rc = info.monitorInfo.rcMonitor;
            let len = info
                .szDevice
                .iter()
                .position(|&c| c == 0)
                .unwrap_or(info.szDevice.len());
            let device = String::from_utf16_lossy(&info.szDevice[..len]);
            let bounds = VirtualBounds {
                x: rc.left,
                y: rc.top,
                width: (rc.right - rc.left).max(1),
                height: (rc.bottom - rc.top).max(1),
            };
            let is_primary = info.monitorInfo.dwFlags & MONITORINFOF_PRIMARY != 0;
            out.push(MonEntry {
                device,
                bounds,
                is_primary,
            });
        }
        BOOL(1)
    }

    let mut monitors: Vec<MonEntry> = Vec::new();
    // SAFETY: callback only appends to `monitors`, which outlives this call.
    let _ = unsafe {
        EnumDisplayMonitors(
            None,
            None,
            Some(collect_cb),
            LPARAM(&mut monitors as *mut _ as isize),
        )
    };

    if let Some(n) = display {
        let wanted = format!(r"\\.\DISPLAY{n}");
        if let Some(entry) = monitors
            .iter()
            .find(|e| e.device.eq_ignore_ascii_case(&wanted))
        {
            return (entry.bounds, entry.device.clone());
        }
        if let Some(entry) = monitors.get(n - 1) {
            return (entry.bounds, entry.device.clone());
        }
        eprintln!(
            "freefall-overlay-live: display {n} not found ({} monitor(s) enumerated); falling back to primary",
            monitors.len()
        );
    }

    if let Some(primary) = monitors.iter().find(|e| e.is_primary) {
        return (primary.bounds, primary.device.clone());
    }
    (primary_monitor_rect(), "primary".into())
}

#[cfg(not(windows))]
fn resolve_target_display(display: Option<usize>) -> (VirtualBounds, String) {
    let label = match display {
        Some(n) => format!("primary (display {n} unavailable on non-Windows)"),
        None => "primary".into(),
    };
    (primary_monitor_rect(), label)
}

fn run_dry_run(display: Option<usize>) -> Result<(), String> {
    let (target, target_label) = resolve_target_display(display);
    let sample_commands = [
        "STATE asleep",
        "STATE awake",
        "LEVEL 0.65",
        "STATE listening speak now",
        "SHOW circle",
        "POINTER 300 400",
        "CLICK 640 520",
        "SAY Opening a new tab for you!",
        "SHOW box",
        "SHOW arrow",
        "SHOW highlight",
        "USAGE 1.2k tok ($0.002)",
        "DRAW circle 420 300 40 \"Settings\"",
        "DRAW box 200 220 180 70 @b1 green",
        "DRAW highlight 520 400 160 60 \"Save\"",
        "DRAW arrow 120 120 420 300 \"Click\"",
        "DRAW step 1 360 280 \"Open\"",
        "DRAW text 100 100 \"Guide Mode\"",
        "DRAW answer 680 180 \"All set!\"",
        "CONFIRM act-1 12 Click Delete Repository",
        "CONFIRM_CLEAR act-1",
        "DRAW_CLEAR",
        "USAGE",
        "STATE heard draw a box",
        "DONE",
        "FAIL",
        "SHOW clear",
        "LEVEL 0.0",
        "QUIT",
    ];

    let mut now = Instant::now();
    let mut state = LiveState::new(target, now);
    let initial = state.build_snapshot_at(target, now);
    println!(
        "dry-run: initial scene has {} item(s) on target {target_label} {:?} (no window opened)",
        initial.items.len(),
        target
    );

    for raw in sample_commands {
        let Some(cmd) = parse_line(raw)? else {
            continue;
        };
        now += Duration::from_millis(80);
        let should_quit = state.apply_at(cmd, now);
        state.tick(now);
        let snap = state.build_snapshot_at(target, now);
        println!(
            "dry-run: cmd={raw:?} -> state={:?} shape={:?} items={} quit={should_quit}",
            state.voice,
            state.shape,
            snap.items.len()
        );
        if should_quit {
            break;
        }
    }
    println!("dry-run: OK");
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("freefall-overlay-live: {e}");
        std::process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let args = parse_args()?;
    // The client sends physical pixels, including on mixed-scale desktops.
    // Set the same DPI awareness before enumerating monitors or creating a window.
    #[cfg(windows)]
    freefall_windows::win::init()?;
    if args.dry_run {
        return run_dry_run(args.display);
    }

    #[cfg(not(windows))]
    {
        Err("freefall-overlay-live window mode runs on Windows only (use --dry-run elsewhere)".into())
    }

    #[cfg(windows)]
    {
        use std::sync::mpsc::{self, RecvTimeoutError};
        use freefall_windows::win::overlay::OverlayHandle;

        let (target, target_label) = resolve_target_display(args.display);
        let mut overlay = OverlayHandle::spawn()?;
        let bounds = overlay.bounds();
        let mut state = LiveState::new(target, Instant::now());
        overlay.update(state.build_snapshot_at(bounds, Instant::now()));
        eprintln!(
            "freefall-overlay-live: ready on virtual {:?}, target {target_label} {:?}",
            bounds, target
        );

        let (tx, rx) = mpsc::channel::<Option<String>>();
        std::thread::Builder::new()
            .name("overlay-stdin".into())
            .spawn(move || {
                let stdin = io::stdin();
                for line in stdin.lock().lines() {
                    match line {
                        Ok(l) => {
                            if tx.send(Some(l)).is_err() {
                                break;
                            }
                        }
                        Err(_) => break,
                    }
                }
                let _ = tx.send(None);
            })
            .map_err(|e| format!("failed to spawn stdin reader: {e}"))?;

        let mut should_quit = false;
        while !should_quit {
            let timeout = state.next_timeout(Instant::now());
            let mut need_draw = false;
            match rx.recv_timeout(timeout) {
                Ok(Some(line)) => match parse_line(&line) {
                    Ok(Some(cmd)) => {
                        need_draw = !matches!(cmd, LiveCmd::Level(_));
                        if state.apply_at(cmd, Instant::now()) {
                            break;
                        }
                    }
                    Ok(None) => {}
                    Err(e) => eprintln!("freefall-overlay-live: {e}"),
                },
                Ok(None) => break, // EOF on stdin
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => break,
            }

            // Drain any extra queued commands before rendering this frame.
            while let Ok(msg) = rx.try_recv() {
                match msg {
                    Some(line) => match parse_line(&line) {
                        Ok(Some(cmd)) => {
                            need_draw |= !matches!(cmd, LiveCmd::Level(_));
                            if state.apply_at(cmd, Instant::now()) {
                                should_quit = true;
                                break;
                            }
                        }
                        Ok(None) => {}
                        Err(e) => eprintln!("freefall-overlay-live: {e}"),
                    },
                    None => {
                        should_quit = true;
                        break;
                    }
                }
            }
            if should_quit {
                break;
            }

            let tick_now = Instant::now();
            if state.tick(tick_now) {
                need_draw = true;
            }
            if need_draw {
                overlay.update(state.build_snapshot_at(bounds, tick_now));
            }
        }

        overlay.clear();
        overlay.shutdown();
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::draw::DEFAULT_TTL;

    fn test_bounds() -> VirtualBounds {
        VirtualBounds {
            x: 0,
            y: 0,
            width: 1920,
            height: 1080,
        }
    }

    #[test]
    fn monitor_event_moves_parked_tag_and_clears_previous_guides() {
        let now = Instant::now();
        let mut state = LiveState::new(test_bounds(), now);
        let desktop = VirtualBounds { x: -1920, width: 3840, ..test_bounds() };
        for cmd in ["STATE awake", "DRAW circle 300 400 35", "MONITOR -1920 0 1920 1080"] {
            state.apply_at(parse_line(cmd).unwrap().unwrap(), now);
        }
        assert!(state.focus.is_none());
        assert!(state.draw_state.entries().is_empty());
        let snap = state.build_snapshot_at(desktop, now);
        assert!(snap.items.iter().any(|i| matches!(i, OverlayItem::TargetTag(t) if t.x < 1920.0)));
        for invalid in ["MONITOR 0 0 0 1", "MONITOR 1 2", "MONITOR 0 0 1920 1080 extra"] {
            assert!(parse_line(invalid).is_err());
        }
    }

    #[test]
    fn parses_all_existing_commands() {
        assert_eq!(
            parse_line("STATE asleep").unwrap(),
            Some(LiveCmd::State {
                state: VoiceState::Asleep,
                text: None
            })
        );
        assert_eq!(
            parse_line("STATE listening hello there").unwrap(),
            Some(LiveCmd::State {
                state: VoiceState::Listening,
                text: Some("hello there".into())
            })
        );
        assert_eq!(parse_line("LEVEL 0.5").unwrap(), Some(LiveCmd::Level(0.5)));
        assert_eq!(
            parse_line("SHOW circle").unwrap(),
            Some(LiveCmd::Show(ActiveShape::Circle))
        );
        assert_eq!(
            parse_line("POINTER 12 34").unwrap(),
            Some(LiveCmd::Pointer {
                x: 12.0,
                y: 34.0,
                action: "Working".into()
            })
        );
        assert_eq!(
            parse_line("CLICK 56 78").unwrap(),
            Some(LiveCmd::Pointer {
                x: 56.0,
                y: 78.0,
                action: "Clicking".into()
            })
        );
        assert_eq!(
            parse_line("SAY hi pip").unwrap(),
            Some(LiveCmd::Say("hi pip".into()))
        );
        assert_eq!(parse_line("DONE").unwrap(), Some(LiveCmd::Done));
        assert_eq!(parse_line("FAIL").unwrap(), Some(LiveCmd::Fail));
        assert_eq!(parse_line("QUIT").unwrap(), Some(LiveCmd::Quit));
    }

    fn send(state: &mut LiveState, cmd: &str, now: Instant) {
        assert!(!state.apply_at(parse_line(cmd).unwrap().unwrap(), now));
        state.tick(now);
    }

    fn tag(state: &LiveState, now: Instant) -> TargetTag {
        let snapshot = state.build_snapshot_at(test_bounds(), now);
        let [
            OverlayItem::DropPointer {
                color,
                glow: 0.0,
                pulse: 0.0,
                ..
            },
            OverlayItem::TargetTag(tag),
        ] = snapshot.items.as_slice()
        else {
            panic!("expected just Pip and one tag, got {:?}", snapshot.items);
        };
        assert_eq!(*color, OverlayColor::rgb(0x7C, 0x3A, 0xED));
        tag.clone()
    }

    #[test]
    fn states_use_events_without_echoing_or_inferring_success() {
        let now = Instant::now();
        let mut state = LiveState::new(test_bounds(), now);
        for cmd in [
            "STATE asleep",
            "STATE heard private",
            "LEVEL 1",
            "SAY late",
            "USAGE 90",
            "DONE",
            "STATE awake done",
            "STATE awake unverified",
        ] {
            send(&mut state, cmd, now);
            assert!(
                state
                    .build_snapshot_at(test_bounds(), now)
                    .items
                    .is_empty()
            );
        }
        let mut acted = false;
        for (cmd, icon, label) in [
            ("STATE awake", TagIcon::Ready, "Ready"),
            ("STATE listening secret", TagIcon::Mic, "Listening"),
            ("STATE heard private words", TagIcon::Thinking, "Thinking"),
            ("STATE heard running: type secret", TagIcon::Thinking, "Thinking"),
            ("STATE awake", TagIcon::Thinking, "Thinking"),
            ("CLICK 500 400", TagIcon::Action, "Clicking"),
            ("POINTER 500 400", TagIcon::Action, "Working"),
            ("POINTER 500 400 Scrolling", TagIcon::Action, "Scrolling"),
            ("STATE awake unverified", TagIcon::Error, "Couldn't verify"),
            ("STATE awake cancelled", TagIcon::Cancelled, "Cancelled"),
            ("STATE heard failed", TagIcon::Error, "Couldn't finish"),
            ("STATE awake done", TagIcon::Done, "Done"),
            ("FAIL", TagIcon::Error, "Couldn't finish"),
            ("DONE", TagIcon::Done, "Done"),
        ] {
            send(&mut state, cmd, now);
            let t = tag(&state, now + TRAVEL);
            assert_eq!(t.icon, icon, "{cmd}");
            assert_eq!(t.lines, [label]);
            assert!(t.detail.is_empty());
            assert_eq!(t.h, 34.0);
            if icon == TagIcon::Action {
                acted = true;
                assert_eq!(t.x, 539.0);
            } else if acted {
                assert_eq!(t.x, 539.0);
            } else {
                assert!(t.x > 1500.0 && t.y >= 60.0 && t.y < 100.0);
            }
        }
        assert!(parse_line("POINTER NaN 1").is_err());
        assert!(parse_line("CLICK 1 inf").is_err());
    }

    #[test]
    fn click_travels_even_when_done_arrives_in_the_same_frame() {
        let now = Instant::now();
        let mut state = LiveState::new(test_bounds(), now);
        send(&mut state, "STATE awake", now);
        send(&mut state, "CLICK 566 219 Pressing", now);
        send(&mut state, "STATE awake done", now);
        assert_eq!(state.next_timeout(now), Duration::from_millis(16));
        assert!(state.tick(now + TRAVEL / 2));
        let mid = tag(&state, now + TRAVEL / 2);
        assert!(mid.x > 605.0 && mid.x < 1500.0);
        assert_eq!(tag(&state, now + TRAVEL).x, 605.0);
        assert!(state.tick(now + TRAVEL));
        assert_eq!(tag(&state, now + TRAVEL).x, 605.0);
        // After the action settles, Pip stays at the last action point instead of returning home.
        let later = now + Duration::from_secs(5);
        state.tick(later);
        assert_eq!(tag(&state, later).x, 605.0);
    }

    #[test]
    fn target_layout_flips_without_covering_virtual_points() {
        let bounds = VirtualBounds {
            x: -3000,
            y: -1200,
            width: 6000,
            height: 3000,
        };
        let monitor = VirtualBounds {
            x: -1920,
            y: -1080,
            ..test_bounds()
        };
        for (px, py, left_tail, angle) in [
            (0., 0., true, 0.),
            (1919., 0., false, 90.),
            (0., 1079., true, -90.),
            (1919., 1079., false, 180.),
            (900., 510., true, 0.),
        ] {
            let point = (px - 1920., py - 1080.);
            let [
                OverlayItem::DropPointer { x, y, angle_deg, .. },
                OverlayItem::TargetTag(t),
            ] = place_tag(bounds, monitor, Some(point), TagIcon::Action, "Clicking", "")
            else {
                unreachable!()
            };
            let (tx, ty) = virtual_to_canvas(point.0, point.1, bounds);
            assert_eq!(t.tail_left, left_tail);
            assert_eq!(angle_deg, angle);
            assert_eq!((x - tx).abs(), 4.0);
            assert_eq!((y - ty).abs(), 4.0);
            assert!(t.x >= 1080.0 && t.x + t.w <= 3000.0);
            assert!(t.y >= 120.0 && t.y + t.h <= 1200.0);
            assert!(t.x > tx + 30.0 || t.x + t.w < tx - 30.0);
            assert!(t.tail_y >= t.y + 10.0 && t.tail_y <= t.y + t.h - 10.0);
        }
    }

    #[test]
    fn say_is_immediate_and_survives_a_coalesced_done() {
        let now = Instant::now();
        let mut state = LiveState::new(test_bounds(), now);
        let message = "I found the report in Downloads. Open the folder to see all the files.";
        send(&mut state, "STATE heard question", now);
        send(&mut state, &format!("SAY {message}"), now);
        let t = tag(&state, now);
        assert_eq!(t.icon, TagIcon::Speech);
        assert_eq!(t.lines.join(" "), message);
        assert!(t.h > 34.0);
        send(&mut state, "STATE awake done", now);
        let t = tag(&state, now);
        assert_eq!(t.icon, TagIcon::Done);
        assert_eq!(t.detail.join(" "), message);
        assert!(state.tick(now + Duration::from_secs(12)));
        assert!(tag(&state, now + Duration::from_secs(12)).detail.is_empty());
        send(&mut state, "SAY late answer", now);
        send(&mut state, "STATE asleep", now);
        assert!(
            state
                .build_snapshot_at(test_bounds(), now)
                .items
                .is_empty()
        );
    }

    #[test]
    fn draw_parses_all_guide_shapes_and_respects_ttl_and_clear() {
        let t0 = Instant::now();
        let target = test_bounds();
        let mut state = LiveState::new(target, t0);

        let lines = [
            r#"DRAW circle 100 120 30 "Dot""#,
            r#"DRAW box 200 210 140 60 "Panel""#,
            r#"DRAW highlight 360 220 120 50 "Target""#,
            r#"DRAW arrow 50 50 200 180 "Here""#,
            r#"DRAW step 1 300 300 "Click""#,
            r#"DRAW text 400 400 "Caption""#,
            r#"DRAW answer 500 200 "All done""#,
        ];

        for line in lines {
            let cmd = parse_line(line).unwrap().unwrap();
            assert!(!state.apply_at(cmd, t0));
        }
        assert_eq!(state.draw_state.len(), lines.len());

        let snap = state.build_snapshot_at(target, t0);
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Circle { cx: 100.0, cy: 120.0, color, .. } if *color == CANOPY)));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Box { x: 200.0, y: 210.0, w: 140.0, h: 60.0, color, .. } if *color == CANOPY)));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Box { x: 360.0, y: 220.0, w: 120.0, h: 50.0, .. })));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Arrow { x1: 50.0, y1: 50.0, x2: 200.0, y2: 180.0, .. })));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::StepBadge { cx: 300.0, cy: 300.0, number: 1, .. })));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Label { x: 400.0, y: 400.0, text, .. } if text == "Caption")));
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Card { x: 500.0, y: 200.0, body, .. } if body == "All done")));

        // `DRAW clear` clears everything immediately.
        state.apply_at(parse_line("DRAW clear").unwrap().unwrap(), t0);
        assert!(state.draw_state.is_empty());

        // TTL auto-expiry clears non-kept annotations cleanly.
        state.apply_at(
            parse_line("DRAW box 10 20 80 40 green").unwrap().unwrap(),
            t0,
        );
        let snap_explicit = state.build_snapshot_at(target, t0);
        assert!(snap_explicit.items.iter().any(|i| matches!(
            i,
            OverlayItem::Box {
                x: 10.0,
                y: 20.0,
                color: OverlayColor { r: 0x34, g: 0xC7, b: 0x59, a: 255 },
                ..
            }
        )));
        assert_eq!(state.draw_state.len(), 1);
        assert!(state.tick(t0 + DEFAULT_TTL + Duration::from_millis(1)));
        assert!(state.draw_state.is_empty());

        // `DRAW_CLEAR` clears kept annotations too.
        state.apply_at(
            parse_line("DRAW circle 80 90 25 keep").unwrap().unwrap(),
            t0,
        );
        assert_eq!(state.draw_state.len(), 1);
        state.apply_at(parse_line("DRAW_CLEAR").unwrap().unwrap(), t0);
        assert!(state.draw_state.is_empty());

        // `SHOW clear` and `STATE asleep` also clear active drawings.
        state.apply_at(parse_line("DRAW circle 80 90 25").unwrap().unwrap(), t0);
        state.apply_at(parse_line("SHOW clear").unwrap().unwrap(), t0);
        assert!(state.draw_state.is_empty());

        state.apply_at(parse_line("DRAW box 10 10 50 50").unwrap().unwrap(), t0);
        state.apply_at(parse_line("STATE asleep").unwrap().unwrap(), t0);
        assert!(state.draw_state.is_empty());

        // Invalid DRAW lines fail cleanly.
        assert!(parse_line("DRAW").is_err());
        assert!(parse_line("DRAW notashape 1 2 3").is_err());
    }

    #[test]
    fn draw_respects_multi_monitor_offset_and_targets_the_annotation() {
        let t0 = Instant::now();
        let virtual_bounds = VirtualBounds {
            x: -1920,
            y: 0,
            width: 3840,
            height: 1080,
        };
        let target = VirtualBounds {
            x: -1920,
            y: 0,
            width: 1920,
            height: 1080,
        };
        let mut state = LiveState::new(target, t0);

        state.apply_at(
            parse_line("DRAW circle 300 400 35").unwrap().unwrap(),
            t0,
        );
        let snap = state.build_snapshot_at(virtual_bounds, t0);
        assert!(snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Circle { cx: 300.0, cy: 400.0, .. })));
        assert_eq!(state.focus.as_ref().unwrap().point, (-1620.0, 400.0));
        assert!(snap.items.iter().any(|i| matches!(i, OverlayItem::TargetTag(t) if t.x == 339.0)));
        state.tick(t0 + DEFAULT_TTL);
        assert!(state.focus.is_none());

        // Right-hand monitor gets shifted by +1920 on canvas.
        let right_target = VirtualBounds {
            x: 0,
            y: 0,
            width: 1920,
            height: 1080,
        };
        let mut right_state = LiveState::new(right_target, t0);
        right_state.apply_at(
            parse_line("DRAW box 100 50 120 80").unwrap().unwrap(),
            t0,
        );
        let right_snap = right_state.build_snapshot_at(virtual_bounds, t0);
        assert!(right_snap
            .items
            .iter()
            .any(|i| matches!(i, OverlayItem::Box { x: 2020.0, y: 50.0, w: 120.0, h: 80.0, .. })));
        assert_eq!(
            right_state.focus.as_ref().unwrap().point,
            (160.0, 90.0)
        );
    }

    #[test]
    fn confirm_takes_priority_counts_down_and_expires_without_success() {
        let t0 = Instant::now();
        let target = test_bounds();
        let mut state = LiveState::new(target, t0);

        assert!(parse_line("CONFIRM").is_err());
        assert!(parse_line("CONFIRM id 0 nope").is_err());
        assert!(parse_line("CONFIRM id -3 nope").is_err());
        assert!(parse_line("CONFIRM id 5").is_err());

        send(&mut state, "STATE awake", t0);
        send(&mut state, "CLICK 420 180", t0);
        send(&mut state, "CONFIRM del-42 10 Delete temp folder", t0);
        send(&mut state, "STATE listening", t0);
        send(&mut state, "STATE heard allow", t0);
        send(&mut state, "SAY Some other response", t0);
        send(&mut state, "USAGE 500 tok", t0);
        let t = tag(&state, t0);
        assert_eq!(t.icon, TagIcon::Shield);
        assert_eq!(t.x, 459.0);
        assert_eq!(t.lines, ["Delete temp folder"]);
        assert_eq!(t.detail.join(" "), "Say “allow” or “cancel”  ·  Cancels in 10s");
        let t_mid = t0 + Duration::from_millis(5650);
        assert!(state.tick(t_mid));
        assert!(tag(&state, t_mid).detail.join(" ").ends_with("Cancels in 5s"));
        assert_eq!(state.next_timeout(t_mid), Duration::from_millis(350));

        // Wrong ID does not clear.
        state.apply_at(
            parse_line("CONFIRM_CLEAR other-id").unwrap().unwrap(),
            t_mid,
        );
        assert!(state.confirm.is_some());

        // Auto-expiry clears cleanly.
        let t_end = t0 + Duration::from_secs(10);
        assert!(state.tick(t_end));
        assert!(state.confirm.is_none());

        assert_ne!(tag(&state, t_end).icon, TagIcon::Done);

        // Matching ID and bare CONFIRM_CLEAR both clear.
        state.apply_at(
            parse_line("CONFIRM c1 12 Run script").unwrap().unwrap(),
            t_end,
        );
        state.apply_at(parse_line("CONFIRM_CLEAR c1").unwrap().unwrap(), t_end);
        assert!(state.confirm.is_none());

        state.apply_at(
            parse_line("CONFIRM c2 12 Send email").unwrap().unwrap(),
            t_end,
        );
        state.apply_at(parse_line("CONFIRM_CLEAR").unwrap().unwrap(), t_end);
        assert!(state.confirm.is_none());
    }

    #[test]
    fn usage_stays_inside_the_tag_and_clears() {
        let now = Instant::now();
        let mut state = LiveState::new(test_bounds(), now);
        send(&mut state, "STATE awake", now);
        send(&mut state, "USAGE 1.2k tok ($0.002)", now);
        assert_eq!(tag(&state, now).detail, ["1.2k tok ($0.002)"]);
        send(&mut state, "USAGE", now);
        assert!(tag(&state, now).detail.is_empty());
    }
}
