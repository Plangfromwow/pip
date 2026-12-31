//! Parser and scene state for the `x-draw` overlay protocol.
//!
//! Covers the drawing lines in `protocol/freefall-protocol.v1.json` (`x-draw`):
//! `box` (`highlight`), `circle`, `ellipse`, `line`, `arrow`, `stroke`, `step`,
//! `label`, `card`, `text`, `pen`, `marker`, `answer`, `erase`, and `clear`,
//! along with `@id`, `color`, `keep`, `width`, `speed`, `straight`, and `icon`.
//!
//! This module is OS-neutral so the Windows and Linux clients can share the
//! same parser, limits, TTL expiration, and `@id` replacement logic before
//! passing commands to their overlay renderer.

use std::time::{Duration, Instant};

pub const MAX_DRAWINGS: usize = 24;
pub const MAX_KEPT: usize = 8;
pub const DEFAULT_TTL: Duration = Duration::from_secs(6);

pub const MAX_ID_LEN: usize = 24;
pub const MAX_STROKE_POINTS: usize = 48;
pub const MAX_PEN_MOVES: usize = 64;
pub const MAX_LABEL_CHARS: usize = 120;
pub const MAX_CARD_CHARS: usize = 600;
pub const MAX_ANSWER_CHARS: usize = 4_000;
pub const MAX_STEP: u32 = 99;
pub const MAX_ELEMENT_ID: u32 = 100_000;

pub const MIN_WIDTH: f32 = 1.0;
pub const MAX_WIDTH: f32 = 24.0;
pub const DEFAULT_WIDTH: f32 = 3.0;

pub const MIN_SPEED: f32 = 50.0;
pub const MAX_SPEED: f32 = 4_000.0;

/// RGBA color for a drawn shape or ink stroke.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DrawColor {
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub a: u8,
}

impl DrawColor {
    pub const fn rgba(r: u8, g: u8, b: u8, a: u8) -> Self {
        Self { r, g, b, a }
    }

    pub const fn rgb(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b, a: 255 }
    }

    /// Parses one of the 15 protocol named colors (case-insensitive).
    pub fn parse_name(name: &str) -> Option<Self> {
        let color = match name.to_ascii_lowercase().as_str() {
            "red" => Self::rgb(0xFF, 0x3B, 0x30),
            "orange" => Self::rgb(0xFF, 0x95, 0x00),
            "yellow" => Self::rgb(0xFF, 0xCC, 0x00),
            "green" => Self::rgb(0x34, 0xC7, 0x59),
            "mint" => Self::rgb(0x00, 0xC7, 0xBE),
            "teal" => Self::rgb(0x30, 0xB0, 0xC7),
            "cyan" => Self::rgb(0x32, 0xAD, 0xE6),
            "blue" => Self::rgb(0x00, 0x7A, 0xFF),
            "indigo" => Self::rgb(0x58, 0x56, 0xD6),
            "purple" => Self::rgb(0xAF, 0x52, 0xDE),
            "pink" => Self::rgb(0xFF, 0x2D, 0x55),
            "brown" => Self::rgb(0xA2, 0x84, 0x5E),
            "gray" => Self::rgb(0x8E, 0x8E, 0x93),
            "white" => Self::rgb(0xFF, 0xFF, 0xFF),
            "black" => Self::rgb(0x00, 0x00, 0x00),
            _ => return None,
        };
        Some(color)
    }

    /// Parses `#RRGGBB` or `#RRGGBBAA` hex color strings.
    pub fn parse_hex(raw: &str) -> Option<Self> {
        let hex = raw.strip_prefix('#')?;
        let byte = |i: usize| u8::from_str_radix(hex.get(i..i + 2)?, 16).ok();
        match hex.len() {
            6 => Some(Self::rgb(byte(0)?, byte(2)?, byte(4)?)),
            8 => Some(Self::rgba(byte(0)?, byte(2)?, byte(4)?, byte(6)?)),
            _ => None,
        }
    }

    /// Parses `color=NAME`, `color=#RRGGBB[AA]`, bare `NAME`, or bare `#RRGGBB[AA]`.
    pub fn parse(raw: &str) -> Option<Self> {
        let s = raw.trim();
        let value = if s.len() >= 6 && s[..6].eq_ignore_ascii_case("color=") {
            &s[6..]
        } else {
            s
        };
        if value.starts_with('#') {
            Self::parse_hex(value)
        } else {
            Self::parse_name(value)
        }
    }
}

/// Optional modifiers attached to a draw command.
#[derive(Debug, Clone, PartialEq)]
pub struct DrawOptions {
    pub id: Option<String>,
    pub color: Option<DrawColor>,
    pub keep: bool,
    pub width: f32,
    pub speed: Option<f32>,
    pub straight: bool,
    pub icon: Option<String>,
}

impl Default for DrawOptions {
    fn default() -> Self {
        Self {
            id: None,
            color: None,
            keep: false,
            width: DEFAULT_WIDTH,
            speed: None,
            straight: false,
            icon: None,
        }
    }
}

/// A parsed `x-draw` shape or control command.
#[derive(Debug, Clone, PartialEq)]
pub enum DrawShape {
    Box {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        element: Option<u32>,
        label: Option<String>,
    },
    Circle {
        x: f32,
        y: f32,
        r: f32,
        element: Option<u32>,
        label: Option<String>,
    },
    Ellipse {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
        element: Option<u32>,
        label: Option<String>,
    },
    Line {
        x1: f32,
        y1: f32,
        x2: f32,
        y2: f32,
    },
    Arrow {
        x1: f32,
        y1: f32,
        x2: f32,
        y2: f32,
        element: Option<u32>,
        label: Option<String>,
    },
    Stroke {
        points: Vec<(f32, f32)>,
    },
    Step {
        k: u32,
        x: f32,
        y: f32,
        element: Option<u32>,
        label: Option<String>,
    },
    Label {
        x: f32,
        y: f32,
        element: Option<u32>,
        text: String,
    },
    Card {
        x: f32,
        y: f32,
        element: Option<u32>,
        text: String,
    },
    Text {
        x: f32,
        y: f32,
        text: String,
    },
    Pen {
        x: f32,
        y: f32,
        moves: Vec<(f32, f32)>,
    },
    Marker {
        x: f32,
        y: f32,
        moves: Vec<(f32, f32)>,
    },
    Answer {
        x: Option<f32>,
        y: Option<f32>,
        element: Option<u32>,
        text: String,
    },
    EraseById {
        id: String,
    },
    EraseRect {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
    },
    Clear,
}

impl DrawShape {
    /// Returns the `#N` element ID if this shape is element-anchored.
    pub fn element(&self) -> Option<u32> {
        match *self {
            DrawShape::Box { element, .. }
            | DrawShape::Circle { element, .. }
            | DrawShape::Ellipse { element, .. }
            | DrawShape::Arrow { element, .. }
            | DrawShape::Step { element, .. }
            | DrawShape::Label { element, .. }
            | DrawShape::Card { element, .. }
            | DrawShape::Answer { element, .. } => element,
            _ => None,
        }
    }

    /// Axis-aligned bounding box `(x, y, w, h)` in frame pixels for overlap checks.
    ///
    /// Returns `None` for control commands or shapes anchored only to `#N` with
    /// no absolute frame coordinates.
    pub fn bounds(&self) -> Option<(f32, f32, f32, f32)> {
        match self {
            DrawShape::Box {
                x, y, w, h, element: None, ..
            }
            | DrawShape::Ellipse {
                x, y, w, h, element: None, ..
            } => Some(normalize_rect(*x, *y, *w, *h)),
            DrawShape::Circle {
                x, y, r, element: None, ..
            } => {
                let r = r.abs();
                Some((x - r, y - r, r * 2.0, r * 2.0))
            }
            DrawShape::Line { x1, y1, x2, y2 }
            | DrawShape::Arrow {
                x1,
                y1,
                x2,
                y2,
                element: None,
                ..
            } => Some(points_bounds(&[(*x1, *y1), (*x2, *y2)])?),
            DrawShape::Stroke { points } => points_bounds(points),
            DrawShape::Step {
                x, y, element: None, ..
            }
            | DrawShape::Label {
                x, y, element: None, ..
            }
            | DrawShape::Card {
                x, y, element: None, ..
            }
            | DrawShape::Text { x, y, .. } => Some((*x, *y, 0.0, 0.0)),
            DrawShape::Pen { x, y, moves } | DrawShape::Marker { x, y, moves } => {
                let mut cx = *x;
                let mut cy = *y;
                let mut pts = Vec::with_capacity(moves.len() + 1);
                pts.push((cx, cy));
                for (dx, dy) in moves {
                    cx += *dx;
                    cy += *dy;
                    pts.push((cx, cy));
                }
                points_bounds(&pts)
            }
            DrawShape::Answer {
                x: Some(x),
                y: Some(y),
                element: None,
                ..
            } => Some((*x, *y, 0.0, 0.0)),
            _ => None,
        }
    }
}

/// A parsed `x-draw` command combining a shape and its options.
#[derive(Debug, Clone, PartialEq)]
pub struct DrawCommand {
    pub shape: DrawShape,
    pub options: DrawOptions,
}

fn normalize_rect(x: f32, y: f32, w: f32, h: f32) -> (f32, f32, f32, f32) {
    let (nx, nw) = if w < 0.0 { (x + w, -w) } else { (x, w) };
    let (ny, nh) = if h < 0.0 { (y + h, -h) } else { (y, h) };
    (nx, ny, nw, nh)
}

fn points_bounds(points: &[(f32, f32)]) -> Option<(f32, f32, f32, f32)> {
    let &(first_x, first_y) = points.first()?;
    let (mut min_x, mut max_x) = (first_x, first_x);
    let (mut min_y, mut max_y) = (first_y, first_y);
    for &(x, y) in &points[1..] {
        if x < min_x {
            min_x = x;
        }
        if x > max_x {
            max_x = x;
        }
        if y < min_y {
            min_y = y;
        }
        if y > max_y {
            max_y = y;
        }
    }
    Some((min_x, min_y, max_x - min_x, max_y - min_y))
}

fn rects_overlap(a: (f32, f32, f32, f32), b: (f32, f32, f32, f32)) -> bool {
    let (ax, ay, aw, ah) = normalize_rect(a.0, a.1, a.2, a.3);
    let (bx, by, bw, bh) = normalize_rect(b.0, b.1, b.2, b.3);
    ax <= bx + bw && ax + aw >= bx && ay <= by + bh && ay + ah >= by
}

/// Token produced while scanning a draw line.
#[derive(Debug, Clone, PartialEq)]
enum Token {
    Word(String),
    Quoted(String),
}

/// Splits arguments on whitespace or commas, preserving quoted strings with
/// `\\`, `\"`, `\'`, `\n`, and `\t` escapes. Returns `None` on unterminated quotes.
fn tokenize(input: &str) -> Option<Vec<Token>> {
    let mut tokens = Vec::new();
    let mut chars = input.chars().peekable();

    while let Some(&c) = chars.peek() {
        if c.is_whitespace() || c == ',' {
            chars.next();
            continue;
        }
        if c == '"' || c == '\'' {
            let quote = chars.next()?;
            let mut value = String::new();
            let mut closed = false;
            while let Some(ch) = chars.next() {
                if ch == '\\' {
                    match chars.next() {
                        Some('n') => value.push('\n'),
                        Some('t') => value.push('\t'),
                        Some(esc @ ('"' | '\'' | '\\')) => value.push(esc),
                        Some(other) => {
                            value.push('\\');
                            value.push(other);
                        }
                        None => return None,
                    }
                } else if ch == quote {
                    closed = true;
                    break;
                } else {
                    value.push(ch);
                }
            }
            if !closed {
                return None;
            }
            tokens.push(Token::Quoted(value));
        } else {
            let mut word = String::new();
            while let Some(&ch) = chars.peek() {
                if ch.is_whitespace() || ch == ',' {
                    break;
                }
                word.push(ch);
                chars.next();
            }
            if !word.is_empty() {
                tokens.push(Token::Word(word));
            }
        }
    }

    Some(tokens)
}

fn valid_id(id: &str) -> bool {
    let len = id.len();
    (1..=MAX_ID_LEN).contains(&len)
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn parse_element(tok: Option<&Token>) -> Option<u32> {
    let Token::Word(w) = tok? else {
        return None;
    };
    let digits = w.strip_prefix('#')?;
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let n = digits.parse::<u32>().ok()?;
    (1..=MAX_ELEMENT_ID).contains(&n).then_some(n)
}

fn parse_num(tok: Option<&Token>) -> Option<f32> {
    let Token::Word(w) = tok? else {
        return None;
    };
    let v = w.parse::<f32>().ok()?;
    v.is_finite().then_some(v)
}

fn parse_speed(raw: &str) -> Option<f32> {
    match raw.to_ascii_lowercase().as_str() {
        "slow" => Some(250.0),
        "normal" => Some(700.0),
        "fast" => Some(1_800.0),
        _ => {
            let v = raw.parse::<f32>().ok()?;
            v.is_finite().then(|| v.clamp(MIN_SPEED, MAX_SPEED))
        }
    }
}

/// Parses trailing/optional modifiers and an optional quoted label/text from `tokens[start..]`.
///
/// If `expect_quoted` is true, returns `(Some(text), options)` only when a quoted string was found.
fn parse_options_and_text(tokens: &[Token]) -> Option<(Option<String>, DrawOptions)> {
    let mut text: Option<String> = None;
    let mut opts = DrawOptions::default();

    for tok in tokens {
        match tok {
            Token::Quoted(s) => {
                if text.is_some() {
                    return None;
                }
                text = Some(s.clone());
            }
            Token::Word(w) => {
                if let Some(id) = w.strip_prefix('@') {
                    if !valid_id(id) {
                        return None;
                    }
                    opts.id = Some(id.to_owned());
                } else if w.eq_ignore_ascii_case("keep") {
                    opts.keep = true;
                } else if w.eq_ignore_ascii_case("straight") {
                    opts.straight = true;
                } else if let Some((k, v)) = w.split_once('=') {
                    if k.eq_ignore_ascii_case("color") {
                        opts.color = Some(DrawColor::parse(v)?);
                    } else if k.eq_ignore_ascii_case("width") {
                        let width = v.parse::<f32>().ok()?;
                        if !width.is_finite() {
                            return None;
                        }
                        opts.width = width.clamp(MIN_WIDTH, MAX_WIDTH);
                    } else if k.eq_ignore_ascii_case("speed") {
                        opts.speed = Some(parse_speed(v)?);
                    } else if k.eq_ignore_ascii_case("icon") {
                        if v.is_empty() || v.chars().any(char::is_control) {
                            return None;
                        }
                        opts.icon = Some(v.to_owned());
                    } else {
                        return None;
                    }
                } else if let Some(color) = DrawColor::parse_name(w) {
                    opts.color = Some(color);
                } else {
                    return None;
                }
            }
        }
    }

    Some((text, opts))
}

fn check_char_len(text: &str, max_chars: usize) -> bool {
    let len = text.chars().count();
    len >= 1 && len <= max_chars
}

/// Parses a single `x-draw` line into a [`DrawCommand`].
///
/// Returns `None` for non-draw commands (e.g. `click`, `move`, `say`, `point`)
/// and for malformed draw lines. Never panics.
pub fn parse_draw_line(raw: &str) -> Option<DrawCommand> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }

    let verb_end = trimmed
        .find(|c: char| !(c.is_ascii_alphabetic() || c == '_'))
        .unwrap_or(trimmed.len());
    let (verb_raw, rest) = trimmed.split_at(verb_end);
    if verb_raw.is_empty() {
        return None;
    }
    let verb = verb_raw.to_ascii_lowercase();
    let tokens = tokenize(rest)?;

    let (shape, options) = match verb.as_str() {
        "clear" => {
            if !tokens.is_empty() {
                return None;
            }
            (DrawShape::Clear, DrawOptions::default())
        }
        "erase" => {
            if tokens.len() == 1 {
                let Token::Word(w) = &tokens[0] else {
                    return None;
                };
                let id = w.strip_prefix('@')?;
                if !valid_id(id) {
                    return None;
                }
                (DrawShape::EraseById { id: id.to_owned() }, DrawOptions::default())
            } else if tokens.len() == 4 {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let w = parse_num(tokens.get(2))?;
                let h = parse_num(tokens.get(3))?;
                (DrawShape::EraseRect { x, y, w, h }, DrawOptions::default())
            } else {
                return None;
            }
        }
        "box" | "highlight" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (label, opts) = parse_options_and_text(&tokens[1..])?;
                (
                    DrawShape::Box {
                        x: 0.0,
                        y: 0.0,
                        w: 0.0,
                        h: 0.0,
                        element: Some(element),
                        label,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let w = parse_num(tokens.get(2))?;
                let h = parse_num(tokens.get(3))?;
                let (label, opts) = parse_options_and_text(&tokens[4..])?;
                (
                    DrawShape::Box {
                        x,
                        y,
                        w,
                        h,
                        element: None,
                        label,
                    },
                    opts,
                )
            }
        }
        "circle" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (label, opts) = parse_options_and_text(&tokens[1..])?;
                (
                    DrawShape::Circle {
                        x: 0.0,
                        y: 0.0,
                        r: 0.0,
                        element: Some(element),
                        label,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let r = parse_num(tokens.get(2))?;
                if r <= 0.0 {
                    return None;
                }
                let (label, opts) = parse_options_and_text(&tokens[3..])?;
                (
                    DrawShape::Circle {
                        x,
                        y,
                        r,
                        element: None,
                        label,
                    },
                    opts,
                )
            }
        }
        "ellipse" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (label, opts) = parse_options_and_text(&tokens[1..])?;
                (
                    DrawShape::Ellipse {
                        x: 0.0,
                        y: 0.0,
                        w: 0.0,
                        h: 0.0,
                        element: Some(element),
                        label,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let w = parse_num(tokens.get(2))?;
                let h = parse_num(tokens.get(3))?;
                let (label, opts) = parse_options_and_text(&tokens[4..])?;
                (
                    DrawShape::Ellipse {
                        x,
                        y,
                        w,
                        h,
                        element: None,
                        label,
                    },
                    opts,
                )
            }
        }
        "line" => {
            let x1 = parse_num(tokens.first())?;
            let y1 = parse_num(tokens.get(1))?;
            let x2 = parse_num(tokens.get(2))?;
            let y2 = parse_num(tokens.get(3))?;
            let (text, opts) = parse_options_and_text(&tokens[4..])?;
            if text.is_some() {
                return None;
            }
            (DrawShape::Line { x1, y1, x2, y2 }, opts)
        }
        "arrow" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (label, opts) = parse_options_and_text(&tokens[1..])?;
                (
                    DrawShape::Arrow {
                        x1: 0.0,
                        y1: 0.0,
                        x2: 0.0,
                        y2: 0.0,
                        element: Some(element),
                        label,
                    },
                    opts,
                )
            } else {
                let x1 = parse_num(tokens.first())?;
                let y1 = parse_num(tokens.get(1))?;
                let x2 = parse_num(tokens.get(2))?;
                let y2 = parse_num(tokens.get(3))?;
                let (label, opts) = parse_options_and_text(&tokens[4..])?;
                (
                    DrawShape::Arrow {
                        x1,
                        y1,
                        x2,
                        y2,
                        element: None,
                        label,
                    },
                    opts,
                )
            }
        }
        "stroke" => {
            let mut nums = Vec::new();
            let mut idx = 0;
            while let Some(n) = parse_num(tokens.get(idx)) {
                nums.push(n);
                idx += 1;
            }
            if nums.len() < 4 || nums.len() % 2 != 0 || nums.len() / 2 > MAX_STROKE_POINTS {
                return None;
            }
            let (text, opts) = parse_options_and_text(&tokens[idx..])?;
            if text.is_some() {
                return None;
            }
            let points = nums.chunks_exact(2).map(|c| (c[0], c[1])).collect();
            (DrawShape::Stroke { points }, opts)
        }
        "step" => {
            let k_f = parse_num(tokens.first())?;
            if k_f.fract() != 0.0 || k_f < 1.0 || k_f > MAX_STEP as f32 {
                return None;
            }
            let k = k_f as u32;
            if let Some(element) = parse_element(tokens.get(1)) {
                let (label, opts) = parse_options_and_text(&tokens[2..])?;
                (
                    DrawShape::Step {
                        k,
                        x: 0.0,
                        y: 0.0,
                        element: Some(element),
                        label,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.get(1))?;
                let y = parse_num(tokens.get(2))?;
                let (label, opts) = parse_options_and_text(&tokens[3..])?;
                (
                    DrawShape::Step {
                        k,
                        x,
                        y,
                        element: None,
                        label,
                    },
                    opts,
                )
            }
        }
        "label" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (text, opts) = parse_options_and_text(&tokens[1..])?;
                let text = text?;
                if !check_char_len(&text, MAX_LABEL_CHARS) {
                    return None;
                }
                (
                    DrawShape::Label {
                        x: 0.0,
                        y: 0.0,
                        element: Some(element),
                        text,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let (text, opts) = parse_options_and_text(&tokens[2..])?;
                let text = text?;
                if !check_char_len(&text, MAX_LABEL_CHARS) {
                    return None;
                }
                (
                    DrawShape::Label {
                        x,
                        y,
                        element: None,
                        text,
                    },
                    opts,
                )
            }
        }
        "card" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (text, opts) = parse_options_and_text(&tokens[1..])?;
                let text = text?;
                if !check_char_len(&text, MAX_CARD_CHARS) {
                    return None;
                }
                (
                    DrawShape::Card {
                        x: 0.0,
                        y: 0.0,
                        element: Some(element),
                        text,
                    },
                    opts,
                )
            } else {
                let x = parse_num(tokens.first())?;
                let y = parse_num(tokens.get(1))?;
                let (text, opts) = parse_options_and_text(&tokens[2..])?;
                let text = text?;
                if !check_char_len(&text, MAX_CARD_CHARS) {
                    return None;
                }
                (
                    DrawShape::Card {
                        x,
                        y,
                        element: None,
                        text,
                    },
                    opts,
                )
            }
        }
        "text" => {
            let x = parse_num(tokens.first())?;
            let y = parse_num(tokens.get(1))?;
            let (text, opts) = parse_options_and_text(&tokens[2..])?;
            let text = text?;
            if text.is_empty() {
                return None;
            }
            (DrawShape::Text { x, y, text }, opts)
        }
        "pen" | "marker" => {
            let x = parse_num(tokens.first())?;
            let y = parse_num(tokens.get(1))?;
            let mut nums = Vec::new();
            let mut idx = 2;
            while let Some(n) = parse_num(tokens.get(idx)) {
                nums.push(n);
                idx += 1;
            }
            if nums.len() < 2 || nums.len() % 2 != 0 || nums.len() / 2 > MAX_PEN_MOVES {
                return None;
            }
            let (text, opts) = parse_options_and_text(&tokens[idx..])?;
            if text.is_some() {
                return None;
            }
            let moves = nums.chunks_exact(2).map(|c| (c[0], c[1])).collect();
            let shape = if verb == "pen" {
                DrawShape::Pen { x, y, moves }
            } else {
                DrawShape::Marker { x, y, moves }
            };
            (shape, opts)
        }
        "answer" => {
            if let Some(element) = parse_element(tokens.first()) {
                let (text, opts) = parse_options_and_text(&tokens[1..])?;
                let text = text?;
                if !check_char_len(&text, MAX_ANSWER_CHARS) {
                    return None;
                }
                (
                    DrawShape::Answer {
                        x: None,
                        y: None,
                        element: Some(element),
                        text,
                    },
                    opts,
                )
            } else if let (Some(x), Some(y)) = (parse_num(tokens.first()), parse_num(tokens.get(1))) {
                let (text, opts) = parse_options_and_text(&tokens[2..])?;
                let text = text?;
                if !check_char_len(&text, MAX_ANSWER_CHARS) {
                    return None;
                }
                (
                    DrawShape::Answer {
                        x: Some(x),
                        y: Some(y),
                        element: None,
                        text,
                    },
                    opts,
                )
            } else {
                let (text, opts) = parse_options_and_text(&tokens)?;
                let text = text?;
                if !check_char_len(&text, MAX_ANSWER_CHARS) {
                    return None;
                }
                (
                    DrawShape::Answer {
                        x: None,
                        y: None,
                        element: None,
                        text,
                    },
                    opts,
                )
            }
        }
        _ => return None,
    };

    Some(DrawCommand { shape, options })
}

/// Sink that applies parsed draw commands to an overlay or state tracker.
pub trait DrawSink {
    fn apply(&mut self, cmd: &DrawCommand) -> Result<(), String>;
    fn clear(&mut self);
}

/// A live drawing stored in [`DrawState`].
#[derive(Debug, Clone, PartialEq)]
pub struct DrawEntry {
    pub seq: u64,
    pub command: DrawCommand,
    pub created_at: Instant,
    pub expires_at: Option<Instant>,
}

/// Active drawings on screen with `x-draw` limits, `@id` replacement, erase, and TTL.
#[derive(Debug, Clone)]
pub struct DrawState {
    entries: Vec<DrawEntry>,
    next_seq: u64,
    ttl: Duration,
}

impl Default for DrawState {
    fn default() -> Self {
        Self::new()
    }
}

impl DrawState {
    pub fn new() -> Self {
        Self::with_ttl(DEFAULT_TTL)
    }

    pub fn with_ttl(ttl: Duration) -> Self {
        Self {
            entries: Vec::new(),
            next_seq: 1,
            ttl,
        }
    }

    pub fn entries(&self) -> &[DrawEntry] {
        &self.entries
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn kept_count(&self) -> usize {
        self.entries.iter().filter(|e| e.command.options.keep).count()
    }

    /// Removes drawings whose TTL has elapsed at `now`. Returns how many were removed.
    pub fn expire(&mut self, now: Instant) -> usize {
        let before = self.entries.len();
        self.entries
            .retain(|entry| entry.expires_at.is_none_or(|exp| now < exp));
        before - self.entries.len()
    }

    /// Applies a draw command at caller-supplied timestamp `now`.
    pub fn apply_at(&mut self, cmd: &DrawCommand, now: Instant) -> Result<(), String> {
        self.expire(now);

        match &cmd.shape {
            DrawShape::Clear => {
                self.entries.clear();
                return Ok(());
            }
            DrawShape::EraseById { id } => {
                self.entries
                    .retain(|e| e.command.options.id.as_deref() != Some(id.as_str()));
                return Ok(());
            }
            DrawShape::EraseRect { x, y, w, h } => {
                let target = normalize_rect(*x, *y, *w, *h);
                self.entries.retain(|e| match e.command.shape.bounds() {
                    Some(bounds) => !rects_overlap(bounds, target),
                    None => true,
                });
                return Ok(());
            }
            _ => {}
        }

        let expires_at = if cmd.options.keep { None } else { Some(now + self.ttl) };

        if let Some(id) = cmd.options.id.as_deref() {
            if let Some(idx) = self
                .entries
                .iter()
                .position(|e| e.command.options.id.as_deref() == Some(id))
            {
                let was_kept = self.entries[idx].command.options.keep;
                if cmd.options.keep && !was_kept && self.kept_count() >= MAX_KEPT {
                    return Err("draw_limit".into());
                }
                let seq = self.next_seq;
                self.next_seq += 1;
                self.entries[idx] = DrawEntry {
                    seq,
                    command: cmd.clone(),
                    created_at: now,
                    expires_at,
                };
                return Ok(());
            }
        }

        if cmd.options.keep && self.kept_count() >= MAX_KEPT {
            return Err("draw_limit".into());
        }

        if self.entries.len() >= MAX_DRAWINGS {
            if let Some(oldest_unkept) = self.entries.iter().position(|e| !e.command.options.keep) {
                self.entries.remove(oldest_unkept);
            } else {
                return Err("draw_limit".into());
            }
        }

        let seq = self.next_seq;
        self.next_seq += 1;
        self.entries.push(DrawEntry {
            seq,
            command: cmd.clone(),
            created_at: now,
            expires_at,
        });
        Ok(())
    }

    pub fn clear(&mut self) {
        self.entries.clear();
    }
}

impl DrawSink for DrawState {
    fn apply(&mut self, cmd: &DrawCommand) -> Result<(), String> {
        self.apply_at(cmd, Instant::now())
    }

    fn clear(&mut self) {
        self.entries.clear();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_colors() {
        for name in [
            "red", "orange", "yellow", "green", "mint", "teal", "cyan", "blue", "indigo", "purple",
            "pink", "brown", "gray", "white", "black",
        ] {
            let c = DrawColor::parse(name).unwrap();
            assert_eq!(c.a, 255, "{name}");
            assert_eq!(DrawColor::parse(&format!("color={name}")), Some(c));
            assert_eq!(DrawColor::parse(&name.to_ascii_uppercase()), Some(c));
        }

        assert_eq!(
            DrawColor::parse("color=#ff00aa"),
            Some(DrawColor::rgb(0xFF, 0x00, 0xAA))
        );
        assert_eq!(
            DrawColor::parse("color=#11223380"),
            Some(DrawColor::rgba(0x11, 0x22, 0x33, 0x80))
        );
        assert_eq!(
            DrawColor::parse("#00ff00"),
            Some(DrawColor::rgb(0x00, 0xFF, 0x00))
        );
        assert!(DrawColor::parse("#12345").is_none());
        assert!(DrawColor::parse("color=magenta").is_none());
        assert!(DrawColor::parse("color=#zzzzzz").is_none());
    }

    #[test]
    fn parses_all_shapes_and_element_refs() {
        let b = parse_draw_line(r#"box 10 20 100 50 "Save" @b1 red keep width=4"#).unwrap();
        assert_eq!(
            b.shape,
            DrawShape::Box {
                x: 10.0,
                y: 20.0,
                w: 100.0,
                h: 50.0,
                element: None,
                label: Some("Save".into()),
            }
        );
        assert_eq!(b.options.id.as_deref(), Some("b1"));
        assert_eq!(b.options.color, DrawColor::parse_name("red"));
        assert!(b.options.keep);
        assert_eq!(b.options.width, 4.0);

        let h = parse_draw_line(r#"highlight #3 "Target""#).unwrap();
        assert_eq!(h.shape.element(), Some(3));
        assert!(matches!(h.shape, DrawShape::Box { element: Some(3), .. }));

        let c = parse_draw_line("circle 50 60 25").unwrap();
        assert_eq!(
            c.shape,
            DrawShape::Circle {
                x: 50.0,
                y: 60.0,
                r: 25.0,
                element: None,
                label: None
            }
        );
        assert_eq!(parse_draw_line("circle #7").unwrap().shape.element(), Some(7));

        let e = parse_draw_line(r#"ellipse 1 2 30 40 "oval""#).unwrap();
        assert!(matches!(e.shape, DrawShape::Ellipse { w: 30.0, h: 40.0, .. }));
        assert_eq!(parse_draw_line("ellipse #2").unwrap().shape.element(), Some(2));

        let l = parse_draw_line("line 0 0 100 100 color=#00ff00 width=99").unwrap();
        assert_eq!(
            l.shape,
            DrawShape::Line {
                x1: 0.0,
                y1: 0.0,
                x2: 100.0,
                y2: 100.0
            }
        );
        assert_eq!(l.options.width, MAX_WIDTH);

        let a = parse_draw_line(r#"arrow 1 2 3 4 "go" straight"#).unwrap();
        assert!(a.options.straight);
        assert!(matches!(a.shape, DrawShape::Arrow { element: None, .. }));
        assert_eq!(
            parse_draw_line(r#"arrow #5 "here""#).unwrap().shape.element(),
            Some(5)
        );

        let s = parse_draw_line("stroke 1 2 3 4 5 6 speed=fast").unwrap();
        assert_eq!(
            s.shape,
            DrawShape::Stroke {
                points: vec![(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)]
            }
        );
        assert_eq!(s.options.speed, Some(1_800.0));

        let st = parse_draw_line(r#"step 12 30 40 "Click" icon=cursorarrow"#).unwrap();
        assert_eq!(
            st.shape,
            DrawShape::Step {
                k: 12,
                x: 30.0,
                y: 40.0,
                element: None,
                label: Some("Click".into())
            }
        );
        assert_eq!(st.options.icon.as_deref(), Some("cursorarrow"));
        assert_eq!(parse_draw_line("step 1 #4").unwrap().shape.element(), Some(4));

        let lbl = parse_draw_line(r#"label 10 20 "Hello world""#).unwrap();
        assert_eq!(
            lbl.shape,
            DrawShape::Label {
                x: 10.0,
                y: 20.0,
                element: None,
                text: "Hello world".into()
            }
        );
        assert_eq!(
            parse_draw_line(r#"label #8 "Field""#).unwrap().shape.element(),
            Some(8)
        );

        let card = parse_draw_line(r#"card 10 20 "Line 1\nLine 2""#).unwrap();
        assert_eq!(
            card.shape,
            DrawShape::Card {
                x: 10.0,
                y: 20.0,
                element: None,
                text: "Line 1\nLine 2".into()
            }
        );
        assert_eq!(
            parse_draw_line(r#"card #9 "Note""#).unwrap().shape.element(),
            Some(9)
        );

        let txt = parse_draw_line(r#"text 100 200 "Title""#).unwrap();
        assert_eq!(
            txt.shape,
            DrawShape::Text {
                x: 100.0,
                y: 200.0,
                text: "Title".into()
            }
        );

        let pen = parse_draw_line("pen 10 20 5 -3 4 4 speed=slow").unwrap();
        assert_eq!(
            pen.shape,
            DrawShape::Pen {
                x: 10.0,
                y: 20.0,
                moves: vec![(5.0, -3.0), (4.0, 4.0)]
            }
        );
        assert_eq!(pen.options.speed, Some(250.0));

        let marker = parse_draw_line("marker 10 20 50 0 yellow").unwrap();
        assert_eq!(
            marker.shape,
            DrawShape::Marker {
                x: 10.0,
                y: 20.0,
                moves: vec![(50.0, 0.0)]
            }
        );
        assert_eq!(marker.options.color, DrawColor::parse_name("yellow"));

        let ans = parse_draw_line(r##"answer "# Summary\nAll good""##).unwrap();
        assert_eq!(
            ans.shape,
            DrawShape::Answer {
                x: None,
                y: None,
                element: None,
                text: "# Summary\nAll good".into()
            }
        );
        assert_eq!(
            parse_draw_line(r#"answer #2 "Attached""#).unwrap().shape.element(),
            Some(2)
        );
        assert!(matches!(
            parse_draw_line(r#"answer 40 50 "Placed""#).unwrap().shape,
            DrawShape::Answer {
                x: Some(40.0),
                y: Some(50.0),
                element: None,
                ..
            }
        ));

        assert_eq!(
            parse_draw_line("erase @foo_1-2").unwrap().shape,
            DrawShape::EraseById { id: "foo_1-2".into() }
        );
        assert_eq!(
            parse_draw_line("erase 10 20 30 40").unwrap().shape,
            DrawShape::EraseRect {
                x: 10.0,
                y: 20.0,
                w: 30.0,
                h: 40.0
            }
        );
        assert_eq!(parse_draw_line("clear").unwrap().shape, DrawShape::Clear);
    }

    #[test]
    fn clamps_options_and_rejects_invalid_inputs() {
        let clamped_low = parse_draw_line("line 0 0 10 10 width=0 speed=1").unwrap();
        assert_eq!(clamped_low.options.width, MIN_WIDTH);
        assert_eq!(clamped_low.options.speed, Some(MIN_SPEED));

        let clamped_high = parse_draw_line("line 0 0 10 10 width=100 speed=99999").unwrap();
        assert_eq!(clamped_high.options.width, MAX_WIDTH);
        assert_eq!(clamped_high.options.speed, Some(MAX_SPEED));

        // Non-draw commands return None
        for other in ["", "click 10 20", "move 1 2", r#"say "hi""#, "point 5 5", "unknown 1 2"] {
            assert!(parse_draw_line(other).is_none(), "{other}");
        }

        // Edge cases and limit violations
        assert!(parse_draw_line("step 0 10 10").is_none());
        assert!(parse_draw_line("step 100 10 10").is_none());
        assert!(parse_draw_line("circle 10 10 0").is_none());
        assert!(parse_draw_line("stroke 1 2").is_none());
        assert!(parse_draw_line("stroke 1 2 3").is_none());
        assert!(parse_draw_line("pen 1 2").is_none());
        assert!(parse_draw_line("pen 1 2 3").is_none());
        assert!(parse_draw_line("clear extra").is_none());
        assert!(parse_draw_line("erase bad").is_none());
        assert!(parse_draw_line(&format!("box 0 0 1 1 @{}", "a".repeat(25))).is_none());
        assert!(parse_draw_line(&format!(r#"label 0 0 "{}""#, "x".repeat(MAX_LABEL_CHARS + 1))).is_none());
        assert!(parse_draw_line(&format!(r#"card 0 0 "{}""#, "x".repeat(MAX_CARD_CHARS + 1))).is_none());
        assert!(parse_draw_line(&format!(r#"answer "{}""#, "x".repeat(MAX_ANSWER_CHARS + 1))).is_none());
        assert!(parse_draw_line(r#"label 0 0 "unterminated"#).is_none());

        // Max stroke points (48) and max pen moves (64)
        let stroke_48 = format!(
            "stroke {}",
            (0..MAX_STROKE_POINTS).map(|i| format!("{i} {i}")).collect::<Vec<_>>().join(" ")
        );
        assert!(parse_draw_line(&stroke_48).is_some());
        let stroke_49 = format!(
            "stroke {}",
            (0..=MAX_STROKE_POINTS).map(|i| format!("{i} {i}")).collect::<Vec<_>>().join(" ")
        );
        assert!(parse_draw_line(&stroke_49).is_none());

        let pen_64 = format!(
            "pen 0 0 {}",
            (0..MAX_PEN_MOVES).map(|_| "1 1").collect::<Vec<_>>().join(" ")
        );
        assert!(parse_draw_line(&pen_64).is_some());
        let pen_65 = format!(
            "pen 0 0 {}",
            (0..=MAX_PEN_MOVES).map(|_| "1 1").collect::<Vec<_>>().join(" ")
        );
        assert!(parse_draw_line(&pen_65).is_none());
    }

    #[test]
    fn state_enforces_limits_ttl_replace_and_erase() {
        let t0 = Instant::now();
        let mut state = DrawState::new();

        // Fill up to MAX_DRAWINGS with non-kept items, then add one more.
        for i in 0..MAX_DRAWINGS {
            let cmd = parse_draw_line(&format!("box {i} 0 10 10 @d{i}")).unwrap();
            state.apply_at(&cmd, t0).unwrap();
        }
        assert_eq!(state.len(), MAX_DRAWINGS);

        let extra = parse_draw_line("box 99 0 10 10 @extra").unwrap();
        state.apply_at(&extra, t0).unwrap();
        assert_eq!(state.len(), MAX_DRAWINGS);
        // Oldest non-kept (@d0) was evicted.
        assert!(!state.entries().iter().any(|e| e.command.options.id.as_deref() == Some("d0")));
        assert!(state.entries().iter().any(|e| e.command.options.id.as_deref() == Some("extra")));

        // Replace by @id in place.
        let replaced = parse_draw_line("circle 50 50 10 @extra red").unwrap();
        state.apply_at(&replaced, t0 + Duration::from_secs(1)).unwrap();
        assert_eq!(state.len(), MAX_DRAWINGS);
        let entry = state
            .entries()
            .iter()
            .find(|e| e.command.options.id.as_deref() == Some("extra"))
            .unwrap();
        assert!(matches!(entry.command.shape, DrawShape::Circle { .. }));

        // TTL expiration removes non-kept items after 6s, leaves kept items.
        state.clear();
        let kept = parse_draw_line("box 10 10 20 20 @k1 keep").unwrap();
        let temp = parse_draw_line("box 200 200 20 20 @t1").unwrap();
        state.apply_at(&kept, t0).unwrap();
        state.apply_at(&temp, t0).unwrap();
        assert_eq!(state.expire(t0 + Duration::from_secs(5)), 0);
        assert_eq!(state.len(), 2);
        assert_eq!(state.expire(t0 + DEFAULT_TTL), 1);
        assert_eq!(state.len(), 1);
        assert_eq!(state.entries()[0].command.options.id.as_deref(), Some("k1"));

        // Max kept limit (8) returns Err("draw_limit").
        state.clear();
        for i in 0..MAX_KEPT {
            let cmd = parse_draw_line(&format!("box {i} 0 10 10 @k{i} keep")).unwrap();
            state.apply_at(&cmd, t0).unwrap();
        }
        let ninth = parse_draw_line("box 0 0 10 10 @k8 keep").unwrap();
        assert_eq!(state.apply_at(&ninth, t0), Err("draw_limit".into()));
        // Replacing an existing kept @id still succeeds.
        let replace_kept = parse_draw_line("box 5 5 15 15 @k0 keep").unwrap();
        assert!(state.apply_at(&replace_kept, t0).is_ok());

        // erase @id
        let erase_id = parse_draw_line("erase @k0").unwrap();
        state.apply_at(&erase_id, t0).unwrap();
        assert_eq!(state.kept_count(), MAX_KEPT - 1);

        // erase X Y W H removes overlapping items only
        state.clear();
        state.apply_at(&parse_draw_line("box 10 10 20 20 @a").unwrap(), t0).unwrap();
        state.apply_at(&parse_draw_line("box 500 500 20 20 @b").unwrap(), t0).unwrap();
        state.apply_at(&parse_draw_line("erase 15 15 10 10").unwrap(), t0).unwrap();
        assert_eq!(state.len(), 1);
        assert_eq!(state.entries()[0].command.options.id.as_deref(), Some("b"));

        // clear removes everything
        state.apply_at(&parse_draw_line("clear").unwrap(), t0).unwrap();
        assert!(state.is_empty());
    }
}
