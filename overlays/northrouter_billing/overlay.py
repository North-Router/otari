"""Synchronous OTARI_BOOTSTRAP entry point for the NorthRouter billing overlay."""

import os

from sqlalchemy.ext.asyncio import AsyncSession

from gateway.container import Container, RouterContribution
from gateway.log_config import logger
from gateway.ports.billing_port import BillingPort
from gateway.ports.entitlement_port import EntitlementPort
from northrouter_billing.adapter import NorthRouterBillingAdapter
from northrouter_billing.credit_routes import credit_router
from northrouter_billing.entitlements import NorthRouterEntitlementAdapter
from northrouter_billing.notification_routes import notification_router
from northrouter_billing.purchase_limit_routes import purchase_limit_router
from northrouter_billing.routes import billing_router
from northrouter_billing.settings import CREDIT_CURRENCY, FX_FALLBACK_BANK_OF_CANADA, configure, load_settings
from northrouter_billing.stripe_routes import stripe_router


def _entitlement_factory(session: AsyncSession | None) -> EntitlementPort:
    return NorthRouterEntitlementAdapter(session)


def register(container: Container) -> None:
    """Validate overlay configuration, bind billing, and expose its HTTP surface."""
    settings = load_settings()
    configure(settings)

    def billing_factory(session: AsyncSession | None) -> BillingPort:
        return NorthRouterBillingAdapter(session, settings)

    container.bind(BillingPort, billing_factory)
    container.bind(EntitlementPort, _entitlement_factory)
    container.contribute_router(RouterContribution(capability="northrouter_billing", router=billing_router))
    container.contribute_router(RouterContribution(capability="northrouter_billing", router=credit_router))
    container.contribute_router(RouterContribution(capability="northrouter_billing", router=notification_router))
    container.contribute_router(RouterContribution(capability="northrouter_billing", router=purchase_limit_router))
    # Mounted always; each route answers 404 until Stripe is configured, so purchases deploy dark.
    container.contribute_router(RouterContribution(capability="northrouter_billing", router=stripe_router))
    priced_abroad = {settings.price_currency_default, settings.tool_price_currency} != {CREDIT_CURRENCY}
    if settings.stripe_secret_key is None and settings.fx_fallback != FX_FALLBACK_BANK_OF_CANADA and priced_abroad:
        logger.warning(
            "NorthRouter billing: no exchange-rate source is configured (NORTHROUTER_STRIPE_SECRET_KEY is unset "
            "and NORTHROUTER_FX_FALLBACK is none), so exchange rates cannot be refreshed; calls priced in a "
            "currency other than CAD are refused until a rate is stored."
        )
    if settings.purchases_enabled:
        logger.info(
            "NorthRouter billing: Stripe credit purchases are on (%s mode)",
            "live" if settings.stripe_livemode else "test",
        )
    if os.getenv("OTARI_DEPLOYMENT_PAID_JOBS", "").strip().lower() not in {"false", "0", "no", "off"}:
        # The overlay cannot read config.yml, so it cannot tell whether the file turns jobs off.
        logger.warning(
            "NorthRouter billing: set OTARI_DEPLOYMENT_PAID_JOBS=false. A batch or video job on a hosted "
            "provider is charged only when it completes, so no balance check bounds what it costs."
        )
    logger.info("NorthRouter billing overlay bound")
