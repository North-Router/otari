"""Lives in the service layer because model_discovery_service renders the same text and services may
not import gateway.api.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from gateway.core.error_details import ProviderDetail
from gateway.log_config import _LOG_PLACEHOLDER, logger
from gateway.secret_shapes import CREDENTIAL_SHAPES, REDACTION_PLACEHOLDER

PASSTHROUGH_PROVIDER_ERROR_DETAIL = "The request could not be completed by the provider"

# Providers occasionally echo the offending request back in the error body, so an exposed message is
# capped.
MAX_EXPOSED_DETAIL_CHARS = 400
# Applied in order so a URL is masked before the trailing catch-all can pick apart its path.
_SECRET_SHAPES: tuple[re.Pattern[str], ...] = (
    *CREDENTIAL_SHAPES,
    # A managed-model request runs on the platform's provider account; naming it would reveal whose
    # credentials served a workspace user.
    re.compile(r"\b(?:org|proj|acct|account)[-_][A-Za-z0-9]{6,}", re.IGNORECASE),
    # An AWS resource name (ARN) holds the operator's account ID and the names of its resources.
    re.compile(r"\barn:aws[a-z-]*:[A-Za-z0-9:/_.+=@*-]+", re.IGNORECASE),
    # A self-hosted or proxied api_base is gateway topology the caller should not learn, and a
    # credential is sometimes embedded in one.
    re.compile(r"\bhttps?://\S+", re.IGNORECASE),
    # Azure OpenAI and Mistral issue prefixless 32-character API keys.
    re.compile(r"\b[A-Za-z0-9]{32}\b"),
    # Catch-all for key material with no recognizable prefix: long unbroken alphanumeric runs are
    # tokens, not prose.
    re.compile(r"[A-Za-z0-9_-]{40,}"),
    # Masks any whole 12-digit number, since a bare AWS account ID has no other marker; runs after
    # the key shapes.
    re.compile(r"(?<![\d.])\d{4}-?\d{4}-?\d{4}(?!\.?\d)"),
)

# Echoed requests can hold prompt text or tool arguments, so payload-shaped text is rejected whole;
# text after Cohere's invalid request: is exempt.
_PAYLOAD_ECHO = re.compile(
    r"(?:[\"']?(?:messages|input|prompt|tools?|tool_calls|response|request_body|body|content|input_value)[\"']?\s*[:=]|(?<!invalid\s)[\"']?request[\"']?\s*[:=]|[\"']?request[\"']?\s*[:=]\s*[\"'{[]|\b(?:messages|input|tools?|tool_calls)(?:\.\d+|\[[^]]+\])+\.(?:content|input_value)\s*:\s*(?:(?:input_)?value\s*=|[\"'{[]))",
    re.IGNORECASE,
)


def redact_upstream_message(message: str) -> str:
    """The same text is persisted on the usage row every workspace member reads, so it is redacted
    before storing as well as before returning.
    """
    redacted = message.strip()
    if _PAYLOAD_ECHO.search(redacted):
        return ""
    for pattern in _SECRET_SHAPES:
        redacted = pattern.sub(REDACTION_PLACEHOLDER, redacted)
    redacted = " ".join(redacted.split())
    if len(redacted) > MAX_EXPOSED_DETAIL_CHARS:
        redacted = redacted[: MAX_EXPOSED_DETAIL_CHARS - len("...")].rstrip() + "..."
    return redacted


# Past this size a message is a provider echoing a whole request body back, and the shape
# regexes would run over all of it only to reject it. The guard has to sit before the echo
# check: a cap applied after redaction would already have paid for those regexes, and one
# applied before it could cut the marker that triggers the rejection.
_MAX_EXCEPTION_TEXT_CHARS = 16384


def _class_floor(exc: BaseException) -> str:
    """The class name, with the HTTP status when the exception carries one, so a message redacted
    whole still says what kind of failure it was."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return f"{type(exc).__name__} (HTTP {status})"
    return type(exc).__name__


def logged_exception_text(exc: BaseException) -> str:
    """Providers occasionally echo the offending request back in the error body, so the exception
    text is redacted before a log line exactly as it is before the usage row. The class name is the
    floor, so a message redacted whole still leaves a debuggable line.
    """
    text = str(exc)
    if len(text) > _MAX_EXCEPTION_TEXT_CHARS:
        return _class_floor(exc)
    redacted = redact_upstream_message(text)
    explanatory = redacted.replace(REDACTION_PLACEHOLDER, "")
    if not any(char.isalpha() for char in explanatory):
        return _class_floor(exc)
    # Rich renders log messages as markup, which would read "[redacted]" as a style tag and
    # print nothing; the placeholder that shows is the one log_config masks with.
    return redacted.replace(REDACTION_PLACEHOLDER, _LOG_PLACEHOLDER)


@asynccontextmanager
async def settlement_guard(provider: str, model: str) -> AsyncIterator[None]:
    """Guards the settlement awaits of a request the provider already failed. One of them raising
    chains the provider's raw text through ``__context__`` into every log of the escaping error,
    so the failure is logged here redacted and the chain is broken before it escapes.
    """
    try:
        yield
    except Exception as settle_err:
        logger.error(
            "Settlement failed while handling a provider error for %s:%s: %s",
            provider,
            model,
            logged_exception_text(settle_err),
        )
        settle_err.__suppress_context__ = True
        raise


def redacted_upstream_detail(message: str, fallback: str) -> str:
    redacted = redact_upstream_message(message)
    explanatory = redacted.replace("[redacted]", "")
    if not any(char.isalpha() for char in explanatory):
        return fallback
    return redacted


def stored_error_message(error: str | None) -> str | None:
    """Redacting at write time covers every reader of UsageLog.error_message, which includes
    viewers.
    """
    if error is None:
        return None
    return redacted_upstream_detail(error, ProviderDetail.ERROR)
