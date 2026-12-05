# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import copy
from pathlib import Path

import pytest

from goal_context import build_goal_context
from launch_context import (
    chrome_launch_context,
    filter_chrome_setup_steps,
    filter_msedge_setup_steps,
    filter_setup_steps,
    generic_launch_handoff,
    msedge_launch_context,
    normalize_launch_command,
)
from native_rules import BlockedRule, NativeEnvironment
from waa_eval import DEFAULT_CASES_ROOT, CaseSuite, sha256
from wsb_driver import fsq_command

PROFILE = Path(r"C:\Users\WDAGUtilityAccount\waa-chrome-profile")
COOKIE_FLAG = "--disable-features=LockProfileCookieDatabase"


@pytest.mark.parametrize("variant", ["examples", "examples_noctxt"])
def test_all_17_original_launches_are_preserved_and_forwarded_without_socat(variant):
    cases = CaseSuite(DEFAULT_CASES_ROOT, variant).select(domains=["chrome"])
    assert len(cases) == 17
    deferred_ids = set()
    kept_ids = set()
    for case in cases:
        before = case.path.read_bytes()
        config = case.load()
        original = copy.deepcopy(config)
        context = chrome_launch_context(config, profile_directory=PROFILE, case_sha256=sha256(case.path))
        command = config["config"][context["source_setup_index"]]["parameters"]["command"]
        base_args = normalize_launch_command(command, chrome_profile=PROFILE)[1:]
        assert context["original_command"] == command
        assert context["effective_setup_command"][1 : 1 + len(command[1:])] == command[1:]
        assert context["fsq_launch_args"][: len(base_args)] == base_args
        trailing = context["fsq_launch_args"][len(base_args) :]
        cli = fsq_command("python", config["instruction"], launch_args=context["fsq_launch_args"])
        assert [token.removeprefix("--launch-arg=") for token in cli if token.startswith("--launch-arg=")] == context["fsq_launch_args"]
        assert "socat" not in context["fsq_launch_args"]
        assert "tcp-listen:9222,fork" not in context["fsq_launch_args"]
        assert (COOKIE_FLAG in context["fsq_launch_args"]) == (case.task_id == "7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3-wos")
        filtered = filter_chrome_setup_steps(config.get("config", []), config=config)
        if context["setup_launch_deferred"]:
            deferred_ids.add(case.task_id)
            assert trailing[-len(context["launch_urls"]) :] == context["launch_urls"] if context["launch_urls"] else trailing in ([], ["--start-maximized"])
            assert "--no-startup-window" not in trailing
            assert all(step.get("type") != "launch" or step["parameters"]["command"][0] == "socat" for step in filtered)
            assert all(step.get("type") != "chrome_open_tabs" for step in filtered)
        else:
            kept_ids.add(case.task_id)
            assert trailing == ["--no-startup-window"]
            assert filtered == config.get("config", [])
        assert config == original and case.path.read_bytes() == before
    assert len(deferred_ids) == 11
    assert kept_ids == {
        "06fe7178-4491-4589-810f-2e2bc9502122-wos",
        "121ba48f-9e17-48ce-9bc6-a4fb17a7ebba-wos",
        "82bc8d6a-36eb-4d2d-8801-ef714fb1e55a-wos",
        "a96b564e-dbe9-42c3-9ccf-b4498073438a-wos",
        "b070486d-e161-459b-aa2b-ef442d973b92-wos",
        "e1e75309-3ddb-4d09-92ec-de869c928143-wos",
    }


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
    result = guest.run_case(
        {"domain": "chrome", "case_relative": source.name, "case_sha256": sha256(source), "reference_seed_sha256": None, "has_assets": False, "allow_case_downloads": False, "fsq_timeout": 10}
    )
    assert result["status"] == "scored"
    assert events[0] == ("setup", filter_setup_steps("chrome", original["config"]))
    assert [step["parameters"]["command"][0] for step in events[0][1]] == ["socat"]
    expected = normalize_launch_command(original["config"][0]["parameters"]["command"], chrome_profile=profile)[1:] + [
        "https://www.amazon.com",
        "https://www.amazon.com/s?k=huggingface+transformers+book",
    ]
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
    assert ctx_2048["launch_urls"] == ["https://www.mathsisfun.com/games/2048.html"]

    ctx_transformer = msedge_launch_context(by_id["049d3788-c979-4ea6-934d-3a35c4630faf-WOS"].load(), case_sha256="sha")
    assert ctx_transformer is not None
    assert ctx_transformer["fsq_launch_args"] == [
        "--remote-debugging-port=1337",
        "https://jalammar.github.io/illustrated-transformer/",
    ]
    assert ctx_transformer["launch_urls"] == ["https://jalammar.github.io/illustrated-transformer/"]

    ctx_amazon = msedge_launch_context(by_id["4d34ff3b-5cc8-44b2-a272-fb07927e996e-WOS"].load(), case_sha256="sha")
    assert ctx_amazon is not None
    assert ctx_amazon["fsq_launch_args"] == [
        "--remote-debugging-port=1337",
        "--disable-features=LockProfileCookieDatabase",
        "https://www.amazon.com",
    ]
    assert ctx_amazon["launch_urls"] == ["https://www.amazon.com"]

    ctx_pwa = msedge_launch_context(by_id["b27399ae-e91a-4055-9406-472372e0f5c7-wos"].load(), case_sha256="sha")
    assert ctx_pwa is not None
    assert ctx_pwa["fsq_launch_args"] == []
    assert ctx_pwa["launch_urls"] == []

    for case in cases:
        cfg = case.load()
        ctx = msedge_launch_context(cfg, case_sha256="sha")
        assert ctx is not None
        assert "socat" not in ctx["fsq_launch_args"]
        assert "tcp-listen:9222,fork" not in ctx["fsq_launch_args"]
        filtered = filter_msedge_setup_steps(cfg.get("config", []))
        assert all(step.get("type") != "launch" or step["parameters"]["command"][0] == "socat" for step in filtered)

    history_cfg = by_id["1376d5e7-deb7-471a-9ecc-c5d4e155b0c8-wos"].load()
    assert [s["type"] for s in filter_msedge_setup_steps(history_cfg["config"])] == ["update_browse_history_edge"]

    goal = build_goal_context(by_id["bd3e9ea0-a58a-45b3-97be-b418a7e2c0fd-WOS"].load(), launch_urls=ctx_2048["launch_urls"])
    assert "https://www.mathsisfun.com/games/2048.html" in goal["submitted_goal"]
    assert goal["policy"] == "related_apps_and_launch_url_prefix/v1"


def test_generic_launch_handoff_covers_non_browser_waa_domains():
    suite = CaseSuite(DEFAULT_CASES_ROOT, "examples")
    expected_deferred = {
        "libreoffice_writer": 19,
        "vs_code": 24,
        "file_explorer": 10,
        "windows_calc": 3,
        "microsoft_paint": 2,
        "vlc": 3,
        "clock": 0,
        "settings": 0,
    }
    for domain, expected_count in expected_deferred.items():
        cases = suite.select(domains=[domain])
        deferred = 0
        for case in cases:
            cfg = case.load()
            ctx, filtered = generic_launch_handoff(cfg, case_sha256="sha")
            if ctx is not None:
                deferred += 1
                assert ctx["setup_launch_deferred"] is True
                assert all(step.get("type") not in {"launch", "open"} for step in filtered)
            else:
                assert filtered == list(cfg.get("config", []))
        assert deferred == expected_count, f"{domain}: expected {expected_count} deferred, got {deferred}"

    # Spot-check extracted args for representative non-browser cases.
    vscode_file_case = next(c for c in suite.select(domains=["vs_code"]) if c.task_id.startswith("0ed39f63"))
    ctx, filtered = generic_launch_handoff(vscode_file_case.load(), case_sha256="sha")
    assert ctx is not None
    assert ctx["fsq_launch_args"] == [r"C:\Users\Docker\Downloads\vscode_replace_text.txt"]
    assert [s["type"] for s in filtered] == ["download"]

    paint_case = suite.select(domains=["microsoft_paint"])[0]
    ctx, filtered = generic_launch_handoff(paint_case.load(), case_sha256="sha")
    assert ctx is not None
    assert ctx["fsq_launch_args"] == []
    assert filtered == []

    calc_case = suite.select(domains=["windows_calc"])[0]
    ctx, filtered = generic_launch_handoff(calc_case.load(), case_sha256="sha")
    assert ctx is not None
    assert ctx["fsq_launch_args"] == []
    assert filtered == []
