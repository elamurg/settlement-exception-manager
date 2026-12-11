"""Which resolution actions make sense for which root cause.

A code rule, not a hope in the prompt: the drafter may only propose an action listed here
for the break's root cause. ESCALATE is always allowed, because handing a break to a person
is never wrong. Below ESCALATE_BELOW confidence it is the only action allowed: if the
classifier isn't sure of the cause, neither can the fix be.
"""

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType

from settlement.domain.models import BreakType, ResolutionAction

_A = ResolutionAction

# Below this classifier confidence, a person decides. SE-25's supervisor uses the same number.
ESCALATE_BELOW = Decimal("0.6")

ALLOWED_ACTIONS: Mapping[BreakType, frozenset[ResolutionAction]] = MappingProxyType(
    {
        # After amending the SSI we usually reinstruct; reinstructing alone fits a stale one.
        BreakType.SSI_MISMATCH: frozenset(
            {_A.AMEND_SSI, _A.REINSTRUCT, _A.CHASE_COUNTERPARTY, _A.ESCALATE}
        ),
        BreakType.STATIC_DATA: frozenset({_A.AMEND_SSI, _A.ESCALATE}),
        # For these three, whose side is wrong decides the fix: theirs, chase; our
        # instruction, reinstruct; our booking, cancel and rebook. A break only says the two
        # sides differ, not which one is wrong, so for now a person decides. When SE-21's
        # investigator can say whose side is wrong, the other actions come back, keyed on that.
        BreakType.QUANTITY_BREAK: frozenset({_A.ESCALATE}),
        BreakType.PRICE_BREAK: frozenset({_A.ESCALATE}),
        BreakType.DATE_MISMATCH: frozenset({_A.ESCALATE}),
        BreakType.MISSING_CONFIRMATION: frozenset({_A.CHASE_COUNTERPARTY, _A.ESCALATE}),
        BreakType.UNMATCHED_INSTRUCTION: frozenset(
            {_A.REINSTRUCT, _A.CHASE_COUNTERPARTY, _A.ESCALATE}
        ),
        # The extra booking is cancelled, not rebooked: the original stays.
        BreakType.DUPLICATE_BOOKING: frozenset({_A.CANCEL, _A.ESCALATE}),
        BreakType.FUNDING_SHORTFALL: frozenset({_A.ESCALATE}),
        BreakType.CORPORATE_ACTION: frozenset({_A.CANCEL_AND_REBOOK, _A.ESCALATE}),
    }
)


def allowed_actions(root_cause: BreakType, confidence: Decimal) -> frozenset[ResolutionAction]:
    """The actions the drafter may propose for this root cause at this confidence, in no
    particular order."""
    if confidence < ESCALATE_BELOW:
        return frozenset({_A.ESCALATE})
    return ALLOWED_ACTIONS[root_cause]
