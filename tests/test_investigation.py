"""Tests for SE-21, the investigator: the static data change model, then gathering and linking."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from settlement.domain.errors import InvalidModel
from settlement.domain.identifiers import ISIN, LEI
from settlement.domain.investigation import gather, links
from settlement.domain.models import (
    SSI,
    Break,
    BreakType,
    FieldDifference,
    Party,
    SettlementMethod,
    Side,
    StaticDataChange,
    Trade,
)

CHANGED_AT = datetime(2026, 10, 5, 16, 0, tzinfo=UTC)

CHANGE = StaticDataChange(
    change_id="C-1",
    party_id="P-001",
    currency="EUR",
    field="custodian_bic",
    old_value="DEUTDEFFXXX",
    new_value="COBADEFFXXX",
    changed_at=CHANGED_AT,
    changed_by="ops.user1",
)


def test_a_valid_change_is_accepted() -> None:
    assert CHANGE.field == "custodian_bic"


def test_a_change_must_touch_an_ssi_field() -> None:
    with pytest.raises(InvalidModel, match=r"field must be one of"):
        replace(CHANGE, field="custodian_bc")


def test_a_change_must_change_something() -> None:
    with pytest.raises(InvalidModel, match=r"doesn't change anything"):
        replace(CHANGE, new_value=CHANGE.old_value)


def test_a_new_bic_must_be_valid() -> None:
    with pytest.raises(InvalidModel, match=r"BIC must be valid"):
        replace(CHANGE, new_value="not a bic")


def test_an_account_change_is_not_checked_as_a_bic() -> None:
    change = replace(CHANGE, field="safekeeping_account", old_value="ACC-1", new_value="ACC-2")
    assert change.new_value == "ACC-2"


def test_changed_at_needs_a_timezone() -> None:
    with pytest.raises(InvalidModel, match=r"timezone-aware"):
        replace(CHANGE, changed_at=datetime(2026, 10, 5, 16, 0))


@pytest.mark.parametrize("field_name", ["change_id", "party_id", "changed_by"])
def test_text_fields_must_not_be_empty(field_name: str) -> None:
    blank: dict[str, Any] = {field_name: " "}
    with pytest.raises(InvalidModel, match=r"must not be empty"):
        replace(CHANGE, **blank)


# Gathering and linking. The break is raised the morning after CHANGE moved the
# counterparty's BIC from DEUTDEFFXXX to COBADEFFXXX.

RAISED_AT = datetime(2026, 10, 6, 9, 30, tzinfo=UTC)


def make_trade(trade_id: str = "T-1", party_id: str = "P-001") -> Trade:
    return Trade(
        trade_id=trade_id,
        isin=ISIN("DE0007164600"),
        side=Side.BUY,
        quantity=Decimal("1000"),
        price=Decimal("150.25"),
        consideration=Decimal("150250.00"),
        currency="EUR",
        counterparty=Party(
            party_id=party_id, name="Example Bank plc", lei=LEI("HWUPKR0MPOU8FGXBT394")
        ),
        trade_date=date(2026, 10, 5),
        intended_settlement_date=date(2026, 10, 6),
        settlement_method=SettlementMethod.DVP,
    )


def make_break(
    break_id: str = "B-SSI_MISMATCH-T-1",
    *,
    trade: Trade | None = None,
    evidence: tuple[FieldDifference, ...] = (
        # We instructed the new BIC; their custodian still has the old one.
        FieldDifference("counterparty_bic", ours="COBADEFFXXX", theirs="DEUTDEFFXXX"),
    ),
    raised_at: datetime = RAISED_AT,
) -> Break:
    return Break(
        break_id=break_id,
        break_type=BreakType.SSI_MISMATCH,
        ours=trade or make_trade(),
        theirs=None,  # the statement line isn't needed to find related records
        evidence=evidence,
        intended_settlement_date=date(2026, 10, 6),
        raised_at=raised_at,
    )


SSI_BREAK = make_break()


def make_ssi(bic: str, valid_from: date) -> SSI:
    return SSI(
        party_id="P-001",
        currency="EUR",
        custodian_bic=bic,
        safekeeping_account="SAFE-123",
        cash_account="CASH-456",
        valid_from=valid_from,
    )


def test_an_ssi_break_is_linked_to_the_recent_change_that_caused_it() -> None:
    """The ticket's Done-when."""
    related = gather(SSI_BREAK, todays_breaks=[SSI_BREAK], ssis=[], changes=[CHANGE])

    assert related.linked_changes == (CHANGE,)


def test_a_change_to_another_counterparty_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, party_id="P-002"))


def test_a_change_to_another_currency_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, currency="USD"))


def test_a_change_to_another_field_is_not_linked() -> None:
    change = replace(
        CHANGE, field="safekeeping_account", old_value="SAFE-1", new_value="COBADEFFXXX"
    )
    assert not links(SSI_BREAK, change)


def test_a_change_that_didnt_set_our_value_is_not_linked() -> None:
    """The change touched the BIC, but not to the value we instructed."""
    assert not links(SSI_BREAK, replace(CHANGE, new_value="BNPAFRPPXXX"))


def test_a_change_made_after_the_break_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, changed_at=RAISED_AT + timedelta(minutes=1)))


def test_an_old_change_is_neither_recent_nor_linked() -> None:
    old = replace(CHANGE, changed_at=RAISED_AT - timedelta(days=6))

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[], changes=[old])

    assert related.recent_changes == ()
    assert related.linked_changes == ()


def test_recent_changes_are_newest_first_and_include_unlinked_ones() -> None:
    """The model sees every recent change, not only the linked one: context for judgment."""
    earlier = replace(
        CHANGE,
        change_id="C-0",
        field="cash_account",
        old_value="CASH-1",
        new_value="CASH-456",
        changed_at=CHANGED_AT - timedelta(days=1),
    )

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[], changes=[earlier, CHANGE])

    assert related.recent_changes == (CHANGE, earlier)
    assert related.linked_changes == (CHANGE,)


def test_other_breaks_are_the_same_counterpartys_from_the_same_day() -> None:
    same = make_break("B-2", trade=make_trade("T-2"))
    other_counterparty = make_break("B-3", trade=make_trade("T-3", party_id="P-002"))
    yesterday = make_break("B-4", trade=make_trade("T-4"), raised_at=RAISED_AT - timedelta(days=1))

    related = gather(
        SSI_BREAK,
        todays_breaks=[SSI_BREAK, same, other_counterparty, yesterday],
        ssis=[],
        changes=[],
    )

    assert related.other_breaks == (same,)


def test_the_same_day_is_compared_in_utc() -> None:
    """01:00 in Paris on 7 October is still 6 October in UTC, so it's the same day."""
    paris = timezone(timedelta(hours=2))
    late = make_break(
        "B-2", trade=make_trade("T-2"), raised_at=datetime(2026, 10, 7, 1, 0, tzinfo=paris)
    )

    related = gather(SSI_BREAK, todays_breaks=[late], ssis=[], changes=[])

    assert related.other_breaks == (late,)


def test_ssi_history_is_the_counterpartys_oldest_first() -> None:
    new = make_ssi("COBADEFFXXX", date(2026, 10, 5))
    old = make_ssi("DEUTDEFFXXX", date(2026, 1, 1))
    other = replace(old, party_id="P-002")

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[new, other, old], changes=[])

    assert related.ssi_history == (old, new)
