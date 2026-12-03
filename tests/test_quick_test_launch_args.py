# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import json
import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from fsq_agent.adapters.cli import main
from fsq_agent.adapters.cli._windows_sandbox import SandboxCommandSpec, SandboxExecutionOutcome, _build_guest_cli_args, execute_in_windows_sandbox
from fsq_agent.adapters.control_plane import ControlPlaneServer, ControlPlaneServerOptions
from fsq_agent.agent_engine import ModelResult
from fsq_agent.ai_services import QuickTestIntent, QuickTestIntentAnalyzer
from fsq_agent.application import ApplicationError, ApplicationErrorCategory, ApplicationErrorCode, QuickTestPrepareRequest, execute_prepared_quick_test, prepare_quick_test
from fsq_agent.config import load_quick_test_workspace_settings, load_workspace_platform_settings, save_openai_provider
from fsq_agent.environments import PlatformRuntimeService
from fsq_agent.models import ApplicationCandidate, ApplicationInventoryResult, ApplicationLookupResult, DynamicAgentOutcome, PlatformRuntimeCheck, VerificationResult

TOKENS = ["--new-window", "", "--duplicate", "--duplicate", "two words", '"quoted"', "C:\\profile with spaces\\", "C:\\plain\\", "--key=a=b", " \t ", "line\nbreak", "\u2003"]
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
    assert QuickTestPrepareRequest(platform="windows", goal=GOAL).launch_args is None


@pytest.mark.parametrize("explicit", [False, True])
def test_exact_args_reach_both_validation_stages_seed_and_runtime_without_model_sidechannel(windows_ready, monkeypatch, explicit):
    root, executable, prompts = windows_ready
    observed = []
    monkeypatch.setattr(PlatformRuntimeService, "check_target_availability", lambda self, settings: (observed.append(list(settings.harness.windows.launch_args)) or True, "Ready.", ""))
    goal = f"Open {executable} and read its heading." if explicit else GOAL
    request = QuickTestPrepareRequest(platform="windows", goal=goal, user_config_root=root, launch_args=TOKENS)
    result = prepare_quick_test(request)
    assert observed == [TOKENS]
    assert result.settings.harness.windows.launch_args == TOKENS
    assert result.target.app_path == executable
    saved = load_workspace_platform_settings(result.root_path, "windows", root)
    assert saved.harness.windows.launch_args == TOKENS
    assert result.target.launch_args
    assert "launch_args" not in result.model_dump(mode="json")["target"]
    assert "--new-window" not in result.model_dump_json()
    assert len(prompts) == 1
    assert "launch_args" not in prompts[0]
    assert "--new-window" not in prompts[0]
    assert "profile with spaces" not in prompts[0]
    assert request.goal == goal


@pytest.mark.parametrize("value", ["--one two", ("one",), 1, {}, [1], [None], [b"bytes"], ["invalid\x00token"]])
def test_invalid_args_fail_before_any_side_effect(monkeypatch, tmp_path, value):
    monkeypatch.setattr("fsq_agent.application._quick_test.load_platform_settings", lambda *a, **k: pytest.fail("Invalid args reached prerequisites"))
    with pytest.raises(ValidationError):
        prepare_quick_test(windows_request(tmp_path, launch_args=value))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("platform", ["android", "ios", "web", "macos"])
@pytest.mark.parametrize("value", [[], ["arg"]])
def test_nonwindows_rejects_even_empty_list(platform, value):
    with pytest.raises(ValidationError):
        QuickTestPrepareRequest(platform=platform, goal=GOAL, launch_args=value)
    assert QuickTestPrepareRequest(platform=platform, goal=GOAL).launch_args is None
    assert QuickTestPrepareRequest(platform=platform, goal=GOAL, launch_args=None).launch_args is None


def test_validation_checks_the_detached_copy_not_a_changing_input(tmp_path):
    class ChangingList(list):
        def __iter__(self):
            yield from self[:]
            self.append("late\x00mutation")

    original = ChangingList(["first"])
    request = windows_request(tmp_path, launch_args=original)
    assert request.launch_args == ["first"]


def test_request_and_preparation_own_copies_and_never_inherit_saved_args(windows_ready, monkeypatch):
    root, _, prompts = windows_ready
    caller_args = ["caller"]
    request = windows_request(root, launch_args=caller_args)
    caller_args.append("late-caller-mutation")
    assert request.launch_args == ["caller"]

    def mutate_during_preparation():
        request.launch_args.append("late-request-mutation")

    original = PlatformRuntimeService.list_applications

    def inventory(*args, **kwargs):
        mutate_during_preparation()
        return original(*args, **kwargs)

    monkeypatch.setattr(PlatformRuntimeService, "list_applications", inventory)
    first = prepare_quick_test(request)
    assert first.settings.harness.windows.launch_args == ["caller"]
    before = first.settings.workspace.config_path.read_bytes()
    monkeypatch.setattr(PlatformRuntimeService, "list_applications", original)
    second = prepare_quick_test(windows_request(root))
    third = prepare_quick_test(windows_request(root, launch_args=[]))
    assert second.settings.harness.windows.launch_args == third.settings.harness.windows.launch_args == []
    first.settings.harness.windows.launch_args.append("private-first-run")
    assert second.settings.harness.windows.launch_args == []
    assert first.settings.workspace.config_path.read_bytes() == before
    assert len(prompts) == 3


@pytest.mark.parametrize("value", ["invalid\x00token", 1])
@pytest.mark.filterwarnings("error")
def test_mutated_invalid_request_rejected_before_prerequisites(monkeypatch, tmp_path, value):
    request = windows_request(tmp_path, launch_args=["valid"])
    request.launch_args.append(value)
    monkeypatch.setattr("fsq_agent.application._quick_test.load_platform_settings", lambda *a, **k: pytest.fail("Invalid mutated args reached prerequisites"))
    with pytest.raises(ValidationError):
        prepare_quick_test(request)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_requests_keep_independent_args_and_shared_bytes(windows_ready, existing):
    root, _, _ = windows_ready
    before = None
    if existing:
        seed = prepare_quick_test(windows_request(root, launch_args=["saved"]))
        before = seed.settings.workspace.config_path.read_bytes()
    barrier = threading.Barrier(2)

    def prepare(value):
        barrier.wait(timeout=5)
        return prepare_quick_test(windows_request(root, launch_args=[value, ""]))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(prepare, ["first", "second"]))
    assert first.settings.harness.windows.launch_args == ["first", ""]
    assert second.settings.harness.windows.launch_args == ["second", ""]
    config = first.settings.workspace.config_path
    if before is not None:
        assert config.read_bytes() == before
    else:
        saved = load_workspace_platform_settings(first.root_path, "windows", root)
        assert saved.harness.windows.launch_args in (["first", ""], ["second", ""])


def _prepare_windows_process(root, executable, label, gate, results):
    with pytest.MonkeyPatch.context() as patch:
        candidate = ApplicationCandidate(candidate_id="fixture", identity=str(executable), label="Fixture", app_path=executable, window_title_re="Fixture")
        patch.setattr(PlatformRuntimeService, "check", lambda self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="Ready."))
        patch.setattr(PlatformRuntimeService, "check_prerequisites", lambda *a, **k: ())
        patch.setattr(PlatformRuntimeService, "check_target_availability", lambda *a: (True, "Ready.", ""))
        patch.setattr(PlatformRuntimeService, "list_applications", lambda *a, **k: ApplicationInventoryResult(status="complete", candidates=(candidate,)))
        patch.setattr("fsq_agent.application.doctor.check_provider_readiness", lambda settings: SimpleNamespace(ready=True, message="Ready.", action=""))
        patch.setattr(
            "fsq_agent.application._quick_test.build_quick_test_intent_analyzer",
            lambda settings: SimpleNamespace(analyze=lambda **kwargs: QuickTestIntent(True, "sufficient", candidate_id="fixture")),
        )

        def persist(*args, **kwargs):
            gate.wait(timeout=15)
            return load_quick_test_workspace_settings(*args, **kwargs)

        patch.setattr("fsq_agent.application._quick_test.load_quick_test_workspace_settings", persist)
        patch.setattr("fsq_agent.core.HarnessFactory.create_harness", lambda *a, **k: pytest.fail("No GUI"))
        result = prepare_quick_test(windows_request(root, launch_args=[label, *TOKENS]))
        results.put((label, result.settings.harness.windows.launch_args, result.platform_revision))


@pytest.mark.parametrize("existing", [False, True])
def test_independent_processes_preserve_current_args_and_workspace_bytes(windows_ready, existing):
    root, executable, _ = windows_ready
    before = None
    if existing:
        seed = prepare_quick_test(windows_request(root, launch_args=["saved"]))
        before = seed.settings.workspace.config_path.read_bytes()
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(2)
    results = ctx.Queue()
    workers = [ctx.Process(target=_prepare_windows_process, args=(root, executable, label, gate, results)) for label in ("first", "second")]
    try:
        for worker in workers:
            worker.start()
        observed = {label: (args, revision) for label, args, revision in (results.get(timeout=30) for _ in workers)}
        for worker in workers:
            worker.join(timeout=5)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
            worker.close()
        results.close()
        results.join_thread()
    assert observed["first"][0] == ["first", *TOKENS]
    assert observed["second"][0] == ["second", *TOKENS]
    assert observed["first"][1] == observed["second"][1]
    config = root / "quick-test/.fsq/config/config.windows.yaml"
    if before is not None:
        assert config.read_bytes() == before
    else:
        saved = load_workspace_platform_settings(root / "quick-test", "windows", root)
        assert saved.harness.windows.launch_args in (["first", *TOKENS], ["second", *TOKENS])
    assert len(list((root / "quick-test/.fsq/config").glob("config.windows.yaml"))) == 1


def test_execute_prepared_copies_exact_args_and_keeps_provenance_allowlist(windows_ready, monkeypatch):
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
    assert "launch_args" not in result.model_dump(mode="json")["target"]
    assert "--new-window" not in result.model_dump_json()
    assert result.status == "success"


@pytest.mark.parametrize("sandbox", [False, True])
def test_cli_preserves_all_tokens_and_output_shape(monkeypatch, sandbox, tmp_path):
    seen = []

    async def run(request, **kwargs):
        seen.append(request.launch_args)
        return SimpleNamespace(status="success", model_dump=lambda **kw: {"status": "success"})

    def execute(spec, **kwargs):
        _, args = _build_guest_cli_args(spec, host_mount_root=tmp_path, guest_mount_root="C:\\guest")
        seen.append([arg.removeprefix("--launch-arg=") for arg in args if arg.startswith("--launch-arg=")])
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
    assert _build_guest_cli_args(spec, host_mount_root=tmp_path, guest_mount_root="C:\\guest") == (
        None,
        ["--output", "jsonl", "--non-interactive", "quick-test", "run", "--platform", "windows", "--goal", GOAL],
    )


@pytest.mark.parametrize("value", ["scalar", ("tuple",), [1], ["invalid\x00token"]])
def test_sandbox_runner_validates_request_before_host_resources(monkeypatch, tmp_path, value):
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: pytest.fail("Invalid args reached host resources"))
    spec = SandboxCommandSpec(kind="quick_test_run", current_directory=tmp_path, output_format="json", non_interactive=True, goal=GOAL, launch_args=value)
    with pytest.raises(ValidationError):
        execute_in_windows_sandbox(spec)


@pytest.mark.parametrize("value", [None, [], TOKENS])
def test_http_maps_optional_args_without_snapshot_sidechannel(monkeypatch, tmp_path, value):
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
    assert seen == [value]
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
