# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from fsq_agent.adapters.cli import main
from fsq_agent.adapters.cli._windows_sandbox import SandboxCommandSpec, SandboxExecutionOutcome, _build_guest_cli_args, _stage_guest_target_spec
from fsq_agent.adapters.control_plane import ControlPlaneServer, ControlPlaneServerOptions
from fsq_agent.agent_engine import ModelResult
from fsq_agent.ai_services import QuickTestIntentAnalyzer
from fsq_agent.application import ApplicationError, ApplicationErrorCategory, ApplicationErrorCode, QuickTestPrepareRequest, execute_prepared_quick_test, prepare_quick_test
from fsq_agent.config import save_openai_provider
from fsq_agent.environments import PlatformRuntimeService
from fsq_agent.models import ApplicationCandidate, ApplicationInventoryResult, ApplicationLookupResult, DynamicAgentOutcome, PlatformRuntimeCheck, VerificationResult

TOKENS = ["--new-window", "", "--duplicate", "--duplicate", "two words", '"quoted"', "C:\\profile with spaces\\", "C:\\plain\\", "--key=a=b", "\u2003"]
GOAL = "Open the fixture application and read its heading."


@pytest.fixture
def windows_ready(monkeypatch, tmp_path):
    root = tmp_path / "user"
    save_openai_provider(model="gpt-4.1", api_key="unit-test-placeholder", user_config_root=root)
    executable = tmp_path / "fixture.exe"
    executable.write_bytes(b"not executable; never launched")
    candidate = ApplicationCandidate(candidate_id="fixture", identity=str(executable), label="Fixture", app_path=executable, window_title_re="Fixture", source="windows_catalogue")
    monkeypatch.setattr(PlatformRuntimeService, "check", lambda self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="Ready."))
    monkeypatch.setattr(PlatformRuntimeService, "check_prerequisites", lambda *a, **k: ())
    monkeypatch.setattr(PlatformRuntimeService, "check_target_availability", lambda *a: (True, "Ready.", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.check_provider_readiness", lambda settings: SimpleNamespace(ready=True, message="Ready.", action=""))
    monkeypatch.setattr(PlatformRuntimeService, "list_applications", lambda *a, **k: ApplicationInventoryResult(status="complete", candidates=(candidate,)))
    monkeypatch.setattr(PlatformRuntimeService, "lookup_application", lambda *a, **k: ApplicationLookupResult(status="complete", candidates=(candidate,)))
    monkeypatch.setattr("fsq_agent.core.HarnessFactory.create_harness", lambda *a, **k: pytest.fail("No GUI"))
    prompts = []

    def analyzer(settings):
        class Session:
            def complete_sync(self, request):
                prompts.append(request.input)
                goal = json.loads(request.input.rsplit("\n", 1)[1])["goal"]
                payload = json.dumps(
                    {
                        "sufficient": True,
                        "reason": "sufficient",
                        "target_name": "Fixture",
                        "candidate_id": None if str(executable) in goal else "fixture",
                        "explicit_reference": str(executable) if str(executable) in goal else None,
                        "base_url": None,
                        "candidate_ids": [],
                        "explanation": None,
                    }
                )
                return ModelResult(text=payload, parsed_output=request.output.parse(payload))

            def close_sync(self):
                pass

        return QuickTestIntentAnalyzer(Session())

    monkeypatch.setattr("fsq_agent.application._quick_test.build_quick_test_intent_analyzer", analyzer)
    return root, executable, prompts


def windows_request(root, **kwargs):
    return QuickTestPrepareRequest(platform="windows", goal=GOAL, user_config_root=root, **kwargs)


@pytest.mark.parametrize("value", [None, []])
def test_windows_defaults_are_empty(windows_ready, value):
    root, _, _ = windows_ready
    result = prepare_quick_test(windows_request(root, launch_args=value))
    assert result.settings.harness.windows.launch_args == []
    assert result.target.launch_args == ""
    assert QuickTestPrepareRequest(platform="windows", goal=GOAL).launch_args == []
    assert QuickTestPrepareRequest(platform="windows", goal=GOAL, launch_args=None).launch_args == []


@pytest.mark.parametrize("explicit", [False, True])
def test_exact_args_reach_validation_and_runtime_without_model_sidechannel(windows_ready, monkeypatch, explicit):
    root, executable, prompts = windows_ready
    observed = []
    monkeypatch.setattr(PlatformRuntimeService, "check_target_availability", lambda self, settings: (observed.append(list(settings.harness.windows.launch_args)) or True, "Ready.", ""))
    goal = f"Open {executable} and read its heading." if explicit else GOAL
    request = QuickTestPrepareRequest(platform="windows", goal=goal, user_config_root=root, launch_args=TOKENS)
    result = prepare_quick_test(request)
    assert observed == [TOKENS]
    assert result.settings.harness.windows.launch_args == TOKENS
    assert result.target.app_path == executable
    assert result.target.launch_args
    assert len(prompts) == 1
    assert "launch_args" not in prompts[0]
    assert "--new-window" not in prompts[0]
    assert "profile with spaces" not in prompts[0]
    assert request.goal == goal


@pytest.mark.parametrize("value", ["--one two", 1, {}, [1], [None], [b"bytes"], ["invalid\x00token"], ["line\nbreak"], ["tab\there"]])
def test_invalid_args_fail_before_any_side_effect(monkeypatch, tmp_path, value):
    monkeypatch.setattr("fsq_agent.application._quick_test.load_platform_settings", lambda *a, **k: pytest.fail("Invalid args reached prerequisites"))
    with pytest.raises(ValidationError):
        prepare_quick_test(windows_request(tmp_path, launch_args=value))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("platform", ["android", "ios", "web", "macos"])
def test_nonwindows_rejects_nonempty_launch_args(platform):
    with pytest.raises(ValidationError):
        QuickTestPrepareRequest(platform=platform, goal=GOAL, launch_args=["arg"])
    assert QuickTestPrepareRequest(platform=platform, goal=GOAL).launch_args == []
    assert QuickTestPrepareRequest(platform=platform, goal=GOAL, launch_args=None).launch_args == []


def test_preparation_requests_keep_isolated_launch_args(windows_ready):
    root, _, _ = windows_ready
    first = prepare_quick_test(windows_request(root, launch_args=["first-only"]))
    second = prepare_quick_test(windows_request(root))
    first.settings.harness.windows.launch_args.append("private-mutation")
    assert second.settings.harness.windows.launch_args == []


def test_concurrent_requests_keep_independent_args(windows_ready):
    root, _, _ = windows_ready
    barrier = threading.Barrier(2)

    def prepare(value):
        barrier.wait(timeout=5)
        return prepare_quick_test(windows_request(root, launch_args=[value, ""]))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(prepare, ["first", "second"]))
    assert first.settings.harness.windows.launch_args == ["first", ""]
    assert second.settings.harness.windows.launch_args == ["second", ""]


def test_execute_prepared_copies_exact_args_and_keeps_provenance_clean(windows_ready, monkeypatch):
    root, _, _ = windows_ready
    prepared = prepare_quick_test(windows_request(root, launch_args=TOKENS))
    monkeypatch.setattr(
        "fsq_agent.application._quick_test_execution.diagnose_platform_settings", lambda settings: SimpleNamespace(commands=SimpleNamespace(case_create=SimpleNamespace(status="ready")))
    )
    seen = []
    events = []

    class Agent:
        async def run_in_context(self, task, context, event_sink=None, **kwargs):
            return DynamicAgentOutcome(task=task, steps=[], verification=VerificationResult(status="success", summary="Observed fixture."))

    def factory(settings):
        assert settings is not prepared.settings
        assert settings.harness.windows.launch_args == TOKENS
        seen.append(settings)
        return Agent()

    result = asyncio.run(execute_prepared_quick_test(prepared, GOAL, agent_factory=factory, event_sink=events.append))
    seen[0].harness.windows.launch_args.append("execution-only")
    assert prepared.settings.harness.windows.launch_args == TOKENS
    raw = json.loads((prepared.settings.output.runs_dir / result.run_id / "run.json").read_text(encoding="utf-8"))
    assert "launch_args" not in raw["provenance"]["configuration"]["quick_test_target"]
    assert "--new-window" not in json.dumps(raw["provenance"])
    assert "--new-window" not in json.dumps(events)
    assert result.status == "success"


@pytest.mark.parametrize("sandbox", [False, True])
def test_cli_preserves_all_tokens_and_output_shape(monkeypatch, sandbox, tmp_path):
    seen = []

    async def run(request, **kwargs):
        seen.append(request.launch_args)
        return SimpleNamespace(status="success", model_dump=lambda **kw: {"status": "success"})

    def execute(spec, **kwargs):
        _, args = _build_guest_cli_args(spec)
        assert "--spec" in args
        staging = tmp_path / "staging"
        staging.mkdir(exist_ok=True)
        _stage_guest_target_spec(spec, staging)
        guest_spec = json.loads((staging / "_guest_spec.json").read_text(encoding="utf-8"))
        seen.append(guest_spec["target"]["launch_args"])
        return SandboxExecutionOutcome(exit_code=0, terminal_record={"type": "result", "result": {"status": "success"}}, stderr_text="")

    monkeypatch.setattr("fsq_agent.adapters.cli._main.run_quick_test", run)
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", execute)
    args = ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", GOAL, *[f"--launch-arg={arg}" for arg in TOKENS]]
    if sandbox:
        args += ["--sandbox", "wsb"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert seen == [TOKENS]
    assert json.loads(result.output)["type"] == "result"
    assert "--new-window" not in result.output


def test_cli_launch_arg_and_spec_conflict_and_match(monkeypatch, tmp_path):
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps({"platform": "windows", "goal": GOAL, "target": {"launch_args": ["--a", "--b"]}}), encoding="utf-8")

    conflict = CliRunner().invoke(main, ["--output", "json", "quick-test", "run", "--spec", str(spec_file), "--launch-arg=--x"])
    assert conflict.exit_code == 2, conflict.output
    assert json.loads(conflict.output)["type"] == "error"

    seen = []

    async def run(request, **kwargs):
        seen.append(request.launch_args)
        return SimpleNamespace(status="success", model_dump=lambda **kw: {"status": "success"})

    monkeypatch.setattr("fsq_agent.adapters.cli._main.run_quick_test", run)
    matching = CliRunner().invoke(main, ["--output", "json", "quick-test", "run", "--spec", str(spec_file), "--launch-arg=--a", "--launch-arg=--b"])
    assert matching.exit_code == 0, matching.output
    assert seen == [["--a", "--b"]]


@pytest.mark.parametrize(("platform", "token"), [("windows", "invalid\x00token"), ("web", "invalid\x00token"), ("web", "--valid-token")])
@pytest.mark.parametrize("sandbox", [False, True])
def test_cli_rejects_invalid_args_on_host_without_echo(monkeypatch, platform, token, sandbox):
    monkeypatch.setattr("fsq_agent.adapters.cli._main.run_quick_test", lambda *a, **k: pytest.fail("Invalid direct run"))
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *a, **k: pytest.fail("Invalid host request started VM"))
    args = ["--output", "json", "quick-test", "run", "--platform", platform, "--goal", GOAL, f"--launch-arg={token}"]
    if sandbox:
        args += ["--sandbox", "wsb"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, result.output
    assert json.loads(result.output)["type"] == "error"
    assert "invalid\\u0000token" not in result.output


def test_guest_cli_omitted_option_is_unchanged(tmp_path):
    spec = SandboxCommandSpec(kind="quick_test_run", current_directory=tmp_path, output_format="json", non_interactive=True, goal=GOAL)
    assert _build_guest_cli_args(spec) == (
        [],
        ["--output", "jsonl", "--non-interactive", "quick-test", "run", "--goal", GOAL, "--platform", "windows"],
    )


@pytest.mark.parametrize(("value", "expected"), [(None, []), ([], []), (TOKENS, TOKENS)])
def test_http_maps_optional_args_without_snapshot_sidechannel(monkeypatch, tmp_path, value, expected):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path))
    seen = []
    completed = threading.Event()

    def prepare(request, **kwargs):
        seen.append(request.launch_args)
        completed.set()
        raise ApplicationError(code=ApplicationErrorCode.QUICK_TEST_INSUFFICIENT, category=ApplicationErrorCategory.REQUEST_VALIDATION, message="Controlled stop.")

    monkeypatch.setattr("fsq_agent.adapters.control_plane._quick_test.prepare_quick_test", prepare)
    status, accepted = server.handle_post("/api/control-plane/quick-test/runs", {"platform": "windows", "goal": GOAL, "launchArgs": value})
    assert status == 202
    assert completed.wait(3)
    assert seen == [expected]
    snapshot = server.state.snapshot(accepted["requestId"])
    assert "--new-window" not in json.dumps(snapshot)
    assert "launchArgs" not in json.dumps(snapshot)


@pytest.mark.parametrize("extra", [{"launchArgs": "scalar"}, {"launchArgs": [1]}, {"launchArgs": ["invalid\x00token"]}, {"launch_args": []}, {"other": []}, {"url": "https://example.test"}])
def test_http_invalid_fields_do_not_reserve_or_echo(tmp_path, extra):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path))
    status, body = server.handle_post("/api/control-plane/quick-test/runs", {"platform": "windows", "goal": GOAL, **extra})
    assert status == 400
    assert "invalid\\u0000token" not in json.dumps(body)
    assert not server.state.bootstrap()["busy"]


@pytest.mark.parametrize("platform", ["android", "ios", "web", "macos"])
def test_http_nonwindows_empty_args_rejected(tmp_path, platform):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path))
    assert server.handle_post("/api/control-plane/quick-test/runs", {"platform": platform, "goal": GOAL, "launchArgs": []})[0] == 400
    assert not server.state.bootstrap()["busy"]


def test_http_wsb_forwards_launch_args(monkeypatch, tmp_path):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path))
    seen: list[tuple[str, ...]] = []
    completed = threading.Event()

    def execute(spec, **kwargs):
        seen.append(spec.launch_args)
        completed.set()
        raise ApplicationError(code=ApplicationErrorCode.QUICK_TEST_INSUFFICIENT, category=ApplicationErrorCategory.REQUEST_VALIDATION, message="Controlled stop.")

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.execute_in_windows_sandbox", execute)
    status, _ = server.handle_post(
        "/api/control-plane/quick-test/runs",
        {"platform": "windows", "goal": GOAL, "sandbox": "wsb", "launchArgs": TOKENS},
    )
    assert status == 202
    assert completed.wait(3)
    assert seen == [tuple(TOKENS)]
