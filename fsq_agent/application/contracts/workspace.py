# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from fsq_agent.application.contracts.doctor import SANDBOX_BACKEND_PLATFORMS, DoctorPlatformResult, SandboxBackend
from fsq_agent.config import Settings
from fsq_agent.models import AndroidDevice, AndroidWorkspaceTarget, IOSDevice, IOSWorkspaceTarget, MacOSWorkspaceTarget, VerificationResult, WebWorkspaceTarget, WindowsWorkspaceTarget


class WorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    current_directory: Path = Field(description="Current directory selected by the calling adapter.")


class WorkspaceResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    current_directory: Path
    workspace: Path


class WorkspaceInitializeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    current_directory: Path
    platform: Literal["android", "web", "windows", "macos", "ios"]
    name: str | None = None
    app_id: str | None = None
    browser_channel: Literal["chromium", "chrome", "chrome-beta", "chrome-dev", "chrome-canary", "msedge", "msedge-beta", "msedge-dev", "msedge-canary"] | None = None
    browser_executable_path: Path | None = None
    app_path: Path | None = None
    window_title_re: str | None = None
    launch_args: str | None = None
    bundle_id: str | None = None
    xcode_org_id: str | None = None
    xcode_signing_id: str | None = None
    updated_wda_bundle_id: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    update_existing: bool = False
    user_config_root: Path | None = None


class WorkspaceInitializeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["initialized", "platform_added", "unchanged", "updated"]
    name: str
    root_path: Path
    platform: Literal["android", "web", "windows", "macos", "ios"]
    driver_status: Literal["ready"]
    browser_executable_path: Path | None = None


class _QuickTestBaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    platform: Literal["android", "web", "windows", "macos", "ios"]
    target_id: str | None = Field(default=None, strict=True, min_length=1, max_length=256)
    user_config_root: Path | None = None

    @model_validator(mode="after")
    def applicable_selection(self):
        if self.target_id is not None:
            if self.platform == "android":
                AndroidDevice(serial=self.target_id, state="device")
            elif self.platform == "ios":
                IOSDevice(udid=self.target_id, name="iOS selection", kind="simulator", state="unknown")
            elif self.platform == "web":
                if self.target_id not in get_args(WebWorkspaceTarget.model_fields["browser_channel"].annotation):
                    raise ValueError("Unsupported browser channel.")
            else:
                raise ValueError("Desktop application identity comes only from the goal.")
        return self


class QuickTestContextRequest(_QuickTestBaseRequest):
    sandbox: SandboxBackend | None = None

    @model_validator(mode="after")
    def validate_sandbox_platform(self):
        if self.sandbox is not None:
            expected_platform = SANDBOX_BACKEND_PLATFORMS[self.sandbox]
            if self.platform != expected_platform:
                raise ValueError(f"--sandbox {self.sandbox} is supported only with --platform {expected_platform}.")
        return self


class QuickTestPrepareRequest(_QuickTestBaseRequest):
    model_config = ConfigDict(hide_input_in_errors=True, revalidate_instances="always")
    goal: str = Field(strict=True, min_length=1, max_length=16000)
    url: str | None = Field(default=None, strict=True, min_length=1)
    launch_args: list[str] | None = None

    @field_validator("launch_args", mode="before")
    @classmethod
    def validate_launch_args(cls, value):
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("Launch arguments must be a list of strings without NUL characters.")  # noqa: TRY004 -- Pydantic must classify boundary failures as validation errors.
        tokens = list(value)
        if any(not isinstance(token, str) or "\0" in token for token in tokens):
            raise ValueError("Launch arguments must be a list of strings without NUL characters.")
        return tokens

    @field_validator("goal")
    @classmethod
    def nonblank_goal(cls, value):
        if not value.strip() or any(ord(char) < 32 and char not in "\r\n\t" for char in value):
            raise ValueError("A current goal is required.")
        return value.strip()

    @model_validator(mode="after")
    def validate_platform_options(self):
        if self.url is not None and self.platform != "web":
            raise ValueError("An explicit starting URL is supported only for Web.")
        if self.launch_args is not None and self.platform != "windows":
            raise ValueError("Launch arguments are supported only for Windows.")
        return self


class QuickTestCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    status: Literal["ready", "unavailable", "error", "pending", "not_applicable"]
    message: str
    action: str = ""


class QuickTestChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    label: str
    selectable: bool
    status: Literal["ready", "unavailable", "error"]
    kind: Literal["simulator", "device"] | None = Field(default=None, exclude_if=lambda value: value is None)
    state: Literal["booted", "shutdown", "connected", "unavailable", "unknown"] | None = Field(default=None, exclude_if=lambda value: value is None)


class QuickTestContextResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    platform: Literal["android", "web", "windows", "macos", "ios"]
    target_id: str | None
    can_start: bool
    choices: tuple[QuickTestChoice, ...]
    checks: tuple[QuickTestCheck, ...]
    diagnosis: DoctorPlatformResult | None = None


class QuickTestPrepareResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    workspace_name: str
    root_path: Path
    platform_revision: str
    target_id: str
    target: AndroidWorkspaceTarget | WebWorkspaceTarget | WindowsWorkspaceTarget | MacOSWorkspaceTarget | IOSWorkspaceTarget
    application: str
    settings: Settings = Field(exclude=True, repr=False)
    requires_web_search_evidence: bool = False
    installation_unverified: bool = Field(default=False, exclude=True)

    @field_serializer("target", when_used="json")
    def _serialize_target(self, value):
        return _quick_test_target_projection(value)


class QuickTestRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    workspace_name: str
    root_path: Path
    platform: Literal["android", "web", "windows", "macos", "ios"]
    platform_revision: str
    target_id: str
    target: AndroidWorkspaceTarget | WebWorkspaceTarget | WindowsWorkspaceTarget | MacOSWorkspaceTarget | IOSWorkspaceTarget
    application: str
    run_id: str | None = None
    status: Literal["success", "failed", "inconclusive", "cancelled", "error"]
    summary: str
    verification: VerificationResult | None = None
    duration_ms: int | None = None
    report_path: Path | None = None
    execution_result_path: Path | None = None
    evidence_manifest_path: Path | None = None
    candidate_case_path: Path | None = None
    case_name: str | None = None
    recording_draft: bool | None = None
    warnings: list[str] = Field(default_factory=list)

    @field_serializer("target", when_used="json")
    def _serialize_target(self, value):
        return _quick_test_target_projection(value)


def _quick_test_target_projection(target):
    # Caller-owned argv is execution context, not an unrestricted public dump.
    return target.model_dump(mode="json", exclude={"launch_args"} if isinstance(target, WindowsWorkspaceTarget) else set())
