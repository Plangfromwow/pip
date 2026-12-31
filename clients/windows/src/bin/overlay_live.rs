//! Interactive live click-through overlay driven by line-based stdin commands.
//!
//! Protocol (one command per line, case-insensitive verbs):
//!   STATE asleep|awake|listening|heard [text]
//!   LEVEL <0..1>
//!   SHOW circle|box|arrow|highlight|clear
//!   POINTER <x> <y>
//!   CLICK <x> <y>
//!   SAY <text>
//!   DONE
//!   FAIL
//!   QUIT
//!
//! Pass `--dry-run` to execute a built-in script without opening any window.

use std::io::{self, BufRead};
use std::time::{Duration, Instant};

use freefall_windows::win::overlay::{
    OverlayColor, OverlayItem, OverlaySnapshot, VirtualBounds, primary_monitor_rect, virtual_to_canvas,
};

// Freefall macOS/Skydive palette (Dynamic Island / obsidian glass dark mode).
const CANOPY_HI: OverlayColor = OverlayColor::rgb(0xFF, 0x9E, 0x75);
const CANOPY: OverlayColor = OverlayColor::rgb(0xFF, 0x66, 0x36);
const HOLD: OverlayColor = OverlayColor::rgb(0xFF, 0xC2, 0x33);
const CUTAWAY: OverlayColor = OverlayColor::rgb(0xFF, 0x5C, 0x7A);
const LANDED: OverlayColor = OverlayColor::rgb(0x36, 0xD3, 0x99);
const SKY: OverlayColor = OverlayColor::rgb(0x5E, 0xC4, 0xFF);

const BUBBLE_BG: OverlayColor = OverlayColor::rgba(0x1D, 0x21, 0x2C, 232);
const BUBBLE_BORDER: OverlayColor = OverlayColor::rgba(255, 255, 255, 42);
const BUBBLE_FG: OverlayColor = OverlayColor::rgba(0xF8, 0xFA, 0xFC, 250);
const BUBBLE_FG_HEARD: OverlayColor = OverlayColor::rgba(0xCF, 0xD6, 0xE3, 232);

const BUBBLE_MAX_W: f32 = 300.0;
const BUBBLE_PAD_X: f32 = 16.0;
const BUBBLE_PAD_Y: f32 = 12.0;
const BUBBLE_LINE_H: f32 = 21.0;
const BUBBLE_FADE_S: f32 = 0.40;
const MAX_TRAIL_DOTS: usize = 16;
const TRAIL_STEP_S: f32 = 0.016;
const TRAIL_LIFE_S: f32 = 0.26;
const RIPPLE_LIFE_S: f32 = 0.65;
const SHAKE_LIFE_S: f32 = 0.40;
const DROP_FADE_S: f32 = 0.28;

#[derive(Debug, Clone, PartialEq, Eq)]
enum VoiceState {
    Asleep,
    Awake,
    Listening,
    Heard,
    Other(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ActiveShape {
    None,
    Circle,
    Box,
    Arrow,
    Highlight,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum RippleKind {
    Click,
    Done,
}

#[derive(Debug, Clone)]
struct FlightAnim {
    from: (f32, f32),
    to: (f32, f32),
    ctrl: (f32, f32),
    start: Instant,
    duration_s: f32,
    ripple_on_arrive: bool,
}

#[derive(Debug, Clone)]
struct TrailSample {
    x: f32,
    y: f32,
    born: Instant,
}

#[derive(Debug, Clone)]
struct RippleAnim {
    x: f32,
    y: f32,
    born: Instant,
    kind: RippleKind,
}

#[derive(Debug, Clone)]
struct SpeechBubbleState {
    text: String,
    is_heard: bool,
    born: Instant,
    type_duration_s: f32,
    hold_until_s: f32,
}

#[derive(Debug, Clone)]
struct LiveState {
    voice: VoiceState,
    subtitle: String,
    mic_level: f32,
    smooth_mic: f32,
    shape: ActiveShape,
    // Drop pointer state in virtual screen coords (or target-relative once initialized).
    drop_pos: (f32, f32),
    drop_initialized: bool,
    drop_opacity: f32,
    drop_color: OverlayColor,
    drop_angle_deg: f32,
    drop_scale: f32,
    last_state_change: Instant,
    last_tick: Instant,
    last_trail: Instant,
    flight: Option<FlightAnim>,
    trail: Vec<TrailSample>,
    ripples: Vec<RippleAnim>,
    shake_start: Option<Instant>,
    bubble: Option<SpeechBubbleState>,
    default_target: VirtualBounds,
}

impl Default for LiveState {
    fn default() -> Self {
        Self::new(primary_monitor_rect(), Instant::now())
    }
}

impl LiveState {
    fn new(target: VirtualBounds, now: Instant) -> Self {
        let start_x = target.x as f32 + target.width as f32 * 0.5;
        let start_y = target.y as f32 + target.height as f32 * 0.44;
        Self {
            voice: VoiceState::Asleep,
            subtitle: "say \"hey pip\"".into(),
            mic_level: 0.0,
            smooth_mic: 0.0,
            shape: ActiveShape::None,
            drop_pos: (start_x, start_y),
            drop_initialized: true,
            drop_opacity: 0.0,
            drop_color: CANOPY,
            drop_angle_deg: 0.0,
            drop_scale: 1.0,
            last_state_change: now,
            last_tick: now,
            last_trail: now,
            flight: None,
            trail: Vec::new(),
            ripples: Vec::new(),
            shake_start: None,
            bubble: None,
            default_target: target,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
enum LiveCmd {
    State { state: VoiceState, text: Option<String> },
    Level(f32),
    Show(ActiveShape),
    Pointer { x: f32, y: f32, click: bool },
    Say(String),
    Done,
    Fail,
    Quit,
}

fn parse_coords(rest: &str) -> Result<(f32, f32), String> {
    let mut parts = rest.split_whitespace();
    let xs = parts.next().ok_or_else(|| "missing x coordinate".to_string())?;
    let ys = parts.next().ok_or_else(|| "missing y coordinate".to_string())?;
    let x = xs.parse::<f32>().map_err(|_| format!("invalid x coordinate: {xs}"))?;
    let y = ys.parse::<f32>().map_err(|_| format!("invalid y coordinate: {ys}"))?;
    Ok((x, y))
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
                other => VoiceState::Other(other.to_string()),
            };
            let text = if text_raw.is_empty() {
                None
            } else {
                Some(text_raw.to_string())
            };
            Ok(Some(LiveCmd::State { state, text }))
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
        "POINTER" | "MOVE" => {
            let (x, y) = parse_coords(rest)?;
            Ok(Some(LiveCmd::Pointer { x, y, click: false }))
        }
        "CLICK" => {
            let (x, y) = parse_coords(rest)?;
            Ok(Some(LiveCmd::Pointer { x, y, click: true }))
        }
        "SAY" | "BUBBLE" => {
            if rest.is_empty() {
                return Ok(None);
            }
            Ok(Some(LiveCmd::Say(rest.to_string())))
        }
        "DONE" => Ok(Some(LiveCmd::Done)),
        "FAIL" => Ok(Some(LiveCmd::Fail)),
        "QUIT" | "EXIT" => Ok(Some(LiveCmd::Quit)),
        other => Err(format!("unknown command: {other}")),
    }
}

fn ease_in_out_cubic(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    if t < 0.5 {
        4.0 * t * t * t
    } else {
        1.0 - (-2.0 * t + 2.0).powi(3) / 2.0
    }
}

fn quad_bezier(p0: (f32, f32), p1: (f32, f32), p2: (f32, f32), t: f32) -> (f32, f32) {
    let u = 1.0 - t;
    (
        u * u * p0.0 + 2.0 * u * t * p1.0 + t * t * p2.0,
        u * u * p0.1 + 2.0 * u * t * p1.1 + t * t * p2.1,
    )
}

fn quad_bezier_tangent(p0: (f32, f32), p1: (f32, f32), p2: (f32, f32), t: f32) -> (f32, f32) {
    let u = 1.0 - t;
    (
        2.0 * u * (p1.0 - p0.0) + 2.0 * t * (p2.0 - p1.0),
        2.0 * u * (p1.1 - p0.1) + 2.0 * t * (p2.1 - p1.1),
    )
}

fn upward_arc_control(from: (f32, f32), to: (f32, f32)) -> (f32, f32) {
    let mx = (from.0 + to.0) * 0.5;
    let my = (from.1 + to.1) * 0.5;
    let dx = to.0 - from.0;
    let dy = to.1 - from.1;
    let dist = (dx * dx + dy * dy).sqrt();
    if dist < 1.0 {
        return (mx, my);
    }
    let lift = (dist * 0.22).min(110.0);
    // Always bow upward (negative Y on screen).
    let (mut nx, mut ny) = (-dy / dist, dx / dist);
    if ny > 0.0 {
        nx = -nx;
        ny = -ny;
    }
    (mx + nx * lift, my + ny * lift)
}

fn make_bubble(text: String, is_heard: bool, now: Instant) -> SpeechBubbleState {
    let chars = text.chars().count().max(1);
    let words = text.split_whitespace().count().max(1);
    let per_char = (0.9_f32 / chars as f32).min(0.022);
    let type_duration_s = per_char * chars as f32;
    let hold_until_s = type_duration_s + 3.0 + 0.04 * words as f32;
    SpeechBubbleState {
        text,
        is_heard,
        born: now,
        type_duration_s,
        hold_until_s,
    }
}

fn estimate_bubble_size(text: &str) -> (f32, f32) {
    let char_w = 7.4;
    let inner_max = BUBBLE_MAX_W - BUBBLE_PAD_X * 2.0;
    let max_chars_per_line = (inner_max / char_w).floor().max(12.0) as usize;

    let mut longest_line = 0usize;
    let mut lines = 0usize;
    for raw_line in text.lines() {
        let trimmed = raw_line.trim();
        if trimmed.is_empty() {
            lines += 1;
            continue;
        }
        let mut cur = 0usize;
        for word in trimmed.split_whitespace() {
            let wl = word.chars().count();
            if cur == 0 {
                cur = wl;
            } else if cur + 1 + wl <= max_chars_per_line {
                cur += 1 + wl;
            } else {
                longest_line = longest_line.max(cur);
                lines += 1;
                cur = wl;
            }
            if cur > max_chars_per_line {
                longest_line = longest_line.max(max_chars_per_line);
                lines += 1;
                cur = cur % max_chars_per_line;
            }
        }
        longest_line = longest_line.max(cur);
        lines += 1;
    }
    let lines = lines.clamp(1, 5);
    let w = (longest_line as f32 * char_w + BUBBLE_PAD_X * 2.0 + 10.0)
        .clamp(92.0, BUBBLE_MAX_W);
    let h = lines as f32 * BUBBLE_LINE_H + BUBBLE_PAD_Y * 2.0;
    (w, h)
}

fn lerp_color(a: OverlayColor, b: OverlayColor, t: f32) -> OverlayColor {
    let t = t.clamp(0.0, 1.0);
    let mix = |x: u8, y: u8| (x as f32 + (y as f32 - x as f32) * t).round().clamp(0.0, 255.0) as u8;
    OverlayColor::rgba(mix(a.r, b.r), mix(a.g, b.g), mix(a.b, b.b), mix(a.a, b.a))
}

impl LiveState {
    fn ensure_drop_home(&mut self, target: VirtualBounds) {
        if !self.drop_initialized {
            self.drop_pos = (
                target.x as f32 + target.width as f32 * 0.5,
                target.y as f32 + target.height as f32 * 0.44,
            );
            self.drop_initialized = true;
        }
    }

    fn fly_to(&mut self, x: f32, y: f32, click: bool, now: Instant) {
        let from = self.drop_pos;
        let to = (x, y);
        let dx = to.0 - from.0;
        let dy = to.1 - from.1;
        let dist = (dx * dx + dy * dy).sqrt();
        if dist < 4.0 {
            self.drop_pos = to;
            self.flight = None;
            if click {
                self.ripples.push(RippleAnim {
                    x,
                    y,
                    born: now,
                    kind: RippleKind::Click,
                });
            }
            return;
        }
        let duration_s = (dist / 900.0).clamp(0.35, 1.0);
        let ctrl = upward_arc_control(from, to);
        self.flight = Some(FlightAnim {
            from,
            to,
            ctrl,
            start: now,
            duration_s,
            ripple_on_arrive: click,
        });
        self.last_state_change = now;
    }

    fn apply_at(&mut self, cmd: LiveCmd, now: Instant) -> bool {
        let target = self.default_target;
        self.ensure_drop_home(target);

        match cmd {
            LiveCmd::State { state, text } => {
                let prev = self.voice.clone();
                let next_sub = text.clone().unwrap_or_else(|| default_subtitle(&state));
                if prev != state {
                    self.last_state_change = now;
                }
                self.subtitle = next_sub.clone();
                self.voice = state.clone();

                match (&state, text.as_deref()) {
                    (VoiceState::Heard, Some(t)) if t.eq_ignore_ascii_case("failed") => {
                        self.shake_start = Some(now);
                        self.drop_color = CUTAWAY;
                        self.bubble = Some(make_bubble("Couldn't finish that.".into(), false, now));
                    }
                    (VoiceState::Heard, Some(t)) if t.to_ascii_lowercase().starts_with("running:") => {
                        let clean = t[8..].trim();
                        if !clean.is_empty() {
                            self.bubble = Some(make_bubble(clean.to_string(), true, now));
                        }
                    }
                    (VoiceState::Heard, Some(t)) => {
                        self.bubble = Some(make_bubble(t.to_string(), true, now));
                    }
                    (VoiceState::Awake, Some(t)) if t.eq_ignore_ascii_case("done") => {
                        self.drop_color = LANDED;
                        self.ripples.push(RippleAnim {
                            x: self.drop_pos.0,
                            y: self.drop_pos.1,
                            born: now,
                            kind: RippleKind::Done,
                        });
                        let cx = target.x as f32 + target.width as f32 * 0.5;
                        let cy = target.y as f32 + target.height as f32 * 0.44;
                        self.fly_to(cx, cy, false, now);
                    }
                    (VoiceState::Awake, _) => {
                        self.drop_color = CANOPY;
                    }
                    (VoiceState::Listening, _) => {
                        self.drop_color = CANOPY;
                    }
                    (VoiceState::Asleep, _) => {
                        self.flight = None;
                        self.drop_color = CANOPY;
                    }
                    _ => {}
                }
                false
            }
            LiveCmd::Level(level) => {
                self.mic_level = level.clamp(0.0, 1.0);
                false
            }
            LiveCmd::Show(shape) => {
                self.shape = shape;
                if shape != ActiveShape::None {
                    let cx = target.x as f32 + target.width as f32 * 0.5;
                    let cy = target.y as f32 + target.height as f32 * 0.5;
                    let goal = match shape {
                        ActiveShape::Circle => (cx + 68.0, cy - 68.0),
                        ActiveShape::Box => (cx + 120.0, cy - 70.0),
                        ActiveShape::Arrow => (cx + 10.0, cy - 10.0),
                        ActiveShape::Highlight => (cx + 140.0, cy - 20.0),
                        ActiveShape::None => (cx, cy),
                    };
                    self.drop_color = CANOPY;
                    self.fly_to(goal.0, goal.1, true, now);
                }
                false
            }
            LiveCmd::Pointer { x, y, click } => {
                self.drop_color = CANOPY;
                self.fly_to(x, y, click, now);
                false
            }
            LiveCmd::Say(text) => {
                self.drop_color = CANOPY;
                self.bubble = Some(make_bubble(text, false, now));
                self.last_state_change = now;
                false
            }
            LiveCmd::Done => {
                self.drop_color = LANDED;
                self.ripples.push(RippleAnim {
                    x: self.drop_pos.0,
                    y: self.drop_pos.1,
                    born: now,
                    kind: RippleKind::Done,
                });
                false
            }
            LiveCmd::Fail => {
                self.drop_color = CUTAWAY;
                self.shake_start = Some(now);
                false
            }
            LiveCmd::Quit => true,
        }
    }

    fn want_drop_visible(&self) -> bool {
        self.voice != VoiceState::Asleep
            || self.flight.is_some()
            || !self.ripples.is_empty()
            || self.bubble.is_some()
            || self.shake_start.is_some()
            || self.shape != ActiveShape::None
    }

    fn tick(&mut self, now: Instant) -> bool {
        let dt = now.saturating_duration_since(self.last_tick).as_secs_f32().clamp(0.0, 0.1);
        self.last_tick = now;
        let mut dirty = false;

        // Smooth mic level (40 ms attack, 180 ms release).
        let target_mic = if self.voice == VoiceState::Asleep {
            0.0
        } else {
            self.mic_level
        };
        let tau = if target_mic > self.smooth_mic { 0.04 } else { 0.18 };
        let alpha = (dt / tau).clamp(0.0, 1.0);
        let next_mic = self.smooth_mic + (target_mic - self.smooth_mic) * alpha;
        if (next_mic - self.smooth_mic).abs() > 0.005 {
            self.smooth_mic = next_mic;
            dirty = true;
        } else if target_mic == 0.0 && self.smooth_mic != 0.0 {
            self.smooth_mic = 0.0;
            dirty = true;
        }

        // Smooth drop opacity fade-in/out.
        let want_op = if self.want_drop_visible() { 1.0 } else { 0.0 };
        if (self.drop_opacity - want_op).abs() > 0.005 {
            let step = dt / DROP_FADE_S;
            if self.drop_opacity < want_op {
                self.drop_opacity = (self.drop_opacity + step).min(1.0);
            } else {
                self.drop_opacity = (self.drop_opacity - step).max(0.0);
            }
            dirty = true;
        } else if self.drop_opacity != want_op {
            self.drop_opacity = want_op;
            dirty = true;
        }

        // Advance Bezier flight animation + emit trail samples.
        let mut finished_flight: Option<(f32, f32, bool)> = None;
        if let Some(fl) = &self.flight {
            let elapsed = now.saturating_duration_since(fl.start).as_secs_f32();
            let raw_t = (elapsed / fl.duration_s).clamp(0.0, 1.0);
            let u = ease_in_out_cubic(raw_t);
            let pos = quad_bezier(fl.from, fl.ctrl, fl.to, u);
            let (tx, ty) = quad_bezier_tangent(fl.from, fl.ctrl, fl.to, u);
            let arc_w = (std::f32::consts::PI * u).sin();
            let angle = (ty.atan2(tx).to_degrees() + 135.0).clamp(-40.0, 40.0) * arc_w;
            let scale = 1.0 + 0.12 * arc_w;

            self.drop_pos = pos;
            self.drop_angle_deg = angle;
            self.drop_scale = scale;
            dirty = true;

            if now.saturating_duration_since(self.last_trail).as_secs_f32() >= TRAIL_STEP_S {
                self.last_trail = now;
                self.trail.push(TrailSample {
                    x: pos.0,
                    y: pos.1,
                    born: now,
                });
                if self.trail.len() > MAX_TRAIL_DOTS {
                    let overflow = self.trail.len() - MAX_TRAIL_DOTS;
                    self.trail.drain(0..overflow);
                }
            }

            if raw_t >= 1.0 {
                finished_flight = Some((fl.to.0, fl.to.1, fl.ripple_on_arrive));
            }
        } else {
            if self.drop_angle_deg.abs() > 0.1 {
                self.drop_angle_deg *= 0.8;
                dirty = true;
            } else {
                self.drop_angle_deg = 0.0;
            }
            if (self.drop_scale - 1.0).abs() > 0.005 {
                self.drop_scale = 1.0;
                dirty = true;
            }
        }

        if let Some((fx, fy, click)) = finished_flight {
            self.drop_pos = (fx, fy);
            self.drop_angle_deg = 0.0;
            self.drop_scale = 1.0;
            self.flight = None;
            if click {
                self.ripples.push(RippleAnim {
                    x: fx,
                    y: fy,
                    born: now,
                    kind: RippleKind::Click,
                });
            }
        }

        // Expire old trail dots.
        let trail_before = self.trail.len();
        self.trail
            .retain(|d| now.saturating_duration_since(d.born).as_secs_f32() < TRAIL_LIFE_S);
        if self.trail.len() != trail_before || !self.trail.is_empty() {
            dirty = true;
        }

        // Expire old ripples.
        let rip_before = self.ripples.len();
        self.ripples
            .retain(|r| now.saturating_duration_since(r.born).as_secs_f32() < RIPPLE_LIFE_S);
        if self.ripples.len() != rip_before || !self.ripples.is_empty() {
            dirty = true;
        }

        // Expire error shake.
        if let Some(ss) = self.shake_start {
            if now.saturating_duration_since(ss).as_secs_f32() >= SHAKE_LIFE_S {
                self.shake_start = None;
                self.drop_color = CANOPY;
            }
            dirty = true;
        }

        // Gently transition drop color back toward canopy after done burst settles.
        if self.drop_color != CANOPY && self.shake_start.is_none() && self.ripples.is_empty() {
            let next = lerp_color(self.drop_color, CANOPY, (dt * 4.0).clamp(0.0, 1.0));
            if next != self.drop_color {
                self.drop_color = next;
                dirty = true;
            }
        }

        // Advance / auto-dismiss speech bubble.
        if let Some(b) = &self.bubble {
            let elapsed = now.saturating_duration_since(b.born).as_secs_f32();
            if elapsed >= b.hold_until_s + BUBBLE_FADE_S {
                self.bubble = None;
            }
            dirty = true;
        }

        // Gentle idle breath animation while awake & visible.
        if self.drop_opacity > 0.05 && self.flight.is_none() {
            let idle_s = now.saturating_duration_since(self.last_state_change).as_secs_f32();
            if idle_s >= 2.0 {
                dirty = true;
            }
        }

        dirty
    }

    fn is_animating(&self, now: Instant) -> bool {
        if self.flight.is_some()
            || !self.trail.is_empty()
            || !self.ripples.is_empty()
            || self.shake_start.is_some()
            || self.bubble.is_some()
            || self.smooth_mic > 0.01
        {
            return true;
        }
        let want_op = if self.want_drop_visible() { 1.0 } else { 0.0 };
        if (self.drop_opacity - want_op).abs() > 0.005 {
            return true;
        }
        if self.drop_color != CANOPY {
            return true;
        }
        // Subtle idle breath runs at lower cadence when awake.
        if self.drop_opacity > 0.05 {
            let idle_s = now.saturating_duration_since(self.last_state_change).as_secs_f32();
            return idle_s >= 2.0;
        }
        false
    }

    fn pill_style(&self) -> (String, OverlayColor, OverlayColor) {
        match &self.voice {
            VoiceState::Asleep => (
                "Asleep".into(),
                OverlayColor::rgb(148, 163, 184),
                OverlayColor::rgba(148, 163, 184, 150),
            ),
            VoiceState::Awake => (
                "Awake".into(),
                LANDED,
                OverlayColor::rgba(LANDED.r, LANDED.g, LANDED.b, 200),
            ),
            VoiceState::Listening => (
                "Listening".into(),
                SKY,
                OverlayColor::rgba(SKY.r, SKY.g, SKY.b, 210),
            ),
            VoiceState::Heard => (
                "Heard".into(),
                HOLD,
                OverlayColor::rgba(HOLD.r, HOLD.g, HOLD.b, 210),
            ),
            VoiceState::Other(name) => (
                capitalize(name),
                OverlayColor::rgb(167, 139, 250),
                OverlayColor::rgba(167, 139, 250, 190),
            ),
        }
    }

    fn build_snapshot(&self, bounds: VirtualBounds, target: VirtualBounds) -> OverlaySnapshot {
        self.build_snapshot_at(bounds, target, Instant::now())
    }

    fn build_snapshot_at(&self, bounds: VirtualBounds, target: VirtualBounds, now: Instant) -> OverlaySnapshot {
        let (ox, oy) = virtual_to_canvas(target.x as f32, target.y as f32, bounds);
        let cx = ox + target.width as f32 * 0.5;
        let cy = oy + target.height as f32 * 0.5;

        let pill_w = if self.subtitle.chars().count() > 24 { 340.0 } else { 312.0 };
        let pill_h = if self.subtitle.chars().count() > 24 { 52.0 } else { 46.0 };
        let (title, dot_color, border_color) = self.pill_style();

        let mut items = Vec::with_capacity(20);
        items.push(OverlayItem::StatusPill {
            x: cx - pill_w * 0.5,
            y: oy + 24.0,
            w: pill_w,
            h: pill_h,
            title,
            subtitle: self.subtitle.clone(),
            dot_color,
            border_color,
            mic_level: self.smooth_mic,
        });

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

        // Tapered luminous comet ribbon behind The Drop during flight.
        if self.trail.len() >= 2 {
            let mut ribbon_pts = Vec::with_capacity(self.trail.len());
            for sample in &self.trail {
                let age = now.saturating_duration_since(sample.born).as_secs_f32();
                if age >= TRAIL_LIFE_S {
                    continue;
                }
                let k = (1.0 - age / TRAIL_LIFE_S).clamp(0.0, 1.0) * self.drop_opacity;
                let (tx, ty) = virtual_to_canvas(sample.x, sample.y, bounds);
                ribbon_pts.push((tx + 13.0, ty + 13.0, k));
            }
            if ribbon_pts.len() >= 2 {
                items.push(OverlayItem::TrailRibbon {
                    points: ribbon_pts,
                    color: self.drop_color,
                });
            }
        }

        // Dual shockwave click ripples and done bursts.
        for r in &self.ripples {
            let age = now.saturating_duration_since(r.born).as_secs_f32();
            if age >= RIPPLE_LIFE_S {
                continue;
            }
            let p = (age / RIPPLE_LIFE_S).clamp(0.0, 1.0);
            let ease = 1.0 - (1.0 - p).powi(3);
            let (rx, ry) = virtual_to_canvas(r.x, r.y, bounds);
            match r.kind {
                RippleKind::Click => {
                    // Crisp inner ring
                    items.push(OverlayItem::Ripple {
                        x: rx,
                        y: ry,
                        radius: 5.0 + (26.0 - 5.0) * ease,
                        stroke_width: 2.2 - 1.4 * p,
                        color: OverlayColor::rgba(
                            CANOPY_HI.r,
                            CANOPY_HI.g,
                            CANOPY_HI.b,
                            (220.0 * (1.0 - p)).round() as u8,
                        ),
                    });
                    // Wide outer bloom ring
                    items.push(OverlayItem::Ripple {
                        x: rx,
                        y: ry,
                        radius: 8.0 + (44.0 - 8.0) * ease,
                        stroke_width: 4.5 - 3.0 * p,
                        color: OverlayColor::rgba(
                            CANOPY.r,
                            CANOPY.g,
                            CANOPY.b,
                            (95.0 * (1.0 - p)).round() as u8,
                        ),
                    });
                }
                RippleKind::Done => {
                    items.push(OverlayItem::Ripple {
                        x: rx,
                        y: ry,
                        radius: 8.0 + (36.0 - 8.0) * ease,
                        stroke_width: 2.6 - 1.7 * p,
                        color: OverlayColor::rgba(
                            LANDED.r,
                            LANDED.g,
                            LANDED.b,
                            (210.0 * (1.0 - p)).round() as u8,
                        ),
                    });
                    items.push(OverlayItem::Ripple {
                        x: rx,
                        y: ry,
                        radius: 12.0 + (58.0 - 12.0) * ease,
                        stroke_width: 5.0 - 3.5 * p,
                        color: OverlayColor::rgba(
                            LANDED.r,
                            LANDED.g,
                            LANDED.b,
                            (105.0 * (1.0 - p)).round() as u8,
                        ),
                    });
                }
            }
        }

        // Compute shake & idle breath offset for The Drop.
        let mut shake_x = 0.0;
        if let Some(ss) = self.shake_start {
            let t = now.saturating_duration_since(ss).as_secs_f32();
            if t < SHAKE_LIFE_S {
                let p = t / SHAKE_LIFE_S;
                shake_x = 6.0 * (p * 3.0 * std::f32::consts::TAU).sin() * (1.0 - p);
            }
        }

        let mut breath_scale = 1.0;
        let mut breath_y = 0.0;
        if self.flight.is_none() && self.drop_opacity > 0.05 {
            let idle_s = now.saturating_duration_since(self.last_state_change).as_secs_f32();
            if idle_s >= 2.0 {
                let phase = ((idle_s - 2.0) / 3.6) * std::f32::consts::TAU;
                let wave = phase.sin();
                breath_scale = 1.0 + 0.035 * wave;
                breath_y = -1.8 * wave;
            }
        }

        let (dx, dy) = virtual_to_canvas(self.drop_pos.0 + shake_x, self.drop_pos.1 + breath_y, bounds);
        let bulb_cx = dx + 13.0 * self.drop_scale;
        let bulb_cy = dy + 13.0 * self.drop_scale;

        if self.drop_opacity > 0.01 {
            let pulse = if matches!(self.voice, VoiceState::Listening | VoiceState::Awake) {
                self.smooth_mic.clamp(0.0, 1.0)
            } else {
                0.0
            };
            let glow = if self.flight.is_some() { 0.85 } else { 0.45 + 0.35 * pulse };
            items.push(OverlayItem::DropPointer {
                x: dx,
                y: dy,
                color: self.drop_color,
                scale: self.drop_scale * breath_scale,
                angle_deg: self.drop_angle_deg,
                opacity: self.drop_opacity,
                pulse,
                glow,
            });
        }

        // Floating SpeechBubble anchored beside The Drop's bulb (auto-flips left near right edge).
        if let Some(b) = &self.bubble {
            let elapsed = now.saturating_duration_since(b.born).as_secs_f32();
            let opacity = if elapsed <= b.hold_until_s {
                1.0
            } else {
                1.0 - ((elapsed - b.hold_until_s) / BUBBLE_FADE_S).clamp(0.0, 1.0)
            };
            if opacity > 0.01 {
                let chars_total = b.text.chars().count();
                let visible_chars = if b.type_duration_s <= 0.001 {
                    chars_total
                } else {
                    let frac = (elapsed / b.type_duration_s).clamp(0.0, 1.0);
                    ((chars_total as f32 * frac).ceil() as usize).clamp(1, chars_total)
                };
                let shown: String = b.text.chars().take(visible_chars).collect();
                let (bw, bh) = estimate_bubble_size(&b.text);
                let target_right = ox + target.width as f32 - 16.0;
                let tail_gap = 24.0;
                let tail_left = bulb_cx + tail_gap + bw <= target_right;
                let bx = if tail_left {
                    bulb_cx + tail_gap
                } else {
                    (bulb_cx - tail_gap - bw).max(ox + 16.0)
                };
                let float_y = -5.0 * (1.0 - opacity);
                let by = (bulb_cy - bh * 0.5 + float_y)
                    .clamp(oy + 96.0, oy + target.height as f32 - bh - 16.0);
                let blink_on = ((elapsed * 2.0) as u32) % 2 == 0;
                let show_cursor = (visible_chars < chars_total) || (b.is_heard && opacity > 0.9 && blink_on);
                let fg = if b.is_heard { BUBBLE_FG_HEARD } else { BUBBLE_FG };

                items.push(OverlayItem::SpeechBubble {
                    x: bx,
                    y: by,
                    w: bw,
                    h: bh,
                    text: shown,
                    tail_left,
                    tail_y: bulb_cy + float_y,
                    bg: BUBBLE_BG,
                    border: BUBBLE_BORDER,
                    fg,
                    accent: CANOPY,
                    show_cursor,
                    opacity,
                });
            }
        }

        OverlaySnapshot { items }
    }
}

fn default_subtitle(state: &VoiceState) -> String {
    match state {
        VoiceState::Asleep => "say \"hey pip\"".into(),
        VoiceState::Awake => "ready for command".into(),
        VoiceState::Listening => "listening...".into(),
        VoiceState::Heard => "processing...".into(),
        VoiceState::Other(_) => String::new(),
    }
}

fn capitalize(s: &str) -> String {
    let mut chars = s.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().collect::<String>() + chars.as_str(),
        None => "Status".into(),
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
                println!("  --display <N>  Anchor StatusPill, Drop, and shapes to 1-indexed monitor N (default: primary)");
                println!("Stdin commands:");
                println!("  STATE asleep|awake|listening|heard [text]");
                println!("  LEVEL <0..1>");
                println!("  SHOW circle|box|arrow|highlight|clear");
                println!("  POINTER <x> <y>");
                println!("  CLICK <x> <y>");
                println!("  SAY <text>");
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
        "STATE heard draw a box",
        "DONE",
        "FAIL",
        "SHOW clear",
        "LEVEL 0.0",
        "QUIT",
    ];

    let mut now = Instant::now();
    let mut state = LiveState::new(target, now);
    let initial = state.build_snapshot_at(target, target, now);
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
        let snap = state.build_snapshot_at(target, target, now);
        println!(
            "dry-run: cmd={raw:?} -> state={:?} mic={:.2} shape={:?} drop_op={:.2} items={} quit={should_quit}",
            state.voice,
            state.mic_level,
            state.shape,
            state.drop_opacity,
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
        overlay.update(state.build_snapshot(bounds, target));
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

        let mut last_level_draw = Instant::now();
        let mut should_quit = false;
        while !should_quit {
            let now = Instant::now();
            let timeout = if state.is_animating(now) {
                Duration::from_millis(33)
            } else {
                Duration::from_millis(500)
            };

            let mut need_draw = false;
            match rx.recv_timeout(timeout) {
                Ok(Some(line)) => {
                    match parse_line(&line) {
                        Ok(Some(cmd)) => {
                            let prev_level = state.mic_level;
                            let is_level = matches!(cmd, LiveCmd::Level(_));
                            let now_cmd = Instant::now();
                            if state.apply_at(cmd, now_cmd) {
                                should_quit = true;
                                break;
                            }
                            if is_level {
                                if state.voice == VoiceState::Asleep && prev_level == 0.0 {
                                    state.mic_level = 0.0;
                                    continue;
                                }
                                if (state.mic_level - prev_level).abs() < 0.04
                                    && last_level_draw.elapsed() < Duration::from_millis(80)
                                {
                                    continue;
                                }
                                last_level_draw = Instant::now();
                            }
                            need_draw = true;
                        }
                        Ok(None) => {}
                        Err(e) => eprintln!("freefall-overlay-live: {e}"),
                    }
                }
                Ok(None) => break, // EOF on stdin
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => break,
            }

            // Drain any extra queued commands before rendering this frame.
            while let Ok(msg) = rx.try_recv() {
                match msg {
                    Some(line) => match parse_line(&line) {
                        Ok(Some(cmd)) => {
                            if state.apply_at(cmd, Instant::now()) {
                                should_quit = true;
                                break;
                            }
                            need_draw = true;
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
                overlay.update(state.build_snapshot_at(bounds, target, tick_now));
            }
        }

        overlay.clear();
        overlay.shutdown();
        Ok(())
    }
}
