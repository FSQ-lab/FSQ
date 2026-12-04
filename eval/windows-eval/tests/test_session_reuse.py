# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from session_reset import FileBaseline, ResetFailure, reset_contract, stop_verified


def test_baseline_restores_created_modified_deleted_files_and_browser_settings(tmp_path):
    home = tmp_path / "guest"
    documents = home / "Documents"
    profile = home / "browser"
    documents.mkdir(parents=True)
    profile.mkdir()
    (documents / "original.txt").write_text("initial")
    (profile / "Preferences").write_text('{"do_not_track":false}')
    baseline = FileBaseline(home, [documents, profile], home / "baseline", guard=lambda: None)
    baseline.capture()
    identity = baseline.identity
    (documents / "original.txt").unlink()
    (documents / "new.txt").write_text("contamination")
    (profile / "Preferences").write_text('{"do_not_track":true}')
    baseline.restore()
    assert (documents / "original.txt").read_text() == "initial"
    assert not (documents / "new.txt").exists()
    assert json.loads((profile / "Preferences").read_text()) == {"do_not_track": False}
    assert baseline.identity == identity
    baseline.restore()  # Also restore before the first case, not only after contamination.


def test_reset_does_not_remove_unchanged_files_or_baseline_directories(tmp_path, monkeypatch):
    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    original = documents / "desktop.ini"
    original.write_text("protected baseline")
    baseline = FileBaseline(home, [documents], home / "baseline", guard=lambda: None)
    baseline.capture()
    extra = documents / "new.txt"
    extra.write_text("remove only this")
    unlink = Path.unlink
    rmdir = Path.rmdir

    def checked_unlink(path, *args, **kwargs):
        if path == original:
            raise PermissionError("Unchanged baseline must not be deleted")
        return unlink(path, *args, **kwargs)

    def checked_rmdir(path):
        if path == documents:
            raise PermissionError("Existing baseline root must not be removed")
        return rmdir(path)

    monkeypatch.setattr(Path, "unlink", checked_unlink)
    monkeypatch.setattr(Path, "rmdir", checked_rmdir)
    baseline.restore()
    assert not extra.exists()
    assert original.read_text() == "protected baseline"
    baseline.restore()


def test_registry_reset_does_not_recreate_unchanged_keys(monkeypatch):
    from session_reset import RegistryBaseline

    monkeypatch.setattr("session_reset.require_guest", lambda: None)
    baseline = RegistryBaseline.__new__(RegistryBaseline)
    baseline.saved = {"key": {"values": [("name", "value", 1)], "children": {}}}
    baseline.read = lambda path: baseline.saved[path]
    baseline.delete = lambda path: pytest.fail("Unchanged key must not be deleted")
    baseline.write = lambda path, data: pytest.fail("Unchanged key must not be rewritten")
    baseline.restore()


def test_registry_changed_values_are_restored_without_deleting_key(monkeypatch):
    from session_reset import RegistryBaseline

    class Handle:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    values = {"setting": ("changed", 1), "extra": ("remove", 1)}
    before = {"values": [("setting", "baseline", 1)], "children": {}}
    reg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        KEY_SET_VALUE=2,
        OpenKey=lambda *args: Handle(),
        DeleteValue=lambda handle, name: values.pop(name),
        SetValueEx=lambda handle, name, reserved, kind, value: values.update({name: (value, kind)}),
    )
    baseline = RegistryBaseline.__new__(RegistryBaseline)
    baseline.reg = reg
    baseline.read = lambda path: {"values": [(name, value, kind) for name, (value, kind) in values.items()], "children": {}}
    baseline.delete = lambda path: pytest.fail("Existing baseline key must not be deleted")
    baseline.restore_key("key", before)
    assert values == {"setting": ("baseline", 1)}


def test_reset_probe_hashes_profile_only_before_browser_launch(tmp_path, monkeypatch):
    import guest_runner as guest

    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    programs = tmp_path / "programs"
    executable = programs / "Google" / "Chrome" / "Application" / "chrome.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    launched = []
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", tmp_path)
    monkeypatch.setenv("ProgramFiles", str(programs))
    monkeypatch.setattr(guest.time, "sleep", lambda _: None)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: {"status": "ready"})
    monkeypatch.setattr(guest.subprocess, "Popen", lambda command, **kwargs: launched.append(command) or SimpleNamespace(pid=len(launched)))
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lambda pid: SimpleNamespace(create_time=lambda: 1, exe=lambda: "python.exe")))
    reads = []

    def manifest():
        assert not launched, "Running browser profile must not be hashed"
        reads.append(True)
        return ["mutated"] if (home / "Documents" / "waa-session-reset-probe.txt").exists() else ["baseline"]

    baseline = SimpleNamespace(identity="baseline-id", files=SimpleNamespace(records=["baseline"], manifest=manifest))
    result = guest.verify_reset_probe({"domain": "chrome"}, {"case_id": "case-two"}, baseline, tmp_path)
    assert result["status"] == "verified_reset" and result["probe_mutated"] is True
    assert len(launched) == 2 and len(reads) == 2


def test_baseline_rejects_escape_and_does_not_follow_reparse(tmp_path, monkeypatch):
    home = tmp_path / "guest"
    home.mkdir()
    target = home / "Documents"
    target.mkdir()
    foreign = tmp_path / "host-share"
    foreign.mkdir()
    (foreign / "important").write_text("keep")
    with pytest.raises(ResetFailure):
        FileBaseline(home, [foreign], home / "baseline", guard=lambda: None)
    baseline = FileBaseline(home, [target], home / "baseline", guard=lambda: None)
    baseline.capture()
    link = target / "junction"
    link.mkdir()
    monkeypatch.setattr("session_reset.is_reparse", lambda p: p == link)
    with pytest.raises(ResetFailure):
        baseline.restore()
    assert (foreign / "important").read_text() == "keep"
    assert link.exists()


def test_guest_guard_runs_before_baseline_io(tmp_path):
    def deny():
        raise ResetFailure("not_guest")

    with pytest.raises(ResetFailure):
        FileBaseline(tmp_path, [tmp_path / "Documents"], tmp_path / "baseline", guard=deny)
    assert not (tmp_path / "baseline").exists()


def test_verified_pid_reuse_rejected_without_termination():
    killed = []
    current = SimpleNamespace(create_time=lambda: 22, exe=lambda: r"C:\waa_python\python.exe", username=lambda: "guest\\WDAGUtilityAccount", terminate=lambda: killed.append(7))
    with pytest.raises(ResetFailure):
        stop_verified({"pid": 7, "created": 11, "image": r"C:\waa_python\python.exe"}, lambda _: current, guard=lambda: None)
    assert killed == []


def test_unknown_domain_blocks_explicitly():
    with pytest.raises(ResetFailure, match="unsupported_domain"):
        reset_contract("settings")
    with pytest.raises(ResetFailure, match="unsupported_domain"):
        reset_contract("unknown")


@pytest.mark.parametrize("close_sandbox", [False, True])
def test_app_host_uses_one_session_and_unique_case_requests(tmp_path, monkeypatch, close_sandbox):
    import run as driver

    calls = []

    class Session:
        count = 0

        def __init__(self, **kwargs):
            assert kwargs["keep_open"] is not close_sandbox
            Session.count += 1
            self.sandbox_id = f"owned-{Session.count}"

        def __enter__(self):
            calls.append("start")
            return self

        def __exit__(self, *args):
            calls.append("close")

        def share(self, *args, **kwargs):
            pass

        def connect(self):
            calls.append("connect")

        def exec(self, *args, **kwargs):
            pass

        def launch(self, *args, **kwargs):
            calls.append("launch")
            return SimpleNamespace(poll=lambda: 0)

        def wait(self, marker, process, timeout):
            app_exchange = marker.parent
            request = json.loads((app_exchange / "request.json").read_bytes())
            results = []
            for entry in request["cases"]:
                folder = app_exchange / entry["case_id"]
                spec = json.loads((folder / "request.json").read_bytes())
                assert spec["case_id"] == entry["case_id"]
                result = {"status": "scored", "score": 1, "case_id": spec["case_id"], "sandbox_id": self.sandbox_id, "request_id": request["request_id"], "case_sha256": spec["case_sha256"]}
                (folder / "result.json").write_text(json.dumps(result))
                results.append(result)
            marker.write_text(json.dumps({"sandbox_id": self.sandbox_id, "request_id": request["request_id"], "status": "completed", "results": len(results)}))

    monkeypatch.setattr(driver, "SandboxSession", Session)
    monkeypatch.setattr(driver, "provision_notepad", lambda *a: calls.append("provision") or {})
    suite = driver.CaseSuite(driver.DEFAULT_CASES_ROOT, "examples")
    cases = suite.select(smoke=True)
    args = SimpleNamespace(
        diagnose_applications=False,
        verify_session_reuse=False,
        site_packages=[],
        optional_site_packages=[],
        cases_dir=driver.DEFAULT_CASES_ROOT,
        fsq_timeout=10,
        asset_cache=None,
        allow_case_downloads=False,
        guest_bootstrap=None,
        python_base=Path("base"),
        fsq_config_snapshot=Path("snapshot"),
        dll_dir=None,
        notepad_artifact=Path("notepad"),
        chrome_artifact=None,
        session_timeout=30,
        close_sandbox=close_sandbox,
    )
    results = driver.execute_application(args, cases, {}, tmp_path)
    assert len(results) == 2
    assert calls.count("start") == calls.count("provision") == calls.count("close") == 1
    assert calls.count("launch") == 1
    requests = [json.loads((tmp_path / c.task_id / "request.json").read_bytes()) for c in cases]
    assert requests[0]["case_id"] != requests[1]["case_id"]
    assert all(r["sandbox_id"] == "owned-1" for r in results)
    assert all(r["cleanup"] == ("stopped_owned_sandbox" if close_sandbox else "retained_owned_sandbox") for r in results)
    request = json.loads((tmp_path / "request.json").read_bytes())
    assert request["session_mode"] == "per_app_debug_preserve/v1"
    assert request["reset_between_cases"] is False
    monkeypatch.setattr(driver, "provision_chrome", lambda *a: calls.append("provision") or {})
    args.notepad_artifact = None
    args.chrome_artifact = Path("chrome")
    chrome_results = driver.execute_application(args, suite.select(domains=["chrome"])[:2], {}, tmp_path / "chrome-app")
    assert all(r["sandbox_id"] == "owned-2" for r in chrome_results)
    assert calls.count("start") == calls.count("provision") == calls.count("close") == 2


@pytest.mark.parametrize(("fail_reset", "case_timeout"), [(False, False), (True, False), (False, True)])
def test_guest_controller_reset_order_unique_workspaces_and_failure_stop(tmp_path, monkeypatch, fail_reset, case_timeout):
    import guest_runner as guest

    home = tmp_path / "guest"
    home.mkdir()
    documents = home / "Documents"
    documents.mkdir()
    (documents / "initial.txt").write_text("baseline")
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    calls = []
    entries = []
    for task_id in ("first", "second", "third"):
        entry = {"case_id": task_id, "sandbox_id": "owned", "case_sha256": task_id, "case_relative": f"examples/notepad/{task_id}.json"}
        entries.append(entry)
        directory = exchange / task_id
        directory.mkdir()
        (directory / "request.json").write_text(json.dumps(entry))

    class Baseline:
        identity = "baseline-id"
        count = 0

        def __init__(self, domain, storage):
            calls.append("capture")
            self.files = FileBaseline(home, [documents], storage, guard=lambda: None)
            self.files.capture()

        def restore(self):
            self.count += 1
            calls.append(f"restore{self.count}")
            if fail_reset and self.count == 2:
                raise ResetFailure("injected_reset_failure")
            self.files.restore()
            return {"status": "restored", "baseline_id": self.identity}

    class Processes:
        def __init__(self, domain):
            pass

        def close(self):
            calls.append("close_processes")
            return []

    def run_case(spec):
        task_id = spec["case_id"]
        calls.append(task_id)
        assert not (home / ".fsq").exists()
        (home / ".fsq").mkdir()
        (home / ".fsq" / "state").write_text(task_id)
        assert not (documents / "created-by-model.txt").exists()
        assert (documents / "initial.txt").read_text() == "baseline"
        (documents / "created-by-model.txt").write_text(task_id)
        (documents / "initial.txt").unlink()
        (guest.EXCHANGE / "evidence.bin").write_bytes(task_id.encode())
        if case_timeout and task_id == "second":
            return {"status": "scoring_error", "score": None, "errors": [{"stage": "postconfig", "exception": "TimeoutExpired"}]}
        # A normal CLI failure/metric zero is still safe to continue after reset.
        return {"status": "scored", "score": 0, "fsq_exit_code": 1}

    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home / "unused")
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "configure_runtime", lambda _: calls.append("runtime"))
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: {})
    monkeypatch.setattr(guest, "validate_case_entry", lambda entry, _, **kwargs: {"id": entry["case_id"]})
    monkeypatch.setitem(sys.modules, "fsq_agent", SimpleNamespace(__file__=r"C:\fsq_source\fsq_agent\__init__.py"))
    spec = {"domain": "notepad", "cases": entries, "sandbox_id": "owned", "fsq_sources": {}, "reset_between_cases": True}
    terminal = guest.run_app_session(spec, exchange, baseline_factory=Baseline, processes_factory=Processes, case_runner=run_case)
    assert calls.count("runtime") == calls.count("capture") == 1
    assert calls.index("restore1") < calls.index("first")
    first = json.loads((exchange / "first/result.json").read_bytes())
    second = json.loads((exchange / "second/result.json").read_bytes())
    assert first["scratch"] != second["scratch"]
    assert Path(first["scratch"], "fsq-user-state/state").read_text() == "first"
    if fail_reset or case_timeout:
        assert second["status"] == ("blocked_reset" if fail_reset else "scoring_error")
        assert ("second" not in calls) == fail_reset
        assert "third" not in calls
        assert not (exchange / "third/result.json").exists()
        assert terminal["status"] == "stopped"
    else:
        assert calls.index("restore2") < calls.index("second") < calls.index("restore3") < calls.index("third")
        for task_id in ("first", "second", "third"):
            result = json.loads((exchange / task_id / "result.json").read_bytes())
            assert result["reset"]["baseline_id"] == "baseline-id"
            assert result["sandbox_id"] == "owned"
            assert (exchange / task_id / "evidence.bin").read_bytes() == task_id.encode()
        assert terminal["status"] == "completed"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction semantics")
def test_actual_junction_never_followed(tmp_path):
    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    foreign = tmp_path / "host-share"
    foreign.mkdir()
    sentinel = foreign / "host-file"
    sentinel.write_text("unchanged")
    baseline = FileBaseline(home, [documents], home / "baseline", guard=lambda: None)
    baseline.capture()
    junction = documents / "link"
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(foreign)], check=True, capture_output=True)
    try:
        with pytest.raises(ResetFailure):
            baseline.restore()
        assert sentinel.read_text() == "unchanged"
    finally:
        junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction diagnostics")
def test_reparse_diagnostics_list_exact_links_without_traversal(tmp_path):
    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    foreign = tmp_path / "host-share"
    foreign.mkdir()
    (foreign / "must-not-be-read").write_text("outside")
    baseline = FileBaseline(home, [documents], home / "baseline", guard=lambda: None)
    links = [documents / "first", documents / "second"]
    for link in links:
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(foreign)], check=True, capture_output=True)
    try:
        with pytest.raises(ResetFailure) as caught:
            baseline.capture()
        details = caught.value.details
        assert details["path"] == str(links[0])
        assert {item["path"] for item in details["reset_reparse_entries"]} == {str(link) for link in links}
        assert all(item["reparse_tag"] == 0xA0000003 and item["link_target"].endswith(str(foreign)) for item in details["reset_reparse_entries"])
        assert not (home / "baseline").exists()
    finally:
        for link in links:
            link.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Windows compatibility junction contract")
def test_standard_document_junctions_preserved_without_traversal(tmp_path, monkeypatch):
    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    roots = [documents]
    links = []
    for folder in ("Music", "Pictures", "Videos"):
        target = home / folder
        target.mkdir()
        (target / "initial.txt").write_text(folder)
        roots.append(target)
        link = documents / ("My " + folder)
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
        links.append(link)
    original_iterdir = Path.iterdir

    def no_traversal(path):
        assert path not in links, "must never enumerate a preserved junction"
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", no_traversal)
    initial_links = {str(link): (os.readlink(link), link.lstat().st_reparse_tag, link.lstat().st_file_attributes) for link in links}
    try:
        baseline = FileBaseline(home, roots, home / "baseline", preserve_document_links=True, guard=lambda: None)
        baseline.capture()
        for root in roots:
            (root / "new.txt").write_text("dirty")
        (home / "Music/initial.txt").unlink()
        (home / "Pictures/initial.txt").write_text("changed")
        baseline.restore()
        baseline.restore()
        assert all(not (root / "new.txt").exists() for root in roots)
        assert all((home / folder / "initial.txt").read_text() == folder for folder in ("Music", "Pictures", "Videos"))
        assert {str(link): (os.readlink(link), link.lstat().st_reparse_tag, link.lstat().st_file_attributes) for link in links} == initial_links
        assert len(baseline.link_records) == 3
        links[0].rmdir()
        with pytest.raises(ResetFailure, match="preserved_link_missing"):
            baseline.restore()
    finally:
        for link in links:
            if os.path.lexists(link):
                link.rmdir()


@pytest.mark.parametrize(("name", "target_folder"), [("My Music", "host-share"), ("unapproved", "Music")])
@pytest.mark.skipif(os.name != "nt", reason="Windows compatibility junction guard")
def test_preserved_link_contract_rejects_host_share_or_other_names(tmp_path, name, target_folder):
    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    music = home / "Music"
    music.mkdir()
    foreign = tmp_path / "host-share"
    foreign.mkdir()
    target = music if target_folder == "Music" else foreign
    (target / "keep.txt").write_text("unchanged")
    link = documents / name
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    try:
        baseline = FileBaseline(home, [documents, music], home / "baseline", preserve_document_links=True, guard=lambda: None)
        with pytest.raises(ResetFailure):
            baseline.capture()
        assert (target / "keep.txt").read_text() == "unchanged"
    finally:
        link.rmdir()


@pytest.mark.parametrize("retarget", ["link", "target"])
@pytest.mark.skipif(os.name != "nt", reason="Windows compatibility junction mutation guard")
def test_preserved_link_retarget_blocks_before_any_reset_mutation(tmp_path, retarget):
    home = tmp_path / "guest"
    documents, music = home / "Documents", home / "Music"
    documents.mkdir(parents=True)
    music.mkdir()
    foreign = tmp_path / "host-share"
    foreign.mkdir()
    (foreign / "sentinel.txt").write_text("unchanged")
    link = documents / "My Music"
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(music)], check=True, capture_output=True)
    baseline = FileBaseline(home, [documents, music], home / "baseline", preserve_document_links=True, guard=lambda: None)
    baseline.capture()
    (documents / "not-yet-reset.txt").write_text("still here")
    changed = link if retarget == "link" else music
    if retarget == "link":
        link.rmdir()
    else:
        music.rename(home / "original-music")
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(changed), str(foreign)], check=True, capture_output=True)
    try:
        with pytest.raises(ResetFailure):
            baseline.restore()
        assert (documents / "not-yet-reset.txt").read_text() == "still here"
        assert (foreign / "sentinel.txt").read_text() == "unchanged"
    finally:
        changed.rmdir()
        if retarget == "target":
            (home / "original-music").rename(music)
            link.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only file denial")
def test_reset_permission_denial_preserves_exact_safe_path_without_bypass(tmp_path, monkeypatch):
    import session_reset

    home = tmp_path / "guest"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    source = documents / "desktop.ini"
    source.write_text("baseline")
    files = FileBaseline(home, [documents], home / "baseline", guard=lambda: None)
    files.capture()
    source.write_text("changed")
    source.chmod(stat.S_IREAD)
    app = object.__new__(session_reset.AppBaseline)
    app.chrome_alias = None
    app.files = files
    app.registry = SimpleNamespace(restore=lambda: None)
    monkeypatch.setattr(session_reset, "require_guest", lambda: None)
    try:
        with pytest.raises(ResetFailure, match="file_baseline_restore_failed") as caught:
            app.restore()
        assert caught.value.details["filename"] == str(source)
        assert caught.value.details["winerror"] == 5
        assert source.read_text() == "changed"
        assert source.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    finally:
        source.chmod(stat.S_IWRITE)
        (home / "baseline/0/desktop.ini").chmod(stat.S_IWRITE)


def test_mixed_session_modes_do_not_produce_full_mean():
    from application_reports import application_summary

    rows = [
        {"id": "one", "status": "scored", "score": 1, "attempted": True, "source_report": "old"},
        {"id": "two", "status": "scored", "score": 1, "attempted": True, "source_report": "new", "session_mode": "per_app_explicit_baseline/v1"},
    ]
    app = application_summary("notepad", {"one", "two"}, rows)
    assert app["full_app_mean"] is None
    assert len(app["session_modes"]) == 2


def test_unsupported_host_domain_starts_nothing(tmp_path, monkeypatch):
    import run as driver

    def forbidden(**kwargs):
        raise AssertionError("unsupported reset must not start a Sandbox")

    monkeypatch.setattr(driver, "SandboxSession", forbidden)
    cases = driver.CaseSuite(driver.DEFAULT_CASES_ROOT).select(domains=["settings"])[:2]
    results = driver.execute_application(SimpleNamespace(diagnose_applications=False), cases, {}, tmp_path)
    assert all(r["status"] == "blocked_execution" and r["cleanup"] == "no_sandbox_started" for r in results)


def test_original_supported_configs_and_edge_aliases_are_validated(monkeypatch):
    import guest_runner as guest
    from session_reset import require_case_reset
    from waa_eval import DEFAULT_CASES_ROOT, CaseSuite

    suite = CaseSuite(DEFAULT_CASES_ROOT)
    monkeypatch.setattr(guest, "CASES", suite.examples)
    checked = 0
    for case in suite.cases:
        if case.domain not in {"notepad", "chrome", "msedge"}:
            continue
        entry = {"case_id": case.task_id, "case_relative": str(case.path.relative_to(suite.examples)), "case_sha256": case.identity()["sha256"]}
        config = guest.validate_case_entry(entry, case.domain)
        assert config == case.load()
        if case.task_id == "b27399ae-e91a-4055-9406-472372e0f5c7-wos":
            with pytest.raises(ResetFailure, match="PWA_OS_registration"):
                require_case_reset(config)
        else:
            require_case_reset(config)
        checked += 1
    assert checked == 32


def test_forwarder_threads_and_listener_close_without_pid_killing(monkeypatch):
    import socket

    import tcp_forward

    original = socket.socket

    class Socket(original):
        def bind(self, address):
            super().bind((address[0], 0))  # Isolated ephemeral test port, not live 9222.

    monkeypatch.setattr(tcp_forward.socket, "socket", Socket)
    first = tcp_forward.start(["socat", "tcp-listen:9222,fork", "tcp:localhost:1337"], lambda: None)
    first.close()
    assert all(not thread.is_alive() for thread in first.threads)
    assert all(channel.fileno() == -1 for channel in first.sockets)
    second = tcp_forward.start(["socat", "tcp-listen:9222,fork", "tcp:localhost:1337"], lambda: None)
    second.close()
    assert all(not thread.is_alive() for thread in second.threads)


def test_owned_sandbox_stop_failure_stays_uncertain():
    from diagnostics import SandboxFailure
    from wsb_driver import SandboxSession

    def run(args, **kwargs):
        if args[0] == "start":
            return SimpleNamespace(stdout=json.dumps({"Id": args[2]}))
        if args[0] == "stop":
            raise SandboxFailure("wsb.stop", "failed", "Inspect only the retained owned ID.")
        return SimpleNamespace(stdout='{"WindowsSandboxEnvironments":[]}')

    with pytest.raises(SandboxFailure) as caught, SandboxSession(run=run):
        pass
    assert caught.value.cleanup == "uncertain"


def test_registry_preferences_restore_without_touching_other_keys(monkeypatch):
    import session_reset

    class Registry:
        HKEY_CURRENT_USER = "HKCU"
        REG_LINK = 6
        KEY_SET_VALUE = 2

        def __init__(self):
            self.data = {r"Software\Microsoft\Notepad": [("font", "Consolas", 1)], r"Software\Unrelated": [("keep", b"secret", 3)]}

        def OpenKey(self, root, path, reserved=0, access=0):
            if path not in self.data:
                raise FileNotFoundError
            return Handle(path)

        def CreateKey(self, root, path):
            self.data.setdefault(path, [])
            return Handle(path)

        def children(self, handle):
            return sorted(path[len(handle.path) + 1 :] for path in self.data if path.startswith(handle.path + "\\") and "\\" not in path[len(handle.path) + 1 :])

        def QueryInfoKey(self, handle):
            return len(self.children(handle)), len(self.data[handle.path]), 0

        def EnumKey(self, handle, index):
            return self.children(handle)[index]

        def EnumValue(self, handle, index):
            return self.data[handle.path][index]

        def DeleteKey(self, root, path):
            del self.data[path]

        def SetValueEx(self, handle, name, reserved, kind, value):
            self.data[handle.path] = [item for item in self.data[handle.path] if item[0] != name]
            self.data[handle.path].append((name, value, kind))

        def DeleteValue(self, handle, name):
            self.data[handle.path] = [item for item in self.data[handle.path] if item[0] != name]

    class Handle:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    registry = Registry()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(session_reset, "require_guest", lambda: None)
    baseline = session_reset.RegistryBaseline([r"Software\Microsoft\Notepad"])
    registry.data[r"Software\Microsoft\Notepad"] = [("font", "changed", 1)]
    registry.data[r"Software\Microsoft\Notepad\New"] = [("model-state", b"changed", 3)]
    baseline.restore()
    assert registry.data[r"Software\Microsoft\Notepad"] == [("font", "Consolas", 1)]
    assert r"Software\Microsoft\Notepad\New" not in registry.data
    assert registry.data[r"Software\Unrelated"] == [("keep", b"secret", 3)]


def test_process_controller_and_ancestors_excluded_unknown_image_blocks(monkeypatch):
    import session_reset

    def process(pid, image=r"C:\waa_python\python.exe", created=2):
        return SimpleNamespace(
            pid=pid,
            name=lambda: "python.exe",
            exe=lambda: image,
            username=lambda: "guest\\WDAGUtilityAccount",
            create_time=lambda: created,
            parents=lambda: [SimpleNamespace(pid=200)],
        )

    controller = process(100, created=1)
    remaining = {100: controller, 200: process(200), 101: process(101)}
    fake = SimpleNamespace(Process=lambda pid=None: controller if pid is None else remaining[pid], process_iter=lambda: list(remaining.values()), NoSuchProcess=ProcessLookupError)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    monkeypatch.setattr(session_reset, "require_guest", lambda: None)
    monkeypatch.setenv("PYTHONPATH", r"C:\waa_site_0")
    killed = []

    def stop(record, factory):
        killed.append(record["pid"])
        del remaining[record["pid"]]

    monkeypatch.setattr(session_reset, "stop_verified", stop)
    tracker = session_reset.GuestProcesses("notepad")
    tracker.close()
    assert killed == [101]
    assert set(remaining) == {100, 200}
    remaining[102] = process(102, image=r"C:\Unexpected\python.exe")
    with pytest.raises(ResetFailure, match="image_unverified"):
        tracker.close()
    assert killed == [101]
