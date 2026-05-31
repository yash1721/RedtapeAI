# Settlement Feasibility & Fee Engine

This project evaluates whether a settlement offer can be paid from a client's
single escrow account without the running balance ever going negative. It also
computes the minimum extra funding needed when the offer is not feasible.

## Run

```bash
python run.py cases/case1_feasible_even
pytest
```

## Overall Approach

The public API is:

```python
evaluate_offer(client, offer, rules) -> Result
```

`Result.to_dict()` preserves the scaffolded serialization shape. The engine is
split into small domain functions:

- money rounding with explicit `Decimal(..., ROUND_HALF_UP)`
- future ledger filtering after `client.as_of_date` through the horizon
- monthly cadence generation through the horizon
- creditor floor and payment-sequence validation
- even, balloon, and staircase payment candidate generation
- front-loaded program-fee allocation
- chronological ledger simulation with same-day credits before debits
- binary search for lump-sum and monthly-increment funding

Money is always represented as integer cents. Dates are `datetime.date`.

## Domain Model

- `Client.current_balance_cents` is the SDA balance as of `as_of_date`.
- Ledger entries on or before `as_of_date` are ignored during simulation because
  they are already included in the current balance.
- Ledger entries after `as_of_date` and on or before `last_draft_date` are
  simulated chronologically.
- Future ledger debits are fixed obligations and are never modified.
- Future ledger credits are treated as drafts for monthly-increment funding.

## Feasibility Simulation

For each candidate creditor-payment sequence, the engine builds dated creditor
payments and bank fees. It then allocates program fee only on cadence dates from
the first creditor payment date through the horizon.

Simulation applies all credits on a date before any debits on that date. A
balance of exactly zero is valid. Any scheduled creditor payment, bank fee, or
program fee after `last_draft_date` is rejected by construction because candidate
cadence dates stop at the horizon.

Schedule rows are emitted only for dates carrying a generated creditor payment
or program fee. Ledger-only dates still affect the running balance.

## Payment Shapes

### Even

When `even_pays` is true, the offer total is split as evenly as possible across
`k` payments. If the total is not divisible by `k`, the extra cents are placed on
the latest payments so the sequence remains non-decreasing.

### Balloon

When ballooning is allowed and even pays is false, early payments are set to the
lowest valid non-decreasing amounts under base floors, token-pay limits, and
tiers. The final payment absorbs the remaining offer total. The final sequence
is still strictly validated for exact sum, floors, token pays, and
non-decreasing order.

### Staircase

When neither even nor balloon applies, the engine enumerates contiguous
staircase segmentations up to `max_segments`. Segment levels are set to the
minimum valid level for the positions in that segment, then remaining cents are
placed as late as possible while preserving non-decreasing segment levels. The
candidate is accepted only if it sums exactly to the offer total and uses at most
`max_segments` distinct payment levels.

Token pays and tiers feed into the minimum floor sequence before shape-specific
allocation. That means tiers can force a later segment up, and token-pay limits
can force payments after the allowed token count to exceed the base minimum.

## Program Fee Objective

The objective is to collect program fee as early as possible. For a fixed
creditor sequence, the allocator walks cadence dates in order and collects the
maximum fee available while reserving enough balance for all known future fixed
debits. This prevents front-loading from starving later committed ledger debits,
creditor payments, or bank fees.

When multiple complete schedules are valid, the engine uses deterministic
tie-breakers:

1. Prefer the schedule with lexicographically larger cumulative program fee by
   schedule row.
2. If tied, prefer fewer creditor payments.
3. If still tied, prefer lower earlier creditor payments.

## Additional Funds

If no schedule is feasible, the engine computes two independent funding options.

- Lump sum: add one credit on the earliest post-`as_of_date` date, then
  binary-search the minimum amount that makes the same feasibility engine
  succeed.
- Monthly increment: add the same amount to every future draft credit after
  `as_of_date` through the horizon, then binary-search the minimum increment
  that makes the same feasibility engine succeed.

Guardrails are reported on the resulting minima:

- lump sum fails if `L > round_half_up(0.65 * offer_total)`
- monthly increment fails if `X > max(10000, round_half_up(0.40 * draft_amount))`

## Assumptions

- The offer dataclass keeps the scaffolded `current_balance_cents` attribute as
  the creditor balance, but the JSON loader accepts both the assignment field
  `creditor_balance_cents` and the original scaffold field
  `current_balance_cents`.
- Future ledger credits on or before the horizon are considered the affected
  drafts for monthly increments.
- The lump-sum date is the day after `as_of_date`, clamped to the horizon,
  because earlier money is weakly more useful and that date is the first day not
  already included in the current SDA balance.
- Program fee can be collected on fee-only cadence dates after creditor payments
  end, with no bank fee.
- If there is no legal payment cadence before the horizon, the additional-funds
  options report that no cash amount can fix the scheduling constraint.

## Known Limitations

The staircase search is intentionally simple and deterministic. It enumerates
contiguous segment layouts rather than solving a general integer optimization
problem. This is appropriate for the take-home scale and keeps the rules easy to
review, but very large `max_terms` values would call for a more explicit dynamic
programming optimizer.
