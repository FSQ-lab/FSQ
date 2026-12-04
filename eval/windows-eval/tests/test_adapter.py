# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import ast
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib import request

import pytest

from native_rules import BlockedRule, NativeEnvironment, case_coverage, evaluate, metric
from waa_eval import DEFAULT_CASES_ROOT, CaseSuite, resolve_case_paths
from wsb_driver import SandboxSession, contained_output, fsq_command


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(request, "urlopen", mock.Mock(side_effect=AssertionError("Network forbidden in tests")))


@pytest.fixture
def suite():
    return CaseSuite(DEFAULT_CASES_ROOT)


def case(func="exact_match", **changes):
    result = {
        "id": "test",
        "instruction": 'Unchanged 中文 "instruction"\n',
        "config": [],
        "evaluator": {"func": func, "result": {"type": "rule", "rules": 1}, "expected": {"type": "rule", "rules": {"expected": 1}}},
    }
    result["evaluator"].update(changes)
    return result


def test_complete_original_manifest_and_stage_coverage(suite):
    manifest = json.loads((suite.examples / "test_all.json").read_bytes())
    assert [(c.domain, c.task_id) for c in suite.cases] == [(d, i) for d, ids in manifest.items() for i in ids]
    inventory = suite.inventory()
    assert inventory["case_count"] == 154
    assert inventory["coverage_summary"]["fully_supported"] + inventory["coverage_summary"]["blocked"] == 154
    for original, recorded in zip(suite.cases, inventory["cases"], strict=True):
        assert original.load() == json.loads(original.path.read_bytes())
        assert set(recorded["coverage"]["rules"]) == {"setup", "result", "expected", "metric"}
        assert recorded["coverage"]["fully_supported"] == (not recorded["coverage"]["gaps"])
    assert all(case_coverage(c.load())["fully_supported"] for c in suite.select(smoke=True))


def test_bundled_cases_suite_requires_no_external_waa_repo():
    suite = CaseSuite()
    assert suite.cases_dir == DEFAULT_CASES_ROOT.resolve()
    examples, assets = resolve_case_paths()
    assert examples == suite.examples
    assert assets is not None and (assets / "history_empty.sqlite").is_file()
    inventory = suite.inventory()
    assert inventory["case_count"] == 154
    assert any(key.endswith("history_empty.sqlite") for key in inventory["reference_sources"])
    assert any(key.endswith("test_all.json") for key in inventory["reference_sources"])


@pytest.mark.parametrize(
    "options,actual,expected,score",
    [
        ({}, "a\n", "a", 0),
        ({}, "a\r\n", "a\n", 1),
        ({"ignore_blanks": True}, " a\t b\n", "a b", 1),
        ({"ignore_case": True}, "ABC", "abc", 1),
        ({"ignore_case": True}, "Ä", "ä", 1),
        ({"ignore_case": True}, "Straße", "STRASSE", 0),
        ({}, "a  b", "a b", 0),
    ],
)
def test_rewritten_text_semantics(tmp_path, options, actual, expected, score):
    a, b = tmp_path / "actual.txt", tmp_path / "expected.txt"
    a.write_bytes(actual.encode())
    b.write_bytes(expected.encode())
    assert metric("compare_text_file", str(a), str(b), options) == score


def test_missing_actual_true_zero_missing_gold_error(tmp_path):
    assert metric("compare_text_file", None, "not-used", {}) == 0
    a = tmp_path / "actual"
    a.write_text("text")
    with pytest.raises(FileNotFoundError):
        metric("compare_text_file", str(a), str(tmp_path / "missing-gold"), {})


def test_json_rules(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"editor.fontSize": 14, "extra": true}')
    assert metric("check_json_settings", str(path), {"expected": {"editor.fontSize": 14}}, {}) == 1
    assert metric("check_json_settings", str(path), {"expected": {"editor.fontSize": 15}}, {}) == 0
    path.write_text('// first line allowed\n[{"key":"ctrl+j","command":"focus"}]')
    assert metric("check_json_keybindings", str(path), {"expected": {"key": "ctrl+j", "command": "focus"}}, {}) == 1
    path.write_text("invalid json")
    assert metric("check_json_keybindings", str(path), {"expected": {}}, {}) == 0
    with pytest.raises(json.JSONDecodeError):
        metric("check_json_settings", str(path), {"expected": {}}, {})


def test_exact_and_extension_metrics():
    assert metric("exact_match", "true", {"expected": True}, {}) == 0
    assert metric("exact_match", True, {"expected": 1}, {}) == 1
    assert metric("is_extension_installed", "abc extension", {"type": "contain", "expected": "extension"}, {}) == 1
    assert metric("is_extension_installed", "abc", {"type": "not_contain", "expected": "extension"}, {}) == 1
    with pytest.raises(BlockedRule):
        metric("unknown_metric", None, None, {})


@pytest.mark.parametrize("conj,values,score", [("and", [0.5, 1], 0.75), ("or", [0.5, 1], 1), ("and", [0, 1], 0), ("or", [0.25, 0.5], 0.5)])
def test_composition_options_and_postconfig(tmp_path, monkeypatch, conj, values, score):
    import native_rules

    config = case(
        ["exact_match"] * 2,
        conj=conj,
        result=[{"type": "rule", "rules": 1}] * 2,
        expected=[{"type": "rule", "rules": {"expected": 1}}] * 2,
        options=[{}, None],
        postconfig=[{"type": "sleep", "parameters": {"seconds": 0}}],
    )
    original = copy.deepcopy(config)
    env = NativeEnvironment(tmp_path)
    env.setup = mock.Mock()
    calls = []

    def check(name, actual, expected, options):
        calls.append((name, actual, expected, options))
        return values[len(calls) - 1]

    monkeypatch.setattr(native_rules, "metric", check)
    assert evaluate(config["evaluator"], env)["score"] == score
    env.setup.assert_called_once_with(config["evaluator"]["postconfig"])
    assert config == original
    assert calls[0][-1] == {}


def test_zero_vs_error_vs_unimplemented(tmp_path):
    env = NativeEnvironment(tmp_path)
    env.setup = mock.Mock()
    config = case()
    assert evaluate(config["evaluator"], env)["score"] == 1
    config["evaluator"]["expected"]["rules"]["expected"] = 2
    assert evaluate(config["evaluator"], env)["score"] == 0
    env.get = mock.Mock(side_effect=PermissionError("private value"))
    result = evaluate(config["evaluator"], env)
    assert result["status"] == "scoring_error" and result["score"] is None
    assert "private" not in json.dumps(result)
    unsupported = case("unknown_metric")
    assert not case_coverage(unsupported)["fully_supported"]
    assert evaluate(unsupported["evaluator"], env)["status"] == "blocked_rule"


@pytest.mark.parametrize("history,score", [([], 0), (["DONE"], 0), (["FAIL"], 1)])
def test_infeasible_reference_rule_explicit_actions_only(tmp_path, history, score):
    env = NativeEnvironment(tmp_path)
    env.setup = mock.Mock()
    env.action_history = history
    assert evaluate({"func": "infeasible"}, env)["score"] == score
    env.action_history = None
    assert evaluate({"func": "infeasible"}, env)["status"] == "blocked_rule"


def test_local_file_getters_and_cache_containment(tmp_path):
    env = NativeEnvironment(tmp_path / "cache", home=tmp_path / "home")
    source = tmp_path / "file.txt"
    source.write_bytes(b"contents")
    config = {"type": "vm_file", "path": str(source), "dest": "copy.txt"}
    assert Path(env.get(config)).read_bytes() == b"contents"
    assert env.get({"type": "vm_file_exists_in_vm_folder", "folder_name": str(tmp_path), "file_name": "file.txt"}) == 1
    source.write_bytes(b"")
    assert env.get({"type": "vm_file_exists_in_vm_folder", "folder_name": str(tmp_path), "file_name": "file.txt"}) == 0
    assert env.get({"type": "vm_file", "path": str(tmp_path / "absent"), "dest": "absent"}) is None
    with pytest.raises(ValueError):
        env.get({**config, "dest": "../escape"})


def test_vm_file_multi_gives_and_expected_cache(tmp_path):
    env = NativeEnvironment(tmp_path / "cache", assets=tmp_path / "assets")
    paths = [tmp_path / "a", tmp_path / "b"]
    for path in paths:
        path.write_bytes(path.name.encode())
    result = env.get({"type": "vm_file", "multi": True, "path": [str(p) for p in paths], "dest": ["a", "b"], "gives": [1]})
    assert Path(result).read_bytes() == b"b"
    from native_rules import asset_key

    url = "https://example.invalid/gold.txt"
    env.assets.mkdir()
    (env.assets / asset_key(url)).write_bytes(b"gold")
    assert Path(env.get({"type": "cloud_file", "path": url, "dest": "gold.txt"})).read_bytes() == b"gold"
    with pytest.raises(BlockedRule):
        env.get({"type": "cloud_file", "path": "https://example.invalid/missing", "dest": "missing"})


def test_native_setup_order_until_and_immutable_config(tmp_path, monkeypatch):
    import native_rules

    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    monkeypatch.setattr(native_rules.time, "sleep", lambda seconds: None)
    env = NativeEnvironment(tmp_path / "cache")
    env.command = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout="done", stderr=""))
    env.activate = mock.Mock()
    config = [
        {"type": "create_folder", "parameters": {"path": str(tmp_path / "folder")}},
        {"type": "execute", "parameters": {"command": ["python", "-c", "pass"], "stdout": "stdout.txt", "until": {"returncode": 1, "stdout": "done"}}},
        {"type": "activate_window", "parameters": {"window_name": "draft.txt - Notepad", "strict": False}},
    ]
    before = copy.deepcopy(config)
    env.setup(config)
    assert (tmp_path / "folder").is_dir()
    assert (env.cache / "stdout.txt").read_text() == "done"
    env.command.assert_called_once_with(["python", "-c", "pass"], False)
    env.activate.assert_called_once_with(window_name="draft.txt - Notepad", strict=False)
    assert config == before


def test_blocked_rules_no_partial_zero_or_guest_launch(tmp_path):
    from run import execute_case

    config = case(["exact_match"] * 2, result=[{"type": "rule", "rules": 0}, {"type": "unknown_getter"}], expected=[{"type": "rule", "rules": {"expected": 1}}] * 2)
    env = NativeEnvironment(tmp_path / "cache")
    env.setup = mock.Mock()
    assert evaluate(config["evaluator"], env)["status"] == "blocked_rule"
    env.setup.assert_not_called()
    original = mock.Mock()
    original.load.return_value = case("unknown_metric")
    result = execute_case(SimpleNamespace(diagnose_applications=False), original, {}, tmp_path)
    assert result["status"] == "blocked_rule" and result["cleanup"] == "no_sandbox_started"


def test_command_negative_result_vs_missing_dependency(tmp_path, monkeypatch):
    import native_rules

    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    completed = SimpleNamespace(returncode=1, stdout="", stderr="")
    run = mock.Mock(return_value=completed)
    monkeypatch.setattr(native_rules.subprocess, "run", run)
    env = NativeEnvironment(tmp_path / "cache")
    assert env.get({"type": "vm_command_line", "command": ["cmd", "/c", "findstr", "absent"]}) == ""
    completed.stderr = "ModuleNotFoundError: No module named 'optional_library'"
    with pytest.raises(BlockedRule, match="case_python_dependency_unavailable") as failure:
        env.command(["python", "-c", "import optional_library"])
    assert failure.value.category == "environment"


def test_original_postconfig_python_dependencies_are_in_inventory(suite):
    original = suite.select(ids=["a7d4b6c5-569b-452e-9e1d-ffdb3d431d15-WOS"])[0]
    assert "pyautogui" in case_coverage(original.load())["optional_libraries"]


def test_chrome_profile_compatibility_does_not_mutate_case(tmp_path, monkeypatch):
    import native_rules

    profile = tmp_path / "waa-chrome-profile"
    profile.mkdir()
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    monkeypatch.setattr(native_rules.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(native_rules.shutil, "which", lambda _: "chrome.exe")
    launch = mock.Mock()
    monkeypatch.setattr(native_rules.subprocess, "Popen", launch)
    config = [{"type": "launch", "parameters": {"command": ["google-chrome", "--remote-debugging-port=1337"]}}]
    original = copy.deepcopy(config)
    NativeEnvironment(tmp_path / "cache").setup(config)
    assert config == original
    assert "--user-data-dir=" + str(profile) in launch.call_args.args[0]
    assert "--remote-debugging-port=1337" in launch.call_args.args[0]


def test_no_upstream_import_or_source_execution():
    root = Path(__file__).resolve().parents[1]
    for name in ("native_rules.py", "waa_eval.py", "guest_runner.py", "run.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(alias.name.startswith("desktop_env") for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("desktop_env")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"exec", "eval", "compile"}
            if isinstance(node, ast.Import):
                assert not any(alias.name in {"runpy", "importlib"} for alias in node.names)


def test_guest_guard_and_public_cli(monkeypatch):
    from native_rules import require_guest

    monkeypatch.setattr("native_rules.getpass.getuser", lambda: "host-user")
    with pytest.raises(RuntimeError):
        require_guest()
    goal = 'Exact "instruction"\n中文'
    command = fsq_command("python.exe", goal)
    assert command[-1] == goal and "--sandbox" not in command


def test_path_escape_and_owned_cleanup(tmp_path, monkeypatch):
    import wsb_driver

    with pytest.raises(ValueError):
        contained_output(tmp_path, tmp_path.parent / "outside")
    monkeypatch.setattr(wsb_driver, "EVAL_ROOT", tmp_path.parent)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "list":
            return SimpleNamespace(stdout='{"WindowsSandboxEnvironments": []}')
        if args[0] == "start":
            return SimpleNamespace(stdout=json.dumps({"Id": args[2]}))
        if args[0] == "share":
            raise RuntimeError("share failed")
        return SimpleNamespace(stdout="{}")

    with pytest.raises(RuntimeError), SandboxSession(run=run) as session:
        session.share(tmp_path, r"C:\waa_exchange", writable=True)
    assert calls[-1] == ["stop", "--id", calls[1][2], "--raw"]


def test_conflicting_sandbox_never_start():
    run = mock.Mock(return_value=SimpleNamespace(stdout='{"WindowsSandboxEnvironments": [{"Id": "other"}]}'))
    with pytest.raises(RuntimeError), SandboxSession(run=run):
        pass
    assert run.call_count == 1
