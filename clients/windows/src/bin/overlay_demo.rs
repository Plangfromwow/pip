//! Standalone visual demo for the Freefall Windows click-through overlay.
//!
//! Run on an interactive desktop to see sample annotations for a few seconds:
//!   freefall-overlay-demo --seconds 6
//! Pass `--dry-run` to validate arguments and exit without opening any window.

#[cfg(not(windows))]
fn main() {
    eprintln!("freefall-overlay-demo runs on Windows only");
    std::process::exit(2);
}

#[cfg(windows)]
fn main() {
    if let Err(e) = run() {
        eprintln!("freefall-overlay-demo: {e}");
        std::process::exit(1);
    }
}

#[cfg(windows)]
fn parse_args() -> Result<(u64, bool), String> {
    let mut seconds = 6u64;
    let mut dry_run = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--dry-run" => dry_run = true,
            "--seconds" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--seconds requires a number".to_string())?;
                seconds = val
                    .parse::<u64>()
                    .map_err(|_| format!("invalid --seconds value: {val}"))?;
            }
            "--help" | "-h" => {
                println!("Usage: freefall-overlay-demo [--seconds N] [--dry-run]");
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok((seconds, dry_run))
}

#[cfg(windows)]
fn build_demo_snapshot(
    bounds: freefall_windows::win::overlay::VirtualBounds,
    primary: freefall_windows::win::overlay::VirtualBounds,
) -> freefall_windows::win::overlay::OverlaySnapshot {
    use freefall_windows::win::overlay::{OverlayColor, OverlayItem, OverlaySnapshot, virtual_to_canvas};

    let (ox, oy) = virtual_to_canvas(primary.x as f32, primary.y as f32, bounds);
    let pw = primary.width as f32;
    let ph = primary.height as f32;
    let cx = ox + pw * 0.5;
    let cy = oy + ph * 0.5;

    let pill_w = 340.0;
    let pill_h = 56.0;
    let pill_x = cx - pill_w * 0.5;
    let pill_y = oy + 28.0;

    // Anchor demo shapes relative to the center of the primary monitor.
    let dx = cx - 420.0;
    let dy = cy - 310.0;

    OverlaySnapshot {
        items: vec![
            OverlayItem::StatusPill {
                x: pill_x,
                y: pill_y,
                w: pill_w,
                h: pill_h,
                title: "Freefall Overlay Ready".into(),
                subtitle: "Click-through • primary monitor".into(),
                dot_color: OverlayColor::rgb(16, 185, 129),
                border_color: OverlayColor::rgba(16, 185, 129, 175),
                mic_level: 0.42,
            },
            OverlayItem::Highlight {
                x: dx + 120.0,
                y: dy + 120.0,
                w: 320.0,
                h: 110.0,
                fill: OverlayColor::rgba(59, 130, 246, 55),
                border: Some(OverlayColor::rgb(59, 130, 246)),
                stroke_width: 3.0,
                radius: 10.0,
            },
            OverlayItem::Box {
                x: dx + 520.0,
                y: dy + 140.0,
                w: 220.0,
                h: 90.0,
                color: OverlayColor::rgb(16, 185, 129),
                stroke_width: 3.0,
                radius: 8.0,
            },
            OverlayItem::Circle {
                cx: dx + 280.0,
                cy: dy + 380.0,
                radius: 52.0,
                color: OverlayColor::rgb(245, 158, 11),
                fill: Some(OverlayColor::rgba(245, 158, 11, 45)),
                stroke_width: 3.0,
            },
            OverlayItem::Arrow {
                x1: dx + 445.0,
                y1: dy + 175.0,
                x2: dx + 515.0,
                y2: dy + 185.0,
                color: OverlayColor::rgb(244, 63, 94),
                stroke_width: 4.0,
                head_size: 16.0,
                curved: true,
                label: Some("Next step".into()),
            },
            OverlayItem::StepBadge {
                cx: dx + 120.0,
                cy: dy + 120.0,
                number: 1,
                radius: 18.0,
                bg: OverlayColor::rgb(59, 130, 246),
                fg: OverlayColor::rgb(255, 255, 255),
            },
            OverlayItem::StepBadge {
                cx: dx + 520.0,
                cy: dy + 140.0,
                number: 2,
                radius: 18.0,
                bg: OverlayColor::rgb(16, 185, 129),
                fg: OverlayColor::rgb(255, 255, 255),
            },
            OverlayItem::Card {
                x: dx + 120.0,
                y: dy + 470.0,
                w: 360.0,
                h: 118.0,
                title: "Freefall Overlay Demo".into(),
                body: "Your clicks pass right through this overlay.\nScreen capture ignores these annotations."
                    .into(),
                bg: OverlayColor::rgba(17, 24, 39, 230),
                border: OverlayColor::rgb(96, 165, 250),
                fg: OverlayColor::rgb(243, 244, 246),
            },
            OverlayItem::Pointer {
                x: dx + 630.0,
                y: dy + 185.0,
                radius: 22.0,
                color: OverlayColor::rgb(56, 189, 248),
            },
        ],
    }
}

#[cfg(windows)]
fn run() -> Result<(), String> {
    use std::time::Duration;

    use freefall_windows::win::overlay::{OverlayHandle, primary_monitor_rect};

    let (seconds, dry_run) = parse_args()?;
    println!("Freefall overlay demo (click-through, topmost, excluded from capture)");
    println!("Usage: freefall-overlay-demo [--seconds N] [--dry-run]");

    let primary = primary_monitor_rect();

    if dry_run {
        let snapshot = build_demo_snapshot(primary, primary);
        println!(
            "dry-run: built sample scene with {} items on primary {:?} (no window opened).",
            snapshot.items.len(),
            primary
        );
        return Ok(());
    }

    let mut overlay = OverlayHandle::spawn()?;
    let bounds = overlay.bounds();
    let snapshot = build_demo_snapshot(bounds, primary);
    println!(
        "Showing {} annotations for {seconds}s on virtual {:?} (primary {:?}). Click through freely.",
        snapshot.items.len(),
        bounds,
        primary
    );
    overlay.update(snapshot);
    std::thread::sleep(Duration::from_secs(seconds));
    overlay.clear();
    overlay.shutdown();
    println!("Overlay closed cleanly.");
    Ok(())
}
