"""Tests for resolution policy (which actions the drafter may propose for each cause)."""

from settlement.domain.models import BreakType, ResolutionAction
from settlement.domain.resolution_policy import ALLOWED_ACTIONS, allowed_actions


def test_every_break_type_has_a_policy() -> None:
    """Every BreakType must have a policy"""
    assert set(ALLOWED_ACTIONS) == set(BreakType)


def test_escalating_is_always_allowed() -> None:
    """Every BreakType must allow ESCALATE"""
    assert all(ResolutionAction.ESCALATE in actions for actions in ALLOWED_ACTIONS.values())


def test_a_date_mismatch_is_never_cancelled_and_rebooked() -> None:
    assert ResolutionAction.CANCEL_AND_REBOOK not in allowed_actions(BreakType.DATE_MISMATCH)


def test_a_funding_shortfall_only_goes_to_a_person() -> None:
    assert allowed_actions(BreakType.FUNDING_SHORTFALL) == frozenset({ResolutionAction.ESCALATE})
