"""The deployment-wide organization list: every row, the three counts, the order, and the gate.

Three claims:

- ``list_all_organizations_with_counts`` lists every organization, oldest first,
  including one that holds nothing, and an empty deployment lists none;
- ``member_count`` counts active memberships only, so an ended (suspended) or a
  pending (invited) one does not count, while ``workspace_count`` and
  ``key_count`` count every workspace and every key in any state;
- ``GET /api/v1/admin/organizations`` answers 401 with no credential or a
  workspace key, 404 to a member of one organization, and 200 to the
  deployment's own key.
"""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlmodel import SQLModel

import gateway.models  # noqa: F401  (registers every table on the shared metadata)
from _roster_support import seed_member_for_the_operator
from gateway.core.config import API_ROOT, GatewayConfig
from gateway.main import create_app
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.repositories.tenancy.organization_member_repository import OrganizationMemberRepository
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from gateway.services.tenancy import OrganizationService

MASTER_KEY = "sk-test-admin-organizations"
_DB_NAME = "admin-organizations-test.db"
_PATH = f"{API_ROOT}/admin/organizations"

_ALPHA = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
_BETA = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")
_GAMMA = uuid.UUID("cccccccc-0000-4000-8000-000000000003")

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def _seed_rows() -> list[object]:
    """Alpha holds two active members, an ended and a pending one, two workspaces and three keys.

    Beta holds one workspace and one key. Gamma holds one active member, one
    workspace and one key, so every page of the list carries non-zero counts
    and a count attributed to the wrong organization cannot pass. The
    organizations are created out of their alphabetical order, so the order the
    list answers in is the creation order and not the name's.
    """
    alpha_one = Workspace(id=uuid.uuid4(), name="Alpha one", organization_id=_ALPHA)
    alpha_two = Workspace(id=uuid.uuid4(), name="Alpha two", organization_id=_ALPHA)
    beta_one = Workspace(id=uuid.uuid4(), name="Beta one", organization_id=_BETA)
    gamma_one = Workspace(id=uuid.uuid4(), name="Gamma one", organization_id=_GAMMA)
    users = [User(id=uuid.uuid4(), email=f"person{n}@alpha.test", active_organization_id=_ALPHA) for n in range(4)]
    gamma_user = User(id=uuid.uuid4(), email="only@gamma.test", active_organization_id=_GAMMA)
    statuses = ["active", "active", "suspended", "invited"]
    return [
        Organization(id=_BETA, name="Beta", slug="beta", created_at=_EPOCH + timedelta(days=1)),
        Organization(id=_ALPHA, name="Alpha", slug="alpha", created_at=_EPOCH),
        Organization(id=_GAMMA, name="Gamma", slug="gamma", created_at=_EPOCH + timedelta(days=2)),
        alpha_one,
        alpha_two,
        beta_one,
        gamma_one,
        *users,
        gamma_user,
        *(
            OrganizationMember(organization_id=_ALPHA, user_id=user.id, role="member", status=status)
            for user, status in zip(users, statuses, strict=True)
        ),
        OrganizationMember(organization_id=_GAMMA, user_id=gamma_user.id, role="member", status="active"),
        _key(alpha_one.id),
        _key(alpha_one.id, is_active=False),
        _key(alpha_two.id),
        _key(beta_one.id),
        _key(gamma_one.id),
    ]


def _key(workspace_id: uuid.UUID, *, is_active: bool = True) -> APIKey:
    key_id = str(uuid.uuid4())
    return APIKey(id=key_id, key_hash=f"hash-{key_id}", workspace_id=workspace_id, is_active=is_active)


_EXPECTED = {
    _ALPHA: {"member_count": 2, "workspace_count": 2, "key_count": 3},
    _BETA: {"member_count": 0, "workspace_count": 1, "key_count": 1},
    _GAMMA: {"member_count": 1, "workspace_count": 1, "key_count": 1},
}


# =============================================================================
# The service
# =============================================================================


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """A session on an empty in-memory database."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as opened:
            yield opened
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_an_empty_deployment_lists_no_organizations(session: AsyncSession) -> None:
    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts()
    assert listed.model_dump() == {"data": [], "count": 0}


@pytest.mark.asyncio
async def test_every_organization_is_listed_oldest_first_with_its_counts(session: AsyncSession) -> None:
    rows = _seed_rows()
    session.add_all(rows[:3])
    await session.flush()
    session.add_all(rows[3:])
    await session.commit()

    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts()

    assert listed.count == 3
    assert [row.id for row in listed.data] == [_ALPHA, _BETA, _GAMMA]
    assert [(row.name, row.slug) for row in listed.data] == [("Alpha", "alpha"), ("Beta", "beta"), ("Gamma", "gamma")]
    for row in listed.data:
        counts = {"member_count": row.member_count, "workspace_count": row.workspace_count, "key_count": row.key_count}
        assert counts == _EXPECTED[row.id], row


@pytest.mark.asyncio
async def test_a_page_carries_its_rows_but_counts_the_whole_deployment(session: AsyncSession) -> None:
    rows = _seed_rows()
    session.add_all(rows[:3])
    await session.flush()
    session.add_all(rows[3:])
    await session.commit()
    service = OrganizationService(session, membership_listener=None)

    first = await service.list_all_organizations_with_counts(limit=2)
    assert [row.id for row in first.data] == [_ALPHA, _BETA]
    assert first.count == 3
    for row in first.data:
        counts = {"member_count": row.member_count, "workspace_count": row.workspace_count, "key_count": row.key_count}
        assert counts == _EXPECTED[row.id], row

    second = await service.list_all_organizations_with_counts(skip=2, limit=2)
    assert [row.id for row in second.data] == [_GAMMA]
    assert second.count == 3
    gamma = second.data[0]
    assert {
        "member_count": gamma.member_count,
        "workspace_count": gamma.workspace_count,
        "key_count": gamma.key_count,
    } == _EXPECTED[_GAMMA]

    past_the_end = await service.list_all_organizations_with_counts(skip=5)
    assert past_the_end.data == []
    assert past_the_end.count == 3


@pytest.mark.asyncio
async def test_member_count_is_the_roster_minus_pending_invitations(session: AsyncSession) -> None:
    """The documented contract: the admin count is what the tenant roster lists, minus pending invitations."""
    rows = _seed_rows()
    session.add_all(rows[:3])
    await session.flush()
    session.add_all(rows[3:])
    await session.commit()

    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts()
    alpha = next(row for row in listed.data if row.id == _ALPHA)
    roster, roster_total = await OrganizationMemberRepository(session).get_by_organization_with_users(_ALPHA)
    invited = sum(1 for membership, _ in roster if membership.status == "invited")
    assert roster_total > invited  # the fixture must hold both kinds for the contract to mean anything
    assert alpha.member_count == roster_total - invited


# =============================================================================
# The route
# =============================================================================


def _config(tmp_path: Path) -> GatewayConfig:
    return GatewayConfig(
        database_url=f"sqlite:///{tmp_path / _DB_NAME}",
        master_key=MASTER_KEY,
        require_pricing=False,
        public_base_url="https://gw.example.com",
    )


def _write(tmp_path: Path, write: Callable[[Session], None]) -> None:
    sync_engine = create_sync_engine(f"sqlite:///{tmp_path / _DB_NAME}")
    try:
        with sessionmaker(bind=sync_engine)() as db:
            write(db)
            db.commit()
    finally:
        sync_engine.dispose()


def test_the_master_key_lists_every_organization_with_its_counts(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        # One master-key call provisions the tenancy root, so the organizations
        # seeded below sit beside a real default rather than tripping the guard
        # that refuses to provision beside unknown organizations.
        assert client.get(f"{API_ROOT}/organizations/me", headers=header).status_code == 200

        def seed(db: Session) -> None:
            rows = _seed_rows()
            db.add_all(rows[:3])
            db.flush()
            db.add_all(rows[3:])

        _write(tmp_path, seed)

        response = client.get(_PATH, headers=header)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == len(body["data"]) == 4
    by_id = {uuid.UUID(row["id"]): row for row in body["data"]}
    for organization_id, counts in _EXPECTED.items():
        row = by_id[organization_id]
        assert {name: row[name] for name in counts} == counts, row
    assert set(body["data"][0]) == {
        "id",
        "name",
        "slug",
        "created_at",
        "member_count",
        "workspace_count",
        "key_count",
    }
    created = [row["created_at"] for row in body["data"]]
    assert created == sorted(created)


def test_the_route_pages_without_losing_the_deployment_total(tmp_path: Path) -> None:
    header = {"Otari-Key": MASTER_KEY}
    with TestClient(create_app(_config(tmp_path))) as client:
        assert client.get(f"{API_ROOT}/organizations/me", headers=header).status_code == 200

        def seed(db: Session) -> None:
            rows = _seed_rows()
            db.add_all(rows[:3])
            db.flush()
            db.add_all(rows[3:])

        _write(tmp_path, seed)

        page = client.get(_PATH, headers=header, params={"limit": 1})
        beyond = client.get(_PATH, headers=header, params={"skip": 10, "limit": 1})
        refused = client.get(_PATH, headers=header, params={"limit": 1001})

    assert page.status_code == 200 and beyond.status_code == 200
    assert len(page.json()["data"]) == 1
    assert page.json()["count"] == 4
    assert beyond.json()["data"] == [] and beyond.json()["count"] == 4
    assert refused.status_code == 422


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


# =============================================================================
# Search
# =============================================================================


def _org(index: int, name: str, slug: str) -> Organization:
    return Organization(id=uuid.uuid4(), name=name, slug=slug, created_at=_EPOCH + timedelta(minutes=index))


@pytest.mark.asyncio
async def test_search_matches_a_name_case_insensitively(session: AsyncSession) -> None:
    """The query's case differs from the stored case on purpose, and the slug
    deliberately does NOT contain the term, so only the name comparison can answer.
    """
    session.add_all([_org(0, "Acme Corp", "kappa-1"), _org(1, "Beta", "beta")])
    await session.commit()

    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts(
        search="ACME"
    )

    assert listed.count == 1
    assert [(row.name, row.slug) for row in listed.data] == [("Acme Corp", "kappa-1")]


@pytest.mark.asyncio
async def test_search_matches_a_slug(session: AsyncSession) -> None:
    """The slug deliberately shares no letters with any name, so only the slug
    comparison can answer.
    """
    session.add_all([_org(0, "Acme Corp", "acme-corp"), _org(1, "Gamma", "zeta-9")])
    await session.commit()

    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts(
        search="ZETA"
    )

    assert listed.count == 1
    assert [(row.name, row.slug) for row in listed.data] == [("Gamma", "zeta-9")]


@pytest.mark.asyncio
async def test_search_narrows_the_page_and_the_count_together(session: AsyncSession) -> None:
    """limit=2 is a non-final page of the 5 matches, so the count must stay at 5
    rather than shrink to the page.
    """
    session.add_all([_org(i, f"North {i}", f"north-{i}") for i in range(5)])
    session.add(_org(9, "South", "south"))
    await session.commit()

    page = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts(
        search="north", limit=2
    )

    assert len(page.data) == 2
    assert page.count == 5


@pytest.mark.asyncio
async def test_whitespace_only_search_is_no_search(session: AsyncSession) -> None:
    session.add_all([_org(0, "North", "north"), _org(1, "South", "south")])
    await session.commit()

    listed = await OrganizationService(session, membership_listener=None).list_all_organizations_with_counts(
        search="   "
    )

    assert listed.count == 2
    assert [row.name for row in listed.data] == ["North", "South"]


@pytest.mark.asyncio
async def test_like_wildcards_in_the_search_term_are_literal(session: AsyncSession) -> None:
    """Pins the ``contains_pattern``/``LIKE_ESCAPE`` escaping: an unescaped ``%``
    would match every row and an unescaped ``_`` would match any single character.
    """
    session.add_all(
        [
            _org(0, "100% Off", "100-off"),
            _org(1, "snake_case", "snake-case"),
            _org(2, "Plain", "plain"),
        ]
    )
    await session.commit()
    service = OrganizationService(session, membership_listener=None)

    percent = await service.list_all_organizations_with_counts(search="%")
    assert percent.count == 1
    assert [row.name for row in percent.data] == ["100% Off"]

    underscore = await service.list_all_organizations_with_counts(search="_")
    assert underscore.count == 1
    assert [row.name for row in underscore.data] == ["snake_case"]


@pytest.mark.asyncio
async def test_search_pages_with_skip(session: AsyncSession) -> None:
    session.add_all([_org(i, f"North {i}", f"north-{i}") for i in range(5)])
    session.add(_org(9, "South", "south"))
    await session.commit()
    service = OrganizationService(session, membership_listener=None)

    first = await service.list_all_organizations_with_counts(search="north", limit=2)
    second = await service.list_all_organizations_with_counts(search="north", skip=2, limit=2)

    assert [row.name for row in first.data] == ["North 0", "North 1"]
    assert [row.name for row in second.data] == ["North 2", "North 3"]
    assert first.count == second.count == 5
