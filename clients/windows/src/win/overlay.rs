//! Transparent, click-through, topmost layered overlay window for Freefall.
//!
//! Renders self-contained vector shapes and text into a 32-bit premultiplied
//! BGRA DIB section and commits frames via `UpdateLayeredWindow`. The window
//! uses `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW |
//! WS_EX_NOACTIVATE` and requests `WDA_EXCLUDEFROMCAPTURE` so screen capture
//! ignores Freefall's own annotations.

#[cfg(not(windows))]
use std::sync::mpsc::Sender;
#[cfg(not(windows))]
use std::thread::JoinHandle;

/// RGBA color in straight (non-premultiplied) 8-bit channels.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OverlayColor {
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub a: u8,
}

impl OverlayColor {
    pub const fn rgba(r: u8, g: u8, b: u8, a: u8) -> Self {
        Self { r, g, b, a }
    }

    pub const fn rgb(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b, a: 255 }
    }

    /// Converts to premultiplied `[B, G, R, A]` byte order for a 32-bit Win32 DIB.
    pub fn to_premultiplied_bgra(self) -> [u8; 4] {
        premultiply_bgra(self)
    }
}

/// Screen-space rectangle describing the overlay surface in physical pixels.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct VirtualBounds {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

/// Clamps raw virtual desktop dimensions to valid positive sizes.
pub fn compute_virtual_bounds(x: i32, y: i32, width: i32, height: i32) -> VirtualBounds {
    VirtualBounds {
        x,
        y,
        width: width.max(1),
        height: height.max(1),
    }
}

/// Returns the primary monitor rectangle in virtual screen coordinates.
/// On non-Windows targets this returns a default `1920x1080` rectangle at `(0, 0)`.
pub fn primary_monitor_rect() -> VirtualBounds {
    #[cfg(windows)]
    {
        platform::primary_monitor_bounds()
    }
    #[cfg(not(windows))]
    {
        compute_virtual_bounds(0, 0, 1920, 1080)
    }
}

/// Converts virtual screen coordinates `(x, y)` into overlay-canvas local coordinates
/// relative to `bounds`. Useful on multi-monitor desktops where `bounds.x` or `bounds.y`
/// may be negative.
pub fn virtual_to_canvas(x: f32, y: f32, bounds: VirtualBounds) -> (f32, f32) {
    (x - bounds.x as f32, y - bounds.y as f32)
}

/// Vector glyphs so the tag doesn't depend on an emoji or symbol font.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TagIcon {
    Ready,
    Mic,
    Thinking,
    Action,
    Speech,
    Done,
    Error,
    Shield,
    Cancelled,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TargetTag {
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
    pub tail_left: bool,
    pub tail_y: f32,
    pub icon: TagIcon,
    pub lines: Vec<String>,
    pub detail: Vec<String>,
}

const TAG_LINE: f32 = 18.0;
const TAG_INSET: f32 = 35.0;
const TAG_PADDING: f32 = TAG_INSET + 13.0;
const TAG_LAVENDER: OverlayColor = OverlayColor::rgb(0xC4, 0xB5, 0xFD);

/// Wrap by measured width, including long paths or scripts without spaces.
/// Reserve footer rows first so a long summary can't hide the voice controls.
fn wrap_tag(text: &str, width: f32, rows: usize, measure: &impl Fn(&str) -> f32) -> Vec<String> {
    let mut lines = Vec::new();
    let mut rest = text.trim();
    while !rest.is_empty() && lines.len() < rows {
        let mut end = 0;
        let mut space = None;
        for (i, ch) in rest.char_indices() {
            let next = i + ch.len_utf8();
            if ch.is_whitespace() {
                space = Some(i);
            }
            if measure(&rest[..next]) > width {
                end = if i == 0 { next } else { space.unwrap_or(i) };
                break;
            }
            end = next;
        }
        let mut line = rest[..end].trim_end().to_owned();
        rest = rest[end..].trim_start();
        if lines.len() + 1 == rows && !rest.is_empty() {
            while !line.is_empty() && measure(&format!("{line}…")) > width {
                line.pop();
            }
            line.push('…');
        }
        lines.push(line);
    }
    lines
}

impl TargetTag {
    pub fn new(icon: TagIcon, label: &str, detail: &str, max_w: f32, max_h: f32) -> Self {
        let layout = |measure: &dyn Fn(&str) -> f32| {
            let width = (max_w - TAG_PADDING).max(1.0);
            let rows = ((max_h - 16.0) / TAG_LINE).floor().clamp(1.0, 28.0) as usize;
            let detail = wrap_tag(detail, width, rows.saturating_sub(1), &measure);
            let lines = wrap_tag(label, width, rows - detail.len(), &measure);
            let text_w = lines.iter().chain(&detail).map(|s| measure(s)).fold(0.0, f32::max);
            Self {
                x: 0.0,
                y: 0.0,
                w: (text_w + TAG_PADDING).min(max_w),
                h: (16.0 + TAG_LINE * (lines.len() + detail.len()) as f32).min(max_h),
                tail_left: true,
                tail_y: 0.0,
                icon,
                lines,
                detail,
            }
        };
        #[cfg(windows)]
        if let Some(tag) = platform::measure_tag(layout) {
            return tag;
        }
        layout(&|s| s.chars().map(|c| if c.is_ascii() { 8.0 } else { 14.0 }).sum())
    }
}

/// A single drawable annotation in overlay-local pixel coordinates.
#[derive(Debug, Clone, PartialEq)]
pub enum OverlayItem {
    TargetTag(TargetTag),
    Box {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        color: OverlayColor,
        stroke_width: f32,
        radius: f32,
    },
    Highlight {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        fill: OverlayColor,
        border: Option<OverlayColor>,
        stroke_width: f32,
        radius: f32,
    },
    Circle {
        cx: f32,
        cy: f32,
        radius: f32,
        color: OverlayColor,
        fill: Option<OverlayColor>,
        stroke_width: f32,
    },
    Ellipse {
        cx: f32,
        cy: f32,
        rx: f32,
        ry: f32,
        color: OverlayColor,
        fill: Option<OverlayColor>,
        stroke_width: f32,
    },
    Line {
        x1: f32,
        y1: f32,
        x2: f32,
        y2: f32,
        color: OverlayColor,
        stroke_width: f32,
    },
    Arrow {
        x1: f32,
        y1: f32,
        x2: f32,
        y2: f32,
        color: OverlayColor,
        stroke_width: f32,
        head_size: f32,
        curved: bool,
        label: Option<String>,
    },
    Stroke {
        points: Vec<(f32, f32)>,
        color: OverlayColor,
        stroke_width: f32,
    },
    StepBadge {
        cx: f32,
        cy: f32,
        number: u32,
        radius: f32,
        bg: OverlayColor,
        fg: OverlayColor,
    },
    Label {
        x: f32,
        y: f32,
        text: String,
        fg: OverlayColor,
        bg: Option<OverlayColor>,
        font_size: f32,
    },
    Card {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        title: String,
        body: String,
        bg: OverlayColor,
        border: OverlayColor,
        fg: OverlayColor,
    },
    Pointer {
        x: f32,
        y: f32,
        radius: f32,
        color: OverlayColor,
    },
    StatusPill {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        title: String,
        subtitle: String,
        dot_color: OverlayColor,
        border_color: OverlayColor,
        mic_level: f32,
    },
    /// Freefall's teardrop companion cursor ("The Drop"). Hotspot `(x, y)` is the tip.
    DropPointer {
        x: f32,
        y: f32,
        color: OverlayColor,
        scale: f32,
        angle_deg: f32,
        opacity: f32,
        pulse: f32,
        glow: f32,
    },
    /// Anti-aliased ring stroke for click ripples and done bursts.
    Ripple {
        x: f32,
        y: f32,
        radius: f32,
        stroke_width: f32,
        color: OverlayColor,
    },
    /// Anti-aliased filled dot for flight trails.
    TrailDot {
        x: f32,
        y: f32,
        radius: f32,
        color: OverlayColor,
    },
    /// Tapered comet ribbon trail where each point is `(x, y, life_k)` with `life_k` in `0..=1`.
    TrailRibbon {
        points: Vec<(f32, f32, f32)>,
        color: OverlayColor,
    },
    /// Rounded frosted speech bubble with a left or right triangular tail.
    SpeechBubble {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        text: String,
        tail_left: bool,
        tail_y: f32,
        bg: OverlayColor,
        border: OverlayColor,
        fg: OverlayColor,
        accent: OverlayColor,
        show_cursor: bool,
        opacity: f32,
    },
}

/// Complete scene pushed to the overlay window in one atomic update.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct OverlaySnapshot {
    pub items: Vec<OverlayItem>,
}

impl OverlaySnapshot {
    pub fn empty() -> Self {
        Self { items: Vec::new() }
    }
}

/// Converts a straight RGBA color to premultiplied `[B, G, R, A]` bytes.
pub fn premultiply_bgra(c: OverlayColor) -> [u8; 4] {
    let a = c.a as u32;
    let r = (c.r as u32 * a + 127) / 255;
    let g = (c.g as u32 * a + 127) / 255;
    let b = (c.b as u32 * a + 127) / 255;
    [b as u8, g as u8, r as u8, c.a]
}

/// Porter-Duff source-over composite onto a single premultiplied BGRA pixel.
pub fn blend_pixel(dst: &mut [u8], src: OverlayColor, coverage: f32) {
    if coverage <= 0.0 || src.a == 0 {
        return;
    }
    let sa = (src.a as f32 / 255.0) * coverage.clamp(0.0, 1.0);
    if sa <= 0.0 {
        return;
    }
    let inv = 1.0 - sa;
    let sr = (src.r as f32) * sa;
    let sg = (src.g as f32) * sa;
    let sb = (src.b as f32) * sa;
    let sa255 = sa * 255.0;

    let db = dst[0] as f32;
    let dg = dst[1] as f32;
    let dr = dst[2] as f32;
    let da = dst[3] as f32;

    dst[0] = (sb + db * inv).round().clamp(0.0, 255.0) as u8;
    dst[1] = (sg + dg * inv).round().clamp(0.0, 255.0) as u8;
    dst[2] = (sr + dr * inv).round().clamp(0.0, 255.0) as u8;
    dst[3] = (sa255 + da * inv).round().clamp(0.0, 255.0) as u8;
}

/// Computes the 3 vertices `(tip, left, right)` of an arrowhead triangle
/// pointing from `from` toward `tip`.
pub fn arrowhead_vertices(tip: (f32, f32), from: (f32, f32), length: f32, half_width: f32) -> [(f32, f32); 3] {
    let dx = tip.0 - from.0;
    let dy = tip.1 - from.1;
    let dist = (dx * dx + dy * dy).sqrt();
    if dist < 1e-4 {
        return [tip, tip, tip];
    }
    let ux = dx / dist;
    let uy = dy / dist;
    let px = -uy;
    let py = ux;
    let bx = tip.0 - ux * length;
    let by = tip.1 - uy * length;
    [
        tip,
        (bx + px * half_width, by + py * half_width),
        (bx - px * half_width, by - py * half_width),
    ]
}

/// Evaluates a quadratic Bezier curve at parameter `t` in `[0, 1]`.
pub fn quad_bezier_point(p0: (f32, f32), p1: (f32, f32), p2: (f32, f32), t: f32) -> (f32, f32) {
    let u = 1.0 - t;
    let x = u * u * p0.0 + 2.0 * u * t * p1.0 + t * t * p2.0;
    let y = u * u * p0.1 + 2.0 * u * t * p1.1 + t * t * p2.1;
    (x, y)
}

/// Computes a smooth default control point for a curved arrow between `p0` and `p2`.
pub fn curved_arrow_control(p0: (f32, f32), p2: (f32, f32)) -> (f32, f32) {
    let mx = (p0.0 + p2.0) * 0.5;
    let my = (p0.1 + p2.1) * 0.5;
    let dx = p2.0 - p0.0;
    let dy = p2.1 - p0.1;
    let len = (dx * dx + dy * dy).sqrt();
    if len < 1e-4 {
        return (mx, my);
    }
    let offset = (len * 0.22).min(90.0);
    // Offset perpendicular to chord so curves arch naturally.
    (mx - (dy / len) * offset, my + (dx / len) * offset)
}

fn sdf_rounded_rect(px: f32, py: f32, x: f32, y: f32, w: f32, h: f32, radius: f32) -> f32 {
    let hw = (w * 0.5).max(0.0);
    let hh = (h * 0.5).max(0.0);
    let r = radius.clamp(0.0, hw.min(hh));
    let cx = x + hw;
    let cy = y + hh;
    let dx = (px - cx).abs() - (hw - r);
    let dy = (py - cy).abs() - (hh - r);
    let ox = dx.max(0.0);
    let oy = dy.max(0.0);
    (ox * ox + oy * oy).sqrt() + dx.max(dy).min(0.0) - r
}

fn dist_to_segment(px: f32, py: f32, x1: f32, y1: f32, x2: f32, y2: f32) -> f32 {
    let vx = x2 - x1;
    let vy = y2 - y1;
    let wx = px - x1;
    let wy = py - y1;
    let c1 = wx * vx + wy * vy;
    if c1 <= 0.0 {
        return (wx * wx + wy * wy).sqrt();
    }
    let c2 = vx * vx + vy * vy;
    if c2 <= c1 {
        let ex = px - x2;
        let ey = py - y2;
        return (ex * ex + ey * ey).sqrt();
    }
    let t = c1 / c2;
    let bx = x1 + t * vx;
    let by = y1 + t * vy;
    let dx = px - bx;
    let dy = py - by;
    (dx * dx + dy * dy).sqrt()
}

fn point_in_triangle(p: (f32, f32), a: (f32, f32), b: (f32, f32), c: (f32, f32)) -> bool {
    let sign = |p1: (f32, f32), p2: (f32, f32), p3: (f32, f32)| {
        (p1.0 - p3.0) * (p2.1 - p3.1) - (p2.0 - p3.0) * (p1.1 - p3.1)
    };
    let d1 = sign(p, a, b);
    let d2 = sign(p, b, c);
    let d3 = sign(p, c, a);
    let has_neg = d1 < 0.0 || d2 < 0.0 || d3 < 0.0;
    let has_pos = d1 > 0.0 || d2 > 0.0 || d3 > 0.0;
    !(has_neg && has_pos)
}

fn draw_rounded_rect_fill(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    radius: f32,
    color: OverlayColor,
) {
    let x0 = (x - 2.0).floor().max(0.0) as usize;
    let y0 = (y - 2.0).floor().max(0.0) as usize;
    let x1 = (x + w + 2.0).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (y + h + 2.0).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = sdf_rounded_rect(fx, fy, x, y, w, h, radius);
            let cov = (0.5 - d).clamp(0.0, 1.0);
            if cov > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, cov);
            }
        }
    }
}

fn draw_rounded_rect_stroke(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    radius: f32,
    stroke_width: f32,
    color: OverlayColor,
) {
    let half = (stroke_width * 0.5).max(0.5);
    let pad = half + 2.0;
    let x0 = (x - pad).floor().max(0.0) as usize;
    let y0 = (y - pad).floor().max(0.0) as usize;
    let x1 = (x + w + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (y + h + pad).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = sdf_rounded_rect(fx, fy, x, y, w, h, radius).abs() - half;
            let cov = (0.5 - d).clamp(0.0, 1.0);
            if cov > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, cov);
            }
        }
    }
}

fn draw_circle_fill(buf: &mut [u8], bw: usize, bh: usize, cx: f32, cy: f32, r: f32, color: OverlayColor) {
    let pad = r + 2.0;
    let x0 = (cx - pad).floor().max(0.0) as usize;
    let y0 = (cy - pad).floor().max(0.0) as usize;
    let x1 = (cx + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (cy + pad).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let dy = py as f32 + 0.5 - cy;
        let row = py * bw * 4;
        for px in x0..x1 {
            let dx = px as f32 + 0.5 - cx;
            let d = (dx * dx + dy * dy).sqrt() - r;
            let cov = (0.5 - d).clamp(0.0, 1.0);
            if cov > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, cov);
            }
        }
    }
}

fn draw_circle_stroke(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    cx: f32,
    cy: f32,
    r: f32,
    stroke_width: f32,
    color: OverlayColor,
) {
    let half = (stroke_width * 0.5).max(0.5);
    let pad = r + half + 2.0;
    let x0 = (cx - pad).floor().max(0.0) as usize;
    let y0 = (cy - pad).floor().max(0.0) as usize;
    let x1 = (cx + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (cy + pad).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let dy = py as f32 + 0.5 - cy;
        let row = py * bw * 4;
        for px in x0..x1 {
            let dx = px as f32 + 0.5 - cx;
            let d = ((dx * dx + dy * dy).sqrt() - r).abs() - half;
            let cov = (0.5 - d).clamp(0.0, 1.0);
            if cov > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, cov);
            }
        }
    }
}

fn draw_ellipse(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    cx: f32,
    cy: f32,
    rx: f32,
    ry: f32,
    stroke_width: f32,
    color: OverlayColor,
    fill: Option<OverlayColor>,
) {
    let rx = rx.max(1.0);
    let ry = ry.max(1.0);
    let half = (stroke_width * 0.5).max(0.5);
    let pad_x = rx + half + 2.0;
    let pad_y = ry + half + 2.0;
    let x0 = (cx - pad_x).floor().max(0.0) as usize;
    let y0 = (cy - pad_y).floor().max(0.0) as usize;
    let x1 = (cx + pad_x).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (cy + pad_y).ceil().min(bh as f32).max(0.0) as usize;
    let inv_rx = 1.0 / rx;
    let inv_ry = 1.0 / ry;
    let min_r = rx.min(ry);
    for py in y0..y1 {
        let dy = (py as f32 + 0.5 - cy) * inv_ry;
        let row = py * bw * 4;
        for px in x0..x1 {
            let dx = (px as f32 + 0.5 - cx) * inv_rx;
            let k = (dx * dx + dy * dy).sqrt();
            // Approximate Euclidean SDF for the ellipse boundary.
            let d = (k - 1.0) * min_r;
            let idx = row + px * 4;
            if let Some(f) = fill {
                let cov = (0.5 - d).clamp(0.0, 1.0);
                if cov > 0.0 {
                    blend_pixel(&mut buf[idx..idx + 4], f, cov);
                }
            }
            let scov = (0.5 - (d.abs() - half)).clamp(0.0, 1.0);
            if scov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], color, scov);
            }
        }
    }
}

fn draw_segment(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x1: f32,
    y1: f32,
    x2: f32,
    y2: f32,
    stroke_width: f32,
    color: OverlayColor,
) {
    let half = (stroke_width * 0.5).max(0.5);
    let pad = half + 2.0;
    let x0 = (x1.min(x2) - pad).floor().max(0.0) as usize;
    let y0 = (y1.min(y2) - pad).floor().max(0.0) as usize;
    let x_end = (x1.max(x2) + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y_end = (y1.max(y2) + pad).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y_end {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x_end {
            let fx = px as f32 + 0.5;
            let d = dist_to_segment(fx, fy, x1, y1, x2, y2) - half;
            let cov = (0.5 - d).clamp(0.0, 1.0);
            if cov > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, cov);
            }
        }
    }
}

fn draw_filled_triangle(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    verts: [(f32, f32); 3],
    color: OverlayColor,
) {
    let [a, b, c] = verts;
    let min_x = a.0.min(b.0).min(c.0) - 1.5;
    let max_x = a.0.max(b.0).max(c.0) + 1.5;
    let min_y = a.1.min(b.1).min(c.1) - 1.5;
    let max_y = a.1.max(b.1).max(c.1) + 1.5;
    let x0 = min_x.floor().max(0.0) as usize;
    let y0 = min_y.floor().max(0.0) as usize;
    let x1 = max_x.ceil().min(bw as f32).max(0.0) as usize;
    let y1 = max_y.ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            if point_in_triangle((fx, fy), a, b, c) {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, 1.0);
            } else {
                let d = dist_to_segment(fx, fy, a.0, a.1, b.0, b.1)
                    .min(dist_to_segment(fx, fy, b.0, b.1, c.0, c.1))
                    .min(dist_to_segment(fx, fy, c.0, c.1, a.0, a.1));
                let cov = (0.75 - d).clamp(0.0, 1.0);
                if cov > 0.0 {
                    let idx = row + px * 4;
                    blend_pixel(&mut buf[idx..idx + 4], color, cov);
                }
            }
        }
    }
}

fn draw_pointer_ring(buf: &mut [u8], bw: usize, bh: usize, cx: f32, cy: f32, r: f32, color: OverlayColor) {
    let glow_r = r + 10.0;
    let x0 = (cx - glow_r).floor().max(0.0) as usize;
    let y0 = (cy - glow_r).floor().max(0.0) as usize;
    let x1 = (cx + glow_r).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (cy + glow_r).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let dy = py as f32 + 0.5 - cy;
        let row = py * bw * 4;
        for px in x0..x1 {
            let dx = px as f32 + 0.5 - cx;
            let dist = (dx * dx + dy * dy).sqrt();
            let ring_dist = (dist - r).abs();
            if ring_dist < 10.0 {
                let glow = (1.0 - ring_dist / 10.0).powi(2) * 0.45;
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, glow);
            }
        }
    }
    draw_circle_stroke(buf, bw, bh, cx, cy, r, 3.0, color);
    draw_circle_fill(buf, bw, bh, cx, cy, 4.0, color);
}

fn scale_alpha(color: OverlayColor, opacity: f32) -> OverlayColor {
    let a = (color.a as f32 * opacity.clamp(0.0, 1.0)).round().clamp(0.0, 255.0) as u8;
    OverlayColor { a, ..color }
}

/// Linearly interpolates all RGBA channels between `a` and `b` by `t` in `[0, 1]`.
fn lerp_color(a: OverlayColor, b: OverlayColor, t: f32) -> OverlayColor {
    let t = t.clamp(0.0, 1.0);
    let lerp_u8 = |x: u8, y: u8| -> u8 {
        (x as f32 + (y as f32 - x as f32) * t).round().clamp(0.0, 255.0) as u8
    };
    OverlayColor::rgba(
        lerp_u8(a.r, b.r),
        lerp_u8(a.g, b.g),
        lerp_u8(a.b, b.b),
        lerp_u8(a.a, b.a),
    )
}

/// Polynomial smooth minimum for seamless SDF fillets.
fn smin(a: f32, b: f32, k: f32) -> f32 {
    if k <= 0.0 {
        return a.min(b);
    }
    let h = (k - (a - b).abs()).max(0.0) / k;
    a.min(b) - h * h * k * 0.25
}

/// Soft Gaussian-like drop shadow under a rounded rectangle SDF.
#[allow(clippy::too_many_arguments)]
fn draw_soft_shadow(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    r: f32,
    spread: f32,
    offset_y: f32,
    max_alpha: f32,
) {
    let max_alpha = max_alpha.clamp(0.0, 1.0);
    if max_alpha <= 0.0 || spread <= 0.0 || w <= 0.0 || h <= 0.0 {
        return;
    }
    let sy = y + offset_y;
    let pad = spread + 1.0;
    let x0 = (x - pad).floor().max(0.0) as usize;
    let y0 = (sy - pad).floor().max(0.0) as usize;
    let x1 = (x + w + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (sy + h + pad).ceil().min(bh as f32).max(0.0) as usize;
    let black = OverlayColor::rgb(0, 0, 0);
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = sdf_rounded_rect(fx, fy, x, sy, w, h, r);
            if d < spread {
                let cov = if d <= 0.0 {
                    max_alpha
                } else {
                    let t = (1.0 - d / spread).clamp(0.0, 1.0);
                    t * t * max_alpha
                };
                if cov > 0.0 {
                    let idx = row + px * 4;
                    blend_pixel(&mut buf[idx..idx + 4], black, cov);
                }
            }
        }
    }
}

/// Anti-aliased tapered capsule segment interpolating radius and color from `p0` to `p1`.
#[allow(clippy::too_many_arguments)]
fn draw_tapered_capsule(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    p0: (f32, f32),
    p1: (f32, f32),
    r0: f32,
    r1: f32,
    col0: OverlayColor,
    col1: OverlayColor,
) {
    let max_r = r0.max(r1).max(0.0);
    if max_r <= 0.0 || (col0.a == 0 && col1.a == 0) {
        return;
    }
    let pad = max_r + 2.0;
    let x0 = (p0.0.min(p1.0) - pad).floor().max(0.0) as usize;
    let y0 = (p0.1.min(p1.1) - pad).floor().max(0.0) as usize;
    let x1 = (p0.0.max(p1.0) + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (p0.1.max(p1.1) + pad).ceil().min(bh as f32).max(0.0) as usize;
    let vx = p1.0 - p0.0;
    let vy = p1.1 - p0.1;
    let len_sq = vx * vx + vy * vy;
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let t = if len_sq > 1e-6 {
                (((fx - p0.0) * vx + (fy - p0.1) * vy) / len_sq).clamp(0.0, 1.0)
            } else {
                0.0
            };
            let bx = p0.0 + vx * t;
            let by = p0.1 + vy * t;
            let dist = ((fx - bx).powi(2) + (fy - by).powi(2)).sqrt();
            let r = r0 + (r1 - r0) * t;
            let cov = (0.5 - (dist - r)).clamp(0.0, 1.0);
            if cov > 0.0 {
                let col = lerp_color(col0, col1, t);
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], col, cov);
            }
        }
    }
}

/// Renders an obsidian frosted-glass rounded rectangle with vertical gradient,
/// optional top state tint wash, top inner specular sheen, and vertical border gradient.
#[allow(clippy::too_many_arguments)]
fn draw_rounded_rect_glass(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    r: f32,
    top_col: OverlayColor,
    bot_col: OverlayColor,
    border_top: OverlayColor,
    border_bot: OverlayColor,
    inner_tint: OverlayColor,
) {
    if w <= 0.0 || h <= 0.0 {
        return;
    }
    let inv_h = 1.0 / h.max(1.0);
    let inv_w = 1.0 / w.max(1.0);
    let x0 = (x - 2.0).floor().max(0.0) as usize;
    let y0 = (y - 2.0).floor().max(0.0) as usize;
    let x1 = (x + w + 2.0).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (y + h + 2.0).ceil().min(bh as f32).max(0.0) as usize;
    let sheen_col = OverlayColor::rgba(255, 255, 255, 40);

    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let ty = ((fy - y) * inv_h).clamp(0.0, 1.0);
        let fill_col = lerp_color(top_col, bot_col, ty);
        let border_col = lerp_color(border_top, border_bot, ty);
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = sdf_rounded_rect(fx, fy, x, y, w, h, r);
            let idx = row + px * 4;

            let fill_cov = (0.5 - d).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], fill_col, fill_cov);
                if inner_tint.a > 0 {
                    let wash = (1.0 - ty).powi(2) * fill_cov;
                    if wash > 0.0 {
                        blend_pixel(&mut buf[idx..idx + 4], inner_tint, wash);
                    }
                }
                // Top inner 1px specular highlight sheen fading horizontally from center.
                let top_dist = fy - y;
                if top_dist >= 0.5 && top_dist <= 2.3 && d < -0.25 {
                    let tx = ((fx - x) * inv_w).clamp(0.0, 1.0);
                    let horiz = (1.0 - (tx * 2.0 - 1.0).abs()).clamp(0.0, 1.0);
                    let vert = (1.0 - ((top_dist - 1.2).abs() / 1.1)).clamp(0.0, 1.0);
                    let sheen_cov = horiz * vert * fill_cov;
                    if sheen_cov > 0.0 {
                        blend_pixel(&mut buf[idx..idx + 4], sheen_col, sheen_cov);
                    }
                }
            }

            let stroke_cov = (0.5 - (d.abs() - 0.5)).clamp(0.0, 1.0);
            if stroke_cov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], border_col, stroke_cov);
            }
        }
    }
}

/// Renders an ambient colored halo outside a rounded rectangle SDF.
#[allow(clippy::too_many_arguments)]
fn draw_rounded_rect_halo(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    r: f32,
    spread: f32,
    color: OverlayColor,
    max_alpha: f32,
) {
    let max_alpha = max_alpha.clamp(0.0, 1.0);
    if max_alpha <= 0.0 || spread <= 0.0 || color.a == 0 || w <= 0.0 || h <= 0.0 {
        return;
    }
    let pad = spread + 1.0;
    let x0 = (x - pad).floor().max(0.0) as usize;
    let y0 = (y - pad).floor().max(0.0) as usize;
    let x1 = (x + w + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (y + h + pad).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = sdf_rounded_rect(fx, fy, x, y, w, h, r);
            if d > -0.5 && d < spread {
                let t = (1.0 - d.max(0.0) / spread).clamp(0.0, 1.0);
                let cov = t * t * max_alpha;
                if cov > 0.0 {
                    let idx = row + px * 4;
                    blend_pixel(&mut buf[idx..idx + 4], color, cov);
                }
            }
        }
    }
}

/// Exact signed distance to a 2D triangle (negative inside, positive outside).
fn sdf_triangle(p: (f32, f32), p0: (f32, f32), p1: (f32, f32), p2: (f32, f32)) -> f32 {
    let e0 = (p1.0 - p0.0, p1.1 - p0.1);
    let e1 = (p2.0 - p1.0, p2.1 - p1.1);
    let e2 = (p0.0 - p2.0, p0.1 - p2.1);

    let v0 = (p.0 - p0.0, p.1 - p0.1);
    let v1 = (p.0 - p1.0, p.1 - p1.1);
    let v2 = (p.0 - p2.0, p.1 - p2.1);

    let dot = |a: (f32, f32), b: (f32, f32)| a.0 * b.0 + a.1 * b.1;
    let clamp01 = |x: f32| x.clamp(0.0, 1.0);

    let t0 = clamp01(dot(v0, e0) / dot(e0, e0).max(1e-8));
    let t1 = clamp01(dot(v1, e1) / dot(e1, e1).max(1e-8));
    let t2 = clamp01(dot(v2, e2) / dot(e2, e2).max(1e-8));

    let pq0 = (v0.0 - e0.0 * t0, v0.1 - e0.1 * t0);
    let pq1 = (v1.0 - e1.0 * t1, v1.1 - e1.1 * t1);
    let pq2 = (v2.0 - e2.0 * t2, v2.1 - e2.1 * t2);

    let s = (e0.0 * e2.1 - e0.1 * e2.0).signum();
    let d0 = (dot(pq0, pq0), s * (v0.0 * e0.1 - v0.1 * e0.0));
    let d1 = (dot(pq1, pq1), s * (v1.0 * e1.1 - v1.1 * e1.0));
    let d2 = (dot(pq2, pq2), s * (v2.0 * e2.1 - v2.1 * e2.0));

    let dist_sq = d0.0.min(d1.0).min(d2.0);
    let side = d0.1.min(d1.1).min(d2.1);
    -dist_sq.sqrt() * side.signum()
}

/// Renders Freefall's teardrop cursor ("The Drop"), matching `BuddyViews.swift`.
/// Tip `(x, y)` is the hotspot; bulb center sits at `(+13, +13) * scale` rotated by `angle_deg`.
#[allow(clippy::too_many_arguments)]
fn draw_drop_pointer(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    color: OverlayColor,
    scale: f32,
    angle_deg: f32,
    opacity: f32,
    pulse: f32,
    glow: f32,
) {
    let opacity = opacity.clamp(0.0, 1.0);
    let scale = scale.max(0.0);
    if opacity <= 0.0 || scale <= 0.0 {
        return;
    }

    let rad = angle_deg.to_radians();
    let (sin_a, cos_a) = rad.sin_cos();

    // Local coordinates match BuddyViews.swift (28x28 box shifted so tip (3,3) is origin).
    let bulb_local = (13.0 * scale, 13.0 * scale);
    let t1_local = (15.43 * scale, 4.34 * scale);
    let t2_local = (4.34 * scale, 15.43 * scale);
    let bulb_r = 9.0 * scale;
    let tip = (0.0, 0.0);

    let to_world = |lx: f32, ly: f32| -> (f32, f32) {
        (x + lx * cos_a - ly * sin_a, y + lx * sin_a + ly * cos_a)
    };
    let bulb_world = to_world(bulb_local.0, bulb_local.1);

    // 1. Expanding listening ring(s) behind the Drop when `pulse > 0`.
    let pulse = pulse.clamp(0.0, 1.0);
    if pulse > 0.0 {
        let r1 = (11.0 + pulse * 10.0) * scale;
        let ring1 = scale_alpha(color, opacity * 0.55);
        draw_circle_stroke(buf, bw, bh, bulb_world.0, bulb_world.1, r1, 1.6 * scale, ring1);

        let r2 = (14.3 + pulse * 14.3) * scale;
        let ring2 = scale_alpha(color, opacity * 0.22);
        draw_circle_stroke(buf, bw, bh, bulb_world.0, bulb_world.1, r2, 1.2 * scale, ring2);
    }

    // 2. Dual atmospheric bloom underneath the bulb when `glow > 0`.
    let glow = glow.clamp(0.0, 1.0);
    if glow > 0.0 {
        let glow_cx = bulb_world.0;
        let glow_cy = bulb_world.1 + 2.0 * scale;
        let outer_r = 28.0 * scale;
        let inner_r = 15.0 * scale;
        let x0 = (glow_cx - outer_r).floor().max(0.0) as usize;
        let y0 = (glow_cy - outer_r).floor().max(0.0) as usize;
        let x1 = (glow_cx + outer_r).ceil().min(bw as f32).max(0.0) as usize;
        let y1 = (glow_cy + outer_r).ceil().min(bh as f32).max(0.0) as usize;
        for py in y0..y1 {
            let dy = py as f32 + 0.5 - glow_cy;
            let row = py * bw * 4;
            for px in x0..x1 {
                let dx = px as f32 + 0.5 - glow_cx;
                let dist = (dx * dx + dy * dy).sqrt();
                if dist < outer_r {
                    let mut a = 0.0_f32;
                    let t_out = (1.0 - dist / outer_r).clamp(0.0, 1.0);
                    a += t_out * t_out * 0.22 * glow * opacity;
                    if dist < inner_r {
                        let t_in = (1.0 - dist / inner_r).clamp(0.0, 1.0);
                        a += t_in * t_in * 0.36 * glow * opacity;
                    }
                    let idx = row + px * 4;
                    blend_pixel(&mut buf[idx..idx + 4], color, a.clamp(0.0, 1.0));
                }
            }
        }
    }

    // 3. Teardrop body: 3-stop diagonal gradient, inner rim light, glassy crescent,
    //    pinpoint glint, and crisp white 1.5*scale outer border.
    let white = OverlayColor::rgb(255, 255, 255);
    let black = OverlayColor::rgb(0, 0, 0);
    let hi_col = lerp_color(color, white, 0.38);
    let lo_col = lerp_color(color, black, 0.22);
    let outline_half = 0.75 * scale; // 1.5 * scale total stroke width
    let outline_col = OverlayColor::rgba(255, 255, 255, (238.0 * opacity).round().clamp(0.0, 255.0) as u8);
    let spec_col = OverlayColor::rgba(255, 255, 255, (255.0 * 0.52 * opacity).round().clamp(0.0, 255.0) as u8);
    let glint_col = OverlayColor::rgba(255, 255, 255, (255.0 * 0.78 * opacity).round().clamp(0.0, 255.0) as u8);
    let rim_hi_col = OverlayColor::rgba(255, 255, 255, (255.0 * 0.28 * opacity).round().clamp(0.0, 255.0) as u8);
    let rim_lo_col = OverlayColor::rgba(0, 0, 0, (255.0 * 0.16 * opacity).round().clamp(0.0, 255.0) as u8);

    // Glassy crescent via difference of two offset rotated ellipses.
    let spec_center = (9.6 * scale, 9.6 * scale);
    let spec_cut_center = (11.1 * scale, 11.1 * scale);
    let spec_rx = (5.2 * scale).max(0.5);
    let spec_ry = (3.4 * scale).max(0.5);
    let spec_inv_rx = 1.0 / spec_rx;
    let spec_inv_ry = 1.0 / spec_ry;
    let spec_min_r = spec_rx.min(spec_ry);
    let glint_center = (7.2 * scale, 7.2 * scale);
    let glint_r = 1.15 * scale;
    let grad_inv = 1.0 / (22.0 * scale).max(1.0);
    const FRAC_INV_SQRT2: f32 = std::f32::consts::FRAC_1_SQRT_2;

    let pad = 12.5 * scale + outline_half + 2.0;
    let min_x = x.min(bulb_world.0) - pad;
    let max_x = x.max(bulb_world.0) + pad;
    let min_y = y.min(bulb_world.1) - pad;
    let max_y = y.max(bulb_world.1) + pad;
    let x0 = min_x.floor().max(0.0) as usize;
    let y0 = min_y.floor().max(0.0) as usize;
    let x1 = max_x.ceil().min(bw as f32).max(0.0) as usize;
    let y1 = max_y.ceil().min(bh as f32).max(0.0) as usize;

    for py in y0..y1 {
        let wy = py as f32 + 0.5 - y;
        let row = py * bw * 4;
        for px in x0..x1 {
            let wx = px as f32 + 0.5 - x;
            // Inverse rotate back into tip-local coordinates.
            let lx = wx * cos_a + wy * sin_a;
            let ly = -wx * sin_a + wy * cos_a;

            let d_tri = sdf_triangle((lx, ly), tip, t1_local, t2_local);
            let d_circ = ((lx - bulb_local.0).powi(2) + (ly - bulb_local.1).powi(2)).sqrt() - bulb_r;
            let d = d_tri.min(d_circ);

            let idx = row + px * 4;
            let fill_cov = (0.5 - d).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                // 3-stop diagonal gradient: hi -> color -> lo.
                let grad_t = ((lx + ly) * 0.5 * grad_inv).clamp(0.0, 1.0);
                let grad_col = if grad_t < 0.5 {
                    lerp_color(hi_col, color, grad_t * 2.0)
                } else {
                    lerp_color(color, lo_col, (grad_t - 0.5) * 2.0)
                };
                blend_pixel(&mut buf[idx..idx + 4], scale_alpha(grad_col, opacity), fill_cov);

                // Subtle inner rim light (white top-left, dark bottom-right).
                let rim_band = 1.6 * scale;
                if d > -rim_band && d < 0.0 {
                    let rim_t = (1.0 - (-d) / rim_band).clamp(0.0, 1.0);
                    if grad_t < 0.45 {
                        let c = (0.45 - grad_t) / 0.45;
                        blend_pixel(&mut buf[idx..idx + 4], rim_hi_col, rim_t * c * fill_cov);
                    } else if grad_t > 0.55 {
                        let c = (grad_t - 0.55) / 0.45;
                        blend_pixel(&mut buf[idx..idx + 4], rim_lo_col, rim_t * c * fill_cov);
                    }
                }

                // Sharp glassy specular crescent (subtract two offset rotated ellipses).
                let sx = lx - spec_center.0;
                let sy = ly - spec_center.1;
                let ex = (sx - sy) * FRAC_INV_SQRT2 * spec_inv_rx;
                let ey = (sx + sy) * FRAC_INV_SQRT2 * spec_inv_ry;
                let d_outer = ((ex * ex + ey * ey).sqrt() - 1.0) * spec_min_r;

                let cx = lx - spec_cut_center.0;
                let cy = ly - spec_cut_center.1;
                let kx = (cx - cy) * FRAC_INV_SQRT2 * spec_inv_rx;
                let ky = (cx + cy) * FRAC_INV_SQRT2 * spec_inv_ry;
                let d_inner = ((kx * kx + ky * ky).sqrt() - 1.0) * spec_min_r;

                let d_crescent = d_outer.max(-d_inner);
                let spec_cov = (0.5 - d_crescent).clamp(0.0, 1.0) * fill_cov;
                if spec_cov > 0.0 {
                    blend_pixel(&mut buf[idx..idx + 4], spec_col, spec_cov);
                }

                // Tiny pinpoint glint.
                let gd = ((lx - glint_center.0).powi(2) + (ly - glint_center.1).powi(2)).sqrt() - glint_r;
                let glint_cov = (0.5 - gd).clamp(0.0, 1.0) * fill_cov;
                if glint_cov > 0.0 {
                    blend_pixel(&mut buf[idx..idx + 4], glint_col, glint_cov);
                }
            }

            let stroke_cov = (0.5 - (d.abs() - outline_half)).clamp(0.0, 1.0);
            if stroke_cov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], outline_col, stroke_cov);
            }
        }
    }
}

/// Renders a frosted rounded speech bubble with a left or right triangular tail.
/// Renders an obsidian frosted-glass speech bubble with a unified `smin` rounded-fillet tail.
#[allow(clippy::too_many_arguments)]
fn draw_speech_bubble(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    tail_left: bool,
    tail_y: f32,
    _bg: OverlayColor,
    _border: OverlayColor,
    accent: OverlayColor,
    opacity: f32,
) {
    let opacity = opacity.clamp(0.0, 1.0);
    if opacity <= 0.0 || w <= 0.0 || h <= 0.0 {
        return;
    }

    let corner_r = 16.0_f32.min(w * 0.5).min(h * 0.5);
    let tail_len = 8.5_f32;
    let tail_half_h = 6.5_f32;
    let ty_min = y + corner_r.max(tail_half_h + 2.0);
    let ty_max = (y + h - corner_r.max(tail_half_h + 2.0)).max(ty_min);
    let ty = tail_y.clamp(ty_min, ty_max);

    // Tail vertices (base slightly tucked inside the rect edge for a clean fillet).
    let (tail_tip, tail_top, tail_bot) = if tail_left {
        ((x - tail_len, ty), (x + 2.0, ty - tail_half_h), (x + 2.0, ty + tail_half_h))
    } else {
        (
            (x + w + tail_len, ty),
            (x + w - 2.0, ty - tail_half_h),
            (x + w - 2.0, ty + tail_half_h),
        )
    };

    let bubble_sdf = |px: f32, py: f32| -> f32 {
        let d_rect = sdf_rounded_rect(px, py, x, y, w, h, corner_r);
        let d_tail = sdf_triangle((px, py), tail_tip, tail_top, tail_bot);
        smin(d_rect, d_tail, 3.2)
    };

    let top_col = scale_alpha(OverlayColor::rgba(0x1D, 0x21, 0x2C, 232), opacity);
    let bot_col = scale_alpha(OverlayColor::rgba(0x11, 0x13, 0x1B, 240), opacity);
    let border_top = OverlayColor::rgba(255, 255, 255, (42.0 * opacity).round().clamp(0.0, 255.0) as u8);
    let border_bot = OverlayColor::rgba(255, 255, 255, (16.0 * opacity).round().clamp(0.0, 255.0) as u8);
    let accent_wash = scale_alpha(accent, 0.08 * opacity);
    let black = OverlayColor::rgb(0, 0, 0);

    let pad = 20.0_f32;
    let x0 = (x.min(tail_tip.0) - pad).floor().max(0.0) as usize;
    let y0 = (y - pad).floor().max(0.0) as usize;
    let x1 = ((x + w).max(tail_tip.0) + pad).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (y + h + pad + 10.0).ceil().min(bh as f32).max(0.0) as usize;
    let inv_h = 1.0 / h.max(1.0);
    let inv_w = 1.0 / w.max(1.0);

    // 1. Dual soft shadow under the unified bubble + tail SDF.
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let mut sh_a = 0.0_f32;
            let d_far = bubble_sdf(fx, fy - 10.0);
            if d_far < 18.0 {
                let c = if d_far <= 0.0 {
                    0.36 * opacity
                } else {
                    let t = (1.0 - d_far / 18.0).clamp(0.0, 1.0);
                    t * t * 0.36 * opacity
                };
                sh_a += c;
            }
            let d_near = bubble_sdf(fx, fy - 2.0);
            if d_near < 5.0 {
                let c = if d_near <= 0.0 {
                    0.28 * opacity
                } else {
                    let t = (1.0 - d_near / 5.0).clamp(0.0, 1.0);
                    t * t * 0.28 * opacity
                };
                sh_a += c * (1.0 - sh_a);
            }
            if sh_a > 0.0 {
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], black, sh_a.clamp(0.0, 1.0));
            }
        }
    }

    // 2. Unified frosted obsidian body + tail-side accent wash + hairline sheen border.
    for py in y0..y1 {
        let fy = py as f32 + 0.5;
        let ty_norm = ((fy - y) * inv_h).clamp(0.0, 1.0);
        let fill_col = lerp_color(top_col, bot_col, ty_norm);
        let border_col = lerp_color(border_top, border_bot, ty_norm);
        let row = py * bw * 4;
        for px in x0..x1 {
            let fx = px as f32 + 0.5;
            let d = bubble_sdf(fx, fy);
            let idx = row + px * 4;
            let fill_cov = (0.5 - d).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], fill_col, fill_cov);
                // Subtle accent wash fading horizontally from the tail side.
                let tx_norm = ((fx - x) * inv_w).clamp(0.0, 1.0);
                let tail_prox = if tail_left { 1.0 - tx_norm } else { tx_norm };
                let wash = tail_prox * tail_prox * fill_cov;
                if wash > 0.0 {
                    blend_pixel(&mut buf[idx..idx + 4], accent_wash, wash);
                }
            }
            let stroke_cov = (0.5 - (d.abs() - 0.5)).clamp(0.0, 1.0);
            if stroke_cov > 0.0 {
                blend_pixel(&mut buf[idx..idx + 4], border_col, stroke_cov);
            }
        }
    }
}

fn draw_status_dot_glow(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    cx: f32,
    cy: f32,
    core_r: f32,
    color: OverlayColor,
) {
    let glow_r = 12.0_f32;
    let x0 = (cx - glow_r).floor().max(0.0) as usize;
    let y0 = (cy - glow_r).floor().max(0.0) as usize;
    let x1 = (cx + glow_r).ceil().min(bw as f32).max(0.0) as usize;
    let y1 = (cy + glow_r).ceil().min(bh as f32).max(0.0) as usize;
    for py in y0..y1 {
        let dy = py as f32 + 0.5 - cy;
        let row = py * bw * 4;
        for px in x0..x1 {
            let dx = px as f32 + 0.5 - cx;
            let dist = (dx * dx + dy * dy).sqrt();
            if dist < glow_r {
                let t = (1.0 - dist / glow_r).clamp(0.0, 1.0);
                let glow = t * t * 0.58;
                let idx = row + px * 4;
                blend_pixel(&mut buf[idx..idx + 4], color, glow);
            }
        }
    }
    // Subtle outer pulsing ring around the status dot.
    draw_circle_stroke(buf, bw, bh, cx, cy, core_r + 3.4, 1.2, scale_alpha(color, 0.40));
    draw_circle_fill(buf, bw, bh, cx, cy, core_r, color);
    // Tiny white glint.
    draw_circle_fill(
        buf,
        bw,
        bh,
        cx - 1.3,
        cy - 1.3,
        1.4,
        OverlayColor::rgba(255, 255, 255, 220),
    );
}

/// Renders Arc / Linear-style corner bracket accents around a rectangle.
#[allow(clippy::too_many_arguments)]
fn draw_corner_brackets(
    buf: &mut [u8],
    bw: usize,
    bh: usize,
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    arm: f32,
    stroke_w: f32,
    color: OverlayColor,
) {
    let arm = arm.min(w * 0.45).min(h * 0.45).max(0.0);
    if arm <= 0.5 {
        return;
    }
    let x2 = x + w;
    let y2 = y + h;
    // Top-left
    draw_segment(buf, bw, bh, x, y, x + arm, y, stroke_w, color);
    draw_segment(buf, bw, bh, x, y, x, y + arm, stroke_w, color);
    // Top-right
    draw_segment(buf, bw, bh, x2 - arm, y, x2, y, stroke_w, color);
    draw_segment(buf, bw, bh, x2, y, x2, y + arm, stroke_w, color);
    // Bottom-left
    draw_segment(buf, bw, bh, x, y2, x + arm, y2, stroke_w, color);
    draw_segment(buf, bw, bh, x, y2 - arm, x, y2, stroke_w, color);
    // Bottom-right
    draw_segment(buf, bw, bh, x2 - arm, y2, x2, y2, stroke_w, color);
    draw_segment(buf, bw, bh, x2, y2 - arm, x2, y2, stroke_w, color);
}

fn draw_target_tag(buf: &mut [u8], bw: usize, bh: usize, tag: &TargetTag) {
    let (x, y, w, h) = (tag.x, tag.y, tag.w, tag.h);
    let plum = OverlayColor::rgb(0x21, 0x1E, 0x30);
    draw_soft_shadow(buf, bw, bh, x, y, w, h, 10.0, 7.0, 2.0, 0.22);
    draw_rounded_rect_fill(buf, bw, bh, x, y, w, h, 10.0, plum);
    let (base, tip) = if tag.tail_left {
        (x + 1.0, x - 6.0)
    } else {
        (x + w - 1.0, x + w + 6.0)
    };
    let ty = tag.tail_y;
    draw_filled_triangle(buf, bw, bh, [(base, ty - 5.0), (tip, ty), (base, ty + 5.0)], plum);

    let (cx, cy) = (x + 18.0, y + 17.0);
    let c = TAG_LAVENDER;
    let mut path = |points: &[(f32, f32)]| {
        for pair in points.windows(2) {
            let [(a, b), (u, v)] = [pair[0], pair[1]];
            draw_segment(buf, bw, bh, cx + a, cy + b, cx + u, cy + v, 1.7, c);
        }
    };
    match tag.icon {
        TagIcon::Ready => {
            draw_circle_stroke(buf, bw, bh, cx, cy, 6.0, 1.6, c);
            draw_circle_fill(buf, bw, bh, cx, cy, 2.0, c);
        }
        TagIcon::Mic => {
            path(&[
                (-5.5, -1.0),
                (-5.0, 1.5),
                (-3.0, 3.5),
                (0.0, 4.3),
                (3.0, 3.5),
                (5.0, 1.5),
                (5.5, -1.0),
            ]);
            path(&[(0.0, 4.3), (0.0, 7.0)]);
            path(&[(-2.5, 7.0), (2.5, 7.0)]);
            draw_rounded_rect_stroke(buf, bw, bh, cx - 2.5, cy - 7.0, 5.0, 8.4, 2.5, 1.6, c);
        }
        TagIcon::Thinking => {
            for dx in [-5.0, 0.0, 5.0] {
                draw_circle_fill(buf, bw, bh, cx + dx, cy, 1.55, c);
            }
        }
        TagIcon::Action => {
            path(&[(-6.0, -6.0), (6.0, -1.5), (1.0, 0.5), (-1.5, 6.0), (-6.0, -6.0)]);
            path(&[(1.0, 0.5), (6.0, 6.0)]);
        }
        TagIcon::Speech => {
            path(&[(-5.0, 3.5), (-5.5, 6.5), (-1.0, 3.5)]);
            draw_rounded_rect_stroke(buf, bw, bh, cx - 6.5, cy - 5.5, 13.0, 9.0, 3.0, 1.6, c);
        }
        TagIcon::Done => path(&[(-6.0, 0.0), (-2.0, 4.0), (6.0, -4.0)]),
        TagIcon::Error => {
            path(&[(0.0, -3.0), (0.0, 0.5)]);
            draw_circle_fill(buf, bw, bh, cx, cy + 3.0, 1.0, c);
            draw_circle_stroke(buf, bw, bh, cx, cy, 6.6, 1.6, c);
        }
        TagIcon::Shield => {
            path(&[
                (0.0, -7.0),
                (6.0, -4.5),
                (5.0, 2.0),
                (3.5, 4.5),
                (0.0, 7.0),
                (-3.5, 4.5),
                (-5.0, 2.0),
                (-6.0, -4.5),
                (0.0, -7.0),
            ]);
            path(&[(-2.5, -0.5), (-0.5, 1.5), (2.5, -2.0)]);
        }
        TagIcon::Cancelled => {
            path(&[(-4.5, -4.5), (4.5, 4.5)]);
            path(&[(-4.5, 4.5), (4.5, -4.5)]);
        }
    }
}

/// Renders all geometric items in `snapshot` into a premultiplied BGRA buffer
/// of dimensions `width x height`. Text overlays are composited separately on
/// Windows using GDI so this core rasterizer remains OS-neutral and testable.
pub fn render_snapshot_to_buffer(buf: &mut [u8], width: usize, height: usize, snapshot: &OverlaySnapshot) {
    buf.fill(0);
    for item in &snapshot.items {
        match item {
            OverlayItem::TargetTag(tag) => draw_target_tag(buf, width, height, tag),
            OverlayItem::Box {
                x,
                y,
                w,
                h,
                color,
                stroke_width,
                radius,
            } => {
                draw_rounded_rect_stroke(buf, width, height, *x, *y, *w, *h, *radius, *stroke_width, *color);
            }
            OverlayItem::Highlight {
                x,
                y,
                w,
                h,
                fill,
                border,
                stroke_width: _,
                radius,
            } => {
                let accent = border.unwrap_or(*fill);
                // Soft outer glowing aura (14px spread, peak 0.24 alpha).
                draw_rounded_rect_halo(buf, width, height, *x, *y, *w, *h, *radius, 14.0, accent, 0.24);
                // Subtle translucent tint inside + top inner white sheen.
                draw_rounded_rect_fill(buf, width, height, *x, *y, *w, *h, *radius, *fill);
                if *h > 2.0 && *w > 4.0 {
                    draw_segment(
                        buf,
                        width,
                        height,
                        *x + (*radius).max(2.0),
                        *y + 1.0,
                        *x + *w - (*radius).max(2.0),
                        *y + 1.0,
                        1.0,
                        OverlayColor::rgba(255, 255, 255, 44),
                    );
                }
                // Crisp 1.0px hairline border.
                draw_rounded_rect_stroke(buf, width, height, *x, *y, *w, *h, *radius, 1.0, accent);
                // 4 crisp corner bracket accents.
                let bracket_col = OverlayColor {
                    a: 235,
                    ..lerp_color(accent, OverlayColor::rgb(255, 255, 255), 0.25)
                };
                draw_corner_brackets(buf, width, height, *x, *y, *w, *h, 18.0, 2.5, bracket_col);
            }
            OverlayItem::Circle {
                cx,
                cy,
                radius,
                color,
                fill,
                stroke_width,
            } => {
                if let Some(fc) = fill {
                    draw_circle_fill(buf, width, height, *cx, *cy, *radius, *fc);
                }
                draw_circle_stroke(buf, width, height, *cx, *cy, *radius, *stroke_width, *color);
            }
            OverlayItem::Ellipse {
                cx,
                cy,
                rx,
                ry,
                color,
                fill,
                stroke_width,
            } => {
                draw_ellipse(buf, width, height, *cx, *cy, *rx, *ry, *stroke_width, *color, *fill);
            }
            OverlayItem::Line {
                x1,
                y1,
                x2,
                y2,
                color,
                stroke_width,
            } => {
                draw_segment(buf, width, height, *x1, *y1, *x2, *y2, *stroke_width, *color);
            }
            OverlayItem::Arrow {
                x1,
                y1,
                x2,
                y2,
                color,
                stroke_width: _,
                head_size,
                curved,
                label: _,
            } => {
                let steps = 36usize;
                let ctrl = if *curved {
                    curved_arrow_control((*x1, *y1), (*x2, *y2))
                } else {
                    ((*x1 + *x2) * 0.5, (*y1 + *y2) * 0.5)
                };
                let white = OverlayColor::rgb(255, 255, 255);
                let tip_hi = lerp_color(*color, white, 0.30);
                let mut prev = (*x1, *y1);
                let mut prev_t = 0.0_f32;
                for i in 1..=steps {
                    let t = i as f32 / steps as f32;
                    let p = if *curved {
                        quad_bezier_point((*x1, *y1), ctrl, (*x2, *y2), t)
                    } else {
                        (*x1 + (*x2 - *x1) * t, *y1 + (*y2 - *y1) * t)
                    };
                    // Tapered outer soft glow (r=2.5 -> 6.5, fading in from tail).
                    let gr0 = 2.5 + 4.0 * prev_t;
                    let gr1 = 2.5 + 4.0 * t;
                    let gc0 = scale_alpha(*color, 0.04 + 0.16 * prev_t * prev_t);
                    let gc1 = scale_alpha(*color, 0.04 + 0.16 * t * t);
                    draw_tapered_capsule(buf, width, height, prev, p, gr0, gr1, gc0, gc1);

                    // Tapered core stroke (r=0.9 -> 2.4, dim tail to bright tip).
                    let cr0 = 0.9 + 1.5 * prev_t;
                    let cr1 = 0.9 + 1.5 * t;
                    let cc0 = scale_alpha(lerp_color(*color, tip_hi, prev_t), 0.35 + 0.65 * prev_t);
                    let cc1 = scale_alpha(lerp_color(*color, tip_hi, t), 0.35 + 0.65 * t);
                    draw_tapered_capsule(buf, width, height, prev, p, cr0, cr1, cc0, cc1);

                    prev = p;
                    prev_t = t;
                }
                let from_tip = if *curved {
                    quad_bezier_point((*x1, *y1), ctrl, (*x2, *y2), 0.90)
                } else {
                    (*x1, *y1)
                };
                let head_len = head_size.min(18.0).max(10.0);
                let verts = arrowhead_vertices((*x2, *y2), from_tip, head_len, head_len * 0.56);
                // Soft glow under the arrowhead.
                let glow_verts = arrowhead_vertices((*x2, *y2), from_tip, head_len + 4.0, (head_len + 4.0) * 0.64);
                draw_filled_triangle(buf, width, height, glow_verts, scale_alpha(*color, 0.25));
                draw_filled_triangle(buf, width, height, verts, tip_hi);
            }
            OverlayItem::Stroke {
                points,
                color,
                stroke_width,
            } => {
                for pair in points.windows(2) {
                    draw_segment(
                        buf,
                        width,
                        height,
                        pair[0].0,
                        pair[0].1,
                        pair[1].0,
                        pair[1].1,
                        *stroke_width,
                        *color,
                    );
                }
            }
            OverlayItem::StepBadge {
                cx,
                cy,
                number: _,
                radius,
                bg,
                fg,
            } => {
                let drop_shadow = OverlayColor::rgba(0, 0, 0, 90);
                draw_circle_fill(buf, width, height, *cx, *cy + 2.0, *radius + 1.0, drop_shadow);
                draw_circle_fill(buf, width, height, *cx, *cy, *radius, *bg);
                draw_circle_stroke(buf, width, height, *cx, *cy, *radius, 2.0, *fg);
            }
            OverlayItem::Label {
                x,
                y,
                text,
                fg: _,
                bg,
                font_size,
            } => {
                if let Some(bg_col) = bg {
                    let approx_w = (text.chars().count() as f32 * font_size * 0.58).max(24.0) + 16.0;
                    let approx_h = font_size * 1.35 + 10.0;
                    draw_rounded_rect_fill(buf, width, height, *x, *y, approx_w, approx_h, 6.0, *bg_col);
                }
            }
            OverlayItem::Card {
                x,
                y,
                w,
                h,
                title: _,
                body: _,
                bg,
                border,
                fg: _,
            } => {
                let shadow = OverlayColor::rgba(0, 0, 0, 85);
                draw_rounded_rect_fill(buf, width, height, *x + 2.0, *y + 4.0, *w, *h, 10.0, shadow);
                draw_rounded_rect_fill(buf, width, height, *x, *y, *w, *h, 10.0, *bg);
                draw_rounded_rect_stroke(buf, width, height, *x, *y, *w, *h, 10.0, 2.0, *border);
            }
            OverlayItem::Pointer { x, y, radius, color } => {
                draw_pointer_ring(buf, width, height, *x, *y, *radius, *color);
            }
            OverlayItem::StatusPill {
                x,
                y,
                w,
                h,
                title: _,
                subtitle: _,
                dot_color,
                border_color: _,
                mic_level,
            } => {
                let r = (*h * 0.5).min(28.0).max(4.0);
                // Ambient colored halo (18px falloff outside pill SDF).
                draw_rounded_rect_halo(buf, width, height, *x, *y, *w, *h, r, 18.0, *dot_color, 0.24);
                // Dual soft shadow.
                draw_soft_shadow(buf, width, height, *x, *y, *w, *h, r, 16.0, 8.0, 0.34);
                draw_soft_shadow(buf, width, height, *x, *y, *w, *h, r, 4.0, 2.0, 0.28);
                // Midnight-plum obsidian glass body with top specular highlight sheen + subtle state wash.
                let top_col = OverlayColor::rgba(0x1B, 0x16, 0x29, 234);
                let bot_col = OverlayColor::rgba(0x0D, 0x0B, 0x14, 242);
                let border_top = OverlayColor::rgba(0xC4, 0xB5, 0xFD, 56);
                let border_bot = OverlayColor::rgba(0x7C, 0x3A, 0xED, 28);
                let inner_tint = OverlayColor::rgba(dot_color.r, dot_color.g, dot_color.b, 18);
                draw_rounded_rect_glass(
                    buf,
                    width,
                    height,
                    *x,
                    *y,
                    *w,
                    *h,
                    r,
                    top_col,
                    bot_col,
                    border_top,
                    border_bot,
                    inner_tint,
                );

                // Left glowing status dot (r=4.5, white glint r=1.4, glow_r=12, pulsing outer ring).
                let dot_cx = *x + 22.0;
                let dot_cy = *y + (*h * 0.5);
                draw_status_dot_glow(buf, width, height, dot_cx, dot_cy, 4.5, *dot_color);

                // Right-side 5-bar animated voice waveform.
                let bar_w = 3.0_f32;
                let gap = 3.5_f32;
                let bar_r = 1.5_f32;
                let weights = [0.45_f32, 0.80, 1.00, 0.75, 0.50];
                let total_wave_w = weights.len() as f32 * bar_w + (weights.len() - 1) as f32 * gap;
                let start_x = *x + *w - 18.0 - total_wave_w;
                let level = mic_level.clamp(0.0, 1.0);
                let max_bar_h = (*h - 18.0).clamp(6.0, 26.0);
                let min_bar_h = 4.0_f32;
                let white = OverlayColor::rgb(255, 255, 255);
                for (i, weight) in weights.iter().enumerate() {
                    let bx = start_x + i as f32 * (bar_w + gap);
                    let bh = min_bar_h + (max_bar_h - min_bar_h) * level * *weight;
                    let by = dot_cy - bh * 0.5;
                    let peak_col = lerp_color(*dot_color, white, level * *weight * 0.45);
                    let bar_col = scale_alpha(peak_col, 0.42 + 0.58 * level * *weight);
                    draw_rounded_rect_fill(buf, width, height, bx, by, bar_w, bh, bar_r, bar_col);
                }
            }
            OverlayItem::DropPointer {
                x,
                y,
                color,
                scale,
                angle_deg,
                opacity,
                pulse,
                glow,
            } => {
                draw_drop_pointer(buf, width, height, *x, *y, *color, *scale, *angle_deg, *opacity, *pulse, *glow);
            }
            OverlayItem::Ripple {
                x,
                y,
                radius,
                stroke_width,
                color,
            } => {
                if *radius > 0.0 && *stroke_width > 0.0 && color.a > 0 {
                    draw_circle_stroke(buf, width, height, *x, *y, *radius, *stroke_width, *color);
                }
            }
            OverlayItem::TrailDot { x, y, radius, color } => {
                if *radius > 0.0 && color.a > 0 {
                    draw_circle_fill(buf, width, height, *x, *y, *radius, *color);
                }
            }
            OverlayItem::TrailRibbon { points, color } => {
                if color.a > 0 && points.len() >= 2 {
                    let hi = lerp_color(*color, OverlayColor::rgb(255, 255, 255), 0.45);
                    for pair in points.windows(2) {
                        let (x0, y0, k0) = pair[0];
                        let (x1, y1, k1) = pair[1];
                        let k0 = k0.clamp(0.0, 1.0);
                        let k1 = k1.clamp(0.0, 1.0);
                        // Soft outer glow.
                        draw_tapered_capsule(
                            buf,
                            width,
                            height,
                            (x0, y0),
                            (x1, y1),
                            0.8 + 7.5 * k0,
                            0.8 + 7.5 * k1,
                            scale_alpha(*color, 0.16 * k0 * k0),
                            scale_alpha(*color, 0.16 * k1 * k1),
                        );
                        // Bright inner core.
                        draw_tapered_capsule(
                            buf,
                            width,
                            height,
                            (x0, y0),
                            (x1, y1),
                            0.6 + 2.8 * k0,
                            0.6 + 2.8 * k1,
                            scale_alpha(lerp_color(*color, hi, k0), 0.58 * k0.powf(1.5)),
                            scale_alpha(lerp_color(*color, hi, k1), 0.58 * k1.powf(1.5)),
                        );
                    }
                }
            }
            OverlayItem::SpeechBubble {
                x,
                y,
                w,
                h,
                text: _,
                tail_left,
                tail_y,
                bg,
                border,
                fg: _,
                accent,
                show_cursor: _,
                opacity,
            } => {
                draw_speech_bubble(
                    buf,
                    width,
                    height,
                    *x,
                    *y,
                    *w,
                    *h,
                    *tail_left,
                    *tail_y,
                    *bg,
                    *border,
                    *accent,
                    *opacity,
                );
            }
        }
    }
}

#[cfg(windows)]
mod platform {
    use std::ptr::null_mut;
    use std::sync::mpsc::{self, Receiver, Sender};
    use std::thread::{self, JoinHandle};

    use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        AC_SRC_ALPHA, AC_SRC_OVER, ANTIALIASED_QUALITY, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, BLENDFUNCTION,
        CLIP_DEFAULT_PRECIS, CreateCompatibleDC, CreateDIBSection, CreateFontW, DEFAULT_CHARSET, DEFAULT_PITCH,
        DIB_RGB_COLORS, DT_CALCRECT, DT_CENTER, DT_LEFT, DT_NOPREFIX, DT_SINGLELINE, DT_VCENTER, DT_WORDBREAK,
        DeleteDC, DeleteObject, DrawTextW, FF_SWISS, FW_BOLD, FW_NORMAL, FW_SEMIBOLD, GetDC, HBITMAP, HDC, HFONT, HGDIOBJ,
        OUT_TT_PRECIS, ReleaseDC, SelectObject, SetBkColor, SetBkMode, SetTextColor, TRANSPARENT,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetMessageW, GetSystemMetrics, MSG,
        PostMessageW, PostQuitMessage, RegisterClassW, SM_CXSCREEN, SM_CXVIRTUALSCREEN, SM_CYSCREEN,
        SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SW_SHOWNOACTIVATE, SetWindowDisplayAffinity,
        ShowWindow, TranslateMessage, ULW_ALPHA, UpdateLayeredWindow, WDA_EXCLUDEFROMCAPTURE, WM_APP, WM_DESTROY,
        WNDCLASSW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
    };
    use windows::core::w;

    use super::{
        OverlayColor, OverlayItem, OverlaySnapshot, VirtualBounds, blend_pixel, compute_virtual_bounds,
        curved_arrow_control, quad_bezier_point, render_snapshot_to_buffer,
    };

    const WM_APP_OVERLAY: u32 = WM_APP + 0x42;

    pub enum OverlayCmd {
        Update(OverlaySnapshot),
        Clear,
        Shutdown,
    }

    pub struct OverlayInner {
        pub tx: Sender<OverlayCmd>,
        pub hwnd_raw: isize,
        pub thread: Option<JoinHandle<()>>,
        pub bounds: VirtualBounds,
    }

    pub fn virtual_screen_bounds() -> VirtualBounds {
        // SAFETY: querying read-only system metrics.
        unsafe {
            compute_virtual_bounds(
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                GetSystemMetrics(SM_CXVIRTUALSCREEN),
                GetSystemMetrics(SM_CYVIRTUALSCREEN),
            )
        }
    }

    pub fn primary_monitor_bounds() -> VirtualBounds {
        // SAFETY: querying read-only primary display metrics.
        unsafe {
            compute_virtual_bounds(
                0,
                0,
                GetSystemMetrics(SM_CXSCREEN),
                GetSystemMetrics(SM_CYSCREEN),
            )
        }
    }

    /// Measure on a memory DC with the exact same typeface and weight used for drawing.
    pub(super) fn measure_tag(
        layout: impl FnOnce(&dyn Fn(&str) -> f32) -> super::TargetTag,
    ) -> Option<super::TargetTag> {
        // SAFETY: the DC and selected font are local and released after layout.
        unsafe {
            let dc = CreateCompatibleDC(None);
            if dc.is_invalid() {
                return None;
            }
            let font = DibSurface::make_font(14, FW_SEMIBOLD.0 as i32);
            let old = SelectObject(dc, font.into());
            let tag = layout(&|text| {
                let mut wide: Vec<_> = text.encode_utf16().collect();
                let mut rc = RECT::default();
                let _ = DrawTextW(dc, &mut wide, &mut rc, DT_CALCRECT | DT_SINGLELINE | DT_NOPREFIX);
                rc.right as f32
            });
            SelectObject(dc, old);
            let _ = DeleteObject(font.into());
            let _ = DeleteDC(dc);
            Some(tag)
        }
    }

    struct DibSurface {
        hdc: HDC,
        bitmap: HBITMAP,
        old_obj: HGDIOBJ,
        bits: *mut u8,
        width: usize,
        height: usize,
    }

    impl DibSurface {
        fn new(width: usize, height: usize) -> Result<Self, String> {
            let width = width.max(1);
            let height = height.max(1);
            let bmi = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: width as i32,
                    // Negative height selects top-down row order.
                    biHeight: -(height as i32),
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    ..Default::default()
                },
                ..Default::default()
            };
            // SAFETY: creating a memory DC and top-down 32-bit DIB section.
            unsafe {
                let screen_dc = GetDC(None);
                let mem_dc = CreateCompatibleDC(Some(screen_dc));
                ReleaseDC(None, screen_dc);
                if mem_dc.is_invalid() {
                    return Err("CreateCompatibleDC failed".into());
                }
                let mut bits_ptr: *mut core::ffi::c_void = null_mut();
                let bmp = CreateDIBSection(Some(mem_dc), &bmi, DIB_RGB_COLORS, &mut bits_ptr, None, 0)
                    .map_err(|e| format!("CreateDIBSection failed: {e}"))?;
                if bits_ptr.is_null() {
                    let _ = DeleteObject(bmp.into());
                    let _ = DeleteDC(mem_dc);
                    return Err("CreateDIBSection returned null pixel buffer".into());
                }
                let old_obj = SelectObject(mem_dc, bmp.into());
                Ok(Self {
                    hdc: mem_dc,
                    bitmap: bmp,
                    old_obj,
                    bits: bits_ptr.cast(),
                    width,
                    height,
                })
            }
        }

        fn pixels_mut(&mut self) -> &mut [u8] {
            // SAFETY: DIB allocates exactly width * height * 4 bytes and lives until Drop.
            unsafe { std::slice::from_raw_parts_mut(self.bits, self.width * self.height * 4) }
        }

        fn make_font(px_height: i32, weight: i32) -> HFONT {
            // SAFETY: standard Win32 font creation.
            unsafe {
                CreateFontW(
                    -px_height.max(8),
                    0,
                    0,
                    0,
                    weight,
                    0,
                    0,
                    0,
                    DEFAULT_CHARSET,
                    OUT_TT_PRECIS,
                    CLIP_DEFAULT_PRECIS,
                    ANTIALIASED_QUALITY,
                    DEFAULT_PITCH.0 as u32 | FF_SWISS.0 as u32,
                    w!("Segoe UI"),
                )
            }
        }

        /// Draws text using a scratch DIB with uniform grayscale coverage so
        /// GDI never zeroes the alpha byte of the main layered DIB surface.
        #[allow(clippy::too_many_arguments)]
        fn draw_text_alpha(
            &mut self,
            text: &str,
            x: i32,
            y: i32,
            w: i32,
            h: i32,
            font_px: i32,
            bold: bool,
            center: bool,
            fg: OverlayColor,
        ) {
            let weight = if bold { FW_BOLD } else { FW_NORMAL };
            self.draw_weighted_text(text, x, y, w, h, font_px, weight.0 as i32, center, fg);
        }

        #[allow(clippy::too_many_arguments)]
        fn draw_weighted_text(
            &mut self,
            text: &str,
            x: i32,
            y: i32,
            w: i32,
            h: i32,
            font_px: i32,
            weight: i32,
            center: bool,
            fg: OverlayColor,
        ) {
            if text.is_empty() || w <= 0 || h <= 0 || fg.a == 0 {
                return;
            }
            let sw = w.min(1200) as usize;
            let sh = h.min(600) as usize;
            let Ok(mut scratch) = DibSurface::new(sw, sh) else {
                return;
            };
            scratch.pixels_mut().fill(0);
            let font = Self::make_font(font_px, weight);
            let mut wide: Vec<u16> = text.encode_utf16().collect();
            let mut rc = RECT {
                left: 0,
                top: 0,
                right: sw as i32,
                bottom: sh as i32,
            };
            let flags = if center {
                DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX
            } else {
                DT_LEFT | DT_WORDBREAK | DT_NOPREFIX
            };
            // SAFETY: scratch DC, valid font, and UTF-16 buffer.
            unsafe {
                let old_font = SelectObject(scratch.hdc, font.into());
                let _ = SetBkMode(scratch.hdc, TRANSPARENT);
                let _ = SetBkColor(scratch.hdc, COLORREF(0x00000000));
                let _ = SetTextColor(scratch.hdc, COLORREF(0x00FFFFFF));
                let _ = DrawTextW(scratch.hdc, &mut wide, &mut rc, flags);
                SelectObject(scratch.hdc, old_font);
                let _ = DeleteObject(font.into());
            }

            let dst_w = self.width as i32;
            let dst_h = self.height as i32;
            let dst_stride = self.width * 4;
            let src_bytes = scratch.pixels_mut();
            // Copy to avoid overlapping mutable borrows of self.
            let src_copy = src_bytes.to_vec();
            let dst = self.pixels_mut();
            for sy in 0..sh as i32 {
                let dy = y + sy;
                if dy < 0 || dy >= dst_h {
                    continue;
                }
                let srow = sy as usize * sw * 4;
                let drow = dy as usize * dst_stride;
                for sx in 0..sw as i32 {
                    let dx = x + sx;
                    if dx < 0 || dx >= dst_w {
                        continue;
                    }
                    let si = srow + sx as usize * 4;
                    let cov = src_copy[si].max(src_copy[si + 1]).max(src_copy[si + 2]);
                    if cov > 0 {
                        let di = drow + dx as usize * 4;
                        blend_pixel(&mut dst[di..di + 4], fg, cov as f32 / 255.0);
                    }
                }
            }
        }

        fn measure_single_line(&self, text: &str, font_px: i32, bold: bool) -> (i32, i32) {
            if text.is_empty() {
                return (0, font_px);
            }
            let font = Self::make_font(font_px, if bold { FW_BOLD } else { FW_NORMAL }.0 as i32);
            let mut wide: Vec<u16> = text.encode_utf16().collect();
            let mut rc = RECT::default();
            // SAFETY: measuring text into local RECT.
            unsafe {
                let old_font = SelectObject(self.hdc, font.into());
                let _ = DrawTextW(
                    self.hdc,
                    &mut wide,
                    &mut rc,
                    DT_CALCRECT | DT_SINGLELINE | DT_NOPREFIX,
                );
                SelectObject(self.hdc, old_font);
                let _ = DeleteObject(font.into());
            }
            ((rc.right - rc.left).max(1), (rc.bottom - rc.top).max(font_px))
        }

        fn render_snapshot(&mut self, snapshot: &OverlaySnapshot) {
            let w = self.width;
            let h = self.height;
            render_snapshot_to_buffer(self.pixels_mut(), w, h, snapshot);

            for item in &snapshot.items {
                match item {
                    OverlayItem::TargetTag(tag) => {
                        let left = (tag.x + super::TAG_INSET).round() as i32;
                        let width = (tag.w - super::TAG_PADDING + 3.0) as i32;
                        for (row, line) in tag.lines.iter().chain(&tag.detail).enumerate() {
                            let top = tag.y + 8.0 + row as f32 * super::TAG_LINE;
                            let color = if row < tag.lines.len() {
                                OverlayColor::rgb(255, 255, 255)
                            } else {
                                super::TAG_LAVENDER
                            };
                            self.draw_weighted_text(
                                line,
                                left,
                                top.round() as i32,
                                width,
                                super::TAG_LINE as i32,
                                14,
                                FW_SEMIBOLD.0 as i32,
                                false,
                                color,
                            );
                        }
                    }
                    OverlayItem::StepBadge {
                        cx,
                        cy,
                        number,
                        radius,
                        bg: _,
                        fg,
                    } => {
                        let text = number.to_string();
                        let d = (*radius * 2.0).ceil() as i32;
                        let font_px = (*radius * 1.15).round() as i32;
                        self.draw_text_alpha(
                            &text,
                            (*cx - *radius).round() as i32,
                            (*cy - *radius).round() as i32,
                            d,
                            d,
                            font_px,
                            true,
                            true,
                            *fg,
                        );
                    }
                    OverlayItem::Label {
                        x,
                        y,
                        text,
                        fg,
                        bg: _,
                        font_size,
                    } => {
                        let font_px = font_size.round() as i32;
                        let (tw, th) = self.measure_single_line(text, font_px, true);
                        self.draw_text_alpha(
                            text,
                            x.round() as i32 + 8,
                            y.round() as i32 + 5,
                            tw + 8,
                            th + 4,
                            font_px,
                            true,
                            false,
                            *fg,
                        );
                    }
                    OverlayItem::Arrow {
                        x1,
                        y1,
                        x2,
                        y2,
                        color,
                        curved,
                        label: Some(text),
                        ..
                    } => {
                        let (mx, my) = if *curved {
                            let ctrl = curved_arrow_control((*x1, *y1), (*x2, *y2));
                            quad_bezier_point((*x1, *y1), ctrl, (*x2, *y2), 0.5)
                        } else {
                            ((*x1 + *x2) * 0.5, (*y1 + *y2) * 0.5)
                        };
                        let font_px = 14;
                        let (tw, th) = self.measure_single_line(text, font_px, true);
                        let lx = (mx - tw as f32 * 0.5 - 8.0).round() as i32;
                        let ly = (my - th as f32 - 8.0).round() as i32;
                        // Frosted glass pill behind arrow label for contrast over any desktop.
                        let pill_w = (tw + 20) as f32;
                        let pill_h = (th + 10) as f32;
                        let pill_r = pill_h * 0.5;
                        super::draw_soft_shadow(
                            self.pixels_mut(),
                            w,
                            h,
                            lx as f32,
                            ly as f32,
                            pill_w,
                            pill_h,
                            pill_r,
                            10.0,
                            4.0,
                            0.32,
                        );
                        super::draw_rounded_rect_glass(
                            self.pixels_mut(),
                            w,
                            h,
                            lx as f32,
                            ly as f32,
                            pill_w,
                            pill_h,
                            pill_r,
                            OverlayColor::rgba(0x1C, 0x1F, 0x29, 232),
                            OverlayColor::rgba(0x0E, 0x10, 0x17, 240),
                            OverlayColor::rgba(255, 255, 255, 44),
                            OverlayColor::rgba(color.r, color.g, color.b, 80),
                            OverlayColor::rgba(color.r, color.g, color.b, 20),
                        );
                        self.draw_text_alpha(
                            text,
                            lx + 10,
                            ly + 5,
                            tw + 4,
                            th + 2,
                            font_px,
                            true,
                            false,
                            OverlayColor::rgb(0xF8, 0xFA, 0xFC),
                        );
                    }
                    OverlayItem::Card {
                        x,
                        y,
                        w: cw,
                        h: ch,
                        title,
                        body,
                        fg,
                        ..
                    } => {
                        let pad = 14;
                        let inner_w = (*cw as i32 - pad * 2).max(20);
                        let tx = x.round() as i32 + pad;
                        let ty = y.round() as i32 + pad;
                        self.draw_text_alpha(title, tx, ty, inner_w, 30, 17, true, false, *fg);
                        let body_h = (*ch as i32 - pad * 2 - 28).max(20);
                        self.draw_text_alpha(body, tx, ty + 28, inner_w, body_h, 14, false, false, *fg);
                    }
                    OverlayItem::StatusPill {
                        x,
                        y,
                        w: pw,
                        h: ph,
                        title,
                        subtitle,
                        ..
                    } => {
                        let tx = (*x + 38.0).round() as i32;
                        // Reserve 54px right gutter for the 5-bar voice waveform.
                        let inner_w = (*pw - 38.0 - 54.0).max(20.0).round() as i32;
                        let title_fg = OverlayColor::rgb(0xF8, 0xFA, 0xFC);
                        let sub_fg = OverlayColor::rgba(0xB6, 0xC0, 0xD1, 240);
                        let single_line_y = (*y + (*ph - 20.0) * 0.5).round() as i32;
                        if subtitle.is_empty() {
                            self.draw_text_alpha(title, tx, single_line_y, inner_w, 20, 14, true, false, title_fg);
                        } else if subtitle.chars().count() <= 24 {
                            let (tw, _) = self.measure_single_line(title, 14, true);
                            self.draw_text_alpha(title, tx, single_line_y, tw + 4, 20, 14, true, false, title_fg);
                            let sep = format!(" · {subtitle}");
                            let sx = tx + tw + 2;
                            let rem_w = (tx + inner_w - sx).max(0);
                            if rem_w > 12 {
                                self.draw_text_alpha(&sep, sx, single_line_y + 1, rem_w, 18, 12, false, false, sub_fg);
                            }
                        } else {
                            let ty = (*y + 7.0).round() as i32;
                            self.draw_text_alpha(title, tx, ty, inner_w, 20, 14, true, false, title_fg);
                            self.draw_text_alpha(subtitle, tx, ty + 19, inner_w, 18, 12, false, false, sub_fg);
                        }
                    }
                    OverlayItem::SpeechBubble {
                        x,
                        y,
                        w: bw,
                        h: bh,
                        text,
                        fg,
                        accent,
                        show_cursor,
                        opacity,
                        ..
                    } => {
                        let op = opacity.clamp(0.0, 1.0);
                        if op > 0.0 {
                            let pad_x = 12;
                            let pad_y = 9;
                            let inner_w = (*bw as i32 - pad_x * 2).max(1);
                            let inner_h = (*bh as i32 - pad_y * 2).max(1);
                            let tx = x.round() as i32 + pad_x;
                            let ty = y.round() as i32 + pad_y;
                            let text_fg = super::scale_alpha(*fg, op);
                            self.draw_text_alpha(text, tx, ty, inner_w, inner_h, 14, false, false, text_fg);

                            if *show_cursor {
                                let last_line = text.rsplit('\n').next().unwrap_or("");
                                let (lw, _) = self.measure_single_line(last_line, 14, false);
                                let line_h = 18_i32;
                                let line_count = text.lines().count().max(1) as i32;
                                let cursor_x = (tx + (lw % inner_w) + 3).min(tx + inner_w - 3) as f32;
                                let cursor_y = (ty + ((line_count - 1) * line_h).min((inner_h - 15).max(0))) as f32;
                                let cursor_col = super::scale_alpha(
                                    super::lerp_color(*accent, OverlayColor::rgb(255, 255, 255), 0.25),
                                    op,
                                );
                                // Soft radial glow behind the glowing pill cursor.
                                super::draw_circle_fill(
                                    self.pixels_mut(),
                                    w,
                                    h,
                                    cursor_x + 1.5,
                                    cursor_y + 7.5,
                                    6.0,
                                    super::scale_alpha(*accent, 0.22 * op),
                                );
                                super::draw_rounded_rect_fill(
                                    self.pixels_mut(),
                                    w,
                                    h,
                                    cursor_x,
                                    cursor_y,
                                    3.0,
                                    15.0,
                                    1.5,
                                    cursor_col,
                                );
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    #[test]
    fn target_tag_renders_text_and_icon_into_memory_without_a_window() {
        use super::{TagIcon, TargetTag};
        let mut tag = TargetTag::new(TagIcon::Mic, "Listening", "", 240.0, 120.0);
        tag.x = 12.0;
        tag.y = 8.0;
        tag.tail_y = 25.0;
        let mut surface = DibSurface::new(280, 60).unwrap();
        surface.render_snapshot(&OverlaySnapshot {
            items: vec![OverlayItem::TargetTag(tag)],
        });
        let pixels = surface.pixels_mut();
        let pixel = |x: usize, y: usize| &pixels[(280 * y + x) * 4..(280 * y + x + 1) * 4];
        assert_eq!(pixel(44, 25), [0x30, 0x1E, 0x21, 255]);
        assert!(pixel(9, 25)[3] > 200);
        assert!((22..38).any(|x| (17..34).any(|y| pixel(x, y)[0] > 180)));
        assert!((47..150).any(|x| (16..34).any(|y| pixel(x, y)[2] > 200)));
    }

    impl Drop for DibSurface {
        fn drop(&mut self) {
            // SAFETY: restoring previous object before deleting owned GDI handles.
            unsafe {
                SelectObject(self.hdc, self.old_obj);
                let _ = DeleteObject(self.bitmap.into());
                let _ = DeleteDC(self.hdc);
            }
        }
    }

    fn commit_surface(hwnd: HWND, bounds: VirtualBounds, surface: &DibSurface) {
        let dst_pt = POINT {
            x: bounds.x,
            y: bounds.y,
        };
        let size = SIZE {
            cx: bounds.width,
            cy: bounds.height,
        };
        let src_pt = POINT { x: 0, y: 0 };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        // SAFETY: committing our valid 32-bit premultiplied BGRA DIB to our layered window.
        unsafe {
            let _ = UpdateLayeredWindow(
                hwnd,
                None,
                Some(&dst_pt),
                Some(&size),
                Some(surface.hdc),
                Some(&src_pt),
                COLORREF(0),
                Some(&blend),
                ULW_ALPHA,
            );
        }
    }

    extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        match msg {
            WM_DESTROY => {
                // SAFETY: ends this UI thread's message loop.
                unsafe { PostQuitMessage(0) };
                LRESULT(0)
            }
            // SAFETY: default processing for all other messages.
            _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
        }
    }

    pub fn spawn(bounds: VirtualBounds) -> Result<OverlayInner, String> {
        let (tx, rx): (Sender<OverlayCmd>, Receiver<OverlayCmd>) = mpsc::channel();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<isize, String>>();

        let handle = thread::Builder::new()
            .name("freefall-overlay".into())
            .spawn(move || {
                let setup = (|| -> Result<(HWND, DibSurface), String> {
                    // SAFETY: registering class and creating a click-through layered window.
                    unsafe {
                        let instance: HINSTANCE = GetModuleHandleW(None)
                            .map_err(|e| format!("GetModuleHandleW: {e}"))?
                            .into();
                        let class_name = w!("FreefallOverlayWindow");
                        let wc = WNDCLASSW {
                            lpfnWndProc: Some(wndproc),
                            hInstance: instance,
                            lpszClassName: class_name,
                            ..Default::default()
                        };
                        RegisterClassW(&wc);

                        let ex_style = WS_EX_LAYERED
                            | WS_EX_TRANSPARENT
                            | WS_EX_TOPMOST
                            | WS_EX_TOOLWINDOW
                            | WS_EX_NOACTIVATE;
                        let hwnd = CreateWindowExW(
                            ex_style,
                            class_name,
                            w!("Pip Overlay"),
                            WS_POPUP,
                            bounds.x,
                            bounds.y,
                            bounds.width,
                            bounds.height,
                            None,
                            None,
                            Some(instance),
                            None,
                        )
                        .map_err(|e| format!("CreateWindowExW: {e}"))?;

                        // Exclude Freefall's own overlay from screen capture.
                        let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);

                        let mut surface = DibSurface::new(bounds.width as usize, bounds.height as usize)?;
                        surface.pixels_mut().fill(0);
                        commit_surface(hwnd, bounds, &surface);
                        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                        Ok((hwnd, surface))
                    }
                })();

                let (hwnd, mut surface) = match setup {
                    Ok(pair) => {
                        let _ = ready_tx.send(Ok(pair.0.0 as isize));
                        pair
                    }
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };

                let mut msg = MSG::default();
                // SAFETY: standard Win32 message loop owned by this thread.
                unsafe {
                    while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
                        if msg.message == WM_APP_OVERLAY {
                            let mut latest: Option<OverlaySnapshot> = None;
                            let mut clear = false;
                            let mut quit = false;
                            while let Ok(cmd) = rx.try_recv() {
                                match cmd {
                                    OverlayCmd::Update(s) => {
                                        clear = false;
                                        latest = Some(s);
                                    }
                                    OverlayCmd::Clear => {
                                        latest = None;
                                        clear = true;
                                    }
                                    OverlayCmd::Shutdown => {
                                        quit = true;
                                    }
                                }
                            }
                            if quit {
                                let _ = DestroyWindow(hwnd);
                                continue;
                            }
                            if let Some(snapshot) = latest {
                                surface.render_snapshot(&snapshot);
                                commit_surface(hwnd, bounds, &surface);
                            } else if clear {
                                surface.pixels_mut().fill(0);
                                commit_surface(hwnd, bounds, &surface);
                            }
                            continue;
                        }
                        let _ = TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                }
            })
            .map_err(|e| format!("failed to spawn overlay thread: {e}"))?;

        let hwnd_raw = ready_rx
            .recv()
            .map_err(|_| "overlay thread exited before reporting ready".to_string())??;

        Ok(OverlayInner {
            tx,
            hwnd_raw,
            thread: Some(handle),
            bounds,
        })
    }

    pub fn wake(hwnd_raw: isize) {
        if hwnd_raw == 0 {
            return;
        }
        // SAFETY: posting our custom WM_APP message wakes the overlay thread.
        unsafe {
            let _ = PostMessageW(Some(HWND(hwnd_raw as *mut _)), WM_APP_OVERLAY, WPARAM(0), LPARAM(0));
        }
    }
}

/// Thread-safe handle to the overlay window.
///
/// Automatically clears and destroys the window when dropped.
pub struct OverlayHandle {
    #[cfg(windows)]
    inner: platform::OverlayInner,
    #[cfg(not(windows))]
    bounds: VirtualBounds,
    #[cfg(not(windows))]
    _tx: Option<Sender<()>>,
    #[cfg(not(windows))]
    _thread: Option<JoinHandle<()>>,
}

impl OverlayHandle {
    /// Creates an overlay covering the entire virtual desktop.
    pub fn spawn() -> Result<Self, String> {
        #[cfg(windows)]
        {
            Self::spawn_for_bounds(platform::virtual_screen_bounds())
        }
        #[cfg(not(windows))]
        {
            Self::spawn_for_bounds(compute_virtual_bounds(0, 0, 1920, 1080))
        }
    }

    /// Creates an overlay covering a specific pixel rectangle.
    pub fn spawn_for_bounds(bounds: VirtualBounds) -> Result<Self, String> {
        let bounds = compute_virtual_bounds(bounds.x, bounds.y, bounds.width, bounds.height);
        #[cfg(windows)]
        {
            Ok(Self {
                inner: platform::spawn(bounds)?,
            })
        }
        #[cfg(not(windows))]
        {
            Ok(Self {
                bounds,
                _tx: None,
                _thread: None,
            })
        }
    }

    /// Returns the screen-space bounds of this overlay window.
    pub fn bounds(&self) -> VirtualBounds {
        #[cfg(windows)]
        {
            self.inner.bounds
        }
        #[cfg(not(windows))]
        {
            self.bounds
        }
    }

    /// Replaces the currently displayed scene with `snapshot`.
    pub fn update(&self, snapshot: OverlaySnapshot) {
        #[cfg(windows)]
        {
            let _ = self.inner.tx.send(platform::OverlayCmd::Update(snapshot));
            platform::wake(self.inner.hwnd_raw);
        }
        #[cfg(not(windows))]
        {
            let _ = snapshot;
        }
    }

    /// Clears all annotations from the overlay without destroying the window.
    pub fn clear(&self) {
        #[cfg(windows)]
        {
            let _ = self.inner.tx.send(platform::OverlayCmd::Clear);
            platform::wake(self.inner.hwnd_raw);
        }
    }

    /// Destroys the overlay window and joins its UI thread.
    pub fn shutdown(&mut self) {
        #[cfg(windows)]
        {
            if let Some(handle) = self.inner.thread.take() {
                let _ = self.inner.tx.send(platform::OverlayCmd::Shutdown);
                platform::wake(self.inner.hwnd_raw);
                let _ = handle.join();
            }
        }
    }
}

impl Drop for OverlayHandle {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn premultiply_bgra_scales_rgb_and_swaps_red_blue() {
        let half = OverlayColor::rgba(255, 128, 0, 128);
        assert_eq!(premultiply_bgra(half), [0, 64, 128, 128]);
        assert_eq!(premultiply_bgra(OverlayColor::rgba(200, 100, 50, 0)), [0, 0, 0, 0]);
        assert_eq!(premultiply_bgra(OverlayColor::rgb(10, 20, 30)), [30, 20, 10, 255]);
    }

    #[test]
    fn blend_pixel_composites_source_over() {
        let mut px = [0u8, 0, 0, 0];
        blend_pixel(&mut px, OverlayColor::rgba(255, 0, 0, 128), 1.0);
        assert_eq!(px[3], 128);
        assert!(px[2] > 120 && px[2] <= 130);
        assert_eq!(px[1], 0);
        assert_eq!(px[0], 0);
    }

    #[test]
    fn arrowhead_vertices_point_along_direction() {
        let [tip, left, right] = arrowhead_vertices((100.0, 50.0), (0.0, 50.0), 20.0, 10.0);
        assert_eq!(tip, (100.0, 50.0));
        assert!((left.0 - 80.0).abs() < 1e-3);
        assert!((right.0 - 80.0).abs() < 1e-3);
        assert!((left.1 - 60.0).abs() < 1e-3);
        assert!((right.1 - 40.0).abs() < 1e-3);
    }

    #[test]
    fn arrowhead_degenerate_line_returns_tip() {
        let verts = arrowhead_vertices((42.0, 24.0), (42.0, 24.0), 16.0, 8.0);
        assert_eq!(verts, [(42.0, 24.0); 3]);
    }

    #[test]
    fn bezier_midpoint_and_control_offset() {
        let p0 = (0.0, 0.0);
        let p2 = (100.0, 0.0);
        let ctrl = curved_arrow_control(p0, p2);
        assert!((ctrl.0 - 50.0).abs() < 1e-3);
        assert!(ctrl.1 > 0.0);
        let mid = quad_bezier_point(p0, ctrl, p2, 0.5);
        assert!((mid.0 - 50.0).abs() < 1e-3);
        assert!((mid.1 - ctrl.1 * 0.5).abs() < 1e-3);
    }

    #[test]
    fn compute_virtual_bounds_clamps_non_positive_sizes() {
        let b = compute_virtual_bounds(-1920, 0, 0, -50);
        assert_eq!(
            b,
            VirtualBounds {
                x: -1920,
                y: 0,
                width: 1,
                height: 1,
            }
        );
    }

    #[test]
    fn render_snapshot_draws_shapes_into_buffer() {
        let (w, h) = (120usize, 120usize);
        let mut buf = vec![0u8; w * h * 4];
        let snap = OverlaySnapshot {
            items: vec![
                OverlayItem::Highlight {
                    x: 10.0,
                    y: 10.0,
                    w: 40.0,
                    h: 40.0,
                    fill: OverlayColor::rgba(255, 220, 0, 120),
                    border: Some(OverlayColor::rgb(255, 200, 0)),
                    stroke_width: 2.0,
                    radius: 4.0,
                },
                OverlayItem::Pointer {
                    x: 80.0,
                    y: 80.0,
                    radius: 14.0,
                    color: OverlayColor::rgb(0, 200, 255),
                },
            ],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap);
        // Center of highlight should have non-zero alpha.
        let hl_idx = (30 * w + 30) * 4;
        assert!(buf[hl_idx + 3] > 0);
        // Center of pointer dot should have non-zero alpha.
        let pt_idx = (80 * w + 80) * 4;
        assert!(buf[pt_idx + 3] > 0);
        // Untouched corner stays transparent.
        assert_eq!(&buf[0..4], &[0, 0, 0, 0]);
    }

    #[test]
    fn primary_monitor_rect_returns_positive_bounds() {
        let primary = primary_monitor_rect();
        assert_eq!(primary.x, 0);
        assert_eq!(primary.y, 0);
        assert!(primary.width > 0);
        assert!(primary.height > 0);
    }

    #[test]
    fn virtual_to_canvas_maps_negative_origin_multi_monitor() {
        let virtual_bounds = VirtualBounds {
            x: -1920,
            y: -120,
            width: 6400,
            height: 1560,
        };
        assert_eq!(virtual_to_canvas(0.0, 0.0, virtual_bounds), (1920.0, 120.0));
        assert_eq!(virtual_to_canvas(-1920.0, -120.0, virtual_bounds), (0.0, 0.0));
        assert_eq!(virtual_to_canvas(960.0, 540.0, virtual_bounds), (2880.0, 660.0));
    }

    #[test]
    fn tag_wraps_long_unicode_and_preserves_the_approval_prompt() {
        let prompt = "Say “allow” or “cancel” · Cancels in 12s";
        let tag = TargetTag::new(TagIcon::Shield, &"界".repeat(500), prompt, 220.0, 160.0);
        assert!(tag.w <= 220.0 && tag.h <= 160.0);
        assert!(tag.lines.last().unwrap().ends_with('…'));
        assert_eq!(tag.detail.join(" "), prompt);
    }

    #[test]
    fn render_snapshot_draws_status_pill_and_clamps_mic_level() {
        let (w, h) = (360usize, 90usize);
        let mut buf = vec![0u8; w * h * 4];
        let dot = OverlayColor::rgb(16, 185, 129);
        let border = OverlayColor::rgba(16, 185, 129, 200);
        let snap = OverlaySnapshot {
            items: vec![OverlayItem::StatusPill {
                x: 10.0,
                y: 10.0,
                w: 320.0,
                h: 56.0,
                title: "Listening".into(),
                subtitle: "say a command".into(),
                dot_color: dot,
                border_color: border,
                mic_level: 1.5, // Should clamp to 1.0
            }],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap);

        // Dark glass pill interior should be opaque/translucent with dark RGB.
        let body_idx = (38 * w + 180) * 4;
        assert!(buf[body_idx + 3] >= 220);
        assert!(buf[body_idx + 2] < 40 && buf[body_idx + 1] < 40 && buf[body_idx] < 50);

        // Status dot center (10 + 22 = 32, 10 + 28 = 38) should be green-tinted.
        let dot_idx = (38 * w + 32) * 4;
        assert!(buf[dot_idx + 1] > buf[dot_idx + 2]);
        assert!(buf[dot_idx + 3] > 200);

        // Center bar of the 5-bar waveform on the right:
        // total_wave_w = 5 * 3.0 + 4 * 3.5 = 29.0, start_x = 10 + 320 - 18 - 29 = 283.0
        // Bar 2 (weight 1.0) is at bx = 283 + 2 * 6.5 = 296..299, centered at y = 38.
        let wave_idx = (30 * w + 297) * 4;
        assert!(buf[wave_idx + 1] > buf[wave_idx + 2], "expected lit waveform bar at high mic level");

        // Zero mic level should keep the waveform bars short (idle height 4px, so y=30 is dark glass).
        let snap_zero = OverlaySnapshot {
            items: vec![OverlayItem::StatusPill {
                x: 10.0,
                y: 10.0,
                w: 320.0,
                h: 56.0,
                title: "Asleep".into(),
                subtitle: "say hey pip".into(),
                dot_color: dot,
                border_color: border,
                mic_level: -0.5, // Should clamp to 0.0
            }],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap_zero);
        assert!(buf[wave_idx + 1] < 60, "expected idle waveform height at zero mic level");

        // Top-left outside pill + halo stays transparent.
        assert_eq!(&buf[0..4], &[0, 0, 0, 0]);
    }

    #[test]
    fn render_snapshot_draws_drop_pointer_with_pulse_and_glow() {
        let (w, h) = (120usize, 120usize);
        let mut buf = vec![0u8; w * h * 4];
        let snap = OverlaySnapshot {
            items: vec![OverlayItem::DropPointer {
                x: 40.0,
                y: 40.0,
                color: OverlayColor::rgb(14, 165, 233),
                scale: 1.0,
                angle_deg: 12.0,
                opacity: 1.0,
                pulse: 0.6,
                glow: 0.8,
            }],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap);

        // Tip area and bulb region must have non-zero alpha pixels.
        let non_zero_alpha = buf.chunks_exact(4).filter(|px| px[3] > 0).count();
        assert!(non_zero_alpha > 200, "expected DropPointer pixels, got {non_zero_alpha}");
        // Far corner stays untouched.
        assert_eq!(&buf[0..4], &[0, 0, 0, 0]);

        // Zero opacity should leave buffer fully transparent.
        let snap_hidden = OverlaySnapshot {
            items: vec![OverlayItem::DropPointer {
                x: 40.0,
                y: 40.0,
                color: OverlayColor::rgb(14, 165, 233),
                scale: 1.0,
                angle_deg: 0.0,
                opacity: 0.0,
                pulse: 1.0,
                glow: 1.0,
            }],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap_hidden);
        assert!(buf.iter().all(|&b| b == 0));
    }

    #[test]
    fn render_snapshot_draws_ripple_and_trail_dot() {
        let (w, h) = (120usize, 120usize);
        let mut buf = vec![0u8; w * h * 4];
        let snap = OverlaySnapshot {
            items: vec![
                OverlayItem::Ripple {
                    x: 40.0,
                    y: 40.0,
                    radius: 18.0,
                    stroke_width: 2.5,
                    color: OverlayColor::rgba(56, 189, 248, 220),
                },
                OverlayItem::TrailDot {
                    x: 90.0,
                    y: 90.0,
                    radius: 4.0,
                    color: OverlayColor::rgba(56, 189, 248, 180),
                },
            ],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap);

        // Ripple edge at (40 + 18, 40) = (58, 40) should be drawn; center (40, 40) empty.
        let edge_idx = (40 * w + 58) * 4;
        let center_idx = (40 * w + 40) * 4;
        assert!(buf[edge_idx + 3] > 0);
        assert_eq!(buf[center_idx + 3], 0);

        // TrailDot center at (90, 90) should have non-zero alpha.
        let dot_idx = (90 * w + 90) * 4;
        assert!(buf[dot_idx + 3] > 0);
    }

    #[test]
    fn render_snapshot_draws_speech_bubble_left_and_right_tails() {
        let (w, h) = (260usize, 100usize);
        let mut buf = vec![0u8; w * h * 4];

        for tail_left in [true, false] {
            let snap = OverlaySnapshot {
                items: vec![OverlayItem::SpeechBubble {
                    x: 30.0,
                    y: 20.0,
                    w: 180.0,
                    h: 56.0,
                    text: "Listening...".into(),
                    tail_left,
                    tail_y: 48.0,
                    bg: OverlayColor::rgba(24, 28, 36, 235),
                    border: OverlayColor::rgba(255, 255, 255, 60),
                    fg: OverlayColor::rgb(245, 247, 250),
                    accent: OverlayColor::rgb(14, 165, 233),
                    show_cursor: true,
                    opacity: 0.9,
                }],
            };
            render_snapshot_to_buffer(&mut buf, w, h, &snap);

            // Bubble interior has non-zero alpha.
            let body_idx = (48 * w + 120) * 4;
            assert!(buf[body_idx + 3] > 180);

            // Tail tip side has opaque bubble body while opposite side only has soft shadow.
            let tail_probe_x = if tail_left { 25 } else { 215 };
            let other_probe_x = if tail_left { 215 } else { 25 };
            let tail_idx = (48 * w + tail_probe_x) * 4;
            let other_idx = (48 * w + other_probe_x) * 4;
            assert!(buf[tail_idx + 3] > 180, "expected opaque tail pixel for tail_left={tail_left}");
            assert!(
                buf[tail_idx + 3] > buf[other_idx + 3] + 80,
                "expected tail side to be far more opaque than shadow side for tail_left={tail_left}"
            );
        }
    }

    #[test]
    fn lerp_color_and_smin_behave_as_expected() {
        let a = OverlayColor::rgba(0, 100, 200, 100);
        let b = OverlayColor::rgba(100, 200, 250, 200);
        let mid = lerp_color(a, b, 0.5);
        assert_eq!(mid, OverlayColor::rgba(50, 150, 225, 150));
        assert_eq!(lerp_color(a, b, -1.0), a);
        assert_eq!(lerp_color(a, b, 2.0), b);

        // Smooth min is always <= hard min when distances are within k.
        assert!(smin(1.0, 1.0, 3.2) < 1.0);
        assert_eq!(smin(1.0, 10.0, 3.2), 1.0);
        assert_eq!(smin(1.0, 2.0, 0.0), 1.0);
    }

    #[test]
    fn render_snapshot_draws_trail_ribbon_and_tapered_arrow() {
        let (w, h) = (160usize, 120usize);
        let mut buf = vec![0u8; w * h * 4];
        let snap = OverlaySnapshot {
            items: vec![
                OverlayItem::TrailRibbon {
                    points: vec![(10.0, 20.0, 0.1), (40.0, 25.0, 0.5), (80.0, 30.0, 1.0)],
                    color: OverlayColor::rgb(255, 102, 54),
                },
                OverlayItem::Arrow {
                    x1: 20.0,
                    y1: 90.0,
                    x2: 130.0,
                    y2: 70.0,
                    color: OverlayColor::rgb(56, 189, 248),
                    stroke_width: 3.0,
                    head_size: 16.0,
                    curved: true,
                    label: None,
                },
            ],
        };
        render_snapshot_to_buffer(&mut buf, w, h, &snap);

        // Head of ribbon at (80, 30) should be brighter/more opaque than tail at (10, 20).
        let tail_idx = (20 * w + 10) * 4;
        let head_idx = (30 * w + 80) * 4;
        assert!(buf[head_idx + 3] > buf[tail_idx + 3]);

        // Arrow tip at (128, 70) should be drawn.
        let tip_idx = (70 * w + 128) * 4;
        assert!(buf[tip_idx + 3] > 0);
    }
}
