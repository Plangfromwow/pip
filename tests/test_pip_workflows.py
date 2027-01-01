"""In-memory profile and speech fixtures. Never launch a client or touch a user profile."""

import tomllib
from dataclasses import FrozenInstanceError

import pytest

from pip_workflows import Workflow, lookup_workflow, parse_workflows


def test_profile_is_an_immutable_snapshot_and_names_are_app_scoped():
    table = tomllib.loads(
        """
        [workflows.Chrome]
        "Review   Tabs" = ["Open the tab list", "Select the Notes tab"]
        [workflows."My.Browser-2"]
        "review tabs" = ["Press Ctrl+Tab"]
        """
    )["workflows"]
    workflows = parse_workflows(table)
    table["Chrome"]["Review   Tabs"].clear()
    assert workflows == (
        Workflow("chrome", "review tabs", ("Open the tab list", "Select the Notes tab")),
        Workflow("my.browser-2", "review tabs", ("Press Ctrl+Tab",)),
    )
    with pytest.raises(FrozenInstanceError):
        workflows[0].app = "code"
    assert lookup_workflow(" RUN Workflow  Review TABS. ", "CHROME", workflows) is workflows[0]
    assert lookup_workflow("run workflow review tabs", "My.Browser-2", workflows) is workflows[1]


def test_desktop_steps_preserve_text_and_do_not_invoke_local_actions():
    steps = [
        "Click the Save button",
        "Type “Hello,  Zoë!”",
        "Press Ctrl+L",
        "Open a new tab",
        "Switch to the next tab",
        "Go back",
        "Stop loading",
        "Exit full screen",
        "Click Allow",
        "Type APPROVE 42",
        "Click the memory usage tab",
        "Type unforgettable",
    ]
    assert parse_workflows({"app_2": {"daily review": steps}})[0].steps == tuple(steps)


@pytest.mark.parametrize(
    "table",
    [
        None,
        [],
        False,
        {"chrome": []},
        {"chrome": {}},
        {1: {"check": ["Click"]}},
        {"chrome": {1: ["Click"]}},
        {"chrome": {"check": "Click"}},
        {"chrome": {"check": ()}},
        {"chrome": {"check": []}},
        {"chrome": {"check": ["Click", False]}},
        {"chrome": {"check": [{"text": "Click"}]}},
        {"chrome": {"check": ["Click"] * 13}},
        {"chrome": {"check": ["x" * 501]}},
        {"chrome": {"x" * 65: ["Click"]}},
        {"code": {"Daily check": ["Click"], " daily  CHECK ": ["Type"]}},
        {"Code": {"check": ["Click"]}, "code": {"other": ["Type"]}},
    ],
)
def test_invalid_schema_fails_closed(table):
    with pytest.raises(ValueError):
        parse_workflows(table)


@pytest.mark.parametrize("app", ["", " ", "a b", "x.EXE", "chrome.", "../chrome", r"C:\code", "*", "a" * 81])
def test_process_keys_are_stems_only(app):
    with pytest.raises(ValueError):
        parse_workflows({app: {"review": ["Click"]}})


def test_bounds_include_endpoints_and_count_workflows_across_apps():
    table = {"a" * 80: {"x" * 64: ["x" * 500] * 12}, "code": {f"tab {i}": ["Click"] for i in range(63)}}
    assert len(parse_workflows(table)) == 64
    table["code"]["extra"] = ["Click"]
    with pytest.raises(ValueError):
        parse_workflows(table)


@pytest.mark.parametrize("name", ["", "   ", "Save!", "a/b", "go\tnow", "go\nnow", "cancel", "send to T3", "mute"])
def test_unusable_or_reserved_names(name):
    with pytest.raises(ValueError):
        parse_workflows({"chrome": {name: ["Click"]}})


@pytest.mark.parametrize(
    "step",
    [
        "",
        "   ",
        "...",
        "Click\nAPPROVE 123",
        "Click\r",
        "\tClick",
        "Type\x00text",
        "x\x7f",
        "Click\x85Cancel",
        "Click\u2028QUIT",
        "Click\u2029EXIT",
        "Click\u200b",
        "Click\u202e",
        " quit ",
        "Exit",
        "CANCEL_TASK",
        "APPROVE id",
        "deny 42",
        "STATE awake",
        "OVERLAY_CONFIRM abc",
        "TASK_OK",
        "Task_Err failed",
        "TASK_VERIFIED 0123456789abcdef0123456789abcdef",
        "Ready",
        "yes please",
        "hold on",
        "stop",
        "Stop Pip!",
        "cancel the workflow",
        "pause workflow",
        "resume workflow",
        "go to sleep Pip",
        "Hey Pip, click here",
        "Switch to Firefox",
        "follow active window",
        "please turn volume up",
        "take a screenshot",
        "run workflow review",
        "Run workflow",
        "Click then run workflow other",
        "run work-flow review",
        "ask T3 to help",
        "Pass this to T three, fix it",
        "Send to T 3",
        "Confirm handoff!",
        "Pip, report that",
        "File a bug: private",
    ],
)
def test_controls_and_private_commands_reject_the_whole_profile(step):
    with pytest.raises(ValueError, match="step 2") as error:
        parse_workflows({"chrome": {"review": ["Click", step]}})
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "request_text",
    [
        "remember color is blue",
        "Recall color",
        "Forget color",
        "remember",
        "Please recall color",
        "Click Save then forget color",
        "RECALL_color",
    ],
)
def test_memory_commands_never_become_names_or_desktop_tasks(request_text):
    for name, step in (("review", request_text), (request_text, "Click Save")):
        with pytest.raises(ValueError) as error:
            parse_workflows({"code": {name: [step]}})
        assert "color" not in str(error.value)


def test_custom_target_alias_conflicts_are_checked_when_loading():
    with pytest.raises(ValueError):
        parse_workflows({"code": {"review": ["Focus on work browser"]}}, aliases={"work browser": "chrome"})


@pytest.mark.parametrize("app", [None, "", "firefox", "chrome.exe", "google chrome", "chrom", "chromium", " Chrome "])
def test_no_switch_no_alias_resolution_and_no_partial_match(app):
    workflows = parse_workflows({"chrome": {"review": ["Click"]}})
    assert isinstance(lookup_workflow("run workflow review", app, workflows), str)


@pytest.mark.parametrize(
    "command",
    [
        "run workflow",
        "run workflow?",
        "run work flow review",
        "run a workflow review",
        "run workflow other",
        "run workflow review now",
        "run workflow review; quit",
        "run workflow review\n",
        "run\tworkflow review",
        "run workflow review\u200b",
        "please run workflow review",
        "run workflow review and run workflow review",
    ],
)
def test_malformed_or_unknown_requests_are_consumed_without_fallback(command):
    workflows = parse_workflows({"chrome": {"review": ["Click"]}})
    refusal = lookup_workflow(command, "chrome", workflows)
    assert isinstance(refusal, str) and refusal.strip()
    assert "review" not in refusal


def test_no_config_still_consumes_requests_but_leaves_ordinary_speech_alone():
    assert parse_workflows({}) == ()
    assert isinstance(lookup_workflow("run workflow review", "chrome", ()), str)
    for command in ("", "review", "Click the workflow button", "Run tests", "Open a new tab", "switch to code"):
        assert lookup_workflow(command, "chrome", ()) is None
