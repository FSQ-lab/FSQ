# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Finite guest-only app reset contracts, NOT a VM snapshot or system rollback."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from native_rules import require_guest

RESET_MODE = "per_app_explicit_baseline/v1"
DEBUG_MODE = "per_app_debug_preserve/v1"
RESTART_MODE = "per_case_sandbox/v1"
APP_LIFECYCLE = "close_after_case/v1"


def execution_mode(*, reset=False, restart=False):
    if reset and restart:
        raise ValueError("Baseline reset and per-case restart are mutually exclusive")
    return RESTART_MODE if restart else RESET_MODE if reset else DEBUG_MODE


HOME = Path(r"C:\Users\WDAGUtilityAccount")
USER_FOLDERS = ("Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos")
CONTRACTS = {
    "notepad": {"profile": None, "registry": (r"Software\Microsoft\Notepad",)},
    "chrome": {"profile": "waa-chrome-profile", "registry": (r"Software\Google\Chrome",)},
    "msedge": {"profile": r"AppData\Local\Microsoft\Edge\User Data", "registry": (r"Software\Microsoft\Edge",)},
}
EXECUTION_DOMAINS = frozenset({"notepad", "chrome", "msedge", "windows_calc"})


class ResetFailure(RuntimeError):
    def __init__(self, reason, *, details=None):
        super().__init__(reason)
        self.details = details or {}


def reset_os_details(error):
    # Do not serialize strerror/exception text; only controlled guest resource
    # paths and numeric OS codes. No permission/attribute changes are attempted.
    return {
        "errno": error.errno,
        "winerror": getattr(error, "winerror", None),
        "filename": os.fspath(error.filename) if error.filename is not None else None,
        "filename2": os.fspath(error.filename2) if error.filename2 is not None else None,
    }


def reset_contract(domain):
    if domain not in CONTRACTS:
        raise ResetFailure("unsupported_domain:" + domain)
    return CONTRACTS[domain]


def require_execution_support(domain, *, retained=False):
    if not isinstance(domain, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,100}", domain):
        raise ResetFailure("invalid_execution_domain")
    if not retained and domain not in EXECUTION_DOMAINS:
        raise ResetFailure("unsupported_execution_domain:" + domain)


def require_case_reset(config):
    # Original Edge PWA installation also registers OS apps/shortcuts/uninstall
    # state outside User Data. Do not execute it under a profile-only contract.
    getters = config.get("evaluator", {}).get("result", [])
    getters = getters if isinstance(getters, list) else [getters]
    if config["id"] == "b27399ae-e91a-4055-9406-472372e0f5c7-wos" or any(getter.get("type") == "validate_pwa_installed" for getter in getters if isinstance(getter, dict)):
        raise ResetFailure("PWA_OS_registration_not_resettable")


def is_reparse(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def reparse_evidence(path):
    """Only lstat/readlink: never resolve or open a link's target."""
    info = path.lstat()
    details = {"path": str(path), "reparse_tag": getattr(info, "st_reparse_tag", None), "attributes": getattr(info, "st_file_attributes", None)}
    try:
        details["link_target"] = os.readlink(path)
    except OSError as error:
        details["readlink_error"] = type(error).__name__
    return details


def reparse_inventory(roots):
    entries = []

    def inspect(path):
        if not os.path.lexists(path):
            return
        if is_reparse(path):
            entries.append(reparse_evidence(path))
            return
        if path.is_dir():
            for child in sorted(path.iterdir()):
                inspect(child)

    for root in roots:
        check_ancestors(root)
        inspect(root)
    return entries


def document_link_record(path, target):
    details = reparse_evidence(path)
    raw_target = details.get("link_target", "")
    # Only the exact mount-point form observed in the stock guest is accepted.
    # This is lexical comparison, not resolve()/samefile() through the link.
    local_target = raw_target.removeprefix("\\\\?\\")
    if details["reparse_tag"] != 0xA0000003 or not path.is_junction() or os.path.normcase(local_target) != os.path.normcase(str(target)):
        raise ResetFailure("unsafe_Documents_compatibility_junction", details=details)
    check_ancestors(target)
    if not target.is_dir():
        raise ResetFailure("compatibility_target_missing", details=details)
    return details


def checked_tree(path, *, preserved_links=None):
    """Enumerate without following even a single reparse point; fail closed."""
    if not os.path.lexists(path):
        return []
    if is_reparse(path):
        if preserved_links and path in preserved_links:
            document_link_record(path, preserved_links[path])
            return [path]  # Opaque metadata leaf; never enumerate it.
        raise ResetFailure("reparse_in_reset_tree", details=reparse_evidence(path))
    result = [path]
    if path.is_dir():
        for child in sorted(path.iterdir()):
            result.extend(checked_tree(child, preserved_links=preserved_links))
    elif not path.is_file():
        raise ResetFailure("non_regular_reset_file")
    return result


def copy_tree(source, destination, *, preserved_links=None, existing_directories=False):
    for path in checked_tree(source, preserved_links=preserved_links):
        if is_reparse(path):
            if preserved_links and path in preserved_links:
                continue  # Keep the original guest link in place, never copy it.
            raise ResetFailure("copy_source_changed")
        target = destination / path.relative_to(source)
        check_ancestors(target)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=existing_directories)
        else:
            if os.path.lexists(target):
                raise ResetFailure("copy_destination_changed", details={"path": str(target)})
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target, follow_symlinks=False)


def check_ancestors(path):
    # Top down: do not even inspect a child through a linked ancestor.
    for ancestor in [*reversed(path.parents), path]:
        if os.path.lexists(ancestor) and is_reparse(ancestor):
            raise ResetFailure("reset_ancestor_reparse", details=reparse_evidence(ancestor))


def calc_program_files():
    """Verify the finite installed program directory, never PATH or an override."""
    directory = Path(os.environ["ProgramFiles"]) / "LibreOffice" / "program"
    files = [directory / name for name in ("scalc.exe", "soffice.exe", "soffice.bin")]
    for path in files:
        check_ancestors(path)
        if not path.is_file() or path.stat().st_size == 0:
            raise ResetFailure("calc_program_file_missing", details={"path": str(path)})
    return files


def calculator_program_files():
    """Resolve the stock launcher and registered Calculator package, guest-only."""
    require_guest()
    launcher = Path(os.environ["SystemRoot"]) / "System32" / "calc.exe"
    check_ancestors(launcher)
    if not launcher.is_file() or launcher.stat().st_size == 0:
        raise ResetFailure("calculator_program_file_missing", details={"path": str(launcher)})
    return [launcher, *_registered_program_files("Microsoft.WindowsCalculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe", {"calculator.exe", "calculatorapp.exe"}, "calculator")]


def paint_program_files():
    files = _registered_program_files("Microsoft.Paint", "Microsoft.Paint_8wekyb3d8bbwe", {"mspaint.exe"}, "paint")
    if len(files) != 1:
        raise ResetFailure("paint_registered_application_missing_or_ambiguous")
    return files


def retained_program_files(domain):
    """Resolve installed executable identities, not an execution allowlist."""
    require_guest()
    from goal_context import APPLICATIONS

    hints = {
        "settings": [Path(os.environ["SystemRoot"]) / "ImmersiveControlPanel" / "SystemSettings.exe"],
        "file_explorer": [Path(os.environ["SystemRoot"]) / "explorer.exe"],
        "notepad": [Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe"],
        "chrome": [Path(os.environ["ProgramFiles"]) / "Google" / "Chrome" / "Application" / "chrome.exe"],
        "msedge": [Path(os.environ["ProgramFiles(x86)"]) / "Microsoft" / "Edge" / "Application" / "msedge.exe"],
        "libreoffice_writer": [Path(os.environ["ProgramFiles"]) / "LibreOffice" / "program" / name for name in ("swriter.exe", "soffice.exe", "soffice.bin")],
    }
    if domain in hints:
        files = hints[domain]
    else:
        from fsq_agent.config import load_windows_application_catalogue
        from fsq_agent.environments import PlatformRuntimeService

        inventory = PlatformRuntimeService().list_applications(platform="windows", windows_catalogue=load_windows_application_catalogue(), force_refresh=True)
        if inventory.status != "complete":
            raise ResetFailure("retained_application_discovery_failed", details={"code": inventory.code})

        def normalized(value):
            return re.sub(r"[^a-z0-9]", "", value.casefold())

        names = {normalized(domain), normalized(APPLICATIONS.get(domain, domain))}
        candidates = {
            candidate.app_path for candidate in inventory.candidates if candidate.app_path is not None and names.intersection(normalized(name) for name in (candidate.label, *candidate.aliases))
        }
        if len(candidates) != 1:
            raise ResetFailure("retained_application_identity_ambiguous" if candidates else "retained_application_not_found", details={"domain": domain})
        files = list(candidates)
    for path in files:
        check_ancestors(path)
        if not path.is_absolute() or not path.is_file() or path.stat().st_size == 0:
            raise ResetFailure("retained_application_program_file_missing", details={"path": str(path)})
    return files


def _registered_program_files(package_name, family_name, executable_names, prefix):
    require_guest()
    files = []
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    query = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"ConvertTo-Json -Compress -InputObject @(Get-AppxPackage -Name {package_name} | "
        "Select-Object PackageFamilyName,InstallLocation)"
    )
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", query], capture_output=True, text=True, encoding="utf-8-sig", timeout=30, check=False)
    if result.returncode:
        raise ResetFailure(prefix + "_package_query_failed", details={"exit_code": result.returncode})
    try:
        packages = json.loads(result.stdout)
    except ValueError:
        raise ResetFailure(prefix + "_package_query_invalid") from None
    if not isinstance(packages, list) or len(packages) > 1:
        raise ResetFailure(prefix + "_package_identity_ambiguous")
    for package in packages:
        if not isinstance(package, dict) or package.get("PackageFamilyName") != family_name or not isinstance(package.get("InstallLocation"), str):
            raise ResetFailure(prefix + "_package_identity_unverified")
        directory = Path(package["InstallLocation"])
        root = Path(os.environ["ProgramFiles"]) / "WindowsApps"
        if not directory.is_absolute() or directory == root or not directory.is_relative_to(root) or ".." in directory.parts:
            raise ResetFailure(prefix + "_package_path_unverified")
        manifest = directory / "AppxManifest.xml"
        check_ancestors(manifest)
        try:
            applications = ET.parse(manifest).findall(".//{*}Application")
        except ET.ParseError:
            raise ResetFailure(prefix + "_manifest_invalid") from None
        executables = set()
        for application in applications:
            relative = Path(application.get("Executable", ""))
            if relative.is_absolute() or relative.drive or ".." in relative.parts or relative.name.casefold() not in executable_names:
                raise ResetFailure(prefix + "_manifest_executable_unverified")
            executables.add(directory / relative)
        if not executables:
            raise ResetFailure(prefix + "_manifest_executable_missing")
        files.extend(sorted(executables))
    for path in files:
        check_ancestors(path)
        if not path.is_file() or path.stat().st_size == 0:
            raise ResetFailure(prefix + "_program_file_missing", details={"path": str(path)})
    return files


class FileBaseline:
    def __init__(self, home, roots, storage, *, preserve_document_links=False, guard=require_guest):
        guard()
        self.guard = guard
        self.home = Path(home)
        self.roots = list(roots)
        self.storage = Path(storage)
        self.identity = None
        # No arbitrary link allowlist: three stock Windows compatibility entries,
        # and only when their actual target is also an explicitly reset root.
        self.allowed_links = {
            self.home / "Documents" / ("My " + folder): self.home / folder for folder in ("Music", "Pictures", "Videos") if preserve_document_links and self.home / folder in self.roots
        }
        self.link_records = {}
        for path in [*self.roots, self.storage]:
            if not path.is_absolute() or path == self.home or not path.is_relative_to(self.home) or ".." in path.parts:
                raise ResetFailure("reset_root_escape")
            check_ancestors(path)
        for root in self.roots:
            if self.storage.is_relative_to(root) or root.is_relative_to(self.storage):
                raise ResetFailure("baseline_overlaps_reset_root")
        if any(a != b and (a.is_relative_to(b) or b.is_relative_to(a)) for a in self.roots for b in self.roots):
            raise ResetFailure("overlapping_reset_roots")

    def manifest(self):
        records = []
        for index, root in enumerate(self.roots):
            records.append([index, str(root.relative_to(self.home)), "present" if root.exists() else "absent"])
            for path in checked_tree(root, preserved_links=self.allowed_links):
                if path in self.allowed_links and is_reparse(path):
                    content = {"preserved_junction": document_link_record(path, self.allowed_links[path])}
                else:
                    content = "dir" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
                records.append([index, str(path.relative_to(root)), content])
        return records

    def capture(self):
        self.guard()
        try:
            before = self.manifest()
        except ResetFailure as error:
            if error.args == ("reparse_in_reset_tree",):
                error.details["reset_reparse_entries"] = reparse_inventory(self.roots)
            raise
        self.link_records = {path: document_link_record(path, target) for path, target in self.allowed_links.items() if os.path.lexists(path) and is_reparse(path)}
        self.allowed_links = {path: target for path, target in self.allowed_links.items() if path in self.link_records}
        self.storage.mkdir(parents=True, exist_ok=False)
        for index, root in enumerate(self.roots):
            if root.exists():
                copy_tree(root, self.storage / str(index), preserved_links=self.allowed_links)
        self.records = before
        self.identity = hashlib.sha256(json.dumps(before).encode()).hexdigest()

    def restore(self):
        self.guard()
        # Validate ALL trees and ancestors before touching any of them.
        for path, expected in self.link_records.items():
            if not os.path.lexists(path):
                raise ResetFailure("preserved_link_missing", details={"path": str(path)})
            current = document_link_record(path, self.allowed_links[path])
            if current != expected:
                raise ResetFailure("preserved_link_metadata_changed", details=current)
        for root in self.roots:
            check_ancestors(root)
            checked_tree(root, preserved_links=self.allowed_links)
        check_ancestors(self.storage)
        checked_tree(self.storage)  # Stored snapshots must contain no links at all.
        for index, root in enumerate(self.roots):
            saved = self.storage / str(index)
            desired = {path.relative_to(saved): path for path in checked_tree(saved)}
            for path in reversed(checked_tree(root, preserved_links=self.allowed_links)):
                if path in self.link_records:
                    continue
                # Recheck at the point of mutation, never rmtree through a junction.
                if is_reparse(path):
                    raise ResetFailure("reset_tree_changed")
                original = desired.get(path.relative_to(root))
                if original is not None:
                    if path.is_dir() and original.is_dir():
                        continue
                    if path.is_file() and original.is_file() and hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(original.read_bytes()).digest():
                        continue
                if path.is_dir() and any(link.is_relative_to(path) for link in self.link_records):
                    continue  # Retain the link's normal parent directory as well.
                path.rmdir() if path.is_dir() else path.unlink()
            for relative, original in desired.items():
                target = root / relative
                check_ancestors(target)
                if original.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                elif not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original, target, follow_symlinks=False)
        if self.manifest() != self.records:
            raise ResetFailure("restored_files_identity_mismatch")


class RegistryBaseline:
    """Only these explicit HKCU preference subtrees; never the full registry."""

    def __init__(self, keys):
        require_guest()
        import winreg

        self.reg = winreg
        self.keys = tuple(keys) + (r"Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32",)
        self.saved = {key: self.read(key) for key in self.keys}

    def read(self, path):
        reg = self.reg
        try:
            handle = reg.OpenKey(reg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            return None
        with handle:
            children, values, _ = reg.QueryInfoKey(handle)
            data = [reg.EnumValue(handle, index) for index in range(values)]
            if any(kind == reg.REG_LINK for _, _, kind in data):
                raise ResetFailure("registry_link_not_supported")
            return {"values": data, "children": {reg.EnumKey(handle, index): self.read(path + "\\" + reg.EnumKey(handle, index)) for index in range(children)}}

    def delete(self, path):
        current = self.read(path)
        if current is None:
            return
        for name in current["children"]:
            self.delete(path + "\\" + name)
        try:
            self.reg.DeleteKey(self.reg.HKEY_CURRENT_USER, path)
        except OSError as error:
            raise ResetFailure("registry_key_delete_failed", details=dict(reset_os_details(error), hive="HKCU", reset_subtree=path, operation="delete_key")) from None

    def write(self, path, data):
        if data is None:
            return
        with self.reg.CreateKey(self.reg.HKEY_CURRENT_USER, path) as handle:
            for name, value, kind in data["values"]:
                self.reg.SetValueEx(handle, name, 0, kind, value)
        for name, child in data["children"].items():
            self.write(path + "\\" + name, child)

    def restore(self):
        require_guest()
        for path, data in self.saved.items():
            try:
                if self.read(path) == data:
                    continue
                self.restore_key(path, data)
                if self.read(path) != data:
                    raise ResetFailure("restored_registry_identity_mismatch")
            except OSError as error:
                raise ResetFailure("registry_baseline_restore_failed", details=dict(reset_os_details(error), hive="HKCU", reset_subtree=path)) from None

    def restore_key(self, path, data):
        current = self.read(path)
        if current == data:
            return
        if data is None:
            self.delete(path)
            return
        if current is None:
            self.write(path, data)
            return
        before = {name: (value, kind) for name, value, kind in current["values"]}
        desired = {name: (value, kind) for name, value, kind in data["values"]}
        if before != desired:
            try:
                with self.reg.OpenKey(self.reg.HKEY_CURRENT_USER, path, 0, self.reg.KEY_SET_VALUE) as handle:
                    for name in before.keys() - desired.keys():
                        self.reg.DeleteValue(handle, name)
                    for name, (value, kind) in desired.items():
                        if before.get(name) != (value, kind):
                            self.reg.SetValueEx(handle, name, 0, kind, value)
            except OSError as error:
                raise ResetFailure("registry_values_restore_failed", details=dict(reset_os_details(error), hive="HKCU", reset_subtree=path, operation="restore_values")) from None
        for name in current["children"].keys() - data["children"].keys():
            self.delete(path + "\\" + name)
        for name, child in data["children"].items():
            self.restore_key(path + "\\" + name, child)


def process_record(process):
    return {"pid": process.pid, "created": process.create_time(), "image": process.exe()}


def stop_verified(record, factory, *, guard=require_guest):
    guard()
    current = factory(record["pid"])
    if (
        current.create_time() != record["created"]
        or current.exe().casefold() != record["image"].casefold()
        or current.username().rsplit("\\", 1)[-1].casefold() != "wdagutilityaccount"
        or record["pid"] == os.getpid()
    ):
        raise ResetFailure("guest_PID_identity_changed")
    current.terminate()
    current.wait(timeout=15)


class GuestProcesses:
    def __init__(self, domain):
        require_guest()
        require_execution_support(domain, retained=True)
        import psutil

        self.psutil = psutil
        controller = psutil.Process()
        self.excluded = {controller.pid, *(p.pid for p in controller.parents())}
        self.since = controller.create_time()
        self.calc = domain == "libreoffice_calc"
        self.calculator = domain == "windows_calc"
        self.paint = domain == "microsoft_paint"
        self.preserved_applications = {}
        self.office_names = {"scalc.exe", "soffice.exe", "soffice.bin", "swriter.exe", "simpress.exe", "sdraw.exe", "sbase.exe", "smath.exe"}
        applications = {
            "notepad": str(Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe").casefold(),
            "chrome": str(Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe").casefold(),
            "msedge": str(Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe").casefold(),
        }
        self.app_images = {applications[domain]} if domain in applications else set()
        self.generic = not self.app_images and not (self.calc or self.calculator or self.paint)
        if self.generic:
            self.since = time.time()
            files = retained_program_files(domain)
            if not files:
                raise ResetFailure("retained_application_not_found", details={"domain": domain})
            for path in files:
                path = Path(path)
                check_ancestors(path)
                if not path.is_absolute() or not path.is_file() or path.stat().st_size == 0:
                    raise ResetFailure("retained_application_program_file_missing", details={"path": str(path)})
                self.app_images.add(str(path).casefold())
        if self.calc:
            self.since = time.time()
            self.app_images = {str(path).casefold() for path in calc_program_files()}
        if self.calculator:
            self.since = time.time()
            # Original Calculator cases require a text file; allow fresh Notepad,
            # but never acquire authority over a pre-existing editor or calculator.
            self.app_images = {str(path).casefold() for path in calculator_program_files()} | {applications["notepad"]}
        if self.paint:
            self.since = time.time()
            self.app_images = {str(path).casefold() for path in paint_program_files()}
        self.calculator_names = {"calc.exe", "calculator.exe", "calculatorapp.exe", "notepad.exe"}
        self.fresh_names = self.office_names if self.calc else self.calculator_names if self.calculator else {"mspaint.exe"} if self.paint else set()
        self.fresh_kind = "office" if self.calc else "calculator" if self.calculator else "paint"
        self.other_apps = set(applications.values()) - self.app_images
        self.helper_images = {
            r"c:\waa_python\python.exe",
            str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe").casefold(),
            str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe").casefold(),
        }
        for folder in os.environ["PYTHONPATH"].split(os.pathsep):
            if re.fullmatch(r"C:\\waa_site_\d+", folder, flags=re.IGNORECASE):
                self.helper_images.add(str(Path(folder) / "playwright/driver/node.exe").casefold())
        self.names = {Path(image).name for image in self.app_images | self.other_apps | self.helper_images}
        if self.calc:
            self.names |= self.office_names
            # No cleanup authority is acquired until an empty Office preflight.
            if self.records():
                raise ResetFailure("preexisting_office_or_helpers")
        if self.calculator:
            self.names |= self.calculator_names
            if self.records():
                raise ResetFailure("preexisting_calculator_or_helpers")
        if self.paint:
            self.names |= self.fresh_names
            if self.records():
                raise ResetFailure("preexisting_paint_or_helpers")

    def records(self):
        require_guest()
        psutil = self.psutil
        records = []
        for process in psutil.process_iter():
            try:
                # Names are only a cheap inspection filter, never kill authority.
                # Avoid querying protected unrelated Windows service tokens.
                if process.pid in self.excluded or process.name().casefold() not in self.names:
                    continue
                if process.name().casefold() in self.fresh_names:
                    if process.username().rsplit("\\", 1)[-1].casefold() != "wdagutilityaccount" or process.exe().casefold() not in self.app_images or process.create_time() < self.since:
                        raise ResetFailure(self.fresh_kind + "_process_not_owned_fresh_verified")
                if process.username().rsplit("\\", 1)[-1].casefold() != "wdagutilityaccount":
                    continue
                image = process.exe().casefold()
                if self.generic and image in self.app_images and process.create_time() < self.since:
                    self.preserved_applications[process.pid] = process_record(process)
                    continue
                if (self.calculator or self.paint) and image in self.helper_images and process.create_time() < self.since:
                    raise ResetFailure("preexisting_" + self.fresh_kind + "_or_helpers")
                if image not in self.app_images | self.other_apps | self.helper_images and process.create_time() >= self.since:
                    raise ResetFailure("guest_process_image_unverified")
                if image in self.other_apps and process.create_time() >= self.since:
                    raise ResetFailure("unexpected_other_app_in_session")
                if image in self.app_images or image in self.helper_images and process.create_time() >= self.since:
                    records.append(process_record(process))
            except psutil.NoSuchProcess:
                continue
        return records

    def close_application(self, image):
        if image not in {Path(path).name.casefold() for path in self.app_images}:
            raise ResetFailure("task_application_cleanup_target_unverified")
        return self.close(application_image=image)

    def close(self, *, preserve_apps=False, application_image=None):
        require_guest()
        stopped = []

        def remaining():
            records = self.records()
            if application_image is not None:
                return [record for record in records if record["image"].casefold() in self.app_images and Path(record["image"]).name.casefold() == application_image]
            return [record for record in records if not preserve_apps or record["image"].casefold() not in self.app_images]

        for _ in range(3):
            records = remaining()
            if not records:
                return stopped
            for record in reversed(records):
                try:
                    stop_verified(record, self.psutil.Process)
                    stopped.append(record)
                except self.psutil.NoSuchProcess:
                    continue
        if remaining():
            raise ResetFailure("guest_processes_not_quiescent")
        return stopped


class AppBaseline:
    def __init__(self, domain, storage):
        require_guest()
        contract = reset_contract(domain)
        roots = [HOME / name for name in USER_FOLDERS]
        # Explicit recent-file state, not the whole AppData or guest home.
        roots += [HOME / r"AppData\Roaming\Microsoft\Windows\Recent"]
        if contract["profile"]:
            roots.append(HOME / contract["profile"])
        self.chrome_alias = HOME / r"AppData\Local\Google\Chrome\User Data" if domain == "chrome" else None
        self.validate_alias()
        clear_guest_clipboard()
        self.files = FileBaseline(HOME, roots, storage, preserve_document_links=True)
        self.files.capture()
        self.registry = RegistryBaseline(contract["registry"])
        payload = self.files.identity + repr(self.registry.saved)
        self.identity = hashlib.sha256(payload.encode()).hexdigest()
        self.scope = {
            "file_roots": [str(root) for root in roots],
            "hkcu_subtrees": list(self.registry.keys),
            "chrome_alias": str(self.chrome_alias) if self.chrome_alias else None,
            "preserved_Documents_junctions": list(self.files.link_records.values()),
            "clipboard": "guest clipboard explicitly empty at baseline and before each case; host redirection disabled",
            "not_restored": ["arbitrary Windows/system state", "remote website/account state", "other applications", "whole VM memory/disk"],
        }

    def validate_alias(self):
        if self.chrome_alias and (not self.chrome_alias.is_junction() or self.chrome_alias.resolve() != HOME / "waa-chrome-profile"):
            raise ResetFailure("chrome_profile_alias_identity_mismatch")

    def restore(self):
        require_guest()
        self.validate_alias()
        try:
            self.files.restore()
        except OSError as error:
            raise ResetFailure("file_baseline_restore_failed", details=reset_os_details(error)) from None
        self.registry.restore()
        clear_guest_clipboard()
        return {"status": "restored", "baseline_id": self.identity, "mode": RESET_MODE}


def clear_guest_clipboard():
    require_guest()
    user = ctypes.WinDLL("user32", use_last_error=True)
    for _ in range(10):
        if user.OpenClipboard(None):
            try:
                if not user.EmptyClipboard():
                    raise ResetFailure("guest_clipboard_clear_failed")
                return
            finally:
                user.CloseClipboard()
        time.sleep(0.1)
    raise ResetFailure("guest_clipboard_unavailable")
