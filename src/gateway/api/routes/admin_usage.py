"""Deployment-wide usage reads: the same queries the tenant usage endpoints
answer, over every workspace in the deployment instead of the caller's own
organization, plus a breakdown dimension the tenant reads do not have
(``organization``).

Read-only, and gated like the rest of the admin surface: the master key or a
dashboard session clears ``verify_master_key``, and
``require_deployment_operator_or_absent`` then refuses anyone who is not a
deployment operator with 404, so a member of one organization cannot read
another's rows. The tenant endpoints in ``routes/usage.py`` keep their own
caller-derived scope; nothing here loosens them.
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from gateway.api.deps import (
    DeploymentUsageScope,
    UsageServiceDep,
    require_deployment_operator_or_absent,
    verify_master_key,
)
from gateway.api.routes.usage import (
    _API_KEY_MULTI_DESC,
    _COUNT_COUNTS_DESC,
    _COUNTS_DESC,
    _DIMENSIONS_DESC,
    _END_DESC,
    _ENDPOINT_DESC,
    _MAX_REQUEST_GROUPS,
    _MODEL_MULTI_DESC,
    _PAID_DESC,
    _PRICED_DESC,
    _PROVIDER_DESC,
    _REQUEST_GROUP_DESC,
    _SOURCE_DESC,
    _SOURCE_LABEL_DESC,
    _START_DESC,
    _STATUS_CODE_DESC,
    _STATUS_DESC,
    _TOOL_DESC,
    _USER_MULTI_DESC,
    _WORKSPACE_DESC,
    GroupByTag,
    TagFilter,
)
from gateway.core.sql import MAX_FILTER_VALUES
from gateway.schemas.usage_and_telemetry import (
    SUMMARY_DIMENSION_NAMES,
    Bucket,
    SeriesGroupBy,
    SummaryDimension,
    ToolFilter,
    UsageCount,
    UsageEntry,
    UsageGroupedSeries,
    UsageSummary,
)
from gateway.services.usage_and_telemetry import UsageFilters, parse_tag_filters

# Auth and the operator gate are both router-level, so a route added here later
# inherits them the way every other deployment-wide router does.
router = APIRouter(
    prefix="/admin/usage",
    tags=["admin"],
    dependencies=[Depends(verify_master_key), Depends(require_deployment_operator_or_absent)],
)

_ORGANIZATION_DESC = "Only usage recorded in this organization's workspaces."


def _filters(
    *,
    start_date: datetime | None,
    end_date: datetime | None,
    user_id: list[str] | None,
    status: str | None,
    status_code: int | None,
    model: list[str] | None,
    endpoint: str | None,
    provider: str | None,
    source: str | None,
    source_label: str | None,
    tag: list[str] | None,
    api_key_id: list[str] | None,
    priced: bool | None,
    tool: ToolFilter | None,
    counts_toward_budget: bool | None,
    deployment_paid: bool | None,
    workspace_id: uuid.UUID | None,
    organization_id: uuid.UUID | None,
    request_group_id: list[str] | None = None,
) -> UsageFilters:
    return UsageFilters(
        start_date=start_date,
        end_date=end_date,
        user_id=user_id,
        status=status,
        status_code=status_code,
        model=model,
        endpoint=endpoint,
        provider=provider,
        source=source,
        source_label=source_label,
        tags=parse_tag_filters(tag),
        api_key_id=api_key_id,
        priced=priced,
        tool=tool,
        counts_toward_budget=counts_toward_budget,
        deployment_paid=deployment_paid,
        request_group_id=request_group_id,
        workspace_id=workspace_id,
        organization_id=organization_id,
    )


@router.get("")
async def list_admin_usage(
    usage: UsageServiceDep,
    usage_scope: DeploymentUsageScope,
    start_date: datetime | None = Query(default=None, description=_START_DESC),
    end_date: datetime | None = Query(default=None, description=_END_DESC),
    user_id: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_USER_MULTI_DESC)] = None,
    status: str | None = Query(default=None, description=_STATUS_DESC),
    status_code: int | None = Query(default=None, description=_STATUS_CODE_DESC),
    model: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_MODEL_MULTI_DESC)] = None,
    endpoint: str | None = Query(default=None, description=_ENDPOINT_DESC),
    provider: str | None = Query(default=None, description=_PROVIDER_DESC),
    source: str | None = Query(default=None, description=_SOURCE_DESC),
    source_label: str | None = Query(default=None, description=_SOURCE_LABEL_DESC),
    tag: TagFilter = None,
    api_key_id: Annotated[
        list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_API_KEY_MULTI_DESC)
    ] = None,
    priced: bool | None = Query(default=None, description=_PRICED_DESC),
    tool: ToolFilter | None = Query(default=None, description=_TOOL_DESC),
    counts_toward_budget: bool | None = Query(default=None, description=_COUNTS_DESC),
    deployment_paid: bool | None = Query(default=None, description=_PAID_DESC),
    request_group_id: Annotated[
        list[str] | None, Query(max_length=_MAX_REQUEST_GROUPS, description=_REQUEST_GROUP_DESC)
    ] = None,
    workspace_id: Annotated[uuid.UUID | None, Query(description=_WORKSPACE_DESC)] = None,
    organization_id: Annotated[uuid.UUID | None, Query(description=_ORGANIZATION_DESC)] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[UsageEntry]:
    """List usage logs across the whole deployment, ordered by timestamp (most recent first).

    The deployment-wide twin of ``GET /api/v1/usage``: the same filters, plus
    ``organization_id`` to narrow to one organization's workspaces. Refused with
    404 to anyone who is not a deployment operator.
    """
    filters = _filters(
        start_date=start_date,
        end_date=end_date,
        user_id=user_id,
        status=status,
        status_code=status_code,
        model=model,
        endpoint=endpoint,
        provider=provider,
        source=source,
        source_label=source_label,
        tag=tag,
        api_key_id=api_key_id,
        priced=priced,
        tool=tool,
        counts_toward_budget=counts_toward_budget,
        deployment_paid=deployment_paid,
        workspace_id=workspace_id,
        organization_id=organization_id,
        request_group_id=request_group_id,
    )
    return await usage.page(filters, usage_scope, skip=skip, limit=limit)


@router.get("/count")
async def count_admin_usage(
    usage: UsageServiceDep,
    usage_scope: DeploymentUsageScope,
    start_date: datetime | None = Query(default=None, description=_START_DESC),
    end_date: datetime | None = Query(default=None, description=_END_DESC),
    user_id: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_USER_MULTI_DESC)] = None,
    status: str | None = Query(default=None, description=_STATUS_DESC),
    status_code: int | None = Query(default=None, description=_STATUS_CODE_DESC),
    model: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_MODEL_MULTI_DESC)] = None,
    endpoint: str | None = Query(default=None, description=_ENDPOINT_DESC),
    provider: str | None = Query(default=None, description=_PROVIDER_DESC),
    source: str | None = Query(default=None, description=_SOURCE_DESC),
    source_label: str | None = Query(default=None, description=_SOURCE_LABEL_DESC),
    tag: TagFilter = None,
    api_key_id: Annotated[
        list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_API_KEY_MULTI_DESC)
    ] = None,
    priced: bool | None = Query(default=None, description=_PRICED_DESC),
    tool: ToolFilter | None = Query(default=None, description=_TOOL_DESC),
    counts_toward_budget: bool | None = Query(default=None, description=_COUNT_COUNTS_DESC),
    deployment_paid: bool | None = Query(default=None, description=_PAID_DESC),
    request_group_id: Annotated[
        list[str] | None, Query(max_length=_MAX_REQUEST_GROUPS, description=_REQUEST_GROUP_DESC)
    ] = None,
    workspace_id: Annotated[uuid.UUID | None, Query(description=_WORKSPACE_DESC)] = None,
    organization_id: Annotated[uuid.UUID | None, Query(description=_ORGANIZATION_DESC)] = None,
) -> UsageCount:
    """Total number of usage logs matching the given filters, across the deployment.

    The deployment-wide twin of ``GET /api/v1/usage/count``, including its
    narrower ``counts_toward_budget=false`` reading.
    """
    filters = _filters(
        start_date=start_date,
        end_date=end_date,
        user_id=user_id,
        status=status,
        status_code=status_code,
        model=model,
        endpoint=endpoint,
        provider=provider,
        source=source,
        source_label=source_label,
        tag=tag,
        api_key_id=api_key_id,
        priced=priced,
        tool=tool,
        counts_toward_budget=counts_toward_budget,
        deployment_paid=deployment_paid,
        workspace_id=workspace_id,
        organization_id=organization_id,
        request_group_id=request_group_id,
    )
    return UsageCount(total=await usage.count(filters, usage_scope, imported_only=counts_toward_budget is False))


@router.get("/summary")
async def admin_usage_summary(
    usage: UsageServiceDep,
    usage_scope: DeploymentUsageScope,
    start_date: datetime | None = Query(default=None, description=_START_DESC),
    end_date: datetime | None = Query(default=None, description=_END_DESC),
    user_id: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_USER_MULTI_DESC)] = None,
    status: str | None = Query(default=None, description=_STATUS_DESC),
    status_code: int | None = Query(default=None, description=_STATUS_CODE_DESC),
    model: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_MODEL_MULTI_DESC)] = None,
    endpoint: str | None = Query(default=None, description=_ENDPOINT_DESC),
    provider: str | None = Query(default=None, description=_PROVIDER_DESC),
    source: str | None = Query(default=None, description=_SOURCE_DESC),
    source_label: str | None = Query(default=None, description=_SOURCE_LABEL_DESC),
    tag: TagFilter = None,
    api_key_id: Annotated[
        list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_API_KEY_MULTI_DESC)
    ] = None,
    priced: bool | None = Query(default=None, description=_PRICED_DESC),
    tool: ToolFilter | None = Query(default=None, description=_TOOL_DESC),
    counts_toward_budget: bool | None = Query(default=None, description=_COUNTS_DESC),
    deployment_paid: bool | None = Query(default=None, description=_PAID_DESC),
    workspace_id: Annotated[uuid.UUID | None, Query(description=_WORKSPACE_DESC)] = None,
    organization_id: Annotated[uuid.UUID | None, Query(description=_ORGANIZATION_DESC)] = None,
    bucket: Bucket = Query(default="day", description="Time-series granularity: 'hour' or 'day'"),
    dimensions: list[SummaryDimension] | None = Query(default=None, description=_DIMENSIONS_DESC),
    group_by_tag: GroupByTag = None,
) -> UsageSummary:
    """Aggregate spend, tokens and request volume across the whole deployment.

    The deployment-wide twin of ``GET /api/v1/usage/summary``, plus the
    ``organization`` breakdown dimension (``by_organization``), which attributes
    each row through its workspace. Omitting ``dimensions`` computes every
    breakdown, ``organization`` included: unlike a tenant summary, which
    computes ``by_organization`` only when it is named explicitly, this summary
    passes the full dimension vocabulary as its default.
    """
    filters = _filters(
        start_date=start_date,
        end_date=end_date,
        user_id=user_id,
        status=status,
        status_code=status_code,
        model=model,
        endpoint=endpoint,
        provider=provider,
        source=source,
        source_label=source_label,
        tag=tag,
        api_key_id=api_key_id,
        priced=priced,
        tool=tool,
        counts_toward_budget=counts_toward_budget,
        deployment_paid=deployment_paid,
        workspace_id=workspace_id,
        organization_id=organization_id,
    )
    # The service default leaves ``organization`` out so a tenant read never
    # computes it unasked; the admin default promises every breakdown, so an
    # omitted ``dimensions`` passes the full vocabulary explicitly.
    return await usage.summary(
        filters,
        usage_scope,
        bucket=bucket,
        dimensions=list(SUMMARY_DIMENSION_NAMES) if dimensions is None else dimensions,
        group_by_tag=group_by_tag,
    )


@router.get("/series")
async def admin_usage_series(
    usage: UsageServiceDep,
    usage_scope: DeploymentUsageScope,
    group_by: SeriesGroupBy = Query(description="Dimension to split the series by"),
    start_date: datetime | None = Query(default=None, description=_START_DESC),
    end_date: datetime | None = Query(default=None, description=_END_DESC),
    user_id: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_USER_MULTI_DESC)] = None,
    status: str | None = Query(default=None, description=_STATUS_DESC),
    status_code: int | None = Query(default=None, description=_STATUS_CODE_DESC),
    model: Annotated[list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_MODEL_MULTI_DESC)] = None,
    endpoint: str | None = Query(default=None, description=_ENDPOINT_DESC),
    provider: str | None = Query(default=None, description=_PROVIDER_DESC),
    source: str | None = Query(default=None, description=_SOURCE_DESC),
    source_label: str | None = Query(default=None, description=_SOURCE_LABEL_DESC),
    tag: TagFilter = None,
    api_key_id: Annotated[
        list[str] | None, Query(max_length=MAX_FILTER_VALUES, description=_API_KEY_MULTI_DESC)
    ] = None,
    priced: bool | None = Query(default=None, description=_PRICED_DESC),
    tool: ToolFilter | None = Query(default=None, description=_TOOL_DESC),
    counts_toward_budget: bool | None = Query(default=None, description=_COUNTS_DESC),
    deployment_paid: bool | None = Query(default=None, description=_PAID_DESC),
    workspace_id: Annotated[uuid.UUID | None, Query(description=_WORKSPACE_DESC)] = None,
    organization_id: Annotated[uuid.UUID | None, Query(description=_ORGANIZATION_DESC)] = None,
    bucket: Bucket = Query(default="day", description="Time-series granularity: 'hour' or 'day'"),
) -> UsageGroupedSeries:
    """Time series split by one dimension, across the whole deployment.

    The deployment-wide twin of ``GET /api/v1/usage/series``, with the same
    filters and window bounds.
    """
    filters = _filters(
        start_date=start_date,
        end_date=end_date,
        user_id=user_id,
        status=status,
        status_code=status_code,
        model=model,
        endpoint=endpoint,
        provider=provider,
        source=source,
        source_label=source_label,
        tag=tag,
        api_key_id=api_key_id,
        priced=priced,
        tool=tool,
        counts_toward_budget=counts_toward_budget,
        deployment_paid=deployment_paid,
        workspace_id=workspace_id,
        organization_id=organization_id,
    )
    return await usage.grouped_series(filters, usage_scope, bucket=bucket, group_by=group_by)
