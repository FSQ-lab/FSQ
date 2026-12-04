# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import copy
from pathlib import Path

import pytest

from launch_context import chrome_launch_context, msedge_launch_context, normalize_launch_command
from native_rules import BlockedRule, NativeEnvironment
from waa_eval import DEFAULT_CASES_ROOT, CaseSuite, sha256
from wsb_driver import fsq_command

PROFILE = Path(r"C:\Users\WDAGUtilityAccount\waa-chrome-profile")
COOKIE_FLAG = "--disable-features=LockProfileCookieDatabase"


@pytest.mark.parametrize("variant", ["examples", "examples_noctxt"])
def test_all_17_original_launches_are_preserved_and_forwarded_without_socat(variant):
    cases = CaseSuite(DEFAULT_CASES_ROOT, variant).select(domains=["chrome"])
    assert len(cases) == 17
    for case in cases:
        before = case.path.read_bytes()
        config = case.load()
        original = copy.deepcopy(config)
        context = chrome_launch_context(config, profile_directory=PROFILE, case_sha256=sha256(case.path))
        command = config["config"][context["source_setup_index"]]["parameters"]["command"]
        assert context["original_command"] == command
        assert context["effective_setup_command"][1 : 1 + len(command[1:])] == command[1:]
        assert context["fsq_launch_args"] == normalize_launch_command(command, chrome_profile=PROFILE)[1:]
        cli = fsq_command("python", config["instruction"], launch_args=context["fsq_launch_args"])
        assert [token.removeprefix("--launch-arg=") for token in cli if token.startswith("--launch-arg=")] == context["fsq_launch_args"]
        assert "socat" not in context["fsq_launch_args"]
        assert "tcp-listen:9222,fork" not in context["fsq_launch_args"]
        assert (COOKIE_FLAG in context["fsq_launch_args"]) == (case.task_id == "7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3-wos")
        assert config == original and case.path.read_bytes() == before


def test_original_order_empty_tokens_quotes_and_duplicates_are_not_rewritten():
    command = ["google-chrome", "--flag=x", "", r'--path=C:\space dir\quoted"tail\\', "--flag=x"]
    effective = normalize_launch_command(command, chrome_profile=PROFILE)
    assert effective[1:5] == command[1:]
    cli = fsq_command("python", "Goal", launch_args=effective[1:])
    assert cli[-len(effective[1:]) :] == ["--launch-arg=" + token for token in effective[1:]]


@pytest.mark.parametrize("command", [[], ["chrome", 1], ["chrome", "bad\0token"]])
def test_invalid_command_tokens_are_explicit_errors(command):
    with pytest.raises(BlockedRule, match="invalid_launch_command"):
        normalize_launch_command(command, chrome_profile=PROFILE)


@pytest.mark.parametrize("command", [["chrome", "--user-data-dir"], ["chrome", "--user-data-dir=C:\\other-profile"]])
def test_conflicting_or_missing_profile_is_not_silently_overridden(command):
    with pytest.raises(BlockedRule):
        normalize_launch_command(command, chrome_profile=PROFILE)


def test_matching_original_profile_is_not_duplicated():
    command = ["google-chrome", "--user-data-dir", str(PROFILE)]
    effective = normalize_launch_command(command, chrome_profile=PROFILE)
    assert effective.count("--user-data-dir") == 1
    assert not any(token.startswith("--user-data-dir=") for token in effective)


@pytest.mark.parametrize("count", [0, 2])
def test_missing_or_multiple_target_launches_fail_instead_of_guessing(count):
    config = {"id": "test", "config": [{"type": "launch", "parameters": {"command": ["google-chrome"]}}] * count}
    with pytest.raises(BlockedRule, match="missing_or_ambiguous"):
        chrome_launch_context(config, profile_directory=PROFILE, case_sha256="expected")


def test_native_setup_uses_the_same_normalizer(tmp_path, monkeypatch):
    import native_rules

    profile = tmp_path / "waa-chrome-profile"
    profile.mkdir()
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    monkeypatch.setattr(native_rules.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(native_rules.shutil, "which", lambda _: "fixture")
    launches = []
    monkeypatch.setattr(native_rules.subprocess, "Popen", lambda command, **kwargs: launches.append(command))
    original = ["google-chrome", COOKIE_FLAG, "--remote-debugging-port=1337"]
    environment = NativeEnvironment(tmp_path / "cache")
    environment.setup([{"type": "launch", "parameters": {"command": original}}])
    assert launches == [normalize_launch_command(original, chrome_profile=profile)]


def test_no_explicit_launch_args_keeps_the_existing_command_shape():
    original = fsq_command("python", "Goal")
    assert original == fsq_command("python", "Goal", launch_args=[])
    assert "--launch-arg" not in original


def test_guest_passes_original_case_arguments_into_the_actual_quick_test_command(tmp_path, monkeypatch):
    import guest_runner as guest
    from goal_context import CHROME_GOAL_POLICY

    case = CaseSuite(DEFAULT_CASES_ROOT).select(ids=["7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3-wos"])[0]
    original = case.load()
    before = copy.deepcopy(original)
    source = tmp_path / case.path.name
    source.write_bytes(case.path.read_bytes())
    home = tmp_path / "home"
    profile = home / "waa-chrome-profile"
    profile.mkdir(parents=True)
    (home / "AppData" / "Local" / "Google" / "Chrome" / "User Data").mkdir(parents=True)
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    monkeypatch.setattr(guest, "EXCHANGE", tmp_path)
    monkeypatch.setattr(guest, "SCRATCH", tmp_path)
    monkeypatch.setattr(guest.Path, "home", lambda: home)
    monkeypatch.setattr(guest.Path, "samefile", lambda *args: True)
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: {"status": "ready"})
    monkeypatch.setattr(guest, "stage_guest_configuration", lambda *args: None)
    monkeypatch.setattr(guest, "build_goal_context", lambda *args, **kwargs: {"policy": CHROME_GOAL_POLICY, "profile_directory": str(profile), "submitted_goal": "Unchanged goal"})
    monkeypatch.setattr(guest.time, "sleep", lambda _: None)
    events = []

    class Environment:
        def __init__(self, *args, **kwargs):
            pass

        def setup(self, config):
            events.append(("setup", config))

        def close(self):
            events.append(("close_environment", None))

    class Process:
        returncode = 0

        def wait(self, **kwargs):
            return 0

    def launch(command, **kwargs):
        events.append(("fsq_command", command))
        kwargs["stdout"].write("{}")
        return Process()

    monkeypatch.setattr(guest, "NativeEnvironment", Environment)
    monkeypatch.setattr(guest.subprocess, "Popen", launch)
    monkeypatch.setattr(guest, "project_cli", lambda _: {"run_id": "fixture"})
    monkeypatch.setattr(guest, "export_run_evidence", lambda *args: {"status": "not_available", "files": []})
    monkeypatch.setattr(guest, "evaluate", lambda *args: {"status": "scored", "score": 1})
    result = guest.run_case({"case_relative": source.name, "case_sha256": sha256(source), "reference_seed_sha256": None, "has_assets": False, "allow_case_downloads": False, "fsq_timeout": 10})
    assert result["status"] == "scored"
    assert events[0] == ("setup", original["config"])
    expected = normalize_launch_command(original["config"][0]["parameters"]["command"], chrome_profile=profile)[1:]
    command = next(value for event, value in events if event == "fsq_command")
    assert command == fsq_command(guest.PYTHON, "Unchanged goal", launch_args=expected)
    assert result["launch_context"]["fsq_launch_args"] == expected
    assert "--launch-arg=" + COOKIE_FLAG in command
    assert original == before


@pytest.mark.parametrize("variant", ["examples", "examples_noctxt"])
def test_msedge_launch_context_covers_all_13_cases_without_socat(variant):
    cases = CaseSuite(DEFAULT_CASES_ROOT, variant).select(domains=["msedge"])
    assert len(cases) == 13
    by_id = {case.task_id: case for case in cases}

    ctx_2048 = msedge_launch_context(by_id["bd3e9ea0-a58a-45b3-97be-b418a7e2c0fd-WOS"].load(), case_sha256="sha")
    assert ctx_2048 is not None
    assert ctx_2048["fsq_launch_args"] == ["https://www.mathsisfun.com/games/2048.html"]

    ctx_transformer = msedge_launch_context(by_id["049d3788-c979-4ea6-934d-3a35c4630faf-WOS"].load(), case_sha256="sha")
    assert ctx_transformer is not None
    assert ctx_transformer["fsq_launch_args"] == [
        "--remote-debugging-port=1337",
        "https://jalammar.github.io/illustrated-transformer/",
    ]

    ctx_amazon = msedge_launch_context(by_id["4d34ff3b-5cc8-44b2-a272-fb07927e996e-WOS"].load(), case_sha256="sha")
    assert ctx_amazon is not None
    assert ctx_amazon["fsq_launch_args"] == [
        "--remote-debugging-port=1337",
        "--disable-features=LockProfileCookieDatabase",
        "https://www.amazon.com",
    ]

    assert msedge_launch_context(by_id["b27399ae-e91a-4055-9406-472372e0f5c7-wos"].load(), case_sha256="sha") is None

    for case in cases:
        ctx = msedge_launch_context(case.load(), case_sha256="sha")
        if ctx is not None:
            assert "socat" not in ctx["fsq_launch_args"]
            assert "tcp-listen:9222,fork" not in ctx["fsq_launch_args"]
