"""Whose declarations the catalog's viewer builders pick up: hosted, organization, and the deployment's own config.

A ``config.yml`` instance is declared by the deployment itself: its entry's
``zero_data_retention`` and ``data_location``. A bad location declaration is
skipped, never raised and never sent raw, so a config changed after the load
costs one omission rather than a 500.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from gateway.core.config import GatewayConfig
from gateway.services.merged_catalog_service import (
    ZeroDataRetention,
    viewer_data_locations,
    viewer_zero_data_retention,
)
from gateway.services.providers import HostedProviderService
from gateway.services.tenancy import OrgProviderKeyService

RETENTION = ZeroDataRetention(
    hosted=frozenset({"berlin"}),
    organization=frozenset({"acme-box"}),
    deployment=frozenset({"home_lab"}),
)


def test_a_config_instance_is_declared_only_by_its_own_entry() -> None:
    assert RETENTION.declared("home_lab", "deployment") is True
    assert RETENTION.declared("other_box", "deployment") is False


def test_an_undeclared_config_instance_is_not_declared() -> None:
    # The default carries no deployment declaration, exactly as before config
    # instances could declare one.
    quiet = ZeroDataRetention(hosted=frozenset(), organization=frozenset())
    assert quiet.declared("home_lab", "deployment") is False


async def _no_names(*args: Any, **kwargs: Any) -> frozenset[str]:
    return frozenset()


async def _no_locations(*args: Any, **kwargs: Any) -> Any:
    return SimpleNamespace(providers={}, regions={})


def _hosted_stub() -> HostedProviderService:
    return cast(
        HostedProviderService,
        SimpleNamespace(zero_data_retention_names=_no_names, data_locations=_no_locations),
    )


def _org_keys_stub() -> OrgProviderKeyService:
    return cast(OrgProviderKeyService, SimpleNamespace(get_zero_data_retention_providers=_no_names))


@pytest.mark.asyncio
async def test_viewer_zero_data_retention_picks_up_config_declarations() -> None:
    config = GatewayConfig(
        providers={
            "home_lab": {"provider_type": "openai", "api_key": "k", "zero_data_retention": True},
            "quiet_box": {"provider_type": "openai", "api_key": "k", "zero_data_retention": False},
            "bare_box": {"provider_type": "openai", "api_key": "k"},
        }
    )
    found = await viewer_zero_data_retention(_hosted_stub(), _org_keys_stub(), None, config)
    assert found.deployment == frozenset({"home_lab"})
    assert found.hosted == frozenset()
    assert found.organization == frozenset()


@pytest.mark.asyncio
async def test_viewer_data_locations_picks_up_config_declarations() -> None:
    config = GatewayConfig(
        providers={
            "home_lab": {"provider_type": "openai", "api_key": "k", "data_location": "ca"},
            "quiet_box": {"provider_type": "openai", "api_key": "k"},
        }
    )
    found = await viewer_data_locations(_hosted_stub(), None, config=config)
    # The declaration is normalized the way the validator normalizes it.
    assert found.deployment == {"home_lab": ("CA",)}
    assert found.hosted == {}
    assert found.regions == {}


@pytest.mark.asyncio
async def test_viewer_data_locations_skips_a_bad_declaration() -> None:
    config = GatewayConfig(providers={"home_lab": {"provider_type": "openai", "api_key": "k", "data_location": "XX"}})
    found = await viewer_data_locations(_hosted_stub(), None, config=config)
    assert found.deployment == {}
