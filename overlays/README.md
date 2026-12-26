# NorthRouter billing overlay

The overlay keeps a prepaid balance of credits per Otari organization and gates
deployment-paid requests on it. One credit is one Canadian dollar. Providers
price calls in the currency they bill (mostly USD); the overlay converts each
hold and charge into credits at the newest exchange rate it has stored from
Stripe or the Bank of Canada, and records the rate on the debit (see [Credits and exchange
rates](#credits-and-exchange-rates)). Organizations buy credits by card through
Stripe Checkout, and refunds and disputes in Stripe take them back (see [Buying
credits with Stripe](#buying-credits-with-stripe)). Operators can also credit,
reverse, suspend and reactivate through the machine API below.

Install the package into the Otari environment:

```bash
python -m pip install -e overlays/
```

## Configuration

Configure the overlay in the server environment, not `config.yml`:

```bash
OTARI_BOOTSTRAP=northrouter_billing.overlay:register
OTARI_DEPLOYMENT_PAID_JOBS=false
NORTHROUTER_BILLING_SERVICE_TOKEN=...            # required, at least 32 characters
NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS=...   # optional, during a rotation
NORTHROUTER_BILLING_OAUTH_CLIENT_ID=northrouter-billing
NORTHROUTER_ORG_CONCURRENCY_LIMIT=8
NORTHROUTER_MIN_AVAILABLE=1.00
NORTHROUTER_MAX_GRANT=10000
NORTHROUTER_FREE_CREDIT_DEFAULT_EXPIRY_DAYS=365
NORTHROUTER_SIGNUP_GRANT_CREDITS=0
NORTHROUTER_SIGNUP_CLAIM_KEY=...                 # required once the grant is positive; never rotate
NORTHROUTER_STRIPE_SECRET_KEY=rk_live_...       # needed to refresh exchange rates
NORTHROUTER_PRICE_CURRENCY_DEFAULT=USD
NORTHROUTER_TOOL_PRICE_CURRENCY=USD
NORTHROUTER_FX_MARGIN_PERCENT=0
NORTHROUTER_FX_MAX_AGE_MINUTES=90
NORTHROUTER_FX_REFUSE_AFTER_HOURS=24
NORTHROUTER_FX_MAX_CHANGE_PERCENT=5
NORTHROUTER_FX_FALLBACK=bank_of_canada
NORTHROUTER_BILLING_URL=https://app.northrouter.ca/billing
NORTHROUTER_STRIPE_WEBHOOK_SECRET=whsec_...       # with the key, turns on the webhook
NORTHROUTER_STRIPE_PURCHASES_ENABLED=true         # off by default: purchases deploy dark
NORTHROUTER_PURCHASE_SETTLE_DAYS=14
NORTHROUTER_PURCHASE_WINDOW_DAYS=30
NORTHROUTER_LOW_BALANCE_DEFAULT=5.00
NORTHROUTER_OPERATOR_ALERT_EMAILS=ops@northrouter.ca
```

| Variable | Meaning |
| --- | --- |
| `NORTHROUTER_BILLING_SERVICE_TOKEN` | Bearer token the web service authenticates with. Required at startup and at least 32 characters; generate it with `openssl rand -base64 48`. It can credit any amount up to the grant cap, so keep it in a secret store and never log it. |
| `NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS` | A second accepted token, so the service token can rotate without downtime. See [Rotating the service token](#rotating-the-service-token). |
| `NORTHROUTER_BILLING_OAUTH_CLIENT_ID` | The `oauth_apps` client whose keys may read billing for their organization. Unset, only the service token and the master key read. |
| `NORTHROUTER_ORG_CONCURRENCY_LIMIT` | Deployment-paid model calls one organization may have in flight at once. Defaults to 8. |
| `NORTHROUTER_MIN_AVAILABLE` | Balance, in credits, below which deployment-paid requests are refused with `402 insufficient_funds`. Defaults to 1.00. The older `NORTHROUTER_MIN_AVAILABLE_USD` is still read when this is unset. |
| `NORTHROUTER_MAX_GRANT` | Largest single grant or reversal accepted, in credits, and the largest purchase a checkout can start. A paid purchase is credited even if this is lowered after its checkout started. Defaults to 10000. `NORTHROUTER_MAX_GRANT_USD` is still read when this is unset. |
| `NORTHROUTER_STRIPE_SECRET_KEY` | A Stripe secret or restricted key. Exchange rates are refreshed from Stripe with it, and credit purchases need it. Unset, `POST /fx/refresh` falls back to the Bank of Canada (unless `NORTHROUTER_FX_FALLBACK=none`), and purchases stay unavailable. |
| `NORTHROUTER_FX_STRIPE_API_VERSION` | The `Stripe-Version` the FX Quotes call sends. FX Quotes is a Stripe preview API served only under a preview version; defaults to `2026-11-18.preview`. |
| `NORTHROUTER_PRICE_CURRENCY_DEFAULT` | The currency a provider instance's prices are in unless `PUT /price-currencies/{provider}` says otherwise. Defaults to `USD`. |
| `NORTHROUTER_TOOL_PRICE_CURRENCY` | The currency gateway-run tools (web search) are priced in. Defaults to `USD`. |
| `NORTHROUTER_FX_MARGIN_PERCENT` | Added on top of the source's base rate before it is applied, 0 to 10. Customers see it in `/me/fx`. Defaults to 0. |
| `NORTHROUTER_FX_MAX_AGE_MINUTES` | A rate not reconfirmed for longer than this is still applied, but reported `stale`. Defaults to 90: with the refresh every 30 minutes, two runs in a row have failed. |
| `NORTHROUTER_FX_REFUSE_AFTER_HOURS` | A rate not reconfirmed for longer than this is no longer applied to new calls: the funds gates refuse calls priced in that currency until a refresh lands. A call already served is still charged at it. 1 to 720, longer than `NORTHROUTER_FX_MAX_AGE_MINUTES`; defaults to 24. |
| `NORTHROUTER_FX_MAX_CHANGE_PERCENT` | A refreshed base rate that moves more than this percentage from the stored one is not stored, so an inverted or malformed quote cannot misprice every call. Above 0 and at most 50; defaults to 5. See [Refreshing rates](#refreshing-rates) for storing a real move. |
| `NORTHROUTER_FX_FALLBACK` | Where a refresh turns when Stripe is not configured, fails, or its rate is refused: `bank_of_canada` (the default) or `none`. |
| `NORTHROUTER_BILLING_URL` | Where a customer adds funds. A refused request carries it as `billing_url` and the `Otari-Billing-Url` header. Unset, refusals carry no link. |
| `NORTHROUTER_STRIPE_PRESETS_CAD`, `NORTHROUTER_STRIPE_MIN_PURCHASE_CAD`, `NORTHROUTER_STRIPE_MAX_PURCHASE_CAD` | The purchase amounts `/me/config` offers: `10,20,50`, `5` and `500`. The presets suit the first [purchase limit](#purchase-limits) tier ($20 per purchase): a new organization can choose $10 or $20, and $50 opens at the next tier. Purchases are whole numbers of credits, so the presets and both bounds are whole dollars. The maximum is a ceiling above every organization's [purchase limit](#purchase-limits), an operator's override included. With purchases enabled, the maximum must not be above `NORTHROUTER_MAX_GRANT`, or the overlay refuses to start. |
| `NORTHROUTER_PURCHASE_TIERS` | The [purchase limit](#purchase-limits) ladder, as JSON: `[{"settled": "0", "per_purchase": "20", "window": "40"}, ...]`, up to 10 tiers, amounts in credits, none negative: `settled` to the cent, `per_purchase` and `window` in whole dollars, `per_purchase` at least 1. The first tier starts at `settled` 0; each later tier needs more settled purchases and allows at least as much; `per_purchase` is never above `window`. With purchases enabled, the first tier's `per_purchase` must not be below the minimum purchase. Unset, the default ladder below applies. Changing it needs a restart. |
| `NORTHROUTER_PURCHASE_SETTLE_DAYS`, `NORTHROUTER_PURCHASE_WINDOW_DAYS` | How old a purchase must be to count towards a higher tier, and the rolling window an organization's purchases are totalled over. 1 to 365; default 14 and 30. The window must not be shorter than the settling period. |
| `NORTHROUTER_PURCHASE_LIMIT_ALERTS` | `false` stops the operator alert sent when a purchase fills an organization's window (see [Fraud alerts](#fraud-alerts)). Defaults to on. |
| `NORTHROUTER_STRIPE_WEBHOOK_SECRET`, `NORTHROUTER_STRIPE_WEBHOOK_SECRET_PREVIOUS` | The webhook endpoint's signing secret, and a second one accepted while it rotates. Needs the secret key. Unset, the webhook answers `404`. |
| `NORTHROUTER_STRIPE_PURCHASES_ENABLED` | `true` lets owners and admins buy credits in the organizations an operator has allowed (see [Allowing purchases](#allowing-purchases)). Needs the key and a webhook secret, and refuses to start without them. Defaults to off, so the key can be set for exchange rates alone. |
| `NORTHROUTER_LOW_BALANCE_DEFAULT` | The low-balance mail's threshold, in credits, for an organization that has not set its own. Zero or more; defaults to 5. |
| `NORTHROUTER_OPERATOR_ALERT_EMAILS` | Up to 10 comma-separated addresses that get operator alerts: a paid purchase not credited, a dispute, a Radar early fraud warning, a card tied to fraud paying for another organization, a purchase filling an organization's window, reconcile drift, a refresh that fell back to the Bank of Canada, an exchange rate no source can refresh. Unset, alerts are recorded and skipped. |
| `NORTHROUTER_STRIPE_AUTOMATIC_TAX` | Stripe Tax on every purchase. Defaults on; switch it off only in a sandbox whose Stripe Tax is not set up. |
| `NORTHROUTER_STRIPE_INVOICE_CREATION` | A Stripe invoice for every purchase, which Stripe bills for. Defaults off: the customer still gets Stripe's receipt, and `/me/config` reports `invoices_enabled: false` so the dashboard hides the invoice links. |
| `NORTHROUTER_STRIPE_FEE_PERCENT`, `NORTHROUTER_STRIPE_FEE_FIXED_CAD` | What the [service fee](#the-service-fee) assumes Stripe keeps from a payment: a percentage of the total, tax included, 0 to 20, and a fixed amount in CAD, 0 to 5, to the cent. Default `4.2` and `0.37` (the C$0.30 card fee plus C$0.07 for Radar). Set both to 0 for no fee. |
| `NORTHROUTER_STRIPE_TAX_CODE` | The product tax code for credits (`txcd_` and eight digits). Unset, Stripe uses the account's default. |
| `NORTHROUTER_STRIPE_API_VERSION` | The `Stripe-Version` every Stripe call but FX Quotes pins. Defaults to `2026-06-24.dahlia`. |
| `NORTHROUTER_FREE_CREDIT_DEFAULT_EXPIRY_DAYS` | How long a free-credit grant lasts when it names no `expires_at`. Between 1 and 365; defaults to 365. See [Free credit](#free-credit). |
| `NORTHROUTER_SIGNUP_GRANT_CREDITS` | Free credit (CAD) granted to the organization a new signup founds, expiring like any free-credit grant. Zero, the default, grants nothing. See [Free credit](#free-credit). |
| `NORTHROUTER_SIGNUP_CLAIM_KEY` | Secret (32+ chars) keying the HMAC that claims each signup address in `nr_signup_grants`. Required whenever the signup grant is positive, and must never rotate: a rotation makes every stored claim unmatchable and silently re-arms the grant for every past address. |

`OTARI_DEPLOYMENT_PAID_JOBS=false` is a core setting, not the overlay's. Leave
it out and the overlay logs a warning at startup: a batch or video job on a
hosted provider is charged only when its results are accounted, so the balance
check cannot bound what one job costs.

### How far a balance can go negative

Requests are admitted on the balance alone and charged when they settle, so
concurrent requests can take an organization below zero. The exposure is about
`NORTHROUTER_ORG_CONCURRENCY_LIMIT` times the most expensive single request,
from a balance at the floor. Direct gateway tool calls (web search, code
execution) take no concurrency slot. Raise the floor or lower the limit if the
models you host cost more per request.

The model's share of a request on a free-tier model never takes the balance
below zero: what free credit and the balance cannot cover is absorbed (see
[Free credit](#free-credit)), so that exposure is a cost to the deployment
rather than a debt.

### Rotating the service token

1. Set `NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS` to the current token and
   `NORTHROUTER_BILLING_SERVICE_TOKEN` to the new one; restart Otari.
2. Switch the web service to the new token.
3. Unset `NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS`; restart Otari.

Grants and status events record which token authorized them (`service`,
`service_previous` or `master`).

## Billing website sign-in

Register the billing website under `oauth_apps` in Otari's `config.yml` with
the client ID matching `NORTHROUTER_BILLING_OAUTH_CLIENT_ID`. The website signs
users in through Otari's PKCE OAuth app flow (`docs/oauth-apps.md`) and
receives a revocable self-service API key. Otari records the issuing app on the
key in a column only the app flow writes; a key a member mints for themselves
is refused even if its `metadata` names the app. Keys issued before that column
existed are refused until the user signs in to the website again.

## Database

Run the overlay's migration chain against the same database Otari uses:

```bash
NORTHROUTER_DATABASE_URL=sqlite+aiosqlite:///./otari.db \
  python -m alembic -c overlays/northrouter_billing/alembic.ini upgrade head
```

For PostgreSQL, set `NORTHROUTER_DATABASE_URL` to Otari's database URL. The
overlay uses its own `nr_alembic_version` table, and autogenerate only ever
compares `nr_*` tables, so it never proposes changes to Otari's schema.

The chain was reset to a single `nr_0001_initial` revision before the overlay
was first deployed. A development database migrated with an earlier revision
needs its `nr_*` tables and `nr_alembic_version` dropped once before
`upgrade head`; `overlays/scripts/reset_dev_db.py` does exactly that (dry run
by default, `--yes` to apply, `nr_*` tables only, never Otari's).

## Route surface

All routes mount under `/api/v1/nr/billing`, gated on the `northrouter_billing`
capability:

| Route | Auth |
| --- | --- |
| `POST /orgs/{organization_id}/grants` | Service token or master key |
| `POST /orgs/{organization_id}/status` | Service token or master key |
| `PUT /orgs/{organization_id}/purchases` | Service token or master key |
| `GET /orgs/{organization_id}/purchase-limits` | Service token or master key |
| `PUT /orgs/{organization_id}/purchase-limits`, `DELETE /orgs/{organization_id}/purchase-limits` | Service token or master key |
| `POST /orgs/{organization_id}/lots/{lot_id}/expire` | Service token or master key |
| `GET /free-tier/models` | Service token or master key |
| `PUT /free-tier/models` | Service token or master key |
| `DELETE /free-tier/models?provider=&model=` | Service token or master key |
| `POST /holds/sweep` | Service token or master key |
| `GET /orgs/{organization_id}/account` | Service token, master key, or the billing app's key of an organization owner/admin |
| `GET /orgs/{organization_id}/ledger?kind=funding\|all&limit=&cursor=` | Service token, master key, or the billing app's key of an organization owner/admin |
| `GET /context` | The billing app's key (any active organization member) or master key |
| `GET /me/account` | Dashboard session of an owner/admin of the active organization |
| `GET /me/ledger?kind=funding\|all&limit=&cursor=` | Dashboard session of an owner/admin |
| `GET /me/spend?group_by=model\|provider\|instance\|api_key\|user\|day&start=&end=` | Dashboard session of an owner/admin |
| `GET /me/config` | Dashboard session of any active member |
| `GET /me/fx` | Dashboard session of any active member |
| `POST /fx/refresh` | Service token or master key |
| `GET /price-currencies` | Service token or master key |
| `PUT /price-currencies/{provider}`, `DELETE /price-currencies/{provider}` | Service token or master key |
| `GET /me/purchase-quote?amount_cad=` | Dashboard session of any active member |
| `POST /me/checkout-sessions` | Dashboard session of an owner/admin with a verified address |
| `GET /me/checkout-sessions/{id}` | Dashboard session of an owner/admin of the organization that started it |
| `GET /me/purchases?limit=&cursor=` | Dashboard session of an owner/admin |
| `GET /me/purchases/{id}/receipt`, `GET /me/purchases/{id}/invoice` | Dashboard session of an owner/admin of the organization that bought it |
| `POST /stripe/webhook` | Stripe's signature over the raw body |
| `POST /stripe/reconcile` | Service token or master key |
| `GET /me/notifications` | Dashboard session of any active member |
| `PUT /me/notifications` | Dashboard session of any active member; the threshold, an owner/admin |
| `POST /notifications/sweep` | Service token or master key |

The master key is accepted only in a header. A dashboard session reaches only
the `/me/` routes.

### Grants

A grant has a signed decimal `amount` in credits (CAD), a non-empty `idempotency_key`, a
`reason`, and an optional `source_ref` (the web service's own payment id).
Positive amounts append a `grant`; negative amounts append a `refund` and may
take the balance below zero. The key and ledger update commit together. A
replay returns the original amount, ledger entry and resulting balance without
crediting twice; reusing a key with a different payload is a `409`. Amounts
beyond `NORTHROUTER_MAX_GRANT` either way are a `422`.

The `reason` is shown to the organization's owners and admins in their ledger,
so keep internal notes in `source_ref` or in the web service.

A grant with a `scope` other than `general` (for example `free_tier`) creates a
free-credit lot instead of adding to the balance. It must be positive, may set
an `expires_at` (timezone required; otherwise `NORTHROUTER_FREE_CREDIT_DEFAULT_EXPIRY_DAYS`
from now), and is still capped by `NORTHROUTER_MAX_GRANT`. An `expires_at`
less than one hour or more than one year from now is a `422`, as is one on a
`general` grant; a retry of a grant already made replays even after its expiry
has passed. The lot is keyed on `source_ref`, or on the
idempotency key when there is none: a second grant naming the same `source_ref`
reuses the lot and credits nothing (`granted: false`), and one that disagrees
with it on scope, amount or an explicit expiry is a `409`. The response adds
`scope`, `lot_id` and `expires_at`.

### Status

A status request sets `status` to `active` or `suspended` with a `reason` and
the `effective_at` time the web service made the decision (timezone required,
at most five minutes ahead of Otari's clock). A decision older than the one in
force is recorded and ignored, so a delayed retry cannot undo a newer decision;
the response's `applied` says which happened. Every decision is kept in
`nr_status_events`. A suspended organization is refused by the billing gate.

### Reads

`/account` returns the status, balance, held, available and floor; the service
token and master key also see the suspension reason and when the status took
effect, whether purchases are allowed (`purchases_allowed`), plus `free_credit` (the unexpired lots with their `id`, `scope`,
`amount` (the original grant), `remaining`, `expires_at` and `source_ref`, and their total `balance`),
`ever_used_paid_model` and `categories_used`. `/me/account` adds a
`free_credit` total when the organization has any. Both summaries carry
`nearest_expiry`, the soonest date any lot expires, and `nearest_expiry_amount`,
what expires then; both are `null` when no lot expires. `balance` and
`available` never include free credit.

`/ledger` pages newest first, without hold and release rows: pass
`next_cursor` back as `cursor`. `kind=funding` keeps only `grant`, `refund` and
`expire` rows (credits moved other than by spending); the default `all` keeps
every row except hold and release. Every row carries its `scope`, `general` for
the balance or the lot scope for free credit. The service token and master key
also see each entry's `ref`.

### Free credit

Free credit is promotional money held apart from the balance, in lots that
each carry their own expiry. It pays only for the models a rule marks
free-tier, and a model no rule names is never free-tier.

`PUT /free-tier/models` takes a `provider`, the provider instance name as
`instance:model` selectors use it (`lan_sovereign`, not its API type), the
exact `model` id on that provider, a `category` (`text`, `vision`,
`embedding`, `audio` or `other`) and an optional `free_tier_scope`. There are
no wildcards, so adding a model never makes it free-tier. A rule for a hosted
provider also covers its regions (`lan_sovereign@ca`), unless a region has a
rule of its own. `GET /free-tier/models` lists every rule.

Signed-in users and API keys see which models are free-tier through Otari's
own model listing: `GET /api/v1/models?free_tier=true` lists the models free
credit can pay for on at least one provider that serves them.

A request on a free-tier model is admitted when the organization holds any
unexpired credit in that scope, or a balance at the floor. Its charge draws
the model's share from the lots soonest-expiring first, then from the balance,
and whatever neither covers is absorbed: it is recorded as a scoped `consume`
whose `ref` ends in `:absorbed` and leaves the balance untouched. Gateway-run
tools (web search, code execution) are paid usage even inside a free-tier
model's request: they need a funded balance to run and are always charged to
it. A hold never claims lots: a call on a free-tier model holds only the share
its scope's lots leave uncovered, up to the balance, and a call on anything else
holds against the balance alone. An organization holding only free credit that
calls anything else is told that free credit only pays for free-tier models.

Lots stack, each with its own expiry, so milestone credit (signing up, a first
API key, a first vision call) and any future monthly allotment are all just
grants. A monthly allotment is a grant whose `source_ref` names the month
(`monthly:{organization_id}:YYYY-MM`) and whose `expires_at` is the month's
end, so a retried or duplicated push lands one lot. The only grant the overlay
makes on its own is the signup grant below; every other lot arrives as a grant.

The signup grant: where `NORTHROUTER_SIGNUP_GRANT_CREDITS` is positive, a
signup that registers a new identity and founds its default organization
grants that much free credit to the new organization, in the signup's own
transaction. Two claims keep it honest. The idempotency key is
`signup:{organization_id}`, so one organization can hold the grant exactly
once and a repeated call credits nothing. And the address is claimed in
`nr_signup_grants` as an HMAC keyed by `NORTHROUTER_SIGNUP_CLAIM_KEY` (keyed,
not a bare hash, because the claim outlives the account and a bare hash of an
email stays guessable), so one address earns the credit once even by deleting
the account and signing up again. Aliased addresses (`+tag`, Gmail dots) count
as different addresses. A signup that claims an existing identity, and an
organization created later by an existing user, trigger nothing. The lot is
scoped `free_tier`, so a model rule must use `free_tier_scope: "free_tier"`
for the credit to pay for it. While the variable is positive the overlay makes
the signup grant itself: an external service must not also push a signup
grant, or the organization holds two welcome lots.

To try it, mark a model free-tier, grant an organization some credit, and read
it back (with `NR` as `https://<otari>/api/v1/nr/billing` and `TOKEN` as the
service token):

```bash
curl -X PUT "$NR/free-tier/models" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"provider": "lan_sovereign", "model": "google/gemma-4-12b", "category": "text", "free_tier_scope": "free_tier"}'

curl -X POST "$NR/orgs/$ORG_ID/grants" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"amount": "5", "idempotency_key": "welcome-'"$ORG_ID"'", "reason": "Welcome credit", "scope": "free_tier"}'

curl "$NR/orgs/$ORG_ID/account" -H "Authorization: Bearer $TOKEN"
```

The organization's members then see the model under
`GET /api/v1/models?free_tier=true`, and `/me/account` shows the credit.

`POST /orgs/{organization_id}/lots/{lot_id}/expire` with a `reason` writes off
what a lot has left, as a scoped `expire` entry whose metadata records the
reason and the principal. Calling it again on a written-off lot writes nothing.
Lots that expire on their own are not yet written off automatically, so
reconciling a scope (grants less `consume` entries carrying a `lot_id`, less
`expire` entries) leaves their remainder unaccounted until a sweep exists.

**Known issue: expired free credit never leaves the ledger.** Customers see the
same gap. An expired lot stops counting toward `free_credit` in `/me/account`,
but `/me/ledger` keeps only its original `grant` row (whose `expires_at` is now
in the past) and never shows an `expire` row for what was left. So the credit
activity a customer sees does not add up to their free credit. The fix is an
expiry sweep, like the hold sweep, that writes each lapsed lot's remainder off
as an `expire` entry. It is not built yet.

### Hold sweep

Each hold carries the name Otari gives it (`hold_id`), and a release ends that
hold alone; releasing a hold already released or swept writes nothing. A hold
expires after the time Otari asks for (15 minutes for a pass-through call, a
day or two for a video or a batch), or after an hour where it asks for none.
`POST /holds/sweep` releases up to 500 expired holds per call and returns
`more: true` while more remain; run it on a schedule.

A charge Otari sends with an idempotency key lands once: a replay finds the
`consume` entry the first one wrote and writes nothing.

## Credits and exchange rates

Balances, grants, holds and charges are all in credits, and one credit is one
Canadian dollar. Core still prices each call in the currency its provider bills;
the overlay converts each hold and each charge:

- **Which currency.** A provider instance's price currency is the row
  `PUT /price-currencies/{provider}` stored for it, falling back from a region
  (`tokenhub@sg`) to its provider (`tokenhub`), and otherwise
  `NORTHROUTER_PRICE_CURRENCY_DEFAULT`. A call that names no instance, and a
  hold placed without a model, uses the default. Gateway-run tools use `NORTHROUTER_TOOL_PRICE_CURRENCY`,
  so one charge may convert its tools' part and its model's part differently.
  CAD converts at exactly 1.
- **Which rate.** The newest row in `nr_fx_rates` for that currency. Nothing on
  the request path calls Stripe. A charge reads each rate once, so its rows
  never mix two.
- **What is recorded.** Every debit row keeps `source_amount`,
  `source_currency`, `fx_rate` and `fx_rate_id`, plus the provider, instance
  and model it paid for. A charge split across free-credit lots splits the
  source amount in proportion, and the rows still add up to exactly what core
  priced. A charge whose parts are in different currencies records them in its
  metadata instead. A hold also keeps the amount core held, in core's
  currency, and returns it to core as what was held.
- **No rate, or too old.** With no stored rate for a currency, or one its
  source last confirmed more than `NORTHROUTER_FX_REFUSE_AFTER_HOURS` ago, the
  funds gates refuse calls priced in it before any work is done (`402`,
  "Pricing for this model is temporarily unavailable"). A charge for a call
  already served is never refused: it converts at the newest rate whatever its
  age. A rate past `NORTHROUTER_FX_MAX_AGE_MINUTES` but inside that limit is
  still applied and reported `stale`.

### Refreshing rates

`POST /fx/refresh` asks Stripe's FX Quotes API (`POST /v1/fx_quotes`,
`lock_duration=none`, which Stripe does not charge for) for every currency in
use into CAD. Without `NORTHROUTER_STRIPE_SECRET_KEY` it asks the Bank of
Canada (below) instead, and no fallback alert is sent. It stores Stripe's
`base_rate` (before Stripe's own FX fee) plus
`NORTHROUTER_FX_MARGIN_PERCENT`. An unchanged rate only reconfirms the newest
row, and a new row is written at least hourly. Run it every 30 minutes from
cron: the rate only feeds price estimates and the conversion of each call, and
exchange rates don't move enough in half an hour to matter.

A fetched base rate that moves more than `NORTHROUTER_FX_MAX_CHANGE_PERCENT`
from the stored one is refused. A real move that big within one refresh is
rare, but an inverted or malformed quote would look like that. The first rate
for a currency has nothing to compare with, so check it by eye.

If Stripe is not configured, fails, or its rate is refused, the refresh asks the Bank of Canada
instead: its Valet API's daily rate `FX{currency}CAD`, which needs no key. It is
published on business days only, and one older than seven days is not used. Its
rate is held to the same change limit, and stored with `source` set to
`bank_of_canada`. The response says which source the rates came from and lists
any source that failed:

```json
{"rates": [...], "source": "bank_of_canada", "failures": [{"source": "stripe", "error": "..."}]}
```

A refresh that falls back to the Bank of Canada after asking Stripe also owes an
[operator alert](#billing-mail) naming Stripe's error and the rates stored. It is
sent once per Stripe outage: the alert is keyed by when Stripe last confirmed a
rate, so later refreshes in the same outage add nothing, and Stripe failing again
after a successful refresh sends a new one.

When no source gives a rate that can be stored, the refresh answers `502`
naming each source's error, and the stored rates stay in use until
`NORTHROUTER_FX_REFUSE_AFTER_HOURS` passes. If the rate really did move that far,
check it and store it with:

```bash
curl -fsS -X POST https://api.northrouter.ca/api/v1/nr/billing/fx/refresh \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H 'Content-Type: application/json' -d '{"accept_change": true}'
```

That stores the source's rate, Stripe's or the Bank of Canada's, without the
change limit. FX Quotes is a Stripe preview API. Confirm the account can call it
and which preview version to pin before relying on it.

### Balances from before `nr_0004_cad_fx`

A one-time cutover script for restating USD-unit balances as CAD credits was
removed after NorthRouter's deployment determined that every pre-existing
balance was CAD-native, so no conversion applies. If a deployment ever does
carry USD-unit balances across this migration, the script is preserved in git
history (added in `d864bcf85`, removed in this change); restore it from there
rather than rewriting it.

`nr_0010_legacy_usd_source` settles what the old consume rows *mean*. Rows written
before `nr_0004_cad_fx` hold USD-unit amounts with no source columns, so readers had
to guess: the dashboard read them as CAD, the spend route read them as USD. The
migration writes the guess down, stamping each one `source_currency='USD'`,
`source_amount` equal to its credits and `fx_rate` 1, which is what the debit actually
was. Amounts are untouched, so the ledger still reconciles. Rows whose metadata carries
an `fx` audit are skipped and logged: that key predates the CAD switch's fix for
mixed-currency charges, so such a row is either one of those or a stamping failure,
and guessing USD at rate 1 is wrong for both. The spend route refuses to estimate a
group containing them. `GET /me/spend` then reports `estimated_cad`, those source
amounts restated at the newest stored rate, beside the `credits` the balance actually
paid.

`nr_0011_remeter_legacy_usd` finishes that stamp. Credits are CAD, so the pre-CAD
meter charging one credit per US dollar under-charged; the migration re-meters
exactly the rows `nr_0010` stamped at the newest stored USD->CAD rate: `amount`
becomes what the call costs in credits, `fx_rate` records the rate applied, and the
original credit figure stays recoverable as `source_amount`. Only `general`-scope
rows are re-metered: free-tier lot draws and `absorbed` rows never moved the paid
balance, so they keep their rate-1 stamp and their lot reconciliation. Each org's
balance moves by the total extra credits its re-metered rows now cost, and a balance
that ends negative is allowed: uniform accounting is the product decision. Amounts
are computed per row in Python and written back with bound updates, so stored
amounts and balance deltas agree on every backend. `fx_rate_id` stays NULL, and the
NULL beside an `fx_rate` that is no longer 1 is the downgrade signature; a
live-written USD charge always names its rate row, so it can never match (hand-
stamped rows must set `fx_rate_id` to stay out of it, and only rows whose
`source_amount` still equals their `amount` (a clean stamp) are touched. The
migration refuses to run when stamped rows exist but no rate has ever been stored,
logs the rate row it used, and its downgrade restores amounts, rate 1 and balances
from each row's own figures: no rate needed, and it refuses rather than guesses if
the candidates carry mixed rates. Deploy notes: the balance move bypasses
`post_ledger`, so no low-balance or exhausted mail fires; the migration logs every
moved org as `org <id> balance <before> -> <after>` and those orgs must be followed
up with directly. Rows are updated one at a time so stored amounts and deltas agree,
which costs a round trip per row: on a large pre-CAD ledger, run it in a quiet window.

## Buying credits with Stripe

An owner or admin picks an amount (`/me/config` lists the presets and bounds) and
the dashboard calls `POST /me/checkout-sessions {"amount_cad": "50",
"idempotency_key": "..."}`. The overlay finds or creates the organization's
Stripe Customer, creates a Checkout Session (card only, CAD, Stripe Tax, an
invoice only when `NORTHROUTER_STRIPE_INVOICE_CREATION` is on, 31-minute expiry)
and returns its `url`; the dashboard sends the browser there. One credit is one
Canadian dollar, and the session charges the credits plus a
[service fee](#the-service-fee), before tax. Purchases are whole numbers of
credits: an amount with cents is refused with `422`.

Only an owner or admin with a verified email address, in an organization that
an operator has allowed and that is not suspended, can buy. `/me/config` says
why the button is off in `purchase_blocked_reason`: `unavailable`,
`not_allowed`, `not_a_manager`, `suspended`, `email_unverified` or
`limit_reached` (see [Purchase limits](#purchase-limits)), in that order. `purchases_enabled` is the deployment's switch alone, and says the
purchase history can be read. In an organization that is not allowed it stays
`true`, `can_purchase` is `false` with `not_allowed`, and `POST
/me/checkout-sessions` answers `404` without calling Stripe. Its purchase
history, receipts and invoices stay readable. A suspended organization is refused with
`403`, so it can neither buy credits it could not spend nor buy its way around
a dispute's suspension. A purchase already paid is still credited.

The dashboard's key is stored with the session, scoped to the organization and
person, so a double click or a retry opens one session. A repeat under the key
returns the stored session without calling Stripe again, however much later it
comes. It answers `409` instead when the amount differs, when the session is
already paid, or when it expires within two minutes; the dashboard then starts
over with a new key. The key is also Stripe's idempotency key, which covers two
requests racing before either is recorded: the second gets a `409` saying the
purchase is already being started. If Stripe made a session but recording it
failed, a retry under the key gets a `409` asking for a new purchase.

Stripe returns the customer to `NORTHROUTER_BILLING_URL?checkout=success&session_id=...`
and the dashboard calls `GET /me/checkout-sessions/{id}`. The session is read
from Stripe and credited if it is paid: `{status: paid|processing|open|expired|rejected,
credits, balance_after}`. The webhook and the reconcile job run the same
fulfilment, keyed `stripe:cs:{session}`, so a purchase is credited once whichever
arrives first.

A session is credited only when Stripe says it is complete and paid, in CAD, in
the key's mode, for the organization named in both its metadata and
`client_reference_id`, and when the credits and service fee recorded at creation
add up to the amount charged before tax. The overlay must also have recorded the
session when it made it, for the same organization, credits, amount and mode, so a session made any
other way on the Stripe account (a Payment Link, or one made in the Stripe
Dashboard) is never credited. Anything else credits nothing, is logged as an
error and raises an operator alert.

### The service fee

Stripe keeps part of every payment, so a purchase of 5 credits that charged
C$5.00 would leave North Router less than C$5.00 to back them. Each purchase
therefore charges a service fee on top of the credits, worked out so that once
Stripe has taken its fees and the tax has been passed on, North Router keeps at
least the credits it grants. Only the credits are granted; the fee is not.

Stripe keeps a percentage `p` of the total, tax included, and a fixed `f` per
payment. The defaults cover the most a card payment through Checkout costs:

| Stripe fee | Rate |
| --- | --- |
| Card, issued in Canada | 2.9% + C$0.30 |
| Card, issued elsewhere | + 0.8% |
| Stripe Tax on Checkout | 0.5% |
| Radar fraud screening, per payment | C$0.07 |
| `p`, `f` | 4.2%, C$0.37 |

Of a subtotal `S` (credits plus fee) taxed at `t`, the customer pays `S(1 + t)`.
Stripe keeps `p * S(1 + t) + f`, the tax `S * t` is remitted, and North Router
keeps `S - p * S(1 + t) - f`. Setting that equal to the credits `C`:

```text
S = (C + f) / (1 - p * (1 + t)), rounded up to the cent, plus 0.01
fee = S - C
```

Checkout works out the tax only after the customer gives an address, so `t` is
the highest Canadian sales tax, 15% (HST), when Stripe Tax is on, and 0 when it
is off. Stripe rounds its card fee and its Stripe Tax fee to the cent
separately, so together they can come to a cent more than `p` of the total; the
extra cent covers that. With both fee settings at 0 there is no fee, and no
extra cent. With the defaults the divisor is `1 - 0.042 * 1.15 = 0.9517`:

| Credits | Service fee | Charged before tax | Total in Ontario (13% HST) |
| --- | --- | --- | --- |
| 5.00 | 0.66 | 5.66 | 6.40 |
| 10.00 | 0.91 | 10.91 | 12.33 |
| 25.00 | 1.67 | 26.67 | 30.14 |
| 100.00 | 5.48 | 105.48 | 119.19 |
| 500.00 | 25.78 | 525.78 | 594.13 |

Checkout shows two lines, "North Router credits" (one unit per credit at
$1.00, so the receipt reads "North Router credits × 80") and "Service fee",
both taxed
the same way (`NORTHROUTER_STRIPE_TAX_CODE` applies to both), and Stripe adds
the tax line. The session metadata carries `credits` and `service_fee`, and the
recorded checkout keeps the credits and the amount before tax, which fulfilment
checks. `GET /me/purchase-quote?amount_cad=5` answers
`{"currency": "CAD", "credits": "5.00", "service_fee": "0.66", "subtotal": "5.66"}`
without calling Stripe, checked against the same bounds as a purchase, so the
dashboard can show the charge before the customer leaves for Stripe.
`/me/config` carries the same for each preset in `preset_quotes`, and the
inputs in `service_fee` (`percent`, `fixed`, `tax_allowance_percent`).
`/me/purchases` adds each purchase's `service_fee`; a purchase made before the
fee shows `0.00`.

A refund is prorated on the total paid, fee and tax included, so a full refund
takes back every credit. Stripe does not return its own fees on a refund, so
North Router absorbs the fee of a refunded purchase.

### Allowing purchases

Purchases are open for every organization: `nr_0016_open_purchases` flipped the
`purchases_allowed` default on and opened every existing organization, so any
organization's owners and admins can self-fund on Stripe. The per-organization
switch stays for stopping one organization - fraud triage, a live dispute, or a
manual hold:

```bash
curl -X PUT "$OTARI/api/v1/nr/billing/orgs/$ORG_ID/purchases" \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"allowed": false}'
```

`{"allowed": true}` starts them again. Stopping refuses new checkouts only: a
checkout already started is still credited when it is paid, by the return
page, the webhook or reconcile, and the organization's purchase history,
receipts and invoices stay readable. Each change is logged with who made it. The
setting is `nr_orgs.purchases_allowed`; migration `nr_0007_purchase_access`
first added it. `NORTHROUTER_STRIPE_PURCHASES_ENABLED`
stays the switch for the whole deployment: with it off, no organization can buy.

Two edges to know about. An organization with no billing row at all (one
created outside the signup flow, such as a user's additional organization
or a claim-founded one) is refused until an operator provisions it, with
`PUT /orgs/{org}/purchases` or any other route that creates the row; a
signup through the signup flow gets its row at signup, with or without a
signup grant. And the `nr_0016` upgrade reopens every organization that
had been stopped along with the never-allowed ones (the flag cannot tell
the two apart), so re-stop anything stopped on purpose right after the
migration.

### Purchase limits

Once purchases are allowed, each organization can buy only so much, until it
has a payment history. North Router pays the upstream providers as soon as
inference runs, and a stolen card's dispute arrives weeks later, so the limits
bound what one account can buy and spend before its first dispute could
arrive. A customer cannot raise their own limit by buying quickly: only
purchases old enough to have been disputed count. The design, the options
considered and the open questions are in the [purchase limits
plan](docs/purchase-limits-plan.md).

Each tier gives two limits: the most one checkout may buy, and the most the
organization may buy in the last `NORTHROUTER_PURCHASE_WINDOW_DAYS`. The
default ladder, in credits (placeholders, to be reviewed):

| Tier | Settled purchases at least | Per purchase | In the 30-day window |
| --- | --- | --- | --- |
| 0 | (starting tier) | 20 | 40 |
| 1 | 20 | 80 | 200 |
| 2 | 120 | 200 | 800 |
| 3 | 600 | 800 | 4,000 |

`NORTHROUTER_STRIPE_MAX_PURCHASE_CAD` (default 500) stays a ceiling on any
one checkout, so tier 3 allows 500 per purchase unless it is raised.

- **Settled purchases** are the credits of every purchase credited at least
  `NORTHROUTER_PURCHASE_SETTLE_DAYS` ago, minus what its refunds took back. A
  purchase that was ever disputed never counts, even once the dispute is won
  (`nr_stripe_payments.dispute_opened_at`). A purchase that had a Radar early
  fraud warning never counts either (`early_fraud_warning_at`). Grants and free
  credit never count.
- **An organization with a purchase still disputed** (a dispute open, or lost)
  is held at tier 0. The dispute's own handling (credits removed, organization
  suspended) is unchanged.
- **An organization with a purchase that had an early fraud warning** is held
  at tier 0 for good, even if the purchase is refunded. Only an operator's
  override lifts the hold.
- **The window** counts every purchase in it at the credits it granted (a
  refund frees no room), plus every checkout still open and unexpired, so
  several sessions opened at once cannot each fit the room left and then all
  be paid. The count runs under the same advisory locks as the hourly limits,
  so on PostgreSQL checkouts started at the same time cannot together go over
  the limit. Crediting a purchase does not take those locks. The count reads
  open checkouts before payments, so a purchase credited while the count runs
  is counted twice (as open and as paid) rather than not at all.
- **A person's own open checkouts** are left out of the limit `/me/config`
  shows them, so someone who backed out of a checkout is not blocked by it.
  When they start a checkout that fits only without them, the overlay first
  expires those checkouts on Stripe (`POST /v1/checkout/sessions/{id}/expire`,
  covered by write access to Checkout Sessions). Each one stops counting only
  once Stripe answers that it has expired. One that Stripe does not expire,
  because it was paid in the meantime or Stripe could not be reached, keeps
  counting. If the new checkout is then refused or Stripe fails to create it,
  the expirations Stripe confirmed are still recorded. Another member's open
  checkout is never expired.
- **A checkout paid but not yet credited** (the webhook is failing) counts as
  open only until its recorded expiry, 31 minutes after it started. After that
  it counts nowhere until it is credited, so during a webhook outage an
  organization can pay for more than its window, and reconcile later credits
  all of it. Run reconcile every 15 minutes, as [Reconcile](#reconcile) says,
  to keep this short.
- Nothing stores the tier. It is worked out from `nr_stripe_payments` at each
  checkout, `/me/config` and operator read, so there is no cron.
- Credits already bought can always be spent. The limits only affect buying.

A checkout above the limit is refused with `422` and a short sentence the
dashboard shows as it is, and no call reaches Stripe:

| Refused because | `detail` |
| --- | --- |
| Above the per-purchase maximum | This amount is above your organization's current purchase limit. |
| Above the room left in the window | Your organization can add up to $5 of credits for now. |
| Less than the minimum purchase left | Your organization has reached its purchase limit for now. You can add more credits starting Jan 9, 2027. |

`/me/config` gives the organization's own limit once it is allowed to buy.
`max_purchase` is the smaller of the per-purchase maximum and the room left in
the window, so the dashboard greys out any preset above it, and
`purchase_limit` gives `window_days`, `per_purchase_max`,
`window_max`, `window_used`, `window_remaining` and `room_frees_at`.
`room_frees_at` is set only while less than the minimum purchase can be bought:
it is the first time the minimum purchase can be bought again, if nothing else
is bought before then. It counts purchases leaving the window, open checkouts
expiring, purchases settling into a higher tier and an override expiring. The
refusal sentence and the operator's limit alert give the same date. When the room
left is below the minimum purchase, `purchase_blocked_reason` is
`limit_reached`. Tiers and how to reach the next are never returned.

An operator reads an organization's limits, and why it has them:

```bash
curl "$OTARI/api/v1/nr/billing/orgs/$ORG_ID/purchase-limits" \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN"
```

The answer has `automatic_tier`, `settled_credits`, `held_by_dispute`,
`held_by_fraud_warning`, the `override` if any, `source` (`automatic` or `override`), the limits in force,
the window, the configured ladder as `tiers` (`tier`, `settled`, `per_purchase`, `window` per step —
display only, so operator surfaces can offer valid tiers; a `PUT` re-validates the tier against the
live settings either way), and the last 50 override changes in `history`. Reading creates no
billing row: an organization with no billing row is shown with purchases off,
because checkout refuses it, and otherwise as a new one would be. Setting
or removing an override takes the organization's row lock, so two changes at
once are applied one after the other.

An override replaces the automatic tier, to raise a limit (a known customer on
day one) or lower it (pin a suspicious organization at tier 0). It gives either
a `tier` of the ladder or both amounts, an optional `expires_at`, and a
`reason` kept for audit:

```bash
curl -X PUT "$OTARI/api/v1/nr/billing/orgs/$ORG_ID/purchase-limits" \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"per_purchase_max": "300", "window_max": "5000", "expires_at": "2027-03-01T00:00:00Z", "reason": "Signed contract"}'

curl -X PUT "$OTARI/api/v1/nr/billing/orgs/$ORG_ID/purchase-limits" \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"tier": 0, "reason": "Card shared with a disputed organization"}'

curl -X DELETE "$OTARI/api/v1/nr/billing/orgs/$ORG_ID/purchase-limits" \
  -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason": "Back to automatic"}'
```

A `tier` override follows the ladder as configured, and reads a tier the
ladder no longer has as its top tier. The routes never store a negative tier;
one written to the database directly is read as tier 0. Explicit amounts are whole dollars, with `per_purchase_max`
between the minimum purchase and `NORTHROUTER_STRIPE_MAX_PURCHASE_CAD`, and
`window_max` at least that. An expired override stays visible (`active:
false`) until it is replaced or removed, and the automatic tier applies. An
organization that lost a dispute, or had an early fraud warning, stays at tier
0 until an operator sets an override.

An override set before one of the organization's purchases was disputed (a won
dispute included) or had an early fraud warning no longer raises the limit. It
still lowers it: the limit is the smaller of the override and the automatic
tier. The read shows it with `superseded: true` and `source: automatic`. To
raise the limit again, the operator sets a new override. When an override was
set is read from `nr_purchase_limit_events`, and is in the read as `set_at`. It
is compared with when the overlay recorded the dispute or warning
(`nr_stripe_payments.fraud_recorded_at`, added by migration
`nr_0014_fraud_recorded_at`), not with Stripe's time for it. Stripe's time can be
earlier than an override an operator set while the webhook was still on its way,
and that override is set aside too. Each change is recorded in `nr_purchase_limit_events` with who made
it, and logged. `PUT /orgs/{id}/purchases` stays the on/off switch. Migration
`nr_0012_purchase_limits` adds the override columns, the history table and
`dispute_opened_at`, which it sets for purchases still marked disputed; a
dispute won before it ran cannot be told apart and counts again.

### Fraud alerts

These alerts go to `NORTHROUTER_OPERATOR_ALERT_EMAILS` through the mail outbox.
None of them changes an organization's status: they say what to look at, and
the operator decides. A recorded early fraud warning does lower the purchase
limit, through the rules in [Purchase limits](#purchase-limits). Why they are alerts only is in the [purchase
limits plan](docs/purchase-limits-plan.md#operator-alerts).

| Alert | Sent when | Says |
| --- | --- | --- |
| Radar warned that a purchase may be fraudulent | Stripe sends `radar.early_fraud_warning.created` for a credit purchase. Once per warning. | The organization and its status, the purchase, the fraud type, whether it can still be refunded to avoid a dispute, the purchase's credits still unspent (at most), the other organizations the same card paid for, and the purchase limit now, with any override it set aside. |
| A card tied to fraud paid for another organization | A purchase is credited with a card that paid for another organization's purchase that was disputed or had an early fraud warning. Once per purchase. | The new purchase and its credits still unspent, and the earlier purchases with that card. |
| An organization reached its purchase limit | A credited purchase leaves less than the minimum purchase in the organization's window, counting credited purchases only (an open checkout may never be paid). At most once per organization per window period (`NORTHROUTER_PURCHASE_WINDOW_DAYS` days). Off with `NORTHROUTER_PURCHASE_LIMIT_ALERTS=false`. | The limit and whether it is an override, what was bought in the window, the settled purchases, when more can be bought, and the route to raise it. |

The fraud alerts suggest suspending the organization (`POST
/orgs/{id}/status`), refunding the purchase in the Stripe Dashboard (a refund
before a dispute avoids the dispute fee, and takes the refunded credits back),
or lowering its limit (`PUT /orgs/{id}/purchase-limits`). A dispute's own alert
also lists the other organizations its card paid for, and the purchase limit
now, with any override it set aside. Early fraud warnings
usually arrive days or weeks before a dispute.

Lists of other purchases with the same card show those disputed or with an
early fraud warning first, then the newest, up to 20, and say when more are left
out.

Purchased credits join the organization's general balance, so what is left of
one purchase is not recorded. "Still unspent" is an upper bound: the lesser of
what the purchase added, net of refunds, and the balance.

The card is recognised by Stripe's card fingerprint, which is the same for a
card in every organization. It is read from the payment's charge when the
purchase is credited and stored in `nr_stripe_payments.card_fingerprint`. A
purchase credited before migration `nr_0013_fraud_alerts`, or from a session
read without its charge, has none until a later read of the session, a dispute
or a warning, when it is read from the charge. A card learned on a later read of
the session is checked against fraud elsewhere then. If Stripe
cannot return the charge then, the card stays unknown and the dispute or
warning is still applied. Stripe
Checkout cannot refuse a card before payment without Radar for Fraud Teams, so
a card tied to fraud is reported after it has paid. The migration also adds
`early_fraud_warning_at`, when the first warning arrived.

To try the warning path in a Stripe sandbox, pay with test card
4000 0000 0000 5423: the payment succeeds and then receives an early fraud
warning. A warning the webhook missed is applied by [reconcile](#reconcile).

### Webhook

Register `https://api.northrouter.ca/api/v1/nr/billing/stripe/webhook` in the
Stripe Dashboard, with no Cloudflare Access policy or bot challenge in front of
it, subscribed to:

- `checkout.session.completed`, `checkout.session.async_payment_succeeded`
- `refund.created`, `refund.updated`, `refund.failed`, `charge.refunded`
- `charge.dispute.funds_withdrawn`, `charge.dispute.funds_reinstated`
- `radar.early_fraud_warning.created`

Each event is verified against the signing secret (five-minute tolerance), then
recorded in `nr_stripe_events` and applied in one transaction. A repeat of an
event already applied answers `200` and changes nothing. If applying fails, the
transaction rolls back, the event is recorded `failed`, and the webhook answers
`500` so Stripe retries it. Handlers read the refund, dispute or session back
from Stripe rather than trusting the event body, so events may arrive in any order.

| Event | Effect |
| --- | --- |
| Session completed | Credits the purchase. |
| Refund created or updated | Removes the refund's share of the purchase's credits: refund over amount paid, tax included, times credits bought, capped at what is left. The balance may go negative. |
| Refund failed or cancelled | Restores what that refund removed. |
| Dispute funds withdrawn | Removes the disputed share and suspends the organization. An organization an operator already suspended keeps the operator's suspension. |
| Dispute funds reinstated | Restores those credits. Lifts the suspension only when a dispute imposed it and none of the organization's other purchases is still disputed. An operator's suspension stays. A lost dispute keeps its purchase disputed, so after one an operator reactivates the organization. |
| Radar early fraud warning created | Records the warning on its purchase, which holds the organization at tier 0 of the [purchase limits](#purchase-limits), and [alerts the operator](#fraud-alerts). The organization's status and credits are not changed. |

Customers see these as "Credit purchase (Stripe)", "Refund (Stripe)" and so on
in `/me/ledger`. A purchase's row carries its `purchase_id` (the Checkout
Session), and `/me/purchases/{id}/receipt` and `/me/purchases/{id}/invoice`
redirect the browser to Stripe's current receipt and invoice for it, read from
Stripe when the link is followed. Stripe's links are never stored. A purchase
made while invoices were off has none, and its invoice link answers `404`. A free-credit
grant's row carries `expires_at`, when its lot expires. Refunds are made by an
operator in the Stripe Dashboard; there is no refund route.

### Rotating the webhook secret

Roll the secret in the Stripe Dashboard, set the new one as
`NORTHROUTER_STRIPE_WEBHOOK_SECRET` and the old one as `..._PREVIOUS`, restart,
then remove `..._PREVIOUS` once Stripe has stopped signing with the old secret.

### Reconcile

Run `POST /stripe/reconcile` from cron every 15 minutes, next to the hold sweep:

```bash
curl -fsS -X POST -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  -H "Content-Type: application/json" -d '{}' \
  https://api.northrouter.ca/api/v1/nr/billing/stripe/reconcile
```

It reads the last three days of completed sessions, refunds, disputes and Radar
early fraud warnings from Stripe (`{"since": "..."}` reaches back up to 90 days),
credits any purchase and applies any refund, dispute or early fraud warning the
webhook missed, and reports `drift`: a paid purchase that was not
credited, or credits removed that do not match the amount refunded. Drift is also
logged as an error. `more` is true when the window held more than one pass reads.
A dispute that opened and was won while both its webhooks were missed moves no
credits and changes no status, but reconcile still records it on the purchase
(`dispute_opened_at`), so the purchase never counts towards a higher purchase
limit.

Each drift item, and each object reconcile could not apply, also owes an
[operator alert](#billing-mail), once per item (a failure once a day). A run
that finds drift still answers `200`; the alert is how you hear of it, so set
`NORTHROUTER_OPERATOR_ALERT_EMAILS`.

When a paid purchase was not credited, fix the cause the alert names, then run
reconcile (or wait for the cron). Reconcile credits the purchase under its own
grant key and records the payment, so a later refund or dispute takes the
credits back. Do not grant the credits with `POST /orgs/{organization_id}/grants`:
that grant has a different key, so reconcile would credit the purchase a second
time, and a refund would not take the manual grant back. A purchase that cannot
be credited is refunded in the Stripe Dashboard.

Not built yet: a route that credits one Checkout Session by ID. Until it exists,
a session older than reconcile's 90-day reach can only be refunded.

### The Stripe key

Use a restricted key with write access to Checkout Sessions and Customers, read
access to Refunds, Disputes, Charges, PaymentIntents, Invoices and Radar early
fraud warnings, and FX Quotes for exchange rates. Without the early fraud
warning read, every `radar.early_fraud_warning.created` webhook answers `500`
and is retried until Stripe gives up, and reconcile cannot read warnings (it
reports that as a failure and reconciles the rest). Check the key has it before
subscribing the webhook to that event. Stripe calls go over httpx with the version pinned; the
overlay does not need the Stripe SDK.

## Billing mail

The overlay mails customers and the operator through core's mail service
(`MAIL_*`, the same transport as sign-in mail). A cause writes one row to
`nr_notifications`, keyed so it lands once however often the cause runs; nothing
on a request path waits for a mail server. `POST /notifications/sweep` sends
what is pending. Run it from cron every minute:

```bash
curl -fsS -X POST -H "Authorization: Bearer $NORTHROUTER_BILLING_SERVICE_TOKEN" \
  https://api.northrouter.ca/api/v1/nr/billing/notifications/sweep
```

It sends up to 50 mails, committing each, and returns
`{"sent", "skipped", "failed", "retrying", "more"}`; `more` is true when untried
mail that is due remains. When every send of a mail fails, it is tried again
after one minute, then after a delay that doubles each time (2, 4, 8, 16, 32
minutes) up to one hour, and then hourly. A mail still undelivered 72 hours after
it was written is tried once more at that point and then marked `failed`, with
the last error in `nr_notifications.last_error`. So a mail outage of up to 72
hours loses no billing mail, and once mail is back, pending mail goes out within
an hour. A mail that reached any recipient is not sent again. Balance mail is
checked again when it is finally sent: a low-balance or credits-exhausted mail is
skipped if the organization topped up in the meantime.

| Mail | Cause | Goes to |
| --- | --- | --- |
| Credits added | A Stripe purchase credited | Owners and admins |
| Low balance | A charge takes the balance to or below the organization's threshold | Owners and admins |
| Credits exhausted | A charge takes the balance below `NORTHROUTER_MIN_AVAILABLE`, where calls are refused | Owners and admins |
| Operator alert | A paid purchase not credited, a dispute withdrawing funds, a Radar early fraud warning, a card tied to fraud paying for another organization, a purchase filling an organization's window, reconcile drift or a failure to apply, an exchange-rate refresh that fell back to the Bank of Canada, an exchange rate stale or missing and no source refreshing it | `NORTHROUTER_OPERATOR_ALERT_EMAILS` |

Customer mail goes to the organization's active owners and admins with a
verified address, read when the mail is sent, less anyone who turned that kind
off in Account settings (`PUT /me/notifications`). Members get none. Each
crossing mails once: the balance must rise back above the line before the next
crossing mails again, and a charge that crosses both lines sends only the
exhausted mail. That includes a charge whose model and tools are priced in
different currencies, which posts two ledger rows. A low-balance or exhausted
mail whose organization topped up before the sweep ran is skipped. One for a
suspended organization is skipped too, and the next fall in balance after the
organization is reactivated sends it. Without mail configured, rows are marked
`skipped` rather than kept, so turning mail on later does not send a backlog.

The threshold is per organization: owners and admins set it in Account settings,
and `NORTHROUTER_LOW_BALANCE_DEFAULT` applies until they do. `GET /me/account`
reports it as `low_balance_threshold` for the dashboard's low-balance banner.
