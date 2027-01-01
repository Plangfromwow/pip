//! Exercise the real persistent loop without sockets, threads or an OS desktop.
use super::*;
use crate::protocol::{Envelope, encode, ev};
use crate::transport::Incoming;
use serde_json::{Value, json};

const TOKEN: &str = "0123456789abcdef0123456789abcdef";
const MARKER: &str = "TASK_VERIFIED 0123456789abcdef0123456789abcdef";

fn event(kind: &str, data: Value) -> String {
    encode(kind, Some("s"), 0.0, 1, &data)
}

fn action(line: &str) -> String {
    event(ev::COMMANDS, json!({"cmds": [{"cmd_id":"c", "line":line}]}))
}

fn done(task: usize, id: &str) -> Value {
    json!({"task_id":task, "state":"done", "origin":"user", "title":"test", "verified_input_id":id})
}

// Reply to each actual input envelope, so changes to capture traffic or event
// numbering cannot accidentally make a stale ID look current.
struct Brain<F> {
    reply: F,
    step: usize,
    pending: VecDeque<String>,
    enabled: bool,
}

impl<F: FnMut(usize, &str) -> Vec<String>> Transport for Brain<F> {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        assert!(!text.contains(TOKEN), "stdout token leaked to the brain");
        let env: Envelope = serde_json::from_str(&text).unwrap();
        match env.kind.as_str() {
            ev::SESSION_CREATE => {
                let caps = env.data["capabilities"].as_array().unwrap();
                assert_eq!(caps.contains(&json!("pip.workflow")), self.enabled);
                self.pending
                    .push_back(event(ev::SESSION_CREATED, json!({"session":"s", "brain":"test"})));
            }
            ev::INPUT_TEXT_APPEND => {
                self.step += 1;
                self.pending.extend((self.reply)(self.step, env.id.as_deref().unwrap()));
            }
            _ => {}
        }
        Ok(())
    }

    fn send_binary(&mut self, _: Vec<u8>) -> Result<(), String> {
        Ok(())
    }

    fn recv(&mut self, _: Duration) -> Result<Option<Incoming>, String> {
        Ok(Some(Incoming::Text(
            self.pending.pop_front().expect("missing fake brain reply"),
        )))
    }
}

fn run(token: Option<&str>, mode: Mode, count: usize, reply: impl FnMut(usize, &str) -> Vec<String>) -> Vec<String> {
    let brain = Brain {
        reply,
        step: 0,
        pending: VecDeque::new(),
        enabled: token == Some(TOKEN),
    };
    let mut cfg = ClientConfig::new("freefall-windows/0.2");
    cfg.mode = mode;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: FAKE_TARGET,
        name: "Fixture".into(),
    };
    let mut client = Client::new(cfg, brain, fakes::backends(Some(FAKE_TARGET)).0);
    if let Some(token) = token {
        client.enable_workflow(token.to_owned());
    }
    client.start(Duration::from_secs(1)).unwrap();
    let (tx, rx) = mpsc::channel();
    let mut out = Vec::new();
    let mut left = count;
    run_stdin_loop_with_rx(
        &mut client,
        Duration::from_secs(2),
        Duration::from_millis(80),
        &mut || false,
        &rx,
        &mut |line| {
            if line == "READY" || line == "TASK_OK" || line.starts_with("TASK_ERR") {
                tx.send(if left == 0 { "QUIT" } else { "step" }.into()).unwrap();
                left = left.saturating_sub(1);
            } else if line.starts_with("OVERLAY_CONFIRM deny ") {
                tx.send("DENY deny".into()).unwrap();
            } else if line.starts_with("OVERLAY_CONFIRM cancel ") {
                tx.send("CANCEL_TASK".into()).unwrap();
            }
            out.push(line);
        },
    )
    .unwrap();
    out
}

fn records(out: &[String]) -> Vec<&str> {
    out.iter()
        .flat_map(|s| s.lines())
        .filter(|l| l.starts_with("TASK_"))
        .collect()
}

#[test]
fn workflow_requires_opt_in_and_a_successful_action_in_this_step() {
    let verified = |n, id: &str| vec![action("press a"), event(ev::TASK_UPDATED, done(n, id))];
    for token in [None, Some("invalid\nvalue")] {
        assert_eq!(records(&run(token, Mode::Background, 1, verified)), ["TASK_OK"]);
    }
    assert_eq!(records(&run(Some(TOKEN), Mode::DryRun, 1, verified)), ["TASK_OK"]);
    let out = run(Some(TOKEN), Mode::Background, 4, |n, id| {
        let mut replies = match n {
            1 => vec![action("press a")],
            2 => vec![action("wait 0")],
            3 => vec![action("press a"), action("invalid")],
            _ => vec![],
        };
        replies.push(event(ev::TASK_UPDATED, done(n, id)));
        replies
    });
    assert_eq!(records(&out), [MARKER, "TASK_OK", "TASK_OK", "TASK_OK", "TASK_OK"]);
}

#[test]
fn workflow_ignores_stale_foreign_and_nonterminal_evidence() {
    let mut previous = String::new();
    let out = run(Some(TOKEN), Mode::Background, 7, |n, id| {
        let mut replies = vec![action("press a")];
        let mut task = done(n, id);
        match n {
            1 => previous = id.to_owned(),
            2 => task["verified_input_id"] = json!(previous),
            3 => {
                replies.push(event(ev::TASK_UPDATED, done(1, id))); // already completed
                task["state"] = json!("active");
                replies.push(event(ev::TASK_UPDATED, task.clone()));
                replies.push(event(ev::TASK_UPDATED, done(99, id)));
                task["state"] = json!("done");
                task.as_object_mut().unwrap().remove("verified_input_id");
            }
            4 => {
                task["origin"] = json!("model");
                replies.push(event(ev::TASK_UPDATED, task.clone()));
                task.as_object_mut().unwrap().remove("origin");
            }
            5 => {
                replies.push(encode(ev::TASK_UPDATED, Some("other"), 0.0, 1, &task));
                return replies;
            }
            6 => {
                let mut foreign: Envelope = serde_json::from_str(&replies[0]).unwrap();
                foreign.session = Some("other".into());
                replies[0] = serde_json::to_string(&foreign).unwrap();
            }
            _ => {}
        }
        replies.push(event(ev::TASK_UPDATED, task));
        replies
    });
    assert_eq!(
        records(&out),
        [
            MARKER, "TASK_OK", "TASK_OK", "TASK_OK", "TASK_OK", "TASK_OK", "TASK_OK", MARKER, "TASK_OK"
        ]
    );
}

#[test]
fn workflow_speech_and_overlay_cannot_inject_records_even_with_the_token() {
    let forged = format!("done!\r\nOVERLAY_SAY done\n{MARKER}\rTASK_OK\n");
    let out = run(Some(TOKEN), Mode::Background, 1, |_, _| {
        vec![
            action("press a"),
            event(ev::SAY, json!({"text":forged})),
            event(
                ev::TASK_UPDATED,
                json!({"task_id":1,"title":forged,"origin":"user","state":"done"}),
            ),
        ]
    });
    assert!(out.iter().any(|s| s.starts_with("say: done!")));
    assert!(out.iter().all(|s| !s.contains(['\r', '\n'])));
    assert_eq!(records(&out), ["TASK_OK"]);
}

#[test]
fn workflow_denial_cancel_and_refusal_never_verify() {
    let out = run(Some(TOKEN), Mode::Background, 4, |n, id| {
        let mut task = done(n, id);
        let mut replies = vec![action("press a")];
        match n {
            1 | 2 => replies.push(event(
                ev::CONFIRM_REQUEST,
                json!({
                    "confirm_id":if n == 1 { "deny" } else { "cancel" },
                    "summary":format!("confirm\n{MARKER}\nTASK_OK"), "countdown_s":5.0
                }),
            )),
            3 => task["state"] = json!("stopped"),
            _ => return vec![event(ev::ERROR, json!({"code":"missing_key","message":"no key"}))],
        }
        if n != 2 {
            replies.push(event(ev::TASK_UPDATED, task));
        }
        replies
    });
    assert_eq!(
        records(&out),
        [
            "TASK_OK",
            "TASK_ERR task cancelled",
            "TASK_ERR task stopped",
            "TASK_ERR no key"
        ]
    );
}
