"""Deployment-wide organization list: every organization on the deployment, with what each holds.

The org-list twin of ``routes/admin_usage.py``. The usage reads enumerate an
organization only where it recorded usage in the window, so one with none is
invisible there; this lists every row of the organization table regardless.

Read-only, and gated like the rest of the admin surface: the master key or a
dashboard session clears ``verify_master_key``, and
``require_deployment_operator_or_absent`` then refuses anyone who is not a
deployment operator with 404, so a member of one organization cannot read the
names of the others.
"""

from fastapi import APIRouter, Depends

from gateway.api.deps import (
    OrganizationServiceDep,
    require_deployment_operator_or_absent,
    verify_master_key,
)
from gateway.schemas.organizations import DeploymentOrganizationsPublic

# Auth and the operator gate are both router-level, so a route added here later
# inherits them the way every other deployment-wide router does.
router = APIRouter(
    prefix="/admin/organizations",
    tags=["admin"],
    dependencies=[Depends(verify_master_key), Depends(require_deployment_operator_or_absent)],
)


@router.get("")
async def list_deployment_organizations(organizations: OrganizationServiceDep) -> DeploymentOrganizationsPublic:
    """List every organization on this deployment, oldest first, with its member, workspace and key counts.

    Deployment-wide, so it is not the caller's own memberships that
    ``GET /api/v1/organizations/me/memberships`` lists: every organization
    appears, including one the caller does not belong to and one with no usage.
    ``member_count`` counts active memberships, ``workspace_count`` every
    workspace, and ``key_count`` every key in its workspaces in any state. Not
    paginated: a deployment holds tens of organizations, not thousands. Refused
    with 404 to anyone who is not a deployment operator.
    """
    return await organizations.list_all_organizations_with_counts()
