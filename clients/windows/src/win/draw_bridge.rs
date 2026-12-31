//! Bridge from the OS-neutral `x-draw` protocol (`freefall_client_core::draw`)
//! to the Windows overlay renderer ([`super::overlay`]).
//!
//! The conversion is pure: [`DrawState`] / [`DrawCommand`] values become an
//! [`OverlaySnapshot`] (`Vec<OverlayItem>`) that the click-through overlay
//! thread draws. [`OverlayDrawSink`] ties a [`DrawState`] to an
//! [`OverlayHandle`] and implements [`DrawSink`] so the session can route
//! parsed draw lines straight to the overlay.

use std::time::Instant;

use freefall_client_core::draw::{
    DrawColor, DrawCommand, DrawOptions, DrawShape, DrawSink, DrawState, DEFAULT_WIDTH,
};

use super::overlay::{OverlayColor, OverlayHandle, OverlayItem, OverlaySnapshot};

/// Default accent used when a draw line has no `color=` option.
/// Matches Freefall's canopy accent (`#FF6233`).
pub const DEFAULT_COLOR: OverlayColor = OverlayColor::rgb(0xFF, 0x62, 0x33);

pub const LABEL_FONT_SIZE: f32 = 12.5;
pub const TEXT_FONT_SIZE: f32 = 15.0;
pub const STEP_RADIUS: f32 = 13.0;
pub const MARKER_DEFAULT_WIDTH: f32 = 16.0;
pub const CARD_WIDTH: f32 = 260.0;
pub const ANSWER_WIDTH: f32 = 380.0;

const CARD_PADDING: f32 = 14.0;
const CARD_BG: OverlayColor = OverlayColor::rgba(15, 20, 30, 235);
const CARD_FG: OverlayColor = OverlayColor::rgb(243, 244, 246);
const WHITE: OverlayColor = OverlayColor::rgb(255, 255, 255);
/// Where an `answer "..."` with no coordinates lands until a viewport-aware
/// placement is passed in by the caller.
const DEFAULT_ANSWER_POS: (f32, f32) = (16.0, 16.0);

impl From<DrawColor> for OverlayColor {
    fn from(c: DrawColor) -> Self {
        OverlayColor::rgba(c.r, c.g, c.b, c.a)
    }
}

fn with_alpha(color: OverlayColor, factor: f32) -> OverlayColor {
    let a = (color.a as f32 * factor).round().clamp(0.0, 255.0) as u8;
    OverlayColor::rgba(color.r, color.g, color.b, a)
}

fn options_color(options: &DrawOptions) -> OverlayColor {
    options.color.map(OverlayColor::from).unwrap_or(DEFAULT_COLOR)
}

fn stroke_width(options: &DrawOptions) -> f32 {
    if options.width.is_finite() {
        options.width.clamp(1.0, 24.0)
    } else {
        DEFAULT_WIDTH
    }
}

fn normalized_rect(x: f32, y: f32, w: f32, h: f32) -> (f32, f32, f32, f32) {
    let (nx, nw) = if w < 0.0 { (x + w, -w) } else { (x, w) };
    let (ny, nh) = if h < 0.0 { (y + h, -h) } else { (y, h) };
    (nx, ny, nw, nh)
}

fn corner_radius(w: f32, h: f32) -> f32 {
    (w.min(h) / 3.0).clamp(0.0, 8.0)
}

/// Builds the overlay item for a `highlight` box: a translucent fill with a
/// colored border. The protocol's `highlight` and `box` lines parse to the
/// same [`DrawShape::Box`]; [`shape_to_overlay`] draws the outline form, while
/// this helper produces the filled highlight presentation.
pub fn highlight_overlay(
    x: f32,
    y: f32,
    w: f32,
    h: f32,
    color: OverlayColor,
    stroke_width: f32,
) -> OverlayItem {
    let (x, y, w, h) = normalized_rect(x, y, w, h);
    OverlayItem::Highlight {
        x,
        y,
        w,
        h,
        fill: with_alpha(color, 0.16),
        border: Some(color),
        stroke_width,
        radius: corner_radius(w, h),
    }
}

fn label_item(
    x: f32,
    y: f32,
    text: &str,
    fg: OverlayColor,
    bg: Option<OverlayColor>,
    font_size: f32,
) -> OverlayItem {
    OverlayItem::Label {
        x,
        y,
        text: text.to_owned(),
        fg,
        bg,
        font_size,
    }
}

fn pill_label(x: f32, y: f32, text: &str, color: OverlayColor) -> OverlayItem {
    label_item(x, y, text, WHITE, Some(color), LABEL_FONT_SIZE)
}

fn estimate_text_height(text: &str, width: f32, font_size: f32, line_height: f32, extra: f32) -> f32 {
    let chars_per_line = ((width - 2.0 * CARD_PADDING) / (font_size * 0.58)).max(8.0);
    let lines: usize = text
        .lines()
        .map(|line| {
            let n = line.chars().count().max(1) as f32;
            (n / chars_per_line).ceil().max(1.0) as usize
        })
        .sum::<usize>()
        .max(1);
    extra + lines as f32 * line_height
}

fn card_item(x: f32, y: f32, width: f32, body: &str, color: OverlayColor) -> OverlayItem {
    let h = estimate_text_height(body, width, 14.0, 18.0, 52.0);
    OverlayItem::Card {
        x,
        y,
        w: width,
        h,
        title: "Freefall".into(),
        body: body.to_owned(),
        bg: CARD_BG,
        border: color,
        fg: CARD_FG,
    }
}

fn answer_card(x: f32, y: f32, text: &str, color: OverlayColor) -> OverlayItem {
    let h = estimate_text_height(text, ANSWER_WIDTH, 13.0, 19.0, 56.0);
    OverlayItem::Card {
        x,
        y,
        w: ANSWER_WIDTH,
        h,
        title: "Freefall".into(),
        body: text.to_owned(),
        bg: CARD_BG,
        border: color,
        fg: CARD_FG,
    }
}

/// Resolves a `pen` / `marker` start point and relative `(dx, dy)` moves into
/// absolute polyline points.
pub fn resolve_points(x: f32, y: f32, moves: &[(f32, f32)]) -> Vec<(f32, f32)> {
    let mut points = Vec::with_capacity(moves.len() + 1);
    let (mut cx, mut cy) = (x, y);
    points.push((cx, cy));
    for &(dx, dy) in moves {
        cx += dx;
        cy += dy;
        points.push((cx, cy));
    }
    points
}

/// Converts one parsed draw shape and its options into overlay items.
///
/// Element-only shapes (`#N`) have no resolved frame coordinates yet and are
/// skipped; erase and clear control commands produce no items.
pub fn shape_to_overlay(shape: &DrawShape, options: &DrawOptions) -> Vec<OverlayItem> {
    let color = options_color(options);
    let width = stroke_width(options);

    match shape {
        DrawShape::Box {
            x,
            y,
            w,
            h,
            element: None,
            label,
        } => {
            let (x, y, w, h) = normalized_rect(*x, *y, *w, *h);
            let mut items = vec![OverlayItem::Box {
                x,
                y,
                w,
                h,
                color,
                stroke_width: width,
                radius: corner_radius(w, h),
            }];
            if let Some(label) = label.as_deref().filter(|l| !l.is_empty()) {
                items.push(pill_label(x + w + 8.0, y + 4.0, label, color));
            }
            items
        }
        DrawShape::Circle {
            x,
            y,
            r,
            element: None,
            label,
        } => {
            let r = r.abs().max(1.0);
            let mut items = vec![OverlayItem::Circle {
                cx: *x,
                cy: *y,
                radius: r,
                color,
                fill: None,
                stroke_width: width,
            }];
            if let Some(label) = label.as_deref().filter(|l| !l.is_empty()) {
                items.push(pill_label(x + r + 8.0, y - r, label, color));
            }
            items
        }
        DrawShape::Ellipse {
            x,
            y,
            w,
            h,
            element: None,
            label,
        } => {
            let cx = x + w * 0.5;
            let cy = y + h * 0.5;
            let rx = (w.abs() * 0.5).max(1.0);
            let ry = (h.abs() * 0.5).max(1.0);
            let mut items = vec![OverlayItem::Ellipse {
                cx,
                cy,
                rx,
                ry,
                color,
                fill: None,
                stroke_width: width,
            }];
            if let Some(label) = label.as_deref().filter(|l| !l.is_empty()) {
                let (nx, ny, nw, _) = normalized_rect(*x, *y, *w, *h);
                items.push(pill_label(nx + nw + 8.0, ny, label, color));
            }
            items
        }
        DrawShape::Line { x1, y1, x2, y2 } => vec![OverlayItem::Line {
            x1: *x1,
            y1: *y1,
            x2: *x2,
            y2: *y2,
            color,
            stroke_width: width,
        }],
        DrawShape::Arrow {
            x1,
            y1,
            x2,
            y2,
            element: None,
            label,
        } => vec![OverlayItem::Arrow {
            x1: *x1,
            y1: *y1,
            x2: *x2,
            y2: *y2,
            color,
            stroke_width: width,
            head_size: (11.0 + width * 1.6).max(12.0),
            curved: !options.straight,
            label: label.clone().filter(|l| !l.is_empty()),
        }],
        DrawShape::Stroke { points } => {
            if points.len() < 2 {
                return Vec::new();
            }
            vec![OverlayItem::Stroke {
                points: points.clone(),
                color,
                stroke_width: width,
            }]
        }
        DrawShape::Step {
            k,
            x,
            y,
            element: None,
            label,
        } => {
            let mut items = vec![OverlayItem::StepBadge {
                cx: *x,
                cy: *y,
                number: *k,
                radius: STEP_RADIUS,
                bg: color,
                fg: WHITE,
            }];
            if let Some(label) = label.as_deref().filter(|l| !l.is_empty()) {
                items.push(pill_label(*x + STEP_RADIUS + 8.0, y - 13.0, label, color));
            }
            items
        }
        DrawShape::Label {
            x,
            y,
            element: None,
            text,
        } => vec![pill_label(*x, *y, text, color)],
        DrawShape::Card {
            x,
            y,
            element: None,
            text,
        } => vec![card_item(*x, *y, CARD_WIDTH, text, color)],
        DrawShape::Text { x, y, text } => vec![label_item(
            *x,
            *y,
            text,
            color,
            None,
            TEXT_FONT_SIZE,
        )],
        DrawShape::Pen { x, y, moves } => {
            let points = resolve_points(*x, *y, moves);
            if points.len() < 2 {
                return Vec::new();
            }
            vec![OverlayItem::Stroke {
                points,
                color,
                stroke_width: width,
            }]
        }
        DrawShape::Marker { x, y, moves } => {
            let points = resolve_points(*x, *y, moves);
            if points.len() < 2 {
                return Vec::new();
            }
            // The parser cannot tell an explicit `width=3` from the default, so
            // the default width gets the thicker highlighter stroke.
            let marker_width = if (options.width - DEFAULT_WIDTH).abs() < f32::EPSILON {
                MARKER_DEFAULT_WIDTH
            } else {
                width
            };
            vec![OverlayItem::Stroke {
                points,
                color: with_alpha(color, 0.38),
                stroke_width: marker_width,
            }]
        }
        DrawShape::Answer {
            x,
            y,
            element,
            text,
        } => {
            if element.is_some() {
                return Vec::new();
            }
            let (x, y) = match (*x, *y) {
                (Some(x), Some(y)) => (x, y),
                _ => DEFAULT_ANSWER_POS,
            };
            vec![answer_card(x, y, text, color)]
        }
        // Element-only shapes have no resolved frame coordinates yet.
        DrawShape::Box { element: Some(_), .. }
        | DrawShape::Circle { element: Some(_), .. }
        | DrawShape::Ellipse { element: Some(_), .. }
        | DrawShape::Arrow { element: Some(_), .. }
        | DrawShape::Step { element: Some(_), .. }
        | DrawShape::Label { element: Some(_), .. }
        | DrawShape::Card { element: Some(_), .. } => Vec::new(),
        // `erase` and `clear` are control commands applied by `DrawState`.
        DrawShape::EraseById { .. } | DrawShape::EraseRect { .. } | DrawShape::Clear => Vec::new(),
    }
}

/// Converts one parsed draw command into overlay items.
pub fn command_to_overlay(cmd: &DrawCommand) -> Vec<OverlayItem> {
    shape_to_overlay(&cmd.shape, &cmd.options)
}

/// Builds the overlay snapshot for the live drawings in `state` at `now`,
/// skipping entries whose TTL has elapsed.
pub fn snapshot_from_state_at(state: &DrawState, now: Instant) -> OverlaySnapshot {
    let mut items = Vec::new();
    for entry in state.entries() {
        if entry.expires_at.is_some_and(|exp| now >= exp) {
            continue;
        }
        items.extend(command_to_overlay(&entry.command));
    }
    OverlaySnapshot { items }
}

/// Builds the overlay snapshot for the live drawings in `state`.
pub fn snapshot_from_state(state: &DrawState) -> OverlaySnapshot {
    snapshot_from_state_at(state, Instant::now())
}

/// A [`DrawSink`] that keeps the `x-draw` scene state and pushes each change
/// to the Windows click-through overlay.
///
/// Supports both eager (`OverlayDrawSink::spawn`) and lazy (`OverlayDrawSink::lazy`)
/// window creation; lazy mode avoids allocating the full virtual-desktop layered
/// DIB until the first actual draw command arrives.
pub struct OverlayDrawSink {
    state: DrawState,
    handle: Option<OverlayHandle>,
    lazy: bool,
}

impl OverlayDrawSink {
    pub fn new(handle: OverlayHandle) -> Self {
        Self {
            state: DrawState::new(),
            handle: Some(handle),
            lazy: false,
        }
    }

    /// Spawns the Win32 overlay window immediately and wraps it in a draw sink.
    pub fn spawn() -> Result<Self, String> {
        Ok(Self::new(OverlayHandle::spawn()?))
    }

    /// Creates a draw sink that spawns the Win32 overlay window only on the
    /// first non-empty drawing command (zero startup latency / memory when unused).
    pub fn lazy() -> Self {
        Self {
            state: DrawState::new(),
            handle: None,
            lazy: true,
        }
    }

    pub fn state(&self) -> &DrawState {
        &self.state
    }

    pub fn handle(&self) -> Option<&OverlayHandle> {
        self.handle.as_ref()
    }

    pub fn snapshot(&self) -> OverlaySnapshot {
        snapshot_from_state(&self.state)
    }

    fn ensure_handle(&mut self) -> Result<&OverlayHandle, String> {
        if self.handle.is_none() && self.lazy {
            self.handle = Some(OverlayHandle::spawn()?);
        }
        self.handle
            .as_ref()
            .ok_or_else(|| "overlay handle unavailable".to_string())
    }

    fn publish(&mut self) -> Result<(), String> {
        let snapshot = snapshot_from_state(&self.state);
        if snapshot.items.is_empty() {
            if let Some(handle) = &self.handle {
                handle.clear();
            }
        } else {
            let handle = self.ensure_handle()?;
            handle.update(snapshot);
        }
        Ok(())
    }
}

impl DrawSink for OverlayDrawSink {
    fn apply(&mut self, cmd: &DrawCommand) -> Result<(), String> {
        if matches!(cmd.shape, DrawShape::Clear) {
            self.clear();
            return Ok(());
        }
        let now = Instant::now();
        self.state.apply_at(cmd, now)?;
        self.publish()
    }

    fn clear(&mut self) {
        self.state.clear();
        if let Some(handle) = &self.handle {
            handle.clear();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    use freefall_client_core::draw::{DEFAULT_TTL, parse_draw_line};

    fn state_of(lines: &[&str]) -> DrawState {
        let mut state = DrawState::new();
        for line in lines {
            let cmd = parse_draw_line(line).unwrap_or_else(|| panic!("line did not parse: {line}"));
            state.apply(&cmd).unwrap();
        }
        state
    }

    #[test]
    fn converts_shapes() {
        let state = state_of(&[
            "box 10 20 100 50",
            "circle 50 60 25",
            "ellipse 1 2 30 40",
            "line 0 0 100 100",
            "stroke 1 2 3 4 5 6",
            "step 3 200 300",
            r#"label 10 20 "Hello""#,
            r#"card 30 40 "Note""#,
            r#"text 50 60 "Title""#,
        ]);
        let snap = snapshot_from_state(&state);
        assert_eq!(snap.items.len(), 9, "{:#?}", snap.items);
        assert_eq!(
            snap.items[0],
            OverlayItem::Box {
                x: 10.0,
                y: 20.0,
                w: 100.0,
                h: 50.0,
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
                radius: corner_radius(100.0, 50.0),
            }
        );
        assert_eq!(
            snap.items[1],
            OverlayItem::Circle {
                cx: 50.0,
                cy: 60.0,
                radius: 25.0,
                color: DEFAULT_COLOR,
                fill: None,
                stroke_width: 3.0,
            }
        );
        assert_eq!(
            snap.items[2],
            OverlayItem::Ellipse {
                cx: 16.0,
                cy: 22.0,
                rx: 15.0,
                ry: 20.0,
                color: DEFAULT_COLOR,
                fill: None,
                stroke_width: 3.0,
            }
        );
        assert_eq!(
            snap.items[3],
            OverlayItem::Line {
                x1: 0.0,
                y1: 0.0,
                x2: 100.0,
                y2: 100.0,
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
            }
        );
        assert_eq!(
            snap.items[4],
            OverlayItem::Stroke {
                points: vec![(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)],
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
            }
        );
        assert_eq!(
            snap.items[5],
            OverlayItem::StepBadge {
                cx: 200.0,
                cy: 300.0,
                number: 3,
                radius: STEP_RADIUS,
                bg: DEFAULT_COLOR,
                fg: WHITE,
            }
        );
        assert_eq!(
            snap.items[6],
            OverlayItem::Label {
                x: 10.0,
                y: 20.0,
                text: "Hello".into(),
                fg: WHITE,
                bg: Some(DEFAULT_COLOR),
                font_size: LABEL_FONT_SIZE,
            }
        );
        assert!(matches!(
            &snap.items[7],
            OverlayItem::Card { x, y, title, body, border, .. }
                if *x == 30.0 && *y == 40.0 && title == "Freefall" && body == "Note" && *border == DEFAULT_COLOR
        ));
        assert_eq!(
            snap.items[8],
            OverlayItem::Label {
                x: 50.0,
                y: 60.0,
                text: "Title".into(),
                fg: DEFAULT_COLOR,
                bg: None,
                font_size: TEXT_FONT_SIZE,
            }
        );
    }

    #[test]
    fn converts_colors_and_options() {
        let state = state_of(&[
            "box 10 20 100 50 red",
            "circle 5 6 7 color=#11223380 width=5",
            "arrow 1 2 3 4 blue",
        ]);
        let snap = snapshot_from_state(&state);
        assert!(matches!(
            snap.items[0],
            OverlayItem::Box {
                color: OverlayColor {
                    r: 0xFF,
                    g: 0x3B,
                    b: 0x30,
                    a: 255
                },
                stroke_width: 3.0,
                ..
            }
        ));
        assert!(matches!(
            snap.items[1],
            OverlayItem::Circle {
                color: OverlayColor {
                    r: 0x11,
                    g: 0x22,
                    b: 0x33,
                    a: 0x80
                },
                stroke_width: 5.0,
                ..
            }
        ));
        assert!(matches!(
            snap.items[2],
            OverlayItem::Arrow {
                color: OverlayColor {
                    r: 0x00,
                    g: 0x7A,
                    b: 0xFF,
                    a: 255
                },
                ..
            }
        ));
        assert_eq!(
            OverlayColor::from(DrawColor::rgba(1, 2, 3, 4)),
            OverlayColor::rgba(1, 2, 3, 4)
        );
    }

    #[test]
    fn converts_arrows_with_straight_option() {
        let state = state_of(&[r#"arrow 10 20 30 40 "go" straight"#]);
        assert_eq!(
            snapshot_from_state(&state).items,
            vec![OverlayItem::Arrow {
                x1: 10.0,
                y1: 20.0,
                x2: 30.0,
                y2: 40.0,
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
                head_size: 11.0 + 3.0 * 1.6,
                curved: false,
                label: Some("go".into()),
            }]
        );

        let curved = state_of(&[r#"arrow 10 20 30 40 "go""#]);
        assert!(matches!(
            snapshot_from_state(&curved).items[..],
            [OverlayItem::Arrow { curved: true, .. }]
        ));

        let plain = state_of(&["arrow 10 20 30 40 straight"]);
        assert!(matches!(
            snapshot_from_state(&plain).items[..],
            [OverlayItem::Arrow {
                curved: false,
                label: None,
                ..
            }]
        ));

        let element_only = state_of(&[r##"arrow #5 "here""##]);
        assert!(snapshot_from_state(&element_only).items.is_empty());
    }

    #[test]
    fn resolves_relative_pen_and_marker_strokes() {
        let pen = state_of(&["pen 10 20 5 -3 4 4"]);
        assert_eq!(
            snapshot_from_state(&pen).items,
            vec![OverlayItem::Stroke {
                points: vec![(10.0, 20.0), (15.0, 17.0), (19.0, 21.0)],
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
            }]
        );

        let marker = state_of(&["marker 10 20 50 0 yellow"]);
        let items = snapshot_from_state(&marker).items;
        assert_eq!(items.len(), 1);
        match &items[0] {
            OverlayItem::Stroke {
                points,
                color,
                stroke_width,
            } => {
                assert_eq!(points, &vec![(10.0, 20.0), (60.0, 20.0)]);
                assert_eq!((color.r, color.g, color.b), (0xFF, 0xCC, 0x00));
                assert_eq!(*stroke_width, MARKER_DEFAULT_WIDTH);
            }
            other => panic!("expected stroke, got {other:?}"),
        }

        let explicit = state_of(&["marker 10 20 50 0 width=8"]);
        assert!(matches!(
            snapshot_from_state(&explicit).items[0],
            OverlayItem::Stroke {
                stroke_width: 8.0,
                ..
            }
        ));

        // A pen with no relative moves has no drawable segment.
        let empty_pen = DrawCommand {
            shape: DrawShape::Pen {
                x: 1.0,
                y: 2.0,
                moves: Vec::new(),
            },
            options: DrawOptions::default(),
        };
        assert!(command_to_overlay(&empty_pen).is_empty());
    }

    #[test]
    fn empty_clear_and_erase_states() {
        assert_eq!(snapshot_from_state(&DrawState::new()), OverlaySnapshot::empty());

        let t0 = Instant::now();
        let mut state = DrawState::new();
        let box_cmd = parse_draw_line("box 10 20 100 50 @a").unwrap();
        state.apply_at(&box_cmd, t0).unwrap();
        assert_eq!(snapshot_from_state_at(&state, t0).items.len(), 1);
        // TTL expiry hides the item without a clear command.
        assert!(
            snapshot_from_state_at(&state, t0 + DEFAULT_TTL + Duration::from_millis(1))
                .items
                .is_empty()
        );
        let clear = parse_draw_line("clear").unwrap();
        state.apply_at(&clear, t0).unwrap();
        assert_eq!(snapshot_from_state_at(&state, t0), OverlaySnapshot::empty());

        // `erase @id` and `erase X Y W H` control commands remove items.
        let mut state = DrawState::new();
        state
            .apply_at(&parse_draw_line("box 0 0 10 10 @x").unwrap(), t0)
            .unwrap();
        state
            .apply_at(&parse_draw_line("erase @x").unwrap(), t0)
            .unwrap();
        assert!(snapshot_from_state_at(&state, t0).items.is_empty());

        let mut state = DrawState::new();
        state
            .apply_at(&parse_draw_line("box 10 10 20 20 @x").unwrap(), t0)
            .unwrap();
        state
            .apply_at(&parse_draw_line("erase 15 15 5 5").unwrap(), t0)
            .unwrap();
        assert!(snapshot_from_state_at(&state, t0).items.is_empty());
    }

    #[test]
    fn skips_element_only_shapes_and_maps_highlights() {
        for line in [
            "box #1",
            "circle #2",
            "ellipse #3",
            "arrow #4",
            "step 1 #5",
            r##"label #6 "x""##,
            r##"card #7 "x""##,
            r##"answer #8 "x""##,
        ] {
            let cmd = parse_draw_line(line).unwrap();
            assert!(command_to_overlay(&cmd).is_empty(), "{line}");
        }

        // `highlight` and `box` share the parsed shape; the outline mapping is
        // a Box item and the filled presentation is one helper call away.
        let cmd = parse_draw_line("highlight 10 20 100 50").unwrap();
        assert!(matches!(
            command_to_overlay(&cmd).as_slice(),
            [OverlayItem::Box { .. }]
        ));
        let highlight = highlight_overlay(10.0, 20.0, 100.0, 50.0, DEFAULT_COLOR, 3.0);
        assert!(matches!(
            highlight,
            OverlayItem::Highlight {
                border: Some(_),
                ..
            }
        ));
    }

    #[test]
    fn normalizes_negative_rects_and_attaches_shape_labels() {
        let state = state_of(&[
            r#"box 100 100 -40 -20 "Save""#,
            r#"circle 50 60 25 "Here""#,
        ]);
        let items = snapshot_from_state(&state).items;
        assert_eq!(items.len(), 4, "{items:#?}");
        assert_eq!(
            items[0],
            OverlayItem::Box {
                x: 60.0,
                y: 80.0,
                w: 40.0,
                h: 20.0,
                color: DEFAULT_COLOR,
                stroke_width: 3.0,
                radius: corner_radius(40.0, 20.0),
            }
        );
        assert!(matches!(&items[1], OverlayItem::Label { text, .. } if text == "Save"));
        assert_eq!(
            items[2],
            OverlayItem::Circle {
                cx: 50.0,
                cy: 60.0,
                radius: 25.0,
                color: DEFAULT_COLOR,
                fill: None,
                stroke_width: 3.0,
            }
        );
        assert!(matches!(&items[3], OverlayItem::Label { text, .. } if text == "Here"));
    }

    #[test]
    fn answer_cards_use_given_or_default_coordinates() {
        let placed = state_of(&[r#"answer 40 50 "Placed""#]);
        assert!(matches!(
            snapshot_from_state(&placed).items.as_slice(),
            [OverlayItem::Card { x, y, body, .. }] if *x == 40.0 && *y == 50.0 && body == "Placed"
        ));
        let floating = state_of(&[r#"answer "Floating""#]);
        assert!(matches!(
            snapshot_from_state(&floating).items.as_slice(),
            [OverlayItem::Card { body, .. }] if body == "Floating"
        ));
    }
}
