# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import json
import sys
import tempfile
import webbrowser
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import IntEnum
from importlib import metadata as importlib_metadata
from math import isfinite
from pathlib import Path
from typing import Literal

import click
from pydantic import ValidationError

from fsq_agent.adapters.control_plane import ControlPlaneServerOptions, run_control_plane
from fsq_agent.application import (
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    CaseCreateRequest,
    CaseFormatBatchRequest,
    CaseFormatRequest,
    CaseTestRequest,
    CodingAgentInstallRequest,
    DoctorRequest,
    ExportRunReportRequest,
    GenerateRunHtmlRequest,
    ListRunsRequest,
    QuickTestContextRequest,
    QuickTestPrepareRequest,
    QuickTestSuiteReplayRequest,
    ReadRunLogsRequest,
    ShowRunRequest,
    WorkspaceInitializeRequest,
    WorkspaceRequest,
    build_quick_test_error_diagnosis,
    build_quick_test_run_diagnosis,
    complete_github_configuration,
    configure_azure_openai,
    configure_deepseek,
    configure_google_gemini,
    configure_kimi,
    configure_openai,
    create_case,
    diagnose_workspace,
    discover_quick_test_suite_cases,
    event_record,
    export_run_report,
    format_case,
    format_cases,
    generate_run_html,
    get_quick_test_context,
    initialize_workspace,
    install_coding_agent,
    list_deepseek_models,
    list_google_gemini_models,
    list_kimi_models,
    list_openai_models,
    list_runs,
    normalize_application_error,
    promote_recorded_quick_test_candidate,
    provider_status,
    read_run_logs,
    replay_quick_test_suite,
    request_github_device_code,
    require_initialized_workspace,
    result_record,
    run_quick_test,
    show_run,
    test_case,
)
from fsq_agent.config import load_project_config
from fsq_agent.models import ConfigurationError

from ._composition import create_case_agent
from ._quick_test_spec import load_quick_test_spec, merge_quick_test_replay_inputs, merge_quick_test_run_inputs
from ._sandbox_cli import make_sandbox_group
from ._windows_sandbox import (
    SandboxCommandSpec,
    _is_windows_preset_id,
    describe_windows_exit_code,
    ensure_sandbox_platform_supported,
    execute_in_windows_sandbox,
    extract_safe_stderr_exception_type,
    reconcile_managed_windows_sandbox,
)

PLATFORMS = click.Choice(["android", "web", "windows", "macos", "ios"])
SANDBOX_BACKENDS = click.Choice(["wsb"], case_sensitive=False)
OUTPUTS = click.Choice(["human", "json", "jsonl"])
RUN_STATUSES = click.Choice(["preparing", "running", "finalizing", "success", "failed", "inconclusive", "cancelled", "error", "interrupted"])
_DEFER_CASE_PUBLICATION: ContextVar[bool] = ContextVar("defer_sandbox_case_publication", default=False)


class ExitCode(IntEnum):
    SUCCESS = 0
    CASE_FAILED = 1
    USAGE = 2
    WORKSPACE = 3
    UNAVAILABLE = 4
    INTERNAL = 5
    INTERRUPTED = 130


_VALID_CLI_EXIT_CODES: frozenset[int] = frozenset(int(code) for code in ExitCode)
_EXIT_CODE_LABELS: dict[int, str] = {
    int(ExitCode.SUCCESS): "success",
    int(ExitCode.CASE_FAILED): "case_failed",
    int(ExitCode.USAGE): "usage",
    int(ExitCode.WORKSPACE): "workspace",
    int(ExitCode.UNAVAILABLE): "unavailable",
    int(ExitCode.INTERNAL): "internal",
    int(ExitCode.INTERRUPTED): "interrupted",
}


def _normalize_cli_exit_code(exit_code: int, fallback: ExitCode) -> int:
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code in _VALID_CLI_EXIT_CODES:
        return exit_code
    return int(fallback)


def _exit_code_label(exit_code: int) -> str:
    return _EXIT_CODE_LABELS.get(exit_code, "error")


class ProtocolGroup(click.Group):
    def main(self, args=None, prog_name=None, complete_var=None, standalone_mode=True, **extra):
        invocation_args = list(args) if args is not None else sys.argv[1:]
        extra_obj = extra.get("obj")
        if isinstance(extra_obj, dict):
            extra_obj.setdefault("_invocation_args", invocation_args)
        else:
            extra["obj"] = {"_invocation_args": invocation_args}
        try:
            result = super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                **extra,
            )
        except (KeyboardInterrupt, click.Abort) as exc:
            if standalone_mode:
                raise SystemExit(ExitCode.INTERRUPTED) from exc
            raise click.exceptions.Exit(ExitCode.INTERRUPTED) from exc
        except click.ClickException as exc:
            output = _requested_output(invocation_args)
            if output == "human":
                if standalone_mode:
                    exc.show()
                    raise SystemExit(exc.exit_code) from exc
                raise
            error = ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=exc.format_message(),
                action="Run the command with --help and correct its arguments.",
            )
            op = _requested_operation(invocation_args)
            click.echo(json.dumps(_error_record_with_diagnosis(error, operation=op), ensure_ascii=False))
            if standalone_mode:
                raise SystemExit(ExitCode.USAGE) from exc
            raise click.exceptions.Exit(ExitCode.USAGE) from exc
        except ValidationError as exc:
            error = ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Command arguments are invalid.",
                action="Check the documented argument limits and required fields.",
                details={"fields": [".".join(str(part) for part in item["loc"]) for item in exc.errors(include_input=False)]},
            )
            return _top_level_error(error, _requested_output(invocation_args), _requested_operation(invocation_args), standalone_mode)
        except ApplicationError as exc:
            return _top_level_error(
                exc,
                _requested_output(invocation_args),
                _requested_operation(invocation_args),
                standalone_mode,
            )
        except Exception as exc:  # noqa: BLE001 - outermost transport boundary.
            return _top_level_error(
                normalize_application_error(exc),
                _requested_output(invocation_args),
                _requested_operation(invocation_args),
                standalone_mode,
            )
        else:
            return _finish_invocation(result, standalone_mode)


def _case_exit_code(status: str) -> ExitCode:
    if status == "cancelled":
        return ExitCode.INTERRUPTED
    if status == "error":
        return ExitCode.INTERNAL
    return ExitCode.CASE_FAILED


def _requested_output(args: list[str] | None) -> str:
    values = args or []
    if "--json" in values and "format" in values:
        return "json"
    if "--json" in values and _requested_operation(values) in {"sandbox.status", "sandbox.stop"}:
        return "json"
    for index, value in enumerate(values):
        if value == "--output" and index + 1 < len(values):
            return values[index + 1] if values[index + 1] in {"human", "json", "jsonl"} else "human"
        if value.startswith("--output="):
            output = value.partition("=")[2]
            return output if output in {"human", "json", "jsonl"} else "human"
        if not value.startswith("-"):
            break
    return "human"


def _requested_operation(args: list[str] | None) -> str:
    values = args or []
    positional: list[str] = []
    skip_next = False
    for value in values:
        if skip_next:
            skip_next = False
            continue
        if value == "--output":
            skip_next = True
            continue
        if value.startswith("-"):
            continue
        positional.append(value)
    if not positional:
        return "fsq"
    if positional[0] in {"case", "providers", "runs", "quick-test", "sandbox"} and len(positional) > 1:
        return ".".join(positional[:2])
    return positional[0]


def _finish_invocation(result: object, standalone_mode: bool) -> object:
    if standalone_mode and isinstance(result, int) and result != 0:
        raise SystemExit(result)
    return result


def _error_record_with_diagnosis(error: ApplicationError, *, operation: str) -> dict[str, object]:
    record = error.to_record(operation=operation)
    if operation in {"quick-test.run", "quick-test.replay"}:
        record["diagnosis"] = build_quick_test_error_diagnosis(error).model_dump(mode="json")
    return record


def _top_level_error(error: ApplicationError, output: str, operation: str, standalone_mode: bool) -> None:
    exit_code = int(_error_exit_code(error))
    if output == "human":
        _emit_human_error(error, exit_code)
    else:
        click.echo(json.dumps(_error_record_with_diagnosis(error, operation=operation), ensure_ascii=False, default=str))
    if standalone_mode:
        raise SystemExit(exit_code) from error
    raise click.exceptions.Exit(exit_code) from error


def _distribution_version() -> str:
    try:
        return importlib_metadata.version("fsq-agent")
    except importlib_metadata.PackageNotFoundError:
        return "unknown"


def _emit_version(context: click.Context, _param: click.Parameter, value: bool) -> None:
    if not value or context.resilient_parsing:
        return
    resolved_version = _distribution_version()
    invocation_args = context.obj.get("_invocation_args") if isinstance(context.obj, dict) else None
    output = _requested_output(invocation_args if isinstance(invocation_args, list) else sys.argv[1:])
    if output == "human":
        prog_name = context.info_name or "fsq"
        click.echo(f"{prog_name} {resolved_version}")
    else:
        click.echo(
            json.dumps(
                result_record({"version": resolved_version}, operation="version", status="success"),
                ensure_ascii=False,
                default=str,
            )
        )
    context.exit(ExitCode.SUCCESS)


@click.group(cls=ProtocolGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--version",
    "-V",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_emit_version,
    help="Show the installed FSQ version and exit.",
)
@click.option("--output", "output_format", type=OUTPUTS, default="human", show_default=True, help="Select human, JSON, or JSONL output format.")
@click.option("--non-interactive", is_flag=True, default=False, help="Reject flows that require terminal prompts or interactive sign-in.")
@click.pass_context
def main(context: click.Context, output_format: str, non_interactive: bool) -> None:
    """FSQ automated UI testing CLI."""
    context.ensure_object(dict)
    context.obj.update(output=output_format, non_interactive=non_interactive)


@main.command()
@click.option("--platform", type=PLATFORMS, default=None, help="Platform to initialize or update in the Workspace.")
@click.option("--agent", type=click.Choice(["skill"]), default=None, help="Install the project-local host-neutral FSQ Agent Skill.")
@click.option("--no-overwrite", is_flag=True, default=False, help="Skip existing managed files when installing a Coding Agent integration.")
@click.option("--name", default=None, help="Explicit Workspace name to create or reuse.")
@click.option("--app-id", default=None, help="Android application package ID (--platform android).")
@click.option(
    "--browser-channel",
    type=click.Choice(["chromium", "chrome", "chrome-beta", "chrome-dev", "chrome-canary", "msedge", "msedge-beta", "msedge-dev", "msedge-canary"]),
    default=None,
    help="Browser channel to use (--platform web).",
)
@click.option("--browser-executable-path", type=click.Path(path_type=Path, dir_okay=False), default=None, help="Explicit browser executable path (--platform web).")
@click.option("--app-path", type=click.Path(path_type=Path), default=None, help="Application executable or bundle path (Windows, macOS, or iOS).")
@click.option("--window-title-re", default=None, help="Regular expression matching the target window title (--platform windows).")
@click.option("--launch-args", default=None, help="Additional launch arguments for the Windows application (--platform windows).")
@click.option("--bundle-id", default=None, help="Application bundle identifier (macOS or iOS).")
@click.option("--xcode-org-id", default=None, help="Xcode development team ID for physical iOS device signing (--platform ios).")
@click.option("--xcode-signing-id", default=None, help="Xcode code-signing identity for physical iOS devices (--platform ios).")
@click.option("--updated-wda-bundle-id", default=None, help="Custom WebDriverAgent bundle ID for physical iOS devices (--platform ios).")
@click.option("--env", "env_values", multiple=True, metavar="NAME=VALUE", help="Workspace runtime secret in NAME=VALUE form (repeatable).")
@click.option("--update-existing", is_flag=True, default=False, help="Update an existing platform configuration in the Workspace.")
@click.pass_context
def init(
    context: click.Context,
    platform: str | None,
    agent: str | None,
    no_overwrite: bool,
    name: str | None,
    app_id: str | None,
    browser_channel: str | None,
    browser_executable_path: Path | None,
    app_path: Path | None,
    window_title_re: str | None,
    launch_args: str | None,
    bundle_id: str | None,
    xcode_org_id: str | None,
    xcode_signing_id: str | None,
    updated_wda_bundle_id: str | None,
    env_values: tuple[str, ...],
    update_existing: bool,
) -> None:
    """Initialize a Workspace platform, a Coding Agent integration, or both."""
    if platform is None and agent is None:
        raise click.UsageError("At least one of --platform or --agent is required.")
    platform_values = (
        name,
        app_id,
        browser_channel,
        browser_executable_path,
        app_path,
        window_title_re,
        launch_args,
        bundle_id,
        xcode_org_id,
        xcode_signing_id,
        updated_wda_bundle_id,
    )
    if platform is None and (any(value is not None for value in platform_values) or env_values or update_existing):
        raise click.UsageError("Workspace and platform options require --platform.")
    if agent is None and no_overwrite:
        raise click.UsageError("--no-overwrite requires --agent.")
    env: dict[str, str] = {}
    for value in env_values:
        key, separator, secret = value.partition("=")
        if not separator or not key or not secret:
            raise click.UsageError("Each --env must use non-empty NAME=VALUE syntax.")
        if key in env:
            raise click.UsageError("Each --env name may be supplied only once.")
        env[key] = secret
    current_directory = Path.cwd()
    workspace = None
    if platform is not None:
        if context.obj["output"] == "human":
            click.echo("Deprecated: `fsq init --platform` is deprecated for new projects; use zero-Workspace `fsq quick-test run/replay` with optional `fsq.yaml`.", err=True)
        workspace = initialize_workspace(
            WorkspaceInitializeRequest(
                current_directory=current_directory,
                platform=platform,
                name=name,
                app_id=app_id,
                browser_channel=browser_channel,
                browser_executable_path=browser_executable_path,
                app_path=app_path,
                window_title_re=window_title_re,
                launch_args=launch_args,
                bundle_id=bundle_id,
                xcode_org_id=xcode_org_id,
                xcode_signing_id=xcode_signing_id,
                updated_wda_bundle_id=updated_wda_bundle_id,
                env=env,
                update_existing=update_existing,
            )
        )
    coding_agent = None
    if agent is not None:
        try:
            coding_agent = install_coding_agent(
                CodingAgentInstallRequest(
                    project_directory=current_directory,
                    agent=agent,
                    workspace_root=workspace.root_path if workspace is not None else current_directory / "workspace",
                    no_overwrite=no_overwrite,
                )
            )
        except ApplicationError as exc:
            if workspace is None:
                raise
            raise ApplicationError(
                code=exc.code,
                category=exc.category,
                message=f"Workspace initialization completed, but Coding Agent integration installation failed: {exc.message}",
                action=exc.action,
                details={**exc.details, "workspace_status": workspace.status, "workspace_root": str(workspace.root_path)},
            ) from exc
    if context.obj["output"] == "human":
        if workspace is not None:
            click.echo(f"Workspace {workspace.name} {workspace.status}: {workspace.platform} at {workspace.root_path}")
            if workspace.browser_executable_path is not None:
                click.echo(f"Browser: {workspace.browser_executable_path}")
        if coding_agent is not None:
            click.echo(f"Coding Agent {coding_agent.agent}: {coding_agent.project_directory}")
            for item in coding_agent.files:
                click.echo(f"{item.status}: {item.path}")
                if item.backup_path is not None:
                    click.echo(f"backup: {item.backup_path}")
    else:
        if workspace is not None and coding_agent is not None:
            result = {"workspace": workspace.model_dump(mode="json"), "coding_agent": coding_agent.model_dump(mode="json")}
        elif workspace is not None:
            result = workspace.model_dump(mode="json")
        else:
            result = coding_agent.model_dump(mode="json")
        _emit_terminal(context, result)


@main.command()
@click.option("--platform", type=PLATFORMS, default=None, help="Diagnose a single platform without requiring a Workspace.")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Include read-only sandbox backend readiness checks (for example: wsb).")
@click.pass_context
def doctor(context: click.Context, platform: str | None, sandbox: str | None) -> None:
    """Diagnose readiness; with --sandbox wsb, also reconcile expired FSQ-managed state."""
    normalized_sandbox = sandbox.lower() if sandbox is not None else None
    maintenance_warning = reconcile_managed_windows_sandbox() if normalized_sandbox == "wsb" and platform in {None, "windows"} else None
    result = diagnose_workspace(DoctorRequest(current_directory=Path.cwd(), platform=platform, sandbox=normalized_sandbox))  # type: ignore[arg-type]
    if maintenance_warning is not None:
        result = result.model_copy(update={"warnings": (*result.warnings, maintenance_warning)})
    if context.obj["output"] == "human":
        _render_doctor(result)
    else:
        _emit_terminal(context, result.model_dump(mode="json"))
    if result.status == "unavailable":
        raise click.exceptions.Exit(ExitCode.UNAVAILABLE)


@main.group(name="case")
def case_group() -> None:
    """Create, run, and format FSQ Cases."""


@main.group(name="quick-test")
def quick_test_group() -> None:
    """Verify a goal without project Workspace setup or an HTTP service."""


@quick_test_group.command(name="context")
@click.option("--platform", type=PLATFORMS, required=True, help="Target platform to inspect.")
@click.option("--target-id", default=None, help="Exact Android serial, iOS UDID, or Web browser channel.")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Include read-only sandbox backend readiness checks (wsb: --platform windows only).")
@click.pass_context
def quick_test_context(context: click.Context, platform: str, target_id: str | None, sandbox: str | None) -> None:
    """Discover Quick Test readiness and available targets without executing a test."""
    normalized_sandbox = sandbox.lower() if sandbox is not None else None
    ensure_sandbox_platform_supported(sandbox=normalized_sandbox, platform=platform)  # type: ignore[arg-type]
    result = get_quick_test_context(QuickTestContextRequest(platform=platform, target_id=target_id, sandbox=normalized_sandbox))  # type: ignore[arg-type]
    _emit_terminal(context, result.model_dump(mode="json"))
    if not result.can_start:
        raise click.exceptions.Exit(ExitCode.UNAVAILABLE)


@quick_test_group.command(name="run")
@click.option("--platform", type=PLATFORMS, default=None, help="Target platform for execution (required unless provided in --spec).")
@click.option("--goal", default=None, help="Natural-language goal and expected outcome to verify (required unless provided in --spec).")
@click.option("--app", default=None, help="Explicit application target: Windows preset ID, package/bundle ID, or executable path (not valid on Web).")
@click.option("--target-id", default=None, help="Exact Android serial, iOS UDID, or Web browser channel.")
@click.option("--url", default=None, help="Exact HTTP(S) starting address (Web only).")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Run inside an isolated sandbox backend (wsb: --platform windows only).")
@click.option(
    "--save",
    "save_case",
    is_flag=False,
    flag_value="__AUTO__",
    default=None,
    metavar="[MODULE/SLUG|PATH]",
    help="Save passing recorded Case to fsq-tests/<platform>/<module>/<slug>.fsq.yaml (bare --save derives module/slug via AI).",
)
@click.option("--spec", "spec_source", default=None, metavar="-|FILE", help="Structured QuickTestSpec JSON or YAML file path, or '-' to read from stdin.")
@click.pass_context
def quick_test_run(
    context: click.Context,
    platform: str | None,
    goal: str | None,
    app: str | None,
    target_id: str | None,
    url: str | None,
    sandbox: str | None,
    save_case: str | None,
    spec_source: str | None,
) -> None:
    """Execute one standalone Explore goal in the dedicated Quick Test Workspace."""

    def progress(event):
        if context.obj["output"] == "jsonl":
            click.echo(json.dumps(event_record(event, operation=_context_operation(context)), ensure_ascii=False, default=str))
        elif context.obj["output"] == "human":
            click.echo(event.get("message") or event.get("title") or event.get("phase", ""))

    cwd = Path.cwd()
    parsed_spec = None
    if spec_source is not None:
        try:
            parsed_spec = load_quick_test_spec(spec_source, current_directory=cwd)
        except ApplicationError as error:
            _application_error(context, error)

    try:
        project_cfg = load_project_config(cwd)
    except Exception as error:  # noqa: BLE001 -- invalid fsq.yaml fails fast with configuration exit code.
        _application_error(context, normalize_application_error(error))

    cli_save_case: str | bool | None = True if save_case == "__AUTO__" else save_case
    try:
        merged = merge_quick_test_run_inputs(
            spec=parsed_spec,
            platform=platform,
            goal=goal,
            app=app,
            target_id=target_id,
            url=url,
            sandbox=sandbox,
            save_case=cli_save_case,
            project_config=project_cfg,
        )
    except ApplicationError as error:
        _application_error(context, error)

    resolved_platform = str(merged["platform"])
    resolved_goal = str(merged["goal"])
    resolved_app = merged["app"] if isinstance(merged["app"], str) else None
    resolved_target_id = merged["target_id"] if isinstance(merged["target_id"], str) else None
    resolved_url = merged["url"] if isinstance(merged["url"], str) else None
    resolved_launch_args: list[str] = list(merged.get("launch_args") or [])  # type: ignore[arg-type]
    resolved_window_title_re = merged["window_title_re"] if isinstance(merged.get("window_title_re"), str) else None
    resolved_save_case: str | bool | None = merged["save_case"]  # type: ignore[assignment]
    normalized_sandbox = merged["sandbox_backend"] if isinstance(merged["sandbox_backend"], str) else None
    sandbox_spec = merged["sandbox_spec"]

    if normalized_sandbox == "wsb":
        try:
            ensure_sandbox_platform_supported(sandbox=normalized_sandbox, platform=resolved_platform)  # type: ignore[arg-type]
            effective_app, app_source = _resolve_wsb_effective_app(resolved_app=resolved_app, project_cfg=project_cfg)
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="quick_test_run",
                    current_directory=cwd,
                    output_format=context.obj["output"],
                    non_interactive=context.obj["non_interactive"],
                    goal=resolved_goal,
                    app=effective_app,
                    app_source=app_source,
                    target_id=resolved_target_id,
                    url=resolved_url,
                    launch_args=tuple(resolved_launch_args),
                    window_title_re=resolved_window_title_re,
                    save_case=resolved_save_case,
                    sandbox_spec=sandbox_spec,  # type: ignore[arg-type]
                    cli_wsb=True,
                ),
                event_callback=progress,
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            _application_error(
                context, ApplicationError(code=ApplicationErrorCode.RUN_CANCELLED, category=ApplicationErrorCategory.INTERNAL, message="Quick Test interrupted before a terminal result was available.")
            )
        except click.exceptions.Exit:
            raise
        except ApplicationError as error:
            _application_error(context, error)
        except Exception as error:  # noqa: BLE001 -- normalize transport failures without leaking details.
            _application_error(context, normalize_application_error(error))
        if resolved_save_case is not None and resolved_save_case is not False:
            outcome = _apply_host_sandbox_save_promotion(
                outcome=outcome,
                platform=resolved_platform,
                goal=resolved_goal,
                save_case=resolved_save_case,
                project_root=project_cfg.root_dir if project_cfg is not None else cwd,
            )
        _emit_sandbox_outcome(context, outcome)
        return
    request = QuickTestPrepareRequest(
        platform=resolved_platform,  # type: ignore[arg-type]
        goal=resolved_goal,
        app=resolved_app,
        target_id=resolved_target_id,
        url=resolved_url,
        launch_args=resolved_launch_args,
        window_title_re=resolved_window_title_re,
        project_directory=cwd,
        save_case=resolved_save_case,
    )

    def check_cancelled():
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError

    try:
        result = asyncio.run(run_quick_test(request, agent_factory=create_case_agent, event_sink=progress, check_cancelled=check_cancelled))
        _emit_terminal(context, result.model_dump(mode="json"))
    except (KeyboardInterrupt, asyncio.CancelledError):
        _application_error(
            context, ApplicationError(code=ApplicationErrorCode.RUN_CANCELLED, category=ApplicationErrorCategory.INTERNAL, message="Quick Test interrupted before a terminal result was available.")
        )
    except ApplicationError as error:
        _application_error(context, error)
    except Exception as error:  # noqa: BLE001 -- normalize transport failures without leaking details.
        _application_error(context, normalize_application_error(error))
    if result.status != "success":
        raise click.exceptions.Exit(_case_exit_code(result.status))
    if getattr(result, "save_case_outcome", None) in {"conflict", "naming_failed", "failed"}:
        raise click.exceptions.Exit(ExitCode.CASE_FAILED)


def _resolve_wsb_effective_app(
    *,
    resolved_app: str | None,
    project_cfg,
) -> tuple[str | None, Literal["cli", "project_config"] | None]:
    if resolved_app is not None:
        return resolved_app, "cli"
    if project_cfg is None:
        return None, None
    win_cfg = project_cfg.platform_config("windows")
    if win_cfg is None or win_cfg.app is None:
        return None, None
    effective_app = win_cfg.app
    if not _is_windows_preset_id(effective_app):
        try:
            effective_app = str(project_cfg.resolve_app_path(effective_app))
        except ConfigurationError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.CONFIGURATION_INVALID,
                category=ApplicationErrorCategory.CONFIGURATION,
                message=str(exc),
                action="Fix or remove the invalid fsq.yaml configuration.",
                details=getattr(exc, "context", None) or {},
            ) from exc
    return effective_app, "project_config"


def _apply_host_sandbox_save_promotion(
    *,
    outcome: object,
    platform: str,
    goal: str,
    save_case: str | bool,
    project_root: Path,
) -> object:
    from ._windows_sandbox import SandboxExecutionOutcome, strip_sandbox_paths_from_case_yaml

    record = getattr(outcome, "terminal_record", None)
    if not isinstance(record, dict) or record.get("type") != "result":
        return outcome
    payload = record.get("result")
    if not isinstance(payload, dict):
        return outcome
    status = str(payload.get("status") or "error")
    recording_draft = payload.get("recording_draft") if isinstance(payload.get("recording_draft"), bool) else None
    recovered_bytes = getattr(outcome, "recovered_candidate_bytes", None)
    temp_candidate: Path | None = None
    candidate_path: Path | None = None
    try:
        if isinstance(recovered_bytes, bytes) and recovered_bytes:
            with tempfile.NamedTemporaryFile(prefix="fsq-wsb-save-", suffix=".fsq.yaml", delete=False) as tmp:
                tmp.write(recovered_bytes)
                temp_candidate = Path(tmp.name)
            candidate_path = temp_candidate
        elif isinstance(payload.get("candidate_case_path"), str) and Path(payload["candidate_case_path"]).is_file():
            raw_fallback = Path(payload["candidate_case_path"]).read_text(encoding="utf-8")
            cleaned_fallback = strip_sandbox_paths_from_case_yaml(raw_fallback)
            with tempfile.NamedTemporaryFile(prefix="fsq-wsb-save-", suffix=".fsq.yaml", delete=False, mode="w", encoding="utf-8") as tmp:
                tmp.write(cleaned_fallback)
                temp_candidate = Path(tmp.name)
            candidate_path = temp_candidate
        saved_path, save_outcome, save_warnings = promote_recorded_quick_test_candidate(
            platform=platform,
            goal=goal,
            status=status,
            candidate_path=candidate_path,
            recording_draft=recording_draft,
            save_case=save_case,
            project_root=project_root,
        )
    finally:
        if temp_candidate is not None:
            temp_candidate.unlink(missing_ok=True)

    updated_payload = dict(payload)
    updated_payload["saved_case_path"] = str(saved_path) if saved_path is not None else None
    updated_payload["save_case_outcome"] = save_outcome
    existing_warnings = list(updated_payload.get("warnings") or []) if isinstance(updated_payload.get("warnings"), list) else []
    updated_payload["warnings"] = [*existing_warnings, *save_warnings]
    if save_outcome in {"conflict", "naming_failed", "failed"} and updated_payload.get("diagnosis") is None:
        diag = build_quick_test_run_diagnosis(
            status=status,
            summary=str(updated_payload.get("summary") or "Quick Test Case save failed."),
            save_case_outcome=save_outcome,
            repro_case_path=Path(updated_payload["candidate_case_path"]) if isinstance(updated_payload.get("candidate_case_path"), str) else None,
            report_path=Path(updated_payload["report_path"]) if isinstance(updated_payload.get("report_path"), str) else None,
            warnings=updated_payload["warnings"],
        )
        updated_payload["diagnosis"] = diag.model_dump(mode="json") if diag is not None else None
    updated_record = dict(record)
    updated_record["result"] = updated_payload
    updated_record["warnings"] = updated_payload["warnings"]
    effective_exit = int(getattr(outcome, "exit_code", 0))
    if save_outcome in {"conflict", "naming_failed", "failed"}:
        updated_record["status"] = "failed"
        if effective_exit == 0:
            effective_exit = int(ExitCode.CASE_FAILED)
    return SandboxExecutionOutcome(
        exit_code=effective_exit,
        terminal_record=updated_record,
        stderr_text=str(getattr(outcome, "stderr_text", "") or ""),
        recovered_candidate_bytes=recovered_bytes,
    )


@quick_test_group.command(name="replay")
@click.argument("case_paths", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option("--platform", type=PLATFORMS, default=None, help="Filter discovered Cases to one platform (required when paths contain multiple platforms).")
@click.option("--tag", "tags", multiple=True, help="Select Cases matching any supplied tag (OR semantics, repeatable).")
@click.option("--filter", "filter_pattern", default=None, help="Case-insensitive substring or glob pattern matched against relative path, Case ID, or name.")
@click.option("--fail-fast", is_flag=True, default=False, help="Stop after the first non-passing Case and mark remaining Cases as skipped.")
@click.option("--junit-xml", "junit_xml_path", type=click.Path(path_type=Path, dir_okay=False), default=None, help="Write JUnit XML suite report to this path.")
@click.option("--markdown-summary", "markdown_summary_path", type=click.Path(path_type=Path, dir_okay=False), default=None, help="Write Markdown suite summary table to this path.")
@click.option("--app", default=None, help="Override target application: Windows preset ID, package/bundle ID, or executable path (not valid on Web).")
@click.option("--device", default=None, help="Target device serial (Android), UDID (iOS), or browser channel (Web).")
@click.option("--url", default=None, help="Override starting HTTP(S) URL (Web only).")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Run inside an isolated sandbox backend (wsb: Windows only).")
@click.option("--spec", "spec_source", default=None, metavar="-|FILE", help="Structured QuickTestSpec JSON or YAML file path, or '-' to read from stdin.")
@click.pass_context
def quick_test_replay(
    context: click.Context,
    case_paths: tuple[Path, ...],
    platform: str | None,
    tags: tuple[str, ...],
    filter_pattern: str | None,
    fail_fast: bool,
    junit_xml_path: Path | None,
    markdown_summary_path: Path | None,
    app: str | None,
    device: str | None,
    url: str | None,
    sandbox: str | None,
    spec_source: str | None,
) -> None:
    """Deterministically replay one or more FSQ Cases/directories without Workspace registration or LLM inference."""
    cwd = Path.cwd()
    parsed_spec = None
    if spec_source is not None:
        try:
            parsed_spec = load_quick_test_spec(spec_source, current_directory=cwd)
        except ApplicationError as error:
            _application_error(context, error)

    try:
        project_cfg = load_project_config(cwd)
    except ConfigurationError as error:
        _application_error(
            context,
            ApplicationError(
                code=ApplicationErrorCode.CONFIGURATION_INVALID,
                category=ApplicationErrorCategory.CONFIGURATION,
                message=str(error),
                action="Fix or remove the invalid fsq.yaml configuration.",
                details=getattr(error, "context", None) or {},
            ),
        )
    except Exception as error:  # noqa: BLE001 -- normalize unexpected errors safely.
        _application_error(context, normalize_application_error(error))

    try:
        effective_platform, matched_cases = discover_quick_test_suite_cases(
            case_paths=list(case_paths),
            current_directory=cwd,
            platform=platform,  # type: ignore[arg-type]
            tags=list(tags),
            filter_pattern=filter_pattern,
        )
    except ApplicationError as error:
        _application_error(context, error)
    except Exception as error:  # noqa: BLE001 -- normalize unexpected errors safely.
        _application_error(context, normalize_application_error(error))

    try:
        merged = merge_quick_test_replay_inputs(
            spec=parsed_spec,
            case_platform=effective_platform,
            app=app,
            device=device,
            url=url,
            sandbox=sandbox,
            project_config=project_cfg,
        )
    except ApplicationError as error:
        _application_error(context, error)

    resolved_app = merged["app"] if isinstance(merged["app"], str) else None
    resolved_device = merged["device"] if isinstance(merged["device"], str) else None
    resolved_url = merged["url"] if isinstance(merged["url"], str) else None
    resolved_launch_args: list[str] = list(merged.get("launch_args") or [])  # type: ignore[arg-type]
    resolved_window_title_re = merged["window_title_re"] if isinstance(merged.get("window_title_re"), str) else None
    normalized_sandbox = merged["sandbox_backend"] if isinstance(merged["sandbox_backend"], str) else None
    sandbox_spec = merged["sandbox_spec"]

    def progress(event):
        if context.obj["output"] == "jsonl":
            click.echo(json.dumps(event_record(event, operation=_context_operation(context)), ensure_ascii=False, default=str))
        elif context.obj["output"] == "human":
            click.echo(event.get("message") or event.get("title") or event.get("phase", ""))

    if normalized_sandbox == "wsb":
        try:
            ensure_sandbox_platform_supported(sandbox=normalized_sandbox, platform=effective_platform)  # type: ignore[arg-type]
            effective_app, app_source = _resolve_wsb_effective_app(resolved_app=resolved_app, project_cfg=project_cfg)
            resolved_case_paths = tuple(item.case_path for item in matched_cases)
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="quick_test_replay",
                    current_directory=cwd,
                    output_format=context.obj["output"],
                    non_interactive=context.obj["non_interactive"],
                    case_path=resolved_case_paths[0] if len(resolved_case_paths) == 1 else None,
                    case_paths=resolved_case_paths,
                    fail_fast=fail_fast,
                    junit_xml_path=junit_xml_path,
                    markdown_summary_path=markdown_summary_path,
                    app=effective_app,
                    app_source=app_source,
                    target_id=resolved_device,
                    url=resolved_url,
                    launch_args=tuple(resolved_launch_args),
                    window_title_re=resolved_window_title_re,
                    sandbox_spec=sandbox_spec,  # type: ignore[arg-type]
                    cli_wsb=True,
                ),
                event_callback=progress,
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            _application_error(
                context,
                ApplicationError(
                    code=ApplicationErrorCode.RUN_CANCELLED,
                    category=ApplicationErrorCategory.INTERNAL,
                    message="Quick Test replay interrupted before a terminal result was available.",
                ),
            )
        except click.exceptions.Exit:
            raise
        except ApplicationError as error:
            _application_error(context, error)
        except Exception as error:  # noqa: BLE001 -- normalize unexpected errors safely.
            _application_error(context, normalize_application_error(error))
        _emit_sandbox_outcome(context, outcome)
        return

    try:
        suite_request = QuickTestSuiteReplayRequest(
            case_paths=[item.case_path for item in matched_cases],
            current_directory=cwd,
            platform=effective_platform,
            tags=[],
            filter_pattern=None,
            fail_fast=fail_fast,
            app=resolved_app,
            device=resolved_device,
            url=resolved_url,
            launch_args=resolved_launch_args,
            window_title_re=resolved_window_title_re,
            junit_xml_path=junit_xml_path,
            markdown_summary_path=markdown_summary_path,
        )
        result = replay_quick_test_suite(suite_request, event_sink=progress)
        _emit_terminal(context, result.model_dump(mode="json"))
    except (KeyboardInterrupt, asyncio.CancelledError):
        _application_error(
            context,
            ApplicationError(
                code=ApplicationErrorCode.RUN_CANCELLED,
                category=ApplicationErrorCategory.INTERNAL,
                message="Quick Test replay interrupted before a terminal result was available.",
            ),
        )
    except ApplicationError as error:
        _application_error(context, error)
    except Exception as error:  # noqa: BLE001 -- normalize unexpected errors safely.
        _application_error(context, normalize_application_error(error))
    if result.status != "success":
        raise click.exceptions.Exit(_case_exit_code(result.status))


@case_group.command(name="create")
@click.option("--platform", type=PLATFORMS, required=True, help="Target platform for Case creation.")
@click.option("--goal", required=True, help="Natural-language goal to execute and record.")
@click.option("--name", default=None, help="Stable Case name without a suffix.")
@click.option("--udid", default=None, help="Transient iOS Simulator or physical device UDID (--platform ios only).")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Run inside an isolated sandbox backend (wsb: --platform windows only).")
@click.pass_context
def case_create(context: click.Context, platform: str, goal: str, name: str | None, udid: str | None, sandbox: str | None) -> None:
    """Execute an AI-driven goal and record a candidate FSQ Case."""
    if context.obj["output"] == "human":
        click.echo("Deprecated: `fsq case create` is deprecated; use `fsq quick-test run --save` instead.", err=True)

    def emit_raw_event(event: dict[str, object]) -> None:
        if context.obj["output"] == "jsonl":
            click.echo(json.dumps(event_record(event, operation=_context_operation(context)), ensure_ascii=False, default=str))

    def emit_event(event: object) -> None:
        if context.obj["output"] == "jsonl":
            emit_raw_event(event.model_dump(mode="json"))

    try:
        normalized_sandbox = sandbox.lower() if sandbox is not None else None
        ensure_sandbox_platform_supported(sandbox=normalized_sandbox, platform=platform, udid=udid)  # type: ignore[arg-type]
        if normalized_sandbox == "wsb":
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="case_create",
                    current_directory=Path.cwd(),
                    output_format=context.obj["output"],
                    non_interactive=context.obj["non_interactive"],
                    goal=goal,
                    case_name=name,
                    cli_wsb=True,
                ),
                event_callback=emit_raw_event,
            )
            _emit_sandbox_outcome(context, outcome)
            return
        result = asyncio.run(
            create_case(
                CaseCreateRequest(current_directory=Path.cwd(), platform=platform, goal=goal, case_name=name, udid=udid),
                event_sink=emit_event,
                agent_factory=create_case_agent,
                **({"defer_publication": True} if _DEFER_CASE_PUBLICATION.get() else {}),
            )
        )
        _emit_terminal(context, result.model_dump(mode="json"))
    except click.exceptions.Exit:
        raise
    except ApplicationError as exc:
        _application_error(context, exc)
    except KeyboardInterrupt as exc:
        raise click.exceptions.Exit(ExitCode.INTERRUPTED) from exc
    except Exception as exc:  # noqa: BLE001 - transport boundary normalization.
        _application_error(context, normalize_application_error(exc))
    if result.status != "success" or result.publication_outcome == "conflict":
        raise click.exceptions.Exit(_case_exit_code(result.status))


@case_group.command(name="test")
@click.argument("case_path", type=click.Path(path_type=Path))
@click.option("--platform", type=PLATFORMS, required=True, help="Target platform for deterministic replay.")
@click.option("--suggest", is_flag=True, default=False, help="Run read-only post-execution AI analysis for suggestions and a candidate Case.")
@click.option("--udid", default=None, help="Transient iOS Simulator or physical device UDID (--platform ios only).")
@click.option("--sandbox", type=SANDBOX_BACKENDS, default=None, help="Run inside an isolated sandbox backend (wsb: --platform windows only).")
@click.pass_context
def case_test(context: click.Context, case_path: Path, platform: str, suggest: bool, udid: str | None, sandbox: str | None) -> None:
    """Execute an existing FSQ Case once without modifying the source file."""
    if context.obj["output"] == "human":
        click.echo("Deprecated: `fsq case test` is deprecated; use `fsq quick-test replay` instead.", err=True)
    try:
        normalized_sandbox = sandbox.lower() if sandbox is not None else None
        ensure_sandbox_platform_supported(sandbox=normalized_sandbox, platform=platform, udid=udid)  # type: ignore[arg-type]
        if normalized_sandbox == "wsb":
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="case_test",
                    current_directory=Path.cwd(),
                    output_format=context.obj["output"],
                    non_interactive=context.obj["non_interactive"],
                    case_path=case_path,
                    suggest=suggest,
                    cli_wsb=True,
                ),
            )
            _emit_sandbox_outcome(context, outcome, case_test_suggest=suggest)
            return
        result = test_case(CaseTestRequest(current_directory=Path.cwd(), platform=platform, case_path=case_path, suggest=suggest, udid=udid))
        if context.obj["output"] == "human":
            click.echo(f"Case {result.status}: {result.summary}")
            click.echo(f"Report: {result.report_path}")
            if result.suggestion_path is not None:
                click.echo(f"Suggestions: {result.suggestion_path}")
            if result.candidate_case_path is not None:
                click.echo(f"Candidate Case: {result.candidate_case_path}")
            if suggest:
                click.echo("Source Case was not modified.")
        else:
            _emit_terminal(context, result.model_dump(mode="json"))
    except click.exceptions.Exit:
        raise
    except ApplicationError as exc:
        _application_error(context, exc)
    except KeyboardInterrupt as exc:
        raise click.exceptions.Exit(ExitCode.INTERRUPTED) from exc
    except Exception as exc:  # noqa: BLE001 - transport boundary normalization.
        _application_error(context, normalize_application_error(exc))
    if result.status != "success":
        raise click.exceptions.Exit(_case_exit_code(result.status))


@case_group.command(name="format")
@click.argument("case_path", type=click.Path(path_type=Path))
@click.option("--check", is_flag=True, help="Validate and check canonical formatting (default).")
@click.option("--diff", "show_diff", is_flag=True, help="Preview the canonical formatting diff.")
@click.option("--write", is_flag=True, help="Validate and atomically write canonical formatting.")
@click.option("--json", "json_output", is_flag=True, help="Return structured static diagnostics and results.")
@click.pass_context
def case_format(context: click.Context, case_path: Path, check: bool, show_diff: bool, write: bool, json_output: bool) -> None:
    """Statically validate and format an FSQ Case file or directory."""
    if json_output:
        context.obj["output"] = "json"
    if sum((check, show_diff, write)) > 1:
        raise click.UsageError("Choose only one of --check, --diff, or --write.")
    mode: Literal["check", "diff", "write"] = "write" if write else "diff" if show_diff else "check"
    cwd = Path.cwd()
    resolved_input = case_path if case_path.is_absolute() else (cwd / case_path)
    if resolved_input.is_dir():
        batch = format_cases(CaseFormatBatchRequest(current_directory=cwd, target_path=case_path, mode=mode))
        if context.obj["output"] == "human":
            click.echo(
                f"Directory: {batch.root_path} ({batch.total} case{'s' if batch.total != 1 else ''}: "
                f"{batch.valid_count} valid, {batch.formatted_count} canonical, {batch.changed_count} formatted, {batch.invalid_count} invalid)"
            )
            for item in batch.files:
                label = "Invalid Case" if not item.valid else "Formatted" if item.changed else "Already canonical" if item.formatted else "Formatting required"
                click.echo(f"  {label}: {item.path}")
                for warning in item.warnings:
                    click.echo(f"    Warning: {warning}")
                for diagnostic in item.diagnostics:
                    click.echo(f"    {diagnostic.code}: {diagnostic.field_path} {diagnostic.message}")
                if item.diff:
                    click.echo(item.diff, nl=False)
        else:
            _emit_terminal(context, batch.model_dump(mode="json"))
        if not batch.valid:
            raise click.exceptions.Exit(ExitCode.USAGE)
        if not batch.formatted:
            raise click.exceptions.Exit(ExitCode.CASE_FAILED)
        return
    result = format_case(CaseFormatRequest(current_directory=cwd, case_path=case_path, mode=mode))
    if context.obj["output"] == "human":
        label = "Invalid Case" if not result.valid else "Formatted" if result.changed else "Already canonical" if result.formatted else "Formatting required"
        click.echo(f"{label}: {result.path}")
        click.echo(f"Scope: {result.validation_scope}")
        for warning in result.warnings:
            click.echo(f"Warning: {warning}")
        for diagnostic in result.diagnostics:
            click.echo(f"{diagnostic.code}: {diagnostic.field_path} {diagnostic.message}")
        if result.diff:
            click.echo(result.diff, nl=False)
    else:
        _emit_terminal(context, result.model_dump(mode="json"))
    if not result.valid:
        raise click.exceptions.Exit(ExitCode.USAGE)
    if not result.formatted:
        raise click.exceptions.Exit(ExitCode.CASE_FAILED)


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="Host interface to bind the Control Plane server.")
@click.option("--port", type=click.IntRange(1, 65535), default=8879, show_default=True, help="TCP port for the Control Plane server.")
@click.option("--open-browser/--no-open-browser", default=True, show_default=True, help="Open the Control Plane UI in the default browser on startup.")
def ui(host: str, port: int, open_browser: bool) -> None:
    """Start the local Control Plane browser UI."""
    run_control_plane(ControlPlaneServerOptions(host=host, port=port, open_browser=open_browser))


@main.group()
def providers() -> None:
    """Configure and inspect the user-level AI Provider."""


@providers.command(name="configure")
@click.argument("name", type=click.Choice(["github_copilot", "azure_openai", "openai", "deepseek", "google_gemini", "kimi"]))
@click.option("--base-url", default=None, help="Azure OpenAI endpoint base URL (azure_openai only).")
@click.option("--model", default=None, help="Model or deployment name to activate.")
@click.option("--api-key", default=None, help="API key for the selected Provider.")
@click.option("--region", type=click.Choice(["cn", "global"]), default=None, help="Kimi API region (kimi only).")
@click.pass_context
def providers_configure(context: click.Context, name: str, base_url: str | None, model: str | None, api_key: str | None, region: str | None) -> None:
    """Configure and activate a user-level AI Provider."""
    machine = context.obj["output"] != "human"
    if name == "github_copilot":
        if base_url is not None or api_key is not None or region is not None:
            raise click.UsageError("--base-url, --api-key, and --region do not apply to github_copilot")
        if machine or context.obj["non_interactive"]:
            raise click.UsageError("GitHub Copilot configuration requires Human interactive mode")
        device = request_github_device_code()
        click.echo(f"Open: {device.verification_uri}")
        click.echo(f"Code: {device.user_code}")
        if _valid_native_timing(device.native_expires_at):
            try:
                expires_at = datetime.fromtimestamp(device.native_expires_at, UTC)
            except (OverflowError, OSError, ValueError):
                pass
            else:
                click.echo(f"Expires at: {expires_at.isoformat()} UTC")
        if _valid_native_timing(device.native_poll_interval_seconds):
            click.echo(f"Polling interval: {device.native_poll_interval_seconds} seconds")

        def select_model(models):
            if not models:
                raise click.UsageError("GitHub Copilot returned no eligible models")
            if len(models) == 1:
                return models[0].id
            choices = {str(index): item.id for index, item in enumerate(models, start=1)}
            for index, item in enumerate(models, start=1):
                click.echo(f"{index}. {item.name} ({item.id})")
            return choices[click.prompt("Select model", type=click.Choice(list(choices)))]

        result = complete_github_configuration(device, model=model, select_model=select_model, cancel_requested=lambda: False)
    elif name == "kimi":
        if base_url is not None:
            raise click.UsageError("--base-url applies only to azure_openai; Kimi uses fixed official regional endpoints")
        if (machine or context.obj["non_interactive"]) and (not region or not model or not api_key):
            raise click.UsageError("--region, --model, and --api-key are required")
        if not region:
            region = click.prompt("Kimi region", type=click.Choice(["cn", "global"]))
        if not api_key:
            api_key = click.prompt("Kimi API key", hide_input=True)
        if not model:
            models = list_kimi_models(region=region, api_key=api_key)
            if not models:
                raise ApplicationError(
                    code=ApplicationErrorCode.PROVIDER_UNAVAILABLE,
                    category=ApplicationErrorCategory.UNAVAILABLE,
                    message="No eligible Kimi models are available.",
                    action="Check model access for the selected region or use another Provider.",
                )
            choices = {str(index): item.id for index, item in enumerate(models, start=1)}
            for index, item in enumerate(models, start=1):
                click.echo(f"{index}. {item.name}")
            model = choices[click.prompt("Select model", type=click.Choice(list(choices)))]
        result = configure_kimi(region=region, model=model, api_key=api_key)
    elif name in {"openai", "deepseek", "google_gemini"}:
        if region is not None:
            raise click.UsageError("--region applies only to kimi")
        provider_name = {"openai": "OpenAI", "deepseek": "DeepSeek", "google_gemini": "Google Gemini"}[name]
        discover = {"openai": list_openai_models, "deepseek": list_deepseek_models, "google_gemini": list_google_gemini_models}[name]
        configure = {"openai": configure_openai, "deepseek": configure_deepseek, "google_gemini": configure_google_gemini}[name]
        if base_url is not None:
            raise click.UsageError(f"--base-url applies only to azure_openai; {provider_name} uses the official endpoint")
        if (machine or context.obj["non_interactive"]) and (not model or not api_key):
            raise click.UsageError("--model and --api-key are required")
        if not api_key:
            api_key = click.prompt(f"{provider_name} API key", hide_input=True)
        if not model:
            models = discover(api_key=api_key)
            if not models:
                raise ApplicationError(
                    code=ApplicationErrorCode.PROVIDER_UNAVAILABLE,
                    category=ApplicationErrorCategory.UNAVAILABLE,
                    message=f"No eligible {provider_name} models are available.",
                    action="Check model access or use another Provider.",
                )
            choices = {str(index): item.id for index, item in enumerate(models, start=1)}
            for index, item in enumerate(models, start=1):
                click.echo(f"{index}. {item.name}")
            model = choices[click.prompt("Select model", type=click.Choice(list(choices)))]
        result = configure(model=model, api_key=api_key)
    else:
        if region is not None:
            raise click.UsageError("--region applies only to kimi")
        if not base_url:
            if machine or context.obj["non_interactive"]:
                raise click.UsageError("--base-url, --model, and --api-key are required")
            base_url = click.prompt("Azure OpenAI base URL")
        if not model:
            if machine or context.obj["non_interactive"]:
                raise click.UsageError("--base-url, --model, and --api-key are required")
            model = click.prompt("Azure OpenAI model")
        if not api_key:
            if machine or context.obj["non_interactive"]:
                raise click.UsageError("--base-url, --model, and --api-key are required")
            api_key = click.prompt("Azure OpenAI API key", hide_input=True)
        result = configure_azure_openai(base_url=base_url, model=model, api_key=api_key)
    _emit_terminal(context, result.model_dump(mode="json"))


@providers.command(name="status")
@click.pass_context
def providers_status(context: click.Context) -> None:
    """Show the active user-level AI Provider configuration and readiness."""
    result = provider_status()
    value = result.model_dump(mode="json")
    if context.obj["output"] == "human":
        click.echo(f"Provider: {result.provider or 'not configured'}")
        if result.region:
            click.echo(f"Region: {result.region}")
        click.echo(f"Model: {result.model or 'not configured'}")
        click.echo(f"Status: {result.status}")
        click.echo(result.message)
        if result.action:
            click.echo(f"Action: {result.action}")
    else:
        _emit_terminal(context, value)
    if result.status != "ready":
        raise click.exceptions.Exit(ExitCode.UNAVAILABLE)


@main.group()
def runs() -> None:
    """Inspect and export persisted Workspace Run history."""


@runs.command(name="list")
@click.option("--platform", type=PLATFORMS, help="Filter Runs by platform.")
@click.option("--status", "statuses", type=RUN_STATUSES, multiple=True, help="Filter Runs by status (repeatable).")
@click.option("--mode", type=click.Choice(["strict", "explore"]), help="Filter Runs by execution mode.")
@click.option("--since", help="Only include Runs within the given duration (for example 30m, 2h, 7d).")
@click.option("--case", "case_id", help="Filter Runs by exact Case ID.")
@click.option("--limit", type=click.IntRange(1, 200), default=20, show_default=True, help="Maximum number of Runs to return.")
@click.pass_context
def runs_list(context: click.Context, platform: str | None, statuses: tuple[str, ...], mode: str | None, since: str | None, case_id: str | None, limit: int) -> None:
    """List recorded Runs in the current Workspace."""
    result = list_runs(ListRunsRequest(current_directory=Path.cwd(), platform=platform, statuses=statuses, mode=mode, since=since, case_id=case_id, limit=limit))
    if context.obj["output"] == "human":
        click.echo("RUN ID  PLATFORM  MODE  STATUS  STARTED  DURATION  CASE/GOAL")
        for item in result.runs:
            source = item.source.case_id or item.source.goal_summary if item.source else "—"
            click.echo(
                f"{item.run_id}  {item.platform}  {item.mode or '—'}  {item.status}  {item.started_at.astimezone() if item.started_at else '—'}  {item.duration_ms if item.duration_ms is not None else '—'}  {source}"
            )
            if item.liveness is not None:
                click.echo(f"  Persisted: {item.persisted_status or 'unknown'}; owner: {item.liveness}")
            if item.result and item.result.failed_step:
                click.echo(f"  Failed step: {item.result.failed_step}")
            if item.evidence:
                click.echo(f"  Evidence: {item.evidence.get('status', 'unknown')}")
            for warning in item.warnings:
                click.echo(f"  Warning: {warning}")
        click.echo(f"Returned {result.returned_count} of {result.matched_count}" + (" (truncated)" if result.truncated else ""))
        for warning in result.warnings:
            click.echo(f"Warning: {warning}")
    else:
        _emit_terminal(context, result.model_dump(mode="json"))


@runs.command(name="show")
@click.argument("run_id")
@click.option("--platform", type=PLATFORMS, help="Disambiguate the Run by platform.")
@click.option("--open", "open_report", is_flag=True, help="Rebuild and open the static HTML report in the default browser.")
@click.pass_context
def runs_show(context: click.Context, run_id: str, platform: str | None, open_report: bool) -> None:
    """Show bounded summary details for one Run."""
    if open_report and (context.obj["output"] != "human" or context.obj["non_interactive"]):
        raise click.UsageError("--open requires Human interactive mode")
    request = ShowRunRequest(current_directory=Path.cwd(), run_id=run_id, platform=platform)
    shown = show_run(request)
    if open_report:
        generated = generate_run_html(GenerateRunHtmlRequest(**request.model_dump()))
        html_base = generated.root_path if generated.root_path is not None else Path.cwd()
        if not webbrowser.open((html_base / generated.html_path).as_uri()):
            raise ApplicationError(
                code=ApplicationErrorCode.RUN_REPORT_OPEN_FAILED,
                category=ApplicationErrorCategory.INTERNAL,
                message="The static Run report could not be opened.",
                action=f"Open {generated.html_path} manually.",
            )
        shown = shown.model_copy(update={"html_path": generated.html_path})
    if context.obj["output"] == "human":
        run = shown.run
        source = (run.source.case_id or run.source.goal_summary or "—") if run.source else "Unknown"
        click.echo(f"Run ID: {run.run_id}")
        click.echo(f"Platform: {run.platform}")
        click.echo(f"Mode: {run.mode or 'unknown'}")
        click.echo(f"Status: {run.status or 'unknown'}")
        click.echo(f"Persisted status: {run.persisted_status or 'unknown'}")
        click.echo(f"Owner liveness: {run.liveness or 'unknown'}")
        click.echo(f"Started: {run.started_at.astimezone() if run.started_at else '—'}")
        click.echo(f"Completed: {run.completed_at.astimezone() if run.completed_at else '—'}")
        click.echo(f"Duration: {run.duration_ms if run.duration_ms is not None else '—'} ms")
        click.echo(f"Source: {source}")
        if run.result.summary:
            click.echo(f"Summary: {run.result.summary}")
        if run.runtime.provider or run.runtime.model:
            click.echo(f"Runtime: {run.runtime.provider or '—'} / {run.runtime.model or '—'}")
        for label, path in (
            ("Report", run.artifacts.report),
            ("Report Markdown", run.artifacts.report_markdown),
            ("Logs", run.artifacts.events),
            ("Evidence", run.artifacts.evidence_manifest),
            ("Suggestions", run.artifacts.suggestions),
            ("Candidate Case", run.artifacts.candidate_case),
            ("HTML", shown.html_path),
        ):
            if path:
                click.echo(f"{label}: .fsq/runs/{run.platform}/{run.run_id}/{Path(path).name}")
        for warning in shown.warnings:
            click.echo(f"Warning: {warning}")
    else:
        _emit_terminal(context, shown.model_dump(mode="json"))


@runs.command(name="export")
@click.argument("run_id")
@click.option("--platform", type=PLATFORMS, help="Disambiguate the Run by platform.")
@click.option("--format", "report_format", type=click.Choice(["json", "junit", "html", "bundle"]), required=True, help="Export format to generate.")
@click.option("--output", "output_path", type=click.Path(path_type=Path), help="Destination path for the exported file or bundle.")
@click.option("--baseline", "baseline_run_id", help="Comparable baseline Run ID for diffing.")
@click.option("--related-run", "related_run_ids", multiple=True, help="Related Run ID to link in the export (repeatable).")
@click.option("--share-profile", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="Path to a local share-profile file for bounded redaction.")
@click.pass_context
def runs_export(
    context: click.Context, run_id: str, platform: str | None, report_format: str, output_path: Path | None, baseline_run_id: str | None, related_run_ids: tuple[str, ...], share_profile: Path | None
) -> None:
    """Export a Run as JSON, JUnit, portable HTML, or an evidence bundle."""
    result = export_run_report(
        ExportRunReportRequest(
            current_directory=Path.cwd(),
            run_id=run_id,
            platform=platform,
            format=report_format,
            output_path=output_path,
            baseline_run_id=baseline_run_id,
            related_run_ids=related_run_ids,
            share_profile=share_profile,
        )
    )
    if context.obj["output"] == "human":
        click.echo(f"Run: {result.run_id}")
        click.echo(f"Execution: {result.execution_status or 'unknown'}")
        click.echo(f"Report gate: {result.report_gate}")
        click.echo(f"Export: {result.format}")
        click.echo(f"Output: {result.output_path}")
        for warning in result.warnings:
            click.echo(f"Warning: {warning}")
    else:
        _emit_terminal(context, result.model_dump(mode="json"))


@runs.command(name="logs")
@click.argument("run_id")
@click.option("--platform", type=PLATFORMS, help="Disambiguate the Run by platform.")
@click.option("--level", "levels", multiple=True, help="Filter log events by level (repeatable).")
@click.option("--phase", "phases", multiple=True, help="Filter log events by execution phase (repeatable).")
@click.option("--limit", type=click.IntRange(1, 5000), default=200, show_default=True, help="Maximum number of log events to return.")
@click.pass_context
def runs_logs(context: click.Context, run_id: str, platform: str | None, levels: tuple[str, ...], phases: tuple[str, ...], limit: int) -> None:
    """Read sanitized structured log events for one Run."""
    result = read_run_logs(ReadRunLogsRequest(current_directory=Path.cwd(), run_id=run_id, platform=platform, levels=levels, phases=phases, limit=limit))
    if context.obj["output"] == "human":
        for event in result.events:
            suffix_parts: list[str] = []
            if event.exit_code is not None:
                suffix_parts.append(f"exit={event.exit_code}" + (f"({event.exit_reason})" if event.exit_reason else ""))
            if isinstance(event.primary_failure, dict):
                pf_step = event.primary_failure.get("step_id")
                pf_cat = event.primary_failure.get("category")
                pf_tag = "/".join(part for part in (pf_step, pf_cat) if isinstance(part, str) and part)
                if pf_tag:
                    suffix_parts.append(f"failure={pf_tag}")
            suffix = f"  [{' '.join(suffix_parts)}]" if suffix_parts else ""
            click.echo(f"{event.time or '—'}  {event.level or 'info'}  {event.phase or '—'}  {event.tool or event.label or '—'}  {event.status or '—'}  {(event.message or '')[:160]}{suffix}")
    elif context.obj["output"] == "jsonl":
        terminal = {key: value for key, value in result.model_dump(mode="json").items() if key != "events"}
        _emit_terminal(context, terminal, events=[event.model_dump(mode="json") for event in result.events])
    else:
        _emit_terminal(context, result.model_dump(mode="json"))


def _workspace(context: click.Context) -> Path:
    try:
        return require_initialized_workspace(WorkspaceRequest(current_directory=Path.cwd())).workspace
    except ApplicationError as exc:
        _application_error(context, exc)
    raise AssertionError("unreachable")


def _render_doctor(result: object) -> None:
    click.echo(f"Workspace: {result.workspace.name}")
    click.echo(f"Status: {result.status}")
    check_labels = {
        "configuration": "Configuration",
        "runtime": "Runtime",
        "target_configuration": "Target configuration",
        "target_availability": "Target availability",
        "strict_core": "Strict core",
        "provider": "Provider",
        "suggestion_analyzer": "Suggestion analyzer",
        "dynamic_agent": "Dynamic agent",
    }
    command_labels = {
        "case_test": "fsq case test",
        "case_test_suggest": "fsq case test --suggest",
        "case_create": "fsq case create",
    }
    for platform in result.platforms:
        platform_heading = {"macos": "macOS", "ios": "iOS"}.get(platform.platform, platform.platform.capitalize())
        click.echo(f"\n{platform_heading}")
        if platform.prerequisites:
            labels = {
                "adb_cli": "ADB CLI",
                "appium_connect_runtime": "Managed Appium runtime",
                "adb_server": "Existing ADB server",
                "device_connection": "Device connection/authorization",
                "device_selection": "Device selection",
                "application_identifier": "Application ID",
                "application_installation": "Application installation",
                "xcode_installation": "Full Xcode",
                "xcode_developer_directory": "Xcode developer directory",
                "application_path": "Application path",
                "bundle_identifier": "Bundle identifier",
                "windows_sandbox_cli": "Windows Sandbox CLI",
                "windows_sandbox_service": "Windows Sandbox service",
                "windows_sandbox_slot": "Windows Sandbox slot",
                "windows_sandbox_runtime": "Sandbox guest runtime",
            }
            click.echo("  Prerequisites")
            for detail in platform.prerequisites:
                click.echo(f"    {labels.get(detail.identifier, detail.identifier):28} {detail.status}")
                if detail.status != "ready":
                    click.echo(f"      {detail.message}")
                if detail.status != "ready" and detail.action:
                    click.echo(f"      Action: {detail.action}")
                if detail.code:
                    click.echo(f"      Code: {detail.code}")
                for command in detail.commands:
                    click.echo(f"      Run manually: {command}")
        click.echo("  Checks")
        for name in check_labels:
            detail = getattr(platform.checks, name)
            click.echo(f"    {check_labels[name]:22} {detail.status}")
            if detail.status != "ready" and detail.message:
                click.echo(f"      {detail.message}")
            if detail.status != "ready" and detail.action:
                click.echo(f"      Action: {detail.action}")
        click.echo("  Commands")
        for name in command_labels:
            detail = getattr(platform.commands, name)
            click.echo(f"    {command_labels[name]:26} {detail.status}")
            if detail.status != "ready" and detail.message:
                click.echo(f"      {detail.message}")
            if detail.status != "ready" and detail.action:
                click.echo(f"      Action: {detail.action}")
    if getattr(result, "warnings", ()):
        click.echo("\nWarnings")
        for warning in result.warnings:
            click.echo(f"  {warning}")
    if result.actions:
        click.echo("\nActions")
        for action in result.actions:
            click.echo(f"  {action}")


def _inject_result_diagnosis(operation: str, value: object) -> object:
    if operation not in {"quick-test.run", "quick-test.replay"} or not isinstance(value, dict):
        return value
    if "suite_id" in value and isinstance(value.get("cases"), list):
        return value
    if value.get("diagnosis") is not None:
        return value
    status = str(value.get("status") or "success")
    save_outcome = value.get("save_case_outcome") if isinstance(value.get("save_case_outcome"), str) else None
    if status == "success" and save_outcome not in {"conflict", "naming_failed", "failed"}:
        return value
    diag = build_quick_test_run_diagnosis(
        status=status,
        summary=str(value.get("summary") or f"Quick Test finished with status '{status}'."),
        save_case_outcome=save_outcome,
        repro_case_path=Path(value["candidate_case_path"]) if isinstance(value.get("candidate_case_path"), str) else (Path(value["case_path"]) if isinstance(value.get("case_path"), str) else None),
        report_path=Path(value["report_path"]) if isinstance(value.get("report_path"), str) else None,
        warnings=value.get("warnings") if isinstance(value.get("warnings"), list) else (),
    )
    if diag is None:
        return value
    updated = dict(value)
    updated["diagnosis"] = diag.model_dump(mode="json")
    return updated


def _machine_result_record(operation: str, payload: object) -> dict[str, object]:
    fields = payload if isinstance(payload, dict) else {}
    status = str(fields.get("status", "success"))
    save_failure = operation == "quick-test.run" and status == "success" and fields.get("save_case_outcome") in {"conflict", "naming_failed", "failed"}
    record = result_record(payload, operation=operation, status="failed" if save_failure else status, warnings=fields.get("warnings", []))
    if save_failure and fields.get("save_case_outcome") == "conflict":
        record["error"] = {"code": "quick_test.save_case_conflict"}
    return record


def _emit(context: click.Context, value: object) -> None:
    output = context.obj["output"]
    operation = _context_operation(context)
    enriched = _inject_result_diagnosis(operation, value) if output != "human" else value
    if output == "human":
        if isinstance(enriched, list):
            for item in enriched:
                click.echo(json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item)
        else:
            click.echo(json.dumps(enriched, indent=2, ensure_ascii=False, default=str))
    else:
        click.echo(
            json.dumps(
                _machine_result_record(operation, enriched),
                ensure_ascii=False,
                default=str,
            )
        )


def _emit_terminal(context: click.Context, value: object, *, events: list[dict[str, object]] | None = None) -> None:
    if context.obj["output"] == "jsonl":
        operation = _context_operation(context)
        for event in events or []:
            click.echo(json.dumps(event_record(event, operation=operation), ensure_ascii=False, default=str))
    _emit(context, value)


def _attach_guest_exit_code_details(details: dict[str, object], exit_code: int) -> None:
    details["guest_exit_code"] = exit_code
    described = describe_windows_exit_code(exit_code)
    if "hex" in described:
        details["guest_exit_code_hex"] = described["hex"]
    if "name" in described:
        details["guest_exit_code_name"] = described["name"]


def _emit_sandbox_outcome(context: click.Context, outcome: object, *, case_test_suggest: bool | None = None) -> None:
    record = getattr(outcome, "terminal_record", None)
    exit_code = int(getattr(outcome, "exit_code", ExitCode.INTERNAL))
    stderr_text = str(getattr(outcome, "stderr_text", "") or "").strip()
    if not isinstance(record, dict) or record.get("type") not in {"result", "error"}:
        if exit_code == ExitCode.INTERRUPTED:
            _application_error(
                context,
                ApplicationError(
                    code=ApplicationErrorCode.RUN_CANCELLED,
                    category=ApplicationErrorCategory.INTERNAL,
                    message="Windows Sandbox execution was interrupted before a terminal result was available.",
                ),
            )
        details: dict[str, object] = {
            "stage": "guest_result",
            "exception_type": "SandboxMissingTerminalRecordError",
            "has_guest_stderr": bool(stderr_text),
        }
        _attach_guest_exit_code_details(details, exit_code)
        guest_exc_type = extract_safe_stderr_exception_type(stderr_text) if stderr_text else None
        if guest_exc_type:
            details["guest_exception_type"] = guest_exc_type
        _application_error(
            context,
            ApplicationError(
                code=ApplicationErrorCode.INTERNAL_ERROR,
                category=ApplicationErrorCategory.INTERNAL,
                message="Windows Sandbox execution ended without a structured FSQ terminal record.",
                action="Inspect Workspace Run artifacts and retry.",
                details=details,
            ),
        )
    rec_type = record.get("type")
    if rec_type == "error":
        err = record.get("error") if isinstance(record.get("error"), dict) else {}
        code_raw = err.get("code", ApplicationErrorCode.INTERNAL_ERROR.value)
        cat_raw = err.get("category", ApplicationErrorCategory.INTERNAL.value)
        try:
            code = ApplicationErrorCode(str(code_raw))
        except ValueError:
            code = ApplicationErrorCode.INTERNAL_ERROR
        try:
            category = ApplicationErrorCategory(str(cat_raw))
        except ValueError:
            category = ApplicationErrorCategory.INTERNAL
        details = dict(err["details"]) if isinstance(err.get("details"), dict) else {}
        app_error = ApplicationError(
            code=code,
            category=category,
            message=str(err.get("message") or "Windows Sandbox execution failed."),
            action=str(err["action"]) if err.get("action") else None,
            details=details,
        )
        fallback_exit = _error_exit_code(app_error)
        if exit_code != 0 and exit_code not in _VALID_CLI_EXIT_CODES:
            _attach_guest_exit_code_details(app_error.details, exit_code)
        effective_exit = _normalize_cli_exit_code(exit_code, fallback_exit) if exit_code != 0 else int(fallback_exit)
        _application_error(context, app_error, exit_code_override=effective_exit)
    payload = record.get("result")
    if context.obj["output"] == "human" and case_test_suggest is not None and isinstance(payload, dict):
        click.echo(f"Case {payload.get('status')}: {payload.get('summary')}")
        click.echo(f"Report: {payload.get('report_path')}")
        if payload.get("suggestion_path") is not None:
            click.echo(f"Suggestions: {payload.get('suggestion_path')}")
        if payload.get("candidate_case_path") is not None:
            click.echo(f"Candidate Case: {payload.get('candidate_case_path')}")
        if case_test_suggest:
            click.echo("Source Case was not modified.")
    elif context.obj["output"] != "human" and _context_operation(context) == "case.create" and isinstance(payload, dict) and payload.get("publication_outcome") == "conflict":
        terminal = result_record(payload, operation="case.create", status="failed", warnings=payload.get("warnings", []))
        terminal["error"] = {"code": "case.publication_conflict"}
        click.echo(json.dumps(terminal, ensure_ascii=False, default=str))
    else:
        _emit_terminal(context, payload)
    if exit_code != 0:
        result_status = str(payload.get("status", "failed")) if isinstance(payload, dict) else "failed"
        if result_status == "success":
            fallback_result_exit = ExitCode.INTERNAL
        else:
            fallback_result_exit = _case_exit_code(result_status)
        raise click.exceptions.Exit(_normalize_cli_exit_code(exit_code, fallback_result_exit))


def _emit_human_error(error: ApplicationError, exit_code: int) -> None:
    click.echo(f"Error: {error.message}", err=True)
    click.echo(f"Code: {error.code.value} (exit {exit_code}, {_exit_code_label(exit_code)})", err=True)
    if error.action:
        click.echo(f"Action: {error.action}", err=True)
    _emit_safe_internal_diagnostic(error)


def _application_error(context: click.Context, error: ApplicationError, *, exit_code_override: int | None = None) -> None:
    resolved_exit = _normalize_cli_exit_code(exit_code_override, _error_exit_code(error)) if exit_code_override is not None else int(_error_exit_code(error))
    if context.obj["output"] == "human":
        _emit_human_error(error, resolved_exit)
    else:
        try:
            click.echo(json.dumps(_error_record_with_diagnosis(error, operation=_context_operation(context)), ensure_ascii=False, default=str))
        except OSError as exc:
            raise click.exceptions.Exit(ExitCode.INTERNAL) from exc
    raise click.exceptions.Exit(resolved_exit)


def _valid_native_timing(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value) and value > 0
    except OverflowError:
        return False


def _format_exit_code_value(details: dict[str, object], prefix: str) -> str | None:
    code = details.get(f"{prefix}_exit_code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    hex_code = details.get(f"{prefix}_exit_code_hex")
    name = details.get(f"{prefix}_exit_code_name")
    if not isinstance(hex_code, str) or not hex_code:
        described = describe_windows_exit_code(code)
        hex_code = described.get("hex")
        name = name if isinstance(name, str) and name else described.get("name")
    tags = [part for part in (hex_code, name) if isinstance(part, str) and part]
    if tags:
        return f"{code} ({', '.join(tags)})"
    return str(code)


def _emit_safe_internal_diagnostic(error: ApplicationError) -> None:
    if error.details.get("provider") == "github_copilot":
        diagnostic = error.details.get("diagnostic")
        if isinstance(diagnostic, dict):
            for key in ("stage", "error_code", "http_status", "elapsed_seconds", "expires_at", "remaining_seconds", "poll_interval_seconds", "poll_attempts", "last_http_status", "last_oauth_error"):
                if key in diagnostic:
                    click.echo(f"{key}: {diagnostic[key]}", err=True)
        return
    emitted_reason = False
    if error.code.value.startswith("quick_test.") and error.details:
        target_name = error.details.get("target_name")
        reason = error.details.get("reason")
        url = error.details.get("url")
        candidates = error.details.get("candidates")
        if isinstance(target_name, str) and target_name:
            click.echo(f"Target: {target_name}", err=True)
        if isinstance(reason, str) and reason:
            click.echo(f"Reason: {reason}", err=True)
            emitted_reason = True
        if isinstance(url, str) and url:
            click.echo(f"URL: {url}", err=True)
        if isinstance(candidates, list) and candidates:
            labels = []
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                label = item.get("label") or item.get("candidate_id") or ""
                if isinstance(item_id, str) and item_id:
                    labels.append(f"{item_id} ({label})" if label and label != item_id else item_id)
                elif label:
                    labels.append(str(label))
            if labels:
                click.echo(f"Candidates: {', '.join(labels)}", err=True)
    if not error.details:
        return
    run_id = error.details.get("run_id")
    if isinstance(run_id, str) and run_id:
        click.echo(f"Run: {run_id}", err=True)
    stage = error.details.get("stage")
    if isinstance(stage, str) and stage:
        click.echo(f"Stage: {stage}", err=True)
    if not emitted_reason:
        reason = error.details.get("reason")
        if isinstance(reason, str) and reason:
            click.echo(f"Reason: {reason}", err=True)
    for prefix, label in (("wsb", "WSB Exit Code"), ("exec", "Sandbox Exec Exit Code"), ("guest", "Guest Exit Code")):
        rendered = _format_exit_code_value(error.details, prefix)
        if rendered is not None:
            click.echo(f"{label}: {rendered}", err=True)
    exception_type = error.details.get("exception_type")
    guest_exception_type = error.details.get("guest_exception_type")
    bootstrap_exception_type = error.details.get("bootstrap_exception_type")
    if isinstance(exception_type, str) and exception_type:
        extra_parts: list[str] = []
        if isinstance(guest_exception_type, str) and guest_exception_type:
            extra_parts.append(guest_exception_type)
        if isinstance(bootstrap_exception_type, str) and bootstrap_exception_type:
            extra_parts.append(f"bootstrap: {bootstrap_exception_type}")
        if extra_parts:
            click.echo(f"Diagnostic: {exception_type} ({', '.join(extra_parts)})", err=True)
        else:
            click.echo(f"Diagnostic: {exception_type}", err=True)
    elif isinstance(guest_exception_type, str) and guest_exception_type:
        click.echo(f"Diagnostic: {guest_exception_type}", err=True)
    elif isinstance(bootstrap_exception_type, str) and bootstrap_exception_type:
        click.echo(f"Diagnostic: bootstrap: {bootstrap_exception_type}", err=True)


def _error_exit_code(error: ApplicationError) -> ExitCode:
    if error.code == ApplicationErrorCode.RUN_CANCELLED:
        return ExitCode.INTERRUPTED
    mapping = {
        "request_validation": ExitCode.USAGE,
        "workspace_configuration": ExitCode.WORKSPACE,
        "configuration": ExitCode.WORKSPACE,
        "unavailable": ExitCode.UNAVAILABLE,
        "internal": ExitCode.INTERNAL,
    }
    return mapping[error.category.value]


def _context_operation(context: click.Context) -> str:
    parts: list[str] = []
    current: click.Context | None = context
    while current is not None and current.parent is not None:
        parts.append(current.info_name or current.command.name or "unknown")
        current = current.parent
    return ".".join(reversed(parts)) or "fsq"


main.add_command(make_sandbox_group(emit_terminal=_emit_terminal, emit_error=_application_error))
