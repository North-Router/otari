# Stripe credit purchases: overlay implementation plan

**Status:** DRAFT 2026-12-07, for review. Nothing is implemented.

The canonical plan (product decisions D0 to D5, dashboard work, email matrix, rollout)
is `docs/plans/08-stripe-credits.md` in `North-Router/Dashboard`. This file is the
overlay-side spec: what changes in `overlays/northrouter_billing`, and how it stays
out of Otari's source.

## Scope

Organizations buy prepaid credits with one-time Stripe Checkout payments in CAD.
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

If implementation finds a real missing seam, stop and record it here before touching
`src/`. None is expected.

## Module layout

```
overlays/northrouter_billing/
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
  notifications.py   NEW  outbox writes, mail rendering, /notifications/sweep
  mail_templates/    NEW  overlay-owned bodies (html + txt)
  routes.py          EDIT grant_funds delegates to grants.apply_grant; add /me/ledger,
                          /me/settings; /me/account reports the configured currency
  adapter.py         EDIT charge() writes low-balance outbox rows; gates pass action_url
  models.py          EDIT new tables and two nr_orgs columns
  settings.py        EDIT Stripe and notification settings
  overlay.py         EDIT mount the Stripe router only when a secret key is configured
  alembic/versions/nr_0003_stripe.py   NEW
```

`apply_grant` is a pure refactor first, landed and tested on its own, so the existing
overlay suite proves nothing moved before any Stripe code arrives.

## Settings

| Variable | Meaning |
| --- | --- |
| `NORTHROUTER_STRIPE_SECRET_KEY` | Restricted key. Unset: Stripe routes are not mounted and `/me/config` reports `purchases_enabled: false`. |
| `NORTHROUTER_STRIPE_WEBHOOK_SECRET`, `..._PREVIOUS` | Endpoint signing secret, with a second accepted during rotation (same pattern as the service token). Required when the secret key is set. |
| `NORTHROUTER_BILLING_CURRENCY` | What `/me/account` reports. Default stays `USD` until decision D1 is locked. |
| `NORTHROUTER_STRIPE_CREDIT_PER_CAD` | Credits granted per CAD paid, before tax. `1` under D1(a). |
| `NORTHROUTER_STRIPE_MIN_PURCHASE_CAD`, `_MAX_PURCHASE_CAD`, `_PRESETS_CAD` | Purchase bounds and the amounts the dashboard offers. Max is also bounded by `NORTHROUTER_MAX_GRANT_USD`. |
| `NORTHROUTER_STRIPE_AUTOMATIC_TAX`, `_INVOICE_CREATION` | On/off switches for decisions D2 and D5. |
| `NORTHROUTER_BILLING_URL` | Where a customer adds funds. Default `config.ui_link("/billing")`. |
| `NORTHROUTER_LOW_BALANCE_DEFAULT` | Default low-balance threshold; an organization may override it. |

`BillingSettings.__repr__` keeps hiding secrets. A key whose mode (`sk_test_`/`sk_live_`)
disagrees with an event's `livemode` is refused per event.

## Schema (`nr_0003_stripe`, overlay chain only)

- `nr_stripe_customers(org_id FK, livemode, stripe_customer_id, created_at)`, unique
  on `(org_id, livemode)` and on `stripe_customer_id`.
- `nr_stripe_events(event_id PK, type, livemode, outcome, object_id, received_at)`.
  `outcome` is `applied`, `duplicate`, `ignored` or `failed`.
- `nr_stripe_payments(payment_intent_id PK, org_id FK, checkout_session_id UNIQUE,
  purchaser_user_id, credits_granted, credits_reversed, paid_minor, currency,
  disputed, created_at)`. A pointer for refund arithmetic and reconciliation.
  It is not a ledger; anything shown to a customer about money is read from Stripe.
- `nr_notifications(id, org_id FK, kind, dedupe_key UNIQUE, payload_json, created_at,
  sent_at, attempts, last_error)`.
- `nr_orgs.low_balance_threshold` (nullable), `nr_orgs.low_balance_armed` (bool).

## Fulfilment

```
fulfil(db, session):                       # session re-fetched from Stripe, never from the event body alone
    require session.mode == "payment" and session.payment_status == "paid"
    require session.currency == "cad" and session.livemode == configured mode
    org      = metadata.organization_id    # cross-checked with client_reference_id
    credits  = metadata.credits            # cross-checked: amount_subtotal * rate
    insert nr_stripe_payments if absent
    apply_grant(org, +credits,
                idempotency_key = "stripe:cs:" + session.id,
                reason          = "Credit purchase (Stripe)",
                source_ref      = session.payment_intent,
                principal       = "stripe")
    enqueue notification "credits_added" (dedupe on session.id)
    commit                                 # event row, payment row, ledger, outbox: one transaction
```

Called from the webhook, from `GET /me/checkout-sessions/{id}` (after checking the
session belongs to the caller's active organization), and from the reconcile job.
`apply_grant`'s idempotency key makes the three race-safe; a PostgreSQL test runs the
webhook and the confirm concurrently for one session and pins exactly one grant.

`reverse(db, refund)`: credits = `refund.amount / payment.paid_minor` of
`credits_granted`, capped at what is left unreversed, applied as a negative grant with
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
  `min_purchase`, `max_purchase`, `credit_per_cad`, `can_purchase`.
- `POST /me/checkout-sessions {amount_cad, idempotency_key}` → `{id, url, expires_at}`.
  Requires a verified email. Rate-limited per user and per organization. The
  client's key is forwarded as Stripe's `Idempotency-Key`, so a double click yields
  one session.
- `GET /me/checkout-sessions/{id}` → `{status: paid|processing|expired|cancelled,
  credits, balance_after}`.
- `GET /me/purchases?limit&cursor`: live Stripe list for the organization's
  customer, with a short per-organization cache. Rows: created, amount, tax, credits,
  status, refunded amount, `receipt_url`, `invoice_url`, `invoice_pdf`.
- `GET /me/ledger?limit&cursor&kind=funding|all`: the existing `get_ledger` query
  behind session auth. `funding` excludes `consume`.
- `PUT /me/settings {low_balance_threshold, low_balance_enabled}`.

Service-token routes: `POST /stripe/reconcile {since?}` and
`POST /notifications/sweep`, both batch-bounded with a `more` flag like the hold sweep.

Changed: `/me/account` reports `currency` from settings and adds
`low_balance_threshold`; the funds gates pass `action_url`.

## Low balance

In `charge()`, after the ledger write and still under the organization lock: if the
balance moved from above the threshold to at or below it and the flag is armed,
insert a `low_balance` outbox row and disarm. Reaching the floor inserts
`credits_exhausted` the same way. `apply_grant` re-arms when a grant lifts the
balance above the threshold. The request path only ever writes a row.

## Tests (`overlays/tests/test_stripe.py`, `test_notifications.py`)

Stripe is faked at the client wrapper; no network in CI.

- `apply_grant` refactor: existing suite unchanged and green.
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

1. **Reads and refactor.** `grants.apply_grant`, `/me/ledger`, `/me/config`
   (reporting `purchases_enabled: false`), configurable currency, 402 `action_url`.
   No Stripe dependency yet. Unblocks dashboard M15a.
2. **Stripe purchases.** Migration, client, checkout, webhook, confirm, purchases,
   reconcile, refunds and disputes. Deploys dark. Unblocks dashboard M15b.
3. **Notifications.** Outbox, sweep, mail bodies, low-balance logic, `/me/settings`.
   Unblocks dashboard M15c.

## Operations

- Stripe Dashboard: restricted key; webhook endpoint subscribed to exactly the
  handled events; customer emails and branding; Tax registrations.
- Cloudflare: the webhook path must pass with no Access policy and no bot challenge.
- R640 cron, next to the hold sweep: reconcile every 15 minutes, notification sweep
  every minute.
- README: new settings, routes, rotation steps for the webhook secret, and a
  replacement for the opening paragraph, which still says payment intake lives in a
  separate web service.

## Open items

- How the overlay is installed into the production image (the repo Dockerfile does
  not install `overlays/`), so the `stripe` dependency lands in the same place.
- Decision D1 (what a credit is worth) fixes the `NORTHROUTER_BILLING_CURRENCY` default
  and whether the `_USD` setting names get CAD aliases.
