# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from dataclasses import dataclass
from typing import Literal

from fsq_agent.config import Settings
from fsq_agent.models import ConfigurationError
from fsq_agent.providers._azure_openai import build_azure_openai_client_config, verify_azure_openai_credential
from fsq_agent.providers._deepseek import build_deepseek_client_config
from fsq_agent.providers._github_copilot import build_github_copilot_client_config
from fsq_agent.providers._google_gemini import build_google_gemini_client_config
from fsq_agent.providers._kimi import build_kimi_client_config
from fsq_agent.providers._openai import build_openai_client_config
from fsq_agent.providers._session import ModelProviderSession


class ModelProviderFactory:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def build_session(self) -> ModelProviderSession:
        provider = self.settings.agent_runtime.provider
        if provider == "deepseek":
            return ModelProviderSession(build_deepseek_client_config(self.settings))
        if provider == "google_gemini":
            return ModelProviderSession(build_google_gemini_client_config(self.settings))
        if provider == "kimi":
            return ModelProviderSession(build_kimi_client_config(self.settings))
        if provider == "github_copilot":
            return ModelProviderSession(build_github_copilot_client_config(self.settings))
        if provider == "azure_openai":
            return ModelProviderSession(build_azure_openai_client_config(self.settings))
        if provider == "openai":
            return ModelProviderSession(build_openai_client_config(self.settings))
        from fsq_agent.models import ConfigurationError

        raise ConfigurationError("Model Provider is not configured. Add a Provider in Control Plane Config.")

    def refresh_session(self) -> ModelProviderSession:
        return self.build_session()


def build_model_provider_session(settings: Settings) -> ModelProviderSession:
    return ModelProviderFactory(settings).build_session()


def prepare_model_provider_session(settings: Settings) -> ModelProviderSession:
    return ModelProviderFactory(settings).build_session()


def refresh_model_provider_session(settings: Settings) -> ModelProviderSession:
    return ModelProviderFactory(settings).refresh_session()


@dataclass(frozen=True)
class ProviderReadiness:
    ready: bool
    session_status: Literal["session_available", "sign_in_required", "temporarily_unavailable"]
    code: str
    message: str
    action: str


def _check_azure_credential_readiness(settings: Settings) -> ProviderReadiness:
    runtime = settings.agent_runtime
    base_url = runtime.base_url.strip()
    model = runtime.model.strip()
    if not model or not base_url.endswith("/openai/v1/"):
        return ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="The configured Azure OpenAI endpoint or model is invalid.",
            action="Verify the configured Azure OpenAI base URL and model, or reconfigure Provider.",
        )
    try:
        verify_azure_openai_credential(base_url=base_url)
    except ConfigurationError as exc:
        reason = exc.context.get("reason")
        if reason == "authentication":
            return ProviderReadiness(
                ready=False,
                session_status="sign_in_required",
                code="provider_sign_in_required",
                message="Azure credential authentication is required for Azure OpenAI.",
                action="Run 'az login' (or configure DefaultAzureCredential for this environment) and retry, or reconfigure Provider.",
            )
        if reason == "access_denied":
            return ProviderReadiness(
                ready=False,
                session_status="temporarily_unavailable",
                code="provider_temporarily_unavailable",
                message="The active Azure credential does not have access to this Azure OpenAI resource.",
                action="Ensure the signed-in Azure identity has the Cognitive Services OpenAI User role on this resource, or reconfigure Provider.",
            )
        if reason == "endpoint_not_found":
            return ProviderReadiness(
                ready=False,
                session_status="temporarily_unavailable",
                code="provider_temporarily_unavailable",
                message="The configured Azure OpenAI endpoint could not be verified.",
                action="Verify the configured Azure OpenAI base URL and retry, or reconfigure Provider.",
            )
        if reason == "dependency_unavailable":
            return ProviderReadiness(
                ready=False,
                session_status="temporarily_unavailable",
                code="provider_temporarily_unavailable",
                message="Azure Identity support (azure-identity) is unavailable in this environment.",
                action="Reinstall fsq-agent with its dependencies or configure Azure OpenAI with an API key.",
            )
        return ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="Azure OpenAI credential verification is temporarily unavailable.",
            action="Check network access and retry without changing the saved Provider.",
        )
    except Exception:  # noqa: BLE001 - readiness returns a safe classified result.
        return ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="Azure OpenAI credential verification is temporarily unavailable.",
            action="Retry without changing the saved Provider.",
        )
    return ProviderReadiness(
        ready=True,
        session_status="session_available",
        code="provider_session_available",
        message="Model Provider is ready for non-interactive use.",
        action="",
    )


def check_provider_readiness(settings: Settings) -> ProviderReadiness:
    if settings.agent_runtime.provider == "azure_openai" and settings.agent_runtime.azure_auth_mode == "credential":
        return _check_azure_credential_readiness(settings)
    session = None
    try:
        session = prepare_model_provider_session(settings)
    except ConfigurationError as exc:
        reason = exc.context.get("reason")
        auth_source = exc.context.get("auth_source")
        message = str(exc).casefold()
        if auth_source == "gh_cli":
            if reason in {"authentication", "gh_unavailable"}:
                return ProviderReadiness(
                    ready=False,
                    session_status="sign_in_required",
                    code="provider_sign_in_required",
                    message="GitHub CLI authentication is required for GitHub Copilot.",
                    action="Run 'gh auth login --web --git-protocol https' and retry, or reconfigure Provider in Control Plane Settings.",
                )
            if reason in {"access_denied", "no_eligible_models"}:
                return ProviderReadiness(
                    ready=False,
                    session_status="temporarily_unavailable",
                    code="provider_temporarily_unavailable",
                    message="The active GitHub CLI account does not have usable GitHub Copilot GPT model access.",
                    action="Confirm Copilot access for the active gh account, run 'gh auth switch', or reconfigure Provider.",
                )
        sign_in = reason == "authentication" or "authentication is not configured" in message
        if sign_in:
            return ProviderReadiness(
                ready=False,
                session_status="sign_in_required",
                code="provider_sign_in_required",
                message="The saved Provider session requires sign-in.",
                action="Sign in again from Control Plane Settings.",
            )
        return ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="The saved Provider session is temporarily unavailable.",
            action="Retry without changing the saved Provider.",
        )
    except Exception:  # noqa: BLE001 - readiness returns a safe classified result.
        return ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="The saved Provider session is temporarily unavailable.",
            action="Retry without changing the saved Provider.",
        )
    finally:
        if session is not None:
            session.close_sync()
    return ProviderReadiness(
        ready=True,
        session_status="session_available",
        code="provider_session_available",
        message="Model Provider is ready for non-interactive use.",
        action="",
    )
