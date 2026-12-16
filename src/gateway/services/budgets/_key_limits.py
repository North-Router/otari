import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from gateway.exceptions.budget_exceptions import OrganizationMemberBudgetNotFoundError
from gateway.models.api_keys import APIKey
from gateway.models.budgets import SCOPE_ORGANIZATION, SCOPE_WORKSPACE
from gateway.models.money import as_float, to_usd
from gateway.models.tenancy import User
from gateway.repositories.budgets import BudgetRepositories, CeilingUsage, LimitUsage, ScopeIdSets
from gateway.schemas.budgets import KeyBudgetPublic, KeyLimitPublic, MyBudgetPublic
from gateway.services.budgets._periods import period_window
from gateway.services.budgets._scoped_enforcement import SCOPE_PRECEDENCE, identity_uuid
from gateway.services.organizations import UserAccess
from gateway.services.tenancy.organization_service import OrganizationService

_SHARED_SCOPES = frozenset({SCOPE_WORKSPACE, SCOPE_ORGANIZATION})

_USER_SCOPE = "user"


class _KeyLimits:
    def __init__(self, repositories: BudgetRepositories, organizations: OrganizationService, users: UserAccess) -> None:
        self._budgets = repositories.budgets
        self._ceilings = repositories.ceilings
        self._organizations = organizations
        self._users = users

    async def read(self, api_key: APIKey) -> KeyBudgetPublic:
        limits: list[LimitUsage] = []
        if api_key.user_id is not None:
            user_limit = await self._user_limit(api_key.user_id)
            if user_limit is not None:
                limits.append(user_limit)
        ceilings = await self._ceilings.usage_in_scopes(await self._scopes(api_key))
        limits.extend(
            sorted(
                ceilings,
                key=lambda ceiling: (
                    SCOPE_PRECEDENCE.get(ceiling.scope, len(SCOPE_PRECEDENCE)),
                    0 if ceiling.provider_key_id is not None else 1,
                ),
            )
        )
        now = datetime.now(UTC)
        public = [_public(limit, now) for limit in limits]
        return KeyBudgetPublic(budgets_enforced=True, remaining_usd=_least_remaining(public), limits=public)

    async def my_budget(self, user: User) -> MyBudgetPublic:
        """The binding personal spend ceiling for the caller in their active organization."""
        org_member_id, workspace_member_ids = await self._organizations.get_caller_member_scope_ids(user=user)
        limits: list[LimitUsage] = []
        user_limit = await self._user_limit(str(user.id))
        if user_limit is not None:
            limits.append(user_limit)
        scopes = ScopeIdSets(
            organization_ids=(),
            workspace_ids=(),
            organization_member_ids=(str(org_member_id),),
            workspace_member_ids=tuple(str(member_id) for member_id in workspace_member_ids),
            api_key_ids=(),
        )
        limits.extend(await self._ceilings.usage_in_scopes(scopes))
        binding = _binding_my_budget(limits, datetime.now(UTC))
        if binding is None:
            raise OrganizationMemberBudgetNotFoundError
        return binding

    async def _user_limit(self, user_id: str) -> LimitUsage | None:
        use = await self._users.budget_use(user_id)
        if use is None:
            return None
        budget = (await self._budgets.get_many([use.budget_id])).get(use.budget_id)
        if budget is None:
            return None
        return LimitUsage(
            scope=_USER_SCOPE,
            provider_key_id=None,
            budget_duration_sec=budget.budget_duration_sec,
            reset_alignment=budget.reset_alignment,
            usage=CeilingUsage(
                max_budget=budget.max_budget,
                current_spend=use.spend,
                reserved_spend=use.reserved,
                token_limit=budget.token_limit,
                current_tokens=use.current_tokens,
                reserved_tokens=use.reserved_tokens,
                request_limit=budget.request_limit,
                current_requests=use.current_requests,
                reserved_requests=use.reserved_requests,
                period_end=use.next_budget_reset_at,
            ),
        )

    async def _scopes(self, api_key: APIKey) -> ScopeIdSets:
        workspace_id = api_key.workspace_id
        organization_id = await self._organizations.get_organization_id_for_workspace(workspace_id)
        identity = None if api_key.user_id is None else identity_uuid(api_key.user_id)
        workspace_member_id: uuid.UUID | None = None
        organization_member_id: uuid.UUID | None = None
        if identity is not None and organization_id is not None:
            workspace_member_id, organization_member_id = await self._organizations.get_membership_ids(
                workspace_id=workspace_id, organization_id=organization_id, user_id=identity
            )
        return ScopeIdSets(
            organization_ids=() if organization_id is None else (str(organization_id),),
            workspace_ids=(str(workspace_id),),
            organization_member_ids=() if organization_member_id is None else (str(organization_member_id),),
            workspace_member_ids=() if workspace_member_id is None else (str(workspace_member_id),),
            api_key_ids=(api_key.id,),
        )


def _public(limit: LimitUsage, now: datetime) -> KeyLimitPublic:
    usage = limit.usage
    resets_at = usage.period_end
    ended = resets_at is not None and now >= resets_at
    if ended:
        try:
            window = period_window(now, duration=limit.budget_duration_sec, alignment=limit.reset_alignment)
        except ValueError:
            window = None
            ended = False
        else:
            resets_at = None if window is None else window[1]
    spent = Decimal(0) if ended else usage.current_spend
    tokens = 0 if ended else usage.current_tokens
    requests = 0 if ended else usage.current_requests
    used_usd = spent + usage.reserved_spend
    used_tokens = tokens + usage.reserved_tokens
    used_requests = requests + usage.reserved_requests
    max_budget = usage.max_budget
    shared = limit.scope in _SHARED_SCOPES
    return KeyLimitPublic(
        scope=limit.scope,
        provider=limit.provider_key_id,
        resets_at=resets_at,
        limit_usd=None if shared else as_float(max_budget),
        used_usd=None if shared or max_budget is None else as_float(used_usd),
        remaining_usd=None if max_budget is None else as_float(max(Decimal(0), max_budget - used_usd)),
        limit_tokens=None if shared else usage.token_limit,
        used_tokens=None if shared or usage.token_limit is None else used_tokens,
        remaining_tokens=None if usage.token_limit is None else max(0, usage.token_limit - used_tokens),
        limit_requests=None if shared else usage.request_limit,
        used_requests=None if shared or usage.request_limit is None else used_requests,
        remaining_requests=None if usage.request_limit is None else max(0, usage.request_limit - used_requests),
    )


def _least_remaining(limits: Sequence[KeyLimitPublic]) -> float | None:
    remaining = [limit.remaining_usd for limit in limits if limit.provider is None and limit.remaining_usd is not None]
    return min(remaining) if remaining else None


def _cadence_of_limit(limit: LimitUsage) -> str | None:
    if limit.reset_alignment is not None:
        return limit.reset_alignment
    if limit.budget_duration_sec is not None:
        return f"{limit.budget_duration_sec}s"
    return None


def _binding_my_budget(limits: Sequence[LimitUsage], now: datetime) -> MyBudgetPublic | None:
    """Pick the personal dollar ceiling leaving the smallest remaining headroom at ``now``."""
    candidates: list[tuple[Decimal, int, Decimal, MyBudgetPublic]] = []
    for limit in limits:
        usage = limit.usage
        if usage.max_budget is None:
            continue
        resets_at = usage.period_end
        ended = resets_at is not None and now >= resets_at
        if ended:
            try:
                window = period_window(now, duration=limit.budget_duration_sec, alignment=limit.reset_alignment)
            except ValueError:
                window = None
                ended = False
            else:
                resets_at = None if window is None else window[1]
        max_budget = to_usd(usage.max_budget)
        spent = Decimal(0) if ended else to_usd(usage.current_spend)
        reserved = to_usd(usage.reserved_spend)
        remaining = max(Decimal(0), max_budget - spent - reserved)
        precedence = SCOPE_PRECEDENCE.get(limit.scope, len(SCOPE_PRECEDENCE))
        candidates.append(
            (
                remaining,
                precedence,
                max_budget,
                MyBudgetPublic(
                    max_budget=float(max_budget),
                    spend=float(spent),
                    reserved=float(reserved),
                    remaining=float(remaining),
                    next_reset_at=resets_at.isoformat() if resets_at is not None else None,
                    cadence=_cadence_label if (_cadence_label := _cadence_of_limit(limit)) is not None else None,
                ),
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]
