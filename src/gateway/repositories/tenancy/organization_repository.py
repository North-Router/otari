import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from gateway.core.sql import LIKE_ESCAPE, contains_pattern, dialect_name
from gateway.core.unit_of_work import UnitOfWork
from gateway.models.tenancy import Organization, OrganizationCreate, OrganizationUpdate
from gateway.repositories.base_repository import BaseRepository

DELETED_ORGANIZATION_NAME = "Deleted organization"


def organization_matches_search(term: str) -> ColumnElement[bool]:
    pattern = contains_pattern(term)
    return or_(
        func.lower(col(Organization.name)).like(pattern, escape=LIKE_ESCAPE),
        func.lower(col(Organization.slug)).like(pattern, escape=LIKE_ESCAPE),
    )


def _search_filters(search: str | None) -> list[ColumnElement[bool]]:
    """The one place the search predicate is built, so ``list_all`` and ``count_all``
    cannot drift apart and answer the page and the count with different filters.
    """
    return [organization_matches_search(term)] if (term := (search or "").strip()) else []


@dataclass(frozen=True, kw_only=True)
class SsoSettings:
    required: bool
    break_glass_user_id: uuid.UUID | None


class OrganizationRepository(BaseRepository[Organization, OrganizationCreate, OrganizationUpdate]):
    def __init__(self, db: AsyncSession | UnitOfWork):
        super().__init__(db, Organization)

    async def exists(self, organization_id: uuid.UUID) -> bool:
        result = await self.db.execute(select(col(Organization.id)).where(col(Organization.id) == organization_id))
        return result.scalar_one_or_none() is not None

    async def names(self, organization_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Each of these organizations that has a row, to its name. An id with no row is absent."""
        if not organization_ids:
            return {}
        rows = (
            await self.db.execute(
                select(col(Organization.id), col(Organization.name)).where(
                    col(Organization.id).in_(sorted(organization_ids))
                )
            )
        ).all()
        return {organization_id: name for organization_id, name in rows}

    async def list_all(self, *, skip: int = 0, limit: int = 100, search: str | None = None) -> list[Organization]:
        """Return one page of organizations on the deployment, oldest first.

        ``search`` narrows to organizations whose name or slug contains the term,
        case-insensitively; ``count_all`` applies the same filter, so the page and
        the count always describe the same set.
        """
        result = await self.db.execute(
            select(Organization)
            .where(*_search_filters(search))
            .order_by(col(Organization.created_at), col(Organization.id))
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_all(self, *, search: str | None = None) -> int:
        """Count the organizations on the deployment, narrowed by ``search`` the same way
        ``list_all`` narrows the page, so the two stay together.
        """
        result = await self.db.execute(select(func.count()).select_from(Organization).where(*_search_filters(search)))
        return int(result.scalar_one())

    async def get_by_slug(self, slug: str) -> Organization | None:
        result = await self.db.execute(select(Organization).where(col(Organization.slug) == slug))
        return result.scalars().first()

    async def get_as_stored(self, organization_id: uuid.UUID) -> Organization | None:
        """Reload the committed row from the database, bypassing the identity map."""
        result = await self.db.execute(
            select(Organization)
            .where(col(Organization.id) == organization_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def lock(self, organization_id: uuid.UUID) -> None:
        """PostgreSQL only: FOR UPDATE is a no-op on SQLite, so read-then-write rules like keeping
        one active owner are not serialized there.
        """
        await self.db.execute(
            select(col(Organization.id)).where(col(Organization.id) == organization_id).with_for_update()
        )

    async def anonymize(self, organization_id: uuid.UUID) -> None:
        await self.db.execute(
            update(Organization)
            .where(col(Organization.id) == organization_id)
            .values(name=DELETED_ORGANIZATION_NAME, slug=f"deleted-{organization_id.hex}")
            .execution_options(synchronize_session=False)
        )

    async def lock_settings(self, organization_id: uuid.UUID) -> None:
        """FOR NO KEY UPDATE, unlike FOR UPDATE, does not block a concurrent insert of a row that
        references this organization.
        """
        if dialect_name(self.db) == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire the writer lock before reading either list.
            await self.db.execute(
                update(Organization)
                .where(col(Organization.id) == organization_id)
                .values(id=col(Organization.id), updated_at=col(Organization.updated_at))
                .execution_options(synchronize_session=False)
            )
            return
        await self.db.execute(
            select(col(Organization.id)).where(col(Organization.id) == organization_id).with_for_update(key_share=True)
        )

    async def sso_settings(self, organization_id: uuid.UUID) -> SsoSettings | None:
        row = (
            await self.db.execute(
                select(col(Organization.sso_required), col(Organization.sso_break_glass_user_id)).where(
                    col(Organization.id) == organization_id
                )
            )
        ).one_or_none()
        return None if row is None else SsoSettings(required=bool(row[0]), break_glass_user_id=row[1])

    async def is_sso_enforced(self, organization_id: uuid.UUID) -> bool:
        """A read rather than an in-hand instance, which holds whatever was true before the caller's
        transaction opened.
        """
        result = await self.db.execute(
            select(col(Organization.sso_required)).where(col(Organization.id) == organization_id)
        )
        return bool(result.scalar_one_or_none())

    async def private_inference_enabled(self, organization_id: uuid.UUID) -> bool | None:
        result = await self.db.execute(
            select(col(Organization.private_inference_enabled)).where(col(Organization.id) == organization_id)
        )
        return result.scalar_one_or_none()

    async def create_organization(
        self,
        *,
        name: str,
        slug: str,
        created_by_user_id: uuid.UUID | None,
    ) -> Organization:
        organization = Organization(name=name, slug=slug, created_by_user_id=created_by_user_id)
        self.db.add(organization)
        await self.db.flush()
        await self.db.refresh(organization)
        return organization

    async def get_residency_floor(self, organization_id: uuid.UUID | None) -> str | None:
        """The organization's residency floor, or None (no floor).

        A single indexed read on the primary key. A missing organization
        reads as no floor rather than raising: the request path must not
        fail on tenancy data when the answer it needs is "unconstrained".
        """
        if organization_id is None:
            return None
        result = await self.db.execute(
            select(col(Organization.residency_floor)).where(col(Organization.id) == organization_id)
        )
        floor: str | None = result.scalars().first()
        return floor

    async def update_organization(
        self,
        organization: Organization,
        update_data: dict[str, Any],
    ) -> Organization:
        organization.sqlmodel_update(update_data)
        self.db.add(organization)
        await self.db.flush()
        await self.db.refresh(organization)
        return organization


__all__ = ["OrganizationRepository"]
