# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import inspect
import json
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fsq_agent.core import RuntimeSecretStore
from fsq_agent.models import RunEvent, RunEventSink
from fsq_agent.observation import ExecutionLogger


class RunEventEmitter:
    def __init__(self, logger: ExecutionLogger | None = None, sink: RunEventSink | None = None, *, secret_values: tuple[str, ...] = ()) -> None:
        self.logger = logger
        self.sink = sink
        self.sequence = 0
        self._secret_values = tuple(sorted({value for value in secret_values if value}, key=len, reverse=True))

    async def emit(self, event: RunEvent) -> None:
        self.sequence += 1
        values = _safe_event_value(event.model_dump(mode="json"), self._secret_values, preserve_keys=True)
        values["sequence"] = self.sequence
        sequenced = RunEvent.model_validate(values)
        if self.logger and event.type not in {"run_completed", "run_failed"}:
            self.logger.write_run_event(sequenced)
        if self.sink:
            result = self.sink(sequenced)
            if inspect.isawaitable(result):
                await result


def _safe_event_value(value, secret_values, *, preserve_keys=False, inspect_text_keys=False):
    if isinstance(value, dict):
        secret_keys = {
            "password",
            "passwd",
            "api_key",
            "apikey",
            "authorization",
            "proxy_authorization",
            "cookie",
            "set_cookie",
            "access_token",
            "refresh_token",
            "token",
            "id_token",
            "pwd",
            "private_values",
            "secret",
            "private_value",
            "client_secret",
            "api-key",
        }
        result = {}
        for key, item in value.items():
            raw_key = str(key)
            decoded = unquote(raw_key)
            sensitive_key = not preserve_keys and (
                any(secret in raw_key or secret in decoded for secret in secret_values) or (inspect_text_keys and _safe_event_value(raw_key, secret_values) != raw_key)
            )
            safe_key = "[REDACTED]" if sensitive_key else key
            label = decoded.strip().rstrip(":=").rstrip()
            normalized = re.sub(r"([a-z0-9])([A-Z])", lambda match: match[1] + "_" + match[2], label).casefold().replace("-", "_")
            result[safe_key] = "[REDACTED]" if normalized in secret_keys else _safe_event_value(item, secret_values, inspect_text_keys=inspect_text_keys)
        return result
    if isinstance(value, list):
        return [_safe_event_value(item, secret_values, inspect_text_keys=inspect_text_keys) for item in value]
    if not isinstance(value, str):
        return value
    parsed = None
    if value.lstrip().startswith(("{", "[")):
        overwritten: list[tuple[str, object]] = []

        def load_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, item in pairs:
                if key in result:
                    overwritten.append((key, result[key]))
                result[key] = item
            return result

        try:
            parsed = json.loads(value, object_pairs_hook=load_object)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            redacted = _safe_event_value(parsed, secret_values, inspect_text_keys=True)
            # Inspect discarded members as well as the surviving parsed structure.
            if redacted != parsed or any(_safe_event_value({key: item}, secret_values, inspect_text_keys=True) != {key: item} for key, item in overwritten):
                return json.dumps(redacted, ensure_ascii=False)
    for secret in sorted((item for item in secret_values if item), key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")

    # Decoded JSON was already inspected. Its quotes and delimiters aren't credential text.
    if isinstance(parsed, (dict, list)):
        return value

    def safe_url(match):
        try:
            safe = RuntimeSecretStore.sanitize_urls(match.group(), whole_url=True)
            parts = urlsplit(safe)
            params = parse_qsl(parts.query, keep_blank_values=True)
            query = [pair for key, item in params for pair in _safe_event_value({key: item}, secret_values).items()]
            if query == params:
                return safe
            return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        except ValueError:
            return "[REDACTED_URL]"

    value = re.sub(r"https?://[^\s<>\"']+", safe_url, value, flags=re.I)
    value = re.sub(r"(?im)\b(authorization|proxy[-_]authorization|cookie|set[-_]cookie)\s*[:=]\s*\S[^\r\n]*", r"\1=[REDACTED]", value)
    value = re.sub(r"(?i)\b(?:Bearer|Basic)\s+[^\s,;]+", "[REDACTED_AUTH]", value)
    value = re.sub(r"(?i)\b((?:access|refresh|id)[_-]?token|token|client[_-]?secret|password|passwd|pwd|api[_-]?key|authorization|cookie|secret)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED]", value)
    return value
