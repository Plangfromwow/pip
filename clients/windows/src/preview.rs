//! Opt-in per-window visual preview discovery, pure OS-neutral logic.
//!
//! Captures bounded small thumbnails only from eligible visible top-level
//! windows of one app on the selected display scope. Never captures the full
//! desktop, never moves the pointer, never takes focus, never persists image
//! bytes, and never logs image bytes or base64 payloads.

use std::time::{Duration, Instant};

use freefall_client_core::privacy::{TargetBinding, black_out, is_password_manager};

use crate::frame::{self, Bgra, ConsentDenial, WindowRead};
use crate::winlist::{self, RawWindow, WindowRequest};

pub const PROTOCOL_VERSION: u32 = 1;
pub const DEFAULT_MAX_PREVIEWS: usize = 6;
pub const HARD_MAX_PREVIEWS: usize = 8;
pub const DEFAULT_PREVIEW_EDGE: u32 = 384;
pub const MIN_PREVIEW_EDGE: u32 = 160;
pub const MAX_PREVIEW_EDGE: u32 = 512;
pub const DEFAULT_MAX_BYTES: usize = 96 * 1024;
pub const HARD_MAX_BYTES: usize = 256 * 1024;
pub const DEFAULT_TIMEOUT_MS: u64 = 4000;
pub const HARD_TIMEOUT_MS: u64 = 10_000;
pub const MIN_TIMEOUT_MS: u64 = 250;
pub const MIN_MAX_BYTES: usize = 4096;
pub const MAX_TITLE_CHARS: usize = 80;

/// Validated arguments for `--preview-windows` mode.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PreviewArgs {
    pub app: String,
    pub display: Option<u32>,
    pub max_previews: usize,
    pub max_edge: u32,
    pub max_bytes: usize,
    pub timeout_ms: u64,
}

/// Parse `--preview-windows` mode flags before handing off to `runner::cli_args`.
///
/// Returns `Ok(None)` when `--preview-windows` is absent so normal client runs
/// are untouched. Fails closed if combined with task execution or privacy
/// overrides (`--text`, `--stdin`, `--auto-approve`, `--show-password-managers`).
pub fn parse_preview_args(args: &[String]) -> Result<Option<PreviewArgs>, String> {
    if !args.iter().any(|a| a == "--preview-windows") {
        return Ok(None);
    }
    let mut app: Option<String> = None;
    let mut display: Option<u32> = None;
    let mut max_previews = DEFAULT_MAX_PREVIEWS;
    let mut max_edge = DEFAULT_PREVIEW_EDGE;
    let mut max_bytes = DEFAULT_MAX_BYTES;
    let mut timeout_ms = DEFAULT_TIMEOUT_MS;

    let mut it = args.iter();
    while let Some(flag) = it.next() {
        let mut value = || it.next().cloned().ok_or_else(|| format!("{flag} needs a value"));
        match flag.as_str() {
            "--preview-windows" => {}
            "--private" if app.is_some() => {
                return Err("--private was given more than once".into());
            }
            "--private" => {
                let name = value()?;
                if name.trim().is_empty() {
                    return Err("--private needs a non-empty app name".into());
                }
                app = Some(name);
            }
            "--display" => {
                let n: u32 = value()?
                    .parse()
                    .map_err(|_| "--display must be a positive integer")?;
                if n == 0 {
                    return Err("--display must be 1 or greater".into());
                }
                display = Some(n);
            }
            "--max-previews" => {
                let n: usize = value()?
                    .parse()
                    .map_err(|_| "--max-previews must be a positive integer")?;
                max_previews = n.clamp(1, HARD_MAX_PREVIEWS);
            }
            "--preview-edge" => {
                let px: u32 = value()?
                    .parse()
                    .map_err(|_| "--preview-edge must be a positive integer")?;
                max_edge = px.clamp(MIN_PREVIEW_EDGE, MAX_PREVIEW_EDGE);
            }
            "--preview-max-bytes" => {
                let b: usize = value()?
                    .parse()
                    .map_err(|_| "--preview-max-bytes must be a positive integer")?;
                max_bytes = b.clamp(MIN_MAX_BYTES, HARD_MAX_BYTES);
            }
            "--preview-timeout-ms" => {
                let ms: u64 = value()?
                    .parse()
                    .map_err(|_| "--preview-timeout-ms must be a positive integer")?;
                timeout_ms = ms.clamp(MIN_TIMEOUT_MS, HARD_TIMEOUT_MS);
            }
            "--text" | "--stdin" | "--auto-approve" | "--show-password-managers" | "--window" | "--brain"
            | "--mode" | "--fake" => {
                return Err(format!("{flag} cannot be combined with --preview-windows"));
            }
            other => return Err(format!("unknown argument for --preview-windows: {other}")),
        }
    }

    let app = app.ok_or("--preview-windows requires --private APP (full desktop previews are not allowed)")?;
    Ok(Some(PreviewArgs {
        app,
        display,
        max_previews,
        max_edge,
        max_bytes,
        timeout_ms,
    }))
}

/// Strictly parse `hwnd:<hwnd>:<pid>:<start_time>` passed via `PIP_WINDOW_HINT`.
///
/// The `:` separator ensures older title-only clients fail closed rather than
/// falling back to the foreground window.
pub fn parse_hwnd_hint(hint: &str) -> Option<(isize, u32, u64)> {
    let rest = hint.strip_prefix("hwnd:")?;
    let mut parts = rest.split(':');
    let raw_hwnd = parts.next()?;
    let raw_pid = parts.next()?;
    let raw_start = parts.next()?;
    if parts.next().is_some() {
        return None;
    }
    if raw_hwnd.is_empty()
        || raw_pid.is_empty()
        || raw_start.is_empty()
        || raw_hwnd.starts_with('+')
        || !raw_pid.bytes().all(|b| b.is_ascii_digit())
        || !raw_start.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let hwnd: isize = raw_hwnd.parse().ok()?;
    let pid: u32 = raw_pid.parse().ok()?;
    let start_time: u64 = raw_start.parse().ok()?;
    (hwnd != 0 && pid != 0 && start_time != 0).then_some((hwnd, pid, start_time))
}

/// One candidate window returned in a [`PreviewReport`].
#[derive(Debug, Clone, PartialEq)]
pub struct CandidateWindow {
    pub id: String,
    pub hwnd: isize,
    pub pid: u32,
    pub start_time: u64,
    pub display: [f64; 4],
    pub bounds: [i32; 4],
    pub title: String,
    pub redacted: bool,
    pub skipped_reason: Option<String>,
    pub width: u32,
    pub height: u32,
    pub jpeg_b64: Option<String>,
}

/// Bounded report emitted as a single JSON line by `--preview-windows`.
#[derive(Debug, Clone, PartialEq)]
pub struct PreviewReport {
    pub protocol: u32,
    pub app: String,
    pub total_eligible: usize,
    pub truncated: bool,
    pub candidates: Vec<CandidateWindow>,
}

impl PreviewReport {
    pub fn to_json(&self) -> String {
        let mut out = String::with_capacity(256 + self.candidates.len() * 128);
        out.push_str("{\"protocol\":");
        out.push_str(&self.protocol.to_string());
        out.push_str(",\"app\":");
        push_json_str(&mut out, &self.app);
        out.push_str(",\"total_eligible\":");
        out.push_str(&self.total_eligible.to_string());
        out.push_str(",\"truncated\":");
        out.push_str(if self.truncated { "true" } else { "false" });
        out.push_str(",\"candidates\":[");
        for (i, c) in self.candidates.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str("{\"id\":");
            push_json_str(&mut out, &c.id);
            out.push_str(",\"hwnd\":");
            out.push_str(&c.hwnd.to_string());
            out.push_str(",\"pid\":");
            out.push_str(&c.pid.to_string());
            out.push_str(",\"start_time\":");
            out.push_str(&c.start_time.to_string());
            out.push_str(",\"display\":[");
            push_f64(&mut out, c.display[0]);
            out.push(',');
            push_f64(&mut out, c.display[1]);
            out.push(',');
            push_f64(&mut out, c.display[2]);
            out.push(',');
            push_f64(&mut out, c.display[3]);
            out.push_str("],\"bounds\":[");
            out.push_str(&c.bounds[0].to_string());
            out.push(',');
            out.push_str(&c.bounds[1].to_string());
            out.push(',');
            out.push_str(&c.bounds[2].to_string());
            out.push(',');
            out.push_str(&c.bounds[3].to_string());
            out.push_str("],\"title\":");
            push_json_str(&mut out, &c.title);
            out.push_str(",\"redacted\":");
            out.push_str(if c.redacted { "true" } else { "false" });
            out.push_str(",\"skipped_reason\":");
            match &c.skipped_reason {
                Some(reason) => push_json_str(&mut out, reason),
                None => out.push_str("null"),
            }
            out.push_str(",\"width\":");
            out.push_str(&c.width.to_string());
            out.push_str(",\"height\":");
            out.push_str(&c.height.to_string());
            out.push_str(",\"jpeg_b64\":");
            match &c.jpeg_b64 {
                Some(b64) => push_json_str(&mut out, b64),
                None => out.push_str("null"),
            }
            out.push('}');
        }
        out.push_str("]}");
        out
    }
}

fn push_f64(out: &mut String, v: f64) {
    if v.is_finite() {
        out.push_str(&v.to_string());
    } else {
        out.push('0');
    }
}

fn push_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 || (c as u32) == 0x7F => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Remove control and bidi-override characters, collapse whitespace, and cap length.
/// Window titles are untrusted data.
pub fn sanitize_title(raw: &str) -> String {
    let mut cleaned = String::with_capacity(raw.len().min(MAX_TITLE_CHARS * 2));
    let mut prev_space = true;
    for ch in raw.chars() {
        let code = ch as u32;
        // Strip C0/C1 controls, zero-width marks, and Unicode bidi overrides/isolates.
        let hidden = code < 0x20
            || (0x7F..=0x9F).contains(&code)
            || matches!(
                code,
                0x200B..=0x200F | 0x202A..=0x202E | 0x2060..=0x2069 | 0xFEFF
            );
        if hidden {
            continue;
        }
        if ch.is_whitespace() {
            if !prev_space {
                cleaned.push(' ');
                prev_space = true;
            }
        } else {
            cleaned.push(ch);
            prev_space = false;
        }
    }
    let trimmed = cleaned.trim();
    let count = trimmed.chars().count();
    if count <= MAX_TITLE_CHARS {
        return trimmed.to_string();
    }
    trimmed.chars().take(MAX_TITLE_CHARS).collect()
}

/// Standard RFC 4648 base64 encoder (no newlines, no extra crate dependency).
pub fn base64_encode(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let b0 = chunk[0] as usize;
        let b1 = chunk.get(1).copied().unwrap_or(0) as usize;
        let b2 = chunk.get(2).copied().unwrap_or(0) as usize;
        out.push(TABLE[b0 >> 2] as char);
        out.push(TABLE[((b0 & 0x03) << 4) | (b1 >> 4)] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((b1 & 0x0F) << 2) | (b2 >> 6)] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[b2 & 0x3F] as char);
        } else {
            out.push('=');
        }
    }
    out
}

/// Check if an individual window must be skipped instead of previewed.
pub fn restriction_reason(raw: &RawWindow, image_path: Option<&str>, title: &str) -> Option<&'static str> {
    if raw.excluded_from_capture {
        return Some("excluded_from_capture");
    }
    let Some(path) = image_path else {
        return Some("process_unreadable");
    };
    if is_password_manager(path, title) {
        return Some("password_manager");
    }
    None
}

/// Select eligible visible top-level windows for `app` in `displays`, z-order
/// preserved, bounded to `max_previews`. Reuses [`WindowRequest::eligible`].
pub fn select_candidates(
    raws: &[RawWindow],
    app: &str,
    displays: &[[f64; 4]],
    max_previews: usize,
    start: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    owner_hwnd: &dyn Fn(isize) -> isize,
) -> (Vec<(TargetBinding, RawWindow)>, usize, bool) {
    let request = WindowRequest {
        app,
        title: None,
        spoken_hint: None,
        displays,
        foreground: 0,
    };
    let cap = max_previews.clamp(1, HARD_MAX_PREVIEWS);
    let mut selected = Vec::new();
    let mut total = 0usize;
    for w in raws {
        if let Some(target) = request.eligible(w, start, image, owner_hwnd) {
            total += 1;
            if selected.len() < cap {
                selected.push((target, w.clone()));
            }
        }
    }
    let truncated = total > selected.len();
    (selected, total, truncated)
}

fn rects_overlap(a: [f64; 4], b: [f64; 4]) -> bool {
    winlist::overlaps(a, b)
}

fn rect_covers(outer: [f64; 4], inner: [f64; 4]) -> bool {
    outer[0] <= inner[0]
        && outer[1] <= inner[1]
        && outer[0] + outer[2] >= inner[0] + inner[2]
        && outer[1] + outer[3] >= inner[1] + inner[3]
}

/// Black out masked rectangles in window-local coordinates, fit to `max_edge`,
/// encode to JPEG, and enforce `max_bytes`.
pub fn redact_and_encode_preview(
    mut img: Bgra,
    region: [f64; 4],
    hide: &[[f64; 4]],
    max_edge: u32,
    max_bytes: usize,
    encode: &dyn Fn(&Bgra) -> Result<Vec<u8>, String>,
) -> Result<(u32, u32, bool, Vec<u8>), &'static str> {
    if hide.iter().any(|&r| rect_covers(r, region)) {
        return Err("redacted");
    }
    let redacted = hide.iter().any(|&r| rects_overlap(region, r));
    if redacted {
        black_out(&mut img.data, img.width, img.height, 4, region, hide);
    }
    let edge = max_edge.clamp(MIN_PREVIEW_EDGE, MAX_PREVIEW_EDGE);
    let fitted = frame::fit(img, edge);
    let jpeg = encode(&fitted).map_err(|_| "encode_failed")?;
    if jpeg.len() < 4 || jpeg[..2] != [0xFF, 0xD8] {
        return Err("encode_failed");
    }
    if jpeg.len() > max_bytes.clamp(MIN_MAX_BYTES, HARD_MAX_BYTES) {
        return Err("too_large");
    }
    Ok((fitted.width, fitted.height, redacted, jpeg))
}

/// Verify that a freshly queried window still matches the captured candidate's
/// exact identity, app, display scope, and visibility.
pub fn candidate_still_live(
    expected_target: TargetBinding,
    expected_hwnd: isize,
    expected_display: [f64; 4],
    app: &str,
    displays: &[[f64; 4]],
    live: Option<&RawWindow>,
    start: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    owner_hwnd: &dyn Fn(isize) -> isize,
) -> bool {
    let Some(w) = live else { return false };
    let request = WindowRequest {
        app,
        title: None,
        spoken_hint: None,
        displays,
        foreground: 0,
    };
    let Some(target) = request.eligible(w, start, image, owner_hwnd) else {
        return false;
    };
    w.hwnd == expected_hwnd
        && target == expected_target
        && winlist::display_for_window(w.rect(), displays) == Some(expected_display)
}

/// Collect bounded per-window previews with pre/post identity and redaction
/// checks. Purely parameterized so tests never touch the real desktop or COM.
#[allow(clippy::too_many_arguments)]
pub fn collect_previews(
    args: &PreviewArgs,
    session: Option<u32>,
    consent: Result<(), ConsentDenial>,
    supported: Result<bool, String>,
    displays: &[[f64; 4]],
    raws: &[RawWindow],
    start: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    title: &dyn Fn(isize) -> String,
    owner_hwnd: &dyn Fn(isize) -> isize,
    fresh_live: &dyn Fn(isize) -> Option<RawWindow>,
    vault_rects_for: &dyn Fn(u32, isize) -> Result<Vec<[f64; 4]>, String>,
    capture_one: &mut dyn FnMut(isize, Duration) -> Result<WindowRead, String>,
    encode: &dyn Fn(&Bgra) -> Result<Vec<u8>, String>,
) -> Result<PreviewReport, String> {
    if let Some(why) = frame::capture_unavailable(session, consent, supported, true) {
        return Err(why);
    }
    if displays.is_empty() {
        return Err("capture: no monitor".into());
    }
    let (selected, total_eligible, truncated) =
        select_candidates(raws, &args.app, displays, args.max_previews, start, image, owner_hwnd);

    let deadline = Instant::now() + Duration::from_millis(args.timeout_ms.clamp(MIN_TIMEOUT_MS, HARD_TIMEOUT_MS));
    let mut candidates = Vec::with_capacity(selected.len());

    for (idx, (target, raw)) in selected.into_iter().enumerate() {
        let id = format!("w{}", idx + 1);
        let display = match winlist::display_for_window(raw.rect(), displays) {
            Some(d) => d,
            None => continue,
        };
        let raw_title = title(raw.hwnd);
        let safe_title = sanitize_title(&raw_title);
        let mut entry = CandidateWindow {
            id,
            hwnd: raw.hwnd,
            pid: target.pid,
            start_time: target.start_time,
            display,
            bounds: raw.bounds,
            title: safe_title,
            redacted: false,
            skipped_reason: None,
            width: 0,
            height: 0,
            jpeg_b64: None,
        };

        let img_path = image(target.pid);
        if let Some(reason) = restriction_reason(&raw, img_path.as_deref(), &raw_title) {
            entry.skipped_reason = Some(reason.into());
            candidates.push(entry);
            continue;
        }

        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            entry.skipped_reason = Some("budget_exceeded".into());
            candidates.push(entry);
            continue;
        }

        // Pre-capture liveness & vault masking check.
        let pre_live = fresh_live(raw.hwnd);
        if !candidate_still_live(
            target,
            raw.hwnd,
            display,
            &args.app,
            displays,
            pre_live.as_ref(),
            start,
            image,
            owner_hwnd,
        ) {
            entry.skipped_reason = Some("stale_target".into());
            candidates.push(entry);
            continue;
        }
        let pre_title = title(raw.hwnd);
        let pre_path = image(target.pid);
        if let Some(reason) = restriction_reason(pre_live.as_ref().unwrap(), pre_path.as_deref(), &pre_title) {
            entry.skipped_reason = Some(reason.into());
            candidates.push(entry);
            continue;
        }
        let mut hide = match vault_rects_for(target.pid, raw.hwnd) {
            Ok(rects) => rects,
            Err(_) => {
                entry.skipped_reason = Some("mask_unavailable".into());
                candidates.push(entry);
                continue;
            }
        };

        // Per-window capture (never full desktop, never moves pointer, never focuses).
        let read = capture_one(raw.hwnd, remaining.min(Duration::from_millis(1500)));
        let pixels = match read {
            Ok(WindowRead::Pixels(img)) => img,
            Ok(WindowRead::Dropped) => {
                entry.skipped_reason = Some("stale_target".into());
                candidates.push(entry);
                continue;
            }
            Ok(WindowRead::Refused(_)) => {
                entry.skipped_reason = Some("capture_refused".into());
                candidates.push(entry);
                continue;
            }
            Err(e) if e.contains("no frame") => {
                entry.skipped_reason = Some("capture_timeout".into());
                candidates.push(entry);
                continue;
            }
            Err(_) => {
                entry.skipped_reason = Some("capture_refused".into());
                candidates.push(entry);
                continue;
            }
        };

        // Post-capture liveness, restriction, and fresh vault masking check.
        let post_live = fresh_live(raw.hwnd);
        if !candidate_still_live(
            target,
            raw.hwnd,
            display,
            &args.app,
            displays,
            post_live.as_ref(),
            start,
            image,
            owner_hwnd,
        ) {
            entry.skipped_reason = Some("stale_target".into());
            candidates.push(entry);
            continue;
        }
        let post_title = title(raw.hwnd);
        let post_path = image(target.pid);
        if let Some(reason) = restriction_reason(post_live.as_ref().unwrap(), post_path.as_deref(), &post_title) {
            entry.skipped_reason = Some(reason.into());
            candidates.push(entry);
            continue;
        }
        let post_hide = match vault_rects_for(target.pid, raw.hwnd) {
            Ok(rects) => rects,
            Err(_) => {
                entry.skipped_reason = Some("mask_unavailable".into());
                candidates.push(entry);
                continue;
            }
        };
        hide.extend(post_hide);

        let region = post_live.as_ref().unwrap().rect();
        entry.bounds = post_live.as_ref().unwrap().bounds;
        entry.title = sanitize_title(&post_title);
        match redact_and_encode_preview(pixels, region, &hide, args.max_edge, args.max_bytes, encode) {
            Ok((w, h, redacted, jpeg)) => {
                entry.width = w;
                entry.height = h;
                entry.redacted = redacted;
                entry.jpeg_b64 = Some(base64_encode(&jpeg));
            }
            Err(reason) => {
                entry.skipped_reason = Some(reason.into());
            }
        }
        candidates.push(entry);
    }

    Ok(PreviewReport {
        protocol: PROTOCOL_VERSION,
        app: args.app.clone(),
        total_eligible,
        truncated,
        candidates,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const DISPLAY_1: [f64; 4] = [0.0, 0.0, 1920.0, 1080.0];
    const DISPLAY_2: [f64; 4] = [1920.0, 0.0, 1920.0, 1080.0];

    fn win(hwnd: isize, pid: u32, bounds: [i32; 4]) -> RawWindow {
        RawWindow {
            hwnd,
            pid,
            visible: true,
            bounds,
            class: "Chrome_WidgetWin_1".into(),
            ..Default::default()
        }
    }

    fn solid(w: u32, h: u32, bgr: [u8; 3]) -> Bgra {
        let mut data = vec![0u8; w as usize * h as usize * 4];
        for px in data.chunks_exact_mut(4) {
            px[..3].copy_from_slice(&bgr);
            px[3] = 255;
        }
        Bgra { width: w, height: h, data }
    }

    fn fake_jpeg(img: &Bgra) -> Result<Vec<u8>, String> {
        let mut out = vec![0xFF, 0xD8, 0xFF, 0xE0];
        out.extend_from_slice(&img.width.to_le_bytes());
        out.extend_from_slice(&img.height.to_le_bytes());
        out.extend_from_slice(&img.data[..img.data.len().min(32)]);
        Ok(out)
    }

    fn default_args() -> PreviewArgs {
        PreviewArgs {
            app: "brave".into(),
            display: None,
            max_previews: 6,
            max_edge: 384,
            max_bytes: 96 * 1024,
            timeout_ms: 4000,
        }
    }

    #[test]
    fn parse_preview_args_returns_none_without_flag_and_fails_closed_on_unsafe_combos() {
        assert_eq!(parse_preview_args(&["--private".into(), "brave".into()]).unwrap(), None);
        assert!(parse_preview_args(&["--preview-windows".into()]).is_err());
        for forbidden in ["--text", "--stdin", "--auto-approve", "--show-password-managers", "--window"] {
            let args = vec![
                "--preview-windows".into(),
                "--private".into(),
                "brave".into(),
                forbidden.into(),
            ];
            assert!(parse_preview_args(&args).is_err(), "{forbidden} must be refused");
        }
        let ok = parse_preview_args(&[
            "--preview-windows".into(),
            "--private".into(),
            "brave".into(),
            "--display".into(),
            "2".into(),
            "--max-previews".into(),
            "99".into(),
            "--preview-edge".into(),
            "1024".into(),
            "--preview-max-bytes".into(),
            "999999".into(),
            "--preview-timeout-ms".into(),
            "99999".into(),
        ])
        .unwrap()
        .unwrap();
        assert_eq!(ok.app, "brave");
        assert_eq!(ok.display, Some(2));
        assert_eq!(ok.max_previews, HARD_MAX_PREVIEWS);
        assert_eq!(ok.max_edge, MAX_PREVIEW_EDGE);
        assert_eq!(ok.max_bytes, HARD_MAX_BYTES);
        assert_eq!(ok.timeout_ms, HARD_TIMEOUT_MS);
    }

    #[test]
    fn parse_hwnd_hint_validates_strict_identity_tuple() {
        assert_eq!(parse_hwnd_hint("hwnd:1234:567:890123"), Some((1234, 567, 890123)));
        assert_eq!(parse_hwnd_hint("hwnd:-42:10:99"), Some((-42, 10, 99)));
        for bad in [
            "aistudio",
            "tab:aistudio",
            "hwnd:0:1:2",
            "hwnd:1:0:2",
            "hwnd:1:2:0",
            "hwnd:1:2",
            "hwnd:1:2:3:4",
            "hwnd:+1:2:3",
            "hwnd:1:-2:3",
            "hwnd: 1:2:3",
            "hwnd:abc:2:3",
        ] {
            assert_eq!(parse_hwnd_hint(bad), None, "{bad:?} must be rejected");
        }
    }

    #[test]
    fn sanitize_title_strips_controls_bidi_and_truncates() {
        let dirty = "Brave\u{202e}  \t\nEvil\x00\x07\u{200b}   Title";
        assert_eq!(sanitize_title(dirty), "Brave Evil Title");
        let long = "a".repeat(200);
        assert_eq!(sanitize_title(&long).chars().count(), MAX_TITLE_CHARS);
    }

    #[test]
    fn base64_encode_matches_rfc4648() {
        assert_eq!(base64_encode(b""), "");
        assert_eq!(base64_encode(b"f"), "Zg==");
        assert_eq!(base64_encode(b"fo"), "Zm8=");
        assert_eq!(base64_encode(b"foo"), "Zm9v");
        assert_eq!(base64_encode(b"foobar"), "Zm9vYmFy");
    }

    #[test]
    fn select_candidates_enforces_display_app_visibility_and_cap() {
        let mut hidden = win(2, 10, [0, 0, 400, 300]);
        hidden.visible = false;
        let mut minimized = win(3, 10, [0, 0, 400, 300]);
        minimized.iconic = true;
        let mut cloaked = win(4, 10, [0, 0, 400, 300]);
        cloaked.cloaked = true;
        let other_display = win(5, 10, [1920, 0, 2320, 300]);
        let other_app = win(6, 20, [0, 0, 400, 300]);
        let popup = win(7, 10, [0, 0, 400, 300]);
        let w1 = win(1, 10, [0, 0, 400, 300]);
        let w8 = win(8, 10, [10, 10, 410, 310]);
        let w9 = win(9, 10, [20, 20, 420, 320]);

        let raws = vec![w1, hidden, minimized, cloaked, other_display, other_app, popup, w8, w9];
        let (sel, total, trunc) = select_candidates(
            &raws,
            "brave",
            &[DISPLAY_1],
            2,
            &|_| Some(100),
            &|pid| Some(if pid == 20 { "chrome.exe" } else { "brave.exe" }.into()),
            &|h| if h == 7 { 1 } else { 0 },
        );
        assert_eq!(total, 3);
        assert!(trunc);
        assert_eq!(sel.iter().map(|(_, w)| w.hwnd).collect::<Vec<_>>(), vec![1, 8]);
        assert_ne!(DISPLAY_1, DISPLAY_2);
    }

    #[test]
    fn collect_previews_refuses_when_os_capture_consent_denied() {
        let report = collect_previews(
            &default_args(),
            Some(1),
            Err(ConsentDenial::UserConsent),
            Ok(true),
            &[DISPLAY_1],
            &[win(1, 10, [0, 0, 400, 300])],
            &|_| Some(100),
            &|_| Some("brave.exe".into()),
            &|_| "Window".into(),
            &|_| 0,
            &|_| None,
            &|_, _| Ok(Vec::new()),
            &mut |_, _| panic!("must not capture when denied"),
            &fake_jpeg,
        );
        assert!(report.unwrap_err().contains("graphicsCaptureProgrammatic"));
    }

    #[test]
    fn collect_previews_skips_excluded_and_password_managers_and_masks_vaults() {
        let w_ok = win(1, 10, [0, 0, 800, 600]);
        let mut w_excl = win(2, 10, [0, 0, 800, 600]);
        w_excl.excluded_from_capture = true;
        let w_covered = win(3, 10, [0, 0, 800, 600]);
        let by_hwnd = |h: isize| match h {
            1 => Some(w_ok.clone()),
            2 => Some(w_excl.clone()),
            3 => Some(w_covered.clone()),
            _ => None,
        };
        let mut captured = Vec::new();
        let report = collect_previews(
            &default_args(),
            Some(1),
            Ok(()),
            Ok(true),
            &[DISPLAY_1],
            &[w_ok.clone(), w_excl.clone(), w_covered.clone()],
            &|_| Some(100),
            &|_| Some("brave.exe".into()),
            &|h| format!("Page {h}"),
            &|_| 0,
            &by_hwnd,
            // Overlapping vault partially masks window 1; fully covers window 3.
            &|_, h| {
                Ok(match h {
                    1 => vec![[0.0, 0.0, 100.0, 100.0]],
                    3 => vec![[0.0, 0.0, 800.0, 600.0]],
                    _ => Vec::new(),
                })
            },
            &mut |h, _| {
                captured.push(h);
                Ok(WindowRead::Pixels(solid(800, 600, [0, 0, 255])))
            },
            &fake_jpeg,
        )
        .unwrap();

        assert_eq!(captured, vec![1, 3], "excluded window is never captured");
        assert_eq!(report.candidates.len(), 3);
        let c1 = &report.candidates[0];
        assert!(c1.jpeg_b64.is_some());
        assert!(c1.redacted);
        assert_eq!(c1.width, 384);
        assert_eq!(c1.height, 288);
        assert_eq!(report.candidates[1].skipped_reason.as_deref(), Some("excluded_from_capture"));
        assert_eq!(report.candidates[2].jpeg_b64, None);
        assert_eq!(report.candidates[2].skipped_reason.as_deref(), Some("redacted"));

        // Direct password manager executable is never captured even if explicitly named.
        let pm_args = PreviewArgs {
            app: "bitwarden".into(),
            ..default_args()
        };
        let pm_report = collect_previews(
            &pm_args,
            Some(1),
            Ok(()),
            Ok(true),
            &[DISPLAY_1],
            &[win(10, 50, [0, 0, 400, 300])],
            &|_| Some(200),
            &|_| Some("Bitwarden.exe".into()),
            &|_| "Vault".into(),
            &|_| 0,
            &|_| Some(win(10, 50, [0, 0, 400, 300])),
            &|_, _| Ok(Vec::new()),
            &mut |_, _| panic!("password manager must never be captured"),
            &fake_jpeg,
        )
        .unwrap();
        assert_eq!(pm_report.candidates[0].skipped_reason.as_deref(), Some("password_manager"));
        assert_eq!(pm_report.candidates[0].jpeg_b64, None);

        // Verify JSON contains expected keys.
        let json = report.to_json();
        assert!(json.contains("\"protocol\":1"));
        assert!(json.contains("\"redacted\":true"));
        assert!(json.contains("\"excluded_from_capture\""));
        assert!(json.contains("\"redacted\""));
    }

    #[test]
    fn collect_previews_drops_pixels_if_identity_changes_during_capture() {
        use std::cell::Cell;
        let w1 = win(1, 10, [0, 0, 400, 300]);
        let reads = Cell::new(0usize);
        let report = collect_previews(
            &default_args(),
            Some(1),
            Ok(()),
            Ok(true),
            &[DISPLAY_1],
            &[w1.clone()],
            &|pid| if reads.get() >= 2 && pid == 10 { Some(999) } else { Some(100) },
            &|_| Some("brave.exe".into()),
            &|_| "Brave".into(),
            &|_| 0,
            &|_| {
                reads.set(reads.get() + 1);
                Some(w1.clone())
            },
            &|_, _| Ok(Vec::new()),
            &mut |_, _| Ok(WindowRead::Pixels(solid(400, 300, [10, 20, 30]))),
            &fake_jpeg,
        )
        .unwrap();
        assert_eq!(report.candidates[0].jpeg_b64, None);
        assert_eq!(report.candidates[0].skipped_reason.as_deref(), Some("stale_target"));
    }

    #[test]
    fn redact_and_encode_preview_enforces_byte_limit() {
        let big_enc = |_: &Bgra| {
            let mut v = vec![0xFF, 0xD8, 0xFF, 0xE0];
            v.resize(5000, 1);
            Ok(v)
        };
        let err = redact_and_encode_preview(solid(320, 240, [0, 0, 255]), [0.0, 0.0, 320.0, 240.0], &[], 384, 4096, &big_enc);
        assert_eq!(err.unwrap_err(), "too_large");
    }
}
