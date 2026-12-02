"""Which resolution actions make sense for which root cause.

The drafter may only propose an action listed here for the break's
root cause, so it can't suggest cancelling and. rebooking a trade over a date
mismatch. ESCALATE is always allowed, because handing a break to a person is never
wrong."""

from collections.abc import Mapping
from types import MappingProxyType

from settlement.domain.models import BreakType, ResolutionAction

_A = ResolutionAction

ALLOWED_ACTIONS: Mapping[BreakType, frozenset[ResolutionAction]] = MappingProxyType(
    {
        BreakType.SSI_MISMATCH: frozenset({_A.AMEND_SSI, _A.CHASE_COUNTERPARTY, _A.ESCALATE}),
        BreakType.STATIC_DATA: frozenset({_A.AMEND_SSI, _A.ESCALATE}),
        BreakType.QUANTITY_BREAK: frozenset(
            {_A.CHASE_COUNTERPARTY, _A.CANCEL_AND_REBOOK, _A.ESCALATE}
        ),
        BreakType.PRICE_BREAK: frozenset(
            {_A.CHASE_COUNTERPARTY, _A.CANCEL_AND_REBOOK, _A.ESCALATE}
        ),
        BreakType.DATE_MISMATCH: frozenset({_A.CHASE_COUNTERPARTY, _A.REINSTRUCT, _A.ESCALATE}),
        BreakType.MISSING_CONFIRMATION: frozenset({_A.CHASE_COUNTERPARTY, _A.ESCALATE}),
        BreakType.UNMATCHED_INSTRUCTION: frozenset(
            {_A.REINSTRUCT, _A.CHASE_COUNTERPARTY, _A.ESCALATE}
        ),
        BreakType.DUPLICATE_BOOKING: frozenset({_A.CANCEL_AND_REBOOK, _A.ESCALATE}),
        BreakType.FUNDING_SHORTFALL: frozenset({_A.ESCALATE}),
        BreakType.CORPORATE_ACTION: frozenset({_A.CANCEL_AND_REBOOK, _A.ESCALATE}),
    }
)


def allowed_actions(root_cause: BreakType) -> frozenset[ResolutionAction]:
    """Return the set of actions that are allowed for a given root cause."""
    return ALLOWED_ACTIONS[root_cause]
