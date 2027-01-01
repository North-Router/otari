"""The deployment-wide key list: every row, the filters, the order, and the gate.

Three claims:

- ``deployment_keys`` lists every key on the deployment, newest first with the
  id as the tie-break, including keys in an organization a caller never joins,
  and ``count`` is the filtered total rather than the page size;
- each of ``user_id``, ``organization_id``, ``workspace_id`` and ``is_active``
  narrows the page and the count together, and they combine;
- ``GET /api/v1/admin/keys`` answers 401 with no credential or a workspace key,
  404 to a member of one organization, and 200 to the deployment's own key,
  and the serialized rows carry no secret material.
"""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlmodel import SQLModel

import gateway.models  # noqa: F401  (registers every table on the shared metadata)
from _roster_support import seed_member_for_the_operator
from gateway.core.config import API_ROOT, GatewayConfig
from gateway.core.unit_of_work import UnitOfWork
from gateway.main import create_app
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import DashboardSession, Organization, User, Workspace
from gateway.models.users import User as AttributionUser
from gateway.repositories.api_keys import ApiKeyRepositories
from gateway.repositories.organizations import OrganizationRepositories
from gateway.services.api_keys import ApiKeyService
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from gateway.services.organizations import UserAccess

MASTER_KEY = "sk-test-admin-keys"
_DB_NAME = "admin-keys-test.db"
_PATH = f"{API_ROOT}/admin/keys"

_ALPHA = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
_BETA = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def _key(
    key_id: str,
    workspace_id: uuid.UUID,
    *,
    user_id: str | None = None,
    is_active: bool = True,
    created_at: datetime = _EPOCH,
) -> APIKey:
    return APIKey(
        id=key_id,
        key_hash=f"hash-{key_id}",
        workspace_id=workspace_id,
        user_id=user_id,
        is_active=is_active,
        created_at=created_at,
    )


def _users() -> list[User]:
    return [
        User(
            id=uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000a1"),
            email="owner@alpha.test",
            active_organization_id=_ALPHA,
        ),
        User(
            id=uuid.UUID("bbbbbbbb-0000-4000-8000-0000000000b1"),
            email="owner@beta.test",
            active_organization_id=_BETA,
        ),
    ]


def _rows() -> tuple[list[object], list[APIKey], dict[str, str], uuid.UUID]:
    """Two organizations, three workspaces, two owners, and four keys.

    ``k1`` and ``k4`` share a creation time so the id tie-break has to answer;
    ``k2`` is the only inactive one; ``k3`` sits in Alpha's second workspace, so
    the workspace and organization filters cannot be mistaken for each other.
    Returns the rows to add, the keys, the users' ids, and Alpha's first workspace.
    """
    alpha_one = Workspace(
        id=uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000aa"), name="Alpha one", organization_id=_ALPHA
    )
    alpha_two = Workspace(
        id=uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000ab"), name="Alpha two", organization_id=_ALPHA
    )
    beta_one = Workspace(id=uuid.UUID("bbbbbbbb-0000-4000-8000-0000000000bb"), name="Beta one", organization_id=_BETA)
    users = _users()
    alpha_user, beta_user = str(users[0].id), str(users[1].id)
    # ``api_keys.user_id`` is a FK to the attribution table, not the identity
    # table: mint the rows the production flows mint, so the seeded keys are
    # rows a real database would accept.
    attributions = [
        AttributionUser(user_id=alpha_user, alias=f"User {alpha_user}"),
        AttributionUser(user_id=beta_user, alias=f"User {beta_user}"),
    ]
    keys = [
        _key("k1", alpha_one.id, user_id=alpha_user, created_at=_EPOCH + timedelta(days=3)),
        _key("k2", alpha_one.id, user_id=alpha_user, is_active=False, created_at=_EPOCH + timedelta(days=1)),
        _key("k3", alpha_two.id, user_id=alpha_user, created_at=_EPOCH + timedelta(days=2)),
        _key("k4", beta_one.id, user_id=beta_user, created_at=_EPOCH + timedelta(days=3)),
    ]
    return (
        [
            Organization(id=_ALPHA, name="Alpha", slug="alpha", created_at=_EPOCH),
            Organization(id=_BETA, name="Beta", slug="beta", created_at=_EPOCH),
            alpha_one,
            alpha_two,
            beta_one,
            *users,
            *attributions,
        ],
        keys,
        {"alpha_user": alpha_user, "beta_user": beta_user},
        alpha_one.id,
    )


# Expected id order of the whole deployment, newest first, id breaking the tie.
_FULL_ORDER = ["k1", "k4", "k3", "k2"]


# =============================================================================
# The service
# =============================================================================


def _fk_on(dbapi_connection: Any, _record: object) -> None:
    """Enforce foreign keys on every connection, as the app's own engine does,
    so a fixture row the real database would refuse cannot pass here.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """A session on an empty in-memory database."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    event.listen(engine.sync_engine, "connect", _fk_on)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as opened:
            yield opened
    finally:
        await engine.dispose()


async def _seeded(
    session: AsyncSession, extra: list[APIKey] | None = None
) -> tuple[ApiKeyService, dict[str, str], uuid.UUID]:
    rows, keys, ids, alpha_one = _rows()
    session.add_all(rows)
    await session.flush()
    session.add_all(keys + (extra or []))
    await session.commit()
    uow = UnitOfWork(session)
    service = ApiKeyService(uow, ApiKeyRepositories.on(uow), users=UserAccess(OrganizationRepositories.on(uow)))
    return service, ids, alpha_one


@pytest.mark.asyncio
async def test_an_empty_deployment_lists_no_keys(session: AsyncSession) -> None:
    uow = UnitOfWork(session)
    service = ApiKeyService(uow, ApiKeyRepositories.on(uow), users=UserAccess(OrganizationRepositories.on(uow)))
    keys, count = await service.deployment_keys()
    assert keys == []
    assert count == 0


@pytest.mark.asyncio
async def test_every_key_is_listed_newest_first_with_the_id_as_the_tie_break(session: AsyncSession) -> None:
    service, _ids, _workspace = await _seeded(session)

    keys, count = await service.deployment_keys()

    assert count == 4
    assert [key.id for key in keys] == _FULL_ORDER


@pytest.mark.asyncio
async def test_a_page_carries_its_rows_but_counts_the_whole_deployment(session: AsyncSession) -> None:
    """limit=2 is a non-final page of the 4, so the count must stay at 4 rather
    than shrink to the page, and the second page must not repeat a row.
    """
    service, _ids, _workspace = await _seeded(session)

    first, first_count = await service.deployment_keys(limit=2)
    second, second_count = await service.deployment_keys(skip=2, limit=2)
    past_the_end, past_count = await service.deployment_keys(skip=10, limit=2)

    assert [key.id for key in first] == ["k1", "k4"]
    assert first_count == 4
    assert [key.id for key in second] == ["k3", "k2"]
    assert second_count == 4
    assert not {key.id for key in first} & {key.id for key in second}
    assert past_the_end == []
    assert past_count == 4


@pytest.mark.asyncio
async def test_each_filter_narrows_the_page_and_the_count_together(session: AsyncSession) -> None:
    service, ids, alpha_one = await _seeded(session)

    by_user, user_count = await service.deployment_keys(user_id=ids["alpha_user"])
    assert [key.id for key in by_user] == ["k1", "k3", "k2"]
    assert user_count == 3

    by_organization, organization_count = await service.deployment_keys(organization_id=_ALPHA)
    assert [key.id for key in by_organization] == ["k1", "k3", "k2"]
    assert organization_count == 3

    by_workspace, workspace_count = await service.deployment_keys(workspace_id=alpha_one)
    assert [key.id for key in by_workspace] == ["k1", "k2"]
    assert workspace_count == 2

    inactive, inactive_count = await service.deployment_keys(is_active=False)
    assert [key.id for key in inactive] == ["k2"]
    assert inactive_count == 1


@pytest.mark.asyncio
async def test_the_filters_combine(session: AsyncSession) -> None:
    service, ids, _workspace = await _seeded(session)

    keys, count = await service.deployment_keys(organization_id=_ALPHA, is_active=True)
    assert [key.id for key in keys] == ["k1", "k3"]
    assert count == 2

    nobody, nobody_count = await service.deployment_keys(user_id=ids["beta_user"], is_active=False)
    assert nobody == []
    assert nobody_count == 0


@pytest.mark.asyncio
async def test_an_expired_but_enabled_key_answers_to_is_active_true(session: AsyncSession) -> None:
    """Expiry is an auth-time fact, not a column this read interprets.

    The published description promises expiry is not considered, so an expired
    key that still carries ``is_active`` is an enabled key here: it answers to
    ``is_active=true`` and not to ``false``.
    """
    expired = APIKey(
        id="k5",
        key_hash="hash-k5",
        workspace_id=uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000aa"),
        user_id=None,
        is_active=True,
        created_at=_EPOCH,
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    service, _ids, _workspace = await _seeded(session, extra=[expired])

    enabled, enabled_count = await service.deployment_keys(is_active=True)
    assert "k5" in [key.id for key in enabled]
    assert enabled_count == 4

    disabled, disabled_count = await service.deployment_keys(is_active=False)
    assert "k5" not in [key.id for key in disabled]
    assert disabled_count == 1


# =============================================================================
# The route
# =============================================================================


def _config(tmp_path: Path) -> GatewayConfig:
    return GatewayConfig(
        database_url=f"sqlite:///{tmp_path / _DB_NAME}",
        master_key=MASTER_KEY,
        require_pricing=False,
        public_base_url="https://gw.example.com",
        # An empty deployment would otherwise be handed a bootstrap key of its
        # own, which is not one this suite seeded.
        bootstrap_api_key=False,
    )


def _write(tmp_path: Path, write: Callable[[Session], None]) -> None:
    sync_engine = create_sync_engine(f"sqlite:///{tmp_path / _DB_NAME}")
    event.listen(sync_engine, "connect", _fk_on)
    try:
        with sessionmaker(bind=sync_engine)() as db:
            write(db)
            db.commit()
    finally:
        sync_engine.dispose()


def test_the_master_key_lists_every_key_without_secret_material(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        # One master-key call provisions the tenancy root, so the rows seeded
        # below sit beside a real default rather than tripping the guard.
        assert client.get(f"{API_ROOT}/organizations/me", headers=header).status_code == 200

        def seed(db: Session) -> None:
            rows, keys, _ids, _workspace = _rows()
            db.add_all(rows)
            db.flush()
            db.add_all(keys)

        _write(tmp_path, seed)

        response = client.get(_PATH, headers=header)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == len(body["data"]) == 4
    assert [row["id"] for row in body["data"]] == _FULL_ORDER
    # No row carries the hash or any part of a key's stored secret.
    assert "key_hash" not in response.text
    assert "hash-" not in response.text
    for row in body["data"]:
        assert {"key", "secret", "key_hash"}.isdisjoint(row)


def test_the_route_pages_without_losing_the_deployment_total(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        assert client.get(f"{API_ROOT}/organizations/me", headers=header).status_code == 200

        def seed(db: Session) -> None:
            rows, keys, _ids, _workspace = _rows()
            db.add_all(rows)
            db.flush()
            db.add_all(keys)

        _write(tmp_path, seed)

        page = client.get(_PATH, headers=header, params={"limit": 1})
        beyond = client.get(_PATH, headers=header, params={"skip": 10, "limit": 1})
        refused = client.get(_PATH, headers=header, params={"limit": 1001})

    assert page.status_code == 200 and beyond.status_code == 200
    assert [row["id"] for row in page.json()["data"]] == ["k1"]
    assert page.json()["count"] == 4
    assert beyond.json()["data"] == [] and beyond.json()["count"] == 4
    assert refused.status_code == 422


def test_the_route_filters_by_organization_and_activity(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        assert client.get(f"{API_ROOT}/organizations/me", headers=header).status_code == 200

        def seed(db: Session) -> None:
            rows, keys, _ids, _workspace = _rows()
            db.add_all(rows)
            db.flush()
            db.add_all(keys)

        _write(tmp_path, seed)

        by_organization = client.get(_PATH, headers=header, params={"organization_id": str(_ALPHA)})
        inactive = client.get(_PATH, headers=header, params={"is_active": False})

    assert by_organization.status_code == 200, by_organization.text
    assert [row["id"] for row in by_organization.json()["data"]] == ["k1", "k3", "k2"]
    assert by_organization.json()["count"] == 3
    assert [row["id"] for row in inactive.json()["data"]] == ["k2"]
    assert inactive.json()["count"] == 1


def test_the_route_refuses_everyone_who_is_not_an_operator(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        # No credential at all: the master-key check answers 401 before the gate.
        assert client.get(_PATH).status_code == 401
        # The gate runs before query validation, so a bad limit stays a 401.
        assert client.get(_PATH, params={"limit": 1001}).status_code == 401

        # A workspace key is not the master key, so the credential check refuses
        # it before the operator gate is reached.
        created = client.post(f"{API_ROOT}/keys", json={"key_name": "plain"}, headers=header)
        assert created.status_code == 200, created.text
        assert client.get(_PATH, headers={"Otari-Key": created.json()["key"]}).status_code == 401

        # A member of one organization clears master-key authentication with a
        # dashboard session but holds no deployment standing: 404.
        seeded = seed_member_for_the_operator(
            client, header, f"sqlite:///{tmp_path / _DB_NAME}", email="member@alpha.test"
        )
        token = "otari-sess-member"
        _write(
            tmp_path,
            lambda db: db.add(
                DashboardSession(
                    token_hash=hash_session_token(token),
                    user_id=seeded.user_id,
                    created_at=datetime.now(UTC),
                    expires_at=datetime.now(UTC) + timedelta(hours=12),
                )
            ),
        )
        client.cookies.set(SESSION_COOKIE_NAME, token)
        try:
            assert client.get(_PATH).status_code == 404
        finally:
            client.cookies.clear()

        assert client.get(_PATH, headers=header).status_code == 200
