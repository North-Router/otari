"""Request and response models of the organizations domain."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class OrganizationRefusal(BaseModel):
    """The body of a request the organizations domain refuses."""

    detail: str = Field(description="Why the request was refused.")


class DeploymentOrganizationPublic(BaseModel):
    """One organization on the deployment, with how much it holds."""

    id: uuid.UUID
    name: str
    slug: str
    created_at: datetime
    member_count: int = Field(description="Active memberships, as the organization's member roster counts them.")
    workspace_count: int = Field(description="Workspaces in the organization.")
    key_count: int = Field(description="API keys in the organization's workspaces, in any state.")


class DeploymentOrganizationsPublic(BaseModel):
    """One page of the deployment's organizations, oldest first; count is the deployment total."""

    data: list[DeploymentOrganizationPublic]
    count: int
