"""The deployment-wide organization list sees every organization, and only an operator sees it.

``/api/v1/admin/organizations`` is the org-list twin of ``/api/v1/admin/usage``:
the usage reads enumerate an organization only where it recorded usage, so this
lists every organization row instead. The suite builds the two-organization
world ``test_admin_deployment_usage.py`` uses, with no usage anywhere, and asserts:

- an operator lists both organizations, the one it is not a member of included,
  each with its active members, workspaces and keys counted;
- an ended membership does not count, and an organization holding nothing lists
  with zeros;
- the tenant organization list beside it still lists only the caller's own;
- a member of one organization is refused with 404.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token

_PATH = f"{API_ROOT}/admin/organizations"


@dataclass
class _World:
    """Alpha with members, workspaces and keys, Beta holding the operator, and Gamma holding nothing."""

    alpha: uuid.UUID
    beta: uuid.UUID
    gamma: uuid.UUID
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


def _key(workspace_id: uuid.UUID, *, is_active: bool = True) -> APIKey:
    key_id = str(uuid.uuid4())
    return APIKey(id=key_id, key_hash=f"hash-{key_id}", workspace_id=workspace_id, is_active=is_active)


@pytest.fixture
def world(client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]) -> _World:
    """Three tenants, an operator session in Beta, and members in Alpha only."""
    # One master-key call provisions the tenancy root, so the organizations built
    # below sit beside a real default rather than replacing it.
    assert client.get(f"{API_ROOT}/organizations/me", headers=master_key_header).status_code == status.HTTP_200_OK

    session = db_session_factory()
    try:
        alpha = Organization(name="Alpha", slug="alpha")
        beta = Organization(name="Beta", slug="beta")
        gamma = Organization(name="Gamma", slug="gamma")
        session.add_all([alpha, beta, gamma])
        session.commit()
        for organization in (alpha, beta, gamma):
            session.refresh(organization)

        alpha_one = Workspace(name="Alpha one", organization_id=alpha.id)
        alpha_two = Workspace(name="Alpha two", organization_id=alpha.id)
        session.add_all([alpha_one, alpha_two])
        session.commit()
        for workspace in (alpha_one, alpha_two):
            session.refresh(workspace)
        session.add_all([_key(alpha_one.id), _key(alpha_one.id, is_active=False), _key(alpha_two.id)])
        session.commit()

        built = _World(alpha=alpha.id, beta=beta.id, gamma=gamma.id)
        # A superuser is a deployment operator, and it is a member of Beta only.
        built.operator_cookie = _identity(
            session, email="root@beta.test", organization_id=beta.id, role="owner", is_superuser=True
        )[1]
        _identity(session, email="member@alpha.test", organization_id=alpha.id)
        _identity(session, email="second@alpha.test", organization_id=alpha.id)
        _identity(session, email="ended@alpha.test", organization_id=alpha.id, membership_status="suspended")
        return built
    finally:
        session.close()


def _as(client: TestClient, cookie: str, path: str) -> tuple[int, object]:
    client.cookies.set(SESSION_COOKIE_NAME, cookie)
    try:
        response = client.get(path)
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else None
        return response.status_code, body
    finally:
        client.cookies.clear()


def _counts(body: object) -> dict[str, dict[str, int]]:
    assert isinstance(body, dict)
    assert body["count"] == len(body["data"])
    return {
        row["id"]: {name: row[name] for name in ("member_count", "workspace_count", "key_count")}
        for row in body["data"]
    }


# =============================================================================
# Visibility: the deployment lists every organization
# =============================================================================


def test_an_operator_lists_organizations_it_does_not_belong_to_with_their_counts(
    client: TestClient, world: _World
) -> None:
    code, body = _as(client, world.operator_cookie, _PATH)
    assert code == status.HTTP_200_OK, body
    counts = _counts(body)
    # Alpha: two active members (the suspended one does not count), two
    # workspaces, and three keys whatever their state.
    assert counts[str(world.alpha)] == {"member_count": 2, "workspace_count": 2, "key_count": 3}
    assert counts[str(world.beta)] == {"member_count": 1, "workspace_count": 0, "key_count": 0}
    # Gamma holds nothing and recorded no usage, and still lists.
    assert counts[str(world.gamma)] == {"member_count": 0, "workspace_count": 0, "key_count": 0}


def test_the_deployment_master_key_lists_every_organization_oldest_first(
    client: TestClient, world: _World, master_key_header: dict[str, str]
) -> None:
    response = client.get(_PATH, headers=master_key_header)
    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    ids = [row["id"] for row in body["data"]]
    assert {str(world.alpha), str(world.beta), str(world.gamma)} <= set(ids)
    created = [row["created_at"] for row in body["data"]]
    assert created == sorted(created)
    # The default organization the master key provisioned is listed too.
    assert body["count"] == 4


def test_a_member_of_one_organization_is_refused(client: TestClient, world: _World) -> None:
    """404, the answer the rest of the admin surface gives: the route's existence stays quiet."""
    code, _ = _as(client, "otari-sess-member@alpha.test", _PATH)
    assert code == status.HTTP_404_NOT_FOUND


# =============================================================================
# Control: the tenant list gained nothing
# =============================================================================


def test_the_tenant_organization_list_still_lists_only_the_callers_own(client: TestClient, world: _World) -> None:
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/organizations/me/memberships")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    assert [row["organization"]["id"] for row in body["data"]] == [str(world.beta)]


# =============================================================================
# Search: the page and the count narrow together
# =============================================================================


def test_an_operator_searches_by_name_or_slug_and_the_count_narrows_with_the_page(
    client: TestClient, world: _World, db_session_factory: Callable[[], Session]
) -> None:
    """A dedicated organization whose mixed-case name and unrelated slug each
    answer a different search: ``MIXED`` can only match the NAME case-insensitively
    (the slug holds no such letters), and ``ZETA`` can only match the SLUG. Each
    narrows the page to the one organization and the count with it.
    """
    session = db_session_factory()
    try:
        mixed = Organization(name="Mixed Case Co", slug="zeta-9")
        session.add(mixed)
        session.commit()
        session.refresh(mixed)
        mixed_id = str(mixed.id)
    finally:
        session.close()

    client.cookies.set(SESSION_COOKIE_NAME, world.operator_cookie)
    try:
        by_name = client.get(_PATH, params={"search": "MIXED"})
        by_slug = client.get(_PATH, params={"search": "ZETA"})
    finally:
        client.cookies.clear()

    assert by_name.status_code == status.HTTP_200_OK, by_name.text
    name_body = by_name.json()
    assert name_body["count"] == 1
    assert [row["id"] for row in name_body["data"]] == [mixed_id]

    assert by_slug.status_code == status.HTTP_200_OK, by_slug.text
    slug_body = by_slug.json()
    assert slug_body["count"] == 1
    assert [row["id"] for row in slug_body["data"]] == [mixed_id]
