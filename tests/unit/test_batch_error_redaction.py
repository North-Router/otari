import logging
import traceback
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from any_llm import LLMProvider
from any_llm.types.batch import BatchResultError
from fastapi import HTTPException
from fastapi.testclient import TestClient

from gateway.api.deps import reset_config
from gateway.api.routes.batches import _retrieve_batch_or_502
from gateway.core.config import API_ROOT, GatewayConfig
from gateway.core.database import reset_db
from gateway.core.error_details import ProviderDetail
from gateway.main import create_app
from gateway.services.inference import BatchLineError

_SECRET = "sk-proj-AAAAAAAAAAAAAAAAAAAAAAAA"
_GITHUB_TOKEN = "gho_" + "A1b2" * 9


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("invalid_request_error", "Request body is invalid"),
        ("model_not_found", "The requested model was not found"),
        ("unprocessable_entity", "The request cannot be processed"),
        ("rate_limit_error", "You exceeded your per-minute rate limit"),
        ("400", "Request body is invalid"),
    ],
)
def test_caller_actionable_line_errors_pass_redacted_provider_text(code: str, message: str) -> None:
    raw = f"{message}. Request to https://provider.example failed with key {_SECRET}"

    result = BatchLineError.of(BatchResultError(code=code, message=raw))

    assert result.public["code"] == code
    assert message in result.public["message"]
    assert _SECRET not in result.public["message"]


@pytest.mark.parametrize(
    ("code", "message", "detail"),
    [
        ("authentication_error", f"invalid x-api-key {_SECRET}", ProviderDetail.CREDENTIALS),
        ("server_error", "provider internal details", ProviderDetail.ERROR),
        ("unknown", "provider internal details", ProviderDetail.ERROR),
        (None, None, ProviderDetail.ERROR),
    ],
)
def test_gateway_side_line_errors_use_fixed_public_text(code: str | None, message: str | None, detail: str) -> None:
    result = BatchLineError.of(BatchResultError(code=code, message=message))  # type: ignore[arg-type]

    assert result.public["message"] == detail


def test_an_exhausted_provider_account_reads_as_billing_not_a_bad_request() -> None:
    error = BatchResultError(
        code="invalid_request_error",
        message="Your credit balance is too low to access the Anthropic API.",
    )

    result = BatchLineError.of(error)

    assert result.public["message"] == ProviderDetail.BILLING


def test_a_failed_batch_create_stores_provider_text_redacted(tmp_path: Path) -> None:
    """Every workspace member reads the usage row, so the create failure is redacted like the result lines."""
    config = GatewayConfig(
        database_url=f"sqlite:///{tmp_path / 'batches.db'}",
        master_key="test-master-key",
        require_pricing=False,
        providers={"openai": {"api_key": "test-openai-key"}},
        import_configured_providers=False,
    )
    headers = {"Authorization": "Bearer test-master-key"}
    user = "batch-create-redaction-user"
    upstream_error = (
        f"provider down: submission to https://api.openai.com/v1/batches failed "
        f"with key {_SECRET} and {_GITHUB_TOKEN} nonsense"
    )

    class _SupportsBatch:
        SUPPORTS_BATCH = True

    try:
        with TestClient(create_app(config)) as client:
            assert client.post(f"{API_ROOT}/users", json={"user_id": user}, headers=headers).status_code == 200
            with (
                patch(
                    "gateway.api.routes.batches.acreate_batch",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError(upstream_error),
                ),
                patch("gateway.api.routes.batches.AnyLLM.get_provider_class", return_value=_SupportsBatch),
            ):
                response = client.post(
                    f"{API_ROOT}/batches",
                    json={
                        "model": "openai:gpt-4o-mini",
                        "user": user,
                        "requests": [{"custom_id": "req-1", "body": {"messages": [{"role": "user", "content": "Hi"}]}}],
                    },
                    headers=headers,
                )
            assert response.status_code == 502, response.text
            assert _SECRET not in response.text

            rows = client.get(f"{API_ROOT}/users/{user}/usage", headers=headers).json()
            stored = next(
                row["error_message"] for row in rows if row["endpoint"] == "/v1/batches" and row["status"] == "error"
            )
            assert "provider down" in stored
            assert _SECRET not in stored
            assert _GITHUB_TOKEN not in stored
            assert "https://api.openai.com" not in stored
    finally:
        reset_config()
        reset_db()


@pytest.mark.asyncio
async def test_the_batch_retrieve_line_redacts_the_providers_echo_of_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider error body can echo the caller's prompt back; the log line gets the same
    treatment as the usage row, and the exception class name is the floor.
    """
    canary = "summarize the secret patent draft verbatim"

    async def failing_retrieve(**_kwargs: Any) -> Any:
        raise RuntimeError(f'Invalid request: messages: [{{"role":"user","content":"{canary}"}}]')

    monkeypatch.setattr("gateway.api.routes.batches.aretrieve_batch", failing_retrieve)
    gateway_logger = logging.getLogger("gateway")
    gateway_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=gateway_logger.name):
            with pytest.raises(HTTPException):
                await _retrieve_batch_or_502(LLMProvider.OPENAI, "batch-1", "openai", {})
    finally:
        gateway_logger.removeHandler(caplog.handler)

    [record] = [r for r in caplog.records if r.getMessage().startswith("Batch retrieve failed for")]
    assert canary not in record.getMessage()
    assert "RuntimeError" in record.getMessage()


def test_a_batch_create_settlement_failure_does_not_chain_the_providers_echo(tmp_path: Path) -> None:
    """A refund failing under a provider error that echoed the request must not carry that text
    into the escaping error's chain, or every log of it prints the caller's prompt.
    """
    canary = "summarize the secret patent draft verbatim"
    config = GatewayConfig(
        database_url=f"sqlite:///{tmp_path / 'batches.db'}",
        master_key="test-master-key",
        require_pricing=False,
        providers={"openai": {"api_key": "test-openai-key"}},
        import_configured_providers=False,
    )
    headers = {"Authorization": "Bearer test-master-key"}
    user = "batch-create-guard-user"

    class _SupportsBatch:
        SUPPORTS_BATCH = True

    async def failing_refund(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the refund failed")

    try:
        with TestClient(create_app(config)) as client:
            assert client.post(f"{API_ROOT}/users", json={"user_id": user}, headers=headers).status_code == 200
            with (
                patch(
                    "gateway.api.routes.batches.acreate_batch",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError(f'Invalid request: messages: [{{"role":"user","content":"{canary}"}}]'),
                ),
                patch("gateway.api.routes.batches.refund_reservation", new=failing_refund),
                patch("gateway.api.routes.batches.AnyLLM.get_provider_class", return_value=_SupportsBatch),
            ):
                with pytest.raises(RuntimeError, match="the refund failed") as escaped:
                    client.post(
                        f"{API_ROOT}/batches",
                        json={
                            "model": "openai:gpt-4o-mini",
                            "user": user,
                            "requests": [
                                {"custom_id": "req-1", "body": {"messages": [{"role": "user", "content": "Hi"}]}}
                            ],
                        },
                        headers=headers,
                    )
            formatted = "".join(traceback.format_exception(escaped.value))
            assert canary not in formatted
            assert "messages" not in formatted
            assert "the refund failed" in formatted
    finally:
        reset_config()
        reset_db()


def test_a_numeric_error_code_is_classified_as_its_http_status() -> None:
    # Bedrock reports a line's errorCode as a number, which the adapter passes through unconverted.
    code: Any = 429

    result = BatchLineError.of(BatchResultError(code=code, message="Too many tokens, please wait"))

    assert result.public == {"code": "429", "message": "Too many tokens, please wait"}
    assert result.logged_status == 429
