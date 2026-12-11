# Stripe credit purchases: overlay implementation plan

**Status:** Decisions locked 2026-12-07; implementation under way, one PR per phase.

The canonical plan (product decisions D0 to D5, dashboard work, email matrix, rollout)
is `docs/plans/08-stripe-credits.md` in `North-Router/Dashboard`. This file is the
overlay-side spec: what changes in `overlays/northrouter_billing`, and how it stays
out of Otari's source.

## Scope

Organizations buy prepaid credits with one-time Stripe Checkout payments in CAD.
1 credit = C$1.00. Providers that bill in USD are converted to CAD when the debit
lands, at a live rate from Stripe that is stored on the debit and shown to customers.
Stripe is the ledger of money (payments, tax, refunds, disputes, receipts). The
overlay stays the authority on the balance and on what was spent. Stripe events
become grants; nothing flows the other way. No subscriptions, no saved cards.

## Ground rule: no edits to Otari source

Everything lands under `overlays/`. Verified against `origin/main` (b9e69ed8e):

| Need | How the overlay gets it without a core edit |
| --- | --- |
| HTTP routes, including a public webhook | `container.contribute_router`. The mount adds only the capability gate, so a route declares its own credential. The webhook's credential is the Stripe signature. |
| Raw request body for signature verification | No middleware reads the body; `await request.body()` returns the bytes Stripe signed. |
| Session auth with CSRF protection | `Depends(get_current_identity)`, as `/me/account` does today. The cookie is `SameSite=Strict` and core checks `Sec-Fetch-Site`/`Origin`. |
| Config (`ui_base_url`, mail readiness) | `Depends(get_config)` inside routes. |
| Email | `Mailer(config).send(to=..., message=MailMessage(subject, html, text))` with overlay-rendered bodies. Core's template loader is hard-wired to the `gateway` package, so the overlay renders its own bodies and reads `templates/email/_layout.*` through `importlib.resources` for the shared frame. Reading is not editing; a layout change upstream is caught by a test that renders every overlay mail. |
| Owners' and admins' addresses | `OrganizationMemberRepository.get_active_by_organization_with_users`, filtered on `MANAGEMENT_ROLES` and `user.is_active`. |
| Scheduled work | No seam exists (`_LIFESPAN_WORKERS` is closed). Follow `POST /holds/sweep`: service-token routes run from cron. A router `lifespan` would also run under the locked FastAPI, but that is framework behaviour, not an Otari contract, so it is not used. |
| Stripe customer id per organization | Overlay table. `Organization` has no metadata column and gets none. |
| "Add funds" link on a 402 | `InsufficientFundsError(action_url=...)`, which core already renders as `billing_url` and `Otari-Billing-Url`. |
| Stripe SDK | `overlays/pyproject.toml` only. The root `pyproject.toml` and `uv.lock` are untouched. |
| Converting price-list amounts to CAD | Core passes the overlay a price-list amount at `BillingPort.hold`, `release_hold` and `charge`, and never reads the balance's unit. The adapter converts there. Core releases a hold by the amount it passed, so a hold stores its source amount and the release matches on it. |
| Per-provider price currency | Overlay table, resolved from `BilledModel.instance` with the region fallback model rules already use. |

If implementation finds a real missing seam, stop and record it here before touching
`src/`. None is expected.

## Module layout

```
overlays/northrouter_billing/
  fx.py              NEW  rate lookup, conversion, price-currency resolution
  fx_source.py       NEW  the Stripe FX Quotes call (preview API version pinned here only)
  grants.py          NEW  apply_grant(): the body of today's grant_funds route, extracted
                          so the route and Stripe fulfilment share one code path
  stripe/
    __init__.py
    client.py        NEW  thin async wrapper over the Stripe SDK: pinned API version,
                          timeouts, explicit idempotency keys, restricted key
    checkout.py      NEW  customer find-or-create, session create, fulfil(), reverse()
    webhook.py       NEW  signature verification, event dedupe, dispatch
    routes.py        NEW  /me/config, /me/checkout-sessions, /me/purchases,
                          /stripe/webhook, /stripe/reconcile
  notifications.py   NEW  outbox writes, low-balance arming, recipients, mail rendering, sweep
  notification_routes.py NEW /me/notifications, /notifications/sweep
  mail_templates/    NEW  overlay-owned bodies (html + txt)
  routes.py          EDIT grant_funds delegates to grants.apply_grant; add /me/ledger;
                          /me/account reports the currency and low_balance_threshold
  adapter.py         EDIT hold/release/charge convert to CAD and record the rate;
                          post_ledger arms the low-balance mail; gates pass action_url
  models.py          EDIT new tables and two nr_orgs columns
  settings.py        EDIT Stripe and notification settings
  overlay.py         EDIT mount the Stripe router only when a secret key is configured
  alembic/versions/nr_0004_cad_fx.py   NEW  (renumbered from nr_0003 at the rebase onto main)
  alembic/versions/nr_0005_stripe.py   NEW
  alembic/versions/nr_0006_notifications.py NEW
```

`apply_grant` is a pure refactor first, landed and tested on its own, so the existing
overlay suite proves nothing moved before any Stripe code arrives.

## Settings

| Variable | Meaning |
| --- | --- |
| `NORTHROUTER_STRIPE_SECRET_KEY` | Restricted key. Unset: Stripe routes are not mounted and `/me/config` reports `purchases_enabled: false`. |
| `NORTHROUTER_STRIPE_WEBHOOK_SECRET`, `..._PREVIOUS` | Endpoint signing secret, with a second accepted during rotation (same pattern as the service token). Required when the secret key is set. |
| `NORTHROUTER_STRIPE_MIN_PURCHASE_CAD`, `_MAX_PURCHASE_CAD`, `_PRESETS_CAD` | Purchase bounds and the amounts the dashboard offers: `5`, `500`, `10,25,100`. Max is also bounded by the max grant. |
| `NORTHROUTER_STRIPE_AUTOMATIC_TAX`, `_INVOICE_CREATION` | Both on (decisions D2 and D5); switches exist for sandbox work. |
| `NORTHROUTER_PRICE_CURRENCY_DEFAULT` | Price currency of a provider instance with no row in `nr_price_currencies`. `USD`. |
| `NORTHROUTER_TOOL_PRICE_CURRENCY` | Price currency of gateway-run tools. `USD`. |
| `NORTHROUTER_FX_MARGIN_PERCENT` | Added to Stripe's base rate, shown to customers when non-zero. `0`. |
| `NORTHROUTER_FX_MAX_AGE_MINUTES` | Past this, the newest rate is still used but flagged stale and alerted. `90`: two missed 30-minute refreshes in a row. |
| `NORTHROUTER_FX_REFUSE_AFTER_HOURS` | Past this, the newest rate is no longer applied to new calls; they are refused until a refresh lands. A served call is still charged. `24`. |
| `NORTHROUTER_FX_MAX_CHANGE_PERCENT` | A refreshed base rate that moves further than this from the stored one is not stored without `accept_change`. `5`. |
| `NORTHROUTER_FX_FALLBACK` | `bank_of_canada` (default) or `none`: where a refresh turns when Stripe fails or its rate is refused. |
| `NORTHROUTER_FX_STRIPE_API_VERSION` | The preview `Stripe-Version` the FX call pins. |
| `NORTHROUTER_MIN_AVAILABLE`, `NORTHROUTER_MAX_GRANT` | Renamed from the `_USD` names, which stay accepted as aliases. Now CAD credits. |
| `NORTHROUTER_BILLING_URL` | Where a customer adds funds. Default `config.ui_link("/billing")`. |
| `NORTHROUTER_LOW_BALANCE_DEFAULT` | Default low-balance threshold, in credits; an organization's owners and admins may override it. `5`. |
| `NORTHROUTER_OPERATOR_ALERT_EMAILS` | Up to 10 comma-separated addresses for operator alerts. Unset: alerts are recorded and skipped. |

`BillingSettings.__repr__` keeps hiding secrets. A key whose mode (`sk_test_`/`sk_live_`)
disagrees with an event's `livemode` is refused per event.

## Currency and FX (`nr_0004_cad_fx`)

The balance and every ledger amount are CAD credits. `/me/account` reports `CAD`.

- `nr_fx_rates(id, from_currency, to_currency, rate, base_rate, reference_rate,
  reference_provider, margin_percent, source, source_ref, fetched_at)`, append-only.
  `rate` is what debits apply: Stripe's `base_rate` (before Stripe's own FX fee)
  plus the margin. A row is written when the rate moves or an hour has passed.
- `nr_price_currencies(provider PK, currency, updated_at)`.
- `nr_ledger_entries` gains nullable `source_amount`, `source_currency`, `fx_rate`,
  `fx_rate_id`, `provider`, `instance`, `model`, and an index on
  `(org_id, type, created_at)` for spend reads.
- `nr_holds` gains `source_amount`, `source_currency`.

Source: `POST https://api.stripe.com/v1/fx_quotes` with `to_currency=cad`,
`from_currencies[]` for each non-CAD currency in use, `lock_duration=none` (free),
over the gateway's HTTP client with the pinned preview version. **A preview API:**
the response shape is pinned by a contract test and nothing outside `fx_source.py`
knows the source. `POST /fx/refresh` (service token, cron every 30 minutes) calls it.
If Stripe fails, or its base rate moved more than `NORTHROUTER_FX_MAX_CHANGE_PERCENT`
from the stored one, the refresh falls back to the Bank of Canada's daily
`FX{currency}CAD` (Valet API, no key), held to the same limit. An operator stores a
real move with `{"accept_change": true}`.

Applying: `hold`, `release_hold` and `charge` read the newest stored rate per
currency; no network on the request path. `charge` converts the tool share at the
tool currency and the model share at the provider's. Amounts are quantized to six
places, half up. A CAD-priced provider converts at exactly 1 with no rate row.

Failure: a stale rate is still applied, flagged in `/me/fx` and alerted. With no rate
at all for a currency, or one older than `NORTHROUTER_FX_REFUSE_AFTER_HOURS`,
`require_funds_on_deposit` and `hold` refuse calls priced in it; `charge` still converts
a served call at the newest rate.

Cutover: `scripts/convert_balances_to_cad.py` grants each organization
`balance × (rate − 1)` under `fx-cutover:{org}` and scales live free-credit lots,
recording the rate; it is idempotent and has a dry-run mode.

## Schema (`nr_0005_stripe` and `nr_0006_notifications`, overlay chain only)

- `nr_stripe_customers(org_id FK, livemode, stripe_customer_id, created_at)`, unique
  on `(org_id, livemode)` and on `stripe_customer_id`.
- `nr_stripe_events(event_id PK, type, livemode, outcome, object_id, received_at)`.
  `outcome` is `applied`, `duplicate`, `ignored` or `failed`.
- `nr_stripe_payments(payment_intent_id PK, org_id FK, checkout_session_id UNIQUE,
  purchaser_user_id, credits_granted, credits_reversed, paid_minor, currency,
  disputed, created_at)`. A pointer for refund arithmetic and reconciliation.
  It is not a ledger; anything shown to a customer about money is read from Stripe.
- `nr_notifications(id, org_id FK nullable, kind, dedupe_key UNIQUE, payload_json,
  state, attempts, last_error, created_at, sent_at)`. `kind` is `credits_added`,
  `low_balance`, `credits_exhausted` or `operator_alert` (no organization). `state` is
  `pending`, `sent`, `skipped` or `failed`.
- `nr_notification_opt_outs(user_id, kind)`: a person who turned a customer mail off.
- `nr_orgs.low_balance_threshold` (nullable: the deployment default applies),
  `nr_orgs.low_balance_armed` and `nr_orgs.exhausted_armed` (bool, default true).

## Fulfilment

```
fulfil(db, session):                       # session re-fetched from Stripe, never from the event body alone
    require session.mode == "payment" and session.payment_status == "paid"
    require session.currency == "cad" and session.livemode == configured mode
    org      = metadata.organization_id    # cross-checked with client_reference_id
    credits  = metadata.credits            # cross-checked: amount_subtotal * rate
    apply_grant(org, +credits,
                idempotency_key = "stripe:cs:" + session.id,
                reason          = "Credit purchase (Stripe)",
                source_ref      = session.payment_intent,
                principal       = "stripe")
    insert nr_stripe_payments if absent    # only after the grant: a refused grant leaves nothing to reverse
    enqueue notification "credits_added" (dedupe on session.id)
    commit                                 # event row, payment row, ledger, outbox: one transaction
```

Called from the webhook, from `GET /me/checkout-sessions/{id}` (after checking the
session belongs to the caller's active organization), and from the reconcile job.
`apply_grant`'s idempotency key makes the three race-safe; a PostgreSQL test runs the
webhook and the confirm concurrently for one session and pins exactly one grant.

`reverse(db, refund)`: credits = `refund.amount / payment.amount_total_minor`
(tax included, so a full refund reverses every credit) of `credits_granted`, capped
at what is left unreversed, under the organization row lock and in the same
transaction as the event row and the payment's `credits_reversed` update, applied as a negative grant with
key `stripe:refund:{refund.id}`. `refund.failed` re-grants under
`stripe:refund-failed:{refund.id}`. Disputes use `stripe:dispute:{id}:withdrawn` and
`:reinstated`, and set organization status through the existing status logic with
`effective_at` from the event.

Tax is never credited: credits derive from `amount_subtotal`, not `amount_total`.

## Webhook

`POST /api/v1/nr/billing/stripe/webhook`, `include_in_schema=False`.

1. Read raw body. Verify `Stripe-Signature` against each configured secret with the
   SDK's verifier (constant time, five-minute tolerance). Failure: `400`, nothing stored.
2. Insert `nr_stripe_events` if absent. Already present with `applied`/`ignored`: `200`.
3. Dispatch by type (table in the canonical plan, section 6.4). Unknown types are
   recorded `ignored` and answered `200`.
4. Handler and event row commit together. A handler error rolls back and answers
   `500` so Stripe retries (it retries for up to three days).

Events may arrive duplicated or out of order, so handlers re-fetch the object and key
their effect on the object id, not on the event id alone.

## Routes

Session routes (`get_current_identity`, active organization, owner/admin unless noted):

- `GET /me/config` (any member): `currency`, `purchases_enabled`, `presets`,
  `min_purchase`, `max_purchase`, `can_purchase`.
- `GET /me/fx` (any member): each rate in use with source, `fetched_at`,
  `base_rate`, `reference_rate`, margin and `stale`; each provider instance's price
  currency and the default.
- `GET /me/spend?group_by=model|provider|instance|api_key|user|day&start&end`:
  credits spent per group from `consume` rows, with the summed source amount per
  source currency and the average applied rate.
- `POST /me/checkout-sessions {amount_cad, idempotency_key}` → `{id, url, expires_at}`.
  Requires an owner or admin with a verified email, in an organization that is not
  suspended. Rate-limited per user and per organization. The client's key is stored
  with the session (scoped to organization and person), so a double click or a
  later retry gets the same session back without calling Stripe again; a different
  amount, a paid session or an expired one under the key is a `409`. The key is
  also sent as Stripe's `Idempotency-Key`, for two requests racing.
- `GET /me/checkout-sessions/{id}` → `{status: paid|processing|expired|cancelled,
  credits, balance_after}`.
- `GET /me/purchases?limit&cursor`: live Stripe list for the organization's
  customer, with a short per-organization cache. Rows: created, amount, tax, credits,
  status, refunded amount, `receipt_url`, `invoice_url`, `invoice_pdf`.
- `GET /me/ledger?limit&cursor&kind=funding|all`: the existing `get_ledger` query
  behind session auth. `funding` excludes `consume`.
- `GET /me/notifications` (any member): the caller's choice per customer mail,
  whether they receive billing mail at all (owner/admin with a verified address),
  mail readiness, and the organization's threshold, its default and whether the
  caller may change it.
- `PUT /me/notifications {email?: {kind: bool}, low_balance_threshold?}`. Mail
  choices are the caller's own and apply in every organization they manage. The
  threshold is the active organization's, owner/admin only; `null` returns it to
  `NORTHROUTER_LOW_BALANCE_DEFAULT`. This replaces the planned `/me/settings`.

Service-token routes: `POST /stripe/reconcile {since?}`, `POST /fx/refresh` and
`POST /notifications/sweep`, batch-bounded with a `more` flag like the hold sweep;
`PUT /price-currencies/{provider}` (service token or master key).

Changed: `/me/account` reports `CAD` and adds
`low_balance_threshold`; the funds gates pass `action_url`.

## Low balance

In `post_ledger`, the one place the paid balance changes, after the write and still
under the organization lock:
- A fall to or below the threshold while `low_balance_armed` inserts a `low_balance`
  outbox row and disarms.
- A fall below the floor (`NORTHROUTER_MIN_AVAILABLE`) while `exhausted_armed`
  inserts `credits_exhausted` and disarms both, so one charge crossing both lines
  sends one mail.
- A balance back above a line re-arms it. Changing the threshold re-arms when the
  balance is above the new line.

The request path only ever writes a row. Rows are keyed on the ledger entry that
caused them, so a replayed charge writes nothing new.

## Mail

- **Customer mail:** `credits_added` (a purchase credited), `low_balance`,
  `credits_exhausted`. Sent to the organization's active owners and admins with a
  verified address, read at send time, less anyone who opted out of that kind.
  Members get none.
- **Operator alerts** to `NORTHROUTER_OPERATOR_ALERT_EMAILS` (up to 10 addresses):
  - a paid session that was not credited;
  - a dispute withdrawing funds;
  - each reconcile drift item, and each object reconcile could not apply (once a day);
  - an exchange rate that is stale or missing when no source can refresh it (once per
    stale rate).
  Unset, alerts are recorded and skipped.
- **The sweep** (`POST /notifications/sweep`, cron every minute) sends up to 50 rows,
  committing each one.
  - Skipped instead of sent: mail isn't configured (so turning it on later sends no
    backlog), there are no recipients, the organization is suspended, or it topped up
    before the sweep.
  - A row every send of which failed is retried on later runs and marked `failed`
    after five tries. A row that reached anyone is never resent.

## Tests (`overlays/tests/test_stripe.py`, `test_notifications.py`)

Stripe is faked at the client wrapper; no network in CI.

- `apply_grant` refactor: existing suite unchanged and green.
- FX: conversion and rounding, CAD provider at 1, region fallback for price
  currency, mixed tool/model charge, hold released by source amount after the rate
  moved, no rate refuses before work, stale rate still applies, refresh writes on
  move or hourly only, the FX Quotes response contract, ledger audit columns.
- Checkout: amount bounds, non-manager refused, unverified email refused, client
  idempotency key, customer reuse, metadata contents, dark when unconfigured.
- Fulfil: paid only, wrong currency, wrong mode, metadata/subtotal mismatch credits
  nothing, cross-organization confirm is a 404, concurrent webhook + confirm (PostgreSQL).
- Webhook: bad signature, stale timestamp, rotated secret, duplicate event, two
  events for one object, out-of-order refund before completion, livemode mismatch.
- Refunds: partial, repeated, over-refund cap, failed refund re-grant, negative balance.
- Disputes: suspend on withdrawal, reactivate on reinstatement, stale status ignored.
- Reconcile: missed session is fulfilled, drift is reported, clean run is a no-op.
- Notifications: threshold crossing fires once, re-arms after top-up, sweep delivers
  once, skipped when mail is not ready, every mail renders against the current layout.
- No secret appears in logs or `repr`.

Gates as for every overlay PR: suite on SQLite and PostgreSQL, `make lint`,
`make openapi-check` (overlay routes are not in the published spec), a live local
gateway run with the Stripe CLI forwarding sandbox webhooks.

## Phases (one PR each)

1. **CAD credits and reads** (#17). FX tables, source, refresh and conversion; price
   currencies; `/me/ledger`, `/me/spend`, `/me/fx`, `/me/config`
   (reporting `purchases_enabled: false`); `CAD` on `/me/account`; 402 `action_url`;
   the cutover script. Unblocks dashboard M15a.
2. **Stripe purchases** (#18). `grants.apply_grant` refactor first, then migration, client, checkout, webhook, confirm, purchases,
   reconcile, refunds and disputes. Deploys dark. Unblocks dashboard M15b. As built, it differs from this plan in four ways:
   - Stripe is called over httpx with the version pinned (`2026-06-24.dahlia`) rather than through the SDK, so the
     image needs no new dependency.
   - Modules are flat (`purchases.py`, `stripe_client.py`, `stripe_routes.py`), not a `stripe/` package.
   - Purchases need `NORTHROUTER_STRIPE_PURCHASES_ENABLED=true` as well as the key and webhook secret, because phase 1
     already needs the key for exchange rates.
   - An `nr_stripe_checkouts` table records each created session, for the confirm ownership check and the rate limits.
3. **Notifications** (in #17, as `nr_0006_notifications`). Outbox, sweep, mail bodies,
   low-balance logic, operator alerts. Unblocks dashboard M15c (in Dashboard#26). As
   built, it differs from this plan in three ways:
   - `/me/notifications` replaces `/me/settings`. Mail choices are per person rather
     than a per-organization on/off switch; the threshold stays per organization.
   - Operator alerts go through the same outbox, to a new
     `NORTHROUTER_OPERATOR_ALERT_EMAILS` list.
   - Arming lives in `post_ledger` rather than `charge()`, so refunds, disputes and
     grants arm and re-arm it too. There is a separate flag for the exhausted mail.

## Operations

- Stripe Dashboard: restricted key; webhook endpoint subscribed to exactly the
  handled events; customer emails and branding; Tax registrations.
- Cloudflare: the webhook path must pass with no Access policy and no bot challenge.
- R640 cron, next to the hold sweep: FX refresh every 30 minutes (rates don't move
  enough in half an hour to matter), reconcile every 15 minutes, notification sweep
  every minute.
- README: new settings, routes, rotation steps for the webhook secret, and a
  replacement for the opening paragraph, which still says payment intake lives in a
  separate web service.

## Open items

- How the overlay is installed into the production image (the repo Dockerfile does
  not install `overlays/`), so the `stripe` dependency lands in the same place.
- ~~Confirm FX Quotes preview access~~: confirmed 2026-12-07 against the sandbox. `2026-11-18.preview` serves it,
  and `base_rate` is CAD per USD (1.42649 that day).
- Stripe Tax on the sandbox is `pending` (no head office); purchases were tested there with automatic tax off.
