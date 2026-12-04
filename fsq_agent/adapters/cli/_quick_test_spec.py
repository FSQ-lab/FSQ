# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from fsq_agent.application import (
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    QuickTestSandboxSpec,
    QuickTestSpec,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fsq_agent.config import ProjectConfig

_MAX_SPEC_BYTES = 256 * 1024


def load_quick_test_spec(spec_source: str, *, current_directory: Path) -> QuickTestSpec:
    """Load and strictly validate a QuickTestSpec from '-' (stdin) or a JSON/YAML file path."""
    raw_text: str
    if spec_source == "-":
        raw_text = sys.stdin.read(_MAX_SPEC_BYTES + 1)
        if len(raw_text.encode("utf-8", errors="ignore")) > _MAX_SPEC_BYTES:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Quick Test --spec stdin payload exceeds maximum allowed size (256 KiB).",
                action="Provide a compact QuickTestSpec JSON or YAML document.",
            )
    else:
        candidate = Path(spec_source)
        resolved = candidate if candidate.is_absolute() else (current_directory / candidate)
        if not resolved.is_file():
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_NOT_FOUND,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Quick Test spec file not found: {spec_source}",
                action="Provide an existing JSON or YAML file path, or '-' to read from stdin.",
            )
        try:
            raw_bytes = resolved.read_bytes()
        except OSError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Unable to read Quick Test spec file: {spec_source}",
                action="Verify file permissions and retry.",
            ) from exc
        if len(raw_bytes) > _MAX_SPEC_BYTES:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Quick Test --spec file exceeds maximum allowed size (256 KiB).",
                action="Provide a compact QuickTestSpec JSON or YAML document.",
            )
        try:
            raw_text = raw_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Quick Test spec file is not valid UTF-8: {spec_source}",
                action="Save the spec file as UTF-8 and retry.",
            ) from exc

    stripped = raw_text.strip()
    if not stripped:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Quick Test --spec input is empty.",
            action="Provide a non-empty JSON or YAML QuickTestSpec object.",
        )

    parsed: object
    try:
        parsed = json.loads(stripped)
    except ValueError:
        try:
            parsed = yaml.safe_load(stripped)
        except yaml.YAMLError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Quick Test --spec input is not valid JSON or YAML.",
                action="Fix the JSON/YAML syntax and retry.",
            ) from exc

    if not isinstance(parsed, dict):
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Quick Test --spec document must be a JSON/YAML object.",
            action="Provide a mapping with QuickTestSpec fields (platform, goal, target, sandbox, save_case).",
        )

    try:
        return QuickTestSpec.model_validate(parsed)
    except ValidationError as exc:
        fields = [".".join(str(part) for part in item["loc"]) for item in exc.errors(include_input=False)]
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Quick Test --spec failed schema validation.",
            action="Remove unknown fields and ensure all QuickTestSpec values match the schema.",
            details={"fields": fields},
        ) from exc


def _check_conflict(field_label: str, cli_value: object, spec_value: object) -> None:
    if cli_value is not None and spec_value is not None and cli_value != spec_value:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"Conflicting values supplied for {field_label} via CLI option and --spec.",
            action=f"Supply {field_label} in either the CLI option or --spec, or make both values identical.",
            details={"field": field_label},
        )


def _validate_spec_windows_target_options(spec: QuickTestSpec | None, *, platform: str | None) -> tuple[list[str], str | None]:
    launch_args = list(spec.target.launch_args) if (spec is not None and spec.target is not None) else []
    window_title_re = spec.target.window_title_re if (spec is not None and spec.target is not None) else None
    if (launch_args or window_title_re is not None) and platform is not None and platform != "windows":
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Quick Test --spec fields 'target.launch_args' and 'target.window_title_re' are supported only for Windows.",
            action="Omit target.launch_args / target.window_title_re or target the Windows platform.",
        )
    if window_title_re is not None:
        try:
            re.compile(window_title_re)
        except re.error as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Invalid target.window_title_re regular expression: {exc}",
                action="Provide a valid Python regular expression in target.window_title_re.",
            ) from exc
    return launch_args, window_title_re


def merge_quick_test_run_inputs(
    *,
    spec: QuickTestSpec | None,
    platform: str | None,
    goal: str | None,
    app: str | None,
    target_id: str | None,
    url: str | None,
    launch_args: Sequence[str] = (),
    sandbox: str | None,
    save_case: str | bool | None,
    project_config: ProjectConfig | None,
) -> dict[str, object]:
    """Merge CLI flags, --spec, and optional fsq.yaml with conflict checks and 3-tier precedence."""
    spec_platform = spec.platform if spec is not None else None
    _check_conflict("--platform / spec.platform", platform, spec_platform)
    resolved_platform = platform or spec_platform
    if not resolved_platform:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Missing required option '--platform' (or 'platform' in --spec).",
            action="Supply --platform android|web|windows|macos|ios or include 'platform' in --spec.",
        )

    spec_goal = spec.goal if spec is not None else None
    _check_conflict("--goal / spec.goal", goal, spec_goal)
    resolved_goal = goal or spec_goal
    if not resolved_goal:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Missing required option '--goal' (or 'goal' in --spec).",
            action="Supply --goal TEXT or include 'goal' in --spec.",
        )
    if spec is not None and spec.acceptance_criteria:
        criteria_lines = "\n".join(f"- {item}" for item in spec.acceptance_criteria)
        resolved_goal = f"{resolved_goal}\n\nAcceptance criteria:\n{criteria_lines}"

    spec_launch_args, window_title_re = _validate_spec_windows_target_options(spec, platform=resolved_platform)
    cli_launch_args = list(launch_args)
    if cli_launch_args:
        if resolved_platform != "windows":
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Option '--launch-arg' is supported only for Windows.",
                action="Omit --launch-arg or select --platform windows.",
            )
        if spec_launch_args and spec_launch_args != cli_launch_args:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Conflicting values for --launch-arg / spec.target.launch_args.",
                action="Supply launch arguments either via --launch-arg or in --spec, or provide identical values.",
            )
        resolved_launch_args = cli_launch_args
    else:
        resolved_launch_args = spec_launch_args
    spec_app = (spec.target.app_path or spec.target.app_id) if (spec is not None and spec.target is not None) else None
    _check_conflict("--app / spec.target", app, spec_app)
    resolved_app = app if app is not None else spec_app

    spec_device = spec.target.device_id if (spec is not None and spec.target is not None) else None
    _check_conflict("--target-id / spec.target.device_id", target_id, spec_device)
    resolved_target_id = target_id if target_id is not None else spec_device

    spec_url = spec.target.url if (spec is not None and spec.target is not None) else None
    _check_conflict("--url / spec.target.url", url, spec_url)
    resolved_url = url if url is not None else spec_url

    spec_save = spec.save_case if spec is not None else None
    _check_conflict("--save / spec.save_case", save_case, spec_save)
    resolved_save_case = save_case if save_case is not None else spec_save

    normalized_cli_sandbox = sandbox.lower() if sandbox is not None else None
    spec_sandbox_obj: QuickTestSandboxSpec | None = spec.sandbox if spec is not None else None
    spec_sandbox_backend = spec_sandbox_obj.backend if spec_sandbox_obj is not None else None
    _check_conflict("--sandbox / spec.sandbox.backend", normalized_cli_sandbox, spec_sandbox_backend)

    resolved_sandbox_backend = normalized_cli_sandbox or spec_sandbox_backend
    if resolved_sandbox_backend is None and project_config is not None:
        platform_cfg = project_config.platform_config(resolved_platform)  # type: ignore[arg-type]
        if platform_cfg is not None and platform_cfg.sandbox is not None:
            resolved_sandbox_backend = platform_cfg.sandbox

    resolved_sandbox_spec: QuickTestSandboxSpec | None = spec_sandbox_obj
    if resolved_sandbox_spec is None and resolved_sandbox_backend is not None:
        resolved_sandbox_spec = QuickTestSandboxSpec(backend=resolved_sandbox_backend)  # type: ignore[arg-type]

    return {
        "platform": resolved_platform,
        "goal": resolved_goal,
        "app": resolved_app,
        "target_id": resolved_target_id,
        "url": resolved_url,
        "launch_args": resolved_launch_args,
        "window_title_re": window_title_re,
        "save_case": resolved_save_case,
        "sandbox_backend": resolved_sandbox_backend,
        "sandbox_spec": resolved_sandbox_spec,
    }


def merge_quick_test_replay_inputs(
    *,
    spec: QuickTestSpec | None,
    case_platform: str | None,
    app: str | None,
    device: str | None,
    url: str | None,
    sandbox: str | None,
    project_config: ProjectConfig | None,
) -> dict[str, object]:
    """Merge CLI flags, --spec, and optional fsq.yaml for quick-test replay."""
    if spec is not None and spec.platform is not None and case_platform is not None and spec.platform != case_platform:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"Spec platform '{spec.platform}' does not match Case platform '{case_platform}'.",
            action="Omit 'platform' from --spec or match the Case header platform.",
            details={"spec_platform": spec.platform, "case_platform": case_platform},
        )

    effective_platform = case_platform or (spec.platform if spec is not None else None)
    launch_args, window_title_re = _validate_spec_windows_target_options(spec, platform=effective_platform)
    spec_app = (spec.target.app_path or spec.target.app_id) if (spec is not None and spec.target is not None) else None
    _check_conflict("--app / spec.target", app, spec_app)
    resolved_app = app if app is not None else spec_app

    spec_device = spec.target.device_id if (spec is not None and spec.target is not None) else None
    _check_conflict("--device / spec.target.device_id", device, spec_device)
    resolved_device = device if device is not None else spec_device

    spec_url = spec.target.url if (spec is not None and spec.target is not None) else None
    _check_conflict("--url / spec.target.url", url, spec_url)
    resolved_url = url if url is not None else spec_url

    normalized_cli_sandbox = sandbox.lower() if sandbox is not None else None
    spec_sandbox_obj: QuickTestSandboxSpec | None = spec.sandbox if spec is not None else None
    spec_sandbox_backend = spec_sandbox_obj.backend if spec_sandbox_obj is not None else None
    _check_conflict("--sandbox / spec.sandbox.backend", normalized_cli_sandbox, spec_sandbox_backend)

    resolved_sandbox_backend = normalized_cli_sandbox or spec_sandbox_backend
    if resolved_sandbox_backend is None and project_config is not None and case_platform is not None:
        platform_cfg = project_config.platform_config(case_platform)  # type: ignore[arg-type]
        if platform_cfg is not None and platform_cfg.sandbox is not None:
            resolved_sandbox_backend = platform_cfg.sandbox

    resolved_sandbox_spec: QuickTestSandboxSpec | None = spec_sandbox_obj
    if resolved_sandbox_spec is None and resolved_sandbox_backend is not None:
        resolved_sandbox_spec = QuickTestSandboxSpec(backend=resolved_sandbox_backend)  # type: ignore[arg-type]

    return {
        "app": resolved_app,
        "device": resolved_device,
        "url": resolved_url,
        "launch_args": launch_args,
        "window_title_re": window_title_re,
        "sandbox_backend": resolved_sandbox_backend,
        "sandbox_spec": resolved_sandbox_spec,
    }
