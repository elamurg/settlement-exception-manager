"""SE-21: the records an investigator looks at before explaining a break.

Pure Python, no model. Finding the related records and linking a change to a break are
facts, so code does them. The model in agents/investigator.py only explains what it's given.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, timedelta
from types import MappingProxyType

from settlement.domain.models import (
    SSI,
    Break,
    FieldDifference,
    SettlementInstruction,
    StaticDataChange,
    Trade,
)

# The SSI field each piece of SSI break evidence was compared against (see domain/fuzzy.py).
EVIDENCE_TO_SSI_FIELD = MappingProxyType(
    {"counterparty_bic": "custodian_bic", "counterparty_account": "safekeeping_account"}
)

# How far back a change still counts as "recent": long enough to cover a change made late
# last week that first settles today.
DEFAULT_LOOKBACK = timedelta(days=5)


@dataclass(frozen=True, slots=True)
class RelatedRecords:
    """Everything the investigator is shown about one break, besides the break itself."""

    other_breaks: tuple[Break, ...]  # the counterparty's other breaks raised the same day
    ssi_history: tuple[SSI, ...]  # every SSI we've held for the counterparty, oldest first
    recent_changes: tuple[StaticDataChange, ...]  # inside the lookback, newest first
    linked_changes: tuple[StaticDataChange, ...]  # recent changes that put our value on file


def counterparty_of(brk: Break) -> tuple[str, str] | None:
    """(party_id, currency) from our side of the break, or None when we have no side.
    Their statement line only carries an LEI, not our party id."""
    ours = brk.ours
    if isinstance(ours, Trade):
        return ours.counterparty.party_id, ours.currency
    if isinstance(ours, SettlementInstruction):
        return ours.ssi.party_id, ours.currency
    return None


def _party_id(brk: Break) -> str | None:
    counterparty = counterparty_of(brk)
    return None if counterparty is None else counterparty[0]


def links(brk: Break, change: StaticDataChange) -> bool:
    """True when the change put on file the value the break disagrees about.

    The break says "ours is X, theirs is Y" for a BIC or an account. If a change to the
    same counterparty's same SSI field set it to X before the break was raised, that change
    is why we instructed X."""
    if counterparty_of(brk) != (change.party_id, change.currency):
        return False
    if change.changed_at > brk.raised_at:
        return False
    return any(_set_by(difference, change) for difference in brk.evidence)


def _set_by(difference: FieldDifference, change: StaticDataChange) -> bool:
    return (
        EVIDENCE_TO_SSI_FIELD.get(difference.field) == change.field
        and difference.ours == change.new_value
    )


def gather(
    brk: Break,
    *,
    todays_breaks: Iterable[Break],
    ssis: Iterable[SSI],
    changes: Iterable[StaticDataChange],
    lookback: timedelta = DEFAULT_LOOKBACK,
) -> RelatedRecords:
    """The related records for one break.

    "Today" and "recent" are measured from when the break was raised, not from the clock,
    so investigating an old break again gives the same answer."""
    counterparty = counterparty_of(brk)
    if counterparty is None:
        return RelatedRecords((), (), (), ())
    party_id, currency = counterparty

    day = brk.raised_at.astimezone(UTC).date()
    other_breaks = sorted(
        (
            other
            for other in todays_breaks
            if other.break_id != brk.break_id
            and _party_id(other) == party_id
            and other.raised_at.astimezone(UTC).date() == day
        ),
        key=lambda other: other.break_id,
    )

    ssi_history = sorted(
        (ssi for ssi in ssis if (ssi.party_id, ssi.currency) == counterparty),
        key=lambda ssi: ssi.valid_from,
    )

    earliest = brk.raised_at - lookback
    recent_changes = sorted(
        (
            change
            for change in changes
            if (change.party_id, change.currency) == (party_id, currency)
            and earliest <= change.changed_at <= brk.raised_at
        ),
        key=lambda change: (change.changed_at, change.change_id),
        reverse=True,
    )

    return RelatedRecords(
        other_breaks=tuple(other_breaks),
        ssi_history=tuple(ssi_history),
        recent_changes=tuple(recent_changes),
        linked_changes=tuple(change for change in recent_changes if links(brk, change)),
    )
