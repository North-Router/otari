"""One-time cutover: restate balances and free credit kept in USD units as CAD credits.

Before ``nr_0003_cad_fx`` every amount was a USD figure. Run this once, after
the migration and before CAD-priced purchases open, to multiply each
organization's balance and each live free-credit lot by one USD-to-CAD rate.

Each change lands as an ordinary ledger entry (a ``grant``, or a ``refund`` for a
negative balance), described "Balance converted to CAD at 1 USD = x CAD", so
the ledger still sums to the balance and the organization sees why its figure
moved. Lots get a scoped entry and are scaled in place. An organization or lot
that already carries a cutover entry is skipped, so a second run changes
nothing.

The rate defaults to the newest stored USD rate (run ``POST /fx/refresh``
first); pass ``--rate`` to use another. Dry run unless ``--yes``.

Usage:
    NORTHROUTER_DATABASE_URL=postgresql+asyncpg://... \
        uv run python overlays/scripts/convert_balances_to_cad.py [--rate 1.3712] [--yes]
"""

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from northrouter_billing.adapter import lock_org, post_ledger, unexpired_lot_condition
from northrouter_billing.fx import latest_rate
from northrouter_billing.models import NrCreditLot, NrLedgerEntry, NrOrg, _money, _rate

_ONE = Decimal("1")


def _description(rate: Decimal) -> str:
    return f"Balance converted to CAD at 1 USD = {rate.normalize()} CAD"


async def _already_converted(session: AsyncSession, ref: str) -> bool:
    return await session.scalar(select(NrLedgerEntry.id).where(NrLedgerEntry.ref == ref).limit(1)) is not None


async def _convert_org(session: AsyncSession, org: NrOrg, rate: Decimal, *, apply: bool) -> list[str]:
    """Restate one organization; returns what was (or would be) done, one line each."""
    done: list[str] = []
    await lock_org(session, org.id)
    await session.refresh(org)
    ref = f"fx-cutover:{org.id}"
    balance = _money(org.balance)
    delta = _money(balance * (rate - _ONE))
    if delta != 0 and not await _already_converted(session, ref):
        done.append(f"org {org.otari_org_id}: balance {balance} -> {_money(balance + delta)}")
        if apply:
            await post_ledger(
                session,
                org_id=org.id,
                entry_type="grant" if delta > 0 else "refund",
                amount=delta,
                ref=ref,
                description=_description(rate),
            )
    lots = await session.scalars(
        select(NrCreditLot).where(
            NrCreditLot.org_id == org.id, NrCreditLot.remaining > 0, unexpired_lot_condition(datetime.now(UTC))
        )
    )
    for lot in lots:
        lot_ref = f"fx-cutover:lot:{lot.id}"
        remaining = _money(lot.remaining)
        lot_delta = _money(remaining * (rate - _ONE))
        if lot_delta == 0 or await _already_converted(session, lot_ref):
            continue
        done.append(f"org {org.otari_org_id}: {lot.scope} lot {lot.id} {remaining} -> {_money(remaining + lot_delta)}")
        if apply:
            lot.remaining = _money(remaining + lot_delta)
            lot.amount = _money(_money(lot.amount) + lot_delta)
            await post_ledger(
                session,
                org_id=org.id,
                entry_type="grant",
                amount=lot_delta,
                ref=lot_ref,
                description=_description(rate),
                scope=lot.scope,
            )
    return done


async def run(url: str, rate_arg: str | None, *, apply: bool) -> int:
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with sessions() as session:
            if rate_arg is not None:
                try:
                    rate = _rate(Decimal(rate_arg))
                except (InvalidOperation, ValueError):
                    print("--rate must be a positive decimal", file=sys.stderr)
                    return 2
            else:
                stored = await latest_rate(session, "USD")
                if stored is None:
                    print("No USD rate is stored; run POST /nr/billing/fx/refresh or pass --rate", file=sys.stderr)
                    return 2
                rate = _rate(stored.rate)
            org_ids = list(await session.scalars(select(NrOrg.id).order_by(NrOrg.created_at, NrOrg.id)))
        print(f"{'Converting' if apply else 'Dry run: would convert'} at 1 USD = {rate.normalize()} CAD")
        changed = 0
        for org_id in org_ids:
            # One transaction per organization, under its row lock, so traffic can keep flowing.
            async with sessions() as session:
                org = await session.get(NrOrg, org_id)
                if org is None:
                    continue
                lines = await _convert_org(session, org, rate, apply=apply)
                if apply:
                    await session.commit()
                else:
                    await session.rollback()
            for line in lines:
                print(f"  {line}")
            changed += bool(lines)
        print(f"{changed} of {len(org_ids)} organizations {'converted' if apply else 'to convert'}.")
        if not apply and changed:
            print("Re-run with --yes to apply.")
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Restate USD-unit balances and free credit as CAD credits.")
    parser.add_argument("--rate", help="CAD per USD to apply (default: the newest stored rate)")
    parser.add_argument("--yes", action="store_true", help="apply the changes (default: dry run)")
    args = parser.parse_args()
    url = os.getenv("NORTHROUTER_DATABASE_URL", "").strip()
    if not url:
        print("NORTHROUTER_DATABASE_URL must be set (an async driver URL)", file=sys.stderr)
        return 2
    return asyncio.run(run(url, args.rate, apply=args.yes))


if __name__ == "__main__":
    sys.exit(main())
