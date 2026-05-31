"""Example expectations for the four provided cases.

These FAIL until you implement feasibility/engine.py::evaluate_offer. Treat them
as the minimum bar — your own test suite should go well beyond these. They do not
pin an exact schedule (several valid schedules may exist); they assert the
verdict, the pay shape, and the Part 2 minima.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from feasibility.engine import (
    evaluate_offer,
    find_feasible_schedule,
    minimum_lump_sum,
    minimum_monthly_increment,
    validate_creditor_payment_sequence,
)
from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, load_case, load_offer, offer_total_cents, program_fee_cents


def _run(case: str):
    client, offer, rules = load_case(f"cases/{case}")
    return evaluate_offer(client, offer, rules)


def test_case1_feasible_even():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    assert r.pay_shape_used == "even"
    assert r.schedule is not None
    # balance must never go negative
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_case2_infeasible_minima():
    r = _run("case2_infeasible_minima")
    assert r.feasible is False
    af = r.additional_funds
    assert af is not None
    assert af.lump_sum.amount_cents == 10000
    assert af.lump_sum.within_guardrail is True
    assert af.monthly_increment.amount_cents == 2500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_case3_requires_balloon():
    r = _run("case3_balloon")
    assert r.feasible is True
    # this creditor allows ballooning; the solver defers payment into a final balloon
    assert r.pay_shape_used == "balloon"


def test_case4_tiered_minimums():
    r = _run("case4_tiers")
    assert r.feasible is True
    assert r.pay_shape_used == "staircase"
    # payments 7+ must respect the $50 tier floor
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert all(p >= 5000 for p in payments[6:])


def _client(
    ledger: list[LedgerEntry],
    *,
    last_draft_date: date = date(2026, 3, 1),
    current_balance_cents: int = 0,
) -> Client:
    return Client(
        draft_amount_cents=10000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=last_draft_date,
        as_of_date=date(2025, 12, 31),
        current_balance_cents=current_balance_cents,
        ledger=ledger,
    )


def _offer(
    *,
    creditor_balance_cents: int = 10000,
    original_balance_cents: int = 10000,
    settlement_pct: float = 1.0,
    first_payment_date: date | None = date(2026, 1, 31),
) -> Offer:
    return Offer(
        creditor="TestCo",
        current_balance_cents=creditor_balance_cents,
        original_balance_cents=original_balance_cents,
        settlement_pct=settlement_pct,
        first_payment_date=first_payment_date,
    )


def _rules(
    *,
    max_terms: int = 3,
    max_payments: int = 3,
    min_payment_cents: int = 1000,
    max_token_pays: int = 3,
    min_payment_tiers: list[tuple[int, int]] | None = None,
    even_pays: bool = False,
    is_ballooning_allowed: bool = False,
    max_segments: int = 3,
    bank_fee_cents: int = 0,
    program_fee_pct: float = 0.0,
) -> CreditorRules:
    return CreditorRules(
        max_terms=max_terms,
        max_payments=max_payments,
        min_payment_cents=min_payment_cents,
        max_token_pays=max_token_pays,
        min_payment_tiers=min_payment_tiers or [],
        even_pays=even_pays,
        is_ballooning_allowed=is_ballooning_allowed,
        max_segments=max_segments,
        bank_fee_cents=bank_fee_cents,
        program_fee_pct=program_fee_pct,
    )


def test_token_pay_rule_is_enforced_by_validator():
    rules = _rules(min_payment_cents=2500, max_token_pays=1)
    assert validate_creditor_payment_sequence([2500, 2501, 2501], rules, 7502, "staircase")
    assert not validate_creditor_payment_sequence([2500, 2500, 2502], rules, 7502, "staircase")


def test_tier_floor_rule_is_enforced_by_validator():
    rules = _rules(min_payment_cents=2500, min_payment_tiers=[(3, 5000)])
    assert validate_creditor_payment_sequence([2500, 2500, 5000], rules, 10000, "staircase")
    assert not validate_creditor_payment_sequence([2500, 2500, 4999], rules, 9999, "staircase")


def test_max_segments_cap_and_exact_sum_validation():
    rules = _rules(max_segments=2)
    assert not validate_creditor_payment_sequence([1000, 2000, 3000], rules, 6000, "staircase")
    assert not validate_creditor_payment_sequence([1000, 1000, 1000], rules, 3001, "staircase")


def test_same_day_credits_apply_before_debits_and_zero_balance_is_valid():
    client = _client(
        [LedgerEntry(date(2026, 1, 1), 10000, "credit")],
        last_draft_date=date(2026, 1, 1),
    )
    result = evaluate_offer(
        client,
        _offer(first_payment_date=date(2026, 1, 1)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert result.feasible is True
    assert result.schedule is not None
    assert result.schedule[0].balance_cents == 0


def test_horizon_limit_rejects_dates_after_last_draft_date():
    client = _client(
        [LedgerEntry(date(2026, 1, 1), 50000, "credit")],
        last_draft_date=date(2026, 1, 1),
    )
    result = find_feasible_schedule(client, _offer(first_payment_date=date(2026, 1, 31)), _rules())
    assert result is None


def test_program_fee_not_before_first_payment_and_bank_fee_only_on_creditor_dates():
    client = _client(
        [
            LedgerEntry(date(2026, 1, 1), 10500, "credit"),
            LedgerEntry(date(2026, 2, 1), 10000, "credit"),
        ],
        last_draft_date=date(2026, 2, 28),
    )
    result = evaluate_offer(
        client,
        _offer(creditor_balance_cents=10000, original_balance_cents=10000),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000, bank_fee_cents=500, program_fee_pct=1.0),
    )
    assert result.feasible is True
    assert result.schedule is not None
    assert min(row.date for row in result.schedule if row.program_fee_cents) >= date(2026, 1, 31)
    fee_only_rows = [row for row in result.schedule if row.creditor_payment_cents == 0]
    assert fee_only_rows
    assert all(row.bank_fee_cents == 0 for row in fee_only_rows)


def test_infeasible_lump_sum_minimum_and_monthly_increment_minimum():
    result = _run("case2_infeasible_minima")
    assert result.additional_funds is not None
    assert result.additional_funds.lump_sum.amount_cents == 10000
    assert result.additional_funds.monthly_increment.amount_cents == 2500


def test_guardrail_failures_are_reported():
    no_cash_client = _client([], last_draft_date=date(2026, 1, 31))
    lump = minimum_lump_sum(
        no_cash_client,
        _offer(creditor_balance_cents=10000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert lump.amount_cents == 10000
    assert lump.within_guardrail is False
    assert "65%" in lump.reason

    thin_draft_client = _client(
        [LedgerEntry(date(2026, 1, 1), 0, "credit")],
        last_draft_date=date(2026, 1, 31),
    )
    monthly = minimum_monthly_increment(
        thin_draft_client,
        _offer(creditor_balance_cents=20000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=20000),
    )
    assert monthly.amount_cents == 20000
    assert monthly.within_guardrail is False
    assert "guardrail" in monthly.reason


def test_rounding_half_up_for_offer_and_program_fee():
    offer = _offer(creditor_balance_cents=101, original_balance_cents=101, settlement_pct=Decimal("0.5"))
    rules = _rules(program_fee_pct=Decimal("0.5"))
    assert offer_total_cents(offer) == 51
    assert program_fee_cents(offer, rules) == 51


def test_loader_accepts_assignment_creditor_balance_field():
    offer = load_offer("tests/fixtures/offer_creditor_balance.json")
    assert offer.current_balance_cents == 101
    assert offer_total_cents(offer) == 51


def test_first_payment_date_omitted_defaults_to_end_of_first_draft_month():
    client = _client(
        [
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 2, 1), 10000, "credit"),
        ],
        last_draft_date=date(2026, 2, 28),
    )
    result = evaluate_offer(client, _offer(first_payment_date=None), _rules(max_terms=1, max_payments=1, min_payment_cents=10000))
    assert result.feasible is True
    assert result.schedule is not None
    assert result.schedule[0].date == date(2026, 1, 31)


def test_mid_month_cadence_clamps_in_february():
    client = _client(
        [
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 2, 1), 10000, "credit"),
        ],
        last_draft_date=date(2026, 2, 28),
    )
    result = evaluate_offer(
        client,
        _offer(creditor_balance_cents=20000, first_payment_date=date(2026, 1, 30)),
        _rules(max_terms=2, max_payments=2, min_payment_cents=10000, even_pays=True),
    )
    assert result.feasible is True
    assert result.schedule is not None
    assert [row.date for row in result.schedule] == [date(2026, 1, 30), date(2026, 2, 28)]


def test_existing_future_ledger_debits_are_respected():
    client = _client(
        [
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 1, 15), 10000, "debit"),
        ],
        last_draft_date=date(2026, 1, 31),
    )
    result = evaluate_offer(
        client,
        _offer(creditor_balance_cents=10000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert result.feasible is False


def test_ledger_entries_after_horizon_do_not_affect_feasibility():
    client = _client(
        [
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 2, 1), 100000, "debit"),
        ],
        last_draft_date=date(2026, 1, 31),
    )
    result = evaluate_offer(
        client,
        _offer(creditor_balance_cents=10000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert result.feasible is True


def test_lump_sum_uses_earliest_post_as_of_date_not_first_ledger_date():
    client = _client(
        [LedgerEntry(date(2026, 2, 1), 10000, "credit")],
        last_draft_date=date(2026, 2, 28),
    )
    lump = minimum_lump_sum(
        client,
        _offer(creditor_balance_cents=10000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert lump.amount_cents == 10000
    assert lump.date == date(2026, 1, 1)


def test_structural_infeasibility_is_reported_as_not_fundable():
    client = _client(
        [LedgerEntry(date(2026, 1, 1), 100000, "credit")],
        last_draft_date=date(2026, 1, 1),
    )
    result = evaluate_offer(
        client,
        _offer(creditor_balance_cents=10000, first_payment_date=date(2026, 1, 31)),
        _rules(max_terms=1, max_payments=1, min_payment_cents=10000),
    )
    assert result.feasible is False
    assert result.additional_funds is not None
    assert result.additional_funds.lump_sum.amount_cents == 0
    assert result.additional_funds.lump_sum.within_guardrail is False
    assert "scheduling constraints" in result.additional_funds.lump_sum.reason
