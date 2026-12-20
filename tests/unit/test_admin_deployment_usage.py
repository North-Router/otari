"""Deployment-wide usage reads: the scope, the organization filter, the summary dimension, and the gate.

Four claims, each broken on purpose before this file was trusted:

- ``DeploymentUsageScope`` covers every workspace and nothing a client supplies;
- ``usage_conditions`` adds the organization subquery only when asked, so a
  read without the filter is byte-identical to the one before;
- the summary's ``organization`` dimension fills ``by_organization`` and is
  absent (empty) when not requested;
- the admin usage routes answer 401 with no credential, 404 to a member of one
  organization, and 200 to the deployment's own key.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy import create_mock_engine
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

import gateway.models  # noqa: F401  (registers every table on the shared metadata)
from _roster_support import seed_member_for_the_operator
from gateway.api.deps._caller import _deployment_usage_scope
from gateway.core.config import API_ROOT, GatewayConfig
from gateway.core.unit_of_work import UnitOfWork
from gateway.main import create_app
from gateway.models.tenancy import DashboardSession, Organization, Workspace
from gateway.models.usage import UsageLog
from gateway.repositories.api_keys import ApiKeyRepositories
from gateway.repositories.organizations import OrganizationRepositories
from gateway.repositories.tenancy import OrganizationRepository
from gateway.repositories.usage_and_telemetry import (
    TaskBudgetRepository,
    TaskContextRepository,
    UsageLogRepository,
    UsageRollupRepository,
)
from gateway.repositories.usage_and_telemetry.usage_log_repository import (
    UsageFilters,
    UsageScope,
    usage_conditions,
)
from gateway.services.api_keys import ApiKeyService
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from gateway.services.organizations import UserAccess
from gateway.services.usage_and_telemetry import UsageService

MASTER_KEY = "sk-test-admin-usage"
_DB_NAME = "admin-deployment-usage-test.db"

_ALPHA = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
_BETA = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")
_ALPHA_WORKSPACE = uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000aa")


# =============================================================================
# The deployment scope
# =============================================================================


def test_the_deployment_usage_scope_covers_every_workspace() -> None:
    scope = _deployment_usage_scope()
    assert scope == UsageScope(workspaces=None)
    assert scope.api_key_id is None


# =============================================================================
# The organization filter in the shared conditions
# =============================================================================


def _dialect_of(name: str) -> Dialect:
    return create_mock_engine("sqlite://" if name == "sqlite" else "postgresql://", None).dialect


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
def test_the_organization_filter_adds_exactly_one_condition(dialect: str) -> None:
    engine = _dialect_of(dialect)
    bare = usage_conditions(UsageFilters(), UsageScope(workspaces=None), dialect)
    narrowed = usage_conditions(UsageFilters(organization_id=_ALPHA), UsageScope(workspaces=None), dialect)
    assert len(narrowed) == len(bare) + 1
    added = narrowed[-1]
    assert _ALPHA in dict(added.compile(dialect=engine).params).values()
    # The scope still ANDs on top: an organization filter cannot widen it.
    scoped = usage_conditions(UsageFilters(organization_id=_ALPHA), UsageScope(workspaces={_ALPHA_WORKSPACE}), dialect)
    assert len(scoped) == len(bare) + 2


# =============================================================================
# The summary's organization dimension
# =============================================================================


def _usage_row(workspace_id: uuid.UUID, cost: str) -> UsageLog:
    return UsageLog(
        id=str(uuid.uuid4()),
        timestamp=datetime.now(UTC),
        workspace_id=workspace_id,
        model="m",
        endpoint="/v1/chat/completions",
        status="success",
        cost=Decimal(cost),
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
    )


@pytest_asyncio.fixture
async def service() -> AsyncIterator[tuple[UsageService, AsyncSession]]:
    """A usage service on an in-memory database holding two organizations' spend."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            uow = UnitOfWork(session)
            organizations = OrganizationRepositories.on(uow)
            async with uow:
                session.add_all(
                    [
                        Organization(id=_ALPHA, name="Alpha", slug="alpha"),
                        Organization(id=_BETA, name="Beta", slug="beta"),
                        Workspace(id=_ALPHA_WORKSPACE, name="Alpha one", organization_id=_ALPHA),
                    ]
                )
                await session.flush()
                session.add_all(
                    [
                        _usage_row(_ALPHA_WORKSPACE, "1.00"),
                        _usage_row(_ALPHA_WORKSPACE, "2.00"),
                    ]
                )
                await session.commit()
                built = UsageService(
                    uow,
                    UsageLogRepository(uow),
                    TaskContextRepository(uow),
                    TaskBudgetRepository(uow),
                    rollup=UsageRollupRepository(uow),
                    keys=ApiKeyService(uow, ApiKeyRepositories.on(uow), users=_user_access(organizations)),
                    users=_user_access(organizations),
                    organizations=OrganizationRepository(uow),
                )
                yield built, session
    finally:
        await engine.dispose()


def _user_access(organizations: OrganizationRepositories) -> UserAccess:
    return UserAccess(organizations)


@pytest.mark.asyncio
async def test_the_organization_dimension_fills_by_organization_with_labels(
    service: tuple[UsageService, AsyncSession],
) -> None:
    built, session = service
    beta_workspace = Workspace(id=uuid.uuid4(), name="Beta one", organization_id=_BETA)
    session.add(beta_workspace)
    await session.flush()
    session.add(_usage_row(beta_workspace.id, "4.00"))
    await session.commit()

    summary = await built.summary(
        UsageFilters(), UsageScope(workspaces=None), bucket="day", dimensions=["organization"]
    )
    costs = {row.key: row.cost for row in summary.by_organization if not row.is_other}
    assert costs == {str(_ALPHA): pytest.approx(3.0), str(_BETA): pytest.approx(4.0)}, summary.by_organization
    # Keys are canonical uuid strings and the labels come from the organization rows.
    labeled = {row.key: row.label for row in summary.by_organization if not row.is_other}
    assert labeled == {str(_ALPHA): "Alpha", str(_BETA): "Beta"}


@pytest.mark.asyncio
async def test_a_summary_that_does_not_ask_for_organization_returns_no_rows(
    service: tuple[UsageService, AsyncSession],
) -> None:
    built, _ = service
    summary = await built.summary(UsageFilters(), UsageScope(workspaces=None), bucket="day", dimensions=[])
    assert summary.by_organization == []
    # And a dimension set without it leaves the field empty while others fill.
    summary = await built.summary(UsageFilters(), UsageScope(workspaces=None), bucket="day", dimensions=["model"])
    assert summary.by_organization == []
    assert summary.by_model != []


# =============================================================================
# The route gate
# =============================================================================


def _config(tmp_path: Path) -> GatewayConfig:
    return GatewayConfig(
        database_url=f"sqlite:///{tmp_path / _DB_NAME}",
        master_key=MASTER_KEY,
        require_pricing=False,
        public_base_url="https://gw.example.com",
    )


_ADMIN_PATHS = [
    f"{API_ROOT}/admin/usage",
    f"{API_ROOT}/admin/usage/count",
    f"{API_ROOT}/admin/usage/summary",
    f"{API_ROOT}/admin/usage/series?group_by=model",
]


def test_the_admin_usage_routes_refuse_everyone_who_is_not_an_operator(tmp_path: Path) -> None:
    with TestClient(create_app(_config(tmp_path))) as client:
        # No credential at all: the master-key check answers 401 before the gate.
        for path in _ADMIN_PATHS:
            assert client.get(path).status_code == 401, path

        # A member of one organization holds master-key *authentication* (a
        # dashboard session clears it) but not deployment standing: 404, the
        # same answer the rest of the admin surface gives.
        seeded = seed_member_for_the_operator(
            client, {"Otari-Key": MASTER_KEY}, f"sqlite:///{tmp_path / _DB_NAME}", email="member@alpha.test"
        )
        token = "otari-sess-member"
        sync_engine = create_sync_engine(f"sqlite:///{tmp_path / _DB_NAME}")
        try:
            with sessionmaker(bind=sync_engine)() as db:
                db.add(
                    DashboardSession(
                        token_hash=hash_session_token(token),
                        user_id=seeded.user_id,
                        created_at=datetime.now(UTC),
                        expires_at=datetime.now(UTC) + timedelta(hours=12),
                    )
                )
                db.commit()
        finally:
            sync_engine.dispose()

        client.cookies.set(SESSION_COOKIE_NAME, token)
        try:
            for path in _ADMIN_PATHS:
                assert client.get(path).status_code == 404, path
        finally:
            client.cookies.clear()

        # The deployment's own key is the bootstrap operator, so it reads.
        for path in _ADMIN_PATHS:
            response = client.get(path, headers={"Otari-Key": MASTER_KEY})
            assert response.status_code == 200, (path, response.text)


# =============================================================================
# The organization_id query param, end to end through the route
# =============================================================================


def _row_in(workspace_id: uuid.UUID, model: str) -> UsageLog:
    row = _usage_row(workspace_id, "1.00")
    row.model = model
    return row


def test_the_organization_id_query_param_narrows_the_admin_read(tmp_path: Path) -> None:
    """The route's ``organization_id`` reaches ``UsageFilters.organization_id``:
    the read narrows to that organization's workspaces."""
    beta_workspace = uuid.uuid4()
    with TestClient(create_app(_config(tmp_path))) as client:
        # One master-key call provisions the tenancy root, so the organizations
        # seeded below sit beside a real default rather than tripping the
        # guard that refuses to provision beside unknown organizations.
        assert client.get(f"{API_ROOT}/organizations/me", headers={"Otari-Key": MASTER_KEY}).status_code == 200
        sync_engine = create_sync_engine(f"sqlite:///{tmp_path / _DB_NAME}")
        try:
            with sessionmaker(bind=sync_engine)() as db:
                db.add_all(
                    [
                        Organization(id=_ALPHA, name="Alpha", slug="alpha"),
                        Organization(id=_BETA, name="Beta", slug="beta"),
                        Workspace(id=_ALPHA_WORKSPACE, name="Alpha one", organization_id=_ALPHA),
                        Workspace(id=beta_workspace, name="Beta one", organization_id=_BETA),
                    ]
                )
                db.flush()
                db.add_all([_row_in(_ALPHA_WORKSPACE, "alpha-model"), _row_in(beta_workspace, "beta-model")])
                db.commit()
        finally:
            sync_engine.dispose()

        header = {"Otari-Key": MASTER_KEY}
        response = client.get(f"{API_ROOT}/admin/usage?organization_id={_ALPHA}", headers=header)
        assert response.status_code == 200, response.text
        assert [row["model"] for row in response.json()] == ["alpha-model"]

        response = client.get(f"{API_ROOT}/admin/usage/count?organization_id={_BETA}", headers=header)
        assert response.status_code == 200, response.text
        assert response.json() == {"total": 1}
