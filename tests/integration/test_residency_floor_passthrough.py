"""The organization residency floor binds every endpoint on the shared pass-through scaffold, not just chat.

The floor is set directly on the default organization's row and attestations
come from the config ``sovereignty:`` blocks, mirroring
``test_org_residency_floor.py``. What is new here is the endpoint coverage:
embeddings, rerank, audio and images each run through the shared pass-through
scaffold, which must enforce the floor on every path it serves. Every refusal
asserts the endpoint's provider SDK was never awaited; the embeddings money
path additionally asserts nothing was spent or left held.

A rerank refusal needs a cohere instance because the openai provider class does
not flag reranking, so a capability refusal (400) would land before the floor.
"""

import time
from collections.abc import Generator, Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from any_llm.constants import LLMProvider
from any_llm.types.completion import CreateEmbeddingResponse, Embedding, Usage
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlmodel import col

from gateway.core.config import API_KEY_HEADER, API_ROOT, GatewayConfig
from gateway.models.tenancy import Organization
from gateway.models.usage import UsageLog
from gateway.services import catalog as selectors
from gateway.services.provider_kwargs import ResolvedProvider

from .conftest import build_test_client

MONEY_USER = "floor-money-user"


@pytest.fixture
def floor_config(postgres_url: str) -> GatewayConfig:
    """Two openai instances (one unattested, one sovereign), a cohere one for rerank, and a
    sovereign cohere one that cannot transcribe, for the reroute case."""
    return GatewayConfig(
        database_url=postgres_url,
        master_key="test-master-key",
        host="127.0.0.1",
        port=8000,
        auto_migrate=False,
        require_pricing=False,
        providers={
            "plainbox": {
                "provider_type": "openai",
                "api_base": "https://plain.example/v1",
                "api_key": "***",
                "models": ["plain-m"],
            },
            "sovbox": {
                "provider_type": "openai",
                "api_base": "https://sov.example/v1",
                "api_key": "***",
                "models": ["sov-m"],
                "sovereignty": {"level": 3, "hosted_in": "CA", "operator_jurisdiction": "CA"},
            },
            "rerankbox": {
                "provider_type": "cohere",
                "api_key": "***",
                "models": ["rerank-m"],
            },
            "sovcoherebox": {
                "provider_type": "cohere",
                "api_key": "***",
                "models": ["whisper-m"],
                "sovereignty": {"level": 3, "hosted_in": "CA", "operator_jurisdiction": "CA"},
            },
        },
    )


@pytest.fixture
def floor_client(floor_config: GatewayConfig) -> Generator[TestClient]:
    yield from build_test_client(floor_config)


@pytest.fixture
def reroute_index(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A catalog id whose first offering is attested but cannot transcribe, and whose second can
    but is unattested, so resolution must land on the second."""

    # The app's selector refresher rebuilds the index on its first tick after boot, which would
    # clobber this one. Must be patched before the client boots, so it is listed first.
    async def no_refresher(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("gateway.main.run_selector_index_refresher", no_refresher)
    first = "sovcoherebox:whisper-m"
    second = "plainbox:whisper-m"
    catalog_id = "openai/whisper-m"
    rows = [
        selectors.OfferingRow(first, "sovcoherebox", "cohere", 0.1),
        selectors.OfferingRow(second, "plainbox", "openai", 0.2),
    ]
    selectors.set_selector_index(selectors.build_selector_index(rows, {catalog_id: ("whisper-m", (first, second))}))
    yield
    selectors.reset_selector_index()


def _set_floor(db_session_factory: Any, floor: str | None) -> None:
    """Set the default organization's residency_floor directly."""
    session = db_session_factory()
    try:
        org_id = session.execute(select(col(Organization.id)).limit(1)).scalars().first()
        assert org_id is not None
        session.execute(update(Organization).where(col(Organization.id) == org_id).values(residency_floor=floor))
        session.commit()
    finally:
        session.close()


def _mint_key_header(client: TestClient, master_key_header: dict[str, str]) -> dict[str, str]:
    response = client.post(f"{API_ROOT}/keys", json={"key_name": "floor-passthrough-key"}, headers=master_key_header)
    assert response.status_code == 200, response.text
    return {API_KEY_HEADER: f"Bearer {response.json()['key']}"}


def _row(make_session: Any, where: Any, *, timeout: float = 3.0) -> UsageLog:
    """The usage row matching ``where``, polled because a background log writer commits it."""
    deadline = time.monotonic() + timeout
    while True:
        with make_session() as db:
            row = cast(UsageLog | None, db.execute(select(UsageLog).where(where)).scalar_one_or_none())
            if row is not None:
                db.expunge(row)
                return row
        assert time.monotonic() < deadline, "the usage row was never written"
        time.sleep(0.1)


def _mock_embedding_response() -> CreateEmbeddingResponse:
    return CreateEmbeddingResponse(
        data=[Embedding(embedding=[0.1, 0.2, 0.3], index=0, object="embedding")],
        model="sov-m",
        object="list",
        usage=Usage(prompt_tokens=10, total_tokens=10),
    )


def _embeddings(client: TestClient, headers: dict[str, str], model: str) -> tuple[Any, AsyncMock]:
    mock = AsyncMock(return_value=_mock_embedding_response())
    with patch("gateway.api.routes.embeddings.aembedding", mock):
        response = client.post(f"{API_ROOT}/embeddings", json={"model": model, "input": "hello"}, headers=headers)
    return response, mock


def _rerank(client: TestClient, headers: dict[str, str], model: str) -> tuple[Any, AsyncMock]:
    mock = AsyncMock()
    with patch("gateway.api.routes.rerank.arerank", mock):
        response = client.post(
            f"{API_ROOT}/rerank",
            json={"model": model, "query": "q", "documents": ["a", "b"]},
            headers=headers,
        )
    return response, mock


def _transcribe(client: TestClient, headers: dict[str, str], model: str) -> tuple[Any, AsyncMock]:
    mock = AsyncMock()
    with patch("gateway.api.routes.audio.atranscription", mock):
        response = client.post(
            f"{API_ROOT}/audio/transcriptions",
            files={"file": ("test.mp3", b"audio-data", "audio/mpeg")},
            data={"model": model},
            headers=headers,
        )
    return response, mock


def _generate_image(client: TestClient, headers: dict[str, str], model: str) -> tuple[Any, AsyncMock]:
    mock = AsyncMock()
    with patch("gateway.api.routes.images.aimage_generation", mock):
        response = client.post(
            f"{API_ROOT}/images/generations", json={"model": model, "prompt": "a cute cat"}, headers=headers
        )
    return response, mock


# =============================================================================
# Embeddings
# =============================================================================


def test_floor_refuses_an_embedding_request(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _embeddings(floor_client, api_key_header, "plainbox:plain-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()


def test_floor_serves_an_attested_embedding(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _embeddings(floor_client, api_key_header, "sovbox:sov-m")
    assert response.status_code == 200, response.text
    provider.assert_awaited_once()
    row = _row(db_session_factory, col(UsageLog.provider) == "sovbox")
    # A served request under a floor carries its residency audit.
    assert row.residency_audit == {
        "requested_residency": None,
        "residency_source": "organization",
        "served_sovereignty_level": 3,
    }


def test_a_refused_embedding_gives_back_its_hold_and_spends_nothing(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    """The floor refuses after the price is held, so the hold must come back whole."""
    priced = floor_client.post(
        f"{API_ROOT}/pricing",
        json={
            "model_key": "plainbox:plain-m",
            "input_price_per_million": 1.0,
            "output_price_per_million": 0.0,
            "unit": "request",
        },
        headers=master_key_header,
    )
    assert priced.status_code == 200, priced.text
    budget = floor_client.post(f"{API_ROOT}/budgets", json={"max_budget": 100.0}, headers=master_key_header)
    assert budget.status_code == 200, budget.text
    user = floor_client.post(
        f"{API_ROOT}/users",
        json={"user_id": MONEY_USER, "budget_id": budget.json()["budget_id"]},
        headers=master_key_header,
    )
    assert user.status_code == 200, user.text
    key = floor_client.post(
        f"{API_ROOT}/keys", json={"key_name": "floor-money-key", "user_id": MONEY_USER}, headers=master_key_header
    )
    assert key.status_code == 200, key.text
    api_key_header = {API_KEY_HEADER: f"Bearer {key.json()['key']}"}
    _set_floor(db_session_factory, "sovereign")

    response, provider = _embeddings(floor_client, api_key_header, "plainbox:plain-m")

    assert response.status_code == 403, response.text
    provider.assert_not_awaited()
    account = floor_client.get(f"{API_ROOT}/users/{MONEY_USER}", headers=master_key_header).json()
    assert account["spend"] == pytest.approx(0.0)
    assert account["reserved"] == pytest.approx(0.0)
    row = _row(db_session_factory, col(UsageLog.user_id) == MONEY_USER)
    assert row.status_code == 403
    assert row.cost is None


# =============================================================================
# Rerank, audio, images: each endpoint's floor refusal
# =============================================================================


def test_floor_refuses_a_rerank_request(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _rerank(floor_client, api_key_header, "rerankbox:rerank-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()


def test_floor_refuses_a_transcription_request(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _transcribe(floor_client, api_key_header, "plainbox:plain-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()


def test_floor_refuses_an_image_request(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _generate_image(floor_client, api_key_header, "plainbox:plain-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()


# =============================================================================
# Reroute and hosted swap: the gate judges the instance that would serve
# =============================================================================


def test_a_reroute_below_the_floor_is_refused_on_the_serving_provider(
    reroute_index: None,
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    """The catalog id's attested first offering cannot transcribe, so resolution moves to the
    unattested second, and the floor refuses it by name."""
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    response, provider = _transcribe(floor_client, api_key_header, "openai/whisper-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()
    row = _row(db_session_factory, col(UsageLog.status_code) == 403)
    assert row.provider == "plainbox"


def test_a_hosted_swap_to_an_unattested_provider_is_refused(
    floor_client: TestClient,
    master_key_header: dict[str, str],
    db_session_factory: Any,
) -> None:
    """The served instance the hosted rung names, not the one asked for, clears the floor."""
    api_key_header = _mint_key_header(floor_client, master_key_header)
    _set_floor(db_session_factory, "sovereign")
    swapped = ResolvedProvider(
        instance="plainbox", provider=LLMProvider.OPENAI, model="plain-m", kwargs={"api_key": "sk-test"}
    )
    with patch("gateway.api.routes._passthrough.serve_on_hosted_provider", new=AsyncMock(return_value=swapped)):
        response, provider = _transcribe(floor_client, api_key_header, "sovbox:sov-m")
    assert response.status_code == 403
    assert "This organization's residency policy" in response.text
    provider.assert_not_awaited()
    row = _row(db_session_factory, col(UsageLog.status_code) == 403)
    assert row.provider == "plainbox"


# =============================================================================
# No floor: unchanged behavior
# =============================================================================


def test_no_floor_leaves_a_passthrough_request_unchanged(
    floor_client: TestClient,
    master_key_header: dict[str, str],
) -> None:
    api_key_header = _mint_key_header(floor_client, master_key_header)
    response, _ = _embeddings(floor_client, api_key_header, "plainbox:plain-m")
    assert response.status_code == 200, response.text
