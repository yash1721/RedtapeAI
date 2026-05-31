"""Settlement feasibility and fee scheduling engine."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import combinations
from typing import Callable

from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
    round_half_up_to_cents,
)


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:

            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


def future_ledger_after_as_of(client: Client) -> list[LedgerEntry]:
    return sorted(
        (entry for entry in client.ledger if client.as_of_date < entry.date <= client.last_draft_date),
        key=lambda e: e.date,
    )


def first_payment_date(client: Client, offer: Offer) -> date:
    return offer.first_payment_date or default_first_payment_date(client)


def cadence_dates(start: date, horizon: date) -> list[date]:
    dates: list[date] = []
    count = 1
    while True:
        next_date = monthly_payment_dates(start, count)[-1]
        if next_date > horizon:
            return dates
        dates.append(next_date)
        count += 1


def payment_floor_for_position(position: int, rules: CreditorRules) -> int:
    floor = rules.min_payment_cents
    for from_position, min_cents in sorted(rules.min_payment_tiers):
        if position >= from_position:
            floor = max(floor, min_cents)
    return floor


def _minimum_creditor_prefix(k: int, rules: CreditorRules) -> list[int]:
    payments: list[int] = []
    token_count = 0
    previous = 0
    for position in range(1, k + 1):
        amount = max(previous, payment_floor_for_position(position, rules))
        if amount == rules.min_payment_cents and token_count >= rules.max_token_pays:
            amount += 1
        if amount == rules.min_payment_cents:
            token_count += 1
        payments.append(amount)
        previous = amount
    return payments


def validate_creditor_payment_sequence(
    payments: list[int],
    rules: CreditorRules,
    offer_total: int,
    shape: str,
) -> bool:
    if not payments or sum(payments) != offer_total:
        return False
    if any(payment <= 0 for payment in payments):
        return False
    if any(left > right for left, right in zip(payments, payments[1:])):
        return False
    if any(payment < payment_floor_for_position(i, rules) for i, payment in enumerate(payments, start=1)):
        return False
    if sum(1 for payment in payments if payment == rules.min_payment_cents) > rules.max_token_pays:
        return False
    if shape == "staircase" and len(set(payments)) > rules.max_segments:
        return False
    return True


def generate_even_payments(offer_total: int, k: int) -> list[int]:
    quotient, remainder = divmod(offer_total, k)
    return [quotient] * (k - remainder) + [quotient + 1] * remainder


def generate_balloon_payments(offer_total: int, k: int, rules: CreditorRules) -> list[int]:
    if k == 1:
        return [offer_total]
    early = _minimum_creditor_prefix(k - 1, rules)
    return early + [offer_total - sum(early)]


def _segmentations(k: int, max_segments: int) -> list[list[tuple[int, int]]]:
    segmentations: list[list[tuple[int, int]]] = []
    for segments in range(1, min(k, max_segments) + 1):
        for cuts in combinations(range(1, k), segments - 1):
            starts = (0, *cuts)
            ends = (*cuts, k)
            segmentations.append([(start, end) for start, end in zip(starts, ends)])
    return segmentations


def _payments_from_segments(
    segments: list[tuple[int, int]],
    floors: list[int],
    offer_total: int,
) -> list[int] | None:
    levels: list[int] = []
    previous = 0
    for start, end in segments:
        level = max(previous, max(floors[start:end]))
        levels.append(level)
        previous = level

    minimum_total = sum((end - start) * level for (start, end), level in zip(segments, levels))
    remaining = offer_total - minimum_total
    if remaining < 0:
        return None

    for index in range(len(segments) - 1, -1, -1):
        start, end = segments[index]
        width = end - start
        if remaining % width != 0:
            continue
        candidate_levels = levels[:]
        candidate_levels[index] += remaining // width
        if any(left > right for left, right in zip(candidate_levels, candidate_levels[1:])):
            continue
        payments: list[int] = []
        for segment_index, (start, end) in enumerate(segments):
            payments.extend([candidate_levels[segment_index]] * (end - start))
        return payments
    return None


def generate_staircase_payments(offer_total: int, k: int, rules: CreditorRules) -> list[list[int]]:
    floors = _minimum_creditor_prefix(k, rules)
    candidates: dict[tuple[int, ...], list[int]] = {}
    for segments in _segmentations(k, rules.max_segments):
        payments = _payments_from_segments(segments, floors, offer_total)
        if payments is not None:
            candidates[tuple(payments)] = payments

    minimal = floors[:]
    if offer_total >= sum(minimal):
        minimal[-1] += offer_total - sum(minimal)
        candidates[tuple(minimal)] = minimal
    return sorted(candidates.values(), key=lambda p: p)


def generate_creditor_payment_candidates(offer_total: int, k: int, rules: CreditorRules) -> tuple[str, list[list[int]]]:
    if rules.even_pays:
        return "even", [generate_even_payments(offer_total, k)]
    if rules.is_ballooning_allowed:
        return "balloon", [generate_balloon_payments(offer_total, k, rules)]
    return "staircase", generate_staircase_payments(offer_total, k, rules)


def _ledger_totals_by_date(entries: list[LedgerEntry]) -> tuple[dict[date, int], dict[date, int]]:
    credits: dict[date, int] = defaultdict(int)
    debits: dict[date, int] = defaultdict(int)
    for entry in entries:
        if entry.type == "credit":
            credits[entry.date] += entry.amount_cents
        else:
            debits[entry.date] += entry.amount_cents
    return credits, debits


def simulate_schedule(
    client: Client,
    creditor_by_date: dict[date, int],
    bank_fee_by_date: dict[date, int],
    program_fee_by_date: dict[date, int],
    schedule_dates: set[date],
) -> list[ScheduleRow] | None:
    credits, ledger_debits = _ledger_totals_by_date(future_ledger_after_as_of(client))
    all_dates = sorted(set(credits) | set(ledger_debits) | schedule_dates)
    running_balance_cents = client.current_balance_cents
    rows: list[ScheduleRow] = []
    for current_date in all_dates:
        running_balance_cents += credits.get(current_date, 0)
        running_balance_cents -= (
            ledger_debits.get(current_date, 0)
            + creditor_by_date.get(current_date, 0)
            + bank_fee_by_date.get(current_date, 0)
            + program_fee_by_date.get(current_date, 0)
        )
        if running_balance_cents < 0:
            return None
        if current_date in schedule_dates:
            rows.append(
                ScheduleRow(
                    date=current_date,
                    creditor_payment_cents=creditor_by_date.get(current_date, 0),
                    program_fee_cents=program_fee_by_date.get(current_date, 0),
                    bank_fee_cents=bank_fee_by_date.get(current_date, 0),
                    balance_cents=running_balance_cents,
                )
            )
    return rows


def _required_reserve_after_date(
    client: Client,
    current_date: date,
    creditor_by_date: dict[date, int],
    bank_fee_by_date: dict[date, int],
) -> int:
    credits, ledger_debits = _ledger_totals_by_date(future_ledger_after_as_of(client))
    future_dates = sorted(
        date_
        for date_ in set(credits) | set(ledger_debits) | set(creditor_by_date) | set(bank_fee_by_date)
        if date_ > current_date
    )
    running_net = 0
    lowest_net = 0
    for future_date in future_dates:
        running_net += credits.get(future_date, 0)
        running_net -= (
            ledger_debits.get(future_date, 0)
            + creditor_by_date.get(future_date, 0)
            + bank_fee_by_date.get(future_date, 0)
        )
        lowest_net = min(lowest_net, running_net)
    return -lowest_net


def front_load_program_fee(
    client: Client,
    payment_dates: list[date],
    creditor_payments: list[int],
    total_program_fee_cents: int,
    rules: CreditorRules,
    all_cadence_dates: list[date],
) -> list[ScheduleRow] | None:
    creditor_by_date = dict(zip(payment_dates, creditor_payments))
    bank_fee_by_date = {payment_date: rules.bank_fee_cents for payment_date in payment_dates}
    program_fee_by_date: dict[date, int] = {}
    remaining_program_fee_cents = total_program_fee_cents

    credits, ledger_debits = _ledger_totals_by_date(future_ledger_after_as_of(client))
    all_dates = sorted(
        set(credits)
        | set(ledger_debits)
        | set(creditor_by_date)
        | set(bank_fee_by_date)
        | set(all_cadence_dates)
    )
    running_balance_cents = client.current_balance_cents
    for current_date in all_dates:
        running_balance_cents += credits.get(current_date, 0)
        running_balance_cents -= (
            ledger_debits.get(current_date, 0)
            + creditor_by_date.get(current_date, 0)
            + bank_fee_by_date.get(current_date, 0)
        )
        if running_balance_cents < 0:
            return None
        if current_date in all_cadence_dates and remaining_program_fee_cents > 0:
            reserve = _required_reserve_after_date(client, current_date, creditor_by_date, bank_fee_by_date)
            available_for_fee = max(0, running_balance_cents - reserve)
            collected = min(remaining_program_fee_cents, available_for_fee)
            if collected:
                program_fee_by_date[current_date] = collected
                running_balance_cents -= collected
                remaining_program_fee_cents -= collected

    if remaining_program_fee_cents:
        return None

    schedule_dates = set(payment_dates) | {d for d, amount in program_fee_by_date.items() if amount > 0}
    return simulate_schedule(client, creditor_by_date, bank_fee_by_date, program_fee_by_date, schedule_dates)


def _schedule_score(rows: list[ScheduleRow], creditor_payments: list[int], all_cadence_dates: list[date]) -> tuple:
    fee_by_date = {row.date: row.program_fee_cents for row in rows}
    cumulative_fee: list[int] = []
    running_fee = 0
    for cadence_date in all_cadence_dates:
        running_fee += fee_by_date.get(cadence_date, 0)
        cumulative_fee.append(running_fee)
    return (tuple(cumulative_fee), -len(creditor_payments), tuple(-p for p in creditor_payments))


def find_feasible_schedule(client: Client, offer: Offer, rules: CreditorRules) -> Result | None:
    offer_total = offer_total_cents(offer)
    total_program_fee_cents = program_fee_cents(offer, rules)
    all_cadence_dates = cadence_dates(first_payment_date(client, offer), client.last_draft_date)
    max_k = min(rules.max_payments, rules.max_terms, len(all_cadence_dates))
    if offer_total <= 0 or max_k <= 0:
        return None

    best: tuple[tuple, Result] | None = None
    for k in range(1, max_k + 1):
        payment_dates = all_cadence_dates[:k]
        shape, candidates = generate_creditor_payment_candidates(offer_total, k, rules)
        for creditor_payments in candidates:
            if not validate_creditor_payment_sequence(creditor_payments, rules, offer_total, shape):
                continue
            rows = front_load_program_fee(
                client,
                payment_dates,
                creditor_payments,
                total_program_fee_cents,
                rules,
                all_cadence_dates,
            )
            if rows is None:
                continue
            score = _schedule_score(rows, creditor_payments, all_cadence_dates)
            result = Result(feasible=True, pay_shape_used=shape, schedule=rows, additional_funds=None)
            if best is None or score > best[0]:
                best = (score, result)
    return best[1] if best else None


def _earliest_lump_sum_date(client: Client, offer: Offer) -> date:
    return min(client.as_of_date + timedelta(days=1), client.last_draft_date)


def _with_lump_sum(client: Client, amount_cents: int, funding_date: date) -> Client:
    return replace(client, ledger=[*client.ledger, LedgerEntry(funding_date, amount_cents, "credit")])


def _future_draft_dates(client: Client) -> list[date]:
    return sorted({entry.date for entry in future_ledger_after_as_of(client) if entry.type == "credit"})


def _with_monthly_increment(client: Client, amount_cents: int) -> Client:
    draft_dates = set(_future_draft_dates(client))
    ledger = [
        LedgerEntry(entry.date, entry.amount_cents + amount_cents, entry.type)
        if entry.date in draft_dates and entry.type == "credit"
        else entry
        for entry in client.ledger
    ]
    return replace(client, ledger=ledger)


def _funding_search_upper_bound(client: Client, offer: Offer, rules: CreditorRules) -> int:
    _, ledger_debits = _ledger_totals_by_date(future_ledger_after_as_of(client))
    max_k = min(rules.max_payments, rules.max_terms)
    total_required_debits = (
        sum(ledger_debits.values())
        + offer_total_cents(offer)
        + program_fee_cents(offer, rules)
        + (rules.bank_fee_cents * max_k)
    )
    return max(1, total_required_debits - client.current_balance_cents + 1)


def _binary_search_minimum(
    make_client: Callable[[int], Client],
    offer: Offer,
    rules: CreditorRules,
    upper_bound: int,
) -> int | None:
    if find_feasible_schedule(make_client(0), offer, rules) is not None:
        return 0
    if find_feasible_schedule(make_client(upper_bound), offer, rules) is None:
        return None
    high = upper_bound
    low = 0
    while low + 1 < high:
        mid = (low + high) // 2
        if find_feasible_schedule(make_client(mid), offer, rules) is None:
            low = mid
        else:
            high = mid
    return high


def minimum_lump_sum(client: Client, offer: Offer, rules: CreditorRules) -> FundsOption:
    funding_date = _earliest_lump_sum_date(client, offer)
    upper_bound = _funding_search_upper_bound(client, offer, rules)
    amount = _binary_search_minimum(lambda cents: _with_lump_sum(client, cents, funding_date), offer, rules, upper_bound)
    if amount is None:
        return FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason="no lump sum can make the offer feasible under the scheduling constraints",
            date=funding_date,
        )
    limit = round_half_up_to_cents(Decimal("0.65") * offer_total_cents(offer))
    within_guardrail = amount <= limit
    reason = "" if within_guardrail else f"exceeds 65% of offer total ({limit} cents)"
    return FundsOption(amount_cents=amount, within_guardrail=within_guardrail, reason=reason, date=funding_date)


def minimum_monthly_increment(client: Client, offer: Offer, rules: CreditorRules) -> FundsOption:
    draft_dates = _future_draft_dates(client)
    if not draft_dates:
        return FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason="no future drafts available for monthly increment",
            num_drafts=0,
        )
    upper_bound = _funding_search_upper_bound(client, offer, rules)
    amount = _binary_search_minimum(lambda cents: _with_monthly_increment(client, cents), offer, rules, upper_bound)
    if amount is None:
        return FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason="no monthly increment can make the offer feasible under the scheduling constraints",
            num_drafts=len(draft_dates),
        )
    limit = max(10000, round_half_up_to_cents(Decimal("0.40") * client.draft_amount_cents))
    within_guardrail = amount <= limit
    reason = "" if within_guardrail else f"exceeds monthly increment guardrail ({limit} cents)"
    return FundsOption(amount_cents=amount, within_guardrail=within_guardrail, reason=reason, num_drafts=len(draft_dates))


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    feasible_result = find_feasible_schedule(client, offer, rules)
    if feasible_result is not None:
        return feasible_result

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=minimum_lump_sum(client, offer, rules),
            monthly_increment=minimum_monthly_increment(client, offer, rules),
        ),
    )
