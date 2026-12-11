"""Tests for resolution policy (which actions the drafter may propose for each cause)."""

from decimal import Decimal

import pytest

from settlement.domain.models import BreakType, ResolutionAction
from settlement.domain.resolution_policy import ALLOWED_ACTIONS, ESCALATE_BELOW, allowed_actions

A = ResolutionAction
SURE = Decimal("0.9")


def test_every_break_type_has_a_policy() -> None:
    """Every BreakType must have a policy"""
    assert set(ALLOWED_ACTIONS) == set(BreakType)


def test_escalating_is_always_allowed() -> None:
    """Every BreakType must allow ESCALATE"""
    assert all(A.ESCALATE in actions for actions in ALLOWED_ACTIONS.values())


def test_a_duplicate_is_cancelled_not_rebooked() -> None:
    """The extra booking goes; rebooking it would recreate the duplicate."""
    assert allowed_actions(BreakType.DUPLICATE_BOOKING, SURE) == frozenset({A.CANCEL, A.ESCALATE})


@pytest.mark.parametrize(
    "break_type",
    [BreakType.DATE_MISMATCH, BreakType.QUANTITY_BREAK, BreakType.PRICE_BREAK],
)
def test_when_the_fix_depends_on_whose_side_is_wrong_a_person_decides(
    break_type: BreakType,
) -> None:
    """Chasing assumes their side is wrong, rebooking assumes ours. Nothing tells us which
    yet, so even a sure classification only allows ESCALATE."""
    assert allowed_actions(break_type, SURE) == frozenset({A.ESCALATE})


def test_an_ssi_mismatch_can_be_reinstructed() -> None:
    assert A.REINSTRUCT in allowed_actions(BreakType.SSI_MISMATCH, SURE)


def test_a_funding_shortfall_only_goes_to_a_person() -> None:
    assert allowed_actions(BreakType.FUNDING_SHORTFALL, SURE) == frozenset({A.ESCALATE})


@pytest.mark.parametrize("break_type", list(BreakType))
def test_below_the_threshold_only_escalate_is_allowed(break_type: BreakType) -> None:
    assert allowed_actions(break_type, Decimal("0.59")) == frozenset({A.ESCALATE})


def test_at_the_threshold_the_normal_policy_applies() -> None:
    """'Below' means below: exactly 0.6 is sure enough."""
    assert ESCALATE_BELOW == Decimal("0.6")
    expected = ALLOWED_ACTIONS[BreakType.SSI_MISMATCH]
    assert allowed_actions(BreakType.SSI_MISMATCH, ESCALATE_BELOW) == expected
