# Purchase limits by account history

Status: phases 1 to 3 are built. This is the plan as it was reviewed. The
overlay's README describes what was built: [Purchase
limits](../README.md#purchase-limits) and [Fraud
alerts](../README.md#fraud-alerts). File paths are in
`overlays/northrouter_billing/` unless they say otherwise.

Where the build differs from the plan:

- **Purchases opened across the board.** The opt-in `purchases_allowed`
  default (the plan's Q&A kept purchases off until an operator allowed
  them) was flipped on by `nr_0016_open_purchases`: every organization
  starts on tier 0 and can self-fund; the per-organization switch remains
  for stopping one.
- **Whole credits.** Credits are sold in whole units, so the Stripe receipt
  shows how many were bought. Presets, the purchase bounds, the tier amounts
  and override amounts are whole dollars.
- **`NORTHROUTER_STRIPE_MAX_PURCHASE_CAD`** stays as a ceiling above every
  tier (open question 4).
- **"Request a higher limit"** is not built: there is no
  `POST /me/purchase-limit-requests` and no "limit increase requested" alert.
- **The limit-reached alert** is built, on by default, and turned off with
  `NORTHROUTER_PURCHASE_LIMIT_ALERTS=false`.
- **The Dashboard's sentences** are "New organizations start with a lower
  purchase limit. Larger amounts unlock as your account builds history." and,
  when the limit is reached, "You can add more credits starting Jan 9, 2027."
- **Early fraud warnings** lower the limit, which the plan did not have them
  do. A purchase with a warning never counts towards a higher tier, and an
  organization with one is held at tier 0 until an operator sets an override.
  The warning still changes no status and refunds nothing.
- **Overrides and fraud.** An override set before a purchase was disputed (a
  won dispute included) or had an early fraud warning only lowers the limit
  from then on. The operator sets a new override to raise it again.
- **A person's own open checkouts** are left out of the limit they are shown.
  A checkout that needs their room expires them on Stripe first.
- **`room_frees_at`** is the first time the minimum purchase can be bought
  again, counting purchases settling into a higher tier, not when the oldest
  purchase leaves the window.
- **Default presets** are $10, $20 and $50, as suggested under
  "Configuration" below.
- **When an override was set is compared with when the overlay recorded the
  dispute or warning** (`nr_stripe_payments.fraud_recorded_at`, migration
  `nr_0014_fraud_recorded_at`), not with Stripe's time for it, so an override
  set while the webhook was on its way is set aside too.
- **Reconcile** also applies early fraud warnings the webhook missed, and
  records a dispute that was opened and won while both its webhooks were
  missed, so that purchase still never counts towards a higher tier.
- **The limit-reached alert** counts credited purchases only, not open
  checkouts.
- **A known gap:** a checkout paid but not yet credited, during a webhook
  outage, counts in the window only until its recorded expiry (31 minutes).
  After that it counts nowhere until reconcile credits it.

## Problem

Once an operator allows purchases for an organization, there is no limit on
how much it can buy in total. The only limits today are:

- A per-checkout amount between C$5 and C$500, the same for every
  organization (`NORTHROUTER_STRIPE_MIN_PURCHASE_CAD` and
  `NORTHROUTER_STRIPE_MAX_PURCHASE_CAD`, checked in `parse_purchase_amount` in
  `purchases.py`).
- Hourly checkout counts: 10 per person and 30 per organization
  (`CHECKOUTS_PER_USER_PER_HOUR` and `CHECKOUTS_PER_ORG_PER_HOUR` in
  `purchases.py`).

That allows one organization to buy C$500 × 30 = C$15,000 an hour, with no
daily or monthly cap.

The main risk is a purchase with a stolen card. The buyer spends the credits on
inference right away. North Router pays the upstream providers for that
inference. The cardholder's dispute arrives one to eight weeks later. When it
does, the credits are already spent and North Router also pays the dispute
fee. The loss from one such account is whatever it could buy and spend before
the first dispute arrived.

Other risks:

- One person creates many organizations, to use the limit of each one.
- Card testing: many small payments to check stolen cards. The C$5 minimum, the
  hourly checkout counts and Stripe Radar already cover most of this.
- A real customer disputes a charge ("friendly fraud"). This is rarer and
  usually for smaller amounts.

## Goal

Limit the money at risk for each organization until it has a payment history.
Raise the limit automatically as purchases settle without disputes. Let
operators set any organization's limit by hand.

A customer must not be able to raise their own limit just by spending quickly.
Only purchases that are old enough to have been disputed count towards a
higher limit.

## Decisions so far

| Question | Decision |
| --- | --- |
| Do new organizations get tier 0 automatically? | **No, not yet.** Purchases stay off until an operator allows them (`purchases_allowed`, as today). Tiers apply on top of that. Automatic tier 0 for every verified organization comes later, after testing. |
| Tier amounts | **Open.** The amounts below are placeholders, to be reviewed and tested. |
| Settling period | **14 days proposed, open for feedback.** |
| What customers see | **Only their current limit** and how much of it is left. The rules for reaching a higher limit are not shown. |
| Radar early fraud warnings | **Alert operators only.** No automatic suspension or refund. |

## Options considered

| | Approach | Fraud protection | Customer experience | Effort |
| --- | --- | --- | --- | --- |
| A | A per-purchase maximum for each tier, nothing else. | Weak. A customer can start several checkouts in a row. | Good. | Small. |
| **B (proposed)** | Tiers with a per-purchase maximum and a total over a rolling window. Automatic promotion based on settled purchases. Operator overrides. | Strong. Limits the money at risk per organization. | Good for small customers. Large customers need an operator override or have to wait. | Medium. |
| C | B, plus a daily cap on how fast new organizations can spend purchased credits. | Strongest. Early fraud warnings would usually arrive before the credits are spent. | Worse. | Large. It changes the funds gate that every inference call goes through. |
| D | Fully manual: an operator raises every limit. | Strong. | Poor, and does not scale. | Small. |

This plan proposes B. C can be added later if fraud gets through B.

## Design

### Tiers

Placeholder amounts in CAD, to be reviewed:

| Tier | Reached when settled purchases are at least | Per purchase | Total in the window |
| --- | --- | --- | --- |
| 0 | (starting tier) | $20 | $40 |
| 1 | $20 | $80 | $200 |
| 2 | $120 | $200 | $800 |
| 3 | $600 | $800 | $4,000 |

The ladder starts at a $20 maximum per purchase for a new organization. The
other amounts are scaled from it, keeping the same ratios between tiers.

An operator override can set any amounts (see below).

Amounts are in credits (before the service fee and tax), the same unit as the
`credits` on `nr_stripe_checkouts`.

### Settled purchases (used for promotion)

The credits of every purchase credited at least *S* days ago (proposed:
*S* = 14), minus the credits its refunds removed (`credits_granted` −
`credits_reversed` on `nr_stripe_payments`). A disputed purchase never counts,
even after the dispute is won. Operator grants and free credits never count.

The age is taken from `nr_stripe_payments.created_at`, which is when the
purchase was credited. That is usually a few seconds after payment.

### The window total (used to limit purchases)

A checkout is refused if either of these is true:

- The amount is above the organization's per-purchase maximum.
- The amount, plus the credits of the organization's purchases in the last *W*
  days (proposed: *W* = 30), plus the credits of its checkout sessions that are
  still open, is above the organization's window total.

Rules for the count:

- Purchases count at their full `credits_granted`. A refund does not free up
  room in the window.
- Open sessions are rows in `nr_stripe_checkouts` with no `fulfilled_at` and
  an `expires_at` in the future. Without this, someone could open several
  sessions that each fit in the remaining room and then pay all of them.
- The count runs after `lock_checkouts`, like the hourly limits, so it is
  exact on PostgreSQL. On SQLite it is approximate, as the hourly limits are
  today.
- *W* must be at least *S*. Then the window total of tier 0 is the most a new
  organization can buy before any of its purchases settle.

### Working out the tier

The tier is worked out each time it is needed: when a checkout starts, for
`/me/config`, and for the operator read. It is read from
`nr_stripe_payments`, filtered by organization. Nothing stores the current
tier, so there is no stored value to fall out of date, and no cron.

An organization is held at tier 0, and is not promoted, while any of its
purchases is disputed (`nr_stripe_payments.disputed`). It stays there after a
lost dispute, until an operator sets an override. Today a dispute already
removes the credits and suspends the organization (`apply_dispute` in
`purchases.py`). That does not change.

### Configuration

- **The tier ladder:** a default in code. `NORTHROUTER_PURCHASE_TIERS` can
  replace it with JSON, checked at startup in `settings.py`, like the other
  billing settings. Changing it needs a restart.
- **`NORTHROUTER_PURCHASE_SETTLE_DAYS`** (*S*, default 14) and
  **`NORTHROUTER_PURCHASE_WINDOW_DAYS`** (*W*, default 30), with a startup
  check that *W* ≥ *S*.
- **Startup checks:** every per-purchase maximum is at or below
  `NORTHROUTER_MAX_GRANT`, as `NORTHROUTER_STRIPE_MAX_PURCHASE_CAD` must be
  today. Tiers rise in both amounts. The ladder replaces
  `NORTHROUTER_STRIPE_MAX_PURCHASE_CAD` as the per-purchase maximum. To be
  decided in review: keep that variable as an overall ceiling, or remove it.
- `NORTHROUTER_STRIPE_MIN_PURCHASE_CAD` and the presets stay as they are.
  The presets are the same for every organization, and the ones an
  organization is not eligible for are greyed out (see "One-click amounts"
  below). With the default presets ($10, $25 and $100), a tier 0 organization
  sees $25 and $100 greyed out. Production may still set
  `NORTHROUTER_STRIPE_PRESETS_CAD` to amounts that suit the tiers, for example
  $10, $20 and $50, so a new organization has more than one amount to choose.

### Operator overrides

All these routes use the service token or master key, like
`PUT /orgs/{id}/purchases`:

- `GET /orgs/{id}/purchase-limits`: the automatic tier and why the
  organization has it (settled credits, any disputes), the override if there
  is one, the limits in force, the window used and left, and the history of
  overrides.
- `PUT /orgs/{id}/purchase-limits`: set an override. The body gives either a
  `tier` or explicit `per_purchase_max` and `window_max`, an optional
  `expires_at`, and a required `reason`. The override replaces the automatic
  tier until it expires or is removed, so an operator can raise a limit (for
  example, a known customer on day one) or lower it (pin at tier 0).
- `DELETE /orgs/{id}/purchase-limits`: remove the override and go back to the
  automatic tier. Needs a `reason`.
- `PUT /orgs/{id}/purchases` stays the on/off switch, unchanged.

Storage, in migration `nr_0012_purchase_limits`:

- `nr_orgs` gets nullable columns for the active override: tier or amounts,
  and expiry.
- A new table `nr_purchase_limit_events` records every override set or
  removed: values, reason, principal and time. It follows `nr_status_events`.

Curl examples go in `overlays/README.md`. There is no operator UI.

### What customers see

`/me/config`:

- `max_purchase` becomes specific to the organization: the smaller of the
  per-purchase maximum and the room left in the window. The Dashboard's
  `AddCreditsDialog.razor` already reads it.
- A new `purchase_limit` object gives `window_days`, `window_max`,
  `window_used`, `window_remaining` and `room_frees_at`. `room_frees_at` is the
  date the oldest purchase in the window leaves it.
- A new `purchase_blocked_reason` value, `limit_reached`, applies when the
  room left is below the minimum purchase.
- Tier names and promotion rules are not returned.

Dashboard:

- One-click amounts the organization is not eligible for are greyed out.
  The rules are in "One-click amounts" below.
- One sentence states the limit. For example: "Your organization can add up
  to $40 every 30 days. You can add $20 more now, and more from 12 January."
  The general line "Limits rise as your account builds history" may be added.
  No amounts or dates for promotion are shown.
- A "Request a higher limit" action calls a new `POST
  /me/purchase-limit-requests` (owners and admins, rate-limited). It sends an
  operator alert through the existing outbox, with the organization, the
  person, the current limits and an optional note.
- Credits already bought can always be spent. These limits only affect buying.

#### One-click amounts

The dialog shows the same presets to every organization. Each one is either
available or greyed out:

- A preset is available when it is at or below `max_purchase` from
  `/me/config`. That is the smaller of the per-purchase maximum and the room
  left in the window, so a preset is greyed out for either reason.
- A greyed-out preset stays visible, in its usual place, so the customer can
  see the amount exists. It has the `disabled` attribute and a muted style,
  and it cannot be selected. Its accessible label says it is not available,
  for example "$100, not available for your organization yet".
- When any preset is greyed out, the limit sentence is shown under the
  buttons, with the "Request a higher limit" action next to it. The sentence
  does not say what it takes to make the amount available.
- Today the dialog selects the middle preset when it opens
  (`OnInitialized` in `AddCreditsDialog.razor`), which is $25 by default. It
  must select an available preset instead: the middle preset if it is
  available, otherwise the largest available one. If no preset is available,
  it opens on "Other".
- "Other" stays available while `max_purchase` is at or above the minimum
  purchase. Its field accepts amounts up to `max_purchase`, and its error
  message gives that amount, as it does today.
- When the room left is below the minimum purchase
  (`purchase_blocked_reason` is `limit_reached`), every preset and "Other" is
  greyed out, and the dialog shows the limit sentence with the date room
  frees up.
- The Dashboard works out availability by comparing each preset with
  `max_purchase`, which `/me/config` already returns. No new field is needed.
- Greying out only changes what the dialog shows. The checkout route still
  checks every amount against the limits, so an old dialog or a direct API
  call gets the `422` described below.

The checkout route refuses a purchase over the limit with `422` and a sentence
like the one above. The dialog already shows Otari's sentence as it is.

### Operator alerts

These all use the existing alert outbox (`notifications.py`) and
`NORTHROUTER_OPERATOR_ALERT_EMAILS`. None of them changes an organization's
status or limits.

- **Radar early fraud warning** (`radar.early_fraud_warning.created`). This
  is a new webhook event, and it is added to the README's event list. The
  alert gives the organization, the purchase, the fraud type, how many of the
  purchase's credits are still unspent, and what to consider: suspend, refund
  in the Stripe Dashboard, or lower the limit. These warnings usually arrive
  days or weeks before the dispute.
- **Card used by another organization.** When a purchase is credited, the
  overlay stores its card fingerprint (new column on `nr_stripe_payments`,
  read from the payment's charge). It alerts when that card has paid for
  another organization that has a dispute or an early fraud warning. Stripe
  Checkout cannot refuse the card before payment without Radar for Fraud
  Teams, so this is an alert after the fact. It is the main way to notice one
  person using many organizations.
- **Limit increase requested**, from the Dashboard action above.
- **Window limit reached** (optional). Sent once per organization per window.
  During testing, it shows operators which customers to raise by hand.

## Phases

Each phase is a draft PR, tested locally on SQLite and PostgreSQL 17.

1. **Limits in otari.** Settings and startup checks, working out the tier, the
   checkout check (including open sessions), `/me/config` changes, the
   operator routes, the migration and README. Tests include two checkouts at
   once on PostgreSQL, and an override that expires.
2. **Dashboard.** The limit sentence, greyed-out presets, the `limit_reached`
   reason, and the request action with its route.
3. **Fraud alerts.** Early fraud warnings, card fingerprints and the
   cross-organization alert, and optionally the limit-reached alert.
4. **Later, after testing:** automatic tier 0 for every verified organization
   (a setting that changes the default of `purchases_allowed`), and an email
   to the customer when their limit rises.

## Open questions for review

1. **Tier amounts.** Are the placeholders close? They depend on inference
   margins and on how much a typical customer buys in a month.
2. **Settling period *S*.** 14 days is proposed. A shorter period lets
   customers climb faster but gives disputes less time to arrive. Most
   card-fraud disputes arrive within a few weeks, but a cardholder can dispute
   for up to 120 days.
3. **Window length *W*.** 30 days is proposed. It must be at least *S*.
4. **`NORTHROUTER_STRIPE_MAX_PURCHASE_CAD`.** Keep it as an overall ceiling
   above the tiers, or remove it?
5. **After a lost dispute.** Proposed: the organization stays at tier 0 until
   an operator sets an override. Is that right, or should an operator
   reactivating the organization also reset its limit?
6. **Usage as a signal.** Should promotion also require the organization to
   have spent some of its credits, not only bought them? This would make it
   harder to buy, wait and then move up a tier, at the cost of one more query.
