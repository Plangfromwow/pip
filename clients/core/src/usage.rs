//! Wake-to-sleep token and cost usage tracking for the current session.

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Token and cost data from a single `model.call` brain event.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ModelCallUsage {
    pub source: String,
    pub provider: String,
    pub model: String,
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
    pub usd: Option<f64>,
    #[serde(default)]
    pub images: u64,
}

impl ModelCallUsage {
    /// Parses a `model.call` JSON payload, defaulting missing strings to `""`
    /// and missing/null `images` to `0`.
    pub fn from_json(data: &Value) -> Self {
        Self {
            source: data
                .get("source")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            provider: data
                .get("provider")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            model: data
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            input_tokens: data.get("input_tokens").and_then(Value::as_u64),
            output_tokens: data.get("output_tokens").and_then(Value::as_u64),
            usd: data.get("usd").and_then(Value::as_f64),
            images: data.get("images").and_then(Value::as_u64).unwrap_or(0),
        }
    }
}

/// Running totals for the current wake-to-sleep session.
#[derive(Debug, Default, Clone, PartialEq)]
pub struct SessionUsage {
    pub calls: u64,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub usd: f64,
    pub unknown_calls: u64,
}

impl SessionUsage {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn total_tokens(&self) -> u64 {
        self.input_tokens.saturating_add(self.output_tokens)
    }

    pub fn reset(&mut self) {
        *self = Self::default();
    }

    pub fn record(&mut self, call: &ModelCallUsage) {
        self.calls = self.calls.saturating_add(1);
        if call.input_tokens.is_none() || call.output_tokens.is_none() {
            self.unknown_calls = self.unknown_calls.saturating_add(1);
        }
        self.input_tokens = self
            .input_tokens
            .saturating_add(call.input_tokens.unwrap_or(0));
        self.output_tokens = self
            .output_tokens
            .saturating_add(call.output_tokens.unwrap_or(0));
        if let Some(cost) = call.usd {
            self.usd += cost;
        }
    }

    pub fn record_json(&mut self, data: &Value) {
        let call = ModelCallUsage::from_json(data);
        self.record(&call);
    }

    /// Short summary string suitable for the status pill.
    pub fn format_pill_summary(&self) -> String {
        if self.calls == 0 {
            return "0 tok (local)".to_string();
        }
        let total = self.total_tokens();
        let tok = if total >= 2_000 {
            format!("{:.1}k tok", total as f64 / 1_000.0)
        } else {
            format!("{} tok", format_u64(total))
        };
        if self.usd > 0.0 {
            format!("{tok} ({})", format_usd(self.usd))
        } else {
            tok
        }
    }

    /// Concise one-line report emitted when returning to sleep.
    pub fn format_sleep_report(&self) -> String {
        let total = self.total_tokens();
        let call_word = if self.calls == 1 { "call" } else { "calls" };
        let cost = format_usd(self.usd);
        let unknown_suffix = if self.unknown_calls > 0 {
            format!(", {} unknown", self.unknown_calls)
        } else {
            String::new()
        };
        format!(
            "Session: {} tokens ({} in / {} out), {}, {} {}{}",
            format_u64(total),
            format_u64(self.input_tokens),
            format_u64(self.output_tokens),
            cost,
            self.calls,
            call_word,
            unknown_suffix,
        )
    }
}

fn format_u64(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, ch) in s.chars().enumerate() {
        if i > 0 && (s.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

fn format_usd(usd: f64) -> String {
    if usd == 0.0 {
        "$0.00".to_string()
    } else if usd < 0.01 {
        format!("${usd:.4}")
    } else {
        format!("${usd:.2}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn zero_calls() {
        let usage = SessionUsage::new();
        assert_eq!(usage.calls, 0);
        assert_eq!(usage.total_tokens(), 0);
        assert_eq!(usage.unknown_calls, 0);
        assert_eq!(usage.format_pill_summary(), "0 tok (local)");
        assert_eq!(
            usage.format_sleep_report(),
            "Session: 0 tokens (0 in / 0 out), $0.00, 0 calls"
        );
    }

    #[test]
    fn single_reported_call_json() {
        let mut usage = SessionUsage::new();
        usage.record_json(&json!({
            "task_id": "1",
            "source": "planner",
            "provider": "openrouter",
            "model": "google/gemini-3.1-flash-lite",
            "turn": 1,
            "images": 1,
            "input_tokens": 1100,
            "output_tokens": 140,
            "usd": 0.000412,
            "billing": "reported",
            "cmd_ids": ["c1", "c2"]
        }));

        assert_eq!(usage.calls, 1);
        assert_eq!(usage.input_tokens, 1100);
        assert_eq!(usage.output_tokens, 140);
        assert_eq!(usage.total_tokens(), 1240);
        assert_eq!(usage.unknown_calls, 0);
        assert_eq!(usage.format_pill_summary(), "1,240 tok ($0.0004)");
        assert_eq!(
            usage.format_sleep_report(),
            "Session: 1,240 tokens (1,100 in / 140 out), $0.0004, 1 call"
        );
    }

    #[test]
    fn multiple_calls_and_compact_pill() {
        let mut usage = SessionUsage::new();
        usage.record(&ModelCallUsage {
            source: "planner".into(),
            provider: "openrouter".into(),
            model: "gemini".into(),
            input_tokens: Some(1500),
            output_tokens: Some(200),
            usd: Some(0.015),
            images: 1,
        });
        usage.record(&ModelCallUsage {
            source: "decider".into(),
            provider: "openrouter".into(),
            model: "gemini".into(),
            input_tokens: Some(300),
            output_tokens: Some(100),
            usd: Some(0.005),
            images: 0,
        });

        assert_eq!(usage.calls, 2);
        assert_eq!(usage.total_tokens(), 2100);
        assert_eq!(usage.format_pill_summary(), "2.1k tok ($0.02)");
        assert_eq!(
            usage.format_sleep_report(),
            "Session: 2,100 tokens (1,800 in / 300 out), $0.02, 2 calls"
        );
    }

    #[test]
    fn unknown_and_null_fields() {
        let mut usage = SessionUsage::new();
        usage.record_json(&json!({
            "task_id": "2",
            "source": "planner",
            "provider": "anthropic",
            "model": "claude-sonnet-5-6",
            "turn": 1,
            "images": 1,
            "input_tokens": null,
            "output_tokens": null,
            "usd": null,
            "billing": "unknown",
            "cmd_ids": []
        }));

        assert_eq!(usage.calls, 1);
        assert_eq!(usage.unknown_calls, 1);
        assert_eq!(usage.total_tokens(), 0);
        assert_eq!(usage.format_pill_summary(), "0 tok");
        assert_eq!(
            usage.format_sleep_report(),
            "Session: 0 tokens (0 in / 0 out), $0.00, 1 call, 1 unknown"
        );
    }

    #[test]
    fn reset_clears_totals() {
        let mut usage = SessionUsage::new();
        usage.record_json(&json!({
            "source": "planner",
            "provider": "openrouter",
            "model": "test",
            "images": 0,
            "input_tokens": 500,
            "output_tokens": 50,
            "usd": 0.001
        }));
        assert_eq!(usage.calls, 1);

        usage.reset();
        assert_eq!(usage, SessionUsage::new());
        assert_eq!(usage.format_pill_summary(), "0 tok (local)");
    }
}
