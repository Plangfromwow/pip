use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::process::{self, Child, ChildStdin, Command, ExitStatus, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use freefall_windows_voice::{
    is_quit_command, overlay_action_for_command, EnergyVad, OverlayIndicator, PhraseConfig,
    VoiceController, VoiceEvent, VoiceState,
};

const DEFAULT_SCRIPT: &[&str] = &[
    "just chatting in the background",
    "hey pip",
    "hey pip", // duplicate inside cooldown
    "open terminal",
    "hey pip click save",
    "go to sleep pip",
    "background speech ignored again",
    "ok pip scroll down",
    "pip go to sleep",
];

const USAGE: &str = "usage: freefall-windows-voice [--script <file> | <transcript>...]\n       freefall-windows-voice --live [--emit-overlay] [--use-dictation]";

/// Mic level (0..1) at or above which the live listener reports `Listening`.
const LIVE_VAD_THRESHOLD: f32 = 0.20;
/// Hangover frames for the live VAD (~10 LEVEL lines/s => ~600 ms tail).
const LIVE_VAD_HANGOVER_FRAMES: usize = 6;

fn load_script(args: &[String]) -> Result<Vec<String>, String> {
    if args.is_empty() {
        return Ok(DEFAULT_SCRIPT.iter().map(|s| (*s).to_string()).collect());
    }

    if args[0] == "--script" {
        if args.len() < 2 {
            return Err(USAGE.to_string());
        }
        let raw = fs::read_to_string(&args[1])
            .map_err(|e| format!("failed to read script '{}': {}", args[1], e))?;
        let lines = raw
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty() && !line.starts_with('#'))
            .map(str::to_string)
            .collect();
        return Ok(lines);
    }

    Ok(args.to_vec())
}

fn format_event(event: &VoiceEvent) -> String {
    match event {
        VoiceEvent::Woke => "Woke".to_string(),
        VoiceEvent::WentToSleep => "WentToSleep".to_string(),
        VoiceEvent::Command(cmd) => format!("Command({cmd:?})"),
        VoiceEvent::StateChanged { from, to } => format!(
            "StateChanged({from:?} -> {to:?}, overlay: {:?} -> {:?})",
            OverlayIndicator::from_state(*from),
            OverlayIndicator::from_state(*to),
        ),
    }
}

// ---------------------------------------------------------------------------
// Simulator mode (default, unchanged behavior)
// ---------------------------------------------------------------------------

fn run_simulator(args: &[String]) {
    let lines = match load_script(args) {
        Ok(lines) => lines,
        Err(err) => {
            eprintln!("{err}");
            process::exit(1);
        }
    };

    let mut controller = VoiceController::default();
    let start = Instant::now();
    // Advance the simulated clock per line so only the intentional duplicate test
    // triggers cooldown in the default demo script.
    let mut elapsed_ms: u64 = 0;

    println!(
        "Pip Voice Simulator | initial state: {:?} | overlay: {:?}",
        controller.state(),
        controller.overlay()
    );
    println!();

    for (idx, line) in lines.iter().enumerate() {
        let step_ms = if idx == 2 && args.is_empty() { 300 } else { 1500 };
        elapsed_ms += step_ms;

        let events = controller.process_transcript_at(line, start + Duration::from_millis(elapsed_ms));
        println!("[{:02} | {:>5}ms] transcript: {:?}", idx + 1, elapsed_ms, line);
        if events.is_empty() {
            println!("              -> (ignored)");
        } else {
            for event in &events {
                println!("              -> {}", format_event(event));
            }
        }
    }

    println!();
    println!(
        "Final state: {:?} | overlay: {:?}",
        controller.state(),
        controller.overlay()
    );
}

// ---------------------------------------------------------------------------
// Live mode (--live): bridges the System.Speech listener script into VoiceController
// ---------------------------------------------------------------------------

fn state_token(state: VoiceState) -> &'static str {
    match state {
        VoiceState::Asleep => "asleep",
        VoiceState::Awake => "awake",
        VoiceState::Listening => "listening",
    }
}

/// Streams human-friendly status and/or the machine-readable overlay protocol.
///
/// - Default: human-readable lines on stdout, plus a compact live level meter
///   when stdout is an interactive terminal.
/// - `--emit-overlay`: stdout carries ONLY the overlay protocol lines
///   (`STATE ...`, `LEVEL ...`, `SHOW ...`, `QUIT`, `ERROR ...`); human
///   status lines go to stderr.
struct LivePrinter {
    overlay: bool,
    tty: bool,
    meter_visible: bool,
    stdout_closed: bool,
}

impl LivePrinter {
    fn new(overlay: bool) -> Self {
        Self {
            overlay,
            tty: !overlay && io::stdout().is_terminal(),
            meter_visible: false,
            stdout_closed: false,
        }
    }

    fn write_stdout(&mut self, text: &str, newline: bool) -> bool {
        if self.stdout_closed {
            return false;
        }
        let mut stdout = io::stdout().lock();
        let res = if newline {
            writeln!(stdout, "{text}")
        } else {
            write!(stdout, "{text}")
        }
        .and_then(|_| stdout.flush());
        if res.is_err() {
            self.stdout_closed = true;
            return false;
        }
        true
    }

    fn human(&mut self, message: &str) {
        if self.overlay {
            let line = format!("{message}\n");
            let mut stderr = io::stderr().lock();
            let _ = stderr.write_all(line.as_bytes());
            let _ = stderr.flush();
        } else {
            if self.meter_visible {
                let _ = self.write_stdout(&format!("\r{:80}\r", ""), false);
                self.meter_visible = false;
            }
            let _ = self.write_stdout(message, true);
        }
    }

    fn overlay(&mut self, line: &str) -> bool {
        if self.overlay {
            return self.write_stdout(line, true);
        }
        true
    }

    fn level(&mut self, level: f32) -> bool {
        if self.overlay {
            return self.write_stdout(&format!("LEVEL {level:.2}"), true);
        } else if self.tty {
            let filled = (level.clamp(0.0, 1.0) * 20.0).round() as usize;
            let bar = format!("{}{}", "#".repeat(filled), "-".repeat(20 - filled));
            if !self.write_stdout(&format!("\r[level] [{bar}] {level:.2}"), false) {
                return false;
            }
            self.meter_visible = true;
        }
        true
    }
}

/// Translates controller events into human status lines and overlay protocol
/// lines. Returns `true` if a command asked the live listener to quit.
fn handle_voice_events(
    events: Vec<VoiceEvent>,
    controller: &VoiceController,
    printer: &mut LivePrinter,
) -> bool {
    let mut quit_requested = false;

    for event in events {
        match event {
            VoiceEvent::Woke => {
                printer.human(&format!(
                    "  -> Woke! Listening for commands (overlay: {:?}).",
                    controller.overlay()
                ));
            }
            VoiceEvent::WentToSleep => {
                printer.human("  -> Going to sleep.");
            }
            VoiceEvent::StateChanged { from, to } => {
                printer.human(&format!(
                    "  -> State: {from:?} -> {to:?} (overlay: {:?})",
                    OverlayIndicator::from_state(to)
                ));
                if !printer.overlay(&format!("STATE {}", state_token(to))) {
                    return true;
                }
            }
            VoiceEvent::Command(cmd) => {
                if is_quit_command(&cmd) {
                    printer.human(&format!("  -> Command: {cmd:?} => quit"));
                    let _ = printer.overlay("QUIT");
                    quit_requested = true;
                } else if let Some(action) = overlay_action_for_command(&cmd) {
                    printer.human(&format!("  -> Command: {cmd:?} => SHOW {action}"));
                    if !printer.overlay(&format!("SHOW {action}")) {
                        return true;
                    }
                } else if !printer.overlay {
                    printer.human(&format!("  -> Command: {cmd:?} (no overlay action)"));
                }
            }
        }
    }

    quit_requested
}

fn find_listener_script() -> Option<PathBuf> {
    let mut candidates = Vec::new();

    // Optional override (also handy for testing the bridge with a fake listener).
    if let Some(custom) = env::var_os("FREEFALL_VOICE_LISTENER") {
        if !custom.is_empty() {
            candidates.push(PathBuf::from(custom));
        }
    }

    candidates.push(Path::new(env!("CARGO_MANIFEST_DIR")).join("listen_win.ps1"));

    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            // Script copied next to the exe.
            candidates.push(dir.join("listen_win.ps1"));
            // e.g. clients/target-voice/debug/freefall-windows-voice.exe -> clients/windows-voice/
            candidates.push(dir.join("../../windows-voice/listen_win.ps1"));
        }
    }

    candidates.into_iter().find(|path| path.is_file())
}

fn shutdown_listener(child: &mut Child, stdin: Option<ChildStdin>) -> Option<ExitStatus> {
    if let Some(mut stdin) = stdin {
        let _ = stdin.write_all(b"quit\n");
        let _ = stdin.flush();
        // Dropping `stdin` closes the pipe; the listener also exits on EOF.
    }

    let deadline = Instant::now() + Duration::from_millis(1500);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status),
            Ok(None) if Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(25));
            }
            _ => break,
        }
    }

    let _ = child.kill();
    child.wait().ok()
}

fn run_live(emit_overlay: bool, use_dictation: bool) -> i32 {
    let script = match find_listener_script() {
        Some(path) => path,
        None => {
            eprintln!(
                "error: could not find listen_win.ps1 (looked in the crate directory and next to the exe)"
            );
            return 2;
        }
    };

    let is_python = script
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("py"));

    let mut command = if is_python {
        let mut cmd = Command::new("python");
        cmd.arg("-u").arg(&script);
        cmd
    } else {
        let mut cmd = Command::new("powershell.exe");
        cmd.arg("-NoProfile")
            .arg("-ExecutionPolicy")
            .arg("Bypass")
            .arg("-File")
            .arg(&script);
        if use_dictation {
            cmd.arg("-UseDictation");
        }
        cmd
    };
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());

    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(err) => {
            let launcher = if is_python { "python" } else { "powershell.exe" };
            eprintln!("error: failed to launch {launcher}: {err}");
            return 2;
        }
    };

    let mut printer = LivePrinter::new(emit_overlay);
    printer.human(&format!(
        "Pip Voice Live | listener: {}",
        script.display()
    ));
    if use_dictation {
        printer.human("  dictation grammar: on (low weight)");
    }
    let name = env::var("FREEFALL_PIP_NAME").unwrap_or_else(|_| "pip".to_string());
    printer.human(&format!(
        "  initial state: {:?} | overlay: {:?} | say \"hey {name}\" to wake, \"exit\" to quit",
        VoiceState::Asleep,
        OverlayIndicator::from_state(VoiceState::Asleep)
    ));

    let child_stdin = child.stdin.take();
    let stdout = match child.stdout.take() {
        Some(stdout) => stdout,
        None => {
            eprintln!("error: failed to capture listener stdout");
            let _ = child.kill();
            let _ = child.wait();
            return 2;
        }
    };
    let mut reader = BufReader::new(stdout);

    let mut controller = VoiceController::new(PhraseConfig::for_name(&name));
    let mut vad = EnergyVad::new(LIVE_VAD_THRESHOLD, LIVE_VAD_HANGOVER_FRAMES);
    let mut saw_ready = false;
    let mut saw_error = false;
    let mut quit_requested = false;
    let mut buffer: Vec<u8> = Vec::new();

    loop {
        buffer.clear();
        match reader.read_until(b'\n', &mut buffer) {
            Ok(0) => break, // listener closed stdout / exited
            Ok(_) => {}
            Err(err) => {
                printer.human(&format!("Listener read error: {err}"));
                saw_error = true;
                break;
            }
        }

        let raw_line = String::from_utf8_lossy(&buffer);
        let line = raw_line.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            continue;
        }

        if let Some(rest) = line.strip_prefix("READY") {
            let culture = rest.trim();
            saw_ready = true;
            printer.human(&format!(
                "Listener READY (culture: {culture}). Listening on the default microphone..."
            ));
            if !printer.overlay("STATE asleep") {
                break;
            }
        } else if let Some(rest) = line.strip_prefix("LEVEL") {
            let level = rest.trim().parse::<f32>().unwrap_or(0.0).clamp(0.0, 1.0);
            if !printer.level(level) {
                break;
            }

            // Drive Awake <-> Listening from the mic level while awake.
            if controller.state() != VoiceState::Asleep {
                let speaking = vad.process_frame(&[level]);
                let events = controller.set_speech_active(speaking);
                if handle_voice_events(events, &controller, &mut printer) {
                    quit_requested = true;
                    break;
                }
            } else {
                vad.reset();
            }
        } else if let Some(rest) = line.strip_prefix("HEARD") {
            let text = rest.trim();
            if text.is_empty() {
                continue;
            }
            // The bridge alone decides whether this is a private memory request.
            // Do not duplicate raw transcripts in the launcher's stderr.
            if !printer.overlay {
                printer.human(&format!("Heard: \"{text}\""));
            }
            if !printer.overlay(&format!("STATE heard {text}")) {
                break;
            }

            let events = controller.process_transcript(text);
            if events.is_empty() {
                printer.human(&format!("  (ignored while {:?})", controller.state()));
            }
            if handle_voice_events(events, &controller, &mut printer) {
                quit_requested = true;
                break;
            }
        } else if let Some(rest) = line.strip_prefix("ERROR") {
            let message = rest.trim();
            saw_error = true;
            printer.human(&format!("Listener error: {message}"));
            if !printer.overlay(&format!("ERROR {message}")) {
                break;
            }
        } else {
            printer.human(&format!("[listener] {line}"));
        }
    }

    let status = shutdown_listener(&mut child, child_stdin);
    let exit_code = status.and_then(|s| s.code()).unwrap_or(1);

    if printer.stdout_closed {
        return 0;
    }

    if quit_requested {
        printer.human("Stopped.");
        printer.human(&format!(
            "Final state: {:?} | overlay: {:?}",
            controller.state(),
            controller.overlay()
        ));
        return 0;
    }

    if !saw_ready {
        printer.human(&format!(
            "Live listener exited before READY (exit code {exit_code}). Check that a microphone is connected and an en-US speech recognizer is installed."
        ));
        return if exit_code == 0 { 1 } else { exit_code };
    }

    if saw_error || exit_code != 0 {
        printer.human(&format!("Live listener exited with code {exit_code}."));
        return if exit_code == 0 { 1 } else { exit_code };
    }

    printer.human("Listener stopped.");
    0
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();

    if args.first().map(String::as_str) == Some("--live") {
        let mut emit_overlay = false;
        let mut use_dictation = false;
        for arg in &args[1..] {
            match arg.as_str() {
                "--emit-overlay" => emit_overlay = true,
                "--use-dictation" => use_dictation = true,
                other => {
                    eprintln!("unknown option for --live: {other}");
                    eprintln!("{USAGE}");
                    process::exit(2);
                }
            }
        }
        process::exit(run_live(emit_overlay, use_dictation));
    }

    run_simulator(&args);
}
