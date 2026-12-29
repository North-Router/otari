"""Deployment-wide API key list: every key on the deployment, newest first, with filters.

The key-list twin of ``routes/admin_organizations.py``. ``GET /api/v1/keys``
reads only the caller's organization's keys; this spans every organization, so
a key's organization is its workspace's, as the organization key counts read
it.

Read-only, and gated like the rest of the admin surface: the master key or a
dashboard session clears ``verify_master_key``, and
``require_deployment_operator_or_absent`` then refuses anyone who is not a
deployment operator with 404, so a member of one organization cannot read the
keys of the others.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from gateway.api.deps import (
    ApiKeyServiceDep,
    require_deployment_operator_or_absent,
    verify_master_key,
)
from gateway.api.routes.keys import DeploymentKeysPublic, KeyInfo

# Auth and the operator gate are both router-level, so a route added here later
# inherits them the way every other deployment-wide router does.
router = APIRouter(
    prefix="/admin/keys",
    tags=["admin"],
    dependencies=[Depends(verify_master_key), Depends(require_deployment_operator_or_absent)],
)


@router.get("")
async def list_deployment_keys(
    keys: ApiKeyServiceDep,
    skip: Annotated[int, Query(ge=0, description="Number of records to skip")] = 0,
    limit: Annotated[int, Query(ge=1, le=1000, description="Maximum number of records to return")] = 100,
    user_id: Annotated[str | None, Query(description="Narrow to keys owned by this user.")] = None,
    organization_id: Annotated[
        uuid.UUID | None, Query(description="Narrow to keys whose workspace belongs to this organization.")
    ] = None,
    workspace_id: Annotated[uuid.UUID | None, Query(description="Narrow to keys in this workspace.")] = None,
    is_active: Annotated[
        bool | None,
        Query(
            description="Narrow to enabled keys when true, disabled ones (revoked included) "
            "when false. Expiry is not considered."
        ),
    ] = None,
) -> DeploymentKeysPublic:
    """List this deployment's API keys, newest first, with the id as the tie-break.

    Deployment-wide, so it is not the caller's organization's keys that
    ``GET /api/v1/keys`` lists: without filters every key appears, including
    one in an organization the caller does not belong to.
    The filters combine, ``skip`` and ``limit`` page the result, and ``count``
    is every key matching the filters, not the page size.
    Refused with 404 to anyone who is not a deployment operator.
    """
    rows, count = await keys.deployment_keys(
        user_id=user_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        is_active=is_active,
        skip=skip,
        limit=limit,
    )
    return DeploymentKeysPublic(data=[KeyInfo.from_model(row) for row in rows], count=count)
