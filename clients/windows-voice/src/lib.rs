//! Standalone prototype for Pip Windows wake/sleep voice control.
//!
//! Zero external dependencies so the state machine, phrase matching, and
//! energy-based VAD can be tested fast and completely offline.

use std::time::{Duration, Instant};

/// High-level state of the voice assistant listener.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VoiceState {
    /// Waiting passively for a wake phrase; normal speech is ignored.
    Asleep,
    /// Awake and ready for commands or a sleep phrase.
    Awake,
    /// Awake with active speech detected by VAD.
    Listening,
}

/// What the Windows overlay should display for the current [`VoiceState`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverlayIndicator {
    /// Assistant is asleep; overlay stays hidden.
    Hidden,
    /// Assistant is awake and idle; gentle pulse.
    PulseAwake,
    /// Assistant is actively hearing speech; brighter listening glow.
    GlowListening,
}

impl OverlayIndicator {
    /// Maps a [`VoiceState`] to its overlay visual indicator.
    pub fn from_state(state: VoiceState) -> Self {
        match state {
            VoiceState::Asleep => Self::Hidden,
            VoiceState::Awake => Self::PulseAwake,
            VoiceState::Listening => Self::GlowListening,
        }
    }
}

impl From<VoiceState> for OverlayIndicator {
    fn from(state: VoiceState) -> Self {
        Self::from_state(state)
    }
}

/// Events emitted by [`VoiceController`] when processing transcripts or VAD updates.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VoiceEvent {
    Woke,
    WentToSleep,
    Command(String),
    StateChanged { from: VoiceState, to: VoiceState },
}

/// Configurable wake phrases, sleep phrases, and debounce cooldown.
#[derive(Debug, Clone)]
pub struct PhraseConfig {
    pub wake_phrases: Vec<String>,
    pub sleep_phrases: Vec<String>,
    pub cooldown: Duration,
}

impl Default for PhraseConfig {
    fn default() -> Self {
        Self::for_name("pip")
    }
}

impl PhraseConfig {
    pub fn for_name(name: &str) -> Self {
        Self {
            wake_phrases: vec![
                format!("hey {name}"),
                format!("hi {name}"),
                format!("ok {name}"),
                format!("okay {name}"),
            ],
            sleep_phrases: vec![
                format!("go to sleep {name}"),
                format!("{name} go to sleep"),
                format!("sleep {name}"),
            ],
            cooldown: Duration::from_millis(1200),
        }
    }

    /// Creates a config using normalized copies of the provided phrases.
    pub fn new(
        wake_phrases: impl IntoIterator<Item = impl AsRef<str>>,
        sleep_phrases: impl IntoIterator<Item = impl AsRef<str>>,
        cooldown: Duration,
    ) -> Self {
        Self {
            wake_phrases: wake_phrases
                .into_iter()
                .map(|s| normalize_transcript(s.as_ref()))
                .filter(|s| !s.is_empty())
                .collect(),
            sleep_phrases: sleep_phrases
                .into_iter()
                .map(|s| normalize_transcript(s.as_ref()))
                .filter(|s| !s.is_empty())
                .collect(),
            cooldown,
        }
    }
}

/// Normalizes a raw ASR transcript for reliable phrase matching.
///
/// - Lowercases all characters.
/// - Drops apostrophes (so `"don't"` stays `"dont"`).
/// - Treats all other punctuation / non-alphanumeric chars as separators.
/// - Collapses consecutive whitespace and trims leading/trailing spaces.
pub fn normalize_transcript(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut prev_space = true;

    for ch in text.chars() {
        if ch == '\'' || ch == '\u{2019}' {
            continue;
        }
        if ch.is_alphanumeric() {
            for lower in ch.to_lowercase() {
                out.push(lower);
            }
            prev_space = false;
        } else if !prev_space {
            out.push(' ');
            prev_space = true;
        }
    }

    if out.ends_with(' ') {
        out.pop();
    }
    out
}

/// Maps a quick demo voice command (as emitted by [`VoiceEvent::Command`]) to
/// the overlay action name used by the live protocol's `SHOW <action>` line.
///
/// Matching is case- and punctuation-insensitive (via [`normalize_transcript`]).
/// Returns `None` for phrases that are not overlay actions (wake/sleep phrases,
/// `"open calculator"`, `"scroll down"`, etc.).
pub fn overlay_action_for_command(command: &str) -> Option<&'static str> {
    match normalize_transcript(command).as_str() {
        "draw a circle" | "circle" => Some("circle"),
        "draw a box" | "box" => Some("box"),
        "draw an arrow" | "arrow" => Some("arrow"),
        "highlight" => Some("highlight"),
        "clear" | "clear screen" => Some("clear"),
        _ => None,
    }
}

/// Returns `true` when an awake command should end the live listener
/// (`"exit"` or `"stop"`).
pub fn is_quit_command(command: &str) -> bool {
    matches!(normalize_transcript(command).as_str(), "exit" | "stop")
}

/// Returns the remainder after `phrase` if `normalized` contains `phrase`
/// on word boundaries.
fn find_wake_phrase<'a>(normalized: &'a str, phrase: &str) -> Option<&'a str> {
    if phrase.is_empty() {
        return None;
    }
    for (idx, _) in normalized.match_indices(phrase) {
        let before_ok = idx == 0 || normalized.as_bytes()[idx - 1] == b' ';
        let end = idx + phrase.len();
        let after_ok = end == normalized.len() || normalized.as_bytes()[end] == b' ';
        if before_ok && after_ok {
            let rest = normalized[end..].trim_start();
            return Some(rest);
        }
    }
    None
}

fn contains_exact_phrase(normalized: &str, phrase: &str) -> bool {
    if phrase.is_empty() {
        return false;
    }
    if normalized == phrase {
        return true;
    }
    for (idx, _) in normalized.match_indices(phrase) {
        let before_ok = idx == 0 || normalized.as_bytes()[idx - 1] == b' ';
        let end = idx + phrase.len();
        let after_ok = end == normalized.len() || normalized.as_bytes()[end] == b' ';
        if before_ok && after_ok {
            return true;
        }
    }
    false
}

/// Wake/sleep voice state machine with transcript deduplication cooldown.
#[derive(Debug, Clone)]
pub struct VoiceController {
    state: VoiceState,
    config: PhraseConfig,
    last_transcript: Option<(String, Instant)>,
    last_transition: Option<Instant>,
}

impl VoiceController {
    /// Creates a new controller starting in [`VoiceState::Asleep`].
    pub fn new(config: PhraseConfig) -> Self {
        let normalized_config = PhraseConfig::new(
            config.wake_phrases,
            config.sleep_phrases,
            config.cooldown,
        );
        Self {
            state: VoiceState::Asleep,
            config: normalized_config,
            last_transcript: None,
            last_transition: None,
        }
    }

    /// Current voice state.
    pub fn state(&self) -> VoiceState {
        self.state
    }

    /// Current overlay indicator derived from [`Self::state`].
    pub fn overlay(&self) -> OverlayIndicator {
        OverlayIndicator::from_state(self.state)
    }

    /// Active phrase and cooldown configuration.
    pub fn config(&self) -> &PhraseConfig {
        &self.config
    }

    /// Updates state based on VAD speech activity while awake.
    ///
    /// Has no effect while [`VoiceState::Asleep`].
    pub fn set_speech_active(&mut self, speaking: bool) -> Vec<VoiceEvent> {
        let next = match (self.state, speaking) {
            (VoiceState::Asleep, _) => return Vec::new(),
            (VoiceState::Awake, true) => VoiceState::Listening,
            (VoiceState::Listening, false) => VoiceState::Awake,
            _ => return Vec::new(),
        };
        let from = self.state;
        self.state = next;
        vec![VoiceEvent::StateChanged { from, to: next }]
    }

    /// Processes a transcript using [`Instant::now`].
    pub fn process_transcript(&mut self, text: &str) -> Vec<VoiceEvent> {
        self.process_transcript_at(text, Instant::now())
    }

    /// Processes a transcript at an explicit timestamp (handy for deterministic tests).
    pub fn process_transcript_at(&mut self, text: &str, now: Instant) -> Vec<VoiceEvent> {
        let normalized = normalize_transcript(text);
        if normalized.is_empty() {
            return Vec::new();
        }

        // Deduplicate identical transcripts inside the cooldown window.
        if let Some((prev, prev_at)) = &self.last_transcript {
            if prev == &normalized && now.saturating_duration_since(*prev_at) < self.config.cooldown {
                return Vec::new();
            }
        }

        let in_transition_cooldown = self
            .last_transition
            .map(|t| now.saturating_duration_since(t) < self.config.cooldown)
            .unwrap_or(false);

        match self.state {
            VoiceState::Asleep => {
                if in_transition_cooldown {
                    return Vec::new();
                }
                for wake in &self.config.wake_phrases {
                    if let Some(remainder) = find_wake_phrase(&normalized, wake) {
                        let from = self.state;
                        self.state = VoiceState::Awake;
                        self.last_transition = Some(now);

                        let mut events = vec![
                            VoiceEvent::Woke,
                            VoiceEvent::StateChanged {
                                from,
                                to: VoiceState::Awake,
                            },
                        ];
                        if !remainder.is_empty() {
                            events.push(VoiceEvent::Command(remainder.to_string()));
                        }
                        self.last_transcript = Some((normalized, now));
                        return events;
                    }
                }
                self.last_transcript = Some((normalized, now));
                Vec::new()
            }
            VoiceState::Awake | VoiceState::Listening => {
                for sleep in &self.config.sleep_phrases {
                    if contains_exact_phrase(&normalized, sleep) {
                        if in_transition_cooldown {
                            return Vec::new();
                        }
                        let from = self.state;
                        self.state = VoiceState::Asleep;
                        self.last_transition = Some(now);
                        self.last_transcript = Some((normalized, now));

                        return vec![
                            VoiceEvent::WentToSleep,
                            VoiceEvent::StateChanged {
                                from,
                                to: VoiceState::Asleep,
                            },
                        ];
                    }
                }

                // Ignore accidental repeated wake phrase while already awake during cooldown.
                if in_transition_cooldown
                    && self
                        .config
                        .wake_phrases
                        .iter()
                        .any(|w| find_wake_phrase(&normalized, w).is_some())
                {
                    return Vec::new();
                }

                self.last_transcript = Some((normalized, now));
                let trimmed = text.trim();
                if trimmed.is_empty() {
                    Vec::new()
                } else {
                    vec![VoiceEvent::Command(trimmed.to_string())]
                }
            }
        }
    }
}

impl Default for VoiceController {
    fn default() -> Self {
        Self::new(PhraseConfig::default())
    }
}

/// Computes root-mean-square (RMS) energy of normalized PCM `f32` samples.
///
/// Returns `0.0` for an empty slice.
pub fn rms_level(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f32 = samples.iter().map(|s| s * s).sum();
    (sum_sq / samples.len() as f32).sqrt()
}

/// Simple energy-based voice activity detector with hangover frames.
///
/// Designed to sit directly behind a `cpal` / WASAPI audio callback chunker.
#[derive(Debug, Clone)]
pub struct EnergyVad {
    threshold: f32,
    hangover_frames: usize,
    remaining_hangover: usize,
    active: bool,
}

impl EnergyVad {
    /// Creates a new VAD with an RMS `threshold` and `hangover_frames` tail.
    pub fn new(threshold: f32, hangover_frames: usize) -> Self {
        Self {
            threshold: threshold.max(0.0),
            hangover_frames,
            remaining_hangover: 0,
            active: false,
        }
    }

    /// Processes a single audio frame and returns whether speech is currently active.
    pub fn process_frame(&mut self, samples: &[f32]) -> bool {
        let rms = rms_level(samples);
        if rms >= self.threshold {
            self.active = true;
            self.remaining_hangover = self.hangover_frames;
        } else if self.remaining_hangover > 0 {
            self.remaining_hangover -= 1;
            self.active = true;
        } else {
            self.active = false;
        }
        self.active
    }

    /// Whether the most recent frame was classified as active speech.
    pub fn is_active(&self) -> bool {
        self.active
    }

    /// Configured RMS energy threshold.
    pub fn threshold(&self) -> f32 {
        self.threshold
    }

    /// Configured hangover frame count.
    pub fn hangover_frames(&self) -> usize {
        self.hangover_frames
    }

    /// Resets hangover counter and sets active state back to `false`.
    pub fn reset(&mut self) {
        self.remaining_hangover = 0;
        self.active = false;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(base: Instant, ms: u64) -> Instant {
        base + Duration::from_millis(ms)
    }

    #[test]
    fn normalizes_case_punctuation_and_whitespace() {
        assert_eq!(normalize_transcript("  Hey, Pip!  "), "hey pip");
        assert_eq!(
            normalize_transcript("OK...   pip -- click-save?"),
            "ok pip click save"
        );
        assert_eq!(normalize_transcript("don't   stop"), "dont stop");
        assert_eq!(normalize_transcript("!!!   ???"), "");
    }

    #[test]
    fn ignores_normal_speech_while_asleep() {
        let mut vc = VoiceController::default();
        let now = Instant::now();

        let events = vc.process_transcript_at("click save and close tab", t(now, 0));
        assert!(events.is_empty());
        assert_eq!(vc.state(), VoiceState::Asleep);
        assert_eq!(vc.overlay(), OverlayIndicator::Hidden);
    }

    #[test]
    fn profile_name_replaces_wake_and_sleep_phrases() {
        let mut vc = VoiceController::new(PhraseConfig::for_name("nova"));
        let now = Instant::now();
        assert!(vc.process_transcript_at("hey pip", now).is_empty());
        let events = vc.process_transcript_at("Hey Nova, click save", t(now, 2000));
        assert!(events.contains(&VoiceEvent::Command("click save".to_string())));
        vc.process_transcript_at("sleep nova", t(now, 4000));
        assert_eq!(vc.state(), VoiceState::Asleep);
    }

    #[test]
    fn wake_phrase_transitions_to_awake() {
        let mut vc = VoiceController::default();
        let now = Instant::now();

        let events = vc.process_transcript_at("Hey, pip!", t(now, 0));
        assert_eq!(
            events,
            vec![
                VoiceEvent::Woke,
                VoiceEvent::StateChanged {
                    from: VoiceState::Asleep,
                    to: VoiceState::Awake,
                },
            ]
        );
        assert_eq!(vc.state(), VoiceState::Awake);
        assert_eq!(vc.overlay(), OverlayIndicator::PulseAwake);
    }

    #[test]
    fn wake_phrase_does_not_match_partial_word() {
        let mut vc = VoiceController::default();
        let now = Instant::now();

        for phrase in [
            "pipe",
            "piping",
            "paper",
            "pip install numpy",
            "hey pipe",
            "hey piping",
            "hey paper",
        ] {
            assert!(
                vc.process_transcript_at(phrase, t(now, 0)).is_empty(),
                "expected asleep controller to ignore {phrase:?}"
            );
            assert_eq!(vc.state(), VoiceState::Asleep);
        }

        // Wake up, then verify lookalike words do not trigger sleep.
        assert!(vc
            .process_transcript_at("hey pip", t(now, 2000))
            .contains(&VoiceEvent::Woke));
        for phrase in ["pipe", "piping", "pip install", "sleep pipe", "piping down"] {
            let events = vc.process_transcript_at(phrase, t(now, 4000));
            assert!(
                !events.contains(&VoiceEvent::WentToSleep),
                "expected awake controller not to sleep on {phrase:?}"
            );
            assert_eq!(vc.state(), VoiceState::Awake);
            // Advance clock across iterations by using distinct timestamps if needed;
            // here we only care that WentToSleep is never emitted.
        }
    }

    #[test]
    fn inline_command_after_wake_phrase_is_emitted() {
        let mut vc = VoiceController::default();
        let now = Instant::now();

        let events = vc.process_transcript_at("Hey pip, click save!", t(now, 0));
        assert_eq!(
            events,
            vec![
                VoiceEvent::Woke,
                VoiceEvent::StateChanged {
                    from: VoiceState::Asleep,
                    to: VoiceState::Awake,
                },
                VoiceEvent::Command("click save".to_string()),
            ]
        );
        assert_eq!(vc.state(), VoiceState::Awake);
    }

    #[test]
    fn commands_and_sleep_phrase_while_awake_and_listening() {
        let mut vc = VoiceController::default();
        let now = Instant::now();

        vc.process_transcript_at("ok pip", t(now, 0));

        // Speech activity toggles Awake -> Listening -> Awake.
        let listen_events = vc.set_speech_active(true);
        assert_eq!(
            listen_events,
            vec![VoiceEvent::StateChanged {
                from: VoiceState::Awake,
                to: VoiceState::Listening,
            }]
        );
        assert_eq!(vc.overlay(), OverlayIndicator::GlowListening);

        let cmd = vc.process_transcript_at("  Scroll down  ", t(now, 1500));
        assert_eq!(cmd, vec![VoiceEvent::Command("Scroll down".to_string())]);

        let sleep_events = vc.process_transcript_at("Go to sleep, pip.", t(now, 3000));
        assert_eq!(
            sleep_events,
            vec![
                VoiceEvent::WentToSleep,
                VoiceEvent::StateChanged {
                    from: VoiceState::Listening,
                    to: VoiceState::Asleep,
                },
            ]
        );
        assert_eq!(vc.state(), VoiceState::Asleep);
        assert_eq!(vc.overlay(), OverlayIndicator::Hidden);
    }

    #[test]
    fn cooldown_blocks_duplicate_transcripts_and_rapid_retrigger() {
        let mut vc = VoiceController::new(PhraseConfig::new(
            ["hey pip"],
            ["sleep pip"],
            Duration::from_millis(1000),
        ));
        let now = Instant::now();

        // First wake succeeds.
        assert_eq!(vc.process_transcript_at("hey pip", t(now, 0)).len(), 2);

        // Duplicate wake inside cooldown is dropped.
        assert!(vc.process_transcript_at("hey pip!", t(now, 400)).is_empty());

        // Alternate wake phrasing inside transition cooldown also ignored.
        assert!(vc
            .process_transcript_at("hey pip open menu", t(now, 500))
            .is_empty());

        // Sleep inside transition cooldown is dropped.
        assert!(vc
            .process_transcript_at("sleep pip", t(now, 600))
            .is_empty());

        // Once cooldown passes, sleep succeeds.
        assert_eq!(
            vc.process_transcript_at("sleep pip", t(now, 1100)),
            vec![
                VoiceEvent::WentToSleep,
                VoiceEvent::StateChanged {
                    from: VoiceState::Awake,
                    to: VoiceState::Asleep,
                },
            ]
        );

        // Duplicate command outside cooldown fires again properly.
        vc.process_transcript_at("hey pip", t(now, 2500));
        assert_eq!(
            vc.process_transcript_at("click ok", t(now, 2600)),
            vec![VoiceEvent::Command("click ok".to_string())]
        );
        assert!(vc.process_transcript_at("click ok", t(now, 3000)).is_empty());
        assert_eq!(
            vc.process_transcript_at("click ok", t(now, 3700)),
            vec![VoiceEvent::Command("click ok".to_string())]
        );
    }

    #[test]
    fn rms_and_energy_vad_with_hangover() {
        assert_eq!(rms_level(&[]), 0.0);
        assert_eq!(rms_level(&[0.0, 0.0, 0.0]), 0.0);
        assert!((rms_level(&[0.5, -0.5, 0.5, -0.5]) - 0.5).abs() < 1e-6);

        let loud = [0.2, -0.2, 0.2, -0.2];
        let quiet = [0.001, -0.001, 0.001, -0.001];

        let mut vad = EnergyVad::new(0.05, 2);
        assert!(!vad.process_frame(&quiet));
        assert!(!vad.is_active());

        // Speech starts.
        assert!(vad.process_frame(&loud));
        assert!(vad.is_active());

        // Hangover keeps VAD active for 2 quiet frames.
        assert!(vad.process_frame(&quiet));
        assert!(vad.process_frame(&quiet));

        // 3rd quiet frame drops back to inactive.
        assert!(!vad.process_frame(&quiet));
        assert!(!vad.is_active());
    }

    #[test]
    fn quick_commands_map_to_overlay_actions() {
        // Direct mapping, including long/short forms and case/punctuation.
        assert_eq!(overlay_action_for_command("circle"), Some("circle"));
        assert_eq!(overlay_action_for_command("Draw a circle!"), Some("circle"));
        assert_eq!(overlay_action_for_command("box"), Some("box"));
        assert_eq!(overlay_action_for_command("draw a box"), Some("box"));
        assert_eq!(overlay_action_for_command("arrow"), Some("arrow"));
        assert_eq!(overlay_action_for_command("draw an arrow"), Some("arrow"));
        assert_eq!(overlay_action_for_command("highlight"), Some("highlight"));
        assert_eq!(overlay_action_for_command("clear"), Some("clear"));
        assert_eq!(overlay_action_for_command("clear screen"), Some("clear"));

        // Non-overlay commands / wake phrases / empty input stay unmapped.
        assert_eq!(overlay_action_for_command("open calculator"), None);
        assert_eq!(overlay_action_for_command("open notepad"), None);
        assert_eq!(overlay_action_for_command("scroll down"), None);
        assert_eq!(overlay_action_for_command("hey pip"), None);
        assert_eq!(overlay_action_for_command(""), None);

        assert!(is_quit_command("exit"));
        assert!(is_quit_command("Stop!"));
        assert!(!is_quit_command("circle"));
        assert!(!is_quit_command(""));

        // End-to-end through the controller: wake, then each command while
        // awake produces a Command event that maps to the expected overlay.
        let mut vc = VoiceController::default();
        let now = Instant::now();
        assert!(vc.process_transcript_at("hey pip", t(now, 0)).contains(&VoiceEvent::Woke));

        let cases = [
            ("circle", "circle"),
            ("draw a circle", "circle"),
            ("box", "box"),
            ("draw a box", "box"),
            ("arrow", "arrow"),
            ("draw an arrow", "arrow"),
            ("highlight", "highlight"),
            ("clear", "clear"),
            ("clear screen", "clear"),
        ];
        for (i, (spoken, expected)) in cases.iter().enumerate() {
            let events = vc.process_transcript_at(spoken, t(now, 1500 * (i as u64 + 1)));
            let action = events.iter().find_map(|event| match event {
                VoiceEvent::Command(cmd) => overlay_action_for_command(cmd),
                _ => None,
            });
            assert_eq!(action, Some(*expected), "spoken {spoken:?}");
            assert_eq!(vc.state(), VoiceState::Awake);
        }
    }

    #[test]
    fn overlay_indicator_maps_all_states() {
        assert_eq!(OverlayIndicator::from(VoiceState::Asleep), OverlayIndicator::Hidden);
        assert_eq!(OverlayIndicator::from(VoiceState::Awake), OverlayIndicator::PulseAwake);
        assert_eq!(
            OverlayIndicator::from(VoiceState::Listening),
            OverlayIndicator::GlowListening
        );
    }
}
