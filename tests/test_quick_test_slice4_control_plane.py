# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
import yaml

if TYPE_CHECKING:
    from pathlib import Path

from fsq_agent.adapters.control_plane._quick_test import QUICK_TEST_CASE_MAX_BYTES, QUICK_TEST_CASES_LIMIT
from fsq_agent.ai_services import QuickTestCaseNameSuggestion
from fsq_agent.application import QuickTestReplayResult
from fsq_agent.control_plane import ControlPlaneServer, ControlPlaneServerOptions

PREFIX = "/api/control-plane"


def _write_valid_case(path: Path, *, platform: str = "windows", name: str = "edge-dark-mode", app_id: str | None = "edge-canary") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    app_line = f"appId: {app_id}\n" if app_id else ""
    path.write_text(
        f"schemaVersion: fsq.ai-test/v1\nname: {name}\nplatform: {platform}\n{app_line}---\n- waitMs:\n    duration_ms: 1\n",
        encoding="utf-8",
    )


def _seed_completed_quick_test(
    server: ControlPlaneServer,
    tmp_path: Path,
    *,
    platform: str = "windows",
    status: str = "success",
    goal: str = "Open Edge Canary settings and switch to dark mode",
    app: str | None = "edge-canary",
    sandbox: str | None = None,
    write_recording: bool = True,
    recording_draft: bool = False,
) -> tuple[str, str]:
    source: dict[str, object] = {"goal": goal}
    if app is not None:
        source["app"] = app
    if sandbox is not None:
        source["sandbox"] = sandbox
    request_id = server.state.reserve(
        workspace_name="quick-test",
        platform=platform,
        target_id=None,
        mode="explore",
        source=source,
        workflow="quick-test",
    )
    run_id = f"qt-{platform}-20261201-abcdef"
    run_dir = tmp_path / "runs" / platform / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if write_recording:
        _write_valid_case(run_dir / "recorded.fsq.yaml", platform=platform, name="recorded-case", app_id="edge-canary" if platform == "windows" else None)
    server.state.bind_run(request_id, run_id, run_dir)
    server.state.finish(
        request_id,
        status=status,
        summary="Completed Quick Test.",
        result={"status": status, "durationMs": 24300, "recordingDraft": recording_draft},
        report_available=True,
    )
    return request_id, run_id


def _wait_terminal(server: ControlPlaneServer, request_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = server.state.snapshot(request_id)
        if snap["terminal"]:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"Task {request_id} did not reach terminal state")


def test_quick_test_runs_accepts_app_and_windows_sandbox(monkeypatch, tmp_path):
    captured: list[object] = []

    def fake_prepare(server, request_id, request, sandbox=None):
        captured.append((request, sandbox))
        server.state.finish(request_id, status="success", summary="Done.", result={"status": "success", "durationMs": 1200})

    monkeypatch.setattr("fsq_agent.adapters.control_plane._quick_test._prepare", fake_prepare)
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=tmp_path / "proj"))
    status, payload = server.handle_post(
        f"{PREFIX}/quick-test/runs",
        {"platform": "windows", "goal": "Open Edge Canary settings", "app": "edge-canary", "sandbox": "wsb"},
    )
    assert status == 202
    snap = _wait_terminal(server, payload["requestId"])
    assert snap["status"] == "success"
    assert snap["source"]["app"] == "edge-canary"
    assert snap["source"]["sandbox"] == "wsb"
    assert len(captured) == 1
    assert captured[0][0].app == "edge-canary"
    assert captured[0][0].project_directory == (tmp_path / "proj").resolve()
    assert captured[0][1] == "wsb"


@pytest.mark.parametrize(
    "body",
    [
        {"platform": "macos", "goal": "Test", "sandbox": "wsb"},
        {"platform": "android", "goal": "Test", "sandbox": "wsb"},
        {"platform": "windows", "goal": "Test", "sandbox": "docker"},
        {"platform": "web", "goal": "Test", "app": "edge-canary"},
        {"platform": "windows", "goal": "Test", "app": "   "},
        {"platform": "windows", "goal": "Test", "app": "bad\x00app"},
    ],
)
def test_quick_test_runs_rejects_invalid_app_or_sandbox(body, tmp_path):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=tmp_path / "proj"))
    status, _ = server.handle_post(f"{PREFIX}/quick-test/runs", body)
    assert status == 400
    assert not server.state.bootstrap()["busy"]


def test_quick_test_name_suggestion_success_and_non_blocking_degradation(monkeypatch, tmp_path):
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=tmp_path / "proj"))
    _, run_id = _seed_completed_quick_test(server, tmp_path)

    class _FakeAnalyzer:
        def suggest(self, *, platform, goal, step_summaries=()):
            assert platform == "windows"
            assert "dark mode" in goal
            return QuickTestCaseNameSuggestion(module="settings", slug="edge-canary-dark-mode", title="Edge Canary Dark Mode")

    monkeypatch.setattr("fsq_agent.adapters.control_plane._quick_test.build_quick_test_case_naming_analyzer", lambda _s: _FakeAnalyzer())
    status, payload = server.handle_post(f"{PREFIX}/quick-test/name-suggestion", {"runId": run_id})
    assert status == 200
    assert payload == {
        "suggested": True,
        "module": "settings",
        "slug": "edge-canary-dark-mode",
        "path": "fsq-tests/windows/settings/edge-canary-dark-mode.fsq.yaml",
        "title": "Edge Canary Dark Mode",
    }

    # Provider failure degrades non-blockingly with 200 and suggested=False.
    def _boom(_settings):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr("fsq_agent.adapters.control_plane._quick_test.build_quick_test_case_naming_analyzer", _boom)
    status_deg, payload_deg = server.handle_post(f"{PREFIX}/quick-test/name-suggestion", {"runId": run_id})
    assert status_deg == 200
    assert payload_deg["suggested"] is False
    assert payload_deg["module"] == ""
    assert payload_deg["slug"] == ""
    assert payload_deg["reason"]


def test_quick_test_save_case_atomic_unchanged_conflict_and_project_config(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    _, run_id = _seed_completed_quick_test(server, tmp_path, app="edge-canary", sandbox="wsb")

    # 1. Create
    status, created = server.handle_post(
        f"{PREFIX}/quick-test/save-case",
        {"runId": run_id, "module": "settings", "slug": "edge-canary-dark-mode", "updateProjectConfig": True},
    )
    assert status == 200
    assert created["status"] == "created"
    assert created["path"] == "fsq-tests/windows/settings/edge-canary-dark-mode.fsq.yaml"
    assert created["projectConfigUpdated"] is True
    saved_file = proj / "fsq-tests" / "windows" / "settings" / "edge-canary-dark-mode.fsq.yaml"
    assert saved_file.is_file()
    fsq_yaml = yaml.safe_load((proj / "fsq.yaml").read_text(encoding="utf-8"))
    assert fsq_yaml == {"windows": {"app": "edge-canary", "sandbox": "wsb"}}

    # 2. Same bytes -> unchanged
    status2, unchanged = server.handle_post(
        f"{PREFIX}/quick-test/save-case",
        {"runId": run_id, "module": "settings", "slug": "edge-canary-dark-mode"},
    )
    assert status2 == 200
    assert unchanged["status"] == "unchanged"

    # 3. Different bytes -> 409 conflict without overwriting
    original_modified = "schemaVersion: fsq.ai-test/v1\nname: different\nplatform: windows\n---\n- waitMs:\n    duration_ms: 99\n"
    saved_file.write_text(original_modified, encoding="utf-8")
    status3, conflict = server.handle_post(
        f"{PREFIX}/quick-test/save-case",
        {"runId": run_id, "module": "settings", "slug": "edge-canary-dark-mode"},
    )
    assert status3 == 409
    assert conflict["code"] == "case.publication_conflict"
    assert saved_file.read_text(encoding="utf-8") == original_modified


def test_quick_test_save_case_rejects_non_passed_invalid_segments_and_symlinks(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))

    # Non-passed run rejected with 409.
    _, failed_run_id = _seed_completed_quick_test(server, tmp_path, status="failed")
    status_fail, err_fail = server.handle_post(
        f"{PREFIX}/quick-test/save-case",
        {"runId": failed_run_id, "module": "settings", "slug": "bad-run"},
    )
    assert status_fail == 409
    assert err_fail["code"] == "quick_test.save_requires_passed"

    # Invalid segments rejected with 400.
    _, passed_run_id = _seed_completed_quick_test(server, tmp_path, status="success")
    for bad_module, bad_slug in [("../escape", "ok"), ("ok", "con"), ("Bad_Upper", "ok"), ("ok", "a/b")]:
        st, _ = server.handle_post(f"{PREFIX}/quick-test/save-case", {"runId": passed_run_id, "module": bad_module, "slug": bad_slug})
        assert st == 400

    # Symlink directory rejected with 400.
    outside = tmp_path / "outside"
    outside.mkdir()
    (proj / "fsq-tests").symlink_to(outside, target_is_directory=True)
    st_sym, err_sym = server.handle_post(f"{PREFIX}/quick-test/save-case", {"runId": passed_run_id, "module": "settings", "slug": "dark-mode"})
    assert st_sym == 400
    assert err_sym["code"] == "invalid_quick_test_path"


def test_quick_test_cases_list_groups_bounds_and_rejects_symlinks(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))

    # Absent fsq-tests/ returns empty list without creating directory.
    st_empty, empty_data, _ = server.handle_get(f"{PREFIX}/quick-test/cases")
    assert st_empty == 200
    assert empty_data == {"root": "fsq-tests", "cases": [], "groups": [], "truncated": False}
    assert not (proj / "fsq-tests").exists()

    # Create valid cases, an oversized case, and a symlinked file.
    _write_valid_case(proj / "fsq-tests" / "windows" / "settings" / "dark-mode.fsq.yaml", platform="windows", name="Dark Mode")
    _write_valid_case(proj / "fsq-tests" / "android" / "login" / "sign-in.fsq.yaml", platform="android", name="Sign In", app_id="com.example.app")
    oversized = proj / "fsq-tests" / "windows" / "settings" / "huge.fsq.yaml"
    oversized.write_text("x" * (QUICK_TEST_CASE_MAX_BYTES + 10), encoding="utf-8")

    outside_case = tmp_path / "outside.fsq.yaml"
    _write_valid_case(outside_case, platform="windows", name="Outside")
    (proj / "fsq-tests" / "windows" / "settings" / "linked.fsq.yaml").symlink_to(outside_case)

    st_list, data, _ = server.handle_get(f"{PREFIX}/quick-test/cases")
    assert st_list == 200
    paths = [item["path"] for item in data["cases"]]
    assert "fsq-tests/windows/settings/dark-mode.fsq.yaml" in paths
    assert "fsq-tests/android/login/sign-in.fsq.yaml" in paths
    assert "fsq-tests/windows/settings/linked.fsq.yaml" not in paths
    huge_entry = next(item for item in data["cases"] if item["slug"] == "huge")
    assert huge_entry["validationStatus"] == "invalid"
    assert huge_entry["selectable"] is False
    dark_entry = next(item for item in data["cases"] if item["slug"] == "dark-mode")
    assert dark_entry["validationStatus"] == "validated"
    assert "schemaVersion: fsq.ai-test/v1" in dark_entry["yamlPreview"]
    assert {(g["platform"], g["module"]) for g in data["groups"]} == {("android", "login"), ("windows", "settings")}
    assert QUICK_TEST_CASES_LIMIT == 500


def test_quick_test_replay_streams_progress_and_retains_duration_and_baseline(monkeypatch, tmp_path):
    proj = tmp_path / "proj"
    case_path = proj / "fsq-tests" / "windows" / "settings" / "dark-mode.fsq.yaml"
    _write_valid_case(case_path, platform="windows", name="Dark Mode", app_id="edge-canary")

    captured_requests: list[object] = []

    def fake_replay(request, *, visual_assertion_policy_resolver=None):
        captured_requests.append(request)
        report_dir = tmp_path / "replay-run"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_html = report_dir / "report.html"
        report_html.write_text("<html>ok</html>", encoding="utf-8")
        return QuickTestReplayResult(
            run_id="replay-20261201-123456",
            platform="windows",
            case_id="dark-mode",
            case_path=request.case_path,
            status="success",
            summary="Strict replay passed.",
            duration_ms=6800,
            report_path=report_html,
            resolved_target={"platform": "windows", "preset_id": "edge-beta"},
            warnings=[],
        )

    monkeypatch.setattr("fsq_agent.adapters.control_plane._quick_test.replay_quick_test", fake_replay)
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    status, accepted = server.handle_post(
        f"{PREFIX}/quick-test/replay",
        {
            "casePath": "fsq-tests/windows/settings/dark-mode.fsq.yaml",
            "app": "edge-beta",
            "baselineRunId": "qt-windows-20261201-abcdef",
            "baselineDurationMs": 24300,
        },
    )
    assert status == 202
    snap = _wait_terminal(server, accepted["requestId"])
    assert snap["workflow"] == "quick-test"
    assert snap["mode"] == "strict"
    assert snap["status"] == "success"
    assert snap["runId"] == "replay-20261201-123456"
    assert snap["reportAvailable"] is True
    assert snap["result"]["durationMs"] == 6800
    assert snap["result"]["baselineDurationMs"] == 24300
    assert snap["result"]["baselineRunId"] == "qt-windows-20261201-abcdef"
    assert "schemaVersion: fsq.ai-test/v1" in snap["result"]["caseYaml"]
    assert captured_requests[0].app == "edge-beta"


def test_quick_test_replay_rejects_traversal_and_symlink(tmp_path):
    proj = tmp_path / "proj"
    (proj / "fsq-tests" / "windows" / "settings").mkdir(parents=True)
    outside = tmp_path / "outside.fsq.yaml"
    _write_valid_case(outside, platform="windows", name="Outside")
    (proj / "fsq-tests" / "windows" / "settings" / "link.fsq.yaml").symlink_to(outside)

    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    for bad_path in ["../outside.fsq.yaml", "/etc/passwd", "fsq-tests/windows/settings/link.fsq.yaml", "other/test.fsq.yaml"]:
        st, _ = server.handle_post(f"{PREFIX}/quick-test/replay", {"casePath": bad_path})
        assert st == 400
    assert not server.state.bootstrap()["busy"]


def test_save_case_rejects_missing_or_non_string_name_with_400(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    _, run_id = _seed_completed_quick_test(server, tmp_path)

    for bad_body in [
        {"runId": run_id, "module": None, "slug": "valid"},
        {"runId": run_id, "module": 123, "slug": "valid"},
        {"runId": run_id, "module": "valid", "slug": ["bad"]},
    ]:
        st, body = server.handle_post(f"{PREFIX}/quick-test/save-case", bad_body)
        assert st == 400
        assert body["code"] == "invalid_quick_test_name"


def test_save_case_persists_wsb_sandbox_even_when_app_is_absolute_host_path(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    _, run_id = _seed_completed_quick_test(
        server,
        tmp_path,
        app=r"C:\Tools\MyApp.exe",
        sandbox="wsb",
    )

    st, body = server.handle_post(
        f"{PREFIX}/quick-test/save-case",
        {"runId": run_id, "module": "sandbox", "slug": "wsb-only-default", "updateProjectConfig": True},
    )
    assert st == 200
    assert body["status"] == "created"
    assert body["projectConfigUpdated"] is True
    parsed = yaml.safe_load((proj / "fsq.yaml").read_text(encoding="utf-8"))
    assert parsed == {"windows": {"sandbox": "wsb"}}


def test_quick_test_replay_delegates_to_windows_sandbox_when_sandbox_wsb(monkeypatch, tmp_path):
    from types import SimpleNamespace

    proj = tmp_path / "proj"
    case_path = proj / "fsq-tests" / "windows" / "browser" / "wsb-replay.fsq.yaml"
    _write_valid_case(case_path, platform="windows", name="Wsb Replay", app_id="msedge.exe")

    captured_specs = []

    def fake_execute_wsb(spec, *, event_callback=None, timeout_seconds=1800.0):
        captured_specs.append(spec)
        if event_callback is not None:
            event_callback({"phase": "running", "label": "Windows Sandbox", "level": "info", "message": "Guest step 1"})
        return SimpleNamespace(
            exit_code=0,
            terminal_record={"status": "success", "run_id": "qt-wsb-replay-1", "duration_ms": 4200, "summary": "WSB replay passed."},
            stderr_text="",
            recovered_candidate_bytes=None,
        )

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.execute_in_windows_sandbox", fake_execute_wsb)
    server = ControlPlaneServer(ControlPlaneServerOptions(user_config_root=tmp_path / "user", project_root=proj))
    st, body = server.handle_post(
        f"{PREFIX}/quick-test/replay",
        {"casePath": "fsq-tests/windows/browser/wsb-replay.fsq.yaml", "sandbox": "wsb", "baselineDurationMs": 20000},
    )
    assert st == 202
    snap = _wait_terminal(server, body["requestId"])
    assert snap["status"] == "success"
    assert snap["result"]["sandbox"] == "wsb"
    assert snap["result"]["durationMs"] == 4200
    assert snap["result"]["baselineDurationMs"] == 20000
    assert len(captured_specs) == 1
    assert captured_specs[0].kind == "quick_test_replay"
