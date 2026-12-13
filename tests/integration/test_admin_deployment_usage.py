"""Deployment-wide usage reads see every organization, and only an operator sees them.

``/api/v1/admin/usage`` is the deployment's half of usage analytics (issue #30):
the same filters and shape as the tenant usage endpoints, over every workspace,
plus the ``organization`` summary dimension. The suite mirrors
``test_organization_usage_scope.py``'s two-organization world and asserts the
mirror image of its claims:

- an operator's admin read lists both organizations' rows, and the tenant reads
  beside it still list only their own (the tenant endpoints gained nothing);
- the summary's ``by_organization`` carries each organization's spend under its
  name, and an ``organization_id`` filter narrows it to one;
- a member of one organization is refused with 404 on every admin route.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.models.usage import UsageLog
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token

_ADMIN_PATHS = [
    f"{API_ROOT}/admin/usage",
    f"{API_ROOT}/admin/usage/count",
    f"{API_ROOT}/admin/usage/summary",
    f"{API_ROOT}/admin/usage/series?group_by=model",
]

_ALPHA_MODELS = ("alpha-one", "alpha-two")
_BETA_MODELS = ("beta-one",)


@dataclass
class _World:
    """Two organizations, one workspace each, and traffic in both."""

    alpha: uuid.UUID
    beta: uuid.UUID
    alpha_workspace: uuid.UUID
    beta_workspace: uuid.UUID
    operator_cookie: str = field(default="")


def _identity(
    session: Session,
    *,
    email: str,
    organization_id: uuid.UUID,
    role: str = "member",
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
    session.add(OrganizationMember(organization_id=organization_id, user_id=user.id, role=role, status="active"))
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


def _usage_rows(session: Session, workspace_id: uuid.UUID, models: tuple[str, ...], cost: str) -> None:
    for model in models:
        session.add(
            UsageLog(
                id=str(uuid.uuid4()),
                workspace_id=workspace_id,
                model=model,
                provider="p",
                endpoint="/v1/chat/completions",
                source="gateway",
                status="success",
                total_tokens=10,
                cost=Decimal(cost),
                timestamp=datetime.now(UTC),
            )
        )
    session.commit()


@pytest.fixture
def world(client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]) -> _World:
    """Two tenants with traffic in both, an operator session, and a member session."""
    # One master-key call provisions the tenancy root, so the organizations built
    # below sit beside a real default rather than replacing it.
    assert client.get(f"{API_ROOT}/organizations/me", headers=master_key_header).status_code == status.HTTP_200_OK

    session = db_session_factory()
    try:
        alpha = Organization(name="Alpha", slug="alpha")
        beta = Organization(name="Beta", slug="beta")
        session.add_all([alpha, beta])
        session.commit()
        session.refresh(alpha)
        session.refresh(beta)

        alpha_workspace = Workspace(name="Alpha one", organization_id=alpha.id)
        beta_workspace = Workspace(name="Beta one", organization_id=beta.id)
        session.add_all([alpha_workspace, beta_workspace])
        session.commit()
        for workspace in (alpha_workspace, beta_workspace):
            session.refresh(workspace)

        _usage_rows(session, alpha_workspace.id, _ALPHA_MODELS, "1.00")
        _usage_rows(session, beta_workspace.id, _BETA_MODELS, "2.00")

        built = _World(
            alpha=alpha.id,
            beta=beta.id,
            alpha_workspace=alpha_workspace.id,
            beta_workspace=beta_workspace.id,
        )
        # A superuser is a deployment operator; a plain member of Alpha is not.
        # The operator holds the owner role in Beta so its tenant-scoped reads
        # resolve the whole organization (the shape test_organization_usage_scope
        # pins: a bare member with no workspace rows reads nothing).
        built.operator_cookie = _identity(
            session, email="root@beta.test", organization_id=beta.id, role="owner", is_superuser=True
        )[1]
        _identity(session, email="member@alpha.test", organization_id=alpha.id)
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


# =============================================================================
# Visibility: the deployment reads every organization
# =============================================================================


def test_an_operator_reads_every_organizations_rows(client: TestClient, world: _World) -> None:
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, list)
    assert {row["model"] for row in body} == set(_ALPHA_MODELS) | set(_BETA_MODELS)


def test_the_deployment_master_key_reads_every_organizations_rows(
    client: TestClient, world: _World, master_key_header: dict[str, str]
) -> None:
    response = client.get(f"{API_ROOT}/admin/usage", headers=master_key_header)
    assert response.status_code == status.HTTP_200_OK, response.text
    assert {row["model"] for row in response.json()} == set(_ALPHA_MODELS) | set(_BETA_MODELS)


@pytest.mark.parametrize("path", _ADMIN_PATHS)
def test_a_member_of_one_organization_is_refused_on_every_admin_route(
    client: TestClient, world: _World, path: str
) -> None:
    """404, the answer the rest of the admin surface gives: the route's existence stays quiet."""
    client.cookies.set(SESSION_COOKIE_NAME, "otari-sess-member@alpha.test")
    try:
        assert client.get(path).status_code == status.HTTP_404_NOT_FOUND, path
    finally:
        client.cookies.clear()


# =============================================================================
# The organization dimension and filter
# =============================================================================


def test_the_summary_breaks_spend_down_by_organization_with_labels(client: TestClient, world: _World) -> None:
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage/summary")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    # Alpha spent 2 x $1.00, Beta $2.00; the labels are the organization names.
    rows = {row["key"]: row for row in body["by_organization"] if not row.get("is_other")}
    assert set(rows) == {str(world.alpha), str(world.beta)}
    assert rows[str(world.alpha)]["label"] == "Alpha"
    assert rows[str(world.beta)]["label"] == "Beta"
    assert rows[str(world.alpha)]["cost"] == pytest.approx(2.0)
    assert rows[str(world.beta)]["cost"] == pytest.approx(2.0)
    assert rows[str(world.alpha)]["requests"] == len(_ALPHA_MODELS)
    assert rows[str(world.beta)]["requests"] == len(_BETA_MODELS)


def test_the_admin_summary_computes_organization_by_default_and_none_opts_out(
    client: TestClient, world: _World
) -> None:
    """The admin default passes the full dimension vocabulary; ``dimensions=none`` is the explicit opt-out."""
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage/summary")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    # Omitting ``dimensions`` still computes every breakdown, ``organization`` included.
    assert body["by_organization"] != []

    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage/summary?dimensions=none")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    assert body["by_organization"] == []


def test_the_organization_filter_narrows_the_read(client: TestClient, world: _World) -> None:
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage?organization_id={world.beta}")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, list)
    assert {row["model"] for row in body} == set(_BETA_MODELS)

    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage/summary?organization_id={world.beta}")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    rows = {row["key"]: row for row in body["by_organization"] if not row.get("is_other")}
    assert set(rows) == {str(world.beta)}
    assert body["totals"]["request_count"] == len(_BETA_MODELS)

    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage/count?organization_id={world.beta}")
    assert code == status.HTTP_200_OK, body
    assert body == {"total": len(_BETA_MODELS)}


def test_an_organization_filter_of_an_unknown_organization_reads_nothing(client: TestClient, world: _World) -> None:
    """The filter narrows; it does not 404, because the admin read has no per-organization scope to violate."""
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/admin/usage?organization_id={uuid.uuid4()}")
    assert code == status.HTTP_200_OK, body
    assert body == []


# =============================================================================
# Controls: the tenant endpoints gained nothing
# =============================================================================


def test_the_tenant_reads_still_scope_to_the_callers_own_organization(client: TestClient, world: _World) -> None:
    """The operator cookie is a superuser whose active organization is Beta: it reads Beta only."""
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/organizations/me/usage")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, list)
    assert {row["model"] for row in body} == set(_BETA_MODELS)


def test_a_tenant_read_cannot_be_widened_by_the_organization_param(client: TestClient, world: _World) -> None:
    """The tenant route has no ``organization_id`` filter: the unknown param is
    ignored, and the Beta-scoped caller still reads Beta only."""
    code, body = _as(client, world.operator_cookie, f"{API_ROOT}/usage?organization_id={world.alpha}")
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, list)
    assert {row["model"] for row in body} == set(_BETA_MODELS)


def test_the_tenant_summary_with_the_organization_dimension_shows_only_its_own_organization(
    client: TestClient, world: _World
) -> None:
    """Fail-closed at the data level: the dimension is accepted, but the caller's own scope limits the rows."""
    code, body = _as(
        client, world.operator_cookie, f"{API_ROOT}/organizations/me/usage/summary?dimensions=organization"
    )
    assert code == status.HTTP_200_OK, body
    assert isinstance(body, dict)
    rows = {row["key"]: row for row in body["by_organization"] if not row.get("is_other")}
    # The operator's active organization is Beta, so Alpha's spend never appears.
    assert set(rows) == {str(world.beta)}
