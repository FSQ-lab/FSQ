# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Stage selected Case inputs and recover quiescent Sandbox Run and suite artifacts."""

from __future__ import annotations

import filecmp
import json
import os
import shutil
import stat
import tempfile
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from fsq_agent.application import ApplicationError, ApplicationErrorCategory, ApplicationErrorCode
from fsq_agent.case_dsl import FsqCaseLoader, is_fsq_case_file
from fsq_agent.config import resolve_run_store_root
from fsq_agent.models import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


_RUNS = Path(".fsq/runs/windows")
_SUITES = Path(".fsq/suites")
_JOURNAL = ".artifact-publication.json"
_LEGACY_JOURNAL = ".workspace-publication.json"
_PRIVATE_INPUT_DIRECTORIES = {".fsq", ".git"}


def _redirected(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _mode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _redirected(info):
        raise OSError("Redirected Windows Sandbox artifact path")
    return info.st_mode


def _directory(path: Path) -> bool:
    for component in (*reversed(path.parents), path):
        mode = _mode(component)
        if mode is None:
            return False
        if not stat.S_ISDIR(mode):
            raise OSError("Invalid Windows Sandbox artifact directory")
    return True


def _file(path: Path) -> bool:
    if not _directory(path.parent):
        return False
    mode = _mode(path)
    if mode is not None and not stat.S_ISREG(mode):
        raise OSError("Invalid Windows Sandbox artifact file")
    return mode is not None


def _validate_tree(root: Path) -> None:
    for path in root.iterdir():
        mode = _mode(path)
        if mode is not None and stat.S_ISDIR(mode):
            _validate_tree(path)
        elif mode is None or not stat.S_ISREG(mode):
            raise OSError("Invalid Windows Sandbox artifact")


def _check_roots(mirror: Path, host: Path) -> None:
    if any(not root.is_absolute() or ".." in root.parts for root in (mirror, host)):
        raise ValueError("Invalid Windows Sandbox artifact roots")
    if mirror.is_relative_to(host) or host.is_relative_to(mirror):
        raise ValueError("Windows Sandbox artifact staging overlaps the host Run store")
    _directory(host)
    _directory(mirror)


def _replay_hooks(content: bytes, source: Path) -> tuple[str, ...]:
    try:
        case = FsqCaseLoader().load_text(content.decode("utf-8"), source)
    except (ConfigurationError, UnicodeError):
        # Preserve the selected input; the guest reports invalid Case content.
        return ()
    return tuple(action.value for hook in (*case.config.on_case_start, *case.config.on_case_complete) for action in hook.actions if action.action_name == "runCase")


def stage_case_tree(selected: Path, destination: Path, *, expected_case_sha256: str | None = None) -> None:
    """Copy the selected Case and relative runCase dependencies, never the project tree."""
    root = selected.parent
    pending = [selected]
    seen: set[Path] = set()
    while pending:
        requested = pending.pop()
        source = Path(os.path.normpath(requested))
        if source in seen or not source.is_relative_to(root):
            continue
        relative = source.relative_to(root)
        if source != selected and (not is_fsq_case_file(source) or any(part.casefold() in _PRIVATE_INPUT_DIRECTORIES for part in relative.parts)):
            continue
        seen.add(source)
        expected = expected_case_sha256 if source == selected else None
        content = _read_case_input(requested, expected)
        if content is None:
            if source == selected:
                raise FileNotFoundError("Missing Windows Sandbox replay source Case")
            continue
        target = destination / relative
        _directory(target.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            file.write(content)
        for hook in _replay_hooks(content, source):
            child = PureWindowsPath(hook.strip())
            if not child.anchor and all(":" not in part and not PureWindowsPath(part).is_reserved() for part in child.parts):
                pending.append(root.joinpath(*child.parts))


def _read_case_input(source: Path, expected_sha256: str | None) -> bytes | None:
    try:
        content = source.read_bytes() if _file(source) else None
    except OSError:
        if expected_sha256 is None:
            raise
        content = None
    if expected_sha256 is not None and (content is None or sha256(content).hexdigest() != expected_sha256):
        raise ApplicationError(
            code=ApplicationErrorCode.RUN_SOURCE_CHANGED,
            category=ApplicationErrorCategory.CONFIGURATION,
            message="Case source changed after it was selected for replay.",
            action="Review the current Case and submit a new request.",
        )
    return content


def record_artifacts(lease_root: Path, mirror: Path, host: Path, *, path_rebases: Sequence[tuple[str, Path]] = ()) -> None:
    """Persist host-owned recovery intent before starting a guest invocation."""
    relative = mirror.relative_to(lease_root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("Invalid Windows Sandbox artifact journal paths")
    _check_roots(mirror, host)
    if not _directory(mirror) or any(mirror.iterdir()):
        raise OSError("Windows Sandbox artifact staging must be empty")
    descriptor = {"mirror": relative.as_posix(), "host": str(host), "path_rebases": [(guest, str(path)) for guest, path in path_rebases]}
    _write_journal(lease_root / _JOURNAL, descriptor, create_only=True)


def _write_journal(path: Path, descriptor: dict[str, object], *, create_only: bool = False) -> None:
    fd, name = tempfile.mkstemp(prefix=".artifact-publication-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(descriptor, file)
            file.flush()
            os.fsync(file.fileno())
        if create_only:
            os.link(temp, path)
        else:
            temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _same_tree(source: Path, destination: Path) -> bool:
    if not _directory(destination):
        return False
    _validate_tree(destination)
    source_entries = {path.name: path for path in source.iterdir()}
    destination_entries = {path.name: path for path in destination.iterdir()}
    if source_entries.keys() != destination_entries.keys():
        return False
    return all(
        _same_tree(path, destination_entries[name]) if path.is_dir() else destination_entries[name].is_file() and filecmp.cmp(path, destination_entries[name], shallow=False)
        for name, path in source_entries.items()
    )


def _publish_directories(mirror: Path, host: Path, relative: Path, copy_file: Callable[[str, str], object], *, verify_legacy_identity: bool = False) -> None:
    source = mirror / relative
    if not _directory(source):
        return
    destination = host / relative
    _directory(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        mode = _mode(item)
        if mode is None or not stat.S_ISDIR(mode):
            continue
        _validate_tree(item)
        if verify_legacy_identity:
            _validate_legacy_identity(item, runs=relative == _RUNS)
        target = destination / item.name
        with tempfile.TemporaryDirectory(prefix=".wsb-publication-", dir=destination) as temporary:
            staged = Path(temporary) / "artifact"
            shutil.copytree(item, staged, copy_function=copy_file)
            if _directory(target):
                if _same_tree(staged, target):
                    continue  # Recovery after a crash following publication.
                raise FileExistsError("A Windows Sandbox artifact identity already exists on the host")
            staged.rename(target)


def _validate_legacy_identity(directory: Path, *, runs: bool) -> None:
    metadata = directory / ("run.json" if runs else "suite-result.json")
    identity = "run_id" if runs else "suite_id"
    if _file(metadata):
        record = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get(identity) != directory.name or record.get("platform") != "windows":
            raise ValueError("Invalid managed Quick Test artifact identity")


def clear_artifact_mirror(mirror: Path) -> None:
    """Empty our mapped directory without replacing it or following redirects."""
    if not mirror.is_absolute() or mirror == Path(mirror.anchor) or ".." in mirror.parts:
        raise ValueError("Invalid Windows Sandbox artifact mirror")
    if not _directory(mirror):
        return
    for child in mirror.iterdir():
        info = child.lstat()
        if stat.S_ISDIR(info.st_mode):
            if _redirected(info):
                child.rmdir()  # A Windows junction; remove the link itself.
            else:
                shutil.rmtree(child)
        else:
            child.unlink()


def harvest_artifacts(
    lease_root: Path,
    *,
    rebase_artifact: Callable[[Path, Path, Sequence[tuple[str, Path]], dict[str, object] | None], None] | None = None,
    suite_exports: dict[str, object] | None = None,
) -> None:
    """Publish recoverable artifacts after the invocation or Sandbox has stopped."""
    journal = lease_root / _JOURNAL
    if not _file(journal):
        return
    descriptor = json.loads(journal.read_text(encoding="utf-8"))
    relative = Path(descriptor["mirror"])
    host = Path(descriptor["host"])
    if relative.anchor or not relative.parts or ".." in relative.parts or not host.is_absolute():
        raise ValueError("Invalid Windows Sandbox artifact recovery descriptor")
    mirror = lease_root / relative
    _check_roots(mirror, host)
    path_rebases = [(guest, Path(path)) for guest, path in descriptor["path_rebases"]]
    if suite_exports is not None:
        # A retry after a partial host harvest must project exactly the same bytes.
        descriptor["suite_exports"] = suite_exports
        _write_journal(journal, descriptor)
    export_projection = descriptor.get("suite_exports")

    def copy_file(source: str, destination: str) -> None:
        if rebase_artifact is None:
            shutil.copy2(source, destination)
        else:
            rebase_artifact(Path(source), Path(destination), path_rebases, export_projection)

    for relative in (_RUNS, _SUITES):
        _publish_directories(mirror, host, relative, copy_file)
    journal.unlink()
    clear_artifact_mirror(mirror)


def harvest_legacy_quick_test_artifacts(lease_root: Path, *, user_root: Path) -> None:
    """Recover evidence from the original managed Quick Test layout, never a project."""
    journal = lease_root / _LEGACY_JOURNAL
    if not _file(journal):
        return
    descriptor = json.loads(journal.read_text(encoding="utf-8"))
    if descriptor["mirror"] == "case-workspace":
        return  # The former project-specific mirror is outside unified history.
    if descriptor["mirror"] != "quick-workspace" or Path(descriptor["host"]) != user_root / "quick-test":
        raise ValueError("Invalid managed Quick Test recovery identity")
    try:
        host = resolve_run_store_root(user_root)
    except ConfigurationError as exc:
        raise ValueError("Invalid managed Quick Test recovery destination") from exc
    mirror = lease_root / "quick-workspace"
    _check_roots(mirror, host)
    for relative in (_RUNS, _SUITES):
        _publish_directories(mirror, host, relative, shutil.copy2, verify_legacy_identity=True)
    journal.unlink()
