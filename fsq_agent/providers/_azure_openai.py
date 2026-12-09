# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from fsq_agent.agent_engine import EngineError
from fsq_agent.models import ConfigurationError
from fsq_agent.providers._client_config import ProviderClientConfig

if TYPE_CHECKING:
    from fsq_agent.config import Settings

AZURE_COGNITIVE_SERVICES_SCOPE = "https://cognitiveservices.azure.com/.default"
_MAX_RESPONSE_BYTES = 1024 * 1024
_CREDENTIAL_ERROR_MESSAGES = {
    "invalid_candidate": "Azure OpenAI endpoint or model configuration is invalid.",
    "authentication": "Azure credential authentication failed for Azure OpenAI.",
    "access_denied": "The active Azure credential does not have access to this Azure OpenAI resource.",
    "endpoint_not_found": "The configured Azure OpenAI endpoint could not be found.",
    "rate_limited": "Azure OpenAI credential verification was rate limited.",
    "timeout": "Azure OpenAI credential verification timed out.",
    "network": "Azure OpenAI credential verification is unavailable.",
    "malformed_response": "Azure OpenAI returned an invalid response during credential verification.",
    "dependency_unavailable": "Azure Identity support (azure-identity) is unavailable.",
}


def _credential_failure(reason: str) -> ConfigurationError:
    return ConfigurationError(
        _CREDENTIAL_ERROR_MESSAGES[reason],
        context={"provider": "azure_openai", "auth_mode": "credential", "reason": reason},
    )


def _import_azure_identity() -> tuple[type[Any], type[BaseException], type[BaseException]]:
    try:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import CredentialUnavailableError, DefaultAzureCredential
    except ImportError:
        raise _credential_failure("dependency_unavailable") from None
    return DefaultAzureCredential, CredentialUnavailableError, ClientAuthenticationError


def _validate_credential_base_url(base_url: str) -> str:
    if not isinstance(base_url, str):
        raise _credential_failure("invalid_candidate")
    normalized = base_url.strip()
    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not normalized.endswith("/openai/v1/"):
        raise _credential_failure("invalid_candidate")
    return normalized


def _construct_credential(
    default_cred_cls: type[Any],
    cred_unavail_cls: type[BaseException],
    client_auth_cls: type[BaseException],
) -> Any:
    try:
        return default_cred_cls()
    except (cred_unavail_cls, client_auth_cls):
        raise _credential_failure("authentication") from None
    except TimeoutError:
        raise _credential_failure("timeout") from None
    except Exception:  # noqa: BLE001 - keep credential-chain errors safe without disclosing details.
        raise _credential_failure("network") from None


def _acquire_token_sync(
    credential: Any,
    cred_unavail_cls: type[BaseException],
    client_auth_cls: type[BaseException],
) -> str:
    try:
        access_token = credential.get_token(AZURE_COGNITIVE_SERVICES_SCOPE)
    except (cred_unavail_cls, client_auth_cls):
        raise _credential_failure("authentication") from None
    except TimeoutError:
        raise _credential_failure("timeout") from None
    except Exception:  # noqa: BLE001 - keep credential-chain errors safe without disclosing details.
        raise _credential_failure("network") from None
    token = getattr(access_token, "token", "")
    if not isinstance(token, str) or not token.strip():
        raise _credential_failure("authentication")
    return token


def _close_credential_quietly(credential: Any) -> None:
    close_fn = getattr(credential, "close", None)
    if callable(close_fn):
        with suppress(Exception):
            close_fn()


def verify_azure_openai_credential(*, base_url: str) -> None:
    normalized_url = _validate_credential_base_url(base_url)
    default_cred_cls, cred_unavail_cls, client_auth_cls = _import_azure_identity()
    credential = _construct_credential(default_cred_cls, cred_unavail_cls, client_auth_cls)
    try:
        token = _acquire_token_sync(credential, cred_unavail_cls, client_auth_cls)
    finally:
        _close_credential_quietly(credential)

    payload = bytearray()
    try:
        with (
            httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=False) as client,
            client.stream(
                "GET",
                f"{normalized_url}models",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            ) as response,
        ):
            status = response.status_code
            if status != 200:
                if 300 <= status < 400:
                    raise _credential_failure("malformed_response")
                if status == 401:
                    raise _credential_failure("authentication")
                if status == 403:
                    raise _credential_failure("access_denied")
                if status == 404:
                    raise _credential_failure("endpoint_not_found")
                if status == 429:
                    raise _credential_failure("rate_limited")
                raise _credential_failure("network")
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(payload) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise _credential_failure("malformed_response")
                payload.extend(chunk)
    except ConfigurationError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise _credential_failure("timeout") from None
    except httpx.DecodingError:
        raise _credential_failure("malformed_response") from None
    except httpx.HTTPError:
        raise _credential_failure("network") from None
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        raise _credential_failure("malformed_response") from None
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise _credential_failure("malformed_response")


def build_azure_openai_client_config(settings: Settings) -> ProviderClientConfig:
    runtime_settings = settings.agent_runtime
    auth_mode = runtime_settings.azure_auth_mode
    if auth_mode not in {"api_key", "credential"}:
        raise ConfigurationError(
            "Azure OpenAI authentication mode is invalid.",
            context={"provider": "azure_openai", "reason": "invalid_candidate"},
        )
    base_url = runtime_settings.base_url.strip()
    if not base_url.endswith("/openai/v1/"):
        raise ConfigurationError(
            "Azure OpenAI base URL must use the /openai/v1/ form.",
            context={"base_url": base_url},
        )
    model = runtime_settings.model.strip()
    if not model:
        raise ConfigurationError("Azure OpenAI model deployment name is required.")

    if auth_mode == "api_key":
        api_key = runtime_settings.api_key
        if not api_key:
            raise ConfigurationError("Azure OpenAI API key is not configured.")
        if api_key.lower().startswith("replace-with"):
            raise ConfigurationError("Azure OpenAI API key still contains a placeholder value.")
        return ProviderClientConfig(
            provider="azure_openai",
            model=model,
            api_key=api_key,
            base_url=base_url,
            metadata={"endpoint_family": "azure_openai", "auth_mode": "api_key"},
            model_name_is_deployment=True,
        )

    normalized_url = _validate_credential_base_url(base_url)
    default_cred_cls, cred_unavail_cls, client_auth_cls = _import_azure_identity()
    credential = _construct_credential(default_cred_cls, cred_unavail_cls, client_auth_cls)
    try:
        _acquire_token_sync(credential, cred_unavail_cls, client_auth_cls)
    except BaseException:
        _close_credential_quietly(credential)
        raise

    cred_lock = threading.Lock()
    active_credential: Any | None = credential

    def _close_credential() -> None:
        nonlocal active_credential
        with cred_lock:
            current = active_credential
            active_credential = None
        if current is not None:
            close_fn = getattr(current, "close", None)
            if callable(close_fn):
                close_fn()

    def _ensure_credential() -> Any:
        nonlocal active_credential
        with cred_lock:
            if active_credential is None:
                try:
                    active_credential = _construct_credential(default_cred_cls, cred_unavail_cls, client_auth_cls)
                except ConfigurationError as exc:
                    reason = exc.context.get("reason")
                    if reason == "authentication":
                        raise EngineError("authentication", "Azure credential authentication failed for Azure OpenAI.") from None
                    if reason == "timeout":
                        raise EngineError("timeout", "Azure credential token acquisition timed out.") from None
                    raise EngineError("unavailable", "Azure credential token acquisition failed.") from None
            return active_credential

    async def _get_token() -> str:
        current = await asyncio.to_thread(_ensure_credential)
        try:
            access_token = await asyncio.to_thread(current.get_token, AZURE_COGNITIVE_SERVICES_SCOPE)
        except (cred_unavail_cls, client_auth_cls):
            raise EngineError("authentication", "Azure credential authentication failed for Azure OpenAI.") from None
        except TimeoutError:
            raise EngineError("timeout", "Azure credential token acquisition timed out.") from None
        except Exception:  # noqa: BLE001 - keep async token acquisition errors safe.
            raise EngineError("unavailable", "Azure credential token acquisition failed.") from None
        token = getattr(access_token, "token", "")
        if not isinstance(token, str) or not token.strip():
            raise EngineError("authentication", "Azure credential returned an empty access token.")
        return token

    return ProviderClientConfig(
        provider="azure_openai",
        model=model,
        api_key=_get_token,
        base_url=normalized_url,
        metadata={"endpoint_family": "azure_openai", "auth_mode": "credential"},
        model_name_is_deployment=True,
        on_close=_close_credential,
    )
