"""The deployment-wide key list sees every key, and only an operator sees it.

``/api/v1/admin/keys`` is the key-list twin of ``/api/v1/admin/organizations``:
where that lists every organization, this lists every API key, a key's
organization being its workspace's. The suite builds the two-organization world
``test_admin_organizations.py`` uses and asserts:

- an operator lists keys in organizations it is not a member of, newest first
  with the id as the tie-break, and no row carries secret material;
- each filter and their combination narrow the page and the count together, and
  a non-final page still counts the whole filtered set;
- a member of one organization is refused with 404, and a workspace key or no
  credential at all with 401.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT, GatewayConfig
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.models.users import User as AttributionUser
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token

from .conftest import declared_test_providers, shared_test_config

_PATH = f"{API_ROOT}/admin/keys"

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def test_config(postgres_url: str) -> GatewayConfig:
    """The shared config, minus the startup bootstrap key: this module counts
    every key on the deployment, and a bootstrap key would be one it never seeded.
    """
    config = shared_test_config(postgres_url, declared_test_providers())
    config.bootstrap_api_key = False
    return config


@dataclass
class _World:
    """Alpha with two workspaces, members and keys, and Beta holding the operator."""

    alpha: uuid.UUID
    beta: uuid.UUID
    alpha_one: uuid.UUID
    alpha_two: uuid.UUID
    beta_one: uuid.UUID
    alpha_user: uuid.UUID
    operator_cookie: str = field(default="")


def _identity(
    session: Session,
    *,
    email: str,
    organization_id: uuid.UUID,
    role: str = "member",
    membership_status: str = "active",
    is_superuser: bool = False,
) -> tuple[uuid.UUID, str]:
    user = User(
        email=email,
        full_name=email.split("@")[0].title(),
        active_organization_id=organization_id,
        is_superuser=is_superuser,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    # ``api_keys.user_id`` is a FK to the attribution table, not the identity
    # table, so mint the row the production flows would mint before any key
    # names this identity.
    session.add(AttributionUser(user_id=str(user.id), alias=f"User {user.id}"))
    session.add(
        OrganizationMember(organization_id=organization_id, user_id=user.id, role=role, status=membership_status)
    )
    token = f"otari-sess-{email}"
    session.add(
        DashboardSession(
            token_hash=hash_session_token(token),
            user_id=user.id,
            created_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(hours=12),
        )
    )
    session.commit()
    return user.id, token


def _key(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    label: str,
    is_active: bool = True,
    age_days: int,
) -> APIKey:
    return APIKey(
        id=f"itest-{label}",
        key_hash=f"hash-itest-{label}",
        workspace_id=workspace_id,
        user_id=str(user_id),
        is_active=is_active,
        created_at=_EPOCH + timedelta(days=age_days),
    )


@pytest.fixture
def world(client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]) -> _World:
    """Alpha holding two workspaces and three keys, Beta one workspace and one key, an operator in Beta only."""
    # One master-key call provisions the tenancy root, so the organizations built
    # below sit beside a real default rather than replacing it.
    assert client.get(f"{API_ROOT}/organizations/me", headers=master_key_header).status_code == status.HTTP_200_OK

    session = db_session_factory()
    try:
        alpha = Organization(name="Alpha", slug="alpha")
        beta = Organization(name="Beta", slug="beta")
        session.add_all([alpha, beta])
        session.commit()
        for organization in (alpha, beta):
            session.refresh(organization)

        alpha_one = Workspace(name="Alpha one", organization_id=alpha.id)
        alpha_two = Workspace(name="Alpha two", organization_id=alpha.id)
        beta_one = Workspace(name="Beta one", organization_id=beta.id)
        session.add_all([alpha_one, alpha_two, beta_one])
        session.commit()
        for workspace in (alpha_one, alpha_two, beta_one):
            session.refresh(workspace)

        alpha_user, _ = _identity(session, email="member@alpha.test", organization_id=alpha.id)
        beta_user, _ = _identity(session, email="holder@beta.test", organization_id=beta.id)
        # k1 and k3 share a creation day, so the id tie-break has to answer;
        # k4 belongs to the Beta member, so the operator's own organization
        # holds a key too.
        session.add_all(
            [
                _key(alpha_one.id, alpha_user, label="k1", age_days=3),
                _key(alpha_one.id, alpha_user, label="k2", is_active=False, age_days=1),
                _key(alpha_two.id, alpha_user, label="k3", age_days=3),
                _key(beta_one.id, beta_user, label="k4", age_days=2),
            ]
        )
        session.commit()

        built = _World(
            alpha=alpha.id,
            beta=beta.id,
            alpha_one=alpha_one.id,
            alpha_two=alpha_two.id,
            beta_one=beta_one.id,
            alpha_user=alpha_user,
        )
        # A superuser is a deployment operator, and it is a member of Beta only.
        built.operator_cookie = _identity(
            session, email="root@beta.test", organization_id=beta.id, role="owner", is_superuser=True
        )[1]
        return built
    finally:
        session.close()


def _get(
    client: TestClient, cookie: str, params: dict[str, str | int | bool] | None = None
) -> tuple[int, dict[str, Any]]:
    client.cookies.set(SESSION_COOKIE_NAME, cookie)
    try:
        response = client.get(_PATH, params=params)
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        return response.status_code, body
    finally:
        client.cookies.clear()


def _ids(body: dict[str, Any]) -> list[str]:
    return [row["id"] for row in body["data"]]


# =============================================================================
# Visibility: the deployment lists every key, secret-free
# =============================================================================


def test_an_operator_lists_keys_in_organizations_it_does_not_belong_to(client: TestClient, world: _World) -> None:
    """The operator holds a Beta membership only, yet every Alpha key answers."""
    code, body = _get(client, world.operator_cookie)
    assert code == status.HTTP_200_OK, body
    assert body["count"] == len(body["data"]) == 4
    assert _ids(body) == ["itest-k1", "itest-k3", "itest-k4", "itest-k2"]
    # Newest first, the id breaking the k1/k3 tie.
    assert "key_hash" not in str(body)
    assert "hash-itest-" not in str(body)
    for row in body["data"]:
        assert {"key", "secret", "key_hash"}.isdisjoint(row)


def test_the_deployment_master_key_lists_every_key_newest_first(
    client: TestClient, world: _World, master_key_header: dict[str, str]
) -> None:
    response = client.get(_PATH, headers=master_key_header)
    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["count"] == len(body["data"]) == 4
    assert _ids(body) == ["itest-k1", "itest-k3", "itest-k4", "itest-k2"]
    created = [row["created_at"] for row in body["data"]]
    assert created == sorted(created, reverse=True)


# =============================================================================
# Filters: the page and the count narrow together
# =============================================================================


def test_each_filter_narrows_the_page_and_the_count(client: TestClient, world: _World) -> None:
    by_organization, organization_body = _get(client, world.operator_cookie, {"organization_id": str(world.alpha)})
    by_workspace, workspace_body = _get(client, world.operator_cookie, {"workspace_id": str(world.alpha_one)})
    by_user, user_body = _get(client, world.operator_cookie, {"user_id": str(world.alpha_user)})
    inactive, inactive_body = _get(client, world.operator_cookie, {"is_active": False})

    assert by_organization == status.HTTP_200_OK
    assert _ids(organization_body) == ["itest-k1", "itest-k3", "itest-k2"]
    assert organization_body["count"] == 3
    assert by_workspace == status.HTTP_200_OK
    assert _ids(workspace_body) == ["itest-k1", "itest-k2"]
    assert workspace_body["count"] == 2
    assert by_user == status.HTTP_200_OK
    assert _ids(user_body) == ["itest-k1", "itest-k3", "itest-k2"]
    assert user_body["count"] == 3
    assert inactive == status.HTTP_200_OK
    assert _ids(inactive_body) == ["itest-k2"]
    assert inactive_body["count"] == 1


def test_the_filters_combine_and_a_non_final_page_counts_the_whole_set(client: TestClient, world: _World) -> None:
    """limit=2 on the Alpha keys is a non-final page of the 3, so the count
    stays 3, the second page carries the third key without a repeat, and a
    combined filter that matches nothing counts zero.
    """
    first, first_body = _get(client, world.operator_cookie, {"organization_id": str(world.alpha), "limit": 2})
    second, second_body = _get(
        client, world.operator_cookie, {"organization_id": str(world.alpha), "skip": 2, "limit": 2}
    )
    combined, combined_body = _get(
        client, world.operator_cookie, {"organization_id": str(world.beta), "is_active": False}
    )

    assert first == second == combined == status.HTTP_200_OK
    assert _ids(first_body) == ["itest-k1", "itest-k3"]
    assert first_body["count"] == 3
    assert _ids(second_body) == ["itest-k2"]
    assert second_body["count"] == 3
    assert not {"itest-k1", "itest-k3"} & set(_ids(second_body))
    assert combined_body["data"] == []
    assert combined_body["count"] == 0


# =============================================================================
# The gate
# =============================================================================


def test_a_member_of_one_organization_is_refused(client: TestClient, world: _World) -> None:
    """404, the answer the rest of the admin surface gives: the route's existence stays quiet."""
    code, _ = _get(client, "otari-sess-member@alpha.test")
    assert code == status.HTTP_404_NOT_FOUND


def test_a_workspace_key_or_no_credential_is_refused(
    client: TestClient, world: _World, master_key_header: dict[str, str]
) -> None:
    assert client.get(_PATH).status_code == status.HTTP_401_UNAUTHORIZED
    created = client.post(f"{API_ROOT}/keys", json={"key_name": "plain"}, headers=master_key_header)
    assert created.status_code == status.HTTP_200_OK, created.text
    assert client.get(_PATH, headers={"Otari-Key": created.json()["key"]}).status_code == status.HTTP_401_UNAUTHORIZED
