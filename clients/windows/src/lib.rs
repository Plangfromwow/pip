//! Freefall client for Windows.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Windows backends:
//!
//! - capture: Windows.Graphics.Capture. Full screen (the default): one
//!   monitor item. Private mode (opt-in): one bound window and its owned
//!   popups within the bound process, composited on black; no
//!   window, no frame ([`frame`], [`winlist`], `win::capture`).
//! - accessibility: UI Automation, one cache request on the target's own
//!   windows; password fields are never read, only listed by role and frame
//!   and focused by element ([`uia`], `win::ax`).
//! - input: UIA patterns (Invoke, Toggle, Select, Value, SetFocus) for
//!   element lines and posted window messages for raw lines in background
//!   mode, never moving the pointer ([`background`]); SendInput tagged with
//!   EVENT_TAG only in drive mode, refused while a modifier is held ([`keys`]).
//! - user monitor: low-level keyboard and mouse hooks; Esc twice stops
//!   everything, user input takes over ([`hooks`], `win::monitor`).
//!
//! Everything that decides something is OS-neutral and tested on any OS.
//! The `win` module only calls the Windows APIs and is compiled on Windows
//! (checked from a Mac with `make check-windows`).

pub mod background;
pub mod brain;
pub mod frame;
pub mod hooks;
pub mod keys;
pub mod launch;
pub mod layout;
pub mod preview;
pub mod topology;
mod monitor_check;
pub mod uia;
pub mod winlist;

#[cfg(windows)]
pub mod win;

use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};

pub const CLIENT_NAME: &str = concat!(
    "freefall-windows/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown before the first frame: what is shared, with whom, and how to stop.
pub fn disclosure(a: &Args) -> String {
    let what = match &a.private {
        Some(name) => format!("only the selected window of {name} and its popups (Private mode)"),
        None => "your full screen (display 1)".into(),
    };
    format!(
        "Freefall is sharing {what} with the brain at {} until this run ends. \
         Windows draws a yellow border around what is shared. Press Esc twice to stop everything. \
         Esc twice may not reach Freefall while a window running as administrator has focus; \
         click another window first, or close this terminal to stop.",
        a.brain
    )
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Windows backends (Windows only).
pub fn main() -> i32 {
    let raw_args: Vec<String> = std::env::args().skip(1).collect();
    if raw_args.iter().any(|a| a == "--check-monitors") {
        return monitor_check::run(&raw_args);
    }
    match preview::parse_preview_args(&raw_args) {
        Ok(Some(preview_args)) => return run_preview(&preview_args),
        Ok(None) => {}
        Err(msg) => {
            eprintln!("{msg}");
            return 2;
        }
    }
    let a = match runner::cli_args() {
        Ok(a) => a,
        Err(code) => return code,
    };
    let print = |line: String| {
        use std::io::Write;
        println!("{line}");
        let _ = std::io::stdout().flush();
    };
    let result = if a.fake {
        // --fake never starts a brain: it is the Start menu entry's check
        // for one that already answers.
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print).map_err(explain)
    } else {
        run_real(&a, print)
    };
    runner::exit_code(result)
}

/// A real run, with the bundled brain started first when none listens
/// (public #1213), before anything is shared.
fn run_real(a: &Args, print: impl FnMut(String)) -> Result<(), String> {
    let exe = std::env::current_exe().unwrap_or_default();
    let ensured = brain::ensure(&a.brain, &exe, brain::START_WAIT)?;
    let mut started = ensured.started;
    if let Some(b) = &started {
        for note in b.notes() {
            eprintln!("brain: {note}");
        }
    }
    // The brain may listen on the next free port (another program held the asked one).
    let a = &Args {
        brain: ensured.url,
        ..a.clone()
    };
    let owner_token = ensured.owner_token;
    // A run without --text or --stdin only checks the connection: no capture
    // backend, no input hooks; the fake ones stand in and no frame is sent.
    let result = if a.text.is_none() && !a.stdin {
        let backends = fakes::backends(None).0;
        let hooks = RunHooks {
            owner_token,
            ..RunHooks::fake()
        };
        runner::run_with_output(CLIENT_NAME, a, backends, hooks, print)
    } else {
        real(a, owner_token, print)
    };
    match &mut started {
        // The brain this run started: if it died, its own output says why.
        Some(b) => result.map_err(|e| match b.exited() {
            Some(why) => format!("{e}\n{why}"),
            None => e,
        }),
        None => result.map_err(explain),
    }
}

/// "cannot reach the brain" alone does not say what to do: add how to start
/// one. Only for a brain this run did not start.
pub fn explain(error: String) -> String {
    if error.starts_with("cannot reach the brain:") {
        format!("{error}\n{}", brain::START_HINT)
    } else {
        error
    }
}

#[cfg(windows)]
fn real(a: &Args, owner_token: Option<String>, mut output: impl FnMut(String)) -> Result<(), String> {
    win::init()?;
    // Background and Drive open the app they are asked to share when it is
    // not running yet (launch.rs); Dry run and Guide only look for it.
    let windows_dir = launch::windows_dir(std::env::var_os("SystemRoot"));
    win::probe::clear_bound_window();
    let background = a.mode == freefall_client_core::protocol::Mode::Background;
    let (target, backends) = if let Some(name) = a.private.as_deref() {
        // Carry the matched name too (CalculatorApp can launch win32calc).
        let (initial, app) = launch::find_or_open(
            name,
            a.mode,
            &windows_dir,
            &mut |n: &str| win::find_target(n).map(|t| (t, n.to_owned())),
            &mut || win::find_folder_target().map(|t| (t, name.to_owned())),
            &mut |l: &launch::Launch| launch::start(l, &windows_dir, win::spawn_alone),
            launch::OPEN_WAIT,
            launch::OPEN_POLL,
            &mut output,
        )?;
        let (target, backends) = win::private_backends(initial, &app, a, background)?;
        (Some(target), backends)
    } else {
        (None, win::backends_with_max_edge(None, background, a.max_edge)?)
    };
    let monitor = win::monitor::Monitor::start()?;
    // Only real Windows runs attach the overlay, and lazily: the Win32 layered
    // window + DIB is only spawned on the first actual draw command so startup
    // and non-drawing tasks pay zero overlay cost.
    let draw_sink: Option<Box<dyn freefall_client_core::draw::DrawSink>> =
        Some(Box::new(win::draw_bridge::OverlayDrawSink::lazy()));
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: target.unwrap_or(FAKE_TARGET),
        // The session owns the monitor; the hooks come off when it ends.
        user_events: Box::new(move || monitor.drain()),
        // What is shared, printed once the user said yes.
        consent: Some(Gate::terminal(a.yes).sharing(disclosure(a))),
        owner_token,
        window_changed: None,
    };
    runner::run_with_output_with_draw(CLIENT_NAME, a, backends, hooks, output, draw_sink)
}

#[cfg(not(windows))]
fn real(a: &Args, owner_token: Option<String>, _: impl FnMut(String)) -> Result<(), String> {
    let _ = RunHooks {
        target: FAKE_TARGET,
        user_events: Box::new(Vec::new),
        consent: Some(Gate::terminal(a.yes)),
        owner_token,
        window_changed: None,
    };
    Err("the real Windows backends run on Windows only; use --fake here".into())
}

#[cfg(windows)]
fn run_preview(args: &preview::PreviewArgs) -> i32 {
    let result = (|| -> Result<(), String> {
        use std::io::Write;
        win::init()?;
        let report = win::capture::capture_window_previews(args)?;
        let json = report.to_json();
        let mut out = std::io::stdout().lock();
        writeln!(out, "{json}").map_err(|e| format!("stdout: {e}"))?;
        out.flush().map_err(|e| format!("stdout: {e}"))?;
        Ok(())
    })();
    runner::exit_code(result)
}

#[cfg(not(windows))]
fn run_preview(_: &preview::PreviewArgs) -> i32 {
    eprintln!("--preview-windows runs on Windows only");
    1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-windows/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn the_disclosure_names_what_is_shared() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen"));
        assert!(disclosure(&full).contains("Esc twice"));
        assert!(
            disclosure(&full).contains("running as administrator has focus"),
            "the hooks' known gap is said"
        );
        let private = runner::parse_args(&["--private".to_string(), "notepad".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the selected window of notepad and its popups"));
    }

    #[test]
    fn a_refused_brain_says_how_to_start_one() {
        let refused = "cannot reach the brain: connection refused (os error 10061)".to_string();
        let explained = explain(refused.clone());
        assert!(explained.starts_with(&refused));
        assert!(
            explained.contains("run freefall-brain in another terminal"),
            "{explained}"
        );
        assert!(explained.contains("--port"), "{explained}");
        let other = "handshake failed: bad response".to_string();
        assert_eq!(explain(other.clone()), other);
    }

    #[test]
    fn real_backends_say_where_they_run() {
        #[cfg(not(windows))]
        assert!(
            real(&runner::parse_args(&[]).unwrap(), None, |_| {})
                .unwrap_err()
                .contains("Windows only")
        );
    }
}
