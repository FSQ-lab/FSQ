# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Finite process-operation adapters; never execute reference name-based kills."""

from __future__ import annotations

import ast
import math
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rule_support import BlockedRule, optional


@dataclass(frozen=True)
class PythonOperationsPlan:
    command: list[str]
    image: str | None


_BROWSER_CLEANUP_DOMAINS = {
    "taskkill /im chrome.exe /f": "chrome",
    "taskkill /im msedge.exe /f": "msedge",
}


def browser_cleanup_domain(command):
    if not isinstance(command, str):
        return None
    return _BROWSER_CLEANUP_DOMAINS.get(command.strip().casefold())


def chrome_cleanup(command):
    return browser_cleanup_domain(command) == "chrome"


def _literal_arguments(call):
    if call.keywords:
        return None
    try:
        return [ast.literal_eval(value) for value in call.args]
    except (ValueError, TypeError):
        return None


def _cleanup_image(call):
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name) or (call.func.value.id, call.func.attr) != ("subprocess", "call"):
        return None
    arguments = _literal_arguments(call)
    if arguments is None or len(arguments) != 1:
        return None
    value = arguments[0]
    tokens = shlex.split(value, posix=False) if isinstance(value, str) else value
    if not isinstance(tokens, list) or not all(isinstance(token, str) for token in tokens) or len(tokens) != 4 or tokens[0].casefold() not in {"taskkill", "taskkill.exe"}:
        return None
    options = [token.casefold() for token in tokens[1:]]
    image = options[2] if options[:2] == ["/f", "/im"] else options[1] if options[0] == "/im" and options[2] == "/f" else None
    return image if image and re.fullmatch(r"[a-z0-9_.-]+\.exe", image) else None


def _safe_prefix_call(call, imports, images):
    if not isinstance(call, ast.Call):
        return False
    if isinstance(call.func, ast.Name) and call.func.id == "print" and not call.keywords and len(call.args) == 1:
        inner = call.args[0]
        return (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id == "type"
            and not inner.keywords
            and len(inner.args) == 1
            and isinstance(inner.args[0], ast.Name)
            and inner.args[0].id in images
        )
    arguments = _literal_arguments(call)
    if arguments is None or not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
        return False
    module, action = call.func.value.id, call.func.attr
    if module in images:
        return action == "save" and len(arguments) == 1 and isinstance(arguments[0], str) and bool(arguments[0])
    if module not in imports:
        return False
    if module == "time" and action == "sleep":
        return len(arguments) == 1 and type(arguments[0]) in {int, float} and 0 <= arguments[0] <= 120 and math.isfinite(arguments[0])
    if module != "pyautogui":
        return False
    if action == "screenshot":
        return not arguments
    if action == "hotkey":
        return arguments in [["ctrl", "s"], ["ctrl", "shift", "s"], ["ctrl", "a"]]
    if action in {"typewrite", "write"}:
        return len(arguments) == 1 and isinstance(arguments[0], str)
    if action == "press":
        return len(arguments) == 1 and isinstance(arguments[0], str) and arguments[0] in {"enter", "esc", "tab"}
    return False


def python_operations_plan(command):
    """Recognize finite save/screenshot operations and optional bound process cleanup."""
    if (
        not isinstance(command, list)
        or len(command) != 3
        or not isinstance(command[0], str)
        or command[0].casefold() not in {"python", "python.exe"}
        or command[1] != "-c"
        or not isinstance(command[2], str)
    ):
        return None
    if len(command[2]) > 65536:
        return None
    try:
        tree = ast.parse(command[2])
    except SyntaxError:
        return None
    if not tree.body or len(tree.body) > 64:
        return None
    try:
        image = _cleanup_image(tree.body[-1].value) if isinstance(tree.body[-1], ast.Expr) else None
    except ValueError:
        return None
    operations = tree.body[:-1] if image is not None else tree.body
    imports, images = set(), set()
    for statement in operations:
        if isinstance(statement, ast.Import):
            if any(alias.name not in {"pyautogui", "time", "subprocess"} or alias.asname for alias in statement.names):
                return None
            imports.update(alias.name for alias in statement.names)
        elif isinstance(statement, ast.ImportFrom):
            if statement.module != "PIL" or statement.level or len(statement.names) != 1 or statement.names[0].name != "Image" or statement.names[0].asname:
                return None
        elif isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name) or not _safe_prefix_call(statement.value, imports, images):
                return None
            name = statement.targets[0].id
            if name.startswith("_") or name in {"pyautogui", "time", "subprocess", "Image", "print", "type"}:
                return None
            if not isinstance(statement.value.func, ast.Attribute) or (statement.value.func.value.id, statement.value.func.attr) != ("pyautogui", "screenshot"):
                return None
            images.add(name)
        elif not isinstance(statement, ast.Expr) or not _safe_prefix_call(statement.value, imports, images):
            return None
    if image is not None and "subprocess" not in imports:
        return None
    safe = ast.unparse(ast.Module(body=operations, type_ignores=[]))
    return PythonOperationsPlan([command[0], "-c", safe], image)


def python_cleanup_plan(command):
    plan = python_operations_plan(command)
    return plan if plan is not None and plan.image is not None else None


def required_task_images(config):
    evaluator = config.get("evaluator", {})
    commands = [step["parameters"].get("command") for step in config.get("config", []) + evaluator.get("postconfig", [])]
    for stage in ("result", "expected"):
        getters = evaluator.get(stage, [])
        for getter in getters if isinstance(getters, list) else [getters]:
            if getter and getter.get("type") == "vm_command_line":
                commands.append(getter.get("command"))
    return sorted({plan.image for command in commands if (plan := python_cleanup_plan(command)) is not None and plan.image is not None})


def paint_launch_supported(command):
    try:
        tokens = shlex.split(command, posix=False) if isinstance(command, str) else command
    except ValueError:
        return False
    return isinstance(tokens, list) and len(tokens) == 1 and isinstance(tokens[0], str) and Path(tokens[0].strip('"')).name.casefold() in {"mspaint", "mspaint.exe"}


def require_task_owner(owner, targets):
    images = getattr(owner, "app_images", None)
    if not isinstance(images, (set, frozenset)) or not callable(getattr(owner, "close_application", None)):
        raise BlockedRule("task_process_cleanup_owner_required", "protocol")
    if not set(targets) <= {Path(image).name.casefold() for image in images}:
        raise BlockedRule("process_cleanup_target_outside_task", "protocol")


def supported(command):
    return isinstance(command, list) and all(isinstance(part, str) for part in command) and [part.lower() for part in command] == ["powershell", "-command", "stop-process", "-name", "vlc"]


def stop_vlc(command, guard):
    guard()
    if not supported(command):
        raise BlockedRule("standalone_Stop-Process_is_not_a_Windows_executable", "environment")
    psutil = optional("psutil")
    verified = []
    for process in psutil.process_iter():
        try:
            if process.name().lower() != "vlc.exe":
                continue
            owner = process.username().rsplit("\\", 1)[-1].lower()
            if owner != "wdagutilityaccount" or Path(process.exe()).name.lower() != "vlc.exe":
                raise BlockedRule("guest_process_ownership_unverified", "protocol")
            verified.append((process.pid, process.create_time()))
        except psutil.NoSuchProcess:
            continue
    for pid, created in verified:
        try:
            current = psutil.Process(pid)
            if current.create_time() != created or current.name().lower() != "vlc.exe" or current.username().rsplit("\\", 1)[-1].lower() != "wdagutilityaccount":
                raise BlockedRule("guest_PID_identity_changed", "protocol")
            # Only an explicitly revalidated guest PID is terminated; never execute -Name.
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Stop-Process -Id {int(pid)}"], check=True, capture_output=True, timeout=30)
        except psutil.NoSuchProcess:
            continue
